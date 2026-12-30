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

FLOOR = 1_000_000                  # below this 720p stops being a picture
FORGET_VIEWER = 25.0               # seconds without a report: the viewer left (reconnecting takes a while)
HOLD = 4.0                         # after a cut, wait for its effect before judging again
STEP_UP = 5.0                      # seconds of good reports before each raise
# Seconds before going past a level that failed. The first time it may have been a dropout; a link that fails
# there again and again is that wide, and every try costs the viewer a freeze.
RETRY_WALL = (15.0, 45.0, 90.0, 180.0)
AFTERMATH = 15.0                   # seconds after a cut in which resent packets may still fill the link
SETTLED = 30.0                     # seconds everything has to go well before old trouble is forgotten
AGAIN = 120.0                      # trouble this long after such a try still belongs to the same weak link
PROVEN = 5.0                       # seconds without trouble that prove a bitrate. Too much for a link shows within
                                   # three; trouble at a proven one is a hiccup until it lasts
# Wi-Fi stands still for a moment now and then, at any bitrate: half a second on a busy 2.4 GHz channel is
# nothing special. Such a hiccup looks like a full queue, and answering each one with a cut kept a link that
# carried 3.3 Mbit/s at the floor. Only trouble that lasts, or packets really lost, goes below this.
CALM = 2_500_000
LASTING = 5                        # bad reports in a row from one viewer, lost packets count twice. The page's
                                   # round trip time is measured every 2.5 s only, so one hiccup fills three
JERKS, JERKS_IN = 4, 15.0          # so many freezes in so many seconds are trouble even when everything arrives
RELAPSE = 6.0                      # trouble this soon after the bitrate went up: perhaps that was the reason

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
    def __init__(self, clock=time.monotonic, say=None):
        self._say = say or (lambda text: None)     # why the picture got worse has to be in the log
        self._clock, self._lock = clock, threading.Lock()
        self._seen: dict[str, tuple[float, bool]] = {}
        self._factor = 1.0          # share of the wanted bitrate the connections take
        self._cpu = 1.0             # share the encoder manages; good connections cannot raise it
        self._overloads = 0         # how often it could not; each one takes a step off the size as well
        self._low = 0.02            # share that corresponds to FLOOR
        self._wall: tuple[float, float] | None = None      # (factor that failed, when)
        self._peak = 1.0            # where the first trouble began; far below it the way back is faster
        self._failures = 0          # times in a row that going past the wall failed
        self._cut_at = self._raised_at = float("-inf")
        self.reason = ""
        self._wanted = 0            # what the shares above are shares of
        self._in_a_row: dict[str, int] = {}        # viewer -> bad reports since the last good one
        self._regular: dict[str, tuple[float, bool]] = {}      # viewer -> (last regular report, nothing arrived)
        self._froze: dict[str, float] = {}         # viewer -> when a bare "it froze" came, for the next regular report
        self._jerks: dict[str, list[float]] = {}   # viewer -> when the picture froze though everything arrived
        self._forget_hiccups()
        self._steps: list[tuple[int, int]] = []
        self._start_steps()

    def _forget_hiccups(self) -> None:
        self._before: float | None = None          # the share before a hiccup, to go back to
        self._climbed_at = self._forgiven_at = float("-inf")      # when it last went up; up again after a hiccup
        self._relapses = 0
        self._proven = 0.0                         # the highest share that went well for a while
        self._well_since: float | None = None

    def _start_steps(self) -> None:
        self._step, self._patience = 0, PATIENCE
        self._stepped_at = self._up_at = float("-inf")
        self._affordable: float | None = None      # since when the next step up would fit

    def reset(self) -> None:
        with self._lock:
            self._seen.clear()
            self._factor, self._cpu, self._wall, self.reason = 1.0, 1.0, None, ""
            self._overloads = 0
            self._cut_at = self._raised_at = float("-inf")
            self._in_a_row.clear()
            self._jerks.clear()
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
        now = self._clock()
        with self._lock:                             # every viewer's reports come in a thread of their own
            froze = self._froze.pop(viewer, float("-inf")) if "kbps" in report else float("-inf")
        if now - froze <= 2.5:
            report = {**report, "freezes": max(1.0, self._number(report, "freezes"))}
        bad = self.is_bad(report)
        share = 0.67
        arrived = self._number(report, "kbps") * 1000
        if self._number(report, "loss") > 0.1 and arrived > 0 and sending > 0:
            # that much went through, resent packets and all; aim well below, the queue has to empty too
            share = min(share, max(0.1, 0.6 * arrived / sending))
        # After too much was sent, lost packets are sent again, and lost again, for some ten seconds. More arrives then
        # than the encoder makes, or for a second nothing at all: neither good nor a new limit. Wait for the end of it.
        silent = "kbps" in report and arrived < 20_000 and self._number(report, "freezes") <= 0
        with self._lock:
            aftermath = sending > 0 and (silent or (bad and arrived > 1.15 * sending and now - self._cut_at < AFTERMATH))
            if viewer not in self._seen and len(self._seen) >= 32:
                return                               # nobody has that many screens
            self._seen[viewer] = (now, bad or aftermath)
            self._seen = {k: v for k, v in self._seen.items() if now - v[0] < FORGET_VIEWER}
            for kept in (self._in_a_row, self._regular, self._froze, self._jerks):
                for gone in kept.keys() - self._seen.keys():
                    del kept[gone]
            # The page also sends a bare "it froze" beside its regular report of the same second. The regular one knows
            # more and decides, with the freeze counted in; when that one says nothing arrives, the picture died of an outage.
            last, outage = self._regular.get(viewer, (float("-inf"), False))
            if "kbps" in report:
                self._regular[viewer] = (now, silent)
            elif now - last > 2.5:
                outage = False
            elif not outage:
                if bad:                              # not when it is our own restart, forgiven by the server
                    self._froze[viewer], self._well_since = now, None
                return
            if aftermath:
                self._well_since = None
                return
            lossy = self._number(report, "loss") > 0.1
            row = self._in_a_row[viewer] = self._in_a_row.get(viewer, 0) + (2 if lossy else 1) if bad else 0
            if bad:
                self._well_since = None
                # too much for the connection, or did the connection only stumble?
                known = self._wall is not None and self._failures > 0      # where the limit is
                beyond = self._factor >= 0.95 * self._wall[0] if known else self._factor > self._proven * 1.02
                for_long = row >= LASTING
                clean = "kbps" in report and sending > 0 and self._number(report, "loss") <= 0.03
                if clean and arrived >= 0.9 * sending:
                    jerks = self._jerks[viewer] = [t for t in self._jerks.get(viewer, []) if now - t < JERKS_IN] \
                        + ([now] if self._number(report, "freezes") > 0 else [])
                    if not for_long and len(jerks) < JERKS:
                        return                       # all of it arrived, only not evenly: less would not help
                # next to nothing arrived: the Wi-Fi stood still, which says nothing about what it carries otherwise
                stall = clean and arrived < 0.35 * sending or (outage and "kbps" not in report)
                if not beyond and row < 4:
                    share = 0.67                     # one bad second says little about the width of a link
                risen = now - self._climbed_at < RELAPSE
                relapse = now - self._forgiven_at < RELAPSE or (risen and not known)
                # a proven bitrate gets the benefit of the doubt twice: links do get weaker
                lasting = for_long or (beyond and not stall and (known or lossy or risen)) or (relapse and self._relapses > 0)
                # In a choked second a browser counts less than the link carries, so what went well before weighs
                # more. When the link did get weaker, the cut takes that proof away and the next time shows it.
                carried = max(arrived / sending * self._factor, 1.1 * self._proven) if share < 0.67 else None
                before = self._factor
                if stall and lasting and self._wanted:
                    share = min(1.0, max(CALM / self._wanted, 0.6 * arrived / max(1, sending) * self._factor) / self._factor)
                self._cut(now, "weak connection", share if lasting else 0.67, lasting, relapse, carried, stall)
                if self._factor < before:
                    self._explain(report, sending, before, lasting, stall)
            elif not any(b for _, b in self._seen.values()):
                if self._well_since is None:
                    self._well_since = now
                held = now - max(self._well_since, self._raised_at)
                if held >= PROVEN:
                    self._proven = max(self._proven, self._factor)
                    if self._wall and self._proven > 1.1 * self._wall[0]:
                        self._failures = 0           # it does carry more; the wall was a bad moment
                if self._factor < 1.0:
                    self._raise(now)
                elif held >= SETTLED:
                    self._wall, self._failures = None, 0

    def _explain(self, report: dict, sending: int, before: float, lasting: bool, stall: bool) -> None:
        def mbit(share: float) -> str:
            return f"{share * self._wanted / 1e6:.1f}"
        why = [f"{self._number(report, 'loss') * 100:.0f} % lost"] if self._number(report, "loss") > 0.03 else []
        why += [f"{self._number(report, 'queue_ms'):.0f} ms late"] if self._number(report, "queue_ms") > 150 else []
        why += ["the picture froze"] if self._number(report, "freezes") > 0 else []
        limit = f", limit near {mbit(self._wall[0])}, next try in {RETRY_WALL[self._failures]:.0f} s" if lasting and not stall and self._wall else ""
        self._say(f"connection: {', '.join(why)}, {self._number(report, 'kbps') / 1000:.1f} of {sending / 1e6:.1f} Mbit/s arrived; "
                  f"{mbit(before)} -> {mbit(self._factor)} Mbit/s, {'a hiccup so far' if not lasting else 'a standstill' if stall else 'too much'}{limit}")

    def too_slow(self) -> None:
        """The encoder itself cannot keep up. Stays until the stream stops: nothing says it got better."""
        with self._lock:
            self._cpu = max(0.45, self._cpu * 0.67)
            self._overloads += 1

    def _cut(self, now: float, reason: str, share: float, lasting: bool, relapse: bool,
             carried: float | None, stall: bool = False) -> None:
        if now - self._cut_at < HOLD and not (lasting and self._before is not None):
            return                                   # unless it was taken for a hiccup and is none
        lowest = self._low if lasting or not self._wanted else max(self._low, min(1.0, CALM / self._wanted))
        factor = max(lowest, self._factor * share)
        if factor >= self._factor:
            return                                   # as low as this kind of trouble goes
        if lasting and stall:
            self._peak, self._before, self._relapses = self._before or self._factor, None, 0
        elif lasting:
            # The level that failed is where the trouble began, not where the last of several cuts found us: until
            # the bitrate went up again it is one and the same trouble.
            if self._wall is None or self._before is not None or self._raised_at > self._cut_at:
                level, again = self._before or self._factor, False
                if self._wall is not None:
                    again = now - self._wall[1] < RETRY_WALL[self._failures] + AGAIN
                self._failures = min(self._failures + 1, len(RETRY_WALL) - 1) if again else 0
                if not again:
                    self._peak = level
                if carried is not None:              # what came through says how wide the link is
                    level = max(factor * 1.2, min(level, carried))
                if again:
                    self._peak = level
                self._wall = (level, now)
            self._before, self._proven, self._relapses = None, min(self._proven, factor), 0
        else:
            self._relapses = self._relapses + 1 if relapse else 0
            if self._before is None:
                self._before = self._factor
        self._factor, self._cut_at, self._raised_at, self.reason = factor, now, now, reason

    def _raise(self, now: float) -> None:
        if now - self._raised_at < STEP_UP:
            return
        if self._before is not None:                 # it passed by itself, so the bitrate was not the reason
            target, self._before = max(self._factor, 0.95 * self._before), None
            self._factor, self._raised_at, self._climbed_at, self._forgiven_at = target, now, now, now
            return
        far_below = self._factor < 0.4 * self._peak \
            and not (self._wall and 0.7 < self._factor / self._wall[0] < 1.2)      # gently where it failed
        target = min(1.0, self._factor * (1.35 if far_below else 1.15))
        if self._wall and target >= self._wall[0] * 0.95 and now - self._wall[1] < RETRY_WALL[self._failures]:
            return
        self._factor, self._raised_at, self._climbed_at = target, now, now
        if target >= 1.0:
            self.reason = ""

    def bitrate(self, wanted: int) -> int:
        """Bits per second to use when the viewer asked for `wanted`."""
        with self._lock:
            now, self._low = self._clock(), min(1.0, FLOOR / wanted)
            if self._wanted and wanted != self._wanted:
                # the connection has not changed because somebody asked for something else
                rescale = self._wanted / wanted
                if self._factor < 1.0:
                    self._factor = max(self._low, min(1.0, self._factor * rescale))
                self._wall = self._wall and (self._wall[0] * rescale, self._wall[1])
                self._before = self._before and min(1.0, self._before * rescale)
                self._peak *= rescale
                self._proven = min(1.0, self._proven * rescale)
            self._wanted = wanted
            if self._factor < 1.0 and self._seen and all(now - t > FORGET_VIEWER for t, _ in self._seen.values()):
                # the viewer who needed this is gone; the next one starts fresh
                self._seen.clear()
                self._in_a_row.clear()
                self._jerks.clear()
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
            leave = [min(LEAVE * pixel_rate(s), 0.5 * wanted) for s in steps]
            enter = [min(ENTER * pixel_rate(s), wanted) for s in steps]
            fits = next((i for i, least in enumerate(leave) if rate >= least), len(steps) - 1)
            best = min(self._overloads, len(steps) - 1)
            fits = max(fits, best)
            if steps != self._steps:
                self._steps = list(steps)
                self._start_steps()
                self._step = fits
            elif fits > self._step >= best and self._before is not None:
                pass                                 # perhaps only a hiccup: the bitrate is back in a moment
            elif fits > self._step:
                if now - self._up_at < FAILED_WITHIN:
                    self._patience = min(PATIENCE_MAX, self._patience * 2)
                self._step, self._stepped_at, self._affordable = fits, now, None
            elif self._step == best or rate < enter[self._step - 1]:
                self._affordable = None
                if self._step == best and now - self._up_at > PATIENCE_MAX:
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
