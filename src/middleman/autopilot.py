"""Autopilot: the weekly content plan, made without anyone starting it.

Once a week (settings `autopilot.day` / `time`, or as soon as the bot is back if the Mac was asleep):
1. refresh competitors (a cheap refresh scan + analysis of their new top videos, playbook updated if needed);
2. turn new competitor hits into ideas (ideas.mine);
3. plan the week: the best ideas (plus one series episode), each in every posting language, on the posting days;
4. make the videos, as many as today's budget allows (the rest on the next check after the budget resets). With
   autopilot.picture_source chatgpt (the default) each script is written and voiced, then the post waits
   ("pictures") while the bot sends you the ChatGPT prompts; carousels ask for whole slides. Once your pictures
   are in, the video is animated and joins the pack. With "ai" the image model makes them, no waiting;
5. the bot sends them as one review pack; approved videos come back at their posting time with the caption.

Rejecting a planned video remakes that slot from the next idea (autopilot.replace_rejected).
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from typing import Any
from zoneinfo import ZoneInfo

from sqlmodel import col, select

from middleman import costs, ideas
from middleman import projects as prj
from middleman.config import Settings, get_settings
from middleman.db import get_state, session, set_state
from middleman.models import Generation, Idea, PlannedPost, utcnow

log = logging.getLogger(__name__)

Notify = Callable[[str], None]
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
OPEN = ("planned", "making", "pictures", "ready", "approved", "failed")  # slots still on the plan
ACTIVE = ("planned", "making", "pictures", "ready", "approved")


class NoIdeas(RuntimeError):
    pass


# ---------------------------------------------------------------- time helpers


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _hm(text: str) -> dtime:
    hh, mm = (int(x) for x in text.split(":"))
    return dtime(hh, mm)


def week_key(dt: datetime) -> str:
    y, w, _ = dt.isocalendar()
    return f"{y}-W{w:02d}"


def project_id(settings: Settings | None = None) -> int:
    ap = (settings or get_settings()).autopilot
    return prj.resolve(ap.project_id)


def last_run_moment(now: datetime, settings: Settings) -> datetime:
    """The most recent weekly run time (autopilot.day at autopilot.time, local) at or before `now`."""
    ap = settings.autopilot
    tz = ZoneInfo(ap.timezone)
    local = _aware(now).astimezone(tz)
    days_back = (local.weekday() - DAYS.index(ap.day.lower()[:3])) % 7
    moment = datetime.combine(local.date() - timedelta(days=days_back), _hm(ap.time), tz)
    if moment > local:
        moment -= timedelta(days=7)
    return moment.astimezone(UTC)


def _run_key(pid: int) -> str:
    return f"autopilot.last_run.{pid}"


def mark_run(pid: int, now: datetime | None = None) -> None:
    set_state(_run_key(pid), _aware(now or utcnow()).isoformat())


def last_run(pid: int) -> datetime | None:
    value = get_state(_run_key(pid))
    return datetime.fromisoformat(value) if value else None


def week_due(pid: int, now: datetime | None = None, settings: Settings | None = None) -> bool:
    """True when the weekly run has not started since its last scheduled moment (catches up after sleep)."""
    settings = settings or get_settings()
    done = last_run(pid)
    return done is None or done < last_run_moment(now or utcnow(), settings)


def slot_times(n: int, start: date, settings: Settings, *, days: list[str] | None = None,
               at: str | None = None) -> list[datetime]:
    """n posting times on the posting days of the 7 days from `start` (local time), as UTC. More posts than
    posting days: the extra ones go on the same days, 3 hours later."""
    ap = settings.autopilot
    tz = ZoneInfo(ap.timezone)
    wanted = {d.lower()[:3] for d in (days or ap.post_days)} or set(DAYS)
    days = [start + timedelta(days=i) for i in range(7) if DAYS[(start + timedelta(days=i)).weekday()] in wanted]
    base = _hm(at or ap.post_time)
    out = []
    for i in range(n):
        d = days[i % len(days)]
        extra = 3 * (i // len(days))
        t = datetime.combine(d, base, tz) + timedelta(hours=extra)
        out.append(t.astimezone(UTC))
    return sorted(out)


# ---------------------------------------------------------------- plan


def open_slots(pid: int, statuses: tuple[str, ...] = OPEN) -> list[PlannedPost]:
    with session() as s:
        return list(s.exec(select(PlannedPost).where(PlannedPost.project_id == pid, col(PlannedPost.status).in_(statuses))
                           .order_by(PlannedPost.post_at)))


def upcoming(pid: int, now: datetime | None = None) -> list[PlannedPost]:
    """This plan's slots: everything not posted yet plus the last few days, in posting order."""
    now = now or utcnow()
    with session() as s:
        rows = list(s.exec(select(PlannedPost).where(PlannedPost.project_id == pid).order_by(PlannedPost.post_at)))
    return [p for p in rows if p.error != "test run"
            and (_aware(p.post_at) >= now - timedelta(days=2) or p.status in ACTIVE)]


def voices(settings: Settings) -> list[str | None]:
    keys = [k for k in settings.autopilot.voices if settings.voice.option(k)]
    return keys or [None]  # None = the brand's own voice


def pick_ideas(pid: int, k: int, settings: Settings) -> list[Idea]:
    """Series episodes first (up to max_series_per_week), then the best-scoring new ideas."""
    ap = settings.autopilot
    picked: list[Idea] = []
    for series in ideas.list_series(pid):
        if len(picked) >= min(k, ap.max_series_per_week):
            break
        if series.active and (ep := ideas.next_episode(series.id)):  # type: ignore[arg-type]
            picked.append(ep)
    taken = {i.id for i in picked}
    pool = [i for i in ideas.top_ideas(pid, 200) if i.id not in taken and not i.series_id]
    good = [i for i in pool if i.score >= ap.min_score]
    picked += good[: k - len(picked)]
    if len(picked) < k:  # running low: use weaker ideas rather than skipping a post
        rest = [i for i in pool if i not in good]
        picked += rest[: k - len(picked)]
    return picked


def plan_week(pid: int | None = None, notify: Notify = log.info, *, now: datetime | None = None,
              settings: Settings | None = None, n: int | None = None,
              n_carousels: int | None = None) -> list[PlannedPost]:
    """Plan the next 7 days of posts, starting after the last post already planned (never double-booked)."""
    settings = settings or get_settings()
    ap = settings.autopilot
    pid = prj.resolve(pid if pid is not None else ap.project_id)
    now = now or utcnow()
    tz = ZoneInfo(ap.timezone)
    start = _aware(now).astimezone(tz).date() + timedelta(days=1)
    booked = [s for s in open_slots(pid, ACTIVE) if _aware(s.post_at) > now]
    if booked:
        start = max(start, _aware(booked[-1].post_at).astimezone(tz).date() + timedelta(days=1))

    keys = voices(settings)
    n = max(1, n or ap.reels_per_week)
    n_ideas = math.ceil(n / len(keys)) if ap.pair_languages else n
    chosen = pick_ideas(pid, n_ideas, settings)
    if not chosen:
        raise NoIdeas("no ideas yet: add competitors, a student question or a series first")
    if len(chosen) < n_ideas:
        notify(f"Only {len(chosen)} ideas left; planning fewer videos. Forward student questions to add more.")

    parity = int(week_key(datetime.combine(start, dtime(12), tz)).split("W")[1]) % len(keys)
    pairs: list[tuple[Idea, str | None]] = []
    if ap.pair_languages:  # round r: idea i in voice (i + r + parity); first language alternates per idea and week
        for r in range(len(keys)):
            pairs += [(idea, keys[(i + r + parity) % len(keys)]) for i, idea in enumerate(chosen)]
    else:
        pairs = [(idea, keys[(i + parity) % len(keys)]) for i, idea in enumerate(chosen)]
    pairs = pairs[:n]
    times = slot_times(len(pairs), start, settings)
    plan: list[tuple[Idea, str | None, datetime, str]] = [(i, v, t, "reel") for (i, v), t in zip(pairs, times)]

    # carousels: the week's ideas again as something to save and share, the language alternating
    n_car = ap.carousels_per_week if n_carousels is None else n_carousels
    if n_car > 0:
        car_ideas = chosen[:n_car]
        if len(car_ideas) < n_car:
            taken = {i.id for i in chosen}
            car_ideas += [i for i in pick_ideas(pid, n_car + len(chosen), settings) if i.id not in taken][
                : n_car - len(car_ideas)]
        car_times = slot_times(len(car_ideas), start, settings, days=ap.carousel_days, at=ap.carousel_time)
        plan += [(idea, keys[(i + parity + 1) % len(keys)], t, "carousel")
                 for i, (idea, t) in enumerate(zip(car_ideas, car_times))]

    slots = []
    with session() as s:
        for idea, voice, at, kind in sorted(plan, key=lambda x: x[2]):
            slot = PlannedPost(project_id=pid, week=week_key(at), idea_id=idea.id, voice_key=voice,  # type: ignore[arg-type]
                               post_at=at, kind=kind)
            s.add(slot)
            slots.append(slot)
        s.commit()
        for slot in slots:
            s.refresh(slot)
    for idea in {i.id: i for i, *_ in plan}.values():
        ideas.set_status(idea.id, "planned")  # type: ignore[arg-type]
    n_reels = sum(1 for *_, k in plan if k == "reel")
    notify(f"Planned {n_reels} Reels and {len(plan) - n_reels} carousels from {len({i.id for i, *_ in plan})} ideas.")
    return slots


# ---------------------------------------------------------------- make the videos


def estimate_video_usd(settings: Settings, dry_run: bool = False) -> float:
    from middleman.deliver.messages import estimate_video_usd as est

    return est(settings, dry_run)


def estimate_carousel_usd(settings: Settings, dry_run: bool = False) -> float:
    c = settings.carousel
    pictures = {"all": c.max_slides + 1, "cover": 1, "none": 0}[c.pictures]
    return c.text_usd + (0 if dry_run else pictures * c.picture_usd)


def estimate_usd(kind: str, settings: Settings, dry_run: bool = False) -> float:
    return estimate_carousel_usd(settings, dry_run) if kind == "carousel" else estimate_video_usd(settings, dry_run)


def _set(slot_id: int, **fields: Any) -> None:
    with session() as s:
        slot = s.get(PlannedPost, slot_id)
        assert slot is not None
        for k, v in fields.items():
            setattr(slot, k, v)
        s.commit()


def attach(slot_id: int, gen_id: int) -> None:
    """A remade post takes over its slot, waiting for approval again."""
    _set(slot_id, generation_id=gen_id, status="ready")


def get_slot(slot_id: int) -> PlannedPost | None:
    with session() as s:
        return s.get(PlannedPost, slot_id)


def slot_for_generation(gen_id: int, *, via_parents: bool = False) -> PlannedPost | None:
    """The slot this video was made for. via_parents: also for a copy made from it (🪝 New hook, 🎨 New visuals)."""
    with session() as s:
        gid: int | None = gen_id
        for _ in range(10 if via_parents else 1):
            if gid is None:
                break
            slot = s.exec(select(PlannedPost).where(PlannedPost.generation_id == gid)
                          .order_by(col(PlannedPost.id).desc())).first()
            if slot is not None:
                return slot
            g = s.get(Generation, gid)
            gid = g.parent_id if g else None
    return None


def to_make(pid: int, settings: Settings, now: datetime | None = None) -> list[PlannedPost]:
    """Slots that still need a video: planned, or failed with tries left, and not past their posting time."""
    now = now or utcnow()
    return [s for s in open_slots(pid, ("planned", "failed"))
            if _aware(s.post_at) > now and (s.status == "planned" or s.attempts < settings.autopilot.max_attempts)]


def make_videos(pid: int | None = None, notify: Notify = log.info, *, dry_run: bool = False,
                slot_ids: list[int] | None = None) -> list[Generation]:
    """Make the videos of planned slots, earliest post first, while today's budget allows. Returns the finished ones
    and the ones now waiting for the user's ChatGPT pictures (status draft, stage "pictures"; their slot is
    "pictures"). A video that fails is retried on the next run (up to autopilot.max_attempts)."""
    from middleman import pipeline

    settings = get_settings()
    pid = prj.resolve(pid if pid is not None else settings.autopilot.project_id)
    todo = to_make(pid, settings)
    if slot_ids is not None:
        todo = [s for s in todo if s.id in slot_ids]
    made: list[Generation] = []
    for i, slot in enumerate(todo, start=1):
        est = estimate_usd(slot.kind, settings, dry_run)
        left = settings.generation.daily_budget_usd - costs.spent_today()
        if est > left:
            notify(f"Budget left today ${left:.2f} < ~${est:.2f} per video: the other {len(todo) - i + 1} "
                   "video(s) are made on the next check after the budget resets.")
            break
        idea = ideas.get_idea(slot.idea_id)
        if idea is None:
            _set(slot.id, status="skipped", error="idea removed")  # type: ignore[arg-type]
            continue
        what = "Carousel" if slot.kind == "carousel" else "Video"
        notify(f"{what} {i}/{len(todo)}: {idea.title} ({slot.voice_key or 'brand voice'})")
        _set(slot.id, status="making", attempts=slot.attempts + 1, error=None)  # type: ignore[arg-type]
        try:
            if slot.kind == "carousel":
                design = "chatgpt" if settings.autopilot.picture_source == "chatgpt" else "drawn"
                gen = pipeline.make_carousel(idea_text=ideas.brief(idea), project_id=pid, voice_key=slot.voice_key,
                                             idea_id=idea.id, dry_run=dry_run, notify=notify, design=design)
                _set(slot.id, generation_id=gen.id, status="ready")  # type: ignore[arg-type]
                made.append(gen)
                continue
            gen = pipeline.generate_video(mode="planned", user_text=ideas.brief(idea), idea_id=idea.id, review=True,
                                          dry_run=dry_run, notify=notify, project_id=pid, voice_key=slot.voice_key,
                                          format_name=idea.format_name)
            _set(slot.id, generation_id=gen.id)  # type: ignore[arg-type]
            gen = pipeline.produce(gen.id, dry_run=dry_run, notify=notify,  # type: ignore[arg-type]
                                   picture_source=settings.autopilot.picture_source)
        except pipeline.PicturesNeeded as e:  # scripts (and voices) are made; the user's pictures come next
            for gid in e.gen_ids:
                _set(slot.id, generation_id=gid, status="pictures")  # type: ignore[arg-type]
                if (waiting := pipeline.get_generation(gid)) is not None:
                    made.append(waiting)
            continue
        except (costs.BudgetExceeded, pipeline.Cancelled):
            _set(slot.id, status="planned", attempts=slot.attempts)  # type: ignore[arg-type]
            raise
        except Exception as e:  # one bad video must not stop the week
            log.exception("autopilot video for slot %s failed", slot.id)
            _set(slot.id, status="failed", error=f"{type(e).__name__}: {e}"[:500])  # type: ignore[arg-type]
            notify(f"That one failed ({type(e).__name__}); it is retried on the next run.")
            continue
        _set(slot.id, status="ready")  # type: ignore[arg-type]
        ideas.set_status(idea.id, "made")  # type: ignore[arg-type]
        made.append(gen)
    return made


def finished(gen: Generation) -> PlannedPost | None:
    """A post made outside a run (its ChatGPT pictures arrived, or a 🔄 New carousel) takes its place on the plan:
    its own slot if it was waiting for pictures, else the slot of the post it replaces."""
    if gen.status != "ready" or gen.provider == "stub":
        return None
    slot = slot_for_generation(gen.id)
    if slot is not None and slot.status == "pictures":
        _set(slot.id, status="ready")  # type: ignore[arg-type]
        ideas.set_status(slot.idea_id, "made")
        return get_slot(slot.id)  # type: ignore[arg-type]
    old = slot_for_generation(gen.parent_id) if gen.kind == "carousel" and gen.parent_id else None
    if old is not None and old.status in ("ready", "rejected", "pictures") and old.error != "replaced":
        attach(old.id, gen.id)  # type: ignore[arg-type]
        return get_slot(old.id)  # type: ignore[arg-type]
    return None


def waiting_for_pictures(pid: int) -> list[int]:
    """Generation ids of planned posts still waiting for the user's ChatGPT pictures, earliest post first."""
    return [s.generation_id for s in open_slots(pid, ("pictures",)) if s.generation_id and _aware(s.post_at) > utcnow()]


def run_week(pid: int | None = None, notify: Notify = log.info, *, dry_run: bool = False,
             refresh: bool | None = None) -> list[Generation]:
    """The whole weekly run: refresh competitors -> new ideas -> plan -> make the videos."""
    from middleman import pipeline

    settings = get_settings()
    pid = prj.resolve(pid if pid is not None else settings.autopilot.project_id)
    if dry_run:
        return test_run(pid, notify)
    mark_run(pid)  # also when it fails: the next try is next week's run or a manual one, not every check
    from middleman import discover

    if discover.due(pid):
        try:
            discover.discover(pid, notify)
        except (costs.BudgetExceeded, pipeline.Cancelled):
            raise
        except Exception as e:  # finding new competitors can wait a month
            log.exception("competitor discovery failed")
            notify(f"Finding new competitors failed ({type(e).__name__}); trying again next run.")
            discover.mark_tried(pid)
    refresh = settings.autopilot.refresh_competitors if refresh is None else refresh
    if refresh and pipeline.list_accounts(pid):
        notify("Checking competitors for new hits...")
        try:
            reports = pipeline.analyze_accounts(None, notify, project_id=pid)
            pipeline.update_playbook(None, reports, notify, project_id=pid)
        except (costs.BudgetExceeded, pipeline.Cancelled):
            raise
        except Exception as e:  # stale competitor data is fine for one week
            notify(f"Competitor refresh failed ({type(e).__name__}: {str(e)[:200]}); planning from known ideas.")
    if pipeline.list_accounts(pid):
        ideas.mine(pid, notify)
    if not [s for s in open_slots(pid, ACTIVE) if _aware(s.post_at) > utcnow() + timedelta(days=2)]:
        plan_week(pid, notify, settings=settings)
    else:
        notify("Next week is already planned.")
    return make_videos(pid, notify, dry_run=dry_run)


def test_run(pid: int, notify: Notify = log.info) -> list[Generation]:
    """A cheap preview: the top idea in every posting language, real scripts and voice, placeholder visuals. The
    test slots are taken off the plan afterwards and the idea goes back to the list."""
    settings = get_settings()
    if not ideas.top_ideas(pid, 1) and pipeline_accounts(pid):
        ideas.mine(pid, notify)
    slots = plan_week(pid, notify, settings=settings, n=len(voices(settings)), n_carousels=1)
    try:
        return make_videos(pid, notify, dry_run=True, slot_ids=[s.id for s in slots])  # type: ignore[misc]
    finally:
        for slot in slots:
            _set(slot.id, status="skipped", error="test run")  # type: ignore[arg-type]
            ideas.set_status(slot.idea_id, "new")


def pipeline_accounts(pid: int) -> list[Any]:
    from middleman import pipeline

    return pipeline.list_accounts(pid)


def next_run(pid: int, now: datetime | None = None, settings: Settings | None = None) -> datetime:
    settings = settings or get_settings()
    now = now or utcnow()
    return _aware(now) if week_due(pid, now, settings) else last_run_moment(now, settings) + timedelta(days=7)


# ---------------------------------------------------------------- review, replace, post


def record_decision(gen_id: int, decision: str) -> PlannedPost | None:
    """Keep the slot in step with Approve / Reject on its video."""
    slot = slot_for_generation(gen_id, via_parents=decision == "approved")
    if slot is None:
        return None
    if decision == "approved" and slot.status in ("ready", "rejected") and slot.error != "replaced":
        _set(slot.id, status="approved", generation_id=gen_id)  # type: ignore[arg-type]  # a copy may win
    elif decision == "rejected" and slot.status in ("ready", "approved") and slot.generation_id == gen_id:
        _set(slot.id, status="rejected")  # type: ignore[arg-type]
    return get_slot(slot.id)  # type: ignore[arg-type]


def approve_all(pid: int) -> list[int]:
    """Approve every finished, undecided video of the plan. Returns their generation ids."""
    from middleman import pipeline

    ids = []
    for slot in open_slots(pid, ("ready",)):
        if slot.generation_id:
            pipeline.record_decision(slot.generation_id, "approved")
            _set(slot.id, status="approved")  # type: ignore[arg-type]
            ids.append(slot.generation_id)
    return ids


def replace_slot(gen_id: int) -> PlannedPost | None:
    """Put the next idea into a rejected video's slot (same language and posting time). The video is made by
    make_videos. None if the video wasn't planned or there are no ideas left."""
    slot = slot_for_generation(gen_id)
    if slot is None or slot.status != "rejected" or slot.error == "replaced" or _aware(slot.post_at) <= utcnow():
        return None
    settings = get_settings()
    nxt = pick_ideas(slot.project_id, 1, settings)
    if not nxt:
        return None
    with session() as s:
        new = PlannedPost(project_id=slot.project_id, week=slot.week, idea_id=nxt[0].id,  # type: ignore[arg-type]
                          voice_key=slot.voice_key, post_at=slot.post_at, kind=slot.kind)
        old = s.get(PlannedPost, slot.id)
        assert old is not None
        old.status, old.error = "rejected", "replaced"
        s.add(new)
        s.commit()
        s.refresh(new)
    ideas.set_status(nxt[0].id, "planned")  # type: ignore[arg-type]
    return new


def due_posts(pid: int, now: datetime | None = None) -> list[PlannedPost]:
    """Slots whose posting time has come and that were not sent as a reminder yet (approved, or still waiting
    for a decision)."""
    now = now or utcnow()
    return [s for s in open_slots(pid, ("approved", "ready")) if _aware(s.post_at) <= now and s.reminded_at is None]


def mark_reminded(slot_id: int) -> None:
    _set(slot_id, reminded_at=utcnow())


def mark_posted(slot_id: int, posted: bool = True) -> None:
    _set(slot_id, status="posted" if posted else "skipped")


def expire_missed(pid: int, now: datetime | None = None) -> int:
    """Slots whose time passed without a video are dropped from the plan (their idea goes back to the list)."""
    now = now or utcnow()
    n = 0
    for slot in open_slots(pid, ("planned", "failed", "pictures")):
        if _aware(slot.post_at) <= now:
            _set(slot.id, status="skipped", error=slot.error or "no video in time")  # type: ignore[arg-type]
            idea = ideas.get_idea(slot.idea_id)
            if idea and idea.status == "planned":
                ideas.set_status(idea.id, "new")  # type: ignore[arg-type]
            n += 1
    return n


def plan_rows(pid: int, now: datetime | None = None) -> list[dict[str, Any]]:
    """The plan as rows for messages: local time, language, title, status."""
    settings = get_settings()
    tz = ZoneInfo(settings.autopilot.timezone)
    rows = []
    for slot in upcoming(pid, now):
        idea = ideas.get_idea(slot.idea_id)
        opt = settings.voice.option(slot.voice_key)
        rows.append({"id": slot.id, "kind": slot.kind, "at": _aware(slot.post_at).astimezone(tz),
                     "voice": opt.label if opt else "brand voice",
                     "title": idea.title if idea else "?", "status": slot.status, "gen_id": slot.generation_id,
                     "error": slot.error})
    return rows
