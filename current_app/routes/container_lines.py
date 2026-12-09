"""Container line changes, mixed cartons, and shipping status transitions."""

import logging

from flask import jsonify, request
from flask_login import current_user, login_required

from container_data import (
    _safe_int, _safe_str, get_cheapest_purchase_unit_price, get_container_upload_lines_with_mixes,
    normalize_mixed_box_palletletter, parse_pallet_cartons,
)
from container_reservations import reconcile_container_reservations_tx
from container_stock import ContainerStockShortage
from db import execute_insert, fetch_all, fetch_one, get_db
from inventory_audit import log_audit_tx
from product_inventory import lock_product_inventory_tx, product_inventory_snapshot


def _fetch_mixed_box_children_for_update(cur, upload_id, mixed_box_id):
    cur.execute("""
        SELECT mixed_box_id, upload_id, mix_sku, palletletter, cartons, COALESCE(printed, 0) AS printed
        FROM container_mixed_boxes
        WHERE mixed_box_id=%s AND upload_id=%s
        FOR UPDATE
    """, (mixed_box_id, upload_id))
    mix = cur.fetchone()
    if not mix:
        return None, []

    cur.execute("""
        SELECT
            l.line_id,
            l.idProductInfo,
            l.ASIN,
            l.FNSKU,
            COALESCE(l.items, 0) AS items,
            COALESCE(l.printed, 0) AS printed,
            COALESCE(p.inventory_multiplier, 1) AS inventory_multiplier,
            p.ProductTitle
        FROM container_upload_lines l
        LEFT JOIN ProductInfo p ON p.idProductInfo = l.idProductInfo
        WHERE l.upload_id=%s AND l.mixed_box_id=%s
        ORDER BY COALESCE(l.mixed_child_sort, 999999), l.line_id
        FOR UPDATE
    """, (upload_id, mixed_box_id))
    return mix, cur.fetchall() or []


@login_required
def container_import_update_status(upload_id: int):
    new_status = request.form.get("shipping_status")
    logging.info(f'new status: {new_status}')
    force = request.form.get("force")  # None | "clamp"

    if new_status not in ("not_shipped", "outbound", "arrived_global"):
        return jsonify({"ok": False, "error": "Ongeldige verzendstatus"}), 400

    conn = get_db()
    if conn is None:
        return jsonify({"ok": False, "error": "Database niet beschikbaar"}), 500

    try:
        conn.autocommit = False
        cur = conn.cursor(dictionary=True)

        # Lock upload row
        cur.execute("""
            SELECT shipping_status
            FROM container_uploads
            WHERE upload_id = %s
            FOR UPDATE
        """, (upload_id,))
        upload = cur.fetchone()
        if not upload:
            raise ValueError("Upload not found")

        old_status = upload["shipping_status"]

        allowed = {
            "not_shipped": {"outbound"},
            "outbound": {"arrived_global"},
            "arrived_global": set(),
        }
        if new_status == old_status:
            conn.rollback()
            return jsonify({"ok": True, "message": "No change"}), 200
        if new_status not in allowed.get(old_status, set()):
            raise ValueError(f"Invalid transition {old_status} → {new_status}")

        # Aggregate qty by idProductInfo (and keep ASIN + title for warnings)
        cur.execute("""
            SELECT
                l.line_id,
                l.idProductInfo,
                l.ASIN,
                CASE
                    WHEN l.mixed_box_id IS NOT NULL THEN COALESCE(l.items, 0) * COALESCE(m.cartons, 0)
                    ELSE COALESCE(l.items, 0)
                END AS qty,
                COALESCE(l.printed, 0) AS printed,
                l.mixed_box_id,
                m.mix_sku,
                p.ProductTitle,
                COALESCE(p.inventory_multiplier, 1) AS inventory_multiplier
            FROM container_upload_lines l
            LEFT JOIN ProductInfo p ON p.idProductInfo = l.idProductInfo
            LEFT JOIN container_mixed_boxes m ON m.mixed_box_id = l.mixed_box_id
            WHERE l.upload_id = %s
            FOR UPDATE
        """, (upload_id,))
        rows = cur.fetchall()

        # ✅ Gate: not_shipped -> outbound only if every non-zero line is printed
        if old_status == "not_shipped" and new_status == "outbound":
            not_printed = []
            for r in rows:
                if int(r.get("qty") or 0) <= 0:
                    continue
                if int(r.get("printed") or 0) != 1:
                    not_printed.append({
                        "line_id": r.get("line_id"),
                        "idProductInfo": r.get("idProductInfo"),
                        "ASIN": r.get("ASIN"),
                        "ProductTitle": r.get("ProductTitle"),
                    })
            logging.info(f"Printed: {not_printed}")
            if not_printed:
                conn.rollback()
                return jsonify({
                    "ok": False,
                    "code": "NOT_ALL_PRINTED",
                    "error": "Nog niet alle producten zijn geprint.",
                    "old_status": old_status,
                    "new_status": new_status,
                    "items": not_printed
                }), 409


        qty_by_pid = {}
        meta_by_pid = {}

        for r in rows:
            pid = r["idProductInfo"]
            qty_products = int(r["qty"] or 0)

            inventory_multiplier = int(r.get("inventory_multiplier") or 1)
            if inventory_multiplier < 1:
                inventory_multiplier = 1

            if qty_products <= 0:
                continue

            qty_by_pid[pid] = qty_by_pid.get(pid, 0) + qty_products
            meta_by_pid[pid] = {
                "ASIN": r.get("ASIN"),
                "ProductTitle": r.get("ProductTitle"),
                "products": qty_products,
                "inventory_multiplier": inventory_multiplier,
            }

        # Build insufficiency list
        insufficient = []
        for pid, ship_qty in qty_by_pid.items():
            product_inventory = lock_product_inventory_tx(cur, pid)
            if not product_inventory:
                insufficient.append({
                    "idProductInfo": pid,
                    **meta_by_pid.get(pid, {}),
                    "need": ship_qty,
                    "have": None,
                    "bucket": "Product inventory row missing"
                })
                continue

            source_bucket = (
                "printed_usa"
                if old_status == "not_shipped" and new_status == "outbound"
                else "outbound"
            )
            have = int(product_inventory.get(source_bucket) or 0)
            if have < ship_qty:
                insufficient.append({
                    "idProductInfo": pid,
                    **meta_by_pid.get(pid, {}),
                    "need": ship_qty,
                    "have": have,
                    "bucket": source_bucket,
                })

        # If problems and not forced, return warning payload (no changes)
        if insufficient and force != "clamp":
            conn.rollback()
            return jsonify({
                "ok": False,
                "code": "INSUFFICIENT_STOCK",
                "old_status": old_status,
                "new_status": new_status,
                "items": insufficient
            }), 409

        # Apply changes (clamping if force=clamp)
        for pid, ship_qty in qty_by_pid.items():
            product_inventory = lock_product_inventory_tx(cur, pid)
            if not product_inventory:
                # If forced, just skip missing inventory rows; else we'd have returned above
                continue

            if old_status == "not_shipped" and new_status == "outbound":
                have = int(product_inventory["printed_usa"] or 0)
                move_qty = ship_qty if force != "clamp" else max(0, min(ship_qty, have))

                before = product_inventory_snapshot(product_inventory)

                if move_qty > 0:
                    cur.execute("""
                        UPDATE ProductInventory
                        SET printed_usa = printed_usa - %s,
                            outbound    = outbound + %s
                        WHERE idProductInfo = %s
                    """, (move_qty, move_qty, pid))

                cur.execute("""
                    SELECT * FROM ProductInventory WHERE idProductInfo = %s
                """, (pid,))
                after = product_inventory_snapshot(cur.fetchone() or {})

                log_audit_tx(
                    cur,
                    table="ProductInventory",
                    action="PRODUCT_INVENTORY_SHIP_TO_OUTBOUND",
                    product_id=pid,
                    old_data=before,
                    new_data=after
                )


            elif old_status == "outbound" and new_status == "arrived_global":
                have = int(product_inventory["outbound"] or 0)
                move_qty = ship_qty if force != "clamp" else max(0, min(ship_qty, have))

                before = product_inventory_snapshot(product_inventory)

                if move_qty > 0:
                    cur.execute("""
                        UPDATE ProductInventory
                        SET outbound  = outbound - %s,
                            GlobalUSA = GlobalUSA + %s
                        WHERE idProductInfo = %s
                    """, (move_qty, move_qty, pid))

                cur.execute("""
                    SELECT * FROM ProductInventory WHERE idProductInfo = %s
                """, (pid,))
                after = product_inventory_snapshot(cur.fetchone() or {})

                log_audit_tx(
                    cur,
                    table="ProductInventory",
                    action="PRODUCT_INVENTORY_ARRIVE_GLOBALUSA",
                    product_id=pid,
                    old_data=before,
                    new_data=after
                )

        # Update status
        cur.execute("""
            UPDATE container_uploads
            SET shipping_status = %s,
                shipping_status_changed_at = NOW()
            WHERE upload_id = %s
        """, (new_status, upload_id))

        conn.commit()
        return jsonify({"ok": True, "old_status": old_status, "new_status": new_status}), 200

    except Exception as e:
        conn.rollback()
        logging.exception("Failed updating shipment status upload_id=%s", upload_id)
        return jsonify({"ok": False, "error": str(e)}), 400

    finally:
        try:
            conn.autocommit = True
            cur.close()
        except Exception:
            pass


@login_required
def container_import_update_line(upload_id: int, line_id: int):
    """
    Update editable fields on a container_upload_lines row.
    Also updates ProductInfo for: country, weight, and the default in_carton (usa_carton).
    The line's in_carton is always stored as a historical snapshot. The override
    flag only controls whether an in_carton edit also becomes the product default.
    Expects JSON body.
    """
    data = request.get_json(silent=True) or {}

    also_update_line = data.get("also_update_line", True)  # default True

    # Whitelist editable columns on the line table
    editable_line = {
        "productcode": "productcode",
        "ASIN": "ASIN",
        "SKU": "SKU",
        "FNSKU": "FNSKU",
        "items": "items",
        "cartons": "cartons",
        "in_carton": "in_carton",
        "in_carton_override": "in_carton_override",
        "weight": "weight",
        "total_weight": "total_weight",
        "unitprice_eur": "unitprice_eur",
        "country": "country",
        "hs_code": "hs_code",
        "version_id": "version_id",
        "remarks": "remarks",
        "palletletter": "palletletter",
    }

    # Fields that should update ProductInfo
    product_field_map = {
        "productcode": ("Modelnumber", "str"),
        "country": ("Country", "str"),
        "hs_code": ("HSCode", "str"),
        "version_id": ("version_id", "str"),
        "weight": ("Weight", "float"),
    }

    # Ensure the line belongs to this upload + get idProductInfo
    row = fetch_one(
        "SELECT line_id, upload_id, idProductInfo, palletletter, COALESCE(in_carton_override, 0) AS in_carton_override FROM container_upload_lines WHERE line_id=%s",
        (line_id,),
    )
    if not row or int(row["upload_id"]) != int(upload_id):
        return jsonify({"ok": False, "error": "Regel niet gevonden in deze container"}), 404

    def _norm_int(v):
        if v is None or v == "":
            return None
        try:
            return int(float(str(v).replace(",", ".")))
        except Exception:
            return None

    def _norm_float(v):
        if v is None or v == "":
            return None
        try:
            return float(str(v).replace(",", "."))
        except Exception:
            return None

    def _norm_str(v):
        if v is None:
            return None
        s = str(v).strip()
        return s if s != "" else None

    def _norm_bool_int(v):
        if isinstance(v, bool):
            return 1 if v else 0
        return 1 if str(v).strip().lower() in ("1", "true", "on", "yes") else 0

    # Build updates for ProductInfo (if relevant keys present)
    p_sets = []
    p_params = []
    p_cols = []
    for key, (pcol, kind) in product_field_map.items():
        if key not in data:
            continue

        raw = data.get(key)
        if kind == "int":
            v = _norm_int(raw)
        elif kind == "float":
            v = _norm_float(raw)
        else:
            v = _norm_str(raw)

        p_sets.append(f"{pcol}=%s")
        p_params.append(v)
        p_cols.append(pcol)

    # Build updates for container_upload_lines
    l_sets = []
    l_params = []
    for key, col in editable_line.items():
        if key not in data:
            continue

        if key in ("in_carton", "in_carton_override"):
            continue

        # If it's a product field and user disabled snapshotting to line table, skip writing it to lines
        if (key in product_field_map) and (not also_update_line):
            continue

        raw = data.get(key)

        if key in ("items", "in_carton"):
            v = _norm_int(raw)
        elif key in ("weight", "total_weight", "unitprice_eur"):
            v = _norm_float(raw)
        elif key in ("productcode", "ASIN", "SKU", "FNSKU", "cartons", "country", "hs_code", "remarks", "version_id", "palletletter"):
            v = _norm_str(raw)
        else:
            v = raw

        l_sets.append(f"{col}=%s")
        l_params.append(v)

    current_override = int(row.get("in_carton_override") or 0)
    final_override = _norm_bool_int(data.get("in_carton_override")) if "in_carton_override" in data else current_override

    if "in_carton_override" in data:
        l_sets.append("in_carton_override=%s")
        l_params.append(final_override)

    if "in_carton" in data:
        in_carton_value = _norm_int(data.get("in_carton"))
        # Every container line owns its historical carton quantity. Without an
        # override, the same value also becomes the default for future lines.
        l_sets.append("in_carton=%s")
        l_params.append(in_carton_value)
        if final_override == 0:
            p_sets.append("usa_carton=%s")
            p_params.append(in_carton_value)
            p_cols.append("usa_carton")

    # If nothing to do (no line updates, no product updates)
    if not l_sets and not p_sets and ("palletletter" not in data):
        return jsonify({"ok": True, "message": "No changes"}), 200

    conn = get_db()
    if conn is None:
        return jsonify({"ok": False, "error": "Database niet beschikbaar"}), 500

    # Recalculate computed fields for container_upload_lines
    #
    # We use the final values after this update:
    # - if the client sent a new value, use that
    # - otherwise use the current DB value
    current_line = fetch_one(
        """
        SELECT items, unitprice_eur, weight, total_weight, total_price
        FROM container_upload_lines
        WHERE line_id=%s
        """,
        (line_id,),
    ) or {}

    final_items = _norm_int(data.get("items")) if "items" in data else current_line.get("items")
    final_unitprice = _norm_float(data.get("unitprice_eur")) if "unitprice_eur" in data else current_line.get("unitprice_eur")
    final_weight_g = _norm_float(data.get("weight")) if "weight" in data else current_line.get("weight")

    # total_price = items * unitprice_eur
    if final_items is not None and final_unitprice is not None:
        calc_total_price = round(final_items * final_unitprice, 2)
    else:
        calc_total_price = None

    # total_weight = items * weight(g) / 1000
    if final_items is not None and final_weight_g is not None:
        calc_total_weight = round((final_items * final_weight_g) / 1000.0, 2)
    else:
        calc_total_weight = None

    # Only set computed fields if the user didn't explicitly provide total_weight.
    # total_price should always be computed server-side.
    l_sets.append("total_price=%s")
    l_params.append(calc_total_price)

    if "total_weight" not in data:
        l_sets.append("total_weight=%s")
        l_params.append(calc_total_weight)

    try:
        conn.autocommit = False
        cur = conn.cursor(dictionary=True)
        cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")

        # 1) Update ProductInfo if needed
        if p_sets:
            id_product = row.get("idProductInfo")
            if id_product:
                audit_cols = list(dict.fromkeys(p_cols))
                select_cols = ", ".join(audit_cols)
                cur.execute(
                    f"SELECT {select_cols} FROM ProductInfo WHERE idProductInfo=%s FOR UPDATE",
                    (id_product,),
                )
                product_before = cur.fetchone() or {}

                cur.execute(
                    f"UPDATE ProductInfo SET {', '.join(p_sets)} WHERE idProductInfo=%s",
                    tuple(p_params + [id_product]),
                )

                cur.execute(
                    f"SELECT {select_cols} FROM ProductInfo WHERE idProductInfo=%s",
                    (id_product,),
                )
                product_after = cur.fetchone() or {}
                changed_old = {}
                changed_new = {}
                for col in audit_cols:
                    if product_before.get(col) != product_after.get(col):
                        changed_old[col] = product_before.get(col)
                        changed_new[col] = product_after.get(col)

                if changed_new:
                    changed_old["_context"] = {
                        "source": "container_import",
                        "upload_id": upload_id,
                        "line_id": line_id,
                    }
                    changed_new["_context"] = {
                        "source": "container_import",
                        "upload_id": upload_id,
                        "line_id": line_id,
                    }
                    log_audit_tx(
                        cur,
                        table="ProductInfo",
                        action="UPDATE",
                        product_id=id_product,
                        old_data=changed_old,
                        new_data=changed_new,
                    )
            # If idProductInfo is missing, just skip ProductInfo update (or you can error)

        # 2) Update container_upload_lines if needed
        if l_sets:
            cur.execute(
                f"UPDATE container_upload_lines SET {', '.join(l_sets)} WHERE line_id=%s",
                tuple(l_params + [line_id]),
            )

        # 3) If palletletter was included, reparse and rewrite link table
        if "palletletter" in data:
            pallet_cell = _norm_str(data.get("palletletter"))
            old_pallet  = _norm_str(row.get("palletletter"))  # row was fetched earlier

            # ✅ If unchanged, do nothing (prevents huge slowdowns)
            if (pallet_cell or "") != (old_pallet or ""):

                # Clear existing allocations
                cur.execute(
                    "DELETE FROM container_upload_line_pallets WHERE line_id=%s",
                    (line_id,),
                )

                # Insert new allocations
                parsed = parse_pallet_cartons(pallet_cell)

                for pallet_code, cartons in parsed:
                    # upsert pallet_id
                    cur.execute(
                        """
                        INSERT INTO container_pallets (upload_id, pallet_code)
                        VALUES (%s, %s)
                        ON DUPLICATE KEY UPDATE pallet_id = LAST_INSERT_ID(pallet_id)
                        """,
                        (upload_id, pallet_code),
                    )
                    pallet_id = cur.lastrowid

                    cur.execute(
                        """
                        INSERT INTO container_upload_line_pallets (line_id, pallet_id, cartons)
                        VALUES (%s, %s, %s)
                        """,
                        (line_id, pallet_id, cartons),
                    )

        reconcile_container_reservations_tx(
            cur,
            [row.get("idProductInfo")],
            reason=f"Adjusted reservation for container line {line_id}",
            context={
                "upload_id": int(upload_id),
                "line_id": int(line_id),
                "operation": "update_container_line",
            },
            allow_shortage=data.get("confirm_importtoys_shortage") is True,
        )
        conn.commit()

        # Return refreshed row (make sure it reflects ProductInfo-derived fields)
        updated = fetch_one(
            """
            SELECT
              l.*,
              p.ProductTitle,
              p.Country    AS country,
              p.Weight     AS weight,
              CASE
                WHEN COALESCE(l.printed, 0) = 1
                  OR COALESCE(l.in_carton_override, 0) = 1
                  THEN COALESCE(l.in_carton, p.usa_carton)
                ELSE p.usa_carton
              END AS in_carton,
              COALESCE(l.in_carton_override, 0) AS in_carton_override,
              l.in_carton AS row_in_carton,
              p.usa_carton AS product_in_carton
            FROM container_upload_lines l
            LEFT JOIN ProductInfo p ON p.idProductInfo = l.idProductInfo
            WHERE l.line_id=%s
            """,
            (line_id,),
        )
        return jsonify({"ok": True, "line": updated})

    except ContainerStockShortage as exc:
        conn.rollback()
        return jsonify(exc.payload()), 409
    except Exception as e:
        conn.rollback()
        logging.exception("Failed updating container line")
        return jsonify({"ok": False, "error": str(e)}), 400
    finally:
        try:
            conn.close()
        except Exception:
            pass


@login_required
def container_import_get_line_pallets(upload_id: int, line_id: int):
    row = fetch_one(
        "SELECT line_id FROM container_upload_lines WHERE line_id=%s AND upload_id=%s",
        (line_id, upload_id),
    )
    if not row:
        return jsonify({"ok": False, "error": "Regel niet gevonden in deze container"}), 404

    pallets = fetch_all(
        """
        SELECT cp.pallet_code, ulp.cartons
        FROM container_upload_line_pallets ulp
        JOIN container_pallets cp ON cp.pallet_id = ulp.pallet_id
        WHERE ulp.line_id=%s AND cp.upload_id=%s
        ORDER BY cp.pallet_code
        """,
        (line_id, upload_id),
    )
    return jsonify({"ok": True, "pallets": pallets or []})


@login_required
def container_import_save_line_pallets(upload_id: int, line_id: int):
    data = request.get_json(silent=True) or {}
    pallets_in = data.get("pallets")
    if not isinstance(pallets_in, list):
        return jsonify({"ok": False, "error": "Ongeldige palletgegevens"}), 400

    row = fetch_one(
        "SELECT line_id FROM container_upload_lines WHERE line_id=%s AND upload_id=%s",
        (line_id, upload_id),
    )
    if not row:
        return jsonify({"ok": False, "error": "Regel niet gevonden in deze container"}), 404

    # normalize + validate
    norm = []
    for it in pallets_in:
        if not isinstance(it, dict):
            continue
        code = (it.get("pallet_code") or "").strip().upper()
        if not code:
            continue
        if len(code) != 1 or not ("A" <= code <= "Z"):
            return jsonify({"ok": False, "error": f"Invalid pallet_code: {code}"}), 400

        cartons_raw = it.get("cartons")
        cartons = None
        if cartons_raw not in (None, ""):
            try:
                cartons = int(cartons_raw)
            except Exception:
                return jsonify({"ok": False, "error": f"Invalid cartons for {code}"}), 400

        norm.append((code, cartons))

    conn = get_db()
    if conn is None:
        return jsonify({"ok": False, "error": "Database niet beschikbaar"}), 500

    try:
        conn.autocommit = False
        cur = conn.cursor()

        # delete existing allocations
        cur.execute("DELETE FROM container_upload_line_pallets WHERE line_id=%s", (line_id,))

        # upsert pallets + insert allocations
        for code, cartons in norm:
            cur.execute(
                """
                INSERT INTO container_pallets (upload_id, pallet_code)
                VALUES (%s, %s)
                ON DUPLICATE KEY UPDATE pallet_id = LAST_INSERT_ID(pallet_id)
                """,
                (upload_id, code),
            )
            pallet_id = cur.lastrowid

            cur.execute(
                """
                INSERT INTO container_upload_line_pallets (line_id, pallet_id, cartons)
                VALUES (%s, %s, %s)
                """,
                (line_id, pallet_id, cartons),
            )

        conn.commit()

        # return fresh summary for the row
        summary = fetch_one(
            """
            SELECT COALESCE(
              GROUP_CONCAT(
                CONCAT(cp.pallet_code, '(', COALESCE(ulp.cartons, ''), ')')
                ORDER BY cp.pallet_code SEPARATOR ' '
              ), ''
            ) AS pallet_summary
            FROM container_upload_line_pallets ulp
            JOIN container_pallets cp ON cp.pallet_id = ulp.pallet_id
            WHERE ulp.line_id=%s AND cp.upload_id=%s
            """,
            (line_id, upload_id),
        )

        return jsonify({"ok": True, "pallet_summary": (summary or {}).get("pallet_summary", "")})

    except Exception as e:
        conn.rollback()
        logging.exception("Failed saving pallets")
        return jsonify({"ok": False, "error": str(e)}), 400
    finally:
        try:
            conn.close()
        except Exception:
            pass


@login_required
def container_import_transfer_only(upload_id: int, line_id: int):
    data = request.get_json(silent=True) or {}
    force = data.get("force")  # None | "clamp"

    # amount must be positive int
    try:
        amount = int(data.get("amount") or 0)
    except Exception:
        amount = 0
    if amount < 1:
        return jsonify({"ok": False, "error": "Ongeldig aantal"}), 400

    conn = get_db()
    if conn is None:
        return jsonify({"ok": False, "error": "Database niet beschikbaar"}), 500

    cur = None
    try:
        conn.autocommit = False
        cur = conn.cursor(dictionary=True)

        # Lock the line row and verify it belongs to this upload
        cur.execute("""
            SELECT
                l.line_id,
                l.upload_id,
                l.idProductInfo,
                l.ASIN,
                l.FNSKU,
                l.mixed_box_id,
                COALESCE(l.items, 0) AS items,
                COALESCE(l.printed, 0) AS printed,
                COALESCE(p.inventory_multiplier, 1) AS inventory_multiplier
            FROM container_upload_lines l
            LEFT JOIN ProductInfo p ON p.idProductInfo = l.idProductInfo
            WHERE l.line_id=%s AND l.upload_id=%s
            FOR UPDATE
        """, (line_id, upload_id))
        line = cur.fetchone()
        if not line:
            conn.rollback()
            return jsonify({"ok": False, "error": "Regel niet gevonden in deze container"}), 404

        if line.get("mixed_box_id"):
            conn.rollback()
            return jsonify({"ok": False, "error": "Onderdelen van een Mix worden via de Mix geprint"}), 409

        qty = int(line.get("items") or 0)
        inventory_multiplier = int(line.get("inventory_multiplier") or 1)
        if inventory_multiplier < 1:
            inventory_multiplier = 1

        if qty <= 0:
            conn.rollback()
            return jsonify({
                "ok": False,
                "error": "Kan niet als geprint worden gemarkeerd: het aantal is 0"
            }), 409

        if amount != qty:
            conn.rollback()
            return jsonify({
                "ok": False,
                "code": "ITEM_QUANTITY_MISMATCH",
                "error": "Sla de regel op voordat je deze als geprint markeert.",
                "entered": amount,
                "saved": qty,
            }), 409

        # If already transferred (printed==1), do NOT move again
        if int(line.get("printed") or 0) == 1:
            conn.rollback()
            return jsonify({
                "ok": True,
                "moved_qty": 0,
                "already_transferred": True,
                "printed": 1
            }), 200

        pid = int(line["idProductInfo"])

        reconcile_container_reservations_tx(
            cur,
            [pid],
            reason=f"Synchronized reservation before printing container line {line_id}",
            context={"upload_id": upload_id, "line_id": line_id, "operation": "prepare_print"},
        )

        product_inventory = lock_product_inventory_tx(cur, pid)
        if not product_inventory:
            conn.rollback()
            return jsonify({"ok": False, "error": "Voorraadgegevens van het product ontbreken"}), 404

        have = int(product_inventory["reserved_usa"] or 0)

        # Insufficient stock warning (no changes)
        if have < amount:
            conn.rollback()
            return jsonify({
                "ok": False,
                "code": "INSUFFICIENT_STOCK",
                "bucket": "reserved_usa",
                "need": amount,
                "inventory_multiplier": inventory_multiplier,
                "have": have,
                "ASIN": line.get("ASIN"),
                "FNSKU": line.get("FNSKU"),
                "idProductInfo": pid
            }), 409

        move_qty = amount
        before = product_inventory_snapshot(product_inventory)

        if move_qty <= 0:
            # Nothing moved; do not mark as transferred
            conn.rollback()
            return jsonify({
                "ok": True,
                "moved_qty": 0,
                "need": amount,
                "have_before": have,
                "printed": 0
            }), 200

        # Printing advances this product's reservation; Importtoys was reduced when reserved.
        cur.execute("""
            UPDATE ProductInventory
            SET reserved_usa = reserved_usa - %s,
                printed_usa = printed_usa + %s
            WHERE idProductInfo = %s
        """, (move_qty, move_qty, pid))

        # Mark as transferred and freeze the carton quantity. Printed rows are
        # historical records and must never follow a later ProductInfo change.
        cur.execute("""
            UPDATE container_upload_lines l
            LEFT JOIN ProductInfo p ON p.idProductInfo = l.idProductInfo
            SET l.in_carton = CASE
                    WHEN COALESCE(l.in_carton_override, 0) = 1 THEN l.in_carton
                    ELSE p.usa_carton
                END,
                l.printed = 1
            WHERE l.line_id = %s AND l.upload_id = %s
        """, (line_id, upload_id))

        # Snapshot after
        cur.execute("SELECT * FROM ProductInventory WHERE idProductInfo = %s", (pid,))
        after = product_inventory_snapshot(cur.fetchone() or {})

        audit_context = {
            "source": "container_print",
            "reason": f"Printed container line {line_id}: reserved USA → printed USA",
            "upload_id": upload_id,
            "line_id": line_id,
            "quantity": move_qty,
            "inventory_multiplier": inventory_multiplier,
            "underlying_importtoys_units": move_qty * inventory_multiplier,
        }
        before["_context"] = audit_context
        after["_context"] = audit_context

        log_audit_tx(
            cur,
            table="ProductInventory",
            action="PRODUCT_INVENTORY_PRINT",
            product_id=pid,
            old_data=before,
            new_data=after
        )

        conn.commit()
        return jsonify({
            "ok": True,
            "moved_qty": move_qty,
            "underlying_units": move_qty * inventory_multiplier,
            "need": amount,
            "have_before": have,
            "printed": 1
        }), 200

    except Exception as e:
        conn.rollback()
        logging.exception("Failed transfer upload_id=%s line_id=%s", upload_id, line_id)
        return jsonify({"ok": False, "error": str(e)}), 400

    finally:
        try:
            conn.autocommit = True
            if cur:
                cur.close()
            conn.close()
        except Exception:
            pass


@login_required
def container_import_mixed_box_transfer(upload_id: int, mixed_box_id: int):
    data = request.get_json(silent=True) or {}
    force = data.get("force")

    conn = get_db()
    if conn is None:
        return jsonify({"ok": False, "error": "Database niet beschikbaar"}), 500

    try:
        conn.autocommit = False
        cur = conn.cursor(dictionary=True)
        mix, children = _fetch_mixed_box_children_for_update(cur, upload_id, mixed_box_id)
        if not mix:
            conn.rollback()
            return jsonify({"ok": False, "error": "Gemengde doos niet gevonden"}), 404
        if int(mix.get("printed") or 0) == 1:
            conn.rollback()
            return jsonify({"ok": True, "already_transferred": True, "printed": 1}), 200

        cartons = int(mix.get("cartons") or 0)
        if cartons < 1 or not children:
            conn.rollback()
            return jsonify({"ok": False, "error": "De Mix heeft geen dozen of onderliggende producten"}), 400

        reconcile_container_reservations_tx(
            cur,
            [child.get("idProductInfo") for child in children],
            reason=f"Synchronized reservations before printing mixed box {mixed_box_id}",
            context={"upload_id": upload_id, "mixed_box_id": mixed_box_id, "operation": "prepare_mix_print"},
        )

        insufficient = []
        inventory_rows = {}
        requirements = []
        for child in children:
            qty = int(child.get("items") or 0)
            multiplier = int(child.get("inventory_multiplier") or 1)
            if multiplier < 1:
                multiplier = 1
            need_products = qty * cartons
            if need_products <= 0:
                continue

            pid = int(child["idProductInfo"])
            product_inventory = lock_product_inventory_tx(cur, pid)
            if not product_inventory:
                insufficient.append({"idProductInfo": pid, "ASIN": child.get("ASIN"), "need": need_products, "have": None, "bucket": "Product inventory row missing"})
                continue
            have = int(product_inventory.get("reserved_usa") or 0)
            if have < need_products:
                insufficient.append({"idProductInfo": pid, "ASIN": child.get("ASIN"), "ProductTitle": child.get("ProductTitle"), "need": need_products, "have": have, "bucket": "reserved_usa"})
            inventory_rows[pid] = product_inventory
            requirements.append((child, pid, need_products, multiplier))

        if insufficient:
            conn.rollback()
            return jsonify({"ok": False, "code": "INSUFFICIENT_STOCK", "items": insufficient}), 409

        moved_total = 0
        for child, pid, need_products, multiplier in requirements:
            product_inventory = inventory_rows.get(pid)
            if not product_inventory:
                continue
            move_qty = need_products
            if move_qty <= 0:
                continue

            product_inventory = lock_product_inventory_tx(cur, pid) or {}
            have = int(product_inventory.get("reserved_usa") or 0)
            if have < move_qty:
                conn.rollback()
                return jsonify({
                    "ok": False,
                    "code": "INSUFFICIENT_STOCK",
                    "items": [{
                        "idProductInfo": pid,
                        "ASIN": child.get("ASIN"),
                        "need": move_qty,
                        "have": have,
                        "bucket": "reserved_usa",
                    }],
                }), 409
            before = product_inventory_snapshot(product_inventory)
            cur.execute("""
                UPDATE ProductInventory
                SET reserved_usa = reserved_usa - %s,
                    printed_usa = printed_usa + %s
                WHERE idProductInfo = %s
            """, (move_qty, move_qty, pid))
            cur.execute("SELECT * FROM ProductInventory WHERE idProductInfo=%s", (pid,))
            after = product_inventory_snapshot(cur.fetchone() or {})
            audit_context = {
                "source": "container_print",
                "reason": f"Printed mixed box {mixed_box_id}: reserved USA → printed USA",
                "upload_id": upload_id,
                "mixed_box_id": mixed_box_id,
                "line_id": child.get("line_id"),
                "quantity": move_qty,
                "inventory_multiplier": multiplier,
                "underlying_importtoys_units": move_qty * multiplier,
            }
            before["_context"] = audit_context
            after["_context"] = audit_context
            log_audit_tx(cur, table="ProductInventory", action="PRODUCT_INVENTORY_PRINT", product_id=pid, old_data=before, new_data=after)
            moved_total += move_qty

        if moved_total <= 0:
            conn.rollback()
            return jsonify({"ok": False, "error": "Geen voorraad overgeboekt"}), 409

        cur.execute("UPDATE container_mixed_boxes SET printed=1, updated_at=NOW() WHERE mixed_box_id=%s AND upload_id=%s", (mixed_box_id, upload_id))
        cur.execute("""
            UPDATE container_upload_lines l
            LEFT JOIN ProductInfo p ON p.idProductInfo = l.idProductInfo
            SET l.in_carton = CASE
                    WHEN COALESCE(l.in_carton_override, 0) = 1 THEN l.in_carton
                    ELSE p.usa_carton
                END,
                l.printed = 1
            WHERE l.upload_id=%s AND l.mixed_box_id=%s
        """, (upload_id, mixed_box_id))
        conn.commit()
        return jsonify({"ok": True, "moved_qty": moved_total, "printed": 1}), 200

    except Exception as e:
        conn.rollback()
        logging.exception("Failed mixed-box transfer")
        return jsonify({"ok": False, "error": str(e)}), 400
    finally:
        try:
            conn.autocommit = True
            cur.close()
            conn.close()
        except Exception:
            pass


@login_required
def container_import_mixed_box_revert_printed(upload_id: int, mixed_box_id: int):
    conn = get_db()
    if conn is None:
        return jsonify({"ok": False, "error": "Database niet beschikbaar"}), 500
    try:
        conn.autocommit = False
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT shipping_status FROM container_uploads WHERE upload_id=%s FOR UPDATE", (upload_id,))
        upload = cur.fetchone()
        if not upload:
            conn.rollback()
            return jsonify({"ok": False, "error": "Container niet gevonden"}), 404
        if (upload.get("shipping_status") or "not_shipped") != "not_shipped":
            conn.rollback()
            return jsonify({"ok": False, "error": "Printstatus kan niet worden teruggezet nadat de container is verzonden"}), 409

        mix, children = _fetch_mixed_box_children_for_update(cur, upload_id, mixed_box_id)
        if not mix:
            conn.rollback()
            return jsonify({"ok": False, "error": "Gemengde doos niet gevonden"}), 404
        if int(mix.get("printed") or 0) != 1:
            conn.rollback()
            return jsonify({"ok": False, "error": "De Mix is niet als geprint gemarkeerd"}), 409

        cartons = int(mix.get("cartons") or 0)
        moved_total = 0
        for child in children:
            qty = int(child.get("items") or 0)
            multiplier = int(child.get("inventory_multiplier") or 1)
            if multiplier < 1:
                multiplier = 1
            need = qty * cartons
            if need <= 0:
                continue
            pid = int(child["idProductInfo"])
            product_inventory = lock_product_inventory_tx(cur, pid)
            if not product_inventory:
                conn.rollback()
                return jsonify({"ok": False, "error": f"Product inventory row missing for {child.get('ASIN')}"}), 404
            have = int(product_inventory.get("printed_usa") or 0)
            if have < need:
                conn.rollback()
                return jsonify({"ok": False, "error": f"Cannot revert {child.get('ASIN')}: printed_usa has {have}, need {need}"}), 409

            before = product_inventory_snapshot(product_inventory)
            cur.execute("""
                UPDATE ProductInventory
                SET printed_usa = printed_usa - %s,
                    reserved_usa = reserved_usa + %s
                WHERE idProductInfo=%s
            """, (need, need, pid))
            cur.execute("SELECT * FROM ProductInventory WHERE idProductInfo=%s", (pid,))
            after = product_inventory_snapshot(cur.fetchone() or {})
            audit_context = {
                "source": "container_print_revert",
                "reason": f"Reverted mixed box {mixed_box_id}: printed USA → reserved USA",
                "upload_id": upload_id,
                "mixed_box_id": mixed_box_id,
                "line_id": child.get("line_id"),
                "quantity": need,
                "inventory_multiplier": multiplier,
                "underlying_importtoys_units": need * multiplier,
            }
            before["_context"] = audit_context
            after["_context"] = audit_context
            log_audit_tx(cur, table="ProductInventory", action="PRODUCT_INVENTORY_REVERT_PRINT", product_id=pid, old_data=before, new_data=after)
            moved_total += need

        cur.execute("UPDATE container_mixed_boxes SET printed=0, updated_at=NOW() WHERE mixed_box_id=%s AND upload_id=%s", (mixed_box_id, upload_id))
        cur.execute("UPDATE container_upload_lines SET printed=0 WHERE upload_id=%s AND mixed_box_id=%s", (upload_id, mixed_box_id))
        conn.commit()
        return jsonify({"ok": True, "reverted_qty": moved_total}), 200

    except Exception as e:
        conn.rollback()
        logging.exception("Failed mixed-box revert")
        return jsonify({"ok": False, "error": str(e)}), 400
    finally:
        try:
            conn.autocommit = True
            cur.close()
            conn.close()
        except Exception:
            pass


@login_required
def container_import_create_line(upload_id: int):
    """
    Create a new container_upload_lines row for this upload.
    Requires ASIN so we can resolve idProductInfo (FK).
    Returns the freshly joined line object (same shape your UI expects).
    """
    data = request.get_json(silent=True) or {}
    asin = (data.get("ASIN") or "").strip().upper()
    if not asin:
        return jsonify({"ok": False, "error": "Een ASIN is verplicht om een regel toe te voegen"}), 400

    # Verify upload exists
    header = fetch_one("""
        SELECT upload_id
        FROM container_uploads
        WHERE upload_id = %s
    """, (upload_id,))
    if not header:
        return jsonify({"ok": False, "error": "Container niet gevonden"}), 404

    # Resolve ProductInfo
    prod = fetch_one("""
        SELECT idProductInfo, usa_carton, version_id
        FROM active_products AS ProductInfo
        WHERE ASIN = %s or ASIN_US = %s
        LIMIT 1
    """, (asin, asin))
    if not prod:
        return jsonify({"ok": False, "error": f"ASIN not found in ProductInfo: {asin}"}), 404

    pid = int(prod["idProductInfo"])
    unitprice_eur = get_cheapest_purchase_unit_price(pid)

    # Insert a minimal line. Fill what you want as defaults.
    line_id = execute_insert("""
        INSERT INTO container_upload_lines (
            upload_id, idProductInfo, ASIN,
            items, cartons, in_carton,
            unitprice_eur, total_price,
            weight, total_weight,
            country, hs_code, version_id, palletletter, remarks
        ) VALUES (
            %s, %s, %s,
            %s, %s, %s,
            %s, %s,
            %s, %s,
            %s, %s, %s, %s, %s
        )
    """, (
        upload_id, pid, asin,
        0, None, _safe_int(prod.get("usa_carton")),
        unitprice_eur, 0 if unitprice_eur is not None else None,
        None, None,
        None, None, _safe_str(prod.get("version_id")), None, None
    ))

    if not line_id:
        return jsonify({"ok": False, "error": "Regel toevoegen mislukt"}), 500

    # Return the same “shape” as /container_import/<upload_id> rows (including pallet_summary)
    line = fetch_one("""
        SELECT
          l.*,
          p.ProductTitle,
          p.Country   AS country,
          p.Weight    AS weight,
          CASE
            WHEN COALESCE(l.printed, 0) = 1
              OR COALESCE(l.in_carton_override, 0) = 1
              THEN COALESCE(l.in_carton, p.usa_carton)
            ELSE p.usa_carton
          END AS in_carton,
          COALESCE(l.in_carton_override, 0) AS in_carton_override,
          l.in_carton AS row_in_carton,
          p.usa_carton AS product_in_carton,
          COALESCE(
            GROUP_CONCAT(
              CONCAT(cp.pallet_code, '(', COALESCE(ulp.cartons, ''), ')')
              ORDER BY cp.pallet_code SEPARATOR ' '
            ),
            ''
          ) AS pallet_summary
        FROM container_upload_lines l
        LEFT JOIN active_products p ON p.idProductInfo = l.idProductInfo
        LEFT JOIN container_upload_line_pallets ulp ON ulp.line_id = l.line_id
        LEFT JOIN container_pallets cp ON cp.pallet_id = ulp.pallet_id
        WHERE l.line_id = %s
        GROUP BY l.line_id
        LIMIT 1
    """, (int(line_id),))

    return jsonify({"ok": True, "line": line}), 200


@login_required
def container_import_create_mixed_box(upload_id: int):
    data = request.get_json(silent=True) or {}
    line_ids = data.get("line_ids") or []
    mix_sku = _safe_str(data.get("mix_sku"))
    try:
        palletletter = normalize_mixed_box_palletletter(data.get("palletletter"))
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    cartons = _safe_int(data.get("cartons"))

    if not mix_sku:
        return jsonify({"ok": False, "error": "Een SKU voor de gemengde doos is verplicht"}), 400
    if not isinstance(line_ids, list) or len(line_ids) < 2:
        return jsonify({"ok": False, "error": "Selecteer minimaal twee regels voor een gemengde doos"}), 400
    if cartons is None or cartons < 1:
        return jsonify({"ok": False, "error": "Het aantal dozen moet minimaal 1 zijn"}), 400

    clean_line_ids = []
    for raw in line_ids:
        try:
            line_id = int(raw)
        except Exception:
            continue
        if line_id not in clean_line_ids:
            clean_line_ids.append(line_id)

    if len(clean_line_ids) < 2:
        return jsonify({"ok": False, "error": "Selecteer minimaal twee geldige regels"}), 400

    conn = get_db()
    if conn is None:
        return jsonify({"ok": False, "error": "Database niet beschikbaar"}), 500

    try:
        conn.autocommit = False
        cur = conn.cursor(dictionary=True)
        cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")

        cur.execute("""
            SELECT shipping_status
            FROM container_uploads
            WHERE upload_id=%s
            FOR UPDATE
        """, (upload_id,))
        upload = cur.fetchone()
        if not upload:
            conn.rollback()
            return jsonify({"ok": False, "error": "Container niet gevonden"}), 404
        if (upload.get("shipping_status") or "not_shipped") != "not_shipped":
            conn.rollback()
            return jsonify({"ok": False, "error": "Gemengde dozen kunnen niet worden gemaakt nadat de container is verzonden"}), 409

        placeholders = ",".join(["%s"] * len(clean_line_ids))
        cur.execute(f"""
            SELECT line_id, upload_id, idProductInfo, COALESCE(printed, 0) AS printed, mixed_box_id, COALESCE(items, 0) AS items
            FROM container_upload_lines
            WHERE line_id IN ({placeholders})
            FOR UPDATE
        """, tuple(clean_line_ids))
        rows = cur.fetchall() or []
        by_id = {int(r["line_id"]): r for r in rows}

        for line_id in clean_line_ids:
            row = by_id.get(line_id)
            if not row or int(row.get("upload_id")) != int(upload_id):
                conn.rollback()
                return jsonify({"ok": False, "error": f"Line {line_id} is not in this upload"}), 400
            if int(row.get("printed") or 0) == 1:
                conn.rollback()
                return jsonify({"ok": False, "error": f"Line {line_id} is already printed"}), 409
            if row.get("mixed_box_id"):
                conn.rollback()
                return jsonify({"ok": False, "error": f"Line {line_id} is already in a mixed box"}), 409
            if int(row.get("items") or 0) < 1:
                conn.rollback()
                return jsonify({"ok": False, "error": f"Line {line_id} has no item quantity"}), 400

        cur.execute("""
            INSERT INTO container_mixed_boxes
              (upload_id, mix_sku, palletletter, cartons, printed, created_by, created_at, updated_at)
            VALUES (%s, %s, %s, %s, 0, %s, NOW(), NOW())
        """, (upload_id, mix_sku, palletletter, cartons, getattr(current_user, "username", None)))
        mixed_box_id = cur.lastrowid

        for idx, line_id in enumerate(clean_line_ids, start=1):
            cur.execute("""
                UPDATE container_upload_lines
                SET mixed_box_id=%s,
                    mixed_child_sort=%s,
                    printed=0,
                    palletletter=NULL,
                    cartons=NULL
                WHERE line_id=%s AND upload_id=%s
            """, (mixed_box_id, idx, line_id, upload_id))
            cur.execute("DELETE FROM container_upload_line_pallets WHERE line_id=%s", (line_id,))

        reconcile_container_reservations_tx(
            cur,
            [row.get("idProductInfo") for row in rows],
            reason=f"Adjusted reservations after creating mixed box {mixed_box_id}",
            context={"upload_id": upload_id, "mixed_box_id": mixed_box_id, "operation": "create_mixed_box"},
            allow_shortage=data.get("confirm_importtoys_shortage") is True,
        )
        conn.commit()
        return jsonify({"ok": True, "mixed_box_id": mixed_box_id, "lines": get_container_upload_lines_with_mixes(upload_id)}), 200

    except ContainerStockShortage as exc:
        conn.rollback()
        return jsonify(exc.payload()), 409
    except Exception as e:
        conn.rollback()
        logging.exception("Failed creating mixed box")
        return jsonify({"ok": False, "error": str(e)}), 400
    finally:
        try:
            conn.autocommit = True
            cur.close()
            conn.close()
        except Exception:
            pass


@login_required
def container_import_update_mixed_box(upload_id: int, mixed_box_id: int):
    data = request.get_json(silent=True) or {}
    editable = {}
    if "mix_sku" in data:
        editable["mix_sku"] = _safe_str(data.get("mix_sku"))
    if "SKU" in data:
        editable["mix_sku"] = _safe_str(data.get("SKU"))
    if "palletletter" in data:
        try:
            editable["palletletter"] = normalize_mixed_box_palletletter(data.get("palletletter"))
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
    if "cartons" in data:
        cartons = _safe_int(data.get("cartons"))
        if cartons is None or cartons < 1:
            return jsonify({"ok": False, "error": "Het aantal dozen moet minimaal 1 zijn"}), 400
        editable["cartons"] = cartons

    if not editable:
        return jsonify({"ok": True, "message": "No changes"}), 200
    if "mix_sku" in editable and not editable["mix_sku"]:
        return jsonify({"ok": False, "error": "Een SKU voor de gemengde doos is verplicht"}), 400

    sets = [f"{col}=%s" for col in editable.keys()]
    params = list(editable.values()) + [mixed_box_id, upload_id]
    conn = get_db()
    if conn is None:
        return jsonify({"ok": False, "error": "Database niet beschikbaar"}), 500
    cur = None
    try:
        conn.autocommit = False
        cur = conn.cursor(dictionary=True)
        cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        cur.execute(
            "SELECT COALESCE(printed, 0) AS printed FROM container_mixed_boxes WHERE mixed_box_id=%s AND upload_id=%s FOR UPDATE",
            (mixed_box_id, upload_id),
        )
        mix = cur.fetchone()
        if not mix:
            conn.rollback()
            return jsonify({"ok": False, "error": "Gemengde doos niet gevonden"}), 404
        if int(mix.get("printed") or 0) == 1:
            conn.rollback()
            return jsonify({"ok": False, "error": "Een geprinte Mix kan niet worden bewerkt"}), 409

        cur.execute(
            "SELECT idProductInfo FROM container_upload_lines WHERE upload_id=%s AND mixed_box_id=%s FOR UPDATE",
            (upload_id, mixed_box_id),
        )
        affected_product_ids = [row.get("idProductInfo") for row in (cur.fetchall() or [])]
        cur.execute(
            f"""
            UPDATE container_mixed_boxes
            SET {', '.join(sets)}, updated_at=NOW()
            WHERE mixed_box_id=%s AND upload_id=%s
            """,
            tuple(params),
        )
        reconcile_container_reservations_tx(
            cur,
            affected_product_ids,
            reason=f"Adjusted reservations after updating mixed box {mixed_box_id}",
            context={"upload_id": upload_id, "mixed_box_id": mixed_box_id, "operation": "update_mixed_box"},
            allow_shortage=data.get("confirm_importtoys_shortage") is True,
        )
        conn.commit()
    except ContainerStockShortage as exc:
        conn.rollback()
        return jsonify(exc.payload()), 409
    except Exception as exc:
        conn.rollback()
        logging.exception("Failed updating mixed box")
        return jsonify({"ok": False, "error": str(exc)}), 400
    finally:
        try:
            conn.autocommit = True
            if cur:
                cur.close()
        except Exception:
            pass
    return jsonify({"ok": True, "lines": get_container_upload_lines_with_mixes(upload_id)}), 200


@login_required
def container_import_delete_mixed_box(upload_id: int, mixed_box_id: int):
    conn = get_db()
    if conn is None:
        return jsonify({"ok": False, "error": "Database niet beschikbaar"}), 500
    try:
        conn.autocommit = False
        cur = conn.cursor(dictionary=True)
        cur.execute("""
            SELECT shipping_status
            FROM container_uploads
            WHERE upload_id=%s
            FOR UPDATE
        """, (upload_id,))
        upload = cur.fetchone()
        if not upload:
            conn.rollback()
            return jsonify({"ok": False, "error": "Container niet gevonden"}), 404
        if (upload.get("shipping_status") or "not_shipped") != "not_shipped":
            conn.rollback()
            return jsonify({"ok": False, "error": "Gemengde dozen kunnen niet worden verwijderd nadat de container is verzonden"}), 409

        cur.execute("""
            SELECT COALESCE(printed, 0) AS printed
            FROM container_mixed_boxes
            WHERE mixed_box_id=%s AND upload_id=%s
            FOR UPDATE
        """, (mixed_box_id, upload_id))
        mix = cur.fetchone()
        if not mix:
            conn.rollback()
            return jsonify({"ok": False, "error": "Gemengde doos niet gevonden"}), 404
        if int(mix.get("printed") or 0) == 1:
            conn.rollback()
            return jsonify({"ok": False, "error": "Een geprinte Mix kan niet worden verwijderd"}), 409

        cur.execute(
            "SELECT idProductInfo FROM container_upload_lines WHERE upload_id=%s AND mixed_box_id=%s FOR UPDATE",
            (upload_id, mixed_box_id),
        )
        affected_product_ids = [row.get("idProductInfo") for row in (cur.fetchall() or [])]

        cur.execute("""
            UPDATE container_upload_lines
            SET mixed_box_id=NULL, mixed_child_sort=NULL, printed=0
            WHERE upload_id=%s AND mixed_box_id=%s
        """, (upload_id, mixed_box_id))
        cur.execute("DELETE FROM container_mixed_boxes WHERE mixed_box_id=%s AND upload_id=%s", (mixed_box_id, upload_id))
        reconcile_container_reservations_tx(
            cur,
            affected_product_ids,
            reason=f"Adjusted reservations after removing mixed box {mixed_box_id}",
            context={"upload_id": upload_id, "mixed_box_id": mixed_box_id, "operation": "delete_mixed_box"},
        )
        conn.commit()
        return jsonify({"ok": True, "lines": get_container_upload_lines_with_mixes(upload_id)}), 200
    except Exception as e:
        conn.rollback()
        logging.exception("Failed deleting mixed box")
        return jsonify({"ok": False, "error": str(e)}), 400
    finally:
        try:
            conn.autocommit = True
            cur.close()
            conn.close()
        except Exception:
            pass


@login_required
def container_import_delete_line(upload_id: int, line_id: int):
    conn = get_db()
    if conn is None:
        return jsonify({"ok": False, "error": "Database niet beschikbaar"}), 500

    try:
        conn.autocommit = False
        cur = conn.cursor(dictionary=True)

        # Lock upload status (optional safety gate)
        cur.execute("""
            SELECT shipping_status
            FROM container_uploads
            WHERE upload_id=%s
            FOR UPDATE
        """, (upload_id,))
        up = cur.fetchone()
        if not up:
            conn.rollback()
            return jsonify({"ok": False, "error": "Container niet gevonden"}), 404

        # Only allow delete while not shipped (recommended)
        if (up.get("shipping_status") or "not_shipped") != "not_shipped":
            conn.rollback()
            return jsonify({"ok": False, "error": "Regels kunnen niet worden verwijderd nadat de container is verzonden"}), 409

        # Lock line
        cur.execute("""
            SELECT line_id, upload_id, idProductInfo, COALESCE(printed,0) AS printed, mixed_box_id
            FROM container_upload_lines
            WHERE line_id=%s AND upload_id=%s
            FOR UPDATE
        """, (line_id, upload_id))
        line = cur.fetchone()
        if not line:
            conn.rollback()
            return jsonify({"ok": False, "error": "Regel niet gevonden in deze container"}), 404

        if line.get("mixed_box_id"):
            conn.rollback()
            return jsonify({"ok": False, "error": "Verwijder eerst de Mix om een onderliggende regel te verwijderen"}), 409

        # Don’t allow deleting printed lines (because inventory may already have moved)
        if int(line.get("printed") or 0) == 1:
            conn.rollback()
            return jsonify({"ok": False, "error": "Een geprinte regel kan niet worden verwijderd"}), 409

        # Delete pallet allocations first
        cur.execute("DELETE FROM container_upload_line_pallets WHERE line_id=%s", (line_id,))

        # Delete the line
        cur.execute("DELETE FROM container_upload_lines WHERE line_id=%s AND upload_id=%s", (line_id, upload_id))

        reconcile_container_reservations_tx(
            cur,
            [line.get("idProductInfo")],
            reason=f"Released reservation after deleting container line {line_id}",
            context={"upload_id": upload_id, "line_id": line_id, "operation": "delete_container_line"},
        )

        conn.commit()
        return jsonify({"ok": True}), 200

    except Exception as e:
        conn.rollback()
        logging.exception("Failed deleting container line")
        return jsonify({"ok": False, "error": str(e)}), 400
    finally:
        try:
            conn.autocommit = True
            cur.close()
            conn.close()
        except Exception:
            pass


@login_required
def container_import_revert_printed(upload_id: int, line_id: int):
    conn = get_db()
    if conn is None:
        return jsonify({"ok": False, "error": "Database niet beschikbaar"}), 500

    try:
        conn.autocommit = False
        cur = conn.cursor(dictionary=True)

        # Lock upload status and block if outbound/arrived
        cur.execute("""
            SELECT shipping_status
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
            return jsonify({"ok": False, "error": "Printstatus kan niet worden teruggezet nadat de container is verzonden"}), 409

        # Lock line
        cur.execute("""
            SELECT
                l.line_id,
                l.upload_id,
                l.idProductInfo,
                l.mixed_box_id,
                COALESCE(l.items, 0) AS items,
                COALESCE(l.printed, 0) AS printed,
                COALESCE(p.inventory_multiplier, 1) AS inventory_multiplier
            FROM container_upload_lines l
            LEFT JOIN ProductInfo p ON p.idProductInfo = l.idProductInfo
            WHERE l.line_id=%s AND l.upload_id=%s
            FOR UPDATE
        """, (line_id, upload_id))
        line = cur.fetchone()
        if not line:
            conn.rollback()
            return jsonify({"ok": False, "error": "Regel niet gevonden in deze container"}), 404

        if line.get("mixed_box_id"):
            conn.rollback()
            return jsonify({"ok": False, "error": "De printstatus van onderdelen wordt via de Mix teruggezet"}), 409

        if int(line["printed"]) != 1:
            conn.rollback()
            return jsonify({"ok": False, "error": "De regel is niet als geprint gemarkeerd"}), 409

        qty = int(line.get("items") or 0)
        inventory_multiplier = int(line.get("inventory_multiplier") or 1)
        if inventory_multiplier < 1:
            inventory_multiplier = 1

        if qty <= 0:
            conn.rollback()
            return jsonify({"ok": False, "error": "Kan niet worden teruggezet: het aantal is leeg of 0"}), 409

        pid = int(line["idProductInfo"])

        product_inventory = lock_product_inventory_tx(cur, pid)
        if not product_inventory:
            conn.rollback()
            return jsonify({"ok": False, "error": "Voorraadgegevens van het product ontbreken"}), 404

        have_printed = int(product_inventory["printed_usa"] or 0)

        if have_printed < qty:
            conn.rollback()
            return jsonify({"ok": False, "error": f"Cannot revert: printed_usa has {have_printed}, need {qty}"}), 409

        before = product_inventory_snapshot(product_inventory)

        # The line remains in the active container, so reverting print returns
        # it to the reserved stage rather than making it available again.
        cur.execute("""
            UPDATE ProductInventory
            SET printed_usa = printed_usa - %s,
                reserved_usa = reserved_usa + %s
            WHERE idProductInfo = %s
        """, (qty, qty, pid))

        # Unmark printed on line
        cur.execute("""
            UPDATE container_upload_lines
            SET printed = 0
            WHERE line_id=%s AND upload_id=%s
        """, (line_id, upload_id))

        # Audit
        cur.execute("SELECT * FROM ProductInventory WHERE idProductInfo = %s", (pid,))
        after = product_inventory_snapshot(cur.fetchone() or {})

        audit_context = {
            "source": "container_print_revert",
            "reason": f"Reverted container line {line_id}: printed USA → reserved USA",
            "upload_id": upload_id,
            "line_id": line_id,
            "quantity": qty,
            "inventory_multiplier": inventory_multiplier,
            "underlying_importtoys_units": qty * inventory_multiplier,
        }
        before["_context"] = audit_context
        after["_context"] = audit_context

        log_audit_tx(
            cur,
            table="ProductInventory",
            action="PRODUCT_INVENTORY_REVERT_PRINT",
            product_id=pid,
            old_data=before,
            new_data=after
        )

        conn.commit()
        return jsonify({
            "ok": True,
            "reverted_qty": qty,
            "inventory_multiplier": inventory_multiplier
        }), 200

    except Exception as e:
        conn.rollback()
        logging.exception("Failed revert printed")
        return jsonify({"ok": False, "error": str(e)}), 400
    finally:
        try:
            conn.autocommit = True
            cur.close()
            conn.close()
        except Exception:
            pass
