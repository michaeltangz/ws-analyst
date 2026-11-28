#!/usr/bin/env python3
"""Re-judge saved run 21 matcher inputs live and report status stability."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from ws_analyst.agent_contracts import MatcherInput
from ws_analyst.agent_runtime import run_structured_agent
from ws_analyst.config import DATA_DIR, DB_PATH, load_config, load_environment
from ws_analyst.db import connect, create_run, finish_run
from ws_analyst.llm_judge import JudgeResult, accessory_guardrail_reason, judge_prompt, validate_judge_result
from ws_analyst.matching import search_price_ambiguous

SOURCE_RUN_ID = 21
BASELINE_RUN_ID = 18
PASSES = 3


def selected_product(con: sqlite3.Connection, candidate_id: int) -> sqlite3.Row | None:
    return con.execute('SELECT * FROM products WHERE id=?', (candidate_id,)).fetchone()


def derived_status(result: JudgeResult, selected: sqlite3.Row | None, standard_features: list[str], auto_threshold: float, review_threshold: float) -> tuple[str, float, str | None]:
    if result.best_candidate_id is None:
        return 'no_match', 0.0, None
    confidence = float(result.confidence)
    guardrail = accessory_guardrail_reason(result, standard_features)
    if guardrail and confidence > 0.79:
        confidence = 0.79
    if confidence >= auto_threshold:
        status = 'auto_matched'
    elif confidence >= review_threshold:
        status = 'manual_review'
    else:
        status = 'no_match'
    if selected is not None and selected['source'] == 'search' and (selected['price'] is None or search_price_ambiguous(selected)):
        if status == 'auto_matched':
            status = 'manual_review'
    return status, confidence, guardrail


def main(passes: int = PASSES, source_run_id: int = SOURCE_RUN_ID, baseline_run_id: int = BASELINE_RUN_ID) -> None:
    config = load_config()
    env = load_environment()
    con = connect(DB_PATH)
    con.row_factory = sqlite3.Row
    input_paths = sorted((DATA_DIR / 'agent_runs' / f'run_{source_run_id}' / 'matcher').glob('product_*_attempt_1.input.json'), key=lambda p: int(p.name.split('_')[1]))
    if len(input_paths) != 15:
        raise RuntimeError(f'expected 15 saved matcher inputs, found {len(input_paths)}')
    judge_cfg = config.get('llm_judge', {})
    match_cfg = config.get('matching', {})
    standard_features = judge_cfg.get('standard_included_features') or []
    auto_threshold = float(match_cfg.get('auto_threshold', 0.82))
    review_threshold = float(match_cfg.get('review_threshold', 0.60))
    baseline = {
        int(row['competitor_product_id']): dict(row)
        for row in con.execute(
            '''SELECT pm.*, cp.name AS competitor_name
               FROM product_matches pm JOIN products cp ON cp.id=pm.competitor_product_id
               WHERE pm.run_id=? AND pm.method='name' AND cp.retailer_id=2''',
            (baseline_run_id,),
        )
    }
    all_results: dict[int, list[dict]] = {}
    diagnostic_run_ids: list[int] = []
    totals = Counter()
    for pass_no in range(1, passes + 1):
        diagnostic_run_id = create_run(con, f'judge stability diagnostic pass {pass_no} from saved run {source_run_id}')
        diagnostic_run_ids.append(diagnostic_run_id)
        artifact_root = DATA_DIR / 'agent_runs' / f'run_{diagnostic_run_id}' / 'matcher'
        for path in input_paths:
            saved = json.loads(path.read_text(encoding='utf-8'))
            product_id = int(path.name.split('_')[1])
            matcher_input = MatcherInput.model_validate(saved)
            matcher_input.run_id = diagnostic_run_id
            candidates = saved['candidates']
            candidate_ids = {int(c['candidate_id']) for c in candidates}
            prompt = judge_prompt(saved['competitor'], candidates, None)
            output, usage, cost, input_ref, output_ref = run_structured_agent(
                con,
                run_id=diagnostic_run_id,
                agent_name='matcher_stability',
                step_key=f'pass_{pass_no}_product_{product_id}',
                purpose=f'llm_judge_stability:product_{product_id}:pass_{pass_no}',
                input_model=matcher_input,
                input_payload=matcher_input.model_dump(mode='json'),
                output_type=JudgeResult,
                system_prompt='You judge retail product equivalence conservatively. Return only the structured output requested.',
                user_prompt=prompt,
                model_settings={
                    'max_tokens': int(judge_cfg.get('max_tokens', 6000)),
                    'temperature': 0.0,
                    'openai_reasoning_effort': judge_cfg.get('reasoning_effort', 'medium'),
                    'extra_body': {'usage': {'include': True}},
                },
                env=env,
                artifact_root=artifact_root,
                timeout=180,
                attempt=1,
            )
            result = validate_judge_result(output.model_dump(mode='json'), candidate_ids)
            selected = selected_product(con, int(result.best_candidate_id)) if result.best_candidate_id is not None else None
            status, confidence, guardrail = derived_status(result, selected, standard_features, auto_threshold, review_threshold)
            row = {
                'pass': pass_no,
                'run_id': diagnostic_run_id,
                'candidate_id': result.best_candidate_id,
                'status': status,
                'raw_confidence': result.confidence,
                'effective_confidence': confidence,
                'guardrail': guardrail,
                'reason': result.reason,
                'usage': usage,
                'cost_usd': cost,
                'input_ref': input_ref,
                'output_ref': output_ref,
            }
            all_results.setdefault(product_id, []).append(row)
            totals['input_tokens'] += int((usage or {}).get('input') or 0)
            totals['output_tokens'] += int((usage or {}).get('output') or 0)
            totals['reasoning_tokens'] += int((usage or {}).get('reasoning') or 0)
            totals['requests'] += int((usage or {}).get('requests') or 0)
            totals['cost_usd'] += float(cost or 0.0)
        finish_run(con, diagnostic_run_id, 'completed')

    summaries = []
    changed_products = 0
    baseline_mismatches = 0
    total_pass_status_changes = 0
    for product_id in sorted(all_results):
        rows = sorted(all_results[product_id], key=lambda r: r['pass'])
        statuses = [r['status'] for r in rows]
        candidates = [r['candidate_id'] for r in rows]
        transitions = sum(1 for a, b in zip(statuses, statuses[1:]) if a != b)
        total_pass_status_changes += transitions
        stable = len(set(statuses)) == 1
        changed_products += 0 if stable else 1
        base = baseline.get(product_id)
        baseline_status = base['status'] if base else None
        baseline_candidate = base['ws_product_id'] if base else None
        baseline_matches = sum(1 for r in rows if r['status'] == baseline_status and r['candidate_id'] == baseline_candidate)
        baseline_mismatches += passes - baseline_matches
        summaries.append({
            'competitor_product_id': product_id,
            'competitor_name': (base or {}).get('competitor_name'),
            'baseline_status': baseline_status,
            'baseline_candidate_id': baseline_candidate,
            'pass_statuses': statuses,
            'pass_candidate_ids': candidates,
            'stable': stable,
            'status_transitions_between_passes': transitions,
            'passes_matching_run18_status_and_candidate': baseline_matches,
            'passes': rows,
        })

    report = {
        'created_at': datetime.now(timezone.utc).isoformat(),
        'source_run_id': source_run_id,
        'baseline_run_id': baseline_run_id,
        'diagnostic_run_ids': diagnostic_run_ids,
        'products': len(all_results),
        'passes_per_product': passes,
        'total_judgments': sum(len(v) for v in all_results.values()),
        'products_with_any_status_change': changed_products,
        'status_transitions_between_consecutive_passes': total_pass_status_changes,
        'baseline_mismatching_judgments': baseline_mismatches,
        'token_totals': dict(totals),
        'summaries': summaries,
    }
    out = DATA_DIR / 'judge_stability_check.json'
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
    print(json.dumps({k: report[k] for k in [
        'diagnostic_run_ids', 'products', 'passes_per_product', 'total_judgments',
        'products_with_any_status_change', 'status_transitions_between_consecutive_passes',
        'baseline_mismatching_judgments', 'token_totals'
    ]}, indent=2))
    print(f'report={out}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--source-run-id', type=int, default=SOURCE_RUN_ID)
    parser.add_argument('--baseline-run-id', type=int, default=BASELINE_RUN_ID)
    parser.add_argument('--passes', type=int, default=PASSES)
    args = parser.parse_args()
    main(passes=args.passes, source_run_id=args.source_run_id, baseline_run_id=args.baseline_run_id)
