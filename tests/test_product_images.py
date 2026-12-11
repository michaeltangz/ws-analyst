import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.db import connect, create_run, init_db, upsert_product, upsert_retailers
from ws_analyst.full_report import compared_pair_cards_html
from ws_analyst.product_images import (
    compress_image_bytes,
    jsonld_description,
    jsonld_image_url,
    record_image_success,
    warm_compared_pair_image_cache,
)


class FakePolicy:
    crawl_delay = None
    error = None
    def allowed(self, url):
        return True


def fixture_image_bytes(width=420, height=320):
    image = Image.new('RGB', (width, height), 'white')
    for x in range(80, min(width, 340)):
        for y in range(70, min(height, 250)):
            image.putpixel((x, y), (30 + x % 90, 90 + y % 80, 140))
    buf = io.BytesIO(); image.save(buf, format='JPEG', quality=90)
    return buf.getvalue()


class ProductImageTests(unittest.TestCase):
    def test_jsonld_image_and_description_extraction(self):
        payload = json.dumps({
            '@type': 'Product',
            'image': [{'url': 'https://www.officemax.co.nz/Images/ProductImages/500/1.jpeg'}],
            'description': 'First <b>bold</b> line.\nSecond line',
        })
        self.assertEqual(jsonld_image_url(payload), 'https://www.officemax.co.nz/Images/ProductImages/500/1.jpeg')
        self.assertEqual(jsonld_description(payload), 'First bold line. Second line')

    def test_compression_targets_about_10kb(self):
        payload, width, height = compress_image_bytes(fixture_image_bytes())
        self.assertLessEqual(len(payload), 10_000)
        self.assertLessEqual(max(width, height), 224)
        with Image.open(io.BytesIO(payload)) as image:
            self.assertEqual(image.format, 'JPEG')

    def setup_db(self):
        tmp = tempfile.NamedTemporaryFile(suffix='.sqlite', delete=False)
        tmp.close()
        data_tmp = tempfile.TemporaryDirectory()
        con = connect(Path(tmp.name)); init_db(con)
        ids = upsert_retailers(con, {
            'officemax': {'name': 'OfficeMax', 'website': 'https://om.example', 'is_us': False},
            'warehousestationery': {'name': 'Warehouse Stationery', 'website': 'https://ws.example', 'is_us': True},
        })
        return tmp, data_tmp, con, ids

    def add_product(self, con, retailer_id, url, sku, image_url):
        jsonld = {'@type': 'Product', 'name': 'Product ' + sku, 'sku': sku, 'image': [image_url], 'description': 'Description ' + sku}
        return upsert_product(con, retailer_id, {
            'product_url': url, 'product_code': sku, 'sku': sku, 'name': 'Product ' + sku,
            'price': 3.5, 'source': 'jsonld', 'jsonld_json': json.dumps(jsonld),
        })

    def test_cache_prevents_second_request(self):
        tmp, data_tmp, con, ids = self.setup_db()
        try:
            data_dir = Path(data_tmp.name)
            comp_url = 'https://om.example/p-1'
            ws_url = 'https://ws.example/p/W1.html'
            self.add_product(con, ids['officemax'], comp_url, '1', 'https://www.officemax.co.nz/img/1.jpg')
            self.add_product(con, ids['warehousestationery'], ws_url, 'W1', 'https://www.warehousestationery.co.nz/img/W1.jpg')
            analysis = {'price_gaps': [{'product': 'Product 1', 'evidence': {'competitor_url': comp_url, 'ws_url': ws_url}}]}
            calls = []
            def fetcher(url, user_agent, timeout):
                calls.append(url)
                return fixture_image_bytes(), 'image/jpeg'
            config = {'politeness': {'min_delay_seconds': 0, 'max_delay_seconds': 0, 'request_timeout_seconds': 1}}
            with patch('ws_analyst.product_images.fetch_robots', return_value=FakePolicy()):
                first = warm_compared_pair_image_cache(con, 1, analysis, data_dir, config, fetcher=fetcher, sleep=False)
                second = warm_compared_pair_image_cache(con, 1, analysis, data_dir, config, fetcher=fetcher, sleep=False)
            self.assertEqual((first['requested'], first['fetched']), (2, 2))
            self.assertEqual((second['requested'], second['already_cached']), (0, 2))
            self.assertEqual(len(calls), 2)
            rows = con.execute('select retailer_key,sku,compressed_bytes from product_images order by retailer_key').fetchall()
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(row['compressed_bytes'] <= 10_000 for row in rows))
            con.close()
        finally:
            data_tmp.cleanup(); Path(tmp.name).unlink(missing_ok=True)

    def test_pair_cards_dedupe_repeated_sku_image_payload(self):
        tmp, data_tmp, con, ids = self.setup_db()
        try:
            data_dir = Path(data_tmp.name)
            ws_url = 'https://ws.example/p/shared/W1.html'
            self.add_product(con, ids['warehousestationery'], ws_url, 'W1', 'https://www.warehousestationery.co.nz/img/W1.jpg')
            comp_urls = []
            for index in (1, 2):
                url = f'https://om.example/p-{index}'
                comp_urls.append(url)
                self.add_product(con, ids['officemax'], url, str(index), f'https://www.officemax.co.nz/img/{index}.jpg')
            ws_row = con.execute('select * from products where product_url=?', (ws_url,)).fetchone()
            record_image_success(
                con, data_dir, 'warehousestationery', 'W1', 'https://www.warehousestationery.co.nz/img/W1.jpg', ws_url,
                fixture_image_bytes(), 'image/jpeg',
            )
            analysis = {'price_gaps': [
                {'product': 'Product 1', 'ws_candidate': 'Product W1', 'competitor_price_incl_gst': 3.5, 'ws_price_incl_gst': 3.5,
                 'pct_delta': 0.0, 'direction': 'equal', 'evidence': {'competitor_url': comp_urls[0], 'ws_url': ws_url}},
                {'product': 'Product 2', 'ws_candidate': 'Product W1', 'competitor_price_incl_gst': 3.5, 'ws_price_incl_gst': 3.5,
                 'pct_delta': 0.0, 'direction': 'equal', 'evidence': {'competitor_url': comp_urls[1], 'ws_url': ws_url}},
            ]}
            html, css, stats = compared_pair_cards_html(con, 1, analysis)
            self.assertEqual((html + css).count('data:image/jpeg;base64,'), 1)
            self.assertEqual(html.count('pair-thumb-img') + html.count('thumb-img-'), 2)
            self.assertEqual(stats['cached_thumbnails'], 2)
            self.assertIn('Accepted comparison', html)
            con.close()
        finally:
            data_tmp.cleanup(); Path(tmp.name).unlink(missing_ok=True)


if __name__ == '__main__':
    unittest.main()
