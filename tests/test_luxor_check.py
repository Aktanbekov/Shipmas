"""Luxor script-check agent, offline: the mock runner, the output parser and the live adapter with a fake sandbox."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from middleman.powerups import checks, script_check
from middleman.powerups.script_check import LuxorRunner, MockRunner, check_script

GOOD = {
    "hook_line": "Aida lands in Seoul with zero Korean.",
    "question": "How does she study?",
    "scenes": [
        "Aida lands in Seoul with zero Korean. Her first class starts Monday.",
        "Here's the thing... her whole program is taught in English, like hundreds of others.",
        "The university gives her a free Korean course, three evenings a week, in year one.",
        "So the question isn't whether you speak Korean. It's whether you pick the right program.",
        "Text us the word KOREA and we'll send you the list of English programs.",
    ],
    "target_s": 25, "wpm": 150, "max_clip_s": 10,
}


def test_sample_fails_first_on_the_hook_and_is_explained() -> None:
    out = check_script(script_check.SAMPLE, MockRunner())
    assert out["simulated"] is True and out["label"].startswith("SIMULATED")
    assert [t["ok"] for t in out["tests"]] == [True, False, True, True, False]
    assert out["first_failure"]["name"] == "test_2_hook_is_short"
    assert out["explanation"].startswith("The first failing test is “Hook lands in 4 seconds”: the hook line is 21 words")
    assert out["run"]["sandbox_id"] is None


def test_a_good_script_passes() -> None:
    out = check_script(GOOD, MockRunner())
    assert all(t["ok"] for t in out["tests"]), out["tests"]
    assert out["explanation"] == "All checks pass: this script is ready for voice and video."


def test_changed_input_changes_the_first_failure() -> None:
    edited = copy.deepcopy(GOOD)
    edited["scenes"][0] = "Did you know Aida lands in Seoul with zero Korean? Her first class starts Monday."
    out = check_script(edited, MockRunner())
    assert out["first_failure"]["name"] == "test_3_scene1_starts_with_hook"
    edited["hook_line"] = "Did you know Aida lands in Seoul with zero Korean?"
    out = check_script(edited, MockRunner())
    assert out["first_failure"]["name"] == "test_5_no_filler_opener"
    assert "did you know" in out["first_failure"]["message"]


def test_bad_input_is_refused() -> None:
    with pytest.raises(script_check.InputError):
        check_script({**GOOD, "scenes": []}, MockRunner())
    with pytest.raises(script_check.InputError):
        check_script({**GOOD, "wpm": "fast"}, MockRunner())


def test_the_sandbox_files_really_run_and_match_the_mock(tmp_path: Path) -> None:
    """The exact files sent to Luxor, run with plain python in an isolated temp dir (our fixed code, sample data)."""
    for name, text in script_check.files_for(script_check.validate(script_check.SAMPLE)).items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    proc = subprocess.run([sys.executable, "-E", "-s", "-m", "unittest", "-v", "test_script"], check=False, cwd=tmp_path,
                          capture_output=True, text=True, timeout=60)
    real = script_check.parse(proc.stderr)
    assert proc.returncode == 1
    assert real == checks.run_all(script_check.validate(script_check.SAMPLE))


class FakeSandbox:
    def __init__(self, result: Any = None, exec_error: Exception | None = None) -> None:
        self.id = "sbx_test123"
        self.files: dict[str, str] = {}
        self.closed = False
        self.calls: list[tuple] = []
        self._result, self._exec_error = result, exec_error
        self.fs = SimpleNamespace(mkdir=lambda p: self.calls.append(("mkdir", p)),
                                  write_text=lambda p, t: self.files.__setitem__(p, t))

    def exec(self, *argv: str, cwd: str | None = None, timeout: float | None = None) -> Any:
        self.calls.append(("exec", argv, cwd, timeout))
        if self._exec_error:
            raise self._exec_error
        return self._result

    def close(self) -> None:
        self.closed = True


def _mock_stderr(script: dict) -> str:
    return script_check._unittest_output(checks.run_all(script_check.validate(script)))[0]


def test_live_adapter_creates_runs_and_terminates() -> None:
    created: dict[str, Any] = {}
    sb = FakeSandbox(SimpleNamespace(exit_code=1, stdout_text="", stderr_text=_mock_stderr(script_check.SAMPLE),
                                     timed_out=False))

    def factory(**kw: Any) -> FakeSandbox:
        created.update(kw)
        return sb

    out = check_script(script_check.SAMPLE, LuxorRunner("lx_test", sandbox_factory=factory))
    assert created["api_key"] == "lx_test" and created["allow_outbound"] is False and created["max_duration"] == 300
    assert set(sb.files) == {"check/craft.py", "check/checks.py", "check/test_script.py", "check/script.json"}
    assert json.loads(sb.files["check/script.json"])["hook_line"].startswith("Did you know")
    assert ("exec", tuple(script_check.ARGV), "/home/tenki/check", 60) in sb.calls
    assert sb.closed and out["run"]["cleaned_up"] is True
    assert out["simulated"] is False and out["label"] == "LIVE (Luxor Sandbox)"
    assert out["run"]["sandbox_id"] == "sbx_test123"
    assert out["first_failure"]["name"] == "test_2_hook_is_short"


def test_live_adapter_cleans_up_after_a_timeout() -> None:
    class CommandTimeoutError(Exception):
        pass

    sb = FakeSandbox(exec_error=CommandTimeoutError("deadline"))
    out = check_script(GOOD, LuxorRunner("lx_test", sandbox_factory=lambda **kw: sb))
    assert sb.closed and out["run"]["cleaned_up"] is True
    assert out["explanation"] == "The run itself failed: the command timed out after 60 s."


def test_live_adapter_cleans_up_a_sandbox_that_failed_to_get_ready() -> None:
    sb = FakeSandbox()

    class WaitReadyFailedError(Exception):
        def __init__(self) -> None:
            super().__init__("not ready")
            self.sandbox = sb

    def factory(**kw: Any) -> FakeSandbox:
        raise WaitReadyFailedError()

    out = check_script(GOOD, LuxorRunner("lx_test", sandbox_factory=factory))
    assert sb.closed and out["run"]["error"].startswith("WaitReadyFailedError")


def test_live_run_limit() -> None:
    limit = script_check.LiveRunLimit(2)
    assert limit.take() and limit.take() and not limit.take()
