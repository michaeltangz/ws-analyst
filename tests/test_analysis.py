import sqlite3
import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.analysis import BriefProse, merged_promotion_pushes, normalize_category, render_deterministic_brief, seasonal, unit_label, validate_brief_format, validate_writer_prose_payload
from ws_analyst.db import create_run, init_db, insert_promotion, upsert_retailers


class AnalysisTests(unittest.TestCase):
    def test_seasonal_flags(self):
        self.assertIn('black_friday_christmas', seasonal(date(2026, 11, 28)))
        self.assertIn('back_to_school', seasonal(date(2026, 1, 20)))
        self.assertEqual(seasonal(date(2026, 3, 1)), [])

    def test_category_and_unit_normalization(self):
        self.assertEqual(normalize_category('Foldback clips', 'Metal Foldback Clip 15mm'), 'foldback clips')
        self.assertEqual(normalize_category('foldback clip', 'Metal Foldback Clip 50mm'), 'foldback clips')
        self.assertEqual(unit_label('foldback clips', 'item', 'unit'), '$/clip')
        self.assertEqual(unit_label('packaging tape', 'metre', 'unit'), '$/m')


    def test_writer_prose_rejects_numbers_and_tables(self):
        prose, errors = validate_writer_prose_payload({
            'summary': 'Competitor pricing is sharp.',
            'recommendations': ['Review clips', 'Check gaps', 'Resolve manual rows'],
        })
        self.assertIsNotNone(prose)
        self.assertEqual(errors, [])
        prose, errors = validate_writer_prose_payload({
            'summary': 'Prices are 13.0% off.',
            'recommendations': ['Review clips', 'Check gaps', 'Resolve manual rows'],
        })
        self.assertIsNone(prose)
        self.assertTrue(errors)

    def test_deterministic_promotion_table_uses_incl_gst_and_no_false_discount(self):
        analysis = {
            'week_of_label': '23 November 2026 (Pacific/Auckland; run date 28 November 2026)',
            'run_id': 18,
            'run_started_at_nz': '2026-11-28T18:21:31+13:00',
            'seasonal_flags': [],
            'accepted': 0,
            'trend_metrics': 'n/a',
            'hit_score': 'n/a',
            'promotion_pushes': [{
                'product': 'OfficeMax A4 card', 'competitor_url': 'https://example.com/a4',
                'regular_price': None, 'sale_price': 22.99, 'discount_percent': None,
                'promo_label': 'HOT PRICE',
            }],
            'deepest_discounts_this_week': [], 'categories': {}, 'price_gaps': [],
            'gaps_confirmed': [], 'gaps_possible': [], 'different_material_alternatives': [],
            'needs_checking': [],
        }
        prose = BriefProse(summary='Qualitative summary.', recommendations=['Review pricing.', 'Check gaps.', 'Resolve reviews.'])
        text = render_deterministic_brief(analysis, prose)
        self.assertIn('| [OfficeMax A4 card](https://example.com/a4) | HOT PRICE | $22.99 | n/a | n/a |', text)
        self.assertIn('none verified', text)
        self.assertEqual(validate_brief_format(text), [])

    def test_unlabelled_promotion_is_not_counted_as_pushed(self):
        con = sqlite3.connect(':memory:')
        con.row_factory = sqlite3.Row
        init_db(con)
        retailer = upsert_retailers(con, {'officemax': {'name': 'OfficeMax', 'website': 'https://www.officemax.co.nz', 'is_us': 0}})['officemax']
        run_id = create_run(con, 'test')
        page_id = con.execute('INSERT INTO pages_visited(run_id, retailer_id, url, visited_at) VALUES (?,?,?,?)', (run_id, retailer, 'https://example.com', 'now')).lastrowid
        insert_promotion(con, run_id, retailer, page_id, {'product_name': 'Unlabelled row', 'sale_price': 10.0, 'source_page_url': 'https://example.com', 'evidence_text': 'test'})
        pushes, deepest = merged_promotion_pushes(con)
        self.assertEqual(pushes, [])
        self.assertEqual(deepest, [])
        con.close()

    def test_brief_format_validation(self):
        valid = """# Title

## 1. What competitors are pushing
x
## 2. Where we are cheaper or dearer
x
## 3. Gaps in our range
x
## 4. Needs checking
x
## 5. Recommendations
1. **Manager suggestion — one** x
2. **Manager suggestion — two** x
3. **Manager suggestion — three** x
## 6. Evidence appendix
x
"""
        self.assertEqual(validate_brief_format(valid), [])
        self.assertTrue(validate_brief_format(valid.replace('## 4. Needs checking', '## 4. Missing')))
        self.assertTrue(validate_brief_format(valid.replace('1. **Manager suggestion', '- **Manager suggestion')))


if __name__ == '__main__':
    unittest.main()
