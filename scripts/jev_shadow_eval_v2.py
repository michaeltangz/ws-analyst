from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.config import load_environment
from ws_analyst.matching import material_aware_comparison, surface_material_incompatibility

API_URL = 'https://openrouter.ai/api/alpha/decisions'
MODEL = 'typesafe/jev-1.14'
AUTO_THRESHOLD = 0.82
REVIEW_THRESHOLD = 0.60


def product_code(url: str | None) -> str | None:
    match = re.search(r'/(W\d+)\.html', url or '', flags=re.I)
    return match.group(1).upper() if match else None


def first_float(text: str, patterns: list[str]) -> float | None:
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.I)
        if match:
            return float(match.group(1))
    return None


def extract_specs(name: str, ontology: dict[str, Any] | None = None, parsed_quantity: dict[str, Any] | None = None) -> dict[str, Any]:
    """Compact name/spec extraction for shadow evaluation only; production matcher is untouched."""
    text = (name or '').lower()
    attrs = dict(((ontology or {}).get('attributes') or {}))
    specs: dict[str, Any] = {}

    if 'whiteboard' in text:
        specs['type'] = 'whiteboard'
    elif 'foldback' in text:
        specs['type'] = 'foldback_clip'
    elif 'memo cube' in text:
        specs['type'] = 'memo_cube_holder' if 'holder' in text or 'complete' in text else 'memo_cube_refill'
    elif 'planner' in text:
        specs['type'] = 'planner'
    elif 'packaging tape' in text or 'packing tape' in text:
        specs['type'] = 'packaging_tape'
    elif 'paper cup' in text or 'paper cups' in text:
        specs['type'] = 'paper_cups'
    elif 'card' in text and 'gsm' in text:
        specs['type'] = 'coloured_card'
    elif attrs.get('category'):
        specs['type'] = attrs['category']

    # Dimensions in mm, normalized orientation-insensitively.
    dim_patterns = [
        r'(\d+(?:\.\d+)?)\s*(?:mm)?\s*x\s*(\d+(?:\.\d+)?)\s*mm',
        r'(\d+(?:\.\d+)?)\s*mm\s*x\s*(\d+(?:\.\d+)?)\s*mm',
    ]
    dims = None
    for pattern in dim_patterns:
        match = re.search(pattern, text)
        if match:
            dims = sorted([float(match.group(1)), float(match.group(2))], reverse=True)
            break
    if dims:
        specs['dimensions_mm'] = dims
    elif attrs.get('width_mm') and attrs.get('height_mm'):
        specs['dimensions_mm'] = sorted([float(attrs['width_mm']), float(attrs['height_mm'])], reverse=True)

    # Single millimetre size, especially clip widths.
    size_mm = attrs.get('width_mm') if specs.get('type') != 'whiteboard' else None
    if size_mm is None:
        size_mm = first_float(text, [r'\b(\d+(?:\.\d+)?)mm\b'])
    if size_mm is not None and not dims:
        specs['size_mm'] = float(size_mm)

    if attrs.get('length_m') is not None:
        specs['length_m'] = attrs.get('length_m')
    else:
        length = first_float(text, [r'x\s*(\d+(?:\.\d+)?)m\b'])
        if length is not None:
            specs['length_m'] = length

    pack = attrs.get('pack_count')
    if pack is None and parsed_quantity and parsed_quantity.get('unit') == 'item':
        pack = parsed_quantity.get('value')
    if pack is None:
        pack = first_float(text, [
            r'\b(?:pack|box|carton)\s+of\s+(\d+(?:\.\d+)?)\b',
            r'\b(\d+(?:\.\d+)?)\s+pack\b',
        ])
    if pack is not None:
        specs['pack_count'] = int(pack) if float(pack).is_integer() else pack

    materials = []
    for material in ('porcelain', 'acrylic', 'glass', 'lacquered steel', 'lacquered', 'aluminium', 'aluminum', 'metal', 'plastic'):
        if material in text:
            materials.append('lacquered steel' if material == 'lacquered' else 'aluminium' if material == 'aluminum' else material)
    if attrs.get('surface_material'):
        materials.insert(0, attrs['surface_material'])
    if materials:
        specs['material'] = list(dict.fromkeys(materials))

    colours = []
    for colour in ('black/silver', 'black', 'white', 'clear', 'tan', 'brown', 'pastel', 'multi coloured', 'multicoloured', 'assorted', 'red', 'blue', 'green'):
        if re.search(r'(?<![a-z])' + re.escape(colour) + r'(?![a-z])', text):
            colours.append('multi' if colour in {'multi coloured', 'multicoloured'} else colour)
    if attrs.get('colour'):
        colours.insert(0, attrs['colour'])
    if attrs.get('colour_scheme'):
        colours.insert(0, attrs['colour_scheme'])
    if colours:
        specs['colour'] = list(dict.fromkeys(colours))

    gsm = attrs.get('gsm') or first_float(text, [r'\b(\d+(?:\.\d+)?)\s*gsm\b'])
    if gsm is not None:
        specs['gsm'] = gsm

    volume = first_float(text, [r'\b(\d+(?:\.\d+)?)\s*ml\b'])
    if volume is not None:
        specs['volume_ml'] = volume

    year = first_float(text, [r'\b(20\d{2})\b'])
    if year is not None:
        specs['year'] = int(year)

    features = []
    for key, needles in {
        'laminated': ['laminated'],
        'double_sided': ['double sided', 'double-sided'],
        'magnetic': ['magnetic'],
        'refill': ['refill'],
        'holder_or_complete': ['holder', 'complete'],
        'double_wall': ['double wall', 'double-wall'],
        'dated': ['dated'],
    }.items():
        if any(needle in text for needle in needles):
            features.append(key)
    if attrs.get('magnetic') == 'yes' and 'magnetic' not in features:
        features.append('magnetic')
    if attrs.get('form') == 'refill' and 'refill' not in features:
        features.append('refill')
    if features:
        specs['features'] = features

    design = next((x for x in ('flowers', 'leaves') if x in text), None)
    if design:
        specs['design'] = design

    if attrs.get('size_class'):
        specs['size_class'] = attrs['size_class']
    elif 'half size' in text:
        specs['size_class'] = 'half'
    elif 'full size' in text:
        specs['size_class'] = 'full'

    return {k: v for k, v in specs.items() if v not in (None, [], {})}


def compact_product(product: dict[str, Any]) -> dict[str, Any]:
    specs = extract_specs(product.get('name') or '', product.get('ontology_attributes'), product.get('parsed_quantity'))
    out = {
        'name': product.get('name'),
        'specs': specs,
        'price_incl_gst': product.get('price_incl_gst'),
    }
    pack = specs.get('pack_count')
    if product.get('unit_price') is not None:
        out['unit_price'] = product.get('unit_price')
    elif product.get('price_incl_gst') is not None and pack:
        out['unit_price'] = round(float(product['price_incl_gst']) / float(pack), 6)
    return {k: v for k, v in out.items() if v is not None}


def compare_specs(comp: dict[str, Any], cand: dict[str, Any]) -> dict[str, Any]:
    """Compact pairwise facts supplied to the shadow judge; not production matcher logic."""
    facts: dict[str, Any] = {'same_type': comp.get('type') == cand.get('type') if comp.get('type') and cand.get('type') else None}
    conflicts = []
    unknowns = []

    cd = comp.get('dimensions_mm')
    xd = cand.get('dimensions_mm')
    if cd and xd:
        delta = max(abs(float(a) - float(b)) for a, b in zip(sorted(cd, reverse=True), sorted(xd, reverse=True)))
        facts['dimensions'] = 'equivalent' if delta <= 10 else 'conflict'
        if delta > 10:
            conflicts.append('dimensions')
    elif cd or xd:
        unknowns.append('dimensions')

    for key, label in [('size_mm', 'size'), ('length_m', 'length'), ('gsm', 'gsm'), ('volume_ml', 'volume'), ('year', 'year')]:
        cv, xv = comp.get(key), cand.get(key)
        if cv is not None and xv is not None:
            if float(cv) == float(xv):
                facts[label] = 'match'
            else:
                facts[label] = 'conflict'
                conflicts.append(label)
        elif cv is not None:
            unknowns.append(label)

    def values(key):
        a = comp.get(key) or []
        b = cand.get(key) or []
        if isinstance(a, str): a = [a]
        if isinstance(b, str): b = [b]
        return set(a), set(b)
    for key, label in [('colour', 'colour'), ('material', 'material')]:
        cv, xv = values(key)
        if cv and xv:
            if cv & xv:
                facts[label] = 'match'
            else:
                facts[label] = 'conflict'
                conflicts.append(label)
        elif cv:
            unknowns.append(label)

    cf = set(comp.get('features') or [])
    xf = set(cand.get('features') or [])
    missing_features = sorted(cf - xf)
    if missing_features:
        unknowns.extend('feature:' + x for x in missing_features)
    else:
        facts['features'] = 'match'

    if comp.get('design') and cand.get('design'):
        facts['design'] = 'match' if comp.get('design') == cand.get('design') else 'conflict'
        if facts['design'] == 'conflict':
            conflicts.append('design')
    elif cand.get('design'):
        unknowns.append('design')

    if comp.get('size_class') and cand.get('size_class'):
        facts['size_class'] = 'match' if comp.get('size_class') == cand.get('size_class') else 'conflict'
        if facts['size_class'] == 'conflict':
            conflicts.append('size_class')

    if comp.get('pack_count') and cand.get('pack_count'):
        facts['pack_count'] = 'different_but_allowed' if comp.get('pack_count') != cand.get('pack_count') else 'match'

    facts['conflicts'] = sorted(set(conflicts))
    facts['unknowns'] = sorted(set(unknowns))
    return facts


def build_request(payload: dict[str, Any], variant: str = 'policy_v1') -> dict[str, Any]:
    competitor_compact = compact_product(payload['competitor'])
    candidates = []
    for cand in payload['candidates']:
        compact = compact_product(cand)
        compact['key'] = f"c{cand['candidate_id']}"
        if variant in {'pairwise_v3', 'pairwise_unknown_v4'}:
            compact['match_facts'] = compare_specs(competitor_compact.get('specs') or {}, compact.get('specs') or {})
        candidates.append(compact)

    policy = [
        'Decide whether any candidate is the same sellable product, not merely the closest alternative.',
        'Pack-count differences are acceptable when the other required specifications match; compare unit price rather than requiring equal pack count.',
        'Colour, size/dimensions, gsm, format/features, and material must match when specified on both sides.',
        'Unspecified material is not a mismatch by itself.',
        'Dimensions are orientation-insensitive; ordinary rounding or measurement differences up to 10mm per side are equivalent.',
        'Brand differences alone are not a mismatch.',
        'Choose no_equivalent if a specified required attribute conflicts, the product type differs, or evidence does not establish the same product.',
    ]
    # Kept as variant hooks so tuning rows can compare compact-policy wording without touching production code.
    if variant == 'strict_unknown_v2':
        policy.append('If a decisive attribute is absent on one side, prefer no_equivalent over guessing equivalence.')
    elif variant in {'unknown_neutral_v2', 'pairwise_unknown_v4'}:
        policy.append('Absence of a specification or feature in a short catalogue name is not proof that it is absent; treat it as unknown rather than as a mismatch, while allowing that uncertainty to lower confidence. Do not choose no_equivalent solely because of such unknowns when type and size match.')

    criteria = {'no_equivalent': 'No candidate is equivalent under the policy.'}
    for cand in candidates:
        criteria[cand['key']] = f"{cand['key']} is equivalent under the policy."

    return {
        'model': MODEL,
        'state': {
            'equivalence_policy': policy,
            'competitor_product': competitor_compact,
            'candidates': candidates,
        },
        'questions': {
            'best_match': {
                'type': 'choice',
                'instructions': 'Choose exactly one option using only the equivalence_policy and structured state.',
                'criteria': criteria,
            }
        },
    }


def call_jev(request: dict[str, Any], api_key: str, timeout: int = 90) -> dict[str, Any]:
    req = urllib.request.Request(
        API_URL,
        data=json.dumps(request, separators=(',', ':')).encode(),
        headers={'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json'},
        method='POST',
    )
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode())


def load_truth() -> list[dict[str, str]]:
    with open('data/manual/matcher_truth_labelling_sample.csv', newline='', encoding='utf-8') as handle:
        return list(csv.DictReader(handle))


def selected_ids(group: str) -> list[str]:
    split = json.loads(Path('config/ontology_eval_split.json').read_text())
    if group == 'all':
        return split['tuning'] + split['held_out']
    return split[group]


def evaluate(pass_dir: Path, group: str, run_label: str, delay: float, variant: str) -> dict[str, Any]:
    env = load_environment()
    api_key = env.get('OPENROUTER_API_KEY') or os.environ.get('OPENROUTER_API_KEY')
    if not api_key:
        raise RuntimeError('OPENROUTER_API_KEY missing')
    wanted = set(selected_ids(group))
    rows = []
    total_cost = total_input = total_output = 0
    for index, truth in enumerate(load_truth(), 1):
        if truth['sample_id'] not in wanted:
            continue
        base = {
            'sample_id': truth['sample_id'],
            'competitor_product': truth['competitor_product'],
            'truth_class': truth['label_truth_class'],
            'truth_url': truth['label_correct_ws_url'],
        }
        input_path = pass_dir / 'agent_runs' / 'run_41' / 'matcher' / f'product_{index}_attempt_1.input.json'
        if not input_path.exists():
            rows.append({**base, 'jev_status': 'not_judged_deterministic_prefilter'})
            continue
        payload = json.loads(input_path.read_text())
        request = build_request(payload, variant)
        try:
            response = call_jev(request, api_key)
        except Exception as exc:
            rows.append({**base, 'jev_status': 'error', 'error': f'{type(exc).__name__}: {exc}'})
            continue
        answer = response['answers']['best_match']
        choice = answer.get('choice')
        selected = next((x for x in payload['candidates'] if f"c{x['candidate_id']}" == choice), None)
        probability = float((answer.get('probabilities') or {}).get(choice, 0.0) or 0.0)
        usage = response.get('usage') or {}
        total_cost += float(usage.get('cost') or 0)
        total_input += int(usage.get('input_tokens') or 0)
        total_output += int(usage.get('output_tokens') or 0)
        rows.append({
            **base,
            'jev_status': 'ok',
            'choice': choice,
            'selected_name': selected and selected.get('name'),
            'selected_url': selected and selected.get('url'),
            'selected_product_code': selected and product_code(selected.get('url')),
            'selected_probability': probability,
            'confidence': answer.get('confidence'),
            'probabilities': answer.get('probabilities'),
            'material_mismatch': bool(selected and surface_material_incompatibility(payload['competitor']['name'], selected.get('name'))),
            'ontology_status_selected': selected and material_aware_comparison(payload['competitor']['name'], selected.get('name'), []).status,
            'usage': usage,
            'response_id': response.get('id'),
        })
        if delay:
            time.sleep(delay)
    return {
        'model': MODEL,
        'run_label': run_label,
        'variant': variant,
        'evaluation_group': group,
        'source_inputs': str(pass_dir),
        'rows': rows,
        'usage': {'cost': total_cost, 'input_tokens': total_input, 'output_tokens': total_output},
        'note': 'Optimized compact shadow classification only. No production matcher, retrieval, prompts, or thresholds changed.',
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--group', choices=['tuning', 'held_out', 'all'], required=True)
    parser.add_argument('--run-label', required=True)
    parser.add_argument('--pass-dir', type=Path, default=Path('data/m5_replay/pass1'))
    parser.add_argument('--delay', type=float, default=0.05)
    parser.add_argument('--variant', default='policy_v1')
    args = parser.parse_args()
    result = evaluate(args.pass_dir, args.group, args.run_label, args.delay, args.variant)
    out = Path('data/evals') / f'jev_opt_{args.group}_{args.run_label}_20261205.json'
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'artifact': str(out), 'usage': result['usage'], 'ok': sum(1 for x in result['rows'] if x['jev_status'] == 'ok')}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
