from __future__ import annotations

import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from dataclasses import dataclass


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
        return bool(self.parser.can_fetch('*', url))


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
