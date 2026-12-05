from __future__ import annotations

import argparse
import csv
import html as html_lib
import json
import re
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.matching import material_features, name_similarity, pack_count, parse_quantity
from ws_analyst.ontology import classify_product, colour_scheme, compare_products, dimension_pair_mm, pack_count_value
from ws_analyst.product_types import core_product_type, same_core_product_type
from ws_analyst.search_ws import build_product_query_variants, canonical_product_url, load_cached_sitemap_urls
from ws_analyst.ws_candidates import select_ws_candidates_for_queries, slug_title

TRUTH_COLUMNS = [
    'label_truth_class',
    'label_correct_ws_product_name',
    'label_correct_ws_url',
    'label_correct_ws_price_incl_gst',
    'label_price_source_date',
    'label_equivalence_notes',
    'label_reviewer_initials',
    'label_date',
    'label_attribute_unknown_on_one_side',
]

FORBIDDEN_MACHINE_COLUMNS = {
    'matcher_status', 'matcher_confidence', 'matcher_reason', 'selected_ws_product_name',
    'selected_ws_url', 'selected_ws_price_incl_gst', 'selected_ws_product_code',
}


def product_code_from_url(url: str | None) -> str | None:
    if not url or 'officemax.co.nz' not in url:
        return None
    match = re.search(r'-(\d{6,8})(?:[?#]|$)', url)
    return match.group(1) if match else None


def latest_officemax_html_dir(base: Path) -> Path:
    candidates = []
    for path in base.glob('data/run_*/officemax'):
        if path.is_dir() and list(path.glob('*.html')):
            match = re.fullmatch(r'run_(\d+)', path.parent.name)
            if match:
                candidates.append((int(match.group(1)), path))
    if not candidates:
        raise RuntimeError('No saved OfficeMax HTML product snapshots found')
    return sorted(candidates)[-1][1]


def extract_urls_for_code(text: str, code: str) -> list[str]:
    urls = []
    pattern = r'href="([^"<>]+?-' + re.escape(code) + r')(?:[?#][^"<>]*)?"'
    for match in re.finditer(pattern, text):
        url = match.group(1)
        if url.startswith('/'):
            url = 'https://www.officemax.co.nz' + url
        if 'officemax.co.nz/' in url:
            urls.append(url)
    return sorted(set(urls), key=lambda value: (len(value), value))


def extract_saved_products(html_dir: Path) -> dict[str, dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    object_pattern = re.compile(r'\{[^{}]*"ProductCode"\s*:\s*"(\d{6,8})"[^{}]*\}')
    for path in sorted(html_dir.glob('*.html')):
        text = html_lib.unescape(path.read_text(encoding='utf-8', errors='ignore'))
        seen_in_file = set()
        for match in object_pattern.finditer(text):
            try:
                obj = json.loads(match.group(0))
            except json.JSONDecodeError:
                continue
            code = obj.get('ProductCode')
            if not code or (code, str(path)) in seen_in_file:
                continue
            seen_in_file.add((code, str(path)))
            urls = extract_urls_for_code(text, code)
            price_text = (obj.get('PriceForOneInc') or '').replace('$', '').replace(',', '').strip()
            try:
                price = float(price_text) if price_text else None
            except ValueError:
                price = None
            current = records.setdefault(code, {
                'product_code': code,
                'name': obj.get('Description') or '',
                'price_incl_gst': price,
                'category_hierarchy': obj.get('CategoryHierarchy') or '',
                'url': None,
                'source_evidence_paths': [],
            })
            if not current['name'] and obj.get('Description'):
                current['name'] = obj['Description']
            if current['price_incl_gst'] is None and price is not None:
                current['price_incl_gst'] = price
            if not current['category_hierarchy'] and obj.get('CategoryHierarchy'):
                current['category_hierarchy'] = obj['CategoryHierarchy']
            if not current['url'] and urls:
                current['url'] = urls[0]
            source = str(path)
            if source not in current['source_evidence_paths']:
                current['source_evidence_paths'].append(source)
    return records


def load_prior_evaluation_codes(base: Path) -> set[str]:
    codes = set()
    db_path = base / 'data' / 'ws_analyst.sqlite'
    con = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
    con.row_factory = sqlite3.Row
    retailer_id = con.execute("SELECT id FROM retailers WHERE key='officemax'").fetchone()[0]
    for row in con.execute('SELECT product_code, product_url FROM products WHERE retailer_id=?', (retailer_id,)):
        if row['product_code'] and str(row['product_code']).isdigit():
            codes.add(str(row['product_code']))
        code = product_code_from_url(row['product_url'])
        if code:
            codes.add(code)
    con.close()

    text_sources = list((base / 'data' / 'manual').glob('*.csv')) + list((base / 'data' / 'evals').glob('*.json'))
    url_code_pattern = re.compile(r'officemax\.co\.nz/[^"\'<>\s]+?-(\d{6,8})(?:[?#\s"\']|$)')
    for path in text_sources:
        try:
            text = path.read_text(encoding='utf-8', errors='ignore')
        except OSError:
            continue
        codes.update(url_code_pattern.findall(text))
    return codes


def accessory_type(name: str | None) -> str | None:
    text = re.sub(r'\s+', ' ', (name or '').lower())
    if 'gridding tape' in text or 'line tape' in text:
        return 'whiteboard_gridding_tape'
    if 'whiteboard marker' in text or ('marker' in text and 'whiteboard' in text):
        return 'whiteboard_marker'
    if 'eraser' in text or 'duster' in text:
        return 'whiteboard_eraser'
    if 'lid' in text and 'cup' in text:
        return 'cup_lid'
    return None


def sampling_same_type(competitor_name: str, candidate_name: str) -> bool:
    accessory = accessory_type(competitor_name)
    if accessory:
        return accessory_type(candidate_name) == accessory
    return same_core_product_type(competitor_name, candidate_name)


def attribute_map(name: str) -> dict[str, Any]:
    classification = classify_product(name)
    accessory = accessory_type(name)
    attrs: dict[str, Any] = {}
    if accessory:
        attrs['accessory_type'] = accessory
    else:
        if classification.category:
            attrs['ontology_category'] = classification.category
        for key in sorted(classification.attributes):
            attrs[key] = classification.attributes[key]
        core = core_product_type(name)
        if core and 'core_type' not in attrs:
            attrs['core_type'] = core
    pair = dimension_pair_mm(name)
    if pair and 'width_mm' not in attrs:
        attrs['width_mm'], attrs['height_mm'] = pair
    pack = pack_count_value(name) or pack_count(name)
    if pack and 'pack_count' not in attrs:
        attrs['pack_count'] = int(pack)
    quantity = parse_quantity(name)
    if quantity:
        attrs['quantity'] = f'{quantity[0]:g} {quantity[1]}'
    paper_size = re.search(r'\bA[1-5]\b', name or '', flags=re.I)
    if paper_size and 'paper_size' not in attrs:
        attrs['paper_size'] = paper_size.group(0).upper()
    gsm = re.search(r'\b(\d{2,3})\s?gsm\b', name or '', flags=re.I)
    if gsm and 'gsm' not in attrs:
        attrs['gsm'] = int(gsm.group(1))
    colour = colour_scheme(name)
    if colour and 'colour_scheme' not in attrs:
        attrs['colour_scheme'] = colour
    materials = sorted(material_features(name))
    if materials:
        attrs['material_terms'] = ','.join(materials)
    return attrs


def attribute_text(name: str) -> str:
    attrs = attribute_map(name)
    if not attrs:
        return 'n/a'
    return '; '.join(f'{key}={value}' for key, value in attrs.items())


def retrieve_candidates(product_name: str, sitemap_urls: list[str], limit: int = 5) -> list[dict[str, Any]]:
    variants = build_product_query_variants(product_name, None)
    selected = select_ws_candidates_for_queries(product_name, variants, sitemap_urls, limit=limit)
    candidates = []
    for url, relevance in selected:
        name = slug_title(url)
        candidates.append({
            'url': canonical_product_url(url) or url,
            'name': name,
            'retrieval_relevance': relevance,
            'attributes': attribute_text(name),
        })
    return candidates


def ws_price_lookup(base: Path) -> dict[str, dict[str, Any]]:
    db_path = base / 'data' / 'ws_analyst.sqlite'
    con = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
    con.row_factory = sqlite3.Row
    retailer_id = con.execute("SELECT id FROM retailers WHERE key='warehousestationery'").fetchone()[0]
    lookup = {}
    for row in con.execute('SELECT product_url,name,price FROM products WHERE retailer_id=?', (retailer_id,)):
        url = canonical_product_url(row['product_url'])
        if not url:
            continue
        current = lookup.get(url)
        if current is None or (current['price'] is None and row['price'] is not None):
            lookup[url] = {'name': row['name'], 'price': row['price']}
    con.close()
    return lookup


def enrich_candidate_prices(candidates: list[dict[str, Any]], lookup: dict[str, dict[str, Any]]) -> None:
    for candidate in candidates:
        saved = lookup.get(candidate['url'])
        if saved:
            candidate['price'] = saved['price']
            if saved['name']:
                candidate['name'] = saved['name']
                candidate['attributes'] = attribute_text(saved['name'])
        else:
            candidate['price'] = None


def classify_stratum(product_name: str, candidates: list[dict[str, Any]]) -> tuple[str, float]:
    if not candidates:
        return 'likely_gap', 0.0
    catalog_names = [candidate['name'] for candidate in candidates]
    same_type = []
    for candidate in candidates:
        if sampling_same_type(product_name, candidate['name']):
            comparison = compare_products(product_name, candidate['name'], catalog_names)
            same_type.append((candidate, name_similarity(product_name, candidate['name']), comparison))
    if not same_type:
        return 'likely_gap', 1.0 - max(float(candidate['retrieval_relevance']) for candidate in candidates)

    accessory = accessory_type(product_name)
    compatible_scores = [sim for _candidate, sim, comparison in same_type if comparison.status == 'compatible']
    best_same_score = max(sim for _candidate, sim, _comparison in same_type)
    if accessory and best_same_score >= 0.45:
        return 'likely_exact_or_near', best_same_score
    if not accessory and compatible_scores and max(compatible_scores) >= 0.45:
        return 'likely_exact_or_near', max(compatible_scores)

    has_spec_difference = any(comparison.status in {'incompatible', 'alternative'} for _c, _s, comparison in same_type)
    if has_spec_difference or best_same_score >= 0.30:
        difference_count = sum(len(comparison.reasons) for _c, _s, comparison in same_type)
        return 'likely_material_or_spec_alternative', float(difference_count) + best_same_score
    return 'likely_gap', 1.0 - best_same_score


def select_strata(rows: list[dict[str, Any]], target_size: int) -> list[dict[str, Any]]:
    quotas = {
        'likely_exact_or_near': max(12, round(target_size * 0.35)),
        'likely_material_or_spec_alternative': max(8, round(target_size * 0.325)),
        'likely_gap': max(8, target_size - max(12, round(target_size * 0.35)) - max(8, round(target_size * 0.325))),
    }
    selected: list[dict[str, Any]] = []
    selected_codes = set()
    for stratum, quota in quotas.items():
        group = [row for row in rows if row['stratum'] == stratum]
        group.sort(key=lambda row: (-row['stratum_score'], row['product_code']))
        for row in group[:quota]:
            selected.append(row)
            selected_codes.add(row['product_code'])
    if len(selected) < target_size:
        remainder = [row for row in rows if row['product_code'] not in selected_codes]
        remainder.sort(key=lambda row: row['product_code'])
        selected.extend(remainder[:target_size - len(selected)])
    selected.sort(key=lambda row: row['product_code'])
    return selected[:target_size]


def candidate_code(url: str | None) -> str:
    match = re.search(r'/(W\d+)\.html', url or '', flags=re.I)
    return match.group(1).upper() if match else ''


def write_sample(path: Path, rows: list[dict[str, Any]]) -> None:
    fields = [
        'sample_id', 'competitor_product_code', 'competitor_product', *TRUTH_COLUMNS,
        'competitor_url', 'competitor_price_incl_gst', 'competitor_key_attributes',
        'competitor_category_hierarchy', 'source_evidence_path',
    ]
    for index in range(1, 6):
        fields.extend([
            f'cand{index}_name', f'cand{index}_code', f'cand{index}_url',
            f'cand{index}_price', f'cand{index}_attributes',
        ])
    if FORBIDDEN_MACHINE_COLUMNS & set(fields):
        raise RuntimeError('Machine decision column leaked into blind sample schema')
    with path.open('w', newline='', encoding='utf-8') as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for index, row in enumerate(rows, start=1):
            output = {
                'sample_id': f'BL{index:02d}',
                'competitor_product_code': row['product_code'],
                'competitor_product': row['name'],
                'competitor_url': row['url'] or '',
                'competitor_price_incl_gst': row['price_incl_gst'] if row['price_incl_gst'] is not None else 'n/a',
                'competitor_key_attributes': attribute_text(row['name']),
                'competitor_category_hierarchy': row['category_hierarchy'],
                'source_evidence_path': row['source_evidence_paths'][0] if row['source_evidence_paths'] else '',
            }
            for column in TRUTH_COLUMNS:
                output[column] = ''
            for candidate_index in range(5):
                candidate = row['candidates'][candidate_index] if candidate_index < len(row['candidates']) else None
                prefix = f'cand{candidate_index + 1}_'
                output[prefix + 'name'] = candidate['name'] if candidate else ''
                output[prefix + 'code'] = candidate_code(candidate['url']) if candidate else ''
                output[prefix + 'url'] = candidate['url'] if candidate else ''
                output[prefix + 'price'] = candidate['price'] if candidate and candidate['price'] is not None else ('n/a' if candidate else '')
                output[prefix + 'attributes'] = candidate['attributes'] if candidate else ''
            writer.writerow(output)


def validate_sample(path: Path, expected_rows: int) -> dict[str, Any]:
    with path.open(newline='', encoding='utf-8') as handle:
        rows = list(csv.DictReader(handle))
    fields = rows[0].keys() if rows else []
    machine_columns = FORBIDDEN_MACHINE_COLUMNS & set(fields)
    label_values = [row[column] for row in rows for column in TRUTH_COLUMNS if row[column]]
    candidate_counts = [sum(1 for index in range(1, 6) if row[f'cand{index}_url']) for row in rows]
    result = {
        'rows': len(rows),
        'expected_rows': expected_rows,
        'machine_decision_columns': sorted(machine_columns),
        'filled_label_values': len(label_values),
        'min_candidates': min(candidate_counts, default=0),
        'max_candidates': max(candidate_counts, default=0),
    }
    if len(rows) != expected_rows or machine_columns or label_values:
        raise RuntimeError('Blind sample validation failed: ' + json.dumps(result, sort_keys=True))
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description='Build a blind matcher labelling sample from saved data only')
    parser.add_argument('--target-size', type=int, default=40)
    parser.add_argument('--output', type=Path, default=Path('data/manual/matcher_blind_labelling_sample.csv'))
    args = parser.parse_args()

    base = Path(__file__).resolve().parents[1]
    html_dir = latest_officemax_html_dir(base)
    products = extract_saved_products(html_dir)
    prior_codes = load_prior_evaluation_codes(base)
    eligible_codes = sorted(set(products) - prior_codes)
    sitemap_urls = load_cached_sitemap_urls(base / 'data' / 'sitemaps' / 'warehousestationery')
    price_lookup = ws_price_lookup(base)

    rows = []
    for code in eligible_codes:
        product = products[code]
        candidates = retrieve_candidates(product['name'], sitemap_urls, limit=5)
        enrich_candidate_prices(candidates, price_lookup)
        stratum, score = classify_stratum(product['name'], candidates)
        row = dict(product)
        row.update({'candidates': candidates, 'stratum': stratum, 'stratum_score': score})
        rows.append(row)

    selected = select_strata(rows, args.target_size)
    output = args.output if args.output.is_absolute() else base / args.output
    output.parent.mkdir(parents=True, exist_ok=True)
    write_sample(output, selected)
    validation = validate_sample(output, len(selected))

    stratum_counts = defaultdict(int)
    for row in selected:
        stratum_counts[row['stratum']] += 1
    summary = {
        'output': str(output),
        'source_html_dir': str(html_dir),
        'saved_officemax_product_codes': len(products),
        'prior_evaluation_product_codes': len(set(products) & prior_codes),
        'unused_eligible_product_codes': len(rows),
        'selected_rows': len(selected),
        'target_size': args.target_size,
        'target_size_achievable_without_new_collection': len(rows) >= args.target_size,
        'stratum_counts': dict(sorted(stratum_counts.items())),
        'validation': validation,
        'network_scope': 'saved HTML, SQLite rows, eval artifacts, and cached sitemap only; no retailer/search/sitemap/Tavily fetches; no matcher judge run',
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
