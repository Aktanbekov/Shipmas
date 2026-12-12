"""Middleman's pre-spend script checks, written as tests.

Stdlib + craft.py only, so this exact file also runs inside a Luxor Sandbox, next to a copy of craft.py.
A script is plain data (JSON):
  {"hook_line": str, "question": str, "scenes": [voiceover, ...], "target_s": 30, "wpm": 150, "max_clip_s": 10}
Each check returns None when it passes, or the problem in one sentence.
"""

from __future__ import annotations

from typing import Any

try:
    from middleman.generate import craft
except ImportError:  # inside the sandbox: craft.py sits next to this file
    import craft  # type: ignore[no-redef]


def _scenes(s: dict[str, Any]) -> list[str]:
    return [str(v or "") for v in s.get("scenes") or []]


def _budget(s: dict[str, Any]):
    n = max(len(_scenes(s)), 1)
    return craft.budget(float(s["target_s"]), float(s["wpm"]), float(s["max_clip_s"]), n, n)


def check_length(s: dict[str, Any]) -> str | None:
    total = sum(craft.seconds(v, float(s["wpm"])) for v in _scenes(s))
    target = float(s["target_s"])
    if total > target * 1.25:
        return f"the voiceover runs about {total:.0f} s, but the target is {target:.0f} s (at most {target * 1.25:.0f} s)"
    if total < target * 0.75:
        return f"the voiceover runs only about {total:.0f} s, but the target is {target:.0f} s (at least {target * 0.75:.0f} s)"
    return None


def check_hook_short(s: dict[str, Any]) -> str | None:
    words, limit = craft.count_words(s.get("hook_line") or ""), _budget(s).hook_line_max
    if not words:
        return "there is no hook line"
    if words > limit:
        return f"the hook line is {words} words, but at {float(s['wpm']):.0f} words a minute only {limit} fit in the first 4 seconds"
    return None


def check_scene1_starts_with_hook(s: dict[str, Any]) -> str | None:
    scenes, hook = _scenes(s), craft._norm(s.get("hook_line") or "")
    if not scenes:
        return "the script has no scenes"
    if hook and not craft._norm(scenes[0]).startswith(hook[: max(12, len(hook) // 2)]):
        return "scene 1's voiceover doesn't start with the hook line"
    return None


def check_scenes_fit_one_clip(s: dict[str, Any]) -> str | None:
    limit = float(s["max_clip_s"])
    for i, v in enumerate(_scenes(s), 1):
        sec = craft.seconds(v, float(s["wpm"]))
        if sec > limit:
            return f"scene {i} runs about {sec:.0f} s, but one video clip is at most {limit:.0f} s"
    return None


def check_no_filler_opener(s: dict[str, Any]) -> str | None:
    scenes = _scenes(s)
    first = f" {craft._norm(scenes[0])} " if scenes else ""
    for phrase in craft.FILLER:
        if f" {craft._norm(phrase)} " in first:
            return f'scene 1 opens with the filler phrase "{phrase}"'
    return None


# (test name, title, function). Names sort in run order, so the first failure is the earliest check.
CHECKS = [
    ("test_1_length_on_target", "Length is on target", check_length),
    ("test_2_hook_is_short", "Hook lands in 4 seconds", check_hook_short),
    ("test_3_scene1_starts_with_hook", "Scene 1 starts with the hook", check_scene1_starts_with_hook),
    ("test_4_scenes_fit_one_clip", "Every scene fits one clip", check_scenes_fit_one_clip),
    ("test_5_no_filler_opener", "No filler opener", check_no_filler_opener),
]


def run_all(script: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for name, title, fn in CHECKS:
        problem = fn(script)
        out.append({"name": name, "title": title, "ok": problem is None, "message": problem or ""})
    return out
