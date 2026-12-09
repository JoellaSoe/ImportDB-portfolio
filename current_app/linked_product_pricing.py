"""Seed a linked product's purchase price from its shared inventory family."""

from decimal import Decimal, ROUND_HALF_UP


LINKED_PRODUCT_PURCHASE_ID = 190


def insert_linked_product_purchase_detail(cursor, source, new_product_id, set_amount):
    """Use the caller's transaction; never change stock or create a receipt."""
    source_id = source['idProductInfo']
    cursor.execute("""
        SELECT pd.price_per_unit, pd.currency, pd.price_includes_tax,
               GREATEST(COALESCE(product.inventory_multiplier, 1), 1) AS units_per_pack
        FROM PurchaseDetails pd
        JOIN ProductInfo product ON product.idProductInfo = pd.idProductInfo
        JOIN Purchases purchase ON purchase.purchase_id = pd.purchase_id
        WHERE (pd.idProductInfo = %s OR product.inventory_item_id = %s)
          AND pd.price_per_unit IS NOT NULL
        ORDER BY (pd.idProductInfo = %s) DESC,
                 (GREATEST(COALESCE(product.inventory_multiplier, 1), 1) = 1) DESC,
                 purchase.date_of_purchase DESC, pd.purchase_detail_id DESC
        LIMIT 1
    """, (source_id, source['inventory_item_id'], source_id))
    priced_row = cursor.fetchone()
    price = currency = includes_tax = None
    if priced_row:
        price = (Decimal(priced_row['price_per_unit']) * set_amount / priced_row['units_per_pack']).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )
        currency = priced_row['currency']
        includes_tax = priced_row['price_includes_tax']

    cursor.execute("""
        INSERT INTO PurchaseDetails (
            purchase_id, idProductInfo, quantity_ordered, price_per_unit, currency, price_includes_tax
        ) VALUES (%s, %s, 1, %s, %s, %s)
    """, (LINKED_PRODUCT_PURCHASE_ID, new_product_id, price, currency, includes_tax))
    return price
