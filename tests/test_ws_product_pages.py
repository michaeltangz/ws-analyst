import sqlite3
import sys
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.db import create_run, init_db, insert_product_match, upsert_product, upsert_retailers
from ws_analyst.politeness import RateLimiter
from ws_analyst.ws_product_pages import fetch_product_page_with_429_retry, hydrate_run_match_prices, parse_retry_after_seconds

URL = 'https://www.warehousestationery.co.nz/p/example/W123.html'


class WsProductPageRetryTests(unittest.TestCase):
    def test_parse_retry_after_seconds_and_http_date(self):
        self.assertEqual(parse_retry_after_seconds('17'), 17.0)
        now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
        future = format_datetime(now + timedelta(seconds=23), usegmt=True)
        self.assertEqual(parse_retry_after_seconds(future, now), 23.0)
        self.assertIsNone(parse_retry_after_seconds('not-a-date', now))
        self.assertIsNone(parse_retry_after_seconds(None, now))

    def test_429_uses_retry_after_once_then_accepts_success(self):
        responses = iter([
            {'html': None, 'status': 429, 'error': 'http_429', 'retry_after': '2'},
            {'html': '<html>product</html>', 'status': 200, 'error': None, 'retry_after': None},
        ])
        calls = []
        sleeps = []

        def fetcher(url, user_agent, timeout):
            calls.append((url, user_agent, timeout))
            return next(responses)

        result = fetch_product_page_with_429_retry(
            URL, 'test-agent', 30, RateLimiter(0, 0), None,
            fetcher=fetcher, sleeper=sleeps.append,
        )
        self.assertEqual(result['status'], 'fetched')
        self.assertEqual(result['attempts'], 2)
        self.assertTrue(result['retried'])
        self.assertEqual(sleeps, [2.0])
        self.assertEqual(len(calls), 2)

    def test_retry_after_over_60s_marks_rate_limited_without_retry(self):
        calls = []

        def fetcher(url, user_agent, timeout):
            calls.append(url)
            return {'html': None, 'status': 429, 'error': 'http_429', 'retry_after': '61'}

        result = fetch_product_page_with_429_retry(
            URL, 'test-agent', 30, RateLimiter(0, 0), None,
            max_retry_after_seconds=60.0, fetcher=fetcher, sleeper=lambda seconds: None,
        )
        self.assertEqual(result['status'], 'rate_limited')
        self.assertEqual(result['attempts'], 1)
        self.assertFalse(result['retried'])
        self.assertTrue(result['retry_after_capped'])
        self.assertEqual(result['retry_after_seconds'], 61.0)
        self.assertEqual(len(calls), 1)

    def test_second_429_marks_rate_limited_after_one_retry(self):
        responses = iter([
            {'html': None, 'status': 429, 'error': 'http_429', 'retry_after': '1'},
            {'html': None, 'status': 429, 'error': 'http_429', 'retry_after': '5'},
        ])
        sleeps = []

        def fetcher(url, user_agent, timeout):
            return next(responses)

        result = fetch_product_page_with_429_retry(
            URL, 'test-agent', 30, RateLimiter(0, 0), None,
            fetcher=fetcher, sleeper=sleeps.append,
        )
        self.assertEqual(result['status'], 'rate_limited')
        self.assertEqual(result['attempts'], 2)
        self.assertTrue(result['retried'])
        self.assertEqual(result['retry_after_seconds'], 5.0)
        self.assertEqual(sleeps, [1.0])

    def test_hydration_output_marks_rate_limited_row_with_mocked_http_layer(self):
        con = sqlite3.connect(':memory:')
        con.row_factory = sqlite3.Row
        init_db(con)
        ids = upsert_retailers(con, {
            'officemax': {'name': 'OfficeMax', 'website': 'https://comp.example', 'is_us': False},
            'warehousestationery': {'name': 'Warehouse Stationery', 'website': 'https://ws.example', 'is_us': True},
        })
        comp_id = upsert_product(con, ids['officemax'], {
            'product_url': 'https://comp.example/product', 'name': 'Competitor product', 'source': 'jsonld',
        })
        ws_id = upsert_product(con, ids['warehousestationery'], {
            'product_url': URL, 'name': 'WS example', 'source': 'search',
        })
        run_id = create_run(con, 'rate-limit hydration test')
        insert_product_match(con, run_id, comp_id, ws_id, 'name', 0.7, 'manual_review', 'test')

        class Policy:
            error = None
            crawl_delay = None

            def allowed(self, url):
                return True

        def rate_limited_fetch(*args, **kwargs):
            return {
                'url': URL,
                'status': 'rate_limited',
                'http_status': 429,
                'error': 'rate_limited',
                'html': None,
                'attempts': 1,
                'retried': False,
                'retry_after_seconds': 61.0,
                'retry_after_capped': True,
            }

        config = {
            'politeness': {'request_timeout_seconds': 30},
            'ws_candidates': {'slow_min_delay_seconds': 0, 'slow_max_delay_seconds': 0, 'max_retry_after_seconds': 60},
        }
        with tempfile.TemporaryDirectory() as tmp:
            with unittest.mock.patch('ws_analyst.ws_product_pages.fetch_robots', return_value=Policy()),                  unittest.mock.patch('ws_analyst.ws_product_pages.fetch_product_page_with_429_retry', side_effect=rate_limited_fetch):
                result = hydrate_run_match_prices(con, run_id, ids['warehousestationery'], config, Path(tmp))
        self.assertEqual(result['rate_limited'], 1)
        self.assertEqual(result['rows'][0]['status'], 'rate_limited')
        self.assertEqual(result['errors'][0]['error'], 'rate_limited')
        self.assertEqual(result['fetched'], 0)
        con.close()

    def test_retry_sleep_never_beats_slow_wsl_pacing(self):
        responses = iter([
            {'html': None, 'status': 429, 'error': 'http_429', 'retry_after': '2'},
            {'html': '<html>product</html>', 'status': 200, 'error': None, 'retry_after': None},
        ])
        sleeps = []

        def fetcher(url, user_agent, timeout):
            return next(responses)

        limiter = RateLimiter(8, 10)
        limiter.wait = lambda url, crawl_delay=None: 0.0
        result = fetch_product_page_with_429_retry(
            URL, 'test-agent', 30, limiter, None,
            fetcher=fetcher, sleeper=sleeps.append,
        )
        self.assertEqual(result['status'], 'fetched')
        self.assertEqual(result['retry_after_seconds'], 2.0)
        self.assertEqual(result['retry_sleep_seconds'], 10.0)
        self.assertEqual(sleeps[-1], 10.0)

    def test_missing_retry_after_uses_conservative_delayed_retry(self):
        responses = iter([
            {'html': None, 'status': 429, 'error': 'http_429', 'retry_after': None},
            {'html': '<html>product</html>', 'status': 200, 'error': None, 'retry_after': None},
        ])
        sleeps = []

        def fetcher(url, user_agent, timeout):
            return next(responses)

        result = fetch_product_page_with_429_retry(
            URL, 'test-agent', 30, RateLimiter(0, 0), None,
            fetcher=fetcher, sleeper=sleeps.append,
        )
        self.assertEqual(result['status'], 'fetched')
        self.assertEqual(sleeps, [10.0])


if __name__ == '__main__':
    unittest.main()
