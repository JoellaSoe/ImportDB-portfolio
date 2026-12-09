"""Container queue imports, lookup, and stored row handling."""

import json
import os
import re

from flask import current_app
import pandas as pd
from werkzeug.utils import secure_filename

from container_data import _safe_float, _safe_int, get_cheapest_purchase_unit_price
from db import fetch_all


CONTAINER_QUEUE_IMPORT_DIRNAME = "container_queue_imports"


def fetch_container_product_queue_rows(status_filter="open", q=""):
    where = []
    params = []

    if status_filter and status_filter != "all":
        where.append("q.status = %s")
        params.append(status_filter)

    if q:
        like = f"%{q}%"
        where.append("""
            (
                q.modelnumber LIKE %s
                OR q.product_title LIKE %s
                OR q.asin LIKE %s
                OR q.sku LIKE %s
                OR q.fnsku LIKE %s
                OR q.notes LIKE %s
            )
        """)
        params.extend([like, like, like, like, like, like])

    where_sql = "WHERE " + " AND ".join(where) if where else ""
    return fetch_all(f"""
        SELECT
            q.*,
            p.usa_carton AS product_usa_carton,
            p.Carton AS product_carton,
            u.username AS created_by_name,
            cu.original_name AS target_container_name
        FROM container_product_queue q
        LEFT JOIN ProductInfo p ON p.idProductInfo = q.idProductInfo
        LEFT JOIN users u ON u.id = q.created_by
        LEFT JOIN container_uploads cu ON cu.upload_id = q.target_upload_id
        {where_sql}
        ORDER BY
            CASE q.status WHEN 'open' THEN 0 WHEN 'added' THEN 1 ELSE 2 END,
            q.updated_at DESC,
            q.queue_id DESC
    """, tuple(params))


def fetch_container_queue_targets():
    return fetch_all("""
        SELECT upload_id, original_name, reference_number, stored_name, uploaded_at
        FROM container_uploads
        WHERE COALESCE(shipping_status, 'not_shipped') = 'not_shipped'
        ORDER BY upload_id DESC
        LIMIT 200
    """)


def get_container_queue_import_dir():
    folder = os.path.join(current_app.instance_path, CONTAINER_QUEUE_IMPORT_DIRNAME)
    os.makedirs(folder, exist_ok=True)
    return folder


def get_container_queue_import_path(token):
    safe_token = secure_filename(token or "")
    if not safe_token:
        return None
    return os.path.join(get_container_queue_import_dir(), f"{safe_token}.json")


def clean_queue_import_cell(value):
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    text = str(value).strip()
    return "" if text.lower() == "nan" else text


def queue_import_numbers(text):
    numbers = []
    for raw in re.findall(r"\d+(?:[,.]\d+)?", text or ""):
        try:
            numbers.append(int(float(raw.replace(",", "."))))
        except Exception:
            continue
    return numbers


def parse_queue_import_items(raw_value, importtoys_qty):
    raw = clean_queue_import_cell(raw_value)
    if not raw:
        return None, [], []

    notes = []
    warnings = []
    lower = raw.lower()
    if lower.startswith("alles"):
        if importtoys_qty is None:
            warnings.append("Items says alles, but Importtoys inventory is unavailable.")
            items = None
        else:
            items = int(importtoys_qty or 0)
        notes.append(f"source items: {raw}")
        numbers = queue_import_numbers(raw)
        if numbers and importtoys_qty is not None and max(numbers) != int(importtoys_qty or 0):
            warnings.append(f"Source said {raw}, current Importtoys is {int(importtoys_qty or 0)}.")
        return items, notes, warnings

    numbers = queue_import_numbers(raw)
    if not numbers:
        notes.append(f"source items: {raw}")
        warnings.append("Items could not be parsed.")
        return None, notes, warnings

    items = max(numbers)
    if not re.fullmatch(r"\d+", raw):
        notes.append(f"source items: {raw}")
    return items, notes, warnings


def parse_queue_import_pallets(raw_value):
    raw = clean_queue_import_cell(raw_value)
    if not raw:
        return None, [], []
    if re.fullmatch(r"\d+", raw):
        return int(raw), [], []

    notes = [f"source pallets: {raw}"]
    warnings = []
    match = re.match(r"^\s*(\d+)\s*\(", raw)
    if match:
        return int(match.group(1)), notes, warnings
    warnings.append("Pallets value was kept as notes only.")
    return None, notes, warnings


def parse_queue_import_cartons(raw_value):
    raw = clean_queue_import_cell(raw_value)
    if not raw:
        return None, [], []
    if re.fullmatch(r"\d+", raw):
        return int(raw), [], []

    notes = [f"source cartons: {raw}"]
    numbers = queue_import_numbers(raw)
    if not numbers:
        return None, notes, ["Cartons could not be parsed."]
    return max(numbers), notes, []


def build_queue_import_notes(*parts):
    clean_parts = []
    for part in parts:
        if not part:
            continue
        if isinstance(part, list):
            clean_parts.extend([p for p in part if p])
        else:
            clean_parts.append(str(part))
    return "\n".join(clean_parts) if clean_parts else None


def lookup_queue_import_products(asins):
    clean_asins = sorted({asin.strip().upper() for asin in asins if asin and asin.strip()})
    if not clean_asins:
        return {}
    placeholders = ",".join(["%s"] * len(clean_asins))
    rows = fetch_all(f"""
        SELECT
            p.idProductInfo,
            p.ASIN,
            p.ASIN_US,
            p.ProductTitle,
            p.Modelnumber,
            p.Country,
            p.HSCode,
            p.Weight,
            p.usa_carton,
            inv.Importtoys
        FROM active_products p
        LEFT JOIN Inventory inv ON inv.inventory_item_id = p.inventory_item_id
        WHERE UPPER(p.ASIN) IN ({placeholders})
           OR UPPER(COALESCE(p.ASIN_US, '')) IN ({placeholders})
    """, tuple(clean_asins + clean_asins))
    lookup = {}
    for row in rows:
        for key in (row.get("ASIN"), row.get("ASIN_US")):
            normalized = (key or "").strip().upper()
            if normalized and normalized not in lookup:
                lookup[normalized] = row
    return lookup


def parse_container_queue_import(file_storage):
    file_storage.stream.seek(0)
    df = pd.read_excel(file_storage.stream, dtype=str)
    if df.empty:
        return []

    rows_as_dicts = df.fillna("").to_dict("records")
    source_rows = []
    asins = []
    for index, source in enumerate(rows_as_dicts, start=2):
        values = list(source.values())
        while len(values) < 10:
            values.append("")
        mapped = {
            "source_row": index,
            "source_modelnumber": clean_queue_import_cell(values[0]),
            "source_title": clean_queue_import_cell(values[1]),
            "sku": clean_queue_import_cell(values[2]),
            "asin": clean_queue_import_cell(values[3]).upper(),
            "raw_items": clean_queue_import_cell(values[4]),
            "raw_pallets": clean_queue_import_cell(values[5]),
            "raw_cartons": clean_queue_import_cell(values[6]),
            "processed_marker": clean_queue_import_cell(values[7]),
            "processed_date": clean_queue_import_cell(values[8]),
            "source_notes": clean_queue_import_cell(values[9]),
        }
        if not any(mapped.values()):
            continue
        source_rows.append(mapped)
        if mapped["asin"]:
            asins.append(mapped["asin"])

    products_by_asin = lookup_queue_import_products(asins)
    parsed_rows = []
    for row in source_rows:
        warnings = []
        notes = []
        product = products_by_asin.get((row.get("asin") or "").strip().upper())
        if not product:
            warnings.append("No ProductInfo match for ASIN/ASIN_US.")

        importtoys_qty = product.get("Importtoys") if product else None
        items, item_notes, item_warnings = parse_queue_import_items(row.get("raw_items"), importtoys_qty)
        pallets, pallet_notes, pallet_warnings = parse_queue_import_pallets(row.get("raw_pallets"))
        cartons, carton_notes, carton_warnings = parse_queue_import_cartons(row.get("raw_cartons"))

        notes.extend(item_notes)
        notes.extend(pallet_notes)
        notes.extend(carton_notes)
        warnings.extend(item_warnings)
        warnings.extend(pallet_warnings)
        warnings.extend(carton_warnings)
        if row.get("source_notes"):
            notes.append(f"opmerking: {row['source_notes']}")

        processed_marker = (row.get("processed_marker") or "").strip().lower()
        import_status = "added" if processed_marker in {"v", "x", "yes", "ja", "true", "1"} else "open"
        valid = bool(product)
        parsed_rows.append({
            **row,
            "valid": valid,
            "import_status": import_status,
            "warnings": warnings,
            "idProductInfo": product.get("idProductInfo") if product else None,
            "matched_title": product.get("ProductTitle") if product else None,
            "matched_modelnumber": product.get("Modelnumber") if product else None,
            "matched_asin": product.get("ASIN") if product else None,
            "matched_asin_us": product.get("ASIN_US") if product else None,
            "items": items,
            "pallets": pallets,
            "cartons": cartons,
            "in_carton": product.get("usa_carton") if product else None,
            "country": product.get("Country") if product else None,
            "hs_code": product.get("HSCode") if product else None,
            "weight": product.get("Weight") if product else None,
            "notes": build_queue_import_notes(notes),
        })
    return parsed_rows


def validate_queue_linked_container_line(cur, queue_id):
    cur.execute("""
        SELECT
            q.queue_id,
            q.status,
            q.target_upload_id,
            q.target_line_id,
            l.line_id,
            l.idProductInfo,
            COALESCE(l.printed, 0) AS printed,
            l.mixed_box_id,
            cu.upload_id,
            COALESCE(cu.shipping_status, 'not_shipped') AS shipping_status
        FROM container_product_queue q
        LEFT JOIN container_upload_lines l
            ON l.line_id = q.target_line_id
           AND l.upload_id = q.target_upload_id
        LEFT JOIN container_uploads cu
            ON cu.upload_id = q.target_upload_id
        WHERE q.queue_id = %s
        FOR UPDATE
    """, (queue_id,))
    row = cur.fetchone()
    if not row:
        return None, "Queue row not found"
    if row.get("status") != "added":
        return None, "Only added queue rows can be moved or returned"
    if not row.get("target_upload_id") or not row.get("target_line_id"):
        return None, "Queue row is missing its linked container row"
    if not row.get("line_id") or not row.get("upload_id"):
        return None, "Linked container row no longer exists"
    if row.get("shipping_status") != "not_shipped":
        return None, "Cannot change a row in a container that is already shipping"
    if int(row.get("printed") or 0) == 1:
        return None, "Cannot change a row that has already been printed"
    if row.get("mixed_box_id"):
        return None, "Cannot change a row that is part of a mixed box"
    return row, None


def insert_container_line_from_queue_row(cur, queue_row, upload_id):
    items = _safe_int(queue_row.get("items")) or 0
    weight = _safe_float(queue_row.get("weight"))
    unitprice_eur = get_cheapest_purchase_unit_price(queue_row.get("idProductInfo"))
    total_price = round(items * unitprice_eur, 2) if unitprice_eur is not None else None
    total_weight = round((items * weight) / 1000.0, 2) if weight is not None else None
    cur.execute(
        "SELECT version_id FROM ProductInfo WHERE idProductInfo = %s LIMIT 1",
        (queue_row.get("idProductInfo"),),
    )
    product_defaults = cur.fetchone() or {}

    cur.execute("""
        INSERT INTO container_upload_lines (
            upload_id, idProductInfo, ASIN,
            productcode, name, SKU, FNSKU, LABELS,
            items, unitprice_eur, total_price,
            pallets, cartons, in_carton, in_carton_override,
            weight, total_weight,
            country, hs_code, version_id, palletletter, remarks,
            extra_json
        ) VALUES (
            %s, %s, %s,
            %s, %s, %s, %s, %s,
            %s, %s, %s,
            %s, %s, %s, %s,
            %s, %s,
            %s, %s, %s, %s, %s,
            %s
        )
    """, (
        upload_id, queue_row.get("idProductInfo"), queue_row.get("asin"),
        queue_row.get("modelnumber"), queue_row.get("product_title"), queue_row.get("sku"), queue_row.get("fnsku"), None,
        items, unitprice_eur, total_price,
        queue_row.get("pallets"), queue_row.get("cartons"), queue_row.get("in_carton"), 1,
        queue_row.get("weight"), total_weight,
        queue_row.get("country"), queue_row.get("hs_code"), product_defaults.get("version_id"), None, queue_row.get("notes"),
        json.dumps({"source": "container_product_queue", "queue_id": queue_row.get("queue_id")}),
    ))
    return cur.lastrowid
