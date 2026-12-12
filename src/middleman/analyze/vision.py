"""Label what happens in a video (hook, format, CTA...) from sampled frames + transcript."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from middleman import llm
from middleman.config import get_settings
from middleman.media import grab_frames

HookType = Literal[
    "question",
    "bold_claim",
    "contrarian",
    "pov",
    "list",
    "before_after",
    "story",
    "shock_visual",
    "tutorial_promise",
    "relatable_problem",
    "trend_reference",
    "other",
]
VideoFormat = Literal[
    "talking_head",
    "voiceover_broll",
    "text_on_screen",
    "skit",
    "screen_recording",
    "slideshow",
    "product_demo",
    "ugc_review",
    "other",
]
CtaType = Literal["follow", "comment", "save", "share", "link_in_bio", "none", "other"]


class VisionLabels(BaseModel):
    hook_type: HookType
    hook_description: str = Field(description="What happens in the first 2 seconds, concretely (visual + words)")
    format: VideoFormat
    has_on_screen_text: bool
    on_screen_hook_text: str = Field(description="Text overlay visible in the first seconds, or empty")
    open_loop: bool = Field(description="Does the video create curiosity that is resolved later?")
    payoff_time_s: float | None = Field(description="When the main payoff/reveal happens, if any")
    cta_type: CtaType
    emotional_angle: str = Field(description="e.g. curiosity, humor, fear of missing out, aspiration")
    visual_style: str = Field(description="lighting, framing, setting, colour, in a few words")
    topic: str = Field(description="What the video is about, in a few words")
    why_it_might_work: str = Field(description="One or two sentences, a hypothesis not a fact")
    identifying_details: list[str] = Field(
        default_factory=list,
        description="Names and details that point to this particular creator or business, as they appear in the "
        "frames, transcript or caption: its own company/brand/product names, names of its people, the creator's "
        "handle, its street address, website, phone number, promo codes, its own events. Exact spelling as shown or "
        "said. Not public names anyone in the niche uses (universities, exams, well-known companies, media, public "
        "figures), not countries, cities or nationalities, not ordinary words, dates or prices. Empty list if none.",
    )


SYSTEM = """You analyse short-form vertical videos (TikTok / Instagram Reels) for a creative team.
You get frames sampled from one video with their timestamps (denser in the first 3 seconds), the
transcript, the caption, and measured features. Describe what is actually visible and said; do not
invent details that are not in the frames or transcript. Be specific and brief."""


def frame_times(duration: float, n: int) -> list[float]:
    """Dense in the hook (0-3s), sparse afterwards, always including the end."""
    if duration <= 0:
        return [0.0]
    hook = [t for t in (0.0, 0.5, 1.0, 1.8, 2.7) if t < duration]
    rest_n = max(n - len(hook), 1)
    start = min(3.5, duration)
    rest = [start + (duration - 0.2 - start) * k / rest_n for k in range(1, rest_n + 1)] if duration > 4 else []
    return sorted({round(t, 2) for t in hook + rest if 0 <= t < duration})[:n]


def label_video(
    video_path: str | Path,
    *,
    duration: float,
    transcript: str,
    caption: str,
    summary: dict[str, Any],
) -> VisionLabels:
    cfg = get_settings()
    frames = grab_frames(video_path, frame_times(duration, cfg.analysis.vision_frames))
    content: list[dict[str, Any]] = []
    for t, jpeg in frames:
        content.append({"type": "text", "text": f"Frame at {t:.1f}s:"})
        content.append(llm.image_block(jpeg))
    measured = {k: v for k, v in summary.items() if v is not None}
    content.append(
        {
            "type": "text",
            "text": (
                f"Duration: {duration:.1f}s\n"
                f"Caption: {caption[:800]!r}\n"
                f"Transcript: {transcript[:2500]!r}\n"
                f"Measured features: {measured}\n\n"
                "Label this video."
            ),
        }
    )
    return llm.structured(
        system=SYSTEM,
        content=content,
        output_model=VisionLabels,
        effort=cfg.llm.effort_vision,
        max_tokens=4000,
        purpose="vision labels",
        model=cfg.llm.vision_model,
    )
