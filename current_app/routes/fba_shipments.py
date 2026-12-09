"""Inbound shipments, stock deductions, tracking, and shipment PDFs."""

import base64
from datetime import date, datetime
import json
import logging
import os
import platform

from flask import (
    Response, abort, current_app, flash, jsonify, redirect, render_template,
    render_template_string, request, session, url_for,
)
from flask_login import current_user, login_required
import pdfkit

from amazon_shipment_store import (
    get_shipments_count, get_shipments_from_db, get_shipments_from_db_paginated,
    persist_tracking_items, update_cancelled, update_fba_shipment_cache_from_amazon,
)
from amazon_web_client import amazon_api
from db import execute_query, fetch_all, fetch_one
from forms import COUNTRY_CHOICES
from fulfillment_labels import generate_barcode_base64, generate_product_labels_pdf, render_product_labels_pdf
from inventory_audit import log_audit
from product_inventory import update_all_inventories
from product_locations import load_location_groups, packing_location_lines
import shipment_catalog
from shipment_catalog import load_product_info, load_stelling_cache
from shipment_fulfillment import (
    build_tracking_items, fetch_amazon_labels, fetch_current_fba_amazon_shipment,
    finalize_shipment, is_fba_amazon_status_blocked, merge_alternate, merge_dpd_labels,
    merge_multiple_pdfs, process_dpd_shipment, update_amazon_tracking_wrapper,
)


PACKING_SLIP_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>Packing Slip</title>
    <style>
        body { font-family: sans-serif; margin: 20px; }
        .carrier-label {
            position: absolute;
            top: 20px;
            right: 20px;
            font-weight: bold;
            font-size: 32px;
        }
        h1 { text-align: center; }
        table { width: 100%; border-collapse: collapse; margin-top: 20px; }
        th, td { border: 1px solid #ddd; padding: 8px; text-align: left; }
        th { background-color: #f2f2f2; }
        img { max-width: 80px; }
        th:last-child { width: 25%; }
        .location-line + .location-line { margin-top: 4px; }
    </style>
</head>
<body>
    <div class="carrier-label">{{ carrier_label }}</div>
    <h1>Packing Slip</h1>
    <p><strong>FBA Shipment ID:</strong> {{ shipment['shipment_confirmation_id'] }}</p>
    <table>
        <thead>
            <tr>
                <th>Hoeveelheid per doos</th>
                <th>Aantal dozen</th>
                <th>Total Quantity</th>
                <th>SKU/
                FNSKU/
                ASIN</th>
                <th>Prep</th>
                <th>Product Titel</th>
                <th>Doos soort</th>
                <th>Afbeelding</th>
                <th>Stelling Info</th>
            </tr>
        </thead>
        <tbody>
            {% for item in items %}
            <tr>
                <td>{{ item.quantity_per_box }}</td>
                <td>{{ item.quantity_of_boxes }}</td>
                <td>{{ item.total_quantity }}</td>
                <td>{{ item.sku }},
                {{ item.fnsku }},
                {{ item.asin }},
                {{ item.barcode }},
                {{ item.modelnumber }}</td>
                <td>{{ item.prepDetails }}<br><br>{{ item.fba_notes }}</td>
                <td>{{ item.product_title }}</td>
                <td>{{ item.carton }}</td>
                <td>
                    {% if item.image %}
                        <img src="{{ item.image }}" alt="{{ item.asin }}">
                    {% else %}
                        No image
                    {% endif %}
                </td>
                <td style="font-size: 16px;">
                    {% for line in item.location_lines %}
                    <div class="location-line">{% if line.label %}<strong>{{ line.label }}:</strong> {% endif %}{{ line.text }}</div>
                    {% endfor %}
                </td>
            </tr>
            {% endfor %}
        </tbody>
    </table>
    <script>
        // Automatically trigger the print dialog when the PDF is opened in a browser.
        window.onload = function() {
            window.print();
        }
    </script>
</body>
</html>
"""


@login_required
def decrease_shipment_inventory(shipment_id):
    logging.debug(f"Processing decrease_shipment_inventory for shipment_id={shipment_id}")

    # Get the shipment record from your database
    shipments = get_shipments_from_db(shipment_id)
    if not shipments:
        flash("Shipment not found.", "error")
        return redirect(request.referrer or url_for('list_shipments_with_boxes'))

    shipment = shipments[0]
    if shipment.get("subtracted") == 1:
        flash("This shipment has already been af geboekt.", "warning")
        return redirect(request.referrer or url_for('list_shipments_with_boxes'))

    try:
        current_amazon = fetch_current_fba_amazon_shipment(shipment)
        update_fba_shipment_cache_from_amazon(shipment_id, current_amazon)
    except Exception as e:
        logging.exception("Could not verify FBA shipment %s with Amazon before afboeken", shipment_id)
        flash(f"Cannot afboeken before verifying current Amazon status and box quantities: {e}", "error")
        return redirect(request.referrer or url_for('list_shipments_with_boxes'))

    if is_fba_amazon_status_blocked(current_amazon["fresh_status"]):
        flash("Amazon currently shows this FBA shipment as CANCELLED. Afboeken is blocked.", "error")
        return redirect(request.referrer or url_for('list_shipments_with_boxes'))

    shipment["shipment_status"] = current_amazon["fresh_status"]
    shipment["shipment_name"] = current_amazon["shipment_name"]
    shipment["shipment_confirmation_id"] = current_amazon["shipment_confirmation_id"]
    shipment["boxes"] = current_amazon["boxes"]
    shipment["item"] = current_amazon["item"]

    # Ensure product info and stelling cache are loaded so that get_product_title() and shipment_catalog.product_info_cache are available.
    load_product_info()

    audit_entries = []
    error_occurred = False

    # Iterate through each box in the shipment
    for box in shipment.get('boxes', []):
        box_count = box.get('count', 1)
        # For each item in the box
        for item in box.get('items', []):
            asin = item.get('asin')
            if not asin:
                logging.warning("Item without ASIN encountered; skipping.")
                continue

            # Calculate total quantity to subtract for this product from Importtoys.
            quantity_per_box = item.get('quantity', 0)

            prod_info = shipment_catalog.product_info_cache.get(asin)
            if not prod_info or not prod_info.get('inventory_item_id'):
                logging.error(f"Product info missing for ASIN {asin}; cannot update inventory.")
                flash(f"Missing inventory reference for product {asin}.", "error")
                error_occurred = True
                continue

            inventory_item_id = prod_info['inventory_item_id']

            inventory_multiplier = int(prod_info.get("inventory_multiplier") or 1)
            if inventory_multiplier < 1:
                inventory_multiplier = 1

            total_quantity_sets = quantity_per_box * box_count
            total_quantity = total_quantity_sets * inventory_multiplier

            # Fetch the current Importtoys count for the inventory item.
            current_record = fetch_one(
                "SELECT Importtoys FROM Inventory WHERE inventory_item_id = %s",
                (inventory_item_id,)
            )
            if not current_record:
                logging.error(f"Inventory record not found for inventory_item_id {inventory_item_id}.")
                flash(f"Inventory record not found for product {asin}.", "error")
                error_occurred = True
                continue

            current_value = current_record.get('Importtoys', 0)
            new_value = current_value - total_quantity

            # Instead of erroring, set the inventory to 0 if the new_value is negative.
            if new_value < 0:
                new_value = 0

            # Prepare data for updating only the 'Importtoys' column.
            update_data = {'Importtoys': new_value}
            old_data = {'Importtoys': current_value}

            success, message = update_all_inventories(inventory_item_id, update_data)
            if success:
                # Fetch updated value for audit current_app.logger.
                updated_record = fetch_one(
                    "SELECT Importtoys FROM Inventory WHERE inventory_item_id = %s",
                    (inventory_item_id,)
                )
                new_data = {'Importtoys': updated_record.get('Importtoys')}
                log_audit(
                    table='Inventory',
                    action='UPDATE',
                    inventory_item_id=inventory_item_id,
                    old_data=old_data,
                    new_data=new_data
                )
                audit_entries.append(
                    f"Product {asin}: {current_value} -> {new_value} "
                    f"(deducted {total_quantity_sets} x {inventory_multiplier} = {total_quantity})"
                )
                logging.info(f"Inventory updated for product {asin} (inventory_item_id={inventory_item_id}).")
            else:
                flash(f"Error updating inventory for product {asin}: {message}", "error")
                error_occurred = True

    # After processing all boxes, update subtracted status if inventory updates occurred without errors.
    if audit_entries and not error_occurred:
        flash("Inventory updated for shipment. " + "; ".join(audit_entries), "success")
        update_subtracted = "UPDATE amazon_shipments SET subtracted = 1 WHERE shipment_id = %s"
        execute_query(update_subtracted, (shipment.get("shipment_id"),))
    elif not audit_entries:
        flash("No inventory items were updated.", "error")

    return redirect(request.referrer or url_for('list_shipments_with_boxes'))


@login_required
def ajax_search_shipments():
    search_term = request.args.get('shipmentConfirmationId', '').strip().lower()
    carrier_filter = request.args.get('carrier', '').strip().lower()
    logging.debug(f"Searching shipments with term: {search_term}")
    limit = 20
    params = []

    carrier_clause = ""
    if carrier_filter == "dpd":
        carrier_clause = """
            AND UPPER(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(a.shipment_details, '$.destination.address.countryCode')), '')) IN ('GB', 'UK')
        """
    elif carrier_filter == "ups":
        carrier_clause = """
            AND UPPER(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(a.shipment_details, '$.destination.address.countryCode')), '')) NOT IN ('GB', 'UK')
        """

    query = f"""
        SELECT DISTINCT a.shipment_id, a.shipment_name, a.shipment_confirmation_id,
                        a.shipment_status, a.printed, a.created_at
        FROM amazon_shipments a
        LEFT JOIN shipment_items si ON a.shipment_confirmation_id = si.shipment_confirmation_id
        LEFT JOIN shipment_boxes sb ON a.shipment_confirmation_id = sb.shipment_confirmation_id
        LEFT JOIN ProductInfo p ON si.ASIN = p.ASIN
        WHERE (
            LOWER(a.shipment_confirmation_id) LIKE %s
            OR LOWER(si.ASIN) LIKE %s
            OR LOWER(si.MSKU) LIKE %s
            OR LOWER(si.FNSKU) LIKE %s
            OR LOWER(sb.trackingId) LIKE %s
            OR LOWER(p.ProductTitle) LIKE %s
            OR LOWER(p.Modelnumber) LIKE %s
        )
        {carrier_clause}
        ORDER BY a.printed ASC, a.created_at DESC
        LIMIT %s
    """
    like = f"%{search_term}%"
    params.extend([like, like, like, like, like, like, like, limit])
    shipments = fetch_all(query, tuple(params))

    return render_template("partials/shipments_list.html", shipments=shipments)


@login_required
def auto_print_labels(shipment_id):
    # Pre-load necessary info.
    load_product_info()
    load_stelling_cache()


    shipment_list = get_shipments_from_db(shipment_id)
    if not shipment_list:
        logging.error("Shipment not found")
        return jsonify({"error": "Shipment not found"}), 404

    shipment = shipment_list[0]
    box_confirmation_id = shipment.get("shipment_confirmation_id")
    total_box_count = sum(box.get("count", 0) for box in shipment.get("boxes", []))
    logging.info(
        f"Shipment confirmation ID: {box_confirmation_id}, Total box count: {total_box_count}"
    )

    # --- Determine destination country ---
    dest_country = "NON-UK"
    if "item" in shipment:
        destination = shipment["item"].get("destination", {})
        address = destination.get("address", {})
        dest_country = address.get("countryCode", "").upper() or dest_country

    # --- Fetch Amazon labels ---
    amazon_pdf_bytes = fetch_amazon_labels(box_confirmation_id, total_box_count, dest_country)
    if isinstance(amazon_pdf_bytes, Response):
        return amazon_pdf_bytes

    # --- Non-UK Shipments: return Amazon labels only ---
    if dest_country != "GB":
        finalize_shipment(shipment)
        return Response(amazon_pdf_bytes, mimetype="application/pdf",
                        headers={"Content-Disposition": "inline; filename=amazon_labels.pdf"})

    # --- UK Shipments: process DPD labels ---
    dpd_pdf_bytes = None

    # 1. Try to use stored DPD labels, if available.
    if shipment.get("dpd_labels"):
        try:
            stored_labels = json.loads(shipment["dpd_labels"])
            if stored_labels:
                logging.info("Using stored DPD labels from the database.")
                dpd_pdf_bytes = merge_multiple_pdfs([
                    base64.b64decode(label["pdf_base64"]) for label in stored_labels
                ])
                tracking_items = build_tracking_items(stored_labels, box_confirmation_id)
                update_amazon_tracking_wrapper(amazon_api, shipment, tracking_items, box_confirmation_id)
        except Exception as e:
            logging.error("Error reading stored DPD labels: %s", e)
            flash("Error reading stored DPD labels; generating new ones.", "warning")

    # 2. If not available, generate new DPD labels.
    if not dpd_pdf_bytes:
        dpd_result = process_dpd_shipment(shipment_id)
        if dpd_result.get("status") == "needs_input":
            return render_template(
                "dpd_missing_fields.html",
                shipment_id=shipment_id,
                missing_fields=dpd_result.get("missing_fields", []),
                form_action_url=url_for("auto_print_labels", shipment_id=shipment_id),
                country_choices=COUNTRY_CHOICES,
                extra_hidden={"auto_print": "1"}  # satisfies your guard
            )
        if dpd_result.get("status") == "success" and dpd_result.get("labels"):
            dpd_labels = dpd_result["labels"]
            tracking_items = []
            for index, label in enumerate(dpd_labels):
                box_id = f"{box_confirmation_id}U{index+1:06d}"
                tracking_id = label.get("parcelLabelNumber")
                tracking_items.append({
                    "boxId": box_id,
                    "trackingId": tracking_id
                })

                # Save tracking number to shipment_boxes table
                sql = """
                    INSERT INTO shipment_boxes (shipment_confirmation_id, boxId, trackingId)
                    VALUES (%s, %s, %s)
                    ON DUPLICATE KEY UPDATE trackingId = VALUES(trackingId)
                """
                execute_query(sql, (box_confirmation_id, box_id, tracking_id))

            update_amazon_tracking_wrapper(amazon_api, shipment, tracking_items, box_confirmation_id)
            dpd_pdf_bytes = merge_dpd_labels(dpd_labels)
        else:
            logging.error("DPD process failed: %s", dpd_result.get("message"))
            return jsonify({"error": "Failed to generate DPD labels"}), 500

    # --- Merge and finalize ---
    merged_pdf = merge_alternate(amazon_pdf_bytes, dpd_pdf_bytes)
    finalize_shipment(shipment)
    return Response(merged_pdf, mimetype="application/pdf",
                    headers={"Content-Disposition": "inline; filename=merged_labels.pdf"})


@login_required
def mark_amazon_tracking_checked(shipment_id):
    checked_by = getattr(current_user, "username", None)
    ok = execute_query(
        """
        UPDATE amazon_shipments
        SET tracking_checked_at = NOW(),
            tracking_checked_by = %s
        WHERE shipment_id = %s
        """,
        (checked_by, shipment_id)
    )
    if not ok:
        return jsonify({"success": False, "error": "Could not update shipment"}), 500

    row = fetch_one(
        """
        SELECT tracking_checked_at, tracking_checked_by
        FROM amazon_shipments
        WHERE shipment_id = %s
        """,
        (shipment_id,)
    )
    return jsonify({
        "success": True,
        "checked_at": str(row.get("tracking_checked_at")) if row else "",
        "checked_by": row.get("tracking_checked_by") if row else checked_by
    })


@login_required
def reprint_dpd_label(shipment_id, box_id):
    rows = get_shipments_from_db(shipment_id)
    if not rows:
        return jsonify({"error": "Shipment not found"}), 404
    shipment = rows[0]
    box_confirmation_id = shipment.get("shipment_confirmation_id")

    try:
        idx = int(box_id.split("U")[-1])  # 1-based
    except Exception:
        return jsonify({"error": "Invalid box_id"}), 400

    dpd_result = process_dpd_shipment(
        shipment_id,
        target_box_index=idx  # <-- NEW
    )

    if dpd_result.get("status") == "needs_input":
        return render_template(
            "dpd_missing_fields.html",
            shipment_id=shipment_id,
            missing_fields=dpd_result.get("missing_fields", []),
            form_action_url=url_for("reprint_dpd_label", shipment_id=shipment_id, box_id=box_id),
            country_choices=COUNTRY_CHOICES,
            extra_hidden={}
        )

    if not (dpd_result.get("status") == "success" and dpd_result.get("labels")):
        logging.error("DPD reprint failed: %s", dpd_result.get("message"))
        return jsonify({"error": "Failed to generate DPD label"}), 500

    label = dpd_result["labels"][0]  # single
    b64 = label.get("pdf_base64")
    if not b64:
        pdf_fn = label.get("pdf_filename")
        if not pdf_fn or not os.path.exists(pdf_fn):
            return jsonify({"error": "No PDF for selected label"}), 500
        with open(pdf_fn, "rb") as f:
            pdf_bytes = f.read()
    else:
        pdf_bytes = base64.b64decode(b64)

    # Update ONLY this box’s tracking locally (optional, but typical)
    tracking_id = label.get("parcelLabelNumber")
    if tracking_id:
        tracking_items = [{"boxId": box_id, "trackingId": tracking_id}]
        persist_tracking_items(box_confirmation_id, tracking_items)

    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f"inline; filename={box_id}.pdf"}
    )


@login_required
def api_shipment_tracking_history(shipment_id):
    rows = get_shipments_from_db(shipment_id)
    if not rows:
        return jsonify({"error": "Shipment not found"}), 404
    box_conf_id = rows[0].get("shipment_confirmation_id")

    current_rows = fetch_all(
        "SELECT boxId, trackingId, mrn, done, requested, replaced FROM shipment_boxes WHERE shipment_confirmation_id=%s ORDER BY boxId",
        (box_conf_id,)
    )
    hist_rows = fetch_all(
        "SELECT boxId, trackingId, mrn, done, requested, replaced, replaced_at FROM shipment_boxes_history WHERE shipment_confirmation_id=%s ORDER BY boxId, replaced_at DESC",
        (box_conf_id,)
    )

    def ser(row):
        out = {}
        for k, v in row.items():
            if isinstance(v, (datetime, date)):
                out[k] = v.isoformat()
            else:
                out[k] = v
        return out

    boxes = {}
    for r in current_rows or []:
        boxes.setdefault(r["boxId"], {"boxId": r["boxId"], "current": ser(r), "history": []})
    for r in hist_rows or []:
        b = boxes.setdefault(r["boxId"], {"boxId": r["boxId"], "current": None, "history": []})
        b["history"].append(ser(r))

    return jsonify({
        "shipment_id": shipment_id,
        "shipment_confirmation_id": box_conf_id,
        "boxes": sorted(boxes.values(), key=lambda x: x["boxId"])
    })


def cancel_shipment(inbound_plan_id):
    logging.info(f"Request to cancel shipment {inbound_plan_id}")
    endpoint = (
        f'inbound/fba/2024-03-20/inboundPlans/{inbound_plan_id}/cancellation'
    )
    try:
        resp = amazon_api.put(endpoint, json_data={})
        # amazon_api.put here is returning the JSON body as a dict:
        logging.debug(f"Raw cancellation response: {resp!r}")

        # --- Success if we got back a dict containing operationId ---
        if isinstance(resp, dict) and "operationId" in resp:
            update_cancelled(inbound_plan_id)
            op_id = resp["operationId"]
            return jsonify({
                "message": f"Shipment {inbound_plan_id} cancellation requested.",
                "operationId": op_id
            }), 200

        # --- Fallback for anything else (still 2xx but no opId) ---
        return jsonify({
            "error": "Unexpected response from upstream API",
            "raw_response": resp
        }), 502

    except Exception as e:
        logging.exception("Error cancelling shipment")
        return jsonify({
            "error": "Internal server error when cancelling shipment",
            "details": str(e)
        }), 500


@login_required
def packing_slip(shipment_id):
    log = logging.getLogger("fba.packing_slip")
    load_product_info()
    location_groups = load_location_groups(fetch_all)

    shipments = get_shipments_from_db(shipment_id)
    if not shipments:
        return "Shipment not found", 404

    shipment = shipments[0]
    inbound_plan_id = shipment.get('plan_id', {})

    # Collect mskus (optional/useful for debugging or future calls)
    mskus = []
    for box in shipment.get("boxes", []):
        for it in box.get("items", []):
            m = it.get("msku")
            if m and m not in mskus:
                mskus.append(m)

    marketplace_id = "A1F83G8C2ARO7P"
    params = {"marketplaceId": marketplace_id, "mskus": mskus}
    log.debug("packing_slip: params=%s", params)

    # --- Fetch prep data from Amazon; build per-item normalized label map ---
    prep_response = amazon_api.get(
        f"/inbound/fba/2024-03-20/inboundPlans/{inbound_plan_id}/shipments/{shipment_id}/items"
    )
    log.debug("packing_slip: Prep API payload: %s", prep_response)

    def _label_for_api_item(api_item: dict) -> str:
        """
        Normalize Amazon prep/label info to one of: 'SELLER', 'AMAZON', 'Manufacturer BC'
        Rules:
          - labelOwner == AMAZON (any case) -> 'AMAZON'
          - labelOwner == SELLER -> 'SELLER'
          - labelOwner missing/none/'NONE' AND no prepInstructions -> 'Manufacturer BC'
          - else inspect prepInstructions[].prepOwner:
                AMAZON -> 'AMAZON'
                SELLER -> 'SELLER'
          - fallback -> 'SELLER'
        """
        lo_raw = (api_item or {}).get("labelOwner")
        lo = str(lo_raw or "").strip().lower()
        if lo == "amazon":
            return "AMAZON"
        if lo == "seller":
            return "SELLER"

        pil = api_item.get("prepInstructions") or []
        if (lo in ("", "none")) and not pil:
            return "Manufacturer BC"

        for inst in pil:
            po = str((inst or {}).get("prepOwner") or "").strip().lower()
            if po == "amazon":
                return "AMAZON"
            if po == "seller":
                return "SELLER"

        return "SELLER"

    prep_label_map = {}
    if isinstance(prep_response, dict):
        for it in prep_response.get("items", []):
            label = _label_for_api_item(it)
            # prefer msku, then asin, then fnsku, then sellerSku
            for k in (it.get("msku"), it.get("asin"), it.get("fnsku"), it.get("sellerSku")):
                if k:
                    prep_label_map[k] = label

    def resolve_label_for_box_item(box_item: dict) -> str:
        for k in (box_item.get("msku"), box_item.get("asin"), box_item.get("fnsku")):
            if k and k in prep_label_map:
                return prep_label_map[k]
        return _label_for_api_item(box_item)

    fba_shipment_id = shipment.get('shipment_confirmation_id')

    # Determine the destination country and select the carrier label
    carrier_label = "UPS"
    if "item" in shipment:
        destination = shipment["item"].get("destination", {})
        address = destination.get("address", {})
        country_code = address.get("countryCode", "").upper()
        if country_code == "GB":
            carrier_label = "DPD"

    items = []
    # Loop through each box in the shipment
    for box in shipment.get('boxes', []):
        box_count = box.get('count', 1)
        # Loop through each item in the box
        for item in box.get('items', []):
            asin = item.get('asin')
            quantity_per_box = item.get('quantity', 0)
            total_quantity = quantity_per_box * box_count
            sku = item.get('msku')
            fnsku = item.get('fnsku')

            # Lookup product info from the cache
            prod_info = shipment_catalog.product_info_cache.get(asin)
            product_title = (prod_info or {}).get('ProductTitle', "")
            barcode = (prod_info or {}).get('Barcode', "")
            modelnumber = (prod_info or {}).get('Modelnumber', "")
            image = (prod_info or {}).get('Image', "")
            if image and "cdn.shopify.com" in image:
                image = ""
            carton_type = (prod_info or {}).get('Carton', 'Not specified')

            fba_notes = (prod_info or {}).get('fba_notes')
            if fba_notes:
                fba_notes = fba_notes.strip()
            else:
                fba_notes = ""


            pid = (prod_info or {}).get('idProductInfo')
            location_lines = packing_location_lines(location_groups.get(pid),
                                                    unstickered_first=len(box.get('items', [])) > 1)
            stelling_str = '; '.join((f"{line['label']}: " if line['label'] else "") + line['text'] for line in location_lines)

            # Label decision per item
            label_owner = resolve_label_for_box_item(item)  # 'SELLER' | 'AMAZON' | 'Manufacturer BC'
            is_amazon_prep = (label_owner == "AMAZON")

            items.append({
                'quantity_per_box': quantity_per_box,
                'quantity_of_boxes': box_count,
                'total_quantity': total_quantity,
                'sku': sku,
                'fnsku': fnsku,
                'asin': asin,
                'barcode': barcode,
                'modelnumber': modelnumber,
                'product_title': product_title,
                'fba_notes': fba_notes,
                'image': image,
                'fba_shipment_id': fba_shipment_id,
                'stellingen': stelling_str,
                'location_lines': location_lines,
                'carton': carton_type,
                'prepDetails': label_owner,    # what to show on the slip
                'label_owner': label_owner,    # (also provided if template uses this)
                'is_amazon_prep': is_amazon_prep,
            })

    html = render_template_string(
        PACKING_SLIP_TEMPLATE,
        items=items,
        shipment=shipment,
        carrier_label=carrier_label
    )

    # wkhtmltopdf binary location
    if platform.system() == "Windows":
        wkhtmltopdf_path = r"C:\Program Files\wkhtmltopdf\bin\wkhtmltopdf.exe"
    elif platform.system() == "Linux":
        wkhtmltopdf_path = "/usr/local/bin/wkhtmltopdf"
    else:
        wkhtmltopdf_path = "wkhtmltopdf"
    config_pdf = pdfkit.configuration(wkhtmltopdf=wkhtmltopdf_path)

    current_timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    options = {
        "footer-right": "Page [page] of [toPage]",
        "footer-left": "Printed on " + current_timestamp,
        "footer-font-size": "8",
        "margin-bottom": "8mm",
        "enable-local-file-access": "",
    }

    pdf = pdfkit.from_string(html, False, configuration=config_pdf, options=options)
    response = Response(pdf, mimetype='application/pdf')
    response.headers['Content-Disposition'] = 'inline; filename=packing_slip.pdf'
    log.info("packing_slip: rendered %d line items for shipment_id=%s", len(items), shipment_id)
    return response


@login_required
def print_product_labels(shipment_id):
    load_product_info()
    load_stelling_cache()
    fnsku_param = (request.args.get('fnsku') or request.args.get('FNSKU') or "").strip()
    amount_param = (request.args.get('amount') or "").strip()
    logging.debug(f"Print product labels called with fnsku: {fnsku_param} amount: {amount_param}")
    if fnsku_param and amount_param:
        try:
            amount = int(amount_param)
        except ValueError:
            return "invalid amount (must be an integer)", 400

        if amount < 1:
            return "Amount must be >= 1", 400

        title_param = (request.args.get('title') or "").strip()
        pdf_bytes = generate_product_labels_pdf(fnsku_param, amount, title_param)

    else:
        shipments = get_shipments_from_db(shipment_id)
        if not shipments:
            return "Shipment not found", 404

        shipment = shipments[0]
        all_labels = []

        qty_override = session.get(f"label_qty_{shipment_id}", {})
        logging.info(f"Quantity override: {qty_override}")


        def get_prep_owner_from_item(it):
            # 1) prepDetails as an object with prepOwner
            pd = it.get('prepDetails')
            if isinstance(pd, dict):
                po = pd.get('prepOwner')
                if po:
                    return po
            # 2) prepInstructions as a list of objects with prepOwner
            pil = it.get('prepInstructions')
            if isinstance(pil, list) and pil:
                # pick the first non-empty prepOwner
                for inst in pil:
                    po = (inst or {}).get('prepOwner')
                    if po:
                        return po
            # fallback
            return None

        fnsku_override = {}

        for box_id, items in qty_override.items():
            for fnsku, qty in items.items():
                fnsku_override[fnsku] = fnsku_override.get(fnsku, 0) + qty

        for box in shipment.get('boxes', []):
            box_count = box.get('count', 1)
            for item in box.get('items', []):
                fnsku = item.get('fnsku')
                if not fnsku:
                    continue

                asin = item.get('asin')
                fnsku = item.get('fnsku')
                prod_info = shipment_catalog.product_info_cache.get(asin, {})
                product_title = prod_info.get('ProductTitle', '')

                prep_owner = get_prep_owner_from_item(item)

                pid = prod_info.get('idProductInfo')
                stellingen = shipment_catalog.stelling_cache.get(pid, []) if pid else []
                logging.info(f"Fnsku override: {fnsku_override}")
                original_qty = item.get('quantity', 0)

                if fnsku in fnsku_override:
                    total_quantity = fnsku_override[fnsku]
                else:
                    total_quantity = box_count * original_qty


                logging.info(f"Total quantity: {total_quantity}")
                if total_quantity < 1:
                    continue

                barcode_image = generate_barcode_base64(fnsku)
                truncated_title = product_title[:40]
                condition = "New"
                if prep_owner:
                    logging.info(f"prep_owner: {prep_owner}")
                # Skip labels if Amazon is the prep owner (case-insensitive)
                if prep_owner and str(prep_owner).lower() == 'amazon':
                    logging.info(f"Skipping labels for ASIN {asin} (prep_owner={prep_owner})")
                    continue

                if prep_owner == None and asin == fnsku:
                    logging.info(f"Skipping labels for ASIN {asin} (prep_owner={prep_owner})")
                    continue


                for _ in range(total_quantity):
                    all_labels.append({
                        'barcode_image': barcode_image,
                        'fnsku': fnsku,
                        'product_title': truncated_title,
                        'condition': condition
                    })

        pdf_bytes = render_product_labels_pdf(all_labels)

    response = Response(pdf_bytes, mimetype='application/pdf')
    response.headers['Content-Disposition'] = 'inline; filename=product_labels.pdf'
    session.pop(f"label_qty_{shipment_id}", None)
    return response


@login_required
def view_dpd_data(shipment_id):
    sql = "SELECT dpd_request, dpd_labels FROM amazon_shipments WHERE shipment_id = %s"
    row = fetch_one(sql, (shipment_id,))
    if not row:
        return "Shipment not found", 404

    dpd_request_json = json.loads(row["dpd_request"]) if row["dpd_request"] else []
    dpd_labels_json = json.loads(row["dpd_labels"]) if row["dpd_labels"] else []

    return render_template("dpd_data.html",
                           dpd_request=dpd_request_json,
                           dpd_labels=dpd_labels_json)


@login_required
def shipment_details_html(shipment_id):
    shipment = fetch_one("SELECT * FROM amazon_shipments WHERE shipment_id = %s", (shipment_id,))
    if not shipment:
        return "<p>Error: Shipment not found</p>", 404

    shipment['boxes'] = json.loads(shipment.get('boxes') or '[]')
    shipment['item'] = json.loads(shipment.get('item') or '{}')

    load_product_info()
    load_stelling_cache()

    # Get tracking info (unchanged)
    tracking_query = """
        SELECT boxId, trackingId
        FROM shipment_boxes
        WHERE shipment_confirmation_id = %s
        AND trackingId IS NOT NULL
        AND trackingId != ''
    """
    tracking_items = fetch_all(tracking_query, (shipment.get('shipment_confirmation_id'),))
    shipment['tracking_items'] = tracking_items if tracking_items else []

    # -----------------------------
    # Disable logic
    # -----------------------------
    # 1) Keep your *original* stickered rule exactly as-is:
    disable = False
    for box in shipment['boxes']:
        items = box.get('items', [])
        if len(items) == 1:
            item = items[0]
            asin = item.get('asin')
            prod_info = shipment_catalog.product_info_cache.get(asin)
            if prod_info:
                pid = prod_info.get('idProductInfo')
                stelling_list = shipment_catalog.stelling_cache.get(pid, []) if pid else []
                if any(s.get('Stickered') == 1 for s in stelling_list):
                    disable = True
                    break
    # If already disabled by stickered rule, no need to compute the second rule further
    if not disable:
        # 2) New rule: disable if *no* label-worthy items remain after skipping
        #    - skip when prep_owner == 'amazon' (case-insensitive)
        #    - skip when prep_owner is empty/None AND asin == fnsku
        def get_prep_owner(it):
            pd = it.get('prepDetails')
            if isinstance(pd, dict) and pd.get('prepOwner'):
                return pd['prepOwner']
            pil = it.get('prepInstructions')
            if isinstance(pil, list) and pil:
                for inst in pil:
                    if inst and inst.get('prepOwner'):
                        return inst['prepOwner']
            return None

        any_label_worthy = False
        for box in shipment['boxes']:
            for it in box.get('items', []):
                asin = it.get('asin')
                fnsku = it.get('fnsku')
                prep_owner = get_prep_owner(it)
                is_amazon_prep = (prep_owner is not None) and (str(prep_owner).lower() == 'amazon')
                is_empty_and_same = (not prep_owner) and (asin and fnsku and asin == fnsku)

                # If this item would produce a label, mark true
                if not is_amazon_prep and not is_empty_and_same and fnsku:
                    any_label_worthy = True
                    break
            if any_label_worthy:
                break

        disable = not any_label_worthy

    shipment['disable_print_product_labels'] = disable

    return render_template("partials/shipment_details.html", ship=shipment)


@login_required
def list_shipments_with_boxes():
    carrier_filter = request.args.get('carrier', '').strip().lower()

    # Get the current page from the query parameters (default to 1)
    try:
        page = int(request.args.get('page', 1))
    except ValueError:
        page = 1
    per_page = 20  # Number of shipments per page
    offset = (page - 1) * per_page

    # Retrieve the total count for pagination display
    total_count = get_shipments_count(carrier_filter)
    logging.debug(f"Shipment count: {total_count}")
    # Get only the shipments for the current page
    shipments_from_db = get_shipments_from_db_paginated(per_page, offset, carrier_filter)

    return render_template('shipments_full.html',
                           shipments=shipments_from_db,
                           page=page,
                           per_page=per_page,
                           total_count=total_count,
                           carrier_filter=carrier_filter)


@login_required
def four_labels_form():
    return render_template('four_labels_form.html')


@login_required
def four_labels_pdf():
    asin   = request.form.get('asin','').strip()
    fnsku  = request.form.get('fnsku','').strip()
    msku   = request.form.get('msku','').strip()
    amount = request.form.get('amount','').strip()

    if not asin:
        abort(400, "ASIN is required")

    # Try to fill missing pieces from DB if possible
    row = fetch_one("SELECT ProductTitle, AmountCarton, Barcode FROM ProductInfo WHERE ASIN=%s", (asin,))
    title = (row['ProductTitle'] if row and row.get('ProductTitle') else asin)
    if not amount and row and row.get('AmountCarton') is not None:
        amount = str(row['AmountCarton']).strip()

    display_amount = (f"{amount} X" + (" + BC" if fnsku else "")) if amount else ""
    barcode_value = row['Barcode'] if row and row.get('Barcode') else ""

    # USA extras
    usa = request.form.get('usa') in ('1','true','on','yes')
    pallet_letter = (request.form.get('pallet_letter','') or '').upper().strip()
    boxes = (request.form.get('boxes','') or '').strip()
    pallets = (request.form.get('pallets','') or '').strip()
    container_number = (request.form.get('container_number','') or '').strip()

    base = {
        'title': title,
        'amount': display_amount,
        'asin': asin,
        'fnsku': fnsku,
        'barcode_value': barcode_value,
        'msku': msku
    }
    if usa:
        base.update({
            'type': 'usa',
            'pallet_letter': pallet_letter,
            'boxes': boxes,
            'pallets': pallets,
            'container_number': container_number
        })

    labels = [dict(base) for _ in range(4)]
    html = render_template('four_labels.html', labels=labels)

    # wkhtmltopdf config (adjust if your path differs)
    if platform.system() == 'Windows':
        wkpath = r"C:\Program Files\wkhtmltopdf\bin\wkhtmltopdf.exe"
    else:
        wkpath = '/usr/local/bin/wkhtmltopdf'
    config = pdfkit.configuration(wkhtmltopdf=wkpath)
    options = {
        'orientation': 'Portrait',
        'margin-top': '0mm',
        'margin-bottom': '0mm',
        'margin-left': '0mm',
        'margin-right': '0mm'
    }
    pdf = pdfkit.from_string(html, False, configuration=config, options=options)
    return Response(
        pdf,
        mimetype='application/pdf',
        headers={'Content-Disposition': 'attachment; filename="four_labels.pdf"'}
    )


@login_required
def v0_new_shipment_page():
    return render_template('partials/v0_new_shipment.html')


@login_required
def v0_create_partnered_spd():
    """
    Body:
    {
      "marketplaceId": "A1PA6795UKMFR9",
      "shipFrom": {
        "Name": "...",
        "AddressLine1": "...",
        "City": "...",
        "CountryCode": "NL",
        "PostalCode": "1446TP",
        "Phone": "+31651405467"
      },
      "items": [
        {"SellerSKU":"OE-1U6H-S8QZ","QuantityShipped":18}
      ],
      "boxes": [
        {"WeightKg":18.6,"LengthCm":60,"WidthCm":60,"HeightCm":60}
      ],
      "labelPageType": "PackageLabel_A4_4"   # or PackageLabel_Letter_6, etc.
    }
    """
    api = current_app.amazon_api
    data = request.get_json(force=True)

    marketplace_id = data.get('marketplaceId')
    ship_from      = data.get('shipFrom') or {}
    items          = data.get('items') or []
    boxes_in       = data.get('boxes') or []
    page_type      = data.get('labelPageType', 'PackageLabel_A4_4')

    # Very light validation
    if not marketplace_id:
        return jsonify({'error':'marketplaceId required'}), 400
    if not items:
        return jsonify({'error':'items required'}), 400
    if not boxes_in:
        return jsonify({'error':'boxes required'}), 400

    # 1) CreateInboundShipmentPlan (V0)
    plan_payload = {
        "ShipFromAddress": ship_from,
        "LabelPrepPreference": "SELLER_LABEL",
        "MarketplaceId": marketplace_id,
        "InboundShipmentPlanRequestItems": [
            {
                "SellerSKU": it["SellerSKU"],
                "Quantity": it["QuantityShipped"],
                "Condition": "NewItem"
            } for it in items
        ]
    }
    plan = api.post("fba/inbound/v0/plans", json_data=plan_payload)
    plans = plan.get("Plans") or []
    if not plans:
        return jsonify({'error': 'No plan returned from V0'}), 502
    dest_fc = plans[0]["DestinationFulfillmentCenterId"]

    # 2) CreateInboundShipment
    header = {
        "ShipmentName": f"V0 SPD {datetime.utcnow().strftime('%Y-%m-%d %H:%M:%SZ')}",
        "ShipFromAddress": ship_from,
        "DestinationFulfillmentCenterId": dest_fc,
        "LabelPrepPreference": "SELLER_LABEL",
        "AreCasesRequired": True
    }
    v0_items = [
        {
            "SellerSKU": it["SellerSKU"],
            "QuantityShipped": it["QuantityShipped"],
            "QuantityInCase": it.get("QuantityInCase") or it["QuantityShipped"]
        } for it in items
    ]
    created = api.post("fba/inbound/v0/shipments", json_data={
        "InboundShipmentHeader": header,
        "InboundShipmentItems": v0_items
    })
    shipment_id = created["ShipmentId"]

    # 3) PutTransportDetails – Partnered SPD (UPS)
    transport = {
        "IsPartnered": True,
        "ShipmentType": "SP",
        "TransportDetails": {
            "PartneredSmallParcelData": {
                "CarrierName": "UPS",
                "PackageList": [
                    {
                        "Weight": {"Unit":"kg","Value": b["WeightKg"]},
                        "Dimensions": {
                            "Unit":"cm",
                            "Length": b["LengthCm"],
                            "Width":  b["WidthCm"],
                            "Height": b["HeightCm"]
                        }
                    } for b in boxes_in
                ]
            }
        }
    }
    api.put(f"fba/inbound/v0/shipments/{shipment_id}/transport", json_data=transport)

    # 4) Estimate + 5) Confirm
    api.post(f"fba/inbound/v0/shipments/{shipment_id}/transport/estimate", json_data={})
    api.post(f"fba/inbound/v0/shipments/{shipment_id}/transport/confirm", json_data={})


@login_required
def set_label_quantities(shipment_id):
    """
    Expects fields like:
        qty_<boxId>__<fnsku> = <int>

    Stores in the session as:
        session[f"label_qty_{shipment_id}"] = {
            "<boxId>": {
                "<fnsku>": qty,
                ...
            },
            ...
        }
    """
    quantities = {}
    print("DEBUG FORM DATA:", request.form)

    for key, value in request.form.items():
        if not key.startswith("qty_"):
            continue

        # Remove "qty_"
        raw = key[4:]  # everything after "qty_"

        # raw should be "<boxId>__<fnsku>"
        try:
            box_id, fnsku = raw.split("__", 1)
        except ValueError:
            # malformed key, skip it instead of crashing
            continue

        try:
            qty = int(value)
        except (TypeError, ValueError):
            qty = 0

        if box_id not in quantities:
            quantities[box_id] = {}

        quantities[box_id][fnsku] = qty

    session[f"label_qty_{shipment_id}"] = quantities

    return jsonify({"success": True})
