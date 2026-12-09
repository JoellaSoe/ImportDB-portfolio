import ast
import logging
import sqlite3
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace


APP_DIR = Path(__file__).resolve().parents[1] / 'current_app'
sys.path.insert(0, str(APP_DIR))
from linked_product_pricing import LINKED_PRODUCT_PURCHASE_ID, insert_linked_product_purchase_detail


class CursorAdapter:
    """Run the route's SQL on a disposable database, adapting MySQL syntax."""

    def __init__(self, cursor):
        self.cursor = cursor

    def execute(self, sql, params=()):
        self.cursor.execute(sql.replace('%s', '?').replace('FOR UPDATE', '').replace('GREATEST(', 'MAX('),
                            tuple(str(value) if isinstance(value, Decimal) else value for value in params))

    def fetchone(self):
        row = self.cursor.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self):
        return [dict(row) for row in self.cursor.fetchall()]

    def __getattr__(self, name):
        return getattr(self.cursor, name)


class LinkedProductPricingTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
            PRAGMA foreign_keys = ON;
            CREATE TABLE ProductInfo (idProductInfo INTEGER PRIMARY KEY, ProductTitle TEXT,
                ASIN TEXT, ASIN_US TEXT, inventory_item_id INTEGER, inventory_multiplier INTEGER);
            CREATE TABLE ProductInventory (idProductInfo INTEGER PRIMARY KEY);
            CREATE TABLE Purchases (purchase_id INTEGER PRIMARY KEY, date_of_purchase TEXT);
            CREATE TABLE PurchaseDetails (purchase_detail_id INTEGER PRIMARY KEY,
                purchase_id INTEGER REFERENCES Purchases(purchase_id), idProductInfo INTEGER,
                quantity_ordered INTEGER, price_per_unit TEXT, currency TEXT, price_includes_tax INTEGER);
            INSERT INTO ProductInfo VALUES (1, 'Toy', 'BASE', 'US', 10, 1),
                (2, 'Related pack', 'PACK', NULL, 10, 4), (3, 'Unrelated', 'OTHER', NULL, 99, 1);
            INSERT INTO Purchases VALUES (190, '2025-01-01'), (191, '2026-02-01'), (192, '2026-03-01');
            INSERT INTO PurchaseDetails VALUES (1, 191, 1, 25, '1.75', 'GBP', 1),
                (2, 192, 1, 25, '2.25', 'GBP', 1), (3, 192, 3, 25, '9.99', 'EUR', 0);
        ''')
        self.messages = []
        self.form = {}
        conn = SimpleNamespace(autocommit=True, cursor=lambda **kwargs: CursorAdapter(self.db.cursor()),
                               rollback=self.db.rollback, commit=self.db.commit)
        tree = ast.parse((APP_DIR / 'routes/product_admin.py').read_text(encoding='utf-8'))
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'add_product_set')
        node.decorator_list = []
        namespace = dict(request=SimpleNamespace(form=self.form), get_db=lambda: conn,
                         flash=lambda message, level: self.messages.append((message, level)),
                         redirect=lambda path: path, url_for=lambda endpoint, idProductInfo: idProductInfo,
                         log_audit_tx=lambda *args, **kwargs: None, _row_json_safe=lambda row: row,
                         current_app=SimpleNamespace(logger=logging.getLogger('linked-product-test')), logging=logging,
                         LINKED_PRODUCT_PURCHASE_ID=LINKED_PRODUCT_PURCHASE_ID,
                         insert_linked_product_purchase_detail=insert_linked_product_purchase_detail)
        exec(compile(ast.Module(body=[node], type_ignores=[]), '<linked-product-route>', 'exec'), namespace)
        self.route = namespace['add_product_set']

    def create(self, amount, asin='NEW', source=1):
        self.form.update(set_asin=asin, set_amount=str(amount))
        return self.route(source)

    def purchase_lines(self):
        return [tuple(row) for row in self.db.execute('''
            SELECT idProductInfo, quantity_ordered, price_per_unit, currency, price_includes_tax
            FROM PurchaseDetails WHERE purchase_id = 190 ORDER BY purchase_detail_id
        ''')]

    def test_set_uses_latest_source_price_times_pack_size(self):
        product = self.create(4)
        self.assertEqual(self.purchase_lines(), [(product, 1, '9.00', 'GBP', 1)])
        self.assertEqual(self.create(4), 1)  # Repeated submit cannot add another line.
        self.assertEqual(len(self.purchase_lines()), 1)

    def test_us_version_inherits_single_unit_price(self):
        product = self.create(1, asin='US')
        self.assertEqual(self.purchase_lines(), [(product, 1, '2.25', 'GBP', 1)])
        self.assertIsNone(self.db.execute('SELECT ASIN_US FROM ProductInfo WHERE idProductInfo=1').fetchone()[0])

    def test_shared_pack_price_is_normalized_to_individual_units(self):
        self.db.execute('DELETE FROM PurchaseDetails WHERE idProductInfo = 1')
        self.db.execute("INSERT INTO PurchaseDetails VALUES (4, 192, 2, 1, '9.50', 'EUR', 0)")
        self.db.commit()
        product = self.create(3)
        self.assertEqual(self.purchase_lines(), [(product, 1, '7.13', 'EUR', 0)])

    def test_missing_price_is_blank_and_does_not_use_unrelated_product(self):
        self.db.execute('DELETE FROM PurchaseDetails WHERE idProductInfo = 1')
        self.db.commit()
        product = self.create(2)
        self.assertEqual(self.purchase_lines(), [(product, 1, None, None, None)])

    def test_purchase_insert_failure_rolls_back_product_and_us_asin_move(self):
        self.db.execute("""CREATE TRIGGER fail_purchase BEFORE INSERT ON PurchaseDetails
            WHEN NEW.purchase_id = 190 BEGIN SELECT RAISE(ABORT, 'Test failure'); END""")
        with self.assertLogs('linked-product-test', level='ERROR'):
            self.assertEqual(self.create(1, asin='US'), 1)
        self.assertEqual(self.purchase_lines(), [])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM ProductInventory').fetchone()[0], 0)
        self.assertEqual(self.db.execute('SELECT ASIN_US FROM ProductInfo WHERE idProductInfo=1').fetchone()[0], 'US')


if __name__ == '__main__':
    unittest.main()
