"""TikTok via Apify clockworks actors."""

from __future__ import annotations

import re
from typing import Any

from middleman.config import get_settings
from middleman.ingest.apify import ScrapedPost, _dig, _dt, _float, _int, run_actor


def normalize(item: dict[str, Any]) -> ScrapedPost | None:
    post_id = item.get("id")
    if not post_id:
        return None
    media_urls = item.get("mediaUrls") or []
    video_meta = item.get("videoMeta") or {}
    music = item.get("musicMeta") or {}
    return ScrapedPost(
        platform="tiktok",
        platform_post_id=str(post_id),
        handle=str(_dig(item, "authorMeta", "name") or ""),
        url=item.get("webVideoUrl") or "",
        caption=item.get("text") or "",
        hashtags=[h.get("name") for h in item.get("hashtags") or [] if isinstance(h, dict) and h.get("name")],
        sound_name=" - ".join(x for x in [music.get("musicName"), music.get("musicAuthor")] if x) or None,
        sound_id=str(music["musicId"]) if music.get("musicId") else None,
        sound_original=music.get("musicOriginal"),
        posted_at=_dt(item.get("createTimeISO") or item.get("createTime")),
        duration_s=_float(video_meta.get("duration")),
        views=_int(item.get("playCount")) or 0,
        likes=_int(item.get("diggCount")) or 0,
        comments=_int(item.get("commentCount")) or 0,
        shares=_int(item.get("shareCount")),
        saves=_int(item.get("collectCount")),
        video_url=(media_urls[0] if media_urls else None) or video_meta.get("downloadAddr"),
        cover_url=video_meta.get("coverUrl") or video_meta.get("originalCoverUrl"),
        followers=_int(_dig(item, "authorMeta", "fans")),
    )


def scrape_profile(handle: str, limit: int | None = None) -> list[ScrapedPost]:
    """Stats of the newest `limit` videos. Video files are not downloaded here (a paid add-on per video);
    `fetch_video_files` gets them for the few videos picked for analysis."""
    cfg = get_settings().ingest
    n = limit or cfg.posts_per_account
    items = run_actor(
        cfg.tiktok_actor,
        {
            "profiles": [handle],
            "resultsPerPage": n,
            "profileScrapeSections": ["videos"],
            "profileSorting": "latest",
            "excludePinnedPosts": True,
            "shouldDownloadVideos": False,
        },
        max_items=n,
        purpose=f"tiktok profile @{handle}",
    )
    posts = [p for p in (normalize(i) for i in items) if p]
    return [p for p in posts if not p.handle or p.handle.lower() == handle.lower()]


def scrape_posts(post_urls: list[str]) -> list[ScrapedPost]:
    """Stats of specific videos (links), e.g. one the user pasted."""
    if not post_urls:
        return []
    cfg = get_settings().ingest
    items = run_actor(cfg.tiktok_actor, {"postURLs": post_urls, "resultsPerPage": len(post_urls),
                                         "shouldDownloadVideos": False},
                      max_items=len(post_urls), purpose=f"tiktok videos by link x{len(post_urls)}")
    return [p for p in (normalize(i) for i in items) if p]


def fetch_video_files(post_urls: list[str]) -> dict[str, str]:
    """Video files stored by Apify for these posts: {platform_post_id: file URL}."""
    if not post_urls:
        return {}
    cfg = get_settings().ingest
    items = run_actor(
        cfg.tiktok_actor,
        {"postURLs": post_urls, "resultsPerPage": len(post_urls), "shouldDownloadVideos": True},
        max_items=len(post_urls),
        purpose=f"tiktok video files x{len(post_urls)}",
    )
    out: dict[str, str] = {}
    for it in items:
        media = it.get("mediaUrls") or []
        if it.get("id") and media:
            out[str(it["id"])] = media[0]
    return out


def scrape_comments(post_urls: list[str], per_post: int) -> dict[str, list[dict[str, Any]]]:
    """Top comments per post URL: {url: [{text, likes}]}."""
    if not post_urls:
        return {}
    cfg = get_settings().ingest
    items = run_actor(
        cfg.tiktok_comments_actor,
        {"postURLs": post_urls, "commentsPerPost": per_post, "maxRepliesPerComment": 0},
        max_items=per_post * len(post_urls),
        purpose=f"tiktok comments x{len(post_urls)}",
    )
    out: dict[str, list[dict[str, Any]]] = {}
    for it in items:
        url = it.get("videoWebUrl") or ""
        text = it.get("text")
        if url and text:
            out.setdefault(url, []).append({"text": text, "likes": _int(it.get("diggCount")) or 0})
    for url in out:
        out[url].sort(key=lambda c: c["likes"], reverse=True)
    return out


def _stems(text: str) -> set[str]:
    """Word starts that survive endings (Russian/Kyrgyz cases, English plurals): 'границей' -> 'грани'."""
    return {w[:5] for w in re.findall(r"\w+", text.lower()) if len(w) >= 4 and not w.isdigit()}


def relevant(post: ScrapedPost, queries: list[str]) -> bool:
    """The caption or hashtags share a word with one of the searches. TikTok's search fills thin niches with
    unrelated viral videos; this drops them."""
    text = f"{post.caption or ''} {' '.join(post.hashtags)}".lower()
    words = set(re.findall(r"\w+", text))
    return any(any(w.startswith(stem) for w in words) for q in queries for stem in _stems(q))


def search_videos(hashtags: list[str], per_tag: int = 10, *, timeout_s: int = 120) -> list[ScrapedPost]:
    """Top videos of a niche: the most popular videos of each hashtag (TikTok's keyword search returns unrelated
    viral videos, measured 2026-12-12), unrelated ones dropped, most viewed first, deduplicated. Stats only."""
    tags = [re.sub(r"[\s#]+", "", h) for h in hashtags if h and h.strip()]
    tags = [t for t in tags if t][:5]
    if not tags:
        return []
    cfg = get_settings().ingest
    items = run_actor(
        cfg.tiktok_actor,
        {
            "hashtags": tags,
            "resultsPerPage": per_tag,
            "excludePinnedPosts": True,
            "shouldDownloadVideos": False,
            "shouldDownloadCovers": False,
        },
        max_items=per_tag * len(tags),
        purpose=f"tiktok niche hashtags ({len(tags)})",
        timeout_s=timeout_s,
    )
    seen: set[str] = set()
    posts: list[ScrapedPost] = []
    for post in (normalize(i) for i in items):
        if post and post.platform_post_id not in seen and post.url and relevant(post, tags):
            seen.add(post.platform_post_id)
            posts.append(post)
    return sorted(posts, key=lambda p: p.views, reverse=True)
