"""A video that stopped halfway (e.g. the provider ran out of credit) continues without paying again for the
voiceover or the scenes already made."""

from pathlib import Path

import pytest

from middleman import costs, pipeline
from middleman import projects as prj
from middleman.db import init_db, session
from middleman.deliver import keyboards as kb
from middleman.deliver import messages as m
from middleman.generate import script as scr
from middleman.generate import voice as vo
from middleman.generate.video import base
from middleman.generate.video.base import SceneRequest, SceneResult, ScenesFailed, VideoProvider
from middleman.models import Playbook
from tests.conftest import make_tone, needs_ffmpeg

BROKE = "Your credit balance is too low to complete this request."


class Flaky(VideoProvider):
    """Makes `budget` clips, then fails every scene like an empty account."""

    name = "higgsfield"
    min_clip_s, max_clip_s = 3, 10

    def __init__(self, budget: int):
        self.budget, self.made = budget, []

    def estimate(self, req: SceneRequest) -> float:
        return 0.5

    def generate(self, req: SceneRequest, out_dir: Path) -> SceneResult:
        if len(self.made) >= self.budget:
            raise RuntimeError(BROKE)
        self.made.append(req.index)
        out_dir.mkdir(parents=True, exist_ok=True)
        clip = out_dir / f"scene_{req.index:02d}.mp4"
        clip.write_bytes(b"clip")
        return SceneResult(req.index, "", str(clip))


def _reqs(n: int, seconds: int = 5) -> list[SceneRequest]:
    return [SceneRequest(i, f"picture {i}", "push in", seconds, key=f"k{i}") for i in range(n)]


def test_finished_scenes_are_reused_and_only_the_rest_is_paid(tmp_path):
    init_db()
    p = Flaky(budget=3)
    with pytest.raises(ScenesFailed) as e:
        base.generate_scenes(p, _reqs(6), tmp_path, daily_budget_usd=100, parallel=1)
    assert (e.value.done, e.value.total) == (3, 6) and e.value.out_of_credit
    assert str(e.value) == f"scenes 4-6: {BROKE}"  # one line, not the same error six times
    paid = costs.spent_today()

    p.budget, p.made = 10, []
    got = base.generate_scenes(p, _reqs(6), tmp_path, daily_budget_usd=100, parallel=1)
    assert sorted(p.made) == [3, 4, 5] and [r.index for r in got] == list(range(6))
    assert costs.spent_today() - paid == pytest.approx(1.5)

    # a changed scene (here: a longer clip) is made again; the others are still reused
    p.made = []
    changed = _reqs(6)
    changed[1].duration_s = 8
    base.generate_scenes(p, changed, tmp_path, daily_budget_usd=100, parallel=1)
    assert p.made == [1]


def test_a_test_run_in_the_same_folder_is_never_mistaken_for_a_real_clip(tmp_path):
    init_db()
    real = Flaky(budget=10)
    base.generate_scenes(real, _reqs(2), tmp_path, daily_budget_usd=100, parallel=1)
    other = Flaky(budget=10)
    other.name = "stub"  # the free test provider overwrites the clip files
    base.generate_scenes(other, _reqs(2), tmp_path, daily_budget_usd=100, parallel=1)
    real.made = []
    base.generate_scenes(real, _reqs(2), tmp_path, daily_budget_usd=100, parallel=1)
    assert real.made == [0, 1]


def test_continue_message_and_button():
    e = ScenesFailed([(8, BROKE), (9, BROKE)], 8, 10)
    text = m.produce_failed(22, e)
    assert "stopped at 8/10" in text and "only pays for the 2 missing scenes" in text and "Top up" in text
    assert [b.callback_data for row in kb.continue_video(22, None).inline_keyboard for b in row] == ["d:22:real"]


@needs_ffmpeg
def test_produce_continues_with_the_saved_voice_and_clips(monkeypatch):
    init_db()
    with session() as s:
        s.add(Playbook(project_id=prj.active_project_id(), version=1, content={"rules": []}, markdown="# pb"))
        s.commit()
    script = scr.VideoScript(
        title="T", hook_line="Hook.", cover_text="C", format_name="f", caption="c", hashtags=[], suggested_sound="",
        rules_applied=[], scenes=[scr.Scene(voiceover=f"Scene {i}.", visual_prompt=f"desk {i}", motion_prompt="push",
                                            on_screen_text="") for i in range(4)])
    monkeypatch.setattr(scr, "write_script", lambda *a, **k: script)
    monkeypatch.setattr(scr, "fix_craft", lambda sc, *a, **k: sc)
    gen_id = pipeline.generate_video(review=True).id
    voiced = []

    def fake_voice(texts, voice_id, out_path, generation_id=None, model_id=None):
        voiced.append(texts)
        make_tone(out_path, 4.0)
        words = [{"text": t, "start": 0.2 + k, "end": 0.6 + k, "scene": k} for k, t in enumerate(texts)]
        return vo.VoiceResult(str(out_path), 4.0, words, vo.scene_times(words, len(texts), 4.0))

    monkeypatch.setattr(vo, "synthesize", fake_voice)
    flaky = Flaky(budget=2)
    from middleman.generate import video as video_pkg
    from middleman.generate.video.stub import StubProvider

    def make_clip(req, out_dir):  # a real, playable clip so the video can be assembled
        if len(flaky.made) >= flaky.budget:
            raise RuntimeError(BROKE)
        flaky.made.append(req.index)
        return StubProvider().generate(req, out_dir)

    flaky.generate = make_clip  # type: ignore[method-assign]
    monkeypatch.setattr(video_pkg, "get_provider", lambda name, settings: flaky)

    with pytest.raises(ScenesFailed):
        pipeline.produce(gen_id, picture_source="ai")
    assert pipeline.get_generation(gen_id).status == "failed" and len(voiced) == 1

    flaky.budget, flaky.made = 10, []
    notes = []
    done = pipeline.produce(gen_id, notify=notes.append, picture_source="ai")
    assert done.status == "ready" and len(voiced) == 1  # the voiceover was not recorded (or paid) again
    assert sorted(flaky.made) == [2, 3] and any("2 already made, reused" in n for n in notes)
