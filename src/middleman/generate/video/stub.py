"""Free placeholder provider for dry runs and tests: a still card with a slow zoom."""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from middleman.generate.fonts import load_font
from middleman.generate.video.base import SceneRequest, SceneResult, VideoProvider
from middleman.media import ffmpeg

PALETTE = [((32, 58, 98), (120, 60, 140)), ((20, 90, 80), (200, 160, 60)), ((90, 30, 40), (230, 110, 60)), ((40, 40, 60), (70, 140, 200))]


class StubProvider(VideoProvider):
    name = "stub"
    min_clip_s = 1
    max_clip_s = 30

    def __init__(self, width: int = 720, height: int = 1280, fps: int = 30):
        self.w, self.h, self.fps = width, height, fps

    def estimate(self, req: SceneRequest) -> float:
        return 0.0

    def _card(self, req: SceneRequest, path: Path) -> Path:
        top, bottom = PALETTE[req.index % len(PALETTE)]
        img = Image.new("RGB", (self.w, self.h))
        draw = ImageDraw.Draw(img)
        for y in range(self.h):
            a = y / self.h
            draw.line([(0, y), (self.w, y)], fill=tuple(int(top[c] * (1 - a) + bottom[c] * a) for c in range(3)))
        font = load_font(30)
        small = load_font(24)
        draw.text((40, 60), f"SCENE {req.index + 1}  (dry run)", font=font, fill=(255, 255, 255))
        y = 140
        for line in textwrap.wrap(req.image_prompt, 38)[:18]:
            draw.text((40, y), line, font=small, fill=(235, 235, 235))
            y += 34
        img.save(path)
        return path

    def picture(self, prompt: str, out: Path, *, image_endpoint: str | None = None,
                image_args: dict[str, Any] | None = None, key: str = "",
                reference_images: list[Path] | None = None) -> tuple[Path, float]:
        out.parent.mkdir(parents=True, exist_ok=True)
        index = int(out.name.rsplit("_", 1)[-1]) if out.name.rsplit("_", 1)[-1].isdigit() else 0
        return self._card(SceneRequest(index, prompt, "", 1), out.with_suffix(".png")), 0.0

    def generate(self, req: SceneRequest, out_dir: Path) -> SceneResult:
        out_dir.mkdir(parents=True, exist_ok=True)
        image = Path(req.image_path) if req.image_path else self._card(req, out_dir / f"scene_{req.index:02d}.png")
        frames = max(1, int(req.duration_s * self.fps))
        clip = out_dir / f"scene_{req.index:02d}.mp4"
        fit = f"scale={self.w}:{self.h}:force_original_aspect_ratio=increase,crop={self.w}:{self.h},"
        ffmpeg(
            "-i", str(image),
            "-vf", f"{fit}zoompan=z='min(zoom+0.0012,1.25)':d={frames}:s={self.w}x{self.h}:fps={self.fps}",
            "-frames:v", str(frames), "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", str(clip),
        )
        return SceneResult(req.index, str(image), str(clip))
