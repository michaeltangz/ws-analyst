import csv
import html as html_module
import json
import re
import sqlite3
import unittest
from pathlib import Path

from ws_analyst.analysis import analyze
from ws_analyst.full_report import CSV_COLUMNS, product_rows


ROOT = Path(__file__).resolve().parents[1]
REPORT_DIR = ROOT / 'data' / 'reports' / 'run_46'


class FullReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (REPORT_DIR / 'weekly_brief_full.html').read_text(encoding='utf-8')
        cls.unescaped_html = html_module.unescape(cls.html)
        cls.markdown = (REPORT_DIR / 'weekly_brief.md').read_text(encoding='utf-8')
        con = sqlite3.connect(f'file:{ROOT / "data" / "ws_analyst.sqlite"}?mode=ro', uri=True)
        con.row_factory = sqlite3.Row
        cls.analysis = analyze(con, 46, persist=False)
        cls.promoted_count = len(product_rows(cls.analysis))

    def test_every_markdown_table_row_is_present_in_html(self):
        rows = [line for line in self.markdown.splitlines() if line.startswith('|') and not re.match(r'^\|\s*-', line)]
        missing = [row for row in rows if row not in self.unescaped_html]
        self.assertEqual([], missing[:3])
        self.assertGreaterEqual(len(rows), 150)

    def test_displayed_counts_match_analysis_facts(self):
        facts_json = self.html.split('<script type="application/json" id="facts">', 1)[1].split('</script>', 1)[0]
        facts = json.loads(facts_json)
        counts = facts['counts']
        self.assertEqual(counts['promoted_products'], self.promoted_count)
        self.assertEqual(counts['accepted_comparisons'], len(self.analysis['price_gaps']))
        self.assertEqual(counts['confirmed_range_gaps'], len(self.analysis['gaps_confirmed']))
        self.assertEqual(counts['possible_gaps'], len(self.analysis['gaps_possible']))
        self.assertEqual(counts['needs_checking'], len(self.analysis['needs_checking']))
        self.assertIn(f'Confirmed range gaps total <strong>{len(self.analysis["gaps_confirmed"])}</strong>', self.html)

    def test_csv_header_and_row_count_match_promoted_products(self):
        with (REPORT_DIR / 'report_products.csv').open(encoding='utf-8', newline='') as fh:
            reader = csv.DictReader(fh)
            rows = list(reader)
        self.assertEqual(reader.fieldnames, CSV_COLUMNS)
        self.assertEqual(len(rows), self.promoted_count)
        self.assertEqual(len(rows), 117)
        statuses = {row['match_status'] for row in rows}
        self.assertTrue({'accepted', 'needs_checking', 'confirmed_gap', 'possible_gap', 'not_compared'} <= statuses)
        self.assertTrue(all(row['sku'] for row in rows))
        self.assertNotIn('shelf price', {row['unit'] for row in rows})
        tape = next(row for row in rows if row['position'] == '1' and 'Packaging Tape' in row['product_name'])
        self.assertEqual(tape['unit'], 'm')
        self.assertEqual(tape['unit_price'], '0.0562')
        self.assertEqual(tape['ws_unit_price'], '0.0649')
        self.assertFalse(any(row['match_status'] == 'accepted' and not row['unit_price'] for row in rows))
        memo = next(row for row in rows if row['match_status'] == 'accepted' and 'Memo Cube Refill 97x97mm Half' in row['product_name'])
        self.assertEqual((memo['unit_price'], memo['unit']), ('4.82', 'item'))

    def test_no_external_assets_are_loaded(self):
        self.assertNotRegex(self.html, r'<script[^>]+src=')
        self.assertNotRegex(self.html, r'<link[^>]+stylesheet')
        self.assertNotRegex(self.html, r'<img[^>]+src=["\']https?://')
        self.assertNotIn('@import', self.html)
        self.assertIn('data:image/jpeg;base64,', self.html)

    def test_price_comparison_unit_prices_have_explicit_units(self):
        section = self.html.split('Accepted price comparisons — shelf and unit prices', 1)[1].split('<section', 1)[0]
        self.assertIn('OfficeMax unit price', section)
        self.assertIn('WS unit price', section)
        self.assertIn('$0.06/m', section)
        self.assertIn('$0.16/clip', section)
        self.assertIn('$5.62 inc GST', section)
        self.assertIn('$6.49 inc GST', section)

    def test_compared_pairs_render_as_link_preview_cards_with_placeholders(self):
        section = self.html.split('Compared product pairs', 1)[1].split('Accepted price comparisons', 1)[0]
        self.assertEqual(section.count('<div class="pair-grid">'), 27)
        self.assertEqual(section.count('class="product-link-card"'), 54)
        self.assertEqual(section.count('pair-thumb-empty'), 54)
        self.assertIn('retailer-badge om-badge', section)
        self.assertIn('retailer-badge ws-badge', section)
        self.assertIn('Accepted comparison', section)
        self.assertIn('Needs checking', section)
        self.assertIn('officemax.co.nz/…/', section)
        self.assertIn('warehousestationery.co.nz/…/', section)
        self.assertNotRegex(section, r'background-image:url\(["\']?https?://')
        facts_json = self.html.split('<script type="application/json" id="facts">', 1)[1].split('</script>', 1)[0]
        card_facts = json.loads(facts_json)['compared_pair_cards']
        self.assertEqual(card_facts['pairs'], 27)
        self.assertEqual(card_facts['placeholder_thumbnails'], 54)
        self.assertEqual(card_facts['cached_thumbnails'], 0)
        self.assertEqual(card_facts['image_requests_this_run'], 0)
        self.assertIn('Image download attempts in this run: 0', section)
        self.assertLess(len(self.html.encode('utf-8')), 1_000_000)

    def test_homepage_split_legend_range_count_and_legible_thumbnail(self):
        self.assertIn('<h3>Homepage hero</h3>', self.html)
        self.assertIn('<h3>Homepage tiles</h3>', self.html)
        self.assertIn('Hero and tile positions are numbered independently', self.html)
        self.assertIn('WS match found', self.html)
        self.assertIn('compared — no WS match', self.html)
        self.assertIn('captured — not compared', self.html)
        facts_json = self.html.split('<script type="application/json" id="facts">', 1)[1].split('</script>', 1)[0]
        thumbnail_bytes = json.loads(facts_json)['thumbnail_jpeg_bytes']
        self.assertGreater(thumbnail_bytes, 15_000)
        self.assertLessEqual(thumbnail_bytes, 150_000)

    def test_weekly_brief_writer_invokes_full_report_outputs(self):
        source = (ROOT / 'src' / 'ws_analyst' / 'analysis.py').read_text(encoding='utf-8')
        writer = source.split('def write_validated_brief(', 1)[1].split('\ndef brief(', 1)[0]
        self.assertIn('write_full_report_outputs(con, run_id, analysis, data_dir)', writer)
        self.assertIn("output_filename == 'weekly_brief.md'", writer)

    def test_save_labels_have_card_level_ribbon_evidence(self):
        # Confirmed against the saved run-46 campaign HTML before generating this report:
        # Save25-ca1bf4f0..., Save20-84e9d4b3..., and Save30-47e55b70... are the
        # data-src ribbon assets on the respective Raid product cards.
        labels = {x.get('promo_label') for x in product_rows(self.analysis)}
        self.assertIn('SAVE 20%', labels)
        self.assertIn('SAVE 30%', labels)


if __name__ == '__main__':
    unittest.main()
