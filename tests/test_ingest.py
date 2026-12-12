from datetime import UTC, datetime

import pytest

from middleman.ingest import instagram, tiktok

TIKTOK_ITEM = {
    "id": "7534061113365859586",
    "text": "this changed everything #productivity #founder",
    "createTimeISO": "2025-08-02T18:45:03.000Z",
    "authorMeta": {"name": "someone", "fans": 51200},
    "musicMeta": {"musicName": "original sound", "musicAuthor": "someone", "musicOriginal": True, "musicId": "123"},
    "webVideoUrl": "https://www.tiktok.com/@someone/video/7534061113365859586",
    "videoMeta": {"duration": 16, "downloadAddr": "https://cdn/x.mp4", "coverUrl": "https://cdn/c.jpg"},
    "mediaUrls": ["https://api.apify.com/v2/key-value-stores/x/records/video.mp4"],
    "hashtags": [{"name": "productivity"}, {"name": "founder"}],
    "playCount": 55700, "diggCount": 5344, "shareCount": 701, "collectCount": 291, "commentCount": 24,
}

IG_ITEM = {
    "id": "3456", "shortCode": "Cabc123", "url": "https://www.instagram.com/reel/Cabc123/",
    "ownerUsername": "brand", "caption": "Watch till the end #ai #tools", "hashtags": ["ai", "tools"],
    "musicInfo": {"song_name": "Track", "artist_name": "Artist", "uses_original_audio": False, "audio_id": "99"},
    "timestamp": "2025-09-01T10:00:00.000Z", "likesCount": -1, "commentsCount": 12,
    "videoPlayCount": 120000, "videoViewCount": 80000, "videoDuration": 21.5,
    "videoUrl": "https://cdn/ig.mp4", "displayUrl": "https://cdn/ig.jpg",
    "latestComments": [
        {"text": "how much does it cost?", "ownerUsername": "fan1", "likesCount": 2},
        {"text": "sent you a DM", "ownerUsername": "brand", "likesCount": 9},  # the creator's own reply
        {"text": "need this", "ownerUsername": "fan2", "likesCount": 7},
        {"text": "", "ownerUsername": "fan3"},
    ],
}


def test_tiktok_normalize():
    p = tiktok.normalize(TIKTOK_ITEM)
    assert p.platform_post_id == "7534061113365859586" and p.handle == "someone"
    assert p.views == 55700 and p.shares == 701 and p.saves == 291 and p.comments == 24
    assert p.posted_at == datetime(2025, 8, 2, 18, 45, 3, tzinfo=UTC)
    assert p.video_url.startswith("https://api.apify.com")  # stored file preferred over CDN link
    assert p.hashtags == ["productivity", "founder"] and p.sound_original is True
    assert p.followers == 51200 and p.duration_s == 16
    assert tiktok.normalize({"text": "no id"}) is None


def test_instagram_normalize():
    p = instagram.normalize(IG_ITEM)
    assert p.views == 120000  # plays preferred over legacy views
    assert p.likes == -1  # hidden likes stay marked as hidden (not 0, which would look like a flop)
    assert p.comments_sample == [{"text": "need this", "likes": 7}, {"text": "how much does it cost?", "likes": 2}]
    assert p.sound_name == "Track - Artist" and p.sound_original is False and p.sound_id == "99"
    assert p.saves is None and p.duration_s == 21.5
    assert instagram._shortcode("https://www.instagram.com/reel/Cabc123/?x=1") == "Cabc123"


def test_tiktok_scrape_profile_filters_other_authors(monkeypatch):
    other = dict(TIKTOK_ITEM, id="2", authorMeta={"name": "someone_else"})
    captured = {}

    def fake_run(actor, run_input, **kw):
        captured.update(actor=actor, run_input=run_input)
        return [TIKTOK_ITEM, other]

    monkeypatch.setattr(tiktok, "run_actor", fake_run)
    posts = tiktok.scrape_profile("Someone")
    assert [p.platform_post_id for p in posts] == ["7534061113365859586"]
    assert captured["actor"] == "clockworks/tiktok-scraper"
    assert captured["run_input"]["profiles"] == ["Someone"]
    assert captured["run_input"]["shouldDownloadVideos"] is False  # files only for the videos picked for analysis
    assert captured["run_input"]["resultsPerPage"] == 100


def test_scrapers_take_a_post_limit(monkeypatch):
    seen = []
    monkeypatch.setattr(tiktok, "run_actor", lambda actor, run_input, **kw: seen.append(run_input) or [])
    monkeypatch.setattr(instagram, "run_actor", lambda actor, run_input, **kw: seen.append(run_input) or [])
    tiktok.scrape_profile("a", 30)
    instagram.scrape_profile("b", 30)
    assert seen[0]["resultsPerPage"] == 30 and seen[1]["resultsLimit"] == 30
    assert "includeSharesCount" not in seen[1]  # paid Apify plans only; off by default


def test_tiktok_fetch_video_files(monkeypatch):
    captured = {}

    def fake_run(actor, run_input, **kw):
        captured.update(run_input=run_input, max_items=kw.get("max_items"))
        return [TIKTOK_ITEM, {"id": "999", "mediaUrls": []}]

    monkeypatch.setattr(tiktok, "run_actor", fake_run)
    files = tiktok.fetch_video_files(["https://www.tiktok.com/@someone/video/7534061113365859586", "https://t/999"])
    assert files == {"7534061113365859586": TIKTOK_ITEM["mediaUrls"][0]}
    assert captured["run_input"]["shouldDownloadVideos"] is True and captured["max_items"] == 2
    assert tiktok.fetch_video_files([]) == {}


def test_run_actor_records_what_apify_charged(monkeypatch):
    from types import SimpleNamespace

    from middleman import costs
    from middleman.db import init_db
    from middleman.ingest import apify

    init_db()

    class FakeClient:
        def __init__(self, charged):
            self.charged = charged

        def actor(self, _):
            return SimpleNamespace(call=lambda **kw: SimpleNamespace(
                status="SUCCEEDED", default_dataset_id="d", usage_total_usd=self.charged, status_message=""))

        def dataset(self, _):
            return SimpleNamespace(iterate_items=lambda: iter([{"id": i} for i in range(100)]))

    monkeypatch.setattr(apify, "get_client", lambda: FakeClient(0.26))
    apify.run_actor("x/y", {}, max_items=100)
    assert costs.breakdown(1)["apify"] == pytest.approx(0.26)  # the reported charge, not 100 x estimate
    monkeypatch.setattr(apify, "get_client", lambda: FakeClient(None))
    apify.run_actor("x/y", {}, max_items=100)
    assert costs.breakdown(1)["apify"] == pytest.approx(0.26 + 100 * 0.003)  # nothing reported: estimate
