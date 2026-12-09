"""Catalog and shelf lookups used by product and Amazon operations."""

from flask import jsonify, render_template, request
from flask_login import login_required

from db import fetch_all, fetch_one
from product_locations import load_location_groups


@login_required
def api_product_route(asin):
    row = fetch_one(
        "SELECT ProductTitle, AmountCarton, Barcode FROM active_products AS ProductInfo WHERE ASIN=%s or ASIN_US=%s",
        (asin, asin)
    )
    if not row:
        return jsonify({'error': 'Not found'}), 404
    return jsonify({'title': row['ProductTitle'], 'amount': row['AmountCarton'], 'barcode': row['Barcode']})


@login_required
def get_stellingen_for_asin(asin):
    product = fetch_one("""
        SELECT idProductInfo
        FROM ProductInfo
        WHERE ASIN = %s OR ASIN_US = %s
        ORDER BY (ASIN = %s) DESC, idProductInfo
        LIMIT 1
    """, (asin, asin, asin))
    grouped = request.args.get('grouped') == '1'
    if not product:
        return (jsonify({'error': 'Product not found'}), 404) if grouped else jsonify([])
    pid = product['idProductInfo']
    group = load_location_groups(fetch_all, [pid]).get(pid)
    if grouped:
        return jsonify(group or {'multiplier': 1, 'own': [], 'singles': []})

    # Preserve the existing array contract for other label callers.
    # Frontpages request both groups explicitly instead of mixing them together.
    capped = []
    counts = {}
    rows = sorted((group or {}).get('own', []), key=lambda row: (
        row.get('Location') or '', {2: 0, 0: 1, 1: 2}.get(int(row.get('Stickered') or 0), 3),
        row['StellingNaam']))
    for row in rows:
        key = (row.get('Location'), int(row.get('Stickered') or 0))
        if counts.get(key, 0) >= 3:
            continue
        counts[key] = counts.get(key, 0) + 1
        capped.append(dict(row, label=f"{row['StellingNaam']} ({row.get('Location') or ''})"))
    return jsonify(capped)


@login_required
def nonstickered():
    query = """
    SELECT
      pi.idProductInfo,
      pi.ASIN,
      pi.ProductTitle,
      pi.image,
      GROUP_CONCAT(DISTINCT st.StellingNaam SEPARATOR ', ') AS StellingNames,
      GROUP_CONCAT(DISTINCT st.Location SEPARATOR ', ') AS Locations,
      COUNT(CASE WHEN si.Stickered = 0 THEN 1 END) AS NonStickeredCount,
      COUNT(CASE WHEN si.Stickered = 1 THEN 1 END) AS StickeredCount
    FROM active_products AS pi
    INNER JOIN stellinginhoud AS si
      ON pi.idProductInfo = si.idProductInfo
    INNER JOIN stellingen AS st
      ON si.StellingId = st.StellingId
    WHERE LOWER(pi.ProductTitle) NOT LIKE '%funko%'
    GROUP BY pi.idProductInfo, pi.ASIN, pi.ProductTitle, pi.image
    ORDER BY NonStickeredCount DESC;
    """
    products = fetch_all(query)
    return render_template('nonstickered.html', products=products)
