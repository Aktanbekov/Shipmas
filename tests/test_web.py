"""The web app end to end with FastAPI's TestClient (no network, no credentials)."""

from __future__ import annotations

import base64
import json
import time

import pytest
from fastapi.testclient import TestClient

from middleman import config
from middleman.imessage import linq


@pytest.fixture
def client() -> TestClient:
    from middleman.web.app import create_app

    return TestClient(create_app())


def test_public_page_without_a_line_disables_the_button(client: TestClient) -> None:
    r = client.get("/")
    assert r.status_code == 200 and "Text START" in r.text and "const lineReady = false;" in r.text


def test_public_page_links_the_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LINQ_PHONE_NUMBER", "+1 555 010 2000")
    config.get_secrets.cache_clear()
    from middleman.web.app import create_app

    r = TestClient(create_app()).get("/")
    assert 'href="sms:+15550102000?&amp;body=START"' in r.text and "const lineReady = true;" in r.text


def test_contact_card_photo_is_served(client: TestClient) -> None:
    r = client.get("/contact-card.jpg")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert r.content[:3] == b"\xff\xd8\xff"  # a JPEG


def test_health_reports_booleans_only(client: TestClient) -> None:
    j = client.get("/api/health").json()
    assert j["ok"] is True and j["linq"] == {"webhook_secret": False, "api_token": False, "line_number": False,
                                             "replies_enabled": False}


def test_brain_web_test_and_turns(client: TestClient) -> None:
    demo = client.get("/api/brain").json()
    assert demo["pass"] is True and demo["transcript"][-1]["shipmas"] == "Just eggs."
    r = client.post("/api/brain", json={"text": "Add bread and jam", "session": "abcdef123"}).json()
    assert r["reply"] == "Added bread and jam. 2 on your list." and r["list"] == ["bread", "jam"]
    turns = client.get("/api/turns").json()["turns"]
    assert len(turns) == 3 and all(t["channel"] == "web" for t in turns)
    assert "bread" not in json.dumps(turns) and "milk" not in json.dumps(turns)


def test_linq_webhook_end_to_end_holds_replies(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "whsec_" + base64.b64encode(b"s" * 32).decode()
    monkeypatch.setenv("LINQ_WEBHOOK_SECRET", secret)
    config.get_secrets.cache_clear()
    from middleman.web.app import create_app

    c = TestClient(create_app())
    payload = {"event_type": "message.received", "event_id": "e-1", "data": {
        "chat_id": "chat-1", "from": "+15550100000", "is_from_me": False, "service": "iMessage",
        "message": {"id": "m-1", "parts": [{"type": "text", "value": "Add milk"}]}}}
    body = json.dumps(payload).encode()
    ts = str(int(time.time()))
    headers = {"webhook-id": "w-1", "webhook-timestamp": ts, "webhook-signature": linq.sign(secret, "w-1", ts, body),
               "content-type": "application/json"}
    assert c.post("/webhooks/linq", content=body, headers=headers).json() == {"received": True}
    assert c.post("/webhooks/linq", content=body, headers=headers).json() == {"duplicate": True}
    assert c.post("/webhooks/linq", content=body, headers={**headers, "webhook-signature": "v1,AAAA"}).status_code == 401
    turn = c.get("/api/turns").json()["turns"][0]
    assert turn["channel"] == "linq" and turn["delivery"] == "held" and turn["reply"] == "Added ‹item›. 1 on your list."


def test_luxor_demo_offline_and_live_needs_a_key(client: TestClient) -> None:
    assert "Run offline (simulated)" in client.get("/luxor").text
    from middleman.powerups.script_check import SAMPLE

    r = client.post("/api/luxor/run", json={**SAMPLE, "mode": "mock"}).json()
    assert r["simulated"] and r["first_failure"]["name"] == "test_2_hook_is_short"
    live = client.post("/api/luxor/run", json={**SAMPLE, "mode": "luxor"})
    assert live.status_code == 400 and "LUXOR_API_KEY" in live.json()["error"]
    assert client.post("/api/luxor/run", json={**SAMPLE, "scenes": []}).status_code == 400


def test_plan_demo_conflict_and_recovery(client: TestClient) -> None:
    board = "demo-board-1"
    assert client.get(f"/api/plan/{board}").json()["version"] == 1
    client.post(f"/api/plan/{board}/simulate-take", json={"slot": "thu-1900"})
    r = client.post(f"/api/plan/{board}/confirm", json={"picks": {"mon-1900": "i1", "thu-1900": "i2"}})
    assert r.status_code == 409 and r.json()["suggestions"] == {"thu-1900": "fri-1900"}
    assert r.json()["kept_draft"] == {"mon-1900": "i1", "thu-1900": "i2"}
    ok = client.post(f"/api/plan/{board}/confirm", json={"picks": {"mon-1900": "i1", "fri-1900": "i2"}})
    assert ok.status_code == 200 and ok.json()["confirmed"] == {"mon-1900": "i1", "fri-1900": "i2"}
