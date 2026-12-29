"""Which way a viewer came, from recorded answers of the tools SteamOS ships."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

import network  # noqa: E402

ADDR = [
    {"ifname": "lo", "operstate": "UNKNOWN", "addr_info": [{"local": "127.0.0.1", "scope": "host"}]},
    {"ifname": "wlan0", "operstate": "UP", "addr_info": [
        {"local": "192.168.0.10", "scope": "global"}, {"local": "fe80::1", "scope": "link"}]},
    {"ifname": "wlanap", "operstate": "UP", "addr_info": [{"local": "10.35.78.1", "scope": "global"}]},
    {"ifname": "usb0", "operstate": "DOWN", "addr_info": [{"local": "10.86.200.233", "scope": "global"}]},
    {"ifname": "tailscale0", "operstate": "UNKNOWN", "addr_info": [
        {"local": "100.64.0.1", "scope": "global"}, {"local": "fd7a:115c:a1e0::1:1", "scope": "global"}]},
]
PEERS = {"Peer": {
    "a": {"TailscaleIPs": ["100.64.0.5"], "CurAddr": "", "Relay": "fra"},
    "b": {"TailscaleIPs": ["100.64.0.6"], "CurAddr": "192.168.0.20:41641", "Relay": "fra"},
}}


def fake(route=None):
    def run(args):
        if "addr" in args:
            return json.dumps(ADDR)
        if "route" in args:
            return json.dumps([route or {"dev": "wlan0"}])
        if args[:2] == ["iw", "dev"] and len(args) == 2:
            return "phy#0\n\tInterface wlanap\n\tInterface wlan0\n"
        if args[-1] == "link":
            return "Connected to aa:bb (on wlan0)\n\tSSID: Home net\n\tfreq: 5180.0\n"
        if "status" in args:
            return json.dumps(PEERS)
        return ""
    return run


def describe(client, route=None):
    return network.describe(client, fake(route), lambda: "tailscale")


def test_addresses_name_the_link_behind_them():
    kinds = {a["address"]: a["kind"] for a in network.addresses(fake())}
    assert kinds == {"192.168.0.10": "lan", "10.35.78.1": "hotspot", "100.64.0.1": "tailnet",
                     "fd7a:115c:a1e0::1:1": "tailnet"}          # no loopback, no unplugged cable


def test_a_viewer_on_the_same_wifi():
    got = describe("192.168.0.20")
    assert got["kind"] == "lan" and got["routed"] is False and got["wifi"] == "Home net"


def test_a_viewer_behind_another_router_is_not_on_the_same_network():
    assert describe("192.168.1.20", {"dev": "wlan0", "gateway": "192.168.0.1"})["routed"] is True


def test_a_viewer_on_the_hotspot():
    assert describe("10.35.78.20", {"dev": "wlanap"})["kind"] == "hotspot"


def test_a_relayed_tailnet_viewer_is_told_so():
    got = describe("100.64.0.5")
    assert (got["kind"], got["direct"], got["relay"]) == ("tailnet", False, "fra")


def test_a_direct_tailnet_viewer_is_not_warned():
    got = describe("100.64.0.6")
    assert got["direct"] is True and got["relay"] == ""


def test_nothing_installed_is_not_an_error():
    got = network.describe("100.64.0.5", lambda args: "", lambda: None)
    assert got["direct"] is None and got["addresses"] == [] and got["wifi"] == ""
