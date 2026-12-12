"""Find top videos -> the user picks one -> remake it (no playbook needed)."""

import shutil
from datetime import timedelta
from pathlib import Path

import pytest
from sqlmodel import select

from middleman import pipeline
from middleman.analyze.vision import VisionLabels
from middleman.config import Settings
from middleman.db import init_db, session
from middleman.deliver import keyboards as kb
from middleman.deliver import messages as m
from middleman.generate import script as scr
from middleman.generate import voice as vo
from middleman.ingest import instagram
from middleman.ingest.apify import ScrapedPost
from middleman.models import Account, Generation, Post, utcnow
from tests.conftest import make_test_video, make_tone, needs_ffmpeg


def test_parse_video_url():
    assert pipeline.parse_video_url("https://www.instagram.com/reel/DAbc_12-x/?igsh=1") == ("instagram", "DAbc_12-x")
    assert pipeline.parse_video_url("look: https://instagram.com/azim_ace/p/Cx9/") == ("instagram", "Cx9")
    assert pipeline.parse_video_url("https://www.tiktok.com/@some.one/video/7534061113365859586") == (
        "tiktok", "7534061113365859586")
    assert pipeline.parse_video_url("https://www.instagram.com/azim_ace/") is None  # a profile, not a video
    assert pipeline.parse_video_url("https://www.tiktok.com/@some.one") is None


def _post(acc_id, pid, tier, rank, **kw):
    with session() as s:
        p = Post(account_id=acc_id, platform="instagram", platform_post_id=pid, url=f"https://www.instagram.com/reel/{pid}/",
                 tier=tier, rank_score=rank, outlier_score=kw.pop("reach", 3.0), views=kw.pop("views", 5000),
                 posted_at=utcnow() - timedelta(days=10), **kw)
        s.add(p)
        s.commit()
        return p.id


def test_pick_list_keeps_every_competitor_and_ranks():
    init_db()
    big = pipeline.add_account("instagram", "big")
    small = pipeline.add_account("instagram", "small")
    for i in range(8):
        _post(big.id, f"b{i}", "outlier", 5 - i * 0.1)
    _post(small.id, "s0", "strong", 0.5)
    _post(small.id, "s1", "strong", 0.4)
    _post(small.id, "s2", "normal", 0.0)  # not a winner: never listed
    picks = pipeline.pick_list([big.id, small.id], n=6)
    ids = [p["url"].split("/")[-2] for p in picks]
    assert ids == ["b0", "b1", "b2", "b3", "s0", "s1"]  # best first; the small account's top 2 always make it
    text = m.pick_list_text([{"handle": "big", "median_views": 1000, "tiers": {"outlier": 8}}], picks)
    assert "<b>1.</b> 🔥 3.0× views" in text and "@small" in text and "paste any" in text
    markup = kb.pick_list([p["post_id"] for p in picks])
    buttons = [b for row in markup.inline_keyboard for b in row]
    assert [b.text for b in buttons] == [f"🎬 {i}" for i in range(1, 7)]
    assert buttons[0].callback_data == f"rm:pick:{picks[0]['post_id']}"
    assert "No standout videos" in m.pick_list_text([], [])


def test_scan_and_remake_estimates():
    s = Settings()
    plan = [{"handle": "a", "platform": "instagram", "scan": "new", "analyzed": 0},
            {"handle": "b", "platform": "instagram", "scan": "reuse", "analyzed": 3}]
    assert m.estimate_scan_usd(plan, s) == pytest.approx(100 * s.ingest.apify_usd_per_item_estimate)
    fresh = m.estimate_remake_usd(s, analyzed=False)
    assert m.estimate_remake_usd(s, analyzed=True) < fresh < m.estimate_video_usd(s) + 0.1
    assert m.estimate_remake_usd(s, analyzed=True, dry=True) == m.SCRIPT_VOICE_USD
    text = m.analyze_confirm_text(plan, s, 0.0)
    assert "Nothing is made until you pick" in text and "♻️" in text


def test_import_pasted_link(monkeypatch):
    init_db()
    url = "https://www.instagram.com/reel/XYZ1/"
    monkeypatch.setattr(instagram, "scrape_posts", lambda urls: [ScrapedPost(
        "instagram", "XYZ1", "stranger", url, caption="hi", views=900, video_url="https://cdn/x.mp4")])
    assert pipeline.find_post_by_url(url) is None
    post = pipeline.import_post(url)
    assert pipeline.find_post_by_url(url + "?igsh=abc").id == post.id
    with session() as s:
        acc = s.get(Account, post.account_id)
        assert acc.handle == "stranger" and acc.active is False  # stored, but not added as a competitor
    assert pipeline.list_accounts() == []


def _labels() -> VisionLabels:
    return VisionLabels(
        hook_type="question", hook_description="asks how long it takes", format="talking_head", has_on_screen_text=True,
        on_screen_hook_text="How long?", open_loop=True, payoff_time_s=6.0, cta_type="comment",
        emotional_angle="curiosity", visual_style="desk, daylight", topic="visa timing", why_it_might_work="fast answer",
        identifying_details=["Azim Consulting", "+996 555 123 456"],
    )


@needs_ffmpeg
def test_remake_without_playbook(tmp_path, monkeypatch):
    init_db()
    acc = pipeline.add_account("instagram", "azim_ace")
    pid = _post(acc.id, "R1", "outlier", 2.0, comments_sample=[{"text": "how much?", "likes": 3}])
    sample = make_test_video(tmp_path / "sample.mp4", ["color=c=red", "testsrc2"], seconds=1.0)

    def fake_download(video_url, page_url, dest: Path):
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(sample, dest)
        return dest

    monkeypatch.setattr("middleman.ingest.download.download_video", fake_download)
    monkeypatch.setattr("middleman.analyze.transcribe.transcribe", lambda p: (
        "Azim Consulting here: how long does a visa take?",
        [{"text": w, "start": i * 0.4, "end": i * 0.4 + 0.3} for i, w in enumerate("how long does a visa take".split())]))
    monkeypatch.setattr("middleman.analyze.vision.label_video", lambda path, **kw: _labels())
    seen = {}

    def fake_remake(source, brand, **kw):
        seen.update(source=source, terms=kw.get("avoid_terms"))
        return scr.VideoScript(
            title="Our take", hook_line="How long does a visa take?", cover_text="Visa timing", format_name="talking head Q&A",
            scenes=[scr.Scene(voiceover=f"Scene {i} words.", visual_prompt="desk", motion_prompt="push in",
                              on_screen_text="") for i in range(3)],
            caption="c", hashtags=["visa"], suggested_sound="voiceover only", rules_applied=["question hook"])

    monkeypatch.setattr(scr, "remake_script", fake_remake)
    monkeypatch.setattr(scr, "rewrite_hook", lambda script, *a, **k: script.model_copy(update={"hook_line": "New?"}))

    def fake_voice(texts, voice_id, out_path, generation_id=None, model_id=None):
        make_tone(out_path, 3.0)
        words = [{"text": t, "start": 0.2 + k, "end": 0.6 + k, "scene": k} for k, t in enumerate(texts)]
        return vo.VoiceResult(str(out_path), 3.3, words, vo.scene_times(words, len(texts), 3.3))

    monkeypatch.setattr(vo, "synthesize", fake_voice)

    assert pipeline.latest_playbook() is None
    gen = pipeline.remake(pid, dry_run=True)
    assert gen.status == "ready" and gen.mode == "remake" and gen.source_post_id == pid and gen.playbook_id is None
    assert gen.script["remake_of"] == "https://www.instagram.com/reel/R1/"
    src = seen["source"]
    assert "[competitor]" in src["transcript"] and "Azim Consulting" not in str(src)  # names redacted before writing
    assert src["labels"]["hook_type"] == "question" and "identifying_details" not in src["labels"]
    assert src["top_comments"] == ["how much?"] and src["speech_by_time"][0].startswith("[0.0s] how long")
    assert "Azim Consulting" in seen["terms"] and "azim_ace" in seen["terms"]

    # follow-ups on a remake work without a playbook too
    regen = pipeline.generate_video(mode="regen_video", parent_id=gen.id, dry_run=True)
    hook = pipeline.generate_video(mode="new_hook", parent_id=gen.id, dry_run=True)
    assert regen.source_post_id == pid and hook.script["hook_line"] == "New?"
    assert "Remake of" in m.generation_details(hook) and "Kept from the original" in m.generation_details(hook)
    # the original was analyzed once; a second remake does not study it again
    with session() as s:
        assert s.get(Post, pid).analysis_status == "done"
        assert len(list(s.exec(select(Generation)))) == 3


def test_parse_scene_edits():
    assert pipeline.parse_scene_edits("2: новые слова\n3) другие") == {2: "новые слова", 3: "другие"}
    assert pipeline.parse_scene_edits("make the hook shorter") == {}
    assert pipeline.parse_scene_edits("2: new words\nand also shorter") == {}  # mixed: let Claude handle it


@needs_ffmpeg
def test_review_edit_then_make(monkeypatch):
    from middleman import projects as prj
    from middleman.models import Playbook

    init_db()
    with session() as s:
        s.add(Playbook(project_id=prj.active_project_id(), version=1, content={"rules": []}, markdown="# pb"))
        s.commit()

    def script(hook="Why is nobody talking about this?"):
        return scr.VideoScript(
            title="T", hook_line=hook, cover_text="Cover", format_name="Q&A",
            scenes=[scr.Scene(voiceover=f"Scene {i} words.", visual_prompt="desk", motion_prompt="push in",
                              on_screen_text="Hook!" if i == 0 else "") for i in range(3)],
            caption="Caption", hashtags=["visa"], suggested_sound="voiceover only", rules_applied=["r"])

    monkeypatch.setattr(scr, "write_script", lambda *a, **k: script())
    asked = []
    monkeypatch.setattr(scr, "revise_script", lambda sc, brand, request, **k: asked.append(request) or sc.model_copy(
        update={"hook_line": "Shorter?", "scenes": [sc.scenes[0].model_copy(update={"voiceover": "Shorter? Yes."}),
                                                     *sc.scenes[1:]]}))
    voiced = []

    def fake_voice(texts, voice_id, out_path, generation_id=None, model_id=None):
        voiced.append(texts)
        make_tone(out_path, 3.0)
        words = [{"text": t, "start": 0.2 + k, "end": 0.6 + k, "scene": k} for k, t in enumerate(texts)]
        return vo.VoiceResult(str(out_path), 3.3, words, vo.scene_times(words, len(texts), 3.3))

    monkeypatch.setattr(vo, "synthesize", fake_voice)

    draft = pipeline.generate_video(review=True)
    assert draft.status == "draft" and not voiced and draft.video_path is None  # nothing spent beyond the script
    preview = m.script_preview(draft, Settings())
    assert "🗣 Scene 0 words." in preview and "🔤 Hook!" in preview and "2: new words" in preview
    assert "about 3 s" in preview and "the target is 30 s" in preview  # craft numbers from the measured pace
    assert [b.callback_data for row in kb.draft(draft.id, Settings()).inline_keyboard for b in row] == [
        f"d:{draft.id}:real", f"d:{draft.id}:dry", f"d:{draft.id}:edit", f"d:{draft.id}:voice", f"d:{draft.id}:style",
        f"d:{draft.id}:people", f"d:{draft.id}:fresh", f"d:{draft.id}:drop"]

    same = pipeline.edit_script(draft.id, "2: Совсем другие слова.")
    assert same.id == draft.id and same.script["scenes"][1]["voiceover"] == "Совсем другие слова." and not asked
    with pytest.raises(ValueError, match="no scene 9"):
        pipeline.edit_script(draft.id, "9: nope")
    edited = pipeline.edit_script(draft.id, "make the hook shorter")
    assert asked == ["make the hook shorter"] and edited.script["hook_line"] == "Shorter?"

    video = pipeline.produce(draft.id, dry_run=True)
    assert video.status == "ready" and video.provider == "stub"
    assert voiced == [["Shorter? Yes.", "Совсем другие слова.", "Scene 2 words."]]
    with pytest.raises(ValueError, match="not waiting"):
        pipeline.produce(draft.id)

    # editing a finished video makes a new draft; the finished one stays as it was
    new = pipeline.edit_script(video.id, "1: Другой хук.")
    assert new.id != video.id and new.parent_id == video.id and new.status == "draft" and new.mode == "edit"
    assert new.script["hook_line"] == "Другой хук." and pipeline.get_generation(video.id).script["hook_line"] == "Shorter?"


@needs_ffmpeg
def test_voice_choice_language_and_switch(monkeypatch):
    from middleman import projects as prj
    from middleman.models import Playbook

    init_db()
    with session() as s:
        s.add(Playbook(project_id=prj.active_project_id(), version=1, content={"rules": []}, markdown="# pb"))
        s.commit()
    langs = []

    def fake_write(playbook, brand, **k):
        langs.append(brand.language)
        return scr.VideoScript(
            title="T", hook_line="Привет.", cover_text="C", format_name="f",
            scenes=[scr.Scene(voiceover="Привет.", visual_prompt="desk", motion_prompt="push", on_screen_text="")],
            caption="c", hashtags=[], suggested_sound="", rules_applied=[])

    monkeypatch.setattr(scr, "write_script", fake_write)
    monkeypatch.setattr(scr, "fix_craft", lambda sc, *a, **k: sc)  # this one-line script is too short on purpose
    edits = []
    monkeypatch.setattr(scr, "revise_script", lambda sc, brand, request, **k: edits.append((brand.language, request)) or
                        sc.model_copy(update={"scenes": [sc.scenes[0].model_copy(update={"voiceover": "Салам."})]}))
    voiced = []

    def fake_voice(texts, voice_id, out_path, generation_id=None, model_id=None):
        voiced.append((voice_id, model_id))
        make_tone(out_path, 1.5)
        words = [{"text": t, "start": 0.2, "end": 0.6, "scene": k} for k, t in enumerate(texts)]
        return vo.VoiceResult(str(out_path), 1.8, words, vo.scene_times(words, len(texts), 1.8))

    monkeypatch.setattr(vo, "synthesize", fake_voice)

    s = Settings()
    assert [b.callback_data for row in kb.video_confirm(1, s).inline_keyboard for b in row][:3] == [
        "v:go:1:ru_m:a", "v:go:1:ru_f:a", "v:go:1:ky:a"]
    draft = pipeline.generate_video(review=True, voice_key="ru_f")
    assert draft.voice_key == "ru_f" and langs == ["ru"] and "🇷🇺 Russian · female" in m.script_preview(draft, s)

    same_lang = pipeline.set_voice(draft.id, "ru_m")
    assert same_lang.voice_key == "ru_m" and not edits  # same language: no rewrite
    ky = pipeline.set_voice(draft.id, "ky")
    assert ky.voice_key == "ky" and edits[0][0] == "ky" and "Kyrgyz" in edits[0][1]
    assert ky.script["scenes"][0]["voiceover"] == "Салам."

    pipeline.produce(draft.id, dry_run=True)
    assert voiced == [("Bh9UAT9q8DXHyT4conoC", "eleven_v3")]
    # follow-ups keep the voice
    child = pipeline.edit_script(draft.id, "1: Жаңы сөз.")
    assert child.voice_key == "ky"


@needs_ffmpeg
def test_style_and_people_reach_every_picture(monkeypatch):
    from middleman import projects as prj
    from middleman.generate.video import stub
    from middleman.models import Playbook

    init_db()
    pid = prj.active_project_id()
    with session() as s:
        s.add(Playbook(project_id=pid, version=1, content={"rules": []}, markdown="# pb"))
        s.commit()
    looks = []
    monkeypatch.setattr(scr, "write_script", lambda pb, brand, **k: looks.append(brand.visual_style) or scr.VideoScript(
        title="T", hook_line="Hi.", cover_text="C", format_name="f",
        scenes=[scr.Scene(voiceover="Hi there.", visual_prompt="A student at a campus gate", motion_prompt="push in",
                          on_screen_text="")], caption="c", hashtags=[], suggested_sound="", rules_applied=[]))
    asked = []
    monkeypatch.setattr(scr, "revise_script", lambda sc, brand, request, **k: asked.append(request) or sc)

    def fake_voice(texts, voice_id, out_path, generation_id=None, model_id=None):
        make_tone(out_path, 1.5)
        words = [{"text": t, "start": 0.2, "end": 0.6, "scene": k} for k, t in enumerate(texts)]
        return vo.VoiceResult(str(out_path), 1.8, words, vo.scene_times(words, len(texts), 1.8))

    monkeypatch.setattr(vo, "synthesize", fake_voice)
    seen = []
    real_generate = stub.StubProvider.generate
    monkeypatch.setattr(stub.StubProvider, "generate", lambda self, req, out: seen.append(req) or real_generate(self, req, out))

    draft = pipeline.generate_video(review=True)
    assert draft.style_key == "realistic"
    flag = "Kyrgyz people; t-shirt with the Kyrgyz flag (red, yellow sun); white felt ak kalpak hat"
    pipeline.set_characters(pid, flag, draft.id)
    assert prj.get_brand(pid).characters == flag and "ak kalpak" in asked[-1]
    styled = pipeline.set_style(draft.id, "pixel")
    assert styled.style_key == "pixel" and "16-bit pixel art" in asked[-1]
    assert pipeline.last_style(pid) == "pixel"  # the next script starts in this style
    pipeline.produce(draft.id, dry_run=True)
    req = seen[0]
    assert req.image_prompt.startswith("16-bit pixel art") and "A student at a campus gate" in req.image_prompt
    assert "Any people shown: " + flag in req.image_prompt and req.image_endpoint == "z-image/turbo"
    assert req.image_args == {"aspect_ratio": "9:16", "resolution": "1k"} and "pixel art" in req.motion_prompt
    nxt = pipeline.generate_video(review=True)
    assert nxt.style_key == "pixel" and "16-bit pixel art" in looks[-1]  # the writer knows the look


def test_long_picture_prompts_are_fitted(monkeypatch):
    from middleman import llm

    long = "3D cartoon. " + "A student at the campus gate with a red Kyrgyz flag t-shirt, smiling. " * 20
    assert len(long) > 800
    monkeypatch.setattr(llm, "structured", lambda **k: scr.FittedPrompts(prompts=["short one", "short two"]))
    assert scr.condense_prompts([long, long], 800) == ["short one", "short two"]

    def boom(**k):
        raise RuntimeError("api down")

    monkeypatch.setattr(llm, "structured", boom)
    cut = scr.condense_prompts([long, "fine"], 800)
    assert len(cut[0]) <= 800 and cut[0].endswith(".") and cut[1] == "fine"
