"""Publish RTP from local encoders to MediaMTX as one RTSP session.

Why not let ffmpeg publish: a muxer that carries picture and sound waits for one before it writes the
other, and sound is always the later of the two. Measured on the headset that cost 80 ms at the start
and grew from there. Here each encoder sends plain RTP to a loopback port the moment a packet exists and
this thread forwards it, so the picture never waits for anything.

It also outlives MediaMTX: when the server restarts, the thread reconnects and the encoder never notices.
"""
from __future__ import annotations

import collections
import select
import socket
import struct
import threading
import time
from urllib.parse import urlparse

VIDEO_PT, AUDIO_PT = 96, 97


class PublishError(OSError):
    pass


def describe(audio: bool) -> str:
    """The SDP for the session. SPS/PPS travel in band with every keyframe, so nothing here is guessed."""
    lines = ["v=0", "o=- 0 0 IN IP4 127.0.0.1", "s=Stream Frame", "c=IN IP4 0.0.0.0", "t=0 0",
             "m=video 0 RTP/AVP 96", "a=rtpmap:96 H264/90000", "a=fmtp:96 packetization-mode=1",
             "a=control:streamid=0"]
    if audio:
        lines += ["m=audio 0 RTP/AVP 97", "a=rtpmap:97 opus/48000/2", "a=fmtp:97 sprop-stereo=1",
                  "a=control:streamid=1"]
    return "\r\n".join(lines) + "\r\n"


class Splice:
    """Joins the RTP of consecutive encoder processes into one stream.

    Every process starts with its own source id, sequence number and clock. Passed on as they are, a
    restart looks to a browser like a different stream and it stops decoding.
    """

    def __init__(self, rate: int):
        self.rate, self.ssrc = rate, 0x5F000000 + rate
        self._source: int | None = None
        self._seq_shift = self._ts_shift = 0
        self._seq = self._ts = 0
        self._at = 0.0

    def rewrite(self, packet: bytes) -> bytes:
        if len(packet) < 12:
            return packet
        head, mark, seq, ts, ssrc = struct.unpack_from(">BBHII", packet)
        now = time.monotonic()
        if ssrc != self._source:
            first, self._source = self._source is None, ssrc
            gap = 0 if first else max(1, int((now - self._at) * self.rate))
            self._seq_shift = (0 if first else self._seq + 1) - seq
            self._ts_shift = (0 if first else self._ts + gap) - ts
        self._seq, self._ts, self._at = (seq + self._seq_shift) & 0xFFFF, (ts + self._ts_shift) & 0xFFFFFFFF, now
        return struct.pack(">BBHII", head, mark, self._seq, self._ts, self.ssrc) + packet[12:]


class Publisher:
    """Two loopback UDP ports in, one RTSP/TCP connection out."""

    def __init__(self, url: str, audio: bool, log=print):
        self.url, self.audio, self._log = url, audio, log
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.connected = False
        self.packets = 0
        self.last_error = ""
        self._pending: collections.deque = collections.deque(maxlen=120)
        self._delays: collections.deque = collections.deque(maxlen=120)
        self._splice = [Splice(90000), Splice(48000)]
        self._socks = [self._listen()] + ([self._listen()] if audio else [])
        self.ports = [s.getsockname()[1] for s in self._socks]

    @staticmethod
    def _listen() -> socket.socket:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # a keyframe arrives as one burst; the default buffer drops the end of it
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 * 1024 * 1024)
        s.bind(("127.0.0.1", 0))
        s.setblocking(False)
        return s

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="rtsp-push", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)
        for s in self._socks:
            s.close()

    # -- how long encoding takes ----------------------------------------------
    def frame_sent(self, at: float) -> None:
        """A frame picked up at monotonic time `at` went into the encoder."""
        self._pending.append(at)

    def _frame_out(self) -> None:
        # one frame in, one frame out, in order: the encoder runs without lookahead or reordering
        now = time.monotonic()
        while self._pending and now - self._pending[0] > 1.0:
            self._pending.popleft()             # a lost packet must not shift every later pairing
        if self._pending:
            self._delays.append(now - self._pending.popleft())

    def delay_ms(self) -> float | None:
        """Median time from picking a frame up to its last packet leaving, over the last two seconds."""
        delays = sorted(self._delays)
        return round(delays[len(delays) // 2] * 1000, 1) if delays else None

    # -- RTSP ---------------------------------------------------------------
    def _request(self, conn, method: str, url: str, cseq: int, headers: dict, body: str = "") -> dict:
        lines = [f"{method} {url} RTSP/1.0", f"CSeq: {cseq}", "User-Agent: streamframe"]
        lines += [f"{k}: {v}" for k, v in headers.items()]
        if body:
            lines.append(f"Content-Length: {len(body)}")
        conn.sendall(("\r\n".join(lines) + "\r\n\r\n" + body).encode())
        raw = b""
        while b"\r\n\r\n" not in raw:
            chunk = conn.recv(4096)
            if not chunk:
                raise PublishError("server closed the connection")
            raw += chunk
        head = raw.split(b"\r\n\r\n", 1)[0].decode("utf-8", "replace").split("\r\n")
        status = head[0].split(" ", 2)
        if len(status) < 2 or status[1] != "200":
            raise PublishError(f"{method}: {head[0]}")
        return {k.strip().lower(): v.strip() for k, _, v in (line.partition(":") for line in head[1:])}

    def _connect(self) -> socket.socket:
        u = urlparse(self.url)
        conn = socket.create_connection((u.hostname or "127.0.0.1", u.port or 554), timeout=3)
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._request(conn, "ANNOUNCE", self.url, 1, {"Content-Type": "application/sdp"},
                          describe(self.audio))
            session: dict = {}
            for i in range(len(self._socks)):
                got = self._request(conn, "SETUP", f"{self.url}/streamid={i}", 2 + i,
                                    {"Transport": f"RTP/AVP/TCP;unicast;interleaved={2 * i}-{2 * i + 1}"
                                                  ";mode=record", **session})
                session = {"Session": got.get("session", "").split(";")[0]}
            self._request(conn, "RECORD", self.url, 9, {"Range": "npt=0.000-", **session})
        except BaseException:
            conn.close()
            raise
        return conn

    # -- forwarding -----------------------------------------------------------
    def _run(self) -> None:
        complained = False
        while not self._stop.is_set():
            try:
                conn = self._connect()
            except OSError as exc:
                self.last_error = str(exc)
                if not complained:
                    complained = True
                    self._log(f"webrtc: cannot publish to {self.url} ({exc}); retrying quietly")
                self._drain()
                self._stop.wait(0.5)
                continue
            complained, self.connected, self.last_error = False, True, ""
            try:
                self._forward(conn)
            except OSError as exc:
                self.last_error = str(exc)
                if not self._stop.is_set():
                    self._log(f"webrtc: publishing stopped ({exc}); reconnecting")
            finally:
                self.connected = False
                conn.close()

    def _drain(self) -> None:
        """Packets that queued up while nobody listened are old; sending them would add their age."""
        for s in self._socks:
            try:
                while True:
                    s.recv(65536)
            except OSError:
                pass
        self._pending.clear()

    def _forward(self, conn: socket.socket) -> None:
        self._drain()
        conn.settimeout(3)              # a server that stops reading must not stall us for good
        channel = {s: 2 * i for i, s in enumerate(self._socks)}
        beat = time.monotonic()
        while not self._stop.is_set():
            ready, _, _ = select.select([conn, *self._socks], [], [], 0.5)
            if conn in ready and not conn.recv(65536):       # RTCP and replies are of no interest
                raise PublishError("server closed the connection")
            out = bytearray()
            for s in self._socks:
                if s not in ready:
                    continue
                try:
                    while len(out) < 262144:
                        packet = s.recv(65536)
                        if channel[s] == 0 and len(packet) > 1 and packet[1] & 0x80:
                            self._frame_out()                # the marker bit ends a frame
                        packet = self._splice[channel[s] // 2].rewrite(packet)
                        out += struct.pack(">BBH", 0x24, channel[s], len(packet)) + packet
                        self.packets += 1
                except BlockingIOError:
                    pass
            if out:
                conn.sendall(out)
                beat = time.monotonic()
            elif time.monotonic() - beat > 5:                # keep an idle session from timing out
                conn.sendall(f"OPTIONS {self.url} RTSP/1.0\r\nCSeq: 99\r\n\r\n".encode())
                beat = time.monotonic()
