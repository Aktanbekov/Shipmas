"""Linq iMessage API: webhook verification, inbound event parsing and the reply call.

Docs: https://docs.linqapp.com/channel/imessage/llms.txt
- Webhooks are signed with the Standard Webhooks scheme: headers `webhook-id`, `webhook-timestamp` (Unix seconds)
  and `webhook-signature` (`v1,<base64>` entries, space-separated). The signature is HMAC-SHA256 over
  `{id}.{timestamp}.{raw body}` with the base64-decoded part of the `whsec_…` secret. Older than 5 minutes is
  rejected. Delivery is at least once; retries keep the same `event_id`.
- Replies: POST {base}/chats/{chat_id}/messages with {"message": {"parts": [{"type": "text", "value": …}]}}.
- Contact card (iMessage Name and Photo Sharing): POST/PATCH/GET {base}/contact_card sets the name and photo of the
  line; it reaches a person only after POST {base}/chats/{chat_id}/share_contact_card, once the chat has an outbound
  message (no effect on SMS/RCS; 1 share per chat every 5 minutes; create+update 3 calls per 10 minutes).
Pin the payload version on the subscription URL, e.g. https://your-host/webhooks/linq?version=2026-02-03; both the
2025-01-01 and 2026-02-03 shapes are parsed here.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import logging
import re
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

TOLERANCE_S = 300
_SAFE_ID = re.compile(r"^[A-Za-z0-9_\-:.]{1,128}$")
# httpx logs every request URL at INFO, and Linq URLs carry the chat id: keep those lines out of the logs.
logging.getLogger("httpx").setLevel(logging.WARNING)


class SignatureError(Exception):
    pass


def _key(secret: str) -> bytes:
    raw = secret.strip()
    raw = raw.removeprefix("whsec_")
    try:
        return base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as e:
        raise SignatureError("LINQ_WEBHOOK_SECRET is not a whsec_<base64> secret") from e


def sign(secret: str, msg_id: str, timestamp: str, body: bytes) -> str:
    """The `webhook-signature` value Linq would send (used by tests and the local simulator)."""
    mac = hmac.new(_key(secret), f"{msg_id}.{timestamp}.".encode() + body, hashlib.sha256).digest()
    return "v1," + base64.b64encode(mac).decode()


def verify(secret: str, headers: Mapping[str, str], body: bytes, *, now: float | None = None) -> None:
    """Raise SignatureError unless the request carries a fresh, valid Linq signature over these exact bytes."""
    msg_id, ts, sig = headers.get("webhook-id"), headers.get("webhook-timestamp"), headers.get("webhook-signature")
    if not (msg_id and ts and sig):
        raise SignatureError("missing webhook-id / webhook-timestamp / webhook-signature")
    try:
        sent = int(ts)
    except ValueError as e:
        raise SignatureError("bad webhook-timestamp") from e
    if abs((time.time() if now is None else now) - sent) > TOLERANCE_S:
        raise SignatureError("webhook-timestamp is outside the 5-minute window")
    expected = sign(secret, msg_id, ts, body).split(",", 1)[1].encode()
    for entry in sig.split():
        version, _, value = entry.partition(",")
        if version == "v1" and hmac.compare_digest(value.encode(), expected):
            return
    raise SignatureError("no matching signature")


@dataclass
class Inbound:
    event_id: str
    chat_id: str
    message_id: str
    text: str
    sender: str | None  # phone or email handle: used for the owner check and the hashed tracking id only
    from_me: bool
    is_group: bool
    service: str | None


def parse_event(payload: dict[str, Any]) -> Inbound | None:
    """A `message.received` event in either payload version, or None for every other event."""
    if payload.get("event_type") != "message.received":
        return None
    d = payload.get("data") or {}
    if isinstance(d.get("chat"), dict):  # 2026-02-03
        chat = d["chat"]
        chat_id, is_group = str(chat.get("id") or ""), bool(chat.get("is_group"))
        message_id, parts = str(d.get("id") or ""), d.get("parts") or []
        handle = d.get("sender_handle") or {}
        sender = handle.get("handle") if isinstance(handle, dict) else None
        from_me = d.get("direction") == "outbound" or bool(d.get("is_from_me")) or \
            bool(isinstance(handle, dict) and handle.get("is_me"))
    else:  # 2025-01-01
        message = d.get("message") or {}
        chat_id, is_group = str(d.get("chat_id") or ""), bool(d.get("is_group"))
        message_id, parts = str(message.get("id") or ""), message.get("parts") or []
        sender, from_me = d.get("from"), bool(d.get("is_from_me"))
    text = " ".join(str(p.get("value") or "") for p in parts if isinstance(p, dict) and p.get("type") == "text")
    return Inbound(event_id=str(payload.get("event_id") or ""), chat_id=chat_id, message_id=message_id,
                   text=text.strip(), sender=sender, from_me=from_me, is_group=is_group, service=d.get("service"))


_BOLD = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)


def _utf16(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def text_part(text: str) -> dict[str, Any]:
    """A Linq text part. **double asterisks** mark bold: they are removed and sent as text_decorations (ranges in
    UTF-16 code units), which iMessage shows as bold; SMS/RCS phones get the plain text."""
    out, decorations, pos = [], [], 0
    for match in _BOLD.finditer(text):
        out.append(text[pos:match.start()])
        start = _utf16("".join(out))
        out.append(match.group(1))
        decorations.append({"range": [start, start + _utf16(match.group(1))], "style": "bold"})
        pos = match.end()
    out.append(text[pos:])
    part: dict[str, Any] = {"type": "text", "value": "".join(out).replace("**", "")}
    if decorations:
        part["text_decorations"] = decorations
    return part


TAPBACKS = {"❤️": "love", "❤": "love", "👍": "like", "👎": "dislike", "😂": "laugh", "‼️": "emphasize",
            "‼": "emphasize", "❓": "question"}
EFFECTS = {"confetti", "fireworks", "lasers", "sparkles", "celebration", "hearts", "love", "balloons",
           "happy_birthday", "echo", "spotlight"}


def reaction_body(emoji: str) -> dict[str, Any]:
    """A classic tapback when the emoji is one (❤️ 👍 👎 😂 ‼️ ❓), otherwise a custom emoji tapback."""
    emoji = emoji.strip()
    if emoji in TAPBACKS:
        return {"operation": "add", "type": TAPBACKS[emoji]}
    return {"operation": "add", "type": "custom", "custom_emoji": emoji}


def _with_effect(message: dict[str, Any], effect: str | None) -> dict[str, Any]:
    if effect in EFFECTS:
        message["effect"] = {"type": "screen", "name": effect}
    return message


class LinqClient:
    def __init__(self, token: str, base_url: str = "https://api.linqapp.com/api/partner/v3",
                 http: httpx.AsyncClient | None = None) -> None:
        self._token = token
        self._base = base_url.rstrip("/")
        self._http = http

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"}

    async def _post(self, path: str, json: dict[str, Any] | None = None) -> httpx.Response:
        if self._http is not None:
            return await self._http.post(f"{self._base}{path}", headers=self._headers(), json=json, timeout=15)
        async with httpx.AsyncClient() as http:
            return await http.post(f"{self._base}{path}", headers=self._headers(), json=json, timeout=15)

    @staticmethod
    def _chat_path(chat_id: str) -> str:
        if not _SAFE_ID.match(chat_id):
            raise ValueError("unexpected chat id format")
        return f"/chats/{chat_id}"

    async def send_text(self, chat_id: str, text: str, *, idempotency_key: str | None = None) -> dict[str, Any]:
        message: dict[str, Any] = {"parts": [text_part(text)]}
        if idempotency_key:
            message["idempotency_key"] = idempotency_key[:200]
        r = await self._post(f"{self._chat_path(chat_id)}/messages", {"message": message})
        r.raise_for_status()
        return r.json() if r.content else {}

    async def share_contact_card(self, chat_id: str) -> int:
        """Send the line's contact card (name + photo) into an iMessage chat. Returns Linq's HTTP status."""
        r = await self._post(f"{self._chat_path(chat_id)}/share_contact_card")
        return r.status_code

    async def mark_read(self, chat_id: str) -> None:
        """Best effort (not available for SMS)."""
        try:
            await self._post(f"{self._chat_path(chat_id)}/read")
        except httpx.HTTPError:
            pass


class LinqSync:
    """Blocking client for background jobs (worker threads): text, typing indicator and file attachments."""

    def __init__(self, token: str, base_url: str = "https://api.linqapp.com/api/partner/v3",
                 http: httpx.Client | None = None) -> None:
        self._token = token
        self._base = base_url.rstrip("/")
        self._http = http or httpx.Client(timeout=30)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"}

    def send_text(self, chat_id: str, text: str, *, idempotency_key: str | None = None,
                  effect: str | None = None) -> None:
        """effect: a full-screen iMessage effect played when the text is opened (fireworks, confetti...)."""
        message: dict[str, Any] = _with_effect({"parts": [text_part(text)]}, effect)
        if idempotency_key:
            message["idempotency_key"] = idempotency_key[:200]
        r = self._http.post(f"{self._base}{LinqClient._chat_path(chat_id)}/messages", headers=self._headers(),
                            json={"message": message})
        r.raise_for_status()

    def react(self, message_id: str, emoji: str) -> None:
        """Put an emoji tapback on a message (theirs)."""
        if not _SAFE_ID.match(message_id):
            raise ValueError("unexpected message id format")
        r = self._http.post(f"{self._base}/messages/{message_id}/reactions", headers=self._headers(),
                            json=reaction_body(emoji))
        r.raise_for_status()

    def typing(self, chat_id: str, on: bool = True) -> None:
        """Show (or clear) the typing bubble. It clears by itself after ~85 s; best effort."""
        url = f"{self._base}{LinqClient._chat_path(chat_id)}/typing"
        try:
            (self._http.post if on else self._http.delete)(url, headers=self._headers())
        except httpx.HTTPError:
            pass

    def upload(self, path: Path, content_type: str) -> str:
        """Pre-upload a file (up to 100 MB) and return its attachment id."""
        size = path.stat().st_size
        r = self._http.post(f"{self._base}/attachments", headers=self._headers(),
                            json={"filename": path.name, "content_type": content_type, "size_bytes": size})
        r.raise_for_status()
        slot = r.json()
        with path.open("rb") as f:
            put = self._http.put(slot["upload_url"], content=f.read(), headers=slot.get("required_headers") or {},
                                 timeout=300)
        put.raise_for_status()
        return str(slot["attachment_id"])

    def send_file(self, chat_id: str, path: Path, content_type: str, text: str = "",
                  effect: str | None = None) -> None:
        attachment_id = self.upload(path, content_type)
        parts: list[dict[str, Any]] = [text_part(text)] if text else []
        parts.append({"type": "media", "attachment_id": attachment_id})
        r = self._http.post(f"{self._base}{LinqClient._chat_path(chat_id)}/messages", headers=self._headers(),
                            json={"message": _with_effect({"parts": parts}, effect)}, timeout=60)
        r.raise_for_status()

    # ---------------------------------------------------------------- contact card

    def contact_card(self, phone_number: str) -> dict[str, Any] | None:
        """The line's contact card, or None when it has none."""
        r = self._http.get(f"{self._base}/contact_card", headers=self._headers(), params={"phone_number": phone_number})
        if r.status_code == 404:
            return None
        r.raise_for_status()
        cards = (r.json() or {}).get("contact_cards") or []
        return cards[0] if cards else None

    def set_contact_card(self, phone_number: str, first_name: str, image_url: str,
                         last_name: str | None = None) -> dict[str, Any]:
        """Create the line's contact card, or update the one it has (name and photo)."""
        fields: dict[str, Any] = {"first_name": first_name, "image_url": image_url}
        if last_name:
            fields["last_name"] = last_name
        if self.contact_card(phone_number) is None:
            r = self._http.post(f"{self._base}/contact_card", headers=self._headers(),
                                json={"phone_number": phone_number, **fields})
        else:
            r = self._http.patch(f"{self._base}/contact_card", headers=self._headers(),
                                 params={"phone_number": phone_number}, json=fields)
        r.raise_for_status()
        return r.json() if r.content else {}

    def chats(self, from_number: str) -> Iterator[dict[str, Any]]:
        """Every chat of the line, newest pages first (Linq pages them with next_cursor)."""
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {"from": from_number, "limit": 100}
            if cursor:
                params["cursor"] = cursor
            r = self._http.get(f"{self._base}/chats", headers=self._headers(), params=params)
            r.raise_for_status()
            page = r.json() or {}
            yield from page.get("chats") or []
            cursor = page.get("next_cursor")
            if not cursor:
                return

    def share_contact_card(self, chat_id: str) -> int:
        """Send the line's contact card into one chat. Returns Linq's HTTP status."""
        r = self._http.post(f"{self._base}{LinqClient._chat_path(chat_id)}/share_contact_card",
                            headers=self._headers())
        return r.status_code
