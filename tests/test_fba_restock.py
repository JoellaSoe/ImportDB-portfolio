import os
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'current_app'))
from fba_restock import parse_restock, read_encrypted, save_encrypted, latest_suggestions, REPORT_TYPE
from fba_restock_worker import step

DE = 'A1PA6795UKMFR9'
UK = 'A1F83G8C2ARO7P'
REPORT = ('Country\tMerchant SKU\tRecommended replenishment qty\tRecommended ship date\tCondition\n'
          'DE\ttoy\t45\t2026-10-18\tNew\n'
          'DE\tzero\t0\t\tNew\n'
          'DE\tmissing\t\t\tNew\n'
          'GB\twrong-country\t60\t\tNew\n').encode()


class RestockTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {'FBA_RESTOCK_ENCRYPTION_KEY': 'test-only-key'})
        self.env.start()
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup(); self.env.stop()

    def test_blank_is_not_zero_and_country_is_scoped(self):
        rows = parse_restock(REPORT, DE)
        self.assertEqual(rows['toy'], {'quantity': 45, 'shipDate': '2026-10-18'})
        self.assertEqual(rows['zero']['quantity'], 0)
        self.assertIsNone(rows['missing']['quantity'])
        self.assertNotIn('wrong-country', rows)

    def test_invalid_report_or_ambiguous_sku_is_rejected(self):
        with self.assertRaises(ValueError):
            parse_restock(b'sku\tquantity\na\t5', DE)
        with self.assertRaises(ValueError):
            parse_restock(REPORT + b'DE\ttoy\t46\t2026-10-18\tNew\n', DE)

    def test_today_is_used_when_it_is_the_latest_completed_report(self):
        for day, qty in [('2026-10-12', 45), ('2026-10-13', 99)]:
            save_encrypted(self.directory / f'{day}-{DE}.enc', {'date': day, 'marketplaceId': DE,
                'items': {'toy': {'quantity': qty, 'shipDate': None}}})
        result = latest_suggestions(DE, ['toy'], self.directory, date(2026, 10, 13))
        self.assertEqual(result['snapshotDate'], '2026-10-13')
        self.assertEqual(result['items']['toy']['quantity'], 99)
        self.assertEqual(result['status'], 'ready')

    def test_older_report_is_available_when_refresh_is_missing_but_other_market_is_not(self):
        save_encrypted(self.directory / f'2026-10-11-{DE}.enc', {'date': '2026-10-11', 'marketplaceId': DE, 'items': {}})
        result=latest_suggestions(DE, ['toy'], self.directory, date(2026, 10, 13))
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(result['snapshotDate'], '2026-10-11')
        self.assertEqual(latest_suggestions(UK, ['toy'], self.directory, date(2026, 10, 13))['status'], 'unavailable')

    def test_pending_reports_and_future_dates_do_not_replace_latest_completed_report(self):
        for day in ('2026-10-12','2026-10-14'):
            save_encrypted(self.directory / f'{day}-{DE}.enc', {'date':day,'marketplaceId':DE,'items':{}})
        save_encrypted(self.directory / f'pending-2026-10-13-{DE}.enc', {'reportId':'pending'})
        self.assertEqual(latest_suggestions(DE, [], self.directory, date(2026,10,13))['snapshotDate'],'2026-10-12')

    def test_content_is_encrypted_and_corruption_is_not_silently_empty(self):
        path = self.directory / 'snapshot.enc'
        save_encrypted(path, {'sellerSku': 'private-sku'})
        self.assertNotIn(b'private-sku', path.read_bytes())
        self.assertEqual(read_encrypted(path)['sellerSku'], 'private-sku')
        path.write_bytes(b'broken')
        with self.assertRaises(Exception):
            read_encrypted(path)

    def test_worker_resumes_same_report_and_does_not_request_twice(self):
        class API:
            creates = 0
            def call(self, path, body=None, params=None):
                if body:
                    self.creates += 1; return {'reportId': 'report'}
                return {'reportType': REPORT_TYPE, 'marketplaceIds': [DE], 'processingStatus': 'DONE', 'reportDocumentId': 'document'}
            def download(self, document):
                return REPORT
        api = API()
        self.assertFalse(step(api, self.directory, DE, '2026-10-13'))
        self.assertTrue(step(api, self.directory, DE, '2026-10-13'))
        self.assertTrue(step(api, self.directory, DE, '2026-10-13'))
        self.assertEqual(api.creates, 1)
        snapshot = read_encrypted(self.directory / f'2026-10-13-{DE}.enc')
        self.assertEqual(snapshot['items']['toy']['quantity'], 45)

    def test_cancelled_report_does_not_publish_zero_recommendations(self):
        class API:
            def call(self, *args, **kwargs):
                return {'reportType': REPORT_TYPE, 'marketplaceIds': [DE], 'processingStatus': 'CANCELLED'}
        save_encrypted(self.directory / f'pending-2026-10-13-{DE}.enc', {'reportId': 'report'})
        with self.assertRaises(ValueError):
            step(API(), self.directory, DE, '2026-10-13')
        self.assertFalse((self.directory / f'2026-10-13-{DE}.enc').exists())

    def test_worker_rejects_wrong_marketplace(self):
        class API:
            def call(self, *args, **kwargs):
                return {'reportType': REPORT_TYPE, 'marketplaceIds': [UK], 'processingStatus': 'DONE'}
        save_encrypted(self.directory / f'pending-2026-10-13-{DE}.enc', {'reportId': 'report'})
        with self.assertRaises(ValueError):
            step(API(), self.directory, DE, '2026-10-13')


if __name__ == '__main__':
    unittest.main()
