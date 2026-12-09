#!/usr/bin/env python3
import json
import logging
import os
from collections import defaultdict
from logging.handlers import RotatingFileHandler
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
REPO_ROOT = BASE_DIR.parent
load_dotenv(REPO_ROOT / ".env")
load_dotenv(BASE_DIR / ".env")

from amazon_api import AmazonAPI
from db import execute_insert, execute_query, fetch_one


LOG_PATH = os.environ.get(
    "FETCH_USA_SHIPMENTS_LOG",
    str(BASE_DIR / "fetch_usa_shipments.log"),
)
os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)

logger = logging.getLogger("fetch_usa_shipments")
logger.setLevel(logging.INFO)
if not logger.handlers:
    handler = RotatingFileHandler(LOG_PATH, maxBytes=10_000_000, backupCount=5, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
    logger.addHandler(handler)
logger.propagate = False

amazon_api_na = AmazonAPI(region="na")


def normalize_country(shipment_details):
    destination = shipment_details.get("destination") or {}
    address = destination.get("address") or {}
    return (address.get("countryCode") or "").strip().upper()


def match_product(asin):
    asin = (asin or "").strip()
    if not asin:
        return None

    return fetch_one(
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


def fetch_shipment_boxes(plan_id, shipment_id):
    try:
        response = amazon_api_na.get(
            f"inbound/fba/2024-03-20/inboundPlans/{plan_id}/shipments/{shipment_id}/boxes"
        )
        return response.get("boxes", []) or []
    except Exception:
        logger.exception("Could not fetch boxes for US shipment %s", shipment_id)
        return []


def fetch_shipment_items_fallback(plan_id, shipment_id):
    try:
        response = amazon_api_na.get(
            f"inbound/fba/2024-03-20/inboundPlans/{plan_id}/shipments/{shipment_id}/items"
        )
    except Exception:
        logger.exception("Could not fetch item fallback for US shipment %s", shipment_id)
        return []

    items = response.get("items") or response.get("shipmentItems") or []
    normalized = []
    for item in items:
        normalized.append(
            {
                "asin": item.get("asin") or item.get("ASIN") or "",
                "sku": item.get("msku") or item.get("sellerSku") or item.get("sku") or "",
                "quantity": int(item.get("quantity") or item.get("quantityShipped") or 0),
            }
        )
    return normalized


def aggregate_items(plan_id, shipment_id):
    totals = defaultdict(int)
    boxes = fetch_shipment_boxes(plan_id, shipment_id)

    for box in boxes:
        box_count = int(box.get("count") or 1)
        for item in box.get("items", []) or []:
            asin = (item.get("asin") or "").strip()
            sku = (item.get("msku") or item.get("sku") or "").strip()
            quantity = int(item.get("quantity") or 0)
            if asin or sku:
                totals[(asin, sku)] += quantity * box_count

    if not totals:
        for item in fetch_shipment_items_fallback(plan_id, shipment_id):
            asin = (item.get("asin") or "").strip()
            sku = (item.get("sku") or "").strip()
            quantity = int(item.get("quantity") or 0)
            if asin or sku:
                totals[(asin, sku)] += quantity

    return [
        {"asin": asin, "sku": sku, "quantity": quantity}
        for (asin, sku), quantity in sorted(totals.items(), key=lambda pair: pair[0])
    ]


def upsert_usa_shipment(plan_id, shipment_id, shipment_details, items):
    country = normalize_country(shipment_details)
    confirmation_id = shipment_details.get("shipmentConfirmationId") or ""
    shipment_name = shipment_details.get("name") or shipment_details.get("shipmentName") or ""
    shipment_status = shipment_details.get("status") or shipment_details.get("shipmentStatus") or ""

    internal_id = execute_insert(
        """
        INSERT INTO fba_usa_shipments (
            plan_id,
            amazon_shipment_id,
            shipment_confirmation_id,
            shipment_name,
            shipment_status,
            destination_country,
            status,
            raw_details,
            synced_at,
            created_at,
            updated_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, 'draft', %s, NOW(), NOW(), NOW())
        ON DUPLICATE KEY UPDATE
            id = LAST_INSERT_ID(id),
            plan_id = VALUES(plan_id),
            shipment_confirmation_id = VALUES(shipment_confirmation_id),
            shipment_name = VALUES(shipment_name),
            shipment_status = VALUES(shipment_status),
            destination_country = VALUES(destination_country),
            raw_details = VALUES(raw_details),
            synced_at = NOW(),
            updated_at = NOW()
        """,
        (
            plan_id,
            shipment_id,
            confirmation_id,
            shipment_name,
            shipment_status,
            country,
            json.dumps(shipment_details),
        ),
    )

    if not internal_id:
        logger.error("Could not upsert US shipment %s", shipment_id)
        return

    row = fetch_one("SELECT status FROM fba_usa_shipments WHERE id = %s", (internal_id,))
    if row and row.get("status") == "deducted":
        logger.info("US shipment %s already deducted; leaving item rows untouched.", shipment_id)
        return

    execute_query("DELETE FROM fba_usa_shipment_items WHERE shipment_id = %s", (internal_id,))

    for item in items:
        asin = item["asin"]
        sku = item["sku"]
        quantity = int(item["quantity"] or 0)
        if quantity <= 0:
            continue

        product = match_product(asin)
        inventory_multiplier = 1
        product_id = None
        inventory_item_id = None
        asin_us = None
        product_title = None

        if product:
            product_id = product.get("idProductInfo")
            inventory_item_id = product.get("inventory_item_id")
            asin_us = product.get("ASIN_US")
            product_title = product.get("ProductTitle")
            inventory_multiplier = int(product.get("inventory_multiplier") or 1)
            if inventory_multiplier < 1:
                inventory_multiplier = 1

        ok = execute_query(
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
                internal_id,
                product_id,
                inventory_item_id,
                asin,
                asin_us,
                sku,
                product_title,
                quantity,
                inventory_multiplier,
            ),
        )
        if not ok:
            logger.error("Could not insert item asin=%s sku=%s for US shipment %s", asin, sku, shipment_id)

    logger.info("Upserted US shipment %s with %s item rows.", shipment_id, len(items))


def check_and_insert_new_usa_shipments():
    logger.info("Checking for US FBA shipments...")
    params = {"pageSize": 30}
    plans = amazon_api_na.get("inbound/fba/2024-03-20/inboundPlans", params=params)

    for plan in plans.get("inboundPlans", []) or []:
        plan_id = plan.get("inboundPlanId")
        if not plan_id:
            continue

        details = amazon_api_na.get(f"inbound/fba/2024-03-20/inboundPlans/{plan_id}")
        for shipment in details.get("shipments", []) or []:
            shipment_id = shipment.get("shipmentId")
            if not shipment_id:
                continue

            shipment_details = amazon_api_na.get(
                f"inbound/fba/2024-03-20/inboundPlans/{plan_id}/shipments/{shipment_id}"
            )
            if normalize_country(shipment_details) != "US":
                continue

            items = aggregate_items(plan_id, shipment_id)
            upsert_usa_shipment(plan_id, shipment_id, shipment_details, items)

    logger.info("Finished processing US FBA shipments.")


if __name__ == "__main__":
    from app import app

    with app.app_context():
        check_and_insert_new_usa_shipments()
