import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.agent_contracts import BlockPolicyInput
from ws_analyst.policy import deterministic_block_policy


class AgentMigrationTests(unittest.TestCase):
    def test_http_blocks_are_hard_stops_and_never_retryable(self):
        for status in (403, 429):
            result = deterministic_block_policy(BlockPolicyInput(retailer_key='officemax', status=status))
            self.assertTrue(result.hard_stop)
            self.assertTrue(result.stop_retailer)
            self.assertFalse(result.retryable)
            self.assertEqual(result.classifier, 'deterministic_policy')

    def test_challenge_markup_is_hard_stop_and_never_retryable(self):
        for html in ('Cloudflare challenge-platform', 'Please complete the CAPTCHA', 'verify you are human'):
            result = deterministic_block_policy(BlockPolicyInput(retailer_key='officemax', status=200, html=html))
            self.assertTrue(result.hard_stop)
            self.assertTrue(result.stop_retailer)
            self.assertFalse(result.retryable)

    def test_ordinary_page_is_not_blocked(self):
        result = deterministic_block_policy(BlockPolicyInput(retailer_key='officemax', status=200, html='normal product page'))
        self.assertFalse(result.hard_stop)
        self.assertFalse(result.stop_retailer)
        self.assertTrue(result.retryable)


if __name__ == '__main__':
    unittest.main()
