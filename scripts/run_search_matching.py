from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.config import BASE_DIR, DATA_DIR, DB_PATH, ensure_data_dirs, load_config, load_environment
from ws_analyst.db import connect, create_run, finish_run, init_db, upsert_retailers
from ws_analyst.evaluation import evaluate_ground_truth
from ws_analyst.matching import run_matching
from ws_analyst.search_ws import (
    build_search_queries,
    compare_manual_search_prices,
    extract_sitemap_price_mentions,
    load_cached_sitemap_urls,
    insert_search_query_audit,
    parse_snippet_price,
    product_results,
    store_search_result,
    tavily_search,
)
from ws_analyst.ws_candidates import import_manual_ws_csv


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Search-based WS candidate matching using Tavily only; never fetches WS product pages directly.')
    parser.add_argument('--retailer', default='officemax')
    parser.add_argument('--max-products', type=int, default=None)
    parser.add_argument('--no-cache', action='store_true', help='Do not read cached Tavily responses; use for final fresh demo runs.')
    parser.add_argument('--include-manual-in-pool', action='store_true', help='Production mode: allow hand-checked manual_csv rows in the candidate pool.')
    parser.add_argument('--rule-only', action='store_true', help='Skip the LLM judge and use only the deterministic matcher.')
    return parser.parse_args()


def competitor_products(con, retailer_id: int, limit: int):
    return list(con.execute(
        'SELECT * FROM products WHERE retailer_id=? ORDER BY id LIMIT ?',
        (retailer_id, limit),
    ))


def response_artifact(run_dir: Path, competitor_id: int, query_number: int, query: str, response: dict) -> Path:
    run_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(query.encode('utf-8')).hexdigest()[:12]
    path = run_dir / f'product_{competitor_id}_q{query_number}_{digest}.json'
    clean = {k: v for k, v in response.items() if not k.startswith('_')}
    path.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding='utf-8')
    return path


def has_usable_price(results: list[dict], all_results: list[dict]) -> bool:
    from ws_analyst.search_ws import supplemental_price_from_results
    for result in results:
        if parse_snippet_price(result.get('title') or '', result.get('content') or '')['price'] is not None:
            return True
        if supplemental_price_from_results(result.get('title') or '', all_results)['price'] is not None:
            return True
    return False


def main() -> int:
    args = parse_args()
    ensure_data_dirs()
    config = load_config()
    env = load_environment()
    if not env.get('TAVILY_API_KEY'):
        raise SystemExit('TAVILY_API_KEY is missing from environment/.env')
    tavily_cfg = config.get('tavily', {})
    max_products = args.max_products or int(tavily_cfg.get('max_products', 25))
    max_queries = int(tavily_cfg.get('max_queries_per_product', 2))
    max_candidates = int(tavily_cfg.get('max_candidates_per_product', 3))
    use_cache = bool(tavily_cfg.get('cache_enabled', True)) and not args.no_cache

    con = connect(DB_PATH)
    init_db(con)
    retailer_ids = upsert_retailers(con, config['retailers'])
    retailer_id = retailer_ids[args.retailer]
    ws_retailer_id = retailer_ids['warehousestationery']
    run_id = create_run(con, notes='Tavily search-based WS candidate matching; no direct WS page fetches')
    output: dict[str, object] = {
        'run_id': run_id,
        'cache_read_enabled': use_cache,
        'max_products': max_products,
        'queries': 0,
        'cache_hits': 0,
        'credits_reported': 0.0,
        'credits_estimated': 0.0,
        'search_products_stored': 0,
        'errors': [],
    }
    status = 'completed'
    notes: list[str] = []
    try:
        manual = import_manual_ws_csv(con, run_id, ws_retailer_id, BASE_DIR / str(config['ws_candidates']['manual_csv_path']))
        output['manual_csv'] = manual
        products = competitor_products(con, retailer_id, max_products)
        output['competitor_products'] = len(products)
        cache_dir = DATA_DIR / 'tavily' / 'cache'
        sitemap_urls = load_cached_sitemap_urls(DATA_DIR / 'sitemaps' / 'warehousestationery')
        output['cached_sitemap_product_urls'] = len(sitemap_urls)
        run_dir = DATA_DIR / 'tavily' / f'run_{run_id}'
        query_log = []
        candidate_map: dict[int, list[int]] = {}
        current_search_ids: set[int] = set()
        for comp in products:
            q1, q2 = build_search_queries(comp['name'], comp['brand'])
            queries = [q1]
            if q2 != q1 and max_queries > 1:
                queries.append(q2)
            stored_urls: set[str] = set()
            stored_count = 0
            product_query_count = 0
            for query_number, query in enumerate(queries, start=1):
                if query_number > max_queries:
                    break
                product_query_count += 1
                response = tavily_search(
                    query,
                    env['TAVILY_API_KEY'],
                    cache_dir,
                    use_cache=use_cache,
                    timeout=int(tavily_cfg.get('timeout_seconds', 30)),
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
                    stored_id = store_search_result(con, run_id, ws_retailer_id, comp, query, query_number, result, response.get("results") or [])
                    current_search_ids.add(int(stored_id))
                    candidate_map.setdefault(int(comp['id']), []).append(int(stored_id))
                    stored_urls.add(url)
                    stored_count += 1
                    output['search_products_stored'] += 1
                # Query 2 is only needed when query 1 yielded no usable WS product result
                # or no usable price. It is not merely a second query for redundancy.
                if (results or mention_results) and (has_usable_price(results, response.get("results") or []) or mention_results):
                    break
            if product_query_count == 0:
                output['errors'].append({'competitor_product_id': int(comp['id']), 'error': 'no query generated'})
        output['query_log'] = query_log
        output['unique_search_products'] = len(current_search_ids)
        manual_ids = {int(row[0]) for row in con.execute("SELECT id FROM products WHERE retailer_id=? AND source='manual_csv'", (ws_retailer_id,))}
        include_manual = bool(config.get('llm_judge', {}).get('include_manual_csv_in_pool', False)) or args.include_manual_in_pool
        use_llm = bool(config.get('llm_judge', {}).get('enabled', False)) and not args.rule_only
        # Match against every accumulated WS search product, not only this
        # week's query results. Re-seen URLs are updated in place, preserving
        # the freshest source_date for that URL.
        historical_search_ids = {
            int(row[0]) for row in con.execute(
                "SELECT id FROM products WHERE retailer_id=? AND source='search'", (ws_retailer_id,)
            )
        }
        match_pool_ids = historical_search_ids | manual_ids if include_manual else set(historical_search_ids)
        match_summary = run_matching(
            con, run_id, retailer_id, ws_retailer_id, config,
            {int(row["id"]) for row in products}, match_pool_ids,
            env=env, data_dir=DATA_DIR, use_llm_judge=use_llm,
            candidate_map=None,
        )
        output['llm_judge_enabled'] = use_llm
        output['manual_csv_in_candidate_pool'] = include_manual
        output['matching'] = match_summary
        output['ground_truth_evaluation'] = evaluate_ground_truth(con, run_id, retailer_id, ws_retailer_id)
        output['manual_search_price_comparison'] = compare_manual_search_prices(con, ws_retailer_id, current_search_ids)
        finish_run(con, run_id, status, '; '.join(notes)[:2000])
        print(json.dumps(output, indent=2, ensure_ascii=False))
        return 0
    except Exception as e:
        finish_run(con, run_id, 'failed', f'{type(e).__name__}: {str(e)[:500]}')
        raise


if __name__ == '__main__':
    raise SystemExit(main())
