"""The stream rests while nobody wears the headset, and is back when somebody does."""
import struct
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

import headpose  # noqa: E402
import rest  # noqa: E402


class Pose:
    path, started, stopped = "/none", 0, 0

    def start(self):
        self.started += 1

    def stop(self):
        self.stopped += 1


class Enc:
    keep_pose = False

    def __init__(self):
        self.running, self.pose = True, Pose()

    def alive(self):
        return self.running

    def stop(self, wait=0):
        self.running = False

    def ensure(self):
        self.running = True


class World:
    def __init__(self, after=600):
        self.now, self.worn, self.asked, self.enc, self.tidied = 1000.0, True, 1000.0, Enc(), 0
        self.rest = rest.Rest(self.enc, after, lambda: self.asked, self.tidy, lambda: self.worn, lambda *a: None, lambda: self.now)

    def tidy(self):
        self.tidied += 1

    def pass_(self, seconds, watched=True):
        for _ in range(int(seconds)):
            self.now += 1
            if watched:
                self.asked = self.now
            self.rest.tick()


@pytest.fixture
def world():
    return World()


def test_it_rests_after_ten_minutes_and_is_back_at_once(world):
    world.pass_(1000)
    world.worn = False
    world.pass_(599)
    assert world.enc.running
    world.pass_(5)
    assert not world.enc.running and world.rest.asleep and world.enc.keep_pose and world.tidied == 1
    world.pass_(3600)                                       # a television waits all night
    assert not world.enc.running and not world.enc.pose.stopped
    world.worn = True
    world.pass_(1)
    assert world.enc.running and not world.rest.asleep and not world.enc.keep_pose


def test_a_short_break_or_not_knowing_changes_nothing(world):
    for _ in range(5):
        world.worn = False
        world.pass_(500)
        world.worn = True
        world.pass_(1)
    world.worn = None                                       # another view, no sfpose
    world.pass_(5000)
    assert world.enc.running


def test_somebody_who_wants_to_see_it_gets_ten_more_minutes(world):
    world.worn = False
    world.pass_(610)
    world.rest.person()
    assert world.enc.running and not world.rest.asleep
    world.pass_(590)
    assert world.enc.running
    world.pass_(15)
    assert not world.enc.running


def test_when_nobody_waits_sfpose_goes_too(world):
    world.worn = False
    world.pass_(610)
    world.pass_(65, watched=False)
    assert world.enc.pose.stopped == 1 and world.rest.asleep and not world.enc.running
    world.worn = None                                       # nobody can tell without sfpose
    world.pass_(1000, watched=False)
    assert world.enc.pose.stopped == 1 and world.rest.asleep
    before = world.enc.pose.started
    world.pass_(1)                                          # somebody asks, so look again
    assert world.enc.pose.started > before and world.enc.keep_pose and not world.enc.running
    world.worn = True
    world.pass_(1)
    assert world.enc.running and not world.rest.asleep


def test_a_player_that_reconnects_after_a_silent_evening_wakes_nobody(world):
    """RTSP says nothing over HTTP while it plays, so the last request is long ago when the rest begins."""
    world.pass_(1000, watched=False)
    world.worn = False
    world.pass_(605, watched=False)
    assert world.rest.asleep
    for _ in range(50):
        world.pass_(5, watched=False)
        world.asked = world.now                             # what /wake does; it leaves a sleeping encoder alone
        world.pass_(3, watched=False)
        assert world.rest.asleep and not world.enc.running


def test_a_change_of_the_settings_ends_the_rest(world):
    world.worn = False
    world.pass_(610)
    world.enc.ensure()
    world.pass_(1)
    assert not world.rest.asleep and not world.enc.keep_pose and world.enc.running


def test_whether_it_is_worn_is_read_from_the_pose_file(tmp_path):
    path = tmp_path / "pose"
    assert headpose.worn(str(path)) is None

    def write(activity, age=0.0):
        path.write_bytes(b"\0" * headpose.ACTIVITY_AT + struct.pack("<iIQ", activity, 0, int(time.monotonic_ns() - age * 1e9)))
        return headpose.worn(str(path))

    assert [write(a) for a in (0, 1, 2, 3, 4)] == [False, True, False, False, False]
    assert write(1, age=10) is None                         # sfpose is gone, the file is not
