import unittest

from ws_analyst.agent_contracts import ReviewResult
from ws_analyst.analysis import validate_review_output
from ws_analyst.orchestrator import deterministic_comparison_text, invariant_counts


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

    def test_fail_status_requires_failure_details(self):
        with self.assertRaises(ValueError):
            ReviewResult(status='fail', claims_checked=1, failures=[])

    def test_review_status_must_match_failures(self):
        validate_review_output(ReviewResult(status='pass', claims_checked=1, failures=[]))
        with self.assertRaises(ValueError):
            validate_review_output(ReviewResult(status='pass', claims_checked=1, failures=[{
                'section': '1', 'claim': 'x', 'failure_reason': 'y', 'required_correction': 'z'
            }]))
        with self.assertRaises(ValueError):
            validate_review_output(ReviewResult(status='fail', claims_checked=1, failures=[]))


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
        prose = BriefProse(
            summary='WS is cheaper on foldback clips.',
            recommendations=['check clips', 'check boards', 'check gaps'],
        )
        writer_calls = []
        review_calls = []

        def fake_writer(*args, **kwargs):
            writer_calls.append(kwargs.get('reviewer_feedback') or [])
            return prose, 0.0, {'input': 1, 'output': 1}

        def fake_write(*args, **kwargs):
            return '/tmp/false-claim-brief.md', prose.summary

        def fake_review(*args, **kwargs):
            brief_text = args[3]
            review_calls.append(brief_text)
            self.assertIn('WS is cheaper on foldback clips', brief_text)
            return ReviewResult(status='fail', claims_checked=1, failures=[ReviewFailure(
                section='1', claim='WS is cheaper on foldback clips',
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
