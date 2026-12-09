"""US FBA shipment state and product matching."""

from collections import defaultdict
import json
import logging

from amazon_web_client import amazon_api_na
from db import fetch_all


FBA_USA_BLOCKED_AMAZON_STATUSES = {"CANCELLED"}


def fetch_fba_usa_shipments(status_filter="open", q=""):
    where = []
    params = []

    if status_filter == "deducted":
        where.append("s.status = 'deducted'")
    elif status_filter == "all":
        pass
    else:
        where.append("s.status <> 'deducted'")

    if q:
        like = f"%{q.lower()}%"
        where.append(
            """
            (
                LOWER(COALESCE(s.shipment_name, '')) LIKE %s
                OR LOWER(COALESCE(s.shipment_confirmation_id, '')) LIKE %s
                OR LOWER(COALESCE(s.amazon_shipment_id, '')) LIKE %s
                OR EXISTS (
                    SELECT 1
                    FROM fba_usa_shipment_items i2
                    WHERE i2.shipment_id = s.id
                      AND (
                          LOWER(COALESCE(i2.asin, '')) LIKE %s
                          OR LOWER(COALESCE(i2.asin_us, '')) LIKE %s
                          OR LOWER(COALESCE(i2.sku, '')) LIKE %s
                          OR LOWER(COALESCE(i2.product_title, '')) LIKE %s
                      )
                )
            )
            """
        )
        params.extend([like, like, like, like, like, like, like])

    where_sql = "WHERE " + " AND ".join(where) if where else ""
    return fetch_all(
        f"""
        SELECT
            s.*,
            deducted_user.username AS deducted_by_name,
            COALESCE(stats.item_count, 0) AS item_count,
            COALESCE(stats.total_sets, 0) AS total_sets,
            COALESCE(stats.total_deducted_units, 0) AS total_deducted_units
        FROM fba_usa_shipments s
        LEFT JOIN (
            SELECT
                shipment_id,
                COUNT(id) AS item_count,
                COALESCE(SUM(quantity), 0) AS total_sets,
                COALESCE(SUM(deducted_quantity), 0) AS total_deducted_units
            FROM fba_usa_shipment_items
            GROUP BY shipment_id
        ) stats ON stats.shipment_id = s.id
        LEFT JOIN users deducted_user ON deducted_user.id = s.deducted_by
        {where_sql}
        ORDER BY
            CASE WHEN s.status = 'deducted' THEN 1 ELSE 0 END,
            s.synced_at DESC,
            s.id DESC
        LIMIT 300
        """,
        tuple(params),
    )


def fetch_fba_usa_items_by_shipment(shipment_ids):
    """Resolve open items against today's catalog; preserve deducted snapshots."""
    # ProductInfo uses general_ci, while shipment ASINs use 0900_ai_ci.
    # Explicitly collate comparisons or MySQL rejects the entire item query.
    if not shipment_ids:
        return {}

    placeholders = ", ".join(["%s"] * len(shipment_ids))
    rows = fetch_all(
        f"""
        SELECT
            i.id,
            i.shipment_id,
            i.asin,
            i.sku,
            i.quantity,
            i.deducted_quantity,
            CASE WHEN s.status = 'deducted' THEN i.idProductInfo
                 ELSE p.idProductInfo END AS idProductInfo,
            CASE WHEN s.status = 'deducted' THEN i.inventory_item_id
                 ELSE p.inventory_item_id END AS inventory_item_id,
            CASE WHEN s.status = 'deducted' THEN i.asin_us
                 ELSE p.ASIN_US END AS asin_us,
            CASE WHEN s.status = 'deducted' THEN i.product_title
                 ELSE p.ProductTitle END AS product_title,
            CASE WHEN s.status = 'deducted' THEN i.inventory_multiplier
                 WHEN COALESCE(p.inventory_multiplier, 1) < 1 THEN 1
                 ELSE COALESCE(p.inventory_multiplier, 1) END AS inventory_multiplier,
            p.ProductTitle,
            p.Modelnumber,
            COALESCE(pi.GlobalUSA, 0) AS GlobalUSA
        FROM fba_usa_shipment_items i
        JOIN fba_usa_shipments s ON s.id = i.shipment_id
        LEFT JOIN ProductInfo p ON p.idProductInfo = CASE
            WHEN s.status = 'deducted' THEN i.idProductInfo
            ELSE COALESCE(
                (SELECT MIN(us.idProductInfo) FROM ProductInfo us
                 WHERE us.ASIN_US = TRIM(i.asin) COLLATE utf8mb4_general_ci
                   AND TRIM(i.asin) <> ''),
                (SELECT MIN(fallback.idProductInfo) FROM ProductInfo fallback
                 WHERE fallback.ASIN = TRIM(i.asin) COLLATE utf8mb4_general_ci
                   AND TRIM(i.asin) <> '')
            )
        END
        LEFT JOIN ProductInventory pi ON pi.idProductInfo = CASE
            WHEN s.status = 'deducted' THEN i.idProductInfo
            ELSE p.idProductInfo
        END
        WHERE i.shipment_id IN ({placeholders})
        ORDER BY i.id ASC
        """,
        tuple(shipment_ids),
    )

    grouped = defaultdict(list)
    for row in rows:
        grouped[row["shipment_id"]].append(row)
    return grouped


def is_fba_usa_amazon_status_blocked(status):
    normalized = (status or "").strip().upper()
    return normalized in FBA_USA_BLOCKED_AMAZON_STATUSES


def get_fba_usa_amazon_status(shipment_details):
    return (
        shipment_details.get("status")
        or shipment_details.get("shipmentStatus")
        or ""
    ).strip()


def normalize_fba_usa_destination_country(shipment_details):
    destination = shipment_details.get("destination") or {}
    address = destination.get("address") or {}
    return (address.get("countryCode") or "").strip().upper()


def fetch_fba_usa_amazon_items(plan_id, amazon_shipment_id):
    totals = defaultdict(int)
    try:
        boxes_resp = amazon_api_na.get(
            f"inbound/fba/2024-03-20/inboundPlans/{plan_id}/shipments/{amazon_shipment_id}/boxes"
        )
    except Exception:
        logging.exception("Could not fetch boxes for USA FBA shipment %s; falling back to items.", amazon_shipment_id)
        boxes_resp = {}

    for box in boxes_resp.get("boxes", []) or []:
        box_count = int(box.get("count") or 1)
        for item in box.get("items", []) or []:
            asin = (item.get("asin") or "").strip()
            sku = (item.get("msku") or item.get("sku") or "").strip()
            quantity = int(item.get("quantity") or 0)
            if asin or sku:
                totals[(asin, sku)] += quantity * box_count

    if not totals:
        items_resp = amazon_api_na.get(
            f"inbound/fba/2024-03-20/inboundPlans/{plan_id}/shipments/{amazon_shipment_id}/items"
        )
        for item in items_resp.get("items", []) or items_resp.get("shipmentItems", []) or []:
            asin = (item.get("asin") or item.get("ASIN") or "").strip()
            sku = (item.get("msku") or item.get("sellerSku") or item.get("sku") or "").strip()
            quantity = int(item.get("quantity") or item.get("quantityShipped") or 0)
            if asin or sku:
                totals[(asin, sku)] += quantity

    return [
        {"asin": asin, "sku": sku, "quantity": quantity}
        for (asin, sku), quantity in sorted(totals.items(), key=lambda pair: pair[0])
    ]


def match_fba_usa_product_for_cursor(cur, asin):
    asin = (asin or "").strip()
    if not asin:
        return None

    cur.execute(
        """
        SELECT
            idProductInfo,
            inventory_item_id,
            ASIN,
            ASIN_US,
            ProductTitle,
            COALESCE(inventory_multiplier, 1) AS inventory_multiplier
        FROM ProductInfo
        WHERE ASIN_US = %s OR ASIN = %s
        ORDER BY
            CASE WHEN ASIN_US = %s THEN 0 ELSE 1 END,
            idProductInfo
        LIMIT 1
        """,
        (asin, asin, asin),
    )
    return cur.fetchone()


def fetch_fba_usa_current_amazon_shipment(shipment):
    plan_id = shipment.get("plan_id")
    amazon_shipment_id = shipment.get("amazon_shipment_id")
    if not plan_id or not amazon_shipment_id:
        raise RuntimeError("Missing Amazon plan or shipment id; cannot verify shipment before deduction.")

    shipment_details = amazon_api_na.get(
        f"inbound/fba/2024-03-20/inboundPlans/{plan_id}/shipments/{amazon_shipment_id}"
    )
    fresh_status = get_fba_usa_amazon_status(shipment_details)
    country = normalize_fba_usa_destination_country(shipment_details)
    confirmation_id = shipment_details.get("shipmentConfirmationId") or shipment.get("shipment_confirmation_id")
    shipment_name = (
        shipment_details.get("name")
        or shipment_details.get("shipmentName")
        or shipment.get("shipment_name")
    )

    fresh_items = []
    if not is_fba_usa_amazon_status_blocked(fresh_status):
        fresh_items = fetch_fba_usa_amazon_items(plan_id, amazon_shipment_id)
        if not fresh_items:
            raise RuntimeError("Amazon returned no items for this shipment; deduction blocked.")

    return {
        "shipment_details": shipment_details,
        "fresh_status": fresh_status,
        "country": country,
        "confirmation_id": confirmation_id,
        "shipment_name": shipment_name,
        "fresh_items": fresh_items,
    }


def refresh_fba_usa_shipment_from_amazon(cur, shipment, current_amazon=None):
    current_amazon = current_amazon or fetch_fba_usa_current_amazon_shipment(shipment)
    shipment_details = current_amazon["shipment_details"]
    fresh_status = current_amazon["fresh_status"]
    country = current_amazon["country"]
    confirmation_id = current_amazon["confirmation_id"]
    shipment_name = current_amazon["shipment_name"]
    fresh_items = current_amazon["fresh_items"]

    cur.execute(
        """
        UPDATE fba_usa_shipments
        SET shipment_confirmation_id = %s,
            shipment_name = %s,
            shipment_status = %s,
            destination_country = %s,
            raw_details = %s,
            synced_at = NOW(),
            updated_at = NOW()
        WHERE id = %s
        """,
        (
            confirmation_id,
            shipment_name,
            fresh_status,
            country,
            json.dumps(shipment_details),
            shipment["id"],
        ),
    )

    if is_fba_usa_amazon_status_blocked(fresh_status):
        raise RuntimeError(f"Amazon shipment status is {fresh_status}; deduction blocked.")

    cur.execute("DELETE FROM fba_usa_shipment_items WHERE shipment_id = %s", (shipment["id"],))
    for item in fresh_items:
        quantity = int(item.get("quantity") or 0)
        if quantity <= 0:
            continue

        product = match_fba_usa_product_for_cursor(cur, item.get("asin"))
        product_id = product.get("idProductInfo") if product else None
        inventory_item_id = product.get("inventory_item_id") if product else None
        asin_us = product.get("ASIN_US") if product else None
        product_title = product.get("ProductTitle") if product else None
        inventory_multiplier = int((product or {}).get("inventory_multiplier") or 1)
        if inventory_multiplier < 1:
            inventory_multiplier = 1

        cur.execute(
            """
            INSERT INTO fba_usa_shipment_items (
                shipment_id,
                idProductInfo,
                inventory_item_id,
                asin,
                asin_us,
                sku,
                product_title,
                quantity,
                inventory_multiplier,
                created_at,
                updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW())
            """,
            (
                shipment["id"],
                product_id,
                inventory_item_id,
                item.get("asin"),
                asin_us,
                item.get("sku"),
                product_title,
                quantity,
                inventory_multiplier,
            ),
        )

    return fresh_status
