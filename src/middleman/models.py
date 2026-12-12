"""Database tables (SQLModel / SQLite)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, Column, UniqueConstraint
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(UTC)


class Project(SQLModel, table=True):
    """One startup: its brand profile, competitors, playbooks and videos."""

    id: int | None = Field(default=None, primary_key=True)
    name: str
    brand: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))  # config.Brand fields
    archived: bool = False
    guest_chat: str | None = Field(default=None, index=True)  # iMessage guest's own project (hashed chat key)
    created_at: datetime = Field(default_factory=utcnow)


class ProjectAccount(SQLModel, table=True):
    """Which competitor accounts a project learns from. Accounts (and their scraped posts) are shared."""

    project_id: int = Field(foreign_key="project.id", primary_key=True)
    account_id: int = Field(foreign_key="account.id", primary_key=True)
    created_at: datetime = Field(default_factory=utcnow)


class Account(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("platform", "handle"),)

    id: int | None = Field(default=None, primary_key=True)
    platform: str = Field(index=True)  # tiktok | instagram
    handle: str = Field(index=True)
    followers: int | None = None
    median_views: float | None = None
    active: bool = True
    last_scraped_at: datetime | None = None
    created_at: datetime = Field(default_factory=utcnow)


class Post(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("platform", "platform_post_id"),)

    id: int | None = Field(default=None, primary_key=True)
    account_id: int = Field(foreign_key="account.id", index=True)
    platform: str
    platform_post_id: str
    url: str = ""
    caption: str = ""
    hashtags: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    sound_name: str | None = None
    sound_id: str | None = None
    sound_original: bool | None = None
    posted_at: datetime | None = None
    duration_s: float | None = None
    views: int = 0
    likes: int = 0  # -1 = hidden by the creator
    comments: int = 0
    shares: int | None = None
    saves: int | None = None
    video_url: str | None = None  # remote file URL from the scraper
    cover_url: str | None = None
    media_path: str | None = None  # local downloaded file
    comments_sample: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON))  # from the listing
    outlier_score: float | None = None  # views / the account's usual views at the time ("reach")
    engagement_score: float | None = None  # engagement / the account's usual for that many views
    rank_score: float | None = None  # combined, higher = better
    tier: str | None = None  # outlier | resonant | strong | normal | other | young | unscored
    scraped_at: datetime = Field(default_factory=utcnow)
    analysis_status: str = "pending"  # pending | done | failed | skipped
    analysis_error: str | None = None


class PostAnalysis(SQLModel, table=True):
    post_id: int = Field(foreign_key="post.id", primary_key=True)
    transcript: str = ""
    words: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON))
    timeline: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    features: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    vision: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    top_comments: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow)


class Playbook(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    project_id: int | None = Field(default=None, foreign_key="project.id", index=True)
    version: int
    accounts: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    stats: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    content: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    markdown: str = ""
    created_at: datetime = Field(default_factory=utcnow)


class Generation(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    project_id: int | None = Field(default=None, foreign_key="project.id", index=True)
    playbook_id: int | None = Field(default=None, foreign_key="playbook.id")
    parent_id: int | None = Field(default=None, foreign_key="generation.id")
    source_post_id: int | None = Field(default=None, foreign_key="post.id")  # the competitor video it remakes
    voice_key: str | None = None  # which voice option (settings voice.voices); None = the brand's voice
    style_key: str | None = None  # which visual style (settings generation.styles); None = realistic
    kind: str = "reel"  # reel | carousel (slides in script["slides"], the first one is cover_path)
    mode: str = "new"  # new | remake | regen_video | new_hook
    status: str = "running"  # running | ready | delivered | failed
    stage: str = "script"
    provider: str = ""
    script: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    voice: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))  # words + scene timings
    scene_clips: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON))
    workdir: str | None = None
    video_path: str | None = None
    cover_path: str | None = None
    cost_usd: float = 0.0
    telegram_message_id: int | None = None
    decision: str | None = None  # approved | rejected
    decision_note: str | None = None
    error: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class CostEntry(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    service: str = Field(index=True)  # anthropic | elevenlabs | apify | higgsfield | fal
    description: str = ""
    usd: float = 0.0
    generation_id: int | None = Field(default=None, foreign_key="generation.id")
    project_id: int | None = Field(default=None, foreign_key="project.id", index=True)
    created_at: datetime = Field(default_factory=utcnow, index=True)


class RuntimeSetting(SQLModel, table=True):
    key: str = Field(primary_key=True)
    value: str


class Idea(SQLModel, table=True):
    """A video topic waiting to be made: the viewer's question behind a competitor hit, a question a real
    student asked, or the next episode of a series. Ideas are ranked by `score` and picked by the weekly plan."""

    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True)
    source: str = "competitor"  # competitor | comment | inbox | series | imessage
    source_post_id: int | None = Field(default=None, foreign_key="post.id")
    series_id: int | None = Field(default=None, foreign_key="series.id")
    episode: str | None = None  # the series episode (e.g. a country)
    title: str
    question: str = ""  # the viewer's question the video answers
    angle: str = ""  # how this brand answers it
    format_name: str | None = None  # a playbook format, if one fits
    needs_facts: list[str] = Field(default_factory=list, sa_column=Column(JSON))  # facts the brand must supply first
    demand: float = 0.5  # 0-1: proof that people want this (how much the source beat its account's usual)
    fit: float = 0.5  # 0-1: brings the people the brand serves
    score: float = 0.0  # ranking, higher first
    status: str = "new"  # new | planned | made | skipped
    note: str = ""  # why it fits (shown in the ideas list)
    created_at: datetime = Field(default_factory=utcnow)
    used_at: datetime | None = None


class Series(SQLModel, table=True):
    """A recurring format with one episode per week, e.g. 'What would it cost to study in {episode}?'."""

    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True)
    name: str
    template: str  # the episode title, with {episode} where the episode goes
    episodes: list[str] = Field(default_factory=list, sa_column=Column(JSON))  # still to make, in order
    done: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    notes: str = ""  # facts and structure every episode follows (e.g. the budget items to cover)
    active: bool = True
    created_at: datetime = Field(default_factory=utcnow)


class PlannedPost(SQLModel, table=True):
    """One slot of the weekly plan: which idea, in which voice (language), when to post it, and its video."""

    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True)
    week: str = Field(index=True)  # ISO week of the posting dates, e.g. 2026-W51
    idea_id: int = Field(foreign_key="idea.id")
    kind: str = "reel"  # reel | carousel
    voice_key: str | None = None
    post_at: datetime
    generation_id: int | None = Field(default=None, foreign_key="generation.id")
    status: str = "planned"  # planned | making | ready | approved | rejected | posted | failed | skipped
    attempts: int = 0
    error: str | None = None
    reminded_at: datetime | None = None
    created_at: datetime = Field(default_factory=utcnow)
