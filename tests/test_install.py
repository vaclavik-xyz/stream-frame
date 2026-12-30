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
         "readlink basename tr sha256sum tar gzip cp rmdir ls cmp mv date").split()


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
    layer = home / "stream-frame" / "layer" / "libvrcap.so"
    before = layer.stat().st_ino
    assert install().returncode == 0
    assert layer.stat().st_ino == before                  # the very file SteamVR has loaded, so no restart for nothing
    layer.write_bytes(b"older")
    assert install().returncode == 0 and layer.read_bytes() != b"older"
    assert len((home / "stream-frame" / "server" / "streamframe.py").read_text()) > 1000


def uninstall(machine_, *args):
    install, home, _, calls = machine_
    return subprocess.run(["bash", str(home / "stream-frame" / "scripts" / "uninstall.sh"), *args],
                          env={"PATH": str(calls.parent / "bin"), "HOME": str(home)}, capture_output=True, text=True)


def test_the_icon_and_its_program_are_there(machine):
    install, home, _, _ = machine
    assert install().returncode == 0
    icon = (home / ".local/share/applications/stream-frame.desktop").read_text()
    program = re.search(r'Exec=python3 "([^"]+)"', icon).group(1)
    assert "@PREFIX@" not in icon and os.path.exists(re.search(r"Icon=(.+)", icon).group(1))
    listed = (home / "stream-frame" / "installed-files").read_text().split()
    there = {str(p.relative_to(home / "stream-frame")) for p in (home / "stream-frame").rglob("*") if p.is_file()}
    assert there - set(listed) == {"installed-files"}, "uninstall.sh would leave these behind"
    done = subprocess.run(["python3", program, "--help"], capture_output=True, text=True)
    assert done.returncode == 2 and "app.py --setup" in done.stdout


def test_removing_leaves_nothing_of_ours_and_everything_else(machine):
    install, home, _, calls = machine
    settings = home / ".config" / "streamframe" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{}")
    assert install().returncode == 0
    own = home / "stream-frame" / "server" / "my-notes.txt"
    own.write_text("mine")
    for program in ("scripts/app.py", "server/streamframe.py"):                  # python leaves its own files behind
        subprocess.run(["python3", str(home / "stream-frame" / program), "--help"], capture_output=True)
    done = uninstall(machine)
    assert done.returncode == 0, done.stdout + done.stderr
    left = sorted(str(p.relative_to(home)) for p in home.rglob("*") if p.is_file())
    assert left == [".config/streamframe/settings.json", "stream-frame/server/my-notes.txt"]
    assert "disable --now streamframe.service" in calls.read_text()
    own.unlink()
    assert install().returncode == 0 and uninstall(machine, "--settings").returncode == 0
    assert not (home / "stream-frame").exists() and not settings.exists()


def test_the_layer_is_registered_only_once(machine):
    """Two registrations load it twice into SteamVR's compositor, and both write into the same memory."""
    install, home, _, _ = machine
    folder = home / ".local/share/vulkan/implicit_layer.d"
    folder.mkdir(parents=True)
    old = json.dumps({"layer": {"name": "VK_LAYER_older", "library_path": str(home / "stream-frame/layer/libvrcap.so")}})
    (folder / "vrcap.json").write_text(old)
    (folder / "vrcap.json.replaced").write_text("an even older one")
    (folder / "steamoverlay_x86_64.json").write_text('{"layer": {"library_path": "steamoverlayvulkanlayer.so"}}')
    for _ in range(2):
        assert install().returncode == 0
        assert sorted(p.name for p in folder.glob("*.json")) == ["steamoverlay_x86_64.json", "streamframe.json"]
    assert (folder / "vrcap.json.replaced").read_text() == "an even older one"
    assert [p.read_text() for p in folder.glob("vrcap.json.replaced-*")] == [old]


def test_only_an_installation_can_be_removed(machine):
    install, home, root, _ = machine
    done = subprocess.run(["bash", str(root / "scripts" / "uninstall.sh")], capture_output=True, text=True, env={**os.environ, "HOME": str(home)})
    assert done.returncode == 1 and (root / "server" / "streamframe.py").exists()


def test_a_service_file_somebody_changed_is_kept_aside(machine):
    install, home, _, _ = machine
    unit = home / ".config/systemd/user/streamframe.service"
    assert install().returncode == 0
    before = unit.read_text()
    assert install().returncode == 0 and not unit.with_name("streamframe.service.before-update").exists()
    unit.write_text(before.replace("--audio auto", "--audio auto --fps 72"))
    assert install().returncode == 0
    assert "--fps 72" in unit.with_name("streamframe.service.before-update").read_text() and unit.read_text() == before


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
