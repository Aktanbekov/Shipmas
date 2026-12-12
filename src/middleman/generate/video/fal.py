"""fal.ai: keyframe image + image-to-video with any fal model (configured in settings.yaml)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from middleman.config import FalSettings
from middleman.generate.video.base import ProviderError, SceneRequest, SceneResult, VideoProvider, download
from middleman.generate.video.higgsfield import _ext


class FalProvider(VideoProvider):
    name = "fal"
    min_clip_s = 3
    max_clip_s = 15

    def __init__(self, cfg: FalSettings, key: str, client: Any | None = None):
        import fal_client

        self.cfg = cfg
        self.client = client or fal_client.SyncClient(key=key, default_timeout=cfg.timeout_s)

    def estimate(self, req: SceneRequest) -> float:
        return (0.0 if req.image_path else self.cfg.image_usd) + self.cfg.video_usd_per_second * req.duration_s

    def _call(self, endpoint: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            return self.client.subscribe(endpoint, arguments=args, client_timeout=self.cfg.timeout_s)
        except Exception as e:  # noqa: BLE001  fal raises several client error types
            raise ProviderError(f"fal {endpoint}: {e}") from e

    def picture(self, prompt: str, out: Path, *, image_endpoint: str | None = None,
                image_args: dict[str, Any] | None = None, key: str = "",
                reference_images: list[Path] | None = None) -> tuple[Path, float]:
        img = self._call(self.cfg.image_endpoint, {"prompt": prompt, **self.cfg.image_args})
        images = img.get("images") or []
        if not images or not images[0].get("url"):
            raise ProviderError(f"fal image returned no url: {str(img)[:300]}")
        url = images[0]["url"]
        return download(url, out.with_suffix("." + _ext(url, "jpg"))), self.cfg.image_usd

    def generate(self, req: SceneRequest, out_dir: Path) -> SceneResult:
        if req.image_path:  # the user's own picture: put it on fal's storage and animate it
            image_path = Path(req.image_path)
            try:
                image_url = self.client.upload_file(image_path)
            except Exception as e:  # noqa: BLE001
                raise ProviderError(f"fal upload: {e}") from e
        else:
            img = self._call(self.cfg.image_endpoint, {"prompt": req.image_prompt, **self.cfg.image_args})
            images = img.get("images") or []
            if not images or not images[0].get("url"):
                raise ProviderError(f"fal image returned no url: {str(img)[:300]}")
            image_url = images[0]["url"]
            image_path = download(image_url, out_dir / f"scene_{req.index:02d}.{_ext(image_url, 'jpg')}")

        duration: Any = str(req.duration_s) if self.cfg.video_duration_as_string else req.duration_s
        vid = self._call(
            self.cfg.video_endpoint,
            {"prompt": req.motion_prompt, self.cfg.video_image_field: image_url, "duration": duration, **self.cfg.video_args},
        )
        video_url = (vid.get("video") or {}).get("url")
        if not video_url:
            raise ProviderError(f"fal video returned no url: {str(vid)[:300]}")
        clip_path = download(video_url, out_dir / f"scene_{req.index:02d}.mp4")
        return SceneResult(req.index, str(image_path), str(clip_path))
