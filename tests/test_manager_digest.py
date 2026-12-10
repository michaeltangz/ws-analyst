import re
import sqlite3
import unittest
from html.parser import HTMLParser
from pathlib import Path

from ws_analyst.analysis import analyze


ROOT = Path(__file__).resolve().parents[1]
RUN_DIR = ROOT / 'data' / 'reports' / 'run_46'


def numeric_tokens(text):
    return [float(x) for x in re.findall(r'(?<![A-Za-z0-9_])\d+(?:\.\d+)?', text)]


def add_numeric_value(values, value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return
    # Facts are legitimately rounded for manager presentation. Accept exact and
    # standard display precisions, while still requiring the underlying value to
    # exist in the canonical analysis/facts source.
    for precision in (4, 3, 2, 1, 0):
        values.add(round(number, precision))


def collect_fact_numbers(obj, values):
    if isinstance(obj, bool):
        return
    if isinstance(obj, (int, float)):
        add_numeric_value(values, obj)
    elif isinstance(obj, str):
        for number in numeric_tokens(obj):
            add_numeric_value(values, number)
    elif isinstance(obj, dict):
        for value in obj.values():
            collect_fact_numbers(value, values)
    elif isinstance(obj, (list, tuple)):
        add_numeric_value(values, len(obj))
        for value in obj:
            collect_fact_numbers(value, values)


class VisibleTextParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style'}:
            self.hidden_depth += 1

    def handle_endtag(self, tag):
        if tag in {'script', 'style'} and self.hidden_depth:
            self.hidden_depth -= 1

    def handle_data(self, data):
        if not self.hidden_depth:
            self.parts.append(data)


class ManagerDigestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        con = sqlite3.connect(f'file:{ROOT / "data" / "ws_analyst.sqlite"}?mode=ro', uri=True)
        con.row_factory = sqlite3.Row
        cls.analysis = analyze(con, 46, persist=False)
        cls.canonical = (RUN_DIR / 'weekly_brief.md').read_text(encoding='utf-8')
        cls.markdown = (RUN_DIR / 'weekly_brief_manager.md').read_text(encoding='utf-8')
        cls.html = (RUN_DIR / 'weekly_brief_manager.html').read_text(encoding='utf-8')
        cls.canonical_numbers = set()
        collect_fact_numbers(cls.analysis, cls.canonical_numbers)
        for number in numeric_tokens(cls.canonical):
            add_numeric_value(cls.canonical_numbers, number)
        # Derived canonical facts used by the digest rather than stored as one field.
        pushes = [x for x in cls.analysis.get('promotion_pushes', []) if x.get('item_type') != 'campaign']
        add_numeric_value(cls.canonical_numbers, len({x.get('competitor_url') or x.get('product') for x in pushes}))
        # Promo-type mix counts are deterministic derived canonical facts.
        label_counts = {}
        seen_products = set()
        for item in pushes:
            key = item.get('competitor_url') or item.get('product')
            if key in seen_products:
                continue
            seen_products.add(key)
            label = item.get('promo_label') or 'UNKNOWN'
            label_counts[label] = label_counts.get(label, 0) + 1
        for count in label_counts.values():
            add_numeric_value(cls.canonical_numbers, count)

    def assert_numbers_are_canonical(self, text, label):
        missing = []
        for number in numeric_tokens(text):
            if round(number, 4) not in self.canonical_numbers:
                missing.append(number)
        self.assertEqual([], sorted(set(missing)), f'{label} contains numbers absent from canonical facts')

    def test_manager_markdown_numbers_exist_in_canonical_facts(self):
        self.assert_numbers_are_canonical(self.markdown, 'manager markdown')

    def test_manager_html_visible_numbers_exist_in_canonical_facts(self):
        parser = VisibleTextParser()
        parser.feed(self.html)
        self.assert_numbers_are_canonical(' '.join(parser.parts), 'manager HTML visible text')

    def test_digest_links_to_canonical_and_omits_full_detail_tables(self):
        self.assertIn('[weekly_brief.md](weekly_brief.md)', self.markdown)
        self.assertIn('Detail deliberately omitted', self.markdown)
        self.assertNotIn('## Evidence appendix', self.markdown)
        self.assertLess(len(self.markdown.encode('utf-8')), 25_000)
        self.assertLess(len(self.html.encode('utf-8')), 25_000)

    def test_homepage_and_freebie_facts_are_present(self):
        self.assertIn('Homepage this week', self.markdown)
        self.assertIn('robots_disallowed', self.markdown)
        self.assertIn("Free Griffin's Toffee Pops Original 200g with purchase.", self.markdown)
        self.assertIn('2026-10-24', self.markdown)
        self.assertIn('2027-01-06', self.markdown)
        self.assertIn('data:image/jpeg;base64,', self.html)


if __name__ == '__main__':
    unittest.main()
