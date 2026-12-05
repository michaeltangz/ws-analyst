from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.config import DATA_DIR, DB_PATH, load_config, load_environment
from ws_analyst.db import connect, create_run, finish_run, init_db, upsert_retailers
from ws_analyst.matching import run_matching
from ws_analyst.search_ws import build_product_query_variants, load_cached_sitemap_urls, store_sitemap_candidate
from ws_analyst.ws_candidates import select_ws_candidates_for_queries


def replay(pass_number: int, db_path: str | None = None) -> dict:
    config = load_config()
    env = load_environment()
    replay_db = Path(f'/tmp/ws_m5_offline_replay_pass{pass_number}.sqlite')
    shutil.copyfile(Path(db_path) if db_path else DB_PATH, replay_db)
    con = connect(replay_db)
    init_db(con)
    retailer_ids = upsert_retailers(con, config['retailers'])
    competitor_retailer_id = retailer_ids['officemax']
    ws_retailer_id = retailer_ids['warehousestationery']
    run_id = create_run(con, f'M5 offline ontology replay pass {pass_number}')
    data_dir = DATA_DIR / 'm5_replay' / f'pass{pass_number}'
    data_dir.mkdir(parents=True, exist_ok=True)

    competitors = list(con.execute(
        'SELECT * FROM products WHERE retailer_id=? ORDER BY id', (competitor_retailer_id,)
    ))
    competitor_ids = {int(row['id']) for row in competitors}
    sitemap_urls = load_cached_sitemap_urls(DATA_DIR / 'sitemaps' / 'warehousestationery')
    candidate_map: dict[int, list[int]] = {}
    for comp in competitors:
        query_variants = build_product_query_variants(comp['name'], comp['brand'])
        selected = select_ws_candidates_for_queries(comp['name'], query_variants, sitemap_urls, limit=8)
        ids: list[int] = []
        for rank, (url, relevance) in enumerate(selected, start=1):
            stored_id = store_sitemap_candidate(con, run_id, ws_retailer_id, comp, url, query_variants[0], rank, relevance)
            ids.append(int(stored_id))
        candidate_map[int(comp['id'])] = list(dict.fromkeys(ids))

    match_pool_ids = {
        int(row[0]) for row in con.execute(
            "SELECT id FROM products WHERE retailer_id=? AND source='search'", (ws_retailer_id,)
        )
    }
    summary = run_matching(
        con, run_id, competitor_retailer_id, ws_retailer_id, config,
        competitor_ids, match_pool_ids, env=env, data_dir=data_dir,
        use_llm_judge=True, candidate_map=candidate_map,
    )
    finish_run(con, run_id, 'completed', 'M5 offline ontology replay')

    usage = con.execute(
        """
        SELECT COUNT(*), COALESCE(SUM(input_tokens+output_tokens+COALESCE(reasoning_tokens,0)),0), COALESCE(SUM(cost_usd),0)
        FROM llm_calls WHERE run_id=? AND purpose LIKE 'llm_judge%'
        """,
        (run_id,),
    ).fetchone()
    rows = []
    for comp in competitors:
        match = con.execute(
            """
            SELECT pm.*, ws.name AS ws_name, ws.product_url AS ws_url, ws.product_code AS ws_product_code
            FROM product_matches pm
            LEFT JOIN products ws ON ws.id=pm.ws_product_id
            WHERE pm.run_id=? AND pm.competitor_product_id=?
            ORDER BY pm.id DESC LIMIT 1
            """,
            (run_id, int(comp['id'])),
        ).fetchone()
        rows.append({
            'competitor_product_id': int(comp['id']),
            'competitor_name': comp['name'],
            'candidate_pool_size': len(candidate_map.get(int(comp['id']), [])),
            'new': {
                'status': match['status'] if match else None,
                'confidence': match['confidence'] if match else None,
                'ws_name': match['ws_name'] if match else None,
                'ws_url': match['ws_url'] if match else None,
                'llm_reason': match['llm_reason'] if match else None,
                'evidence': match['evidence'] if match else None,
                'ontology_category': match['ontology_category'] if match else None,
                'ontology_status': match['ontology_status'] if match else None,
                'ontology_reasons': json.loads(match['ontology_reasons_json'] or '[]') if match else [],
                'ontology_notes': json.loads(match['ontology_notes_json'] or '[]') if match else [],
            },
        })
    artifact = {
        'run_id': run_id,
        'pass': pass_number,
        'summary': summary,
        'llm_usage': {'requests': int(usage[0]), 'tokens': int(usage[1]), 'cost': float(usage[2])},
        'rows': rows,
        'network_scope': 'offline replay: cached sitemap and copied SQLite only; no retailer/Tavily fetches; LLM judge calls only',
    }
    out = DATA_DIR / 'evals' / f'matcher_m5_ontology_pass{pass_number}_run_{run_id}.json'
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(artifact, ensure_ascii=False, indent=2), encoding='utf-8')
    con.close()
    print(json.dumps({'artifact': str(out), 'run_id': run_id, 'summary': summary, 'llm_usage': artifact['llm_usage']}, indent=2))
    return artifact


def main() -> int:
    parser = argparse.ArgumentParser(description='Offline 25-row matcher replay using cached WS sitemap data')
    parser.add_argument('--pass-number', type=int, required=True)
    parser.add_argument('--db-path', default=None, help='optional saved SQLite snapshot to copy before replay')
    args = parser.parse_args()
    replay(args.pass_number, args.db_path)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
