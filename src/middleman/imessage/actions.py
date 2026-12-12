"""What the iMessage assistant can do. Each function is one tool: it checks who is asking and what it would cost,
then reads data or queues paid work, and returns a short plain-text result for the assistant to put in its own
words. Finished work (a script to read, a video) is texted to the chat by the job itself.

Money rules live here, in code, not in the prompt:
- guests (anyone but the owner) may spend imessage.guest_allowance_usd in total, and all guests together
  imessage.guest_daily_cap_usd per day; everyone counts against the daily budget;
- a step above imessage.confirm_above_usd needs price_quote first and a yes in a later text (video_make etc.
  refuse otherwise), so a misread message can never start a paid video.
"""

from __future__ import annotations

import html
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlmodel import col, select

from middleman import costs, pipeline
from middleman import projects as prj
from middleman.config import Brand, Settings, get_settings
from middleman.db import (
    ACTIVE_PROJECT_KEY,
    get_state,
    session,
    set_runtime_override,
    set_state,
)
from middleman.deliver import messages as m
from middleman.imessage import outbox, store
from middleman.imessage.jobs import QUEUE, Chat, GuestLimit
from middleman.imessage.models import ChatProfile
from middleman.models import Generation, Project

QUOTE_TTL_S = 30 * 60
BRAND_USD = 0.03
VOICE_USD = 0.06
STYLE_USD = 0.03
MAX_SCRIPTS = 3
OWNER_ONLY = "Only the owner of this Shipmas line can do that."


# ------------------------------------------------------------------ helpers

def plain(text: str) -> str:
    """Telegram HTML -> iMessage text: links become 'text (url)', bold stays bold (**…**, sent as Linq bold)."""
    text = re.sub(r'<a href="([^"]+)">([^<]*)</a>', r"\2 (\1)", text)
    text = re.sub(r"<b>\s*(.*?)\s*</b>", lambda mt: f"**{mt.group(1)}**" if mt.group(1) else "", text, flags=re.DOTALL)
    text = re.sub(r"</?(i|u|code|pre|s)>", "", text)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


def settings_ai() -> Settings:
    """Settings as iMessage videos use them: pictures always made by AI (no ChatGPT pictures over iMessage)."""
    s = get_settings().model_copy(deep=True)
    s.generation.picture_source = "ai"
    return s


def owner_project_id() -> int:
    """The owner's active project, read without touching cost attribution (a job may be running)."""
    pid = get_state(ACTIVE_PROJECT_KEY)
    p = prj.get_project(pid) if pid else None
    if p is None or p.archived or p.guest_chat:
        return prj.active_project_id()
    return p.id  # type: ignore[return-value]


def project_of(chat: Chat) -> Project:
    p = prj.get_project(chat.project_id) if chat.project_id else None
    assert p is not None, "chat has no project"
    return p


def brand_of(chat: Chat) -> Brand:
    return Brand.model_validate(project_of(chat).brand or {})


def guest_project_ids() -> list[int]:
    with session() as s:
        return [p for p in s.exec(select(Project.id).where(col(Project.guest_chat).is_not(None)))]  # type: ignore[misc]


def spending_problem(chat: Chat, usd: float) -> str | None:
    """Why `usd` can't be spent now, or None."""
    s = get_settings()
    budget = s.generation.daily_budget_usd
    spent_today = costs.spent_today()
    if spent_today + usd > budget:
        if chat.owner:
            return (f"That costs about ${usd:.2f}, and ${spent_today:.2f} of today's ${budget:.2f} budget is already "
                    "spent. Raise the budget (budget_set) or wait until tomorrow (UTC).")
        return "Shipmas has reached its spending limit for today. Try again tomorrow."
    if chat.owner:
        return None
    im = s.imessage
    left = im.guest_allowance_usd - costs.spent_by_projects([chat.project_id] if chat.project_id else [])
    if usd > left:
        return (f"That costs about ${usd:.2f}, and only ${max(left, 0):.2f} is left of the free "
                f"${im.guest_allowance_usd:.2f} each person gets.")
    if costs.spent_by_projects(guest_project_ids(), since=costs.start_of_today()) + usd > im.guest_daily_cap_usd:
        return "Free videos are used up for today. Try again tomorrow."
    return None


def _check(chat: Chat, usd: float) -> None:
    problem = spending_problem(chat, usd)
    if problem:
        raise GuestLimit(problem)


def _profile(chat: Chat) -> ChatProfile:
    with session() as s:
        p = s.get(ChatProfile, chat.key)
        assert p is not None
        return p


def _save_quote(chat: Chat, kind: str, target: int, usd: float) -> None:
    with session() as s:
        p = s.get(ChatProfile, chat.key)
        assert p is not None
        p.quote = {"kind": kind, "target": target, "usd": round(usd, 2), "turn": chat.turn, "at": time.time()}
        s.add(p)
        s.commit()


def _confirmed(chat: Chat, kind: str, target: int) -> str | None:
    """None when this step was quoted in an earlier text (and recently); otherwise what to do first."""
    q = _profile(chat).quote or {}
    if q.get("kind") != kind or q.get("target") != target or time.time() - float(q.get("at") or 0) > QUOTE_TTL_S:
        return "Not confirmed: call price_quote for this first, tell the user the price, and wait for their yes."
    if int(q.get("turn") or 0) >= chat.turn:
        return "Wait for the user's yes in their next message before starting it."
    return None


def _clear_quote(chat: Chat) -> None:
    with session() as s:
        p = s.get(ChatProfile, chat.key)
        if p:
            p.quote = {}
            s.add(p)
            s.commit()


def _gen(chat: Chat, video: int) -> Generation | str:
    g = pipeline.get_generation(int(video))
    if g is None:
        return f"There is no video #{video}."
    if chat.owner:
        if g.project_id in guest_project_ids():
            return f"Video #{video} belongs to someone else."
    elif g.project_id != chat.project_id:
        return f"There is no video #{video} in this chat."
    return g


def _queued(place: int, what: str) -> str:
    if place <= 1:
        return f"Started: {what}. I'll text the result when it's ready."
    return f"Queued: {what}. {place - 1} job(s) ahead; I'll text the result when it's ready."


def _send(chat: Chat, text: str, effect: str | None = None) -> None:
    outbox.text(chat.linq_chat_id, text, effect=effect)


def _people(pid: int | None) -> str:
    try:
        return prj.get_project(pid).brand.get("characters", "") if pid else ""  # type: ignore[union-attr]
    except AttributeError:
        return ""


def script_text(gen: Generation) -> str:
    """A script to read in iMessage: the title, what is said, and the one thing to reply (no scene list, no picture
    prompts, no settings: Shipmas picked those)."""
    sc = gen.script or {}
    scenes = sc.get("scenes") or []
    said = " ".join(" ".join((x.get("voiceover") or "").split()) for x in scenes)
    video = _video_usd(gen, "video")
    return (f"📝 **#{gen.id} · {sc.get('title', 'Script')}**\n\n{said}\n\n"
            f"Say **make it** for the video (about ${video:.2f}), or what to change.")


def _send_draft(chat: Chat, gen: Generation) -> None:
    _send(chat, script_text(gen))


def _deliver_video(chat: Chat, gen: Generation) -> None:
    from middleman.media import shrink_to

    gen = pipeline.get_generation(gen.id) or gen  # type: ignore[arg-type]
    if gen.video_path:
        video = shrink_to(Path(gen.video_path), get_settings().imessage.max_video_mb)
        outbox.file(chat.linq_chat_id, video, f"🎬 #{gen.id} · {(gen.script or {}).get('title', 'Your video')}")
    what = "test video" if gen.provider == "stub" else "video"
    _send(chat, f"🎉 **Your {what} #{gen.id} is ready!**\n\nSay **another** for a new one, **caption** for the post "
                "text, or tell me what to change.", effect="fireworks")
    pipeline._update(gen.id, status="delivered")  # type: ignore[arg-type]


def caption_show(chat: Chat, video: int) -> str:
    """The post text for a video (caption + hashtags), texted on its own so it's easy to copy."""
    g = _gen(chat, video)
    if isinstance(g, str):
        return g
    sc = g.script or {}
    tags = " ".join(f"#{h}" for h in sc.get("hashtags", []))
    text = f"{sc.get('caption', '')}\n\n{tags}".strip()
    if not text:
        return f"#{video} has no caption yet."
    _send(chat, text)
    return f"Sent the caption of #{video} as its own text (to copy). Don't repeat it."


def _produce_failed(gen_id: int, e: Exception) -> str | None:
    from middleman.generate.video.base import ScenesFailed

    if isinstance(e, ScenesFailed | RuntimeError) and not isinstance(e, costs.BudgetExceeded | GuestLimit):
        return plain(m.produce_failed(gen_id, e)).replace("Tap Continue", f'Say "continue #{gen_id}"').replace(
            "then tap Continue", f'then say "continue #{gen_id}"')
    return None


def voice_list() -> str:
    return ", ".join(f"{v.key} ({v.label})" for v in get_settings().voice.voices)


def style_list() -> str:
    return ", ".join(f"{v.key} ({v.label})" for v in get_settings().generation.styles)


# ------------------------------------------------------------------ reactions

REACTION_MAX = 8  # characters: one emoji, maybe with a skin tone or a joiner


def react(chat: Chat, emoji: str) -> str:
    """An emoji tapback on the text being answered, like a friend would leave."""
    emoji = (emoji or "").strip()
    if not chat.message_id:
        return "Nothing to react to."
    if not emoji or len(emoji) > REACTION_MAX or any(c.isalnum() for c in emoji):
        return "Use a single emoji."
    if (chat.service or "").upper() == "SMS":
        return "Skipped: on SMS a reaction arrives as an extra text."
    return {"sent": "Reacted.", "held": "Reacted (replies are off)."}.get(outbox.react(chat.message_id, emoji),
                                                                        "The reaction didn't go through.")


# ------------------------------------------------------------------ idea list (free)

def ideas_list(chat: Chat) -> str:
    items = store.open_items(chat.key)
    if not items:
        return "The idea list is empty."
    return "Idea list:\n" + "\n".join(f"{i}. {t}" for i, t in enumerate(items, 1))


def ideas_add(chat: Chat, items: list[str]) -> str:
    owner_pid = owner_project_id() if chat.owner else None
    added = store.add_items(chat.key, [i for i in items if i.strip()], owner_project=owner_pid)
    return f"Added {len(added)}. " + ideas_list(chat)


def ideas_done(chat: Chat, items: list[str]) -> str:
    done, missing = store.cross_off(chat.key, items)
    out = []
    if done:
        out.append("Crossed off: " + "; ".join(done) + ".")
    if missing:
        out.append("Not on the list: " + "; ".join(missing) + ".")
    return " ".join(out) + " " + ideas_list(chat)


# ------------------------------------------------------------------ business profile

def business_show(chat: Chat) -> str:
    brand = brand_of(chat)
    if brand.is_template():
        return "No business profile yet: ask the user to describe their business (or send its website)."
    return plain(m.brand_text(brand))


def business_set(chat: Chat, description: str) -> str:
    if len(description.strip()) < 15:
        return "Too short: ask for a few sentences about the business, or its website."
    problem = spending_problem(chat, BRAND_USD)
    if problem:
        return problem
    pid = chat.project_id
    brand = brand_of(chat)
    fresh = brand.is_template()

    def work(notify: Callable[[str], None]) -> Any:
        notify("Writing the business profile...")
        _check(chat, BRAND_USD)
        draft = prj.draft_brand(brand.name, description, brand) if fresh else prj.revise_brand(brand, description)
        prj.save_brand(pid, draft.profile)  # type: ignore[arg-type]
        return draft

    def done(draft: Any) -> None:
        from middleman.imessage import onboarding

        setup_text = onboarding.after_profile(chat, draft.profile)  # during the guided setup: the sample looks
        name = draft.profile.name or "your business"
        _send(chat, setup_text or f"Got it: **{name}** 👍\n\nSay **new video** when you're ready.")

    place = QUEUE.submit(chat, "writing the business profile", work, done)
    return _queued(place, "writing the business profile")


# ------------------------------------------------------------------ quick videos (no script to read first)

def quick_video_usd() -> float:
    """What one iMessage video (imessage.video_seconds, about 3 scenes) costs: script, voice, pictures, clips."""
    s = settings_ai()
    n = 3
    return m.estimate_video_usd(s, scene_s=[s.imessage.video_seconds / n] * n)


def make_quick_video(chat: Chat, idea: str, notify: Callable[[str], None], style_key: str | None = None,
                     on_script: Callable[[Generation], None] | None = None) -> Generation:
    """Script and video in one go: Shipmas picks the voice (the brand's), the length and the look (the project's
    last one, unless given). Runs inside a queued job."""
    g = pipeline.generate_video(mode="own_idea", user_text=idea, notify=notify, project_id=chat.project_id,
                                review=True, style_key=style_key, seconds=get_settings().imessage.video_seconds)
    if on_script:
        on_script(g)
    return pipeline.produce(g.id, notify=notify, picture_source="ai")  # type: ignore[arg-type]


def _auto_idea(chat: Chat) -> str:
    """The next video's idea when the user gave none: their idea list first, then the business profile."""
    items = store.open_items(chat.key)
    if items:
        return items[0]
    brand = brand_of(chat)
    angles = brand.content_angles or brand.pains or ["who it's for and the main benefit"]
    with session() as s:
        made = len(list(s.exec(select(Generation.id).where(Generation.project_id == chat.project_id))))
    return f"Video idea: {angles[made % len(angles)]}."


def video_new(chat: Chat, idea: str = "") -> str:
    """A new finished video, straight away, after the user said yes to the quoted price (price_quote kind new)."""
    if brand_of(chat).is_template():
        return "No business profile yet: ask the user to describe their business first (business_set)."
    not_yet = _confirmed(chat, "new", 0)
    if not_yet:
        return not_yet
    usd = quick_video_usd()
    problem = spending_problem(chat, usd)
    if problem:
        return problem
    _clear_quote(chat)
    idea = idea.strip() or _auto_idea(chat)
    failed_id: list[int] = []

    def work(notify: Callable[[str], None]) -> Generation:
        _check(chat, usd)
        return make_quick_video(chat, idea, notify, on_script=lambda g: failed_id.append(g.id))  # type: ignore[arg-type]

    def failed(e: Exception) -> str | None:
        return _produce_failed(failed_id[-1], e) if failed_id else None

    place = QUEUE.submit(chat, "making a new video", work, lambda gen: _deliver_video(chat, gen), failed)
    return _queued(place, f"a new {get_settings().imessage.video_seconds}-second video (ready in about 5 minutes)")


# ------------------------------------------------------------------ scripts (Sonnet writes them)

def scripts_write(chat: Chat, idea: str = "", count: int = 1, voice: str = "", format_name: str = "") -> str:
    s = get_settings()
    pid = chat.project_id
    if brand_of(chat).is_template():
        return "No business profile yet: ask the user to describe their business first (business_set)."
    count = max(1, min(int(count or 1), MAX_SCRIPTS if chat.owner else 1))
    voice_key = voice.strip() or None
    if voice_key and s.voice.option(voice_key) is None:
        return f"Unknown voice '{voice}'. Voices: {voice_list()}."
    idea = idea.strip()
    if not idea and pipeline.latest_playbook(pid) is None:
        items = store.open_items(chat.key)
        hint = (" Their idea list: " + "; ".join(items[:8]) + ".") if items else ""
        return "Ask what the video should be about (no playbook for this business yet)." + hint
    formats = pipeline.playbook_formats(pid)
    fmt = next((f for f in formats if format_name and format_name.lower() in f.lower()), None)
    usd = count * m.SCRIPT_USD
    problem = spending_problem(chat, usd)
    if problem:
        return problem
    seconds = s.imessage.video_seconds

    def work(notify: Callable[[str], None]) -> list[Generation]:
        out = []
        for _ in range(count):
            _check(chat, m.SCRIPT_USD)
            if idea:
                out.append(pipeline.generate_video(mode="own_idea", user_text=idea, notify=notify, project_id=pid,
                                                   review=True, voice_key=voice_key, seconds=seconds))
            else:
                out.append(pipeline.generate_video(notify=notify, project_id=pid, review=True, voice_key=voice_key,
                                                   format_name=fmt, seconds=seconds))
        return out

    def done(gens: list[Generation]) -> None:
        for g in gens:
            _send_draft(chat, g)

    what = f"writing {count} script{'s' if count > 1 else ''}"
    return _queued(QUEUE.submit(chat, what, work, done), what) + f" Scripts cost about ${usd:.2f}."


def videos_list(chat: Chat) -> str:
    pids = [chat.project_id] if chat.project_id else []
    with session() as s:
        rows = list(s.exec(select(Generation).where(col(Generation.project_id).in_(pids))
                           .order_by(col(Generation.id).desc()).limit(10)))
    if not rows:
        return "No scripts or videos yet."
    names = {"draft": "script, waiting", "running": "being made", "ready": "ready", "delivered": "sent",
             "failed": "stopped halfway", "dropped": "dropped"}
    return "\n".join(f"#{g.id} {(g.script or {}).get('title', '(untitled)')}: {names.get(g.status, g.status)}"
                     + (f", {g.decision}" if g.decision else "") for g in rows)


def script_show(chat: Chat, video: int) -> str:
    g = _gen(chat, video)
    if isinstance(g, str):
        return g
    if not g.script:
        return f"#{video} has no script yet."
    _send_draft(chat, g)
    return f"Sent the script of #{video}."


def _draft_job(chat: Chat, title: str, usd: float, work: Callable[[Callable[[str], None]], Generation]) -> str:
    problem = spending_problem(chat, usd)
    if problem:
        return problem

    def run(notify: Callable[[str], None]) -> Generation:
        _check(chat, usd)
        return work(notify)

    return _queued(QUEUE.submit(chat, title, run, lambda g: _send_draft(chat, g)), title)


def script_edit(chat: Chat, video: int, change: str) -> str:
    g = _gen(chat, video)
    if isinstance(g, str):
        return g
    if len(change.strip()) < 3:
        return "Ask what to change."
    return _draft_job(chat, f"editing script #{video}", m.SCRIPT_USD,
                      lambda notify: pipeline.edit_script(g.id, change, notify))  # type: ignore[arg-type]


def script_new(chat: Chat, video: int) -> str:
    g = _gen(chat, video)
    if isinstance(g, str):
        return g
    return _draft_job(chat, f"a new script instead of #{video}", m.SCRIPT_USD,
                      lambda notify: pipeline.generate_video(mode="fresh", parent_id=g.id, notify=notify,  # type: ignore[arg-type]
                                                             review=True))


def voice_set(chat: Chat, video: int, voice: str) -> str:
    g = _gen(chat, video)
    if isinstance(g, str):
        return g
    if get_settings().voice.option(voice) is None:
        return f"Unknown voice '{voice}'. Voices: {voice_list()}."
    return _draft_job(chat, f"changing the voice of #{video}", VOICE_USD,
                      lambda notify: pipeline.set_voice(g.id, voice, notify))  # type: ignore[arg-type]


def style_set(chat: Chat, video: int, style: str) -> str:
    g = _gen(chat, video)
    if isinstance(g, str):
        return g
    if get_settings().generation.style(style) is None:
        return f"Unknown style '{style}'. Styles: {style_list()}."
    return _draft_job(chat, f"changing the look of #{video}", STYLE_USD,
                      lambda notify: pipeline.set_style(g.id, style, notify))  # type: ignore[arg-type]


# ------------------------------------------------------------------ paid steps: quote, then make

VIDEO_KINDS = ("video", "test", "visuals", "hook")


def _video_usd(g: Generation, kind: str) -> float:
    s = settings_ai()
    if kind == "test":
        return m.estimate_video_usd(s, dry=True)
    scene_s = ((g.script or {}).get("craft") or {}).get("scene_seconds")
    usd = m.estimate_video_usd(s, scene_s=scene_s)
    return usd + (m.SCRIPT_USD if kind == "hook" else 0.0)


def price_quote(chat: Chat, kind: str, video: int = 0, pick: int = 0) -> str:
    """Price of a paid step; remembered so the step can start after the user's yes."""
    if kind in VIDEO_KINDS:
        g = _gen(chat, video)
        if isinstance(g, str):
            return g
        if kind in ("video", "test") and g.status not in ("draft", "failed"):
            return f"#{video} is not waiting to be made (it's {g.status}). Offer new visuals or a new hook instead."
        usd = _video_usd(g, kind)
        target = g.id
        what = {"video": f"making video #{video}", "test": f"a test of #{video} (real voice, placeholder visuals)",
                "visuals": f"#{video} again with new visuals", "hook": f"#{video} again with a new hook"}[kind]
    elif kind == "new":
        if brand_of(chat).is_template():
            return "No business profile yet: ask the user to describe their business first (business_set)."
        usd, target = quick_video_usd(), 0
        what = f"a new {get_settings().imessage.video_seconds}-second video"
    elif kind == "analyze":
        if not chat.owner:
            return OWNER_ONLY
        accounts = pipeline.list_accounts(chat.project_id)
        if not accounts:
            return "No competitors yet: add some first (competitor_add)."
        s = get_settings()
        usd = m.estimate_scan_usd(pipeline.scan_plan(accounts, s), s)
        target, what = 0, f"finding the top videos of {len(accounts)} competitor(s)"
    else:
        return f"Unknown kind '{kind}'."
    problem = spending_problem(chat, usd)
    if problem:
        return problem
    _save_quote(chat, kind, target, usd)
    return (f"{what[0].upper() + what[1:]} costs about ${usd:.2f}. Tell the user this price and ask them to reply "
            "yes to start.")


def video_make(chat: Chat, video: int, kind: str = "video") -> str:
    if kind not in ("video", "test"):
        return "kind must be video or test."
    g = _gen(chat, video)
    if isinstance(g, str):
        return g
    not_yet = _confirmed(chat, kind, g.id)  # type: ignore[arg-type]
    if not_yet:
        return not_yet
    usd = _video_usd(g, kind)
    problem = spending_problem(chat, usd)
    if problem:
        return problem
    _clear_quote(chat)
    gen_id = g.id

    def work(notify: Callable[[str], None]) -> Generation:
        _check(chat, usd)
        return pipeline.produce(gen_id, dry_run=kind == "test", notify=notify, picture_source="ai")  # type: ignore[arg-type]

    what = f"{'a test of' if kind == 'test' else 'making'} video #{video}"
    place = QUEUE.submit(chat, what, work, lambda gen: _deliver_video(chat, gen),
                         lambda e: _produce_failed(gen_id, e))  # type: ignore[arg-type]
    return _queued(place, what) + (" A video takes about 5 to 15 minutes." if kind == "video" else "")


def video_redo(chat: Chat, video: int, what: str) -> str:
    if what not in ("visuals", "hook"):
        return "what must be visuals or hook."
    g = _gen(chat, video)
    if isinstance(g, str):
        return g
    not_yet = _confirmed(chat, what, g.id)  # type: ignore[arg-type]
    if not_yet:
        return not_yet
    usd = _video_usd(g, what)
    problem = spending_problem(chat, usd)
    if problem:
        return problem
    _clear_quote(chat)
    mode = "regen_video" if what == "visuals" else "new_hook"
    parent = g.id

    def work(notify: Callable[[str], None]) -> Generation:
        _check(chat, usd)
        return pipeline.generate_video(mode=mode, parent_id=parent, notify=notify)

    title = f"#{video} with {'new visuals' if what == 'visuals' else 'a new hook'}"
    return _queued(QUEUE.submit(chat, title, work, lambda gen: _deliver_video(chat, gen)), title)


def video_feedback(chat: Chat, video: int, decision: str, reason: str = "") -> str:
    g = _gen(chat, video)
    if isinstance(g, str):
        return g
    decision = "approved" if decision.lower().startswith("approv") else "rejected"
    pipeline.record_decision(g.id, decision, reason[:1000] or None)  # type: ignore[arg-type]
    return f"Noted: #{video} {decision}."


# ------------------------------------------------------------------ status and money

def job_status(chat: Chat) -> str:
    rows = QUEUE.for_chat(chat.key)
    if not rows:
        return "Nothing is running for this chat."
    out = []
    for place, j in rows:
        if j.status == "running":
            mins = int((time.time() - (j.started or time.time())) // 60)
            out.append(f"Running for {mins} min: {j.title}" + (f" (now: {j.step})" if j.step else ""))
        else:
            out.append(f"Waiting ({place - 1} ahead): {j.title}")
    return "\n".join(out)


def job_stop(chat: Chat) -> str:
    n = QUEUE.stop(chat.key)
    return f"Stopping {n} job(s)." if n else "Nothing to stop."


def usage(chat: Chat) -> str:
    s = get_settings()
    if not chat.owner:
        spent = costs.spent_by_projects([chat.project_id] if chat.project_id else [])
        allowance = s.imessage.guest_allowance_usd
        return (f"Spent ${spent:.2f} of the free ${allowance:.2f}; ${max(allowance - spent, 0):.2f} left. "
                f"A video costs about ${quick_video_usd():.2f}.")
    text = plain(m.cost_text(costs.breakdown(1), costs.breakdown(7)))
    return f"{text}\nDaily budget: ${s.generation.daily_budget_usd:.2f} (spent today ${costs.spent_today():.2f})."


def help_text(chat: Chat) -> str:
    base = (f"Shipmas makes short videos (about {get_settings().imessage.video_seconds} seconds, for Reels/TikToks) "
            "for your business and keeps your content idea list. Tell it about your business and say \"new video\": "
            "it picks the idea, voice and script and texts you the finished video. It can also show the post "
            "caption, change a video, add, cross off and list ideas, and report what you've spent.")
    if chat.owner:
        return base + " As the owner you can also manage competitors, find their top videos, read the playbook, " \
                      "switch projects and change the daily budget or video provider."
    return base + f" Each person gets ${get_settings().imessage.guest_allowance_usd:.2f} of free usage."


# ------------------------------------------------------------------ owner only

def _owner(chat: Chat) -> str | None:
    return None if chat.owner else OWNER_ONLY


def competitors_list(chat: Chat) -> str:
    if (no := _owner(chat)):
        return no
    accs = pipeline.list_accounts(chat.project_id)
    if not accs:
        return "No competitors yet."
    return "Competitors: " + ", ".join(f"@{a.handle} ({a.platform})" for a in accs)


def competitor_add(chat: Chat, link_or_handle: str, platform: str = "") -> str:
    if (no := _owner(chat)):
        return no
    parsed = m.parse_profile(link_or_handle)
    if parsed is None:
        return "That isn't a TikTok or Instagram profile link or @handle."
    plat, handle = parsed
    plat = plat or (platform.lower() if platform.lower() in ("tiktok", "instagram") else None)
    if plat is None:
        return "Ask whether it's TikTok or Instagram."
    pipeline.add_account(plat, handle, chat.project_id)
    return f"Added @{handle} ({plat}). " + competitors_list(chat)


def competitor_remove(chat: Chat, handle: str, platform: str = "") -> str:
    if (no := _owner(chat)):
        return no
    handle = handle.lstrip("@").strip()
    for a in pipeline.list_accounts(chat.project_id):
        if a.handle.lower() == handle.lower() and (not platform or a.platform == platform.lower()):
            pipeline.remove_account(a.platform, a.handle, chat.project_id)
            return f"Removed @{a.handle}."
    return f"@{handle} isn't a competitor."


def _picks_key(chat: Chat) -> str:
    return f"imessage.picks.{chat.key}"


def top_videos_find(chat: Chat) -> str:
    if (no := _owner(chat)):
        return no
    not_yet = _confirmed(chat, "analyze", 0)
    if not_yet:
        return not_yet
    _clear_quote(chat)
    pid = chat.project_id

    def work(notify: Callable[[str], None]) -> tuple[list[dict], list[dict]]:
        reports = pipeline.rank_accounts(None, notify, project_id=pid)
        return reports, pipeline.pick_list([r["account_id"] for r in reports])

    def done(result: tuple[list[dict], list[dict]]) -> None:
        reports, picks = result
        set_state(_picks_key(chat), [p["post_id"] for p in picks])
        text = plain(m.pick_list_text(reports, picks)).replace("tap a number", "tell me a number")
        _send(chat, text)

    return _queued(QUEUE.submit(chat, "finding the top competitor videos", work, done), "finding the top videos")


def video_remake(chat: Chat, pick: int = 0, link: str = "") -> str:
    """Script for our own version of a competitor video: a number from the top list, or any reel/TikTok link."""
    if (no := _owner(chat)):
        return no
    post_id = None
    if pick:
        ids = get_state(_picks_key(chat)) or []
        if not 1 <= int(pick) <= len(ids):
            return "No such number in the last top-videos list."
        post_id = ids[int(pick) - 1]
    elif not pipeline.parse_video_url(link or ""):
        return "Give a number from the top-videos list or an Instagram reel / TikTok link."
    analyzed = False
    if post_id:
        info = pipeline.post_summary(post_id) or {}
        analyzed = bool(info.get("analyzed"))
    usd = m.estimate_remake_usd(get_settings(), analyzed=analyzed, script_only=True)
    pid = chat.project_id

    def work(notify: Callable[[str], None]) -> Generation:
        pid_post = post_id
        if pid_post is None:
            existing = pipeline.find_post_by_url(link)
            pid_post = (existing or pipeline.import_post(link)).id
        return pipeline.remake(pid_post, notify=notify, project_id=pid, review=True)  # type: ignore[arg-type]

    return _draft_job(chat, "a remake script", usd, work)


def playbook_show(chat: Chat) -> str:
    if (no := _owner(chat)):
        return no
    book = pipeline.latest_playbook(chat.project_id)
    if book is None:
        return "No playbook yet: find the competitors' top videos first."
    text = plain(m.md_to_html(book.markdown or ""))
    return text[:3000] + ("…" if len(text) > 3000 else "")


def projects_list(chat: Chat) -> str:
    if (no := _owner(chat)):
        return no
    active = chat.project_id
    return "Projects: " + ", ".join(("✓ " if p.id == active else "") + p.name for p in prj.list_projects())


def project_switch(chat: Chat, name: str) -> str:
    if (no := _owner(chat)):
        return no
    match = [p for p in prj.list_projects() if name.lower() in p.name.lower()]
    if len(match) != 1:
        return f"Found {len(match)} projects matching '{name}'. " + projects_list(chat)
    set_state(ACTIVE_PROJECT_KEY, match[0].id)
    chat.project_id = match[0].id
    return f"Switched to {match[0].name}."


def project_new(chat: Chat, name: str) -> str:
    if (no := _owner(chat)):
        return no
    try:
        p = prj.create_project(name)
    except ValueError as e:
        return str(e)
    set_state(ACTIVE_PROJECT_KEY, p.id)
    chat.project_id = p.id
    return f"Created and switched to {p.name}. Ask the user to describe that business next."


def settings_show(chat: Chat) -> str:
    if (no := _owner(chat)):
        return no
    g = get_settings().generation
    return (f"Daily budget ${g.daily_budget_usd:.2f}; video provider {m.PROVIDER_LABELS.get(g.video_provider, g.video_provider)}; "
            f"voices: {voice_list()}; styles: {style_list()}.")


def budget_set(chat: Chat, usd: float) -> str:
    if (no := _owner(chat)):
        return no
    usd = float(usd)
    if not 0 <= usd <= 500:
        return "The daily budget must be between $0 and $500."
    set_runtime_override("generation.daily_budget_usd", usd)
    return f"Daily budget set to ${usd:.2f}."


def provider_set(chat: Chat, provider: str) -> str:
    if (no := _owner(chat)):
        return no
    provider = provider.lower().strip()
    if provider not in m.PROVIDER_LABELS:
        return "Provider must be higgsfield, fal or stub (free test visuals)."
    set_runtime_override("generation.video_provider", provider)
    return f"Video provider set to {m.PROVIDER_LABELS[provider]}."
