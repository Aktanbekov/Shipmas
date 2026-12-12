"""Orchestration: ingest -> score -> analyze -> playbook -> generate.

Every stage is idempotent: posts already analyzed are skipped, a failed stage can be
re-run without redoing earlier ones. `notify` receives short progress messages
(the Telegram bot forwards them; the CLI prints them).
"""

from __future__ import annotations

import json
import logging
import math
import re
import shutil
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlmodel import col, select

from middleman import costs, guard, photos
from middleman import projects as prj
from middleman.analyze import compare as cmp
from middleman.analyze import metrics, playbook as pb
from middleman.config import Brand, Settings, data_dir, get_settings
from middleman.db import session
from middleman.models import Account, Generation, Playbook, Post, PostAnalysis, ProjectAccount, utcnow

log = logging.getLogger(__name__)

Notify = Callable[[str], None]
"""Progress callback. It may raise `Cancelled` to stop the job at the next step boundary."""


class Cancelled(Exception):
    """Raised from a Notify callback when the user asked to stop the running job."""


def _log_notify(msg: str) -> None:
    log.info(msg)


# =================================================================== accounts


def list_accounts(project_id: int | None = None) -> list[Account]:
    """Competitor accounts of a project (the active one by default)."""
    pid = prj.resolve(project_id)
    with session() as s:
        q = (select(Account).join(ProjectAccount, ProjectAccount.account_id == Account.id)
             .where(ProjectAccount.project_id == pid))
        return list(s.exec(q.order_by(Account.platform, Account.handle)))


def add_account(platform: str, handle: str, project_id: int | None = None) -> Account:
    """Add a competitor to a project. Accounts are shared, so one already scraped for another project is reused."""
    platform = platform.lower().strip()
    handle = handle.strip().lstrip("@")
    if platform not in {"tiktok", "instagram"}:
        raise ValueError("platform must be tiktok or instagram")
    if not handle:
        raise ValueError("handle is empty")
    pid = prj.resolve(project_id)
    with session() as s:
        acc = s.exec(select(Account).where(Account.platform == platform, Account.handle == handle)).first()
        if acc:
            acc.active = True
        else:
            acc = Account(platform=platform, handle=handle)
            s.add(acc)
        s.flush()
        if s.get(ProjectAccount, (pid, acc.id)) is None:
            s.add(ProjectAccount(project_id=pid, account_id=acc.id))  # type: ignore[arg-type]
        s.commit()
        s.refresh(acc)
        return acc


def remove_account(platform: str, handle: str, project_id: int | None = None) -> bool:
    pid = prj.resolve(project_id)
    with session() as s:
        acc = s.exec(
            select(Account).where(Account.platform == platform.lower(), Account.handle == handle.lstrip("@"))
        ).first()
        link = s.get(ProjectAccount, (pid, acc.id)) if acc else None
        if not link:
            return False
        s.delete(link)
        s.commit()
        return True


def _resolve_accounts(handles: list[str] | None, project_id: int | None = None) -> list[Account]:
    accounts = list_accounts(project_id)
    if not accounts:
        raise ValueError("no competitor accounts in this project yet - add some first")
    if not handles or handles == ["all"]:
        return accounts
    wanted = {h.lstrip("@").lower() for h in handles}
    chosen = [a for a in accounts if a.handle.lower() in wanted]
    if not chosen:
        raise ValueError(f"no competitors in this project match {handles}")
    return chosen


# =================================================================== ingest + score


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def scan_state(last_scraped_at: datetime | None, n_posts: int, settings: Settings, now: datetime | None = None) -> str:
    """What the next scan of an account costs: "new" (posts_per_account), "refresh" (refresh_posts) or "reuse" (free)."""
    cfg = settings.ingest
    if not n_posts or last_scraped_at is None:
        return "new"
    age_h = ((now or utcnow()) - _aware(last_scraped_at)).total_seconds() / 3600
    if age_h < cfg.rescrape_after_hours:
        return "reuse"
    return "new" if age_h > cfg.full_rescan_days * 24 else "refresh"


def _count_posts(account_id: int, done_only: bool = False) -> int:
    with session() as s:
        q = select(func.count()).select_from(Post).where(Post.account_id == account_id)
        if done_only:
            q = q.where(Post.analysis_status == "done")
        return int(s.exec(q).one())


def scan_plan(accounts: list[Account], settings: Settings | None = None) -> list[dict[str, Any]]:
    """Per account: how the next analysis would scan it, and whether it was analyzed before (for estimates)."""
    settings = settings or get_settings()
    return [
        {"handle": a.handle, "platform": a.platform,
         "scan": scan_state(a.last_scraped_at, _count_posts(a.id), settings),  # type: ignore[arg-type]
         "analyzed": _count_posts(a.id, done_only=True)}  # type: ignore[arg-type]
        for a in accounts
    ]


def ingest_account(account_id: int, notify: Notify = _log_notify, settings: Settings | None = None) -> int:
    """Scrape the account's post stats. A recent scan is reused; later scans only refresh the newest posts.
    Returns the number of posts scraped (0 when the last scan was reused)."""
    from middleman.ingest import instagram, tiktok

    settings = settings or get_settings()
    with session() as s:
        acc = s.get(Account, account_id)
        assert acc is not None
        platform, handle, last = acc.platform, acc.handle, acc.last_scraped_at
    state = scan_state(last, _count_posts(account_id), settings)
    if state == "reuse":
        notify(f"@{handle}: reusing the scan from {_ago(last)} (no charge)")  # type: ignore[arg-type]
        return 0
    limit = settings.ingest.posts_per_account if state == "new" else settings.ingest.refresh_posts
    notify(f"Scanning {platform} @{handle} ({'newest' if state == 'new' else 'updating the newest'} {limit} posts)...")
    scraper = tiktok if platform == "tiktok" else instagram
    scraped = scraper.scrape_profile(handle, limit)

    with session() as s:
        acc = s.get(Account, account_id)
        assert acc is not None
        for sp in scraped:
            post = s.exec(
                select(Post).where(Post.platform == sp.platform, Post.platform_post_id == sp.platform_post_id)
            ).first()
            if post is None:
                post = Post(account_id=account_id, platform=sp.platform, platform_post_id=sp.platform_post_id)
                s.add(post)
            for field in ("url", "caption", "hashtags", "sound_name", "sound_id", "sound_original", "posted_at",
                          "duration_s", "views", "likes", "comments", "shares", "saves", "video_url", "cover_url"):
                setattr(post, field, getattr(sp, field))
            if sp.comments_sample:
                post.comments_sample = sp.comments_sample
            post.scraped_at = utcnow()
            if sp.followers:
                acc.followers = max(acc.followers or 0, sp.followers)
        acc.last_scraped_at = utcnow()
        s.commit()
    notify(f"@{handle}: {len(scraped)} posts")
    return len(scraped)


def _ago(dt: datetime) -> str:
    minutes = max(0, int((utcnow() - _aware(dt)).total_seconds() // 60))
    return f"{minutes} min ago" if minutes < 90 else f"{minutes // 60} h ago"


def score_account(account_id: int, settings: Settings | None = None) -> dict[str, Any]:
    """Score every scraped post of the account from its stats (views vs usual, engagement vs usual)."""
    settings = settings or get_settings()
    with session() as s:
        acc = s.get(Account, account_id)
        assert acc is not None
        posts = list(s.exec(select(Post).where(Post.account_id == account_id)))
        baseline, scores = metrics.score_account(
            [metrics.PostMetrics(p.id, p.views, p.likes if p.likes >= 0 else None, p.comments, p.shares, p.saves,
                                 p.posted_at) for p in posts],
            settings.scoring,
            utcnow(),
        )
        by_id = {sc.key: sc for sc in scores}
        for p in posts:
            sc = by_id[p.id]
            p.outlier_score, p.engagement_score, p.rank_score, p.tier = sc.reach, sc.engagement, sc.rank, sc.tier
        acc.median_views = baseline
        s.commit()
        tiers: dict[str, int] = {}
        for sc in scores:
            tiers[sc.tier] = tiers.get(sc.tier, 0) + 1
    return {"handle": acc.handle, "platform": acc.platform, "median_views": baseline, "tiers": tiers,
            "n_posts": len(posts)}


def _by_rank(p: Post) -> float:
    return -(p.rank_score if p.rank_score is not None else -1e9)


def select_for_analysis(account_id: int, settings: Settings | None = None) -> list[int]:
    """Which videos get the paid analysis: the best ones (viral first, then hidden gems, topped up with the best
    above-average videos when there are too few) and the most typical ones to compare them with."""
    a = (settings or get_settings()).analysis
    with session() as s:
        posts = list(s.exec(select(Post).where(Post.account_id == account_id)))
    viral = sorted((p for p in posts if p.tier == "outlier"), key=_by_rank)[: a.max_outliers_per_account]
    gems = sorted((p for p in posts if p.tier == "resonant"), key=lambda p: -(p.engagement_score or 0))
    winners = viral + gems[: a.max_resonant_per_account]
    if len(winners) < a.min_winners_per_account:
        strong = sorted((p for p in posts if p.tier == "strong"), key=_by_rank)
        winners += strong[: a.min_winners_per_account - len(winners)]

    def typicality(p: Post) -> float:  # 0 = exactly the account's usual views and engagement
        return abs(math.log(p.outlier_score or 1)) + abs(math.log(p.engagement_score or 1))

    normals = sorted((p for p in posts if p.tier == "normal" and p.outlier_score), key=typicality)
    return [p.id for p in winners] + [p.id for p in normals[: a.max_normals_per_account]]


LINK_MAX_AGE_H = 24  # Instagram video links expire; older ones are re-read before downloading


def fetch_video_files(post_ids: list[int], settings: Settings | None = None) -> int:
    """Downloadable video links for the picked, not yet analyzed videos only, just before they are analyzed.

    TikTok's own links usually refuse direct downloads, so Apify stores the files (a paid add-on per video).
    Instagram links expire, so reels last scanned more than a day ago are re-read (about a scan's price per reel).
    Failures are not fatal: the downloader still tries the page itself with yt-dlp.
    """
    from middleman.ingest import instagram, tiktok

    settings = settings or get_settings()
    if not post_ids:
        return 0
    with session() as s:
        posts = [p for p in s.exec(select(Post).where(col(Post.id).in_(post_ids)))
                 if p.analysis_status != "done" and p.url]
    now = utcnow()
    batches = {
        "tiktok": (tiktok.fetch_video_files,
                   [p for p in posts if p.platform == "tiktok"] if settings.ingest.download_via_apify else []),
        "instagram": (instagram.fetch_video_links,
                      [p for p in posts if p.platform == "instagram"
                       and (now - _aware(p.scraped_at)).total_seconds() > LINK_MAX_AGE_H * 3600]),
    }
    n = 0
    for platform, (fetch, batch) in batches.items():
        if not batch:
            continue
        try:
            links = fetch([p.url for p in batch])
        except costs.BudgetExceeded:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("fetching %s video links failed, falling back to the stored ones: %s", platform, e)
            continue
        with session() as s:
            for p in batch:
                row = s.get(Post, p.id)
                if row and p.platform_post_id in links:
                    row.video_url = links[p.platform_post_id]
                    n += 1
            s.commit()
    return n


# =================================================================== analyze


def _text_features(post: Post) -> dict[str, Any]:
    cap = post.caption or ""
    return {
        "caption_len": len(cap),
        "caption_question": "?" in cap,
        "hashtag_count": len(post.hashtags or []),
        "sound_original": post.sound_original,
        "posting_hour_utc": post.posted_at.hour if post.posted_at else None,
    }


def analyze_post(post_id: int, settings: Settings | None = None) -> bool:
    """Download, transcribe, build the timeline and label one post. Returns True when analyzed."""
    from middleman.analyze.timeline import build_timeline
    from middleman.analyze.transcribe import transcribe
    from middleman.analyze.vision import label_video
    from middleman.ingest.download import download_video

    settings = settings or get_settings()
    with session() as s:
        post = s.get(Post, post_id)
        assert post is not None
        if post.analysis_status == "done":
            return False
        acc = s.get(Account, post.account_id)
        handle = acc.handle if acc else "unknown"
        listing_comments = list(post.comments_sample or [])
    dest = data_dir() / "media" / post.platform / handle / f"{post.platform_post_id}.mp4"
    try:
        path = download_video(post.video_url, post.url, dest)
        transcript, words = "", []
        if settings.analysis.transcribe:
            try:
                transcript, words = transcribe(path)
            except costs.BudgetExceeded:
                raise
            except Exception as e:  # noqa: BLE001
                # e.g. an ElevenLabs key without the speech_to_text permission: keep the visual analysis
                log.warning("transcription failed for post %s, continuing without speech: %s", post_id, str(e)[:300])
        tl = build_timeline(path, words)
        labels = label_video(path, duration=tl["duration"], transcript=transcript, caption=post.caption, summary=tl["summary"])
        features = tl["summary"] | _text_features(post)
        with session() as s:
            existing = s.get(PostAnalysis, post_id)
            comments = (existing.top_comments if existing else []) or listing_comments
            if existing:
                s.delete(existing)
                s.flush()
            s.add(PostAnalysis(post_id=post_id, transcript=transcript, words=words, timeline=tl, features=features,
                               vision=labels.model_dump(), top_comments=comments))
            p = s.get(Post, post_id)
            assert p is not None
            p.media_path = str(path) if settings.analysis.keep_media else None
            p.analysis_status, p.analysis_error = "done", None
            s.commit()
        if not settings.analysis.keep_media:
            path.unlink(missing_ok=True)
        return True
    except costs.BudgetExceeded:
        raise
    except Exception as e:  # noqa: BLE001
        log.exception("analysis failed for post %s", post_id)
        with session() as s:
            p = s.get(Post, post_id)
            if p:
                p.analysis_status, p.analysis_error = "failed", str(e)[:500]
                s.commit()
        return False


def fetch_comments(post_ids: list[int], settings: Settings | None = None) -> int:
    """Paid comment scraping, only for the best few analyzed winners that have no comments yet.
    Instagram listings already include comments, so this mostly runs for TikTok."""
    from middleman.ingest import instagram, tiktok

    settings = settings or get_settings()
    with session() as s:
        rows = list(
            s.exec(
                select(Post, PostAnalysis)
                .join(PostAnalysis, PostAnalysis.post_id == Post.id)
                .where(col(Post.id).in_(post_ids), col(Post.tier).in_(metrics.WINNER_TIERS))
            )
        )
    todo = [(p, a) for p, a in rows if not a.top_comments and p.url and (p.comments or 0) > 0
            and (p.platform != "instagram" or settings.ingest.instagram_paid_comments)]
    todo = sorted(todo, key=lambda pa: _by_rank(pa[0]))[: settings.ingest.comments_top_n]
    n = 0
    for platform, scraper in (("tiktok", tiktok), ("instagram", instagram)):
        batch = [(p, a) for p, a in todo if p.platform == platform]
        if not batch:
            continue
        try:
            found = scraper.scrape_comments([p.url for p, _ in batch], settings.ingest.comments_per_video)
        except Exception as e:  # noqa: BLE001  comments are nice-to-have
            log.warning("comment scraping failed for %s: %s", platform, e)
            continue
        with session() as s:
            for p, _ in batch:
                if p.url in found:
                    a = s.get(PostAnalysis, p.id)
                    if a:
                        a.top_comments = found[p.url][:30]
                        n += 1
            s.commit()
    return n


def analyze_accounts(handles: list[str] | None = None, notify: Notify = _log_notify, *, workers: int = 3,
                     project_id: int | None = None) -> list[dict[str, Any]]:
    """Ingest, score and analyze each account. Returns a per-account report."""
    settings = get_settings()
    reports = []
    for acc in _resolve_accounts(handles, project_id):
        try:
            ingest_account(acc.id, notify)  # type: ignore[arg-type]
        except costs.BudgetExceeded:
            raise
        except Exception as e:  # noqa: BLE001
            notify(f"Scraping @{acc.handle} failed: {e}")
            continue
        summary = score_account(acc.id, settings)  # type: ignore[arg-type]
        ids = select_for_analysis(acc.id, settings)  # type: ignore[arg-type]
        with session() as s:
            new_ids = [i for i in ids if (p := s.get(Post, i)) is not None and p.analysis_status != "done"]
        t = summary["tiers"]
        notify(
            f"@{acc.handle}: usual {summary['median_views'] or 0:,.0f} views; {t.get('outlier', 0)} viral, "
            f"{t.get('resonant', 0)} hidden gems out of {summary['n_posts']} posts. "
            + (f"Analyzing the best {len(new_ids)} new videos..." if new_ids else "Top videos already analyzed.")
        )
        fetch_video_files(new_ids, settings)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            done = sum(pool.map(lambda pid: analyze_post(pid, settings), new_ids))
        fetch_comments(ids, settings)
        if new_ids:
            notify(f"@{acc.handle}: analyzed {done} new videos")
        summary["analyzed"] = done
        summary["top"] = top_videos(acc.id, 5)  # type: ignore[arg-type]
        reports.append(summary)
    return reports


def rank_accounts(handles: list[str] | None = None, notify: Notify = _log_notify,
                  project_id: int | None = None) -> list[dict[str, Any]]:
    """Scan and rank competitors' posts from their stats only. Nothing is downloaded or analyzed: the user watches
    the top videos and picks which ones to remake. Returns a per-account report."""
    settings = get_settings()
    reports = []
    for acc in _resolve_accounts(handles, project_id):
        try:
            ingest_account(acc.id, notify, settings)  # type: ignore[arg-type]
        except costs.BudgetExceeded:
            raise
        except Exception as e:  # noqa: BLE001
            notify(f"Scanning @{acc.handle} failed: {e}")
            continue
        summary = score_account(acc.id, settings)  # type: ignore[arg-type]
        t = summary["tiers"]
        notify(f"@{acc.handle}: usual {summary['median_views'] or 0:,.0f} views; {t.get('outlier', 0)} viral, "
               f"{t.get('resonant', 0)} hidden gems out of {summary['n_posts']} posts")
        summary["account_id"] = acc.id
        reports.append(summary)
    return reports


def pick_list(account_ids: list[int], n: int = 10) -> list[dict[str, Any]]:
    """The best videos across these competitors, best first: the top 2 of every competitor are always included
    (so a small account is not crowded out), the rest by rank."""
    per = {aid: top_videos(aid, n) for aid in account_ids}
    chosen = [v for vids in per.values() for v in vids[:2]]
    rest = sorted((v for vids in per.values() for v in vids[2:]),
                  key=lambda v: -(v["rank"] if v["rank"] is not None else -1e9))
    chosen += rest[: max(0, n - len(chosen))]
    return sorted(chosen, key=lambda v: -(v["rank"] if v["rank"] is not None else -1e9))[:n]


_IG_CODE = re.compile(r"instagram\.com/(?:[A-Za-z0-9_.]+/)?(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)", re.I)
_TT_VIDEO = re.compile(r"tiktok\.com/@([A-Za-z0-9_.]+)/(?:video|photo)/(\d+)", re.I)


def parse_video_url(text: str) -> tuple[str, str] | None:
    """(platform, post id or shortcode) for an Instagram reel/post or TikTok video link, else None."""
    if m := _TT_VIDEO.search(text):
        return "tiktok", m.group(2)
    if m := _IG_CODE.search(text):
        return "instagram", m.group(1)
    return None


def find_post_by_url(url: str) -> Post | None:
    parsed = parse_video_url(url)
    if not parsed:
        return None
    platform, code = parsed
    with session() as s:
        for p in s.exec(select(Post).where(Post.platform == platform, col(Post.url).contains(code))):
            return p
        return s.exec(select(Post).where(Post.platform == platform, Post.platform_post_id == code)).first()


def import_post(url: str) -> Post:
    """A pasted video that is not in the database yet: read its stats through Apify (one item) and store it."""
    from middleman.ingest import instagram, tiktok

    parsed = parse_video_url(url)
    if not parsed:
        raise ValueError("that is not an Instagram reel or TikTok video link")
    platform = parsed[0]
    scraped = tiktok.scrape_posts([url]) if platform == "tiktok" else instagram.scrape_posts([url])
    if not scraped:
        raise RuntimeError("could not read that video (private, deleted, or the link is wrong)")
    sp = scraped[0]
    with session() as s:
        acc = s.exec(select(Account).where(Account.platform == platform, Account.handle == sp.handle)).first()
        if acc is None:  # not added as a competitor: stored so its name is kept out of the remake
            acc = Account(platform=platform, handle=sp.handle or "unknown", active=False)
            s.add(acc)
            s.flush()
        post = s.exec(select(Post).where(Post.platform == platform, Post.platform_post_id == sp.platform_post_id)).first()
        if post is None:
            post = Post(account_id=acc.id, platform=platform, platform_post_id=sp.platform_post_id)  # type: ignore[arg-type]
            s.add(post)
        for field in ("url", "caption", "hashtags", "sound_name", "sound_id", "sound_original", "posted_at",
                      "duration_s", "views", "likes", "comments", "shares", "saves", "video_url", "cover_url"):
            setattr(post, field, getattr(sp, field))
        post.url = post.url or url
        if sp.comments_sample:
            post.comments_sample = sp.comments_sample
        post.scraped_at = utcnow()
        s.commit()
        s.refresh(post)
        return post


def post_summary(post_id: int) -> dict[str, Any] | None:
    with session() as s:
        p = s.get(Post, post_id)
        if p is None:
            return None
        a = s.get(Account, p.account_id)
        return {"post_id": p.id, "url": p.url, "handle": a.handle if a else "", "platform": p.platform,
                "views": p.views, "kind": KIND.get(p.tier or "", None), "outlier_score": p.outlier_score,
                "engagement": p.engagement_score, "caption": p.caption, "posted_at": p.posted_at,
                "duration_s": p.duration_s, "analyzed": p.analysis_status == "done"}


def remake(post_id: int, *, dry_run: bool = False, notify: Notify = _log_notify,
           project_id: int | None = None, review: bool = False, voice_key: str | None = None,
           style_key: str | None = None) -> Generation:
    """Study one competitor video the user picked (download, transcript, labels) and make our own version of it."""
    settings = get_settings()
    with session() as s:
        post = s.get(Post, post_id)
        if post is None:
            raise ValueError(f"video {post_id} not found")
        done = post.analysis_status == "done"
    if not done:
        notify("Studying the original video (download, transcript, labels)...")
        fetch_video_files([post_id], settings)
        if not analyze_post(post_id, settings):
            with session() as s:
                row = s.get(Post, post_id)
                err = row.analysis_error if row else None
            raise RuntimeError(f"could not analyze the original video: {err or 'unknown error'}")
    return generate_video(mode="remake", source_post_id=post_id, dry_run=dry_run, notify=notify, project_id=project_id,
                          review=review, voice_key=voice_key, style_key=style_key)


def remake_source(post_id: int) -> dict[str, Any]:
    """What the script writer gets about the original: words, structure and labels (names removed later)."""
    with session() as s:
        post = s.get(Post, post_id)
        an = s.get(PostAnalysis, post_id)
        assert post is not None and an is not None
        labels = dict(an.vision or {})
        labels.pop("identifying_details", None)
        tl = an.timeline or {}
        words = an.words or []
        return {
            "duration_s": tl.get("duration"),
            "caption": (post.caption or "")[:1500],
            "transcript": an.transcript[:6000],
            "speech_by_time": _speech_lines(words),
            "labels": labels,
            "measured": an.features,
            "views_vs_usual": post.outlier_score,
            "engagement_vs_usual": post.engagement_score,
            "top_comments": [c.get("text", "")[:200] for c in (an.top_comments or [])[:8]],
        }


def _speech_lines(words: list[dict[str, Any]], every_s: float = 3.0) -> list[str]:
    """Transcript as '[12.0s] words...' lines, one per few seconds, so the writer can match the pacing."""
    lines: list[str] = []
    cur: list[str] = []
    start = None
    for w in words:
        t = float(w.get("start") or 0)
        if start is None:
            start = t
        if t - start >= every_s and cur:
            lines.append(f"[{start:.1f}s] " + " ".join(cur))
            cur, start = [], t
        cur.append(str(w.get("text", "")))
    if cur:
        lines.append(f"[{start:.1f}s] " + " ".join(cur))
    return lines[:60]


KIND = {"outlier": "viral", "resonant": "hidden gem", "strong": "above average"}


def top_videos(account_id: int | None = None, n: int = 5, analyzed_only: bool = False) -> list[dict[str, Any]]:
    """Best videos by rank (views vs usual, plus engagement). Keeps a slot for the best hidden gem, if any,
    so a video the audience loved is not crowded out by videos that only got wide reach."""
    with session() as s:
        q = (select(Post, Account).join(Account, Account.id == Post.account_id)
             .where(col(Post.tier).in_(metrics.WINNER_TIERS)))
        if account_id:
            q = q.where(Post.account_id == account_id)
        if analyzed_only:
            q = q.where(Post.analysis_status == "done")
        rows = list(s.exec(q.order_by(col(Post.rank_score).desc())))
        picked = rows[:n]
        if n > 1 and not any(p.tier == "resonant" for p, _ in picked):
            gem = next(((p, a) for p, a in rows[n:] if p.tier == "resonant"), None)
            if gem:
                picked = picked[: n - 1] + [gem]
        out = []
        for p, a in picked:
            an = s.get(PostAnalysis, p.id)
            out.append(
                {
                    "post_id": p.id,
                    "account": a.handle,
                    "platform": p.platform,
                    "url": p.url,
                    "views": p.views,
                    "kind": KIND.get(p.tier or "", p.tier),
                    "outlier_score": p.outlier_score,
                    "engagement": p.engagement_score,
                    "rank": p.rank_score,
                    "share_rate": (p.shares / p.views) if p.shares is not None and p.views else None,
                    "save_rate": (p.saves / p.views) if p.saves is not None and p.views else None,
                    "caption": p.caption,
                    "sound_name": p.sound_name,
                    "vision": an.vision if an else None,
                    "features": an.features if an else None,
                    "transcript": an.transcript if an else None,
                    "top_comments": an.top_comments if an else [],
                }
            )
    return out


# =================================================================== playbook

CATEGORICAL = ("hook_type", "format", "cta_type")
BOOL_FROM_VISION = ("has_on_screen_text", "open_loop")


def comparison_rows(account_ids: list[int] | None = None) -> list[cmp.Row]:
    with session() as s:
        q = (
            select(Post, PostAnalysis, Account)
            .join(PostAnalysis, PostAnalysis.post_id == Post.id)
            .join(Account, Account.id == Post.account_id)
            .where(col(Post.tier).in_([*metrics.WINNER_TIERS, "normal"]), Account.active == True)  # noqa: E712
        )
        if account_ids:
            q = q.where(col(Post.account_id).in_(account_ids))
        rows = list(s.exec(q))
    out = []
    for post, an, acc in rows:
        numeric: dict[str, float | None] = {}
        for k, v in (an.features or {}).items():
            if isinstance(v, bool):
                numeric[k] = float(v)
            elif isinstance(v, (int, float)):
                numeric[k] = float(v)
        vision = an.vision or {}
        for k in BOOL_FROM_VISION:
            if isinstance(vision.get(k), bool):
                numeric[k] = float(vision[k])
        if post.shares is not None and post.views:
            numeric["share_rate"] = post.shares / post.views
        if post.saves is not None and post.views:
            numeric["save_rate"] = post.saves / post.views
        cats = {k: vision.get(k) for k in CATEGORICAL}
        group = "outlier" if post.tier in metrics.WINNER_TIERS else "normal"  # top videos vs typical ones
        out.append(cmp.Row(f"{acc.platform}:{acc.handle}", group, numeric, cats))
    return out


TERM_VERDICTS = "terms.verdicts"  # app state: {term (lowercase): True if it identifies a competitor}


def _labeled_terms(account_ids: list[int]) -> dict[str, list[str]]:
    """What the labeler listed as identifying details in these competitors' videos, per account handle."""
    out: dict[str, list[str]] = {}
    with session() as s:
        rows = s.exec(
            select(Account.handle, PostAnalysis.vision).join(Post, Post.id == PostAnalysis.post_id)
            .join(Account, Account.id == Post.account_id).where(col(Post.account_id).in_(account_ids))
        )
        for handle, vision in rows:
            out.setdefault(handle, []).extend(str(t) for t in (vision or {}).get("identifying_details") or [])
    return out


def competitor_terms(account_ids: list[int], brand: Brand | None = None) -> list[str]:
    """Names and identifying details of these competitors: handles plus what the labeler saw in their videos,
    minus the ones sorted out as public or ordinary words (sort_competitor_terms). Unsorted ones are kept."""
    from middleman.db import get_state

    verdicts: dict[str, bool] = get_state(TERM_VERDICTS) or {}
    terms: list[str] = []
    with session() as s:
        for acc in s.exec(select(Account).where(col(Account.id).in_(account_ids))):
            terms += guard.handle_variants(acc.handle)
    for found in _labeled_terms(account_ids).values():
        terms += [t for t in found if verdicts.get(_term_key(t), True)]
    return guard.clean_terms(terms, brand)


def _term_key(term: str) -> str:
    return " ".join(str(term).lower().split()).strip("@#\"'“”«»")


class _TermVerdict(BaseModel):
    term: str
    identifying: bool = Field(description="True if it points to that particular competitor (or you are unsure)")


class _TermVerdicts(BaseModel):
    verdicts: list[_TermVerdict]


TERMS_SYSTEM = """You sort words that were seen in competitors' short videos. Our videos must never mention a
competitor, but they may freely use public names and ordinary words of the niche.

identifying = true: the competitor's own company, brand, product or service names; names of the people who work
there or appear as its staff or clients; its handles, websites, phone numbers, street addresses, promo codes,
its own events or offers ("$200 discount", "15-page FREE guide").
identifying = false: public institutions and organizations anyone in the niche talks about (universities,
schools, government programs, exams, well-known companies, media outlets), countries, cities and nationalities,
famous public figures, ordinary words of the topic ("visa", "scholarship"), dates, times and plain numbers.

When unsure, answer true. Return every term exactly as given."""


def sort_competitor_terms(account_ids: list[int] | None = None, notify: Notify = _log_notify) -> int:
    """Ask Claude once which labeled terms really identify a competitor; the answers are kept for good, so only
    new terms cost anything (a few cents for a few hundred). Returns how many terms were sorted. On failure
    nothing changes: unsorted terms are treated as competitor names, as before."""
    from middleman import llm
    from middleman.db import get_state, set_state

    if account_ids is None:
        with session() as s:
            account_ids = [a.id for a in s.exec(select(Account))]  # type: ignore[misc]
    verdicts: dict[str, bool] = get_state(TERM_VERDICTS) or {}
    todo: dict[str, list[str]] = {}
    for handle, found in _labeled_terms(account_ids).items():
        new = sorted({t.strip() for t in found if t.strip() and _term_key(t) not in verdicts})
        if new:
            todo[handle] = new
    n = sum(len(v) for v in todo.values())
    if not n:
        return 0
    try:
        content = "\n".join(f"Competitor @{h}: " + json.dumps(ts, ensure_ascii=False) for h, ts in todo.items())
        out = llm.structured(system=TERMS_SYSTEM, content=content, output_model=_TermVerdicts, effort="low",
                             max_tokens=16000, purpose="sort competitor terms")
    except Exception as e:  # noqa: BLE001  keeping every term is the safe side
        log.warning("sorting competitor terms failed: %s", e)
        return 0
    asked = {_term_key(t) for ts in todo.values() for t in ts}
    answered = {_term_key(v.term): v.identifying for v in out.verdicts if _term_key(v.term) in asked}
    set_state(TERM_VERDICTS, verdicts | answered)
    public = sum(1 for v in answered.values() if not v)
    if public:
        notify(f"Sorted {len(answered)} words seen in competitor videos: {public} are public names or ordinary "
               f"words our videos may use.")
    return len(answered)


def project_competitor_terms(project_id: int | None = None) -> list[str]:
    pid = prj.resolve(project_id)
    ids = [a.id for a in list_accounts(pid)]
    return competitor_terms(ids, prj.get_brand(pid)) if ids else []  # type: ignore[arg-type]


def build_playbook(handles: list[str] | None = None, notify: Notify = _log_notify, project_id: int | None = None) -> Playbook:
    pid = prj.resolve(project_id)
    accounts = _resolve_accounts(handles, pid)
    rows = comparison_rows([a.id for a in accounts])  # type: ignore[misc]
    n_out = sum(1 for r in rows if r.tier == "outlier")
    if n_out < 2:
        raise RuntimeError(
            f"only {n_out} analyzed top videos so far; add more competitors or lower the viral threshold in /settings"
        )
    stats = cmp.compare(rows)
    notify(f"Comparing {stats['n_outliers']} top videos with {stats['n_normals']} typical ones; writing playbook...")
    per_account = max(2, 10 // len(accounts))
    examples = []
    for a in accounts:
        examples += top_videos(a.id, per_account, analyzed_only=True)  # type: ignore[arg-type]
    examples = sorted(examples, key=lambda e: -(e["rank"] if e["rank"] is not None else -1e9))[:12]
    sort_competitor_terms([a.id for a in accounts], notify)  # type: ignore[misc]
    terms = competitor_terms([a.id for a in accounts], prj.get_brand(pid))  # type: ignore[misc]
    content = pb.synthesize(stats, examples, terms)
    with session() as s:
        version = (s.exec(select(Playbook.version).where(Playbook.project_id == pid)
                          .order_by(col(Playbook.version).desc())).first() or 0) + 1
        book = Playbook(
            project_id=pid,
            version=version,
            accounts=[f"{a.platform}:{a.handle}" for a in accounts],
            stats=stats,
            content=content.model_dump(),
            markdown=pb.to_markdown(content, version, stats),
        )
        s.add(book)
        s.commit()
        s.refresh(book)
    notify(f"Playbook v{book.version} ready: {len(content.rules)} rules")
    return book


def update_playbook(handles: list[str] | None, reports: list[dict[str, Any]], notify: Notify = _log_notify,
                    project_id: int | None = None) -> Playbook:
    """Write a new playbook, unless the latest one already covers these competitors and the analysis that just
    ran found no new videos (rewriting it would cost money and only reshuffle the same findings)."""
    pid = prj.resolve(project_id)
    latest = latest_playbook(pid)
    if latest and playbook_is_current(_resolve_accounts(handles, pid), pid) and reports \
            and not any(r.get("analyzed") for r in reports):
        notify(f"No new videos since playbook v{latest.version}, so it stays as is (no charge).")
        return latest
    return build_playbook(handles, notify, project_id=pid)


def playbook_is_current(accounts: list[Account], project_id: int | None = None) -> bool:
    """The project's latest playbook was built from exactly these competitors."""
    latest = latest_playbook(project_id)
    return bool(latest) and sorted(latest.accounts or []) == sorted(f"{a.platform}:{a.handle}" for a in accounts)  # type: ignore[union-attr]


def latest_playbook(project_id: int | None = None) -> Playbook | None:
    pid = prj.resolve(project_id)
    with session() as s:
        return s.exec(select(Playbook).where(Playbook.project_id == pid).order_by(col(Playbook.version).desc())).first()


# =================================================================== generate


def recent_hooks(n: int = 15, project_id: int | None = None) -> list[str]:
    pid = prj.resolve(project_id)
    with session() as s:
        gens = list(s.exec(select(Generation).where(Generation.project_id == pid).order_by(col(Generation.id).desc()).limit(n)))
    return [g.script.get("hook_line", "") for g in gens if g.script.get("hook_line")]


def _update(gen_id: int, **fields: Any) -> None:
    with session() as s:
        g = s.get(Generation, gen_id)
        assert g is not None
        for k, v in fields.items():
            setattr(g, k, v)
        s.commit()


def get_generation(gen_id: int) -> Generation | None:
    with session() as s:
        return s.get(Generation, gen_id)


def generate_video(
    *,
    mode: str = "new",
    parent_id: int | None = None,
    source_post_id: int | None = None,
    dry_run: bool = False,
    notify: Notify = _log_notify,
    project_id: int | None = None,
    review: bool = False,
    voice_key: str | None = None,
    style_key: str | None = None,
    format_name: str | None = None,
    user_text: str = "",
    idea_id: int | None = None,
    seconds: float | None = None,
) -> Generation:
    """Script -> voice -> scene clips -> assembled reel + cover.

    mode: new (from the playbook) | remake (of the competitor video `source_post_id`, already analyzed) |
    regen_video (same script, new visuals) | new_hook (same body, new hook) |
    fresh (a completely different script in place of the parent's; a parent still in draft is dropped) |
    own_script (the user's finished script in `user_text`: their words kept, split into scenes) |
    own_idea (a script written from the user's idea in `user_text`) |
    planned (a script written from a planned idea in `user_text`, see ideas.brief; `idea_id` is stored with it).
    format_name: one of the playbook's formats to follow (new/fresh); default: the script picks one.
    review: stop after the script (status "draft") so the user can read and edit it; `produce` makes the video.
    voice_key: one of settings voice.voices (the script is written in its language); default: the parent's voice.
    seconds: how long the video should be (speech); default: the parent's length, else generation.target_duration_s.
    """
    from middleman.generate import craft
    from middleman.generate import script as scr

    settings = get_settings()
    parent = get_generation(parent_id) if parent_id else None
    if mode in ("regen_video", "new_hook", "fresh") and parent is None:
        raise ValueError(f"mode {mode} needs an existing generation (parent_id)")
    if mode == "remake" and source_post_id is None:
        raise ValueError("mode remake needs the competitor video (source_post_id)")
    if mode in ("own_script", "own_idea", "planned") and not user_text.strip():
        raise ValueError(f"mode {mode} needs the user's text")
    pid = prj.resolve(project_id if project_id is not None else (parent.project_id if parent else None))
    voice_key = voice_key or (parent.voice_key if parent else None)
    style_key = style_key or (parent.style_key if parent else None) or last_style(pid)
    brand = brand_for_video(prj.get_brand(pid), voice_key, style_key)
    book = latest_playbook(pid)
    parent_script = (parent.script or {}) if parent else {}
    idea = ""
    if mode == "fresh":  # a completely new script keeps the idea it was written from
        idea = parent_script.get("user_text", "") if parent_script.get("own") == "idea" else parent_script.get("idea_text", "")
        idea_id = idea_id or parent_script.get("idea_id")
    if book is None and mode in ("new", "fresh") and not idea:
        raise RuntimeError("no playbook yet for this project - pick a competitor video to remake instead")
    playbook = book.content if book else {}
    source_id = source_post_id or (parent.source_post_id if parent else None)
    if mode in ("new", "fresh", "remake", "own_script", "own_idea", "planned"):
        sort_competitor_terms(notify=notify)  # free unless videos were analyzed since the last sort
    terms = project_competitor_terms(pid)
    if source_id:
        with session() as s:
            src = s.get(Post, source_id)
            src_acc = src.account_id if src else None
        if src_acc:
            terms = guard.clean_terms(terms + competitor_terms([src_acc], brand), brand)

    provider_name = "stub" if dry_run else settings.generation.video_provider
    with session() as s:
        gen = Generation(project_id=pid, playbook_id=book.id if book else None, parent_id=parent_id, mode=mode,
                         provider=provider_name, stage="script", source_post_id=source_id, voice_key=voice_key,
                         style_key=style_key)
        s.add(gen)
        s.commit()
        s.refresh(gen)
    gen_id: int = gen.id  # type: ignore[assignment]
    work = data_dir() / "renders" / f"gen_{gen_id:04d}"
    work.mkdir(parents=True, exist_ok=True)
    _update(gen_id, workdir=str(work))

    try:
        # ---- script
        wpm = speaking_pace(voice_key, brand.language)
        target_s = float(seconds or 0) or (float((parent.script or {}).get("target_s") or 0) if parent else 0.0)
        target_s = target_s or float(settings.generation.target_duration_s)
        if mode == "regen_video":
            script = scr.VideoScript.model_validate(parent.script)  # type: ignore[union-attr]
        elif mode == "new_hook":
            notify("Writing a new hook...")
            script = scr.rewrite_hook(
                scr.VideoScript.model_validate(parent.script),  # type: ignore[union-attr]
                playbook, brand, avoid=recent_hooks(project_id=pid), avoid_terms=terms, generation_id=gen_id,
                wpm=wpm,
            )
        elif mode == "own_script":
            notify("Splitting your script into scenes...")
            script = scr.script_from_text(user_text, brand, avoid_terms=terms, generation_id=gen_id, wpm=wpm)
            target_s = scr.stated_length_s(user_text) or max(10.0, round(craft.review(
                script, wpm=wpm, target_s=target_s, max_clip_s=settings.generation.max_clip_s).seconds))
        elif mode == "own_idea":
            notify("Writing a script from your idea...")
            script = scr.write_script(playbook, brand, recent_hooks=recent_hooks(project_id=pid), avoid_terms=terms,
                                      generation_id=gen_id, wpm=wpm, target_s=target_s,
                                      instructions=_idea_instructions(user_text, _playbook_format(playbook, format_name)))
        elif mode == "planned":
            notify("Writing the script for this week's idea...")
            script = scr.write_script(playbook, brand, recent_hooks=recent_hooks(project_id=pid), avoid_terms=terms,
                                      generation_id=gen_id, wpm=wpm, target_s=target_s,
                                      instructions=_planned_instructions(user_text, _playbook_format(playbook, format_name)))
        elif mode == "remake":
            notify("Writing our version of it...")
            source = guard.redact_deep(remake_source(source_id), terms)  # type: ignore[arg-type]
            target_s = scr.remake_target_s(source)
            script = scr.remake_script(source, brand, avoid_terms=terms, generation_id=gen_id, wpm=wpm)
        else:
            if mode == "fresh":
                format_name = format_name or (parent.script or {}).get("chosen_format")  # type: ignore[union-attr]
            format_name = _playbook_format(playbook, format_name)
            notify("Writing a completely new script..." if mode == "fresh" else "Writing script...")
            script = scr.write_script(playbook, brand, recent_hooks=recent_hooks(project_id=pid), avoid_terms=terms,
                                      generation_id=gen_id, wpm=wpm, target_s=target_s,
                                      instructions=((_planned_instructions(idea, None) if parent_script.get("idea_text")
                                                     else _idea_instructions(idea, None)) + " " if idea else "")
                                      + _script_instructions(format_name,
                                                             parent.script if mode == "fresh" else None))  # type: ignore[union-attr]
        if mode not in ("regen_video", "own_script"):  # the user's own words are not rewritten
            script = _crafted(script, playbook, brand, terms, gen_id, notify, wpm=wpm, target_s=target_s,
                              only_hook=mode == "new_hook")
        script = _checked_script(script, playbook, brand, terms, gen_id, notify, wpm=wpm, target_s=target_s)
        script_data = script.model_dump() | craft_data(script, brand.language, wpm, target_s)
        if source_id:
            src_info = post_summary(source_id)
            script_data["remake_of"] = src_info["url"] if src_info else None
        if format_name and mode in ("new", "fresh", "planned"):
            script_data["chosen_format"] = format_name
        if mode == "planned" or (mode == "fresh" and parent_script.get("idea_text")):
            script_data["idea_text"] = user_text if mode == "planned" else idea
            script_data["idea_id"] = idea_id
        if mode in ("own_script", "own_idea") or (idea and not script_data.get("idea_text")):
            script_data["user_text"] = user_text or idea
            script_data["own"] = "script" if mode == "own_script" else "idea"
        _update(gen_id, script=script_data, stage="voice")
        if mode == "fresh" and parent.status == "draft":  # type: ignore[union-attr]
            _update(parent_id, status="dropped")  # type: ignore[arg-type]
    except Exception as e:
        _update(gen_id, status="failed", error=f"{type(e).__name__}: {e}"[:1000])
        raise
    if review:
        _update(gen_id, status="draft", stage="review")
        result = get_generation(gen_id)
        assert result is not None
        return result
    return produce(gen_id, notify=notify)


def make_carousel(*, idea_text: str, project_id: int | None = None, voice_key: str | None = None,
                  idea_id: int | None = None, parent_id: int | None = None, dry_run: bool = False,
                  notify: Notify = _log_notify, design: str | None = None) -> Generation:
    """A carousel post from an idea: slide text (Claude, checked for competitor names), then either
    - carousel.design chatgpt: one ChatGPT prompt per whole slide; the carousel waits (PicturesNeeded) until the
      user sends the slides back, and finish_carousel fits them to 4:5; or
    - drawn (and test runs): one AI picture per slide (placeholders when dry_run), slides drawn at 1080x1350.
    voice_key only picks the language; design overrides carousel.design."""
    from middleman.generate import carousel as car

    settings = get_settings()
    design = design or settings.carousel.design
    pid = prj.resolve(project_id)
    style_key = last_style(pid)
    brand = brand_for_video(prj.get_brand(pid), voice_key, style_key)
    book = latest_playbook(pid)
    provider_name = "stub" if dry_run else settings.generation.video_provider
    with session() as s:
        gen = Generation(project_id=pid, playbook_id=book.id if book else None, parent_id=parent_id, kind="carousel",
                         mode="carousel", provider=provider_name, stage="script", voice_key=voice_key,
                         style_key=style_key)
        s.add(gen)
        s.commit()
        s.refresh(gen)
    gen_id: int = gen.id  # type: ignore[assignment]
    work = car.workdir(gen_id)
    _update(gen_id, workdir=str(work))
    try:
        sort_competitor_terms(notify=notify)
        terms = project_competitor_terms(pid)
        notify("Writing the carousel...")
        real = photos.described(pid)
        chatgpt = design == "chatgpt" and provider_name != "stub"
        c = car.write_checked(idea_text, brand, book.content if book else {}, terms=terms, generation_id=gen_id,
                              settings=settings, real_photos=real, short_text=chatgpt)
        data = c.model_dump() | {"idea_text": idea_text, "idea_id": idea_id, "language": brand.language}
        if chatgpt:
            chosen = [c.cover_photo] + [sl.photo for sl in c.slides] + [c.cta_photo]
            real_at = {k: n for k, n in enumerate(chosen) if n and photos.path(pid, n)}
            look, people = _carousel_look(brand, style_key)
            prompts = car.design_prompts(c, brand, settings, look=look, people=people, photo_slides=set(real_at))
            _update(gen_id, script=data | {"design_prompts": prompts,
                                           "design_photos": {str(k): n for k, n in real_at.items()}},
                    status="draft", stage="pictures")
            raise PicturesNeeded([gen_id])
        _update(gen_id, script=data, stage="pictures")
        return _draw_carousel(gen_id, notify)
    except PicturesNeeded:
        raise
    except Exception as e:
        _update(gen_id, status="failed", error=f"{type(e).__name__}: {e}"[:1000])
        raise


def _carousel_look(brand: Brand, style_key: str | None) -> tuple[str, str]:
    """(style words, people rules) for a carousel's pictures."""
    vs = get_settings().generation.style(style_key)
    look = (vs.prompt if vs and vs.prompt else brand.visual_style).strip().rstrip(".")
    people = brand.characters.strip().rstrip(".")
    if brand.recurring_character:
        people = f"{people}. Recurring character: {brand.recurring_character}".strip(". ")
    return look, people


def _draw_carousel(gen_id: int, notify: Notify = _log_notify) -> Generation:
    """The drawn design: the real photo the writer picked, else an AI picture (if allowed), then the slides."""
    from middleman.generate import carousel as car
    from middleman.generate.video import get_provider

    settings = get_settings()
    gen = get_generation(gen_id)
    assert gen is not None and gen.script is not None
    pid = prj.resolve(gen.project_id)
    data = {k: v for k, v in gen.script.items() if k not in ("design_prompts", "design_photos")}
    data["slides"] = data.get("slide_texts") or data["slides"]
    c = car.CarouselScript.model_validate(data)
    brand = brand_for_video(prj.get_brand(pid), gen.voice_key, gen.style_key)
    work = Path(gen.workdir or car.workdir(gen_id))
    _update(gen_id, status="running", stage="pictures", error=None)
    try:
        mode = settings.carousel.pictures
        slots = [(c.cover_photo, c.cover_visual_prompt)] + [(sl.photo, sl.visual_prompt) for sl in c.slides]
        pictures: list[Path | None] = [photos.path(pid, n) if n else None for n, _ in slots]
        wanted = [k for k, (n, _) in enumerate(slots)
                  if pictures[k] is None and (mode == "all" or (mode == "cover" and k == 0))]
        if wanted:
            vs = settings.generation.style(gen.style_key)
            look, people = _carousel_look(brand, gen.style_key)
            used = sum(1 for x in pictures if x is not None)
            notify(f"Making {len(wanted)} pictures" + (f" (+{used} of your real photos)..." if used else "..."))
            made = car.make_pictures(
                [scene_image_prompt(slots[k][1], look, people) for k in wanted], work / "pictures",
                get_provider(gen.provider or "stub", settings), image_endpoint=vs.image_endpoint if vs else None,
                image_args=vs.image_args if vs else None, generation_id=gen_id, settings=settings, notify=notify)
            for k, path in zip(wanted, made, strict=True):
                pictures[k] = path
        notify("Drawing the slides...")
        slides = car.render(c, pictures, work, brand=brand, settings=settings,
                            cta_picture=photos.path(pid, c.cta_photo) if c.cta_photo else None)
        # "slides" holds the drawn files (what the bot sends); the slides' text stays in "slide_texts"
        _update(gen_id, script=data | {"slides": [str(x) for x in slides], "slide_texts": data["slides"]},
                cover_path=str(slides[0]), status="ready", stage="done")
    except Exception as e:
        _update(gen_id, status="failed", error=f"{type(e).__name__}: {e}"[:1000])
        raise
    result = get_generation(gen_id)
    assert result is not None
    return result


def finish_carousel(gen_id: int, *, picture_source: str | None = None, notify: Notify = _log_notify) -> Generation:
    """A carousel waiting for its ChatGPT slides: once all arrived, they become the post (fitted to 4:5).
    picture_source "ai" (the user gave up on ChatGPT this time) draws it the old way instead."""
    from middleman.generate import carousel as car

    settings = get_settings()
    gen = get_generation(gen_id)
    assert gen is not None and gen.script is not None
    prompts = gen.script.get("design_prompts") or []
    if picture_source == "ai" or not prompts:
        return _draw_carousel(gen_id, notify)
    pictures = assign_pictures(pictures_dir(gen), len(prompts))
    if None in pictures:
        _update(gen_id, status="draft", stage="pictures")
        raise PicturesNeeded([gen_id])
    notify("Fitting your slides to 4:5...")
    work = Path(gen.workdir or car.workdir(gen_id))
    try:
        slides = [car.fit_slide(pic, work / f"slide_{k:02d}.jpg", settings)
                  for k, pic in enumerate(pictures, start=1) if pic]
        texts = gen.script.get("slide_texts") or gen.script.get("slides")
        _update(gen_id, script=gen.script | {"slides": [str(x) for x in slides], "slide_texts": texts},
                cover_path=str(slides[0]), status="ready", stage="done", error=None)
    except Exception as e:
        _update(gen_id, status="failed", error=f"{type(e).__name__}: {e}"[:1000])
        raise
    result = get_generation(gen_id)
    assert result is not None
    return result


def remake_carousel(gen_id: int, *, dry_run: bool | None = None, notify: Notify = _log_notify) -> Generation:
    """A new carousel (new text and pictures) from the same idea and language."""
    old = get_generation(gen_id)
    if old is None or old.kind != "carousel":
        raise ValueError(f"#{gen_id} is not a carousel")
    return make_carousel(idea_text=(old.script or {}).get("idea_text", ""), project_id=old.project_id,
                         voice_key=old.voice_key, idea_id=(old.script or {}).get("idea_id"), parent_id=gen_id,
                         dry_run=old.provider == "stub" if dry_run is None else dry_run, notify=notify)


def playbook_formats(project_id: int | None = None) -> list[str]:
    """Names of the formats in the project's latest playbook, in its order."""
    book = latest_playbook(prj.resolve(project_id))
    return [f["name"] for f in (book.content.get("formats") or []) if isinstance(f, dict) and f.get("name")] if book else []


def _playbook_format(playbook: dict[str, Any], name: str | None) -> str | None:
    names = [f.get("name") for f in playbook.get("formats") or [] if isinstance(f, dict)]
    return name if name and name in names else None


def _idea_instructions(idea: str, format_name: str | None) -> str:
    return ("Build the script on the user's own idea below. Keep their topic, angle and any story, wording or call "
            "to action they ask for; facts they state about the brand may be used. Add what the idea leaves open "
            "(the hook, the turns, the scenes), following the craft rules. "
            + _script_instructions(format_name, None) + "\nThe user's idea: " + idea.strip())


def _planned_instructions(brief: str, format_name: str | None) -> str:
    return ("Build the script on this planned idea. Answer its viewer question, take its angle for this brand, and "
            "follow its notes; the facts listed in it may be stated, other numbers may not. Add what it leaves open "
            "(the hook, the turns, the scenes), following the craft rules. "
            + _script_instructions(format_name, None) + "\nThe idea:\n" + brief.strip())


def _script_instructions(format_name: str | None, replaced: dict[str, Any] | None) -> str:
    """Extra instructions for write_script: the format the user picked, and the script a fresh one replaces."""
    parts = []
    if format_name:
        parts.append(f'Use the playbook format "{format_name}": follow its beats (scaled to the length budget) and set '
                     f"format_name to it exactly.")
    if replaced:
        old = {"title": replaced.get("title"), "question": replaced.get("question"),
               "hook_line": replaced.get("hook_line"),
               "voiceover": " ".join(sc.get("voiceover", "") for sc in replaced.get("scenes") or [])}
        parts.append("The user threw this script away and wants a completely different one, not a variation: "
                     + json.dumps(old, ensure_ascii=False) + ". Pick a different situation, person, pain or benefit "
                     "from the brand profile, a different question and a different kind of hook.")
    return " ".join(parts)


class PicturesNeeded(RuntimeError):
    """These videos wait for pictures the user makes in ChatGPT (generation.picture_source = chatgpt). Nothing
    was spent on them yet; each is a draft with stage "pictures" until its pictures arrive."""

    def __init__(self, gen_ids: list[int]):
        super().__init__(f"waiting for ChatGPT pictures for video {', '.join(f'#{g}' for g in gen_ids)}")
        self.gen_ids = gen_ids


_PIC_SCENE = re.compile(r"^scene_(\d{2})\.\w+$")
_PIC_MSG = re.compile(r"^msg_(\d+)\.\w+$")


def pictures_dir(gen: Generation) -> Path:
    return Path(gen.workdir or data_dir() / "renders" / f"gen_{gen.id:04d}") / "pictures"


def assign_pictures(folder: Path, n_scenes: int) -> list[Path | None]:
    """Which received picture goes with which scene. A picture sent with a scene number (scene_03.jpg) belongs to
    that scene; the others (msg_<telegram message id>.jpg) fill the remaining scenes in the order they were sent."""
    out: list[Path | None] = [None] * n_scenes
    loose: list[tuple[int, Path]] = []
    for f in sorted(folder.glob("*")) if folder.exists() else []:
        if m := _PIC_SCENE.match(f.name):
            k = int(m.group(1)) - 1
            if 0 <= k < n_scenes:
                out[k] = f
        elif m := _PIC_MSG.match(f.name):
            loose.append((int(m.group(1)), f))
    free = iter([k for k in range(n_scenes) if out[k] is None])
    for _, f in sorted(loose):
        k = next(free, None)
        if k is None:
            break
        out[k] = f
    return out


def save_picture(gen_id: int, data: bytes, *, message_id: int, scene: int | None = None,
                 ext: str = ".jpg") -> list[Path | None]:
    """Store a picture the user sent for a video; `scene` (1-based) if they said which. Returns the assignment."""
    gen = get_generation(gen_id)
    if gen is None or not gen.script:
        raise ValueError(f"video #{gen_id} has no script")
    n = n_pictures(gen)
    folder = pictures_dir(gen)
    folder.mkdir(parents=True, exist_ok=True)
    if scene is not None:
        if not 1 <= scene <= n:
            what = "slide" if gen.kind == "carousel" else "scene"
            raise ValueError(f"there is no {what} {scene} (it has {n})")
        for old in folder.glob(f"scene_{scene:02d}.*"):
            old.unlink()
        name = f"scene_{scene:02d}{ext}"
    else:
        name = f"msg_{message_id:012d}{ext}"
    (folder / name).write_bytes(data)
    return assign_pictures(folder, n)


def clear_pictures(gen_id: int) -> None:
    gen = get_generation(gen_id)
    if gen is not None:
        shutil.rmtree(pictures_dir(gen), ignore_errors=True)


def n_pictures(gen: Generation) -> int:
    """How many pictures the user sends: one per scene of a video, one per slide of a carousel."""
    script = gen.script or {}
    return len(script.get("design_prompts") or []) if gen.kind == "carousel" else len(script.get("scenes") or [])


def picture_prompts(gen_id: int) -> list[str]:
    """One prompt per scene (or per carousel slide), ready to paste into ChatGPT."""
    gen = get_generation(gen_id)
    if gen is None or not gen.script:
        raise ValueError(f"video #{gen_id} has no script")
    if gen.kind == "carousel":
        return list(gen.script.get("design_prompts") or [])
    from middleman.generate import script as scr

    script = scr.VideoScript.model_validate(gen.script)
    look, people, vs = _look(gen)
    out = []
    for sc in script.scenes:
        who = scene_people(sc.visual_prompt, people, vs, sheet="attached character sheet")[0]
        out.append(f"Create a tall vertical picture (portrait, 9:16). {scene_image_prompt(sc.visual_prompt, look, who)} "
                   "Keep the main subject in the middle third (the sides get cropped), and keep the same characters, "
                   "faces, clothes and look as the other pictures in this chat.")
    return out


def picture_attachments(gen_id: int) -> list[list[Path]]:
    """Per prompt, the pictures to attach to it in ChatGPT: the user's real photo (carousel slides that show one),
    or the character sheets of the cast in that scene (a look with a fixed cast)."""
    gen = get_generation(gen_id)
    if gen is None or not gen.script:
        return []
    if gen.kind != "carousel":
        from middleman.generate import script as scr

        _, people, vs = _look(gen)
        scenes = scr.VideoScript.model_validate(gen.script).scenes
        return [[Path(p) for p in scene_people(sc.visual_prompt, people, vs)[1]] for sc in scenes]
    chosen = gen.script.get("design_photos") or {}
    pid = prj.resolve(gen.project_id)
    found = [photos.path(pid, int(chosen[str(k)])) if str(k) in chosen else None for k in range(n_pictures(gen))]
    return [[f] if f else [] for f in found]


def _look(gen: Generation) -> tuple[str, str, Any]:
    """(style words, people rules, visual style option) for a video's pictures. A look with a fixed cast sets the
    people per scene instead (scene_people)."""
    settings = get_settings()
    brand = prj.get_brand(prj.resolve(gen.project_id))
    vs = settings.generation.style(gen.style_key)
    look = (vs.prompt if vs and vs.prompt else brand.visual_style).strip().rstrip(".")
    people = brand.characters.strip().rstrip(".")
    if brand.recurring_character:
        people = f"{people}. Recurring character: {brand.recurring_character}".strip(". ")
    return look, people, vs


def scene_requests(gen: Generation, script: Any, voice_data: dict[str, Any], provider: Any,
                   pictures: list[Path | None], settings: Settings) -> list[Any]:
    """One clip request per scene, timed to the voiceover."""
    from middleman.generate import script as scr
    from middleman.generate.video import SceneRequest
    from middleman.generate.video.base import clip_seconds

    look, people, vs = _look(gen)
    requests = []
    for i, (sc, st) in enumerate(zip(script.scenes, voice_data["scene_times"])):
        dur = clip_seconds(st["end"] - st["start"], provider, settings.generation.min_clip_s, settings.generation.max_clip_s)
        who, sheets = scene_people(sc.visual_prompt, people, vs)
        requests.append(
            SceneRequest(
                index=i,
                image_prompt=scene_image_prompt(sc.visual_prompt, look, who),
                reference_images=sheets,
                motion_prompt=f"{sc.motion_prompt} {vs.motion_hint}".strip() if vs else sc.motion_prompt,
                image_endpoint=vs.image_endpoint if vs else None,
                image_args=dict(vs.image_args) if vs and vs.image_endpoint else None,
                duration_s=dur,
                key=f"mm-g{gen.id}-s{i}",
                image_path=str(pictures[i]) if i < len(pictures) and pictures[i] else None,
            )
        )
    limit = vs.max_prompt_chars if vs and vs.image_endpoint and provider.name == "higgsfield" else None
    if limit and any(len(r.image_prompt) > limit and not r.image_path for r in requests):
        fitted = scr.condense_prompts([r.image_prompt for r in requests], limit, generation_id=gen.id)
        for r, text in zip(requests, fitted):
            r.source_prompt, r.image_prompt = r.image_prompt, text
    return requests


def _same_voice(gen: Generation, script: Any) -> bool:
    """The stored voiceover was recorded for exactly these lines with this voice, and the file is still there."""
    v = gen.voice or {}
    return (bool(v.get("audio_path")) and Path(v["audio_path"]).is_file()
            and v.get("texts") == [sc.voiceover for sc in script.scenes] and v.get("voice_key") == gen.voice_key)


def produce(gen_id: int, *, dry_run: bool | None = None, notify: Notify = _log_notify,
            picture_source: str | None = None) -> Generation:
    """Voice -> scene clips -> assembled reel + cover from the generation's stored script.
    dry_run: None keeps the provider chosen when the script was written; True/False switches to test/real.
    picture_source: overrides settings generation.picture_source for this video ("ai" or "chatgpt"). With
    chatgpt and a real provider, a video whose pictures have not all arrived stops before anything is spent
    (PicturesNeeded); pictures that did arrive are animated instead of generated (any provider)."""
    from middleman.generate import assemble, captions, cover, fonts
    from middleman.generate import script as scr
    from middleman.generate import voice as vo
    from middleman.generate.video import generate_scenes, get_provider

    settings = get_settings()
    gen = get_generation(gen_id)
    if gen is None:
        raise ValueError(f"video #{gen_id} not found")
    if gen.status not in ("draft", "failed", "running") or not gen.script:
        raise ValueError(f"video #{gen_id} is not waiting to be made (status {gen.status})")
    if gen.kind == "carousel":
        return finish_carousel(gen_id, picture_source=picture_source, notify=notify)
    if dry_run is not None:
        gen.provider = "stub" if dry_run else settings.generation.video_provider
    provider_name = gen.provider
    source = picture_source or settings.generation.picture_source
    pictures = assign_pictures(pictures_dir(gen), len((gen.script or {}).get("scenes") or [])) \
        if source == "chatgpt" else []
    if source == "chatgpt" and provider_name != "stub" and (not pictures or None in pictures):
        _update(gen_id, status="draft", stage="pictures", provider=provider_name)
        raise PicturesNeeded([gen_id])
    _update(gen_id, status="running", stage="voice", provider=provider_name, error=None)
    parent = get_generation(gen.parent_id) if gen.parent_id else None
    brand = prj.get_brand(prj.resolve(gen.project_id))
    script = scr.VideoScript.model_validate(gen.script)
    work = Path(gen.workdir or data_dir() / "renders" / f"gen_{gen_id:04d}")
    work.mkdir(parents=True, exist_ok=True)
    mode = gen.mode

    try:
        # ---- voice (reuse the parent's when only the visuals are regenerated)
        if mode == "regen_video" and parent and parent.voice and Path(parent.voice.get("audio_path", "")).exists():
            shutil.copy(parent.voice["audio_path"], work / "voice.mp3")
            voice_data = dict(parent.voice, audio_path=str(work / "voice.mp3"))
        elif _same_voice(gen, script):  # an earlier try of this video already recorded it
            notify("Voiceover already recorded, reused.")
            voice_data = dict(gen.voice or {})
        else:
            notify("Recording voiceover...")
            option = settings.voice.option(gen.voice_key)
            voice_data = vo.synthesize([sc.voiceover for sc in script.scenes],
                                       option.voice_id if option else brand.voice_id, work / "voice.mp3",
                                       generation_id=gen_id, model_id=option.model_id if option else None).to_dict()
            voice_data.update(texts=[sc.voiceover for sc in script.scenes], voice_key=gen.voice_key)
        _update(gen_id, voice=voice_data, stage="video")

        # ---- scene clips
        provider = get_provider(provider_name, settings)
        requests = scene_requests(gen, script, voice_data, provider, pictures, settings)
        results = generate_scenes(
            provider, requests, work / "scenes",
            daily_budget_usd=settings.generation.daily_budget_usd,
            parallel=settings.generation.parallel_scenes,
            generation_id=gen_id, notify=notify,
        )
        _update(gen_id, scene_clips=[r.to_dict() for r in results], stage="assemble")

        # ---- assemble
        notify("Editing the final video...")
        r = settings.render
        clips = []
        for res, st in zip(results, voice_data["scene_times"]):
            clips.append(assemble.normalize_clip(res.clip_path, st["end"] - st["start"], work / f"norm_{res.index:02d}.mp4", r))
        base = assemble.concat_clips(clips, work / "visuals.mp4")
        states = captions.build_states(
            voice_data["words"], voice_data["scene_times"], [sc.on_screen_text for sc in script.scenes],
            voice_data["duration"], hook_text=script.cover_text,
        )
        # One font for the whole video, chosen so it can draw every letter (e.g. Kyrgyz Ү Ө Ң).
        all_text = " ".join([w["text"] for w in voice_data["words"]]
                            + [sc.on_screen_text or "" for sc in script.scenes] + [script.cover_text or ""])
        font = fonts.pick_font(r.font_path, all_text)
        cap = captions.write_caption_track(states, work / "captions", r.width, r.height,
                                           highlight=r.caption_highlight_color, font_path=font)
        final = assemble.render_final(base, work / "voice.mp3", cap, work / "final.mp4", voice_data["duration"], r,
                                      music=assemble.pick_music(r))
        cover_path, _thumb = cover.make_cover(base, min(1.0, voice_data["duration"] / 3), script.cover_text,
                                             work / "cover.jpg", font_path=font)
        _update(gen_id, status="ready", stage="done", video_path=str(final), cover_path=str(cover_path))
    except Exception as e:
        _update(gen_id, status="failed", error=f"{type(e).__name__}: {e}"[:1000])
        raise
    result = get_generation(gen_id)
    assert result is not None
    return result


def scene_image_prompt(visual_prompt: str, look: str, people: str = "") -> str:
    """Style first (stylized models follow the start of the prompt most), then the scene, then the people rules."""
    parts = [look, visual_prompt.strip().rstrip(".")]
    if people:
        parts.append(f"Any people shown: {people}")
    return ". ".join(x for x in parts if x) + ". Vertical 9:16 composition, no text, no letters, no logos."


def cast_in(text: str, vs: Any) -> list[Any]:
    """The look's cast members a picture prompt names (whole word, any case), in cast order."""
    if not vs or not vs.cast:
        return []
    return [c for c in vs.cast if re.search(rf"\b{re.escape(c.name)}\b", text, re.IGNORECASE)]


def cast_people(members: list[Any], sheet: str = "reference image") -> str:
    """People rules for a picture of these cast members; the k-th sheet sent with it is the k-th member's."""
    return "; ".join(f"{c.name} is {sheet} {k}: exactly the same face, hair and clothes as there ({c.look})"
                     for k, c in enumerate(members, 1))


def scene_people(visual_prompt: str, people: str, vs: Any, sheet: str = "reference image") -> tuple[str, list[str]]:
    """(people rules, cast sheet paths) for one scene's picture. Without a fixed cast: the brand's people rules
    and no sheets. With one: the members the prompt names, and only their sheets (a scene naming nobody gets
    none, so nobody is added to a close-up of a phone)."""
    if not vs or not vs.cast:
        return people, []
    members = cast_in(visual_prompt, vs)
    return cast_people(members, sheet), [str(c.sheet_path()) for c in members]


def cast_rules(vs: Any) -> str:
    """What the script writer is told about a look's fixed cast (it replaces the brand's character rules)."""
    names = " and ".join(c.name for c in vs.cast)
    who = "; ".join(f"{c.name}: {c.look}" for c in vs.cast)
    return (f"The only people in this video are {names} ({who}). Every visual prompt that shows a person names them "
            f"by name ({names}), one or more per scene as the story needs; a scene with nobody in it names nobody. "
            "No other people in focus. These names are only for the pictures: never say or write them in the "
            "voiceover, on-screen text or caption.")


def brand_for_video(brand: Brand, voice_key: str | None, style_key: str | None = None) -> Brand:
    """The brand profile as the script writer should see it for this video: the voice's language and the
    chosen visual style (and its fixed cast, if it has one)."""
    settings = get_settings()
    update: dict[str, Any] = {}
    if option := settings.voice.option(voice_key):
        update["language"] = option.language
    vs = settings.generation.style(style_key)
    if vs and vs.prompt:
        update["visual_style"] = vs.prompt
    if vs and vs.cast:
        update |= {"characters": cast_rules(vs), "recurring_character": None}
    return brand.model_copy(update=update) if update else brand


brand_for_voice = brand_for_video


def last_style(project_id: int | None) -> str:
    """The style the project used last (new scripts start with it)."""
    from middleman.db import get_state

    key = get_state(f"style.{prj.resolve(project_id)}")
    settings = get_settings()
    return key if settings.generation.style(key) else settings.generation.default_style


def set_style(gen_id: int, style_key: str, notify: Notify = _log_notify) -> Generation:
    """Change the look of a draft: its scene pictures are rewritten for the new style."""
    from middleman.db import set_state

    settings = get_settings()
    gen = get_generation(gen_id)
    vs = settings.generation.style(style_key)
    if gen is None or gen.status not in ("draft", "failed"):
        raise ValueError(f"video #{gen_id} is not a script waiting for review")
    if vs is None:
        raise ValueError(f"unknown style {style_key}")
    _update(gen_id, style_key=style_key)
    set_state(f"style.{prj.resolve(gen.project_id)}", style_key)
    look = vs.prompt or prj.get_brand(prj.resolve(gen.project_id)).visual_style
    cast = f" {cast_rules(vs)} Recast every person in the scenes as one of them." if vs.cast else ""
    return edit_script(gen_id, f"Change the visual style of every scene to: {look}. Rewrite each visual_prompt "
                               f"and motion_prompt for that style, keeping the same subjects, actions and staging.{cast} "
                               f"Do not change the words (voiceover, on-screen text, caption) or the number of scenes.",
                       notify, visuals_only=True)


def set_characters(project_id: int | None, text: str, gen_id: int | None = None,
                   notify: Notify = _log_notify) -> Generation | None:
    """Save how people in this project's videos look; if a draft is open, update its scenes to match."""
    pid = prj.resolve(project_id)
    brand = prj.get_brand(pid)
    prj.save_brand(pid, brand.model_copy(update={"characters": text.strip()}))
    gen = get_generation(gen_id) if gen_id else None
    if gen is None or gen.status not in ("draft", "failed"):
        return None
    return edit_script(gen_id, f"People in the videos must look like this: {text.strip()}. Update every visual_prompt "  # type: ignore[arg-type]
                               "that shows people to match (clothing, appearance, details). Change nothing else.",
                       notify, visuals_only=True)


def set_voice(gen_id: int, voice_key: str, notify: Notify = _log_notify) -> Generation:
    """Change the voice of a draft; if the language changes, the script is translated first."""
    from middleman.config import LANGUAGE_NAMES

    settings = get_settings()
    gen = get_generation(gen_id)
    new = settings.voice.option(voice_key)
    if gen is None or gen.status not in ("draft", "failed"):
        raise ValueError(f"video #{gen_id} is not a script waiting for review")
    if new is None:
        raise ValueError(f"unknown voice {voice_key}")
    old = settings.voice.option(gen.voice_key)
    old_lang = old.language if old else prj.get_brand(prj.resolve(gen.project_id)).language
    _update(gen_id, voice_key=voice_key)
    if new.language != old_lang:
        name = LANGUAGE_NAMES.get(new.language, new.language)
        return edit_script(gen_id, f"Translate the whole script into natural spoken {name}: every voiceover, "
                                   f"on-screen text, hook_line, cover_text, title and the caption. Keep the meaning, "
                                   f"scenes and length; leave visual and motion prompts in English.", notify)
    result = get_generation(gen_id)
    assert result is not None
    return result


_SCENE_EDIT = re.compile(r"^\s*(\d{1,2})\s*[:.)]\s*(.+)$")


def parse_scene_edits(text: str) -> dict[int, str]:
    """Lines like '2: new words' replace scene 2's voiceover word for word. {} if the text is not only that."""
    lines = [ln for ln in text.strip().splitlines() if ln.strip()]
    found = {int(m.group(1)): m.group(2).strip() for ln in lines if (m := _SCENE_EDIT.match(ln))}
    return found if found and len(found) == len(lines) else {}


def edit_script(gen_id: int, request: str, notify: Notify = _log_notify, *, visuals_only: bool = False) -> Generation:
    """Apply the user's change to a script. A draft is changed in place; a finished video gets a new draft
    (its own number) so the original stays as it was. Nothing is spent on voice or video here.
    visuals_only: only the scenes' visual and motion prompts may change (a new style or new people); the words,
    the scenes and everything else stay exactly as they were, whatever the rewrite returns."""
    from middleman.generate import script as scr

    gen = get_generation(gen_id)
    if gen is None or not gen.script:
        raise ValueError(f"video #{gen_id} has no script")
    pid = prj.resolve(gen.project_id)
    brand = brand_for_video(prj.get_brand(pid), gen.voice_key, gen.style_key)
    if gen.status in ("draft", "failed"):
        target = gen_id
    else:
        with session() as s:
            draft = Generation(project_id=pid, playbook_id=gen.playbook_id, parent_id=gen.id, mode="edit",
                               provider=gen.provider, status="draft", stage="review", script=dict(gen.script),
                               source_post_id=gen.source_post_id, voice_key=gen.voice_key,
                               style_key=gen.style_key)
            s.add(draft)
            s.commit()
            s.refresh(draft)
            target = draft.id  # type: ignore[assignment]
        work = data_dir() / "renders" / f"gen_{target:04d}"
        work.mkdir(parents=True, exist_ok=True)
        _update(target, workdir=str(work))
    script = scr.VideoScript.model_validate(gen.script)
    extra = {k: v for k, v in gen.script.items() if k in ("remake_of", "own", "user_text", "chosen_format")}
    target_s = float(gen.script.get("target_s") or get_settings().generation.target_duration_s)
    own = bool(gen.script.get("own"))
    wpm = speaking_pace(gen.voice_key, brand.language)
    direct = parse_scene_edits(request)
    if direct:
        bad = [n for n in direct if not 1 <= n <= len(script.scenes)]
        if bad:
            raise ValueError(f"there is no scene {bad[0]} (the script has {len(script.scenes)})")
        for n, words in direct.items():
            script.scenes[n - 1].voiceover = words
        if 1 in direct:
            script.hook_line = direct[1].split(". ")[0][:200]
    else:
        notify("Rewriting the script...")
        terms = project_competitor_terms(pid)
        if gen.source_post_id:
            with session() as s:
                src = s.get(Post, gen.source_post_id)
                if src:
                    terms = guard.clean_terms(terms + competitor_terms([src.account_id], brand), brand)
        before = script
        script = scr.revise_script(script, brand, request, avoid_terms=terms, generation_id=target,
                                   keep_scenes=scr.OWN_MAX_SCENES if own else 0)
        if visuals_only:
            script = _only_visuals(before, script)
        script = _checked_script(script, {}, brand, terms, target, notify, wpm=wpm, target_s=target_s)
    if own:  # the user's own script: its length is whatever they made it
        from middleman.generate import craft

        target_s = max(10.0, round(craft.review(script, wpm=wpm, target_s=target_s,
                                                max_clip_s=get_settings().generation.max_clip_s).seconds))
    extra |= craft_data(script, brand.language, wpm, target_s)  # the user's edit stands; the numbers are refreshed
    _update(target, script=script.model_dump() | extra, status="draft", stage="review")
    result = get_generation(target)
    assert result is not None
    return result


def _only_visuals(before: Any, after: Any) -> Any:
    """`before` with each scene's visual and motion prompt taken from `after` (same scene number)."""
    out = before.model_copy(deep=True)
    for old, new in zip(out.scenes, after.scenes):
        old.visual_prompt = new.visual_prompt or old.visual_prompt
        old.motion_prompt = new.motion_prompt or old.motion_prompt
    return out


class ScriptRejected(RuntimeError):
    """The script still mentions competitor details after a rewrite; nothing was spent on voice or video."""


def speaking_pace(voice_key: str | None, language: str) -> float:
    """Words a minute the voice really reads: the median of the last voiced videos with the same voice (else the
    same language), once there are 3; until then the starting value from settings. Measured on the spoken words
    only (first word to last), with the written pauses taken out, so it matches craft.seconds()."""
    from middleman.generate import craft

    g = get_settings().generation
    with session() as s:
        gens = list(s.exec(select(Generation).order_by(col(Generation.id).desc()).limit(300)))
    by_voice: list[float] = []
    by_lang: list[float] = []
    for gen in gens:
        words = (gen.voice or {}).get("words") or []
        scenes = (gen.script or {}).get("scenes") or []
        if len(words) < 10 or not scenes:
            continue
        texts = [x.get("voiceover") or "" for x in scenes]
        spoken = float(words[-1]["end"]) - float(words[0]["start"])
        spoken -= sum(craft.pauses(t) for t in texts) * g.pause_s
        if spoken <= 3:
            continue
        pace = craft.count_words(" ".join(texts)) / spoken * 60
        if not 60 <= pace <= 260:
            continue
        if voice_key and gen.voice_key == voice_key:
            by_voice.append(pace)
        if (gen.script or {}).get("language") == language:
            by_lang.append(pace)
    for sample in (by_voice, by_lang):
        if len(sample) >= 3:
            sample = sorted(sample[:15])
            return round(sample[len(sample) // 2], 1)
    return g.wpm_for(language)


def craft_data(script: Any, language: str, wpm: float, target_s: float) -> dict[str, Any]:
    """What is stored next to a script: its language, target length and the craft measurements."""
    from middleman.generate import craft

    g = get_settings().generation
    report = craft.review(script, wpm=wpm, target_s=target_s, max_clip_s=g.max_clip_s, pause_s=g.pause_s)
    return {"language": language, "target_s": target_s, "craft": report.to_dict()}


def _crafted(script: Any, playbook: dict[str, Any], brand: Brand, terms: list[str], gen_id: int, notify: Notify,
             *, wpm: float, target_s: float, only_hook: bool = False) -> Any:
    """Check the draft against the script craft (length, hook, one clip per scene). If it breaks a rule, one
    rewrite; the version with fewer problems is kept. Never fails the video: the numbers show in the preview.
    only_hook: a new hook on an existing body; only the hook's problems count."""
    from middleman.generate import craft
    from middleman.generate import script as scr

    g = get_settings().generation

    def problems(sc: Any) -> list[str]:
        r = craft.review(sc, wpm=wpm, target_s=target_s, max_clip_s=g.max_clip_s, pause_s=g.pause_s)
        return r.hook_problems if only_hook else r.problems

    found = problems(script)
    if not found:
        return script
    notify("Tightening the script: " + "; ".join(found)[:300])
    log.info("generation %s: craft problems %s", gen_id, found)
    try:
        fixed = scr.fix_craft(script, playbook, brand, found, avoid_terms=terms, generation_id=gen_id,
                              wpm=wpm, target_s=target_s)
    except Exception as e:  # noqa: BLE001  the first draft is still usable
        log.warning("generation %s: craft rewrite failed: %s", gen_id, e)
        return script
    return fixed if len(problems(fixed)) < len(found) else script


def _checked_script(script: Any, playbook: dict[str, Any], brand: Brand, terms: list[str], gen_id: int,
                    notify: Notify, *, wpm: float | None = None, target_s: float | None = None) -> Any:
    """Make sure no competitor names or contact details reach the video. Runs before voice/video are paid for."""
    from middleman.generate import script as scr

    leaks = guard.check_script(script, terms, brand)
    if not leaks:
        return script
    notify(f"Script mentioned {', '.join(sorted({lk.value for lk in leaks}))[:200]}; rewriting without it...")
    log.info("generation %s: script leaks %s", gen_id, [str(lk) for lk in leaks])
    script = scr.fix_script(script, playbook, brand, [str(lk) for lk in leaks], avoid_terms=terms, generation_id=gen_id,
                            wpm=wpm, target_s=target_s)
    leaks = guard.check_script(script, terms, brand)
    if leaks:
        raise ScriptRejected("the script still mentions " + "; ".join(str(lk) for lk in leaks[:8])
                             + ". Nothing was spent on voice or video. Try again, or adjust the brand profile.")
    return script


def record_decision(gen_id: int, decision: str, note: str | None = None) -> None:
    _update(gen_id, decision=decision, decision_note=note)


def run(
    handles: list[str] | None = None,
    *,
    dry_run: bool = False,
    count: int | None = None,
    skip_analysis: bool = False,
    notify: Notify = _log_notify,
    project_id: int | None = None,
) -> list[Generation]:
    """Full pipeline for one project (the active one by default). Returns the generated videos."""
    pid = prj.resolve(project_id)
    if not skip_analysis:
        reports = analyze_accounts(handles, notify, project_id=pid)
        update_playbook(handles, reports, notify, project_id=pid)
    n = count or get_settings().generation.videos_per_run
    gens, waiting = [], []
    for i in range(n):
        if n > 1:
            notify(f"Video {i + 1}/{n}")
        try:
            gens.append(generate_video(dry_run=dry_run, notify=notify, project_id=pid))
        except PicturesNeeded as e:
            waiting += e.gen_ids
    if waiting:
        raise PicturesNeeded(waiting)
    return gens
