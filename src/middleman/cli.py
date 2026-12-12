"""Command line: `middleman <command>` (run `middleman --help`)."""

from __future__ import annotations

import asyncio
import logging
import shutil
from typing import Annotated

import typer
from rich.console import Console
from rich.markdown import Markdown
from rich.table import Table

from middleman import costs, pipeline
from middleman import projects as prj
from middleman.config import get_secrets, get_settings, home
from middleman.db import init_db

app = typer.Typer(no_args_is_help=True, add_completion=False, help="Competitor video analysis → AI reels → Telegram")
accounts_app = typer.Typer(help="Manage competitor accounts of the active project")
app.add_typer(accounts_app, name="accounts")
projects_app = typer.Typer(help="Projects: one per startup (brand profile, competitors, playbooks, videos)")
app.add_typer(projects_app, name="projects")
ideas_app = typer.Typer(help="Video ideas of the active project (from competitor hits, questions, series)")
app.add_typer(ideas_app, name="ideas")
autopilot_app = typer.Typer(help="The weekly plan: ideas -> videos -> review -> posting reminders")
app.add_typer(autopilot_app, name="autopilot")
console = Console()


def _notify(msg: str) -> None:
    console.print(f"[dim]›[/dim] {msg}")


@app.callback()
def _setup(verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False) -> None:
    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    init_db()


@app.command()
def doctor() -> None:
    """Check tools, keys and config."""
    s = get_secrets()
    checks = [
        ("ffmpeg", bool(shutil.which("ffmpeg")), "brew install ffmpeg"),
        ("config/settings.yaml", (home() / "config" / "settings.yaml").exists(), "missing config file"),
        (".env", (home() / ".env").exists(), "cp .env.example .env"),
        ("ANTHROPIC_API_KEY", bool(s.anthropic_api_key), "or `ant auth login`"),
        ("ELEVENLABS_API_KEY", bool(s.elevenlabs_api_key), "voice + transcription"),
        ("APIFY_TOKEN", bool(s.apify_token), "scraping"),
        ("HF_API_KEY", bool(s.higgsfield_key()), "Higgsfield video (key from open.higgsfield.ai)"),
        ("FAL_KEY", bool(s.fal_key), "optional: fal video"),
        ("TELEGRAM_BOT_TOKEN", bool(s.telegram_bot_token), "delivery"),
        ("TELEGRAM_ALLOWED_CHAT_IDS", bool(s.allowed_chat_ids()), "send /start to the bot to get your id"),
        ("brand profile", not prj.get_brand().is_template(), "describe the startup in Telegram: 🗂 Projects → 📝"),
        ("accounts", bool(pipeline.list_accounts()), "middleman accounts add tiktok <handle>"),
    ]
    t = Table("check", "ok", "hint")
    for name, ok, hint in checks:
        t.add_row(name, "[green]yes[/green]" if ok else "[red]no[/red]", "" if ok else hint)
    console.print(t)
    g = get_settings().generation
    console.print(f"Active project: [bold]{prj.active_project().name}[/bold]")
    console.print(f"Video provider: [bold]{g.video_provider}[/bold], daily budget ${g.daily_budget_usd:.0f}, "
                  f"spent today ${costs.spent_today():.2f}")


@projects_app.command("list")
def projects_list() -> None:
    active = prj.active_project_id()
    t = Table("id", "name", "brand profile", "competitors")
    for p in prj.list_projects():
        name = ("* " if p.id == active else "  ") + p.name
        t.add_row(str(p.id), name, "empty" if prj.get_brand(p.id).is_template() else "ready",
                  str(len(pipeline.list_accounts(p.id))))
    console.print(t)


@projects_app.command("use")
def projects_use(project: str) -> None:
    """Switch the active project (by id or name)."""
    match = [p for p in prj.list_projects() if str(p.id) == project or p.name.lower() == project.lower()]
    if not match:
        raise typer.BadParameter(f"no project {project!r}; see `middleman projects list`")
    console.print(f"Active project: {prj.set_active(match[0].id).name}")  # type: ignore[arg-type]


@projects_app.command("new")
def projects_new(name: str, describe: Annotated[str, typer.Option(help="description or website link")] = "") -> None:
    """Create a project (and draft its brand profile with Claude if --describe is given)."""
    p = prj.create_project(name)
    prj.set_active(p.id)  # type: ignore[arg-type]
    if describe:
        prj.save_brand(p.id, prj.draft_brand(name, describe).profile)  # type: ignore[arg-type]
    console.print(f"Created and switched to {p.name} (id {p.id})")


@accounts_app.command("list")
def accounts_list() -> None:
    t = Table("platform", "handle", "median views", "last scraped")
    for a in pipeline.list_accounts():
        t.add_row(a.platform, "@" + a.handle, f"{a.median_views:,.0f}" if a.median_views else "-",
                  a.last_scraped_at.strftime("%Y-%m-%d %H:%M") if a.last_scraped_at else "-")
    console.print(t)


@accounts_app.command("add")
def accounts_add(platform: str, handle: str) -> None:
    a = pipeline.add_account(platform, handle)
    console.print(f"Added {a.platform} @{a.handle}")


@accounts_app.command("remove")
def accounts_remove(platform: str, handle: str) -> None:
    console.print("Removed." if pipeline.remove_account(platform, handle) else "Not found.")


@app.command()
def analyze(handles: Annotated[list[str] | None, typer.Argument(help="handles; default all")] = None,
            playbook: bool = typer.Option(True, help="also build a playbook")) -> None:
    """Scrape, score and analyze competitor accounts (then build the playbook)."""
    reports = pipeline.analyze_accounts(handles, _notify)
    for r in reports:
        t = Table(title=f"{r['platform']} @{r['handle']} — usually {r['median_views'] or 0:,.0f} views")
        for col in ("kind", "views vs usual", "engagement vs usual", "views", "hook", "format", "url"):
            t.add_column(col)
        for p in r.get("top", []):
            v = p.get("vision") or {}
            eng = f"{p['engagement']:.1f}x" if p.get("engagement") is not None else "?"
            t.add_row(p.get("kind") or "", f"{p['outlier_score']:.1f}x", eng, f"{p['views']:,}",
                      v.get("hook_type", ""), v.get("format", ""), p["url"])
        console.print(t)
    if playbook:
        book = pipeline.update_playbook(handles, reports, _notify)
        console.print(Markdown(book.markdown))


@app.command("playbook")
def playbook_cmd(rebuild: bool = typer.Option(False, help="rebuild from analyzed posts")) -> None:
    """Show (or rebuild) the latest playbook."""
    book = pipeline.build_playbook(notify=_notify) if rebuild else pipeline.latest_playbook()
    console.print(Markdown(book.markdown) if book else "No playbook yet. Run `middleman analyze`.")


@app.command()
def generate(count: int = typer.Option(1, "--count", "-n"),
             dry_run: bool = typer.Option(False, "--dry-run", help="placeholder visuals, no video API cost"),
             send: bool = typer.Option(False, "--send", help="deliver to Telegram")) -> None:
    """Make videos from the latest playbook."""
    if send:
        get_secrets().require("telegram_bot_token")
    gens = pipeline.run(dry_run=dry_run, count=count, skip_analysis=True, notify=_notify)
    for g in gens:
        console.print(f"[green]#{g.id}[/green] {g.script.get('title')} → {g.video_path} (${g.cost_usd:.2f})")
    if send:
        from middleman.deliver.bot import send_generations

        asyncio.run(send_generations(gens))
        console.print("Sent to Telegram.")


@app.command()
def run(handles: Annotated[list[str] | None, typer.Argument()] = None,
        count: int = typer.Option(None, "--count", "-n"),
        dry_run: bool = typer.Option(False, "--dry-run"),
        send: bool = typer.Option(True, "--send/--no-send")) -> None:
    """Full pipeline: analyze → playbook → generate → Telegram."""
    if send:
        get_secrets().require("telegram_bot_token")  # fail before spending money
    gens = pipeline.run(handles, dry_run=dry_run, count=count, notify=_notify)
    for g in gens:
        console.print(f"[green]#{g.id}[/green] {g.script.get('title')} → {g.video_path} (${g.cost_usd:.2f})")
    if send:
        from middleman.deliver.bot import send_generations

        asyncio.run(send_generations(gens))


@ideas_app.command("list")
def ideas_list(n: int = typer.Option(15, "--n", "-n")) -> None:
    """The best ideas waiting to be made."""
    from middleman import ideas

    t = Table("id", "score", "source", "title", "question")
    for i in ideas.top_ideas(n=n):
        t.add_row(str(i.id), f"{i.score:.2f}", i.source, i.title, i.question[:80])
    console.print(t)


@ideas_app.command("find")
def ideas_find() -> None:
    """Turn competitor hits not used yet into ideas (one Claude call, ~$0.05)."""
    from middleman import ideas

    for i in ideas.mine(notify=_notify):
        console.print(f"[green]#{i.id}[/green] {i.score:.2f} {i.title}")


@ideas_app.command("ask")
def ideas_ask(question: str) -> None:
    """Add a question a student or parent asked you."""
    from middleman import ideas

    for i in ideas.add_question(question):
        console.print(f"[green]#{i.id}[/green] {i.score:.2f} {i.title}")


@ideas_app.command("series")
def ideas_series(title: str, episodes: str, notes: str = typer.Option("", help="structure and facts")) -> None:
    """Start a series: TITLE with ___ where the episode goes, EPISODES comma-separated."""
    from middleman import ideas

    x = ideas.add_series(f"{title}\n{episodes}\n{notes}")
    console.print(f"Series {x.name}: {len(x.episodes)} episodes")


@autopilot_app.command("plan")
def autopilot_plan() -> None:
    """Show the plan."""
    from middleman import autopilot

    t = Table("when", "voice", "idea", "status", "video")
    for r in autopilot.plan_rows(autopilot.project_id()):
        t.add_row(r["at"].strftime("%a %d %b %H:%M"), r["voice"], r["title"], r["status"],
                  f"#{r['gen_id']}" if r["gen_id"] else "")
    console.print(t)


@autopilot_app.command("run")
def autopilot_run(dry_run: bool = typer.Option(False, "--dry-run", help="a cheap test, not added to the plan"),
                  send: bool = typer.Option(True, "--send/--no-send")) -> None:
    """The weekly run now: refresh competitors, find ideas, plan the week, make the videos."""
    from middleman import autopilot

    if send:
        get_secrets().require("telegram_bot_token")
    gens = autopilot.run_week(autopilot.project_id(), _notify, dry_run=dry_run)
    for g in gens:
        console.print(f"[green]#{g.id}[/green] {g.script.get('title')} → {g.video_path} (${g.cost_usd:.2f})")
    if send and gens:
        from middleman.deliver.bot import send_generations

        asyncio.run(send_generations(gens))


@accounts_app.command("find")
def accounts_find(add: int = typer.Option(None, help="how many clear competitors to add (default from settings)")) -> None:
    """Find competitors on Instagram (search + Claude judging + activity check, ~$0.3-0.5)."""
    from middleman import discover

    for c in discover.discover(notify=_notify, auto_add=add):
        if c["status"] in ("added", "suggested"):
            console.print(f"[green]{c['status']}[/green] @{c['username']} ({c.get('followers', 0):,} followers, "
                          f"score {c.get('score')}): {c.get('reason', '')}")


@app.command("carousel")
def carousel_cmd(voice: str = typer.Option(None, help="voice key = language, e.g. ky or ru_m"),
                 idea: int = typer.Option(None, help="idea id (default: the top idea)"),
                 dry_run: bool = typer.Option(False, "--dry-run", help="placeholder pictures")) -> None:
    """Make a carousel post from an idea."""
    from middleman import ideas

    chosen = ideas.get_idea(idea) if idea else next(iter(ideas.top_ideas(n=1)), None)
    if chosen is None:
        raise typer.BadParameter("no idea found; run `middleman ideas find` first")
    g = pipeline.make_carousel(idea_text=ideas.brief(chosen), voice_key=voice, idea_id=chosen.id, dry_run=dry_run,
                               notify=_notify)
    console.print(f"[green]#{g.id}[/green] {g.script.get('title')}: {len(g.script.get('slides', []))} slides in "
                  f"{g.workdir} (${g.cost_usd:.2f})")


@app.command("install-agent")
def install_agent(load: bool = typer.Option(False, "--load", help="also start it now with launchctl")) -> None:
    """Write a macOS launchd agent that starts the bot at login and restarts it if it stops."""
    import subprocess
    import sys
    from pathlib import Path

    label = "com.middleman.bot"
    logs = home() / "data" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    plist = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    exe = Path(sys.executable).with_name("middleman")
    program = ([str(exe)] if exe.exists() else [sys.executable, "-m", "middleman.cli"]) + ["--verbose", "bot"]
    args = "".join(f"<string>{a}</string>" for a in ["/usr/bin/caffeinate", "-i", *program])
    plist.parent.mkdir(parents=True, exist_ok=True)
    plist.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{label}</string>
  <key>ProgramArguments</key><array>{args}</array>
  <key>WorkingDirectory</key><string>{home()}</string>
  <key>EnvironmentVariables</key><dict><key>MIDDLEMAN_HOME</key><string>{home()}</string>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>{logs / "bot.log"}</string>
  <key>StandardErrorPath</key><string>{logs / "bot.log"}</string>
</dict></plist>
""")
    console.print(f"Wrote {plist}")
    console.print("The bot runs under caffeinate -i, so the Mac doesn't go to idle sleep while it runs (closing the "
                  "lid still sleeps a MacBook).")
    if load:
        subprocess.run(["launchctl", "bootout", f"gui/{subprocess.check_output(['id', '-u']).decode().strip()}", str(plist)],
                       check=False, capture_output=True)
        subprocess.run(["launchctl", "bootstrap", f"gui/{subprocess.check_output(['id', '-u']).decode().strip()}", str(plist)],
                       check=True)
        console.print("Started. Logs: data/logs/bot.log. Stop it with: launchctl bootout gui/$(id -u) " + str(plist))
    else:
        console.print("Start it with: uv run middleman install-agent --load  (stop any bot running in a terminal first)")


@app.command()
def bot() -> None:
    """Start the Telegram bot (long-running)."""
    from middleman.deliver.bot import main

    main()


@app.command()
def web(host: Annotated[str, typer.Option(help="127.0.0.1 locally; 0.0.0.0 on a server")] = "127.0.0.1",
        port: Annotated[int, typer.Option()] = 8000) -> None:
    """Start the web app: the public iMessage page, the Linq webhook, /api/*, and the Luxor and Shelled demos."""
    import uvicorn

    from middleman.web.app import create_app

    console.print(f"Middleman web: http://{host}:{port}  (Luxor demo: /luxor, weekly plan: /plan, Linq webhook: /webhooks/linq)")
    uvicorn.run(create_app(), host=host, port=port, log_level="info", access_log=False)


@app.command("contact-card")
def contact_card(share: bool = typer.Option(False, "--share", help="also send it into every iMessage chat of the line"),
                 image_url: str = typer.Option(None, help="photo URL (default: imessage.contact_card_image_url)")) -> None:
    """Set the line's iMessage contact card on Linq: the name and photo people see (the Shipmas mascot)."""
    import hashlib
    import time
    from pathlib import Path

    from middleman.imessage.linq import LinqSync

    s, im = get_secrets(), get_settings().imessage
    if not (s.linq_api_token and s.linq_phone_number):
        raise typer.BadParameter("LINQ_API_TOKEN and LINQ_PHONE_NUMBER must be set")
    if not image_url:
        # Linq copies the photo to its own CDN: a version tag from the picture's bytes makes it fetch a new one
        photo = Path(__file__).resolve().parent / "web" / "pages" / "contact-card.jpg"
        tag = f"?v={hashlib.sha256(photo.read_bytes()).hexdigest()[:10]}" if photo.exists() else ""
        image_url = im.contact_card_image_url + tag
    linq = LinqSync(s.linq_api_token, s.linq_api_base_url)
    card = linq.set_contact_card(s.linq_phone_number, im.contact_card_name, image_url)
    console.print(f"Contact card: {card.get('first_name')} · active={card.get('is_active')}")
    if not share:
        return
    sent, skipped, failed = 0, 0, 0
    for chat in linq.chats(s.linq_phone_number):
        if str(chat.get("service") or "").upper() in ("SMS", "RCS") or not chat.get("id"):
            skipped += 1
            continue
        status = linq.share_contact_card(str(chat["id"]))
        if status < 300:
            sent += 1
        else:
            failed += 1
            console.print(f"  share answered {status}")
        time.sleep(0.5)
    console.print(f"Shared into {sent} chat(s); {skipped} SMS/RCS skipped; {failed} failed.")


@app.command()
def cost() -> None:
    """Spending today and over the last 7 days."""
    for title, d in (("Today", costs.breakdown(1)), ("Last 7 days", costs.breakdown(7))):
        console.print(f"[bold]{title}: ${sum(d.values()):.2f}[/bold]  " + ", ".join(f"{k} ${v:.2f}" for k, v in d.items()))


if __name__ == "__main__":
    app()
