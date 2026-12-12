"""The guided first run in iMessage, kept to two questions:

1. their business: a website or one sentence -> "Got it: <name>" (no profile dump);
2. a look: 3 sample pictures of their business (UGC, pixel art, 3D cartoon), reply 1, 2 or 3 -> their first video
   (about imessage.video_seconds long) arrives by itself, about 5 minutes later.

Shipmas picks everything else: the voice (the brand's language), the idea (from a top TikTok in their niche, searched
quietly while they choose, else their business profile) and the script, which they never have to read.

Code moves the steps forward and sends the pictures and the video. The chat model only maps the person's replies
onto business_set and setup_look; the context note tells it which step the chat is on (GUIDE).
"""

from __future__ import annotations

import io
import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, Field

from middleman import costs, llm, pipeline
from middleman import projects as prj
from middleman.config import Brand, data_dir, get_settings
from middleman.db import ACTIVE_PROJECT_KEY, session, set_state
from middleman.imessage import actions as act
from middleman.imessage import outbox
from middleman.imessage.jobs import QUEUE, Chat
from middleman.imessage.models import ChatProfile
from middleman.models import Generation

log = logging.getLogger(__name__)

STEPS = ("business", "look", "making", "done")
LEGACY = {"goal": "business", "confirm": "business", "drafting": "done"}  # steps of the older, longer setup
PICTURE_USD = 0.015  # a sample picture (measured: $0.006 realistic, $0.015 pixel/cartoon, $0.04 UGC)
SEARCH_USD = 0.10  # one niche search on Apify (4 hashtags x 6 videos; measured 2026-12-12: 18 videos, $0.068)
PLAN_USD = 0.01  # the chat model turning the profile into a picture scene and search keywords

WELCOME = ("Hi, I'm **Shipmas** 👋 I make short videos for your business.\n\n"
           "**What's your business?** Send your website or one sentence.")
WELCOME_BACK = "Welcome back 👋 Say **new video**, or tell me what to change."

GUIDE = {
    "business": ("NEW USER, setup step 1 of 2. If this is their first text, greet them as Shipmas in one short line "
                 "and ask what their business is: their website or one sentence. As soon as they describe it or "
                 "send a link, call business_set with their words; 3 sample pictures follow by themselves. Don't "
                 "ask about goals, voices, length or anything else."),
    "look": ("Setup step 2 of 2: 3 sample pictures were texted, numbered 1-3 (or are on the way). When they pick one "
             "(a number or a name like pixel), call setup_look with it: their first video is then made by itself, "
             "with the voice and script chosen for them. Don't quote a price or ask anything else."),
    "making": ("Their first video is being made (about 5 minutes) and arrives by itself. Answer questions in a "
               "line; start nothing else."),
}


# ------------------------------------------------------------------ state

def state(chat: Chat) -> dict[str, Any]:
    with session() as s:
        p = s.get(ChatProfile, chat.key)
        return dict(p.setup or {}) if p else {}


def save(chat: Chat, **changes: Any) -> dict[str, Any]:
    with session() as s:
        p = s.get(ChatProfile, chat.key)
        assert p is not None
        p.setup = {**(p.setup or {}), **changes}
        s.add(p)
        s.commit()
        return dict(p.setup)


def step(chat: Chat) -> str:
    """Where this chat is in the setup. Chats that never started it count as done if they already have a business
    profile (and the owner never starts it by itself)."""
    current = state(chat).get("step")
    current = LEGACY.get(current, current)
    if current in STEPS:
        return current
    if chat.owner or not act.brand_of(chat).is_template():
        return "done"
    return "business"


def guide(chat: Chat) -> str:
    return GUIDE.get(step(chat), "")


def welcome(chat_key: str) -> str:
    """The reply to START: the setup's first question for someone new, a short hello for someone known."""
    with session() as s:
        p = s.get(ChatProfile, chat_key)
        project = prj.get_project(p.project_id) if p and p.project_id else None
    known = bool(project and not Brand.model_validate(project.brand or {}).is_template())
    return WELCOME_BACK if known else WELCOME


def _send(chat: Chat, text: str) -> None:
    outbox.text(chat.linq_chat_id, text)


def _looks_usd() -> float:
    return PLAN_USD + len(get_settings().imessage.setup_looks) * PICTURE_USD + SEARCH_USD


# ------------------------------------------------------------------ tools

def setup_start(chat: Chat) -> str:
    """Start the guided setup again. The owner gets a fresh project for it, so their current one is kept."""
    if chat.owner:
        name = f"New business {time.strftime('%b %d %H:%M')}"
        try:
            project = prj.create_project(name)
        except ValueError as e:
            return str(e)
        set_state(ACTIVE_PROJECT_KEY, project.id)
        chat.project_id = project.id
    save(chat, step="business", looks=[], niche=None, look=None, video=None)
    return ("Setup restarted" + (" in a new project (the current one is kept)" if chat.owner else "")
            + ". Ask what their business is: their website or one sentence.")


def after_profile(chat: Chat, brand: Brand) -> str | None:
    """The text after a business profile is written. During setup: a one-line "got it", and the sample pictures
    start by themselves (no "looks right?" round trip; a wrong detail can still be fixed later)."""
    if step(chat) != "business":
        return None
    problem = act.spending_problem(chat, _looks_usd() + act.quick_video_usd())
    if problem:
        save(chat, step="done")
        return problem
    save(chat, step="look", looks=[], niche=None)
    _start_looks(chat)
    return f"Got it: **{brand.name or 'your business'}** 👍 Making 3 sample looks for your video..."


def _start_looks(chat: Chat) -> None:
    def work(notify: Callable[[str], None]) -> int:
        notify("Planning the sample looks...")
        plan = _plan(chat)
        save(chat, scene=plan.scene, queries=plan.queries)
        notify("Making the sample looks...")
        looks = _make_looks(chat, plan.scene)
        if not looks:
            raise RuntimeError("no sample picture could be made")
        for i, (_, name, path) in enumerate(looks, 1):
            outbox.file(chat.linq_chat_id, path, f"**{i}** · {name}")
        save(chat, looks=[key for key, _, _ in looks])
        nums = [f"**{i}**" for i in range(1, len(looks) + 1)]
        numbers = f"{', '.join(nums[:-1])} or {nums[-1]}" if len(nums) > 1 else nums[0]
        _send(chat, f"Which look do you like? Reply {numbers} and I'll make your video.")
        notify("Finding what's working in your niche...")  # quietly: it shapes the first video's idea
        save(chat, niche=_search_safely(chat, plan.queries))
        return len(looks)

    def failed(e: Exception) -> str | None:
        save(chat, step="business")
        return "Sorry, the sample pictures didn't work this time. Send your business again and I'll retry."

    QUEUE.submit(chat, "making your sample looks", work, lambda n: None, failed)


def setup_look(chat: Chat, choice: str) -> str:
    st = state(chat)
    looks: list[str] = st.get("looks") or []
    if step(chat) != "look":
        return f"Not at that step (the setup is at: {step(chat)})."
    if not looks:
        return "The sample pictures are still being made: tell them they're on the way."
    key = _pick(choice, looks)
    if key is None:
        return f"Didn't catch which one: ask them to reply with a number from 1 to {len(looks)}."
    usd = act.quick_video_usd() + (0 if st.get("niche") is not None else SEARCH_USD)
    problem = act.spending_problem(chat, usd)
    if problem:
        return problem
    set_state(f"style.{chat.project_id}", key)  # later videos keep this look
    save(chat, look=key, step="making")

    def work(notify: Callable[[str], None]) -> Generation:
        st = state(chat)
        niche = st.get("niche")
        if niche is None and st.get("queries"):  # the quiet search hadn't run (or finished) yet
            notify("Finding what's working in your niche...")
            niche = _search_safely(chat, st["queries"])
            save(chat, niche=niche)
        act._check(chat, act.quick_video_usd())
        return act.make_quick_video(chat, _idea(chat, niche or []), notify, style_key=key,
                                    on_script=lambda g: save(chat, video=g.id))

    def done(gen: Generation) -> None:
        save(chat, step="done")
        act._deliver_video(chat, gen)

    def failed(e: Exception) -> str | None:
        save(chat, step="done")
        video = state(chat).get("video")
        return act._produce_failed(int(video), e) if video else None

    place = QUEUE.submit(chat, "making your first video", work, done, failed)
    return act._queued(place, f"making their first video in that look (about {get_settings().imessage.video_seconds} "
                              "seconds long, ready in about 5 minutes)")


def niche_videos(chat: Chat, refresh: bool = False) -> str:
    """What's working in the chat's niche: the saved list (free), or a new search."""
    st = state(chat)
    niche = st.get("niche") or []
    if niche and not refresh:
        return "Top videos in their niche:\n" + "\n".join(_line(n) for n in niche[:5])
    if act.brand_of(chat).is_template():
        return "No business profile yet: ask about the business first (business_set)."
    problem = act.spending_problem(chat, SEARCH_USD + PLAN_USD)
    if problem:
        return problem

    def work(notify: Callable[[str], None]) -> list[dict[str, Any]]:
        notify("Finding what's working in your niche...")
        queries = state(chat).get("queries") or _plan(chat).queries
        found = _search_safely(chat, queries)
        save(chat, niche=found, queries=queries)
        return found

    def done(found: list[dict[str, Any]]) -> None:
        if found:
            _send_niche(chat, found[: get_settings().imessage.niche_show])
            _send(chat, "Want a video like one of these? Tell me which.")
        else:
            _send(chat, "I couldn't find popular videos for this niche right now. Try again later.")

    place = QUEUE.submit(chat, "finding what's working in your niche", work, done)
    return act._queued(place, f"searching TikTok for their niche (about ${SEARCH_USD:.2f})")


# ------------------------------------------------------------------ the work

class SetupPlan(BaseModel):
    scene: str = Field(description="One vertical video frame that shows this business at its best: who is in it, "
                                   "where, doing what. One sentence. No text, letters or logos in the picture.")
    queries: list[str] = Field(description="4 TikTok hashtags, without #, for this business's exact topic: what its "
                                           "customers search for, in their language (plus English ones if common). "
                                           "Never broad ones like startuplife, developers, coding, tech, business, "
                                           "entrepreneur, motivation, fyp, viral. Examples: a study-abroad agency -> "
                                           "studyabroad, учебазаграницей; an API for AI agents -> aiagents, "
                                           "aiautomation")


def _plan(chat: Chat) -> SetupPlan:
    brand = act.brand_of(chat)
    profile = brand.model_dump_json(include={"name", "one_liner", "product", "audience", "content_angles",
                                             "language", "characters"})
    try:
        return llm.structured(system="You plan short vertical videos (TikTok, Reels) for small businesses.",
                              content=f"Business profile:\n{profile}",
                              output_model=SetupPlan, effort="low", max_tokens=2000, purpose="imessage setup plan",
                              model=get_settings().imessage.chat_model)
    except Exception as e:  # noqa: BLE001  a plain fallback keeps the setup going
        log.warning("setup plan failed (%s)", type(e).__name__)
        about = brand.one_liner or brand.product or brand.name
        return SetupPlan(scene=f"A happy customer of {brand.name} in an everyday moment: {about}",
                         queries=[w for w in [brand.content_angles[0] if brand.content_angles else "", brand.name] if w])


def _provider() -> Any:
    from middleman.generate.video import get_provider

    s = get_settings()
    return get_provider(s.generation.video_provider, s)


def _picture(chat: Chat, prompt: str, style_key: str, out: Path, key: str, generation_id: int | None = None) -> Path:
    s = get_settings()
    vs = s.generation.style(style_key)
    brand = act.brand_of(chat)
    people, sheets = brand.characters, []
    if vs and vs.cast:  # the look's fixed creators: the ones the scene names, else all of them
        members = pipeline.cast_in(prompt, vs) or vs.cast
        people, sheets = pipeline.cast_people(members), [c.sheet_path() for c in members]
    full = pipeline.scene_image_prompt(prompt, (vs.prompt if vs else "") or brand.visual_style, people)
    if vs and vs.max_prompt_chars:
        full = full[: vs.max_prompt_chars]
    provider = _provider()
    path, usd = provider.picture(full, out, image_endpoint=vs.image_endpoint if vs else None,
                                 image_args=dict(vs.image_args) if vs and vs.image_endpoint else None, key=key,
                                 reference_images=sheets)
    costs.record(provider.name, usd, "imessage setup picture", generation_id, project_id=chat.project_id)
    return path


def _make_looks(chat: Chat, scene: str) -> list[tuple[str, str, Path]]:
    s = get_settings()
    keys = [k for k in s.imessage.setup_looks if s.generation.style(k)]
    out_dir = data_dir() / "setup" / chat.key
    stamp = int(time.time())

    def one(i_key: tuple[int, str]) -> tuple[str, str, Path] | None:
        i, key = i_key
        try:
            path = _picture(chat, scene, key, out_dir / f"look_{i:02d}", f"look-{chat.key}-{stamp}-{i}")
        except Exception as e:  # noqa: BLE001  one refused picture must not sink the step
            log.warning("sample look %s failed (%s)", key, type(e).__name__)
            return None
        vs = s.generation.style(key)
        return key, vs.label if vs else key, path

    with ThreadPoolExecutor(max_workers=3) as pool:
        return [r for r in pool.map(one, enumerate(keys, 1)) if r]


def _pick(choice: str, looks: list[str]) -> str | None:
    text = str(choice).strip().lower()
    digits = "".join(c for c in text if c.isdigit())
    if digits and 1 <= int(digits) <= len(looks):
        return looks[int(digits) - 1]
    words = {"ugc": ("ugc", "real", "phone", "selfie"), "pixel": ("pixel", "retro", "game", "8-bit", "16-bit"),
             "cartoon3d": ("cartoon", "3d", "pixar", "animated"), "lowpoly": ("low", "poly"),
             "realistic": ("realistic", "photo")}
    for key in looks:
        if key in text or any(w in text for w in words.get(key, ())):
            return key
    return None


class NichePick(BaseModel):
    number: int = Field(description="The video's number in the list")
    why: str = Field(description="What this business can learn from it (hook, format, topic), under 12 words")


class NichePicks(BaseModel):
    picks: list[NichePick] = Field(description="Up to 5 videos clearly about this business's topic or its customers' "
                                               "problem, best example first. Leave out off-topic ones (games, "
                                               "lifestyle, other industries), however popular. Empty if none fit.")


def _search_safely(chat: Chat, queries: list[str]) -> list[dict[str, Any]]:
    """The niche's top videos that really fit the business: a hashtag search, then the chat model drops the
    off-topic ones (popular hashtags also carry unrelated viral videos) and says what each good one does well."""
    from middleman.ingest import tiktok

    im = get_settings().imessage
    try:
        posts = tiktok.search_videos(queries[: im.niche_queries], im.niche_results_per_query)
    except Exception as e:  # noqa: BLE001  the setup goes on without the niche list
        log.warning("niche search failed (%s)", type(e).__name__)
        return []
    found = [{"url": p.url, "handle": p.handle, "views": p.views, "likes": p.likes,
              "caption": " ".join((p.caption or "").split())[:300], "cover": p.cover_url}
             for p in posts if (p.caption or "").strip()][:30]
    return _fitting(chat, found)


def _fitting(chat: Chat, found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not found:
        return []
    brand = act.brand_of(chat)
    profile = brand.model_dump_json(include={"name", "one_liner", "product", "audience", "pains"})
    listing = "\n".join(f"{i}. {n['views']:,} views · @{n['handle']}: {n['caption'][:200]}"
                         for i, n in enumerate(found, 1))
    try:
        res = llm.structured(system="You pick example videos for a business's short-video marketing.",
                             content=f"The business:\n{profile}\n\nTikTok videos found for its niche:\n{listing}",
                             output_model=NichePicks, effort="low", max_tokens=3000, purpose="imessage niche check",
                             model=get_settings().imessage.chat_model)
    except Exception as e:  # noqa: BLE001  better no list than an off-topic one
        log.warning("niche check failed (%s)", type(e).__name__)
        return []
    out, used = [], set()
    for pick in res.picks:
        if 1 <= pick.number <= len(found) and pick.number not in used:
            used.add(pick.number)
            out.append({**found[pick.number - 1], "why": " ".join(pick.why.split())[:120]})
    return out[:5]


def _short(n: int) -> str:
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.1f}K" if n >= 1e3 else str(n)


def _line(n: dict[str, Any]) -> str:
    about = n.get("why") or (n.get("caption") or "")[:100]
    return (f"**▶ {_short(int(n.get('views') or 0))} views** · @{n.get('handle', '')}\n{about}\n{n.get('url', '')}")


def _cover(url: str | None, out: Path) -> Path | None:
    """The video's cover picture as a JPEG (Linq takes JPEG and PNG), or None."""
    if not url:
        return None
    try:
        from PIL import Image

        r = httpx.get(url, timeout=20, follow_redirects=True)
        r.raise_for_status()
        if len(r.content) > 8_000_000:
            return None
        out.parent.mkdir(parents=True, exist_ok=True)
        Image.open(io.BytesIO(r.content)).convert("RGB").save(out, "JPEG", quality=88)
        return out
    except Exception as e:  # noqa: BLE001  the link alone still works
        log.info("niche cover not used (%s)", type(e).__name__)
        return None


def _send_niche(chat: Chat, niche: list[dict[str, Any]]) -> None:
    _send(chat, "📈 **What's working in your niche** right now 👇")
    folder = data_dir() / "setup" / chat.key
    for i, n in enumerate(niche, 1):
        cover = _cover(n.get("cover"), folder / f"niche_{i:02d}.jpg")
        if cover:
            outbox.file(chat.linq_chat_id, cover, _line(n))
        else:
            _send(chat, _line(n))


def _idea(chat: Chat, niche: list[dict[str, Any]]) -> str:
    """What the first video is about: the best fitting top video in their niche, else their main benefit."""
    if niche:
        n = niche[0]
        return (f"Make our video in the style of this top-performing TikTok in our niche "
                f"({int(n.get('views') or 0):,} views): \"{n.get('caption', '')}\". What works in it: "
                f"{n.get('why', 'the hook and the format')}. Keep that, but make it about our business and offer. "
                "Don't copy it.")
    brand = act.brand_of(chat)
    angles = brand.content_angles or brand.pains or ["who it's for and the main benefit"]
    return f"Video idea: {angles[0]}."
