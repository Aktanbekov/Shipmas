"""The guided first run in iMessage (business -> pick a look -> first video), offline: Claude, the picture model,
the TikTok search, the video pipeline and Linq are faked."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest

from middleman import costs, llm, pipeline
from middleman import projects as prj
from middleman.config import Brand
from middleman.db import get_state, session
from middleman.imessage import actions as act
from middleman.imessage import agent, jobs, outbox
from middleman.imessage import onboarding as ob
from middleman.ingest.apify import ScrapedPost
from middleman.models import Generation

CHAT = "8f392755-6865-4b18-880a-227f9d8b458f"


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Everything texted: ("text", body) or ("file", caption)."""
    out: list[tuple[str, str]] = []

    def text(chat_id: str, body: str, key: str | None = None, effect: str | None = None) -> str:
        out.append(("text", body))
        if effect:
            out.append(("effect", effect))
        return "sent"

    monkeypatch.setattr(outbox, "text", text)
    monkeypatch.setattr(outbox, "file", lambda chat_id, path, caption="": out.append(("file", caption)) or "sent")
    monkeypatch.setattr(outbox, "typing", lambda chat_id, on=True: None)
    return out


@pytest.fixture
def run_now(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Run queued jobs right away, in this thread (failures go through on_fail like the real queue)."""
    titles: list[str] = []

    def submit(chat: Any, title: str, work: Any, on_done: Any, on_fail: Any = None) -> int:
        titles.append(title)
        try:
            with costs.job_scope(chat.project_id):
                result = work(lambda msg: None)
        except Exception as e:  # noqa: BLE001
            msg = on_fail(e) if on_fail else None
            outbox.text(chat.linq_chat_id, msg or f"Sorry, {title} failed.")  # what the real queue texts
            return 1
        on_done(result)
        return 1

    monkeypatch.setattr(jobs.QUEUE, "submit", submit)
    return titles


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    calls: dict[str, Any] = {"pictures": [], "search": [], "scripts": []}

    class Pictures:
        name = "fakepics"

        def picture(self, prompt: str, out: Path, **kw: Any) -> tuple[Path, float]:
            calls["pictures"].append(prompt)
            out.parent.mkdir(parents=True, exist_ok=True)
            path = out.with_suffix(".png")
            path.write_bytes(b"png")
            return path, 0.006

    monkeypatch.setattr(ob, "_provider", lambda: Pictures())
    def structured(**kw: Any) -> Any:
        if kw["output_model"] is ob.NichePicks:  # the niche check keeps videos 1 and 3 (2 is off-topic)
            calls["checked"] = kw["content"]
            return ob.NichePicks(picks=[ob.NichePick(number=1, why="Strong myth-busting hook"),
                                        ob.NichePick(number=3, why="Step-by-step checklist format")])
        return ob.SetupPlan(scene="A student opening an acceptance letter", queries=["f1 visa tips", "study in usa"])

    monkeypatch.setattr(llm, "structured", structured)

    def search(queries: list[str], per_query: int = 10, **kw: Any) -> list[ScrapedPost]:
        calls["search"].append(list(queries))
        costs.record("apify", 0.09, "tiktok niche search")
        return [ScrapedPost(platform="tiktok", platform_post_id=str(i), handle=f"creator{i}",
                            url=f"https://www.tiktok.com/@creator{i}/video/{i}", caption=f"Visa tip number {i}",
                            views=views, likes=views // 10, cover_url=None)
                for i, views in enumerate([294_300, 128_900, 21_900, 3_400], 1)]

    from middleman.ingest import tiktok

    monkeypatch.setattr(tiktok, "search_videos", search)

    def generate_video(**kw: Any) -> Generation:
        calls["scripts"].append(kw)
        costs.record("anthropic", 0.06, "script")
        with session() as s:
            g = Generation(project_id=kw["project_id"], status="draft", style_key=kw.get("style_key"),
                           script={"title": f"Video {len(calls['scripts'])}",
                                   "scenes": [{"visual_prompt": "a student at an embassy window", "voiceover": "Hi"}]})
            s.add(g)
            s.commit()
            s.refresh(g)
            return g

    monkeypatch.setattr(pipeline, "generate_video", generate_video)
    monkeypatch.setattr(act, "_send_draft", lambda chat, g: outbox.text(chat.linq_chat_id, f"script #{g.id}"))
    calls["produced"] = []

    def produce(gen_id: int, **kw: Any) -> Generation:
        calls["produced"].append(gen_id)
        costs.record("higgsfield", 0.9, "scene clips", gen_id)
        video = tmp_path / f"video_{gen_id}.mp4"
        video.write_bytes(b"mp4")
        pipeline._update(gen_id, status="ready", provider="higgsfield", video_path=str(video))
        return pipeline.get_generation(gen_id)  # type: ignore[return-value]

    monkeypatch.setattr(pipeline, "produce", produce)
    from middleman import media

    monkeypatch.setattr(media, "shrink_to", lambda path, mb: path)
    return calls


def guest(key: str = "c_new") -> jobs.Chat:
    return agent.open_chat(key, CHAT, owner=False)


def describe(chat: jobs.Chat) -> None:
    prj.save_brand(chat.project_id, Brand(name="Visa Coach", product="F-1 visa interview prep",  # type: ignore[arg-type]
                                          one_liner="We help students pass F-1 visa interviews",
                                          audience="International students"))


def texts(sent: list[tuple[str, str]]) -> list[str]:
    return [body for kind, body in sent if kind == "text"]


def test_new_guests_start_at_their_business_and_the_owner_skips_setup() -> None:
    new = guest()
    assert ob.step(new) == "business"
    assert "NEW USER" in agent.context_note(new)
    owner = agent.open_chat("c_owner", CHAT, owner=True)
    assert ob.step(owner) == "done" and "setup step" not in agent.context_note(owner).lower()
    assert ob.welcome("c_new") == ob.WELCOME and "What's your business?" in ob.WELCOME
    describe(new)
    assert ob.welcome("c_new") == ob.WELCOME_BACK


def test_chats_in_the_older_longer_setup_land_on_the_new_steps() -> None:
    chat = guest()
    for old, new in (("goal", "business"), ("confirm", "business"), ("drafting", "done")):
        ob.save(chat, step=old)
        assert ob.step(chat) == new


def test_the_whole_setup_by_text(sent: list[tuple[str, str]], run_now: list[str], fakes: dict[str, Any]) -> None:
    chat = guest()

    # 1: their business -> one line back, and the sample looks start by themselves (no "looks right?" step)
    describe(chat)
    got = ob.after_profile(chat, act.brand_of(chat))
    assert got == "Got it: **Visa Coach** 👍 Making 3 sample looks for your video..."
    files = [c for k, c in sent if k == "file"]
    assert files == ["**1** · 🤳 UGC", "**2** · 👾 Pixel art", "**3** · 🧸 3D cartoon"]
    assert texts(sent) == ["Which look do you like? Reply **1**, **2** or **3** and I'll make your video."]
    assert all("student opening an acceptance letter" in p for p in fakes["pictures"][:3])
    assert any("16-bit pixel art" in p for p in fakes["pictures"])  # made in parallel: any order
    assert fakes["search"] == [["f1 visa tips", "study in usa"]]  # quietly, while they choose
    assert len(ob.state(chat)["niche"]) == 2  # the off-topic video was dropped
    assert ob.step(chat) == "look"

    # 2: pick a look -> the first video, about 12 s, arrives by itself: no script, no price, no niche list to read
    sent.clear()
    assert ob.setup_look(guest(), "the pixel one").startswith("Started")
    [kw] = fakes["scripts"]
    assert kw["style_key"] == "pixel" and kw["seconds"] == 12 and kw["mode"] == "own_idea" and kw["review"]
    assert "294,300 views" in kw["user_text"] and "myth-busting" in kw["user_text"]
    gid = fakes["produced"][0]
    assert [c for k, c in sent if k == "file"] == [f"🎬 #{gid} · Video 1"]
    assert texts(sent) == [f"🎉 **Your video #{gid} is ready!**\n\nSay **another** for a new one, **caption** for "
                           "the post text, or tell me what to change."]
    assert sent[-1] == ("effect", "fireworks")
    assert ob.step(chat) == "done"
    assert get_state(f"style.{chat.project_id}") == "pixel"  # later videos keep the look
    spent = costs.spent_by_projects([chat.project_id])  # type: ignore[list-item]
    assert spent == pytest.approx(0.09 + 3 * 0.006 + 0.06 + 0.9)  # search, 3 looks, the script, the video
    assert spent < act.get_settings().imessage.guest_allowance_usd


def test_setup_steps_refuse_out_of_order(sent: list[tuple[str, str]], run_now: list[str]) -> None:
    chat = guest()
    assert ob.setup_look(chat, "1").startswith("Not at that step")
    ob.save(chat, step="look", looks=["ugc", "pixel", "cartoon3d"])
    assert ob.setup_look(chat, "the purple one").startswith("Didn't catch which one")
    assert run_now == []


def test_setup_respects_the_free_limit(sent: list[tuple[str, str]], run_now: list[str]) -> None:
    chat = guest()
    describe(chat)
    costs.record("anthropic", 1.0, "earlier use", project_id=chat.project_id)
    assert "only $1.00 is left" in (ob.after_profile(chat, act.brand_of(chat)) or "")  # the looks + one video don't fit
    assert run_now == [] and ob.step(chat) == "done"


def test_a_failed_look_step_can_be_retried(sent: list[tuple[str, str]], run_now: list[str], fakes: dict[str, Any],
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    chat = guest()
    describe(chat)
    monkeypatch.setattr(ob, "_make_looks", lambda chat, scene: [])
    ob.after_profile(chat, act.brand_of(chat))
    assert ob.step(chat) == "business"  # sending the business again retries
    assert "didn't work" in texts(sent)[-1]


def test_a_first_video_that_stops_can_be_continued(sent: list[tuple[str, str]], run_now: list[str],
                                                   fakes: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    chat = guest()
    describe(chat)
    ob.after_profile(chat, act.brand_of(chat))

    def stuck(gen_id: int, **kw: Any) -> Generation:
        raise RuntimeError("clip timed out")

    monkeypatch.setattr(pipeline, "produce", stuck)
    ob.setup_look(guest(), "3")
    gid = ob.state(chat)["video"]
    assert f'continue #{gid}' in texts(sent)[-1] and ob.step(chat) == "done"


def test_the_search_failing_does_not_stop_the_setup(sent: list[tuple[str, str]], run_now: list[str],
                                                    fakes: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from middleman.ingest import tiktok

    def broken(*a: Any, **k: Any) -> list[ScrapedPost]:
        raise RuntimeError("apify down")

    monkeypatch.setattr(tiktok, "search_videos", broken)
    chat = guest()
    describe(chat)
    ob.after_profile(chat, act.brand_of(chat))
    ob.setup_look(guest(), "2")
    assert len(fakes["produced"]) == 1 and ob.step(chat) == "done"
    assert fakes["scripts"][0]["user_text"].startswith("Video idea:")  # from the business profile instead
    assert not any("views" in t for t in texts(sent))


def test_owner_restart_uses_a_new_project(sent: list[tuple[str, str]]) -> None:
    owner = agent.open_chat("c_owner", CHAT, owner=True)
    before = owner.project_id
    assert "new project" in ob.setup_start(owner)
    assert owner.project_id != before and ob.step(owner) == "business"
    assert agent.open_chat("c_owner", CHAT, owner=True).project_id == owner.project_id


def test_business_profile_starts_the_looks_during_setup_and_is_one_line_after(
        sent: list[tuple[str, str]], run_now: list[str], fakes: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch) -> None:
    class Draft:
        profile = Brand(name="Visa Coach", one_liner="We help students pass visa interviews", audience="Students")
        questions: tuple[str, ...] = ("What do you charge?",)

    monkeypatch.setattr(prj, "draft_brand", lambda name, description, existing=None: Draft())
    monkeypatch.setattr(prj, "revise_brand", lambda brand, change: Draft())
    chat = guest()
    act.business_set(chat, "We coach students for F-1 visa interviews, see visacoach.example")
    assert texts(sent)[-1] == "Got it: **Visa Coach** 👍 Making 3 sample looks for your video..."
    assert ob.step(chat) == "look" and len([k for k, _ in sent if k == "file"]) == 3

    ob.save(chat, step="done")  # later changes to the profile: one line, not the whole profile
    act.business_set(chat, "We also help with student visas for Canada now")
    assert texts(sent)[-1] == "Got it: **Visa Coach** 👍\n\nSay **new video** when you're ready."


def test_niche_videos_later_reuses_the_saved_list(sent: list[tuple[str, str]], run_now: list[str]) -> None:
    chat = guest()
    ob.save(chat, niche=[{"url": "https://www.tiktok.com/@a/video/1", "handle": "a", "views": 2_500_000,
                          "caption": "Visa myths", "cover": None}])
    out = ob.niche_videos(chat)
    assert "**▶ 2.5M views** · @a" in out and run_now == []


def test_look_names_and_numbers_both_work() -> None:
    looks = ["ugc", "pixel", "cartoon3d"]
    assert ob._pick("2", looks) == "pixel"
    assert ob._pick("number 3 please", looks) == "cartoon3d"
    assert ob._pick("the real phone one", looks) == "ugc"
    assert ob._pick("9", looks) is None


def test_queue_thread_attribution_is_untouched_by_setup_threads(fakes: dict[str, Any]) -> None:
    chat = guest()
    describe(chat)
    with costs.job_scope(chat.project_id):
        looks = ob._make_looks(chat, "a scene")  # pictures are made in parallel threads
    assert len(looks) == 3
    assert costs.spent_by_projects([chat.project_id]) == pytest.approx(0.018)  # type: ignore[list-item]
    assert threading.active_count() >= 1


def test_niche_search_reads_hashtags_and_drops_unrelated_videos(monkeypatch: pytest.MonkeyPatch) -> None:
    from middleman.ingest import tiktok

    seen: dict[str, Any] = {}

    def run_actor(actor: str, run_input: dict[str, Any], **kw: Any) -> list[dict[str, Any]]:
        seen.update(run_input=run_input, **kw)
        return [
            {"id": "1", "webVideoUrl": "https://t/1", "text": "Как я поступила #учебазаграницей", "playCount": 5000,
             "hashtags": [{"name": "учебазаграницей"}]},
            {"id": "2", "webVideoUrl": "https://t/2", "text": "color settings #codmobile", "playCount": 2_000_000,
             "hashtags": [{"name": "codmobile"}]},
            {"id": "3", "webVideoUrl": "https://t/3", "text": "My visa story", "playCount": 90_000,
             "hashtags": [{"name": "studyabroad"}]},
            {"id": "3", "webVideoUrl": "https://t/3", "text": "duplicate", "playCount": 1,
             "hashtags": [{"name": "studyabroad"}]},
        ]

    monkeypatch.setattr(tiktok, "run_actor", run_actor)
    posts = tiktok.search_videos(["#study abroad", "учебазаграницей"], 6)
    assert [p.platform_post_id for p in posts] == ["3", "1"]  # the viral game clip is dropped; most viewed first
    assert seen["run_input"]["hashtags"] == ["studyabroad", "учебазаграницей"]
    assert seen["max_items"] == 12 and seen["timeout_s"] == 120


def test_off_topic_niche_videos_are_never_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    chat = guest()
    describe(chat)
    monkeypatch.setattr(llm, "structured", lambda **kw: ob.NichePicks(picks=[]))
    assert ob._fitting(chat, [{"url": "u", "handle": "trevsagents", "views": 769_500, "likes": 1, "cover": None,
                               "caption": "The roblox ai workflow from a 1.2 Billion robux per year developer"}]) == []

    def broken(**kw: Any) -> Any:
        raise RuntimeError("claude down")

    monkeypatch.setattr(llm, "structured", broken)
    assert ob._fitting(chat, [{"url": "u", "handle": "h", "views": 1, "likes": 1, "cover": None, "caption": "x"}]) == []


def test_bold_markers_become_linq_bold_ranges() -> None:
    from middleman.imessage.linq import text_part

    part = text_part("✅ **You're all set!** Your first videos: **#12, #13**")
    assert part["value"] == "✅ You're all set! Your first videos: #12, #13"
    assert part["text_decorations"] == [{"range": [2, 17], "style": "bold"}, {"range": [37, 45], "style": "bold"}]
    assert text_part("plain") == {"type": "text", "value": "plain"}


def test_script_text_is_short_and_bold_where_it_matters() -> None:
    chat = guest()
    with session() as s:
        g = Generation(project_id=chat.project_id, status="draft", style_key="pixel", script={
            "title": "Visa myths", "cover_text": "3 visa myths", "question": "Which myth costs students the most?",
            "scenes": [{"voiceover": "Most students get this wrong.", "visual_prompt": "a long technical prompt"},
                       {"voiceover": "Here is the truth.", "visual_prompt": "another prompt"}]})
        s.add(g)
        s.commit()
        s.refresh(g)
    text = act.script_text(g)
    assert text.startswith(f"📝 **#{g.id} · Visa myths**\n\nMost students get this wrong. Here is the truth.\n\n"
                           "Say **make it** for the video (about $")
    for noise in ("technical prompt", "scenes", "Pixel art", "Question", "Cover", "test it"):
        assert noise not in text
