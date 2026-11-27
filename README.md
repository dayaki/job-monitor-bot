# Job Monitor Bot

Automated job-search bot that searches Google (via [Serper.dev](https://serper.dev)) across job-board domains, plus the [Startup Jobs](https://startup.jobs) API, and sends Telegram notifications for new postings matching your keywords. Runs on GitHub Actions with zero infrastructure costs.

## Features

- **Google search via Serper.dev** — Real Google results across job-board domains using a single API key (no Google Cloud project or Custom Search Engine to set up)
- **Combined-site queries** — One query per keyword spans all boards via `(site:a OR site:b …)`, so every run covers everything
- **Startup Jobs API** — A second, free source with structured location, workplace type and salary
- **Filtering** — A title filter (only iOS / React Native / mobile titles), an exclude list that drops roles restricted to regions you can't work from, and an optional remote-only mode with a visa/relocation exception
- **Duplicate detection** — Tracks seen jobs by canonical URL (apply pages and Greenhouse host variants count as the same posting), and skips the same role at the same company when a second source finds it
- **Telegram notifications** — Get instant alerts on your phone, plus a daily heartbeat and failure alerts (sent once, not every run)
- **GitHub Actions** — Runs automatically on a schedule (every 4 hours by default)

## Quick Start

### 1. Fork this repository

### 2. Get a Serper API key

Sign up at [serper.dev](https://serper.dev) (free tier, ~2,500 one-time credits) and copy your API key. No Google Cloud project or Programmable Search Engine is needed — Serper queries Google directly.

### 3. Set up GitHub Secrets

Go to **Settings → Secrets and variables → Actions** and add:

| Secret               | Required | Description                                                          |
| -------------------- | -------- | -------------------------------------------------------------------- |
| `TELEGRAM_BOT_TOKEN` | ✅       | Your Telegram bot token from [@BotFather](https://t.me/BotFather)    |
| `TELEGRAM_CHAT_ID`   | ✅       | Your Telegram chat ID (use [@userinfobot](https://t.me/userinfobot)) |
| `SERPER_API_KEY`     | ✅       | API key from [serper.dev](https://serper.dev)                        |
| `STARTUPJOBS_API_KEY` | ✅ (if `startup_jobs.enabled`) | Free key from [startup.jobs/account/api_keys](https://startup.jobs/account/api_keys) |

Keywords and target job boards are configured in `google_search_sites.yaml` (not a secret).

### 4. Enable GitHub Actions

The workflow runs automatically every 4 hours. You can also trigger it manually from the **Actions** tab.

## Local Development

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

export TELEGRAM_BOT_TOKEN="your_token"
export TELEGRAM_CHAT_ID="your_chat_id"
export SERPER_API_KEY="your_serper_key"
export STARTUPJOBS_API_KEY="sj_..."

# Dry run: search but don't send notifications or update seen_jobs.json
python job_monitor.py --dry-run
```

## Configuration

### `google_search_sites.yaml` — what to search for

```yaml
settings:
  enabled: true
  max_results_per_query: 10
  serper_time_filter: "qdr:d" # past day; qdr:h/d/w/m/y or "" for none
  serper_countries: [] # optional Google country bias; each country multiplies credits
  query_negative_terms: [] # e.g. ["onsite", "hybrid"] to exclude those words from queries

# Each keyword becomes ONE combined query across all sites below.
keywords:
  - '"React Native"'
  - '("iOS Developer" OR "iOS Engineer" OR "Swift Developer" OR "Swift Engineer")'
  - '("Mobile Developer" OR "Mobile Engineer")'

sites:
  - domain: "greenhouse.io"
    name: "Greenhouse"
  - domain: "lever.co"
    name: "Lever"
```

Searches/day = `#keywords × runs/day`. At 3 keywords and 6 runs/day that's ~18 — comfortably within Serper's free tier (~2,500 credits ≈ 20 weeks).

### `sites_config.yaml` — filtering, alerts, runtime tuning

- `startup_jobs` — the Startup Jobs source: `search_terms` (one API search each, over job titles and company names), `lookback_days` (keep above 1 day plus the schedule interval, since scraped listings reach the API ~24h after going live), and paging. Free tier: 20 requests/minute, last 14 days of listings. Per the API terms, alerts link the job title to the startup.jobs page and credit "Startup Jobs".
- `location_filter` — an optional remote-only mode (off by default) plus an always-on `exclude_location_terms` list. Any result whose title or snippet contains one of these phrases as whole words (case and punctuation ignored) is dropped: roles located in India, and remote roles restricted to the US/Canada, the Americas/LATAM or APAC (e.g. "Remote (US only)", "must reside in Canada").
- `location_filter.exclude_country_codes` — drops Startup Jobs results by country (by default South Asia and APAC except Japan/Korea). For Startup Jobs this list alone decides location; the `exclude_location_terms` phrases only apply to Google results, which have no country. Jobs with no country are kept.
- `title_filter` — only results whose job title contains one of `title_must_include_any` (e.g. `ios`, `react native`, `swift`, and "mobile" only next to a software word like `mobile engineer` / `engineer mobile` / `mobile app`) **and** one of `title_must_also_include_any` (job-type words like `engineer`, `developer`, `lead`, incl. German/French forms), and none of `title_exclude_any` (e.g. the city of Mobile, AL), are sent. Use `[]` to turn any part off.
- `notifications` — failure alerts (repeated every `alert_repeat_hours` while a problem lasts, plus a "back to normal" message) and the daily heartbeat (first run at or after `heartbeat_hour_utc`).
- `request` — HTTP timeouts/retries and seen-jobs retention.

## CLI Options

| Flag        | Description                                                          |
| ----------- | -------------------------------------------------------------------- |
| `--dry-run` | Search but don't send notifications or update `seen_jobs.json`       |

## How It Works

1. **Load seen jobs** from `seen_jobs.json`
2. **Search** — one combined `(site:… OR …)` Google query per keyword via Serper, then one Startup Jobs API search per `search_terms` entry
3. **Filter** — drop excluded locations/region restrictions, titles outside the title filter, and (if enabled) non-remote roles
4. **Deduplicate** by canonical URL, and by company + title across sources (Google results win over Startup Jobs for the same role)
5. **Send Telegram notification** with retries
6. **Persist seen jobs** only after a successful notification, saved to the GitHub Actions cache (restored on the next run)

## Adding Job Boards

Add a domain to the `sites:` list in `google_search_sites.yaml`:

```yaml
sites:
  - domain: "newsite.com"
    name: "New Site"
```

It's automatically folded into each keyword's combined query — no other setup needed.

## Cadence & Latency

Because every run covers all keywords and boards, your worst-case alert latency equals the schedule interval. Change the `cron` in `.github/workflows/job-monitor.yml`:

```yaml
- cron: "17 */4 * * *" # every 4 hours at :17 (default)
```

More frequent = fresher alerts but more Serper credits; less frequent stretches the free tier. Avoid minute `0`: GitHub delays or skips scheduled runs most often at the top of the hour.

## Troubleshooting

### Jobs not showing up?

- Run `python job_monitor.py --dry-run` locally with `SERPER_API_KEY` set.
- Check the GitHub Actions logs — the `google_last_error` line in **Operational Metrics** reports the exact Serper error, and failures are also pushed to Telegram.
- Broaden or adjust the `keywords` in `google_search_sites.yaml`.

### Out of Serper credits?

Serper answers `HTTP 400: Not enough credits`. You'll get one Telegram alert (then a reminder every 24h while it lasts), and each affected Actions run is marked failed. Top up or upgrade your Serper plan — or, if you switch accounts, update the `SERPER_API_KEY` secret (`gh secret set SERPER_API_KEY`). To use fewer credits, lower the cron frequency or trim keywords.

### Duplicate notifications?

- Dedup state lives in the Actions cache (`seen-jobs-*`). If the cache is evicted (rare — it's accessed every run), you may get a one-time repeat batch. Check the "Restore/Save seen jobs" steps in the Actions logs.

## License

MIT
