from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from middleman import costs, llm
from middleman.config import apply_overrides, get_settings, load_file_settings
from middleman.db import init_db, set_runtime_override


class Out(BaseModel):
    answer: str


class FakeClient:
    def __init__(self, stop_reason="end_turn", parsed=Out(answer="ok")):
        self.kwargs = None
        self._resp = SimpleNamespace(
            usage=SimpleNamespace(input_tokens=1_000_000, output_tokens=100_000),
            stop_reason=stop_reason,
            parsed_output=parsed,
            stop_details={"category": "cyber"} if stop_reason == "refusal" else None,
        )
        self.beta = SimpleNamespace(messages=SimpleNamespace(parse=self._parse))

    def _parse(self, **kwargs):
        self.kwargs = kwargs
        return self._resp


def test_structured_sends_fallbacks_effort_and_records_cost():
    init_db()
    client = FakeClient()
    out = llm.structured(system="s", content="hi", output_model=Out, effort="low", purpose="t", client=client)
    assert out.answer == "ok"
    k = client.kwargs
    assert k["model"] == "claude-sonnet-5-5"
    assert k["fallbacks"] == "default" and k["betas"] == [llm.FALLBACK_BETA]
    assert k["output_config"] == {"effort": "low"} and k["output_format"] is Out
    assert costs.breakdown(1)["anthropic"] == pytest.approx(2.0 + 1.0)  # 1M in @ $2 + 0.1M out @ $10


def test_haiku_gets_no_fallbacks_and_its_own_price():
    init_db()
    client = FakeClient()
    llm.structured(system="s", content="hi", output_model=Out, effort="low", model="claude-haiku-5-5", client=client)
    k = client.kwargs
    assert k["model"] == "claude-haiku-5-5"
    assert "fallbacks" not in k and "betas" not in k  # Haiku has no server-side fallback (a list is a 400)
    assert costs.breakdown(1)["anthropic"] == pytest.approx(0.10 + 0.05)  # 1M in @ $0.10 + 0.1M out @ $0.50


def test_vision_uses_its_own_model(monkeypatch, tmp_path):
    from middleman.analyze import vision

    init_db()
    seen = {}
    monkeypatch.setattr(vision, "grab_frames", lambda path, times: [(0.0, b"jpeg")])
    monkeypatch.setattr(llm, "structured", lambda **kw: seen.update(kw) or "labels")
    (tmp_path / "settings.yaml").write_text("x")
    assert vision.label_video("v.mp4", duration=5, transcript="", caption="", summary={}) == "labels"
    assert seen["model"] == get_settings().llm.vision_model


def test_unknown_model_falls_back_to_configured_price():
    s = load_file_settings()
    assert s.llm.prices("claude-sonnet-5-5") == (2.0, 10.0)
    assert s.llm.prices("some-future-model") == (s.llm.price_input_per_mtok, s.llm.price_output_per_mtok)


def test_structured_raises_on_refusal_and_truncation():
    init_db()
    with pytest.raises(llm.LLMError, match="declined"):
        llm.structured(system="s", content="x", output_model=Out, client=FakeClient("refusal"))
    with pytest.raises(llm.LLMError, match="output tokens"):
        llm.structured(system="s", content="x", output_model=Out, client=FakeClient("max_tokens"))


def test_budget_check():
    init_db()
    costs.record("apify", 4.0)
    costs.check_budget(5.9, 10)
    with pytest.raises(costs.BudgetExceeded, match="daily budget"):
        costs.check_budget(6.1, 10)


def test_runtime_overrides_win_over_yaml():
    init_db()
    assert get_settings().generation.video_provider == "higgsfield"
    set_runtime_override("generation.video_provider", "fal")
    set_runtime_override("generation.daily_budget_usd", 25)
    s = get_settings()
    assert s.generation.video_provider == "fal" and s.generation.daily_budget_usd == 25.0
    with pytest.raises(KeyError):
        set_runtime_override("llm.model", "x")
    with pytest.raises(ValueError):
        apply_overrides(load_file_settings(), {"generation.video_provider": "nope"})
