from datetime import UTC, datetime, timedelta
from statistics import median

import pytest

from middleman.analyze.compare import Row, cliffs_delta, compare
from middleman.analyze.metrics import PostMetrics, score_account
from middleman.config import ScoringSettings

NOW = datetime(2026, 12, 1, tzinfo=UTC)


_DEFAULT = object()


def _post(key, views, days_ago, shares=None, saves=None, likes=_DEFAULT, comments=_DEFAULT):
    """likes/comments default to 10% / 1% of views; pass None for hidden."""
    return PostMetrics(key, views, views // 10 if likes is _DEFAULT else likes,
                       views // 100 if comments is _DEFAULT else comments, shares, saves, NOW - timedelta(days=days_ago))


def test_mature_baseline_tiers_and_early_viral():
    cfg = ScoringSettings(min_age_days=3, outlier_threshold=3.0, min_posts_for_baseline=4)
    posts = [_post(i, 1000, 10 + i) for i in range(6)]  # usual: 1000
    posts.append(_post("viral", 5000, 20, shares=250))
    posts.append(_post("meh", 3000, 20))  # 3.0x -> viral boundary
    posts.append(_post("strong", 2000, 12))
    posts.append(_post("low", 100, 20))
    posts.append(_post("fresh_hit", 900_000, 1))  # 1 day old and already far past the threshold: viral now
    posts.append(_post("fresh", 400, 1))  # still collecting views: not judged yet
    baseline, scores = score_account(posts, cfg, NOW)
    by = {s.key: s for s in scores}

    assert baseline == 1000  # young posts never move the baseline
    assert by["viral"].tier == "outlier" and by["viral"].reach == 5.0
    assert by["viral"].share_rate == pytest.approx(0.05)
    assert by["meh"].tier == "outlier"
    assert by["strong"].tier == "strong" and by["low"].tier == "other"
    assert by[0].tier == "normal" and by[0].reach == 1.0
    assert by["fresh_hit"].tier == "outlier"
    assert by["fresh"].tier == "young"
    assert by["viral"].rank > by["meh"].rank > by[0].rank


def test_reach_compares_with_usual_views_at_the_time():
    """An account that grew 10x: old posts are judged against the old normal, new posts against the new one."""
    cfg = ScoringSettings(baseline_window=6, min_posts_for_baseline=8)
    old = [_post(f"old{i}", 100 + i, 200 - i * 10) for i in range(10)]  # 200..110 days ago, ~100 views
    new = [_post(f"new{i}", 1000 + i * 10, 60 - i * 4) for i in range(10)]  # 60..24 days ago, ~1000 views
    hit_old = _post("hit_old", 400, 150)  # 4x its own era, though below today's usual views
    big_new = _post("big_new", 1450, 40)  # 14x the old era, but ordinary for today
    _, scores = score_account(old + new + [hit_old, big_new], cfg, NOW)
    by = {s.key: s for s in scores}
    assert by["hit_old"].tier == "outlier" and by["hit_old"].reach == pytest.approx(4, rel=0.1)
    assert by["big_new"].tier == "normal" and by["big_new"].reach == pytest.approx(1.4, rel=0.05)
    assert by["new3"].tier == "normal" and by["old3"].tier == "normal"


def _curve_account(n=20):
    """~1000 views per post; share and save *rates* fall as views grow (followers engage more than strangers)."""
    posts = []
    for i in range(n):
        v = [400, 700, 1000, 1300, 2000][i % 5]
        posts.append(_post(f"p{i}", v, 10 + i, shares=round(0.2 * v ** 0.6), saves=round(0.1 * v ** 0.6),
                           likes=int(v * 0.08), comments=int(v * 0.01)))
    return posts


def test_hidden_gem_has_ordinary_views_but_unusual_engagement():
    cfg = ScoringSettings(min_posts_for_baseline=8)
    gem = _post("gem", 1000, 15, shares=60, saves=40, likes=80, comments=10)  # ~4-5x usual shares and saves
    _, scores = score_account(_curve_account() + [gem], cfg, NOW)
    by = {s.key: s for s in scores}
    assert by["gem"].tier == "resonant" and by["gem"].engagement > cfg.resonant_lift
    assert by["gem"].reach == pytest.approx(1.0)
    assert by["p2"].tier == "normal" and by["p2"].engagement == pytest.approx(1.0, abs=0.2)
    assert by["gem"].rank > by["p2"].rank


def test_engagement_is_judged_against_posts_with_similar_views():
    """A low-view post seen mostly by followers has a high raw share rate; that alone is not a hit."""
    cfg = ScoringSettings(min_posts_for_baseline=8)
    v = 200
    loyal = _post("loyal", v, 15, shares=round(0.2 * v ** 0.6), saves=round(0.1 * v ** 0.6), likes=16, comments=2)
    posts = _curve_account() + [loyal]
    _, scores = score_account(posts, cfg, NOW)
    by = {s.key: s for s in scores}
    raw_vs_median = (loyal.shares / v) / median(p.shares / p.views for p in posts)
    assert raw_vs_median > 1.8  # a plain rate comparison would call it a gem
    assert by["loyal"].engagement == pytest.approx(1.0, abs=0.25)


def test_small_counts_are_shrunk_and_hidden_likes_ignored():
    cfg = ScoringSettings(min_posts_for_baseline=8)
    posts = [_post(i, 300, 10 + i, shares=1 if i % 3 == 0 else 0, likes=None, comments=3) for i in range(30)]
    lucky = _post("lucky", 300, 12, shares=4, likes=None, comments=3)  # 4 shares where 0 is usual
    _, scores = score_account(posts + [lucky], cfg, NOW)
    by = {s.key: s for s in scores}
    assert by["lucky"].like_rate is None
    assert 1.0 < by["lucky"].engagement < cfg.resonant_lift  # noticed, but 4 shares are not proof
    assert by["lucky"].tier == "normal"


def test_scoring_without_enough_history_is_unscored():
    cfg = ScoringSettings(min_posts_for_baseline=8)
    baseline, scores = score_account([_post(i, 1000, 10) for i in range(3)] + [_post("new", 50, 1)], cfg, NOW)
    assert baseline is None
    assert {s.key: s.tier for s in scores} == {0: "unscored", 1: "unscored", 2: "unscored", "new": "young"}


def test_cliffs_delta():
    assert cliffs_delta([3, 4, 5], [0, 1, 2]) == 1.0
    assert cliffs_delta([0, 1], [5, 6]) == -1.0
    assert cliffs_delta([1, 2], [1, 2]) == 0.0
    assert cliffs_delta([], [1]) == 0.0


def test_compare_finds_consistent_differences_across_accounts():
    rows = []
    for acc in ("a", "b", "c"):
        for i in range(4):  # outliers cut fast and ask questions
            rows.append(Row(acc, "outlier", {"first_cut_s": 0.5 + i * 0.1, "noise": float(i)}, {"hook_type": "question"}))
        for i in range(4):
            rows.append(Row(acc, "normal", {"first_cut_s": 2.5 + i * 0.1, "noise": float(i)}, {"hook_type": "story"}))
    rows.append(Row("a", "other", {"first_cut_s": 9.0}, {}))  # ignored tier

    result = compare(rows)
    feats = {(f["feature"], f["value"]): f for f in result["findings"]}
    assert result["n_outliers"] == 12 and result["n_normals"] == 12 and result["n_accounts"] == 3

    cut = feats[("first_cut_s", None)]
    assert cut["effect"] == -1.0 and cut["consistency"] == 1.0 and cut["n_accounts"] == 3
    assert feats[("hook_type", "question")]["effect"] == 1.0
    assert ("noise", None) not in feats  # no difference -> filtered
    assert result["findings"][0]["score"] >= result["findings"][-1]["score"]
    assert "lower" in cut["text"]
