import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.db import connect, create_run, init_db, upsert_product, upsert_retailers, utc_now
from ws_analyst.llm_judge import JudgeResult
from ws_analyst.ontology import compare_products, classify_product, seed_ontology_v0
from ws_analyst.matching import run_matching


def fake_agent_factory(payload):
    def fake(con, **kwargs):
        output = JudgeResult.model_validate(payload)
        usage = {'input': 10, 'output': 5, 'cache_read': 0, 'cache_write': 0, 'reasoning': 0, 'requests': 1}
        return output, usage, 0.0, 'input', 'output'
    return fake


class OntologyTests(unittest.TestCase):
    def test_v0_seed_schema_and_pack_count_rule(self):
        tmp = tempfile.NamedTemporaryFile(suffix='.sqlite', delete=False)
        tmp.close()
        try:
            con = connect(Path(tmp.name)); init_db(con)
            seed_ontology_v0(con)
            self.assertEqual(con.execute(
                "select count(*) from ontology_categories c join ontology_versions v on v.id=c.version_id where v.version='ontology_v0'"
            ).fetchone()[0], 4)
            self.assertEqual(con.execute(
                "select count(*) from ontology_categories c join ontology_versions v on v.id=c.version_id where v.version='ontology_v1'"
            ).fetchone()[0], 5)
            rows = con.execute(
                """
                select c.name,a.name,a.comparison_rule from ontology_attributes a
                join ontology_categories c on c.id=a.category_id
                where a.name='pack_count'
                """
            ).fetchall()
            self.assertEqual({(r[0], r[2]) for r in rows}, {('packaging_tape', 'note_only'), ('coloured_cardstock', 'note_only')})
            con.close()
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def test_memo_colour_family_inference_and_strict_colour_gap(self):
        catalog = [
            'ws memo cube refill half size multi coloured',
            'ws memo cube refill full size pastel colour multi coloured',
        ]
        half = classify_product(catalog[0], catalog)
        self.assertEqual(half.attributes['colour_scheme'], 'pastel')
        accepted = compare_products(
            'OfficeMax Memo Cube Refill 97x97mm Half Size Pastel Colours', catalog[0], catalog
        )
        self.assertEqual(accepted.status, 'compatible')
        complete = compare_products(
            'OfficeMax Memo Cube Holder Complete 97x97mm Full Size Pastel Colours',
            'ws memo cube full size complete multi coloured', catalog
        )
        self.assertEqual(complete.status, 'incompatible')
        self.assertIn('colour_scheme differs: pastel vs assorted_unspecified', complete.reasons)

    def test_pack_count_difference_is_not_rejected_but_unit_price_note_recorded(self):
        comparison = compare_products(
            'OfficeMax Medium Duty Packaging Tape 48mm x 100m Clear',
            'ws packaging tape clear 48mm x 100m 6 pack',
        )
        self.assertEqual(comparison.status, 'compatible')
        self.assertIn('pack_count differs: 1 vs 6; compare unit price', comparison.notes)

    def test_cardstock_gsm_strict_and_pack_count_not_strict(self):
        comparison = compare_products(
            'OfficeMax A3 200gsm 10 Assorted Colours Premium Coloured Card Paper, Pack of 100',
            'Uniti Value Cardstock 220gsm Brights 12 Pack A3',
        )
        self.assertEqual(comparison.status, 'incompatible')
        self.assertTrue(any(reason.startswith('gsm differs') for reason in comparison.reasons))
        self.assertIn('pack_count differs: 100 vs 12; compare unit price', comparison.notes)

    def setup_match(self, comp_name, candidates):
        tmp = tempfile.NamedTemporaryFile(suffix='.sqlite', delete=False)
        tmp.close()
        con = connect(Path(tmp.name)); init_db(con)
        ids = upsert_retailers(con, {
            'officemax': {'name': 'OfficeMax', 'website': 'https://comp.example', 'is_us': False},
            'warehousestationery': {'name': 'Warehouse Stationery', 'website': 'https://ws.example', 'is_us': True},
        })
        comp_id = upsert_product(con, ids['officemax'], {
            'product_url': 'https://comp.example/item', 'name': comp_name,
            'brand': 'OFFICEMAX', 'price': 10.0, 'source': 'jsonld'
        })
        ws_ids = []
        for index, name in enumerate(candidates):
            ws_ids.append(upsert_product(con, ids['warehousestationery'], {
                'product_url': f'https://ws.example/item-{index}', 'name': name,
                'brand': 'WS', 'price': 10.0, 'source': 'search', 'source_date': utc_now()
            }))
        config = {
            'matching': {'auto_threshold': 0.82, 'review_threshold': 0.60, 'close_second_delta': 0.05},
            'llm_judge': {'max_candidates_per_product': 3},
        }
        env = {'OPENROUTER_BASE_URL': 'https://example.invalid', 'OPENROUTER_API_KEY': 'x', 'OPENROUTER_MODEL': 'model'}
        run_id = create_run(con, notes='test')
        return tmp, con, ids, comp_id, ws_ids, config, env, run_id

    def test_memo_colour_gap_rejected_before_llm(self):
        tmp, con, ids, comp_id, ws_ids, config, env, run_id = self.setup_match(
            'OfficeMax Memo Cube Holder Complete 97x97mm Full Size Pastel Colours',
            ['ws memo cube full size complete multi coloured', 'zealand 8 cube cubby white white'],
        )
        try:
            with patch('ws_analyst.llm_judge.run_structured_agent') as agent:
                summary = run_matching(
                    con, run_id, ids['officemax'], ids['warehousestationery'], config,
                    ws_product_ids=set(ws_ids), env=env, data_dir=Path(tmp.name).parent,
                    use_llm_judge=True, candidate_map={comp_id: ws_ids},
                )
            agent.assert_not_called()
            row = con.execute('select * from product_matches where run_id=?', (run_id,)).fetchone()
            self.assertEqual(row['status'], 'no_match')
            self.assertIn('ontology guard', row['evidence'])
            self.assertIn('colour_scheme differs', row['evidence'])
            self.assertEqual(summary['ontology_rejected'], 1)
            con.close()
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def test_judge_uses_catalog_wide_memo_family_colour_inference(self):
        tmp, con, ids, comp_id, ws_ids, config, env, run_id = self.setup_match(
            'OfficeMax Memo Cube Refill 97x97mm Half Size Pastel Colours',
            [
                'ws memo cube refill half size multi coloured',
                'ws memo cube refill full size pastel colour multi coloured',
            ],
        )
        try:
            captured = []
            def fake(con, **kwargs):
                captured.append(kwargs)
                output = JudgeResult.model_validate({
                    'best_candidate_id': ws_ids[0], 'is_equivalent': True, 'product_type': 'memo cube refill',
                    'key_differences': {'size': 'same'}, 'confidence': 0.9, 'reason': 'same half refill',
                })
                usage = {'input': 10, 'output': 5, 'cache_read': 0, 'cache_write': 0, 'reasoning': 0, 'requests': 1}
                return output, usage, 0.0, 'input', 'output'
            with patch('ws_analyst.llm_judge.run_structured_agent', side_effect=fake):
                run_matching(
                    con, run_id, ids['officemax'], ids['warehousestationery'], config,
                    ws_product_ids=set(ws_ids), env=env, data_dir=Path(tmp.name).parent,
                    use_llm_judge=True, candidate_map={comp_id: ws_ids},
                )
            candidates = captured[0]['input_payload']['candidates']
            self.assertEqual(len(candidates), 1)
            attrs = candidates[0]['ontology_attributes']['attributes']
            self.assertEqual(attrs['colour_scheme'], 'pastel')
            con.close()
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def test_wall_planner_mt14_size_rule_is_tuning_only_validation(self):
        comp = 'OfficeMax Dated Year Planner Double Sided Laminated 990x700mm 2027'
        close = compare_products(comp, 'ws 2027 wall planner 1000x700mm')
        self.assertEqual(close.category, 'wall_planner')
        self.assertEqual(close.status, 'compatible')
        self.assertEqual(close.reasons, [])
        self.assertIn('lamination', close.unknowns)
        wrong_large = compare_products(comp, 'ws 2027 wall planner laminated 700x500mm leaves')
        self.assertEqual(wrong_large.status, 'incompatible')
        self.assertTrue(any('more than 2%' in reason for reason in wrong_large.reasons))
        wrong_small = compare_products(comp, 'ws 2027 wall planner 420x297mm')
        self.assertEqual(wrong_small.status, 'incompatible')

    def test_wall_planner_two_percent_boundary(self):
        comp = 'OfficeMax Dated Year Planner 990x700mm 2027'
        self.assertNotEqual(
            compare_products(comp, 'ws 2027 wall planner 1009x714mm').status,
            'incompatible',
        )
        self.assertEqual(
            compare_products(comp, 'ws 2027 wall planner 1011x715mm').status,
            'incompatible',
        )

    def test_frozen_heldout_set_has_no_wall_planner_evidence(self):
        with open(Path(__file__).parents[1] / 'data' / 'manual' / 'matcher_truth_labelling_sample.csv', encoding='utf-8', newline='') as fh:
            rows = list(csv.DictReader(fh))
        held_out = {'MT02', 'MT05', 'MT06', 'MT10', 'MT11', 'MT12', 'MT13', 'MT18', 'MT21', 'MT22', 'MT24', 'MT25'}
        planner_rows = []
        for row in rows:
            if row['sample_id'] not in held_out:
                continue
            text = ' '.join(
                [row['competitor_product'], row['label_correct_ws_product_name']]
                + [row.get(f'cand{i}_name', '') for i in range(1, 6)]
            ).lower()
            if 'planner' in text:
                planner_rows.append(row['sample_id'])
        self.assertEqual(planner_rows, [])

    def run_whiteboard_case(self, candidates, payload, comp_name='OfficeMax Acrylic Whiteboard Magnetic 900 x 600mm'):
        tmp, con, ids, comp_id, ws_ids, config, env, run_id = self.setup_match(
            comp_name, candidates
        )
        try:
            with patch('ws_analyst.llm_judge.run_structured_agent', side_effect=fake_agent_factory(payload(ws_ids))):
                run_matching(
                    con, run_id, ids['officemax'], ids['warehousestationery'], config,
                    ws_product_ids=set(ws_ids), env=env, data_dir=Path(tmp.name).parent,
                    use_llm_judge=True, candidate_map={comp_id: ws_ids},
                )
            row = dict(con.execute('select * from product_matches where run_id=?', (run_id,)).fetchone())
            row['ws_names'] = candidates
            row['ws_ids'] = ws_ids
            con.close()
            return row
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def test_material_alternative_is_manual_even_at_high_confidence(self):
        porcelain_name = 'Boyd Visuals Porcelain Whiteboard 900 x 600mm'
        row = self.run_whiteboard_case(
            [porcelain_name],
            lambda ids: {
                'best_candidate_id': ids[0], 'is_equivalent': True, 'product_type': 'whiteboard',
                'key_differences': {'size': 'same'}, 'confidence': 0.98, 'reason': 'same size whiteboard',
            },
        )
        self.assertEqual(row['status'], 'manual_review')
        self.assertEqual(row['ws_product_id'], row['ws_ids'][0])
        self.assertIn('ontology material alternative', row['evidence'])
        self.assertEqual(row['ontology_status'], 'alternative')


    def test_run42_acrylic_900x600_porcelain_candidate_never_auto_matches(self):
        porcelain_name = 'Boyd Visuals Porcelain Whiteboard 900 x 600mm'
        row = self.run_whiteboard_case(
            [porcelain_name],
            lambda ids: {
                'best_candidate_id': ids[0], 'is_equivalent': True, 'product_type': 'whiteboard',
                'key_differences': {'material': 'unspecified'}, 'confidence': 0.85,
                'reason': 'surface material unspecified, treated as equivalent',
            },
            comp_name='OfficeMax Acrylic Whiteboard Magnetic 900 x 600mm',
        )
        self.assertEqual(row['status'], 'manual_review')
        self.assertEqual(row['confidence'], 0.85)
        self.assertEqual(row['ontology_status'], 'alternative')
        self.assertEqual(row['ontology_material_alternative'], 1)
        self.assertIn('explicit surface-material mismatch: acrylic vs porcelain', row['evidence'])

    def test_run42_acrylic_1200x900_porcelain_candidate_never_auto_matches(self):
        porcelain_name = 'Boyd Visuals Porcelain Whiteboard 900 x 1200mm'
        row = self.run_whiteboard_case(
            [porcelain_name],
            lambda ids: {
                'best_candidate_id': ids[0], 'is_equivalent': True, 'product_type': 'whiteboard',
                'key_differences': {'material': 'unspecified'}, 'confidence': 0.80,
                'reason': 'surface material unspecified, treated as equivalent',
            },
            comp_name='OfficeMax Acrylic Whiteboard Magnetic 1200 x 900mm',
        )
        self.assertEqual(row['status'], 'manual_review')
        self.assertEqual(row['confidence'], 0.80)
        self.assertEqual(row['ontology_status'], 'alternative')
        self.assertEqual(row['ontology_material_alternative'], 1)
        self.assertIn('explicit surface-material mismatch: acrylic vs porcelain', row['evidence'])

    def test_llm_rejection_falls_back_to_material_alternative_manual_review(self):
        porcelain_name = 'Boyd Visuals Porcelain Whiteboard 900 x 600mm'
        row = self.run_whiteboard_case(
            [porcelain_name],
            lambda ids: {
                'best_candidate_id': None, 'is_equivalent': False, 'product_type': 'whiteboard',
                'key_differences': {'material': 'acrylic versus porcelain'}, 'confidence': 0.9,
                'reason': 'surface material differs',
            },
        )
        self.assertEqual(row['status'], 'manual_review')
        self.assertEqual(row['ws_product_id'], row['ws_ids'][0])
        self.assertIn('Ontology material alternative requires manual review', row['evidence'])

    def test_explicit_material_alternative_preferred_over_unspecified_surface(self):
        aluminiumish = 'WS Aluminium Magnetic Whiteboard 600 x 900mm'
        porcelain = 'Boyd Visuals Porcelain Whiteboard 900 x 600mm'
        row = self.run_whiteboard_case(
            [aluminiumish, porcelain],
            lambda ids: {
                'best_candidate_id': ids[0], 'is_equivalent': True, 'product_type': 'whiteboard',
                'key_differences': {'size': 'same'}, 'confidence': 0.9, 'reason': 'same size whiteboard',
            },
        )
        self.assertEqual(row['status'], 'manual_review')
        self.assertEqual(row['ws_product_id'], row['ws_ids'][1])
        self.assertEqual(row['ontology_status'], 'alternative')

    def test_material_fallback_does_not_displace_exact_material_candidate(self):
        tmp, con, ids, comp_id, ws_ids, config, env, run_id = self.setup_match(
            'OfficeMax Porcelain Whiteboard Magnetic 900 x 600mm',
            [
                'Boyd Visuals Porcelain Whiteboard 900 x 600mm',
                'Boyd Visuals Lacquered Whiteboard 600 x 900mm',
            ],
        )
        try:
            payload = {
                'best_candidate_id': None, 'is_equivalent': False, 'product_type': 'whiteboard',
                'key_differences': {'other': 'uncertain'}, 'confidence': 0.8, 'reason': 'uncertain equivalence',
            }
            with patch('ws_analyst.llm_judge.run_structured_agent', side_effect=fake_agent_factory(payload)):
                run_matching(
                    con, run_id, ids['officemax'], ids['warehousestationery'], config,
                    ws_product_ids=set(ws_ids), env=env, data_dir=Path(tmp.name).parent,
                    use_llm_judge=True, candidate_map={comp_id: ws_ids},
                )
            row = dict(con.execute('select * from product_matches where run_id=?', (run_id,)).fetchone())
            self.assertEqual(row['status'], 'no_match')
            self.assertIsNone(row['ws_product_id'])
            con.close()
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def test_tape_pack_difference_can_auto_match(self):
        tmp, con, ids, comp_id, ws_ids, config, env, run_id = self.setup_match(
            'OfficeMax Medium Duty Packaging Tape 48mm x 100m Clear',
            ['ws packaging tape clear 48mm x 100m 6 pack'],
        )
        try:
            payload = {
                'best_candidate_id': ws_ids[0], 'is_equivalent': True, 'product_type': 'packaging tape',
                'key_differences': {'pack': 'single versus six pack'}, 'confidence': 0.95, 'reason': 'same tape dimensions and colour',
            }
            with patch('ws_analyst.llm_judge.run_structured_agent', side_effect=fake_agent_factory(payload)):
                run_matching(
                    con, run_id, ids['officemax'], ids['warehousestationery'], config,
                    ws_product_ids=set(ws_ids), env=env, data_dir=Path(tmp.name).parent,
                    use_llm_judge=True, candidate_map={comp_id: ws_ids},
                )
            row = dict(con.execute('select * from product_matches where run_id=?', (run_id,)).fetchone())
            self.assertEqual(row['status'], 'auto_matched')
            self.assertIn('pack_count differs', row['evidence'])
            self.assertEqual(row['ontology_status'], 'compatible')
            con.close()
        finally:
            Path(tmp.name).unlink(missing_ok=True)


if __name__ == '__main__':
    unittest.main()
