"""Sending to a chat from anywhere (agent replies, finished jobs). Honors LINQ_REPLIES_ENABLED; never logs content.

Every function returns a delivery status: sent | held (replies off or no token) | failed.
"""

from __future__ import annotations

import logging
import mimetypes
import random
from pathlib import Path

from middleman.config import get_secrets
from middleman.imessage.linq import LinqSync

log = logging.getLogger(__name__)


def _client() -> LinqSync | None:
    s = get_secrets()
    if not s.linq_replies_enabled or not s.linq_api_token:
        return None
    return LinqSync(s.linq_api_token, s.linq_api_base_url)


def _rejected(e: Exception) -> bool:
    status = getattr(getattr(e, "response", None), "status_code", 0) or 0
    return 400 <= status < 500


def text(chat_id: str | None, body: str, *, key: str | None = None, effect: str | None = None) -> str:
    """effect (fireworks, confetti...) plays on the first part; if Linq refuses it, the text goes without it."""
    client = _client() if chat_id else None
    if client is None:
        return "held"
    try:
        for i, part in enumerate(split(body)):
            idem = f"{key}-{i}" if key else None
            first_effect = effect if i == 0 else None
            try:
                client.send_text(chat_id, part, idempotency_key=idem, effect=first_effect)  # type: ignore[arg-type]
            except Exception as e:
                if not (first_effect and _rejected(e)):
                    raise
                client.send_text(chat_id, part, idempotency_key=idem)  # type: ignore[arg-type]
        return "sent"
    except Exception as e:  # noqa: BLE001
        log.warning("linq send failed (%s %s)", type(e).__name__, getattr(getattr(e, "response", None), "status_code", ""))
        return "failed"


def file(chat_id: str | None, path: Path, caption: str = "") -> str:
    client = _client() if chat_id else None
    if client is None:
        return "held"
    content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    try:
        client.send_file(chat_id, path, content_type, caption)  # type: ignore[arg-type]
        return "sent"
    except Exception as e:  # noqa: BLE001
        log.warning("linq file send failed (%s %s)", type(e).__name__,
                    getattr(getattr(e, "response", None), "status_code", ""))
        return "failed"


def react(message_id: str | None, emoji: str) -> str:
    """An emoji tapback on one of their messages."""
    client = _client() if message_id else None
    if client is None:
        return "held"
    try:
        client.react(message_id, emoji)  # type: ignore[arg-type]
        return "sent"
    except Exception as e:  # noqa: BLE001
        log.warning("linq reaction failed (%s %s)", type(e).__name__,
                    getattr(getattr(e, "response", None), "status_code", ""))
        return "failed"


def typing(chat_id: str | None, on: bool = True) -> None:
    client = _client() if chat_id else None
    if client is not None:
        client.typing(chat_id, on)  # type: ignore[arg-type]


COOKING = ("🍳 Cooking…", "👨‍🍳 On it, cooking…", "🔥 Cooking something up…", "🍲 Stirring the pot…",
           "⏳ One sec, cooking…")
COOKING_EMOJI = ("🍳", "👨‍🍳", "🔥", "🍲")


def cooking() -> str:
    """The short note sent while a reply is still being worked out."""
    return random.choice(COOKING)


def still_cooking(what: str, step: str = "") -> str:
    """A long job's check-in, e.g. "🍳 Still cooking: making video #12. Now: recording voiceover…"."""
    note = f"{random.choice(COOKING_EMOJI)} Still cooking: {what}."
    step = step.split(":", 1)[0].strip().rstrip(".…")  # "Tightening the script: <details>" → the step only
    return f"{note} Now: {step[:1].lower()}{step[1:]}…" if step else note


def split(body: str, limit: int = 3500) -> list[str]:
    """iMessage takes long texts, but very long ones are easier to read in parts: split at blank lines."""
    body = body.strip()
    if len(body) <= limit:
        return [body] if body else []
    parts: list[str] = []
    current = ""
    for block in body.split("\n\n"):
        if current and len(current) + len(block) + 2 > limit:
            parts.append(current)
            current = block
        else:
            current = f"{current}\n\n{block}" if current else block
        while len(current) > limit:
            parts.append(current[:limit])
            current = current[limit:]
    if current:
        parts.append(current)
    return parts
