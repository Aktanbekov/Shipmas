"""Idea engine: what to make next, so nobody has to think of topics.

Ideas come from four places:
- competitor hits: the viewer question behind each over-performing competitor video (never the video itself);
- their comments: questions viewers ask under those videos;
- the inbox: questions real students sent you (forwarded to the bot);
- series: a recurring format with one episode per week ("What would it cost to study in {episode}?").

Each idea gets a score from demand (proof that people want it), fit (it brings the people the brand serves) and
its source; the weekly plan (autopilot.py) takes the best ones. One Claude call turns a batch of competitor hits
into ideas (about $0.05 for 30 videos with Sonnet); competitor names and contacts are redacted before Claude sees
anything, and ideas that repeat an existing one are merged into it.
"""

from __future__ import annotations

import difflib
import json
import logging
import math
import re
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, Field
from sqlmodel import col, select

from middleman import guard, llm
from middleman import projects as prj
from middleman.db import get_state, session, set_state
from middleman.generate import marketing
from middleman.models import Generation, Idea, Post, PostAnalysis, ProjectAccount, Series, utcnow

log = logging.getLogger(__name__)

Notify = Callable[[str], None]

WINNER_TIERS = ("outlier", "resonant", "strong")  # viral, hidden gem, above average
MAX_POSTS_PER_BATCH = 30
SOURCE_BONUS = {"inbox": 1.0, "imessage": 0.9, "series": 0.8, "comment": 0.6, "competitor": 0.5}
NEEDS_FACTS_PENALTY = 0.15


# ---------------------------------------------------------------- scoring


def demand_from_post(outlier: float | None, engagement: float | None) -> float:
    """0-1 from how much a video beat its account's usual: 10x views -> 1.0 reach, 4x engagement -> 1.0."""
    reach = min(1.0, math.log(max(outlier or 1.0, 1.0)) / math.log(10))
    love = min(1.0, math.log(max(engagement or 1.0, 1.0)) / math.log(4))
    return round(0.65 * reach + 0.35 * love, 3)


def score(demand: float, fit: float, source: str, needs_facts: list[str] | None = None) -> float:
    s = 0.45 * demand + 0.45 * fit + 0.10 * SOURCE_BONUS.get(source, 0.5)
    if needs_facts:
        s -= NEEDS_FACTS_PENALTY
    return round(max(0.0, s), 3)


def _norm(text: str) -> str:
    return re.sub(r"[^\w ]+", "", (text or "").lower()).strip()


def is_duplicate(question: str, existing: list[str], threshold: float = 0.82) -> bool:
    q = _norm(question)
    return bool(q) and any(difflib.SequenceMatcher(None, q, _norm(e)).ratio() >= threshold for e in existing if e)


# ---------------------------------------------------------------- Claude: hits -> ideas


class MinedIdea(BaseModel):
    source: int = Field(description="Number of the competitor video this came from, or 0 for a student question")
    from_comments: bool = Field(False, description="True if the idea is a question viewers asked in the comments")
    title: str = Field(description="Short working title in English, max ~8 words")
    question: str = Field(description="The viewer's question the video answers, in their words (English)")
    angle: str = Field(description="How THIS brand answers it: what the video says or shows, 1-2 sentences. "
                                   "Original, not a copy of the competitor video")
    format_name: str = Field("", description="Exact name of a playbook format that fits, or empty")
    fit: int = Field(description="0-10: would this bring the people the brand serves (likely customers), not just "
                                 "views? 10 = exactly the brand's customer with the problem the brand solves")
    why: str = Field(description="One short sentence: why it fits this brand")
    needs_facts: list[str] = Field(default_factory=list, description="Facts the video would need that the brand "
                                   "profile does not give (prices, dates, numbers); empty if none")
    same_as: int = Field(0, description="Id of an existing idea this repeats, or 0")


class MinedIdeas(BaseModel):
    ideas: list[MinedIdea]


SYSTEM = """You plan short videos (Reels / TikToks) for one brand. You get competitor videos that did much better
than their account's usual (with their numbers), questions viewers asked under them, and questions real people
sent the brand. Turn them into video ideas for THIS brand.

- An idea is the viewer's question or need behind a video, not the video. Never copy a competitor's wording,
  story, offer or event, and never mention another company, person, event, handle, link or promo code.
- Skip what doesn't fit the brand: news about a competitor's own event, a giveaway, a meme with no question
  behind it, a service the brand doesn't offer. A few strong ideas beat many weak ones; it's fine to return none
  for a video.
- A viewer question in the comments that many people would share is an idea of its own (from_comments = true).
- Fit means the video would bring the brand's customers (people who could become clients), not just views.
- Don't repeat an existing idea or a video already made: if an idea is the same as an existing one, return it
  with same_as = that id so its evidence is added.
- The brand may state only the facts in its profile. If the idea needs other facts (costs, deadlines,
  statistics), list them in needs_facts.
- Write titles, questions and angles in English (the script is translated later).

General marketing rules for every brand, to judge and shape the ideas:

""" + marketing.PLAN


def _brand_block(project_id: int) -> dict[str, Any]:
    b = prj.get_brand(project_id)
    return {k: v for k, v in b.model_dump().items()
            if k in ("name", "one_liner", "product", "audience", "pains", "value_props", "proof_points",
                     "content_angles", "dont") and v}


def _clean_comments(comments: list[dict[str, Any]], n: int = 5) -> list[str]:
    out = []
    for c in sorted(comments or [], key=lambda c: -(c.get("likes") or 0)):
        text = (c.get("text") or "").strip()
        if len(re.sub(r"[\W\d_]+", "", text)) >= 8:  # drop "+", emoji-only and very short replies
            out.append(text[:200])
        if len(out) >= n:
            break
    return out


def project_posts(project_id: int) -> list[Post]:
    with session() as s:
        ids = [pa.account_id for pa in s.exec(select(ProjectAccount).where(ProjectAccount.project_id == project_id))]
        if not ids:
            return []
        return list(s.exec(select(Post).where(col(Post.account_id).in_(ids))))


def _mined_key(project_id: int) -> str:
    return f"ideas.mined.{project_id}"


def unmined_hits(project_id: int, limit: int = MAX_POSTS_PER_BATCH) -> list[Post]:
    """The project's best competitor videos not turned into ideas yet, best first."""
    done = set(get_state(_mined_key(project_id)) or [])
    posts = [p for p in project_posts(project_id) if p.tier in WINNER_TIERS and p.id not in done]
    return sorted(posts, key=lambda p: -(p.rank_score if p.rank_score is not None else -1e9))[:limit]


def _video_entry(n: int, post: Post, terms: list[str]) -> dict[str, Any]:
    with session() as s:
        a = s.get(PostAnalysis, post.id)
    vision = (a.vision if a else {}) or {}
    comments = _clean_comments((a.top_comments if a and a.top_comments else None) or post.comments_sample)
    entry = {
        "video": n,
        "result": {"outlier": "viral", "resonant": "hidden gem", "strong": "above average"}.get(post.tier or "", ""),
        "views_vs_usual": round(post.outlier_score or 0, 1),
        "engagement_vs_usual": round(post.engagement_score or 0, 1),
        "caption": (post.caption or "")[:300],
        "topic": vision.get("topic", ""),
        "hook": vision.get("hook_description", ""),
        "transcript": ((a.transcript if a else "") or "")[:700],
        "viewer_comments": comments,
    }
    return guard.redact_deep({k: v for k, v in entry.items() if v not in ("", [], None)}, terms)


def existing_ideas(project_id: int, n: int = 150) -> list[Idea]:
    with session() as s:
        return list(s.exec(select(Idea).where(Idea.project_id == project_id).order_by(col(Idea.id).desc()).limit(n)))


def made_titles(project_id: int, n: int = 40) -> list[str]:
    with session() as s:
        gens = s.exec(select(Generation).where(Generation.project_id == project_id)
                      .order_by(col(Generation.id).desc()).limit(n))
        return [t for g in gens if (t := (g.script or {}).get("title"))]


def _ask(project_id: int, videos: list[dict[str, Any]], questions: list[str]) -> MinedIdeas:
    from middleman.pipeline import latest_playbook

    book = latest_playbook(project_id)
    formats = [{"name": f.get("name"), "when_to_use": f.get("when_to_use")}
               for f in ((book.content.get("formats") if book else None) or []) if isinstance(f, dict)]
    known = [{"id": i.id, "title": i.title, "question": i.question} for i in existing_ideas(project_id)]
    payload = {
        "brand": _brand_block(project_id),
        "playbook_formats": formats,
        "existing_ideas": known,
        "videos_already_made": made_titles(project_id),
        "competitor_videos": videos,
        "questions_people_sent_us": questions,
    }
    return llm.structured(system=SYSTEM, content=json.dumps(payload, ensure_ascii=False), output_model=MinedIdeas,
                          effort="medium", max_tokens=12000, purpose="video ideas")


def _save(project_id: int, mined: list[MinedIdea], posts: dict[int, Post], *, inbox: bool = False) -> list[Idea]:
    """Store new ideas; one that repeats an existing idea raises that idea's demand instead."""
    terms = _terms(project_id)
    saved: list[Idea] = []
    with session() as s:
        known = {i.id: i for i in s.exec(select(Idea).where(Idea.project_id == project_id))}
        questions = [i.question or i.title for i in known.values()]
        for mi in mined:
            post = posts.get(mi.source)
            if inbox:
                source, demand = "inbox", 0.7
            else:
                demand = demand_from_post(post.outlier_score, post.engagement_score) if post else 0.4
                source = "comment" if mi.from_comments else "competitor"
                if mi.from_comments:
                    demand = round(0.5 * demand + 0.2, 3)
            fit = max(0, min(10, mi.fit)) / 10
            dup = known.get(mi.same_as) if mi.same_as else None
            if dup is None and is_duplicate(mi.question or mi.title, questions):
                dup = next((i for i in known.values() if is_duplicate(mi.question or mi.title, [i.question or i.title])), None)
            if dup is not None:  # same topic seen again: more evidence of demand
                if demand > dup.demand:
                    dup.demand = demand
                    dup.score = score(dup.demand, dup.fit, dup.source, dup.needs_facts)
                    s.add(dup)
                continue
            idea = Idea(project_id=project_id, source=source, source_post_id=post.id if post else None,
                        title=guard.redact(mi.title, terms)[:200], question=guard.redact(mi.question, terms)[:400],
                        angle=guard.redact(mi.angle, terms)[:600], format_name=mi.format_name or None,
                        needs_facts=mi.needs_facts[:5], demand=demand, fit=fit,
                        score=score(demand, fit, source, mi.needs_facts), note=guard.redact(mi.why, terms)[:300])
            s.add(idea)
            s.flush()
            known[idea.id] = idea  # type: ignore[index]
            questions.append(idea.question or idea.title)
            saved.append(idea)
        s.commit()
        for i in saved:
            s.refresh(i)
    return saved


def _terms(project_id: int) -> list[str]:
    from middleman.pipeline import project_competitor_terms

    return project_competitor_terms(project_id)


def mine(project_id: int | None = None, notify: Notify = log.info, *, limit: int = MAX_POSTS_PER_BATCH) -> list[Idea]:
    """Turn the project's competitor hits that were not used yet into ideas. One Claude call per batch."""
    pid = prj.resolve(project_id)
    hits = unmined_hits(pid, limit)
    if not hits:
        notify("No new competitor hits to turn into ideas.")
        return []
    notify(f"Finding video ideas in {len(hits)} competitor hits...")
    terms = _terms(pid)
    posts = {n: p for n, p in enumerate(hits, start=1)}
    answer = _ask(pid, [_video_entry(n, p, terms) for n, p in posts.items()], [])
    saved = _save(pid, answer.ideas, posts)
    set_state(_mined_key(pid), sorted(set(get_state(_mined_key(pid)) or []) | {p.id for p in hits}))
    notify(f"{len(saved)} new ideas ({len(answer.ideas) - len(saved)} repeated ones merged).")
    return saved


def add_question(text: str, project_id: int | None = None) -> list[Idea]:
    """A question a real student or parent asked (forwarded from DMs). It is shaped into an idea and ranked high:
    a question people actually asked is the best evidence of demand."""
    pid = prj.resolve(project_id)
    text = text.strip()
    if len(text) < 5:
        raise ValueError("the question is too short")
    answer = _ask(pid, [], [text[:1500]])
    if not answer.ideas:  # Claude found it off-topic; keep it anyway, the person asked it
        answer.ideas = [MinedIdea(source=0, title=text[:60], question=text[:400], angle="", fit=6,
                                  why="asked by a real person")]
    return _save(pid, answer.ideas, {}, inbox=True)


# ---------------------------------------------------------------- series


def add_series(text: str, project_id: int | None = None) -> Series:
    """From a message: line 1 the episode title with ___ (or {episode}) where the episode goes, line 2 the
    episodes separated by commas, the rest notes every episode follows."""
    pid = prj.resolve(project_id)
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    if len(lines) < 2:
        raise ValueError("send the title on line 1 and the episodes on line 2")
    template = re.sub(r"_{2,}|\.{3,}|…", "{episode}", lines[0])
    if "{episode}" not in template:
        raise ValueError("put ___ in the title where each episode's name goes")
    episodes = [e.strip() for e in re.split(r"[,;]", lines[1]) if e.strip()]
    if not episodes:
        raise ValueError("list the episodes on line 2, separated by commas")
    notes = "\n".join(lines[2:])
    notes = re.sub(r"^notes?:\s*", "", notes, flags=re.IGNORECASE)
    with session() as s:
        series = Series(project_id=pid, name=template.replace("{episode}", "___"), template=template,
                        episodes=episodes, notes=notes)
        s.add(series)
        s.commit()
        s.refresh(series)
        return series


def list_series(project_id: int | None = None) -> list[Series]:
    pid = prj.resolve(project_id)
    with session() as s:
        return list(s.exec(select(Series).where(Series.project_id == pid).order_by(Series.id)))


def set_series_active(series_id: int, active: bool) -> None:
    with session() as s:
        series = s.get(Series, series_id)
        if series:
            series.active = active
            s.commit()


def remove_series(series_id: int) -> None:
    with session() as s:
        series = s.get(Series, series_id)
        if series:
            for idea in s.exec(select(Idea).where(Idea.series_id == series_id, Idea.status == "new")):
                idea.status = "skipped"
            series.active = False
            series.episodes = []
            s.commit()


def next_episode(series_id: int) -> Idea | None:
    """The series' next episode as an idea (an unused one if it exists), or None when no episodes are left."""
    with session() as s:
        series = s.get(Series, series_id)
        if series is None or not series.active:
            return None
        waiting = s.exec(select(Idea).where(Idea.series_id == series_id, Idea.status == "new")).first()
        if waiting:
            return waiting
        if not series.episodes:
            return None
        ep, rest = series.episodes[0], list(series.episodes[1:])
        series.episodes, series.done = rest, [*series.done, ep]
        title = series.template.replace("{episode}", ep)
        idea = Idea(project_id=series.project_id, source="series", series_id=series.id, episode=ep, title=title,
                    question=title, angle=series.notes, demand=0.6, fit=0.85,
                    score=score(0.6, 0.85, "series"), note=f"episode of the series “{series.name}”")
        s.add(idea)
        s.commit()
        s.refresh(idea)
        return idea


# ---------------------------------------------------------------- list, skip, brief


def top_ideas(project_id: int | None = None, n: int = 10, *, status: str = "new") -> list[Idea]:
    pid = prj.resolve(project_id)
    with session() as s:
        return list(s.exec(select(Idea).where(Idea.project_id == pid, Idea.status == status)
                           .order_by(col(Idea.score).desc(), col(Idea.id)).limit(n)))


def get_idea(idea_id: int) -> Idea | None:
    with session() as s:
        return s.get(Idea, idea_id)


def set_status(idea_id: int, status: str) -> None:
    with session() as s:
        idea = s.get(Idea, idea_id)
        if idea:
            idea.status = status
            if status in ("planned", "made"):
                idea.used_at = utcnow()
            s.commit()


def brief(idea: Idea) -> str:
    """What the script writer gets for this idea."""
    parts = [f"Title: {idea.title}"]
    if idea.question and idea.question != idea.title:
        parts.append(f"Viewer question to answer: {idea.question}")
    if idea.series_id:
        with session() as s:
            series = s.get(Series, idea.series_id)
        parts.append(f"This is one episode of a recurring series (“{series.name if series else ''}”), episode: "
                     f"{idea.episode}. Keep the series' fixed structure so episodes feel the same; only the "
                     "episode's content changes. Say the series name in the hook or on the cover.")
        if series and series.notes:
            parts.append(f"Series notes (structure, and facts you may state):\n{series.notes}")
    elif idea.angle:
        parts.append(f"Angle for this brand: {idea.angle}")
    if idea.source == "inbox":
        parts.append("A real student or parent asked this; answer them directly, as in a reply.")
    if idea.needs_facts and not idea.series_id:
        parts.append("Facts the brand has not given (do not state numbers for these; speak generally or invite "
                     "people to ask in a consultation): " + "; ".join(idea.needs_facts))
    return "\n".join(parts)
