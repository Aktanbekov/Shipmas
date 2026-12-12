"""Cost ledger and the daily budget guard."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta

from sqlalchemy import func
from sqlmodel import select

from middleman.db import session
from middleman.models import CostEntry, Generation, utcnow


class BudgetExceeded(RuntimeError):
    pass


# Project that new costs are attributed to. One job runs at a time, so a module-level value is enough
# (a context variable would not reach the worker threads the pipeline starts).
_PROJECT: dict[str, int | None] = {"id": None}
# While an iMessage job runs, only its thread may change the project: chat turns for other people run at the same
# time and read projects (which calls set_project), and must not move the job's costs to someone else's project.
_JOB: dict[str, threading.Thread | None] = {"thread": None}


def set_project(project_id: int | None) -> None:
    owner = _JOB["thread"]
    if owner is not None and threading.current_thread() is not owner:
        return
    _PROJECT["id"] = project_id


@contextmanager
def job_scope(project_id: int | None) -> Iterator[None]:
    """Attribute every cost without a video number to `project_id` until the block ends (iMessage job worker)."""
    _JOB["thread"] = threading.current_thread()
    _PROJECT["id"] = project_id
    try:
        yield
    finally:
        _JOB["thread"] = None


def record(service: str, usd: float, description: str = "", generation_id: int | None = None, *,
           project_id: int | None = None) -> None:
    """Add a cost. `project_id` names the project outright (chat turns); otherwise the video's project, else the
    current one."""
    if usd <= 0:
        return
    explicit = project_id
    with session() as s:
        project_id = explicit if explicit is not None else _PROJECT["id"]
        if generation_id is not None and explicit is None:
            g = s.get(Generation, generation_id)
            project_id = (g.project_id if g else None) or project_id
        s.add(CostEntry(service=service, usd=round(usd, 5), description=description[:300], generation_id=generation_id,
                        project_id=project_id))
        if generation_id is not None:
            gen = s.get(Generation, generation_id)
            if gen:
                gen.cost_usd = round((gen.cost_usd or 0) + usd, 5)
        s.commit()


def _start_of_today() -> datetime:
    now = utcnow()
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def spent_since(since: datetime) -> float:
    with session() as s:
        total = s.exec(select(func.coalesce(func.sum(CostEntry.usd), 0.0)).where(CostEntry.created_at >= since)).one()
    return float(total or 0.0)


def spent_today() -> float:
    return spent_since(_start_of_today())


def breakdown(days: int = 1) -> dict[str, float]:
    since = _start_of_today() - timedelta(days=days - 1)
    with session() as s:
        rows = s.exec(
            select(CostEntry.service, func.sum(CostEntry.usd)).where(CostEntry.created_at >= since).group_by(CostEntry.service)
        ).all()
    return {svc: round(float(total), 4) for svc, total in rows}


def by_project(days: int = 1) -> dict[int | None, float]:
    since = _start_of_today() - timedelta(days=days - 1)
    with session() as s:
        rows = s.exec(
            select(CostEntry.project_id, func.sum(CostEntry.usd)).where(CostEntry.created_at >= since)
            .group_by(CostEntry.project_id)
        ).all()
    return {pid: round(float(total), 4) for pid, total in rows}


def spent_by_projects(project_ids: list[int], since: datetime | None = None) -> float:
    """Total ever spent on these projects (or since `since`)."""
    if not project_ids:
        return 0.0
    with session() as s:
        q = select(func.coalesce(func.sum(CostEntry.usd), 0.0)).where(CostEntry.project_id.in_(project_ids))  # type: ignore[union-attr]
        if since is not None:
            q = q.where(CostEntry.created_at >= since)
        return float(s.exec(q).one() or 0.0)


def start_of_today() -> datetime:
    return _start_of_today()


def check_budget(estimate_usd: float, daily_budget_usd: float, what: str = "this step") -> None:
    """Raise BudgetExceeded if spending `estimate_usd` now would cross today's cap."""
    spent = spent_today()
    if spent + estimate_usd > daily_budget_usd:
        raise BudgetExceeded(
            f"{what} would cost ~${estimate_usd:.2f}; already spent ${spent:.2f} of the "
            f"${daily_budget_usd:.2f} daily budget. Raise it in /settings or wait until tomorrow (UTC)."
        )
