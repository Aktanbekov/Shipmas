"""Cover image (full size) + Telegram thumbnail."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

from middleman.generate.captions import _wrap
from middleman.generate.fonts import load_font
from middleman.media import ffmpeg


def make_cover(video: Path, at_s: float, text: str, out: Path, *, font_path: str | None = None) -> tuple[Path, Path]:
    """Frame at `at_s` + big cover text. Returns (cover.jpg, thumb.jpg <=320px for Telegram)."""
    frame = out.with_name("cover_frame.png")
    ffmpeg("-ss", f"{max(at_s, 0):.2f}", "-i", str(video), "-frames:v", "1", str(frame))
    img = Image.open(frame).convert("RGB")
    w, h = img.size

    shade = Image.new("L", (1, h))
    for y in range(h):
        shade.putpixel((0, y), int(150 * max(0.0, (y / h - 0.25)) / 0.75))
    img = Image.composite(Image.new("RGB", (w, h), (0, 0, 0)), img, shade.resize((w, h)))

    if text:
        draw = ImageDraw.Draw(img)
        size = int(120 * w / 1080)
        font = load_font(size, font_path)
        lines = _wrap(draw, text.upper(), font, w * 0.86)
        while len(lines) > 4 and size > 50:
            size -= 8
            font = load_font(size, font_path)
            lines = _wrap(draw, text.upper(), font, w * 0.86)
        line_h = int(size * 1.15)
        y = int(h * 0.62) - line_h * len(lines) // 2
        for line in lines:
            x = (w - draw.textlength(line, font=font)) / 2
            draw.text((x, y), line, font=font, fill=(255, 255, 255), stroke_width=max(3, size // 12), stroke_fill=(0, 0, 0))
            y += line_h

    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out, "JPEG", quality=90)
    thumb = out.with_name("thumb.jpg")
    t = img.copy()
    t.thumbnail((320, 320))
    t.save(thumb, "JPEG", quality=80)
    frame.unlink(missing_ok=True)
    return out, thumb
