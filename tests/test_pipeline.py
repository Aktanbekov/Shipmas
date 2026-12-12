"""End-to-end pipeline tests with external services mocked; real CV, stats, ffmpeg and DB."""

import shutil
from datetime import timedelta
from pathlib import Path

import pytest
from sqlmodel import select

from middleman import pipeline
from middleman import projects as prj
from middleman.analyze import playbook as pb
from middleman.analyze.vision import VisionLabels
from middleman.db import init_db, session
from middleman.generate import script as scr
from middleman.generate import voice as vo
from middleman.ingest import tiktok
from middleman.ingest.apify import ScrapedPost
from middleman.media import probe
from middleman.models import Generation, Playbook, Post, PostAnalysis, utcnow
from tests.conftest import make_test_video, make_tone, needs_ffmpeg

pytestmark = needs_ffmpeg


def _labels(hook: str, details: list[str] | None = None) -> VisionLabels:
    return VisionLabels(
        hook_type=hook, hook_description="d", format="talking_head", has_on_screen_text=hook == "question",
        on_screen_hook_text="", open_loop=True, payoff_time_s=None, cta_type="follow",
        emotional_angle="curiosity", visual_style="bright", topic="t", why_it_might_work="w",
        identifying_details=details or [],
    )


def _playbook_content() -> pb.PlaybookContent:
    return pb.PlaybookContent(
        summary="Outliers open with a question.",
        rules=[pb.PlaybookRule(rule="Open with a question", category="hook", evidence="hook_type=question +1.0",
                               confidence="medium", how_to_apply="first line is a question")],
        hook_bank=["Why does nobody talk about this?"],
        formats=[pb.FormatTemplate(name="Q&A", when_to_use="always", beats=["0-2s question"], target_duration_s=20)],
        caption_patterns=["question + answer"], hashtag_strategy="3 niche tags", sounds_worth_using=[], caveats="small sample",
    )


def test_analyze_and_playbook(tmp_path, monkeypatch):
    init_db()
    pipeline.add_account("tiktok", "acme")
    old = utcnow() - timedelta(days=20)
    posts = [ScrapedPost("tiktok", f"n{i}", "acme", f"https://t/n{i}", caption="tip", views=1000 + i * 10,
                         posted_at=old, shares=5) for i in range(9)]
    posts += [ScrapedPost("tiktok", f"o{i}", "acme", f"https://t/o{i}", caption="why?", views=20000 + i, posted_at=old,
                          shares=900, comments=40) for i in range(3)]
    posts.append(ScrapedPost("tiktok", "fresh", "acme", "https://t/fresh", views=999999, posted_at=utcnow()))
    scans = []
    monkeypatch.setattr(tiktok, "scrape_profile", lambda handle, limit=None: scans.append(limit) or posts)
    commented = []

    def fake_comments(urls, n):
        commented.extend(urls)
        return {u: [{"text": "wait what", "likes": 5}] for u in urls}

    monkeypatch.setattr(tiktok, "scrape_comments", fake_comments)
    file_requests = []
    monkeypatch.setattr(tiktok, "fetch_video_files",
                        lambda urls: file_requests.extend(urls) or {"o0": "https://api.apify.com/v2/kv/o0.mp4"})

    sample = make_test_video(tmp_path / "sample.mp4", ["color=c=red", "testsrc2"], seconds=1.0)
    downloads = {}

    def fake_download(video_url, page_url, dest: Path):
        downloads[page_url] = video_url
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(sample, dest)
        return dest

    monkeypatch.setattr("middleman.ingest.download.download_video", fake_download)
    monkeypatch.setattr("middleman.analyze.transcribe.transcribe",
                        lambda p: ("hello there", [{"text": "hello", "start": 0.2, "end": 0.5}]))
    monkeypatch.setattr("middleman.analyze.vision.label_video",
                        lambda path, **kw: _labels("question", ["Acme Coffee", "App"]) if Path(path).stem.startswith("o")
                        else _labels("story"))
    seen = {}

    def fake_synth(stats, examples, terms=None):
        seen.update(stats=stats, examples=examples, terms=terms)
        return _playbook_content()

    monkeypatch.setattr(pb, "synthesize", fake_synth)

    msgs = []
    reports = pipeline.analyze_accounts(None, msgs.append, workers=2)
    assert scans == [100]  # first scan: posts_per_account
    t = reports[0]["tiers"]
    assert t["outlier"] == 4 and t["normal"] == 9  # the 1-day-old video already has ~950x usual views: viral now
    assert reports[0]["median_views"] == pytest.approx(1055)  # 12 mature posts: mean of 1050 and 1060

    picked_normals = {f"n{i}" for i in range(9)}
    with session() as s:
        done = list(s.exec(select(Post).where(Post.analysis_status == "done")))
        ids = {p.platform_post_id for p in done}
        # only the winners + the 5 most typical videos are downloaded and analyzed, not all 13
        assert {"o0", "o1", "o2", "fresh"} <= ids and len(ids & picked_normals) == 5 and len(ids) == 9
        assert all(p.media_path is None for p in done)  # competitor media deleted after analysis
        a = s.get(PostAnalysis, next(p.id for p in done if p.platform_post_id == "o0"))
        assert a.top_comments[0]["text"] == "wait what"
        assert a.features["n_cuts"] == 1 and a.vision["hook_type"] == "question"
    assert not list((tmp_path / "data" / "media").rglob("*.mp4"))
    assert len(file_requests) == 9  # TikTok video files fetched for the picked videos only
    assert downloads["https://t/o0"] == "https://api.apify.com/v2/kv/o0.mp4"
    assert set(commented) == {"https://t/o0", "https://t/o1", "https://t/o2"}  # "fresh" has no comments to fetch
    assert reports[0]["analyzed"] == 9 and reports[0]["top"][0]["kind"] == "viral"

    # idempotent: a second run analyzes nothing new
    assert pipeline.analyze_post(done[0].id) is False

    book = pipeline.build_playbook(None, msgs.append)
    assert book.version == 1 and "Open with a question" in book.markdown
    feats = {(f["feature"], f["value"]) for f in seen["stats"]["findings"]}
    assert ("hook_type", "question") in feats and ("share_rate", None) in feats
    assert seen["examples"][0]["rank"] >= seen["examples"][-1]["rank"]
    assert {e["kind"] for e in seen["examples"]} == {"viral"}
    assert "Acme Coffee" in seen["terms"] and "acme" in seen["terms"] and "App" not in seen["terms"]  # generic dropped

    # analyzing again the same day: the scan is reused, nothing new is analyzed, and the playbook is kept
    reports = pipeline.analyze_accounts(None, msgs.append, workers=2)
    assert scans == [100] and reports[0]["analyzed"] == 0 and len(file_requests) == 9
    assert any("reusing the scan" in m for m in msgs)
    assert pipeline.update_playbook(None, reports, msgs.append).version == 1
    assert pipeline.build_playbook().version == 2
    assert book.project_id == prj.active_project_id()


def _script(n=3) -> scr.VideoScript:
    return scr.VideoScript(
        title="Test video", hook_line="Stop scrolling.", cover_text="Nobody tells you this", format_name="Q&A",
        scenes=[scr.Scene(voiceover=f"Scene {i} words here.", visual_prompt=f"shot {i}", motion_prompt="push in",
                          on_screen_text="Hook!" if i == 0 else "") for i in range(n)],
        caption="Caption text", hashtags=["#ai", "tools"], suggested_sound="voiceover only", rules_applied=["Open with a question"],
    )


def test_generate_regenerate_and_new_hook(tmp_path, monkeypatch):
    init_db()
    with session() as s:
        s.add(Playbook(project_id=prj.active_project_id(), version=1, content=_playbook_content().model_dump(), markdown="# pb"))
        s.commit()

    voice_calls = []

    def fake_voice(texts, voice_id, out_path, generation_id=None, model_id=None):
        voice_calls.append(texts)
        make_tone(out_path, 4.2)
        words, t = [], 0.1
        for k, text in enumerate(texts):
            for w in text.split():
                words.append({"text": w, "start": round(t, 2), "end": round(t + 0.25, 2), "scene": k})
                t += 0.3
        total = 4.8
        return vo.VoiceResult(str(out_path), total, words, vo.scene_times(words, len(texts), total))

    monkeypatch.setattr(vo, "synthesize", fake_voice)
    monkeypatch.setattr(scr, "write_script", lambda *a, **k: _script())
    monkeypatch.setattr(scr, "rewrite_hook", lambda script, *a, **k: script.model_copy(update={"hook_line": "New hook?"}))

    gen = pipeline.generate_video(dry_run=True)
    assert gen.status == "ready" and gen.provider == "stub"
    info = probe(gen.video_path)
    assert (info.width, info.height, info.video_codec, info.has_audio) == (1080, 1920, "h264", True)
    assert info.duration == pytest.approx(4.8, abs=0.15)
    assert info.size_bytes < 48 * 1024 * 1024
    assert Path(gen.cover_path).exists() and Path(gen.cover_path).with_name("thumb.jpg").exists()
    assert gen.script["hashtags"] == ["#ai", "tools"]  # stored as returned by the writer (write_script normalizes)
    assert len(gen.scene_clips) == 3

    regen = pipeline.generate_video(mode="regen_video", parent_id=gen.id, dry_run=True)
    assert regen.status == "ready" and regen.parent_id == gen.id
    assert len(voice_calls) == 1  # voice reused, only visuals regenerated
    assert regen.script == gen.script

    hook = pipeline.generate_video(mode="new_hook", parent_id=gen.id, dry_run=True)
    assert hook.script["hook_line"] == "New hook?" and len(voice_calls) == 2
    assert pipeline.recent_hooks()[0] == "New hook?"

    pipeline.record_decision(hook.id, "rejected", "too generic")
    with session() as s:
        g = s.get(Generation, hook.id)
        assert (g.decision, g.decision_note) == ("rejected", "too generic")


def test_generate_failure_is_recorded(monkeypatch):
    init_db()
    with session() as s:
        s.add(Playbook(project_id=prj.active_project_id(), version=1, content={}, markdown=""))
        s.commit()

    def boom(*a, **k):
        raise RuntimeError("writer down")

    monkeypatch.setattr(scr, "write_script", boom)
    with pytest.raises(RuntimeError):
        pipeline.generate_video(dry_run=True)
    with session() as s:
        g = s.exec(select(Generation)).one()
        assert g.status == "failed" and "writer down" in g.error and g.stage == "script"


def test_generate_requires_playbook():
    init_db()
    with pytest.raises(RuntimeError, match="no playbook"):
        pipeline.generate_video(dry_run=True)


def _setup_generation(monkeypatch):
    init_db()
    with session() as s:
        s.add(Playbook(project_id=prj.active_project_id(), version=1, content=_playbook_content().model_dump(), markdown=""))
        s.commit()
    acc = pipeline.add_account("tiktok", "acme_coffee")
    with session() as s:
        post = Post(account_id=acc.id, platform="tiktok", platform_post_id="x1")
        s.add(post)
        s.flush()
        s.add(PostAnalysis(post_id=post.id, vision={"identifying_details": ["Acme Coffee", "12 Baker Street"]}))
        s.commit()
    voice_calls = []
    monkeypatch.setattr(vo, "synthesize", lambda *a, **k: voice_calls.append(a) or (_ for _ in ()).throw(RuntimeError("stop")))
    return voice_calls


def test_script_mentioning_a_competitor_is_rewritten(monkeypatch):
    voice_calls = _setup_generation(monkeypatch)
    leaky = _script()
    leaky.scenes[0].voiceover = "Unlike Acme Coffee, we never close. Visit acme.coffee or call +1 415 555 0199."
    fixes = []
    monkeypatch.setattr(scr, "write_script", lambda *a, **k: leaky)
    monkeypatch.setattr(scr, "fix_script", lambda script, pb_, brand, problems, **k: fixes.append(problems) or _script())
    with pytest.raises(RuntimeError, match="stop"):  # reached the voice step with a clean script
        pipeline.generate_video(dry_run=True)
    assert len(voice_calls) == 1
    joined = " ".join(fixes[0]).lower()
    assert "acme coffee" in joined and "acme.coffee" in joined and "+1 415 555 0199" in joined


def test_script_still_leaking_is_stopped_before_paid_steps(monkeypatch):
    voice_calls = _setup_generation(monkeypatch)
    leaky = _script()
    leaky.caption = "Better than @acme_coffee"
    monkeypatch.setattr(scr, "write_script", lambda *a, **k: leaky)
    monkeypatch.setattr(scr, "fix_script", lambda *a, **k: leaky)
    with pytest.raises(pipeline.ScriptRejected, match="acme_coffee"):
        pipeline.generate_video(dry_run=True)
    assert voice_calls == []
    with session() as s:
        g = s.exec(select(Generation)).one()
        assert g.status == "failed" and g.stage == "script"
