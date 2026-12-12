"""Carousel posts: a cover, 5-8 slides people swipe through, save and share, and a call-to-action slide.

Claude writes the slides from an idea (same facts rules and competitor check as video scripts), the image model
makes a picture per slide (in the project's visual style) unless one of the project's real photos fits it better,
and Pillow draws the slides at 1080x1350 (Instagram's 4:5): a cover with the hook over a full picture, numbered
content slides with a picture on top, the text below and a teaser that pulls to the next slide, and a last slide
with the call to action (the product as one more item of the list, a word to comment). The rules come from a study
of winning carousels (private/carousel-design-study.md). Costs: the text ~$0.03-0.05, pictures ~$0.01 each.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Literal

from PIL import Image, ImageDraw, ImageFont, ImageOps
from pydantic import BaseModel, Field

from middleman import costs, guard, llm
from middleman.config import LANGUAGE_NAMES, Brand, Settings, data_dir
from middleman.generate import marketing
from middleman.generate.captions import _wrap
from middleman.generate.fonts import pick_font

log = logging.getLogger(__name__)

Notify = Callable[[str], None]
REGULAR_FONTS = ["/System/Library/Fonts/Supplemental/Arial.ttf", "/System/Library/Fonts/Supplemental/Verdana.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]


class Slide(BaseModel):
    heading: str = Field(description="The slide's point in max ~7 words")
    body: str = Field(description="1-3 short sentences or a few short lines (max ~35 words). Concrete: steps, "
                                  "numbers the brand gave, what to do. Line breaks allowed")
    teaser: str = Field("", description="Max ~5 words at the bottom saying what the next slide gives, without an "
                                        "arrow; empty when the next slide speaks for itself")
    photo: int = Field(0, description="Number of a real photo (real_photos) that fits this slide, or 0")
    visual_prompt: str = Field(description="Picture for this slide IN ENGLISH: subject, setting, framing. Concrete, "
                                           "under 300 characters. No text, letters, logos or screens with text")


class CarouselScript(BaseModel):
    title: str = Field(description="Internal title")
    question: str = Field(description="The question the carousel answers")
    angle: str = Field("", description="feelings | curiosity | ranking | comparison | yes_but | steps")
    numbering: Literal["up", "down", "none"] = Field(
        "up", description="Slide numbers: up (1, 2, 3...), down (a countdown, the best last) or none")
    cover_title: str = Field(description="Cover hook, max ~8 words: makes people swipe")
    cover_subtitle: str = Field(description="Max ~12 words under the hook: what they get by swiping")
    cover_photo: int = Field(0, description="Number of a real photo for the cover, or 0")
    cover_visual_prompt: str = Field(description="Picture for the cover IN ENGLISH, same rules as slides")
    slides: list[Slide] = Field(description="The content slides, in order")
    cta_is_item: bool = Field(False, description="True when the last slide presents the brand as one more item "
                                                 "of a list numbered up")
    cta_heading: str = Field(description="Last slide heading, max ~6 words")
    cta_body: str = Field(description="Last slide: the next step (the brand's call to action), max ~30 words")
    comment_keyword: str = Field("", description="The word or sign people comment to get what the last slide "
                                                 "offers ('+' or one short word), or empty")
    cta_photo: int = Field(0, description="Number of a real photo of the product or the team for the last slide, "
                                          "or 0")
    caption: str = Field(description="Post caption in the brand's language: the hook, the gist, the call to action")
    hashtags: list[str] = Field(description="3-6 hashtags without #")


SYSTEM = """You write Instagram carousel posts for a brand: a cover, 5-8 content slides people swipe, and a last
slide with the call to action. A carousel wins when people feel seen or get curious, not when it lectures. On the
accounts we studied, the same design got 4-8 times the usual likes with "the science behind why X is so
addictive", "ranking the 8 worst feelings in X" and "8 things most X don't know", while plain how-to lists ("ways
to get better at X") got the usual.

Pick the angle that fits the idea best and name it in `angle`:
- feelings: what the audience lives through, named so they think "that's me" (the worst moments, ranked; the
  stages of ...; things only they understand);
- curiosity: the hidden reason, or what most people don't know ("the real reason ...", "what nobody tells you");
- ranking: a countdown of options, mistakes or moments, the strongest last;
- comparison: side by side with real numbers (this option vs that one: cost, time, result), only when the brand
  profile or the idea gives the numbers;
- yes_but: the audience's doubt answered honestly, slide by slide ("Yes, you can do it yourself. / But ...");
- steps: a checklist or steps in order, only when the idea is a how-to; make every step concrete.

Slides:
- The cover makes people swipe: a number ("8 things ..."), a feeling or a surprise, max ~8 words. The subtitle
  says what they get by swiping.
- One point per slide: a heading and a few short lines with rhythm ("Perfect read. / Perfect line. / Two inches
  short."). A tip ends on one concrete thing to try.
- numbering: "up" for steps and lists, "down" for a countdown or ranking (the best item last, so people swipe to
  the end), "none" when the slides are not items (yes/but, a story). The numbers are drawn for you: never start a
  heading with one ("Step 1.", "1.").
- A teaser (max ~5 words) at the bottom of a slide says what the next one gives ("the cheapest is next", "here's
  the fix"). Skip it where the next slide speaks for itself, and vary the wording.
- Useful lists (documents, deadlines, prices, checklists) ask people to save the post, on the last slide or in
  the caption.

The last slide comes after the value and asks for one action:
- In a list numbered up, make the brand one more item when it fits ("8. Let us do it for you"), with
  `cta_is_item` true: the product reads as part of the list.
- Best action: a word or sign to comment ("+", or one short word) in return for what the brand offers (its `cta`,
  e.g. a free consultation, or the details sent in a message). Put the word in `comment_keyword` and use it in the
  last slide's text and the caption. Promise only what the brand profile offers: no invented guides, PDFs,
  discounts or gifts.
- A purely emotional carousel may end softly ("Follow if you ...") with no keyword.

Real photos: `real_photos` (when given) lists the brand's own photos and what each shows. Real proof beats an AI
picture: put a photo's number in `cover_photo`, a slide's `photo` or `cta_photo` where it truly fits (the team,
real results, the product, the place); each photo once at most, never for something it doesn't show, and the last
slide only a photo of the product or the team. Every slide still gets a visual_prompt (used when it has no photo).

Rules:
- Write everything except picture prompts in the requested language, naturally, as a native speaker.
- State as fact only what the brand profile says (product, value_props, proof_points) and facts given in the idea.
  No invented numbers, prices, deadlines, results or testimonials; where a number is unknown, say how to find out
  or invite people to ask in a consultation.
- The only company is the brand. Never mention another company, person, @handle, link, phone, address or promo
  code, and no film, cartoon or game characters or celebrities; the brand's own website and handles are allowed.
- Picture prompts are in English and show a scene that fits the slide (people, places, objects); never text,
  documents with readable writing, logos or flags with text. People in pictures are adults: "a young woman, about
  19", "a university student", "parents in their 40s"; never "teen", "schoolgirl", "schoolboy", "child" or "minor"
  (image models refuse those).

General marketing rules for every brand:

""" + marketing.POST


class CarouselLeak(RuntimeError):
    pass


# ---------------------------------------------------------------- text


def fields(c: CarouselScript) -> dict[str, str]:
    out = {"title": c.title, "cover": c.cover_title, "cover subtitle": c.cover_subtitle, "caption": c.caption,
           "cover picture": c.cover_visual_prompt, "cta": c.cta_heading, "cta text": c.cta_body,
           "comment keyword": c.comment_keyword}
    for i, s in enumerate(c.slides, 1):
        out.update({f"slide {i} heading": s.heading, f"slide {i} text": s.body, f"slide {i} teaser": s.teaser,
                    f"slide {i} picture": s.visual_prompt})
    return out


def _keep_real_photos(c: CarouselScript, numbers: set[int]) -> None:
    """Photo numbers the writer made up or used twice become 0 (an AI picture, or none on the last slide)."""
    used: set[int] = set()

    def ok(n: int) -> int:
        if n in numbers and n not in used:
            used.add(n)
            return n
        return 0

    c.cover_photo = ok(c.cover_photo)
    for sl in c.slides:
        sl.photo = ok(sl.photo)
    c.cta_photo = ok(c.cta_photo)
    if c.numbering != "up":
        c.cta_is_item = False


def write(idea: str, brand: Brand, playbook: dict[str, Any], *, terms: list[str], generation_id: int | None,
          settings: Settings, problems: list[str] | None = None,
          real_photos: list[dict[str, Any]] | None = None, short_text: bool = False) -> CarouselScript:
    cfg = settings.carousel
    payload = {
        "language": LANGUAGE_NAMES.get(brand.language, brand.language),
        "slides": f"{cfg.min_slides}-{cfg.max_slides} content slides",
        "brand": {k: v for k, v in brand.model_dump().items()
                  if k in ("name", "one_liner", "product", "audience", "pains", "value_props", "proof_points", "tone",
                           "cta", "do", "dont", "website", "own_handles") and v},
        "caption_patterns": playbook.get("caption_patterns") or [],
        "hashtag_strategy": playbook.get("hashtag_strategy") or "",
        "never_mention": terms[:200],
        "idea": idea,
    }
    if real_photos:
        payload["real_photos"] = real_photos
    if short_text:
        payload["text_limits"] = (
            "An image model draws each slide with its text inside the picture, and long text comes out garbled. "
            "Cover title max 7 words, subtitle max 10; slide headings max 6 words; slide bodies max 20 words in 2-3 "
            "short lines; teasers max 4 words; last slide body max 20 words.")
    if problems:
        payload["fix_these_problems_of_the_last_draft"] = problems
    out = llm.structured(system=SYSTEM, content=json.dumps(payload, ensure_ascii=False), output_model=CarouselScript,
                         effort="medium", max_tokens=8000, purpose="carousel text", generation_id=generation_id)
    out.slides = out.slides[: cfg.max_slides]
    _keep_real_photos(out, {int(p["n"]) for p in real_photos or []})
    return out


def write_checked(idea: str, brand: Brand, playbook: dict[str, Any], *, terms: list[str],
                  generation_id: int | None, settings: Settings,
                  real_photos: list[dict[str, Any]] | None = None, short_text: bool = False) -> CarouselScript:
    """Write, check for competitor names and contacts, rewrite once if needed. short_text: ChatGPT draws the text
    inside the slide pictures, so keep it shorter."""
    c = write(idea, brand, playbook, terms=terms, generation_id=generation_id, settings=settings,
              real_photos=real_photos, short_text=short_text)
    leaks = guard.find_leaks(fields(c), terms, brand, hashtags=list(c.hashtags))
    if leaks:
        c = write(idea, brand, playbook, terms=terms, generation_id=generation_id, settings=settings,
                  problems=[f"remove {leak}" for leak in leaks[:12]], real_photos=real_photos, short_text=short_text)
        leaks = guard.find_leaks(fields(c), terms, brand, hashtags=list(c.hashtags))
        if leaks:
            raise CarouselLeak("the carousel still mentions: " + "; ".join(str(x) for x in leaks[:5]))
    return c


# ---------------------------------------------------------------- pictures


SAFE_PREFIX = "Wholesome, family-friendly editorial photo, adults only, fully clothed. "


def make_pictures(prompts: list[str], out_dir: Path, provider: Any, *, image_endpoint: str | None,
                  image_args: dict[str, Any] | None, generation_id: int | None, settings: Settings,
                  notify: Notify = log.info) -> list[Path | None]:
    """One picture per prompt, in parallel; the cost of each is recorded. A picture the model refuses (e.g. a
    false safety flag) is tried once more with a safer prompt; if that fails too, its slide has no picture."""
    out_dir.mkdir(parents=True, exist_ok=True)
    est = settings.carousel.picture_usd * len(prompts) if provider.name != "stub" else 0.0
    costs.check_budget(est, settings.generation.daily_budget_usd, f"{len(prompts)} carousel pictures")

    def one(i_prompt: tuple[int, str]) -> Path | None:
        i, prompt = i_prompt
        for attempt, text in enumerate((prompt, SAFE_PREFIX + prompt)):
            try:
                path, usd = provider.picture(text, out_dir / f"pic_{i:02d}", image_endpoint=image_endpoint,
                                             image_args=image_args, key=f"car{generation_id}-{i}-{attempt}")
            except Exception as e:  # noqa: BLE001  one picture must not sink the carousel
                log.warning("carousel picture %s failed (try %s): %s", i, attempt + 1, e)
                continue
            costs.record(provider.name, usd, "carousel picture", generation_id)
            return path
        notify(f"Picture {i + 1} was refused twice; that slide is text only.")
        return None

    with ThreadPoolExecutor(max_workers=max(1, settings.generation.parallel_scenes)) as pool:
        return list(pool.map(one, enumerate(prompts)))


# ---------------------------------------------------------------- ChatGPT designs


SPECIAL_LETTERS = {"ky": "Ө Ү Ң (ө ү ң)", "kk": "Ә Ғ Қ Ң Ө Ұ Ү Һ І"}


def _q(text: str) -> str:
    return "«" + " ".join(text.split()) + "»" if "\n" not in text else "«" + text.strip() + "»"


def design_prompts(c: CarouselScript, brand: Brand, settings: Settings, *, look: str, people: str = "",
                   photo_slides: set[int] | None = None) -> list[str]:
    """One ChatGPT prompt per slide (cover, content slides, last slide): ChatGPT draws the whole slide, the
    picture, the text and the layout. Every prompt repeats the design system, so the slides match even if one is
    redone in a new chat. `photo_slides`: slide indexes (0 = cover) where the user attaches one of their real
    photos instead of an illustration. The text rules follow private/carousel-design-study.md."""
    cfg = settings.carousel
    photo_slides = photo_slides or set()
    language = LANGUAGE_NAMES.get(brand.language, brand.language)
    letters = SPECIAL_LETTERS.get(brand.language)
    tag = ("@" + brand.own_handles[0].lstrip("@")) if brand.own_handles else brand.name
    count = len(c.slides)
    n = count + 2
    about = f"{brand.name}" + (f", {brand.one_liner.strip().rstrip('.')}" if brand.one_liner else "")
    design = (
        "Design system (identical on every slide of this carousel):\n"
        f"- Illustration style: {look}." + (f" People: {people}." if people else "") + "\n"
        f"- Colors: background {cfg.background}, text {cfg.text_color}, accent {cfg.accent} for numbers, highlights "
        "and small details. High contrast.\n"
        "- One bold, modern sans-serif for headings and a clean regular weight of it for the rest, with full Cyrillic"
        + (f" (including {letters})" if letters else "") + ". Large enough to read easily on a phone.\n"
        "- Margins of at least 7% on every side: no text touches or runs off an edge.\n"
        f'- Small "{tag}" in the bottom-left corner and the slide number "k/{n}" in the bottom-right corner.\n'
        "- Canvas: portrait 4:5 (1080x1350). If you can only make 2:3, keep the top and bottom 10% plain background "
        "with nothing important in it: that part is cut off.\n"
    )
    text_rules = (
        f"Text: write the lines below exactly as given, letter for letter, in {language}. Do not translate, reword, "
        "add or drop anything, and apart from the brand tag and the slide number draw no other words. The «» marks only show where a line starts and ends: don't "
        "draw them." + (f" Check the letters {letters} are drawn correctly." if letters else "")
    )

    def picture(k: int, visual: str, placement: str) -> str:
        if k in photo_slides:
            return (f"Picture: use the photo I attached with this message, {placement}. Keep the real people, place "
                    "and objects exactly as they are; only crop it and blend it into the design.")
        return f"Picture: {visual.strip().rstrip('.')}, {placement}. No writing anywhere in the picture itself."

    out = [
        f"Design slide 1 of {n}, the cover, of an Instagram carousel for {about}.\n\n"
        + design.replace("k/", "1/") + "\n"
        + text_rules + "\n"
        f"- Headline, very large, the first thing anyone sees: {_q(c.cover_title)}\n"
        f"- Subtitle, smaller, right under the headline: {_q(c.cover_subtitle)}\n\n"
        + picture(0, c.cover_visual_prompt, "full-bleed behind the text, with a dark gradient where the text sits so "
                  "it stays readable; one clear emotion on the person's face that matches the headline")
        + "\n\nIt has to stop someone scrolling in under a second: one focal point, bold contrast, nothing cluttered. "
        "A thin accent-colored bar above the headline."
    ]
    for i, s in enumerate(c.slides, start=1):
        num = "" if c.numbering == "none" else str(i if c.numbering == "up" else count - i + 1)
        heading = _drop_number(s.heading, num) if num else s.heading
        lines = [f"- A large accent-colored number in a circle: {num}"] if num else []
        lines += [f"- Heading, bold, next to or under the number: {_q(heading)}",
                  f"- Body, regular weight, keep these line breaks: {_q(s.body)}"]
        if s.teaser:
            lines.append(f"- Small teaser at the bottom in the accent color, followed by an arrow →: {_q(s.teaser)}")
        else:
            lines.append("- A small arrow → near the bottom-right corner, telling people to swipe")
        out.append(
            f"Slide {i + 1} of {n} of the same carousel, in the same design as the cover.\n\n"
            + design.replace("k/", f"{i + 1}/") + "\n"
            "Layout: the picture fills the top half and fades into the background; the text sits on the plain "
            "background in the bottom half, left-aligned.\n"
            + text_rules + "\n" + "\n".join(lines) + "\n\n"
            + picture(i, s.visual_prompt, "in the top half of the slide")
        )
    numbered = c.cta_is_item and c.numbering == "up"
    heading = _drop_number(c.cta_heading, str(count + 1)) if numbered else c.cta_heading
    lines = [f"- A large accent-colored number in a circle: {count + 1}"] if numbered else []
    lines += [f"- Heading, large, in the accent color: {_q(heading)}", f"- Body, regular weight: {_q(c.cta_body)}"]
    word = c.comment_keyword.strip()
    if word:
        lines.append(f"- A big comment-bubble shape (like an Instagram comment box) holding only: {_q(word)}")
    pic = (picture(n - 1, "", "in the top 40% of the slide") if n - 1 in photo_slides else
           "Picture: none, or a small simple icon that fits the heading; the text is the hero of this slide.")
    out.append(
        f"Slide {n} of {n}, the last one, of the same carousel: the call to action, in the same design as the "
        "cover.\n\n" + design.replace("k/", f"{n}/") + "\n"
        "Layout: clean and calm, lots of space, the text centered vertically.\n"
        + text_rules + "\n" + "\n".join(lines) + "\n\n" + pic
    )
    return out


def fit_slide(src: Path, out: Path, settings: Settings) -> Path:
    """A slide the user made in ChatGPT, at the carousel size (4:5). A taller picture (ChatGPT's 2:3) loses its top
    and bottom, which the prompt keeps empty; a wider one gets bands of its own edge color, so no text is cut."""
    w, h = settings.carousel.width, settings.carousel.height
    img = ImageOps.exif_transpose(Image.open(src)).convert("RGB")
    if img.width / img.height <= w / h:
        img = ImageOps.fit(img, (w, h), Image.Resampling.LANCZOS)
    else:
        edge = img.getpixel((img.width // 2, 2))
        img = ImageOps.pad(img, (w, h), Image.Resampling.LANCZOS, color=edge)  # type: ignore[arg-type]
    out.parent.mkdir(parents=True, exist_ok=True)
    return _save(img, out)


# ---------------------------------------------------------------- drawing


def _rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)  # type: ignore[return-value]


class Fonts:
    def __init__(self, text: str, preferred_bold: str | None = None):
        self.bold_path = pick_font(preferred_bold, text)
        regular = next((p for p in REGULAR_FONTS if Path(p).exists()), None)
        self.regular_path = pick_font(regular, text) if regular else self.bold_path

    def bold(self, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        return ImageFont.truetype(self.bold_path, size) if self.bold_path else ImageFont.load_default(size=size)

    def regular(self, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        return ImageFont.truetype(self.regular_path, size) if self.regular_path else self.bold(size)


def _fit(draw: ImageDraw.ImageDraw, text: str, font_of: Callable[[int], Any], size: int, min_size: int,
         max_w: float, max_h: float, spacing: float = 1.22) -> tuple[Any, list[str], int]:
    """The biggest font size (down to min_size) at which `text` (with its own line breaks) fits the box."""
    while True:
        font = font_of(size)
        lines = [ln for part in text.split("\n") for ln in (_wrap(draw, part, font, max_w) or [""])]
        line_h = int(size * spacing)
        if len(lines) * line_h <= max_h or size <= min_size:
            return font, lines, line_h
        size -= 2


def _cover_crop(img: Image.Image, w: int, h: int) -> Image.Image:
    return ImageOps.fit(img.convert("RGB"), (w, h), Image.Resampling.LANCZOS, centering=(0.5, 0.4))


def _text(draw: ImageDraw.ImageDraw, xy: tuple[float, float], lines: list[str], font: Any, line_h: int,
          fill: tuple[int, int, int], **kw: Any) -> float:
    x, y = xy
    for line in lines:
        draw.text((x, y), line, font=font, fill=fill, **kw)
        y += line_h
    return y


def _footer(draw: ImageDraw.ImageDraw, fonts: Fonts, w: int, h: int, i: int, n: int, brand_tag: str,
            colors: dict[str, tuple[int, int, int]], *, arrow: bool = True) -> None:
    small = fonts.bold(30)
    draw.text((70, h - 80), brand_tag, font=small, fill=colors["muted"])
    dots_w = n * 22
    x0 = (w - dots_w) / 2
    for k in range(n):
        r = 7 if k == i else 5
        cx, cy = x0 + k * 22 + 11, h - 64
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=colors["accent"] if k == i else colors["muted"])
    if arrow:
        draw.text((w - 120, h - 92), "→", font=fonts.bold(44), fill=colors["accent"])


def _badge(draw: ImageDraw.ImageDraw, fonts: Fonts, x: float, y: float, num: str,
           colors: dict[str, tuple[int, int, int]]) -> float:
    """The slide's number in an accent square; returns where the heading starts."""
    draw.rounded_rectangle((x, y, x + 64, y + 64), radius=18, fill=colors["accent"])
    draw.text((x + 32, y + 32), num, font=fonts.bold(34 if len(num) < 2 else 28), fill=colors["bg"], anchor="mm")
    return y + 90


def _drop_number(heading: str, num: str) -> str:
    """'Step 1. Pick a budget' under the badge '1' reads 'Pick a budget' (the badge already says it)."""
    return re.sub(rf"^\s*(?:\w+\s+)?{num}\s*[.):]\s+", "", heading, count=1) or heading


TEASER_ROOM = 70  # height kept above the footer for a slide's teaser


def _teaser(draw: ImageDraw.ImageDraw, fonts: Fonts, w: int, h: int, text: str,
            colors: dict[str, tuple[int, int, int]]) -> None:
    """'what comes next →' at the bottom right, in the accent colour: it pulls people to the next slide."""
    text = f"{text.strip().rstrip('.…→ ')} →"
    size = 38
    while draw.textlength(text, font=fonts.bold(size)) > w - 140 and size > 24:
        size -= 2
    draw.text((w - 70, h - 130 - TEASER_ROOM + 10), text, font=fonts.bold(size), fill=colors["accent"], anchor="ra")


def _bubble(draw: ImageDraw.ImageDraw, fonts: Fonts, x: float, y: float, word: str, max_w: float,
            colors: dict[str, tuple[int, int, int]]) -> float:
    """The word to comment, in a speech bubble; returns the y below it."""
    size = 72
    while draw.textlength(word, font=fonts.bold(size)) > max_w - 110 and size > 32:
        size -= 4
    font = fonts.bold(size)
    bh = size + 56
    bw = max(draw.textlength(word, font=font) + 110, bh)
    draw.rounded_rectangle((x, y, x + bw, y + bh), radius=bh // 2, fill=colors["accent"])
    draw.polygon([(x + 34, y + bh - 4), (x + 24, y + bh + 30), (x + 78, y + bh - 4)], fill=colors["accent"])
    draw.text((x + bw / 2, y + bh / 2), word, font=font, fill=colors["bg"], anchor="mm")
    return y + bh + 30


BUBBLE_H = 72 + 56 + 30 + 40  # the keyword bubble, its tail and the gap above it


def render(c: CarouselScript, pictures: list[Path | None], out_dir: Path, *, brand: Brand,
           settings: Settings, cta_picture: Path | None = None) -> list[Path]:
    """Draw the slides: cover, content slides, call to action. `pictures` holds the cover's and each content
    slide's picture (AI or a real photo); `cta_picture` a real photo for the last slide. Returns the JPEG paths."""
    cfg = settings.carousel
    w, h = cfg.width, cfg.height
    colors = {k: _rgb(v) for k, v in (("bg", cfg.background), ("text", cfg.text_color), ("accent", cfg.accent),
                                       ("muted", cfg.muted))}
    all_text = " ".join([c.cover_title, c.cover_subtitle, c.cta_heading, c.cta_body, c.comment_keyword]
                        + [s.heading + " " + s.body + " " + s.teaser for s in c.slides]) + " →•0123456789"
    fonts = Fonts(all_text, settings.render.font_path)
    tag = brand.own_handles[0] if brand.own_handles else brand.name
    tag = ("@" + tag.lstrip("@")) if brand.own_handles else tag
    count = len(c.slides)
    n = count + 2
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []

    # ---- cover: full picture, dark gradient, big hook
    pic = pictures[0] if pictures else None
    img = _cover_crop(Image.open(pic), w, h) if pic else Image.new("RGB", (w, h), colors["bg"])
    shade = Image.new("L", (1, h))
    for y in range(h):
        shade.putpixel((0, y), int(235 * max(0.0, (y / h - 0.3)) / 0.7))
    img = Image.composite(Image.new("RGB", (w, h), colors["bg"]), img, shade.resize((w, h)))
    draw = ImageDraw.Draw(img)
    pad = 70
    font, lines, lh = _fit(draw, c.cover_title.upper(), fonts.bold, 104, 56, w - 2 * pad, h * 0.32, spacing=1.12)
    sub_font, sub_lines, sub_lh = _fit(draw, c.cover_subtitle, fonts.regular, 44, 30, w - 2 * pad, h * 0.12)
    y = h - 150 - len(sub_lines) * sub_lh - 30 - len(lines) * lh
    draw.rectangle((pad, y - 34, pad + 120, y - 24), fill=colors["accent"])
    y = _text(draw, (pad, y), lines, font, lh, colors["text"])
    _text(draw, (pad, y + 24), sub_lines, sub_font, sub_lh, colors["text"])
    _footer(draw, fonts, w, h, 0, n, tag, colors)
    paths.append(_save(img, out_dir / "slide_01.jpg"))

    # ---- content slides: picture on top, numbered text below, a teaser for the next slide
    pic_h = int(h * cfg.picture_share)
    for i, s in enumerate(c.slides, start=1):
        img = Image.new("RGB", (w, h), colors["bg"])
        pic = pictures[i] if i < len(pictures) else None
        text_top = 90
        if pic:
            img.paste(_cover_crop(Image.open(pic), w, pic_h), (0, 0))
            text_top = pic_h + 60
        draw = ImageDraw.Draw(img)
        bottom = h - 130 - (TEASER_ROOM if s.teaser else 0)
        head_y, heading = text_top, s.heading
        if c.numbering != "none":
            num = str(i if c.numbering == "up" else count - i + 1)
            head_y, heading = _badge(draw, fonts, pad, text_top, num, colors), _drop_number(s.heading, num)
        font, lines, lh = _fit(draw, heading, fonts.bold, 64, 40, w - 2 * pad, (bottom - head_y) * 0.4,
                               spacing=1.12)
        y = _text(draw, (pad, head_y), lines, font, lh, colors["text"])
        body_font, body_lines, body_lh = _fit(draw, s.body, fonts.regular, 46, 26, w - 2 * pad, bottom - y - 24)
        _text(draw, (pad, y + 20), body_lines, body_font, body_lh, colors["text"])
        if s.teaser:
            _teaser(draw, fonts, w, h, s.teaser, colors)
        _footer(draw, fonts, w, h, i, n, tag, colors, arrow=not s.teaser)
        paths.append(_save(img, out_dir / f"slide_{i + 1:02d}.jpg"))

    # ---- call to action: the product as the next item, a real photo of it if there is one, the word to comment
    img = Image.new("RGB", (w, h), colors["bg"])
    cta_pic_h = int(h * 0.42)
    if cta_picture:
        img.paste(_cover_crop(Image.open(cta_picture), w, cta_pic_h), (0, 0))
    draw = ImageDraw.Draw(img)
    if not cta_picture:
        draw.rectangle((0, 0, w, 18), fill=colors["accent"])
    numbered = c.cta_is_item and c.numbering == "up"
    word = c.comment_keyword.strip()
    room = (h - 130 - cta_pic_h - 50) if cta_picture else h * 0.72
    room -= (90 if numbered else 0) + (BUBBLE_H if word else 0)
    heading = _drop_number(c.cta_heading, str(count + 1)) if numbered else c.cta_heading
    font, lines, lh = _fit(draw, heading, fonts.bold, 84 if not cta_picture else 70, 44, w - 2 * pad,
                           room * 0.45, spacing=1.12)
    body_font, body_lines, body_lh = _fit(draw, c.cta_body, fonts.regular, 46, 28, w - 2 * pad, room * 0.55 - 30)
    total = ((90 if numbered else 0) + len(lines) * lh + 30 + len(body_lines) * body_lh
             + (BUBBLE_H if word else 0))
    y = cta_pic_h + 50 if cta_picture else (h - total) / 2 - 40
    if numbered:
        y = _badge(draw, fonts, pad, y, str(count + 1), colors)
    y = _text(draw, (pad, y), lines, font, lh, colors["accent"])
    y = _text(draw, (pad, y + 30), body_lines, body_font, body_lh, colors["text"])
    if word:
        _bubble(draw, fonts, pad, y + 40, word, w - 2 * pad, colors)
    _footer(draw, fonts, w, h, n - 1, n, tag, colors, arrow=False)
    paths.append(_save(img, out_dir / f"slide_{n:02d}.jpg"))
    return paths


def _save(img: Image.Image, path: Path) -> Path:
    img.save(path, "JPEG", quality=92)
    return path


def workdir(gen_id: int) -> Path:
    return data_dir() / "renders" / f"car_{gen_id:04d}"
