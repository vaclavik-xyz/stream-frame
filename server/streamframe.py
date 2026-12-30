#!/usr/bin/env python3
"""streamframe - live view of a VR compositor over HTTP.

Pipeline
    vrcompositor --(vrcap Vulkan layer)--> /dev/shm ring --> ffmpeg --+--> HLS (portable, ~6 s)
                                                                     +--> RTSP -> MediaMTX -> WebRTC (<1 s)

Routes
    /              player page (WebRTC first, HLS for iOS/AirPlay)
    /live.m3u8     HLS playlist          /liveN.ts  HLS segments (with Range support)
    /status        JSON: capture fps, encoder state, restarts, viewers
    /healthz       200 while the daemon is alive
    /whep          WebRTC handshake, passed on to MediaMTX
    /api/route     how this viewer is connected (same Wi-Fi, hotspot, tailnet, relay)
    /wake          starts the encoder (used by MediaMTX runOnDemand, unauthenticated)
    /log?e=<text>  client telemetry from the player page

The encoder starts on the first request and stops after --idle seconds without one, so the device
costs nothing while nobody watches. It is supervised: if ffmpeg dies it is restarted without
dropping the viewer to a dead stream, and a compositor restart (which recreates the shared-memory
ring behind a new inode) is detected and recovered from.
"""
from __future__ import annotations

import argparse
import fcntl
import hmac
import http.server
import ipaddress
import json
import math
import mmap
import os
import re
import shutil
import signal
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlparse

import capture_request
import clip as clips
import headpose
import hotspot
import network
import pairing
import quality
import rest
import rtsp_push
import settings as prefs
import view as views
from gaze import EyeSource, GazeRecorder

HERE = os.path.dirname(os.path.abspath(__file__))

VERSION = "0.3.0"   # keep in step with the top of CHANGELOG.md

# ring buffer written by the Vulkan layer (see docs/architecture.md)
HDR = 64
SLOTS = 3
SLOT_HDR = 16

RTSP_PATH = "vr"
POSE_PATH = "/dev/shm/streamframe_pose"
TURN_PATH = "/dev/shm/streamframe_view"          # how the calm picture is turned against the head, from sfenc
RING_PATH, WANT_PATH = "/dev/shm/streamframe_frames", "/dev/shm/streamframe_want"

HLS_FLAGS = "delete_segments+omit_endlist+independent_segments+program_date_time"

POLL_INTERVAL = 0.001             # how often the feeder looks for a new frame; adds half of it to the delay
STILL_INTERVAL = 0.1              # repeat the last frame this often while the compositor presents nothing

# layout presets: what the compositor presents -> what a TV wants to see
BEACON_MAX_BYTES = 1 << 20        # rotate the client telemetry log at 1 MiB
BEACON_LOG = "/tmp/streamframe-client.log"
# Each eye is half of the captured frame, so the crop follows the capture width
# instead of assuming a 1440-wide (2x720) buffer. Capturing wider is then a pure
# env change on the layer side: sharpness is decided by how many pixels the warp
# gets to read, not by the output size.
EYE_FOV = "input=fisheye:output=flat:ih_fov=180:iv_fov=180:h_fov=110:v_fov=75"

LAYOUTS = {
    # two lens-warped eyes side by side, untouched
    "stereo": None,
    # left eye, fisheye unwrapped to a flat 16:9 picture
    "mono-flat": (
        "crop={eye}:{eye}:0:0,"
        f"v360={EYE_FOV}:w={{w}}:h={{h}},"
        "format=yuv420p"
    ),
    # left eye as presented, square
    "mono-round": "crop={eye}:{eye}:0:0",
    # already a flat, undistorted picture (SteamVR headset view, /dev/video99)
    "passthrough": "scale=-2:{h}:flags=bicubic,format=yuv420p",
    # right eye, fisheye unwrapped
    "mono-flat-right": (
        "crop={eye}:{eye}:{eye}:0,"
        f"v360={EYE_FOV}:w={{w}}:h={{h}},"
        "format=yuv420p"
    ),
}


def mem_suffix(value: str) -> int:
    """Parse '4M' / '2500K' / '1G' into bytes.

    A bare number below 10k is rejected: it is almost always a missing suffix, and ffmpeg would
    only fail later with a cryptic error.
    """
    v = str(value).strip().upper()
    if not v:
        raise ValueError("empty size")
    suffix = v[-1]
    if suffix in "KMG":
        num, mult = v[:-1], {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3}[suffix]
    else:
        num, mult = v, 1
    try:
        n = float(num)
    except ValueError as exc:
        raise ValueError(f"bad size: {value!r}") from exc
    if n <= 0:
        raise ValueError(f"bad size: {value!r}")
    if mult == 1 and n < 10_000:
        raise ValueError(f"ambiguous size: {value!r} — write it as 2500K / 4M")
    return int(n * mult)


def fmt_size(n: int) -> str:
    """Bytes back into the '4M' / '2500K' form ffmpeg takes."""
    for suffix, unit in (("G", 1024 ** 3), ("M", 1024 ** 2), ("K", 1024)):
        if n >= unit:
            value = n / unit
            # one decimal: rounding 2.5M down to 2M would silently cost a fifth of the bitrate
            return f"{value:.1f}".rstrip("0").rstrip(".") + suffix
    return str(max(1, n))


def record_files(directory: str) -> list[dict]:
    """Closed mp4 chunks, oldest first. The open chunk is included: it is the newest file."""
    try:
        names = sorted(n for n in os.listdir(directory) if n.startswith("rec-") and n.endswith(".mp4"))
    except OSError:
        return []
    out = []
    for name in names:
        try:
            st = os.stat(os.path.join(directory, name))
        except OSError:
            continue
        out.append({"name": name, "bytes": st.st_size, "mtime": st.st_mtime})
    out.sort(key=lambda f: f["mtime"])
    return out


KEEP_FREE = 2 * 1024 ** 3            # games and SteamOS need the last two gigabytes more than a recording does


def disk_free(directory: str) -> float:
    try:
        return shutil.disk_usage(directory).free
    except OSError:
        return math.inf              # not there yet, or not to be asked: no reason to stop


def prune_recordings(directory: str, limit: int) -> int:
    """Delete the oldest chunks once the folder exceeds the limit; never the newest one."""
    files = record_files(directory)
    total = sum(f["bytes"] for f in files)
    removed = 0
    while files and total > limit and len(files) > 1:
        oldest = files.pop(0)
        try:
            os.unlink(os.path.join(directory, oldest["name"]))
        except OSError:
            break
        total -= oldest["bytes"]
        removed += 1
    return removed


def _env(name: str, default=None):
    """STREAMFRAME_* is the name now; VRSTREAM_* is still read so units written for the old name boot."""
    for prefix in ("STREAMFRAME_", "VRSTREAM_"):
        value = os.environ.get(prefix + name)
        if value is not None:
            return value
    return default


@dataclass
class Config:
    port: int = 8101
    bind: str = "0.0.0.0"
    fps: int = 60
    bitrate: str = "4M"
    height: int = 720                  # lines of the encoded picture, 720 or 1080
    fov: int = 80                      # degrees from left to right, when the real lens is known
    steady: str = "strong"             # off | soft | strong: how much of the head's trembling to take out
    level: bool = True                 # keep the horizon level when the head tilts
    preset: str = "ultrafast"
    encoder: str = "auto"              # auto = the video chip when bin/sfenc can use it | x264
    layout: str = "mono-flat"
    vf: str | None = None              # raw ffmpeg filter override
    source: str = "ring"               # "ring" (Vulkan layer) or "v4l2:/dev/video99"
    gaze: str = "auto"                 # off | auto (when the eye server exists) | path
    gaze_shm: str = "/dev/shm/eye-server.mmap"
    gaze_fov: str = "100x90"           # approximate, only used to place the reticle
    gaze_limit: str = "200M"           # what the gaze recording may take on disk, 0 = no limit
    gaze_csv: str = ""                 # "" = no recording, "auto" = <hls_dir>/gaze.csv, or a path
    threads: int = 0                   # x264 threads, 0 = whatever x264 picks
    nice: int = 10                     # run ffmpeg at this nice level so a game keeps the CPU it needs
    adapt: bool = True                 # lower the bitrate once if the encoder cannot keep up
    record: str = ""                   # "" = off, "auto" = ~/streamframe-recordings, or a directory
    record_time: int = 300             # seconds per file; the mp4 is only playable once closed
    disk_full: bool = False            # recording is on, but waits for room on the disk
    record_limit: str = "20G"          # oldest files are pruned past this
    shm: str = RING_PATH
    want: str = "auto"                 # requests for the layer: a path, "" = none, auto = beside the usual ring
    capture_width: int = 1440          # both eyes together, for x264, whose filters need the whole picture
    hls_dir: str = "/tmp/streamframe-hls"
    hls_time: int = 1
    hls_window: int = 16
    clip_window: float = 90.0          # seconds of history kept aside so a clip can reach back
    unworn: float = 600.0              # seconds off the head after which the stream rests, viewers or not; 0 = never
    idle: float = 30.0                 # seconds without a viewer; starting again takes about one
    audio: str = ""                    # "" = off, "auto" = default sink monitor, or a pulse source
    mic: bool = False                  # the wearer's microphone on top of it; only ever switched on by hand
    rtsp_url: str | None = "rtsp://127.0.0.1:8554/vr"
    mediamtx_api: str = "http://127.0.0.1:9997"
    webrtc_url: str = ""               # MediaMTX's WebRTC page when it is not on this machine
    token: str = ""
    control: str = "paired"            # who may change things: paired devices | open = everybody who may watch
    allow_host: str = ""               # extra names this page may be opened under, comma separated
    settings: str = "auto"             # where verified settings are stored; "" turns persistence off
    verbose: bool = False
    page: str = field(default="")

    def host_names(self) -> list[str]:
        return [n.strip().lower() for n in self.allow_host.split(",") if n.strip()]

    def whep_url(self) -> str:
        return (self.webrtc_url or f"http://127.0.0.1:8889/{RTSP_PATH}").rstrip("/") + "/whep"

    def v4l2_device(self) -> str | None:
        """Device path when the source is a kernel/gstreamer video node, else None."""
        src = (self.source or "ring").strip()
        if src.startswith("v4l2:"):
            return src.split(":", 1)[1] or None
        if src.startswith("/dev/video"):
            return src
        return None

    def gaze_source(self) -> str | None:
        """Path of the eye-server record to read, or None when gaze is disabled/absent."""
        mode = (self.gaze or "off").strip()
        if mode in ("", "off", "0", "no"):
            return None
        if mode in ("auto", "on", "yes", "1"):
            return self.gaze_shm if os.path.exists(self.gaze_shm) else None
        return mode

    def record_dir(self) -> str | None:
        """Directory for the mp4 recording, or None when recording is off."""
        value = (self.record or "").strip()
        if not value or value in ("0", "off", "no"):
            return None
        if value == "auto":
            return os.path.expanduser("~/streamframe-recordings")
        return os.path.expanduser(value)

    def gaze_limit_bytes(self) -> int:
        return 0 if self.gaze_limit.strip() == "0" else mem_suffix(self.gaze_limit)

    def record_limit_bytes(self) -> int:
        try:
            return mem_suffix(self.record_limit)
        except ValueError:
            return 20 * 1024 ** 3

    def gaze_csv_path(self) -> str | None:
        """Where gaze samples are appended, or None when recording is off."""
        mode = (self.gaze_csv or "").strip()
        if mode in ("", "off", "0", "no"):
            return None
        if mode in ("auto", "on", "yes", "1"):
            return os.path.join(self.hls_dir, "gaze.csv")
        if os.path.isdir(mode):
            return os.path.join(mode, "gaze.csv")
        return mode

    def gaze_fov_pair(self) -> tuple[float, float]:
        try:
            h, _, v = (self.gaze_fov or "").partition("x")
            return max(1.0, float(h)), max(1.0, float(v or h))
        except ValueError:
            return 100.0, 90.0

    def filter_chain(self, width: int = 0, height: int = 0) -> str | None:
        if self.vf:
            return self.vf
        if self.layout not in LAYOUTS:
            raise ValueError(f"unknown layout {self.layout!r} "
                             f"(pick one of {', '.join(sorted(LAYOUTS))})")
        chain = LAYOUTS[self.layout]
        if chain is None:
            return None
        # even widths keep the two eyes the same size for ffmpeg's crop
        eye = max(1, (width or 1440) // 2) & ~1
        lines = height or self.height
        return chain.format(eye=eye, h=lines, w=lines * 16 // 9)


# ----------------------------------------------------------------------------- ring buffer


class FrameRing:
    """Reader of the shared-memory ring written by the Vulkan layer.

    The layer shm_unlink()s and recreates the ring whenever the compositor starts, so a mapping is
    only valid for one compositor generation: `stale()` reports when the path points at a new inode.
    """

    def __init__(self, path: str):
        self.path = path
        self._fd = -1
        self._mm: mmap.mmap | None = None
        self._lock = threading.Lock()
        self.torn = 0                       # frames refused because the writer overwrote them mid-copy
        self.last_at = 0.0                  # when the last good frame was handed to the encoder
        self.last_seq = 0
        self.width = self.height = 0
        self.slot_size = 0
        self.inode = 0
        self.generation = 0
        self.takes_requests = False
        self.region = (0.0, 0.0, 1.0, 1.0)     # part of the whole picture the frames show

    def open(self) -> bool:
        try:
            fd = os.open(self.path, os.O_RDONLY)
        except OSError:
            return False
        try:
            mm = mmap.mmap(fd, 0, prot=mmap.PROT_READ)
        except (OSError, ValueError):
            os.close(fd)                     # never leak the fd when the ring is half-written
            return False
        with self._lock:
            self._release()
            self._fd, self._mm = fd, mm
            self.inode = os.fstat(fd).st_ino
            if not self._read_header():
                self._release()
                return False
            return True

    def _release(self) -> None:
        if self._mm is not None:
            try:
                self._mm.close()
            except (BufferError, ValueError):
                pass
            self._mm = None
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1

    def covers(self, region: tuple[float, float, float, float]) -> bool:
        (a, b, c, d), (u0, v0, u1, v1) = self.region, region
        slack = 0.002                            # the layer rounds to whole pixels
        return a <= u0 + slack and b <= v0 + slack and c >= u1 - slack and d >= v1 - slack

    def close(self) -> None:
        with self._lock:
            self._release()

    def stale(self) -> bool:
        """True when the compositor recreated the ring behind a new inode."""
        try:
            return os.stat(self.path).st_ino != self.inode
        except OSError:
            return True

    def age(self) -> float | None:
        """Seconds since the last frame was handed to the encoder, or None if none ever was.

        This is the honest answer to "is the picture live": the compositor keeps the HLS playlist
        rolling from the last frames it saw, so a stuck capture still looks like a live stream.
        """
        return time.monotonic() - self.last_at if self.last_at else None

    def _read_header(self) -> bool:
        if self._mm is None:
            return False
        try:
            w, h, slot_size, _active = struct.unpack_from("<IIII", self._mm, 0)
        except struct.error:
            return False
        if not (w and h and slot_size) or slot_size < SLOT_HDR + w * h * 4:
            return False
        self.width, self.height, self.slot_size = w, h, slot_size
        # a layer that takes requests says which one this ring answers; an older one leaves zeros here
        version, self.generation = struct.unpack_from("<II", self._mm, 16)
        self.takes_requests = version >= 2
        self.region = struct.unpack_from("<4f", self._mm, 24) if version >= 2 else (0.0, 0.0, 1.0, 1.0)
        return True

    def newest(self) -> int:
        """Sequence number of the last frame the compositor published."""
        with self._lock:
            if self._mm is None or not self.slot_size:
                return 0
            return max(self._seq(i) for i in range(SLOTS))

    def peek(self) -> None:
        """Notice new frames without copying them, for when something else does the reading."""
        with self._lock:
            if self._mm is None or not self.slot_size:
                return
            newest = max(self._seq(i) for i in range(SLOTS))
            if newest != self.last_seq:
                self.last_seq, self.last_at = newest, time.monotonic()

    def _seq(self, slot: int) -> int:
        assert self._mm is not None
        return struct.unpack_from("<Q", self._mm, HDR + slot * self.slot_size)[0]

    def latest(self, last_seq: int, frame_bytes: int) -> tuple[int, bytes | None]:
        """Newest frame newer than last_seq, or (last_seq, None).

        A truncated read is refused: a short buffer written into ffmpeg would desync the raw stream
        for the rest of the session.
        """
        with self._lock:
            if self._mm is None or not self.slot_size:
                return last_seq, None
            best_seq, best_slot = last_seq, -1
            for i in range(SLOTS):
                seq = self._seq(i)
                if seq > best_seq:
                    best_seq, best_slot = seq, i
            if best_slot < 0:
                return last_seq, None
            off = HDR + best_slot * self.slot_size + SLOT_HDR
            data = self._mm[off:off + frame_bytes]
            if len(data) != frame_bytes:
                return last_seq, None
            # the writer bumps seq *after* copying, so a sample is only trustworthy if the counter
            # did not move while we were reading: otherwise this is half of two different frames, and
            # feeding that to x264 corrupts every P-frame until the next IDR
            if self._seq(best_slot) != best_seq:
                self.torn += 1
                return last_seq, None
            self.last_seq, self.last_at = best_seq, time.monotonic()
            return best_seq, data

    def fps(self, sample: float = 0.35) -> float:
        with self._lock:
            if self._mm is None or not self.slot_size:
                return 0.0
            a = max(self._seq(i) for i in range(SLOTS))
        time.sleep(sample)
        with self._lock:
            if self._mm is None or not self.slot_size:
                return 0.0
            b = max(self._seq(i) for i in range(SLOTS))
        return max(0.0, (b - a) / sample)


# ----------------------------------------------------------------------------- encoder


class Encoder:
    """Owns the ffmpeg child: starts on demand, feeds frames, restarts on crash.

    Thread ownership: the supervisor thread starts a session and, inside it, runs the feeder — the
    feeder is the only code allowed to touch proc.stdin. stop()/shutdown() flip flags and signal the
    process; closing the pipe from another thread can block forever on the buffered stream's lock
    and would wedge the very watchdog that is supposed to recover us.
    """

    LINGER = 3.0            # seconds a stopped encoder waits for a restart before it lets the viewers go

    def __init__(self, cfg: Config, ring: FrameRing):
        self.cfg = cfg
        self.ring = ring
        self._want = threading.Event()
        self._shutdown = threading.Event()
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None
        self._mux: subprocess.Popen | None = None
        self._push: rtsp_push.Publisher | None = None
        self._mute_until = 0.0                # monotonic time to try a failed sound source again, 0 = none failed
        self._mute_for = 60.0
        self._sound_back = False
        self._sound = False
        self._game_sound = False              # the running session carries --audio, not only the microphone
        self._mic = False                     # whether it carries the microphone
        self._mic_kept = False                # segments kept for clips may have it, even when it is off by now
        self._hw_path: str | None = None      # None = not looked for yet, "" = there is none
        self._hw_failed = False
        self._hw_back = False                 # ... and answers again
        self._hw_for, self._hw_again = 60.0, 0.0     # seconds until it is asked again, and when that is
        self._heard: tuple = (None, None)     # sound source and microphone of the running session
        self._heard_next: tuple | None = None
        self._encoder_name = ""
        self.quality = quality.Quality(say=log)
        want = cfg.want
        if want == "auto":
            # a ring somewhere else belongs to a test or to another machine's setup: leave the real layer alone
            want = WANT_PATH if cfg.shm == RING_PATH else ""
        # beside the real ring only, like the request: a test must not talk to SteamVR
        self.pose = headpose.HeadPose(find_tool("sfpose") if cfg.shm == RING_PATH else "", POSE_PATH, log)
        self.keep_pose = False                # the stream rests, but whether the headset is worn still matters
        self.lens = False                     # whether the running encoder sees through the real lens
        self.request = capture_request.CaptureRequest(want) if want else None
        self.live_bitrate = 0                 # what the running encoder was told, bits per second
        self.height, self.fps = cfg.height, cfg.fps       # what it sends; the settings are the most it may
        self._restarted_at = 0.0
        self._over = threading.Event()        # set while no session is running
        self._over.set()
        self.frames = 0            # frames pushed since daemon start
        self.restarts = 0          # consecutive fast failures
        self.sessions = 0          # encoder sessions started
        self.last_exit: int | None = None
        self.last_error = ""
        self.started_at = 0.0      # wall clock, for people
        self._up_since = 0.0
        self._clock = 0.0          # wall clock minus monotonic when the session began
        self._seq_no: int | None = None
        self._readers_at = 0.0
        self._readers_n = 0

    def forget_mic(self) -> bool:
        """Switch the microphone off; True when it was heard since the last time."""
        kept, self._mic_kept = self._mic_kept, False
        if self.cfg.mic or self._mic:
            self.cfg.mic = self._mic = False
            tell_wearer(False)
            log("microphone: switched off, nobody is watching")
        return kept

    # -- lifecycle ----------------------------------------------------------
    def ensure(self) -> None:
        """Ask the encoder to be running (cheap, called on every request)."""
        with self._lock:                          # thread creation must not race itself
            self._want.set()
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._supervise, name="encoder", daemon=True)
                self._thread.start()

    def wanted(self) -> bool:
        return self._want.is_set()

    def stop(self, wait: float = 0.0) -> None:
        """Idle stop: the feeder notices the cleared flag and closes its own pipe.

        Returns once the whole session is over, files included, or after `wait` seconds.
        """
        with self._lock:
            self._want.clear()
            proc = self._proc
        if proc is None or self._over.wait(wait):
            return
        if proc.poll() is None:
            proc.terminate()                  # feeder sees the broken pipe and exits

    def shutdown(self) -> None:
        """Stop *cleanly*: an MP4 chunk only becomes playable when its index is written.

        The session thread does the polite stop by itself (closes the frame pipe, lets ffmpeg flush, then
        ends the muxer), so this only has to wait for it. Leaving earlier would orphan the muxer in the
        middle of a chunk.
        """
        with self._lock:
            self._shutdown.set()
            self._want.set()
            thread = self._thread
        if thread is None or thread is threading.current_thread():
            return
        thread.join(timeout=6)
        if thread.is_alive():
            with self._lock:
                stuck = [p for p in (self._proc, self._mux) if p is not None]
            for proc in stuck:
                proc.terminate()
            thread.join(timeout=2)
            for proc in stuck:
                if proc.poll() is None:
                    proc.kill()

    def alive(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def uptime(self) -> float:
        return time.monotonic() - self._up_since if self._up_since else 0.0

    def restart(self) -> None:
        """Re-run the pipeline (e.g. after MediaMTX came back and the RTSP branch is dead)."""
        self.stop(wait=4.0)
        self.ensure()

    # -- command lines ------------------------------------------------------
    # Two processes, one encode. The first turns frames into H.264 and does nothing else, so the live
    # picture depends on nothing but itself. The second takes a copy of that H.264, adds the sound and
    # looks after everything with a file at the end of it.
    def video_cmd(self, width: int, height: int, epoch: float, rtp_port: int | None) -> list[str]:
        cfg = self.cfg
        device = cfg.v4l2_device()
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostats",
               "-progress", self._progress_path()]
        if device:
            # SteamVR's own v4l2loopback node: already flat, already composed, no layer involved
            cmd += ["-f", "v4l2", "-framerate", str(self.fps), "-i", device]
        else:
            # -framerate only names the nominal rate for rate control. The time of each frame is taken
            # from the clock (see wall_clock_filter): numbering frames 1/60 s apart made the video run
            # slow whenever fewer than 60 arrived, the browser delayed everything to keep the sound in
            # sync, and the delay grew for as long as somebody watched.
            cmd += ["-probesize", "32", "-analyzeduration", "0", "-f", "rawvideo", "-pix_fmt", "bgra",
                    "-s", f"{width}x{height}", "-framerate", str(self.fps), "-i", "-"]
        vf = ",".join(filter(None, [wall_clock_filter(epoch), cfg.filter_chain(width, self.height)]))
        cmd += ["-vf", vf, "-fps_mode", "passthrough"]
        if cfg.threads:
            cmd += ["-threads", str(cfg.threads)]
        rate = self.live_bitrate = self.target_bitrate()
        cmd += ["-c:v", "libx264", "-preset", cfg.preset, "-tune", "zerolatency",
                "-maxrate", str(rate), "-bufsize", str(rate * 2),
                # keyframes by the clock, not by count: while the picture stands still only ten frames
                # a second arrive, and segments and new viewers would wait three seconds for one
                "-force_key_frames", "expr:gte(t,n_forced*0.5)", "-g", str(self.fps * 4),
                "-b:v", str(rate), "-pix_fmt", "yuv420p"]
        copy = "f=mpegts:mpegts_copyts=1:flush_packets=1"
        if rtp_port is None:
            return cmd + ["-f", "tee", "-map", "0:v", f"[{copy}]pipe:1"]
        # 1200 bytes fit every path a viewer can come from, including a tunnel; onfail=ignore because
        # losing the recording must not take the live picture with it, nor the other way round. The copy
        # goes through a queue of its own (use_fifo): the muxer reads in fits and starts while it waits
        # for sound, and a full pipe would hold up the live packets behind it.
        return cmd + ["-use_fifo", "1", "-fifo_options", "queue_size=600:drop_pkts_on_overflow=1",
                      "-f", "tee", "-map", "0:v",
                      f"[f=rtp:use_fifo=0:onfail=ignore:payload_type={rtsp_push.VIDEO_PT}]"
                      f"rtp://127.0.0.1:{rtp_port}?pkt_size=1200|[{copy}:onfail=ignore]pipe:1"]

    # -- bitrate and size ---------------------------------------------------
    def target_bitrate(self) -> int:
        wanted = mem_suffix(self.cfg.bitrate)
        return self.quality.bitrate(wanted) if self.cfg.adapt else wanted

    def target_step(self) -> tuple[int, int]:
        """Lines and frames a second for the connections there are, at most what the settings say."""
        cfg = self.cfg
        if not cfg.adapt or cfg.v4l2_device():
            return cfg.height, cfg.fps
        resizes = not cfg.vf and cfg.layout != "passthrough"
        return self.quality.step(mem_suffix(cfg.bitrate), quality.ladder(cfg.height, cfg.fps, resizes))

    def _step_is_due(self) -> bool:
        """True once the picture should be smaller or larger. The size is part of how the encoder starts."""
        target = self.target_step()
        if target == (self.height, self.fps):
            return False
        log(f"picture {self.height}p{self.fps} -> {target[0]}p{target[1]} ({self.quality.note() or 'recovered'})")
        return True

    def follow_quality(self) -> None:
        """Bring the running encoder to the bitrate the connections can take.

        For x264 this restarts the session, so it must not be called from the session's own thread.
        """
        target = self.target_bitrate()
        if not self.live_bitrate or not self.alive() or abs(target - self.live_bitrate) < 0.03 * self.live_bitrate:
            return
        if self._encoder_name == "hardware":
            proc = self._proc
            try:
                if proc is not None and proc.stdin is not None:
                    os.write(proc.stdin.fileno(), f"bitrate {target}\n".encode())
                    self.live_bitrate = target
            except (OSError, ValueError):
                pass                                  # it is on its way out; the next one starts right
        elif (time.monotonic() - self._restarted_at > (2.5 if target < self.live_bitrate else 10)
              and (not 0.75 < target / self.live_bitrate < 1.33 or target >= self.quality.ceiling(mem_suffix(self.cfg.bitrate)))):
            # x264 cannot change its mind while running; a restart is a 0.3 s freeze, so only for a real change
            self._restarted_at = time.monotonic()
            log(f"bitrate {fmt_size(self.live_bitrate)} -> {fmt_size(target)} ({self.quality.note() or 'recovered'})")
            self.restart()

    def hw_binary(self) -> str | None:
        """Path of the hardware encoder helper when it can carry this configuration, else None."""
        cfg = self.cfg
        if (cfg.encoder == "x264" or self._hw_failed or cfg.v4l2_device() or cfg.vf
                or cfg.layout == "passthrough"):
            return None
        if self._hw_path is None:
            self._hw_path = find_sfenc()
        return self._hw_path or None

    def hw_cmd(self, binary: str, epoch: float, rtp_port: int | None) -> list[str]:
        cfg = self.cfg
        self.live_bitrate = self.target_bitrate()
        shot = views.view(cfg.layout, self.height)
        lens = ["--pose", self.pose.path, "--tell", TURN_PATH, "--fov", str(cfg.fov), "--steady", str(views.STEADY[cfg.steady]),
                "--level", str(int(cfg.level))] if self.lens else []
        return [binary, "--shm", cfg.shm, "--layout", cfg.layout, "--fps", str(self.fps), *lens,
                "--size", f"{shot.width}x{shot.height}",
                "--bitrate", str(self.live_bitrate), "--rtp", str(rtp_port or 0),
                "--epoch", f"{epoch:.6f}", "--stats", self._progress_path()]

    def mux_cmd(self, start_no: int, epoch: float, audio: str | None = None,
                opus_port: int | None = None, container: str = "mpegts", mic: str | None = None) -> list[str]:
        cfg = self.cfg
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostats", "-copyts",
               "-probesize", "200000", "-fflags", "nobuffer", "-f", container, "-i", "pipe:0"]
        maps = ["-map", "0:v"]
        if audio:
            cmd += audio_input_args(audio, epoch)
            live = saved = "1:a"
            if mic:
                # both come from the same sound server and its one clock, so they cannot drift apart
                live, saved = "[live]", "[saved]"
                split = "asplit=2[live][saved]" if opus_port is not None else "anull[saved]"
                cmd += audio_input_args(mic, epoch)
                cmd += ["-filter_complex", f"[1:a][2:a]amix=inputs=2:duration=first:normalize=0,{split}"]
            if opus_port is not None:
                # WebRTC takes Opus and nothing else. Its own output, so it waits for no picture.
                cmd += ["-map", live, "-c:a", "libopus", "-b:a", "96k", "-ar", "48000", "-ac", "2",
                        "-application", "lowdelay", "-frame_duration", "10",
                        "-payload_type", str(rtsp_push.AUDIO_PT), "-f", "rtp",
                        f"rtp://127.0.0.1:{opus_port}?pkt_size=1200"]
            maps += ["-map", saved]
        codecs = ["-c:v", "copy"]
        if audio:
            codecs += ["-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2"]
        playlist = os.path.join(cfg.hls_dir, "live.m3u8")
        rec = None if cfg.disk_full else cfg.record_dir()
        if not rec:
            return cmd + maps + codecs + [
                "-f", "hls", "-hls_time", str(cfg.hls_time), "-hls_list_size", str(cfg.hls_window),
                "-hls_delete_threshold", "4", "-start_number", str(start_no),
                "-hls_flags", HLS_FLAGS, playlist]
        opts = (f"hls_time={cfg.hls_time}:hls_list_size={cfg.hls_window}:hls_delete_threshold=4:"
                f"start_number={start_no}:"
                f"hls_flags={HLS_FLAGS}:"
                f"hls_segment_filename={cfg.hls_dir}/live%d.ts")
        # mp4 chunks, not one long file: each chunk is playable as soon as it is closed, and a
        # power cut costs the open chunk instead of the whole session. fragmented mp4 flags do
        # not survive the segment muxer (the files come out undecodable), so plain mp4 it is.
        os.makedirs(rec, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        ropts = f"segment_time={max(10, int(cfg.record_time))}:segment_format=mp4:reset_timestamps=1"
        return cmd + maps + codecs + [
            "-f", "tee", f"[f=hls:{opts}]{playlist}|"
                         f"[f=segment:{ropts}:onfail=ignore]{rec}/rec-{stamp}-%03d.mp4"]

    def _progress_path(self) -> str:
        return f"/tmp/streamframe-progress-{self.cfg.port}.log"

    def _progress(self, key: str) -> float:
        """Latest value of `key` from the encoder's own report; 0.0 when there is none.

        ffmpeg appends to this file for as long as it runs, so only the end of it is read.
        """
        try:
            with open(self._progress_path(), "rb") as fh:
                fh.seek(max(0, os.fstat(fh.fileno()).st_size - 2048))
                lines = fh.read().decode("utf-8", "replace").splitlines()
        except OSError:
            return 0.0
        for line in reversed(lines):
            if line.startswith(key + "="):
                try:
                    return float(line.split("=", 1)[1].strip())
                except ValueError:
                    return 0.0
        return 0.0

    def encoder_fps(self) -> float:
        """fps reported by the encoder itself, good for sources we cannot sample."""
        return self._progress("fps")

    def encode_ms(self) -> float | None:
        """Typical time from picking a frame up to its last packet leaving."""
        if self._encoder_name == "hardware":
            return self._progress("encode_ms") or None
        return self._push.delay_ms() if self._push else None

    def _segment_base(self) -> int:
        """Segment numbers must keep growing across restarts, or a browser replays a cached
        live0.ts that now holds different bytes."""
        if self._seq_no is None:
            highest = 0
            try:
                for name in os.listdir(self.cfg.hls_dir):
                    m = re.match(r"live(\d+)\.ts$", name)
                    if m:
                        highest = max(highest, int(m.group(1)) + 1)
            except OSError:
                pass
            self._seq_no = highest
        return self._seq_no

    # -- supervisor ---------------------------------------------------------
    def _supervise(self) -> None:
        while not self._shutdown.is_set():
            # A settings change stops and starts again at once: keep viewers, request and what is known about
            # the sound source for it. After a real stop nothing may go on working for nobody. This has to
            # stand here, before the wait, because a stop can also arrive between two attempts.
            if not self._want.wait(self.LINGER) and not self._shutdown.is_set():
                self._close_push()
                if self.request is not None:
                    self.request.rest()                  # the compositor gets its time back
                if not self.keep_pose:
                    self.pose.stop()
                self._sound_back, self._mute_until = False, 0.0      # the next viewer gets a fresh try
                self._hw_failed, self._hw_back, self._hw_for = False, False, 60.0
                self._want.wait()
            if self._shutdown.is_set() or not self._want.is_set():
                continue
            began = time.monotonic()
            try:
                rc = self._run_session()
            except Exception as exc:                      # never let the supervisor die
                self.last_error = f"{type(exc).__name__}: {exc}"
                log(f"encoder session failed: {self.last_error}")
                rc = -1
            self.last_exit = rc
            self._seq_no = None                          # re-seed from disk next session
            if self._shutdown.is_set() or not self._want.is_set():
                continue                                 # intentional stop
            if time.monotonic() - began > 10:
                self.restarts = 0                        # it ran fine; this is a fresh crash
            self.restarts += 1
            self._shutdown.wait(min(0.2 * self.restarts, 3.0))
        self._close_push()
        self.pose.stop()
        if self.request is not None:
            self.request.close()

    def _open_ring(self, hw: bool) -> bool:
        """Ask the layer for what this encoder needs and wait for the first ring that has it."""
        cfg = self.cfg
        number = shot = None
        self.lens = False
        if hw and cfg.layout.startswith("mono-flat"):
            self.pose.start()
            self.lens = self.pose.ready()
        else:
            self.pose.stop()                  # nobody needs to know where the head is
        if self.request is not None:
            if hw:
                shot = (views.lens_view(cfg.layout, self.height, cfg.fov) if self.lens
                        else views.view(cfg.layout, self.height))
            number = self.request.ask(self.fps, shot.capture_width if shot else cfg.capture_width,
                                      shot.region if shot else (0.0, 0.0, 1.0, 1.0))
        needed = shot.region if number is not None and shot else (0.0, 0.0, 1.0, 1.0)
        end = time.monotonic() + 2.0
        while not self._shutdown.is_set():
            there = self.ring.open()
            if there and (number is None or not self.ring.takes_requests or self.ring.generation == number):
                return True
            if time.monotonic() > end:
                # nothing is being presented, so no new ring comes. The last picture will do until then, if it
                # shows enough; whoever reads it notices the new one.
                if there and self.ring.covers(needed):
                    return True
                break
            self._shutdown.wait(0.02)
        self.last_error = f"no frames from the compositor ({cfg.shm})"
        return False

    def _publisher(self, opus: bool) -> rtsp_push.Publisher:
        """The connection to MediaMTX. It outlives encoder restarts, so viewers see a short freeze
        instead of losing the stream; only a change in the number of tracks needs a new one."""
        if self._push is not None and self._push.audio != opus:
            self._close_push()
        if self._push is None:
            self._push = rtsp_push.Publisher(self.cfg.rtsp_url or "", opus, log)
            self._push.start()
        return self._push

    def _close_push(self) -> None:
        with self._lock:
            push, self._push = self._push, None
        if push is not None:
            push.close()

    def _run_session(self) -> int:
        cfg = self.cfg
        os.makedirs(cfg.hls_dir, exist_ok=True)
        self.height, self.fps = self.target_step()
        device = cfg.v4l2_device()
        if device:
            return self._run_device(device)
        hw = self.hw_binary()
        if not self._open_ring(bool(hw)):
            self._shutdown.wait(1)
            return -1
        width, height = self.ring.width, self.ring.height
        frame_bytes = width * height * 4
        if hw:
            began = time.monotonic()
            rc = self._run_pipeline(width, height, f"{width}x{height}, hardware", self._watch_hw, hw)
            if time.monotonic() - began > 10:
                self._hw_for = 60.0
            elif rc not in (0, None) and self._want.is_set():
                self._hw_failed, self._hw_again = True, time.monotonic() + self._hw_for
                log(f"hardware encoder failed, using x264 for {self._hw_for:.0f} s at least (see "
                    "/tmp/streamframe-ffmpeg.log)")
                self._hw_for = min(self._hw_for * 2, 900.0)
            return rc
        return self._run_pipeline(width, height, f"{width}x{height}",
                                  lambda proc: self._feed(proc, frame_bytes))

    def _run_device(self, device: str) -> int:
        """ffmpeg reads the video node itself: no ring, no feeder, no raw frames in Python."""
        if not os.path.exists(device):
            self.last_error = f"source device missing: {device}"
            self._shutdown.wait(2)
            return -1
        return self._run_pipeline(0, 0, f"source={device}", self._watch_device)

    def _sound_is_due(self) -> bool:
        """True once a sound source that had failed works again: worth starting over for.

        The source is tried on the side first. Finding out by restarting would freeze the picture, and
        cost every viewer the connection, each time the answer is still no.
        """
        if self._sound_back:
            self._sound_back, self._mute_until = False, 0.0
            return True
        if not self._game_sound and self._mute_until and time.monotonic() >= self._mute_until:
            self._mute_for = min(self._mute_for * 2, 900.0)
            self._mute_until = time.monotonic() + self._mute_for

            def probe() -> None:
                if sound_works(self.cfg):
                    log("audio: the sound source is back")
                    self._sound_back = True
            threading.Thread(target=probe, name="sound-probe", daemon=True).start()
        return False

    def _hw_is_due(self) -> bool:
        """True once the video chip that had failed answers again. x264 costs the game a core and more, so a
        chip that was only busy for a moment must not be given up for the rest of the evening."""
        if self._hw_back:
            self._hw_back = self._hw_failed = False
            log("the hardware encoder answers again")
            return True
        if self._hw_failed and time.monotonic() >= self._hw_again:
            self._hw_again = time.monotonic() + self._hw_for

            def probe() -> None:
                try:
                    self._hw_back = subprocess.run([self._hw_path, "--probe"], capture_output=True, timeout=5).returncode == 0
                except (OSError, subprocess.SubprocessError):
                    pass
            threading.Thread(target=probe, name="hw-probe", daemon=True).start()
        return False

    def _clock_was_set(self) -> bool:
        """Picture and sound are stamped with the wall clock. When that gets set, after a boot or a sleep, the
        stamps jump with it, and players stand still until they have caught up."""
        moved = time.time() - time.monotonic() - self._clock
        if not self._clock or abs(moved) < 0.3:
            return False
        log(f"the clock was set by {moved:+.1f} s, starting the stream over")
        return True

    def _start_over(self) -> bool:
        """Something changed under the running session that only a new one can take in."""
        return self._sound_is_due() or self._hw_is_due() or self._clock_was_set() or self._step_is_due()

    def follow_sound(self) -> None:
        """Headphones plugged in or out: the sound moves to another device, so listen there. Asked every few
        seconds; the same new answer twice counts, because devices come and go while they switch."""
        if not self.alive() or self._mute_until:
            return
        sound, mic = self._heard
        now = ((resolve_audio(self.cfg) if self._game_sound and self.cfg.audio == "auto" else None) or sound,
               (resolve_mic() if self._mic else None) or mic)
        if now == self._heard:
            self._heard_next = None
        elif now == self._heard_next:
            log(f"audio: the sound moved to {now[0] or now[1]}, following it")
            self._heard_next, self._sound_back = None, True
        else:
            self._heard_next = now

    def _watch_device(self, proc: subprocess.Popen) -> int:
        return self._watch(proc, lambda: None)

    def _watch_hw(self, proc: subprocess.Popen) -> int:
        """The helper reads the ring itself; keep the numbers the page asks about up to date."""
        before = self.frames

        def tick() -> None:
            self.ring.peek()
            if self.ring.stale():
                self.ring.open()
            self.frames = before + int(self._progress("frame"))
            if self.lens:
                self.pose.start()                     # SteamVR may have restarted and taken it along
            self.follow_quality()
        return self._watch(proc, tick)

    def _watch(self, proc: subprocess.Popen, tick) -> int:
        while proc.poll() is None:
            if self._shutdown.is_set() or not self._want.is_set():
                break
            mux = self._mux
            if mux is not None and mux.poll() is not None:
                self.last_error = f"muxer exited (rc={mux.returncode})"
                break                                 # HLS and sound are gone; start the pair again
            if self._start_over():
                break
            tick()
            time.sleep(0.1)
        asked = proc.poll() is None
        if asked:
            proc.terminate()
        if proc.stdin is not None:
            proc.stdin.close()
        try:
            rc = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            rc = -1
        log(f"encoder stopped (rc={rc})")
        return 0 if asked else rc

    def _run_pipeline(self, width: int, height: int, what: str, drive, hw: str | None = None) -> int:
        """Start both processes and the publisher, hand the encoder to `drive`, take it all down again."""
        cfg = self.cfg
        start_no = self._segment_base()
        self._seq_no = start_no + cfg.hls_window + 2     # never reuse a number, even if files vanish
        audio = None if self._mute_until else resolve_audio(cfg)
        if cfg.audio and not audio and not self._mute_until:
            self._mute_until = time.monotonic() + self._mute_for       # no sink yet: keep looking for one
        self._game_sound = bool(audio)
        mic = resolve_mic() if cfg.mic else None
        if cfg.mic and not mic:
            cfg.mic = False
            log("microphone: there is none, switched off")
        with_mic = bool(mic)
        self._heard, self._heard_next = (audio, mic), None
        self._mic_kept |= with_mic
        if mic and not audio:
            audio, mic = mic, None                       # nothing else to hear
        opus = bool(audio) and bool(cfg.rtsp_url) and libopus_available()
        epoch = time.time()
        self._clock = epoch - time.monotonic()
        push = mux = None
        fferr = self._ffmpeg_log()
        began = time.monotonic()
        try:
            if cfg.rtsp_url:
                push = self._publisher(opus)
            ports = push.ports if push else []
            rtp_port = ports[0] if ports else None
            mux_cmd = self.mux_cmd(start_no, epoch, audio, ports[1] if opus else None,
                                   "flv" if hw else "mpegts", mic)
            video_cmd = (self.hw_cmd(hw, epoch, rtp_port) if hw
                         else self.video_cmd(width, height, epoch, rtp_port))
            self._encoder_name = "hardware" if hw else "x264"
            try:
                os.unlink(self._progress_path())      # numbers of the previous session are not ours
            except OSError:
                pass
            if cfg.verbose:
                log("encoder:", " ".join(video_cmd))
                log("muxer:", " ".join(mux_cmd))
            mux = subprocess.Popen(self._nice(mux_cmd, cfg.nice), stdin=subprocess.PIPE, stderr=fferr)
            proc = subprocess.Popen(
                self._nice(video_cmd, cfg.nice), stderr=fferr, stdout=mux.stdin,
                stdin=subprocess.DEVNULL if cfg.v4l2_device() else subprocess.PIPE)
            mux.stdin.close()                 # the encoder owns it now; ours would hide its end
            with self._lock:
                self._proc, self._mux = proc, mux
                self._over.clear()
            self._sound = bool(audio)
            if with_mic != self._mic:
                self._mic = with_mic
                tell_wearer(with_mic)
            self.sessions += 1
            self.started_at, self._up_since = time.time(), time.monotonic()
            log(f"encoder started (layout={cfg.layout}, {what}, "
                f"{self.height}p{self.fps}, {fmt_size(self.live_bitrate)} of {cfg.bitrate})")
            return drive(proc)
        finally:
            if mux is not None:
                if audio and mux.poll() is not None and time.monotonic() - began < 10:
                    # a sound device that went away must cost the sound, not the picture
                    if with_mic:                      # perhaps it was only the microphone: go on without it
                        cfg.mic = False
                        log("microphone: the sound failed with it, switched off")
                    else:
                        log(f"audio: the sound source failed, next try in {self._mute_for:.0f} s")
                        self._mute_until = time.monotonic() + self._mute_for
                elif audio and time.monotonic() - began >= 10:
                    self._mute_for = 60.0
                self._finish_mux(mux)
            with self._lock:
                self._proc = self._mux = None
                self._over.set()
            self._up_since = 0.0                      # the gap until the next one is ours, not the connection's
            self._close_log(fferr)

    @staticmethod
    def _finish_mux(mux: subprocess.Popen) -> None:
        """Let the last segment and the last mp4 chunk close properly.

        The sound input never ends by itself, so the end of the picture is not enough to stop it; SIGTERM
        is ffmpeg's own clean stop and writes the trailers.
        """
        try:
            mux.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            mux.terminate()
            try:
                mux.wait(timeout=5)
            except subprocess.TimeoutExpired:
                mux.kill()
                mux.wait()

    @staticmethod
    def _nice(cmd: list[str], level: int) -> list[str]:
        """ffmpeg must lose every CPU race against the game it is recording."""
        if level and shutil.which("nice"):
            return ["nice", "-n", str(level)] + cmd
        return cmd

    @staticmethod
    def _close_log(stream) -> None:
        # _ffmpeg_log hands back either a file or subprocess.DEVNULL, which is the int -3
        if not isinstance(stream, int):
            stream.close()

    def _ffmpeg_log(self):
        path = "/tmp/streamframe-ffmpeg.log"
        try:
            if os.path.exists(path) and os.path.getsize(path) > 5 * 1024 * 1024:
                os.unlink(path)                       # keep a restart loop from filling /tmp
            return open(path, "ab", buffering=0)
        except OSError:
            return subprocess.DEVNULL

    def _feed(self, proc: subprocess.Popen, frame_bytes: int) -> int:
        """Hand every new frame to ffmpeg the moment it lands in the ring.

        Writing on a fixed 60 Hz tick made a frame wait up to a whole tick for its turn and sent
        duplicates whenever the compositor ran slower. Frames carry their own time now, so the only
        reason to repeat one is to keep the playlist and the players alive while nothing is presented.
        """
        cfg = self.cfg
        interval = 1.0 / self.fps
        due = 0.0                                     # earliest moment the next frame may go, for the fps cap
        last_seq, sent = 0, 0
        last_write = t_report = t_stat = time.monotonic()
        stdin = proc.stdin
        if stdin is None:
            return -1
        frame = bytes(frame_bytes)
        shape = (self.ring.width, self.ring.height, self.ring.region)
        rc = -1
        try:
            while not self._shutdown.is_set():
                if proc.poll() is not None:
                    rc = proc.returncode
                    return rc if rc is not None else -1
                if not self._want.is_set():
                    break                             # idle stop requested
                mux = self._mux
                if mux is not None and mux.poll() is not None:
                    self.last_error = f"muxer exited (rc={mux.returncode})"
                    break                             # HLS and sound are gone; start the pair again
                if self._start_over():
                    break
                now = time.monotonic()
                if now - t_stat > 2:
                    t_stat = now
                    if self.ring.stale():             # compositor restarted -> new ring inode
                        log("ring recreated by the compositor, reopening")
                        if self.ring.open():
                            if (self.ring.width, self.ring.height, self.ring.region) != shape:
                                # ffmpeg was told the old size and would read the new frames as noise
                                log("capture size changed, restarting the encoder")
                                return 0
                            last_seq = 0
                newer = None
                if now >= due:
                    last_seq, newer = self.ring.latest(last_seq, frame_bytes)
                if newer is not None:
                    frame = newer
                    # a running deadline, like the layer's: 80 Hz in, 60 out averages 60, not 40
                    due = max(due + interval, now - interval)
                elif now - last_write < STILL_INTERVAL:
                    time.sleep(POLL_INTERVAL)
                    continue
                try:
                    stdin.write(frame)
                except (BrokenPipeError, ValueError):
                    rc = proc.poll()
                    return rc if rc is not None else -1
                except OSError as exc:
                    self.last_error = f"write: {exc}"
                    return -1
                last_write = time.monotonic()
                if self._push is not None:
                    self._push.frame_sent(now)
                sent += 1
                self.frames += 1
                if last_write - t_report >= 10 and cfg.verbose:
                    log(f"pushed {sent / (last_write - t_report):.1f} fps")
                    sent, t_report = 0, last_write
        finally:
            try:
                if not stdin.closed:
                    stdin.close()
            except OSError:
                pass
            try:
                rc = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                rc = -1
            log(f"encoder stopped (rc={rc})")
        return rc

    # -- reporting ----------------------------------------------------------
    def readers(self) -> int:
        """Viewers connected through MediaMTX (RTSP/WebRTC), cached for 2 s: every player polls
        /status every 3 s and must not block on a wedged MediaMTX."""
        if not self.cfg.rtsp_url:
            return 0
        now = time.time()
        with self._lock:
            if now - self._readers_at < 2.0:
                return self._readers_n
        n = 0
        try:
            with urllib.request.urlopen(f"{self.cfg.mediamtx_api}/v3/paths/list", timeout=1.5) as r:
                data = json.loads(r.read().decode())
            n = sum(len(item.get("readers") or []) for item in data.get("items") or [])
        except Exception:
            n = 0
        with self._lock:
            self._readers_at, self._readers_n = now, n
        return n

    def status(self) -> dict:
        return {
            "source": self.cfg.v4l2_device() or "ring",
            "enc_fps": round(self.encoder_fps(), 1) if self.alive() else 0.0,
            "encoder": self.alive(),
            "restarts": self.restarts,
            "sessions": self.sessions,
            "last_exit": self.last_exit,
            "last_error": self.last_error,
            "frames": self.frames,
            "layout": self.cfg.layout,
            "height": self.height,
            "fps_now": self.fps,
            "lens": self.lens and self.alive(),
            "bitrate": self.cfg.bitrate,
            "readers": self.readers(),
            "encode_ms": self.encode_ms() if self.alive() else None,
            "encoder_name": self._encoder_name,
            "bitrate_now": fmt_size(self.live_bitrate) if self.alive() and self.live_bitrate else "",
            "quality_note": self.quality.note() if self.cfg.adapt else "",
            "publishing": bool(self._push and self._push.connected),
            "sound": self._sound,
            "mic": self._mic and self.alive(),
            "hls_time": self.cfg.hls_time,
        }


# ----------------------------------------------------------------------------- http


LAST_REQUEST = 0.0                 # monotonic: a clock that gets set must not look like an hour without viewers


class Runtime:
    """Everything a settings change may touch: the encoder, the eye reader and the saved file.

    A change only counts as done once the new pipeline has been seen running; if it does not survive,
    the previous values go back and the caller gets an error instead of a stream that quietly died.
    """

    def __init__(self, cfg: Config, enc: Encoder, ring: FrameRing):
        self.cfg, self.enc, self.ring = cfg, enc, ring
        self.lock = threading.Lock()       # two changes at once would fight over the same encoder
        self.notes: list[str] = []

    # -- gaze ---------------------------------------------------------------
    def start_gaze(self) -> bool:
        """True when samples will flow; the caller turns a False into an honest note, not a rollback."""
        self.stop_gaze()
        path = self.cfg.gaze_source()
        if not path:
            if self.cfg.gaze not in ("off", "", "0", "no"):
                log(f"gaze: {self.cfg.gaze_shm} not present, reticle stays off")
            return False
        src = EyeSource(path)
        rec = None
        csv_path = self.cfg.gaze_csv_path()
        if csv_path:
            rec = GazeRecorder(csv_path, limit=self.cfg.gaze_limit_bytes())
            if rec.start():
                src.on_sample = rec.write
                log(f"gaze: recording to {csv_path}")
            else:
                log(f"gaze: cannot record — {rec.error}")
                rec = None
        if src.start():
            log(f"gaze: reading {path} (abi {src.version})")
        else:
            log(f"gaze: unavailable — {src.error}")
            src = None
            if rec is not None:
                rec.stop()
                rec = None
        # the request handlers read these two straight off the class; one writer keeps them honest
        Handler.gaze, Handler.gaze_rec = src, rec
        return src is not None

    def stop_gaze(self) -> None:
        for obj in (Handler.gaze, Handler.gaze_rec):
            if obj is not None:
                obj.stop()
        Handler.gaze, Handler.gaze_rec = None, None

    def shutdown(self) -> None:
        self.stop_gaze()

    # -- settings -----------------------------------------------------------
    def describe(self) -> dict:
        return {"settings": prefs.current(self.cfg), "limits": prefs.LIMITS,
                "layouts": sorted(LAYOUTS), "persisted": prefs.settings_path(self.cfg),
                "restart_fields": sorted(prefs.ENCODER_FIELDS)}

    def change(self, payload: dict) -> dict:
        """Validate, apply, prove it runs, persist — in that order, with rollback in the middle."""
        values = prefs.validate(payload)              # ValueError -> 400, nothing touched
        with self.lock:
            self.notes = []
            before = prefs.snapshot(self.cfg, values)
            prefs.apply(self.cfg, values)
            restarted = False
            try:
                # validate the folder on every change, not only when recording is switched on:
                # a path that became unwritable should not be discovered at the next chunk boundary
                if self.cfg.record_dir():
                    prefs.check_record_dir(self.cfg)
                if set(values) & prefs.ENCODER_FIELDS:
                    restarted = True
                    ok, why = self._restart_verified()
                    if not ok:
                        raise RuntimeError(why)
                    if values.get("mic") and not self.cfg.mic:
                        self.notes.append("the microphone did not answer and is off again")
                if "gaze" in values:
                    if values["gaze"]:
                        if not self.start_gaze():
                            # the preference is real, the source is not there yet: say so instead of
                            # claiming a reticle that nobody will see
                            self.notes.append("gaze saved, but the runtime is not publishing eye data "
                                              "right now — the reticle stays off until it does")
                    else:
                        self.stop_gaze()
            except (ValueError, RuntimeError):
                prefs.restore(self.cfg, before)
                if restarted:
                    self._restart_verified()          # put the pipeline that worked back
                if "gaze" in values:
                    self.start_gaze() if before.get("gaze") else self.stop_gaze()
                raise
            path = prefs.settings_path(self.cfg)
            if path:
                try:
                    # only what just ran: a value that failed the check above never reaches the disk
                    prefs.save(path, prefs.current(self.cfg))
                except OSError as exc:
                    self.notes.append(f"applied, but not saved: {exc}")
            return {"settings": prefs.current(self.cfg), "restarted": restarted,
                    "notes": self.notes}

    def _restart_verified(self) -> tuple[bool, str]:
        """Watch the new pipeline: one that dies at once is a bad setting, not a slow start.

        Waiting out a fixed deadline made every save feel broken — eight seconds of nothing while the
        encoder had been up for half a second. Frames are the proof that actually matters, so a pipeline
        whose frame count rises twice is done being suspicious and returns at once; the deadline is only
        the sad path, for a pipeline that stays alive without producing anything.
        """
        self.enc.stop(wait=6.0)
        before = self.enc.sessions
        self.enc.ensure()
        started = time.time()
        deadline = started + 8.0
        rising, last = 0, self.enc.frames
        while time.time() < deadline:
            time.sleep(0.2)
            if not self.enc.alive():
                if self.enc.sessions == before and time.time() - started < 3:
                    continue                          # not up yet is not the same as gone again
                return False, self.enc.last_error or "the encoder stopped right after the change"
            if self.enc.frames > last:
                # not "twice in a row": the hardware helper reports once a second, we look five times
                rising, last = rising + 1, self.enc.frames
                if rising >= 2:
                    return True, ""
        return (True, "") if self.enc.alive() else (False, "the encoder did not start")


def log(*parts: object) -> None:
    print(time.strftime("%H:%M:%S"), *parts, flush=True)


class Handler(http.server.SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30                     # a half-open client must not pin a thread forever
    cfg: Config
    enc: Encoder
    ring: FrameRing
    runtime: Runtime
    pairing: pairing.Pairing | None = None
    rest: rest.Rest | None = None
    gaze: EyeSource | None = None
    gaze_rec: GazeRecorder | None = None

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=self.cfg.hls_dir, **kw)

    # -- helpers ------------------------------------------------------------
    def end_headers(self):
        # a request line that is not HTTP is answered before there is a path
        path = urlparse(getattr(self, "path", "")).path
        if path.endswith(".m3u8") or path.endswith(".ts") or path in ("/", "/index.html"):
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
        # deliberately no Access-Control-Allow-Origin: with "*" any web page open in a browser on this
        # network could read the hotspot password and the gaze feed
        super().end_headers()

    def guess_type(self, path):
        name = str(path)
        if name.endswith(".m3u8"):
            return "application/vnd.apple.mpegurl"
        if name.endswith(".ts"):
            return "video/mp2t"
        return super().guess_type(name)

    def _given_token(self, query: dict) -> str:
        given = (query.get("token") or [""])[0]
        if not given:
            auth = self.headers.get("Authorization", "")
            if auth.lower().startswith("bearer "):
                given = auth[7:].strip()
        if not given:
            for part in self.headers.get("Cookie", "").split(";"):
                name, _, value = part.strip().partition("=")
                if name == "streamframe_token":
                    given = value
        return given

    def _authorized(self, query: dict) -> bool:
        token = self.cfg.token
        if not token:
            return True
        given = self._given_token(query)
        # compare_digest on str demands pure ASCII and raises TypeError otherwise — and a TypeError
        # inside a request handler is a dropped connection, not a 401. Compare bytes instead.
        return hmac.compare_digest(given.encode("utf-8"), token.encode("utf-8"))

    def _from_headset(self) -> bool:
        """A request made on the headset itself, not one that a proxy or a tunnel there passes on."""
        host = self.headers.get("Host", "")
        name = host[1:].split("]")[0] if host.startswith("[") else host.split(":")[0]
        passed_on = any(h in self.headers for h in ("X-Forwarded-For", "X-Forwarded-Host", "Forwarded", "Via"))
        try:
            here = ipaddress.ip_address(self.client_address[0].removeprefix("::ffff:")).is_loopback
        except ValueError:
            here = False
        return here and not passed_on and name.lower() in ("localhost", "127.0.0.1", "::1")

    def _paired(self) -> str:
        """The id of the paired device that asks, "" when it is none."""
        for part in self.headers.get("Cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == pairing.COOKIE and self.pairing is not None:
                return self.pairing.known(value)
        return ""

    def _may_control(self) -> bool:
        """Watching is for everybody who gets here. Changing the stream is not."""
        # with a token set, nobody without it comes this far (_authorized)
        return self.cfg.control == "open" or bool(self.cfg.token) or self._from_headset() or bool(self._paired())

    def _resting(self) -> bool:
        return self.rest is not None and self.rest.asleep

    def _refuse_control(self, head: bool = False) -> None:
        self._json({"error": "pair this device first: open the settings of the page", "pair": True}, 403, head=head)

    def _pair(self, what: str, payload: dict) -> None:
        """The requests under /api/pair."""
        if self.pairing is None:
            self._json({"error": "pairing is not available"}, 404)
            return
        try:
            if what == "start":
                self._json(self.pairing.start(pairing.device_name(self.headers.get("User-Agent", "")),
                                              self.client_address[0].removeprefix("::ffff:")))
            elif what == "cancel":
                self.pairing.cancel(str(payload.get("id", "")))
                self._json({"ok": True})
            elif what == "forget":
                if not self._may_control():
                    self._refuse_control()
                    return
                self._json({"ok": self.pairing.forget(str(payload.get("device", "")))})
            else:
                secret = self.pairing.confirm(str(payload.get("id", "")), str(payload.get("code", "")))
                self._json({"ok": True}, cookie=f"{pairing.COOKIE}={secret}; Path=/; Max-Age=31536000; "
                                                "SameSite=Strict; HttpOnly")
        except pairing.Refused as exc:
            self._json({"error": str(exc), "wait": round(exc.wait)}, 429 if exc.wait else 409)

    def _send(self, data: bytes) -> int:
        """Write the whole buffer: with an unbuffered wfile a single write() may accept only part."""
        view = memoryview(data)
        total = 0
        while view:
            sent = self.wfile.write(view)
            if not sent:
                raise BrokenPipeError("client went away")
            view = view[sent:]
            total += sent
        return total

    def _json(self, payload: dict, code: int = 200, head: bool = False, cookie: str = "") -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        if not head:
            self._send(body)

    def _asset(self, path: str, ctype: str, head: bool = False, max_age: int = 3600) -> None:
        """A file from server/web/ that the page loads by itself (the QR encoder)."""
        try:
            with open(path, "rb") as fh:
                body = fh.read()
        except OSError:
            self._json({"error": "not found"}, 404, head=head)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", f"public, max-age={max_age}")
        self.end_headers()
        if not head:
            self._send(body)

    def _beacon(self, query: dict) -> None:
        text = (query.get("e") or [""])[0][:200]
        text = text.replace("\r", " ").replace("\n", " ")      # no log-line forging
        path = BEACON_LOG
        try:
            # /tmp is tmpfs on SteamOS: an unauthenticated, unbounded append is a way to fill RAM
            if os.path.exists(path) and os.path.getsize(path) > BEACON_MAX_BYTES:
                os.replace(path, path + ".1")
            with open(path, "a") as fh:
                fh.write(f"{time.strftime('%H:%M:%S')} {self.client_address[0]} {text}\n")
        except OSError:
            pass
        self.send_response(204)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _picture_state(self) -> dict:
        if self.cfg.v4l2_device():
            # a device is only observed through ffmpeg; the newest closed segment is our clock, so
            # the age is an upper bound (up to one hls_time stale) — say so instead of pretending
            newest = 0.0
            try:
                for name in os.listdir(self.cfg.hls_dir):
                    if name.endswith(".ts"):
                        newest = max(newest, os.path.getmtime(os.path.join(self.cfg.hls_dir, name)))
            except OSError:
                pass
            age = max(0.0, time.time() - newest) if newest else None
            return {"source": "segment", "age": None if age is None else round(age, 1),
                    "frozen": bool(age is not None and age > 3 * max(1, self.cfg.hls_time)),
                    "seq": None, "torn": 0}
        age = self.ring.age()
        return {"source": "ring", "age": None if age is None else round(age, 1),
                "frozen": bool(age is not None and age > 2.0),
                "seq": self.ring.last_seq, "torn": self.ring.torn}

    def _record_status(self) -> dict:
        directory = self.cfg.record_dir()
        if not directory:
            return {"enabled": False}
        files = record_files(directory)
        return {"enabled": True, "waiting": "the disk is nearly full" if self.cfg.disk_full else "",
                "dir": directory, "files": len(files),
                "bytes": sum(f["bytes"] for f in files), "limit": self.cfg.record_limit_bytes(),
                # wall clock of the running session: what the REC timer counts from
                "since": int(self.enc.started_at) if getattr(self.enc, "started_at", 0) else None}

    def _serve_file(self, path: str, head: bool, ctype: str = "video/mp2t",
                    attachment: str | None = None) -> None:
        """Segments with single-range support: AVPlayer asks for ranges even on live HLS."""
        try:
            size = os.path.getsize(path)
            fh = open(path, "rb")
        except OSError:
            self.send_error(404, "file not found")
            return
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range", "")
        if rng.startswith("bytes=") and "," not in rng:
            first, _, last = rng[6:].partition("-")
            try:
                if first:
                    start = max(0, int(first))
                    end = int(last) if last else size - 1
                elif last:                              # suffix range: the last N bytes
                    start = max(0, size - int(last))
                end = min(end, size - 1)
                if start >= size or start > end:
                    # a range past the end is unsatisfiable; pretending it is the whole segment
                    # makes AVPlayer re-request a file it thinks is already streaming fine
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                code = 206
            except ValueError:
                start, end, code = 0, size - 1, 200
        with fh:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            if attachment:
                self.send_header("Content-Disposition", f'attachment; filename="{attachment}"')
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if code == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if head:
                return
            fh.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                try:
                    self._send(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                remaining -= len(chunk)

    # -- routing ------------------------------------------------------------
    def _body(self, limit: int = 8192) -> dict:
        """Read a small JSON object from the request body."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            raise ValueError("empty body")
        if length > limit:
            raise ValueError(f"body larger than {limit} bytes")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("body is not valid JSON") from None
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        return data

    def _known_host(self) -> bool:
        """False when the browser was sent here under a name that is not ours.

        A web site can point its own domain at this address (DNS rebinding) and the browser then treats
        our answers as that site's own. Addresses and local names cannot be claimed by anybody else.
        """
        host = self.headers.get("Host", "")
        name = (host[1:].split("]")[0] if host.startswith("[") else host.split(":")[0]).lower().rstrip(".")
        if not name or "." not in name or name.endswith((".local", ".ts.net", ".lan", ".home.arpa")):
            return True
        try:
            ipaddress.ip_address(name)
            return True
        except ValueError:
            return name in (os.uname().nodename.lower(), *self.cfg.host_names())

    def _same_origin(self) -> bool:
        """False for a request another web site makes through the viewer's browser."""
        origin = self.headers.get("Origin")
        return not origin or urlparse(origin).netloc == self.headers.get("Host", "")

    def _whep(self, method: str, suffix: str = "") -> None:
        """Hand the WebRTC handshake to MediaMTX.

        Going through this port means the token covers it, the page needs no second port or CORS, and
        MediaMTX's own HTTP listener can stay on loopback. Only the handshake passes here; the media
        flows straight between the browser and MediaMTX.
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= 65536:
            self.close_connection = True          # the body stays unread
            self._json({"error": "bad offer size"}, 400)
            return
        offer = self.rfile.read(length) if length else None
        req = urllib.request.Request(self.cfg.whep_url() + suffix, data=offer, method=method)
        req.add_header("Content-Type", self.headers.get("Content-Type", "application/sdp"))
        try:
            with urllib.request.urlopen(req, timeout=15) as up:
                code, body, kind = up.status, up.read(), up.headers.get("Content-Type", "application/sdp")
                session = (up.headers.get("Location") or "").rstrip("/").rsplit("/", 1)[-1]
        except urllib.error.HTTPError as exc:
            self._json({"error": f"webrtc server answered {exc.code}"}, exc.code)
            return
        except OSError as exc:
            self._json({"error": f"webrtc server unreachable: {exc}"}, 502)
            return
        self.send_response(code)
        self.send_header("Content-Type", kind)
        if session:
            self.send_header("Location", f"/whep/{session}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self._send(body)

    def parse_request(self):
        if not super().parse_request():
            return False
        if not self._known_host():
            self.close_connection = True
            self._json({"error": "unknown host name, open this page by its address "
                                 "(or allow the name with --allow-host)"}, 403)
            return False
        return True

    def do_DELETE(self):
        url = urlparse(self.path)
        session = re.fullmatch(r"/whep/([0-9A-Za-z-]+)", url.path)
        if not self._authorized(parse_qs(url.query)):
            self._json({"error": "unauthorized"}, 401)
        elif not session or not self._same_origin():
            self._json({"error": "not found"}, 404)
        else:
            self._whep("DELETE", "/" + session.group(1))

    def do_POST(self):
        global LAST_REQUEST
        url = urlparse(self.path)
        query = parse_qs(url.query)
        pair = {"/api/pair": "confirm", "/api/pair/start": "start", "/api/pair/cancel": "cancel",
                "/api/pair/forget": "forget"}.get(url.path)
        if url.path not in ("/api/settings", "/api/clip", "/api/quality", "/whep") and not pair:
            self._json({"error": "not found"}, 404)
            return
        if not self._authorized(query):
            self._json({"error": "unauthorized"}, 401)
            return
        if not self._same_origin():
            self.close_connection = True
            self._json({"error": "this request came from another site"}, 403)
            return
        if url.path == "/whep":
            if "person" in query and self.rest is not None:
                self.rest.person()
            LAST_REQUEST = time.monotonic()
            if self._resting():
                self.close_connection = True          # the offer stays unread
                self._json({"error": "nobody wears the headset, the stream rests", "resting": True}, 503)
                return
            self.enc.ensure()
            self._whep("POST")
            return
        try:
            payload = self._body()
        except ValueError as exc:                 # /api/clip takes an empty body: thirty seconds
            if url.path == "/api/clip":
                payload = {}
            else:
                self._json({"error": str(exc)}, 400)
                return
        if pair:
            self._pair(pair, payload)
            return
        if url.path == "/api/quality":
            LAST_REQUEST = time.monotonic()
            if self.enc.uptime() < 5:
                payload.pop("freezes", None)          # that was our own restart, not the connection
            viewer = f"{self.client_address[0]} {str(payload.get('id', ''))[:16]}"
            self.enc.quality.report(viewer, payload, getattr(self.enc, "live_bitrate", 0))
            self._json({"ok": True})
            return
        if url.path == "/api/clip":
            LAST_REQUEST = time.monotonic()
            try:
                result = clips.make_clip(self.cfg, payload.get("seconds", 30))
            except (ValueError, TypeError) as exc:
                self._json({"error": str(exc)}, 409)
                return
            self._json({"ok": True, **result})
            return
        if not self._may_control():
            self._refuse_control()
            return
        try:
            result = self.runtime.change(payload)
        except ValueError as exc:                 # validation said no: nothing was touched
            self._json({"error": str(exc), "settings": prefs.current(self.cfg)}, 400)
            return
        except RuntimeError as exc:               # applied, did not survive, put back
            self._json({"error": str(exc), "rolled_back": True,
                        "settings": prefs.current(self.cfg)}, 409)
            return
        LAST_REQUEST = time.monotonic()
        self._json({"ok": True, **result})

    def do_GET(self):
        self._route(False)

    def do_HEAD(self):
        self._route(head=True)

    def _route(self, head: bool) -> None:
        global LAST_REQUEST
        url = urlparse(self.path)
        query = parse_qs(url.query)
        path = url.path

        if path == "/healthz":
            self._json({"ok": True, "version": VERSION}, head=head)
            return
        if path == "/log":
            if not self._authorized(query):
                self._json({"error": "unauthorized"}, 401, head=head)
                return
            self._beacon(query)
            return
        if path == "/qr.js":                      # a <script src> carries no token, and the file is public
            self._asset(os.path.join(HERE, "web", "qr.js"), "application/javascript", head)
            return
        if path in ("/favicon.ico", "/icon.svg", "/apple-touch-icon.png"):
            # Browsers and iOS ask for these on their own, without a token. They are art,
            # not stream data, so they are served like qr.js — public, cached for a day.
            ctype = {"favicon.ico": "image/x-icon", "icon.svg": "image/svg+xml",
                     "apple-touch-icon.png": "image/png"}[path.lstrip("/")]
            self._asset(os.path.join(HERE, "web", path.lstrip("/")), ctype, head, max_age=86400)
            return
        if path == "/wake":                       # MediaMTX runOnDemand target, no token needed
            # an RTSP player that reconnects by itself is no person, and must not end the rest every ten minutes
            if not self._resting():
                self.enc.ensure()
            LAST_REQUEST = time.monotonic()
            self._json({"waking": not self._resting()}, head=head)
            return
        if not self._authorized(query):
            self._json({"error": "unauthorized"}, 401, head=head)
            return
        if path == "/api/pair/code":              # for `python3 pairing.py`, on the headset only
            if self._from_headset() and self.pairing is not None:
                self._json(self.pairing.current() or {}, head=head)
            else:
                self._json({"error": "only on the headset itself"}, 403, head=head)
            return
        # a single clip stays open to whoever knows its name, which is whoever cut it
        if (path in ("/gaze.csv", "/clips") or path.startswith("/recordings")) and not self._may_control():
            self._refuse_control(head)
            return

        # Only what somebody watches with starts the encoder and keeps it going. Anything else may ask for the
        # state as often as it likes without waking the headset.
        if path in ("/", "/index.html", "/live.m3u8") or path.endswith(".ts") or (path == "/status" and "watching" in query):
            LAST_REQUEST = time.monotonic()
            if self.rest is not None and (path in ("/", "/index.html") or "person" in query):
                self.rest.person()
            if not self._resting():
                self.enc.ensure()
            elif path == "/live.m3u8":
                self._json({"error": "nobody wears the headset, the stream rests", "resting": True}, 503, head=head)
                return

        if path == "/api/settings":
            may, me = self._may_control(), self._paired()
            devices = [{**d, "me": d["id"] == me} for d in self.pairing.devices()] if may and self.pairing else []
            self._json({**self.runtime.describe(), "control": may, "devices": devices}, head=head)
            return
        if path == "/api/route":
            self._json(network.describe(self.client_address[0]), head=head)
            return
        if path == "/api/hotspot":
            self._json(hotspot.summary(self.cfg.port), head=head)
            return
        if path == "/status":
            # in ring mode capture fps is sampled from the ring; a device is measured by ffmpeg
            fps = self.enc.encoder_fps() if self.cfg.v4l2_device() else self.ring.fps()
            gaze: dict = {"enabled": self.gaze is not None}
            if self.gaze is not None:
                gaze.update(self.gaze.info())
            if self.gaze_rec is not None:
                gaze["csv"] = self.gaze_rec.info()
            self._json({"fps": round(fps, 1), "gaze": gaze, "record": self._record_status(),
                        "code_shown": bool(self.pairing and self.pairing.screen and self.pairing.screen.busy),
                        "resting": self._resting(),
                        "clip_window": self.cfg.clip_window, "picture": self._picture_state(),
                        **self.enc.status()}, head=head)
            return
        if path == "/gaze":
            self._gaze_json(head)
            return
        if path == "/gaze.sse":
            self._gaze_stream(head)
            return
        if path == "/gaze.csv":
            self._gaze_file(head)
            return
        if path == "/recordings":
            files = record_files(self.cfg.record_dir() or "")
            # the newest chunk is still open while the encoder lives: it has no index yet and will not
            # play, so say so instead of handing out a file that looks broken
            for f in files:
                f["open"] = False
            if files and self.enc.alive():
                files[-1]["open"] = True
            self._json({"enabled": bool(self.cfg.record_dir()), "dir": self.cfg.record_dir() or "",
                        "limit": self.cfg.record_limit_bytes(),
                        "bytes": sum(f["bytes"] for f in files),
                        "files": [{**f, "url": "/recordings/" + f["name"]} for f in files]},
                       head=head)
            return
        if path.startswith("/recordings/"):
            name = path[len("/recordings/"):]
            directory = self.cfg.record_dir()
            if (not directory or "/" in name or ".." in name
                    or not name.startswith("rec-") or not name.endswith(".mp4")):
                self._json({"error": "no such recording"}, 404, head=head)
                return
            self._serve_file(os.path.join(directory, name), head, "video/mp4", name)
            return
        if path == "/clips":
            self._json({"files": clips.clip_files(clips.clips_dir(self.cfg.hls_dir)),
                        "window": self.cfg.clip_window}, head=head)
            return
        if path.startswith("/clips/"):
            name = path[len("/clips/"):]
            if ("/" in name or ".." in name or not name.startswith(clips.CLIP_PREFIX)
                    or not name.endswith(".mp4")):
                self._json({"error": "no such clip"}, 404, head=head)
                return
            self._serve_file(os.path.join(clips.clips_dir(self.cfg.hls_dir), name), head, "video/mp4", name)
            return
        if path in ("/", "/index.html"):
            self._page(head)
            return
        if path == "/live.m3u8":
            target = os.path.join(self.cfg.hls_dir, "live.m3u8")
            for _ in range(100):                  # wait for a *parseable* playlist, not just a file
                try:
                    with open(target, encoding="utf-8", errors="replace") as fh:
                        if "#EXTINF" in fh.read():
                            break
                except OSError:
                    pass
                time.sleep(0.1)
            if head:
                size = os.path.getsize(target) if os.path.exists(target) else 0
                self.send_response(200 if size else 404)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                return
        if path.endswith(".ts"):
            self._serve_file(os.path.join(self.cfg.hls_dir, os.path.basename(path)), head)
            return
        if path != "/live.m3u8":
            # Never the folder itself: the gaze file and clips lie in it, and the base class takes any
            # spelling of a path, "/gaze%2Ecsv" too
            self._json({"error": "not found"}, 404, head=head)
            return
        super().do_GET()

    def _gaze_payload(self) -> dict:
        """Latest sample shaped for a player: degrees, plus -1..1 placement inside the flat image."""
        half_h, half_v = (v / 2.0 for v in self.cfg.gaze_fov_pair())
        lens = getattr(self.enc, "lens", False)
        if lens:                       # the picture is a true flat view, so its edges are known
            half_h = self.cfg.fov / 2.0
            half_v = math.degrees(math.atan(math.tan(math.radians(half_h)) * 9 / 16))
        info = self.gaze.info() if self.gaze is not None else {"available": False, "error": "gaze off"}
        sample = self.gaze.latest() if self.gaze is not None else None
        if sample is None:
            return {"available": False, **info, "fov": [half_h * 2, half_v * 2]}
        if lens:
            x, y = views.on_picture(sample["yaw"], sample["pitch"], self.cfg.fov, picture_turn())
        else:
            x, y = (max(-1.0, min(1.0, v)) for v in (sample["yaw"] / half_h, sample["pitch"] / half_v))
        return {
            **info,
            "fov": [half_h * 2, half_v * 2],
            **sample,
            "x": round(x, 4),
            "y": round(y, 4),
        }

    def _gaze_file(self, head: bool = False) -> None:
        """Serve the recording so far — a snapshot download, not a tail."""
        rec = self.gaze_rec
        path = rec.path if rec is not None else None
        if not path or not os.path.exists(path):
            self._json({"error": "no gaze recording (start with --gaze-csv auto)"}, code=404)
            return
        try:
            fh = open(path, "rb")
        except OSError as exc:
            self._json({"error": f"cannot read {path}: {exc.strerror or exc}"}, code=500)
            return
        with fh:
            size = os.fstat(fh.fileno()).st_size
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Disposition", 'attachment; filename="gaze.csv"')
            self.end_headers()
            if head:
                return
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                try:
                    self._send(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return

    def _gaze_json(self, head: bool = False) -> None:
        self._json(self._gaze_payload(), head=head)

    def _gaze_stream(self, head: bool = False) -> None:
        """Server-sent events: no client library, automatic reconnects, no WebSocket handshake."""
        if self.gaze is None:
            self._json({"available": False, "error": "gaze off"}, 200)
            return
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        if head:                                   # HEAD must not open an hour-long stream
            return
        self._send(b"retry: 1000\n\n")
        last, start, beat = None, time.time(), time.time()
        try:
            while time.time() - start < 3600:
                payload = self._gaze_payload()
                stamp = payload.get("sample_time")
                if stamp != last:
                    last = stamp
                    body = json.dumps(payload, separators=(",", ":")).encode()
                    self._send(b"data: " + body + b"\n\n")
                    beat = time.time()
                elif time.time() - beat > 15:          # keep proxies and sleepy clients awake
                    self._send(b": ping\n\n")
                    self.wfile.flush()
                    beat = time.time()
                time.sleep(1 / 30)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _page(self, head: bool = False) -> None:
        token = self.cfg.token
        html = self.cfg.page
        try:                                  # pick up edits without restarting the daemon
            with open(os.path.join(HERE, "web", "index.html"), encoding="utf-8") as fh:
                html = fh.read()
        except OSError:
            pass
        html = (html.replace("__TOKEN__", json.dumps(token)[1:-1])   # safe inside a JS string
                    .replace("__LAYOUT__", self.cfg.layout))
        body = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if token:
            self.send_header("Set-Cookie",
                             f"streamframe_token={token}; Path=/; SameSite=Lax; HttpOnly")
        self.end_headers()
        if not head:
            self._send(body)

    def log_message(self, format, *args):
        if self.cfg.verbose:
            log(f"{self.address_string()} {format % args}")


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def server_bind(self):
        # HTTPServer.server_bind() calls socket.getfqdn(), which can block for ~35 s on a box
        # whose own hostname does not resolve (common on headless/embedded machines).
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name, self.server_port = str(host), port


def load_page(cfg: Config) -> str:
    for candidate in (os.path.join(HERE, "web", "index.html"),
                      os.path.join(HERE, "index.html")):
        if os.path.exists(candidate):
            with open(candidate, encoding="utf-8") as fh:
                return fh.read()
    return "<!doctype html><video src='live.m3u8' controls autoplay playsinline></video>"


def resolve_audio(cfg: Config) -> str | None:
    """Turn --audio into a PulseAudio/PipeWire source name.

    "auto" means the monitor of the current default sink — on SteamOS the compositor plays through
    PipeWire, so its sink monitor carries exactly the VR audio. Any failure degrades to video-only:
    losing the picture because the sound device moved would be the wrong trade.
    """
    want = (cfg.audio or "").strip()
    if want in ("", "0", "off", "no"):
        return None
    if want == "auto":
        try:
            out = subprocess.run(["pactl", "get-default-sink"], capture_output=True,
                                 text=True, timeout=3)
        except (OSError, subprocess.TimeoutExpired) as exc:
            log(f"audio: cannot ask pactl ({exc}), continuing without sound")
            return None
        sink = out.stdout.strip().splitlines()[0] if out.stdout.strip() else ""
        if not sink:
            log("audio: no default sink, continuing without sound")
            return None
        want = f"{sink}.monitor"
    return want


def resolve_mic() -> str | None:
    """The microphone the headset records from, None when there is none."""
    try:
        out = subprocess.run(["pactl", "get-default-source"], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return None
    name = out.stdout.strip()
    # without a microphone the sound server names what is being played as the default source
    return name if name and not name.startswith("@") and not name.endswith(".monitor") else None


def tell_wearer(on: bool) -> None:
    """A sound in the headset. Anybody who can open the page can switch the microphone on; whoever wears
    the headset has to notice."""
    name = "device-added" if on else "device-removed"
    try:
        subprocess.Popen(["paplay", f"/usr/share/sounds/freedesktop/stereo/{name}.oga"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        log("microphone: no paplay here, so the headset cannot say that it is " + ("on" if on else "off"))


def wall_clock_filter(epoch: float) -> str:
    """Stamp each frame with the time it arrived, counted from `epoch`."""
    return f"settb=1/90000,setpts=(RTCTIME-{int(epoch * 1e6)})/(TB*1000000)"


def sound_works(cfg: Config) -> bool:
    """Record a fifth of a second and throw it away."""
    source = resolve_audio(cfg)
    if not source:
        return False
    try:
        return subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
                               *audio_input_args(source), "-t", "0.2", "-f", "null", "-"],
                              capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def audio_input_args(audio: str, epoch: float | None = None) -> list[str]:
    """ffmpeg input for the audio tap.

    Normally a PipeWire/Pulse monitor of the sink the headset plays into. "lavfi:<graph>" and a
    plain file path are accepted so the audio path can be exercised without a sound server — the
    tests use a sine tone, and the same flag is handy when there is no audio to tap.
    """
    if audio.startswith("lavfi:"):
        return ["-f", "lavfi", "-i", audio[len("lavfi:"):]]
    if os.path.isfile(audio):
        return ["-i", audio]
    # 10 ms of 48 kHz stereo per read: left alone, the server hands over sound in much larger pieces and
    # the browser has to buffer for the longest gap between two of them
    args = ["-fragment_size", "1920", "-i", audio]
    if epoch is not None:                      # pulse stamps with the wall clock; count from our epoch too
        args = ["-itsoffset", f"-{epoch:.6f}"] + args
    return ["-thread_queue_size", "64", "-f", "pulse"] + args


_OPUS: bool | None = None


def picture_turn(path: str = TURN_PATH) -> tuple[float, ...] | None:
    """How the picture is turned against the head right now, None when the encoder does not say."""
    try:
        with open(path, "rb") as fh:
            return struct.unpack("<9f", fh.read(36))
    except (OSError, struct.error):
        return None


def find_tool(name: str) -> str:
    """One of our compiled helpers, "" when it is not built."""
    for folder in ("bin", "build"):
        path = os.path.abspath(os.path.join(HERE, "..", folder, name))
        if os.access(path, os.X_OK):
            return path
    return ""


def find_sfenc() -> str:
    """The hardware encoder helper, "" when it is not built or this machine has no such encoder."""
    for path in (os.path.join(HERE, "..", "bin", "sfenc"), os.path.join(HERE, "..", "build", "sfenc")):
        if os.access(path, os.X_OK):
            try:
                out = subprocess.run([path, "--probe"], capture_output=True, text=True, timeout=5)
            except (OSError, subprocess.SubprocessError):
                continue
            if out.returncode == 0:
                return os.path.abspath(path)
            log(f"hardware encoder not usable: {out.stderr.strip()}")
    return ""


def libopus_available() -> bool:
    """MediaMTX hands WebRTC an Opus track or nothing; without the encoder the browser stays silent."""
    global _OPUS
    if _OPUS is None:
        try:
            out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"],
                                 capture_output=True, text=True, timeout=30).stdout
            _OPUS = " libopus " in out
        except (OSError, subprocess.SubprocessError):
            _OPUS = False
        if not _OPUS:
            log("audio: this ffmpeg has no libopus encoder")
    return _OPUS


def clear_hls(cfg: Config) -> None:
    try:
        names = os.listdir(cfg.hls_dir)
    except OSError:
        return
    for name in names:
        if name.startswith("live") and (name.endswith(".ts") or name.endswith(".m3u8")):
            try:
                os.unlink(os.path.join(cfg.hls_dir, name))
            except OSError:
                pass


def tidy_up(cfg: Config, enc: Encoder) -> None:
    """After the stream has stopped for good."""
    clear_hls(cfg)              # a stale playlist pointing at deleted segments is worse than none
    if enc.forget_mic():        # whoever comes next finds it off, and cannot cut a clip of it either
        shutil.rmtree(clips.recent_dir(cfg.hls_dir), ignore_errors=True)


def watchdog(cfg: Config, enc: Encoder, ring: FrameRing) -> None:
    """Idle stop, bitrate adaptation, recording limit. Never raises out of the loop."""
    ticks = 0
    slow = 0
    mark = (0.0, 0, 0, -1)                      # clock, ring sequence, frames encoded, session
    while True:
        time.sleep(5)
        ticks += 1
        if Handler.pairing is not None:
            Handler.pairing.tick()                # a code nobody typed runs out
        if cfg.adapt and enc.alive() and ticks % 2 == 0 and not cfg.v4l2_device():
            # the compositor has to be producing full-rate frames: if the *game* runs at 40 fps,
            # the encoder will too, and that is not starvation — lowering the bitrate would only
            # make a healthy picture worse
            # both counted over the same ten seconds: ffmpeg's own fps is an average since it started,
            # which stays low for minutes after a pause and used to cost a healthy stream its bitrate
            seen = (time.monotonic(), ring.newest(), enc.frames, enc.sessions)
            took, src, got = seen[0] - mark[0], 0.0, 0.0
            if mark[3] == seen[3] and took > 0:
                src, got = (seen[1] - mark[1]) / took, (seen[2] - mark[2]) / took
            mark = seen
            starving = src > 0.9 * enc.fps and got < 0.85 * enc.fps
            slow = slow + 1 if starving else 0
            if slow >= 3 and enc.uptime() > 20:
                slow = 0
                log(f"encoder cannot keep up ({got:.0f} of {enc.fps} fps), lowering the bitrate")
                enc.quality.too_slow()
        if enc.alive() and enc._encoder_name == "x264":
            enc.follow_quality()
        enc.follow_sound()
        if ticks % 6 == 0:                     # every 30 s is plenty for a size cap
            rec_dir = cfg.record_dir()
            if rec_dir:
                removed = prune_recordings(rec_dir, cfg.record_limit_bytes())
                if removed:
                    log(f"record: pruned {removed} old chunk(s) to stay under {cfg.record_limit}")
                # Whatever fills the disk, older recordings are not the price for it: only stop adding to them.
                # It goes on when there is twice the room, not at the first megabyte
                full = disk_free(rec_dir) < KEEP_FREE * (2 if cfg.disk_full else 1)
                if full != cfg.disk_full:
                    log(f"record: {'less than ' + fmt_size(KEEP_FREE) + ' left on the disk, waiting' if full else 'there is room again'}")
                    cfg.disk_full = full
                    if enc.alive():
                        enc.restart()
        try:
            if not enc.wanted():
                continue
            if LAST_REQUEST and time.monotonic() - LAST_REQUEST > cfg.idle and enc.readers() == 0:
                log("idle, stopping encoder")
                enc.quality.reset()
                enc.stop(wait=4.0)          # returns once the child is reaped
                tidy_up(cfg, enc)
                continue
        except Exception as exc:                      # keep the watchdog alive no matter what
            log(f"watchdog: {type(exc).__name__}: {exc}")


def build_config(argv=None) -> Config:
    ap = argparse.ArgumentParser(description="VR compositor live stream (HLS + RTSP/WebRTC)")
    ap.add_argument("--version", action="version", version=f"streamframe {VERSION}")
    ap.add_argument("--port", type=int, default=int(_env("PORT", 8101)))
    ap.add_argument("--bind", default=_env("BIND", "0.0.0.0"))
    ap.add_argument("--fps", type=int, default=60)
    ap.add_argument("--bitrate", default="4M")
    ap.add_argument("--height", type=int, default=720, choices=views.HEIGHTS,
                    help="lines of the encoded picture; 1080 is meant for the video chip")
    ap.add_argument("--fov", type=int, default=80, choices=views.FOVS,
                    help="degrees the flat view shows from left to right (needs SteamVR's OpenVR library)")
    ap.add_argument("--steady", default="strong", choices=sorted(views.STEADY),
                    help="how much of the head's trembling to take out of the picture (same)")
    ap.add_argument("--level", action=argparse.BooleanOptionalAction, default=True,
                    help="keep the horizon level when the head tilts (same)")
    ap.add_argument("--preset", default="ultrafast")
    ap.add_argument("--encoder", default=_env("ENCODER", "auto"), choices=("auto", "x264"),
                    help="auto = the headset's video chip when it is usable, x264 = always the CPU")
    ap.add_argument("--layout", default=None, choices=sorted(LAYOUTS),
                    help="mono-flat (default for the ring), passthrough (default for a device), "
                         "mono-round, stereo, mono-flat-right")
    ap.add_argument("--gaze", default=_env("GAZE", "auto"),
                    help='eye tracking: "auto" (when /dev/shm/eye-server.mmap exists), "off", or a path')
    ap.add_argument("--gaze-shm", default=_env("GAZE_SHM",
                                                         "/dev/shm/eye-server.mmap"))
    ap.add_argument("--gaze-csv", default=_env("GAZE_CSV", ""),
                    help='append every gaze sample to a CSV: "auto" = <hls-dir>/gaze.csv, or a path')
    ap.add_argument("--unworn", type=float, default=float(_env("UNWORN", 600)),
                    help="seconds nobody wears the headset after which the stream rests, viewers or not; "
                         "0 = never (known only for the flat view on a Steam Frame)")
    ap.add_argument("--gaze-limit", default="200M", help="disk space the gaze recording may take, 0 = no limit")
    ap.add_argument("--gaze-fov", default=_env("GAZE_FOV", "100x90"),
                    help="horizontal x vertical degrees the flat image covers, for reticle placement")
    ap.add_argument("--source", default=_env("SOURCE", "ring"),
                    help='"ring" = Vulkan layer shm (default), "v4l2:/dev/video99" = SteamVR '
                         'headset view, no layer needed')
    ap.add_argument("--vf", default=None, help="raw ffmpeg filter chain (overrides --layout)")
    ap.add_argument("--threads", type=int, default=int(_env("THREADS", 0)),
                    help="x264 threads (0 = auto)")
    ap.add_argument("--nice", type=int, default=int(_env("NICE", 10)),
                    help="nice level for ffmpeg so a game keeps the CPU (0 = off)")
    ap.add_argument("--adapt", action=argparse.BooleanOptionalAction, default=True,
                    help="lower the bitrate while a viewer's connection or the encoder cannot keep up")
    ap.add_argument("--record", default=_env("RECORD", ""),
                    help="mp4 recording dir: a path, 'auto' (~/streamframe-recordings) or '' for off")
    ap.add_argument("--record-time", type=int, default=300,
                    help="seconds per mp4 chunk (each chunk is playable once closed)")
    ap.add_argument("--record-limit", default="20G",
                    help="prune the oldest chunks past this total, e.g. 20G")
    ap.add_argument("--shm", default=_env("CAP_SHM", RING_PATH))
    ap.add_argument("--want", default=_env("CAP_WANT", "auto"),
                    help="where the layer is told what to capture; '' lets it follow its own environment")
    ap.add_argument("--capture-width", type=int, default=int(_env("CAPTURE_WIDTH", 1440)),
                    help="pixels across both eyes for x264; less is cheaper, more is sharper")
    ap.add_argument("--hls-dir", default=_env("HLS", "/tmp/streamframe-hls"))
    ap.add_argument("--hls-time", type=int, default=1)
    ap.add_argument("--hls-window", type=int, default=16)
    ap.add_argument("--clip-window", type=float, default=float(_env("CLIP_WINDOW", 90) or 90),
                    help="seconds of recent stream kept aside for /api/clip; 0 turns it off")
    ap.add_argument("--idle", type=float, default=float(_env("IDLE", 30)))
    ap.add_argument("--audio", default=_env("AUDIO", ""),
                    help='system audio to mux in: "auto" (default sink monitor), a pulse source '
                         'name, a file, or "lavfi:<graph>" for a synthetic tone')
    ap.add_argument("--rtsp-url", default=_env("RTSP", "rtsp://127.0.0.1:8554/vr"),
                    help="extra RTSP output for MediaMTX; empty disables it")
    ap.add_argument("--mediamtx-api", default="http://127.0.0.1:9997")
    ap.add_argument("--webrtc-url", default=_env("WEBRTC", ""))
    ap.add_argument("--token", default=_env("TOKEN", ""))
    ap.add_argument("--control", default=_env("CONTROL", "paired"), choices=("paired", "open"),
                    help="who may change settings, the microphone and see recordings: devices paired with a code "
                         "from the headset, or everybody who may watch. Whoever has the --token may either way")
    ap.add_argument("--allow-host", default=_env("ALLOW_HOST", ""),
                    help="extra host names the page may be opened under, e.g. behind a reverse proxy")
    ap.add_argument("--settings", default=_env("SETTINGS", "auto"),
                    help='where settings changed from the player are stored: "auto" '
                         '(~/.config/streamframe/settings.json), a path, or "" for memory only')
    ap.add_argument("--no-settings", action="store_true",
                    help="ignore the stored file and do not write one (escape hatch)")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)

    if a.no_settings:
        a.settings = ""
    mem_suffix(a.bitrate)                      # fail fast on a bad bitrate
    cfg = Config(**{k: v for k, v in vars(a).items() if k in Config.__dataclass_fields__})
    cfg.gaze_limit_bytes()                     # the same
    if cfg.source not in ("ring", "") and not cfg.v4l2_device():
        raise SystemExit(f"--source must be 'ring' or 'v4l2:<device>', got {cfg.source!r}")
    if cfg.layout is None:
        # a device already delivers a flat, composed picture; the ring needs the fisheye unwarp
        cfg.layout = "passthrough" if cfg.v4l2_device() else "mono-flat"
    cfg.filter_chain()                         # fail fast on a bad layout/filter
    cfg.page = load_page(cfg)
    return cfg


def acquire_lock(cfg: Config):
    """One daemon per machine: two would fight over the playlist and the encoder."""
    path = os.path.join(tempfile.gettempdir(), f"streamframe-{cfg.port}.lock")
    try:
        fh = open(path, "w")
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh.write(str(os.getpid()))
        fh.flush()
        return fh
    except OSError:
        return None


def main(argv=None) -> int:
    cfg = build_config(argv)
    os.makedirs(cfg.hls_dir, exist_ok=True)

    lock = acquire_lock(cfg)
    if lock is None:
        log("another Stream Frame daemon already runs on this machine (lock held)")
        return 1

    clear_hls(cfg)
    ring = FrameRing(cfg.shm)
    ring.open()
    enc = Encoder(cfg, ring)

    # values that a previous session proved to work; a broken file is ignored, not fatal
    stored = prefs.load(prefs.settings_path(cfg) or "")
    if stored:
        try:
            values = prefs.validate(stored)
        except ValueError as exc:
            log(f"settings: ignoring {prefs.settings_path(cfg)} — {exc}")
        else:
            prefs.apply(cfg, values)
            log(f"settings: {len(values)} stored value(s) applied from {prefs.settings_path(cfg)}")

    Handler.cfg, Handler.enc, Handler.ring = cfg, enc, ring
    runtime = Runtime(cfg, enc, ring)
    Handler.runtime = runtime
    runtime.start_gaze()
    where = prefs.settings_path(cfg)
    Handler.pairing = pairing.Pairing(
        os.path.join(os.path.dirname(where), "paired.json") if where else None,
        # beside the real layer only: SteamVR's own mirror (v4l2) goes on showing what is in the headset
        pairing.Screen(find_tool("sfcode"), None if cfg.v4l2_device() else enc.request, ring, log), log=log)
    if enc.request is not None:
        enc.request.rest()                     # tell the layer there is somebody to ask, and nobody watching
    srv = Server((cfg.bind, cfg.port), Handler)

    threading.Thread(target=watchdog, args=(cfg, enc, ring), daemon=True).start()
    Handler.rest = rest.Rest(enc, cfg.unworn, lambda: LAST_REQUEST, lambda: tidy_up(cfg, enc), log=log)
    Handler.rest.start()

    # the last --clip-window seconds stay on disk: a clip is a concat of links, never a re-encode
    shutil.rmtree(clips.recent_dir(cfg.hls_dir), ignore_errors=True)
    keeper = clips.Keeper(cfg.hls_dir, cfg.clip_window, cfg.hls_time) if cfg.clip_window > 0 else None
    if keeper:
        keeper.start()

    stopping = threading.Event()

    def _bye(*_):
        if stopping.is_set():
            return
        stopping.set()
        # nobody else ends a daemon that hangs on its way out (SendSIGKILL=no in the unit)
        last = threading.Timer(15, os._exit, (1,))
        last.daemon = True
        last.start()
        if keeper:
            keeper.stop()
        if Handler.pairing.screen:
            Handler.pairing.screen.clear()
        enc.shutdown()
        runtime.shutdown()
        # shutdown() waits for serve_forever() to return: calling it from this thread deadlocks
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _bye)
    signal.signal(signal.SIGINT, _bye)

    log(f"streamframe on {cfg.bind}:{cfg.port} | layout={cfg.layout} | hls={cfg.hls_dir} | "
        f"{'rtsp=' + cfg.rtsp_url if cfg.rtsp_url else 'hls only'} | idle={cfg.idle:.0f}s")
    try:
        srv.serve_forever()
    finally:
        enc.shutdown()
        srv.server_close()
        try:
            lock.close()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
