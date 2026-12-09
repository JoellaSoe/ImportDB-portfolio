"""Exercise the production view logic without importing the full application."""
import ast
import json
import logging
from pathlib import Path
import sqlite3
import unittest

from flask import Flask, request, url_for


SOURCE = ast.parse((Path(__file__).resolve().parents[1] / 'current_app/routes/purchasing.py').read_text(encoding='utf-8'))


def load_function(name, namespace, parent=None):
    files = Path(__file__).resolve().parents[1] / 'current_app/routes/product_admin.py'
    nodes = parent.body if parent else ast.parse(files.read_text(encoding='utf-8')).body
    node = next(n for n in nodes if isinstance(n, ast.FunctionDef) and n.name == name)
    node = ast.parse(ast.unparse(node)).body[0]
    node.decorator_list = []
    exec(compile(ast.Module(body=[node], type_ignores=[]), '<view>', 'exec'), namespace)
    return namespace[name]


class ProductHistoryPerformanceTests(unittest.TestCase):
    def test_latest_deleted_records_exclude_restored_products(self):
        connection = sqlite3.connect(':memory:')
        self.addCleanup(connection.close)
        connection.row_factory = sqlite3.Row
        # SQLite's JSON_EXTRACT already returns unquoted scalar values.
        connection.create_function('JSON_UNQUOTE', 1, lambda value: value)
        connection.executescript('''
            CREATE TABLE ProductInfo(idProductInfo INTEGER, deleted_at TEXT);
            CREATE TABLE ProductInfo_Audit(audit_id INTEGER PRIMARY KEY, product_id INTEGER,
                action TEXT, changed_by TEXT, changed_at TEXT, old_data TEXT);
            INSERT INTO ProductInfo VALUES (1,'deleted'),(2,NULL);
        ''')
        # Product 1 was deleted twice; 2 was restored; 3 is a legacy physical deletion.
        for audit_id, product_id, action in [(1,1,'DELETE'),(2,1,'UPDATE'),(3,1,'DELETE'),(4,2,'DELETE'),(5,3,'DELETE')]:
            connection.execute('INSERT INTO ProductInfo_Audit VALUES (?,?,?,?,?,?)',
                               (audit_id, product_id, action, 'user', str(audit_id), json.dumps({'ASIN':'B001','ProductTitle':'Toy'})))
        def fetch_all(sql, params=()):
            return [dict(row) for row in connection.execute(sql, params)]
        namespace = dict(logging=logging, fetch_all=fetch_all,
                         render_template=lambda template, **context: context)
        view = load_function('deleted_products', namespace)
        result = view()['deleted_records']
        self.assertEqual([row['audit_id'] for row in result], [5, 3])
        self.assertEqual(result[0]['product_title'], 'Toy')
        self.assertNotIn('old_data', result[0])

    def test_history_pages_preserve_filters_selection_and_all_records(self):
        app = Flask(__name__)
        app.add_url_rule('/purchase_management', 'purchase_management', lambda: '')
        parent = next(n for n in SOURCE.body if isinstance(n, ast.FunctionDef) and n.name == 'purchase_management')
        paginate = load_function('history_page', dict(request=request, url_for=url_for), parent)
        items = [{'id': i} for i in range(63)]
        found = []
        for number in range(1, 4):
            with app.test_request_context(f'/?purchase_page={number}&shipment_page=2&search_query=toy'):
                page, history = paginate(items, 'purchase_page', None, 'id')
                found.extend(page)
                self.assertLessEqual(len(page), 25)
                self.assertEqual(history['total'], 63)
                if history['next']:
                    self.assertIn('shipment_page=2', history['next'])
                    self.assertIn('search_query=toy', history['next'])
        self.assertEqual(found, items)
        with app.test_request_context('/'):
            page, history = paginate(items, 'purchase_page', 55, 'id')
            self.assertEqual(history['page'], 3)
            self.assertIn({'id': 55}, page)
        for query, expected in [('purchase_page=-1', 1), ('purchase_page=99999', 3), ('purchase_page=invalid', 1)]:
            with app.test_request_context('/?' + query):
                self.assertEqual(paginate(items, 'purchase_page', None, 'id')[1]['page'], expected)
        with app.test_request_context('/'):
            page, history = paginate([], 'purchase_page', None, 'id')
            self.assertEqual(page, [])
            self.assertIsNone(history['next'])


if __name__ == '__main__':
    unittest.main()
