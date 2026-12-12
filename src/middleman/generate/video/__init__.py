from __future__ import annotations

from middleman.config import MissingSecret, Settings, get_secrets
from middleman.generate.video.base import SceneRequest, SceneResult, VideoProvider, generate_scenes

__all__ = ["SceneRequest", "SceneResult", "VideoProvider", "generate_scenes", "get_provider", "PROVIDERS"]

PROVIDERS = ("higgsfield", "fal", "stub")


def get_provider(name: str, settings: Settings) -> VideoProvider:
    secrets = get_secrets()
    if name == "higgsfield":
        from middleman.generate.video.higgsfield import HiggsfieldProvider

        key = secrets.higgsfield_key()
        if not key:
            raise MissingSecret("Missing in .env: HF_API_KEY (paste the key copied from open.higgsfield.ai as-is)")
        return HiggsfieldProvider(settings.providers.higgsfield, key)
    if name == "fal":
        from middleman.generate.video.fal import FalProvider

        secrets.require("fal_key")
        return FalProvider(settings.providers.fal, secrets.fal_key)  # type: ignore[arg-type]
    if name == "stub":
        from middleman.generate.video.stub import StubProvider

        return StubProvider()
    raise ValueError(f"unknown video provider {name!r}; choose one of {PROVIDERS}")
