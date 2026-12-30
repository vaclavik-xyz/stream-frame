"""How much the encoder may send, and how large a picture that is enough for, given what the viewers'
connections can take.

There is one encode for everybody, so the weakest live viewer decides. Players report every second
how the last one went. A bad report cuts at once, to a little under what really arrived when that is
known; good ones give it back slowly. The level that failed is remembered, so the picture does not swing
up into the same wall every few seconds.

A bitrate cut alone is no answer to a really weak link: 1080p60 at 1.5 Mbit/s is a mosaic, 720p30 at the same
rate is a picture. So the size and the frame rate follow the bitrate down a short ladder. Every step costs a
restart of the encoder, a blink, so it goes down when it has to and comes up only when it has held for a while.
"""
from __future__ import annotations

import threading
import time
from collections import deque

FLOOR = 1_000_000                  # below this 720p stops being a picture
FORGET_VIEWER = 25.0               # seconds without a report: the viewer left (reconnecting takes a while)
HOLD = 4.0                         # after a cut, wait for its effect before judging again
ONE_TROUBLE = 12.0                 # cuts closer together than this belong to one event
STEP_UP = 5.0                      # seconds of good reports before each raise
RETRY_WALL = 45.0                  # seconds before going past a level that failed
# Wi-Fi stands still for a moment now and then, at any bitrate: half a second on a busy 2.4 GHz channel is
# nothing special. Such a hiccup looks like a full queue, and answering each one with a cut kept a link that
# carried 3.3 Mbit/s at the floor. Only trouble that lasts, or packets really lost, goes below this.
CALM = 2_500_000
LASTING = 5                        # bad reports among a viewer's last eight. The page's round trip time is
                                   # measured every 2.5 s only, so one hiccup fills three reports
RELAPSE = 15.0                     # trouble this soon after a hiccup was forgiven: it was no hiccup

LEAVE, ENTER = 0.05, 0.075         # bits per pixel: below the first a size falls apart, the second is plenty
HELD = 10.0                        # seconds a higher step has to be affordable before it is taken
PATIENCE, PATIENCE_MAX = 20.0, 600.0       # seconds between a step and the next one up; doubles when one failed
FAILED_WITHIN = 90.0               # a step up that is taken back this soon was one too many


def ladder(height: int, fps: int, resizes: bool = True) -> list[tuple[int, int]]:
    """(lines, frames a second), best first. The first one is what the user asked for."""
    steps = [(height, fps)]
    if resizes and height > 720:
        steps.append((720, fps))
    if fps > 30:
        steps.append((steps[-1][0], 30))
    return steps


def pixel_rate(step: tuple[int, int]) -> int:
    lines, fps = step
    return lines * lines * 16 // 9 * fps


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
        self._wanted = 0            # what the shares above are shares of
        self._recent: dict[str, deque] = {}        # viewer -> how the last reports went, True = bad
        self._forget_hiccups()
        self._steps: list[tuple[int, int]] = []
        self._start_steps()

    def _forget_hiccups(self) -> None:
        self._before: float | None = None          # the share before a hiccup, to go back to
        self._forgiven_at = float("-inf")

    def _start_steps(self) -> None:
        self._step, self._patience = 0, PATIENCE
        self._stepped_at = self._up_at = float("-inf")
        self._affordable: float | None = None      # since when the next step up would fit

    def reset(self) -> None:
        with self._lock:
            self._seen.clear()
            self._factor, self._cpu, self._wall, self.reason = 1.0, 1.0, None, ""
            self._cut_at = self._raised_at = float("-inf")
            self._recent.clear()
            self._forget_hiccups()
            self._start_steps()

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
            self._recent = {k: v for k, v in self._recent.items() if k in self._seen}
            recent = self._recent.setdefault(viewer, deque(maxlen=8))
            recent.append(bad)
            if bad:
                lasting = self._number(report, "loss") > 0.1 or sum(recent) >= LASTING \
                    or now - self._forgiven_at < RELAPSE
                self._cut(now, "weak connection", share, lasting)
            elif self._factor < 1.0 and not any(b for _, b in self._seen.values()):
                self._raise(now)

    def too_slow(self) -> None:
        """The encoder itself cannot keep up. Stays until the stream stops: nothing says it got better."""
        with self._lock:
            self._cpu = max(0.45, self._cpu * 0.67)

    def _cut(self, now: float, reason: str, share: float, lasting: bool) -> None:
        if now - self._cut_at < HOLD:
            return
        lowest = self._low if lasting or not self._wanted else max(self._low, min(1.0, CALM / self._wanted))
        factor = max(lowest, self._factor * share)
        if factor >= self._factor:
            return                                   # as low as this kind of trouble goes
        if lasting:
            # the level that failed is where the trouble began, not where the last of several cuts found us
            if self._wall is None or now - self._cut_at > ONE_TROUBLE:
                self._wall = (self._before or self._factor, now)
            self._before = None
        elif self._before is None:
            self._before = self._factor
        self._factor, self._cut_at, self._raised_at, self.reason = factor, now, now, reason

    def _raise(self, now: float) -> None:
        if now - self._raised_at < STEP_UP:
            return
        if self._before is not None:                 # it passed by itself, so the bitrate was not the reason
            target, self._before, self._forgiven_at = max(self._factor, 0.95 * self._before), None, now
            self._factor, self._raised_at = target, now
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
            if self._wanted and wanted != self._wanted and self._factor < 1.0:
                # the connection has not changed because somebody asked for something else
                rescale = self._wanted / wanted
                self._factor = max(self._low, min(1.0, self._factor * rescale))
                self._wall = self._wall and (self._wall[0] * rescale, self._wall[1])
                self._before = self._before and min(1.0, self._before * rescale)
            self._wanted = wanted
            if self._factor < 1.0 and self._seen and all(now - t > FORGET_VIEWER for t, _ in self._seen.values()):
                # the viewer who needed this is gone; the next one starts fresh
                self._seen.clear()
                self._recent.clear()
                self._forget_hiccups()
                self._factor, self._wall, self.reason = 1.0, None, ""
            share = min(self._factor, self._cpu)
            return wanted if share >= 1.0 else max(min(FLOOR, wanted), int(wanted * share))

    def step(self, wanted: int, steps: list[tuple[int, int]]) -> tuple[int, int]:
        """The best of `steps` that the bitrate is enough for. Ask often: time is part of the answer."""
        rate = self.bitrate(wanted)
        with self._lock:
            now = self._clock()
            # somebody who wants 1080 lines from 4 Mbit/s gets them, as long as the connection takes the 4
            leave = [min(LEAVE * pixel_rate(s), 0.7 * wanted) for s in steps]
            enter = [min(ENTER * pixel_rate(s), wanted) for s in steps]
            fits = next((i for i, least in enumerate(leave) if rate >= least), len(steps) - 1)
            if steps != self._steps:
                self._steps = list(steps)
                self._start_steps()
                self._step = fits
            elif fits > self._step:
                if now - self._up_at < FAILED_WITHIN:
                    self._patience = min(PATIENCE_MAX, self._patience * 2)
                self._step, self._stepped_at, self._affordable = fits, now, None
            elif self._step == 0 or rate < enter[self._step - 1]:
                self._affordable = None
                if self._step == 0 and now - self._up_at > PATIENCE_MAX:
                    self._patience = PATIENCE
            else:
                if self._affordable is None:
                    self._affordable = now
                if now - self._affordable >= HELD and now - self._stepped_at >= self._patience:
                    self._step -= 1
                    self._stepped_at = self._up_at = now
                    self._affordable = None
            return self._steps[self._step]

    def ceiling(self, wanted: int) -> int:
        """The most that good connections can bring back."""
        with self._lock:
            return wanted if self._cpu >= 1.0 else max(min(FLOOR, wanted), int(wanted * self._cpu))

    def note(self) -> str:
        """Why the quality is lowered, "" when it is not."""
        with self._lock:
            return self.reason or ("busy processor" if self._cpu < 1.0 else "")
