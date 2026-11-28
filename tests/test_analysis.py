import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.analysis import normalize_category, seasonal, unit_label, validate_brief_format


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
