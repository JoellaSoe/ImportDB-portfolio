import csv
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'current_app'))
from sales_reports import (REPORT_TYPE, ReportImportError, import_snapshot, make_windows,
                           parse_orders, process_step)

MARKET = 'ATVPDKIKX0DER'
START = date(2026, 1, 1)
END = date(2026, 1, 30)
FIELDS = ['amazon-order-id', 'order-item-id', 'purchase-date', 'order-status', 'item-status',
          'sku', 'asin', 'quantity', 'currency', 'item-price', 'sales-channel']


def record(**values):
    row = dict(zip(FIELDS, ['order1', 'item1', '2026-01-02T00:30:00Z', 'Shipped', 'Shipped',
                           'SKU1', 'B0TEST0006', '2', 'USD', '20.20', 'Amazon.com']))
    row.update(values)
    return row


def payload(rows):
    text = io.StringIO()
    writer = csv.DictWriter(text, fieldnames=FIELDS, delimiter='\t')
    writer.writeheader(); writer.writerows(rows)
    return text.getvalue().encode('utf-8')


class SQLiteCursor:
    """Execute the import's MySQL DML against real SQLite transactions in tests."""
    def __init__(self, conn): self.conn = conn; self.cursor = conn.sql.cursor(); self.synthetic = None
    def execute(self, sql, params=()):
        self.synthetic = None
        if 'GET_LOCK' in sql:
            self.synthetic = {'acquired': 1}; return
        if 'RELEASE_LOCK' in sql:
            self.synthetic = {'released': 1}; return
        sql = sql.replace(' FOR UPDATE', '')
        if sql.startswith('UPDATE order_metrics om JOIN skus'):
            sql = 'UPDATE order_metrics SET unit_count=0,order_item_count=0,order_count=0,total_sales=0 WHERE sku_id IN (SELECT sku_id FROM skus WHERE marketplace_id=?) AND metric_date BETWEEN ? AND ?'
        elif 'ON DUPLICATE KEY UPDATE' in sql:
            sql = sql.split(' ON DUPLICATE KEY UPDATE')[0] + ' ON CONFLICT(sku_id,metric_date) DO UPDATE SET ' + ','.join(key+'=excluded.'+key for key in ('unit_count','order_item_count','order_count','total_sales','currency_code'))
        params = tuple(str(v) if isinstance(v, (date, Decimal)) else v for v in params)
        self.cursor.execute(sql.replace('%s', '?'), params)
    def fetchone(self):
        if self.synthetic is not None: return self.synthetic
        row = self.cursor.fetchone(); return dict(row) if row else None
    def fetchall(self): return [dict(r) for r in self.cursor.fetchall()]
    @property
    def lastrowid(self): return self.cursor.lastrowid
    def close(self): self.cursor.close()


class SQLiteConnection:
    def __init__(self):
        self.sql = sqlite3.connect(':memory:', isolation_level=None)
        self.sql.row_factory = sqlite3.Row
        self.sql.executescript('CREATE TABLE skus(sku_id INTEGER PRIMARY KEY,seller_sku TEXT,asin TEXT,marketplace_id TEXT,item_condition TEXT); CREATE TABLE order_metrics(order_metric_id INTEGER PRIMARY KEY,sku_id INTEGER,metric_date TEXT,unit_count INTEGER,order_item_count INTEGER,order_count INTEGER,total_sales NUMERIC,currency_code TEXT,UNIQUE(sku_id,metric_date));')
    def cursor(self, **kwargs): return SQLiteCursor(self)
    def commit(self): self.sql.commit()
    def rollback(self): self.sql.rollback()
    def start_transaction(self): self.sql.execute('BEGIN')


class SalesReportTests(unittest.TestCase):
    def test_windows_nonoverlapping_and_bounded(self):
        windows = make_windows(date(2026, 1, 1), date(2026, 3, 1), date(2026, 10, 12))
        self.assertEqual(windows[0]['end'], '2026-01-30')
        self.assertEqual(windows[1]['start'], '2026-01-31')
        self.assertEqual(windows[-1]['end'], '2026-03-01')
        with self.assertRaises(ReportImportError): make_windows(START, date(2026, 10, 12), date(2026, 10, 12))

    def test_line_totals_unique_orders_and_currency_channel_isolation(self):
        data = [record(), record(**{'order-item-id':'item2','quantity':'3','item-price':'30.30'}),
                record(**{'amazon-order-id':'order2','order-item-id':'item3','item-price':'5.50'}),
                record(**{'order-status':'Pending','item-price':''}),
                record(**{'sales-channel':'Amazon.de','currency':'EUR'})]
        rows, counts = parse_orders(payload(data), MARKET, START, END)
        self.assertEqual(rows[0]['units'], 7)
        self.assertEqual(rows[0]['orders'], 2)
        self.assertEqual(rows[0]['items'], 3)
        self.assertEqual(rows[0]['revenue'], Decimal('56.00'))
        self.assertEqual(counts['excluded_pending_cancelled'], 1)
        self.assertEqual(counts['other_channels'], 1)

    def test_utc_dates_duplicates_and_bad_inputs(self):
        rows, counts = parse_orders(payload([record(),record()]), MARKET, START, END)
        self.assertEqual(rows[0]['units'], 2)
        self.assertEqual(counts['duplicates'], 1)
        rows, _ = parse_orders(payload([record(**{'purchase-date':'2026-01-02T23:30:00-08:00'})]), MARKET, START, END)
        self.assertEqual(rows[0]['date'], date(2026, 1, 3))
        for change in ({'quantity':'-1'}, {'item-price':'NaN'}, {'currency':'bad'},
                       {'purchase-date':'2026-02-01T00:00:00Z'}, {'purchase-date':'2026-01-02'},
                       {'order-status':'UNKNOWN'}):
            with self.subTest(change=change), self.assertRaises(ReportImportError):
                parse_orders(payload([record(**change)]), MARKET, START, END)
        with self.assertRaises(ReportImportError):
            parse_orders(payload([record(**{'order-item-id':''}),record(**{'order-item-id':''})]), MARKET, START, END)

    def test_snapshot_rerun_replaces_and_preserves_other_marketplace(self):
        conn = SQLiteConnection()
        conn.sql.execute('INSERT INTO skus VALUES(1,"SKU1","B0TEST0006",?,"New")',(MARKET,))
        conn.sql.execute('INSERT INTO skus VALUES(2,"OTHER","B0TEST0007","EU","New")')
        conn.sql.execute('INSERT INTO order_metrics VALUES(1,1,"2026-01-02",100,50,50,1000,"USD")')
        conn.sql.execute('INSERT INTO order_metrics VALUES(2,2,"2026-01-02",80,40,40,800,"EUR")')
        rows, _ = parse_orders(payload([record()]), MARKET, START, END)
        with tempfile.TemporaryDirectory() as directory:
            for attempt in range(2):
                import_snapshot(conn, MARKET, START, END, rows, Path(directory)/f'before-{attempt}.json')
            own = conn.sql.execute('SELECT unit_count,total_sales FROM order_metrics WHERE sku_id=1').fetchone()
            self.assertEqual(tuple(own), (2,20.2))
            other = conn.sql.execute('SELECT unit_count FROM order_metrics WHERE sku_id=2').fetchone()
            self.assertEqual(other[0],80)
            backup = json.loads((Path(directory)/'before-0.json').read_text())
            self.assertEqual(backup['metrics_before'][0]['unit_count'],100)

    def test_conflicting_asin_rolls_back_and_empty_report_cannot_erase_data(self):
        conn = SQLiteConnection()
        conn.sql.execute('INSERT INTO skus VALUES(1,"SKU1","B0TEST0015",?,"New")',(MARKET,))
        rows, _ = parse_orders(payload([record()]), MARKET, START, END)
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ReportImportError): import_snapshot(conn, MARKET, START, END, rows, Path(directory)/'before.json')
            self.assertEqual(conn.sql.execute('SELECT COUNT(*) FROM order_metrics').fetchone()[0],0)
            with self.assertRaises(ReportImportError): import_snapshot(conn, MARKET, START, END, [], Path(directory)/'empty.json')

    def test_report_polling_validates_metadata_and_never_imports_failed_report(self):
        api = Mock()
        state = {'marketplace':MARKET,'status':'RUNNING','windows':make_windows(START,END,date(2026,10,12))}
        api.post.return_value={'reportId':'report1'}
        imported = Mock(return_value={'rows':1})
        process_step(api,state,imported)
        self.assertEqual(state['windows'][0]['report_id'],'report1')
        api.get.return_value={'reportType':REPORT_TYPE,'marketplaceIds':[MARKET],
                              'dataStartTime':'2026-01-01T00:00:00+00:00','dataEndTime':'2026-01-30T23:59:59Z',
                              'processingStatus':'IN_PROGRESS'}
        process_step(api,state,imported); imported.assert_not_called()
        api.get.return_value['processingStatus']='CANCELLED'
        with self.assertRaises(ReportImportError): process_step(api,state,imported)
        imported.assert_not_called()
        api.get.return_value.update(processingStatus='DONE',reportDocumentId='doc1')
        process_step(api,state,imported)
        self.assertEqual(state['status'],'DONE')
        imported.assert_called_once()


if __name__=='__main__': unittest.main()
