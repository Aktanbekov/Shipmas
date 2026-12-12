"""Turn comparison stats + top-video examples into a playbook of rules (Claude)."""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, Field

from middleman import guard, llm
from middleman.config import get_settings


class PlaybookRule(BaseModel):
    rule: str = Field(description="Imperative, specific, testable. e.g. 'Cut to a new shot within the first 0.8s'")
    category: Literal["hook", "structure", "pacing", "visual", "audio", "caption", "cta", "topic"]
    evidence: str = Field(description="Which stats and which example posts support this")
    confidence: Literal["high", "medium", "low"]
    how_to_apply: str = Field(description="How a script writer should apply it in an AI-generated video")


class FormatTemplate(BaseModel):
    name: str
    when_to_use: str
    beats: list[str] = Field(description="Ordered beats, each one short line, e.g. '0-2s: bold claim on screen'")
    target_duration_s: int


class PlaybookContent(BaseModel):
    summary: str = Field(description="3-5 sentences: what separates the top videos in this niche")
    rules: list[PlaybookRule]
    hook_bank: list[str] = Field(description="10-20 hook lines adapted to the niche (not copied verbatim)")
    formats: list[FormatTemplate]
    caption_patterns: list[str]
    hashtag_strategy: str
    sounds_worth_using: list[str] = Field(description="Trending or recurring sounds seen in top videos, if any")
    caveats: str = Field(description="Where the data is thin or could be luck/timing rather than content")


SYSTEM = """You are a short-form video strategist. You get statistics comparing each account's top posts
against its typical posts, plus detailed examples of the top posts. Every number is relative to the same
account, so big and small accounts count equally. Top posts come in three kinds:
- viral: far more views than the account usually got at that time (views_vs_usual)
- hidden gem: ordinary views, but far more shares, saves or comments per view than the account usually gets
  for that many views (engagement_vs_usual) - the audience valued it even though it was not pushed widely
- above average: clearly better than usual, but neither of the above (used when an account has few hits)

Write a playbook a script writer can follow to make new AI-generated videos for a different brand in
this niche. Rules must be grounded in the evidence you were given: cite the measured differences and
example posts. Prefer rules supported by consistent differences across several accounts; mark rules
that rest on one or two examples as low confidence. Never tell the writer to copy footage, scripts,
or audio from the examples - extract the pattern, not the content. Note that correlation is not
causation and say where luck, timing or trends could explain a difference.

The examples are redacted: competitors' names, handles, links, phone numbers, addresses and promo codes appear as
placeholders like [competitor] or [link]. Keep the playbook generic: never name a competitor, creator, business,
product, place or website, and never include contact details or promo codes, not even in the hook bank or
evidence (refer to examples by account number, e.g. "account 2's top video")."""


def _example_block(ex: dict[str, Any], terms: list[str], account_no: int) -> str:
    keep = {
        "account": f"account {account_no}",
        "platform": ex.get("platform"),
        "kind": ex.get("kind"),
        "views_vs_usual": ex.get("outlier_score"),
        "engagement_vs_usual": ex.get("engagement"),
        "views": ex.get("views"),
        "share_rate": ex.get("share_rate"),
        "save_rate": ex.get("save_rate"),
        "caption": (ex.get("caption") or "")[:400],
        "sound": ex.get("sound_name"),
        "labels": ex.get("vision"),
        "features": ex.get("features"),
        "transcript_start": (ex.get("transcript") or "")[:500],
        "top_comments": [c.get("text", "")[:160] for c in (ex.get("top_comments") or [])[:6]],
    }
    labels = dict(keep["labels"] or {})
    labels.pop("identifying_details", None)
    keep["labels"] = labels
    return json.dumps(guard.redact_deep(keep, terms), ensure_ascii=False, default=str)


def synthesize(comparison: dict[str, Any], examples: list[dict[str, Any]], terms: list[str] | None = None) -> PlaybookContent:
    """`terms`: competitor names/details to redact from the examples and from the result."""
    terms = terms or []
    numbers: dict[str, int] = {}
    for e in examples:
        numbers.setdefault(str(e.get("account")), len(numbers) + 1)
    cfg = get_settings()
    findings = comparison.get("findings", [])[:30]
    text = [
        f"Data: {comparison.get('n_outliers')} top posts vs {comparison.get('n_normals')} typical posts "
        f"across {comparison.get('n_accounts')} accounts."
        + (" Sample is small - be conservative with confidence." if comparison.get("low_confidence") else ""),
        "",
        "## Measured differences (top vs typical posts, ranked)",
        *[f"- {f['text']}" for f in findings],
        "",
        "Feature glossary: motion = frame-widths/second of optical flow; first_cut_s = time of first cut; "
        "speech_start_s = when speech begins; loudness_hook_delta_db = loudness in first 2s minus average; "
        "loop_similarity = how similar the last frame is to the first (1 = seamless loop); "
        "face_* = detected faces; *_rate = per view.",
        "",
        "## Top video examples (best first)",
        *[_example_block(e, terms, numbers[str(e.get("account"))]) for e in examples],
    ]
    content = llm.structured(
        system=SYSTEM,
        content="\n".join(text),
        output_model=PlaybookContent,
        effort=cfg.llm.effort_analysis,
        max_tokens=16000,
        purpose="playbook",
    )
    return PlaybookContent.model_validate(guard.redact_deep(content.model_dump(), terms))


def to_markdown(p: PlaybookContent, version: int, stats: dict[str, Any]) -> str:
    lines = [
        f"# Playbook v{version}",
        f"_{stats.get('n_outliers', '?')} top videos vs {stats.get('n_normals', '?')} typical ones, "
        f"{stats.get('n_accounts', '?')} accounts_",
        "",
        p.summary,
        "",
        "## Rules",
    ]
    for i, r in enumerate(p.rules, 1):
        lines += [f"{i}. **{r.rule}** ({r.category}, {r.confidence})", f"   - Evidence: {r.evidence}", f"   - Apply: {r.how_to_apply}"]
    lines += ["", "## Hook bank", *[f"- {h}" for h in p.hook_bank], "", "## Formats"]
    for f in p.formats:
        lines += [f"**{f.name}** (~{f.target_duration_s}s) - {f.when_to_use}", *[f"  - {b}" for b in f.beats]]
    lines += [
        "",
        "## Captions",
        *[f"- {c}" for c in p.caption_patterns],
        "",
        f"**Hashtags:** {p.hashtag_strategy}",
        "",
        "**Sounds:** " + (", ".join(p.sounds_worth_using) or "none stood out"),
        "",
        f"**Caveats:** {p.caveats}",
    ]
    return "\n".join(lines)
