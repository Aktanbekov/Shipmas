# From MVP to production

The MVP runs on one Mac, with one brand and one pipeline (competitor accounts). This is the plan to make it a
dependable production system. The order is by value: earlier items unblock or de-risk later ones.

## 1. Infrastructure (move off the laptop)

- **Docker Compose on a VPS** (Hetzner / Fly / Railway): `bot` (webhook mode), `worker-analysis`
  (CPU: OpenCV/ffmpeg), `worker-generation` (I/O-bound API calls), `postgres`, `redis`.
- **Postgres** instead of SQLite (SQLModel models carry over; add Alembic migrations).
- **Object storage** (Cloudflare R2 / S3) for renders, covers and scene assets; local disk is only scratch space.
- **Job queue** (arq on Redis): one job per post analysis and per generation stage; retries with backoff,
  per-stage timeouts, a dead-letter list surfaced in `/status`.
- **Higgsfield webhooks** instead of polling (keep polling as recovery), with signature verification.
- **Local Telegram Bot API server** to lift the 50 MB upload cap to 2 GB (longer / higher-bitrate videos).
- Secrets in the platform's secret manager; daily DB backups; health checks.

## 2. Pipeline 2: topic and keyword discovery

- Scrape hashtag/search feeds daily for configured topics (Apify search/hashtag actors), snapshotting
  views over time.
- Rank by **velocity** (views/hour across snapshots) and by outlier score relative to each poster's own
  baseline (scrape the poster's recent posts lazily for the top candidates).
- **Trend detection**: sounds, formats and hook types whose share of outliers is rising week over week.
  Feed "trending now" into the script writer.

## 2b. Autopilot (done, 2026-12-10)

Ideas from competitor hits, comments, forwarded student questions and series → a weekly plan (paired languages,
posting days) → videos made within the daily budget → review pack with Approve all → posting reminders. See the
README. Next: posting it automatically (below) and ranking ideas by the leads they bring.

## 3. Feedback loop (the long-term edge)

- **Auto-posting after Approve** (next for the autopilot: approved slots already carry their posting time): Instagram Graph API content publishing (Business/Creator account) and
  TikTok Content Posting API (needs app review). Apply AI-generated labels automatically.
- **Leads per post**: a one-tap "+1 lead" in Telegram (and DM keywords) per posted slot; ideas, formats and
  languages ranked by qualified leads per 1,000 accounts reached, fed back into idea scores and the week's language mix.
- **Own-post analytics**: pull views, average watch time, retention, shares and saves for your posts
  (Instagram insights / TikTok API, or a TikTok Studio export import as a first step).
- **Rule scorecards**: each playbook rule tracks wins/losses on your own posts; rules that don't help get
  demoted, and the playbook prompt receives the scorecard.
- **A/B hooks**: same body, two hooks, posted at comparable times; the retention at 3s decides the winner.
- Use Approve/Reject reasons as preference data for the script writer (few-shot examples of liked/disliked scripts).

## 4. Stronger analysis

- When there are more than ~300–500 labeled posts: a gradient-boosted model (LightGBM) on timeline + label features
  with SHAP attributions, cross-validated by account (generalizes across creators, not memorizing one).
- Age-adjusted outlier scores from view-growth curves (needs snapshots), so recent posts can be scored early.
- Mine timestamped comments ("0:07 lol") to find the moments people react to.
- Optional second opinion from a native-video model on the top outliers.
- Sound features: BPM, beat-sync of cuts, music vs speech ratio.

## 5. Generation quality

- **Consistency**: Higgsfield Soul ID / reference-image identity for a recurring presenter or mascot;
  keep a style reference image per brand.
- **Variants**: generate 2–3 scripts per run, score them automatically against the playbook with an LLM judge,
  and render only the best (or render the top two and let the user choose).
- **Templates**: Remotion (or a richer ffmpeg template) for animated captions, progress bars, product shots and B-roll overlays.
- **Eval set** for scripts built from approve/reject history; prompt changes are measured against it before shipping.
- Lip-synced talking-head option (avatar models) for formats where faces win.

## 6. Real-footage stage

- Upload a clip library (Telegram or a web form) → auto-tag with vision labels + CLIP embeddings.
- The script stage chooses real clips first by semantic search and fills gaps with AI clips.
- Mixed timelines need per-clip color matching and loudness normalization.

## 7. Multiple startups

- Brand profiles: each has its own accounts, playbooks, budgets, voice, style references and Telegram chat.
- A read-only web dashboard (reports, queue, costs, scorecards) once more than one person uses it.

## 8. Operations and compliance

- Error tracking (Sentry), structured logs, a daily digest in Telegram (runs, failures, spend, budget alerts).
- A second scraping provider (EnsembleData / ScrapeCreators) behind the same interface for resilience.
- Spend caps per provider as well as the global daily cap; monthly budget alerts.
- Data policy: delete competitor media after analysis (already the default), keep only features/metadata,
  never reuse competitor footage, scripts or audio, scrape only through providers (never with your own accounts),
  and keep platform AI-content labelling on.

## Suggested sequence

| Phase | Scope | Outcome |
|---|---|---|
| P1 (1–2 wks) | Infra move: Docker, Postgres, R2, queue, webhooks | Runs 24/7, survives failures |
| P2 (1–2 wks) | Feedback loop v1: auto-post + own-post metrics + rule scorecards | Playbook learns from *your* results |
| P3 (1 wk) | Pipeline 2 + trend detection | Fresh topics and sounds every day |
| P4 (2 wks) | Generation quality: variants + judge + consistency + templates | Fewer rejects per approved video |
| P5 | Stronger analysis (LightGBM/SHAP), real footage, multi-brand | Scale across startups |
