#!/usr/bin/env python3
"""Load ONE recon URL in a real browser, politely, under the shared request budget.

Companion to recon_fetch.py (same manifest, same budget, same robots/pacing rules)
for sites whose normal JavaScript check needs a real browser. It uses this
worktree's Chromium wrapper (bin/chromium-no-sandbox) via Playwright and the
configured honest user agent. No stealth plugins, fingerprint changes, proxies or
identity changes; third-party hosts are not contacted.

Behaviour:
  * one navigation per invocation = one budget unit (robots.txt counts too);
  * refuses URLs robots.txt disallows for '*' or our UA token;
  * paces against the previous recorded request (3-5 s or Crawl-delay);
  * a JS interstitial ("Client Challenge") is only WAITED on, passively, to see
    whether the site's own check completes; nothing is clicked or filled;
  * STOPS (exit 3, manifest marked stopped) on a CAPTCHA / interactive challenge,
    403/429, Retry-After, or an interstitial that does not clear.
    Never retries.

    PYTHONPATH=src .venv/bin/python scripts/recon_browser.py whitcoulls URL --label homepage
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import urllib.parse
import urllib.robotparser
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT / 'scripts'))

from playwright.sync_api import sync_playwright  # noqa: E402

from recon_fetch import (  # noqa: E402
    EXIT_STOP,
    load_manifest,
    now,
    response_stop_reason,
    safe_name,
    save_manifest,
    ua_token,
)
from ws_analyst.config import load_config  # noqa: E402
from ws_analyst.politeness import (  # noqa: E402
    fetch_robots,
    pipeline_user_agent,
    robots_url_for,
    wildcard_robots_disallowed,
)

WRAPPER = ROOT / 'bin' / 'chromium-no-sandbox'
SETTLE_SECONDS = 20.0   # how long to passively let the site's own JS check finish
POLL_SECONDS = 1.0

INTERACTIVE_PATTERNS = [
    re.compile(p, re.I)
    for p in [
        r'\bcaptcha\b', r'recaptcha', r'hcaptcha', r'turnstile', r'verify you are human',
        r'are you a robot', r'press (and|&) hold', r'slide to verify', r'select all (images|squares)',
    ]
]
INTERSTITIAL_TITLE = re.compile(r'client challenge|just a moment|checking your browser', re.I)


def classify(title: str, html: str) -> str:
    """'interactive' (stop now), 'interstitial' (wait passively) or 'ok'."""
    sample = f'{title}\n{html[:30000]}'
    if any(p.search(sample) for p in INTERACTIVE_PATTERNS):
        return 'interactive'
    if INTERSTITIAL_TITLE.search(title or ''):
        return 'interstitial'
    return 'ok'


def load_page(url: str, *, user_agent: str, executable_path: str, timeout: int = 30,
              settle_seconds: float = SETTLE_SECONDS, screenshot_path: Path | None = None) -> dict:
    """One navigation in a real browser. Returns status, headers, final html/title and challenge verdict."""
    host = urllib.parse.urlsplit(url).netloc.lower()
    result: dict = {'main_status': None, 'retry_after': None, 'blocked_third_party': 0, 'navigations': 0}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, executable_path=executable_path)
        try:
            context = browser.new_context(viewport={'width': 1440, 'height': 1200}, user_agent=user_agent)
            page = context.new_page()

            def route(r):
                if urllib.parse.urlsplit(r.request.url).netloc.lower() == host or r.request.url.startswith(('data:', 'blob:')):
                    r.continue_()
                else:
                    result['blocked_third_party'] += 1
                    r.abort()

            page.route('**/*', route)

            def on_response(resp):
                if resp.request.is_navigation_request() and resp.frame == page.main_frame:
                    result['navigations'] += 1
                    if result['navigations'] == 1:
                        result['main_status'] = resp.status
                        result['retry_after'] = resp.headers.get('retry-after')
                    result['last_status'] = resp.status
                    if resp.headers.get('retry-after'):
                        result['retry_after'] = resp.headers.get('retry-after')

            page.on('response', on_response)
            page.goto(url, wait_until='load', timeout=timeout * 1000)
            verdict = 'ok'
            deadline = time.monotonic() + settle_seconds
            while True:
                title, html = page.title(), page.content()
                verdict = classify(title, html)
                if verdict != 'interstitial' or time.monotonic() >= deadline:
                    break
                if result.get('last_status') in (403, 429) or result['retry_after']:
                    break
                time.sleep(POLL_SECONDS)
            result.update({'title': re.sub(r'\s+', ' ', title).strip()[:200], 'html': html,
                           'final_url': page.url, 'verdict': verdict})
            if screenshot_path is not None:
                page.screenshot(path=str(screenshot_path), full_page=False)
        finally:
            browser.close()
    return result


def main(argv: list[str] | None = None, config: dict | None = None, root: Path = ROOT) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('retailer')
    ap.add_argument('url')
    ap.add_argument('--label', default='page')
    ap.add_argument('--budget', type=int, default=8)
    ap.add_argument('--settle-seconds', type=float, default=SETTLE_SECONDS)
    args = ap.parse_args(argv)

    config = config or load_config()
    site = config['retailers'][args.retailer]
    base = site['website']
    host = urllib.parse.urlsplit(base).netloc.lower()
    out_dir = root / 'data' / 'recon' / args.retailer
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / 'recon_manifest.json'
    manifest = load_manifest(manifest_path, args.retailer, args.budget)
    if manifest.get('stopped'):
        print(f"STOPPED earlier: {manifest['stopped']}; refusing further requests."); return EXIT_STOP
    if not manifest.get('robots') or not manifest['robots'].get('fetched'):
        print('robots.txt has not been fetched for this recon; run recon_fetch.py <retailer> robots first.'); return 2

    url = args.url
    if urllib.parse.urlsplit(url).netloc.lower() != host:
        print(f'Refusing off-site URL (expected host {host}): {url}'); return 2
    if manifest['budget'] - len(manifest['requests']) < 1:
        print('Budget exhausted; not loading.'); return EXIT_STOP

    robots_path = root / manifest['robots']['path']
    text = robots_path.read_text(encoding='utf-8') if robots_path.exists() else ''
    if text:
        parser = urllib.robotparser.RobotFileParser(); parser.parse(text.splitlines())
        token = ua_token(config)
        if (not parser.can_fetch('*', url)) or (not parser.can_fetch(token, url)) or wildcard_robots_disallowed(text, url):
            manifest['stopped'] = f'robots disallows {url}'
            save_manifest(manifest_path, manifest)
            print(f"STOP: {manifest['stopped']}"); return EXIT_STOP

    polite = config.get('politeness') or {}
    crawl_delay = manifest['robots'].get('crawl_delay')
    if manifest['requests']:
        last = datetime.fromisoformat(manifest['requests'][-1]['fetched_at_utc'])
        elapsed = (datetime.now(timezone.utc) - last).total_seconds()
        import random
        target = max(random.uniform(float(polite.get('min_delay_seconds', 3.0)), float(polite.get('max_delay_seconds', 5.0))),
                     float(crawl_delay or 0))
        if elapsed < target:
            time.sleep(target - elapsed)

    n = len(manifest['requests']) + 1
    stem = safe_name(n, args.label, url)
    entry: dict = {'n': n, 'label': args.label, 'url': url, 'via': 'browser', 'fetched_at_utc': now()}
    manifest['requests'].append(entry)   # counted before the load: a crash must not refund budget
    save_manifest(manifest_path, manifest)
    try:
        res = load_page(url, user_agent=pipeline_user_agent(config), executable_path=str(root / 'bin' / 'chromium-no-sandbox'),
                        timeout=int(polite.get('request_timeout_seconds', 30)), settle_seconds=args.settle_seconds,
                        screenshot_path=out_dir / f'{stem}.png')
    except Exception as e:  # network/browser error: record, never retry
        entry['status'] = f'error:{type(e).__name__}:{str(e)[:200]}'
        save_manifest(manifest_path, manifest)
        print(json.dumps(entry, indent=2)); return 1

    body = res['html'].encode('utf-8')
    path = out_dir / f'{stem}.html'
    path.write_bytes(body)
    status = res['main_status']
    entry.update({'status': status, 'final_url': res['final_url'], 'title': res['title'], 'bytes': len(body),
                  'sha256': hashlib.sha256(body).hexdigest(), 'retry_after': res['retry_after'],
                  'path': str(path.relative_to(root)), 'screenshot': f'{stem}.png',
                  'navigations': res['navigations'], 'third_party_requests_blocked': res['blocked_third_party'],
                  'challenge_verdict': res['verdict']})
    if res['verdict'] == 'interactive':
        reason: str | None = 'interactive_challenge'
    else:
        reason = response_stop_reason(res.get('last_status') if res.get('last_status') in (403, 429) else status,
                                      res['title'], res['html'], res['retry_after'])
    if reason:
        entry['stop_reason'] = reason
        manifest['stopped'] = f'{reason} at {url}'
    save_manifest(manifest_path, manifest)
    print(json.dumps(entry, indent=2))
    print(f"Budget used {len(manifest['requests'])}/{manifest['budget']}.")
    if reason:
        print(f"STOP: {manifest['stopped']}"); return EXIT_STOP
    return 0


if __name__ == '__main__':
    sys.exit(main())
