import ast
import sqlite3
import unittest
from pathlib import Path


class Cursor:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def execute(self, sql, args):
        sql = sql.replace('%s', '?').replace('(NOW() - INTERVAL 1 DAY)', "datetime('now', '-1 day')")
        self.result = self.db.execute(sql, args)

    def fetchall(self):
        return [dict(row) for row in self.result.fetchall()]


class Connection:
    def __init__(self, db):
        self.db = db

    def cursor(self, **kwargs):
        return Cursor(self.db)


class AmazonRefreshProductInventoryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.executescript('''
            CREATE TABLE skus (sku_id INTEGER, seller_sku TEXT, asin TEXT, marketplace_id TEXT, is_active INTEGER);
            CREATE TABLE inventory_am (sku_id INTEGER, total_quantity INTEGER, inbound_quantity INTEGER);
            CREATE TABLE ProductInfo (idProductInfo INTEGER, inventory_item_id INTEGER, ASIN TEXT, ASIN_US TEXT);
            CREATE TABLE Inventory (inventory_item_id INTEGER, Importtoys INTEGER, Amazon INTEGER, GlobalUSA INTEGER);
            CREATE TABLE ProductInventory (idProductInfo INTEGER, Amazon INTEGER, GlobalUSA INTEGER);
            CREATE TABLE offers (sku_id INTEGER, marketplace_id TEXT, seller_id TEXT, listing_price INTEGER, last_updated TEXT);
            CREATE TABLE fees_estimates (sku_id INTEGER, marketplace_id TEXT, listing_price INTEGER, updated_at TEXT);
            INSERT INTO skus VALUES (1,'empty-set','SET','US',1),(2,'stocked-single','SINGLE','US',1),(3,'shared-pieces','PIECES','US',1);
            INSERT INTO ProductInfo VALUES (10,100,'SET',''),(20,100,'SINGLE',''),(30,200,'PIECES','');
            INSERT INTO Inventory VALUES (100,0,99,99),(200,10,0,0);
            INSERT INTO ProductInventory VALUES (10,0,0),(20,0,7),(30,0,0);
            ALTER TABLE ProductInfo ADD COLUMN deleted_at TEXT;
            CREATE VIEW active_products AS SELECT * FROM ProductInfo WHERE deleted_at IS NULL;
            INSERT INTO offers VALUES (1,'US','seller',10,'2020-01-01'),(2,'US','seller',10,'2020-01-02'),(3,'US','seller',10,'2020-01-03');
        ''')
        path = Path(__file__).resolve().parents[1] / 'apis/api/amazon.py'
        tree = ast.parse(path.read_text(encoding='utf-8'))
        functions = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in {'pick_skus_for_offers_refresh','pick_skus_for_fees_refresh'}]
        self.functions = {}
        exec(compile(ast.Module(body=functions,type_ignores=[]),str(path),'exec'),self.functions)

    def check_priority(self, name):
        result = self.functions[name](Connection(self.db),'US',3,'seller')
        self.assertEqual(list(result),['stocked-single','shared-pieces','empty-set'])
        self.db.execute('UPDATE ProductInventory SET Amazon=4 WHERE idProductInfo=10')
        result = self.functions[name](Connection(self.db),'US',3,'seller')
        self.assertEqual(list(result),['empty-set','stocked-single','shared-pieces'])

    def test_offers_priority_tracks_each_product_and_shared_pieces(self):
        self.check_priority('pick_skus_for_offers_refresh')

    def test_fees_priority_tracks_each_product_and_shared_pieces(self):
        self.check_priority('pick_skus_for_fees_refresh')


if __name__ == '__main__':
    unittest.main()
