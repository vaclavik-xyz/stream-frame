"""The publisher against a server that speaks just enough RTSP to be believed."""
import socket
import struct
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

import rtsp_push  # noqa: E402


class Server:
    def __init__(self):
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.requests, self.packets, self.conns = [], [], []
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.conns.append(conn)
            threading.Thread(target=self.serve, args=(conn,), daemon=True).start()

    def serve(self, conn):
        buf = b""
        while True:
            try:
                data = conn.recv(65536)
            except OSError:
                return
            if not data:
                return
            buf += data
            while buf:
                if buf[:1] == b"$":
                    if len(buf) < 4 or len(buf) < 4 + struct.unpack(">H", buf[2:4])[0]:
                        break
                    size = struct.unpack(">H", buf[2:4])[0]
                    self.packets.append((buf[1], buf[4:4 + size]))
                    buf = buf[4 + size:]
                    continue
                head, sep, rest = buf.partition(b"\r\n\r\n")
                if not sep:
                    break
                text = head.decode()
                body = int(next((x.split(":")[1] for x in text.split("\r\n")
                                 if x.lower().startswith("content-length")), 0))
                if len(rest) < body:
                    break
                self.requests.append((text.split(" ")[0], rest[:body].decode()))
                buf = rest[body:]
                conn.sendall(b"RTSP/1.0 200 OK\r\nCSeq: 1\r\nSession: abc;timeout=60\r\n\r\n")

    def drop(self):
        for conn in self.conns:
            conn.shutdown(socket.SHUT_RDWR)
            conn.close()
        self.conns.clear()


def until(check, timeout=4):
    end = time.time() + timeout
    while time.time() < end:
        if check():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture()
def pair():
    server = Server()
    push = rtsp_push.Publisher(f"rtsp://127.0.0.1:{server.port}/vr", audio=True, log=lambda *_: None)
    push.start()
    assert until(lambda: push.connected)
    yield server, push
    push.close()
    server.sock.close()


def send(port, data):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.sendto(data, ("127.0.0.1", port))


def test_announces_both_tracks_and_records(pair):
    server, _ = pair
    assert [r[0] for r in server.requests] == ["ANNOUNCE", "SETUP", "SETUP", "RECORD"]
    sdp = server.requests[0][1]
    assert "H264/90000" in sdp and "opus/48000/2" in sdp


def test_packets_keep_their_track(pair):
    server, push = pair
    send(push.ports[0], b"\x80\x60picture")
    send(push.ports[1], b"\x80\x61sound")
    assert until(lambda: len(server.packets) == 2)
    assert sorted(server.packets) == [(0, b"\x80\x60picture"), (2, b"\x80\x61sound")]


def rtp(seq, ts, ssrc, body=b"x"):
    return struct.pack(">BBHII", 0x80, 0x60, seq, ts, ssrc) + body


def test_a_new_encoder_continues_the_same_stream():
    splice = rtsp_push.Splice(90000)
    fields = lambda p: struct.unpack_from(">HII", p, 2)  # noqa: E731
    a = fields(splice.rewrite(rtp(65535, 1000, 7)))
    b = fields(splice.rewrite(rtp(0, 2500, 7)))
    assert b[0] == (a[0] + 1) & 0xFFFF and b[1] - a[1] == 1500       # untouched within one process
    time.sleep(0.05)
    c = fields(splice.rewrite(rtp(31000, 4000000000, 99)))
    assert c[0] == (b[0] + 1) & 0xFFFF and c[2] == a[2]
    assert 0.04 * 90000 < c[1] - b[1] < 0.5 * 90000                  # the pause is as long as it was


def test_a_picture_does_not_wait_for_sound(pair):
    server, push = pair
    began = time.time()
    send(push.ports[0], b"\x80\xe0only picture")
    assert until(lambda: server.packets) and time.time() - began < 0.2


def test_reconnects_when_the_server_restarts(pair):
    server, push = pair
    server.drop()
    assert until(lambda: [r[0] for r in server.requests].count("RECORD") == 2 and push.connected)
    send(push.ports[0], b"\x80\x60again")
    assert until(lambda: (0, b"\x80\x60again") in server.packets)


def test_reports_how_long_a_frame_took(pair):
    _, push = pair
    push.frame_sent(time.monotonic() - 0.020)
    send(push.ports[0], b"\x80\x60first half")           # no marker: the frame is not complete yet
    send(push.ports[0], b"\x80\xe0second half")
    assert until(lambda: push.delay_ms() is not None)
    assert 19 < push.delay_ms() < 80


def test_no_server_is_quiet_and_close_is_quick():
    lines = []
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead = s.getsockname()[1]
    push = rtsp_push.Publisher(f"rtsp://127.0.0.1:{dead}/vr", audio=False, log=lines.append)
    push.start()
    time.sleep(1.2)
    began = time.time()
    push.close()
    assert time.time() - began < 2 and len(lines) == 1 and not push.connected
