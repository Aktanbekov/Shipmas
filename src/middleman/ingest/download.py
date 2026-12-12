"""Download post videos: direct file URL first, yt-dlp on the page URL as fallback."""

from __future__ import annotations

import logging
from pathlib import Path

import httpx

from middleman.media import probe

log = logging.getLogger(__name__)

_HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko)"}


class DownloadError(RuntimeError):
    pass


def _valid(path: Path) -> bool:
    if not path.exists() or path.stat().st_size < 10_000:
        return False
    try:
        return probe(path).duration > 0
    except Exception:  # noqa: BLE001
        return False


def _direct(url: str, dest: Path) -> bool:
    try:
        with httpx.stream("GET", url, headers=_HEADERS, follow_redirects=True, timeout=120) as r:
            r.raise_for_status()
            with dest.open("wb") as f:
                for chunk in r.iter_bytes(1 << 16):
                    f.write(chunk)
        return _valid(dest)
    except (httpx.HTTPError, OSError) as e:
        log.info("direct download failed for %s: %s", url[:80], e)
        return False


def _ytdlp(page_url: str, dest: Path) -> bool:
    import yt_dlp

    opts = {
        "outtmpl": str(dest.with_suffix(".%(ext)s")),
        "format": "mp4/bestvideo*+bestaudio/best",
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([page_url])
    except Exception as e:  # noqa: BLE001
        log.info("yt-dlp failed for %s: %s", page_url, e)
        return False
    if not dest.exists():
        for cand in dest.parent.glob(dest.stem + ".*"):
            if cand.suffix in {".mp4", ".mov", ".webm", ".mkv"}:
                cand.rename(dest)
                break
    return _valid(dest)


def download_video(video_url: str | None, page_url: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if _valid(dest):
        return dest
    if video_url and _direct(video_url, dest):
        return dest
    if page_url and _ytdlp(page_url, dest):
        return dest
    raise DownloadError(f"could not download {page_url or video_url}")
