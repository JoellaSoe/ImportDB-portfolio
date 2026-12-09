import ast
import sqlite3
import sys
import unittest
from datetime import date
import shlex
from werkzeug.exceptions import BadRequest
from pathlib import Path
from unittest.mock import Mock

from flask import Flask, abort, jsonify, redirect, render_template, request, url_for
from werkzeug.datastructures import MultiDict

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'current_app'))
from invoice_workspace import load_invoice_workspace, parse_invoice_lines


def load_route(name, namespace):
    module = 'invoice_workspace.py' if name == 'insert_invoice_lines' else 'routes/invoices.py'
    tree = ast.parse((ROOT / 'current_app' / module).read_text(encoding='utf-8'))
    node = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name)
    node.decorator_list = []
    exec(compile(ast.Module(body=[node], type_ignores=[]), '<invoice-route>', 'exec'), namespace)
    return namespace[name]


class InvoiceWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        # Intentionally no invoice-receipt link table: the workflow must not depend on it.
        self.db.executescript("""
            CREATE TABLE Invoices (invoice_id INTEGER, invoice_date TEXT);
            CREATE TABLE InvoiceItems (invoice_item_id INTEGER, invoice_id INTEGER,
                idProductInfo INTEGER, quantity_invoiced INTEGER);
            CREATE TABLE ProductInfo (idProductInfo INTEGER, ASIN TEXT, ProductTitle TEXT);
            CREATE TABLE ReceivedProducts (received_product_id INTEGER, idProductInfo INTEGER,
                shipment_id INTEGER, received_date TEXT, quantity_received INTEGER);
            CREATE TABLE Shipments (shipment_id INTEGER, shipment_date TEXT,
                packing_slip_number TEXT, supplier_name TEXT);
            INSERT INTO Invoices VALUES (93, '2026-10-13'), (94, '2026-10-28');
            INSERT INTO InvoiceItems VALUES (414, 93, 10, 766), (415, 94, 10, 100), (416, 94, 20, 5);
            INSERT INTO ProductInfo VALUES (10, 'B0TEST0006', 'Toy <script>'), (20, 'B0TEST0014', 'Second toy');
            INSERT INTO ReceivedProducts VALUES (997, 10, 233, '2026-10-16', 766),
                (998, 10, 999, '2026-10-29', 20);
            INSERT INTO Shipments VALUES (233, '2026-10-16', 'Zappies / 233', 'Zappies');
        """)
        self.queries = []

    def fetch(self, sql, params):
        self.queries.append((sql, params))
        return [dict(row) for row in self.db.execute(sql.replace('%s', '?'), params)]

    def test_receipts_without_links_and_all_time_total_include_other_invoices(self):
        invoices = [{'invoice_id': 93}]
        load_invoice_workspace(invoices, self.fetch)
        line = invoices[0]['lines'][0]
        self.assertEqual(line['quantity_invoiced'], 766)
        self.assertEqual(line['total_quantity_invoiced'], 866)
        self.assertEqual(line['quantity_received'], 786)
        self.assertEqual({r['received_product_id'] for r in line['receipts']}, {997, 998})
        # An absent shipment record must not hide a real receipt.
        self.assertIsNone(line['receipts'][0]['shipment_date'])
        self.assertEqual(len(self.queries), 2)

    def test_multiple_invoices_share_history_without_multiplying_totals(self):
        invoices = [{'invoice_id': 93}, {'invoice_id': 94}, {'invoice_id': 95}]
        load_invoice_workspace(invoices, self.fetch)
        self.assertEqual([len(i['lines']) for i in invoices], [1, 2, 0])
        self.assertEqual(invoices[1]['quantity_invoiced'], 105)
        self.assertEqual(invoices[1]['lines'][1]['receipts'], [])
        self.assertEqual(invoices[1]['lines'][0]['total_quantity_invoiced'], 866)
        self.assertEqual(len(self.queries), 2)

    def test_empty_list_never_issues_invalid_in_query(self):
        load_invoice_workspace([], self.fetch)
        self.assertEqual(self.queries, [])

    def test_invalid_line_cannot_shift_quantities_to_another_product(self):
        for values in [ [('line_product_id', '10')],
                        [('line_product_id', '10'), ('line_quantity', '-1')],
                        [('line_product_id', 'bad'), ('line_quantity', '20')],
                        [('line_product_id', '10'), ('line_quantity', '1.5')]]:
            with self.subTest(values=values), self.assertRaises(ValueError):
                parse_invoice_lines(MultiDict(values))
        self.assertEqual(parse_invoice_lines(MultiDict([('line_product_id', '10'), ('line_quantity', '0')])), ([10], [0]))


class InvoiceRouteTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__, template_folder=str(ROOT / 'current_app/templates'))
        self.app.secret_key = 'test-only'
        self.fetch = Mock()
        self.one = Mock()
        self.execute = Mock(return_value=True)
        self.ns = dict(request=request, date=date, shlex=shlex, fetch_all=self.fetch, fetch_one=self.one,
                       execute_query=self.execute, jsonify=jsonify, abort=abort,
                       load_invoice_workspace=Mock(), render_template=Mock(return_value='rendered'))

    def test_receiving_context_reports_all_receipts_and_excludes_current_saved_invoice_from_live_total(self):
        self.fetch.side_effect = [[{'quantity_received': 766, 'shipment_id': 233}], []]
        self.one.side_effect = [{'quantity': 866}, {'quantity': 766}]
        route = load_route('api_product_receiving_context', self.ns)
        with self.app.test_request_context('/?product_id=10&invoice_id=93'):
            data = route().get_json()
        self.assertEqual(data['total_invoiced_other'], 100)
        self.assertEqual(data['received_rows'][0]['quantity_received'], 766)
        self.assertFalse(any('InvoiceItemReceivedLinks' in call.args[0] for call in self.fetch.call_args_list))

    def test_completion_is_an_explicit_idempotent_value_and_reports_save_failure(self):
        self.one.return_value = {'invoice_id': 93}
        route = load_route('toggle_invoice_complete', self.ns)
        for _ in range(2):
            with self.app.test_request_context('/', method='POST', data={'completed': '1'}):
                self.assertEqual(route(93), {'status': 'ok'})
        self.assertEqual(self.execute.call_args.args[1], (1, 93))
        self.execute.return_value = False
        with self.app.test_request_context('/', method='POST', data={'completed': '0'}):
            self.assertEqual(route(93)[1], 503)

    def test_pagination_keeps_search_terms_and_loads_only_visible_invoices(self):
        import shlex
        self.ns['shlex'] = shlex
        self.fetch.return_value = [{'invoice_id': n} for n in range(26)]
        route = load_route('invoices_list', self.ns)
        with self.app.test_request_context('/invoices?q=Zappies+Funko&page=2'):
            route()
        params = self.fetch.call_args.args[1]
        self.assertEqual(params[-1], 10)
        self.assertIn('%Zappies%', params)
        self.assertIn('%Funko%', params)
        self.assertEqual(len(self.ns['load_invoice_workspace'].call_args.args[0]), 10)
        self.assertTrue(self.ns['render_template'].call_args.kwargs['has_next'])

    def test_date_and_completion_filters_combine_and_persist_in_view(self):
        self.fetch.return_value = []
        route = load_route('invoices_list', self.ns)
        with self.app.test_request_context('/invoices?date_from=2026-10-01&date_to=2026-10-28&completed=0&page=3'):
            route()
        sql, params = self.fetch.call_args.args
        self.assertIn('i.invoice_date >= %s', sql)
        self.assertIn('i.invoice_date <= %s', sql)
        self.assertIn('COALESCE(i.completed, 0) = %s', sql)
        self.assertEqual(params, ('2026-10-01', '2026-10-28', 0, 20))
        view = self.ns['render_template'].call_args.kwargs
        self.assertEqual((view['date_from'], view['date_to'], view['completed']), ('2026-10-01', '2026-10-28', '0'))

    def test_invalid_or_reversed_dates_are_rejected_before_query(self):
        route = load_route('invoices_list', self.ns)
        for query in ('date_from=bad', 'date_to=2026-02-30', 'date_from=2026-10-28&date_to=2026-10-01'):
            with self.subTest(query=query), self.app.test_request_context('/invoices?' + query), self.assertRaises(BadRequest):
                route()
        self.fetch.assert_not_called()

    def test_exactly_ten_results_have_no_next_page_and_completion_all_is_unfiltered(self):
        self.fetch.return_value = [{'invoice_id': n} for n in range(10)]
        route = load_route('invoices_list', self.ns)
        with self.app.test_request_context('/invoices?completed=all'):
            route()
        self.assertNotIn('COALESCE(i.completed', self.fetch.call_args.args[0])
        self.assertFalse(self.ns['render_template'].call_args.kwargs['has_next'])

    def test_page_links_preserve_date_completion_and_search_filters(self):
        from html.parser import HTMLParser
        from urllib.parse import parse_qs, urlsplit
        from jinja2 import ChoiceLoader, DictLoader
        self.app.jinja_loader = ChoiceLoader([
            DictLoader({'base.html': '{% block content %}{% endblock %}'}), self.app.jinja_loader])
        self.app.add_url_rule('/invoices', 'invoices_list', lambda: '')
        self.app.add_url_rule('/invoices/new', 'invoices_new', lambda: '')
        class Links(HTMLParser):
            def __init__(self):
                super().__init__()
                self.urls = []
            def handle_starttag(self, tag, attrs):
                if tag == 'a':
                    self.urls.append(dict(attrs).get('href', ''))
        with self.app.test_request_context('/invoices'):
            html = render_template('invoices_list.html', invoices=[], q='Funko Zappies', page=2,
                                   has_next=True, date_from='2026-10-01', date_to='2026-10-28', completed='0')
        parser = Links()
        parser.feed(html)
        links = [parse_qs(urlsplit(url).query) for url in parser.urls if 'page=' in url]
        self.assertEqual(len(links), 2)
        self.assertEqual([link['page'] for link in links], [['1'], ['3']])
        for link in links:
            self.assertEqual(link['q'], ['Funko Zappies'])
            self.assertEqual(link['date_from'], ['2026-10-01'])
            self.assertEqual(link['date_to'], ['2026-10-28'])
            self.assertEqual(link['completed'], ['0'])

    def test_line_insertion_does_not_allocate_or_write_receipts(self):
        route = load_route('insert_invoice_lines', self.ns)
        cur = Mock()
        route(cur=cur, invoice_id=93, product_ids=[10], quantities=[766])
        self.assertEqual(cur.execute.call_args.args[1], (93, 10, 766))
        self.assertNotIn('Received', cur.execute.call_args.args[0])

    def test_failed_edit_rolls_back_header_and_deleted_lines(self):
        self.one.return_value = {'invoice_id': 93, 'pdf_filename': None, 'lines': []}
        conn = Mock()
        cur = conn.cursor.return_value
        def insert(**kwargs):
            raise RuntimeError('insert failed')
        self.ns.update(get_db=Mock(return_value=conn), parse_invoice_lines=parse_invoice_lines,
                       insert_invoice_lines=insert, flash=Mock(), redirect=redirect, url_for=url_for)
        route = load_route('invoice_edit', self.ns)
        with self.app.test_request_context('/', method='POST', data={
                'supplier_name': 'Zappies', 'invoice_number': '211728', 'invoice_date': '2026-10-13',
                'line_product_id': '10', 'line_quantity': '766'}), self.assertRaises(RuntimeError):
            route(93)
        conn.start_transaction.assert_called_once()
        conn.rollback.assert_called_once()
        conn.commit.assert_not_called()
        self.assertTrue(any('DELETE FROM InvoiceItems' in call.args[0] for call in cur.execute.call_args_list))


if __name__ == '__main__':
    unittest.main()
