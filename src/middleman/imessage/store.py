"""Persistence for the iMessage list: per-chat items, handled events (dedupe) and redacted turns.

Chats are keyed by an HMAC of the Linq chat id with a random per-install salt, so the database never holds the
chat id or a phone number. Message contents live only as list items, which is what the list is for.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import threading
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy.exc import IntegrityError
from sqlmodel import col, delete, select

from middleman.db import get_state, session, set_state
from middleman.imessage import brain
from middleman.imessage.models import ChatCard, ChatEvent, ChatItem, ChatState, ChatTurn
from middleman.models import Idea, utcnow

log = logging.getLogger(__name__)

SALT_KEY = "imessage.salt"
_lock = threading.Lock()  # one text at a time: two webhooks for the same chat must not read the same list


def _salt() -> bytes:
    value = get_state(SALT_KEY)
    if not value:
        value = secrets.token_hex(32)
        set_state(SALT_KEY, value)
    return bytes.fromhex(value)


def chat_key(chat_id: str, channel: str = "linq") -> str:
    digest = hmac.new(_salt(), chat_id.encode(), hashlib.sha256).hexdigest()[:24]
    return ("c_" if channel == "linq" else "web_") + digest


def claim_event(event_key: str) -> bool:
    """True the first time an event is seen; False for a duplicate delivery."""
    with session() as s:
        s.add(ChatEvent(event_key=event_key[:200]))
        try:
            s.commit()
            return True
        except IntegrityError:
            s.rollback()
            return False


def release_event(event_key: str) -> None:
    """Forget an event whose handling failed, so Linq's retry is processed."""
    with session() as s:
        s.exec(delete(ChatEvent).where(ChatEvent.event_key == event_key[:200]))  # type: ignore[call-overload]
        s.commit()


@dataclass
class Handled:
    outcome: brain.Outcome
    turn_id: int


def _new_idea(s, project_id: int, text: str) -> int:
    from middleman.ideas import score

    idea = Idea(project_id=project_id, source="imessage", title=text[:200], question=text[:400], demand=0.6, fit=0.8,
                score=score(0.6, 0.8, "imessage"), note="texted to the iMessage list")
    s.add(idea)
    s.flush()
    return idea.id  # type: ignore[return-value]


def handle_text(key: str, text: str, *, channel: str, owner_project: int | None = None) -> Handled:
    """Apply one text to a chat's list and record the redacted turn. `owner_project`: the chat belongs to the
    owner, so new items also become ideas in that project and crossing one off marks its idea made."""
    with _lock, session() as s:
        state = s.get(ChatState, key) or ChatState(chat_key=key)
        rows = list(s.exec(select(ChatItem).where(ChatItem.chat_key == key, col(ChatItem.done_at).is_(None))
                           .order_by(col(ChatItem.id))))
        out = brain.respond(text, [brain.Item(r.id, r.text) for r in rows], pending=state.pending,  # type: ignore[arg-type]
                            muted=state.muted)
        for item in out.add:
            idea_id = _new_idea(s, owner_project, item) if owner_project else None
            s.add(ChatItem(chat_key=key, text=item, idea_id=idea_id))
        done = set(out.done)
        for r in rows:
            if r.id in done:
                r.done_at = utcnow()
                s.add(r)
                idea = s.get(Idea, r.idea_id) if r.idea_id else None
                if idea and idea.status in ("new", "planned"):
                    idea.status, idea.used_at = "made", utcnow()
                    s.add(idea)
        state.pending, state.muted, state.updated_at = out.pending, out.muted, utcnow()
        s.add(state)
        delivery = "none" if out.reply is None else ("simulated" if channel == "web" else "pending")
        turn = ChatTurn(channel=channel, chat_tag=key.split("_", 1)[-1][:6], inbound=out.inbound_redacted,
                        reply=out.reply_redacted or "(no reply)", delivery=delivery)
        s.add(turn)
        s.commit()
        s.refresh(turn)
        return Handled(outcome=out, turn_id=turn.id)  # type: ignore[arg-type]


def mark_delivery(turn_id: int, delivery: str, *, reply: str | None = None) -> None:
    with session() as s:
        turn = s.get(ChatTurn, turn_id)
        if turn:
            turn.delivery = delivery
            if reply is not None:
                turn.reply = reply
            s.add(turn)
            s.commit()


def is_muted(key: str) -> bool:
    with session() as s:
        state = s.get(ChatState, key)
        return bool(state and state.muted)


def card_due(key: str, every: timedelta = timedelta(hours=24)) -> bool:
    """True when the contact card wasn't sent into this chat in the last `every` (Linq suggests once a day)."""
    with session() as s:
        recent = s.exec(select(ChatCard).where(ChatCard.chat_key == key,  # type: ignore[call-overload]
                                               col(ChatCard.shared_at) > utcnow() - every)).first()
        return recent is None


def mark_card_shared(key: str) -> None:
    with session() as s:
        card = s.get(ChatCard, key) or ChatCard(chat_key=key)
        card.shared_at = utcnow()
        s.add(card)
        s.commit()


def record_turn(key: str, *, channel: str, inbound: str, reply: str, delivery: str) -> int:
    """A redacted turn for /api/turns (the assistant path: no message text, only its size and the tools used)."""
    with session() as s:
        turn = ChatTurn(channel=channel, chat_tag=key.split("_", 1)[-1][:6], inbound=inbound, reply=reply,
                        delivery=delivery)
        s.add(turn)
        s.commit()
        s.refresh(turn)
        return turn.id  # type: ignore[return-value]


def add_items(key: str, texts: list[str], *, owner_project: int | None = None) -> list[str]:
    """Add items to a chat's list (the assistant path). Owner items also become ideas in `owner_project`."""
    added: list[str] = []
    with _lock, session() as s:
        n_open = len(list(s.exec(select(ChatItem.id).where(ChatItem.chat_key == key, col(ChatItem.done_at).is_(None)))))
        for text in texts:
            text = " ".join(text.split())[:300]
            if not text or n_open >= brain.MAX_ITEMS:
                continue
            idea_id = _new_idea(s, owner_project, text) if owner_project else None
            s.add(ChatItem(chat_key=key, text=text, idea_id=idea_id))
            added.append(text)
            n_open += 1
        s.commit()
    return added


def cross_off(key: str, queries: list[str]) -> tuple[list[str], list[str]]:
    """Cross off the items these words point to; returns (crossed off, queries that matched nothing)."""
    done: list[str] = []
    missing: list[str] = []
    with _lock, session() as s:
        rows = list(s.exec(select(ChatItem).where(ChatItem.chat_key == key, col(ChatItem.done_at).is_(None))
                           .order_by(col(ChatItem.id))))
        for q in queries:
            hits = brain.find(q, [brain.Item(r.id, r.text) for r in rows if r.done_at is None])  # type: ignore[arg-type]
            if not hits:
                missing.append(q)
                continue
            for r in rows:
                if r.id in {h.id for h in hits} and r.done_at is None:
                    r.done_at = utcnow()
                    s.add(r)
                    done.append(r.text)
                    idea = s.get(Idea, r.idea_id) if r.idea_id else None
                    if idea and idea.status in ("new", "planned"):
                        idea.status, idea.used_at = "made", utcnow()
                        s.add(idea)
        s.commit()
    return done, missing


def open_items(key: str) -> list[str]:
    with session() as s:
        return [r.text for r in s.exec(select(ChatItem).where(ChatItem.chat_key == key, col(ChatItem.done_at).is_(None))
                                       .order_by(col(ChatItem.id)))]


def recent_turns(n: int = 5, channel: str | None = None) -> list[dict]:
    with session() as s:
        q = select(ChatTurn).order_by(col(ChatTurn.id).desc()).limit(n)
        if channel:
            q = q.where(ChatTurn.channel == channel)
        return [{"at": t.created_at.isoformat(timespec="seconds"), "channel": t.channel, "chat": t.chat_tag,
                 "inbound": t.inbound, "reply": t.reply, "delivery": t.delivery} for t in s.exec(q)]


def purge_web(older_than: timedelta = timedelta(hours=24)) -> None:
    """Web-test lists are throwaway: drop them after a day."""
    cutoff = utcnow() - older_than
    with session() as s:
        s.exec(delete(ChatItem).where(col(ChatItem.chat_key).startswith("web_"), col(ChatItem.created_at) < cutoff))  # type: ignore[call-overload]
        s.exec(delete(ChatState).where(col(ChatState.chat_key).startswith("web_"), col(ChatState.updated_at) < cutoff))  # type: ignore[call-overload]
        s.commit()
