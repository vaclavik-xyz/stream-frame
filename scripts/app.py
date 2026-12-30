#!/usr/bin/env python3
"""The windows of Stream Frame: installing it with a double click, and the icon in the menu.

    app.py --setup      install or update from the folder this file lies in, then show the address
    app.py              is it running, who watches; turn it off or on, show the address, remove it

SteamOS brings kdialog and zenity, and either is enough. Without both it asks in the terminal.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import qrpng

HERE = Path(__file__).resolve().parent.parent
TITLE = "Stream Frame"
LAYER = "layer/libvrcap.so"
SERVICES = ("streamframe.service", "mediamtx.service")


# ------------------------------------------------------------------------------------ windows


class Windows:
    """Questions and messages with whatever this desktop has."""

    def __init__(self) -> None:
        shown = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
        self.kdialog = shutil.which("kdialog") if shown else None
        self.zenity = shutil.which("zenity") if shown else None

    @staticmethod
    def _run(*cmd: str) -> subprocess.CompletedProcess:
        return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)

    def ask(self, text: str, yes: str, no: str) -> bool:
        """Enter presses `yes`, closing the window counts as `no`. Where either could hurt, use `choose`."""
        if self.kdialog:
            return self._run(self.kdialog, "--title", TITLE, "--yes-label", yes, "--no-label", no, "--yesno", text).returncode == 0
        if self.zenity:
            return self._run(self.zenity, "--question", "--no-markup", "--title", TITLE, "--width", "440", "--ok-label", yes,
                             "--cancel-label", no, "--text", text).returncode == 0
        return input(f"\n{text}\n[y] {yes}   [n] {no}: ").strip().lower().startswith("y")

    def tell(self, text: str, bad: bool = False) -> None:
        if self.kdialog:
            self._run(self.kdialog, "--title", TITLE, "--error" if bad else "--msgbox", text)
        elif self.zenity:
            self._run(self.zenity, "--error" if bad else "--info", "--no-markup", "--title", TITLE, "--width", "440", "--text", text)
        else:
            print(f"\n{text}")

    def choose(self, text: str, items: list[tuple[str, str]]) -> str:
        """The key of the chosen item, "" when the window was closed."""
        width = "560"
        if self.kdialog:
            done = self._run(self.kdialog, "--title", TITLE, "--menu", text, *(part for item in items for part in item),
                             "--geometry", f"{width}x{170 + 28 * len(items)}")
        elif self.zenity:
            done = self._run(self.zenity, "--list", "--title", TITLE, "--text", text, "--width", width, "--height", str(250 + 36 * len(items)),
                             "--hide-header", "--column", "key", "--column", "what", "--hide-column", "1", "--print-column", "1",
                             *(part for item in items for part in item))
        else:
            print(f"\n{text}")
            for number, (_, label) in enumerate(items, 1):
                print(f"  [{number}] {label}")
            given = input("number, or Enter to close: ").strip()
            return items[int(given) - 1][0] if given.isdigit() and 0 < int(given) <= len(items) else ""
        return done.stdout.strip() if done.returncode == 0 else ""

    def picture(self, png: bytes, caption: str) -> None:
        with tempfile.TemporaryDirectory(prefix="stream-frame-") as folder:
            path = os.path.join(folder, "stream-frame.png")
            Path(path).write_bytes(png)
            if self.kdialog:
                self._run(self.kdialog, "--title", caption, "--imgbox", path)
            elif self.zenity and shutil.which("xdg-open"):
                subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self.tell(caption)                        # the picture is gone once this returns

    @contextlib.contextmanager
    def busy(self, text: str):
        """A moving bar while something takes its time."""
        bar = None
        if self.zenity:
            bar = subprocess.Popen([self.zenity, "--progress", "--pulsate", "--no-cancel", "--auto-close", "--title", TITLE,
                                    "--width", "440", "--text", text], stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
        else:
            print(text, flush=True)
        try:
            yield
        finally:
            if bar is not None:
                bar.terminate()                           # one that only pulses does not close itself
                bar.wait()


# --------------------------------------------------------------------------------- the machine


def systemctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True)


def port() -> int:
    try:
        text = Path("~/.config/systemd/user/streamframe.service.d/10-port.conf").expanduser().read_text()
        return int(text.rsplit("STREAMFRAME_PORT=", 1)[1].split()[0])
    except (OSError, ValueError, IndexError):
        return 8101


def token() -> str:
    """The token the running service wants, "" when it wants none. It is this user's own process."""
    try:
        process = Path("/proc") / systemctl("show", "-p", "MainPID", "--value", "streamframe.service").stdout.strip()
        words = (process / "cmdline").read_bytes().decode(errors="replace").split("\0")
        for i, word in enumerate(words):
            if word == "--token":
                return words[i + 1]
            if word.startswith("--token="):
                return word.partition("=")[2]
        for line in (process / "environ").read_bytes().decode(errors="replace").split("\0"):
            if line.startswith(("STREAMFRAME_TOKEN=", "VRSTREAM_TOKEN=")):
                return line.partition("=")[2]
    except (OSError, IndexError):
        pass
    return ""


def fetch(path: str) -> dict:
    """An answer of the running service, {} without one. Asking wakes nothing."""
    try:
        request = urllib.request.Request(f"http://127.0.0.1:{port()}{path}")
        if path != "/healthz" and (secret := token()):
            request.add_header("Authorization", f"Bearer {secret}")
        with urllib.request.urlopen(request, timeout=3) as answer:
            return json.load(answer)
    except (OSError, ValueError):
        return {}


def answers(seconds: float) -> bool:
    end = time.monotonic() + seconds
    while not fetch("/healthz").get("ok"):
        if time.monotonic() > end:
            return False
        time.sleep(0.3)
    return True


def addresses() -> list[str]:
    """Where others find this machine, the ordinary network first."""
    order = {"lan": 0, "hotspot": 1, "tailnet": 2}
    found = sorted((a for a in fetch("/api/route").get("addresses", []) if a.get("kind") in order and ":" not in a["address"]),
                   key=lambda a: order[a["kind"]])
    return [f"http://{a['address']}:{port()}/" for a in found]


def layer_in_use(prefix: Path) -> bool | None:
    """Whether the running compositor has loaded exactly the layer that is installed. None: SteamVR is not running."""
    wanted, running = str(prefix / LAYER), None
    for process in Path("/proc").glob("[0-9]*"):
        try:
            if "vrcompositor" not in (process / "comm").read_text():
                continue
            running = running or False
            # a file that was replaced since shows up as "(deleted)"
            if any(line.rstrip().endswith(wanted) for line in (process / "maps").read_text().splitlines()):
                return True
        except OSError:
            continue
    return running


def version(folder: Path) -> str:
    try:
        text = (folder / "server" / "streamframe.py").read_text(encoding="utf-8")
        return text.split('\nVERSION = "', 1)[1].split('"', 1)[0]
    except (OSError, IndexError):
        return ""


# --------------------------------------------------------------------------------- the windows


def show_address(ui: Windows, first: str = "") -> None:
    where = addresses()
    name = f"http://{socket.gethostname().split('.')[0]}.local:{port()}/"
    # never the token itself: this window is in the headset, and so in the stream for everybody to read
    protected = "\n\nThe page is protected. Add ?token= and your token to the address there." if token() else ""
    if not where:
        ui.tell(first + f"This headset has no network right now. Once it has one, open {name} on another device." + protected)
        return
    text = f"{first}Open this address on a TV, phone or computer in the same network:\n\n{where[0]}\n\nOr by name: {name}\n\n"
    if protected:
        ui.tell(text.rstrip() + protected)
        return
    ui.tell(text + "The next window has it as a code for the camera of a phone.")
    with contextlib.suppress(ValueError):                 # a token can be longer than a code holds
        ui.picture(qrpng.png(where[0]), "Scan to watch")


def restart_steamvr(ui: Windows) -> None:
    # a list, because neither Enter nor closing the window may close somebody's game
    if ui.choose("SteamVR has to start once more, so that the picture can be taken from it.\n"
                 "That closes the game you are playing, and this desktop if it is shown inside the headset.",
                 [("later", "Later"), ("now", "Restart SteamVR now")]) == "now":
        # systemd does it by itself: this window may be the first thing that goes
        systemctl("--no-block", "restart", "steamvr.service")
    else:
        ui.tell("Fine. The stream works after the next start of SteamVR, or after the headset was off.")


def setup(ui: Windows, source: Path, prefix: Path) -> int:
    new, old = version(source), version(prefix)
    if not ui.ask((f"Update Stream Frame from {old} to {new}?" if old and old != new else f"Install Stream Frame {new}?")
                  + "\n\nIt shows what the headset shows on a TV, phone or computer in your network. It starts together with "
                  f"the headset and does nothing until somebody watches.\n\nIt goes to {prefix}, and an icon in the menu "
                  "turns it off or removes it.", "Update" if old and old != new else "Install", "Cancel"):
        return 1
    before, was = layer_in_use(prefix), _bytes(prefix / LAYER)
    with ui.busy("Installing. This takes about a minute."):
        done = subprocess.run(["bash", str(source / "scripts" / "install.sh"), "--prefix", str(prefix), "--port", str(port())],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        with contextlib.suppress(OSError):
            (prefix / "install.log").write_text(done.stdout)
        if done.returncode == 0:
            systemctl("start", *(s for s in SERVICES if s != "mediamtx.service" or (prefix / "bin" / "mediamtx").exists()))
        up = done.returncode == 0 and answers(20)
    if done.returncode != 0:
        ui.tell("Stream Frame could not be installed:\n\n" + "\n".join(done.stdout.strip().splitlines()[-6:]), bad=True)
        return 1
    if not up:
        ui.tell("Stream Frame is installed, but it does not start. What it says:\n\n"
                + systemctl("status", "--no-pager", "-n", "6", "streamframe.service").stdout[-900:], bad=True)
        return 1
    if not (prefix / "bin" / "mediamtx").exists():
        ui.tell("One part could not be downloaded (MediaMTX), so the picture will be 2 to 3 seconds late. "
                "Run the installer again when the connection is better.")
    show_address(ui, "Stream Frame is installed.\n\n")
    # nothing to do when the compositor already runs this very layer, or will load it when it starts
    if before is False or (before and _bytes(prefix / LAYER) != was):
        restart_steamvr(ui)
    return 0


def _bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


def state() -> tuple[bool, str]:
    """Is it on, and a sentence about it."""
    if not fetch("/healthz").get("ok"):
        on = systemctl("is-active", "streamframe.service").stdout.strip() in ("active", "activating")
        return on, "It is starting." if on else "It is off."
    status = fetch("/status")
    watching = status.get("readers") or 0
    if status.get("resting"):
        return True, "It is on and rests, because nobody wears the headset."
    if watching:
        return True, f"It is on, and {watching} {'screen is' if watching == 1 else 'screens are'} watching."
    if status.get("encoder"):        # over HLS nobody can be counted, and the last viewer may just have left
        return True, "It is on, and the picture is being sent."
    return True, "It is on. Nobody is watching right now, so it does nothing."


def control(ui: Windows, prefix: Path) -> int:
    while True:
        on, sentence = state()
        head = f"Stream Frame {version(prefix)}\n{sentence}"
        if on and layer_in_use(prefix) is False:
            head += "\nIt gets no picture until SteamVR was restarted."
        items = [("address", "Show the address and a code for the phone")] if on else []
        items += [("off", "Turn it off, until I turn it on again")] if on else [("on", "Turn it on")]
        if on and layer_in_use(prefix) is False:
            items.append(("steamvr", "Restart SteamVR"))
        items.append(("remove", "Remove Stream Frame"))
        chosen = ui.choose(head, items)
        if not chosen:
            return 0
        if chosen == "address":
            show_address(ui)
        elif chosen == "steamvr":
            restart_steamvr(ui)
        elif chosen == "off":
            systemctl("disable", "--now", *SERVICES)
        elif chosen == "on":
            have = [s for s in SERVICES if s != "mediamtx.service" or (prefix / "bin" / "mediamtx").exists()]
            with ui.busy("Starting."):
                systemctl("enable", "--now", *have)
                up = answers(20)
            if not up:
                ui.tell("It does not start. What it says:\n\n"
                        + systemctl("status", "--no-pager", "-n", "6", "streamframe.service").stdout[-900:], bad=True)
        elif chosen == "remove" and ui.choose("Remove Stream Frame from this headset?\nRecordings and settings stay.",
                                              [("keep", "Keep it"), ("remove", "Remove it")]) == "remove":
            done = subprocess.run(["bash", str(prefix / "scripts" / "uninstall.sh"), "--prefix", str(prefix)],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            ui.tell("Stream Frame is gone." if done.returncode == 0 else "It could not be removed:\n\n" + done.stdout[-600:],
                    bad=done.returncode != 0)
            return done.returncode


def main(argv: list[str]) -> int:
    if argv not in ([], ["--setup"]):
        print(__doc__)
        return 2
    ui = Windows()
    if os.geteuid() == 0:
        ui.tell("Please run this as the normal user, not as root.", bad=True)
        return 1
    if argv:
        return setup(ui, HERE, Path(os.environ.get("STREAMFRAME_PREFIX") or Path.home() / "stream-frame"))
    return control(ui, HERE)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (KeyboardInterrupt, EOFError):
        sys.exit(1)
