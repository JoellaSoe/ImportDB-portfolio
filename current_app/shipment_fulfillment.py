"""Amazon inbound actions, DPD shipment processing, and label composition."""

import io
import logging

from flask import jsonify, request
from PyPDF2 import PdfReader, PdfWriter
import requests

from amazon_shipment_store import persist_tracking_items, update_printed_status, update_product_info_field, update_shipment_status
from amazon_web_client import amazon_api
import dpd


def get_fba_amazon_status(shipment_details):
    return (
        shipment_details.get("status")
        or shipment_details.get("shipmentStatus")
        or ""
    ).strip()


def is_fba_amazon_status_blocked(status):
    return (status or "").strip().upper() == "CANCELLED"


def normalize_fba_amazon_boxes(boxes_list):
    normalized = []
    for box in boxes_list or []:
        dimensions = box.get("dimensions") or {}
        weight = box.get("weight") or {}
        dims = (
            f"{dimensions.get('length')}x{dimensions.get('width')}x{dimensions.get('height')} "
            f"({dimensions.get('unitOfMeasurement')})"
        )
        wt = f"{weight.get('value')} {weight.get('unit')}"
        items = [
            {
                "msku": item.get("msku", ""),
                "quantity": item.get("quantity", 0),
                "asin": item.get("asin", ""),
                "fnsku": item.get("fnsku", ""),
            }
            for item in box.get("items", []) or []
        ]
        normalized.append(
            {
                "dimensions": dims,
                "weight": wt,
                "items": sorted(items, key=lambda item: (item["msku"], item["asin"], item["fnsku"])),
                "boxId": box.get("boxId"),
                "trackingId": box.get("trackingId"),
            }
        )

    combined = {}
    for box in normalized:
        key = (
            box["dimensions"],
            box["weight"],
            tuple((item["msku"], item["quantity"], item["asin"], item["fnsku"]) for item in box["items"]),
        )
        if key in combined:
            combined[key]["count"] += 1
        else:
            combined[key] = {**box, "count": 1}
    return list(combined.values())


def fetch_current_fba_amazon_shipment(shipment):
    plan_id = shipment.get("plan_id")
    shipment_id = shipment.get("shipment_id")
    if not plan_id or not shipment_id:
        raise RuntimeError("Missing Amazon plan or shipment id; cannot verify shipment before afboeken.")

    shipment_details = amazon_api.get(
        f"inbound/fba/2024-03-20/inboundPlans/{plan_id}/shipments/{shipment_id}"
    )
    fresh_status = get_fba_amazon_status(shipment_details)
    boxes = []
    if not is_fba_amazon_status_blocked(fresh_status):
        boxes_resp = amazon_api.get(
            f"inbound/fba/2024-03-20/inboundPlans/{plan_id}/shipments/{shipment_id}/boxes"
        )
        boxes = normalize_fba_amazon_boxes(boxes_resp.get("boxes", []) or [])
        if not boxes:
            raise RuntimeError("Amazon returned no boxes for this shipment; afboeken blocked.")

    return {
        "shipment_details": shipment_details,
        "fresh_status": fresh_status,
        "shipment_name": shipment_details.get("name") or shipment_details.get("shipmentName") or shipment.get("shipment_name"),
        "shipment_confirmation_id": shipment_details.get("shipmentConfirmationId") or shipment.get("shipment_confirmation_id"),
        "boxes": boxes,
        "item": {
            "selectedTransportationOptionId": shipment_details.get("selectedTransportationOptionId"),
            "amazonReferenceId": shipment_details.get("amazonReferenceId"),
            "destination": shipment_details.get("destination"),
            "dates": shipment_details.get("dates"),
            "source": shipment_details.get("source"),
            "placementOptionId": shipment_details.get("placementOptionId"),
        },
    }


def generate_box_ids(shipment_confirmation_id, num_boxes):
    return [f"{shipment_confirmation_id}U{i:06d}" for i in range(1, num_boxes + 1)]


def merge_alternate(amazon_pdf_bytes, dpd_pdf_bytes):
    """
    Merge two PDFs by alternating their pages:
      amazon page 1, dpd page 1, amazon page 2, dpd page 2, etc.
    If one PDF has extra pages, those pages are appended at the end.
    """
    # Read the PDFs from byte streams.
    amazon_reader = PdfReader(io.BytesIO(amazon_pdf_bytes))
    dpd_reader = PdfReader(io.BytesIO(dpd_pdf_bytes))
    writer = PdfWriter()

    num_amazon = len(amazon_reader.pages)
    num_dpd = len(dpd_reader.pages)
    min_pages = min(num_amazon, num_dpd)

    # Add pages in alternating order.
    for i in range(min_pages):
        writer.add_page(amazon_reader.pages[i])
        writer.add_page(dpd_reader.pages[i])

    # If one PDF has more pages, append them.
    if num_amazon > min_pages:
        for i in range(min_pages, num_amazon):
            writer.add_page(amazon_reader.pages[i])
    elif num_dpd > min_pages:
        for i in range(min_pages, num_dpd):
            writer.add_page(dpd_reader.pages[i])

    # Write the merged PDF to a byte stream and return its content.
    output = io.BytesIO()
    writer.write(output)
    output.seek(0)
    return output.read()


def merge_multiple_pdfs(pdf_bytes_list):
    """
    Merge a list of PDF byte strings into a single PDF byte string.
    """
    writer = PdfWriter()
    for pdf_bytes in pdf_bytes_list:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        for page in reader.pages:
            writer.add_page(page)
    output = io.BytesIO()
    writer.write(output)
    output.seek(0)
    return output.read()


def fetch_amazon_labels(box_confirmation_id, total_box_count, dest_country):
    """Generate the Amazon labels PDF bytes."""
    box_ids = generate_box_ids(box_confirmation_id, total_box_count)
    logging.info(f"Generated box IDs: {box_ids}")
    if dest_country and dest_country == "GB":
        params = {
            "PageType": "PackageLabel_Thermal_NonPCP",
            "LabelType": "UNIQUE",
            "PackageLabelsToPrint": ",".join(box_ids)
        }
    else:
        params = {
            "PageType": "PackageLabel_Thermal",
            "LabelType": "UNIQUE",
            "PackageLabelsToPrint": ",".join(box_ids)
        }
    try:
        response_json = amazon_api.get(f"fba/inbound/v0/shipments/{box_confirmation_id}/labels", params=params)
        download_url = response_json.get("payload", {}).get("DownloadURL")
        if not download_url:
            logging.error("Download URL not found in API response")
            return jsonify({"error": "Download URL not found"}), 500

        logging.info(f"Amazon Download URL: {download_url}")
        r = requests.get(download_url)
        r.raise_for_status()
        return r.content
    except Exception as e:
        logging.error(f"Error fetching Amazon labels: {e}")
        return jsonify({"error": "Failed to fetch Amazon labels"}), 500


def process_dpd_shipment(shipment_id, target_box_index=None):
    """Process the shipment via DPD and apply any override values.
       If target_box_index (1-based) is provided, only that box is created/updated/returned."""
    # Allow target_box_index to come from form/query too (hidden input on missing-fields page)
    if target_box_index is None:
        idx_str = request.form.get("target_box_index") or request.args.get("target_box_index")
        if idx_str:
            try:
                target_box_index = int(idx_str)
            except Exception:
                target_box_index = None

    if request.method == "POST":
        overrides = request.form.to_dict()
        logging.info("Received overrides: %s", overrides)

        # keys we should not persist into ProductInfo
        skip_keys = {"csrf_token", "customs_content", "auto_print", "target_box_index"}
        for key, value in overrides.items():
            if key in skip_keys or key.endswith("_price"):
                continue

            parts = key.rsplit("_", 1)
            if len(parts) == 2:
                asin_part, field_part = parts
                if field_part == "code" and asin_part.endswith("_hs"):
                    asin = asin_part[:-3]  # Remove trailing '_hs'
                    field = "hs_code"
                else:
                    asin, field = parts
                logging.debug("Updating ProductInfo: ASIN=%s, Field=%s, Value=%s", asin, field, value)
                update_product_info_field(asin, field, value)

        return dpd.process_shipment(
            shipment_id,
            interactive=False,
            overrides=overrides,
            target_box_index=target_box_index
        )
    else:
        return dpd.process_shipment(
            shipment_id,
            interactive=False,
            overrides=None,
            target_box_index=target_box_index
        )


def merge_dpd_labels(dpd_labels):
    """Merge DPD PDFs from files listed in the label information."""
    pdf_bytes_list = []
    for label_info in dpd_labels:
        try:
            with open(label_info["pdf_filename"], "rb") as f:
                pdf_bytes_list.append(f.read())
        except Exception as e:
            logging.error("Error reading DPD label file %s: %s", label_info, e)
            return jsonify({"error": "Failed to read DPD labels"}), 500
    return merge_multiple_pdfs(pdf_bytes_list)


def build_tracking_items(labels, box_confirmation_id):
    """Construct tracking items from label info."""
    return [
        {"boxId": f"{box_confirmation_id}U{index+1:06d}", "trackingId": label.get("parcelLabelNumber")}
        for index, label in enumerate(labels)
    ]


def push_tracking_to_amazon(api, inbound_plan_id, shipment_id, labels_info, shipment_confirmation_id):
    """
    Build the payload and PUT it to Amazon.
    """
    spd_items = [
        {"boxId": i["boxId"], "trackingId": i["trackingId"]}
        for i in labels_info
    ]
    payload = {
        "trackingDetails": {
            "spdTrackingDetail": {"spdTrackingItems": spd_items}
        }
    }
    url = (
      f"inbound/fba/2024-03-20/inboundPlans/{inbound_plan_id}"
      f"/shipments/{shipment_id}/trackingDetails"
    )
    logging.info("Pushing to Amazon: %s", payload)
    return api.put(url, json_data=payload)


def update_amazon_tracking_wrapper(api, shipment, labels_info, box_confirmation_id):
    inbound_plan_id = shipment.get("plan_id")
    shipment_id_val = shipment.get("shipment_id")
    if not inbound_plan_id or not shipment_id_val:
        logging.error(
            "Missing plan or shipment ID: %s / %s",
            inbound_plan_id, shipment_id_val
        )
        return

    # 1. Persist locally
    persist_tracking_items(box_confirmation_id, labels_info)

    # 2. Push to Amazon (we can retry or catch errors here)
    try:
        resp = push_tracking_to_amazon(
            api, inbound_plan_id, shipment_id_val, labels_info, box_confirmation_id
        )
        logging.info("Amazon response: %s", resp)
        return resp
    except Exception as e:
        logging.error("Amazon update failed: %s", e)


def finalize_shipment(shipment):
    """Finalize the shipment status updates."""
    update_printed_status(shipment.get("shipment_id"))
    if shipment.get("shipment_status") == "WORKING":
        update_shipment_status(shipment.get("shipment_id"), "READY_TO_SHIP")


def update_amazon_tracking(amazon_api, inbound_plan_id, shipment_id, labels_info, shipment_confirmation_id):
    """
    Updates a shipment's tracking details on Amazon.

    Parameters:
      amazon_api: The API client for making requests.
      inbound_plan_id: The 38-character identifier for the inbound plan.
      shipment_id: The 38-character shipment identifier.
      labels_info: A list of dictionaries. Each dictionary should contain:
                   - "boxId": The unique box identifier.
                   - "trackingId": The tracking number for that box.

    Returns:
      The response from the Amazon API.
    """

    spd_tracking_items = []
    for info in labels_info:
        spd_tracking_items.append({
            "boxId": info["boxId"],
            "trackingId": info["trackingId"]
        })

    payload = {
        "trackingDetails": {
            "spdTrackingDetail": {
                "spdTrackingItems": spd_tracking_items
            }
        }
    }
    logging.info(f"Labels Info: {labels_info}")
    url = f"inbound/fba/2024-03-20/inboundPlans/{inbound_plan_id}/shipments/{shipment_id}/trackingDetails"
    logging.debug(f"Amazon tracking info payload and url: {payload, url}")
    response = amazon_api.put(url, json_data=payload)
    logging.info("Amazon tracking update response: %s", response)
    return response
