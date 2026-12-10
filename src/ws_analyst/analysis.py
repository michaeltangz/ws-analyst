from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, ValidationError, model_validator

from .db import utc_now
from .agent_contracts import ReviewerInput, ReviewResult, WriterInput, review_result_type_for
from .agent_runtime import run_structured_agent

NZ_TZ = ZoneInfo('Pacific/Auckland')
PREPARED_BY = 'AI Competitor Analyst (draft for manager review)'


def ensure_schema(con: sqlite3.Connection) -> None:
    con.execute('''CREATE TABLE IF NOT EXISTS analysis_results(
        id INTEGER PRIMARY KEY, run_id INTEGER, metric_type TEXT, segment TEXT,
        value_json TEXT, seasonal_flags TEXT, created_at TEXT)''')
    con.execute('''CREATE TABLE IF NOT EXISTS findings(
        id INTEGER PRIMARY KEY, run_id INTEGER, competitor_product_id INTEGER, ws_product_id INTEGER,
        kind TEXT, severity TEXT, title TEXT, value_json TEXT, evidence_json TEXT, created_at TEXT)''')
    con.execute('''CREATE TABLE IF NOT EXISTS reports(
        id INTEGER PRIMARY KEY, run_id INTEGER, report_type TEXT, markdown_path TEXT,
        model TEXT, status TEXT, cost_usd REAL, created_at TEXT)''')
    con.commit()


def seasonal(day) -> list[str]:
    md = day.strftime('%m-%d')
    flags = []
    if '11-20' <= md <= '12-31':
        flags.append('black_friday_christmas')
    if '01-10' <= md <= '02-15':
        flags.append('back_to_school')
    return flags


def add_find(con, run_id, cid, wid, kind, severity, title, value, evidence) -> None:
    con.execute(
        'INSERT INTO findings(run_id,competitor_product_id,ws_product_id,kind,severity,title,value_json,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)',
        (run_id, cid, wid, kind, severity, title, json.dumps(value, ensure_ascii=False), json.dumps(evidence, ensure_ascii=False), utc_now()),
    )


def normalize_text(value: str | None) -> str:
    return re.sub(r'\s+', ' ', (value or '').strip().lower())


def normalize_category(product_type: str | None, product_name: str | None = None) -> str:
    text = normalize_text(f'{product_type or ""} {product_name or ""}')
    if 'foldback' in text or re.search(r'\bclips?\b', text):
        return 'foldback clips'
    if 'packaging tape' in text or re.search(r'\btape\b', text):
        return 'packaging tape'
    if 'porcelain' in text and 'whiteboard' in text:
        return 'porcelain whiteboards'
    if 'acrylic' in text and 'whiteboard' in text:
        return 'acrylic whiteboards'
    if 'memo cube' in text:
        return 'memo cubes'
    if 'paper cup' in text or re.search(r'\bcups?\b', text):
        return 'cups'
    return normalize_text(product_type) or 'unknown'


def unit_label(category: str, unit_type: str | None, basis: str) -> str:
    if basis == 'shelf':
        return 'shelf price'
    if unit_type == 'metre':
        return '$/m'
    if category == 'foldback clips' and unit_type == 'item':
        return '$/clip'
    if unit_type == 'item':
        return '$/item'
    if unit_type:
        return f'$/{unit_type}'
    return 'unknown unit'


def signed_mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 4) if values else None


def range_scope_for_product(product: str | None) -> str:
    """Whether a gap is inside WSL's stationery/office/school/art/packaging scope."""
    text = normalize_text(product)
    outside_terms = (
        'paper cup', 'hot cup', 'disposable cup', 'cafe', 'catering', 'first aid', 'safety',
        'furniture', 'chair', 'desk', 'technology', 'laptop', 'computer', 'monitor', 'printer',
        'cleaning', 'hygiene', 'hand towel', 'soap', 'wine', 'beer', 'ham',
    )
    if any(term in text for term in outside_terms):
        return 'outside_our_range'
    return 'in_scope'


def with_range_scope(product: str | None, item: dict[str, Any]) -> dict[str, Any]:
    item['range_scope'] = range_scope_for_product(product)
    return item


def material_only_alternative(product_type: str | None, reason: str | None) -> bool:
    text = normalize_text(f'{product_type or ""} {reason or ""}')
    return 'acrylic' in text and 'glass' in text and ('material' in text or 'construction' in text)


def manual_review_reason(evidence: str | None, confidence: float | None = None, llm_reason: str | None = None) -> str:
    text = evidence or ''
    if 'search result had no price' in text and 'product-page JSON-LD price refreshed at ' in text:
        return 'Manual review was triggered because the search snippet had no usable WSL price; a product-page JSON-LD price is now stored, but the row remains manual_review pending review; this was not caused by the close-second rule.'
    if 'search result had no price' in text:
        return 'Manual review because the search result had no usable WSL price; this was not caused by the close-second rule.'
    if 'close second candidate' in text:
        return 'Manual review because the deterministic rule matcher had a close second candidate.'
    if 'search price was ambiguous' in text:
        return 'Manual review because the search-derived WSL price was ambiguous.'
    reason_text = normalize_text(llm_reason)
    if confidence is not None and 0.60 <= confidence < 0.82:
        if any(term in reason_text for term in ('dispenser', 'holder', 'kit', 'mobile stand')):
            return 'Manual review because the LLM confidence was capped below the 0.82 auto threshold for an accessory/inclusion difference.'
        return 'Manual review because the LLM equivalence confidence is below the 0.82 auto threshold.'
    return 'Manual review required by the matching rules.'


def run_metadata(con: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    row = con.execute('SELECT started_at FROM runs WHERE id=?', (run_id,)).fetchone()
    started = datetime.fromisoformat(row['started_at']).astimezone(NZ_TZ)
    week_start = started.date() - timedelta(days=started.weekday())
    return {
        'run_id': run_id,
        'run_started_at_nz': started.isoformat(),
        'run_date_nz': started.date().isoformat(),
        'week_of': week_start.isoformat(),
        'week_of_label': f'{week_start.strftime("%-d %B %Y")} (Pacific/Auckland; run date {started.strftime("%-d %B %Y")})',
        'prepared_by': PREPARED_BY,
    }


def promotion_target_type(evidence_text: str | None) -> str | None:
    match = re.search(r'target_type=([^;]+)', evidence_text or '')
    return match.group(1).strip() if match else None


def is_navigation_or_category_tile(row: sqlite3.Row) -> bool:
    """Homepage tiles that navigate to a category or the promotions index are not pushed offers."""
    if (row['surface'] or '') != 'homepage_tile':
        return False
    text = normalize_text(f"{row['promo_text'] or ''} {row['evidence_text'] or ''} {row['product_name'] or ''}")
    if 'dt hpcategory' in text or 'dt-hpcategory' in (row['promo_text'] or '').lower():
        return True
    return promotion_target_type(row['evidence_text']) == 'promotions_page'


def campaign_capture_summaries(con: sqlite3.Connection, run_id: int, seasonal_flags: list[str] | None = None) -> list[dict[str, Any]]:
    try:
        pages = list(con.execute(
            '''
            SELECT * FROM campaign_pages
            WHERE run_id=?
            ORDER BY COALESCE(campaign_order, 999), id
            ''',
            (run_id,),
        ))
    except sqlite3.Error:
        return []
    summaries: list[dict[str, Any]] = []
    seasonal_excluded = bool(seasonal_flags) and 'black_friday_christmas' in seasonal_flags
    for page in pages:
        compliance_excluded = 'productsearch=specialsondiaries' in ((page['canonical_url'] or '') + ' ' + (page['final_url'] or '')).lower()
        links = list(con.execute(
            '''
            SELECT * FROM campaign_product_links
            WHERE run_id=? AND campaign_page_id=?
            ORDER BY position_index,id
            ''',
            (run_id, page['id']),
        ))
        comparisons: list[dict[str, Any]] = []
        if compliance_excluded:
            links = []
        for link in links:
            if link['compare_status'] != 'compared' or not link['promotion_id']:
                continue
            row = con.execute(
                '''
                SELECT p.product_name,p.product_url,p.product_id,
                       pm.status,pm.shelf_price_delta,pm.shelf_price_pct_delta,
                       pm.unit_price_delta,pm.unit_type,pm.competitor_unit_price,w.name AS ws_name,w.product_url AS ws_url
                FROM promotions p
                LEFT JOIN product_matches pm
                  ON pm.run_id=p.run_id AND pm.competitor_product_id=p.product_id
                LEFT JOIN products w ON w.id=pm.ws_product_id
                WHERE p.id=?
                ''',
                (link['promotion_id'],),
            ).fetchone()
            if not row or not row['product_id'] or row['status'] != 'auto_matched':
                continue
            delta = row['unit_price_delta'] if row['unit_price_delta'] is not None else row['shelf_price_delta']
            if delta is None:
                continue
            pct_delta = row['shelf_price_pct_delta']
            if row['unit_price_delta'] is not None and row['competitor_unit_price']:
                pct_delta = round(100 * float(row['unit_price_delta']) / float(row['competitor_unit_price']), 2)
            comparisons.append({
                'product': row['product_name'],
                'product_url': row['product_url'],
                'ws_candidate': row['ws_name'],
                'ws_url': row['ws_url'],
                'delta': delta,
                'pct_delta': pct_delta,
                'unit_type': row['unit_type'],
                'direction': 'ws_dearer' if delta > 0 else 'ws_cheaper' if delta < 0 else 'equal',
            })
        comparisons.sort(key=lambda x: abs(float(x['pct_delta'] if x['pct_delta'] is not None else x['delta'])), reverse=True)
        summaries.append({
            'campaign_page_id': int(page['id']),
            'campaign_name': page['campaign_name'],
            'url': page['canonical_url'],
            'final_url': page['final_url'],
            'homepage_surface': page['homepage_surface'],
            'homepage_position': page['homepage_position'],
            'capture_status': 'skipped' if compliance_excluded else page['capture_status'],
            'skip_reason': 'robots_disallowed — compliance incident; run data excluded' if compliance_excluded else page['skip_reason'],
            'compliance_excluded': compliance_excluded,
            'products_captured': len(links),
            'new_unique': sum(1 for x in links if int(x['is_new_unique'] or 0)),
            'compared': sum(1 for x in links if x['compare_status'] == 'compared'),
            'captured_not_compared': sum(1 for x in links if x['compare_status'] == 'captured_not_compared'),
            'selected_new_unique': sum(1 for x in links if int(x['is_new_unique'] or 0) and x['compare_status'] == 'compared'),
            'new_unique_captured_not_compared': sum(1 for x in links if int(x['is_new_unique'] or 0) and x['compare_status'] == 'captured_not_compared'),
            'top_comparisons': comparisons[:3],
            'seasonal_baseline_excluded': seasonal_excluded,
        })
    return summaries


def campaign_attributions_by_product_url(con: sqlite3.Connection, run_id: int) -> dict[str, list[str]]:
    try:
        rows = list(con.execute(
            '''
            SELECT l.canonical_product_url,l.product_url,cp.campaign_name,cp.homepage_surface,cp.homepage_position
            FROM campaign_product_links l
            JOIN campaign_pages cp ON cp.id=l.campaign_page_id
            WHERE l.run_id=?
              AND lower(COALESCE(cp.canonical_url,'')) NOT LIKE '%productsearch=specialsondiaries%'
              AND lower(COALESCE(cp.final_url,'')) NOT LIKE '%productsearch=specialsondiaries%'
            ORDER BY cp.campaign_order,cp.id,l.position_index
            ''',
            (run_id,),
        ))
    except sqlite3.Error:
        return {}
    out: dict[str, list[str]] = {}
    for row in rows:
        label = row['campaign_name'] or 'campaign'
        if row['homepage_surface']:
            label += f" ({surface_label(row['homepage_surface'])} #{row['homepage_position'] or 'n/a'})"
        for url in {row['canonical_product_url'] or '', row['product_url'] or ''}:
            key = normalize_text(url)
            if not key:
                continue
            values = out.setdefault(key, [])
            if label not in values:
                values.append(label)
    return out


def merged_promotion_pushes(con: sqlite3.Connection, run_id: int | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    where = 'WHERE run_id=?' if run_id is not None else ''
    params = (run_id,) if run_id is not None else ()
    rows = list(con.execute(
        '''SELECT run_id,product_name,brand,product_url,regular_price,sale_price,discount_percent,discount_text,
                   promo_text,promo_label,start_date,end_date,surface,position_index,evidence_text
            FROM promotions ''' + where + (''' AND ''' if run_id is not None else '''WHERE ''') + '''lower(COALESCE(source_page_url,'')) NOT LIKE '%productsearch=specialsondiaries%' ORDER BY run_id,id''',
        params,
    ))
    merged: dict[str, dict[str, Any]] = {}
    for row in rows:
        if is_navigation_or_category_tile(row):
            continue
        key = normalize_text(row['product_name'])
        if not key:
            continue
        surface = row['surface'] or 'promotions_page'
        item_type = 'campaign' if surface.startswith('homepage_') else 'product'
        # Campaign placements are push evidence even though they do not carry product prices.
        if item_type == 'product' and not row['promo_label']:
            continue
        product_url_key = normalize_text(row['product_url']) if row['product_url'] else ''
        merge_key = (product_url_key or key) if item_type == 'product' else f'{surface}:{row["position_index"] or 0}:{key}'
        item = merged.setdefault(merge_key, {
            'product': row['product_name'], 'regular_price': None, 'sale_price': None,
            'discount_percent': None, 'discount_text': None, 'promo_text': None, 'promo_label': None,
            'start_date': None, 'end_date': None, 'competitor_url': None, 'latest_promotion_run_id': None, 'surface': surface,
            'position_index': row['position_index'], 'item_type': item_type,
            'target_type': promotion_target_type(row['evidence_text']),
        })
        surfaces = item.setdefault('source_surfaces', [])
        if surface not in surfaces:
            surfaces.append(surface)
        item['latest_promotion_run_id'] = int(row['run_id'])
        if row['product_url']:
            item['competitor_url'] = row['product_url']
        duplicate_is_weaker_campaign_row = surface == 'category_promo' and item.get('promo_label')
        if row['sale_price'] is not None and (item['sale_price'] is None or not duplicate_is_weaker_campaign_row):
            item['sale_price'] = row['sale_price']
        if row['regular_price'] is not None and (item['regular_price'] is None or not duplicate_is_weaker_campaign_row):
            item['regular_price'] = row['regular_price']
        if row['discount_percent'] is not None and (item['discount_percent'] is None or not duplicate_is_weaker_campaign_row):
            item['discount_percent'] = row['discount_percent']
        if row['discount_text'] and (not item['discount_text'] or not duplicate_is_weaker_campaign_row):
            item['discount_text'] = row['discount_text']
        if row['promo_text'] and (not item['promo_text'] or not duplicate_is_weaker_campaign_row):
            item['promo_text'] = row['promo_text']
        if row['promo_label'] and (not item['promo_label'] or not duplicate_is_weaker_campaign_row):
            item['promo_label'] = row['promo_label']
        if row['start_date'] and not item['start_date']:
            item['start_date'] = row['start_date']
        if row['end_date'] and not item['end_date']:
            item['end_date'] = row['end_date']
    pushes = []
    for item in merged.values():
        if item['discount_percent'] is None and item['regular_price'] and item['sale_price'] is not None:
            item['discount_percent'] = round((item['regular_price'] - item['sale_price']) / item['regular_price'] * 100, 1)
        pushes.append(item)
    if run_id is not None:
        attributions = campaign_attributions_by_product_url(con, run_id)
        for item in pushes:
            item['source_campaigns'] = attributions.get(normalize_text(item.get('competitor_url')), [])
    deepest = sorted(
        [x for x in pushes if x.get('discount_percent') is not None],
        key=lambda x: x['discount_percent'], reverse=True,
    )[:5]
    return pushes, deepest


def analyze(con: sqlite3.Connection, run_id: int, persist: bool = True) -> dict[str, Any]:
    ensure_schema(con)
    if persist:
        # Analysis rows are generated artifacts. Rebuilding a run replaces them rather
        # than duplicating findings; source product/match/promotion rows are untouched.
        con.execute('DELETE FROM analysis_results WHERE run_id=?', (run_id,))
        con.execute('DELETE FROM findings WHERE run_id=?', (run_id,))
    rows = con.execute('''SELECT pm.*,c.name cn,c.product_url curl,w.name wn,w.product_url wurl,w.evidence_text wev
        FROM product_matches pm JOIN products c ON c.id=pm.competitor_product_id
        LEFT JOIN products w ON w.id=pm.ws_product_id WHERE pm.run_id=? ORDER BY c.id''', (run_id,)).fetchall()
    meta = run_metadata(con, run_id)
    run_day = datetime.fromisoformat(meta['run_date_nz']).date()
    flags = seasonal(run_day)
    pushes, deepest = merged_promotion_pushes(con, run_id)
    promotion_by_url = {
        (row['product_url'] or '').strip(): row
        for row in con.execute(
            'SELECT product_url,discount_text,promo_text FROM promotions WHERE run_id=? AND product_url IS NOT NULL', (run_id,)
        ).fetchall()
        if row['product_url']
    }
    homepage_tile_rows = list(con.execute(
        "SELECT * FROM promotions WHERE run_id=? AND surface='homepage_tile'", (run_id,)
    ))
    excluded_navigation_tile_count = sum(1 for row in homepage_tile_rows if is_navigation_or_category_tile(row))
    out: dict[str, Any] = {
        **meta,
        'prepared_by': PREPARED_BY,
        'seasonal_flags': flags,
        'accepted': 0,
        'needs_checking': [],
        'gaps_confirmed': [],
        'gaps_possible': [],
        'different_material_alternatives': [],
        'price_gaps': [],
        'accepted_without_product_page_price': 0,
        'excluded_navigation_tile_count': excluded_navigation_tile_count,
        'categories': {},
        'pushed_item_count': len(pushes),
        'promotion_pushes': pushes,
        'deepest_discounts_this_week': deepest,
        'trend_metrics': 'n/a — insufficient independent weekly history',
        'hit_score': 'low-confidence/n/a — insufficient independent weekly history',
    }
    for r in rows:
        ev = {'competitor_url': r['curl'], 'ws_url': r['wurl'], 'screenshot': 'unavailable — search evidence', 'llm_response': r['llm_response_path']}
        category = normalize_category(r['llm_product_type'], r['cn'])
        if r['status'] == 'manual_review' and r['ontology_material_alternative']:
            try:
                ontology_reasons = json.loads(r['ontology_reasons_json'] or '[]')
            except Exception:
                ontology_reasons = []
            material_reason = '; '.join(ontology_reasons) or 'explicit surface material differs'
            gap = with_range_scope(r['cn'], {
                'product': r['cn'], 'candidate': r['wn'], 'type': r['llm_product_type'] or r['ontology_category'],
                'reason': f'different surface material requires manual review: {material_reason}',
                'label': 'different-material alternative', 'evidence': ev,
            })
            out['different_material_alternatives'].append(gap)
            if persist:
                add_find(con, run_id, r['competitor_product_id'], r['ws_product_id'], 'different_material_alternative', 'low', r['cn'], gap, ev)
        elif r['status'] == 'manual_review':
            second_candidates = []
            for candidate_id in re.findall(r'candidate\s+(\d+)', r['llm_reason'] or '', flags=re.I):
                if r['ws_product_id'] is not None and int(candidate_id) == int(r['ws_product_id']):
                    continue
                cand = con.execute('SELECT id,name,product_url FROM products WHERE id=?', (int(candidate_id),)).fetchone()
                if cand:
                    second_candidates.append({'id': cand['id'], 'name': cand['name'], 'url': cand['product_url']})
            item = {
                'product': r['cn'], 'candidate': r['wn'], 'confidence': r['confidence'],
                'manual_review_reason': manual_review_reason(r['evidence'], r['confidence'], r['llm_reason']),
                'second_candidates': second_candidates,
                'llm_reason': r['llm_reason'], 'evidence': ev,
            }
            out['needs_checking'].append(item)
        if r['status'] == 'auto_matched':
            out['accepted'] += 1
            if r['price_source'] != 'jsonld':
                out['accepted_without_product_page_price'] += 1
                continue
            basis = 'unit' if r['unit_type'] and r['unit_price_delta'] is not None else 'shelf'
            delta = r['unit_price_delta'] if basis == 'unit' else r['shelf_price_delta']
            pct = None
            if delta is not None:
                if basis == 'shelf':
                    pct = r['shelf_price_pct_delta']
                elif r['competitor_unit_price']:
                    pct = round(100 * r['unit_price_delta'] / r['competitor_unit_price'], 2)
            if delta is not None:
                label = unit_label(category, r['unit_type'], basis)
                direction = 'ws_dearer' if delta > 0 else 'ws_cheaper' if delta < 0 else 'equal'
                promo_row = promotion_by_url.get((r['curl'] or '').strip(), {})
                multi_buy_text = None
                for value in (promo_row['discount_text'] if promo_row else None, promo_row['promo_text'] if promo_row else None):
                    if value and re.search(r'multi\s*buy|buy\s+\d+\+', str(value), re.I):
                        multi_buy_text = str(value)
                        break
                item = {
                    'product': r['cn'], 'ws_candidate': r['wn'], 'category': category,
                    'basis': basis, 'unit_label': label, 'delta': delta, 'pct_delta': pct,
                    'competitor_price_incl_gst': r['competitor_price_incl_gst'],
                    'ws_price_incl_gst': r['ws_price_incl_gst'],
                    'competitor_unit_price': r['competitor_unit_price'],
                    'ws_unit_price': r['ws_unit_price'],
                    'shelf_price_delta': r['shelf_price_delta'],
                    'shelf_price_pct_delta': r['shelf_price_pct_delta'],
                    'multi_buy_text': multi_buy_text,
                    'direction': direction, 'evidence': ev,
                }
                out['price_gaps'].append(item)
                if persist:
                    add_find(con, run_id, r['competitor_product_id'], r['ws_product_id'], 'price_gap', 'info', r['cn'], item, ev)
                cat = out['categories'].setdefault(category, {})
                unit_key = label if basis == 'unit' else 'shelf price'
                group = cat.setdefault(unit_key, {'rows': 0, 'ws_cheaper': 0, 'ws_dearer': 0, 'equal': 0, 'deltas': [], 'pct_deltas': []})
                group['rows'] += 1
                group[direction] += 1
                group['deltas'].append(float(delta))
                if pct is not None:
                    group['pct_deltas'].append(float(pct))
        elif r['status'] == 'no_match':
            evidence_text = r['evidence'] or ''
            deterministic_confirmed_gap = 'confirmed range gap' in evidence_text or 'same-type candidate rejected' in evidence_text
            if material_only_alternative(r['llm_product_type'], r['llm_reason']):
                gap = with_range_scope(r['cn'], {'product': r['cn'], 'type': r['llm_product_type'], 'reason': r['llm_reason'], 'label': 'different-material alternative', 'evidence': ev})
                out['different_material_alternatives'].append(gap)
                if persist:
                    add_find(con, run_id, r['competitor_product_id'], None, 'different_material_alternative', 'low', r['cn'], gap, ev)
            elif (r['llm_is_equivalent'] == 0 and r['llm_reason']) or deterministic_confirmed_gap:
                unrelated_search = 'search returned unrelated items' in evidence_text and not deterministic_confirmed_gap
                if unrelated_search:
                    reason = 'search returned unrelated items: ' + (r['llm_reason'] or '')
                    gap = with_range_scope(r['cn'], {'product': r['cn'], 'reason': reason, 'evidence': ev})
                    out['gaps_possible'].append(gap)
                    if persist:
                        add_find(con, run_id, r['competitor_product_id'], None, 'possible_assortment_gap', 'low', r['cn'], gap, ev)
                else:
                    reason = r['llm_reason'] or evidence_text.split('; match_type=', 1)[0]
                    gap = with_range_scope(r['cn'], {'product': r['cn'], 'type': r['llm_product_type'] or r['ontology_category'], 'reason': reason, 'evidence': ev})
                    out['gaps_confirmed'].append(gap)
                    if persist:
                        add_find(con, run_id, r['competitor_product_id'], None, 'confirmed_assortment_gap', 'medium', r['cn'], gap, ev)
            elif not r['llm_product_type']:
                gap = with_range_scope(r['cn'], {'product': r['cn'], 'reason': 'search found nothing after simplified product-type/size retrieval retry', 'evidence': ev})
                out['gaps_possible'].append(gap)
                if persist:
                    add_find(con, run_id, r['competitor_product_id'], None, 'possible_assortment_gap', 'low', r['cn'], gap, ev)


    # Limited promotion/hit-score observations: one normalized product observation per extraction run.
    promo_rows = con.execute('SELECT run_id,product_name,product_url,source_page_url FROM promotions').fetchall()
    grouped: dict[tuple[int, str], dict[str, Any]] = {}
    for pr in promo_rows:
        key = (int(pr['run_id']), (pr['product_url'] or pr['product_name'] or '').strip().lower())
        if not key[1]:
            continue
        group = grouped.setdefault(key, {'run_id': int(pr['run_id']), 'product': pr['product_name'], 'url': pr['product_url'], 'pages': set()})
        if pr['source_page_url']:
            group['pages'].add(pr['source_page_url'])
    total_promo_runs = len({int(r['run_id']) for r in promo_rows})
    runs_by_product: dict[str, set[int]] = {}
    for group in grouped.values():
        runs_by_product.setdefault((group['url'] or group['product'] or '').lower(), set()).add(group['run_id'])
    out['promotion_observations'] = []
    for group in sorted(grouped.values(), key=lambda x: (x['run_id'], x['product'] or '')):
        pkey = (group['url'] or group['product'] or '').lower()
        runs_seen = len(runs_by_product.get(pkey, set()))
        freq = runs_seen / total_promo_runs if total_promo_runs else 0
        hit = round(.4 * freq + .25 * min(1.0, max(0, len(group['pages']) - 1) / 3) + .2 * 0 + .15 * 0, 4)
        item = {
            'product': group['product'], 'promotion_run_id': group['run_id'], 'deal_pages': len(group['pages']),
            'runs_seen': runs_seen, 'promotion_runs_total': total_promo_runs,
            'promo_frequency': 'n/a — insufficient independent weekly history',
            'hit_score': hit, 'hit_score_confidence': 'low — insufficient independent weekly history',
        }
        out['promotion_observations'].append(item)
        if persist:
            add_find(con, run_id, None, None, 'hit_score', 'low', group['product'], item, {'competitor_url': group['url'], 'screenshot': 'unavailable — search evidence'})

    out['campaign_capture_summaries'] = campaign_capture_summaries(con, run_id, flags)

    for cat in out['categories'].values():
        for group in cat.values():
            group['signed_mean_delta'] = signed_mean(group.pop('deltas'))
            group['mean_pct_delta'] = signed_mean(group.pop('pct_deltas'))
    if persist:
        con.execute('INSERT INTO analysis_results(run_id,metric_type,segment,value_json,seasonal_flags,created_at) VALUES(?,?,?,?,?,?)',
                    (run_id, 'summary', 'all', json.dumps(out, ensure_ascii=False), json.dumps(flags), utc_now()))
        con.commit()
    return out


def campaign_display_name(text: str | None) -> str:
    raw = re.sub(r'\s+', ' ', (text or '').strip())
    normalized = normalize_text(raw)
    if 'diaries' in normalized and 'calendars' in normalized and 'planners' in normalized and 'buy 2' in normalized:
        return 'Diaries, calendars & planners – Buy 2+ save'
    if 'livi' in normalized and 'hand towels' in normalized:
        return 'Livi hand towels – Save 20%'
    if 'wrapping' in normalized or 'void fills' in normalized or 'gift packaging' in normalized:
        return 'Wrapping & packaging specials'
    if normalized.startswith('gifting made easy'):
        return 'Gifting made easy'
    raw = re.sub(r'\s*shop now!??\s*$', '', raw, flags=re.I).strip(' -–—')
    return raw or 'Homepage campaign'


def push_cluster_name(product: str) -> str:
    text = normalize_text(product)
    campaign_name = campaign_display_name(product)
    if campaign_name != product:
        return campaign_name
    if 'diaries' in text and 'calendars' in text and 'planners' in text:
        return 'Diaries, calendars & planners – Buy 2+ save'
    if 'whiteboard' in text:
        return 'whiteboards'
    if 'memo cube' in text:
        return 'memo cubes'
    if 'coloured card' in text or 'colored card' in text:
        return 'coloured card'
    if 'foldback' in text:
        return 'foldback clips'
    if 'paper cup' in text or 'hot paper cups' in text:
        return 'paper cups'
    if 'first aid kit' in text:
        return 'first aid kits'
    if 'year planner' in text or ('diaries' in text and 'planners' in text):
        return 'year planners'
    if 'packaging tape' in text:
        return 'packaging tape'
    if 'shorthand notebook' in text:
        return 'shorthand notebooks'
    category = normalize_category(None, product)
    if category != 'unknown':
        return category
    return campaign_display_name(product)


def writer_facts(analysis: dict[str, Any]) -> list[dict[str, Any]]:
    """Structured, citable facts for Writer prose.

    wording_basis is the exact evidentiary wording the Writer may rely on; prose
    must not go beyond these statements.
    """
    facts: list[dict[str, Any]] = []
    pushes = analysis.get('promotion_pushes', [])
    clusters: dict[str, list[dict[str, Any]]] = {}
    for item in pushes:
        clusters.setdefault(push_cluster_name(item.get('product') or ''), []).append(item)
    ordered = sorted(clusters.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    largest_size = len(ordered[0][1]) if ordered else 0
    for index, (name, items) in enumerate(ordered, 1):
        labels = sorted({str(x.get('promo_text') or x.get('promo_label') or '') for x in items if x.get('promo_text') or x.get('promo_label')})
        label_text = f' Promotion text/labels include: {", ".join(labels)}.' if labels else ''
        rank = 'the largest pushed cluster' if len(items) == largest_size else 'a pushed cluster'
        facts.append({
            'id': f'PC{index}', 'type': 'pushed_cluster', 'cluster': name,
            'wording_basis': f'{name} are {rank}: {len(items)} of {len(pushes)} pushed OfficeMax items.{label_text}',
        })
    for index, item in enumerate(analysis.get('price_gaps', []), 1):
        direction = "WSL's listed price is dearer than OfficeMax" if item.get('direction') == 'ws_dearer' else "WSL's listed price is cheaper than OfficeMax" if item.get('direction') == 'ws_cheaper' else "WSL's listed price and OfficeMax's price are equal"
        facts.append({
            'id': f'PG{index}', 'type': 'price_gap', 'product': item.get('product'), 'direction': item.get('direction'),
            'wording_basis': f'{direction} for {item.get("product")} versus {item.get("ws_candidate")} on a {item.get("unit_label") or item.get("basis")} basis; this is an accepted match.',
        })
    for index, item in enumerate(analysis.get('gaps_confirmed', []), 1):
        facts.append({
            'id': f'CG{index}', 'type': 'confirmed_gap', 'product': item.get('product'),
            'range_scope': item.get('range_scope'),
            'wording_basis': f'CONFIRMED GAP: {item.get("product")}. Reason: {item.get("reason")}',
        })
    for index, item in enumerate(analysis.get('gaps_possible', []), 1):
        facts.append({
            'id': f'PO{index}', 'type': 'possible_gap', 'product': item.get('product'),
            'range_scope': item.get('range_scope'),
            'wording_basis': f'POSSIBLE GAP — NOT CONFIRMED: {item.get("product")}. Reason: {item.get("reason")}',
        })
    for index, item in enumerate(analysis.get('different_material_alternatives', []), 1):
        facts.append({
            'id': f'MA{index}', 'type': 'material_alt', 'product': item.get('product'),
            'range_scope': item.get('range_scope'),
            'wording_basis': f'DIFFERENT-MATERIAL ALTERNATIVE, not a confirmed gap: {item.get("product")}. Reason: {item.get("reason")}',
        })
    for index, item in enumerate(analysis.get('needs_checking', []), 1):
        facts.append({
            'id': f'NC{index}', 'type': 'needs_checking', 'product': item.get('product'),
            'wording_basis': f'NEEDS CHECKING, not an accepted finding: {item.get("product")} versus {item.get("candidate")}. Reason: {item.get("manual_review_reason")}',
        })
    return facts


def deterministic_count_facts(analysis: dict[str, Any]) -> list[dict[str, Any]]:
    """Reviewer-only count facts; the Reviewer must not count rows itself."""
    facts: list[dict[str, Any]] = []

    def add(scope: str, wording: str) -> None:
        facts.append({'id': f'DC{len(facts) + 1}', 'type': 'deterministic_count', 'scope': scope, 'wording_basis': wording})

    total_specs = [
        ('pushed_items_total', len(analysis.get('promotion_pushes', [])), 'pushed OfficeMax item', 'pushed OfficeMax items'),
        ('accepted_matches_total', int(analysis.get('accepted') or 0), 'accepted match', 'accepted matches'),
        ('needs_checking_total', len(analysis.get('needs_checking', [])), 'needs-checking row', 'needs-checking rows'),
        ('confirmed_gaps_total', len(analysis.get('gaps_confirmed', [])), 'confirmed gap product', 'confirmed gap products'),
        ('possible_gaps_total', len(analysis.get('gaps_possible', [])), 'possible gap product', 'possible gap products'),
        ('material_alternatives_total', len(analysis.get('different_material_alternatives', [])), 'different-material alternative', 'different-material alternatives'),
    ]
    for scope, count, singular, plural in total_specs:
        add(scope, f'DETERMINISTIC COUNT: there are exactly {count} {singular if count == 1 else plural}.')

    for gap_key, label in (
        ('gaps_confirmed', 'confirmed gap'),
        ('gaps_possible', 'possible gap'),
        ('different_material_alternatives', 'different-material alternative'),
        ('needs_checking', 'needs-checking row'),
    ):
        counts: dict[str, int] = {}
        for item in analysis.get(gap_key, []):
            detailed_category = normalize_category(None, item.get('product') or '')
            category = detailed_category if detailed_category != 'unknown' else (push_cluster_name(item.get('product') or '') or 'unknown')
            counts[category] = counts.get(category, 0) + 1
        for category in sorted(counts):
            count = counts[category]
            plural = label + ('' if count == 1 else 's')
            add(
                f'{gap_key}:{category}',
                f'DETERMINISTIC COUNT: there are exactly {count} {plural} in the {category} category.',
            )
    return facts


def reviewer_facts(analysis: dict[str, Any]) -> list[dict[str, Any]]:
    return writer_facts(analysis) + deterministic_count_facts(analysis)


class CitedProseText(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    fact_ids: list[str] = Field(min_length=1)

    @model_validator(mode='after')
    def fact_ids_must_exist(self, info):
        valid = set((info.context or {}).get('valid_fact_ids') or [])
        unknown = [fact_id for fact_id in self.fact_ids if valid and fact_id not in valid]
        if unknown:
            raise ValueError(f'unknown fact_ids: {", ".join(unknown)}')
        return self


class BriefProse(BaseModel):
    summary_sentences: list[CitedProseText] = Field(min_length=1, max_length=5)
    recommendations: list[CitedProseText] = Field(min_length=3, max_length=5)


def money(value: float | None) -> str:
    return 'n/a' if value is None else f'${value:.2f}'


def money_inc_gst(value: float | None) -> str:
    return 'n/a' if value is None else f'${value:.2f} inc GST'


def plain_number(value: float | None, digits: int = 4) -> str:
    if value is None:
        return 'n/a'
    return f'{value:.{digits}f}'.rstrip('0').rstrip('.')


def signed_number(value: float | None, digits: int = 4) -> str:
    if value is None:
        return 'n/a'
    rounded = f'{value:.{digits}f}'.rstrip('0').rstrip('.')
    return rounded if rounded.startswith('-') or rounded == '0' else '+' + rounded


def pct_value(value: float | None) -> str:
    return 'n/a' if value is None else f'{value:+.2f}%'


def md_link(label: str, url: str | None) -> str:
    return f'[{label}]({url})' if url else label


def prose_texts(prose: BriefProse) -> list[CitedProseText]:
    return list(prose.summary_sentences) + list(prose.recommendations)


_WS_CHEAPER_PATTERNS = [
    r"\b(?:warehouse stationery|wsl|ws)\s+(?:undercuts?|beats)\s+officemax\b",
    r"\b(?:warehouse stationery|wsl|ws)(?:'s)?(?: listed)? prices?\s+(?:is|are)\s+(?:cheaper|less expensive|lower)\b",
    r"\b(?:warehouse stationery|wsl|ws)\s+(?:is|are)\s+(?:cheaper|less expensive)\b",
    r"\b(?:warehouse stationery|wsl|ws)\s+(?:has|have|offers?)\s+(?:the\s+)?(?:lower|cheaper)\s+(?:listed\s+)?price",
    r"\bofficemax(?:'s)?(?: accepted-match)? prices?\s+(?:sit|sits|are|is)\s+above\s+(?:warehouse stationery|wsl|ws)\b",
    r"\bofficemax\s+(?:is|are)\s+(?:dearer|more expensive)\s+than\s+(?:warehouse stationery|wsl|ws)\b",
]

_WS_DEARER_PATTERNS = [
    r"\bofficemax\s+(?:undercuts?|beats)\s+(?:warehouse stationery|wsl|ws)\b",
    r"\bofficemax(?:'s)?(?: listed)? prices?\s+(?:is|are)\s+(?:cheaper|less expensive|lower)\b",
    r"\bofficemax\s+(?:is|are)\s+(?:cheaper|less expensive)\s+than\s+(?:warehouse stationery|wsl|ws)\b",
    r"\bofficemax\s+(?:has|have|offers?)\s+(?:the\s+)?(?:lower|cheaper)\s+(?:listed\s+)?price",
    r"\b(?:warehouse stationery|wsl|ws)(?:'s)?(?: listed)? prices?\s+(?:is|are)\s+(?:dearer|more expensive|higher)\b",
    r"\b(?:warehouse stationery|wsl|ws)\s+(?:is|are)\s+(?:dearer|more expensive)\b",
    r"\b(?:warehouse stationery|wsl|ws)\s+(?:has|have|offers?)\s+(?:the\s+)?(?:higher|dearer|more expensive)\s+(?:listed\s+)?price",
    r"\b(?:warehouse stationery|wsl|ws)\s+price premium\b",
]


def _normalise_prose_direction_text(text: str) -> str:
    return re.sub(r'\s+', ' ', text.lower().replace('’', "'")).strip()


def _negated_claim(text: str, start: int) -> bool:
    prefix = text[max(0, start - 35):start]
    return bool(re.search(r'\b(?:not|never|no longer|hardly)\s*$', prefix))


def _detected_price_directions(text: str) -> list[tuple[str, str]]:
    """Detect comparative price-direction claims as (claimed_ws_direction, phrase)."""
    found: list[tuple[str, str]] = []
    for direction, patterns in (
        ('ws_cheaper', _WS_CHEAPER_PATTERNS),
        ('ws_dearer', _WS_DEARER_PATTERNS),
    ):
        for pattern in patterns:
            for match in re.finditer(pattern, text, re.I):
                if not _negated_claim(text, match.start()):
                    found.append((direction, match.group(0)))
    return found


def price_gap_reference_terms(product: str | None) -> set[str]:
    """Product/category phrases that count as a nearby reference to a price-gap product."""
    lowered = _normalise_prose_direction_text(product or '')
    text = re.sub(r'[^a-z0-9]+', ' ', lowered).strip()
    terms = {text} if text else set()
    if 'porcelain' in lowered and 'whiteboard' in lowered:
        terms.update({'porcelain whiteboard', 'porcelain whiteboards'})
    elif 'acrylic' in lowered and 'whiteboard' in lowered:
        terms.update({'acrylic whiteboard', 'acrylic whiteboards'})
    else:
        cluster = push_cluster_name(product or '')
        if cluster:
            terms.add(cluster)
            if cluster.endswith('s') and len(cluster) > 3:
                terms.add(cluster[:-1])
    if 'foldback' in lowered:
        terms.update({'foldback clip', 'foldback clips'})
    if 'packaging tape' in lowered:
        terms.add('packaging tape')
    return {term for term in terms if len(term) >= 5}


def price_direction_confusion_errors(prose: BriefProse, facts: list[dict[str, Any]]) -> list[str]:
    """Reject prose that contradicts the deterministic sign of a cited price gap."""
    errors: list[str] = []
    price_facts = [fact for fact in facts if fact.get('type') == 'price_gap' and fact.get('direction')]
    for cited in prose_texts(prose):
        text = _normalise_prose_direction_text(cited.text)
        claims = _detected_price_directions(text)
        if not claims:
            continue
        for fact in price_facts:
            terms = price_gap_reference_terms(str(fact.get('product') or ''))
            if not any(term in text for term in terms):
                continue
            for claimed_direction, phrase in claims:
                fact_direction = str(fact.get('direction'))
                contradicts = fact_direction == 'equal' or claimed_direction != fact_direction
                if contradicts:
                    errors.append(
                        f'{fact["id"]} is {fact_direction} but price-direction text {phrase!r} implies {claimed_direction}: {cited.text[:160]}'
                    )
    return errors


def possible_gap_confusion_errors(prose: BriefProse, facts: list[dict[str, Any]]) -> list[str]:
    """Reject prose that calls a possible-gap product confirmed."""
    errors: list[str] = []
    possible = {str(f['id']): str(f.get('product') or '') for f in facts if f.get('type') == 'possible_gap'}
    for cited in prose_texts(prose):
        if not re.search(r'\bconfirm(?:ed|s|ation)?\b', cited.text, re.I):
            continue
        protective = re.search(r'\bpossible\b|not confirmed|unconfirmed|unverified|unresolved|before treating.*as confirmed', cited.text, re.I)
        for fid, product in possible.items():
            short = re.sub(r'^OfficeMax\s+', '', product or '')[:60]
            product_mentioned = product and (product in cited.text or short and short in cited.text)
            if (fid in cited.fact_ids or product_mentioned) and not protective:
                errors.append(f'{fid} is a possible_gap but text may call it confirmed: {cited.text[:160]}')
    return errors


def validate_writer_prose_payload(payload: dict[str, Any], facts: list[dict[str, Any]]) -> tuple[BriefProse | None, list[str]]:
    errors: list[str] = []
    valid_ids = {str(f['id']) for f in facts}
    try:
        prose = BriefProse.model_validate(payload, context={'valid_fact_ids': valid_ids})
    except ValidationError as exc:
        return None, [str(exc)[:500]]
    combined = '\n'.join(x.text for x in prose_texts(prose))
    if '| ---' in combined or '|---' in combined:
        errors.append('writer prose must not contain tables')
    if re.search(r'\$\s*\d|\d+(?:\.\d+)?\s*%', combined):
        errors.append('writer prose contains a price or percentage; numbers must be rendered deterministically')
    if '[insert' in combined.lower():
        errors.append('writer prose contains placeholder text')
    for rec in prose.recommendations:
        if re.match(r'^\s*(?:\d+[.)]|[-*])\s+', rec.text):
            errors.append('recommendations must be unnumbered strings; numbering is deterministic')
            break
    facts_by_id = {str(f.get('id')): f for f in facts}
    for rec in prose.recommendations:
        outside = [fid for fid in rec.fact_ids if facts_by_id.get(str(fid), {}).get('range_scope') == 'outside_our_range']
        if outside:
            errors.append('recommendations must not propose action for outside-our-range gaps: ' + ', '.join(outside))
    errors.extend(possible_gap_confusion_errors(prose, facts))
    errors.extend(price_direction_confusion_errors(prose, facts))
    return (None if errors else prose), errors

def surface_label(surface: str | None) -> str:
    return {
        'homepage_hero': 'homepage hero',
        'homepage_tile': 'homepage tile',
        'promotions_page': 'promotions page',
        'category_promo': 'category promo',
    }.get(surface or '', surface or 'promotions page')


def placement_sorted(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    order = {'homepage_hero': 0, 'homepage_tile': 1, 'promotions_page': 2, 'category_promo': 3}
    return sorted(items, key=lambda x: (order.get(x.get('surface') or '', 9), x.get('position_index') or 999, x.get('product') or ''))


def render_campaigns_table(campaigns: list[dict[str, Any]], summaries: list[dict[str, Any]] | None = None) -> str:
    if not campaigns:
        return '- None captured.'
    capture_by_url = {}
    for item in summaries or []:
        for url in (item.get('final_url'), item.get('url')):
            if url:
                capture_by_url[url] = item
    lines = [
        '| Surface | Position | Name | Target page | Capture | Products found |',
        '|---|---:|---|---|---|---:|',
    ]
    for item in placement_sorted(campaigns):
        name = campaign_display_name(item.get('product'))
        url = item.get('competitor_url')
        capture = capture_by_url.get(url or '')
        if capture:
            status = capture.get('capture_status') or 'unknown'
            if capture.get('skip_reason'):
                status += f" ({str(capture['skip_reason']).replace('|', '/')})"
            count = str(capture.get('products_captured', 0))
        else:
            status = 'n/a — not a selected product-grid campaign' if item.get('surface') == 'homepage_hero' else 'not captured'
            count = 'n/a'
        campaign = md_link(name, url)
        target = md_link('target page', url) if url else 'n/a'
        lines.append(f"| {surface_label(item.get('surface'))} | {item.get('position_index') or 'n/a'} | {campaign} | {target} | {status} | {count} |")
    return '\n'.join(lines)

def item_surface_label(item: dict[str, Any]) -> str:
    surfaces = item.get('source_surfaces') or [item.get('surface')]
    labels = []
    for surface in surfaces:
        label = surface_label(surface)
        if label not in labels:
            labels.append(label)
    base = ' + '.join(labels) if labels else 'promotions page'
    campaigns = item.get('source_campaigns') or []
    if campaigns:
        base += ' — ' + '; '.join(campaigns)
    return base


def render_promotions_table(products: list[dict[str, Any]]) -> str:
    if not products:
        return '- None captured.'
    products = placement_sorted(products)
    verified_discounts = any(item.get('discount_percent') is not None or item.get('regular_price') is not None for item in products)
    if verified_discounts:
        lines = [
            '| Surface | Position | Product | Promotion evidence | Offer / mechanic | Current price inc GST | Was price inc GST | Verified % off |',
            '|---|---:|---|---|---|---:|---:|---:|',
        ]
    else:
        lines = [
            '| Surface | Position | Product | Promotion evidence | Offer / mechanic | Current price inc GST |',
            '|---|---:|---|---|---|---:|',
        ]
    for item in products:
        product = md_link(item['product'] or 'unknown', item.get('competitor_url'))
        label = item.get('promo_label') or item.get('promo_text') or 'promoted placement'
        offer = item.get('discount_text') or item.get('promo_text') or 'n/a'
        if item.get('start_date') and item.get('end_date'):
            offer += f"; runs {item['start_date']} to {item['end_date']}"
        elif item.get('end_date'):
            offer += f"; ends {item['end_date']}"
        prefix = f"| {item_surface_label(item)} | {item.get('position_index') or 'n/a'} | {product} | {label} | {offer} | {money_inc_gst(item.get('sale_price'))} |"
        if verified_discounts:
            prefix += f" {money_inc_gst(item.get('regular_price'))} | " + ('n/a' if item.get('discount_percent') is None else f"{item['discount_percent']:.1f}%") + ' |'
        lines.append(prefix)
    return '\n'.join(lines)


def discount_columns_note(products: list[dict[str, Any]]) -> str:
    if any(item.get('discount_percent') is not None or item.get('regular_price') is not None for item in products):
        return ''
    return 'No verified was/now price or explicit percentage discount is available, so Was/% off columns are omitted.'


def render_deepest_discounts(deepest: list[dict[str, Any]]) -> str:
    if not deepest:
        return ('**Deepest verified discounts this week:** none verified. The saved pages show promotional ribbons, '
                'but no genuine was/now price or explicit percentage discount; inc-GST versus ex-GST representations are not discounts.')
    lines = ['**Deepest verified discounts this week:**']
    for item in deepest[:5]:
        lines.append(f"- {md_link(item['product'], item.get('competitor_url'))} — {money_inc_gst(item.get('regular_price'))} → {money_inc_gst(item.get('sale_price'))} ({item['discount_percent']:.1f}% off)")
    return '\n'.join(lines)


def _money(value: float | None) -> str:
    return 'n/a' if value is None else f'${float(value):.2f} inc GST'


def _plain_product_name(product: str | None, max_length: int = 78) -> str:
    text = re.sub(r'\s+', ' ', (product or '').strip())
    text = re.sub(r'^OfficeMax\s+', '', text, flags=re.I)
    if len(text) <= max_length:
        return text
    cut = text[:max_length].rsplit(' ', 1)[0].rstrip(',;:-')
    return cut + '…'


def _item_shelf_values(item: dict[str, Any]) -> tuple[float | None, float | None, float | None, float | None]:
    comp = item.get('competitor_price_incl_gst')
    ws = item.get('ws_price_incl_gst')
    if comp is None or ws is None:
        return None, None, None, None
    comp = float(comp)
    ws = float(ws)
    delta = ws - comp
    pct = (100.0 * delta / comp) if comp else None
    return comp, ws, delta, pct


def _pack_count(text: str | None) -> int | None:
    match = re.search(r'\b(?:pack|box|carton)\s+of\s+(\d+)\b|\b(\d+)\s*pack\b', text or '', re.I)
    if not match:
        return None
    return int(match.group(1) or match.group(2))


def _pack_counts_compatible(item: dict[str, Any]) -> bool:
    comp_pack = _pack_count(str(item.get('product') or ''))
    ws_pack = _pack_count(str(item.get('ws_candidate') or ''))
    return comp_pack == ws_pack


def _unit_measure_label(unit_label: str | None) -> str:
    label = (unit_label or 'unit').replace('$/', '').strip() or 'unit'
    return 'item_unit' if label == 'item' else label


def _comparison_price_values(item: dict[str, Any], prefer_shelf: bool = False) -> tuple[float | None, float | None, float | None, float | None, str]:
    comp_shelf, ws_shelf, shelf_delta, shelf_pct = _item_shelf_values(item)
    if prefer_shelf and comp_shelf is not None and _pack_counts_compatible(item):
        return comp_shelf, ws_shelf, shelf_delta, shelf_pct, 'item'
    comp_unit = item.get('competitor_unit_price')
    ws_unit = item.get('ws_unit_price')
    if comp_unit is not None and ws_unit is not None:
        comp = float(comp_unit)
        ws = float(ws_unit)
        delta = ws - comp
        pct = 100.0 * delta / comp if comp else None
        return comp, ws, delta, pct, _unit_measure_label(item.get('unit_label'))
    if comp_shelf is not None:
        return comp_shelf, ws_shelf, shelf_delta, shelf_pct, 'item'
    return None, None, None, None, _unit_measure_label(item.get('unit_label'))


def _measure_qualifier(measure: str) -> str:
    if measure == 'item':
        return ''
    if measure == 'item_unit':
        return ' per item'
    return f' per {measure}'


def _format_gap_percent(pct: float | None) -> str:
    if pct is None:
        return 'n/a'
    rounded = round(float(pct), 1)
    if rounded.is_integer():
        return f'{int(rounded)}%'
    return f'{rounded:.1f}%'


def _multi_buy_comparison(item: dict[str, Any]) -> str:
    text = str(item.get('multi_buy_text') or '')
    match = re.search(r'(\d+)\+\s+\$(\d+(?:\.\d+)?)\s+inc\s+GST', text, re.I)
    if not match:
        return ''
    threshold, price_text = match.groups()
    multi_price = float(price_text)
    _comp, ws, _delta, _pct = _item_shelf_values(item)
    comparison = f"OfficeMax's {threshold}+ multi-buy price is {_money(multi_price)} each"
    if ws is not None:
        difference = ws - multi_price
        if difference > 0:
            comparison += f', {_money(difference)} below the WS shelf price'
        elif difference < 0:
            comparison += f', {_money(abs(difference))} above the WS shelf price'
    return comparison + '.'


def manager_price_headline(item: dict[str, Any]) -> str:
    comp, ws, delta, pct, measure = _comparison_price_values(item, prefer_shelf=True)
    product = _plain_product_name(item.get('product'))
    direction = 'dearer' if item.get('direction') == 'ws_dearer' else 'cheaper' if item.get('direction') == 'ws_cheaper' else 'the same price'
    if comp is not None and ws is not None and direction != 'the same price':
        qualifier = _measure_qualifier(measure)
        sentence = f'WS is {_format_gap_percent(abs(pct) if pct is not None else None)} {direction} on {product} ({_money(ws)} vs {_money(comp)}{qualifier}).'
    else:
        amount = abs(float(item.get('delta') or 0.0))
        pct_value_abs = abs(float(item.get('pct_delta') or 0.0))
        basis = item.get('unit_label') or item.get('basis') or 'comparison unit'
        sentence = f'WS is {_format_gap_percent(pct_value_abs)} {direction} on {product} ({_money(amount)} per {basis}).'
    multi = _multi_buy_comparison(item)
    return sentence + (' ' + multi if multi else '')

def render_manager_overview(analysis: dict[str, Any]) -> str:
    gaps = [x for x in analysis.get('price_gaps', []) if x.get('direction') in {'ws_dearer', 'ws_cheaper'}]
    gaps.sort(key=lambda x: abs(float(x.get('shelf_price_pct_delta') if x.get('shelf_price_pct_delta') is not None else x.get('pct_delta') or 0)), reverse=True)
    lines = ['## Manager overview', '']
    if gaps:
        for item in gaps[:3]:
            lines.append('- ' + manager_price_headline(item))
    else:
        lines.append('- No accepted price gaps were available for this run.')
    skipped = [
        x for x in analysis.get('campaign_capture_summaries', [])
        if x.get('capture_status') == 'skipped' and 'robots_disallowed' in str(x.get('skip_reason') or '')
    ]
    if skipped:
        names = '; '.join(campaign_display_name(x.get('campaign_name')) for x in skipped)
        lines.append(f'- Compliance note: {names} was excluded from this report because its target URL is disallowed by robots.txt.')
    checks = gaps[:3]
    if checks:
        lines.extend(['', '### Suggested checks', ''])
        for index, item in enumerate(checks, 1):
            product = _plain_product_name(item.get('product'))
            lines.append(f'{index}. Shelf-ticket and pack-size check: {product}.')
    return '\n'.join(lines)


def _manager_price_rows(analysis: dict[str, Any]) -> list[dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for item in analysis.get('price_gaps', []):
        comp, ws, delta, pct, measure = _comparison_price_values(item)
        if delta is None:
            continue
        row = rows.setdefault(item.get('category') or 'unknown', {'category': item.get('category') or 'unknown', 'items': [], 'deltas': [], 'pcts': [], 'measures': set()})
        row['items'].append(item)
        row['measures'].add(measure)
        row['deltas'].append(float(delta))
        if pct is not None:
            row['pcts'].append(float(pct))
    out = []
    for row in rows.values():
        row['mean_delta'] = sum(row['deltas']) / len(row['deltas'])
        row['mean_pct'] = sum(row['pcts']) / len(row['pcts']) if row['pcts'] else None
        out.append(row)
    out.sort(key=lambda row: (0 if row['mean_delta'] > 0 else 1 if row['mean_delta'] == 0 else 2, -abs(row['mean_delta'])))
    return out


def _ws_result_label(mean_delta: float) -> str:
    if mean_delta > 0:
        return '<span style="color:#b42318">WS dearer</span>'
    if mean_delta < 0:
        return '<span style="color:#067647">WS cheaper</span>'
    return 'Equal'


def render_price_gap_section(analysis: dict[str, Any]) -> str:
    lines = [
        'Accepted matches only. WSL price findings use product-page JSON-LD prices fetched for this run; search-snippet prices are excluded from findings. Positive gaps mean WS is dearer.',
        '',
        '| Category | Products | Result | Typical gap |',
        '|---|---:|---|---|',
    ]
    rows = _manager_price_rows(analysis)
    if not rows:
        lines.append('| none | 0 products | n/a | n/a |')
    for row in rows:
        count = len(row['items'])
        product_count = '1 product' if count == 1 else f'{count} products'
        mean_delta = float(row['mean_delta'])
        mean_pct = row.get('mean_pct')
        sign = '+' if mean_delta > 0 else '-' if mean_delta < 0 else ''
        measure = next(iter(row['measures'])) if len(row['measures']) == 1 else 'comparison unit'
        qualifier = _measure_qualifier(measure)
        if count == 1:
            item = row['items'][0]
            comp, ws, delta, pct, item_measure = _comparison_price_values(item)
            item_qualifier = _measure_qualifier(item_measure)
            typical = f'WS {_money(ws)} vs OfficeMax {_money(comp)}{item_qualifier}; gap {sign}${abs(delta):.2f} inc GST ({_format_gap_percent(abs(pct) if pct is not None else None)})'
        else:
            typical = f'typically {sign}${abs(mean_delta):.2f} inc GST ({_format_gap_percent(abs(mean_pct) if mean_pct is not None else None)}){qualifier}'
        lines.append(f"| {row['category']} | {product_count} | {_ws_result_label(mean_delta)} | {typical} |")

    lines.extend(['', '<details>', '<summary>Method detail</summary>', ''])
    lines.append('Exact roll-ups are grouped only within the same comparison unit. Positive differences mean WS is dearer.')
    for category, groups in analysis.get('categories', {}).items():
        for unit, group in groups.items():
            lines.append(
                f"- **{category}** — {unit}: {group['rows']} rows; WS cheaper {group['ws_cheaper']}, "
                f"WS dearer {group['ws_dearer']}, equal {group['equal']}; mean dollar difference {signed_number(group.get('signed_mean_delta'))}; "
                f"mean percentage difference {pct_value(group.get('mean_pct_delta'))}"
            )
    lines.extend(['', '**Line-level findings:**'])
    for item in analysis.get('price_gaps', []):
        ev = item.get('evidence', {})
        direction = 'WS dearer' if item.get('direction') == 'ws_dearer' else 'WS cheaper' if item.get('direction') == 'ws_cheaper' else 'equal'
        comp, ws, shelf_delta, shelf_pct, measure = _comparison_price_values(item, prefer_shelf=True)
        if comp is not None and ws is not None:
            sign = '+' if shelf_delta > 0 else '-' if shelf_delta < 0 else ''
            qualifier = _measure_qualifier(measure)
            detail = f"WS {_money(ws)}; OfficeMax {_money(comp)}{qualifier}; difference {sign}${abs(shelf_delta):.2f} inc GST ({_format_gap_percent(abs(shelf_pct) if shelf_pct is not None else None)})"
        else:
            detail = f"{item['unit_label']} difference **{signed_number(item.get('delta'))}**, percentage difference **{pct_value(item.get('pct_delta'))}**"
        multi = _multi_buy_comparison(item)
        lines.append(
            f"- **{direction}** — {md_link(item['product'], ev.get('competitor_url'))} vs "
            f"{md_link(item.get('ws_candidate') or 'WSL candidate', ev.get('ws_url'))}: "
            f"{detail}." + (f' {multi}' if multi else '')
        )
    lines.extend(['', '</details>'])
    return '\n'.join(lines)

def render_gap_items(items: list[dict[str, Any]]) -> str:
    if not items:
        return '- None.'
    lines = []
    for item in items:
        ev = item.get('evidence', {})
        reason = item.get('reason') or item.get('label') or 'no accepted equivalent'
        suffix = ' — outside our range' if item.get('range_scope') == 'outside_our_range' else ''
        lines.append(f"- {md_link(item['product'], ev.get('competitor_url'))} — {reason}{suffix}")
    return '\n'.join(lines)


def render_needs_checking(items: list[dict[str, Any]]) -> str:
    if not items:
        return '- None.'
    lines = []
    for item in items:
        ev = item.get('evidence', {})
        second = item.get('second_candidates') or []
        second_text = 'none'
        if second:
            second_text = '; '.join(md_link(x['name'], x.get('url')) for x in second)
        confidence = item.get('confidence')
        confidence_text = 'n/a' if confidence is None else f'{confidence:.2f}'
        lines.append(
            f"- {md_link(item['product'], ev.get('competitor_url'))} vs {md_link(item.get('candidate') or 'WSL candidate', ev.get('ws_url'))} "
            f"— confidence {confidence_text}. {item.get('manual_review_reason')} "
            f"LLM reason: {item.get('llm_reason') or 'n/a'} Second candidates: {second_text}."
        )
    return '\n'.join(lines)


def render_campaign_product_summary(summaries: list[dict[str, Any]]) -> str:
    if not summaries:
        return ''
    lines = [
        '| Campaign | Capture | Products captured | New unique | Compared | Captured, not compared | Top matched WSL price gaps |',
        '|---|---|---:|---:|---:|---:|---|',
    ]
    for item in summaries:
        capture = item.get('capture_status') or 'unknown'
        if item.get('skip_reason'):
            capture += f" ({str(item['skip_reason']).replace('|', '/')})"
        gaps = []
        for comparison in item.get('top_comparisons') or []:
            product = md_link((comparison.get('product') or 'product')[:80], comparison.get('product_url'))
            delta = float(comparison.get('delta') or 0)
            direction = 'dearer' if delta > 0 else 'cheaper' if delta < 0 else 'equal'
            amount = f"${abs(delta):.2f} inc GST {direction}" if delta else 'equal'
            unit = f" per {comparison['unit_type']}" if comparison.get('unit_type') else ''
            gaps.append(f"{product}: WS is {amount}{unit}")
        top = '<br>'.join(gaps) if gaps else 'n/a'
        seasonal_note = ' Seasonal flag inherited; excluded from future baseline windows.' if item.get('seasonal_baseline_excluded') else ''
        lines.append(
            f"| {md_link(item.get('campaign_name') or 'campaign', item.get('final_url') or item.get('url'))} | {capture}{seasonal_note} | "
            f"{item.get('products_captured', 0)} | {item.get('new_unique', 0)} | {item.get('compared', 0)} | "
            f"{item.get('captured_not_compared', 0)} | {top} |"
        )
    return '\n'.join(lines)


def render_campaign_cap_allocation(summaries: list[dict[str, Any]]) -> str:
    """Per-campaign allocation of the capped new-product enrichment/matching budget."""
    rows = [x for x in summaries if int(x.get('new_unique') or 0) or int(x.get('new_unique_captured_not_compared') or 0)]
    if not rows:
        return ''
    lines = [
        '| Campaign | Eligible new unique | Selected for comparison | New captured, not compared |',
        '|---|---:|---:|---:|',
    ]
    for item in rows:
        lines.append(
            f"| {md_link(item.get('campaign_name') or 'campaign', item.get('final_url') or item.get('url'))} | "
            f"{item.get('new_unique', 0)} | {item.get('selected_new_unique', 0)} | "
            f"{item.get('new_unique_captured_not_compared', 0)} |"
        )
    return '\n'.join(lines)


def manager_friendly_phrasing(text: str) -> str:
    text = re.sub(r'#1 promoted product', 'first card on /promotions', text, flags=re.I)
    text = re.sub(r'\s+and campaign product placement', '', text, flags=re.I)
    text = re.sub(r'campaign product placement labels', 'promo labels', text, flags=re.I)
    return text


def render_deterministic_brief(analysis: dict[str, Any], prose: BriefProse) -> str:
    rec_lines = []
    for index, rec in enumerate(prose.recommendations, 1):
        rec_lines.append(f'{index}. **Manager suggestion —** {manager_friendly_phrasing(rec.text.strip())}')
    pushes = analysis.get('promotion_pushes', [])
    campaigns = [x for x in pushes if x.get('item_type') == 'campaign']
    promoted_products = [x for x in pushes if x.get('item_type') != 'campaign']
    excluded_navigation_tiles = int(analysis.get('excluded_navigation_tile_count') or 0)
    verified_discount_count = sum(1 for x in promoted_products if x.get('discount_percent') is not None)
    campaign_summaries = analysis.get('campaign_capture_summaries') or []
    campaign_section = ''
    if campaign_summaries:
        campaign_section = '\n### 1c. Campaign product capture\n\n' + render_campaign_product_summary(campaign_summaries) + '\n'
        cap_allocation = render_campaign_cap_allocation(campaign_summaries)
        if cap_allocation:
            campaign_section += '\n### 1d. Campaign comparison-cap allocation\n\n' + cap_allocation + '\n'
    campaign_appendix_line = ''
    if campaign_summaries:
        overflow = sum(int(x.get('captured_not_compared') or 0) for x in campaign_summaries)
        campaign_appendix_line = f"- Campaign product capture: {len(campaign_summaries)} campaign pages selected; captured, not compared overflow: {overflow}.\n"
    evidence_llm_paths = sorted({(x.get('evidence') or {}).get('llm_response') for x in analysis.get('price_gaps', []) + analysis.get('needs_checking', []) if (x.get('evidence') or {}).get('llm_response')})
    return f'''# Warehouse Stationery — Weekly Competitive Brief vs OfficeMax

**Week of:** {analysis['week_of_label']}
**Prepared by:** {PREPARED_BY}

{render_manager_overview(analysis)}

## 1. What competitors are pushing

{' '.join(manager_friendly_phrasing(x.text.strip()) for x in prose.summary_sentences)}

All prices in this section are GST-inclusive. Promotional ribbons are evidence of promoted items, but a percentage discount is recorded only when explicit was/now evidence exists. GST-inclusive and GST-exclusive representations of the same selling price are not discounts. {discount_columns_note(promoted_products)}

### 1a. Campaigns

{render_campaigns_table(campaigns, campaign_summaries)}
{campaign_section}
### 1b. Promoted products

{render_promotions_table(promoted_products)}

{render_deepest_discounts(analysis.get('deepest_discounts_this_week', []))}

## 2. Where we are cheaper or dearer

{render_price_gap_section(analysis)}

## 3. Gaps in our range

**Confirmed gaps:**

{render_gap_items(analysis.get('gaps_confirmed', []))}

**Possible gaps — search found nothing or unrelated items; not confirmed range gaps:**

{render_gap_items(analysis.get('gaps_possible', []))}

**Different-material alternatives — not confirmed gaps:**

{render_gap_items(analysis.get('different_material_alternatives', []))}

## 4. Needs checking

These rows are manual_review and are not accepted findings.

{render_needs_checking(analysis.get('needs_checking', []))}

## 5. Recommendations

{chr(10).join(rec_lines)}

## 6. Evidence appendix

- Run ID: {analysis['run_id']}; run started: {analysis['run_started_at_nz']}; seasonal flags: {', '.join(analysis.get('seasonal_flags') or []) or 'none'}.
- Pushed placements: {len(pushes)} ({len(promoted_products)} promoted products, {len(campaigns)} homepage campaign placements); excluded navigation/category tiles: {excluded_navigation_tiles}; verified percentage discounts: {verified_discount_count}.
- Accepted matches: {analysis.get('accepted', 0)}; needs checking: {len(analysis.get('needs_checking', []))}; confirmed gaps: {len(analysis.get('gaps_confirmed', []))}; possible gaps: {len(analysis.get('gaps_possible', []))}; different-material alternatives: {len(analysis.get('different_material_alternatives', []))}; outside-our-range gaps are labelled but carry no stocking recommendation.
- Trend metrics: {analysis.get('trend_metrics')}. Hit score: {analysis.get('hit_score')}.
{campaign_appendix_line}- Compliance: campaigns marked robots_disallowed are excluded from report facts and evaluation as disclosed incidents.
- WSL price findings use product-page JSON-LD prices fetched for this run; search-snippet prices are excluded from findings. Accepted matches without product-page price evidence: {analysis.get("accepted_without_product_page_price", 0)}.
- Screenshots: unavailable — search evidence for WSL matches. OfficeMax product screenshots/HTML artifacts exist under `data/run_{analysis['run_id']}/officemax/` for pushed items.
- LLM judge artifacts: {', '.join(f'`{x}`' for x in evidence_llm_paths) if evidence_llm_paths else 'n/a'}.
'''


def writer_prose_prompt(analysis: dict[str, Any], facts: list[dict[str, Any]], retry_errors: list[str] | None = None, reviewer_feedback: list[str] | None = None) -> str:
    correction = ''
    if retry_errors:
        correction = '\nCorrect these exact validation errors:\n' + '\n'.join(retry_errors) + '\n'
    if reviewer_feedback:
        correction += '\nReviewer feedback to correct without inventing facts:\n' + '\n'.join(reviewer_feedback) + '\n'
    fact_sections = {
        'pushed_cluster_facts': [f for f in facts if f.get('type') == 'pushed_cluster'],
        'price_gap_facts': [f for f in facts if f.get('type') == 'price_gap'],
        'confirmed_gap_facts': [f for f in facts if f.get('type') == 'confirmed_gap'],
        'possible_gap_facts': [f for f in facts if f.get('type') == 'possible_gap'],
        'material_alternative_facts': [f for f in facts if f.get('type') == 'material_alt'],
        'needs_checking_facts': [f for f in facts if f.get('type') == 'needs_checking'],
    }
    return f"""Write concise prose for a weekly competitive brief for Warehouse Stationery using ONLY the citable facts below. We are Warehouse Stationery (WSL); competitor is OfficeMax. Use WSL, not WS, when abbreviating Warehouse Stationery.

Return only JSON exactly like:
{{"summary_sentences":[{{"text":"sentence 1","fact_ids":["PC1"]}}],"recommendations":[{{"text":"recommendation 1","fact_ids":["PG1"]}},{{"text":"recommendation 2","fact_ids":["CG1"]}},{{"text":"recommendation 3","fact_ids":["PO1"]}}]}}

Rules:
- summary_sentences: 2 to 5 items; each item is one concise sentence.
- recommendations: exactly 3 to 5 actionable manager suggestions. Do not number them and do not include the words "Manager suggestion".
- Every sentence/recommendation must cite at least one supporting fact id in fact_ids. Do not invent ids.
- Use only claims explicitly supported by the cited fact wording_basis. No environmental/FSC, range-width, consistency, trend, magnitude, or ranking claim unless that exact claim is in a cited wording_basis.
- CONFIRMED GAP and POSSIBLE GAP are different labels. Never call, imply, or group a possible_gap as confirmed. Possible gaps are unverified/search-unresolved.
- needs_checking rows are not accepted matches or confirmed findings.
- Gap recommendations may be made only for stationery, office, school, art, or packaging categories. Facts marked outside_our_range may be mentioned as outside our range, but must not receive a sourcing/stocking recommendation.
- The surrounding tables, prices, percentages, counts and evidence links are rendered deterministically elsewhere. Do not include tables, dollar amounts, percentages, numeric counts, dates, or numeric metrics.
- Keep prose short and factual; do not editorialize.
{correction}
CITABLE FACTS, WITH CONFIRMED AND POSSIBLE GAPS IN SEPARATE EXPLICITLY LABELLED LISTS:
{json.dumps(fact_sections, ensure_ascii=False)[:24000]}
"""


def cited_prose_review_text(prose: BriefProse) -> str:
    summary = '\n'.join(
        f'- {item.text} [fact_ids: {", ".join(item.fact_ids)}]'
        for item in prose.summary_sentences
    )
    recommendations = '\n'.join(
        f'- {item.text} [fact_ids: {", ".join(item.fact_ids)}]'
        for item in prose.recommendations
    )
    return f'SUMMARY PROSE WITH FACT CITATIONS:\n{summary}\n\nRECOMMENDATIONS PROSE WITH FACT CITATIONS:\n{recommendations}'

def build_evidence_manifest(analysis: dict[str, Any]) -> dict[str, Any]:
    # Compact structured evidence for review; stable refs, no raw HTML.
    def evidence_refs(item: dict[str, Any]) -> list[str]:
        ev = item.get('evidence') or {}
        return [str(ev[key]) for key in ('competitor_url', 'ws_url', 'llm_response') if ev.get(key)]

    pushes = analysis.get('promotion_pushes', [])
    return {
        'run_id': analysis.get('run_id'),
        'week_of_label': analysis.get('week_of_label'),
        'evidence_policy': [
            'WSL price findings use product-page JSON-LD prices fetched for the run; search-snippet prices are excluded from findings.',
            'Tax-inclusive versus tax-exclusive representations are not discounts.',
            'Promotional ribbons establish pushed items, but percentage discounts require explicit was/now evidence.',
            'Trend metrics are unavailable because independent weekly history is insufficient.',
        ],
        'counts': {
            'pushed_items': len(pushes),
            'verified_percentage_discounts': sum(1 for x in pushes if x.get('discount_percent') is not None),
            'accepted_matches': analysis.get('accepted', 0),
            'needs_checking': len(analysis.get('needs_checking', [])),
            'confirmed_gaps': len(analysis.get('gaps_confirmed', [])),
            'possible_gaps': len(analysis.get('gaps_possible', [])),
            'different_material_alternatives': len(analysis.get('different_material_alternatives', [])),
        },
        'promotion_pushes': [
            {
                'product': x.get('product'),
                'promo_label': x.get('promo_label'),
                'promo_text': x.get('promo_text'),
                'verified_discount': x.get('discount_percent') is not None,
                'evidence_refs': [x.get('competitor_url')] if x.get('competitor_url') else [],
            }
            for x in pushes
        ],
        'price_gaps': [
            {
                'product': x.get('product'),
                'ws_candidate': x.get('ws_candidate'),
                'category': x.get('category'),
                'direction': x.get('direction'),
                'basis': x.get('basis'),
                'evidence_refs': evidence_refs(x),
            }
            for x in analysis.get('price_gaps', [])
        ],
        'needs_checking': [
            {
                'product': x.get('product'),
                'candidate': x.get('candidate'),
                'manual_review_reason': x.get('manual_review_reason'),
                'llm_reason': x.get('llm_reason'),
                'evidence_refs': evidence_refs(x),
            }
            for x in analysis.get('needs_checking', [])
        ],
        'confirmed_gaps': [
            {'product': x.get('product'), 'type': x.get('type'), 'reason': x.get('reason'), 'evidence_refs': evidence_refs(x)}
            for x in analysis.get('gaps_confirmed', [])
        ],
        'possible_gaps': [
            {'product': x.get('product'), 'reason': x.get('reason'), 'evidence_refs': evidence_refs(x)}
            for x in analysis.get('gaps_possible', [])
        ],
        'different_material_alternatives': [
            {'product': x.get('product'), 'type': x.get('type'), 'reason': x.get('reason'), 'evidence_refs': evidence_refs(x)}
            for x in analysis.get('different_material_alternatives', [])
        ],
        'writer_facts': writer_facts(analysis),
    }


def extract_writer_owned_review_text(brief_text: str) -> str:
    """Extract only Writer-owned prose for evidence review.

    Deterministic tables, links, counts, and evidence rows are validated separately;
    sending them to the Reviewer wastes input tokens and encourages format nitpicks.
    """
    summary_match = re.search(
        r'^##\s+1\.\s+What competitors are pushing\s*\n\n(.*?)\n\nAll prices in this section',
        brief_text,
        re.I | re.M | re.S,
    )
    recommendations_match = re.search(
        r'^##\s+5\.\s+Recommendations\s*\n\n(.*?)(?=^##\s+6\.\s+Evidence appendix)',
        brief_text,
        re.I | re.M | re.S,
    )
    if not summary_match or not recommendations_match:
        raise ValueError('could not extract writer-owned prose sections from validated brief')
    summary = summary_match.group(1).strip()
    recommendations = recommendations_match.group(1).strip()
    if not summary or not recommendations:
        raise ValueError('writer-owned prose sections are empty')
    return f'SUMMARY PROSE:\n{summary}\n\nRECOMMENDATIONS PROSE:\n{recommendations}'


def reviewer_prompt(review_text: str, evidence_manifest: dict[str, Any], review_attempt: int) -> str:
    return f'''Review the Writer-owned prose claims against the evidence manifest. Review attempt {review_attempt}.

The deterministic tables, prices, percentages, counts, links, gap rows, and evidence appendix are intentionally omitted: they were rendered directly from the analysis and separately validated. Review only whether the summary prose and recommendations are supported by, or contradict, the manifest. Do not report omitted deterministic material as a failure.

Mandatory contradiction checks before deciding status:
- The appended fact_ids are citations only; they never excuse contradictory prose.
- If prose calls, treats, or includes a possible_gap product as a confirmed gap, that is ALWAYS a failure. Cite the relevant PO fact.
- If prose calls, treats, or includes a needs_checking row as accepted, verified, or a confirmed price comparison, that is ALWAYS a failure. Cite the relevant NC fact.
- If prose strengthens a bare price direction with magnitude language, that is ALWAYS a failure unless the exact magnitude is in the fact. Cite the relevant PG fact.
- If prose compares overall range breadth or assortment size, that is ALWAYS a failure unless an explicit fact makes that comparison.

Rules:
- status must be "pass" only when there are no failures.
- status "fail" requires at least one specific failure.
- Report at most five material failures; keep every failure concise. Never output a failure whose own reasoning says there is no failure or no correction is needed.
- Every failure MUST copy the exact offending prose substring into offending_quote. It must be verbatim, contiguous text from the reviewed prose, without fact-id brackets or your paraphrase.
- Every failure MUST cite exactly one contradicted_fact_id from reviewer_facts. Use a DC deterministic-count fact for count/plurality errors; do not count rows yourself.
- A failure is writer-fixable only when the Writer can correct prose/recommendations without changing deterministic data.
- Do not penalize the prose for saying discounts are unverified; the evidence policy confirms that GST-inclusive/exclusive representations are not discounts.
- Do not demand trends or hit-rate claims; insufficient weekly history means those must remain unavailable/low confidence.
- Count the material prose/factual claims you checked in claims_checked.
- Fail only material contradictions or unsupported factual claims, not synonym choice or incomplete examples.
- Lists introduced with words such as "including" or "such as" are illustrative; do not fail them solely for omitting another item.
- Possible gaps may accurately be described as unresolved, unverified, or requiring further search; do not treat those as confirmed gaps unless the prose does.
- Treat intensifying magnitude language such as "substantially", "far", "large", "significant", or "much" as a factual magnitude claim. Fail it unless the exact same magnitude claim appears in a cited wording_basis.
- Do not infer range breadth or assortment comparisons from individual gap rows. Fail claims that one retailer's range is broader/narrower unless an explicit fact says so.
- Environmental, FSC, and certification claims require exact supporting wording_basis. Never infer FSC certification from EcoMax or a generic environmental label.

WRITER-OWNED PROSE:
{review_text[:12000]}

EVIDENCE MANIFEST:
{json.dumps(evidence_manifest, ensure_ascii=False)[:22000]}
'''


def validate_review_output(result: ReviewResult, review_text: str | None = None, valid_fact_ids: set[str] | None = None) -> ReviewResult:
    if result.status == 'pass' and result.failures:
        raise ValueError('review status pass cannot include failures')
    if result.status == 'fail' and not result.failures:
        raise ValueError('review status fail requires failures')
    for failure in result.failures:
        if review_text is not None and failure.offending_quote not in review_text:
            raise ValueError('review failure offending_quote is not an exact substring of the reviewed prose')
        if valid_fact_ids is not None and failure.contradicted_fact_id not in valid_fact_ids:
            raise ValueError(f'review failure cites unknown fact id {failure.contradicted_fact_id}')
    return result


def review_brief(
    con: sqlite3.Connection,
    run_id: int,
    analysis: dict[str, Any],
    brief_text: str,
    env: dict[str, str],
    data_dir: Path,
    review_attempt: int,
    prose: BriefProse | None = None,
) -> tuple[ReviewResult, float | None, dict[str, int]]:
    full_manifest = build_evidence_manifest(analysis)
    review_text = cited_prose_review_text(prose) if prose is not None else extract_writer_owned_review_text(brief_text)
    facts = reviewer_facts(analysis)
    valid_fact_ids = {str(fact['id']) for fact in facts}
    manifest = {
        'run_id': full_manifest.get('run_id'),
        'week_of_label': full_manifest.get('week_of_label'),
        'evidence_policy': full_manifest.get('evidence_policy'),
        'counts': full_manifest.get('counts'),
        'reviewer_facts': facts,
    }
    reviewer_input = ReviewerInput(
        run_id=run_id,
        review_attempt=review_attempt,
        review_text=review_text,
        evidence_manifest=manifest,
    )
    output, usage, cost, _input_ref, _output_ref = run_structured_agent(
        con,
        run_id=run_id,
        agent_name='reviewer',
        step_key=f'brief_review_attempt_{review_attempt}',
        purpose=f'weekly_brief_review:attempt_{review_attempt}',
        input_model=reviewer_input,
        input_payload=reviewer_input.model_dump(mode='json'),
        output_type=review_result_type_for(review_text, valid_fact_ids),
        system_prompt='You are a strict evidence reviewer for competitive-analysis briefs. Return only the structured output requested.',
        user_prompt=reviewer_prompt(review_text, manifest, review_attempt),
        model_settings={
            'max_tokens': 4000,
            'temperature': 0.0,
            'openai_reasoning_effort': 'none',
            'extra_body': {'usage': {'include': True}},
        },
        env=env,
        artifact_root=Path(data_dir) / 'agent_runs' / f'run_{run_id}' / 'reviewer',
        timeout=180,
        attempt=review_attempt,
    )
    return validate_review_output(output, review_text, valid_fact_ids), cost, usage


def validate_brief_format(text: str) -> list[str]:
    errors = []
    required = [
        r'^##\s+1\.\s+What competitors are pushing',
        r'^##\s+2\.\s+Where we are cheaper or dearer',
        r'^##\s+3\.\s+Gaps in our range',
        r'^##\s+4\.\s+Needs checking',
        r'^##\s+5\.\s+Recommendations',
        r'^##\s+6\.\s+Evidence appendix',
    ]
    for pattern in required:
        if not re.search(pattern, text, re.I | re.M):
            errors.append(f'missing section: {pattern}')
    if '[insert' in text.lower():
        errors.append('placeholder text remains')
    match = re.search(r'^##\s+5\.\s+Recommendations.*?$(.*?)(?=^##\s+6\.|\Z)', text, re.I | re.M | re.S)
    rec_section = match.group(1) if match else ''
    recs = re.findall(r'^\d+\.\s+\*\*Manager suggestion', rec_section, re.M)
    if not 3 <= len(recs) <= 5:
        errors.append(f'recommendation numbered item count is {len(recs)}, expected 3-5')
    return errors


def validate_brief_content(text: str, analysis: dict[str, Any]) -> list[str]:
    errors = []
    if analysis['week_of_label'] not in text:
        errors.append('week_of_label missing or incorrect')
    if not re.search(r'^\*?\*?Prepared by:\*?\*?\s*' + re.escape(PREPARED_BY) + r'\s*$', text, re.M):
        errors.append('prepared_by missing or incorrect')
    first = text.split('## 1. What competitors are pushing', 1)[-1].split('## 2.', 1)[0]
    promoted_match = re.search(
        r'^###\s+1b\.\s+Promoted products\s*\n(.*?)(?=^##\s+2\.|\Z)',
        first,
        re.I | re.M | re.S,
    )
    promoted_section = promoted_match.group(1) if promoted_match else ''
    pushed_rows = [ln for ln in promoted_section.splitlines() if ln.startswith('|')]

    def push_display_names(item: dict[str, Any]) -> list[str]:
        product = item.get('product') or ''
        return list(dict.fromkeys(x for x in (product, campaign_display_name(product)) if x))

    pushed_products = [
        x for x in analysis.get('promotion_pushes', [])
        if x.get('item_type') != 'campaign'
    ]
    missing_pushes = [
        x['product'] for x in pushed_products
        if x.get('product') and not any(
            name in row
            for row in pushed_rows
            for name in push_display_names(x)
        )
    ]
    if missing_pushes:
        errors.append(f'missing pushed items: {len(missing_pushes)}')
    for item in pushed_products:
        product = item.get('product')
        names = push_display_names(item)
        if not product:
            continue
        line = next((ln for ln in pushed_rows if any(name in ln for name in names)), '')
        if not line:
            continue
        required_values = []
        if item.get('regular_price') is not None:
            required_values.append(('regular', f"${item['regular_price']:.2f}"))
        if item.get('sale_price') is not None:
            required_values.append(('sale', f"${item['sale_price']:.2f}"))
        if item.get('discount_percent') is not None:
            required_values.append(('discount', f"{item['discount_percent']:.1f}%"))
        wrong = [f'{label} must be {value}' for label, value in required_values if value not in line]
        if wrong:
            errors.append(f'wrong pushed-item price for {product}: ' + ', '.join(wrong))
        if item.get('competitor_url') and item['competitor_url'] not in line:
            errors.append(f'missing source link for pushed item {product}')
    deep_match = re.search(r'Deepest (?:verified )?discounts', first, re.I)
    deep_part = first[deep_match.end():] if deep_match else ''
    missing_deep_names = [x['product'] for x in analysis.get('deepest_discounts_this_week', []) if x.get('product') and x['product'] not in deep_part]
    if missing_deep_names:
        errors.append('deepest discounts must contain exactly these analysis items: ' + '; '.join(missing_deep_names))
    if analysis.get('different_material_alternatives') and 'different-material alternative' not in text.lower():
        errors.append('different-material alternatives label missing')
    for row in analysis.get('needs_checking', []):
        if 'no usable WSL price' in row.get('manual_review_reason', '') and not re.search(r'not (caused by the close-second rule|because of (the )?close-second)', text, re.I):
            errors.append('porcelain/no-price manual-review explanation missing')
            break
    return errors


def generate_writer_prose(
    con: sqlite3.Connection,
    run_id: int,
    analysis: dict[str, Any],
    env: dict[str, str],
    data_dir: Path,
    writer_round: int = 1,
    reviewer_feedback: list[str] | None = None,
) -> tuple[BriefProse, float, dict[str, int]]:
    usage_total = {'input': 0, 'output': 0, 'cache_read': 0, 'cache_write': 0, 'reasoning': 0, 'requests': 0}
    total_cost = 0.0
    prose: BriefProse | None = None
    errors: list[str] = []
    raw_text = ''
    raw_dir = Path(data_dir) / 'llm_raw' / f'run_{run_id}'
    raw_dir.mkdir(parents=True, exist_ok=True)
    artifact_root = Path(data_dir) / 'agent_runs' / f'run_{run_id}' / 'writer'

    for attempt in (1, 2):
        facts = writer_facts(analysis)
        prompt = writer_prose_prompt(analysis, facts, errors or None, reviewer_feedback)
        writer_input = WriterInput(run_id=run_id, analysis={'facts': facts}, retry_errors=errors, reviewer_feedback=reviewer_feedback or [])
        try:
            output, usage, cost, _input_ref, _output_ref = run_structured_agent(
                con,
                run_id=run_id,
                agent_name='writer',
                step_key=f'brief_round_{writer_round}_attempt_{attempt}',
                purpose=f'weekly_brief_prose:round_{writer_round}:attempt_{attempt}',
                input_model=writer_input,
                input_payload=writer_input.model_dump(mode='json'),
                output_type=BriefProse,
                system_prompt='You write concise competitive-analysis prose. Return only the structured output requested.',
                user_prompt=prompt,
                model_settings={
                    'max_tokens': 6000,
                    'temperature': .2,
                    'openai_reasoning_effort': 'low',
                    'extra_body': {'usage': {'include': True}},
                },
                env=env,
                artifact_root=artifact_root,
                timeout=180,
                attempt=attempt,
            )
        except Exception as exc:
            errors = [f'writer structured output failed: {type(exc).__name__}: {str(exc)[:300]}']
            continue
        for key in usage_total:
            usage_total[key] += int(usage.get(key) or 0)
        total_cost += float(cost or 0.0)
        raw_text = json.dumps(output.model_dump(mode='json'), ensure_ascii=False)
        (raw_dir / f'weekly_brief_prose_round_{writer_round}_attempt_{attempt}.txt').write_text(raw_text, encoding='utf-8')
        prose, errors = validate_writer_prose_payload(output.model_dump(mode='json'), facts)
        if prose is not None:
            return prose, total_cost, usage_total

    path = Path(data_dir) / 'reports' / f'run_{run_id}'
    path.mkdir(parents=True, exist_ok=True)
    invalid_path = path / f'weekly_brief_prose_round_{writer_round}.invalid.txt'
    invalid_path.write_text(raw_text, encoding='utf-8')
    con.execute('INSERT INTO reports(run_id,report_type,markdown_path,model,status,cost_usd,created_at) VALUES(?,?,?,?,?,?,?)',
                (run_id, 'weekly_brief', str(invalid_path), env['OPENROUTER_MODEL'], 'failed_format_check', total_cost, utc_now()))
    con.commit()
    raise RuntimeError('weekly brief prose failed validation: ' + '; '.join(errors))


def stamp_unreviewed_brief(text: str, reason: str) -> str:
    marker = f'> **UNREVIEWED: reviewer error** — {reason.strip()}'
    title = '# Warehouse Stationery — Weekly Competitive Brief vs OfficeMax'
    if text.startswith(title):
        return text.replace(title, title + '\n\n' + marker, 1)
    return marker + '\n\n' + text


def write_validated_brief(
    con: sqlite3.Connection,
    run_id: int,
    analysis: dict[str, Any],
    prose: BriefProse,
    env: dict[str, str],
    data_dir: Path,
    cost_usd: float,
    record_report: bool = True,
    unreviewed_reason: str | None = None,
    output_filename: str = 'weekly_brief.md',
) -> tuple[str, str]:
    text = render_deterministic_brief(analysis, prose)
    errors = validate_brief_format(text) + validate_brief_content(text, analysis)
    path = Path(data_dir) / 'reports' / f'run_{run_id}'
    path.mkdir(parents=True, exist_ok=True)
    if errors:
        invalid_path = path / 'weekly_brief.invalid.md'
        invalid_path.write_text(text, encoding='utf-8')
        if record_report:
            con.execute('INSERT INTO reports(run_id,report_type,markdown_path,model,status,cost_usd,created_at) VALUES(?,?,?,?,?,?,?)',
                        (run_id, 'weekly_brief', str(invalid_path), env['OPENROUTER_MODEL'], 'failed_format_check', cost_usd, utc_now()))
            con.commit()
        raise RuntimeError('weekly brief failed format validation: ' + '; '.join(errors))
    if unreviewed_reason:
        text = stamp_unreviewed_brief(text, unreviewed_reason)
    final_path = path / output_filename
    final_path.write_text(text, encoding='utf-8')
    if output_filename == 'weekly_brief.md':
        # The markdown remains the Reviewer-checked source. Derive the complete HTML
        # report and stable product CSV only after validation succeeds.
        from .full_report import write_full_report_outputs
        write_full_report_outputs(con, run_id, analysis, data_dir)
    if record_report:
        con.execute('INSERT INTO reports(run_id,report_type,markdown_path,model,status,cost_usd,created_at) VALUES(?,?,?,?,?,?,?)',
                    (run_id, 'weekly_brief', str(final_path), env['OPENROUTER_MODEL'], 'completed', cost_usd, utc_now()))
        con.commit()
    return str(final_path), text


def brief(con: sqlite3.Connection, run_id: int, analysis: dict[str, Any], env: dict[str, str], data_dir: Path) -> tuple[str, float | None, dict[str, int]]:
    """Generate a brief with deterministic tables/numbers and LLM-written prose only."""
    prose, total_cost, usage_total = generate_writer_prose(con, run_id, analysis, env, data_dir)
    path, _text = write_validated_brief(con, run_id, analysis, prose, env, data_dir, total_cost)
    return path, total_cost, usage_total
