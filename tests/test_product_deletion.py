import json
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "current_app"))
from product_deletion import mark_product_deleted, restore_marked_product


class Cursor:
    def __init__(self, cursor):
        self.cursor = cursor

    def execute(self, query, params=()):
        query = query.replace(" FOR UPDATE", "").replace("%s", "?").replace("UTC_TIMESTAMP(6)", "CURRENT_TIMESTAMP")
        self.cursor.execute(query, params)

    def fetchone(self):
        row = self.cursor.fetchone()
        return dict(row) if row else None


class ProductDeletionTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE ProductInfo (
                idProductInfo INTEGER PRIMARY KEY, ProductTitle TEXT, deleted_at TEXT
            );
            CREATE VIEW active_products AS SELECT * FROM ProductInfo WHERE deleted_at IS NULL;
            CREATE TABLE ProductInfo_Audit (
                audit_id INTEGER PRIMARY KEY, product_id INTEGER, action TEXT, old_data TEXT, new_data TEXT
            );
            CREATE TABLE container_upload_lines (
                line_id INTEGER PRIMARY KEY, idProductInfo INTEGER REFERENCES ProductInfo(idProductInfo)
            );
            INSERT INTO ProductInfo VALUES (1,'Original',NULL);
            INSERT INTO container_upload_lines VALUES (1,1);
        """)
        self.cursor = Cursor(self.connection.cursor())

    def tearDown(self):
        self.connection.close()

    def audit(self, cursor, **values):
        cursor.execute(
            "INSERT INTO ProductInfo_Audit(product_id,action,old_data,new_data) VALUES (%s,%s,%s,%s)",
            (values["product_id"], values["action"], json.dumps(values["old_data"]), json.dumps(values["new_data"])),
        )

    def product(self):
        self.cursor.execute("SELECT * FROM ProductInfo WHERE idProductInfo=1")
        return self.cursor.fetchone()

    def test_delete_is_idempotent_and_keeps_historical_relationships(self):
        self.assertTrue(mark_product_deleted(self.cursor, 1, self.audit))
        self.assertFalse(mark_product_deleted(self.cursor, 1, self.audit))
        self.cursor.execute("SELECT COUNT(*) AS count FROM active_products")
        self.assertEqual(self.cursor.fetchone()["count"], 0)
        self.cursor.execute("SELECT p.ProductTitle FROM container_upload_lines l JOIN ProductInfo p ON p.idProductInfo=l.idProductInfo")
        self.assertEqual(self.cursor.fetchone()["ProductTitle"], "Original")
        self.cursor.execute("SELECT COUNT(*) AS count FROM ProductInfo_Audit")
        self.assertEqual(self.cursor.fetchone()["count"], 1)

    def test_restore_preserves_later_edits_and_rejects_an_old_deletion(self):
        mark_product_deleted(self.cursor, 1, self.audit)
        self.cursor.execute("UPDATE ProductInfo SET ProductTitle='Edited' WHERE idProductInfo=1")
        restore_marked_product(self.cursor, self.product(), 1, self.audit)
        self.assertEqual(self.product()["ProductTitle"], "Edited")
        self.assertIsNone(self.product()["deleted_at"])
        mark_product_deleted(self.cursor, 1, self.audit)
        with self.assertRaises(ValueError):
            restore_marked_product(self.cursor, self.product(), 1, self.audit)
        self.assertIsNotNone(self.product()["deleted_at"])

    def test_audit_failure_can_roll_back_the_deletion(self):
        self.connection.commit()
        def fail(cursor, **values):
            raise RuntimeError("Audit unavailable")
        with self.assertRaises(RuntimeError):
            mark_product_deleted(self.cursor, 1, fail)
        self.connection.rollback()
        self.assertIsNone(self.product()["deleted_at"])


if __name__ == "__main__":
    unittest.main()
