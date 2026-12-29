"""Which way the picture travels, in words a viewer can act on.

The same page can be reached over the living-room Wi-Fi, the headset's own hotspot, a USB cable or a
tailnet, and the last one may mean a relay in another country. The player asks here once, tries the
nearest addresses first and tells the viewer which one it ended up on. Read-only: nothing in this module
changes the network.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import subprocess
import time

TAILNET4 = ipaddress.ip_network("100.64.0.0/10")
TAILNET6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
CACHE_SECONDS = 10.0
_cache: dict[str, tuple[float, str]] = {}


def _run(args: list[str]) -> str:
    """Output of a read-only query, "" when it fails. Cached: every open player asks the same thing."""
    key = " ".join(args)
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]
    try:
        out = subprocess.run(args, capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    if len(_cache) > 64:
        _cache.clear()
    _cache[key] = (time.monotonic(), out)
    return out


def _json(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return None


def tailscale_cli() -> str | None:
    """SteamOS has a read-only root, so the binary usually lives in the home directory."""
    home = os.path.expanduser("~/tailscale/bin/tailscale")
    return shutil.which("tailscale") or (home if os.path.exists(home) else None)


def kind_of(address: str, iface: str = "") -> str:
    ip = ipaddress.ip_address(address)
    if ip.is_loopback:
        return "local"
    if ip in (TAILNET4 if ip.version == 4 else TAILNET6):
        return "tailnet"
    if iface.startswith("wlanap"):
        return "hotspot"
    if iface.startswith("usb"):
        return "usb"
    return "lan"


def addresses(run=_run) -> list[dict]:
    """Every address this machine can be reached on, with the kind of link behind it."""
    out = []
    for link in _json(run(["ip", "-j", "addr", "show", "up"])) or []:
        if link.get("operstate") == "DOWN":
            continue
        for info in link.get("addr_info") or []:
            ip = info.get("local")
            if ip and info.get("scope") == "global":
                name = link.get("ifname", "")
                out.append({"address": ip, "iface": name, "kind": kind_of(ip, name)})
    return out


def wifi_name(run=_run) -> str:
    """The network the headset is on, so the advice can name it."""
    for iface in re.findall(r"Interface (wl\S+)", run(["iw", "dev"])):
        if iface.startswith("wlanap"):
            continue
        found = re.search(r"^\s*SSID: (.+)$", run(["iw", "dev", iface, "link"]), re.M)
        if found:
            return found.group(1).strip()
    return ""


def tailnet_peer(client: str, run=_run, cli=tailscale_cli) -> dict:
    """Whether Tailscale reaches this peer directly or through one of its relays."""
    binary = cli()
    status = _json(run([binary, "status", "--json"])) if binary else None
    for peer in ((status or {}).get("Peer") or {}).values():
        if client in (peer.get("TailscaleIPs") or []):
            direct = peer.get("CurAddr") or ""
            return {"direct": bool(direct), "relay": "" if direct else (peer.get("Relay") or "")}
    return {"direct": None, "relay": ""}


def describe(client: str, run=_run, cli=tailscale_cli) -> dict:
    """How this viewer reached us and which addresses its player should try."""
    try:
        kind = kind_of(client)
    except ValueError:
        kind = "lan"
    out: dict = {"client": client, "kind": kind, "addresses": addresses(run), "wifi": wifi_name(run)}
    if kind == "tailnet":
        out.update(tailnet_peer(client, run, cli))
    elif kind == "lan":
        hops = _json(run(["ip", "-j", "route", "get", client])) or [{}]
        out["kind"] = kind_of(client, hops[0].get("dev", ""))
        # a gateway in between means another router: reachable, but not the same network
        out["routed"] = bool(hops[0].get("gateway"))
    return out
