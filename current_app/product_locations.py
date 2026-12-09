"""Live shared single locations and separate locations for assembled sets."""
from collections import defaultdict
import re


def _multiplier(product):
    return max(1, int(product.get('inventory_multiplier') or 1))


def _deduplicate(rows, preferred_product_id=None):
    # Prefer a product's explicit label/size metadata when a shared shelf has
    # also been assigned to another single variant. Never duplicate that shelf.
    ordered = sorted(rows, key=lambda r: (r['idProductInfo'] != preferred_product_id,
                                          r['idProductInfo'], r.get('id', 0)))
    shelves = {}
    for row in ordered:
        shelves.setdefault(row['StellingId'], dict(row))
    return sorted(shelves.values(), key=lambda r: (
        str(r.get('Location') or ''),
        re.sub(r'\d+', lambda m: m[0].zfill(12), str(r['StellingNaam']))))


def resolve_location_groups(products, rows, product_ids=None):
    by_product = defaultdict(list)
    for row in rows:
        by_product[row['idProductInfo']].append(row)
    shared = defaultdict(list)
    for product in products:
        if product.get('inventory_item_id') is not None and _multiplier(product) == 1:
            shared[product['inventory_item_id']].extend(by_product[product['idProductInfo']])
    family_ids = defaultdict(set)
    for product in products:
        if product.get('inventory_item_id') is not None:
            family_ids[product['inventory_item_id']].add(product['idProductInfo'])
    wanted = None if product_ids is None else set(product_ids)
    result = {}
    for product in products:
        pid = product['idProductInfo']
        if wanted is not None and pid not in wanted:
            continue
        multiplier = _multiplier(product)
        singles = shared.get(product.get('inventory_item_id'), [])
        if product.get('inventory_item_id') is None and multiplier == 1:
            singles = by_product[pid]
        result[pid] = {
            'multiplier': multiplier,
            'has_variants': (multiplier > 1 or
                             len(family_ids.get(product.get('inventory_item_id'), set())) > 1 or
                             bool(product.get('ASIN_US') and product.get('ASIN_US') != product.get('ASIN'))),
            'own': _deduplicate(by_product[pid], pid) if multiplier > 1 else _deduplicate(singles, pid),
            'singles': _deduplicate(singles, pid),
        }
    return result


def load_location_groups(fetch_all, product_ids=None):
    products = fetch_all('SELECT idProductInfo, inventory_item_id, inventory_multiplier, ASIN, ASIN_US FROM ProductInfo') or []
    if product_ids is not None:
        product_ids = {int(pid) for pid in product_ids if pid is not None}
        if not product_ids:
            return {}
        inventory_ids = {p['inventory_item_id'] for p in products
                         if p['idProductInfo'] in product_ids and p.get('inventory_item_id') is not None}
        source_ids = sorted({p['idProductInfo'] for p in products
                             if p['idProductInfo'] in product_ids or
                             (_multiplier(p) == 1 and p.get('inventory_item_id') in inventory_ids)})
        if not source_ids:
            return {}
        where = 'WHERE si.idProductInfo IN (' + ','.join(['%s'] * len(source_ids)) + ')'
        params = tuple(source_ids)
    else:
        where, params = '', ()
    rows = fetch_all(f'''
        SELECT si.id, si.idProductInfo, si.Stickered, si.IsLarge,
               s.StellingId, s.StellingNaam, s.Location,
               CASE si.IsLarge WHEN 1 THEN 'Blok/120' ELSE 'EURO' END AS PalletType
        FROM stellinginhoud si
        JOIN stellingen s ON s.StellingId = si.StellingId
        {where}
    ''', params) or []
    return resolve_location_groups(products, rows, product_ids)


def format_locations(rows, limit=3, unstickered_first=False):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row.get('Location') or 'Unknown location'].append(row)
    parts = []
    for location, shelves in sorted(grouped.items()):
        shelves = sorted(shelves, key=lambda row: int(row.get('Stickered') or 0),
                         reverse=not unstickered_first)
        shown = shelves if limit is None else shelves[:limit]
        names = [f"{row['StellingNaam']} ({ {0: '×', 1: '✔', 2: 'US'}.get(int(row.get('Stickered') or 0), '×') })"
                 for row in shown]
        if len(shown) < len(shelves):
            names.append(f'+{len(shelves) - len(shown)} more')
        parts.append(f"{location}: {', '.join(names)}")
    return '; '.join(parts) if parts else 'Not assigned'


def packing_location_lines(group, unstickered_first=False):
    if not group:
        return [{'label': '', 'text': 'Not assigned'}]
    multiplier = group['multiplier']
    lines = [{'label': f'Sets (×{multiplier})' if multiplier > 1 else ('Singles' if group.get('has_variants') else ''),
              'text': format_locations(group['own'], unstickered_first=unstickered_first)}]
    if multiplier > 1:
        lines.append({'label': 'Singles', 'text': format_locations(group['singles'], unstickered_first=unstickered_first)})
    return lines


def format_search_term(user_input):
    """
    Formats the search term to match the 'numberOfIsle_letterOfIsle_numberOfHeight' pattern.

    Args:
        user_input (str): The raw search input from the user.

    Returns:
        str: The formatted search term.
    """
    # Regular expression to detect letters without underscores on both sides
    formatted_input = re.sub(r'(\d)([A-Za-z])(\d)', r'\1_\2_\3', user_input)  # 1A7 -> 1_A_7
    formatted_input = re.sub(r'([A-Za-z])(\d)', r'_\1_\2', formatted_input)  # A7 -> _A_7
    formatted_input = re.sub(r'(\d)([A-Za-z])', r'\1_\2_', formatted_input)  # 12O -> 12_O_
    return formatted_input
