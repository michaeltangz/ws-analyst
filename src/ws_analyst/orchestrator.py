from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

from .agent_contracts import WeeklyRunResult
from .analysis import analyze, generate_writer_prose, review_brief, write_validated_brief
from .agent_runtime import configure_monitoring, write_json_artifact
from .config import DATA_DIR, DB_PATH, load_environment
from .db import connect, create_run, finish_run, init_db, insert_agent_step, utc_now

EXPECTED_RUN18_INVARIANTS = {
    'accepted_matches': 5,
    'needs_checking': 3,
    'confirmed_gaps': 5,
    'possible_gaps': 10,
    'different_material_alternatives': 2,
    'pushed_items': 25,
}


def invariant_counts(analysis: dict[str, Any]) -> dict[str, int]:
    return {
        'accepted_matches': int(analysis.get('accepted', 0)),
        'needs_checking': len(analysis.get('needs_checking', [])),
        'confirmed_gaps': len(analysis.get('gaps_confirmed', [])),
        'possible_gaps': len(analysis.get('gaps_possible', [])),
        'different_material_alternatives': len(analysis.get('different_material_alternatives', [])),
        'pushed_items': len(analysis.get('promotion_pushes', [])),
    }


def invariant_errors(analysis: dict[str, Any], run_id: int) -> list[str]:
    if run_id != 18:
        return []
    actual = invariant_counts(analysis)
    return [
        f'{key}: expected {expected}, got {actual.get(key)}'
        for key, expected in EXPECTED_RUN18_INVARIANTS.items()
        if actual.get(key) != expected
    ]


def deterministic_comparison_text(text: str) -> str:
    """Brief text excluding Writer-owned prose.

    Keeps the fixed part of section 1, all deterministic sections 2-4, and the
    evidence appendix. Section 5 is writer-owned apart from deterministic numbers.
    """
    parts: list[str] = []
    if 'All prices in this section are GST-inclusive.' in text and '\n## 2.' in text:
        parts.append(text.split('All prices in this section are GST-inclusive.', 1)[1].split('\n## 2.', 1)[0])
    for start, end in (('## 2.', '## 5.'), ('## 6.', None)):
        if start in text:
            part = text.split(start, 1)[1]
            if end and end in part:
                part = part.split(end, 1)[0]
            parts.append(part)
    return '\n'.join(parts)


def deterministic_section_differs(current_text: str, baseline_path: Path) -> bool | None:
    if not baseline_path.exists():
        return None
    baseline = baseline_path.read_text(encoding='utf-8')
    return deterministic_comparison_text(current_text) != deterministic_comparison_text(baseline)


def usage_totals() -> dict[str, int]:
    return {'input': 0, 'output': 0, 'cache_read': 0, 'cache_write': 0, 'reasoning': 0, 'requests': 0}


def add_usage(total: dict[str, int], usage: dict[str, int] | None) -> None:
    for key in total:
        total[key] += int((usage or {}).get(key) or 0)


def review_feedback_lines(failures) -> list[str]:
    return [
        f"{f.section}: {f.claim} — {f.failure_reason}. Required correction: {f.required_correction}"
        for f in failures
    ]


def run_dev_replay(run_id: int = 18) -> WeeklyRunResult:
    """Run the deterministic run-18 regression using saved match judgments.

    No collection, browser automation, WS fetches, or Tavily calls are made. The
    existing product_matches rows are the replayed Matcher judgments. Writer and
    Reviewer are live because they are the agents being migrated/validated.
    """
    configure_monitoring()
    env = load_environment()
    con = connect(DB_PATH)
    started = utc_now()
    totals = usage_totals()
    total_cost = 0.0
    completed: list[str] = []
    review_attempts = 0
    brief_path: str | None = None
    brief_text = ''
    failure_step: str | None = None
    failure_class: str | None = None
    feedback: list[str] = []
    final_status = 'failed'
    current_step = 'analysis'
    details: dict[str, Any] = {'mode': 'dev_replay', 'run_id': run_id, 'collection': 'not_performed', 'tavily': 'not_called'}
    artifact_ref: str | None = None

    try:
        current_step = 'analysis'
        analysis = analyze(con, run_id, persist=True)
        completed.append('analysis_from_saved_judgments')
        errors = invariant_errors(analysis, run_id)
        details['invariant_counts'] = invariant_counts(analysis)
        details['invariant_errors'] = errors
        if errors:
            raise RuntimeError('run 18 replay invariants failed: ' + '; '.join(errors))

        # Initial Writer round, then at most one reviewer-triggered Writer retry.
        for review_round in (1, 2):
            current_step = f'writer_round_{review_round}'
            prose, writer_cost, writer_usage = generate_writer_prose(
                con, run_id, analysis, env, DATA_DIR, writer_round=review_round, reviewer_feedback=feedback,
            )
            total_cost += writer_cost
            add_usage(totals, writer_usage)
            completed.append(f'writer_round_{review_round}')
            current_step = f'deterministic_render_validate_round_{review_round}'
            brief_path, brief_text = write_validated_brief(con, run_id, analysis, prose, env, DATA_DIR, total_cost, record_report=False)
            completed.append(f'deterministic_render_validate_round_{review_round}')

            current_step = f'reviewer_attempt_{review_round}'
            review, review_cost, review_usage = review_brief(
                con, run_id, analysis, brief_text, env, DATA_DIR, review_attempt=review_round,
            )
            review_attempts = review_round
            total_cost += float(review_cost or 0.0)
            add_usage(totals, review_usage)
            completed.append(f'reviewer_attempt_{review_round}')
            details[f'review_attempt_{review_round}'] = review.model_dump(mode='json')
            if review.status == 'pass':
                final_status = 'completed'
                break
            if any(not failure.writer_fixable for failure in review.failures):
                failure_step = 'reviewer'
                failure_class = 'deterministic_data_or_evidence_failure'
                break
            feedback = review_feedback_lines(review.failures)
            if review_round == 2:
                failure_step = 'reviewer'
                failure_class = 'review_failed_after_one_writer_retry'
        if final_status != 'completed' and failure_step is None:
            failure_step = failure_step or 'reviewer'
            failure_class = failure_class or 'review_failed'

        if brief_path and review_attempts:
            report_status = 'completed' if final_status == 'completed' else 'failed_review'
            con.execute('INSERT INTO reports(run_id,report_type,markdown_path,model,status,cost_usd,created_at) VALUES(?,?,?,?,?,?,?)',
                        (run_id, 'weekly_brief', brief_path, env['OPENROUTER_MODEL'], report_status, total_cost, utc_now()))
            con.commit()

        baseline_path = DATA_DIR / 'reports' / f'run_{run_id}' / 'weekly_brief.pre_agent_migration.md'
        differs = deterministic_section_differs(brief_text, baseline_path)
        details['deterministic_sections_match_pre_migration'] = None if differs is None else not differs
    except Exception as exc:
        failure_step = failure_step or current_step
        failure_class = type(exc).__name__
        details['error'] = str(exc)[:2000]
        final_status = 'failed'

    result = WeeklyRunResult(
        status=final_status,
        run_id=run_id,
        completed_steps=completed,
        failed_step=failure_step if final_status != 'completed' else None,
        failure_class=failure_class if final_status != 'completed' else None,
        brief_artifact_ref=brief_path,
        review_attempts=review_attempts,
        total_tokens=int(totals['input'] + totals['output']),
        total_cost_usd=round(total_cost, 10),
    )
    details['result'] = result.model_dump(mode='json')
    details['usage'] = totals
    artifact_ref = write_json_artifact(DATA_DIR / 'agent_runs' / f'run_{run_id}' / 'orchestrator' / 'dev_replay_result.json', details)
    insert_agent_step(
        con, run_id, 'orchestrator', 'dev_replay', 1, result.status, None, artifact_ref,
        0, 0, 0, total_cost, started, utc_now(), failure_class if final_status != 'completed' else None,
    )
    return result



def run_script_step(con, control_run_id: int, agent: str, step_key: str, cmd: list[str], root: Path) -> tuple[bool, dict[str, Any]]:
    started = utc_now()
    completed = subprocess.run(cmd, cwd=root, text=True, capture_output=True)
    status = 'completed' if completed.returncode == 0 else 'failed'
    payload = {
        'cmd': cmd[1:],
        'returncode': completed.returncode,
        'stdout': completed.stdout[-20000:],
        'stderr': completed.stderr[-8000:],
    }
    ref = write_json_artifact(DATA_DIR / 'agent_runs' / f'run_{control_run_id}' / agent / f'{step_key}.json', payload)
    step_id = insert_agent_step(con, control_run_id, agent, step_key, 1, status, None, ref, 0, 0, 0, None, started, utc_now(), None if completed.returncode == 0 else 'step_nonzero_exit')
    try:
        parsed = json.loads(completed.stdout)
    except Exception:
        parsed = {'unparsed_stdout': completed.stdout[-2000:]}
    child_run_id = parsed.get('run_id')
    if agent == 'scout' and child_run_id:
        usage = con.execute(
            "SELECT COALESCE(SUM(input_tokens),0),COALESCE(SUM(output_tokens),0),COALESCE(SUM(reasoning_tokens),0),COALESCE(SUM(cost_usd),0) FROM llm_calls WHERE run_id=? AND purpose LIKE 'discovery%'",
            (int(child_run_id),),
        ).fetchone()
        con.execute('UPDATE agent_steps SET input_tokens=?,output_tokens=?,reasoning_tokens=?,cost_usd=? WHERE id=?', (*usage, step_id))
        con.commit()
    return completed.returncode == 0, parsed


def run_fresh_or_scheduled(mode: str) -> WeeklyRunResult:
    """Minimal fresh OfficeMax orchestration wrapping the existing Scout/Extractor flow."""
    configure_monitoring()
    root = Path(__file__).resolve().parents[2]
    py = root / '.venv' / 'bin' / 'python'
    con = connect(DB_PATH); init_db(con)
    control_run_id = create_run(con, f'{mode} OfficeMax orchestration')
    steps = [
        ('scout', 'discover_collect', [str(py), 'scripts/run_milestone2.py', '--retailers', 'officemax']),
        ('extractor', 'extract_enrich', [str(py), 'scripts/run_milestone3.py', '--retailer', 'officemax', '--skip-ws-fetch']),
        ('matcher', 'search_match', [str(py), 'scripts/run_search_matching.py', '--no-cache']),
    ]
    outputs = {}
    failed_step = None
    analysis_run_id = None
    for agent, key, cmd in steps:
        ok, parsed = run_script_step(con, control_run_id, agent, key, cmd, root)
        outputs[key] = parsed
        if not ok:
            failed_step = agent
            break
    if not failed_step:
        analysis_run_id = int(outputs['search_match'].get('run_id'))
        result = run_dev_replay(analysis_run_id)
    else:
        result = WeeklyRunResult(status='failed', run_id=control_run_id, completed_steps=list(outputs), failed_step=failed_step, failure_class='step_nonzero_exit')
    details = {'control_run_id': control_run_id, 'analysis_run_id': analysis_run_id, 'mode': mode, 'steps': outputs, 'result': result.model_dump(mode='json')}
    ref = write_json_artifact(DATA_DIR / 'agent_runs' / f'run_{control_run_id}' / 'orchestrator' / 'fresh_result.json', details)
    finish_run(con, control_run_id, 'completed' if result.status == 'completed' else 'failed', f'analysis_run_id={analysis_run_id}; result_ref={ref}')
    print(json.dumps(details, indent=2, ensure_ascii=False))
    return result

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Warehouse Stationery weekly orchestrator')
    parser.add_argument('--run-id', type=int, default=18)
    parser.add_argument('--mode', choices=['dev', 'dev-live-llm', 'fresh', 'scheduled'], default='dev')
    parser.add_argument('--judge-source-run-id', type=int, default=21, help='saved Matcher input run for live judge diagnostics')
    parser.add_argument('--stability-passes', type=int, default=3)
    args = parser.parse_args(argv)
    if args.mode in {'fresh', 'scheduled'}:
        result = run_fresh_or_scheduled(args.mode)
        return 0 if result.status == 'completed' else 1
    if args.mode == 'dev-live-llm':
        script = Path(__file__).resolve().parents[2] / 'scripts' / 'judge_stability_check.py'
        cmd = [
            sys.executable, str(script),
            '--source-run-id', str(args.judge_source_run_id),
            '--baseline-run-id', str(args.run_id),
            '--passes', str(args.stability_passes),
        ]
        completed = subprocess.run(cmd, cwd=Path(__file__).resolve().parents[2], text=True, capture_output=True)
        if completed.stdout:
            print(completed.stdout, end='')
        if completed.stderr:
            print(completed.stderr, end='', file=sys.stderr)
        return completed.returncode
    result = run_dev_replay(args.run_id)
    print(result.model_dump_json(indent=2))
    return 0 if result.status == 'completed' else 1


if __name__ == '__main__':
    sys.exit(main())
