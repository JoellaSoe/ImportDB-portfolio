import ast
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock
from flask import Flask, jsonify, request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'current_app'))
from container_stock import ContainerStockShortage, check_container_stock

def plan(pid, inventory, have, products, multiplier=1):
    return dict(product_id=pid, inventory_item_id=inventory, delta_products=products,
                delta_units=products * multiplier, inventory_multiplier=multiplier,
                product={'Importtoys': have, 'ASIN': f'ASIN{pid}'})

class StockWarningTests(unittest.TestCase):
    def test_combines_singles_and_multipacks_sharing_stock(self):
        with self.assertRaises(ContainerStockShortage) as caught:
            check_container_stock([plan(1, 10, 100, 80), plan(2, 10, 100, 10, 3)])
        self.assertEqual(caught.exception.items[0]['needed_units'], 110)
        self.assertEqual(caught.exception.items[0]['available_units'], 100)

    def test_exact_stock_and_net_releases_are_allowed(self):
        check_container_stock([plan(1, 10, 100, 80), plan(2, 10, 100, 10, 2)])
        check_container_stock([plan(1, 10, 0, -20), plan(2, 10, 0, 10, 2)])
        check_container_stock([plan(1, 10, -5, -10)])

    def test_separate_inventory_and_existing_negative_stock(self):
        with self.assertRaises(ContainerStockShortage) as caught:
            check_container_stock([plan(1, 10, 100, 10), plan(2, 20, -3, 1)])
        self.assertEqual(len(caught.exception.items), 1)
        self.assertEqual(caught.exception.items[0]['inventory_item_id'], 20)
        self.assertEqual(caught.exception.items[0]['available_units'], 0)

    def test_queue_shortage_rolls_back_line_and_keeps_queue_open(self):
        tree = ast.parse((ROOT / 'current_app/routes/container_queue.py').read_text(encoding='utf-8'))
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'container_product_queue_add_to_container')
        node.decorator_list = []
        row = {'status': 'open', 'idProductInfo': 1}
        cur = Mock()
        cur.fetchone.side_effect = [row, {'shipping_status': 'not_shipped'}]
        conn = Mock()
        conn.cursor.return_value = cur
        ns = dict(request=request, jsonify=jsonify, _safe_int=int, get_db=lambda: conn,
                  fetch_one=Mock(side_effect=[row, {'shipping_status': 'not_shipped'}]),
                  insert_container_line_from_queue_row=Mock(return_value=7),
                  reconcile_container_reservations_tx=Mock(side_effect=ContainerStockShortage([{'available_units': 1, 'needed_units': 10}])),
                  ContainerStockShortage=ContainerStockShortage, logging=Mock())
        exec(compile(ast.Module(body=[node], type_ignores=[]), '<queue-route>', 'exec'), ns)
        app = Flask(__name__)
        with app.test_request_context(json={'upload_id': 3}):
            response, status = ns['container_product_queue_add_to_container'](2)
        self.assertEqual(status, 409)
        self.assertEqual(response.get_json()['code'], 'IMPORTTOYS_SHORTAGE')
        conn.rollback.assert_called_once()
        conn.commit.assert_not_called()
        self.assertFalse(any('UPDATE container_product_queue' in str(call) for call in cur.execute.call_args_list))

if __name__ == '__main__': unittest.main()
