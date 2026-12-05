from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from ws_analyst.config import load_environment
from ws_analyst.matching import material_aware_comparison, surface_material_incompatibility
from jev_shadow_eval_v2 import build_request, call_jev, load_truth, product_code

PASS4_INPUTS = Path('data/m5_replay/pass4/agent_runs/run_42/matcher')


def complete(source: Path, delay: float) -> dict:
    shadow = json.loads(source.read_text())
    env = load_environment()
    api_key = env.get('OPENROUTER_API_KEY') or os.environ.get('OPENROUTER_API_KEY')
    if not api_key:
        raise RuntimeError('OPENROUTER_API_KEY missing')
    truth_by_id = {x['sample_id']: x for x in load_truth()}
    added = []
    extra_cost = extra_input = extra_output = 0
    for row in shadow['rows']:
        if row.get('jev_status') != 'not_judged_deterministic_prefilter':
            continue
        truth = truth_by_id[row['sample_id']]
        index = int(truth['competitor_product_id'])
        input_path = PASS4_INPUTS / f'product_{index}_attempt_1.input.json'
        if not input_path.exists():
            row['coverage_note'] = 'no pass4 judge input; deterministic no_match retained'
            continue
        payload = json.loads(input_path.read_text())
        response = call_jev(build_request(payload, shadow['variant']), api_key)
        answer = response['answers']['best_match']
        choice = answer.get('choice')
        selected = next((x for x in payload['candidates'] if f"c{x['candidate_id']}" == choice), None)
        usage = response.get('usage') or {}
        extra_cost += float(usage.get('cost') or 0)
        extra_input += int(usage.get('input_tokens') or 0)
        extra_output += int(usage.get('output_tokens') or 0)
        row.update({
            'jev_status': 'ok',
            'choice': choice,
            'selected_name': selected and selected.get('name'),
            'selected_url': selected and selected.get('url'),
            'selected_product_code': selected and product_code(selected.get('url')),
            'selected_probability': float((answer.get('probabilities') or {}).get(choice, 0.0) or 0.0),
            'confidence': answer.get('confidence'),
            'probabilities': answer.get('probabilities'),
            'material_mismatch': bool(selected and surface_material_incompatibility(payload['competitor']['name'], selected.get('name'))),
            'ontology_status_selected': selected and material_aware_comparison(payload['competitor']['name'], selected.get('name'), []).status,
            'usage': usage,
            'response_id': response.get('id'),
            'coverage_note': 'judged from pass4 input to complete coverage; no variant retuning',
        })
        added.append(row['sample_id'])
        if delay:
            time.sleep(delay)
    shadow['usage']['cost'] += extra_cost
    shadow['usage']['input_tokens'] += extra_input
    shadow['usage']['output_tokens'] += extra_output
    shadow['coverage_completion'] = {
        'added_rows': added,
        'input_source': str(PASS4_INPUTS),
        'extra_usage': {'cost': extra_cost, 'input_tokens': extra_input, 'output_tokens': extra_output},
        'note': 'Coverage correction only. The already-selected pairwise_unknown_v4 variant was not retuned.',
    }
    return shadow


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('source', type=Path)
    parser.add_argument('--delay', type=float, default=0.03)
    args = parser.parse_args()
    result = complete(args.source, args.delay)
    out = args.source.with_name(args.source.stem + '_coverage_completed.json')
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'artifact': str(out), 'added': result['coverage_completion']['added_rows'], 'usage': result['usage']}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
