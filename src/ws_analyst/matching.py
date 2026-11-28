from __future__ import annotations

import difflib
import re
import sqlite3
from typing import Any

from .db import insert_product_match


def norm_text(value: str | None) -> str:
    return re.sub(r'[^a-z0-9]+', '', (value or '').lower())


def name_tokens(value: str | None) -> set[str]:
    tokens = set(re.findall(r'[a-z0-9]+', (value or '').lower()))
    stop = {'the', 'and', 'for', 'with', 'pack', 'each', 'box', 'new', 'nz'}
    return {t for t in tokens if len(t) > 1 and t not in stop}


def name_similarity(a: str | None, b: str | None, brand_a: str | None = None, brand_b: str | None = None) -> float:
    ta, tb = name_tokens(a), name_tokens(b)
    if not ta or not tb:
        return 0.0
    jaccard = len(ta & tb) / len(ta | tb)
    seq = difflib.SequenceMatcher(None, ' '.join(sorted(ta)), ' '.join(sorted(tb))).ratio()
    score = (jaccard * 0.55) + (seq * 0.45)
    if brand_a and brand_b and norm_text(brand_a) == norm_text(brand_b):
        score = min(1.0, score + 0.08)
    elif brand_a and brand_b and norm_text(brand_a) != norm_text(brand_b):
        score = max(0.0, score - 0.10)
    return round(score, 4)


def rows_for_retailer(con: sqlite3.Connection, retailer_id: int) -> list[sqlite3.Row]:
    return list(con.execute('SELECT * FROM products WHERE retailer_id=? ORDER BY id', (retailer_id,)))


def exact_barcode_match(comp: sqlite3.Row, ws_rows: list[sqlite3.Row]) -> sqlite3.Row | None:
    gtin = comp['gtin13']
    if not gtin:
        return None
    for row in ws_rows:
        if row['gtin13'] and row['gtin13'] == gtin:
            return row
    return None


def exact_mpn_match(comp: sqlite3.Row, ws_rows: list[sqlite3.Row]) -> sqlite3.Row | None:
    brand = norm_text(comp['brand'])
    mpn = norm_text(comp['mpn'])
    if not brand or not mpn:
        return None
    for row in ws_rows:
        if norm_text(row['brand']) == brand and norm_text(row['mpn']) == mpn:
            return row
    return None


def best_name_matches(comp: sqlite3.Row, ws_rows: list[sqlite3.Row]) -> list[tuple[sqlite3.Row, float]]:
    scored = [
        (row, name_similarity(comp['name'], row['name'], comp['brand'], row['brand']))
        for row in ws_rows
    ]
    scored.sort(key=lambda item: item[1], reverse=True)
    return scored


def insert_no_source_match(con: sqlite3.Connection, run_id: int, comp: sqlite3.Row) -> None:
    insert_product_match(
        con, run_id, int(comp['id']), None, 'name', 0.0, 'no_ws_source',
        'No WS product source was available; automated WS fetching was blocked/unavailable and no manual CSV rows matched.',
    )


def run_matching(
    con: sqlite3.Connection,
    run_id: int,
    competitor_retailer_id: int,
    ws_retailer_id: int,
    config: dict[str, Any],
) -> dict[str, Any]:
    match_cfg = config['matching']
    auto_threshold = float(match_cfg['auto_threshold'])
    review_threshold = float(match_cfg['review_threshold'])
    close_delta = float(match_cfg['close_second_delta'])
    competitors = rows_for_retailer(con, competitor_retailer_id)
    ws_rows = rows_for_retailer(con, ws_retailer_id)
    summary: dict[str, Any] = {'competitor_products': len(competitors), 'ws_products': len(ws_rows), 'inserted': 0, 'auto_matched': 0, 'manual_review': 0, 'no_match': 0, 'no_ws_source': 0}
    for comp in competitors:
        if not ws_rows:
            insert_no_source_match(con, run_id, comp)
            summary['inserted'] += 1
            summary['no_ws_source'] += 1
            continue
        barcode_row = exact_barcode_match(comp, ws_rows)
        if barcode_row is not None:
            insert_product_match(
                con, run_id, int(comp['id']), int(barcode_row['id']), 'barcode', 1.0, 'auto_matched',
                f"Exact normalized GTIN-13 match: {comp['gtin13']}",
            )
            summary['inserted'] += 1
            summary['auto_matched'] += 1
            continue
        mpn_row = exact_mpn_match(comp, ws_rows)
        if mpn_row is not None:
            insert_product_match(
                con, run_id, int(comp['id']), int(mpn_row['id']), 'mpn', 0.95, 'auto_matched',
                'Exact normalized brand + MPN match',
            )
            summary['inserted'] += 1
            summary['auto_matched'] += 1
            continue
        scored = best_name_matches(comp, ws_rows)
        if not scored or scored[0][1] < review_threshold:
            best = scored[0] if scored else (None, 0.0)
            ws_id = int(best[0]['id']) if best[0] is not None else None
            insert_product_match(
                con, run_id, int(comp['id']), ws_id, 'name', float(best[1]), 'no_match',
                f"Best name similarity {best[1]:.3f} is below review threshold {review_threshold:.2f}",
            )
            summary['inserted'] += 1
            summary['no_match'] += 1
            continue
        top_row, top_score = scored[0]
        second_score = scored[1][1] if len(scored) > 1 else 0.0
        close_second = (top_score - second_score) <= close_delta
        if top_score >= auto_threshold and not close_second:
            status = 'auto_matched'
        else:
            status = 'manual_review'
        evidence = (
            f"Name similarity {top_score:.3f}; second-best {second_score:.3f}; "
            f"competitor='{comp['name']}' WS='{top_row['name']}'"
        )
        if close_second:
            evidence += '; close second candidate forced manual review'
        insert_product_match(con, run_id, int(comp['id']), int(top_row['id']), 'name', float(top_score), status, evidence)
        summary['inserted'] += 1
        summary[status] += 1
    return summary
