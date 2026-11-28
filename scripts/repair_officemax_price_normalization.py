#!/usr/bin/env python3
from __future__ import annotations

import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.config import DATA_DIR, DB_PATH
from ws_analyst.db import connect, init_db, utc_now
from ws_analyst.extraction import (
    extract_embedded_window_products,
    html_has_was_price_evidence,
    money_number,
    normalize_name_for_price_match,
    promo_ribbon_labels,
)

MARKER = 'PRICE_NORMALIZATION_AUDIT:'


def load_saved_product_evidence() -> dict[str, dict]:
    base = DATA_DIR / 'run_5' / 'officemax'
    evidence = {}
    for path in sorted(base.glob('*.html')):
        html = path.read_text(encoding='utf-8', errors='replace')
        embedded = extract_embedded_window_products(html, 1)
        if not embedded:
            continue
        row = embedded[0]
        name = normalize_name_for_price_match(row.get('Description') or '')
        if not name:
            continue
        evidence[name] = {
            'artifact': str(path),
            'product': row.get('Description'),
            'price_incl_gst': money_number(row.get('PriceForOneInc')),
            'price_ex_gst': money_number(row.get('PriceForOneEx')),
            'promo_labels': promo_ribbon_labels(html),
            'was_price_evidence': html_has_was_price_evidence(html),
        }
    return evidence


def main() -> int:
    evidence = load_saved_product_evidence()
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    backup = DB_PATH.with_suffix(f'.pre_price_normalization_{stamp}.sqlite')
    shutil.copy2(DB_PATH, backup)
    con = connect(DB_PATH)
    init_db(con)
    rows = list(con.execute(
        "SELECT * FROM promotions WHERE retailer_id=2 AND run_id IN (4,5) ORDER BY run_id,id"
    ))
    updated = []
    missing = []
    with con:
        for row in rows:
            key = normalize_name_for_price_match(row['product_name'])
            item = evidence.get(key)
            if item is None or item['price_incl_gst'] is None:
                missing.append({'id': row['id'], 'product': row['product_name']})
                continue
            labels = item['promo_labels']
            audit = {
                'artifact': item['artifact'],
                'original_regular_price': row['regular_price'],
                'original_sale_price': row['sale_price'],
                'original_discount_percent': row['discount_percent'],
                'html_price_incl_gst': item['price_incl_gst'],
                'html_price_ex_gst': item['price_ex_gst'],
                'was_price_evidence': item['was_price_evidence'],
                'promo_labels': labels,
                'decision': 'inc/ex GST pair is one selling price, not a was/now discount; sale_price normalized to inc GST and discount cleared',
            }
            prior = (row['evidence_text'] or '').split(MARKER, 1)[0].rstrip()
            new_evidence = prior + '\n' + MARKER + json.dumps(audit, ensure_ascii=False, sort_keys=True)
            con.execute(
                '''UPDATE promotions SET regular_price=NULL, sale_price=?, discount_text=NULL,
                   discount_percent=NULL, promo_text=?, promo_label=?, evidence_text=? WHERE id=?''',
                (item['price_incl_gst'], ', '.join(labels) if labels else row['promo_text'], ', '.join(labels) if labels else None, new_evidence, row['id']),
            )
            updated.append({
                'id': row['id'], 'run_id': row['run_id'], 'product': row['product_name'],
                'old': [row['regular_price'], row['sale_price'], row['discount_percent']],
                'new_sale_incl_gst': item['price_incl_gst'], 'promo_labels': labels,
            })
    print(json.dumps({'backup': str(backup), 'updated': len(updated), 'missing': missing, 'sample': updated[:5], 'updated_at': utc_now()}, indent=2))
    con.close()
    return 0 if not missing else 2


if __name__ == '__main__':
    raise SystemExit(main())
