"""Stitch scene clips + voiceover + captions (+ optional music) into the final reel."""

from __future__ import annotations

import random
from pathlib import Path

from middleman.config import RenderSettings, home
from middleman.media import ffmpeg, probe


def normalize_clip(src: str | Path, duration: float, out: Path, r: RenderSettings) -> Path:
    """Scale/crop to the target frame, fix fps, and make the clip exactly `duration` seconds
    (freezing the last frame if the source is shorter)."""
    vf = (
        f"scale={r.width}:{r.height}:force_original_aspect_ratio=increase,crop={r.width}:{r.height},"
        f"fps={r.fps},setsar=1,tpad=stop_mode=clone:stop_duration={duration:.3f}"
    )
    ffmpeg(
        "-i", str(src), "-vf", vf, "-t", f"{duration:.3f}", "-an",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", str(out),
    )
    return out


def concat_clips(clips: list[Path], out: Path) -> Path:
    lst = out.with_suffix(".txt")
    lst.write_text("".join(f"file '{Path(c).resolve()}'\n" for c in clips))
    ffmpeg("-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(out))
    return out


def pick_music(r: RenderSettings) -> Path | None:
    d = Path(r.music_dir)
    if not d.is_absolute():
        d = home() / d
    tracks = sorted(d.glob("*.mp3")) + sorted(d.glob("*.m4a")) + sorted(d.glob("*.wav")) if d.exists() else []
    return random.choice(tracks) if tracks else None


def render_final(
    video: Path,
    voice: Path,
    captions: Path,
    out: Path,
    total: float,
    r: RenderSettings,
    music: Path | None = None,
) -> Path:
    inputs = ["-i", str(video), "-i", str(voice), "-f", "concat", "-safe", "0", "-i", str(captions)]
    vfilter = (
        f"[2:v]fps={r.fps},format=rgba[cap];"
        f"[0:v][cap]overlay=0:0:eof_action=pass:format=auto,format=yuv420p[v]"
    )
    if music:
        inputs += ["-stream_loop", "-1", "-i", str(music)]
        afilter = (
            "[1:a]aresample=44100,apad,asplit=2[vo1][vo2];"
            f"[3:a]aresample=44100,volume={r.music_volume}[m];"
            "[m][vo1]sidechaincompress=threshold=0.03:ratio=8:attack=20:release=300[md];"
            "[vo2][md]amix=inputs=2:duration=first:normalize=0[a]"
        )
    else:
        afilter = "[1:a]aresample=44100,apad[a]"
    common = ["-filter_complex", f"{vfilter};{afilter}", "-map", "[v]", "-map", "[a]", "-t", f"{total:.3f}"]
    audio = ["-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart"]

    ffmpeg(*inputs, *common, "-c:v", "libx264", "-preset", "medium", "-crf", "21",
           "-maxrate", "8M", "-bufsize", "16M", "-pix_fmt", "yuv420p", *audio, str(out))

    info = probe(out)
    if info.size_bytes > r.max_mb * 1024 * 1024:
        # two-pass would be tighter; a capped single pass is enough for a 50 MB limit
        kbps = max(300, int(r.max_mb * 8 * 1024 / max(total, 1) * 0.92) - 160)
        tmp = out.with_name(out.stem + "_small.mp4")
        ffmpeg(*inputs, *common, "-c:v", "libx264", "-preset", "medium", "-b:v", f"{kbps}k",
               "-maxrate", f"{kbps}k", "-bufsize", f"{kbps * 2}k", "-pix_fmt", "yuv420p", *audio, str(tmp))
        tmp.replace(out)
    return out
