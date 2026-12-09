import sys
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from flask import Flask
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'current_app'))
import sales_dashboard as sales
from sales_reports import parse_orders
from test_sales_reports import record,payload

class IrelandTests(unittest.TestCase):
    def test_ireland_is_selectable_before_first_sku_import(self):
        app=Flask(__name__)
        with tempfile.TemporaryDirectory() as folder,app.app_context(),\
             patch.object(sales,'report_directory',return_value=Path(folder)),\
             patch.object(sales,'query',side_effect=[[{'currency_code':'EUR','first_date':date(2026,1,1),'latest_date':date(2026,10,12)}],[]]):
            self.assertIn(('A28R8C7NBKEWEA','Ireland'),sales.coverage()['markets'])

    def test_irish_report_keeps_ireland_sales_and_excludes_uk_channel(self):
        rows,counts=parse_orders(payload([record(**{'sales-channel':'Amazon.ie','currency':'EUR'}),
                                         record(**{'sales-channel':'Amazon.co.uk','currency':'GBP'})]),
                                 'A28R8C7NBKEWEA',date(2026,1,1),date(2026,1,30))
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['revenue'],Decimal('20.20'))
        self.assertEqual(rows[0]['currency'],'EUR')
        self.assertEqual(counts['other_channels'],1)
