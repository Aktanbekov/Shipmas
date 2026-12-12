"""Telegram bot: a button menu, guided flows with cost estimates, live progress with Stop, delivery.

Everything is reachable from the persistent main menu; the slash commands remain as shortcuts.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import functools
import logging
import re
import time
from collections.abc import Awaitable, Callable
from html import escape
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from telegram import Bot, BotCommand, InlineKeyboardMarkup, InputMediaPhoto, Message, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from middleman import autopilot, costs, discover, ideas, photos, pipeline
from middleman import projects as prj
from middleman.config import get_secrets, get_settings, load_file_settings
from middleman.db import init_db, set_runtime_override
from middleman.deliver import keyboards as kb
from middleman.deliver import messages as m
from middleman.generate import marketing
from middleman.generate.video import PROVIDERS
from middleman.media import probe
from middleman.models import Generation

log = logging.getLogger(__name__)

LOCK = asyncio.Lock()
PICTURES_LOCK = asyncio.Lock()  # pictures of an album arrive as parallel messages
STATE: dict[str, Any] = {"job": None, "started": None, "cancel": False, "progress": None}

Handler = Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[None]]
Ctx = ContextTypes.DEFAULT_TYPE

COMMANDS = [
    ("start", "Main menu"), ("autopilot", "Weekly plan: ideas, videos, posting times"), ("ideas", "Video ideas"),
    ("video", "Make a new video"), ("analyze", "Analyze competitors"),
    ("competitors", "Add or remove competitors"), ("projects", "Switch or add a startup"),
    ("brand", "Brand profile of this project"), ("playbook", "Current playbook"), ("status", "What's running"),
    ("settings", "Video maker, budget, thresholds"), ("cost", "Spending"), ("help", "How it works"),
]


# ================================================================== access control + sending


def restricted(fn: Handler) -> Handler:
    @functools.wraps(fn)
    async def wrapper(update: Update, context: Ctx) -> None:
        chat = update.effective_chat
        if chat is None:
            return
        allowed = get_secrets().allowed_chat_ids()
        if not allowed:
            await context.bot.send_message(
                chat.id,
                f"Setup: your chat id is <code>{chat.id}</code>. Put it in .env as "
                f"TELEGRAM_ALLOWED_CHAT_IDS={chat.id} and restart the bot.",
                parse_mode=ParseMode.HTML,
            )
            return
        if chat.id not in allowed:
            await context.bot.send_message(chat.id, "This bot is private.")
            return
        await fn(update, context)

    return wrapper


async def send(bot: Bot, chat_id: int, text: str, markup: Any = None) -> Message | None:
    """Send HTML text, split if long; the keyboard goes on the last chunk."""
    chunks = m.split(text)
    last = None
    for i, chunk in enumerate(chunks):
        last = await bot.send_message(chat_id, chunk, parse_mode=ParseMode.HTML, disable_web_page_preview=True,
                                      reply_markup=markup if i == len(chunks) - 1 else None)
    return last


async def show(context: Ctx, chat_id: int, text: str, markup: InlineKeyboardMarkup | None = None,
               q: Any = None) -> None:
    """Edit the message a button was pressed on (keeps the chat tidy), or send a new one."""
    if q is not None and len(text) <= m.LIMIT:
        try:
            await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup,
                                      disable_web_page_preview=True)
            return
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return
            log.info("could not edit message (%s); sending a new one", e)
    await send(context.bot, chat_id, text, markup)


async def reply(update: Update, text: str, **kw: Any) -> None:
    assert update.effective_chat is not None
    await send(update.get_bot(), update.effective_chat.id, text, kw.get("reply_markup"))


def chat_id_of(update: Update) -> int:
    assert update.effective_chat is not None
    return update.effective_chat.id


# ================================================================== background jobs with live progress


class Progress:
    """One message per job, edited in place as the pipeline reports steps (throttled for Telegram limits)."""

    EDIT_EVERY_S = 1.5

    def __init__(self, bot: Bot, chat_id: int, title: str):
        self.bot, self.chat_id, self.title = bot, chat_id, title
        self.lines: list[str] = ["Starting..."]
        self.msg: Message | None = None
        self.footer = ""
        self._flush: asyncio.Task | None = None

    async def open(self) -> None:
        self.msg = await self.bot.send_message(self.chat_id, m.progress_text(self.title, self.lines),
                                               parse_mode=ParseMode.HTML, reply_markup=kb.progress())

    def add(self, line: str) -> None:
        self.lines.append(line)
        if self._flush is None or self._flush.done():
            self._flush = asyncio.get_running_loop().create_task(self._flush_soon())

    async def note(self, footer: str) -> None:
        self.footer = footer
        await self._edit(kb.progress())

    async def _flush_soon(self) -> None:
        await asyncio.sleep(self.EDIT_EVERY_S)
        await self._edit(kb.progress())

    async def _edit(self, markup: InlineKeyboardMarkup | None) -> None:
        if self.msg is None:
            return
        try:
            await self.msg.edit_text(m.progress_text(self.title, self.lines, self.footer), parse_mode=ParseMode.HTML,
                                     reply_markup=markup, disable_web_page_preview=True)
        except BadRequest as e:
            if "not modified" not in str(e).lower():
                log.warning("progress edit failed: %s", e)

    async def close(self, footer: str) -> None:
        if self._flush and not self._flush.done():
            self._flush.cancel()
        self.footer = footer
        await self._edit(None)  # no keyboard: the Stop button disappears


def make_notify(loop: asyncio.AbstractEventLoop, progress: Progress) -> pipeline.Notify:
    """Progress callback for the worker thread. Raises Cancelled at the next step once Stop was pressed."""

    def notify(msg: str) -> None:
        if STATE["cancel"]:
            raise pipeline.Cancelled()
        loop.call_soon_threadsafe(progress.add, msg)

    return notify


def busy() -> bool:
    return bool(STATE["job"]) or LOCK.locked()


def start_job(context: Ctx, chat_id: int, title: str, work: Callable[[pipeline.Notify], Any],
              on_done: Callable[[Any], Awaitable[None]],
              on_fail: Callable[[Exception], Awaitable[None]] | None = None) -> bool:
    """Run blocking pipeline work in a thread with a live progress message. False if another job is running."""
    if busy():
        return False
    STATE.update(job=title, started=time.time(), cancel=False)  # claim synchronously so a 2nd tap sees "busy"
    loop = asyncio.get_running_loop()
    bot = context.bot
    progress = Progress(bot, chat_id, title)
    STATE["progress"] = progress

    async def runner() -> None:
        async with LOCK:
            spent0, t0 = costs.spent_today(), time.time()
            try:
                await progress.open()
                result = await asyncio.to_thread(work, make_notify(loop, progress))
            except Exception as e:  # noqa: BLE001
                spent = max(0.0, costs.spent_today() - spent0)
                if isinstance(e, pipeline.PicturesNeeded):
                    await progress.close(f"🖼 Script ready; waiting for your ChatGPT pictures. Spent ${spent:.2f}.")
                    STATE.update(job=None, started=None, cancel=False, progress=None)
                    for gid in e.gen_ids:
                        await ask_for_pictures(context.application, bot, chat_id, gid)
                    return
                if STATE["cancel"] or isinstance(e, pipeline.Cancelled):
                    footer = f"⏹ Stopped. Spent ${spent:.2f}."
                elif isinstance(e, costs.BudgetExceeded):
                    footer = f"💸 Stopped by the daily budget: {escape(str(e))}\nRaise it in ⚙️ Settings if needed."
                else:
                    log.exception("job %s failed", title)
                    footer = f"❌ Failed: {escape(type(e).__name__)}: {escape(str(e)[:700])}\nSpent ${spent:.2f}."
                await progress.close(footer)
                if on_fail and not (STATE["cancel"] or isinstance(e, pipeline.Cancelled)):
                    try:
                        await on_fail(e)
                    except Exception:  # noqa: BLE001
                        log.exception("failure follow-up of %s failed", title)
                return
            finally:
                STATE.update(job=None, started=None, cancel=False, progress=None)
            spent = max(0.0, costs.spent_today() - spent0)
            mins = max(1, round((time.time() - t0) / 60))
            await progress.close(f"✅ Done in {mins} min. Spent ${spent:.2f}.")
            try:
                await on_done(result)
            except Exception as e:  # noqa: BLE001
                log.exception("delivering results of %s failed", title)
                await bot.send_message(chat_id, f"Finished, but sending the result failed: {type(e).__name__}: {str(e)[:500]}")

    context.application.create_task(runner())
    return True


async def busy_screen(context: Ctx, chat_id: int, q: Any = None) -> None:
    await show(context, chat_id, f"⏳ Busy with <b>{escape(STATE['job'] or 'a job')}</b>. "
                                 "Wait for it to finish, or stop it.", kb.status(True), q)


# ================================================================== delivery


async def send_slides(bot: Bot, chat_id: int, gen: Generation) -> None:
    files = [Path(p) for p in (gen.script or {}).get("slides") or [] if Path(p).exists()]
    handles = [f.open("rb") for f in files[:10]]
    try:
        await bot.send_media_group(chat_id, [InputMediaPhoto(h) for h in handles], read_timeout=300, write_timeout=300)
    finally:
        for h in handles:
            h.close()


async def deliver(bot: Bot, chat_id: int, gen: Generation) -> None:
    if gen.kind == "carousel":
        await send_slides(bot, chat_id, gen)
        msg = await bot.send_message(chat_id, m.carousel_details(gen), parse_mode=ParseMode.HTML,
                                     reply_markup=kb.carousel(gen.id))  # type: ignore[arg-type]
        pipeline._update(gen.id, status="delivered", telegram_message_id=msg.message_id)  # type: ignore[arg-type]
        return
    assert gen.video_path and gen.cover_path
    video, cover = Path(gen.video_path), Path(gen.cover_path)
    thumb = cover.with_name("thumb.jpg")
    info = probe(video)
    title = (gen.script or {}).get("title", "Video")
    with cover.open("rb") as f:
        await bot.send_photo(chat_id, f, caption=f"Cover · #{gen.id}")
    with video.open("rb") as vf, (thumb.open("rb") if thumb.exists() else open(cover, "rb")) as tf:  # noqa: SIM115
        await bot.send_video(
            chat_id, vf, caption=title[:1000], supports_streaming=True, thumbnail=tf,
            width=info.width, height=info.height, duration=int(round(info.duration)),
            read_timeout=300, write_timeout=300,
        )
    msg = await bot.send_message(chat_id, m.generation_details(gen), parse_mode=ParseMode.HTML,
                                 reply_markup=kb.generation(gen.id))  # type: ignore[arg-type]
    pipeline._update(gen.id, status="delivered", telegram_message_id=msg.message_id)  # type: ignore[arg-type]


async def deliver_all(bot: Bot, chat_id: int, gens: list[Generation]) -> None:
    for g in gens:
        await deliver(bot, chat_id, g)


# ================================================================== screens


def home_markup() -> InlineKeyboardMarkup:
    p = prj.active_project()
    return kb.home(len(pipeline.list_accounts(p.id)), pipeline.latest_playbook(p.id) is not None, busy(),
                   brand_ready=not prj.get_brand(p.id).is_template(), project_id=p.id, n_projects=len(prj.list_projects()))


async def screen_home(context: Ctx, chat_id: int, q: Any = None, *, with_menu: bool = False) -> None:
    p = prj.active_project()
    accounts = pipeline.list_accounts(p.id)
    book = pipeline.latest_playbook(p.id)
    text = m.home_text(n_accounts=len(accounts), playbook=book, s=get_settings(), spent_today=costs.spent_today(),
                       job=STATE["job"], project=p.name, brand_ready=not prj.get_brand(p.id).is_template())
    if with_menu:  # the persistent bottom menu can only be attached to a newly sent message
        await context.bot.send_message(chat_id, "Menu is at the bottom of the chat 👇", reply_markup=kb.main_menu())
    await show(context, chat_id, text, home_markup(), q)


async def screen_video(context: Ctx, chat_id: int, q: Any = None) -> None:
    if busy():
        await busy_screen(context, chat_id, q)
        return
    p = prj.active_project()
    if prj.get_brand(p.id).is_template():
        await show(context, chat_id, f"<b>{escape(p.name)}</b> has no brand profile yet, so the videos wouldn't be about "
                                     "your startup. Describe it first (takes a minute).", home_markup(), q)
        return
    if pipeline.latest_playbook(p.id) is None:
        n = len(pipeline.list_accounts(p.id))
        hint = "Add competitors first." if n == 0 else "Tap 🔍 to get their top videos, watch them, and pick one."
        await show(context, chat_id, f"<b>New video · {escape(p.name)}</b>\nVideos are remakes of competitor videos you "
                                     f"choose. {hint} You can also paste any Instagram reel or TikTok link, or "
                                     f"bring your own script or idea.",
                   kb.no_playbook(n), q)
        return
    await show(context, chat_id, f"<b>New video · {escape(p.name)}</b>\nHow many?", kb.video_count(), q)


async def screen_video_format(context: Ctx, chat_id: int, n: int, q: Any = None) -> None:
    formats = pipeline.playbook_formats()
    if not formats:
        await screen_video_confirm(context, chat_id, n, "a", q)
        return
    await show(context, chat_id, f"<b>Which format?</b>\nThe formats your competitors' best videos use. "
                                 f"🎲 lets the script pick the one that fits{' each video' if n > 1 else ''}.",
               kb.video_format(n, formats), q)


async def screen_video_confirm(context: Ctx, chat_id: int, n: int, fmt: str = "a", q: Any = None) -> None:
    s = get_settings()
    text = m.video_confirm_text(n, s, costs.spent_today())
    name = _format_name(fmt)
    if name:
        text += f"\n🎞 Format: <b>{escape(name)}</b>"
    await show(context, chat_id, text, kb.video_confirm(n, s, fmt), q)


def _format_name(fmt: str) -> str | None:
    formats = pipeline.playbook_formats()
    return formats[int(fmt)] if fmt.isdigit() and int(fmt) < len(formats) else None


async def screen_analyze(context: Ctx, chat_id: int, q: Any = None) -> None:
    if busy():
        await busy_screen(context, chat_id, q)
        return
    accounts = pipeline.list_accounts()
    if not accounts:
        await show(context, chat_id, "<b>No competitors yet.</b>\nAdd at least one (more is better).", kb.no_playbook(0), q)
        return
    if len(accounts) == 1:
        await screen_analyze_confirm(context, chat_id, "all", q)
        return
    await show(context, chat_id, f"<b>Analyze · {escape(prj.active_project().name)}</b>\nWhich competitors?",
               kb.analyze_pick(accounts), q)


def _scope_accounts(scope: str) -> list[Any]:
    accounts = pipeline.list_accounts()
    return accounts if scope == "all" else [a for a in accounts if str(a.id) == scope]


async def screen_analyze_confirm(context: Ctx, chat_id: int, scope: str, q: Any = None) -> None:
    accs = _scope_accounts(scope)
    if not accs:
        await show(context, chat_id, "That competitor is no longer in the list.", None, q)
        return
    s = get_settings()
    text = m.analyze_confirm_text(pipeline.scan_plan(accs, s), s, costs.spent_today())
    await show(context, chat_id, text, kb.analyze_confirm(scope), q)


async def screen_remake_confirm(context: Ctx, chat_id: int, post_id: int, q: Any = None) -> None:
    info = pipeline.post_summary(post_id)
    if info is None:
        await show(context, chat_id, "That video is no longer in the list.", None, q)
        return
    s = get_settings()
    await show(context, chat_id, m.remake_confirm_text(info, s, costs.spent_today()),
               kb.remake_confirm(post_id, s, analyzed=info["analyzed"], platform=info["platform"]), q)


async def screen_competitors(context: Ctx, chat_id: int, q: Any = None) -> None:
    accounts = pipeline.list_accounts()
    text = m.accounts_text(accounts).replace("<b>Competitors</b>", f"<b>Competitors · {escape(prj.active_project().name)}</b>", 1)
    await show(context, chat_id, text, kb.accounts(accounts), q)


async def screen_playbook(context: Ctx, chat_id: int) -> None:
    book = pipeline.latest_playbook()
    if book is None:
        n = len(pipeline.list_accounts())
        await send(context.bot, chat_id, m.NO_PLAYBOOK, kb.with_general_playbook(kb.no_playbook(n)))
        return
    await send(context.bot, chat_id, m.md_to_html(book.markdown), kb.with_general_playbook(home_markup()))


async def screen_general_playbook(context: Ctx, chat_id: int) -> None:
    """Marketing rules for every project (generate/marketing.py), the same text the writers get."""
    await send(context.bot, chat_id, m.md_to_html(marketing.markdown()), home_markup())


async def screen_status(context: Ctx, chat_id: int, q: Any = None) -> None:
    from sqlmodel import col, select

    from middleman.db import session

    lines = []
    if STATE["job"]:
        mins = (time.time() - STATE["started"]) / 60
        lines.append(f"⏳ Running: <b>{escape(STATE['job'])}</b> for {mins:.0f} min")
    else:
        lines.append("✅ Idle.")
    s = get_settings()
    lines.append(f"Spent today: ${costs.spent_today():.2f} of ${s.generation.daily_budget_usd:.0f}")
    p = prj.active_project()
    with session() as db:
        gens = list(db.exec(select(Generation).where(Generation.project_id == p.id)
                            .order_by(col(Generation.id).desc()).limit(5)))
    if gens:
        lines.append(f"\n<b>Recent videos · {escape(p.name)}</b>")
        icons = {"approved": "✅", "rejected": "👎"}
        for g in gens:
            title = escape((g.script or {}).get("title", "")[:50]) or "(no script yet)"
            state = icons.get(g.decision or "", "") or {"failed": "❌", "delivered": "📨", "ready": "🎞"}.get(g.status, "⏳")
            extra = f"\n   {escape(g.error[:140])}" if g.status == "failed" and g.error else ""
            lines.append(f"{state} #{g.id} {title} · ${g.cost_usd:.2f}{extra}")
    await show(context, chat_id, "\n".join(lines), kb.status(busy()), q)


async def screen_settings(context: Ctx, chat_id: int, q: Any = None) -> None:
    s = get_settings()
    await show(context, chat_id, m.settings_text(s, costs.spent_today()), kb.settings(s), q)


async def screen_costs(context: Ctx, chat_id: int, q: Any = None) -> None:
    names = {p.id: p.name for p in prj.list_projects(include_archived=True)}
    text = m.cost_text(costs.breakdown(1), costs.breakdown(7)) + "\n" + m.cost_by_project_text(costs.by_project(7), names)
    await show(context, chat_id, text, None, q)


# ---------------------------------------------------------------- projects + brand profile


async def screen_projects(context: Ctx, chat_id: int, q: Any = None) -> None:
    items = prj.list_projects()
    active = prj.active_project_id()
    await show(context, chat_id, m.projects_text(items, active), kb.projects(items, active), q)


async def screen_brand(context: Ctx, chat_id: int, q: Any = None, project_id: int | None = None,
                       questions: list[str] | None = None, review: bool = False) -> None:
    pid = project_id or prj.active_project_id()
    brand = prj.get_brand(pid)
    if brand.is_template():
        context.chat_data["awaiting"] = ("brief", pid)  # type: ignore[index]
        await show(context, chat_id, m.BRIEF_PROMPT.format(name=escape(brand.name)), None, q)
        return
    markup = kb.brand_review(pid) if review else kb.brand(pid, can_remove=len(prj.list_projects()) > 1)
    await show(context, chat_id, m.brand_text(brand, questions), markup, q)


async def _run_brand_llm(context: Ctx, chat_id: int, pid: int, text: str, *, revise: bool) -> None:
    """Draft or revise the brand profile with Claude (a few seconds), then show it for review."""
    wait = await context.bot.send_message(chat_id, "✍️ Updating the profile..." if revise else "✍️ Drafting the brand profile...")
    costs.set_project(pid)
    try:
        current = prj.get_brand(pid)
        if revise:
            out = await asyncio.to_thread(prj.revise_brand, current, text)
        else:
            p = prj.get_project(pid)
            out = await asyncio.to_thread(prj.draft_brand, p.name if p else current.name, text, current)
    except Exception as e:  # noqa: BLE001
        log.exception("brand profile failed")
        await wait.edit_text(f"Couldn't do that: {type(e).__name__}: {str(e)[:300]}. Try again.")
        return
    finally:
        costs.set_project(prj.active_project_id())
    prj.save_brand(pid, out.profile)
    await wait.delete()
    await screen_brand(context, chat_id, None, pid, out.questions, review=True)


async def ask_for_competitor(context: Ctx, chat_id: int, q: Any = None) -> None:
    context.chat_data["awaiting"] = ("add_account",)  # type: ignore[index]
    await show(context, chat_id, "<b>Add a competitor</b>\nSend me their profile link or @handle.\n"
                                 "Examples: <code>tiktok.com/@name</code> · <code>instagram.com/name</code> · <code>@name</code>",
               None, q)


async def dispatch(action: str, context: Ctx, chat_id: int, q: Any = None) -> None:
    screens: dict[str, Callable[..., Awaitable[None]]] = {
        "home": screen_home, "video": screen_video, "analyze": screen_analyze, "competitors": screen_competitors,
        "status": screen_status, "settings": screen_settings, "costs": screen_costs,
    }
    if action == "playbook":
        await screen_playbook(context, chat_id)
    elif action == "general":
        await screen_general_playbook(context, chat_id)
    elif action == "autopilot":
        await screen_autopilot(context, chat_id, q)
    elif action == "ideas":
        await screen_ideas(context, chat_id, q)
    elif action == "projects":
        await screen_projects(context, chat_id, q)
    elif action == "help":
        await send(context.bot, chat_id, m.HELP)
    elif action in screens:
        await screens[action](context, chat_id, q)


# ================================================================== jobs started from buttons or commands


async def start_video(context: Ctx, chat_id: int, n: int, dry: bool, *, skip_analysis: bool = True,
                      handles: list[str] | None = None, voice_key: str | None = None,
                      format_name: str | None = None) -> bool:
    p = prj.active_project()
    plural = "s" if n > 1 else ""
    what = f"{'Test' if dry else 'Making'} {n} video{plural}" if skip_analysis else f"Analyze + {n} video{plural}"
    title = f"{p.name}: {what}"

    if skip_analysis:  # from the menu: scripts first, each reviewed before its video is made
        title = f"{p.name}: writing {n} script{plural}"

        def drafts(notify: pipeline.Notify) -> list[Generation]:
            return [pipeline.generate_video(dry_run=dry, notify=notify, project_id=p.id, review=True, voice_key=voice_key,
                                            format_name=format_name)
                    for _ in range(n)]

        async def show_drafts(gens: list[Generation]) -> None:
            for g in gens:
                await send_draft(context.bot, chat_id, g)

        return start_job(context, chat_id, title, drafts, show_drafts)

    def work(notify: pipeline.Notify) -> list[Generation]:
        return pipeline.run(handles, dry_run=dry, count=n, skip_analysis=skip_analysis, notify=notify, project_id=p.id)

    async def done(gens: list[Generation]) -> None:
        await deliver_all(context.bot, chat_id, gens)

    return start_job(context, chat_id, title, work, done)


def _draft_size(gen: Generation) -> dict[str, Any]:
    """The draft's scene lengths, for its cost estimate."""
    return {"scene_s": ((gen.script or {}).get("craft") or {}).get("scene_seconds")}


async def send_draft(bot: Bot, chat_id: int, gen: Generation) -> None:
    s = get_settings()
    people = prj.get_brand(prj.resolve(gen.project_id)).characters
    await send(bot, chat_id, m.script_preview(gen, s, people),
               kb.draft(gen.id, s, gen.voice_key, gen.style_key, **_draft_size(gen)))  # type: ignore[arg-type]


async def start_style_change(context: Ctx, chat_id: int, gen_id: int, style_key: str) -> bool:
    def work(notify: pipeline.Notify) -> Generation:
        return pipeline.set_style(gen_id, style_key, notify)

    async def done(gen: Generation) -> None:
        await send_draft(context.bot, chat_id, gen)

    return start_job(context, chat_id, f"#{gen_id}: changing the style", work, done)


async def start_people_change(context: Ctx, chat_id: int, project_id: int, text: str, gen_id: int | None) -> bool:
    def work(notify: pipeline.Notify) -> Generation | None:
        return pipeline.set_characters(project_id, text, gen_id, notify)

    async def done(gen: Generation | None) -> None:
        await context.bot.send_message(chat_id, "✅ Saved. Every picture of this project's videos will follow it.")
        if gen is not None:
            await send_draft(context.bot, chat_id, gen)

    return start_job(context, chat_id, "updating the people in the videos", work, done)


async def ask_for_people(context: Ctx, chat_id: int, project_id: int, gen_id: int | None) -> None:
    cd = context.chat_data
    assert cd is not None
    cd["awaiting"] = ("characters", project_id, gen_id)
    p = prj.get_project(project_id)
    current = prj.get_brand(project_id).characters or "not set"
    await send(context.bot, chat_id, m.PEOPLE_PROMPT.format(name=escape(p.name if p else ""), current=escape(current)))


async def screen_photos(context: Ctx, chat_id: int, project_id: int, q: Any = None) -> None:
    """📸 Real photos: photos sent while this is open are saved for the project's carousels."""
    cd = context.chat_data
    assert cd is not None
    cd["awaiting"] = ("photos", project_id)
    p = prj.get_project(project_id)
    items = photos.list_photos(project_id)
    await show(context, chat_id, m.photos_text(p.name if p else "", items),
               kb.real_photos(project_id, has_photos=bool(items)), q)


async def save_real_photo(update: Update, context: Ctx, project_id: int) -> None:
    """One photo for 📸 Real photos. An album gets one reply, updated as its photos arrive."""
    cd = context.chat_data
    msg = update.message
    assert cd is not None and msg is not None
    if msg.photo:
        file_id = msg.photo[-1].file_id
    elif msg.document and (msg.document.mime_type or "") in PICTURE_TYPES:
        file_id = msg.document.file_id
    else:
        await reply(update, "Send the picture as a photo, or as a JPG, PNG or WebP file.")
        return
    data = bytes(await (await context.bot.get_file(file_id)).download_as_bytearray())
    album = msg.media_group_id
    async with PICTURES_LOCK:
        try:
            item = photos.add(project_id, data, msg.caption or "", album=album)
        except ValueError as e:
            await reply(update, escape(str(e)))
            return
        note = escape(item["note"])
        if not album:
            await reply(update, f"📸 Photo {item['n']} saved: {note}" if note else
                        f"📸 Photo {item['n']} saved. What does it show? Type it now: photos without a "
                        "description aren't used.")
            return
        albums = cd.setdefault("photo_albums", {})
        entry = albums.get(album)
        count = entry["n"] + 1 if entry else 1
        text = (f"📸 Album: {count} photo{'s' if count > 1 else ''} saved" + (f": {note}" if note else
                ". What do they show? Type it now: photos without a description aren't used."))
        if entry:
            entry["n"] = count
            try:
                await context.bot.edit_message_text(text, chat_id_of(update), entry["msg"], parse_mode=ParseMode.HTML)
            except BadRequest:
                pass
            return
        sent = await context.bot.send_message(chat_id_of(update), text, parse_mode=ParseMode.HTML)
        albums[album] = {"msg": sent.message_id, "n": count}
        for old in list(albums)[:-20]:
            albums.pop(old, None)


async def start_voice_change(context: Ctx, chat_id: int, gen_id: int, voice_key: str) -> bool:
    def work(notify: pipeline.Notify) -> Generation:
        return pipeline.set_voice(gen_id, voice_key, notify)

    async def done(gen: Generation) -> None:
        await send_draft(context.bot, chat_id, gen)

    return start_job(context, chat_id, f"#{gen_id}: changing the voice", work, done)


async def start_produce(context: Ctx, chat_id: int, gen_id: int, dry: bool | None,
                        picture_source: str | None = None) -> bool:
    """dry None: the provider chosen when the script was written."""
    def work(notify: pipeline.Notify) -> Generation:
        return pipeline.produce(gen_id, dry_run=dry, notify=notify, picture_source=picture_source)

    async def done(gen: Generation) -> None:
        autopilot.finished(gen)  # a planned post that waited for its pictures is ready for review now
        await deliver(context.bot, chat_id, gen)

    async def failed(e: Exception) -> None:
        await send(context.bot, chat_id, m.produce_failed(gen_id, e), kb.continue_video(gen_id, dry))

    gen = pipeline.get_generation(gen_id)
    what = "carousel" if gen is not None and gen.kind == "carousel" else "video"
    return start_job(context, chat_id, f"#{gen_id}: making the {'test ' if dry else ''}{what}", work, done, failed)


# ================================================================== ChatGPT pictures


async def ask_for_pictures(app: Any, bot: Bot, chat_id: int, gen_id: int) -> None:
    """Queue a video that waits for pictures; if none is being collected, send its ChatGPT prompts."""
    cd = app.chat_data[chat_id]
    queue = cd.setdefault("picture_queue", [])
    if gen_id not in queue:
        queue.append(gen_id)
    if cd.get("pictures_for") in (None, gen_id):
        await send_picture_prompts(bot, cd, chat_id, gen_id)


async def send_picture_prompts(bot: Bot, cd: Any, chat_id: int, gen_id: int) -> None:
    gen = pipeline.get_generation(gen_id)
    if gen is None:
        return
    cd["pictures_for"] = gen_id
    prompts = pipeline.picture_prompts(gen_id)
    attach = pipeline.picture_attachments(gen_id)
    what = "Slide" if gen.kind == "carousel" else "Scene"
    await send(bot, chat_id, m.pictures_intro(gen, len(prompts)), kb.pictures(gen_id))
    thing = "photo" if gen.kind == "carousel" else "character sheet"
    for k, prompt in enumerate(prompts, 1):
        for photo in attach[k - 1] if k - 1 < len(attach) else []:
            if photo.exists():
                with photo.open("rb") as f:
                    await bot.send_photo(chat_id, f, caption=f"📎 Attach this {thing} to the prompt for {what.lower()} {k}")
        await send(bot, chat_id, m.picture_prompt(k, prompt, what))


async def _next_pictures(bot: Bot, cd: Any, chat_id: int, done_id: int) -> None:
    """This video no longer waits; ask for the next queued one."""
    queue = cd.setdefault("picture_queue", [])
    if done_id in queue:
        queue.remove(done_id)
    if cd.get("pictures_for") == done_id:
        cd.pop("pictures_for", None)
    if queue and cd.get("pictures_for") is None:
        await send_picture_prompts(bot, cd, chat_id, queue[0])


_CAPTION_SCENE = re.compile(r"^\s*(?:scene\s*|сцена\s*|#)?(\d{1,2})\b", re.I)
PICTURE_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}


@restricted
async def on_picture(update: Update, context: Ctx) -> None:
    """A picture the user made in ChatGPT for the video that waits for pictures."""
    chat_id = chat_id_of(update)
    cd = context.chat_data
    msg = update.message
    assert cd is not None and msg is not None
    awaiting = cd.get("awaiting")
    if awaiting and awaiting[0] == "photos":
        await save_real_photo(update, context, awaiting[1])
        return
    gen_id = cd.get("pictures_for")
    if gen_id is None:
        await reply(update, "I'm not waiting for pictures right now. For carousels, add real photos in "
                            "📝 Brand profile → 📸 Real photos. For video pictures, with 🖼 Pictures: ChatGPT in "
                            "⚙️ Settings, tap 🎬 Make video under a script and I'll send the prompts.")
        return
    if msg.photo:
        file_id, ext = msg.photo[-1].file_id, ".jpg"
    elif msg.document and (msg.document.mime_type or "") in PICTURE_TYPES:
        file_id, ext = msg.document.file_id, PICTURE_TYPES[msg.document.mime_type or ""]
    else:
        await reply(update, "Send the picture as a photo, or as a JPG, PNG or WebP file.")
        return
    found = _CAPTION_SCENE.match(msg.caption or "")
    scene = int(found.group(1)) if found else None
    data = bytes(await (await context.bot.get_file(file_id)).download_as_bytearray())
    async with PICTURES_LOCK:
        if cd.get("pictures_for") != gen_id:
            return  # the last picture of an album already completed this video
        try:
            assigned = pipeline.save_picture(gen_id, data, message_id=msg.message_id, scene=scene, ext=ext)
        except ValueError as e:
            await reply(update, escape(str(e)))
            return
        have, n = sum(1 for x in assigned if x), len(assigned)
        gen = pipeline.get_generation(gen_id)
        carousel = gen is not None and gen.kind == "carousel"
        if have < n:
            missing = next(k for k, x in enumerate(assigned, 1) if x is None)
            await reply(update, f"🖼 Got it ({have}/{n}). Next: {'slide' if carousel else 'scene'} {missing}.")
            return
        await _next_pictures(context.bot, cd, chat_id, gen_id)
    if await start_produce(context, chat_id, gen_id, None):
        await reply(update, f"✅ All {n} {'slides' if carousel else 'pictures'} in. Making "
                            f"{'carousel' if carousel else 'video'} #{gen_id}...")
    elif carousel:
        await send(context.bot, chat_id, f"✅ All {n} slides in. Busy with another job: tap Continue when it ends.",
                   kb.continue_video(gen_id, None))
        return
    else:
        await reply(update, f"✅ All {n} pictures in. Busy with another job: tap 🎬 Make video below when it ends.")
        gen = pipeline.get_generation(gen_id)
        if gen is not None:
            await send_draft(context.bot, chat_id, gen)


async def start_script_edit(context: Ctx, chat_id: int, gen_id: int, request: str) -> bool:
    def work(notify: pipeline.Notify) -> Generation:
        return pipeline.edit_script(gen_id, request, notify)

    async def done(gen: Generation) -> None:
        await send_draft(context.bot, chat_id, gen)

    return start_job(context, chat_id, f"#{gen_id}: editing the script", work, done)


async def start_analysis(context: Ctx, chat_id: int, handles: list[str] | None) -> bool:
    """Scan + rank only, then send the top videos as links. The user picks what to remake."""
    p = prj.active_project()

    def work(notify: pipeline.Notify) -> tuple[list[dict], list[dict]]:
        reports = pipeline.rank_accounts(handles, notify, project_id=p.id)
        return reports, pipeline.pick_list([r["account_id"] for r in reports])

    async def done(result: tuple[list[dict], list[dict]]) -> None:
        reports, picks = result
        await send(context.bot, chat_id, m.pick_list_text(reports, picks), kb.pick_list([v["post_id"] for v in picks]))

    who = ", ".join(f"@{h}" for h in handles) if handles else "all competitors"
    return start_job(context, chat_id, f"{p.name}: finding top videos of {who}", work, done)


async def start_remake(context: Ctx, chat_id: int, dry: bool, *, post_id: int | None = None,
                       url: str | None = None, voice_key: str | None = None) -> bool:
    """Remake one competitor video: a stored one (post_id) or a pasted link (url, read first)."""
    p = prj.active_project()

    def work(notify: pipeline.Notify) -> Generation:
        pid = post_id
        if pid is None:
            existing = pipeline.find_post_by_url(url or "")
            if existing is None:
                notify("Reading the video's details...")
            pid = (existing or pipeline.import_post(url or "")).id
        return pipeline.remake(pid, dry_run=dry, notify=notify, project_id=p.id, review=True,  # type: ignore[arg-type]
                               voice_key=voice_key)

    async def done(gen: Generation) -> None:
        await send_draft(context.bot, chat_id, gen)

    return start_job(context, chat_id, f"{p.name}: remake script", work, done)


async def start_own(context: Ctx, chat_id: int, kind: str, text: str, voice_key: str | None) -> bool:
    """A draft from the user's own finished script (kind "script", words kept) or idea (kind "idea")."""
    p = prj.active_project()

    def work(notify: pipeline.Notify) -> Generation:
        return pipeline.generate_video(mode=f"own_{kind}", user_text=text, notify=notify, project_id=p.id,
                                       review=True, voice_key=voice_key)

    async def done(gen: Generation) -> None:
        await send_draft(context.bot, chat_id, gen)

    what = "splitting your script into scenes" if kind == "script" else "writing a script from your idea"
    return start_job(context, chat_id, f"{p.name}: {what}", work, done)


async def start_fresh(context: Ctx, chat_id: int, gen_id: int) -> bool:
    """A completely different script in place of this one (same voice, style and chosen format)."""
    def work(notify: pipeline.Notify) -> Generation:
        return pipeline.generate_video(mode="fresh", parent_id=gen_id, notify=notify, review=True)

    async def done(gen: Generation) -> None:
        await send_draft(context.bot, chat_id, gen)

    return start_job(context, chat_id, f"#{gen_id}: writing a new script", work, done)


async def start_regen(context: Ctx, chat_id: int, gen_id: int, action: str) -> bool:
    mode = "regen_video" if action == "regen" else "new_hook"

    def work(notify: pipeline.Notify) -> Generation:
        return pipeline.generate_video(mode=mode, parent_id=gen_id, notify=notify)

    async def done(gen: Generation) -> None:
        await deliver(context.bot, chat_id, gen)

    label = "new visuals" if mode == "regen_video" else "a new hook"
    return start_job(context, chat_id, f"#{gen_id} again with {label}", work, done)


# ================================================================== commands (shortcuts)


def _args(context: Ctx) -> list[str]:
    return [a for a in (context.args or []) if a]


def _gen_args(args: list[str]) -> tuple[int | None, bool]:
    dry = any(a.lower() in ("dry", "--dry", "dry-run", "test") for a in args)
    nums = [int(a) for a in args if a.isdigit()]
    return (min(nums[0], 5) if nums else None), dry


@restricted
async def cmd_start(update: Update, context: Ctx) -> None:
    await screen_home(context, chat_id_of(update), with_menu=True)


@restricted
async def cmd_help(update: Update, context: Ctx) -> None:
    await send(context.bot, chat_id_of(update), m.HELP, kb.main_menu())


@restricted
async def cmd_video(update: Update, context: Ctx) -> None:
    await screen_video(context, chat_id_of(update))


@restricted
async def cmd_generate(update: Update, context: Ctx) -> None:
    """/generate [n] [dry]: start immediately (no confirmation), for power use."""
    count, dry = _gen_args(_args(context))
    if not await start_video(context, chat_id_of(update), count or get_settings().generation.videos_per_run, dry):
        await busy_screen(context, chat_id_of(update))


@restricted
async def cmd_run(update: Update, context: Ctx) -> None:
    args = _args(context)
    count, dry = _gen_args(args)
    handles = [a for a in args if not a.isdigit() and a.lower() not in ("dry", "--dry", "dry-run", "test")] or None
    n = count or get_settings().generation.videos_per_run
    if not await start_video(context, chat_id_of(update), n, dry, skip_analysis=False, handles=handles):
        await busy_screen(context, chat_id_of(update))


@restricted
async def cmd_analyze(update: Update, context: Ctx) -> None:
    handles = _args(context)
    if not handles:
        await screen_analyze(context, chat_id_of(update))
    elif not await start_analysis(context, chat_id_of(update), handles):
        await busy_screen(context, chat_id_of(update))


@restricted
async def cmd_accounts(update: Update, context: Ctx) -> None:
    """/competitors, or the older /accounts add|remove <platform> <handle>."""
    args = _args(context)
    if len(args) >= 3 and args[0] in ("add", "remove"):
        platform, handle = args[1].lower(), args[2]
        try:
            if args[0] == "add":
                acc = pipeline.add_account(platform, handle)
                await reply(update, f"✅ Added {m.PLATFORM_LABELS.get(acc.platform, acc.platform)} @{escape(acc.handle)}",
                            reply_markup=kb.added_account())
            else:
                await reply(update, "Removed." if pipeline.remove_account(platform, handle) else "Not found.")
        except ValueError as e:
            await reply(update, escape(str(e)))
        return
    await screen_competitors(context, chat_id_of(update))


@restricted
async def cmd_playbook(update: Update, context: Ctx) -> None:
    await screen_playbook(context, chat_id_of(update))


@restricted
async def cmd_projects(update: Update, context: Ctx) -> None:
    await screen_projects(context, chat_id_of(update))


@restricted
async def cmd_brand(update: Update, context: Ctx) -> None:
    await screen_brand(context, chat_id_of(update))


@restricted
async def cmd_settings(update: Update, context: Ctx) -> None:
    await screen_settings(context, chat_id_of(update))


@restricted
async def cmd_status(update: Update, context: Ctx) -> None:
    await screen_status(context, chat_id_of(update))


@restricted
async def cmd_cost(update: Update, context: Ctx) -> None:
    await screen_costs(context, chat_id_of(update))


@restricted
async def cmd_autopilot(update: Update, context: Ctx) -> None:
    await screen_autopilot(context, chat_id_of(update))


@restricted
async def cmd_ideas(update: Update, context: Ctx) -> None:
    await screen_ideas(context, chat_id_of(update))


@restricted
async def cmd_skip(update: Update, context: Ctx) -> None:
    context.chat_data.pop("awaiting", None)  # type: ignore[union-attr]
    await reply(update, "OK.")


# ================================================================== buttons


@restricted
async def on_callback(update: Update, context: Ctx) -> None:
    q = update.callback_query
    assert q is not None and q.data is not None
    chat_id = chat_id_of(update)
    data = q.data
    kind, *rest = data.split(":")
    cd = context.chat_data
    assert cd is not None

    if kind == "noop":
        await q.answer()
        return
    if kind == "x":
        await q.answer("Cancelled")
        cd.pop("awaiting", None)
        await show(context, chat_id, "Cancelled.", None, q)
        return
    if kind == "m":
        await q.answer()
        await dispatch(rest[0], context, chat_id, q)
        return

    if kind == "job" and rest == ["stop"]:
        if not STATE["job"]:
            await q.answer("Nothing is running.")
            return
        STATE["cancel"] = True
        await q.answer("Stopping after the current step")
        prog: Progress | None = STATE["progress"]
        if prog is not None:
            await prog.note("⏹ Stopping after the current step. Work already sent to a provider still finishes.")
        return

    if kind == "v":
        if rest[0] == "n":
            await q.answer()
            await screen_video_format(context, chat_id, int(rest[1]), q)
        elif rest[0] == "f":
            await q.answer()
            await screen_video_confirm(context, chat_id, int(rest[1]), rest[2], q)
        elif rest[0] == "go":
            n, choice = int(rest[1]), rest[2]
            dry = choice == "dry"
            voice = choice if get_settings().voice.option(choice) else None
            fmt = _format_name(rest[3]) if len(rest) > 3 else None
            if await start_video(context, chat_id, n, dry, voice_key=voice, format_name=fmt):
                await q.answer("Started")
                await show(context, chat_id, f"Writing {n} script{'s' if n > 1 else ''}. Progress below 👇", None, q)
            else:
                await q.answer("Busy")
                await busy_screen(context, chat_id, q)
        return

    if kind == "o":  # the user's own script or idea
        await q.answer()
        if rest[0] == "start":
            await show(context, chat_id, "<b>Your own script or idea</b>\nWhat do you have?", kb.own_kind(), q)
        elif rest[0] == "k":
            cd["awaiting"] = ("own", rest[1])
            await show(context, chat_id, m.OWN_PROMPT[rest[1]], None, q)
        elif rest[0] == "go":
            pending = cd.get("pending_own")
            if not pending:
                await show(context, chat_id, "Send the text again: tap 🎬 New video → ✍️.", None, q)
                return
            voice = rest[1] if get_settings().voice.option(rest[1]) else None
            if await start_own(context, chat_id, pending[0], pending[1], voice):
                cd.pop("pending_own", None)
                await show(context, chat_id, "Started. Progress below 👇", None, q)
            else:
                await busy_screen(context, chat_id, q)
        return

    if kind == "a":
        if rest[0] == "pick":
            await q.answer()
            await screen_analyze_confirm(context, chat_id, rest[1], q)
        elif rest[0] == "go":
            scope = rest[1]
            accs = _scope_accounts(scope)
            handles = None if scope == "all" else [a.handle for a in accs]
            if await start_analysis(context, chat_id, handles):
                await q.answer("Started")
                await show(context, chat_id, "Started. Progress below 👇", None, q)
            else:
                await q.answer("Busy")
                await busy_screen(context, chat_id, q)
        return

    if kind == "rm":
        if rest[0] == "pick":
            await q.answer()
            await screen_remake_confirm(context, chat_id, int(rest[1]))  # new message: keep the list visible
            return
        dry = rest[-1] == "dry"
        voice = rest[-1] if get_settings().voice.option(rest[-1]) else None
        if rest[0] == "go":
            ok = await start_remake(context, chat_id, dry, post_id=int(rest[1]), voice_key=voice)
        else:  # rm:url
            url = cd.get("pending_remake_url")
            if not url:
                await q.answer("Paste the link again")
                return
            ok = await start_remake(context, chat_id, dry, url=url, voice_key=voice)
        if ok:
            await q.answer("Started")
            await show(context, chat_id, "Writing the script. Progress below 👇", None, q)
        else:
            await q.answer("Busy")
            await busy_screen(context, chat_id, q)
        return

    if kind == "d" or (kind == "g" and rest[1] == "edit"):
        gen_id, action = int(rest[0]), rest[1]
        gen = pipeline.get_generation(gen_id)
        if gen is None:
            await q.answer("Not found")
            return
        if action == "edit":
            await q.answer()
            cd["awaiting"] = ("script_edit", gen_id)
            where = "" if gen.status in ("draft", "failed") else " A new version is made; this video stays as it is."
            await context.bot.send_message(
                chat_id, f"✏️ What should change in #{gen_id}?{where}\nSay it in your words (\"shorter hook\", "
                "\"end with our free consultation\"), or replace a scene's words exactly:\n<code>2: new words</code>",
                parse_mode=ParseMode.HTML)
            return
        if action == "people":
            await q.answer()
            await ask_for_people(context, chat_id, prj.resolve(gen.project_id), gen_id if gen.status in ("draft", "failed") else None)
            return
        if action in ("voice", "style", "back", "v", "s"):
            if gen.status not in ("draft", "failed"):
                await q.answer("Already made")
                return
            await q.answer()
            back = kb.draft(gen_id, get_settings(), gen.voice_key, gen.style_key, **_draft_size(gen))
            if action == "voice":
                await q.edit_message_reply_markup(kb.voice_pick(gen_id, get_settings(), gen.voice_key))
            elif action == "style":
                await q.edit_message_reply_markup(kb.style_pick(gen_id, get_settings(), gen.style_key))
            elif action == "back" or rest[2] in (gen.voice_key, gen.style_key):
                await q.edit_message_reply_markup(back)
            elif action == "s":
                if await start_style_change(context, chat_id, gen_id, rest[2]):
                    await q.edit_message_reply_markup(None)
                else:
                    await busy_screen(context, chat_id)
            elif await start_voice_change(context, chat_id, gen_id, rest[2]):
                await q.edit_message_reply_markup(None)
            else:
                await busy_screen(context, chat_id)
            return
        if action == "fresh":
            if await start_fresh(context, chat_id, gen_id):
                await q.answer("Writing a new script")
                if gen.status == "draft":
                    await q.edit_message_reply_markup(None)  # it is replaced; its buttons would act on a dropped draft
            else:
                await q.answer("Busy")
                await busy_screen(context, chat_id)
            return
        if action == "drop":
            await q.answer("Dropped")
            if gen.status == "draft":
                pipeline._update(gen_id, status="dropped")
            await q.edit_message_reply_markup(None)
            return
        if gen.status not in ("draft", "failed"):  # a failed video can be tried again from its script
            await q.answer("Already made" if gen.status in ("ready", "delivered") else "Already being made")
            return
        if await start_produce(context, chat_id, gen_id, action == "dry"):
            await q.answer("Started")  # buttons stay: if it fails, tap again
        else:
            await q.answer("Busy")
            await busy_screen(context, chat_id)
        return

    if kind == "c":
        await q.answer()
        if rest[0] == "add":
            await ask_for_competitor(context, chat_id, q)
        elif rest[0] == "rm":
            acc = next((a for a in pipeline.list_accounts() if str(a.id) == rest[1]), None)
            if acc:
                pipeline.remove_account(acc.platform, acc.handle)
                discover.forget(prj.active_project_id(), acc.handle)
            await screen_competitors(context, chat_id, q)
        elif rest[0] == "plat":
            handle = cd.pop("pending_handle", None)
            if handle:
                await _add_competitor(context, chat_id, rest[1], handle, q)
        elif rest[0] == "link":
            pending = cd.pop("pending_link", None)
            if pending:
                await _add_competitor(context, chat_id, pending[0], pending[1], q)
        return

    if kind == "p":
        await q.answer()
        if rest[0] == "list":
            await screen_projects(context, chat_id, q)
        elif rest[0] == "new":
            cd["awaiting"] = ("project_name",)
            await show(context, chat_id, "<b>New project</b>\nWhat's the startup called?", None, q)
        elif rest[0] == "use":
            if busy():
                await show(context, chat_id, "Switch projects after the running job finishes (or stop it).", kb.status(True), q)
                return
            prj.set_active(int(rest[1]))
            await screen_home(context, chat_id, q)
        elif rest[0] == "rm":
            p = prj.get_project(int(rest[1]))
            if p:
                await show(context, chat_id, f"Remove project <b>{escape(p.name)}</b>? Its videos and data stay on disk, "
                                             "but it disappears from the list.", kb.confirm_remove_project(p.id), q)  # type: ignore[arg-type]
        elif rest[0] == "rmyes":
            if busy():
                await show(context, chat_id, "Wait for the running job to finish first.", kb.status(True), q)
                return
            try:
                prj.archive_project(int(rest[1]))
            except ValueError as e:
                await show(context, chat_id, escape(str(e)), None, q)
                return
            await screen_projects(context, chat_id, q)
        return

    if kind == "b":
        await q.answer()
        if rest[0] == "show":
            await screen_brand(context, chat_id, q)
        elif rest[0] == "edit":
            cd["awaiting"] = ("brand_edit", int(rest[1]))
            await show(context, chat_id, m.EDIT_PROMPT, None, q)
        elif rest[0] == "redo":
            pid = int(rest[1])
            cd["awaiting"] = ("brief", pid)
            p = prj.get_project(pid)
            await show(context, chat_id, m.BRIEF_PROMPT.format(name=escape(p.name if p else "the startup")), None, q)
        elif rest[0] == "people":
            await ask_for_people(context, chat_id, int(rest[1]), None)
        elif rest[0] == "photos":
            await screen_photos(context, chat_id, int(rest[1]), q)
        elif rest[0] == "photosrm":
            photos.clear(int(rest[1]))
            await screen_photos(context, chat_id, int(rest[1]), q)
        elif rest[0] == "ok":
            if (cd.get("awaiting") or ("",))[0] == "photos":
                cd.pop("awaiting", None)
            await show(context, chat_id, "✅ Saved.", None, q)
            await screen_home(context, chat_id)
        return

    if kind == "pic":  # the request for ChatGPT pictures
        gen_id, action = int(rest[0]), rest[1]
        await q.edit_message_reply_markup(None)
        if action == "ai":
            if await start_produce(context, chat_id, gen_id, None, picture_source="ai"):
                await q.answer("Making it with AI pictures")
                await _next_pictures(context.bot, cd, chat_id, gen_id)
            else:
                await q.answer("Busy")
                await busy_screen(context, chat_id)
                await q.edit_message_reply_markup(kb.pictures(gen_id))
        else:
            await q.answer("Stopped waiting")
            cd.setdefault("pictures_stopped", set()).add(gen_id)
            await _next_pictures(context.bot, cd, chat_id, gen_id)
            await context.bot.send_message(chat_id, f"Stopped waiting for pictures for #{gen_id}. Its script stays; "
                                                    "pictures already sent are kept for 🎬 Make video.")
        return

    if kind == "s":
        await q.answer()
        key, value = rest
        s = get_settings()
        g = s.generation
        if key == "provider" and value in PROVIDERS:
            set_runtime_override("generation.video_provider", value)
        elif key == "budget":
            set_runtime_override("generation.daily_budget_usd", max(1.0, g.daily_budget_usd + float(value)))
        elif key == "videos":
            set_runtime_override("generation.videos_per_run", min(5, max(1, g.videos_per_run + int(value))))
        elif key == "threshold":
            set_runtime_override("scoring.outlier_threshold", max(1.5, s.scoring.outlier_threshold + float(value)))
        elif key == "pictures":
            set_runtime_override("generation.picture_source", "ai" if g.picture_source == "chatgpt" else "chatgpt")
        await screen_settings(context, chat_id, q)
        return

    if kind == "g":
        gen_id, action = int(rest[0]), rest[1]
        if action == "approve":
            await q.answer("Approved")
            pipeline.record_decision(gen_id, "approved")
            slot = autopilot.record_decision(gen_id, "approved")
            label = "✅ Approved" + (f": comes back {m._when(_local(slot.post_at))} to post" if slot else "")
            await q.edit_message_reply_markup(_after(gen_id, label))
        elif action == "reject":
            await q.answer()
            pipeline.record_decision(gen_id, "rejected")
            autopilot.record_decision(gen_id, "rejected")
            await q.edit_message_reply_markup(kb.reject_reasons(gen_id))
        elif action == "fresh":
            if await start_fresh(context, chat_id, gen_id):
                await q.answer("Writing a new script")
            else:
                await q.answer("Busy")
                await busy_screen(context, chat_id)
        elif action == "car":
            if start_carousel(context, chat_id, gen_id=gen_id):
                await q.answer("Making a new carousel")
            else:
                await q.answer("Busy")
                await busy_screen(context, chat_id)
        elif action in ("regen", "hook"):
            if await start_regen(context, chat_id, gen_id, action):
                await q.answer("Started")
            else:
                await q.answer("Busy")
                await busy_screen(context, chat_id)
        return

    if kind == "r":
        gen_id, choice = int(rest[0]), rest[1]
        await q.answer()
        if choice == "other":
            cd["awaiting"] = ("reason", gen_id)
            await q.edit_message_reply_markup(_after(gen_id, "👎 Rejected"))
            await context.bot.send_message(chat_id, "What's wrong with it? Type a short reason.")
            return
        if choice.isdigit() and int(choice) < len(m.REJECT_REASONS):
            reason = m.REJECT_REASONS[int(choice)]
            pipeline.record_decision(gen_id, "rejected", reason)
            await q.edit_message_reply_markup(_after(gen_id, f"👎 Rejected: {reason}"))
        else:
            await q.edit_message_reply_markup(_after(gen_id, "👎 Rejected"))
        await maybe_replace(context, chat_id, gen_id)
        return

    if kind == "ap":
        await on_autopilot_button(context, chat_id, q, rest)
        return
    if kind == "dc":
        await on_discovery_button(context, chat_id, q, rest)
        return

    await q.answer()


async def _add_competitor(context: Ctx, chat_id: int, platform: str, handle: str, q: Any = None) -> None:
    try:
        acc = pipeline.add_account(platform, handle)
    except ValueError as e:
        await show(context, chat_id, escape(str(e)), None, q)
        return
    n = len(pipeline.list_accounts())
    label = m.PLATFORM_LABELS.get(acc.platform, acc.platform)
    await show(context, chat_id, f"✅ Added {label} <b>@{escape(acc.handle)}</b>. You have {n} competitor{'s' if n != 1 else ''}.",
               kb.added_account(), q)


# ================================================================== typed text


@restricted
async def on_text(update: Update, context: Ctx) -> None:
    chat_id = chat_id_of(update)
    cd = context.chat_data
    assert cd is not None
    text = ((update.message.text if update.message else "") or "").strip()

    action = m.menu_action(text)
    if action:
        cd.pop("awaiting", None)
        await dispatch(action, context, chat_id)
        return

    awaiting = cd.pop("awaiting", None)
    if awaiting and awaiting[0] == "project_name":
        if busy():
            await reply(update, "Create the project after the running job finishes (or stop it).")
            return
        try:
            p = prj.create_project(text)
        except ValueError as e:
            cd["awaiting"] = awaiting
            await reply(update, escape(str(e)))
            return
        prj.set_active(p.id)  # type: ignore[arg-type]
        cd["awaiting"] = ("brief", p.id)
        await reply(update, f"✅ Created and switched to <b>{escape(p.name)}</b>.\n\n" + m.BRIEF_PROMPT.format(name=escape(p.name)))
        return
    if awaiting and awaiting[0] in ("brief", "brand_edit"):
        if len(text) < 15:
            cd["awaiting"] = awaiting
            await reply(update, "A bit more detail please: a few sentences, or a website link.")
            return
        await _run_brand_llm(context, chat_id, awaiting[1], text, revise=awaiting[0] == "brand_edit")
        return
    if awaiting and awaiting[0] == "photos":
        cd["awaiting"] = awaiting
        item = photos.describe_last(awaiting[1], text)
        if item is None:
            await reply(update, "All photos are described. Send more with a caption, or tap ✅ Done.")
        else:
            await reply(update, f"📸 Photo {item['n']}: {escape(item['note'])}")
        return
    if awaiting and awaiting[0] == "characters":
        if len(text) < 5:
            cd["awaiting"] = awaiting
            await reply(update, "Describe how people should look (a sentence or two).")
            return
        if not await start_people_change(context, chat_id, awaiting[1], text, awaiting[2]):
            cd["awaiting"] = awaiting
            await busy_screen(context, chat_id)
        return
    if awaiting and awaiting[0] == "script_edit":
        if len(text) < 3:
            cd["awaiting"] = awaiting
            await reply(update, "Tell me what to change.")
            return
        if not await start_script_edit(context, chat_id, awaiting[1], text):
            cd["awaiting"] = awaiting
            await busy_screen(context, chat_id)
        return
    if awaiting and awaiting[0] == "own":
        if len(text) < 15:
            cd["awaiting"] = awaiting
            await reply(update, "A bit more please: the whole script, or a few sentences about the idea.")
            return
        cd["pending_own"] = (awaiting[1], text)
        await reply(update, m.OWN_VOICE[awaiting[1]], reply_markup=kb.own_voice(get_settings()))
        return
    if awaiting and awaiting[0] == "reason":
        pipeline.record_decision(awaiting[1], "rejected", text[:1000])
        await reply(update, "Thanks, noted.")
        await maybe_replace(context, chat_id, awaiting[1])
        return
    if awaiting and awaiting[0] == "question":
        if len(text) < 5:
            cd["awaiting"] = awaiting
            await reply(update, "Send the whole question, please.")
            return
        await reply(update, "Adding it to the ideas...")
        try:
            added = await asyncio.to_thread(ideas.add_question, text, awaiting[1])
        except Exception as e:  # noqa: BLE001
            log.exception("adding a question failed")
            await reply(update, f"Couldn't add it: {escape(str(e)[:300])}")
            return
        lines = [f"✅ <b>{escape(i.title)}</b> (score {i.score:.2f})" for i in added] or \
            ["That one is already on the list; it now ranks higher."]
        await reply(update, "\n".join(lines) + "\n\nForward more anytime: 🤖 Autopilot → 📩.",
                    reply_markup=kb.ideas(ideas.top_ideas(awaiting[1], 8)))
        return
    if awaiting and awaiting[0] == "series":
        try:
            series = ideas.add_series(text, awaiting[1])
        except ValueError as e:
            cd["awaiting"] = awaiting
            await reply(update, f"{escape(str(e))}. Try again (or tap ✖ in the menu).")
            return
        await reply(update, f"✅ Series <b>{escape(series.name)}</b> with {len(series.episodes)} episodes. One episode "
                            "goes into each week's plan.")
        await screen_series(context, chat_id, project_id=awaiting[1])
        return

    video = pipeline.parse_video_url(text)
    if video:  # a reel / TikTok video link: offer to remake it
        url = next((w for w in text.split() if pipeline.parse_video_url(w)), text)
        post = pipeline.find_post_by_url(url)
        if post is not None:
            await screen_remake_confirm(context, chat_id, post.id)  # type: ignore[arg-type]
        else:
            cd["pending_remake_url"] = url
            s = get_settings()
            info = {"url": url, "handle": "", "platform": video[0], "views": 0, "analyzed": False}
            await send(context.bot, chat_id, m.remake_confirm_text(info, s, costs.spent_today()),
                       kb.remake_confirm(None, s, analyzed=False, platform=video[0]))
        return

    parsed = m.parse_profile(text)
    if awaiting and awaiting[0] == "add_account":
        if parsed is None:
            cd["awaiting"] = awaiting
            await reply(update, "That doesn't look like a profile link or @handle. Try again, or tap ✖ in the menu.")
            return
        platform, handle = parsed
        if platform:
            await _add_competitor(context, chat_id, platform, handle)
        else:
            cd["pending_handle"] = handle
            await reply(update, f"Is <b>@{escape(handle)}</b> on TikTok or Instagram?", reply_markup=kb.pick_platform())
        return

    if parsed and parsed[0]:  # a profile link pasted anytime
        cd["pending_link"] = parsed
        await reply(update, "Looks like a competitor profile.", reply_markup=kb.confirm_link(*parsed))  # type: ignore[arg-type]
        return

    await screen_home(context, chat_id)


# ================================================================== schedule + main


async def scheduled_run(context: Ctx) -> None:
    chat_ids = sorted(get_secrets().allowed_chat_ids())
    if not chat_ids:
        return
    chat_id = chat_ids[0]
    n = get_settings().generation.videos_per_run
    if not await start_video(context, chat_id, n, False, skip_analysis=False):
        await context.bot.send_message(chat_id, f"Skipped the scheduled run: busy with {STATE['job']}.")


# ================================================================== autopilot

TICK_S = 600  # the autopilot checks every 10 minutes: weekly run due, videos left to make, posts due


def _local(at: dt.datetime) -> dt.datetime:
    at = at if at.tzinfo else at.replace(tzinfo=dt.UTC)
    return at.astimezone(ZoneInfo(get_settings().autopilot.timezone))


def _ap_project() -> Any:
    pid = autopilot.project_id()
    p = prj.get_project(pid)
    assert p is not None
    return p


async def screen_autopilot(context: Ctx, chat_id: int, q: Any = None) -> None:
    s = get_settings()
    p = _ap_project()
    rows = autopilot.plan_rows(p.id)
    text = m.autopilot_text(s=s, project=p.name, rows=rows, n_ideas=len(ideas.top_ideas(p.id, 500)),
                            n_series=len([x for x in ideas.list_series(p.id) if x.active]),
                            next_run=_local(autopilot.next_run(p.id, settings=s)),
                            spent_week=sum(costs.breakdown(7).values()))
    if p.id != prj.active_project().id:
        text += f"\n\n(The autopilot works for <b>{escape(p.name)}</b>; turn it off and on again to switch to the " \
                "project you're in now.)"
    voices = [(k, o.label) for k in s.autopilot.voices if (o := s.voice.option(k))]
    await show(context, chat_id, text, kb.autopilot(s.autopilot.enabled, sum(r["status"] == "ready" for r in rows),
                                                    voices, s.autopilot.picture_source), q)


async def screen_ideas(context: Ctx, chat_id: int, q: Any = None) -> None:
    pid = autopilot.project_id()
    items = ideas.top_ideas(pid, 8)
    await show(context, chat_id, m.ideas_text(items, len(ideas.top_ideas(pid, 500))), kb.ideas(items), q)


async def screen_series(context: Ctx, chat_id: int, q: Any = None, project_id: int | None = None) -> None:
    items = ideas.list_series(project_id or autopilot.project_id())
    await show(context, chat_id, m.series_text(items), kb.series(items), q)


async def send_pack(app: Any, bot: Bot, chat_id: int, pid: int, gens: list[Generation]) -> None:
    ready = [g for g in gens if g.status == "ready"]
    waiting = [g for g in gens if g.status == "draft" and g.stage == "pictures"]
    for g in ready:
        await deliver(bot, chat_id, g)
    rows = autopilot.plan_rows(pid)
    if gens:
        await send(bot, chat_id, m.pack_text(rows), kb.pack(sum(r["status"] == "ready" for r in rows)))
    if waiting:
        await send(bot, chat_id, f"🎨 <b>{len(waiting)} post{'s' if len(waiting) != 1 else ''} wait for your "
                                 "ChatGPT pictures.</b> Their scripts are written. I'll send the prompts one post at "
                                 "a time; each post is made as soon as its pictures are in, then comes back here "
                                 "for approval.")
        for g in waiting:
            await ask_for_pictures(app, bot, chat_id, g.id)  # type: ignore[arg-type]
    fresh = [c for c in discover.state(pid)["candidates"][-40:] if c.get("status") in ("added", "suggested")
             and not c.get("shown")]
    if fresh:
        await send(bot, chat_id, m.found_competitors_text(fresh), kb.found_competitors(
            [c for c in fresh if c["status"] == "suggested"]))
        discover.mark_shown(pid, [c["username"] for c in fresh])


def start_autopilot(context: Ctx, chat_id: int, *, what: str = "week", dry: bool = False,
                    slot_ids: list[int] | None = None) -> bool:
    """what: week (refresh, ideas, plan, make) | make (videos still missing) | slots (these slots only)."""
    p = _ap_project()
    pid: int = p.id  # type: ignore[assignment]
    title = {"week": f"{p.name}: {'test of the ' if dry else ''}weekly autopilot run",
             "make": f"{p.name}: the plan's remaining videos", "slots": f"{p.name}: replacement video"}[what]

    def work(notify: pipeline.Notify) -> list[Generation]:
        costs.set_project(pid)
        if what == "week":
            return autopilot.run_week(pid, notify, dry_run=dry)
        return autopilot.make_videos(pid, notify, dry_run=dry, slot_ids=slot_ids)

    async def done(gens: list[Generation]) -> None:
        if dry:
            for g in gens:
                await deliver(context.bot, chat_id, g)
            await send(context.bot, chat_id, "🧪 That's the test: real scripts and voice, placeholder pictures. It "
                                             "was not added to the plan. Turn the autopilot on, or ▶️ Run now.",
                       kb.pack(0))
            return
        await send_pack(context.application, context.bot, chat_id, pid, gens)

    async def failed(e: Exception) -> None:
        if isinstance(e, autopilot.NoIdeas):
            await send(context.bot, chat_id, f"{escape(str(e))}.", kb.ideas([]))

    return start_job(context, chat_id, title, work, done, failed)


async def maybe_replace(context: Ctx, chat_id: int, gen_id: int) -> None:
    """A rejected planned video is remade from the next idea, same language and posting time."""
    gen = pipeline.get_generation(gen_id)
    if not get_settings().autopilot.replace_rejected or gen is None or gen.provider == "stub":
        return
    new = autopilot.replace_slot(gen_id)
    if new is None:
        if (slot := autopilot.slot_for_generation(gen_id)) and slot.error != "replaced":
            await send(context.bot, chat_id, "No ideas left to replace it. Add a 📩 student question or a 📺 series.")
        return
    idea = ideas.get_idea(new.idea_id)
    title = escape(idea.title if idea else "the next idea")
    est = autopilot.estimate_usd(new.kind, get_settings())
    if start_autopilot(context, chat_id, what="slots", slot_ids=[new.id]):  # type: ignore[list-item]
        await send(context.bot, chat_id, f"🔁 Making a replacement for {m._when(_local(new.post_at))}: <b>{title}</b> "
                                         f"(~${est:.2f}).")
    else:
        await send(context.bot, chat_id, f"🔁 Replacement planned: <b>{title}</b>. It's made on the next check, "
                                         "after the current job.")


async def send_post_reminder(bot: Bot, chat_id: int, slot: Any) -> None:
    gen = pipeline.get_generation(slot.generation_id) if slot.generation_id else None
    row = next((r for r in autopilot.plan_rows(slot.project_id) if r["id"] == slot.id), None)
    if gen is None or row is None:
        return
    if gen.kind == "carousel":
        await send_slides(bot, chat_id, gen)
        await send(bot, chat_id, m.post_text(gen, row, approved=slot.status == "approved"),
                   kb.posted(slot.id, slot.status == "approved"))
        return
    if not gen.video_path or not Path(gen.video_path).exists():
        return
    video = Path(gen.video_path)
    info = probe(video)
    with video.open("rb") as vf:
        await bot.send_video(chat_id, vf, supports_streaming=True, width=info.width, height=info.height,
                             duration=int(round(info.duration)), read_timeout=300, write_timeout=300)
    approved = slot.status == "approved"
    await send(bot, chat_id, m.post_text(gen, row, approved=approved), kb.posted(slot.id, approved))


async def autopilot_tick(context: Ctx) -> None:
    """Every 10 minutes: send posts that are due, then start the weekly run (or the videos the budget held back)."""
    s = get_settings()
    chat_ids = sorted(get_secrets().allowed_chat_ids())
    if not s.autopilot.enabled or not chat_ids:
        return
    chat_id = chat_ids[0]
    try:
        pid = autopilot.project_id(s)
        for slot in autopilot.due_posts(pid):
            autopilot.mark_reminded(slot.id)  # type: ignore[arg-type]  # once, even if sending fails
            try:
                await send_post_reminder(context.bot, chat_id, slot)
            except Exception:  # noqa: BLE001
                log.exception("post reminder for slot %s failed", slot.id)
        autopilot.expire_missed(pid)
        cd = context.application.chat_data[chat_id]
        stopped = cd.get("pictures_stopped", set())
        for gid in autopilot.waiting_for_pictures(pid):
            if gid not in stopped and gid not in cd.get("picture_queue", []):
                await ask_for_pictures(context.application, context.bot, chat_id, gid)  # e.g. after a restart
        if busy():
            return
        if cd.get("pictures_for") is None:  # pictures came in while another job ran: finish those posts now
            for gid in autopilot.waiting_for_pictures(pid):
                g = pipeline.get_generation(gid)
                if g and pipeline.n_pictures(g) and None not in pipeline.assign_pictures(
                        pipeline.pictures_dir(g), pipeline.n_pictures(g)):
                    if await start_produce(context, chat_id, gid, None):
                        return
        if autopilot.week_due(pid, settings=s):
            if start_autopilot(context, chat_id, what="week"):
                await send(context.bot, chat_id, "🤖 Weekly autopilot run started: checking competitors, picking "
                                                 "ideas, making this week's videos. You'll get them for review.")
        elif autopilot.to_make(pid, s) and \
                autopilot.estimate_video_usd(s) <= s.generation.daily_budget_usd - costs.spent_today():
            start_autopilot(context, chat_id, what="make")
    except Exception:  # noqa: BLE001  the check must keep running
        log.exception("autopilot check failed")


def start_carousel(context: Ctx, chat_id: int, *, gen_id: int | None = None, voice_key: str | None = None) -> bool:
    """A carousel now: a new one in place of `gen_id` (same idea and language), or from the top idea in `voice_key`."""
    pid = autopilot.project_id()

    def work(notify: pipeline.Notify) -> Generation:
        costs.set_project(pid)
        if gen_id:
            return pipeline.remake_carousel(gen_id, notify=notify)
        top = ideas.top_ideas(pid, 1)
        if not top:
            raise autopilot.NoIdeas("no ideas yet: tap 🔄 Find new ideas or add a student question")
        return pipeline.make_carousel(idea_text=ideas.brief(top[0]), project_id=pid, voice_key=voice_key,
                                      idea_id=top[0].id, notify=notify)

    async def done(gen: Generation) -> None:
        autopilot.finished(gen)  # a new carousel takes its planned slot
        await deliver(context.bot, chat_id, gen)

    return start_job(context, chat_id, "Making a carousel", work, done)


async def on_discovery_button(context: Ctx, chat_id: int, q: Any, rest: list[str]) -> None:
    pid = prj.active_project_id()
    if rest[0] == "find":
        est = 0.5

        def work(notify: pipeline.Notify) -> list[dict[str, Any]]:
            costs.set_project(pid)
            return discover.discover(pid, notify)

        async def done(run: list[dict[str, Any]]) -> None:
            discover.mark_shown(pid, [c["username"] for c in run])
            await send(context.bot, chat_id, m.found_competitors_text(run),
                       kb.found_competitors([c for c in run if c["status"] == "suggested"]))

        if start_job(context, chat_id, f"Finding competitors (~${est:.1f})", work, done):
            await q.answer("Started")
        else:
            await q.answer("Busy")
            await busy_screen(context, chat_id)
        return
    user = rest[1] if len(rest) > 1 else ""
    if rest[0] == "add":
        pipeline.add_account("instagram", user, pid)
        discover.set_candidate(pid, user, "added")
        await q.answer(f"Added @{user}")
    elif rest[0] == "no":
        discover.set_candidate(pid, user, "dismissed")
        await q.answer("Won't suggest it again")
    left = discover.suggestions(pid)
    try:
        await q.edit_message_reply_markup(kb.found_competitors(left))
    except BadRequest:
        pass


def _after(gen_id: int, label: str) -> InlineKeyboardMarkup:
    """The buttons left under a decided post: carousels only offer a new carousel."""
    gen = pipeline.get_generation(gen_id)
    if gen is not None and gen.kind == "carousel":
        rows = kb.label(label).inline_keyboard
        if not label.startswith("✅"):
            rows = (*rows, *kb.carousel(gen_id).inline_keyboard[1:])
        return InlineKeyboardMarkup(rows)
    return kb.after_decision(gen_id, label)


async def on_autopilot_button(context: Ctx, chat_id: int, q: Any, rest: list[str]) -> None:
    cd = context.chat_data
    assert cd is not None
    action = rest[0]
    s = get_settings()
    if action == "show":
        await q.answer()
        await screen_autopilot(context, chat_id, q)
    elif action == "toggle":
        on = not s.autopilot.enabled
        if on:
            set_runtime_override("autopilot.project_id", prj.active_project().id)
        set_runtime_override("autopilot.enabled", on)
        await q.answer("Autopilot on" if on else "Autopilot off")
        if on:
            p = _ap_project()
            due = autopilot.week_due(p.id)
            await send(context.bot, chat_id, f"🤖 Autopilot is on for <b>{escape(p.name)}</b>. "
                       + ("The first run starts within 10 minutes. " if due else "")
                       + "Keep the bot running (and the Mac awake) so it can work and remind you.")
        await screen_autopilot(context, chat_id, q)
    elif action == "pics":
        new = "ai" if s.autopilot.picture_source == "chatgpt" else "chatgpt"
        set_runtime_override("autopilot.picture_source", new)
        await q.answer("Pictures: ChatGPT" if new == "chatgpt" else "Pictures: AI")
        await screen_autopilot(context, chat_id, q)
    elif action in ("run", "dry"):
        if start_autopilot(context, chat_id, what="week", dry=action == "dry"):
            await q.answer("Started")
        else:
            await q.answer("Busy")
            await busy_screen(context, chat_id)
    elif action == "n":
        set_runtime_override("autopilot.reels_per_week", min(14, max(1, s.autopilot.reels_per_week + int(rest[1]))))
        await q.answer()
        await screen_autopilot(context, chat_id, q)
    elif action == "cn":
        set_runtime_override("autopilot.carousels_per_week",
                             min(7, max(0, s.autopilot.carousels_per_week + int(rest[1]))))
        await q.answer()
        await screen_autopilot(context, chat_id, q)
    elif action == "car":
        if start_carousel(context, chat_id, voice_key=rest[1]):
            await q.answer("Making a carousel")
        else:
            await q.answer("Busy")
            await busy_screen(context, chat_id)
    elif action == "okall":
        n = len(autopilot.approve_all(autopilot.project_id(s)))
        await q.answer(f"Approved {n}")
        await send(context.bot, chat_id, f"✅ Approved {n} video{'s' if n != 1 else ''}. Each comes back here at its "
                                         "posting time with the caption." if n else "Nothing waiting for approval.")
    elif action == "ideas":
        await q.answer()
        await screen_ideas(context, chat_id, q)
    elif action == "mine":
        pid = autopilot.project_id(s)

        def work(notify: pipeline.Notify) -> list[Any]:
            costs.set_project(pid)
            return ideas.mine(pid, notify)

        async def done(_: Any) -> None:
            await screen_ideas(context, chat_id)

        if start_job(context, chat_id, "Finding video ideas", work, done):
            await q.answer("Started")
        else:
            await q.answer("Busy")
            await busy_screen(context, chat_id)
    elif action == "skip":
        ideas.set_status(int(rest[1]), "skipped")
        await q.answer("Dropped")
        await screen_ideas(context, chat_id, q)
    elif action == "q":
        await q.answer()
        cd["awaiting"] = ("question", autopilot.project_id(s))
        await send(context.bot, chat_id, m.QUESTION_PROMPT)
    elif action == "series":
        await q.answer()
        await screen_series(context, chat_id, q)
    elif action == "snew":
        await q.answer()
        cd["awaiting"] = ("series", autopilot.project_id(s))
        await send(context.bot, chat_id, m.SERIES_PROMPT)
    elif action in ("spause", "srm"):
        sid = int(rest[1])
        if action == "srm":
            ideas.remove_series(sid)
        else:
            series = next((x for x in ideas.list_series(autopilot.project_id(s)) if x.id == sid), None)
            if series:
                ideas.set_series_active(sid, not series.active)
        await q.answer()
        await screen_series(context, chat_id, q)
    elif action in ("posted", "noskip"):
        autopilot.mark_posted(int(rest[1]), posted=action == "posted")
        await q.answer("Noted")
        await q.edit_message_reply_markup(kb.label("📤 Posted" if action == "posted" else "⏭ Not posted"))
    else:
        await q.answer()


async def on_error(update: object, context: Ctx) -> None:
    log.exception("telegram handler error", exc_info=context.error)


async def post_init(app: Application) -> None:
    await app.bot.set_my_commands([BotCommand(c, d) for c, d in COMMANDS])


def build_app() -> Application:
    secrets = get_secrets()
    secrets.require("telegram_bot_token")
    app = (Application.builder().token(secrets.telegram_bot_token)  # type: ignore[arg-type]
           .concurrent_updates(True).post_init(post_init).build())
    for names, fn in [
        (("start", "menu"), cmd_start), (("help",), cmd_help), (("video", "new"), cmd_video),
        (("generate",), cmd_generate), (("run",), cmd_run), (("analyze",), cmd_analyze),
        (("competitors", "accounts"), cmd_accounts), (("playbook",), cmd_playbook), (("settings",), cmd_settings),
        (("status",), cmd_status), (("cost", "costs"), cmd_cost), (("skip", "cancel"), cmd_skip),
        (("projects", "project"), cmd_projects), (("brand", "profile"), cmd_brand),
        (("autopilot", "plan"), cmd_autopilot), (("ideas",), cmd_ideas),
    ]:
        app.add_handler(CommandHandler(list(names), fn))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, on_picture))
    app.add_error_handler(on_error)

    sched = load_file_settings().schedule
    if sched.enabled and app.job_queue is not None:
        hh, mm = (int(x) for x in sched.time.split(":"))
        app.job_queue.run_daily(scheduled_run, time=dt.time(hh, mm, tzinfo=ZoneInfo(sched.timezone)))
        log.info("daily run scheduled at %s %s", sched.time, sched.timezone)
    if app.job_queue is not None:  # the autopilot checks itself (it is turned on and off from Telegram)
        app.job_queue.run_repeating(autopilot_tick, interval=TICK_S, first=30)
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    init_db()
    build_app().run_polling(allowed_updates=Update.ALL_TYPES)


async def send_generations(gens: list[Generation]) -> None:
    """Deliver from outside the bot process (CLI `--send`)."""
    secrets = get_secrets()
    secrets.require("telegram_bot_token")
    bot = Bot(secrets.telegram_bot_token)  # type: ignore[arg-type]
    async with bot:
        for chat_id in sorted(secrets.allowed_chat_ids()):
            await deliver_all(bot, chat_id, gens)
