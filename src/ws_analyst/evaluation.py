from __future__ import annotations

import json
import re
import sqlite3
from typing import Any


def canonical_url(url: str | None) -> str | None:
    if not url:
        return None
    return url.split('?', 1)[0].rstrip('/').lower()


def norm_text(value: str | None) -> str:
    return re.sub(r'[^a-z0-9]+', '', (value or '').lower())


def same_physical_product(a: sqlite3.Row | None, b: sqlite3.Row | None) -> bool:
    if a is None or b is None:
        return False
    if int(a['id']) == int(b['id']):
        return True
    if a['gtin13'] and b['gtin13'] and a['gtin13'] == b['gtin13']:
        return True
    url_a = canonical_url(a['product_url'])
    url_b = canonical_url(b['product_url'])
    return bool(url_a and url_b and url_a == url_b)


def manual_truth_links(
    con: sqlite3.Connection,
    competitor_retailer_id: int,
    ws_retailer_id: int,
) -> list[dict[str, Any]]:
    competitors = list(con.execute('SELECT * FROM products WHERE retailer_id=?', (competitor_retailer_id,)))
    by_id = {int(row['id']): row for row in competitors}
    by_name = {norm_text(row['name']): row for row in competitors}
    manual_rows = list(con.execute("SELECT * FROM products WHERE retailer_id=? AND source='manual_csv'", (ws_retailer_id,)))
    links: list[dict[str, Any]] = []
    errors: list[str] = []
    for manual in manual_rows:
        try:
            metadata = json.loads(manual['source_metadata_json'] or '{}')
        except Exception:
            metadata = {}
        comp = None
        raw_id = metadata.get('competitor_product_id')
        if raw_id:
            try:
                comp = by_id.get(int(raw_id))
            except Exception:
                comp = None
        if comp is None and metadata.get('competitor_name'):
            comp = by_name.get(norm_text(str(metadata.get('competitor_name'))))
        if comp is None:
            errors.append(f"manual_product_{int(manual['id'])}:missing_or_unmatched_competitor_link")
            continue
        links.append({'competitor': comp, 'manual': manual})
    return links


def evaluate_ground_truth(
    con: sqlite3.Connection,
    run_id: int,
    competitor_retailer_id: int,
    ws_retailer_id: int,
) -> dict[str, Any]:
    links = manual_truth_links(con, competitor_retailer_id, ws_retailer_id)
    matches = {
        int(row['competitor_product_id']): row
        for row in con.execute('SELECT * FROM product_matches WHERE run_id=?', (run_id,))
    }
    product_by_id = {
        int(row['id']): row
        for row in con.execute('SELECT * FROM products WHERE retailer_id IN (?, ?)', (competitor_retailer_id, ws_retailer_id))
    }
    result: dict[str, Any] = {
        'linked_rows': len(links),
        'missing_match_row': 0,
        'llm': {'correct': 0, 'accepted_wrong': 0, 'not_accepted': 0, 'no_selection': 0},
        'rule': {'correct': 0, 'accepted_wrong': 0, 'not_accepted': 0, 'no_selection': 0},
        'agreement': {'both_correct': 0, 'llm_correct_rule_wrong': 0, 'rule_correct_llm_wrong': 0, 'both_wrong': 0},
        'rows': [],
        'unlinked_manual_rows': 0,
    }
    all_manual = list(con.execute("SELECT id FROM products WHERE retailer_id=? AND source='manual_csv'", (ws_retailer_id,)))
    result['unlinked_manual_rows'] = max(0, len(all_manual) - len(links))
    for link in links:
        comp = link['competitor']
        truth = link['manual']
        match = matches.get(int(comp['id']))
        row_out: dict[str, Any] = {
            'competitor_product_id': int(comp['id']),
            'competitor_name': comp['name'],
            'manual_ws_product_id': int(truth['id']),
            'manual_ws_name': truth['name'],
        }
        if match is None:
            result['missing_match_row'] += 1
            row_out['error'] = 'missing match row'
            result['rows'].append(row_out)
            continue
        outcomes = {}
        for label, id_column, status_column in [
            ('llm', 'ws_product_id', 'status'),
            ('rule', 'rule_ws_product_id', 'rule_status'),
        ]:
            selected_id = match[id_column]
            status = match[status_column] or 'no_match'
            selected = product_by_id.get(int(selected_id)) if selected_id is not None else None
            accepted = status in {'auto_matched', 'manual_review'}
            correct = accepted and same_physical_product(selected, truth)
            if correct:
                outcome = 'correct'
                result[label]['correct'] += 1
            elif accepted:
                outcome = 'accepted_wrong'
                result[label]['accepted_wrong'] += 1
            elif selected is None:
                outcome = 'no_selection'
                result[label]['no_selection'] += 1
            else:
                outcome = 'not_accepted'
                result[label]['not_accepted'] += 1
            outcomes[label] = {'correct': correct, 'outcome': outcome, 'selected_id': selected_id, 'status': status}
        if outcomes['llm']['correct'] and outcomes['rule']['correct']:
            result['agreement']['both_correct'] += 1
        elif outcomes['llm']['correct']:
            result['agreement']['llm_correct_rule_wrong'] += 1
        elif outcomes['rule']['correct']:
            result['agreement']['rule_correct_llm_wrong'] += 1
        else:
            result['agreement']['both_wrong'] += 1
        row_out.update(outcomes)
        result['rows'].append(row_out)
    return result
