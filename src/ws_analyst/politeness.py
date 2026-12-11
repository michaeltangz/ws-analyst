from __future__ import annotations

import json
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


BROWSER_ROBOTS_USER_AGENT = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) HeadlessChrome/159.0.0.0 Safari/537.36'



def pipeline_user_agent(config: dict) -> str:
    tag = str(config.get('user_agent_tag') or '').strip()
    return f'{BROWSER_ROBOTS_USER_AGENT} {tag}' if tag else BROWSER_ROBOTS_USER_AGENT


@dataclass
class RobotsPolicy:
    url: str
    fetched: bool
    allow_all: bool
    crawl_delay: float | None
    error: str | None
    parser: urllib.robotparser.RobotFileParser | None
    text: str = ''

    def allowed(self, url: str) -> bool:
        if self.allow_all or self.parser is None:
            return True
        if wildcard_robots_disallowed(self.text, url):
            return False
        return bool(self.parser.can_fetch('*', url))


def robots_groups(robots_text: str) -> list[tuple[list[str], list[tuple[str, str]]]]:
    groups: list[tuple[list[str], list[tuple[str, str]]]] = []
    agents: list[str] = []
    rules: list[tuple[str, str]] = []
    rules_started = False

    def flush() -> None:
        nonlocal agents, rules, rules_started
        if agents or rules:
            groups.append((agents, rules))
        agents = []
        rules = []
        rules_started = False

    for raw in robots_text.splitlines():
        # Blank lines do not end a group unless a new User-agent starts one. OfficeMax
        # uses blank/comment lines inside the wildcard group; treating them as group
        # separators orphans important internal-search Disallow rules.
        if not raw.strip():
            continue
        line = raw.split('#', 1)[0].strip()
        if not line:
            continue
        if ':' not in line:
            continue
        key, value = line.split(':', 1)
        key = key.strip().lower()
        value = value.strip()
        if key == 'user-agent':
            if rules_started:
                flush()
            agents.append(value.lower())
        elif key in {'allow', 'disallow'}:
            rules_started = True
            rules.append((key, value))
    flush()
    return groups


def robots_rule_matches(rule: str, path_query: str) -> bool:
    if not rule:
        return False
    terminal = rule.endswith('$')
    if terminal:
        rule = rule[:-1]
    pattern = re.escape(rule).replace(r'\*', '.*')
    if terminal:
        pattern += '$'
    return re.match(pattern, path_query) is not None


def wildcard_robots_disallowed(robots_text: str, url: str) -> bool:
    """Return True when wildcard robots rules disallow url.

    urllib.robotparser treats '*' literally, but major sites use it as a wildcard.
    This small matcher implements the wildcard semantics needed for rules such as
    /search?q=* and *q=*. Longer matching rules win; Allow wins ties.
    """
    if not robots_text:
        return False
    parts = urllib.parse.urlsplit(url)
    path_query = parts.path or '/'
    if parts.query:
        path_query += '?' + parts.query
    matches: list[tuple[int, str]] = []
    for agents, rules in robots_groups(robots_text):
        if '*' not in agents:
            continue
        for kind, rule in rules:
            if robots_rule_matches(rule, path_query):
                matches.append((len(rule.replace('*', '').rstrip('$')), kind))
    if not matches:
        return False
    longest = max(length for length, _kind in matches)
    winners = [kind for length, kind in matches if length == longest]
    if 'allow' in winners:
        return False
    return 'disallow' in winners


def save_robots_snapshot(policy: RobotsPolicy, data_dir: Path, retailer_key: str, run_id: int) -> Path | None:
    """Persist the robots.txt body used for a live run, plus fetch metadata.

    The dated text file is rewritten if the same retailer is checked more than once in
    a run; all such checks in that run use the same fetched policy body.
    """
    if not getattr(policy, 'fetched', False) or not getattr(policy, 'text', ''):
        return None
    day = datetime.now(timezone.utc).date().isoformat()
    directory = Path(data_dir) / 'robots_snapshots' / retailer_key
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f'{day}_run_{run_id}.robots.txt'
    path.write_text(policy.text, encoding='utf-8')
    metadata = {
        'retailer': retailer_key,
        'run_id': run_id,
        'robots_url': getattr(policy, 'url', None),
        'snapshot_date_utc': day,
        'fetched_at_utc': datetime.now(timezone.utc).isoformat(),
        'crawl_delay': getattr(policy, 'crawl_delay', None),
        'error': getattr(policy, 'error', None),
    }
    path.with_suffix(path.suffix + '.json').write_text(json.dumps(metadata, indent=2), encoding='utf-8')
    return path


def robots_url_for(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, '/robots.txt', '', ''))


def fetch_robots(url: str, timeout: int = 20, user_agent: str | None = None) -> RobotsPolicy:
    robots_url = robots_url_for(url)
    req = urllib.request.Request(robots_url, headers={'User-Agent': user_agent or BROWSER_ROBOTS_USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, 'status', 200)
            text = resp.read(512_000).decode('utf-8', 'replace')
        if status >= 400:
            return RobotsPolicy(robots_url, False, False, None, f'robots_http_{status}', None)
        parser = urllib.robotparser.RobotFileParser(robots_url)
        parser.parse(text.splitlines())
        delay = parser.crawl_delay('*')
        return RobotsPolicy(robots_url, True, False, float(delay) if delay is not None else None, None, parser, text)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return RobotsPolicy(robots_url, True, True, None, None, None)
        return RobotsPolicy(robots_url, False, False, None, f'robots_http_{e.code}', None)
    except Exception as e:
        return RobotsPolicy(robots_url, False, False, None, f'robots_error:{type(e).__name__}', None)


class RateLimiter:
    def __init__(self, min_delay: float, max_delay: float):
        self.min_delay = min_delay
        self.max_delay = max_delay
        self.last_request_at: dict[str, float] = {}

    def mark(self, url: str) -> None:
        host = urllib.parse.urlsplit(url).netloc.lower()
        self.last_request_at[host] = time.monotonic()

    def wait(self, url: str, crawl_delay: float | None = None) -> float:
        host = urllib.parse.urlsplit(url).netloc.lower()
        target = max(random.uniform(self.min_delay, self.max_delay), crawl_delay or 0)
        last = self.last_request_at.get(host)
        if last is None:
            time.sleep(target)
            self.mark(url)
            return target
        elapsed = time.monotonic() - last
        sleep_for = max(0.0, target - elapsed)
        if sleep_for:
            time.sleep(sleep_for)
        self.mark(url)
        return sleep_for


CHALLENGE_PATTERNS = [
    re.compile(p, re.I)
    for p in [
        r'\bcaptcha\b',
        r'verify you are human',
        r'are you a robot',
        r'access denied',
        r'request blocked',
        r'cloudflare',
        r'cf-chl',
        r'incapsula',
        r'perimeterx',
        r'f5 networks',
        r'bot detection',
        r'challenge-platform',
        # JS interstitial seen on whitcoulls.co.nz (2026-12-11 recon): HTTP 200, <title>Client Challenge</title>.
        r'client challenge',
    ]
]


def block_reason(status: int | None, title: str, html: str) -> str | None:
    if status in (403, 429):
        return f'http_{status}'
    sample = f'{title}\n{html[:30000]}'
    for pattern in CHALLENGE_PATTERNS:
        if pattern.search(sample):
            return f'challenge:{pattern.pattern}'
    return None
