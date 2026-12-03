"""
Job Monitor Bot - checks companies' job boards, searches Google (via Serper.dev), and reads
remote job boards, Arbeitnow, Hacker News "Who is hiring?", StartupMap and the Startup Jobs API
for new mobile roles, keeps the remote and visa-sponsorship ones, and sends them to Telegram.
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
import urllib.robotparser
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from xml.etree import ElementTree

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
REMOTE_BOARDS_CONFIG = CONFIG.get('remote_boards', {}) or {}
ARBEITNOW_CONFIG = CONFIG.get('arbeitnow', {}) or {}
HN_CONFIG = CONFIG.get('hn_whos_hiring', {}) or {}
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
SCREENED_TTL_DAYS = REQUEST_CONFIG.get('screened_ttl_days', 14)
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

# Google also returns job *search* pages ("75 iOS Developer Jobs Hiring Now in Vaughan, ON",
# "React Native jobs in Toronto"): a single posting's title doesn't say "jobs".
# (".jobs" in a site name, as in "Landing.jobs", doesn't count.)
LISTING_PAGE_TITLE_RE = re.compile(r'(?<!\.)\b(?:jobs|vacancies|hiring now)\b', re.IGNORECASE)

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
            'details': _lever_details(job),
            'workplace': _workplace_key(job.get('workplaceType')),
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
            'details': str(job.get('descriptionPlain') or ''),
            'workplace': _workplace_key(job.get('workplaceType')) or ('remote' if job.get('isRemote') else ''),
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
            'details': _recruitee_details(offer),
            'workplace': _recruitee_workplace(offer),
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
# Every live job's link and posting date.
STARTUPMAP_JOBS_SITEMAP_URL = 'https://startupmap.one/sitemap-jobs.xml'
# Lists every startup's page (/startup/<name>_<country>), which gives the company names that
# end the job links.
STARTUPMAP_SITEMAP_URL = 'https://startupmap.one/sitemap.xml'
# The bot says what it is here. StartupMap's robots.txt welcomes crawlers, but its Cloudflare
# setup answers 403 to requests that claim to be Chrome without being one (the default UA).
STARTUPMAP_HEADERS = {
    'User-Agent': 'job-monitor-bot/1.0',
    'Accept': 'application/xml,text/xml;q=0.9,*/*;q=0.8',
}
_SITEMAP_URL_RE = re.compile(
    r'<url>\s*<loc>\s*([^<\s]+)\s*</loc>(?:\s*<lastmod>\s*([^<\s]*)\s*</lastmod>)?',
    re.IGNORECASE,
)
_STARTUPMAP_JOB_PATH_RE = re.compile(r'^/job/([a-z0-9]+(?:-[a-z0-9]+)*)/?$', re.IGNORECASE)
_STARTUPMAP_STARTUP_PATH_RE = re.compile(r'^/startup/([a-z0-9]+(?:_[a-z0-9]+)*)/?$', re.IGNORECASE)
_TITLE_WORD_CASE = {
    'ios': 'iOS', 'swiftui': 'SwiftUI', 'ai': 'AI', 'ml': 'ML', 'ui': 'UI', 'ux': 'UX',
    'qa': 'QA', 'api': 'API', 'sdk': 'SDK', 'sre': 'SRE', 'cto': 'CTO', 'vp': 'VP',
    'uk': 'UK', 'us': 'US', 'eu': 'EU', 'emea': 'EMEA',
}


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
    words = match.group(1).lower().split('-')
    return ' '.join(words[:-1] if len(words) > 1 else words)  # last word is the job's code


def startupmap_company_names(startup_urls: list[str]) -> set[str]:
    """Company names as they end StartupMap job links, from its startup page links:
    /startup/avelios_medical_de → "avelios medical" (the country code dropped)."""
    names = set()
    for url in startup_urls:
        match = _STARTUPMAP_STARTUP_PATH_RE.match(urlsplit(url or '').path)
        if not match:
            continue
        parts = match.group(1).lower().split('_')
        if len(parts) > 1 and len(parts[-1]) == 2:
            parts = parts[:-1]
        names.add(' '.join(parts))
    return names


def split_startupmap_words(words: str, company_names: set[str]) -> tuple[str, str]:
    """Split a job link's words into (title, company) at the longest known company name that
    ends them: ("senior ios engineer plum", {"plum"}) → ("senior ios engineer", "plum").
    The company is '' when none matches (it then stays at the end of the title)."""
    parts = words.split()
    for n in range(min(len(parts) - 1, 8), 0, -1):  # keep at least one title word
        if ' '.join(parts[-n:]) in company_names:
            return ' '.join(parts[:-n]), ' '.join(parts[-n:])
    return words, ''


def prettify_slug_words(words: str) -> str:
    """"senior ios engineer" → "Senior iOS Engineer"."""
    return ' '.join(_TITLE_WORD_CASE.get(w, w.capitalize()) for w in words.split())


# ============= REMOTE / VISA SCREENING =============
# With location_filter_mode "remote_or_visa" a role is only sent if it's remote or its posting
# mentions visa sponsorship or relocation support. The patterns run on normalize_for_match()
# text: lowercase, no accents, punctuation turned into spaces ("can't" → "can t",
# "H-1B" → "h 1b", "100%" → "100", "on-site" → "on site").
def _rx(*patterns: str) -> list[re.Pattern]:
    return [re.compile(p) for p in patterns]


_NEGATION = (
    r"(?:not|never|unable to|cannot|can not|can t|cant|won t|will not|do not|don t|does not|"
    r"doesn t|are not able to|is not able to|aren t able to|not able to|not in a position to)"
)
# "We can't sponsor visas", "visa sponsorship is not available", "without sponsorship".
VISA_NO_PATTERNS = _rx(
    rf"\b{_NEGATION} (?:\w+ ){{0,3}}?sponsor\w*",
    rf"\b{_NEGATION} (?:\w+ ){{0,2}}?(?:offer|provide|support|assist|help|cover|arrange|pay|fund|"
    r"facilitate)\w* (?:\w+ ){0,2}?(?:visa|visas|relocation|work permits?|immigration)\b",
    r"\bno (?:visa |immigration )?(?:sponsorship|sponsorships|visa support|relocation)\b",
    r"\bno visas?\b(?! (?:required|needed|necessary))",
    r"\b(?:visa|visas|visa sponsorship|sponsorship|relocation|visa support)(?: (?:is|are))?"
    r"(?: (?:available|offered|provided|possible|supported))? (?:not|unavailable|no|none)\b",
    r"\bwithout (?:\w+ ){0,3}?sponsorship\b",
    r"\b(?:own|transferable) (?:visa|visas|sponsorship|work permit)\b",
)
_WORK_RIGHT = (
    r"(?:right to work|rights to work|work authori[sz]ation|work permit|work visa|authori[sz]ed to work|"
    r"eligible to work|entitled to work|permitted to work|allowed to work|legally (?:able|allowed|"
    r"authori[sz]ed|eligible|entitled|permitted) to work|able to legally work|legally work)"
)
_NOT_A_PLACE = (
    r"(?!(?:your|their|his|her|any|one|a|an|which|where|country|countries|our|all|this|that|"
    r"order|the country|the countries|the location|the region)\b)"
)
# Roles that need the right to work (or residence) somewhere already. The captured words name
# the place, which is checked against location_filter → you_can_work_in.
WORK_RIGHTS_PATTERNS = _rx(
    rf"\b(?:must|need|needs|needed|required|requires|require|requirement|only|already|should|"
    rf"eligibility|valid|existing|current|full|unrestricted|permanent|hold|holds|possess)\b"
    rf"(?: \w+){{0,6}}? {_WORK_RIGHT}(?: \w+){{0,2}}? (?:in|for|within) (?:the )?{_NOT_A_PLACE}(\w+(?: \w+)?)",
    rf"\b(?:must|need to|needs to|required to|should) (?:\w+ ){{0,2}}?(?:based|located|living|residing|"
    rf"reside|resident|live|residents?) (?:in|within) (?:the )?{_NOT_A_PLACE}(\w+(?: \w+)?)",
    r"\b(us|u s|uk|eu|eea|uae|german|british|american|canadian|swiss|dutch|irish|european) "
    r"(?:citizens?|citizenship|nationals?|passport holders?|residents?) only\b",
    r"\b(?:existing|unrestricted|full|permanent) (?:\w+ ){0,2}?(?:right to work|work authori[sz]ation|"
    r"work rights)(?: (?:in|for) (?:the )?(\w+(?: \w+)?))?",
)
# "We sponsor visas", "visa sponsorship available", "Blue Card", "immigration support".
VISA_YES_PATTERNS = _rx(
    r"\bvisa (?:sponsorship|sponsor|sponsoring|sponsored|support|assistance|help|processing|application|"
    r"costs|fees|transfer|relocation|provided|included|covered|benefits?|and relocation|package)\b",
    r"\bsponsor\w* (?:\w+ ){0,3}?(?:visa|visas|work permits?|blue card|employment pass|h ?1 ?b|"
    r"skilled worker|tier 2|immigration)\b",
    r"\b(?:visa|visas|work permits?|blue card|h ?1 ?b) (?:\w+ ){0,3}?(?:sponsor|sponsored|sponsorship|sponsoring)\b",
    r"\bsponsorship (?:is |are )?(?:available|provided|offered|possible|supported|considered|on offer)\b",
    r"\b(?:open to|welcome|welcomes|welcoming|consider|considers|considering|accept|accepts|accepting) "
    r"(?:\w+ ){0,3}?(?:require|requires|requiring|need|needs|needing) (?:\w+ ){0,2}?(?:sponsorship|visa|"
    r"visas|work permits?)\b",
    r"\b(?:immigration|visa) (?:support|assistance|lawyers?|attorneys?|counsel|services|costs|fees|help|"
    r"process(?:ing)?)\b",
    r"\b(?:blue card|skilled worker visa|global talent visa|highly skilled migrant|kennismigrant|"
    r"critical skills employment permit|employment pass|o 1 visa)\b",
)
# "Relocation package", "we help you relocate", "relocation to Berlin is supported".
RELOCATION_PATTERNS = _rx(
    r"\brelocation (?:package|packages|support|assistance|bonus|allowance|budget|help|stipend|costs|"
    r"expenses|benefits?|provided|offered|available|paid|covered|reimbursement|services|aid|"
    r"is provided|is offered|is available|is supported|is possible)\b",
    r"\b(?:offer|offers|offering|provide|provides|providing|cover|covers|covering|pay|pays|paid|full|"
    r"generous|comprehensive|including|includes|plus|support|supports|supporting|assist|assists|"
    r"assisting|help|helps|helping) (?:\w+ ){0,2}?(?:relocation|relocating|relocate)\b",
    r"\brelocat\w* (?:to|in) (?:\w+ ){0,2}?(?:is |are )?(?:possible|supported|offered|provided|"
    r"available|welcome|paid|covered)\b",
)
NOT_REMOTE_PATTERNS = _rx(
    r"\b(?:not|no|non) (?:a |an )?(?:fully |100 )?remote\b",
    r"\bremote (?:work |working )?(?:is )?(?:not|isn t) (?:possible|available|offered|an option|supported)\b",
    r"\bnot (?:open to|offering|available as|eligible for) remote\b",
)
# Phrases that make a role remote when they appear in its description (a bare "remote" there
# is too loose: "remote-friendly office", "2 days remote").
REMOTE_STRONG_PATTERNS = _rx(
    r"\b(?:fully|100|100 percent|completely|entirely|totally|permanently) remote\b",
    r"\bremote (?:only|native|first)\b",
    r"\b(?:work|working|work remotely|working remotely) from anywhere\b",
    r"\banywhere in the world\b",
    r"\b(?:this|the) (?:role|position|job|opportunity) is (?:a )?(?:fully |100 |completely )?remote\b",
    r"\b(?:fully )?remote (?:role|position|job|opportunity|contract)\b",
)
_REMOTE_WORD_RE = re.compile(r"\b(?:remote|remotely|wfh|work from home|anywhere)\b")
_REMOTE_OPTION_RE = re.compile(
    r"\b(?:or remote|remote or|remote ok|remote okay|remote possible|remote available|remote options?)\b"
)
_HYBRID_RE = re.compile(r"\bhybrid\b")
_ONSITE_RE = re.compile(r"\b(?:on site|onsite|in office|office based)\b")
_RELOCATION_WORD_RE = re.compile(r"\brelocat\w*")


def _first_match(patterns: list[re.Pattern], text: str) -> Optional[re.Match]:
    for pattern in patterns:
        match = pattern.search(text)
        if match:
            return match
    return None


def evidence_excerpt(original: str, matched: str, width: int = 70) -> str:
    """The sentence around a match, from the original text if it can be found there (the
    match comes from normalized text), e.g. "…we offer visa sponsorship and relocation…"."""
    words = matched.split()
    if not words:
        return ''
    loose = re.compile(r'\W+'.join(re.escape(w) for w in words), re.IGNORECASE)
    source = ' '.join((original or '').split())
    found = loose.search(source)
    if not found:
        source = ' '.join(normalize_for_match(original).split())
        found = loose.search(source)
        if not found:
            return matched
    start, end = max(0, found.start() - width), min(len(source), found.end() + width)
    # Widen to whole words.
    while start > 0 and source[start - 1].isalnum():
        start -= 1
    while end < len(source) and source[end].isalnum():
        end += 1
    return ('…' if start else '') + source[start:end].strip() + ('…' if end < len(source) else '')


def html_to_text(markup: str) -> str:
    """Visible text of an HTML fragment or page (scripts, styles and tags removed). Escaped
    HTML ("&lt;p&gt;…", as some feeds send it) is unescaped first."""
    if re.search(r'&lt;/?[a-zA-Z]', markup or ''):
        markup = html.unescape(markup)
    text = re.sub(r'(?is)<(script|style|noscript|svg|template)\b.*?</\1\s*>', ' ', markup or '')
    text = re.sub(r'(?i)<br\s*/?>|</(?:p|div|li|h[1-6]|tr|ul|ol|section|article)\s*>', '\n', text)
    text = html.unescape(re.sub(r'<[^>]+>', ' ', text))
    return '\n'.join(' '.join(line.split()) for line in text.splitlines() if line.strip())


def job_posting_from_page(page: str) -> Optional[dict]:
    """The schema.org JobPosting a job page embeds for Google for Jobs (JSON-LD), if any."""
    for block in re.findall(r'(?is)<script[^>]*application/ld\+json[^>]*>(.*?)</script>', page or ''):
        try:
            data = json.loads(html.unescape(block.strip()) if block.strip().startswith('&') else block.strip())
        except (ValueError, TypeError):
            continue
        items = data if isinstance(data, list) else (data.get('@graph') or [data]) if isinstance(data, dict) else []
        for item in items:
            if isinstance(item, dict) and 'JobPosting' in str(item.get('@type')):
                return item
    return None


def screen_job(job: dict, you_can_work_in: list[tuple[str, str]]) -> dict:
    """Decide whether one role counts as remote or as a visa-sponsorship role.

    Returns {'ok', 'kind' ('visa' | 'relocation' | 'remote' | ''), 'reason', 'evidence',
    'caveat'}. Visa: the posting (title, location, snippet, full description) mentions visa
    sponsorship / relocation support, or the source flags it (job['visa_flag']), and doesn't
    say it can't sponsor. Remote: the board says so (job['workplace']), or the title/location
    (or Google snippet) says remote without "hybrid", or the description says "fully remote" and
    the like. A remote role that needs an existing right to work (or residence) somewhere you
    can't already work is not sent."""
    title = str(job.get('title') or '')
    snippet = str(job.get('description') or '')
    details = str(job.get('details') or '')
    short_fields = f"{title} \n {job.get('location_text', '')} \n {job.get('location_hint', '')}"
    original = f"{short_fields} \n {snippet} \n {details}"
    # "Remote-friendly" usually means an office with some remote days, not a remote role.
    head = re.sub(r'\bremote friendly\b', ' ', normalize_for_match(f"{short_fields} {snippet}"))
    body = normalize_for_match(f"{snippet} {details}")
    everything = normalize_for_match(original)

    def evidence(match: re.Match) -> str:
        return evidence_excerpt(original, match.group(0))

    no_match = _first_match(VISA_NO_PATTERNS, everything)
    yes_match = _first_match(VISA_YES_PATTERNS, everything)
    relocation_match = _first_match(RELOCATION_PATTERNS, everything) or (
        None if no_match else _RELOCATION_WORD_RE.search(normalize_for_match(title))
    )
    rights_match = None
    for pattern in WORK_RIGHTS_PATTERNS:
        for match in pattern.finditer(everything):
            place = next((g for g in match.groups() if g), '') if match.groups() else ''
            if place and first_matching_phrase(place, you_can_work_in):
                continue
            rights_match = match
            break
        if rights_match:
            break

    flag = str(job.get('visa_flag') or '')
    if no_match:
        visa, visa_evidence = 'no', evidence(no_match)
    elif yes_match or flag:
        visa, visa_evidence = 'visa', (evidence(yes_match) if yes_match else flag)
    elif rights_match:
        visa, visa_evidence = 'no', evidence(rights_match)
    elif relocation_match:
        visa, visa_evidence = 'relocation', evidence(relocation_match)
    else:
        visa, visa_evidence = '', ''

    workplace = str(job.get('workplace') or '')
    if workplace == 'remote':
        remote = True
    elif workplace in ('hybrid', 'onsite'):
        remote = False
    elif _first_match(NOT_REMOTE_PATTERNS, head):
        remote = False
    elif _REMOTE_WORD_RE.search(head):
        remote = not _HYBRID_RE.search(head) or bool(_REMOTE_OPTION_RE.search(head))
    elif _first_match(NOT_REMOTE_PATTERNS, body) or _HYBRID_RE.search(body) or _ONSITE_RE.search(body):
        remote = False
    else:
        remote = bool(_first_match(REMOTE_STRONG_PATTERNS, body))

    if visa in ('visa', 'relocation'):
        return {'ok': True, 'kind': visa, 'reason': visa, 'evidence': visa_evidence, 'caveat': ''}
    if remote and not rights_match:
        caveat = visa_evidence if visa == 'no' else ''
        return {'ok': True, 'kind': 'remote', 'reason': 'remote', 'evidence': '', 'caveat': caveat}
    if remote:
        reason = f'remote, but needs existing work rights ("{visa_evidence}")'
    elif visa == 'no':
        reason = f'not remote, says no sponsorship ("{visa_evidence}")'
    else:
        where = {'hybrid': 'hybrid', 'onsite': 'on-site'}.get(workplace, 'not remote')
        reason = f'{where}, no visa sponsorship mentioned'
    return {'ok': False, 'kind': '', 'reason': reason, 'evidence': visa_evidence, 'caveat': ''}


# ============= POSTING DETAILS (full descriptions for screening) =============
# The bot names itself on requests to the boards added for screening and to job pages.
BOT_HEADERS = {
    'User-Agent': 'job-monitor-bot/1.0',
    'Accept': 'text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8',
}
ROBOTS_AGENT = 'job-monitor-bot'
# Job sites whose pages the bot doesn't read (robots.txt forbids it, or they answer bots with a
# challenge): their roles are judged on the title and Google snippet alone.
SNIPPET_ONLY_HOSTS = (
    'google.com', 'linkedin.com', 'wellfound.com', 'indeed.com', 'glassdoor.com', 'glassdoor.co.uk',
    'bayt.com', 'gulftalent.com', 'naukrigulf.com', 'founditgulf.com', 'dubizzle.com',
    'startup.jobs', 'startupmap.one', 'totaljobs.com', 'cv-library.co.uk', 'myworkdayjobs.com',
)
_GREENHOUSE_JOB_RE = re.compile(r'^/([^/]+)/jobs/(\d+)')
_LEVER_JOB_RE = re.compile(r'^/([^/]+)/([^/?#]+)')
_ASHBY_JOB_RE = re.compile(r'^/([^/]+)/([^/?#]+)')
_SMARTRECRUITERS_JOB_RE = re.compile(r'^/([^/]+)/(\d+)')
_WORKABLE_JOB_RE = re.compile(r'^/([^/]+)/j/([A-Za-z0-9]+)')


def _workplace_key(value: Any) -> str:
    """Board workplace values ("remote", "Hybrid", "on_site", "ON-SITE"…) → remote/hybrid/onsite."""
    key = re.sub(r'[^a-z]', '', str(value or '').lower())
    return {'remote': 'remote', 'hybrid': 'hybrid', 'onsite': 'onsite', 'inoffice': 'onsite'}.get(key, '')


def _lever_details(job: dict) -> str:
    parts = [str(job.get('descriptionPlain') or job.get('descriptionBodyPlain') or '')]
    for item in job.get('lists') or []:
        if isinstance(item, dict):
            parts.append(f"{item.get('text') or ''}\n{html_to_text(str(item.get('content') or ''))}")
    parts.append(str(job.get('additionalPlain') or ''))
    return '\n'.join(p for p in parts if p.strip())


def _recruitee_details(offer: dict) -> str:
    return html_to_text(f"{offer.get('description') or ''}\n{offer.get('requirements') or ''}")


def _recruitee_workplace(offer: dict) -> str:
    return 'remote' if offer.get('remote') else 'hybrid' if offer.get('hybrid') else (
        'onsite' if offer.get('on_site') else '')


class PostingReader:
    """Reads the full posting behind a job link, for screening: through the board's public API
    (Greenhouse, Lever, Ashby, Recruitee, SmartRecruiters, Workable) or, for other sites, the
    page itself when robots.txt allows it (its embedded JobPosting data, else its text).

    read() returns (text, workplace, location, status). status is 'ok', 'unavailable' (the site
    isn't read, or the posting is gone or blocked: judge on what we have) or 'failed' (try again
    next run)."""

    def __init__(self, max_reads: int):
        self.max_reads = max_reads
        self.reads = 0
        self._robots: dict[str, Any] = {}  # origin -> RobotFileParser | True (allow all) | None (unknown)
        self._boards: dict[str, tuple[Any, Optional[int]]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def read(self, url: str) -> tuple[str, str, str, str]:
        parts = urlsplit(url or '')
        host = parts.netloc.lower()
        if not host or any(_host_is(host, h) for h in SNIPPET_ONLY_HOSTS):
            return '', '', '', 'unavailable'
        if self.reads >= self.max_reads:
            return '', '', '', 'failed'
        self.reads += 1
        try:
            if _host_is(host, 'greenhouse.io'):
                return await self._greenhouse(parts.path)
            if _host_is(host, 'lever.co') and host.startswith('jobs.'):
                return await self._lever(host, parts.path)
            if host == 'jobs.ashbyhq.com':
                return await self._ashby(parts.path)
            if _host_is(host, 'recruitee.com') and host.count('.') == 2:
                return await self._recruitee(host, parts.path)
            if host == 'jobs.smartrecruiters.com':
                return await self._smartrecruiters(parts.path)
            if host == 'apply.workable.com':
                return await self._workable(parts.path)
            return await self._page(url)
        except Exception as e:  # an odd response must not stop the run
            logger.warning(f"Screening: couldn't read {redact_url(url)}: {e}")
            return '', '', '', 'failed'

    @staticmethod
    def _gone(status: Optional[int]) -> str:
        return 'unavailable' if status in (401, 403, 404, 410) else 'failed'

    async def _api(self, url: str, params: Optional[dict] = None) -> tuple[Any, Optional[int]]:
        error_state: dict[str, Any] = {}
        data = await http_client.get_json(
            url, params=params, headers=BOT_HEADERS, max_retries_override=2,
            fail_fast_on_rate_limit=True, error_state=error_state,
        )
        return data, error_state.get('status')

    async def _board(self, key: str, url: str, params: Optional[dict] = None) -> tuple[Any, Optional[int]]:
        """A whole board listing, fetched once per run however many of its jobs are read."""
        async with self._locks.setdefault(key, asyncio.Lock()):
            if key not in self._boards:
                self._boards[key] = await self._api(url, params)
        return self._boards[key]

    async def _greenhouse(self, path: str) -> tuple[str, str, str, str]:
        match = _GREENHOUSE_JOB_RE.match(path)
        if not match:
            return '', '', '', 'unavailable'
        data, status = await self._api(
            f"https://boards-api.greenhouse.io/v1/boards/{match.group(1)}/jobs/{match.group(2)}")
        if not isinstance(data, dict):
            return '', '', '', self._gone(status)
        # Custom fields sometimes answer the question directly ("Visa sponsorship: Yes").
        meta = '\n'.join(
            f"{item.get('name')}: {item.get('value')}" for item in data.get('metadata') or []
            if isinstance(item, dict) and item.get('value') not in (None, '', [])
        )
        text = html_to_text(str(data.get('content') or ''))
        return '\n'.join(p for p in (meta, text) if p), '', '', 'ok'

    async def _lever(self, host: str, path: str) -> tuple[str, str, str, str]:
        match = _LEVER_JOB_RE.match(path)
        if not match:
            return '', '', '', 'unavailable'
        api = 'api.eu.lever.co' if host == 'jobs.eu.lever.co' else 'api.lever.co'
        data, status = await self._api(f"https://{api}/v0/postings/{match.group(1)}/{match.group(2)}")
        if not isinstance(data, dict):
            return '', '', '', self._gone(status)
        place = str((data.get('categories') or {}).get('location') or '')
        return _lever_details(data), _workplace_key(data.get('workplaceType')), place, 'ok'

    async def _ashby(self, path: str) -> tuple[str, str, str, str]:
        match = _ASHBY_JOB_RE.match(path)
        if not match:
            return '', '', '', 'unavailable'
        slug, job_id = match.group(1), match.group(2).lower()
        data, status = await self._board(f"ashby:{slug}", f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
        if not isinstance(data, dict):
            return '', '', '', self._gone(status)
        for job in data.get('jobs') or []:
            if isinstance(job, dict) and (str(job.get('id') or '').lower() == job_id
                                          or job_id in str(job.get('jobUrl') or '').lower()):
                workplace = _workplace_key(job.get('workplaceType')) or ('remote' if job.get('isRemote') else '')
                return str(job.get('descriptionPlain') or ''), workplace, str(job.get('location') or ''), 'ok'
        return '', '', '', 'unavailable'  # no longer listed

    async def _recruitee(self, host: str, path: str) -> tuple[str, str, str, str]:
        slug = host.split('.')[0]
        data, status = await self._board(f"recruitee:{slug}", f"https://{slug}.recruitee.com/api/offers/")
        if not isinstance(data, dict):
            return '', '', '', self._gone(status)
        for offer in data.get('offers') or []:
            if isinstance(offer, dict) and (
                urlsplit(str(offer.get('careers_url') or '')).path.rstrip('/') == path.rstrip('/')
            ):
                return _recruitee_details(offer), _recruitee_workplace(offer), str(offer.get('location') or ''), 'ok'
        return '', '', '', 'unavailable'

    async def _smartrecruiters(self, path: str) -> tuple[str, str, str, str]:
        match = _SMARTRECRUITERS_JOB_RE.match(path)
        if not match:
            return '', '', '', 'unavailable'
        data, status = await self._api(
            f"https://api.smartrecruiters.com/v1/companies/{match.group(1)}/postings/{match.group(2)}")
        if not isinstance(data, dict):
            return '', '', '', self._gone(status)
        sections = (data.get('jobAd') or {}).get('sections') or {}
        text = '\n'.join(
            html_to_text(str(section.get('text') or '')) for section in sections.values() if isinstance(section, dict)
        )
        custom = '\n'.join(
            f"{field.get('fieldLabel')}: {field.get('valueLabel')}" for field in data.get('customField') or []
            if isinstance(field, dict)
        )
        location = data.get('location') or {}
        workplace = 'remote' if location.get('remote') else 'hybrid' if location.get('hybrid') else ''
        return '\n'.join(p for p in (custom, text) if p), workplace, str(location.get('fullLocation') or ''), 'ok'

    async def _workable(self, path: str) -> tuple[str, str, str, str]:
        match = _WORKABLE_JOB_RE.match(path)
        if not match:
            return '', '', '', 'unavailable'
        data, status = await self._api(
            f"https://apply.workable.com/api/v2/accounts/{match.group(1)}/jobs/{match.group(2)}")
        if not isinstance(data, dict):
            return '', '', '', self._gone(status)
        text = '\n'.join(html_to_text(str(data.get(k) or '')) for k in ('description', 'requirements', 'benefits'))
        location = data.get('location') or {}
        place = ', '.join(str(location.get(k)) for k in ('city', 'country') if location.get(k))
        workplace = 'remote' if data.get('remote') else _workplace_key(data.get('workplace'))
        return text, workplace, place, 'ok'

    async def _robots_allow(self, url: str) -> Optional[bool]:
        """robots.txt verdict for our user agent: True/False, or None if robots.txt couldn't be
        read this run (then the page isn't fetched)."""
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        async with self._locks.setdefault(f"robots:{origin}", asyncio.Lock()):
            if origin not in self._robots:
                error_state: dict[str, Any] = {}
                text = await http_client.get_text(
                    f"{origin}/robots.txt", headers=BOT_HEADERS, max_retries_override=1, error_state=error_state,
                )
                status = error_state.get('status')
                if text is not None:
                    rules = urllib.robotparser.RobotFileParser()
                    rules.parse(text.splitlines())
                    self._robots[origin] = rules
                elif status == 200 or (status and 400 <= status < 500 and status != 429):
                    self._robots[origin] = True  # empty or no robots.txt: everything is allowed
                else:
                    self._robots[origin] = None
        rules = self._robots[origin]
        if rules is None or rules is True:
            return rules
        return rules.can_fetch(ROBOTS_AGENT, url)

    async def _page(self, url: str) -> tuple[str, str, str, str]:
        allowed = await self._robots_allow(url)
        if allowed is None:
            return '', '', '', 'failed'
        if not allowed:
            return '', '', '', 'unavailable'
        error_state: dict[str, Any] = {}
        page = await http_client.get_text(url, headers=BOT_HEADERS, max_retries_override=1, error_state=error_state)
        if not page:
            return '', '', '', self._gone(error_state.get('status'))
        posting = job_posting_from_page(page)
        if posting:
            workplace = 'remote' if 'TELECOMMUTE' in str(posting.get('jobLocationType') or '').upper() else ''
            places = posting.get('applicantLocationRequirements') or []
            places = places if isinstance(places, list) else [places]
            names = ', '.join(str(p.get('name')) for p in places if isinstance(p, dict) and p.get('name'))
            return html_to_text(str(posting.get('description') or '')), workplace, names, 'ok'
        main = re.search(r'(?is)<main\b.*?</main>', page) or re.search(r'(?is)<article\b.*?</article>', page)
        text = html_to_text(main.group(0) if main else page)[:30000]
        return text, '', '', ('ok' if text else 'unavailable')


# ============= MORE SOURCES: REMOTE BOARDS, ARBEITNOW, HACKER NEWS =============
HIMALAYAS_SEARCH_URL = 'https://himalayas.app/jobs/api/search'
WWR_FEED_URL = 'https://weworkremotely.com/remote-jobs.rss'
REMOTEOK_API_URL = 'https://remoteok.com/api'
ARBEITNOW_API_URLS = {
    'eu': 'https://www.arbeitnow.com/api/job-board-api',
    'uk': 'https://www.arbeitnow.co.uk/api/job-board-api',
}
HN_SEARCH_BY_DATE_URL = 'https://hn.algolia.com/api/v1/search_by_date'


def _rss_items(xml_text: str) -> list[dict[str, str]]:
    """The <item>s of an RSS feed as {tag: text} (namespaced tags dropped)."""
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError:
        return []
    return [
        {child.tag: (child.text or '') for child in item if '}' not in child.tag}
        for item in root.iter('item')
    ]


def _parse_rss_date(value: str) -> Optional[float]:
    try:
        return parsedate_to_datetime(value).timestamp()
    except (TypeError, ValueError, IndexError):
        return None


def hn_post_header(comment_html: str) -> str:
    """First line of a "Who is hiring?" post: "Acme | Senior iOS Engineer | Remote (EU) | VISA"."""
    first = re.split(r'(?i)<p>|\n', comment_html or '', maxsplit=1)[0]
    return ' '.join(html.unescape(re.sub(r'<[^>]+>', ' ', first)).split())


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
        # Jobs that were checked and turned out not remote / no visa sponsorship, so their
        # postings aren't read again every run: {url id: ts}.
        self.screened: dict[str, float] = {}
        self.seen_jobs = self.load_seen_jobs()
        # URL ids and company+title keys already handled in this run.
        self.pending_job_ids: set[str] = set()
        # "remote_or_visa": only remote roles and roles whose posting mentions visa sponsorship
        # or relocation support are sent (see screen_job). "off": everything that passes the
        # other filters is sent.
        self.location_filter_mode = str(
            LOCATION_FILTER_CONFIG.get('location_filter_mode', 'remote_or_visa')
        ).strip().lower()
        if self.location_filter_mode == 'strict_remote_with_exception':  # the older name
            self.location_filter_mode = 'remote_or_visa'
        # Places you can already work: a posting that needs the right to work (or residence)
        # there is not rejected for it.
        self.you_can_work_in = compile_phrases(
            coerce_string_list(LOCATION_FILTER_CONFIG.get('you_can_work_in'), [])
        )
        # Full postings read per run for screening (board APIs and job pages); the rest wait
        # for the next run.
        self.max_postings_read = max(0, int(LOCATION_FILTER_CONFIG.get('max_postings_read_per_run', 60)))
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
            'jobs_not_remote_or_visa': 0,
            'jobs_screened_before': 0,
            'jobs_sent_visa': 0,
            'jobs_sent_remote': 0,
            'postings_read': 0,
            'postings_unreadable': 0,
            'jobs_excluded_location': 0,
            'jobs_excluded_country': 0,
            'jobs_duplicate_across_sources': 0,
            'jobs_ignored_company': 0,
            'startupjobs_requests': 0,
            'startupjobs_terms_cut_off': 0,
            'google_skipped_schedule': False,
            'google_queries_saturated': 0,
            'google_listing_pages': 0,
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
            'startupmap_last_error': '',
            'remote_boards_jobs': 0,
            'arbeitnow_jobs': 0,
            'hn_posts': 0,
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
                    self.screened = self._parse_seen_dict(payload.get('screened'), now)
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
                    'screened': self.screened,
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
        # A posting edited to add visa sponsorship is picked up after this long.
        self.screened = self._prune(self.screened, SCREENED_TTL_DAYS)

    def generate_job_id(self, url: str) -> str:
        # Dedup on the normalized URL alone — it uniquely identifies a posting and is
        # immune to Google title/snippet drift and trailing-slash/host-case variants.
        return hashlib.md5(normalize_job_url(url).encode()).hexdigest()

    def is_new_job(self, job_id: str) -> bool:
        return job_id not in self.seen_jobs and job_id not in self.pending_job_ids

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
        """Short "Remote · Berlin, Germany" label for the Telegram message, from the board's
        workplace field or the title/location/snippet. Best effort; open the link to confirm."""
        place = str(job.get('location_text') or '').strip()
        workplace = str(job.get('workplace') or '')
        if not workplace:
            head = normalize_for_match(f"{job.get('title', '')} {place} {job.get('description', '')}")
            head = head.replace(' remote friendly ', ' ')
            if _first_match(NOT_REMOTE_PATTERNS, head) is None and _REMOTE_WORD_RE.search(head):
                workplace = 'hybrid' if _HYBRID_RE.search(head) and not _REMOTE_OPTION_RE.search(head) else 'remote'
            elif _HYBRID_RE.search(head):
                workplace = 'hybrid'
            elif _ONSITE_RE.search(head):
                workplace = 'onsite'
        label = {'remote': 'Remote', 'hybrid': 'Hybrid', 'onsite': 'On-site'}.get(workplace, '')
        if place and normalize_for_match(place).strip() != label.lower():
            label = f"{label} · {place}" if label else place
        return label or "Location unclear"

    def log_operational_metrics(self):
        logger.info("Operational Metrics:\n" + "\n".join(
            f"  {key}={value if value not in ('', None) else 'none'}" for key, value in self.metrics.items()
        ))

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
        if JOB_BOARDS_CONFIG.get('enabled', False) and board_key_from_url(job_url):
            # A Greenhouse/Lever/Ashby/Recruitee job: its company is now on the watchlist, and
            # the board check later in this run reads the job with its full details.
            return
        if LISTING_PAGE_TITLE_RE.search(raw_title):
            self.metrics['google_listing_pages'] += 1
            self.queue_job_id(self.generate_job_id(job_url))
            logger.info(f"{site_name}: Skipped (a job search page, not a posting): {raw_title[:100]}")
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
        """Apply the cheap filters to one job: URL dedup, ignore_companies, the country and
        phrase exclude lists, the title filter, and roles already sent from another source.
        Jobs that pass are appended to `jobs` as candidates; screen_candidates() then decides
        (remote / visa sponsorship) which are sent. Mutates `jobs` and metrics in place."""
        title = job['title']
        # Polled board jobs can link to a company careers page; dedup on the board URL.
        job_id = self.generate_job_id(job.get('dedup_url') or job['url'])

        if not self.is_new_job(job_id):
            return
        if self.location_filter_mode == 'remote_or_visa' and job_id in self.screened:
            # Checked on an earlier run: not remote and no visa sponsorship.
            self.metrics['jobs_screened_before'] += 1
            self.queue_job_id(job_id)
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
        if title_key and title_key in self.seen_titles:
            self.metrics['jobs_duplicate_across_sources'] += 1
            self.queue_job_id(job_id)
            logger.info(
                f"{site_name}: Skipped (same role already sent from another source): "
                f"{title[:80]} @ {job.get('company', '')[:40]}"
            )
            return

        job['id'] = job_id
        job['title_key'] = title_key
        logger.info(f"{site_name}: Candidate: {title[:100]} @ {job.get('company', '')[:40]} {job['url']}")
        jobs.append(job)
        self.queue_job_id(job_id)

    # ============= SCREENING: REMOTE OR VISA SPONSORSHIP =============
    async def screen_candidates(self, candidates: list[dict]) -> list[dict]:
        """Decide which candidates are sent. With location_filter_mode "remote_or_visa", read
        each candidate's full posting where the source didn't include it (board API or the job
        page, see PostingReader), keep the remote roles and the ones that mention visa
        sponsorship or relocation support (screen_job), and remember the rejected ones so they
        aren't read again. Then drop repeats of the same role from other sources and put visa
        roles first."""
        site_name = "Screening"
        accepted: list[dict] = []
        if self.location_filter_mode != 'remote_or_visa':
            accepted = list(candidates)
        else:
            reader = PostingReader(self.max_postings_read)
            semaphore = asyncio.Semaphore(6)

            async def screen(job: dict) -> tuple[dict, dict, str]:
                status = 'ok'
                if 'details' not in job:
                    async with semaphore:
                        text, workplace, place, status = await reader.read(job.get('dedup_url') or job['url'])
                    if status == 'ok':
                        job['details'] = text
                        self.metrics['postings_read'] += 1
                        if workplace and not job.get('workplace'):
                            job['workplace'] = workplace
                        if place and normalize_for_match(place) not in normalize_for_match(job.get('location_text', '')):
                            job['location_text'] = f"{job.get('location_text', '')} {place}".strip()
                    else:
                        self.metrics['postings_unreadable'] += 1
                return job, screen_job(job, self.you_can_work_in), status

            for job, verdict, status in await asyncio.gather(*(screen(job) for job in candidates)):
                # The posting's own location (now known) still goes through the region rules.
                excluded_term = None if job.get('location_is_structured') else self.matched_exclude_term(
                    {'title': job['title'], 'location_text': job.get('location_text', '')})
                if verdict['ok'] and not excluded_term:
                    job['screen'] = verdict
                    accepted.append(job)
                    continue
                if excluded_term:
                    self.metrics['jobs_excluded_location'] += 1
                    reason = f"matched '{excluded_term}'"
                else:
                    self.metrics['jobs_not_remote_or_visa'] += 1
                    reason = verdict['reason'] + ('' if status == 'ok' else ' (full posting not readable)')
                if status != 'failed':  # unreadable this time: try again next run
                    self.screened[job['id']] = time.time()
                logger.info(
                    f"{site_name}: Not sent ({reason}): {job['title'][:80]} @ "
                    f"{job.get('company', '')[:40]} {job['url']}"
                )

        jobs: list[dict] = []
        keys_this_run: set[str] = set()
        for job in accepted:
            title_key = job.get('title_key')
            if title_key and title_key in keys_this_run:
                self.metrics['jobs_duplicate_across_sources'] += 1
                logger.info(f"{site_name}: Skipped (same role from another source): {job['title'][:80]}")
                continue
            if title_key:
                keys_this_run.add(title_key)
                self.queue_job_id(title_key)
            job['location_hint'] = job.get('location_hint') or self.location_hint(job)
            kind = (job.get('screen') or {}).get('kind', '')
            if kind in ('visa', 'relocation'):
                self.metrics['jobs_sent_visa'] += 1
            elif kind == 'remote':
                self.metrics['jobs_sent_remote'] += 1
            logger.info(
                f"{site_name}: Accepted ({kind or 'filter off'}): {job['title'][:100]} @ "
                f"{job.get('company', '')[:40]} [{job['location_hint']}] {job['url']}"
            )
            jobs.append(job)
        # Visa / relocation roles first, then remote; otherwise in source order.
        jobs.sort(key=lambda j: 0 if (j.get('screen') or {}).get('kind') in ('visa', 'relocation') else 1)
        return jobs

    # ============= SERPER.DEV (GOOGLE RESULTS VIA SINGLE API KEY) =============
    @staticmethod
    def _build_serper_queries(
        keywords: list[str],
        sites: list[dict],
        negative_terms: list[str],
        only_domains: Optional[set[str]] = None,
        group_keywords: Optional[dict] = None,
    ) -> list[str]:
        """One combined (site:a OR site:b …) query per keyword per site group. Sites carry an
        optional `group` (default 1); groups keep each query under Google's ~32-word limit. A
        group listed in `group_keywords` uses its own keywords instead."""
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
        overrides: dict[int, list[str]] = {}
        for key, value in (group_keywords or {}).items():
            try:
                overrides[int(key)] = [str(k) for k in (value if isinstance(value, list) else [value]) if str(k).strip()]
            except (TypeError, ValueError):
                continue
        queries = []
        pairs = [(keyword, group) for keyword in keywords for group in sorted(by_group) if group not in overrides]
        pairs += [(keyword, group) for group in sorted(by_group) if group in overrides for keyword in overrides[group]]
        for keyword, group in pairs:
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
            queries = self._build_serper_queries(
                keywords, sites, negative_terms, group_keywords=search_config.get('group_keywords'))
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
                        board = next((name for dom, name in domain_to_name.items()
                                      if _host_is(netloc, dom.split('/')[0])), 'Search')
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
            # Read for screening only (it's never shown, so the API's attribution rule for
            # displaying it doesn't come into play).
            'details': html_to_text(str(item.get('description_html') or '')),
            'workplace': _workplace_key(workplace),
        }, site_name, jobs)

    # ============= STARTUPMAP (startupmap.one, no key) =============
    async def scrape_startupmap(self) -> list[dict]:
        """New mobile roles at European startups from StartupMap, which collects them daily
        from the companies' own career pages. No key needed.

        Reads only its sitemaps, which robots.txt allows: the job sitemap gives every live
        job's link and posting date, and each link spells the role title and the company
        (".../job/senior-ios-engineer-plum-34nrjb6ezu"); the startup links in the main sitemap
        give the company names, to split the two. The job pages themselves aren't read: from
        GitHub's servers they sit behind a Cloudflare challenge. So alerts show the title and
        company from the link (without punctuation) and link to the StartupMap page, which
        has the location, salary and the company's own apply link.
        """
        jobs: list[dict] = []
        site_name = "StartupMap"
        cfg = STARTUPMAP_CONFIG
        if not cfg.get('enabled', False):
            return jobs
        max_age_days = max(1, int(cfg.get('max_job_age_days', 7)))

        error_state: dict[str, Any] = {}
        xml_text = await http_client.get_text(
            STARTUPMAP_JOBS_SITEMAP_URL, headers=STARTUPMAP_HEADERS,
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

        # lastmod is the job's posting date.
        since = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).strftime('%Y-%m-%d')
        candidates = []
        for url, lastmod in entries:
            if not lastmod or lastmod < since:
                continue
            words = startupmap_slug_words(url)
            if words and self.title_passes_filter(words):
                candidates.append((url, words))
        self.metrics['startupmap_candidates'] = len(candidates)

        company_names: set[str] = set()
        if candidates:
            startups_xml = await http_client.get_text(
                STARTUPMAP_SITEMAP_URL, headers=STARTUPMAP_HEADERS, max_retries_override=2,
            )
            company_names = startupmap_company_names([u for u, _ in parse_sitemap(startups_xml or '')])
            if not company_names:
                logger.warning(f"{site_name}: Couldn't read the startup list; companies stay in the titles")

        for url, words in candidates:
            title_words, company_words = split_startupmap_words(words, company_names)
            self._consider_job({
                'title': prettify_slug_words(title_words),
                'company': prettify_slug_words(company_words),
                'url': url,
                'source': 'StartupMap',
                'description': '',
                # A city or "us remote" in the link still hits the exclude phrases.
                'url_text': words,
            }, site_name, jobs)

        health_tracker.record_success(site_name, len(jobs))
        logger.info(
            f"{site_name}: Found {len(jobs)} new jobs ({len(candidates)} mobile roles posted in the "
            f"last {max_age_days} days among {len(entries)} jobs)"
        )
        return jobs

    # ============= REMOTE BOARDS (Himalayas, We Work Remotely, Remote OK; no keys) =============
    def _consider_remote_board_job(
        self, site_name: str, job: dict, regions: list[str], posted_at: Optional[float],
        max_age_seconds: float, jobs: list[dict],
    ):
        """One job from a remote-only board. `regions` are where it can be done from
        ("USA Only", "United Kingdom"…): it's dropped when every one of them is excluded by the
        region rules ("Remote USA Only" matches "usa only"), and kept if any is allowed."""
        title = job.get('title', '')
        if not title or not job.get('url'):
            return
        if posted_at and time.time() - posted_at > max_age_seconds:
            return
        if not self.title_passes_filter(title):
            return  # quietly: most of these boards' jobs aren't mobile roles
        if not self.is_new_job(self.generate_job_id(job['url'])):
            return
        regions = [' '.join(str(r).split()) for r in regions if str(r or '').strip()]
        allowed = [r for r in regions if not self.matched_exclude_term({'title': f"Remote {r}"})]
        if regions and not allowed:
            self.metrics['jobs_excluded_location'] += 1
            self.queue_job_id(self.generate_job_id(job['url']))
            logger.info(f"{site_name}: Excluded (remote only in {', '.join(regions)[:80]}): {title[:100]}")
            return
        place = ', '.join(regions)
        if len(place) > 60:
            place = place[:57].rsplit(',', 1)[0] + ', …'
        job.update({
            'description': '',
            'workplace': 'remote',
            'location_text': ', '.join(allowed),
            'location_hint': f"Remote · {place}" if place else 'Remote',
        })
        self._consider_job(job, site_name, jobs)

    async def scrape_remote_boards(self) -> list[dict]:
        """Remote-only job boards with free public feeds: Himalayas (search API), We Work
        Remotely (RSS) and Remote OK (JSON API). Every job there is remote, so screening keeps
        it unless the posting needs existing work rights; the region rules still apply to
        where it can be done from. Alerts link to the board's own page and name the board, as
        their terms ask."""
        jobs: list[dict] = []
        cfg = REMOTE_BOARDS_CONFIG
        if not cfg.get('enabled', False):
            return jobs
        max_age = max(1.0, float(cfg.get('max_job_age_days', 7))) * 86400
        period_names = {'annual': 'year', 'yearly': 'year', 'monthly': 'month', 'weekly': 'week', 'hourly': 'hour'}

        def positive(value: Any) -> Any:
            try:
                return value if float(value) > 0 else None
            except (TypeError, ValueError):
                return None

        terms = [str(t).strip() for t in (cfg.get('himalayas_search_terms') or []) if str(t).strip()]
        if terms:
            site_name, found_before, failed = "Himalayas", len(jobs), ''
            for term in terms:
                error_state: dict[str, Any] = {}
                data = await http_client.get_json(
                    HIMALAYAS_SEARCH_URL, params={'q': term, 'sort': 'recent'}, headers=BOT_HEADERS,
                    max_retries_override=2, fail_fast_on_rate_limit=True, error_state=error_state,
                )
                if not isinstance(data, dict):
                    failed = f"HTTP {error_state.get('status')}: {error_state.get('last_error') or 'no data'}"
                    break
                for item in data.get('jobs') or []:
                    if not isinstance(item, dict):
                        continue
                    self.metrics['remote_boards_jobs'] += 1
                    restrictions = item.get('locationRestrictions') or []
                    self._consider_remote_board_job(site_name, {
                        'title': ' '.join(str(item.get('title') or '').split()),
                        'company': str(item.get('companyName') or ''),
                        'url': normalize_job_url(str(item.get('guid') or '')),
                        'source': 'Himalayas',
                        'details': html_to_text(str(item.get('description') or '')),
                        'salary': _format_salary(
                            positive(item.get('minSalary')), positive(item.get('maxSalary')), item.get('currency'),
                            period_names.get(str(item.get('salaryPeriod') or '').lower(), ''),
                        ),
                    }, restrictions if isinstance(restrictions, list) else [], parse_posted_at(item.get('pubDate')),
                        max_age, jobs)
                await asyncio.sleep(1.0)
            self._record_source(site_name, len(jobs) - found_before, failed)

        if cfg.get('we_work_remotely', True):
            site_name, found_before = "WeWorkRemotely", len(jobs)
            error_state = {}
            feed = await http_client.get_text(WWR_FEED_URL, headers=BOT_HEADERS, max_retries_override=2,
                                              error_state=error_state)
            items = _rss_items(feed) if feed else []
            for item in items:
                self.metrics['remote_boards_jobs'] += 1
                company, _, role = str(item.get('title') or '').partition(': ')
                if not role:
                    company, role = '', company
                self._consider_remote_board_job(site_name, {
                    'title': ' '.join(role.split()),
                    'company': company.strip(),
                    'url': normalize_job_url(str(item.get('link') or item.get('guid') or '')),
                    'source': 'We Work Remotely',
                    'details': html_to_text(str(item.get('description') or '')),
                }, [item.get('region', '')], _parse_rss_date(str(item.get('pubDate') or '')), max_age, jobs)
            self._record_source(site_name, len(jobs) - found_before, '' if items else (
                f"feed HTTP {error_state.get('status')}" if not feed else "feed has no jobs (format changed?)"))

        if cfg.get('remote_ok', True):
            site_name, found_before = "RemoteOK", len(jobs)
            error_state = {}
            data = await http_client.get_json(REMOTEOK_API_URL, headers=BOT_HEADERS, max_retries_override=2,
                                              fail_fast_on_rate_limit=True, error_state=error_state)
            listings = [j for j in data[1:] if isinstance(j, dict)] if isinstance(data, list) else []
            for item in listings:
                self.metrics['remote_boards_jobs'] += 1
                self._consider_remote_board_job(site_name, {
                    'title': ' '.join(str(item.get('position') or '').split()),
                    'company': str(item.get('company') or ''),
                    'url': normalize_job_url(str(item.get('url') or '')),
                    'source': 'Remote OK',
                    'details': html_to_text(str(item.get('description') or '')),
                    'salary': _format_salary(positive(item.get('salary_min')), positive(item.get('salary_max')),
                                             'USD', 'year'),
                }, [item.get('location', '')], parse_posted_at(item.get('epoch') or item.get('date')), max_age, jobs)
            self._record_source(site_name, len(jobs) - found_before, '' if listings else (
                f"HTTP {error_state.get('status')}: {error_state.get('last_error') or 'no data'}"))
        return jobs

    def _record_source(self, site_name: str, found: int, error: str):
        if error:
            health_tracker.record_failure(site_name, error)
            logger.warning(f"{site_name}: {error}")
        else:
            health_tracker.record_success(site_name, found)
            logger.info(f"{site_name}: Found {found} new candidate jobs")

    # ============= ARBEITNOW (Europe + UK, no key) =============
    async def scrape_arbeitnow(self) -> list[dict]:
        """Jobs in Europe and the UK from Arbeitnow's free API, which collects them from
        companies' own job boards. For each region it reads the "visa sponsorship" list first
        (those jobs count as visa roles: Arbeitnow lists them as offering it), then the full
        list (for remote roles and postings that mention visa support themselves), newest
        first, back to just before the last run."""
        jobs: list[dict] = []
        cfg = ARBEITNOW_CONFIG
        if not cfg.get('enabled', False):
            return jobs
        regions = [r for r in coerce_string_list(cfg.get('regions'), ['eu', 'uk']) if r in ARBEITNOW_API_URLS]
        max_pages = max(1, int(cfg.get('max_pages_per_list', 3)))
        now = time.time()
        oldest_wanted = now - max(1.0, float(cfg.get('lookback_days', 2))) * 86400
        since = max(oldest_wanted, float(self.state.get('arbeitnow_last_ok') or 0) - 2 * 3600)

        all_ok = True
        for region in regions:
            site_name = 'Arbeitnow' + ('' if region == 'eu' else f" {region.upper()}")
            found_before, error = len(jobs), ''
            for visa_list in (True, False):
                for page in range(1, max_pages + 1):
                    params: dict[str, Any] = {'page': page}
                    if visa_list:
                        params['visa_sponsorship'] = 'true'
                    error_state: dict[str, Any] = {}
                    data = await http_client.get_json(
                        ARBEITNOW_API_URLS[region], params=params, headers=BOT_HEADERS,
                        max_retries_override=2, fail_fast_on_rate_limit=True, error_state=error_state,
                    )
                    if not isinstance(data, dict):
                        error = f"HTTP {error_state.get('status')}: {error_state.get('last_error') or 'no data'}"
                        break
                    items = [i for i in data.get('data') or [] if isinstance(i, dict)]
                    self.metrics['arbeitnow_jobs'] += len(items)
                    for item in items:
                        created = parse_posted_at(item.get('created_at'))
                        title = ' '.join(str(item.get('title') or '').split())
                        if (created and created < oldest_wanted) or not self.title_passes_filter(title):
                            continue
                        remote = bool(item.get('remote'))
                        place = ' '.join(str(item.get('location') or '').split())
                        self._consider_job({
                            'title': title,
                            'company': str(item.get('company_name') or ''),
                            'url': normalize_job_url(str(item.get('url') or '')),
                            'source': site_name,
                            'description': '',
                            'details': html_to_text(str(item.get('description') or '')),
                            'workplace': 'remote' if remote else '',
                            'visa_flag': 'Arbeitnow lists it under visa sponsorship' if visa_list else '',
                            'location_text': place,
                            'location_hint': ' · '.join(p for p in ('Remote' if remote else '', place) if p),
                        }, site_name, jobs)
                    times = [t for t in (parse_posted_at(i.get('created_at')) for i in items) if t]
                    if not items or (times and min(times) < since) or not (data.get('links') or {}).get('next'):
                        break
                    await asyncio.sleep(1.0)
                if error:
                    break
            all_ok = all_ok and not error
            self._record_source(site_name, len(jobs) - found_before, error)
        if all_ok and regions:
            self.state['arbeitnow_last_ok'] = now
        return jobs

    # ============= HACKER NEWS "WHO IS HIRING?" (no key) =============
    async def scrape_hn_hiring(self) -> list[dict]:
        """Job posts in Hacker News' monthly "Ask HN: Who is hiring?" threads, written by the
        companies themselves and usually tagged REMOTE / ONSITE / VISA in their first line.
        Read through HN's free search API (Algolia): the posts made since just before the last
        run in this month's and last month's threads. The first line is the job title for the
        title filter; a VISA tag there counts as visa sponsorship."""
        jobs: list[dict] = []
        site_name = "HNWhoIsHiring"
        cfg = HN_CONFIG
        if not cfg.get('enabled', False):
            return jobs
        now = time.time()
        since = int(max(now - max(1.0, float(cfg.get('lookback_days', 3))) * 86400,
                        float(self.state.get('hn_last_ok') or 0) - 2 * 3600))
        error_state: dict[str, Any] = {}
        data = await http_client.get_json(
            HN_SEARCH_BY_DATE_URL, params={'tags': 'story,author_whoishiring', 'hitsPerPage': 6},
            headers=BOT_HEADERS, max_retries_override=2, error_state=error_state,
        )
        if not isinstance(data, dict):
            self._record_source(site_name, 0, f"HTTP {error_state.get('status')}: {error_state.get('last_error') or 'no data'}")
            return jobs
        threads = [
            hit for hit in data.get('hits') or []
            if isinstance(hit, dict) and 'who is hiring' in str(hit.get('title') or '').lower()
            and now - float(hit.get('created_at_i') or 0) < 45 * 86400
        ]
        error = ''
        for thread in threads:
            thread_id = str(thread.get('objectID') or '')
            for page in range(3):
                error_state = {}
                result = await http_client.get_json(
                    HN_SEARCH_BY_DATE_URL,
                    params={'tags': f'comment,story_{thread_id}', 'numericFilters': f'created_at_i>{since}',
                            'hitsPerPage': 500, 'page': page},
                    headers=BOT_HEADERS, max_retries_override=2, error_state=error_state,
                )
                if not isinstance(result, dict):
                    error = f"HTTP {error_state.get('status')}: {error_state.get('last_error') or 'no data'}"
                    break
                for hit in result.get('hits') or []:
                    if not isinstance(hit, dict) or str(hit.get('parent_id')) != thread_id:
                        continue  # replies to posts, not job posts
                    self.metrics['hn_posts'] += 1
                    self._handle_hn_post(hit, site_name, jobs)
                if page + 1 >= int(result.get('nbPages') or 1):
                    break
            if error:
                break
        if not error:
            self.state['hn_last_ok'] = now
        self._record_source(site_name, len(jobs), error)
        return jobs

    def _handle_hn_post(self, hit: dict, site_name: str, jobs: list[dict]):
        header = hn_post_header(str(hit.get('comment_text') or ''))
        # Links in the first line are noise in a title: "Acme ( https://acme.com ) | iOS | REMOTE".
        header = re.sub(r'\(\s*\)', '', re.sub(r'https?://\S+', '', header))
        header = ' '.join(header.split()).strip(' |')
        if not header or not self.title_passes_filter(header):
            return
        flat = normalize_for_match(header)
        tagged_visa = bool(re.search(r'\bvisas?\b', flat)) and not re.search(
            r'\b(?:no|not|without) (?:\w+ )?visas?\b|\bvisas? (?:no|not|none)\b', flat)
        self._consider_job({
            'title': header[:160],
            'company': header.split('|')[0].strip()[:60],
            'url': f"https://news.ycombinator.com/item?id={hit.get('objectID')}",
            'source': 'HN Who is hiring',
            'description': '',
            'details': html_to_text(str(hit.get('comment_text') or '')),
            'visa_flag': 'the post is tagged VISA' if tagged_visa else '',
            'location_text': '',
        }, site_name, jobs)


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

        kinds = [(job.get('screen') or {}).get('kind', '') for job in jobs]
        visa_count = sum(k in ('visa', 'relocation') for k in kinds)
        remote_count = kinds.count('remote')
        header = f"🔔 <b>{len(jobs)} New Job(s) Found!</b>\n"
        if visa_count or remote_count:
            header += f"🛂 {visa_count} visa/relocation · 🏠 {remote_count} remote\n"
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
            screen = job.get('screen') or {}
            kind = screen.get('kind', '')
            badge = {'visa': '🛂 ', 'relocation': '✈️ ', 'remote': '🏠 '}.get(kind, '')

            # The title links to the posting (required for Startup Jobs API attribution).
            if url:
                job_text = f"<b>{i}. {badge}<a href=\"{url}\">{title}</a></b>\n"
            else:
                job_text = f"<b>{i}. {badge}{title}</b>\n"
            if company:
                job_text += f"🏢 {company}\n"
            if hint:
                job_text += f"📍 {hint}\n"
            evidence = _escape_text(screen.get('evidence', ''), 180, fallback='')
            if kind == 'visa' and evidence:
                job_text += f"🛂 Visa sponsorship: <i>{evidence}</i>\n"
            elif kind == 'relocation' and evidence:
                job_text += f"✈️ Relocation support: <i>{evidence}</i>\n"
            caveat = _escape_text(screen.get('caveat', ''), 180, fallback='')
            if caveat:
                job_text += f"⚠️ Also says: <i>{caveat}</i>\n"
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
        lines = ["✅ <b>Job Monitor — Back to Normal</b>", f"📅 {now}", "", "The earlier problem has cleared."]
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
    sent_visa, sent_remote = metrics.get('jobs_sent_visa', 0), metrics.get('jobs_sent_remote', 0)
    if sent_visa or sent_remote:
        lines.append(f"✅ Sent: {sent_visa} visa/relocation · {sent_remote} remote")
    rejected = metrics.get('jobs_not_remote_or_visa', 0)
    if rejected:
        lines.append(f"🛂 Not remote, no visa sponsorship: {rejected}")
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

    if (
        last_signature and scraper.metrics.get('google_skipped_schedule')
        and re.search(r'search|serper', last_signature, re.IGNORECASE)
    ):
        # The alert was about Google search, which didn't run this time, so we can't tell yet
        # whether the problem cleared. Other sources ran, so their problems can be cleared now.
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
        description='Job Monitor Bot - checks job boards, Google (Serper.dev), remote boards, Arbeitnow, '
                    'HN Who is hiring, StartupMap and Startup Jobs for remote and visa-sponsorship roles, '
                    'sends Telegram notifications'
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
            screen = job.get('screen') or {}
            print(f"  {i}. [{source}] {title}")
            print(f"     Company: {company} | {job.get('location_hint', '')} | {screen.get('kind') or 'filter off'}")
            if screen.get('evidence'):
                print(f"     Evidence: {screen['evidence'][:150]}")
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
        # comes from an aggregator (StartupMap, Startup Jobs…), that link wins.
        candidates = await scraper.scrape_serper_search()
        await scraper.discover_board_companies()
        candidates += await scraper.poll_job_boards()
        candidates += await scraper.scrape_hn_hiring()
        candidates += await scraper.scrape_remote_boards()
        candidates += await scraper.scrape_arbeitnow()
        candidates += await scraper.scrape_startupmap()
        candidates += await scraper.scrape_startup_jobs()
        # Keep the remote and visa-sponsorship roles (reads full postings where needed).
        new_jobs = await scraper.screen_candidates(candidates)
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
