import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.db import connect, create_run, init_db, upsert_product, upsert_retailers
from ws_analyst.enrichment import extract_product_jsonld, normalize_gtin13
from ws_analyst.extraction import PromotionRecord, is_gst_representation, normalize_promotion_price_record, promo_ribbon_labels
from ws_analyst.matching import run_matching
from ws_analyst.ws_candidates import candidate_score


class Milestone3Tests(unittest.TestCase):
    def test_gtin13_normalization(self):
        self.assertEqual(normalize_gtin13('9328350002132'), '9328350002132')
        self.assertEqual(normalize_gtin13('9 328350002132'), '9328350002132')
        self.assertIsNone(normalize_gtin13('123'))

    def test_jsonld_product_extraction(self):
        html = '''
        <script type="application/ld+json">
        {"@context":"https://schema.org","@type":"Product","name":"Test Pen","brand":{"name":"TestBrand"},
         "sku":"ABC1","gtin13":"9328350002132","mpn":"MPN1",
         "offers":{"@type":"Offer","price":"2.50","priceCurrency":"NZD","availability":"https://schema.org/InStock"}}
        </script>
        '''
        item, error = extract_product_jsonld(html, 'https://example.com/product')
        self.assertIsNone(error)
        self.assertEqual(item['name'], 'Test Pen')
        self.assertEqual(item['brand'], 'TestBrand')
        self.assertEqual(item['gtin13'], '9328350002132')
        self.assertEqual(item['price'], 2.5)


    def test_gst_ratio_discount_detection(self):
        self.assertTrue(is_gst_representation(22.99, 19.99))
        self.assertTrue(is_gst_representation(100.0, 86.5))  # 13.5%, inside the 0.5pt flag window
        self.assertFalse(is_gst_representation(100.0, 86.4))  # 13.6%, outside it
        self.assertFalse(is_gst_representation(100.0, 80.0))

    def test_promotion_price_normalization_removes_gst_artifact(self):
        html = '<img class="contractimg product-ribbon-img" src="/img/ribbons/Overrides_25_/HotPrice-abc.png"><p>$19.99 ex GST $22.99 inc GST</p>'
        item = PromotionRecord(
            product_name='OfficeMax A4 200gsm 10 Assorted Colours Premium Coloured Card Paper, Pack of 100',
            regular_price=22.99, sale_price=19.99, discount_percent=13.0, evidence_text='test'
        )
        audit = normalize_promotion_price_record(
            item,
            [{'Description': item.product_name, 'PriceForOneInc': '$22.99', 'PriceForOneEx': '$19.99'}],
            html,
        )
        self.assertTrue(audit['gst_ratio_artifact'])
        self.assertEqual(item.sale_price, 22.99)
        self.assertIsNone(item.regular_price)
        self.assertIsNone(item.discount_percent)
        self.assertEqual(item.promo_label, 'HOT PRICE')
        self.assertEqual(item.promo_text, 'HOT PRICE')
        self.assertEqual(promo_ribbon_labels(html), ['HOT PRICE'])

    def test_ws_slug_candidate_score(self):
        score = candidate_score(
            'OfficeMax Metal Foldback Clip 15mm Black/Silver, Box of 12',
            'https://www.warehousestationery.co.nz/p/ws-foldback-clips-15mm-12-pack/W2213332.html',
        )
        self.assertGreaterEqual(score, 0.5)

    def test_matching_barcode_then_mpn_then_name(self):
        tmp = tempfile.NamedTemporaryFile(suffix='.sqlite', delete=False)
        tmp.close()
        try:
            con = connect(Path(tmp.name))
            init_db(con)
            ids = upsert_retailers(con, {
                'comp': {'name': 'Comp', 'website': 'https://comp.example', 'is_us': False},
                'ws': {'name': 'WS', 'website': 'https://ws.example', 'is_us': True},
            })
            comp1 = upsert_product(con, ids['comp'], {'product_url': 'https://comp.example/1', 'name': 'Barcode Pen', 'brand': 'A', 'gtin13': '9328350002132', 'source': 'jsonld'})
            comp2 = upsert_product(con, ids['comp'], {'product_url': 'https://comp.example/2', 'name': 'Other Product', 'brand': 'BrandX', 'mpn': 'M1', 'source': 'jsonld'})
            comp3 = upsert_product(con, ids['comp'], {'product_url': 'https://comp.example/3', 'name': 'Foldback Clips 15mm 12 Pack', 'brand': None, 'source': 'jsonld'})
            upsert_product(con, ids['ws'], {'product_url': 'https://ws.example/1', 'name': 'Barcode Pen WS', 'brand': 'A', 'gtin13': '9328350002132', 'source': 'manual_csv'})
            upsert_product(con, ids['ws'], {'product_url': 'https://ws.example/2', 'name': 'M Product', 'brand': 'BrandX', 'mpn': 'M1', 'source': 'manual_csv'})
            upsert_product(con, ids['ws'], {'product_url': 'https://ws.example/3', 'name': 'WS Foldback Clips 15mm 12 Pack', 'brand': None, 'source': 'manual_csv'})
            config = {'matching': {'auto_threshold': 0.82, 'review_threshold': 0.60, 'close_second_delta': 0.05}}
            run_id = create_run(con, notes='test')
            summary = run_matching(con, run_id, ids['comp'], ids['ws'], config)
            methods = [r[0] for r in con.execute('select method from product_matches order by competitor_product_id')]
            self.assertEqual(methods, ['barcode', 'mpn', 'name'])
            self.assertEqual(summary['auto_matched'], 3)
            con.close()
        finally:
            Path(tmp.name).unlink(missing_ok=True)


if __name__ == '__main__':
    unittest.main()
