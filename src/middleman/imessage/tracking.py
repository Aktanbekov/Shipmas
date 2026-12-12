"""Merry Shipmas usage tracking for the Linq channel.

Only verified, deduplicated inbound messages from real people are counted. What is sent: the channel ("linq")
and a hashed sender id. Never a phone number, never message text. MS_INGEST_KEY is kept apart from the Linq
credentials and stays on the server. A tracking failure is logged (without details) and never blocks a reply.

Align `sender_id()` and `payload()` with the snippet from Merry Shipmas → My Project → Connect your app.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any

import httpx

from middleman.config import digits, get_secrets

log = logging.getLogger(__name__)
CHANNEL = "linq"


def sender_id(handle: str, salt: str = "") -> str:
    """One-way id for a sender: SHA-256 of the normalized handle (digits of a phone number, or a lowercased email)."""
    return hashlib.sha256(f"{salt}{digits(handle)}".encode()).hexdigest()


def payload(handle: str, salt: str = "") -> dict[str, Any]:
    return {"channel": CHANNEL, "sender_id": sender_id(handle, salt), "event": "message.received"}


def configured() -> bool:
    s = get_secrets()
    return bool(s.ms_ingest_url and s.ms_ingest_key)


async def track_inbound(handle: str | None, *, http: httpx.AsyncClient | None = None) -> bool:
    """Report one inbound message. Returns True when Merry Shipmas accepted it; never raises."""
    s = get_secrets()
    if not (handle and s.ms_ingest_url and s.ms_ingest_key):
        return False
    body = payload(handle, s.ms_sender_salt)
    headers = {"Authorization": f"Bearer {s.ms_ingest_key}", "Content-Type": "application/json"}
    try:
        if http is not None:
            r = await http.post(s.ms_ingest_url, json=body, headers=headers, timeout=3)
        else:
            async with httpx.AsyncClient() as client:
                r = await client.post(s.ms_ingest_url, json=body, headers=headers, timeout=3)
        r.raise_for_status()
        return True
    except Exception as e:  # noqa: BLE001  (tracking must never break the reply path)
        log.warning("merry shipmas tracking failed (%s)", type(e).__name__)
        return False
