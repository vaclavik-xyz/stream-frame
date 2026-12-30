"""What the installer's window shows and what its buttons do. How it looks is for somebody's eyes."""
import json
import re
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import app  # noqa: E402
import window  # noqa: E402


@pytest.fixture
def world(monkeypatch, tmp_path):
    """A machine where everything works; `did` is what was done to it."""
    class World:
        did, on, readers, layer, secret, trouble, result = [], True, 0, True, "", "", app.Installed(True, "", False)
        where = [{"address": "192.168.0.10", "kind": "lan"}]
        prefix, source = tmp_path / "there", tmp_path / "package"

    def fetch(path):
        return {"/healthz": {"ok": World.on}, "/status": {"readers": World.readers}, "/api/route": {"addresses": World.where}}[path]

    def install(source, prefix, progress):
        for line in ("==> installing to /x\n", "noise\n", "==> fetching MediaMTX (RTSP)\n"):
            progress(line)
        World.did.append("install")
        World.gate.wait(5)
        return World.result
    World.did, World.gate = [], threading.Event()
    World.gate.set()
    monkeypatch.setattr(app, "fetch", fetch)
    monkeypatch.setattr(app, "install", install)
    monkeypatch.setattr(app, "token", lambda: World.secret)
    monkeypatch.setattr(app, "layer_in_use", lambda prefix: World.layer)
    monkeypatch.setattr(app, "switch", lambda prefix, on: (World.did.append("on" if on else "off"), setattr(World, "on", on)))
    monkeypatch.setattr(app, "remove", lambda prefix: World.did.append("remove") or World.trouble)
    monkeypatch.setattr(app, "restart_steamvr_now", lambda: World.did.append("steamvr"))
    monkeypatch.setattr(app, "systemctl", lambda *a: app.subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(app, "version", lambda folder: "0.3.0" if folder == World.source else World.old)
    World.old = ""
    return World


def actions(view):
    return [button[1] for button in view["buttons"]]


def finished(desk):
    desk.worker.join(5)
    return desk.view()


def test_installing_from_the_first_word_to_the_address(world):
    world.gate.clear()
    world.result = app.Installed(True, "", True)
    desk = window.Desk(world.prefix, world.source)
    assert actions(desk.view()) == ["install", "close"] and not world.did
    desk.press("install")
    while desk.done < .4:
        time.sleep(.01)
    busy = desk.view()
    assert busy["screen"] == "working" and "live video" in busy["text"] and "buttons" not in busy
    assert "quit" not in desk.press("close") and desk.press("install")["screen"] == "working"      # nothing to press meanwhile
    world.gate.set()
    done = finished(desk)
    assert done["address"] == "http://192.168.0.10:8101/" and done["code"].startswith("data:image/png;base64,") and desk.code == 0
    assert actions(done) == ["close", "steamvr"] and "closes the game" in done["notice"]
    assert world.did == ["install"]
    assert desk.press("steamvr") == {"quit": True} and world.did[-1] == "steamvr"


def test_a_failure_says_why_and_can_be_tried_again(world):
    world.result = app.Installed(False, "missing: ffmpeg", False)
    desk = window.Desk(world.prefix, world.source)
    desk.press("install")
    view = finished(desk)
    assert view["screen"] == "error" and view["notice"] == "missing: ffmpeg" and desk.code == 1
    world.result = app.Installed(True, "", False)
    desk.press("install")
    assert finished(desk)["buttons"] == [["Done", "close", "strong"]] and desk.code == 0


def test_an_installer_that_breaks_does_not_leave_the_window_waiting(world, monkeypatch):
    monkeypatch.setattr(app, "install", lambda *a: 1 / 0)
    desk = window.Desk(world.prefix, world.source)
    desk.press("install")
    assert "ZeroDivisionError" in finished(desk)["notice"]


def test_what_was_there_before_is_said(world):
    desk = window.Desk(world.prefix, world.source)
    world.old = "0.2.0"
    assert desk.view()["title"] == "Update to 0.3.0" and "0.2.0" in desk.view()["text"]
    world.old = "0.3.0"
    assert "already here" in desk.view()["title"]


def test_the_icon_turns_it_off_and_on(world):
    desk = window.Desk(world.prefix)
    world.readers = 2
    assert "2 screens are watching" in desk.view()["text"]
    off = desk.press("off")
    assert off["on"] is False and actions(off)[0] == "on" and "address" not in off
    assert desk.press("on")["on"] is True and world.did == ["off", "on"]


@pytest.mark.parametrize("ask, act", [("ask-remove", "remove"), ("ask-steamvr", "steamvr")])
def test_what_hurts_is_asked_for_twice_and_never_comes_first(world, ask, act):
    world.layer = False
    desk = window.Desk(world.prefix)
    assert ask in actions(desk.view())[1:]
    desk.press(act)                                          # not without the question
    assert not world.did
    question = desk.press(ask)
    assert actions(question) == ["back", act] and not world.did
    desk.press("back")
    desk.press(act)
    assert not world.did
    desk.press(ask)
    desk.press(act)
    assert world.did == [act]


def test_enter_never_closes_a_game_or_removes_anything(world):
    """Enter presses the first button, on every screen there is."""
    first = {}

    def look(name, desk):
        first[name] = actions(desk.view())[0]
    for old in ("", "0.2.0", "0.3.0"):
        world.old = old
        look(f"welcome {old}", window.Desk(world.prefix, world.source))
    for name, result in (("done", app.Installed(True, "", False)), ("done, restart", app.Installed(True, "", True)),
                         ("error", app.Installed(False, "no", False))):
        world.result = result
        desk = window.Desk(world.prefix, world.source)
        desk.press("install")
        finished(desk)
        look(name, desk)
    for layer in (True, False):
        world.layer = layer
        look(f"on, layer {layer}", window.Desk(world.prefix))
    for ask in ("ask-remove", "ask-steamvr"):
        desk = window.Desk(world.prefix)
        desk.press(ask)
        look(ask, desk)
    desk.press("back")
    desk.press("off")
    look("off", desk)
    desk.press("ask-remove")
    desk.press("remove")
    look("gone", desk)
    assert len(first) == 12 and set(first.values()) == {"install", "close", "back", "on"}, first


def test_removing_that_fails_stays_and_says_so(world):
    world.trouble = "It could not be removed: no"
    desk = window.Desk(world.prefix)
    desk.press("ask-remove")
    assert "no" in desk.press("remove")["notice"]
    world.trouble = ""
    desk.press("ask-remove")
    assert desk.press("remove")["screen"] == "gone" and desk.press("close") == {"quit": True}


def test_the_token_is_never_on_show(world):
    """What the headset shows is in the stream."""
    world.secret = "s3cret"
    desk = window.Desk(world.prefix, world.source)
    desk.press("install")
    for view in (finished(desk), window.Desk(world.prefix).view()):
        assert "protected" in view["text"] and "code" not in view and "s3cret" not in json.dumps(view)


def test_without_a_network_there_is_no_address(world):
    world.where = []
    desk = window.Desk(world.prefix, world.source)
    desk.press("install")
    assert "no network" in finished(desk)["text"] and "address" not in desk.view()


# ---------------------------------------------------------------- the way between the two


def test_only_the_window_gets_an_answer(world, monkeypatch):
    seen = threading.Event()
    monkeypatch.setattr("socket.getfqdn", lambda *a: pytest.fail("looks up its own name, which can take 35 s"))
    server = window._serve(window.Desk(world.prefix), "secret", seen)
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        for path in ("/view", "/wrong/off", "/", "/secre/view"):
            with pytest.raises(urllib.error.HTTPError):
                urllib.request.urlopen(base + path, data=b"")
        assert not seen.is_set() and not world.did
        assert json.load(urllib.request.urlopen(base + "/secret/view"))["screen"] == "control" and seen.is_set()
        assert json.load(urllib.request.urlopen(base + "/secret/off", data=b""))["on"] is False
        with pytest.raises(urllib.error.HTTPError):                      # a GET changes nothing
            urllib.request.urlopen(base + "/other/on")
        json.load(urllib.request.urlopen(base + "/secret/on"))
        assert world.did == ["off"]
    finally:
        server.shutdown()


def stand_in(tmp_path, body):
    path = tmp_path / "qml6"
    path.write_text(f"#!{sys.executable}\nimport re, sys, urllib.request\n{body}")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def test_the_window_is_told_where_to_ask_and_ends_with_it(world, tmp_path, monkeypatch):
    monkeypatch.setattr(window, "viewer", lambda: stand_in(tmp_path, """
text = open(sys.argv[1]).read()
assert "secret" not in sys.argv[1]
back = re.search(r'backend: "([^"]+)"', text).group(1)
urllib.request.urlopen(back + "/view").read()
urllib.request.urlopen(back + "/off", data=b"").read()
"""))
    assert window.run(window.Desk(world.prefix)) == 0 and world.did == ["off"]


def test_closing_the_window_does_not_break_off_a_removal(world, tmp_path, monkeypatch):
    def slowly(prefix):
        time.sleep(1)
        world.did.append("removed")
        return ""
    monkeypatch.setattr(app, "remove", slowly)
    monkeypatch.setattr(window, "viewer", lambda: stand_in(tmp_path, """
import http.client
port, secret = re.search(r'127.0.0.1:(\\d+)/([^"]+)"', open(sys.argv[1]).read()).groups()
urllib.request.urlopen(f"http://127.0.0.1:{port}/{secret}/ask-remove", data=b"").read()
c = http.client.HTTPConnection("127.0.0.1", int(port)); c.request("POST", f"/{secret}/remove"); __import__("time").sleep(.3)
"""))
    window.run(window.Desk(world.prefix))
    assert world.did == ["removed"]


@pytest.mark.parametrize("body", ["sys.exit(1)", "open('/nonexistent')"])
def test_a_desktop_that_cannot_draw_it_gets_the_plain_windows(world, tmp_path, monkeypatch, body):
    monkeypatch.setattr(window, "viewer", lambda: stand_in(tmp_path, body))
    assert window.run(window.Desk(world.prefix)) is None
    monkeypatch.setattr(window, "viewer", lambda: None)
    assert window.run(window.Desk(world.prefix)) is None


def test_the_drawing_needs_nothing_but_qtquick():
    text = (ROOT / "scripts" / "ui" / "Main.qml").read_text()
    assert set(re.findall(r"^import (\S+)", text, re.M)) == {"QtQuick", "QtQuick.Window"}
