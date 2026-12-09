"""Container reservation calculations and database transactions."""

from flask import flash, has_request_context, request

from container_stock import ContainerStockShortage, check_container_stock
from db import get_db
from inventory_audit import log_audit_tx
from product_inventory import lock_product_inventory_tx, product_inventory_snapshot


def reconcile_container_reservations_tx(cur, product_ids=None, reason="Container reservation updated", context=None, allow_shortage=False):
    """Reserve each sellable product while drawing pieces from shared Importtoys stock."""
    clean_product_ids = sorted({int(pid) for pid in (product_ids or []) if pid})
    if product_ids is not None and not clean_product_ids:
        return []
    if clean_product_ids:
        placeholders = ",".join(["%s"] * len(clean_product_ids))
        cur.execute(
            f"""
            SELECT idProductInfo
            FROM ProductInfo
            WHERE idProductInfo IN ({placeholders})
              AND inventory_item_id IS NOT NULL
            """,
            tuple(clean_product_ids),
        )
    else:
        cur.execute(
            """
            SELECT DISTINCT idProductInfo
            FROM (
                SELECT p.idProductInfo
                FROM container_upload_lines l
                JOIN container_uploads u ON u.upload_id = l.upload_id
                JOIN ProductInfo p ON p.idProductInfo = l.idProductInfo
                WHERE u.shipping_status = 'not_shipped'
                  AND COALESCE(l.printed, 0) = 0
                  AND p.inventory_item_id IS NOT NULL
                UNION
                SELECT idProductInfo
                FROM ProductInventory
                WHERE COALESCE(reserved_usa, 0) <> 0
            ) active_products
            """
        )

    candidate_product_ids = sorted({int(row["idProductInfo"]) for row in (cur.fetchall() or [])})
    changes = []
    plans = []
    for product_id in candidate_product_ids:
        cur.execute(
            """
            SELECT
                p.inventory_item_id, p.ASIN, p.ProductTitle,
                GREATEST(COALESCE(p.inventory_multiplier, 1), 1) AS inventory_multiplier,
                COALESCE(i.Importtoys, 0) AS Importtoys
            FROM ProductInfo p
            JOIN Inventory i ON i.inventory_item_id = p.inventory_item_id
            WHERE p.idProductInfo = %s
            FOR UPDATE
            """,
            (product_id,),
        )
        product = cur.fetchone()
        if not product:
            continue
        inventory_item_id = int(product["inventory_item_id"])
        inventory_multiplier = int(product["inventory_multiplier"] or 1)
        product_inventory = lock_product_inventory_tx(cur, product_id)

        cur.execute(
            """
            SELECT COALESCE(SUM(
                CASE
                    WHEN l.mixed_box_id IS NOT NULL
                        THEN GREATEST(COALESCE(l.items, 0), 0) * GREATEST(COALESCE(m.cartons, 0), 0)
                    ELSE GREATEST(COALESCE(l.items, 0), 0)
                END
            ), 0) AS desired_reserved
            FROM container_upload_lines l
            JOIN container_uploads u ON u.upload_id = l.upload_id
            LEFT JOIN container_mixed_boxes m ON m.mixed_box_id = l.mixed_box_id
            WHERE l.idProductInfo = %s
              AND u.shipping_status = 'not_shipped'
              AND COALESCE(l.printed, 0) = 0
            """,
            (product_id,),
        )
        desired_reserved = int((cur.fetchone() or {}).get("desired_reserved") or 0)
        current_reserved = int((product_inventory or {}).get("reserved_usa") or 0)
        delta_products = desired_reserved - current_reserved
        if delta_products == 0:
            continue
        delta_units = delta_products * inventory_multiplier

        plans.append(dict(product_id=product_id, product=product,
                          inventory_item_id=inventory_item_id, inventory_multiplier=inventory_multiplier,
                          product_inventory=product_inventory, desired_reserved=desired_reserved,
                          delta_products=delta_products, delta_units=delta_units))
    if not allow_shortage:
        check_container_stock(plans)
    # Release stock first so converting between singles and sets is checked together.
    for plan in sorted(plans, key=lambda plan: plan['delta_units'] > 0):
        product_id = plan['product_id']
        inventory_item_id = plan['inventory_item_id']
        inventory_multiplier = plan['inventory_multiplier']
        product_inventory = plan['product_inventory']
        desired_reserved = plan['desired_reserved']
        delta_products, delta_units = plan['delta_products'], plan['delta_units']
        cur.execute("SELECT Importtoys FROM Inventory WHERE inventory_item_id = %s", (inventory_item_id,))
        product = cur.fetchone() or {}
        before_shared = {"Importtoys": int(product.get("Importtoys") or 0)}
        before_product = product_inventory_snapshot(product_inventory)
        if allow_shortage and delta_units > 0:
            cur.execute("UPDATE Inventory SET Importtoys = GREATEST(0, COALESCE(Importtoys, 0) - %s) WHERE inventory_item_id = %s", (delta_units, inventory_item_id))
        else:
            cur.execute(
                """
                UPDATE Inventory
                SET Importtoys = COALESCE(Importtoys, 0) - %s
                WHERE inventory_item_id = %s
                """,
                (delta_units, inventory_item_id),
            )
        cur.execute(
            "UPDATE ProductInventory SET reserved_usa = %s WHERE idProductInfo = %s",
            (desired_reserved, product_id),
        )
        cur.execute(
            "SELECT Importtoys FROM Inventory WHERE inventory_item_id = %s",
            (inventory_item_id,),
        )
        after_shared = {"Importtoys": int((cur.fetchone() or {}).get("Importtoys") or 0)}
        cur.execute(
            "SELECT reserved_usa, GlobalUSA, Amazon, Zapfilment, outbound, printed_usa FROM ProductInventory WHERE idProductInfo = %s",
            (product_id,),
        )
        after_product = product_inventory_snapshot(cur.fetchone() or {})
        audit_context = dict(context or {})
        audit_context.update({
            "source": "container_reservation",
            "reason": reason,
            "product_id": product_id,
            "reserved_delta": delta_products,
            "importtoys_unit_delta": after_shared["Importtoys"] - before_shared["Importtoys"],
            "requested_importtoys_unit_delta": -delta_units,
            "shortage_ignored": bool(allow_shortage and delta_units > max(0, before_shared["Importtoys"])),
            "inventory_multiplier": inventory_multiplier,
        })
        before_shared["_context"] = audit_context
        after_shared["_context"] = audit_context
        log_audit_tx(
            cur,
            table="Inventory",
            action="UPDATE",
            inventory_item_id=inventory_item_id,
            old_data=before_shared,
            new_data=after_shared,
        )
        before_product["_context"] = audit_context
        after_product["_context"] = audit_context
        log_audit_tx(
            cur,
            table="ProductInventory",
            action="PRODUCT_INVENTORY_RESERVE",
            product_id=product_id,
            old_data=before_product,
            new_data=after_product,
        )
        changes.append({
            "idProductInfo": product_id,
            "inventory_item_id": inventory_item_id,
            "reserved_delta": delta_products,
            "importtoys_unit_delta": after_shared["Importtoys"] - before_shared["Importtoys"],
            "requested_importtoys_unit_delta": -delta_units,
            "shortage_ignored": bool(allow_shortage and delta_units > max(0, before_shared["Importtoys"])),
            "reserved_usa": desired_reserved,
        })
    return changes


def reconcile_container_reservations(product_ids=None, reason="Container reservation updated", context=None):
    conn = get_db()
    if conn is None:
        raise RuntimeError("Database unavailable while reconciling container reservations")
    cur = None
    try:
        conn.autocommit = False
        cur = conn.cursor(dictionary=True)
        cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        changes = reconcile_container_reservations_tx(cur, product_ids, reason, context)
        conn.commit()
        return changes
    except ContainerStockShortage as exc:
        conn.rollback()
        if has_request_context() and request.method == 'GET':
            flash(str(exc), 'warning')
            return []
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        try:
            conn.autocommit = True
            if cur:
                cur.close()
        except Exception:
            pass
