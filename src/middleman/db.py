"""Engine, sessions, and small persistence helpers."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from typing import Any

from sqlalchemy import Engine, event, text
from sqlmodel import Session, SQLModel, create_engine, select

from middleman import models  # noqa: F401  (register tables)
from middleman.imessage import models as _imessage_models  # noqa: F401  (register tables)
from middleman.config import data_dir, load_brand, load_seed_accounts
from middleman.models import Account, Project, ProjectAccount, RuntimeSetting

# Columns added after the first release: (table, column, SQL type). SQLite cannot add them via create_all.
ADDED_COLUMNS = [
    ("playbook", "project_id", "INTEGER REFERENCES project(id)"),
    ("generation", "project_id", "INTEGER REFERENCES project(id)"),
    ("costentry", "project_id", "INTEGER REFERENCES project(id)"),
    ("post", "comments_sample", "JSON"),
    ("post", "engagement_score", "FLOAT"),
    ("post", "rank_score", "FLOAT"),
    ("generation", "source_post_id", "INTEGER REFERENCES post(id)"),
    ("generation", "voice_key", "TEXT"),
    ("generation", "style_key", "TEXT"),
    ("generation", "kind", "TEXT DEFAULT 'reel'"),
    ("plannedpost", "kind", "TEXT DEFAULT 'reel'"),
    ("project", "guest_chat", "TEXT"),
    ("chatprofile", "setup", "JSON"),
]
ACTIVE_PROJECT_KEY = "state.active_project"
_schema_lock = threading.Lock()  # two threads opening a new database at once must not both create its tables


@lru_cache
def get_engine() -> Engine:
    path = data_dir() / "middleman.db"
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False, "timeout": 30})

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _):  # noqa: ANN001
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    with _schema_lock:
        SQLModel.metadata.create_all(engine)
        _add_missing_columns(engine)
    return engine


def _add_missing_columns(engine: Engine) -> None:
    with engine.begin() as conn:
        for table, column, ddl in ADDED_COLUMNS:
            cols = {row[1] for row in conn.execute(text(f"PRAGMA table_info({table})"))}
            if cols and column not in cols:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))


@contextmanager
def session() -> Iterator[Session]:
    with Session(get_engine(), expire_on_commit=False) as s:
        yield s


def init_db() -> None:
    get_engine()
    ensure_default_project()
    sync_seed_accounts()


def ensure_default_project() -> int:
    """First run (or upgrade from the single-brand version): create a project from config/brand.yaml and
    attach everything that existed before projects."""
    with session() as s:
        first = s.exec(select(Project).order_by(Project.id)).first()
        if first is None:
            brand = load_brand()
            first = Project(name=brand.name if not brand.is_template() else "My startup", brand=brand.model_dump())
            s.add(first)
            s.commit()
            s.refresh(first)
            pid = first.id
            for acc in s.exec(select(Account).where(Account.active == True)):  # noqa: E712
                s.add(ProjectAccount(project_id=pid, account_id=acc.id))  # type: ignore[arg-type]
            for table in ("playbook", "generation", "costentry"):
                s.exec(text(f"UPDATE {table} SET project_id = :pid WHERE project_id IS NULL").bindparams(pid=pid))  # type: ignore[call-overload]
            s.commit()
        pid = first.id
    if get_state(ACTIVE_PROJECT_KEY) is None:
        set_state(ACTIVE_PROJECT_KEY, pid)
    return pid  # type: ignore[return-value]


def sync_seed_accounts() -> int:
    """Link accounts from config/accounts.yaml to the active project if they are not linked yet."""
    seeds = load_seed_accounts()
    if not seeds:
        return 0
    pid = get_state(ACTIVE_PROJECT_KEY)
    added = 0
    with session() as s:
        for item in seeds:
            acc = s.exec(select(Account).where(Account.platform == item["platform"], Account.handle == item["handle"])).first()
            if acc is None:
                acc = Account(platform=item["platform"], handle=item["handle"])
                s.add(acc)
                s.flush()
            if pid and s.get(ProjectAccount, (pid, acc.id)) is None:
                s.add(ProjectAccount(project_id=pid, account_id=acc.id))  # type: ignore[arg-type]
                added += 1
        s.commit()
    return added


def get_state(key: str) -> Any:
    """Small app state (not settings), e.g. the active project. Stored next to runtime settings."""
    with session() as s:
        row = s.get(RuntimeSetting, key)
        return json.loads(row.value) if row else None


def set_state(key: str, value: Any) -> None:
    with session() as s:
        row = s.get(RuntimeSetting, key)
        if row:
            row.value = json.dumps(value)
        else:
            s.add(RuntimeSetting(key=key, value=json.dumps(value)))
        s.commit()


def get_runtime_overrides() -> dict[str, Any]:
    with session() as s:
        return {row.key: json.loads(row.value) for row in s.exec(select(RuntimeSetting))}


def set_runtime_override(key: str, value: Any) -> None:
    from middleman.config import RUNTIME_KEYS

    if key not in RUNTIME_KEYS:
        raise KeyError(f"{key} cannot be changed at runtime")
    with session() as s:
        row = s.get(RuntimeSetting, key)
        if row:
            row.value = json.dumps(value)
        else:
            s.add(RuntimeSetting(key=key, value=json.dumps(value)))
        s.commit()
