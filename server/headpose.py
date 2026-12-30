"""Runs native/sfpose, the program that tells the encoder where the head is and what the lens does.

It is a client of SteamVR, and one of those must never be killed while it talks to the server: they share
locks. So this only ever asks it to stop, and if it does not, leaves it alone and says so.
"""
from __future__ import annotations

import json
import os
import struct
import subprocess
import threading
import time

CALIBRATION = "/persist/device_config.json"      # written at the factory, readable by everyone
AHEAD_MS = "25"                      # how far sfpose looks into the future: further than any frame is ahead
NO_USE = (3, 5)                      # exit codes: no OpenVR library, or one without the interface we know


ACTIVITY_AT = 266368                 # in the pose file: how the headset is used, padding, last sign of life


def worn(path: str) -> bool | None:
    """Whether somebody wears the headset, None when nobody can tell."""
    try:
        with open(path, "rb") as fh:
            fh.seek(ACTIVITY_AT)
            activity, _, beat = struct.unpack("<iIQ", fh.read(16))
    except (OSError, struct.error):
        return None
    if time.monotonic_ns() - beat > 5e9:
        return None
    return activity == 1             # EDeviceActivityLevel: 1 in use, 2 just taken off, 0, 3 and 4 idle or asleep


def optics(path: str = CALIBRATION) -> list[float] | None:
    """How each eye's panel is mounted, as sfpose wants it: four edges as tangents and a rotation.

    An application draws for a panel that is turned and tilted against the head, and `intrinsics` with
    `grow_for_undistort` say how much it draws. The file describes the panels as they are built in, upside
    down; captured frames are upright, hence the changed signs. Checked against SteamVR's own flat view:
    1 to 2 pixels of 960 apart, without any turn or tilt left over.
    """
    out: list[float] = []
    try:
        with open(path, encoding="utf-8") as fh:
            eyes = json.load(fh)["tracking_to_eye_transform"]
        for eye in eyes[:2]:
            (fx, _, cx), (_, fy, cy) = eye["intrinsics"][:2]
            half = 1 + eye["grow_for_undistort"]
            out += [(-half - cx) / fx, (half - cx) / fx, (-half + cy) / fy, (half + cy) / fy]
            for a, b, c in eye["eye_to_head"]:
                out += [-a, -b, c]
        numbers = [float(n) for n in out]
    except (OSError, ValueError, KeyError, TypeError, IndexError, ZeroDivisionError):
        return None
    return numbers if len(numbers) == 26 and all(abs(n) < 4 for n in numbers) else None


class HeadPose:
    def __init__(self, binary: str, path: str = "/dev/shm/streamframe_pose", log=print,
                 calibration: str = CALIBRATION):
        self.binary, self.path, self._log = binary, path, log
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._retry_at = 0.0
        self._optics = optics(calibration) if binary else None
        self.useless = self._optics is None

    def start(self) -> None:
        """Make sure it runs. Cheap to call often: after a failure it waits before trying again."""
        with self._lock:
            if self.useless or (self._proc is not None and self._proc.poll() is None):
                return
            if self._proc is not None:
                rc, self._proc = self._proc.returncode, None
                if rc in NO_USE:
                    self.useless = True
                    self._log("steady view: this SteamVR does not offer what it needs, staying with the plain view")
                    return
                self._retry_at = time.monotonic() + 5      # SteamVR is starting, stopping or not there
            if time.monotonic() < self._retry_at:
                return
            try:
                self._proc = subprocess.Popen([self.binary, self.path, AHEAD_MS, *map(repr, self._optics)],
                                              stdin=subprocess.DEVNULL)
            except OSError as exc:
                self.useless = True
                self._log(f"steady view: cannot run {self.binary}: {exc}")

    def ready(self, timeout: float = 2.0) -> bool:
        """True when the encoder can read the file."""
        end = time.monotonic() + timeout
        while True:
            with self._lock:
                running = self._proc is not None and self._proc.poll() is None
            if not running:
                return False
            if os.path.exists(self.path):
                return True
            if time.monotonic() > end:
                return False
            time.sleep(0.02)

    def stop(self) -> None:
        with self._lock:
            proc, self._proc = self._proc, None
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            # no kill() here, on purpose: see above
            self._log(f"steady view: process {proc.pid} does not end; left alone, SteamVR may still be talking to it")
