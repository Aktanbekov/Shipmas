"""Tables for the iMessage channel. Chats are stored under a keyed hash of the Linq chat id; phone numbers are
never stored. Turns keep only redacted text (items replaced by ‹item›)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Column
from sqlmodel import Field, SQLModel

from middleman.models import utcnow


class ChatItem(SQLModel, table=True):
    """One entry on a chat's list (an idea, or anything else people keep there)."""

    id: int | None = Field(default=None, primary_key=True)
    chat_key: str = Field(index=True)  # hash of the Linq chat id, or "web_…" for the web test
    text: str
    idea_id: int | None = Field(default=None, foreign_key="idea.id")  # owner chats: the idea in the active project
    done_at: datetime | None = None
    created_at: datetime = Field(default_factory=utcnow)


class ChatEvent(SQLModel, table=True):
    """Webhook events already handled (Linq delivers at least once and retries with the same event id)."""

    event_key: str = Field(primary_key=True)
    created_at: datetime = Field(default_factory=utcnow)


class ChatState(SQLModel, table=True):
    chat_key: str = Field(primary_key=True)
    muted: bool = False  # texted STOP
    pending: str | None = None  # text offered back with "Reply YES"
    updated_at: datetime = Field(default_factory=utcnow)


class ChatTurn(SQLModel, table=True):
    """One inbound text and its reply, redacted. Shown at /api/turns."""

    id: int | None = Field(default=None, primary_key=True)
    channel: str = Field(index=True)  # linq | web
    chat_tag: str  # first characters of the chat hash
    inbound: str  # e.g. "cross off 1 · what's left"
    reply: str  # e.g. "Just ‹item›."
    delivery: str = "none"  # sent | held (replies off) | failed | none | simulated
    created_at: datetime = Field(default_factory=utcnow, index=True)


class ChatProfile(SQLModel, table=True):
    """Who a chat is and where its work goes. `linq_chat_id` is Linq's opaque chat id (not a phone number), kept so
    finished scripts and videos can be sent back later."""

    chat_key: str = Field(primary_key=True)
    linq_chat_id: str | None = None
    owner: bool = False  # texted from a number in LINQ_OWNER_HANDLES
    project_id: int | None = Field(default=None, foreign_key="project.id")  # guests: their own project
    turns: int = 0  # incoming texts handled by the assistant (price quotes need a yes in a later text)
    quote: dict = Field(default_factory=dict, sa_column=Column(JSON))  # {"kind", "video", "usd", "turn"}
    setup: dict = Field(default_factory=dict, sa_column=Column(JSON))  # guided first run: step, goal, looks, niche
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class ChatMessage(SQLModel, table=True):
    """The assistant's short memory: recent texts of one chat, deleted after imessage.history_hours."""

    id: int | None = Field(default=None, primary_key=True)
    chat_key: str = Field(index=True)
    role: str  # user | assistant
    text: str
    created_at: datetime = Field(default_factory=utcnow, index=True)


class ChatCard(SQLModel, table=True):
    """When the line's contact card (name + photo) was last sent into a chat: at most once a day per chat."""

    chat_key: str = Field(primary_key=True)
    shared_at: datetime = Field(default_factory=utcnow)
