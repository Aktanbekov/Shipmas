"""Compare each account's top posts ("outlier" group: viral, hidden gems, above average) against its typical posts.

Comparing within an account controls for creator, audience and account size, so the
remaining differences are mostly about the content. Findings are then pooled across
accounts and kept when the direction is consistent.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import asdict, dataclass
from typing import Any

import numpy as np


@dataclass
class Row:
    account: str
    tier: str  # outlier | normal
    numeric: dict[str, float | None]
    categorical: dict[str, str | None]


@dataclass
class Finding:
    feature: str
    kind: str  # numeric | categorical
    value: str | None  # category value for categorical findings
    outlier_stat: float  # median (numeric) or prevalence (categorical)
    normal_stat: float
    effect: float  # Cliff's delta (numeric) or prevalence difference (categorical), in [-1, 1]
    consistency: float | None  # share of qualifying accounts agreeing in direction
    n_accounts: int
    n_outliers: int
    n_normals: int
    score: float

    def describe(self) -> str:
        arrow = "higher" if self.effect > 0 else "lower"
        cons = f", consistent in {self.consistency:.0%} of {self.n_accounts} accounts" if self.consistency is not None else ""
        if self.kind == "numeric":
            return (
                f"{self.feature}: top videos median {self.outlier_stat:.3g} vs typical {self.normal_stat:.3g} "
                f"({arrow}, Cliff's delta {self.effect:+.2f}{cons})"
            )
        return (
            f"{self.feature}={self.value}: in {self.outlier_stat:.0%} of top videos vs {self.normal_stat:.0%} of typical ones "
            f"(diff {self.effect:+.2f}{cons})"
        )


def cliffs_delta(a: list[float], b: list[float]) -> float:
    """P(a > b) - P(a < b), in [-1, 1]. Robust to outliers and scale."""
    if not a or not b:
        return 0.0
    x = np.asarray(a, dtype=float)[:, None]
    y = np.asarray(b, dtype=float)[None, :]
    return float(((x > y).sum() - (x < y).sum()) / (x.size * y.size))


def _vals(rows: list[Row], tier: str, feature: str) -> list[float]:
    out = []
    for r in rows:
        if r.tier == tier:
            v = r.numeric.get(feature)
            if v is not None and not (isinstance(v, float) and math.isnan(v)):
                out.append(float(v))
    return out


def _cats(rows: list[Row], tier: str, feature: str) -> list[str]:
    return [str(r.categorical[feature]) for r in rows if r.tier == tier and r.categorical.get(feature) not in (None, "")]


def _consistency(per_account: list[float], pooled: float, min_abs: float = 0.1) -> float | None:
    if not per_account:
        return None
    sign = 1 if pooled > 0 else -1
    agree = sum(1 for d in per_account if abs(d) >= min_abs and (1 if d > 0 else -1) == sign)
    return agree / len(per_account)


def _score(effect: float, consistency: float | None, n_out: int) -> float:
    return abs(effect) * (consistency if consistency is not None else 0.5) * min(1.0, math.sqrt(n_out / 5))


def compare(rows: list[Row], *, min_group: int = 2, min_effect: float = 0.15) -> dict[str, Any]:
    rows = [r for r in rows if r.tier in ("outlier", "normal")]
    by_account: dict[str, list[Row]] = defaultdict(list)
    for r in rows:
        by_account[r.account].append(r)
    numeric_feats = sorted({k for r in rows for k in r.numeric})
    cat_feats = sorted({k for r in rows for k in r.categorical})
    findings: list[Finding] = []

    for f in numeric_feats:
        out_v, norm_v = _vals(rows, "outlier", f), _vals(rows, "normal", f)
        if len(out_v) < min_group or len(norm_v) < min_group:
            continue
        pooled = cliffs_delta(out_v, norm_v)
        per_acc = []
        for acc_rows in by_account.values():
            a, b = _vals(acc_rows, "outlier", f), _vals(acc_rows, "normal", f)
            if len(a) >= min_group and len(b) >= min_group:
                per_acc.append(cliffs_delta(a, b))
        if abs(pooled) < min_effect:
            continue
        cons = _consistency(per_acc, pooled)
        findings.append(
            Finding(f, "numeric", None, float(np.median(out_v)), float(np.median(norm_v)), round(pooled, 3),
                    cons, len(per_acc), len(out_v), len(norm_v), round(_score(pooled, cons, len(out_v)), 4))
        )

    for f in cat_feats:
        out_c, norm_c = _cats(rows, "outlier", f), _cats(rows, "normal", f)
        if len(out_c) < min_group or len(norm_c) < min_group:
            continue
        for value in sorted(set(out_c) | set(norm_c)):
            p_out = out_c.count(value) / len(out_c)
            p_norm = norm_c.count(value) / len(norm_c)
            diff = p_out - p_norm
            if abs(diff) < min_effect:
                continue
            per_acc = []
            for acc_rows in by_account.values():
                a, b = _cats(acc_rows, "outlier", f), _cats(acc_rows, "normal", f)
                if len(a) >= min_group and len(b) >= min_group:
                    per_acc.append(a.count(value) / len(a) - b.count(value) / len(b))
            cons = _consistency(per_acc, diff)
            findings.append(
                Finding(f, "categorical", value, round(p_out, 3), round(p_norm, 3), round(diff, 3),
                        cons, len(per_acc), len(out_c), len(norm_c), round(_score(diff, cons, len(out_c)), 4))
            )

    findings.sort(key=lambda x: x.score, reverse=True)
    n_out = sum(1 for r in rows if r.tier == "outlier")
    n_norm = sum(1 for r in rows if r.tier == "normal")
    return {
        "n_outliers": n_out,
        "n_normals": n_norm,
        "n_accounts": len(by_account),
        "low_confidence": n_out < 8 or n_norm < 8,
        "findings": [asdict(f) | {"text": f.describe()} for f in findings],
    }
