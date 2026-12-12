# Shipmas at Merry Shipmas

- **Main Challenge: Linq · One Text Away.** Shipmas moves from Telegram to iMessage, the channel people in
  the US actually use. The first task that runs fully in iMessage is the content idea list: text ideas, cross
  them off when you post, ask what's left. Ideas texted from your own number go straight into the autopilot's
  queue.
- **Power-Up: Luxor Agent Cloud.** Before Shipmas pays for voice and video, an agent runs the script checks as
  tests in a Luxor Sandbox and explains the first failing test (`/luxor`).
- **Power-Up: Shelled AI.** Planning the week together: posting slots, conflicts, recovery without losing your
  picks. The local reference prototype is at `/plan`. The real feature is meant to be built in Shelled (prompt
  below).

## Run it (no login, no keys needed)

```bash
uv sync
uv run middleman web          # http://127.0.0.1:8000
uv run pytest -q              # all offline
```

| Path | What |
|---|---|
| `/` | public page: **Text START** button (opens iMessage), web simulation, last five redacted turns |
| `/api/health` | what is configured, booleans only |
| `/api/turns` | the last five turns, redacted (items show as ‹item›, chats are hashed) |
| `/api/brain` | web test of the same brain (GET: the spec's two texts, `pass: true`; POST `{"text": …}`). A simulation, not iMessage |
| `/webhooks/linq` | Linq webhook |
| `/luxor` | Luxor Power-Up demo |
| `/plan` | Shelled prototype |

## iMessage via Linq

How a text is handled (`src/middleman/imessage/`): verify the Standard Webhooks signature (`webhook-id`,
`webhook-timestamp`, `webhook-signature`, HMAC-SHA256, 5-minute window) → parse `message.received` (payload
versions 2025-01-01 and 2026-02-03) → dedupe on `event_id` → update the chat's list → answer 200 → send the
reply with `POST /chats/{chat_id}/messages` **only if `LINQ_REPLIES_ENABLED=true`** → report the message to
Merry Shipmas (hashed sender, channel `linq`). Phone numbers are never stored; logs carry only a short chat
hash and what the text did ("cross off 1 · what's left"). The bot never texts first.

Steps that need you (credentials, a public URL, a phone):
1. Get Linq sandbox access: https://linqapp.com/s/events/merry-shipmas (December 11, 2026 through January 1, 2027,
   Pacific time). Don't activate a paid plan for this. A shared line is available with `npx @linqapp/cli`.
2. Make the app reachable over HTTPS: either a server, or a tunnel to your Mac (for example
   `cloudflared tunnel --url http://localhost:8000`).
3. In Linq, subscribe a webhook to `message.received` with target
   `https://YOUR-HOST/webhooks/linq?version=2026-02-03`. Put the API token and the `whsec_…` signing secret in
   `.env` (`LINQ_API_TOKEN`, `LINQ_WEBHOOK_SECRET`), plus `LINQ_PHONE_NUMBER` for the button and your own
   number in `LINQ_OWNER_HANDLES`. Restart `uv run middleman web --host 0.0.0.0`.
4. Text **START** to the line from an iPhone or Mac. `/api/turns` shows the turn with `"delivery": "held"`.
5. Turn real replies on: `LINQ_REPLIES_ENABLED=true`, restart, and text again. The turn now shows `"sent"`.
6. Merry Shipmas tracking: copy the snippet from **My Project → Connect your app** into `.env` as
   `MS_INGEST_URL` and `MS_INGEST_KEY` (this key is separate from Linq's). Check that `tracking.sender_id()`
   hashes the sender the same way the snippet does. If tracking fails, it is logged and the reply is not affected.

## The iMessage assistant (replaces the Telegram buttons)

People text Shipmas like a person ("I need a new video about dorm costs in Turkey"). **Claude Haiku 5.5** reads each
text and picks an action; **Claude Sonnet 5.5** writes and edits the scripts, as before. The finished script is texted
back to read and change. "Make it" gets a price quote first and starts only after a yes in a later text. The
finished MP4 then arrives in iMessage (pre-uploaded to Linq, up to 100 MB).

- **Owner:** the numbers in `LINQ_OWNER_HANDLES` get your projects, competitors, top videos, playbook, budget and
  provider. Set it once in your own terminal: `fly secrets set LINQ_OWNER_HANDLES=+1XXXXXXXXXX -a shipmas-imessage`.
- **Everyone else:** gets their own project and `imessage.guest_allowance_usd` ($2: the setup plus one video) of
  free usage. All guests together are capped at `imessage.guest_daily_cap_usd` ($10, so about 6 new people) per day.
  Everyone counts against the daily budget. These limits are enforced in code (`imessage/actions.py`), not in the
  prompt.
- **Guided setup for new people** (`imessage/onboarding.py`), two questions: their website or one sentence →
  "Got it: <name>" and three sample pictures of their business (UGC, pixel art, 3D cartoon), reply 1, 2 or 3 → their
  first video (about `imessage.video_seconds`, 12 s) arrives by itself about 5 minutes later. Shipmas picks the voice,
  the idea (the best fitting top TikTok of their niche's hashtags, searched quietly while they choose) and the script;
  nothing to read first. Costs: pictures $0.006–0.04 each, the hashtag search about $0.07–0.13, a 12 s video about
  $1.20 (clips are $0.07 a second), so the whole first run is about $1.40. TikTok's *keyword* search returned
  unrelated viral videos, so the niche search reads hashtag pages instead.
- **Later videos:** "another" or "a video about X" → the price → yes → the finished video. "caption" texts the post
  text to copy. A script to read first only when someone asks for one.
- **STOP and START stay fixed and free.** Memory is a chat's last 16 texts, deleted after 48 hours. Logs and
  `/api/turns` carry only the message size and the tools used, never the text.
- **Not moved yet:** the weekly autopilot schedule, photos sent in iMessage, and carousels.
- **Fly trial:** without a card on the Fly account, machines stop after 5 minutes, which kills video jobs. Add one at
  https://fly.io/trial.

## Hosting (Fly.io)

Live at **https://shipmas-imessage.fly.dev**: one always-on machine in `iad` (2 shared CPUs, 2 GB; auto-stop off), a 5 GB encrypted volume at `/app/data` for SQLite, and a health check on `/api/health`. The image
leaves out `.env`, `data/` and `private/`. Secrets live in Fly's secret store.

```bash
fly deploy --remote-only --ha=false          # ship a new version
fly secrets list                             # names only
fly logs                                     # carries only redacted turn summaries
```

To add a secret without printing it, pipe `KEY=value` lines into `fly secrets import`. The Linq webhook
subscription points at `https://shipmas-imessage.fly.dev/webhooks/linq?version=2026-02-03`. The iMessage lists on
Fly are separate from the database on your Mac.

## Luxor Sandbox

`src/middleman/powerups/script_check.py`: `LuxorRunner` (luxor-ai SDK) and `MockRunner` (deterministic, offline,
labeled SIMULATED). A live run creates a sandbox (no outbound network, 1 vCPU, 5-minute lifetime cap), writes
`craft.py`, `checks.py`, `test_script.py` and `script.json`, and runs `python3 -m unittest -v test_script` with a
60 s timeout. It then parses the output, explains the first failure, and terminates the sandbox in a `finally`.
The script typed into the page is data and is never executed. `LUXOR_API_KEY` stays on the server. Public live
runs are capped (`LUXOR_LIVE_RUNS_PER_HOUR`, default 6).

To prove real execution (a mock or a screenshot is not enough):
1. Create a Luxor account. The $100 credit needs a card, so that's your decision. Put the key in `.env` as
   `LUXOR_API_KEY`, then run `uv sync --extra luxor`.
2. `uv run middleman web`, open `/luxor`, press **Run in Luxor Sandbox**. The result shows the **LIVE** badge,
   the sandbox id, the exit code and "terminated the sandbox".
3. Publish the proof: a public GitHub repo with this code, plus the live link to `/luxor` on your deployed app,
   where judges can press the button themselves.

## Shelled AI

The prototype at `/plan` is local and was **not** built in Shelled. To qualify, build the feature in Shelled with
this prompt, then save one proof: a Shelled share link, a repo or commit link from Shelled's pull request, or a
screenshot of the live preview.

> Build a "Plan the week together" page for a small content team. Sample data: 7 posting slots (Mon, Tue, Thu,
> Fri, Sat 19:00 Reels; Wed and Sun 13:00 carousels) and 6 video ideas; Saturday is already taken by
> "autopilot". Each person picks ideas into slots as a draft (kept in localStorage) and confirms once. The server
> saves all picks or none: if a picked slot was taken by someone else, or the idea is already planned in another
> slot, return 409 with the conflicts and, for each taken slot, the nearest free slot of the same kind. The page
> keeps the draft, marks conflicting slots red and offers a one-tap "Move to <slot>", then you confirm again. Add
> a "Simulate: teammate takes one of my slots" button and a Reset button. Label everything "sample data". Tests:
> confirm succeeds; different picks give a different plan; a conflict keeps the draft, and moving then confirming
> succeeds. No login, no external services.

## 30-second walkthrough for a judge

1. **0–10 s, iMessage.** Open the public page and tap **Text START**. Text "Add idea: Korea without Korean, and dorm
   costs in Turkey", then "Posted the Korea one. What's left?". The reply is "Just dorm costs in Turkey."
   `/api/turns` shows the same turns, redacted.
2. **10–20 s, Luxor.** On `/luxor`, press **Run in Luxor Sandbox**. You get the LIVE badge and a sandbox id. The first
   failing test is "Hook lands in 4 seconds", explained in plain words, and the sandbox is terminated. Shorten the
   hook and run again.
3. **20–30 s, plan.** On `/plan`, pick two ideas, press **Simulate: teammate takes one of my slots**, then
   **Confirm**. The slot turns red and your pick is kept. Press **Move to …** and confirm again: it's saved.
