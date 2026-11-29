"""
Job Monitor Bot - checks companies' job boards, searches Google (via Serper.dev), and reads
StartupMap and the Startup Jobs API for new job postings, then sends Telegram notifications.
Features: async search, retry logic, YAML config, structured logging, heartbeat alerts
"""

import argparse
import asyncio
import aiohttp
import hashlib
import html
import json
import logging
import os
import random
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import yaml

# ============= LOGGING SETUP =============
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(name)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger('job_monitor')

# ============= CONFIGURATION FROM ENVIRONMENT =============
TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '')
TELEGRAM_CHAT_ID = os.getenv('TELEGRAM_CHAT_ID', '')

# Serper.dev — Google search results via a single API key (no Cloud project/CSE).
SERPER_API_KEY = os.getenv('SERPER_API_KEY', '')

# Startup Jobs API — free key from https://startup.jobs/account/api_keys (starts with sj_).
STARTUPJOBS_API_KEY = os.getenv('STARTUPJOBS_API_KEY', '')
STARTUPJOBS_API_URL = 'https://api.startup.jobs/v1/jobs'

# ============= LOAD YAML CONFIG =============
CONFIG_PATH = Path(__file__).parent / 'sites_config.yaml'
GOOGLE_SEARCH_CONFIG_PATH = Path(__file__).parent / 'google_search_sites.yaml'

def load_config() -> dict:
    try:
        if CONFIG_PATH.exists():
            with open(CONFIG_PATH, 'r') as f:
                return yaml.safe_load(f)
        logger.warning(f"Config file not found at {CONFIG_PATH}, using defaults")
        return {'sites': {}, 'request': {}}
    except Exception as e:
        logger.error(f"Error loading config: {e}")
        return {'sites': {}, 'request': {}}

def load_google_search_config() -> dict:
    try:
        if GOOGLE_SEARCH_CONFIG_PATH.exists():
            with open(GOOGLE_SEARCH_CONFIG_PATH, 'r') as f:
                return yaml.safe_load(f)
        logger.warning(f"Google search config not found at {GOOGLE_SEARCH_CONFIG_PATH}")
        return {'settings': {'enabled': False}, 'keywords': [], 'sites': []}
    except Exception as e:
        logger.error(f"Error loading Google search config: {e}")
        return {'settings': {'enabled': False}, 'keywords': [], 'sites': []}

CONFIG = load_config()
REQUEST_CONFIG = CONFIG.get('request', {})
LOCATION_FILTER_CONFIG = CONFIG.get('location_filter', {})
TITLE_FILTER_CONFIG = CONFIG.get('title_filter', {}) or {}
IGNORE_COMPANIES_CONFIG = CONFIG.get('ignore_companies') or []
STARTUPJOBS_CONFIG = CONFIG.get('startup_jobs', {}) or {}
STARTUPMAP_CONFIG = CONFIG.get('startupmap', {}) or {}
JOB_BOARDS_CONFIG = CONFIG.get('job_boards', {}) or {}
NOTIFICATIONS_CONFIG = CONFIG.get('notifications', {})
TIMEOUT = REQUEST_CONFIG.get('timeout', 15)
MAX_RETRIES = REQUEST_CONFIG.get('max_retries', 3)
RETRY_BASE_DELAY = REQUEST_CONFIG.get('retry_base_delay', 1.0)
RETRY_MAX_DELAY = REQUEST_CONFIG.get('retry_max_delay', 10.0)
CONCURRENT_LIMIT = REQUEST_CONFIG.get('concurrent_limit', 10)
SEEN_JOBS_MAX = REQUEST_CONFIG.get('seen_jobs_max', 5000)
SEEN_JOBS_TTL_DAYS = REQUEST_CONFIG.get('seen_jobs_ttl_days', 90)
SEEN_TITLES_TTL_DAYS = REQUEST_CONFIG.get('seen_titles_ttl_days', 30)
TELEGRAM_MAX_RETRIES = REQUEST_CONFIG.get('telegram_max_retries', 3)
TELEGRAM_RETRY_BASE_DELAY = REQUEST_CONFIG.get('telegram_retry_base_delay', 1.0)
TELEGRAM_RETRY_MAX_DELAY = REQUEST_CONFIG.get('telegram_retry_max_delay', 10.0)

SENSITIVE_QUERY_KEYS = {
    'access_token',
    'api_key',
    'authorization',
    'key',
    'password',
    'token',
}


TRACKING_QUERY_KEYS = {
    'ref', 'source', 'fbclid', 'gclid',
    'gh_src',                                          # Greenhouse
    'lever-source', 'lever-source[]', 'lever-origin',  # Lever
}

# Greenhouse serves the same board on two hostnames; collapse them so one posting has one URL.
GREENHOUSE_HOST_ALIASES = {
    'job-boards.greenhouse.io': 'boards.greenhouse.io',
    'job-boards.eu.greenhouse.io': 'boards.eu.greenhouse.io',
}

WELLFOUND_JOB_PATH_RE = re.compile(r'^/(?:company/[^/]+/)?jobs/(\d+)(?:[-/].*)?$', re.IGNORECASE)

# "Apply" sub-pages are the same posting as the job page itself.
APPLY_PAGE_SUFFIXES = (
    ('lever.co', '/apply'),
    ('ashbyhq.com', '/application'),
    ('workable.com', '/apply'),
)


def _host_is(host: str, domain: str) -> bool:
    """True if host is domain or a subdomain of it (so 'clever.co' is not 'lever.co')."""
    return host == domain or host.endswith('.' + domain)


def normalize_job_url(url: str) -> str:
    """Canonicalize a URL for dedup: lowercase scheme/host, drop the fragment, the trailing
    slash, and tracking query params, and fold board-specific variants of the same posting
    (Greenhouse host aliases and embed links, Lever/Ashby/Workable apply pages) together.
    Two links to the same posting collapse to one string."""
    if not url:
        return ''
    try:
        parts = urlsplit(url.strip())
        netloc = parts.netloc.lower()
        netloc = GREENHOUSE_HOST_ALIASES.get(netloc, netloc)
        path = parts.path.rstrip('/') or '/'
        query_pairs = parse_qsl(parts.query, keep_blank_values=True)

        # boards.greenhouse.io/embed/job_app?for=acme&token=123 -> boards.greenhouse.io/acme/jobs/123
        if _host_is(netloc, 'greenhouse.io') and path.lower() == '/embed/job_app':
            params = dict(query_pairs)
            if params.get('for') and params.get('token'):
                path = f"/{params['for']}/jobs/{params['token']}"
                query_pairs = []

        # wellfound.com/company/acme/jobs/123-ios-engineer and wellfound.com/jobs/123-ios-engineer
        # are the same posting -> wellfound.com/jobs/123
        if _host_is(netloc, 'wellfound.com'):
            wellfound = WELLFOUND_JOB_PATH_RE.match(path)
            if wellfound:
                path = f"/jobs/{wellfound.group(1)}"
                query_pairs = []

        for domain, suffix in APPLY_PAGE_SUFFIXES:
            if _host_is(netloc, domain) and path.lower().endswith(suffix):
                path = path[: -len(suffix)] or '/'
                break

        clean_query = []
        for key, value in query_pairs:
            lowered = key.lower()
            if lowered.startswith('utm_') or lowered in TRACKING_QUERY_KEYS:
                continue
            clean_query.append((key, value))
        return urlunsplit((parts.scheme.lower(), netloc, path, urlencode(clean_query), ''))
    except Exception:
        return url.strip()


def company_slug_from_url(url: str) -> str:
    """The company's board slug from a job-board URL, e.g. jobs.lever.co/<acme>/…, or ''."""
    try:
        parts = urlsplit(url)
    except Exception:
        return ''
    host = parts.netloc.lower()
    segments = [s for s in parts.path.split('/') if s]
    if (
        _host_is(host, 'greenhouse.io')
        or _host_is(host, 'lever.co')
        or _host_is(host, 'ashbyhq.com')
        or host == 'apply.workable.com'
    ):
        return segments[0] if segments and segments[0].lower() != 'embed' else ''
    if _host_is(host, 'wellfound.com') and len(segments) >= 2 and segments[0] == 'company':
        return segments[1]
    if host == 'jobs.smartrecruiters.com' or host == 'ats.rippling.com':
        return segments[0] if segments else ''
    if _host_is(host, 'join.com') and len(segments) >= 2 and segments[0] == 'companies':
        return segments[1]
    for domain in SUBDOMAIN_BOARD_DOMAINS:
        if _host_is(host, domain) and host != domain:
            subdomain = host[: -len(domain) - 1].split('.')[0]
            return '' if subdomain in {'www', 'app', 'jobs', 'careers', 'api'} else subdomain
    return ''


# Boards where the company is the first label of the hostname (acme.teamtailor.com,
# acme.jobs.personio.de, acme.wd5.myworkdayjobs.com, ...).
SUBDOMAIN_BOARD_DOMAINS = (
    'recruitee.com', 'applytojob.com', 'teamtailor.com', 'jobs.personio.de', 'jobs.personio.com',
    'homerun.co', 'bamboohr.com', 'breezy.hr', 'myworkdayjobs.com',
)


def _squash(text: str) -> str:
    return re.sub(r'[^a-z0-9]', '', (text or '').lower())


def _prettify_slug(slug: str) -> str:
    return ' '.join(word.capitalize() for word in re.split(r'[-_]+', slug) if word)


def _looks_like_company(part: str, slug_key: str) -> bool:
    """Does this title fragment name the company whose board slug is slug_key?"""
    squashed = _squash(part)
    if not squashed or not slug_key:
        return False
    if squashed == slug_key:
        return True
    shorter, longer = sorted((squashed, slug_key), key=len)
    return len(shorter) >= 4 and longer.startswith(shorter)


# Google sometimes appends the board's own name to a result title ("… - Lever").
BOARD_NAME_KEYS = {
    'greenhouse', 'lever', 'ashby', 'workable', 'wellfound', 'recruitee', 'jazzhr', 'applytojob',
    'personio', 'teamtailor', 'join', 'homerun', 'smartrecruiters', 'workday', 'bamboohr',
    'breezy', 'breezyhr', 'rippling',
}
# A title fragment that is just a site name, e.g. "Myworkdayjobs.com" (not "Node.js").
_DOMAIN_PART_RE = re.compile(r'^[\w-]+(?:\.[\w-]+)*\.(?:com|io|co|hr|de|org|jobs)$', re.IGNORECASE)
TITLE_SEPARATOR_RE = re.compile(r'\s+(?:-|–|—|\||@|·)\s+')
GREENHOUSE_TITLE_RE = re.compile(r'^job application for\s+(.+)\s+at\s+(.+)$', re.IGNORECASE)


def split_location_suffix(raw_title: str) -> tuple[str, str]:
    """Split a trailing " • Location" (Wellfound's "Role at Company • City" format) off a title.
    Returns (title, location); location is '' when there is none."""
    title = ' '.join((raw_title or '').split())
    if ' • ' in title:
        head, tail = title.rsplit(' • ', 1)
        if head.strip():
            return head.strip(), tail.strip()
    return title, ''


def split_title_and_company(raw_title: str, url: str) -> tuple[str, str]:
    """Split a search-result title into (role, company).

    Boards order these differently: Lever uses "Company - Role", Greenhouse "Job Application
    for Role at Company", others "Role - Company". The company's slug in the URL tells us which
    fragment is the company; when no fragment matches it, the prettified slug is used instead.
    """
    title = ' '.join((raw_title or '').split())
    slug = company_slug_from_url(url)

    # Wellfound: "Role at Company" (after split_location_suffix removed " • City").
    if _host_is(urlsplit(url).netloc.lower(), 'wellfound.com') and ' at ' in title:
        role, company = title.rsplit(' at ', 1)
        if role.strip() and company.strip():
            return role.strip(), company.strip()

    greenhouse = GREENHOUSE_TITLE_RE.match(title)
    if greenhouse:
        role = greenhouse.group(1).strip()
        company = greenhouse.group(2).strip().rstrip('.… ')
        return role, company or _prettify_slug(slug)

    parts = [p.strip() for p in TITLE_SEPARATOR_RE.split(title) if p.strip()]
    parts = [
        p for p in parts if _squash(p) not in BOARD_NAME_KEYS and not _DOMAIN_PART_RE.match(p)
    ] or parts
    slug_key = _squash(slug)

    if slug_key:
        if len(parts) > 1:
            for i, part in enumerate(parts):
                if _looks_like_company(part, slug_key):
                    return ' - '.join(parts[:i] + parts[i + 1:]), part
        return ' - '.join(parts), _prettify_slug(slug)

    # Unknown board: fall back to the common "Role - Company" convention.
    if len(parts) > 1:
        return ' - '.join(parts[:-1]), parts[-1]
    return title, ''


def normalize_for_match(text: str) -> str:
    """Lowercase, strip accents, turn punctuation into spaces and pad with spaces, so phrase
    matching is whole-word and ignores punctuation and accents: "Remote (US)", "Remote - US"
    and "remote, us" all become " remote us ", "Développeur" becomes "developpeur", and
    "india" never matches inside "Indiana"."""
    folded = unicodedata.normalize('NFKD', text or '').encode('ascii', 'ignore').decode('ascii')
    return ' ' + ' '.join(re.sub(r'[^a-z0-9]+', ' ', folded.lower()).split()) + ' '


def compile_phrases(terms: list[str]) -> list[tuple[str, str]]:
    """Pair each configured term with its normalized, space-padded form for matching."""
    compiled = []
    for term in terms:
        normalized = normalize_for_match(term)
        if normalized.strip():
            compiled.append((term, normalized))
    return compiled


def first_matching_phrase(text: str, phrases: list[tuple[str, str]]) -> Optional[str]:
    haystack = normalize_for_match(text)
    for term, normalized in phrases:
        if normalized in haystack:
            return term
    return None


COMPANY_SUFFIXES = {
    'inc', 'llc', 'ltd', 'limited', 'gmbh', 'corp', 'corporation', 'co', 'plc', 'ag', 'bv',
    'sa', 'sas', 'srl', 'ab', 'oy', 'hq',
}


def company_key(name: str) -> str:
    """Comparable form of a company name or board slug: "Acme Corp, Inc." / "acme-corp" ->
    "acmecorp" (case, punctuation, accents and trailing Inc/Ltd/GmbH… ignored)."""
    words = normalize_for_match(name).split()
    while words and words[-1] in COMPANY_SUFFIXES:
        words.pop()
    return ''.join(words)


def title_company_key(title: str, company: str) -> str:
    """Source-independent key for "this role at this company", so the same opening found on
    Greenhouse via Google and again on startup.jobs (which copies ATS listings) is sent once.
    Returns '' when the company is unknown (no cross-source dedup is possible then)."""
    company_key_ = company_key(company)
    role_key = _squash(title)
    if not company_key_ or not role_key:
        return ''
    return 't:' + hashlib.md5(f"{company_key_}|{role_key}".encode()).hexdigest()


def redact_url(url: str) -> str:
    """Mask sensitive query parameters before logging."""
    if not url:
        return ''
    try:
        parts = urlsplit(url)
        redacted_query = []
        for key, value in parse_qsl(parts.query, keep_blank_values=True):
            if key.lower() in SENSITIVE_QUERY_KEYS:
                redacted_query.append((key, 'REDACTED'))
            else:
                redacted_query.append((key, value))
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(redacted_query), ''))
    except Exception:
        return url


def coerce_string_list(value: Any, default: list[str]) -> list[str]:
    if isinstance(value, list):
        values = [str(item).strip().lower() for item in value if str(item).strip()]
        return values if values else default
    return default

# ============= GOOGLE QUERY LIMITS =============
# Google only reads about 32 words of a query (operators like OR and site: count too).
GOOGLE_MAX_QUERY_WORDS = 32


def count_query_words(query: str) -> int:
    return len(re.sub(r'[()"]', ' ', query or '').split())


# ============= JOB BOARD HELPERS (direct polling) =============
# Google `sites` domains whose companies the bot can also poll directly.
POLLABLE_SITE_DOMAINS = {'greenhouse.io', 'lever.co', 'ashbyhq.com', 'recruitee.com'}
BOARD_KINDS = {'greenhouse', 'lever', 'lever-eu', 'ashby', 'recruitee'}
BOARD_LABELS = {
    'greenhouse': 'Greenhouse', 'lever': 'Lever', 'lever-eu': 'Lever', 'ashby': 'Ashby',
    'recruitee': 'Recruitee',
}
_BOARD_SLUG_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$')


def normalize_board_key(key: Any) -> str:
    """Validate a watchlist key like "greenhouse:stripe"; returns '' if it isn't one."""
    kind, _, slug = str(key or '').strip().partition(':')
    kind = kind.lower()
    if kind not in BOARD_KINDS or not _BOARD_SLUG_RE.match(slug):
        return ''
    if kind in ('greenhouse', 'recruitee'):
        slug = slug.lower()
    return f"{kind}:{slug}"


def board_key_from_url(url: str) -> str:
    """Watchlist key for a job-board URL ("lever:acme"), or '' for unsupported boards."""
    try:
        parts = urlsplit(url or '')
    except Exception:
        return ''
    host = parts.netloc.lower()
    segments = [s for s in parts.path.split('/') if s]
    if _host_is(host, 'greenhouse.io'):
        if segments and segments[0].lower() == 'embed':
            board = dict(parse_qsl(parts.query)).get('for', '')
            return normalize_board_key(f"greenhouse:{board}") if board else ''
        return normalize_board_key(f"greenhouse:{segments[0]}") if segments else ''
    if _host_is(host, 'lever.co') and host.startswith('jobs.') and segments:
        kind = 'lever-eu' if host == 'jobs.eu.lever.co' else 'lever'
        return normalize_board_key(f"{kind}:{segments[0]}")
    if host == 'jobs.ashbyhq.com' and segments:
        return normalize_board_key(f"ashby:{segments[0]}")
    if _host_is(host, 'recruitee.com') and host.count('.') == 2:
        subdomain = host.split('.')[0]
        if subdomain not in {'www', 'app', 'jobs', 'careers', 'api', 'blog', 'support'}:
            return normalize_board_key(f"recruitee:{subdomain}")
    return ''


def parse_posted_at(value: Any) -> Optional[float]:
    """Epoch seconds from the date formats the boards use: ISO 8601 (with offset or Z),
    "2026-11-24 10:10:44 UTC" (Recruitee) or epoch milliseconds (Lever). None if unknown."""
    if value is None or value == '':
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number / 1000 if number > 1e11 else number
    text = str(value).strip()
    if text.endswith(' UTC'):
        text = text[:-4].replace(' ', 'T') + '+00:00'
    text = text.replace('Z', '+00:00')
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _workplace_label(value: Any) -> str:
    key = re.sub(r'[^a-z]', '', str(value or '').lower())
    return {'remote': 'Remote', 'hybrid': 'Hybrid', 'onsite': 'On-site'}.get(key, '')


def _location_hint(workplace: str, place: str) -> str:
    place = (place or '').strip()
    if workplace and place and workplace.lower() not in place.lower():
        return f"{workplace} · {place}"
    return place or workplace


def _format_salary(minimum: Any, maximum: Any, currency: Any, period: Any) -> str:
    def fmt(number: Any) -> str:
        try:
            return f"{int(float(number)):,}"
        except (TypeError, ValueError):
            return ''
    low, high = fmt(minimum), fmt(maximum)
    if not low and not high:
        return ''
    amount = f"{low} – {high}" if low and high and low != high else (low or high)
    text = f"{currency} {amount}" if currency else amount
    return f"{text} per {period}" if period else text


def _greenhouse_postings(slug: str, data: Any) -> list[dict]:
    postings = []
    for job in (data or {}).get('jobs') or []:
        if not isinstance(job, dict) or not job.get('id'):
            continue
        place = str((job.get('location') or {}).get('name') or '')
        canonical = f"https://boards.greenhouse.io/{slug}/jobs/{job['id']}"
        postings.append({
            'title': ' '.join(str(job.get('title') or '').split()),
            # absolute_url is often the company's own careers page; the canonical board URL
            # is what Google results normalize to, so dedup uses that.
            'url': str(job.get('absolute_url') or canonical),
            'dedup_url': canonical,
            'company': str(job.get('company_name') or _prettify_slug(slug)),
            'posted_at': parse_posted_at(job.get('first_published') or job.get('updated_at')),
            'location_text': place,
            'location_hint': place,
        })
    return postings


def _lever_postings(slug: str, data: Any) -> list[dict]:
    postings = []
    for job in data if isinstance(data, list) else []:
        if not isinstance(job, dict) or not job.get('hostedUrl'):
            continue
        categories = job.get('categories') or {}
        place = str(categories.get('location') or '')
        workplace = _workplace_label(job.get('workplaceType'))
        salary = job.get('salaryRange') or {}
        postings.append({
            'title': ' '.join(str(job.get('text') or '').split()),
            'url': str(job['hostedUrl']),
            'company': _prettify_slug(slug),
            'posted_at': parse_posted_at(job.get('createdAt')),
            'location_text': f"{workplace} {place}",
            'location_hint': _location_hint(workplace, place),
            'country_code': str(job.get('country') or ''),
            'salary': _format_salary(salary.get('min'), salary.get('max'), salary.get('currency'),
                                     _lever_interval(salary.get('interval'))) if isinstance(salary, dict) else '',
        })
    return postings


def _lever_interval(value: Any) -> str:
    """Lever intervals look like "per-year-salary" / "per-hour-wage" -> "year" / "hour"."""
    match = re.search(r'(year|month|week|day|hour)', str(value or ''))
    return match.group(1) if match else ''


def _ashby_postings(slug: str, data: Any) -> list[dict]:
    postings = []
    for job in (data or {}).get('jobs') or []:
        if not isinstance(job, dict) or not job.get('jobUrl') or job.get('isListed') is False:
            continue
        place = str(job.get('location') or '')
        workplace = _workplace_label(job.get('workplaceType')) or ('Remote' if job.get('isRemote') else '')
        compensation = job.get('compensation') or {}
        postings.append({
            'title': ' '.join(str(job.get('title') or '').split()),
            'url': str(job['jobUrl']),
            'company': _prettify_slug(slug),
            'posted_at': parse_posted_at(job.get('publishedAt')),
            'location_text': f"{workplace} {place}",
            'location_hint': _location_hint(workplace, place),
            'salary': str(compensation.get('compensationTierSummary') or '') if isinstance(compensation, dict) else '',
        })
    return postings


def _recruitee_postings(slug: str, data: Any) -> list[dict]:
    postings = []
    for offer in (data or {}).get('offers') or []:
        if not isinstance(offer, dict) or not offer.get('careers_url'):
            continue
        if offer.get('status') and offer.get('status') != 'published':
            continue
        place = ', '.join(str(p) for p in (offer.get('city'), offer.get('country')) if p)
        workplace = (
            'Remote' if offer.get('remote') else
            'Hybrid' if offer.get('hybrid') else
            'On-site' if offer.get('on_site') else ''
        )
        salary = offer.get('salary') or {}
        # careers_url may be a custom domain; Google results use <company>.recruitee.com/o/<slug>.
        path = urlsplit(str(offer['careers_url'])).path
        postings.append({
            'title': ' '.join(str(offer.get('title') or '').split()),
            'url': str(offer['careers_url']),
            'dedup_url': f"https://{slug}.recruitee.com{path}",
            'company': str(offer.get('company_name') or _prettify_slug(slug)),
            'posted_at': parse_posted_at(offer.get('published_at') or offer.get('created_at')),
            'location_text': f"{workplace} {offer.get('location') or place}",
            'location_hint': _location_hint(workplace, place),
            'country_code': str(offer.get('country_code') or ''),
            'salary': _format_salary(salary.get('min'), salary.get('max'), salary.get('currency'),
                                     salary.get('period')) if isinstance(salary, dict) else '',
        })
    return postings


async def fetch_board_postings(key: str) -> tuple[Optional[list[dict]], str]:
    """Fetch and normalize one watched company's open jobs. Returns (postings, '') on
    success or (None, error) on failure."""
    kind, _, slug = key.partition(':')
    if kind == 'greenhouse':
        url, params, parse = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", None, _greenhouse_postings
    elif kind in ('lever', 'lever-eu'):
        host = 'api.eu.lever.co' if kind == 'lever-eu' else 'api.lever.co'
        url, params, parse = f"https://{host}/v0/postings/{slug}", {'mode': 'json'}, _lever_postings
    elif kind == 'ashby':
        url, params, parse = (
            f"https://api.ashbyhq.com/posting-api/job-board/{slug}",
            {'includeCompensation': 'true'},
            _ashby_postings,
        )
    elif kind == 'recruitee':
        url, params, parse = f"https://{slug}.recruitee.com/api/offers/", None, _recruitee_postings
    else:
        return None, 'unsupported board'

    error_state: dict[str, Any] = {}
    data = await http_client.get_json(
        url, params=params, max_retries_override=2, fail_fast_on_rate_limit=True,
        error_state=error_state,
    )
    if data is None:
        status = error_state.get('status')
        return None, (f"HTTP {status}" if status and status != 200 else str(error_state.get('last_error') or 'no data'))
    try:
        postings = parse(slug, data)
    except Exception as e:  # unexpected shape: treat as a failed check, not a crash
        return None, f"unexpected response: {e}"
    source = BOARD_LABELS.get(kind, kind)
    for posting in postings:
        posting['source'] = f"{source} board"
        posting['description'] = ''
    return postings, ''


# ============= STARTUPMAP HELPERS (startupmap.one) =============
STARTUPMAP_SITEMAP_URL = 'https://startupmap.one/sitemap-jobs.xml'
# The bot says what it is here. StartupMap's robots.txt welcomes crawlers, but its Cloudflare
# setup answers 403 to requests that claim to be Chrome without being one (the default UA).
STARTUPMAP_HEADERS = {
    'User-Agent': 'job-monitor-bot/1.0',
    'Accept': 'text/html,application/xml;q=0.9,*/*;q=0.8',
}
_SITEMAP_URL_RE = re.compile(
    r'<url>\s*<loc>\s*([^<\s]+)\s*</loc>(?:\s*<lastmod>\s*([^<\s]*)\s*</lastmod>)?',
    re.IGNORECASE,
)
_STARTUPMAP_JOB_PATH_RE = re.compile(r'^/job/([a-z0-9]+(?:-[a-z0-9]+)*)/?$', re.IGNORECASE)
_LD_JSON_RE = re.compile(
    r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)


def parse_sitemap(xml_text: str) -> list[tuple[str, str]]:
    """(url, lastmod) for each <url> in a sitemap; lastmod is "YYYY-MM-DD" or ''."""
    return [
        (html.unescape(loc), (lastmod or '')[:10])
        for loc, lastmod in _SITEMAP_URL_RE.findall(xml_text or '')
    ]


def startupmap_slug_words(url: str) -> str:
    """The words of a StartupMap job link, which spell the role title and then the company:
    ".../job/senior-ios-engineer-plum-34nrjb6ezu" → "senior ios engineer plum". '' if the
    link isn't a job page."""
    match = _STARTUPMAP_JOB_PATH_RE.match(urlsplit(url or '').path)
    if not match:
        return ''
    words = match.group(1).split('-')
    return ' '.join(words[:-1] if len(words) > 1 else words)  # last word is the job's code


def _embedded_json(page: str, element_id: str) -> Any:
    """Parsed JSON of <script id="element_id"> in a page, or None."""
    match = re.search(
        r'<script[^>]*\bid=["\']' + re.escape(element_id) + r'["\'][^>]*>(.*?)</script>',
        page or '', re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return None
    try:
        return json.loads(match.group(1))
    except ValueError:
        return None


def _ld_job_posting(page: str) -> dict:
    """The page's schema.org JobPosting (JSON-LD), or {}."""
    for match in _LD_JSON_RE.finditer(page or ''):
        try:
            data = json.loads(match.group(1))
        except ValueError:
            continue
        if isinstance(data, dict):
            items = data.get('@graph') if isinstance(data.get('@graph'), list) else [data]
        else:
            items = data if isinstance(data, list) else []
        for item in items:
            if not isinstance(item, dict):
                continue
            kind = item.get('@type')
            if kind == 'JobPosting' or (isinstance(kind, list) and 'JobPosting' in kind):
                return item
    return {}


def _ld_salary(posting: dict) -> str:
    salary = posting.get('baseSalary')
    if not isinstance(salary, dict):
        return ''
    value = salary.get('value')
    if isinstance(value, dict):
        low, high, unit = value.get('minValue', value.get('value')), value.get('maxValue'), value.get('unitText')
    else:
        low, high, unit = value, None, None
    return _format_salary(low, high, salary.get('currency'), str(unit or '').lower())


def _as_dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def parse_startupmap_job(page: str) -> Optional[dict]:
    """The fields of a StartupMap job page, from the page's own job record (its "__job__"
    script) and its schema.org JobPosting. None if it has neither (e.g. the layout changed)."""
    record = _as_dict(_embedded_json(page, '__job__'))
    job = _as_dict(record.get('job'))
    posting = _ld_job_posting(page)
    title = ' '.join(str(job.get('job_title') or posting.get('title') or '').split())
    if not title:
        return None

    company = str(_as_dict(posting.get('hiringOrganization')).get('name') or '').strip()
    if not company:
        company = str(_as_dict(_as_dict(_embedded_json(page, '__startup__')).get('startup')).get('name') or '').strip()
    location = posting.get('jobLocation')
    if isinstance(location, list):
        location = location[0] if location else {}
    address = _as_dict(_as_dict(location).get('address'))
    country_code = str(address.get('addressCountry') or '').strip().upper()
    applicants = posting.get('applicantLocationRequirements')
    applicants = applicants if isinstance(applicants, list) else [applicants]
    apply_url = str(job.get('apply_url') or '').strip()
    facts = _as_dict(_as_dict(record.get('text')).get('facts'))
    workplace = _workplace_label(job.get('workplace_type')) or (
        'Remote' if posting.get('jobLocationType') == 'TELECOMMUTE' else ''
    )
    return {
        'title': title,
        'company': company,
        'apply_url': apply_url if apply_url.lower().startswith(('https://', 'http://')) else '',
        'place': str(job.get('location_display') or job.get('job_location') or address.get('addressLocality') or '').strip(),
        'country': str(job.get('job_country') or '').strip(),
        'country_code': country_code if re.fullmatch(r'[A-Z]{2}', country_code) else '',
        # Countries a remote job is open to, e.g. ["Poland", "United Kingdom"].
        'applicant_countries': [
            str(a['name']).strip() for a in applicants if isinstance(a, dict) and a.get('name')
        ],
        'workplace': workplace,
        'posted_at': parse_posted_at(job.get('posted_at') or posting.get('datePosted')),
        'closed': bool(record.get('closed')) or job.get('visible') is False,
        'visa_sponsorship': facts.get('visa') is True,
        'salary': _ld_salary(posting),
    }


# ============= SCRAPER HEALTH TRACKING =============
class ScraperHealth:
    def __init__(self):
        self.stats: dict[str, dict] = {}
    
    def record_success(self, site_name: str, job_count: int):
        if site_name not in self.stats:
            self.stats[site_name] = {'success': 0, 'failure': 0, 'jobs_found': 0}
        self.stats[site_name]['success'] += 1
        self.stats[site_name]['jobs_found'] += job_count
    
    def record_failure(self, site_name: str, error: str):
        if site_name not in self.stats:
            self.stats[site_name] = {'success': 0, 'failure': 0, 'jobs_found': 0, 'last_error': ''}
        self.stats[site_name]['failure'] += 1
        self.stats[site_name]['last_error'] = error
    
    def get_summary(self) -> str:
        lines = ["Scraper Health Summary:"]
        for site, stats in sorted(self.stats.items()):
            status = "✓" if stats['success'] > 0 else "✗"
            lines.append(f"  {status} {site}: {stats['jobs_found']} jobs, {stats['failure']} failures")
        return "\n".join(lines)
    
    def get_failed_sites(self) -> list[dict]:
        """Returns list of failed sites with their error reasons."""
        failed = []
        for site, stats in sorted(self.stats.items()):
            if stats['success'] == 0 and stats['failure'] > 0:
                failed.append({
                    'site': site,
                    'error': stats.get('last_error', 'Unknown error'),
                    'failures': stats['failure']
                })
        return failed
    
    def get_working_sites(self) -> list[dict]:
        """Returns list of working sites with job counts."""
        working = []
        for site, stats in sorted(self.stats.items()):
            if stats['success'] > 0:
                working.append({
                    'site': site,
                    'jobs_found': stats['jobs_found']
                })
        return working

health_tracker = ScraperHealth()

# ============= ASYNC HTTP CLIENT WITH RETRY =============
class AsyncHTTPClient:
    def __init__(self):
        self.headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Accept': 'application/json, text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
            'Accept-Encoding': 'gzip, deflate',
        }
        self._session: Optional[aiohttp.ClientSession] = None
        self._semaphore = asyncio.Semaphore(CONCURRENT_LIMIT)
        self._per_domain_min_interval = REQUEST_CONFIG.get('per_domain_min_interval', 0.2)
        self._domain_last_request: dict[str, float] = {}
        self._domain_backoff_until: dict[str, float] = {}
        self._domain_locks: dict[str, asyncio.Lock] = {}
    
    async def get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=TIMEOUT)
            self._session = aiohttp.ClientSession(headers=self.headers, timeout=timeout)
        return self._session
    
    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()

    async def _apply_domain_throttle(self, domain: str):
        if not domain:
            return
        lock = self._domain_locks.setdefault(domain, asyncio.Lock())
        async with lock:
            now = time.time()
            next_allowed = max(
                self._domain_last_request.get(domain, 0) + self._per_domain_min_interval,
                self._domain_backoff_until.get(domain, 0)
            )
            delay = next_allowed - now
            if delay > 0:
                await asyncio.sleep(delay)
            self._domain_last_request[domain] = time.time()
    
    async def post_json(
        self,
        url: str,
        payload: dict[str, Any],
        headers: Optional[dict[str, str]] = None,
        max_retries_override: Optional[int] = None,
        fail_fast_on_rate_limit: bool = False,
        error_state: Optional[dict[str, Any]] = None,
    ) -> Optional[dict]:
        """POST a JSON body and return the parsed JSON response (or None on failure)."""
        return await self._request_json(
            'POST', url, json_payload=payload, headers=headers,
            max_retries_override=max_retries_override,
            fail_fast_on_rate_limit=fail_fast_on_rate_limit, error_state=error_state,
        )

    async def get_json(
        self,
        url: str,
        params: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        max_retries_override: Optional[int] = None,
        fail_fast_on_rate_limit: bool = False,
        error_state: Optional[dict[str, Any]] = None,
    ) -> Optional[dict]:
        """GET with query params and return the parsed JSON response (or None on failure)."""
        return await self._request_json(
            'GET', url, params=params, headers=headers,
            max_retries_override=max_retries_override,
            fail_fast_on_rate_limit=fail_fast_on_rate_limit, error_state=error_state,
        )

    async def get_text(
        self,
        url: str,
        headers: Optional[dict[str, str]] = None,
        max_retries_override: Optional[int] = None,
        fail_fast_on_rate_limit: bool = False,
        error_state: Optional[dict[str, Any]] = None,
    ) -> Optional[str]:
        """GET and return the response body as text (or None on failure)."""
        return await self._request_json(
            'GET', url, headers=headers, max_retries_override=max_retries_override,
            fail_fast_on_rate_limit=fail_fast_on_rate_limit, error_state=error_state, as_text=True,
        )

    async def _request_json(
        self,
        method: str,
        url: str,
        json_payload: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        max_retries_override: Optional[int] = None,
        fail_fast_on_rate_limit: bool = False,
        error_state: Optional[dict[str, Any]] = None,
        as_text: bool = False,
    ) -> Any:
        attempts = max(1, int(max_retries_override if max_retries_override is not None else MAX_RETRIES))
        safe_url = redact_url(url)
        merged_headers = dict(self.headers)
        if headers:
            merged_headers.update(headers)
        if error_state is not None:
            error_state.clear()
            error_state.update({'last_error': None, 'status': None, 'rate_limited': False})

        async with self._semaphore:
            session = await self.get_session()
            last_error = None
            domain = urlsplit(url).netloc.lower()

            for attempt in range(attempts):
                try:
                    await self._apply_domain_throttle(domain)
                    async with session.request(
                        method, url, json=json_payload, params=params, headers=merged_headers
                    ) as response:
                        if error_state is not None:
                            error_state.update({'status': response.status})
                        if response.status == 200:
                            text = await response.text()
                            if not text or not text.strip():
                                logger.warning(f"Empty response from {safe_url}")
                                return None
                            if as_text:
                                return text
                            try:
                                return json.loads(text)
                            except json.JSONDecodeError as e:
                                logger.warning(f"Invalid JSON response from {safe_url}: {e}")
                                return None
                        elif response.status == 429:
                            last_error = "rate_limited"
                            if error_state is not None:
                                error_state.update({'last_error': last_error, 'rate_limited': True})
                            delay = min(RETRY_BASE_DELAY * (2 ** attempt), RETRY_MAX_DELAY)
                            retry_after = response.headers.get('Retry-After')
                            if retry_after:
                                try:
                                    delay = max(delay, float(retry_after))
                                except ValueError:
                                    pass
                            if fail_fast_on_rate_limit:
                                logger.warning(f"Rate limited on {safe_url}; fail-fast enabled")
                                return None
                            logger.warning(f"Rate limited on {safe_url}, waiting {delay}s")
                            await asyncio.sleep(delay)
                            continue
                        else:
                            last_error = f"http_{response.status}"
                            body_snippet = ''
                            try:
                                body_text = await response.text()
                                body_snippet = ' '.join((body_text or '').split())[:300]
                            except Exception:
                                pass
                            if error_state is not None:
                                error_state.update({'last_error': last_error, 'body': body_snippet})
                            logger.warning(
                                f"HTTP {response.status} for {safe_url}"
                                + (f": {body_snippet}" if body_snippet else "")
                            )
                            return None
                except asyncio.TimeoutError:
                    last_error = "timeout"
                    if error_state is not None:
                        error_state.update({'last_error': last_error})
                    logger.warning(f"Timeout on {method} {safe_url} (attempt {attempt + 1}/{attempts})")
                except aiohttp.ClientError as e:
                    last_error = str(e)
                    if error_state is not None:
                        error_state.update({'last_error': last_error})
                    logger.warning(f"Client error on {method} {safe_url}: {e} (attempt {attempt + 1}/{attempts})")
                except Exception as e:
                    logger.error(f"Unexpected error on {method} {safe_url}: {e}")
                    return None

                if attempt < attempts - 1:
                    await asyncio.sleep(min(RETRY_BASE_DELAY * (2 ** attempt), RETRY_MAX_DELAY))

            logger.error(f"Failed {method} {safe_url} after {attempts} attempts: {last_error}")
            if error_state is not None:
                error_state.update({'last_error': last_error})
            return None

http_client = AsyncHTTPClient()

# ============= JOB SITE SCRAPER =============
class JobSiteScraper:
    def __init__(self, seen_jobs_file: str = 'seen_jobs.json'):
        self.seen_jobs_file = seen_jobs_file
        # Small cross-run state (alert dedup, last heartbeat day), stored alongside seen jobs.
        self.state: dict[str, Any] = {}
        # Company+title keys of sent jobs, for dedup across sources (see title_company_key).
        self.seen_titles: dict[str, float] = {}
        # Companies whose job boards are polled directly: {"lever:acme": {"added": ts, ...}}.
        self.watchlist: dict[str, dict] = {}
        self.seen_jobs = self.load_seen_jobs()
        # URL ids and company+title keys already handled in this run.
        self.pending_job_ids: set[str] = set()
        self.location_filter_mode = str(
            LOCATION_FILTER_CONFIG.get('location_filter_mode', 'strict_remote_with_exception')
        ).strip().lower()
        self.location_remote_terms = coerce_string_list(
            LOCATION_FILTER_CONFIG.get('location_remote_terms'),
            [
                'remote',
                'work from home',
                'wfh',
                'distributed',
                'anywhere',
            ]
        )
        self.location_hybrid_terms = coerce_string_list(
            LOCATION_FILTER_CONFIG.get('location_hybrid_terms'),
            [
                'hybrid',
                '2 days onsite',
                '3 days onsite',
                'partially remote',
            ]
        )
        self.location_onsite_terms = coerce_string_list(
            LOCATION_FILTER_CONFIG.get('location_onsite_terms'),
            [
                'onsite',
                'on-site',
                'in office',
                'office based',
                'on site',
            ]
        )
        self.location_exception_terms = coerce_string_list(
            LOCATION_FILTER_CONFIG.get('location_exception_terms'),
            [
                'visa sponsorship',
                'sponsorship available',
                'relocation support',
                'willing to relocate',
                'relocation assistance',
            ]
        )
        self.accept_unspecified_location = bool(
            LOCATION_FILTER_CONFIG.get('accept_unspecified_location', False)
        )
        # Always-on exclude list (independent of location_filter_mode): drop results whose
        # title/snippet mentions any of these as whole words, ignoring case and punctuation.
        # Whole-word matching keeps "india" from nuking "Indiana"/"Indianapolis".
        self.exclude_location_terms = coerce_string_list(
            LOCATION_FILTER_CONFIG.get('exclude_location_terms'), []
        )
        self._exclude_location_phrases = compile_phrases(self.exclude_location_terms)
        # Title filter: when non-empty, only results whose role title contains one of these
        # (whole words, ignoring case and punctuation) are sent.
        self.title_must_include_any = coerce_string_list(
            TITLE_FILTER_CONFIG.get('title_must_include_any'), []
        )
        self._title_phrases = compile_phrases(self.title_must_include_any)
        # ...and, when non-empty, also one of these job-type words ("engineer", "developer"…),
        # so "Mobile Phlebotomist" or "SWIFT Payments Analyst" don't get through.
        self.title_must_also_include_any = coerce_string_list(
            TITLE_FILTER_CONFIG.get('title_must_also_include_any'), []
        )
        self._title_role_phrases = compile_phrases(self.title_must_also_include_any)
        self._title_exclude_phrases = compile_phrases(
            coerce_string_list(TITLE_FILTER_CONFIG.get('title_exclude_any'), [])
        )
        # Companies never to alert on or watch (e.g. aggregators that repost other companies'
        # jobs), compared as company_key() of the name or of the slug in the job link.
        self.ignored_companies = {
            key for key in (
                company_key(str(entry).partition(':')[2] if ':' in str(entry) else str(entry))
                for entry in (IGNORE_COMPANIES_CONFIG if isinstance(IGNORE_COMPANIES_CONFIG, list) else [])
            ) if key
        }
        # Drop jobs whose structured country (from sources that provide one, e.g. Startup
        # Jobs) is in this list.
        self.exclude_country_codes = {
            code.upper() for code in coerce_string_list(
                LOCATION_FILTER_CONFIG.get('exclude_country_codes'), []
            )
        }
        self.metrics = {
            'google_queries_available': 0,
            'google_queries_executed': 0,
            'google_rate_limited': 0,
            'google_stopped_early_reason': '',
            'google_last_error': '',
            'jobs_rejected_title': 0,
            'jobs_rejected_location': 0,
            'jobs_excluded_location': 0,
            'jobs_excluded_country': 0,
            'jobs_duplicate_across_sources': 0,
            'jobs_ignored_company': 0,
            'jobs_accepted_exception': 0,
            'startupjobs_requests': 0,
            'startupjobs_terms_cut_off': 0,
            'google_skipped_schedule': False,
            'google_queries_saturated': 0,
            'google_extra_pages': 0,
            'boards_watchlist': 0,
            'boards_polled': 0,
            'boards_failed': 0,
            'boards_removed': 0,
            'boards_discovered': 0,
            'boards_discovery_queries': 0,
            'boards_jobs_scanned': 0,
            'boards_jobs_too_old': 0,
            'startupjobs_last_error': '',
            'startupmap_sitemap_jobs': 0,
            'startupmap_candidates': 0,
            'startupmap_pages': 0,
            'startupmap_page_errors': 0,
            'startupmap_too_old': 0,
            'startupmap_deferred': 0,
            'startupmap_last_error': '',
        }

    @staticmethod
    def _parse_seen_dict(payload: Any, now: float) -> dict[str, float]:
        if isinstance(payload, list):
            return {job_id: now for job_id in payload if isinstance(job_id, str)}
        seen: dict[str, float] = {}
        if isinstance(payload, dict):
            for job_id, ts in payload.items():
                if isinstance(job_id, str):
                    try:
                        seen[job_id] = float(ts)
                    except (TypeError, ValueError):
                        seen[job_id] = now
        return seen

    def load_seen_jobs(self) -> dict[str, float]:
        """Load seen job IDs (plus company+title keys and the cross-run state). Accepts the
        current format {"version": 2, "seen": {id: ts}, "seen_titles": {key: ts},
        "state": {...}} and the older bare {id: ts} / [id]."""
        try:
            if os.path.exists(self.seen_jobs_file):
                with open(self.seen_jobs_file, 'r') as f:
                    payload = json.load(f)
                now = time.time()
                if isinstance(payload, dict) and isinstance(payload.get('seen'), dict):
                    state = payload.get('state')
                    self.state = state if isinstance(state, dict) else {}
                    self.seen_titles = self._parse_seen_dict(payload.get('seen_titles'), now)
                    watchlist = payload.get('watchlist')
                    if isinstance(watchlist, dict):
                        self.watchlist = {
                            key: entry for key, entry in watchlist.items()
                            if normalize_board_key(key) == key and isinstance(entry, dict)
                        }
                    payload = payload['seen']
                return self._parse_seen_dict(payload, now)
            return {}
        except Exception as e:
            logger.error(f"Error loading seen jobs: {e}")
            return {}

    def save_seen_jobs(self):
        try:
            self._prune_seen_jobs()
            with open(self.seen_jobs_file, 'w') as f:
                json.dump({
                    'version': 2,
                    'seen': self.seen_jobs,
                    'seen_titles': self.seen_titles,
                    'watchlist': self.watchlist,
                    'state': self.state,
                }, f)
            logger.info(f"Saved {len(self.seen_jobs)} seen jobs")
        except Exception as e:
            logger.error(f"Error saving seen jobs: {e}")

    @staticmethod
    def _prune(entries: dict[str, float], ttl_days: float) -> dict[str, float]:
        now = time.time()
        ttl_seconds = ttl_days * 24 * 60 * 60
        kept = {key: ts for key, ts in entries.items() if now - ts <= ttl_seconds}
        if len(kept) > SEEN_JOBS_MAX:
            newest_first = sorted(kept.items(), key=lambda item: item[1], reverse=True)
            kept = dict(newest_first[:SEEN_JOBS_MAX])
        return kept

    def _prune_seen_jobs(self):
        self.seen_jobs = self._prune(self.seen_jobs, SEEN_JOBS_TTL_DAYS)
        # Shorter window: a company re-posting the same title months later is a new opening.
        self.seen_titles = self._prune(self.seen_titles, SEEN_TITLES_TTL_DAYS)

    def generate_job_id(self, url: str) -> str:
        # Dedup on the normalized URL alone — it uniquely identifies a posting and is
        # immune to Google title/snippet drift and trailing-slash/host-case variants.
        return hashlib.md5(normalize_job_url(url).encode()).hexdigest()

    def is_new_job(self, job_id: str) -> bool:
        return job_id not in self.seen_jobs and job_id not in self.pending_job_ids

    def is_duplicate_role(self, title_key: str) -> bool:
        """Same role at the same company already sent (or queued) via another URL/source."""
        return bool(title_key) and (
            title_key in self.seen_titles or title_key in self.pending_job_ids
        )

    def queue_job_id(self, job_id: str):
        self.pending_job_ids.add(job_id)

    def mark_jobs_as_seen(self, jobs: list[dict]):
        now = time.time()
        for job in jobs:
            job_id = job.get('id')
            if job_id:
                self.seen_jobs[job_id] = now
                self.pending_job_ids.discard(job_id)
            title_key = job.get('title_key')
            if title_key:
                self.seen_titles[title_key] = now
                self.pending_job_ids.discard(title_key)

    @staticmethod
    def _contains_any_term(text: str, terms: list[str]) -> bool:
        return any(term in text for term in terms)

    def classify_location(self, job: dict) -> dict[str, Any]:
        if self.location_filter_mode != 'strict_remote_with_exception':
            return {'accepted': True, 'accepted_by_exception': False, 'reason': 'filter_disabled'}

        searchable = self._job_text(job).lower()

        has_remote = self._contains_any_term(searchable, self.location_remote_terms)
        has_hybrid = self._contains_any_term(searchable, self.location_hybrid_terms)
        has_onsite = self._contains_any_term(searchable, self.location_onsite_terms)
        has_exception = self._contains_any_term(searchable, self.location_exception_terms)

        if has_remote:
            return {'accepted': True, 'accepted_by_exception': False, 'reason': 'remote'}
        if (has_hybrid or has_onsite) and has_exception:
            return {
                'accepted': True,
                'accepted_by_exception': True,
                'reason': 'onsite_or_hybrid_with_visa_or_relocation_exception',
            }
        if has_hybrid:
            return {'accepted': False, 'accepted_by_exception': False, 'reason': 'hybrid_without_exception'}
        if has_onsite:
            return {'accepted': False, 'accepted_by_exception': False, 'reason': 'onsite_without_exception'}
        if self.accept_unspecified_location:
            return {'accepted': True, 'accepted_by_exception': False, 'reason': 'location_unspecified_accepted'}
        return {'accepted': False, 'accepted_by_exception': False, 'reason': 'location_unspecified_without_exception'}

    def matched_exclude_term(self, job: dict) -> Optional[str]:
        """Return the first exclude term appearing as whole words in the title/snippet, else
        None. Applied to every result regardless of location_filter_mode."""
        if not self._exclude_location_phrases:
            return None
        return first_matching_phrase(self._job_text(job), self._exclude_location_phrases)

    @staticmethod
    def _job_text(job: dict) -> str:
        """Title + snippet + structured location (when the source has one), for matching."""
        return (
            f"{job.get('title', '')} {job.get('description', '')} "
            f"{job.get('location_text', '')} {job.get('url_text', '')}"
        )

    def title_passes_filter(self, title: str) -> bool:
        """True when the title names one of title_must_include_any (if set) AND one of
        title_must_also_include_any (if set), and none of title_exclude_any."""
        if self._title_exclude_phrases and first_matching_phrase(title, self._title_exclude_phrases):
            return False
        if self._title_phrases and first_matching_phrase(title, self._title_phrases) is None:
            return False
        if self._title_role_phrases and first_matching_phrase(title, self._title_role_phrases) is None:
            return False
        return True

    def location_hint(self, job: dict) -> str:
        """Short location label for the Telegram message, independent of the filter mode
        (which may be off). Best-effort from the title+snippet (+ any "• City" suffix that was
        split off the title) — open the link to confirm."""
        searchable = self._job_text(job).lower()
        place = str(job.get('location_text') or '').strip()
        has_remote = self._contains_any_term(searchable, self.location_remote_terms)
        has_hybrid = self._contains_any_term(searchable, self.location_hybrid_terms)
        has_onsite = self._contains_any_term(searchable, self.location_onsite_terms)
        has_exception = self._contains_any_term(searchable, self.location_exception_terms)
        if has_remote:
            label = "Remote"
        elif has_hybrid:
            label = "Hybrid"
        elif has_onsite:
            label = "Onsite"
        else:
            label = ""
        if place and place.lower() != label.lower():
            label = f"{label} · {place}" if label else place
        label = label or "Location unclear"
        if has_exception and not label.startswith("Remote"):
            label += " · visa/relocation"
        return label

    def log_operational_metrics(self):
        logger.info(
            "Operational Metrics:\n"
            f"  google_queries_available={self.metrics['google_queries_available']}\n"
            f"  google_queries_executed={self.metrics['google_queries_executed']}\n"
            f"  google_rate_limited={self.metrics['google_rate_limited']}\n"
            f"  google_stopped_early_reason={self.metrics['google_stopped_early_reason'] or 'none'}\n"
            f"  google_last_error={self.metrics['google_last_error'] or 'none'}\n"
            f"  jobs_rejected_title={self.metrics['jobs_rejected_title']}\n"
            f"  jobs_rejected_location={self.metrics['jobs_rejected_location']}\n"
            f"  jobs_excluded_location={self.metrics['jobs_excluded_location']}\n"
            f"  jobs_excluded_country={self.metrics['jobs_excluded_country']}\n"
            f"  jobs_duplicate_across_sources={self.metrics['jobs_duplicate_across_sources']}\n"
            f"  jobs_ignored_company={self.metrics['jobs_ignored_company']}\n"
            f"  jobs_accepted_exception={self.metrics['jobs_accepted_exception']}\n"
            f"  startupjobs_requests={self.metrics['startupjobs_requests']}\n"
            f"  startupjobs_terms_cut_off={self.metrics['startupjobs_terms_cut_off']}\n"
            f"  google_skipped_schedule={self.metrics['google_skipped_schedule']}\n"
            f"  google_extra_pages={self.metrics['google_extra_pages']}\n"
            f"  google_queries_saturated={self.metrics['google_queries_saturated']}\n"
            f"  boards_watchlist={self.metrics['boards_watchlist']}\n"
            f"  boards_polled={self.metrics['boards_polled']}\n"
            f"  boards_failed={self.metrics['boards_failed']}\n"
            f"  boards_removed={self.metrics['boards_removed']}\n"
            f"  boards_discovered={self.metrics['boards_discovered']}\n"
            f"  boards_discovery_queries={self.metrics['boards_discovery_queries']}\n"
            f"  boards_jobs_scanned={self.metrics['boards_jobs_scanned']}\n"
            f"  boards_jobs_too_old={self.metrics['boards_jobs_too_old']}\n"
            f"  startupjobs_last_error={self.metrics['startupjobs_last_error'] or 'none'}\n"
            f"  startupmap_sitemap_jobs={self.metrics['startupmap_sitemap_jobs']}\n"
            f"  startupmap_candidates={self.metrics['startupmap_candidates']}\n"
            f"  startupmap_pages={self.metrics['startupmap_pages']}\n"
            f"  startupmap_page_errors={self.metrics['startupmap_page_errors']}\n"
            f"  startupmap_too_old={self.metrics['startupmap_too_old']}\n"
            f"  startupmap_deferred={self.metrics['startupmap_deferred']}\n"
            f"  startupmap_last_error={self.metrics['startupmap_last_error'] or 'none'}"
        )

    def _handle_search_item(
        self,
        raw_title: str,
        raw_link: str,
        snippet: str,
        source_label: str,
        site_name: str,
        jobs: list[dict],
    ):
        """Turn one Serper search result into a job and pass it through _consider_job."""
        job_url = normalize_job_url(raw_link or '')
        if not (raw_title or '').strip() or not job_url:
            return
        title, location = split_location_suffix(raw_title)
        title, company = split_title_and_company(title, job_url)
        if not title:
            return

        self._consider_job({
            'title': title,
            'company': company,
            'url': job_url,
            'source': source_label,
            'description': snippet or '',
            # Kept for the exclude phrases (e.g. "Siliguri") once it's split off the title.
            'location_text': location,
            # Workday and others put the job's city in the link (…/job/Chennai---Taramani/…).
            'url_text': urlsplit(job_url).path,
        }, site_name, jobs)

    def _consider_job(self, job: dict, site_name: str, jobs: list[dict]):
        """Apply dedup, the country and phrase exclude lists, the title filter, cross-source
        dedup and the location filter to one job; append it to `jobs` if it passes. Mutates
        `jobs` and metrics in place."""
        title = job['title']
        # Polled board jobs can link to a company careers page; dedup on the board URL.
        job_id = self.generate_job_id(job.get('dedup_url') or job['url'])

        if not self.is_new_job(job_id):
            return

        if self.is_ignored_company(job.get('company', ''), job['url']) or (
            job.get('dedup_url') and self.is_ignored_company(url=job['dedup_url'])
        ):
            self.metrics['jobs_ignored_company'] += 1
            self.queue_job_id(job_id)
            logger.info(f"{site_name}: Ignored company ({job.get('company', '')}): {title[:100]}")
            return

        country_code = str(job.get('country_code') or '').upper()
        if country_code and country_code in self.exclude_country_codes:
            self.metrics['jobs_excluded_country'] += 1
            self.queue_job_id(job_id)
            logger.info(f"{site_name}: Excluded (country {country_code}): {title[:120]}")
            return

        # Sources with a structured location (Startup Jobs) are filtered by country code only;
        # the phrase list is for Google titles/snippets, where no country is available.
        excluded_term = None if job.get('location_is_structured') else self.matched_exclude_term(job)
        if excluded_term:
            self.metrics['jobs_excluded_location'] += 1
            self.queue_job_id(job_id)  # don't re-evaluate/re-count this URL again this run
            logger.info(f"{site_name}: Excluded (matched '{excluded_term}'): {title[:120]}")
            return

        if not self.title_passes_filter(title):
            self.metrics['jobs_rejected_title'] += 1
            self.queue_job_id(job_id)
            logger.info(f"{site_name}: Rejected by title filter: {title[:120]}")
            return

        title_key = title_company_key(title, job.get('company', ''))
        if self.is_duplicate_role(title_key):
            self.metrics['jobs_duplicate_across_sources'] += 1
            self.queue_job_id(job_id)
            logger.info(
                f"{site_name}: Skipped (same role already sent from another source): "
                f"{title[:80]} @ {job.get('company', '')[:40]}"
            )
            return

        location_result = self.classify_location(job)
        if not location_result['accepted']:
            self.metrics['jobs_rejected_location'] += 1
            logger.info(
                f"{site_name}: Rejected by location filter "
                f"({location_result['reason']}): {title[:120]}"
            )
            return
        if location_result['accepted_by_exception']:
            self.metrics['jobs_accepted_exception'] += 1
        job['id'] = job_id
        job['title_key'] = title_key
        job['location_reason'] = location_result['reason']
        if not job.get('location_hint'):
            job['location_hint'] = self.location_hint(job)
        logger.info(
            f"{site_name}: Accepted: {title[:100]} @ {job.get('company', '')[:40]} "
            f"[{job['location_hint']}] {job['url']}"
        )
        jobs.append(job)
        self.queue_job_id(job_id)
        if title_key:
            self.queue_job_id(title_key)

    # ============= SERPER.DEV (GOOGLE RESULTS VIA SINGLE API KEY) =============
    @staticmethod
    def _build_serper_queries(
        keywords: list[str],
        sites: list[dict],
        negative_terms: list[str],
        only_domains: Optional[set[str]] = None,
    ) -> list[str]:
        """One combined (site:a OR site:b …) query per keyword per site group. Sites carry an
        optional `group` (default 1); groups keep each query under Google's ~32-word limit."""
        by_group: dict[int, list[str]] = {}
        for site in sites:
            domain = str(site.get('domain') or '').strip()
            if not domain or (only_domains is not None and domain not in only_domains):
                continue
            try:
                group = int(site.get('group', 1))
            except (TypeError, ValueError):
                group = 1
            by_group.setdefault(group, []).append(domain)
        negative_clause = " ".join(
            f"-{term.lstrip('-').strip()}"
            for term in negative_terms
            if term and term.lstrip('-').strip()
        )
        queries = []
        for keyword in keywords:
            for group in sorted(by_group):
                site_clause = "(" + " OR ".join(f"site:{d}" for d in by_group[group]) + ")"
                query = " ".join(p for p in (keyword, site_clause, negative_clause) if p)
                words = count_query_words(query)
                if words > GOOGLE_MAX_QUERY_WORDS:
                    logger.warning(
                        f"SerperSearch: query for {keyword} / site group {group} is {words} words; "
                        f"Google ignores words past ~{GOOGLE_MAX_QUERY_WORDS}, so the last sites in "
                        "that group may be dropped. Move some sites to another group."
                    )
                queries.append(query)
        return queries

    @staticmethod
    async def _serper_request(payload: dict[str, Any], settings: dict, error_state: dict) -> Optional[dict]:
        return await http_client.post_json(
            "https://google.serper.dev/search",
            payload=payload,
            headers={'X-API-KEY': SERPER_API_KEY},
            max_retries_override=max(1, int(settings.get('serper_max_retries_per_query', 2))),
            fail_fast_on_rate_limit=bool(settings.get('serper_stop_on_rate_limit', True)),
            error_state=error_state,
        )

    async def scrape_serper_search(self) -> list[dict]:
        """Search for jobs via Serper.dev (real Google results, one API key).

        Sends one combined (site:a OR site:b …) query per keyword and site group (per country,
        if any are configured), fetches a further page only when a page comes back full, and
        runs every result through _handle_search_item. Every result on a board the bot can
        poll directly also adds that company to the board watchlist. Runs at most every
        `serper_min_hours_between_runs` hours; the board polling covers the runs in between.
        """
        jobs = []
        site_name = "SerperSearch"

        if not SERPER_API_KEY:
            logger.debug(f"{site_name}: Skipped (no SERPER_API_KEY)")
            return jobs

        search_config = load_google_search_config()
        settings = search_config.get('settings', {}) or {}

        if not settings.get('enabled', False):
            logger.debug(f"{site_name}: Disabled in config")
            return jobs

        min_hours = max(0.0, float(settings.get('serper_min_hours_between_runs', 0) or 0))
        hours_since = (time.time() - float(self.state.get('serper_last_run') or 0)) / 3600
        if min_hours and hours_since < min_hours:
            self.metrics['google_skipped_schedule'] = True
            logger.info(
                f"{site_name}: Skipped this run (last search {hours_since:.1f}h ago; "
                f"runs every {min_hours:g}h)"
            )
            return jobs

        keywords = search_config.get('keywords', [])
        sites = search_config.get('sites', [])
        max_results = int(settings.get('max_results_per_query', 10))
        max_pages = max(1, int(settings.get('max_pages_per_query', 1)))
        min_seconds_between_queries = max(0.0, float(settings.get('min_seconds_between_queries', 1.0)))
        max_consecutive_failures = max(1, int(settings.get('max_consecutive_failures', 3)))
        serper_stop_on_rate_limit = bool(settings.get('serper_stop_on_rate_limit', True))
        # Serper time filter: qdr:h/d/w/m/y (hour/day/week/month/year). Empty = no filter.
        serper_time_filter = str(settings.get('serper_time_filter', 'qdr:d')).strip()
        # Country bias(es) for Google ranking (gl). One request is sent per (query, country).
        # Accepts a list or comma-separated string, and the legacy single 'serper_country'.
        raw_countries = settings.get('serper_countries', settings.get('serper_country', ''))
        if isinstance(raw_countries, str):
            countries = [c.strip().lower() for c in raw_countries.split(',') if c.strip()]
        elif isinstance(raw_countries, list):
            countries = [str(c).strip().lower() for c in raw_countries if str(c).strip()]
        else:
            countries = []
        if not countries:
            countries = ['']  # single unbiased query
        negative_terms = coerce_string_list(settings.get('query_negative_terms'), [])
        jitter_max_seconds = max(0.0, min(float(settings.get('query_jitter_max_seconds', 0.4)), 2.0))

        if not keywords or not sites:
            logger.warning(f"{site_name}: No keywords or sites configured")
            return jobs

        # Map result domains back to friendly board names for the alert "source" label.
        domain_to_name = {
            s['domain']: s.get('name', s['domain'])
            for s in sites if s.get('domain')
        }

        def next_query_delay() -> float:
            return min_seconds_between_queries + random.uniform(0.0, jitter_max_seconds)

        try:
            queries = self._build_serper_queries(keywords, sites, negative_terms)
            query_specs = [(query, gl) for query in queries for gl in countries]
            self.metrics['google_queries_available'] = len(query_specs)

            requests_made = 0
            succeeded = 0
            consecutive_failures = 0
            stop = False

            for query, gl in query_specs:
                for page in range(1, max_pages + 1):
                    payload: dict[str, Any] = {'q': query, 'num': max_results}
                    if page > 1:
                        payload['page'] = page
                    if serper_time_filter:
                        payload['tbs'] = serper_time_filter
                    if gl:
                        payload['gl'] = gl

                    error_state: dict[str, Any] = {}
                    data = await self._serper_request(payload, settings, error_state)
                    requests_made += 1
                    self.metrics['google_queries_executed'] = requests_made

                    if error_state.get('rate_limited'):
                        self.metrics['google_rate_limited'] += 1
                        if serper_stop_on_rate_limit:
                            self.metrics['google_stopped_early_reason'] = 'rate_limited'
                            logger.warning(f"{site_name}: Stopping early due to Serper rate-limit response")
                            stop = True
                            break

                    if not data:
                        status = error_state.get('status')
                        detail = error_state.get('body') or error_state.get('last_error') or 'no response'
                        self.metrics['google_last_error'] = f"HTTP {status}: {detail}"
                        consecutive_failures += 1
                        if consecutive_failures >= max_consecutive_failures:
                            if not self.metrics['google_stopped_early_reason']:
                                self.metrics['google_stopped_early_reason'] = 'consecutive_failures'
                            logger.warning(
                                f"{site_name}: Stopping early after {consecutive_failures} consecutive failed queries"
                            )
                            stop = True
                        break

                    consecutive_failures = 0
                    succeeded += 1
                    organic = data.get('organic', []) or []
                    for item in organic:
                        link = item.get('link', '')
                        self.watch_company_from_url(link, via='search')
                        netloc = urlsplit(link).netloc.lower()
                        board = next((name for dom, name in domain_to_name.items() if dom in netloc), 'Search')
                        self._handle_search_item(
                            item.get('title', ''),
                            link,
                            item.get('snippet', ''),
                            f"Serper-{board}",
                            site_name,
                            jobs,
                        )

                    if len(organic) < max_results:
                        break
                    if page == max_pages:
                        # Still full on the last page we fetch: some results were cut off.
                        self.metrics['google_queries_saturated'] += 1
                        logger.warning(
                            f"{site_name}: query still returned a full page after {max_pages} page(s); "
                            f"some results were cut off: {query[:80]}…"
                        )
                        break
                    self.metrics['google_extra_pages'] += 1
                    await asyncio.sleep(next_query_delay())

                if stop:
                    break
                await asyncio.sleep(next_query_delay())

            if succeeded:
                self.state['serper_last_run'] = time.time()
            health_tracker.record_success(site_name, len(jobs))
            logger.info(f"{site_name}: Found {len(jobs)} new jobs from {requests_made} requests")
        except Exception as e:
            health_tracker.record_failure(site_name, str(e))
            logger.error(f"{site_name} error: {e}")

        return jobs

    # ============= JOB BOARD POLLING (GREENHOUSE / LEVER / ASHBY / RECRUITEE) =============
    def is_ignored_company(self, company: str = '', url: str = '', board_key: str = '') -> bool:
        """True if the company name, the company slug in the link, or the watchlist key's
        slug matches an ignore_companies entry."""
        if not self.ignored_companies:
            return False
        candidates = {
            company_key(company),
            company_key(company_slug_from_url(url)) if url else '',
            company_key((board_key or board_key_from_url(url)).partition(':')[2]) if (board_key or url) else '',
        }
        return bool((candidates - {''}) & self.ignored_companies)

    def watch_company_from_url(self, url: str, via: str) -> bool:
        """Add the company behind a job-board URL to the watchlist. Returns True if new."""
        if not JOB_BOARDS_CONFIG.get('enabled', False):
            return False
        key = board_key_from_url(url)
        if not key or key in self.watchlist or self.is_ignored_company(board_key=key):
            return False
        self.watchlist[key] = {'added': time.time(), 'via': via, 'fails': 0}
        self.metrics['boards_discovered'] += 1
        logger.info(f"JobBoards: Watching new company {key} (found via {via})")
        return True

    async def discover_board_companies(self):
        """Every `discovery_every_days`, run a wide Google search (past month, up to 100 results
        per keyword) over the boards the bot can poll, purely to grow the watchlist. These
        results never trigger alerts."""
        cfg = JOB_BOARDS_CONFIG
        site_name = "BoardDiscovery"
        if not cfg.get('enabled', False) or not SERPER_API_KEY:
            return
        every_days = float(cfg.get('discovery_every_days', 7) or 0)
        days_since = (time.time() - float(self.state.get('discovery_last_run') or 0)) / 86400
        if every_days <= 0 or days_since < every_days:
            return

        search_config = load_google_search_config()
        settings = search_config.get('settings', {}) or {}
        keywords = search_config.get('keywords', [])
        sites = search_config.get('sites', [])
        pollable = {
            str(s.get('domain')) for s in sites
            if str(s.get('domain') or '') in POLLABLE_SITE_DOMAINS
        }
        if not keywords or not pollable:
            return
        queries = self._build_serper_queries(keywords, sites, [], only_domains=pollable)
        # Pages of 10: free Serper accounts reject num > 10 ("Query pattern not allowed").
        pages = max(1, min(10, int(cfg.get('discovery_pages_per_query', 5))))
        time_filter = str(cfg.get('discovery_time_filter', 'qdr:m')).strip()

        succeeded = 0
        failed = False
        before = len(self.watchlist)
        for query in queries:
            for page in range(1, pages + 1):
                payload: dict[str, Any] = {'q': query, 'num': 10}
                if page > 1:
                    payload['page'] = page
                if time_filter:
                    payload['tbs'] = time_filter
                error_state: dict[str, Any] = {}
                data = await self._serper_request(payload, settings, error_state)
                self.metrics['boards_discovery_queries'] += 1
                if not data:
                    logger.warning(
                        f"{site_name}: query failed (HTTP {error_state.get('status')}): "
                        f"{error_state.get('body') or error_state.get('last_error')}"
                    )
                    failed = True
                    break
                succeeded += 1
                organic = data.get('organic', []) or []
                for item in organic:
                    self.watch_company_from_url(item.get('link', ''), via='discovery')
                await asyncio.sleep(1.0)
                if len(organic) < 10:
                    break
            if failed:
                break

        if succeeded and not failed:
            self.state['discovery_last_run'] = time.time()
        elif failed:
            # Try again in a day rather than on every run.
            self.state['discovery_last_run'] = time.time() - max(0.0, every_days - 1) * 86400
        logger.info(
            f"{site_name}: {len(self.watchlist) - before} new companies from {succeeded} queries "
            f"(watchlist: {len(self.watchlist)})"
        )

    async def poll_job_boards(self) -> list[dict]:
        """Fetch every watched company's open jobs straight from its job board's public API
        and send the mobile roles posted within `max_job_age_days` that pass the filters."""
        jobs: list[dict] = []
        site_name = "JobBoards"
        cfg = JOB_BOARDS_CONFIG
        if not cfg.get('enabled', False):
            return jobs

        configured = {
            key for key in (normalize_board_key(k) for k in (cfg.get('companies') or [])) if key
        }
        for key in configured:
            self.watchlist.setdefault(key, {'added': time.time(), 'via': 'config', 'fails': 0})
        for key in [k for k in self.watchlist if self.is_ignored_company(board_key=k)]:
            self.watchlist.pop(key, None)
            self.metrics['boards_removed'] += 1
            logger.info(f"{site_name}: Stopped watching {key} (in ignore_companies)")
        keys = sorted(self.watchlist)
        if not keys:
            logger.info(f"{site_name}: Watchlist is empty (it fills from Google results)")
            return jobs

        max_age_seconds = float(cfg.get('max_job_age_days', 7)) * 86400
        remove_after = max(1, int(cfg.get('remove_after_failures', 5)))
        now = time.time()

        results = await asyncio.gather(*(fetch_board_postings(key) for key in keys))

        ok = 0
        last_error = ''
        for key, (postings, error) in zip(keys, results):
            entry = self.watchlist.get(key, {})
            if postings is None:
                self.metrics['boards_failed'] += 1
                last_error = f"{key}: {error}"
                entry['fails'] = int(entry.get('fails', 0)) + 1
                if entry['fails'] >= remove_after and key not in configured:
                    self.watchlist.pop(key, None)
                    self.metrics['boards_removed'] += 1
                    logger.info(f"{site_name}: Stopped watching {key} after {entry['fails']} failed checks ({error})")
                else:
                    logger.info(f"{site_name}: {key} check failed ({error})")
                continue

            ok += 1
            entry['fails'] = 0
            entry['last_ok'] = now
            for posting in postings:
                self.metrics['boards_jobs_scanned'] += 1
                # Most of a company's jobs aren't mobile roles: skip those quietly.
                if not self.title_passes_filter(posting['title']):
                    continue
                posted_at = posting.get('posted_at')
                if posted_at and now - posted_at > max_age_seconds:
                    self.metrics['boards_jobs_too_old'] += 1
                    continue
                sent_before = len(jobs)
                self._consider_job(posting, site_name, jobs)
                if len(jobs) > sent_before:
                    entry['last_match'] = now

        self.metrics['boards_polled'] = ok
        self._cap_watchlist(int(cfg.get('max_companies', 400)), configured)
        self.metrics['boards_watchlist'] = len(self.watchlist)

        if ok:
            health_tracker.record_success(site_name, len(jobs))
        else:
            health_tracker.record_failure(site_name, f"all {len(keys)} board checks failed; last: {last_error}")
        logger.info(
            f"{site_name}: Found {len(jobs)} new jobs from {ok}/{len(keys)} company boards "
            f"({self.metrics['boards_failed']} failed)"
        )
        return jobs

    def _cap_watchlist(self, max_companies: int, keep: set[str]):
        """Keep the watchlist at most max_companies long, dropping the companies that have gone
        longest without a matching job (hand-configured ones are always kept)."""
        if max_companies <= 0 or len(self.watchlist) <= max_companies:
            return
        removable = sorted(
            (k for k in self.watchlist if k not in keep),
            key=lambda k: float(self.watchlist[k].get('last_match') or self.watchlist[k].get('added') or 0),
        )
        for key in removable[: len(self.watchlist) - max_companies]:
            self.watchlist.pop(key, None)
            self.metrics['boards_removed'] += 1

    # ============= STARTUP JOBS API =============
    async def scrape_startup_jobs(self) -> list[dict]:
        """Fetch recent jobs from the Startup Jobs API (api.startup.jobs, free API key).

        One search per `search_terms` entry (matches job titles and company names), newest
        first, limited to the last `lookback_days`. Scraped listings reach the API about 24h
        after they go live, so the lookback deliberately overlaps earlier runs; seen-jobs
        dedup drops the repeats. Per the API terms, the Telegram message links the job title
        to the job's startup.jobs `url` and credits "Startup Jobs" as the source.
        """
        jobs: list[dict] = []
        site_name = "StartupJobs"
        cfg = STARTUPJOBS_CONFIG

        if not cfg.get('enabled', False):
            logger.debug(f"{site_name}: Disabled in config")
            return jobs
        if not STARTUPJOBS_API_KEY:
            health_tracker.record_failure(
                site_name,
                "STARTUPJOBS_API_KEY missing (free key: https://startup.jobs/account/api_keys)",
            )
            logger.warning(f"{site_name}: Skipped (no STARTUPJOBS_API_KEY)")
            return jobs

        terms = [str(t).strip() for t in (cfg.get('search_terms') or []) if str(t).strip()]
        if not terms:
            logger.warning(f"{site_name}: No search_terms configured")
            return jobs
        lookback_days = max(1, int(cfg.get('lookback_days', 3)))
        max_pages = max(1, int(cfg.get('max_pages_per_term', 3)))
        min_gap = max(0.0, float(cfg.get('min_seconds_between_requests', 1.0)))
        posted_after = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime('%Y-%m-%d')
        headers = {'Authorization': f'Bearer {STARTUPJOBS_API_KEY}', 'Accept': 'application/json'}

        succeeded = 0
        stop = False
        try:
            for term in terms:
                cursor = None
                cut_off = False
                for page in range(1, max_pages + 1):
                    params: dict[str, Any] = {'q': term, 'posted_after': posted_after, 'limit': 50}
                    if cursor is not None:
                        params['starting_after'] = cursor
                    error_state: dict[str, Any] = {}
                    data = await http_client.get_json(
                        STARTUPJOBS_API_URL,
                        params=params,
                        headers=headers,
                        max_retries_override=2,
                        fail_fast_on_rate_limit=True,
                        error_state=error_state,
                    )
                    self.metrics['startupjobs_requests'] += 1

                    if not data:
                        status = error_state.get('status')
                        detail = error_state.get('body') or error_state.get('last_error') or 'no response'
                        self.metrics['startupjobs_last_error'] = (
                            f"HTTP {status}: {detail}" if status else str(detail)
                        )
                        # Bad key or rate limit: further requests this run would fail the same way.
                        stop = bool(error_state.get('rate_limited')) or status in (401, 403)
                        break

                    succeeded += 1
                    for notice in data.get('notices') or []:
                        logger.info(f"{site_name}: API notice: {notice}")
                    for item in data.get('data') or []:
                        if isinstance(item, dict):
                            self._handle_startup_job(item, site_name, jobs)

                    cursor = data.get('next_cursor')
                    if not data.get('has_more') or cursor is None:
                        break
                    if page == max_pages:
                        cut_off = True
                        break
                    await asyncio.sleep(min_gap)

                if cut_off:
                    self.metrics['startupjobs_terms_cut_off'] += 1
                    logger.warning(
                        f"{site_name}: '{term}' still had more results after {max_pages} pages; "
                        "older matches in the lookback window were skipped "
                        "(raise max_pages_per_term or lower lookback_days)"
                    )

                if stop:
                    logger.warning(f"{site_name}: Stopping early: {self.metrics['startupjobs_last_error']}")
                    break
                await asyncio.sleep(min_gap)
        except Exception as e:
            self.metrics['startupjobs_last_error'] = str(e)
            logger.error(f"{site_name} error: {e}")

        if succeeded:
            health_tracker.record_success(site_name, len(jobs))
        else:
            health_tracker.record_failure(
                site_name, self.metrics['startupjobs_last_error'] or 'no successful requests'
            )
        logger.info(
            f"{site_name}: Found {len(jobs)} new jobs from {self.metrics['startupjobs_requests']} requests"
        )
        return jobs

    def _handle_startup_job(self, item: dict, site_name: str, jobs: list[dict]):
        """Turn one Startup Jobs API job into our job dict and pass it through _consider_job."""
        title = ' '.join(str(item.get('title') or '').split())
        url = normalize_job_url(str(item.get('url') or ''))
        if not title or not url:
            return
        company = item.get('company') if isinstance(item.get('company'), dict) else {}
        location = item.get('location') if isinstance(item.get('location'), dict) else {}
        workplace = str(item.get('workplace_type') or '')
        full_place = ', '.join(
            str(p) for p in (location.get('city'), location.get('state'), location.get('country')) if p
        )
        short_place = ', '.join(str(p) for p in (location.get('city'), location.get('country')) if p)
        workplace_label = {'remote': 'Remote', 'hybrid': 'Hybrid', 'on-site': 'On-site'}.get(workplace, '')

        self._consider_job({
            'title': title,
            'company': str(company.get('name') or '').strip(),
            'url': url,
            'source': 'Startup Jobs',
            # description_html must keep its attribution paragraph if displayed, so it isn't.
            'description': '',
            'location_text': f"{workplace} {full_place}",
            'location_hint': ' · '.join(p for p in (workplace_label, short_place) if p),
            'country_code': location.get('country_code') or '',
            'location_is_structured': True,
            'salary': str(item.get('salary') or ''),
        }, site_name, jobs)

    # ============= STARTUPMAP (startupmap.one, no key) =============
    async def scrape_startupmap(self) -> list[dict]:
        """New mobile roles at European startups from StartupMap, which collects them daily
        from the companies' own career pages.

        Reads the public job sitemap (every live job's link and posting date, newest first),
        keeps the links posted within `lookback_days` whose words pass the title filter
        (".../job/senior-ios-engineer-plum-…"), and opens each of those job pages once. A page
        gives the title, company, location, posting date and the company's own apply link:
        the alert links there, and a Greenhouse/Lever/Ashby/Recruitee link also adds the
        company to the watchlist. Only jobs posted within `max_job_age_days` are sent.
        StartupMap's robots.txt allows the sitemap and job pages (only /api is off-limits).
        """
        jobs: list[dict] = []
        site_name = "StartupMap"
        cfg = STARTUPMAP_CONFIG
        if not cfg.get('enabled', False):
            return jobs

        lookback_days = max(1, int(cfg.get('lookback_days', 90)))
        max_age_seconds = float(cfg.get('max_job_age_days', 7)) * 86400
        max_pages = max(1, int(cfg.get('max_pages_per_run', 30)))
        min_gap = max(0.0, float(cfg.get('min_seconds_between_requests', 1.0)))
        now = time.time()

        # Job pages already opened and not sent: {url: when}. Kept while inside the lookback.
        checked = self.state.get('startupmap_checked')
        checked = {
            url: ts for url, ts in (checked.items() if isinstance(checked, dict) else [])
            if isinstance(ts, (int, float)) and now - ts < (lookback_days + 2) * 86400
        }
        self.state['startupmap_checked'] = checked

        error_state: dict[str, Any] = {}
        xml_text = await http_client.get_text(
            str(cfg.get('sitemap_url') or STARTUPMAP_SITEMAP_URL), headers=STARTUPMAP_HEADERS,
            max_retries_override=2, error_state=error_state,
        )
        entries = parse_sitemap(xml_text) if xml_text else []
        if not entries:
            status = error_state.get('status')
            if not xml_text:
                error = f"sitemap HTTP {status}" if status and status != 200 else (
                    f"sitemap: {error_state.get('last_error') or 'no data'}"
                )
            else:
                error = "sitemap has no job links (format changed?)"
            self.metrics['startupmap_last_error'] = error
            health_tracker.record_failure(site_name, error)
            logger.warning(f"{site_name}: {error}")
            return jobs
        self.metrics['startupmap_sitemap_jobs'] = len(entries)

        since = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime('%Y-%m-%d')
        candidates = []
        for url, lastmod in entries:
            if lastmod and lastmod < since:
                continue
            words = startupmap_slug_words(url)
            if not words or not self.title_passes_filter(words):
                continue
            if url in checked or not self.is_new_job(self.generate_job_id(url)):
                continue
            candidates.append(url)
        self.metrics['startupmap_candidates'] = len(candidates)
        if len(candidates) > max_pages:
            self.metrics['startupmap_deferred'] = len(candidates) - max_pages
            logger.info(f"{site_name}: {len(candidates) - max_pages} job pages left for the next run")

        opened = 0
        for index, url in enumerate(candidates[:max_pages]):
            if index:
                await asyncio.sleep(min_gap)
            page_state: dict[str, Any] = {}
            page = await http_client.get_text(
                url, headers=STARTUPMAP_HEADERS, max_retries_override=2,
                fail_fast_on_rate_limit=True, error_state=page_state,
            )
            self.metrics['startupmap_pages'] += 1
            if not page:
                status = page_state.get('status')
                if status in (404, 410):  # taken down since the sitemap was built
                    checked[url] = now
                    opened += 1
                    continue
                self.metrics['startupmap_page_errors'] += 1
                self.metrics['startupmap_last_error'] = (
                    f"job page HTTP {status}" if status and status != 200
                    else f"job page: {page_state.get('last_error') or 'no data'}"
                )
                if page_state.get('rate_limited'):
                    logger.warning(f"{site_name}: Rate limited; the rest wait for the next run")
                    break
                continue
            info = parse_startupmap_job(page)
            if info is None:
                self.metrics['startupmap_page_errors'] += 1
                self.metrics['startupmap_last_error'] = "no job data on the job page (layout changed?)"
                logger.warning(f"{site_name}: No job data found on {url}")
                continue
            opened += 1

            if info['apply_url'] and self.title_passes_filter(info['title']):
                self.watch_company_from_url(info['apply_url'], via=site_name)
            if info['closed']:
                checked[url] = now
                continue
            if info['posted_at'] and now - info['posted_at'] > max_age_seconds:
                self.metrics['startupmap_too_old'] += 1
                checked[url] = now
                logger.info(f"{site_name}: Older than {max_age_seconds / 86400:g} days: {info['title'][:100]}")
                continue
            sent_before = len(jobs)
            self._consider_job(self._startupmap_job(info, url), site_name, jobs)
            if len(jobs) == sent_before:
                # Filtered out: no need to open it again. Sent jobs are remembered as seen
                # once the Telegram message goes out (so a failed send is retried).
                checked[url] = now

        attempted = min(len(candidates), max_pages)
        if attempted and not opened:
            health_tracker.record_failure(site_name, self.metrics['startupmap_last_error'] or 'no job pages could be read')
        else:
            health_tracker.record_success(site_name, len(jobs))
        logger.info(
            f"{site_name}: Found {len(jobs)} new jobs; opened {opened}/{attempted} job pages "
            f"({len(candidates)} new mobile links among {len(entries)} jobs)"
        )
        return jobs

    @staticmethod
    def _startupmap_job(info: dict, page_url: str) -> dict:
        """Our job dict from parse_startupmap_job() output."""
        workplace = info['workplace']
        place = info['place'] if info['place'].lower() != 'remote' else ''
        if workplace == 'Remote' and info['applicant_countries']:
            where = list(info['applicant_countries'])
        else:
            where = [p for p in (place, info['country']) if p]
        shown = ', '.join(where[:4]) + (f" +{len(where) - 4}" if len(where) > 4 else '')
        hint = _location_hint(workplace, shown)
        if info['visa_sponsorship']:
            hint = f"{hint} · visa sponsorship" if hint else "Visa sponsorship"
        return {
            'title': info['title'],
            'company': info['company'],
            # Link to the company's own posting; dedup on the StartupMap page.
            'url': normalize_job_url(info['apply_url']) if info['apply_url'] else page_url,
            'dedup_url': page_url,
            'source': 'StartupMap',
            'description': '',
            # Workplace right before the countries, so "Remote United States" and the like
            # match the exclude phrases (StartupMap gets the same region rules as Google).
            'location_text': ' '.join(p for p in (workplace, info['country'], *where) if p),
            'location_hint': hint,
            'country_code': info['country_code'],
            'salary': info['salary'],
        }

# ============= TELEGRAM NOTIFICATION =============
async def _deliver_telegram_message(session, url: str, payload: dict) -> bool:
    """Send a single Telegram message with retry/backoff. Returns True on success."""
    for attempt in range(TELEGRAM_MAX_RETRIES):
        try:
            async with session.post(url, json=payload) as response:
                if response.status == 200:
                    return True

                error_text = await response.text()
                retriable = response.status in (429, 500, 502, 503, 504)
                if not retriable:
                    logger.error(f"Telegram API error (status {response.status}): {error_text}")
                    return False

                delay = min(TELEGRAM_RETRY_BASE_DELAY * (2 ** attempt), TELEGRAM_RETRY_MAX_DELAY)
                if response.status == 429:
                    try:
                        error_payload = json.loads(error_text)
                        retry_after = float(error_payload.get('parameters', {}).get('retry_after', 0))
                        delay = max(delay, retry_after)
                    except Exception:
                        pass
                logger.warning(
                    f"Telegram API temporary error (status {response.status}), "
                    f"retrying in {delay}s (attempt {attempt + 1}/{TELEGRAM_MAX_RETRIES})"
                )
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            delay = min(TELEGRAM_RETRY_BASE_DELAY * (2 ** attempt), TELEGRAM_RETRY_MAX_DELAY)
            logger.warning(
                f"Telegram delivery failed ({e}), retrying in {delay}s "
                f"(attempt {attempt + 1}/{TELEGRAM_MAX_RETRIES})"
            )
        except Exception as e:
            logger.error(f"Unexpected Telegram error: {e}")
            return False

        if attempt < TELEGRAM_MAX_RETRIES - 1:
            await asyncio.sleep(delay)

    logger.error("Telegram delivery failed after retries")
    return False


async def send_telegram_notification(jobs: list[dict]) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.warning("Telegram credentials not configured")
        return False
    
    if not jobs:
        logger.info("No new jobs to notify")
        return True
    
    try:
        session = await http_client.get_session()

        def _escape_text(value: str, max_length: int, fallback: str = 'Unknown') -> str:
            normalized = (value or '').strip()
            if not normalized:
                normalized = fallback
            return html.escape(normalized[:max_length], quote=False)

        header = f"🔔 <b>{len(jobs)} New Job(s) Found!</b>\n"
        header += f"📅 {datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
        header += "─" * 30 + "\n\n"

        messages = []
        current_message = header

        for i, job in enumerate(jobs, 1):
            title = _escape_text(job.get('title', ''), 100)
            company = _escape_text(job.get('company', ''), 50, fallback='')
            source = _escape_text(job.get('source', ''), 60)
            hint = _escape_text(job.get('location_hint', ''), 60, fallback='')
            salary = _escape_text(job.get('salary', ''), 80, fallback='')
            snippet = _escape_text(job.get('description', ''), 200, fallback='')
            url = html.escape(job.get('url', ''), quote=True)

            # The title links to the posting (required for Startup Jobs API attribution).
            if url:
                job_text = f"<b>{i}. <a href=\"{url}\">{title}</a></b>\n"
            else:
                job_text = f"<b>{i}. {title}</b>\n"
            if company:
                job_text += f"🏢 {company}\n"
            if hint:
                job_text += f"📍 {hint}\n"
            if salary:
                job_text += f"💰 {salary}\n"
            if snippet:
                job_text += f"📝 {snippet}\n"
            job_text += f"🌐 {source}\n"
            if url:
                job_text += f"🔗 <a href=\"{url}\">Apply Here</a>\n\n"
            else:
                job_text += "🔗 No URL provided\n\n"

            if len(current_message) + len(job_text) > 4000:
                messages.append(current_message)
                current_message = header + job_text
            else:
                current_message += job_text

        if current_message:
            messages.append(current_message)

        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"

        for msg in messages:
            payload = {
                'chat_id': TELEGRAM_CHAT_ID,
                'text': msg,
                'parse_mode': 'HTML',
                'disable_web_page_preview': True
            }

            if not await _deliver_telegram_message(session, url, payload):
                return False

            await asyncio.sleep(0.5)

        logger.info(f"Successfully sent {len(messages)} Telegram message(s)")
        return True
    except Exception as e:
        logger.error(f"Error sending Telegram notification: {e}")
        return False


async def send_telegram_status(text: str) -> bool:
    """Send a standalone status/heartbeat/alert message (not a job listing)."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.warning("Telegram credentials not configured; skipping status message")
        return False
    try:
        session = await http_client.get_session()
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = {
            'chat_id': TELEGRAM_CHAT_ID,
            'text': text,
            'parse_mode': 'HTML',
            'disable_web_page_preview': True,
        }
        return await _deliver_telegram_message(session, url, payload)
    except Exception as e:
        logger.error(f"Error sending Telegram status: {e}")
        return False


def detect_run_issues(metrics: dict) -> list[str]:
    """Return human-readable problems for this run (empty list = healthy)."""
    issues: list[str] = []
    for failed in health_tracker.get_failed_sites():
        issues.append(f"{failed['site']} failing: {failed['error']}")
    if metrics.get('google_rate_limited', 0) > 0:
        issues.append(f"Search rate-limited ×{metrics['google_rate_limited']}")
    if metrics.get('google_queries_available', 0) > 0 and metrics.get('google_queries_executed', 0) == 0:
        issues.append("Search ran 0 queries (check API key / quota)")
    reason = metrics.get('google_stopped_early_reason')
    if reason:
        detail = metrics.get('google_last_error', '')
        issues.append(f"Search stopped early: {reason}" + (f" — {detail}" if detail else ""))
    elif metrics.get('google_last_error'):
        issues.append(f"Search error: {metrics['google_last_error']}")
    return issues


def build_status_message(
    metrics: dict, new_job_count: int, issues: list[str], recovered: bool = False
) -> str:
    """Compose an alert (issues present), recovery notice, or heartbeat status message."""
    now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    if issues:
        lines = ["⚠️ <b>Job Monitor — Issues Detected</b>", f"📅 {now}", ""]
        for issue in issues:
            lines.append(f"• {html.escape(issue, quote=False)}")
    elif recovered:
        lines = ["✅ <b>Job Monitor — Back to Normal</b>", f"📅 {now}", "", "Search is working again."]
    else:
        lines = ["✅ <b>Job Monitor — Heartbeat</b>", f"📅 {now}"]

    lines.append("")
    lines.append(f"🆕 New jobs this run: {new_job_count}")
    if metrics.get('google_skipped_schedule'):
        lines.append("🔎 Google search: not due this run")
    else:
        lines.append(
            f"🔎 Search queries: {metrics.get('google_queries_executed', 0)}"
            f"/{metrics.get('google_queries_available', 0)}"
        )
    if metrics.get('boards_watchlist'):
        lines.append(
            f"🏢 Company boards checked: {metrics.get('boards_polled', 0)}"
            f"/{metrics.get('boards_watchlist', 0)}"
        )
    rejected_title = metrics.get('jobs_rejected_title', 0)
    if rejected_title:
        lines.append(f"🔤 Rejected by title filter: {rejected_title}")
    rejected = metrics.get('jobs_rejected_location', 0)
    if rejected:
        lines.append(f"📍 Rejected by location filter: {rejected}")
    excluded = metrics.get('jobs_excluded_location', 0) + metrics.get('jobs_excluded_country', 0)
    if excluded:
        lines.append(f"🚫 Excluded (location): {excluded}")
    duplicates = metrics.get('jobs_duplicate_across_sources', 0)
    if duplicates:
        lines.append(f"♻️ Same role from another source: {duplicates}")
    working = health_tracker.get_working_sites()
    if working:
        summary = ", ".join(f"{w['site']}({w['jobs_found']})" for w in working)
        lines.append(f"🌐 Sources: {html.escape(summary, quote=False)}")
    return "\n".join(lines)


def issue_signature(issues: list[str]) -> str:
    """Fingerprint of a run's problems. Digits are masked so a changing count
    ("rate-limited ×2" vs "×3") doesn't count as a new problem."""
    return ' | '.join(sorted(re.sub(r'\d+', '#', issue) for issue in issues))


async def send_run_status(scraper: 'JobSiteScraper', new_jobs: list[dict], issues: list[str]):
    """Send the failure alert, recovery notice or daily heartbeat for this run.

    Uses scraper.state (saved with the seen jobs) so a lasting problem such as running out of
    credits alerts once, then again only every `alert_repeat_hours` while it persists, plus one
    "back to normal" message when it clears. The heartbeat goes out once per UTC day on the first
    run at or after `heartbeat_hour_utc`, so a delayed or skipped scheduled run can't drop it.
    """
    state = scraper.state
    now = datetime.now(timezone.utc)
    today = now.strftime('%Y-%m-%d')
    alert_on_failures = bool(NOTIFICATIONS_CONFIG.get('alert_on_failures', True))
    alert_repeat_hours = float(NOTIFICATIONS_CONFIG.get('alert_repeat_hours', 24))
    heartbeat_enabled = bool(NOTIFICATIONS_CONFIG.get('heartbeat_enabled', True))
    heartbeat_hour = int(NOTIFICATIONS_CONFIG.get('heartbeat_hour_utc', 8))

    last_signature = str(state.get('alert_signature') or '')
    try:
        last_alert_at = float(state.get('alert_sent_at') or 0)
    except (TypeError, ValueError):
        last_alert_at = 0.0

    if new_jobs:
        state['heartbeat_date'] = today  # the job alert itself shows the bot is alive today

    if issues:
        if not alert_on_failures:
            return
        signature = issue_signature(issues)
        repeat_due = now.timestamp() - last_alert_at >= alert_repeat_hours * 3600
        if signature == last_signature and not repeat_due:
            logger.info("Same issues as the last alert; skipping the repeat Telegram alert")
            return
        if await send_telegram_status(build_status_message(scraper.metrics, len(new_jobs), issues)):
            state['alert_signature'] = signature
            state['alert_sent_at'] = now.timestamp()
            state['heartbeat_date'] = today
        else:
            logger.warning("Failed to send failure alert")
        return

    if last_signature and scraper.metrics.get('google_skipped_schedule'):
        # Google search didn't run this time, so we can't tell yet whether the problem cleared.
        return

    if last_signature:
        message = build_status_message(scraper.metrics, len(new_jobs), [], recovered=True)
        if await send_telegram_status(message):
            state.pop('alert_signature', None)
            state.pop('alert_sent_at', None)
            state['heartbeat_date'] = today
        else:
            logger.warning("Failed to send recovery notice")
        return

    if heartbeat_enabled and now.hour >= heartbeat_hour and state.get('heartbeat_date') != today:
        if await send_telegram_status(build_status_message(scraper.metrics, len(new_jobs), [])):
            state['heartbeat_date'] = today
        else:
            logger.warning("Failed to send heartbeat")

# ============= CLI ARGUMENT PARSING =============
def parse_args():
    parser = argparse.ArgumentParser(
        description='Job Monitor Bot - checks job boards, Google (Serper.dev), StartupMap and Startup Jobs, sends Telegram notifications'
    )
    parser.add_argument(
        '--dry-run',
        action='store_true',
        help='Test mode: search but skip Telegram notifications and seen_jobs.json updates. Prints a report of what was found.'
    )
    return parser.parse_args()

def print_dry_run_report(jobs: list[dict], issues: list[str]):
    """Print detailed report for dry-run mode."""
    print("\n" + "=" * 60)
    print("DRY RUN REPORT")
    print("=" * 60)

    if issues:
        print(f"\n⚠️  ISSUES ({len(issues)}):")
        print("-" * 40)
        for issue in issues:
            print(f"  • {issue}")

    # Working sites
    working = health_tracker.get_working_sites()
    print(f"\n✅ WORKING SITES ({len(working)}):")
    print("-" * 40)
    if working:
        for site in working:
            print(f"  ✓ {site['site']}: {site['jobs_found']} jobs found")
    else:
        print("  No working sites found")
    
    # Failed sites
    failed = health_tracker.get_failed_sites()
    print(f"\n❌ FAILED SITES ({len(failed)}):")
    print("-" * 40)
    if failed:
        for site in failed:
            print(f"  ✗ {site['site']}")
            print(f"    Reason: {site['error']}")
            print(f"    Failures: {site['failures']}")
            print()
    else:
        print("  All sites working!")
    
    # Jobs found
    print(f"\n📋 JOBS FOUND ({len(jobs)}):")
    print("-" * 40)
    if jobs:
        for i, job in enumerate(jobs[:20], 1):  # Show first 20
            title = job.get('title', 'Unknown')[:60]
            company = job.get('company', 'Unknown')[:30]
            source = job.get('source', 'Unknown')
            print(f"  {i}. [{source}] {title}")
            print(f"     Company: {company}")
        if len(jobs) > 20:
            print(f"\n  ... and {len(jobs) - 20} more jobs")
    else:
        print("  No matching jobs found")
    
    print("\n" + "=" * 60)
    print("END OF DRY RUN REPORT")
    print("=" * 60 + "\n")

# ============= MAIN =============
async def main(dry_run: bool = False) -> list[str]:
    """Run one search pass. Returns the run's issues (empty when healthy)."""
    logger.info("=" * 50)
    logger.info("Job Monitor Bot Starting")
    if dry_run:
        logger.info("🧪 DRY RUN MODE - No notifications, no seen_jobs.json updates")
    logger.info(f"Concurrent limit: {CONCURRENT_LIMIT}")
    logger.info("=" * 50)

    scraper = JobSiteScraper()
    issues: list[str] = []

    try:
        start_time = datetime.now()
        # Sources that link to the company's own posting go first: when the same role also
        # comes from Startup Jobs, that link wins. StartupMap runs before the board check so
        # companies it adds to the watchlist are checked in the same run.
        new_jobs = await scraper.scrape_serper_search()
        await scraper.discover_board_companies()
        new_jobs += await scraper.scrape_startupmap()
        new_jobs += await scraper.poll_job_boards()
        new_jobs += await scraper.scrape_startup_jobs()
        elapsed = (datetime.now() - start_time).total_seconds()

        logger.info(f"Scraping completed in {elapsed:.2f} seconds")
        scraper.log_operational_metrics()

        issues = detect_run_issues(scraper.metrics)
        if not SERPER_API_KEY:
            issues.append("SERPER_API_KEY missing — Google search skipped")

        if dry_run:
            print_dry_run_report(new_jobs, issues)
        else:
            if new_jobs:
                logger.info(f"Found {len(new_jobs)} new matching jobs")
                notification_sent = await send_telegram_notification(new_jobs)
                if not notification_sent:
                    raise RuntimeError("Notification failed. Keeping jobs unseen for retry on next run.")
                scraper.mark_jobs_as_seen(new_jobs)
            else:
                logger.info("No new matching jobs found")

            # Heartbeat / failure alert: separate from job notifications so silence
            # means "no new jobs", not "the bot broke".
            await send_run_status(scraper, new_jobs, issues)

            scraper.save_seen_jobs()

    except Exception as e:
        logger.error(f"Error in main: {e}")
        raise
    finally:
        await http_client.close()

    if issues:
        logger.error("Job Monitor Bot finished with issues: " + "; ".join(issues))
    else:
        logger.info("Job Monitor Bot Finished")
    return issues

if __name__ == "__main__":
    args = parse_args()
    run_issues = asyncio.run(main(dry_run=args.dry_run))
    # A non-zero exit marks the GitHub Actions run as failed, so a broken search shows up as a
    # red run (and GitHub's failure email) instead of a green one.
    sys.exit(1 if run_issues else 0)
