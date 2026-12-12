"""Configuration: secrets from .env, pipeline settings and brand from YAML.

Runtime overrides (changed from Telegram /settings) live in the database and are
applied on top of settings.yaml by `get_settings()`.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def home() -> Path:
    """Project root: $MIDDLEMAN_HOME or the current directory."""
    return Path(os.environ.get("MIDDLEMAN_HOME", Path.cwd())).resolve()


def data_dir() -> Path:
    d = home() / "data"
    d.mkdir(parents=True, exist_ok=True)
    return d


class MissingSecret(RuntimeError):
    pass


def digits(handle: str | None) -> str:
    """A phone handle reduced to its digits (+1 (555) 010-2000 -> 15550102000); emails are lowercased."""
    h = (handle or "").strip()
    if "@" in h:
        return h.lower()
    return "".join(ch for ch in h if ch.isdigit())


class Secrets(BaseSettings):
    model_config = SettingsConfigDict(env_file=None, extra="ignore")

    anthropic_api_key: str | None = None
    elevenlabs_api_key: str | None = None
    apify_token: str | None = None
    hf_api_key: str | None = None  # the complete key copied from open.higgsfield.ai, pasted as-is
    hf_api_key_id: str | None = None  # legacy: separate id + secret, joined with ":" when HF_API_KEY is unset
    hf_api_key_secret: str | None = None
    fal_key: str | None = None
    telegram_bot_token: str | None = None
    telegram_allowed_chat_ids: str = ""
    # iMessage via Linq (server-side only; never logged)
    linq_api_token: str | None = None
    linq_webhook_secret: str | None = None  # whsec_… from the webhook subscription
    linq_api_base_url: str = "https://api.linqapp.com/api/partner/v3"
    linq_phone_number: str | None = None  # the line's public number, for the "Text START" button
    linq_replies_enabled: bool = False  # off until you have texted the line and turn real replies on
    linq_owner_handles: str = ""  # your own number(s): ideas you text also go into the active project
    # Merry Shipmas tracking (separate from Linq credentials)
    ms_ingest_url: str | None = None
    ms_ingest_key: str | None = None
    ms_sender_salt: str = ""
    # Luxor Sandbox (script-check agent)
    luxor_api_key: str | None = None
    luxor_live_runs_per_hour: int = 6

    def owner_handles(self) -> set[str]:
        return {d for d in (digits(h) for h in self.linq_owner_handles.split(",")) if d}

    def allowed_chat_ids(self) -> set[int]:
        out: set[int] = set()
        for part in self.telegram_allowed_chat_ids.replace(" ", "").split(","):
            if part.lstrip("-").isdigit():
                out.add(int(part))
        return out

    def higgsfield_key(self) -> str | None:
        """The Higgsfield credential for `Authorization: Key <credential>`."""
        if self.hf_api_key and self.hf_api_key.strip():
            key = self.hf_api_key.strip().strip("'\"")
            return key[4:].strip() if key.lower().startswith("key ") else key
        if self.hf_api_key_id and self.hf_api_key_secret:
            return f"{self.hf_api_key_id.strip()}:{self.hf_api_key_secret.strip()}"
        return None

    def require(self, *names: str) -> None:
        missing = [n.upper() for n in names if not getattr(self, n)]
        if missing:
            raise MissingSecret(f"Missing in .env: {', '.join(missing)} (see .env.example)")


@lru_cache
def get_secrets() -> Secrets:
    return Secrets(_env_file=home() / ".env")  # type: ignore[call-arg]


# ---------------------------------------------------------------- settings.yaml


# $ per million tokens (input, output), prompts up to 100K tokens. Models not listed use price_*_per_mtok.
MODEL_PRICES: dict[str, tuple[float, float]] = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-opus-5-5": (4.0, 20.0),
}


class LLMSettings(BaseModel):
    model: str = "claude-sonnet-5-5"
    vision_model: str = "claude-sonnet-5-5"  # labels each analyzed competitor video (many small calls)
    effort_vision: str = "low"
    effort_analysis: str = "high"
    effort_script: str = "high"
    prices_per_mtok: dict[str, tuple[float, float]] = Field(default_factory=lambda: dict(MODEL_PRICES))
    price_input_per_mtok: float = 2.0  # models missing from prices_per_mtok
    price_output_per_mtok: float = 10.0

    def prices(self, model: str | None = None) -> tuple[float, float]:
        """(input, output) $ per million tokens for `model` (the main model by default)."""
        return self.prices_per_mtok.get(model or self.model, (self.price_input_per_mtok, self.price_output_per_mtok))


class IngestSettings(BaseModel):
    posts_per_account: int = 100  # first scan: stats of the newest N posts (no video files)
    refresh_posts: int = 30  # later scans: newest N posts (new posts + fresh numbers for recent ones)
    rescrape_after_hours: float = 20  # a scan younger than this is reused (20 h: a daily run still refreshes)
    full_rescan_days: float = 30  # after this long without a scan, fetch posts_per_account again
    comments_per_video: int = 20
    comments_top_n: int = 5  # per account: comments are fetched only for the best N picks that have none yet
    instagram_paid_comments: bool = False  # Instagram listings include comments; buy more only if they have none
    download_via_apify: bool = True  # TikTok: get video files through Apify, for the picked videos only
    instagram_shares: bool = False  # ask Apify for Instagram share counts (paid Apify plans only)
    tiktok_actor: str = "clockworks/tiktok-scraper"
    tiktok_comments_actor: str = "clockworks/tiktok-comments-scraper"
    instagram_actor: str = "apify/instagram-reel-scraper"
    instagram_comments_actor: str = "apify/instagram-comment-scraper"
    apify_usd_per_item_estimate: float = 0.003  # estimates and the budget check; the ledger records Apify's charge
    max_charge_usd_per_run: float = 5.0


class ScoringSettings(BaseModel):
    min_age_days: float = 3
    outlier_threshold: float = 3.0  # viral: views >= this x the account's usual views at the time
    normal_low: float = 0.5
    normal_high: float = 1.5
    min_posts_for_baseline: int = 8
    baseline_window: int = 20  # "usual views" = median of the N posts published closest in time
    resonant_lift: float = 1.8  # hidden gem: engagement >= this x usual for its views...
    resonant_min_reach: float = 0.7  # ...while views are at least this x usual
    engagement_weight: float = 0.5  # ranking = log(views vs usual) + weight x log(engagement vs usual)


class AnalysisSettings(BaseModel):
    # Only these videos per account are downloaded and analyzed; the rest are ranked from their stats alone.
    max_outliers_per_account: int = 6  # viral videos, best first
    max_resonant_per_account: int = 3  # hidden gems: ordinary views, unusual shares/saves/comments
    min_winners_per_account: int = 3  # too few of both: add the best above-average videos
    max_normals_per_account: int = 5  # typical videos to compare the winners with
    vision_frames: int = 8
    transcribe: bool = True
    stt_usd_per_hour: float = 0.40
    keep_media: bool = False  # delete competitor videos after analysis (keep only features)


class CastMember(BaseModel):
    """A fixed person for a look: the same face in every video, kept by sending their character sheet to the
    image model as a reference picture."""

    key: str
    name: str  # how scripts and picture prompts call them; never said in the voiceover or shown as text
    look: str  # face, hair, clothes and details to always show
    sheet: str  # their character sheet picture, relative to the project root (MIDDLEMAN_HOME)

    def sheet_path(self) -> Path:
        p = Path(self.sheet)
        return p if p.is_absolute() else home() / p


class VisualStyle(BaseModel):
    """A look the user can pick per video. Picture prompts start with `prompt`; empty = the brand's visual_style."""

    key: str
    label: str
    prompt: str = ""
    image_endpoint: str | None = None  # Higgsfield image model; None = providers.higgsfield.image_endpoint
    image_args: dict[str, Any] = Field(default_factory=dict)
    motion_hint: str = ""  # added to every animation prompt
    max_prompt_chars: int | None = None  # the image model's prompt limit (longer prompts are condensed)
    # The only people in this look's videos. Their sheets go to the image model as references (image_urls), so
    # image_endpoint must be a model that takes them; the brand's own character rules are not used.
    cast: list[CastMember] = Field(default_factory=list)


def _default_styles() -> list[VisualStyle]:
    z = {"image_endpoint": "z-image/turbo", "image_args": {"aspect_ratio": "9:16", "resolution": "1k"},
         "max_prompt_chars": 800}
    return [
        VisualStyle(key="realistic", label="📷 Realistic"),
        VisualStyle(key="cartoon3d", label="🧸 3D cartoon", **z,
                    prompt="3D animated movie still, Pixar-like stylized characters with big expressive eyes, soft "
                           "global illumination, vibrant saturated colors, cute rounded proportions",
                    motion_hint="Smooth 3D animated-film motion; keep the stylized 3D cartoon look."),
        VisualStyle(key="lowpoly", label="🟩 Low-poly 3D", **z,
                    prompt="low-poly 3D render, simple geometric faceted shapes, flat shading, toy-like miniature "
                           "diorama world, soft pastel daylight, clean game art look",
                    motion_hint="Simple game-like low-poly animation; keep the faceted low-poly look."),
        VisualStyle(key="pixel", label="👾 Pixel art", **z,
                    prompt="16-bit pixel art, retro video game scene, crisp visible pixels, limited bright palette",
                    motion_hint="Retro video game animation; keep crisp pixel art, no realistic detail."),
    ]


class GenerationSettings(BaseModel):
    videos_per_run: int = 1
    video_provider: Literal["higgsfield", "fal", "stub"] = "higgsfield"
    daily_budget_usd: float = 15.0
    min_scenes: int = 4
    max_scenes: int = 7
    target_duration_s: int = 30
    min_clip_s: int = 3
    max_clip_s: int = 10
    parallel_scenes: int = 3
    styles: list[VisualStyle] = Field(default_factory=_default_styles)
    default_style: str = "realistic"
    # Speaking pace (words a minute) for the word budget, until enough videos in that language have been voiced
    # to measure it (pipeline.speaking_pace). Languages with long words (Russian, Kyrgyz) fit fewer per minute.
    speaking_wpm: dict[str, float] = Field(default_factory=lambda: {"en": 160.0})
    speaking_wpm_default: float = 140.0
    pause_s: float = 0.25  # time added for each written pause "..."
    # Where scene pictures come from: "ai" = the video provider's image model; "chatgpt" = the bot sends you one
    # prompt per scene, you make the pictures in ChatGPT and send them back, and the provider only animates them.
    picture_source: Literal["ai", "chatgpt"] = "ai"

    def style(self, key: str | None) -> VisualStyle | None:
        return next((v for v in self.styles if v.key == key), None)

    def wpm_for(self, language: str | None) -> float:
        return self.speaking_wpm.get(language or "", self.speaking_wpm_default)


class VoiceOption(BaseModel):
    """A voice the user can pick per video. The script is written in its language."""

    key: str
    label: str
    voice_id: str
    language: str  # ISO code, e.g. ru, ky
    model_id: str | None = None  # ElevenLabs model; None = voice.model_id


LANGUAGE_NAMES = {"ru": "Russian", "ky": "Kyrgyz", "kk": "Kazakh", "uz": "Uzbek", "en": "English"}


def _default_voices() -> list[VoiceOption]:
    return [
        VoiceOption(key="ru_m", label="🇷🇺 Russian · male", voice_id="3EuKHIEZbSzrHGNmdYsx", language="ru"),
        VoiceOption(key="ru_f", label="🇷🇺 Russian · female", voice_id="gelrownZgbRhxH6LI78J", language="ru"),
        VoiceOption(key="ky", label="🇰🇬 Kyrgyz", voice_id="Bh9UAT9q8DXHyT4conoC", language="ky",
                    model_id="eleven_v3"),
    ]


class VoiceSettings(BaseModel):
    voices: list[VoiceOption] = Field(default_factory=_default_voices)
    model_id: str = "eleven_multilingual_v2"
    stt_model_id: str = "scribe_v2"
    usd_per_1k_chars: float = 0.20
    tail_s: float = 0.6

    def option(self, key: str | None) -> VoiceOption | None:
        return next((v for v in self.voices if v.key == key), None)


class HiggsfieldSettings(BaseModel):
    base_url: str = "https://api.higgsfield.ai"
    image_endpoint: str = "higgsfield-ai/soul/v2/standard"
    image_args: dict[str, Any] = Field(default_factory=lambda: {"aspect_ratio": "9:16", "resolution": "1080p"})
    video_endpoint: str = "kling-video/v3.0/std/image-to-video"
    video_args: dict[str, Any] = Field(default_factory=lambda: {"sound": "off"})
    # Used when /estimate returns a price description instead of a number (Kling 3.0 does).
    image_usd: float = 0.01
    video_usd_per_second: float = 0.0714
    poll_interval_s: float = 4
    timeout_s: float = 900


class FalSettings(BaseModel):
    image_endpoint: str = "fal-ai/flux/dev"
    image_args: dict[str, Any] = Field(default_factory=lambda: {"image_size": "portrait_16_9", "num_images": 1})
    video_endpoint: str = "fal-ai/kling-video/v3/standard/image-to-video"
    video_image_field: str = "start_image_url"
    video_duration_as_string: bool = True
    video_args: dict[str, Any] = Field(default_factory=lambda: {"generate_audio": False})
    image_usd: float = 0.025
    video_usd_per_second: float = 0.084
    timeout_s: float = 900


class ProviderSettings(BaseModel):
    higgsfield: HiggsfieldSettings = Field(default_factory=HiggsfieldSettings)
    fal: FalSettings = Field(default_factory=FalSettings)


class RenderSettings(BaseModel):
    width: int = 1080
    height: int = 1920
    fps: int = 30
    max_mb: float = 48
    music_dir: str = "data/music"
    music_volume: float = 0.12
    font_path: str | None = None
    caption_highlight_color: str = "#FFE600"


class ScheduleSettings(BaseModel):
    enabled: bool = False
    time: str = "09:00"
    timezone: str = "UTC"


class CarouselSettings(BaseModel):
    """Carousel posts (generate/carousel.py)."""

    min_slides: int = 5  # content slides, plus the cover and the call-to-action slide
    max_slides: int = 8  # winning carousels list 8 items (private/carousel-design-study.md)
    # chatgpt: the bot sends one ChatGPT prompt per slide (the whole slide: picture, text and layout) and you send the
    # slides back; drawn: an AI picture per slide and the text drawn here (no waiting)
    design: Literal["chatgpt", "drawn"] = "chatgpt"
    pictures: Literal["all", "cover", "none"] = "all"  # drawn design: AI pictures on every slide, the cover, or none
    # (a project's real photos, from 📸 Real photos, replace AI pictures where the writer finds they fit)
    picture_share: float = 0.5  # share of a content slide's height taken by its picture
    width: int = 1080
    height: int = 1350  # Instagram's 4:5
    background: str = "#0E1A2B"
    text_color: str = "#FFFFFF"
    accent: str = "#FFD23F"
    muted: str = "#8A97AB"
    picture_usd: float = 0.015  # per picture, for the budget check and estimates (Soul ~$0.006, Z-Image ~$0.015)
    text_usd: float = 0.06  # Claude, per carousel


class DiscoverySettings(BaseModel):
    """Finding competitors automatically (discover.py)."""

    enabled: bool = True  # inside the weekly autopilot run
    every_days: int = 30
    max_competitors: int = 10  # stop looking once the project has this many
    max_new_per_run: int = 3  # added automatically per search; the rest are suggestions
    auto_add_score: int = 8  # only clear competitors (0-10) are added without asking
    min_score: int = 6  # below this an account is not suggested at all
    search_terms: int = 6
    results_per_term: int = 10
    max_judged: int = 40
    max_probed: int = 6  # activity checks (newest reels) for the most likely ones
    probe_posts: int = 12
    min_followers: int = 300
    active_within_days: int = 45


class AutopilotSettings(BaseModel):
    """The weekly content plan: ideas -> plan -> videos -> review pack -> posting reminders."""

    enabled: bool = False
    project_id: int | None = None  # which project it plans for; None = the active one
    day: str = "sun"  # when the week's videos are made (mon..sun)
    time: str = "18:00"
    timezone: str = "Asia/Bishkek"
    reels_per_week: int = 4
    voices: list[str] = Field(default_factory=lambda: ["ky", "ru_m"])  # languages to post in (voice keys)
    pair_languages: bool = True  # each idea is made in every voice, posted a few days apart
    post_days: list[str] = Field(default_factory=lambda: ["mon", "tue", "thu", "sat"])
    post_time: str = "19:00"
    # chatgpt: the week's scripts are written and voiced, then the bot sends you the ChatGPT prompts and waits for your
    # pictures (carousels: whole slides) before anything is animated; ai: the image model makes them, no waiting
    picture_source: str = "chatgpt"
    refresh_competitors: bool = True  # scan competitors for new hits before planning (cheap refresh)
    max_series_per_week: int = 1
    min_score: float = 0.35  # ideas below this are not planned
    replace_rejected: bool = True  # a rejected video is remade from the next idea
    max_attempts: int = 2  # tries per video before the slot is marked failed
    carousels_per_week: int = 2
    carousel_days: list[str] = Field(default_factory=lambda: ["wed", "sun"])
    carousel_time: str = "13:00"


class ImessageSettings(BaseModel):
    """The iMessage assistant: a light model chats and picks actions; scripts are still written by llm.model."""

    agent: bool = True  # False: fixed-phrase idea list only (no Claude)
    chat_model: str = "claude-haiku-5-5"
    chat_effort: str = "low"
    history_messages: int = 16  # recent texts the assistant remembers per chat
    history_hours: int = 48  # older texts are forgotten (and deleted)
    max_tool_rounds: int = 6  # tool calls per incoming text, at most
    guest_allowance_usd: float = 2.0  # what each person who isn't the owner may spend, in total (setup + one video)
    guest_daily_cap_usd: float = 10.0  # what all guests together may spend per day (UTC)
    confirm_above_usd: float = 0.2  # paid steps above this are quoted first and need a yes in a later text
    max_video_mb: int = 95  # Linq takes up to 100 MB; bigger videos are re-encoded smaller first
    # "Cooking" notes while people wait: a reply slower than cooking_after_s gets a short "🍳 Cooking…" text first,
    # and a long job (a video) texts "Still cooking: <step>" after cooking_every_s, then after twice as long each time.
    cooking_after_s: float = 4.0  # 0 = off
    cooking_every_s: float = 180.0  # 0 = off
    # The line's iMessage contact card: the name and photo people see (the Shipmas mascot: web/pages/contact-card.jpg).
    # Set it on Linq with `middleman contact-card`; after a reply the card is sent into the chat, at most once a day.
    contact_card_name: str = "Shipmas"
    contact_card_image_url: str = "https://shipmas-imessage.fly.dev/contact-card.jpg"
    share_contact_card: bool = True
    # every iMessage video is about this long (a bit shorter or longer is fine): 3-4 short scenes
    video_seconds: int = 12
    # guided first run: the sample looks a new user picks from, and the niche search for "what's working"
    setup_looks: list[str] = Field(default_factory=lambda: ["ugc", "pixel", "cartoon3d"])
    niche_queries: int = 4
    niche_results_per_query: int = 6
    niche_show: int = 3


class Settings(BaseModel):
    imessage: ImessageSettings = Field(default_factory=ImessageSettings)
    llm: LLMSettings = Field(default_factory=LLMSettings)
    ingest: IngestSettings = Field(default_factory=IngestSettings)
    scoring: ScoringSettings = Field(default_factory=ScoringSettings)
    analysis: AnalysisSettings = Field(default_factory=AnalysisSettings)
    generation: GenerationSettings = Field(default_factory=GenerationSettings)
    voice: VoiceSettings = Field(default_factory=VoiceSettings)
    providers: ProviderSettings = Field(default_factory=ProviderSettings)
    render: RenderSettings = Field(default_factory=RenderSettings)
    schedule: ScheduleSettings = Field(default_factory=ScheduleSettings)
    autopilot: AutopilotSettings = Field(default_factory=AutopilotSettings)
    discovery: DiscoverySettings = Field(default_factory=DiscoverySettings)
    carousel: CarouselSettings = Field(default_factory=CarouselSettings)


# Settings that can be changed at runtime from Telegram, with their types.
RUNTIME_KEYS: dict[str, type] = {
    "generation.video_provider": str,
    "generation.daily_budget_usd": float,
    "generation.videos_per_run": int,
    "generation.picture_source": str,
    "scoring.outlier_threshold": float,
    "autopilot.enabled": bool,
    "autopilot.reels_per_week": int,
    "autopilot.project_id": int,
    "autopilot.carousels_per_week": int,
    "autopilot.picture_source": str,
}


class Brand(BaseModel):
    """What the script writer knows about the startup. Facts the videos may state live in `proof_points`;
    everything else steers tone and topics but is not to be presented as a claim."""

    name: str = Field("Your Startup", description="Brand name as it should be written and spoken")
    one_liner: str = Field("", description="What it is in one sentence, as a customer would understand it")
    product: str = Field("", description="What the product does and how, 2-4 sentences, plain words")
    audience: str = Field("", description="Who the videos are for: role, situation, age range")
    pains: list[str] = Field(default_factory=list, description="Problems/frustrations the audience has, in their words")
    value_props: list[str] = Field(default_factory=list, description="Main benefits, most important first")
    proof_points: list[str] = Field(
        default_factory=list,
        description="Concrete facts the videos may state as true: features, numbers, pricing, results. Nothing invented.",
    )
    content_angles: list[str] = Field(default_factory=list, description="Topics/angles worth making videos about")
    tone: str = Field("", description="Voice and personality, e.g. 'confident, friendly, no jargon'")
    language: str = Field("en", description="Language of voiceover and captions (ISO code, e.g. en, ru)")
    cta: str = Field("", description="What viewers should do at the end")
    do: list[str] = Field(default_factory=list, description="Things the videos should do")
    dont: list[str] = Field(default_factory=list, description="Things the videos must never do or claim")
    visual_style: str = Field("", description="Look of the AI visuals: setting, lighting, colours, people")
    recurring_character: str | None = Field(None, description="A presenter/mascot to keep consistent, or null")
    characters: str = Field("", description="How people in the videos look: who they are, clothing, details to "
                                            "always show (e.g. national dress, flag t-shirts)")
    website: str | None = Field(None, description="The brand's own website (allowed to appear in videos)")
    own_handles: list[str] = Field(default_factory=list, description="The brand's own social @handles (allowed)")
    voice_id: str = Field("JBFqnCBsd6RMkjVDRZzb", description="ElevenLabs voice id")

    def is_template(self) -> bool:
        return self.name in ("", "Your Startup") or not (self.product or self.one_liner)


def _load_yaml(name: str) -> dict[str, Any]:
    path = home() / "config" / name
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text()) or {}


def load_file_settings() -> Settings:
    return Settings.model_validate(_load_yaml("settings.yaml"))


def apply_overrides(settings: Settings, overrides: dict[str, Any]) -> Settings:
    s = settings.model_copy(deep=True)
    for dotted, value in overrides.items():
        if dotted not in RUNTIME_KEYS:
            continue
        section, key = dotted.split(".", 1)
        setattr(getattr(s, section), key, RUNTIME_KEYS[dotted](value))
    # re-validate so Literal fields reject bad values
    return Settings.model_validate(s.model_dump())


def get_settings() -> Settings:
    """settings.yaml + runtime overrides stored in the DB."""
    from middleman.db import get_runtime_overrides  # local import: db imports config

    return apply_overrides(load_file_settings(), get_runtime_overrides())


def load_brand() -> Brand:
    return Brand.model_validate(_load_yaml("brand.yaml"))


def load_seed_accounts() -> list[dict[str, str]]:
    data = _load_yaml("accounts.yaml")
    out = []
    for item in data.get("accounts") or []:
        platform = str(item.get("platform", "")).lower().strip()
        handle = str(item.get("handle", "")).lstrip("@").strip()
        if platform in {"tiktok", "instagram"} and handle:
            out.append({"platform": platform, "handle": handle})
    return out
