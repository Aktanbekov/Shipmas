"""Score every post against its own account, from the scraped numbers alone (no video needed).

reach       views / the account's usual views around the time the post went up (median of the posts
            published closest in time), so a growing or shrinking account is compared with itself at
            that moment, not with its all-time median.
engagement  shares, saves, comments and likes compared with what this account usually gets *at that
            number of views*. Engagement rates fall as a video reaches non-followers, so a low-view post
            seen mostly by loyal followers is not mistaken for a great one. Small counts are shrunk toward
            "usual" so 2 shares on a tiny video do not look like a hit.

Tiers:
  outlier   viral: reach >= threshold (a post younger than min_age_days already counts once it gets there)
  resonant  hidden gem: ordinary reach, but the audience shared/saved/commented far more than usual
  strong    above average reach, not viral
  normal    typical reach (the comparison group)
  other     below average
  young     too new to judge
  unscored  too few posts for a baseline
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from statistics import median

import numpy as np

from middleman.config import ScoringSettings

# How much each signal counts toward engagement. Shares and saves mean "worth passing on / keeping";
# comments mean conversation (or a comment-bait CTA); likes are the weakest signal.
ENGAGEMENT_WEIGHTS = {"shares": 3.0, "saves": 3.0, "comments": 2.0, "likes": 1.0}
PRIOR_COUNT = 3.0  # pseudo-events added to observed and expected counts: shrinks lifts built on a handful of events
MIN_TOTAL_EVENTS = 10  # a metric is ignored for an account with fewer events than this in total
WINNER_TIERS = ("outlier", "resonant", "strong")


@dataclass
class PostMetrics:
    key: object  # caller's identifier (post id)
    views: int
    likes: int | None  # None when hidden or unknown
    comments: int | None
    shares: int | None
    saves: int | None
    posted_at: datetime | None


@dataclass
class Score:
    key: object
    reach: float | None  # views / usual views at the time (lower bound for young posts)
    tier: str
    share_rate: float | None
    save_rate: float | None
    comment_rate: float | None
    like_rate: float | None
    engagement: float | None = None  # 1.0 = what this account usually gets for that many views
    rank: float | None = None  # log(reach) + weight * log(engagement); higher = better video


def _rate(x: int | None, views: int) -> float | None:
    if x is None or views <= 0:
        return None
    return x / views


def _ts(dt: datetime | None) -> float | None:
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp()


def usual_views(posts: list[PostMetrics], reference: list[PostMetrics], window: int) -> dict[object, float]:
    """Usual views for each post: median views of the `window` reference posts published closest in time,
    leaving the post itself out. Falls back to all other reference posts when timing is unknown."""
    ref = [(p, _ts(p.posted_at), math.log(max(p.views, 1))) for p in reference]
    out: dict[object, float] = {}
    for p in posts:
        t = _ts(p.posted_at)
        others = [(rt, lv) for q, rt, lv in ref if q is not p]
        if not others:
            continue
        timed = [(abs(rt - t), lv) for rt, lv in others if rt is not None] if t is not None else []
        if len(timed) > window:
            timed.sort(key=lambda x: x[0])
            vals = [lv for _, lv in timed[:window]]
        else:
            vals = [lv for _, lv in others]
        out[p.key] = math.exp(median(vals))
    return out


def _fit_rate(reference: list[PostMetrics], metric: str) -> tuple[float, float] | None:
    """log(rate) ~ a + b*log(views) over the reference posts (Theil-Sen slope, robust to outliers).
    None when the account has too little data for this metric."""
    pts = [(p.views, getattr(p, metric)) for p in reference if getattr(p, metric) is not None and p.views > 0]
    if len(pts) < 5 or sum(x for _, x in pts) < MIN_TOTAL_EVENTS:
        return None
    u = np.log([v for v, _ in pts])
    y = np.log([(x + 0.5) / v for v, x in pts])
    slope = 0.0
    if len(pts) >= 10:
        du = u[:, None] - u[None, :]
        dy = y[:, None] - y[None, :]
        mask = np.triu(np.abs(du) > 0.1, k=1)
        if mask.sum() >= 10:
            slope = float(np.clip(np.median(dy[mask] / du[mask]), -0.8, 0.3))
    return float(np.median(y - slope * u)), slope


def engagement_lifts(posts: list[PostMetrics], reference: list[PostMetrics]) -> dict[object, float | None]:
    """Weighted geometric mean of (observed + prior) / (expected + prior) over the available metrics."""
    parts: dict[object, list[tuple[float, float]]] = defaultdict(list)
    for metric, weight in ENGAGEMENT_WEIGHTS.items():
        fit = _fit_rate(reference, metric)
        if fit is None:
            continue
        a, b = fit
        for p in posts:
            x = getattr(p, metric)
            if x is None or p.views <= 0:
                continue
            expected = p.views * math.exp(a + b * math.log(p.views))
            parts[p.key].append((weight, math.log((x + PRIOR_COUNT) / (expected + PRIOR_COUNT))))
    out: dict[object, float | None] = {}
    for p in posts:
        ws = parts.get(p.key)
        out[p.key] = math.exp(sum(w * v for w, v in ws) / sum(w for w, _ in ws)) if ws else None
    return out


def score_account(posts: list[PostMetrics], cfg: ScoringSettings, now: datetime) -> tuple[float | None, list[Score]]:
    """Return (median views of mature posts, per-post scores).

    The baselines use only posts older than `min_age_days`, because recent posts have not finished
    accumulating views. A recent post can still be called viral once it beats the threshold.
    """
    cutoff = now - timedelta(days=cfg.min_age_days)

    def is_young(p: PostMetrics) -> bool:
        return p.posted_at is not None and p.posted_at > cutoff

    mature = [p for p in posts if not is_young(p)]
    rates = {
        p.key: dict(share_rate=_rate(p.shares, p.views), save_rate=_rate(p.saves, p.views),
                    comment_rate=_rate(p.comments, p.views), like_rate=_rate(p.likes, p.views))
        for p in posts
    }
    if len(mature) < cfg.min_posts_for_baseline:
        return None, [Score(p.key, None, "young" if is_young(p) else "unscored", **rates[p.key]) for p in posts]

    baseline = median(p.views for p in mature)
    usual = usual_views(posts, mature, cfg.baseline_window)
    lifts = engagement_lifts(posts, mature)
    scores: list[Score] = []
    for p in posts:
        base = usual.get(p.key)
        if not base:
            scores.append(Score(p.key, None, "young" if is_young(p) else "unscored", **rates[p.key]))
            continue
        reach = max(p.views, 1) / base
        eng = lifts.get(p.key)
        rank = math.log(reach) + (cfg.engagement_weight * math.log(eng) if eng else 0.0)
        if reach >= cfg.outlier_threshold:
            tier = "outlier"
        elif is_young(p):
            tier = "young"
        elif eng is not None and eng >= cfg.resonant_lift and reach >= cfg.resonant_min_reach:
            tier = "resonant"
        elif cfg.normal_low <= reach <= cfg.normal_high:
            tier = "normal"
        elif reach > cfg.normal_high:
            tier = "strong"
        else:
            tier = "other"
        scores.append(Score(p.key, round(reach, 3), tier, **rates[p.key],
                            engagement=round(eng, 3) if eng is not None else None, rank=round(rank, 4)))
    return baseline, scores
