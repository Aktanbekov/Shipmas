"""Turn a video into a per-second timeline of measurable features.

One decoding pass over the frames gives cuts, motion, faces and brightness;
the audio track gives loudness and onsets; the transcript gives speech timing.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import cv2
import httpx
import numpy as np

from middleman.config import data_dir
from middleman.media import read_audio_mono

log = logging.getLogger(__name__)

YUNET_URL = "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx"


@dataclass
class TimelineConfig:
    analysis_width: int = 160
    motion_fps: float = 10
    face_fps: float = 2
    cut_threshold: float = 0.2  # colour-histogram distance in [0, 1]
    pixel_cut_threshold: float = 0.2  # mean abs grey-level change in [0, 1] (similar-palette cuts)
    pixel_cut_min_hist: float = 0.08
    cut_relative: float = 4.0  # ... and this many times the recent median distance
    min_shot_s: float = 0.25
    detect_faces: bool = True


@lru_cache
def _yunet_path() -> Path | None:
    path = data_dir() / "models" / "face_detection_yunet_2023mar.onnx"
    if path.exists() and path.stat().st_size > 100_000:
        return path
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        r = httpx.get(YUNET_URL, follow_redirects=True, timeout=60)
        r.raise_for_status()
        path.write_bytes(r.content)
        return path
    except (httpx.HTTPError, OSError) as e:
        log.warning("face model download failed, face features disabled: %s", e)
        return None


def _face_detector(width: int, height: int):  # noqa: ANN202
    model = _yunet_path()
    if model is None:
        return None
    det = cv2.FaceDetectorYN.create(str(model), "", (width, height), 0.7)
    return det


def _hist(hsv: np.ndarray) -> np.ndarray:
    parts = []
    for ch, bins, rng in ((0, 32, 180), (1, 16, 256), (2, 16, 256)):
        h = cv2.calcHist([hsv], [ch], None, [bins], [0, rng]).ravel()
        parts.append(h / max(h.sum(), 1.0))
    return np.concatenate(parts) / 3.0


def _video_pass(path: Path, cfg: TimelineConfig) -> dict[str, Any]:
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise RuntimeError(f"cannot open video {path}")
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    if not (1 <= fps <= 240):
        fps = 30.0
    motion_every = max(1, round(fps / cfg.motion_fps))
    face_every = max(1, round(fps / cfg.face_fps))

    cuts: list[float] = []
    motion: list[tuple[float, float]] = []
    faces: list[tuple[float, bool, float]] = []
    bright: list[tuple[float, float]] = []
    recent: list[float] = []
    recent_px: list[float] = []
    prev_hist = prev_gray = prev_cut_gray = None
    cut_since_motion = False
    last_cut = -1e9
    first_thumb = last_thumb = None
    detector = None
    face_size_wh: tuple[int, int] | None = None
    i = 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        t = i / fps
        h, w = frame.shape[:2]
        aw = cfg.analysis_width
        small = cv2.resize(frame, (aw, max(1, int(h * aw / w))), interpolation=cv2.INTER_AREA)
        hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
        hist = _hist(hsv)
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        if prev_hist is not None and prev_cut_gray is not None:
            d = float(0.5 * np.abs(hist - prev_hist).sum())
            px = float(np.abs(gray.astype(np.float32) - prev_cut_gray).mean() / 255.0)
            med = float(np.median(recent)) if recent else 0.0
            med_px = float(np.median(recent_px)) if recent_px else 0.0
            by_hist = d > cfg.cut_threshold and d > cfg.cut_relative * med
            by_pixels = px > cfg.pixel_cut_threshold and px > cfg.cut_relative * med_px and d > cfg.pixel_cut_min_hist
            if (by_hist or by_pixels) and t - last_cut >= cfg.min_shot_s:
                cuts.append(round(t, 3))
                last_cut = t
                cut_since_motion = True
            recent.append(d)
            recent_px.append(px)
            if len(recent) > 15:
                recent.pop(0)
                recent_px.pop(0)
        prev_hist = hist
        prev_cut_gray = gray.astype(np.float32)

        if i % motion_every == 0:
            if prev_gray is not None and not cut_since_motion:
                flow = cv2.calcOpticalFlowFarneback(prev_gray, gray, None, 0.5, 3, 15, 3, 5, 1.2, 0)
                mag = float(np.linalg.norm(flow, axis=2).mean())
                # frame-widths per second: independent of resolution and sampling rate
                motion.append((t, mag / aw * (fps / motion_every)))
            prev_gray = gray
            cut_since_motion = False
            bright.append((t, float(hsv[..., 2].mean() / 255.0)))

        if cfg.detect_faces and i % face_every == 0:
            fw = 320
            fh = int(h * fw / w)
            if detector is None and face_size_wh is None:
                face_size_wh = (fw, fh)
                detector = _face_detector(fw, fh)
            if detector is not None:
                img = cv2.resize(frame, (fw, fh), interpolation=cv2.INTER_AREA)
                _, found = detector.detect(img)
                if found is not None and len(found):
                    area = max(float(f[2] * f[3]) for f in found) / (fw * fh)
                    faces.append((t, True, area))
                else:
                    faces.append((t, False, 0.0))

        thumb = cv2.resize(gray, (48, max(1, int(gray.shape[0] * 48 / gray.shape[1]))))
        if first_thumb is None:
            first_thumb = thumb
        last_thumb = thumb
        i += 1
    cap.release()

    duration = i / fps if i else 0.0
    loop = None
    if first_thumb is not None and last_thumb is not None and first_thumb.shape == last_thumb.shape:
        loop = round(1.0 - float(np.abs(first_thumb.astype(float) - last_thumb.astype(float)).mean()) / 255.0, 3)
    return {
        "fps": fps,
        "frames": i,
        "duration": duration,
        "cuts": cuts,
        "motion": motion,
        "faces": faces if (cfg.detect_faces and detector is not None) else None,
        "brightness": bright,
        "loop_similarity": loop,
    }


def audio_features(path: Path, sr: int = 16000) -> dict[str, Any]:
    y = read_audio_mono(path, sr)
    if y.size < sr // 4:
        return {"has_audio": False, "loudness_db": [], "onsets": []}
    n_sec = math.ceil(y.size / sr)
    loud = []
    for s in range(n_sec):
        seg = y[s * sr : (s + 1) * sr]
        rms = float(np.sqrt(np.mean(seg**2))) if seg.size else 0.0
        loud.append(round(20 * math.log10(rms + 1e-6), 2))

    frame, hop = 1024, 512
    onsets: list[float] = []
    if y.size > frame * 2:
        frames = np.lib.stride_tricks.sliding_window_view(y, frame)[::hop]
        spec = np.log1p(10 * np.abs(np.fft.rfft(frames * np.hanning(frame), axis=1)))
        flux = np.maximum(np.diff(spec, axis=0), 0).sum(axis=1)
        if flux.size and flux.std() > 0:
            thresh = flux.mean() + 1.5 * flux.std()
            min_gap = int(0.1 * sr / hop)
            last = -min_gap
            for k in range(1, flux.size - 1):
                if flux[k] > thresh and flux[k] >= flux[k - 1] and flux[k] >= flux[k + 1] and k - last >= min_gap:
                    onsets.append(round((k + 1) * hop / sr, 3))
                    last = k
    return {"has_audio": True, "loudness_db": loud, "onsets": onsets}


def _mean(xs: list[float]) -> float | None:
    return float(np.mean(xs)) if xs else None


def build_timeline(path: str | Path, words: list[dict[str, Any]] | None = None, cfg: TimelineConfig | None = None) -> dict[str, Any]:
    """Full timeline + summary features for one video."""
    cfg = cfg or TimelineConfig()
    path = Path(path)
    v = _video_pass(path, cfg)
    a = audio_features(path)
    words = [w for w in (words or []) if w.get("start") is not None]
    duration = v["duration"] or 0.0
    n_sec = max(1, math.ceil(duration))

    per_second = []
    for s in range(n_sec):
        in_s = lambda t, s=s: s <= t < s + 1  # noqa: E731
        m = [x for t, x in v["motion"] if in_s(t)]
        f = [(p, size) for t, p, size in (v["faces"] or []) if in_s(t)]
        b = [x for t, x in v["brightness"] if in_s(t)]
        per_second.append(
            {
                "t": s,
                "cut": any(in_s(c) for c in v["cuts"]),
                "motion": round(_mean(m), 4) if m else None,
                "face": (any(p for p, _ in f) if f else None) if v["faces"] is not None else None,
                "face_size": round(max((size for _, size in f), default=0.0), 4) if v["faces"] is not None else None,
                "brightness": round(_mean(b), 3) if b else None,
                "loudness_db": a["loudness_db"][s] if s < len(a["loudness_db"]) else None,
                "onsets": sum(1 for o in a["onsets"] if in_s(o)),
                "words": sum(1 for w in words if in_s(float(w["start"]))),
            }
        )

    cuts = v["cuts"]
    motion_all = [x for _, x in v["motion"]]
    motion_2s = [x for t, x in v["motion"] if t < 2]
    faces = v["faces"]
    speech_start = float(words[0]["start"]) if words else None
    speech_span = (float(words[-1].get("end") or words[-1]["start"]) - speech_start) if words else 0.0
    loud = [x for x in a["loudness_db"] if x is not None]
    loud_2s = loud[:2]

    summary: dict[str, Any] = {
        "duration_s": round(duration, 2),
        "n_cuts": len(cuts),
        "cuts_per_10s": round(len(cuts) / duration * 10, 3) if duration else 0.0,
        "first_cut_s": round(cuts[0], 3) if cuts else round(duration, 3),
        "cuts_first3s": sum(1 for c in cuts if c < 3),
        "avg_shot_s": round(duration / (len(cuts) + 1), 3) if duration else 0.0,
        "motion_mean": round(_mean(motion_all), 4) if motion_all else None,
        "motion_first2s": round(_mean(motion_2s), 4) if motion_2s else None,
        "has_speech": bool(words),
        "speech_start_s": round(speech_start, 3) if speech_start is not None else None,
        "words_per_s": round(len(words) / speech_span, 3) if speech_span > 0.5 else None,
        "loudness_mean_db": round(_mean(loud), 2) if loud else None,
        "loudness_first2s_db": round(_mean(loud_2s), 2) if loud_2s else None,
        "onsets_per_s": round(len(a["onsets"]) / duration, 3) if duration and a["has_audio"] else None,
        "loop_similarity": v["loop_similarity"],
        "brightness_mean": round(_mean([x for _, x in v["brightness"]]), 3) if v["brightness"] else None,
    }
    if summary["motion_mean"] and summary["motion_first2s"] is not None:
        summary["motion_hook_ratio"] = round(summary["motion_first2s"] / summary["motion_mean"], 3)
    if summary["loudness_mean_db"] is not None and summary["loudness_first2s_db"] is not None:
        summary["loudness_hook_delta_db"] = round(summary["loudness_first2s_db"] - summary["loudness_mean_db"], 2)
    if faces is not None:
        f1 = [p for t, p, _ in faces if t < 1]
        summary["face_first1s"] = bool(any(f1)) if f1 else False
        summary["face_ratio"] = round(sum(1 for _, p, _ in faces if p) / len(faces), 3) if faces else 0.0
        sizes_2s = [s for t, p, s in faces if t < 2 and p]
        summary["face_size_first2s"] = round(max(sizes_2s), 4) if sizes_2s else 0.0

    return {
        "duration": round(duration, 3),
        "fps": round(v["fps"], 3),
        "cuts": cuts,
        "onsets": a["onsets"],
        "per_second": per_second,
        "summary": summary,
    }
