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


# --------------------------------------------------------------- the size of the picture follows too

STEPS = quality.ladder(1080, 60)


class Link:
    """A connection that carries `capacity`, seen the way the page reports it: once a second, with a round trip
    time that is measured only every third."""

    def __init__(self, capacity, wanted=16_000_000, steps=STEPS, hiccup_every=0, dropout_every=0, counted=1.0):
        self.counted, self.first_loss = counted, 1.5
        self.x264, self.sending = False, wanted
        self.storms, self.storm_until = False, 0.0
        self.dropout_every, self.trouble = dropout_every, 0
        self.now, self.capacity, self.wanted, self.steps, self.hiccup_every = 100.0, capacity, wanted, steps, hiccup_every
        self.q = quality.Quality(lambda: self.now)
        self.step, self.changes, self.log = steps[0], 0, []

    def run(self, seconds):
        for _ in range(int(seconds)):
            second = int(self.now) - 100
            self.now += 1
            rate = self.q.bitrate(self.wanted)
            if self.x264 and 0.75 < rate / self.sending < 1.33:
                rate = self.sending                      # it restarts for real changes only
            self.sending = rate
            dropout = self.dropout_every and second % self.dropout_every == self.dropout_every // 2
            hiccup = self.hiccup_every and second % self.hiccup_every < 3
            self.trouble += rate > self.capacity
            if self.storms and rate > self.capacity * self.first_loss:
                self.storm_until = self.now + 12
            if self.now < self.storm_until and rate < self.capacity:
                # What was lost is sent again and lost again: every other second nothing gets through at all
                report = {"loss": 0.9, "kbps": 0.78 * self.capacity / 1000} if second % 2 else {"loss": 0, "kbps": 0}
            elif dropout:
                report = {"loss": 0.6, "kbps": min(rate, self.capacity) * 0.4 / 1000}
            elif rate > self.capacity * self.first_loss:
                # a choked browser counts about half of what the link carries; seen with a real one, December 2026
                report = {"loss": 1 - self.capacity / rate, "kbps": self.capacity * self.counted / 1000}
            elif rate > self.capacity:
                report = {"queue_ms": 400}
            else:
                report = {"queue_ms": 300} if hiccup else GOOD
            self.q.report("a", report, sending=rate)
            step = self.q.step(self.wanted, self.steps)
            self.changes += step != self.step
            self.step = step
            self.log.append((step, self.q.bitrate(self.wanted)))
        return self.step


def test_the_ladder_starts_with_what_was_asked_for():
    assert quality.ladder(1080, 60) == [(1080, 60), (720, 60), (720, 30)]
    assert quality.ladder(720, 60) == [(720, 60), (720, 30)]
    assert quality.ladder(1080, 60, resizes=False) == [(1080, 60), (1080, 30)]
    assert quality.ladder(720, 24) == [(720, 24)]


def test_a_weak_link_gets_a_small_picture_within_seconds_and_keeps_it():
    """December 2026, a busy 2.4 GHz channel: it carried 3.3 Mbit/s and got 1080p60 at 1.5, a mosaic."""
    link = Link(3_300_000)
    assert link.run(15) == (720, 30)
    link.run(600)
    assert link.step == (720, 30) and link.changes <= 2
    settled = [rate for _, rate in link.log[60:]]
    assert sum(settled) / len(settled) > 2_300_000


def test_a_link_is_not_tried_beyond_its_limit_all_the_time():
    """Two cuts within twelve seconds counted as one trouble, so the wall stayed at the 16 Mbit/s that failed first and
    a link of 3.3 was overrun every eleven seconds: a freeze each time, for as long as somebody watched."""
    for capacity in (1_600_000, 3_300_000, 5_000_000, 8_000_000):
        link = Link(capacity)
        link.run(60)
        link.trouble = 0
        link.run(600)
        assert link.trouble <= 24, (capacity, link.trouble)
        settled = [rate for _, rate in link.log[60:]]
        assert sum(settled) / len(settled) > 0.7 * capacity


def test_a_dropout_does_not_cost_the_evening():
    link = Link(3_300_000, dropout_every=45)
    link.run(600)
    settled = [rate for _, rate in link.log[60:]]
    assert sum(settled) / len(settled) > 2_300_000
    link = Link(50_000_000, dropout_every=30)
    link.run(300)
    assert link.step == (1080, 60) and link.changes <= 2
    link = Link(50_000_000, hiccup_every=15, dropout_every=20)            # something every eight seconds
    link.run(900)
    assert sum(rate for _, rate in link.log) / len(link.log) > quality.CALM


def test_hiccups_of_the_wifi_are_not_answered_with_ever_less():
    link = Link(50_000_000, hiccup_every=12)
    link.run(600)
    assert min(rate for _, rate in link.log) >= quality.CALM * 0.99


def test_a_link_that_is_good_enough_keeps_the_large_picture_through_hiccups():
    """Each cut was given back at 15 % a time, slower than the next hiccup came: 11 Mbit/s ended at 720p30."""
    for capacity, wanted in ((11_000_000, 10_000_000), (50_000_000, 16_000_000), (50_000_000, 8_000_000),
                             (50_000_000, 4_000_000)):
        link = Link(capacity, wanted=wanted, hiccup_every=30)
        assert link.run(600) == (1080, 60) and link.changes == 0
        rates = [rate for _, rate in link.log]
        assert sum(rates) / len(rates) > 0.75 * wanted


def test_a_queue_that_lasts_makes_the_picture_smaller_soon():
    link = Link(6_000_000, wanted=8_000_000)
    link.run(20)
    link.capacity = 2_600_000                                # no packet lost, everything late
    assert link.run(12)[0] == 720


def test_a_queue_that_stays_does_go_below_what_a_hiccup_may():
    link = Link(1_600_000)
    link.run(60)
    assert min(rate for _, rate in link.log) < 1_600_000 and link.step == (720, 30)


def test_a_good_link_is_left_alone():
    link = Link(50_000_000)
    assert link.run(600) == (1080, 60) and link.changes == 0


def test_the_large_picture_comes_back_with_the_signal():
    link = Link(3_000_000)
    link.run(60)
    link.capacity = 50_000_000
    assert link.run(180) == (1080, 60)


def test_a_link_between_two_sizes_does_not_blink_all_the_time():
    for capacity in (3_500_000, 4_500_000, 6_000_000, 8_000_000, 9_500_000, 11_000_000):
        link = Link(capacity, hiccup_every=40)
        link.run(1200)
        assert link.changes <= 12, (capacity, link.changes)


def test_who_wants_a_large_picture_from_a_low_bitrate_gets_it():
    link = Link(50_000_000, wanted=4_000_000)
    assert link.run(60) == (1080, 60)
    link = Link(50_000_000, wanted=1_100_000, steps=quality.ladder(720, 60))
    assert link.run(60) == (720, 60)


def test_another_wish_does_not_change_what_the_connection_takes():
    """16M cut to 1M, then somebody chose 4M: the share stayed, which was far below the floor of the new wish and
    took most of a minute to climb back to it."""
    b = Bench()
    b.q.bitrate(16_000_000)
    for _ in range(3):
        b.now += 5
        b.q.report("a", BAD)
    before = b.q.bitrate(16_000_000)
    assert before < 5_000_000
    assert abs(b.q.bitrate(8_000_000) - before) < 10
    assert abs(b.q.bitrate(16_000_000) - before) < 20


def test_a_busy_processor_gets_a_lighter_picture_and_keeps_it():
    b, steps = Bench(), quality.ladder(720, 60)
    assert b.q.step(4_000_000, steps) == (720, 60)
    b.q.too_slow()
    for _ in range(300):
        b.now += 1
        b.q.report("a", GOOD)
        assert b.q.step(4_000_000, steps) == (720, 30)
    b.q.reset()
    assert b.q.step(4_000_000, steps) == (720, 60)


def test_every_overload_takes_a_step():
    b = Bench()
    for expected in ((1080, 60), (720, 60), (720, 30), (720, 30)):
        assert b.q.step(16_000_000, STEPS) == expected
        b.q.too_slow()


def overruns(link, seconds):
    link.trouble = 0
    link.run(seconds)
    return link.trouble


def test_a_link_that_gets_a_little_weaker_is_noticed():
    """What went well for minutes was taken for proven for good, and the trouble at it for a hiccup, every time."""
    for weaker in (15_000_000, 12_800_000, 11_500_000):
        link = Link(50_000_000)
        link.run(60)
        link.capacity = weaker
        assert overruns(link, 600) <= 40, weaker


def test_a_higher_wish_is_not_proven_by_the_lower_one():
    link = Link(12_000_000, wanted=4_000_000)
    link.run(60)
    link.wanted = 16_000_000
    assert overruns(link, 600) <= 40


def test_just_below_the_wish_is_tried_less_and_less_often_too():
    assert overruns(Link(15_400_000), 900) <= 40


def test_the_aftermath_of_a_choke_is_not_another_one():
    """Recorded with a real browser: for twelve seconds after too much was sent, resent packets fill the link. The
    seconds in which nothing arrived counted as good ones and the losses as a new limit, 1.8 Mbit/s on a link of 3.3."""
    link = Link(3_300_000, counted=0.75)
    link.first_loss = 1.03                              # a short queue: too much is lost, not late
    link.x264 = link.storms = True
    settled = [(link.run(1), link.sending)[1] for _ in range(660)][60:]
    assert sum(settled) / len(settled) > 2_100_000 and sum(rate > link.capacity for rate in settled) <= 8


def test_nothing_at_all_is_not_a_good_report():
    b = Bench()
    b.run(4, BAD)
    low = b.q.bitrate(10_000_000)
    for _ in range(20):
        b.now += 1
        b.q.report("a", {"loss": 0, "kbps": 0}, sending=low)
    assert b.q.bitrate(10_000_000) == low


def test_more_than_we_send_is_the_tail_of_what_we_sent():
    b = Bench()
    b.run(4, BAD)
    low = b.q.bitrate(10_000_000)
    for _ in range(12):
        b.now += 1
        b.q.report("a", {"loss": 0.9, "kbps": 1.5 * low / 1000}, sending=low)
    assert b.q.bitrate(10_000_000) == low


def test_one_hiccup_on_the_way_up_is_still_a_hiccup():
    link = Link(50_000_000, wanted=8_000_000, hiccup_every=12)
    assert link.run(900) == (1080, 60) and link.changes == 0


def test_old_trouble_is_forgotten_after_a_while_at_the_top():
    link = Link(3_300_000)
    link.run(200)
    link.capacity = 50_000_000
    link.run(600)
    assert link.q.bitrate(link.wanted) == link.wanted and link.q._wall is None
    link.hiccup_every = 1000                                   # one, now
    link.now = 100.0 + 1000 * int(link.now / 1000 + 1)
    link.run(20)
    assert link.q.bitrate(link.wanted) == link.wanted


def test_losses_without_a_cut_before_them_are_no_aftermath():
    b = Bench()
    for _ in range(4):
        b.now += 1
        b.q.report("a", {"loss": 0.2, "kbps": 15_000}, sending=10_000_000)
    assert b.q.bitrate(10_000_000) < 7_000_000
    for _ in range(40):                                        # nor does one last for ever
        b.now += 1
        b.q.report("a", {"loss": 0.2, "kbps": 15_000}, sending=b.q.bitrate(10_000_000))
    assert b.q.bitrate(10_000_000) < 4_000_000


def test_the_log_says_why():
    said, now = [], [100.0]
    q = quality.Quality(lambda: now[0], said.append)
    q.bitrate(10_000_000)
    q.report("a", {"loss": 0.3, "kbps": 5000, "queue_ms": 400}, sending=10_000_000)
    q.report("a", {"loss": 0.3, "kbps": 5000}, sending=3_000_000)                      # nothing changed, nothing said
    assert len(said) == 1
    assert "30 % lost, 400 ms late, 5.0 of 10.0 Mbit/s arrived; 10.0 -> 3.0 Mbit/s, too much" in said[0]


# ----- as the headset saw it: its server drops what does not fit, so the browser counts no loss, only freezes


class Headset(Link):
    """`stalls`: every so many seconds the Wi-Fi all but stops for five. `jerks`: the picture freezes, all arrived."""

    def __init__(self, capacity, stalls=0, jerks=0, **kw):
        super().__init__(capacity, **kw)
        self.stalls, self.jerks = stalls, jerks

    def run(self, seconds):
        for _ in range(int(seconds)):
            second = int(self.now) - 100
            self.now += 1
            rate = self.q.bitrate(self.wanted)
            self.trouble += rate > self.capacity
            if self.stalls and second % self.stalls >= self.stalls - 5:
                report = {"freezes": 1, "queue_ms": 900, "kbps": 0.08 * min(rate, self.capacity) / 1000}
            elif rate > self.capacity:
                report = {"freezes": 1, "queue_ms": 300, "kbps": self.capacity / 1000}
            elif self.jerks and second % self.jerks == 7:
                report = {"freezes": 1, "kbps": 1.02 * rate / 1000}
            else:
                report = {"kbps": rate / 1000}
            self.q.report("a", report, sending=rate)
            step = self.q.step(self.wanted, self.steps)
            self.changes += step != self.step
            self.step = step
            self.log.append((step, self.q.bitrate(self.wanted)))
        return self.step


def mean(link, start=60):
    rates = [rate for _, rate in link.log[start:]]
    return sum(rates) / len(rates)


def test_a_jerk_with_everything_delivered_is_not_answered():
    link = Headset(50_000_000, jerks=20)
    assert link.run(300) == (1080, 60) and mean(link, 0) == link.wanted


def test_a_stall_says_nothing_about_the_width():
    """30 December 2026: 17 Mbit/s went well for 40 s, then the Wi-Fi stopped for five. Three of those later the stream
    sat at 1.7 Mbit/s and the next try was five minutes away."""
    link = Headset(20_000_000, stalls=60)
    link.run(900)
    assert mean(link) > 8_000_000
    assert min(rate for _, rate in link.log) >= 0.99 * quality.CALM


def test_a_weak_link_that_only_freezes_is_met_too():
    for capacity in (1_600_000, 3_300_000, 6_000_000):
        link = Headset(capacity)
        link.run(25)
        assert link.log[-1][1] <= capacity * 1.2, capacity
        link.trouble = 0
        link.run(900)
        assert link.trouble <= 60 and mean(link) > 0.65 * capacity, (capacity, link.trouble, mean(link))


def test_a_stall_told_twice_is_still_a_stall():
    """The page also sends a bare {"freezes": 1} while packets come but no whole picture does."""
    b = Bench()
    b.q.bitrate(16_000_000)
    for _ in range(12):
        b.now += 1
        sending = b.q.bitrate(16_000_000)
        b.q.report("a", {"freezes": 1, "queue_ms": 900, "kbps": 0.05 * sending / 1000}, sending=sending)
        b.q.report("a", {"freezes": 1}, sending=sending)
    assert b.q._wall is None and b.q.bitrate(16_000_000) >= 0.99 * quality.CALM


def test_jerks_all_the_time_are_answered():
    b = Bench()
    b.q.bitrate(10_000_000)
    for second in range(60):
        b.now += 1
        sending = b.q.bitrate(10_000_000)
        b.q.report("a", {"kbps": 0.93 * sending / 1000, "freezes": second % 2}, sending=sending)
    assert b.q.bitrate(10_000_000) < 7_000_000


def test_what_counts_as_a_jerk():
    def told(viewers, reports, seconds):
        b = Bench()
        b.q.bitrate(10_000_000)
        for second in range(max(seconds) + 1):
            b.now += 1
            for viewer in viewers:
                b.q.report(viewer, reports if second in seconds else {"kbps": 10_000}, sending=10_000_000)
        return b.q.bitrate(10_000_000)
    assert told("a", {"queue_ms": 300, "kbps": 10_000}, (0, 1, 2, 8, 9, 10)) == 10_000_000      # two hiccups, late only
    assert told("ab", {"freezes": 1, "kbps": 10_000}, (0, 9)) == 10_000_000                      # twice each, not four
    assert told("a", {"freezes": 1, "kbps": 10_000}, (0, 3, 6, 9)) < 10_000_000


def test_a_bare_report_never_decides_beside_a_regular_one():
    for bare_first in (True, False):
        b = Bench()
        b.q.bitrate(16_000_000)
        for second in range(20):
            b.now += 1
            sending = b.q.bitrate(16_000_000)
            stalled = second > 8
            reports = [{"freezes": int(stalled), "kbps": (0.05 if stalled else 1.0) * sending / 1000}]
            if stalled:
                reports.insert(0 if bare_first else 1, {"freezes": 1})
            for report in reports:
                b.q.report("a", report, sending=sending)
        assert b.q._wall is None and quality.CALM * 0.99 <= b.q.bitrate(16_000_000) < 5_000_000


def test_a_picture_that_died_in_an_outage_is_not_all_delivered():
    b = Bench()
    b.q.bitrate(16_000_000)
    for second in range(12):
        b.now += 1
        b.q.report("a", {"kbps": 16_000 if second < 8 else 0}, sending=16_000_000)
    b.q.report("a", {"freezes": 1}, sending=16_000_000)
    assert b.q.bitrate(16_000_000) < 16_000_000 and b.q._wall is None


def test_a_freeze_told_beside_a_report_that_does_not_know_is_not_lost():
    for bare_first in (True, False):
        b = Bench()
        rates = [b.q.bitrate(16_000_000)]
        for _ in range(20):
            b.now += 1
            reports = [{"kbps": 0.5 * rates[-1] / 1000, "freezes": 0}, {"freezes": 1}]
            for report in reversed(reports) if bare_first else reports:
                b.q.report("a", report, sending=rates[-1])
            rates.append(b.q.bitrate(16_000_000))
        assert rates[-1] < 4_000_000 and rates == sorted(rates, reverse=True)


def test_a_freeze_of_our_own_restart_stays_forgiven():
    """The server takes the freeze out of such a report, which leaves an empty one."""
    b = Bench()
    b.q.bitrate(16_000_000)
    for _ in range(10):
        b.now += 1
        b.q.report("a", {"kbps": 8000, "freezes": 0}, sending=16_000_000)
        b.q.report("a", {}, sending=16_000_000)
    assert b.q.bitrate(16_000_000) == 16_000_000
