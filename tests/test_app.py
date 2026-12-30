"""The windows of the installer and of the icon, answered by a stand-in for kdialog or zenity."""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import app  # noqa: E402
import qrpng  # noqa: E402


class Answers:
    """Windows that write down what they were asked and answer from a list."""

    def __init__(self, *answers):
        self.answers, self.asked, self.told, self.pictures = list(answers), [], [], []

    def ask(self, text, yes, no):
        self.asked.append(text)
        return self.answers.pop(0)

    def choose(self, text, items):
        self.asked.append(text)
        self.items = [key for key, _ in items]
        return self.answers.pop(0) if self.answers else ""

    def tell(self, text, bad=False):
        self.told.append((bad, text))

    def picture(self, png, caption):
        self.pictures.append((png, caption))

    busy = app.Windows.__dict__["busy"]
    zenity = None


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A package whose installer copies two files, and a service that answers when it was started."""
    source, prefix, calls = tmp_path / "package", tmp_path / "home" / "stream-frame", []
    for folder in ("scripts", "server"):
        (source / folder).mkdir(parents=True)
    (source / "server" / "streamframe.py").write_text('\nVERSION = "9.1"\n')
    (source / "scripts" / "install.sh").write_text(
        'set -e; P="$2"; mkdir -p "$P/server" "$P/layer" "$P/bin"; cp "$(dirname "$0")/../server/streamframe.py" "$P/server/"\n'
        '[ -z "$FAIL" ] || { echo "missing: ffmpeg"; exit 1; }\necho "${LAYER:-layer}" > "$P/layer/libvrcap.so"; touch "$P/bin/mediamtx"\n')

    def systemctl(*args):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "inactive" if args[0] == "is-active" else "", "")
    monkeypatch.setattr(app, "systemctl", systemctl)
    monkeypatch.setattr(app, "layer_in_use", lambda p: False)
    monkeypatch.setattr(app, "fetch", lambda path: {"/healthz": {"ok": True}, "/status": {"readers": 2}, "/api/route": {"addresses": [
        {"address": "100.64.0.9", "kind": "tailnet"}, {"address": "192.168.0.10", "kind": "lan"}, {"address": "fe80::1", "kind": "lan"}]}}[path])
    return source, prefix, calls


def test_installing_shows_the_address_and_asks_before_steamvr_goes(box):
    source, prefix, calls = box
    ui = Answers(True, "now")
    assert app.setup(ui, source, prefix) == 0
    assert "Install Stream Frame 9.1" in ui.asked[0] and "SteamVR has to start once more" in ui.asked[1]
    assert "http://192.168.0.10:8101/" in ui.told[0][1] and ui.pictures[0][0] == qrpng.png("http://192.168.0.10:8101/")
    assert calls[0][0] == "start" and calls[-1] == ("--no-block", "restart", "steamvr.service")


def test_cancelling_changes_nothing(box):
    source, prefix, calls = box
    assert app.setup(Answers(False), source, prefix) == 1
    assert not prefix.exists() and not calls


def test_later_means_later(box):
    source, prefix, calls = box
    for answer in ("later", ""):
        app.setup(Answers(True, answer), source, prefix)
    assert not any("steamvr.service" in c for c in calls)


@pytest.mark.parametrize("layer, asks", [("layer", False), ("another", True)])
def test_an_update_restarts_steamvr_only_for_a_new_layer(box, monkeypatch, layer, asks):
    source, prefix, _ = box
    app.setup(Answers(True, "later"), source, prefix)
    (source / "server" / "streamframe.py").write_text('\nVERSION = "9.2"\n')
    monkeypatch.setattr(app, "layer_in_use", lambda p: True)
    monkeypatch.setenv("LAYER", layer)
    ui = Answers(True, "")                                     # closing the window is no yes
    assert app.setup(ui, source, prefix) == 0
    assert "from 9.1 to 9.2" in ui.asked[0] and (len(ui.asked) == 2) is asks


def test_a_layer_that_was_loaded_twice_asks_for_a_restart_too(box, monkeypatch):
    source, prefix, _ = box
    app.setup(Answers(True, "later"), source, prefix)
    monkeypatch.setattr(app, "layer_in_use", lambda p: True)
    assert not app.install(source, prefix).restart
    said = re.search(r'echo "  (an older registration of the layer goes aside)', (ROOT / "scripts" / "install.sh").read_text()).group(1)
    with open(source / "scripts" / "install.sh", "a") as fh:
        fh.write(f'echo "  {said}: x"\n')
    assert app.install(source, prefix).restart


def test_a_failed_installation_says_why(box, monkeypatch):
    source, prefix, calls = box
    monkeypatch.setenv("FAIL", "1")
    ui = Answers(True)
    assert app.setup(ui, source, prefix) == 1
    assert ui.told[0][0] and "missing: ffmpeg" in ui.told[0][1] and not calls


def test_the_icon_says_what_is_going_on_and_turns_it_off(box):
    _, prefix, calls = box
    ui = Answers("off", "")
    assert app.control(ui, prefix) == 0
    assert "2 screens are watching" in ui.asked[0]
    assert ("disable", "--now", "streamframe.service", "mediamtx.service") in calls


def test_a_picture_that_is_sent_is_not_called_nothing(box, monkeypatch):
    """Viewers over HLS are not in the count."""
    monkeypatch.setattr(app, "fetch", lambda path: {"/healthz": {"ok": True}, "/status": {"readers": 0, "encoder": True}}[path])
    assert "being sent" in app.state()[1]
    monkeypatch.setattr(app, "fetch", lambda path: {"/healthz": {"ok": True}, "/status": {"readers": 0, "encoder": False}}[path])
    assert "Nobody is watching" in app.state()[1]


def test_the_token_never_shows_in_the_headset(monkeypatch, box):
    """What the headset shows is in the stream, which not every viewer needs the token for."""
    monkeypatch.setattr(app, "token", lambda: "s3cret")
    ui = Answers()
    app.show_address(ui)
    monkeypatch.setattr(app, "addresses", lambda: [])                 # and without a network the same
    app.show_address(ui)
    assert all("is protected" in text for _, text in ui.told) and "s3cret" not in str(ui.told) and not ui.pictures


@pytest.mark.skipif(not Path("/proc/self/environ").exists(), reason="needs /proc")
@pytest.mark.parametrize("args, env, want", [([], {}, ""), (["--token", "one"], {}, "one"), (["--token=two"], {}, "two"),
                                             ([], {"STREAMFRAME_TOKEN": "three"}, "three")])
def test_the_token_comes_from_the_running_service(monkeypatch, args, env, want):
    clean = {k: v for k, v in os.environ.items() if "TOKEN" not in k}
    service = subprocess.Popen([sys.executable, "-c", "import time; print(1, flush=True); time.sleep(20)", *args], env={**clean, **env},
                               stdout=subprocess.PIPE)
    try:
        service.stdout.readline()
        monkeypatch.setattr(app, "systemctl", lambda *a: subprocess.CompletedProcess(a, 0, f"{service.pid}\n", ""))
        assert app.token() == want
    finally:
        service.kill()


def test_an_update_keeps_the_port(box, monkeypatch):
    source, prefix, _ = box
    monkeypatch.setattr(app, "port", lambda: 9000)
    with open(source / "scripts" / "install.sh", "a") as fh:
        fh.write('[ "$3 $4" = "--port 9000" ] || exit 1\n')
    assert app.setup(Answers(True, ""), source, prefix) == 0


def test_removing_takes_a_second_yes(box, monkeypatch):
    _, prefix, _ = box
    ran = []
    monkeypatch.setattr(app.subprocess, "run", lambda *a, **k: ran.append(a[0]) or subprocess.CompletedProcess(a, 0, "", ""))
    app.control(Answers("remove", "keep", ""), prefix)
    app.control(Answers("remove", "", ""), prefix)
    assert not ran
    assert app.control(Answers("remove", "remove"), prefix) == 0 and ran[0][1].endswith("uninstall.sh")


@pytest.mark.parametrize("tool", ["kdialog", "zenity"])
def test_what_the_desktop_tools_answer_is_understood(tmp_path, monkeypatch, tool):
    log = tmp_path / "log"
    (tmp_path / tool).write_text(f'#!/bin/sh\nfor a in "$@"; do echo "$a"; done >> {log}\necho off\nexit ${{ANSWER:-0}}\n')
    (tmp_path / tool).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/bin:/usr/bin")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(app.shutil, "which", lambda name: str(tmp_path / name) if name == tool else None)
    ui = app.Windows()
    assert ui.ask("a & <b>?", "Yes", "No") and ui.choose("what", [("off", "Turn off")]) == "off"
    assert "a & <b>?" in log.read_text()
    monkeypatch.setenv("ANSWER", "1")
    assert not ui.ask("?", "Yes", "No") and ui.choose("what", [("off", "Turn off")]) == ""


def test_a_desktop_without_either_is_asked_in_the_terminal(monkeypatch, capsys):
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    given = iter(["y", "2", "9", ""])
    monkeypatch.setattr("builtins.input", lambda *a: next(given))
    ui = app.Windows()
    assert ui.ask("?", "Yes", "No")
    assert [ui.choose("?", [("a", "A"), ("b", "B")]) for _ in range(3)] == ["b", "", ""]


def test_a_qr_code_is_the_one_everybody_else_draws():
    """The dark squares of a code that was read back by OpenCV, so a change of the drawing cannot go unnoticed."""
    rows = ["".join("#" if c else "." for c in row) for row in qrpng.matrix("http://1.2.3.4/")]
    assert len(rows) == 25 and rows[0].startswith("#######.") and rows[0].endswith(".#######") and rows[6][8:17] == "#.#.#.#.#"
    import hashlib
    assert hashlib.sha256("\n".join(rows).encode()).hexdigest()[:16] == "d0b57943f4248091"
    with pytest.raises(ValueError):
        qrpng.matrix("x" * 200)


# ---------------------------------------------------------------- the two files of the release


@pytest.mark.skipif(shutil.which("curl") is None, reason="curl not in PATH")
def test_setup_checks_what_it_downloads(tmp_path):
    version = re.search(r'^VERSION = "([^"]+)"', (ROOT / "server" / "streamframe.py").read_text(), re.M).group(1)
    dist, shim = tmp_path / "dist", tmp_path / "bin"
    dist.mkdir()
    shim.mkdir()
    if not shutil.which("sha256sum"):
        (shim / "sha256sum").write_text('#!/bin/sh\nexec shasum -a 256 "$@"\n')
    (shim / "uname").write_text('#!/bin/sh\n[ "$1" = -s ] && echo Linux || echo aarch64\n')
    (shim / "kdialog").write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/said\n')
    for tool in shim.iterdir():
        tool.chmod(0o755)
    for arch in ("arm64", "amd64"):
        folder = tmp_path / f"stream-frame-{version}-linux-{arch}" / "scripts"
        folder.mkdir(parents=True)
        (folder / "app.py").write_text(f"import sys; open({str(tmp_path / 'ran')!r}, 'w').write({arch!r} + ' '.join(sys.argv[1:]))")
        subprocess.run(["tar", "czf", str(dist / f"{folder.parent.name}.tar.gz"), "-C", str(tmp_path), folder.parent.name], check=True)
    env = {**os.environ, "PATH": f"{shim}:{os.environ['PATH']}", "STREAMFRAME_FROM": dist.as_uri(), "DISPLAY": ":0"}
    subprocess.run(["bash", str(ROOT / "scripts" / "make-setup.sh"), str(dist)], check=True, env=env, capture_output=True)
    assert os.access(dist / "stream-frame-install.desktop", os.X_OK) and "@" not in re.sub(r'"\$@"', "", (dist / "stream-frame-setup.sh").read_text())

    def go():
        return subprocess.run(["bash", str(dist / "stream-frame-setup.sh")], env=env, capture_output=True, text=True)
    assert go().returncode == 0 and (tmp_path / "ran").read_text() == "arm64--setup"
    (tmp_path / "ran").unlink()
    with open(dist / f"stream-frame-{version}-linux-arm64.tar.gz", "ab") as fh:
        fh.write(b"x")
    assert go().returncode == 1 and not (tmp_path / "ran").exists() and "not the file it should be" in (tmp_path / "said").read_text()


def test_the_double_click_file_asks_for_the_newest_release():
    text = (ROOT / "scripts" / "stream-frame-install.desktop").read_text()
    assert "releases/latest/download/stream-frame-setup.sh" in text and "make-setup.sh" in (ROOT / ".github/workflows/release.yml").read_text()
    assert json.dumps(text)          # plain text, nothing a browser would mangle
