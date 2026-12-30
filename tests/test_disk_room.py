"""The gaze recording and the video recording leave room on the disk."""
import collections
import sys
from pathlib import Path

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
        ticks = iter(range(7))
        monkeypatch.setattr(vs.shutil, "disk_usage", lambda d: usage(100, 0, free))
        monkeypatch.setattr(vs.time, "sleep", lambda s: next(ticks, None) is None and (_ for _ in ()).throw(Done))
        try:
            vs.watchdog(cfg, Enc(), None)
        except Done:
            pass
        return "restart" in did

    assert not run(vs.KEEP_FREE + 1) and cfg.record_dir()
    assert run(vs.KEEP_FREE - 1) and not cfg.record_dir()
    assert len(list(tmp_path.glob("rec-*.mp4"))) == 3
