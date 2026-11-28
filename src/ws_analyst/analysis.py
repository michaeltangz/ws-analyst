from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from openai import OpenAI

from .db import insert_llm_call, utc_now
from .extraction import response_text, usage_and_price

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


def material_only_alternative(product_type: str | None, reason: str | None) -> bool:
    text = normalize_text(f'{product_type or ""} {reason or ""}')
    return 'acrylic' in text and 'glass' in text and ('material' in text or 'construction' in text)


def manual_review_reason(evidence: str | None, confidence: float | None = None, llm_reason: str | None = None) -> str:
    text = evidence or ''
    if 'search result had no price' in text:
        return 'Manual review because the search result had no usable WS price; this was not caused by the close-second rule.'
    if 'close second candidate' in text:
        return 'Manual review because the deterministic rule matcher had a close second candidate.'
    if 'search price was ambiguous' in text:
        return 'Manual review because the search-derived WS price was ambiguous.'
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


def merged_promotion_pushes(con: sqlite3.Connection) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows = list(con.execute(
        'SELECT run_id,product_name,brand,product_url,regular_price,sale_price,discount_percent,discount_text,promo_text FROM promotions ORDER BY run_id,id'
    ))
    merged: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = normalize_text(row['product_name'])
        if not key:
            continue
        item = merged.setdefault(key, {'product': row['product_name'], 'regular_price': None, 'sale_price': None, 'discount_percent': None, 'discount_text': None, 'promo_text': None, 'competitor_url': None, 'latest_promotion_run_id': None})
        item['latest_promotion_run_id'] = int(row['run_id'])
        if row['product_url']:
            item['competitor_url'] = row['product_url']
        if row['sale_price'] is not None:
            item['sale_price'] = row['sale_price']
        if row['regular_price'] is not None:
            item['regular_price'] = row['regular_price']
        if row['discount_percent'] is not None:
            item['discount_percent'] = row['discount_percent']
        if row['discount_text']:
            item['discount_text'] = row['discount_text']
        if row['promo_text']:
            item['promo_text'] = row['promo_text']
    pushes = []
    for item in merged.values():
        if item['discount_percent'] is None and item['regular_price'] and item['sale_price'] is not None:
            item['discount_percent'] = round((item['regular_price'] - item['sale_price']) / item['regular_price'] * 100, 1)
        pushes.append(item)
    pushes.sort(key=lambda x: x['product'] or '')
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
    pushes, deepest = merged_promotion_pushes(con)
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
        if r['status'] == 'manual_review':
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
                item = {
                    'product': r['cn'], 'ws_candidate': r['wn'], 'category': category,
                    'basis': basis, 'unit_label': label, 'delta': delta, 'pct_delta': pct,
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
            if material_only_alternative(r['llm_product_type'], r['llm_reason']):
                gap = {'product': r['cn'], 'type': r['llm_product_type'], 'reason': r['llm_reason'], 'label': 'different-material alternative', 'evidence': ev}
                out['different_material_alternatives'].append(gap)
                if persist:
                    add_find(con, run_id, r['competitor_product_id'], None, 'different_material_alternative', 'low', r['cn'], gap, ev)
            elif r['llm_is_equivalent'] == 0 and r['llm_reason']:
                gap = {'product': r['cn'], 'type': r['llm_product_type'], 'reason': r['llm_reason'], 'evidence': ev}
                out['gaps_confirmed'].append(gap)
                if persist:
                    add_find(con, run_id, r['competitor_product_id'], None, 'confirmed_assortment_gap', 'medium', r['cn'], gap, ev)
            elif not r['llm_product_type']:
                gap = {'product': r['cn'], 'reason': 'search found nothing', 'evidence': ev}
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

    for cat in out['categories'].values():
        for group in cat.values():
            group['signed_mean_delta'] = signed_mean(group.pop('deltas'))
            group['mean_pct_delta'] = signed_mean(group.pop('pct_deltas'))
    if persist:
        con.execute('INSERT INTO analysis_results(run_id,metric_type,segment,value_json,seasonal_flags,created_at) VALUES(?,?,?,?,?,?)',
                    (run_id, 'summary', 'all', json.dumps(out, ensure_ascii=False), json.dumps(flags), utc_now()))
        con.commit()
    return out


def writer_payload(analysis: dict[str, Any]) -> dict[str, Any]:
    payload = dict(analysis)
    observations = payload.pop('promotion_observations', [])
    payload['promotion_observation_count'] = len(observations)
    payload['hit_score_note'] = analysis.get('hit_score')
    return payload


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
    missing_pushes = [x['product'] for x in analysis.get('promotion_pushes', []) if x.get('product') and x['product'] not in first]
    if missing_pushes:
        errors.append(f'missing pushed items: {len(missing_pushes)}')
    for item in analysis.get('promotion_pushes', []):
        product = item.get('product')
        if not product or product not in first:
            continue
        line = next((ln for ln in first.splitlines() if product in ln), '')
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
    deep_part = first.split('Deepest discounts', 1)[-1] if 'Deepest discounts' in first else ''
    missing_deep_names = [x['product'] for x in analysis.get('deepest_discounts_this_week', []) if x.get('product') and x['product'] not in deep_part]
    if missing_deep_names:
        errors.append('deepest discounts must contain exactly these analysis items: ' + '; '.join(missing_deep_names))
    deep_part = first.split('Deepest discounts', 1)[-1] if 'Deepest discounts' in first else ''
    if analysis.get('different_material_alternatives') and 'different-material alternative' not in text.lower():
        errors.append('different-material alternatives label missing')
    for row in analysis.get('needs_checking', []):
        if 'no usable WS price' in row.get('manual_review_reason', '') and not re.search(r'not (caused by the close-second rule|because of (the )?close-second)', text, re.I):
            errors.append('porcelain/no-price manual-review explanation missing')
            break
    return errors


def brief(con: sqlite3.Connection, run_id: int, analysis: dict[str, Any], env: dict[str, str], data_dir: Path) -> tuple[str, float | None, dict[str, int]]:
    client = OpenAI(base_url=env['OPENROUTER_BASE_URL'], api_key=env['OPENROUTER_API_KEY'], timeout=180)
    base_prompt = f'''Write a one-page Markdown weekly competitive brief for Warehouse Stationery using ONLY this JSON analysis. We are Warehouse Stationery; competitor is OfficeMax.

Mandatory output rules:
- Start with title "# Warehouse Stationery — Weekly Competitive Brief vs OfficeMax".
- Use exactly these numbered section headings: ## 1. What competitors are pushing; ## 2. Where we are cheaper or dearer; ## 3. Gaps in our range; ## 4. Needs checking; ## 5. Recommendations; ## 6. Evidence appendix.
- Render the header as "**Week of:** {analysis['week_of_label']}" and "**Prepared by:** {PREPARED_BY}". No placeholders anywhere.
- Section 1 must be compact. Use a Markdown table with one row for every one of the {analysis['pushed_item_count']} pushed items in promotion_pushes: linked product name (Markdown link to competitor_url), regular price with $, sale price with $, % off. Do not write a prose paragraph for each item. Immediately follow it with a compact "Deepest discounts this week" list containing every item in deepest_discounts_this_week. If mentioning the pushed-item count, use exactly {analysis['pushed_item_count']}.
- Accepted matches only are findings; manual_review belongs in Needs checking.
- Split confirmed gaps, possible gaps, and different-material alternatives. Never call possible gaps confirmed range gaps. Material-only acrylic-vs-glass rows are different-material alternatives, not confirmed gaps.
- In Needs checking, explain the exact manual_review_reason. For the porcelain 900x1200 row, state that it is manual review because WS price evidence is missing, not because of close-second; show second_candidates when present.
- Use signed mean delta and mean pct delta in category roll-ups. Never average across different units.
- Recommendations must be exactly 3-5 numbered Markdown list items, each beginning "1. **Manager suggestion" style with the correct number, one item per numbered line.
- State that WS prices come from search snippets and may be out of date until hand-checked CSV accuracy exists.
- Do not invent trends. Every finding must cite source URL/artifact evidence from the JSON.

AUTHORITATIVE PUSHED ROWS (copy these numeric values exactly; do not recalculate or alter them):
{chr(10).join(f"{x['product']} | regular {x['regular_price']:.2f} | sale {x['sale_price']:.2f} | {x['discount_percent']:.1f}% off" for x in analysis['promotion_pushes'])}

DEEPEST DISCOUNT ROWS (include exactly these rows, ranked by percentage discount as supplied):
{chr(10).join(f"{x['product']} | regular {x['regular_price']:.2f} | sale {x['sale_price']:.2f} | {x['discount_percent']:.1f}% off" for x in analysis['deepest_discounts_this_week'])}

JSON:
{json.dumps(writer_payload(analysis), ensure_ascii=False)[:22000]}
'''
    errors: list[str] = []
    text = ''
    usage_total = {'input': 0, 'output': 0, 'cache_read': 0, 'cache_write': 0, 'reasoning': 0, 'requests': 0}
    total_cost = 0.0
    for attempt in (1, 2):
        prompt = base_prompt if attempt == 1 else base_prompt + '\nFORMAT CORRECTION REQUIRED. Fix exactly these validation errors:\n' + '\n'.join(errors)
        resp = client.chat.completions.create(
            model=env['OPENROUTER_MODEL'], messages=[{'role': 'user', 'content': prompt}],
            max_tokens=7000, temperature=.2, reasoning_effort='none', extra_body={'usage': {'include': True}},
        )
        usage, cost = usage_and_price(resp, env['OPENROUTER_MODEL'])
        insert_llm_call(con, run_id, f'weekly_brief:attempt_{attempt}', env['OPENROUTER_MODEL'], usage, cost)
        for key in usage_total:
            usage_total[key] += int(usage.get(key) or 0)
        total_cost += float(cost or 0.0)
        text = response_text(resp)
        errors = validate_brief_format(text) + validate_brief_content(text, analysis)
        if not errors:
            break
    path = Path(data_dir) / 'reports' / f'run_{run_id}'
    path.mkdir(parents=True, exist_ok=True)
    final_path = path / 'weekly_brief.md'
    if errors:
        invalid_path = path / 'weekly_brief.invalid.md'
        invalid_path.write_text(text, encoding='utf-8')
        con.execute('INSERT INTO reports(run_id,report_type,markdown_path,model,status,cost_usd,created_at) VALUES(?,?,?,?,?,?,?)',
                    (run_id, 'weekly_brief', str(invalid_path), env['OPENROUTER_MODEL'], 'failed_format_check', total_cost, utc_now()))
        con.commit()
        raise RuntimeError('weekly brief failed format validation: ' + '; '.join(errors))
    final_path.write_text(text, encoding='utf-8')
    con.execute('INSERT INTO reports(run_id,report_type,markdown_path,model,status,cost_usd,created_at) VALUES(?,?,?,?,?,?,?)',
                (run_id, 'weekly_brief', str(final_path), env['OPENROUTER_MODEL'], 'completed', total_cost, utc_now()))
    con.commit()
    return str(final_path), total_cost, usage_total
