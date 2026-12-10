from __future__ import annotations

import base64
import hashlib
import html
import io
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from PIL import Image

from .analysis import (
    analyze,
    campaign_display_name,
    manager_price_headline,
    _comparison_price_values,
    _manager_price_rows,
)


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


def promo_highlights(analysis: dict[str, Any], limit: int = 6) -> list[dict[str, Any]]:
    rows = []
    seen = set()
    for item in analysis.get('promotion_pushes', []):
        if item.get('item_type') == 'campaign':
            continue
        key = item.get('competitor_url') or item.get('product')
        if key in seen:
            continue
        seen.add(key)
        offer = item.get('discount_text') or item.get('promo_text') or ''
        if not re.search(r'multi\s*buy|free ', offer, re.I):
            continue
        dates = ''
        if item.get('start_date') and item.get('end_date'):
            dates = f" ({item['start_date']} to {item['end_date']})"
        rows.append({'product': item.get('product'), 'url': item.get('competitor_url'), 'label': item.get('promo_label'), 'offer': offer + dates, 'price': item.get('sale_price')})
        if len(rows) >= limit:
            break
    return rows


def category_summary_rows(analysis: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for row in _manager_price_rows(analysis):
        count = len(row['items'])
        mean_delta = float(row['mean_delta'])
        mean_pct = row.get('mean_pct')
        measure = next(iter(row['measures'])) if len(row['measures']) == 1 else 'comparison unit'
        rows.append({
            'category': row['category'], 'count': count, 'direction': 'WS dearer' if mean_delta > 0 else 'WS cheaper' if mean_delta < 0 else 'equal',
            'gap': abs(mean_delta), 'pct': abs(mean_pct) if mean_pct is not None else None,
            'measure': measure,
        })
    return rows


def price_comparison_rows(analysis: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for item in analysis.get('price_gaps', []):
        comp, ws, delta, pct, measure = _comparison_price_values(item)
        rows.append({
            'product': item.get('product'), 'competitor_url': item.get('evidence', {}).get('competitor_url'),
            'ws_url': item.get('evidence', {}).get('ws_url'), 'comp': comp, 'ws': ws, 'delta': delta,
            'pct': pct, 'measure': measure,
        })
    return rows


def compact_reason(text: str, length: int = 120) -> str:
    text = re.sub(r'\s+', ' ', text or '').strip()
    first = re.split(r'(?<=[.!?])\s+', text)[0]
    return first if len(first) <= length else first[:length - 1].rsplit(' ', 1)[0] + '…'


def compliance_note(analysis: dict[str, Any]) -> str:
    skipped = [x for x in analysis.get('campaign_capture_summaries', []) if 'robots_disallowed' in str(x.get('skip_reason') or '')]
    if not skipped:
        return ''
    names = '; '.join(campaign_display_name(x.get('campaign_name')) for x in skipped)
    return f'{names} was excluded because its target URL is disallowed by robots.txt.'


def render_manager_markdown(analysis: dict[str, Any], canonical_filename: str = 'weekly_brief.md') -> str:
    headlines = digest_headlines(analysis)
    checks = digest_checks(analysis)
    home = homepage_fact_rows(analysis)
    categories = category_summary_rows(analysis)
    promos = promo_highlights(analysis, limit=10)
    note = compliance_note(analysis)
    lines = [
        '# Warehouse Stationery — Manager digest vs OfficeMax', '',
        f"**Week of:** {analysis['week_of_label']}  ",
        f"**Run:** {analysis['run_id']}  ",
        f'**Canonical detail:** [{canonical_filename}]({canonical_filename}) — Reviewer-checked source with full tables and evidence.', '',
        'Use this digest for the weekly scan; the canonical brief remains the evidence of record.', '',
        '## First screen', '',
        '### Headlines', '',
    ]
    lines += [f"- {x['text']}" for x in headlines] or ['- No accepted price gaps were available.']
    if note:
        lines.append(f'- Compliance note: {note}')
    lines += ['', '### Suggested checks', '']
    lines += [f'- {x}' for x in checks]
    lines += ['', '## Homepage this week', '', '| Position | Campaign tile | Capture | Products found |', '|---:|---|---|---:|']
    for row in home:
        lines.append(f"| {row['position'] or 'n/a'} | {row['name']} | {row['status']} | {'n/a' if row['products_found'] is None else row['products_found']} |")
    lines += ['', '## Price comparison summary', '', 'Positive gaps mean WS is dearer. Full line-level comparisons are in the canonical brief.', '', '| Category | Products | Direction | Typical gap |', '|---|---:|---|---:|']
    for row in categories:
        unit = '' if row['measure'] == 'item' else ' per item' if row['measure'] == 'item_unit' else f" per {row['measure']}"
        count = '1 product' if row['count'] == 1 else f"{row['count']} products"
        lines.append(f"| {row['category']} | {count} | {row['direction']} | ${row['gap']:.2f} inc GST ({pct_text(row['pct'])}){unit} |")
    captures = analysis.get('campaign_capture_summaries', [])
    if captures:
        lines += ['', '## Campaign capture summary', '', 'Compact operational counts only; use the canonical brief for campaign comparison detail.', '', '| Campaign | Captured | Eligible new unique | Compared | Captured — not compared |', '|---|---:|---:|---:|---:|']
        for item in captures:
            status_note = ' (excluded for robots compliance)' if item.get('compliance_excluded') else ''
            lines.append(f"| {campaign_display_name(item.get('campaign_name'))}{status_note} | {int(item.get('products_captured') or 0)} | {int(item.get('new_unique') or 0)} | {int(item.get('compared') or 0)} | {int(item.get('captured_not_compared') or 0)} |")

    campaign_findings = []
    for item in captures:
        for comparison in (item.get('top_comparisons') or [])[:1]:
            pct = comparison.get('pct_delta')
            if pct is None:
                continue
            direction = 'WS is dearer' if comparison.get('direction') == 'ws_dearer' else 'WS is cheaper' if comparison.get('direction') == 'ws_cheaper' else 'no clear direction'
            campaign_findings.append(f"- {campaign_display_name(item.get('campaign_name'))}: {direction} by {pct_text(abs(float(pct)))} on {comparison.get('product')}.")
    if campaign_findings:
        lines += ['', '## Campaign quick findings', ''] + campaign_findings

    promo_counts = {}
    seen_products = set()
    for item in analysis.get('promotion_pushes', []):
        if item.get('item_type') == 'campaign':
            continue
        key = item.get('competitor_url') or item.get('product')
        if key in seen_products:
            continue
        seen_products.add(key)
        label = item.get('promo_label') or 'UNKNOWN'
        promo_counts[label] = promo_counts.get(label, 0) + 1
    if promo_counts:
        lines += ['', '## Promotion type mix', '', '| Promotion type | Unique products |', '|---|---:|']
        for label, count in sorted(promo_counts.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f'| {label} | {count} |')

    if promos:
        lines += ['', '## Promotion mechanics to notice', '']
        for item in promos:
            label = f" — {item['label']}" if item.get('label') else ''
            lines.append(f"- {item['product']}: {item['offer']}; current price {money(item.get('price'))}{label}.")
    comparisons = price_comparison_rows(analysis)
    if comparisons:
        lines += ['', '## Accepted price comparisons — compact view', '', 'These are matched like-for-like comparisons. Positive difference means WS is dearer.', '', '| Product | OfficeMax | WS | Difference |', '|---|---:|---:|---:|']
        for item in comparisons:
            qualifier = '' if item['measure'] == 'item' else ' per item' if item['measure'] == 'item_unit' else f" per {item['measure']}"
            direction = 'WS dearer' if (item['delta'] or 0) > 0 else 'WS cheaper' if (item['delta'] or 0) < 0 else 'equal'
            lines.append(f"| {item['product']} | {money(item['comp'])}{qualifier} | {money(item['ws'])}{qualifier} | {direction} by {money(abs(item['delta'] or 0))}{qualifier} ({pct_text(abs(item['pct']) if item['pct'] is not None else None)}) |")

    confirmed = [x for x in analysis.get('gaps_confirmed', []) if x.get('range_scope') != 'outside_our_range']
    outside = [x for x in analysis.get('gaps_confirmed', []) if x.get('range_scope') == 'outside_our_range']
    if confirmed:
        lines += ['', '## Confirmed range gaps — compact scan', '', f'{len(confirmed)} in-scope promoted products have no confirmed WS equivalent. The detailed reasons and evidence links stay in the canonical brief.', '']
        for item in confirmed:
            lines.append(f"- {item['product']} — {compact_reason(item.get('reason'))}")
    if outside:
        lines += ['', '### Outside the WS range', '']
        for item in outside:
            lines.append(f"- {item['product']} — {compact_reason(item.get('reason'))}")
    checking = analysis.get('needs_checking', [])
    if checking:
        lines += ['', '## Matches needing checking', '', f'{len(checking)} possible matches need human review before being used as price comparisons.', '']
        for item in checking:
            conf = item.get('confidence')
            conf_text = 'n/a' if conf is None else f'{float(conf):.2f}'
            lines.append(f"- {item.get('product')} ↔ {item.get('candidate')} (confidence {conf_text})")

    lines += [
        '', '## Detail deliberately omitted here', '',
        f'The full promoted-product table, all accepted line-level comparisons, range-gap rows, needs-checking rows and evidence appendix are in [{canonical_filename}]({canonical_filename}).',
        '', '## Method detail', '',
        f"- Accepted price comparisons: {len(analysis.get('price_gaps', []))}.",
        f"- Promoted products in canonical facts: {len([x for x in analysis.get('promotion_pushes', []) if x.get('item_type') != 'campaign'])}.",
        f"- Needs-checking rows: {len(analysis.get('needs_checking', []))}.",
        '- Prices are GST-inclusive unless explicitly labelled ex GST; multi-buy prices are quantity mechanics, not was/now discounts.',
    ]
    return '\n'.join(lines) + '\n'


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


def homepage_thumbnail(run_dir: Path) -> tuple[str, int]:
    path = run_dir / '01_https-www.officemax.co.nz.clean.png'
    if not path.exists():
        path = run_dir / '01_https-www.officemax.co.nz.png'
    if not path.exists():
        return '', 0
    image = Image.open(path).convert('RGB')
    # First-screen homepage evidence: hero plus campaign tiles. The full-page image remains in run artifacts.
    image = image.crop((0, 0, image.width, min(540, image.height)))
    width = 280
    image = image.resize((width, round(image.height * width / image.width)), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, format='JPEG', quality=20, optimize=True)
    data = buffer.getvalue()
    return 'data:image/jpeg;base64,' + base64.b64encode(data).decode('ascii'), len(data)


def render_manager_html(analysis: dict[str, Any], campaign_rows: list[dict[str, Any]], canonical_path: Path, run_dir: Path) -> str:
    gaps = analysis.get('price_gaps', [])
    pushes = [x for x in analysis.get('promotion_pushes', []) if x.get('item_type') != 'campaign']
    headlines = digest_headlines(analysis)
    checks = digest_checks(analysis)
    home = homepage_fact_rows(analysis)
    categories = category_summary_rows(analysis)
    promos = promo_highlights(analysis)
    note = compliance_note(analysis)
    image, image_bytes = homepage_thumbnail(run_dir)
    md_hash = hashlib.sha256(canonical_path.read_bytes()).hexdigest()
    home_html = ''.join(f'<tr><td class="num">{r["position"] or "n/a"}</td><td>{esc(r["name"])}</td><td>{esc(r["status"])}</td><td class="num">{"n/a" if r["products_found"] is None else r["products_found"]}</td></tr>' for r in home)
    cat_html = ''.join(f'<tr><td>{esc(r["category"])}</td><td class="num">{r["count"]}</td><td>{esc(r["direction"])}</td><td class="num">${r["gap"]:.2f} ({pct_text(r["pct"])})</td></tr>' for r in categories)
    promo_html = ''.join(f'<li><a href="{esc(p.get("url"))}">{esc(p["product"])}</a> — {esc(p["offer"])}; {money(p.get("price"))}</li>' for p in promos)
    comparisons = price_comparison_rows(analysis)
    comp_rows = ''.join(
        f'<tr><td><a href="{esc(c.get("competitor_url"))}">{esc(c["product"])}</a></td><td class="num">{money(c["comp"])}</td><td class="num"><a href="{esc(c.get("ws_url"))}">{money(c["ws"])}</a></td><td class="num">{money(abs(c["delta"] or 0))} ({pct_text(abs(c["pct"]) if c["pct"] is not None else None)})</td></tr>'
        for c in comparisons
    )
    confirmed = [x for x in analysis.get('gaps_confirmed', []) if x.get('range_scope') != 'outside_our_range']
    checking = analysis.get('needs_checking', [])
    range_html = ''.join(f'<li>{esc(x["product"])} — {esc(compact_reason(x.get("reason")))}</li>' for x in confirmed[:12])
    check_html = ''.join(f'<li>{esc(x.get("product"))} ↔ {esc(x.get("candidate"))} ({float(x.get("confidence") or 0):.2f})</li>' for x in checking[:8])
    facts = {
        'run_id': analysis['run_id'], 'markdown_sha256': md_hash,
        'price_gap_count': len(gaps), 'promoted_product_count': len(pushes),
        'needs_checking_count': len(analysis.get('needs_checking', [])),
        'confirmed_range_gap_count': len(analysis.get('gaps_confirmed', [])),
        'homepage_row_count': len(home), 'category_count': len(categories),
        'thumbnail_source': 'saved homepage screenshot crop', 'thumbnail_jpeg_bytes': image_bytes,
        'source': 'canonical weekly_brief.md facts; full row-level detail linked rather than duplicated',
    }
    return f'''<!doctype html><html><head><meta charset="utf-8"><title>Manager digest — run {analysis['run_id']}</title><style>body{{font-family:Arial,sans-serif;margin:28px;color:#1d2939}}h1{{font-size:24px;margin-bottom:2px}}h2{{font-size:18px;margin:18px 0 8px}}.meta{{color:#667085;font-size:12px}}.warn{{border-left:4px solid #f79009;background:#fffaeb;padding:8px;margin:10px 0}}.cards{{display:grid;grid-template-columns:repeat(4,1fr);gap:8px}}.card{{border:1px solid #d0d5dd;border-radius:8px;padding:9px;background:#f9fafb;font-size:12px}}.card b{{font-size:20px}}.panel{{border:1px solid #d0d5dd;border-radius:9px;padding:12px;margin-top:12px;overflow-x:auto}}table{{border-collapse:collapse;width:100%;font-size:12px}}th,td{{border-bottom:1px solid #eaecf0;padding:5px;text-align:left;vertical-align:top}}th{{background:#f2f4f7}}.num{{text-align:right}}.home{{display:grid;grid-template-columns:1.6fr .7fr;gap:12px}}.homeimg{{width:100%;border:1px solid #d0d5dd;border-radius:6px}}svg{{width:100%;height:auto}}.zero{{stroke:#98a2b3}}.dearer{{fill:#d92d20}}.cheaper{{fill:#079455}}.matched{{fill:#079455}}.nomatch{{fill:#f79009}}.notcompared{{fill:#98a2b3}}.promo{{fill:#175cd3}}.tick,.value,.axis{{font-size:10.5px;fill:#344054}}a{{color:#175cd3}}li{{margin:4px 0}}</style></head><body>
<h1>Weekly manager digest — OfficeMax vs Warehouse Stationery</h1><div class="meta">Run {analysis['run_id']} · {esc(analysis['week_of_label'])} · canonical detail: <a href="weekly_brief.md">weekly_brief.md</a> · canonical checksum {md_hash[:12]}</div>
{f'<div class="warn"><b>Compliance note:</b> {esc(note)}</div>' if note else ''}
<div class="cards"><div class="card">Promoted products<br><b>{len(pushes)}</b></div><div class="card">Accepted comparisons<br><b>{len(gaps)}</b></div><div class="card">Campaign pages<br><b>{len(campaign_rows)}</b></div><div class="card">Needs checking<br><b>{len(analysis.get('needs_checking', []))}</b></div></div>
<section class="panel"><h2>Homepage this week</h2><div class="home"><table><thead><tr><th>Pos</th><th>Campaign tile</th><th>Capture</th><th>Products</th></tr></thead><tbody>{home_html}</tbody></table><div>{f'<img class="homeimg" src="{image}" alt="Saved OfficeMax homepage screenshot">' if image else ''}</div></div></section>
<section class="panel"><h2>Headlines and suggested checks</h2><ul>{''.join('<li>'+esc(x['text'])+'</li>' for x in headlines)}</ul><b>Suggested checks</b><ul>{''.join('<li>'+esc(x)+'</li>' for x in checks)}</ul></section>
<section class="panel"><h2>Price gap by product</h2>{price_gap_chart(gaps)}<table><thead><tr><th>Category</th><th>Products</th><th>Direction</th><th>Typical gap</th></tr></thead><tbody>{cat_html}</tbody></table></section>
<section class="panel"><h2>Campaign coverage</h2>{campaign_chart(campaign_rows)}</section>
<section class="panel"><h2>Promotion type mix</h2>{promo_mix_chart(pushes)}</section>
<section class="panel"><h2>Accepted price comparisons — compact view</h2><table><thead><tr><th>Product</th><th>OfficeMax</th><th>WS</th><th>Absolute gap</th></tr></thead><tbody>{comp_rows}</tbody></table></section>
<details class="panel"><summary><b>Confirmed range gaps ({len(confirmed)}) and matches needing checking ({len(checking)})</b></summary><h2>Confirmed range gaps — first 12</h2><ul>{range_html}</ul><h2>Needs checking — first 8</h2><ul>{check_html}</ul><p class="meta">Remaining rows are in the canonical brief.</p></details>
<section class="panel"><h2>Promotion mechanics to notice</h2><ul>{promo_html}</ul><p class="meta">Full evidence and method detail are intentionally omitted here; see the canonical brief.</p></section>
<script type="application/json" id="facts">{json.dumps(facts, sort_keys=True).replace('</', '<\\/')}</script>
</body></html>'''


def write_manager_digest(con: sqlite3.Connection, run_id: int, data_dir: Path) -> tuple[Path, Path, dict[str, Any]]:
    analysis = analyze(con, run_id, persist=False)
    report_dir = Path(data_dir) / 'reports' / f'run_{run_id}'
    canonical = report_dir / 'weekly_brief.md'
    markdown = render_manager_markdown(analysis)
    md_path = report_dir / 'weekly_brief_manager.md'
    md_path.write_text(markdown, encoding='utf-8')
    rows = campaign_status_rows(con, run_id, analysis)
    html_text = render_manager_html(analysis, rows, canonical, Path(data_dir) / f'run_{run_id}' / 'officemax')
    html_path = report_dir / 'weekly_brief_manager.html'
    html_path.write_text(html_text, encoding='utf-8')
    return md_path, html_path, analysis
