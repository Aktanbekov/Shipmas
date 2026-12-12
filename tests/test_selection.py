"""Which videos get the paid analysis, when an account is scanned again, and where comments come from."""

from datetime import timedelta

from sqlmodel import select

from middleman import pipeline
from middleman.config import get_settings
from middleman.db import init_db, session
from middleman.models import Account, Post, PostAnalysis, utcnow


def _add(acc_id: int, pid: str, tier: str, reach: float, eng: float | None, rank: float, platform: str = "instagram",
         **kw) -> int:
    with session() as s:
        p = Post(account_id=acc_id, platform=platform, platform_post_id=pid, url=f"https://i/{pid}", tier=tier,
                 outlier_score=reach, engagement_score=eng, rank_score=rank, **kw)
        s.add(p)
        s.commit()
        return p.id  # type: ignore[return-value]


def test_selection_takes_viral_then_gems_then_typical():
    init_db()
    acc = pipeline.add_account("instagram", "a")
    names = {}
    for i in range(8):  # more viral videos than we analyze: best rank first
        names[_add(acc.id, f"v{i}", "outlier", 3 + i, 1.0, 1 + i)] = f"v{i}"
    for i in range(4):
        names[_add(acc.id, f"g{i}", "resonant", 1.0, 2 + i, 0.3 + i / 10)] = f"g{i}"
    names[_add(acc.id, "s0", "strong", 2.0, 1.0, 0.7)] = "s0"
    for i, r in enumerate([0.6, 0.95, 1.0, 1.05, 1.4, 0.8, 1.2]):
        names[_add(acc.id, f"n{i}", "normal", r, 1.0, 0)] = f"n{i}"
    names[_add(acc.id, "x", "other", 0.2, 1.0, -1.6)] = "x"

    picked = [names[i] for i in pipeline.select_for_analysis(acc.id)]
    assert picked[:6] == ["v7", "v6", "v5", "v4", "v3", "v2"]  # max_outliers_per_account, best first
    assert picked[6:9] == ["g3", "g2", "g1"]  # max_resonant_per_account, highest engagement first
    assert set(picked[9:]) == {"n1", "n2", "n3", "n5", "n6"}  # the 5 closest to usual views
    assert "s0" not in picked and "x" not in picked


def test_selection_tops_up_with_above_average_when_there_are_no_hits():
    init_db()
    acc = pipeline.add_account("instagram", "quiet")
    names = {}
    for i, r in enumerate([2.5, 1.6, 2.0, 1.8]):
        names[_add(acc.id, f"s{i}", "strong", r, 1.0, r)] = f"s{i}"
    names[_add(acc.id, "n0", "normal", 1.0, 1.0, 0)] = "n0"
    picked = [names[i] for i in pipeline.select_for_analysis(acc.id)]
    assert picked == ["s0", "s2", "s3", "n0"]  # min_winners_per_account = 3, best first


def test_scan_schedule():
    s = get_settings()
    now = utcnow()
    assert pipeline.scan_state(None, 0, s, now) == "new"
    assert pipeline.scan_state(now - timedelta(hours=2), 80, s, now) == "reuse"
    assert pipeline.scan_state(now - timedelta(days=3), 80, s, now) == "refresh"
    assert pipeline.scan_state(now - timedelta(days=45), 80, s, now) == "new"
    assert pipeline.scan_state(now - timedelta(hours=2), 0, s, now) == "new"  # scanned but nothing stored


def test_refresh_scans_only_the_newest_posts(monkeypatch):
    from middleman.ingest import instagram
    from middleman.ingest.apify import ScrapedPost

    init_db()
    acc = pipeline.add_account("instagram", "b")
    limits = []

    def fake_scrape(handle, limit=None):
        limits.append(limit)
        return [ScrapedPost("instagram", "p1", handle, "https://i/p1", views=10, comments_sample=[{"text": "hi"}])]

    monkeypatch.setattr(instagram, "scrape_profile", fake_scrape)
    assert pipeline.ingest_account(acc.id) == 1
    assert pipeline.ingest_account(acc.id) == 0  # reused
    with session() as s:
        a = s.get(Account, acc.id)
        a.last_scraped_at = utcnow() - timedelta(days=2)
        s.commit()
    monkeypatch.setattr(instagram, "scrape_profile", lambda handle, limit=None: limits.append(limit) or [
        ScrapedPost("instagram", "p1", handle, "https://i/p1", views=50)])
    pipeline.ingest_account(acc.id)
    assert limits == [100, 30]
    with session() as s:
        p = s.exec(select(Post)).one()
        assert p.views == 50 and p.comments_sample == [{"text": "hi"}]  # a refresh without comments keeps the old ones
    plan = pipeline.scan_plan(pipeline.list_accounts())
    assert plan == [{"handle": "b", "platform": "instagram", "scan": "reuse", "analyzed": 0}]


def test_comments_are_bought_only_for_top_picks_without_any(monkeypatch):
    from middleman.ingest import instagram, tiktok

    init_db()
    acc = pipeline.add_account("tiktok", "c")
    ids = []
    for i in range(7):
        ids.append(_add(acc.id, f"v{i}", "outlier", 5 + i, 1.0, 1 + i, platform="tiktok", comments=10,
                        analysis_status="done"))
    no_comments = _add(acc.id, "quiet", "outlier", 20, 1.0, 50, platform="tiktok", comments=0, analysis_status="done")
    normal = _add(acc.id, "n", "normal", 1, 1.0, 0, platform="tiktok", comments=10, analysis_status="done")
    ig = _add(acc.id, "ig", "outlier", 30, 1.0, 60, comments=10, analysis_status="done")
    with session() as s:
        for pid in [*ids, no_comments, normal, ig]:
            s.add(PostAnalysis(post_id=pid, top_comments=[{"text": "from scraping"}] if pid == ids[6] else []))
        s.commit()
    asked = []
    monkeypatch.setattr(tiktok, "scrape_comments", lambda urls, n: asked.extend(urls) or {})
    monkeypatch.setattr(instagram, "scrape_comments", lambda urls, n: asked.extend(urls) or {})
    pipeline.fetch_comments([*ids, no_comments, normal, ig])
    # v6 already has comments, "quiet" has none to fetch, "n" is not a winner, Instagram comments come with
    # the listing (paid ones are opt-in); of the rest only the best comments_top_n (5) are fetched
    assert asked == [f"https://i/v{i}" for i in (5, 4, 3, 2, 1)]


def test_video_links_are_fetched_for_picked_videos_only(monkeypatch):
    from middleman.ingest import instagram, tiktok

    init_db()
    acc = pipeline.add_account("instagram", "d")
    stale = utcnow() - timedelta(days=3)
    old_reel = _add(acc.id, "old", "outlier", 5, 1.0, 2, scraped_at=stale, video_url="https://cdn/expired")
    new_reel = _add(acc.id, "new", "outlier", 4, 1.0, 1, video_url="https://cdn/fresh")
    done_reel = _add(acc.id, "done", "outlier", 6, 1.0, 3, scraped_at=stale, analysis_status="done")
    tt = _add(acc.id, "t1", "normal", 1, 1.0, 0, platform="tiktok", video_url="https://tiktokcdn/x")
    asked = {}
    monkeypatch.setattr(instagram, "fetch_video_links",
                        lambda urls: asked.setdefault("instagram", urls) and {"old": "https://cdn/renewed"})
    monkeypatch.setattr(tiktok, "fetch_video_files",
                        lambda urls: asked.setdefault("tiktok", urls) and {"t1": "https://api.apify.com/t1.mp4"})
    assert pipeline.fetch_video_files([old_reel, new_reel, done_reel, tt]) == 2
    assert asked == {"instagram": ["https://i/old"], "tiktok": ["https://i/t1"]}
    with session() as s:
        assert s.get(Post, old_reel).video_url == "https://cdn/renewed"
        assert s.get(Post, new_reel).video_url == "https://cdn/fresh"  # seen today: link still valid
        assert s.get(Post, tt).video_url == "https://api.apify.com/t1.mp4"
