"""Instagram Reels via Apify actors."""

from __future__ import annotations

import re
from typing import Any

from middleman.config import get_settings
from middleman.ingest.apify import ScrapedPost, _dt, _float, _int, run_actor


def normalize(item: dict[str, Any]) -> ScrapedPost | None:
    post_id = item.get("id") or item.get("shortCode")
    if not post_id or item.get("error"):
        return None
    music = item.get("musicInfo") or {}
    song = music.get("song_name") or music.get("title") or music.get("songName")
    artist = music.get("artist_name") or music.get("artist") or music.get("artistName")
    original = music.get("uses_original_audio")
    if original is None:
        original = music.get("usesOriginalAudio")
    views = _int(item.get("videoPlayCount")) or _int(item.get("videoViewCount")) or 0
    hashtags = item.get("hashtags") or re.findall(r"#(\w+)", item.get("caption") or "")
    likes = _int(item.get("likesCount"))
    owner = str(item.get("ownerUsername") or "").lower()
    return ScrapedPost(
        platform="instagram",
        platform_post_id=str(post_id),
        handle=str(item.get("ownerUsername") or ""),
        url=item.get("url") or (f"https://www.instagram.com/reel/{item['shortCode']}/" if item.get("shortCode") else ""),
        caption=item.get("caption") or "",
        hashtags=[str(h).lstrip("#") for h in hashtags],
        sound_name=" - ".join(x for x in [song, artist] if x) or None,
        sound_id=str(music.get("audio_id") or music.get("audioId") or "") or None,
        sound_original=original,
        posted_at=_dt(item.get("timestamp")),
        duration_s=_float(item.get("videoDuration")),
        views=views,
        likes=-1 if likes is None or likes < 0 else likes,  # IG returns -1 when likes are hidden
        comments=_int(item.get("commentsCount")) or 0,
        shares=_first_int(item, "sharesCount", "shareCount", "reshareCount"),
        saves=None,
        video_url=item.get("videoUrl"),
        cover_url=item.get("displayUrl"),
        followers=None,
        comments_sample=_listing_comments(item.get("latestComments"), owner),
    )


def _first_int(item: dict[str, Any], *keys: str) -> int | None:
    for k in keys:
        v = _int(item.get(k))
        if v is not None:
            return v
    return None


def _listing_comments(raw: Any, owner: str, limit: int = 20) -> list[dict[str, Any]]:
    """Comments the reel listing already includes (free), most-liked first, without the creator's own replies."""
    out = []
    for c in raw or []:
        if not isinstance(c, dict) or not c.get("text"):
            continue
        if owner and str(c.get("ownerUsername") or "").lower() == owner:
            continue
        out.append({"text": str(c["text"]), "likes": _int(c.get("likesCount")) or 0})
    out.sort(key=lambda c: c["likes"], reverse=True)
    return out[:limit]


def scrape_profile(handle: str, limit: int | None = None) -> list[ScrapedPost]:
    """Stats (and a few comments) of the newest `limit` reels. No video files are downloaded here."""
    cfg = get_settings().ingest
    n = limit or cfg.posts_per_account
    run_input: dict[str, Any] = {"username": [handle], "resultsLimit": n, "skipPinnedPosts": True}
    if cfg.instagram_shares:
        run_input["includeSharesCount"] = True
    items = run_actor(cfg.instagram_actor, run_input, max_items=n, purpose=f"instagram reels @{handle}")
    return [p for p in (normalize(i) for i in items) if p]


def scrape_posts(post_urls: list[str]) -> list[ScrapedPost]:
    """Stats of specific reels (links), e.g. one the user pasted."""
    if not post_urls:
        return []
    cfg = get_settings().ingest
    items = run_actor(cfg.instagram_actor, {"username": post_urls, "skipPinnedPosts": False},
                      max_items=len(post_urls), purpose=f"instagram reels by link x{len(post_urls)}")
    return [p for p in (normalize(i) for i in items) if p]


def fetch_video_links(post_urls: list[str]) -> dict[str, str]:
    """Fresh video links for these reels (Instagram's links expire): {platform_post_id: video URL}."""
    if not post_urls:
        return {}
    cfg = get_settings().ingest
    items = run_actor(cfg.instagram_actor, {"username": post_urls, "skipPinnedPosts": False},
                      max_items=len(post_urls), purpose=f"instagram video links x{len(post_urls)}")
    out: dict[str, str] = {}
    for it in items:
        p = normalize(it)
        if p and p.video_url:
            out[p.platform_post_id] = p.video_url
    return out


def _shortcode(url: str) -> str | None:
    m = re.search(r"/(?:reel|p|tv)/([A-Za-z0-9_-]+)", url or "")
    return m.group(1) if m else None


def scrape_comments(post_urls: list[str], per_post: int) -> dict[str, list[dict[str, Any]]]:
    if not post_urls:
        return {}
    cfg = get_settings().ingest
    items = run_actor(
        cfg.instagram_comments_actor,
        {"directUrls": post_urls, "resultsLimit": per_post},
        max_items=per_post * len(post_urls),
        purpose=f"instagram comments x{len(post_urls)}",
    )
    by_code = {_shortcode(u): u for u in post_urls}
    out: dict[str, list[dict[str, Any]]] = {}
    for it in items:
        url = it.get("postUrl") or it.get("inputUrl") or ""
        target = by_code.get(_shortcode(url)) if url else None
        if target is None and len(post_urls) == 1:
            target = post_urls[0]
        text = it.get("text")
        if target and text:
            out.setdefault(target, []).append({"text": text, "likes": _int(it.get("likesCount")) or 0})
    for url in out:
        out[url].sort(key=lambda c: c["likes"], reverse=True)
    return out
