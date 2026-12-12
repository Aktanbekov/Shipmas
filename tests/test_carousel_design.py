"""Carousels built like the winners (private/carousel-design-study.md): real photos where they fit, countdown
numbers, teasers, the product as the next item and a word to comment; and the 📸 Real photos screen that collects
the photos."""

import asyncio
import io
from types import SimpleNamespace

import pytest
from PIL import Image

from middleman import llm, photos, pipeline
from middleman import projects as prj
from middleman.config import Brand, get_settings
from middleman.db import init_db
from middleman.deliver import bot
from middleman.deliver import keyboards as kb
from middleman.generate import carousel as car

RED, GREEN, BLUE = (220, 30, 30), (30, 200, 60), (30, 60, 220)


def _jpeg(color) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (800, 600), color).save(buf, "JPEG")
    return buf.getvalue()


def _script(**kw) -> car.CarouselScript:
    base = dict(title="t", question="q", angle="ranking", numbering="down", cover_title="8 худших моментов",
                cover_subtitle="Узнаешь себя?", cover_visual_prompt="airport", cta_heading="Сделаем за вас",
                cta_body="Напишите «+» в комментариях, и мы ответим в личных сообщениях", comment_keyword="+",
                caption="c", hashtags=["учеба"],
                slides=[car.Slide(heading=f"Момент {i}", body="Коротко.\nЧестно.", teaser="дальше хуже" if i < 4 else "",
                                  visual_prompt="desk") for i in range(5)])
    return car.CarouselScript(**(base | kw))


def _near(px, color) -> bool:
    return all(abs(a - b) < 40 for a, b in zip(px, color, strict=False))


def test_photos_keep_their_captions_albums_share_one():
    init_db()
    pid = prj.active_project_id()
    a = photos.add(pid, _jpeg(RED), "", album="g1")  # Telegram may deliver the captioned photo second
    b = photos.add(pid, _jpeg(GREEN), "  our   team at the office ", album="g1")
    c = photos.add(pid, _jpeg(BLUE), "")
    assert (a["n"], b["n"], c["n"]) == (1, 2, 3)
    assert [p["note"] for p in photos.list_photos(pid)] == ["our team at the office"] * 2 + [""]
    assert [p["n"] for p in photos.described(pid)] == [1, 2]  # photo 3 has no description: never used
    assert photos.describe_last(pid, "the product screen")["n"] == 3
    assert photos.describe_last(pid, "more") is None
    with pytest.raises(ValueError):
        photos.add(pid, b"not a picture", "x")
    assert photos.clear(pid) == 3 and photos.list_photos(pid) == []


def test_real_photos_replace_ai_pictures_where_the_writer_put_them(monkeypatch):
    init_db()
    pid = prj.active_project_id()
    photos.add(pid, _jpeg(RED), "our team")  # 1
    photos.add(pid, _jpeg(BLUE), "acceptance letter from a university in Italy")  # 2
    photos.add(pid, _jpeg(GREEN), "")  # 3: no description
    photos.add(pid, _jpeg(GREEN), "the app on a phone")  # 4
    draft = _script(cover_photo=1, cta_photo=4, cta_is_item=True)
    draft.slides[0].photo = 2
    draft.slides[1].photo = 3  # not offered (no description): an AI picture instead
    draft.slides[2].photo = 1  # used twice: an AI picture instead
    draft.slides[3].photo = 99  # made up
    asked = []
    monkeypatch.setattr(llm, "structured", lambda **k: asked.append(k["content"]) or draft.model_copy(deep=True))
    monkeypatch.setattr(pipeline, "sort_competitor_terms", lambda *a, **k: 0)
    monkeypatch.setattr(pipeline, "project_competitor_terms", lambda pid=None: [])
    ai = []
    real_make = car.make_pictures
    monkeypatch.setattr(car, "make_pictures", lambda prompts, *a, **k: ai.append(len(prompts)) or real_make(prompts, *a, **k))
    drawn = []
    real_render = car.render
    monkeypatch.setattr(car, "render", lambda c, *a, **k: drawn.append(c) or real_render(c, *a, **k))

    gen = pipeline.make_carousel(idea_text="Title: worst moments", voice_key="ru_m", dry_run=True)

    assert '"real_photos"' in asked[0] and "acceptance letter" in asked[0] and '"n": 3' not in asked[0]
    c = drawn[0]
    assert (c.cover_photo, [s.photo for s in c.slides], c.cta_photo) == (1, [2, 0, 0, 0, 0], 4)
    assert c.cta_is_item is False  # a countdown: the product isn't "item 6"
    assert gen.script["cover_photo"] == 1 and gen.script["comment_keyword"] == "+"
    assert ai == [4]  # cover + 5 slides, minus the 2 real photos
    slides = [Image.open(p) for p in gen.script["slides"]]
    assert len(slides) == 7 and all(im.size == (1080, 1350) for im in slides)
    assert _near(slides[0].getpixel((540, 100)), RED)  # the cover is the team photo
    assert _near(slides[1].getpixel((540, 100)), BLUE)  # slide 1 is the letter
    assert _near(slides[-1].getpixel((540, 100)), GREEN)  # the last slide shows the app


def test_slides_draw_countdowns_teasers_and_the_keyword(tmp_path):
    s = get_settings()
    brand = Brand(name="Alto", own_handles=["alto.kg"])
    accent = car._rgb(s.carousel.accent)
    for numbering, item in (("down", False), ("up", True), ("none", False)):
        out = car.render(_script(numbering=numbering, cta_is_item=item), [None] * 6, tmp_path / numbering,
                         brand=brand, settings=s)
        assert len(out) == 7
        last = Image.open(out[-1]).convert("RGB")
        w, h = last.size
        # the keyword bubble: a block of the accent colour in the lower part of the last slide
        assert sum(_near(last.getpixel((x, y)), accent) for x in range(70, 300, 10) for y in range(h // 2, h - 150, 10)) > 20
    # the countdown starts at the number of items; a teaser replaces the plain arrow
    first = Image.open(tmp_path / "down" / "slide_02.jpg").convert("RGB")
    assert _near(first.getpixel((80, 100)), accent)  # the number badge
    with pytest.raises(Exception):
        car.CarouselScript.model_validate(_script().model_dump() | {"numbering": "sideways"})


def test_real_photos_screen_saves_photos_sent_while_it_is_open():
    init_db()
    pid = prj.active_project_id()
    assert f"b:photos:{pid}" in [b.callback_data for row in kb.brand(pid, can_remove=False).inline_keyboard for b in row]

    sent = []

    class FakeBot:
        async def send_message(self, chat_id, text, **kw):
            sent.append(text)
            return SimpleNamespace(message_id=len(sent))

        async def edit_message_text(self, text, chat_id, message_id, **kw):
            sent[message_id - 1] = text

        async def get_file(self, file_id):
            return SimpleNamespace(download_as_bytearray=_download(file_id))

    def _download(file_id):
        async def go():
            return bytearray(_jpeg(RED))
        return go

    fake = FakeBot()
    context = SimpleNamespace(bot=fake, chat_data={})
    asyncio.run(bot.screen_photos(context, 1, pid))
    assert context.chat_data["awaiting"] == ("photos", pid) and "Real photos" in sent[-1]

    def photo_msg(caption, album=None):
        msg = SimpleNamespace(photo=[SimpleNamespace(file_id="f")], document=None, caption=caption,
                              media_group_id=album, message_id=1)
        return SimpleNamespace(message=msg, effective_chat=SimpleNamespace(id=1), get_bot=lambda: fake)

    handler = bot.on_picture.__wrapped__  # past the allowed-chats check
    asyncio.run(handler(photo_msg("our team"), context))
    asyncio.run(handler(photo_msg("acceptance letters", album="a1"), context))
    asyncio.run(handler(photo_msg(None, album="a1"), context))
    assert [p["note"] for p in photos.list_photos(pid)] == ["our team", "acceptance letters", "acceptance letters"]
    assert "Photo 1 saved: our team" in sent[1] and "Album: 2 photos saved: acceptance letters" in sent[2]
    assert len(sent) == 3  # the album got one reply, updated


def test_a_heading_does_not_repeat_the_badge_number():
    assert car._drop_number("Шаг 1. Назовите бюджет", "1") == "Назовите бюджет"
    assert car._drop_number("Step 4: Book a call", "4") == "Book a call"
    assert car._drop_number("Выберите 2–3 страны", "2") == "Выберите 2–3 страны"  # a range, not a number
    assert car._drop_number("1. Pick", "2") == "1. Pick"  # another number: left alone
