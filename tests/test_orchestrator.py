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
