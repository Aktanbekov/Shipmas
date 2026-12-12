"""Voiceover with character timestamps (ElevenLabs), mapped to words and scenes."""

from __future__ import annotations

import base64
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from middleman import costs
from middleman.analyze.transcribe import get_elevenlabs
from middleman.config import get_settings
from middleman.media import probe


@dataclass
class VoiceResult:
    audio_path: str
    duration: float
    words: list[dict[str, Any]]  # {text, start, end, scene}
    scene_times: list[dict[str, float]]  # {start, end} per scene, covering 0..duration

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def join_scenes(texts: list[str]) -> tuple[str, list[tuple[int, int]]]:
    """Concatenate scene texts with single spaces; return (text, [(start_char, end_char)])."""
    parts, spans, pos = [], [], 0
    for t in texts:
        t = " ".join(t.split())
        if parts:
            pos += 1
        spans.append((pos, pos + len(t)))
        parts.append(t)
        pos += len(t)
    return " ".join(parts), spans


def words_from_alignment(chars: list[str], starts: list[float], ends: list[float], spans: list[tuple[int, int]]) -> list[dict[str, Any]]:
    words: list[dict[str, Any]] = []
    cur, w_start, w_end, w_first = "", None, None, 0
    for i, ch in enumerate(chars):
        if ch.isspace():
            if cur:
                words.append({"text": cur, "start": w_start, "end": w_end, "char": w_first})
            cur, w_start = "", None
            continue
        if not cur:
            w_start, w_first = starts[i], i
        cur += ch
        w_end = ends[i]
    if cur:
        words.append({"text": cur, "start": w_start, "end": w_end, "char": w_first})
    for w in words:
        w["scene"] = next((k for k, (a, b) in enumerate(spans) if a <= w["char"] < b), len(spans) - 1)
        del w["char"]
    return words


def scene_times(words: list[dict[str, Any]], n_scenes: int, total: float) -> list[dict[str, float]]:
    """Scene k starts at its first word (scene 0 at 0) and ends where scene k+1 starts."""
    starts = []
    for k in range(n_scenes):
        first = next((w["start"] for w in words if w["scene"] == k), None)
        starts.append(first)
    # fill scenes without words by splitting gaps evenly
    for k in range(n_scenes):
        if starts[k] is None:
            prev = next((starts[j] for j in range(k - 1, -1, -1) if starts[j] is not None), 0.0)
            nxt = next((starts[j] for j in range(k + 1, n_scenes) if starts[j] is not None), total)
            starts[k] = (prev + nxt) / 2
    starts[0] = 0.0
    out = []
    for k in range(n_scenes):
        end = starts[k + 1] if k + 1 < n_scenes else total
        out.append({"start": round(starts[k], 3), "end": round(max(end, starts[k] + 0.5), 3)})
    return out


def synthesize(scene_texts: list[str], voice_id: str, out_path: Path, *, generation_id: int | None = None,
               model_id: str | None = None) -> VoiceResult:
    cfg = get_settings()
    text, spans = join_scenes(scene_texts)
    est = len(text) / 1000 * cfg.voice.usd_per_1k_chars
    costs.check_budget(est, cfg.generation.daily_budget_usd, "voiceover")
    res = get_elevenlabs().text_to_speech.convert_with_timestamps(
        voice_id,
        text=text,
        model_id=model_id or cfg.voice.model_id,
        output_format="mp3_44100_128",
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(base64.b64decode(res.audio_base_64))
    costs.record("elevenlabs", est, "voiceover", generation_id)

    al = res.alignment or res.normalized_alignment
    if al is None:
        raise RuntimeError("ElevenLabs returned no alignment")
    chars = list(al.characters)
    if len(chars) != len(text):
        # alignment covers normalized text; re-derive spans proportionally
        ratio = len(chars) / max(len(text), 1)
        spans = [(int(a * ratio), int(b * ratio)) for a, b in spans]
    words = words_from_alignment(chars, list(al.character_start_times_seconds), list(al.character_end_times_seconds), spans)
    audio_dur = probe(out_path).duration
    total = round(audio_dur + cfg.voice.tail_s, 3)
    return VoiceResult(str(out_path), total, words, scene_times(words, len(scene_texts), total))
