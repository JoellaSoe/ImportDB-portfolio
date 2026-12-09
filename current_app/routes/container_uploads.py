"""Container spreadsheet uploads, container pages, and Excel exports."""

from datetime import datetime
from io import BytesIO
import json
import logging
import os

from flask import current_app, flash, jsonify, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
import pandas as pd
from werkzeug.datastructures import FileStorage
from werkzeug.utils import secure_filename

from container_data import (
    _safe_float, _safe_int, _safe_str, allowed_excel_upload, get_cheapest_purchase_unit_price,
    get_container_upload_lines_with_mixes, insert_line_pallets,
)
from container_reservations import reconcile_container_reservations, reconcile_container_reservations_tx
from container_stock import ContainerStockShortage
from db import execute_insert, fetch_all, fetch_one, get_db


@login_required
def frontpage_form():
    if request.method == 'POST':
        # Take the POSTed values from the table-button and redirect to GET,
        # so the user ends up on the existing form page.
        params = {
            'asin': request.form.get('asin', '').strip(),
            'fnsku': request.form.get('fnsku', '').strip(),
            'mix_sku': request.form.get('mix_sku', '').strip(),
            'pallet_letters': request.form.get('pallet_letters', '').strip(),
            'dozen_per_pallet': request.form.get('dozen_per_pallet', '').strip(),
            'total_boxes_override': request.form.get('total_boxes_override', '').strip(),
            'container': request.form.get('container', '').strip(),
            'amount': request.form.get('amount', '').strip(),
        }
        # Drop empties so the URL stays clean
        params = {k: v for k, v in params.items() if v}

        return redirect(url_for('frontpage_form', **params))

    return render_template('frontpage_form.html')


@login_required
def container_import():
    """
    POST: upload xlsx -> insert upload header + line rows linked to ProductInfo by ASIN
    GET:  show latest uploads as JSON (easy to wire into a page later)
    """
    logging.debug("container_import called, method=%s", request.method)

    if request.method == "GET":
        uploads = fetch_all("""
            SELECT upload_id, original_name, reference_number, stored_name, uploaded_by, uploaded_at
            FROM container_uploads
            ORDER BY upload_id DESC
            LIMIT 25
        """)
        logging.debug("DB: fetched %d uploads", len(uploads or []))
        return jsonify({"ok": True, "uploads": uploads})

    conn = get_db()
    if conn is None:
        return jsonify({"ok": False, "error": "Database niet beschikbaar"}), 500
    conn.autocommit = False
    cur = conn.cursor(dictionary=True)
    cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
    # Keep imported lines and their stock reservations in one transaction.
    def execute_insert(query, params=None):
        cur.execute(query, params)
        return cur.lastrowid
    def execute_query(query, params=None):
        cur.execute(query, params)
        return True
    try:
        # ---- POST (file upload) ----
        if "file" not in request.files:
            logging.debug("No file in request.files: %s", request.files)
            return jsonify({"ok": False, "error": "Geen bestand ontvangen"}), 400

        f: FileStorage = request.files["file"]
        logging.debug("Received file: filename=%s content_type=%s",
                  f.filename, f.content_type)
        if not f or not f.filename:
            return jsonify({"ok": False, "error": "Geen bestand geselecteerd"}), 400
        if not allowed_excel_upload(f):
            logging.debug("Rejected Excel upload: filename=%s content_type=%s", f.filename, f.mimetype)
            return jsonify({"ok": False, "error": "Alleen .xlsx- en .xls-bestanden zijn toegestaan"}), 400

        # store file (optional but nice for auditing)
        ts = datetime.now().strftime("%Y%m%d%H%M%S")
        stored_name = secure_filename(f"{ts}_{f.filename}")
        upload_dir = os.path.join(current_app.static_folder, "uploads", "container_imports")
        os.makedirs(upload_dir, exist_ok=True)
        stored_path = os.path.join(upload_dir, stored_name)
        logging.debug("Saving upload to %s", stored_path)
        f.save(stored_path)
        logging.debug("File saved successfully")

        # read excel
        try:
            logging.debug("Reading Excel file with pandas: %s", stored_path)
            df = pd.read_excel(stored_path, dtype={"HS code": str})
            logging.debug("Excel read OK: rows=%d cols=%d", df.shape[0], df.shape[1])
            logging.debug("Excel columns: %s", list(df.columns))
        except Exception as e:
            logging.exception("Failed to read Excel file")
            return jsonify({"ok": False, "error": f"Failed reading Excel: {str(e)}"}), 400

        # normalize columns (your sample sheet uses these exact headers)
        # We’ll accept slight variations/spaces and map them.
        col_map = {
            "productcode": "productcode",
            "name": "name",
            "SKU": "SKU",
            "ASIN": "ASIN",
            "FNSKU": "FNSKU",
            "LABELS": "LABELS",
            "x items": "items",
            "unitprice EUR": "unitprice_eur",
            "total price": "total_price",
            "x pallet ": "pallets",
            "x cartons": "cartons",
            "X in carton": "in_carton",
            "weight in pounds": "weight",
            "weight in grams": "weight",
            "total weight": "total_weight",
            "total weight in kg": "total_weight",
            "country": "country",
            "HS code": "hs_code",
            "version_id": "version_id",
            "VersionId": "version_id",
            "Version ID": "version_id",
            "palletletter": "palletletter",
            "REMARKS": "remarks",
        }

        # best-effort rename: strip spaces in df cols to match keys above
        df_cols_original = list(df.columns)
        df.columns = [str(c) for c in df.columns]
        # Keep original names; we’ll reference by exact header as in file where possible.

        # Must have ASIN
        if "ASIN" not in df.columns:
            return jsonify({"ok": False, "error": "Het Excel-bestand moet een kolom ASIN bevatten"}), 400

        # collect ASINs
        logging.debug("Extracting ASINs")
        asins = []
        for v in df["ASIN"].tolist():
            a = _safe_str(v)
            if a:
                asins.append(a)
        asins = sorted(set(asins))
        logging.debug("Found %d unique ASINs", len(asins))

        if not asins:
            return jsonify({"ok": False, "error": "Geen ASIN’s gevonden in het bestand"}), 400

        # lookup ProductInfo ids
        placeholders = ",".join(["%s"] * len(asins))
        logging.debug("Looking up ProductInfo for ASINs")
        logging.debug("ASIN list: %s", asins)
        prod_rows = fetch_all(
            f"""
            SELECT idProductInfo, ASIN, ASIN_US, usa_carton, Modelnumber, version_id
            FROM active_products
            WHERE ASIN IN ({placeholders})
            OR ASIN_US IN ({placeholders})
            """,
            tuple(asins + asins),
        )
        asin_to_modelnumber = {}
        asin_to_pid = {}
        asin_to_usa_carton = {}
        asin_to_version_id = {}

        for r in (prod_rows or []):
            pid = r["idProductInfo"]

            a_main = (r.get("ASIN") or "").strip().upper()
            a_us   = (r.get("ASIN_US") or "").strip().upper()
            model  = (r.get("Modelnumber") or "").strip()
            version_id = _safe_str(r.get("version_id"))

            if a_main:
                asin_to_pid[a_main] = pid
                asin_to_usa_carton[a_main] = r.get("usa_carton")
                asin_to_modelnumber[a_main] = model
                asin_to_version_id[a_main] = version_id

            if a_us:
                asin_to_pid[a_us] = pid
                asin_to_usa_carton[a_us] = r.get("usa_carton")
                asin_to_modelnumber[a_us] = model
                asin_to_version_id[a_us] = version_id
        logging.debug("ProductInfo rows returned: %d", len(prod_rows or []))
        logging.debug("ASIN → ProductInfo map: %s", asin_to_pid)

        missing_asins = [a for a in asins if a not in asin_to_pid]

        # create upload header
        upload_id = execute_insert(
            """
            INSERT INTO container_uploads (original_name, stored_name, uploaded_by)
            VALUES (%s, %s, %s)
            """,
            (f.filename, stored_name, getattr(current_user, "username", None)),
        )
        logging.debug("DB: upload header insert returned upload_id=%s", upload_id)

        if not upload_id:
            logging.error("DB: upload header insert returned falsy upload_id=%r", upload_id)
            return jsonify({"ok": False, "error": "Container opslaan mislukt"}), 500

        inserted = 0
        skipped_missing = 0
        inserted_product_ids = set()

        # insert lines
        for _, row in df.iterrows():
            logging.debug("Processing row %d", _)
            asin = _safe_str(row.get("ASIN"))
            if not asin:
                logging.debug("Row %d skipped: missing ASIN", _)
                continue

            pid = asin_to_pid.get(asin)
            if not pid:
                logging.debug("Row %d skipped: ASIN %s not found in ProductInfo", _, asin)
                skipped_missing += 1
                continue  # cannot insert due to FK

            # gather extras (unknown/unnamed columns) into JSON
            extra = {}
            for c in df_cols_original:
                if str(c) in col_map:
                    continue
                val = row.get(c)
                if val is None or (isinstance(val, float) and pd.isna(val)):
                    continue
                extra[str(c)] = str(val)

            excel_in_carton = _safe_int(row.get("X in carton"))

            # normalize product usa_carton (could be None)
            product_usa_carton = asin_to_usa_carton.get(asin)
            try:
                if product_usa_carton is not None:
                    product_usa_carton = int(product_usa_carton)
            except Exception:
                product_usa_carton = None
            hs = _safe_str(row.get("HS code"))
            if hs and hs.endswith(".0"):
                hs = hs[:-2]

            cartons = _safe_str(row.get("x cartons"))
            if cartons and cartons.endswith(".0"):
                cartons = cartons[:-2]

            version_id = (
                _safe_str(row.get("version_id"))
                or _safe_str(row.get("VersionId"))
                or _safe_str(row.get("Version ID"))
                or asin_to_version_id.get(asin)
            )

            # Rule:
            # - If ProductInfo.usa_carton exists => use it (ignore Excel)
            # - Else if Excel has a value => write it into ProductInfo.usa_carton and use it
            if product_usa_carton is not None:
                final_in_carton = product_usa_carton
            else:
                final_in_carton = excel_in_carton
                if excel_in_carton is not None:
                    # write into ProductInfo.usa_carton once (safe even if repeated)
                    execute_query(
                        "UPDATE ProductInfo SET usa_carton=%s WHERE idProductInfo=%s AND (usa_carton IS NULL OR usa_carton='')",
                        (excel_in_carton, pid),
                    )
                    # keep local cache consistent for next rows with same ASIN
                    asin_to_usa_carton[asin] = excel_in_carton

            excel_productcode = _safe_str(row.get("productcode"))
            product_modelnumber = asin_to_modelnumber.get(asin)

            if product_modelnumber:
                final_modelnumber = product_modelnumber
            else:
                final_modelnumber = excel_productcode
                if excel_productcode:
                    execute_query(
                        """
                        UPDATE ProductInfo
                        SET Modelnumber=%s
                        WHERE idProductInfo=%s
                        AND (Modelnumber IS NULL OR TRIM(Modelnumber) = '')
                        """,
                        (excel_productcode, pid),
                    )
                    asin_to_modelnumber[asin] = excel_productcode

            items = _safe_int(row.get("x items"))
            unitprice_eur = _safe_float(row.get("unitprice EUR"))
            if unitprice_eur is None:
                unitprice_eur = get_cheapest_purchase_unit_price(pid)
            total_price = _safe_float(row.get("total price"))
            if total_price is None and items is not None and unitprice_eur is not None:
                total_price = round(items * unitprice_eur, 2)

            payload = {
                "upload_id": upload_id,
                "idProductInfo": pid,
                "ASIN": asin,
                "productcode": final_modelnumber,
                "name": _safe_str(row.get("name")),
                "SKU": _safe_str(row.get("SKU")),
                "FNSKU": _safe_str(row.get("FNSKU")),
                "LABELS": _safe_str(row.get("LABELS")),
                "items": items,
                "unitprice_eur": unitprice_eur,
                "total_price": total_price,
                "pallets": _safe_str(row.get("x pallet ")),
                "cartons": cartons,
                "in_carton": final_in_carton,
                "weight": None,
                "total_weight": None,
                "country": _safe_str(row.get("country")),
                "hs_code": hs,
                "version_id": version_id,
                "palletletter": _safe_str(row.get("palletletter")),
                "remarks": _safe_str(row.get("REMARKS")),
                "extra_json": json.dumps(extra) if extra else None,
            }

            line_id = execute_insert(
                """
                INSERT INTO container_upload_lines (
                upload_id, idProductInfo, ASIN,
                productcode, name, SKU, FNSKU, LABELS,
                items, unitprice_eur, total_price,
                pallets, cartons, in_carton,
                weight, total_weight,
                country, hs_code, version_id, palletletter, remarks,
                extra_json
                ) VALUES (
                %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s,
                %s, %s, %s,
                %s, %s,
                %s, %s, %s, %s, %s,
                %s
                )
                """,
                (
                    payload["upload_id"], payload["idProductInfo"], payload["ASIN"],
                    payload["productcode"], payload["name"], payload["SKU"], payload["FNSKU"], payload["LABELS"],
                    payload["items"], payload["unitprice_eur"], payload["total_price"],
                    payload["pallets"], payload["cartons"], payload["in_carton"],
                    payload["weight"], payload["total_weight"],
                    payload["country"], payload["hs_code"], payload["version_id"], payload["palletletter"], payload["remarks"],
                    payload["extra_json"],
                ),
            )
            if not line_id:
                logging.error("DB: line insert failed for ASIN=%s row=%s", asin, _)
                continue

            inserted += 1
            inserted_product_ids.add(int(pid))


            try:
                if line_id:
                    insert_line_pallets(
                        cur,
                        line_id_local=int(line_id),
                        upload_id_local=int(upload_id),
                        pallets_cell=payload.get("palletletter"),
                    )
            except Exception:
                logging.exception(
                    "Failed pallet insert (upload_id=%s, line_id=%s)",
                    upload_id,
                    line_id,
                )


        reservation_changes = reconcile_container_reservations_tx(
            cur,
            inserted_product_ids,
            reason=f"Reserved inventory for container upload {upload_id}",
            context={"upload_id": int(upload_id), "operation": "container_import"},
            allow_shortage=request.form.get("confirm_importtoys_shortage") == "true",
        )

        conn.commit()
        return jsonify({
            "ok": True,
            "upload_id": upload_id,
            "stored_name": stored_name,
            "inserted": inserted,
            "skipped_missing_productinfo": skipped_missing,
            "missing_asins": missing_asins,
            "has_warnings": bool(missing_asins),
            "reservation_changes": reservation_changes,
        })

    except ContainerStockShortage as exc:
        conn.rollback()
        return jsonify(exc.payload()), 409
    except Exception:
        conn.rollback()
        logging.exception("Failed importing container")
        return jsonify({"ok": False, "error": "Container importeren mislukt"}), 500
    finally:
        conn.rollback()
        cur.close()
        conn.autocommit = True


@login_required
def container_import_view(upload_id: int):
    """
    Return the imported lines for a given upload_id.
    """

    reconcile_container_reservations(
        reason="Synchronized active USA container reservations",
        context={"upload_id": int(upload_id), "operation": "container_view"},
    )
    header = fetch_one("""
        SELECT upload_id, original_name, reference_number, stored_name, uploaded_by, uploaded_at
        FROM container_uploads
        WHERE upload_id = %s
    """, (upload_id,))
    if not header:
        return jsonify({"ok": False, "error": "Container niet gevonden"}), 404

    lines = get_container_upload_lines_with_mixes(upload_id)

    return jsonify({"ok": True, "upload": header, "lines": lines})


@login_required
def container_import_ui():
    reconcile_container_reservations(
        reason="Synchronized active USA container reservations",
        context={"operation": "container_list"},
    )
    q = (request.args.get("q") or "").strip()
    params = []
    where_sql = ""
    limit_sql = "LIMIT 50"

    if q:
        like = f"%{q}%"
        where_sql = """
            WHERE (
              EXISTS (
                SELECT 1
                FROM container_upload_lines l
                WHERE l.upload_id = cu.upload_id
                  AND (
                    l.ASIN LIKE %s
                    OR l.SKU LIKE %s
                    OR l.FNSKU LIKE %s
                  )
              )
              OR EXISTS (
                SELECT 1
                FROM container_mixed_boxes m
                WHERE m.upload_id = cu.upload_id
                  AND m.mix_sku LIKE %s
              )
              OR cu.reference_number LIKE %s
            )
        """
        params.extend([like, like, like, like, like])
        limit_sql = "LIMIT 300"

    uploads = fetch_all(f"""
        SELECT
            cu.upload_id,
            cu.original_name,
            cu.reference_number,
            cu.stored_name,
            cu.uploaded_by,
            cu.uploaded_at,
            cu.shipping_status,
            CASE
                WHEN %s = '' THEN NULL
                ELSE (
                    SELECT COUNT(*)
                    FROM container_upload_lines l
                    WHERE l.upload_id = cu.upload_id
                      AND (
                        l.ASIN LIKE %s
                        OR l.SKU LIKE %s
                        OR l.FNSKU LIKE %s
                      )
                )
                + (
                    SELECT COUNT(*)
                    FROM container_mixed_boxes m
                    WHERE m.upload_id = cu.upload_id
                      AND m.mix_sku LIKE %s
                )
                + CASE WHEN cu.reference_number LIKE %s THEN 1 ELSE 0 END
            END AS matching_lines
        FROM container_uploads cu
        {where_sql}
        ORDER BY cu.upload_id DESC
        {limit_sql}
    """, tuple([q, f"%{q}%", f"%{q}%", f"%{q}%", f"%{q}%", f"%{q}%"] + params))
    return render_template("container_import_uploads.html", uploads=uploads, q=q)


@login_required
def container_import_ui_view(upload_id: int):
    reconcile_container_reservations(
        reason="Synchronized active USA container reservations",
        context={"upload_id": int(upload_id), "operation": "container_view"},
    )
    upload = fetch_one("""
        SELECT upload_id, original_name, reference_number, stored_name, uploaded_by, uploaded_at, shipping_status
        FROM container_uploads
        WHERE upload_id = %s
    """, (upload_id,))

    if not upload:
        flash("Upload not found.", "error")
        return redirect(url_for("container_import_ui"))

    return render_template("container_import_view.html", upload=upload)


@login_required
def container_import_export_excel(upload_id: int):
    upload = fetch_one("""
        SELECT upload_id, original_name, reference_number
        FROM container_uploads
        WHERE upload_id = %s
    """, (upload_id,))

    if not upload:
        return jsonify({"ok": False, "error": "Container niet gevonden"}), 404

    lines = get_container_upload_lines_with_mixes(upload_id)

    wb = Workbook()
    ws = wb.active
    ws.title = "Container Export"

    headers = [
        "productcode",
        "name",
        "SKU",
        "ASIN",
        "FNSKU",
        "LABELS",
        "x items",
        "unitprice EUR",
        "total price",
        "x pallet",
        "x cartons",
        "X in carton",
        "weight in grams",
        "total weight in kg",
        "country",
        "HS code",
        "version_id",
        "palletletter",
    ]

    ws.append(headers)

    for cell in ws[1]:
        cell.font = Font(bold=True)

    for line in (lines or []):
        items = _safe_int(line.get("items"))
        unitprice = _safe_float(line.get("unitprice_eur"))
        total_price = _safe_float(line.get("total_price"))

        if total_price is None and items is not None and unitprice is not None:
            total_price = round(items * unitprice, 2)

        weight_grams = _safe_float(line.get("weight"))

        total_weight = _safe_float(line.get("total_weight"))
        if total_weight is None and items is not None and weight_grams is not None:
            total_weight = round((items * weight_grams) / 1000, 3)

        in_carton = _safe_int(line.get("in_carton"))

        x_pallet = _safe_str(line.get("pallets"))
        if not x_pallet:
            x_pallet = _safe_str(line.get("pallet_summary"))

        country = _safe_str(line.get("product_country")) or _safe_str(line.get("line_country")) or _safe_str(line.get("country"))
        hs_code = _safe_str(line.get("hs_code"))
        if hs_code and hs_code.endswith(".0"):
            hs_code = hs_code[:-2]

        row = [
            _safe_str(line.get("productcode")) or "",
            _safe_str(line.get("ProductTitle")) or _safe_str(line.get("name")) or "",
            _safe_str(line.get("SKU")) or "",
            _safe_str(line.get("ASIN")) or "",
            _safe_str(line.get("FNSKU")) or "",
            _safe_str(line.get("LABELS")) or "",
            items if items is not None else "",
            unitprice if unitprice is not None else "",
            total_price if total_price is not None else "",
            x_pallet or "",
            _safe_int(line.get("cartons")) if _safe_int(line.get("cartons")) is not None else "",
            in_carton if in_carton is not None else "",
            weight_grams if weight_grams is not None else "",
            total_weight if total_weight is not None else "",
            country or "",
            hs_code or "",
            _safe_str(line.get("version_id")) or "",
            _safe_str(line.get("palletletter")) or "",
        ]

        ws.append(row)

    widths = {
        1: 18,
        2: 50,
        3: 18,
        4: 14,
        5: 14,
        6: 12,
        7: 10,
        8: 14,
        9: 14,
        10: 16,
        11: 12,
        12: 12,
        13: 16,
        14: 14,
        15: 14,
        16: 14,
        17: 14,
        18: 14,
    }

    for col_idx, width in widths.items():
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    output = BytesIO()
    wb.save(output)
    output.seek(0)

    filename = f"container_upload_{upload_id}.xlsx"

    return send_file(
        output,
        as_attachment=True,
        download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@login_required
def container_import_customs_summary(upload_id: int):
    upload = fetch_one("""
        SELECT upload_id, original_name, reference_number, stored_name, uploaded_by, uploaded_at
        FROM container_uploads
        WHERE upload_id = %s
    """, (upload_id,))
    if not upload:
        flash("Upload not found.", "error")
        return redirect(url_for("container_import_ui"))

    # Simple HS description lookup (replace later with DB table if you want)
    hs_lookup = {
        "95030010": "WHEELED TOYS AND DOLLS CARRIAGES",
        "95030021": "PLASTIC FIGURES",
        "95030029": "ACCESSORIES FOR DOLLS",
        "95030030": "ELECTRIC TRAINS",
        "95030035": "PLASTIC CONSTRUCTIONAL TOYS",
        "95030041": "STUFFED TOYS",
        "95030049": "PLASTIC FIGURES",
        "95030055": "TOY MUSICAL INSTRUMENT",
        "95030061": "WOODEN PUZZLE",
        "95030069": "NON-WOODEN PUZZLES",
        "95030070": "TOY SET OR OUTFITS",
        "95030075": "PLASTIC TOYS INCORPORATING A MOTOR",
        "95030079": "NON-PLASTIC TOYS INCORPORATING A MOTOR",
        "95030081": "!!!!!!!!!!!!!!! VERANDER HS CODE !!!!!!!!!!!!!!!!!!!!!!!",
        "95030085": "DIE CAST METAL MINIATURE CAR",
        "95030087": "INTERACTIVE EDUCATION TOY",
        "95030095": "PLASTIC TOYS",
        "95030099": "TOYS",
        "95049080": "BOARDGAME",
        "95044000": "CARDGAME",
        "49019900": "BOOK",
    }

    return render_template(
        "container_customs_summary.html",
        upload=upload,
        hs_lookup=hs_lookup
    )


@login_required
def container_import_customs_summary_export(upload_id: int):
    """
    Receives JSON: { rows:[{hs_code, description, country, qty, weight_kg, value_eur}, ...],
                     totals:{qty, weight_kg, value_eur},
                     meta:{pallets_total, net_weight_kg, gross_weight_kg, cartons} }
    Returns .xlsx.
    """
    payload = request.get_json(silent=True) or {}
    rows = payload.get("rows") or []
    totals = payload.get("totals") or {}
    meta = payload.get("meta") or {}

    # Basic sanity
    if not isinstance(rows, list):
        return jsonify({"ok": False, "error": "Ongeldige regelgegevens"}), 400

    wb = Workbook()
    ws = wb.active
    ws.title = "Customs Summary"

    # Styles
    header_fill = PatternFill("solid", fgColor="D9D9D9")
    bold = Font(bold=True)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left = Alignment(horizontal="left", vertical="center", wrap_text=True)
    right = Alignment(horizontal="right", vertical="center")
    thin = Side(style="thin", color="000000")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    # Column headers (match your screenshot/table)
    cols = [
        ("HS code", 14),
        ("Detailed Description of Goods", 34),
        ("Country of origin", 18),
        ("Qty.", 10),
        ("Gross Weight (kg)", 18),
        ("Value (EUR)", 16),
    ]

    ws.append([c[0] for c in cols])
    for i, (_, w) in enumerate(cols, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w

    # Header row styling
    for cell in ws[1]:
        cell.font = bold
        cell.fill = header_fill
        cell.alignment = center
        cell.border = border

    def _to_int(v):
        try:
            if v is None or v == "":
                return 0
            return int(float(str(v).replace(",", ".")))
        except Exception:
            return 0

    def _to_float(v):
        try:
            if v is None or v == "":
                return 0.0
            return float(str(v).replace(",", "."))
        except Exception:
            return 0.0

    # Data rows
    for r in rows:
        hs = (r.get("hs_code") or "").strip()
        desc = (r.get("description") or "").strip()
        country = (r.get("country") or "").strip()
        qty = _to_int(r.get("qty"))
        weight_kg = _to_float(r.get("weight_kg"))
        value_eur = _to_float(r.get("value_eur"))

        ws.append([hs, desc, country, qty, weight_kg, value_eur])

    # Style data rows
    for row in ws.iter_rows(min_row=2, max_row=ws.max_row, min_col=1, max_col=6):
        for j, cell in enumerate(row, start=1):
            cell.border = border
            if j in (1, 2, 3):
                cell.alignment = left
            elif j == 4:
                cell.alignment = right
            else:
                cell.alignment = right

    # Totals row (blank row + totals line)
    ws.append([])
    total_row_idx = ws.max_row + 1
    ws.append(["", "", "Total:", _to_int(totals.get("qty")), _to_float(totals.get("weight_kg")), _to_float(totals.get("value_eur"))])

    for cell in ws[total_row_idx]:
        cell.border = border
        cell.font = bold
        cell.alignment = right
        cell.fill = header_fill

    # Meta block (optional, like your bottom-right block)
    ws.append([])
    ws.append(["", "", "", "", "net weight kg", _to_float(meta.get("net_weight_kg"))])
    ws.append(["", "", "", "", "gross weight kg", _to_float(meta.get("gross_weight_kg"))])
    ws.append(["", "", "", "", "cartons", _to_int(meta.get("cartons"))])
    ws.append(["", "", "", "", "pallets total", _to_int(meta.get("pallets_total"))])

    # Make meta labels bold-ish
    for r in range(ws.max_row - 3, ws.max_row + 1):
        ws.cell(row=r, column=5).font = bold
        ws.cell(row=r, column=5).alignment = left
        ws.cell(row=r, column=6).alignment = right

    # Output
    bio = BytesIO()
    wb.save(bio)
    bio.seek(0)

    filename = f"customs_summary_upload_{upload_id}.xlsx"
    return send_file(
        bio,
        as_attachment=True,
        download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )


@login_required
def container_import_ui_create_empty():
    data = request.get_json(silent=True) or request.form
    container_name = _safe_str(data.get("name") or data.get("original_name"))
    if not container_name:
        return jsonify({"ok": False, "error": "Vul een containernaam in"}), 400
    if len(container_name) > 255:
        return jsonify({"ok": False, "error": "De containernaam mag maximaal 255 tekens bevatten"}), 400

    ts = datetime.now().strftime("%Y%m%d%H%M%S")
    synthetic_name = f"manual_{ts}.xlsx"

    upload_id = execute_insert(
        """
        INSERT INTO container_uploads (original_name, stored_name, uploaded_by)
        VALUES (%s, %s, %s)
        """,
        (container_name, synthetic_name, getattr(current_user, "username", None)),
    )

    if not upload_id:
        return jsonify({"ok": False, "error": "Container maken mislukt"}), 500

    return jsonify({
        "ok": True,
        "upload_id": int(upload_id),
        "original_name": container_name,
    })


@login_required
def container_import_delete_upload(upload_id: int):
    """
    Delete a whole container upload + all related rows.
    Safety: only allow delete when shipping_status = not_shipped
    and no lines are printed (inventory already moved).
    """
    conn = get_db()
    if conn is None:
        return jsonify({"ok": False, "error": "Database niet beschikbaar"}), 500

    try:
        conn.autocommit = False
        cur = conn.cursor(dictionary=True)

        # Lock upload row
        cur.execute("""
            SELECT upload_id, shipping_status
            FROM container_uploads
            WHERE upload_id=%s
            FOR UPDATE
        """, (upload_id,))
        up = cur.fetchone()
        if not up:
            conn.rollback()
            return jsonify({"ok": False, "error": "Container niet gevonden"}), 404

        status = (up.get("shipping_status") or "not_shipped")
        if status != "not_shipped":
            conn.rollback()
            return jsonify({"ok": False, "error": "Een verzonden container kan niet worden verwijderd"}), 409

        # Block delete if any line is printed (inventory may have moved)
        cur.execute("""
            SELECT COUNT(*) AS c
            FROM container_upload_lines
            WHERE upload_id=%s AND COALESCE(printed,0)=1
            FOR UPDATE
        """, (upload_id,))
        printed_count = int((cur.fetchone() or {}).get("c") or 0)
        if printed_count > 0:
            conn.rollback()
            return jsonify({"ok": False, "error": "Container kan niet worden verwijderd: een of meer regels zijn geprint"}), 409

        cur.execute(
            "SELECT idProductInfo FROM container_upload_lines WHERE upload_id=%s FOR UPDATE",
            (upload_id,),
        )
        affected_product_ids = [row.get("idProductInfo") for row in (cur.fetchall() or [])]

        # Delete pallets allocations linked via lines
        cur.execute("""
            DELETE ulp
            FROM container_upload_line_pallets ulp
            JOIN container_upload_lines l ON l.line_id = ulp.line_id
            WHERE l.upload_id = %s
        """, (upload_id,))

        # Delete lines
        cur.execute("DELETE FROM container_upload_lines WHERE upload_id=%s", (upload_id,))

        # Delete pallet codes for this upload (now safe; allocations gone)
        cur.execute("DELETE FROM container_pallets WHERE upload_id=%s", (upload_id,))

        # Delete mixed-box headers for this upload
        cur.execute("DELETE FROM container_mixed_boxes WHERE upload_id=%s", (upload_id,))

        # Delete upload header
        cur.execute("DELETE FROM container_uploads WHERE upload_id=%s", (upload_id,))

        reconcile_container_reservations_tx(
            cur,
            affected_product_ids,
            reason=f"Released reservations after deleting container {upload_id}",
            context={"upload_id": upload_id, "operation": "delete_container"},
        )

        conn.commit()
        return jsonify({"ok": True}), 200

    except Exception as e:
        conn.rollback()
        logging.exception("Failed deleting upload_id=%s", upload_id)
        return jsonify({"ok": False, "error": str(e)}), 400

    finally:
        try:
            conn.autocommit = True
            cur.close()
            conn.close()
        except Exception:
            pass


@login_required
def container_import_update_stored_name(upload_id: int):
    """
    Update container_uploads.stored_name.
    NOTE: this does NOT rename the file on disk (optional extra step).
    """

    data = request.get_json(silent=True) or {}
    new_name = (data.get("stored_name") or "").strip()

    if not new_name:
        return jsonify({"ok": False, "error": "Vul een naam in"}), 400

    # basic safety: avoid path traversal / slashes
    if "/" in new_name or "\\" in new_name:
        return jsonify({"ok": False, "error": "Ongeldige naam"}), 400

    conn = get_db()
    if conn is None:
        return jsonify({"ok": False, "error": "Database niet beschikbaar"}), 500

    try:
        cur = conn.cursor(dictionary=True)

        cur.execute("""
            UPDATE container_uploads
            SET original_name=%s
            WHERE upload_id=%s
        """, (new_name, upload_id))

        if cur.rowcount < 1:
            return jsonify({"ok": False, "error": "Container niet gevonden"}), 404

        conn.commit()
        return jsonify({"ok": True, "stored_name": new_name}), 200

    except Exception as e:
        conn.rollback()
        logging.exception("Failed updating stored_name upload_id=%s", upload_id)
        return jsonify({"ok": False, "error": str(e)}), 400
    finally:
        try:
            cur.close()
            conn.close()
        except Exception:
            pass


@login_required
def container_import_update_reference_number(upload_id: int):
    data = request.get_json(silent=True) or {}
    reference_number = (data.get("reference_number") or "").strip()

    if "/" in reference_number or "\\" in reference_number:
        return jsonify({"ok": False, "error": "Ongeldig referentienummer"}), 400

    conn = get_db()
    if conn is None:
        return jsonify({"ok": False, "error": "Database niet beschikbaar"}), 500

    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            """
            UPDATE container_uploads
            SET reference_number = %s
            WHERE upload_id = %s
            """,
            (reference_number or None, upload_id),
        )

        if cur.rowcount < 1:
            return jsonify({"ok": False, "error": "Container niet gevonden"}), 404

        conn.commit()
        return jsonify({"ok": True, "reference_number": reference_number}), 200

    except Exception as e:
        conn.rollback()
        logging.exception("Failed updating reference_number upload_id=%s", upload_id)
        return jsonify({"ok": False, "error": str(e)}), 400
    finally:
        try:
            cur.close()
            conn.close()
        except Exception:
            pass
