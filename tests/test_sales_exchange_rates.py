import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
import requests
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'current_app'))
import sales_exchange_rates as fx

XML = b'''<Envelope xmlns="http://www.gesmes.org/xml/2002-08-01"><Cube>
<Cube time="2026-01-02"><Cube currency="USD" rate="1.25"/>
<Cube currency="GBP" rate="0.80"/><Cube currency="PLN" rate="4.25"/>
</Cube></Cube></Envelope>'''

class ExchangeRateTests(unittest.TestCase):
    def test_conversion_direction_and_rounding_after_combining(self):
        rates=fx.parse_rates(XML)
        self.assertEqual(rates['date'],'2026-01-02')
        self.assertEqual(fx.euro_total({'EUR':'100','USD':'125','GBP':'80','PLN':'425'},rates['rates']),'400.00')
        self.assertEqual(fx.euro_total({'EUR':'0.004','USD':'0.005'},rates['rates']),'0.01')
        self.assertEqual(fx.euro_total({},rates['rates']),'0.00')
        self.assertEqual(fx.euro_total({'EUR':'-10'},rates['rates']),'-10.00')

    def test_missing_currency_never_produces_partial_total(self):
        with self.assertRaisesRegex(ValueError,'No ECB rate for: XYZ'):
            fx.euro_total({'EUR':'10','XYZ':'20'}, {'EUR':'1'})
        for amount in ('NaN','Infinity','1000000000001','bad'):
            with self.subTest(amount=amount),self.assertRaises(ValueError):
                fx.euro_total({'EUR':amount}, {'EUR':'1'})
        with self.assertRaises(ValueError):fx.euro_total([], {'EUR':'1'})

    def test_document_validation(self):
        for payload in (b'<Envelope/>',XML.replace(b'1.25',b'0'),XML.replace(b'1.25',b'NaN'),
                        XML.replace(b'2026-01-02',b'2999-01-02'),b'<!DOCTYPE x><x/>'):
            with self.subTest(payload=payload), self.assertRaises(ValueError):fx.parse_rates(payload)

    def test_shared_disk_cache_and_failure_backoff_preserve_last_good_rates(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'rates.json'
            response=Mock(content=XML)
            with patch.object(fx.requests,'get',return_value=response) as get,patch.object(fx.time,'time',return_value=10000):
                first=fx.get_rates(path)
                self.assertEqual(fx.get_rates(path),first)
                get.assert_called_once()
            with patch.object(fx.requests,'get',side_effect=requests.Timeout) as get,patch.object(fx.time,'time',return_value=14000):
                fallback=fx.get_rates(path)
                self.assertTrue(fallback['refresh_failed'])
                self.assertEqual(fallback['rates'],first['rates'])
                self.assertEqual(fx.get_rates(path),fallback)
                get.assert_called_once()

    def test_feed_failure_without_cache_is_explicit(self):
        with tempfile.TemporaryDirectory() as folder,patch.object(fx.requests,'get',side_effect=requests.Timeout):
            with self.assertRaisesRegex(ValueError,'temporarily unavailable'):
                fx.get_rates(Path(folder)/'rates.json')

if __name__=='__main__':unittest.main()
