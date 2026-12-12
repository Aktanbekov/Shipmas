"""Middleman's web app: the public iMessage page, the Linq webhook, /api/* and the two Power-Up demos.

Run: uv run middleman web   (http://127.0.0.1:8000)
  /                  public page with a "Text START" button (opens iMessage on the line's number)
  /contact-card.jpg  the line's iMessage contact photo (Shipmas mascot), set on Linq with `middleman contact-card`
  /api/health        what is configured (booleans only, never a secret)
  /api/turns         the last five turns, redacted
  /api/brain         web test of the same list brain (GET: canned run, POST: your text). Simulation, not iMessage.
  /webhooks/linq     Linq webhook (Standard Webhooks signature, dedupe, replies only when enabled)
  /luxor             Luxor Power-Up: script checks in a Luxor Sandbox, first failing test explained
  /plan              Shelled Power-Up reference prototype: plan the week's posting slots together
"""

from __future__ import annotations

import re
import secrets
import threading
import time
from collections import defaultdict, deque
from html import escape
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import text

from middleman.config import digits, get_secrets
from middleman.db import init_db, session
from middleman.imessage import handler, store, tracking
from middleman.powerups import plan_board, script_check

PAGES = Path(__file__).resolve().parent / "pages"
_SESSION = re.compile(r"^[A-Za-z0-9_-]{6,64}$")


class RateLimit:
    """Per-client sliding window, so a public page can't be used to fill the database."""

    def __init__(self, per_minute: int) -> None:
        self.per_minute = per_minute
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, client: str) -> bool:
        now = time.monotonic()
        with self._lock:
            hits = self._hits[client]
            while hits and now - hits[0] > 60:
                hits.popleft()
            if len(hits) >= self.per_minute:
                return False
            hits.append(now)
            if len(self._hits) > 5000:
                self._hits.clear()
            return True


class BrainIn(BaseModel):
    text: str = Field(max_length=500)
    session: str = Field(default="", max_length=64)


class ConfirmIn(BaseModel):
    picks: dict[str, str] = Field(default_factory=dict)


class TakeIn(BaseModel):
    slot: str = Field(max_length=32)
    avoid: list[str] = Field(default_factory=list, max_length=20)  # ideas in your draft


def _client(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _page(name: str, **values: str) -> HTMLResponse:
    html = (PAGES / name).read_text(encoding="utf-8")
    for key, value in values.items():
        html = html.replace("{{" + key + "}}", value)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


def _luxor_ready() -> bool:
    return bool(get_secrets().luxor_api_key) and find_spec("luxor_ai") is not None


def create_app() -> FastAPI:
    init_db()
    app = FastAPI(title="Shipmas", docs_url=None, redoc_url=None, openapi_url=None)
    brain_limit, luxor_limit, plan_limit = RateLimit(30), RateLimit(10), RateLimit(60)
    live_runs = script_check.LiveRunLimit(get_secrets().luxor_live_runs_per_hour)
    boards = plan_board.Boards()

    # ------------------------------------------------------------ public page + iMessage

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        number = get_secrets().linq_phone_number or ""
        d = digits(number)
        href = f"sms:+{d}?&body=START" if d else "#"
        return _page("index.html", sms_href=escape(href), line_ready="true" if d else "false",
                     line_number=escape(number or "line not connected yet"))

    @app.get("/contact-card.jpg")
    def contact_card() -> Response:
        """The line's iMessage contact photo (the Shipmas mascot), fetched by Linq."""
        return Response((PAGES / "contact-card.jpg").read_bytes(), media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=3600"})

    @app.get("/static/style.css")
    def style() -> Response:
        return Response((PAGES / "style.css").read_text(encoding="utf-8"), media_type="text/css")

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        s = get_secrets()
        try:
            with session() as db:
                db.exec(text("SELECT 1"))  # type: ignore[call-overload]
            db_ok = "ok"
        except Exception as e:  # noqa: BLE001
            db_ok = type(e).__name__
        return {
            "ok": db_ok == "ok", "service": "shipmas", "channel": "iMessage via Linq", "db": db_ok,
            "linq": {"webhook_secret": bool(s.linq_webhook_secret), "api_token": bool(s.linq_api_token),
                     "line_number": bool(s.linq_phone_number), "replies_enabled": s.linq_replies_enabled},
            "merry_shipmas_tracking": {"configured": tracking.configured()},
            "luxor": {"api_key": bool(s.luxor_api_key), "sdk_installed": find_spec("luxor_ai") is not None},
        }

    @app.get("/api/turns")
    def turns() -> dict[str, Any]:
        return {"turns": store.recent_turns(5),
                "redacted": "List items appear as ‹item›; chats are hashed; phone numbers are never stored."}

    @app.get("/api/brain")
    def brain_demo() -> dict[str, Any]:
        """A one-click web test: a fresh throwaway list, the two texts from the spec, and whether it passed."""
        key = store.chat_key(secrets.token_hex(8), channel="web")
        transcript = []
        for msg in ("Add milk and eggs", "Got milk. What's left?"):
            out = store.handle_text(key, msg, channel="web").outcome
            transcript.append({"you": msg, "shipmas": out.reply})
        return {"simulation": "web test of the iMessage brain, not iMessage", "transcript": transcript,
                "pass": transcript[-1]["shipmas"] == "Just eggs."}

    @app.post("/api/brain")
    def brain(body: BrainIn, request: Request) -> JSONResponse:
        if not brain_limit.allow(_client(request)):
            return JSONResponse({"error": "too many messages, wait a minute"}, status_code=429)
        session_id = body.session if _SESSION.match(body.session or "") else secrets.token_hex(8)
        store.purge_web()
        key = store.chat_key(session_id, channel="web")
        out = store.handle_text(key, body.text, channel="web").outcome
        return JSONResponse({"simulation": "web test, not iMessage", "session": session_id, "reply": out.reply,
                             "list": store.open_items(key)})

    @app.post("/webhooks/linq")
    async def linq_webhook(request: Request, background: BackgroundTasks) -> JSONResponse:
        body = await request.body()
        received = await run_in_threadpool(handler.receive, request.headers, body)
        if received.needs_delivery:
            background.add_task(handler.deliver, received)
        return JSONResponse(received.body, status_code=received.status)

    # ------------------------------------------------------------ Luxor Power-Up

    @app.get("/luxor", response_class=HTMLResponse)
    def luxor_page() -> HTMLResponse:
        import json

        return _page("luxor.html", sample=escape(json.dumps(script_check.SAMPLE, ensure_ascii=False)),
                     live_ready="true" if _luxor_ready() else "false")

    @app.post("/api/luxor/run")
    async def luxor_run(request: Request) -> JSONResponse:
        if not luxor_limit.allow(_client(request)):
            return JSONResponse({"error": "too many runs, wait a minute"}, status_code=429)
        try:
            raw = await request.json()
        except ValueError:
            return JSONResponse({"error": "send JSON"}, status_code=400)
        if not isinstance(raw, dict):
            return JSONResponse({"error": "send a JSON object"}, status_code=400)
        live = raw.get("mode") == "luxor"
        if live:
            if not _luxor_ready():
                return JSONResponse({"error": "live Luxor runs need LUXOR_API_KEY on the server and "
                                              "`uv sync --extra luxor`"}, status_code=400)
            if not live_runs.take():
                return JSONResponse({"error": "live run limit reached for this hour; try the offline mock"},
                                    status_code=429)
            runner: script_check.Runner = script_check.LuxorRunner(get_secrets().luxor_api_key or "")
        else:
            runner = script_check.MockRunner()
        try:
            result = await run_in_threadpool(script_check.check_script, raw, runner)
        except script_check.InputError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        return JSONResponse(result)

    # ------------------------------------------------------------ Shelled Power-Up (reference prototype)

    @app.get("/plan", response_class=HTMLResponse)
    def plan_page() -> HTMLResponse:
        return _page("plan.html")

    def _board(board_id: str) -> plan_board.Board | None:
        return boards.get(board_id) if _SESSION.match(board_id) else None

    @app.get("/api/plan/{board_id}")
    def plan_get(board_id: str) -> JSONResponse:
        board = _board(board_id)
        return JSONResponse(board.snapshot()) if board else JSONResponse({"error": "bad board id"}, status_code=400)

    @app.post("/api/plan/{board_id}/confirm")
    def plan_confirm(board_id: str, body: ConfirmIn, request: Request) -> JSONResponse:
        board = _board(board_id)
        if board is None or not plan_limit.allow(_client(request)):
            return JSONResponse({"error": "bad board id or too many requests"}, status_code=400)
        result = board.confirm(body.picks)
        status = 200 if result.ok else (409 if result.conflicts else 400)
        return JSONResponse(plan_board.result_dict(result), status_code=status)

    @app.post("/api/plan/{board_id}/simulate-take")
    def plan_take(board_id: str, body: TakeIn) -> JSONResponse:
        board = _board(board_id)
        if board is None or body.slot not in board.slots:
            return JSONResponse({"error": "bad board or slot"}, status_code=400)
        return JSONResponse(board.take(body.slot, avoid=set(body.avoid)))

    @app.post("/api/plan/{board_id}/reset")
    def plan_reset(board_id: str) -> JSONResponse:
        board = _board(board_id)
        if board is None:
            return JSONResponse({"error": "bad board id"}, status_code=400)
        board.reset()
        return JSONResponse(board.snapshot())

    return app
