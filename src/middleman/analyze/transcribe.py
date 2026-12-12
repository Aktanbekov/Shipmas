"""Speech-to-text with word timestamps (ElevenLabs Scribe)."""

from __future__ import annotations

import tempfile
from functools import lru_cache
from pathlib import Path
from typing import Any

from middleman import costs
from middleman.config import get_secrets, get_settings
from middleman.media import extract_audio, probe


@lru_cache
def get_elevenlabs():  # noqa: ANN201
    from elevenlabs.client import ElevenLabs

    secrets = get_secrets()
    secrets.require("elevenlabs_api_key")
    return ElevenLabs(api_key=secrets.elevenlabs_api_key)


def transcribe(video_path: str | Path) -> tuple[str, list[dict[str, Any]]]:
    """Return (transcript text, [{text, start, end}]) for the video's audio. Empty if no audio."""
    info = probe(video_path)
    if not info.has_audio:
        return "", []
    cfg = get_settings()
    with tempfile.TemporaryDirectory() as tmp:
        wav = extract_audio(video_path, Path(tmp) / "audio.wav")
        with wav.open("rb") as f:
            result = get_elevenlabs().speech_to_text.convert(
                model_id=cfg.voice.stt_model_id,
                file=f,
                timestamps_granularity="word",
                tag_audio_events=False,
            )
    costs.record("elevenlabs", info.duration / 3600 * cfg.analysis.stt_usd_per_hour, "transcription")
    words = [
        {"text": w.text, "start": w.start, "end": w.end}
        for w in (getattr(result, "words", None) or [])
        if getattr(w, "type", "word") == "word" and w.start is not None
    ]
    return getattr(result, "text", "") or "", words
