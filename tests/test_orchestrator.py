import unittest

from ws_analyst.agent_contracts import ReviewFailure, ReviewResult
from ws_analyst.analysis import extract_writer_owned_review_text, stamp_unreviewed_brief, validate_review_output
from ws_analyst.orchestrator import brief_filename_for_step, deterministic_comparison_text, invariant_counts


class OrchestratorTests(unittest.TestCase):
    def test_invariant_counts(self):
        analysis = {
            'accepted': 5,
            'needs_checking': [1, 2, 3],
            'gaps_confirmed': [1] * 5,
            'gaps_possible': [1] * 10,
            'different_material_alternatives': [1] * 2,
            'promotion_pushes': [1] * 25,
        }
        self.assertEqual(invariant_counts(analysis), {
            'accepted_matches': 5,
            'needs_checking': 3,
            'confirmed_gaps': 5,
            'possible_gaps': 10,
            'different_material_alternatives': 2,
            'pushed_items': 25,
        })

    def test_deterministic_comparison_excludes_writer_prose(self):
        text = '''# title
## 1. What competitors are pushing
writer summary prose
All prices in this section are GST-inclusive. fixed policy text
| deterministic table |
## 2. Where we are cheaper or dearer
section two
## 5. Recommendations
1. **Manager suggestion —** writer prose
## 6. Evidence appendix
appendix
'''
        comparable = deterministic_comparison_text(text)
        self.assertIn('| deterministic table |', comparable)
        self.assertIn('section two', comparable)
        self.assertIn('appendix', comparable)
        self.assertNotIn('writer summary prose', comparable)
        self.assertNotIn('writer prose', comparable)


    def test_writer_owned_review_text_excludes_deterministic_brief_content(self):
        text = '''# Warehouse Stationery — Weekly Competitive Brief vs OfficeMax

## 1. What competitors are pushing

Writer summary claim.

All prices in this section are GST-inclusive.

| Product | Price |
|---|---:|

## 5. Recommendations

1. **Manager suggestion —** Review clips.

## 6. Evidence appendix

appendix
'''
        extracted = extract_writer_owned_review_text(text)
        self.assertIn('Writer summary claim.', extracted)
        self.assertIn('Review clips.', extracted)
        self.assertNotIn('| Product | Price |', extracted)
        self.assertNotIn('Evidence appendix', extracted)

    def test_unreviewed_stamp_is_exact_and_prominent(self):
        stamped = stamp_unreviewed_brief(
            '# Warehouse Stationery — Weekly Competitive Brief vs OfficeMax\n\nbody',
            'UnexpectedModelBehavior: token limit',
        )
        self.assertIn('**UNREVIEWED: reviewer error**', stamped.splitlines()[2])
        self.assertIn('UnexpectedModelBehavior: token limit', stamped)


    def test_diagnostic_briefs_use_separate_filenames(self):
        self.assertEqual(brief_filename_for_step('dev_replay'), 'weekly_brief.md')
        self.assertEqual(brief_filename_for_step('analysis_writer_reviewer'), 'weekly_brief.md')
        self.assertEqual(
            brief_filename_for_step('writer_contract_eval_1'),
            'weekly_brief.writer_contract_eval_1.md',
        )

    def test_fail_status_requires_failure_details(self):
        with self.assertRaises(ValueError):
            ReviewResult(status='fail', claims_checked=1, failures=[])


    def test_review_failure_cannot_say_no_correction_needed(self):
        with self.assertRaises(ValueError):
            ReviewFailure(
                section='summary', claim='x', failure_reason='This is not a failure per the rules.',
                required_correction='No correction needed', writer_fixable=False,
            )

    def test_review_status_must_match_failures(self):
        validate_review_output(ReviewResult(status='pass', claims_checked=1, failures=[]))
        failure = {
            'section': '1', 'offending_quote': 'exact prose', 'contradicted_fact_id': 'CG1',
            'claim': 'x', 'failure_reason': 'y', 'required_correction': 'z',
        }
        with self.assertRaises(ValueError):
            validate_review_output(ReviewResult(status='pass', claims_checked=1, failures=[failure]))
        with self.assertRaises(ValueError):
            validate_review_output(ReviewResult(status='fail', claims_checked=1, failures=[]))

    def test_review_contextual_output_type_rejects_bad_quote_and_unknown_fact(self):
        from ws_analyst.agent_contracts import review_result_type_for
        output_type = review_result_type_for('The exact prose sentence.', {'CG1', 'DC1'})
        valid = {
            'section': 'summary', 'offending_quote': 'exact prose', 'contradicted_fact_id': 'CG1',
            'claim': 'x', 'failure_reason': 'y', 'required_correction': 'z',
        }
        output_type.model_validate({'status': 'fail', 'claims_checked': 1, 'failures': [valid]})
        for bad in ({**valid, 'offending_quote': 'not present'}, {**valid, 'contradicted_fact_id': 'XX9'}):
            with self.assertRaises(ValueError):
                output_type.model_validate({'status': 'fail', 'claims_checked': 1, 'failures': [bad]})

    def test_validate_review_output_rejects_bad_quote_and_unknown_fact(self):
        failure = ReviewFailure(
            section='summary', offending_quote='wrong quote', contradicted_fact_id='XX9',
            claim='x', failure_reason='y', required_correction='z',
        )
        result = ReviewResult(status='fail', claims_checked=1, failures=[failure])
        with self.assertRaises(ValueError):
            validate_review_output(result, 'the exact prose', {'CG1'})


if __name__ == '__main__':
    unittest.main()

class ReviewerFailureLoopTests(unittest.TestCase):
    def test_false_claim_gets_one_writer_retry_then_fails_run(self):
        import tempfile
        from unittest.mock import patch
        from pathlib import Path
        from ws_analyst.analysis import BriefProse
        from ws_analyst.agent_contracts import ReviewFailure, ReviewResult
        from ws_analyst.db import connect, create_run, init_db
        from ws_analyst.analysis import ensure_schema
        import ws_analyst.orchestrator as orch

        tmp = tempfile.NamedTemporaryFile(suffix='.sqlite', delete=False)
        tmp.close()
        con = connect(Path(tmp.name)); init_db(con)
        ensure_schema(con)
        run_id = create_run(con, 'reviewer failure loop test')
        analysis = {
            'run_id': run_id, 'accepted': 5,
            'needs_checking': [1, 2, 3], 'gaps_confirmed': [1] * 5,
            'gaps_possible': [1] * 10, 'different_material_alternatives': [1] * 2,
            'promotion_pushes': [1] * 25,
        }
        prose = BriefProse.model_validate({
            'summary_sentences': [{'text': 'WS is cheaper on foldback clips.', 'fact_ids': ['PG1']}],
            'recommendations': [
                {'text': 'check clips', 'fact_ids': ['PG1']},
                {'text': 'check boards', 'fact_ids': ['CG1']},
                {'text': 'check gaps', 'fact_ids': ['PO1']},
            ],
        })
        writer_calls = []
        review_calls = []

        def fake_writer(*args, **kwargs):
            writer_calls.append(kwargs.get('reviewer_feedback') or [])
            return prose, 0.0, {'input': 1, 'output': 1}

        def fake_write(*args, **kwargs):
            return '/tmp/false-claim-brief.md', prose.summary_sentences[0].text

        def fake_review(*args, **kwargs):
            brief_text = args[3]
            review_calls.append(brief_text)
            self.assertIn('WS is cheaper on foldback clips', brief_text)
            return ReviewResult(status='fail', claims_checked=1, failures=[ReviewFailure(
                section='1', offending_quote='WS is cheaper on foldback clips.', contradicted_fact_id='PG1',
                claim='WS is cheaper on foldback clips',
                failure_reason='Evidence shows WS is dearer on all accepted foldback clip comparisons.',
                required_correction='Say WS is dearer on foldback clips.', writer_fixable=True,
            )]), 0.0, {'input': 1, 'output': 1}

        env = {'OPENROUTER_MODEL': 'test-model'}
        try:
            with patch.object(orch, 'connect', return_value=con), \
                 patch.object(orch, 'load_environment', return_value=env), \
                 patch.object(orch, 'configure_monitoring', lambda: None), \
                 patch.object(orch, 'analyze', return_value=analysis), \
                 patch.object(orch, 'generate_writer_prose', side_effect=fake_writer), \
                 patch.object(orch, 'write_validated_brief', side_effect=fake_write), \
                 patch.object(orch, 'review_brief', side_effect=fake_review):
                result = orch.run_dev_replay(run_id)
            self.assertEqual(result.status, 'failed')
            self.assertEqual(result.failure_class, 'review_failed_after_one_writer_retry')
            self.assertEqual(len(writer_calls), 2, 'Writer must get exactly one reviewer-triggered retry')
            self.assertEqual(len(review_calls), 2)
            self.assertTrue(writer_calls[1], 'second Writer call must receive reviewer feedback')
        finally:
            con.close(); Path(tmp.name).unlink(missing_ok=True)

class ReviewerMalfunctionTests(unittest.TestCase):
    def test_reviewer_error_degrades_run_and_requests_unreviewed_stamp(self):
        import tempfile
        from unittest.mock import patch
        from pathlib import Path
        from ws_analyst.analysis import BriefProse
        from ws_analyst.db import connect, create_run, init_db
        from ws_analyst.analysis import ensure_schema
        import ws_analyst.orchestrator as orch

        tmp = tempfile.NamedTemporaryFile(suffix='.sqlite', delete=False)
        tmp.close()
        con = connect(Path(tmp.name)); init_db(con)
        ensure_schema(con)
        run_id = create_run(con, 'reviewer malfunction test')
        analysis = {
            'run_id': run_id, 'accepted': 5,
            'needs_checking': [1, 2, 3], 'gaps_confirmed': [1] * 5,
            'gaps_possible': [1] * 10, 'different_material_alternatives': [1] * 2,
            'promotion_pushes': [1] * 25,
        }
        prose = BriefProse.model_validate({
            'summary_sentences': [{'text': 'Qualitatively supported summary.', 'fact_ids': ['PC1']}],
            'recommendations': [
                {'text': 'check clips', 'fact_ids': ['PG1']},
                {'text': 'check boards', 'fact_ids': ['CG1']},
                {'text': 'check gaps', 'fact_ids': ['PO1']},
            ],
        })
        writer_calls = []
        write_calls = []

        def fake_writer(*args, **kwargs):
            writer_calls.append(kwargs)
            return prose, 0.0, {'input': 1, 'output': 1}

        def fake_write(*args, **kwargs):
            write_calls.append(kwargs)
            return '/tmp/unreviewed-brief.md', prose.summary_sentences[0].text

        def broken_review(*args, **kwargs):
            raise RuntimeError('model token limit exceeded before any response was generated')

        env = {'OPENROUTER_MODEL': 'test-model'}
        try:
            with patch.object(orch, 'connect', return_value=con), \
                 patch.object(orch, 'load_environment', return_value=env), \
                 patch.object(orch, 'configure_monitoring', lambda: None), \
                 patch.object(orch, 'analyze', return_value=analysis), \
                 patch.object(orch, 'generate_writer_prose', side_effect=fake_writer), \
                 patch.object(orch, 'write_validated_brief', side_effect=fake_write), \
                 patch.object(orch, 'review_brief', side_effect=broken_review):
                result = orch.run_dev_replay(run_id)
            self.assertEqual(result.status, 'degraded')
            self.assertEqual(result.failed_step, 'reviewer_attempt_1')
            self.assertTrue(result.failure_class.startswith('reviewer_malfunction:'))
            self.assertEqual(len(writer_calls), 1, 'reviewer malfunction must not trigger a Writer retry')
            self.assertEqual(len(write_calls), 2, 'brief should be rewritten once with the unreviewed stamp')
            self.assertIn('RuntimeError', write_calls[-1].get('unreviewed_reason') or '')
            self.assertIn('token limit', write_calls[-1].get('unreviewed_reason') or '')
            self.assertIn('unreviewed_reason', write_calls[-1])
            report_status = con.execute(
                'SELECT status FROM reports WHERE run_id=? ORDER BY id DESC LIMIT 1', (run_id,)
            ).fetchone()[0]
            self.assertEqual(report_status, 'degraded_unreviewed')
        finally:
            con.close(); Path(tmp.name).unlink(missing_ok=True)
