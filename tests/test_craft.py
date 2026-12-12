"""Script craft: word counting, beat plans, the review that runs before voice/video are paid for, the measured
speaking pace, and how the pipeline uses them."""

from middleman import llm, pipeline
from middleman import projects as prj
from middleman.db import init_db, session
from middleman.generate import craft
from middleman.generate import script as scr
from middleman.models import Generation, Playbook


def _script(texts: list[str], hook: str | None = None, beats: list[str] | None = None,
            question: str = "Why?") -> scr.VideoScript:
    beats = beats or craft.beat_plan(len(texts))
    return scr.VideoScript(
        title="T", hook_line=hook if hook is not None else texts[0].split(".")[0] + ".", question=question,
        cover_text="C", format_name="f",
        scenes=[scr.Scene(beat=b, voiceover=t, visual_prompt="desk", motion_prompt="push", on_screen_text="")
                for t, b in zip(texts, beats)],
        caption="c", hashtags=[], suggested_sound="", rules_applied=[])


def _words(n: int, start: str = "word") -> str:
    return " ".join([start] + ["word"] * (n - 1)) + "."


def test_count_words_and_seconds():
    assert craft.count_words("In 1954, the jet is banned.") == 7  # a year is said as two words
    assert craft.count_words("Жаңы сөз, Бишкек!") == 3  # Kyrgyz/Russian letters count as words
    assert craft.pauses("And then... crack… done") == 2
    assert craft.seconds("one two three four", wpm=120) == 2.0
    assert craft.seconds("one two... three four", wpm=120) == 2.25


def test_beat_plan():
    assert craft.beat_plan(4) == ["hook", "build", "explain", "payoff"]
    assert craft.beat_plan(5) == ["hook", "build", "build", "explain", "payoff"]
    assert craft.beat_plan(7) == ["hook", "build", "build", "explain", "explain", "payoff", "payoff"]


def test_review_passes_a_script_on_budget():
    # 160 words a minute, 30 s: about 80 words; hook line at most 11 words; a 10 s clip holds 26 words.
    texts = ["Every morning this bakery bins its bread. The owner bakes it anyway... why?", _words(16),
             _words(16), _words(17), _words(16)]
    r = craft.review(_script(texts), wpm=160, target_s=30, max_clip_s=10)
    assert r.problems == [] and r.words == 78 and 29 <= r.seconds <= 31 and r.pauses == 1


def test_review_flags_what_needs_a_rewrite():
    texts = ["Did you know that " + _words(30), _words(25), _words(25), _words(25)]
    r = craft.review(_script(texts, hook=texts[0][:-1]), wpm=160, target_s=30, max_clip_s=10)
    text = " | ".join(r.problems)
    assert "the target is 30 s" in text and "cut about" in text
    assert "hook_line is 34 words" in text and 'scene 1 says "did you know"' in text
    assert "scene 1 runs about 13 s" in text
    assert r.hook_problems and all(p in r.problems for p in r.hook_problems)

    short = craft.review(_script(["Hook here.", "Two words."], beats=["hook", "payoff"], question=""),
                         wpm=160, target_s=30, max_clip_s=10)
    assert any("add about" in p for p in short.problems)
    assert "no question planted by the hook" in short.notes


def test_review_needs_scene_one_to_start_with_the_hook():
    texts = ["Something else entirely opens this video today.", _words(25), _words(25), _words(25)]
    r = craft.review(_script(texts, hook="Your phone already knows when you will quit."), wpm=160, target_s=30,
                     max_clip_s=10)
    assert "scene 1's voiceover must start with hook_line" in r.problems


def test_speaking_pace_is_measured_per_voice_then_language():
    init_db()
    assert pipeline.speaking_pace("ru_m", "ru") == 140.0  # nothing voiced yet: the starting value
    assert pipeline.speaking_pace(None, "en") == 160.0
    pid = prj.active_project_id()
    text = " ".join(["слово"] * 30)  # 30 words in 15 s of speech = 120 words a minute
    words = [{"text": "слово", "start": 0.5 + k * 0.5, "end": 0.5 + k * 0.5 + 0.4, "scene": 0} for k in range(29)]
    words.append({"text": "слово", "start": 15.0, "end": 15.5, "scene": 0})
    with session() as s:
        for _ in range(3):
            s.add(Generation(project_id=pid, voice_key="ru_m", status="ready",
                             script={"language": "ru", "scenes": [{"voiceover": text}]}, voice={"words": words}))
        s.commit()
    assert pipeline.speaking_pace("ru_m", "ru") == 120.0
    assert pipeline.speaking_pace("ru_f", "ru") == 120.0  # another Russian voice: same language until measured
    assert pipeline.speaking_pace("ky", "ky") == 140.0


def test_write_script_prompt_carries_the_craft_and_the_budget(monkeypatch):
    seen = {}

    def fake_structured(*, system, content, output_model, **k):
        seen.update(system=system, content=content)
        return _script([_words(10)] * 4)

    monkeypatch.setattr(llm, "structured", fake_structured)
    scr.write_script({"rules": []}, prj.Brand(name="Acme", language="ru"), wpm=120, target_s=30)
    assert "One question, answered late" in seen["system"] and "Safe to publish" in seen["system"]
    assert "about 60 spoken words in Russian" in seen["content"]
    assert "hook_line (the first sentence) at most 8 words" in seen["content"]
    assert "4: hook, build, explain, payoff" in seen["content"]


def _with_playbook():
    init_db()
    with session() as s:
        s.add(Playbook(project_id=prj.active_project_id(), version=1, content={"rules": []}, markdown="# pb"))
        s.commit()


def test_pipeline_rewrites_a_draft_that_breaks_the_craft_once(monkeypatch):
    _with_playbook()
    long = _script(["Way too long. " + _words(40)] + [_words(25)] * 4, hook="Way too long.")
    good = _script(["Every morning this bakery bins its bread.", _words(19), _words(20), _words(20), _words(20)])
    monkeypatch.setattr(scr, "write_script", lambda *a, **k: long)
    asked = []
    monkeypatch.setattr(scr, "fix_craft", lambda sc, pb_, brand, problems, **k: asked.append((problems, k)) or good)
    notes = []
    draft = pipeline.generate_video(review=True, notify=notes.append)
    assert len(asked) == 1 and any("cut about" in p for p in asked[0][0])
    assert asked[0][1]["target_s"] == 30 and asked[0][1]["wpm"] == 160
    assert draft.script["hook_line"] == "Every morning this bakery bins its bread."
    assert draft.script["craft"]["problems"] == [] and draft.script["target_s"] == 30
    assert draft.script["language"] == "en" and any("Tightening the script" in n for n in notes)


def test_pipeline_keeps_the_first_draft_when_the_rewrite_is_no_better(monkeypatch):
    _with_playbook()
    long = _script(["Way too long. " + _words(40)] + [_words(25)] * 4, hook="Way too long.")
    monkeypatch.setattr(scr, "write_script", lambda *a, **k: long)
    monkeypatch.setattr(scr, "fix_craft", lambda sc, *a, **k: sc)
    draft = pipeline.generate_video(review=True)
    assert draft.status == "draft" and draft.script["hook_line"] == "Way too long."
    assert draft.script["craft"]["problems"]  # shown in the preview, the video is not blocked
