import importlib.util
import json
import re
import sqlite3
import unittest
from pathlib import Path

from ws_analyst.analysis import analyze


class WeeklyBriefHtmlMockupTests(unittest.TestCase):
    def test_run46_mockup_numbers_match_markdown_facts_and_is_self_contained(self):
        root = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location('mockup', root / 'scripts' / 'render_weekly_brief_html_mockup.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        con = sqlite3.connect(root / 'data' / 'ws_analyst.sqlite')
        con.row_factory = sqlite3.Row
        analysis = analyze(con, 46, persist=False)
        rows = module.campaign_status_rows(con, 46, analysis.get('campaign_capture_summaries', []))
        html = module.render_html(analysis, rows, root / 'data' / 'reports' / 'run_46' / 'weekly_brief.md')
        facts_json = re.search(r'<script type="application/json" id="facts">(.*?)</script>', html, re.S).group(1)
        facts = json.loads(facts_json)
        self.assertEqual(facts['price_gap_count'], len(analysis['price_gaps']))
        self.assertEqual(facts['promoted_product_count'], len([x for x in analysis['promotion_pushes'] if x.get('item_type') != 'campaign']))
        markdown = (root / 'data' / 'reports' / 'run_46' / 'weekly_brief.md').read_text()
        section2 = markdown.split('## 2. Where we are cheaper or dearer', 1)[1].split('## 3.', 1)[0]
        markdown_price_lines = len(re.findall(r'^- \*\*WS (?:dearer|cheaper)\*\*', section2, re.M))
        self.assertEqual(markdown_price_lines, len(analysis['price_gaps']))
        self.assertIn('Multi Buy 6+ $4.01 inc GST', html)
        self.assertIn('Free Griffin&#x27;s Toffee Pops Original 200g with purchase.; runs 2026-10-24 to 2027-01-06', html)
        self.assertIn('Homepage promotions', html)
        self.assertIn('data:image/jpeg;base64,', html)
        self.assertIn('robots.txt', html)
        self.assertNotRegex(html, r'<script\s+src=|<link\s+[^>]*stylesheet|https?://cdn')
        self.assertGreaterEqual(html.count('<svg'), 3)
        self.assertLessEqual(html.count('<svg'), 3)
        self.assertIn('table.sortable', html)


if __name__ == '__main__':
    unittest.main()
