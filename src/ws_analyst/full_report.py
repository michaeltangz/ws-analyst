from __future__ import annotations

import base64
import csv
import hashlib
import html
import io
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PIL import Image

from .product_images import compared_pair_product_rows, init_product_image_schema, jsonld_description
from .analysis import (
    campaign_display_name,
    _item_shelf_values,
    _unit_measure_label,
)
from .report_common import (
    campaign_chart,
    campaign_status_rows,
    compliance_note,
    digest_checks,
    digest_headlines,
    esc,
    homepage_fact_rows,
    price_gap_chart,
    promo_mix_chart,
)

CSV_COLUMNS = [
    'run_id', 'capture_date', 'retailer', 'surface', 'campaign_name', 'position', 'product_name', 'product_url', 'sku',
    'promo_label', 'promo_text', 'promo_start', 'promo_end', 'officemax_price_inc_gst', 'unit_price', 'unit',
    'ws_product_name', 'ws_url', 'ws_price_inc_gst', 'ws_unit_price', 'gap_pct', 'match_status', 'ontology_category',
]


def money_plain(value: float | None) -> str:
    return '' if value is None else f'{float(value):.2f}'


def money_inc(value: float | None) -> str:
    return 'n/a' if value is None else f'${float(value):.2f} inc GST'


def decimal_plain(value: float | None, places: int = 4) -> str:
    if value is None:
        return ''
    return f'{float(value):.{places}f}'.rstrip('0').rstrip('.')


def signed_money_inc(value: float | None) -> str:
    if value is None:
        return 'n/a'
    sign = '+' if value > 0 else '-' if value < 0 else ''
    return f'{sign}${abs(float(value)):.2f} inc GST'


def unit_price_text(value: float | None, unit_label: str | None) -> str:
    if value is None:
        return ''
    unit = _unit_measure_label(unit_label)
    suffix = '' if unit in {'item', 'item_unit'} else f'/{unit}'
    if unit == 'item_unit':
        suffix = '/item'
    return f'${float(value):.2f}{suffix}'


def sku_from_url(url: str | None) -> str:
    match = re.search(r'-(\d+)$', url or '')
    return match.group(1) if match else ''


def product_rows(analysis: dict[str, Any]) -> list[dict[str, Any]]:
    return [x for x in analysis.get('promotion_pushes', []) if x.get('item_type') != 'campaign']


def evidence_url(item: dict[str, Any]) -> str | None:
    return (item.get('evidence') or {}).get('competitor_url')


def lookup_product_facts(con: sqlite3.Connection, run_id: int) -> dict[str, dict[str, Any]]:
    rows = con.execute(
        """
        SELECT p.product_url,p.product_id,p.brand,p.barcode,pr.sku,pr.product_code,pr.price,pr.name
        FROM promotions p
        LEFT JOIN products pr ON pr.id=p.product_id
        WHERE p.run_id=?
        """,
        (run_id,),
    ).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        out.setdefault(row['product_url'], dict(row))
    return out


def clean_campaign_name(name: str) -> str:
    return re.sub(r'\s*\(homepage tile #\d+\)$', '', name or '').strip()


def csv_unit_label(unit_label: str | None, has_unit_price: bool) -> str:
    if not has_unit_price:
        return ''
    label = _unit_measure_label(unit_label)
    return 'item' if label == 'item_unit' else label


def export_report_products_csv(con: sqlite3.Connection, run_id: int, analysis: dict[str, Any], output_path: Path) -> int:
    """Write the stable weekly product-level CSV using the same analysis facts as the report."""
    accepted = {evidence_url(x): x for x in analysis.get('price_gaps', []) if evidence_url(x)}
    needs = {evidence_url(x): x for x in analysis.get('needs_checking', []) if evidence_url(x)}
    confirmed = {evidence_url(x): x for x in analysis.get('gaps_confirmed', []) if evidence_url(x)}
    possible = {evidence_url(x): x for x in analysis.get('gaps_possible', []) if evidence_url(x)}
    product_facts = lookup_product_facts(con, run_id)
    rows = []
    for item in product_rows(analysis):
        url = item.get('competitor_url')
        match = accepted.get(url)
        need = needs.get(url)
        gap = confirmed.get(url)
        poss = possible.get(url)
        if match:
            status = 'accepted'
        elif need:
            status = 'needs_checking'
        elif gap:
            status = 'confirmed_gap'
        elif poss:
            status = 'possible_gap'
        else:
            status = 'not_compared'
        details = product_facts.get(url or '', {})
        unit_label = (match or {}).get('unit_label')
        rows.append({
            'run_id': run_id,
            'capture_date': analysis.get('run_date_nz'),
            'retailer': 'officemax',
            'surface': '; '.join(item.get('source_surfaces') or [item.get('surface') or '']),
            'campaign_name': '; '.join(clean_campaign_name(x) for x in (item.get('source_campaigns') or [])),
            'position': item.get('position_index'),
            'product_name': item.get('product'),
            'product_url': url,
            'sku': details.get('sku') or details.get('product_code') or details.get('barcode') or sku_from_url(url),
            'promo_label': item.get('promo_label'),
            'promo_text': item.get('promo_text') or item.get('discount_text'),
            'promo_start': item.get('start_date'),
            'promo_end': item.get('end_date'),
            'officemax_price_inc_gst': money_plain(item.get('sale_price')),
            'unit_price': decimal_plain((match or {}).get('competitor_unit_price') if (match or {}).get('competitor_unit_price') is not None else (match or {}).get('competitor_price_incl_gst')),
            'unit': csv_unit_label(unit_label if (match or {}).get('competitor_unit_price') is not None else '$/item', bool(match)),
            'ws_product_name': (match or {}).get('ws_candidate') or (need or {}).get('candidate') or '',
            'ws_url': ((match or {}).get('evidence') or {}).get('ws_url') or ((need or {}).get('evidence') or {}).get('ws_url') or '',
            'ws_price_inc_gst': money_plain((match or {}).get('ws_price_incl_gst')),
            'ws_unit_price': decimal_plain((match or {}).get('ws_unit_price') if (match or {}).get('ws_unit_price') is not None else (match or {}).get('ws_price_incl_gst')),
            'gap_pct': money_plain((match or {}).get('pct_delta')),
            'match_status': status,
            'ontology_category': (match or {}).get('category') or (gap or {}).get('type') or (poss or {}).get('type') or '',
        })
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open('w', encoding='utf-8', newline='') as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def inline_md(text: str) -> str:
    """Small trusted-markdown inline renderer for the canonical brief."""
    parts: list[str] = []
    pos = 0
    for match in re.finditer(r'\[([^\]]+)\]\((https?://[^)\s]+)\)', text):
        parts.append(html.escape(text[pos:match.start()], quote=False))
        parts.append(f'<a href="{html.escape(match.group(2), quote=True)}">{html.escape(match.group(1), quote=False)}</a>')
        pos = match.end()
    parts.append(html.escape(text[pos:], quote=False))
    rendered = ''.join(parts)
    rendered = re.sub(r'\*\*([^*]+)\*\*', r'<strong>\1</strong>', rendered)
    # The canonical brief deliberately uses two inline colour spans.
    rendered = rendered.replace('&lt;span style=&quot;color:#b42318&quot;&gt;WS dearer&lt;/span&gt;', '<span style="color:#b42318">WS dearer</span>')
    rendered = rendered.replace('&lt;span style="color:#b42318"&gt;WS dearer&lt;/span&gt;', '<span style="color:#b42318">WS dearer</span>')
    rendered = rendered.replace('&lt;span style=&quot;color:#067647&quot;&gt;WS cheaper&lt;/span&gt;', '<span style="color:#067647">WS cheaper</span>')
    rendered = rendered.replace('&lt;span style="color:#067647"&gt;WS cheaper&lt;/span&gt;', '<span style="color:#067647">WS cheaper</span>')
    return rendered


def split_table_row(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip('|').split('|')]


def markdown_to_html(markdown: str) -> str:
    lines = markdown.splitlines()
    out: list[str] = []
    paragraph: list[str] = []
    list_items: list[str] = []
    in_details = False

    def flush_paragraph() -> None:
        nonlocal paragraph
        if paragraph:
            out.append('<p>' + inline_md(' '.join(x.strip() for x in paragraph)) + '</p>')
            paragraph = []

    def flush_list() -> None:
        nonlocal list_items
        if list_items:
            out.append('<ul>' + ''.join(f'<li>{inline_md(x)}</li>' for x in list_items) + '</ul>')
            list_items = []

    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith('|'):
            flush_paragraph(); flush_list()
            table_lines = []
            while i < len(lines) and lines[i].startswith('|'):
                table_lines.append(lines[i]); i += 1
            i -= 1
            header = split_table_row(table_lines[0])
            body = [split_table_row(x) for x in table_lines[2:]]
            table = ['<table><thead><tr>' + ''.join(f'<th>{inline_md(x)}</th>' for x in header) + '</tr></thead><tbody>']
            for row in body:
                table.append('<tr>' + ''.join(f'<td>{inline_md(x)}</td>' for x in row) + '</tr>')
            table.append('</tbody></table>')
            table_html = ''.join(table)
            if len(body) > 10:
                out.append(f'<details class="table-collapse"><summary>Show table — {len(body)} rows</summary>{table_html}</details>')
            else:
                out.append(table_html)
        elif line.startswith('#'):
            flush_paragraph(); flush_list()
            level = len(line) - len(line.lstrip('#'))
            text = line[level:].strip()
            out.append(f'<h{min(level + 1, 6)}>{inline_md(text)}</h{min(level + 1, 6)}>')
        elif line.startswith('<details>'):
            flush_paragraph(); flush_list()
            in_details = True; out.append('<details class="method-detail">')
        elif line.startswith('<summary>'):
            out.append(f'<summary>{inline_md(line[len("<summary>"):-len("</summary>")].strip() if line.endswith("</summary>") else line[len("<summary>"):].strip())}</summary>')
        elif line.startswith('</details>'):
            flush_paragraph(); flush_list(); in_details = False; out.append('</details>')
        elif re.match(r'\s*(?:[-*]|\d+\.)\s+', line):
            flush_paragraph()
            list_items.append(re.sub(r'^\s*(?:[-*]|\d+\.)\s+', '', line))
        elif not line.strip():
            flush_paragraph(); flush_list()
        else:
            flush_list()
            paragraph.append(line)
        i += 1
    flush_paragraph(); flush_list()
    return '\n'.join(out)


def homepage_image(run_dir: Path) -> tuple[str, int]:
    path = run_dir / '01_https-www.officemax.co.nz.clean.png'
    if not path.exists():
        path = run_dir / '01_https-www.officemax.co.nz.png'
    if not path.exists():
        return '', 0
    image = Image.open(path).convert('RGB')
    image = image.crop((0, 0, image.width, min(1200, image.height)))
    width = 640
    image = image.resize((width, round(image.height * width / image.width)), Image.Resampling.LANCZOS)
    buffer = io.BytesIO(); image.save(buffer, format='JPEG', quality=45, optimize=True)
    data = buffer.getvalue()
    return 'data:image/jpeg;base64,' + base64.b64encode(data).decode('ascii'), len(data)


def homepage_html(rows: list[dict[str, Any]], image: str) -> str:
    hero = [r for r in rows if r.get('surface') == 'homepage_hero']
    tiles = [r for r in rows if r.get('surface') != 'homepage_hero']
    def table(items: list[dict[str, Any]]) -> str:
        body = ''.join(f'<tr><td class="num">{r["position"] or "n/a"}</td><td>{esc(r["name"])}</td><td><a href="{esc(r["target"])}">target page</a></td><td>{esc(r["status"])}</td><td class="num">{"n/a" if r["products_found"] is None else r["products_found"]}</td></tr>' for r in items)
        return '<table><thead><tr><th>Position</th><th>Name</th><th>Target</th><th>Capture</th><th>Products</th></tr></thead><tbody>' + body + '</tbody></table>'
    return ('<div class="home"><div><h3>Homepage hero</h3>' + (table(hero) if hero else '<p>No hero campaign captured.</p>') +
            '<h3>Homepage tiles</h3>' + table(tiles) +
            '<p class="note">Hero and tile positions are numbered independently on the homepage; separating the tables avoids the misleading duplicate position 1. Tile positions 13 and 14 are the saved homepage placement positions, not extraction errors.</p></div>' +
            (f'<div><img class="homeimg" src="{image}" alt="Saved OfficeMax homepage screenshot"></div>' if image else '') + '</div>')


def shortened_url(url: str | None) -> str:
    if not url:
        return ''
    parts = re.split(r'(?=https?://)', url)[-1]
    from urllib.parse import urlsplit
    parsed = urlsplit(parts)
    host = parsed.netloc.removeprefix('www.')
    segments = [x for x in parsed.path.split('/') if x]
    tail = segments[-1] if segments else ''
    return host + '/…/' + tail if tail else host


def truncate_text(text: str | None, limit: int = 170) -> str:
    clean = re.sub(r'\s+', ' ', text or '').strip()
    if len(clean) <= limit:
        return clean
    return clean[:limit - 1].rstrip() + '…'


def pct_gap_text(value: float | None) -> str:
    if value is None:
        return 'gap n/a'
    return f'{float(value):+.1f}% gap'


def pair_match_row(con: sqlite3.Connection, run_id: int, comp_row: sqlite3.Row | None, ws_row: sqlite3.Row | None) -> sqlite3.Row | None:
    if comp_row is None or ws_row is None:
        return None
    return con.execute(
        """
        SELECT * FROM product_matches
        WHERE run_id=? AND competitor_product_id=? AND ws_product_id=?
        ORDER BY id DESC LIMIT 1
        """,
        (run_id, int(comp_row['id']), int(ws_row['id'])),
    ).fetchone()


def cached_thumbnail(con: sqlite3.Connection, retailer_key: str, sku: str | None) -> tuple[str, str] | None:
    """Return (css_class, css_rule) for a cached compressed thumbnail, if present."""
    if not sku:
        return None
    row = con.execute(
        "SELECT * FROM product_images WHERE retailer_key=? AND sku=? AND fetch_status='fetched'",
        (retailer_key, sku.upper().replace(' ', '')),
    ).fetchone()
    if row is None or not row['compressed_path']:
        return None
    path = Path(row['compressed_path'])
    if not path.exists():
        return None
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()[:16]
    klass = 'thumb-img-' + digest
    payload = base64.b64encode(data).decode('ascii')
    return klass, f'.{klass}{{background-image:url("data:image/jpeg;base64,{payload}")}}'


def product_link_card(
    con: sqlite3.Connection,
    retailer_key: str,
    retailer_label: str,
    product_row: sqlite3.Row | None,
    fallback_name: str | None,
    fallback_url: str | None,
    fallback_price: float | None,
    css_rules: dict[str, str],
) -> tuple[str, bool]:
    name = (product_row['name'] if product_row is not None else fallback_name) or 'Product unavailable'
    url = (product_row['product_url'] if product_row is not None else fallback_url) or ''
    price = product_row['price'] if product_row is not None and product_row['price'] is not None else fallback_price
    description = jsonld_description(product_row['jsonld_json']) if product_row is not None else ''
    sku = ''
    if product_row is not None:
        sku = product_row['sku'] or product_row['product_code'] or ''
    thumb = cached_thumbnail(con, retailer_key, sku)
    if thumb:
        klass, rule = thumb
        css_rules[klass] = rule
        thumb_html = f'<span class="pair-thumb {klass}" role="img" aria-label="{esc(name)} thumbnail"></span>'
    else:
        thumb_html = '<span class="pair-thumb pair-thumb-empty" role="img" aria-label="No cached product image">no<br>image</span>'
    badge_class = 'om-badge' if retailer_key == 'officemax' else 'ws-badge'
    card_html = (
        f'<a class="product-link-card" href="{esc(url)}" target="_blank" rel="noopener noreferrer">'
        f'{thumb_html}<span class="pair-copy"><span class="retailer-badge {badge_class}">{esc(retailer_label)}</span>'
        f'<span class="pair-product">{esc(name)}</span>'
        f'<span class="pair-desc">{esc(truncate_text(description)) if description else "No saved JSON-LD description."}</span>'
        f'<span class="pair-price">{money_inc(float(price) if price is not None else None)}</span>'
        f'<span class="pair-url">{esc(shortened_url(url))}</span>'
        '</span></a>'
    )
    return card_html, thumb is not None


def compared_pair_cards_html(con: sqlite3.Connection, run_id: int, analysis: dict[str, Any]) -> tuple[str, str, dict[str, int]]:
    pairs = compared_pair_product_rows(con, analysis)
    css_rules: dict[str, str] = {}
    cards: list[str] = []
    stats = {'pairs': len(pairs), 'cached_thumbnails': 0, 'placeholder_thumbnails': 0}
    stats['image_requests_this_run'] = int(con.execute(
        "select count(*) from product_images where run_id=? and fetch_status in ('fetched','fetch_failed')",
        (run_id,),
    ).fetchone()[0])
    for pair in pairs:
        item = pair['item']
        status = pair['status']
        evidence = item.get('evidence') or {}
        comp_row = pair['competitor_row']
        ws_row = pair['ws_row']
        comp_card, comp_cached = product_link_card(
            con, 'officemax', 'OfficeMax', comp_row, item.get('product'), evidence.get('competitor_url'),
            item.get('competitor_price_incl_gst'), css_rules,
        )
        ws_card, ws_cached = product_link_card(
            con, 'warehousestationery', 'Warehouse Stationery', ws_row,
            item.get('ws_candidate') or item.get('candidate'), evidence.get('ws_url'), item.get('ws_price_incl_gst'), css_rules,
        )
        stats['cached_thumbnails'] += int(comp_cached) + int(ws_cached)
        stats['placeholder_thumbnails'] += 2 - int(comp_cached) - int(ws_cached)
        match = pair_match_row(con, run_id, comp_row, ws_row)
        if status == 'accepted':
            gap_value = item.get('pct_delta')
            status_label = 'Accepted comparison'
        else:
            gap_value = match['shelf_price_pct_delta'] if match is not None else None
            status_label = 'Needs checking'
        direction = ''
        if status == 'accepted':
            direction = ' · WS dearer' if item.get('direction') == 'ws_dearer' else ' · WS cheaper' if item.get('direction') == 'ws_cheaper' else ''
        status_class = 'status-accepted' if status == 'accepted' else 'status-needs'
        gap_label = pct_gap_text(gap_value) if status == 'accepted' else pct_gap_text(gap_value).replace(' gap', ' shelf gap')
        meta = (
            f'<div class="pair-meta"><span class="pair-gap">{esc(gap_label)}{esc(direction)}</span>'
            f'<span class="pair-status {status_class}">{esc(status_label)}</span></div>'
        )
        cards.append(f'<div class="pair-grid">{comp_card}{meta}{ws_card}</div>')
    return '<div class="pair-list">' + ''.join(cards) + '</div>', ''.join(css_rules.values()), stats


def price_comparison_table(analysis: dict[str, Any]) -> str:
    rows = []
    for item in analysis.get('price_gaps', []):
        comp_shelf, ws_shelf, shelf_delta, shelf_pct = _item_shelf_values(item)
        unit_label = item.get('unit_label')
        comp_unit_value = item.get('competitor_unit_price') if item.get('competitor_unit_price') is not None else comp_shelf
        ws_unit_value = item.get('ws_unit_price') if item.get('ws_unit_price') is not None else ws_shelf
        effective_label = unit_label if item.get('competitor_unit_price') is not None else '$/item'
        comp_unit = unit_price_text(comp_unit_value, effective_label)
        ws_unit = unit_price_text(ws_unit_value, effective_label)
        rows.append('<tr>'
                    f'<td><a href="{esc((item.get("evidence") or {}).get("competitor_url"))}">{esc(item.get("product"))}</a></td>'
                    f'<td><a href="{esc((item.get("evidence") or {}).get("ws_url"))}">{esc(item.get("ws_candidate"))}</a></td>'
                    f'<td class="num">{money_inc(comp_shelf)}</td><td class="num">{money_inc(ws_shelf)}</td>'
                    f'<td class="num">{esc(comp_unit)}</td><td class="num">{esc(ws_unit)}</td>'
                    f'<td class="num">{signed_money_inc(shelf_delta)}</td><td class="num">{float(item.get("pct_delta") or 0):+.1f}%</td>'
                    f'<td>{esc("WS dearer" if item.get("direction") == "ws_dearer" else "WS cheaper" if item.get("direction") == "ws_cheaper" else "equal")}</td></tr>')
    return ('<table><thead><tr><th>OfficeMax product</th><th>WS product</th><th>OfficeMax shelf price</th><th>WS shelf price</th>'
            '<th>OfficeMax unit price</th><th>WS unit price</th><th>Shelf gap</th><th>Comparison gap</th><th>Direction</th></tr></thead><tbody>'
            + ''.join(rows) + '</tbody></table>')


def render_full_report_html(con: sqlite3.Connection, run_id: int, analysis: dict[str, Any], canonical_markdown: str, data_dir: Path) -> str:
    init_product_image_schema(con)
    pushes = product_rows(analysis)
    gaps = analysis.get('price_gaps', [])
    rows = campaign_status_rows(con, run_id, analysis)
    image, image_bytes = homepage_image(Path(data_dir) / f'run_{run_id}' / 'officemax')
    note = compliance_note(analysis)
    headlines = digest_headlines(analysis)
    checks = digest_checks(analysis)
    canonical_html = markdown_to_html(canonical_markdown)
    pair_cards, pair_image_css, pair_stats = compared_pair_cards_html(con, run_id, analysis)
    md_hash = hashlib.sha256(canonical_markdown.encode('utf-8')).hexdigest()
    report_date = datetime.now(timezone.utc).date().isoformat()
    home = homepage_fact_rows(analysis)
    counts = {
        'promoted_products': len(pushes), 'accepted_comparisons': len(gaps),
        'confirmed_range_gaps': len(analysis.get('gaps_confirmed', [])),
        'in_scope_confirmed_gaps': len([x for x in analysis.get('gaps_confirmed', []) if x.get('range_scope') != 'outside_our_range']),
        'outside_range_gaps': len([x for x in analysis.get('gaps_confirmed', []) if x.get('range_scope') == 'outside_our_range']),
        'possible_gaps': len(analysis.get('gaps_possible', [])), 'needs_checking': len(analysis.get('needs_checking', [])),
    }
    facts_json = json.dumps({'run_id': run_id, 'markdown_sha256': md_hash, 'counts': counts, 'thumbnail_jpeg_bytes': image_bytes, 'compared_pair_cards': pair_stats}, sort_keys=True).replace('</', '<\\/')
    return f'''<!doctype html><html><head><meta charset="utf-8"><title>Weekly competitive report — run {run_id}</title><style>
body{{font-family:Arial,sans-serif;margin:28px;color:#1d2939;line-height:1.38}}h1{{font-size:25px;margin-bottom:3px}}h2{{font-size:21px;margin:20px 0 7px}}h3{{font-size:17px;margin:16px 0 6px}}h4{{font-size:15px}}.meta,.note{{color:#667085;font-size:12px}}.warn{{border-left:4px solid #f79009;background:#fffaeb;padding:9px;margin:10px 0}}.cards{{display:grid;grid-template-columns:repeat(6,1fr);gap:8px}}.card{{border:1px solid #d0d5dd;border-radius:8px;padding:9px;background:#f9fafb;font-size:11px}}.card b{{font-size:20px}}.panel{{border:1px solid #d0d5dd;border-radius:9px;padding:13px;margin-top:13px;overflow-x:auto}}table{{border-collapse:collapse;width:100%;font-size:12px;margin:9px 0}}th,td{{border-bottom:1px solid #eaecf0;padding:5px;text-align:left;vertical-align:top}}th{{background:#f2f4f7}}.num{{text-align:right}}.home{{display:grid;grid-template-columns:1.35fr .8fr;gap:14px}}.homeimg{{width:100%;border:1px solid #d0d5dd;border-radius:6px}}svg{{width:100%;height:auto}}.zero{{stroke:#98a2b3}}.dearer{{fill:#d92d20}}.cheaper{{fill:#079455}}.matched{{fill:#079455}}.nomatch{{fill:#f79009}}.notcompared{{fill:#98a2b3}}.promo{{fill:#175cd3}}.tick,.value,.axis{{font-size:10.5px;fill:#344054}}a{{color:#175cd3}}li{{margin:3px 0}}details{{margin:10px 0}}summary{{cursor:pointer;font-weight:700}}.table-collapse>summary,.method-detail>summary{{color:#175cd3}}.legend span{{display:inline-block;margin-right:14px;font-size:12px}}.sw{{width:11px;height:11px;border-radius:2px;vertical-align:-1px}}
.pair-list{{display:grid;gap:13px}}.pair-grid{{display:grid;grid-template-columns:1fr 150px 1fr;gap:10px;align-items:stretch}}.product-link-card{{display:grid;grid-template-columns:76px 1fr;gap:10px;border:1px solid #d0d5dd;border-radius:9px;padding:9px;text-decoration:none;color:#1d2939;background:#fff;min-height:112px}}.product-link-card:hover{{border-color:#175cd3;box-shadow:0 1px 3px rgba(16,24,40,.12)}}.pair-thumb{{width:72px;height:72px;border-radius:7px;border:1px solid #eaecf0;background-color:#f8fafc;background-size:contain;background-repeat:no-repeat;background-position:center;display:flex;align-items:center;justify-content:center;color:#98a2b3;font-size:10px;text-align:center;align-self:start}}.pair-thumb-empty{{background:repeating-linear-gradient(45deg,#f8fafc,#f8fafc 6px,#f2f4f7 6px,#f2f4f7 12px)}}.pair-copy{{display:flex;flex-direction:column;min-width:0}}.retailer-badge{{font-size:10px;font-weight:800;letter-spacing:.06em;text-transform:uppercase}}.om-badge{{color:#b54708}}.ws-badge{{color:#175cd3}}.pair-product{{font-weight:700;font-size:13px;line-height:1.25;margin:2px 0}}.pair-desc{{font-size:11px;color:#475467;line-height:1.25;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;min-height:27px}}.pair-price{{font-size:12px;font-weight:800;margin-top:4px}}.pair-url{{font-size:10px;color:#667085;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}.pair-meta{{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:5px;text-align:center}}.pair-gap{{font-size:13px;font-weight:800}}.pair-status{{font-size:10px;font-weight:800;border-radius:999px;padding:3px 8px}}.status-accepted{{background:#ecfdf3;color:#067647}}.status-needs{{background:#fffaeb;color:#b54708}}@media(max-width:760px){{.pair-grid{{grid-template-columns:1fr}}.pair-meta{{order:2}}.product-link-card:first-child{{order:1}}.product-link-card:last-child{{order:3}}}}
{pair_image_css}
</style></head><body>
<h1>Weekly competitive report — OfficeMax vs Warehouse Stationery</h1>
<div class="meta">Run {run_id} · capture date {esc(analysis.get('run_date_nz'))} · report date {report_date} · week of {esc(analysis.get('week_of'))} · canonical markdown checksum {md_hash[:12]}</div>
{f'<div class="warn"><b>Compliance note:</b> {esc(note)}</div>' if note else ''}
<div class="cards"><div class="card">Promoted products<br><b>{counts['promoted_products']}</b></div><div class="card">Accepted comparisons<br><b>{counts['accepted_comparisons']}</b></div><div class="card">Confirmed range gaps<br><b>{counts['confirmed_range_gaps']}</b></div><div class="card">Possible gaps<br><b>{counts['possible_gaps']}</b></div><div class="card">Needs checking<br><b>{counts['needs_checking']}</b></div><div class="card">Campaign pages<br><b>{len(rows)}</b></div></div>
<section class="panel"><h2>Headlines and suggested checks</h2><ul>{''.join('<li>'+esc(x['text'])+'</li>' for x in headlines)}</ul><h3>Suggested checks</h3><ul>{''.join('<li>'+esc(x)+'</li>' for x in checks)}</ul></section>
<section class="panel"><h2>Homepage evidence</h2>{homepage_html(home, image)}<p class="note">Embedded thumbnail JPEG: {image_bytes} bytes before base64 encoding; the full-resolution saved capture remains in the run evidence artifacts.</p></section>
<section class="panel"><h2>Price gap by product</h2>{price_gap_chart(gaps)}</section>
<section class="panel"><h2>Campaign coverage</h2><div class="legend"><span><span class="sw" style="background:#079455"></span> WS match found</span><span><span class="sw" style="background:#f79009"></span> compared — no WS match</span><span><span class="sw" style="background:#98a2b3"></span> captured — not compared</span></div>{campaign_chart(rows)}</section>
<section class="panel"><h2>Promotion type mix</h2>{promo_mix_chart(pushes)}<p class="note">SAVE 20% and SAVE 30% labels are card-level evidence: the saved run-46 Raid product cards carry Save20/Save25/Save30 ribbon assets in their <code>data-src</code> attributes.</p></section>
<section class="panel"><h2>Compared product pairs</h2><p class="note">Accepted and needs-checking pairs are shown as link-preview cards. Images are SKU-cached local copies when the normal live job has downloaded them; otherwise a deterministic placeholder is shown. No image hotlinks are used. Image download attempts in this run: {pair_stats['image_requests_this_run']}.</p>{pair_cards}</section>
<section class="panel"><h2>Accepted price comparisons — shelf and unit prices</h2><p class="note">Shelf prices are shown as inc GST. Unit prices use explicit units. Shelf gaps are informational when pack sizes differ; direction and comparison gap use the validated like-for-like basis.</p>{price_comparison_table(analysis)}</section>
<section class="panel"><h2>Range gaps — counts</h2><p>Confirmed range gaps total <strong>{counts['confirmed_range_gaps']}</strong>: {counts['in_scope_confirmed_gaps']} in scope plus {counts['outside_range_gaps']} outside the WS range. Possible gaps: {counts['possible_gaps']}. Every row is included in the canonical detail below.</p></section>
<h2>Full canonical detail</h2><p class="note">The sections below render every row and the method/evidence appendix from the Reviewer-checked <code>weekly_brief.md</code>. Long tables are collapsed but complete.</p>
{canonical_html}
<details class="method-detail"><summary>Canonical markdown source</summary><pre>{html.escape(canonical_markdown)}</pre></details>
<script type="application/json" id="facts">{facts_json}</script>
</body></html>'''


def write_full_report_outputs(con: sqlite3.Connection, run_id: int, analysis: dict[str, Any], data_dir: Path) -> tuple[Path, Path]:
    report_dir = Path(data_dir) / 'reports' / f'run_{run_id}'
    canonical_path = report_dir / 'weekly_brief.md'
    canonical_markdown = canonical_path.read_text(encoding='utf-8')
    html_text = render_full_report_html(con, run_id, analysis, canonical_markdown, data_dir)
    html_path = report_dir / 'weekly_brief_full.html'
    html_path.write_text(html_text, encoding='utf-8')
    csv_path = report_dir / 'report_products.csv'
    export_report_products_csv(con, run_id, analysis, csv_path)
    return html_path, csv_path
