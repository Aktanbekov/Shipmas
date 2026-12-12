"""ffmpeg / ffprobe helpers."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np


class FFmpegError(RuntimeError):
    pass


def require_ffmpeg() -> None:
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            raise FFmpegError(f"{tool} not found; install it with `brew install ffmpeg`")


def run(cmd: list[str], *, input_bytes: bytes | None = None) -> bytes:
    proc = subprocess.run(cmd, input=input_bytes, capture_output=True)
    if proc.returncode != 0:
        tail = proc.stderr.decode(errors="replace")[-2000:]
        raise FFmpegError(f"{cmd[0]} failed ({proc.returncode}): {tail}")
    return proc.stdout


def ffmpeg(*args: str) -> None:
    run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args])


@dataclass
class ProbeInfo:
    duration: float
    width: int
    height: int
    fps: float
    has_audio: bool
    video_codec: str | None
    size_bytes: int


def probe(path: str | Path) -> ProbeInfo:
    out = run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)])
    data = json.loads(out)
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fps = 0.0
    rate = video.get("avg_frame_rate") or video.get("r_frame_rate") or "0/1"
    try:
        num, den = rate.split("/")
        fps = float(num) / float(den) if float(den) else 0.0
    except (ValueError, ZeroDivisionError):
        pass
    duration = float(data.get("format", {}).get("duration") or video.get("duration") or 0)
    return ProbeInfo(
        duration=duration,
        width=int(video.get("width") or 0),
        height=int(video.get("height") or 0),
        fps=fps,
        has_audio=audio is not None,
        video_codec=video.get("codec_name"),
        size_bytes=int(data.get("format", {}).get("size") or Path(path).stat().st_size),
    )


def read_audio_mono(path: str | Path, sr: int = 16000) -> np.ndarray:
    """Decode the audio track to mono float32 at `sr`. Empty array if there is no audio."""
    try:
        raw = run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"]
        )
    except FFmpegError:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(raw, dtype=np.float32).copy()


def extract_audio(path: str | Path, out: str | Path, sr: int = 16000) -> Path:
    ffmpeg("-i", str(path), "-vn", "-ac", "1", "-ar", str(sr), "-c:a", "pcm_s16le", str(out))
    return Path(out)


def grab_frames(path: str | Path, times: list[float], width: int = 384) -> list[tuple[float, bytes]]:
    """JPEG frames at the given timestamps (seconds), resized to `width`."""
    cap = cv2.VideoCapture(str(path))
    out: list[tuple[float, bytes]] = []
    try:
        for t in times:
            cap.set(cv2.CAP_PROP_POS_MSEC, max(t, 0) * 1000)
            ok, frame = cap.read()
            if not ok:
                continue
            h, w = frame.shape[:2]
            frame = cv2.resize(frame, (width, int(h * width / w)), interpolation=cv2.INTER_AREA)
            ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 82])
            if ok:
                out.append((round(t, 2), buf.tobytes()))
    finally:
        cap.release()
    return out


def shrink_to(path: Path, max_mb: float) -> Path:
    """The video itself if it is under `max_mb`, else a smaller copy next to it (bitrate picked to fit)."""
    size_mb = path.stat().st_size / 1e6
    if size_mb <= max_mb:
        return path
    out = path.with_name(f"{path.stem}_small{path.suffix}")
    if out.exists() and out.stat().st_size / 1e6 <= max_mb:
        return out
    duration = max(probe(path).duration, 1.0)
    kbps = int(max_mb * 8000 * 0.92 / duration) - 128  # leave room for audio and the container
    ffmpeg("-i", str(path), "-c:v", "libx264", "-b:v", f"{max(kbps, 300)}k", "-maxrate", f"{max(kbps, 300)}k",
           "-bufsize", f"{2 * max(kbps, 300)}k", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(out))
    return out
