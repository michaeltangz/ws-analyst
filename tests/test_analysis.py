import sqlite3
import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.analysis import BriefProse, CitedProseText, merged_promotion_pushes, normalize_category, render_deterministic_brief, seasonal, unit_label, validate_brief_content, validate_brief_format, validate_writer_prose_payload, writer_facts, deterministic_count_facts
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


    def writer_facts_fixture(self):
        return [
            {'id': 'PC1', 'type': 'pushed_cluster', 'wording_basis': 'whiteboards are the largest pushed cluster'},
            {'id': 'PO1', 'type': 'possible_gap', 'product': 'OfficeMax Memo Cube Refill', 'wording_basis': 'POSSIBLE GAP — NOT CONFIRMED'},
        ]

    def cited(self, text, *ids):
        return {'text': text, 'fact_ids': list(ids)}


    def test_writer_facts_have_ids_types_and_separate_gap_labels(self):
        facts = writer_facts({
            'promotion_pushes': [{'product': 'OfficeMax Acrylic Whiteboard', 'promo_label': 'Promo'}],
            'price_gaps': [], 'needs_checking': [], 'different_material_alternatives': [],
            'gaps_confirmed': [{'product': 'confirmed product', 'reason': 'same type rejected'}],
            'gaps_possible': [{'product': 'possible product', 'reason': 'unrelated items'}],
        })
        by_type = {}
        for fact in facts:
            self.assertIn('id', fact)
            self.assertIn('type', fact)
            self.assertIn('wording_basis', fact)
            by_type.setdefault(fact['type'], []).append(fact)
        self.assertIn('CONFIRMED GAP', by_type['confirmed_gap'][0]['wording_basis'])
        self.assertIn('POSSIBLE GAP — NOT CONFIRMED', by_type['possible_gap'][0]['wording_basis'])
        self.assertNotEqual(by_type['confirmed_gap'][0]['id'], by_type['possible_gap'][0]['id'])

    def test_deterministic_count_facts_include_totals_and_gap_categories(self):
        facts = deterministic_count_facts({
            'promotion_pushes': [{'product': 'x'}],
            'accepted': 1,
            'needs_checking': [{'product': 'OfficeMax Metal Foldback Clip'}],
            'gaps_confirmed': [
                {'product': 'OfficeMax Acrylic Whiteboard 900x600'},
                {'product': 'OfficeMax Shorthand Notebook'},
            ],
            'gaps_possible': [{'product': 'OfficeMax Memo Cube Refill'}],
            'different_material_alternatives': [],
        })
        wording = {f['scope']: f['wording_basis'] for f in facts}
        self.assertIn('exactly 2 confirmed gap products', wording['confirmed_gaps_total'])
        self.assertIn('exactly 1 confirmed gap in the shorthand notebooks category', wording['gaps_confirmed:shorthand notebooks'])
        self.assertIn('exactly 1 confirmed gap in the acrylic whiteboards category', wording['gaps_confirmed:acrylic whiteboards'])
        self.assertIn('exactly 1 possible gap in the memo cubes category', wording['gaps_possible:memo cubes'])
        self.assertTrue(all(f['id'].startswith('DC') for f in facts))

    def test_writer_prose_rejects_numbers_tables_and_unknown_fact_ids(self):
        facts = self.writer_facts_fixture()
        prose, errors = validate_writer_prose_payload({
            'summary_sentences': [self.cited('Whiteboards are the largest pushed cluster.', 'PC1')],
            'recommendations': [self.cited('Review clips.', 'PC1'), self.cited('Check gaps.', 'PO1'), self.cited('Resolve manual rows.', 'PC1')],
        }, facts)
        self.assertIsNotNone(prose)
        self.assertEqual(errors, [])
        prose, errors = validate_writer_prose_payload({
            'summary_sentences': [self.cited('Prices are 13.0% off.', 'PC1')],
            'recommendations': [self.cited('Review clips.', 'PC1'), self.cited('Check gaps.', 'PO1'), self.cited('Resolve manual rows.', 'PC1')],
        }, facts)
        self.assertIsNone(prose)
        self.assertTrue(errors)
        prose, errors = validate_writer_prose_payload({
            'summary_sentences': [self.cited('Whiteboards lead.', 'NOPE')],
            'recommendations': [self.cited('Review clips.', 'PC1'), self.cited('Check gaps.', 'PO1'), self.cited('Resolve manual rows.', 'PC1')],
        }, facts)
        self.assertIsNone(prose)
        self.assertIn('unknown fact_ids', errors[0])

    def price_gap_facts_fixture(self):
        return self.writer_facts_fixture() + [
            {'id': 'PG1', 'type': 'price_gap', 'direction': 'ws_dearer', 'product': 'OfficeMax Metal Foldback Clip 15mm Black/Silver, Box of 12', 'wording_basis': "Warehouse Stationery's listed price is dearer than OfficeMax"},
            {'id': 'PG2', 'type': 'price_gap', 'direction': 'ws_dearer', 'product': 'OfficeMax Medium Duty Packaging Tape 48mm x 100m Tan', 'wording_basis': "Warehouse Stationery's listed price is dearer than OfficeMax"},
        ]

    def prose_payload_with_summary(self, text):
        return {
            'summary_sentences': [self.cited(text, 'PG1', 'PG2')],
            'recommendations': [self.cited('Review clips.', 'PG1'), self.cited('Check gaps.', 'PO1'), self.cited('Resolve rows.', 'PC1')],
        }

    def test_price_direction_check_rejects_heldout_undercuts_claim(self):
        prose, errors = validate_writer_prose_payload(
            self.prose_payload_with_summary('Warehouse Stationery undercuts OfficeMax on accepted foldback clip and packaging tape comparisons.'),
            self.price_gap_facts_fixture(),
        )
        self.assertIsNone(prose)
        self.assertTrue(any('PG1' in error and 'ws_dearer' in error for error in errors), errors)
        self.assertTrue(any('undercuts officeMax'.lower() in error.lower() or 'undercuts officemax' in error.lower() for error in errors), errors)

    def test_price_direction_check_recognises_wsl_abbreviation(self):
        prose, errors = validate_writer_prose_payload(
            self.prose_payload_with_summary('WSL undercuts OfficeMax on accepted foldback clip and packaging tape comparisons.'),
            self.price_gap_facts_fixture(),
        )
        self.assertIsNone(prose)
        self.assertTrue(any('PG1' in error for error in errors), errors)

    def test_price_gap_section_uses_wsl_not_ws_abbreviation(self):
        from ws_analyst.analysis import render_price_gap_section
        text = render_price_gap_section({
            'categories': {'foldback clips': {'$/clip': {'rows': 1, 'ws_cheaper': 0, 'ws_dearer': 1, 'equal': 0, 'signed_mean_delta': 1, 'mean_pct_delta': 2}}},
            'price_gaps': [{
                'product': 'clip', 'ws_candidate': 'candidate', 'direction': 'ws_dearer',
                'unit_label': '$/clip', 'delta': 1, 'pct_delta': 2, 'evidence': {},
            }],
        })
        self.assertIn('WSL price findings', text)
        self.assertIn('WS dearer', text)
        self.assertIn('<summary>Method detail</summary>', text)


    def test_manager_price_gap_table_uses_plain_money_and_shelf_comparison(self):
        from ws_analyst.analysis import render_manager_overview, render_price_gap_section
        analysis = {
            'campaign_capture_summaries': [],
            'categories': {'packaging tape': {'$/m': {'rows': 1, 'ws_cheaper': 0, 'ws_dearer': 1, 'equal': 0, 'signed_mean_delta': 0.0087, 'mean_pct_delta': 15.48}}},
            'price_gaps': [{
                'product': 'OfficeMax Medium Duty Packaging Tape 48mm x 100m Clear', 'ws_candidate': 'WS Packaging Tape Clear',
                'category': 'packaging tape', 'direction': 'ws_dearer', 'unit_label': '$/m', 'delta': 0.0087, 'pct_delta': 15.48,
                'competitor_price_incl_gst': 5.62, 'ws_price_incl_gst': 6.49,
                'multi_buy_text': 'Multi Buy 6+ $4.01 inc GST / $3.49 ex GST each', 'evidence': {},
            }],
        }
        overview = render_manager_overview(analysis)
        self.assertIn('WS is 15.5% dearer', overview)
        self.assertIn('$6.49 inc GST vs $5.62 inc GST', overview)
        self.assertIn("6+ multi-buy price is $4.01 inc GST each", overview)
        self.assertIn('Suggested checks', overview)
        section = render_price_gap_section(analysis)
        self.assertIn('| Category | Products | Result | Typical gap |', section)
        self.assertIn('1 product', section)
        self.assertIn('WS $6.49 inc GST vs OfficeMax $5.62 inc GST', section)
        self.assertNotIn('signed mean Δ', section)

    def test_price_direction_check_accepts_matching_direction_and_negation(self):
        facts = self.price_gap_facts_fixture()
        prose, errors = validate_writer_prose_payload(
            self.prose_payload_with_summary("Warehouse Stationery's listed price is dearer than OfficeMax on accepted foldback clip and packaging tape comparisons."),
            facts,
        )
        self.assertIsNotNone(prose)
        self.assertEqual(errors, [])
        prose, errors = validate_writer_prose_payload(
            self.prose_payload_with_summary('Warehouse Stationery is not cheaper than OfficeMax for foldback clips.'),
            facts,
        )
        self.assertIsNotNone(prose)
        self.assertEqual(errors, [])

    def test_price_direction_check_catches_subject_inversions_and_lower_higher_price(self):
        facts = self.price_gap_facts_fixture()
        for text in (
            'Warehouse Stationery beats OfficeMax on packaging tape price.',
            'Warehouse Stationery offers the lower price for packaging tape.',
            "Warehouse Stationery's price is lower for packaging tape.",
        ):
            prose, errors = validate_writer_prose_payload(self.prose_payload_with_summary(text), facts)
            self.assertIsNone(prose, text)
            self.assertTrue(any('PG2' in error for error in errors), (text, errors))
        for text in (
            'OfficeMax beats Warehouse Stationery on packaging tape price.',
            'OfficeMax offers the lower price for packaging tape.',
            "Warehouse Stationery's price is higher for packaging tape.",
        ):
            prose, errors = validate_writer_prose_payload(self.prose_payload_with_summary(text), facts)
            self.assertIsNotNone(prose, text)
            self.assertEqual(errors, [])

    def test_possible_gap_cannot_be_called_confirmed(self):
        facts = self.writer_facts_fixture()
        prose, errors = validate_writer_prose_payload({
            'summary_sentences': [self.cited('The memo cube refill is a confirmed gap.', 'PO1')],
            'recommendations': [self.cited('Review clips.', 'PC1'), self.cited('Check gaps.', 'PO1'), self.cited('Resolve rows.', 'PC1')],
        }, facts)
        self.assertIsNone(prose)
        self.assertTrue(any('possible_gap' in e for e in errors))
        prose, errors = validate_writer_prose_payload({
            'summary_sentences': [self.cited('The memo cube refill is a possible gap, not confirmed.', 'PO1')],
            'recommendations': [self.cited('Review clips.', 'PC1'), self.cited('Check gaps.', 'PO1'), self.cited('Resolve rows.', 'PC1')],
        }, facts)
        self.assertIsNotNone(prose)
        self.assertEqual(errors, [])

    def test_run46_pushed_item_validation_uses_only_promoted_product_rows(self):
        text = (Path(__file__).parent / 'fixtures' / 'run46_weekly_brief_invalid.md').read_text(encoding='utf-8')
        rows = [
            ('OfficeMax Memo Cube Refill 97x97mm Half Size Pastel Colours', 4.82, 'https://www.officemax.co.nz/Office-Products/Sticky-Notes-Flags-Tabs/Sticky-Notes/OfficeMax-Memo-Cube-Refill-97x97mm-Half-Size-Pastel-Colours-2218550'),
            ('OfficeMax Metal Foldback Clip 15mm Black/Silver, Box of 12', 1.94, 'https://www.officemax.co.nz/Office-Products/Clips-Rubber-Bands/Fasteners/OfficeMax-Foldback-Clips-15mm-Box-of-12-1294059'),
            ('OfficeMax Porcelain Whiteboard Magnetic 900 x 1200mm', 243.79, 'https://www.officemax.co.nz/Office-Products/Whiteboards-Meeting-Supplies/Porcelain-Whiteboards/OfficeMax-Porcelain-Magnetic-Whiteboard-915x1200mm-1457160'),
            ('Dilmah Premium Tagless Tea Bags, Box of 200', 18.39, 'https://www.officemax.co.nz/Cafe-Catering-Supplies/Tea/Black-Tea/Dilmah-Premium-Tagless-Tea-Bags-Box-of-200-2259486'),
            ("Griffin's Chocolate Thins Biscuits 180g", 4.82, 'https://www.officemax.co.nz/Cafe-Catering-Supplies/Food-Snacks/Sweet-Biscuits/Griffins-Chocolate-Thins-Biscuits-180g-2559803'),
            ('Livi Impressa Ultra Premium Slimfold Hand Towels 2 Ply 3355 200 Sheets, Carton of 16 Packs', 78.76, 'https://www.officemax.co.nz/Cleaning-Hygiene-Supplies/Bathroom-Supplies/Paper-Hand-Towels/Livi-Impressa-Ultra-Premium-Slimfold-Hand-Towels-2-Ply-3350-Carton-of-16-2534282'),
        ]
        analysis = {
            'week_of_label': '7 December 2026 (Pacific/Auckland; run date 10 December 2026)',
            'promotion_pushes': [
                {'product': product, 'sale_price': price, 'competitor_url': url, 'item_type': 'product'}
                for product, price, url in rows
            ],
            'deepest_discounts_this_week': [],
            'different_material_alternatives': [],
            'needs_checking': [],
        }
        self.assertEqual(validate_brief_content(text, analysis), [])

        corrupted = text.replace('| Promo | $4.82 |', '| Promo | $9.99 |', 1)
        errors = validate_brief_content(corrupted, analysis)
        self.assertTrue(any('wrong pushed-item price for OfficeMax Memo Cube Refill' in error for error in errors), errors)

    def test_deterministic_promotion_table_uses_inc_gst_and_no_false_discount(self):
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
        prose = BriefProse(summary_sentences=[CitedProseText(text='Qualitative summary.', fact_ids=['PC1'])], recommendations=[CitedProseText(text='Review pricing.', fact_ids=['PG1']), CitedProseText(text='Check gaps.', fact_ids=['CG1']), CitedProseText(text='Resolve reviews.', fact_ids=['NC1'])])
        text = render_deterministic_brief(analysis, prose)
        self.assertIn('| promotions page | n/a | [OfficeMax A4 card](https://example.com/a4) | HOT PRICE | n/a | $22.99 inc GST |', text)
        self.assertIn('Current price inc GST', text)
        self.assertIn('Was/% off columns are omitted', text)
        self.assertIn('none verified', text)
        self.assertEqual(validate_brief_format(text), [])

    def test_campaign_and_product_sections_are_split_and_internal_codes_hidden(self):
        analysis = {
            'week_of_label': '30 November 2026 (Pacific/Auckland; run date 6 December 2026)',
            'run_id': 42,
            'run_started_at_nz': '2026-12-06T09:00:00+13:00',
            'seasonal_flags': [], 'accepted': 0, 'trend_metrics': 'n/a', 'hit_score': 'n/a',
            'excluded_navigation_tile_count': 6,
            'promotion_pushes': [
                {'product': 'OfficeMax Z product', 'competitor_url': 'https://example.com/z', 'sale_price': 9.0, 'promo_label': 'Promo', 'surface': 'promotions_page', 'position_index': 2, 'item_type': 'product'},
                {'product': 'BUY 2+ (identical) and SAVE on selected Diaries, Calendars and Planners. Shop now!', 'competitor_url': 'https://example.com/diaries', 'surface': 'homepage_tile', 'position_index': 5, 'item_type': 'campaign', 'target_type': 'search_or_campaign'},
                {'product': 'OfficeMax A product', 'competitor_url': 'https://example.com/a', 'sale_price': 8.0, 'promo_label': 'Promo', 'surface': 'promotions_page', 'position_index': 1, 'item_type': 'product'},
            ],
            'deepest_discounts_this_week': [], 'categories': {}, 'price_gaps': [],
            'gaps_confirmed': [], 'gaps_possible': [], 'different_material_alternatives': [], 'needs_checking': [],
        }
        prose = BriefProse(summary_sentences=[CitedProseText(text='Qualitative summary.', fact_ids=['PC1'])], recommendations=[CitedProseText(text='Review pricing.', fact_ids=['PG1']), CitedProseText(text='Check gaps.', fact_ids=['CG1']), CitedProseText(text='Resolve reviews.', fact_ids=['NC1'])])
        text = render_deterministic_brief(analysis, prose)
        self.assertIn('### 1a. Campaigns', text)
        self.assertIn('### 1b. Promoted products', text)
        self.assertIn('Diaries, calendars & planners – Buy 2+ save', text)
        self.assertNotIn('unknown cluster', text.lower())
        self.assertNotIn('hptile', text.lower())
        self.assertLess(text.index('OfficeMax A product'), text.index('OfficeMax Z product'))
        self.assertIn('excluded navigation/category tiles: 6', text)
        self.assertIn('`data/run_42/officemax/`', text)

    def test_outside_range_gap_fact_cannot_support_recommendation(self):
        facts = self.writer_facts_fixture() + [
            {'id': 'CG1', 'type': 'confirmed_gap', 'range_scope': 'outside_our_range', 'wording_basis': 'CONFIRMED GAP outside our range'}
        ]
        prose, errors = validate_writer_prose_payload({
            'summary_sentences': [self.cited('The cup range is outside our range.', 'CG1')],
            'recommendations': [self.cited('Source these cups.', 'CG1'), self.cited('Check gaps.', 'PO1'), self.cited('Resolve rows.', 'PC1')],
        }, facts)
        self.assertIsNone(prose)
        self.assertTrue(any('outside-our-range' in error for error in errors), errors)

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
