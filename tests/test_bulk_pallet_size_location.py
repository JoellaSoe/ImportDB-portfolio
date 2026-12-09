"""Exercise the real route functions without starting database-backed services."""
import unittest
from unittest.mock import Mock, patch

from flask import Flask


class BulkPalletLocationTests(unittest.TestCase):
    def setUp(self):
        from routes import warehouse

        self.fetch = Mock(return_value=[])
        self.render = Mock(return_value='page')
        fetch_patch = patch.object(warehouse, 'fetch_all', self.fetch)
        render_patch = patch.object(warehouse, 'render_template', self.render)
        fetch_patch.start()
        self.addCleanup(fetch_patch.stop)
        render_patch.start()
        self.addCleanup(render_patch.stop)

        self.app = Flask(__name__)
        self.app.config['LOGIN_DISABLED'] = True
        self.app.add_url_rule('/api/stellingen/<int:product_id>', view_func=warehouse.fetch_stellingen)
        self.app.add_url_rule('/bulk_set_pallet_size', view_func=warehouse.bulk_set_pallet_size)
        self.client = self.app.test_client()

    def test_location_applies_before_typing_a_search(self):
        response = self.client.get('/api/stellingen/0?location=Warehouse+B')
        self.assertEqual(response.status_code, 200)
        query, params = self.fetch.call_args.args
        self.assertIn('s.Location = %s', query)
        self.assertEqual(params, ('Warehouse B',))

    def test_search_keeps_location_filter(self):
        self.client.get('/api/stellingen/0?location=Warehouse+B&q=A1')
        query, params = self.fetch.call_args.args
        self.assertIn('s.Location = %s', query)
        self.assertIn('s.StellingNaam LIKE %s', query)
        self.assertEqual(params, ('Warehouse B', '_A_1%'))

    def test_all_locations_and_existing_product_search(self):
        self.client.get('/api/stellingen/0?q=A1')
        query, params = self.fetch.call_args.args
        self.assertNotIn('s.Location = %s', query)
        self.assertEqual(params, ('_A_1%',))
        self.client.get('/api/stellingen/42?location=Warehouse+B&q=A1')
        query, params = self.fetch.call_args.args
        self.assertIn('sh.idProductInfo = %s', query)
        self.assertEqual(params, (42, 'Warehouse B', '_A_1%'))

    def test_picker_does_not_depend_on_a_locations_query(self):
        response = self.client.get('/bulk_set_pallet_size')
        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response.headers['Cache-Control'])
        self.render.assert_called_once_with('bulk_set_pallet_size.html')
        self.fetch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
