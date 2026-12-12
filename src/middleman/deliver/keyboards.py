"""Telegram keyboards. Callback data stays well under Telegram's 64-byte limit.

Callback scheme:
  home | noop | x (cancel)            v:n:<count> · v:f:<count>:<format index|a> · v:go:<count>:<voice>:<format>
  a:pick:<all|account id> · a:go:<all|id>:rank
  rm:pick:<post id> · rm:go:<post id>:<voice key> · rm:url:<voice key> (the pasted link kept in chat data)
  d:<gen id>:<real|dry|edit|fresh|drop|voice|style|people|back> · d:<gen id>:<v|s>:<voice|style key> · g:<gen id>:edit
  b:people:<project id> · b:photos:<project id> · b:photosrm:<project id> (real photos for carousels)
  o:start · o:k:<script|idea> (then the text is typed) · o:go:<voice key> (the user's own script or idea)
  c:add · c:rm:<account id> · c:plat:<tiktok|instagram> · c:link (add the pasted profile)
  s:<setting>:<value> · m:<action> (jump to a menu screen; m:general = the general playbook) · job:stop
  g:<gen id>:<approve|reject|regen|hook|fresh> · r:<gen id>:<reason index|other|skip>
  p:list · p:new · p:use:<id> · p:rm:<id> · p:rmyes:<id>     b:show · b:edit:<id> · b:redo:<id> · b:ok:<id>
  ap:show · ap:toggle · ap:run · ap:dry · ap:n:<+1|-1> · ap:okall · ap:ideas · ap:mine · ap:skip:<idea id> · ap:q
  ap:series · ap:snew · ap:spause:<id> · ap:srm:<id> · ap:posted:<slot id> · ap:noskip:<slot id>
  ap:cn:<+1|-1> (carousels per week) · ap:car:<voice key> (a carousel of the top idea now) · g:<gen id>:car (new carousel)
  dc:find · dc:add:<username> · dc:no:<username> (found competitors)
"""

from __future__ import annotations

from typing import Any

from telegram import InlineKeyboardButton as B
from telegram import InlineKeyboardMarkup, ReplyKeyboardMarkup

from middleman.config import Settings
from middleman.deliver import messages as m
from middleman.generate.video import PROVIDERS


def _kb(rows: list[list[B]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([r for r in rows if r])


def main_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(m.MENU_ROWS, resize_keyboard=True, is_persistent=True,
                               input_field_placeholder="Pick an action or paste a profile link")


def home(n_accounts: int, has_playbook: bool, busy: bool, *, brand_ready: bool = True,
         project_id: int | None = None, n_projects: int = 1) -> InlineKeyboardMarkup:
    switch = [B("📝 Brand profile", callback_data="b:show"),
              B("🗂 Switch project" if n_projects > 1 else "🗂 Projects", callback_data="p:list")]
    if busy:
        return _kb([[B("📊 Status", callback_data="m:status"), B("⏹ Stop", callback_data="job:stop")]])
    if not brand_ready and project_id is not None:
        return _kb([[B("📝 Describe the startup", callback_data=f"b:redo:{project_id}")], switch])
    if n_accounts == 0:
        return _kb([[B("➕ Add competitor", callback_data="c:add")], switch])
    return _kb([[B("🔍 Find top videos to remake", callback_data="m:analyze")], switch])


def projects(items: list[Any], active_id: int | None) -> InlineKeyboardMarkup:
    rows = [[B(("✅ " if p.id == active_id else "") + p.name[:40], callback_data=f"p:use:{p.id}")] for p in items[:20]]
    rows.append([B("➕ New project", callback_data="p:new")])
    return _kb(rows)


def brand(project_id: int, *, can_remove: bool) -> InlineKeyboardMarkup:
    return _kb([
        [B("✏️ Change something", callback_data=f"b:edit:{project_id}"),
         B("👤 People in videos", callback_data=f"b:people:{project_id}")],
        [B("📸 Real photos", callback_data=f"b:photos:{project_id}")],
        [B("🔄 Start over from a new description", callback_data=f"b:redo:{project_id}")],
        [B("🗑 Remove project", callback_data=f"p:rm:{project_id}")] if can_remove else [],
    ])


def real_photos(project_id: int, *, has_photos: bool) -> InlineKeyboardMarkup:
    return _kb([
        [B("🗑 Remove all photos", callback_data=f"b:photosrm:{project_id}")] if has_photos else [],
        [B("✅ Done", callback_data=f"b:ok:{project_id}")],
    ])


def brand_review(project_id: int) -> InlineKeyboardMarkup:
    return _kb([[B("✅ Looks good", callback_data=f"b:ok:{project_id}"),
                 B("✏️ Change something", callback_data=f"b:edit:{project_id}")]])


def confirm_remove_project(project_id: int) -> InlineKeyboardMarkup:
    return _kb([[B("🗑 Yes, remove it", callback_data=f"p:rmyes:{project_id}"), B("✖ Keep it", callback_data="p:list")]])


def video_count() -> InlineKeyboardMarkup:
    return _kb([
        [B("1 video", callback_data="v:n:1"), B("2 videos", callback_data="v:n:2"), B("3 videos", callback_data="v:n:3")],
        [B("✍️ I have my own script or idea", callback_data="o:start")],
        [B("✖ Cancel", callback_data="x")],
    ])


def video_format(n: int, formats: list[str]) -> InlineKeyboardMarkup:
    """Which of the playbook's formats the new script follows ('a': the script picks)."""
    rows = [[B("🎲 Any format (the script picks)", callback_data=f"v:f:{n}:a")]]
    rows += [[B(f"🎞 {name[:48]}", callback_data=f"v:f:{n}:{i}")] for i, name in enumerate(formats[:12])]
    rows.append([B("‹ Back", callback_data="m:video"), B("✖ Cancel", callback_data="x")])
    return _kb(rows)


def video_confirm(n: int, s: Settings, fmt: str = "a") -> InlineKeyboardMarkup:
    """Scripts first: each comes back for review before any video is made."""
    return _kb([
        *_voice_rows(s, lambda key: f"v:go:{n}:{key}:{fmt}"),
        [B("‹ Back", callback_data=f"v:n:{n}"), B("✖ Cancel", callback_data="x")],
    ])


def with_general_playbook(markup: InlineKeyboardMarkup) -> InlineKeyboardMarkup:
    """The same keyboard with a 🌍 General playbook button on top (marketing rules for every project)."""
    return InlineKeyboardMarkup([[B("🌍 General playbook", callback_data="m:general")],
                                 *[list(row) for row in markup.inline_keyboard]])


def no_playbook(n_accounts: int) -> InlineKeyboardMarkup:
    own = [B("✍️ I have my own script or idea", callback_data="o:start")]
    if n_accounts == 0:
        return _kb([[B("➕ Add competitor", callback_data="c:add")], own])
    return _kb([[B("🔍 Find top videos to remake", callback_data="m:analyze")], own])


def own_kind() -> InlineKeyboardMarkup:
    return _kb([[B("📜 A finished script", callback_data="o:k:script")],
                [B("💡 An idea or rough notes", callback_data="o:k:idea")],
                [B("‹ Back", callback_data="m:video"), B("✖ Cancel", callback_data="x")]])


def own_voice(s: Settings) -> InlineKeyboardMarkup:
    return _kb([*_voice_rows(s, lambda key: f"o:go:{key}"), [B("✖ Cancel", callback_data="x")]])


def analyze_pick(accounts: list[Any]) -> InlineKeyboardMarkup:
    rows = [[B(f"All {len(accounts)} competitors", callback_data="a:pick:all")]]
    for a in accounts[:12]:
        rows.append([B(f"{m.PLATFORM_LABELS.get(a.platform, a.platform)} @{a.handle}", callback_data=f"a:pick:{a.id}")])
    rows.append([B("✖ Cancel", callback_data="x")])
    return _kb(rows)


def analyze_confirm(scope: str) -> InlineKeyboardMarkup:
    return _kb([
        [B("🔍 Find top videos", callback_data=f"a:go:{scope}:rank")],
        [B("‹ Back", callback_data="m:analyze"), B("✖ Cancel", callback_data="x")],
    ])


def pick_list(post_ids: list[int]) -> InlineKeyboardMarkup:
    """One numbered button per listed video (same order as the list)."""
    buttons = [B(f"🎬 {i}", callback_data=f"rm:pick:{pid}") for i, pid in enumerate(post_ids, 1)]
    return _kb([buttons[i:i + 5] for i in range(0, len(buttons), 5)])


def remake_confirm(post_id: int | None, s: Settings, *, analyzed: bool, platform: str) -> InlineKeyboardMarkup:
    """post_id None: the video is a pasted link not stored yet."""
    go = (lambda key: f"rm:go:{post_id}:{key}") if post_id is not None else (lambda key: f"rm:url:{key}")
    return _kb([*_voice_rows(s, go), [B("✖ Cancel", callback_data="x")]])


def _voice_rows(s: Settings, callback: Any, current: str | None = None) -> list[list[B]]:
    return [[B(("✓ " if v.key == current else "✍️ ") + v.label, callback_data=callback(v.key))] for v in s.voice.voices]


def voice_pick(gen_id: int, s: Settings, current: str | None) -> InlineKeyboardMarkup:
    """Change the voice of a draft (a different language translates the script)."""
    rows = [[B(("✓ " if v.key == current else "🎙 ") + v.label, callback_data=f"d:{gen_id}:v:{v.key}")]
            for v in s.voice.voices]
    return _kb([*rows, [B("‹ Back", callback_data=f"d:{gen_id}:back")]])


def draft(gen_id: int, s: Settings, voice_key: str | None = None, style_key: str | None = None, *,
          scene_s: list[float] | None = None) -> InlineKeyboardMarkup:
    """Under a script waiting for review. scene_s: the draft's scene lengths, for the cost on the button."""
    option = s.voice.option(voice_key)
    style = s.generation.style(style_key) or s.generation.style(s.generation.default_style)
    return _kb([
        [B(f"🎬 Make video ≈${m.estimate_video_usd(s, scene_s=scene_s):.2f}",
           callback_data=f"d:{gen_id}:real"),
         B(f"🧪 Test ≈${m.SCRIPT_VOICE_USD:.2f}", callback_data=f"d:{gen_id}:dry")],
        [B("✏️ Edit script", callback_data=f"d:{gen_id}:edit"),
         B(f"🎙 {option.label if option else 'Voice'} ▸", callback_data=f"d:{gen_id}:voice")],
        [B(f"{style.label if style else '🎨 Style'} ▸", callback_data=f"d:{gen_id}:style"),
         B("👤 People", callback_data=f"d:{gen_id}:people")],
        [B("🔄 New script", callback_data=f"d:{gen_id}:fresh"), B("✖ Drop", callback_data=f"d:{gen_id}:drop")],
    ])


def continue_video(gen_id: int, dry: bool | None) -> InlineKeyboardMarkup:
    """After a video stopped halfway: try again, reusing the voiceover and every clip already made."""
    return InlineKeyboardMarkup([[B(f"🔁 Continue #{gen_id}", callback_data=f"d:{gen_id}:{'dry' if dry else 'real'}")]])


def style_pick(gen_id: int, s: Settings, current: str | None) -> InlineKeyboardMarkup:
    """Change the look of a draft (its scene pictures are rewritten for the style)."""
    rows = [[B(("✓ " if v.key == current else "") + v.label, callback_data=f"d:{gen_id}:s:{v.key}")]
            for v in s.generation.styles]
    return _kb([*rows, [B("‹ Back", callback_data=f"d:{gen_id}:back")]])


def accounts(accs: list[Any]) -> InlineKeyboardMarkup:
    rows = [[B(f"❌ {m.PLATFORM_LABELS.get(a.platform, a.platform)} @{a.handle}", callback_data=f"c:rm:{a.id}")]
            for a in accs[:20]]
    rows.append([B("➕ Add competitor", callback_data="c:add"), B("🔎 Find competitors", callback_data="dc:find")])
    if accs:
        rows.append([B("🔍 Analyze them", callback_data="m:analyze")])
    return _kb(rows)


def pick_platform() -> InlineKeyboardMarkup:
    return _kb([[B("TikTok", callback_data="c:plat:tiktok"), B("Instagram", callback_data="c:plat:instagram")],
                [B("✖ Cancel", callback_data="x")]])


def added_account() -> InlineKeyboardMarkup:
    return _kb([[B("➕ Add another", callback_data="c:add"), B("🔍 Analyze now", callback_data="m:analyze")]])


def confirm_link(platform: str, handle: str) -> InlineKeyboardMarkup:
    label = m.PLATFORM_LABELS.get(platform, platform)
    return _kb([[B(f"➕ Add {label} @{handle} as competitor", callback_data="c:link")], [B("✖ No", callback_data="x")]])


def settings(s: Settings) -> InlineKeyboardMarkup:
    g = s.generation
    prov = [B(("✓ " if p == g.video_provider else "") + m.PROVIDER_LABELS.get(p, p), callback_data=f"s:provider:{p}")
            for p in PROVIDERS]
    pictures = "🖼 Pictures: ChatGPT (you send them)" if g.picture_source == "chatgpt" else "🖼 Pictures: AI"
    return _kb([
        prov,
        [B(pictures + " ⇄", callback_data="s:pictures:toggle")],
        [B("− $5", callback_data="s:budget:-5"), B(f"Budget ${g.daily_budget_usd:.0f}/day", callback_data="noop"),
         B("+ $5", callback_data="s:budget:5")],
        [B("−", callback_data="s:videos:-1"), B(f"Videos per run: {g.videos_per_run}", callback_data="noop"),
         B("+", callback_data="s:videos:1")],
        [B("−", callback_data="s:threshold:-0.5"), B(f"Viral = {s.scoring.outlier_threshold:.1f}× usual views", callback_data="noop"),
         B("+", callback_data="s:threshold:0.5")],
        [B("💰 Costs", callback_data="m:costs")],
    ])


def pictures(gen_id: int) -> InlineKeyboardMarkup:
    """Under the request for ChatGPT pictures."""
    return _kb([[B("🤖 Let AI make them this time", callback_data=f"pic:{gen_id}:ai")],
                [B("✖ Stop waiting", callback_data=f"pic:{gen_id}:stop")]])


def status(busy: bool) -> InlineKeyboardMarkup:
    rows = [[B("⏹ Stop", callback_data="job:stop")]] if busy else []
    rows.append([B("🔄 Refresh", callback_data="m:status"), B("💰 Costs", callback_data="m:costs")])
    return _kb(rows)


def progress() -> InlineKeyboardMarkup:
    return _kb([[B("⏹ Stop", callback_data="job:stop")]])


def generation(gen_id: int) -> InlineKeyboardMarkup:
    return _kb([
        [B("✅ Approve", callback_data=f"g:{gen_id}:approve"), B("👎 Reject", callback_data=f"g:{gen_id}:reject")],
        [B("🎨 New visuals", callback_data=f"g:{gen_id}:regen"), B("🪝 New hook", callback_data=f"g:{gen_id}:hook")],
        [B("✏️ Edit script and remake", callback_data=f"g:{gen_id}:edit")],
        [B("🔄 Completely new script", callback_data=f"g:{gen_id}:fresh")],
    ])


def reject_reasons(gen_id: int) -> InlineKeyboardMarkup:
    reasons = [B(r, callback_data=f"r:{gen_id}:{i}") for i, r in enumerate(m.REJECT_REASONS)]
    return _kb([
        reasons[0:2], reasons[2:4], reasons[4:6],
        [B("✍️ Other (type it)", callback_data=f"r:{gen_id}:other"), B("Skip", callback_data=f"r:{gen_id}:skip")],
    ])


def after_decision(gen_id: int, label: str) -> InlineKeyboardMarkup:
    rows = [[B(label, callback_data="noop")]]
    if not label.startswith("✅"):
        rows.append([B("🎨 New visuals", callback_data=f"g:{gen_id}:regen"), B("🪝 New hook", callback_data=f"g:{gen_id}:hook")])
    rows.append([B("✏️ Edit script and remake", callback_data=f"g:{gen_id}:edit")])
    rows.append([B("🔄 Completely new script", callback_data=f"g:{gen_id}:fresh")])
    return _kb(rows)


def autopilot(enabled: bool, n_ready: int, voices: list[tuple[str, str]] | None = None,
              picture_source: str = "chatgpt") -> InlineKeyboardMarkup:
    car = [B(f"🖼 Carousel {label.split()[0]}", callback_data=f"ap:car:{key}") for key, label in (voices or [])[:3]]
    pics = "🎨 Pictures: ChatGPT (you send them)" if picture_source == "chatgpt" else "🎨 Pictures: AI"
    return _kb([
        [B("✅ Approve all {} ready".format(n_ready), callback_data="ap:okall")] if n_ready else [],
        [B("⏸ Turn off" if enabled else "▶️ Turn on (every week)", callback_data="ap:toggle")],
        [B(pics + " ⇄", callback_data="ap:pics")],
        [B("▶️ Run now", callback_data="ap:run"), B("🧪 Test run (cheap)", callback_data="ap:dry")],
        [B("− 1", callback_data="ap:n:-1"), B("Reels per week", callback_data="noop"), B("+ 1", callback_data="ap:n:1")],
        [B("− 1", callback_data="ap:cn:-1"), B("Carousels per week", callback_data="noop"),
         B("+ 1", callback_data="ap:cn:1")],
        car,
        [B("💡 Ideas", callback_data="ap:ideas"), B("📺 Series", callback_data="ap:series")],
        [B("📩 Add a student question", callback_data="ap:q")],
    ])


def ideas(items: list[Any]) -> InlineKeyboardMarkup:
    skip = [B(f"⏭ {n}", callback_data=f"ap:skip:{i.id}") for n, i in enumerate(items[:8], start=1)]
    return _kb([
        skip[:4], skip[4:8],
        [B("🔄 Find new ideas (~$0.05)", callback_data="ap:mine"), B("📩 Add a question", callback_data="ap:q")],
        [B("⬅️ Autopilot", callback_data="ap:show")],
    ])


def series(items: list[Any]) -> InlineKeyboardMarkup:
    rows = []
    for x in items[:8]:
        if not x.episodes and not x.active:
            continue
        rows.append([B(("⏸ Pause " if x.active else "▶️ Resume ") + x.name[:28], callback_data=f"ap:spause:{x.id}"),
                     B("🗑", callback_data=f"ap:srm:{x.id}")])
    rows.append([B("➕ New series", callback_data="ap:snew"), B("⬅️ Autopilot", callback_data="ap:show")])
    return _kb(rows)


def pack(n_ready: int) -> InlineKeyboardMarkup:
    return _kb([[B(f"✅ Approve all {n_ready}", callback_data="ap:okall")] if n_ready else [],
                [B("🤖 Autopilot", callback_data="ap:show")]])


def posted(slot_id: int, approved: bool) -> InlineKeyboardMarkup:
    return _kb([[B("📤 Posted" if approved else "📤 Posted anyway", callback_data=f"ap:posted:{slot_id}"),
                 B("⏭ Not posting it", callback_data=f"ap:noskip:{slot_id}")]])


def label(text: str) -> InlineKeyboardMarkup:
    return _kb([[B(text, callback_data="noop")]])


def carousel(gen_id: int) -> InlineKeyboardMarkup:
    return _kb([
        [B("✅ Approve", callback_data=f"g:{gen_id}:approve"), B("👎 Reject", callback_data=f"g:{gen_id}:reject")],
        [B("🔄 New carousel (same idea)", callback_data=f"g:{gen_id}:car")],
    ])


def found_competitors(items: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    rows = [[B(f"➕ @{c['username']}"[:40], callback_data=f"dc:add:{c['username']}"[:64]),
             B("✖", callback_data=f"dc:no:{c['username']}"[:64])] for c in items[:8]]
    rows.append([B("👥 Competitors", callback_data="m:competitors")])
    return _kb(rows)
