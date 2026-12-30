"""Who may change the stream: devices that have shown they are in touch with whoever wears the headset.

Everybody who reaches the page may watch. Changing settings, the microphone and the recordings need a device
that was paired once. A device asks, a six-digit code appears in the headset, somebody types it into the
device, and from then on a cookie speaks for it.

What is visible in the headset is visible in the stream, and the one who asks could simply read the code
there. So the capture stops before the code appears and goes on after it is gone (`Screen`).

    python3 pairing.py        on the headset itself: prints the code that is being asked for right now,
                              for the case that it cannot be shown inside the headset
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import select
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

COOKIE = "streamframe_pair"
SHOW_FOR = 60                        # seconds a code is shown; the stream stands still that long at most
VALID_FOR = 90                       # it takes a moment to type
GUESSES = 5
ANSWERS_IN = 8                       # seconds SteamVR gets to put the picture up
FREE_TRIES = 3                       # requests that came to nothing, before the next one has to wait
MAX_DEVICES = 32


class Refused(Exception):
    """Not now, or not like this. The text is for the person at the device."""

    def __init__(self, text: str, wait: float = 0.0):
        super().__init__(text)
        self.wait = wait


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def device_name(agent: str) -> str:
    """"Safari on Mac" out of what a browser says about itself."""
    system = next((name for key, name in (
        ("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Tizen", "TV"), ("Web0S", "TV"),
        ("SMART-TV", "TV"), ("Windows", "Windows"), ("Macintosh", "Mac"), ("Linux", "Linux")) if key in agent), "")
    browser = next((name for key, name in (
        ("Edg/", "Edge"), ("Firefox/", "Firefox"), ("Valve", "Steam"), ("Chrome/", "Chrome"), ("CriOS/", "Chrome"),
        ("Safari/", "Safari")) if key in agent), "")
    return " on ".join(part for part in (browser, system) if part) or "a device"


class Pairing:
    def __init__(self, path: str | None, screen=None, clock=time.monotonic, log=print):
        """`path`: where paired devices are remembered, None = until the daemon ends."""
        self.path, self.screen, self._clock, self._log = path, screen, clock, log
        self._lock = threading.RLock()
        self._pending: dict | None = None
        self._failed = 0                      # requests in a row that came to nothing
        self._wait_until = 0.0
        self._devices: list[dict] = self._load()

    # -- paired devices -------------------------------------------------------
    def _load(self) -> list[dict]:
        try:
            with open(self.path or "", encoding="utf-8") as fh:
                devices = json.load(fh)["devices"]
            return [d for d in devices if re.fullmatch(r"[0-9a-f]{64}", d["hash"]) and d["id"] and isinstance(d["name"], str)]
        except (OSError, ValueError, KeyError, TypeError):
            return []

    def _save(self) -> None:
        if not self.path:
            return
        folder = os.path.dirname(self.path) or "."
        try:
            os.makedirs(folder, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=folder, prefix=".paired-")         # 0600 from the start
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"devices": self._devices}, fh, indent=2)
            os.replace(tmp, self.path)
        except OSError as exc:
            self._log(f"pairing: cannot remember it ({exc}), it holds until the daemon ends")

    def known(self, secret: str) -> str:
        """The id of the device this cookie belongs to, "" for a stranger."""
        if not secret:
            return ""
        given, found = _hash(secret), ""
        with self._lock:
            for device in self._devices:
                if hmac.compare_digest(device["hash"], given):
                    found = device["id"]
        return found

    def devices(self) -> list[dict]:
        with self._lock:
            return [{k: d.get(k) for k in ("id", "name", "since")} for d in self._devices]

    def forget(self, device: str) -> bool:
        with self._lock:
            left = [d for d in self._devices if d["id"] != device]
            gone = len(left) < len(self._devices)
            self._devices = left
            if gone:
                self._save()
        return gone

    # -- pairing one more -----------------------------------------------------
    def _over(self, success: bool) -> None:
        self._pending = None
        if success:
            self._failed, self._wait_until = 0, 0.0
        else:
            self._failed += 1
            if self._failed >= FREE_TRIES:
                self._wait_until = self._clock() + min(900, 60 * 2 ** (self._failed - FREE_TRIES))
        if self.screen:
            self.screen.clear()

    def _expire(self) -> None:
        if self._pending and self._clock() > self._pending["until"]:
            self._over(False)

    def start(self, name: str, address: str) -> dict:
        with self._lock:
            self._expire()
            now = self._clock()
            if self._pending:
                raise Refused("another device is being paired right now", self._pending["until"] - now)
            if now < self._wait_until:
                raise Refused("too many tries that came to nothing", self._wait_until - now)
            pending = {"id": secrets.token_urlsafe(16), "code": f"{secrets.randbelow(10 ** 6):06d}",
                       "name": name, "until": now + VALID_FOR, "guesses": GUESSES}
            self._pending = pending
        # outside the lock: the capture has to stop first, and that takes a moment
        shown = bool(self.screen and self.screen.show(pending["code"], f"{name}  {address}"))
        with self._lock:
            if self._pending is not pending and self.screen:      # given up meanwhile
                self.screen.clear()
        self._log(f"pairing: {name} at {address} asks, the code is {'in the headset' if shown else 'not shown'}")
        return {"id": pending["id"], "shown": shown, "seconds": max(0, int(pending["until"] - self._clock()))}

    def confirm(self, request: str, code: str) -> str:
        """The new device's secret. Raises Refused when the code is wrong."""
        with self._lock:
            self._expire()
            pending = self._pending
            if not pending or not hmac.compare_digest(pending["id"].encode(), str(request).encode()):
                raise Refused("this code is no longer valid, ask for a new one")
            digits = re.sub(r"\s", "", str(code))
            if not hmac.compare_digest(pending["code"].encode(), digits.encode()):
                pending["guesses"] -= 1
                if pending["guesses"] <= 0:
                    self._over(False)
                    raise Refused("wrong too often, ask for a new code")
                raise Refused("that is not the code")
            secret = secrets.token_urlsafe(32)
            self._devices.append({"id": secrets.token_hex(4), "name": pending["name"], "hash": _hash(secret),
                                  "since": int(time.time())})
            self._devices = self._devices[-MAX_DEVICES:]
            self._save()
            self._over(True)
            self._log(f"pairing: {pending['name']} may change the stream now")
            return secret

    def cancel(self, request: str) -> None:
        with self._lock:
            if self._pending and hmac.compare_digest(self._pending["id"].encode(), str(request).encode()):
                self._over(False)

    def tick(self) -> None:
        with self._lock:
            self._expire()

    def current(self) -> dict | None:
        """For the headset itself: the code that is being asked for."""
        with self._lock:
            self._expire()
            return {k: self._pending[k] for k in ("code", "name")} if self._pending else None


class Screen:
    """Shows a code inside the headset, and to nobody else."""

    def __init__(self, binary: str, request, ring, log=print):
        self.binary, self.request, self.ring, self._log = binary, request, ring, log
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._turn = 0

    @property
    def busy(self) -> bool:
        return bool(self.request and self.request.held)

    def _stopped(self) -> bool:
        """True once the compositor hands over no more frames."""
        if not self.ring.newest():
            self.ring.open()                          # nobody has watched yet
        if self.ring.newest() and not self.ring.takes_requests:
            return False                              # a layer from before 0.2 captures whatever it is told
        last, since = self.ring.newest(), time.monotonic()
        for _ in range(30):
            time.sleep(0.05)
            now = self.ring.newest()
            if now != last:
                last, since = now, time.monotonic()
            elif time.monotonic() - since > 0.25:
                return True
        return False

    def show(self, code: str, who: str) -> bool:
        """Stop the capture, then show the code. False: it is not visible anywhere."""
        if not self.binary or self.request is None:
            return False
        with self._lock:
            before = self._proc
            if before is not None and before.poll() is None:
                self._leave(before)
            self._turn += 1
            turn = self._turn
            self.request.hold()
            proc = None
            try:
                if not self._stopped():
                    self._log("pairing: the capture does not stop, so the code stays out of the headset")
                else:
                    proc = subprocess.Popen([self.binary, str(SHOW_FOR)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
                    proc.stdin.write(f"{code}\n{who}\n")
                    proc.stdin.close()
                    if select.select([proc.stdout], [], [], ANSWERS_IN)[0] and proc.stdout.readline().strip() == "shown":
                        self._proc = proc
                        threading.Thread(target=self._after, args=(proc, turn), name="pairing-screen", daemon=True).start()
                        return True
                    self._log("pairing: SteamVR did not show the code")
            except OSError as exc:
                self._log(f"pairing: cannot show the code: {exc}")
            if proc is not None:
                self._leave(proc)                     # told to stop before it showed anything, it never will
            self.request.release()
            return False

    def _leave(self, proc: subprocess.Popen) -> bool:
        """Ask it to stop. Never kill it: it is a client of SteamVR, see native/openvr_min.h."""
        proc.terminate()
        try:
            proc.wait(timeout=3)
            return True
        except subprocess.TimeoutExpired:
            self._log(f"pairing: process {proc.pid} does not end; left alone, SteamVR may still be talking to it")
            return False

    def _after(self, proc: subprocess.Popen, turn: int) -> None:
        # Normally it leaves when the code is used or its time is up. Whatever happens, once the code itself has
        # run out there is nothing left to hide, and the stream has to go on
        try:
            proc.wait(timeout=VALID_FOR + 5)
        except subprocess.TimeoutExpired:
            self._leave(proc)
        time.sleep(0.4)                               # frames that still have the code in them
        with self._lock:
            if self._turn == turn:
                self.request.release()

    def clear(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.terminate()


def main() -> int:
    port = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("STREAMFRAME_PORT", "8101")
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/pair/code", timeout=5) as answer:
            pending = json.load(answer)
    except OSError as exc:
        print(f"no answer from the daemon on this machine: {exc}", file=sys.stderr)
        return 1
    if not pending.get("code"):
        print("nobody is asking for a code. In the settings of the page, press “show a code in the headset” first.")
        return 1
    print(f"{pending['code'][:3]} {pending['code'][3:]}   for {pending['name']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
