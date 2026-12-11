"""recon_browser.py against a localhost server only: no retailer contact, no saved retailer HTML."""
import json
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT / 'scripts'))

import recon_browser  # noqa: E402

PAGES = {
    '/ok': (200, '<html><head><title>Notebooks</title></head><body>ok</body></html>', {}),
    '/challenge': (200, '<html><head><title>Client Challenge</title></head><body>checking</body></html>', {}),
    '/slow': (200, '<html><head><title>Client Challenge</title></head><body>wait'
                   '<script>setTimeout(function(){document.title="Real page";'
                   'document.body.textContent="real"},1500)</script></body></html>', {}),
    '/captcha': (200, '<html><head><title>One more step</title></head><body>Please solve this CAPTCHA</body></html>', {}),
    '/limited': (429, '<html><head><title>Slow down</title></head><body>x</body></html>', {'Retry-After': '60'}),
}
ROBOTS = 'User-agent: *\nDisallow: /private\n'
SEEN_UA: list[str] = []


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        SEEN_UA.append(self.headers.get('User-Agent', ''))
        if self.path == '/robots.txt':
            status, body, headers = 200, ROBOTS, {'Content-Type': 'text/plain'}
        else:
            status, body, headers = PAGES.get(self.path, (404, 'nf', {}))
        data = body.encode()
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


class ReconBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        cls.base = f'http://127.0.0.1:{cls.server.server_port}'
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / 'bin').mkdir()
        shutil.copy(ROOT / 'bin' / 'chromium-no-sandbox', self.tmp / 'bin')
        self.config = {'user_agent_tag': 'ws-analyst-student-project/0.1',
                       'politeness': {'min_delay_seconds': 0.0, 'max_delay_seconds': 0.0, 'request_timeout_seconds': 15},
                       'retailers': {'local': {'website': self.base + '/'}}}
        out = self.tmp / 'data' / 'recon' / 'local'
        out.mkdir(parents=True)
        (out / '00_robots.txt').write_text(ROBOTS)
        self.manifest_path = out / 'recon_manifest.json'
        self.write_manifest(budget=8, used=1)
        SEEN_UA.clear()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_manifest(self, budget, used):
        reqs = [{'n': i + 1, 'label': 'robots', 'url': self.base + '/robots.txt', 'status': 'ok',
                 'fetched_at_utc': '2026-01-01T00:00:00+00:00'} for i in range(used)]
        self.manifest_path.write_text(json.dumps({
            'retailer': 'local', 'budget': budget, 'requests': reqs, 'stopped': None,
            'robots': {'fetched': True, 'error': None, 'crawl_delay': None, 'allow_all': False,
                       'path': 'data/recon/local/00_robots.txt'}}))

    def run_main(self, path, *extra):
        return recon_browser.main(['local', self.base + path, '--label', 'page', '--settle-seconds', '4', *extra],
                                  config=self.config, root=self.tmp)

    def manifest(self):
        return json.loads(self.manifest_path.read_text())

    def test_ok_page_sends_honest_ua_and_counts_budget(self):
        self.assertEqual(self.run_main('/ok'), 0)
        m = self.manifest()
        self.assertEqual(len(m['requests']), 2)
        self.assertIsNone(m['stopped'])
        self.assertEqual(m['requests'][-1]['via'], 'browser')
        self.assertTrue(all('ws-analyst-student-project/0.1' in ua for ua in SEEN_UA), SEEN_UA)

    def test_persistent_client_challenge_stops(self):
        self.assertEqual(self.run_main('/challenge'), 3)
        self.assertIn('challenge', self.manifest()['stopped'])
        self.assertEqual(self.run_main('/ok'), 3)          # refuses further loads
        self.assertEqual(len(self.manifest()['requests']), 2)

    def test_self_clearing_js_check_continues(self):
        self.assertEqual(self.run_main('/slow'), 0)
        self.assertEqual(self.manifest()['requests'][-1]['title'], 'Real page')

    def test_captcha_stops_immediately(self):
        self.assertEqual(self.run_main('/captcha'), 3)
        self.assertEqual(self.manifest()['requests'][-1]['stop_reason'], 'interactive_challenge')

    def test_429_with_retry_after_stops(self):
        self.assertEqual(self.run_main('/limited'), 3)
        self.assertIn('429', self.manifest()['stopped'])

    def test_robots_disallowed_url_is_not_loaded(self):
        self.assertEqual(self.run_main('/private/x'), 3)
        self.assertEqual(SEEN_UA, [])

    def test_budget_exhausted_does_not_load(self):
        self.write_manifest(budget=2, used=2)
        self.assertEqual(self.run_main('/ok'), 3)
        self.assertEqual(SEEN_UA, [])

    def test_off_site_url_refused(self):
        self.assertEqual(recon_browser.main(['local', 'http://example.invalid/', '--label', 'x'],
                                            config=self.config, root=self.tmp), 2)

    def test_pacing_waits_for_last_request(self):
        self.config['politeness'].update({'min_delay_seconds': 3.0, 'max_delay_seconds': 3.0})
        m = self.manifest()
        from datetime import datetime, timezone
        m['requests'][-1]['fetched_at_utc'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
        self.manifest_path.write_text(json.dumps(m))
        import time
        t = time.monotonic()
        self.assertEqual(self.run_main('/ok'), 0)
        self.assertGreaterEqual(time.monotonic() - t, 2.0)


class WrapperUserAgentTest(unittest.TestCase):
    def test_wrapper_passes_user_agent_flag(self):
        import os
        import subprocess
        ua = 'Test-UA ws-analyst-student-project/0.1'
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        SEEN_UA.clear()
        try:
            subprocess.run([str(ROOT / 'bin' / 'chromium-no-sandbox'), '--headless=new', '--disable-gpu',
                            '--user-data-dir=' + tempfile.mkdtemp(), '--dump-dom',
                            f'http://127.0.0.1:{server.server_port}/ok'],
                           env={**os.environ, 'WS_ANALYST_USER_AGENT': ua}, capture_output=True, timeout=60)
        finally:
            server.shutdown()
        self.assertIn(ua, SEEN_UA)


if __name__ == '__main__':
    unittest.main()
