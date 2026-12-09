"""Product details, inventory editing, and sales panels."""

import logging
import os

from flask import abort, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import login_required

from db import execute_query, fetch_all, fetch_one
from forms import InventoryForm, ProductDeleteForm, ProductInfoForm, UpdateImporttoysForm
from inventory_audit import log_audit
from product_fba_history import active_container_item_total, merge_fba_history
from product_inventory import (
    fetch_product_inventory_row, get_inventory_multiplier, inventory_sets_to_units,
    inventory_units_to_sets, log_product_inventory_form_update, update_all_inventories,
)
from product_locations import load_location_groups
from product_queries import (
    estimate_3month_sales_from_rank, get_aggregated_sales_data, get_product_amazon_listing_context,
    get_product_detail_sales_payload,
)
from routes.product_uploads import handle_product_main_pdf_upload, handle_product_photo_upload


def handle_product_detail_post(idProductInfo, product, product_form, inventory_form, inventory_multiplier):
    logging.debug("Received product_detail POST request.")

    if "product_form_submit" in request.form:
        return handle_product_form_submit(idProductInfo, product, product_form)

    if "inventory_form_submit" in request.form:
        return handle_inventory_form_submit(
            idProductInfo,
            product,
            inventory_form,
            inventory_multiplier
        )

    if "upload_photo_submit" in request.form:
        return handle_product_photo_upload(idProductInfo)

    if "upload_pdf_submit" in request.form:
        return handle_product_main_pdf_upload(idProductInfo)

    flash("Unknown product action.", "warning")
    return redirect(url_for("product_detail", idProductInfo=idProductInfo))


def handle_product_form_submit(idProductInfo, product, product_form):
    logging.debug("Processing Product Form Submission.")

    if not product_form.validate_on_submit():
        logging.warning("Product form validation failed.")
        for field, errors in product_form.errors.items():
            for error in errors:
                flash(f"Error in {getattr(product_form, field).label.text}: {error}", "error")
        return redirect(url_for("product_detail", idProductInfo=idProductInfo))

    product_data = {
        "ProductTitle": product_form.title.data,
        "ASIN": product_form.asin.data,
        "ASIN_US": product_form.asin_us.data,
        "Manufacturer": product_form.manufacturer.data,
        "Barcode": product_form.barcode.data,
        "Country": product_form.country.data,
        "Modelnumber": product_form.model_number.data,
        "HSCode": product_form.hs_code.data,
        "version_id": product_form.version_id.data,
        "Length": product_form.length.data,
        "Width": product_form.width.data,
        "Height": product_form.height.data,
        "Weight": product_form.weight.data,
        "AmountCarton": product_form.amount_carton.data,
        "Carton": product_form.carton.data,
        "usa_carton": product_form.usa_carton.data,
        "WeightCarton": product_form.weight_carton.data,
        "ProductNotes": product_form.product_notes.data,
        "fba_notes": product_form.fba_notes.data,
        "NeedsBattery": int(product_form.needs_battery.data) if product_form.needs_battery.data else 0,
        "BatteriesIncluded": int(product_form.batteries_included.data) if product_form.batteries_included.data else 0,
        "KindOfBattery": product_form.kind_of_battery.data,
        "BatteryAmount": product_form.battery_amount.data,
        "Image": product_form.image.data,
        "Image2": product_form.image2.data,
        "Image3": product_form.image3.data,
        "Image4": product_form.image4.data,
        "Image5": product_form.image5.data,
        "Image6": product_form.image6.data,
        "Image7": product_form.image7.data,
    }

    if product_data.get("Length") and product_data.get("Width") and product_data.get("Height"):
        try:
            product_data["Volume"] = (
                float(product_data["Length"])
                * float(product_data["Width"])
                * float(product_data["Height"])
            )
        except (ValueError, TypeError) as e:
            logging.error(f"Error calculating volume: {e}")
            flash("Invalid dimensions provided for volume calculation.", "error")
            return redirect(url_for("product_detail", idProductInfo=idProductInfo))

    product_data_cleaned = {
        key: (None if value == "" else value)
        for key, value in product_data.items()
    }

    old_data = {
        key: product.get(key)
        for key in product_data_cleaned.keys()
    }

    set_clause = ", ".join([f"{key} = %s" for key in product_data_cleaned.keys()])
    update_query = f"UPDATE ProductInfo SET {set_clause} WHERE idProductInfo = %s"
    update_params = tuple(product_data_cleaned.values()) + (idProductInfo,)

    success = execute_query(update_query, params=update_params)

    if not success:
        flash("Failed to update product information.", "error")
        return redirect(url_for("product_detail", idProductInfo=idProductInfo))

    updated_product = fetch_one(
        "SELECT * FROM ProductInfo WHERE idProductInfo = %s",
        (idProductInfo,)
    )

    new_data = {
        key: updated_product.get(key)
        for key in product_data_cleaned.keys()
    }

    log_audit(
        table="ProductInfo",
        action="UPDATE",
        product_id=idProductInfo,
        old_data=old_data,
        new_data=new_data
    )

    flash("Product information updated successfully.", "success")
    return redirect(url_for("product_detail", idProductInfo=idProductInfo))


def handle_inventory_form_submit(idProductInfo, product, inventory_form, inventory_multiplier):
    logging.debug("Processing Inventory Form Submission.")

    current_inventory = fetch_product_inventory_row(idProductInfo)

    if not current_inventory:
        flash("Inventory item not found.", "error")
        return redirect(url_for("product_detail", idProductInfo=idProductInfo))

    old_data = {
        "Importtoys": current_inventory["Importtoys"],
        "GlobalUSA": current_inventory["GlobalUSA"],
        "Amazon": current_inventory["Amazon"],
        "Zapfilment": current_inventory["Zapfilment"],
        "outbound": current_inventory["outbound"],
        "printed_usa": current_inventory["printed_usa"],
    }

    adjustment_fields = {
        "Importtoys": "adjust_Importtoys",
        "GlobalUSA": "adjust_GlobalUSA",
        "Amazon": "adjust_Amazon",
        "Zapfilment": "adjust_Zapfilment",
        "outbound": "adjust_outbound",
        "printed_usa": "adjust_printed_usa",
    }

    inventory_data = {}
    has_adjustment = False

    for db_field, form_field in adjustment_fields.items():
        raw_adjustment = request.form.get(form_field)

        if raw_adjustment is None or str(raw_adjustment).strip() == "":
            continue

        has_adjustment = True

        try:
            adjustment_quantity = int(raw_adjustment)
        except ValueError:
            flash(f"Invalid adjustment for {db_field}.", "error")
            return redirect(url_for("product_detail", idProductInfo=idProductInfo))

        current_units = int(current_inventory.get(db_field) or 0)
        adjustment_units = (
            adjustment_quantity * inventory_multiplier
            if db_field == "Importtoys"
            else adjustment_quantity
        )
        new_units = current_units + adjustment_units

        if new_units < 0:
            flash(f"{db_field} cannot go below zero.", "error")
            return redirect(url_for("product_detail", idProductInfo=idProductInfo))

        inventory_data[db_field] = new_units

    if not has_adjustment:
        if inventory_multiplier != 1:
            flash("For set products, use the Adjust fields.", "warning")
            return redirect(url_for("product_detail", idProductInfo=idProductInfo))

        if not inventory_form.validate_on_submit():
            logging.warning("Inventory form validation failed.")
            for field, errors in inventory_form.errors.items():
                for error in errors:
                    flash(f"Error in {getattr(inventory_form, field).label.text}: {error}", "error")
            return redirect(url_for("product_detail", idProductInfo=idProductInfo))

        raw_quantities = {
            "Importtoys": inventory_form.importtoys.data,
            "GlobalUSA": inventory_form.globalusa.data,
            "Amazon": inventory_form.amazon.data,
            "Zapfilment": inventory_form.zapfilment.data,
            "outbound": inventory_form.outbound.data,
            "printed_usa": inventory_form.printed_usa.data,
        }

        for key, value in raw_quantities.items():
            if value is not None and str(value).strip() != "":
                inventory_data[key] = int(value)

    if not inventory_data:
        flash("No inventory change entered.", "warning")
        return redirect(url_for("product_detail", idProductInfo=idProductInfo))

    success, message = update_all_inventories(
        product["inventory_item_id"],
        inventory_data,
        product_id=idProductInfo,
    )

    if not success:
        flash(message, "error")
        return redirect(url_for("product_detail", idProductInfo=idProductInfo))

    updated_inventory = fetch_product_inventory_row(idProductInfo)

    new_data = {
        "Importtoys": updated_inventory["Importtoys"],
        "GlobalUSA": updated_inventory["GlobalUSA"],
        "Amazon": updated_inventory["Amazon"],
        "Zapfilment": updated_inventory["Zapfilment"],
        "outbound": updated_inventory["outbound"],
        "printed_usa": updated_inventory["printed_usa"],
    }

    log_product_inventory_form_update(
        product["inventory_item_id"],
        idProductInfo,
        old_data,
        new_data,
    )

    flash(message, "success")
    return redirect(url_for("product_detail", idProductInfo=idProductInfo))


@login_required
def product_detail(idProductInfo):
    logging.debug(f"Accessing product_detail route for idProductInfo: {idProductInfo}")
    delete_form = ProductDeleteForm()

    # Validate that idProductInfo is a positive integer
    if idProductInfo <= 0:
        logging.warning(f"Invalid idProductInfo received: {idProductInfo}")
        flash("Invalid product ID.", "error")
        abort(404)

    try:
        # ---------------------------------------------------
        # 0. Determine selected marketplace
        # ---------------------------------------------------
        marketplace = request.args.get('marketplace', 'DE').upper()
        valid_codes = {
            'DE': 'A1PA6795UKMFR9',  # Germany
            'UK': 'A1F83G8C2ARO7P',  # United Kingdom
            'FR': 'A13V1IB3VIYZZH',  # France
            'ES': 'A1RKKUPIHCS9HS',  # Spain
            'IT': 'APJ6JRA9NG5V4',    # Italy
            'BE': 'AMEN7PMS3EDWL',  # Belgium
            'PL': 'A1C3SOZRARQ6R3',  # Poland
            'NL': 'A1805IZSGTT6HS',  # Netherlands
            'SE': 'A2NODRKZP88ZB9',  # Sweden
            'TR': 'A33AVAJ2PDY3EV',  # Turkey
        }
        if marketplace not in valid_codes:
            logging.warning(f"Invalid marketplace code: {marketplace}, defaulting to DE")
            marketplace = 'DE'
        marketplace_id = valid_codes[marketplace]
        logging.debug(f"Using marketplace {marketplace} ({marketplace_id})")

        # ---------------------------------------------------
        # 1. Fetch Local Product from our ProductInfo table
        # ---------------------------------------------------
        product_query = """
            SELECT *
            FROM ProductInfo
            WHERE idProductInfo = %s
        """
        product_params = (idProductInfo,)
        products = fetch_all(product_query, params=product_params)
        logging.debug(f"Product Query Response: {products}")
        doc_rows = fetch_all("""
            SELECT id, doc_type, filename, original_filename, is_primary, uploaded_at
            FROM product_pdf_documents
            WHERE idProductInfo = %s
            ORDER BY doc_type ASC, is_primary DESC, uploaded_at DESC, id DESC
        """, (idProductInfo,)) or []

        docs_by_type = {}
        for row in doc_rows:
            doc_type = row['doc_type']
            docs_by_type.setdefault(doc_type, [])
            docs_by_type[doc_type].append(row)

        if not products:
            logging.warning(f"No product found with idProductInfo: {idProductInfo}")
            flash("Product not found.", "warning")
            # Pass default values for variables expected by the template
            return render_template(
                'product_detail.html',
                product=None,
                chart_labels=[],         # Default empty list for the chart labels
                chart_units_sold=[],     # Default empty list for units sold
                chart_total_sales=[],    # Default empty list for total sales (if used)
                period='past_month',     # Default period value
                inventory=None,
                product_form=ProductInfoForm(),
                inventory_form=InventoryForm(),
                catalog_data=[],
                listings_data=[],
                sales_data=[],
                delete_form=delete_form,
                custom_start=None,
                custom_end=None,
                sku=None,
                skus_data=[],
                docs_by_type={}
            )

        product = products[0]
        deleted_audit = fetch_one(
            "SELECT audit_id FROM ProductInfo_Audit WHERE product_id=%s AND action='DELETE' "
            "ORDER BY audit_id DESC LIMIT 1", (idProductInfo,)
        ) if product.get('deleted_at') else None
        product['NeedsBattery'] = bool(product.get('NeedsBattery', False))
        product['BatteriesIncluded'] = bool(product.get('BatteriesIncluded', False))

        inventory_multiplier = get_inventory_multiplier(product)
        logging.debug(f"Fetched Product Data: {product}")
        product['country'] = product.get('Country')
        product['carton'] = product.get('Carton')
        # Initialize the product form with the fetched data
        product_form = ProductInfoForm(data=product)



        if request.method == 'POST':
            # Let the form process the submitted data
            product_form = ProductInfoForm(request.form)
        else:
            # Pre-populate the form on GET
            product_form = ProductInfoForm(data=product)
            product_form.kind_of_battery.data = product.get('KindOfBattery')
        # ---------------------------------------------------
        # 2. Fetch Local Inventory Info (if any)
        # ---------------------------------------------------
        inventory = fetch_product_inventory_row(idProductInfo)
        logging.debug(f"Inventory Query Response: {inventory}")

        if not inventory:
            logging.warning(f"No inventory found for inventory_item_id: {product['inventory_item_id']}")
            flash("Inventory data not found.", "warning")
            inventory = None
            inventory_display = None
        else:
            inventory_display = inventory_units_to_sets(inventory, inventory_multiplier)
            logging.debug(f"Fetched Inventory Data: {inventory}")
            logging.debug(f"Display Inventory Data: {inventory_display}")

        inventory_form = InventoryForm()

        if request.method == "POST":
            inventory_form = InventoryForm(request.form)
        elif inventory_display:
            inventory_form.importtoys.data = inventory_display.get("Importtoys")
            inventory_form.reserved_usa.data = inventory_display.get("reserved_usa")
            inventory_form.globalusa.data = inventory_display.get("GlobalUSA")
            inventory_form.amazon.data = inventory_display.get("Amazon")
            inventory_form.zapfilment.data = inventory_display.get("Zapfilment")
            inventory_form.outbound.data = inventory_display.get("outbound")
            inventory_form.printed_usa.data = inventory_display.get("printed_usa")

        # 3. 4. 5. ...

        catalog_data, skus_data, listings_data = get_product_amazon_listing_context(
            product,
            marketplace_id
        )

        # ---------------------------------------------------
        # 6. Sales Data temporarily disabled for faster page load
        # ---------------------------------------------------
        period = request.args.get('period', 'past_month')
        custom_start = request.args.get('custom_start')
        custom_end = request.args.get('custom_end')
        sku = request.args.get('sku')
        default_sku = None

        table_data = []
        chart_labels = []
        chart_units_sold = []
        chart_total_sales = []

        if request.method == "POST":
            result = handle_product_detail_post(
                idProductInfo=idProductInfo,
                product=product,
                product_form=product_form,
                inventory_form=inventory_form,
                inventory_multiplier=inventory_multiplier
            )

            if result:
                return result


    except Exception as e:
        logging.exception(f"Unexpected error in product_detail route for idProductInfo={idProductInfo}: {e}")
        flash("An unexpected error occurred. Please check the logs.", "error")
        abort(500)

    # ---------------------------------------------------
    # Retrieve Uploaded Photos for this Product
    # ---------------------------------------------------
    photo_folder = current_app.config['UPLOAD_FOLDER']
    photo_files = []
    try:
        for filename in os.listdir(photo_folder):
            if filename.startswith(f"{idProductInfo}_"):
                photo_files.append(filename)
    except Exception as e:
        logging.error("Error listing photo files: " + str(e))

    purchase_history = fetch_all("""
        SELECT
          pd.quantity_ordered,
          pd.price_per_unit,
          pd.location,
          pd.currency,
          p.date_of_purchase,
          -- grab the most recent receive date for this product (if any)
          ( SELECT MAX(rp.received_date)
            FROM ReceivedProducts rp
            WHERE rp.idProductInfo = pd.idProductInfo
          ) AS received_date,

          -- TOTAL quantity received across all historical receipts
          (
            SELECT COALESCE(SUM(rp.quantity_received), 0)
            FROM ReceivedProducts rp
            WHERE rp.idProductInfo = pd.idProductInfo
          ) AS total_quantity_received

        FROM PurchaseDetails pd
        JOIN Purchases p
          ON pd.purchase_id = p.purchase_id
        WHERE pd.idProductInfo = %s
        ORDER BY p.date_of_purchase DESC
    """, (idProductInfo,))

    regional_amazon_shipments = fetch_all("""
        SELECT
            s.shipment_confirmation_id,
            jt.boxcount                AS box_count,
            (jt.boxcount * jt.quantity) AS item_amount,
            s.created_at               AS shipment_date,
            JSON_UNQUOTE(JSON_EXTRACT(s.shipment_details, '$.destination.address.countryCode')) AS country_code
        FROM shipment_items si
        JOIN amazon_shipments s
            ON si.shipment_confirmation_id = s.shipment_confirmation_id
        CROSS JOIN JSON_TABLE(
            s.boxes,
            "$[*]" COLUMNS (
                boxcount  INT PATH "$.count",
                NESTED PATH "$.items[*]" COLUMNS (
                    asin     VARCHAR(50) PATH "$.asin",
                    quantity INT         PATH "$.quantity"
                )
            )
        ) AS jt
        WHERE si.asin = %s
        AND jt.asin = %s
        ORDER BY s.created_at DESC
    """, (product['ASIN'], product['ASIN']))

    usa_amazon_shipments = fetch_all("""
        SELECT
            COALESCE(s.shipment_confirmation_id, s.amazon_shipment_id) AS shipment_confirmation_id,
            NULL AS box_count,
            SUM(COALESCE(i.quantity, 0)) AS item_amount,
            s.created_at AS shipment_date,
            COALESCE(NULLIF(s.destination_country, ''), 'US') AS country_code,
            s.amazon_shipment_id,
            s.shipment_status
        FROM fba_usa_shipment_items i
        JOIN fba_usa_shipments s ON s.id = i.shipment_id
        WHERE (
            i.idProductInfo = %s
            OR (
                i.idProductInfo IS NULL
                AND (
                    UPPER(COALESCE(i.asin, '')) IN (UPPER(%s), UPPER(%s))
                    OR UPPER(COALESCE(i.asin_us, '')) IN (UPPER(%s), UPPER(%s))
                )
            )
        )
        AND UPPER(COALESCE(s.shipment_status, '')) NOT IN ('CANCELLED', 'DELETED', 'ABANDONED')
        GROUP BY
            s.id,
            s.shipment_confirmation_id,
            s.amazon_shipment_id,
            s.created_at,
            s.destination_country,
            s.shipment_status
        ORDER BY s.created_at DESC
    """, (
        idProductInfo,
        product.get('ASIN') or '',
        product.get('ASIN_US') or '',
        product.get('ASIN') or '',
        product.get('ASIN_US') or '',
    ))

    amazon_shipments, shipment_totals = merge_fba_history(
        regional_amazon_shipments,
        usa_amazon_shipments,
    )
    total_eu = shipment_totals["EU"]
    total_uk = shipment_totals["UK"]
    total_us = shipment_totals["US"]

    container_lines = fetch_all("""
        SELECT
            l.line_id,
            l.upload_id,
            COALESCE(
                NULLIF(TRIM(u.original_name), ''),
                u.stored_name
            ) AS container_name,
            NULLIF(TRIM(u.reference_number), '') AS reference_number,
            u.shipping_status,
            u.uploaded_at,
            CASE
                WHEN l.mixed_box_id IS NOT NULL
                    THEN GREATEST(COALESCE(l.items, 0), 0)
                         * GREATEST(COALESCE(m.cartons, 0), 0)
                ELSE GREATEST(COALESCE(l.items, 0), 0)
            END AS item_amount,
            CASE
                WHEN l.mixed_box_id IS NOT NULL THEN m.cartons
                ELSE l.cartons
            END AS cartons,
            COALESCE(NULLIF(TRIM(l.palletletter), ''), m.palletletter) AS palletletter,
            l.mixed_box_id
        FROM container_upload_lines l
        JOIN container_uploads u ON u.upload_id = l.upload_id
        LEFT JOIN container_mixed_boxes m ON m.mixed_box_id = l.mixed_box_id
        WHERE l.idProductInfo = %s
        ORDER BY u.uploaded_at DESC, l.line_id DESC
    """, (idProductInfo,)) or []
    total_container_items = active_container_item_total(container_lines)
    total_fba_items = total_eu + total_uk + total_us + total_container_items


    logging.debug(f"amazon_shipments for product {idProductInfo}: {amazon_shipments}")

    # ---------------------------------------------------
    # Keepa Graph Data (NEW)
    # ---------------------------------------------------
    keepa_domain = int(request.args.get("keepa_domain", 3))

    currency_symbols = {
        1: "$",
        2: "£",
        3: "€",
        4: "€",
        5: "¥",
        6: "C$",
        8: "€",
        9: "€",
        10: "₹",
        11: "MX$",
        12: "R$",
        13: "A$",
    }

    currency = currency_symbols.get(keepa_domain, "€")

    monthly_sold = None
    last_buybox = None
    avg_buybox = None

    keepaGraph = {
        "amazon": [],
        "new": [],
        "used": [],
        "rank": [],
        "buybox": [],
    }
    # ---------------------------------------------------
    # 8. Render Template with All the Data
    # ---------------------------------------------------
    return render_template(
        'product_detail.html',
        location_groups=load_location_groups(fetch_all, [idProductInfo]).get(idProductInfo),
        amazon_shipments=amazon_shipments,
        total_uk=total_uk,
        total_eu=total_eu,
        total_us=total_us,
        container_lines=container_lines,
        total_container_items=total_container_items,
        total_fba_items=total_fba_items,
        product=product,
        inventory=inventory,
        product_form=product_form,
        inventory_form=inventory_form,
        catalog_data=catalog_data,
        listings_data=listings_data,
        sales_data=table_data,
        delete_form=delete_form,
        chart_labels=chart_labels,
        chart_units_sold=chart_units_sold,
        chart_total_sales=chart_total_sales,
        period=period,
        custom_start=custom_start,
        custom_end=custom_end,
        sku=default_sku,
        skus_data=skus_data,
        photo_files=photo_files,
        purchase_history=purchase_history,
        marketplace=marketplace,
        marketplace_id=marketplace_id,
        keepaGraph=keepaGraph,
        keepa_domain=keepa_domain,
        last_buybox=last_buybox,
        avg_buybox=avg_buybox,
        currency=currency,
        monthly_sold=monthly_sold,
        docs_by_type=docs_by_type,
        inventory_display=inventory_display,
        inventory_multiplier=inventory_multiplier,
        deleted_audit_id=(deleted_audit or {}).get("audit_id")
    )


@login_required
def product_keepa_data(idProductInfo):
    product = fetch_one("""
        SELECT ASIN
        FROM ProductInfo
        WHERE idProductInfo = %s
    """, (idProductInfo,))

    if not product:
        return jsonify({"ok": False, "error": "Product not found"}), 404

    asin = product["ASIN"]
    keepa_domain = int(request.args.get("keepa_domain", 3))

    currency_symbols = {
        1: "$",
        2: "£",
        3: "€",
        4: "€",
        5: "¥",
        6: "C$",
        8: "€",
        9: "€",
        10: "₹",
        11: "MX$",
        12: "R$",
        13: "A$",
    }

    currency = currency_symbols.get(keepa_domain, "€")

    keepaGraph = {
        "amazon": fetch_all("""
            SELECT ts, value
            FROM keepa_csv_points
            WHERE asin = %s AND domain = %s AND dataset_index = 0 AND value > 0
            ORDER BY ts
        """, (asin, keepa_domain)) or [],

        "new": fetch_all("""
            SELECT ts, value
            FROM keepa_csv_points
            WHERE asin = %s AND domain = %s AND dataset_index = 1 AND value > 0
            ORDER BY ts
        """, (asin, keepa_domain)) or [],

        "used": fetch_all("""
            SELECT ts, value
            FROM keepa_csv_points
            WHERE asin = %s AND domain = %s AND dataset_index = 2 AND value > 0
            ORDER BY ts
        """, (asin, keepa_domain)) or [],

        "rank": fetch_all("""
            SELECT ts, value
            FROM keepa_csv_points
            WHERE asin = %s AND domain = %s AND dataset_index = 3 AND value > 0
            ORDER BY ts
        """, (asin, keepa_domain)) or [],

        "buybox": fetch_all("""
            SELECT ts, value
            FROM keepa_csv_points
            WHERE asin = %s AND domain = %s AND dataset_index = 18 AND value > 0
            ORDER BY ts
        """, (asin, keepa_domain)) or [],
    }

    buybox_values = [p["value"] for p in keepaGraph["buybox"]]
    cleaned = [v for v in buybox_values if 1 <= v <= 500000]

    if cleaned:
        last_buybox = cleaned[-1] / 100
        avg_buybox = (sum(cleaned) / len(cleaned)) / 100
    else:
        last_buybox = None
        avg_buybox = None

    monthly_sold = estimate_3month_sales_from_rank(asin, keepa_domain)

    return jsonify({
        "ok": True,
        "keepaGraph": keepaGraph,
        "monthly_sold": monthly_sold,
        "last_buybox": last_buybox,
        "avg_buybox": avg_buybox,
        "currency": currency,
        "keepa_domain": keepa_domain,
    })


@login_required
def sales_data():
    try:
        asin = request.args.get('asin')
        marketplace = request.args.get('marketplace', 'A1PA6795UKMFR9')
        period = request.args.get('period', 'past_month')
        custom_start = request.args.get('custom_start')
        custom_end = request.args.get('custom_end')
        sku = request.args.get('sku')  # Optional
        data_type = request.args.get('data_type', 'unit_count')

        logging.debug(f"Received /sales_data request with parameters: asin={asin}, marketplace={marketplace}, period={period}, sku={sku}")

        if not asin:
            logging.error("ASIN parameter is missing in /sales_data request.")
            return jsonify({'error': 'ASIN is required.'}), 400

        # Use the helper function to get aggregated data
        table_data, start_date, end_date = get_aggregated_sales_data(asin, marketplace, period, custom_start, custom_end, sku)

        # For the chart, perform the per-date query with total_sales
        per_date_sales_query = """
            SELECT
                om.metric_date,
                SUM(om.unit_count) AS unit_count,
                SUM(om.total_sales) AS total_sales
            FROM order_metrics om
            JOIN skus s ON om.sku_id = s.sku_id
            WHERE s.asin = %s
              AND s.marketplace_id = %s
              AND om.metric_date BETWEEN %s AND %s
        """
        per_date_sales_params = (asin, marketplace, start_date, end_date)

        if sku:
            per_date_sales_query += " AND s.sku_id = %s"
            per_date_sales_params += (sku,)

        per_date_sales_query += " GROUP BY om.metric_date ORDER BY om.metric_date"

        per_date_sales = fetch_all(per_date_sales_query, params=per_date_sales_params)
        logging.debug(f"Per-Date Sales Data: {per_date_sales}")

        # Prepare data for Chart.js
        chart_labels = [record['metric_date'].strftime('%Y-%m-%d') for record in per_date_sales]
        chart_units_sold = [int(record['unit_count']) for record in per_date_sales]
        chart_total_sales = [float(record['total_sales']) for record in per_date_sales]

        return jsonify({
            'labels': chart_labels,
            'units_sold': chart_units_sold,
            'total_sales': chart_total_sales,
            'table_data': table_data
        })

    except Exception as e:
        current_app.logger.exception(f"Error in /sales_data route: {e}")
        return jsonify({'error': 'An internal error occurred.'}), 500


@login_required
def product_detail_sales_data(idProductInfo):
    marketplace = request.args.get('marketplace', 'DE').upper()

    valid_codes = {
        'DE': 'A1PA6795UKMFR9',
        'UK': 'A1F83G8C2ARO7P',
        'FR': 'A13V1IB3VIYZZH',
        'ES': 'A1RKKUPIHCS9HS',
        'IT': 'APJ6JRA9NG5V4',
        'BE': 'AMEN7PMS3EDWL',
        'PL': 'A1C3SOZRARQ6R3',
        'NL': 'A1805IZSGTT6HS',
        'SE': 'A2NODRKZP88ZB9',
        'TR': 'A33AVAJ2PDY3EV',
    }

    if marketplace not in valid_codes:
        marketplace = 'DE'

    marketplace_id = valid_codes[marketplace]

    product = fetch_one(
        "SELECT idProductInfo, ASIN FROM ProductInfo WHERE idProductInfo = %s",
        (idProductInfo,)
    )

    if not product:
        return jsonify({"ok": False, "error": "Product not found"}), 404

    payload = get_product_detail_sales_payload(
        product=product,
        marketplace_id=marketplace_id,
        period=request.args.get('period', 'past_month'),
        custom_start=request.args.get('custom_start'),
        custom_end=request.args.get('custom_end'),
        sku=request.args.get('sku')
    )

    return jsonify(payload)


@login_required
def update_inventory_all():
    logging.debug("Reached update_inventory_all route!")

    idProductInfo = request.form.get("idProductInfo", type=int)

    inventory_multiplier = 1
    if idProductInfo:
        product = fetch_one("""
            SELECT inventory_multiplier
            FROM ProductInfo
            WHERE idProductInfo = %s
        """, (idProductInfo,))

        if product:
            inventory_multiplier = int(product.get("inventory_multiplier") or 1)
            if inventory_multiplier < 1:
                inventory_multiplier = 1

    form = UpdateImporttoysForm()

    if form.validate_on_submit():
        inventory_item_id = form.inventory_item_id.data.strip()

        current_inventory = fetch_product_inventory_row(idProductInfo)

        if not current_inventory:
            flash("Inventory item not found.", "error")
            return redirect(request.referrer or url_for("search_results"))

        old_data = {
            "Importtoys": current_inventory["Importtoys"],
            "GlobalUSA": current_inventory["GlobalUSA"],
            "Amazon": current_inventory["Amazon"],
            "Zapfilment": current_inventory["Zapfilment"],
            "outbound": current_inventory["outbound"],
            "printed_usa": current_inventory["printed_usa"],
        }

        # SEARCH RESULTS QUICK ADJUST MODE
        if request.form.get("adjustment_mode") == "1":
            adjustment_sets_raw = request.form.get("importtoys_adjustment")

            if adjustment_sets_raw is None or str(adjustment_sets_raw).strip() == "":
                flash("No adjustment entered.", "warning")
                return redirect(request.referrer or url_for("search_results"))

            try:
                adjustment_sets = int(adjustment_sets_raw)
            except ValueError:
                flash("Invalid adjustment value.", "error")
                return redirect(request.referrer or url_for("search_results"))

            adjustment_units = adjustment_sets * inventory_multiplier
            current_importtoys = int(current_inventory.get("Importtoys") or 0)
            new_importtoys = current_importtoys + adjustment_units

            if new_importtoys < 0:
                flash("Inventory cannot go below zero.", "error")
                return redirect(request.referrer or url_for("search_results"))

            new_quantities = {
                "Importtoys": new_importtoys
            }

        # NORMAL SET FINAL STOCK MODE
        else:
            raw_quantities = {
                "Importtoys": form.Importtoys.data,
                "GlobalUSA": form.GlobalUSA.data,
                "Amazon": form.Amazon.data,
                "Zapfilment": form.Zapfilment.data,
                "outbound": form.outbound.data,
                "printed_usa": form.printed_usa.data,
            }

            new_quantities = inventory_sets_to_units(raw_quantities, inventory_multiplier)

        success, message = update_all_inventories(
            inventory_item_id,
            new_quantities,
            product_id=idProductInfo,
        )

        if success:
            flash(message, "success")

            updated_inventory = fetch_product_inventory_row(idProductInfo)

            new_data = {
                "Importtoys": updated_inventory["Importtoys"],
                "GlobalUSA": updated_inventory["GlobalUSA"],
                "Amazon": updated_inventory["Amazon"],
                "Zapfilment": updated_inventory["Zapfilment"],
                "outbound": updated_inventory["outbound"],
                "printed_usa": updated_inventory["printed_usa"],
            }

            log_product_inventory_form_update(
                inventory_item_id,
                idProductInfo,
                old_data,
                new_data,
            )

        else:
            flash(message, "error")

    else:
        logging.warning("Form validation failed.")
        for field, errors in form.errors.items():
            for error in errors:
                flash(f"Error in {getattr(form, field).label.text}: {error}", "error")

    return redirect(request.referrer or url_for("search_results"))
