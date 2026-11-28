import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.db import connect, init_db, upsert_product, upsert_retailers
from ws_analyst.matching import stale_search_price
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
