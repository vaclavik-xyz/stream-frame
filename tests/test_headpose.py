"""The program that follows the head: what it is told about the lens, and how it is started and stopped."""
import json
import math
import os
import signal
import stat
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

import headpose  # noqa: E402
import view as views  # noqa: E402


def turned(yaw, pitch, roll):
    """Rotation as native/steady.h builds it, then upside down, the way the panels are built in."""
    y, p, r = (math.radians(a) for a in (yaw, pitch, roll))
    cy, sy, cp, sp, cr, sr = math.cos(y), math.sin(y), math.cos(p), math.sin(p), math.cos(r), math.sin(r)
    m = [[cy * cr + sy * sp * sr, -cy * sr + sy * sp * cr, sy * cp],
         [cp * sr, cp * cr, -sp],
         [-sy * cr + cy * sp * sr, sy * sr + cy * sp * cr, cy * cp]]
    return [[-a, -b, c] for a, b, c in m]


def calibration(path, **change):
    eye = {"intrinsics": [[1.25, 0, .05], [0, 1.25, -.025], [0, 0, -1]], "grow_for_undistort": .6,
           "eye_to_head": turned(5, -5, -11), **change}
    path.write_text(json.dumps({"tracking_to_eye_transform": [eye, eye]}))
    return str(path)


def program(tmp_path, body):
    path = tmp_path / "sfpose"
    path.write_text(f"#!{sys.executable}\nimport os, signal, sys, time\n{body}")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


GOOD = """
signal.signal(signal.SIGTERM, lambda *a: (os.unlink(sys.argv[1]), os._exit(0)))
open(sys.argv[1], "w").write(" ".join(sys.argv[2:]))
time.sleep(30)
"""


def test_the_factory_calibration_becomes_edges_and_an_upright_rotation(tmp_path):
    left, right, top, bottom, *turn = headpose.optics(calibration(tmp_path / "c.json"))[:13]
    assert (left, right) == pytest.approx((-1.32, 1.24)) and (top, bottom) == pytest.approx((-1.3, 1.26))
    # 5 degrees to the left, 5 down, rolled by 11: upright again
    assert math.degrees(math.atan2(turn[2], turn[8])) == pytest.approx(5)
    assert math.degrees(math.asin(-turn[5])) == pytest.approx(-5)
    assert math.degrees(math.atan2(turn[3], turn[4])) == pytest.approx(-11)


@pytest.mark.parametrize("change", [{"intrinsics": []}, {"grow_for_undistort": "x"}, {"eye_to_head": [[1, 0, 0]]},
                                    {"intrinsics": [[0, 0, 0], [0, 1, 0], [0, 0, -1]]}])
def test_a_calibration_that_makes_no_sense_is_not_used(tmp_path, change):
    assert headpose.optics(calibration(tmp_path / "c.json", **change)) is None


def test_without_a_calibration_nothing_is_started(tmp_path):
    pose = headpose.HeadPose(program(tmp_path, GOOD), str(tmp_path / "pose"), calibration=str(tmp_path / "none"))
    pose.start()
    assert pose.useless and not pose.ready(.1)


def test_it_starts_once_gets_the_lens_and_leaves_when_asked(tmp_path):
    out = tmp_path / "pose"
    pose = headpose.HeadPose(program(tmp_path, GOOD), str(out), calibration=calibration(tmp_path / "c.json"))
    pose.start()
    pid = pose._proc.pid
    pose.start()
    assert pose._proc.pid == pid and pose.ready(10)
    for _ in range(100):
        if out.exists() and len(out.read_text().split()) == 27:
            break
        time.sleep(.02)
    assert len(out.read_text().split()) == 27                     # how far ahead, and 13 numbers for each eye
    pose.stop()
    assert not out.exists()
    pose.stop()


def test_a_steamvr_without_the_interface_is_not_asked_again(tmp_path):
    pose = headpose.HeadPose(program(tmp_path, "sys.exit(5)"), str(tmp_path / "pose"),
                             calibration=calibration(tmp_path / "c.json"))
    pose.start()
    pose._proc.wait(10)
    assert not pose.ready(.1)
    pose.start()
    assert pose.useless and pose._proc is None


def test_steamvr_not_up_yet_is_tried_again_later(tmp_path):
    pose = headpose.HeadPose(program(tmp_path, "sys.exit(4)"), str(tmp_path / "pose"),
                             calibration=calibration(tmp_path / "c.json"))
    pose.start()
    pose._proc.wait(10)
    pose.start()
    assert not pose.useless and pose._proc is None                # waiting
    pose._retry_at = 0
    pose.start()
    assert pose._proc is not None
    pose._proc.wait(10)


def test_one_that_does_not_leave_is_never_killed(tmp_path, monkeypatch):
    """A client killed while it holds SteamVR's locks takes SteamVR down with it."""
    said = []
    pose = headpose.HeadPose(program(tmp_path, "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                                     "open(sys.argv[1], 'w')\ntime.sleep(30)"),
                             str(tmp_path / "pose"), said.append, calibration(tmp_path / "c.json"))
    pose.start()
    assert pose.ready(10)
    proc = pose._proc
    monkeypatch.setattr(proc, "wait", lambda timeout: (_ for _ in ()).throw(headpose.subprocess.TimeoutExpired("x", 5)))
    pose.stop()
    alive = proc.poll() is None
    os.kill(proc.pid, signal.SIGKILL)
    assert alive and "left alone" in said[0]


def test_the_lens_view_takes_one_whole_eye_and_enough_pixels():
    shot = views.lens_view("mono-flat-right", 1080, 80)
    assert (shot.width, shot.height, shot.region) == (1920, 1080, (0.5, 0.0, 1.0, 1.0))
    assert views.lens_view("mono-flat", 1080, 60).capture_width > shot.capture_width > 1440


def test_the_gaze_marker_follows_the_calm_picture():
    # without a turn: the edge of the picture is the edge of its field of view
    assert views.on_picture(40, 0, 80) == pytest.approx((1, 0))
    assert views.on_picture(0, 0, 80, (1, 0, 0, 0, 1, 0, 0, 0, 1)) == pytest.approx((0, 0))
    # the picture looks 10 degrees to the left of the head, so what is straight ahead lies right of its middle
    a = math.radians(10)
    left = (math.cos(a), 0, math.sin(a), 0, 1, 0, -math.sin(a), 0, math.cos(a))
    x, y = views.on_picture(0, 0, 80, left)
    assert x == pytest.approx(math.tan(a) / math.tan(math.radians(40))) and abs(y) < 1e-9
    assert views.on_picture(-10, 0, 80, left) == pytest.approx((0, 0))
    assert max(map(abs, views.on_picture(170, 60, 80))) <= 1                # behind: at the rim, not somewhere
