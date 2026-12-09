"""Product creation, changes, and history."""

import json
import logging

from flask import abort, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import login_required

from db import execute_insert, execute_query, fetch_all, fetch_one, get_db
from forms import ProductDeleteForm, ProductInfoForm
from inventory_audit import _row_json_safe, log_audit_tx
from linked_product_pricing import LINKED_PRODUCT_PURCHASE_ID, insert_linked_product_purchase_detail
from product_deletion import mark_product_deleted, restore_marked_product


def delete_product_with_related_rows(idProductInfo, confirm_delete_locations=False):
    conn = get_db()
    if conn is None:
        raise RuntimeError("Database connection not established.")
    cursor = conn.cursor(dictionary=True)
    previous_autocommit = conn.autocommit
    try:
        conn.autocommit = False
        changed = mark_product_deleted(cursor, idProductInfo, log_audit_tx)
        conn.commit()
        return {"already_deleted": not changed}
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()
        conn.autocommit = previous_autocommit


@login_required
def product_creation():
    form = ProductInfoForm()

    if form.validate_on_submit():
        try:
            insert_inventory_query = """
                INSERT INTO Inventory (Importtoys)
                VALUES (%s)
            """
            new_inventory_id = execute_insert(insert_inventory_query, params=(0,))
            if not new_inventory_id:
                logging.error("Error getting new inventory item id when creating a new product")
                return redirect(url_for('product_creation'))
        except Exception as e:
            logging.error(f"Error inserting into Inventory: {e}")
            return redirect(url_for('product_creation'))

        # Collect the data from the form
        product_data = {
            'ProductTitle': form.title.data,
            'Image': form.image.data,
            'ASIN': form.asin.data,
            'Country': form.country.data,
            'Barcode': form.barcode.data,
            'Manufacturer': form.manufacturer.data,
            'ModelNumber': form.model_number.data,
            'HSCode': form.hs_code.data,
            'version_id': form.version_id.data,
            'Length': form.length.data,
            'Width': form.width.data,
            'Height': form.height.data,
            'Weight': form.weight.data,
            'AmountCarton': form.amount_carton.data,
            'Carton': form.carton.data,
            'usa_carton': form.usa_carton.data,
            'WeightCarton': form.weight_carton.data,
            'ProductNotes': form.product_notes.data,
            'fba_notes': form.fba_notes.data,
            'NeedsBattery': int(form.needs_battery.data) if form.needs_battery.data else 0,
            'BatteriesIncluded': int(form.batteries_included.data) if form.batteries_included.data else 0,
            'KindOfBattery': form.kind_of_battery.data,
            'BatteryAmount': form.battery_amount.data,
            'Image2': form.image2.data,
            'Image3': form.image3.data,
            'Image4': form.image4.data,
            'Image5': form.image5.data,
            'Image6': form.image6.data,
            'Image7': form.image7.data,
            'inventory_item_id': new_inventory_id
        }

        logging.debug(f"Received Product Data: {product_data}")

        # Calculate the volume if Length, Width, and Height are provided
        if product_data.get('Length') and product_data.get('Width') and product_data.get('Height'):
            try:
                product_data['Volume'] = float(product_data['Length']) * float(product_data['Width']) * float(product_data['Height'])
                logging.debug(f"Calculated Volume: {product_data['Volume']}")
            except (ValueError, TypeError) as e:
                logging.error(f"Error calculating volume: {e}")
                flash("Invalid dimensions provided for volume calculation.", "error")
                return redirect(url_for('product_creation'))
        else:
            product_data['Volume'] = None  # Or handle as per your business logic

        # Remove keys with None or empty string values to prevent overwriting with NULL
        product_data_cleaned = {k: v for k, v in product_data.items() if v not in [None, '']}
        logging.debug(f"Cleaned Product Data: {product_data_cleaned}")

        if not product_data_cleaned:
            flash("No valid data provided for product creation.", "warning")
            return redirect(url_for('product_creation'))

        # Construct parameterized INSERT query using execute_insert
        columns = ", ".join(product_data_cleaned.keys())
        placeholders = ", ".join(["%s"] * len(product_data_cleaned))
        insert_query = f"INSERT INTO ProductInfo ({columns}) VALUES ({placeholders})"
        insert_params = tuple(product_data_cleaned.values())
        logging.debug(f"Constructed INSERT Query: {insert_query}")
        logging.debug("Creating product with %d insert parameters", len(insert_params))

        # Execute the INSERT query using execute_insert
        inserted_id = execute_insert(insert_query, params=insert_params)

        if inserted_id:
            execute_query(
                "INSERT IGNORE INTO ProductInventory (idProductInfo) VALUES (%s)",
                (inserted_id,),
            )
            flash('Product created successfully!', 'success')
            logging.info(f"Product created successfully with ID {inserted_id}.")
            return redirect(url_for('product_creation'))  # Redirect to avoid form resubmission
        else:
            flash('Failed to create product.', 'error')
            logging.error(f"Failed to insert product with data: {product_data_cleaned}")

    else:
        if request.method == 'POST':
            logging.warning("Product form validation failed.")
            for field, errors in form.errors.items():
                for error in errors:
                    flash(f"Error in {getattr(form, field).label.text}: {error}", 'error')

    return render_template('product_creation.html', form=form)


@login_required
def product_history(idProductInfo):
    logging.debug(f"Accessing product_history route for idProductInfo: {idProductInfo}")

    try:
        # Fetch the inventory_item_id and ProductTitle from ProductInfo
        product_query = "SELECT inventory_item_id, ProductTitle FROM ProductInfo WHERE idProductInfo = %s"
        product = fetch_one(product_query, params=(idProductInfo,))

        if not product:
            logging.warning(f"Product with idProductInfo {idProductInfo} not found.")
            flash("Product not found.", "warning")
            return redirect(url_for('search_results'))

        inventory_item_id = product['inventory_item_id']
        product_title = product.get('ProductTitle', 'N/A')

        # Pagination parameters
        page = request.args.get('page', 1, type=int)
        per_page = 20  # Adjust as needed
        offset = (page - 1) * per_page

        # Combined audit query with LIMIT and OFFSET
        audit_query = """
            (
                SELECT
                    audit_id,
                    inventory_item_id,
                    user_id,
                    action,
                    changed_by,
                    changed_at,
                    old_data,
                    new_data,
                    'Inventory' AS source
                FROM
                    Inventory_Audit
                WHERE
                    inventory_item_id = %s
            )
            UNION ALL
            (
                SELECT
                    audit_id,
                    product_id AS inventory_item_id,
                    user_id,
                    action,
                    changed_by,
                    changed_at,
                    old_data,
                    new_data,
                    'ProductInfo' AS source
                FROM
                    ProductInfo_Audit
                WHERE
                    product_id = %s
            )
            UNION ALL
            (
                SELECT
                    audit_id,
                    idProductInfo AS inventory_item_id,
                    user_id,
                    action,
                    changed_by,
                    changed_at,
                    old_data,
                    new_data,
                    'ProductInventory' AS source
                FROM
                    ProductInventory_Audit
                WHERE
                    idProductInfo = %s
            )
            ORDER BY
                changed_at DESC
            LIMIT %s OFFSET %s
        """
        audit_records = fetch_all(
            audit_query,
            params=(inventory_item_id, idProductInfo, idProductInfo, per_page, offset),
        )
        logging.debug(f"Fetched {len(audit_records)} audit records for product ID {idProductInfo} on page {page}")

        # Parse JSON data and prepare inventory changes
        for record in audit_records:
            if record.get('old_data'):
                try:
                    record['old_data'] = json.loads(record['old_data'])
                except json.JSONDecodeError:
                    logging.error(f"JSON decoding failed for old_data in record {record['audit_id']}")
                    record['old_data'] = {}
            else:
                record['old_data'] = {}

            if record.get('new_data'):
                try:
                    record['new_data'] = json.loads(record['new_data'])
                except json.JSONDecodeError:
                    logging.error(f"JSON decoding failed for new_data in record {record['audit_id']}")
                    record['new_data'] = {}
            else:
                record['new_data'] = {}

            if record['source'] in ('Inventory', 'ProductInventory'):
                # Handle Inventory adjustments (+/- values with location names)
                old_inventory = record['old_data']
                new_inventory = record['new_data']
                record['inventory_changes'] = []

                # Define the locations and their display names
                locations = {
                    'Importtoys': 'Importtoys',
                    'reserved_usa': 'Reserved for USA containers',
                    'GlobalUSA': 'Global USA',
                    'Amazon': 'Amazon',
                    'Zapfilment': 'Zapfilment',
                    'outbound': 'outbound',
                    'printed_usa': 'printed_usa'
                }

                context = new_inventory.get('_context') or old_inventory.get('_context') or {}
                record['inventory_reason'] = context.get('reason') if isinstance(context, dict) else None

                for loc_key, loc_name in locations.items():
                    # Fetch quantities, defaulting to 0 if None or missing
                    old_qty = old_inventory.get(loc_key, 0)
                    new_qty = new_inventory.get(loc_key, 0)

                    # Ensure quantities are integers, defaulting to 0 if None
                    old_qty = old_qty if isinstance(old_qty, int) else 0
                    new_qty = new_qty if isinstance(new_qty, int) else 0

                    if new_qty != old_qty:
                        diff = new_qty - old_qty
                        record['inventory_changes'].append({
                            'location': loc_name,
                            'diff': diff,
                            'old_qty': old_qty,
                            'new_qty': new_qty
                        })

        # Count total records for pagination
        count_query = """
            SELECT COUNT(*) AS total FROM (
                (
                    SELECT audit_id FROM Inventory_Audit WHERE inventory_item_id = %s
                )
                UNION ALL
                (
                    SELECT audit_id FROM ProductInfo_Audit WHERE product_id = %s
                )
                UNION ALL
                (
                    SELECT audit_id FROM ProductInventory_Audit WHERE idProductInfo = %s
                )
            ) AS combined_audits
        """
        count_result = fetch_one(
            count_query,
            params=(inventory_item_id, idProductInfo, idProductInfo),
        )
        total_records = count_result['total'] if count_result else 0
        total_pages = (total_records + per_page - 1) // per_page if per_page else 1
        page = max(1, min(page, total_pages)) if total_pages > 0 else 1

        logging.debug(f"Total audit records: {total_records}, Total pages: {total_pages}, Current page: {page}")

        return render_template(
            'product_history.html',
            product_id=idProductInfo,
            product_title=product_title,
            audit_records=audit_records,
            page=page,
            per_page=per_page,
            total_pages=total_pages
        )

    except Exception as e:
        current_app.logger.exception(f"Error fetching audit history for product ID {idProductInfo}: {e}")
        flash("An error occurred while fetching the adjustment history.", "error")
        return redirect(url_for('product_detail', idProductInfo=idProductInfo))


@login_required
def audit_logs():
    """
    Show every audit entry, optionally filtered by product_id or stelling_id.
    Usage:
      /audit               — all entries
      /audit?product_id=5  — only for product 5
      /audit?stelling_id=7 — only for stelling 7
      /audit?product_id=5&stelling_id=7
    """
    product_id = request.args.get('product_id', type=int)
    stelling_id = request.args.get('stelling_id', type=int)

    # Build WHERE clauses
    clauses = []
    params  = []
    if product_id:
        clauses.append("a.product_id = %s")
        params.append(product_id)
    if stelling_id:
        clauses.append("a.stelling_id = %s")
        params.append(stelling_id)

    # Core query: join in the human-readable names
    query = """
        SELECT
          a.audit_id,
          a.changed_at,
          a.changed_by,
          a.action,
          a.stelling_id,
          a.product_id,
          p.idProductInfo   AS product_id,
          p.ProductTitle    AS product_title,
          s.StellingId      AS stelling_id,
          s.StellingNaam    AS stelling_name,
          s.Location       AS location,
          a.old_data,
          a.new_data
        FROM stellinginhoud_audit a
        LEFT JOIN ProductInfo p ON a.product_id   = p.idProductInfo
        LEFT JOIN stellingen    s ON a.stelling_id = s.StellingId
    """
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY a.changed_at DESC LIMIT 500"

    logs = fetch_all(query, tuple(params))
    return render_template('audit_logs.html',
                           logs=logs,
                           product_id=product_id,
                           stelling_id=stelling_id)


@login_required
def deleted_products():
    logging.debug("Accessing deleted_products route.")

    try:
        # Group the audit history once; a correlated MAX rescans it for every deletion.
        delete_query = """
            SELECT
                a.audit_id, a.product_id, a.changed_by, a.changed_at,
                JSON_UNQUOTE(JSON_EXTRACT(a.old_data, '$.ASIN')) AS asin,
                JSON_UNQUOTE(JSON_EXTRACT(a.old_data, '$.ProductTitle')) AS product_title
            FROM ProductInfo_Audit a
            JOIN (
                SELECT MAX(audit_id) AS audit_id FROM ProductInfo_Audit
                WHERE action = 'DELETE' GROUP BY product_id
            ) latest ON latest.audit_id = a.audit_id
            WHERE NOT EXISTS (
                  SELECT 1 FROM ProductInfo p
                  WHERE p.idProductInfo = a.product_id AND p.deleted_at IS NULL
              )
            ORDER BY a.changed_at DESC
        """
        deleted_records = fetch_all(delete_query, params=())
        logging.debug(f"Fetched {len(deleted_records)} deleted product records.")

        return render_template(
            'deleted_products.html',
            deleted_records=deleted_records
        )

    except Exception as e:
        current_app.logger.exception(f"Error fetching deleted products: {e}")
        flash("An error occurred while fetching deleted products.", "error")
        return redirect(url_for('search_results'))


@login_required
def deleted_product_details(audit_id):
    record = fetch_one("""
        SELECT audit_id, product_id, action, changed_by, changed_at, old_data
        FROM ProductInfo_Audit WHERE audit_id = %s AND action = 'DELETE'
    """, (audit_id,))
    if not record:
        abort(404)
    if isinstance(record.get('old_data'), str):
        record['old_data'] = json.loads(record['old_data'])
    record['changed_at'] = str(record['changed_at']) if record.get('changed_at') else None
    return jsonify(record)


@login_required
def restore_product():
    audit_id = request.form.get('audit_id')
    if not audit_id:
        flash("No product specified for restoration.", "error")
        return redirect(url_for('deleted_products'))

    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    previous_autocommit = conn.autocommit
    try:
        conn.autocommit = False
        # ----- restore ProductInfo (all fields) -----
        cursor.execute(
            """
            SELECT product_id, old_data, changed_at
            FROM ProductInfo_Audit
            WHERE audit_id = %s AND action = 'DELETE'
            """,
            (audit_id,)
        )
        record = cursor.fetchone()
        if not record:
            flash("Deleted product record not found.", "error")
            conn.rollback()
            return redirect(url_for('deleted_products'))

        cursor.execute("SELECT * FROM ProductInfo WHERE idProductInfo = %s FOR UPDATE", (record["product_id"],))
        retained = cursor.fetchone()
        if retained:
            if retained.get("deleted_at") is None:
                conn.rollback()
                flash("Product is already restored.", "info")
            else:
                restore_marked_product(cursor, retained, audit_id, log_audit_tx)
                conn.commit()
                flash("Product restored successfully.", "success")
            return redirect(url_for('deleted_products'))

        try:
            product_data = json.loads(record["old_data"]) or {}
        except Exception:
            flash("Error parsing product data.", "error")
            conn.rollback()
            return redirect(url_for('deleted_products'))

        idProductInfo = record["product_id"]
        product_data["idProductInfo"] = idProductInfo
        product_data["deleted_at"] = None

        # Ensure Inventory row
        inv_id = product_data.get("inventory_item_id")
        if inv_id:
            cursor.execute("SELECT 1 FROM Inventory WHERE inventory_item_id = %s", (inv_id,))
            if not cursor.fetchone():
                cursor.execute("INSERT INTO Inventory (inventory_item_id) VALUES (%s)", (inv_id,))
        else:
            cursor.execute("INSERT INTO Inventory () VALUES ()")
            inv_id = cursor.lastrowid
            product_data["inventory_item_id"] = inv_id

        # Dynamic upsert for ProductInfo
        cursor.execute(
            """
            SELECT COLUMN_NAME
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'ProductInfo'
            """
        )
        cols = {r["COLUMN_NAME"] for r in cursor.fetchall()}

        fields, values = [], []
        for c in cols:
            if c in product_data:
                fields.append(c)
                values.append(product_data[c])
        if "idProductInfo" not in fields:
            fields.insert(0, "idProductInfo")
            values.insert(0, idProductInfo)
        if "inventory_item_id" not in fields:
            fields.append("inventory_item_id")
            values.append(inv_id)

        placeholders = ", ".join(["%s"] * len(fields))
        cols_csv = ", ".join(fields)

        cursor.execute(
            f"INSERT INTO ProductInfo ({cols_csv}) VALUES ({placeholders})",
            tuple(values)
        )
        cursor.execute(
            "INSERT IGNORE INTO ProductInventory (idProductInfo) VALUES (%s)",
            (idProductInfo,),
        )

        # Restore only stelling rows that were removed as part of this selected
        # product deletion. Older stellinginhoud_audit rows represent historical
        # location changes and must not be replayed.
        cursor.execute(
            """
            SELECT old_data
            FROM stellinginhoud_audit
            WHERE product_id = %s
              AND action = 'DELETE'
              AND changed_at BETWEEN DATE_SUB(%s, INTERVAL 60 SECOND)
                                 AND DATE_ADD(%s, INTERVAL 60 SECOND)
            ORDER BY changed_at ASC, audit_id ASC
            """,
            (idProductInfo, record["changed_at"], record["changed_at"])
        )
        audit_rows = cursor.fetchall()

        snapshots = []
        for r in audit_rows:
            if not r["old_data"]:
                continue

            try:
                snap = json.loads(r["old_data"])
            except Exception:
                continue

            # normalize keys to match table columns
            snapshots.append({
                "idProductInfo": snap.get("idProductInfo", idProductInfo),
                "StellingId": snap.get("StellingId"),
                "Stickered": snap.get("Stickered", 0),
                "IsLarge": snap.get("IsLarge", 0),
            })

        # Deduplicate by live table identity. Do not reuse old stellinginhoud.id:
        # if an old audit id ever conflicts, upserting by it can move another row.
        seen = set()
        unique_snaps = []
        for s in snapshots:
            key = (s.get("idProductInfo"), s.get("StellingId"))
            if key in seen:
                continue
            seen.add(key)
            unique_snaps.append(s)

        # Ensure stellingen rows exist, then upsert stellinginhoud
        for s in unique_snaps:
            stelling_id = s.get("StellingId")
            if not stelling_id:
                continue  # can't restore without a location id

            cursor.execute("SELECT 1 FROM stellingen WHERE StellingId = %s", (stelling_id,))
            if not cursor.fetchone():
                # Location is NOT NULL in schema; use a placeholder if we must recreate
                cursor.execute(
                    """
                    INSERT INTO stellingen (StellingId, Location, StellingNaam)
                    VALUES (%s, %s, %s)
                    ON DUPLICATE KEY UPDATE Location = Location
                    """,
                    (stelling_id, "UNKNOWN", None)
                )

            cursor.execute(
                """
                SELECT id
                FROM stellinginhoud
                WHERE idProductInfo = %s AND StellingId = %s
                LIMIT 1
                """,
                (s.get("idProductInfo"), s.get("StellingId"))
            )
            existing_stelling_row = cursor.fetchone()

            if existing_stelling_row:
                cursor.execute(
                    """
                    UPDATE stellinginhoud
                    SET Stickered = %s, IsLarge = %s
                    WHERE id = %s
                    """,
                    (s.get("Stickered", 0), s.get("IsLarge", 0), existing_stelling_row["id"])
                )
            else:
                cursor.execute(
                    """
                    INSERT INTO stellinginhoud (idProductInfo, StellingId, Stickered, IsLarge)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (s.get("idProductInfo"), s.get("StellingId"),
                     s.get("Stickered", 0), s.get("IsLarge", 0))
                )

        conn.commit()
        if unique_snaps:
            flash(f"Product and {len(unique_snaps)} stelling location(s) restored successfully.", "success")
        else:
            flash("Product restored successfully. No stelling locations existed at deletion time.", "success")

    except Exception as e:
        conn.rollback()
        current_app.logger.exception("Failed to restore product/stellinginhoud: %s", e)
        flash("An error occurred during restoration.", "error")
    finally:
        cursor.close()
        conn.autocommit = previous_autocommit

    return redirect(url_for('deleted_products'))


def delete_products():
    selected_ids = request.form.getlist('selected_products')
    if not selected_ids:
        flash("No products selected for deletion.", "error")
        return redirect(url_for('search_results'))

    errors = []
    for id_str in selected_ids:
        try:
            idProductInfo = int(id_str)
        except ValueError:
            errors.append(f"Invalid product ID: {id_str}")
            continue

        try:
            product = fetch_one(
                "SELECT * FROM ProductInfo WHERE idProductInfo = %s",
                (idProductInfo,)
            )
            if not product:
                errors.append(f"Product with ID {idProductInfo} not found.")
                continue

            delete_product_with_related_rows(idProductInfo, confirm_delete_locations=False)
            logging.info(f"Deleted product {idProductInfo} successfully.")
        except Exception as e:
            current_app.logger.exception(f"Error deleting product ID {idProductInfo}: {e}")
            errors.append(f"Error deleting product ID {idProductInfo}: {e}")

    if errors:
        for error in errors:
            flash(error, "error")
    else:
        flash("Selected products have been deleted.", "success")

    return redirect(url_for('search_results'))


def delete_product(idProductInfo):
    delete_form = ProductDeleteForm()
    if delete_form.validate_on_submit():
        try:
            confirm_delete_locations = request.form.get("confirm_delete_locations") == "1"
            result = delete_product_with_related_rows(
                idProductInfo,
                confirm_delete_locations=confirm_delete_locations
            )
            flash("Product is already deleted." if result["already_deleted"] else "Product deleted successfully.", "success")
            logging.info("Product deleted successfully.")
            return redirect(url_for('search_results'))  # Redirect to the search page or wherever makes sense
        except PermissionError as e:
            flash(str(e), "warning")
            return redirect(url_for('product_detail', idProductInfo=idProductInfo))
        except Exception as e:
            current_app.logger.exception(f"Error deleting product ID {idProductInfo}: {e}")
            flash("An error occurred while deleting the product.", "error")
            return redirect(url_for('product_detail', idProductInfo=idProductInfo))
    else:
        flash('Invalid submission. Please try again.', 'error')
        return redirect(url_for('product_detail', idProductInfo=idProductInfo))


@login_required
def add_product_set(idProductInfo):
    set_asin = (request.form.get("set_asin") or "").strip().upper()
    set_amount_raw = (request.form.get("set_amount") or "").strip()

    if not set_asin:
        flash("ASIN is required.", "error")
        return redirect(url_for("product_detail", idProductInfo=idProductInfo))

    try:
        set_amount = int(set_amount_raw)
    except ValueError:
        flash("Set amount must be a number.", "error")
        return redirect(url_for("product_detail", idProductInfo=idProductInfo))

    if set_amount < 1:
        flash("Amount must be at least 1.", "error")
        return redirect(url_for("product_detail", idProductInfo=idProductInfo))

    conn = get_db()
    if conn is None:
        flash("Database unavailable. The linked product was not created.", "error")
        return redirect(url_for("product_detail", idProductInfo=idProductInfo))

    cursor = None
    try:
        conn.autocommit = False
        cursor = conn.cursor(dictionary=True)

        cursor.execute("""
            SELECT *
            FROM ProductInfo
            WHERE idProductInfo = %s
            FOR UPDATE
        """, (idProductInfo,))
        original = cursor.fetchone()

        if not original or original.get("deleted_at"):
            conn.rollback()
            flash("Original product not found or deleted.", "error")
            return redirect(url_for("product_detail", idProductInfo=idProductInfo))

        cursor.execute("""
            SELECT idProductInfo, ProductTitle, ASIN, ASIN_US
            FROM ProductInfo
            WHERE ASIN = %s OR ASIN_US = %s
            FOR UPDATE
        """, (set_asin, set_asin))
        matching_products = cursor.fetchall() or []

        source_us_asin = (original.get("ASIN_US") or "").strip().upper()
        migrates_source_us_asin = (
            set_amount == 1
            and source_us_asin == set_asin
        )

        conflict = None
        for match in matching_products:
            match_id = int(match["idProductInfo"])
            matches_primary_asin = (
                (match.get("ASIN") or "").strip().upper() == set_asin
            )
            matches_us_asin = (
                (match.get("ASIN_US") or "").strip().upper() == set_asin
            )

            if matches_primary_asin:
                conflict = (match, "ASIN")
                break

            if matches_us_asin and match_id == idProductInfo:
                if migrates_source_us_asin:
                    continue
                conn.rollback()
                flash(
                    f"ASIN {set_asin} is already this product's US ASIN. "
                    "Use amount 1 to create the linked US version.",
                    "error",
                )
                return redirect(
                    url_for("product_detail", idProductInfo=idProductInfo)
                )

            if matches_us_asin:
                conflict = (match, "ASIN_US")
                break

        if conflict:
            conn.rollback()
            match, matched_field = conflict
            owner_title = match.get("ProductTitle") or "Untitled product"
            flash(
                f'ASIN {set_asin} is already used in {matched_field} by '
                f'"{owner_title}" (product {match["idProductInfo"]}).',
                "error",
            )
            return redirect(url_for("product_detail", idProductInfo=idProductInfo))

        cursor.execute("SELECT purchase_id FROM Purchases WHERE purchase_id = %s", (LINKED_PRODUCT_PURCHASE_ID,))
        if not cursor.fetchone():
            conn.rollback()
            flash(f"Purchase {LINKED_PRODUCT_PURCHASE_ID} is missing. The linked product was not created.", "error")
            return redirect(url_for("product_detail", idProductInfo=idProductInfo))

        base_title = original.get("ProductTitle") or ""
        title_suffix = "US" if set_amount == 1 else f"Set of {set_amount}"
        new_title = f"{base_title} - {title_suffix}" if base_title else title_suffix

        if set_amount == 1:
            if migrates_source_us_asin:
                cursor.execute("""
                    UPDATE ProductInfo
                    SET ASIN_US = NULL
                    WHERE idProductInfo = %s
                """, (idProductInfo,))

                updated_original = dict(original)
                updated_original["ASIN_US"] = None
                log_audit_tx(
                    cursor,
                    table="ProductInfo",
                    action="UPDATE",
                    product_id=idProductInfo,
                    old_data=_row_json_safe(original),
                    new_data=_row_json_safe(updated_original),
                )

            cloned_product = dict(original)
            cloned_product.pop("idProductInfo", None)
            cloned_product.update({
                "ASIN": set_asin,
                "ASIN_US": None,
                "ProductTitle": new_title,
                "inventory_multiplier": 1,
            })

            clone_columns = list(cloned_product.keys())
            quoted_columns = ", ".join(f"`{column}`" for column in clone_columns)
            placeholders = ", ".join(["%s"] * len(clone_columns))
            cursor.execute(
                f"""
                INSERT INTO ProductInfo ({quoted_columns})
                VALUES ({placeholders})
                """,
                tuple(cloned_product[column] for column in clone_columns),
            )
        else:
            cursor.execute("""
                INSERT INTO ProductInfo (
                    ProductTitle,
                    ASIN,
                    inventory_item_id,
                    inventory_multiplier
                )
                VALUES (%s, %s, %s, %s)
            """, (
                new_title,
                set_asin,
                original.get("inventory_item_id"),
                set_amount,
            ))

        new_product_id = cursor.lastrowid
        cursor.execute(
            "INSERT INTO ProductInventory (idProductInfo) VALUES (%s)",
            (new_product_id,),
        )
        purchase_price = insert_linked_product_purchase_detail(cursor, original, new_product_id, set_amount)
        cursor.execute(
            "SELECT * FROM ProductInfo WHERE idProductInfo = %s",
            (new_product_id,),
        )
        new_product = cursor.fetchone()
        log_audit_tx(
            cursor,
            table="ProductInfo",
            action="INSERT",
            product_id=new_product_id,
            old_data=None,
            new_data=_row_json_safe(new_product),
        )

        conn.commit()
        logging.info(
            "Created linked product %s from source product %s with multiplier %s.",
            new_product_id,
            idProductInfo,
            set_amount,
        )

    except Exception:
        conn.rollback()
        current_app.logger.exception(
            "Failed creating linked product from source product %s.",
            idProductInfo,
        )
        flash("Failed to create linked product. No changes were saved.", "error")
        return redirect(url_for("product_detail", idProductInfo=idProductInfo))
    finally:
        try:
            conn.autocommit = True
            if cursor is not None:
                cursor.close()
        except Exception:
            pass

    if set_amount == 1:
        flash(
            "US product created with the source product details and linked inventory.",
            "success",
        )
    else:
        flash(f"Set product created: Set of {set_amount}.", "success")
    if purchase_price is None:
        flash(f"No source purchase price was found. The new line on purchase {LINKED_PRODUCT_PURCHASE_ID} needs a price.", "warning")
    return redirect(url_for("product_detail", idProductInfo=new_product_id))
