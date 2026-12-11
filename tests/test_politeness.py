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

    def test_save_robots_snapshot_writes_dated_retailer_files(self):
        import tempfile
        from pathlib import Path
        from ws_analyst.politeness import RobotsPolicy, save_robots_snapshot
        with tempfile.TemporaryDirectory() as td:
            policy = RobotsPolicy('https://example.com/robots.txt', True, False, 1.5, None, None, 'User-agent: *\nDisallow: /x\n')
            path = save_robots_snapshot(policy, Path(td), 'officemax', 46)
            self.assertIsNotNone(path)
            self.assertIn('officemax', str(path))
            self.assertRegex(path.name, r'^\d{4}-\d{2}-\d{2}_run_46\.robots\.txt$')
            self.assertEqual(path.read_text(), policy.text)
            self.assertTrue(Path(str(path) + '.json').exists())


# Minimal synthetic reproduction of the JS interstitial Whitcoulls served on
# 2026-12-11 (HTTP 200). Not the saved retailer HTML, which stays out of git.
CLIENT_CHALLENGE_HTML = '''<!doctype html><html lang="en"><head>
<link href="/_fs-ch-example/assets/styles.css" rel="stylesheet" />
<title>Client Challenge</title></head><body>
<noscript><span>JavaScript is disabled in your browser.</span>
<p>Please enable JavaScript to proceed.</p></noscript>
<div id="loading-error" role="alert">A required part of this site couldn't load.</div>
</body></html>'''


class ChallengeDetectionTests(unittest.TestCase):
    def test_client_challenge_title_is_a_block_even_with_http_200(self):
        from ws_analyst.politeness import block_reason
        self.assertEqual(block_reason(200, 'Client Challenge', CLIENT_CHALLENGE_HTML), 'challenge:client challenge')

    def test_client_challenge_detected_from_body_when_title_missing(self):
        from ws_analyst.politeness import block_reason
        self.assertIsNotNone(block_reason(200, '', CLIENT_CHALLENGE_HTML))

    def test_pipeline_block_policy_blocks_client_challenge(self):
        from ws_analyst.agent_contracts import BlockPolicyInput
        from ws_analyst.policy import deterministic_block_policy
        out = deterministic_block_policy(BlockPolicyInput(
            retailer_key='whitcoulls', status=200, title='Client Challenge', html=CLIENT_CHALLENGE_HTML))
        self.assertTrue(out.hard_stop)
        self.assertTrue(out.stop_retailer)
        self.assertFalse(out.retryable)
        self.assertEqual(out.reason, 'challenge:client challenge')

    def test_ordinary_product_page_is_not_a_challenge(self):
        from ws_analyst.politeness import block_reason
        html = '<html><head><title>Pilot G2 Gel Pen Black 4 Pack</title></head><body>$9.99 inc GST</body></html>'
        self.assertIsNone(block_reason(200, 'Pilot G2 Gel Pen Black 4 Pack', html))


class ReconFetchStopTests(unittest.TestCase):
    """scripts/recon_fetch.py must use the same challenge check as the pipeline."""

    @classmethod
    def setUpClass(cls):
        import importlib.util
        path = Path(__file__).resolve().parents[1] / 'scripts' / 'recon_fetch.py'
        spec = importlib.util.spec_from_file_location('recon_fetch', path)
        cls.recon = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.recon)

    def test_stops_on_client_challenge(self):
        reason = self.recon.response_stop_reason(200, 'Client Challenge', CLIENT_CHALLENGE_HTML, None)
        self.assertEqual(reason, 'challenge:client challenge')

    def test_stops_on_rate_limit_and_retry_after(self):
        self.assertEqual(self.recon.response_stop_reason(429, '', '', '30'), 'http_429')
        self.assertEqual(self.recon.response_stop_reason(503, '', '', None), 'http_503')
        self.assertEqual(self.recon.response_stop_reason(200, 'Home', '<html></html>', '120'), 'retry_after:120')

    def test_continues_on_normal_page(self):
        self.assertIsNone(self.recon.response_stop_reason(200, 'Stationery', '<html>pens</html>', None))
