from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path

from fontTools.ttLib import TTFont
from PIL import ImageFont

log = logging.getLogger(__name__)

BUNDLED = Path(__file__).resolve().parents[1] / "assets" / "fonts" / "Inter-Black.ttf"

# Ordered by preference. The bundled Inter Black (free, OFL) comes first, so a video looks the same on a Mac and on
# the server, and it draws Kyrgyz/Kazakh letters (Ү Ө Ң), which Arial Black can't. System fonts are fallbacks;
# `pick_font` skips any font that can't draw every character of the text.
CANDIDATES = [
    str(BUNDLED),
    "/System/Library/Fonts/Supplemental/Arial Black.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Verdana Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
]


@lru_cache
def _charset(path: str) -> frozenset[int]:
    try:
        with TTFont(path, lazy=True, fontNumber=0) as f:
            return frozenset((f.getBestCmap() or {}).keys())
    except Exception:  # noqa: BLE001 - unreadable font: treat as covering nothing
        log.warning("could not read font cmap: %s", path)
        return frozenset()


def covers(path: str, text: str) -> bool:
    cs = _charset(path)
    return all(ord(c) in cs for c in set(text) if not c.isspace())


def pick_font(preferred: str | None = None, text: str = "") -> str | None:
    """First existing font (preferred, then CANDIDATES) that can draw every character in `text`.

    Upper-case is checked too, since captions are upper-cased. Falls back to the first
    existing font when none covers everything."""
    text = text + text.upper()
    existing = [p for p in ([preferred] if preferred else []) + CANDIDATES if p and Path(p).exists()]
    for p in existing:
        if covers(p, text):
            return p
    if existing:
        missing = sorted({c for c in text if not c.isspace() and ord(c) not in _charset(existing[0])})
        log.warning("no font covers all characters; missing %s in %s", "".join(missing[:20]), existing[0])
        return existing[0]
    return None


@lru_cache
def font_path(preferred: str | None = None) -> str | None:
    return pick_font(preferred)


@lru_cache(maxsize=64)
def load_font(size: int, preferred: str | None = None) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    path = font_path(preferred)
    if path:
        return ImageFont.truetype(path, size)
    return ImageFont.load_default(size=size)
