from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Any

from .collector import collect_retailer_pages, collection_urls
from .config import BASE_DIR, DATA_DIR
from .campaigns import annotate_campaign_products, collect_campaign_pages, product_identity_keys, select_campaign_targets
from .db import insert_campaign_product_link, insert_extraction_reject, insert_promotion, insert_service, update_promotion_product
from .analysis import seasonal
from .enrichment import upsert_jsonld_product
from .extraction import extract_page_promotions, apply_card_quantity_breaks, product_page_promotion_details
from .placement import homepage_promotion_rows, is_probable_product_url, load_placement_artifact
from .matching import run_matching
from .search_ws import (
    build_product_query_variants,
    build_search_queries,
    compare_manual_search_prices,
    extract_sitemap_price_mentions,
    load_cached_sitemap_urls,
    insert_search_query_audit,
    parse_snippet_price,
    product_results,
    store_search_result,
    store_sitemap_candidate,
    tavily_search,
)
from .ws_candidates import import_manual_ws_csv, select_ws_candidates_for_queries
from .ws_product_pages import hydrate_run_match_prices


def successful_visit_rows(con, run_id: int, retailer_id: int):
    return list(con.execute(
        """
        SELECT * FROM pages_visited
        WHERE run_id=? AND retailer_id=? AND blocked=0 AND html_path IS NOT NULL
        ORDER BY id
        """,
        (run_id, retailer_id),
    ))


def enrich_collected_pages(con, run_id: int, retailer_id: int) -> tuple[dict[str, int], list[dict[str, str]]]:
    products_by_original_url: dict[str, int] = {}
    errors: list[dict[str, str]] = []
    for row in successful_visit_rows(con, run_id, retailer_id):
        if not is_probable_product_url(row['url']):
            continue
        try:
            html = Path(row['html_path']).read_text(encoding='utf-8', errors='replace')
            product_id, item, error = upsert_jsonld_product(con, run_id, retailer_id, row['url'], html)
            if error:
                errors.append({'url': row['url'], 'error': error})
                insert_extraction_reject(con, run_id, retailer_id, row['url'], 'jsonld_enrichment', error)
            elif product_id is not None:
                products_by_original_url[row['url']] = product_id
        except Exception as e:
            error = f'{type(e).__name__}:{str(e)[:200]}'
            errors.append({'url': row['url'], 'error': error})
            insert_extraction_reject(con, run_id, retailer_id, row['url'], 'jsonld_enrichment', error)
    return products_by_original_url, errors


def run_seasonal_baseline_excluded(con, run_id: int) -> bool:
    row = con.execute('SELECT started_at FROM runs WHERE id=?', (run_id,)).fetchone()
    if not row:
        return False
    try:
        started = datetime.fromisoformat(row['started_at'])
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        run_day = started.astimezone(ZoneInfo('Pacific/Auckland')).date()
    except Exception:
        return False
    return 'black_friday_christmas' in seasonal(run_day)


def extract_and_enrich(con, run_id: int, retailer_id: int, site: dict[str, Any], env: dict[str, str], config: dict[str, Any]) -> dict[str, Any]:
    source_url = 'https://www.officemax.co.nz/promotions'
    page = con.execute(
        """
        SELECT * FROM pages_visited
        WHERE run_id=? AND retailer_id=? AND url=? AND blocked=0 AND html_path IS NOT NULL AND screenshot_path IS NOT NULL
        ORDER BY id DESC LIMIT 1
        """,
        (run_id, retailer_id, source_url),
    ).fetchone()
    if page is None:
        raise RuntimeError(f'no successful collected source page found in run {run_id} for {source_url}')
    extraction, extraction_error = extract_page_promotions(
        con, run_id, retailer_id, site['name'], source_url,
        Path(page['html_path']), Path(page['screenshot_path']), env, config, DATA_DIR,
    )
    output: dict[str, Any] = {'extraction_error': extraction_error}
    if extraction is None:
        raise RuntimeError(f'extraction failed: {extraction_error}')
    apply_card_quantity_breaks(extraction, Path(page['html_path']).read_text(errors='ignore'))
    promotion_rows: list[dict[str, object]] = []
    for item in extraction.promotions:
        data = item.model_dump()
        data['source_page_url'] = source_url
        promotion_id = insert_promotion(con, run_id, retailer_id, int(page['id']), data)
        promotion_rows.append({'id': promotion_id, 'product_url': item.product_url, 'product_name': item.product_name})
    for service in extraction.services:
        insert_service(con, run_id, retailer_id, int(page['id']), source_url, service.model_dump())

    homepage_url = site['website']
    homepage_page = con.execute(
        """
        SELECT * FROM pages_visited
        WHERE run_id=? AND retailer_id=? AND url=? AND blocked=0 AND html_path IS NOT NULL
        ORDER BY id DESC LIMIT 1
        """,
        (run_id, retailer_id, homepage_url),
    ).fetchone()
    homepage_rows_extracted = 0
    homepage_placement_errors: list[str] = []
    homepage_placements: list[dict[str, Any]] = []
    if homepage_page is not None:
        try:
            homepage_placements = load_placement_artifact(Path(homepage_page['html_path']))
            for item in homepage_promotion_rows(homepage_placements):
                item['source_page_url'] = homepage_url
                promotion_id = insert_promotion(con, run_id, retailer_id, int(homepage_page['id']), item)
                promotion_rows.append({'id': promotion_id, 'product_url': item.get('product_url'), 'product_name': item.get('product_name')})
                homepage_rows_extracted += 1
        except Exception as exc:
            homepage_placement_errors.append(f'{type(exc).__name__}:{str(exc)[:300]}')
    else:
        homepage_placement_errors.append('homepage page capture not found')

    base_product_urls: list[str] = []
    for row in promotion_rows:
        url = row.get('product_url')
        if url and is_probable_product_url(str(url)) and str(url) not in base_product_urls:
            base_product_urls.append(str(url))
    base_product_urls = base_product_urls[: int(config['extraction']['max_products'])]
    base_keys = {key for url in base_product_urls for key in product_identity_keys(url)}

    campaign_cfg = config.get('campaign_capture', {})
    campaign_targets = select_campaign_targets(
        homepage_placements,
        homepage_url,
        max_pages=int(campaign_cfg.get('max_pages_per_run', 8)),
    )
    campaign_capture_summary: dict[str, Any] = {'targets': len(campaign_targets), 'captured': 0, 'skipped': 0, 'errors': []}
    captured_campaigns: list[dict[str, Any]] = []
    annotated_campaign_rows: list[dict[str, Any]] = []
    campaign_dedupe_stats = {'captured': 0, 'compared': 0, 'captured_not_compared': 0, 'new_unique': 0, 'duplicate_occurrences': 0}
    if campaign_targets:
        try:
            captured_campaigns, campaign_capture_summary = collect_campaign_pages(
                con, run_id, retailer_id, site, campaign_targets, DATA_DIR, config,
            )
        except Exception as exc:
            campaign_capture_summary['errors'].append(f'campaign_capture_error:{type(exc).__name__}:{str(exc)[:300]}')
            campaign_capture_summary['skipped'] = len(campaign_targets)
            captured_campaigns = []
        annotated_campaign_rows, campaign_dedupe_stats = annotate_campaign_products(
            captured_campaigns,
            base_keys,
            max_new_products=int(campaign_cfg.get('max_new_products_to_compare', 40)),
        )

    campaign_product_urls: list[str] = []
    seasonal_baseline_excluded = run_seasonal_baseline_excluded(con, run_id)
    for row in annotated_campaign_rows:
        campaign = next((x for x in captured_campaigns if int(x.get('campaign_page_id') or 0) == int(row.get('campaign_page_id') or 0)), {})
        source_page_url = campaign.get('final_url') or campaign.get('url') or ''
        data = {
            'product_name': row.get('product_name'),
            'brand': None,
            'barcode': None,
            'product_url': row.get('product_url'),
            'regular_price': row.get('regular_price'),
            'sale_price': row.get('sale_price'),
            'discount_text': row.get('discount_text'),
            'discount_percent': row.get('discount_percent'),
            'promo_text': row.get('promo_text'),
            'promo_label': row.get('promo_label'),
            'start_date': row.get('start_date'),
            'end_date': row.get('end_date'),
            'currency': row.get('currency') or 'NZD',
            'surface': 'category_promo',
            'position_index': row.get('position_index'),
            'source_page_url': source_page_url,
            'evidence_text': (
                f"Campaign {campaign.get('campaign_name') or 'unknown'}; homepage surface "
                f"{campaign.get('homepage_surface')} position {campaign.get('homepage_position')}; "
                f"card position {row.get('position_index')}; compare_status={row.get('compare_status')}"
            ),
        }
        promotion_id = insert_promotion(con, run_id, retailer_id, int(campaign.get('page_id') or 0) or None, data)
        insert_campaign_product_link(
            con, run_id, int(row['campaign_page_id']), promotion_id,
            {**row, 'product_url': row.get('product_url'), 'seasonal_baseline_excluded': 1 if seasonal_baseline_excluded else 0},
        )
        promotion_rows.append({'id': promotion_id, 'product_url': row.get('product_url'), 'product_name': row.get('product_name')})
        url = row.get('product_url')
        if row.get('compare_status') == 'compared' and row.get('is_new_unique') and url and str(url) not in campaign_product_urls:
            campaign_product_urls.append(str(url))

    product_urls = base_product_urls + campaign_product_urls
    collection_summary = None
    products_by_original_url: dict[str, int] = {}
    enrichment_errors: list[dict[str, str]] = []
    if product_urls:
        collection_summary = collect_retailer_pages(
            con, run_id, 'officemax', retailer_id, site, product_urls, DATA_DIR, config
        )
        products_by_original_url, enrichment_errors = enrich_collected_pages(con, run_id, retailer_id)
        product_id_by_dedupe_key: dict[str, int] = {}
        for enriched_url, product_id in products_by_original_url.items():
            for key in product_identity_keys(enriched_url):
                product_id_by_dedupe_key[key] = int(product_id)
        html_path_by_original_url = {
            row['url']: Path(row['html_path'])
            for row in successful_visit_rows(con, run_id, retailer_id)
            if row.get('html_path') and is_probable_product_url(row['url'])
        }
        for row in promotion_rows:
            url = row.get('product_url')
            product_id = products_by_original_url.get(str(url)) if url else None
            if product_id is None and url:
                for key in product_identity_keys(str(url)):
                    if key in product_id_by_dedupe_key:
                        product_id = product_id_by_dedupe_key[key]
                        break
            if product_id is not None:
                update_promotion_product(con, int(row['id']), int(product_id))
            html_path = html_path_by_original_url.get(str(url)) if url else None
            if html_path and html_path.exists():
                details = product_page_promotion_details(html_path.read_text(encoding='utf-8', errors='replace'))
                if details.get('offer_text') or details.get('start_date') or details.get('end_date'):
                    con.execute(
                        'UPDATE promotions SET promo_text=COALESCE(?,promo_text), start_date=COALESCE(?,start_date), end_date=COALESCE(?,end_date) WHERE id=?',
                        (details.get('offer_text'), details.get('start_date'), details.get('end_date'), int(row['id'])),
                    )
    output.update({
        'extracted_promotions': len(extraction.promotions),
        'extracted_services': len(extraction.services),
        'extraction_notes': extraction.extraction_notes[:10],
        'homepage_promotion_rows': homepage_rows_extracted,
        'homepage_placement_errors': homepage_placement_errors,
        'campaign_targets_selected': len(campaign_targets),
        'campaign_capture': campaign_capture_summary,
        'campaign_product_dedupe': campaign_dedupe_stats,
        'campaign_products_captured_not_compared': campaign_dedupe_stats.get('captured_not_compared', 0),
        'campaign_seasonal_baseline_excluded': seasonal_baseline_excluded,
        'base_product_urls_to_enrich': len(base_product_urls),
        'new_campaign_product_urls_to_enrich': len(campaign_product_urls),
        'product_urls_to_enrich': len(product_urls),
        'competitor_collection': collection_summary,
        'competitor_products_enriched': len(products_by_original_url),
        'competitor_enrichment_errors': enrichment_errors[:20],
        'competitor_product_ids': sorted(set(products_by_original_url.values())),
    })
    if collection_summary and collection_summary.get('blocked'):
        raise RuntimeError('OfficeMax enrichment hit a hard collection block')
    return output


def response_artifact(run_dir: Path, competitor_id: int, query_number: int, query: str, response: dict) -> Path:
    run_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(query.encode('utf-8')).hexdigest()[:12]
    path = run_dir / f'product_{competitor_id}_q{query_number}_{digest}.json'
    clean = {k: v for k, v in response.items() if not k.startswith('_')}
    path.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding='utf-8')
    return path


def has_usable_price(results: list[dict], all_results: list[dict]) -> bool:
    from .search_ws import supplemental_price_from_results
    for result in results:
        if parse_snippet_price(result.get('title') or '', result.get('content') or '')['price'] is not None:
            return True
        if supplemental_price_from_results(result.get('title') or '', all_results)['price'] is not None:
            return True
    return False


def search_and_match(
    con,
    run_id: int,
    retailer_id: int,
    ws_retailer_id: int,
    competitor_product_ids: set[int],
    env: dict[str, str],
    config: dict[str, Any],
) -> dict[str, Any]:
    if not env.get('TAVILY_API_KEY'):
        raise RuntimeError('TAVILY_API_KEY is missing')
    tavily_cfg = config.get('tavily', {})
    max_queries = int(tavily_cfg.get('max_queries_per_product', 2))
    max_candidates = int(tavily_cfg.get('max_candidates_per_product', 3))
    use_cache = bool(tavily_cfg.get('cache_enabled', True))
    cache_freshness_seconds = float(tavily_cfg.get('cache_freshness_days', 14)) * 24 * 60 * 60
    output: dict[str, Any] = {
        'cache_read_enabled': use_cache,
        'cache_freshness_days': float(tavily_cfg.get('cache_freshness_days', 14)),
        'queries': 0,
        'cache_hits': 0,
        'credits_reported': 0.0,
        'credits_estimated': 0.0,
        'credits_avoided_estimated': 0.0,
        'search_products_stored': 0,
        'sitemap_candidates_considered': 0,
        'simplified_gap_retry_products': 0,
        'simplified_gap_retry_queries': 0,
        'errors': [],
    }
    manual = import_manual_ws_csv(con, run_id, ws_retailer_id, BASE_DIR / str(config['ws_candidates']['manual_csv_path']))
    output['manual_csv'] = manual
    if competitor_product_ids:
        marks = ','.join('?' for _ in competitor_product_ids)
        products = list(con.execute(
            f'SELECT * FROM products WHERE retailer_id=? AND id IN ({marks}) ORDER BY id',
            (retailer_id, *sorted(competitor_product_ids)),
        ))
    else:
        products = []
    output['competitor_products'] = len(products)
    cache_dir = DATA_DIR / 'tavily' / 'cache'
    sitemap_urls = load_cached_sitemap_urls(DATA_DIR / 'sitemaps' / 'warehousestationery')
    output['cached_sitemap_product_urls'] = len(sitemap_urls)
    run_dir = DATA_DIR / 'tavily' / f'run_{run_id}'
    query_log = []
    current_search_ids: set[int] = set()
    candidate_map: dict[int, list[int]] = {}
    for comp in products:
        query_variants = build_product_query_variants(comp['name'], comp['brand'])
        sitemap_candidates = select_ws_candidates_for_queries(comp['name'], query_variants, sitemap_urls, limit=8)
        per_product_ids: list[int] = []
        for rank, (url, relevance) in enumerate(sitemap_candidates, start=1):
            stored_id = store_sitemap_candidate(
                con, run_id, ws_retailer_id, comp, url, query_variants[0], rank, relevance,
            )
            per_product_ids.append(int(stored_id))
            current_search_ids.add(int(stored_id))
        output['sitemap_candidates_considered'] += len(sitemap_candidates)
        q1, q2 = build_search_queries(comp['name'], comp['brand'])
        queries = [q1]
        simplified_retry_planned = q2 != q1 and max_queries > 1
        if simplified_retry_planned:
            queries.append(q2)
        stored_urls: set[str] = set()
        stored_count = 0
        for query_number, query in enumerate(queries, start=1):
            if query_number > max_queries:
                break
            response = tavily_search(
                query, env['TAVILY_API_KEY'], cache_dir, use_cache=use_cache,
                timeout=int(tavily_cfg.get('timeout_seconds', 30)),
                freshness_seconds=cache_freshness_seconds,
            )
            artifact = response_artifact(run_dir, int(comp['id']), query_number, query, response)
            results = product_results(response)
            mention_results = extract_sitemap_price_mentions(comp, response.get('results') or [], sitemap_urls, max_candidates)
            insert_search_query_audit(
                con, run_id, int(comp['id']), query, query_number, response, str(artifact), len(results) + len(mention_results)
            )
            output['queries'] += 1
            output['cache_hits'] += 1 if response.get('_cache_hit') else 0
            usage = response.get('usage') or {}
            output['credits_reported'] += float(usage.get('credits') or 0.0)
            output['credits_estimated'] += 0.0 if response.get('_cache_hit') else 1.0
            if response.get('_cache_hit'):
                output['credits_avoided_estimated'] += float(usage.get('credits') or 1.0)
            query_log.append({
                'competitor_product_id': int(comp['id']),
                'query_number': query_number,
                'query': query,
                'results': len(response.get('results') or []),
                'product_results': len(results) + len(mention_results),
                'cache_hit': bool(response.get('_cache_hit')),
            })
            for result in results + mention_results:
                url = result.get('url') or ''
                if stored_count >= max_candidates or url in stored_urls:
                    continue
                stored_id = store_search_result(con, run_id, ws_retailer_id, comp, query, query_number, result, response.get('results') or [])
                current_search_ids.add(int(stored_id))
                per_product_ids.append(int(stored_id))
                stored_urls.add(url)
                stored_count += 1
                output['search_products_stored'] += 1
        if simplified_retry_planned and len(queries) > 1:
            output['simplified_gap_retry_products'] += 1
            output['simplified_gap_retry_queries'] += 1
        candidate_map[int(comp['id'])] = list(dict.fromkeys(per_product_ids))
    output['query_log'] = query_log
    output['unique_search_products'] = len(current_search_ids)
    manual_ids = {int(row[0]) for row in con.execute("SELECT id FROM products WHERE retailer_id=? AND source='manual_csv'", (ws_retailer_id,))}
    include_manual = bool(config.get('llm_judge', {}).get('include_manual_csv_in_pool', False))
    historical_search_ids = {
        int(row[0]) for row in con.execute("SELECT id FROM products WHERE retailer_id=? AND source='search'", (ws_retailer_id,))
    }
    match_pool_ids = historical_search_ids | manual_ids if include_manual else set(historical_search_ids)
    match_summary = run_matching(
        con, run_id, retailer_id, ws_retailer_id, config,
        {int(row['id']) for row in products}, match_pool_ids,
        env=env, data_dir=DATA_DIR, use_llm_judge=True, candidate_map=candidate_map,
    )
    output['match_pool'] = {
        'historical_search_products': len(historical_search_ids),
        'manual_products_included': len(manual_ids) if include_manual else 0,
        'total_pool': len(match_pool_ids),
        'per_product_candidate_counts': {str(k): len(v) for k, v in candidate_map.items()},
    }
    output['matching'] = match_summary
    output['ws_product_page_price_hydration'] = hydrate_run_match_prices(con, run_id, ws_retailer_id, config, DATA_DIR)
    output['manual_search_price_comparison'] = compare_manual_search_prices(con, ws_retailer_id, current_search_ids)
    return output
