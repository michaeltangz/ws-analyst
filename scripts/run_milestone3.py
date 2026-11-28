#!/usr/bin/env python3
from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.collector import collect_retailer_pages
from ws_analyst.config import BASE_DIR, DATA_DIR, DB_PATH, ensure_data_dirs, load_config, load_environment
from ws_analyst.db import (
    connect,
    create_run,
    finish_run,
    init_db,
    insert_extraction_reject,
    insert_promotion,
    insert_service,
    update_promotion_product,
    upsert_retailers,
)
from ws_analyst.enrichment import upsert_jsonld_product
from ws_analyst.extraction import extract_page_promotions
from ws_analyst.matching import run_matching
from ws_analyst.politeness import fetch_robots, pipeline_user_agent
from ws_analyst.ws_candidates import import_manual_ws_csv, load_ws_sitemap_urls, select_ws_candidates


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Run milestone-3 extraction, enrichment, and matching test.')
    parser.add_argument('--retailer', default='officemax')
    parser.add_argument('--source-url', default='https://www.officemax.co.nz/promotions')
    parser.add_argument('--max-products', type=int, default=None)
    parser.add_argument('--skip-ws-fetch', action='store_true')
    parser.add_argument('--reuse-competitor-products', action='store_true', help='Skip extraction/competitor fetching and reuse products already in SQLite.')
    return parser.parse_args()


def latest_source_page(con, retailer_id: int, source_url: str):
    return con.execute(
        """
        SELECT * FROM pages_visited
        WHERE retailer_id=? AND url=? AND blocked=0 AND html_path IS NOT NULL AND screenshot_path IS NOT NULL
        ORDER BY id DESC LIMIT 1
        """,
        (retailer_id, source_url),
    ).fetchone()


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
        if row['url'].endswith('/promotions') or row['url'].endswith('warehousestationery.co.nz/'):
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


def ordered_ws_candidates(con, competitor_retailer_id: int, sitemap_urls: list[str], per_product_limit: int, cap: int) -> list[str]:
    products = list(con.execute('SELECT id,name FROM products WHERE retailer_id=? ORDER BY id', (competitor_retailer_id,)))
    per_product: list[list[str]] = []
    for row in products:
        candidates = select_ws_candidates(row['name'], sitemap_urls, per_product_limit)
        per_product.append([url for url, _score in candidates])
    ordered: list[str] = []
    seen: set[str] = set()
    for rank in range(per_product_limit):
        for candidates in per_product:
            if len(ordered) >= cap:
                return ordered
            if rank < len(candidates) and candidates[rank] not in seen:
                seen.add(candidates[rank])
                ordered.append(candidates[rank])
    return ordered


def main() -> int:
    args = parse_args()
    ensure_data_dirs()
    config = load_config()
    env = load_environment()
    if args.max_products is not None:
        config['extraction']['max_products'] = args.max_products
    con = connect(DB_PATH)
    init_db(con)
    retailer_ids = upsert_retailers(con, config['retailers'])
    retailer_key = args.retailer
    ws_key = 'warehousestationery'
    if retailer_key not in retailer_ids:
        raise SystemExit(f'unknown retailer: {retailer_key}')
    retailer_id = retailer_ids[retailer_key]
    ws_retailer_id = retailer_ids[ws_key]
    run_id = create_run(con, notes='milestone3 extraction/enrichment/matching test')
    output: dict[str, object] = {'run_id': run_id, 'status': 'completed', 'errors': []}
    notes: list[str] = []
    status = 'completed'
    try:
        if args.reuse_competitor_products:
            output['reuse_competitor_products'] = True
        else:
            site = config['retailers'][retailer_key]
            page = latest_source_page(con, retailer_id, args.source_url)
            if page is None:
                raise RuntimeError(f'no successful collected source page found for {args.source_url}')
            extraction, extraction_error = extract_page_promotions(
                con,
                run_id,
                retailer_id,
                site['name'],
                args.source_url,
                Path(page['html_path']),
                Path(page['screenshot_path']),
                env,
                config,
                DATA_DIR,
            )
            output['extraction_error'] = extraction_error
            promotion_rows: list[dict[str, object]] = []
            if extraction is None:
                status = 'partial'
                notes.append(f'extraction failed: {extraction_error}')
            else:
                output['extracted_promotions'] = len(extraction.promotions)
                output['extracted_services'] = len(extraction.services)
                for item in extraction.promotions:
                    data = item.model_dump()
                    data['source_page_url'] = args.source_url
                    promotion_id = insert_promotion(con, run_id, retailer_id, int(page['id']), data)
                    promotion_rows.append({'id': promotion_id, 'product_url': item.product_url, 'product_name': item.product_name})
                for service in extraction.services:
                    insert_service(con, run_id, retailer_id, int(page['id']), args.source_url, service.model_dump())
                output['extraction_notes'] = extraction.extraction_notes[:10]

            product_urls = []
            for row in promotion_rows:
                url = row.get('product_url')
                if url and url not in product_urls:
                    product_urls.append(url)
            product_urls = product_urls[: int(config['extraction']['max_products'])]
            output['product_urls_to_enrich'] = len(product_urls)
            products_by_original_url: dict[str, int] = {}
            enrichment_errors: list[dict[str, str]] = []
            collection_summary = None
            if product_urls:
                collection_summary = collect_retailer_pages(
                    con, run_id, retailer_key, retailer_id, site, product_urls, DATA_DIR, config
                )
                products_by_original_url, enrichment_errors = enrich_collected_pages(con, run_id, retailer_id)
                for row in promotion_rows:
                    url = row.get('product_url')
                    if url in products_by_original_url:
                        update_promotion_product(con, int(row['id']), products_by_original_url[url])
            output['competitor_collection'] = collection_summary
            output['competitor_products_enriched'] = len(products_by_original_url)
            output['competitor_enrichment_errors'] = enrichment_errors[:20]
            if collection_summary and (collection_summary.get('blocked') or collection_summary.get('errors')):
                status = 'partial'
                notes.append(f'{retailer_key} enrichment collection partial/blocked')

        ws_manual = import_manual_ws_csv(
            con, run_id, ws_retailer_id, BASE_DIR / str(config['ws_candidates']['manual_csv_path'])
        )
        output['ws_manual_csv'] = ws_manual
        ws_fetch_summary = None
        ws_enriched = 0
        ws_enrichment_errors: list[dict[str, str]] = []
        ws_meta: dict[str, object] = {'skipped': bool(args.skip_ws_fetch)}
        if not args.skip_ws_fetch:
            ws_site = config['retailers'][ws_key]
            user_agent = pipeline_user_agent(config)
            robots = fetch_robots(ws_site['website'], timeout=int(config['politeness']['request_timeout_seconds']), user_agent=user_agent)
            if robots.error:
                ws_meta['error'] = f'robots check failed: {robots.error}'
                notes.append('WS robots check failed; automated WS candidate fetch skipped')
                status = 'partial'
            else:
                cache_dir = DATA_DIR / 'sitemaps' / 'warehousestationery'
                sitemap_urls, sitemap_meta = load_ws_sitemap_urls(
                    ws_site['website'],
                    robots.text,
                    user_agent,
                    cache_dir,
                    float(config['ws_candidates']['slow_min_delay_seconds']),
                    float(config['ws_candidates']['slow_max_delay_seconds']),
                )
                ws_meta.update(sitemap_meta)
                candidate_urls = ordered_ws_candidates(
                    con,
                    retailer_id,
                    sitemap_urls,
                    int(config['ws_candidates']['max_candidates_per_product']),
                    int(config['ws_candidates']['max_product_fetches']),
                )
                ws_meta['candidate_fetch_count'] = len(candidate_urls)
                if candidate_urls:
                    ws_config = copy.deepcopy(config)
                    ws_config['politeness']['min_delay_seconds'] = float(config['ws_candidates']['slow_min_delay_seconds'])
                    ws_config['politeness']['max_delay_seconds'] = float(config['ws_candidates']['slow_max_delay_seconds'])
                    ws_fetch_summary = collect_retailer_pages(
                        con, run_id, ws_key, ws_retailer_id, ws_site, candidate_urls, DATA_DIR, ws_config
                    )
                    ws_by_url, ws_enrichment_errors = enrich_collected_pages(con, run_id, ws_retailer_id)
                    ws_enriched = len(ws_by_url)
                    if ws_fetch_summary.get('blocked'):
                        status = 'partial'
                        notes.append('WS candidate fetch stopped on challenge/block')
        output['ws_sitemap'] = ws_meta
        output['ws_fetch'] = ws_fetch_summary
        output['ws_products_enriched'] = ws_enriched
        output['ws_enrichment_errors'] = ws_enrichment_errors[:20]

        match_summary = run_matching(con, run_id, retailer_id, ws_retailer_id, config)
        output['matching'] = match_summary
        finish_run(con, run_id, status, '; '.join(notes)[:2000])
        output['status'] = status
        output['run_notes'] = notes
        print(json.dumps(output, indent=2))
        return 0 if status == 'completed' else 2
    except Exception as e:
        finish_run(con, run_id, 'failed', f'{type(e).__name__}: {str(e)[:500]}')
        raise


if __name__ == '__main__':
    raise SystemExit(main())
