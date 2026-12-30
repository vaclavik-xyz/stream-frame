"""Install the packaged archive the way somebody who downloaded it would, on a machine without a compiler.

`scripts/package.sh` first, then `PACKAGE=dist/<archive>.tar.gz pytest tests/test_install.py`. systemctl and
loginctl are stand-ins that write down what they were asked.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile

import pytest

PACKAGE = os.environ.get("PACKAGE", "")
pytestmark = pytest.mark.skipif(not PACKAGE, reason="set PACKAGE to an archive from scripts/package.sh")
TOOLS = ("bash sh env python3 install sed grep head cut mkdir mktemp rm cat uname id dirname awk hostname chmod "
         "readlink basename tr sha256sum tar gzip cp").split()


@pytest.fixture()
def machine(tmp_path):
    """A home directory and a PATH with the usual tools, stand-ins for systemd, and no cc and no make."""
    bin_dir, home = tmp_path / "bin", tmp_path / "home"
    bin_dir.mkdir()
    home.mkdir()
    for tool in TOOLS:
        found = shutil.which(tool)
        if found:
            (bin_dir / tool).symlink_to(found)
    for fake in ("systemctl", "loginctl", "ffmpeg", "curl"):
        path = bin_dir / fake
        path.write_text(f'#!/bin/sh\necho "{fake} $*" >> "{tmp_path}/calls"\n')
        path.chmod(0o755)
    with tarfile.open(PACKAGE) as tar:
        tar.extractall(tmp_path, filter="data")
    root = next(p for p in tmp_path.iterdir() if p.name.startswith("stream-frame-"))

    def install(*args, mediamtx=False):
        flags = [] if mediamtx else ["--no-mediamtx"]
        return subprocess.run(["bash", str(root / "scripts" / "install.sh"), *flags, *args],
                              env={"PATH": str(bin_dir), "HOME": str(home)}, capture_output=True, text=True)
    return install, home, root, tmp_path / "calls"


def test_installs_without_a_compiler(machine):
    install, home, root, calls = machine
    done = install()
    assert done.returncode == 0, done.stdout + done.stderr
    target = home / "stream-frame"
    # every module the daemon imports has to be there: a forgotten one only shows when it starts
    started = subprocess.run(["python3", str(target / "server" / "streamframe.py"), "--version"],
                             capture_output=True, text=True)
    assert started.returncode == 0, started.stderr
    assert re.search(r"version=(\S+)", (root / "PREBUILT").read_text()).group(1) in started.stdout
    for name in ("bin/sfenc", "bin/sfpose", "bin/sfcode", "server/pairing.py", "server/rest.py", "layer/libvrcap.so", "server/web/index.html", "server/web/favicon.ico"):
        assert (target / name).stat().st_size > 0, name
    manifest = json.loads((home / ".local/share/vulkan/implicit_layer.d/streamframe.json").read_text())["layer"]
    assert manifest["library_path"] == str(target / "layer" / "libvrcap.so")
    drop_in = (home / ".config/systemd/user/steamvr.service.d/50-streamframe.conf").read_text()
    (name, value), = manifest["enable_environment"].items()
    assert f"Environment={name}={value}" in drop_in
    assert "enable streamframe.service" in calls.read_text()
    # an update has to reach a daemon that is already running, after its files are in place
    assert calls.read_text().rindex("try-restart streamframe.service") > calls.read_text().index("daemon-reload")


def test_installing_again_is_an_update(machine):
    install, home, _, _ = machine
    assert install().returncode == 0
    (home / "stream-frame" / "server" / "streamframe.py").write_text("old")
    assert install().returncode == 0
    assert len((home / "stream-frame" / "server" / "streamframe.py").read_text()) > 1000


def test_a_package_for_another_processor_is_refused(machine):
    install, home, root, _ = machine
    text = (root / "PREBUILT").read_text()
    (root / "PREBUILT").write_text(re.sub(r"arch=\S+", "arch=riscv64", text))
    done = install()
    assert done.returncode != 0 and "riscv64" in done.stderr and not (home / "stream-frame").exists()


def offer_mediamtx(tmp_path, root, right=True):
    """A curl that hands out our own archive, and an installer that expects it (or something else)."""
    binary = tmp_path / "mediamtx"
    binary.write_text("#!/bin/sh\necho v1.21.3\n")
    binary.chmod(0o755)
    archive = tmp_path / "offer.tgz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(binary, "mediamtx")
    curl = tmp_path / "bin" / "curl"
    curl.write_text(f'#!/bin/sh\necho "curl $*" >> "{tmp_path}/calls"\nwhile [ "$1" != -o ]; do shift; done\ncp "{archive}" "$2"\n')
    if right:
        script = root / "scripts" / "install.sh"
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        script.write_text(re.sub(r"(\[(?:arm64|amd64)\]=)[0-9a-f]{64}", rf"\g<1>{digest}", script.read_text()))


def test_mediamtx_is_one_checked_version(machine, tmp_path):
    install, home, root, calls = machine
    offer_mediamtx(tmp_path, root)
    done = install(mediamtx=True)
    assert done.returncode == 0, done.stdout + done.stderr
    assert (home / "stream-frame/bin/mediamtx").exists() and "enable mediamtx.service" in calls.read_text()
    asked = [line for line in calls.read_text().splitlines() if line.startswith("curl")]
    assert len(asked) == 1 and "/v1.21.3/" in asked[0] and "latest" not in asked[0]
    assert install(mediamtx=True).returncode == 0
    assert calls.read_text().count("curl ") == 1                  # an update does not download it again


def test_an_altered_mediamtx_is_not_installed(machine, tmp_path):
    install, home, root, calls = machine
    offer_mediamtx(tmp_path, root, right=False)
    done = install(mediamtx=True)
    assert done.returncode == 0 and "not the file it should be" in done.stderr
    assert not (home / "stream-frame/bin/mediamtx").exists()      # the rest still works, over HLS
    assert "enable mediamtx.service" not in calls.read_text()
