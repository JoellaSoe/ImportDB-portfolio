"""Product lifecycle changes that preserve dependent records."""
import json


def product_snapshot(product):
    return json.loads(json.dumps(product, default=str))


def mark_product_deleted(cursor, product_id, audit):
    cursor.execute("SELECT * FROM ProductInfo WHERE idProductInfo = %s FOR UPDATE", (product_id,))
    product = cursor.fetchone()
    if not product:
        raise ValueError(f"Product with ID {product_id} not found.")
    if product.get('deleted_at') is not None:
        return False
    cursor.execute(
        "UPDATE ProductInfo SET deleted_at = UTC_TIMESTAMP(6) WHERE idProductInfo = %s",
        (product_id,),
    )
    cursor.execute("SELECT * FROM ProductInfo WHERE idProductInfo = %s", (product_id,))
    deleted = cursor.fetchone()
    audit(cursor, table='ProductInfo', action='DELETE', product_id=product_id,
          old_data=product_snapshot(product), new_data=product_snapshot(deleted))
    return True


def restore_marked_product(cursor, product, audit_id, audit):
    product_id = product['idProductInfo']
    cursor.execute(
        "SELECT audit_id FROM ProductInfo_Audit WHERE product_id = %s AND action = 'DELETE' "
        "ORDER BY audit_id DESC LIMIT 1 FOR UPDATE",
        (product_id,),
    )
    latest = cursor.fetchone()
    if not latest or int(latest['audit_id']) != int(audit_id):
        raise ValueError('Use the most recent deletion record to restore this product.')
    cursor.execute("UPDATE ProductInfo SET deleted_at = NULL WHERE idProductInfo = %s", (product_id,))
    audit(cursor, table='ProductInfo', action='UPDATE', product_id=product_id,
          old_data=product_snapshot(product), new_data=product_snapshot({**product, 'deleted_at': None}))


def deleted_product_asins(fetch_all):
    rows = fetch_all("""
        SELECT DISTINCT identifiers.asin FROM (
            SELECT ASIN AS asin FROM ProductInfo WHERE deleted_at IS NOT NULL
            UNION SELECT ASIN_US AS asin FROM ProductInfo WHERE deleted_at IS NOT NULL
        ) identifiers
        WHERE NULLIF(TRIM(identifiers.asin), '') IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM active_products p
              WHERE p.ASIN = identifiers.asin OR p.ASIN_US = identifiers.asin
          )
    """) or []
    return {row['asin'].strip().upper() for row in rows}
