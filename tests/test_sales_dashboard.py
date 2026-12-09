import sys
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from flask_login import LoginManager, UserMixin

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'current_app'))
import sales_dashboard as sales

META = {'first': date(2026, 2, 1), 'latest': date(2026, 2, 21),
        'markets': [('US', 'United States')], 'currencies': ['EUR', 'USD']}


class SalesDashboardTests(unittest.TestCase):
    def test_latest_available_dates_and_input_validation(self):
        f, errors = sales.parse_filters({}, META)
        self.assertFalse(errors)
        self.assertEqual(f['end'], date(2026, 2, 21))
        self.assertEqual(f['start'], date(2026, 1, 23))
        for args in ({'start': 'bad'}, {'start': '2026-03-01'}, {'sort': 'sales'},
                     {'min_sales': '10'}, {'min_units': '-1'}, {'min_orders': '1.5'},
                     {'min_units': 'NaN'}, {'sort': 'SQL'}, {'currency': 'BAD'},
                     {'marketplace': 'BAD'}, {'min_sales': 'Infinity', 'currency': 'USD'}):
            with self.subTest(args=args):
                self.assertTrue(sales.parse_filters(args, META)[1])

    def test_revenue_separation_daily_totals_and_no_variant_join(self):
        filters, _ = sales.parse_filters({'start': '2026-02-01', 'end': '2026-02-03',
                                         'q': "test'", 'min_units': '2'}, META)
        calls = []
        responses = [
            [{'asin': 'A', 'units': 5, 'orders': 4, 'items': 4, 'revenue': None}],
            [{'ASIN': 'A', 'title': 'Example', 'image': ''}],
            [{'metric_date': date(2026, 2, 1), 'currency_code': 'EUR', 'units': 2,
              'orders': 2, 'revenue': Decimal('10.01')},
             {'metric_date': date(2026, 2, 1), 'currency_code': 'USD', 'units': 3,
              'orders': 2, 'revenue': Decimal('20.02')}]
        ]
        def query(sql, params=()):
            calls.append((sql, params))
            return responses.pop(0)
        with patch.object(sales, 'query', side_effect=query):
            rows, totals, chart = sales.load_sales(filters, META)
        self.assertEqual(totals['units'], 5)
        self.assertEqual(totals['revenue'], {'EUR': Decimal('10.01'), 'USD': Decimal('20.02')})
        self.assertEqual(chart[0]['units'], 5)
        self.assertEqual(chart[1]['units'], 0)
        self.assertEqual(rows[0]['title'], 'Example')
        self.assertNotIn("test'", calls[0][0])
        self.assertIn("%test'%", calls[0][1])
        self.assertIn('NULL AS revenue', calls[0][0])
        self.assertNotIn('JOIN ProductInfo', calls[0][0])
        self.assertIn('SUM(om.unit_count) >= %s', calls[0][0])
        self.assertIn('s.asin IN (%s)', calls[2][0])

    def test_dates_outside_imported_range_are_not_reported_as_zero_sales(self):
        f, _ = sales.parse_filters({'start': '2026-02-21', 'end': '2026-02-22'}, META)
        with patch.object(sales, 'query', side_effect=[
            [{'asin': 'A', 'units': 1, 'orders': 1, 'items': 1, 'revenue': None}], [],
            [{'metric_date': date(2026, 2, 21), 'currency_code': 'EUR', 'units': 1,
              'orders': 1, 'revenue': Decimal('5')}]]):
            _, _, chart = sales.load_sales(f, META)
        self.assertIsNone(chart[-1]['units'])

    def test_owner_only_even_if_another_account_has_the_same_username(self):
        app = Flask(__name__)
        app.secret_key = 'test'
        app.register_blueprint(sales.sales_bp)
        manager = LoginManager(app)
        manager.login_view = 'login'
        app.add_url_rule('/login', 'login', lambda: 'Login')
        class User(UserMixin):
            username = 'joel'
            def __init__(self, uid): self.id = uid
        manager.user_loader(lambda uid: User(uid))
        client = app.test_client()
        with patch.object(sales, 'coverage', return_value=META) as coverage, \
             patch.object(sales, 'load_sales', return_value=([], {}, [])), \
             patch.object(sales, 'report_jobs', return_value=[]), \
             patch.object(sales, 'render_template', return_value='Dashboard'):
            self.assertEqual(client.get('/sales-dashboard').status_code, 302)
            self.assertEqual(client.post('/sales-dashboard/reports').status_code, 302)
            self.assertEqual(client.post('/sales-dashboard/euro-total', json={'EUR':'10'}).status_code, 302)
            with client.session_transaction() as session: session['_user_id'] = '14'
            self.assertEqual(client.get('/sales-dashboard').status_code, 403)
            self.assertEqual(client.post('/sales-dashboard/reports').status_code, 403)
            self.assertEqual(client.post('/sales-dashboard/euro-total', json={'EUR':'10'}).status_code, 403)
            coverage.assert_not_called()
            with client.session_transaction() as session: session['_user_id'] = '13'
            self.assertEqual(client.get('/sales-dashboard').status_code, 200)
            response=client.post('/sales-dashboard/euro-total',json={'EUR':'10.01'})
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.get_json()['total'],'10.01')


if __name__ == '__main__':
    unittest.main()
