"""Queries used by product detail and its sales and sourcing panels."""

from datetime import datetime, timedelta, timezone
import logging

from db import fetch_all, fetch_one


def get_product_amazon_listing_context(product, marketplace_id):
    catalog_data = fetch_all("""
        SELECT catalog_id, asin, item_name, brand, adult_product
        FROM catalog
        WHERE marketplace_id = %s
          AND asin = %s
    """, (marketplace_id, product['ASIN']))

    skus_data = fetch_all("""
        SELECT sku_id, seller_sku
        FROM skus
        WHERE asin = %s
          AND marketplace_id = %s
    """, (product['ASIN'], marketplace_id))

    listings_data = []

    for sku_row in skus_data:
        sku_id = sku_row['sku_id']

        your_offer = fetch_one("""
            SELECT offer_id, sku_id, fulfillment_channel, offer_condition,
                   landed_price, listing_price, shipping_price,
                   is_buy_box, is_prime, marketplace_id, currency_code
            FROM offers
            WHERE marketplace_id = %s
              AND seller_id = %s
              AND sku_id = %s
            LIMIT 1
        """, (marketplace_id, "seller-id-placeholder", sku_id))

        if not your_offer:
            continue

        fees_info = fetch_one("""
            SELECT fba_fees, referral_fee, listing_price
            FROM fees_estimates
            WHERE marketplace_id = %s
              AND sku_id = %s
            ORDER BY updated_at DESC
            LIMIT 1
        """, (marketplace_id, sku_id))

        inv_info = fetch_one("""
            SELECT total_quantity, inbound_quantity, condition_note
            FROM inventory_am
            WHERE sku_id = %s
            LIMIT 1
        """, (sku_id,))

        buy_box_price = your_offer['listing_price']

        if your_offer['is_buy_box'] == 0:
            bb_offer = fetch_one("""
                SELECT listing_price
                FROM offers
                WHERE sku_id = %s
                  AND marketplace_id = %s
                  AND is_buy_box = 1
                LIMIT 1
            """, (sku_id, marketplace_id))

            if bb_offer:
                buy_box_price = bb_offer['listing_price']

        listings_data.append({
            'sku_id': sku_id,
            'seller_sku': sku_row['seller_sku'],
            'offer_id': your_offer['offer_id'],
            'fulfillment_channel': your_offer['fulfillment_channel'],
            'offer_condition': your_offer['offer_condition'],
            'landed_price': float(your_offer['landed_price']),
            'listing_price': float(your_offer['listing_price']),
            'shipping_price': float(your_offer['shipping_price']),
            'is_buy_box': your_offer['is_buy_box'],
            'is_prime': your_offer['is_prime'],
            'currency_code': your_offer['currency_code'],
            'fba_fees': float(fees_info['fba_fees']) if fees_info else 0.00,
            'referral_fee': float(fees_info['referral_fee']) if fees_info else 0.00,
            'inventory_total': inv_info['total_quantity'] if inv_info else 0,
            'inventory_inbound': inv_info['inbound_quantity'] if inv_info else 0,
            'condition_note': inv_info['condition_note'] if inv_info else 'N/A',
            'buy_box_price': float(buy_box_price)
        })

    return catalog_data, skus_data, listings_data


def get_sales_date_range(period, custom_start=None, custom_end=None):
    """
    Returns (start_date, end_date) as Python date objects based on a period like
    'past_day','past_week','past_month','past_6_months','past_year','all_time','custom'.
    """
    today = datetime.now(timezone.utc).date()
    if period == 'past_day':
        start_date = today - timedelta(days=1)
        end_date = today
    elif period == 'past_week':
        start_date = today - timedelta(days=7)
        end_date = today
    elif period == 'past_month':
        start_date = today - timedelta(days=30)
        end_date = today
    elif period == 'past_3_months':
        start_date = today - timedelta(days=90)
        end_date = today
    elif period == 'past_6_months':
        start_date = today - timedelta(days=180)
        end_date = today
    elif period == 'past_year':
        start_date = today - timedelta(days=365)
        end_date = today
    elif period == 'all_time':
        # Arbitrary old date as a start
        start_date = datetime(2000, 1, 1).date()
        end_date = today
    elif period == 'custom':
        try:
            start_date = datetime.strptime(custom_start, "%Y-%m-%d").date()
            end_date   = datetime.strptime(custom_end,   "%Y-%m-%d").date()
        except (ValueError, TypeError):
            # Fallback to past month if parsing fails
            start_date = today - timedelta(days=30)
            end_date = today
    else:
        # Default to past month
        start_date = today - timedelta(days=30)
        end_date = today
    return start_date, end_date


def get_aggregated_sales_data(asin, marketplace, period='past_month', custom_start=None, custom_end=None, sku=None):
    start_date, end_date = get_sales_date_range(period, custom_start, custom_end)
    logging.debug(f"Helper Function: Calculated date range: {start_date} to {end_date}")

    # Build the sales_query with optional SKU filtering
    sales_query = """
        SELECT
            SUM(om.order_count) AS total_order_count,
            SUM(om.order_item_count) AS total_order_item_count,
            SUM(om.unit_count) AS total_units_sold,
            SUM(om.total_sales) AS total_sales,
            s.sku_id
        FROM order_metrics om
        JOIN skus s ON om.sku_id = s.sku_id
        WHERE s.asin = %s
          AND s.marketplace_id = %s
          AND om.metric_date BETWEEN %s AND %s
    """
    sales_params = (asin, marketplace, start_date, end_date)

    if sku:
        sales_query += " AND s.sku_id = %s"
        sales_params += (sku,)

    sales_query += " GROUP BY s.sku_id"

    logging.debug(f"Helper Function: Executing sales_query: {sales_query} with params: {sales_params}")

    # Fetch aggregated sales data
    aggregated_sales = fetch_all(sales_query, params=sales_params)
    logging.debug(f"Helper Function: Aggregated Sales Data Count: {len(aggregated_sales)}")
    logging.debug(f"Helper Function: Aggregated Sales Data: {aggregated_sales}")

    # Prepare data for the table
    table_data = []
    for record in aggregated_sales:
        table_data.append({
            'sku_id': record['sku_id'],
            'order_count': int(record['total_order_count']) if record['total_order_count'] else 0,
            'order_item_count': int(record['total_order_item_count']) if record['total_order_item_count'] else 0,
            'unit_count': int(record['total_units_sold']) if record['total_units_sold'] else 0,
            'total_sales': float(record['total_sales']) if record['total_sales'] else 0.0
        })

    logging.debug(f"Helper Function: Prepared table_data Count: {len(table_data)}")
    logging.debug(f"Helper Function: Prepared table_data: {table_data}")

    return table_data, start_date, end_date


def get_product_detail_sales_payload(product, marketplace_id, period, custom_start=None, custom_end=None, sku=None):
    sku_query = """
        SELECT sku_id, seller_sku
        FROM skus
        WHERE asin = %s
          AND marketplace_id = %s
    """
    skus_data = fetch_all(sku_query, params=(product['ASIN'], marketplace_id)) or []
    sku_ids = [row['sku_id'] for row in skus_data]

    default_sku = sku if sku else (sku_ids[0] if sku_ids else None)

    if not default_sku:
        return {
            "ok": True,
            "sku": None,
            "skus_data": skus_data,
            "sales_data": [],
            "chart_labels": [],
            "chart_units_sold": [],
            "chart_total_sales": [],
        }

    table_data, start_date, end_date = get_aggregated_sales_data(
        asin=product['ASIN'],
        marketplace=marketplace_id,
        period=period,
        custom_start=custom_start,
        custom_end=custom_end,
        sku=default_sku
    )

    per_date_sales_query = """
        SELECT
            om.metric_date,
            SUM(om.unit_count) AS unit_count,
            SUM(om.total_sales) AS total_sales
        FROM order_metrics om
        JOIN skus s ON om.sku_id = s.sku_id
        WHERE s.asin = %s
          AND s.marketplace_id = %s
          AND om.metric_date BETWEEN %s AND %s
          AND s.sku_id = %s
        GROUP BY om.metric_date
        ORDER BY om.metric_date
    """

    per_date_sales = fetch_all(
        per_date_sales_query,
        params=(product['ASIN'], marketplace_id, start_date, end_date, default_sku)
    ) or []

    return {
        "ok": True,
        "sku": default_sku,
        "skus_data": skus_data,
        "sales_data": table_data or [],
        "chart_labels": [
            record['metric_date'].strftime('%Y-%m-%d')
            for record in per_date_sales
        ],
        "chart_units_sold": [
            int(record['unit_count'] or 0)
            for record in per_date_sales
        ],
        "chart_total_sales": [
            float(record['total_sales'] or 0)
            for record in per_date_sales
        ],
    }


def estimate_3month_sales_from_rank(asin, keepa_domain):
    rows = fetch_all(
        """
        SELECT ts, value
        FROM keepa_csv_points
        WHERE asin = %s
          AND domain = %s
          AND dataset_index = 3
          AND value > 0
        ORDER BY ts
        """,
        (asin, keepa_domain)
    )

    if not rows:
        return None

    # Last 30 days only
    max_ts = rows[-1]["ts"]
    cutoff = max_ts - (30 * 24 * 60 * 3)
    data = [r["value"] for r in rows if r["ts"] >= cutoff]

    if len(data) < 3:
        return None

    sales = 0
    prev = data[0]

    for cur in data[1:]:
        # Skip tiny jitter
        if cur >= prev:
            prev = cur
            continue

        drop = prev - cur
        drop_pct = drop / prev

        # Only count meaningful drops (>5%)
        if drop_pct >= 0.06:
            sales += 1

        prev = cur

    return sales


def find_product_by_asin_or_us_asin(asin):
    asin = (asin or "").strip()
    if not asin:
        return None
    return fetch_one(
        """
        SELECT idProductInfo, ASIN, ASIN_US, ProductTitle, Modelnumber
        FROM ProductInfo
        WHERE UPPER(COALESCE(ASIN, '')) = UPPER(%s)
           OR UPPER(COALESCE(ASIN_US, '')) = UPPER(%s)
        ORDER BY
            CASE WHEN UPPER(COALESCE(ASIN, '')) = UPPER(%s) THEN 0 ELSE 1 END,
            idProductInfo
        LIMIT 1
        """,
        (asin, asin, asin),
    )
