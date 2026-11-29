# Job Monitor Bot

Automated job-search bot that checks companies' job boards directly (Greenhouse, Lever, Ashby, Recruitee), searches Google (via [Serper.dev](https://serper.dev)) across job-board domains, and reads [StartupMap](https://startupmap.one/jobs) and the [Startup Jobs](https://startup.jobs) API, then sends Telegram notifications for new postings matching your keywords. Runs on GitHub Actions with zero infrastructure costs.

## Features

- **Google search via Serper.dev** — Real Google results across job-board domains using a single API key (no Google Cloud project or Custom Search Engine to set up)
- **Direct job-board checks** — A self-building watchlist of companies on Greenhouse, Lever, Ashby and Recruitee whose boards are read through their free public APIs on every run: new roles within hours of posting, with real location, workplace type and (where given) salary
- **Combined-site queries** — One Google query per keyword per site group via `(site:a OR site:b …)`, split so each stays under Google's ~32-word limit; a second page is fetched only when the first is full
- **StartupMap** — Jobs at European startups, collected daily from their own career pages; no key needed. The bot reads the public job sitemap and opens only the pages of mobile roles, once each; alerts link to the company's own posting and show salary and visa sponsorship where given
- **Startup Jobs API** — Another free source with structured location, workplace type and salary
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
  max_pages_per_query: 2 # page 2 only when page 1 came back full
  serper_min_hours_between_runs: 12 # Google search at most every 12h; boards are checked every run
  serper_time_filter: "qdr:d" # past day; qdr:h/d/w/m/y or "" for none
  serper_countries: [] # optional Google country bias; each country multiplies credits
  query_negative_terms: [] # e.g. ["onsite", "hybrid"] to exclude those words from queries

# Each keyword becomes one combined query per site group.
keywords:
  - '"React Native"'
  - '("iOS Developer" OR "iOS Engineer" OR "Swift Developer" OR "Swift Engineer")'
  - '("Mobile Developer" OR "Mobile Engineer")'

sites:
  - domain: "greenhouse.io"
    name: "Greenhouse"
    group: 1
  - domain: "teamtailor.com"
    name: "Teamtailor"
    group: 2
```

Credits per Google search = `#keywords × #site groups` (+1 for each extra page). With 3 keywords, 2 groups and a search every 12h that's ~12 credits/day, plus up to 15 credits a week for the discovery search (pages of 10: free Serper accounts reject more than 10 results per request).

### `sites_config.yaml` — filtering, alerts, runtime tuning

- `ignore_companies` — companies never alerted on from any source and never added to the board watchlist (e.g. the aggregator `Jobgether`, which reposts other companies' jobs). Matched on the company name or the name in the job link, ignoring case, punctuation and Inc/Ltd/GmbH-style suffixes.
- `job_boards` — direct checks of company boards: `max_job_age_days` (only alert on jobs first posted within this window, so a newly watched company's long-open roles don't arrive as "new"), `remove_after_failures`, `max_companies`, the weekly `discovery_*` search that grows the watchlist, and `companies` to always watch (e.g. `"greenhouse:stripe"`, `"lever:palantir"`, `"ashby:ramp"`, `"recruitee:bunq"`). The watchlist itself is saved alongside the seen jobs in the Actions cache. These jobs follow the same region rules as Google results.
- `startup_jobs` — the Startup Jobs source: `search_terms` (one API search each, over job titles and company names), `lookback_days` (keep above 1 day plus the schedule interval, since scraped listings reach the API ~24h after going live), and paging. Free tier: 20 requests/minute, last 14 days of listings. Per the API terms, alerts link the job title to the startup.jobs page and credit "Startup Jobs".
- `startupmap` — the StartupMap source (no key): `lookback_days` (job pages posted within this window are opened, once each; going further back than `max_job_age_days` finds more companies to watch), `max_job_age_days` (only these are sent), `max_pages_per_run` and the gap between requests. It reads `sitemap-jobs.xml` and the job pages, both allowed by StartupMap's robots.txt (only `/api` is off-limits), and identifies itself as `job-monitor-bot/1.0`. Job links on Greenhouse/Lever/Ashby/Recruitee add the company to the board watchlist. Same region rules as Google results, plus `exclude_country_codes`. Mobile roles there are few (a handful a month) but European.
- `location_filter` — an optional remote-only mode (off by default) plus an always-on `exclude_location_terms` list. Any result whose title or snippet contains one of these phrases as whole words (case and punctuation ignored) is dropped: roles located in India, and remote roles restricted to the US/Canada, the Americas/LATAM or APAC (e.g. "Remote (US only)", "must reside in Canada").
- `location_filter.exclude_country_codes` — drops jobs by country where the source gives one (Startup Jobs, Lever/Recruitee boards, StartupMap; by default South Asia and APAC except Japan/Korea). For Startup Jobs this list alone decides location, so its Americas jobs are kept; the other sources also get the `exclude_location_terms` phrases. Jobs with no country are kept.
- `title_filter` — only results whose job title contains one of `title_must_include_any` (e.g. `ios`, `react native`, `swift`, and "mobile" only next to a software word like `mobile engineer` / `engineer mobile` / `mobile app`) **and** one of `title_must_also_include_any` (job-type words like `engineer`, `developer`, `lead`, incl. German/French forms), and none of `title_exclude_any` (e.g. the city of Mobile, AL), are sent. Use `[]` to turn any part off.
- `notifications` — failure alerts (repeated every `alert_repeat_hours` while a problem lasts, plus a "back to normal" message) and the daily heartbeat (first run at or after `heartbeat_hour_utc`).
- `request` — HTTP timeouts/retries and seen-jobs retention.

## CLI Options

| Flag        | Description                                                          |
| ----------- | -------------------------------------------------------------------- |
| `--dry-run` | Search but don't send notifications or update `seen_jobs.json`       |

## How It Works

1. **Load seen jobs** from `seen_jobs.json`
2. **Search** — Google via Serper (one `(site:… OR …)` query per keyword per site group, at most every 12h; results on Greenhouse/Lever/Ashby/Recruitee also add their company to the watchlist), a weekly wide discovery search, StartupMap's job sitemap (opening only new mobile job pages), a direct check of every watched company's job board, then one Startup Jobs API search per `search_terms` entry
3. **Filter** — drop excluded locations/region restrictions, titles outside the title filter, and (if enabled) non-remote roles
4. **Deduplicate** by canonical URL, and by company + title across sources (sources that link to the company's own posting win over Startup Jobs for the same role)
5. **Send Telegram notification** with retries
6. **Persist seen jobs** only after a successful notification, saved to the GitHub Actions cache (restored on the next run)

## Adding Job Boards

Add a domain to the `sites:` list in `google_search_sites.yaml`, in a group with room (keep each group's query under ~32 words; the bot logs a warning if one goes over):

```yaml
sites:
  - domain: "newsite.com"
    name: "New Site"
    group: 2
```

It's automatically folded into that group's query for each keyword. To always watch a particular company's board directly, add it to `job_boards.companies` in `sites_config.yaml`.

## Cadence & Latency

Watched company boards are checked on every run, so new roles there arrive within one schedule interval of being posted. Google search runs at most every `serper_min_hours_between_runs` (12h), so roles at companies not yet on the watchlist can take up to that long plus Google's own indexing delay. Change the `cron` in `.github/workflows/job-monitor.yml`:

```yaml
- cron: "17 */4 * * *" # every 4 hours at :17 (default)
```

More frequent runs cost nothing extra for the board checks; Serper credits depend on `serper_min_hours_between_runs`. Avoid minute `0`: GitHub delays or skips scheduled runs most often at the top of the hour.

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
