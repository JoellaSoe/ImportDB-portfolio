"""Purchase orders, item details, and the purchase-management screen."""

import logging

from flask import flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from compliance_requests import (
    COMPLIANCE_EMAIL_TEST_RECIPIENT, compliance_email_test_mode_enabled, get_compliance_supplier_contact,
    is_compliance_purchase_excluded, send_compliance_document_request_if_needed,
)
from db import execute_insert, execute_query, fetch_all, fetch_one
from forms import (
    EditPurchaseDetailsForm, PurchaseDetailsForm, PurchaseForm, ReceivedProductForm,
    ShipmentDetailsForm, ShipmentForm,
)
from product_queries import find_product_by_asin_or_us_asin


@login_required
def purchase_management():
    # ----------------------------
    # 1) Handle "purchases" filters
    # ----------------------------
    hide_completed = request.args.get('hide_completed', 'false').lower() == 'true'
    search_query = request.args.get('search_query', '').strip()
    selected_purchase_id = request.args.get('selected_purchase_id', type=int)
    selected_shipment_id = request.args.get('selected_shipment_id', type=int)
    selected_received_shipment_id = request.args.get('selected_received_shipment_id', type=int)  # New Parameter

    # Build base query for Purchases
    base_purchases_query = """
        SELECT
            p.purchase_id,
            p.purchase_order_number,
            p.supplier_name,
            p.date_of_purchase,
            p.completed,

            pd.purchase_detail_id,
            pd.idProductInfo AS pd_product_id,
            pd.quantity_ordered,
            pd.price_per_unit,
            pd.location,
            pd.currency AS pd_currency,
            pd.price_includes_tax AS pd_price_includes_tax,

            prod_pd.ASIN AS pd_ASIN,
            prod_pd.ProductTitle AS pd_ProductTitle,
            prod_pd.Modelnumber AS pd_Modelnumber
        FROM Purchases p
        LEFT JOIN PurchaseDetails pd ON p.purchase_id = pd.purchase_id
        LEFT JOIN ProductInfo prod_pd ON pd.idProductInfo = prod_pd.idProductInfo
    """

    # Build WHERE clauses
    where_clauses = []
    params = []

    if hide_completed:
        where_clauses.append("p.completed = FALSE")

    if search_query:
        # Split into terms
        search_terms = search_query.split()
        search_conditions = []
        for term in search_terms:
            search_conditions.append("""
                (p.purchase_order_number LIKE %s OR
                 p.supplier_name LIKE %s OR
                 prod_pd.ASIN LIKE %s OR
                 prod_pd.ProductTitle LIKE %s OR
                 prod_pd.Modelnumber LIKE %s OR
                 prod_pd.Barcode LIKE %s)
            """)
            # We add each term 4 times (because of 4 fields above)
            params.extend([f"%{term}%"] * 6)
        where_clauses.append("(" + " OR ".join(search_conditions) + ")")

    # Combine WHERE clauses if any
    if where_clauses:
        base_purchases_query += " WHERE " + " AND ".join(where_clauses)

    # Order by purchase_id descending
    base_purchases_query += " ORDER BY p.purchase_id DESC"

    # Execute the Purchases query
    purchases_data = fetch_all(base_purchases_query, params=params)
    if not purchases_data:
        purchases_data = []

    # -------------------------------
    # 2) Group Purchases in Python
    # -------------------------------
    purchases_dict = {}
    for row in purchases_data:
        pid = row["purchase_id"]
        if pid not in purchases_dict:
            purchases_dict[pid] = {
                "purchase_id": pid,
                "purchase_order_number": row["purchase_order_number"],
                "supplier_name": row["supplier_name"],
                "date_of_purchase": row["date_of_purchase"],
                "completed": row["completed"],
                "details": []  # Will hold any purchase details
            }

        # If there's a PurchaseDetails row:
        purchase_detail_id = row.get("purchase_detail_id")
        pd_product_id = row.get("pd_product_id")

        if purchase_detail_id and pd_product_id:
            purchases_dict[pid]["details"].append({
                "purchase_detail_id": purchase_detail_id,
                "product_id": pd_product_id,
                "asin": row.get("pd_ASIN", "Unknown"),
                "product_title": row.get("pd_ProductTitle", "Unknown"),
                "model_number": row.get("pd_Modelnumber", "Unknown"),
                "quantity_ordered": row.get("quantity_ordered", 0),
                "price_per_unit": row.get("price_per_unit", 0.0),
                "location": row.get("location", "Unknown"),
                "currency": row.get("pd_currency"),
                "price_includes_tax": row.get("pd_price_includes_tax", False)
            })

    # Convert to list
    purchases_list = list(purchases_dict.values())

    # -----------------------------------------------
    # 3) Handle Shipments (separately from Purchases)
    # -----------------------------------------------
    shipment_search = request.args.get('shipment_search', '').strip()

    # Build base Shipments query
    base_shipments_query = """
        SELECT
            s.shipment_id,
            s.supplier_name,
            s.shipment_date,
            s.packing_slip_number,

            sd.shipment_detail_id,
            sd.idProductInfo AS sd_product_id,
            sd.quantity_on_packing_slip,
            prod_sd.ASIN AS sd_ASIN,
            prod_sd.ProductTitle AS sd_ProductTitle,

            rp.received_product_id,
            rp.idProductInfo AS rp_product_id,
            rp.quantity_received,
            prod_rp.ASIN AS rp_ASIN,
            prod_rp.ProductTitle AS rp_ProductTitle
        FROM Shipments s
        LEFT JOIN ShipmentDetails sd ON s.shipment_id = sd.shipment_id
        LEFT JOIN ProductInfo prod_sd ON sd.idProductInfo = prod_sd.idProductInfo
        LEFT JOIN ReceivedProducts rp ON rp.shipment_id = s.shipment_id
        LEFT JOIN ProductInfo prod_rp ON rp.idProductInfo = prod_rp.idProductInfo
    """

    ship_where = []
    ship_params = []
    if shipment_search:
        # Split search terms
        terms = shipment_search.split()
        conds = []
        for t in terms:
            conds.append("""
                (s.supplier_name LIKE %s OR
                 s.packing_slip_number LIKE %s OR
                 prod_sd.ASIN LIKE %s OR
                 prod_sd.ProductTitle LIKE %s OR
                 prod_rp.ASIN LIKE %s OR
                 prod_rp.ProductTitle LIKE %s OR
                 prod_sd.Modelnumber LIKE %s OR
                 prod_sd.Barcode LIKE %s OR
                 prod_rp.Modelnumber LIKE %s OR
                 prod_rp.Barcode LIKE %s)
            """)
            # 6 fields in that OR statement
            ship_params.extend([f"%{t}%"] * 10)

        ship_where.append("(" + " OR ".join(conds) + ")")

    if ship_where:
        base_shipments_query += " WHERE " + " AND ".join(ship_where)

    # Order by shipment_id desc
    base_shipments_query += " ORDER BY s.shipment_id DESC"

    shipments_data = fetch_all(base_shipments_query, params=ship_params)
    if not shipments_data:
        shipments_data = []

    # ---------------------------------
    # 4) Group Shipments in Python
    # ---------------------------------
    shipments_dict = {}
    for row in shipments_data:
        sid = row["shipment_id"]

        # If we haven't seen this shipment_id yet, initialize
        if sid not in shipments_dict:
            shipments_dict[sid] = {
                "shipment_id": sid,
                "supplier_name": row["supplier_name"],
                "shipment_date": row["shipment_date"],
                "packing_slip_number": row["packing_slip_number"],
                # Use dictionaries to avoid duplicates
                "products": {},
                "received": {}
            }

        # ShipmentDetails
        sd_id = row.get("shipment_detail_id")
        sd_product_id = row.get("sd_product_id")
        if sd_id and sd_product_id:
            # Only add if not already present
            if sd_id not in shipments_dict[sid]["products"]:
                shipments_dict[sid]["products"][sd_id] = {
                    "shipment_detail_id": sd_id,
                    "product_id": sd_product_id,
                    "asin": row.get("sd_ASIN", "Unknown"),
                    "product_title": row.get("sd_ProductTitle", "Unknown"),
                    "quantity_on_packing_slip": row.get("quantity_on_packing_slip", 0)
                }

        # ReceivedProducts
        rp_id = row.get("received_product_id")
        rp_product_id = row.get("rp_product_id")
        if rp_id and rp_product_id:
            # Only add if not already present
            if rp_id not in shipments_dict[sid]["received"]:
                shipments_dict[sid]["received"][rp_id] = {
                    "received_product_id": rp_id,
                    "product_id": rp_product_id,
                    "asin": row.get("rp_ASIN", "Unknown"),
                    "product_title": row.get("rp_ProductTitle", "Unknown"),
                    "quantity_received": row.get("quantity_received", 0)
                }

    # Convert these product/received dictionaries back to lists
    for sid, shipment_data in shipments_dict.items():
        shipment_data["products"] = list(shipment_data["products"].values())
        shipment_data["received"] = list(shipment_data["received"].values())

    shipments_list = list(shipments_dict.values())

    # ---------------------------------
    # 5) Populate Forms (Set Data Based on Selections)
    # ---------------------------------
    purchase_form = PurchaseForm()
    purchase_details_form = PurchaseDetailsForm()
    shipment_form = ShipmentForm()
    shipment_details_form = ShipmentDetailsForm()
    product_id = request.args.get('product_id', type=int)
    logging.info(f"Received Products product_id: {product_id}")
    if product_id:
        product = fetch_one("SELECT * FROM ProductInfo WHERE idProductInfo = %s", (product_id,))
    else:
        product = {}  # Use an empty dict if no product is selected

    received_products_form = ReceivedProductForm(data=product)
    if product:
        received_products_form.product_notes.data = product.get('ProductNotes', '')
        received_products_form.fba_notes.data = product.get('fba_notes', '')

    # Fetch and set choices for purchase_details_form
    purchases_for_form = fetch_all("SELECT purchase_id, purchase_order_number, supplier_name FROM Purchases ORDER BY purchase_id DESC")
    if purchases_for_form:
        purchase_details_form.purchase_id.choices = [
            (p['purchase_id'], p['purchase_order_number']) for p in purchases_for_form
        ]
    else:
        purchase_details_form.purchase_id.choices = []

    compliance_contacts = fetch_all("""
        SELECT supplier_alias, canonical_supplier_name
        FROM compliance_supplier_contacts
        WHERE enabled = 1
    """)
    compliance_aliases = {
        (row.get('supplier_alias') or '').strip().lower(): row.get('canonical_supplier_name')
        for row in compliance_contacts
    }
    compliance_required_purchase_suppliers = {
        str(p['purchase_id']): compliance_aliases[(p.get('supplier_name') or '').strip().lower()]
        for p in purchases_for_form
        if not is_compliance_purchase_excluded(p.get('purchase_id'))
        and (p.get('supplier_name') or '').strip().lower() in compliance_aliases
    }

    # Fetch and set choices for product fields
    products_for_form = fetch_all("SELECT idProductInfo, ASIN, ProductTitle, Modelnumber, Barcode FROM active_products ORDER BY ProductTitle ASC")
    if products_for_form:
        product_choices = [
            (p['idProductInfo'], f"{p['ASIN']} - {p['ProductTitle']} - {p['Modelnumber']} - {p['Barcode']}")
            for p in products_for_form
        ]
        purchase_details_form.product_id.choices = product_choices
        shipment_details_form.product_id.choices = product_choices
        received_products_form.product_id.choices = product_choices
    else:
        purchase_details_form.product_id.choices = []
        shipment_details_form.product_id.choices = []
        received_products_form.product_id.choices = []

    # Set shipment_id choices based on shipments_list
    if shipments_list:
        shipment_details_form.shipment_id.choices = [
            (shipment['shipment_id'], shipment['packing_slip_number']) for shipment in shipments_list
        ]
        received_products_form.shipment_id.choices = [
            (shipment['shipment_id'], shipment['packing_slip_number']) for shipment in shipments_list
        ]
    else:
        shipment_details_form.shipment_id.choices = []
        received_products_form.shipment_id.choices = []

    # Set selected_purchase_id and selected_shipment_id in forms
    if selected_purchase_id:
        purchase_details_form.purchase_id.data = selected_purchase_id
    if selected_shipment_id:
        shipment_details_form.shipment_id.data = selected_shipment_id

    # **Set selected_received_shipment_id in received_products_form**
    if selected_received_shipment_id:
        received_products_form.shipment_id.data = selected_received_shipment_id

    # Keep all records available to the forms, but render a bounded history page.
    def history_page(items, parameter, selected_id, id_key):
        page_size = 25
        pages = max(1, (len(items) + page_size - 1) // page_size)
        default_page = 1
        if selected_id and parameter not in request.args:
            for index, item in enumerate(items):
                if item[id_key] == selected_id:
                    default_page = index // page_size + 1
                    break
        page = min(pages, max(1, request.args.get(parameter, default_page, type=int)))
        def page_url(number):
            args = request.args.to_dict()
            args[parameter] = number
            return url_for('purchase_management', **args)
        return items[(page - 1) * page_size:page * page_size], {
            'page': page, 'pages': pages, 'total': len(items),
            'previous': page_url(page - 1) if page > 1 else None,
            'next': page_url(page + 1) if page < pages else None,
        }

    purchases_list, purchase_history = history_page(
        purchases_list, 'purchase_page', selected_purchase_id, 'purchase_id')
    shipments_list, shipment_history = history_page(
        shipments_list, 'shipment_page', selected_shipment_id or selected_received_shipment_id, 'shipment_id')

    # 6) Render the template
    return render_template(
        'purchase_management.html',
        purchase_form=purchase_form,
        purchase_details_form=purchase_details_form,
        shipment_form=shipment_form,
        shipment_details_form=shipment_details_form,
        received_products_form=received_products_form,
        purchases=purchases_list,
        shipments=shipments_list,
        purchase_history=purchase_history,
        shipment_history=shipment_history,
        selected_purchase_id=selected_purchase_id,
        selected_shipment_id=selected_shipment_id,
        selected_received_shipment_id=selected_received_shipment_id,  # Pass to template
        compliance_required_purchase_suppliers=compliance_required_purchase_suppliers,
        hide_completed=hide_completed,
        search_query=search_query,
        shipment_search=shipment_search
    )


@login_required
def add_purchase():
    form = PurchaseForm()

    if form.validate_on_submit():
        supplier_name_original = form.supplier_name.data.strip()
        supplier_name = supplier_name_original.replace(' ', '_')  # Replace spaces with underscores
        date_of_purchase_obj = form.date_of_purchase.data
        date_of_purchase_str = date_of_purchase_obj.strftime('%Y%m%d')  # Format date as YYYYMMDD

        # Step 1: Insert the purchase without the purchase_order_number
        insert_query = """
            INSERT INTO Purchases
            (supplier_name, date_of_purchase, completed)
            VALUES
            (%s, %s, FALSE)
        """
        insert_params = (
            supplier_name_original,
            date_of_purchase_obj.strftime('%Y-%m-%d')  # Assuming date_of_purchase is a DATE field
        )

        purchase_id = execute_insert(insert_query, params=insert_params)
        logging.debug(f"Purchase ID execute insert response: {purchase_id}")
        if purchase_id is None:
            flash("Failed to create purchase order.", 'error')
            logging.error("Insert operation failed: No purchase_id returned.")
            return redirect(url_for('purchase_management'))

        # Step 2: Generate the unique_number using purchase_id
        unique_number = f"{purchase_id:03}"  # Formats the number with leading zeros, e.g., 001

        # Step 3: Construct the purchase_order_number
        purchase_order_number = f"{supplier_name}_{date_of_purchase_str}_{unique_number}"

        # Step 4: Update the purchase record with the purchase_order_number
        update_query = """
            UPDATE Purchases
            SET purchase_order_number = %s
            WHERE purchase_id = %s
        """
        update_params = (
            purchase_order_number,
            purchase_id
        )

        update_success = execute_query(update_query, params=update_params)

        if update_success:
            flash('Purchase order created successfully.', 'success')
            logging.info(f"Purchase order {purchase_order_number} created with ID {purchase_id}.")
        else:
            flash("Failed to update purchase order number.", 'error')
            logging.error(f"Failed to update purchase_order_number for ID {purchase_id}.")

    else:
        flash('Form validation failed. Please check your inputs.', 'error')
        logging.warning("Form validation failed for /add_purchase.")

    return redirect(url_for('purchase_management'))


@login_required
def complete_purchase(purchase_id):
    query = f"UPDATE Purchases SET completed = TRUE WHERE purchase_id = {purchase_id}"
    response = execute_query(query, params=None)


    return redirect(url_for('purchase_management'))


@login_required
def add_purchase_details():
    form = PurchaseDetailsForm()
    logging.info("Fetching purchase query")
    # Fetch dropdown options for purchases and products using db.py functions
    purchases_query = "SELECT purchase_id, purchase_order_number, date_of_purchase FROM Purchases ORDER BY purchase_id DESC"
    purchases = fetch_all(purchases_query)
    logging.debug(f"Fetched purchases: {purchases}")

    products_query = "SELECT idProductInfo, ASIN, ProductTitle FROM active_products AS ProductInfo ORDER BY ProductTitle ASC"
    products = fetch_all(products_query)

    if not purchases:
        flash('No purchases found.', 'warning')
    if not products:
        flash('No products found.', 'warning')

    # Set choices dynamically
    form.purchase_id.choices = [(p['purchase_id'], p['purchase_order_number']) for p in purchases]
    form.product_id.choices = [(prod['idProductInfo'], f"{prod['ASIN']} - {prod['ProductTitle']}") for prod in products]

    if form.validate_on_submit():
        product_choice = form.product_choice.data
        product_id = None
        is_new_product = product_choice == 'new'
        selected_purchase_id = form.purchase_id.data
        selected_shipment_id = request.args.get('selected_shipment_id', type=int)
        selected_purchase = fetch_one(
            "SELECT purchase_id, supplier_name FROM Purchases WHERE purchase_id = %s",
            (selected_purchase_id,)
        )
        supplier_name = selected_purchase.get("supplier_name") if selected_purchase else None
        compliance_purchase_excluded = is_compliance_purchase_excluded(selected_purchase_id)
        compliance_contact = (
            get_compliance_supplier_contact(supplier_name)
            if is_new_product and not compliance_purchase_excluded
            else None
        )

        # Sanitize price_per_unit
        raw_price = form.price_per_unit.data.strip()
        sanitized_price = raw_price.replace(',', '.')

        try:
            price_per_unit = float(sanitized_price)  # Convert to a valid float
        except ValueError:
            flash("Invalid price format. Please enter a valid number.", "error")
            return redirect(url_for('purchase_management'))

        # Handle new product creation if applicable
        if product_choice == 'new':
            asin = (form.asin.data or '').strip()
            product_title = (form.product_title.data or '').strip()
            modelnumber = (form.modelnumber.data or '').strip()
            image = form.image.data or ''
            ignore_duplicate_asin_warning = request.form.get("ignore_duplicate_asin_warning") == "1"

            duplicate_product = find_product_by_asin_or_us_asin(asin)
            if duplicate_product and not ignore_duplicate_asin_warning:
                flash(
                    (
                        "This ASIN already exists in ProductInfo: "
                        f"{duplicate_product.get('ASIN') or duplicate_product.get('ASIN_US')} - "
                        f"{duplicate_product.get('ProductTitle') or duplicate_product.get('idProductInfo')}. "
                        "Use Existing Product or press Ignore warning before submitting."
                    ),
                    "error"
                )
                return redirect(url_for(
                    'purchase_management',
                    selected_purchase_id=selected_purchase_id,
                    selected_shipment_id=selected_shipment_id
                ))

            if compliance_contact and not modelnumber:
                flash(
                    f"Modelnumber is required for compliance document requests to {compliance_contact['canonical_supplier_name']}.",
                    "error"
                )
                return redirect(url_for(
                    'purchase_management',
                    selected_purchase_id=selected_purchase_id,
                    selected_shipment_id=selected_shipment_id
                ))

            # 1. Create the shared Importtoys inventory row.
            insert_inventory_query = """
                INSERT INTO Inventory (Importtoys)
                VALUES (%s)
            """
            new_inventory_id = execute_insert(insert_inventory_query, params=(0,))

            if not new_inventory_id:
                flash('Failed to create a new inventory record.', 'error')
                return redirect(url_for('purchase_management'))

            # 2. Now insert into ProductInfo referencing that inventory_item_id
            insert_product_query = """
                INSERT INTO ProductInfo (inventory_item_id, ASIN, ProductTitle, Modelnumber, Image)
                VALUES (%s, %s, %s, %s, %s)
            """
            product_id = execute_insert(insert_product_query, params=(new_inventory_id, asin, product_title, modelnumber, image))

            if not product_id:
                flash('Failed to create new product.', 'error')
                return redirect(url_for('purchase_management'))
            execute_query(
                "INSERT IGNORE INTO ProductInventory (idProductInfo) VALUES (%s)",
                (product_id,),
            )

        else:
            product_id = form.product_id.data

        location = form.residing_country.data
        # Insert into PurchaseDetails with parameterized query
        insert_purchase_details_query = """
            INSERT INTO PurchaseDetails
            (purchase_id, idProductInfo, quantity_ordered, price_per_unit, location, currency, price_includes_tax)
            VALUES
            (%s, %s, %s, %s, %s, %s, %s)
        """
        purchase_detail_id = execute_insert(
            insert_purchase_details_query,
            params=(
                selected_purchase_id,
                product_id,
                form.quantity_ordered.data,
                price_per_unit,
                location,
                form.currency.data,
                form.price_includes_tax.data
            )
        )

        if purchase_detail_id:
            flash('Purchase details added successfully.', 'success')
            if is_new_product and compliance_contact:
                result, error_message, _request_row = send_compliance_document_request_if_needed(
                    product_id,
                    compliance_contact,
                    purchase_detail_id
                )
                if result == "sent":
                    if compliance_email_test_mode_enabled():
                        flash(
                            f"Compliance document request sent in test mode to {COMPLIANCE_EMAIL_TEST_RECIPIENT}.",
                            "success"
                        )
                    else:
                        flash(
                            f"Compliance document request sent to {compliance_contact['canonical_supplier_name']}.",
                            "success"
                        )
                elif result == "failed":
                    flash(
                        f"Product was added, but the compliance document request email failed: {error_message}",
                        "warning"
                    )
        else:
            flash('Failed to add purchase details.', 'error')

        # Redirect with both selected_purchase_id and selected_shipment_id
        return redirect(url_for('purchase_management',
                                selected_purchase_id=selected_purchase_id,
                                selected_shipment_id=selected_shipment_id))

    return render_template('purchase_management.html', purchase_details_form=form)


@login_required
def api_product_asin_exists():
    asin = (request.args.get("asin") or "").strip()
    product = find_product_by_asin_or_us_asin(asin)
    if not product:
        return jsonify({"exists": False})
    return jsonify({
        "exists": True,
        "product": {
            "idProductInfo": product.get("idProductInfo"),
            "ASIN": product.get("ASIN"),
            "ASIN_US": product.get("ASIN_US"),
            "ProductTitle": product.get("ProductTitle"),
            "Modelnumber": product.get("Modelnumber"),
        }
    })


@login_required
def edit_purchase(purchase_id):
    purchase_form = PurchaseForm()

    # Authorization Check (Optional)
    if not current_user.can_edit_purchase:
        flash('You do not have permission to edit purchases.', 'error')
        return redirect(url_for('purchase_management'))

    # Fetch the purchase data
    purchase_query = "SELECT * FROM Purchases WHERE purchase_id = %s"
    purchase = fetch_one(purchase_query, params=(purchase_id,))

    if not purchase:
        flash('Purchase not found.', 'error')
        logging.error(f"Purchase with ID {purchase_id} not found.")
        return redirect(url_for('purchase_management'))

    if request.method == 'GET':
        # Pre-populate the form with existing data
        purchase_form.purchase_order_number.data = purchase.get('purchase_order_number')
        purchase_form.supplier_name.data = purchase.get('supplier_name')
        purchase_form.total_amount.data = purchase.get('total_amount')
        purchase_form.date_of_purchase.data = purchase.get('date_of_purchase')
    elif purchase_form.validate_on_submit():
        # Update the purchase in the database
        update_query = """
            UPDATE Purchases SET
                purchase_order_number = %s,
                supplier_name = %s,
                total_amount = %s,
                date_of_purchase = %s
            WHERE purchase_id = %s
        """
        update_params = (
            purchase_form.purchase_order_number.data,
            purchase_form.supplier_name.data,
            purchase_form.total_amount.data,
            purchase_form.date_of_purchase.data,
            purchase_id
        )

        success = execute_query(update_query, params=update_params)

        if success:
            flash('Purchase updated successfully.', 'success')
            logging.info(f"Purchase with ID {purchase_id} updated successfully.")
            return redirect(url_for('purchase_management'))
        else:
            flash('Failed to update purchase.', 'error')
            logging.error(f"Failed to update purchase with ID {purchase_id}.")

    return render_template('edit_purchase.html', purchase_form=purchase_form)


@login_required
def delete_purchase(purchase_id):
    # Authorization Check (Optional)
    if not current_user.can_delete_purchase:
        flash('You do not have permission to delete purchases.', 'error')
        return redirect(url_for('purchase_management'))

    # Delete the purchase from the database
    delete_query = "DELETE FROM Purchases WHERE purchase_id = %s"
    delete_params = (purchase_id,)

    success = execute_query(delete_query, params=delete_params)

    if success:
        flash('Purchase deleted successfully.', 'success')
        logging.info(f"Purchase with ID {purchase_id} deleted successfully.")
    else:
        flash('Failed to delete purchase.', 'error')
        logging.error(f"Failed to delete purchase with ID {purchase_id}.")

    return redirect(url_for('purchase_management'))


@login_required
def edit_purchase_detail(purchase_detail_id):
    # Initialize the EditPurchaseDetailsForm
    form = EditPurchaseDetailsForm()

    if request.method == 'GET':
        # Fetch the purchase detail using fetch_one
        query = "SELECT * FROM PurchaseDetails WHERE purchase_detail_id = %s"
        purchase_detail = fetch_one(query, params=(purchase_detail_id,))

        if not purchase_detail:
            flash('Purchase detail not found.', 'error')
            logging.error(f"Purchase detail with ID {purchase_detail_id} not found.")
            return redirect(url_for('purchase_management'))

        # Pre-populate the form with existing data
        form.quantity_ordered.data = purchase_detail.get('quantity_ordered')
        form.price_per_unit.data = purchase_detail.get('price_per_unit')

    elif form.validate_on_submit():
        # Prepare the UPDATE query with parameterized inputs
        update_query = """
            UPDATE PurchaseDetails SET
                quantity_ordered = %s,
                price_per_unit = %s
            WHERE purchase_detail_id = %s
        """
        update_params = (
            form.quantity_ordered.data,
            form.price_per_unit.data,
            purchase_detail_id
        )

        # Execute the UPDATE query using execute_query
        success = execute_query(update_query, params=update_params)

        if success:
            flash('Purchase detail updated successfully.', 'success')
            logging.info(f"Purchase detail with ID {purchase_detail_id} updated successfully.")
        else:
            flash('Failed to update purchase detail.', 'error')
            logging.error(f"Failed to update PurchaseDetail with ID {purchase_detail_id}.")

        return redirect(url_for('purchase_management'))

    else:
        if request.method == 'POST':
            logging.warning(f"Form validation failed for editing PurchaseDetail ID {purchase_detail_id}: {form.errors}")
            for field, errors in form.errors.items():
                for error in errors:
                    flash(f"Error in {getattr(form, field).label.text}: {error}", 'error')

    return render_template('edit_purchase_detail.html', form=form)


@login_required
def delete_purchase_detail(purchase_detail_id):
    # Prepare the parameterized DELETE query
    delete_query = "DELETE FROM PurchaseDetails WHERE purchase_detail_id = %s"
    delete_params = (purchase_detail_id,)

    logging.debug(f"Delete Query: {delete_query}")
    logging.debug(f"Delete Params: {delete_params}")

    # Execute the DELETE query using execute_query
    success = execute_query(delete_query, params=delete_params)

    if success:
        flash('Purchase detail deleted successfully.', 'success')
        logging.info(f"Purchase detail with ID {purchase_detail_id} deleted successfully.")
    else:
        flash('Failed to delete purchase detail.', 'error')
        logging.error(f"Failed to delete PurchaseDetail with ID {purchase_detail_id}.")

    return redirect(url_for('purchase_management'))
