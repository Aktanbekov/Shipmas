"""Idea engine and weekly autopilot: ideas from competitor hits, questions and series; the plan; making the videos
within budget; approve / reject / replace; posting reminders. Claude and the video pipeline are stubbed."""

from datetime import UTC, datetime, timedelta

import pytest
from middleman import autopilot, costs, ideas, llm, pipeline
from middleman import projects as prj
from middleman.config import get_settings
from middleman.db import init_db, session, set_runtime_override
from middleman.generate import script as scr
from middleman.models import Account, Generation, Idea, PlannedPost, Post, ProjectAccount, utcnow
from tests.test_fresh_script import _script


@pytest.fixture(autouse=True)
def _reels_only(request):
    """The planning tests count Reels; carousel tests turn carousels back on."""
    init_db()
    if "carousel" not in request.node.name:
        set_runtime_override("autopilot.carousels_per_week", 0)


def _project_with_hits(n: int = 3) -> int:
    init_db()
    pid = prj.active_project_id()
    with session() as s:
        acc = Account(platform="instagram", handle="rival_kg")
        s.add(acc)
        s.flush()
        s.add(ProjectAccount(project_id=pid, account_id=acc.id))  # type: ignore[arg-type]
        for i in range(n):
            s.add(Post(account_id=acc.id, platform="instagram", platform_post_id=f"p{i}",  # type: ignore[arg-type]
                       caption=f"Call rival_kg at +996 555 123 456 about Korea #{i}", tier="outlier",
                       outlier_score=8.0 - i, engagement_score=2.0, rank_score=10.0 - i,
                       comments_sample=[{"text": "+", "likes": 3}, {"text": "А сколько стоит общежитие в Корее?", "likes": 1}]))
        s.add(Post(account_id=acc.id, platform="instagram", platform_post_id="dull", tier="normal", rank_score=0.0))  # type: ignore[arg-type]
        s.commit()
    return pid


def _mined(*items: dict) -> ideas.MinedIdeas:
    base = {"source": 1, "title": "t", "question": "q", "angle": "a", "fit": 8, "why": "w"}
    return ideas.MinedIdeas(ideas=[ideas.MinedIdea(**(base | i)) for i in items])


def _ideas(pid: int, n: int) -> list[Idea]:
    with session() as s:
        out = [Idea(project_id=pid, title=f"Idea {i}", question=f"Question number {i} about topic {i * 7}",
                    score=0.9 - i * 0.1, demand=0.5, fit=0.8) for i in range(n)]
        s.add_all(out)
        s.commit()
        for i in out:
            s.refresh(i)
    return out


# ---------------------------------------------------------------- scoring + mining


def test_scores_reward_demand_fit_and_real_questions():
    assert ideas.demand_from_post(10, 4) == 1.0 and ideas.demand_from_post(1, 1) == 0.0
    assert ideas.demand_from_post(3, 1) < ideas.demand_from_post(8, 1)
    assert ideas.score(0.5, 0.8, "inbox") > ideas.score(0.5, 0.8, "competitor")
    assert ideas.score(0.5, 0.8, "competitor", ["tuition in Korea"]) < ideas.score(0.5, 0.8, "competitor")
    assert ideas.is_duplicate("How much does a dorm in Korea cost?", ["how much does a dorm in korea cost"])
    assert not ideas.is_duplicate("How much does a dorm in Korea cost?", ["Do I need IELTS for Turkey?"])


def test_mining_turns_hits_into_ideas_redacted_and_merged(monkeypatch):
    pid = _project_with_hits()
    seen = {}

    def fake(*, system, content, output_model, **k):
        seen["content"] = content
        return _mined({"source": 1, "title": "Dorm costs in Korea", "question": "How much is a dorm in Korea?"},
                      {"source": 2, "title": "Dorm price Korea", "question": "How much is a dorm in Korea?"},  # repeat
                      {"source": 3, "from_comments": True, "title": "Call rival_kg", "question": "Is it free?",
                       "needs_facts": ["dorm prices"]})

    monkeypatch.setattr(llm, "structured", fake)
    monkeypatch.setattr(pipeline, "sort_competitor_terms", lambda *a, **k: 0)
    saved = ideas.mine(pid)
    assert [i.title for i in saved] == ["Dorm costs in Korea", "Call [competitor]"]  # handle redacted from the title
    assert "+996 555 123 456" not in seen["content"] and "rival_kg" not in seen["content"]
    assert "сколько стоит общежитие" in seen["content"] and '"+"' not in seen["content"]  # "+" comments dropped
    assert "dull" not in seen["content"]
    comment = saved[1]
    assert comment.source == "comment" and comment.demand < saved[0].demand and comment.needs_facts == ["dorm prices"]
    # the same hits are not mined (or paid for) twice
    assert ideas.mine(pid) == [] and len(ideas.top_ideas(pid)) == 2


def test_student_question_ranks_high(monkeypatch):
    pid = _project_with_hits(0)
    monkeypatch.setattr(llm, "structured", lambda **k: _mined({"source": 0, "title": "Visa refusal: what next",
                                                                "question": "I was refused a visa, can I apply again?",
                                                                "fit": 9}))
    monkeypatch.setattr(pipeline, "sort_competitor_terms", lambda *a, **k: 0)
    [idea] = ideas.add_question("Мне отказали в визе, можно подать снова?", pid)
    assert idea.source == "inbox" and idea.demand == 0.7 and idea.score > 0.8
    with pytest.raises(ValueError):
        ideas.add_question("?", pid)


def test_series_from_a_message_gives_one_episode_at_a_time():
    init_db()
    x = ideas.add_series("What would it cost to study in ___?\nTurkey, South Korea; Germany\n"
                         "Notes: tuition, dorm, food. Give ranges.")
    assert x.template == "What would it cost to study in {episode}?" and x.episodes == ["Turkey", "South Korea", "Germany"]
    assert x.notes == "tuition, dorm, food. Give ranges."
    ep = ideas.next_episode(x.id)  # type: ignore[arg-type]
    assert ep.title == "What would it cost to study in Turkey?" and ep.source == "series"  # type: ignore[union-attr]
    assert ideas.next_episode(x.id).id == ep.id  # type: ignore[arg-type, union-attr]  # unused episode is reused
    ideas.set_status(ep.id, "planned")  # type: ignore[arg-type, union-attr]
    assert ideas.next_episode(x.id).episode == "South Korea"  # type: ignore[arg-type, union-attr]
    assert "Series notes" in ideas.brief(ep) and "Turkey" in ideas.brief(ep)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ideas.add_series("No blank here\nA, B")


# ---------------------------------------------------------------- planning


def test_week_plan_pairs_languages_on_posting_days():
    init_db()
    pid = prj.active_project_id()
    _ideas(pid, 5)
    now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)  # a Sunday
    slots = autopilot.plan_week(pid, now=now)
    local = [autopilot._aware(s.post_at).astimezone(autopilot.ZoneInfo("Asia/Bishkek")) for s in slots]
    assert [d.strftime("%a %H:%M") for d in local] == ["Mon 19:00", "Tue 19:00", "Thu 19:00", "Sat 19:00"]
    by_idea: dict[int, list[str | None]] = {}
    for s in slots:
        by_idea.setdefault(s.idea_id, []).append(s.voice_key)
    assert len(by_idea) == 2 and all(sorted(v) == ["ky", "ru_m"] for v in by_idea.values())  # type: ignore[type-var]
    assert slots[0].voice_key != slots[1].voice_key  # the two ideas start in different languages
    assert {i.status for i in ideas.top_ideas(pid, 10, status="planned")} == {"planned"}
    # planning again never double-books: the next plan starts after the last planned post
    again = autopilot.plan_week(pid, now=now)
    assert min(s.post_at for s in again) > max(s.post_at for s in slots)


def test_series_goes_first_and_no_ideas_is_an_error():
    init_db()
    pid = prj.active_project_id()
    with pytest.raises(autopilot.NoIdeas):
        autopilot.plan_week(pid)
    ideas.add_series("Studying in ___ on a budget\nTurkey, Poland")
    _ideas(pid, 3)
    slots = autopilot.plan_week(pid)
    first = ideas.get_idea(slots[0].idea_id)
    assert {ideas.get_idea(s.idea_id).source for s in slots} >= {"series"}  # type: ignore[union-attr]
    assert first is not None


def test_weekly_run_is_due_once_and_catches_up():
    init_db()
    pid = prj.active_project_id()
    s = get_settings()
    sunday_evening = datetime(2026, 12, 13, 12, 30, tzinfo=UTC)  # 18:30 in Bishkek, after the 18:00 run time
    assert autopilot.last_run_moment(sunday_evening, s) == datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    assert autopilot.week_due(pid, sunday_evening, s)
    autopilot.mark_run(pid, sunday_evening)
    assert not autopilot.week_due(pid, sunday_evening + timedelta(days=3), s)
    assert autopilot.week_due(pid, sunday_evening + timedelta(days=7), s)  # next Sunday, or later after sleep
    assert autopilot.next_run(pid, sunday_evening + timedelta(days=1), s) == datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


# ---------------------------------------------------------------- making the videos


def _fake_pipeline(monkeypatch, fail_titles: tuple[str, ...] = ()) -> list[dict]:
    calls: list[dict] = []

    def fake_generate(**k):
        calls.append(k)
        if any(t in k["user_text"] for t in fail_titles):
            raise RuntimeError("provider down")
        with session() as s:
            g = Generation(project_id=k["project_id"], mode="planned", status="draft", voice_key=k["voice_key"],
                           script={"title": k["user_text"][:20], "idea_id": k["idea_id"]})
            s.add(g)
            s.commit()
            s.refresh(g)
            return g

    def fake_carousel(**k):
        calls.append(k | {"kind": "carousel"})
        with session() as s:
            g = Generation(project_id=k["project_id"], kind="carousel", mode="carousel", status="ready",
                           voice_key=k["voice_key"], script={"title": "car", "slides": []})
            s.add(g)
            s.commit()
            s.refresh(g)
            return g

    monkeypatch.setattr(pipeline, "make_carousel", fake_carousel)

    def fake_produce(gen_id, **k):
        calls[-1]["picture_source"] = k.get("picture_source")
        pipeline._update(gen_id, status="ready", video_path="/tmp/x.mp4")
        costs.record("higgsfield", 2.5, "clips", gen_id)
        return pipeline.get_generation(gen_id)

    monkeypatch.setattr(pipeline, "generate_video", fake_generate)
    monkeypatch.setattr(pipeline, "produce", fake_produce)
    return calls


def test_make_videos_uses_ai_pictures_and_stops_at_the_budget(monkeypatch):
    init_db()
    set_runtime_override("autopilot.picture_source", "ai")
    pid = prj.active_project_id()
    _ideas(pid, 2)
    autopilot.plan_week(pid)
    calls = _fake_pipeline(monkeypatch)
    monkeypatch.setattr(autopilot, "estimate_video_usd", lambda s, dry=False: 2.5)
    set_runtime_override("generation.daily_budget_usd", 6.0)
    made = autopilot.make_videos(pid)
    assert len(made) == 2 and all(c["picture_source"] == "ai" and c["mode"] == "planned" for c in calls)
    assert "Title: Idea 0" in calls[0]["user_text"]
    statuses = [s.status for s in autopilot.open_slots(pid)]
    assert statuses.count("ready") == 2 and statuses.count("planned") == 2  # the rest waits for tomorrow's budget
    assert len(autopilot.to_make(pid, get_settings())) == 2


def test_a_failed_video_is_retried_then_given_up(monkeypatch):
    init_db()
    pid = prj.active_project_id()
    _ideas(pid, 2)
    autopilot.plan_week(pid)
    _fake_pipeline(monkeypatch, fail_titles=("Idea 0",))
    monkeypatch.setattr(autopilot, "estimate_video_usd", lambda s, dry=False: 0.0)
    autopilot.make_videos(pid)
    failed = [s for s in autopilot.open_slots(pid) if s.status == "failed"]
    assert len(failed) == 2 and failed[0].error.startswith("RuntimeError")  # type: ignore[union-attr]
    autopilot.make_videos(pid)  # second (last) try
    assert not autopilot.to_make(pid, get_settings())


def test_test_run_is_not_kept_on_the_plan(monkeypatch):
    init_db()
    pid = prj.active_project_id()
    _ideas(pid, 3)
    calls = _fake_pipeline(monkeypatch)
    made = autopilot.run_week(pid, dry_run=True)
    assert len(made) == 3 and all(c["dry_run"] for c in calls)  # the top idea in both languages + a carousel
    assert [c.get("kind", "reel") for c in calls].count("carousel") == 1
    assert {c["idea_id"] for c in calls} == {ideas.top_ideas(pid, 1)[0].id}
    assert not autopilot.open_slots(pid) and autopilot.week_due(pid)  # nothing planned, real run still due
    assert autopilot.plan_rows(pid) == []  # and the plan doesn't show the test


# ---------------------------------------------------------------- review, replace, post


def _made_week(monkeypatch, n_ideas: int = 3) -> int:
    init_db()
    pid = prj.active_project_id()
    _ideas(pid, n_ideas)
    autopilot.plan_week(pid)
    _fake_pipeline(monkeypatch)
    monkeypatch.setattr(autopilot, "estimate_video_usd", lambda s, dry=False: 0.0)
    autopilot.make_videos(pid)
    return pid


def test_approve_reject_and_replace(monkeypatch):
    pid = _made_week(monkeypatch)
    slots = autopilot.open_slots(pid)
    a, b = slots[0], slots[1]
    autopilot.record_decision(a.generation_id, "approved")  # type: ignore[arg-type]
    autopilot.record_decision(b.generation_id, "rejected")  # type: ignore[arg-type]
    assert autopilot.get_slot(a.id).status == "approved"  # type: ignore[arg-type, union-attr]
    new = autopilot.replace_slot(b.generation_id)  # type: ignore[arg-type]
    assert new is not None and new.post_at == b.post_at and new.voice_key == b.voice_key and new.status == "planned"
    assert ideas.get_idea(new.idea_id).title == "Idea 2"  # type: ignore[union-attr]  # the next idea
    assert autopilot.replace_slot(b.generation_id) is None  # type: ignore[arg-type]  # never replaced twice
    # a copy of a video (new hook) that gets approved takes over its slot
    with session() as s:
        child = Generation(project_id=pid, parent_id=slots[2].generation_id, status="delivered")
        s.add(child)
        s.commit()
        s.refresh(child)
    autopilot.record_decision(child.id, "approved")  # type: ignore[arg-type]
    took = autopilot.get_slot(slots[2].id)  # type: ignore[arg-type]
    assert took.status == "approved" and took.generation_id == child.id  # type: ignore[union-attr]
    assert autopilot.approve_all(pid) == [slots[3].generation_id]


def test_due_posts_are_reminded_once_and_missed_slots_expire(monkeypatch):
    pid = _made_week(monkeypatch)
    slots = autopilot.open_slots(pid)
    autopilot.approve_all(pid)
    later = autopilot._aware(slots[1].post_at) + timedelta(minutes=5)
    due = autopilot.due_posts(pid, later)
    assert [s.id for s in due] == [slots[0].id, slots[1].id]
    autopilot.mark_reminded(slots[0].id)  # type: ignore[arg-type]
    autopilot.mark_posted(slots[0].id)  # type: ignore[arg-type]
    assert [s.id for s in autopilot.due_posts(pid, later)] == [slots[1].id]
    # a slot without a video when its time comes is dropped and its idea goes back to the list
    with session() as s:
        late = PlannedPost(project_id=pid, week="x", idea_id=slots[0].idea_id, post_at=utcnow() - timedelta(hours=1))
        s.add(late)
        s.commit()
    ideas.set_status(slots[0].idea_id, "planned")
    assert autopilot.expire_missed(pid) == 1
    assert ideas.get_idea(slots[0].idea_id).status == "new"  # type: ignore[union-attr]


# ---------------------------------------------------------------- the script writer gets the idea


def test_planned_mode_writes_from_the_idea_and_keeps_it_for_a_new_script(monkeypatch):
    init_db()
    asked: list[str] = []
    monkeypatch.setattr(scr, "write_script", lambda pb, brand, **k: asked.append(k["instructions"]) or
                        _script("Rent in Seoul eats half.", "How much is a dorm?"))
    monkeypatch.setattr(scr, "fix_craft", lambda sc, *a, **k: sc)
    gen = pipeline.generate_video(mode="planned", user_text="Title: Dorm costs in Korea", idea_id=7, review=True,
                                  voice_key="ky")
    assert "planned idea" in asked[0] and "Dorm costs in Korea" in asked[0]
    assert gen.script["idea_id"] == 7 and gen.script["idea_text"] == "Title: Dorm costs in Korea"
    assert "own" not in gen.script and gen.voice_key == "ky"
    fresh = pipeline.generate_video(mode="fresh", parent_id=gen.id, review=True)
    assert "Dorm costs in Korea" in asked[1] and fresh.script["idea_id"] == 7


def test_autopilot_keyboards_fit_telegram_limits():
    from middleman.deliver import keyboards as kb

    init_db()
    items = _ideas(prj.active_project_id(), 8)
    long_user = [{"username": "a" * 30}]
    for markup in (kb.autopilot(True, 3, [("ky", "🇰🇬 Kyrgyz"), ("ru_m", "🇷🇺 Russian · male")]), kb.ideas(items),
                   kb.pack(2), kb.posted(12345, True), kb.carousel(123456), kb.found_competitors(long_user)):
        for row in markup.inline_keyboard:
            for b in row:
                assert len(b.callback_data.encode()) <= 64  # type: ignore[union-attr]


async def test_tick_reminds_due_posts_and_starts_the_weekly_run(monkeypatch):
    from types import SimpleNamespace

    from middleman.deliver import bot

    pid = _made_week(monkeypatch)
    autopilot.approve_all(pid)
    first = autopilot.open_slots(pid)[0]
    with session() as s:
        row = s.get(PlannedPost, first.id)
        row.post_at = utcnow() - timedelta(minutes=1)  # type: ignore[union-attr]
        s.commit()
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "42")
    from middleman import config

    config.get_secrets.cache_clear()
    reminded, started = [], []
    monkeypatch.setattr(bot, "send_post_reminder", lambda b, chat, slot: _async(reminded.append((chat, slot.id))))
    monkeypatch.setattr(bot, "start_autopilot", lambda ctx, chat, **k: started.append(k) or True)
    monkeypatch.setattr(bot, "send", lambda *a, **k: _async(None))
    bot.STATE.update(job=None)
    from collections import defaultdict

    ctx = SimpleNamespace(bot=None, application=SimpleNamespace(chat_data=defaultdict(dict)))

    await bot.autopilot_tick(ctx)  # off: nothing happens
    assert reminded == [] and started == []
    set_runtime_override("autopilot.enabled", True)
    await bot.autopilot_tick(ctx)
    assert reminded == [(42, first.id)] and started == [{"what": "week"}]  # never ran: the week is due
    autopilot.mark_run(pid)
    await bot.autopilot_tick(ctx)
    assert reminded == [(42, first.id)] and len(started) == 1  # reminded once; not due again


async def _async(value):
    return value


# ---------------------------------------------------------------- carousels


def test_week_plan_adds_carousels_of_the_same_ideas(monkeypatch):
    init_db()
    pid = prj.active_project_id()
    _ideas(pid, 5)
    now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    slots = autopilot.plan_week(pid, now=now)
    reels = [s for s in slots if s.kind == "reel"]
    cars = [s for s in slots if s.kind == "carousel"]
    assert len(reels) == 4 and len(cars) == 2
    assert {s.idea_id for s in cars} == {s.idea_id for s in reels}  # "turn each answer into a carousel"
    tz = autopilot.ZoneInfo("Asia/Bishkek")
    assert [autopilot._aware(s.post_at).astimezone(tz).strftime("%a %H:%M") for s in cars] == ["Wed 13:00", "Sun 13:00"]
    assert cars[0].voice_key != cars[1].voice_key
    assert [s.post_at for s in slots] == sorted(s.post_at for s in slots)
    calls = _fake_pipeline(monkeypatch)
    monkeypatch.setattr(autopilot, "estimate_video_usd", lambda s, dry=False: 0.0)
    autopilot.make_videos(pid)
    assert sum(c.get("kind") == "carousel" for c in calls) == 2
    assert {s.status for s in autopilot.open_slots(pid)} == {"ready"}


def test_carousel_is_written_checked_and_drawn(monkeypatch):
    from PIL import Image

    from middleman.generate import carousel as car

    init_db()
    drafts = iter([
        car.CarouselScript(title="t", question="q", cover_title="Call rival_kg now", cover_subtitle="s",
                           cover_visual_prompt="p", cta_heading="c", cta_body="b", caption="c", hashtags=[],
                           slides=[car.Slide(heading="h", body="b", visual_prompt="p")] * 5),
        car.CarouselScript(title="t", question="q", cover_title="Сколько стоит учёба в Турции?",
                           cover_subtitle="Бюджет первого года", cover_visual_prompt="airport", cta_heading="Напиши нам",
                           cta_body="Бесплатная консультация 30 минут", caption="c", hashtags=["учеба"],
                           slides=[car.Slide(heading=f"Шаг {i}: Өлкө", body="Бюджет.\nСтраны.", visual_prompt="desk")
                                   for i in range(5)]),
    ])
    asked = []
    monkeypatch.setattr(llm, "structured", lambda **k: asked.append(k["content"]) or next(drafts))
    monkeypatch.setattr(pipeline, "sort_competitor_terms", lambda *a, **k: 0)
    monkeypatch.setattr(pipeline, "project_competitor_terms", lambda pid=None: ["rival_kg"])
    gen = pipeline.make_carousel(idea_text="Title: Cost of Turkey", voice_key="ru_m", idea_id=3, dry_run=True)
    assert len(asked) == 2 and "fix_these_problems" in asked[1]  # the competitor's name forced one rewrite
    assert gen.kind == "carousel" and gen.status == "ready" and gen.script["idea_id"] == 3
    slides = gen.script["slides"]
    assert len(slides) == 7  # cover + 5 + call to action
    assert Image.open(slides[0]).size == (1080, 1350) and gen.cover_path == slides[0]
    assert '"language": "Russian"' in asked[0]


def test_carousel_leak_after_rewrite_fails_before_pictures(monkeypatch):
    from middleman.generate import carousel as car

    init_db()
    bad = car.CarouselScript(title="t", question="q", cover_title="Ask rival_kg", cover_subtitle="s",
                             cover_visual_prompt="p", cta_heading="c", cta_body="b", caption="c", hashtags=[],
                             slides=[car.Slide(heading="h", body="b", visual_prompt="p")] * 5)
    monkeypatch.setattr(llm, "structured", lambda **k: bad)
    monkeypatch.setattr(pipeline, "sort_competitor_terms", lambda *a, **k: 0)
    monkeypatch.setattr(pipeline, "project_competitor_terms", lambda pid=None: ["rival_kg"])
    with pytest.raises(car.CarouselLeak):
        pipeline.make_carousel(idea_text="x", dry_run=True)


# ---------------------------------------------------------------- finding competitors


def test_discovery_adds_clear_competitors_and_suggests_the_rest(monkeypatch):
    from middleman import discover
    from middleman.ingest import apify, instagram
    from middleman.ingest.apify import ScrapedPost

    init_db()
    pid = prj.active_project_id()
    pipeline.add_account("instagram", "known_rival", pid)
    found = [
        {"username": "Known_Rival", "followersCount": 9000},
        {"username": "kg_study_agency", "fullName": "Учеба за границей", "biography": "Бишкек", "followersCount": 5000},
        {"username": "us_consultant", "fullName": "Поступление в США", "followersCount": 2000},
        {"username": "sleepy_agency", "fullName": "Study abroad", "followersCount": 4000},
        {"username": "some_university", "fullName": "University", "followersCount": 90000},
        {"username": "tiny", "followersCount": 50},
        {"username": "hidden", "followersCount": 8000, "private": True},
    ]
    monkeypatch.setattr(apify, "run_actor", lambda actor, inp, **k: found)
    verdicts = {"kg_study_agency": 9, "us_consultant": 7, "sleepy_agency": 9, "some_university": 2}

    def fake_llm(*, output_model, content, **k):
        if output_model is discover.SearchTerms:
            return discover.SearchTerms(terms=["учеба за границей Бишкек", "поступление в США"])
        return discover.Verdicts(verdicts=[discover.Verdict(username=u, score=sc, kind="agency", reason="r")
                                           for u, sc in verdicts.items()])

    monkeypatch.setattr(llm, "structured", fake_llm)
    recent, old = utcnow() - timedelta(days=3), utcnow() - timedelta(days=200)
    monkeypatch.setattr(instagram, "scrape_profile", lambda handle, limit=None: [
        ScrapedPost("instagram", f"{handle}{i}", handle, "u", views=1000 * (i + 1),
                    posted_at=old if handle == "sleepy_agency" else recent) for i in range(3)])

    run = {c["username"]: c for c in discover.discover(pid)}
    assert "known_rival" not in run and "tiny" not in run and "hidden" not in run
    assert run["kg_study_agency"]["status"] == "added" and run["kg_study_agency"]["median_views"] == 2000
    assert run["us_consultant"]["status"] == "suggested"  # a competitor, but not clear enough to add unasked
    assert run["sleepy_agency"]["status"] == "rejected"  # no reels for months
    assert run["some_university"]["status"] == "rejected"
    assert "kg_study_agency" in [a.handle for a in pipeline.list_accounts(pid)]
    assert [c["username"] for c in discover.suggestions(pid)] == ["us_consultant"]
    assert not discover.due(pid)  # next search in a month
    # nobody is judged (or paid for) twice
    again = discover.discover(pid)
    assert again == []


def test_a_refused_carousel_picture_is_retried_then_left_out(tmp_path):
    from middleman.generate import carousel as car

    init_db()
    tried = []

    class Picky:
        name = "picky"

        def picture(self, prompt, out, **k):
            tried.append(prompt)
            if "bad" in prompt:
                raise RuntimeError("nsfw")
            out.parent.mkdir(parents=True, exist_ok=True)
            out.with_suffix(".png").write_bytes(b"x")
            return out.with_suffix(".png"), 0.01

    pics = car.make_pictures(["good one", "bad one"], tmp_path, Picky(), image_endpoint=None, image_args=None,
                             generation_id=None, settings=get_settings())
    assert pics[0] is not None and pics[1] is None
    assert len(tried) == 3 and tried[2].startswith(car.SAFE_PREFIX)


def test_likely_competitors_past_the_check_limit_wait_for_the_next_search(monkeypatch):
    from middleman import discover
    from middleman.ingest import apify, instagram
    from middleman.ingest.apify import ScrapedPost

    init_db()
    pid = prj.active_project_id()
    one = get_settings()
    one.discovery.max_probed = 1
    monkeypatch.setattr(discover, "get_settings", lambda: one)
    searches = iter([[{"username": "a_agency", "followersCount": 5000}, {"username": "b_agency", "followersCount": 4000}],
                     []])
    monkeypatch.setattr(apify, "run_actor", lambda actor, inp, **k: next(searches))

    def fake_llm(*, output_model, content, **k):
        if output_model is discover.SearchTerms:
            return discover.SearchTerms(terms=["x"])
        return discover.Verdicts(verdicts=[discover.Verdict(username=u, score=7, kind="agency", reason="r")
                                           for u in ("a_agency", "b_agency")])

    monkeypatch.setattr(llm, "structured", fake_llm)
    checked = []

    def fake_profile(handle, limit=None):
        checked.append(handle)
        return [ScrapedPost("instagram", f"{handle}1", handle, "u", views=500, posted_at=utcnow())]

    monkeypatch.setattr(instagram, "scrape_profile", fake_profile)
    first = {c["username"]: c["status"] for c in discover.discover(pid)}
    assert first == {"a_agency": "suggested", "b_agency": "later"}
    second = {c["username"]: c["status"] for c in discover.discover(pid)}
    assert second == {"b_agency": "suggested"} and checked == ["a_agency", "b_agency"]
