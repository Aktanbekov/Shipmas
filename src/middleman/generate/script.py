"""Write a video script from the playbook + brand (Claude)."""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic import BaseModel, Field

from middleman import llm
from middleman.config import LANGUAGE_NAMES, Brand, get_settings
from middleman.generate import craft, marketing


class Scene(BaseModel):
    beat: str = Field("", description="This scene's part of the story: hook | build | explain | payoff")
    voiceover: str = Field(description="Exactly what the narrator says in this scene. Spoken style, short sentences.")
    visual_prompt: str = Field(
        description="Prompt for an image model: subject, setting, framing, lighting. Concrete and short (under 350 "
        "characters); style and people rules are added automatically. No text, logos or watermarks in the image. "
        "People are adults, described by age: 'a young woman, about 19', 'a university student', 'a father in his "
        "40s'; never 'teen', 'teenage', 'schoolgirl', 'schoolboy', 'child', 'kid' or 'daughter'/'son' without an "
        "adult age (image models refuse those)."
    )
    motion_prompt: str = Field(description="Camera and subject motion for an image-to-video model, one or two sentences")
    on_screen_text: str = Field(description="Short overlay text for this scene (max ~6 words) or empty string")


class VideoScript(BaseModel):
    title: str = Field(description="Internal title for the video")
    hook_line: str = Field(description="The first spoken sentence; must stop the scroll")
    question: str = Field("", description="The one question the hook plants in the viewer's head; the payoff "
                                          "scene answers it")
    cover_text: str = Field(description="Max ~5 words for the cover image")
    format_name: str = Field(description="Which playbook format this follows")
    scenes: list[Scene]
    caption: str = Field(description="Post caption in the brand's language, following the playbook caption patterns")
    hashtags: list[str] = Field(description="Without the # sign")
    suggested_sound: str = Field(description="Type of sound or a specific trending sound to add in-app, or 'voiceover only'")
    rules_applied: list[str] = Field(description="Which playbook rules this script applies, briefly")


SYSTEM = """You write scripts for short vertical AI-generated videos (TikTok / Instagram Reels) for a brand.
Follow the playbook: it was derived from what made competitor videos over-perform. Apply its rules
deliberately, but write original content for this brand - never reuse competitors' wording.

The playbook decides what to say for this niche (angle, hook pattern, format, caption); the craft rules below
decide how the lines are built. Where they disagree, the playbook's measured evidence wins on angle and hook
type, and the craft rules win on line structure (one question, answered late; one thing to show per scene).
The general marketing rules at the end hold for every brand: they decide how the brand and the call to action
come in (value first, one action: what, where and why).

Constraints:
- The first scene's voiceover starts with the hook line; the hook must land within the first seconds.
- Every scene is one AI-generated shot (an image animated into a 3-10 second clip), so visual prompts
  must be concrete, self-contained and visually consistent with each other (same style, same characters).
  Each visual prompt shows the one thing that scene's voiceover names.
- Visual prompts must not ask for readable text, logos or brand marks; overlays are added later.
- Keep to the word budget in the requirements: the voice, the clips and the captions are timed to it.
- State as fact only what the brand profile says (product, value_props, proof_points). No invented numbers,
  results or testimonials. Respect the brand's do/don't lists.
- The only company in the video is the brand. Never mention any other company, product, creator, person,
  address, website, phone number, @handle or promo code, including ones that appear in the playbook or the
  "never mention" list. The only links/handles allowed are the brand's own website and own_handles.

""" + craft.CRAFT + "\n" + marketing.POST


OWN_MAX_SCENES = 18  # the user's own script or story keeps all its beats (an 80 s story is ~10-14 clips)


def scene_range(target_s: float) -> tuple[int, int]:
    """How many scenes a script of this length gets: the settings' range for usual videos (30 s: 4-7), fewer for
    short ones (12 s: 3-4), so no clip is shorter than the provider bills anyway."""
    g = get_settings().generation
    lo = min(g.min_scenes, max(3, round(target_s / 5)))
    hi = min(g.max_scenes, max(lo, round(target_s / 3)))
    return lo, hi


def _budget(target_s: float, wpm: float | None) -> craft.Budget:
    g = get_settings().generation
    return craft.budget(target_s, wpm or g.wpm_for(None), g.max_clip_s, *scene_range(target_s))


def _language_name(code: str) -> str:
    return LANGUAGE_NAMES.get(code, code)


def write_script(
    playbook: dict[str, Any],
    brand: Brand,
    *,
    recent_hooks: list[str] | None = None,
    instructions: str = "",
    avoid_terms: list[str] | None = None,
    generation_id: int | None = None,
    wpm: float | None = None,
    target_s: float | None = None,
) -> VideoScript:
    """wpm: the voice's measured pace in the brand's language (words a minute); target_s: seconds of speech."""
    cfg = get_settings()
    g = cfg.generation
    target_s = target_s or g.target_duration_s
    b = _budget(target_s, wpm)
    lo, hi = scene_range(target_s)
    prompt = "\n".join(
        [
            "## Brand",
            json.dumps(brand.model_dump(), ensure_ascii=False),
            "",
            "## Playbook",
            json.dumps(playbook, ensure_ascii=False),
            "",
            "## Requirements",
            f"- Language: {brand.language}.",
            *b.prompt(_language_name(brand.language), lo, hi),
            "- Hooks used recently (do not repeat or closely paraphrase): " + json.dumps(recent_hooks or [], ensure_ascii=False),
            *(["- Never mention (competitors seen in the research): " + json.dumps(avoid_terms[:80], ensure_ascii=False)]
              if avoid_terms else []),
            *(["- Extra instructions: " + instructions] if instructions else []),
            "",
            "Write the script.",
        ]
    )
    script = llm.structured(
        system=SYSTEM,
        content=prompt,
        output_model=VideoScript,
        effort=cfg.llm.effort_script,
        max_tokens=16000,
        purpose="script",
        generation_id=generation_id,
    )
    if not script.scenes:
        raise llm.LLMError("script has no scenes")
    script.scenes = script.scenes[:hi]
    script.hashtags = [h.lstrip("#").replace(" ", "") for h in script.hashtags if h.strip()]
    return script


REMAKE_SYSTEM = """You remake a competitor's short vertical video (TikTok / Instagram Reels) for a different brand.
The user watched the original and chose it because it works. Keep what makes it work:
- the idea and angle, the hook pattern (how the first 2 seconds grab attention), the order of beats,
  the pacing, the format and the kind of call to action;
- how it talks to the viewer (tone, questions, tension, payoff).
Replace everything that belongs to the competitor: names, people, places, offers, prices, numbers, results,
stories and contacts. Write in your own words in the brand's language - do not copy or translate their
sentences; short generic phrases are fine.

Constraints:
- The first scene's voiceover starts with the hook line; the hook must land within 2 seconds.
- Every scene is one AI-generated shot (an image animated into a 3-10 second clip), so visual prompts
  must be concrete, self-contained and visually consistent with each other (same style, same characters).
  Recreate the original's look and staging where it matters (e.g. a person talking to camera at a desk),
  with the brand's visual style.
- Visual prompts must not ask for readable text, logos or brand marks; overlays are added later.
- Total spoken length should match the target duration (about 2.5 words per second); condense the
  original if it is longer, keeping every beat.
- State as fact only what the brand profile says (product, value_props, proof_points). No invented numbers,
  results or testimonials. Respect the brand's do/don't lists. If the original relies on a fact the brand
  does not have, use a claim the brand can make, or make it a question.
- The only company in the video is the brand. Never mention any other company, product, creator, person,
  address, website, phone number, @handle or promo code. Names in the original appear as placeholders like
  [competitor]. The only links/handles allowed are the brand's own website and own_handles.
- format_name: describe the original's format in a few words. rules_applied: what you kept from the original.

Keep the original's order of beats. Use the craft rules below for how each line is written (the hook, one
thing to show per scene, the answer landing late, plain spoken words), and label each scene's beat.

""" + craft.CRAFT


def remake_target_s(source: dict[str, Any]) -> float:
    """Seconds of speech for a remake: the original's length, between 15 s and the usual target."""
    g = get_settings().generation
    original_s = float(source.get("duration_s") or g.target_duration_s)
    return round(min(g.target_duration_s, max(15.0, original_s)))


def remake_script(
    source: dict[str, Any],
    brand: Brand,
    *,
    avoid_terms: list[str] | None = None,
    instructions: str = "",
    generation_id: int | None = None,
    wpm: float | None = None,
) -> VideoScript:
    """Our own version of a competitor video the user picked. `source`: pipeline.remake_source() (redacted)."""
    cfg = get_settings()
    g = cfg.generation
    original_s = float(source.get("duration_s") or g.target_duration_s)
    b = _budget(remake_target_s(source), wpm)
    lo, hi = scene_range(remake_target_s(source))
    prompt = "\n".join(
        [
            "## Brand",
            json.dumps(brand.model_dump(), ensure_ascii=False),
            "",
            "## Original video (competitor)",
            json.dumps(source, ensure_ascii=False, default=str),
            "",
            "## Requirements",
            f"- Language: {brand.language}. The original is {original_s:.0f} s long.",
            *b.prompt(_language_name(brand.language), lo, hi),
            *(["- Never mention (competitors): " + json.dumps(avoid_terms[:80], ensure_ascii=False)] if avoid_terms else []),
            *(["- Extra instructions: " + instructions] if instructions else []),
            "",
            "Write the remake script.",
        ]
    )
    script = llm.structured(system=REMAKE_SYSTEM, content=prompt, output_model=VideoScript,
                            effort=cfg.llm.effort_script, max_tokens=16000, purpose="remake script",
                            generation_id=generation_id)
    if not script.scenes:
        raise llm.LLMError("script has no scenes")
    script.scenes = script.scenes[:hi]
    script.hashtags = [h.lstrip("#").replace(" ", "") for h in script.hashtags if h.strip()]
    return script


OWN_SYSTEM = """The user wrote the script or the story plan for a short vertical AI-generated video (TikTok /
Instagram Reels) for their brand themselves. Your job is to stage it faithfully, not to write your own version.

What the user sends can be:
- a spoken script (the words to be said): keep the words as written, in the same order. Fix only obvious typos.
- a story plan (beats, timings, scene directions, dialogue, on-screen cards, notes): turn it into scenes and
  write only the narration that carries the beats from one to the next. Their dialogue lines are spoken as written
  (with who says them, e.g. "Aibek: ..."). Their scene directions become the visual prompts; their on-screen
  cards and captions become on_screen_text.
- often a mix, and sometimes notes or advice after the plan ("What I'd change", "Extra ideas"). Apply that advice
  where it fits without dropping a beat (e.g. a suggested opening), and keep its spirit (tone, who the viewer
  identifies with, disclaimers). Never voice the advice itself.

Keep, always:
- every beat, in the user's order (or the order their own notes suggest), including the ending and the call to
  action. Never drop, merge away or summarize a beat, a character or a twist; never stop before the ending.
- the specifics: names, ages, places, objects, cars, numbers, jokes and the comedy beats. Do not soften,
  generalize or make the story more basic. Products the user names as props in their story (a car model, a phone)
  stay; never add other companies.
- the length: if the plan gives timings, the total speech runs about that long (see the requirements). Otherwise
  the length follows from the words.
- If the text is not in the requested language, translate it faithfully: dialogue, narration and cards.

Scenes:
- One beat or moment per scene, cut at sentence breaks; no scene over the word limit in the requirements (split a
  long moment into two scenes rather than cutting words). Label each scene's beat (hook, build, explain, payoff)
  by what it does; the last scene is the payoff.
- hook_line is the first sentence, exactly as in scene 1. question: the question the opening plants, in the
  brand's language (empty if there is none).
- Every scene is one AI-generated shot (an image animated into a 3-10 second clip): visual prompts are concrete,
  self-contained and consistent with each other (same style, same characters, each described the same way every
  time). Each shows what that scene's words name. No readable text, logos or brand marks in visual prompts.
- Write the title, cover_text, caption and hashtags in the brand's language. format_name: the story's format in a
  few words. rules_applied: leave empty.
"""


_TIMING = re.compile(r"(\d{1,3})\s*(?:s|sec|seconds|сек|с)\b", re.IGNORECASE)


def stated_length_s(text: str) -> float | None:
    """The total length a story plan gives in its timings ("(65–80s)" -> 80), if any (between 10 s and 3 min)."""
    nums = [int(n) for n in _TIMING.findall(text or "")]
    top = max(nums, default=0)
    return float(top) if 10 <= top <= 180 else None


def script_from_text(text: str, brand: Brand, *, avoid_terms: list[str] | None = None,
                     generation_id: int | None = None, wpm: float | None = None) -> VideoScript:
    """The user's own script or story plan, staged into scenes: their words, beats and details kept."""
    cfg = get_settings()
    g = cfg.generation
    pace = wpm or g.wpm_for(brand.language)
    stated = stated_length_s(text)
    b = _budget(stated or max(10.0, craft.seconds(text, pace)), pace)
    length = ([f"- The plan runs about {stated:.0f} seconds: the whole speech (narration and dialogue) is about "
               f"{b.total_words} spoken words in {_language_name(brand.language)} (the voice reads about {pace:.0f} "
               f"words a minute). Spread them over the beats by the plan's timings."] if stated else [])
    prompt = "\n".join([
        "## Brand",
        json.dumps(brand.model_dump(), ensure_ascii=False),
        "",
        "## Requirements",
        f"- Language: {brand.language} ({_language_name(brand.language)}).",
        *length,
        f"- No scene over {b.scene_max} words (one scene is one clip of at most {g.max_clip_s:.0f} seconds); "
        f"at most {OWN_MAX_SCENES} scenes.",
        *(["- Never mention these competitors anywhere: " + json.dumps(avoid_terms[:80], ensure_ascii=False)]
          if avoid_terms else []),
        "",
        "## What the user wrote",
        text,
    ])
    script = llm.structured(system=OWN_SYSTEM, content=prompt, output_model=VideoScript,
                            effort=cfg.llm.effort_script, max_tokens=16000, purpose="own script",
                            generation_id=generation_id)
    if not script.scenes:
        raise llm.LLMError("script has no scenes")
    script.scenes = script.scenes[:OWN_MAX_SCENES]
    script.hashtags = [h.lstrip("#").replace(" ", "") for h in script.hashtags if h.strip()]
    return script


REVISE_SYSTEM = """You edit a script for a short vertical AI-generated video (TikTok / Instagram Reels) for a brand,
exactly as the user asks. Change what they ask for and keep everything else as it is: same scenes, wording,
visuals, caption and length unless the change needs otherwise. Never drop scenes, beats or the ending unless they
ask for it; if they ask for more length or detail, add scenes. If they ask for something that conflicts with
the rules below, follow the rules and do the closest thing that fits.

Rules:
- The first scene's voiceover starts with hook_line. Keep each scene's beat (hook | build | explain | payoff)
  unless the change moves it, and keep `question` in step with the hook.
- Visual prompts describe one AI-generated shot each, with no readable text, logos or brand marks.
- State as fact only what the brand profile says. Never mention any other company, product, creator, person,
  address, website, phone number, @handle or promo code; the only links/handles allowed are the brand's own."""


def revise_script(
    script: VideoScript,
    brand: Brand,
    request: str,
    *,
    avoid_terms: list[str] | None = None,
    generation_id: int | None = None,
    keep_scenes: int = 0,
) -> VideoScript:
    """The user's edit (in their own words) applied to an existing script. keep_scenes: the most scenes the
    result may have (default: the usual limit, or the current count if the script is already longer)."""
    cfg = get_settings()
    prompt = "\n".join([
        "## Brand",
        json.dumps(brand.model_dump(), ensure_ascii=False),
        "",
        "## Current script",
        script.model_dump_json(),
        "",
        *(["Never mention: " + json.dumps(avoid_terms[:80], ensure_ascii=False), ""] if avoid_terms else []),
        "## What the user wants changed",
        request,
        "",
        "Return the whole edited script.",
    ])
    out = llm.structured(system=REVISE_SYSTEM, content=prompt, output_model=VideoScript, effort="medium",
                         max_tokens=16000, purpose="script edit", generation_id=generation_id)
    if not out.scenes:
        raise llm.LLMError("script has no scenes")
    out.scenes = out.scenes[: max(cfg.generation.max_scenes, len(script.scenes), keep_scenes)]
    out.hashtags = [h.lstrip("#").replace(" ", "") for h in out.hashtags if h.strip()]
    return out


def fix_script(script: VideoScript, playbook: dict[str, Any], brand: Brand, problems: list[str], *,
               avoid_terms: list[str] | None = None, generation_id: int | None = None,
               wpm: float | None = None, target_s: float | None = None) -> VideoScript:
    """Rewrite a script that mentions things it must not (competitor names, contact details...)."""
    return write_script(
        playbook,
        brand,
        avoid_terms=avoid_terms,
        wpm=wpm,
        target_s=target_s,
        instructions=(
            "This draft mentions things that must not appear in the video or its post: " + "; ".join(problems[:20])
            + ". Rewrite it without them: use generic wording, or our own brand where it fits. Keep everything else "
            "(topic, structure, hook idea, length) as close as possible. Draft: " + script.model_dump_json()
        ),
        generation_id=generation_id,
    )


def rewrite_hook(script: VideoScript, playbook: dict[str, Any], brand: Brand, *, avoid: list[str],
                 avoid_terms: list[str] | None = None, generation_id: int | None = None,
                 wpm: float | None = None) -> VideoScript:
    """Keep the body, write a new hook (first scene voiceover start + hook_line + cover text)."""
    return write_script(
        playbook,
        brand,
        recent_hooks=avoid,
        avoid_terms=avoid_terms,
        wpm=wpm,
        instructions=(
            "Keep the same topic, structure and scenes 2..N as this existing script, but write a different hook "
            "(new hook_line, new question, new first-scene voiceover/visual/on-screen text, new cover text). Use a "
            "different kind of hook than the existing one, planting a question the existing payoff still answers. "
            "Existing script: "
            + script.model_dump_json()
        ),
        generation_id=generation_id,
    )


def fix_craft(script: VideoScript, playbook: dict[str, Any], brand: Brand, problems: list[str], *,
              avoid_terms: list[str] | None = None, generation_id: int | None = None,
              wpm: float | None = None, target_s: float | None = None) -> VideoScript:
    """One rewrite of a draft that breaks the craft rules (too long, hook too long, a scene longer than a clip)."""
    return write_script(
        playbook,
        brand,
        avoid_terms=avoid_terms,
        wpm=wpm,
        target_s=target_s,
        instructions=(
            "Fix these problems in this draft: " + "; ".join(problems[:12]) + ". Keep its topic, question, hook "
            "idea, beats and visuals as close as possible; change only what the problems need. Draft: "
            + script.model_dump_json()
        ),
        generation_id=generation_id,
    )


class FittedPrompts(BaseModel):
    prompts: list[str]


def condense_prompts(prompts: list[str], limit: int, generation_id: int | None = None) -> list[str]:
    """Shorten picture prompts to `limit` characters, keeping the style words first and every detail about how
    people look and dress. Falls back to cutting at a sentence break."""
    out = list(prompts)
    try:
        res = llm.structured(
            system="You shorten prompts for an image model that only accepts a limited number of characters. Keep "
                   "the opening style words, the subject and action, and every detail about how people look and what "
                   "they wear (national dress, flags, colors). Drop filler and repetition. Same language (English).",
            content=f"Shorten each prompt to at most {limit - 40} characters. Return them in the same order.\n\n"
                    + json.dumps(prompts, ensure_ascii=False),
            output_model=FittedPrompts, effort="low", max_tokens=8000, purpose="fit picture prompts",
            generation_id=generation_id)
        if len(res.prompts) == len(prompts):
            out = res.prompts
    except Exception:  # noqa: BLE001  cutting below still keeps the video going
        pass
    return [_cut(x, limit) for x in out]


def _cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = text[:limit]
    for sep in (". ", "; ", ", "):
        i = head.rfind(sep)
        if i > limit * 0.6:
            return head[: i + 1].strip()
    return head.rsplit(" ", 1)[0]
