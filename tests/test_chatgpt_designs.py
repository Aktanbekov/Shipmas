"""ChatGPT makes the pictures: autopilot posts wait for them, and carousels are whole slides designed in ChatGPT
from the bot's prompts, then fitted to Instagram's 4:5."""

import io
from datetime import timedelta

import pytest
from PIL import Image

from middleman import autopilot, ideas, llm, photos, pipeline
from middleman import projects as prj
from middleman.config import Brand, get_settings
from middleman.db import init_db, session, set_runtime_override
from middleman.deliver import keyboards as kb
from middleman.deliver import messages as m
from middleman.generate import carousel as car
from middleman.models import Generation, Idea, utcnow


def _png(size: tuple[int, int], color=(200, 40, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def _script(**kw) -> car.CarouselScript:
    base = dict(title="t", question="q", angle="ranking", numbering="down", cover_title="5 сөз, ачуу кылган",
                cover_subtitle="Ата-энелер үчүн", cover_visual_prompt="a worried young woman, about 19, at home",
                cta_heading="Биз жардам беребиз", cta_body="«+» деп жазыңыз, биз жазабыз", comment_keyword="+",
                caption="c", hashtags=["окуу"],
                slides=[car.Slide(heading=f"Сөз {i}", body="Кыска.\nЧынчыл.", teaser="андан да жаманы" if i < 2 else "",
                                  visual_prompt="a desk with papers") for i in range(4)])
    return car.CarouselScript(**(base | kw))


def _stub_writer(monkeypatch, draft: car.CarouselScript) -> list[str]:
    asked: list[str] = []
    monkeypatch.setattr(llm, "structured", lambda **k: asked.append(k["content"]) or draft.model_copy(deep=True))
    monkeypatch.setattr(pipeline, "sort_competitor_terms", lambda *a, **k: 0)
    monkeypatch.setattr(pipeline, "project_competitor_terms", lambda pid=None: [])
    return asked


def test_prompts_design_whole_slides_with_the_exact_text():
    s = get_settings()
    brand = Brand(name="Alto Consulting", one_liner="study abroad consulting in Bishkek", own_handles=["alto.kg"],
                  language="ky")
    c = _script()
    prompts = car.design_prompts(c, brand, s, look="3D animated movie still", people="Kyrgyz, adults",
                                 photo_slides={2})
    assert len(prompts) == 6  # cover + 4 slides + call to action
    cover, first, second, last = prompts[0], prompts[1], prompts[2], prompts[-1]
    assert "slide 1 of 6, the cover" in cover and "«5 сөз, ачуу кылган»" in cover and "«Ата-энелер үчүн»" in cover
    assert "Kyrgyz" in cover and "Ө Ү Ң" in cover and "letter for letter" in cover
    assert '"@alto.kg"' in cover and '"1/6"' in cover and "4:5" in cover and "top and bottom 10%" in cover
    assert s.carousel.background in cover and s.carousel.accent in cover and "3D animated movie still" in cover
    assert "number in a circle: 4" in first and "«Сөз 0»" in first and "«андан да жаманы»" in first  # a countdown
    assert '"2/6"' in first and "a desk with papers" in first
    assert "photo I attached" in second and "a desk with papers" not in second  # a real photo on slide 3
    assert "«+»" in last and "comment-bubble" in last and '"6/6"' in last


def test_short_text_is_asked_for_when_chatgpt_draws_it(monkeypatch):
    init_db()
    asked = _stub_writer(monkeypatch, _script())
    car.write("idea", Brand(), {}, terms=[], generation_id=None, settings=get_settings(), short_text=True)
    car.write("idea", Brand(), {}, terms=[], generation_id=None, settings=get_settings())
    assert "text_limits" in asked[0] and "text_limits" not in asked[1]


def test_carousel_waits_for_chatgpt_slides_then_fits_them(monkeypatch):
    init_db()
    pid = prj.active_project_id()
    photos.add(pid, _png((800, 600), (30, 60, 220)), "our team in the office")
    draft = _script(cta_photo=1)
    asked = _stub_writer(monkeypatch, draft)

    with pytest.raises(pipeline.PicturesNeeded) as e:
        pipeline.make_carousel(idea_text="Title: words", voice_key="ky", dry_run=False)
    gen_id = e.value.gen_ids[0]
    gen = pipeline.get_generation(gen_id)
    assert (gen.status, gen.stage, gen.kind) == ("draft", "pictures", "carousel")
    assert "text_limits" in asked[0]
    prompts = pipeline.picture_prompts(gen_id)
    assert len(prompts) == pipeline.n_pictures(gen) == 6
    attach = pipeline.picture_attachments(gen_id)
    assert attach[:5] == [[]] * 5 and len(attach[5]) == 1  # the team photo goes with the last slide
    assert "Make these 6 slides in ChatGPT" in m.pictures_intro(gen, 6) and "Attach it" in m.pictures_intro(gen, 6)
    assert m.picture_prompt(2, prompts[1], "Slide").startswith("<b>Slide 2</b>")

    # ChatGPT's 2:3 slides, one sent with its slide number, and a square one last
    for k in range(4):
        pipeline.save_picture(gen_id, _png((1024, 1536)), message_id=100 + k)
    with pytest.raises(pipeline.PicturesNeeded):
        pipeline.produce(gen_id)
    pipeline.save_picture(gen_id, _png((1024, 1536), (250, 250, 0)), message_id=201, scene=2)
    got = pipeline.save_picture(gen_id, _png((1024, 1024), (10, 200, 10)), message_id=202)
    assert None not in got
    with pytest.raises(ValueError, match="no slide 9"):
        pipeline.save_picture(gen_id, _png((10, 10)), message_id=202, scene=9)

    done = pipeline.produce(gen_id)
    assert done.status == "ready" and done.cover_path == done.script["slides"][0]
    slides = [Image.open(p) for p in done.script["slides"]]
    assert len(slides) == 6 and all(im.size == (1080, 1350) for im in slides)
    assert min(slides[1].getpixel((540, 675))[:2]) > 230  # slide 2 is the one sent with its number
    assert slides[5].getpixel((540, 20))[1] > 150 and slides[5].getpixel((20, 675))[1] > 150  # padded, not cropped
    assert done.script["slide_texts"][0]["heading"] == "Сөз 0"


def test_giving_up_on_chatgpt_draws_the_carousel_instead(monkeypatch):
    init_db()
    _stub_writer(monkeypatch, _script())
    with pytest.raises(pipeline.PicturesNeeded) as e:
        pipeline.make_carousel(idea_text="x", voice_key="ru_m", dry_run=False)
    gen_id = e.value.gen_ids[0]
    pipeline._update(gen_id, provider="stub")  # placeholder pictures for the test
    done = pipeline.produce(gen_id, picture_source="ai")
    assert done.status == "ready" and len(done.script["slides"]) == 6
    assert Image.open(done.script["slides"][0]).size == (1080, 1350)


def test_drawn_design_still_works_without_waiting(monkeypatch):
    init_db()
    _stub_writer(monkeypatch, _script())
    set_runtime_override("generation.video_provider", "stub")
    gen = pipeline.make_carousel(idea_text="x", voice_key="ru_m", design="drawn")
    assert gen.status == "ready" and len(gen.script["slides"]) == 6


def _plan(pid: int) -> None:
    with session() as s:
        s.add_all([Idea(project_id=pid, title=f"Idea {i}", question=f"Question {i} about topic {i * 7}",
                        score=0.9 - i * 0.1, demand=0.5, fit=0.8) for i in range(2)])
        s.commit()
    autopilot.plan_week(pid)


def test_autopilot_posts_wait_for_chatgpt_pictures_with_carousels(monkeypatch):
    init_db()
    pid = prj.active_project_id()
    _plan(pid)
    designs = []

    def fake_generate(**k):
        with session() as s:
            g = Generation(project_id=pid, mode="planned", status="draft", voice_key=k["voice_key"],
                           script={"title": "x", "scenes": [{}, {}]})
            s.add(g)
            s.commit()
            s.refresh(g)
            return g

    def fake_produce(gen_id, **k):
        assert k["picture_source"] == "chatgpt"
        pipeline._update(gen_id, status="draft", stage="pictures")
        raise pipeline.PicturesNeeded([gen_id])

    def fake_carousel(**k):
        designs.append(k["design"])
        with session() as s:
            g = Generation(project_id=pid, kind="carousel", mode="carousel", status="draft", stage="pictures",
                           script={"design_prompts": ["a", "b"]})
            s.add(g)
            s.commit()
            s.refresh(g)
        raise pipeline.PicturesNeeded([g.id])

    monkeypatch.setattr(pipeline, "generate_video", fake_generate)
    monkeypatch.setattr(pipeline, "produce", fake_produce)
    monkeypatch.setattr(pipeline, "make_carousel", fake_carousel)
    monkeypatch.setattr(autopilot, "estimate_usd", lambda kind, s, dry=False: 0.0)

    made = autopilot.make_videos(pid)
    assert len(made) == 6 and all(g.stage == "pictures" for g in made) and designs == ["chatgpt", "chatgpt"]
    assert {s.status for s in autopilot.open_slots(pid)} == {"pictures"}
    assert autopilot.to_make(pid, get_settings()) == []  # not made twice
    waiting = autopilot.waiting_for_pictures(pid)
    assert len(waiting) == 6
    rows = autopilot.plan_rows(pid)
    assert "6 waiting for your ChatGPT pictures" in m.pack_text(rows)
    assert "🎨" in m.autopilot_text(s=get_settings(), project="p", rows=rows, n_ideas=0, n_series=0, next_run=None,
                                   spent_week=0)

    # the pictures of the first post arrived and it was made: it joins the plan for review
    pipeline._update(waiting[0], status="ready", stage="done", provider="higgsfield")
    slot = autopilot.finished(pipeline.get_generation(waiting[0]))
    assert slot is not None and slot.status == "ready"
    assert ideas.get_idea(slot.idea_id).status == "made"

    # a post whose pictures never came is dropped at its posting time
    later = utcnow() + timedelta(days=30)
    assert autopilot.expire_missed(pid, now=later) == 5


def test_autopilot_pictures_toggle():
    init_db()
    s = get_settings()
    assert s.autopilot.picture_source == "chatgpt" and s.carousel.design == "chatgpt"
    assert "ap:pics" in str(kb.autopilot(True, 0, [], "chatgpt").inline_keyboard)
    assert "Pictures: AI" in str(kb.autopilot(True, 0, [], "ai").inline_keyboard)
    set_runtime_override("autopilot.picture_source", "ai")
    assert get_settings().autopilot.picture_source == "ai"
