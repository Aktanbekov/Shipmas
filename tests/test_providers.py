import httpx
import pytest
import respx

from middleman import costs
from middleman.config import FalSettings, HiggsfieldSettings
from middleman.db import init_db
from middleman.generate.video.base import ProviderError, SceneRequest, clip_seconds, generate_scenes
from middleman.generate.video.fal import FalProvider
from middleman.generate.video.higgsfield import HiggsfieldProvider
from middleman.generate.video.stub import StubProvider

BASE = "https://api.higgsfield.ai"
IMG = "higgsfield-ai/soul/v2/standard"
VID = "kling-video/v3.0/std/image-to-video"


def _hf(poll=0.0):
    cfg = HiggsfieldSettings(poll_interval_s=poll, timeout_s=5)
    return HiggsfieldProvider(cfg, "kid:ksecret")


def _mock_higgsfield(router, *, video_status="completed"):
    router.post(f"{BASE}/estimate/{IMG}").mock(return_value=httpx.Response(200, json={"usd": "0.05"}))
    router.post(f"{BASE}/estimate/{VID}").mock(return_value=httpx.Response(200, json={"usd": "0.42"}))
    router.post(f"{BASE}/{IMG}").mock(return_value=httpx.Response(
        200, json={"status": "queued", "request_id": "img1", "status_url": f"{BASE}/requests/img1/status"}))
    router.get(f"{BASE}/requests/img1/status").mock(side_effect=[
        httpx.Response(200, json={"status": "in_progress", "request_id": "img1"}),
        httpx.Response(200, json={"status": "completed", "request_id": "img1", "images": [{"url": "https://cdn.test/a.png"}]}),
    ])
    vid_route = router.post(f"{BASE}/{VID}").mock(return_value=httpx.Response(
        200, json={"status": "queued", "request_id": "vid1", "status_url": f"{BASE}/requests/vid1/status"}))
    payload = {"status": video_status, "request_id": "vid1"}
    if video_status == "completed":
        payload["video"] = {"url": "https://cdn.test/a.mp4"}
    router.get(f"{BASE}/requests/vid1/status").mock(return_value=httpx.Response(200, json=payload))
    router.get("https://cdn.test/a.png").mock(return_value=httpx.Response(200, content=b"png-bytes"))
    router.get("https://cdn.test/a.mp4").mock(return_value=httpx.Response(200, content=b"mp4-bytes"))
    return vid_route


def test_higgsfield_estimate_generate_and_cost_ledger(tmp_path):
    init_db()
    req = SceneRequest(0, "a founder at a desk", "slow push in", 5, key="mm-g1-s0")
    with respx.mock(assert_all_called=True) as router:
        vid_route = _mock_higgsfield(router)
        p = _hf()
        assert p.estimate(req) == pytest.approx(0.47)
        results = generate_scenes(p, [req], tmp_path, daily_budget_usd=10)

    body = vid_route.calls.last.request
    assert body.headers["Authorization"] == "Key kid:ksecret"
    assert body.headers["Idempotency-Key"].startswith("mm-g1-s0-vid-")  # + a hash of the request
    import json

    sent = json.loads(body.content)
    assert sent["image_url"] == "https://cdn.test/a.png" and sent["duration"] == 5 and sent["sound"] == "off"
    assert (tmp_path / "scene_00.mp4").read_bytes() == b"mp4-bytes"
    assert results[0].usd == pytest.approx(0.47)
    assert costs.breakdown(1) == {"higgsfield": 0.47}


def test_higgsfield_failure_status_raises(tmp_path):
    init_db()
    with respx.mock(assert_all_called=False) as router:
        _mock_higgsfield(router, video_status="nsfw")
        with pytest.raises(ProviderError, match="nsfw"):
            _hf().generate(SceneRequest(0, "x", "y", 5), tmp_path)


def test_higgsfield_timeout_cancels_request(tmp_path):
    with respx.mock(assert_all_called=False) as router:
        router.post(f"{BASE}/{IMG}").mock(return_value=httpx.Response(200, json={
            "status": "queued", "request_id": "r9",
            "status_url": f"{BASE}/requests/r9/status", "cancel_url": f"{BASE}/requests/r9/cancel"}))
        router.get(f"{BASE}/requests/r9/status").mock(return_value=httpx.Response(200, json={"status": "queued"}))
        cancel = router.post(f"{BASE}/requests/r9/cancel").mock(return_value=httpx.Response(202))
        p = HiggsfieldProvider(HiggsfieldSettings(poll_interval_s=0.01, timeout_s=0.05), "k:s")
        with pytest.raises(ProviderError, match="timed out.*canceled"):
            p.run(IMG, {"prompt": "x"}, "idem-1")
        assert cancel.called


def test_higgsfield_bad_key_is_explained(tmp_path):
    with respx.mock(assert_all_called=False) as router:
        router.post(f"{BASE}/{IMG}").mock(return_value=httpx.Response(401, json={"detail": "Invalid credentials"}))
        with pytest.raises(ProviderError, match="HF_API_KEY"):
            _hf().run(IMG, {"prompt": "x"}, "idem-2")


def test_higgsfield_key_from_env(monkeypatch):
    from middleman.config import Secrets

    assert Secrets(hf_api_key="  Key abc:def ").higgsfield_key() == "abc:def"
    assert Secrets(hf_api_key="abc:def").higgsfield_key() == "abc:def"
    assert Secrets(hf_api_key_id="abc", hf_api_key_secret="def").higgsfield_key() == "abc:def"
    assert Secrets(hf_api_key_secret="abc:def").higgsfield_key() is None


def test_budget_guard_blocks_before_any_generation(tmp_path):
    init_db()
    costs.record("anthropic", 9.9)
    with respx.mock(assert_all_called=False) as router:
        _mock_higgsfield(router)
        with pytest.raises(costs.BudgetExceeded):
            generate_scenes(_hf(), [SceneRequest(0, "x", "y", 5)], tmp_path, daily_budget_usd=10)
        assert not router.routes[2].called  # image submit never happened


class FakeFal:
    def __init__(self):
        self.calls = []

    def subscribe(self, endpoint, arguments, client_timeout=None):
        self.calls.append((endpoint, arguments))
        if "flux" in endpoint:
            return {"images": [{"url": "https://cdn.test/f.jpg"}]}
        return {"video": {"url": "https://cdn.test/f.mp4"}}


def test_fal_uses_configured_field_names(tmp_path):
    fake = FakeFal()
    p = FalProvider(FalSettings(), "key", client=fake)
    with respx.mock() as router:
        router.get("https://cdn.test/f.jpg").mock(return_value=httpx.Response(200, content=b"j"))
        router.get("https://cdn.test/f.mp4").mock(return_value=httpx.Response(200, content=b"v"))
        res = p.generate(SceneRequest(1, "img prompt", "motion", 6), tmp_path)
    video_args = fake.calls[1][1]
    assert video_args["start_image_url"] == "https://cdn.test/f.jpg"
    assert video_args["duration"] == "6" and video_args["generate_audio"] is False
    assert res.clip_path.endswith("scene_01.mp4")
    assert p.estimate(SceneRequest(0, "", "", 5)) == pytest.approx(0.025 + 5 * 0.084)


def test_clip_seconds_respects_provider_and_settings_limits():
    hf = _hf()
    assert clip_seconds(1.2, hf, 3, 10) == 3
    assert clip_seconds(4.1, hf, 3, 10) == 5
    assert clip_seconds(14, hf, 3, 10) == 10
    assert clip_seconds(1.2, StubProvider(), 1, 10) == 2


def test_higgsfield_uses_the_style_image_model():
    from middleman.config import HiggsfieldSettings
    from middleman.generate.video.base import SceneRequest
    from middleman.generate.video.higgsfield import HiggsfieldProvider

    hf = HiggsfieldProvider(HiggsfieldSettings(), "k")
    plain = SceneRequest(0, "a cat", "walks", 5)
    styled = SceneRequest(0, "a cat", "walks", 5, image_endpoint="z-image/turbo",
                          image_args={"aspect_ratio": "9:16", "resolution": "1k"})
    assert hf._image_endpoint(plain) == "higgsfield-ai/soul/v2/standard"
    assert hf._image_args(plain) == {"prompt": "a cat", "aspect_ratio": "9:16", "resolution": "1080p"}
    assert hf._image_endpoint(styled) == "z-image/turbo"
    assert hf._image_args(styled) == {"prompt": "a cat", "aspect_ratio": "9:16", "resolution": "1k"}



def test_idempotency_key_changes_with_the_request():
    """A retry with a changed prompt must not reuse the key (Higgsfield answers 422 for that)."""
    keys = []
    p = _hf()
    p._post = lambda path, body, key=None: keys.append(key) or {"status": "completed", "request_id": "r"}
    p.run("z-image/turbo", {"prompt": "a"}, "mm-g5-s0-img")
    p.run("z-image/turbo", {"prompt": "a"}, "mm-g5-s0-img")
    p.run("z-image/turbo", {"prompt": "b"}, "mm-g5-s0-img")
    assert keys[0] == keys[1] != keys[2] and all(k.startswith("mm-g5-s0-img-") for k in keys)


def test_a_falsely_flagged_picture_is_made_again_as_a_new_request(monkeypatch):
    """The nsfw check runs on the output and flags harmless pictures; the next try is a new request (new key),
    while the first try keeps its key so an earlier success is reused, not paid twice."""
    hf = _hf()
    keys = []

    def run(endpoint, args, key):
        keys.append(key)
        if len(keys) < 3:
            raise ProviderError(f"Higgsfield {endpoint} nsfw: Generation failed")
        return {"status": "completed"}

    monkeypatch.setattr(hf, "run", run)
    assert hf.run_unflagged(IMG, {}, "car7-0-img") == {"status": "completed"}
    assert keys == ["car7-0-img", "car7-0-img-r1", "car7-0-img-r2"]

    keys.clear()
    monkeypatch.setattr(hf, "run", lambda e, a, k: keys.append(k) or (_ for _ in ()).throw(
        ProviderError(f"Higgsfield {e} nsfw: Generation failed")))
    with pytest.raises(ProviderError):
        hf.run_unflagged(IMG, {}, "k")
    assert len(keys) == 3  # then it gives up

    keys.clear()
    monkeypatch.setattr(hf, "run", lambda e, a, k: keys.append(k) or (_ for _ in ()).throw(
        ProviderError(f"Higgsfield {e} failed: bad args")))
    with pytest.raises(ProviderError):
        hf.run_unflagged(IMG, {}, "k")
    assert len(keys) == 1  # other failures are not retried here
