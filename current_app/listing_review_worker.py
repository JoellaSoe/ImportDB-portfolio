"""Background scanner. Only read requests are sent to Amazon."""
import argparse
import logging
import re
import time
from collections import Counter, defaultdict
from urllib.parse import quote

from fba_restock import save_encrypted
from fba_restock_worker import load_environment, worker_lock
from listing_review import (MARKETS, group_products, queue_refresh, refresh_state, relevant_listings,
                            review_directory, reviewable_sku, unpack_listings, utc_now)
from listing_watchlist import listing_key, read_watchlist, record_watch_checks, watches_due

log = logging.getLogger(__name__)


class ScanError(ValueError):
    """An error whose message is safe to print in the worker journal."""


def describe_error(error):
    response = getattr(error, 'response', None)
    if response is not None:
        details = [f'HTTP {response.status_code}']
        try:
            errors = response.json().get('errors') or []
            code = errors[0].get('code') if isinstance(errors, list) and errors else None
        except (ValueError, AttributeError, TypeError):
            code = None
        request_id = response.headers.get('x-amzn-requestid')
        for label, value in [('code', code), ('request', request_id)]:
            if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', value):
                details.append(f'{label}={value}')
        return ' '.join(details)
    return str(error) if isinstance(error, ScanError) else type(error).__name__


def amazon_get(api, context, pause):
    from tenacity import stop_after_attempt

    def before_retry(retry):
        log.warning('%s: Amazon request attempt %s failed (%s); retrying in %.1fs', context,
                    retry.attempt_number, describe_error(retry.outcome.exception()), retry.next_action.sleep)

    fetch = api.get.retry_with(stop=stop_after_attempt(3), before_sleep=before_retry)

    def get(path, params):
        time.sleep(pause)
        return fetch(api, path, params=params)

    return get


def listing_counts(rows):
    issues = [issue for row in rows for issue in row['issues']]
    codes = Counter(code if isinstance(code, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', code) else 'unclassified'
                    for issue in issues for code in [issue.get('code')])
    top_codes = ', '.join(f'{code}×{count}' for code, count in codes.most_common(4)) or 'none'
    return (f'{len(rows)} listings, {sum("BUYABLE" in row["status"] for row in rows)} buyable, '
            f'{sum(bool(row["issues"]) for row in rows)} with issues '
            f'({sum(issue["severity"] == "ERROR" for issue in issues)} errors, '
            f'{sum(issue["severity"] == "WARNING" for issue in issues)} warnings; top codes: {top_codes})')


def batches(skus, size):
    ordinary = sorted(sku for sku in skus if ',' not in sku)
    for offset in range(0, len(ordinary), size):
        yield ordinary[offset:offset+size]
    for sku in sorted(sku for sku in skus if ',' in sku):
        yield [sku]


def listing_pages(get, path, params):
    seen = set()
    for _ in range(100):
        data = get(path, params)
        if data.get('errors') or not isinstance(data.get('items'), list):
            raise ScanError('Amazon response missing a complete items list')
        yield from data['items']
        token = (data.get('pagination') or {}).get('nextToken')
        if not token:
            return
        if token in seen:
            raise ScanError('Amazon pagination repeated a token')
        seen.add(token)
        params = {**params, 'pageToken': token}
    raise ScanError('Amazon pagination did not finish')


def listing_batch(get, seller, skus, markets):
    path = 'listings/2021-08-01/items/' + quote(seller, safe='')
    params = {'marketplaceIds': ','.join(markets), 'includedData': 'summaries,issues',
              'issueLocale': 'en_GB', 'pageSize': 20}
    if ',' in skus[0]:
        from requests.exceptions import HTTPError
        try:
            items = [get(path + '/' + quote(skus[0], safe=''), {'marketplaceIds': params['marketplaceIds'],
                        'includedData': params['includedData'], 'issueLocale': params['issueLocale']})]
        except HTTPError as error:
            if error.response is None or error.response.status_code != 404:
                raise
            items = []
    else:
        items = list(listing_pages(get, path, {**params, 'identifiers': ','.join(skus), 'identifiersType': 'SKU'}))
    rows, recheck = unpack_listings(items, markets)
    for market, pending in recheck.items():
        confirmed = listing_batch(get, seller, sorted(pending), [market])
        if {(r['market'], r['sku']) for r in confirmed} != {(market, sku) for sku in pending}:
            raise ScanError(f'Could not attribute issues for {len(pending)} SKUs in {MARKETS[market][0]}')
        rows = [r for r in rows if r['market'] != market or r['sku'] not in pending] + confirmed
    return rows


def read_catalog():
    import mysql.connector
    from config import Config
    config = Config.CLONE_DB if Config.USE_CLONE else Config.NEW_DB
    with mysql.connector.connect(**config) as connection, connection.cursor(dictionary=True) as cursor:
        cursor.execute('SELECT marketplace_id, seller_sku FROM skus WHERE marketplace_id IN (' +
                       ','.join(['%s'] * len(MARKETS)) + ')', tuple(MARKETS))
        known = cursor.fetchall()
        cursor.execute('''SELECT p.idProductInfo AS product_id, p.ASIN AS asin, p.ASIN_US AS asin_us,
                          p.ProductTitle AS title, p.inventory_multiplier AS multiplier, i.Importtoys AS local_pieces
                          FROM active_products p JOIN Inventory i ON i.inventory_item_id=p.inventory_item_id
                          WHERE p.ASIN IS NOT NULL OR p.ASIN_US IS NOT NULL''')
        return known, cursor.fetchall()


def collect(progress):
    from amazon_api import AmazonAPI
    known, local = read_catalog()
    seeds = defaultdict(set)
    for row in known:
        sku = row['seller_sku']
        if reviewable_sku(sku):
            seeds[MARKETS[row['marketplace_id']][2]].add(sku)
    if not seeds:
        raise ScanError('No known seller SKUs to check')
    log.info('Catalog loaded: %s SKU-marketplace records, %s unique SKUs across regions, %s local products',
             len(known), sum(len(skus) for skus in seeds.values()), len(local))
    rows = {}
    for region, skus in seeds.items():
        api = AmazonAPI(region=region, timeout=15)
        if not api.seller_id or not api.refresh_token:
            raise ScanError(f'Missing Amazon credentials for {region.upper()}')
        markets = [market for market, entry in MARKETS.items() if entry[2] == region]
        chunks = list(batches(skus, 20))
        log.info('%s listing scan: %s SKUs in %s batches across %s', region.upper(), len(skus), len(chunks),
                 ', '.join(MARKETS[market][0] for market in markets))
        for idx, chunk in enumerate(chunks):
            context = f'{region.upper()} listings batch {idx+1}/{len(chunks)}'
            if idx % 15 == 0:
                progress(f'Checking {region.upper()} listing status · batch {idx+1} of {len(chunks)}')
            started = time.monotonic()
            try:
                found = listing_batch(amazon_get(api, context, .25), api.seller_id, chunk, markets)
            except Exception as exc:
                raise ScanError(f'{context} ({len(chunk)} SKUs): {describe_error(exc)}') from exc
            log.info('%s: %s/%s SKUs returned, %s; %s batches left in region (%.1fs)', context,
                     len({row['sku'] for row in found}), len(chunk), listing_counts(found),
                     len(chunks)-idx-1, time.monotonic()-started)
            for row in found:
                rows[(row['market'], row['sku'])] = row
    return {'capturedAt': utc_now(), 'products': group_products(rows.values(), local), 'conditionsChecked': True,
            'listings': len(rows), 'checkedMarkets': [m for m in MARKETS if MARKETS[m][2] in seeds]}


def check_due_watches(directory):
    from amazon_api import AmazonAPI

    by_market = defaultdict(lambda: defaultdict(list))
    for entry in watches_due(read_watchlist(directory)):
        by_market[entry['market']][entry['sku']].append(entry)

    clients, results = {}, {}
    for market, entries_by_sku in by_market.items():
        country, _, region, _ = MARKETS[market]
        if region not in clients:
            clients[region] = AmazonAPI(region=region, timeout=15)
        api = clients[region]
        context = f'{country} listing watchlist'
        for chunk in batches(entries_by_sku, 20):
            try:
                if not api.seller_id or not api.refresh_token:
                    raise ScanError(f'Missing Amazon credentials for {region.upper()}')
                rows = listing_batch(amazon_get(api, context, .25), api.seller_id, chunk, [market])
                found = {listing_key(row): row for row in rows}
            except Exception as exc:
                log.warning('%s: could not check %s SKUs (%s)', context, len(chunk), describe_error(exc))
                found = None
            for sku in chunk:
                for entry in entries_by_sku[sku]:
                    if found is None:
                        results[entry['id']] = ('failed', None)
                    else:
                        row = found.get(listing_key(entry))
                        results[entry['id']] = ('checked' if row is not None else 'missing', row)
    if results:
        record_watch_checks(directory, results)
        counts = Counter(status for status, _ in results.values())
        log.info('Listing watchlist: %s checked, %s unavailable, %s failed',
                 counts['checked'], counts['missing'], counts['failed'])


def run_watch_checks(directory):
    try:
        if watches_due(read_watchlist(directory)):
            with worker_lock(directory) as acquired:
                if acquired:
                    check_due_watches(directory)
    except Exception as exc:
        log.error('Could not update the listing watchlist (%s)', describe_error(exc))


def run(directory):
    flag = directory / 'requested'
    if not flag.exists():
        run_watch_checks(directory)
        return
    with worker_lock(directory) as acquired:
        if not acquired:
            active = refresh_state(directory)
            if active['status'] == 'running':
                log.info('Listing review still running: %s', active['message'])
            return
        if not flag.exists():
            return
        def state(status, message):
            save_encrypted(directory / 'state.enc', {'status': status, 'message': message, 'updatedAt': utc_now()})
        started = time.monotonic()
        phase = 'Starting listing review'
        def progress(message):
            nonlocal phase
            phase = message
            state('running', message)
            log.info('Listing review: %s', message)
        try:
            progress('Reading the seller catalog')
            snapshot = collect(progress)
            save_encrypted(directory / 'snapshot.enc', snapshot)
            state('done', 'Refresh complete.')
            affected = sum(any(row['issues'] for row in relevant_listings(p['listings'])) for p in snapshot['products'])
            log.info('Review page updated: %s listings across %s products (%s products with issues), %s marketplaces; '
                     'finished in %.0fs', snapshot['listings'], len(snapshot['products']),
                     affected, len(snapshot['checkedMarkets']), time.monotonic()-started)
        except Exception as exc:
            state('failed', 'Refresh failed. Previous results, if any, are still available. Try again.')
            log.error('Listing review failed after %.0fs during %s: %s. Previous results kept.',
                      time.monotonic() - started, phase, describe_error(exc))
        finally:
            flag.unlink(missing_ok=True)
    run_watch_checks(directory)


def configure_logging():
    handler = logging.StreamHandler()
    handler.addFilter(lambda record: record.name == log.name)
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s', handlers=[handler])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--request', action='store_true', help='Queue a scan before running the worker')
    args = parser.parse_args()
    load_environment()
    configure_logging()
    directory = review_directory()
    if args.request:
        queue_refresh(directory)
    run(directory)
