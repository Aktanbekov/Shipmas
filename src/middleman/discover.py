"""Find competitors automatically.

1. Claude writes search terms a competitor would have in its name or bio (the brand's languages and region).
2. One Instagram account search (Apify, ~$0.0027 per account found) returns names, bios and follower counts.
3. Claude judges every account found: does it sell the same thing to the same people in the same region?
   Universities, media, students' personal pages and giant global brands are not competitors.
4. The best few get a quick activity check (their newest 12 reels, ~$0.03 each): posting lately, and how many
   views they usually get.
5. Clear competitors are added (up to `discovery.max_new_per_run`); the others are kept as suggestions to add with
   one tap. Accounts once judged, added, removed or dismissed are not suggested again.

A whole search costs about $0.3-0.5.
"""

from __future__ import annotations

import json
import logging
import statistics
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from pydantic import BaseModel, Field

from middleman import llm
from middleman import projects as prj
from middleman.config import get_settings
from middleman.db import get_state, set_state
from middleman.models import utcnow

log = logging.getLogger(__name__)

Notify = Callable[[str], None]
SEARCH_ACTOR = "apify/instagram-search-scraper"


class SearchTerms(BaseModel):
    terms: list[str] = Field(description="4-8 search terms, as people in the region would type them")


class Verdict(BaseModel):
    username: str
    score: int = Field(description="0-10: 10 = sells the same service to the same people in the same region")
    kind: str = Field(description="agency | consultant | university | school | media | student | other")
    reason: str = Field(description="One short sentence")


class Verdicts(BaseModel):
    verdicts: list[Verdict]


TERMS_SYSTEM = """You find a brand's competitors on Instagram. Write search terms that a competitor's account would
have in its name or bio: what they offer, in the languages and region of the brand's audience (e.g. Russian,
Kyrgyz and English; add the city or country when the business is local). Short, the way people type in search
("поступление в США", "учеба за границей Бишкек"). No hashtags, no brand names."""

JUDGE_SYSTEM = """You decide which Instagram accounts are competitors of a brand: accounts that sell the same kind of
service to the same audience in the same region, and post videos that audience watches. Score each account 0-10.
- 9-10: same service, same audience, same country or region.
- 6-8: same service with a different focus (other countries, older audience) or an individual consultant.
- 0-5: universities, schools, exam centers, media, bloggers, students' personal pages, the brand itself,
  giant global companies, other industries.
Judge only from the name, bio, link and size given."""


# ---------------------------------------------------------------- state


def _key(project_id: int) -> str:
    return f"discovery.{project_id}"


def state(project_id: int) -> dict[str, Any]:
    return get_state(_key(project_id)) or {"at": None, "candidates": []}


def _save(project_id: int, data: dict[str, Any]) -> None:
    set_state(_key(project_id), data)


def suggestions(project_id: int | None = None) -> list[dict[str, Any]]:
    pid = prj.resolve(project_id)
    return [c for c in state(pid)["candidates"] if c.get("status") == "suggested"]


def set_candidate(project_id: int, username: str, status: str) -> dict[str, Any] | None:
    data = state(project_id)
    hit = None
    for c in data["candidates"]:
        if c["username"] == username:
            c["status"] = status
            hit = c
    _save(project_id, data)
    return hit


def mark_shown(project_id: int, usernames: list[str]) -> None:
    data = state(project_id)
    for c in data["candidates"]:
        if c["username"] in usernames:
            c["shown"] = True
    _save(project_id, data)


def mark_tried(project_id: int) -> None:
    data = state(project_id)
    data["at"] = utcnow().isoformat()
    _save(project_id, data)


def forget(project_id: int, username: str) -> None:
    """A competitor the user removed is never suggested again."""
    data = state(project_id)
    user = username.lstrip("@").lower()
    if not any(c["username"] == user for c in data["candidates"]):
        data["candidates"].append({"username": user, "status": "removed"})
    else:
        for c in data["candidates"]:
            if c["username"] == user:
                c["status"] = "removed"
    _save(project_id, data)


def due(project_id: int, now: Any = None) -> bool:
    """Discovery runs inside the weekly autopilot when it's on, every `every_days`, while the project has fewer
    than `max_competitors`."""
    from middleman import pipeline

    cfg = get_settings().discovery
    if not cfg.enabled or len(pipeline.list_accounts(project_id)) >= cfg.max_competitors:
        return False
    at = state(project_id).get("at")
    if not at:
        return True
    from datetime import datetime

    return (now or utcnow()) - datetime.fromisoformat(at) >= timedelta(days=cfg.every_days)


# ---------------------------------------------------------------- steps


def _brand(project_id: int) -> dict[str, Any]:
    b = prj.get_brand(project_id)
    return {k: v for k, v in b.model_dump().items()
            if k in ("name", "one_liner", "product", "audience", "language", "website", "own_handles") and v}


def search_terms(project_id: int, known: list[str]) -> list[str]:
    payload = {"brand": _brand(project_id), "competitors_already_known": known}
    out = llm.structured(system=TERMS_SYSTEM, content=json.dumps(payload, ensure_ascii=False), output_model=SearchTerms,
                         effort="low", max_tokens=2000, purpose="competitor search terms")
    return [t.strip() for t in out.terms if t.strip()][: get_settings().discovery.search_terms]


def search_accounts(terms: list[str]) -> list[dict[str, Any]]:
    """Instagram accounts matching the terms: username, name, bio, link, followers (one Apify run)."""
    from middleman.ingest.apify import run_actor

    cfg = get_settings().discovery
    items = run_actor(SEARCH_ACTOR, {"search": ", ".join(t.replace(",", " ") for t in terms), "searchType": "user",
                                     "searchLimit": cfg.results_per_term},
                      max_items=cfg.results_per_term * len(terms), purpose="competitor search")
    out: dict[str, dict[str, Any]] = {}
    for it in items:
        user = str(it.get("username") or "").strip().lower()
        if not user or it.get("private"):
            continue
        out.setdefault(user, {
            "username": user, "name": str(it.get("fullName") or "")[:120], "bio": str(it.get("biography") or "")[:400],
            "link": str(it.get("externalUrl") or "")[:120], "followers": int(it.get("followersCount") or 0),
            "business": bool(it.get("isBusinessAccount")), "category": it.get("businessCategoryName"),
            "found_by": it.get("searchTerm"),
        })
    return list(out.values())


def judge(project_id: int, accounts: list[dict[str, Any]]) -> dict[str, Verdict]:
    if not accounts:
        return {}
    payload = {"brand": _brand(project_id),
               "accounts": [{k: a[k] for k in ("username", "name", "bio", "link", "followers")} for a in accounts]}
    out = llm.structured(system=JUDGE_SYSTEM, content=json.dumps(payload, ensure_ascii=False), output_model=Verdicts,
                         effort="low", max_tokens=8000, purpose="competitor judging")
    return {v.username.strip().lstrip("@").lower(): v for v in out.verdicts}


def activity(username: str) -> dict[str, Any]:
    """Newest reels: are they posting lately, and how many views do they usually get."""
    from middleman.ingest import instagram

    cfg = get_settings().discovery
    posts = instagram.scrape_profile(username, cfg.probe_posts)
    dates = [p.posted_at for p in posts if p.posted_at]
    views = [p.views for p in posts if p.views]
    days = (utcnow() - max(dates)).days if dates else None
    return {"reels": len(posts), "days_since_post": days, "median_views": int(statistics.median(views)) if views else 0}


def discover(project_id: int | None = None, notify: Notify = log.info, *, auto_add: int | None = None
             ) -> list[dict[str, Any]]:
    """Search, judge, check and add. Returns the candidates of this run (status added | suggested | rejected).
    auto_add: how many clear competitors to add (default discovery.max_new_per_run; 0 = only suggest)."""
    from middleman import pipeline

    cfg = get_settings().discovery
    pid = prj.resolve(project_id)
    data = state(pid)
    current = {a.handle.lower() for a in pipeline.list_accounts(pid)}
    brand = prj.get_brand(pid)
    # judged likely last time but not checked yet (only max_probed are checked per run): checked first this time
    waiting = [c for c in data["candidates"] if c.get("status") == "later" and c["username"] not in current]
    data["candidates"] = [c for c in data["candidates"] if c.get("status") != "later"]
    seen = ({c["username"] for c in data["candidates"]} | {c["username"] for c in waiting} | current
            | {h.lstrip("@").lower() for h in brand.own_handles})

    notify("Looking for competitors on Instagram...")
    terms = search_terms(pid, sorted(current))
    notify("Searching (this takes about 10 minutes): " + "; ".join(terms))
    found = [a for a in search_accounts(terms) if a["username"] not in seen and a["followers"] >= cfg.min_followers]
    found = sorted(found, key=lambda a: -a["followers"])[: cfg.max_judged]
    notify(f"{len(found)} new accounts found; judging which are real competitors...")
    verdicts = judge(pid, found) if found else {}

    run: list[dict[str, Any]] = []
    for a in found:
        v = verdicts.get(a["username"])
        a.update(score=v.score if v else 0, kind=v.kind if v else "?", reason=v.reason if v else "not judged",
                 status="rejected")
        run.append(a)
    for a in waiting:
        a["status"] = "rejected"
    run = waiting + run
    likely = sorted([a for a in run if a["score"] >= cfg.min_score], key=lambda a: (-a["score"], -a["followers"]))
    probed = likely[: cfg.max_probed]
    for a in likely[cfg.max_probed:]:
        a["status"] = "later"
    if probed:
        notify(f"Checking whether {len(probed)} likely competitors post reels lately...")

    def check(a: dict[str, Any]) -> dict[str, Any]:
        try:
            return activity(a["username"])
        except Exception as e:  # noqa: BLE001  one failing profile must not stop the search
            log.warning("activity check of @%s failed: %s", a["username"], e)
            return {"reels": 0, "days_since_post": None, "median_views": 0}

    with ThreadPoolExecutor(max_workers=3) as pool:
        for a, act in zip(probed, pool.map(check, probed)):
            a.update(act)
    for a in probed:
        active = a["reels"] > 0 and a["days_since_post"] is not None and a["days_since_post"] <= cfg.active_within_days
        a["status"] = "suggested" if active else "rejected"
        if not active:
            a["reason"] += " (no recent reels)"

    n_add = cfg.max_new_per_run if auto_add is None else auto_add
    room = max(0, cfg.max_competitors - len(current))
    ranked = sorted([a for a in run if a["status"] == "suggested"],
                    key=lambda a: (-a["score"], -(a.get("median_views") or 0)))
    for a in ranked[: min(n_add, room)]:
        if a["score"] >= cfg.auto_add_score:
            pipeline.add_account("instagram", a["username"], pid)
            a["status"] = "added"

    data["candidates"] = data["candidates"] + run
    data["at"] = utcnow().isoformat()
    _save(pid, data)
    added = [a for a in run if a["status"] == "added"]
    sugg = [a for a in run if a["status"] == "suggested"]
    notify(f"Added {len(added)} competitor(s)" + (": " + ", ".join("@" + a["username"] for a in added) if added else "")
           + f"; {len(sugg)} more to look at.")
    return run
