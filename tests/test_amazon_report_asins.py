import ast
import logging
import re
import unittest
from pathlib import Path
from typing import Dict, Tuple
from unittest.mock import MagicMock, Mock

# Load the report functions without importing the CLI's environment/network setup.
source = Path(__file__).resolve().parents[1] / 'apis/api/amazon.py'
tree = ast.parse(source.read_text(encoding='utf-8'))
names = {'_extract_sku_asin_from_listings_row', 'discover_and_upsert_skus_from_reports'}
functions = ast.Module(body=[node for node in tree.body if isinstance(node, ast.FunctionDef)
                             and node.name in names], type_ignores=[])
namespace = {'re': re, 'logging': logging, 'Dict': Dict, 'Tuple': Tuple}
exec(compile(functions, str(source), 'exec'), namespace)
extract = namespace['_extract_sku_asin_from_listings_row']

class ReportAsinTests(unittest.TestCase):
    def test_barcode_cannot_replace_asin(self):
        for value, kind in [('692455201868', '3'), ('5010994178963', '4'),
                            ('692455201868', '1'), ('B0TEST0012', '')]:
            self.assertEqual(extract({'seller-sku': 'sku', 'product-id': value,
                                      'product-id-type': kind}), ('sku', ''))
        self.assertEqual(extract({'seller-sku': 'sku', 'asin1': 'B0TEST0012',
                                  'product-id': '692455201868', 'product-id-type': '3'}),
                         ('sku', 'B0TEST0012'))

    def test_explicit_asins_and_isbn10_are_retained(self):
        for value in ('B0TEST0012', 'B0TEST0001', '0786968346'):
            self.assertEqual(extract({'seller-sku':'sku', 'asin':value}), ('sku', value))
        self.assertEqual(extract({'sku':'sku', 'product-id':'0786968346', 'product-id-type':'2'}),
                         ('sku', '0786968346'))
        self.assertEqual(extract({'sku':'sku', 'product-id':'0786968347', 'product-id-type':'2'}),
                         ('sku', ''))
        self.assertEqual(extract({'sku':'sku', 'product_id':'B0TEST0004', 'product_id_type':'ASIN'}),
                         ('sku', 'B0TEST0004'))

    def test_barcode_only_report_preserves_existing_mapping_and_does_not_insert_unknown_sku(self):
        rows = [{'seller-sku':'known', 'product-id':'692455201868', 'product-id-type':'3'},
                {'seller-sku':'unknown', 'product-id':'5010994178963', 'product-id-type':'4'}]
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.side_effect = [('B0TEST0012',), None]
        service = Mock()
        service.create_report.return_value = 'report'
        service.wait_report_done.return_value = {'reportDocumentId':'doc'}
        ns = dict(namespace, ReportsService=Mock(return_value=service),
                  _parse_tsv=lambda text:iter(rows), mark_skus_inactive=Mock(),
                  upsert_sku_report=Mock(return_value=1))
        exec(compile(functions, str(source), 'exec'), ns)
        self.assertEqual(ns['discover_and_upsert_skus_from_reports'](
            Mock(), connection, 'France', include_inactive=False, include_stranded=False), 1)
        ns['upsert_sku_report'].assert_called_once_with(connection=connection, seller_sku='known',
            asin='B0TEST0012', marketplace_id='France', item_condition='New')

if __name__ == '__main__':
    unittest.main()
