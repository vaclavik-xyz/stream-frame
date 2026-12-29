#!/usr/bin/env python3
"""Measure glass-to-glass latency of the whole chain, instead of adding up guesses.

A synthetic ring stands in for the Vulkan layer and paints the wall clock into every frame as a
16-bit block code. The real daemon encodes it, the real MediaMTX serves it, the real player page
shows it in Chrome, and requestVideoFrameCallback reads the code back out of the picture. Writer and
browser share one clock, so "now - code" is the latency with nothing assumed.

    python scripts/latency_bench.py --mediamtx ~/stream-frame/bin/mediamtx            # WebRTC
    python scripts/latency_bench.py --mediamtx ... --hls                              # HLS
    python scripts/latency_bench.py --mediamtx ... --audio lavfi:sine=440,arealtime   # with sound

Two machines, for the real encoder and the real Wi-Fi (the clock offset is measured over HTTP):

    headset$ python scripts/latency_bench.py --serve 60 --host <its address> --mediamtx ... --audio auto
    laptop$  python scripts/latency_bench.py --connect '<the whole URL the first one printed>'

Needs `pip install playwright` and an installed Google Chrome (the bundled Chromium has no H.264).
"""
from __future__ import annotations

import argparse
import http.server
import json
import math
import mmap
import multiprocessing as mp
import os
import signal
import socket
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
W, H = 1920, 960                       # what the deployed layer captures: two 960 px eyes
BITS, ROWS, BLOCK = 16, 2, 28          # 2 rows of 8 blocks around the centre of the left eye
OUT_W, OUT_H = 1280, 720


def block_centres(eye: int) -> list[tuple[int, int]]:
    cols = BITS // ROWS
    return [(eye // 2 + int((c - cols / 2 + 0.5) * BLOCK), eye // 2 + int((r - ROWS / 2 + 0.5) * BLOCK))
            for r in range(ROWS) for c in range(cols)]


def flat_position(x: float, y: float, eye: int) -> tuple[float, float]:
    """Where a fisheye pixel lands after the mono-flat unwarp (v360 180 deg -> 110x75 deg)."""
    dx, dy = x - eye / 2, y - eye / 2
    r = math.hypot(dx, dy)
    theta = r / (eye / 2) * (math.pi / 2)
    k = math.tan(theta) / r if r else 0
    fx = (OUT_W / 2) / math.tan(math.radians(55))
    fy = (OUT_H / 2) / math.tan(math.radians(37.5))
    return OUT_W / 2 + dx * k * fx, OUT_H / 2 + dy * k * fy


def writer(path: str, fps: float, stop) -> None:
    slot = 16 + W * H * 4
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
    os.ftruncate(fd, 64 + 3 * slot)
    mm = mmap.mmap(fd, 64 + 3 * slot)
    mm[0:16] = struct.pack("<IIII", W, H, slot, 0)
    # coarse noise that scrolls: gives the encoder real motion to pay for
    cell, small = 16, os.urandom(W // 16 * (H // 16 + 8))
    rows = []
    for y in range(H // cell + 8):
        line = small[y * (W // cell):(y + 1) * (W // cell)]
        rows.append(b"".join(bytes([b // 2 + 40, b // 3 + 60, b // 2 + 50, 255]) * cell for b in line))
    frames = [b"".join(rows[(y + n * 4) // cell] for y in range(H)) for n in range(16)]
    centres, seq, deadline = block_centres(W // 2), 0, time.time()
    half = BLOCK // 2
    while not stop.is_set():
        seq += 1
        base = 64 + (seq % 3) * slot
        mm[base + 16:base + slot] = frames[seq % 16]
        code = int(time.time() * 1000) & 0xFFFF
        for i, (cx, cy) in enumerate(centres):
            px = (b"\xff\xff\xff\xff" if code >> i & 1 else b"\x00\x00\x00\xff") * BLOCK
            for y in range(cy - half, cy + half):
                off = base + 16 + (y * W + cx - half) * 4
                mm[off:off + len(px)] = px
        mm[base:base + 8] = struct.pack("<Q", seq)
        deadline += 1 / fps
        time.sleep(max(0.0, deadline - time.time()))


HOOK = """(spots) => {
  const v = document.getElementById('v'), c = document.createElement('canvas');
  c.width = 1280; c.height = 720;
  const g = c.getContext('2d', { willReadFrequently: true });
  window.__lat = [];
  const step = (now, meta) => {
    const wall = Date.now();
    g.drawImage(v, 0, 0, 1280, 720);
    let code = 0, sure = true;
    spots.forEach(([x, y], i) => {
      const p = g.getImageData(Math.round(x), Math.round(y), 1, 1).data[1];
      if (p > 170) code |= 1 << i; else if (p > 85) sure = false;
    });
    if (sure) {
      const age = ((wall & 0xffff) - (code >>> 0) + 65536) & 0xffff;
      const recv = meta.receiveTime ? now - meta.receiveTime : null;
      window.__lat.push([wall, age, recv]);
    }
    v.requestVideoFrameCallback(step);
  };
  v.requestVideoFrameCallback(step);
}"""

PEEK = """() => ({ mode: /HLS —|delayed \\(/.test(document.getElementById('mode').title) ? 'hls' : 'webrtc',
  chips: document.getElementById('chips').innerText.replace(/\\s+/g, ' '), msg: document.getElementById('msg').textContent, n: (window.__lat || []).length })"""

# the page keeps its RTCPeerConnection private; remember every one it creates
SPY = """(() => { const R = window.RTCPeerConnection; if (!R) return; window.__pcs = [];
  window.RTCPeerConnection = class extends R { constructor(...a) { super(...a); window.__pcs.push(this); } };
})()"""

STATS = """async () => { const out = {}; const pc = (window.__pcs || []).at(-1); if (!pc) return out;
  (await pc.getStats()).forEach((s) => {
    if (s.type === 'inbound-rtp') out[s.kind] = { jb: s.jitterBufferDelay, jbn: s.jitterBufferEmittedCount,
      target: s.jitterBufferTargetDelay, dec: s.totalDecodeTime, decn: s.framesDecoded,
      dropped: s.framesDropped, lost: s.packetsLost, freeze: s.freezeCount }; });
  return out; }"""


def port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def pct(values: list[float], q: float) -> float:
    values = sorted(values)
    return values[min(len(values) - 1, int(q * len(values)))]


def cpu_seconds(root: int) -> dict[str, float]:
    """CPU time by program for a process tree (Linux only: that is where the encoder matters)."""
    out: dict[str, float] = {}
    try:
        pids = [int(n) for n in os.listdir("/proc") if n.isdigit()]
    except OSError:
        return out
    tree, tick = {root}, os.sysconf("SC_CLK_TCK")
    for pid in sorted(pids):
        try:
            with open(f"/proc/{pid}/stat") as fh:
                text = fh.read()
        except OSError:
            continue
        name, rest = text[text.index("(") + 1:text.rindex(")")], text[text.rindex(")") + 2:].split()
        if pid in tree or int(rest[1]) in tree:
            tree.add(pid)
            out[name] = out.get(name, 0.0) + (int(rest[11]) + int(rest[12])) / tick
    return out


class Clock(http.server.BaseHTTPRequestHandler):
    """The writer's clock, so a viewer on another machine can subtract the offset; /done ends --serve."""

    done = threading.Event()

    def do_GET(self):
        if self.path == "/done":
            self.done.set()
        body = repr(time.time()).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


def clock_offset(url: str) -> tuple[float, float]:
    """(local minus remote clock in ms, round trip in ms), from the fastest of forty requests."""
    best = (0.0, 1e9)
    for _ in range(40):
        t0 = time.time()
        remote = float(urllib.request.urlopen(url, timeout=3).read())
        t1 = time.time()
        if (t1 - t0) * 1000 < best[1]:
            best = (((t0 + t1) / 2 - remote) * 1000, (t1 - t0) * 1000)
    return best


class Stack:
    """Fake compositor + the real daemon + the real MediaMTX, on ports nobody else uses."""

    def __init__(self, a, bind: str):
        self.tmp = tempfile.mkdtemp(prefix="sf-lat-")
        shm = "/dev/shm" if os.path.isdir("/dev/shm") else self.tmp
        self.ring, self.stop = os.path.join(shm, f"sf-lat-{os.getpid()}"), mp.Event()
        self.http, rtsp, whep, api, ice, clock = (port() for _ in range(6))
        conf = os.path.join(self.tmp, "mtx.yml")
        with open(conf, "w") as fh:
            fh.write(f"logLevel: info\nrtspAddress: 127.0.0.1:{rtsp}\nrtspTransports: [tcp]\nrtmp: no\n"
                     f"srt: no\nmoq: no\nhls: no\nwebrtcAddress: {bind}:{whep}\n"
                     f"webrtcLocalUDPAddress: :{ice}\napi: yes\napiAddress: 127.0.0.1:{api}\npaths:\n  vr:\n"
                     f"    runOnDemand: curl -s -m 6 -o /dev/null http://127.0.0.1:{self.http}/wake\n"
                     f"    runOnDemandCloseAfter: 0s\n")
        self.feed = self.host = None
        extra = []
        if a.compositor:
            extra = ["--want", self.ring + "-want"]
            self.host = self._compositor(a)
        else:
            self.feed = mp.Process(target=writer, args=(self.ring, a.present_fps, self.stop), daemon=True)
            self.feed.start()
        time.sleep(1.0)
        logs = open(os.path.join(self.tmp, "daemon.log"), "wb")
        self.mtx = subprocess.Popen([a.mediamtx, conf], stdout=logs, stderr=logs)
        host = a.host or "127.0.0.1"
        self.daemon = subprocess.Popen(
            [sys.executable, os.path.join(a.repo, "server", "streamframe.py"), "--port", str(self.http),
             "--bind", bind, "--shm", self.ring, "--hls-dir", os.path.join(self.tmp, "hls"), "--no-settings",
             "--gaze", "off", "--rtsp-url", f"rtsp://127.0.0.1:{rtsp}/vr", "--audio", a.audio,
             "--mediamtx-api", f"http://127.0.0.1:{api}", "--webrtc-url", f"http://{host}:{whep}/vr",
             *extra, *a.daemon_args.split()], stdout=logs, stderr=logs)
        self.clock = http.server.ThreadingHTTPServer.__new__(http.server.ThreadingHTTPServer)
        # skip server_bind()'s reverse lookup: it blocks for half a minute on some machines
        http.server.ThreadingHTTPServer.__init__(self.clock, (bind, clock), Clock, bind_and_activate=False)
        self.clock.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.clock.socket.bind((bind, clock))
        self.clock.server_activate()
        threading.Thread(target=self.clock.serve_forever, daemon=True).start()
        self.url = f"http://{host}:{self.http}/?clock={clock}"
        for _ in range(60):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{self.http}/healthz", timeout=1)
                break
            except OSError:
                time.sleep(0.1)

    def _compositor(self, a) -> subprocess.Popen:
        """layer/test_present with the real capture layer loaded, in place of the ring writer."""
        layer = os.path.abspath(os.path.join(a.repo, "build", "libvrcap.so"))
        folder = os.path.join(self.tmp, "vulkan", "implicit_layer.d")
        os.makedirs(folder)
        with open(os.path.join(a.repo, "layer", "vrcap_layer.json")) as fh:
            manifest = json.load(fh)
        manifest["layer"]["library_path"] = layer
        with open(os.path.join(folder, "streamframe.json"), "w") as fh:
            json.dump(manifest, fh)
        name = "/" + os.path.basename(self.ring)
        env = {**os.environ, "XDG_DATA_HOME": self.tmp, "STREAMFRAME_CAP": "1", "STREAMFRAME_CAP_SHM": name,
               "STREAMFRAME_CAP_WANT": name + "-want"}
        return subprocess.Popen([a.compositor, "4320", "2160", "300", "80", "clock"], env=env)

    def close(self) -> None:
        self.stop.set()
        if self.host:
            self.host.terminate()
            self.host.wait()
        for proc in (self.daemon, self.mtx):
            proc.send_signal(signal.SIGTERM)
        for proc in (self.daemon, self.mtx):
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        if self.feed:
            self.feed.join(timeout=2)
            if self.feed.is_alive():
                self.feed.terminate()
        for path in (self.ring, self.ring + "-want"):
            if os.path.exists(path):
                os.unlink(path)


def busy(names: str) -> str:
    """The first of these programs that is running, so a measurement never shares the headset with one."""
    for name in filter(None, names.split(",")):
        if subprocess.run(["pgrep", "-f", f"^[^ ]*{name}"], capture_output=True).returncode == 0:
            return name
    return ""


def serve(a) -> int:
    if busy(a.yield_to):
        print(json.dumps({"error": f"{busy(a.yield_to)} is running"}))
        return 3
    stack = Stack(a, "0.0.0.0")
    try:
        print(stack.url, flush=True)
        end, mark, first = time.time() + a.serve, None, {}
        while time.time() < end and not Clock.done.wait(1):
            if busy(a.yield_to):
                print(json.dumps({"error": f"stopped early for {busy(a.yield_to)}"}), flush=True)
                return 3
            now = cpu_seconds(stack.daemon.pid)
            if "ffmpeg" in now and mark is None:
                mark, first = time.time(), now
        if mark:
            took = time.time() - mark
            cores = {k: round((v - first.get(k, 0)) / took, 2)
                     for k, v in cpu_seconds(stack.daemon.pid).items()}
            print(json.dumps({"cpu_cores": cores, "logs": stack.tmp}), flush=True)
    finally:
        stack.close()
    return 0


def view(a, url: str) -> dict:
    from playwright.sync_api import sync_playwright

    base = url.split("?")[0]
    clock = f"{base.rsplit(':', 1)[0]}:{url.rsplit('clock=', 1)[1]}/"
    offset, rtt = clock_offset(clock)
    spots = [flat_position(x, y, W // 2) for x, y in block_centres(W // 2)]
    with sync_playwright() as p:
        which = {"executable_path": a.browser} if a.browser else {"channel": "chrome"}
        browser = p.chromium.launch(**which, args=["--autoplay-policy=no-user-gesture-required"])
        page = browser.new_page(viewport={"width": 1280, "height": 720}, user_agent=a.user_agent or None)
        page.add_init_script(SPY)
        opened = time.time()
        page.goto(base + ("#hls" if a.hls else ""))
        page.evaluate(HOOK, spots)
        first = None
        while time.time() - opened < 25:
            if page.evaluate(PEEK)["n"]:
                first = time.time() - opened
                break
            time.sleep(0.05)
        time.sleep(3)
        before = page.evaluate(STATS)
        page.evaluate("() => { window.__lat = []; }")
        time.sleep(a.seconds)
        rows, state, after = page.evaluate("() => window.__lat"), page.evaluate(PEEK), page.evaluate(STATS)
        if a.shot:
            page.screenshot(path=a.shot)
        browser.close()
    # the code wraps every 65 s; a clock that runs ahead must not turn 5 ms into 65 s
    ages = [(r[1] - offset + 5000) % 65536 - 5000 for r in rows]
    if not ages:
        return {"error": "no readable frame", "state": state}
    third = max(1, len(ages) // 3)
    recv = [r[2] for r in rows if r[2] is not None]
    out = {"mode": state["mode"], "page_says": state["chips"], "first_frame_s": first and round(first, 2),
           "frames_per_s": round(len(ages) / a.seconds, 1), "p50": round(pct(ages, .5)),
           "p95": round(pct(ages, .95)), "max": round(max(ages)),
           # a growing delay is its own bug: compare the first and the last third of the run
           "drift": round(statistics.median(ages[-third:]) - statistics.median(ages[:third])),
           "clock_rtt_ms": round(rtt, 1)}
    if recv:
        out["browser_p50"] = round(pct(recv, .5), 1)
        out["before_browser_p50"] = round(out["p50"] - out["browser_p50"], 1)
    for kind, s in after.items():
        b = before.get(kind) or {}
        n, d = s["jbn"] - b.get("jbn", 0), (s.get("decn") or 0) - (b.get("decn") or 0)
        out[f"{kind}_jitter_ms"] = round((s["jb"] - b.get("jb", 0)) / n * 1000, 1) if n else None
        if kind == "video":
            out["decode_ms"] = round((s["dec"] - b.get("dec", 0)) / d * 1000, 1) if d else None
            for name, key in (("dropped", "dropped"), ("freezes", "freeze"), ("lost", "lost")):
                out[name] = (s.get(key) or 0) - (b.get(key) or 0)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default=REPO, help="checkout to measure (compare two trees)")
    ap.add_argument("--mediamtx", default="", help="MediaMTX binary (not needed with --connect)")
    ap.add_argument("--serve", type=float, default=0, help="only run the server side, for this many seconds")
    ap.add_argument("--host", default="", help="address the viewer uses to reach --serve")
    ap.add_argument("--connect", default="", help="only run the viewer, against the URL --serve printed")
    ap.add_argument("--yield-to", default="", help="comma separated programs that stop --serve at once")
    ap.add_argument("--hls", action="store_true")
    ap.add_argument("--audio", default="")
    ap.add_argument("--seconds", type=float, default=20)
    ap.add_argument("--present-fps", type=float, default=60, help="how often the fake compositor presents")
    ap.add_argument("--compositor", default="", help="build/test_present: present through the real layer (Linux)")
    ap.add_argument("--daemon-args", default="", help="extra daemon flags, space separated")
    ap.add_argument("--browser", default="", help="Chromium-based browser binary (default: installed Chrome)")
    ap.add_argument("--user-agent", default="", help="pretend to be another device")
    ap.add_argument("--shot", default="", help="save a screenshot of the player here")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    if not a.connect and not a.mediamtx:
        ap.error("--mediamtx is required unless --connect is used")
    if a.connect and "clock=" not in a.connect:
        ap.error("--connect needs the whole URL --serve printed, ?clock= included")
    if not a.connect and not os.access(a.mediamtx, os.X_OK):
        ap.error(f"no MediaMTX at {a.mediamtx}")
    if a.serve:
        return serve(a)
    if a.connect:
        out = view(a, a.connect)
        clock = f"{a.connect.split('?')[0].rsplit(':', 1)[0]}:{a.connect.rsplit('clock=', 1)[1]}"
        urllib.request.urlopen(f"{clock}/done", timeout=3).read()
    else:
        stack = Stack(a, "127.0.0.1")
        try:
            out = view(a, stack.url)
        finally:
            stack.close()
        out["logs"] = stack.tmp
    print(json.dumps(out) if a.json else "\n".join(f"{k:20} {v}" for k, v in out.items()))
    return 1 if "error" in out else 0


if __name__ == "__main__":
    sys.exit(main())
