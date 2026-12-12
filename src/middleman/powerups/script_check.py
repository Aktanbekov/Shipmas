"""Luxor Agent Cloud Power-Up: an agent runs middleman's script checks in a Luxor Sandbox and explains the first
failing test.

Why a sandbox: the agent gets its own computer for the check-fix loop, separate from the Mac that holds the
keys, the database and the renders. Nothing typed into the page is executed as code anywhere: the script is
data (script.json). The code that runs is fixed and comes from this repo (craft.py, checks.py, test_script.py).

Live run (needs LUXOR_API_KEY and `uv sync --extra luxor`):
  create a sandbox (no outbound network, 1 vCPU, 5-minute lifetime cap) → write the 4 files → run
  `python3 -m unittest -v test_script` with a 60 s timeout → parse → explain → terminate the sandbox
  (in a `finally`, so it is cleaned up on success, failure and timeout).
Offline (default, tests): MockRunner computes the same checks in-process and formats unittest's output.
Its results are labeled simulated.
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from middleman.powerups import checks

TIMEOUT_S = 60
LIFETIME_S = 300
CREATE_TIMEOUT_S = 150
ARGV = ["python3", "-m", "unittest", "-v", "test_script"]
WORKDIR = "check"  # relative paths resolve against the sandbox user's home (/home/tenki)

TEST_FILE = '''"""Fixed test runner: one unittest per check in checks.py, run against script.json (data only)."""
import json
import unittest

import checks

with open("script.json", encoding="utf-8") as f:
    SCRIPT = json.load(f)


class ScriptChecks(unittest.TestCase):
    pass


def _make(fn):
    def test(self):
        problem = fn(SCRIPT)
        if problem:
            self.fail(problem)
    return test


for _name, _title, _fn in checks.CHECKS:
    setattr(ScriptChecks, _name, _make(_fn))
'''

EXPLAIN = {
    "test_1_length_on_target": (
        ("Shipmas pays for the voice and the video by the second, so the script must be close to its target "
         "length before anything is generated."),
        "Tighten lines (or add one new turn of the story) until the voiceover is within 25% of the target."),
    "test_2_hook_is_short": (
        ("Viewers decide in the first seconds; a hook that takes longer than about 4 seconds to say loses them "
         "before the question lands."),
        "Cut the hook to one short sentence that states the stakes, and move the detail to scene 2."),
    "test_3_scene1_starts_with_hook": (
        ("The hook line is what's on the cover and what the voice says first; if scene 1 says something else, "
         "the video opens on the wrong words."),
        "Start scene 1's voiceover with the hook line, word for word."),
    "test_4_scenes_fit_one_clip": (
        "Each scene becomes one AI video clip, and a clip has a maximum length.",
        "Split the long scene in two, or cut it down."),
    "test_5_no_filler_opener": (
        "Openers like \"Did you know\" announce instead of saying, and viewers swipe.",
        "Open inside the moment: the fact, the twist, the open question."),
}

SAMPLE = {
    "hook_line": "Did you know that most students who get into Korean universities never studied a single "
                 "word of Korean before they arrived?",
    "question": "How do they study without the language?",
    "scenes": [
        ("Did you know that most students who get into Korean universities never studied a single word of Korean "
         "before they arrived?"),
        "Aida lands in Seoul with one suitcase and zero Korean. Her first class starts on Monday.",
        "Here's the thing... her whole program is taught in English. Hundreds of programs are.",
        "The university gives her a free Korean course in the first year, three evenings a week.",
        "So the question isn't whether you speak Korean. It's whether you pick the right program. Ask us which.",
    ],
    "target_s": 30,
    "wpm": 150,
    "max_clip_s": 10,
}


class InputError(ValueError):
    pass


def validate(raw: dict[str, Any]) -> dict[str, Any]:
    """The script as safe, bounded data."""
    scenes = raw.get("scenes")
    if isinstance(scenes, str):
        scenes = [line for line in scenes.splitlines() if line.strip()]
    if not isinstance(scenes, list) or not scenes:
        raise InputError("add at least one scene (one voiceover per line)")
    if len(scenes) > 12:
        raise InputError("at most 12 scenes")
    try:
        target, wpm, clip = float(raw.get("target_s", 30)), float(raw.get("wpm", 150)), float(raw.get("max_clip_s", 10))
    except (TypeError, ValueError) as e:
        raise InputError("target seconds, words a minute and clip length must be numbers") from e
    if not (5 <= target <= 180 and 60 <= wpm <= 260 and 2 <= clip <= 20):
        raise InputError("target 5-180 s, pace 60-260 words a minute, clip 2-20 s")
    return {
        "hook_line": str(raw.get("hook_line") or "")[:400],
        "question": str(raw.get("question") or "")[:400],
        "scenes": [str(s)[:1000] for s in scenes],
        "target_s": target, "wpm": wpm, "max_clip_s": clip,
    }


def files_for(script: dict[str, Any]) -> dict[str, str]:
    here = Path(__file__).resolve().parent
    return {
        "craft.py": (here.parent / "generate" / "craft.py").read_text(encoding="utf-8"),
        "checks.py": (here / "checks.py").read_text(encoding="utf-8"),
        "test_script.py": TEST_FILE,
        "script.json": json.dumps(script, ensure_ascii=False),
    }


# ---------------------------------------------------------------- runners


@dataclass
class RunResult:
    mode: str  # luxor | mock
    simulated: bool
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0
    sandbox_id: str | None = None
    cleaned_up: bool | None = None  # None: there was nothing to clean up
    error: str | None = None  # the run itself failed (create, timeout, missing python3…)
    steps: list[str] = field(default_factory=list)


class Runner(Protocol):
    mode: str

    def run(self, files: dict[str, str], argv: list[str], timeout_s: int) -> RunResult: ...


def _unittest_output(results: list[dict[str, Any]]) -> tuple[str, int]:
    """What `python3 -m unittest -v test_script` prints for these results (stderr), and its exit code."""
    lines = [f"{r['name']} (test_script.ScriptChecks.{r['name']}) ... {'ok' if r['ok'] else 'FAIL'}" for r in results]
    failed = [r for r in results if not r["ok"]]
    for r in failed:
        lines += ["", "=" * 70, f"FAIL: {r['name']} (test_script.ScriptChecks.{r['name']})", "-" * 70,
                  "Traceback (most recent call last):", '  File "test_script.py", line 18, in test',
                  "    self.fail(problem)", f"AssertionError: {r['message']}"]
    lines += ["", "-" * 70, f"Ran {len(results)} tests in 0.001s", "",
              f"FAILED (failures={len(failed)})" if failed else "OK"]
    return "\n".join(lines) + "\n", (1 if failed else 0)


class MockRunner:
    """Deterministic offline stand-in for the sandbox: the same checks, computed in-process from script.json."""

    mode = "mock"

    def run(self, files: dict[str, str], argv: list[str], timeout_s: int) -> RunResult:
        t0 = time.monotonic()
        script = json.loads(files["script.json"])
        stderr, code = _unittest_output(checks.run_all(script))
        return RunResult(mode=self.mode, simulated=True, exit_code=code, stderr=stderr,
                         duration_ms=int((time.monotonic() - t0) * 1000),
                         steps=["SIMULATED: no sandbox was created",
                                f"computed the {len(checks.CHECKS)} checks offline from script.json",
                                f"formatted the output of `{' '.join(argv)}`"])


class LuxorRunner:
    """Runs the fixed command in a fresh Luxor Sandbox and always terminates it."""

    mode = "luxor"

    def __init__(self, api_key: str, *, lifetime_s: int = LIFETIME_S, create_timeout_s: int = CREATE_TIMEOUT_S,
                 sandbox_factory: Any = None) -> None:
        self._key = api_key
        self._lifetime = lifetime_s
        self._create_timeout = create_timeout_s
        self._factory = sandbox_factory  # tests inject a fake; default: luxor_ai.Sandbox.create

    def run(self, files: dict[str, str], argv: list[str], timeout_s: int) -> RunResult:
        res = RunResult(mode=self.mode, simulated=False)
        t0 = time.monotonic()
        factory = self._factory
        if factory is None:
            try:
                from luxor_ai import Sandbox
            except ImportError:
                res.error = "the luxor-ai SDK is not installed (run: uv sync --extra luxor)"
                return res
            factory = Sandbox.create
        sb = None
        try:
            try:
                sb = factory(api_key=self._key, name=f"shipmas-check-{uuid.uuid4().hex[:8]}", allow_outbound=False,
                             cpu_cores=1, memory_mb=1024, max_duration=self._lifetime, timeout=self._create_timeout,
                             metadata={"app": "shipmas", "purpose": "script-check"})
            except Exception as e:  # WaitReadyFailedError carries the sandbox, which is already billing
                sb = getattr(e, "sandbox", None)
                raise
            res.sandbox_id = str(getattr(sb, "id", "") or "") or None
            res.steps.append(f"created Luxor sandbox {res.sandbox_id} (no outbound network, {self._lifetime} s cap)")
            sb.fs.mkdir(WORKDIR)
            for path, text in files.items():
                sb.fs.write_text(f"{WORKDIR}/{path}", text)
            res.steps.append(f"wrote {', '.join(files)} to ~/{WORKDIR}")
            out = sb.exec(*argv, cwd=f"/home/tenki/{WORKDIR}", timeout=timeout_s)
            res.steps.append(f"ran `{' '.join(argv)}` (timeout {timeout_s} s)")
            res.exit_code = getattr(out, "exit_code", None)
            res.stdout, res.stderr = getattr(out, "stdout_text", "") or "", getattr(out, "stderr_text", "") or ""
            if getattr(out, "timed_out", False):
                res.error = f"the command timed out after {timeout_s} s"
            elif res.exit_code == 127 or ("not found" in res.stderr[:200] and "python3" in res.stderr[:200]):
                res.error = "python3 is not available in the sandbox image"
        except Exception as e:  # noqa: BLE001
            res.error = (f"the command timed out after {timeout_s} s" if type(e).__name__ == "CommandTimeoutError"
                         else f"{type(e).__name__}: {str(e)[:300]}")
        finally:
            if sb is not None:
                try:
                    sb.close()
                    res.cleaned_up = True
                    res.steps.append("terminated the sandbox")
                except Exception as e:  # noqa: BLE001
                    res.cleaned_up = False
                    res.steps.append(f"could not terminate the sandbox ({type(e).__name__}); it ends by itself "
                                     f"after {self._lifetime} s")
            res.duration_ms = int((time.monotonic() - t0) * 1000)
        return res


# ---------------------------------------------------------------- reading the output


_LINE = re.compile(r"^(test_\w+) \(.*?\) \.\.\. (ok|FAIL|ERROR|skipped.*)$", re.MULTILINE)
_BLOCK = re.compile(r"^(FAIL|ERROR): (test_\w+) .*?$(.*?)(?=^={20,}$|^-{20,}\nRan |\Z)", re.MULTILINE | re.DOTALL)


def parse(output: str) -> list[dict[str, Any]]:
    """unittest -v output → [{name, title, ok, message}] in run order."""
    titles = {name: title for name, title, _fn in checks.CHECKS}
    messages: dict[str, str] = {}
    for kind, name, body in _BLOCK.findall(output):
        m = re.search(r"AssertionError: (.*)", body)
        lines = [ln for ln in body.strip().splitlines() if ln.strip() and not set(ln.strip()) <= {"-"}]
        messages[name] = m.group(1).strip() if (kind == "FAIL" and m) else (lines[-1].strip() if lines else kind)
    return [{"name": name, "title": titles.get(name, name), "ok": status == "ok",
             "message": messages.get(name, "" if status == "ok" else status)} for name, status in _LINE.findall(output)]


def explain(tests: list[dict[str, Any]]) -> str:
    first = next((t for t in tests if not t["ok"]), None)
    if first is None:
        return "All checks pass: this script is ready for voice and video."
    why, fix = EXPLAIN.get(first["name"], ("", ""))
    return f"The first failing test is “{first['title']}”: {first['message']}. {why} Fix: {fix}".replace(" .", ".")


# ---------------------------------------------------------------- the agent


class LiveRunLimit:
    """Protects the Luxor credits behind a public page: at most n live runs an hour."""

    def __init__(self, per_hour: int) -> None:
        self.per_hour = per_hour
        self._runs: deque[float] = deque()
        self._lock = threading.Lock()

    def take(self) -> bool:
        now = time.monotonic()
        with self._lock:
            while self._runs and now - self._runs[0] > 3600:
                self._runs.popleft()
            if len(self._runs) >= self.per_hour:
                return False
            self._runs.append(now)
            return True


def check_script(raw: dict[str, Any], runner: Runner) -> dict[str, Any]:
    """The agent: validate → write the files → run the tests in the sandbox → read the output → explain."""
    script = validate(raw)
    result = runner.run(files_for(script), ARGV, TIMEOUT_S)
    tests = parse(result.stderr + "\n" + result.stdout)
    if result.error is None and not tests:
        result.error = "the test run produced no results"
    return {
        "mode": result.mode,
        "simulated": result.simulated,
        "label": "SIMULATED (offline mock, no sandbox)" if result.simulated else "LIVE (Luxor Sandbox)",
        "tests": tests,
        "first_failure": next((t for t in tests if not t["ok"]), None),
        "explanation": explain(tests) if result.error is None else f"The run itself failed: {result.error}.",
        "run": {k: v for k, v in asdict(result).items() if k not in ("stdout", "stderr")},
        "output": (result.stderr + result.stdout)[-6000:],
        "command": " ".join(ARGV),
    }
