"""The general playbook: marketing rules for every project, in the writers' prompts and on the bot's Playbook screen."""

import asyncio
from types import SimpleNamespace

from middleman import ideas
from middleman import projects as prj
from middleman.db import init_db, session
from middleman.deliver import bot
from middleman.deliver import messages as m
from middleman.generate import carousel, marketing
from middleman.generate import script as scr
from middleman.models import Playbook


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((text, kw.get("reply_markup")))


def _buttons(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row] if markup else []


def test_the_general_playbook_is_universal_not_app_only():
    md = marketing.markdown()
    for heading in ("Every post", "Choosing what to post", "Reading the results", "Habits that compound"):
        assert heading in md
    # "views but no downloads" made general: the action is whatever the brand asks for
    diagnose = marketing.DIAGNOSE.lower()
    assert "views but no action" in diagnose
    for goal in ("downloads", "orders", "bookings", "sign-ups", "forms", "dms"):
        assert goal in diagnose, goal
    # the call to action says what, where and why, for any kind of next step
    assert all(w in marketing.POST for w in ("what:", "where and how:", "why:", "fill in the form", "book"))


def test_writers_get_the_parts_they_use():
    assert marketing.POST in scr.SYSTEM  # new video scripts
    assert marketing.POST in carousel.SYSTEM
    assert marketing.PLAN in ideas.SYSTEM
    # remakes and the user's own scripts keep their original's call to action: no general rules there
    assert marketing.POST not in scr.REMAKE_SYSTEM and marketing.POST not in scr.OWN_SYSTEM


def test_playbook_screen_offers_the_general_playbook():
    init_db()
    fake = FakeBot()
    context = SimpleNamespace(bot=fake)

    asyncio.run(bot.screen_playbook(context, 1))  # no niche playbook yet
    text, markup = fake.sent[-1]
    assert text == m.NO_PLAYBOOK and _buttons(markup)[0] == "m:general"

    with session() as s:
        s.add(Playbook(project_id=prj.active_project_id(), version=1, content={"rules": []}, markdown="# Niche rules"))
        s.commit()
    asyncio.run(bot.screen_playbook(context, 1))
    text, markup = fake.sent[-1]
    assert "Niche rules" in text and _buttons(markup)[0] == "m:general"

    fake.sent.clear()
    asyncio.run(bot.dispatch("general", context, 1))
    whole = "\n".join(t for t, _ in fake.sent)
    assert "General playbook" in whole and "Views but no action" in whole
    assert all(len(t) <= m.LIMIT for t, _ in fake.sent)
