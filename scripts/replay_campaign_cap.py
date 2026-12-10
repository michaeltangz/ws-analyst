from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.campaigns import annotate_campaign_products, product_identity_keys
from ws_analyst.config import DATA_DIR, DB_PATH


def connect_readonly(db_path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f'file:{db_path.resolve()}?mode=ro', uri=True)
    con.row_factory = sqlite3.Row
    return con


def replay(run_id: int, db_path: Path = DB_PATH, max_new_products: int = 40) -> dict:
    """Replay campaign-cap selection from saved campaign rows only; no network or LLM use."""
    con = connect_readonly(db_path)
    base_keys: set[str] = set()
    for row in con.execute(
        """
        SELECT DISTINCT product_url FROM promotions
        WHERE run_id=? AND surface='promotions_page' AND product_url IS NOT NULL
        ORDER BY id
        """,
        (run_id,),
    ):
        base_keys.update(product_identity_keys(row['product_url']))

    campaigns: list[dict] = []
    for page in con.execute(
        'SELECT * FROM campaign_pages WHERE run_id=? ORDER BY COALESCE(campaign_order,999),id',
        (run_id,),
    ):
        cards = [
            dict(row) for row in con.execute(
                """
                SELECT * FROM campaign_product_links
                WHERE run_id=? AND campaign_page_id=?
                ORDER BY position_index,id
                """,
                (run_id, page['id']),
            )
        ]
        campaigns.append({
            'campaign_order': page['campaign_order'],
            'campaign_page_id': page['id'],
            'campaign_name': page['campaign_name'],
            'capture_status': page['capture_status'],
            'cards': cards,
        })

    replay_rows, replay_stats = annotate_campaign_products(campaigns, base_keys, max_new_products=max_new_products)

    original_by_key: dict[str, dict] = {}
    for campaign in campaigns:
        for row in campaign['cards']:
            if int(row.get('is_new_unique') or 0):
                original_by_key[row['dedupe_key']] = row

    original_stats = {
        'captured': 0,
        'compared': 0,
        'captured_not_compared': 0,
        'new_unique': len(original_by_key),
        'selected_new_unique': sum(1 for row in original_by_key.values() if row['compare_status'] == 'compared'),
        'new_unique_captured_not_compared': sum(1 for row in original_by_key.values() if row['compare_status'] == 'captured_not_compared'),
    }
    for campaign in campaigns:
        for row in campaign['cards']:
            original_stats['captured'] += 1
            original_stats[row['compare_status']] += 1

    replay_first_rows = [row for row in replay_rows if int(row.get('is_new_unique') or 0)]
    selected_rows = [row for row in replay_first_rows if row['compare_status'] == 'compared']
    selected_rows.sort(key=lambda row: int(row.get('round_robin_selection_rank') or 9999))
    selected_details = []
    for row in selected_rows:
        original = original_by_key.get(row['dedupe_key'], {})
        campaign = next((x for x in campaigns if x['campaign_page_id'] == row['campaign_page_id']), {})
        selected_details.append({
            'selection_rank': row.get('round_robin_selection_rank'),
            'campaign_order': row.get('campaign_order'),
            'campaign_name': campaign.get('campaign_name'),
            'card_position': row.get('position_index'),
            'product_name': row.get('product_name'),
            'product_url': row.get('canonical_product_url') or row.get('product_url'),
            'dedupe_key': row.get('dedupe_key'),
            'originally_selected': bool(original.get('compare_status') == 'compared'),
            'selection_changed': not bool(original.get('compare_status') == 'compared'),
        })

    per_campaign = []
    for campaign in campaigns:
        first_rows = [row for row in replay_rows if row['campaign_page_id'] == campaign['campaign_page_id'] and int(row.get('is_new_unique') or 0)]
        original_first = [row for row in campaign['cards'] if int(row.get('is_new_unique') or 0)]
        replay_selected = [row for row in first_rows if row['compare_status'] == 'compared']
        original_selected = [row for row in original_first if row['compare_status'] == 'compared']
        replay_keys = {row['dedupe_key'] for row in replay_selected}
        original_keys = {row['dedupe_key'] for row in original_selected}
        per_campaign.append({
            'campaign_order': campaign['campaign_order'],
            'campaign_name': campaign['campaign_name'],
            'capture_status': campaign['capture_status'],
            'cards_captured': len(campaign['cards']),
            'eligible_new_unique': len(first_rows),
            'original_selected_new_unique': len(original_selected),
            'round_robin_selected_new_unique': len(replay_selected),
            'round_robin_new_unique_captured_not_compared': len(first_rows) - len(replay_selected),
            'newly_selected_by_round_robin': len(replay_keys - original_keys),
            'no_longer_selected': len(original_keys - replay_keys),
            'selected_positions': [row['position_index'] for row in sorted(replay_selected, key=lambda x: int(x.get('round_robin_selection_rank') or 9999))],
        })

    original_keys = {key for key, row in original_by_key.items() if row['compare_status'] == 'compared'}
    replay_keys = {row['dedupe_key'] for row in replay_first_rows if row['compare_status'] == 'compared'}
    artifact = {
        'run_id': run_id,
        'replay_type': 'round_robin_campaign_cap_offline_replay',
        'network_scope': 'saved SQLite rows only; no OfficeMax/WS/Tavily fetching and no LLM calls',
        'max_new_products': max_new_products,
        'base_promotions_product_urls': len({key for key in base_keys if key.startswith('url:')}),
        'original_stats': original_stats,
        'round_robin_stats': replay_stats,
        'selection_overlap': {
            'both_selected': len(original_keys & replay_keys),
            'original_only': len(original_keys - replay_keys),
            'round_robin_only': len(replay_keys - original_keys),
        },
        'per_campaign': per_campaign,
        'selected_products': selected_details,
    }
    out = DATA_DIR / 'evals' / f'run{run_id}_round_robin_cap_replay.json'
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(artifact, ensure_ascii=False, indent=2), encoding='utf-8')
    artifact['artifact_path'] = str(out)
    return artifact


def main() -> int:
    parser = argparse.ArgumentParser(description='Offline replay of fair round-robin campaign cap selection')
    parser.add_argument('--run-id', type=int, default=46)
    parser.add_argument('--db-path', type=Path, default=DB_PATH)
    parser.add_argument('--max-new-products', type=int, default=40)
    args = parser.parse_args()
    artifact = replay(args.run_id, args.db_path, args.max_new_products)
    print(json.dumps({
        'artifact': artifact['artifact_path'],
        'round_robin_stats': artifact['round_robin_stats'],
        'selection_overlap': artifact['selection_overlap'],
        'per_campaign': artifact['per_campaign'],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
