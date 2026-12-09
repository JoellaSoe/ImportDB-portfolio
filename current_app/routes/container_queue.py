"""Container queue pages and row actions."""

from datetime import datetime
import json
import logging
import os
import uuid

from flask import abort, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from werkzeug.utils import secure_filename

from container_data import _safe_int, _safe_str, allowed_excel_file
from container_queue import (
    fetch_container_product_queue_rows, fetch_container_queue_targets, get_container_queue_import_path,
    insert_container_line_from_queue_row, parse_container_queue_import, validate_queue_linked_container_line,
)
from container_reservations import reconcile_container_reservations_tx
from container_stock import ContainerStockShortage
from db import execute_insert, execute_query, fetch_one, get_db


@login_required
def container_product_queue():
    status_filter = (request.args.get("status") or "open").strip()
    q = (request.args.get("q") or "").strip()
    rows = fetch_container_product_queue_rows(status_filter=status_filter, q=q)
    targets = fetch_container_queue_targets()
    return render_template(
        "container_product_queue.html",
        rows=rows,
        targets=targets,
        filters={"status": status_filter, "q": q},
    )


@login_required
def container_product_queue_import_preview():
    file = request.files.get("file")
    if not file or not file.filename:
        flash("Choose an Excel file first.", "danger")
        return redirect(url_for("container_product_queue"))
    if not allowed_excel_file(file.filename):
        flash("Only .xlsx and .xls files can be imported.", "danger")
        return redirect(url_for("container_product_queue"))

    try:
        rows = parse_container_queue_import(file)
    except Exception as exc:
        logging.exception("Failed parsing container product queue import")
        flash(f"Could not parse Excel file: {exc}", "danger")
        return redirect(url_for("container_product_queue"))

    token = uuid.uuid4().hex
    preview = {
        "token": token,
        "filename": secure_filename(file.filename),
        "created_at": datetime.utcnow().isoformat(),
        "created_by": getattr(current_user, "id", None),
        "rows": rows,
    }
    path = get_container_queue_import_path(token)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(preview, handle, ensure_ascii=False, indent=2, default=str)

    valid_count = sum(1 for row in rows if row.get("valid"))
    warning_count = sum(1 for row in rows if row.get("warnings"))
    return render_template(
        "container_product_queue_import_preview.html",
        token=token,
        filename=file.filename,
        rows=rows,
        valid_count=valid_count,
        skipped_count=len(rows) - valid_count,
        warning_count=warning_count,
    )


@login_required
def container_product_queue_import_confirm(token):
    path = get_container_queue_import_path(token)
    if not path or not os.path.exists(path):
        flash("Import preview expired or was not found.", "danger")
        return redirect(url_for("container_product_queue"))

    with open(path, "r", encoding="utf-8") as handle:
        preview = json.load(handle)
    preview_user = preview.get("created_by")
    current_user_id = getattr(current_user, "id", None)
    if preview_user is not None and str(preview_user) != str(current_user_id):
        abort(403)

    inserted = 0
    skipped = 0
    for row in preview.get("rows", []):
        if not row.get("valid"):
            skipped += 1
            continue
        queue_id = execute_insert("""
            INSERT INTO container_product_queue (
                idProductInfo, modelnumber, product_title, asin,
                sku, fnsku, items, cartons, in_carton, pallets,
                country, hs_code, weight, notes,
                status, created_by, created_at, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, NULL, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW())
        """, (
            row.get("idProductInfo"),
            row.get("matched_modelnumber") or row.get("source_modelnumber"),
            row.get("matched_title") or row.get("source_title"),
            row.get("matched_asin") or row.get("asin"),
            _safe_str(row.get("sku")),
            _safe_int(row.get("items")) or 0,
            _safe_int(row.get("cartons")),
            _safe_int(row.get("in_carton")),
            _safe_int(row.get("pallets")),
            row.get("country"),
            row.get("hs_code"),
            row.get("weight"),
            _safe_str(row.get("notes")) or None,
            row.get("import_status") if row.get("import_status") in {"open", "added"} else "open",
            current_user.id,
        ))
        if queue_id:
            inserted += 1
        else:
            skipped += 1

    try:
        os.remove(path)
    except OSError:
        pass

    flash(f"Imported {inserted} queue row(s). Skipped {skipped}.", "success" if inserted else "warning")
    return redirect(url_for("container_product_queue"))


@login_required
def container_product_queue_create_row():
    data = request.get_json(silent=True) or {}
    product_id = _safe_int(data.get("idProductInfo"))
    if not product_id:
        return jsonify({"ok": False, "error": "Selecteer een product"}), 400

    product = fetch_one("""
        SELECT idProductInfo, ASIN, ProductTitle, Modelnumber, Country, HSCode, Weight, usa_carton
        FROM active_products AS ProductInfo
        WHERE idProductInfo = %s
        LIMIT 1
    """, (product_id,))
    if not product:
        return jsonify({"ok": False, "error": "Product niet gevonden"}), 404

    queue_id = execute_insert("""
        INSERT INTO container_product_queue (
            idProductInfo, modelnumber, product_title, asin,
            sku, fnsku, items, cartons, in_carton, pallets,
            country, hs_code, weight, notes,
            status, created_by, created_at, updated_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'open', %s, NOW(), NOW())
    """, (
        product["idProductInfo"],
        product.get("Modelnumber"),
        product.get("ProductTitle"),
        product.get("ASIN"),
        _safe_str(data.get("sku")),
        _safe_str(data.get("fnsku")),
        _safe_int(data.get("items")) or 0,
        _safe_int(data.get("cartons")),
        _safe_int(data.get("in_carton")),
        _safe_int(data.get("pallets")),
        product.get("Country"),
        product.get("HSCode"),
        product.get("Weight"),
        _safe_str(data.get("notes")) or None,
        current_user.id,
    ))

    if not queue_id:
        return jsonify({"ok": False, "error": "Product toevoegen aan de wachtrij mislukt"}), 500
    return jsonify({"ok": True, "queue_id": int(queue_id)}), 200


@login_required
def container_product_queue_update_row(queue_id: int):
    data = request.get_json(silent=True) or {}
    row = fetch_one("SELECT queue_id, status FROM container_product_queue WHERE queue_id = %s", (queue_id,))
    if not row:
        return jsonify({"ok": False, "error": "Regel niet gevonden in de wachtrij"}), 404
    if row.get("status") != "open":
        return jsonify({"ok": False, "error": "Alleen open regels in de wachtrij kunnen worden bewerkt"}), 409

    converters = {
        "sku": _safe_str,
        "fnsku": _safe_str,
        "items": _safe_int,
        "cartons": _safe_int,
        "in_carton": _safe_int,
        "pallets": _safe_int,
        "notes": lambda v: _safe_str(v) or None,
    }
    updates = {
        key: converter(data.get(key))
        for key, converter in converters.items()
        if key in data
    }
    if not updates:
        return jsonify({"ok": True}), 200

    ok = execute_query(
        f"""
        UPDATE container_product_queue
        SET {', '.join([f'{key} = %s' for key in updates])}, updated_at = NOW()
        WHERE queue_id = %s
        """,
        tuple(list(updates.values()) + [queue_id]),
    )
    return jsonify({"ok": bool(ok)}), 200 if ok else 400


@login_required
def container_product_queue_delete_row(queue_id: int):
    ok = execute_query("""
        UPDATE container_product_queue
        SET status = 'dismissed', updated_at = NOW()
        WHERE queue_id = %s AND status = 'open'
    """, (queue_id,))
    return jsonify({"ok": bool(ok)}), 200 if ok else 400


@login_required
def container_product_queue_add_to_container(queue_id: int):
    data = request.get_json(silent=True) or {}
    upload_id = _safe_int(data.get("upload_id"))
    if not upload_id:
        return jsonify({"ok": False, "error": "Selecteer een container"}), 400

    queue_row = fetch_one("""
        SELECT q.*, p.version_id AS product_version_id
        FROM container_product_queue q
        LEFT JOIN ProductInfo p ON p.idProductInfo = q.idProductInfo
        WHERE q.queue_id = %s
        LIMIT 1
    """, (queue_id,))
    if not queue_row:
        return jsonify({"ok": False, "error": "Regel niet gevonden in de wachtrij"}), 404
    if queue_row.get("status") != "open":
        return jsonify({"ok": False, "error": "Alleen open regels kunnen aan een container worden toegevoegd"}), 409

    upload = fetch_one("""
        SELECT upload_id, COALESCE(shipping_status, 'not_shipped') AS shipping_status
        FROM container_uploads
        WHERE upload_id = %s
        LIMIT 1
    """, (upload_id,))
    if not upload:
        return jsonify({"ok": False, "error": "Container niet gevonden"}), 404
    if upload.get("shipping_status") != "not_shipped":
        return jsonify({"ok": False, "error": "Deze container is al onderweg"}), 409

    conn = get_db()
    if conn is None:
        return jsonify({"ok": False, "error": "Database niet beschikbaar"}), 500
    cur = None
    try:
        conn.autocommit = False
        cur = conn.cursor(dictionary=True)
        cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        cur.execute("SELECT * FROM container_product_queue WHERE queue_id=%s FOR UPDATE", (queue_id,))
        locked = cur.fetchone()
        if not locked or locked.get('status') != 'open':
            conn.rollback()
            return jsonify({"ok": False, "error": "Deze regel is niet meer open"}), 409
        cur.execute("SELECT COALESCE(shipping_status, 'not_shipped') AS shipping_status FROM container_uploads WHERE upload_id=%s FOR UPDATE", (upload_id,))
        target = cur.fetchone()
        if not target or target['shipping_status'] != 'not_shipped':
            conn.rollback()
            return jsonify({"ok": False, "error": "Deze container is niet meer beschikbaar"}), 409
        line_id = insert_container_line_from_queue_row(cur, locked, upload_id)
        reconcile_container_reservations_tx(cur, [locked.get('idProductInfo')],
            reason=f"Reserved inventory for container line {line_id}",
            context={"upload_id": upload_id, "line_id": line_id, "queue_id": queue_id,
                     "operation": "add_queue_line_to_container"},
            allow_shortage=data.get('confirm_importtoys_shortage') is True)
        cur.execute("UPDATE container_product_queue SET status='added', target_upload_id=%s, target_line_id=%s, updated_at=NOW() WHERE queue_id=%s", (upload_id, line_id, queue_id))
        conn.commit()
        return jsonify({"ok": True, "line_id": int(line_id), "upload_id": upload_id}), 200
    except ContainerStockShortage as exc:
        conn.rollback()
        return jsonify(exc.payload()), 409
    except Exception:
        conn.rollback()
        logging.exception("Failed adding queue product to container")
        return jsonify({"ok": False, "error": "Regel toevoegen aan container mislukt"}), 500
    finally:
        if cur:
            cur.close()
        conn.autocommit = True


@login_required
def container_product_queue_return_to_queue(queue_id: int):
    conn = get_db()
    if conn is None:
        return jsonify({"ok": False, "error": "Database niet beschikbaar"}), 500

    try:
        conn.autocommit = False
        cur = conn.cursor(dictionary=True)
        linked, error = validate_queue_linked_container_line(cur, queue_id)
        if error:
            conn.rollback()
            return jsonify({"ok": False, "error": error}), 409

        cur.execute("DELETE FROM container_upload_line_pallets WHERE line_id = %s", (linked["target_line_id"],))
        cur.execute(
            "DELETE FROM container_upload_lines WHERE line_id = %s AND upload_id = %s",
            (linked["target_line_id"], linked["target_upload_id"]),
        )
        reconcile_container_reservations_tx(
            cur,
            [linked.get("idProductInfo")],
            reason=f"Released reservation after returning container line {linked['target_line_id']} to the queue",
            context={
                "upload_id": linked.get("target_upload_id"),
                "line_id": linked.get("target_line_id"),
                "queue_id": queue_id,
                "operation": "return_to_queue",
            },
        )
        cur.execute("""
            UPDATE container_product_queue
            SET status = 'open',
                target_upload_id = NULL,
                target_line_id = NULL,
                updated_at = NOW()
            WHERE queue_id = %s
        """, (queue_id,))
        conn.commit()
        return jsonify({"ok": True}), 200
    except Exception as e:
        conn.rollback()
        logging.exception("Failed returning queue row to queue")
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        try:
            conn.autocommit = True
            cur.close()
            conn.close()
        except Exception:
            pass


@login_required
def container_product_queue_move_container(queue_id: int):
    data = request.get_json(silent=True) or {}
    target_upload_id = _safe_int(data.get("upload_id"))
    if not target_upload_id:
        return jsonify({"ok": False, "error": "Selecteer een container"}), 400

    conn = get_db()
    if conn is None:
        return jsonify({"ok": False, "error": "Database niet beschikbaar"}), 500

    try:
        conn.autocommit = False
        cur = conn.cursor(dictionary=True)
        linked, error = validate_queue_linked_container_line(cur, queue_id)
        if error:
            conn.rollback()
            return jsonify({"ok": False, "error": error}), 409
        if int(linked["target_upload_id"]) == int(target_upload_id):
            conn.rollback()
            return jsonify({"ok": False, "error": "Kies een andere container"}), 400

        cur.execute("""
            SELECT upload_id, COALESCE(shipping_status, 'not_shipped') AS shipping_status
            FROM container_uploads
            WHERE upload_id = %s
            FOR UPDATE
        """, (target_upload_id,))
        target_upload = cur.fetchone()
        if not target_upload:
            conn.rollback()
            return jsonify({"ok": False, "error": "Container niet gevonden"}), 404
        if target_upload.get("shipping_status") != "not_shipped":
            conn.rollback()
            return jsonify({"ok": False, "error": "Deze container is al onderweg"}), 409

        cur.execute("SELECT * FROM container_product_queue WHERE queue_id = %s FOR UPDATE", (queue_id,))
        queue_row = cur.fetchone()
        if not queue_row:
            conn.rollback()
            return jsonify({"ok": False, "error": "Regel niet gevonden in de wachtrij"}), 404

        cur.execute("DELETE FROM container_upload_line_pallets WHERE line_id = %s", (linked["target_line_id"],))
        cur.execute(
            "DELETE FROM container_upload_lines WHERE line_id = %s AND upload_id = %s",
            (linked["target_line_id"], linked["target_upload_id"]),
        )
        new_line_id = insert_container_line_from_queue_row(cur, queue_row, target_upload_id)
        cur.execute("""
            UPDATE container_product_queue
            SET target_upload_id = %s,
                target_line_id = %s,
                updated_at = NOW()
            WHERE queue_id = %s
        """, (target_upload_id, int(new_line_id), queue_id))
        conn.commit()
        return jsonify({"ok": True, "line_id": int(new_line_id), "upload_id": target_upload_id}), 200
    except Exception as e:
        conn.rollback()
        logging.exception("Failed moving queue row to another container")
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        try:
            conn.autocommit = True
            cur.close()
            conn.close()
        except Exception:
            pass
