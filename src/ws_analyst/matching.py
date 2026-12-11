from __future__ import annotations

import difflib
import json
import re
import sqlite3
from functools import lru_cache
from datetime import datetime, timezone
from typing import Any

from .brands import brand_segment, is_house_brand
from .db import insert_product_match
from .product_types import core_product_type, same_core_product_type
from .ontology import compare_products, refresh_product_category_assignments
from .review_memory import latest_review_decisions, normalize_sku, product_sku


def norm_text(value: str | None) -> str:
    return re.sub(r'[^a-z0-9]+', '', (value or '').lower())


def name_tokens(value: str | None) -> set[str]:
    tokens = set(re.findall(r'[a-z0-9]+', (value or '').lower()))
    stop = {'the', 'and', 'for', 'with', 'pack', 'each', 'box', 'new', 'nz', 'officemax', 'warehouse', 'stationery', 'ws', 'of'}
    normalized = set()
    for token in tokens:
        if len(token) <= 1 or token in stop:
            continue
        if len(token) > 3 and token.endswith('s') and not token.endswith('ss'):
            token = token[:-1]
        normalized.add(token)
    return normalized


@lru_cache(maxsize=20000)
def dimension_keys(value: str | None) -> set[str]:
    text = (value or '').lower()
    keys = set()
    pair_matches = list(re.finditer(r'\b(\d+(?:\.\d+)?)\s*(?:mm)?\s*x\s*(\d+(?:\.\d+)?)\s*mm\b', text))
    if not pair_matches:
        pair_matches = list(re.finditer(r'\b(\d{3,4})\s*x\s*(\d{3,4})\b', text))
    for match in pair_matches:
        sides = sorted([float(match.group(1)), float(match.group(2))])
        fmt = lambda v: str(int(v)) if v.is_integer() else str(v)
        keys.add(f'{fmt(sides[0])}x{fmt(sides[1])}mm')
    without_multi = re.sub(r'\b\d+(?:\.\d+)?\s*(?:mm)?\s*x\s*\d+(?:\.\d+)?\s*mm\b|\b\d{3,4}\s*x\s*\d{3,4}\b', ' ', text)
    for match in re.finditer(r'\b(\d+(?:\.\d+)?)\s*mm\b', without_multi):
        keys.add(f'{match.group(1)}mm')
    if not keys:
        for match in re.finditer(r'\ba([0-9])\b', text):
            keys.add(f'a{match.group(1)}')
    return keys


@lru_cache(maxsize=20000)
def dimension_pairs(value: str | None) -> list[tuple[float, float]]:
    text = (value or '').lower()
    pairs = []
    pair_matches = list(re.finditer(r'\b(\d+(?:\.\d+)?)\s*(?:mm)?\s*x\s*(\d+(?:\.\d+)?)\s*mm\b', text))
    if not pair_matches:
        pair_matches = list(re.finditer(r'\b(\d{3,4})\s*x\s*(\d{3,4})\b', text))
    for match in pair_matches:
        pairs.append(tuple(sorted([float(match.group(1)), float(match.group(2))])))
    return pairs


def dimension_pair_similarity(a: str | None, b: str | None) -> float:
    best = 0.0
    for left in dimension_pairs(a):
        for right in dimension_pairs(b):
            shared = sum(1 for value in left if value in right)
            ratios = [abs(lv - rv) / max(lv, rv) for lv, rv in zip(left, right)]
            if max(ratios) <= 0.03:
                similarity = 0.95
            elif shared and max(ratios) <= 0.10:
                similarity = 0.85
            elif shared and max(ratios) <= 0.30:
                similarity = 0.55
            elif shared:
                similarity = 0.35
            elif max(ratios) <= 0.10:
                similarity = 0.70
            else:
                similarity = 0.0
            best = max(best, similarity)
    return best


def measurement_incompatible(a: str | None, b: str | None) -> bool:
    da, db = dimension_keys(a), dimension_keys(b)
    # Pack counts may differ for equivalent products, but physical mm dimensions should not.
    return bool(da and db and not (da & db))


FORMAT_FEATURE_PATTERNS = {
    'dispenser': re.compile(r'\bdispenser\b', re.I),
    'holder': re.compile(r'\bholder\b', re.I),
    'kit': re.compile(r'\bkit\b', re.I),
    'mobile': re.compile(r'\bmobile\b', re.I),
    'refill': re.compile(r'\brefill\b', re.I),
    'cleaner': re.compile(r'\bcleaner\b', re.I),
    'marker': re.compile(r'\bmarkers?\b', re.I),
    'easel': re.compile(r'\beasel\b', re.I),
    'film': re.compile(r'\bfilm\b', re.I),
    'planner': re.compile(r'\bplanner\b', re.I),
    'combo': re.compile(r'\bcombo\b', re.I),
    'stand': re.compile(r'\bstand\b', re.I),
    'eraser': re.compile(r'\berasers?\b', re.I),
    'magnets': re.compile(r'\bmagnets?\b', re.I),
    'corkboard': re.compile(r'\bcorkboard\b', re.I),
    'accessories': re.compile(r'\baccessory\b|\baccessories\b', re.I),
    'tray': re.compile(r'\btray\b', re.I),
    'weekly': re.compile(r'\bweekly\b', re.I),
    'daily': re.compile(r'\bdaily\b', re.I),
    'monthly': re.compile(r'\bmonthly\b', re.I),
    'week': re.compile(r'\bweeks?\b', re.I),
    'month': re.compile(r'\bmonths?\b', re.I),
    'undated': re.compile(r'\bundated\b', re.I),
    'student': re.compile(r'\bstudent\b', re.I),
    'meal': re.compile(r'\bmeal\b', re.I),
    'teacher': re.compile(r'\bteachers?\b', re.I),
}


def strip_standard_format_features(value: str | None, standard_features: list[str] | None = None) -> str:
    text = value or ''
    for feature in standard_features or []:
        text = re.sub(re.escape(feature), ' ', text, flags=re.I)
    return re.sub(r'\s+', ' ', text).strip()


@lru_cache(maxsize=20000)
def _format_features_cached(text: str) -> set[str]:
    features = {name for name, pattern in FORMAT_FEATURE_PATTERNS.items() if pattern.search(text)}
    if 'memo cube' in text and re.search(r'\bcomplete\b', text, re.I):
        features.add('holder')
    return features


def format_features(value: str | None, standard_features: list[str] | None = None) -> set[str]:
    text = strip_standard_format_features(value, standard_features).lower()
    return set(_format_features_cached(text))


def format_incompatibility(
    competitor_name: str | None,
    candidate_name: str | None,
    standard_features: list[str] | None = None,
) -> str | None:
    if core_product_type(competitor_name) and not same_core_product_type(competitor_name, candidate_name):
        return None
    competitor_features = format_features(competitor_name, standard_features)
    candidate_features = format_features(candidate_name, standard_features)
    extra = sorted(candidate_features - competitor_features)
    missing = sorted(competitor_features - candidate_features)
    if not extra and not missing:
        return None
    parts = []
    if extra:
        parts.append('candidate has ' + '/'.join(extra))
    if missing:
        parts.append('candidate lacks ' + '/'.join(missing))
    return '; '.join(parts)


def name_similarity(a: str | None, b: str | None, brand_a: str | None = None, brand_b: str | None = None) -> float:
    ta, tb = name_tokens(a), name_tokens(b)
    if not ta or not tb:
        return 0.0
    jaccard = len(ta & tb) / len(ta | tb)
    seq = difflib.SequenceMatcher(None, ' '.join(sorted(ta)), ' '.join(sorted(tb))).ratio()
    score = (jaccard * 0.55) + (seq * 0.45)
    if brand_a and brand_b and is_house_brand(brand_a, a) and is_house_brand(brand_b, b):
        # House-brand equivalents should not be penalized merely because one says
        # OfficeMax and the other says WS/Warehouse Stationery.
        score = min(1.0, score + 0.05)
    elif brand_a and brand_b and norm_text(brand_a) == norm_text(brand_b):
        score = min(1.0, score + 0.08)
    elif brand_a and brand_b and norm_text(brand_a) != norm_text(brand_b):
        score = max(0.0, score - 0.10)
    if dimension_keys(a) and dimension_keys(b) and dimension_keys(a) & dimension_keys(b):
        score = min(1.0, score + 0.06)
    if measurement_incompatible(a, b):
        score = min(score, 0.45)
    return round(score, 4)


def rows_for_retailer(con: sqlite3.Connection, retailer_id: int) -> list[sqlite3.Row]:
    return list(con.execute('SELECT * FROM products WHERE retailer_id=? ORDER BY id', (retailer_id,)))


def _dedupe_key(row: sqlite3.Row) -> str:
    if row['gtin13']:
        return 'gtin:' + row['gtin13']
    if row['product_url']:
        return 'url:' + row['product_url'].split('?', 1)[0].rstrip('/').lower()
    return 'name:' + norm_text(row['name'])


def dedupe_ws_rows(rows: list[sqlite3.Row]) -> list[sqlite3.Row]:
    """Prefer hand-checked/JSON-LD rows over indirect search rows for the same physical product.

    Within search evidence, prefer the freshest source_date; older snippets may
    have stale prices and are retained only as historical evidence.
    """
    rank = {'manual_csv': 0, 'jsonld': 1, 'search': 2}

    def better(row: sqlite3.Row, old: sqlite3.Row) -> bool:
        row_rank = rank.get(row['source'], 9)
        old_rank = rank.get(old['source'], 9)
        if row_rank != old_rank:
            return row_rank < old_rank
        if row['source'] == old['source'] == 'search':
            return (row['source_date'] or '', int(row['id'])) > (old['source_date'] or '', int(old['id']))
        return int(row['id']) < int(old['id'])

    chosen: dict[str, sqlite3.Row] = {}
    for row in rows:
        key = _dedupe_key(row)
        old = chosen.get(key)
        if old is None or better(row, old):
            chosen[key] = row
    return sorted(chosen.values(), key=lambda r: int(r['id']))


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


MATERIAL_FEATURE_TOKENS = {'porcelain', 'acrylic', 'glass', 'aluminium', 'aluminum', 'lacquered', 'steel'}
MATERIAL_ALIASES = {'aluminum': 'aluminium'}


@lru_cache(maxsize=20000)
def material_features(value: str | None) -> set[str]:
    tokens = {token for token in re.findall(r'[a-z]+', (value or '').lower()) if token in MATERIAL_FEATURE_TOKENS}
    return {MATERIAL_ALIASES.get(token, token) for token in tokens}


def surface_material_incompatibility(competitor_name: str | None, candidate_name: str | None) -> str | None:
    competitor_materials = material_features(competitor_name)
    candidate_materials = material_features(candidate_name)
    if not competitor_materials or not candidate_materials or competitor_materials & candidate_materials:
        return None
    return '/'.join(sorted(competitor_materials)) + ' vs ' + '/'.join(sorted(candidate_materials))


def pack_count(value: str | None) -> float | None:
    text = (value or '').lower()
    match = re.search(r'\b(?:carton|box|pack|pkt)\s+of\s+(\d+(?:\.\d+)?)\b', text)
    if not match:
        match = re.search(r'\b(\d+(?:\.\d+)?)\s?(?:pack|pcs|pieces)\b', text)
    return float(match.group(1)) if match else None


def candidate_relevance_score(comp: sqlite3.Row, row: sqlite3.Row) -> float:
    score = name_similarity(comp['name'], row['name'], comp['brand'], row['brand'])
    core = core_product_type(comp['name'])
    if core:
        score += 0.30 if same_core_product_type(comp['name'], row['name']) else -0.30
    competitor_dimensions = dimension_keys(comp['name'])
    candidate_dimensions = dimension_keys(row['name'])
    if competitor_dimensions and candidate_dimensions:
        if competitor_dimensions & candidate_dimensions:
            score += 0.15
        else:
            score += (0.35 * dimension_pair_similarity(comp['name'], row['name'])) - 0.20
    elif competitor_dimensions and not candidate_dimensions:
        score -= 0.05
    competitor_pack = pack_count(comp['name'])
    candidate_pack = pack_count(row['name'])
    if competitor_pack and candidate_pack:
        score += 0.12 if competitor_pack == candidate_pack else -0.08
    competitor_materials = material_features(comp['name'])
    candidate_materials = material_features(row['name'])
    if competitor_materials and candidate_materials:
        score += 0.20 if competitor_materials & candidate_materials else -0.20
    if format_incompatibility(comp['name'], row['name']):
        score -= 0.20
    return round(score, 4)


def best_name_matches(comp: sqlite3.Row, ws_rows: list[sqlite3.Row]) -> list[tuple[sqlite3.Row, float]]:
    scored = [
        (row, name_similarity(comp['name'], row['name'], comp['brand'], row['brand']))
        for row in ws_rows
    ]
    scored.sort(key=lambda item: (item[1], item[0]['source_date'] or '', int(item[0]['id'])), reverse=True)
    return scored


def best_candidate_matches(comp: sqlite3.Row, ws_rows: list[sqlite3.Row]) -> list[tuple[sqlite3.Row, float]]:
    scored = [(row, candidate_relevance_score(comp, row)) for row in ws_rows]
    scored.sort(key=lambda item: (item[1], item[0]['source_date'] or '', int(item[0]['id'])), reverse=True)
    return scored


def parse_quantity(name: str | None) -> tuple[float, str] | None:
    """Return a rough comparison quantity: metres, sheets/pages, or items in pack."""
    text = (name or '').lower()
    if not text:
        return None
    pack = re.search(r'\b(?:carton|box|pack|pkt)\s+of\s+(\d+(?:\.\d+)?)\b', text)
    if not pack:
        pack = re.search(r'\b(\d+(?:\.\d+)?)\s?(?:pack|pcs|pieces)\b', text)
    pack_count = float(pack.group(1)) if pack else 1.0
    metre_matches = re.findall(r'(?<![a-z0-9])(\d+(?:\.\d+)?)\s?m\b', text)
    if metre_matches:
        # Use the final metre measurement: in "18mm x 33m" that is length, and it avoids
        # misreading a leading brand such as 3M as a measurement. Multiply by pack count
        # so a 6-pack of 100m tape is compared per metre over 600m.
        return float(metre_matches[-1]) * pack_count, 'metre'
    sheet = re.search(r'\b(\d+(?:\.\d+)?)\s?(sheet|sheets)\b', text)
    if sheet:
        return float(sheet.group(1)) * pack_count, 'sheet'
    page = re.search(r'\b(\d+(?:\.\d+)?)\s?(page|pages)\b', text)
    if page:
        return float(page.group(1)) * pack_count, 'page'
    if pack:
        return pack_count, 'item'
    return None

def unit_price(price: float | None, name: str | None) -> tuple[float | None, str | None]:
    quantity = parse_quantity(name)
    if price is None or quantity is None or quantity[0] == 0:
        return None, quantity[1] if quantity else None
    return round(float(price) / quantity[0], 6), quantity[1]


def price_metadata(row: sqlite3.Row) -> tuple[str, float]:
    source = row['source'] or 'none'
    if row['price'] is None:
        return 'none', 0.0
    if source == 'manual_csv':
        return source, 0.95
    if source == 'jsonld':
        return source, 0.90
    if source == 'search':
        confidence = 0.65
        try:
            metadata = json.loads(row['source_metadata_json'] or '{}')
            confidence = float(metadata.get('price_confidence') or confidence)
        except Exception:
            pass
        return source, confidence
    return source, 0.50


def search_price_ambiguous(row: sqlite3.Row) -> bool:
    if row['source'] != 'search':
        return False
    try:
        return bool(json.loads(row['source_metadata_json'] or '{}').get('price_ambiguous'))
    except Exception:
        return False


def parse_source_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def stale_search_price(row: sqlite3.Row, max_age_days: int = 14) -> bool:
    if row['source'] != 'search' or row['price'] is None:
        return False
    parsed = parse_source_datetime(row['source_date'])
    if parsed is None:
        return True
    age = datetime.now(timezone.utc) - parsed.astimezone(timezone.utc)
    return age.days >= max_age_days


def match_brand_segment(comp: sqlite3.Row, ws_row: sqlite3.Row | None) -> str:
    if is_house_brand(comp['brand'], comp['name']) or (ws_row is not None and is_house_brand(ws_row['brand'], ws_row['name'])):
        return 'house_brand'
    return brand_segment(comp['brand'], comp['name'])


def match_details(comp: sqlite3.Row, ws_row: sqlite3.Row | None, match_type: str | None) -> dict[str, Any]:
    comp_price = float(comp['price']) if comp['price'] is not None else None
    ws_price = float(ws_row['price']) if ws_row is not None and ws_row['price'] is not None else None
    price_source, price_confidence = price_metadata(ws_row) if ws_row is not None else ('none', 0.0)
    comp_unit, comp_unit_type = unit_price(comp_price, comp['name'])
    ws_unit, ws_unit_type = unit_price(ws_price, ws_row['name'] if ws_row is not None else None)
    unit_type = comp_unit_type if comp_unit_type == ws_unit_type else None
    comp_unit_cmp = comp_unit if unit_type else None
    ws_unit_cmp = ws_unit if unit_type else None
    return {
        'match_type': match_type,
        'price_source': price_source if ws_price is not None else 'none',
        'competitor_price_incl_gst': comp_price,
        'ws_price_incl_gst': ws_price,
        'price_confidence': price_confidence if ws_price is not None else 0.0,
        'shelf_price_delta': round(ws_price - comp_price, 4) if ws_price is not None and comp_price is not None else None,
        'shelf_price_pct_delta': round(((ws_price - comp_price) / comp_price) * 100.0, 2) if ws_price is not None and comp_price not in (None, 0) else None,
        'competitor_unit_price': comp_unit_cmp,
        'ws_unit_price': ws_unit_cmp,
        'unit_type': unit_type,
        'unit_price_delta': round(ws_unit_cmp - comp_unit_cmp, 6) if ws_unit_cmp is not None and comp_unit_cmp is not None else None,
        'brand_segment': match_brand_segment(comp, ws_row),
    }


def price_evidence(details: dict[str, Any]) -> str:
    parts = []
    if details.get('competitor_price_incl_gst') is not None or details.get('ws_price_incl_gst') is not None:
        parts.append(
            f"shelf comp={details.get('competitor_price_incl_gst')} ws={details.get('ws_price_incl_gst')} "
            f"delta={details.get('shelf_price_delta')} pct_delta={details.get('shelf_price_pct_delta')}%"
        )
    if details.get('unit_type'):
        parts.append(
            f"unit/{details['unit_type']} comp={details.get('competitor_unit_price')} "
            f"ws={details.get('ws_unit_price')} delta={details.get('unit_price_delta')}"
        )
    parts.append(f"price_source={details.get('price_source')} price_confidence={details.get('price_confidence')}")
    return '; '.join(parts)


def insert_no_source_match(con: sqlite3.Connection, run_id: int, comp: sqlite3.Row) -> None:
    details = match_details(comp, None, None)
    insert_product_match(
        con, run_id, int(comp['id']), None, 'name', 0.0, 'no_ws_source',
        'No WSL product source was available; automated WSL fetching was blocked/unavailable and no manual/search rows matched.',
        details,
    )


def insert_exact_match(
    con: sqlite3.Connection,
    run_id: int,
    comp: sqlite3.Row,
    row: sqlite3.Row,
    method: str,
    confidence: float,
    evidence: str,
) -> None:
    details = match_details(comp, row, 'identical')
    insert_product_match(
        con, run_id, int(comp['id']), int(row['id']), method, confidence, 'auto_matched',
        evidence + '; match_type=identical; ' + price_evidence(details), details,
    )


def rule_evaluation(
    comp: sqlite3.Row,
    scored: list[tuple[sqlite3.Row, float]],
    auto_threshold: float,
    review_threshold: float,
    close_delta: float,
) -> dict[str, Any]:
    if not scored:
        return {'row': None, 'confidence': 0.0, 'status': 'no_match', 'close_second': False, 'second_score': 0.0}
    top_row, top_score = scored[0]
    second_score = scored[1][1] if len(scored) > 1 else 0.0
    close_second = (top_score - second_score) <= close_delta
    no_search_price = top_row['source'] == 'search' and top_row['price'] is None
    ambiguous_search_price = search_price_ambiguous(top_row)
    if top_score < review_threshold:
        status = 'no_match'
    elif top_score >= auto_threshold and not close_second and not no_search_price and not ambiguous_search_price:
        status = 'auto_matched'
    else:
        status = 'manual_review'
    return {
        'row': top_row,
        'confidence': float(top_score),
        'status': status,
        'close_second': close_second,
        'second_score': float(second_score),
    }


def add_rule_details(details: dict[str, Any], rule: dict[str, Any]) -> dict[str, Any]:
    row = rule.get('row')
    details = dict(details)
    details.update({
        'rule_ws_product_id': int(row['id']) if row is not None else None,
        'rule_confidence': rule.get('confidence'),
        'rule_status': rule.get('status'),
    })
    return details


def insert_llm_no_candidate(
    con: sqlite3.Connection,
    run_id: int,
    comp: sqlite3.Row,
    rule: dict[str, Any],
    reason: str,
) -> None:
    details = add_rule_details(match_details(comp, None, 'equivalent'), rule)
    insert_product_match(
        con, run_id, int(comp['id']), None, 'name', 0.0, 'no_match',
        reason + '; match_type=equivalent; ' + price_evidence(details), details,
    )


def ontology_details(comparison: Any) -> dict[str, Any]:
    return {
        'ontology_category': comparison.category,
        'ontology_status': comparison.status,
        'ontology_reasons': comparison.reasons,
        'ontology_notes': comparison.notes,
        'ontology_unknowns': comparison.unknowns,
        'ontology_competitor_attributes': comparison.competitor_attributes,
        'ontology_candidate_attributes': comparison.candidate_attributes,
    }


def material_aware_comparison(
    competitor_name: str | None,
    candidate_name: str | None,
    catalog_names: list[str],
) -> Any:
    """Ontology comparison with a deterministic explicit-material override.

    The LLM occasionally misses a material that is explicit in the candidate
    name. When both sides state different surface materials for the same kind
    of product, classify the row as a reviewable material alternative even if
    ontology attribute parsing or the judge would otherwise treat it as unknown.
    Strict incompatibilities still dominate the alternative classification.
    """
    comparison = compare_products(competitor_name, candidate_name, catalog_names)
    mismatch = surface_material_incompatibility(competitor_name, candidate_name)
    if mismatch and comparison.status == 'unknown':
        comparison.status = 'alternative'
        reason = 'surface_material differs: ' + mismatch
        if reason not in comparison.reasons and not any(r.startswith('surface_material differs:') for r in comparison.reasons):
            comparison.reasons.append(reason)
    return comparison


def first_material_alternative(
    comp: sqlite3.Row,
    scored_rows: list[tuple[sqlite3.Row, float]],
    catalog_names: list[str],
) -> tuple[sqlite3.Row, Any] | None:
    comparisons = [(row, material_aware_comparison(comp['name'], row['name'], catalog_names)) for row, _score in scored_rows]
    competitor_material = next(
        (comparison.competitor_attributes.get('surface_material') for _row, comparison in comparisons if comparison.category == 'whiteboard'),
        None,
    )
    if competitor_material:
        exact_material_available = any(
            comparison.status == 'compatible' and comparison.candidate_attributes.get('surface_material') == competitor_material
            for _row, comparison in comparisons
        )
        if exact_material_available:
            return None
    for row, comparison in comparisons:
        if comparison.status == 'alternative':
            return row, comparison
    return None


def prefer_explicit_material_alternative(
    comp: sqlite3.Row,
    selected: sqlite3.Row,
    selected_comparison: Any,
    scored_rows: list[tuple[sqlite3.Row, float]],
    catalog_names: list[str],
) -> tuple[sqlite3.Row, Any, bool]:
    """Surface an explicit material alternative when the selected row has unknown material.

    An unspecified surface cannot be confirmed equivalent, while an explicit material
    difference is exactly the reviewable alternative the ontology is intended to expose.
    An explicit alternative is never auto-matched; an unspecified surface remains reviewable evidence.
    """
    if selected_comparison.status != 'compatible' or selected_comparison.candidate_attributes.get('surface_material'):
        return selected, selected_comparison, False
    found = first_material_alternative(comp, scored_rows, catalog_names)
    if found is None:
        return selected, selected_comparison, False
    alternative, alternative_comparison = found
    if int(alternative['id']) == int(selected['id']):
        return selected, selected_comparison, False
    return alternative, alternative_comparison, True


def row_has_sku(row: sqlite3.Row, sku: str) -> bool:
    wanted = normalize_sku(sku)
    return bool(wanted) and product_sku(row) == wanted


def find_ws_row_by_sku(con: sqlite3.Connection, ws_retailer_id: int, sku: str, current_rows: list[sqlite3.Row]) -> sqlite3.Row | None:
    for row in current_rows:
        if row_has_sku(row, sku):
            return row
    wanted = normalize_sku(sku)
    if not wanted:
        return None
    rows = con.execute(
        """
        SELECT * FROM products
        WHERE retailer_id=? AND (upper(COALESCE(sku,''))=? OR upper(COALESCE(product_code,''))=? OR product_url LIKE ?)
        ORDER BY CASE source WHEN 'manual_csv' THEN 0 WHEN 'jsonld' THEN 1 ELSE 2 END, id DESC
        """,
        (ws_retailer_id, wanted, wanted, '%/' + wanted + '.html'),
    ).fetchall()
    if rows:
        return rows[0]
    return None


def review_memory_names_stale(review: sqlite3.Row, comp: sqlite3.Row, ws_row: sqlite3.Row) -> bool:
    reviewed_comp_type = core_product_type(review['competitor_product_name'])
    current_comp_type = core_product_type(comp['name'])
    reviewed_ws_type = core_product_type(review['ws_product_name'])
    current_ws_type = core_product_type(ws_row['name'])
    return bool(
        (reviewed_comp_type and current_comp_type and reviewed_comp_type != current_comp_type)
        or (reviewed_ws_type and current_ws_type and reviewed_ws_type != current_ws_type)
    )


def insert_review_memory_match(
    con: sqlite3.Connection,
    run_id: int,
    comp: sqlite3.Row,
    ws_row: sqlite3.Row,
    review: sqlite3.Row,
) -> tuple[str, dict[str, Any]]:
    details = match_details(comp, ws_row, 'equivalent')
    confidence = name_similarity(comp['name'], ws_row['name'], comp['brand'], ws_row['brand'])
    status = 'auto_matched'
    stale_note = ''
    if review_memory_names_stale(review, comp, ws_row):
        status = 'manual_review'
        stale_note = '; stored product names no longer have the same product type, so the old decision requires fresh review'
    no_price = ws_row['source'] == 'search' and ws_row['price'] is None
    if no_price:
        status = 'manual_review'
    evidence = (
        f"Persistent human review override: review_id={review['id']} decision=accepted reviewer={review['reviewer']} "
        f"date={review['review_date']} reason={review['reason']}; exact SKU pair "
        f"{review['competitor_sku']}↔{review['ws_sku']}; algorithmic name similarity {confidence:.3f} is contextual only; "
        f"match_type=equivalent{stale_note}"
    )
    if no_price:
        evidence += '; search result had no price, forced manual review'
    evidence += '; ' + price_evidence(details)
    insert_product_match(con, run_id, int(comp['id']), int(ws_row['id']), 'name', confidence, status, evidence, details)
    return status, details


def insert_review_memory_missing_ws(
    con: sqlite3.Connection,
    run_id: int,
    comp: sqlite3.Row,
    review: sqlite3.Row,
) -> dict[str, Any]:
    details = match_details(comp, None, 'equivalent')
    evidence = (
        f"Persistent human review override could not resolve the approved WS SKU: review_id={review['id']} "
        f"decision=accepted reviewer={review['reviewer']} date={review['review_date']} reason={review['reason']}; "
        f"exact SKU pair {review['competitor_sku']}↔{review['ws_sku']}; manual review required rather than substituting another candidate; "
        f"match_type=equivalent; {price_evidence(details)}"
    )
    insert_product_match(con, run_id, int(comp['id']), None, 'name', 0.0, 'manual_review', evidence, details)
    return details


def run_matching(
    con: sqlite3.Connection,
    run_id: int,
    competitor_retailer_id: int,
    ws_retailer_id: int,
    config: dict[str, Any],
    competitor_product_ids: set[int] | None = None,
    ws_product_ids: set[int] | None = None,
    env: dict[str, str] | None = None,
    data_dir: Any = None,
    use_llm_judge: bool = False,
    candidate_map: dict[int, list[int]] | None = None,
) -> dict[str, Any]:
    match_cfg = config['matching']
    auto_threshold = float(match_cfg['auto_threshold'])
    review_threshold = float(match_cfg['review_threshold'])
    close_delta = float(match_cfg['close_second_delta'])
    competitors = rows_for_retailer(con, competitor_retailer_id)
    if competitor_product_ids is not None:
        competitors = [row for row in competitors if int(row["id"]) in competitor_product_ids]
    all_ws_rows = rows_for_retailer(con, ws_retailer_id)
    if ws_product_ids is not None:
        all_ws_rows = [row for row in all_ws_rows if int(row["id"]) in ws_product_ids]
    ws_rows = dedupe_ws_rows(all_ws_rows)
    rows_by_id = {int(row['id']): row for row in ws_rows}
    catalog_names = list(dict.fromkeys([row['name'] for row in competitors] + [row['name'] for row in ws_rows]))
    ontology_assignment_count = refresh_product_category_assignments(con, list(competitors) + list(ws_rows), catalog_names)
    retailer_key_row = con.execute('SELECT key FROM retailers WHERE id=?', (competitor_retailer_id,)).fetchone()
    competitor_retailer_key = retailer_key_row['key'] if retailer_key_row else str(competitor_retailer_id)
    summary: dict[str, Any] = {
        'competitor_products': len(competitors), 'ws_products': len(all_ws_rows),
        'ws_products_after_dedupe': len(ws_rows), 'inserted': 0, 'auto_matched': 0,
        'manual_review': 0, 'no_match': 0, 'no_ws_source': 0, 'identical': 0, 'equivalent': 0,
        'house_brand_segment': 0, 'llm_judged': 0, 'llm_errors': 0, 'llm_rejected': 0, 'format_rejected': 0,
        'ontology_assignments': ontology_assignment_count, 'ontology_rejected': 0, 'ontology_alternatives': 0,
    }
    for comp in competitors:
        comp_sku = product_sku(comp)
        review_decisions = latest_review_decisions(con, competitor_retailer_key, comp_sku) if comp_sku else {}
        accepted_reviews = [row for row in review_decisions.values() if row['decision'] == 'accepted']
        if accepted_reviews:
            accepted_review = sorted(accepted_reviews, key=lambda row: int(row['id']), reverse=True)[0]
            reviewed_ws_row = find_ws_row_by_sku(con, ws_retailer_id, accepted_review['ws_sku'], ws_rows)
            if reviewed_ws_row is not None:
                status, details = insert_review_memory_match(con, run_id, comp, reviewed_ws_row, accepted_review)
                summary['inserted'] += 1
                summary[status] += 1
                summary['equivalent'] += 1
                summary['house_brand_segment'] += 1 if details['brand_segment'] == 'house_brand' else 0
                continue
            details = insert_review_memory_missing_ws(con, run_id, comp, accepted_review)
            summary['inserted'] += 1
            summary['manual_review'] += 1
            summary['equivalent'] += 1
            summary['house_brand_segment'] += 1 if details['brand_segment'] == 'house_brand' else 0
            continue
        if not ws_rows:
            insert_no_source_match(con, run_id, comp)
            summary['inserted'] += 1
            summary['no_ws_source'] += 1
            continue
        barcode_row = exact_barcode_match(comp, ws_rows)
        if barcode_row is not None:
            details = match_details(comp, barcode_row, 'identical')
            insert_exact_match(
                con, run_id, comp, barcode_row, 'barcode', 1.0,
                f"Exact normalized GTIN-13 match: {comp['gtin13']}",
            )
            summary['inserted'] += 1
            summary['auto_matched'] += 1
            summary['identical'] += 1
            summary['house_brand_segment'] += 1 if details['brand_segment'] == 'house_brand' else 0
            continue
        mpn_row = exact_mpn_match(comp, ws_rows)
        if mpn_row is not None:
            details = match_details(comp, mpn_row, 'identical')
            insert_exact_match(
                con, run_id, comp, mpn_row, 'mpn', 0.95,
                'Exact normalized brand + MPN match',
            )
            summary['inserted'] += 1
            summary['auto_matched'] += 1
            summary['identical'] += 1
            summary['house_brand_segment'] += 1 if details['brand_segment'] == 'house_brand' else 0
            continue

        if candidate_map is not None:
            base_ids = list(dict.fromkeys(candidate_map.get(int(comp['id']), [])))
            base_rows = [rows_by_id[pid] for pid in base_ids if pid in rows_by_id]
            base_row_ids = {int(row['id']) for row in base_rows}
            fallback_min_score = float(match_cfg.get('historical_fallback_min_score', 0.45))
            fallback_limit = int(match_cfg.get('historical_fallback_max_candidates', 5))
            fallback_rows = []
            for row, score in best_name_matches(comp, ws_rows):
                if int(row['id']) in base_row_ids:
                    continue
                if score < fallback_min_score or len(fallback_rows) >= fallback_limit:
                    break
                fallback_rows.append(row)
            pool = base_rows + fallback_rows
            pool_limit = int(match_cfg.get('candidate_pool_per_product', 8))
            scored = best_candidate_matches(comp, pool)[:pool_limit]
        else:
            pool = ws_rows
            scored = best_candidate_matches(comp, pool)
        rejected_skus = {sku for sku, row in review_decisions.items() if row['decision'] == 'rejected'}
        rejected_candidate_count = 0
        if rejected_skus:
            rejected_candidate_count = sum(1 for row in pool if product_sku(row) in rejected_skus)
            pool = [row for row in pool if product_sku(row) not in rejected_skus]
            scored = [(row, score) for row, score in scored if product_sku(row) not in rejected_skus]
        review_rejection_note = (
            f'; {rejected_candidate_count} candidate(s) excluded by persistent rejected review'
            if rejected_candidate_count else ''
        )
        rule = rule_evaluation(comp, best_name_matches(comp, pool), auto_threshold, review_threshold, close_delta)

        if not use_llm_judge:
            # Legacy deterministic path, retained for tests and comparison.
            if not scored or rule['status'] == 'no_match':
                ws_row = rule['row']
                ws_id = int(ws_row['id']) if ws_row is not None else None
                details = add_rule_details(match_details(comp, ws_row, 'equivalent'), rule)
                insert_product_match(
                    con, run_id, int(comp['id']), ws_id, 'name', float(rule['confidence']), 'no_match',
                    f"Best name similarity {rule['confidence']:.3f} is below review threshold {review_threshold:.2f}; match_type=equivalent; {price_evidence(details)}",
                    details,
                )
                summary['inserted'] += 1
                summary['no_match'] += 1
                summary['equivalent'] += 1
                summary['house_brand_segment'] += 1 if details['brand_segment'] == 'house_brand' else 0
                continue
            top_row = rule['row']
            details = add_rule_details(match_details(comp, top_row, 'equivalent'), rule)
            status = rule['status']
            evidence = (
                f"Name similarity {rule['confidence']:.3f}; second-best {rule['second_score']:.3f}; "
                f"competitor='{comp['name']}' WSL='{top_row['name']}'; match_type=equivalent"
            )
            if rule['close_second']:
                evidence += '; close second candidate forced manual review'
            if top_row['source'] == 'search' and top_row['price'] is None:
                evidence += '; search result had no price, forced manual review'
            if search_price_ambiguous(top_row):
                evidence += '; search price was ambiguous, forced manual review'
            evidence += '; ' + price_evidence(details)
            insert_product_match(con, run_id, int(comp['id']), int(top_row['id']), 'name', float(rule['confidence']), status, evidence, details)
            summary['inserted'] += 1
            summary[status] += 1
            summary['equivalent'] += 1
            summary['house_brand_segment'] += 1 if details['brand_segment'] == 'house_brand' else 0
            continue

        max_judge_candidates = int(config.get('llm_judge', {}).get('max_candidates_per_product', 3))
        standard_features = config.get('llm_judge', {}).get('standard_included_features') or []
        compatible_scored = []
        format_rejections = []
        ontology_comparisons: dict[int, Any] = {}
        for row, score in scored:
            mismatch = format_incompatibility(comp['name'], row['name'], standard_features)
            ontology_comparison = compare_products(comp['name'], row['name'], catalog_names)
            ontology_comparisons[int(row['id'])] = ontology_comparison
            if ontology_comparison.status == 'incompatible':
                mismatch = 'ontology guard: ' + '; '.join(ontology_comparison.reasons)
            if mismatch:
                format_rejections.append((row, score, mismatch))
            else:
                compatible_scored.append((row, score))
        ontology_category_seen = any(comparison.category for comparison in ontology_comparisons.values())
        if ontology_category_seen:
            # For ontology-covered categories, unrelated retrieval noise must not
            # dilute the judge pool or mask a strict same-category rejection.
            compatible_scored = [
                (row, score) for row, score in compatible_scored
                if ontology_comparisons[int(row['id'])].category is not None
            ]
        judge_rows = [row for row, _score in compatible_scored[:max_judge_candidates]]
        if not judge_rows:
            if format_rejections:
                details = add_rule_details(match_details(comp, None, 'equivalent'), rule)
                ontology_rejections = [ontology_comparisons[int(row['id'])] for row, _score, _mismatch in format_rejections if ontology_comparisons.get(int(row['id'])) and ontology_comparisons[int(row['id'])].status == 'incompatible']
                if ontology_rejections:
                    details.update(ontology_details(ontology_rejections[0]))
                    details['ontology_rejected_candidate_count'] = len(ontology_rejections)
                    summary['ontology_rejected'] += 1
                same_type_seen = any(same_core_product_type(comp['name'], row['name']) for row, _score, _mismatch in format_rejections)
                details['search_candidate_quality'] = 'same_type_rejected' if same_type_seen else 'unrelated_search_results'
                rejection_basis = (
                    'same-type candidate rejected on format/spec; confirmed range gap'
                    if same_type_seen else
                    'search returned unrelated items; not a confirmed range gap'
                )
                rejection_text = '; '.join(
                    f"{row['name']} ({mismatch})" for row, _score, mismatch in format_rejections[:3]
                )
                insert_product_match(
                    con, run_id, int(comp['id']), None, 'name', 0.0, 'no_match',
                    f"Deterministic format guard rejected all candidates: {rejection_text}; {rejection_basis}; match_type=equivalent; {price_evidence(details)}",
                    details,
                )
                summary['inserted'] += 1
                summary['no_match'] += 1
                summary['format_rejected'] += 1
                summary['equivalent'] += 1
            else:
                insert_llm_no_candidate(con, run_id, comp, rule, 'No search-derived WSL candidates were available for the LLM judge' + review_rejection_note)
                summary['inserted'] += 1
                summary['no_match'] += 1
                summary['equivalent'] += 1
            continue
        if env is None or data_dir is None:
            raise RuntimeError('LLM judge requires env and data_dir')
        from .llm_judge import judge_candidates
        judgment = judge_candidates(con, run_id, competitor_retailer_id, comp, judge_rows, env, config, data_dir, catalog_names)
        result = judgment['result']
        summary['llm_judged'] += 1
        if result is None:
            alternative_found = first_material_alternative(comp, compatible_scored, catalog_names)
            if alternative_found is not None:
                alternative_row, alternative_comparison = alternative_found
                details = add_rule_details(match_details(comp, alternative_row, 'equivalent'), rule)
                details.update({'llm_response_path': judgment.get('response_path')})
                details.update(ontology_details(alternative_comparison))
                details['ontology_material_alternative'] = 1
                evidence = (
                    f"LLM judge failed after retry: {judgment.get('error')}; ontology material alternative requires manual review: "
                    f"{'; '.join(alternative_comparison.reasons)}; match_type=equivalent; {price_evidence(details)}"
                )
                insert_product_match(con, run_id, int(comp['id']), int(alternative_row['id']), 'name', 0.60, 'manual_review', evidence, details)
                summary['ontology_alternatives'] += 1
            else:
                details = add_rule_details(match_details(comp, None, 'equivalent'), rule)
                details.update({'llm_response_path': judgment.get('response_path')})
                insert_product_match(
                    con, run_id, int(comp['id']), None, 'name', 0.0, 'manual_review',
                    f"LLM judge failed after retry: {judgment.get('error')}; match_type=equivalent; {price_evidence(details)}",
                    details,
                )
            summary['inserted'] += 1
            summary['manual_review'] += 1
            summary['llm_errors'] += 1
            summary['equivalent'] += 1
            continue
        llm_common = {
            'llm_is_equivalent': 1 if result.is_equivalent else 0,
            'llm_product_type': result.product_type,
            'llm_key_differences_json': json.dumps(result.key_differences.model_dump(), ensure_ascii=False),
            'llm_reason': result.reason,
            'llm_response_path': judgment.get('response_path'),
        }
        if result.best_candidate_id is None:
            alternative_found = first_material_alternative(comp, compatible_scored, catalog_names)
            if alternative_found is not None:
                alternative_row, alternative_comparison = alternative_found
                details = add_rule_details(match_details(comp, alternative_row, 'equivalent'), rule)
                details.update(llm_common)
                details.update(ontology_details(alternative_comparison))
                details['ontology_material_alternative'] = 1
                evidence = (
                    f"Ontology material alternative requires manual review: {'; '.join(alternative_comparison.reasons)}; "
                    f"LLM rejected equivalence: {result.reason}; match_type=equivalent"
                )
                if alternative_comparison.notes:
                    evidence += '; ' + '; '.join(alternative_comparison.notes)
                evidence += '; ' + price_evidence(details)
                insert_product_match(con, run_id, int(comp['id']), int(alternative_row['id']), 'name', 0.60, 'manual_review', evidence, details)
                summary['inserted'] += 1
                summary['manual_review'] += 1
                summary['llm_rejected'] += 1
                summary['ontology_alternatives'] += 1
                summary['equivalent'] += 1
                continue
            details = add_rule_details(match_details(comp, None, 'equivalent'), rule)
            details.update(llm_common)
            same_type_seen = any(same_core_product_type(comp['name'], row['name']) for row in judge_rows)
            details['search_candidate_quality'] = 'same_type_rejected' if same_type_seen else 'unrelated_search_results'
            rejection_basis = (
                'same-type candidate rejected on format/spec; confirmed range gap'
                if same_type_seen else
                'search returned unrelated items; not a confirmed range gap'
            )
            insert_product_match(
                con, run_id, int(comp['id']), None, 'name', 0.0, 'no_match',
                f"LLM judge rejected all candidates as not the same kind of product: {result.reason}; {rejection_basis}; match_type=equivalent; {price_evidence(details)}",
                details,
            )
            summary['inserted'] += 1
            summary['no_match'] += 1
            summary['llm_rejected'] += 1
            summary['equivalent'] += 1
            continue
        selected = rows_by_id.get(int(result.best_candidate_id))
        if selected is None:
            details = add_rule_details(match_details(comp, None, 'equivalent'), rule)
            details.update(llm_common)
            insert_product_match(
                con, run_id, int(comp['id']), None, 'name', 0.0, 'manual_review',
                'LLM selected a candidate outside the deduplicated pool; manual review required; match_type=equivalent',
                details,
            )
            summary['inserted'] += 1
            summary['manual_review'] += 1
            summary['llm_errors'] += 1
            summary['equivalent'] += 1
            continue
        from .llm_judge import accessory_guardrail_reason
        confidence = float(result.confidence)
        selected_material_mismatch = surface_material_incompatibility(comp['name'], selected['name'])
        selected_ontology_comparison = material_aware_comparison(comp['name'], selected['name'], catalog_names)
        selected, selected_ontology_comparison, ontology_alternative_override = prefer_explicit_material_alternative(
            comp, selected, selected_ontology_comparison, compatible_scored, catalog_names
        )
        if ontology_alternative_override:
            llm_common['llm_guardrail_applied'] = 1
            llm_common['llm_guardrail_reason'] = 'ontology preferred explicit material alternative over unspecified-material candidate'
        selected_material_mismatch = surface_material_incompatibility(comp['name'], selected['name'])
        if selected_material_mismatch:
            result.key_differences.material = selected_material_mismatch
            llm_common['llm_key_differences_json'] = json.dumps(result.key_differences.model_dump(), ensure_ascii=False)
        guardrail_reason = accessory_guardrail_reason(result, standard_features)
        selected_format_mismatch = format_incompatibility(comp['name'], selected['name'], standard_features)
        if selected_ontology_comparison.status == 'incompatible':
            selected_format_mismatch = 'ontology guard: ' + '; '.join(selected_ontology_comparison.reasons)
        if selected_format_mismatch or guardrail_reason:
            rejection_reason = selected_format_mismatch or str(guardrail_reason)
            details = add_rule_details(match_details(comp, None, 'equivalent'), rule)
            details.update(llm_common)
            if guardrail_reason:
                llm_common['llm_guardrail_applied'] = 1
                llm_common['llm_guardrail_reason'] = f'format rejection: {guardrail_reason}'
                details['llm_guardrail_applied'] = 1
                details['llm_guardrail_reason'] = llm_common['llm_guardrail_reason']
            insert_product_match(
                con, run_id, int(comp['id']), None, 'name', 0.0, 'no_match',
                f"Deterministic format guard rejected selected candidate {selected['name']}: {rejection_reason}; match_type=equivalent; {price_evidence(details)}",
                details,
            )
            summary['inserted'] += 1
            summary['no_match'] += 1
            summary['llm_rejected'] += 1
            summary['format_rejected'] += 1
            summary['equivalent'] += 1
            continue
        if confidence >= auto_threshold:
            status = 'auto_matched'
        elif confidence >= review_threshold:
            status = 'manual_review'
        else:
            status = 'no_match'
        no_search_price = selected['source'] == 'search' and selected['price'] is None
        ambiguous_search_price = search_price_ambiguous(selected)
        stale_price = stale_search_price(selected)
        if selected_material_mismatch and status == 'auto_matched':
            status = 'manual_review'
        if selected_ontology_comparison.status == 'alternative':
            status = 'manual_review'
        elif selected_ontology_comparison.unknowns and status == 'auto_matched':
            status = 'manual_review'
        if no_search_price:
            status = 'manual_review'
        elif (ambiguous_search_price or stale_price) and status == 'auto_matched':
            status = 'manual_review'
        details = add_rule_details(match_details(comp, selected, 'equivalent'), rule)
        details.update(llm_common)
        details.update(ontology_details(selected_ontology_comparison))
        if selected_ontology_comparison.status == 'alternative' or selected_material_mismatch:
            details['ontology_material_alternative'] = 1
            summary['ontology_alternatives'] += 1
        evidence = (
            f"LLM equivalence confidence {confidence:.3f}; rule similarity {rule['confidence']:.3f} ({rule['status']}); "
            f"type={result.product_type}; reason={result.reason}; match_type=equivalent"
        )
        if llm_common.get('llm_guardrail_applied'):
            evidence += '; accessory guardrail ' + str(llm_common['llm_guardrail_reason'])
        if selected_material_mismatch:
            evidence += f'; explicit surface-material mismatch: {selected_material_mismatch}; auto-match blocked'
        if selected_ontology_comparison.status == 'alternative':
            evidence += '; ontology material alternative: ' + '; '.join(selected_ontology_comparison.reasons) + '; manual review required'
        if ontology_alternative_override:
            evidence += '; ontology preferred explicit material alternative over unspecified-material candidate'
        if selected_ontology_comparison.notes:
            evidence += '; ' + '; '.join(selected_ontology_comparison.notes)
        if selected_ontology_comparison.unknowns:
            evidence += '; ontology exact-required attribute unknown: ' + '/'.join(selected_ontology_comparison.unknowns) + '; auto-match blocked'
        if no_search_price:
            evidence += '; search result had no price, forced manual review'
        if ambiguous_search_price:
            evidence += '; search price was ambiguous, forced manual review'
        if stale_price:
            evidence += '; search price is older than 14 days, forced manual review'
        evidence += '; ' + price_evidence(details)
        insert_product_match(con, run_id, int(comp['id']), int(selected['id']), 'name', confidence, status, evidence, details)
        summary['inserted'] += 1
        summary[status] += 1
        summary['equivalent'] += 1
        summary['house_brand_segment'] += 1 if details['brand_segment'] == 'house_brand' else 0
    return summary
