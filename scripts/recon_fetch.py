#!/usr/bin/env python3
"""Fetch ONE recon URL for a competitor, politely, under a hard request budget.

Every call:
  * counts against a persistent per-retailer budget (default 8 requests, robots.txt included);
  * fetches robots.txt first if not yet done, and saves a dated snapshot;
  * refuses any URL robots.txt disallows for '*' or for our UA token;
  * paces per host (config politeness delays, or Crawl-delay if larger);
  * uses the configured honest user agent;
  * stops (exit 3) on 403/429, Retry-After, or challenge/bot-protection markers.
  It never retries, rotates identity, or runs a browser.

Raw bodies are saved under data/recon/<retailer>/ (git-ignored) with a manifest.

    PYTHONPATH=src .venv/bin/python scripts/recon_fetch.py whitcoulls robots
    PYTHONPATH=src .venv/bin/python scripts/recon_fetch.py whitcoulls URL --label homepage
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from ws_analyst.config import load_config  # noqa: E402
from ws_analyst.politeness import (  # noqa: E402
    RateLimiter,
    block_reason,
    fetch_robots,
    pipeline_user_agent,
    robots_url_for,
    wildcard_robots_disallowed,
)

MAX_BODY_BYTES = 25_000_000
EXIT_STOP = 3


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def load_manifest(path: Path, retailer: str, budget: int) -> dict:
    if path.exists():
        return json.loads(path.read_text(encoding='utf-8'))
    return {'retailer': retailer, 'budget': budget, 'requests': [], 'stopped': None}


def save_manifest(path: Path, manifest: dict) -> None:
    path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding='utf-8')


def response_stop_reason(status: int | None, title: str | None, body: str, retry_after: str | None) -> str | None:
    """Why recon must stop after this response, or None to continue.

    Uses the pipeline's own politeness.block_reason (403/429 + CHALLENGE_PATTERNS)
    on every response body, so recon and production share one challenge check;
    any other HTTP error or a Retry-After header also stops recon.
    """
    reason = block_reason(status, title or '', body)
    if reason:
        return reason
    if status is not None and status >= 400:
        return f'http_{status}'
    if retry_after:
        return f'retry_after:{retry_after}'
    return None


def ua_token(config: dict) -> str:
    return str(config.get('user_agent_tag') or '').split('/')[0].strip() or '*'


def safe_name(n: int, label: str, url: str) -> str:
    slug = re.sub(r'[^a-zA-Z0-9]+', '-', urllib.parse.urlsplit(url).path).strip('-')[:60] or 'root'
    return f'{n:02d}_{re.sub(r"[^a-z0-9_]+", "_", label.lower())}_{slug}'


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('retailer')
    ap.add_argument('url', help="absolute URL, or 'robots' for robots.txt only")
    ap.add_argument('--label', default='page')
    ap.add_argument('--budget', type=int, default=8)
    args = ap.parse_args(argv)

    config = load_config()
    site = config['retailers'][args.retailer]
    base = site['website']
    host = urllib.parse.urlsplit(base).netloc.lower()
    out_dir = ROOT / 'data' / 'recon' / args.retailer
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / 'recon_manifest.json'
    manifest = load_manifest(manifest_path, args.retailer, args.budget)
    if manifest.get('stopped'):
        print(f"STOPPED earlier: {manifest['stopped']}; refusing further requests.")
        return EXIT_STOP

    user_agent = pipeline_user_agent(config)
    polite = config.get('politeness') or {}
    limiter = RateLimiter(float(polite.get('min_delay_seconds', 3.0)), float(polite.get('max_delay_seconds', 5.0)))
    timeout = int(polite.get('request_timeout_seconds', 30))
    used = len(manifest['requests'])

    def budget_left() -> int:
        return manifest['budget'] - len(manifest['requests'])

    def respect_last_request(crawl_delay: float | None) -> None:
        # Pacing across separate invocations: honour the delay since the last recorded request.
        if manifest['requests']:
            last = datetime.fromisoformat(manifest['requests'][-1]['fetched_at_utc'])
            elapsed = (datetime.now(timezone.utc) - last).total_seconds()
            target = max(float(polite.get('max_delay_seconds', 5.0)), crawl_delay or 0.0)
            if elapsed < target:
                time.sleep(target - elapsed)
        limiter.wait(base, crawl_delay)

    # 1. robots.txt (counts against the budget), fetched once per recon.
    robots_path = out_dir / '00_robots.txt'
    if not manifest.get('robots'):
        if budget_left() < 1:
            print('Budget exhausted.'); return EXIT_STOP
        respect_last_request(None)
        policy = fetch_robots(base, timeout=timeout, user_agent=user_agent)
        entry = {'n': used + 1, 'label': 'robots', 'url': robots_url_for(base), 'fetched_at_utc': now(),
                 'status': 'ok' if policy.fetched else policy.error, 'crawl_delay': policy.crawl_delay}
        manifest['requests'].append(entry)
        manifest['robots'] = {'fetched': policy.fetched, 'error': policy.error, 'crawl_delay': policy.crawl_delay,
                              'allow_all': policy.allow_all, 'path': str(robots_path.relative_to(ROOT))}
        if policy.fetched:
            robots_path.write_text(policy.text, encoding='utf-8')
            snap_dir = ROOT / 'data' / 'robots_snapshots' / args.retailer
            snap_dir.mkdir(parents=True, exist_ok=True)
            day = datetime.now(timezone.utc).date().isoformat()
            (snap_dir / f'{day}_recon.robots.txt').write_text(policy.text, encoding='utf-8')
            (snap_dir / f'{day}_recon.robots.txt.json').write_text(json.dumps(
                {'retailer': args.retailer, 'purpose': 'recon', 'robots_url': policy.url,
                 'fetched_at_utc': entry['fetched_at_utc'], 'crawl_delay': policy.crawl_delay}, indent=2), encoding='utf-8')
            entry['sha256'] = hashlib.sha256(policy.text.encode()).hexdigest()
        else:
            manifest['stopped'] = f'robots not readable: {policy.error}'
        save_manifest(manifest_path, manifest)
        print(json.dumps(entry, indent=2))
        if manifest['stopped']:
            print(f"STOP: {manifest['stopped']}"); return EXIT_STOP
        used += 1

    if args.url == 'robots':
        print(f'Budget used {len(manifest["requests"])}/{manifest["budget"]}.')
        return 0

    url = args.url
    if urllib.parse.urlsplit(url).netloc.lower() != host:
        print(f'Refusing off-site URL (expected host {host}): {url}'); return 2
    if budget_left() < 1:
        print('Budget exhausted; not fetching.'); return EXIT_STOP

    text = robots_path.read_text(encoding='utf-8') if robots_path.exists() else ''
    if text:
        parser = urllib.robotparser.RobotFileParser(); parser.parse(text.splitlines())
        token = ua_token(config)
        disallowed = (not parser.can_fetch('*', url)) or (not parser.can_fetch(token, url)) \
            or wildcard_robots_disallowed(text, url)
        if disallowed:
            manifest['stopped'] = f'robots disallows {url}'
            save_manifest(manifest_path, manifest)
            print(f"STOP: {manifest['stopped']}"); return EXIT_STOP

    respect_last_request(manifest['robots'].get('crawl_delay'))
    n = len(manifest['requests']) + 1
    entry: dict = {'n': n, 'label': args.label, 'url': url, 'fetched_at_utc': now()}
    req = urllib.request.Request(url, headers={'User-Agent': user_agent, 'Accept-Encoding': 'gzip'})
    status: int | None = None
    body = b''
    headers: dict = {}
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, 'status', 200)
            headers = {k.lower(): v for k, v in resp.headers.items()}
            entry['final_url'] = resp.geturl()
            body = resp.read(MAX_BODY_BYTES + 1)
    except urllib.error.HTTPError as e:
        status = e.code
        headers = {k.lower(): v for k, v in (e.headers or {}).items()}
        body = e.read(200_000) if hasattr(e, 'read') else b''
    except Exception as e:  # network error: record, do not retry
        entry['status'] = f'error:{type(e).__name__}:{str(e)[:200]}'
        manifest['requests'].append(entry); save_manifest(manifest_path, manifest)
        print(json.dumps(entry, indent=2)); return 1

    if headers.get('content-encoding') == 'gzip' or url.endswith('.gz'):
        try:
            body = gzip.decompress(body)
        except OSError:
            pass
    entry.update({'status': status, 'content_type': headers.get('content-type'), 'bytes': len(body),
                  'truncated': len(body) > MAX_BODY_BYTES, 'sha256': hashlib.sha256(body).hexdigest(),
                  'retry_after': headers.get('retry-after')})
    text_body = body.decode('utf-8', 'replace')
    title_m = re.search(r'<title[^>]*>(.*?)</title>', text_body, re.I | re.S)
    entry['title'] = re.sub(r'\s+', ' ', title_m.group(1)).strip()[:200] if title_m else None
    is_xml = 'xml' in (entry['content_type'] or '') or text_body.lstrip().startswith('<?xml')
    ext = '.xml' if is_xml else '.html'
    out_path = out_dir / (safe_name(n, args.label, url) + ext)
    out_path.write_bytes(body)
    entry['path'] = str(out_path.relative_to(ROOT))
    reason = response_stop_reason(status, entry['title'], text_body, entry['retry_after'])
    if reason:
        entry['stop_reason'] = reason
        manifest['stopped'] = f'{reason} at {url}'
    manifest['requests'].append(entry)
    save_manifest(manifest_path, manifest)
    print(json.dumps(entry, indent=2))
    print(f'Budget used {len(manifest["requests"])}/{manifest["budget"]}.')
    if reason:
        print(f"STOP: {manifest['stopped']}"); return EXIT_STOP
    return 0


if __name__ == '__main__':
    sys.exit(main())
