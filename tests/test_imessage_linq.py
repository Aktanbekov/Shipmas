"""Linq webhook path, offline: signed fake deliveries, a mocked Linq API and mocked Merry Shipmas tracking."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import time
from typing import Any

import httpx
import pytest

from middleman import config
from middleman.imessage import handler, linq, store, tracking

SECRET = "whsec_" + base64.b64encode(b"k" * 32).decode()
PHONE = "+1 (555) 010-7788"
CHAT = "8f392755-6865-4b18-880a-227f9d8b458f"
LINQ_SEND = f"https://api.linqapp.com/api/partner/v3/chats/{CHAT}/messages"
LINQ_CARD = f"https://api.linqapp.com/api/partner/v3/chats/{CHAT}/share_contact_card"
INGEST = "https://ingest.example.test/v1/events"


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    def set_env(**values: str) -> None:
        for k, v in values.items():
            monkeypatch.setenv(k, v)
        config.get_secrets.cache_clear()

    set_env(LINQ_WEBHOOK_SECRET=SECRET)
    yield set_env
    config.get_secrets.cache_clear()


def event(text: str, event_id: str = "evt-1", *, from_me: bool = False, version: str = "2025-01-01") -> dict[str, Any]:
    if version == "2026-02-03":
        data: dict[str, Any] = {"chat": {"id": CHAT, "is_group": False}, "id": f"msg-{event_id}", "direction": "inbound",
                                "sender_handle": {"handle": PHONE}, "parts": [{"type": "text", "value": text}],
                                "service": "iMessage"}
    else:
        data = {"chat_id": CHAT, "from": PHONE, "is_from_me": from_me, "is_group": False, "service": "iMessage",
                "message": {"id": f"msg-{event_id}", "parts": [{"type": "text", "value": text}]}}
    return {"api_version": "v3", "webhook_version": version, "event_type": "message.received", "event_id": event_id,
            "created_at": "2026-12-12T10:00:00Z", "data": data}


def signed(payload: dict[str, Any], *, ts: int | None = None, secret: str = SECRET, msg_id: str = "wh-1") -> tuple[dict[str, str], bytes]:
    body = json.dumps(payload).encode()
    stamp = str(int(time.time()) if ts is None else ts)
    return {"webhook-id": msg_id, "webhook-timestamp": stamp,
            "webhook-signature": linq.sign(secret, msg_id, stamp, body)}, body


class FakeAPIs:
    """Linq + Merry Shipmas on one mock transport; records every request."""

    def __init__(self, ingest_status: int = 200) -> None:
        self.requests: list[httpx.Request] = []
        self.ingest_status = ingest_status

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if str(request.url) == INGEST:
            return httpx.Response(self.ingest_status, json={})
        if str(request.url).endswith("/messages"):
            return httpx.Response(200, json={"chat_id": CHAT, "message": {"id": "out-1", "delivery_status": "queued"}})
        return httpx.Response(204)

    def to(self, url: str) -> list[httpx.Request]:
        return [r for r in self.requests if str(r.url) == url]


async def deliver(text: str, apis: FakeAPIs, event_id: str = "evt-1") -> tuple[handler.Received, str | None]:
    received = handler.receive(*signed(event(text, event_id), msg_id=f"wh-{event_id}"))
    status = None
    if received.needs_delivery:
        async with httpx.AsyncClient(transport=httpx.MockTransport(apis)) as http:
            status = await handler.deliver(received, http=http)
    return received, status


def test_signature_round_trip_and_tampering() -> None:
    headers, body = signed(event("Add milk"))
    linq.verify(SECRET, headers, body)
    with pytest.raises(linq.SignatureError):
        linq.verify(SECRET, headers, body.replace(b"milk", b"beer"))
    with pytest.raises(linq.SignatureError):
        linq.verify(SECRET, {**headers, "webhook-timestamp": str(int(time.time()) - 600)}, body)
    other = "whsec_" + base64.b64encode(b"x" * 32).decode()
    with pytest.raises(linq.SignatureError):
        linq.verify(other, headers, body)
    rotated = {**headers, "webhook-signature": "v1,bm9wZQ== " + headers["webhook-signature"]}
    linq.verify(SECRET, rotated, body)  # several signatures during secret rotation


def test_bad_signature_is_rejected_and_nothing_stored(env) -> None:
    headers, body = signed(event("Add milk"), secret="whsec_" + base64.b64encode(b"z" * 32).decode())
    r = handler.receive(headers, body)
    assert r.status == 401
    assert store.open_items(store.chat_key(CHAT)) == []


def test_without_secret_the_webhook_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    config.get_secrets.cache_clear()
    assert handler.receive(*signed(event("Add milk"))).status == 503


async def test_replies_are_held_until_enabled(env) -> None:
    apis = FakeAPIs()
    received, status = await deliver("Add milk and eggs", apis)
    assert received.status == 200 and status == "held"
    assert apis.to(LINQ_SEND) == []
    assert store.open_items(store.chat_key(CHAT)) == ["milk", "eggs"]
    assert store.recent_turns(1)[0]["delivery"] == "held"


async def test_enabled_replies_go_to_the_chat(env) -> None:
    env(LINQ_REPLIES_ENABLED="true", LINQ_API_TOKEN="test-token")
    apis = FakeAPIs()
    await deliver("Add milk and eggs", apis, "evt-1")
    _, status = await deliver("Got milk. What's left?", apis, "evt-2")
    assert status == "sent"
    sent = apis.to(LINQ_SEND)[-1]
    assert sent.headers["Authorization"] == "Bearer test-token"
    body = json.loads(sent.content)
    assert body["message"]["parts"] == [{"type": "text", "value": "Just eggs."}]
    assert body["message"]["idempotency_key"] == "reply-evt-2"


async def test_contact_card_is_shared_after_a_reply_once_a_day(env) -> None:
    env(LINQ_REPLIES_ENABLED="true", LINQ_API_TOKEN="test-token")
    apis = FakeAPIs()
    await deliver("Add milk", apis, "evt-c1")
    await deliver("Add eggs", apis, "evt-c2")
    shares = apis.to(LINQ_CARD)
    assert len(shares) == 1 and shares[0].method == "POST"
    assert apis.requests.index(shares[0]) > apis.requests.index(apis.to(LINQ_SEND)[0])  # after the reply


async def test_contact_card_is_not_shared_without_a_sent_reply_or_on_sms(env) -> None:
    apis = FakeAPIs()
    await deliver("Add milk", apis, "evt-c3")  # replies off: nothing sent, so no card
    assert apis.to(LINQ_CARD) == []
    env(LINQ_REPLIES_ENABLED="true", LINQ_API_TOKEN="test-token")
    payload = event("Add eggs", "evt-c4")
    payload["data"]["service"] = "SMS"
    received = handler.receive(*signed(payload, msg_id="wh-evt-c4"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(apis)) as http:
        assert await handler.deliver(received, http=http) == "sent"
    assert apis.to(LINQ_CARD) == []


async def test_failed_contact_card_share_never_affects_the_reply(env) -> None:
    env(LINQ_REPLIES_ENABLED="true", LINQ_API_TOKEN="test-token")

    def apis(request: httpx.Request) -> httpx.Response:
        if str(request.url) == LINQ_CARD:
            raise httpx.ConnectError("down")
        return FakeAPIs()(request)

    received = handler.receive(*signed(event("Add milk", "evt-c5"), msg_id="wh-evt-c5"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(apis)) as http:
        assert await handler.deliver(received, http=http) == "sent"
    assert store.card_due(store.chat_key(CHAT))  # not marked: tried again on the next reply


def test_set_contact_card_creates_then_updates() -> None:
    calls: list[httpx.Request] = []
    card: dict[str, Any] = {}

    def api(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"contact_cards": [card] if card else []})
        card.update(json.loads(request.content), is_active=True)
        return httpx.Response(200, json=card)

    client = linq.LinqSync("t", http=httpx.Client(transport=httpx.MockTransport(api)))
    first = client.set_contact_card("+15550107788", "Shipmas", "https://x.test/a.jpg")
    assert first["is_active"] and [c.method for c in calls] == ["GET", "POST"]
    client.set_contact_card("+15550107788", "Shipmas", "https://x.test/b.jpg")
    assert [c.method for c in calls][2:] == ["GET", "PATCH"]
    assert calls[-1].url.params["phone_number"] == "+15550107788"
    assert json.loads(calls[-1].content) == {"first_name": "Shipmas", "image_url": "https://x.test/b.jpg"}


def test_chats_follow_the_cursor() -> None:
    pages = {None: {"chats": [{"id": "a"}], "next_cursor": "p2"}, "p2": {"chats": [{"id": "b"}], "next_cursor": None}}

    def api(request: httpx.Request) -> httpx.Response:
        assert request.url.params["from"] == "+15550107788"
        return httpx.Response(200, json=pages[request.url.params.get("cursor")])

    client = linq.LinqSync("t", http=httpx.Client(transport=httpx.MockTransport(api)))
    assert [c["id"] for c in client.chats("+15550107788")] == ["a", "b"]


async def test_duplicate_delivery_is_handled_once(env) -> None:
    env(LINQ_REPLIES_ENABLED="true", LINQ_API_TOKEN="test-token")
    apis = FakeAPIs()
    await deliver("Add milk", apis, "evt-7")
    again, status = await deliver("Add milk", apis, "evt-7")  # Linq retry: same event id, new signature
    assert again.body == {"duplicate": True} and status is None
    assert store.open_items(store.chat_key(CHAT)) == ["milk"]
    assert len(apis.to(LINQ_SEND)) == 1


async def test_own_messages_are_ignored(env) -> None:
    r = handler.receive(*signed(event("Add milk", from_me=True)))
    assert r.body == {"ignored": "own message"} and not r.needs_delivery


async def test_unknown_payload_shape_logs_field_names_only(env, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    odd = {"event_type": "message.received", "event_id": "e-odd", "webhook_version": "2099-01-01",
           "data": {"conversation": {"uuid": CHAT}, "body": "Add secret milk", "handle": PHONE}}
    r = handler.receive(*signed(odd))
    assert r.body == {"ignored": "no chat id"}
    assert "['body', 'conversation', 'handle']" in caplog.text and "secret milk" not in caplog.text


async def test_newer_payload_version_is_understood(env) -> None:
    r = handler.receive(*signed(event("Add bread", version="2026-02-03")))
    assert r.status == 200
    assert store.open_items(store.chat_key(CHAT)) == ["bread"]


async def test_tracking_sends_only_a_hashed_sender(env) -> None:
    env(MS_INGEST_URL=INGEST, MS_INGEST_KEY="ms-test-key")
    apis = FakeAPIs()
    await deliver("Add milk and eggs", apis)
    (req,) = apis.to(INGEST)
    raw = req.content.decode()
    assert json.loads(raw) == {"channel": "linq", "event": "message.received",
                               "sender_id": hashlib.sha256(b"15550107788").hexdigest()}
    assert "5550107788" not in raw and "milk" not in raw
    assert req.headers["Authorization"] == "Bearer ms-test-key"


async def test_tracking_failure_never_blocks_the_reply(env) -> None:
    env(MS_INGEST_URL=INGEST, MS_INGEST_KEY="ms-test-key", LINQ_REPLIES_ENABLED="true", LINQ_API_TOKEN="t")
    apis = FakeAPIs(ingest_status=500)
    _, status = await deliver("Add milk", apis)
    assert status == "sent" and len(apis.to(INGEST)) == 1


async def test_tracking_is_skipped_for_rejected_and_duplicate_events(env) -> None:
    env(MS_INGEST_URL=INGEST, MS_INGEST_KEY="ms-test-key")
    apis = FakeAPIs()
    await deliver("Add milk", apis, "evt-1")
    await deliver("Add milk", apis, "evt-1")
    bad = handler.receive(*signed(event("Add milk", "evt-3"), secret="whsec_" + base64.b64encode(b"q" * 32).decode()))
    assert bad.status == 401
    assert len(apis.to(INGEST)) == 1


async def test_logs_never_hold_numbers_or_message_text(env, caplog: pytest.LogCaptureFixture) -> None:
    env(LINQ_REPLIES_ENABLED="true", LINQ_API_TOKEN="t", MS_INGEST_URL=INGEST, MS_INGEST_KEY="k")
    caplog.set_level(logging.DEBUG)
    apis = FakeAPIs(ingest_status=500)
    await deliver("Add oat milk and eggs", apis, "evt-1")
    await deliver("Got oat milk. What's left?", apis, "evt-2")
    handler.receive(*signed(event("Add oat milk", "evt-3"), secret="whsec_" + base64.b64encode(b"q" * 32).decode()))
    logged = caplog.text.lower()
    assert "oat" not in logged and "eggs" not in logged
    assert "5550107788" not in logged.replace(" ", "").replace("-", "").replace("(", "").replace(")", "")
    assert CHAT not in logged


def test_sender_id_normalizes_phone_formats() -> None:
    assert tracking.sender_id("+1 (555) 010-7788") == tracking.sender_id("15550107788")
