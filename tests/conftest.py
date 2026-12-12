from __future__ import annotations

import shutil
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SECRET_ENV = [
    "ANTHROPIC_API_KEY", "ELEVENLABS_API_KEY", "APIFY_TOKEN", "HF_API_KEY", "HF_API_KEY_ID", "HF_API_KEY_SECRET",
    "FAL_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_ALLOWED_CHAT_IDS",
    "LINQ_API_TOKEN", "LINQ_WEBHOOK_SECRET", "LINQ_API_BASE_URL", "LINQ_PHONE_NUMBER", "LINQ_REPLIES_ENABLED",
    "LINQ_OWNER_HANDLES", "MS_INGEST_URL", "MS_INGEST_KEY", "MS_SENDER_SALT", "LUXOR_API_KEY",
    "LUXOR_LIVE_RUNS_PER_HOUR",
]


def _clear_caches() -> None:
    from middleman import config, db, llm
    from middleman.analyze import timeline, transcribe
    from middleman.ingest import apify

    for fn in (config.get_secrets, db.get_engine, llm.get_client, apify.get_client, transcribe.get_elevenlabs, timeline._yunet_path):
        if hasattr(fn, "cache_clear"):  # may be monkeypatched during teardown
            fn.cache_clear()


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Every test gets its own project home: config copy, empty DB, no real secrets."""
    monkeypatch.setenv("MIDDLEMAN_HOME", str(tmp_path))
    for name in SECRET_ENV:
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "config").mkdir()
    for name in ("settings.yaml", "brand.yaml"):
        shutil.copy(REPO / "config" / name, tmp_path / "config" / name)
    (tmp_path / "config" / "accounts.yaml").write_text("accounts: []\n")
    _clear_caches()
    # never download the face model in tests
    from middleman.analyze import timeline

    monkeypatch.setattr(timeline, "_yunet_path", lambda: None)
    # never call the real Claude API: tests stub llm.structured or pass a fake client where they need answers
    from middleman import llm

    def _no_claude():
        raise RuntimeError("tests must not call the real Claude API")

    monkeypatch.setattr(llm, "get_client", _no_claude)
    yield tmp_path
    _clear_caches()


needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


def make_test_video(path: Path, segments: list[str], seconds: float = 2.0, with_audio: bool = True) -> Path:
    """Concatenate lavfi sources (e.g. 'color=c=red', 'testsrc2') into one 540x960 video."""
    from middleman.media import ffmpeg

    args: list[str] = []
    for seg in segments:
        sep = ":" if "=" in seg else "="
        args += ["-f", "lavfi", "-i", f"{seg}{sep}s=540x960:r=30:d={seconds}"]
    n = len(segments)
    total = seconds * n
    if with_audio:
        args += ["-f", "lavfi", "-i", f"sine=f=440:d={total}"]
    fc = "".join(f"[{i}:v]" for i in range(n)) + f"concat=n={n}:v=1[v]"
    maps = ["-map", "[v]"] + (["-map", f"{n}:a"] if with_audio else [])
    ffmpeg(*args, "-filter_complex", fc, *maps, "-c:v", "libx264", "-pix_fmt", "yuv420p",
           *(["-c:a", "aac"] if with_audio else []), str(path))
    return path


def make_tone(path: Path, seconds: float) -> Path:
    from middleman.media import ffmpeg

    ffmpeg("-f", "lavfi", "-i", f"sine=f=220:d={seconds}", "-c:a", "libmp3lame", str(path))
    return path
