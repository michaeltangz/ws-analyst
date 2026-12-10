from __future__ import annotations

import html
import re
import sqlite3
from typing import Any

from .analysis import campaign_display_name, manager_price_headline


def esc(value: Any) -> str:
    return html.escape('' if value is None else str(value), quote=True)

def money(value: float | None) -> str:
    return 'n/a' if value is None else f'${float(value):.2f} inc GST'

def pct_text(value: float | None) -> str:
    if value is None:
        return 'n/a'
    rounded = round(float(value), 1)
    return f'{int(rounded)}%' if rounded.is_integer() else f'{rounded:.1f}%'

def homepage_fact_rows(analysis: dict[str, Any]) -> list[dict[str, Any]]:
    items = [x for x in analysis.get('promotion_pushes', []) if x.get('item_type') == 'campaign']
    capture_by_url = {}
    for summary in analysis.get('campaign_capture_summaries', []):
        for url in (summary.get('final_url'), summary.get('url')):
            if url:
                capture_by_url[url] = summary
    rows = []
    for item in sorted(items, key=lambda x: (0 if x.get('surface') == 'homepage_hero' else 1, x.get('position_index') or 999)):
        capture = capture_by_url.get(item.get('competitor_url') or '')
        if capture:
            status = capture.get('capture_status') or 'unknown'
            reason = str(capture.get('skip_reason') or '')
            if reason:
                status += f' — {reason}'
            found = int(capture.get('products_captured') or 0)
        else:
            status = 'n/a — not a selected product-grid campaign' if item.get('surface') == 'homepage_hero' else 'not captured'
            found = None
        rows.append({
            'surface': item.get('surface'), 'position': item.get('position_index'),
            'name': campaign_display_name(item.get('product')), 'target': item.get('competitor_url'),
            'status': status, 'products_found': found,
        })
    return rows

def digest_headlines(analysis: dict[str, Any]) -> list[dict[str, Any]]:
    gaps = [x for x in analysis.get('price_gaps', []) if x.get('direction') in {'ws_dearer', 'ws_cheaper'}]
    gaps.sort(key=lambda x: abs(float(x.get('shelf_price_pct_delta') if x.get('shelf_price_pct_delta') is not None else x.get('pct_delta') or 0)), reverse=True)
    return [{'text': manager_price_headline(x), 'product': x.get('product')} for x in gaps[:3]]

def digest_checks(analysis: dict[str, Any]) -> list[str]:
    gaps = [x for x in analysis.get('price_gaps', []) if x.get('direction') in {'ws_dearer', 'ws_cheaper'}]
    gaps.sort(key=lambda x: abs(float(x.get('shelf_price_pct_delta') if x.get('shelf_price_pct_delta') is not None else x.get('pct_delta') or 0)), reverse=True)
    return [f"Shelf-ticket and pack-size check: {(x.get('product') or '').removeprefix('OfficeMax ')}." for x in gaps[:3]]

def compliance_note(analysis: dict[str, Any]) -> str:
    skipped = [x for x in analysis.get('campaign_capture_summaries', []) if 'robots_disallowed' in str(x.get('skip_reason') or '')]
    if not skipped:
        return ''
    names = '; '.join(campaign_display_name(x.get('campaign_name')) for x in skipped)
    return f'{names} was excluded because its target URL is disallowed by robots.txt.'

def short_label(text: str, length: int = 34) -> str:
    text = re.sub(r'\s+', ' ', text or '').strip()
    return text if len(text) <= length else text[:length - 1].rsplit(' ', 1)[0] + '…'

def label_lines(text: str, width: int = 34, max_lines: int = 2) -> list[str]:
    """Wrap chart labels so product names remain legible instead of overlapping bars."""
    text = re.sub(r'\s+', ' ', text or '').strip()
    words = text.split()
    lines: list[str] = []
    current = ''
    for word in words:
        candidate = (current + ' ' + word).strip()
        if len(candidate) <= width or not current:
            current = candidate
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    if len(lines) > max_lines:
        kept = lines[:max_lines]
        rest = ' '.join(lines[max_lines - 1:])
        kept[-1] = short_label(rest, width)
        lines = kept
    return lines[:max_lines]

def svg_multiline_label(text: str, x: int, y: int, width: int = 34) -> str:
    lines = label_lines(text, width=width)
    if len(lines) == 1:
        return f'<text x="{x}" y="{y+12}" class="tick">{esc(lines[0])}</text>'
    return (f'<text x="{x}" y="{y+2}" class="tick"><tspan x="{x}" dy="0">{esc(lines[0])}</tspan>'
            f'<tspan x="{x}" dy="12">{esc(lines[1])}</tspan></text>')

def price_gap_chart(gaps: list[dict[str, Any]]) -> str:
    rows = sorted(gaps, key=lambda x: abs(float(x.get('pct_delta') or 0)), reverse=True)[:8]
    width, row_h, plot_left, zero, plot_right = 820, 42, 330, 555, 790
    height = 40 + row_h * len(rows)
    positives = [float(x.get('pct_delta') or 0) for x in rows if float(x.get('pct_delta') or 0) > 0]
    negatives = [abs(float(x.get('pct_delta') or 0)) for x in rows if float(x.get('pct_delta') or 0) < 0]
    pos_scale = (plot_right - zero - 42) / max(positives or [1])
    neg_scale = (zero - plot_left - 52) / max(negatives or [1])
    out = [f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Price gap chart">',
           f'<line x1="{zero}" x2="{zero}" y1="18" y2="{height-5}" class="zero"/>',
           f'<text x="{plot_left}" y="13" class="axis">negative = WS cheaper · positive = WS dearer</text>']
    for i, item in enumerate(rows):
        y = 28 + i * row_h
        value = float(item.get('pct_delta') or 0)
        if value >= 0:
            w = max(2, value * pos_scale); x = zero; tx = min(plot_right, x + w + 5)
        else:
            w = max(2, abs(value) * neg_scale); x = zero - w; tx = max(plot_left, x - 48)
        cls = 'dearer' if value >= 0 else 'cheaper'
        out += [svg_multiline_label(item.get('product') or '', 6, y, width=36),
                f'<rect x="{x:.1f}" y="{y}" width="{w:.1f}" height="17" rx="3" class="{cls}"/>',
                f'<text x="{tx:.1f}" y="{y+12}" class="value">{value:+.1f}%</text>']
    return ''.join(out) + '</svg>'

def campaign_chart(rows: list[dict[str, Any]]) -> str:
    width, row_h, left = 820, 40, 245
    height = 36 + row_h * len(rows)
    scale = 500 / max([r['total'] for r in rows] or [1])
    out = [f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Products per campaign chart">']
    for i, row in enumerate(rows):
        y = 22 + i * row_h; x = left
        out.append(svg_multiline_label(row["name"], 6, y, width=28))
        for key, cls in [('matched', 'matched'), ('no_match', 'nomatch'), ('not_compared', 'notcompared')]:
            w = row[key] * scale
            if w:
                out.append(f'<rect x="{x:.1f}" y="{y}" width="{w:.1f}" height="16" class="{cls}"/>')
            x += w
        out.append(f'<text x="{x+5:.1f}" y="{y+12}" class="value">{row["total"]}</text>')
    return ''.join(out) + '</svg>'

def promo_mix_chart(items: list[dict[str, Any]]) -> str:
    counts = {}; seen = set()
    for item in items:
        key = item.get('competitor_url') or item.get('product')
        if key in seen:
            continue
        seen.add(key)
        label = item.get('promo_label') or 'UNKNOWN'
        counts[label] = counts.get(label, 0) + 1
    rows = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:7]
    width, row_h, left = 820, 29, 165
    height = 32 + row_h * len(rows)
    scale = 560 / max([x[1] for x in rows] or [1])
    out = [f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Promotion type mix chart">']
    for i, (label, count) in enumerate(rows):
        y = 20 + i * row_h
        out += [f'<text x="6" y="{y+12}" class="tick">{esc(label)}</text>',
                f'<rect x="{left}" y="{y}" width="{count*scale:.1f}" height="16" rx="3" class="promo"/>',
                f'<text x="{left+count*scale+5:.1f}" y="{y+12}" class="value">{count}</text>']
    return ''.join(out) + '</svg>'

def campaign_status_rows(con: sqlite3.Connection, run_id: int, analysis: dict[str, Any]) -> list[dict[str, Any]]:
    urls_status = {r[0]: r[1] for r in con.execute('SELECT p.product_url,pm.status FROM product_matches pm JOIN products p ON p.id=pm.competitor_product_id WHERE pm.run_id=?', (run_id,))}
    rows = []
    for summary in analysis.get('campaign_capture_summaries', []):
        if summary.get('capture_status') != 'captured':
            continue
        counts = {'matched': 0, 'no_match': 0, 'not_compared': 0}
        seen = set()
        for url, compare_status in con.execute('SELECT canonical_product_url,compare_status FROM campaign_product_links WHERE run_id=? AND campaign_page_id=?', (run_id, summary['campaign_page_id'])):
            if url in seen:
                continue
            seen.add(url)
            if compare_status != 'compared':
                counts['not_compared'] += 1
            elif urls_status.get(url) == 'auto_matched':
                counts['matched'] += 1
            else:
                counts['no_match'] += 1
        counts['name'] = campaign_display_name(summary.get('campaign_name'))
        counts['total'] = sum(counts[k] for k in ('matched', 'no_match', 'not_compared'))
        rows.append(counts)
    return rows
