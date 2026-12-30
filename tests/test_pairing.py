"""Pairing: who gets in, who does not, and that the code itself never gets into the stream."""
import http.client
import json
import os
import stat
import struct
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

import capture_request  # noqa: E402
import pairing  # noqa: E402
import streamframe as vs  # noqa: E402

SAFARI = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
          "Version/27.0 Safari/605.1.15")


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


class FakeScreen:
    def __init__(self, works=True):
        self.works, self.codes, self.cleared, self.busy = works, [], 0, False

    def show(self, code, who):
        self.codes.append((code, who))
        return self.works

    def clear(self):
        self.cleared += 1


@pytest.fixture
def pair(tmp_path):
    clock, screen = Clock(), FakeScreen()
    p = pairing.Pairing(str(tmp_path / "paired.json"), screen, clock, log=lambda *a: None)
    p.clock = clock
    return p


def wrong(code):
    return f"{(int(code) + 1) % 10 ** 6:06d}"


# --------------------------------------------------------------- the code


def test_the_right_code_makes_a_device_that_is_remembered(pair):
    asked = pair.start("Safari on Mac", "192.168.0.10")
    code, who = pair.screen.codes[0]
    assert asked["seconds"] == pairing.VALID_FOR          # until then the page may offer the field
    assert asked["shown"] and len(code) == 6 and "Safari on Mac" in who and code not in json.dumps(asked)
    secret = pair.confirm(asked["id"], f" {code[:3]} {code[3:]} ")
    assert pair.known(secret) and pair.screen.cleared == 1
    text = Path(pair.path).read_text()
    assert secret not in text and stat.S_IMODE(os.stat(pair.path).st_mode) == 0o600     # only its hash is kept
    again = pairing.Pairing(pair.path)
    assert again.known(secret) == pair.devices()[0]["id"] and not again.known(secret + "x") and not again.known("")
    assert again.forget(pair.devices()[0]["id"]) and not again.known(secret)
    assert not pairing.Pairing(pair.path).known(secret)


def test_a_code_is_good_once_and_only_for_the_one_who_asked(pair):
    asked = pair.start("a", "1")
    code = pair.screen.codes[0][0]
    with pytest.raises(pairing.Refused):
        pair.confirm("somebody else", code)               # read off the screen by another viewer
    pair.confirm(asked["id"], code)
    with pytest.raises(pairing.Refused):
        pair.confirm(asked["id"], code)


def test_guessing_ends_after_five_and_asking_again_takes_longer_and_longer(pair):
    waits = []
    for _ in range(8):
        while True:
            try:
                asked = pair.start("a", "1")
                break
            except pairing.Refused as exc:
                waits.append(round(exc.wait))
                pair.clock.now += exc.wait + .1
        code = pair.screen.codes[-1][0]
        for _ in range(pairing.GUESSES):
            with pytest.raises(pairing.Refused):
                pair.confirm(asked["id"], wrong(code))
        with pytest.raises(pairing.Refused):
            pair.confirm(asked["id"], code)               # the right one, too late
    assert waits == [60, 120, 240, 480, 900]
    assert not pair.devices()


def test_a_code_runs_out_and_one_is_asked_for_at_a_time(pair):
    asked = pair.start("a", "1")
    with pytest.raises(pairing.Refused) as busy:
        pair.start("b", "2")
    assert 0 < busy.value.wait <= pairing.VALID_FOR
    pair.clock.now += pairing.VALID_FOR + 1
    pair.tick()
    assert pair.screen.cleared == 1 and pair.current() is None
    with pytest.raises(pairing.Refused):
        pair.confirm(asked["id"], pair.screen.codes[0][0])
    pair.start("b", "2")


@pytest.mark.parametrize("text", ["", "{", "[]", '{"devices": 5}', '{"devices": [{"hash": "x"}]}', '{"devices": [null]}'])
def test_a_broken_file_pairs_nobody(tmp_path, text):
    (tmp_path / "p.json").write_text(text)
    assert pairing.Pairing(str(tmp_path / "p.json")).devices() == []


def test_browsers_get_a_name_a_person_recognises():
    assert pairing.device_name(SAFARI) == "Safari on Mac"
    assert pairing.device_name("Mozilla/5.0 (iPhone; CPU iPhone OS 26_0 like Mac OS X) CriOS/140 Safari/604.1") == "Chrome on iPhone"
    assert pairing.device_name("curl/8") == "a device"


# --------------------------------------------------------------- not in the stream


class FakeRing:
    """A compositor that goes on capturing unless the request says to rest."""

    def __init__(self, want, takes_requests=True):
        self.want, self.takes_requests, self._n = want, takes_requests, 1

    def open(self):
        return True

    def newest(self):
        active = struct.unpack_from(capture_request.FORMAT, Path(self.want).read_bytes())[3]
        self._n += 1 if active or not self.takes_requests else 0
        return self._n


def program(tmp_path, body):
    path = tmp_path / "sfcode"
    path.write_text(f"#!{sys.executable}\nimport os, signal, sys, time\n{body}")
    path.chmod(0o755)
    return str(path)


def screen(tmp_path, body, **ring):
    request = capture_request.CaptureRequest(str(tmp_path / "want"))
    request.ask(60, 100, (0, 0, 1, 1))
    return pairing.Screen(program(tmp_path, body), request, FakeRing(request.path, **ring), log=lambda *a: None), request


def capturing(request):
    return struct.unpack_from(capture_request.FORMAT, Path(request.path).read_bytes())[3] == 1


def test_nothing_is_captured_while_the_code_shows(tmp_path):
    want = tmp_path / "want"
    s, request = screen(tmp_path, f"""
seen = open({str(want)!r}, "rb").read()
open({str(tmp_path / "seen")!r}, "wb").write(seen)
open({str(tmp_path / "text")!r}, "w").write(sys.stdin.read())
signal.signal(signal.SIGTERM, lambda *a: (time.sleep(.3), open({str(tmp_path / "left")!r}, "w"), os._exit(0)))
print("shown", flush=True)
time.sleep(30)
""")
    try:
        assert capturing(request) and s.show("123456", "Safari on Mac")
        assert (tmp_path / "text").read_text() == "123456\nSafari on Mac\n"
        assert struct.unpack_from(capture_request.FORMAT, (tmp_path / "seen").read_bytes())[3] == 0    # stopped before
        request.ask(30, 200, (0, 0, .5, 1))                      # an encoder that starts meanwhile does not undo it
        time.sleep(.7)
        assert s.busy and not capturing(request)
        s.clear()
        while not (tmp_path / "left").exists():
            assert not capturing(request)
            time.sleep(.01)
        assert not capturing(request)                            # a moment longer, for frames on their way
        for _ in range(100):
            if capturing(request):
                break
            time.sleep(.05)
        assert capturing(request) and not s.busy
    finally:
        s.clear()
        request.close()


def test_a_capture_that_cannot_be_stopped_keeps_the_code_out_of_the_headset(tmp_path):
    s, request = screen(tmp_path, f"open({str(tmp_path / 'ran')!r}, 'w')", takes_requests=False)
    assert not s.show("123456", "x") and not (tmp_path / "ran").exists() and capturing(request)
    request.close()


@pytest.mark.parametrize("body", ["sys.exit(4)", "print('no', flush=True); time.sleep(30)", "time.sleep(30)"])
def test_a_code_that_does_not_show_gives_the_stream_back(tmp_path, monkeypatch, body):
    monkeypatch.setattr(pairing, "ANSWERS_IN", .5)
    s, request = screen(tmp_path, body)
    assert not s.show("123456", "x") and capturing(request) and not s.busy
    request.close()


# --------------------------------------------------------------- over HTTP


class Enc:
    lens = False
    request = None
    started_at = 0

    def __getattr__(self, name):
        return lambda *a, **k: {} if name == "status" else 0


@pytest.fixture
def site(tmp_path, monkeypatch):
    cfg = vs.Config(hls_dir=str(tmp_path), settings=str(tmp_path / "s.json"), record=str(tmp_path / "rec"))
    (tmp_path / "rec").mkdir()
    (tmp_path / "rec" / "rec-1.mp4").write_bytes(b"private")
    p = pairing.Pairing(str(tmp_path / "paired.json"), FakeScreen(), log=lambda *a: None)
    changed = []

    class Runtime:
        def describe(self):
            return {"settings": {"fps": 60}}

        def change(self, payload):
            changed.append(payload)
            return {"settings": payload}

    for name, value in {"cfg": cfg, "enc": Enc(), "pairing": p, "runtime": Runtime(), "gaze": None, "gaze_rec": None}.items():
        monkeypatch.setattr(vs.Handler, name, value, raising=False)
    srv = vs.Server(("127.0.0.1", 0), vs.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def ask(method, path, body=None, host="192.168.0.10", **headers):
        """As a viewer on the network would, unless `host` says it came from the headset."""
        c = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
        c.request(method, path, json.dumps(body) if body is not None else None,
                  {"Host": f"{host}:{srv.server_port}", "User-Agent": SAFARI, **{k.replace("_", "-"): v for k, v in headers.items()}})
        r = c.getresponse()
        raw = r.read()
        c.close()
        return r.status, (json.loads(raw) if raw[:1] == b"{" else raw), r.headers.get("Set-Cookie", "")

    ask.pairing, ask.cfg, ask.changed = p, cfg, changed
    yield ask
    srv.shutdown()
    srv.server_close()


def test_a_stranger_watches_but_changes_nothing(site):
    code, seen, _ = site("GET", "/api/settings")
    assert code == 200 and seen["control"] is False and seen["devices"] == []
    for method, path, body in (("POST", "/api/settings", {"mic": True}), ("GET", "/recordings", None),
                               ("GET", "/recordings/rec-1.mp4", None), ("HEAD", "/recordings/rec-1.mp4", None),
                               ("GET", "/gaze.csv", None), ("POST", "/api/pair/forget", {"device": "x"})):
        assert site(method, path, body)[0] == 403, path
    assert site("GET", "/api/pair/code")[0] == 403
    assert site("POST", "/api/settings", {"mic": True}, Cookie=f"{pairing.COOKIE}=guess")[0] == 403
    assert not site.changed


@pytest.mark.parametrize("path", ["/gaze.csv", "/gaze%2Ecsv", "/./gaze.csv", "//gaze.csv", "/x/../gaze.csv", "/gaze.csv/", "/gaze.csv?a=1",
                                  "/", "/clips/", "/clips/gaze.csv", "/recordings%2Frec-1.mp4", "/gaze.csv%00.m3u8", "/../gaze.csv/live.m3u8"])
def test_no_spelling_of_a_path_gets_the_gaze_file(site, tmp_path, path):
    site.cfg.gaze_csv = "auto"
    (tmp_path / "gaze.csv").write_text("where the wearer looked")
    for method in ("GET", "HEAD"):
        code, body, _ = site(method, path)
        assert b"where the wearer" not in (body if isinstance(body, bytes) else json.dumps(body).encode())
        assert path == "/" or code in (403, 404)


def test_viewers_still_get_the_delayed_stream(site, tmp_path):
    (tmp_path / "live.m3u8").write_text("#EXTM3U\n#EXTINF:1,\nlive1.ts\n")
    (tmp_path / "live1.ts").write_bytes(b"G" * 188)
    assert b"live1.ts" in site("GET", "/live.m3u8?t=5")[1] and site("GET", "/live1.ts")[1] == b"G" * 188
    assert site("GET", "/clips")[0] == 403


def test_pairing_opens_the_settings_for_that_device_only(site):
    code, asked, _ = site("POST", "/api/pair/start", {})
    shown = site.pairing.screen.codes[0]
    assert code == 200 and shown[1].startswith("Safari on Mac")
    assert site("POST", "/api/pair", {"id": asked["id"], "code": wrong(shown[0])})[0] == 409
    code, _, cookie = site("POST", "/api/pair", {"id": asked["id"], "code": shown[0]})
    assert code == 200 and "HttpOnly" in cookie and "SameSite=Strict" in cookie
    mine = cookie.split(";")[0]
    assert site("POST", "/api/settings", {"fps": 72}, Cookie=mine)[0] == 200 and site.changed == [{"fps": 72}]
    _, seen, _ = site("GET", "/api/settings", Cookie=mine)
    assert seen["control"] and [d["me"] for d in seen["devices"]] == [True] and "hash" not in seen["devices"][0]
    assert site("GET", "/recordings/rec-1.mp4", Cookie=mine)[1] == b"private"
    assert site("POST", "/api/settings", {"fps": 30})[0] == 403                 # without the cookie
    assert site("POST", "/api/settings", {"fps": 30}, Cookie=mine, Origin="http://evil.example")[0] == 403
    assert site("POST", "/api/pair/forget", {"device": seen["devices"][0]["id"]}, Cookie=mine)[0] == 200
    assert site("POST", "/api/settings", {"fps": 30}, Cookie=mine)[0] == 403


def test_the_headset_itself_needs_no_code_but_a_proxy_on_it_does(site):
    assert site("POST", "/api/settings", {"fps": 30}, host="localhost")[0] == 200
    assert site("POST", "/api/settings", {"fps": 30}, host="localhost", X_Forwarded_For="100.64.0.9")[0] == 403
    assert site("POST", "/api/settings", {"fps": 30}, host="frame.example.ts.net")[0] == 403
    site("POST", "/api/pair/start", {})
    assert site("GET", "/api/pair/code", host="127.0.0.1")[1]["code"] == site.pairing.screen.codes[0][0]


def test_a_resting_stream_is_woken_by_people_only(site, monkeypatch):
    woken = []

    class Rest:
        asleep = True

        def person(self):
            woken.append(1)

    monkeypatch.setattr(vs.Handler, "rest", Rest(), raising=False)
    monkeypatch.setattr(vs.Handler, "ring", vs.FrameRing("/none"), raising=False)
    assert site("GET", "/status?watching=1")[1]["resting"] is True
    code, answer, _ = site("POST", "/whep", {"sdp": "x"})
    assert code == 503 and answer["resting"] and site("GET", "/live.m3u8")[0] == 503 and not woken
    assert site("GET", "/wake")[1] == {"waking": False} and not woken          # an RTSP player reconnecting
    site("GET", "/")
    assert site("GET", "/live.m3u8?person=1")[0] == 503 and len(woken) == 2


def test_asking_too_often_says_how_long_to_wait(site):
    site("POST", "/api/pair/start", {})
    code, answer, _ = site("POST", "/api/pair/start", {})
    assert code == 429 and answer["wait"] > 0


def test_a_token_or_open_control_leaves_things_as_they_were(site):
    site.cfg.control = "open"
    assert site("POST", "/api/settings", {"fps": 30})[0] == 200
    site.cfg.control, site.cfg.token = "paired", "s3cret"
    assert site("POST", "/api/settings", {"fps": 30})[0] == 401
    assert site("POST", "/api/pair/start", {})[0] == 401
    assert site("POST", "/api/settings?token=s3cret", {"fps": 30})[0] == 200
