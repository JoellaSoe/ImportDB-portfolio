"""Read-only listing and stock review data, separate from GPSR submission."""
import logging
from collections import defaultdict
from datetime import datetime, timezone
from functools import lru_cache
from urllib.parse import quote

from cryptography.fernet import InvalidToken

from fba_planning import MARKETS as INVENTORY_MARKETS, captured_age, latest_snapshot
from fba_restock import cache_directory, read_encrypted
from listing_watchlist import error_count, listing_key

log = logging.getLogger(__name__)
NEW_CONDITION = 'new_new'
REVIEW_VIEWS = {
    'issues': 'Reported issues',
    'errors': 'Errors only',
    'unbuyable_errors': 'Errors and not buyable only',
    'warnings': 'Warnings only',
    'unbuyable': 'Not buyable',
    'missing': 'Missing listings',
    'all': 'All listings',
}

# Marketplace, display label, Seller Central domain, SP-API region, FBA stock pool.
MARKETS = {
    'A1PA6795UKMFR9': ('Germany', 'amazon.de', 'eu', 'eu'),
    'A1F83G8C2ARO7P': ('United Kingdom', 'amazon.co.uk', 'eu', 'uk'),
    'A13V1IB3VIYZZH': ('France', 'amazon.fr', 'eu', 'eu'),
    'A1RKKUPIHCS9HS': ('Spain', 'amazon.es', 'eu', 'eu'),
    'APJ6JRA9NG5V4': ('Italy', 'amazon.it', 'eu', 'eu'),
    'A1805IZSGTT6HS': ('Netherlands', 'amazon.nl', 'eu', 'eu'),
    'AMEN7PMS3EDWL': ('Belgium', 'amazon.com.be', 'eu', 'eu'),
    'A28R8C7NBKEWEA': ('Ireland', 'amazon.ie', 'eu', 'eu'),
    'A1C3SOZRARQ6R3': ('Poland', 'amazon.pl', 'eu', 'eu'),
    'A2NODRKZP88ZB9': ('Sweden', 'amazon.se', 'eu', 'eu'),
    'ATVPDKIKX0DER': ('United States', 'amazon.com', 'na', 'na'),
    'A2EUQ1WTGCTBG2': ('Canada', 'amazon.ca', 'na', 'na'),
    'A1AM78C64UM0Y8': ('Mexico', 'amazon.com.mx', 'na', 'na'),
}


def review_directory():
    return cache_directory() / 'listing-review'


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def queue_refresh(directory):
    directory.mkdir(parents=True, exist_ok=True)
    try:
        with (directory / 'requested').open('x', encoding='ascii') as request:
            request.write(utc_now())
        return True
    except FileExistsError:
        return False


def refresh_state(directory):
    state = read_encrypted(directory / 'state.enc') or {'status': 'idle'}
    flag = directory / 'requested'
    if flag.exists():
        if state['status'] == 'running':
            try:
                age = datetime.now(timezone.utc) - datetime.fromisoformat(state['updatedAt'])
                if age.total_seconds() < 300:
                    return state
            except (KeyError, ValueError):
                pass
        return {'status': 'queued', 'message': 'Refresh queued. The worker will start shortly.'}
    if state['status'] == 'running':
        return {'status': 'failed', 'message': 'The scan was interrupted. Start a new refresh.'}
    return state


@lru_cache(maxsize=2)
def _read_snapshot(path, modified):
    return read_encrypted(path)


def review_snapshot(directory):
    path = directory / 'snapshot.enc'
    try:
        return _read_snapshot(path, path.stat().st_mtime_ns)
    except FileNotFoundError:
        return None


def reviewable_sku(sku):
    return bool(sku) and not sku.lower().startswith('amzn.gr')


def normalized_listing(item, summary, market, issues):
    return {
        'market': market, 'sku': item['sku'], 'asin': summary['asin'],
        'title': summary.get('itemName'), 'fnsku': summary.get('fnSku'),
        'condition': summary['conditionType'],
        'status': summary.get('status') or [],
        'issues': [{'code': issue.get('code'), 'severity': issue.get('severity'),
                    'message': issue.get('message'),
                    'actions': [a['action'] for a in ((issue.get('enforcements') or {}).get('actions') or []) if a.get('action')]}
                   for issue in issues],
    }


def unpack_listings(items, markets):
    """Do not attach an unscoped issue to the wrong marketplace."""
    rows, recheck = [], defaultdict(set)
    for item in items:
        if not reviewable_sku(item.get('sku')):
            continue
        summaries = [s for s in (item.get('summaries') or []) if s.get('marketplaceId') in markets and s.get('asin')]
        single_market = len({s['marketplaceId'] for s in summaries}) == 1
        for summary in summaries:
            if summary.get('conditionType') != NEW_CONDITION:
                continue
            market = summary['marketplaceId']
            issues = []
            for issue in item.get('issues') or []:
                scope = issue.get('marketplaceIds') or ([issue['marketplaceId']] if issue.get('marketplaceId') else [])
                if market in scope or not scope and single_market:
                    issues.append(issue)
                elif not scope:
                    recheck[market].add(item['sku'])
            rows.append(normalized_listing(item, summary, market, issues))
    return rows, recheck


def group_products(listings, local_rows):
    catalog = defaultdict(list)
    for product in local_rows:
        for field in ('asin', 'asin_us'):
            asin = (product.get(field) or '').strip().upper()
            if asin:
                catalog[(field, asin)].append(product)
    groups = {}
    for row in listings:
        asin = row['asin'].upper()
        region = MARKETS[row['market']][2]
        first, second = ('asin_us', 'asin') if region == 'na' else ('asin', 'asin_us')
        matches = catalog[(first, asin)] or catalog[(second, asin)]
        product = matches[0] if len(matches) == 1 else None
        key = ('product', product['product_id']) if product else ('asin', asin)
        if key not in groups:
            pieces = product.get('local_pieces') if product else None
            groups[key] = {'title': (product or {}).get('title') or row.get('title') or asin,
                           'local': max(0, int(pieces)) // max(1, int(product.get('multiplier') or 1)) if pieces is not None else None,
                           'asins': [], 'listings': []}
        group = groups[key]
        if asin not in group['asins']:
            group['asins'].append(asin)
        group['listings'].append(row)
    for group in groups.values():
        group['listings'].sort(key=lambda row: (list(MARKETS).index(row['market']), row['sku']))
    return list(groups.values())


def amazon_stock(rows):
    """One FNSKU per region; the UK is independent of continental Europe."""
    if any(row.get('stock') is None for row in rows):
        return None
    pools = {}
    for row in rows:
        for unit in row['stock']:
            identity = unit.get('fnsku') or row.get('fnsku') or row['sku']
            key = (MARKETS[row['market']][3], identity, unit.get('condition'))
            pools[key] = max(pools.get(key, 0), unit['quantity'])
    return sum(pools.values())


def synced_inventory(market=''):
    markets = {market} if isinstance(market, str) and market else set(market or ())
    stock = {}
    for marketplace in INVENTORY_MARKETS:
        if markets and marketplace not in markets:
            continue
        try:
            snapshot = latest_snapshot('inventory', marketplace)
            items = (snapshot or {}).get('items')
            if isinstance(items, dict) and captured_age(snapshot) <= 24:
                stock[marketplace] = items
        except (InvalidToken, OSError, ValueError):
            log.warning('Could not read the saved FBA inventory for %s', INVENTORY_MARKETS[marketplace])
    return stock


def listing_stock(row, inventory):
    item = inventory.get(row['market'], {}).get(row['sku'])
    if not item or item.get('asin') != row['asin']:
        return None
    quantity = item.get('available')
    if type(quantity) not in (int, float) or quantity < 0 or quantity % 1 != 0:
        return None
    return [{'fnsku': item.get('fnsku'), 'condition': 'NewItem', 'quantity': int(quantity)}]


def review_listing(row, inventory):
    listing = {**row, 'stock': listing_stock(row, inventory)}
    listing['active_out_of_stock'] = (
        'DISCOVERABLE' in listing['status'] and 'BUYABLE' not in listing['status']
        and not listing['issues'] and amazon_stock([listing]) == 0
    )
    return listing


def can_watch_listing(row):
    return error_count(row) > 0 or ('BUYABLE' not in row['status'] and not row['active_out_of_stock'])


def relevant_listings(listings):
    # Keep legacy results visible until a scan records the condition. Only verified New offers can hide issues.
    rows = [r for r in listings if reviewable_sku(r['sku']) and r.get('condition', NEW_CONDITION) == NEW_CONDITION]
    buyable_markets = {r['market'] for r in rows if r.get('condition') == NEW_CONDITION and 'BUYABLE' in r['status']}
    return [r for r in rows if r['market'] not in buyable_markets or 'BUYABLE' in r['status']]


def select_products(products, market='', view='issues', search='', sort='local_desc', *,
                    inventory, watched=(), checked_markets=()):
    markets = {market} if isinstance(market, str) and market else set(market or ())
    selected = []
    severity = {'errors': 'ERROR', 'unbuyable_errors': 'ERROR', 'warnings': 'WARNING'}.get(view)
    coverage = [key for key in MARKETS if key in checked_markets and (not markets or key in markets)]
    for product in products:
        listed_markets = {row['market'] for row in product['listings']}
        missing_markets = [key for key in coverage if key not in listed_markets]
        if view == 'missing' and not missing_markets:
            continue
        rows = relevant_listings(r for r in product['listings'] if not markets or r['market'] in markets)
        rows = [review_listing(row, inventory) for row in rows]
        for row in rows:
            row['watched'] = listing_key(row) in watched
            row['can_watch'] = can_watch_listing(row)
        if view == 'missing':
            shown = []
        else:
            shown = rows if view == 'all' else [row for row in rows if not row['watched']]
        if (not shown and view != 'missing') or (view == 'issues' and not any(r['issues'] for r in shown)):
            continue
        if view == 'unbuyable' and not any('BUYABLE' not in r['status'] and not r['active_out_of_stock'] for r in shown):
            continue
        if severity:
            matching = []
            for row in shown:
                if view == 'unbuyable_errors' and 'BUYABLE' in row['status']:
                    continue
                issues = [issue for issue in row['issues'] if issue.get('severity') == severity]
                if issues:
                    matching.append({**row, 'issues': issues})
            shown = matching
            if not shown:
                continue
        search_rows = product['listings'] if view == 'missing' else shown
        if search and search not in ' '.join([product['title'], *product['asins'], *(r['sku'] for r in search_rows),
                *(f"{i.get('code') or ''} {i.get('message') or ''}" for r in search_rows for i in r['issues'])]).casefold():
            continue
        known = [row for row in rows if row['stock'] is not None]
        selected.append({**product, 'listings': shown, 'amazon': amazon_stock(known) if known else None,
                         'missing_markets': missing_markets,
                         'partial_stock': 0 < len(known) < len(rows),
                         'issue_count': sum(len(r['issues']) for r in shown)})
    field, _, direction = sort.partition('_')
    def key(row):
        title = row['title'].casefold()
        if field == 'name':
            return (title, row['asins'])
        value = row[field]
        return (value is None, (value or 0) * (-1 if direction == 'desc' else 1), title, row['asins'])
    return sorted(selected, key=key)


def inventory_link(row):
    return f"https://sellercentral.{MARKETS[row['market']][1]}/myinventory/inventory?searchTerm={quote(row['sku'], safe='')}"


def account_health_link(market):
    return f"https://sellercentral.{MARKETS[market][1]}/performance/account/health/product-policies"
