"""Unit tests for the daemon — no GPU, no ffmpeg, no shared memory required."""
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

import streamframe as vs  # noqa: E402

# --------------------------------------------------------------- helpers


def write_ring(path: Path, w: int = 8, h: int = 4) -> int:
    """Create a ring file shaped like the one the Vulkan layer produces."""
    slot = vs.SLOT_HDR + w * h * 4
    with open(path, "wb") as fh:
        fh.write(struct.pack("<IIII", w, h, slot, 1))
        fh.write(b"\0" * (vs.HDR - 16))
        for _ in range(vs.SLOTS):
            fh.write(struct.pack("<QQ", 0, 0) + bytes(w * h * 4))
    return slot


def put_frame(path: Path, slot_size: int, slot: int, seq: int, fill: int, w: int = 8, h: int = 4) -> None:
    with open(path, "r+b") as fh:
        fh.seek(vs.HDR + slot * slot_size)
        fh.write(struct.pack("<QQ", seq, 0))
        fh.write(bytes([fill]) * (w * h * 4))


@pytest.fixture()
def ring_file(tmp_path):
    p = tmp_path / "ring.bin"
    return p, write_ring(p)


# --------------------------------------------------------------- config


def test_mem_suffix():
    assert vs.mem_suffix("4M") == 4 * 1024 * 1024
    assert vs.mem_suffix("2500K") == 2500 * 1024
    assert vs.mem_suffix("1G") == 1024 ** 3
    assert vs.mem_suffix("20000") == 20000


def test_mem_suffix_rejects_garbage_and_ambiguity():
    with pytest.raises(ValueError):
        vs.mem_suffix("fast")
    with pytest.raises(ValueError):          # bare 512 is a missing suffix, not 512 bit/s
        vs.mem_suffix("512")
    with pytest.raises(ValueError):
        vs.mem_suffix("0M")


def test_layout_presets():
    # the crop follows the captured frame: one eye is half of it
    assert vs.Config(layout="mono-flat").filter_chain(1440).startswith("crop=720:720:0:0")
    assert vs.Config(layout="mono-flat").filter_chain(2400).startswith("crop=1200:1200:0:0")
    assert vs.Config(layout="mono-flat-right").filter_chain(2400).startswith("crop=1200:1200:1200:0")
    assert vs.Config(layout="stereo").filter_chain() is None
    assert vs.Config(layout="mono-flat", vf="null").filter_chain() == "null"


def test_unknown_layout_is_an_error():
    with pytest.raises(ValueError):
        vs.Config(layout="nope").filter_chain()


# --------------------------------------------------------------- encoder


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def encoder(cfg):
    return vs.Encoder(cfg, vs.FrameRing("/nonexistent"))


def after(cmd, flag):
    return cmd[cmd.index(flag) + 1]


def test_mux_cmd_writes_the_playlist():
    cfg = vs.Config(hls_dir="/tmp/x", bitrate="4M", fps=60)
    cmd = encoder(cfg).mux_cmd(5, 0.0)
    assert cmd[-1] == "/tmp/x/live.m3u8"
    assert cmd[len(cmd) - 1 - cmd[::-1].index("-f") + 1] == "hls"
    assert "tee" not in cmd and after(cmd, "-start_number") == "5"
    assert after(cmd, "-c:v") == "copy"                   # one encode, however many outputs


def test_video_cmd_serves_the_live_path_and_the_muxer():
    cfg = vs.Config(bitrate="4M", fps=60)
    cmd = encoder(cfg).video_cmd(1440, 1440, 0.0, 5004)
    live, copy = cmd[-1].split("|")
    assert live.startswith("[f=rtp:") and "rtp://127.0.0.1:5004?" in live
    assert copy.startswith("[f=mpegts:") and copy.endswith("pipe:1")
    # a dead muxer must not take the live picture with it, a slow one must not hold it up
    assert "onfail=ignore" in live and "onfail=ignore" in copy
    assert "use_fifo=0" in live and after(cmd, "-use_fifo") == "1"
    assert after(cmd, "-bufsize") == str(8 * 1024 * 1024)


def test_video_cmd_without_webrtc_only_feeds_the_muxer():
    cmd = encoder(vs.Config(rtsp_url="")).video_cmd(1440, 720, 0.0, None)
    assert "rtp://" not in cmd[-1] and cmd[-1].endswith("pipe:1")


def test_segment_numbers_keep_growing(tmp_path):
    for name in ("live3.ts", "live7.ts", "live.m3u8", "index.html"):
        (tmp_path / name).write_bytes(b"")
    cfg = vs.Config(hls_dir=str(tmp_path))
    enc = vs.Encoder(cfg, vs.FrameRing("/nonexistent"))
    assert enc._segment_base() == 8
    # within a session the next base is pushed past the whole window, even if files vanish
    enc._seq_no = enc._segment_base() + cfg.hls_window + 2
    for f in tmp_path.glob("live*"):
        f.unlink()
    assert enc._segment_base() == 8 + cfg.hls_window + 2


def test_ensure_starts_exactly_one_supervisor(tmp_path, monkeypatch):
    cfg = vs.Config(hls_dir=str(tmp_path))
    enc = vs.Encoder(cfg, vs.FrameRing("/nonexistent"))
    started = []

    def fake_session():
        started.append(time.time())
        time.sleep(0.4)
        return 0

    monkeypatch.setattr(enc, "_run_session", fake_session)
    threads = [threading.Thread(target=enc.ensure) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    time.sleep(0.2)
    assert len(started) == 1              # no second supervisor, no second ffmpeg
    enc.shutdown()


def test_restart_counter_counts_consecutive_failures_only(tmp_path, monkeypatch):
    cfg = vs.Config(hls_dir=str(tmp_path))
    enc = vs.Encoder(cfg, vs.FrameRing("/nonexistent"))
    runs = []

    def instant_fail():
        runs.append(1)
        return 1

    monkeypatch.setattr(enc, "_run_session", instant_fail)
    enc.ensure()
    time.sleep(1.5)
    enc.stop()
    assert enc.restarts >= 1
    enc.shutdown()


# --------------------------------------------------------------- ring


def test_ring_header_and_latest(ring_file):
    path, slot = ring_file
    ring = vs.FrameRing(str(path))
    assert ring.open() is True
    assert (ring.width, ring.height, ring.slot_size) == (8, 4, slot)

    # nothing written yet: no slot is newer than 0
    seq, data = ring.latest(0, 8 * 4 * 4)
    assert seq == 0 and data is None
    ring.close()


def test_ring_reads_newest_slot(ring_file):
    path, slot = ring_file
    ring = vs.FrameRing(str(path))
    assert ring.open()

    put_frame(path, slot, 0, 10, 0x11)
    put_frame(path, slot, 1, 11, 0x22)

    seq, data = ring.latest(0, 8 * 4 * 4)
    assert seq == 11 and data[0] == 0x22
    # asking again with the same seq returns no new frame
    seq2, data2 = ring.latest(seq, 8 * 4 * 4)
    assert seq2 == seq and data2 is None
    ring.close()


def test_ring_detects_recreated_inode(tmp_path):
    """A compositor restart shm_unlink()s the ring: same path, different file."""
    path = tmp_path / "ring.bin"
    write_ring(path, 8, 4)
    ring = vs.FrameRing(str(path))
    assert ring.open() and not ring.stale()

    path.unlink()
    write_ring(path, 16, 8)
    assert ring.stale() is True
    assert ring.open() is True
    assert (ring.width, ring.height) == (16, 8)
    assert ring.stale() is False
    ring.close()


def test_ring_open_does_not_leak_fds(tmp_path):
    broken = tmp_path / "broken.bin"
    broken.write_bytes(b"")                       # empty file: mmap() raises
    before = len(os.listdir("/dev/fd")) if os.path.isdir("/dev/fd") else 0
    for _ in range(50):
        assert vs.FrameRing(str(broken)).open() is False
    if before:
        assert len(os.listdir("/dev/fd")) <= before + 2


def test_ring_fps_measurement(ring_file):
    path, slot = ring_file
    ring = vs.FrameRing(str(path))
    assert ring.open()
    assert 0 <= ring.fps(sample=0.02) < 1e6
    ring.close()


def test_ring_missing_file():
    assert vs.FrameRing("/nonexistent/ring").open() is False


# --------------------------------------------------------------- http


class FakeEncoder:
    def __init__(self):
        self.calls = 0
        self.quality = vs.quality.Quality()
        self.age = 60.0

    def uptime(self):
        return self.age

    def ensure(self):
        self.calls += 1

    def status(self):
        return {"encoder": False, "restarts": 0, "sessions": 0, "last_exit": None,
                "last_error": "", "frames": 0, "layout": "mono-flat",
                "bitrate": "4M", "readers": 2}

    def readers(self):
        return 2

    def alive(self):
        return False

    def stop(self, wait: float = 0.0):
        pass

    last_error = ""


class FakeRing:
    last_seq = 314
    torn = 2

    def fps(self):
        return 37.5

    def age(self):
        return 0.4


@pytest.fixture()
def server(tmp_path):
    cfg = vs.Config(hls_dir=str(tmp_path), page="<html>page __TOKEN__</html>")
    enc = FakeEncoder()
    vs.Handler.cfg, vs.Handler.enc, vs.Handler.ring = cfg, enc, FakeRing()
    vs.Handler.runtime = vs.Runtime(cfg, enc, FakeRing())
    srv = vs.Server(("127.0.0.1", 0), vs.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    yield base, cfg, enc
    srv.shutdown()
    srv.server_close()


def get(url, timeout=5, headers=None, method=None):
    req = urllib.request.Request(url, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def test_healthz(server):
    base, _, _ = server
    code, body, _ = get(base + "/healthz")
    assert code == 200 and json.loads(body)["ok"] is True
    assert json.loads(body)["version"] == vs.VERSION


def test_a_request_that_is_not_http_gets_an_answer(server, capfd):
    base, _, _ = server
    with socket.create_connection(("127.0.0.1", int(base.rsplit(":", 1)[1])), timeout=3) as conn:
        conn.sendall(b"\x16\x03\x01 what is this\r\n\r\n")
        answer = b""
        while chunk := conn.recv(4096):               # until the server hangs up; the page comes in pieces
            answer += chunk
    assert b"400" in answer and "Traceback" not in capfd.readouterr().err


def test_version_tracks_changelog():
    """The number a bug report quotes has to be the number in the changelog."""
    released = re.findall(r"^## \[([0-9]+\.[0-9]+\.[0-9]+)\]",
                          (ROOT / "CHANGELOG.md").read_text(), re.M)
    assert released, "no released version in CHANGELOG.md"
    assert released[0] == vs.VERSION, f"CHANGELOG says {released[0]}, code says {vs.VERSION}"


def test_version_flag(capsys):
    try:
        vs.build_config(["--version"])
    except SystemExit as exc:
        assert exc.code == 0
    assert capsys.readouterr().out.strip() == f"streamframe {vs.VERSION}"


def test_status_payload(server):
    base, _, enc = server
    code, body, _ = get(base + "/status?watching=1")
    payload = json.loads(body)
    assert code == 200
    assert payload["fps"] == 37.5 and payload["readers"] == 2 and payload["layout"] == "mono-flat"
    assert enc.calls == 1          # the page asks like this, and that wakes the encoder


def test_page_gets_substitutions(server):
    base, cfg, _ = server
    cfg.token = ""
    code, body, _ = get(base + "/")
    html = body.decode()
    assert code == 200 and "Stream Frame" in html
    assert "__TOKEN__" not in html and "__WEBRTC__" not in html   # placeholders replaced


def test_head_on_page_does_not_list_the_directory(server):
    base, _, _ = server
    code, body, headers = get(base + "/", method="HEAD")
    assert code == 200
    assert headers["Content-Type"].startswith("text/html")
    assert body == b""                       # HEAD never carries a body


def test_token_required(server):
    base, cfg, _ = server
    cfg.token = "s3cret"
    assert get(base + "/status")[0] == 401
    assert get(base + "/status?token=nope")[0] == 401
    code, body, _ = get(base + "/status?token=s3cret")
    assert code == 200 and json.loads(body)["encoder"] is False
    # bearer header works too
    assert get(base + "/status", headers={"Authorization": "Bearer s3cret"})[0] == 200


def test_wake_works_without_token(server):
    base, cfg, enc = server
    cfg.token = "s3cret"
    before = enc.calls
    code, body, _ = get(base + "/wake")
    assert code == 200 and json.loads(body)["waking"] is True
    assert enc.calls == before + 1           # MediaMTX runOnDemand can wake a token-protected daemon


def test_beacon_writes_log_and_strips_newlines(server):
    base, _, _ = server
    log = Path("/tmp/streamframe-client.log")
    before = log.read_text().count("\n") if log.exists() else 0
    code, _, _ = get(base + "/log?e=stalled%0Aforged%20line")
    assert code == 204
    text = log.read_text()
    assert text.count("\n") == before + 1     # injected newline did not create a second entry


def test_segment_range_request(server):
    base, cfg, _ = server
    payload = bytes(range(200))
    (Path(cfg.hls_dir) / "live5.ts").write_bytes(payload)
    code, body, headers = get(base + "/live5.ts", headers={"Range": "bytes=10-19"})
    assert code == 206 and body == payload[10:20]
    assert headers["Content-Range"] == "bytes 10-19/200"
    assert headers["Accept-Ranges"] == "bytes"
    # a plain GET still returns everything
    code, body, _ = get(base + "/live5.ts")
    assert code == 200 and body == payload


def test_segment_missing(server):
    base, _, _ = server
    assert get(base + "/live999.ts")[0] == 404


def test_segment_content_type(tmp_path):
    cfg = vs.Config(hls_dir=str(tmp_path), page="x")
    handler = vs.Handler.__new__(vs.Handler)
    handler.cfg = cfg
    assert handler.guess_type(str(tmp_path / "live.m3u8")) == "application/vnd.apple.mpegurl"
    assert handler.guess_type(str(tmp_path / "live1.ts")) == "video/mp2t"


# --------------------------------------------------------------- process


def test_sigterm_exits_promptly(tmp_path):
    """systemctl stop must not hang: shutdown() is invoked off the serve_forever thread."""
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "server" / "streamframe.py"),
         "--port", "0", "--bind", "127.0.0.1", "--hls-dir", str(tmp_path / "hls"),
         "--rtsp-url", "", "--shm", str(tmp_path / "none.bin")],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        time.sleep(1.5)
        assert proc.poll() is None
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=6)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode in (0, -signal.SIGTERM)


# --------------------------------------------------------------- audio


def test_mux_cmd_without_audio_has_no_extra_input():
    cmd = encoder(vs.Config(hls_dir="/tmp/x")).mux_cmd(0, 0.0)
    assert "pulse" not in cmd and "1:a" not in cmd


def test_playlist_gets_aac_and_webrtc_gets_opus():
    """WebRTC drops AAC on the floor and HLS players want nothing else."""
    cmd = encoder(vs.Config(hls_dir="/tmp/x")).mux_cmd(0, 0.0, "spk.monitor", 5006)
    assert cmd[cmd.index("-i", cmd.index("pulse")) + 1] == "spk.monitor"
    live, files = cmd[:cmd.index("rtp") + 2], cmd[cmd.index("rtp") + 2:]
    assert after(live, "-c:a") == "libopus" and live[-1].startswith("rtp://127.0.0.1:5006")
    assert "0:v" not in live                                # the sound output waits for no picture
    assert after(files, "-c:a") == "aac" and files.count("-map") == 2


def test_the_microphone_is_mixed_into_every_copy_of_the_sound():
    enc = encoder(vs.Config(hls_dir="/tmp/x"))
    both = enc.mux_cmd(0, 0.0, "spk.monitor", 5006, "flv", "the-mic")
    assert [both[i + 1] for i, a in enumerate(both) if a == "-i"] == ["pipe:0", "spk.monitor", "the-mic"]
    assert "amix=inputs=2" in after(both, "-filter_complex")
    assert [both[i + 1] for i, a in enumerate(both) if a == "-map"] == ["[live]", "0:v", "[saved]"]
    files = enc.mux_cmd(0, 0.0, "spk.monitor", None, "flv", "the-mic")
    assert "[live]" not in " ".join(files) and [files[i + 1] for i, a in enumerate(files) if a == "-map"] == ["0:v", "[saved]"]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not in PATH")
@pytest.mark.parametrize("live", [None, 5996])
def test_ffmpeg_accepts_the_mix(tmp_path, live):
    enc = encoder(vs.Config(hls_dir=str(tmp_path)))
    cmd = enc.mux_cmd(0, 0.0, "lavfi:sine=frequency=300:duration=2", live, "mpegts", "lavfi:sine=frequency=900:duration=2")
    picture = subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=s=64x64:d=2", "-c:v", "libx264",
                              "-f", "mpegts", "-"], capture_output=True, check=True).stdout
    done = subprocess.run(cmd, input=picture, capture_output=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert list(tmp_path.glob("live*.ts"))


@pytest.mark.parametrize("answer, mic", [("alsa_input.mic", "alsa_input.mic"), ("spk.monitor", None), ("@DEFAULT_SOURCE@", None),
                                         ("", None)])
def test_only_a_real_microphone_counts(monkeypatch, answer, mic):
    monkeypatch.setattr(vs.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, answer + "\n", ""))
    assert vs.resolve_mic() == mic


@pytest.mark.parametrize("works", [True, False])
def test_the_microphone_tells_the_wearer_and_costs_no_picture(ring_file, tmp_path, monkeypatch, works):
    path, _ = ring_file
    enc = vs.Encoder(vs.Config(rtsp_url="", hls_dir=str(tmp_path / "hls"), nice=0, encoder="x264", audio="x", mic=True),
                     vs.FrameRing(str(path)))
    told = []
    monkeypatch.setattr(vs, "tell_wearer", told.append)
    monkeypatch.setattr(vs, "resolve_mic", lambda: "the-mic")
    monkeypatch.setattr(enc, "video_cmd", lambda *a: [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"])
    monkeypatch.setattr(enc, "mux_cmd", lambda start, epoch, audio, opus, container, mic: [
        sys.executable, "-c", "raise SystemExit(1)" if mic and not works else "import time; time.sleep(60)"])
    enc.ensure()
    for _ in range(100):
        time.sleep(0.1)
        if enc.alive() and enc._sound and enc._mic == works and enc.cfg.mic == works and enc.frames > 1:
            break
    state = enc.alive(), enc._sound, enc._mic, enc.cfg.mic
    enc.cfg.mic = enc._mic = False                            # switched off by hand: what was said is still kept
    assert enc.forget_mic() and not enc.forget_mic()
    if works:
        enc.cfg.mic = True
        enc.forget_mic()
    enc.shutdown()
    assert state == (True, True, works, works)                # without it the other sound stays
    assert told == [True, False] and not enc.cfg.mic


def test_no_opus_without_webrtc():
    cmd = encoder(vs.Config(hls_dir="/tmp/x")).mux_cmd(0, 0.0, "spk.monitor", None)
    assert "libopus" not in cmd and after(cmd, "-c:a") == "aac"


def test_frames_are_stamped_with_the_clock_not_numbered():
    """-r numbered frames 1/60 s apart; 55 arriving per second made the picture fall behind the sound,
    and the browser hid that by delaying everything a little more every second."""
    cmd = encoder(vs.Config(fps=60)).video_cmd(1440, 720, 0.0, 5004)
    assert "-r" not in cmd and after(cmd, "-framerate") == "60"
    assert "RTCTIME" in after(cmd, "-vf") and after(cmd, "-fps_mode") == "passthrough"
    assert "n_forced*0.5" in after(cmd, "-force_key_frames")      # by the clock as well, not by count


def test_sound_and_picture_count_from_the_same_moment():
    enc, epoch = encoder(vs.Config(hls_dir="/tmp/x")), 1798572000.25
    video, mux = enc.video_cmd(1440, 720, epoch, 5004), enc.mux_cmd(0, epoch, "spk.monitor", 5006)
    assert int(re.search(r"RTCTIME-(\d+)", after(video, "-vf")).group(1)) == int(epoch * 1e6)
    assert float(after(mux, "-itsoffset")) == -epoch and "-copyts" in mux
    assert "mpegts_copyts=1" in video[-1]


def test_sound_is_read_in_small_pieces():
    cmd = encoder(vs.Config(hls_dir="/tmp/x")).mux_cmd(0, 0.0, "spk.monitor", 5006)
    assert int(after(cmd, "-fragment_size")) <= 48000 * 4 // 50        # 20 ms at the most


class PipeProc:
    """An ffmpeg that only remembers when it was handed what."""

    def __init__(self):
        self.got, self.stdin, self.returncode = [], self, None
        self.closed = False

    def write(self, data):
        self.got.append((time.monotonic(), bytes(data[:4])))

    def close(self):
        self.closed = True

    def poll(self):
        return None

    def wait(self, timeout=None):
        return 0


def run_feeder(cfg, ring_path, act):
    ring = vs.FrameRing(str(ring_path))
    assert ring.open()
    enc, proc = vs.Encoder(cfg, ring), PipeProc()
    enc._want.set()
    out = {}
    worker = threading.Thread(target=lambda: out.update(rc=enc._feed(proc, 8 * 4 * 4)))
    worker.start()
    try:
        act()
    finally:
        enc._shutdown.set()
        worker.join(timeout=3)
    assert not worker.is_alive()
    return proc, enc, out


def test_a_new_frame_is_written_at_once_and_only_once(ring_file):
    path, slot = ring_file
    landed = []

    def act():
        for seq in range(1, 9):
            put_frame(path, slot, seq % 3, seq, seq)
            landed.append(time.monotonic())
            time.sleep(0.03)

    proc, _, _ = run_feeder(vs.Config(fps=60), path, act)
    firsts = {}
    for at, head in proc.got:
        firsts.setdefault(head[0], []).append(at)
    assert all(len(firsts[seq]) == 1 for seq in range(1, 8))       # no duplicates while frames arrive
    waits = sorted(firsts[seq][0] - landed[seq - 1] for seq in range(1, 8))
    assert waits[len(waits) // 2] < 0.012                          # used to be up to a whole 60 Hz tick


def test_a_still_picture_is_repeated_slowly(ring_file):
    path, slot = ring_file
    put_frame(path, slot, 1, 1, 7)
    proc, _, _ = run_feeder(vs.Config(fps=60), path, lambda: time.sleep(0.65))
    assert 4 <= len(proc.got) <= 9                                 # 39 full encodes of nothing before


def test_a_ring_with_another_size_restarts_the_encoder(ring_file):
    path, _ = ring_file
    ring = vs.FrameRing(str(path))
    assert ring.open()
    enc, proc, out = vs.Encoder(vs.Config(fps=60), ring), PipeProc(), {}
    enc._want.set()
    worker = threading.Thread(target=lambda: out.update(rc=enc._feed(proc, 8 * 4 * 4)), daemon=True)
    worker.start()
    path.unlink()
    write_ring(path, 16, 4)
    worker.join(timeout=5)                    # nobody asked it to stop: it has to leave by itself
    ended = not worker.is_alive()
    enc._shutdown.set()
    assert ended and out["rc"] == 0


@pytest.mark.parametrize("source", ["ring", "device"])
def test_a_dead_muxer_ends_the_session(ring_file, tmp_path, source, monkeypatch):
    """HLS, sound and recordings live there; without it only the live picture would be left."""
    path, _ = ring_file
    cfg = vs.Config(rtsp_url="", hls_dir=str(tmp_path / "hls"), nice=0, encoder="x264")
    if source == "device":
        cfg.source = f"v4l2:{path}"
    enc = vs.Encoder(cfg, vs.FrameRing(str(path)))
    monkeypatch.setattr(enc, "video_cmd", lambda *a: [
        sys.executable, "-c", "import sys, time; sys.stdin.buffer.read(); time.sleep(60)"])
    monkeypatch.setattr(enc, "mux_cmd", lambda *a: [sys.executable, "-c", "raise SystemExit(3)"])
    enc.ensure()
    for _ in range(120):
        time.sleep(0.1)
        if enc.sessions >= 2:
            break
    sessions, error = enc.sessions, enc.last_error
    enc.shutdown()
    assert sessions >= 2 and "muxer exited" in error


def test_audio_input_accepts_a_test_tone():
    assert vs.audio_input_args("lavfi:sine=frequency=440") == ["-f", "lavfi", "-i", "sine=frequency=440"]
    tap = vs.audio_input_args("alsa.monitor")
    assert after(tap, "-f") == "pulse" and tap[-2:] == ["-i", "alsa.monitor"]


def test_resolve_audio_off_and_auto(monkeypatch):
    assert vs.resolve_audio(vs.Config(audio="")) is None
    assert vs.resolve_audio(vs.Config(audio="off")) is None

    class R:
        stdout = "alsa_output.pci-0000_00_1f.3.analog-stereo\n"

    monkeypatch.setattr(vs.subprocess, "run", lambda *a, **k: R())
    assert vs.resolve_audio(vs.Config(audio="auto")) == \
        "alsa_output.pci-0000_00_1f.3.analog-stereo.monitor"
    assert vs.resolve_audio(vs.Config(audio="my.monitor")) == "my.monitor"


def test_resolve_audio_survives_missing_pactl(monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError("pactl")

    monkeypatch.setattr(vs.subprocess, "run", boom)
    assert vs.resolve_audio(vs.Config(audio="auto")) is None   # video keeps working


# --------------------------------------------------------------- device source


def test_source_config_and_layout_defaults():
    cfg = vs.build_config(["--source", "v4l2:/dev/video99", "--rtsp-url", ""])
    assert cfg.v4l2_device() == "/dev/video99"
    assert cfg.layout == "passthrough"        # a device is already flat; no fisheye unwarp
    cfg = vs.build_config(["--rtsp-url", ""])
    assert cfg.v4l2_device() is None and cfg.layout == "mono-flat"


def test_source_rejects_nonsense():
    with pytest.raises(SystemExit):
        vs.build_config(["--source", "hdmi0", "--rtsp-url", ""])


def test_video_cmd_for_device_has_no_rawvideo():
    cfg = vs.Config(source="v4l2:/dev/video99", layout="passthrough")
    cmd = encoder(cfg).video_cmd(0, 0, 0.0, 5004)
    assert "v4l2" in cmd and "/dev/video99" in cmd
    assert "rawvideo" not in cmd and "bgra" not in cmd
    assert "scale=-2:720" in after(cmd, "-vf")


def test_device_session_starts_and_stops(tmp_path, monkeypatch):
    dev = tmp_path / "video99"
    dev.write_bytes(b"")
    cfg = vs.Config(hls_dir=str(tmp_path / "hls"), source=f"v4l2:{dev}", layout="passthrough")
    enc = vs.Encoder(cfg, vs.FrameRing("/nonexistent"))
    for part in ("video_cmd", "mux_cmd"):
        monkeypatch.setattr(enc, part, lambda *a, **k: [sys.executable, "-c", "import time; time.sleep(60)"])
    enc.ensure()
    for _ in range(50):
        time.sleep(0.1)
        if enc.alive():
            break
    assert enc.alive() and enc.sessions == 1
    t0 = time.time()
    enc.stop(wait=5)
    assert time.time() - t0 < 6 and not enc.alive()
    enc.shutdown()


def test_device_session_reports_missing_node(tmp_path, monkeypatch):
    cfg = vs.Config(hls_dir=str(tmp_path), source="v4l2:" + str(tmp_path / "nope"),
                    layout="passthrough")
    enc = vs.Encoder(cfg, vs.FrameRing("/nonexistent"))
    enc.ensure()
    for _ in range(40):
        time.sleep(0.1)
        if enc.last_error:
            break
    assert "source device missing" in enc.last_error
    enc.shutdown()


# --------------------------------------------------------------------- gaze


class FakeGaze:
    def info(self):
        return {"available": True, "path": "/dev/shm/eye-server.mmap", "version": 4, "rate": 120.0,
                "samples": 10, "torn_reads": 0, "age": 0.01, "error": ""}

    def latest(self):
        return {"t": 1.0, "sample_time": 5.0, "yaw": 25.0, "pitch": -45.0,
                "yaw_l": 0.0, "pitch_l": 0.0, "yaw_r": 0.0, "pitch_r": 0.0,
                "open_l": 0.7, "open_r": 0.75, "fixation": [0.0, 0.0, -1.0]}


def test_gaze_route_is_honest_when_disabled(server, monkeypatch):
    base, _, _ = server
    monkeypatch.setattr(vs.Handler, "gaze", None)
    code, body, _ = get(base + "/gaze")
    payload = json.loads(body)
    assert code == 200 and payload["available"] is False and payload["error"] == "gaze off"


def test_gaze_route_maps_angles_into_the_flat_image(server, monkeypatch):
    base, cfg, _ = server
    cfg.gaze_fov = "100x90"
    monkeypatch.setattr(vs.Handler, "gaze", FakeGaze())
    code, body, _ = get(base + "/gaze")
    payload = json.loads(body)
    assert code == 200 and payload["available"] is True
    assert payload["fov"] == [100.0, 90.0]
    assert payload["x"] == pytest.approx(0.5)      # 25 deg of a 50 deg half-FOV
    assert payload["y"] == pytest.approx(-1.0)     # clamped at the bottom edge
    code, body, _ = get(base + "/status")
    assert json.loads(body)["gaze"]["available"] is True


def test_gaze_sse_emits_one_event(server, monkeypatch):
    """Read the event stream off a raw socket: no proxy, no urllib buffering in the way."""
    base, _, _ = server
    monkeypatch.setattr(vs.Handler, "gaze", FakeGaze())
    host, port = base.replace("http://", "").split(":")
    with socket.create_connection((host, int(port)), timeout=5) as sock:
        sock.sendall(b"GET /gaze.sse HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        buf, deadline = b"", time.time() + 5
        while time.time() < deadline and b'"yaw":25.0' not in buf:
            try:
                part = sock.recv(512)
            except TimeoutError:
                break
            if not part:
                break
            buf += part
    text = buf.decode(errors="replace")
    assert "HTTP/1.1 200" in text
    assert "text/event-stream" in text
    assert "retry: 1000" in text and '"yaw":25.0' in text


# --------------------------------------------------------------- regressions
# each of these pins a bug found in review; the docstring says what went wrong before


def test_non_ascii_token_is_a_401_not_a_dropped_connection(server):
    """hmac.compare_digest on str raises TypeError for non-ASCII: the request died with no response."""
    base, cfg, _ = server
    cfg.token = "s3cret"
    try:
        assert get(base + "/status?token=%C5%BE")[0] == 401
        assert get(base + "/status?token=s3cret")[0] == 200
        assert get(base + "/status", headers={"Authorization": "Bearer s3cret"})[0] == 200
    finally:
        cfg.token = ""


def test_log_beacon_needs_the_token(server, monkeypatch):
    base, cfg, _ = server
    cfg.token = "s3cret"
    monkeypatch.setattr(vs, "BEACON_LOG", "/tmp/streamframe-test-beacon.log", raising=False)
    try:
        assert get(base + "/log?e=hello")[0] == 401
        assert get(base + "/log?token=s3cret&e=hello")[0] == 204
    finally:
        cfg.token = ""


def test_log_beacon_rotates_instead_of_filling_tmpfs(server, monkeypatch, tmp_path):
    base, _, _ = server
    big = tmp_path / "client.log"
    big.write_bytes(b"x" * 4096)
    monkeypatch.setattr(vs, "BEACON_MAX_BYTES", 1024)
    monkeypatch.setattr(vs, "BEACON_LOG", str(big), raising=False)
    assert get(base + "/log?e=" + "a" * 50)[0] == 204
    assert (tmp_path / "client.log.1").exists()
    assert Path(str(big)).stat().st_size < 4096


def test_range_past_the_end_is_416(server):
    """bytes=999999- used to be answered with the whole segment, still labelled 206."""
    base, cfg, _ = server
    (Path(cfg.hls_dir) / "live7.ts").write_bytes(bytes(range(50)))
    code, _, headers = get(base + "/live7.ts", headers={"Range": "bytes=999999-"})
    assert code == 416
    assert headers["Content-Range"] == "bytes */50"


def test_head_on_the_event_stream_returns_no_stream(server, monkeypatch):
    base, _, _ = server
    monkeypatch.setattr(vs.Handler, "gaze", FakeGaze())
    code, body, headers = get(base + "/gaze.sse", method="HEAD")
    assert code == 200 and body == b""
    assert headers["Content-Type"].startswith("text/event-stream")


def test_ring_refuses_a_frame_overwritten_during_the_copy(ring_file, monkeypatch):
    """A writer that bumps seq after memcpy means a frame can be half old, half new."""
    path, slot = ring_file
    put_frame(path, slot, 0, 5, fill=7)
    ring = vs.FrameRing(str(path))
    assert ring.open()
    calls = {"n": 0}

    def moving_sequence(_slot):
        calls["n"] += 1
        return 5 if calls["n"] <= vs.SLOTS else 6        # the counter moves on the re-check

    monkeypatch.setattr(ring, "_seq", moving_sequence)
    seq, data = ring.latest(0, 8 * 4 * 4)
    assert (seq, data) == (0, None)
    assert ring.torn == 1
    ring.close()


# --------------------------------------------------------------- recording


def test_recording_is_one_more_output_of_the_muxer(tmp_path):
    rec = tmp_path / "rec"
    cmd = encoder(vs.Config(record=str(rec))).mux_cmd(0, 0.0)
    assert cmd[len(cmd) - 1 - cmd[::-1].index("-f") + 1] == "tee"
    assert "[f=hls:" in cmd[-1] and "[f=segment:" in cmd[-1] and "segment_format=mp4" in cmd[-1]
    assert str(rec) + "/rec-" in cmd[-1] and "%03d.mp4" in cmd[-1]
    assert rec.is_dir()                       # created before ffmpeg is spawned


def test_no_recording_means_no_mp4():
    assert "%03d.mp4" not in " ".join(encoder(vs.Config()).mux_cmd(0, 0.0))


def test_record_dir_understands_off_auto_and_paths(tmp_path):
    assert vs.Config(record="").record_dir() is None
    assert vs.Config(record="off").record_dir() is None
    assert vs.Config(record="auto").record_dir().endswith("streamframe-recordings")
    assert vs.Config(record=str(tmp_path)).record_dir() == str(tmp_path)


def test_prune_recordings_deletes_the_oldest_but_keeps_the_open_one(tmp_path):
    for i in range(4):
        f = tmp_path / f"rec-20260101-0000{i}-000.mp4"
        f.write_bytes(b"x" * 1000)
        os.utime(f, (1000 + i, 1000 + i))
    (tmp_path / "notes.txt").write_text("not ours")

    removed = vs.prune_recordings(str(tmp_path), 1500)     # room for one chunk only
    assert removed == 3
    left = [f.name for f in tmp_path.glob("rec-*.mp4")]
    assert left == ["rec-20260101-00003-000.mp4"]
    assert (tmp_path / "notes.txt").exists()               # other files are not touched
    assert vs.prune_recordings(str(tmp_path), 0) == 0      # never deletes the last chunk


def test_recordings_route_lists_and_serves_files(server, tmp_path):
    base, cfg, _ = server
    cfg.record = str(tmp_path)
    (tmp_path / "rec-20260101-1200-000.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    (tmp_path / "rec-20260101-1200-001.mp4").write_bytes(b"second")

    code, body, _ = get(base + "/recordings")
    assert code == 200
    listing = json.loads(body)
    assert listing["enabled"] is True and len(listing["files"]) == 2
    assert listing["files"][0]["url"] == "/recordings/rec-20260101-1200-000.mp4"
    assert listing["bytes"] == len(b"\x00\x00\x00\x18ftypmp42") + len(b"second")

    code, body, headers = get(base + "/recordings/rec-20260101-1200-001.mp4")
    assert code == 200 and body == b"second"
    assert headers["Content-Type"] == "video/mp4"
    assert "rec-20260101-1200-001.mp4" in headers["Content-Disposition"]


def test_recordings_route_refuses_paths_outside_the_folder(server, tmp_path):
    base, cfg, _ = server
    cfg.record = str(tmp_path)
    for bad in ("/recordings/..%2Fetc%2Fpasswd", "/recordings/etc-passwd.mp4",
                "/recordings/rec-x-000.txt"):
        assert get(base + bad)[0] == 404


def test_status_reports_the_recording_folder(server, tmp_path):
    base, cfg, _ = server
    cfg.record = str(tmp_path)
    (tmp_path / "rec-1-000.mp4").write_bytes(b"x" * 10)
    status = json.loads(get(base + "/status")[1])
    assert status["record"]["enabled"] is True
    assert status["record"]["files"] == 1 and status["record"]["bytes"] == 10
    assert status["record"]["limit"] == 20 * 1024 ** 3


# --------------------------------------------------------------- picture truth


def test_status_says_how_old_the_picture_is(server):
    base, _, _enc = server
    ring = vs.Handler.ring
    ring.age = lambda: 0.4
    picture = json.loads(get(base + "/status")[1])["picture"]
    assert picture == {"source": "ring", "age": 0.4, "frozen": False, "seq": 314, "torn": 2}

    ring.age = lambda: 7.5
    assert json.loads(get(base + "/status")[1])["picture"]["frozen"] is True


def test_ring_age_is_none_before_the_first_frame(ring_file):
    path, _slot = ring_file
    ring = vs.FrameRing(str(path))
    assert ring.open() and ring.age() is None
    ring.close()


# --------------------------------------------------------------- cpu budget


def test_video_cmd_honours_the_thread_limit():
    cfg = vs.Config(rtsp_url="", threads=3)
    cmd = vs.Encoder(cfg, vs.FrameRing("/nonexistent")).video_cmd(1440, 720, 0.0, 5004)
    assert cmd[cmd.index("-threads") + 1] == "3"


def test_ffmpeg_is_niced_so_the_game_wins():
    nice = vs.Encoder._nice(["ffmpeg", "-x"], 10)
    assert nice == ["nice", "-n", "10", "ffmpeg", "-x"]
    assert vs.Encoder._nice(["ffmpeg"], 0) == ["ffmpeg"]


def test_bitrate_downgrade_stays_close_to_the_original():
    for value in ("4M", "2500K", "1G", "20M"):
        original = vs.mem_suffix(value)
        shrunk = vs.mem_suffix(vs.fmt_size(int(original * 0.7)))
        assert 0.65 * original <= shrunk <= 0.75 * original


def test_shutdown_lets_the_muxer_finish_its_files(ring_file, tmp_path, monkeypatch):
    """An MP4 without its index is lost. The muxer has a sound input that never ends, so it has to be
    told to stop, and the daemon must not exit before it is done."""
    path, _ = ring_file
    done = tmp_path / "done"
    enc = vs.Encoder(vs.Config(rtsp_url="", hls_dir=str(tmp_path / "hls"), nice=0), vs.FrameRing(str(path)))
    monkeypatch.setattr(enc, "video_cmd", lambda *a: [
        sys.executable, "-c", "import sys; sys.stdin.buffer.read()"])
    monkeypatch.setattr(enc, "mux_cmd", lambda *a: [sys.executable, "-c", (
        "import signal, sys, time\n"
        f"def bye(*_): time.sleep(0.5); open({str(done)!r}, 'w').close(); sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, bye)\nprint('up', file=sys.stderr, flush=True)\ntime.sleep(60)")])
    enc.ensure()
    for _ in range(50):
        time.sleep(0.1)
        if enc.frames > 1:
            break
    time.sleep(0.5)                           # let the fake muxer install its handler
    assert enc.alive()
    enc.shutdown()
    assert done.exists() and not enc.alive()


def test_recordings_marks_the_chunk_that_is_still_written(server, tmp_path):
    base, cfg, enc = server
    cfg.record = str(tmp_path)
    (tmp_path / "rec-1-000.mp4").write_bytes(b"x" * 10)
    (tmp_path / "rec-1-001.mp4").write_bytes(b"y" * 10)
    enc.alive = lambda: True
    files = json.loads(get(base + "/recordings")[1])["files"]
    assert [f["open"] for f in files] == [False, True]
    enc.alive = lambda: False
    files = json.loads(get(base + "/recordings")[1])["files"]
    assert [f["open"] for f in files] == [False, False]


# --------------------------------------------------------------- settings endpoint


def post(url, payload, timeout=5):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    req = urllib.request.Request(url, data=body, method="POST",
                                headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


# --------------------------------------------------------------- other people's web pages


def test_no_other_site_may_read_our_answers(server):
    """"*" let any page open in a browser on this network read the hotspot password."""
    base, _, _ = server
    for path in ("/api/hotspot", "/api/settings", "/status", "/gaze"):
        _, _, headers = get(base + path, headers={"Origin": "http://evil.example"})
        assert "Access-Control-Allow-Origin" not in headers, path


@pytest.mark.parametrize("path", ["/api/settings", "/api/clip", "/whep"])
def test_no_other_site_may_change_anything(server, path):
    base, cfg, _ = server
    before = cfg.gaze
    code, _, _ = get(base + path, method="POST", headers={"Origin": "http://evil.example"})
    assert code == 403 and cfg.gaze == before


def test_the_page_itself_may(server):
    base, _, _ = server
    req = urllib.request.Request(base + "/api/settings", data=b'{"gaze": false}', method="POST",
                                 headers={"Origin": base, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        assert r.status == 200


def test_a_borrowed_domain_name_gets_nothing(server):
    """DNS rebinding: evil.example pointed at the headset would count as its own origin."""
    base, _, _ = server
    for host in ("evil.example", "evil.example:8101", "192.168.0.10.evil.example"):
        assert get(base + "/api/hotspot", headers={"Host": host})[0] == 403, host
    assert get(base + "/api/settings", method="POST",
               headers={"Host": "evil.example", "Origin": "http://evil.example"})[0] == 403


def test_our_own_names_and_addresses_work(server):
    base, cfg, _ = server
    for host in ("192.168.0.10:8101", "10.35.78.1:8101", "100.64.0.1:8101", "[fd7a:115c::1]:8101",
                 "frame", "frame:8101", "frame.local:8101", "frame.tail1234.ts.net", "localhost"):
        assert get(base + "/healthz", headers={"Host": host})[0] == 200, host
    assert get(base + "/healthz", headers={"Host": "tv.example.cz"})[0] == 403
    cfg.allow_host = "tv.example.cz"
    assert get(base + "/healthz", headers={"Host": "tv.example.cz"})[0] == 200


def test_the_installer_sets_the_variable_the_layer_waits_for():
    """They disagreed for a while: a fresh install loaded nothing and said nothing."""
    manifest = json.loads((ROOT / "layer" / "vrcap_layer.json").read_text())["layer"]
    (name, value), = manifest["enable_environment"].items()
    assert f"Environment={name}={value}\n" in (ROOT / "scripts" / "install.sh").read_text()
    (off, value), = manifest["disable_environment"].items()
    assert f"Environment={off}={value}\n" in (ROOT / "scripts" / "capture-off.sh").read_text()


def test_the_publisher_outlives_the_encoder(monkeypatch):
    made = []

    class Push:
        def __init__(self, url, audio, log):
            self.audio, self.closed = audio, False
            made.append(self)

        def start(self):
            pass

        def close(self):
            self.closed = True

    monkeypatch.setattr(vs.rtsp_push, "Publisher", Push)
    enc = encoder(vs.Config())
    first = enc._publisher(True)
    assert enc._publisher(True) is first and not first.closed      # next encoder, same connection
    assert enc._publisher(False) is not first and first.closed     # another set of tracks
    enc._close_push()
    assert made[-1].closed and enc._push is None


def test_the_microphone_alone_does_not_pass_for_the_game(monkeypatch):
    """With the speaker gone the microphone is heard alone; the speaker still has to be looked for."""
    enc = encoder(vs.Config(audio="auto", mic=True))
    monkeypatch.setattr(vs, "sound_works", lambda c: True)
    enc._sound, enc._game_sound, enc._mute_until = True, False, time.monotonic() - 1
    enc._sound_is_due()
    for _ in range(100):
        if enc._sound_back:
            break
        time.sleep(0.01)
    assert enc._sound_is_due()
    enc._game_sound, enc._mute_until = True, 1.0
    assert not enc._sound_is_due() and enc._mute_until == 1.0           # nothing to look for


@pytest.mark.parametrize("sink_is_gone", [False, True])
def test_a_failed_sound_source_comes_back_by_itself(ring_file, tmp_path, monkeypatch, sink_is_gone):
    """While it is broken the picture must not notice; "auto" may not even find a sink to ask for."""
    path, _ = ring_file
    cfg = vs.Config(rtsp_url="", hls_dir=str(tmp_path / "hls"), nice=0, encoder="x264", audio="auto")
    enc = vs.Encoder(cfg, vs.FrameRing(str(path)))
    enc._mute_for = 0.3
    broken = [True]
    monkeypatch.setattr(vs, "resolve_audio", lambda c: None if broken[0] and sink_is_gone else "spk.monitor")
    monkeypatch.setattr(vs, "sound_works", lambda c: not broken[0])
    monkeypatch.setattr(enc, "video_cmd", lambda *a: [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"])
    monkeypatch.setattr(enc, "mux_cmd", lambda start, epoch, audio=None, *a: [
        sys.executable, "-c", "raise SystemExit(1)" if audio and broken[0] else "import time; time.sleep(60)"])

    def until(check):
        for _ in range(100):
            if check():
                return True
            time.sleep(0.1)
        return False

    enc.ensure()
    silent = until(lambda: enc.alive() and enc._mute_until and not enc._sound and enc.frames > 1)
    sessions, frames = enc.sessions, enc.frames
    time.sleep(1.5)                           # several tries while it is still broken
    undisturbed = enc.sessions == sessions and enc.frames > frames
    broken[0] = False
    loud = until(lambda: enc.alive() and enc._sound)
    enc.shutdown()
    assert silent and undisturbed and loud


@pytest.mark.parametrize("pause, sound", [(0.0, False), (0.6, True)])
def test_only_a_real_stop_forgets_that_the_sound_had_failed(ring_file, tmp_path, monkeypatch, pause, sound):
    """A settings change restarts at once and must not trip over the broken device again; after an idle
    stop the next viewer gets sound without waiting for the next try."""
    path, _ = ring_file
    enc = vs.Encoder(vs.Config(rtsp_url="", hls_dir=str(tmp_path / "hls"), nice=0, encoder="x264", audio="x"),
                     vs.FrameRing(str(path)))
    monkeypatch.setattr(enc, "LINGER", 0.2)
    monkeypatch.setattr(vs, "resolve_audio", lambda c: "spk.monitor")
    monkeypatch.setattr(enc, "video_cmd", lambda *a: [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"])
    monkeypatch.setattr(enc, "mux_cmd", lambda *a: [sys.executable, "-c", "import time; time.sleep(60)"])
    enc._mute_until = time.monotonic() + 900

    def run():
        before = enc.sessions
        enc.ensure()
        for _ in range(60):
            time.sleep(0.05)
            if enc.alive() and enc.sessions > before:
                return enc._sound, enc.sessions - before
        return None

    first = run()
    enc.stop(wait=5)
    time.sleep(pause)
    second = run()
    enc.shutdown()
    assert first == (False, 1) and second == (sound, 1)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not in PATH")
def test_sound_works_asks_the_real_ffmpeg():
    assert vs.sound_works(vs.Config(audio="lavfi:sine=frequency=440")) is True
    assert vs.sound_works(vs.Config(audio="lavfi:no_such_source")) is False
    assert vs.sound_works(vs.Config(audio="off")) is False


# --------------------------------------------------------------- what the layer is asked for


def test_the_flat_view_asks_for_a_quarter_of_one_eye():
    shot = vs.views.view("mono-flat", 1080)
    u0, v0, u1, v1 = shot.region
    assert (shot.width, shot.height) == (1920, 1080)
    assert 0 < u0 and u1 < 0.5 and (u1 - u0) * 2 * (v1 - v0) < 0.27
    right = vs.views.view("mono-flat-right", 1080).region
    assert (right[0], right[2]) == (u0 + 0.5, u1 + 0.5)


def test_the_region_holds_every_pixel_of_the_flat_view():
    import math
    u0, v0, u1, v1 = vs.views.view("mono-flat", 720).region
    for px in range(0, 1281, 64):
        for py in range(0, 721, 36):
            x, y = (2 * px / 1280 - 1) * math.tan(math.radians(55)), (2 * py / 720 - 1) * math.tan(math.radians(37.5))
            r = math.hypot(x, y)
            k = math.atan(r) / (math.pi / 2) / r if r else 0
            assert u0 < (x * k + 1) / 4 < u1 and v0 < (y * k + 1) / 2 < v1


def v2_ring(path, generation, w=8, h=4):
    slot = write_ring(path, w, h)
    with open(path, "r+b") as fh:
        fh.seek(16)
        fh.write(struct.pack("<II4fII", 2, generation, 0.1, 0.2, 0.4, 0.8, 4320, 2160))
    return slot


def test_the_encoder_waits_for_the_ring_that_answers_its_request(tmp_path):
    path = tmp_path / "ring"
    v2_ring(path, 1)                                          # what the last viewer watched
    enc = vs.Encoder(vs.Config(shm=str(path), want=str(tmp_path / "want")), vs.FrameRing(str(path)))
    enc.request.generation = 41

    def layer():
        time.sleep(0.3)
        path.unlink()
        v2_ring(path, enc.request.generation)
    threading.Thread(target=layer, daemon=True).start()
    began = time.monotonic()
    assert enc._open_ring(True) and enc.ring.generation == 42 and time.monotonic() - began > 0.25
    enc.request.close()


def test_a_sleeping_compositor_leaves_the_last_picture(tmp_path):
    """Headset off the head: no present, no new ring. Viewers used to see the last frame, and still do."""
    path = tmp_path / "ring"
    v2_ring(path, 7)
    enc = vs.Encoder(vs.Config(shm=str(path), want=str(tmp_path / "want")), vs.FrameRing(str(path)))
    with open(path, "r+b") as fh:
        fh.seek(24)
        fh.write(struct.pack("<4f", 0.05, 0.2, 0.45, 0.8))
    assert enc._open_ring(True)                               # shows more than the flat view needs
    assert not enc._open_ring(False)                          # but not the whole picture x264 wants
    enc.request.close()


def test_a_stop_between_two_attempts_lets_the_layer_rest(tmp_path, monkeypatch):
    want = tmp_path / "want"
    enc = vs.Encoder(vs.Config(shm=str(tmp_path / "none"), want=str(want)), vs.FrameRing(str(tmp_path / "none")))
    monkeypatch.setattr(enc, "LINGER", 0.2)
    active = lambda: want.exists() and struct.unpack_from(vs.capture_request.FORMAT, want.read_bytes())[3]  # noqa: E731
    enc.ensure()
    for _ in range(80):
        time.sleep(0.05)
        if enc.restarts:                                      # the first attempt has failed, the pause is on
            break
    assert enc.restarts and active() == 1
    enc.stop()
    for _ in range(80):
        time.sleep(0.05)
        if active() == 0:
            break
    assert active() == 0
    enc.shutdown()


def test_the_daemon_tells_the_layer_to_rest_when_it_starts(tmp_path):
    port, want = free_port(), tmp_path / "want"
    proc = subprocess.Popen([sys.executable, str(ROOT / "server" / "streamframe.py"), "--port", str(port),
                             "--bind", "127.0.0.1", "--shm", str(tmp_path / "none"), "--want", str(want),
                             "--hls-dir", str(tmp_path / "hls"), "--no-settings", "--rtsp-url", "", "--gaze", "off"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            time.sleep(0.05)
            if want.exists():
                break
        magic, active = struct.unpack_from("<I", want.read_bytes())[0], struct.unpack_from("<I", want.read_bytes(), 16)[0]
        assert magic == vs.capture_request.MAGIC and active == 0
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_x264_width_is_a_setting():
    assert vs.build_config([]).capture_width == 1440
    assert vs.build_config(["--capture-width", "1024"]).capture_width == 1024


def test_an_older_layer_is_taken_as_it_is(tmp_path):
    path = tmp_path / "ring"
    write_ring(path)
    enc = vs.Encoder(vs.Config(shm=str(path), want=str(tmp_path / "want")), vs.FrameRing(str(path)))
    began = time.monotonic()
    assert enc._open_ring(True) and time.monotonic() - began < 0.2
    enc.request.close()


def test_x264_asks_for_the_whole_picture_and_nobody_for_nothing(tmp_path):
    want = tmp_path / "want"
    write_ring(tmp_path / "ring")
    enc = vs.Encoder(vs.Config(shm=str(tmp_path / "ring"), want=str(want)), vs.FrameRing(str(tmp_path / "ring")))
    read = lambda: struct.unpack_from(vs.capture_request.FORMAT, want.read_bytes())  # noqa: E731
    enc._open_ring(False)
    assert read()[3] == 1 and read()[7:11] == (0.0, 0.0, 1.0, 1.0)
    enc.request.rest()
    assert read()[3] == 0
    enc.request.close()


def test_a_ring_elsewhere_leaves_the_real_layer_alone(tmp_path):
    assert vs.Encoder(vs.Config(shm=str(tmp_path / "x")), vs.FrameRing("/x")).request is None
    assert vs.Encoder(vs.Config(), vs.FrameRing("/x")).request.path == vs.WANT_PATH


# --------------------------------------------------------------- quality follows the connection


def test_a_viewer_in_trouble_lowers_the_bitrate_for_the_next_encoder(server):
    base, _, enc = server
    code, _ = post(base + "/api/quality", {"id": "x", "loss": 0.3})
    assert code == 200 and enc.quality.bitrate(10_000_000) < 7_000_000


def test_our_own_restart_is_not_a_weak_connection(server):
    base, _, enc = server
    enc.age = 2.0
    post(base + "/api/quality", {"id": "x", "freezes": 1})
    assert enc.quality.bitrate(10_000_000) == 10_000_000
    enc.age = 30.0
    post(base + "/api/quality", {"id": "x", "freezes": 1})
    assert enc.quality.bitrate(10_000_000) < 10_000_000


def test_a_running_hardware_encoder_is_told_without_a_restart():
    enc = encoder(vs.Config(bitrate="10M"))
    proc = subprocess.Popen(["cat"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    enc._proc, enc._encoder_name, enc.live_bitrate = proc, "hardware", vs.mem_suffix("10M")
    enc.follow_quality()                                   # nothing wrong, nothing said
    enc.quality.report("a", {"loss": 0.5})
    enc.follow_quality()
    said, _ = proc.communicate(timeout=5)
    enc._proc = None
    assert re.fullmatch(rb"bitrate \d+\n", said) and int(said.split()[1]) == enc.live_bitrate < 7_200_000


def test_x264_returns_all_the_way(monkeypatch):
    """The last step up is a small one; skipping it left the encoder at 85 % with nothing to show for it."""
    enc = encoder(vs.Config(bitrate="10M"))
    restarted = []
    monkeypatch.setattr(enc, "alive", lambda: True)
    monkeypatch.setattr(enc, "restart", lambda: restarted.append(1))
    enc._encoder_name, enc.live_bitrate, enc._restarted_at = "x264", int(vs.mem_suffix("10M") * 0.85), -100.0
    enc.follow_quality()
    assert restarted == [1]
    enc.quality.too_slow()                                 # the same holds below a processor's limit
    enc.live_bitrate, enc._restarted_at = int(enc.target_bitrate() * 0.85), -100.0
    enc.follow_quality()
    assert restarted == [1, 1]


def test_adapt_off_means_off():
    enc = encoder(vs.Config(bitrate="10M", adapt=False))
    enc.quality.report("a", {"loss": 0.5})
    assert enc.target_bitrate() == vs.mem_suffix("10M")


def test_a_weak_connection_starts_the_encoder_over_with_a_smaller_picture():
    enc = encoder(vs.Config(bitrate="16M", height=1080, fps=60))
    assert not enc._step_is_due()
    enc.quality.report("a", {"loss": 0.8, "kbps": 3000}, sending=16_000_000)
    assert enc._step_is_due()
    enc.height, enc.fps = enc.target_step()                # what the next session does first
    assert (enc.height, enc.fps) == (720, 30) and not enc._step_is_due()
    cmd = enc.hw_cmd("sfenc", 1.0, 5000)
    assert cmd[cmd.index("--size") + 1] == "1280x720" and cmd[cmd.index("--fps") + 1] == "30"
    cmd = enc.video_cmd(1344, 1344, 1.0, 5000)
    assert "720" in cmd[cmd.index("-vf") + 1] and "1080" not in cmd[cmd.index("-vf") + 1]
    assert cmd[cmd.index("-framerate") + 1] == "30" and enc.status()["height"] == 720


def test_the_size_is_a_fixed_one_without_adapt():
    enc = encoder(vs.Config(bitrate="16M", height=1080, fps=60, adapt=False))
    enc.quality.report("a", {"loss": 0.8, "kbps": 3000}, sending=16_000_000)
    assert enc.target_step() == (1080, 60) and not enc._step_is_due()


# --------------------------------------------------------------- hardware encoder


def fake_helper(tmp_path, code):
    path = tmp_path / "sfenc"
    path.write_text(f"#!/bin/sh\n{code}\n")
    path.chmod(0o755)
    return str(path)


def test_hardware_is_used_only_where_it_can_do_the_job(monkeypatch):
    monkeypatch.setattr(vs, "find_sfenc", lambda: "/x/sfenc")
    assert encoder(vs.Config()).hw_binary() == "/x/sfenc"
    assert encoder(vs.Config(encoder="x264")).hw_binary() is None
    assert encoder(vs.Config(vf="scale=640:360")).hw_binary() is None
    assert encoder(vs.Config(source="v4l2:/dev/video99")).hw_binary() is None
    monkeypatch.setattr(vs, "find_sfenc", lambda: "")
    assert encoder(vs.Config()).hw_binary() is None


def test_hw_cmd_carries_the_settings():
    cmd = encoder(vs.Config(bitrate="8M", fps=72, layout="mono-round")).hw_cmd("/x/sfenc", 12.5, 5004)
    assert after(cmd, "--bitrate") == str(8 * 1024 * 1024) and after(cmd, "--fps") == "72"
    assert after(cmd, "--layout") == "mono-round" and after(cmd, "--rtp") == "5004"


def test_hw_cmd_looks_through_the_lens_only_when_it_is_known():
    enc = encoder(vs.Config(steady="soft", fov=70, level=True))
    assert "--pose" not in enc.hw_cmd("/x/sfenc", 0, None)
    enc.lens = True
    cmd = enc.hw_cmd("/x/sfenc", 0, None)
    assert after(cmd, "--pose") == vs.POSE_PATH and after(cmd, "--fov") == "70"
    assert after(cmd, "--steady") == "0.7" and after(cmd, "--level") == "1"


def test_the_head_is_followed_only_for_the_flat_view(ring_file):
    path, _ = ring_file
    enc = vs.Encoder(vs.Config(shm=str(path), layout="mono-flat"), vs.FrameRing(str(path)))
    did = []
    enc.pose.start, enc.pose.stop = lambda: did.append("start"), lambda: did.append("stop")
    enc.pose.ready = lambda: True
    enc._open_ring(True)
    assert enc.lens and did == ["start"]
    enc.cfg.layout = "stereo"
    enc._open_ring(True)
    assert not enc.lens and did == ["start", "stop"]


def test_the_video_chip_gets_another_chance(tmp_path):
    """Busy for a moment is not broken for the evening: x264 costs the game more than a core."""
    enc = vs.Encoder(vs.Config(shm=str(tmp_path / "x")), vs.FrameRing("/x"))
    answers = tmp_path / "answers"
    enc._hw_path = fake_helper(tmp_path, f"[ -e {answers} ] || exit 1")
    enc._hw_failed, enc._hw_again = True, time.monotonic() + 100
    assert not enc._hw_is_due()                              # not yet
    enc._hw_again = 0.0
    assert not enc._hw_is_due() and enc._hw_again > time.monotonic() + 50      # asked on the side, and not all the time
    time.sleep(0.5)
    assert not enc._hw_is_due() and enc._hw_failed           # still no answer
    answers.touch()
    enc._hw_again = 0.0
    enc._hw_is_due()
    for _ in range(100):
        if enc._hw_back:
            break
        time.sleep(0.02)
    assert enc._hw_is_due() and not enc._hw_failed and not enc._hw_is_due()


def test_a_clock_that_gets_set_starts_the_stream_over(monkeypatch):
    enc = encoder(vs.Config())
    enc._clock = time.time() - time.monotonic()
    assert not enc._clock_was_set()
    real = time.time
    for moved, over in ((0.1, False), (-3600, True), (5, True)):
        monkeypatch.setattr(vs.time, "time", lambda moved=moved: real() + moved)
        assert enc._clock_was_set() is over
        monkeypatch.setattr(vs.time, "time", real)


def test_the_sound_is_followed_to_the_headphones(monkeypatch):
    enc = encoder(vs.Config(audio="auto"))
    sink = ["speaker.monitor"]
    monkeypatch.setattr(vs, "resolve_audio", lambda c: sink[0])
    monkeypatch.setattr(enc, "alive", lambda: True)
    enc._heard, enc._game_sound = ("speaker.monitor", None), True
    enc.follow_sound()
    sink[0] = "headphones.monitor"
    enc.follow_sound()
    assert not enc._sound_back                               # devices come and go while they switch
    sink[0] = None
    enc.follow_sound()
    assert not enc._sound_back                               # no answer is no other device
    sink[0] = "headphones.monitor"
    enc.follow_sound()
    enc.follow_sound()
    assert enc._sound_back and enc._sound_is_due()
    enc._heard = ("headphones.monitor", None)
    enc.follow_sound()
    enc.follow_sound()
    assert not enc._sound_back


def test_asking_for_the_state_wakes_nobody(server, monkeypatch):
    base, _, enc = server
    woken = []
    monkeypatch.setattr(enc, "ensure", lambda: woken.append(1))
    monkeypatch.setattr(vs, "LAST_REQUEST", 0.0)
    for path in ("/status", "/api/settings", "/api/route", "/api/hotspot", "/healthz", "/gaze", "/clips", "/nothing"):
        get(base + path)
    assert not woken and vs.LAST_REQUEST == 0.0
    get(base + "/status?watching=1")
    get(base + "/")
    assert len(woken) == 2 and vs.LAST_REQUEST > 0


def test_the_page_never_touches_storage_unprotected():
    """Forbidden storage throws on the first touch, and the page stayed black."""
    page = (ROOT / "server" / "web" / "index.html").read_text()
    assert page.count("localStorage") == 2 and page.count("try { localStorage") + page.count("try { return localStorage") == 2


def test_a_hardware_encoder_that_fails_hands_over_to_x264(ring_file, tmp_path, monkeypatch):
    path, _ = ring_file
    helper = fake_helper(tmp_path, "exit 1")
    monkeypatch.setattr(vs, "find_sfenc", lambda: helper)
    enc = vs.Encoder(vs.Config(rtsp_url="", hls_dir=str(tmp_path / "hls"), nice=0, shm=str(path)),
                     vs.FrameRing(str(path)))
    monkeypatch.setattr(enc, "video_cmd", lambda *a: [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"])
    monkeypatch.setattr(enc, "mux_cmd", lambda *a: [sys.executable, "-c", "import time; time.sleep(60)"])
    enc.ensure()
    for _ in range(100):
        time.sleep(0.1)
        if enc.alive() and enc._encoder_name == "x264":
            break
    name, alive = enc._encoder_name, enc.alive()
    enc.shutdown()
    assert (name, alive) == ("x264", True)


def test_encoder_report_is_read_from_its_end(tmp_path, monkeypatch):
    enc = encoder(vs.Config())
    report = tmp_path / "progress"
    monkeypatch.setattr(enc, "_progress_path", lambda: str(report))
    assert enc.encoder_fps() == 0.0
    report.write_text("frame=1\nfps=12.0\n" * 5000 + "frame=900\nfps=59.8\nprogress=continue\n")
    assert enc.encoder_fps() == 59.8 and enc._progress("frame") == 900


# --------------------------------------------------------------- webrtc handshake


@pytest.fixture()
def fake_mediamtx(server):
    seen = []

    class Mtx(vs.http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(("POST", self.path, self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(201)
            self.send_header("Content-Type", "application/sdp")
            self.send_header("Location", "/vr/whep/1234-abcd")
            self.send_header("Content-Length", "6")
            self.end_headers()
            self.wfile.write(b"answer")

        def do_DELETE(self):
            seen.append(("DELETE", self.path, b""))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_):
            pass

    srv = vs.Server(("127.0.0.1", 0), Mtx)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    server[1].webrtc_url = f"http://127.0.0.1:{srv.server_address[1]}/vr"
    yield seen
    srv.shutdown()
    srv.server_close()


def test_whep_goes_through_the_daemon(server, fake_mediamtx):
    base, _, enc = server
    req = urllib.request.Request(base + "/whep", data=b"offer", method="POST",
                                 headers={"Content-Type": "application/sdp"})
    with urllib.request.urlopen(req, timeout=5) as r:
        assert (r.status, r.read(), r.headers["Location"]) == (201, b"answer", "/whep/1234-abcd")
    assert enc.calls                                       # a viewer wakes the encoder
    assert get(base + "/whep/1234-abcd", method="DELETE")[0] == 200
    assert fake_mediamtx == [("POST", "/vr/whep", b"offer"), ("DELETE", "/vr/whep/1234-abcd", b"")]
    assert get(base + "/whep/../../v3/config", method="DELETE")[0] == 404


def test_whep_needs_the_token(server, fake_mediamtx):
    base, cfg, _ = server
    cfg.token = "tajne"
    assert get(base + "/whep", method="POST")[0] == 401
    assert get(base + "/whep/1234", method="DELETE")[0] == 401
    assert fake_mediamtx == []


def test_whep_says_when_there_is_no_webrtc_server(server):
    base, cfg, _ = server
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        cfg.webrtc_url = f"http://127.0.0.1:{s.getsockname()[1]}/vr"
    assert get(base + "/whep", method="POST")[0] == 502    # the player falls back at once, no waiting


def test_settings_get_publishes_ranges_and_current_values(server):
    base, cfg, _ = server
    code, body, _ = get(base + "/api/settings")
    payload = json.loads(body)
    assert code == 200
    assert payload["settings"]["bitrate"] == cfg.bitrate
    assert payload["limits"]["bitrate"]["min"] == 1024 ** 2
    assert "stereo" in payload["layouts"]


def test_settings_need_the_token_when_one_is_set(server):
    base, cfg, _ = server
    cfg.token = "s3cret"
    assert get(base + "/api/settings")[0] == 401
    assert post(base + "/api/settings", {"gaze": False})[0] == 401
    assert get(base + "/api/settings?token=s3cret")[0] == 200


def test_hotspot_route_says_so_when_nothing_is_running(server, monkeypatch):
    base, _, _ = server
    monkeypatch.setattr(vs.hotspot, "summary", lambda port, **kw: {"available": False, "url": ""})
    code, body, _ = get(base + "/api/hotspot")
    assert code == 200 and json.loads(body)["available"] is False


def test_hotspot_route_publishes_what_a_phone_needs(server, monkeypatch):
    base, cfg, _ = server
    monkeypatch.setattr(vs.hotspot, "summary", lambda port, **kw: {
        "available": True, "ssid": "frame_test", "password": "pw", "clients": 0,
        "url": f"http://10.35.78.1:{port}/", "wifi_payload": "WIFI:T:WPA;S:frame_test;P:pw;;",
    })
    payload = json.loads(get(base + "/api/hotspot")[1])
    assert payload["ssid"] == "frame_test"
    assert payload["url"] == f"http://10.35.78.1:{cfg.port}/"


def test_hotspot_needs_the_token_when_one_is_set(server, monkeypatch):
    base, cfg, _ = server
    monkeypatch.setattr(vs.hotspot, "summary", lambda port, **kw: {"available": False, "url": ""})
    cfg.token = "s3cret"
    assert get(base + "/api/hotspot")[0] == 401      # the passphrase does not leak to whoever asks
    assert get(base + "/api/hotspot?token=s3cret")[0] == 200


def test_qr_encoder_is_served_without_a_token(server):
    base, cfg, _ = server
    cfg.token = "s3cret"                             # a <script src> cannot carry one
    code, body, headers = get(base + "/qr.js")
    assert code == 200 and b"qrcode" in body.lower()
    assert headers["Content-Type"].startswith("application/javascript")
    assert get(base + "/qr.js", method="HEAD")[1] == b""


def test_favicon_and_touch_icon_are_served_without_a_token(server):
    """Browsers and iOS fetch these unprompted; a 401 there is a broken tab icon."""
    base, cfg, _ = server
    cfg.token = "s3cret"
    code, body, headers = get(base + "/favicon.ico")
    assert code == 200 and body[:4] == b"\x00\x00\x01\x00"      # ICO magic
    assert headers["Content-Type"] == "image/x-icon"
    assert headers["Cache-Control"].startswith("public")
    code, body, headers = get(base + "/icon.svg")
    assert code == 200 and b"<svg" in body[:200]
    assert headers["Content-Type"] == "image/svg+xml"
    code, body, headers = get(base + "/apple-touch-icon.png")
    assert code == 200 and body[:8] == b"\x89PNG\r\n\x1a\n"
    assert headers["Content-Type"] == "image/png"
    assert get(base + "/favicon.ico", method="HEAD")[1] == b""


def test_settings_reject_a_value_that_would_break_the_picture(server):
    base, cfg, _ = server
    code, body = post(base + "/api/settings", {"bitrate": "150k"})
    assert code == 400 and "bitrate" in body["error"]
    assert cfg.bitrate == "4M"


def test_settings_reject_garbage_json(server):
    base, _, _ = server
    code, body = post(base + "/api/settings", b"{not json")
    assert code == 400 and "JSON" in body["error"]


def test_a_live_setting_is_applied_without_restarting_the_encoder(server):
    base, cfg, _ = server
    code, body = post(base + "/api/settings", {"gaze": False})
    assert code == 200 and body["ok"] is True
    assert body["restarted"] is False
    assert cfg.gaze == "off"


# --------------------------------------------------------------- the rename left nothing behind


def test_the_old_module_name_is_the_same_module():
    import vrstreamd as old

    assert old is vs


def test_new_env_names_win_and_old_ones_still_work(monkeypatch):
    monkeypatch.setenv("VRSTREAM_PORT", "9101")
    assert vs._env("PORT", 8101) == "9101"
    monkeypatch.setenv("STREAMFRAME_PORT", "9202")
    assert vs._env("PORT", 8101) == "9202"


def test_the_daemon_writes_stream_frame_names():
    cfg = vs.Config(port=8101)
    assert cfg.hls_dir == "/tmp/streamframe-hls"
    assert vs.Config(record="auto").record_dir().endswith("/streamframe-recordings")
    assert vs.BEACON_LOG == "/tmp/streamframe-client.log"


def post_json(url, payload=None, timeout=5):
    data = json.dumps(payload if payload is not None else {}).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"},
                                method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def test_clip_route_needs_the_token(server, monkeypatch):
    base, cfg, _ = server
    monkeypatch.setattr(vs.clips, "make_clip", lambda cfg_, seconds: {"name": "clip-x.mp4",
                                                                     "url": "/clips/clip-x.mp4"})
    cfg.token = "s3cret"
    assert post_json(base + "/api/clip")[0] == 401
    assert post_json(base + "/api/clip?token=s3cret")[0] == 200


def test_clip_route_takes_an_empty_body_as_thirty_seconds(server, monkeypatch):
    base, cfg, _ = server
    seen = {}

    def fake(cfg_, seconds):
        seen["seconds"] = seconds
        return {"name": "clip-y.mp4", "url": "/clips/clip-y.mp4", "seconds": 30.0}

    monkeypatch.setattr(vs.clips, "make_clip", fake)
    code, body, _ = post_json(base + "/api/clip")
    payload = json.loads(body)
    assert code == 200 and payload["ok"] is True and payload["url"] == "/clips/clip-y.mp4"
    assert seen["seconds"] == 30


def test_clip_route_passes_the_asked_length(server, monkeypatch):
    base, cfg, _ = server
    seen = {}
    monkeypatch.setattr(vs.clips, "make_clip", lambda cfg_, seconds: seen.update(seconds=seconds) or {"name": "c"})
    assert post_json(base + "/api/clip", {"seconds": 12})[0] == 200
    assert seen["seconds"] == 12


def test_clip_route_says_so_when_there_is_nothing_to_cut(server, monkeypatch):
    base, cfg, _ = server

    def refuse(cfg_, seconds):
        raise ValueError("nothing to clip yet — the stream has not written a segment")

    monkeypatch.setattr(vs.clips, "make_clip", refuse)
    code, body, _ = post_json(base + "/api/clip")
    assert code == 409 and "nothing to clip" in json.loads(body)["error"]


def test_clip_download_is_served_as_an_attachment(server):
    base, cfg, _ = server
    directory = Path(cfg.hls_dir) / "clips"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "clip-20260101-120000.mp4").write_bytes(b"\0" * 64)
    code, body, headers = get(base + "/clips/clip-20260101-120000.mp4")
    assert code == 200 and len(body) == 64
    assert "attachment" in headers.get("Content-Disposition", "")


def test_clip_download_refuses_a_traversal(server):
    base, _, _ = server
    assert get(base + "/clips/..%2Fsecret.mp4")[0] == 404
    assert get(base + "/clips/live1.ts")[0] == 404          # only our own clips


def test_clip_listing_shows_the_newest_first(server):
    base, cfg, _ = server
    directory = Path(cfg.hls_dir) / "clips"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "clip-20260101-120000.mp4").write_bytes(b"\0")
    payload = json.loads(get(base + "/clips")[1])
    assert payload["files"][0]["name"] == "clip-20260101-120000.mp4"
    assert payload["window"] == 90.0
