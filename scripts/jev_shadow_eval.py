from __future__ import annotations

import argparse
import csv
import json
import os
import re
import time
import urllib.request
from pathlib import Path
from typing import Any

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.config import load_environment
from ws_analyst.matching import material_aware_comparison, surface_material_incompatibility

API_URL = 'https://openrouter.ai/api/alpha/decisions'
MODEL = 'typesafe/jev-1.14'


def product_code(url: str | None) -> str | None:
    match = re.search(r'/(W\d+)\.html', url or '', flags=re.I)
    return match.group(1).upper() if match else None


def compact_candidate(candidate: dict[str, Any], include_snippet: bool = True) -> dict[str, Any]:
    return {
        'candidate_key': f"c{candidate['candidate_id']}",
        'name': candidate.get('name'),
        'price_incl_gst': candidate.get('price_incl_gst'),
        'url': candidate.get('url'),
        'product_code': product_code(candidate.get('url')),
        'ontology_attributes': candidate.get('ontology_attributes'),
        'snippet_evidence': (candidate.get('snippet_evidence') or '')[:700] if include_snippet else None,
    }


def build_request(payload: dict[str, Any], include_snippet: bool = True) -> dict[str, Any]:
    candidates = [compact_candidate(x, include_snippet) for x in payload['candidates']]
    criteria = {
        'no_equivalent': 'No candidate is the same sellable product. Choose this when every candidate differs in product type, size/dimensions, surface material, colour variant, form, or another important specification.'
    }
    for cand in candidates:
        attrs = ((cand.get('ontology_attributes') or {}).get('attributes') or {})
        criteria[cand['candidate_key']] = (
            f"Choose only if this candidate is the same sellable product as the OfficeMax product. "
            f"Candidate name: {cand['name']}. Parsed attributes: {json.dumps(attrs, sort_keys=True)}. "
            "Minor pack-count differences may be acceptable when size, colour, material, format and product type match; material, dimension, colour-variant and format differences are not acceptable."
        )
    return {
        'model': MODEL,
        'state': {
            'task': 'Decide whether any Warehouse Stationery candidate is the same sellable product as the OfficeMax product.',
            'competitor_product': payload['competitor'],
            'candidates': candidates,
            'decision_policy': [
                'Compare product type, dimensions/size, surface material, colour variant, form, and pack quantity.',
                'Do not treat porcelain, acrylic, glass, aluminium, or lacquered-steel whiteboards as interchangeable when both materials are explicit.',
                'Do not choose a candidate merely because it is the closest alternative.',
                'Choose no_equivalent when evidence is insufficient or all candidates are alternatives.',
            ],
        },
        'questions': {
            'best_match': {
                'type': 'choice',
                'instructions': 'Which option is the same sellable product as the OfficeMax product?',
                'criteria': criteria,
            }
        },
    }


def call_jev(request: dict[str, Any], api_key: str, timeout: int = 90) -> dict[str, Any]:
    req = urllib.request.Request(
        API_URL,
        data=json.dumps(request).encode(),
        headers={'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json'},
        method='POST',
    )
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode())


def truth_rows() -> list[dict[str, str]]:
    with open('data/manual/matcher_truth_labelling_sample.csv', newline='', encoding='utf-8') as handle:
        return list(csv.DictReader(handle))


def evaluate(pass_dir: Path, pass_number: int, delay: float, include_snippet: bool = True) -> dict[str, Any]:
    env = load_environment()
    api_key = env.get('OPENROUTER_API_KEY') or os.environ.get('OPENROUTER_API_KEY')
    if not api_key:
        raise RuntimeError('OPENROUTER_API_KEY missing')
    truth = truth_rows()
    rows = []
    total_cost = total_input = total_output = 0
    for index, truth_row in enumerate(truth, 1):
        input_path = pass_dir / 'agent_runs' / 'run_41' / 'matcher' / f'product_{index}_attempt_1.input.json'
        base = {'sample_id': truth_row['sample_id'], 'competitor_product': truth_row['competitor_product'], 'truth_class': truth_row['label_truth_class'], 'truth_url': truth_row['label_correct_ws_url']}
        if not input_path.exists():
            rows.append({**base, 'jev_status': 'not_judged_deterministic_prefilter'})
            continue
        payload = json.loads(input_path.read_text())
        request = build_request(payload, include_snippet)
        try:
            response = call_jev(request, api_key)
        except Exception as exc:
            rows.append({**base, 'jev_status': 'error', 'error': f'{type(exc).__name__}: {exc}'})
            continue
        answer = response['answers']['best_match']
        selected_key = answer.get('choice')
        selected = next((x for x in payload['candidates'] if f"c{x['candidate_id']}" == selected_key), None)
        confidence = float(answer.get('confidence') if answer.get('confidence') is not None else (answer.get('probabilities') or {}).get(selected_key, 0.0))
        usage = response.get('usage') or {}
        total_cost += float(usage.get('cost') or 0)
        total_input += int(usage.get('input_tokens') or 0)
        total_output += int(usage.get('output_tokens') or 0)
        material_mismatch = bool(selected and surface_material_incompatibility(payload['competitor']['name'], selected.get('name')))
        ontology_status = None
        if selected:
            ontology_status = material_aware_comparison(payload['competitor']['name'], selected.get('name'), []).status
        rows.append({
            **base,
            'jev_status': 'ok',
            'choice': selected_key,
            'selected_name': selected and selected.get('name'),
            'selected_url': selected and selected.get('url'),
            'selected_product_code': selected and product_code(selected.get('url')),
            'confidence': confidence,
            'probabilities': answer.get('probabilities'),
            'material_mismatch': material_mismatch,
            'ontology_status_selected': ontology_status,
            'usage': usage,
            'response_id': response.get('id'),
        })
        if delay:
            time.sleep(delay)
    return {
        'model': MODEL,
        'pass_number': pass_number,
        'source_inputs': str(pass_dir),
        'rows': rows,
        'usage': {'cost': total_cost, 'input_tokens': total_input, 'output_tokens': total_output},
        'include_snippet_evidence': include_snippet,
        'note': 'Shadow classification only. Deterministic prefiltered rows are marked not_judged; no production matcher or retrieval changed.',
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--pass-number', type=int, required=True)
    parser.add_argument('--pass-dir', type=Path, default=Path('data/m5_replay/pass1'))
    parser.add_argument('--delay', type=float, default=0.1)
    parser.add_argument('--no-snippet', action='store_true')
    args = parser.parse_args()
    result = evaluate(args.pass_dir, args.pass_number, args.delay, include_snippet=not args.no_snippet)
    out = Path('data/evals') / f'jev_shadow_pass{args.pass_number}_{'nosnippet_' if args.no_snippet else ''}20261205.json'
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'artifact': str(out), 'usage': result['usage'], 'ok': sum(1 for x in result['rows'] if x['jev_status'] == 'ok')}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
