"""The capture layer in a process that presents to nothing (layer/test_present.c).

Needs Linux and any Vulkan driver, a software one will do: `make layer layer-test`, then run pytest. Skipped
elsewhere.
"""
import json
import os
import struct
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

import capture_request  # noqa: E402

LAYER, HOST = ROOT / "build" / "libvrcap.so", ROOT / "build" / "test_present"
W, H = 2048, 1024
HEAD = "<IIIIII4fII"

pytestmark = pytest.mark.skipif(not (sys.platform == "linux" and LAYER.exists() and HOST.exists()),
                                reason="needs Linux, make layer layer-test")


class Host:
    """The fake compositor with the layer loaded through the real Vulkan loader."""

    def __init__(self, tmp_path, seconds=2.5, **env):
        self.tag = f"sftest_{os.getpid()}_{time.monotonic_ns()}"
        self.ring, self.want = f"/dev/shm/{self.tag}_ring", f"/dev/shm/{self.tag}_want"
        folder = tmp_path / "vulkan" / "implicit_layer.d"
        folder.mkdir(parents=True, exist_ok=True)
        manifest = json.loads((ROOT / "layer" / "vrcap_layer.json").read_text())
        manifest["layer"]["library_path"] = str(LAYER)
        (folder / "streamframe.json").write_text(json.dumps(manifest))
        self.env = {**os.environ, "XDG_DATA_HOME": str(tmp_path), "STREAMFRAME_CAP": "1",
                    "STREAMFRAME_CAP_SHM": f"/{self.tag}_ring", "STREAMFRAME_CAP_WANT": f"/{self.tag}_want", **env}
        self.args = [str(HOST), str(W), str(H), str(seconds), "80"]

    def __enter__(self):
        self.proc = subprocess.Popen(self.args, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        return self

    def __exit__(self, *_):
        out, err = self.proc.communicate(timeout=20)
        for path in (self.ring, self.want):
            if os.path.exists(path):
                os.unlink(path)
        if self.proc.returncode == 77:
            pytest.skip(f"no usable Vulkan here: {err.strip()}")
        assert self.proc.returncode == 0, err
        self.report = out

    def head(self):
        try:
            with open(self.ring, "rb") as fh:
                raw = fh.read(struct.calcsize(HEAD))
        except OSError:
            return None
        if len(raw) < struct.calcsize(HEAD):
            return None
        keys = ("w", "h", "slot", "active", "version", "generation", "u0", "v0", "u1", "v1", "src_w", "src_h")
        head = dict(zip(keys, struct.unpack(HEAD, raw)))
        return head if head["w"] else None

    def frame(self):
        """(sequence, header, pixels) of the newest complete frame."""
        head = self.head()
        if not head:
            return 0, None, b""
        with open(self.ring, "rb") as fh:
            data = fh.read()
        slots = [64 + i * head["slot"] for i in range(3)]
        at = max(slots, key=lambda o: struct.unpack_from("<Q", data, o)[0])
        return struct.unpack_from("<Q", data, at)[0], head, data[at + 16:at + head["slot"]]

    def until(self, check, timeout=2.0):
        end = time.time() + timeout
        while time.time() < end and self.proc.poll() is None:
            if check():
                return True
            time.sleep(0.01)
        return False


def expected(x, y):
    return x & 255, y & 255, (x >> 8 & 15) << 4


def assert_shows(pixels, head, x0, y0):
    """Every pixel of a 1:1 capture is the source pixel at that place: right part, right way up."""
    wrong = 0
    for y in range(0, head["h"], 13):
        for x in range(0, head["w"], 7):
            b, g, r = pixels[(y * head["w"] + x) * 4:][:3]
            want = expected(x0 + x, y0 + y)
            wrong += any(abs(a - b) > 1 for a, b in zip((b, g, r), want))
    assert wrong == 0


@pytest.fixture(scope="module", autouse=True)
def warm_driver(tmp_path_factory):
    """The first Vulkan program on a fresh machine loads the driver from a cold disk, which took GitHub longer
    than the two seconds the tests below wait for a frame."""
    with Host(tmp_path_factory.mktemp("warm"), seconds=0.2):
        pass


def test_without_a_request_it_captures_everything_as_before(tmp_path):
    with Host(tmp_path, STREAMFRAME_CAP_W="1024") as host:
        assert host.until(lambda: host.frame()[0] > 3)
        _, head, pixels = host.frame()
    assert (head["w"], head["h"], head["u1"]) == (1024, 512, 1.0)
    # left eye on the left, upright: red grows with x across both eyes
    assert pixels[2] < pixels[(1024 - 1) * 4 + 2]


@pytest.mark.parametrize("region, corner", [
    ((0.125, 0.25, 0.375, 0.75), (256, 256)),         # inside the left eye
    ((0.625, 0.25, 0.875, 0.5), (1280, 256)),         # inside the right eye
    ((0.375, 0.0, 0.625, 1.0), (768, 0)),             # across both
])
def test_it_captures_exactly_the_part_asked_for(tmp_path, region, corner):
    with Host(tmp_path) as host:
        ask = capture_request.CaptureRequest(host.want)
        number = ask.ask(60, 4096, region)            # wider than the source has: it must not enlarge
        assert host.until(lambda: (host.head() or {}).get("generation") == number and host.frame()[0] > 0)
        _, head, pixels = host.frame()
        ask.close()
    assert (head["w"], head["h"]) == (int((region[2] - region[0]) * W), int((region[3] - region[1]) * H))
    assert [round(head[k], 4) for k in ("u0", "v0", "u1", "v1")] == list(region)
    assert_shows(pixels, head, *corner)


def test_it_rests_until_asked_and_again_after(tmp_path):
    with Host(tmp_path, seconds=3) as host:
        ask = capture_request.CaptureRequest(host.want)
        ask.rest()
        time.sleep(0.8)                               # the process needs a moment to start presenting
        resting = host.head()
        ask.ask(60, 512, (0, 0, 0.5, 1))
        assert host.until(lambda: host.frame()[0] > 2)
        ask.rest()
        time.sleep(0.15)
        first = host.frame()[0]
        time.sleep(0.4)
        assert resting is None or host.frame()[0] == first
        assert host.frame()[0] == first
        ask.close()


def test_a_dead_daemon_stops_the_capture(tmp_path):
    with Host(tmp_path, seconds=5.5) as host:
        ask = capture_request.CaptureRequest(host.want)
        ask.ask(60, 512, (0, 0, 0.5, 1))
        assert host.until(lambda: host.frame()[0] > 2)
        ask._stop.set()                               # no more signs of life, and no goodbye either
        time.sleep(3.6)
        first = host.frame()[0]
        time.sleep(0.4)
        assert host.frame()[0] == first


def test_nonsense_in_the_request_is_ignored(tmp_path):
    with Host(tmp_path, seconds=2) as host:
        Path(host.want).write_bytes(os.urandom(64))
        time.sleep(0.6)
        Path(host.want).write_bytes(b"")              # shortened while it is open
        time.sleep(0.4)
        assert host.head() is None
        ask = capture_request.CaptureRequest(host.want)
        ask.ask(60, 512, (0.5, 0.5, 0.2, 0.2))        # inside out
        time.sleep(0.3)
        assert host.head() is None
        ask.ask(60, 512, (0, 0, 0.5, 1))
        assert host.until(lambda: host.frame()[0] > 0)
        ask.close()


def test_a_new_request_makes_a_new_ring(tmp_path):
    with Host(tmp_path) as host:
        ask = capture_request.CaptureRequest(host.want)
        ask.ask(60, 512, (0, 0, 0.5, 1))
        assert host.until(lambda: host.frame()[0] > 0)
        before = os.stat(host.ring).st_ino
        number = ask.ask(60, 256, (0, 0, 0.25, 0.5))
        assert host.until(lambda: (host.head() or {}).get("generation") == number)
        assert os.stat(host.ring).st_ino != before
        ask.close()
