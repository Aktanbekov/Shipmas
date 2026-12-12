"""A completely new script in place of one the user didn't like, and choosing one of the playbook's formats."""

from middleman import pipeline
from middleman import projects as prj
from middleman.config import Settings
from middleman.db import init_db, session
from middleman.deliver import keyboards as kb
from middleman.generate import script as scr
from middleman.models import Playbook

FORMATS = [{"name": "Myth-bust voiceover with b-roll", "beats": []}, {"name": "Rating or ranking list", "beats": []}]


def _script(hook: str, question: str) -> scr.VideoScript:
    return scr.VideoScript(
        title=hook, hook_line=hook, question=question, cover_text="C", format_name="f", caption="c", hashtags=[],
        suggested_sound="", rules_applied=[],
        scenes=[scr.Scene(voiceover=f"{hook} Scene {i}.", visual_prompt="desk", motion_prompt="push", on_screen_text="")
                for i in range(3)])


def _setup(monkeypatch) -> list[str]:
    init_db()
    with session() as s:
        s.add(Playbook(project_id=prj.active_project_id(), version=1, content={"rules": [], "formats": FORMATS},
                       markdown="# pb"))
        s.commit()
    asked: list[str] = []
    scripts = iter([_script("Two days before the visa interview.", "Who do you practice with?"),
                    _script("Mom presses the calculator again.", "Where does a family on a budget start?")])

    def fake_write(playbook, brand, **k):
        asked.append(k.get("instructions", ""))
        return next(scripts)

    monkeypatch.setattr(scr, "write_script", fake_write)
    monkeypatch.setattr(scr, "fix_craft", lambda sc, *a, **k: sc)
    return asked


def test_new_script_replaces_the_draft_with_a_different_one(monkeypatch):
    asked = _setup(monkeypatch)
    first = pipeline.generate_video(review=True, voice_key="ky", format_name="Rating or ranking list")
    assert 'Use the playbook format "Rating or ranking list"' in asked[0]
    assert first.script["chosen_format"] == "Rating or ranking list"

    fresh = pipeline.generate_video(mode="fresh", parent_id=first.id, review=True)
    # the new script is told what to move away from, and keeps the format the user chose and the voice
    assert "completely different one" in asked[1] and "Who do you practice with?" in asked[1]
    assert "Two days before the visa interview." in asked[1] and "Rating or ranking list" in asked[1]
    assert fresh.status == "draft" and fresh.parent_id == first.id and fresh.voice_key == "ky"
    assert fresh.script["hook_line"] == "Mom presses the calculator again."
    assert pipeline.get_generation(first.id).status == "dropped"  # type: ignore[union-attr]


def test_unknown_format_is_ignored_and_formats_are_listed(monkeypatch):
    asked = _setup(monkeypatch)
    gen = pipeline.generate_video(review=True, format_name="Not in the playbook")
    assert asked == [""] and "chosen_format" not in gen.script
    assert pipeline.playbook_formats() == ["Myth-bust voiceover with b-roll", "Rating or ranking list"]


def test_format_and_new_script_buttons():
    data = [b.callback_data for row in kb.video_format(2, ["A", "B"]).inline_keyboard for b in row]
    assert data == ["v:f:2:a", "v:f:2:0", "v:f:2:1", "m:video", "x"]
    assert "v:go:2:ky:1" in [b.callback_data for row in kb.video_confirm(2, Settings(), "1").inline_keyboard for b in row]
    assert "g:7:fresh" in [b.callback_data for row in kb.generation(7).inline_keyboard for b in row]
    assert "g:7:fresh" in [b.callback_data for row in kb.after_decision(7, "✅ Approved").inline_keyboard for b in row]


def test_own_script_keeps_the_users_words(monkeypatch):
    from middleman import llm

    init_db()  # no playbook needed
    mine = "Two days before the interview. Erlan practices in the mirror. The mirror never asks back."
    seen = {}

    def fake_structured(*, system, content, output_model, **k):
        seen.update(system=system, content=content)
        return _script("Two days before the interview.", "Who asks back?")

    monkeypatch.setattr(llm, "structured", fake_structured)
    monkeypatch.setattr(scr, "fix_craft", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no rewrite")))
    gen = pipeline.generate_video(mode="own_script", user_text=mine, review=True, voice_key="ky")
    assert "keep the words as written" in seen["system"] and mine in seen["content"]
    assert gen.status == "draft" and gen.script["own"] == "script" and gen.script["user_text"] == mine
    assert gen.script["target_s"] >= 10  # measured from their script, not the usual target


def test_own_idea_is_written_into_a_script_and_kept_by_new_script(monkeypatch):
    asked = _setup(monkeypatch)
    idea = "Parents think studying abroad costs a fortune; show the community college route."
    gen = pipeline.generate_video(mode="own_idea", user_text=idea, review=True)
    assert "Build the script on the user's own idea" in asked[0] and idea in asked[0]
    assert gen.script["own"] == "idea"
    pipeline.generate_video(mode="fresh", parent_id=gen.id, review=True)
    assert idea in asked[1] and "completely different one" in asked[1]


def test_own_buttons():
    assert "o:start" in [b.callback_data for row in kb.video_count().inline_keyboard for b in row]
    assert "o:start" in [b.callback_data for row in kb.no_playbook(0).inline_keyboard for b in row]
    assert [b.callback_data for row in kb.own_kind().inline_keyboard for b in row][:2] == ["o:k:script", "o:k:idea"]
    assert "o:go:ky" in [b.callback_data for row in kb.own_voice(Settings()).inline_keyboard for b in row]


PLAN = """Story beats
1. School, graduation day (0–10s). Three friends on the school steps. Aibek: "I'm going to the USA."
2. Year 1, a split screen (10–25s). Bekzat gets his first salary.
5. Ending: make it about hope, not shame (65–80s). Final card: "Your 5 years start now."
What I'd change
* Don't make the third guy the loser."""


def test_story_plan_keeps_its_length_and_edits_keep_every_scene(monkeypatch):
    from middleman import llm

    init_db()
    assert scr.stated_length_s(PLAN) == 80.0 and scr.stated_length_s("no timings here") is None
    seen = {}
    long = _script("Five years later.", "Who chose right?")
    long.scenes = [scr.Scene(beat="build", voiceover=f"Moment {i}, words here.", visual_prompt="v", motion_prompt="m",
                             on_screen_text="") for i in range(12)]

    def fake_structured(*, system, content, output_model, purpose="", **k):
        seen[purpose] = content
        return long.model_copy(deep=True)

    monkeypatch.setattr(llm, "structured", fake_structured)
    gen = pipeline.generate_video(mode="own_script", user_text=PLAN, review=True, voice_key="ky")
    assert "The plan runs about 80 seconds" in seen["own script"] and "at most 18 scenes" in seen["own script"]
    assert gen.script["target_s"] == 80.0 and len(gen.script["scenes"]) == 12  # not cut to the usual 7

    edited = pipeline.edit_script(gen.id, "make the ending warmer")
    assert len(edited.script["scenes"]) == 12  # an edit never drops the story's scenes
    assert edited.script["own"] == "script" and edited.script["user_text"] == PLAN


def test_style_change_never_touches_scenes_or_words(monkeypatch):
    from middleman import llm

    init_db()
    story = _script("Five years later.", "Who chose right?")
    story.scenes = [scr.Scene(beat="build", voiceover=f"Moment {i}.", visual_prompt=f"cartoon {i}", motion_prompt="m",
                              on_screen_text="") for i in range(12)]
    calls = iter([story, None])

    def fake_structured(*, purpose="", **k):
        if purpose == "own script":
            return next(calls).model_copy(deep=True)
        # a careless rewrite: drops scenes and changes words
        cut = story.model_copy(deep=True)
        cut.scenes = [sc.model_copy(update={"visual_prompt": f"pixel {i}", "voiceover": "changed"})
                      for i, sc in enumerate(cut.scenes[:7])]
        return cut

    monkeypatch.setattr(llm, "structured", fake_structured)
    gen = pipeline.generate_video(mode="own_script", user_text=PLAN, review=True, voice_key="ky")
    styled = pipeline.set_style(gen.id, "pixel")
    scenes = styled.script["scenes"]
    assert len(scenes) == 12 and [s["voiceover"] for s in scenes] == [f"Moment {i}." for i in range(12)]
    assert scenes[0]["visual_prompt"] == "pixel 0" and scenes[11]["visual_prompt"] == "cartoon 11"
    assert styled.style_key == "pixel" and styled.script["own"] == "script"
