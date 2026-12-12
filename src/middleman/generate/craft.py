"""Script craft: how a short narrated video is built, line by line, for any brand.

Adapted from the faceless-shorts scriptwriter method (Hook -> Build -> Explain -> Payoff, one question planted
in the first line and answered late, one thing to show per line). The playbook decides *what* to say for a
niche (angle, hook pattern, format); these rules decide *how* the lines are built. `review()` measures a
script against them before any money is spent on voice or video.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

BEATS = ("hook", "build", "explain", "payoff")

CRAFT = """## How the script is built (applies to every video, whatever the niche)

Five ideas carry a short narrated video:
1. A thing at the center. One concrete object, moment or situation the picture can show: a crumpled receipt,
   a phone with 40 unread messages, a customer staring at an empty shelf. Not an abstract benefit ("save time",
   "grow your business"). If you can't point at it, pick a different angle.
2. One question, answered late. The first line plants a single question the viewer needs answered. The answer
   (often where the product or the insight comes in) lands in the payoff, near the end. Answer it early and there
   is no reason to stay.
3. Someone does something. Follow one person (a customer, the founder, a worker, or "you") doing something
   specific. "Aibek closes the shop, opens his laptop and counts the same stock for the third time" holds
   attention; "business owners struggle with inventory" loses it.
4. Something new every few seconds: a new question, a surprise or a turn. A line that only repeats the last one
   is where people swipe.
5. Show the reason. Every line is a cause and an effect and names one thing the picture can show at that second.
   A line with nothing to show is commentary: cut it or give it a subject.

The four parts (each scene is one beat):
- hook (scene 1): open inside the strangest, highest-stakes moment, before any explanation. Three beats in one
  breath: the fact, the twist of the knife, the open question. It states the stakes, never the topic: "Every
  morning, 30% of this bakery's bread goes in the bin. The owner bakes it anyway." beats "Let's talk about food
  waste". Four kinds of hook: the stakes (a loss, a prize, a ban); the strange act first; the clock is running;
  it's about you ("Your phone already knows when you'll quit your gym."). Pick the kind the playbook's evidence
  favors for this niche.
- build: follow the person or the object; each scene adds a new question, a surprise or a turn. Turn straight
  after the hook with one carrying phrase ("Here's the thing: ...", "So she tries ...").
- explain: show how it works or why it happens, one step per scene, each naming one thing to show.
  A little after the middle, reset attention: a false finish ("Problem solved. ...Right? Not quite."), a
  return to the opening moment, or "But that's not the worst part".
- payoff (last scene): the answer to the hook's question, short and late. Then the last line belongs to the
  viewer: what to notice or do next time, and the call to action if there is one. Concrete, not a moral.
  If it leads back into the first line, the video loops.

Writing the lines:
- Write for the ear, like telling a friend a good story. Short sentences, one image each, but flowing; a
  script of two-word fragments sounds like a list.
- Pick a tense for the story and hold it (present tense puts the viewer inside the moment).
- Numbers the ear can hold ("twice as fast", "off by five minutes"). Exact figures go in on_screen_text.
- Write the pause: "..." before the word that lands. A few per video, not one per line.
- Plain words. No greeting, no "Did you know", no "In this video", no "little did they know", "game-changer",
  "revolutionary", "changed everything", "delve", "testament", no line that announces what is about to be said.
  The same in any language (e.g. no "Всем привет", "В этом видео", "А вы знали").
- Humor is welcome when the picture can play it; never at a real person's expense.

Truth and staging:
- Facts about the brand come only from its proof_points; nothing invented (numbers, results, quotes,
  testimonials). A general fact about the world must be common knowledge, or leave it out.
- Staging is allowed: an illustrative customer, a dramatized moment. It may show how the moment feels; it may
  not present a made-up result as real. An illustrative person is never presented as a real customer review.

Safe to publish (never, whatever the brand):
- promises of income or guaranteed results; financial or investment advice;
- medical, drug, diet or dosage advice, or anything presented as a cure;
- gambling, or anything that reads as a method to cheat, steal or get around a rule;
- stories built on children or children in danger;
- sex, hate, current political fights, religion as the point;
- a real tragedy used as a hook; other people's films, songs, characters or brands.
"""

# Phrases that announce instead of saying. Hard problem in the hook, a note elsewhere.
FILLER = [
    "did you know", "in this video", "little did they know", "the rest is history", "game-changer", "game changer",
    "changed everything", "delve", "testament to", "hey guys", "hi guys", "let's talk about",
    "всем привет", "в этом видео", "а вы знали", "давайте поговорим", "сегодня я расскажу", "сегодня поговорим",
]

_WORD = re.compile(r"\w+(?:['’\-.,]\w+)*", re.UNICODE)


def count_words(text: str) -> int:
    """Spoken words. A number with four or more digits (a year, a price) is said as two."""
    n = 0
    for w in _WORD.findall(text or ""):
        digits = sum(ch.isdigit() for ch in w)
        n += 2 if digits >= 4 and digits >= len(w) - 2 else 1
    return n


def pauses(text: str) -> int:
    return (text or "").count("...") + (text or "").count("…")


def seconds(text: str, wpm: float, pause_s: float = 0.25) -> float:
    return count_words(text) / wpm * 60 + pauses(text) * pause_s


def beat_plan(n: int) -> list[str]:
    """Beat of each scene for an n-scene script: one hook, a payoff at the end (two from 7 scenes), and the
    middle split between build (first, the larger half) and explain."""
    n = max(n, 3)
    payoff = 2 if n >= 7 else 1
    middle = n - 1 - payoff
    build = (middle + 1) // 2
    return ["hook"] + ["build"] * build + ["explain"] * (middle - build) + ["payoff"] * payoff


@dataclass
class Budget:
    """Word targets for one script."""

    wpm: float
    target_s: float
    total_words: int
    hook_line_max: int  # first sentence: lands in the first ~4 seconds
    scene_max: int  # a scene is one clip, at most max_clip_s long
    plans: dict[int, list[str]] = field(default_factory=dict)

    def prompt(self, language_name: str, min_scenes: int, max_scenes: int) -> list[str]:
        lines = [
            f"- Length: about {self.target_s:.0f} seconds of speech = about {self.total_words} spoken words in "
            f"{language_name} (the voice reads about {self.wpm:.0f} words a minute; a 4+ digit number counts as two "
            f"words, each '...' adds a quarter second).",
            f"- hook_line (the first sentence) at most {self.hook_line_max} words; no scene over {self.scene_max} "
            f"words (one scene is one clip of at most {self.scene_max * 60 / self.wpm:.0f} seconds).",
            f"- {min_scenes}-{max_scenes} scenes, each one beat. Beats by scene count: "
            + "; ".join(f"{n}: {', '.join(p)}" for n, p in self.plans.items()) + ".",
        ]
        return lines


def budget(target_s: float, wpm: float, max_clip_s: float, min_scenes: int, max_scenes: int) -> Budget:
    return Budget(
        wpm=wpm,
        target_s=target_s,
        total_words=round(target_s * wpm / 60),
        hook_line_max=max(6, round(4.0 * wpm / 60)),
        scene_max=max(8, int(max_clip_s * wpm / 60)),
        plans={n: beat_plan(n) for n in range(min_scenes, max_scenes + 1)},
    )


@dataclass
class CraftReport:
    words: int
    seconds: float
    wpm: float
    scene_words: list[int]
    scene_seconds: list[float]
    pauses: int
    problems: list[str]  # worth one automatic rewrite
    notes: list[str]  # shown to the user, no rewrite
    hook_problems: list[str] = field(default_factory=list)  # the problems that are about the hook (scene 1)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", (text or "").lower()).split())


def review(script: Any, *, wpm: float, target_s: float, max_clip_s: float, pause_s: float = 0.25) -> CraftReport:
    """Measure a VideoScript against the craft rules. Nothing here calls a paid service."""
    scenes = list(script.scenes)
    texts = [sc.voiceover or "" for sc in scenes]
    sw = [count_words(t) for t in texts]
    ss = [round(seconds(t, wpm, pause_s), 1) for t in texts]
    total_s = round(sum(ss), 1)
    n_pauses = sum(pauses(t) for t in texts)
    b = budget(target_s, wpm, max_clip_s, len(scenes), len(scenes))
    problems: list[str] = []
    notes: list[str] = []

    if total_s > target_s * 1.25:
        problems.append(f"the speech runs about {total_s:.0f} s, the target is {target_s:.0f} s: cut about "
                        f"{sum(sw) - b.total_words} words (tighten lines, don't drop the answer)")
    elif total_s < target_s * 0.75:
        problems.append(f"the speech runs only about {total_s:.0f} s, the target is {target_s:.0f} s: add about "
                        f"{b.total_words - sum(sw)} words of story (a new turn, not repetition)")
    hook = script.hook_line or ""
    hook_problems: list[str] = []
    if count_words(hook) > b.hook_line_max:
        hook_problems.append(f"hook_line is {count_words(hook)} words; at most {b.hook_line_max}, so it lands in "
                             f"the first seconds")
    if scenes and hook and not _norm(texts[0]).startswith(_norm(hook)[: max(12, len(_norm(hook)) // 2)]):
        hook_problems.append("scene 1's voiceover must start with hook_line")
    for i, s in enumerate(ss, 1):
        if s > max_clip_s:
            (hook_problems if i == 1 else problems).append(
                f"scene {i} runs about {s:.0f} s, but one clip is at most {max_clip_s:.0f} s: split it or cut it")
    first = _norm(texts[0]) if texts else ""
    for phrase in FILLER:
        p = _norm(phrase)
        if p and (f" {p} " in f" {first} "):
            hook_problems.append(f'scene 1 says "{phrase}": open inside the moment instead')
        elif p and any(f" {p} " in f" {_norm(t)} " for t in texts[1:]):
            notes.append(f'filler phrase "{phrase}"')

    beats = [getattr(sc, "beat", "") or "" for sc in scenes]
    if any(beats):
        if beats[0] != "hook":
            notes.append("scene 1 is not marked as the hook")
        if beats[-1] != "payoff":
            notes.append("the last scene is not the payoff")
        if "explain" not in beats and len(scenes) >= 4:
            notes.append("no scene explains how or why")
    if not (getattr(script, "question", "") or "").strip():
        notes.append("no question planted by the hook")
    if n_pauses == 0 and target_s >= 25:
        notes.append("no written pause (...) before a line that lands")
    elif n_pauses > max(2, len(scenes)):
        notes.append(f"{n_pauses} written pauses: too many slow the video down")
    return CraftReport(words=sum(sw), seconds=total_s, wpm=round(wpm), scene_words=sw, scene_seconds=ss,
                       pauses=n_pauses, problems=hook_problems + problems, notes=notes, hook_problems=hook_problems)
