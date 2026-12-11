import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.db import connect, create_run, init_db, upsert_product, upsert_retailers, utc_now
from ws_analyst.matching import run_matching
from ws_analyst.review_memory import insert_match_review, latest_review_decisions


class ReviewMemoryTests(unittest.TestCase):
    def setup_db(self):
        tmp = tempfile.NamedTemporaryFile(suffix='.sqlite', delete=False)
        tmp.close()
        con = connect(Path(tmp.name)); init_db(con)
        ids = upsert_retailers(con, {
            'officemax': {'name': 'OfficeMax', 'website': 'https://om.example', 'is_us': False},
            'warehousestationery': {'name': 'Warehouse Stationery', 'website': 'https://ws.example', 'is_us': True},
        })
        return tmp, con, ids

    def test_seed_is_business_review_and_idempotent(self):
        tmp, con, ids = self.setup_db()
        try:
            row = con.execute('select * from match_reviews').fetchone()
            self.assertEqual((row['competitor_sku'], row['ws_sku']), ('2548674', 'W3068189'))
            self.assertEqual(row['decision'], 'accepted')
            self.assertEqual(row['reviewer'], 'business reviewer')
            self.assertEqual(row['review_date'], '2026-12-11')
            self.assertEqual(row['reason'], 'MT14: basically the same competing product')
            init_db(con)
            self.assertEqual(con.execute('select count(*) from match_reviews').fetchone()[0], 1)
            con.close()
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def test_accepted_planner_pair_carries_over_before_matching_and_llm(self):
        tmp, con, ids = self.setup_db()
        try:
            comp_id = upsert_product(con, ids['officemax'], {
                'product_url': 'https://om.example/planner-2548674',
                'name': 'OfficeMax Dated Year Planner Double Sided Laminated 990x700mm 2027',
                'sku': '2548674', 'price': 6.54, 'source': 'jsonld',
            })
            ws_id = upsert_product(con, ids['warehousestationery'], {
                'product_url': 'https://ws.example/p/ws-2027-wall-planner-1000x700mm/W3068189.html',
                'name': 'WS 2027 Wall Planner 1000x700mm',
                'sku': 'W3068189', 'price': 11.99, 'source': 'jsonld',
            })
            config = {
                'matching': {'auto_threshold': 0.82, 'review_threshold': 0.60, 'close_second_delta': 0.05},
                'llm_judge': {'max_candidates_per_product': 3},
            }
            run_id = create_run(con, notes='test')
            with patch('ws_analyst.llm_judge.judge_candidates') as judge:
                summary = run_matching(
                    con, run_id, ids['officemax'], ids['warehousestationery'], config,
                    competitor_product_ids={comp_id}, ws_product_ids=set(), use_llm_judge=True,
                    candidate_map={comp_id: []}, env={}, data_dir=Path(tmp.name).parent,
                )
            judge.assert_not_called()
            row = con.execute('select * from product_matches where run_id=?', (run_id,)).fetchone()
            self.assertEqual(row['status'], 'auto_matched')
            self.assertEqual(row['ws_product_id'], ws_id)
            self.assertIn('Persistent human review override', row['evidence'])
            self.assertIn('review_id=1', row['evidence'])
            self.assertIn('contextual only', row['evidence'])
            self.assertEqual(summary['auto_matched'], 1)
            con.close()
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def test_rejected_pair_is_removed_before_llm_and_latest_decision_wins(self):
        tmp, con, ids = self.setup_db()
        try:
            comp_id = upsert_product(con, ids['officemax'], {
                'product_url': 'https://om.example/tape-1', 'name': 'OfficeMax Packaging Tape 48mm x 100m Clear',
                'sku': 'C1', 'price': 5.0, 'source': 'jsonld',
            })
            ws_id = upsert_product(con, ids['warehousestationery'], {
                'product_url': 'https://ws.example/p/tape/W1.html', 'name': 'WS Packaging Tape Clear 48mm X 100m',
                'sku': 'W1', 'price': 6.0, 'source': 'jsonld', 'source_date': utc_now(),
            })
            insert_match_review(con, 'officemax', 'C1', 'W1', 'accepted', 'tester', '2026-12-01', 'initial')
            insert_match_review(con, 'officemax', 'C1', 'W1', 'rejected', 'tester', '2026-12-02', 'correction: not equivalent')
            latest = latest_review_decisions(con, 'officemax', 'C1')
            self.assertEqual(latest['W1']['decision'], 'rejected')
            config = {
                'matching': {'auto_threshold': 0.82, 'review_threshold': 0.60, 'close_second_delta': 0.05},
                'llm_judge': {'max_candidates_per_product': 3},
            }
            run_id = create_run(con, notes='test')
            with patch('ws_analyst.llm_judge.judge_candidates') as judge:
                run_matching(
                    con, run_id, ids['officemax'], ids['warehousestationery'], config,
                    competitor_product_ids={comp_id}, ws_product_ids={ws_id}, use_llm_judge=True,
                    candidate_map={comp_id: [ws_id]}, env={}, data_dir=Path(tmp.name).parent,
                )
            judge.assert_not_called()
            row = con.execute('select * from product_matches where run_id=?', (run_id,)).fetchone()
            self.assertIsNone(row['ws_product_id'])
            self.assertIn(row['status'], {'no_match', 'manual_review'})
            self.assertIn('excluded by persistent rejected review', row['evidence'])
            con.close()
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def test_accepted_pair_does_not_substitute_when_ws_sku_is_unresolved(self):
        tmp, con, ids = self.setup_db()
        try:
            comp_id = upsert_product(con, ids['officemax'], {
                'product_url': 'https://om.example/planner-2548674',
                'name': 'OfficeMax Dated Year Planner Double Sided Laminated 990x700mm 2027',
                'sku': '2548674', 'price': 6.54, 'source': 'jsonld',
            })
            unrelated_id = upsert_product(con, ids['warehousestationery'], {
                'product_url': 'https://ws.example/p/other/W999.html', 'name': 'WS 2027 Wall Planner 1000x700mm Flowers',
                'sku': 'W999', 'price': 11.99, 'source': 'jsonld',
            })
            config = {'matching': {'auto_threshold': 0.82, 'review_threshold': 0.60, 'close_second_delta': 0.05}}
            run_id = create_run(con, notes='test')
            run_matching(
                con, run_id, ids['officemax'], ids['warehousestationery'], config,
                competitor_product_ids={comp_id}, ws_product_ids={unrelated_id},
            )
            row = con.execute('select * from product_matches where run_id=?', (run_id,)).fetchone()
            self.assertEqual(row['status'], 'manual_review')
            self.assertIsNone(row['ws_product_id'])
            self.assertIn('rather than substituting another candidate', row['evidence'])
            con.close()
        finally:
            Path(tmp.name).unlink(missing_ok=True)


if __name__ == '__main__':
    unittest.main()
