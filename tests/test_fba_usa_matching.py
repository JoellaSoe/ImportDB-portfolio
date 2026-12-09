import ast
import sqlite3
import unittest
from collections import defaultdict
from pathlib import Path


class FbaUsaMatchingTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        # SQLite does not provide MySQL's collation; live MySQL verification is
        # required for compatibility between the catalog and shipment columns.
        self.db.create_collation('utf8mb4_general_ci',
                                 lambda a, b: (a.lower() > b.lower()) - (a.lower() < b.lower()))
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
            CREATE TABLE fba_usa_shipments (id INTEGER, status TEXT);
            CREATE TABLE fba_usa_shipment_items (
                id INTEGER, shipment_id INTEGER, asin TEXT, sku TEXT,
                quantity INTEGER, deducted_quantity INTEGER, idProductInfo INTEGER,
                inventory_item_id INTEGER, asin_us TEXT, product_title TEXT,
                inventory_multiplier INTEGER);
            CREATE TABLE ProductInfo (
                idProductInfo INTEGER, inventory_item_id INTEGER, ASIN TEXT,
                ASIN_US TEXT, ProductTitle TEXT, Modelnumber TEXT,
                inventory_multiplier INTEGER);
            CREATE TABLE ProductInventory (idProductInfo INTEGER, GlobalUSA INTEGER);
            INSERT INTO fba_usa_shipments VALUES (1, 'draft');
            INSERT INTO fba_usa_shipment_items VALUES
                (1, 1, 'B0TEST0006', 'sku', 5, NULL, NULL, NULL, NULL, NULL, 1);
            INSERT INTO ProductInfo VALUES
                (10, 100, 'OTHER', 'TYPO', 'Product', 'Model', 2);
            INSERT INTO ProductInventory VALUES (10, 40);
        ''')
        source = (Path(__file__).resolve().parents[1] / 'current_app/fba_usa.py').read_text(encoding='utf-8')
        tree = ast.parse(source)
        function = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                        and n.name == 'fetch_fba_usa_items_by_shipment')
        namespace = {'defaultdict': defaultdict, 'fetch_all': self.fetch_all}
        exec(compile(ast.Module(body=[function], type_ignores=[]), '<matching>', 'exec'), namespace)
        self.load = namespace[function.name]

    def fetch_all(self, sql, params):
        return [dict(row) for row in self.db.execute(sql.replace('%s', '?'), params)]

    def test_correction_is_visible_on_next_load_without_changing_snapshot(self):
        self.assertIsNone(self.load([1])[1][0]['idProductInfo'])
        self.db.execute("UPDATE ProductInfo SET ASIN_US = 'B0TEST0006'")
        item = self.load([1])[1][0]
        self.assertEqual((item['idProductInfo'], item['inventory_item_id'],
                          item['GlobalUSA'], item['inventory_multiplier']), (10, 100, 40, 2))
        self.assertIsNone(self.db.execute('SELECT idProductInfo FROM fba_usa_shipment_items').fetchone()[0])
        self.db.execute("UPDATE ProductInfo SET ASIN_US = 'CHANGED'")
        self.assertIsNone(self.load([1])[1][0]['idProductInfo'])

    def test_us_asin_wins_over_fallback_and_lowest_id_breaks_ties(self):
        self.db.execute("UPDATE ProductInfo SET ASIN = 'B0TEST0006'")
        self.assertEqual(self.load([1])[1][0]['idProductInfo'], 10)
        self.db.executescript('''
            INSERT INTO ProductInfo VALUES (20, 100, '', 'B0TEST0006', 'US', '', 3);
            INSERT INTO ProductInfo VALUES (30, 100, '', 'B0TEST0006', 'Duplicate', '', 4);
        ''')
        self.assertEqual(self.load([1])[1][0]['idProductInfo'], 20)

    def test_linked_set_has_its_own_stock_after_rematching(self):
        self.db.execute("UPDATE ProductInfo SET ASIN = 'B0TEST0006'")
        self.db.executescript("""
            INSERT INTO ProductInfo VALUES (20, 100, '', 'B0TEST0006', 'Set', '', 5);
            INSERT INTO ProductInventory VALUES (20, 3);
        """)
        item = self.load([1])[1][0]
        self.assertEqual((item['idProductInfo'], item['GlobalUSA']), (20, 3))
        self.db.execute("UPDATE fba_usa_shipments SET status = 'deducted'")
        self.db.execute("UPDATE fba_usa_shipment_items SET idProductInfo=10, inventory_item_id=100")
        item = self.load([1])[1][0]
        self.assertEqual((item['idProductInfo'], item['GlobalUSA']), (10, 40))

    def test_deducted_shipment_keeps_saved_match_and_multiplier(self):
        self.db.execute("UPDATE fba_usa_shipments SET status = 'deducted'")
        self.db.execute('''UPDATE fba_usa_shipment_items SET idProductInfo = 10,
            inventory_item_id = 100, asin_us = 'SAVED', inventory_multiplier = 7''')
        item = self.load([1])[1][0]
        self.assertEqual((item['idProductInfo'], item['asin_us'], item['inventory_multiplier']),
                         (10, 'SAVED', 7))

    def test_empty_selection(self):
        self.assertEqual(self.load([]), {})


if __name__ == '__main__':
    unittest.main()
