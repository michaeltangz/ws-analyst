#!/usr/bin/env python3
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from repair_officemax_price_normalization import load_saved_product_evidence
from ws_analyst.config import DB_PATH
from ws_analyst.db import connect, init_db
from ws_analyst.extraction import normalize_name_for_price_match
from ws_analyst.matching import match_details


def main() -> int:
    evidence = load_saved_product_evidence()
    con = connect(DB_PATH)
    init_db(con)
    rows = list(con.execute(
        '''SELECT pm.id match_id, pm.run_id, pm.match_type, pm.competitor_price_incl_gst, pm.ws_price_incl_gst,
                  pm.shelf_price_delta, pm.shelf_price_pct_delta, pm.competitor_unit_price, pm.ws_unit_price,
                  pm.unit_type, pm.unit_price_delta,
                  c.id competitor_id, c.name competitor_name, c.price competitor_product_price, c.source competitor_source,
                  w.id ws_id, w.name ws_name, w.price ws_product_price, w.source ws_source
           FROM product_matches pm
           JOIN products c ON c.id=pm.competitor_product_id
           JOIN products w ON w.id=pm.ws_product_id
           WHERE pm.run_id=18 AND pm.status='auto_matched'
           ORDER BY pm.id'''
    ))
    output = []
    changed = 0
    with con:
        for row in rows:
            key = normalize_name_for_price_match(row['competitor_name'])
            html = evidence.get(key, {})
            inc = html.get('price_incl_gst')
            ex = html.get('price_ex_gst')
            comp_before = row['competitor_price_incl_gst']
            if inc is not None and abs(float(row['competitor_product_price']) - float(inc)) < 0.011:
                comp_price = float(inc)
            else:
                comp_price = float(row['competitor_product_price']) if row['competitor_product_price'] is not None else None
            comp = {'price': comp_price, 'name': row['competitor_name'], 'brand': 'OfficeMax'}
            ws = {'price': row['ws_product_price'], 'name': row['ws_name'], 'brand': None, 'source': row['ws_source'], 'source_metadata_json': '{}'}
            details = match_details(comp, ws, row['match_type'])
            before = {
                'competitor_price': comp_before,
                'shelf_delta': row['shelf_price_delta'],
                'shelf_pct_delta': row['shelf_price_pct_delta'],
                'competitor_unit_price': row['competitor_unit_price'],
                'unit_delta': row['unit_price_delta'],
                'unit_type': row['unit_type'],
            }
            after = {
                'competitor_price': details['competitor_price_incl_gst'],
                'shelf_delta': details['shelf_price_delta'],
                'shelf_pct_delta': details['shelf_price_pct_delta'],
                'competitor_unit_price': details['competitor_unit_price'],
                'unit_delta': details['unit_price_delta'],
                'unit_type': details['unit_type'],
            }
            updates = [comp_before != after['competitor_price'], row['shelf_price_delta'] != after['shelf_delta'], row['shelf_price_pct_delta'] != after['shelf_pct_delta'], row['competitor_unit_price'] != after['competitor_unit_price'], row['unit_price_delta'] != after['unit_delta']]
            if any(updates):
                changed += 1
            con.execute(
                '''UPDATE product_matches SET competitor_price_incl_gst=?, shelf_price_delta=?, shelf_price_pct_delta=?,
                   competitor_unit_price=?, ws_unit_price=?, unit_type=?, unit_price_delta=? WHERE id=?''',
                (after['competitor_price'], after['shelf_delta'], after['shelf_pct_delta'], after['competitor_unit_price'], details['ws_unit_price'], after['unit_type'], after['unit_delta'], row['match_id']),
            )
            output.append({
                'match_id': row['match_id'],
                'product': row['competitor_name'],
                'ws_product': row['ws_name'],
                'competitor_source': row['competitor_source'],
                'html_price_incl_gst': inc,
                'html_price_ex_gst': ex,
                'comparison_used_ex_gst': bool(ex is not None and comp_before is not None and abs(float(comp_before) - float(ex)) < 0.011 and (inc is None or abs(float(comp_before) - float(inc)) >= 0.011)),
                'before': before,
                'after': after,
                'changed': any(updates),
            })
    report = Path('/home/analyst/ws-analyst/data/price_gap_gst_recompute.json')
    report.write_text(json.dumps({'run_id': 18, 'rows': output, 'rows_changed': changed}, indent=2), encoding='utf-8')
    print(json.dumps({'report': str(report), 'rows': len(output), 'rows_changed': changed}, indent=2))
    con.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
