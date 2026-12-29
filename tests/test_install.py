"""Install the packaged archive the way somebody who downloaded it would, on a machine without a compiler.

`scripts/package.sh` first, then `PACKAGE=dist/<archive>.tar.gz pytest tests/test_install.py`. systemctl and
loginctl are stand-ins that write down what they were asked.
"""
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
         "readlink basename tr").split()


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

    def install(*args):
        return subprocess.run(["bash", str(root / "scripts" / "install.sh"), "--no-mediamtx", *args],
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
    for name in ("bin/sfenc", "layer/libvrcap.so", "server/web/index.html", "server/web/favicon.ico"):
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
