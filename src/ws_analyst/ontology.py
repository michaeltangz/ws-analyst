from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from pydantic import BaseModel, Field

from .db import utc_now
from .product_types import core_product_type

ONTOLOGY_V0 = 'ontology_v0'
ONTOLOGY_V1 = 'ontology_v1'
ACTIVE_ONTOLOGY_VERSION = ONTOLOGY_V1
TUNING_SAMPLE_IDS = ['MT01', 'MT03', 'MT04', 'MT07', 'MT08', 'MT09', 'MT14', 'MT15', 'MT16', 'MT17', 'MT19', 'MT20', 'MT23']
HELD_OUT_SAMPLE_IDS = ['MT02', 'MT05', 'MT06', 'MT10', 'MT11', 'MT12', 'MT13', 'MT18', 'MT21', 'MT22', 'MT24', 'MT25']


class OntologyAttributeSpec(BaseModel):
    name: str
    allowed_values: list[str]
    comparison_rule: str


class OntologyCategorySpec(BaseModel):
    name: str
    path: str
    attributes: list[OntologyAttributeSpec]


class ProductClassification(BaseModel):
    category: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    evidence: str = ''


class OntologyComparison(BaseModel):
    category: str | None = None
    status: str = 'unknown'  # compatible, incompatible, alternative, unknown
    reasons: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    unknowns: list[str] = Field(default_factory=list)
    competitor_attributes: dict[str, Any] = Field(default_factory=dict)
    candidate_attributes: dict[str, Any] = Field(default_factory=dict)


ONTOLOGY_CATEGORIES: dict[str, OntologyCategorySpec] = {
    'whiteboard': OntologyCategorySpec(
        name='whiteboard',
        path='office_supplies/whiteboard',
        attributes=[
            OntologyAttributeSpec(name='surface_material', allowed_values=['porcelain', 'acrylic', 'lacquered', 'aluminium', 'glass'], comparison_rule='alternative_reviewable'),
            OntologyAttributeSpec(name='form', allowed_values=['wall', 'mobile', 'film', 'frameless'], comparison_rule='exact_required'),
            OntologyAttributeSpec(name='width_mm', allowed_values=['numeric'], comparison_rule='dimension_near'),
            OntologyAttributeSpec(name='height_mm', allowed_values=['numeric'], comparison_rule='dimension_near'),
            OntologyAttributeSpec(name='magnetic', allowed_values=['yes', 'no'], comparison_rule='exact_required'),
        ],
    ),
    'memo_cube': OntologyCategorySpec(
        name='memo_cube',
        path='office_supplies/memo_cube',
        attributes=[
            OntologyAttributeSpec(name='form', allowed_values=['refill', 'complete', 'holder'], comparison_rule='exact_required'),
            OntologyAttributeSpec(name='size_class', allowed_values=['small', 'half', 'full'], comparison_rule='exact_required'),
            OntologyAttributeSpec(name='width_mm', allowed_values=['numeric'], comparison_rule='dimension_near'),
            OntologyAttributeSpec(name='height_mm', allowed_values=['numeric'], comparison_rule='dimension_near'),
            OntologyAttributeSpec(name='colour_scheme', allowed_values=['white', 'pastel', 'bright_assorted', 'assorted_unspecified'], comparison_rule='set_exact'),
        ],
    ),
    'packaging_tape': OntologyCategorySpec(
        name='packaging_tape',
        path='office_supplies/packaging_tape',
        attributes=[
            OntologyAttributeSpec(name='colour', allowed_values=['clear', 'tan'], comparison_rule='exact_required'),
            OntologyAttributeSpec(name='width_mm', allowed_values=['numeric'], comparison_rule='exact_required'),
            OntologyAttributeSpec(name='length_m', allowed_values=['numeric'], comparison_rule='exact_required'),
            OntologyAttributeSpec(name='pack_count', allowed_values=['integer'], comparison_rule='note_only'),
            OntologyAttributeSpec(name='format', allowed_values=['plain_roll', 'on_dispenser'], comparison_rule='exact_required'),
        ],
    ),
    'coloured_cardstock': OntologyCategorySpec(
        name='coloured_cardstock',
        path='office_supplies/coloured_cardstock',
        attributes=[
            OntologyAttributeSpec(name='paper_size', allowed_values=['A1', 'A2', 'A3', 'A4', 'A5'], comparison_rule='exact_required'),
            OntologyAttributeSpec(name='gsm', allowed_values=['integer'], comparison_rule='exact_required'),
            OntologyAttributeSpec(name='pack_count', allowed_values=['integer'], comparison_rule='note_only'),
            OntologyAttributeSpec(name='colour_scheme', allowed_values=['white', 'pastel', 'bright_assorted', 'assorted_unspecified', 'named_colour'], comparison_rule='set_exact'),
        ],
    ),
    'wall_planner': OntologyCategorySpec(
        name='wall_planner',
        path='office_supplies/planners/wall_planner',
        attributes=[
            OntologyAttributeSpec(name='planner_type', allowed_values=['year', 'weekly', 'monthly', 'daily'], comparison_rule='exact_required'),
            OntologyAttributeSpec(name='year', allowed_values=['integer'], comparison_rule='exact_required'),
            OntologyAttributeSpec(name='width_mm', allowed_values=['numeric'], comparison_rule='dimension_near_2pct'),
            OntologyAttributeSpec(name='height_mm', allowed_values=['numeric'], comparison_rule='dimension_near_2pct'),
            OntologyAttributeSpec(name='lamination', allowed_values=['laminated', 'unlaminated'], comparison_rule='exact_if_known'),
            OntologyAttributeSpec(name='sidedness', allowed_values=['double_sided', 'single_sided'], comparison_rule='exact_if_known'),
            OntologyAttributeSpec(name='design_variant', allowed_values=['plain', 'flowers', 'leaves', 'other_print'], comparison_rule='reviewable_if_known'),
        ],
    ),
}

ONTOLOGY_V0_CATEGORY_NAMES = {'whiteboard', 'memo_cube', 'packaging_tape', 'coloured_cardstock'}

CATEGORY_BY_CORE_TYPE = {
    'whiteboard': 'whiteboard',
    'memo cube': 'memo_cube',
    'packaging tape': 'packaging_tape',
    'coloured card': 'coloured_cardstock',
}


def ontology_category_for_name(name: str | None) -> str | None:
    core = core_product_type(name)
    if core == 'year planner':
        text = _text(name)
        if re.search(r'\b(?:weekly|monthly|daily)\b', text):
            return None
        if re.search(r'\b(?:wall|year)\s+planner\b', text) or re.search(r'\b20\d{2}\b', text):
            return 'wall_planner'
        return None
    return CATEGORY_BY_CORE_TYPE.get(core or '')


def _text(name: str | None) -> str:
    return re.sub(r'\s+', ' ', (name or '').lower()).strip()


def dimension_pair_mm(name: str | None) -> tuple[float, float] | None:
    text = _text(name)
    match = re.search(r'\b(\d+(?:\.\d+)?)\s*(?:mm)?\s*x\s*(\d+(?:\.\d+)?)\s*mm\b', text, re.I)
    if not match and ('whiteboard' in text or 'white board' in text):
        # Catalogue slugs sometimes omit units on board dimensions; large pairs are mm.
        match = re.search(r'\b(\d{3,4})\s*x\s*(\d{3,4})\b', text, re.I)
    if not match:
        return None
    sides = sorted([float(match.group(1)), float(match.group(2))])
    return sides[0], sides[1]


def dimensions_close(left: tuple[float, float] | None, right: tuple[float, float] | None, tolerance: float = 0.05) -> bool | None:
    if left is None or right is None:
        return None
    ratios = [abs(a - b) / max(a, b) for a, b in zip(left, right)]
    return max(ratios) <= tolerance


def pack_count_value(name: str | None) -> int | None:
    text = _text(name)
    match = re.search(r'\b(?:carton|box|pack|pkt)\s+of\s+(\d+)\b', text)
    if not match:
        match = re.search(r'\b(\d+)\s?(?:pack|pcs|pieces)\b', text)
    return int(match.group(1)) if match else None


def colour_scheme(name: str | None) -> str | None:
    text = _text(name)
    if re.search(r'\bpastels?\b', text):
        return 'pastel'
    if re.search(r'\bbrights?\b|\bvivid\b', text):
        return 'bright_assorted'
    if re.search(r'\b(?:multi\s*colou?red|multicolou?red|assorted\s*colou?rs?|assortment)\b', text):
        return 'assorted_unspecified'
    if re.search(r'\bwhite\b', text):
        return 'white'
    named = re.search(r'\b(black|blue|red|green|yellow|grey|gray|gold|pink|purple|orange)\b', text)
    if named:
        return named.group(1)
    return None


def surface_material(name: str | None) -> str | None:
    text = _text(name)
    if 'porcelain' in text:
        return 'porcelain'
    if 'acrylic' in text:
        return 'acrylic'
    if 'glass' in text:
        return 'glass'
    if 'lacquered' in text:
        return 'lacquered'
    # In whiteboard names, bare "aluminium" is frequently frame construction rather
    # than the writing surface. Assign it only when the surface is explicit.
    if re.search(r'\baluminium\s+(?:surface|writing\s+surface)\b|\baluminium-surface\b', text):
        return 'aluminium'
    return None


def _base_attributes(name: str | None) -> ProductClassification:
    category = ontology_category_for_name(name)
    if category is None:
        return ProductClassification()
    text = _text(name)
    attrs: dict[str, Any] = {}
    pair = dimension_pair_mm(name)
    if pair:
        attrs['width_mm'], attrs['height_mm'] = pair[0], pair[1]

    if category == 'whiteboard':
        material = surface_material(name)
        if material:
            attrs['surface_material'] = material
        if re.search(r'\bmobile\b|\bpivoting\b', text):
            attrs['form'] = 'mobile'
        elif re.search(r'\bfilm\b|\broll\b|dry\s+erase\s+surface', text):
            attrs['form'] = 'film'
        elif 'frameless' in text:
            attrs['form'] = 'frameless'
        else:
            attrs['form'] = 'wall'
        if 'magnetic' in text:
            attrs['magnetic'] = 'yes'
        elif material in {'porcelain', 'lacquered'}:
            # Porcelain/enamelled and lacquered-steel writing surfaces are magnetic
            # unless a listing explicitly says otherwise.
            attrs['magnetic'] = 'yes'

    elif category == 'memo_cube':
        if 'refill' in text:
            attrs['form'] = 'refill'
        elif 'complete' in text or 'holder' in text:
            # A complete cube includes the holder; the two retail phrasings are equivalent.
            attrs['form'] = 'complete'
        size = re.search(r'\b(small|half|full)(?:\s+size)?\b', text)
        if size:
            attrs['size_class'] = size.group(1)
        colour = colour_scheme(name)
        if colour:
            attrs['colour_scheme'] = colour

    elif category == 'packaging_tape':
        if 'clear' in text:
            attrs['colour'] = 'clear'
        elif 'tan' in text or 'brown' in text:
            attrs['colour'] = 'tan'
        tape_match = re.search(r'\b(\d+(?:\.\d+)?)\s*mm\s*x\s*(\d+(?:\.\d+)?)\s*m\b', text)
        if tape_match:
            attrs['width_mm'] = float(tape_match.group(1))
            attrs['length_m'] = float(tape_match.group(2))
        elif pair:
            # A two-millimetre pair on tape is width/length in mm in unusual listings.
            attrs['width_mm'] = pair[0]
        attrs['pack_count'] = pack_count_value(name) or 1
        attrs['format'] = 'on_dispenser' if 'dispenser' in text else 'plain_roll'

    elif category == 'coloured_cardstock':
        size = re.search(r'\ba([1-5])\b', text)
        if size:
            attrs['paper_size'] = 'A' + size.group(1)
        gsm = re.search(r'\b(\d{2,3})\s*gsm\b', text)
        if gsm:
            attrs['gsm'] = int(gsm.group(1))
        count = pack_count_value(name)
        if count:
            attrs['pack_count'] = count
        colour = colour_scheme(name)
        if colour:
            attrs['colour_scheme'] = colour

    elif category == 'wall_planner':
        if re.search(r'\bweekly\b', text):
            attrs['planner_type'] = 'weekly'
        elif re.search(r'\bmonthly\b', text):
            attrs['planner_type'] = 'monthly'
        elif re.search(r'\bdaily\b', text):
            attrs['planner_type'] = 'daily'
        elif re.search(r'\byear\b|\b20\d{2}\b', text):
            attrs['planner_type'] = 'year'
        year = re.search(r'\b(20\d{2})\b', text)
        if year:
            attrs['year'] = int(year.group(1))
        if 'unlaminated' in text:
            attrs['lamination'] = 'unlaminated'
        elif 'laminated' in text:
            attrs['lamination'] = 'laminated'
        if re.search(r'\bdouble[-\s]sided\b', text):
            attrs['sidedness'] = 'double_sided'
        elif re.search(r'\bsingle[-\s]sided\b', text):
            attrs['sidedness'] = 'single_sided'
        if 'flowers' in text:
            attrs['design_variant'] = 'flowers'
        elif 'leaves' in text:
            attrs['design_variant'] = 'leaves'
        elif re.search(r'\bplain\b', text):
            attrs['design_variant'] = 'plain'

    return ProductClassification(category=category, attributes=attrs, evidence='deterministic_name_parse')


def _memo_refill_family_key(name: str | None) -> str | None:
    text = _text(name)
    if ontology_category_for_name(name) != 'memo_cube' or 'refill' not in text:
        return None
    tokens = re.findall(r'[a-z0-9]+', text)
    brand = tokens[0] if tokens else ''
    return brand + ':memo-cube-refill'


def classify_product(name: str | None, catalog_names: list[str] | None = None) -> ProductClassification:
    result = _base_attributes(name)
    # A bare "multi coloured" memo-cube refill is normally part of the same refill
    # family as its explicitly pastel sibling. Refine it only within that family;
    # complete cubes do not inherit refill colour evidence.
    if (
        result.category == 'memo_cube'
        and result.attributes.get('form') == 'refill'
        and result.attributes.get('colour_scheme') == 'assorted_unspecified'
        and catalog_names
    ):
        family = _memo_refill_family_key(name)
        for other_name in catalog_names:
            if other_name == name or _memo_refill_family_key(other_name) != family:
                continue
            other = _base_attributes(other_name)
            if other.attributes.get('form') == 'refill' and other.attributes.get('colour_scheme') == 'pastel':
                result.attributes['colour_scheme'] = 'pastel'
                result.evidence += '; refill-family pastel inference'
                break
    return result


def compare_products(
    competitor_name: str | None,
    candidate_name: str | None,
    catalog_names: list[str] | None = None,
) -> OntologyComparison:
    comp = classify_product(competitor_name, catalog_names)
    cand = classify_product(candidate_name, catalog_names)
    if comp.category is None or cand.category is None or comp.category != cand.category:
        return OntologyComparison(status='unknown')
    result = OntologyComparison(
        category=comp.category,
        status='compatible',
        competitor_attributes=comp.attributes,
        candidate_attributes=cand.attributes,
    )

    def incompatible(reason: str) -> None:
        result.status = 'incompatible'
        result.reasons.append(reason)

    if comp.category == 'whiteboard':
        comp_material = comp.attributes.get('surface_material')
        cand_material = cand.attributes.get('surface_material')
        if comp_material and cand_material and comp_material != cand_material:
            result.status = 'alternative'
            result.reasons.append(f'surface_material differs: {comp_material} vs {cand_material}')
        for key in ('form', 'magnetic'):
            left, right = comp.attributes.get(key), cand.attributes.get(key)
            if left and right and left != right:
                incompatible(f'{key} differs: {left} vs {right}')
        close = dimensions_close(
            (comp.attributes.get('width_mm'), comp.attributes.get('height_mm')) if comp.attributes.get('width_mm') else None,
            (cand.attributes.get('width_mm'), cand.attributes.get('height_mm')) if cand.attributes.get('width_mm') else None,
        )
        if close is False:
            incompatible(
                f"dimensions differ: {comp.attributes.get('width_mm')}x{comp.attributes.get('height_mm')}mm vs "
                f"{cand.attributes.get('width_mm')}x{cand.attributes.get('height_mm')}mm"
            )
        elif close is None and comp.attributes.get('width_mm') is not None:
            result.unknowns.append('dimensions')

    elif comp.category == 'memo_cube':
        for key in ('form', 'size_class', 'colour_scheme'):
            left, right = comp.attributes.get(key), cand.attributes.get(key)
            if left and right and left != right:
                incompatible(f'{key} differs: {left} vs {right}')
            elif left and not right:
                result.unknowns.append(key)
        close = dimensions_close(
            (comp.attributes.get('width_mm'), comp.attributes.get('height_mm')) if comp.attributes.get('width_mm') else None,
            (cand.attributes.get('width_mm'), cand.attributes.get('height_mm')) if cand.attributes.get('width_mm') else None,
        )
        if close is False:
            incompatible('memo-cube dimensions differ')

    elif comp.category == 'packaging_tape':
        for key in ('colour', 'width_mm', 'length_m', 'format'):
            left, right = comp.attributes.get(key), cand.attributes.get(key)
            if left is not None and right is not None and left != right:
                incompatible(f'{key} differs: {left} vs {right}')
            elif left is not None and right is None:
                result.unknowns.append(key)
        left, right = comp.attributes.get('pack_count'), cand.attributes.get('pack_count')
        if left is not None and right is not None and left != right:
            result.notes.append(f'pack_count differs: {left} vs {right}; compare unit price')

    elif comp.category == 'wall_planner':
        for key in ('planner_type', 'year', 'lamination', 'sidedness'):
            left, right = comp.attributes.get(key), cand.attributes.get(key)
            if left is not None and right is not None and left != right:
                incompatible(f'{key} differs: {left} vs {right}')
            elif left is not None and right is None:
                result.unknowns.append(key)
        close = dimensions_close(
            (comp.attributes.get('width_mm'), comp.attributes.get('height_mm')) if comp.attributes.get('width_mm') else None,
            (cand.attributes.get('width_mm'), cand.attributes.get('height_mm')) if cand.attributes.get('width_mm') else None,
            tolerance=0.02,
        )
        if close is False:
            incompatible(
                f"wall-planner dimensions differ by more than 2%: {comp.attributes.get('width_mm')}x{comp.attributes.get('height_mm')}mm vs "
                f"{cand.attributes.get('width_mm')}x{cand.attributes.get('height_mm')}mm"
            )
        elif close is None:
            result.unknowns.append('dimensions')
        left, right = comp.attributes.get('design_variant'), cand.attributes.get('design_variant')
        if left and right and left != right:
            result.status = 'alternative'
            result.reasons.append(f'design_variant differs: {left} vs {right}')
        elif right and not left:
            result.unknowns.append('design_variant')

    elif comp.category == 'coloured_cardstock':
        for key in ('paper_size', 'gsm', 'colour_scheme'):
            left, right = comp.attributes.get(key), cand.attributes.get(key)
            if left is not None and right is not None and left != right:
                incompatible(f'{key} differs: {left} vs {right}')
            elif left is not None and right is None:
                result.unknowns.append(key)
        left, right = comp.attributes.get('pack_count'), cand.attributes.get('pack_count')
        if left is not None and right is not None and left != right:
            result.notes.append(f'pack_count differs: {left} vs {right}; compare unit price')

    if result.status == 'incompatible':
        # Incompatibility (for example wrong form or size) dominates a material alternative.
        result.reasons = list(dict.fromkeys(result.reasons))
    return result


def seed_ontology_v0(con: sqlite3.Connection) -> None:
    """Seed frozen v0 and the active additive v1 ontology.

    v0 remains queryable for reproducibility. v1 adds wall planners and is used
    for new deterministic product-category assignments.
    """
    now = utc_now()
    con.execute(
        "INSERT OR IGNORE INTO ontology_versions(version, parent_version, status, created_at, approved_by, notes) VALUES (?, NULL, 'active', ?, 'human', 'hand-seeded v0')",
        (ONTOLOGY_V0, now),
    )
    con.execute(
        "INSERT OR IGNORE INTO ontology_versions(version, parent_version, status, created_at, approved_by, notes) VALUES (?, ?, 'active', ?, 'human', 'adds wall-planner ±2% dimension rule')",
        (ONTOLOGY_V1, ONTOLOGY_V0, now),
    )
    for version, names in (
        (ONTOLOGY_V0, ONTOLOGY_V0_CATEGORY_NAMES),
        (ONTOLOGY_V1, set(ONTOLOGY_CATEGORIES)),
    ):
        version_id = int(con.execute('SELECT id FROM ontology_versions WHERE version=?', (version,)).fetchone()[0])
        for category in ONTOLOGY_CATEGORIES.values():
            if category.name not in names:
                continue
            con.execute(
                "INSERT OR IGNORE INTO ontology_categories(version_id, parent_id, name, path, status) VALUES (?, NULL, ?, ?, 'active')",
                (version_id, category.name, category.path),
            )
            category_id = int(con.execute(
                'SELECT id FROM ontology_categories WHERE version_id=? AND name=?', (version_id, category.name)
            ).fetchone()[0])
            for attribute in category.attributes:
                con.execute(
                    """
                    INSERT OR IGNORE INTO ontology_attributes(version_id, category_id, name, allowed_values_json, comparison_rule, status)
                    VALUES (?, ?, ?, ?, ?, 'active')
                    """,
                    (version_id, category_id, attribute.name, json.dumps(attribute.allowed_values), attribute.comparison_rule),
                )
    con.commit()


def refresh_product_category_assignments(con: sqlite3.Connection, rows: list[sqlite3.Row], catalog_names: list[str]) -> int:
    seed_ontology_v0(con)
    version_id = int(con.execute('SELECT id FROM ontology_versions WHERE version=?', (ACTIVE_ONTOLOGY_VERSION,)).fetchone()[0])
    category_ids = {
        row['name']: int(row['id'])
        for row in con.execute('SELECT id,name FROM ontology_categories WHERE version_id=?', (version_id,))
    }
    written = 0
    for row in rows:
        classification = classify_product(row['name'], catalog_names)
        if classification.category is None or classification.category not in category_ids:
            continue
        product_id = int(row['id'])
        con.execute(
            "DELETE FROM product_category_assignments WHERE product_id=? AND source='deterministic'",
            (product_id,),
        )
        con.execute(
            """
            INSERT INTO product_category_assignments(product_id, category_id, attributes_json, confidence, source, evidence, status, created_at)
            VALUES (?, ?, ?, ?, 'deterministic', ?, 'active', ?)
            """,
            (
                product_id,
                category_ids[classification.category],
                json.dumps(classification.attributes, sort_keys=True),
                0.85,
                classification.evidence,
                utc_now(),
            ),
        )
        written += 1
    con.commit()
    return written
