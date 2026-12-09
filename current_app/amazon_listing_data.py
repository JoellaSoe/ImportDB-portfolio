"""Legacy listing searches, availability, and local SKU updates."""

import base64
import logging
from urllib.parse import quote

from amazon_marketplaces import MARKETPLACES, REGION_BY_MARKETPLACE_ID, _mp_by_id
from amazon_web_client import amazon_api, amazon_api_na
from db import execute_query, fetch_all, fetch_one


def _api_for_marketplace(marketplace_id: str):
    mp = _mp_by_id(marketplace_id)
    if not mp:
        raise ValueError(f"Unknown marketplace_id: {marketplace_id}")

    region = (mp.get("region") or "").upper()
    if region == "NA":
        return amazon_api_na
    if region == "EU":
        return amazon_api

    raise ValueError(f"Unsupported region for marketplace {marketplace_id}: {region}")


def _amazon_safe_int(v):
    try:
        return int(v or 0)
    except Exception:
        return 0


def _token_encode(marketplace_id: str, seller_sku: str) -> str:
    raw = f"{marketplace_id}\n{seller_sku}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _token_decode(token: str):
    raw = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
    marketplace_id, seller_sku = raw.split("\n", 1)
    return marketplace_id, seller_sku


def _amazon_listing_search_row(item: dict, marketplace_id: str) -> dict | None:
    seller_sku = str(item.get("sku") or "").strip()
    if not seller_sku:
        return None

    summaries = item.get("summaries") or []
    summary = next(
        (
            value
            for value in summaries
            if value.get("marketplaceId") == marketplace_id
        ),
        summaries[0] if summaries else {},
    )
    mp = _mp_by_id(marketplace_id)
    status_values = [
        str(value).strip()
        for value in (summary.get("status") or [])
        if str(value).strip()
    ]
    listing_quantity = sum(
        max(0, _amazon_safe_int(value.get("quantity")))
        for value in (item.get("fulfillmentAvailability") or [])
        if isinstance(value, dict)
    )

    return {
        "seller_sku": seller_sku,
        "asin": str(summary.get("asin") or "").strip().upper(),
        "marketplace_id": marketplace_id,
        "marketplace": mp,
        "marketplace_label": (
            f'{mp["code"]} - {mp["country"]}' if mp else marketplace_id
        ),
        "item_name": str(summary.get("itemName") or "").strip(),
        "item_condition": str(summary.get("conditionType") or "Unknown").strip(),
        "listing_status": ", ".join(status_values) if status_values else "Not buyable/discoverable",
        "listing_quantity": listing_quantity,
        "created_date": summary.get("createdDate") or "",
        "last_updated_date": summary.get("lastUpdatedDate") or "",
    }


def _amazon_bulk_delete_find_rows(
    query_value: str,
    identifier_type: str = "ASIN",
    marketplace_ids: list[str] | None = None,
):
    q = (query_value or "").strip()
    identifier_type = (identifier_type or "ASIN").strip().upper()
    if not q:
        return [], []
    if identifier_type not in {"ASIN", "SKU"}:
        raise ValueError("Search type must be ASIN or SKU")

    if identifier_type == "ASIN":
        q = q.upper()
    marketplace_ids = marketplace_ids or [
        marketplace["id"] for marketplace in MARKETPLACES
    ]
    rows_by_key = {}
    errors = []

    for marketplace_id in marketplace_ids:
        mp = _mp_by_id(marketplace_id)
        marketplace_label = (
            f'{mp["code"]} - {mp["country"]}' if mp else marketplace_id
        )
        try:
            amazon_api = _api_for_marketplace_id(marketplace_id)
            page_token = None
            seen_tokens = set()

            while True:
                params = {
                    "marketplaceIds": marketplace_id,
                    "identifiers": q,
                    "identifiersType": identifier_type,
                    "includedData": "summaries,fulfillmentAvailability",
                    "pageSize": 20,
                }
                if page_token:
                    params["pageToken"] = page_token

                payload = amazon_api.get(
                    f"listings/2021-08-01/items/{amazon_api.seller_id}",
                    params=params,
                ) or {}
                for item in payload.get("items") or []:
                    row = _amazon_listing_search_row(item, marketplace_id)
                    if row:
                        rows_by_key[(marketplace_id, row["seller_sku"])] = row

                next_token = (payload.get("pagination") or {}).get("nextToken")
                if not next_token or next_token in seen_tokens:
                    break
                seen_tokens.add(next_token)
                page_token = next_token
        except Exception as exc:
            logging.exception(
                "Amazon listing search failed for query=%s type=%s marketplace_id=%s",
                q,
                identifier_type,
                marketplace_id,
            )
            errors.append({
                "marketplace_id": marketplace_id,
                "marketplace_label": marketplace_label,
                "message": str(exc),
            })

    rows = sorted(
        rows_by_key.values(),
        key=lambda row: (row["marketplace_label"], row["seller_sku"]),
    )
    return rows, errors


def _amazon_inventory_for_sku(marketplace_id: str, seller_sku: str, amazon_api=None):
    amazon_api = amazon_api or _api_for_marketplace_id(marketplace_id)

    data = amazon_api.get(
        "fba/inventory/v1/summaries",
        params={
            "details": "true",
            "granularityType": "Marketplace",
            "granularityId": marketplace_id,
            "marketplaceIds": marketplace_id,
            "sellerSku": seller_sku,
        }
    )

    payload = (data or {}).get("payload") or {}
    summaries = payload.get("inventorySummaries") or []

    if not summaries:
        return {
            "found_summary": False,
            "total_quantity": 0,
            "fulfillable_quantity": 0,
            "reserved_quantity": 0,
            "inbound_working_quantity": 0,
            "inbound_shipped_quantity": 0,
            "inbound_receiving_quantity": 0,
            "inbound_total_quantity": 0,
            "researching_quantity": 0,
            "unfulfillable_quantity": 0,
            "has_any_stock": False,
            "safe_to_delete": True,
            "note": "No Amazon FBA inventory summary returned; treated as zero stock",
        }

    total_quantity = 0
    fulfillable_quantity = 0
    inbound_working_quantity = 0
    inbound_shipped_quantity = 0
    inbound_receiving_quantity = 0
    reserved_quantity = 0
    researching_quantity = 0
    unfulfillable_quantity = 0

    for item in summaries:
        details = item.get("inventoryDetails") or {}
        total_quantity += _amazon_safe_int(item.get("totalQuantity"))
        fulfillable_quantity += _amazon_safe_int(details.get("fulfillableQuantity"))
        inbound_working_quantity += _amazon_safe_int(details.get("inboundWorkingQuantity"))
        inbound_shipped_quantity += _amazon_safe_int(details.get("inboundShippedQuantity"))
        inbound_receiving_quantity += _amazon_safe_int(details.get("inboundReceivingQuantity"))
        reserved_quantity += _amazon_safe_int(
            (details.get("reservedQuantity") or {}).get("totalReservedQuantity")
        )
        researching_quantity += _amazon_safe_int(
            (details.get("researchingQuantity") or {}).get("totalResearchingQuantity")
        )
        unfulfillable_quantity += _amazon_safe_int(
            (details.get("unfulfillableQuantity") or {}).get("totalUnfulfillableQuantity")
        )

    inbound_total_quantity = (
        inbound_working_quantity
        + inbound_shipped_quantity
        + inbound_receiving_quantity
    )

    has_any_stock = any([
        total_quantity > 0,
        fulfillable_quantity > 0,
        reserved_quantity > 0,
        inbound_working_quantity > 0,
        inbound_shipped_quantity > 0,
        inbound_receiving_quantity > 0,
        researching_quantity > 0,
        unfulfillable_quantity > 0,
    ])

    return {
        "found_summary": True,
        "asin_from_amazon": next(
            (item.get("asin") for item in summaries if item.get("asin")),
            None,
        ),
        "fnsku": next(
            (item.get("fnSku") for item in summaries if item.get("fnSku")),
            None,
        ),
        "total_quantity": total_quantity,
        "fulfillable_quantity": fulfillable_quantity,
        "reserved_quantity": reserved_quantity,
        "inbound_working_quantity": inbound_working_quantity,
        "inbound_shipped_quantity": inbound_shipped_quantity,
        "inbound_receiving_quantity": inbound_receiving_quantity,
        "inbound_total_quantity": inbound_total_quantity,
        "researching_quantity": researching_quantity,
        "unfulfillable_quantity": unfulfillable_quantity,
        "has_any_stock": has_any_stock,
        "safe_to_delete": not has_any_stock,
        "note": "" if not has_any_stock else "Amazon stock exists; deletion blocked",
    }


def _apply_listing_availability(row: dict, inventory: dict) -> dict:
    inventory = dict(inventory)
    listing_quantity = max(0, _amazon_safe_int(row.get("listing_quantity")))
    inventory["listing_quantity"] = listing_quantity
    if listing_quantity > 0:
        inventory["has_any_stock"] = True
        inventory["safe_to_delete"] = False
        availability_note = (
            f"Amazon listing availability is {listing_quantity}; deletion blocked"
        )
        inventory["note"] = "; ".join(
            value for value in (inventory.get("note"), availability_note) if value
        )
    return inventory


def _delete_listing_item(marketplace_id: str, seller_sku: str, amazon_api=None):
    amazon_api = amazon_api or _api_for_marketplace_id(marketplace_id)
    encoded_sku = quote(seller_sku, safe="")

    return amazon_api.delete(
        f"listings/2021-08-01/items/{amazon_api.seller_id}/{encoded_sku}",
        params={"marketplaceIds": [marketplace_id]},
    )


def _mark_local_listing_inactive(marketplace_id: str, seller_sku: str) -> tuple[bool, bool]:
    local_row = fetch_one(
        """
        SELECT sku_id
        FROM skus
        WHERE marketplace_id = %s
          AND seller_sku = %s
        LIMIT 1
        """,
        (marketplace_id, seller_sku),
    )
    if not local_row:
        return True, False

    updated = execute_query(
        """
        UPDATE skus
        SET is_active = 0,
            updated_at = CURRENT_TIMESTAMP
        WHERE marketplace_id = %s
          AND seller_sku = %s
        """,
        (marketplace_id, seller_sku),
    )
    return bool(updated), True


def _sync_local_amazon_listing_rows(rows: list[dict]) -> list[dict]:
    errors = []
    for row in rows:
        marketplace_id = str(row.get("marketplace_id") or "").strip()
        seller_sku = str(row.get("seller_sku") or "").strip()
        asin = str(row.get("asin") or "").strip().upper()
        item_condition = str(row.get("item_condition") or "Unknown").strip()
        marketplace_label = row.get("marketplace_label") or marketplace_id
        if not marketplace_id or not seller_sku or not asin:
            errors.append({
                "marketplace_id": marketplace_id,
                "marketplace_label": marketplace_label,
                "message": (
                    f"Amazon result for SKU {seller_sku or '(missing)'} could not be "
                    "synced locally because its identity was incomplete"
                ),
            })
            continue

        synced = execute_query(
            """
            INSERT INTO skus (
                seller_sku,
                asin,
                marketplace_id,
                item_condition,
                is_active,
                report_updated_at
            )
            VALUES (%s, %s, %s, %s, 1, CURRENT_TIMESTAMP)
            ON DUPLICATE KEY UPDATE
                asin = VALUES(asin),
                item_condition = VALUES(item_condition),
                is_active = 1,
                report_updated_at = CURRENT_TIMESTAMP
            """,
            (seller_sku, asin, marketplace_id, item_condition),
        )
        if not synced:
            errors.append({
                "marketplace_id": marketplace_id,
                "marketplace_label": marketplace_label,
                "message": f"Amazon result for SKU {seller_sku} could not be synced locally",
            })
    return errors


def _api_for_marketplace_id(marketplace_id: str):
    region = REGION_BY_MARKETPLACE_ID.get(marketplace_id, "EU")
    return amazon_api_na if region == "NA" else amazon_api


def _internal_inventory_for_listing_search(
    query_value: str,
    identifier_type: str,
    amazon_rows=None,
):
    candidate_asins = {
        str(row.get("asin") or "").strip().upper()
        for row in (amazon_rows or [])
        if str(row.get("asin") or "").strip()
    }
    query_value = (query_value or "").strip()
    identifier_type = (identifier_type or "ASIN").strip().upper()

    if identifier_type == "ASIN" and query_value:
        candidate_asins.add(query_value.upper())
    elif identifier_type == "SKU" and query_value:
        sku_rows = fetch_all(
            """
            SELECT DISTINCT asin
            FROM skus
            WHERE seller_sku = %s
              AND asin IS NOT NULL
              AND TRIM(asin) <> ''
            """,
            (query_value,),
        )
        candidate_asins.update(
            str(row.get("asin") or "").strip().upper()
            for row in sku_rows
            if str(row.get("asin") or "").strip()
        )

    candidate_asins.discard("")
    if not candidate_asins:
        return []

    sorted_asins = sorted(candidate_asins)
    placeholders = ", ".join(["%s"] * len(sorted_asins))
    products = fetch_all(
        f"""
        SELECT
            p.idProductInfo,
            p.ASIN,
            p.ASIN_US,
            p.ProductTitle,
            p.inventory_item_id,
            GREATEST(COALESCE(p.inventory_multiplier, 1), 1) AS inventory_multiplier,
            COALESCE(i.Importtoys, 0) AS Importtoys,
            COALESCE(pi.GlobalUSA, 0) AS GlobalUSA,
            COALESCE(pi.Amazon, 0) AS Amazon,
            COALESCE(pi.Zapfilment, 0) AS Zapfilment,
            COALESCE(pi.outbound, 0) AS outbound,
            COALESCE(pi.printed_usa, 0) AS printed_usa,
            (
                SELECT COUNT(DISTINCT si.StellingId)
                FROM stellinginhoud si
                WHERE si.idProductInfo = p.idProductInfo
            ) AS stelling_count
        FROM active_products p
        LEFT JOIN Inventory i
            ON i.inventory_item_id = p.inventory_item_id
        LEFT JOIN ProductInventory pi
            ON pi.idProductInfo = p.idProductInfo
        WHERE UPPER(TRIM(COALESCE(p.ASIN, ''))) IN ({placeholders})
           OR UPPER(TRIM(COALESCE(p.ASIN_US, ''))) IN ({placeholders})
        ORDER BY p.ProductTitle, p.idProductInfo
        """,
        tuple(sorted_asins + sorted_asins),
    )

    for product in products:
        try:
            multiplier = max(1, int(product.get("inventory_multiplier") or 1))
        except (TypeError, ValueError):
            multiplier = 1
        product["inventory_multiplier"] = multiplier
        product["stelling_count"] = int(product.get("stelling_count") or 0)
        try:
            quantity = int(product.get("Importtoys") or 0)
        except (TypeError, ValueError):
            quantity = 0
        product["Importtoys"] = quantity // multiplier

    return products
