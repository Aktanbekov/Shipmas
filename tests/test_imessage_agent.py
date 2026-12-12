"""The iMessage assistant, offline: a fake Claude client, a mocked Linq API, and the money rules in actions.py."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from middleman import config, costs
from middleman import projects as prj
from middleman.config import Brand
from middleman.db import session
from middleman.imessage import actions as act
from middleman.imessage import agent, handler, jobs, linq, outbox, store
from middleman.models import Generation

CHAT = "8f392755-6865-4b18-880a-227f9d8b458f"


# ------------------------------------------------------------------ fakes

def _usage() -> SimpleNamespace:
    return SimpleNamespace(input_tokens=1200, output_tokens=80, cache_creation_input_tokens=0, cache_read_input_tokens=0)


def tool_call(name: str, args: dict[str, Any], call_id: str = "tu_1") -> SimpleNamespace:
    return SimpleNamespace(content=[SimpleNamespace(type="tool_use", id=call_id, name=name, input=args)],
                           stop_reason="tool_use", usage=_usage())


def answer(text: str) -> SimpleNamespace:
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn", usage=_usage())


class FakeClaude:
    def __init__(self, *responses: SimpleNamespace) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.messages = self

    def create(self, **kw: Any) -> SimpleNamespace:
        self.calls.append({**kw, "messages": list(kw["messages"])})  # the loop keeps appending to its own list
        return self.responses.pop(0)


@pytest.fixture
def quiet_outbox(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    sent: list[str] = []
    monkeypatch.setattr(outbox, "text", lambda chat_id, body, key=None, effect=None: sent.append(body) or "sent")
    monkeypatch.setattr(outbox, "typing", lambda chat_id, on=True: None)
    return sent


@pytest.fixture
def no_jobs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record queued jobs instead of running them."""
    queued: list[str] = []
    monkeypatch.setattr(jobs.QUEUE, "submit", lambda chat, title, work, on_done, on_fail=None: queued.append(title) or 1)
    return queued


def guest(key: str = "c_guest1") -> jobs.Chat:
    return agent.open_chat(key, CHAT, owner=False)


def with_brand(chat: jobs.Chat) -> jobs.Chat:
    prj.save_brand(chat.project_id, Brand(name="Study Abroad Co", product="Admissions help", one_liner="We help"))  # type: ignore[arg-type]
    return chat


def draft(project_id: int | None, status: str = "draft") -> int:
    with session() as s:
        g = Generation(project_id=project_id, status=status, script={"title": "Dorms in Turkey", "scenes": []})
        s.add(g)
        s.commit()
        s.refresh(g)
        return g.id  # type: ignore[return-value]


# ------------------------------------------------------------------ the agent loop

def test_guest_text_runs_a_tool_and_replies() -> None:
    chat = guest()
    claude = FakeClaude(tool_call("ideas_add", {"items": ["dorm costs in Turkey"]}), answer("Added it!"))
    reply, used = agent.respond(chat, "add dorm costs in Turkey", client=claude)  # type: ignore[arg-type]

    assert (reply, used) == ("Added it!", ["ideas_add"])
    assert store.open_items(chat.key) == ["dorm costs in Turkey"]
    first = claude.calls[0]
    assert first["model"] == "claude-haiku-5-5"
    assert first["output_config"] == {"effort": "low"}
    assert first["messages"][-2] == {"role": "user", "content": "add dorm costs in Turkey"}
    assert first["messages"][-1]["role"] == "system" and "GUEST" in first["messages"][-1]["content"]
    names = [t["name"] for t in first["tools"]]
    assert "scripts_write" in names and "budget_set" not in names and "competitor_add" not in names
    # the tool result goes back in one user message, then the final answer is remembered
    assert claude.calls[1]["messages"][-1]["content"][0]["type"] == "tool_result"
    assert agent.history(chat.key)[-2:] == [{"role": "user", "content": "add dorm costs in Turkey"},
                                            {"role": "assistant", "content": "Added it!"}]
    assert costs.spent_by_projects([chat.project_id]) > 0  # the chat model's cost counts toward the guest's $1  # type: ignore[list-item]


def test_owner_gets_owner_tools_and_system_prompt_is_stable() -> None:
    chat = agent.open_chat("c_owner", CHAT, owner=True)
    c1 = FakeClaude(answer("Hi"))
    agent.respond(chat, "hi", client=c1)  # type: ignore[arg-type]
    c2 = FakeClaude(answer("Hello again"))
    agent.respond(agent.open_chat("c_owner", CHAT, owner=True), "hello", client=c2)  # type: ignore[arg-type]
    assert "budget_set" in [t["name"] for t in c1.calls[0]["tools"]]
    assert "OWNER" in c1.calls[0]["messages"][-1]["content"]
    # cache prefix: identical tools and system between texts; the history grows behind it
    assert c1.calls[0]["system"] == c2.calls[0]["system"] and c1.calls[0]["tools"] == c2.calls[0]["tools"]
    assert c2.calls[0]["messages"][0] == {"role": "user", "content": "hi"}


def test_guest_cannot_run_owner_tools_even_if_the_model_asks() -> None:
    out, is_error = agent.run_tool(guest(), "budget_set", {"usd": 400})
    assert is_error and out == act.OWNER_ONLY
    assert config.get_settings().generation.daily_budget_usd != 400


def test_refusal_and_api_errors_get_a_polite_reply() -> None:
    refused = SimpleNamespace(content=[], stop_reason="refusal", usage=_usage())
    reply, _ = agent.respond(guest(), "something", client=FakeClaude(refused))  # type: ignore[arg-type]
    assert "can't help" in reply


# ------------------------------------------------------------------ money rules

def test_paid_step_needs_a_quote_and_a_yes_in_a_later_text(no_jobs: list[str]) -> None:
    chat = guest()
    gid = draft(chat.project_id)
    assert act.video_make(chat, gid, "test").startswith("Not confirmed")
    quote = act.price_quote(chat, "test", gid)
    assert "costs about $0.50" in quote
    assert act.video_make(chat, gid, "test").startswith("Wait for the user's yes")  # same text: refused
    later = guest()  # the user's next text
    assert later.turn == chat.turn + 1
    assert act.video_make(later, gid, "test").startswith("Started")
    assert no_jobs == [f"a test of video #{gid}"]
    assert act.video_make(guest(), gid, "test").startswith("Not confirmed")  # a quote is used once


def test_guest_free_limit(no_jobs: list[str]) -> None:
    chat = with_brand(guest())
    gid = draft(chat.project_id)
    assert "only $2.00 is left" in act.price_quote(chat, "video", gid)  # a 30 s script's video costs ~$3
    assert "costs about $1.39" in act.price_quote(chat, "new", 0)  # a new 12 s video fits the free $2
    costs.record("anthropic", 1.97, "earlier scripts", project_id=chat.project_id)
    assert "only $0.03 is left" in act.scripts_write(chat, idea="cheap dorms")
    assert no_jobs == []
    assert "Spent $1.97 of the free $2.00" in act.usage(chat)


def test_a_new_video_is_quoted_then_made_in_one_go(no_jobs: list[str]) -> None:
    chat = guest()
    assert "No business profile yet" in act.price_quote(chat, "new", 0)
    with_brand(chat)
    assert act.video_new(chat).startswith("Not confirmed")
    assert "a new 12-second video costs about $1.39" in act.price_quote(chat, "new", 0).lower()
    assert act.video_new(chat).startswith("Wait for the user's yes")  # same text: refused
    assert act.video_new(guest(), idea="dorm life").startswith("Started: a new 12-second video")
    assert no_jobs == ["making a new video"]
    assert act.video_new(guest()).startswith("Not confirmed")  # a quote is used once


def test_a_new_video_writes_and_makes_without_sending_the_script(monkeypatch: pytest.MonkeyPatch,
                                                                  quiet_outbox: list[str]) -> None:
    from middleman import pipeline

    calls: dict[str, Any] = {}

    def generate_video(**kw: Any) -> Generation:
        calls["script"] = kw
        return pipeline.get_generation(draft(kw["project_id"]))  # type: ignore[return-value]

    def produce(gen_id: int, **kw: Any) -> Generation:
        calls["produce"] = (gen_id, kw)
        pipeline._update(gen_id, status="ready")
        return pipeline.get_generation(gen_id)  # type: ignore[return-value]

    monkeypatch.setattr(pipeline, "generate_video", generate_video)
    monkeypatch.setattr(pipeline, "produce", produce)
    chat = with_brand(guest())
    store.add_items(chat.key, ["cheap dorms in Istanbul"])
    gen = act.make_quick_video(chat, act._auto_idea(chat), lambda msg: None)
    assert calls["script"]["user_text"] == "cheap dorms in Istanbul"  # their idea list comes first
    assert calls["script"]["seconds"] == 12 and calls["script"]["review"]
    assert calls["produce"] == (gen.id, {"notify": calls["produce"][1]["notify"], "picture_source": "ai"})
    assert quiet_outbox == []  # nothing to read on the way


def test_caption_is_texted_on_its_own(quiet_outbox: list[str]) -> None:
    chat = guest()
    gid = draft(chat.project_id)
    assert "no caption yet" in act.caption_show(chat, gid)
    from middleman import pipeline

    pipeline._update(gid, script={"title": "Dorms", "caption": "Dorms under $300 🏠", "hashtags": ["istanbul", "dorm"]})
    assert act.caption_show(chat, gid).startswith("Sent the caption")
    assert quiet_outbox == ["Dorms under $300 🏠\n\n#istanbul #dorm"]
    assert act.caption_show(guest("c_other"), gid).startswith("There is no video")


def test_all_guests_share_a_daily_cap(no_jobs: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    first = with_brand(guest("c_a"))
    costs.record("anthropic", 0.97, "scripts", project_id=first.project_id)
    s = config.get_settings().model_copy(deep=True)
    s.imessage.guest_daily_cap_usd = 1.0
    monkeypatch.setattr(act, "get_settings", lambda: s)
    second = with_brand(guest("c_b"))
    assert "used up for today" in act.scripts_write(second, idea="dorms")


def test_owner_is_limited_by_the_daily_budget_only(no_jobs: list[str]) -> None:
    owner = with_brand(agent.open_chat("c_owner", CHAT, owner=True))
    assert act.scripts_write(owner, idea="dorms", count=3).startswith("Started")
    costs.record("higgsfield", 100.0, "lots of videos", project_id=owner.project_id)
    assert "of today's $15.00 budget" in act.scripts_write(owner, idea="dorms")


def test_chats_only_see_their_own_videos() -> None:
    a, b = guest("c_a"), guest("c_b")
    gid = draft(a.project_id)
    assert act.script_edit(b, gid, "shorter").startswith("There is no video")
    owner = agent.open_chat("c_owner", CHAT, owner=True)
    assert "belongs to someone else" in act.price_quote(owner, "video", gid)
    assert "Dorms in Turkey" in act.videos_list(a) and act.videos_list(b) == "No scripts or videos yet."


def test_guest_projects_stay_out_of_the_owners_project_list() -> None:
    guest("c_a")
    assert all(p.guest_chat is None for p in prj.list_projects())
    assert any(p.guest_chat == "c_a" for p in prj.list_projects(include_guests=True))


def test_scripts_without_a_profile_or_idea_ask_first(no_jobs: list[str]) -> None:
    chat = guest()
    assert "No business profile yet" in act.scripts_write(chat)
    with_brand(chat)
    store.add_items(chat.key, ["cheap dorms"])
    out = act.scripts_write(chat)
    assert "Ask what the video should be about" in out and "cheap dorms" in out
    assert act.scripts_write(chat, idea="cheap dorms").startswith("Started")


def test_job_scope_keeps_costs_on_the_jobs_project() -> None:
    with costs.job_scope(5):
        t = threading.Thread(target=costs.set_project, args=(9,))  # a chat turn reading another project
        t.start()
        t.join()
        assert costs._PROJECT["id"] == 5
        costs.set_project(6)  # the job itself may switch
        assert costs._PROJECT["id"] == 6
    costs.set_project(None)


# ------------------------------------------------------------------ job queue

def test_queue_runs_jobs_in_order_and_texts_failures(quiet_outbox: list[str]) -> None:
    q = jobs.Queue()
    chat = jobs.Chat("c_q", CHAT, None, False)
    done = threading.Event()
    results: list[Any] = []
    q.submit(chat, "job one", lambda notify: 1, results.append)
    q.submit(chat, "job two", lambda notify: (_ for _ in ()).throw(jobs.GuestLimit("Over the free limit.")),
             lambda r: None)
    q.submit(chat, "job three", lambda notify: 3, lambda r: (results.append(r), done.set()))
    assert done.wait(5)
    assert results == [1, 3]
    assert "Over the free limit." in quiet_outbox


def test_stop_cancels_waiting_and_running_jobs(quiet_outbox: list[str]) -> None:
    q = jobs.Queue()
    chat = jobs.Chat("c_q", CHAT, None, False)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def slow(notify: Any) -> None:
        started.set()
        release.wait(5)
        notify("next step")  # raises Cancelled once stopped

    q.submit(chat, "slow job", slow, lambda r: None)
    q.submit(chat, "waiting job", lambda notify: None, lambda r: None)
    assert started.wait(5)
    assert q.stop("c_q") == 2
    release.set()
    q._pool.submit(finished.set)
    assert finished.wait(5)
    assert any(t.startswith("Stopped: slow job") for t in quiet_outbox)
    assert "Stopped before it started: waiting job." in quiet_outbox


def _imessage_settings(home: Path, **values: float) -> None:
    """Change imessage.* values in this test's settings.yaml copy."""
    path = home / "config" / "settings.yaml"
    text = path.read_text()
    for key, value in values.items():
        text, n = re.subn(rf"^(  {key}:)\s*\S+", rf"\g<1> {value}", text, flags=re.M)
        assert n == 1, key
    path.write_text(text)


def test_long_jobs_text_still_cooking_with_the_step(quiet_outbox: list[str], home: Path) -> None:
    _imessage_settings(home, cooking_every_s=0.05)
    q = jobs.Queue()
    finished = threading.Event()

    def work(notify: Any) -> None:
        notify("Recording voiceover...")
        time.sleep(0.4)

    q.submit(jobs.Chat("c_q", CHAT, None, False), "making video #12", work, lambda r: finished.set())
    assert finished.wait(5)
    notes = [t for t in quiet_outbox if "Still cooking" in t]
    assert notes[0].endswith("Still cooking: making video #12. Now: recording voiceover…")
    assert 1 <= len(notes) <= 3  # the gap doubles each time (0.05, 0.1, 0.2 s here)


def test_still_cooking_note_shows_only_the_step() -> None:
    assert outbox.still_cooking("making video #3", "Tightening the script: too long; no hook").endswith(
        "Still cooking: making video #3. Now: tightening the script…")
    assert outbox.still_cooking("writing 1 script").endswith("Still cooking: writing 1 script.")
    assert outbox.cooking() in outbox.COOKING


# ------------------------------------------------------------------ Linq attachments

def test_send_file_preuploads_then_sends_the_attachment(tmp_path: Any) -> None:
    seen: list[httpx.Request] = []

    def route(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.url.path.endswith("/attachments"):
            return httpx.Response(200, json={"attachment_id": "att-1", "upload_url": "https://upload.test/put",
                                             "required_headers": {"Content-Type": "video/mp4"}})
        return httpx.Response(200 if req.method == "PUT" else 202, json={})

    video = tmp_path / "v.mp4"
    video.write_bytes(b"\0" * 64)
    client = linq.LinqSync("tok", http=httpx.Client(transport=httpx.MockTransport(route)))
    client.send_file(CHAT, video, "video/mp4", "🎬 #12")
    create, put, send = seen
    assert json.loads(create.content) == {"filename": "v.mp4", "content_type": "video/mp4", "size_bytes": 64}
    assert put.method == "PUT" and put.headers["content-type"] == "video/mp4" and put.content == b"\0" * 64
    assert json.loads(send.content)["message"]["parts"] == [{"type": "text", "value": "🎬 #12"},
                                                            {"type": "media", "attachment_id": "att-1"}]


def test_long_texts_split_at_blank_lines() -> None:
    parts = outbox.split("a" * 3000 + "\n\n" + "b" * 3000, limit=3500)
    assert parts == ["a" * 3000, "b" * 3000]


# ------------------------------------------------------------------ webhook path

@pytest.fixture
def linq_env(monkeypatch: pytest.MonkeyPatch):
    import base64

    secret = "whsec_" + base64.b64encode(b"k" * 32).decode()

    def set_env(**values: str) -> None:
        for k, v in values.items():
            monkeypatch.setenv(k, v)
        config.get_secrets.cache_clear()

    set_env(LINQ_WEBHOOK_SECRET=secret, ANTHROPIC_API_KEY="test-key")
    yield secret, set_env
    config.get_secrets.cache_clear()


def _signed(secret: str, text: str, event_id: str) -> tuple[dict[str, str], bytes]:
    import time

    payload = {"api_version": "v3", "webhook_version": "2025-01-01", "event_type": "message.received",
               "event_id": event_id, "data": {"chat_id": CHAT, "from": "+15550107788", "is_from_me": False,
                                              "service": "iMessage",
                                              "message": {"id": f"m-{event_id}", "parts": [{"type": "text", "value": text}]}}}
    body = json.dumps(payload).encode()
    ts = str(int(time.time()))
    return {"webhook-id": event_id, "webhook-timestamp": ts, "webhook-signature": linq.sign(secret, event_id, ts, body)}, body


def test_texts_go_to_the_assistant_but_stop_stays_fixed(linq_env: Any) -> None:
    secret, _ = linq_env
    r = handler.receive(*_signed(secret, "I need a new video about dorms", "e1"))
    assert r.agent and r.needs_delivery
    assert store.recent_turns(1)[0]["inbound"] == "text · 7 words"
    stop = handler.receive(*_signed(secret, "STOP", "e2"))
    assert not stop.agent and stop.handled is not None and stop.handled.outcome.muted
    muted = handler.receive(*_signed(secret, "hello?", "e3"))
    assert not muted.agent  # a stopped chat gets nothing until START


async def test_assistant_is_not_called_while_replies_are_off(linq_env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    secret, _ = linq_env
    monkeypatch.setattr(agent, "respond", lambda *a, **k: pytest.fail("Claude must not be called"))
    r = handler.receive(*_signed(secret, "make me a video", "e1"))
    assert await handler.deliver(r) == "held"


async def test_assistant_reply_is_sent_and_logs_stay_clean(linq_env: Any, monkeypatch: pytest.MonkeyPatch,
                                                          caplog: pytest.LogCaptureFixture) -> None:
    secret, set_env = linq_env
    set_env(LINQ_REPLIES_ENABLED="true", LINQ_API_TOKEN="tok")
    monkeypatch.setattr(outbox, "typing", lambda chat_id, on=True: None)
    monkeypatch.setattr(agent, "respond", lambda chat, text, client=None: ("Sure! Writing it now.", ["scripts_write"]))
    sent: list[dict[str, Any]] = []

    def route(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/messages"):
            sent.append(json.loads(req.content))
        return httpx.Response(202, json={})

    caplog.set_level(logging.DEBUG)
    r = handler.receive(*_signed(secret, "I need a new video about dorms in Turkey", "e9"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(route)) as http:
        assert await handler.deliver(r, http=http) == "sent"
    assert [m["message"]["parts"][0]["value"] for m in sent] == ["Sure! Writing it now."]  # fast: no cooking note
    assert store.recent_turns(1)[0]["reply"] == "(assistant reply · scripts_write)"
    assert "dorms" not in caplog.text and "5550107788" not in caplog.text and CHAT not in caplog.text


async def test_slow_reply_gets_a_cooking_note_first(linq_env: Any, monkeypatch: pytest.MonkeyPatch,
                                                    home: Path) -> None:
    secret, set_env = linq_env
    set_env(LINQ_REPLIES_ENABLED="true", LINQ_API_TOKEN="tok")
    _imessage_settings(home, cooking_after_s=0.05)
    typing: list[bool] = []
    monkeypatch.setattr(outbox, "typing", lambda chat_id, on=True: typing.append(on))

    def slow(chat: Any, text: str, client: Any = None) -> tuple[str, list[str]]:
        time.sleep(0.3)
        return "Here's your list.", ["ideas_list"]

    monkeypatch.setattr(agent, "respond", slow)
    sent: list[dict[str, Any]] = []

    def route(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/messages"):
            sent.append(json.loads(req.content)["message"])
        return httpx.Response(202, json={})

    r = handler.receive(*_signed(secret, "what's left?", "e10"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(route)) as http:
        assert await handler.deliver(r, http=http) == "sent"
    assert sent[0]["parts"][0]["value"] in outbox.COOKING and sent[0]["idempotency_key"] == "cooking-e10"
    assert sent[1]["parts"][0]["value"] == "Here's your list."
    assert typing == [True, True]  # the bubble comes back after the note


def test_start_gets_the_assistant_welcome(linq_env: Any) -> None:
    secret, _ = linq_env
    r = handler.receive(*_signed(secret, "START", "e1"))
    assert not r.agent and r.handled is not None
    assert handler.agent_enabled()


# ------------------------------------------------------------------ reactions and effects

def test_react_puts_a_tapback_on_their_text(monkeypatch: pytest.MonkeyPatch) -> None:
    reacted: list[tuple[str, str]] = []
    monkeypatch.setattr(outbox, "react", lambda message_id, emoji: reacted.append((message_id, emoji)) or "sent")
    chat = guest()
    chat.message_id, chat.service = "msg-123", "iMessage"
    assert act.react(chat, "🔥") == "Reacted."
    assert act.react(chat, "great") == "Use a single emoji."
    chat.service = "SMS"
    assert act.react(chat, "👍").startswith("Skipped")  # on SMS it would arrive as an extra text
    chat.message_id = None
    assert act.react(chat, "👍") == "Nothing to react to."
    assert reacted == [("msg-123", "🔥")]


def test_a_reaction_next_to_the_reply_costs_no_extra_round(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(outbox, "react", lambda message_id, emoji: "sent")
    chat = guest()
    chat.message_id = "msg-1"
    both = SimpleNamespace(content=[SimpleNamespace(type="text", text="Thanks! ❤️ glad you like it."),
                                    SimpleNamespace(type="tool_use", id="tu_1", name="react", input={"emoji": "❤️"})],
                           stop_reason="tool_use", usage=_usage())
    claude = FakeClaude(both)
    reply, used = agent.respond(chat, "love it, thank you!", client=claude)  # type: ignore[arg-type]
    assert (reply, used, len(claude.calls)) == ("Thanks! ❤️ glad you like it.", ["react"], 1)


def test_reactions_use_classic_tapbacks_or_custom_emoji() -> None:
    assert linq.reaction_body("❤️") == {"operation": "add", "type": "love"}
    assert linq.reaction_body("😂") == {"operation": "add", "type": "laugh"}
    assert linq.reaction_body("🎉") == {"operation": "add", "type": "custom", "custom_emoji": "🎉"}


def test_effects_and_reactions_on_the_wire() -> None:
    seen: list[httpx.Request] = []

    def route(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={})

    client = linq.LinqSync("tok", http=httpx.Client(transport=httpx.MockTransport(route)))
    client.send_text(CHAT, "🎉 **Ready!**", effect="fireworks")
    client.send_text(CHAT, "no effect", effect="not-an-effect")
    client.react("8f392755-6865-4b18-880a-227f9d8b458e", "👍")
    first, second, reaction = (json.loads(r.content) for r in seen)
    assert first["message"]["effect"] == {"type": "screen", "name": "fireworks"}
    assert first["message"]["parts"][0]["value"] == "🎉 Ready!"
    assert "effect" not in second["message"]
    assert seen[2].url.path.endswith("/messages/8f392755-6865-4b18-880a-227f9d8b458e/reactions")
    assert reaction == {"operation": "add", "type": "like"}
    with pytest.raises(ValueError):
        client.react("../../chats", "👍")


def test_a_refused_effect_still_delivers_the_text(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str | None] = []

    class Client:
        def send_text(self, chat_id: str, text: str, *, idempotency_key: str | None = None,
                      effect: str | None = None) -> None:
            calls.append(effect)
            if effect:
                raise httpx.HTTPStatusError("bad", request=httpx.Request("POST", "https://x"),
                                            response=httpx.Response(400))

    monkeypatch.setattr(outbox, "_client", lambda: Client())
    assert outbox.text(CHAT, "🎉 Ready", effect="fireworks") == "sent"
    assert calls == ["fireworks", None]


def test_a_finished_video_arrives_with_fireworks(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    effects: list[tuple[str, str | None]] = []
    monkeypatch.setattr(outbox, "text", lambda chat_id, body, key=None, effect=None: effects.append((body, effect)))
    monkeypatch.setattr(outbox, "file", lambda chat_id, path, caption="", effect=None: "sent")
    chat = guest()
    video = tmp_path / "final.mp4"
    video.write_bytes(b"0" * 10)
    gid = draft(chat.project_id, status="ready")
    from middleman import pipeline

    pipeline._update(gid, video_path=str(video), provider="stub")
    act._deliver_video(chat, pipeline.get_generation(gid))  # type: ignore[arg-type]
    body, effect = effects[-1]
    assert effect == "fireworks" and body.startswith(f"🎉 **Your test video #{gid} is ready!**")
