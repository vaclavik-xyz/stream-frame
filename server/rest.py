"""Lets the headset rest when nobody wears it, however many screens are still showing the stream.

A television that was left on keeps the encoder, the capture and the lens running all night. sfpose tells
whether the headset is on a head (SteamVR's own proximity sensor). When it has not been for a while, the stream
stops; sfpose stays, costs next to nothing, and the stream is back within a second or two of somebody putting
the headset on. Whoever wants the picture anyway opens the page, or presses the button there.
"""
from __future__ import annotations

import threading
import time

import headpose

NOBODY_WAITS = 60.0                  # seconds without anybody asking, then sfpose goes too, until somebody does


class Rest:
    def __init__(self, enc, after: float, last_request, sleep=lambda: None, worn=None, log=print, clock=time.monotonic):
        """`last_request`: when a viewer was last heard of; `sleep`: what else to do when the stream stops."""
        self.enc, self.after, self._last_request, self._sleep = enc, after, last_request, sleep
        self._worn = worn or (lambda: headpose.worn(enc.pose.path))
        self._log, self._clock = log, clock
        self._lock = threading.RLock()
        self._off_since: float | None = None
        self.asleep = False

    def start(self) -> None:
        if self.after > 0:
            threading.Thread(target=self._run, name="rest", daemon=True).start()

    def _run(self) -> None:
        while True:
            time.sleep(1)
            try:
                self.tick()
            except Exception as exc:                      # a stream that never rests beats a dead thread
                self._log(f"rest: {type(exc).__name__}: {exc}")

    def tick(self) -> None:
        with self._lock:
            now, worn = self._clock(), self._worn()
            if self.asleep:
                if worn:
                    self._wake("somebody put the headset on")
                elif self.enc.alive():                    # started some other way, by a change of the settings
                    self.asleep = self.enc.keep_pose = False
                elif now - self._last_request() > NOBODY_WAITS:
                    # still asleep: an RTSP player says nothing for hours and then reconnects by itself
                    if self.enc.keep_pose:
                        self.enc.keep_pose = False
                        self.enc.pose.stop()
                else:
                    self.enc.keep_pose = True
                    self.enc.pose.start()                 # SteamVR may have restarted and taken it along
                return
            # None: not known, because the view does not need sfpose or there is none. Then nothing rests
            if worn is not False or not self.enc.alive():
                self._off_since = None
                return
            if self._off_since is None:
                self._off_since = now
            elif now - self._off_since >= self.after:
                self._log(f"nobody has worn the headset for {self.after / 60:.0f} min, the stream rests")
                self.asleep = self.enc.keep_pose = True
                self._off_since = None
                self.enc.stop(wait=4.0)
                self._sleep()

    def _wake(self, why: str) -> None:
        self.asleep = self.enc.keep_pose = False
        self._log(f"the stream goes on: {why}")
        self.enc.ensure()

    def person(self) -> None:
        """Somebody asks for the picture, not a player that reconnects by itself."""
        with self._lock:
            self._off_since = None
            if self.asleep:
                self._wake("somebody wants to see it")
