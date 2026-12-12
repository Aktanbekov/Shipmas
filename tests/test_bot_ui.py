import asyncio
import time
from types import SimpleNamespace

import pytest

from middleman import pipeline
from middleman.config import Settings
from middleman.deliver import bot
from middleman.deliver import keyboards as kb
from middleman.deliver import messages as m


@pytest.mark.parametrize(
    "text,expected",
    [
        ("https://www.tiktok.com/@some.brand?lang=en", ("tiktok", "some.brand")),
        ("tiktok.com/@brand/video/7300000000000000000", ("tiktok", "brand")),
        ("https://www.instagram.com/brand_co/", ("instagram", "brand_co")),
        ("instagram.com/brand_co?igsh=abc", ("instagram", "brand_co")),
        ("@brand", (None, "brand")),
        ("brand", (None, "brand")),
        ("https://www.instagram.com/reel/Cxyz123/", None),
        ("https://example.com/brand", None),
        ("make me a video", None),
    ],
)
def test_parse_profile(text, expected):
    assert m.parse_profile(text) == expected


def test_menu_action_matches_buttons_and_typed_words():
    for row in m.MENU_ROWS:
        for label in row:
            assert m.menu_action(label) is not None, label
    assert m.menu_action("new video") == "video"
    assert m.menu_action("Status") == "status"
    assert m.menu_action("hello there") is None


def test_estimates_use_provider_prices():
    s = Settings()
    h = s.providers.higgsfield
    real = m.estimate_video_usd(s)
    assert real == pytest.approx(m.SCRIPT_VOICE_USD + 36 * h.video_usd_per_second + 5.5 * h.image_usd)
    assert m.estimate_video_usd(s, dry=True) == m.SCRIPT_VOICE_USD



def test_analysis_estimate_depends_on_what_is_already_scanned():
    s = Settings()
    new = [{"handle": h, "platform": "instagram", "scan": "new", "analyzed": 0} for h in ("a", "b", "c")]
    first = m.estimate_analysis_usd(new, s)
    assert 0.5 < first < 4  # three Instagram competitors from scratch, Sonnet labels
    reused = [dict(p, scan="reuse", analyzed=12) for p in new]
    playbook_only = m.estimate_analysis_usd(reused, s)
    assert m.estimate_analysis_usd(reused, s, playbook_current=True) == 0  # nothing new: playbook kept, no charge
    assert playbook_only < 0.5 and playbook_only < m.estimate_analysis_usd([dict(p, scan="refresh") for p in reused], s)
    tiktok = [dict(p, platform="tiktok") for p in new]
    assert m.estimate_analysis_usd(tiktok, s) > first  # file fetches + paid comments
    cheap = s.model_copy(deep=True)
    cheap.llm.vision_model = "claude-haiku-5-5"
    assert m.estimate_analysis_usd(new, cheap) < first


def test_analyze_confirm_text_mentions_reused_scans():
    s = Settings()
    plan = [{"handle": "a", "platform": "instagram", "scan": "reuse", "analyzed": 5},
            {"handle": "b", "platform": "tiktok", "scan": "new", "analyzed": 0}]
    text = m.analyze_confirm_text(plan, s, 0.0)
    assert "@a, @b" in text and "♻️" in text and "@a" in text.split("♻️")[1] and "@b" not in text.split("♻️")[1]


def test_analysis_report_shows_viral_and_hidden_gems():
    rep = [{"platform": "instagram", "handle": "x", "median_views": 1200, "tiers": {"outlier": 2, "resonant": 1},
            "top": [{"url": "https://i/1", "views": 9000, "kind": "viral", "outlier_score": 7.5, "engagement": 1.1,
                     "vision": {"hook_type": "question", "format": "talking_head"}},
                    {"url": "https://i/2", "views": 1300, "kind": "hidden gem", "outlier_score": 1.1, "engagement": 2.4}]}]
    text = m.analysis_report(rep)
    assert "Instagram @x" in text and "2 viral" in text and "1 hidden gems" in text
    assert "🔥 7.5× views" in text and "💎 2.4× engagement" in text and "question · talking_head" in text


def test_confirm_text_warns_over_budget():
    s = Settings()
    assert "⚠️" not in m.video_confirm_text(1, s, 0.0)
    assert "⚠️" in m.video_confirm_text(3, s, s.generation.daily_budget_usd - 1)


def test_home_text_next_step():
    s = Settings()
    assert "add competitors" in m.home_text(n_accounts=0, playbook=None, s=s, spent_today=0, job=None)
    assert m.BTN_ANALYZE in m.home_text(n_accounts=2, playbook=None, s=s, spent_today=0, job=None)
    book = SimpleNamespace(version=3, content={"rules": [1, 2]})
    assert "v3 (2 rules)" in m.home_text(n_accounts=2, playbook=book, s=s, spent_today=0, job=None)
    assert "Working on" in m.home_text(n_accounts=2, playbook=book, s=s, spent_today=0, job="x")


def _callback_data(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def test_keyboards_fit_telegram_callback_limit():
    s = Settings()
    accs = [SimpleNamespace(id=10_000 + i, platform="instagram", handle="x" * 30, median_views=None) for i in range(25)]
    markups = [
        kb.home(0, False, False), kb.home(2, True, True), kb.video_count(), kb.video_confirm(3, s),
        kb.analyze_pick(accs), kb.analyze_confirm("all"), kb.accounts(accs), kb.pick_platform(),
        kb.confirm_link("tiktok", "x" * 24), kb.settings(s), kb.status(True), kb.generation(99999),
        kb.reject_reasons(99999), kb.after_decision(99999, "👎 Rejected"),
    ]
    for mk in markups:
        for data in _callback_data(mk):
            assert data and len(data.encode()) <= 64, data


class FakeMessage:
    def __init__(self, text, markup):
        self.text, self.markup, self.edits = text, markup, []

    async def edit_text(self, text, **kw):
        self.text, self.markup = text, kw.get("reply_markup")
        self.edits.append(text)


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        msg = FakeMessage(text, kw.get("reply_markup"))
        self.sent.append(msg)
        return msg


async def _run_job(work, *, stop_after=None):
    fake_bot = FakeBot()
    context = SimpleNamespace(bot=fake_bot, application=SimpleNamespace(create_task=asyncio.ensure_future))
    done = []

    async def on_done(result):
        done.append(result)

    assert bot.start_job(context, 1, "Test job", work, on_done)
    assert bot.busy()
    assert not bot.start_job(context, 1, "Second", work, on_done)  # one job at a time
    if stop_after is not None:
        await asyncio.sleep(stop_after)
        bot.STATE["cancel"] = True
    for _ in range(200):
        if not bot.busy():
            break
        await asyncio.sleep(0.02)
    return fake_bot.sent[0], done


@pytest.fixture(autouse=True)
def _fast_progress(monkeypatch):
    monkeypatch.setattr(bot.Progress, "EDIT_EVERY_S", 0.01)
    bot.STATE.update(job=None, started=None, cancel=False, progress=None)
    from middleman.db import init_db

    init_db()


def test_job_progress_edits_one_message_and_finishes():
    def work(notify):
        notify("Writing script...")
        time.sleep(0.05)
        notify("Recording voiceover...")
        return "result"

    msg, done = asyncio.run(_run_job(work))
    assert done == ["result"]
    assert "Recording voiceover" in msg.text and "✅ Done" in msg.text
    assert msg.markup is None  # Stop button removed at the end
    assert not bot.busy()


def test_stop_button_cancels_at_next_step():
    calls = []

    def work(notify):
        notify("step 1")
        calls.append(1)
        time.sleep(0.3)
        notify("step 2")  # raises Cancelled here
        calls.append(2)
        return "never"

    msg, done = asyncio.run(_run_job(work, stop_after=0.1))
    assert calls == [1] and done == []
    assert "⏹ Stopped" in msg.text
    assert not bot.busy()


def test_make_notify_raises_when_cancelled():
    async def go():
        prog = bot.Progress(FakeBot(), 1, "t")
        notify = bot.make_notify(asyncio.get_running_loop(), prog)
        notify("ok")
        bot.STATE["cancel"] = True
        with pytest.raises(pipeline.Cancelled):
            notify("next")
        bot.STATE["cancel"] = False

    asyncio.run(go())
