#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.collector import collect_retailer_pages, collection_urls
from ws_analyst.config import DB_PATH, DATA_DIR, ensure_data_dirs, load_config, load_environment
from ws_analyst.db import connect, create_run, finish_run, init_db, upsert_retailers
from ws_analyst.discovery import discover_retailer_pages


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Run milestone-2 discovery and collection.')
    parser.add_argument('--retailers', default='warehousestationery,officemax')
    parser.add_argument('--skip-discovery', action='store_true')
    parser.add_argument('--skip-collection', action='store_true')
    parser.add_argument('--max-collect-pages', type=int, default=None)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    ensure_data_dirs()
    config = load_config()
    env = load_environment()
    selected = [x.strip() for x in args.retailers.split(',') if x.strip()]
    retailers = config['retailers']
    unknown = [key for key in selected if key not in retailers]
    if unknown:
        raise SystemExit(f'Unknown retailers: {", ".join(unknown)}')

    con = connect(DB_PATH)
    init_db(con)
    retailer_ids = upsert_retailers(con, retailers)
    run_id = create_run(con, notes='milestone2 discovery/collection test')
    output = {'run_id': run_id, 'discovery': [], 'collection': [], 'database': str(DB_PATH)}
    status = 'completed'
    notes: list[str] = []
    try:
        for key in selected:
            site = retailers[key]
            if not site.get('enabled'):
                notes.append(f'{key}: disabled in config')
                continue
            retailer_id = retailer_ids[key]
            if not args.skip_discovery:
                result = discover_retailer_pages(con, run_id, key, retailer_id, site, env, config, DATA_DIR)
                output['discovery'].append(result)
                if result.get('error'):
                    status = 'partial'
                    notes.append(f'{key} discovery: {result["error"]}')
                if result.get('blocked'):
                    status = 'partial'
                    notes.append(f'{key} discovery stopped on block/challenge')

            if not args.skip_collection:
                limit = args.max_collect_pages or int(config['collection']['max_pages_per_site'])
                rows = con.execute(
                    'SELECT url,label FROM discovered_pages WHERE retailer_id=? AND active=1 ORDER BY id LIMIT ?',
                    (retailer_id, max(0, limit - 1)),
                ).fetchall()
                urls = collection_urls(site, rows, limit)
                result = collect_retailer_pages(con, run_id, key, retailer_id, site, urls, DATA_DIR, config)
                result['urls_attempted'] = urls
                output['collection'].append(result)
                if result.get('blocked') or result.get('errors'):
                    status = 'partial'
                    notes.extend(f'{key} collection: {e}' for e in result.get('errors', [])[:5])
        finish_run(con, run_id, status, '; '.join(notes)[:2000])
        output['status'] = status
        output['notes'] = notes
        print(json.dumps(output, indent=2))
        return 0 if status == 'completed' else 2
    except Exception as e:
        finish_run(con, run_id, 'failed', f'{type(e).__name__}: {str(e)[:500]}')
        raise


if __name__ == '__main__':
    raise SystemExit(main())
