import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'current_app'))
from listing_review import amazon_stock, group_products, queue_refresh, select_products, synced_inventory, unpack_listings
from listing_review_worker import batches, listing_batch, run
from listing_watchlist import add_watch, listing_key, read_watchlist, record_watch_checks, remove_watch, watch_recovery

DE, FR, UK, US = 'A1PA6795UKMFR9', 'A13V1IB3VIYZZH', 'A1F83G8C2ARO7P', 'ATVPDKIKX0DER'


def listing(market, asin='B0TEST0001', sku='SKU-1', status=(), issue=False, stock=0, condition='new_new'):
    return {'market': market, 'asin': asin, 'sku': sku, 'title': 'Toy', 'status': list(status), 'condition': condition,
            'issues': [{'code': '100528', 'message': 'GPSR contact missing'}] if issue else [],
            'stock': [{'fnsku': 'SHARED', 'condition': 'NewItem', 'quantity': stock}] if stock is not None else None}


class ListingReviewTests(unittest.TestCase):
    def test_marketplace_scopes_are_respected(self):
        item = {'sku': 'SKU-1', 'summaries': [{'marketplaceId': m, 'asin': 'B0TEST0001', 'conditionType': 'new_new'} for m in (DE, FR)],
                'issues': [{'code': '100528', 'marketplaceIds': [FR]}]}
        rows, retry = unpack_listings([item], [DE, FR])
        self.assertFalse(retry)
        self.assertEqual([r['issues'][0]['code'] if r['issues'] else None for r in rows], [None, '100528'])

    def test_ambiguous_issues_are_rechecked_per_country(self):
        def get(path, params):
            markets = params['marketplaceIds'].split(',')
            return {'items': [{'sku': 'SKU-1', 'summaries': [{'marketplaceId': m, 'asin': 'B0TEST0001', 'conditionType': 'new_new'} for m in markets],
                               'issues': [{'code': '100528'}] if FR in markets else []}]}
        rows = listing_batch(get, 'seller', ['SKU-1'], [DE, FR])
        self.assertEqual({r['market']: len(r['issues']) for r in rows}, {DE: 0, FR: 1})

    def test_listing_pagination_requests_next_page(self):
        def get(path, params):
            token = params.get('pageToken')
            sku = 'second' if token else 'first'
            data = {'items': [{'sku': sku, 'summaries': [{'marketplaceId': DE, 'asin': 'B0TEST0001', 'conditionType': 'new_new'}]}]}
            if not token:
                data['pagination'] = {'nextToken': 'second'}
            return data
        rows = listing_batch(get, 'seller', ['first', 'second'], [DE])
        self.assertEqual([row['sku'] for row in rows], ['first', 'second'])

    def test_condition_filter_preserves_marketplace_issue_attribution(self):
        item = {'sku': 'SKU-1', 'summaries': [
            {'marketplaceId': DE, 'asin': 'B0TEST0001', 'conditionType': 'new_new'},
            {'marketplaceId': FR, 'asin': 'B0TEST0001', 'conditionType': 'used_like_new'},
            {'marketplaceId': UK, 'asin': 'B0TEST0001'},
        ], 'issues': [{'code': '100528'}]}
        rows, recheck = unpack_listings([item, {**item, 'sku': 'AMZN.GR.SKU-1'}], [DE, FR, UK])
        self.assertEqual([(r['market'], r['condition'], r['issues']) for r in rows], [(DE, 'new_new', [])])
        self.assertEqual(recheck, {DE: {'SKU-1'}})

    def test_buyable_new_listing_hides_only_non_buyable_duplicates_in_its_market(self):
        rows = [
            listing(DE, sku='buyable', status=['BUYABLE'], issue=True),
            listing(DE, sku='duplicate', issue=True),
            listing(FR, sku='only-new', issue=True),
            listing(FR, sku='used-buyable', status=['BUYABLE'], condition='used_like_new'),
            listing(FR, sku='amzn.gr.generated', status=['BUYABLE'], issue=True),
        ]
        products = group_products(rows, [])
        result = select_products(products, inventory={})[0]
        self.assertEqual([r['sku'] for r in result['listings']], ['buyable', 'only-new'])
        self.assertEqual(result['issue_count'], 2)
        self.assertEqual(select_products(products, DE, view='unbuyable', inventory={}), [])
        self.assertEqual(select_products(products, DE, view='all', search='duplicate', inventory={}), [])
        self.assertEqual(select_products(products, FR, view='unbuyable', inventory={})[0]['issue_count'], 1)

    def test_saved_results_without_condition_stay_visible_without_hiding_issues(self):
        unknown = listing(DE, status=['BUYABLE'])
        del unknown['condition']
        products = group_products([unknown, listing(DE, sku='needs-attention', issue=True)], [])
        self.assertEqual(select_products(products, inventory={})[0]['issue_count'], 1)

    def test_regional_stock_deduplication_and_market_filter(self):
        rows = [listing(DE, stock=90, issue=True), listing(FR, stock=90), listing(UK, stock=90)]
        products = group_products(rows, [])
        inventory = {market: {'SKU-1': {'asin': 'B0TEST0001', 'fnsku': 'SHARED', 'available': quantity}}
                     for market, quantity in ((DE, 7), (FR, 7), (UK, 2))}
        self.assertEqual(select_products(products, inventory=inventory)[0]['amazon'], 9)
        self.assertEqual(select_products(products, DE, inventory=inventory)[0]['amazon'], 7)
        self.assertEqual(select_products(products, FR, inventory=inventory), [])
        self.assertEqual(len(select_products(products, search='100528', inventory=inventory)), 1)
        self.assertEqual(amazon_stock(products[0]['listings']), 180)

    def test_synced_stock_preserves_zero_and_marks_missing_marketplace(self):
        products = group_products([listing(DE, stock=99, issue=True), listing(US, stock=99)], [])
        item = {'asin': 'B0TEST0001', 'fnsku': 'SHARED', 'available': 0.0}
        inventory = {DE: {'SKU-1': item}}
        result = select_products(products, inventory=inventory)[0]
        self.assertEqual(result['amazon'], 0)
        self.assertTrue(result['partial_stock'])
        self.assertIsNone(amazon_stock([result['listings'][-1]]))
        item['asin'] = 'B0TEST0002'
        self.assertIsNone(select_products(products, inventory=inventory)[0]['amazon'])

    def test_multiple_marketplaces_scope_issues_stock_and_missing_listings(self):
        rows = [listing(DE, sku='german', issue=True), listing(FR, sku='french', issue=True),
                listing(UK, asin='B0TEST0002', sku='british', issue=True)]
        products = group_products(rows, [])
        inventory = {row['market']: {row['sku']: {'asin': row['asin'], 'available': quantity}}
                     for row, quantity in zip(rows, (7, 9, 2))}
        options = {'market': [DE, UK], 'inventory': inventory, 'checked_markets': (DE, FR, UK)}

        german, british = select_products(products, sort='amazon_desc', **options)
        self.assertEqual([row['market'] for row in german['listings']], [DE])
        self.assertEqual([row['market'] for row in british['listings']], [UK])
        self.assertEqual((german['amazon'], british['amazon'], german['issue_count']), (7, 2, 1))
        self.assertEqual(select_products(products, search='french', **options), [])
        missing = select_products(products, view='missing', sort='amazon_desc', **options)
        self.assertEqual([row['missing_markets'] for row in missing], [[UK], [DE]])

    def test_visible_zero_stock_without_issues_is_treated_as_active(self):
        asin = 'B0TEST0001'
        rows = [
            listing(DE, sku='active-empty', status=['DISCOVERABLE']),
            listing(DE, sku='unknown-stock', status=['DISCOVERABLE']),
            listing(DE, sku='in-stock', status=['DISCOVERABLE']),
            listing(DE, sku='invisible'),
            listing(DE, sku='with-issue', status=['DISCOVERABLE'], issue=True),
        ]
        inventory = {DE: {row['sku']: {'asin': asin, 'available': 1 if row['sku'] == 'in-stock' else 0}
                          for row in rows if row['sku'] != 'unknown-stock'}}
        for row in rows:
            with self.subTest(sku=row['sku']):
                products = group_products([row], [])
                active = row['sku'] == 'active-empty'
                result = select_products(products, view='all', inventory=inventory)[0]
                self.assertEqual(result['listings'][0]['active_out_of_stock'], active)
                self.assertEqual(bool(select_products(products, view='unbuyable', inventory=inventory)), not active)

    def test_severity_filters_show_matching_issues_and_keep_stock_totals(self):
        error = {'severity': 'ERROR', 'code': 'ERR', 'message': 'Error example'}
        warning = {'severity': 'WARNING', 'code': 'WARN', 'message': 'Warning example'}
        rows = [{**listing(DE, sku='germany'), 'issues': [error, warning]},
                {**listing(UK, sku='uk'), 'issues': [warning]}]
        products = group_products(rows, [])
        inventory = {r['market']: {r['sku']: {'asin': r['asin'], 'available': 4}} for r in rows}
        errors = select_products(products, view='errors', inventory=inventory)[0]
        warnings = select_products(products, view='warnings', inventory=inventory)[0]
        self.assertEqual([r['issues'] for r in errors['listings']], [[error]])
        self.assertEqual([r['issues'] for r in warnings['listings']], [[warning], [warning]])
        self.assertEqual((errors['issue_count'], warnings['issue_count']), (1, 2))
        self.assertEqual((errors['amazon'], warnings['amazon']), (8, 8))
        self.assertEqual(select_products(products, view='warnings', search='err', inventory=inventory), [])

    def test_only_recent_inventory_snapshots_are_used(self):
        now = datetime.now(timezone.utc)
        recent = {'capturedAt': now.isoformat(), 'items': {'sku': {'available': 1}}}
        stale = {**recent, 'capturedAt': (now - timedelta(hours=25)).isoformat()}
        snapshots = {DE: recent, FR: stale}
        with patch('listing_review.latest_snapshot', side_effect=lambda kind, market: snapshots.get(market)) as load:
            self.assertEqual(synced_inventory(), {DE: recent['items']})
            load.reset_mock()
            self.assertEqual(synced_inventory([DE, FR]), {DE: recent['items']})
            self.assertEqual([call.args[1] for call in load.call_args_list], [DE, FR])
            load.reset_mock()
            self.assertEqual(synced_inventory(US), {})
            load.assert_not_called()

    def test_product_aliases_share_local_stock_and_sort_unknown_last(self):
        local = [{'product_id': 1, 'asin': 'B0TEST0001', 'asin_us': 'B0TEST0002', 'title': 'Matched', 'local_pieces': 15, 'multiplier': 2}]
        rows = [listing(DE, issue=True), listing(US, asin='B0TEST0002'), listing(DE, asin='B0TEST0003', issue=True)]
        products = group_products(rows, local)
        self.assertEqual(len(products), 2)
        for order in ('local_desc', 'local_asc'):
            matched, unmatched = select_products(products, sort=order, inventory={})
            self.assertEqual(matched['local'], 7)
            self.assertEqual(len(matched['listings']), 2)
            self.assertIsNone(unmatched['local'])

    def test_skus_containing_commas_are_batched_individually(self):
        self.assertEqual(list(batches({'sku,a', 'sku-b', 'sku-c'}, 20)), [['sku-b', 'sku-c'], ['sku,a']])

    def test_repeated_refresh_requests_share_a_queue_flag(self):
        with TemporaryDirectory() as directory:
            self.assertTrue(queue_refresh(Path(directory)))
            self.assertFalse(queue_refresh(Path(directory)))

    def test_watching_hides_only_the_selected_marketplace_listing_from_issue_views(self):
        rows = [listing(DE, issue=True), listing(UK, issue=True)]
        products = group_products(rows, [])
        watched = {listing_key(rows[0])}
        visible = select_products(products, inventory={}, watched=watched)[0]
        self.assertEqual([r['market'] for r in visible['listings']], [UK])
        all_listings = select_products(products, view='all', inventory={}, watched=watched)[0]['listings']
        self.assertEqual([r['watched'] for r in all_listings], [True, False])

    def test_missing_listings_only_include_checked_markets_and_count_watched_offers(self):
        germany = listing(DE, sku='german-sku', issue=True)
        france = listing(FR, issue=True)
        products = group_products([germany, france], [])
        options = {'inventory': {}, 'checked_markets': (DE, FR, UK), 'watched': {listing_key(germany)}}

        result, = select_products(products, view='missing', **options)
        self.assertEqual(result['missing_markets'], [UK])
        self.assertEqual(result['listings'], [])
        self.assertEqual(select_products(products, DE, 'missing', **options), [])
        self.assertEqual(select_products(products, US, 'missing', **options), [])
        missing, = select_products(products, UK, 'missing', search='german-sku', **options)
        self.assertEqual(missing['missing_markets'], [UK])
        self.assertEqual(missing['listings'], [])

    @patch.dict('os.environ', {'FBA_RESTOCK_ENCRYPTION_KEY': 'watchlist-test-key'})
    def test_watch_checks_when_due_and_requires_the_exact_listing_to_recover(self):
        blocked = {**listing(DE), 'issues': [{'severity': 'ERROR'}]}
        buyable_with_errors = {**blocked, 'market': UK, 'status': ['BUYABLE']}
        with TemporaryDirectory() as directory:
            path = Path(directory)
            add_watch(path, blocked, 'Toy')
            add_watch(path, blocked, 'Toy')
            add_watch(path, buyable_with_errors, 'Toy')
            with patch('listing_review_worker.amazon_get'), patch('amazon_api.AmazonAPI') as api, \
                    patch('listing_review_worker.listing_batch') as batch:
                api.return_value.seller_id = 'seller'
                api.return_value.refresh_token = 'token'
                batch.side_effect = [[{**blocked, 'status': ['BUYABLE']}], [buyable_with_errors]]
                run(path)
                run(path)
                self.assertEqual([call.args[-1] for call in batch.call_args_list], [[DE], [UK]])
            german, british = read_watchlist(path)
            self.assertEqual(watch_recovery(german), ['Buyable'])
            self.assertEqual(watch_recovery(british), [])
            self.assertTrue(german['ready_since'])
            record_watch_checks(path, {german['id']: ('missing', None),
                                       british['id']: ('checked', {**buyable_with_errors, 'issues': []})})
            german, british = read_watchlist(path)
            self.assertEqual(watch_recovery(german), [])
            self.assertEqual(watch_recovery(british), ['Errors cleared'])
            remove_watch(path, british['id'])
            add_watch(path, buyable_with_errors, 'Toy')
            record_watch_checks(path, {british['id']: ('checked', {**buyable_with_errors, 'issues': []})})
            self.assertEqual(watch_recovery(read_watchlist(path)[1]), [])
