"""Read and update the database cache of Amazon shipments."""

import json
import logging

from db import execute_query, fetch_all, fetch_one


def shipment_exists(shipment_id):
    query = "SELECT 1 FROM amazon_shipments WHERE shipment_id = %s LIMIT 1"
    result = fetch_one(query, (shipment_id,))
    return result is not None


def get_shipments_from_db(shipment_id=None):
    if shipment_id:
        query = "SELECT * FROM amazon_shipments WHERE shipment_id = %s ORDER BY created_at DESC"
        result = fetch_one(query, (shipment_id,))
        results = [result] if result else []
    else:
        query = "SELECT * FROM amazon_shipments ORDER BY created_at DESC"
        results = fetch_all(query)

    for shipment in results:
        shipment['boxes'] = json.loads(shipment['boxes']) if shipment.get('boxes') else []
        shipment['item'] = json.loads(shipment['item']) if shipment.get('item') else {}

    return results


def update_shipment_status(shipment_id, new_status):
    """
    Update the shipment status in the local amazon_shipments table.
    This update is conditional—only if the current status is WORKING.
    """
    query = """
        UPDATE amazon_shipments
        SET shipment_status = %s
        WHERE shipment_id = %s AND shipment_status = 'WORKING'
    """
    if execute_query(query, (new_status, shipment_id)):
        logging.info(f"Local shipment {shipment_id} status updated to {new_status}.")
    else:
        logging.error(f"Error updating shipment status for {shipment_id}.")


def update_fba_shipment_cache_from_amazon(shipment_id, current_amazon):
    execute_query(
        """
        UPDATE amazon_shipments
        SET shipment_name = %s,
            shipment_confirmation_id = %s,
            shipment_status = %s,
            boxes = %s,
            item = %s,
            shipment_details = %s
        WHERE shipment_id = %s
        """,
        (
            current_amazon["shipment_name"],
            current_amazon["shipment_confirmation_id"],
            current_amazon["fresh_status"],
            json.dumps(current_amazon["boxes"]),
            json.dumps(current_amazon["item"]),
            json.dumps(current_amazon["shipment_details"]),
            shipment_id,
        ),
    )


def update_product_info_field(asin, field, value):
    field_map = {
        "hs_code": "HSCode",
        "country": "Country",
        "customs_content": "CustomsContent"
    }
    if field not in field_map:
        logging.info("No DB mapping for field '%s'; skipping update.", field)
        return
    column = field_map[field]
    sql = f"UPDATE ProductInfo SET {column} = %s WHERE ASIN = %s"
    if execute_query(sql, (value, asin)):
        logging.info("Updated ProductInfo for ASIN %s: set %s = %s", asin, column, value)
    else:
        logging.error("Error updating ProductInfo for ASIN %s.", asin)


def persist_tracking_items(box_confirmation_id, labels_info):
    """
    Upsert tracking for the given box_confirmation_id + list of {"boxId","trackingId"}.
    For any existing row whose tracking changes, write a copy to shipment_boxes_history first.
    Expects shipment_boxes_history to exist.
    """
    for item in labels_info:
        box_id = item["boxId"]
        tracking_id = item["trackingId"]

        # Read current row
        row = fetch_one(
            "SELECT * FROM shipment_boxes WHERE shipment_confirmation_id=%s AND boxId=%s",
            (box_confirmation_id, box_id)
        )

        if row:
            # If tracking changed, write history then update
            if row.get("trackingId") != tracking_id:
                execute_query(
                    """INSERT INTO shipment_boxes_history
                       (shipment_confirmation_id, boxId, trackingId, mrn, done, requested, replaced, replaced_at)
                       VALUES (%s,%s,%s,%s,%s,%s,1,NOW())""",
                    (row["shipment_confirmation_id"], row["boxId"], row["trackingId"],
                     row.get("mrn"), row.get("done", 0), row.get("requested", 0))
                )
                execute_query(
                    """UPDATE shipment_boxes
                       SET trackingId=%s, replaced=0
                       WHERE id=%s""",
                    (tracking_id, row["id"])
                )
            # else: no change → do nothing
        else:
            # First insert
            execute_query(
                """INSERT INTO shipment_boxes
                   (shipment_confirmation_id, boxId, trackingId, done, requested, replaced)
                   VALUES (%s,%s,%s,1,1,0)""",
                (box_confirmation_id, box_id, tracking_id)
            )


def update_cancelled(plan_id):
    query = """
        UPDATE amazon_shipments SET printed = 1, shipment_status = 'CANCELLED' WHERE plan_id = %s
    """
    resp = execute_query(query, (plan_id,))
    logging.debug(f"Cancel query response: {resp}")


def update_printed_status(shipment_id):
    query = "UPDATE amazon_shipments SET printed = 1 WHERE shipment_id = %s"
    if execute_query(query, (shipment_id,)):
        logging.info(f"Printed status updated for shipment {shipment_id}.")
    else:
        logging.error(f"Error updating printed status for shipment {shipment_id}.")


def get_fba_carrier_filter_clause(carrier_filter):
    carrier = (carrier_filter or '').strip().lower()
    if carrier == "dpd":
        return """
            WHERE UPPER(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(shipment_details, '$.destination.address.countryCode')), '')) IN ('GB', 'UK')
        """
    if carrier == "ups":
        return """
            WHERE UPPER(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(shipment_details, '$.destination.address.countryCode')), '')) NOT IN ('GB', 'UK')
        """
    return ""


def get_shipments_from_db_paginated(limit, offset, carrier_filter=""):
    carrier_clause = get_fba_carrier_filter_clause(carrier_filter)
    query = f"""
        SELECT
            id,
            plan_id,
            shipment_id,
            shipment_name,
            shipment_confirmation_id,
            trackingNumbers,
            shipment_status,
            boxes,
            item,
            shipment_details,
            printed,
            subtracted,
            created_at
        FROM amazon_shipments
        -- Note: dpd_request and dpd_labels are intentionally omitted here
        {carrier_clause}
        ORDER BY printed ASC, created_at DESC
        LIMIT %s OFFSET %s
    """
    results = fetch_all(query, (limit, offset))
    for shipment in results:
        shipment['boxes'] = json.loads(shipment['boxes']) if shipment.get('boxes') else []
        shipment['item'] = json.loads(shipment['item']) if shipment.get('item') else {}
    return results


def get_shipments_count(carrier_filter=""):
    carrier_clause = get_fba_carrier_filter_clause(carrier_filter)
    query = f"SELECT COUNT(*) as count FROM amazon_shipments {carrier_clause}"
    result = fetch_one(query)
    return result['count'] if result else 0
