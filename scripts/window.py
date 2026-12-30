"""What the window shows and what its buttons do. scripts/ui/Main.qml draws it, this decides it.

The two talk over loopback, because the `qml6` that comes with Plasma can ask the web and little else. The address
has a secret in it and is only written where this user can read it.
"""
from __future__ import annotations

import base64
import http.server
import json
import os
import secrets
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import app
import qrpng

UI = Path(__file__).resolve().parent / "ui"
CLOSE = ["Close", "close"]
RESTART = "There is a picture as soon as SteamVR has started once more. That closes the game you are playing."
# what the installer says -> what people read, and how far it is by then
STEPS = (("installing to", "Copying the programs", .25), ("registering", "Teaching SteamVR about it", .35),
         ("fetching MediaMTX", "Getting the part for live video", .45), ("installing systemd", "Setting up the service", .85))


def viewer() -> str | None:
    """The program that draws QML, None where there is none or no screen."""
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return None
    return shutil.which("qml6") or next((p for p in ("/usr/lib/qt6/bin/qml",) if os.access(p, os.X_OK)), None)


class Desk:
    """One window: the installer when `source` is given, the control otherwise."""

    def __init__(self, prefix: Path, source: Path | None = None):
        self.prefix, self.source = prefix, source
        self.screen, self.asking = ("welcome" if source else "control"), ""
        self.step, self.done, self.trouble, self.restart = "", 0.0, "", False
        self.code = 1                     # what the program ends with
        self._lock = threading.RLock()
        self._known: tuple[float, dict] = (0.0, {})
        self.worker: threading.Thread | None = None

    # -- what is pressed ------------------------------------------------------
    def press(self, action: str) -> dict:
        with self._lock:
            if action == "close" and self.screen != "working":
                return {"quit": True}
            if action == "install" and self.screen in ("welcome", "error"):
                self.screen, self.step, self.done = "working", "Checking what is there", .05
                self.worker = threading.Thread(target=self._install, name="install")
                self.worker.start()
            elif action == "steamvr" and (self.screen == "done" or self.asking == "steamvr"):
                app.restart_steamvr_now()
                return {"quit": True}
            elif self.screen == "control":
                self._control(action)
            return self.view()

    def _control(self, action: str) -> None:
        if action == "back":
            self.asking = ""
        elif action in ("ask-remove", "ask-steamvr"):
            self.asking = action[4:]
        elif action in ("on", "off"):
            app.switch(self.prefix, action == "on")
            self.trouble = app.last_words() if action == "on" and not app.answers(20) else ""
        elif action == "remove" and self.asking == "remove":
            said = app.remove(self.prefix)
            self.asking, self.trouble = "", said
            if not said:
                self.screen, self.code = "gone", 0
        self._known = (0.0, {})

    def _install(self) -> None:
        def progress(line: str) -> None:
            for start, words, share in STEPS:
                if line.startswith("==> " + start):
                    self.step, self.done = words, share

        assert self.source is not None
        try:
            result = app.install(self.source, self.prefix, progress)
        except Exception as exc:                          # the window must not wait for ever
            result = app.Installed(False, f"{type(exc).__name__}: {exc}", False)
        with self._lock:
            self.trouble, self.restart = result.trouble, result.restart
            self.screen, self.code = ("done", 0) if result.ok else ("error", 1)
            self._known = (0.0, {})

    # -- what is shown --------------------------------------------------------
    def _status(self) -> dict:
        """Asking the service and SteamVR costs a little, and the window asks several times a second."""
        when, known = self._known
        if not known or time.monotonic() - when > 1.5:
            on, sentence = app.state()
            known = {"on": on, "sentence": sentence, "where": app.addresses() if on else [], "closed": bool(app.token()),
                     "blind": on and app.layer_in_use(self.prefix) is False}
            self._known = (time.monotonic(), known)
        return known

    def _address(self, known: dict) -> dict:
        if not known["where"]:
            return {}
        out = {"address": known["where"][0], "name": f"http://{socket.gethostname().split('.')[0]}.local:{app.port()}/"}
        if not known["closed"]:           # without its token the address leads nowhere, and the token must not be seen here
            try:
                out["code"] = "data:image/png;base64," + base64.b64encode(qrpng.png(out["address"])).decode()
            except ValueError:
                pass
        return out

    def view(self) -> dict:
        with self._lock:
            return {"screen": self.screen, "asking": self.asking, **{"control": self._control_view}.get(self.screen, getattr(self, "_" + self.screen))()}

    def _welcome(self) -> dict:
        assert self.source is not None
        new, old = app.version(self.source), app.version(self.prefix)
        if old and old != new:
            return {"title": f"Update to {new}", "text": f"You have {old}. Your settings and paired devices stay.",
                    "buttons": [["Update", "install", "strong"], ["Not now", "close"]]}
        if old:
            return {"title": f"Stream Frame {old} is already here",
                    "text": "Installing it again repairs it. Your settings and paired devices stay.",
                    "buttons": [["Install again", "install", "strong"], CLOSE]}
        return {"title": "See your headset on any screen",
                "text": "A TV, a phone or a computer in your network opens an address and shows what you see in the headset. "
                        "Nothing has to be installed there.\n\nStream Frame starts together with the headset and rests while nobody watches.",
                "buttons": [["Install", "install", "strong"], ["Not now", "close"]]}

    def _working(self) -> dict:
        return {"title": "Installing", "text": self.step, "done": self.done}

    def _error(self) -> dict:
        return {"title": "The installation stopped", "text": "This is the last thing it said. All of it is in "
                f"{self.prefix}/install.log.", "notice": self.trouble, "done": self.done,
                "buttons": [["Try again", "install", "strong"], CLOSE]}

    def _done(self) -> dict:
        known = self._status()
        notes = [note for note in (self.trouble, RESTART if self.restart else "") if note]
        out = {"title": "Open this on the other screen", "text": "", "notice": "\n\n".join(notes), **self._address(known),
               "buttons": [["Later", "close"], ["Restart SteamVR now", "steamvr", "strong"]] if self.restart else [["Done", "close", "strong"]]}
        if not known["where"]:
            out.update(title="Stream Frame is installed", text="The headset has no network right now. The address is in "
                       "“Stream Frame” in the menu once it has one.")
        elif known["closed"]:
            out["text"] = "The page is protected. Add ?token= and your token to the address there."
        return out

    def _control_view(self) -> dict:
        if self.asking == "remove":
            return {"on": self._status()["on"], "title": "Remove Stream Frame?", "text": "The programs and the service go. "
                    "Recordings, settings and paired devices stay.", "buttons": [["Keep it", "back"], ["Remove", "remove"]]}
        if self.asking == "steamvr":
            return {"title": "Restart SteamVR?", "text": "The game you are playing closes, and this desktop too if you see it "
                    "inside the headset. After that the stream has a picture.", "buttons": [["Not now", "back"], ["Restart SteamVR", "steamvr"]]}
        known = self._status()
        remove = ["Remove", "ask-remove", "quiet"]
        if not known["on"]:
            return {"on": False, "title": "The stream is off", "text": "It stays off until you turn it on again.",
                    "notice": self.trouble, "buttons": [["Turn on", "on", "strong"], CLOSE, remove]}
        text = known["sentence"]
        if known["closed"]:
            text += "\n\nThe page is protected. Add ?token= and your token to the address there."
        elif not known["where"]:
            text += "\n\nThe headset has no network right now, so nobody can reach it."
        restart = [["Restart SteamVR", "ask-steamvr"]] if known["blind"] else []
        return {"on": True, "title": "The stream is on", "text": text, **self._address(known),
                "notice": self.trouble or ("There is no picture until SteamVR has started once more." if known["blind"] else ""),
                "buttons": [CLOSE, ["Turn off", "off"], *restart, remove]}

    def _gone(self) -> dict:
        return {"on": False, "title": "Stream Frame is removed", "text": "SteamVR lets go of it when it starts the next time.",
                "buttons": [CLOSE]}


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = False               # closing it waits for what was pressed last: half a removal is worse than none

    def server_bind(self) -> None:
        # the base class looks up this machine's full name, which takes 35 s where nobody knows it
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]

    def handle_error(self, request, client_address) -> None:
        if not isinstance(sys.exc_info()[1], ConnectionError):           # a window that was closed takes no answer
            super().handle_error(request, client_address)


def _serve(desk: Desk, secret: str, seen: threading.Event) -> _Server:
    class Handler(http.server.BaseHTTPRequestHandler):
        def _answer(self) -> None:
            given, _, action = self.path.lstrip("/").partition("/")
            if not secrets.compare_digest(given, secret):
                self.send_error(404)
                return
            seen.set()
            body = json.dumps(desk.view() if self.command == "GET" else desk.press(action)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        do_GET = do_POST = _answer

        def log_message(self, *args) -> None:
            pass

    server = _Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def run(desk: Desk) -> int | None:
    """Show it until it is closed. None when this desktop cannot, so that plainer windows get their turn."""
    program = viewer()
    if not program:
        return None
    secret, seen = secrets.token_urlsafe(24), threading.Event()
    server = _serve(desk, secret, seen)
    with tempfile.TemporaryDirectory(prefix="stream-frame-") as folder:       # 0700
        start = Path(folder) / "start.qml"
        start.write_text(f'import "{UI.as_uri()}"\nMain {{ backend: "http://127.0.0.1:{server.server_port}/{secret}" }}\n')
        try:
            window = subprocess.Popen([program, str(start)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                      env={**os.environ, "QML_DISABLE_DISK_CACHE": "1"})
        except OSError:
            return None
        threading.Thread(target=lambda: sys.stderr.writelines(window.stderr or ()), daemon=True).start()
        end = time.monotonic() + 15
        while not seen.wait(.1):
            if window.poll() is not None or time.monotonic() > end:
                window.kill()
                server.shutdown()
                return None
        window.wait()
    if desk.worker is not None:
        desk.worker.join()                                                   # closed or crashed: what was begun is finished
    server.shutdown()
    server.server_close()
    return desk.code if desk.source or desk.screen == "gone" else 0
