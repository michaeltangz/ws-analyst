from __future__ import annotations

import json
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .db import insert_price_observation, upsert_product, utc_now
from .enrichment import extract_product_jsonld
from .matching import match_details
from .politeness import RateLimiter, fetch_robots, pipeline_user_agent
from .search_ws import canonical_product_url, is_ws_product_url


def slugify_url(url: str) -> str:
    import re
    return re.sub(r'[^A-Za-z0-9_.-]+', '_', url).strip('_')[-140:] or 'product'


def fetch_plain_product_page(url: str, user_agent: str, timeout: int) -> tuple[str | None, int | None, str | None]:
    req = urllib.request.Request(url, headers={'User-Agent': user_agent, 'Accept': 'text/html'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            status = getattr(response, 'status', 200)
            html = response.read(2_000_000).decode('utf-8', 'replace')
        return html, status, None
    except urllib.error.HTTPError as exc:
        return None, exc.code, f'http_{exc.code}'
    except Exception as exc:
        return None, None, f'{type(exc).__name__}:{str(exc)[:160]}'


def update_match_price_evidence(
    con: sqlite3.Connection,
    run_id: int,
    ws_retailer_id: int,
    id_map: dict[int, int],
    fetched_at: str,
) -> int:
    if not id_map:
        return 0
    marks = ','.join('?' for _ in id_map)
    matches = list(con.execute(
        f"""
        SELECT * FROM product_matches
        WHERE run_id=? AND ws_product_id IN ({marks}) AND status IN ('auto_matched','manual_review')
        """,
        (run_id, *sorted(id_map)),
    ))
    updated = 0
    for match in matches:
        old_ws_id = int(match['ws_product_id'])
        new_ws_id = int(id_map.get(old_ws_id, old_ws_id))
        comp = con.execute('SELECT * FROM products WHERE id=?', (int(match['competitor_product_id']),)).fetchone()
        ws = con.execute('SELECT * FROM products WHERE id=? AND retailer_id=?', (new_ws_id, ws_retailer_id)).fetchone()
        if comp is None or ws is None:
            continue
        details = match_details(comp, ws, match['match_type'] or 'equivalent')
        evidence = match['evidence'] or ''
        marker = 'product-page JSON-LD price refreshed at '
        if marker not in evidence:
            evidence += f'; {marker}{fetched_at}; price evidence replaces search-snippet pricing'
        con.execute(
            """
            UPDATE product_matches SET ws_product_id=?, price_source=?, ws_price_incl_gst=?, price_confidence=?,
                shelf_price_delta=?, shelf_price_pct_delta=?, competitor_unit_price=?, ws_unit_price=?,
                unit_type=?, unit_price_delta=?, evidence=?
            WHERE id=?
            """,
            (
                new_ws_id,
                details.get('price_source'),
                details.get('ws_price_incl_gst'),
                details.get('price_confidence'),
                details.get('shelf_price_delta'),
                details.get('shelf_price_pct_delta'),
                details.get('competitor_unit_price'),
                details.get('ws_unit_price'),
                details.get('unit_type'),
                details.get('unit_price_delta'),
                evidence[:2000],
                int(match['id']),
            ),
        )
        updated += 1
    con.commit()
    return updated


def hydrate_run_match_prices(
    con: sqlite3.Connection,
    run_id: int,
    ws_retailer_id: int,
    config: dict[str, Any],
    data_dir: Path,
) -> dict[str, Any]:
    """Refresh prices for matched/reviewed WSL candidates from product-page JSON-LD.

    This intentionally uses plain HTTP rather than browser automation. Search-snippet
    prices remain historical retrieval evidence but are not used for refreshed matches.
    """
    rows = list(con.execute(
        """
        SELECT DISTINCT w.id, w.name, w.product_url, w.source
        FROM product_matches pm
        JOIN products w ON w.id=pm.ws_product_id
        WHERE pm.run_id=? AND w.retailer_id=? AND pm.status IN ('auto_matched','manual_review')
          AND w.product_url IS NOT NULL
        ORDER BY w.id
        """,
        (run_id, ws_retailer_id),
    ))
    result: dict[str, Any] = {
        'candidate_rows': len(rows),
        'unique_urls': 0,
        'fetched': 0,
        'jsonld_products': 0,
        'matches_updated': 0,
        'skipped': [],
        'errors': [],
        'robots_error': None,
    }
    if not rows:
        return result

    by_url: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        canonical = canonical_product_url(row['product_url']) or row['product_url']
        by_url.setdefault(canonical, []).append(row)
    result['unique_urls'] = len(by_url)

    polite = config.get('politeness', {})
    user_agent = pipeline_user_agent(config)
    policy = fetch_robots(
        'https://www.warehousestationery.co.nz/',
        timeout=int(polite.get('request_timeout_seconds', 30)),
        user_agent=user_agent,
    )
    result['robots_error'] = policy.error
    if policy.error:
        result['errors'].append('robots check failed conservatively: ' + policy.error)
        return result

    limiter = RateLimiter(float(polite.get('min_delay_seconds', 3.0)), float(polite.get('max_delay_seconds', 5.0)))
    artifact_dir = data_dir / 'wsl_product_pages' / f'run_{run_id}'
    artifact_dir.mkdir(parents=True, exist_ok=True)
    fetched_at = utc_now()
    url_to_product_id: dict[str, int] = {}

    for url, url_rows in by_url.items():
        if not is_ws_product_url(url):
            result['skipped'].append({'url': url, 'reason': 'not_a_ws_product_url'})
            continue
        if not policy.allowed(url):
            result['skipped'].append({'url': url, 'reason': 'disallowed_by_robots'})
            continue
        limiter.wait(url, policy.crawl_delay)
        html, status, error = fetch_plain_product_page(url, user_agent, int(polite.get('request_timeout_seconds', 30)))
        result['fetched'] += 1
        if error or html is None:
            result['errors'].append({'url': url, 'error': error or 'empty_response', 'status': status})
            continue
        artifact_path = artifact_dir / f'{slugify_url(url)}.html'
        artifact_path.write_text(html, encoding='utf-8')
        item, extract_error = extract_product_jsonld(html, url)
        if item is None:
            result['errors'].append({'url': url, 'error': extract_error or 'jsonld_extract_failed', 'status': status})
            continue
        item['product_url'] = canonical_product_url(item.get('product_url')) or url
        item['source_date'] = fetched_at
        item['evidence_text'] = f'WSL product-page JSON-LD fetched by plain HTTP at {fetched_at}; artifact={artifact_path}'
        metadata = {
            'fetch_source': 'wsl_product_page_plain_http',
            'fetched_at': fetched_at,
            'http_status': status,
            'html_artifact_path': str(artifact_path),
            'robots_allowed': True,
        }
        item['source_metadata_json'] = json.dumps(metadata, ensure_ascii=False)
        product_id = upsert_product(con, ws_retailer_id, item)
        insert_price_observation(con, run_id, product_id, item.get('price'), item.get('availability'))
        url_to_product_id[url] = product_id
        result['jsonld_products'] += 1

    id_map: dict[int, int] = {}
    for url, url_rows in by_url.items():
        product_id = url_to_product_id.get(url)
        if product_id is None:
            continue
        for row in url_rows:
            id_map[int(row['id'])] = product_id
    result['matches_updated'] = update_match_price_evidence(con, run_id, ws_retailer_id, id_map, fetched_at)
    return result
