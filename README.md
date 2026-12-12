# Shipmas

Internal tool (code package and CLI: `middleman`) that learns what makes competitor short videos over-perform and produces new
AI-generated Reels/TikToks using those patterns. Finished videos arrive in Telegram with the cover,
caption, hashtags, and buttons to approve, reject or regenerate.

```
competitor accounts ─▶ scan stats (Apify) ─▶ rank ─▶ best + typical videos: per-second timeline + Claude labels
                                                                   │
            Telegram ◀── assemble (ffmpeg) ◀── clips (Higgsfield/fal) ◀── voice (ElevenLabs) ◀── script (Claude) ◀── playbook
```

## How it decides what works

1. **Rank every post from its stats alone** (cheap: one Apify listing of the newest 100 posts, no videos).
   Each post is compared with its own account *at the time it went up*:
   - **views vs usual**: views ÷ the median of the 20 posts published closest in time, so a growing or
     shrinking account is compared with itself at that moment, not with its all-time median.
   - **engagement vs usual**: shares, saves, comments and likes compared with what the account usually gets
     *for that many views* (engagement rates drop as videos reach strangers, so low-view posts seen mostly by
     followers do not look like hits). Small counts are shrunk toward "usual" (2 shares on a tiny video prove
     nothing). Shares and saves count most, then comments, then likes.

   Tiers: **viral** (≥ 3× usual views; a post younger than 3 days counts once it gets there), **hidden gem**
   (ordinary views, ≥ 1.8× usual engagement: the audience loved it but it wasn't pushed), **above average**,
   **typical** (0.5–1.5×), below average, too new.
2. **Analyze only the best and a few typical ones.** Per competitor: up to 6 viral, 3 hidden gems (topped up
   with above-average videos when there are fewer than 3 winners) and the 5 most typical videos. Only these are
   downloaded, transcribed and labeled; already analyzed videos are never paid for again. A scan from the last
   20 h is reused; later scans only refresh the newest 30 posts. Each analyzed video becomes a per-second
   timeline: cuts, motion (optical flow), faces, loudness, audio onsets, speech timing (word timestamps),
   loop-ending similarity. Claude labels the hook type, format, on-screen text, CTA and open loop from sampled
   frames + transcript.
3. **Compare within each account** (same creator, audience and size), measure the effect size
   (Cliff's delta / prevalence difference), and keep differences that point the same way across accounts.
4. **Playbook.** Claude turns the ranked differences + the best examples (viral and hidden gems) into rules
   with evidence and confidence, a hook bank, and format templates. Scripts are written from the playbook, not
   by copying.

## Setup (macOS)

```bash
brew install ffmpeg uv          # if missing
uv sync                         # creates .venv with all dependencies
cp .env.example .env            # then fill in the keys
uv run middleman doctor         # shows what is still missing
```

Keys you need:

| Service | Used for | Where |
|---|---|---|
| Anthropic | labels, playbook, scripts | console.anthropic.com (or `ant auth login`) |
| ElevenLabs | voiceover + transcription | elevenlabs.io → API keys |
| Apify | TikTok / Instagram scraping | console.apify.com → Settings → Integrations |
| Higgsfield | images + video clips (default provider) | open.higgsfield.ai/api-keys → `HF_API_KEY`, pasted as-is (API balance is separate from a higgsfield.ai plan) |
| fal.ai | optional second video provider | fal.ai/dashboard/keys |
| Telegram | delivery | @BotFather → `/newbot` |

**Telegram chat id:** leave `TELEGRAM_ALLOWED_CHAT_IDS` empty, run `uv run middleman bot`, send `/start`
to your bot; it replies with your id. Put it in `.env` and restart the bot. Only listed chats can use it.

Then, in Telegram, open **🗂 Projects** and describe your startup (see below), and add competitors.
From the terminal:

```bash
uv run middleman accounts add tiktok somehandle
uv run middleman accounts add instagram otherhandle
```

## iMessage (Linq) and the web app

Shipmas also runs in iMessage: text ideas to the line, cross them off when you post, ask "What's left?".
Ideas texted from your own number (`LINQ_OWNER_HANDLES`) go into the active project's idea queue. One command
starts the public page, the Linq webhook, `/api/health`, `/api/turns`, `/api/brain` and the Power-Up demos
(Luxor script checks at `/luxor`, the shared weekly plan at `/plan`):

```bash
uv run middleman web
```

Replies stay off until `LINQ_REPLIES_ENABLED=true`. Setup, privacy rules and proof steps:
[docs/MERRY-SHIPMAS.md](docs/MERRY-SHIPMAS.md).

## Use it

### 🤖 Autopilot: a week of Reels without thinking of topics

Turn it on once (🤖 Autopilot → ▶️ Turn on). Every week (default Sunday 18:00, Asia/Bishkek) it:

0. **Finds competitors** (`discover.py`, once a month while the project has fewer than 10): Claude writes search
   terms from your brand profile (Russian, Kyrgyz, English, your city), one Instagram account search finds who
   uses them, Claude judges each account from its name, bio and size (same service, same audience, same region;
   universities, media and students' pages are out), and the likeliest get a quick check of their newest reels
   (still posting? usual views?). Clear competitors are added (up to 3 a search); the rest come to Telegram with
   ➕ / ✖ buttons. Someone you removed or dismissed is never suggested again. About $0.3–0.5 a search; also on
   demand: 👥 Competitors → 🔎 Find competitors.
1. **Checks competitors** for new hits (refresh scan of the newest 30 posts + analysis of new top videos; the
   playbook is updated only if something new was found). About $0.1–0.3 per competitor.
2. **Finds ideas** (`ideas.py`). One Claude call (~$0.05 for 30 videos) turns every new hit into the *viewer's
   question behind it*, rewritten for your brand: never the competitor's wording, offer or event, and their names
   and contacts are redacted before Claude sees anything. Questions viewers ask in the comments become ideas of
   their own. Each idea is scored: **demand** (how far the video beat its account's usual views and engagement),
   **fit** (would it bring your customers, not just views) and its source; ideas that need facts your profile
   doesn't have (prices, deadlines) are marked and rank lower. Repeats are merged into the existing idea.
   - **📩 Student questions**: forward a question from your DMs to the bot. A question a real person asked ranks
     highest.
   - **📺 Series**: a fixed format with one new episode a week, e.g. *What would it cost to study in ___?* with
     Turkey, South Korea, Germany… Its notes (structure, facts it may state) go into every episode.
3. **Plans the week**: the best ideas (a series episode first), each made in every posting language
   (`autopilot.voices`, default Kyrgyz + Russian) and posted a few days apart; which language goes first
   alternates. Default: 4 Reels on Mon/Tue/Thu/Sat at 19:00, plus **2 carousels** (Wed and Sun at 13:00) of the
   same ideas in alternating languages: the Reel reaches new people, the carousel is what they save and share.
4. **Makes the videos** with AI pictures (it can't wait for ChatGPT pictures), as many as today's budget allows;
   the rest are made on the next check after the budget resets (UTC midnight). A video that fails is retried once.
5. **Sends you the review pack**: every video with the usual buttons, plus **✅ Approve all**. A rejected video
   is remade from the next idea for the same time and language (one more video's cost; `replace_rejected`).
6. **Reminds you to post**: at each posting time the bot sends the video and the caption to copy, with
   📤 Posted / ⏭ buttons. (Automatic posting to Instagram is the next phase.)

The bot checks every 10 minutes, so a run missed while the Mac slept happens as soon as it's back.
**🧪 Test run** shows what next week brings for ~$0.5: the top idea in both languages, real scripts and voices,
placeholder pictures, and it isn't added to the plan. Cost of a normal week: about $2.5–3 per Reel, so ~$10–12
for 4, plus ~$1 for the competitor check and ideas. Keep the daily budget (⚙️ Settings) at least one week's videos
if you want them all on the same evening.

Settings: `autopilot` in `config/settings.yaml` (days, time, timezone, voices, posting days and time).

```bash
uv run middleman ideas find                       # new ideas from competitor hits
uv run middleman ideas ask "Можно ли учиться в Корее без корейского?"
uv run middleman ideas series "What would it cost to study in ___?" "Turkey, South Korea, Germany" --notes "..."
uv run middleman ideas list
uv run middleman accounts find                    # find competitors now
uv run middleman carousel --voice ru_m            # a carousel of the top idea
uv run middleman autopilot run --dry-run --no-send   # the test run
uv run middleman autopilot plan
```

**Carousels** (`generate/carousel.py`): a cover, 5–7 slides and a call-to-action slide at 1080×1350 (Instagram 4:5).
Claude writes them as something worth saving (steps, a checklist, a comparison, a budget breakdown), with the same
facts rules and competitor check as scripts; every slide gets a picture in the project's style (`carousel.pictures`:
all | cover | none) and the text is drawn with a font that has Kyrgyz letters. About $0.1–0.2 each. They arrive as
an album with ✅ / 👎 / 🔄 New carousel; at posting time the bot sends the slides again with the caption. Make one
any time: 🤖 Autopilot → 🖼 Carousel (top idea, in that language), or `uv run middleman carousel --voice ky`.
Colors and slide count: `carousel` in `settings.yaml`.

**Keep it running.** The autopilot lives in the bot. To start the bot at login and restart it if it stops:

```bash
uv run middleman install-agent --load
```

It runs the bot under `caffeinate -i`, so the Mac doesn't idle-sleep while the bot runs (closing a MacBook's lid
still sleeps it). Logs go to `data/logs/bot.log`. Stop any bot running in a terminal first (two bots with one
token conflict).

### Projects (one per startup)

Each project has its own brand profile, competitors, playbooks, videos and cost line; the daily budget and video
settings are shared. Switch with **🗂 Projects** (or `middleman projects use <id|name>`). A competitor added to two
projects is scraped and analyzed once and reused.

**Brand profile.** Instead of a form, send one message describing the startup in your own words (any language):
what it does, for whom, why it's better, real facts you can claim, tone, what to never say. A website link helps;
the page is read too. Claude turns it into a structured profile and asks up to 3 questions about gaps.
Change it by just saying what to change ("audience is also students", "add fact: 12,000 users",
"use voice id abc123"). The script writer may state as fact **only** what is in *Facts videos may state*
(`proof_points`); everything else steers topic and tone. Without facts, videos avoid specific claims.

### Competitors' names and details never reach your videos

1. **Analysis:** the labeler records each competitor video's identifying details (company/product names, people,
   handle, address, website, phone, promo codes). Together with the account handles they form the project's list.
2. **Playbook:** examples are redacted (`[competitor]`, `[link]`, `[phone]`...) before Claude sees them, accounts are
   anonymized ("account 2"), and the finished playbook is redacted again.
3. **Script check:** every script (voiceover, overlays, cover, caption, hashtags, image prompts) is checked for
   those names plus any link, email, @handle, phone number, street address or promo code that isn't your own
   brand's. A failing script is rewritten once; if it still fails, the video stops **before** anything is spent
   on voice or video.

Only words that point to a particular competitor count (its own names, people, handles, address, offers).
The labeler also sees public names and ordinary words (universities, exams, countries, cities, "visa"); Claude
sorts every new word once (about $0.04 for a few hundred; answers are kept, so only new words cost anything)
and those stay usable in your videos. Words not sorted yet are treated as competitor names.

### How scripts are built (every project, any niche)

The playbook decides *what* to say for a niche (angle, hook pattern, format). `generate/craft.py` decides *how*
the lines are built, the same way for every startup:

- **Hook → Build → Explain → Payoff**, one beat per scene. The hook opens inside the strangest, highest-stakes
  moment and plants one question; the payoff answers it near the end, and the last line belongs to the viewer
  (what to notice or do, plus the call to action).
- One concrete thing to show per scene, someone doing something, something new every few seconds, a reset a
  little after the middle, plain spoken words (no "Did you know", "In this video", greetings).
- **Word budget:** seconds × the voice's real pace. The pace (words a minute) is measured from your voiced
  videos (same voice, else same language) once there are 3; until then `generation.speaking_wpm` is used
  (160 English, 140 other languages).
- **Checked before anything is paid for:** total length within ±25% of the target, the hook's first sentence
  short enough to land in ~4 seconds, no scene longer than one clip, no filler opener. A draft that breaks one
  of these gets **one** automatic rewrite (one extra script call: about $0.05 with Sonnet, the average of your script calls so far); the better
  version is kept and the video is never blocked. The preview shows the question, each scene's beat and
  seconds, and any remaining notes.

### Pictures from ChatGPT (default)

With **🖼 Pictures: ChatGPT** in ⚙️ Settings (`generation.picture_source: chatgpt`), tapping 🎬 Make video under a
script does not generate pictures. The bot sends one prompt per scene; make them in **one** ChatGPT chat (so
people look the same), and send the pictures back in order: one by one or as an album, as photos or as files
(JPG, PNG, WebP). A picture with a number as its caption (`3`) replaces that scene's picture. When all are in, the
video is made by itself: the pictures are uploaded to Higgsfield (or fal) and only animated, so there is no
picture cost. Nothing is spent while the bot waits. **🤖 Let AI make them this time** makes that video with the
provider's pictures instead; scheduled runs and 🎨 New visuals also wait for pictures. The 🧪 Test video uses
placeholders (or your pictures, if you already sent them). Only your own use of ChatGPT is involved: the bot never
talks to ChatGPT.

### Telegram

Run `uv run middleman bot`, keep it running, and send `/start`. Everything works from the
**menu at the bottom of the chat**:

| Button | What it does |
|---|---|
| 🤖 Autopilot | the weekly plan: on/off, ▶️ Run now, 🧪 Test run, Reels and carousels per week, 🖼 a carousel now, ✅ Approve all, 💡 Ideas (drop ones you don't want, 🔄 find new ones), 📩 add a student question, 📺 series |
| 🗂 Projects | switch startup, ➕ new project, 📝 brand profile (describe / change / remove) |
| 🎬 New video | pick 1–3 videos → pick a format from the playbook (or 🎲 let the script pick) → pick the voice → the scripts come back as drafts to read, edit or replace with 🔄 New script. **✍️ I have my own script or idea**: send a finished script (your words are kept and split into scenes; [notes in brackets] become pictures) or an idea (a script is written from it), pick the voice, and it comes back as a draft |
| 🔍 Analyze | pick all or one competitor → *Analyze only* or *Analyze + 1 video*, with the estimated cost |
| 👥 Competitors | list, ❌ remove, ➕ add (send a profile link or @handle), 🔎 find competitors automatically. Pasting a TikTok/Instagram profile link anytime also offers to add it |
| 📋 Playbook | the current playbook |
| 📊 Status | what's running (with ⏹ Stop), recent videos, today's spend |
| ⚙️ Settings | video maker (Higgsfield / fal.ai / free test), daily budget, videos per run, viral threshold, costs |

While a job runs, **one progress message updates in place** with a ⏹ Stop button. Stop takes effect at the next
step; clips already sent to a video provider still finish (and are paid for). Every delivered video has
**✅ Approve**, **👎 Reject** (one-tap reasons, or type your own), **🎨 New visuals** (same script and voice) and
**🪝 New hook**, plus **🔄 Completely new script** (a different story, question and hook, not a variation; it
keeps the voice, style and chosen format). On a draft, **🔄 New script** does the same and drops the old draft. To
copy one specific video's format, paste its TikTok or Instagram link (or pick it from 🔍 Analyze) and it is remade
for your brand. Shortcuts: `/video`, `/analyze [handle…]`, `/competitors`, `/status`, `/settings`, `/cost`;
`/autopilot`, `/ideas`,
`/generate [n] [dry]` and `/run [handle…] [dry]` start immediately without the confirmation step.

From the terminal:

```bash
uv run middleman analyze                 # all accounts → top-video tables + playbook
uv run middleman generate --dry-run      # one video with placeholder visuals
uv run middleman generate -n 2 --send    # two real videos, delivered to Telegram
uv run middleman run                     # everything, delivered to Telegram
uv run middleman cost
```

Outputs live in `data/renders/gen_NNNN/` (`final.mp4`, `cover.jpg`, scene images/clips, captions).

### Run the bot all the time (optional)

Keep `uv run middleman bot` in a terminal tab. For a daily automatic run, set `schedule.enabled: true`
and `schedule.time` in `config/settings.yaml`. To survive reboots, use a launchd agent or move to a server
(see `docs/ROADMAP.md`).

## Costs and safety rails

- Every paid call is written to a cost ledger (`/cost`). A **daily budget** (default $15, change it in `/settings`)
  is checked *before* each paid step; video generation estimates the whole batch first (Higgsfield's
  `/estimate` endpoint; fal uses prices from `settings.yaml`) and refuses to start if it would cross the cap.
- Rough cost of one 30s reel: Higgsfield video ~$2.1 (Kling 3.0, $0.0714/s), images ~$0.05, voice ~$0.1,
  Claude ~$0.15–0.5 (Sonnet 5.5). Analyzing a competitor the first time costs roughly $0.5–0.7: the scan of
  100 posts ~$0.25–0.30, up to ~14 analyzed videos (transcription ~$0.008 + Claude labels ~$0.014 each with
  Sonnet 5.5), plus ~$0.2 per playbook. Haiku 5.5 labels cost ~$0.001 but were clearly less accurate on the
  hook/CTA labels in a blind test (see `llm.vision_model` in `settings.yaml`). Re-analyzing is cheaper (30-post
  refresh, only new videos) and free for the scan within 20 h. The confirm screen shows the estimate for the
  chosen competitors. `llm.model` switches playbooks/scripts to Opus 5.5 (about 2× the Claude cost).
- Competitor videos are deleted right after analysis (`analysis.keep_media: false`); only measurements are kept.
  Nothing from competitors (footage, audio, wording) is reused. Patterns only.
- Turn on the platform's AI-generated content label when posting (the Telegram message reminds you).

## Configuration

- `config/settings.yaml`: models, thresholds, provider endpoints, render settings, schedule. The fal and
  Higgsfield model endpoints are plain strings, so switching to a newer model is a config change.
- `config/brand.yaml`: seed for the first project only; brand profiles now live in the database (edit in Telegram).
- `config/accounts.yaml`: optional seed list of competitors (also manageable from Telegram).
- Optional background music: put royalty-free `.mp3` files in `data/music/`; one is mixed under the voice
  with ducking. Trending platform sounds can't be added via API; the message tells you which sound to add in-app.

## Project layout

```
src/middleman/
  config.py db.py models.py costs.py llm.py media.py pipeline.py cli.py projects.py guard.py
  ideas.py autopilot.py discover.py   generate/carousel.py
  ingest/    apify.py tiktok.py instagram.py download.py
  analyze/   metrics.py timeline.py transcribe.py vision.py compare.py playbook.py
  generate/  script.py craft.py voice.py captions.py cover.py assemble.py fonts.py
             video/ base.py higgsfield.py fal.py stub.py
  deliver/   bot.py keyboards.py messages.py
  imessage/  brain.py store.py linq.py handler.py tracking.py models.py   (iMessage list via Linq)
  powerups/  script_check.py checks.py plan_board.py                       (Luxor, Shelled prototype)
  web/       app.py pages/                                               (uv run middleman web)
tests/       unit + end-to-end tests (external APIs mocked; real ffmpeg/OpenCV/SQLite)
```

## Tests

```bash
uv run pytest -q
```

## Known limits of the MVP

- Instagram's public data has no saves and only sometimes shares, so share/save findings come mostly from TikTok.
- Small samples give noisy playbooks; the report flags low confidence. Add more accounts before trusting rules.
- Higgsfield's `/estimate` gives an exact price for Soul images but only a price description for Kling 3.0
  video, so video cost uses `providers.higgsfield.video_usd_per_second` from `settings.yaml` ($0.0714/s, sound off).
  Keep it in sync with Higgsfield's pricing.
- Correlation is not causation: the real test is your own posts' retention (see the roadmap's feedback loop).

Next steps toward production: [docs/ROADMAP.md](docs/ROADMAP.md).
