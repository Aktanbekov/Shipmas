"""The UGC look's fixed cast (Arman and Aliya): who each scene names gets their character sheet as a reference."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx

from middleman import pipeline
from middleman import projects as prj
from middleman.config import HiggsfieldSettings, get_settings
from middleman.db import init_db, session
from middleman.generate import script as scr
from middleman.generate.video import higgsfield as hf_mod
from middleman.generate.video.base import SceneRequest
from middleman.generate.video.higgsfield import HiggsfieldProvider
from middleman.models import Generation

BASE = "https://api.higgsfield.ai"
QWEN = "alibaba/qwen-image-3/edit"


def _sheets(home: Path) -> dict[str, Path]:
    """The real sheets are not copied into the test home; small stand-ins at the configured paths."""
    out = {}
    for key in ("arman", "aliya"):
        p = home / "config" / "characters" / f"{key}.png"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(f"sheet-{key}".encode())
        out[key] = p
    return out


def test_each_scene_gets_only_the_sheets_of_the_people_it_names(home):
    sheets = _sheets(home)
    ugc = get_settings().generation.style("ugc")
    assert ugc.image_endpoint == QWEN and [c.name for c in ugc.cast] == ["Arman", "Aliya"]

    who, refs = pipeline.scene_people("ARMAN films a selfie in a cafe", "brand people", ugc)
    assert refs == [str(sheets["arman"])] and who.startswith("Arman is reference image 1:")
    assert "mole on his left cheek" in who and "Aliya" not in who

    # two people: cast order, and the k-th reference image is the k-th one named in the rules
    who, refs = pipeline.scene_people("Aliya and Arman at a kitchen table", "", ugc)
    assert refs == [str(sheets["arman"]), str(sheets["aliya"])]
    assert "Arman is reference image 1" in who and "Aliya is reference image 2" in who

    # nobody named (a close-up of a phone), or only a lookalike word: no sheets, no people added
    assert pipeline.scene_people("Close-up of a phone screen", "brand people", ugc) == ("", [])
    assert pipeline.scene_people("An Armani suit on a hanger", "", ugc) == ("", [])

    # a look without a cast keeps the brand's people rules
    assert pipeline.scene_people("Arman at a desk", "brand people", get_settings().generation.style("pixel")) == (
        "brand people", [])


def test_the_script_writer_is_told_the_cast_and_to_keep_names_out_of_the_words():
    brand = prj.get_brand(prj.active_project_id()).model_copy(
        update={"characters": "Kyrgyz students", "recurring_character": "a mascot"})
    seen = pipeline.brand_for_video(brand, None, "ugc")
    assert "The only people in this video are Arman and Aliya" in seen.characters
    assert "never say or write them in the voiceover" in seen.characters and seen.recurring_character is None
    other = pipeline.brand_for_video(brand, None, "pixel")
    assert other.characters == "Kyrgyz students" and other.recurring_character == "a mascot"


def test_higgsfield_sends_the_sheets_as_image_urls_and_uploads_each_once(home, monkeypatch):
    init_db()
    sheets = _sheets(home)
    monkeypatch.setattr(hf_mod, "_uploaded", {})
    hf = HiggsfieldProvider(HiggsfieldSettings(poll_interval_s=0, timeout_s=5), "k:s")
    req = SceneRequest(0, "Arman films a selfie", "push in", 5, image_endpoint=QWEN,
                       image_args={"aspect_ratio": "9:16", "resolution": "1k"},
                       reference_images=[str(sheets["arman"]), str(sheets["aliya"])])
    with respx.mock(assert_all_called=True) as router:
        est = router.post(f"{BASE}/estimate/{QWEN}").mock(return_value=httpx.Response(200, json={"usd": "0.04"}))
        router.post(f"{BASE}/estimate/kling-video/v3.0/std/image-to-video").mock(
            return_value=httpx.Response(200, json={"usd": "0.36"}))
        urls = iter(["https://cdn.test/arman.png", "https://cdn.test/aliya.png"])
        ask = router.post(f"{BASE}/files/generate-upload-url").mock(side_effect=lambda r: httpx.Response(
            200, json={"upload_url": "https://storage.test/put", "public_url": next(urls)}))
        router.put("https://storage.test/put").mock(return_value=httpx.Response(200))
        img = router.post(f"{BASE}/{QWEN}").mock(return_value=httpx.Response(
            200, json={"status": "completed", "request_id": "i1", "images": [{"url": "https://cdn.test/out.png"}]}))
        router.get("https://cdn.test/out.png").mock(return_value=httpx.Response(200, content=b"png"))

        assert hf.estimate(req) == pytest.approx(0.40) and ask.call_count == 0  # pricing a scene uploads nothing
        assert json.loads(est.calls.last.request.content)["image_urls"] == ["https://example.com/sheet.png"] * 2
        hf.picture("Arman and Aliya", home / "p1", image_endpoint=QWEN, image_args=dict(req.image_args),
                   reference_images=[sheets["arman"], sheets["aliya"]])
        hf.picture("Arman again", home / "p2", image_endpoint=QWEN, image_args=dict(req.image_args),
                   reference_images=[sheets["arman"]])

    assert ask.call_count == 2  # each sheet once; the second picture reuses Arman's URL
    sent = [json.loads(c.request.content) for c in img.calls]
    assert sent[0]["image_urls"] == ["https://cdn.test/arman.png", "https://cdn.test/aliya.png"]
    assert sent[1] == {"prompt": "Arman again", "aspect_ratio": "9:16", "resolution": "1k",
                       "image_urls": ["https://cdn.test/arman.png"]}


def test_chatgpt_prompts_name_the_cast_and_attach_their_sheets(home):
    init_db()
    sheets = _sheets(home)
    script = scr.VideoScript(
        title="T", hook_line="Hi.", cover_text="C", format_name="f", caption="c", hashtags=[], suggested_sound="",
        rules_applied=[], scenes=[
            scr.Scene(voiceover="One.", visual_prompt="Arman films a selfie", motion_prompt="m", on_screen_text=""),
            scr.Scene(voiceover="Two.", visual_prompt="Aliya laughs with Arman", motion_prompt="m", on_screen_text=""),
            scr.Scene(voiceover="Three.", visual_prompt="A laptop on a desk", motion_prompt="m", on_screen_text="")])
    with session() as s:
        gen = Generation(project_id=prj.active_project_id(), mode="new", status="draft", stage="pictures",
                         style_key="ugc", script=script.model_dump())
        s.add(gen)
        s.commit()
        gen_id = gen.id

    assert pipeline.picture_attachments(gen_id) == [[sheets["arman"]], [sheets["arman"], sheets["aliya"]], []]
    prompts = pipeline.picture_prompts(gen_id)
    assert "Arman is attached character sheet 1" in prompts[0]
    assert "Aliya is attached character sheet 2" in prompts[1] and "Any people shown" not in prompts[2]


def test_the_ugc_sample_in_onboarding_shows_the_cast(home, monkeypatch):
    from middleman.imessage import actions as act
    from middleman.imessage import onboarding as ob

    sheets = _sheets(home)
    got = {}

    class Pictures:
        name = "fakepics"

        def picture(self, prompt, out, **kw):
            got.update(kw, prompt=prompt)
            return out.with_suffix(".png"), 0.04

    monkeypatch.setattr(ob, "_provider", lambda: Pictures())
    monkeypatch.setattr(act, "brand_of", lambda chat: prj.get_brand(prj.active_project_id()))
    monkeypatch.setattr(ob.costs, "record", lambda *a, **k: None)
    chat = type("Chat", (), {"project_id": None})()
    ob._picture(chat, "A happy customer opening a parcel", "ugc", home / "look_01", "k")
    assert got["reference_images"] == [sheets["arman"], sheets["aliya"]] and got["image_endpoint"] == QWEN
    assert "Arman is reference image 1" in got["prompt"] and "Aliya is reference image 2" in got["prompt"]
