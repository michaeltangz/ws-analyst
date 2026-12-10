from __future__ import annotations

import re
import sqlite3
import urllib.parse
from pathlib import Path
from typing import Any

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from .db import insert_page_visit
from .agent_contracts import BlockPolicyInput
from .policy import deterministic_block_policy
from .politeness import RateLimiter, fetch_robots, pipeline_user_agent, save_robots_snapshot
from .placement import capture_hero_slide_screenshots, extract_homepage_placements, extract_promotions_page_placements, write_placement_artifact


def slugify(text: str) -> str:
    return re.sub(r'[^A-Za-z0-9_.-]+', '-', text).strip('-')[:120] or 'page'


def collection_urls(site: dict[str, Any], discovered: list[sqlite3.Row], limit: int) -> list[str]:
    urls: list[str] = []
    for url in site.get('seed_urls') or []:
        if url not in urls:
            urls.append(url)
    for row in discovered:
        url = row['url']
        if url not in urls:
            urls.append(url)
    return urls[:limit]


def collect_retailer_pages(
    con: sqlite3.Connection,
    run_id: int,
    retailer_key: str,
    retailer_id: int,
    site: dict[str, Any],
    urls: list[str],
    data_dir: Path,
    config: dict[str, Any],
) -> dict[str, Any]:
    polite = config['politeness']
    limiter = RateLimiter(float(polite['min_delay_seconds']), float(polite['max_delay_seconds']))
    user_agent = pipeline_user_agent(config)
    policy = fetch_robots(site['website'], timeout=int(polite['request_timeout_seconds']), user_agent=user_agent)
    save_robots_snapshot(policy, data_dir, retailer_key, run_id)
    summary = {'retailer': retailer_key, 'visited': 0, 'blocked': False, 'errors': [], 'robots_error': policy.error}

    if policy.error:
        insert_page_visit(
            con, run_id, retailer_id, site['website'], None, None, None, True,
            f"robots check failed conservatively: {policy.error}",
        )
        summary['blocked'] = True
        summary['errors'].append(f"robots check failed conservatively: {policy.error}")
        return summary

    run_dir = data_dir / f'run_{run_id}' / slugify(retailer_key)
    run_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, executable_path=config['browser']['executable_path'])
        context = browser.new_context(viewport={'width': 1440, 'height': 1200}, user_agent=user_agent)
        page = context.new_page()
        try:
            for index, url in enumerate(urls, start=1):
                if not policy.allowed(url):
                    insert_page_visit(con, run_id, retailer_id, url, None, None, None, True, 'disallowed_by_robots')
                    summary['errors'].append(f'disallowed by robots: {url}')
                    continue
                limiter.wait(url, policy.crawl_delay)
                status = None
                html = ''
                title = ''
                error = None
                screenshot_path = None
                html_path = None
                try:
                    response = page.goto(url, wait_until='domcontentloaded', timeout=45_000)
                    status = response.status if response else None
                    try:
                        page.wait_for_load_state('networkidle', timeout=8_000)
                    except PlaywrightTimeoutError:
                        pass
                    page.wait_for_timeout(1_000)
                    title = page.title()
                    html = page.content()
                    stem = f'{index:02d}_{slugify(url)}'
                    html_file = run_dir / f'{stem}.html'
                    html_file.write_text(html, encoding='utf-8')
                    html_path = str(html_file)
                    screenshot_file = run_dir / f'{stem}.png'
                    try:
                        page.screenshot(path=str(screenshot_file), full_page=True, timeout=20_000)
                        screenshot_path = str(screenshot_file)
                    except Exception as shot_error:
                        error = f'screenshot_error:{type(shot_error).__name__}'
                    try:
                        path_part = urllib.parse.urlsplit(url).path.rstrip('/')
                        if path_part == '/promotions':
                            placements = extract_promotions_page_placements(page)
                            write_placement_artifact(run_dir / f'{stem}.placements.json', url, placements)
                        elif path_part in {'', '/'}:
                            placements = extract_homepage_placements(page)
                            placement_errors = capture_hero_slide_screenshots(page, placements, run_dir, stem)
                            write_placement_artifact(run_dir / f'{stem}.placements.json', url, placements, placement_errors)
                    except Exception as placement_error:
                        summary['errors'].append(f'placement extraction error at {url}: {type(placement_error).__name__}:{str(placement_error)[:200]}')
                except Exception as e:
                    error = f'visit_error:{type(e).__name__}:{str(e)[:200]}'
                    try:
                        html = page.content()
                        title = page.title()
                    except Exception:
                        pass

                block = deterministic_block_policy(BlockPolicyInput(retailer_key=retailer_key, status=status, title=title, html=html, error=error or ''))
                reason = block.reason
                blocked = block.hard_stop
                if reason and not error:
                    error = reason
                visit_id = insert_page_visit(
                    con, run_id, retailer_id, url, status, screenshot_path, html_path, blocked, error
                )
                summary['visited'] += 1
                if blocked:
                    summary['blocked'] = True
                    summary['errors'].append(f'blocked at {url}: {reason}; stopping {retailer_key}')
                    break
                if error:
                    summary['errors'].append(f'visit {visit_id}: {error}')
        finally:
            context.close()
            browser.close()
    return summary
