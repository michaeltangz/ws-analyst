import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.db import connect, create_run, init_db, insert_page_visit, insert_promotion, upsert_retailers
from ws_analyst.extraction import ExtractionResult, PromotionRecord, apply_promotion_placements
from ws_analyst.placement import (
    homepage_promotion_rows,
    is_probable_product_url,
    prepare_surface_placements,
    target_type_for_url,
)


class PlacementTests(unittest.TestCase):
    def test_product_and_category_target_detection(self):
        self.assertTrue(is_probable_product_url('https://www.officemax.co.nz/A/B/Product-123456'))
        self.assertFalse(is_probable_product_url('https://www.officemax.co.nz/Paper'))
        self.assertEqual(target_type_for_url('https://www.officemax.co.nz/A/B/Product-123456'), 'product')
        self.assertEqual(target_type_for_url('https://www.officemax.co.nz/promotions?cat=paper'), 'promotion_category')
        self.assertEqual(target_type_for_url('https://www.officemax.co.nz/Paper'), 'category_or_campaign')

    def test_prepare_surface_placements_dedupes_and_assigns_dom_positions(self):
        raw = [
            {
                'name': '', 'url': '/Paper?banner_source=cms&banner_medium=dt-hpcategory', 'slot': 'Row4Column1',
                'screenshot_region': {'x': 1, 'y': 2, 'width': 100, 'height': 50},
            },
            {
                'name': 'Paper', 'url': '/Paper?banner_source=cms&banner_medium=dt-hpcategory', 'slot': 'Row4Column1',
                'screenshot_region': {'x': 1, 'y': 2, 'width': 100, 'height': 50},
            },
            {
                'name': 'Product', 'url': '/A/B/Product-123456?banner_id=x', 'slot': 'Row2Column1',
                'screenshot_region': {'x': 200, 'y': 2, 'width': 100, 'height': 50},
            },
        ]
        rows = prepare_surface_placements(raw, 'homepage_tile', 'https://www.officemax.co.nz/')
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]['position_index'], 1)
        self.assertEqual(rows[1]['position_index'], 2)
        self.assertEqual(rows[0]['name'], 'Paper')
        self.assertEqual(rows[0]['url'], 'https://www.officemax.co.nz/Paper')
        self.assertEqual(rows[1]['target_type'], 'product')
        self.assertEqual(rows[0]['screenshot_region']['coordinate_space'], 'document_css_pixels')

    def test_apply_promotion_placements_by_url_and_product_code(self):
        result = ExtractionResult(
            retailer='OfficeMax',
            source_page_url='https://www.officemax.co.nz/promotions',
            promotions=[
                PromotionRecord(
                    product_name='OfficeMax Tape',
                    product_url='https://www.officemax.co.nz/A/B/OfficeMax-Tape-1313835',
                    evidence_text='saved evidence',
                )
            ],
        )
        placements = [{
            'surface': 'promotions_page',
            'product_code': '1313835',
            'name': 'OfficeMax Tape',
            'url': 'https://www.officemax.co.nz/A/B/OfficeMax-Tape-1313835',
            'position_index': 7,
            'screenshot_region': {'x': 1, 'y': 2, 'width': 3, 'height': 4},
        }]
        apply_promotion_placements(result, placements, 'https://www.officemax.co.nz/promotions')
        item = result.promotions[0]
        self.assertEqual(item.surface, 'promotions_page')
        self.assertEqual(item.position_index, 7)
        self.assertEqual(item.screenshot_region['width'], 3)

    def test_homepage_rows_carry_surface_and_position(self):
        rows = homepage_promotion_rows([
            {
                'surface': 'homepage_tile', 'name': 'Cafe & Catering Deals', 'url': 'https://www.officemax.co.nz/promotions?cat=cafe-catering',
                'position_index': 2, 'target_type': 'promotion_category', 'slot': 'Row1',
                'screenshot_region': {'x': 1, 'y': 2, 'width': 3, 'height': 4}, 'banner_campaign': 'com', 'banner_id': 'cafe',
            }
        ])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['surface'], 'homepage_tile')
        self.assertEqual(rows[0]['position_index'], 2)
        self.assertIsNone(rows[0]['promo_label'])
        self.assertIn('target_type=promotion_category', rows[0]['evidence_text'])

    def test_promotion_schema_and_insert_include_placement(self):
        tmp = tempfile.NamedTemporaryFile(suffix='.sqlite', delete=False)
        tmp.close()
        try:
            con = connect(Path(tmp.name))
            init_db(con)
            ids = upsert_retailers(con, {'officemax': {'name': 'OfficeMax', 'website': 'https://www.officemax.co.nz/', 'is_us': False}})
            run_id = create_run(con, notes='placement test')
            page_id = insert_page_visit(con, run_id, ids['officemax'], 'https://www.officemax.co.nz/promotions', 200, None, None, False, None)
            promotion_id = insert_promotion(con, run_id, ids['officemax'], page_id, {
                'source_page_url': 'https://www.officemax.co.nz/promotions',
                'product_name': 'Tape',
                'product_url': 'https://www.officemax.co.nz/A/B/Tape-123456',
                'evidence_text': 'evidence',
                'surface': 'promotions_page',
                'position_index': 3,
                'screenshot_region': {'x': 1, 'y': 2, 'width': 3, 'height': 4},
            })
            row = con.execute('select surface,position_index,screenshot_region_json from promotions where id=?', (promotion_id,)).fetchone()
            self.assertEqual(row['surface'], 'promotions_page')
            self.assertEqual(row['position_index'], 3)
            self.assertIn('"width": 3', row['screenshot_region_json'])
            con.close()
        finally:
            Path(tmp.name).unlink(missing_ok=True)


if __name__ == '__main__':
    unittest.main()
