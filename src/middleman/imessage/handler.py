"""The Linq webhook path: verify → parse → dedupe → list brain → (after the 200) reply + tracking.

Nothing here logs a phone number or message text: logs carry the event type, a short chat tag and the redacted
summary of what the text did ("add 2 · what's left").
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx

from middleman import projects as prj
from middleman.config import digits, get_secrets, get_settings
from middleman.imessage import agent, brain, outbox, store, tracking
from middleman.imessage.linq import (
    Inbound,
    LinqClient,
    SignatureError,
    parse_event,
    verify,
)

log = logging.getLogger(__name__)



@dataclass
class Received:
    status: int
    body: dict[str, Any]
    inbound: Inbound | None = None
    handled: store.Handled | None = None
    event_key: str = ""
    extra: dict[str, Any] = field(default_factory=dict)
    agent: bool = False  # the assistant answers (after the 200)
    owner: bool = False
    chat_key: str = ""
    turn_id: int = 0

    @property
    def needs_delivery(self) -> bool:
        return self.inbound is not None and (self.handled is not None or self.agent)


def agent_enabled() -> bool:
    return get_settings().imessage.agent and bool(get_secrets().anthropic_api_key)


def receive(headers: Mapping[str, str], body: bytes) -> Received:
    """Everything that must happen before answering Linq (it waits 10 s): verify, dedupe, update the list."""
    secrets = get_secrets()
    if not secrets.linq_webhook_secret:
        return Received(503, {"error": "LINQ_WEBHOOK_SECRET is not set"})
    try:
        verify(secrets.linq_webhook_secret, headers, body)
    except SignatureError as e:
        log.warning("linq webhook rejected: %s", e)
        return Received(401, {"error": "invalid signature"})
    try:
        payload = json.loads(body)
    except ValueError:
        return Received(400, {"error": "body is not JSON"})
    inbound = parse_event(payload)
    if inbound is None:
        return Received(200, {"ignored": str(payload.get("event_type") or "unknown")})
    if not inbound.chat_id:  # payload shape we don't know: log its field names (never values) to fix the parser
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        log.warning("linq message.received without a chat id; version=%s data fields=%s",
                    payload.get("webhook_version"), sorted(data))
        return Received(200, {"ignored": "no chat id"})
    if inbound.from_me:
        return Received(200, {"ignored": "own message"})
    key = inbound.event_id or (f"msg:{inbound.message_id}" if inbound.message_id else str(headers.get("webhook-id")))
    if not store.claim_event(key):
        log.info("linq duplicate event ignored")
        return Received(200, {"duplicate": True})
    is_owner = bool(inbound.sender) and digits(inbound.sender or "") in secrets.owner_handles()
    key_ = store.chat_key(inbound.chat_id)
    if agent_enabled() and brain.command(inbound.text) not in ("start", "stop") and not store.is_muted(key_):
        words = len(inbound.text.split())
        turn_id = store.record_turn(key_, channel="linq", inbound=f"text · {words} word{'s' if words != 1 else ''}",
                                    reply="(assistant)", delivery="pending")
        log.info("linq message chat=%s: to the assistant", key_[2:8])
        return Received(200, {"received": True}, inbound=inbound, event_key=key, agent=True, owner=is_owner,
                        chat_key=key_, turn_id=turn_id)
    owner = prj.active_project_id() if is_owner else None
    try:
        handled = store.handle_text(key_, inbound.text, channel="linq", owner_project=owner)
    except Exception as e:  # noqa: BLE001
        store.release_event(key)  # let Linq's retry try again
        log.error("linq message handling failed (%s)", type(e).__name__)
        return Received(500, {"error": "handling failed"})
    log.info("linq message chat=%s: %s", store.chat_key(inbound.chat_id)[2:8], handled.outcome.inbound_redacted)
    return Received(200, {"received": True}, inbound=inbound, handled=handled, event_key=key)


async def deliver(r: Received, *, http: httpx.AsyncClient | None = None) -> str:
    """After the 200: send the reply (only when real replies are on), then report the message to Merry Shipmas.
    Returns the delivery status. Tracking runs whatever happened to the reply and can't affect it."""
    assert r.inbound is not None
    if r.agent:
        status = await _deliver_agent(r, http)
        await tracking.track_inbound(r.inbound.sender, http=http)
        return status
    assert r.handled is not None
    secrets = get_secrets()
    reply = r.handled.outcome.reply
    if reply == brain.START_REPLY and agent_enabled():
        from middleman.imessage import onboarding

        reply = await asyncio.to_thread(onboarding.welcome, store.chat_key(r.inbound.chat_id))
    status = "none"
    if reply:
        if not secrets.linq_replies_enabled:
            status = "held"
            log.info("reply held: LINQ_REPLIES_ENABLED is off")
        elif not secrets.linq_api_token:
            status = "held"
            log.warning("reply held: LINQ_API_TOKEN is not set")
        else:
            client = LinqClient(secrets.linq_api_token, secrets.linq_api_base_url, http)
            try:
                if (r.inbound.service or "").upper() != "SMS":
                    await client.mark_read(r.inbound.chat_id)
                await client.send_text(r.inbound.chat_id, reply, idempotency_key=f"reply-{r.event_key}")
                status = "sent"
            except Exception as e:  # noqa: BLE001
                status = "failed"
                code = getattr(getattr(e, "response", None), "status_code", "")
                log.warning("linq reply failed (%s %s)", type(e).__name__, code)
            if status == "sent":
                await share_card(client, r.inbound, store.chat_key(r.inbound.chat_id))
        store.mark_delivery(r.handled.turn_id, status)
    await tracking.track_inbound(r.inbound.sender, http=http)
    return status


async def _deliver_agent(r: Received, http: httpx.AsyncClient | None) -> str:
    """Run the assistant on the text (in a thread: it calls Claude and the database) and send its reply."""
    assert r.inbound is not None
    secrets = get_secrets()
    if not secrets.linq_replies_enabled or not secrets.linq_api_token:
        store.mark_delivery(r.turn_id, "held")
        log.info("assistant skipped: replies are off")
        return "held"
    client = LinqClient(secrets.linq_api_token, secrets.linq_api_base_url, http)
    if (r.inbound.service or "").upper() != "SMS":
        await client.mark_read(r.inbound.chat_id)
    await asyncio.to_thread(outbox.typing, r.inbound.chat_id, True)
    answer = asyncio.create_task(asyncio.to_thread(_answer, r))
    await _cook_while(answer, client, r)
    try:
        reply, used = await answer
    except Exception as e:  # noqa: BLE001
        log.error("assistant failed (%s)", type(e).__name__)
        reply, used = "Sorry, something went wrong on my side. Try again in a minute.", ["error"]
    try:
        await client.send_text(r.inbound.chat_id, reply, idempotency_key=f"reply-{r.event_key}")
        status = "sent"
    except Exception as e:  # noqa: BLE001
        status = "failed"
        log.warning("linq reply failed (%s %s)", type(e).__name__, getattr(getattr(e, "response", None), "status_code", ""))
    store.mark_delivery(r.turn_id, status, reply=f"(assistant reply · {', '.join(used) or 'no tools'})")
    if status == "sent":
        await share_card(client, r.inbound, r.chat_key)
    return status


def _answer(r: Received) -> tuple[str, list[str]]:
    assert r.inbound is not None
    chat = agent.open_chat(r.chat_key, r.inbound.chat_id, r.owner)
    chat.message_id, chat.service = r.inbound.message_id or None, r.inbound.service
    return agent.respond(chat, r.inbound.text)


async def _cook_while(answer: asyncio.Task[Any], client: LinqClient, r: Received) -> None:
    """If the reply isn't ready after imessage.cooking_after_s, text a short "🍳 Cooking…" so they know it's coming.
    Best effort: a failed note never affects the reply."""
    assert r.inbound is not None
    after = get_settings().imessage.cooking_after_s
    if after <= 0:
        return
    done, _ = await asyncio.wait({answer}, timeout=after)
    if done:
        return
    try:
        await client.send_text(r.inbound.chat_id, outbox.cooking(), idempotency_key=f"cooking-{r.event_key}")
    except Exception as e:  # noqa: BLE001
        log.warning("cooking note failed (%s)", type(e).__name__)
        return
    await asyncio.to_thread(outbox.typing, r.inbound.chat_id, True)  # a sent text clears the typing bubble


async def share_card(client: LinqClient, inbound: Inbound, key: str) -> None:
    """After a reply went out: send the line's contact card (name + photo) into the chat, at most once a day.
    Best effort: a failed share never affects the reply. SMS/RCS chats can't show it."""
    if not get_settings().imessage.share_contact_card or (inbound.service or "").upper() in ("SMS", "RCS"):
        return
    if store.is_muted(key) or not store.card_due(key):
        return
    try:
        status = await client.share_contact_card(inbound.chat_id)
    except (httpx.HTTPError, ValueError) as e:
        log.warning("contact card share failed (%s)", type(e).__name__)
        return
    if status != 429:  # rate limited: try again on the next text; anything else: wait a day
        store.mark_card_shared(key)
    if status >= 300:
        log.warning("contact card share answered %s", status)
