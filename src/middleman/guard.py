"""Keep competitors' identifying details out of our videos.

Competitor videos often say who they are: a company or product name, the creator's handle, a website, a
phone number, a shop address, a promo code. Three layers keep those out of what we publish:

1. Analysis: the vision labeler lists such details per video (`identifying_details`); together with the account
   handles they form the project's list of competitor terms.
2. Playbook: examples are redacted (terms and generic patterns become "[competitor]", "[link]", ...) before
   Claude sees them, and the finished playbook is redacted again.
3. Script: every text field of a script (voiceover, overlays, caption, hashtags, cover, image prompts) is checked
   before any money is spent on voice or video. A failing script is rewritten once; if it still fails, the video
   is stopped.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from middleman.config import Brand

# Any domain ending (new ones like .coffee are common), except file extensions that look like domains.
NOT_TLDS = "js|ts|py|md|txt|jpg|jpeg|png|gif|mp3|mp4|mov|pdf|csv|json|html|css|exe|zip"
TLDS = rf"(?!(?:{NOT_TLDS})\b)[a-z]{{2,12}}"

PATTERNS: dict[str, re.Pattern[str]] = {
    "link": re.compile(rf"(?:https?://|www\.)\S+|\b[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)*\.{TLDS}\b(?:/\S*)?", re.I),
    "email": re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),
    "handle": re.compile(r"(?<![\w@.])@[A-Za-z0-9_](?:[A-Za-z0-9_.]{1,29})"),
    "phone": re.compile(r"(?<![\w+])\+?\d[\d\s().-]{7,}\d(?!\w)"),
    "address": re.compile(
        r"\b\d{1,5}\s+(?:[A-Z][\w'-]*\s+){0,3}"
        r"(?:Street|St\.?|Avenue|Ave\.?|Road|Rd\.?|Boulevard|Blvd\.?|Lane|Ln\.?|Drive|Dr\.?|Way|Plaza|Square|Sq\.?)(?!\w)"
    ),
    "promo code": re.compile(r"(?i:\b(?:code|promo|coupon|promocode)\b)\s*[:\-]?\s*\b(?=[A-Z0-9]*\d|[A-Z]{4,})[A-Z0-9]{4,}\b"),
}
PLACEHOLDER = {"link": "[link]", "email": "[email]", "handle": "[handle]", "phone": "[phone]", "address": "[address]",
               "promo code": "[promo code]", "term": "[competitor]"}

# Too generic to treat as identifying even if a labeler lists them.
GENERIC = {
    "app", "ai", "tiktok", "instagram", "reels", "youtube", "google", "apple", "iphone", "android", "chatgpt",
    "openai", "amazon", "facebook", "meta", "the", "and", "you", "your", "our", "we", "link in bio", "bio",
}


@dataclass(frozen=True)
class Leak:
    field: str
    kind: str
    value: str

    def __str__(self) -> str:
        return f"{self.kind} '{self.value}' in {self.field}"


def _alnum(s: str) -> str:
    return re.sub(r"[^0-9a-zа-яё]", "", s.lower())


def _allowed(brand: Brand | None) -> tuple[set[str], set[str], str]:
    """(allowed domains, allowed @handles, brand text) for our own brand."""
    if brand is None:
        return set(), set(), ""
    domains = set()
    if brand.website:
        host = urlparse(brand.website if "//" in brand.website else "https://" + brand.website).netloc.lower()
        if host:
            domains.add(host.removeprefix("www."))
    handles = {h.lower().lstrip("@") for h in brand.own_handles if h.strip()}
    text = " ".join(str(v) for v in brand.model_dump().values() if v).lower()
    return domains, handles, text


def handle_variants(handle: str) -> list[str]:
    h = handle.strip().lstrip("@")
    out = [h]
    spaced = re.sub(r"[_.]+", " ", h).strip()
    if spaced != h:
        out.append(spaced)
    return out


def clean_terms(terms: Iterable[str], brand: Brand | None = None) -> list[str]:
    """Drop short/generic terms and anything that is part of our own brand profile."""
    _, own_handles, brand_text = _allowed(brand)
    out: dict[str, str] = {}
    for t in terms:
        t = re.sub(r"\s+", " ", str(t)).strip().strip("@#\"'“”«»")
        key = t.lower()
        if len(_alnum(t)) < 3 or key in GENERIC or key in own_handles:
            continue
        if brand_text and re.search(rf"(?<!\w){re.escape(key)}(?!\w)", brand_text):
            continue  # e.g. a city or a generic product word our own brand also uses
        out.setdefault(key, t)
    return sorted(out.values(), key=lambda x: (-len(x), x.lower()))


def _term_re(term: str) -> re.Pattern[str]:
    return re.compile(rf"(?<!\w){re.escape(term)}(?!\w)", re.I)


def redact(text: str, terms: list[str]) -> str:
    """Replace competitor terms and generic identifying patterns with placeholders."""
    if not text:
        return text
    for t in terms:  # longest first (clean_terms sorts)
        text = _term_re(t).sub(PLACEHOLDER["term"], text)
    for kind in ("email", "link", "handle", "phone", "address", "promo code"):
        pat = PATTERNS[kind]
        text = pat.sub(lambda m, k=kind: m.group(0) if k == "phone" and _digits(m.group(0)) < 9 else PLACEHOLDER[k], text)
    return text


def redact_deep(value: Any, terms: list[str]) -> Any:
    """Redact every string inside nested dicts/lists (e.g. a playbook)."""
    if isinstance(value, str):
        return redact(value, terms)
    if isinstance(value, list):
        return [redact_deep(v, terms) for v in value]
    if isinstance(value, dict):
        return {k: redact_deep(v, terms) for k, v in value.items()}
    return value


def _digits(s: str) -> int:
    return sum(c.isdigit() for c in s)


def find_leaks(fields: dict[str, str], terms: list[str], brand: Brand | None = None,
               hashtags: list[str] | None = None) -> list[Leak]:
    """Competitor terms and identifying patterns in our own text. Our brand's site and handles are allowed."""
    domains, own_handles, _ = _allowed(brand)
    leaks: list[Leak] = []
    for field, text in fields.items():
        if not text:
            continue
        for t in terms:
            if _term_re(t).search(text):
                leaks.append(Leak(field, "competitor name", t))
        for kind, pat in PATTERNS.items():
            for m in pat.finditer(text):
                v = m.group(0)
                if kind == "phone" and _digits(v) < 9:
                    continue
                if kind in ("link", "email") and any(d in v.lower() for d in domains):
                    continue
                if kind == "handle" and v.lower().lstrip("@") in own_handles:
                    continue
                if kind == "link" and PATTERNS["email"].search(text[max(0, m.start() - 40):m.end()]):
                    continue  # the domain part of an email, reported as email
                leaks.append(Leak(field, kind, v))
    for tag in hashtags or []:
        a = _alnum(tag)
        for t in terms:
            ta = _alnum(t)
            if len(ta) >= 4 and ta in a:
                leaks.append(Leak("hashtags", "competitor name", f"#{tag}"))
                break
    seen, unique = set(), []
    for lk in leaks:
        if (lk.field, lk.kind, lk.value.lower()) not in seen:
            seen.add((lk.field, lk.kind, lk.value.lower()))
            unique.append(lk)
    return unique


def script_fields(script: Any) -> dict[str, str]:
    """All text of a VideoScript that ends up in the video, its post, or its image prompts."""
    fields = {
        "title": script.title, "hook": script.hook_line, "cover text": script.cover_text, "caption": script.caption,
        "suggested sound": script.suggested_sound,
    }
    for i, sc in enumerate(script.scenes, 1):
        fields[f"scene {i} voiceover"] = sc.voiceover
        fields[f"scene {i} on-screen text"] = sc.on_screen_text
        fields[f"scene {i} image prompt"] = sc.visual_prompt
        fields[f"scene {i} motion prompt"] = sc.motion_prompt
    return fields


def check_script(script: Any, terms: list[str], brand: Brand | None) -> list[Leak]:
    return find_leaks(script_fields(script), terms, brand, hashtags=list(script.hashtags))
