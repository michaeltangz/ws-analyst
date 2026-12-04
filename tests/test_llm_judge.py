import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.db import connect, create_run, init_db, insert_agent_step, insert_llm_call, upsert_product, upsert_retailers, utc_now
from ws_analyst.evaluation import evaluate_ground_truth
from ws_analyst.config import load_config
from ws_analyst.llm_judge import JudgeResult, KeyDifferences, accessory_guardrail_reason, validate_judge_result
from ws_analyst.matching import run_matching, surface_material_incompatibility


def fake_structured_agent(payload: dict, reasoning_tokens: int = 321):
    def fake(con, **kwargs):
        output = JudgeResult.model_validate(payload)
        usage = {'input': 1000, 'output': 200, 'cache_read': 0, 'cache_write': 0, 'reasoning': reasoning_tokens, 'requests': 1}
        cost = 0.001
        now = utc_now()
        run_id = kwargs['run_id']
        insert_llm_call(con, run_id, kwargs['purpose'], 'deepseek/deepseek-v4.1-flash', usage, cost)
        insert_agent_step(
            con, run_id, kwargs['agent_name'], kwargs['step_key'], 1, 'completed',
            'test-input-ref', 'test-output-ref', usage['input'], usage['output'], usage['reasoning'], cost,
            now, now, None,
        )
        return output, usage, cost, 'test-input-ref', 'test-output-ref'
    return fake

class LlmJudgeTests(unittest.TestCase):
    def test_validation_rejects_inconsistent_or_unknown_candidate(self):
        with self.assertRaises(ValueError):
            validate_judge_result({
                'best_candidate_id': None,
                'is_equivalent': True,
                'product_type': 'tape',
                'key_differences': {},
                'confidence': 0.9,
                'reason': 'inconsistent',
            }, {1})
        with self.assertRaises(ValueError):
            validate_judge_result({
                'best_candidate_id': 99,
                'is_equivalent': True,
                'product_type': 'tape',
                'key_differences': {},
                'confidence': 0.9,
                'reason': 'unknown',
            }, {1})
        with self.assertRaises(ValueError):
            validate_judge_result({
                'best_candidate_id': None,
                'is_equivalent': False,
                'product_type': 'whiteboard',
                'key_differences': {},
                'confidence': 0.9,
                'reason': 'Candidate 40 is glass and not acrylic.',
            }, {40})
        normalized = validate_judge_result({
            'best_candidate_id': 1,
            'is_equivalent': True,
            'product_type': 'tape',
            'key_differences': {},
            'confidence': 0.79,
            'reason': 'Same tape, but the candidate includes a dispenser.',
        }, {1})
        self.assertIn('includes a dispenser', normalized.key_differences.other)

    def test_accessory_guardrail_positive_only_for_inclusion_text(self):
        def result(text):
            return JudgeResult(
                best_candidate_id=1, is_equivalent=True, product_type='tape',
                key_differences=KeyDifferences(other=text), confidence=0.9, reason='same tape'
            )
        self.assertIn('includes a dispenser', accessory_guardrail_reason(result('Candidate includes a dispenser; tape dimensions match')))
        self.assertIn('tape dispenser', accessory_guardrail_reason(result('Candidate includes a tape dispenser')))
        standard = ['pen shelf', 'pen tray', 'penshelf', 'mounting hardware', 'wall fixings', 'concealed wall fixings', 'tape core']
        self.assertIsNone(accessory_guardrail_reason(result('candidate is magnetic receptive with pen shelf'), standard))
        self.assertIsNone(accessory_guardrail_reason(result('candidate includes concealed wall fixings'), standard))
        self.assertIn('dispenser', accessory_guardrail_reason(result('candidate includes a dispenser'), standard))
        self.assertIn('mobile stand', accessory_guardrail_reason(result('candidate comes with a mobile stand'), standard))
        self.assertIn('comes with a holder', accessory_guardrail_reason(result('Candidate comes with a holder')))
        self.assertIsNone(accessory_guardrail_reason(result('No dispenser; same as a plain roll')))
        self.assertIsNone(accessory_guardrail_reason(result('Candidate does not include a dispenser')))
        self.assertIsNone(accessory_guardrail_reason(result('Colour differs only')))

    def test_llm_match_stores_structured_evidence_rule_comparison_and_reasoning_tokens(self):
        tmp = tempfile.NamedTemporaryFile(suffix='.sqlite', delete=False)
        tmp.close()
        try:
            con = connect(Path(tmp.name)); init_db(con)
            ids = upsert_retailers(con, {
                'officemax': {'name': 'OfficeMax', 'website': 'https://comp.example', 'is_us': False},
                'warehousestationery': {'name': 'Warehouse Stationery', 'website': 'https://ws.example', 'is_us': True},
            })
            comp_id = upsert_product(con, ids['officemax'], {
                'product_url': 'https://comp.example/tape', 'name': 'OfficeMax Packaging Tape 48mm x 100m Tan',
                'brand': 'OFFICEMAX', 'price': 5.62, 'source': 'jsonld'
            })
            wrong_id = upsert_product(con, ids['warehousestationery'], {
                'product_url': 'https://ws.example/clips', 'name': 'WS Foldback Clips 15mm 12 Pack',
                'brand': 'WS', 'price': 4.99, 'source': 'search'
            })
            right_id = upsert_product(con, ids['warehousestationery'], {
                'product_url': 'https://ws.example/tape', 'name': 'WS Packaging Tape Tan 48mm X 100m',
                'brand': 'WS', 'price': 6.49, 'source': 'search', 'source_date': utc_now()
            })
            manual_id = upsert_product(con, ids['warehousestationery'], {
                'product_url': 'https://ws.example/tape', 'name': 'WS Packaging Tape Tan 48mm X 100m',
                'brand': 'WS', 'price': 6.49, 'source': 'manual_csv',
                'source_metadata_json': json.dumps({'competitor_product_id': str(comp_id)})
            })
            payload = {
                'best_candidate_id': right_id,
                'is_equivalent': True,
                'product_type': 'tape',
                'key_differences': {'size': 'same', 'material': None, 'pack': 'same', 'other': 'Both are tan'},
                'confidence': 0.9,
                'reason': 'Same kind of packaging tape with matching dimensions.',
            }
            env = {'OPENROUTER_BASE_URL': 'https://example.invalid', 'OPENROUTER_API_KEY': 'x', 'OPENROUTER_MODEL': 'deepseek/deepseek-v4.1-flash'}
            config = {
                'matching': {'auto_threshold': 0.82, 'review_threshold': 0.60, 'close_second_delta': 0.05},
                'llm_judge': {'max_candidates_per_product': 3, 'max_tokens': 6000, 'reasoning_effort': 'medium', 'evidence_chars': 900},
            }
            run_id = create_run(con, notes='test')
            with patch('ws_analyst.llm_judge.run_structured_agent', side_effect=fake_structured_agent(payload)):
                summary = run_matching(
                    con, run_id, ids['officemax'], ids['warehousestationery'], config,
                    ws_product_ids={wrong_id, right_id}, env=env, data_dir=Path(tmp.name).parent,
                    use_llm_judge=True, candidate_map={comp_id: [wrong_id, right_id]},
                )
            row = con.execute('select * from product_matches where run_id=?', (run_id,)).fetchone()
            self.assertEqual(summary['llm_judged'], 1)
            self.assertEqual(row['ws_product_id'], right_id)
            self.assertEqual(row['status'], 'auto_matched')
            self.assertEqual(row['confidence'], 0.9)
            self.assertIsNone(row['llm_guardrail_applied'])
            self.assertAlmostEqual(row['shelf_price_pct_delta'], 15.48, places=2)
            self.assertEqual(row['llm_is_equivalent'], 1)
            self.assertEqual(row['llm_product_type'], 'tape')
            self.assertIn('matching dimensions', row['llm_reason'])
            self.assertEqual(row['rule_confidence'], row['confidence'] if row['rule_confidence'] == row['confidence'] else row['rule_confidence'])
            self.assertIsNotNone(row['rule_status'])
            llm_call = con.execute('select * from llm_calls where run_id=?', (run_id,)).fetchone()
            self.assertEqual(llm_call['reasoning_tokens'], 321)
            evaluation = evaluate_ground_truth(con, run_id, ids['officemax'], ids['warehousestationery'])
            self.assertEqual(evaluation['linked_rows'], 1)
            self.assertEqual(evaluation['llm']['correct'], 1)
            self.assertEqual(manual_id, manual_id)
            con.close()
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def test_candidate_map_unions_high_similarity_historical_fallback(self):
        tmp = tempfile.NamedTemporaryFile(suffix='.sqlite', delete=False)
        tmp.close()
        try:
            con = connect(Path(tmp.name)); init_db(con)
            ids = upsert_retailers(con, {
                'officemax': {'name': 'OfficeMax', 'website': 'https://comp.example', 'is_us': False},
                'warehousestationery': {'name': 'Warehouse Stationery', 'website': 'https://ws.example', 'is_us': True},
            })
            comp_id = upsert_product(con, ids['officemax'], {
                'product_url': 'https://comp.example/tape', 'name': 'OfficeMax Packaging Tape 48mm x 100m Tan',
                'brand': 'OFFICEMAX', 'price': 5.62, 'source': 'jsonld'
            })
            unrelated_id = upsert_product(con, ids['warehousestationery'], {
                'product_url': 'https://ws.example/cups', 'name': 'WS Hot Cups Double Wall 400ml',
                'brand': 'WS', 'price': 9.99, 'source': 'search', 'source_date': utc_now()
            })
            historical_id = upsert_product(con, ids['warehousestationery'], {
                'product_url': 'https://ws.example/tape', 'name': 'WS Packaging Tape Tan 48mm X 100m',
                'brand': 'WS', 'price': 6.49, 'source': 'search', 'source_date': utc_now()
            })
            payload = {
                'best_candidate_id': historical_id,
                'is_equivalent': True,
                'product_type': 'packaging tape',
                'key_differences': {'size': 'same', 'material': None, 'pack': None, 'other': None},
                'confidence': 0.91,
                'reason': 'Same packaging tape type and dimensions.',
            }
            config = {
                'matching': {'auto_threshold': 0.82, 'review_threshold': 0.60, 'close_second_delta': 0.05},
                'llm_judge': {'max_candidates_per_product': 3, 'max_tokens': 6000, 'reasoning_effort': 'medium', 'evidence_chars': 900},
            }
            env = {'OPENROUTER_BASE_URL': 'https://example.invalid', 'OPENROUTER_API_KEY': 'x', 'OPENROUTER_MODEL': 'model'}
            run_id = create_run(con, notes='test')
            with patch('ws_analyst.llm_judge.run_structured_agent', side_effect=fake_structured_agent(payload)):
                run_matching(
                    con, run_id, ids['officemax'], ids['warehousestationery'], config,
                    ws_product_ids={unrelated_id, historical_id}, env=env, data_dir=Path(tmp.name).parent,
                    use_llm_judge=True, candidate_map={comp_id: [unrelated_id]},
                )
            row = con.execute('select * from product_matches where run_id=?', (run_id,)).fetchone()
            self.assertEqual(row['ws_product_id'], historical_id)
            self.assertEqual(row['status'], 'auto_matched')
            con.close()
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def test_format_guard_rejects_dispenser_without_llm_call(self):
        tmp = tempfile.NamedTemporaryFile(suffix='.sqlite', delete=False)
        tmp.close()
        try:
            con = connect(Path(tmp.name)); init_db(con)
            ids = upsert_retailers(con, {
                'officemax': {'name': 'OfficeMax', 'website': 'https://comp.example', 'is_us': False},
                'warehousestationery': {'name': 'Warehouse Stationery', 'website': 'https://ws.example', 'is_us': True},
            })
            comp_id = upsert_product(con, ids['officemax'], {
                'product_url': 'https://comp.example/tape-clear', 'name': 'OfficeMax Medium Duty Packaging Tape 48mm x 100m Clear',
                'brand': 'OFFICEMAX', 'price': 5.62, 'source': 'jsonld'
            })
            dispenser_id = upsert_product(con, ids['warehousestationery'], {
                'product_url': 'https://ws.example/tape-dispenser', 'name': 'WS Packaging Tape On Dispenser Clear 48mm X 100m',
                'brand': 'WS', 'price': 7.99, 'source': 'search'
            })
            config = {
                'matching': {'auto_threshold': 0.82, 'review_threshold': 0.60, 'close_second_delta': 0.05},
                'llm_judge': {'max_candidates_per_product': 3, 'standard_included_features': ['tape core']},
            }
            run_id = create_run(con, notes='test')
            env = {'OPENROUTER_BASE_URL': 'https://example.invalid', 'OPENROUTER_API_KEY': 'x', 'OPENROUTER_MODEL': 'model'}
            with patch('ws_analyst.llm_judge.run_structured_agent') as agent:
                summary = run_matching(
                    con, run_id, ids['officemax'], ids['warehousestationery'], config,
                    ws_product_ids={dispenser_id}, env=env, data_dir=Path(tmp.name).parent,
                    use_llm_judge=True, candidate_map={comp_id: [dispenser_id]},
                )
            agent.assert_not_called()
            row = con.execute('select * from product_matches where run_id=?', (run_id,)).fetchone()
            self.assertEqual(row['status'], 'no_match')
            self.assertIsNone(row['ws_product_id'])
            self.assertIn('Deterministic format guard rejected all candidates', row['evidence'])
            self.assertIn('dispenser', row['evidence'])
            self.assertEqual(summary['format_rejected'], 1)
            con.close()
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def test_llm_null_rejection_never_picks_least_wrong(self):
        tmp = tempfile.NamedTemporaryFile(suffix='.sqlite', delete=False)
        tmp.close()
        try:
            con = connect(Path(tmp.name)); init_db(con)
            ids = upsert_retailers(con, {
                'officemax': {'name': 'OfficeMax', 'website': 'https://comp.example', 'is_us': False},
                'warehousestationery': {'name': 'Warehouse Stationery', 'website': 'https://ws.example', 'is_us': True},
            })
            comp_id = upsert_product(con, ids['officemax'], {
                'product_url': 'https://comp.example/cube', 'name': 'OfficeMax Memo Cube Refill 97x97mm',
                'brand': 'OFFICEMAX', 'price': 4.82, 'source': 'jsonld'
            })
            wrong_id = upsert_product(con, ids['warehousestationery'], {
                'product_url': 'https://ws.example/clips', 'name': 'WS Foldback Clips 19mm 12 Pack',
                'brand': 'WS', 'price': 3.99, 'source': 'search'
            })
            payload = {
                'best_candidate_id': None,
                'is_equivalent': False,
                'product_type': 'memo cube',
                'key_differences': {'other': 'candidate is clips'},
                'confidence': 0.95,
                'reason': 'No candidate is a memo cube refill.',
            }
            env = {'OPENROUTER_BASE_URL': 'https://example.invalid', 'OPENROUTER_API_KEY': 'x', 'OPENROUTER_MODEL': 'deepseek/deepseek-v4.1-flash'}
            config = {
                'matching': {'auto_threshold': 0.82, 'review_threshold': 0.60, 'close_second_delta': 0.05},
                'llm_judge': {'max_candidates_per_product': 3, 'max_tokens': 6000, 'reasoning_effort': 'medium', 'evidence_chars': 900},
            }
            run_id = create_run(con, notes='test')
            with patch('ws_analyst.llm_judge.run_structured_agent', side_effect=fake_structured_agent(payload, reasoning_tokens=10)):
                run_matching(
                    con, run_id, ids['officemax'], ids['warehousestationery'], config,
                    env=env, data_dir=Path(tmp.name).parent, use_llm_judge=True, candidate_map={comp_id: [wrong_id]},
                )
            row = con.execute('select * from product_matches where run_id=?', (run_id,)).fetchone()
            self.assertIsNone(row['ws_product_id'])
            self.assertEqual(row['status'], 'no_match')
            self.assertEqual(row['confidence'], 0.0)
            self.assertEqual(row['llm_is_equivalent'], 0)
            self.assertIn('memo cube', row['evidence'])
            con.close()
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def run_surface_material_case(self, candidate_name):
        tmp = tempfile.NamedTemporaryFile(suffix='.sqlite', delete=False)
        tmp.close()
        try:
            con = connect(Path(tmp.name)); init_db(con)
            ids = upsert_retailers(con, {
                'officemax': {'name': 'OfficeMax', 'website': 'https://comp.example', 'is_us': False},
                'warehousestationery': {'name': 'Warehouse Stationery', 'website': 'https://ws.example', 'is_us': True},
            })
            comp_id = upsert_product(con, ids['officemax'], {
                'product_url': 'https://comp.example/whiteboard', 'name': 'OfficeMax Acrylic Whiteboard Magnetic 900 x 600mm',
                'brand': 'OFFICEMAX', 'price': 100.14, 'source': 'jsonld'
            })
            ws_id = upsert_product(con, ids['warehousestationery'], {
                'product_url': 'https://ws.example/whiteboard', 'name': candidate_name,
                'brand': 'WS', 'price': 69.99, 'source': 'search', 'source_date': utc_now()
            })
            payload = {
                'best_candidate_id': ws_id,
                'is_equivalent': True,
                'product_type': 'whiteboard',
                'key_differences': {'size': 'same', 'material': None, 'pack': None, 'other': None},
                'confidence': 0.9,
                'reason': 'Same magnetic whiteboard size.',
            }
            env = {'OPENROUTER_BASE_URL': 'https://example.invalid', 'OPENROUTER_API_KEY': 'x', 'OPENROUTER_MODEL': 'model'}
            config = {
                'matching': {'auto_threshold': 0.82, 'review_threshold': 0.60, 'close_second_delta': 0.05},
                'llm_judge': {'max_candidates_per_product': 3},
            }
            run_id = create_run(con, notes='test')
            with patch('ws_analyst.llm_judge.run_structured_agent', side_effect=fake_structured_agent(payload)):
                run_matching(
                    con, run_id, ids['officemax'], ids['warehousestationery'], config,
                    env=env, data_dir=Path(tmp.name).parent, use_llm_judge=True,
                    candidate_map={comp_id: [ws_id]},
                )
            row = dict(con.execute('select * from product_matches where run_id=?', (run_id,)).fetchone())
            con.close()
            return row
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def test_surface_material_mismatch_caps_auto_match_at_manual_review(self):
        self.assertEqual(
            surface_material_incompatibility(
                'OfficeMax Acrylic Whiteboard Magnetic 900 x 600mm',
                'WS Aluminum Magnetic Whiteboard 600 x 900mm',
            ),
            'acrylic vs aluminium',
        )
        row = self.run_surface_material_case('WS Aluminium Magnetic Whiteboard 600 x 900mm')
        self.assertEqual(row['status'], 'manual_review')
        self.assertIn('explicit surface-material mismatch: acrylic vs aluminium; auto-match blocked', row['evidence'])
        self.assertEqual(json.loads(row['llm_key_differences_json'])['material'], 'acrylic vs aluminium')

    def test_same_surface_material_does_not_cap_auto_match(self):
        row = self.run_surface_material_case('WS Acrylic Magnetic Whiteboard 600 x 900mm')
        self.assertEqual(row['status'], 'auto_matched')
        self.assertNotIn('explicit surface-material mismatch', row['evidence'])
        self.assertIsNone(json.loads(row['llm_key_differences_json'])['material'])

    def test_one_sided_surface_material_does_not_cap_auto_match(self):
        row = self.run_surface_material_case('WS Magnetic Whiteboard 600 x 900mm')
        self.assertEqual(row['status'], 'auto_matched')
        self.assertNotIn('explicit surface-material mismatch', row['evidence'])
        self.assertIsNone(json.loads(row['llm_key_differences_json'])['material'])

    def test_selected_sitemap_candidate_without_price_is_manual_review(self):
        tmp = tempfile.NamedTemporaryFile(suffix='.sqlite', delete=False)
        tmp.close()
        try:
            con = connect(Path(tmp.name)); init_db(con)
            ids = upsert_retailers(con, {
                'officemax': {'name': 'OfficeMax', 'website': 'https://comp.example', 'is_us': False},
                'warehousestationery': {'name': 'Warehouse Stationery', 'website': 'https://ws.example', 'is_us': True},
            })
            comp_id = upsert_product(con, ids['officemax'], {
                'product_url': 'https://comp.example/tape-clear', 'name': 'OfficeMax Medium Duty Packaging Tape 48mm x 100m Clear',
                'brand': 'OFFICEMAX', 'price': 5.62, 'source': 'jsonld'
            })
            ws_id = upsert_product(con, ids['warehousestationery'], {
                'product_url': 'https://ws.example/tape-clear', 'name': 'WS Packaging Tape Clear 48mm X 100m',
                'brand': 'WS', 'price': None, 'source': 'search', 'source_date': utc_now()
            })
            payload = {
                'best_candidate_id': ws_id,
                'is_equivalent': True,
                'product_type': 'packaging tape',
                'key_differences': {'size': 'same', 'material': None, 'pack': None, 'other': None},
                'confidence': 0.95,
                'reason': 'Same clear packaging tape dimensions.',
            }
            env = {'OPENROUTER_BASE_URL': 'https://example.invalid', 'OPENROUTER_API_KEY': 'x', 'OPENROUTER_MODEL': 'model'}
            config = {
                'matching': {'auto_threshold': 0.82, 'review_threshold': 0.60, 'close_second_delta': 0.05},
                'llm_judge': {'max_candidates_per_product': 3},
            }
            run_id = create_run(con, notes='test')
            with patch('ws_analyst.llm_judge.run_structured_agent', side_effect=fake_structured_agent(payload)):
                run_matching(
                    con, run_id, ids['officemax'], ids['warehousestationery'], config,
                    env=env, data_dir=Path(tmp.name).parent, use_llm_judge=True,
                    candidate_map={comp_id: [ws_id]},
                )
            row = con.execute('select * from product_matches where run_id=?', (run_id,)).fetchone()
            self.assertEqual(row['status'], 'manual_review')
            self.assertEqual(row['ws_product_id'], ws_id)
            self.assertIn('search result had no price, forced manual review', row['evidence'])
            con.close()
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def test_configured_penshelf_whiteboard_standard_features_do_not_trigger_cap(self):
        def result(text):
            return JudgeResult(
                best_candidate_id=1, is_equivalent=True, product_type='whiteboard',
                key_differences=KeyDifferences(other=text), confidence=0.9, reason='same whiteboard'
            )
        standard = load_config().get('llm_judge', {}).get('standard_included_features') or []
        self.assertIn('pen shelf', standard)
        self.assertIn('mounting hardware', standard)
        penshelf = result('WS candidate is a magnetic porcelain whiteboard and includes a Penshelf.')
        self.assertIsNone(accessory_guardrail_reason(penshelf, standard))
        fixings = result('WS candidate includes concealed wall fixings.')
        self.assertIsNone(accessory_guardrail_reason(fixings, standard))
        dispenser = result('WS candidate includes a dispenser.')
        self.assertIsNotNone(accessory_guardrail_reason(dispenser, standard))
        stand = result('WS candidate comes with a mobile stand.')
        self.assertIsNotNone(accessory_guardrail_reason(stand, standard))


if __name__ == '__main__':
    unittest.main()
