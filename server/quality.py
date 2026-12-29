"""How much the encoder may send, given what the viewers' connections can take.

There is one encode for everybody, so the weakest live viewer decides. Players report every second
how the last one went. A bad report cuts at once, to a little under what really arrived when that is
known; good ones give it back slowly. The level that failed is remembered, so the picture does not swing
up into the same wall every few seconds.
"""
from __future__ import annotations

import threading
import time

FLOOR = 1_000_000                  # below this 720p stops being a picture
FORGET_VIEWER = 25.0               # seconds without a report: the viewer left (reconnecting takes a while)
HOLD = 4.0                         # after a cut, wait for its effect before judging again
ONE_TROUBLE = 12.0                 # cuts closer together than this belong to one event
STEP_UP = 5.0                      # seconds of good reports before each raise
RETRY_WALL = 45.0                  # seconds before going past a level that failed


class Quality:
    def __init__(self, clock=time.monotonic):
        self._clock, self._lock = clock, threading.Lock()
        self._seen: dict[str, tuple[float, bool]] = {}
        self._factor = 1.0          # share of the wanted bitrate the connections take
        self._cpu = 1.0             # share the encoder manages; good connections cannot raise it
        self._low = 0.02            # share that corresponds to FLOOR
        self._wall: tuple[float, float] | None = None      # (factor that failed, when)
        self._cut_at = self._raised_at = float("-inf")
        self.reason = ""

    def reset(self) -> None:
        with self._lock:
            self._seen.clear()
            self._factor, self._cpu, self._wall, self.reason = 1.0, 1.0, None, ""
            self._cut_at = self._raised_at = float("-inf")

    @staticmethod
    def _number(report: dict, key: str) -> float:
        value = report.get(key)
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0

    @classmethod
    def is_bad(cls, report: dict) -> bool:
        """Lost packets, a visible freeze, or packets queueing somewhere on the way."""
        return (cls._number(report, "loss") > 0.03 or cls._number(report, "freezes") > 0
                or cls._number(report, "queue_ms") > 150)

    def report(self, viewer: str, report: dict, sending: int = 0) -> None:
        """`sending` is what the encoder produces at the moment, in bits per second."""
        now, bad = self._clock(), self.is_bad(report)
        share = 0.67
        arrived = self._number(report, "kbps") * 1000
        if self._number(report, "loss") > 0.1 and arrived > 0 and sending > 0:
            # that much went through, resent packets and all; aim well below, the queue has to empty too
            share = min(share, max(0.1, 0.6 * arrived / sending))
        with self._lock:
            if viewer not in self._seen and len(self._seen) >= 32:
                return                               # nobody has that many screens
            self._seen[viewer] = (now, bad)
            self._seen = {k: v for k, v in self._seen.items() if now - v[0] < FORGET_VIEWER}
            if bad:
                self._cut(now, "weak connection", share)
            elif self._factor < 1.0 and not any(b for _, b in self._seen.values()):
                self._raise(now)

    def too_slow(self) -> None:
        """The encoder itself cannot keep up. Stays until the stream stops: nothing says it got better."""
        with self._lock:
            self._cpu = max(0.45, self._cpu * 0.67)

    def _cut(self, now: float, reason: str, share: float = 0.67) -> None:
        if now - self._cut_at < HOLD:
            return
        # the level that failed is where the trouble began, not where the last of several cuts found us
        if self._wall is None or now - self._cut_at > ONE_TROUBLE:
            self._wall = (self._factor, now)
        self._factor, self._cut_at, self._raised_at, self.reason = max(self._low, self._factor * share), now, now, reason

    def _raise(self, now: float) -> None:
        if now - self._raised_at < STEP_UP:
            return
        far_below = self._wall is not None and self._factor < 0.4 * self._wall[0]
        target = min(1.0, self._factor * (1.35 if far_below else 1.15))
        if self._wall and target >= self._wall[0] * 0.95 and now - self._wall[1] < RETRY_WALL:
            return
        self._factor, self._raised_at = target, now
        if target >= 1.0:
            self.reason, self._wall = "", None

    def bitrate(self, wanted: int) -> int:
        """Bits per second to use when the viewer asked for `wanted`."""
        with self._lock:
            now, self._low = self._clock(), min(1.0, FLOOR / wanted)
            if self._factor < 1.0 and self._seen and all(now - t > FORGET_VIEWER for t, _ in self._seen.values()):
                # the viewer who needed this is gone; the next one starts fresh
                self._seen.clear()
                self._factor, self._wall, self.reason = 1.0, None, ""
            share = min(self._factor, self._cpu)
            return wanted if share >= 1.0 else max(min(FLOOR, wanted), int(wanted * share))

    def ceiling(self, wanted: int) -> int:
        """The most that good connections can bring back."""
        with self._lock:
            return wanted if self._cpu >= 1.0 else max(min(FLOOR, wanted), int(wanted * self._cpu))

    def note(self) -> str:
        """Why the quality is lowered, "" when it is not."""
        with self._lock:
            return self.reason or ("busy processor" if self._cpu < 1.0 else "")
