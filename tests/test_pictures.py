"""Pictures made by the user in ChatGPT: prompts out, pictures in, providers animate them instead of generating."""

import json
from pathlib import Path

import httpx
import pytest
import respx
from PIL import Image

from middleman import pipeline
from middleman import projects as prj
from middleman.config import HiggsfieldSettings, Settings
from middleman.db import init_db, session, set_runtime_override
from middleman.deliver import keyboards as kb
from middleman.deliver import messages as m
from middleman.generate import script as scr
from middleman.generate import voice as vo
from middleman.generate.video.base import SceneRequest
from middleman.generate.video.higgsfield import HiggsfieldProvider
from middleman.models import Playbook
from tests.conftest import make_tone, needs_ffmpeg

BASE = "https://api.higgsfield.ai"


def _jpeg(color: str = "red") -> bytes:
    import io

    buf = io.BytesIO()
    Image.new("RGB", (64, 96), color).save(buf, "JPEG")
    return buf.getvalue()


def test_assign_pictures_by_number_then_in_sending_order(tmp_path):
    folder = tmp_path / "pictures"
    folder.mkdir()
    for name in ["msg_000000000012.jpg", "msg_000000000010.jpg", "scene_02.png", "msg_000000000011.jpg"]:
        (folder / name).write_bytes(b"x")
    got = pipeline.assign_pictures(folder, 4)
    # scene 2 was named; the loose ones fill scenes 1, 3, 4 in message order (10, 11, 12)
    assert [p.name if p else None for p in got] == [
        "msg_000000000010.jpg", "scene_02.png", "msg_000000000011.jpg", "msg_000000000012.jpg"]
    assert pipeline.assign_pictures(folder, 6)[4:] == [None, None]
    assert pipeline.assign_pictures(tmp_path / "missing", 2) == [None, None]


def _draft(monkeypatch) -> int:
    init_db()
    with session() as s:
        s.add(Playbook(project_id=prj.active_project_id(), version=1, content={"rules": []}, markdown="# pb"))
        s.commit()
    script = scr.VideoScript(
        title="T", hook_line="Hook.", cover_text="C", format_name="f", caption="c", hashtags=[], suggested_sound="",
        rules_applied=[], scenes=[scr.Scene(voiceover=f"Scene {i}.", visual_prompt=f"a desk number {i}",
                                            motion_prompt="push in", on_screen_text="") for i in range(3)])
    monkeypatch.setattr(scr, "write_script", lambda *a, **k: script)
    monkeypatch.setattr(scr, "fix_craft", lambda sc, *a, **k: sc)
    return pipeline.generate_video(review=True).id  # type: ignore[return-value]


def test_prompts_carry_the_look_and_people(monkeypatch):
    gen_id = _draft(monkeypatch)
    prompts = pipeline.picture_prompts(gen_id)
    assert len(prompts) == 3 and prompts[1].startswith("Create a tall vertical picture (portrait, 9:16).")
    assert "a desk number 1" in prompts[1] and "no text, no letters, no logos" in prompts[1]
    gen = pipeline.get_generation(gen_id)
    assert "Make these 3 pictures in ChatGPT" in m.pictures_intro(gen, 3)
    assert "<code>" in m.picture_prompt(1, prompts[0])
    assert [b.callback_data for row in kb.pictures(gen_id).inline_keyboard for b in row] == [
        f"pic:{gen_id}:ai", f"pic:{gen_id}:stop"]


def test_chatgpt_pictures_cost_nothing_in_the_estimate():
    s = Settings()
    ai = m.estimate_video_usd(s)
    s.generation.picture_source = "chatgpt"
    assert m.estimate_video_usd(s) == pytest.approx(ai - 5.5 * s.providers.higgsfield.image_usd)
    assert "ChatGPT" in m.settings_text(s, 0) and "Pictures: ChatGPT" in str(kb.settings(s).inline_keyboard)


@needs_ffmpeg
def test_video_waits_for_pictures_then_animates_them(monkeypatch):
    gen_id = _draft(monkeypatch)
    set_runtime_override("generation.picture_source", "chatgpt")
    voiced = []

    def fake_voice(texts, voice_id, out_path, generation_id=None, model_id=None):
        voiced.append(texts)
        make_tone(out_path, 3.0)
        words = [{"text": t, "start": 0.2 + k, "end": 0.6 + k, "scene": k} for k, t in enumerate(texts)]
        return vo.VoiceResult(str(out_path), 3.3, words, vo.scene_times(words, len(texts), 3.3))

    monkeypatch.setattr(vo, "synthesize", fake_voice)

    # A real provider with pictures missing: stop before anything is paid for.
    with pytest.raises(pipeline.PicturesNeeded) as e:
        pipeline.produce(gen_id, dry_run=False)
    assert e.value.gen_ids == [gen_id] and not voiced
    gen = pipeline.get_generation(gen_id)
    assert (gen.status, gen.stage) == ("draft", "pictures")

    # The user sends three pictures; the second one says it is for scene 3.
    pipeline.save_picture(gen_id, _jpeg("red"), message_id=100)
    pipeline.save_picture(gen_id, _jpeg("green"), message_id=101, scene=3)
    got = pipeline.save_picture(gen_id, _jpeg("blue"), message_id=102)
    assert [p.name for p in got] == ["msg_000000000100.jpg", "msg_000000000102.jpg", "scene_03.jpg"]
    with pytest.raises(ValueError, match="no scene 9"):
        pipeline.save_picture(gen_id, _jpeg(), message_id=103, scene=9)

    video = pipeline.produce(gen_id, dry_run=True)  # placeholder animation, but with the user's pictures
    assert video.status == "ready" and len(voiced) == 1
    assert [Path(c["image_path"]).name for c in video.scene_clips] == [p.name for p in got]


def test_run_collects_every_video_waiting_for_pictures(monkeypatch):
    calls = iter([pipeline.PicturesNeeded([4]), pipeline.PicturesNeeded([5])])

    def fake_generate(**k):
        raise next(calls)

    monkeypatch.setattr(pipeline, "generate_video", fake_generate)
    init_db()
    with pytest.raises(pipeline.PicturesNeeded) as e:
        pipeline.run(skip_analysis=True, count=2)
    assert e.value.gen_ids == [4, 5]


def test_higgsfield_uploads_the_users_picture_and_only_animates_it(tmp_path):
    init_db()
    picture = tmp_path / "in" / "msg_1.jpg"
    picture.parent.mkdir()
    picture.write_bytes(_jpeg())
    req = SceneRequest(0, "unused prompt", "slow push in", 5, key="mm-g1-s0", image_path=str(picture))
    vid_ep = "kling-video/v3.0/std/image-to-video"
    with respx.mock(assert_all_called=True) as router:
        ask = router.post(f"{BASE}/files/generate-upload-url").mock(return_value=httpx.Response(200, json={
            "upload_url": "https://storage.test/put-here", "public_url": "https://cdn.test/in/1.jpeg",
            "content_type": "image/jpeg",
            "upload_headers": {"Content-Type": "image/jpeg", "x-amz-tagging": "retention=temporary"}}))
        put = router.put("https://storage.test/put-here").mock(return_value=httpx.Response(200))
        vid = router.post(f"{BASE}/{vid_ep}").mock(return_value=httpx.Response(
            200, json={"status": "queued", "request_id": "v1", "status_url": f"{BASE}/requests/v1/status"}))
        router.get(f"{BASE}/requests/v1/status").mock(return_value=httpx.Response(
            200, json={"status": "completed", "request_id": "v1", "video": {"url": "https://cdn.test/v.mp4"}}))
        router.get("https://cdn.test/v.mp4").mock(return_value=httpx.Response(200, content=b"mp4"))
        res = HiggsfieldProvider(HiggsfieldSettings(poll_interval_s=0, timeout_s=5), "k:s").generate(req, tmp_path)

    assert json.loads(ask.calls.last.request.content) == {"content_type": "image/jpeg"}
    stored = put.calls.last.request
    assert stored.content == picture.read_bytes() and stored.headers["x-amz-tagging"] == "retention=temporary"
    assert "Authorization" not in stored.headers  # the API key never goes to the storage URL
    assert json.loads(vid.calls.last.request.content)["image_url"] == "https://cdn.test/in/1.jpeg"
    assert Path(res.image_path).read_bytes() == picture.read_bytes() and Path(res.clip_path).read_bytes() == b"mp4"


def test_bot_sends_prompts_collects_an_album_and_starts_the_video(monkeypatch):
    """A job that stops for pictures sends the ChatGPT prompts; photos (even arriving out of order) fill the
    scenes, and the last one starts the video."""
    import asyncio
    from types import SimpleNamespace

    from middleman.config import get_secrets
    from middleman.deliver import bot

    gen_id = _draft(monkeypatch)
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "1")
    get_secrets.cache_clear()
    bot.STATE.update(job=None, started=None, cancel=False, progress=None)

    class FakeBot:
        def __init__(self):
            self.sent = []

        async def send_message(self, chat_id, text, **kw):
            self.sent.append(text)
            return SimpleNamespace(text=text, edit_text=self._noop)

        async def _noop(self, *a, **k):
            return None

        async def get_file(self, file_id):
            async def download_as_bytearray():
                return bytearray(_jpeg())
            return SimpleNamespace(download_as_bytearray=download_as_bytearray)

    fake = FakeBot()
    chat_data = {1: {}}
    app = SimpleNamespace(create_task=asyncio.ensure_future, chat_data=chat_data)
    context = SimpleNamespace(bot=fake, application=app, chat_data=chat_data[1])
    started = []

    async def fake_produce(ctx, chat_id, gid, dry, picture_source=None):
        started.append((gid, dry, picture_source))
        return True

    monkeypatch.setattr(bot, "start_produce", fake_produce)

    def photo_update(message_id, caption=None):
        msg = SimpleNamespace(photo=[SimpleNamespace(file_id="small"), SimpleNamespace(file_id="big")],
                              document=None, caption=caption, message_id=message_id)
        return SimpleNamespace(effective_chat=SimpleNamespace(id=1), message=msg, get_bot=lambda: fake)

    async def go():
        def work(notify):
            raise pipeline.PicturesNeeded([gen_id])

        assert bot.start_job(context, 1, "Make", work, lambda r: None)
        for _ in range(100):
            if not bot.busy():
                break
            await asyncio.sleep(0.02)
        assert chat_data[1]["pictures_for"] == gen_id
        assert any("Make these 3 pictures in ChatGPT" in t for t in fake.sent)
        assert sum(t.startswith("<b>Scene ") for t in fake.sent) == 3
        # an album arrives out of order
        await asyncio.gather(bot.on_picture(photo_update(52), context), bot.on_picture(photo_update(50), context))
        assert not started and any("Got it (2/3)" in t or "Got it (1/3)" in t for t in fake.sent)
        await bot.on_picture(photo_update(51), context)

    asyncio.run(go())
    assert started == [(gen_id, None, None)]
    assert "pictures_for" not in chat_data[1] and chat_data[1]["picture_queue"] == []
    assert [p.name for p in pipeline.assign_pictures(pipeline.pictures_dir(pipeline.get_generation(gen_id)), 3)] == [
        "msg_000000000050.jpg", "msg_000000000051.jpg", "msg_000000000052.jpg"]
