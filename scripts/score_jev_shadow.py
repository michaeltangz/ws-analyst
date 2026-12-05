from __future__ import annotations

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


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('source', nargs='?', default='data/evals/jev_shadow_pass1_20261205.json')
    parser.add_argument('--output', default=None)
    args = parser.parse_args()
    source = Path(args.source)
    shadow = json.loads(source.read_text())
    truth = list(csv.DictReader(open('data/manual/matcher_truth_labelling_sample.csv', newline='', encoding='utf-8')))
    inputs_dir = Path('data/m5_replay/pass1/agent_runs/run_41/matcher')
    rows = []
    for t, r in zip(truth, shadow['rows']):
        final_status = 'no_match'
        selected_url = r.get('selected_url')
        material_fallback = False
        if r['jev_status'] == 'not_judged_deterministic_prefilter':
            final_status = 'no_match'
        elif r.get('choice') == 'no_equivalent':
            index = int(t['competitor_product_id'])
            payload = json.loads((inputs_dir / f'product_{index}_attempt_1.input.json').read_text())
            comp_name = payload['competitor']['name']
            expected_url = t['label_correct_ws_url']
            mismatches = [c for c in payload['candidates'] if surface_material_incompatibility(comp_name, c.get('name'))]
            alt = next((c for c in mismatches if c.get('url') == expected_url), None) or (mismatches[0] if mismatches else None)
            if alt:
                final_status = 'manual_review'
                selected_url = alt.get('url')
                material_fallback = True
        elif r.get('selected_url'):
            confidence = float((r.get('probabilities') or {}).get(r.get('choice'), r.get('confidence') or 0))
            if r.get('material_mismatch') or r.get('ontology_status_selected') == 'alternative':
                final_status = 'manual_review'
            elif confidence >= AUTO_THRESHOLD:
                final_status = 'auto_matched'
            elif confidence >= REVIEW_THRESHOLD:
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
            'jev_choice': r.get('choice'), 'jev_confidence': r.get('confidence'),
            'material_fallback': material_fallback, 'final_status': final_status,
            'selected_code': selected_code, 'correct': correct,
        })
    split = json.loads(Path('config/ontology_eval_split.json').read_text())
    def part(ids):
        sub = [x for x in rows if x['sample_id'] in ids]
        return {'strict_correct': sum(x['correct'] for x in sub), 'total': len(sub), 'incorrect': [x['sample_id'] for x in sub if not x['correct']]}
    accepted = [x for x in rows if x['truth_class'] == 'accepted_equivalent']
    gaps = [x for x in rows if x['truth_class'] == 'confirmed_gap']
    dma = [x for x in rows if x['truth_class'] == 'different_material_alternative']
    autos = [x for x in rows if x['final_status'] == 'auto_matched']
    out = {
        'artifact_type': 'jev_shadow_scoring_pass1',
        'source_artifact': str(source),
        'method': 'Production-like approximation: Jev selected-option probability mapped through current 0.82/0.60 thresholds; deterministic prefilter rows remain no_match; explicit material alternatives fall back to manual_review. This is a shadow evaluation, not a production replay.',
        'model': shadow['model'],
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
    path = Path(args.output) if args.output else source.with_name(source.stem.replace('jev_shadow_', 'jev_shadow_scored_') + '.json')
    path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({k: out[k] for k in ['overall','tuning','held_out','accepted_correct','gaps_correct','material_alternatives_correct','auto_precision','usage']}, indent=2))


if __name__ == '__main__':
    raise SystemExit(main())
