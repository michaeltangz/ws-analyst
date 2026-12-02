import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.db import connect, init_db, upsert_product, upsert_retailers
from ws_analyst.matching import dimension_pair_similarity, format_incompatibility, stale_search_price
from ws_analyst.product_types import core_product_type, same_core_product_type


class ProductTypeGapRuleTests(unittest.TestCase):
    def test_same_type_rejection_examples(self):
        whiteboard = 'OfficeMax Acrylic Whiteboard Magnetic 1200 x 1500mm'
        self.assertEqual(core_product_type(whiteboard), 'whiteboard')
        self.assertTrue(same_core_product_type(whiteboard, 'Boyd Visuals Porcelain Whiteboard 1200 x 1500mm'))
        self.assertFalse(same_core_product_type(whiteboard, 'Apple Barrel Acrylic Glow Paint 60ml'))

        cups = 'OfficeMax Hot Paper Cups Double Wall 400ml, Carton of 500'
        self.assertEqual(core_product_type(cups), 'paper cup')
        self.assertTrue(same_core_product_type(cups, 'WS Hot Cups Double Wall 400ml'))
        self.assertFalse(same_core_product_type(cups, 'WS A4 Copy Paper 80gsm'))

    def test_format_incompatibility_examples(self):
        tape = 'OfficeMax Medium Duty Packaging Tape 48mm x 100m Clear'
        self.assertIn('dispenser', format_incompatibility(tape, 'WS Packaging Tape On Dispenser Clear 48mm X 100m'))
        self.assertIsNone(format_incompatibility(tape, 'WS Packaging Tape Clear 48mm X 100m'))

        refill = 'OfficeMax Memo Cube Refill 97x97mm Half Size Pastel Colours'
        self.assertIn('holder', format_incompatibility(refill, 'WS Memo Cube Full Size Complete Multi Coloured'))
        self.assertIsNone(format_incompatibility(refill, 'WS Memo Cube Refill Half Size Multi Coloured'))

        wallboard = 'OfficeMax Porcelain Whiteboard Magnetic 900 x 1200mm'
        self.assertIn('mobile', format_incompatibility(wallboard, 'Boyd Visuals Porcelain Mobile Whiteboard 900 x 1200mm'))
        self.assertIsNone(format_incompatibility(wallboard, 'Boyd Visuals Porcelain Whiteboard 900 x 1200mm'))

        first_aid = 'OfficeMax Vehicle & Lone Worker First Aid Kit 27 Piece'
        self.assertIsNone(format_incompatibility(first_aid, 'Protec Complete First Aid Kit'))
        self.assertIsNone(format_incompatibility(tape, 'WS Packaging Tape Clear 48mm X 100m', ['tape core']))
        planner = 'OfficeMax Dated Year Planner Double Sided Laminated 990x700mm 2027'
        self.assertIn('weekly', format_incompatibility(planner, 'WS Weekly Planner Black'))
        self.assertIsNone(format_incompatibility(planner, 'WS 2027 Wall Planner 1000x700mm'))

    def test_near_dimension_similarity_prefers_close_planner_size(self):
        comp = 'OfficeMax Dated Year Planner Double Sided Laminated 990x700mm 2027'
        close = dimension_pair_similarity(comp, 'WS 2027 Wall Planner 1000x700mm')
        wrong = dimension_pair_similarity(comp, 'WS 2027 Wall Planner 420x297mm')
        self.assertGreater(close, 0.8)
        self.assertEqual(wrong, 0.0)

    def test_stale_search_price_threshold(self):
        tmp = tempfile.NamedTemporaryFile(suffix='.sqlite', delete=False)
        tmp.close()
        try:
            con = connect(Path(tmp.name)); init_db(con)
            ids = upsert_retailers(con, {'warehousestationery': {'name': 'Warehouse Stationery', 'website': 'https://ws.example', 'is_us': True}})
            old = (datetime.now(timezone.utc) - timedelta(days=15)).isoformat(timespec='seconds')
            fresh = datetime.now(timezone.utc).isoformat(timespec='seconds')
            old_id = upsert_product(con, ids['warehousestationery'], {
                'product_url': 'https://ws.example/p/old/W1.html', 'name': 'Old Tape', 'price': 2.0,
                'source': 'search', 'source_date': old,
            })
            fresh_id = upsert_product(con, ids['warehousestationery'], {
                'product_url': 'https://ws.example/p/fresh/W2.html', 'name': 'Fresh Tape', 'price': 2.0,
                'source': 'search', 'source_date': fresh,
            })
            old_row = con.execute('select * from products where id=?', (old_id,)).fetchone()
            fresh_row = con.execute('select * from products where id=?', (fresh_id,)).fetchone()
            self.assertTrue(stale_search_price(old_row))
            self.assertFalse(stale_search_price(fresh_row))
            con.close()
        finally:
            Path(tmp.name).unlink(missing_ok=True)


if __name__ == '__main__':
    unittest.main()
