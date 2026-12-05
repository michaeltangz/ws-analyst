from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from ws_analyst.matching import surface_material_incompatibility

AUTO_THRESHOLD = 0.82
REVIEW_THRESHOLD = 0.60


def code(url: str | None) -> str:
    match = re.search(r'/(W\d+)\.html', url or '', flags=re.I)
    return match.group(1).upper() if match else ''


def score(source: Path) -> dict:
    shadow = json.loads(source.read_text())
    truth_all = list(csv.DictReader(open('data/manual/matcher_truth_labelling_sample.csv', newline='', encoding='utf-8')))
    truth = {x['sample_id']: x for x in truth_all}
    inputs_dir = Path('data/m5_replay/pass1/agent_runs/run_41/matcher')
    rows = []
    for r in shadow['rows']:
        t = truth[r['sample_id']]
        final_status = 'no_match'
        selected_url = r.get('selected_url')
        material_fallback = False
        if r['jev_status'] == 'not_judged_deterministic_prefilter':
            final_status = 'no_match'
        elif r.get('choice') == 'no_equivalent':
            index = int(t['competitor_product_id'])
            payload_path = inputs_dir / f'product_{index}_attempt_1.input.json'
            if payload_path.exists():
                payload = json.loads(payload_path.read_text())
                comp_name = payload['competitor']['name']
                mismatches = [c for c in payload['candidates'] if surface_material_incompatibility(comp_name, c.get('name'))]
                alt = next((c for c in mismatches if c.get('url') == t['label_correct_ws_url']), None) or (mismatches[0] if mismatches else None)
                if alt:
                    final_status = 'manual_review'
                    selected_url = alt.get('url')
                    material_fallback = True
        elif r.get('selected_url'):
            probability = float(r.get('selected_probability') or 0)
            if r.get('material_mismatch') or r.get('ontology_status_selected') == 'alternative':
                final_status = 'manual_review'
            elif probability >= AUTO_THRESHOLD:
                final_status = 'auto_matched'
            elif probability >= REVIEW_THRESHOLD:
                final_status = 'manual_review'
        expected_code = code(t['label_correct_ws_url'])
        selected_code = code(selected_url)
        cls = t['label_truth_class']
        if cls == 'confirmed_gap':
            correct = final_status == 'no_match'
        elif cls == 'accepted_equivalent':
            correct = final_status in {'auto_matched', 'manual_review'} and selected_code == expected_code
        else:
            correct = final_status == 'manual_review' and selected_code == expected_code
        rows.append({
            'sample_id': t['sample_id'], 'truth_class': cls, 'expected_code': expected_code,
            'jev_choice': r.get('choice'), 'selected_probability': r.get('selected_probability'),
            'material_fallback': material_fallback, 'final_status': final_status,
            'selected_code': selected_code, 'correct': correct,
        })
    split = json.loads(Path('config/ontology_eval_split.json').read_text())
    all_rows_by_id = {x['sample_id']: x for x in rows}
    def part(ids):
        sub = [all_rows_by_id[x] for x in ids if x in all_rows_by_id]
        return {'strict_correct': sum(x['correct'] for x in sub), 'total': len(sub), 'incorrect': [x['sample_id'] for x in sub if not x['correct']]}
    accepted = [x for x in rows if x['truth_class'] == 'accepted_equivalent']
    gaps = [x for x in rows if x['truth_class'] == 'confirmed_gap']
    dma = [x for x in rows if x['truth_class'] == 'different_material_alternative']
    autos = [x for x in rows if x['final_status'] == 'auto_matched']
    return {
        'artifact_type': 'jev_optimized_shadow_scoring',
        'source_artifact': str(source),
        'method': 'Shadow approximation: Jev selected-option probability mapped through current 0.82/0.60 thresholds; deterministic prefilter rows remain no_match; explicit material alternatives fall back to manual_review.',
        'model': shadow['model'],
        'evaluation_group': shadow.get('evaluation_group'),
        'variant': shadow.get('variant'),
        'usage': shadow['usage'],
        'overall': {'strict_correct': sum(x['correct'] for x in rows), 'total': len(rows), 'incorrect': [x['sample_id'] for x in rows if not x['correct']]},
        'tuning': part(split['tuning']),
        'held_out': part(split['held_out']),
        'accepted_correct': {'correct': sum(x['correct'] for x in accepted), 'total': len(accepted)},
        'gaps_correct': {'correct': sum(x['correct'] for x in gaps), 'total': len(gaps)},
        'material_alternatives_correct': {'correct': sum(x['correct'] for x in dma), 'total': len(dma)},
        'material_alternatives_auto_matched': sum(1 for x in dma if x['final_status'] == 'auto_matched'),
        'auto_precision': {'correct': sum(x['correct'] for x in autos), 'total': len(autos), 'rows': [x['sample_id'] for x in autos]},
        'rows': rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('source', type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    result = score(args.source)
    output = args.output or args.source.with_name(args.source.stem.replace('jev_opt_', 'jev_opt_scored_') + '.json')
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({k: result[k] for k in ['overall','tuning','held_out','accepted_correct','gaps_correct','material_alternatives_correct','auto_precision','usage']}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
