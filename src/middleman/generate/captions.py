"""Burned-in captions without libass.

We compute every distinct overlay state over time (hook/scene text + the current
subtitle chunk with the spoken word highlighted), render each state once as a
transparent PNG with Pillow, and write an ffconcat file that plays them with the
right durations. ffmpeg then overlays that single image stream onto the video.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from middleman.generate.fonts import load_font

_PUNCT_END = re.compile(r"[.,!?;:…]$")


@dataclass(frozen=True)
class State:
    top: str | None  # hook / scene overlay text
    top_is_hook: bool
    chunk: tuple[str, ...]  # subtitle words on screen
    active: int | None  # index into chunk of the word being spoken


def chunk_words(words: list[dict[str, Any]], max_words: int = 3, max_chars: int = 22) -> list[list[dict[str, Any]]]:
    chunks: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    for w in words:
        candidate = " ".join(x["text"] for x in cur + [w])
        if cur and (len(cur) >= max_words or len(candidate) > max_chars):
            chunks.append(cur)
            cur = []
        cur.append(w)
        if _PUNCT_END.search(w["text"]):
            chunks.append(cur)
            cur = []
    if cur:
        chunks.append(cur)
    return chunks


def build_states(
    words: list[dict[str, Any]],
    scene_times: list[dict[str, float]],
    scene_texts: list[str],
    total: float,
    *,
    hook_text: str = "",
    hook_min_s: float = 2.5,
) -> list[tuple[float, float, State]]:
    """Return [(start, end, State)] covering [0, total) with no gaps."""
    chunks = chunk_words(words)
    spans = []  # (start, end, chunk)
    for i, ch in enumerate(chunks):
        start = float(ch[0]["start"])
        end = float(ch[-1]["end"])
        nxt = float(chunks[i + 1][0]["start"]) if i + 1 < len(chunks) else None
        if nxt is not None and 0 <= nxt - end < 0.35:
            end = nxt  # avoid flicker between close chunks
        spans.append((start, max(end, start + 0.05), ch))

    first_scene_text = (scene_texts[0] if scene_texts else "") or hook_text

    def top_at(t: float) -> tuple[str | None, bool]:
        k = next((i for i, s in enumerate(scene_times) if s["start"] <= t < s["end"]), len(scene_times) - 1)
        if k <= 0:
            if scene_texts and scene_texts[0]:
                return scene_texts[0], True
            return (first_scene_text, True) if t < hook_min_s and first_scene_text else (None, False)
        text = scene_texts[k] if k < len(scene_texts) else ""
        return (text or None), False

    def chunk_at(t: float) -> tuple[tuple[str, ...], int | None]:
        for start, end, ch in spans:
            if start <= t < end:
                active = None
                for j, w in enumerate(ch):
                    w_end = float(ch[j + 1]["start"]) if j + 1 < len(ch) else end
                    if float(w["start"]) <= t < w_end:
                        active = j
                return tuple(w["text"] for w in ch), active
        return (), None

    points = {0.0, total, hook_min_s}
    points.update(s["start"] for s in scene_times)
    for start, end, ch in spans:
        points.update([start, end])
        points.update(float(w["start"]) for w in ch)
    times = sorted(p for p in points if 0 <= p <= total)

    out: list[tuple[float, float, State]] = []
    for a, b in zip(times, times[1:]):
        if b - a < 1e-3:
            continue
        mid = (a + b) / 2
        top, is_hook = top_at(mid)
        chunk, active = chunk_at(mid)
        st = State(top, is_hook, chunk, active)
        if out and out[-1][2] == st and abs(out[-1][1] - a) < 1e-6:
            out[-1] = (out[-1][0], b, st)
        else:
            out.append((a, b, st))
    return out


def _hex(color: str) -> tuple[int, int, int, int]:
    c = color.lstrip("#")
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16), 255


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_w: float) -> list[str]:  # noqa: ANN001
    lines, cur = [], ""
    for word in text.split():
        cand = f"{cur} {word}".strip()
        if draw.textlength(cand, font=font) <= max_w or not cur:
            cur = cand
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def render_state(st: State, w: int, h: int, *, highlight: str = "#FFE600", font_path: str | None = None) -> Image.Image:
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    scale = w / 1080

    if st.top:
        size = int((70 if st.top_is_hook else 56) * scale)
        font = load_font(size, font_path)
        lines = _wrap(draw, st.top, font, w * 0.82)[:3]
        line_h = int(size * 1.2)
        box_h = line_h * len(lines) + int(40 * scale)
        box_w = max(draw.textlength(line, font=font) for line in lines) + int(60 * scale)
        x0 = (w - box_w) / 2
        y0 = int(h * 0.13)
        draw.rounded_rectangle([x0, y0, x0 + box_w, y0 + box_h], radius=int(24 * scale), fill=(0, 0, 0, 170))
        y = y0 + int(20 * scale)
        for line in lines:
            draw.text(((w - draw.textlength(line, font=font)) / 2, y), line, font=font, fill=(255, 255, 255, 255))
            y += line_h

    if st.chunk:
        size = int(84 * scale)
        words = [x.upper() for x in st.chunk]
        while size > 40 * scale:
            font = load_font(size, font_path)
            stroke = max(2, int(size * 0.09))
            # the outline grows into the gap from both words: add it back, or tight fonts run words together
            space = max(draw.textlength(" ", font=font), size * 0.3) + 2 * stroke
            widths = [draw.textlength(x, font=font) for x in words]
            total_w = sum(widths) + space * (len(words) - 1)
            if total_w <= w * 0.88:
                break
            size -= 4
        x = (w - total_w) / 2
        y = int(h * 0.66)
        for i, (word, ww) in enumerate(zip(words, widths)):
            fill = _hex(highlight) if i == st.active else (255, 255, 255, 255)
            draw.text((x, y), word, font=font, fill=fill, stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
            x += ww + space
    return img


def write_caption_track(
    states: list[tuple[float, float, State]],
    out_dir: Path,
    w: int,
    h: int,
    *,
    highlight: str = "#FFE600",
    font_path: str | None = None,
) -> Path:
    """Render unique states and write `captions.ffconcat`. Returns the concat file path."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cache: dict[State, Path] = {}
    lines = ["ffconcat version 1.0"]
    last: Path | None = None
    for start, end, st in states:
        if st not in cache:
            p = out_dir / f"cap_{len(cache):04d}.png"
            render_state(st, w, h, highlight=highlight, font_path=font_path).save(p, optimize=False)
            cache[st] = p
        last = cache[st]
        lines += [f"file '{last.resolve()}'", f"duration {end - start:.4f}"]
    if last is not None:
        lines.append(f"file '{last.resolve()}'")  # concat demuxer ignores the last duration otherwise
    concat = out_dir / "captions.ffconcat"
    concat.write_text("\n".join(lines) + "\n")
    return concat
