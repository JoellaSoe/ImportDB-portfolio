"""US FBA shipments and product-stock deductions."""

import json
import logging

from flask import flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from db import execute_query, fetch_one, get_db
from fba_usa import (
    fetch_fba_usa_current_amazon_shipment, fetch_fba_usa_items_by_shipment, fetch_fba_usa_shipments,
    is_fba_usa_amazon_status_blocked, refresh_fba_usa_shipment_from_amazon,
)
from inventory_audit import log_audit_tx
from product_inventory import lock_product_inventory_tx


@login_required
def fba_usa_shipments():
    status_filter = request.args.get("status", "open").strip() or "open"
    q = request.args.get("q", "").strip()
    if status_filter not in ("open", "deducted", "all"):
        status_filter = "open"

    shipments = fetch_fba_usa_shipments(status_filter=status_filter, q=q)
    items_by_shipment = fetch_fba_usa_items_by_shipment(
        [row["id"] for row in shipments]
    )
    return render_template(
        "fba_usa_shipments.html",
        shipments=shipments,
        items_by_shipment=items_by_shipment,
        filters={"status": status_filter, "q": q},
    )


@login_required
def fba_usa_deduct_globalusa(shipment_id):
    preflight_shipment = fetch_one(
        """
        SELECT id, plan_id, shipment_name, shipment_confirmation_id, amazon_shipment_id, status, shipment_status
        FROM fba_usa_shipments
        WHERE id = %s
        """,
        (shipment_id,),
    )
    if not preflight_shipment:
        flash("USA FBA shipment not found.", "danger")
        return redirect(url_for("fba_usa_shipments"))
    if preflight_shipment["status"] == "deducted":
        flash("This USA FBA shipment has already been deducted.", "warning")
        return redirect(url_for("fba_usa_shipments", status="all") + f"#shipment-{shipment_id}")

    try:
        current_amazon = fetch_fba_usa_current_amazon_shipment(preflight_shipment)
    except Exception as e:
        logging.exception("Could not verify USA FBA shipment %s with Amazon", shipment_id)
        flash(f"Cannot deduct USA FBA shipment before verifying current Amazon status and quantities: {e}", "danger")
        return redirect(url_for("fba_usa_shipments") + f"#shipment-{shipment_id}")

    if is_fba_usa_amazon_status_blocked(current_amazon["fresh_status"]):
        execute_query(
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
                current_amazon["confirmation_id"],
                current_amazon["shipment_name"],
                current_amazon["fresh_status"],
                current_amazon["country"],
                json.dumps(current_amazon["shipment_details"]),
                shipment_id,
            ),
        )
        flash("Amazon currently shows this USA FBA shipment as CANCELLED. Deduction from GlobalUSA is blocked.", "danger")
        return redirect(url_for("fba_usa_shipments") + f"#shipment-{shipment_id}")

    conn = get_db()
    if conn is None:
        flash("Database unavailable.", "danger")
        return redirect(url_for("fba_usa_shipments"))

    cur = None
    try:
        conn.autocommit = False
        cur = conn.cursor(dictionary=True)

        cur.execute(
            """
            SELECT id, plan_id, shipment_name, shipment_confirmation_id, amazon_shipment_id, status, shipment_status
            FROM fba_usa_shipments
            WHERE id = %s
            FOR UPDATE
            """,
            (shipment_id,),
        )
        shipment = cur.fetchone()
        if not shipment:
            conn.rollback()
            flash("USA FBA shipment not found.", "danger")
            return redirect(url_for("fba_usa_shipments"))
        if shipment["status"] == "deducted":
            conn.rollback()
            flash("This USA FBA shipment has already been deducted.", "warning")
            return redirect(url_for("fba_usa_shipments", status="all") + f"#shipment-{shipment_id}")

        try:
            refresh_fba_usa_shipment_from_amazon(cur, shipment, current_amazon=current_amazon)
        except Exception as e:
            conn.rollback()
            logging.exception("Could not verify USA FBA shipment %s with Amazon", shipment_id)
            flash(f"Cannot deduct USA FBA shipment before verifying current Amazon status and quantities: {e}", "danger")
            return redirect(url_for("fba_usa_shipments") + f"#shipment-{shipment_id}")

        cur.execute(
            """
            SELECT
                i.*,
                COALESCE(p.ProductTitle, i.product_title) AS display_title,
                COALESCE(pi.GlobalUSA, 0) AS GlobalUSA
            FROM fba_usa_shipment_items i
            LEFT JOIN ProductInfo p ON p.idProductInfo = i.idProductInfo
            LEFT JOIN ProductInventory pi ON pi.idProductInfo = i.idProductInfo
            WHERE i.shipment_id = %s
            FOR UPDATE
            """,
            (shipment_id,),
        )
        items = cur.fetchall()
        if not items:
            conn.rollback()
            flash("No products found for this USA FBA shipment.", "warning")
            return redirect(url_for("fba_usa_shipments") + f"#shipment-{shipment_id}")

        blockers = []
        prepared = []
        for item in items:
            label = item.get("display_title") or item.get("asin") or item.get("sku") or f"line {item['id']}"
            if not item.get("idProductInfo") or not item.get("inventory_item_id"):
                blockers.append(f"{label}: no matched ProductInfo/inventory item")
                continue

            quantity = int(item.get("quantity") or 0)
            multiplier = int(item.get("inventory_multiplier") or 1)
            if multiplier < 1:
                multiplier = 1
            deduct_units = quantity
            available = int(item.get("GlobalUSA") or 0)
            if deduct_units <= 0:
                blockers.append(f"{label}: quantity is zero")
            elif available < deduct_units:
                blockers.append(f"{label}: GlobalUSA has {available}, needs {deduct_units}")
            prepared.append((item, deduct_units, available, multiplier))

        if blockers:
            conn.rollback()
            flash("Cannot deduct USA FBA shipment. " + "; ".join(blockers), "danger")
            return redirect(url_for("fba_usa_shipments") + f"#shipment-{shipment_id}")

        for item, deduct_units, available, multiplier in prepared:
            new_globalusa = available - deduct_units
            lock_product_inventory_tx(cur, item["idProductInfo"])
            cur.execute(
                """
                UPDATE ProductInventory
                SET GlobalUSA = %s
                WHERE idProductInfo = %s
                """,
                (new_globalusa, item["idProductInfo"]),
            )
            log_audit_tx(
                cur,
                table="ProductInventory",
                action="PRODUCT_INVENTORY_FBA_USA_DEDUCT",
                product_id=item["idProductInfo"],
                old_data={
                    "GlobalUSA": available,
                    "fba_usa_shipment_id": shipment_id,
                    "amazon_shipment_id": shipment.get("amazon_shipment_id"),
                    "shipment_confirmation_id": shipment.get("shipment_confirmation_id"),
                },
                new_data={
                    "GlobalUSA": new_globalusa,
                    "deducted_units": deduct_units,
                    "quantity": int(item.get("quantity") or 0),
                    "inventory_multiplier": multiplier,
                },
            )
            cur.execute(
                """
                UPDATE fba_usa_shipment_items
                SET deducted_quantity = %s,
                    updated_at = NOW()
                WHERE id = %s
                """,
                (deduct_units, item["id"]),
            )

        cur.execute(
            """
            UPDATE fba_usa_shipments
            SET status = 'deducted',
                deducted_at = NOW(),
                deducted_by = %s,
                updated_at = NOW()
            WHERE id = %s
            """,
            (current_user.id, shipment_id),
        )
        conn.commit()
        flash("USA FBA shipment deducted from GlobalUSA.", "success")
        return redirect(url_for("fba_usa_shipments", status="all") + f"#shipment-{shipment_id}")
    except Exception as e:
        conn.rollback()
        logging.exception("Failed to deduct USA FBA shipment from GlobalUSA")
        flash(f"Could not deduct USA FBA shipment: {e}", "danger")
        return redirect(url_for("fba_usa_shipments") + f"#shipment-{shipment_id}")
    finally:
        try:
            conn.autocommit = True
            if cur is not None:
                cur.close()
        except Exception:
            pass
