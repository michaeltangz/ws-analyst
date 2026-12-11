from __future__ import annotations

import json
import os
import re
import sqlite3
import urllib.parse
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field
from pydantic_ai.messages import ModelResponse
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

os.environ.setdefault('ANONYMIZED_TELEMETRY', 'false')

from browser_use import Agent, Browser
from browser_use.agent.loop import usage_and_cost
from browser_use.llm import compatible_profile

from .db import insert_llm_call, upsert_discovered_page
from .politeness import fetch_robots, pipeline_user_agent, save_robots_snapshot


NON_PUBLIC_PATH = re.compile(r'^/(login|account|cart|checkout|wishlist)(?:[/?]|$)', re.I)


class DiscoveredPage(BaseModel):
    url: str
    label: str = Field(description='Short human label for the page')
    depth: int = Field(default=1, ge=0, le=3, description='Click depth from the homepage')


class DiscoveryOutput(BaseModel):
    pages: list[DiscoveredPage] = Field(default_factory=list)
    blocked: bool = False
    notes: str = ''


def allowed_domains_for(homepage: str) -> list[str]:
    host = urllib.parse.urlsplit(homepage).netloc.lower()
    bare = host.removeprefix('www.')
    return sorted({host, bare, 'www.' + bare})


def normalize_candidate_url(url: str, homepage: str) -> str | None:
    if not url:
        return None
    absolute = urllib.parse.urljoin(homepage, url.strip())
    parts = urllib.parse.urlsplit(absolute)
    if parts.scheme not in ('http', 'https'):
        return None
    allowed = set(allowed_domains_for(homepage))
    if parts.netloc.lower() not in allowed:
        return None
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path or '/', parts.query, ''))


def build_openrouter_model(env: dict[str, str]) -> OpenAIChatModel:
    provider = OpenAIProvider(
        base_url=env['OPENROUTER_BASE_URL'],
        api_key=env['OPENROUTER_API_KEY'],
    )
    return OpenAIChatModel(
        env['OPENROUTER_MODEL'],
        provider=provider,
        profile=compatible_profile(),
        settings={
            'max_tokens': 32_768,
            'openai_reasoning_effort': 'none',
            'temperature': 0.1,
        },
    )


def disallowed_paths(policy: Any, limit: int = 30) -> list[str]:
    parser = getattr(policy, 'parser', None)
    if parser is None:
        return []
    paths: list[str] = []
    entries = list(getattr(parser, 'entries', []) or [])
    default_entry = getattr(parser, 'default_entry', None)
    if default_entry is not None:
        entries.append(default_entry)
    for entry in entries:
        agents = [a.useragent if hasattr(a, 'useragent') else str(a) for a in getattr(entry, 'useragents', [])]
        if agents and not any(a == '*' or 'python' in a.lower() or 'mozilla' in a.lower() for a in agents):
            continue
        for rule in getattr(entry, 'rulelines', []) or []:
            if not getattr(rule, 'allowance', True) and getattr(rule, 'path', '') and rule.path not in paths:
                paths.append(rule.path)
    return paths[:limit]


def discovery_prompt(
    site: dict[str, Any],
    max_pages: int,
    max_depth: int,
    min_delay: float,
    max_delay: float,
    robots_denied: list[str],
) -> str:
    name = site['name']
    homepage = site['website']
    robots_text = '\n'.join(f'- Do not visit paths matching robots.txt rule: {path}' for path in robots_denied)
    if not robots_text:
        robots_text = '- robots.txt was checked before this run; obey its rules.'
    return f'''You are helping a small university market-analysis project discover public promotion pages.

Retailer: {name}
Homepage: {homepage}

Task: starting at the homepage, find pages for deals, promotions, catalogues, campaigns, or services relevant to stationery/office products. Prefer stable listing/promotion/category pages over individual product pages. Include service pages only when they are clearly business/stationery/office-related.

Strict limits and politeness rules:
- Use only this local browser and only this retailer's domain.
- Visit at most {max_pages} pages total; never exceed 15 under any circumstance.
- Do not go more than {max_depth} clicks deep from the homepage.
- Visit one page at a time.
- Before every navigation or click, run Python code that waits a random delay between {min_delay:.1f} and {max_delay:.1f} seconds, for example `time.sleep(random.uniform({min_delay:.1f}, {max_delay:.1f}))`; import time/random in the cell if needed.
{robots_text}
- If you encounter HTTP 403, HTTP 429, a CAPTCHA, an access-denied page, a bot challenge, or a challenge/interstitial page: stop immediately. Do not retry repeatedly, do not solve a CAPTCHA, and do not bypass anything.
- Do not visit robots.txt; it has already been checked for you.
- Do not use search engines or external websites.
- Do not visit login, account, cart, checkout, or wishlist pages. Do not log in or use personal accounts.

Return the structured result. For each page include an absolute URL, a short label, and its click depth. Set blocked=true if you stopped because of a block/challenge.'''


def log_browser_use_usage(con: sqlite3.Connection, run_id: int, purpose: str, agent: Agent, result: Any) -> None:
    model_ref = getattr(agent, '_model_ref', '') or getattr(agent, '_model_name', 'unknown')
    for index, message in enumerate(result.messages, start=1):
        if isinstance(message, ModelResponse):
            usage, cost = usage_and_cost([message], model_ref)
            insert_llm_call(con, run_id, f'{purpose}:response_{index}', model_ref, usage, cost)


def discover_retailer_pages(
    con: sqlite3.Connection,
    run_id: int,
    retailer_key: str,
    retailer_id: int,
    site: dict[str, Any],
    env: dict[str, str],
    config: dict[str, Any],
    data_dir: Path,
) -> dict[str, Any]:
    disc = config['discovery']
    polite = config['politeness']
    summary: dict[str, Any] = {'retailer': retailer_key, 'saved': 0, 'blocked': False, 'error': None, 'pages': []}
    policy = fetch_robots(site['website'], timeout=int(polite['request_timeout_seconds']), user_agent=pipeline_user_agent(config))
    save_robots_snapshot(policy, data_dir, retailer_key, run_id)
    if policy.error:
        summary['error'] = f'robots check failed conservatively: {policy.error}'
        summary['blocked'] = True
        return summary
    if not policy.allowed(site['website']):
        summary['error'] = 'homepage disallowed by robots.txt'
        summary['blocked'] = True
        return summary
    crawl_delay = float(policy.crawl_delay or 0)
    delay_min = max(float(polite['min_delay_seconds']), crawl_delay)
    delay_max = max(float(polite['max_delay_seconds']), delay_min)
    denied_paths = disallowed_paths(policy)
    max_pages = min(int(disc['max_pages_per_site']), int(disc['hard_max_pages_per_site']), 15)
    max_depth = min(int(disc['max_clicks_deep']), 3)
    workspace = data_dir / 'browser_workspaces' / f'run_{run_id}_{retailer_key}'
    workspace.mkdir(parents=True, exist_ok=True)

    browser_config = config['browser']
    domains = allowed_domains_for(site['website'])
    # browser-use 1.0 has no user-agent option; the chromium wrapper reads this variable
    # and passes --user-agent, so the honest configured UA is sent on every request.
    os.environ['WS_ANALYST_USER_AGENT'] = pipeline_user_agent(config)
    browser = Browser(
        'chromium',
        headless=bool(browser_config['headless']),
        executable_path=browser_config['executable_path'],
        allowed_domains=domains,
    )
    llm = build_openrouter_model(env)
    agent = Agent(
        discovery_prompt(site, max_pages, max_depth, delay_min, delay_max, denied_paths),
        llm=llm,
        browser=browser,
        output_model_schema=DiscoveryOutput,
        workspace=workspace,
        judge=False,
        highlight_actions=False,
    )
    try:
        result = agent.run_sync(max_steps=int(disc['max_steps']), timeout=float(disc['timeout_seconds']))
        log_browser_use_usage(con, run_id, 'discovery', agent, result)
        output = result.structured_output
        if output is None and result.final_result():
            text = result.final_result() or ''
            try:
                output = DiscoveryOutput.model_validate(json.loads(text))
            except Exception:
                output = None
        if result.status != 'completed':
            summary['error'] = result.error or f'browser-use status:{result.status}'
        if output is None:
            summary['error'] = summary['error'] or 'no structured discovery output'
            return summary
        summary['blocked'] = bool(output.blocked)
        seen: set[str] = set()
        for page in output.pages[:max_pages]:
            url = normalize_candidate_url(page.url, site['website'])
            if not url or url in seen:
                continue
            path = urllib.parse.urlsplit(url).path or '/'
            if not policy.allowed(url) or NON_PUBLIC_PATH.search(path):
                continue
            seen.add(url)
            upsert_discovered_page(con, retailer_id, url, page.label, depth=page.depth)
            summary['pages'].append({'url': url, 'label': page.label, 'depth': page.depth})
        summary['saved'] = len(summary['pages'])
        if output.notes:
            summary['notes'] = output.notes[:500]
    except Exception as e:
        summary['error'] = f'{type(e).__name__}: {str(e)[:300]}'
    return summary
