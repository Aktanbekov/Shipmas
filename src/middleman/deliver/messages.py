"""Text formatting for Telegram (HTML parse mode) - pure functions, easy to test."""

from __future__ import annotations

import math
import re
from html import escape
from typing import Any

from middleman.config import Settings
from middleman.models import Generation

LIMIT = 4000


def split(text: str, limit: int = LIMIT) -> list[str]:
    """Split on paragraph/line boundaries so no chunk exceeds `limit` characters."""
    chunks, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(cur) + len(line) + 1 > limit:
            chunks.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        chunks.append(cur)
    return chunks


def md_to_html(md: str) -> str:
    """Tiny markdown -> Telegram HTML (headings, bold, italics, bullets)."""
    out = []
    for line in md.split("\n"):
        line = escape(line)
        m = re.match(r"^#{1,6}\s+(.*)$", line)
        if m:
            out.append(f"<b>{m.group(1)}</b>")
            continue
        line = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", line)
        line = re.sub(r"(?<!\w)_(.+?)_(?!\w)", r"<i>\1</i>", line)
        line = re.sub(r"^(\s*)- ", r"\1• ", line)
        out.append(line)
    return "\n".join(out)


def _n(x: float | int | None) -> str:
    if x is None:
        return "?"
    if x >= 1_000_000:
        return f"{x / 1_000_000:.1f}M"
    if x >= 1_000:
        return f"{x / 1_000:.1f}k"
    return f"{x:.0f}"


def _badge(p: dict[str, Any]) -> str:
    reach, eng = p.get("outlier_score"), p.get("engagement")
    if p.get("kind") == "hidden gem" and eng:
        return f"💎 {eng:.1f}× engagement"
    icon = "🔥" if p.get("kind") == "viral" else "⬆️"
    return f"{icon} {reach:.1f}× views" if reach else icon


def analysis_report(reports: list[dict[str, Any]]) -> str:
    if not reports:
        return "No accounts were analyzed."
    lines = ["<b>Competitor report</b>"]
    for r in reports:
        t = r.get("tiers", {})
        extra = f" · {t['young']} too new to judge" if t.get("young") else ""
        lines.append(
            f"\n<b>{PLATFORM_LABELS.get(r['platform'], escape(r['platform']))} @{escape(r['handle'])}</b>: "
            f"usually {_n(r.get('median_views'))} views · {t.get('outlier', 0)} viral · "
            f"{t.get('resonant', 0)} hidden gems{extra}"
        )
        for p in r.get("top", []):
            hook = (p.get("vision") or {}).get("hook_type", "")
            fmt = (p.get("vision") or {}).get("format", "")
            label = " · ".join(x for x in [hook, fmt] if x)
            lines.append(
                f"• <a href=\"{escape(p['url'])}\">{_badge(p)}</a> · {_n(p['views'])} views"
                + (f" — {escape(label)}" if label else "")
            )
    lines.append("\n🔥 viral: far more views than their usual at the time\n"
                 "💎 hidden gem: usual views, but far more shares, saves or comments than usual\n"
                 "⬆️ above average")
    return "\n".join(lines)


def generation_details(gen: Generation) -> str:
    s = gen.script or {}
    tags = " ".join(f"#{h}" for h in s.get("hashtags", []))
    caption = f"{s.get('caption', '')}\n\n{tags}".strip()
    rules = "\n".join(f"• {escape(r)}" for r in s.get("rules_applied", [])[:6])
    source = s.get("remake_of")
    return "\n".join(
        [
            f"<b>{escape(s.get('title', 'Video'))}</b>  (#{gen.id}, {escape(gen.provider)})",
            *([f"Remake of <a href=\"{escape(source)}\">this video</a>"] if source else []),
            "",
            "<b>Caption</b> (tap to copy):",
            f"<pre>{escape(caption)}</pre>",
            f"<b>Cover text:</b> {escape(s.get('cover_text', ''))}",
            f"<b>Sound to add in-app:</b> {escape(s.get('suggested_sound', '') or 'voiceover only')}",
            f"<b>Format:</b> {escape(s.get('format_name', ''))}",
            "",
            "<b>Kept from the original</b>" if source else "<b>Playbook rules applied</b>",
            rules or "—",
            "",
            "Reminder: turn on the AI-generated content label when posting.",
            f"Cost: ${gen.cost_usd:.2f}",
        ]
    )


def settings_text(s: Settings, spent_today: float) -> str:
    g = s.generation
    return "\n".join(
        [
            "<b>Settings</b>",
            f"Video provider: <b>{g.video_provider}</b>",
            "Pictures: <b>" + ("you make them in ChatGPT (the bot sends the prompts)" if g.picture_source == "chatgpt"
                               else "made by the provider's image model") + "</b>",
            f"Daily budget: <b>${g.daily_budget_usd:.0f}</b> (spent today ${spent_today:.2f})",
            f"Videos per run: <b>{g.videos_per_run}</b>",
            f"Outlier threshold: <b>{s.scoring.outlier_threshold:.1f}x</b> account median",
        ]
    )


def cost_text(today: dict[str, float], week: dict[str, float]) -> str:
    def block(title: str, d: dict[str, float]) -> list[str]:
        total = sum(d.values())
        rows = [f"  {k}: ${v:.2f}" for k, v in sorted(d.items(), key=lambda kv: -kv[1])]
        return [f"<b>{title}: ${total:.2f}</b>", *(rows or ["  nothing yet"])]

    return "\n".join(block("Today", today) + [""] + block("Last 7 days", week))


# ================================================================== menu + guided flows

BTN_VIDEO = "🎬 New video"
BTN_ANALYZE = "🔍 Analyze"
BTN_COMPETITORS = "👥 Competitors"
BTN_PLAYBOOK = "📋 Playbook"
BTN_STATUS = "📊 Status"
BTN_SETTINGS = "⚙️ Settings"
BTN_HELP = "❓ Help"
BTN_PROJECTS = "🗂 Projects"
BTN_AUTOPILOT = "🤖 Autopilot"
MENU_ROWS = [[BTN_AUTOPILOT, BTN_VIDEO, BTN_ANALYZE], [BTN_COMPETITORS, BTN_PLAYBOOK, BTN_PROJECTS], [BTN_STATUS, BTN_SETTINGS, BTN_HELP]]

PROVIDER_LABELS = {"higgsfield": "Higgsfield", "fal": "fal.ai", "stub": "Free test"}
PLATFORM_LABELS = {"tiktok": "TikTok", "instagram": "Instagram"}

OWN_PROMPT = {
    "script": "📜 <b>Send your script</b> as one message: just the words to be spoken. Notes in [brackets] become "
              "pictures, not speech. Your words stay as written; I split them into scenes and write a picture for "
              "each. You read it before anything is paid for.",
    "idea": "💡 <b>Send your idea</b>: a few sentences or rough notes. What it's about, who it's for, the story or the "
            "call to action you want. I write the script from it with the usual hook → payoff structure.",
}
OWN_VOICE = {
    "script": "Got it. Which voice? Pick the one in your script's language (another language translates it).",
    "idea": "Got it. Which voice? The script is written in its language.",
}

REJECT_REASONS = ["Weak hook", "Bad visuals", "Voice", "Script / message", "Too slow or long", "Off-brand"]

SCRIPT_VOICE_USD = 0.5  # script (Claude) + voiceover (ElevenLabs), with margin
# Assumptions behind the analysis estimate (measured on 12 competitor reels on 2026-12-03).
VIDEO_SECONDS = 70  # median competitor video length (transcription)
VISION_TOKENS = (4_800, 450)  # one video's labeling: input (8 frames + transcript + schema), output
PLAYBOOK_TOKENS = (20_000, 15_000)  # one playbook: input (stats + examples), output (rules + thinking)
REFRESH_NEW_SHARE = 0.3  # on later analyses most picked videos were already analyzed (and are not paid again)


def menu_action(text: str) -> str | None:
    """Map a main-menu button (or the same words typed by hand) to an action name."""
    words = re.sub(r"[^a-z ]", "", text.lower()).strip()
    table = {
        "new video": "video", "video": "video", "analyze": "analyze", "competitors": "competitors",
        "playbook": "playbook", "status": "status", "settings": "settings", "help": "help", "menu": "home",
        "costs": "costs", "cost": "costs", "projects": "projects", "project": "projects",
        "autopilot": "autopilot", "ideas": "ideas",
    }
    return table.get(words)


_TIKTOK = re.compile(r"tiktok\.com/@([A-Za-z0-9_.]{2,24})", re.I)
_INSTAGRAM = re.compile(r"instagram\.com/([A-Za-z0-9_.]{1,30})/?(?:[?#].*)?$", re.I)
_INSTAGRAM_NOT_PROFILE = {"p", "reel", "reels", "tv", "stories", "explore", "accounts", "direct"}
_HANDLE = re.compile(r"^@?([A-Za-z0-9_.]{2,30})$")


def parse_profile(text: str) -> tuple[str | None, str] | None:
    """Read a competitor from a profile link or a bare @handle.

    Returns (platform, handle); platform is None for a bare handle. None if it is neither.
    """
    t = text.strip()
    m = _TIKTOK.search(t)
    if m:
        return "tiktok", m.group(1)
    m = _INSTAGRAM.search(t.split("?")[0].rstrip("/") + "/")
    if m and m.group(1).lower() not in _INSTAGRAM_NOT_PROFILE:
        return "instagram", m.group(1)
    if "/" in t or " " in t:
        return None
    m = _HANDLE.match(t)
    return (None, m.group(1)) if m else None


def estimate_video_usd(s: Settings, dry: bool = False, *, scene_s: list[float] | None = None) -> float:
    """Rough cost of one video. Before the script exists the usual length and scene count are assumed; for a draft
    pass its scenes' speech lengths (each clip is billed by the second, rounded up, at least min_clip_s)."""
    g = s.generation
    provider = "stub" if dry else g.video_provider
    if provider == "stub":
        return SCRIPT_VOICE_USD
    p = s.providers.higgsfield if provider == "higgsfield" else s.providers.fal
    if scene_s:
        scenes: float = len(scene_s)
        seconds = float(sum(min(max(math.ceil(x), g.min_clip_s), g.max_clip_s) for x in scene_s))
    else:
        scenes = (g.min_scenes + g.max_scenes) / 2
        seconds = g.target_duration_s * 1.2  # clips are rounded up to the provider's allowed durations
    pictures = 0.0 if g.picture_source == "chatgpt" else scenes * p.image_usd  # ChatGPT pictures cost nothing here
    return SCRIPT_VOICE_USD + seconds * p.video_usd_per_second + pictures


def _video_seconds(s: Settings, scene_s: list[float] | None) -> str:
    """'about 81 s of video, $0.07 a second' for the preview's cost line."""
    g = s.generation
    if not scene_s or g.video_provider == "stub":
        return "placeholder visuals"
    p = s.providers.higgsfield if g.video_provider == "higgsfield" else s.providers.fal
    secs = sum(min(max(math.ceil(x), g.min_clip_s), g.max_clip_s) for x in scene_s)
    return f"{len(scene_s)} clips, {secs} s of video at ${p.video_usd_per_second:.2f} a second"


def pictures_intro(gen: Generation, n: int) -> str:
    title = escape((gen.script or {}).get("title", ""))
    if gen.kind == "carousel":
        photos = sum(1 for x in (gen.script or {}).get("design_photos") or {})
        return (
            f"🖼 <b>Carousel #{gen.id}: {title}</b>\n"
            f"Make these {n} slides in ChatGPT and send them here in order (one message each, or as an album). "
            "Each prompt is the whole slide: picture, text and layout.\n"
            "• Use <b>one new ChatGPT chat</b> for all of them, so every slide has the same design.\n"
            "• Check the text on each slide before sending it: if a word is misspelled, ask ChatGPT to fix only "
            "that word.\n"
            + (f"• {photos} slide{'s' if photos != 1 else ''} use one of your real photos: it comes right before "
               "its prompt. Attach it in ChatGPT together with the prompt.\n" if photos else "")
            + "• Tap a prompt to copy it. To redo one slide, send it with the slide number as the caption "
            "(e.g. <code>3</code>).\n"
            "• Send as a file for full quality (JPG, PNG or WebP); photos work too.\n"
            "When the last slide is in, the carousel comes back for approval."
        )
    return (
        f"🖼 <b>Pictures for #{gen.id}: {title}</b>\n"
        f"Make these {n} pictures in ChatGPT and send them here, in order (one message each, or as an album).\n"
        "• Make them all in <b>one ChatGPT chat</b>, so the people look the same in every scene.\n"
        "• Tap a prompt to copy it. To redo one scene, send its picture with the scene number as the caption "
        "(e.g. <code>3</code>).\n"
        "• Send as a photo, or as a file for full quality (JPG, PNG or WebP).\n"
        "Nothing is spent until all pictures are in; then the video is made by itself."
    )


def picture_prompt(k: int, prompt: str, what: str = "Scene") -> str:
    return f"<b>{what} {k}</b>\n<code>{escape(prompt)}</code>"


def _llm_usd(s: Settings, model: str, tokens: tuple[int, int]) -> float:
    price_in, price_out = s.llm.prices(model)
    return tokens[0] / 1e6 * price_in + tokens[1] / 1e6 * price_out


def estimate_analysis_usd(plan: list[dict[str, Any]], s: Settings, playbook_current: bool = False) -> float:
    """Rough cost of analyzing these competitors + writing the playbook.

    `plan` is pipeline.scan_plan(): per account the scan it needs ("new" / "refresh" / "reuse") and how many of its
    videos were analyzed before. Scanning costs per post; only the picked videos are downloaded and labeled.
    `playbook_current`: the latest playbook covers exactly these competitors, so it is kept when nothing is new.
    """
    ing, an = s.ingest, s.analysis
    item = ing.apify_usd_per_item_estimate
    per_video = VIDEO_SECONDS / 3600 * an.stt_usd_per_hour + _llm_usd(s, s.llm.vision_model, VISION_TOKENS)
    picks = an.max_outliers_per_account + an.max_resonant_per_account + an.max_normals_per_account
    nothing_new = playbook_current and all(a.get("scan") == "reuse" and a.get("analyzed") for a in plan)
    total = 0.0 if nothing_new else _llm_usd(s, s.llm.model, PLAYBOOK_TOKENS)
    for acc in plan:
        scan = acc.get("scan", "new")
        posts = {"new": ing.posts_per_account, "refresh": ing.refresh_posts}.get(scan, 0)
        if not acc.get("analyzed"):
            videos = picks
        else:
            videos = 0 if scan == "reuse" else math.ceil(picks * REFRESH_NEW_SHARE)
        tiktok = acc.get("platform") == "tiktok"
        total += posts * item + videos * (per_video + (2 * item if tiktok else 0))  # TikTok: file fetch per video
        if tiktok and videos:
            total += ing.comments_top_n * ing.comments_per_video * item
    return total


def home_text(*, n_accounts: int, playbook: Any, s: Settings, spent_today: float, job: str | None,
              project: str = "", brand_ready: bool = True) -> str:
    g = s.generation
    book = f"v{playbook.version} ({len((playbook.content or {}).get('rules', []))} rules)" if playbook else "none yet"
    lines = [
        f"<b>🗂 {escape(project)}</b>" if project else "<b>Middleman</b>",
        f"Brand profile: <b>{'ready' if brand_ready else 'not described yet'}</b>",
        f"Competitors: <b>{n_accounts}</b>",
        f"Playbook: <b>{book}</b>",
        f"Video maker: <b>{PROVIDER_LABELS.get(g.video_provider, g.video_provider)}</b>",
        f"Spent today: <b>${spent_today:.2f}</b> of ${g.daily_budget_usd:.0f}",
    ]
    if job:
        lines.append(f"\n⏳ Working on: <b>{escape(job)}</b>")
    elif not brand_ready:
        lines.append("\n<b>Next step:</b> describe the startup so the scripts are about it. Tap 📝 below.")
    elif n_accounts == 0:
        lines.append(f"\n<b>Next step:</b> add competitors. Tap {BTN_COMPETITORS} or just paste a TikTok/Instagram profile link.")
    elif playbook is None:
        lines.append(f"\n<b>Next step:</b> tap {BTN_ANALYZE} to learn what makes their videos go viral.")
    else:
        lines.append(f"\n<b>Next step:</b> tap {BTN_VIDEO}.")
    return "\n".join(lines)


def accounts_text(accounts: list[Any]) -> str:
    if not accounts:
        return ("<b>Competitors</b>\nNone yet.\n\nTap <b>➕ Add competitor</b>, or paste a profile link "
                "(tiktok.com/@name or instagram.com/name) anytime.")
    lines = ["<b>Competitors</b>"]
    for a in accounts:
        med = f" · median {_n(a.median_views)} views" if a.median_views else " · not analyzed yet"
        lines.append(f"• {PLATFORM_LABELS.get(a.platform, a.platform)} @{escape(a.handle)}{med}")
    lines.append("\nTap ❌ next to a name to remove it.")
    return "\n".join(lines)


def video_confirm_text(n: int, s: Settings, spent_today: float) -> str:
    real, test = estimate_video_usd(s) * n, estimate_video_usd(s, dry=True) * n
    left = s.generation.daily_budget_usd - spent_today
    prov = PROVIDER_LABELS.get(s.generation.video_provider, s.generation.video_provider)
    plural = "s" if n > 1 else ""
    lines = [
        f"<b>Make {n} video{plural}</b>",
        f"✍️ First the script{plural} (≈ ${SCRIPT_USD * n:.2f}) for you to read and edit. "
        "Pick the voice: the script is written in its language.",
        f"Then per video: 🎬 <b>Real</b> ({prov}) ≈ ${real / n:.2f}, or 🧪 <b>Test</b> ≈ ${test / n:.2f} "
        "(real script and voice, placeholder visuals).",
        f"\nBudget left today: ${left:.2f}",
    ]
    if real > left:
        lines.append("⚠️ The real version may go over today's budget. Raise it in ⚙️ Settings or try the test run.")
    return "\n".join(lines)


def estimate_scan_usd(plan: list[dict[str, Any]], s: Settings) -> float:
    """Cost of scanning and ranking (stats only, nothing downloaded). `plan`: pipeline.scan_plan()."""
    per_post = s.ingest.apify_usd_per_item_estimate
    return sum({"new": s.ingest.posts_per_account, "refresh": s.ingest.refresh_posts}.get(a.get("scan", "new"), 0)
               for a in plan) * per_post


SCRIPT_USD = 0.06  # one script from Claude (remake or edit)


def estimate_remake_usd(s: Settings, *, analyzed: bool, platform: str = "instagram", dry: bool = False,
                        script_only: bool = False) -> float:
    """Studying the picked video (unless done before) + making our version (or only its script)."""
    study = 0.0
    if not analyzed:
        study = VIDEO_SECONDS / 3600 * s.analysis.stt_usd_per_hour + _llm_usd(s, s.llm.vision_model, VISION_TOKENS)
        study += 2 * s.ingest.apify_usd_per_item_estimate if platform == "tiktok" else 0
    return study + (SCRIPT_USD if script_only else estimate_video_usd(s, dry=dry))


def analyze_confirm_text(plan: list[dict[str, Any]], s: Settings, spent_today: float) -> str:
    """`plan`: pipeline.scan_plan() for the chosen competitors."""
    est = estimate_scan_usd(plan, s)
    left = s.generation.daily_budget_usd - spent_today
    names = [p["handle"] for p in plan]
    who = ", ".join(f"@{escape(n)}" for n in names[:6]) + (f" +{len(names) - 6} more" if len(names) > 6 else "")
    lines = [
        f"<b>Find top videos: {who}</b>",
        f"Scans up to {s.ingest.posts_per_account} recent videos per competitor, ranks them by views and "
        f"engagement against their usual, and sends you the links. ≈ ${est:.2f}",
        "Nothing is made until you pick a video to remake.",
    ]
    reused = [p["handle"] for p in plan if p.get("scan") == "reuse"]
    if reused:
        lines.append(f"♻️ Scanned in the last {s.ingest.rescrape_after_hours:.0f} h, so free: "
                     + ", ".join(f"@{escape(h)}" for h in reused))
    lines.append(f"\nTakes about a minute per competitor. Budget left today: ${left:.2f}")
    return "\n".join(lines)


def pick_list_text(reports: list[dict[str, Any]], picks: list[dict[str, Any]]) -> str:
    """The ranked videos the user watches before choosing what to remake."""
    if not picks:
        return ("No standout videos yet: the competitors have too few posts older than 3 days, or nothing beats their "
                "usual. You can paste any reel or TikTok link to remake it.")
    lines = ["<b>Top videos to watch</b> (best first)"]
    for r in reports:
        t = r.get("tiers", {})
        lines.append(f"@{escape(r['handle'])}: usually {_n(r.get('median_views'))} views · {t.get('outlier', 0)} viral · "
                     f"{t.get('resonant', 0)} hidden gems")
    lines.append("")
    for i, p in enumerate(picks, 1):
        date = p["posted_at"].strftime("%-d %b") if p.get("posted_at") else ""
        cap = escape(" ".join((p.get("caption") or "").split())[:70]) or "(no caption)"
        lines.append(f"<b>{i}.</b> {_badge(p)} · {_n(p['views'])} views · @{escape(p['account'])} · {date}\n"
                     f"    <a href=\"{escape(p['url'])}\">{cap}</a>")
    lines.append("\n🔥 viral: far more views than their usual · 💎 hidden gem: usual views, far more shares/saves/comments\n"
                 "Watch them, then tap a number to remake that video for your brand. "
                 "You can also paste any Instagram reel or TikTok link.")
    return "\n".join(lines)


def remake_confirm_text(p: dict[str, Any], s: Settings, spent_today: float) -> str:
    script = estimate_remake_usd(s, analyzed=p.get("analyzed", False), platform=p.get("platform", "instagram"),
                                 script_only=True)
    left = s.generation.daily_budget_usd - spent_today
    stats = f"{_badge(p)} · {_n(p['views'])} views · " if p.get("outlier_score") else ""
    return "\n".join([
        f"<b>Remake this video</b>\n{stats}@{escape(p.get('handle') or '')} · <a href=\"{escape(p['url'])}\">open</a>",
        "",
        "I'll study it (transcript, hook, structure, pacing) and write our own version for your brand: same idea and "
        "structure, your facts and words, no competitor names.",
        "Pick the voice: the script is written in its language.",
        f"✍️ First you get the <b>script</b> (≈ ${script:.2f}) to read and edit. The video "
        f"(≈ ${estimate_video_usd(s):.2f}, or a ≈ ${SCRIPT_VOICE_USD:.2f} test) is made only when you say so.",
        f"\nBudget left today: ${left:.2f}",
    ])


def script_preview(gen: Generation, s: Settings, people: str = "") -> str:
    """A draft script for review: every scene's words, on-screen text and picture. `people`: the project's rules
    for how people look (added to every picture)."""
    sc = gen.script or {}
    scenes = sc.get("scenes") or []
    words = sum(len((x.get("voiceover") or "").split()) for x in scenes)
    source = sc.get("remake_of")
    craft = sc.get("craft") or {}
    length = (f"{craft.get('words')} words · about {round(craft.get('seconds') or 0)} s"
              if craft.get("seconds") else f"about {round(words / 2.5)} s")
    lines = [
        f"📝 <b>Script #{gen.id}: {escape(sc.get('title', ''))}</b>",
        (f"Remake of <a href=\"{escape(source)}\">this video</a> · " if source else "")
        + f"{len(scenes)} scenes · {length}"
        + (f" · {escape(opt.label)}" if (opt := s.voice.option(gen.voice_key)) else "")
        + (f" · {escape(st.label)}" if (st := s.generation.style(gen.style_key)) else ""),
        *([f"❓ <b>Question:</b> {escape(sc['question'])}"] if sc.get("question") else []),
        "",
    ]
    secs = craft.get("scene_seconds") or []
    for i, x in enumerate(scenes, 1):
        tag = " · ".join(t for t in (x.get("beat") or "",
                                     f"{secs[i - 1]:.0f} s" if i <= len(secs) else "") if t)
        lines.append(f"<b>{i}.</b> {f'<i>{tag}</i> ' if tag else ''}🗣 {escape(x.get('voiceover', ''))}")
        if x.get("on_screen_text"):
            lines.append(f"    🔤 {escape(x['on_screen_text'])}")
        visual = " ".join((x.get("visual_prompt") or "").split())
        lines.append(f"    🎨 <i>{escape(visual[:160])}{'…' if len(visual) > 160 else ''}</i>")
    tags = " ".join(f"#{h}" for h in sc.get("hashtags", []))
    flags = (craft.get("problems") or []) + (craft.get("notes") or [])
    lines += [
        "",
        *([f"⚠️ {escape('; '.join(flags))}"] if flags else []),
        *([f"👤 <b>People:</b> {escape(people)}"] if people else []),
        f"<b>Cover:</b> {escape(sc.get('cover_text', ''))}",
        f"<b>Caption:</b>\n<pre>{escape((sc.get('caption', '') + chr(10) * 2 + tags).strip())}</pre>",
        "✏️ <b>Edit</b>: say what to change (\"make the hook shorter\", \"add our free consultation at the end\"), "
        "or replace a scene's words exactly: <code>2: new words for scene 2</code>.",
        f"🎬 Make video ≈ ${estimate_video_usd(s, scene_s=craft.get('scene_seconds')):.2f} "
        f"({_video_seconds(s, craft.get('scene_seconds'))}) · 🧪 Test (real voice, placeholder visuals) ≈ "
        f"${SCRIPT_VOICE_USD:.2f}",
    ]
    return "\n".join(lines)


BRAND_FIELDS = [
    ("one_liner", "In one line"), ("product", "Product"), ("audience", "Audience"), ("pains", "Their pains"),
    ("value_props", "Benefits"), ("proof_points", "Facts videos may state"), ("content_angles", "Video angles"),
    ("tone", "Tone"), ("language", "Language"), ("cta", "Call to action"), ("do", "Always"), ("dont", "Never"),
    ("visual_style", "Visual style"), ("recurring_character", "Recurring character"),
    ("characters", "People in videos"), ("website", "Website"),
    ("own_handles", "Own handles"), ("voice_id", "ElevenLabs voice"),
]


def brand_text(brand: Any, questions: list[str] | None = None) -> str:
    d = brand.model_dump()
    lines = [f"<b>📝 {escape(brand.name)}: brand profile</b>"]
    for key, label in BRAND_FIELDS:
        v = d.get(key)
        if not v:
            continue
        if isinstance(v, list):
            lines.append(f"<b>{label}:</b>")
            lines += [f"  • {escape(str(x))}" for x in v]
        else:
            lines.append(f"<b>{label}:</b> {escape(str(v))}")
    if not brand.proof_points:
        lines.append("<i>No facts yet: videos will avoid specific claims. Add real numbers/features to make them stronger.</i>")
    if questions:
        lines.append("\n<b>To make it better, tell me:</b>")
        lines += [f"  ? {escape(q)}" for q in questions[:3]]
    return "\n".join(lines)


def projects_text(projects: list[Any], active_id: int | None) -> str:
    lines = ["<b>🗂 Projects</b>", "Each project has its own brand profile, competitors, playbook and videos."]
    for p in projects:
        mark = "✅" if p.id == active_id else "▫️"
        lines.append(f"{mark} {escape(p.name)}")
    lines.append("\nTap a project to switch to it.")
    return "\n".join(lines)


def cost_by_project_text(rows: dict[Any, float], names: dict[int, str]) -> str:
    if not rows:
        return ""
    parts = [f"  {escape(names.get(pid, 'other') if pid else 'other')}: ${usd:.2f}"
             for pid, usd in sorted(rows.items(), key=lambda kv: -kv[1])]
    return "\n<b>By project (7 days)</b>\n" + "\n".join(parts)


BRIEF_PROMPT = """<b>Describe {name}</b> in one message, in your own words. Helpful to include:
• what it does and for whom
• the problem it solves, and why it's better than alternatives
• real facts you can claim: numbers, features, prices, results
• tone, and anything videos must never say
A link to your website helps too: I'll read it. Any language is fine."""

EDIT_PROMPT = """<b>What should change?</b> Just say it, for example:
• "the audience is also university students"
• "add fact: 12,000 active users, free for students"
• "tone more playful, never mention prices"
• "videos in Russian" · "use ElevenLabs voice id abc123"
"""


def progress_text(title: str, lines: list[str], footer: str = "") -> str:
    body = "\n".join(f"• {escape(x)}" for x in lines[-12:])
    return f"<b>{escape(title)}</b>\n{body}" + (f"\n\n{footer}" if footer else "")


NO_PLAYBOOK = ("No playbook for this project yet: it comes from analyzing competitors (🔍 Analyze).\n"
               "The 🌍 general playbook (marketing rules for every project) is already used for every video.")

HELP = """<b>How to use Middleman</b>

0. <b>🗂 Projects</b>: one project per startup. Describe the startup in your own words (a website link helps);
   I turn it into a brand profile, and you can change it by just saying what to change.
1. <b>👥 Competitors</b>: add TikTok/Instagram accounts in that startup's niche (or paste a profile link anytime).
2. <b>🔍 Analyze</b>: scans their recent videos (stats only, cheap) and sends you the top ones as links:
   🔥 viral (far more views than their usual) and 💎 hidden gems (usual views, unusually many shares/saves/comments).
3. Watch them and tap the number of one to <b>remake</b> it for your brand, or paste any reel/TikTok link.
   The video is studied (transcript, hook, structure, pacing) and rebuilt with your facts and words.
   Start with a 🧪 test remake (cheap) to check script and voice.
4. Each video comes with <b>Approve / Reject / New visuals / New hook</b> buttons.

Competitors' names, handles, links, phone numbers, addresses and promo codes are kept out of your videos:
they are removed before writing, and every script is checked before any money is spent on voice or video.

<b>📋 Playbook</b>: what works in this project's niche (from its competitors), plus the 🌍 general playbook:
marketing rules used for every project (hook, value, one clear call to action; how to read views vs sales).

<b>📸 Real photos</b> (in 📝 Brand profile): your team, real results, the product. Carousels use them instead of
AI pictures where they fit: real proof gets the most engagement.

<b>📊 Status</b> shows what's running (with ⏹ Stop). <b>⚙️ Settings</b>: video maker, daily budget (shared by all projects).
Shortcuts: /video /analyze /competitors /projects /brand /playbook /status /settings /cost"""


PEOPLE_PROMPT = """👤 <b>People in the videos</b> ({name})
Now: {current}

Send how people in this project's videos should look. It is added to every picture of every video, e.g.:
<i>Kyrgyz people, Central Asian appearance. Some wear a t-shirt with the Kyrgyz flag (red with a yellow sun), elders \
or a host wear the traditional white felt ak kalpak hat with black trim.</i>
Describe things visually (colors, shapes): picture models don't know every national symbol by name."""


def photos_text(name: str, items: list[dict[str, Any]]) -> str:
    """The 📸 Real photos screen: what they are for, how to send them, and what is saved."""
    lines = [
        f"📸 <b>Real photos</b> ({escape(name)})",
        "Carousels use them instead of AI pictures where they fit. Real proof gets the most engagement: "
        "your team, real results (letters, certificates, happy clients), the product screen, your place.",
        "",
        "Send photos (one by one or as an album) and <b>write in the caption what each shows</b>, e.g. "
        "<i>our team at the office</i> or <i>acceptance letter from a university in Italy</i>. "
        "Only described photos are used, and only for what they show.",
    ]
    if items:
        lines += ["", f"<b>Saved: {len(items)}</b>"]
        lines += [f"  {p['n']}. {escape(p['note']) if p['note'] else '<i>no description: not used</i>'}"
                  for p in items[-20:]]
    return "\n".join(lines)


def produce_failed(gen_id: int, e: Exception) -> str:
    """What to do after a video stopped halfway. Finished clips and the voiceover are kept and not paid again."""
    from middleman.generate.video.base import ScenesFailed

    if isinstance(e, ScenesFailed):
        kept = f"The {e.done} finished scene{'s' if e.done != 1 else ''} and the voiceover are saved"
        missing = e.total - e.done
        fix = ("Top up your Higgsfield credit first (open.higgsfield.ai), then tap Continue."
               if e.out_of_credit else "Tap Continue to try again.")
        return (f"⏸ Video #{gen_id} stopped at {e.done}/{e.total} scenes. {kept}: Continue only pays for the "
                f"{missing} missing scene{'s' if missing != 1 else ''}.\n{fix}")
    return (f"⏸ Video #{gen_id} stopped. Whatever was already made (voiceover, finished scenes) is saved and is "
            f"not paid for again. Tap Continue to try again.")


# ================================================================== autopilot

STATUS_ICONS = {"planned": "🗓", "making": "⏳", "pictures": "🎨", "ready": "👀", "approved": "✅", "rejected": "👎", "posted": "📤",
                "failed": "❌", "skipped": "⏭"}
SOURCE_ICONS = {"competitor": "🔥", "comment": "💬", "inbox": "📩", "series": "📺"}


def _when(at: Any) -> str:
    return at.strftime("%a %d %b %H:%M")


KIND_ICONS = {"reel": "🎬", "carousel": "🖼"}


def autopilot_text(*, s: Settings, project: str, rows: list[dict[str, Any]], n_ideas: int, n_series: int,
                   next_run: Any, spent_week: float) -> str:
    ap = s.autopilot
    est = estimate_video_usd(s) * ap.reels_per_week + 0.2 * ap.carousels_per_week
    langs = ", ".join((o.label if (o := s.voice.option(k)) else k) for k in ap.voices)
    lines = [
        f"<b>🤖 Autopilot · {escape(project)}</b>",
        f"Status: <b>{'ON' if ap.enabled else 'OFF'}</b>"
        + (f" · next run {_when(next_run)} ({escape(ap.timezone)})" if ap.enabled and next_run else ""),
        f"Each week: <b>{ap.reels_per_week} Reels</b> in {escape(langs)}"
        + (" (each idea in every language, a few days apart)" if ap.pair_languages else "")
        + f" + <b>{ap.carousels_per_week} carousels</b> ({', '.join(d.capitalize() for d in ap.carousel_days)})",
        f"Posting days: {', '.join(d.capitalize() for d in ap.post_days)} at {ap.post_time}",
        "Pictures: " + ("<b>you make them in ChatGPT</b> (the bot sends the prompts after the scripts are written; "
                        "carousels: whole slides)" if ap.picture_source == "chatgpt" else "<b>AI</b> (no waiting)"),
        f"Cost: about <b>${est:.0f} a week</b> for the videos, plus ~$1 for the competitor check and ideas. "
        f"Last 7 days: ${spent_week:.2f}",
        f"Ideas waiting: <b>{n_ideas}</b> · series: {n_series}",
        "",
    ]
    if rows:
        lines.append("<b>The plan</b>")
        for r in rows:
            icon = STATUS_ICONS.get(r["status"], "•")
            gen = f" #{r['gen_id']}" if r["gen_id"] else ""
            kind = KIND_ICONS.get(r.get("kind", "reel"), "")
            lines.append(f"{icon}{kind} {_when(r['at'])} · {escape(r['voice'])} · {escape(r['title'][:60])}{gen}")
        lines.append("\n🎬 Reel · 🖼 carousel · 🗓 planned · ⏳ being made · 🎨 waiting for your ChatGPT pictures · "
                     "👀 waiting for you · ✅ approved · 📤 posted")
    else:
        lines.append("Nothing planned yet. <b>▶️ Run now</b> makes this week's plan and videos; with the autopilot "
                     "on, it happens by itself every week.")
    return "\n".join(lines)


def ideas_text(items: list[Any], n_total: int) -> str:
    if not items:
        return ("<b>💡 Ideas</b>\nNone yet. Tap <b>🔄 Find new ideas</b> (uses your competitors' hits), forward a "
                "student's question with <b>📩 Add a student question</b>, or start a 📺 series.")
    lines = [f"<b>💡 Ideas</b> (best {len(items)} of {n_total}; the weekly plan takes them from the top)"]
    for n, i in enumerate(items, start=1):
        icon = SOURCE_ICONS.get(i.source, "•")
        lines.append(f"\n<b>{n}. {escape(i.title)}</b>  {icon} score {i.score:.2f}")
        if i.question and i.question != i.title:
            lines.append(f"❓ {escape(i.question[:160])}")
        if i.angle and not i.series_id:
            lines.append(f"➡️ {escape(i.angle[:200])}")
        if i.needs_facts:
            lines.append(f"⚠️ needs facts: {escape('; '.join(i.needs_facts)[:160])}")
    lines.append("\n🔥 competitor hit · 💬 viewers asked in comments · 📩 a student asked you · 📺 series")
    lines.append("Tap ⏭ with a number to drop an idea.")
    return "\n".join(lines)


def series_text(items: list[Any]) -> str:
    lines = ["<b>📺 Series</b>: the same format every week, one new episode each time. Viewers who like one "
             "episode come back for the next; each episode helps them decide something different."]
    if not items:
        lines.append("\nNo series yet.")
    for x in items:
        state = "▶️ on" if x.active else "⏸ paused"
        nxt = x.episodes[0] if x.episodes else "no episodes left"
        lines.append(f"\n<b>{escape(x.name)}</b> ({state})\nNext: {escape(nxt)} · {len(x.episodes)} left, "
                     f"{len(x.done)} made")
    return "\n".join(lines)


QUESTION_PROMPT = ("📩 <b>Send a question a student or parent asked you</b> (copy it from your DMs or comments, any "
                   "language). It goes high on the ideas list: a question real people ask is the best topic there is.")

SERIES_PROMPT = """📺 <b>New series</b>. Send one message:
line 1: the episode title, with ___ where the episode's name goes
line 2: the episodes, separated by commas
then (optional): notes every episode follows: the structure, and facts the videos may state.

Example:
<i>What would it cost to study in ___?
Turkey, South Korea, Germany, USA, Canada, Czechia
Cover tuition, dorm, food and transport for the first year. Give ranges, not exact prices. End with: DM us your
target country and budget for a free 30-minute consultation.</i>"""


def pack_text(rows: list[dict[str, Any]]) -> str:
    ready = [r for r in rows if r["status"] == "ready"]
    waiting = [r for r in rows if r["status"] == "pictures"]
    lines = [f"<b>📦 This week's posts</b>: {len(ready)} waiting for you"
             + (f", {len(waiting)} waiting for your ChatGPT pictures" if waiting else "")]
    for r in rows:
        lines.append(f"{STATUS_ICONS.get(r['status'], '•')}{KIND_ICONS.get(r.get('kind', 'reel'), '')} "
                     f"{_when(r['at'])} · {escape(r['voice'])} · "
                     f"{escape(r['title'][:60])}" + (f" #{r['gen_id']}" if r["gen_id"] else ""))
    lines.append("\nWatch them above. Approve all at once, or use the buttons under each video. A rejected video is "
                 "remade from the next idea. Approved videos come back here at their posting time with the caption.")
    return "\n".join(lines)


def post_text(gen: Any, row: dict[str, Any], *, approved: bool) -> str:
    sc = gen.script or {}
    tags = " ".join(f"#{h}" for h in sc.get("hashtags", []))
    caption = f"{sc.get('caption', '')}\n\n{tags}".strip()
    lines = [
        f"⏰ <b>Time to post</b>: {escape(row['title'][:80])} ({escape(row['voice'])}, #{gen.id})",
        *([] if approved else ["⚠️ You haven't approved this one. Post it only if it's good."]),
        *(["Save the slides above (in order), post them as one carousel, paste the caption."]
          if gen.kind == "carousel" else
          ["Save the video above, post it as a Reel, paste the caption, turn on the AI-generated label.",
           f"Cover text: {escape(sc.get('cover_text', ''))}",
           f"Sound to add in-app: {escape(sc.get('suggested_sound', '') or 'voiceover only')}"]),
        "",
        "<b>Caption</b> (tap to copy):",
        f"<pre>{escape(caption)}</pre>",
    ]
    return "\n".join(lines)


def carousel_details(gen: Any) -> str:
    sc = gen.script or {}
    tags = " ".join(f"#{h}" for h in sc.get("hashtags", []))
    caption = f"{sc.get('caption', '')}\n\n{tags}".strip()
    return "\n".join([
        f"🖼 <b>{escape(sc.get('title', 'Carousel'))}</b>  (#{gen.id}, {len(sc.get('slides') or [])} slides, "
        f"{escape(gen.provider)})",
        f"❓ {escape(sc.get('question', ''))}",
        "",
        "<b>Caption</b> (tap to copy):",
        f"<pre>{escape(caption)}</pre>",
        f"Cost: ${gen.cost_usd:.2f}",
    ])


def found_competitors_text(run: list[dict[str, Any]]) -> str:
    added = [c for c in run if c.get("status") == "added"]
    sugg = [c for c in run if c.get("status") == "suggested"]
    if not added and not sugg:
        return ("🔎 No new competitors found this time. Add one yourself by pasting a profile link, or try again "
                "in a few weeks.")

    def line(c: dict[str, Any]) -> str:
        views = f", ~{_n(c['median_views'])} views per reel" if c.get("median_views") else ""
        return (f"• <a href=\"https://www.instagram.com/{escape(c['username'])}/\">@{escape(c['username'])}</a> "
                f"({_n(c.get('followers'))} followers{views}): {escape(c.get('reason', ''))}")

    lines = ["<b>🔎 Competitors found</b>"]
    if added:
        lines += ["\n<b>Added</b> (clear competitors; ❌ in 👥 Competitors removes one):", *map(line, added)]
    if sugg:
        lines += ["\n<b>Maybe</b> (tap ➕ to add, ✖ to never see again):", *map(line, sugg)]
    lines.append("\nNew competitors are scanned and analyzed in the next run (about $0.5 each the first time).")
    return "\n".join(lines)
