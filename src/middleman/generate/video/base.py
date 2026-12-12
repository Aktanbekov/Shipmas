"""Video provider interface + the parallel scene runner with budget guard."""

from __future__ import annotations

import hashlib
import json
import logging
import math
from abc import ABC, abstractmethod
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx

from middleman import costs

log = logging.getLogger(__name__)


class ProviderError(RuntimeError):
    pass


@dataclass
class SceneRequest:
    index: int
    image_prompt: str
    motion_prompt: str
    duration_s: int
    key: str = ""  # unique id used for idempotency keys / filenames
    image_endpoint: str | None = None  # a different image model for this scene (Higgsfield), e.g. for a style
    image_args: dict[str, Any] | None = None  # replaces the provider's default image args
    image_path: str | None = None  # a picture the user supplied (e.g. made in ChatGPT): animate it, don't generate
    source_prompt: str = ""  # the image prompt before it was shortened for the model; what a reused clip matches on
    reference_images: list[str] = field(default_factory=list)  # cast sheets the picture must match (in order)


@dataclass
class SceneResult:
    index: int
    image_path: str
    clip_path: str
    usd: float = 0.0
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class VideoProvider(ABC):
    name: str = "base"
    min_clip_s: int = 3
    max_clip_s: int = 15

    @abstractmethod
    def estimate(self, req: SceneRequest) -> float:
        """Expected USD cost of generating this scene (image + clip)."""

    @abstractmethod
    def generate(self, req: SceneRequest, out_dir: Path) -> SceneResult:
        """Generate the keyframe image and the animated clip for one scene."""

    def picture(self, prompt: str, out: Path, *, image_endpoint: str | None = None,
                image_args: dict[str, Any] | None = None, key: str = "",
                reference_images: list[Path] | None = None) -> tuple[Path, float]:
        """Only a picture (no clip), e.g. for a carousel slide. `out` has no extension. Returns (path, usd).
        reference_images: cast sheets the picture must match, for a model that takes them."""
        raise NotImplementedError(f"{self.name} cannot make single pictures")


def clip_seconds(scene_duration: float, provider: VideoProvider, min_s: int, max_s: int) -> int:
    lo = max(min_s, provider.min_clip_s)
    hi = min(max_s, provider.max_clip_s)
    return int(min(max(math.ceil(scene_duration), lo), hi))


def download(url: str, dest: Path, timeout: float = 300) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with httpx.stream("GET", url, follow_redirects=True, timeout=timeout) as r:
        r.raise_for_status()
        with dest.open("wb") as f:
            for chunk in r.iter_bytes(1 << 16):
                f.write(chunk)
    return dest


def generate_scenes(
    provider: VideoProvider,
    requests: list[SceneRequest],
    out_dir: Path,
    *,
    daily_budget_usd: float,
    parallel: int = 3,
    generation_id: int | None = None,
    notify: Callable[[str], None] | None = None,
) -> list[SceneResult]:
    """Estimate all scenes, enforce the budget, then generate in parallel. Costs are recorded per scene.

    A finished scene leaves a note next to its clip; a later run of the same request (e.g. after the provider ran
    out of credit halfway) reuses that clip instead of paying for it again."""
    results: dict[int, SceneResult] = {}
    todo: list[SceneRequest] = []
    for r in requests:
        done = finished_scene(provider, r, out_dir)
        if done:
            results[r.index] = done
        else:
            _note_path(out_dir, r.index).unlink(missing_ok=True)  # its clip file is about to be replaced
            todo.append(r)
    estimates = {r.index: provider.estimate(r) for r in todo}
    total = sum(estimates.values())
    costs.check_budget(total, daily_budget_usd, f"{len(todo)} {provider.name} scenes")
    if notify:
        kept = f" ({len(results)} already made, reused)" if results else ""
        notify(f"Generating {len(todo)} scenes with {provider.name} (est. ${total:.2f}){kept}...")

    errors: list[tuple[int, str]] = []
    with ThreadPoolExecutor(max_workers=max(1, parallel)) as pool:
        futures = {pool.submit(provider.generate, r, out_dir): r for r in todo}
        for fut in as_completed(futures):
            r = futures[fut]
            try:
                res = fut.result()
            except Exception as e:  # noqa: BLE001
                log.exception("scene %s failed", r.index)
                errors.append((r.index, str(e)))
                continue
            res.usd = res.usd or estimates[r.index]
            costs.record(provider.name, res.usd, f"scene {r.index + 1}", generation_id)
            results[r.index] = res
            _mark_finished(provider, r, res, out_dir)
            if notify:
                try:  # a stop request must not abort the batch midway: clips in flight are paid for anyway
                    notify(f"Scene {r.index + 1}/{len(requests)} ready")
                except Exception:  # noqa: BLE001
                    log.info("progress callback raised during scene generation; continuing the batch")
    if errors:
        raise ScenesFailed(errors, len(results), len(requests))
    return [results[i] for i in sorted(results)]


class ScenesFailed(ProviderError):
    """Some scenes failed; the finished ones are kept on disk and reused by the next run."""

    def __init__(self, errors: list[tuple[int, str]], done: int, total: int):
        self.errors, self.done, self.total = sorted(errors), done, total
        by_reason: dict[str, list[int]] = {}
        for i, why in self.errors:
            by_reason.setdefault(why, []).append(i + 1)
        parts = [f"scene{'s' if len(nums) > 1 else ''} {_ranges(nums)}: {why}" for why, nums in by_reason.items()]
        super().__init__("; ".join(parts))

    @property
    def out_of_credit(self) -> bool:
        return any("balance" in why.lower() or "credit" in why.lower() for _, why in self.errors)


def _ranges(nums: list[int]) -> str:
    out: list[str] = []
    start = prev = nums[0]
    for n in nums[1:] + [None]:  # type: ignore[list-item]
        if n is not None and n == prev + 1:
            prev = n
            continue
        out.append(f"{start}" if start == prev else f"{start}-{prev}")
        if n is not None:
            start = prev = n
    return ", ".join(out)


def scene_fingerprint(provider: VideoProvider, req: SceneRequest) -> str:
    """What a scene's clip depends on: the same fingerprint means the clip on disk can be reused."""
    parts: dict[str, Any] = {"provider": provider.name, "motion": req.motion_prompt, "seconds": req.duration_s}
    if req.image_path:
        parts["picture"] = hashlib.sha1(Path(req.image_path).read_bytes()).hexdigest()
    else:
        parts.update(image=req.source_prompt or req.image_prompt, endpoint=req.image_endpoint, args=req.image_args)
        if req.reference_images:  # a changed character sheet means a new picture
            parts["refs"] = [hashlib.sha1(Path(p).read_bytes()).hexdigest() for p in req.reference_images]
    return hashlib.sha1(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


def _note_path(out_dir: Path, index: int) -> Path:
    return out_dir / f"scene_{index:02d}.done.json"


def _mark_finished(provider: VideoProvider, req: SceneRequest, res: SceneResult, out_dir: Path) -> None:
    try:
        note = {"fingerprint": scene_fingerprint(provider, req), "result": res.to_dict()}
        _note_path(out_dir, req.index).write_text(json.dumps(note))
    except OSError:
        log.warning("could not note finished scene %s", req.index, exc_info=True)


def finished_scene(provider: VideoProvider, req: SceneRequest, out_dir: Path) -> SceneResult | None:
    """The clip an earlier run made for this exact request, if it is still on disk."""
    path = _note_path(out_dir, req.index)
    try:
        note = json.loads(path.read_text())
        res = note["result"]
        if note["fingerprint"] != scene_fingerprint(provider, req) or not Path(res["clip_path"]).is_file():
            return None
        return SceneResult(res["index"], res["image_path"], res["clip_path"], usd=0.0, meta=res.get("meta") or {})
    except (OSError, ValueError, KeyError, TypeError):
        return None
