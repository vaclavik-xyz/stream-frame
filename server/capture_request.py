"""Tell the Vulkan layer what to capture, or to rest.

The layer runs inside the compositor, where every copied pixel is time taken from the game. So it gets
told which part of the picture is needed, how large and how often, and it stops within a frame when the
last viewer leaves. The file is 64 bytes, written here and only read there; the layer stops by itself when
the signs of life stop.
"""
from __future__ import annotations

import os
import struct
import threading
import time

MAGIC = 0x31574653
FORMAT = "<IIQIIII4fI"               # keep in step with `Want` in layer/vrcap.c
SIZE = 64
BEAT = 0.5                           # seconds between signs of life; the layer gives up after 3


class CaptureRequest:
    def __init__(self, path: str = "/dev/shm/streamframe_want"):
        self.path = path
        self.generation = int(time.time()) & 0x7FFFFFFF      # a restarted daemon must not repeat a number
        self._seq = 0
        self._what: tuple = (0, 60, 1440, 0.0, 0.0, 1.0, 1.0)
        self._lock = threading.Lock()
        self.held = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def ask(self, fps: int, width: int, region: tuple[float, float, float, float]) -> int:
        """Start capturing `region` (u0, v0, u1, v1 of the upright picture); returns the request's number."""
        with self._lock:
            what = (1, int(fps), int(width), *map(float, region))
            if what != self._what:
                self._what = what
                self.generation += 1
            generation = self.generation
            self._write()
            if self._thread is None:
                self._thread = threading.Thread(target=self._beat, name="capture-beat", daemon=True)
                self._thread.start()
        return generation

    def rest(self) -> None:
        with self._lock:
            self._what = (0, *self._what[1:])
            self._write()

    def hold(self) -> None:
        """Capture nothing, whatever else is asked for, until `release`: something is on show in the headset
        that must not be in the stream."""
        with self._lock:
            self.held = True
            self._write()

    def release(self) -> None:
        with self._lock:
            self.held = False
            self._write()

    def close(self) -> None:
        self._stop.set()
        self.rest()

    def _beat(self) -> None:
        while not self._stop.wait(BEAT):
            with self._lock:
                if self._what[0]:
                    self._write()

    def _write(self) -> None:
        self._seq = (self._seq + 1) & 0xFFFFFFFF
        active, fps, width, *region = self._what
        if self.held:
            active = 0
        data = struct.pack(FORMAT, MAGIC, self._seq, time.monotonic_ns() // 1_000_000, active, fps, width,
                           self.generation, *region, self._seq)
        try:
            # no O_TRUNC and never a new file: the layer keeps this one open
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                os.pwrite(fd, data.ljust(SIZE, b"\0"), 0)
            finally:
                os.close(fd)
        except OSError:
            pass                     # no /dev/shm: no layer either
