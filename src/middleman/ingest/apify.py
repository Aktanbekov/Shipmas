"""Run Apify actors and normalize their output into ScrapedPost records."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from typing import Any

from apify_client import ApifyClient

from middleman import costs
from middleman.config import get_secrets, get_settings


class ScrapeError(RuntimeError):
    pass


@dataclass
class ScrapedPost:
    platform: str
    platform_post_id: str
    handle: str
    url: str
    caption: str = ""
    hashtags: list[str] = field(default_factory=list)
    sound_name: str | None = None
    sound_id: str | None = None
    sound_original: bool | None = None
    posted_at: datetime | None = None
    duration_s: float | None = None
    views: int = 0
    likes: int = 0
    comments: int = 0
    shares: int | None = None
    saves: int | None = None
    video_url: str | None = None
    cover_url: str | None = None
    followers: int | None = None
    comments_sample: list[dict[str, Any]] = field(default_factory=list)  # [{text, likes}] when the listing has them


@lru_cache
def get_client() -> ApifyClient:
    secrets = get_secrets()
    secrets.require("apify_token")
    return ApifyClient(secrets.apify_token)


def run_actor(actor_id: str, run_input: dict[str, Any], *, max_items: int | None = None, purpose: str = "",
              timeout_s: int | None = None) -> list[dict]:
    """Run an actor synchronously and return its dataset items. Records cost. `timeout_s` stops the run on Apify
    after that long; whatever it found by then is returned."""
    cfg = get_settings()
    estimate = (max_items or 50) * cfg.ingest.apify_usd_per_item_estimate
    costs.check_budget(estimate, cfg.generation.daily_budget_usd, f"Apify {actor_id}")
    client = get_client()
    run = client.actor(actor_id).call(
        run_input=run_input,
        max_items=max_items,
        max_total_charge_usd=Decimal(str(cfg.ingest.max_charge_usd_per_run)),
        run_timeout=timedelta(seconds=timeout_s) if timeout_s else None,
    )
    if run is None:
        raise ScrapeError(f"Apify actor {actor_id} did not start")
    try:  # the charge can still grow for a moment after the run ends: read it again
        run = client.run(run.id).get() or run
    except Exception:  # noqa: BLE001, S110  the first reading is still recorded
        pass
    status = str(run.status)
    items = list(client.dataset(run.default_dataset_id).iterate_items()) if run.default_dataset_id else []
    # For pay-per-event actors (all the ones we use) usage_total_usd is what Apify charges for the run.
    # Fall back to the per-item estimate only when the run reports nothing.
    reported = float(run.usage_total_usd or 0.0)
    usd = reported if reported > 0 else len(items) * cfg.ingest.apify_usd_per_item_estimate
    costs.record("apify", usd, purpose or actor_id)
    if "SUCCEEDED" not in status and not items:
        raise ScrapeError(f"Apify actor {actor_id} finished with status {status}: {run.status_message or ''}")
    return items


# ------------------------------------------------------------------ helpers


def _int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _float(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _dt(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, UTC)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    # aware UTC everywhere (naive values are assumed to be UTC)
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _dig(d: dict, *path: str) -> Any:
    cur: Any = d
    for p in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(p)
    return cur
