import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.db import connect, create_run, init_db, insert_price_observation, upsert_product, upsert_retailers
from ws_analyst.matching import parse_quantity, run_matching, unit_price
from ws_analyst.search_ws import (
    build_product_query_variants,
    build_search_queries,
    cache_file,
    canonical_product_url,
    compare_manual_search_prices,
    is_ws_product_url,
    parse_snippet_price,
    store_search_result,
    supplemental_price_from_results,
    store_sitemap_candidate,
    extract_sitemap_price_mentions,
    tavily_search,
)
from ws_analyst.ws_candidates import select_ws_candidates_for_queries


class SearchWsTests(unittest.TestCase):
    def test_tavily_fresh_cache_hit_avoids_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            query = 'packaging tape 48mm 100m'
            payload = {'query': query, 'results': [{'url': 'https://www.warehousestationery.co.nz/p/example/W1.html'}], 'usage': {'credits': 1}}
            cache_file(cache_dir, query).write_text(json.dumps(payload), encoding='utf-8')
            with unittest.mock.patch('urllib.request.urlopen', side_effect=AssertionError('network must not be called')):
                result = tavily_search(query, 'fake-key', cache_dir, use_cache=True, freshness_seconds=14 * 24 * 60 * 60)
            self.assertTrue(result['_cache_hit'])
            self.assertEqual(result['results'], payload['results'])

    def test_tavily_stale_cache_refreshes_with_mocked_response(self):
        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({'query': 'packaging tape 48mm 100m', 'results': [], 'usage': {'credits': 1}}).encode()

        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            query = 'packaging tape 48mm 100m'
            path = cache_file(cache_dir, query)
            path.write_text(json.dumps({'query': query, 'results': [{'stale': True}]}), encoding='utf-8')
            old = time.time() - (15 * 24 * 60 * 60)
            os.utime(path, (old, old))
            with unittest.mock.patch('urllib.request.urlopen', return_value=FakeResponse()) as urlopen:
                result = tavily_search(query, 'fake-key', cache_dir, use_cache=True, freshness_seconds=14 * 24 * 60 * 60)
            self.assertFalse(result['_cache_hit'])
            self.assertEqual(result['results'], [])
            self.assertEqual(urlopen.call_count, 1)
            stored = json.loads(path.read_text(encoding='utf-8'))
            self.assertIn('_cache_fetched_at', stored)

    def test_house_brand_dropped_and_real_brand_kept(self):
        q1, q2 = build_search_queries('OfficeMax Medium Duty Packaging Tape 48mm x 100m Clear', 'OFFICEMAX')
        self.assertNotIn('officemax', q1.lower())
        self.assertTrue(q1.startswith('packaging tape'))
        self.assertIn('medium duty', q1)
        self.assertIn('48mm', q1)
        self.assertIn('100m', q1)
        self.assertNotIn('carton', q2)
        q1_brand, _ = build_search_queries('3M Scotch Tape 18mm x 33m', '3M')
        self.assertTrue(q1_brand.startswith('3M '))
        self.assertNotIn(' 3m ', q1_brand.lower() + ' ')

    def test_core_product_noun_leads_material_modifiers(self):
        q1, q2 = build_search_queries('OfficeMax Acrylic Whiteboard Magnetic 1200 x 1500mm', 'OFFICEMAX')
        self.assertTrue(q1.startswith('whiteboard acrylic'))
        self.assertEqual(q2, 'whiteboard 1200x1500mm')
        q1, _ = build_search_queries('OfficeMax Porcelain Whiteboard Magnetic 600 x 900mm', 'OFFICEMAX')
        self.assertTrue(q1.startswith('whiteboard porcelain'))
        q1, _ = build_search_queries('OfficeMax Metal Foldback Clip 15mm Black/Silver, Box of 12', 'OFFICEMAX')
        self.assertTrue(q1.startswith('foldback clip'))
        q1, _ = build_search_queries('OfficeMax Hot Paper Cups Double Wall 400ml, Carton of 500', 'OFFICEMAX')
        self.assertTrue(q1.startswith('paper cup'))
        q1, _ = build_search_queries('OfficeMax Vehicle & Lone Worker First Aid Kit 27 Piece', 'OFFICEMAX')
        self.assertTrue(q1.startswith('first aid kit'))

    def test_canonical_product_url_preserves_path_case_but_uppercases_product_code(self):
        url = canonical_product_url('HTTPS://WWW.WarehouseStationery.co.nz/p/ws-packaging-tape-clear-48mm-x-100m/w2892246.html?srsltid=abc')
        self.assertEqual(
            url,
            'https://www.warehousestationery.co.nz/p/ws-packaging-tape-clear-48mm-x-100m/W2892246.html',
        )
        self.assertIn('/W2892246.html', url)
        self.assertNotIn('/w2892246.html', url)

    def test_price_parsing_and_url_filter(self):
        parsed = parse_snippet_price('WS Tape', 'Was $8.99, now $5.99 incl GST')
        self.assertEqual(parsed['price'], 5.99)
        self.assertGreaterEqual(parsed['price_confidence'], 0.45)
        self.assertIsNone(parse_snippet_price('Tape 48mm x 100m', 'no price')['price'])
        self.assertIsNone(parse_snippet_price('Notebook', 'Free Delivery on orders over $85')['price'])
        self.assertTrue(is_ws_product_url('https://www.warehousestationery.co.nz/p/foo/W123.html'))
        self.assertFalse(is_ws_product_url('https://www.warehousestationery.co.nz/c/deals'))
        self.assertFalse(is_ws_product_url('https://example.com/p/foo/W123.html'))

    def test_supplemental_price_rejects_multipack_prefix_match(self):
        title = 'WS Packaging Tape Tan 48mm X 100m - Warehouse Stationery'
        for suffix in ('6 Pack', 'Pack of 6', 'Box of 6'):
            result = {
                'url': 'https://www.warehousestationery.co.nz/search?q=tapo',
                'title': 'Search Results | Warehouse Stationery',
                'content': f'Brother Label Maker Pink\nWS Packaging Tape Tan 48mm X 100m {suffix}\n\n$20.99\nDymo Tape',
            }
            parsed = supplemental_price_from_results(title, [result])
            self.assertIsNone(parsed['price'], suffix)

    def test_supplemental_price_accepts_exact_single_product_match(self):
        title = 'WS Packaging Tape Tan 48mm X 100m - Warehouse Stationery'
        result = {
            'url': 'https://www.warehousestationery.co.nz/c/office-products/postage-packaging',
            'title': 'Packing Tape | Warehouse Stationery',
            'content': 'WS Packaging Tape Tan 48mm X 100m.\n\n$6.49\nWS Packaging Tape Tan 48mm X 100m',
        }
        parsed = supplemental_price_from_results(title, [result])
        self.assertEqual(parsed['price'], 6.49)
        self.assertEqual(parsed['supplemental_url'], result['url'])

    def test_supplemental_price_does_not_overwrite_existing_current_price(self):
        tmp = tempfile.NamedTemporaryFile(suffix='.sqlite', delete=False)
        tmp.close()
        try:
            con = connect(Path(tmp.name)); init_db(con)
            ids = upsert_retailers(con, {
                'officemax': {'name': 'OfficeMax', 'website': 'https://comp.example', 'is_us': False},
                'warehousestationery': {'name': 'Warehouse Stationery', 'website': 'https://ws.example', 'is_us': True},
            })
            comp_id = upsert_product(con, ids['officemax'], {
                'product_url': 'https://comp.example/tan-tape', 'name': 'OfficeMax Medium Duty Packaging Tape 48mm x 100m Tan',
                'brand': 'OFFICEMAX', 'source': 'jsonld'
            })
            url = 'https://www.warehousestationery.co.nz/p/ws-packaging-tape-tan-48mm-x-100m/W2892254.html'
            existing_id = upsert_product(con, ids['warehousestationery'], {
                'product_url': url, 'name': 'WS Packaging Tape Tan 48mm X 100m', 'brand': 'WS',
                'price': 6.49, 'source': 'search'
            })
            run_id = create_run(con, notes='test')
            comp = con.execute('select * from products where id=?', (comp_id,)).fetchone()
            product_result = {
                'title': 'WS Packaging Tape Tan 48mm X 100m - Warehouse Stationery',
                'url': url,
                'content': 'In stock. Free Delivery on orders over $85',
                'score': 0.9,
                '_rank': 1,
            }
            category_result = {
                'title': 'Packing Tape | Warehouse Stationery',
                'url': 'https://www.warehousestationery.co.nz/c/office-products/postage-packaging',
                'content': 'WS Packaging Tape Tan 48mm X 100m.\n\n$7.49\nWS Packaging Tape Tan 48mm X 100m',
                'score': 0.5,
                '_rank': 99,
            }
            product_id = store_search_result(
                con, run_id, ids['warehousestationery'], comp,
                'packaging tape tan 48mm 100m', 1, product_result, [product_result, category_result]
            )
            self.assertEqual(product_id, existing_id)
            row = con.execute('select * from products where id=?', (product_id,)).fetchone()
            self.assertEqual(row['price'], 6.49)
            metadata = json.loads(row['source_metadata_json'])
            self.assertTrue(metadata['price_overwrite_guarded'])
            self.assertEqual(metadata['guarded_supplemental_price'], 7.49)
            observations = [r['price_incl_gst'] for r in con.execute('select * from price_observations where product_id=?', (product_id,))]
            self.assertEqual(observations, [7.49])

            ambiguous_result = dict(product_result, content='Prices $8.49 and $9.49')
            store_search_result(
                con, run_id, ids['warehousestationery'], comp,
                'packaging tape tan 48mm 100m', 1, ambiguous_result, [ambiguous_result]
            )
            row = con.execute('select * from products where id=?', (product_id,)).fetchone()
            self.assertEqual(row['price'], 6.49)
            metadata = json.loads(row['source_metadata_json'])
            self.assertTrue(metadata['price_ambiguous'])
            self.assertTrue(metadata['price_overwrite_guarded'])
            observations = [r['price_incl_gst'] for r in con.execute('select * from price_observations where product_id=?', (product_id,))]
            self.assertEqual(observations, [7.49, 8.49])

            multipack_category = {
                'title': 'Search Results | Warehouse Stationery',
                'url': 'https://www.warehousestationery.co.nz/search?q=tapo',
                'content': 'Brother Label Maker Pink\nWS Packaging Tape Tan 48mm X 100m 6 Pack\n\n$20.99\nDymo Tape',
                'score': 0.5,
                '_rank': 99,
            }
            store_search_result(
                con, run_id, ids['warehousestationery'], comp,
                'packaging tape tan 48mm 100m', 1, product_result, [product_result, multipack_category]
            )
            row = con.execute('select * from products where id=?', (product_id,)).fetchone()
            self.assertEqual(row['price'], 6.49)
            observations = [r['price_incl_gst'] for r in con.execute('select * from price_observations where product_id=?', (product_id,))]
            self.assertEqual(observations, [7.49, 8.49])
            con.close()
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def test_quantity_and_unit_price(self):
        self.assertEqual(parse_quantity('OfficeMax Tape 48mm x 100m'), (100.0, 'metre'))
        self.assertEqual(parse_quantity('Hot Cups 400ml Carton of 500'), (500.0, 'item'))
        self.assertEqual(parse_quantity('Notebook 200 Pages'), (200.0, 'page'))
        price, unit = unit_price(10.0, 'Tape 48mm x 100m')
        self.assertEqual(unit, 'metre')
        self.assertAlmostEqual(price, 0.1)

    def test_simplified_fallback_includes_paper_size_without_house_brand(self):
        q1, q2 = build_search_queries('OfficeMax A4 200gsm 10 Assorted Colours Premium Coloured Card Paper, Pack of 100', 'OfficeMax')
        self.assertNotIn('officemax', q2.lower())
        self.assertEqual(q2, 'coloured card a4')

    def test_product_query_variants_are_specific_then_broad(self):
        variants = build_product_query_variants('OfficeMax Medium Duty Packaging Tape 48mm x 100m Clear', 'OfficeMax')
        self.assertEqual(variants[0], 'packaging tape medium duty clear 48mm 100m')
        self.assertEqual(variants[1], 'packaging tape 48mm 100m')
        self.assertEqual(variants[2], 'packaging tape')

    def test_sitemap_query_ranking_finds_plain_tape_and_memo_refill(self):
        urls = [
            'https://www.warehousestationery.co.nz/p/ws-packaging-tape-on-dispenser-clear-48mm-x-100m/W2892249.html',
            'https://www.warehousestationery.co.nz/p/ws-packaging-tape-clear-48mm-x-100m/W2892246.html',
            'https://www.warehousestationery.co.nz/p/ws-foldback-clips-15mm-12-pack/W2213332.html',
            'https://www.warehousestationery.co.nz/p/ws-memo-cube-refill-half-size-multi-coloured/W1.html',
            'https://www.warehousestationery.co.nz/p/ws-memo-cube-full-size-complete-multi-coloured/W2.html',
        ]
        tape = 'OfficeMax Medium Duty Packaging Tape 48mm x 100m Clear'
        ranked = select_ws_candidates_for_queries(tape, build_product_query_variants(tape, 'OfficeMax'), urls, 3)
        self.assertIn('W2892246', ranked[0][0])
        self.assertTrue(any('W2892246' in url for url, _s in ranked[:3]))
        cube = 'OfficeMax Memo Cube Refill 97x97mm Half Size Pastel Colours'
        ranked = select_ws_candidates_for_queries(cube, build_product_query_variants(cube, 'OfficeMax'), urls, 3)
        self.assertTrue(any('memo-cube-refill-half-size' in url for url, _s in ranked[:3]))

    def test_sitemap_candidate_hydrates_same_url_manual_price(self):
        tmp = tempfile.NamedTemporaryFile(suffix='.sqlite', delete=False)
        tmp.close()
        try:
            con = connect(Path(tmp.name)); init_db(con)
            ids = upsert_retailers(con, {
                'officemax': {'name': 'OfficeMax', 'website': 'https://comp.example', 'is_us': False},
                'warehousestationery': {'name': 'Warehouse Stationery', 'website': 'https://ws.example', 'is_us': True},
            })
            comp_id = upsert_product(con, ids['officemax'], {
                'product_url': 'https://comp.example/tape', 'name': 'OfficeMax Packaging Tape 48mm x 100m Clear',
                'brand': 'OFFICEMAX', 'source': 'jsonld'
            })
            url = 'https://www.warehousestationery.co.nz/p/ws-packaging-tape-clear-48mm-x-100m/W2892246.html'
            upsert_product(con, ids['warehousestationery'], {
                'product_url': url, 'name': 'WS Packaging Tape Clear 48mm X 100m', 'brand': 'WS',
                'price': 6.49, 'source': 'manual_csv'
            })
            run_id = create_run(con, notes='test')
            comp = con.execute('select * from products where id=?', (comp_id,)).fetchone()
            product_id = store_sitemap_candidate(con, run_id, ids['warehousestationery'], comp, url, 'packaging tape 48mm 100m', 1, 1.0)
            row = con.execute('select * from products where id=?', (product_id,)).fetchone()
            self.assertEqual(row['price'], 6.49)
            self.assertEqual(row['source'], 'search')
            metadata = json.loads(row['source_metadata_json'])
            self.assertEqual(metadata['retrieval_source'], 'ws_sitemap')
            self.assertEqual(metadata['hydrated_from_source'], 'manual_csv')
            missing_id = store_sitemap_candidate(con, run_id, ids['warehousestationery'], comp, url.replace('W2892246', 'w9999999'), 'packaging tape', 2, 0.5)
            missing = con.execute('select * from products where id=?', (missing_id,)).fetchone()
            self.assertIsNone(missing['price'])
            self.assertTrue(missing['product_url'].endswith('/W9999999.html'))
            con.close()
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def test_sitemap_snippet_mention_extracts_price_without_fetching(self):
        tmp = tempfile.NamedTemporaryFile(suffix='.sqlite', delete=False)
        tmp.close()
        try:
            con = connect(Path(tmp.name)); init_db(con)
            ids = upsert_retailers(con, {'officemax': {'name': 'OfficeMax', 'website': 'https://comp.example', 'is_us': False}})
            comp_id = upsert_product(con, ids['officemax'], {
                'product_url': 'https://comp.example/clips', 'name': 'OfficeMax Metal Foldback Clip 15mm Black/Silver, Box of 12',
                'brand': 'OFFICEMAX', 'source': 'jsonld'
            })
            comp = con.execute('select * from products where id=?', (comp_id,)).fetchone()
            results = [{'title': 'Pins & Clips', 'url': 'https://www.warehousestationery.co.nz/c/clips',
                        'content': 'Foldback Clips 15mm 12 Pack $4.99 WS Foldback Clips 15mm. Metal Clip Magnetic 4 Pack $6.99'}]
            urls = ['https://www.warehousestationery.co.nz/p/ws-foldback-clips-15mm-12-pack/W2213332.html']
            found = extract_sitemap_price_mentions(comp, results, urls)
            self.assertEqual(len(found), 1)
            self.assertIn('foldback-clips-15mm-12-pack', found[0]['url'])
            self.assertIn('$4.99', found[0]['content'])
            con.close()
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def test_search_storage_match_type_unit_prices_and_manual_comparison(self):
        tmp = tempfile.NamedTemporaryFile(suffix='.sqlite', delete=False)
        tmp.close()
        try:
            con = connect(Path(tmp.name))
            init_db(con)
            ids = upsert_retailers(con, {
                'officemax': {'name': 'OfficeMax', 'website': 'https://comp.example', 'is_us': False},
                'warehousestationery': {'name': 'Warehouse Stationery', 'website': 'https://ws.example', 'is_us': True},
            })
            comp_id = upsert_product(con, ids['officemax'], {
                'product_url': 'https://comp.example/tape', 'name': 'OfficeMax Packaging Tape 48mm x 100m Clear',
                'brand': 'OFFICEMAX', 'price': 5.62, 'source': 'jsonld'
            })
            run_id = create_run(con, notes='test')
            comp = con.execute('select * from products where id=?', (comp_id,)).fetchone()
            result = {
                'title': 'WS Packaging Tape 48mm x 100m Clear',
                'url': 'https://www.warehousestationery.co.nz/p/ws-packaging-tape-48mm-x-100m-clear/W123.html',
                'content': 'Now $6.00 incl GST',
                'score': 0.9,
                '_rank': 1,
            }
            search_id = store_search_result(con, run_id, ids['warehousestationery'], comp, 'packaging tape 48mm 100m', 1, result)
            manual_id = upsert_product(con, ids['warehousestationery'], {
                'product_url': result['url'], 'name': 'WS Packaging Tape 48mm x 100m Clear', 'brand': 'WS',
                'price': 6.00, 'source': 'manual_csv'
            })
            self.assertNotEqual(search_id, manual_id)  # same URL can coexist across evidence sources
            config = {'matching': {'auto_threshold': 0.82, 'review_threshold': 0.60, 'close_second_delta': 0.05}}
            summary = run_matching(con, run_id, ids['officemax'], ids['warehousestationery'], config)
            row = con.execute('select * from product_matches where run_id=?', (run_id,)).fetchone()
            self.assertEqual(row['match_type'], 'equivalent')
            self.assertEqual(row['brand_segment'], 'house_brand')
            self.assertEqual(row['price_source'], 'manual_csv')  # manual source preferred over duplicate search row
            self.assertEqual(row['unit_type'], 'metre')
            self.assertIsNotNone(row['competitor_unit_price'])
            self.assertIsNotNone(row['ws_unit_price'])
            comparison = compare_manual_search_prices(con, ids['warehousestationery'])
            self.assertEqual(comparison['counts']['compared'], 1)
            self.assertEqual(comparison['counts']['matches'], 1)
            self.assertGreaterEqual(summary['auto_matched'], 0)
            con.close()
        finally:
            Path(tmp.name).unlink(missing_ok=True)


if __name__ == '__main__':
    unittest.main()
