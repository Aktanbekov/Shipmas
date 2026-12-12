import pytest

from middleman.analyze.timeline import build_timeline
from middleman.analyze.vision import frame_times
from tests.conftest import make_test_video, needs_ffmpeg

pytestmark = needs_ffmpeg


def test_cuts_motion_audio_and_speech(tmp_path):
    video = make_test_video(tmp_path / "v.mp4", ["color=c=red", "testsrc2", "color=c=blue"], seconds=2.0)
    words = [{"text": "hey", "start": 0.4, "end": 0.6}, {"text": "you", "start": 0.7, "end": 1.0}]
    tl = build_timeline(video, words)
    s = tl["summary"]

    assert tl["cuts"] == pytest.approx([2.0, 4.0], abs=1 / 30 + 1e-6)
    assert s["n_cuts"] == 2 and s["first_cut_s"] == pytest.approx(2.0, abs=0.04)
    assert s["duration_s"] == pytest.approx(6.0, abs=0.05)
    # motion only in the moving testsrc2 segment
    motion = {p["t"]: p["motion"] for p in tl["per_second"]}
    assert motion[0] == 0 and motion[5] == 0
    assert motion[2] > 0.05
    assert s["speech_start_s"] == 0.4 and s["has_speech"] is True
    assert s["loudness_mean_db"] is not None and s["loudness_mean_db"] > -40
    assert len(tl["per_second"]) == 6


def test_video_without_audio(tmp_path):
    video = make_test_video(tmp_path / "v.mp4", ["testsrc2"], seconds=2.0, with_audio=False)
    tl = build_timeline(video)
    assert tl["summary"]["loudness_mean_db"] is None
    assert tl["summary"]["has_speech"] is False
    assert tl["cuts"] == []


def test_frame_times_dense_in_hook():
    ts = frame_times(30.0, 8)
    assert len(ts) == 8 and ts[0] == 0.0
    assert sum(1 for t in ts if t < 3) >= 4
    assert max(ts) < 30
    assert frame_times(2.0, 8) == [0.0, 0.5, 1.0, 1.8]
