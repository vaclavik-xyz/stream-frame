"""The gaze recording and the video recording leave room on the disk."""
import collections
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

import gaze  # noqa: E402
import streamframe as vs  # noqa: E402

SAMPLE = {k: 0.0 for k in ("t", "yaw", "pitch", "yaw_l", "pitch_l", "yaw_r", "pitch_r", "open_l", "open_r")}


def test_the_gaze_file_stays_below_its_limit(tmp_path):
    path = tmp_path / "gaze.csv"
    rec = gaze.GazeRecorder(str(path), flush_every=5, limit=20000)
    assert rec.start()
    for i in range(3000):
        rec.write({**SAMPLE, "yaw": i})
    rec.stop()
    old = tmp_path / "gaze.csv.old"
    assert path.stat().st_size + old.stat().st_size < 21000 and not rec.error
    lines = [x for f in (old, path) for x in f.read_text().splitlines() if x[:2] == "20"]
    yaws = [int(x.split(",")[2]) for x in lines]
    assert yaws == list(range(yaws[0], 3000)) and len(yaws) > 100                # the newest, without a gap
    assert path.read_text().startswith("t_wall,")


def test_without_a_limit_nothing_is_put_aside(tmp_path):
    rec = gaze.GazeRecorder(str(tmp_path / "gaze.csv"), flush_every=5)
    rec.start()
    for _ in range(500):
        rec.write(SAMPLE)
    rec.stop()
    assert [p.name for p in tmp_path.iterdir()] == ["gaze.csv"]


def test_a_full_disk_stops_the_recording_and_deletes_nothing(tmp_path, monkeypatch):
    for i in range(3):
        (tmp_path / f"rec-20260101-000000-00{i}.mp4").write_bytes(b"x" * 1000)
    cfg = vs.Config(record=str(tmp_path), hls_dir=str(tmp_path / "hls"), adapt=False)
    usage, did = collections.namedtuple("usage", "total used free"), []

    class Enc:
        _encoder_name = "hardware"

        def __getattr__(self, name):
            return lambda *a, **k: did.append(name) or name == "alive"

    class Done(BaseException):
        pass

    def run(free):
        ticks = iter(range(6))
        did.clear()
        monkeypatch.setattr(vs.shutil, "disk_usage", lambda d: usage(100, 0, free))
        monkeypatch.setattr(vs.time, "sleep", lambda s: next(ticks, None) is None and (_ for _ in ()).throw(Done))
        try:
            vs.watchdog(cfg, Enc(), None)
        except Done:
            pass
        return "restart" in did, cfg.disk_full

    records = lambda: any("rec-" in part for part in vs.Encoder(cfg, vs.FrameRing("/x")).mux_cmd(0, 0.0))  # noqa: E731
    assert run(vs.KEEP_FREE + 1) == (False, False) and records()
    assert run(vs.KEEP_FREE - 1) == (True, True) and not records()
    assert cfg.record_dir() == str(tmp_path)                       # so what is there can still be fetched
    assert run(vs.KEEP_FREE + 1) == (False, True)                  # not back and forth
    assert run(vs.KEEP_FREE * 2 + 1) == (True, False) and records()
    assert len(list(tmp_path.glob("rec-2026*.mp4"))) == 3


def test_no_limit_for_the_gaze_file_is_a_limit_too():
    assert vs.build_config(["--gaze-limit", "0"]).gaze_limit_bytes() == 0
    assert vs.build_config([]).gaze_limit_bytes() == 200 * 1024 ** 2
    with pytest.raises(ValueError):
        vs.build_config(["--gaze-limit", "much"])
