"""The bitrate controller, on a clock that only moves when told to."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

import quality  # noqa: E402

GOOD, BAD = {"loss": 0.0, "freezes": 0, "queue_ms": 5}, {"loss": 0.2}


class Bench:
    def __init__(self):
        self.now = 100.0
        self.q = quality.Quality(lambda: self.now)

    def run(self, seconds, report, viewer="a"):
        for _ in range(int(seconds / 2)):
            self.now += 2
            self.q.report(viewer, report)
        return self.q.bitrate(10_000_000)


def test_a_good_connection_gets_everything():
    assert Bench().run(60, GOOD) == 10_000_000


def test_a_bad_one_is_cut_at_once_and_only_as_far_as_the_floor():
    b = Bench()
    assert 6_000_000 < b.run(2, BAD) < 7_000_000
    assert b.run(120, BAD) == quality.FLOOR and b.q.reason == "weak connection"


def test_a_choked_link_is_met_in_one_step():
    b = Bench()
    b.now += 2
    b.q.report("a", {"loss": 0.7, "kbps": 3000}, sending=10_000_000)
    assert 1_500_000 < b.q.bitrate(10_000_000) < 2_400_000


def test_a_short_dropout_is_forgotten_within_a_minute():
    """Several cuts in a row used to mark the lowest level as the one that failed, and it stayed there."""
    b = Bench()
    b.run(10, BAD)
    assert b.run(56, GOOD) > 9_000_000


def test_a_viewer_who_is_reconnecting_is_not_a_viewer_who_left():
    b = Bench()
    b.run(2, BAD)
    b.now += 15
    assert b.q.bitrate(10_000_000) < 7_000_000


def test_it_comes_back_when_the_signal_does():
    b = Bench()
    b.run(10, BAD)
    assert b.run(180, GOOD) == 10_000_000 and b.q.reason == ""


def test_it_does_not_run_into_the_same_wall_every_few_seconds():
    """A link that takes 5 Mbit/s: most of the time has to be spent below that, not above."""
    b, over = Bench(), 0
    for _ in range(150):
        b.now += 2
        above = b.q.bitrate(10_000_000) > 5_000_000
        over += above
        b.q.report("a", BAD if above else GOOD)
    assert over < 20


def test_the_weakest_viewer_decides_and_leaves_no_trace_when_gone():
    b = Bench()
    for _ in range(10):
        b.now += 2
        b.q.report("strong", GOOD)
        b.q.report("weak", BAD)
    assert b.q.bitrate(10_000_000) < 3_000_000
    b.now += 60
    assert b.q.bitrate(10_000_000) == 10_000_000


def test_every_kind_of_trouble_counts_and_nonsense_does_not():
    assert all(quality.Quality.is_bad(r) for r in ({"loss": 0.05}, {"freezes": 1}, {"queue_ms": 400}))
    assert not any(quality.Quality.is_bad(r) for r in (GOOD, {}, {"loss": "x"}, {"loss": True}, {"loss": None}))


def test_after_a_long_bad_spell_the_first_good_seconds_show():
    b = Bench()
    b.q.bitrate(4_000_000)
    for _ in range(60):
        b.now += 2
        b.q.report("a", BAD)
    assert b.q.bitrate(4_000_000) == quality.FLOOR
    for _ in range(8):
        b.now += 2
        b.q.report("a", GOOD)
    assert b.q.bitrate(4_000_000) > 1.3 * quality.FLOOR


def test_a_good_connection_does_not_undo_what_the_processor_needed():
    b = Bench()
    b.q.too_slow()
    assert b.run(300, GOOD) < 7_000_000 and b.q.note() == "busy processor"
    b.q.too_slow()
    assert b.q.bitrate(10_000_000) == 4_500_000
    b.q.reset()
    assert b.q.bitrate(10_000_000) == 10_000_000
