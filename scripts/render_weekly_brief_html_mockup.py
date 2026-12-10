from __future__ import annotations

import base64
import hashlib
import html
import io
import json
import sqlite3
from pathlib import Path

from PIL import Image

from ws_analyst.analysis import (
    analyze, campaign_display_name, manager_price_headline, _comparison_price_values,
)


def esc(x) -> str:
    return html.escape('' if x is None else str(x), quote=True)


def money(x) -> str:
    return 'n/a' if x is None else f'${float(x):.2f} inc GST'


def pct(x) -> str:
    return 'n/a' if x is None else f'{float(x):.1f}%'


def link(label, url) -> str:
    label = esc(label)
    return f'<a href="{esc(url)}" rel="noopener noreferrer">{label}</a>' if url else label


def badge(label) -> str:
    key = (label or 'promoted').upper()
    colours = {
        'PROMO': '#475467', 'HOT PRICE': '#b42318', 'MULTI-BUY OFFER': '#175cd3',
        'FREEBIE': '#067647', 'CLEARANCE': '#7a2e0e', 'SAVE 25%': '#6941c6', 'SAVE 20%': '#6941c6',
    }
    return f'<span class="badge" style="--badge:{colours.get(key, "#475467")}">{esc(label or "promoted")}</span>'


def price_gap_chart(gaps):
    rows = sorted(gaps, key=lambda x: abs(float(x.get('pct_delta') or 0)), reverse=True)[:10]
    width, row_h, left, mid = 820, 34, 310, 410
    height = 42 + row_h * len(rows)
    max_abs = max([abs(float(x.get('pct_delta') or 0)) for x in rows] or [1])
    scale = 320 / max_abs
    out = [f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Price gap chart">',
           f'<line x1="{mid}" x2="{mid}" y1="20" y2="{height-8}" class="zero"/>',
           '<text x="8" y="14" class="axis">negative = WS cheaper; positive = WS dearer</text>']
    for i, item in enumerate(rows):
        y = 30 + i * row_h
        value = float(item.get('pct_delta') or 0)
        w = max(2, abs(value) * scale)
        x = mid if value >= 0 else mid - w
        cls = 'dearer' if value >= 0 else 'cheaper'
        name = (item.get('product') or '')[:42]
        out += [f'<text x="8" y="{y+13}" class="tick">{esc(name)}</text>',
                f'<rect x="{x:.1f}" y="{y}" width="{w:.1f}" height="18" rx="3" class="{cls}"/>',
                f'<text x="{(mid+w+6) if value>=0 else (mid-w-58):.1f}" y="{y+13}" class="value">{value:+.1f}%</text>']
    out.append('</svg>')
    return ''.join(out)


def campaign_chart(rows):
    width, row_h, left = 820, 34, 260
    height = 42 + row_h * len(rows)
    max_total = max([r['total'] for r in rows] or [1])
    scale = 520 / max_total
    out = [f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Products per campaign chart">',
           '<text x="8" y="14" class="axis">compared with WS match / compared no WS match / captured not compared</text>']
    for i, row in enumerate(rows):
        y = 30 + i * row_h
        x = left
        out.append(f'<text x="8" y="{y+13}" class="tick">{esc(row["name"][:34])}</text>')
        for key, cls in [('matched', 'matched'), ('no_match', 'nomatch'), ('not_compared', 'notcompared')]:
            w = row[key] * scale
            if w:
                out.append(f'<rect x="{x:.1f}" y="{y}" width="{w:.1f}" height="18" class="{cls}"/>')
            x += w
        out.append(f'<text x="{x+6:.1f}" y="{y+13}" class="value">{row["total"]}</text>')
    out.append('</svg>')
    return ''.join(out)


def promo_mix_chart(items):
    counts = {}
    seen = set()
    for item in items:
        key = item.get('competitor_url') or item.get('product')
        if key in seen:
            continue
        seen.add(key)
        label = item.get('promo_label') or 'UNKNOWN'
        counts[label] = counts.get(label, 0) + 1
    rows = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    width, row_h, left = 820, 32, 180
    height = 38 + row_h * len(rows)
    scale = 560 / max(rows and [x[1] for x in rows] or [1])
    out = [f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Promotion type mix chart">']
    for i, (label, count) in enumerate(rows):
        y = 24 + i * row_h
        out += [f'<text x="8" y="{y+13}" class="tick">{esc(label)}</text>',
                f'<rect x="{left}" y="{y}" width="{count*scale:.1f}" height="17" rx="3" class="promo"/>',
                f'<text x="{left+count*scale+6:.1f}" y="{y+13}" class="value">{count}</text>']
    out.append('</svg>')
    return ''.join(out)


def campaign_status_rows(con, run_id, summaries):
    urls_status = {}
    for r in con.execute('''SELECT p.product_url,pm.status FROM product_matches pm
                            JOIN products p ON p.id=pm.competitor_product_id WHERE pm.run_id=?''', (run_id,)):
        urls_status[r[0]] = r[1]
    out = []
    for s in summaries:
        if s.get('capture_status') != 'captured':
            continue
        counts = {'matched': 0, 'no_match': 0, 'not_compared': 0}
        seen = set()
        for r in con.execute('SELECT canonical_product_url,compare_status FROM campaign_product_links WHERE run_id=? AND campaign_page_id=?', (run_id, s['campaign_page_id'])):
            if r[0] in seen:
                continue
            seen.add(r[0])
            if r[1] != 'compared':
                counts['not_compared'] += 1
            elif urls_status.get(r[0]) == 'auto_matched':
                counts['matched'] += 1
            else:
                counts['no_match'] += 1
        counts['name'] = campaign_display_name(s.get('campaign_name'))
        counts['total'] = sum(counts[k] for k in ('matched', 'no_match', 'not_compared'))
        out.append(counts)
    return out


def homepage_image_data_uri(run_dir: Path, max_width: int = 520, quality: int = 68) -> tuple[str, int]:
    path = run_dir / '01_https-www.officemax.co.nz.clean.png'
    if not path.exists():
        path = run_dir / '01_https-www.officemax.co.nz.png'
    if not path.exists():
        return '', 0
    image = Image.open(path).convert('RGB')
    if image.width > max_width:
        height = round(image.height * max_width / image.width)
        image = image.resize((max_width, height), Image.Resampling.LANCZOS)
    for q in (quality, 60, 52, 45):
        buf = io.BytesIO()
        image.save(buf, format='JPEG', quality=q, optimize=True)
        data = buf.getvalue()
        if len(data) < 150_000:
            return 'data:image/jpeg;base64,' + base64.b64encode(data).decode('ascii'), len(data)
    return 'data:image/jpeg;base64,' + base64.b64encode(data).decode('ascii'), len(data)


def render_html(analysis, campaign_rows, markdown_path):
    gaps = analysis.get('price_gaps', [])
    pushes = [x for x in analysis.get('promotion_pushes', []) if x.get('item_type') != 'campaign']
    headlines = sorted(gaps, key=lambda x: abs(float(x.get('pct_delta') or 0)), reverse=True)[:3]
    md_hash = hashlib.sha256(Path(markdown_path).read_bytes()).hexdigest()
    compliance = [x for x in analysis.get('campaign_capture_summaries', []) if 'robots_disallowed' in str(x.get('skip_reason') or '')]

    price_rows = []
    for item in gaps:
        comp, ws, delta, pctv, measure = _comparison_price_values(item, prefer_shelf=True)
        unit = '' if measure == 'item' else ' per item' if measure == 'item_unit' else f' per {measure}'
        price_rows.append(f'<tr><td>{link(item["product"], item["evidence"].get("competitor_url"))}</td><td>{link(item.get("ws_candidate"), item["evidence"].get("ws_url"))}</td><td>{money(comp)}{unit}</td><td>{money(ws)}{unit}</td><td class="num">{float(delta):+.2f}</td><td class="num">{pctv:+.1f}%</td><td>{esc(item.get("multi_buy_text") or "")}</td></tr>')

    promo_rows = []
    for item in pushes:
        offer = item.get('discount_text') or item.get('promo_text') or ''
        if item.get('start_date') and item.get('end_date'):
            offer += f'; runs {item["start_date"]} to {item["end_date"]}'
        elif item.get('end_date'):
            offer += f'; ends {item["end_date"]}'
        promo_rows.append(f'<tr><td>{link(item.get("product"), item.get("competitor_url"))}</td><td>{badge(item.get("promo_label"))}</td><td>{esc(offer)}</td><td class="num">{money(item.get("sale_price"))}</td><td>{esc(item.get("surface") or "")}</td><td class="num">{item.get("position_index") or ""}</td></tr>')

    homepage_items = [x for x in analysis.get('promotion_pushes', []) if x.get('item_type') == 'campaign']
    capture_by_url = {}
    for item in analysis.get('campaign_capture_summaries', []):
        for url in (item.get('final_url'), item.get('url')):
            if url:
                capture_by_url[url] = item
    homepage_rows = []
    homepage_fact_rows = []
    for item in sorted(homepage_items, key=lambda x: (0 if x.get('surface') == 'homepage_hero' else 1, x.get('position_index') or 999)):
        capture = capture_by_url.get(item.get('competitor_url') or '')
        if capture:
            status = capture.get('capture_status') or 'unknown'
            if capture.get('skip_reason'):
                status += f' — {capture["skip_reason"]}'
            found = str(capture.get('products_captured', 0))
        else:
            status = 'n/a — not a selected product-grid campaign' if item.get('surface') == 'homepage_hero' else 'not captured'
            found = 'n/a'
        homepage_rows.append(f'<tr><td>{esc(item.get("surface") or "")}</td><td class="num">{item.get("position_index") or ""}</td><td>{link(campaign_display_name(item.get("product")), item.get("competitor_url"))}</td><td>{link("target page", item.get("competitor_url"))}</td><td>{esc(status)}</td><td class="num">{found}</td></tr>')
        homepage_fact_rows.append({
            'surface': item.get('surface'), 'position_index': item.get('position_index'),
            'name': campaign_display_name(item.get('product')), 'target_page': item.get('competitor_url'),
            'capture_status': status, 'products_found': found,
            'source': 'promotion_pushes homepage placement + campaign_capture_summaries',
        })
    homepage_img, homepage_img_bytes = homepage_image_data_uri(Path(__file__).resolve().parents[1] / 'data' / 'run_46' / 'officemax')
    facts = {'run_id': analysis['run_id'], 'price_gap_count': len(gaps), 'promoted_product_count': len(pushes), 'markdown_sha256': md_hash, 'homepage_thumbnail_bytes': homepage_img_bytes, 'homepage_rows': homepage_fact_rows}
    return f'''<!doctype html><html><head><meta charset="utf-8"><title>Weekly competitive brief — run {analysis['run_id']}</title><style>
body{{font-family:Arial,sans-serif;margin:32px;color:#1d2939;background:#fff}}h1{{margin-bottom:4px}}.meta,.note{{color:#667085}}.cards{{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:20px 0}}.card{{border:1px solid #d0d5dd;border-radius:10px;padding:14px;background:#f9fafb}}.card b{{font-size:24px}}.grid{{display:grid;grid-template-columns:1fr;gap:24px}}.panel{{border:1px solid #d0d5dd;border-radius:10px;padding:16px;overflow-x:auto}}table{{border-collapse:collapse;width:100%;font-size:13px}}th,td{{border-bottom:1px solid #eaecf0;padding:7px;text-align:left;vertical-align:top}}th{{background:#f2f4f7;cursor:pointer}}.num{{text-align:right}}.badge{{color:white;background:var(--badge);border-radius:12px;padding:2px 7px;font-size:11px;white-space:nowrap}}svg{{width:100%;height:auto}}.zero{{stroke:#98a2b3}}.dearer{{fill:#d92d20}}.cheaper{{fill:#079455}}.matched{{fill:#079455}}.nomatch{{fill:#f79009}}.notcompared{{fill:#98a2b3}}.promo{{fill:#175cd3}}.tick,.value,.axis{{font-size:11px;fill:#344054}}.axis{{font-weight:bold}}.homegrid{{display:grid;grid-template-columns:1.5fr .8fr;gap:16px}}.homeimg{{width:100%;border:1px solid #d0d5dd;border-radius:8px}}a{{color:#175cd3}}.warning{{border-left:4px solid #f79009;background:#fffaeb;padding:10px;margin:14px 0}}
</style></head><body>
<h1>Weekly competitive brief — OfficeMax vs Warehouse Stationery</h1>
<div class="meta">Run {analysis['run_id']} · week of {esc(analysis['week_of_label'])} · deterministic mock-up rendered from reviewed facts · markdown SHA-256 <code>{md_hash[:16]}</code></div>
{f'<div class="warning"><b>Compliance note:</b> {esc("; ".join(campaign_display_name(x.get("campaign_name")) for x in compliance))} excluded because its target URL is disallowed by robots.txt.</div>' if compliance else ''}
<div class="cards"><div class="card">Promoted products<br><b>{len(pushes)}</b></div><div class="card">Accepted price comparisons<br><b>{len(gaps)}</b></div><div class="card">Campaign pages captured<br><b>{len(campaign_rows)}</b></div><div class="card">Needs checking<br><b>{len(analysis.get('needs_checking', []))}</b></div></div>
<section class="panel"><h2>Homepage promotions</h2><div class="homegrid"><div><table class="sortable"><thead><tr><th>Surface</th><th>Position</th><th>Name</th><th>Target page</th><th>Capture</th><th>Products found</th></tr></thead><tbody>{''.join(homepage_rows)}</tbody></table></div><div>{f'<img class="homeimg" src="{homepage_img}" alt="Saved OfficeMax homepage screenshot"><div class="meta">Saved homepage thumbnail, embedded inline ({homepage_img_bytes:,} bytes compressed).</div>' if homepage_img else ''}</div></div></section>
<h2>Manager headlines</h2><ul>{''.join('<li>'+esc(manager_price_headline(x))+'</li>' for x in headlines)}</ul>
<div class="grid"><section class="panel"><h2>Price gap by product</h2>{price_gap_chart(gaps)}</section>
<section class="panel"><h2>Products per campaign</h2>{campaign_chart(campaign_rows)}</section>
<section class="panel"><h2>Promotion type mix</h2>{promo_mix_chart(pushes)}</section></div>
<section class="panel"><h2>Accepted price comparisons</h2><table class="sortable"><thead><tr><th>OfficeMax product</th><th>WS match</th><th>OfficeMax price</th><th>WS price</th><th>Gap $</th><th>Gap %</th><th>Multi-buy/freebie text</th></tr></thead><tbody>{''.join(price_rows)}</tbody></table></section>
<section class="panel"><h2>Promoted products</h2><table class="sortable"><thead><tr><th>Product</th><th>Promo type</th><th>Offer / mechanic</th><th>Price</th><th>Surface</th><th>Position</th></tr></thead><tbody>{''.join(promo_rows)}</tbody></table></section>
<script type="application/json" id="facts">{json.dumps(facts, sort_keys=True).replace("</", "<" + "\\/")}</script>
<script>document.querySelectorAll('table.sortable th').forEach((th,col)=>th.addEventListener('click',()=>{{const table=th.closest('table'),tbody=table.tBodies[0],rows=[...tbody.rows],num=!isNaN(parseFloat(rows[0]?.cells[col]?.textContent.replace(/[^0-9.-]/g,'')));rows.sort((a,b)=>{{const x=a.cells[col].textContent.trim(),y=b.cells[col].textContent.trim();return num?(parseFloat(x.replace(/[^0-9.-]/g,''))||0)-(parseFloat(y.replace(/[^0-9.-]/g,''))||0):x.localeCompare(y)}});rows.forEach(r=>tbody.appendChild(r))}}));</script>
</body></html>'''


def main():
    root = Path(__file__).resolve().parents[1]
    con = sqlite3.connect(root / 'data' / 'ws_analyst.sqlite')
    con.row_factory = sqlite3.Row
    analysis = analyze(con, 46, persist=False)
    rows = campaign_status_rows(con, 46, analysis.get('campaign_capture_summaries', []))
    out = root / 'data' / 'reports' / 'run_46' / 'weekly_brief_mockup.html'
    out.write_text(render_html(analysis, rows, root / 'data' / 'reports' / 'run_46' / 'weekly_brief.md'), encoding='utf-8')
    print(out, out.stat().st_size)


if __name__ == '__main__':
    main()
