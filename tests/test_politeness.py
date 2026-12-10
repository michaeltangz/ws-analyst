import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.politeness import wildcard_robots_disallowed


class PolitenessTests(unittest.TestCase):
    def test_wildcard_robots_disallows_ws_search_query(self):
        robots = '''User-agent: *
Disallow: /search?q=*
Disallow: /cart

# Blocking parameters
Disallow: *q=*

Sitemap: https://www.warehousestationery.co.nz/sitemap_index.xml
'''
        self.assertTrue(wildcard_robots_disallowed(robots, 'https://www.warehousestationery.co.nz/search?q=packaging%20tape'))
        self.assertFalse(wildcard_robots_disallowed(robots, 'https://www.warehousestationery.co.nz/search'))
        self.assertFalse(wildcard_robots_disallowed(robots, 'https://www.warehousestationery.co.nz/p/foo/W1.html'))
        self.assertFalse(wildcard_robots_disallowed(robots, 'https://www.warehousestationery.co.nz/sitemap_1-product.xml'))


if __name__ == '__main__':
    unittest.main()

class OfficeMaxRobotsRegressionTests(unittest.TestCase):
    def test_blank_lines_do_not_orphan_internal_search_rules(self):
        robots = Path('data/browser_workspaces/run_1_officemax/.browser-use/cells/0001.txt').read_text()
        for url in [
            'https://www.officemax.co.nz/Search?ProductSearch=specialsondiaries',
            'https://www.officemax.co.nz/search?ProductSearch=anything',
        ]:
            self.assertTrue(wildcard_robots_disallowed(robots, url), url)
        self.assertTrue(wildcard_robots_disallowed(robots, 'https://www.officemax.co.nz/edpac-officemax'))
        self.assertFalse(wildcard_robots_disallowed(robots, 'https://www.officemax.co.nz/promotions'))
