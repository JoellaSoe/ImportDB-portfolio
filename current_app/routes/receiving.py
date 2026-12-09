"""Supplier shipments, packing-slip items, and receiving."""

import logging
import os

from flask import current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from db import execute_insert, execute_query, fetch_all, fetch_one
from forms import ReceivedProductForm, ShipmentDetailsForm, ShipmentForm, ToggleCheckmarkForm
from product_files import allowed_image_file, get_unique_filename
from product_inventory import update_importtoys_inventory


@login_required
def add_shipment():
    form = ShipmentForm()

    if form.validate_on_submit():
        supplier_name = form.supplier_name.data
        shipment_date = form.shipment_date.data

        # Step 1: Insert the shipment without packing_slip_number
        insert_query = """
            INSERT INTO Shipments (supplier_name, shipment_date)
            VALUES (%s, %s)
        """
        insert = execute_query(insert_query, (supplier_name, shipment_date))
        fetch_shipment_id = "SELECT MAX(shipment_id) FROM Shipments"
        result = fetch_one(fetch_shipment_id)
        shipment_id = result['MAX(shipment_id)']

        # Step 3: Format the shipment_date
        shipment_date_str = shipment_date.strftime('%Y%m%d')  # YYYYMMDD format

        # Step 4: Format the shipment_id (zero-padded to 3 digits)
        shipment_id_formatted = f"{shipment_id:03d}"

        # Step 5: Generate packing_slip_number
        packing_slip_number = f"{supplier_name} | {shipment_date_str}_{shipment_id_formatted}"

        # Step 6: Update the shipment record with the generated packing_slip_number
        update_query = """
            UPDATE Shipments
            SET packing_slip_number = %s
            WHERE shipment_id = %s
        """
        execute_query(update_query, (packing_slip_number, shipment_id))

        flash(f'Shipment added successfully! Packing Slip Number: {packing_slip_number}', 'success')
        return redirect(url_for('purchase_management'))

    # Handle form errors
    flash('Failed to add shipment. Please check the form.', 'error')
    return redirect(url_for('purchase_management'))


@login_required
def add_shipment_details():
    form = ShipmentDetailsForm()

    # Populate shipment and product dropdowns
    shipment_query = "SELECT shipment_id, packing_slip_number FROM Shipments ORDER BY shipment_id DESC"
    product_query = "SELECT idProductInfo, ASIN, ProductTitle FROM active_products AS ProductInfo"
    shipments = fetch_all(shipment_query)
    products = fetch_all(product_query)

    if shipments and products:
        form.shipment_id.choices = [
            (int(s['shipment_id']), s['packing_slip_number'])
            for s in shipments
        ]

        form.product_id.choices = [(p['idProductInfo'], f"{p['ASIN']} - {p['ProductTitle']}") for p in products]
        logging.debug(f"Fetched Shipments: {shipments}")
        logging.debug(f"Fetched Products: {products}")
    else:
        flash('Failed to fetch shipments or products data.', 'error')
        form.shipment_id.choices = []
        form.product_id.choices = []

    if form.validate_on_submit():
        # Use parameterized query to prevent SQL injection
        insert_query = """
            INSERT INTO ShipmentDetails (shipment_id, idProductInfo, quantity_on_packing_slip)
            VALUES (%s, %s, %s)
        """
        insert_params = (
            form.shipment_id.data,
            form.product_id.data,
            form.quantity_on_packing_slip.data
        )

        # Execute the INSERT query and retrieve the inserted ID
        inserted_id = execute_insert(insert_query, params=insert_params)
        selected_shipment_id = form.shipment_id.data  # Capture selected shipment ID

        if inserted_id:
            flash('Product added to shipment successfully.', 'success')
            logging.info(f"Inserted ShipmentDetail with ID: {inserted_id}")
        else:
            flash('Failed to add product to shipment.', 'error')
            logging.error("Failed to insert shipment detail into the database.")

        # Redirect with both selected_purchase_id and selected_shipment_id
        # Assuming you have a way to capture selected_purchase_id here; if not, you might need to pass it via form or other means
        selected_purchase_id = request.args.get('selected_purchase_id')  # Adjust as necessary
        return redirect(url_for('purchase_management',
                                selected_shipment_id=selected_shipment_id,
                                selected_purchase_id=selected_purchase_id))

    # For GET requests or if form not valid
    return render_template('add_shipment_details.html', form=form)


@login_required
def get_shipment_details():
    shipment_id = request.args.get('shipment_id', type=int)
    if not shipment_id:
        return jsonify({'error': 'Shipment ID is required.'}), 400

    # Adjust the query to match your schema
    # The important part: you must SELECT the shipment_detail_id, idProductInfo, ASIN, and ProductTitle
    query = """
        SELECT
            sd.shipment_detail_id,
            sd.idProductInfo,
            pi.ASIN,
            pi.ProductTitle
        FROM ShipmentDetails sd
        JOIN ProductInfo pi ON sd.idProductInfo = pi.idProductInfo
        WHERE sd.shipment_id = %s
        ORDER BY sd.shipment_detail_id ASC
    """
    results = fetch_all(query, params=(shipment_id,))
    if not results:
        return jsonify({'shipment_details': []}), 200  # or 404, your choice

    # Format the JSON
    shipment_details = []
    for row in results:
        shipment_details.append({
            'shipment_detail_id': row['shipment_detail_id'],
            'idProductInfo': row['idProductInfo'],
            'ASIN': row['ASIN'],
            'ProductTitle': row['ProductTitle']
        })

    return jsonify({'shipment_details': shipment_details}), 200


@login_required
def get_missing_fields():
    product_id = request.args.get('product_id', type=int)
    if not product_id:
        return jsonify({'error': 'Product ID not provided'}), 400

    # Parameterized Query to Prevent SQL Injection
    sql_query = """
        SELECT Manufacturer, Barcode, Country, Modelnumber, HSCode, Length, Width, Height, Weight, AmountCarton,
               Carton, usa_carton, WeightCarton, KindOfBattery, BatteryAmount, NeedsBattery, BatteriesIncluded, ProductNotes
        FROM ProductInfo
        WHERE idProductInfo = %s
    """
    logging.debug(f"Product id: {product_id}")
    product = fetch_one(sql_query, params=(product_id,))

    logging.debug(f"Product Query Response: {product}")
    if not product:
        return jsonify({'error': 'Product not found or query failed'}), 404

    missing_fields = []
    fields_to_check = [
        'Manufacturer', 'Barcode', 'Country', 'Modelnumber', 'HSCode', 'Length', 'Width', 'Height', 'Weight',
        'AmountCarton', 'Carton', 'usa_carton', 'WeightCarton', 'ProductNotes', 'fba_notes'
    ]

    for field in fields_to_check:
        if product.get(field) in [None, '', 0]:
            missing_fields.append(field)

    weight = product.get('Weight')
    print(f"Weight: {weight}")
    # Handle Interdependency for Battery Fields
    needs_battery = product.get('NeedsBattery')

    return jsonify({'missing_fields': missing_fields})


@login_required
def toggle_checkmark_mrn_batch():
    form = ToggleCheckmarkForm()
    if not form.validate_on_submit():
        flash('Invalid form submission.', 'error')
        return redirect(url_for('mrn'))

    clicked_id = request.form.get('clicked_id')
    scid = request.form.get('shipment_confirmation_id')
    q = request.form.get('q', '')

    if not clicked_id or not scid:
        flash('Missing identifiers.', 'error')
        return redirect(url_for('mrn', q=q) if q else url_for('mrn'))

    # Determine new status from the clicked row
    row = fetch_one("SELECT done, shipment_confirmation_id FROM shipment_boxes WHERE id=%s", (clicked_id,))
    if not row:
        flash('Shipment box not found.', 'error')
        return redirect(url_for('mrn', q=q) if q else url_for('mrn'))

    new_status = 0 if row['done'] else 1

    # Toggle all rows for the shipment_confirmation_id
    update_sql = "UPDATE shipment_boxes SET done=%s WHERE shipment_confirmation_id=%s"
    execute_query(update_sql, (new_status, scid))

    # Optional: show how many rows affected
    cnt = fetch_one("SELECT COUNT(*) AS c FROM shipment_boxes WHERE shipment_confirmation_id=%s", (scid,))
    flash(f"Toggled {cnt['c']} parcel(s) for {scid}.", 'success')

    return redirect(url_for('mrn', q=q) if q else url_for('mrn'))


@login_required
def toggle_checkmark(received_product_id):
    form = ToggleCheckmarkForm()
    if form.validate_on_submit():
        # Fetch current checkmark status
        query = "SELECT checkmark FROM ReceivedProducts WHERE received_product_id = %s"
        result = fetch_one(query, (received_product_id,))
        if result:
            new_status = 0 if result['checkmark'] else 1
            update_query = "UPDATE ReceivedProducts SET checkmark = %s WHERE received_product_id = %s"
            execute_query(update_query, (new_status, received_product_id))
            flash('Checkmark status updated successfully.', 'success')
        else:
            flash('Received product not found.', 'error')
    else:
        flash('Invalid form submission.', 'error')
    return redirect(url_for('received_products'))


@login_required
def received_products():
    """
    Shows all received products along with details from ProductInfo, Purchases, etc.
    """
    query = """
        SELECT
            rp.received_product_id,
            rp.shipment_id,
            rp.shipment_detail_id,

            pi_set.idProductInfo,

            FLOOR(
                COALESCE(rp.quantity_received, 0) /
                GREATEST(COALESCE(pi_set.inventory_multiplier, 1), 1)
            ) AS quantity_received,

            rp.received_date,
            rp.extra_received,
            rp.checkmark,

            pi_set.inventory_multiplier,

            -- From ProductInfo
            pi_set.ASIN,
            pi_set.PurchasePrice,
            pi_set.Manufacturer,
            pi_set.selling_party,
            pi_set.Barcode,
            pi_set.Country,
            pi_set.Modelnumber,
            pi_set.ProductTitle,
            pi_set.Image,
            pi_set.HSCode,
            pi_set.Length,
            pi_set.Width,
            pi_set.Height,
            pi_set.Volume,
            pi_set.Weight,
            pi_set.AmountCarton,
            pi_set.Carton,
            pi_set.usa_carton,
            pi_set.WeightCarton,
            pi_set.KindOfBattery,
            pi_set.BatteryAmount,
            pi_set.NeedsBattery,
            pi_set.BatteriesIncluded,
            pi_set.ProductNotes,
            pi_set.fba_notes,
            pi_set.image2,
            pi_set.image3,
            pi_set.image4,
            pi_set.image5,
            pi_set.image6,
            pi_set.image7,

            -- From ShipmentDetails
            sd.quantity_on_packing_slip,

            -- From Shipments
            s.supplier_name AS shipment_supplier_name,
            s.shipment_date,
            s.packing_slip_number

        FROM ReceivedProducts rp
        LEFT JOIN ProductInfo pi_base
            ON rp.idProductInfo = pi_base.idProductInfo

        JOIN ProductInfo pi_set
            ON pi_set.inventory_item_id = pi_base.inventory_item_id

        LEFT JOIN ShipmentDetails sd
            ON rp.shipment_detail_id = sd.shipment_detail_id

        LEFT JOIN Shipments s
            ON rp.shipment_id = s.shipment_id

        ORDER BY rp.received_product_id DESC, pi_set.inventory_multiplier ASC
    """

    received_data = fetch_all(query)
    form = ToggleCheckmarkForm()  # Instantiate the form

    return render_template('received_products.html', received_data=received_data, form=form)


@login_required
def get_product_info():
    # Get the product id from the query string.
    product_id = request.args.get('product_id', type=int)
    if not product_id:
        return jsonify({'error': 'No product id provided'}), 400

    product = fetch_one("SELECT * FROM ProductInfo WHERE idProductInfo = %s", (product_id,))
    if not product:
        return jsonify({'error': 'Product not found'}), 404

    image_url = product['Image']

    # Build a dictionary with the fields you want to update.
    data = {
        'product_notes': product.get('ProductNotes', ''),
        'fba_notes': product.get('fba_notes', ''),
        'kind_of_battery': product.get('KindOfBattery', ''),
        'battery_amount': product.get('BatteryAmount', ''),
        'needs_battery': product.get('NeedsBattery'),
        'batteries_included': product.get('BatteriesIncluded'),
        'image_url': image_url
    }
    return jsonify(data)


@login_required
def add_received_products():
    form = ReceivedProductForm()

    # Populate shipments and products using fetch_all
    shipment_query = "SELECT shipment_id, packing_slip_number FROM Shipments ORDER BY shipment_id DESC"
    product_query = "SELECT idProductInfo, ASIN, ProductTitle, Image FROM active_products AS ProductInfo"

    shipments = fetch_all(shipment_query)
    products = fetch_all(product_query)

    logging.debug('Received add_received_products form keys: %s', sorted(request.form.keys()))

    # Populate shipment choices
    if shipments:
        form.shipment_id.choices = [
            (int(s['shipment_id']), s['packing_slip_number']) for s in shipments
        ]
        logging.debug(f"Fetched Shipments: {shipments}")
    else:
        form.shipment_id.choices = []
        logging.error('Failed to fetch shipments data.')

    # Populate product choices
    if products:
        product_choices = [
            (prod['idProductInfo'], f"{prod['ASIN']} - {prod['ProductTitle']}") for prod in products
        ]
        form.product_id.choices = product_choices
        logging.debug(f"Fetched Products: {products}")
    else:
        flash('Failed to fetch products data.', 'error')
        form.product_id.choices = []

    # Capture selected_received_shipment_id from form data
    selected_received_shipment_id = form.shipment_id.data

    if form.validate_on_submit():
        # Retrieve the uploaded file (if any) but delay saving it until after determining the product ID.
        photo_file = request.files.get('photo')
        photo_filename = None  # This will be set once the product ID is known

        product_choice = form.received_product_choice.data
        product_id = None  # Will be set to idProductInfo
        try:
            quantity_received = int(form.quantity_received.data)
            if quantity_received < 0:
                raise ValueError("Quantity received cannot be negative.")
        except ValueError as ve:
            flash(str(ve), 'error')
            logging.error(f"Invalid quantity_received: {form.quantity_received.data}")
            return redirect(url_for('purchase_management',
                                    selected_received_shipment_id=selected_received_shipment_id))


        product_choice = form.received_product_choice.data
        product_id = None  # Initialize product_id
        quantity_received = form.quantity_received.data

        # Validate quantity_received
        try:
            quantity_received = int(quantity_received)
            if quantity_received < 0:
                raise ValueError("Quantity received cannot be negative.")
        except ValueError as ve:
            flash(str(ve), 'error')
            logging.error(f"Invalid quantity_received: {quantity_received}")
            return redirect(url_for('purchase_management',
                                    selected_received_shipment_id=selected_received_shipment_id))

        if product_choice == 'shipment_details':
            shipment_detail_id = int(form.shipment_detail_id.data)

            if not shipment_detail_id:
                flash('Please select a shipment detail.', 'error')
                return redirect(url_for('purchase_management',
                                        selected_received_shipment_id=selected_received_shipment_id))

            # Retrieve idProductInfo based on shipment_detail_id
            product_info_query = """
                SELECT idProductInfo
                FROM ShipmentDetails
                WHERE shipment_detail_id = %s
            """
            product_info = fetch_one(product_info_query, params=(shipment_detail_id,))
            if not product_info:
                flash('Failed to retrieve product information for the selected shipment detail.', 'error')
                logging.error(f"Error retrieving idProductInfo for shipment_detail_id {shipment_detail_id}.")
                return redirect(url_for('purchase_management',
                                        selected_received_shipment_id=selected_received_shipment_id))

            product_id = product_info.get('idProductInfo')
            if not product_id:
                flash('Product information is missing for the selected shipment detail.', 'error')
                logging.error(f"idProductInfo is missing for shipment_detail_id {shipment_detail_id}.")
                return redirect(url_for('purchase_management',
                                        selected_received_shipment_id=selected_received_shipment_id))

            # Now that we have product_id, rename and save the file if provided.
            if photo_file and allowed_image_file(photo_file.filename, photo_file.mimetype):
                ext = os.path.splitext(photo_file.filename)[1]  # Include the dot (e.g., ".jpg")
                new_filename = get_unique_filename(product_id, ext)
                photo_path = os.path.join(current_app.config['UPLOAD_FOLDER'], new_filename)
                photo_file.save(photo_path)
                photo_filename = new_filename
                logging.info(f"Saved photo for product {product_id} as {new_filename}")
            else:
                logging.debug("No valid photo uploaded; proceeding without saving a photo.")

            # Insert into ReceivedProducts
            insert_query = """
                INSERT INTO ReceivedProducts (shipment_id, shipment_detail_id, idProductInfo, quantity_received, received_date)
                VALUES (%s, %s, %s, %s, NOW())
            """
            insert_params = (
                form.shipment_id.data,
                shipment_detail_id,
                product_id,
                quantity_received
            )

            inserted_id = execute_insert(insert_query, params=insert_params)

            if inserted_id:
                flash('Received products logged successfully.', 'success')
                logging.info(f"Inserted ReceivedProduct with ID: {inserted_id}")

                # **Update Importtoys Inventory**
                update_success, update_message = update_importtoys_inventory(product_id, quantity_received)
                if update_success:
                    flash(update_message, 'success')
                else:
                    flash(update_message, 'warning')
                    logging.warning(f"Failed to update Importtoys inventory: {update_message}")
            else:
                flash('Failed to log received products.', 'error')
                logging.error("Failed to insert into ReceivedProducts.")

        elif product_choice == 'other':
            product_id = form.product_id.data

            if photo_file and allowed_image_file(photo_file.filename, photo_file.mimetype):
                ext = os.path.splitext(photo_file.filename)[1]
                new_filename = get_unique_filename(product_id, ext)
                photo_path = os.path.join(current_app.config['UPLOAD_FOLDER'], new_filename)
                photo_file.save(photo_path)
                photo_filename = new_filename
                logging.info(f"Saved photo for product {product_id} as {new_filename}")
            else:
                logging.debug("No valid photo uploaded; proceeding without saving a photo.")

            # Insert into ReceivedProducts without shipment_detail_id
            insert_query = """
                INSERT INTO ReceivedProducts (shipment_id, idProductInfo, quantity_received, extra_received, received_date)
                VALUES (%s, %s, %s, %s, NOW())
            """
            insert_params = (
                form.shipment_id.data,
                product_id,
                quantity_received,
                True  # Assuming 'extra_received' is a boolean
            )

            inserted_id = execute_insert(insert_query, params=insert_params)

            if inserted_id:
                # **Update Importtoys Inventory**
                update_success, update_message = update_importtoys_inventory(product_id, quantity_received)
                if update_success:
                    flash('Received product logged and Importtoys inventory updated successfully.', 'success')
                    logging.info(f"Inserted ReceivedProduct with ID: {inserted_id} and updated Importtoys for product_id {product_id}.")
                else:
                    flash('Received product logged but failed to update Importtoys inventory.', 'warning')
                    logging.warning(f"Inserted ReceivedProduct with ID: {inserted_id} but failed to update Importtoys for product_id {product_id}: {update_message}")

                # Define fields_to_check
                fields_to_check = [
                    'Manufacturer', 'Barcode', 'Country', 'Modelnumber', 'HSCode', 'Length', 'Width', 'Height', 'Weight',
                    'AmountCarton', 'Carton', 'usa_carton', 'WeightCarton', 'KindOfBattery', 'BatteryAmount',
                    'NeedsBattery', 'BatteriesIncluded', 'ProductNotes', 'fba_notes'
                ]

                # Check for missing fields via fetch_one
                missing_fields_query = """
                    SELECT Manufacturer, Barcode, Country, Modelnumber, HSCode, Length, Width, Height, Weight, AmountCarton,
                           Carton, usa_carton, WeightCarton, KindOfBattery, BatteryAmount, NeedsBattery, BatteriesIncluded, ProductNotes, fba_notes
                    FROM active_products AS ProductInfo
                    WHERE idProductInfo = %s
                """
                product_info = fetch_one(missing_fields_query, params=(product_id,))

                if not product_info:
                    flash('Received product logged, but failed to check missing fields.', 'error')
                else:
                    missing_fields = [field for field in fields_to_check if product_info.get(field) in [None, '']]

                    # Handle Interdependency for Battery Fields
                    needs_battery = product_info.get('NeedsBattery')
                    if not needs_battery:
                        # Remove battery-related fields if batteries are not needed
                        missing_fields = [
                            field for field in missing_fields
                            if field not in ['KindOfBattery', 'BatteryAmount', 'BatteriesIncluded']
                        ]
                    else:
                        # If NeedsBattery is True, ensure battery fields are present
                        pass

                    if missing_fields:
                        flash('Received product logged. Please update missing product information.', 'warning')
                        logging.info(f"Missing fields for product_id {product_id}: {missing_fields}")
                        # Optionally, redirect to a specific page or handle it in the frontend
                    else:
                        flash('Received product logged successfully.', 'success')
                        logging.info(f"All required fields present for product_id {product_id}.")
            else:
                flash('Failed to log received products.', 'error')
                logging.error("Failed to insert into ReceivedProducts.")

        else:
            flash('Invalid product choice.', 'error')
            logging.error(f'Invalid product choice submitted: {product_choice}')
            return redirect(url_for('purchase_management',
                                    selected_received_shipment_id=selected_received_shipment_id))

        # Handle ProductInfo updates if any fields are provided
        update_fields = {}
        fields_mapping = {
            'manufacturer': 'Manufacturer',
            'barcode': 'Barcode',
            'country': 'Country',
            'model_number': 'Modelnumber',
            'hs_code': 'HSCode',
            'length': 'Length',
            'width': 'Width',
            'height': 'Height',
            'weight': 'Weight',
            'amount_carton': 'AmountCarton',
            'carton': 'Carton',
            'usa_carton': 'usa_carton',
            'weight_carton': 'WeightCarton',
            'needs_battery': 'NeedsBattery',
            'batteries_included': 'BatteriesIncluded',
            'kind_of_battery': 'KindOfBattery',
            'battery_amount': 'BatteryAmount',
            'product_notes': 'ProductNotes',
            'fba_notes': 'fba_notes'
        }

        for form_field, db_field in fields_mapping.items():
            value = getattr(form, form_field).data
            if value not in [None, '']:
                # Special handling for boolean fields
                if form_field in ['needs_battery', 'batteries_included']:
                    try:
                        value = int(value)
                    except ValueError:
                        flash(f'Invalid value for {db_field}.', 'error')
                        logging.error(f'Invalid value for {db_field}: {value}')
                        return redirect(url_for('purchase_management',
                                                selected_received_shipment_id=selected_received_shipment_id))
                update_fields[db_field] = value

        # Handle interdependency: if NeedsBattery is False, ignore battery-related fields
        if 'NeedsBattery' in update_fields and not update_fields['NeedsBattery']:
            update_fields.pop('KindOfBattery', None)
            update_fields.pop('BatteryAmount', None)
            update_fields.pop('BatteriesIncluded', None)

        # If there are fields to update, construct and execute the update query
        if update_fields and product_id is not None:
            # Construct the SET clause with parameterized queries
            set_clause = ", ".join([f"{key} = %s" for key in update_fields.keys()])
            update_query = f"UPDATE ProductInfo SET {set_clause} WHERE idProductInfo = %s"
            update_params = tuple(update_fields.values()) + (product_id,)
            logging.debug("Update Query: %s", update_query)
            logging.debug("Updating purchase_management record with %d parameters", len(update_params))

            # Execute the UPDATE query
            success = execute_query(update_query, params=update_params)
            if success:
                flash('Product information updated successfully.', 'success')
                logging.info(f"Updated ProductInfo for product_id {product_id}.")
            else:
                flash('Failed to update product information.', 'error')
                logging.error(f"Failed to update ProductInfo for product_id {product_id}.")

        elif update_fields and product_id is None:
            flash('Product ID is not defined. Cannot update product information.', 'error')
            logging.error('product_id is None while attempting to update ProductInfo.')

        # Redirect back to purchase_management with preserved selections
        return redirect(url_for('purchase_management',
                                selected_received_shipment_id=selected_received_shipment_id))

    # If form validation fails, log the errors and redirect with preserved selections
    flash('Form validation failed. Please check your inputs.', 'error')
    logging.warning('Form validation failed with errors: %s', form.errors)
    return redirect(url_for('purchase_management',
                            selected_received_shipment_id=selected_received_shipment_id))


@login_required
def edit_shipment(shipment_id):
    shipment_form = ShipmentForm()

    # Authorization Check (Optional)
    if not current_user.can_edit_shipment:
        flash('You do not have permission to edit shipments.', 'error')
        return redirect(url_for('purchase_management'))

    # Fetch the shipment data
    shipment_query = "SELECT * FROM Shipments WHERE shipment_id = %s"
    shipment = fetch_one(shipment_query, params=(shipment_id,))

    if not shipment:
        flash('Shipment not found.', 'error')
        logging.error(f"Shipment with ID {shipment_id} not found.")
        return redirect(url_for('purchase_management'))

    if request.method == 'GET':
        # Pre-populate the form with existing data
        shipment_form.supplier_name.data = shipment.get('supplier_name')
        shipment_form.shipment_date.data = shipment.get('shipment_date')
        shipment_form.packing_slip_number.data = shipment.get('packing_slip_number')
    elif shipment_form.validate_on_submit():
        # Update the shipment in the database
        update_query = """
            UPDATE Shipments SET
                supplier_name = %s,
                shipment_date = %s,
                packing_slip_number = %s
            WHERE shipment_id = %s
        """
        update_params = (
            shipment_form.supplier_name.data,
            shipment_form.shipment_date.data,
            shipment_form.packing_slip_number.data,
            shipment_id
        )

        success = execute_query(update_query, params=update_params)

        if success:
            flash('Shipment updated successfully.', 'success')
            logging.info(f"Shipment with ID {shipment_id} updated successfully.")
            return redirect(url_for('purchase_management'))
        else:
            flash('Failed to update shipment.', 'error')
            logging.error(f"Failed to update shipment with ID {shipment_id}.")

    return render_template('edit_shipment.html', shipment_form=shipment_form)


@login_required
def delete_shipment(shipment_id):
    # Authorization Check (Optional)
    if not current_user.can_delete_shipment:
        flash('You do not have permission to delete shipments.', 'error')
        return redirect(url_for('purchase_management'))

    # Delete the shipment from the database
    delete_query = "DELETE FROM Shipments WHERE shipment_id = %s"
    delete_params = (shipment_id,)

    success = execute_query(delete_query, params=delete_params)

    if success:
        flash('Shipment deleted successfully.', 'success')
        logging.info(f"Shipment with ID {shipment_id} deleted successfully.")
    else:
        flash('Failed to delete shipment.', 'error')
        logging.error(f"Failed to delete shipment with ID {shipment_id}.")

    return redirect(url_for('purchase_management'))


@login_required
def edit_item():
     logging.debug("edit_item route called")
     # Log entire form data
     logging.debug("edit_item form keys: %s", sorted(request.form.keys()))

     action = request.form.get('action')
     entity_type = request.form.get('entity_type')
     item_id = request.form.get('item_id')

     logging.debug(f"Action: {action}, Entity Type: {entity_type}, Item ID: {item_id}")

     # Mapping entity types to table names, ID columns, and fields
     entity_info = {
         'purchase_detail': {
             'table_name': 'PurchaseDetails',
             'id_column': 'purchase_detail_id',
             'fields': ['quantity_ordered', 'price_per_unit']
         },
         'shipment_detail': {
             'table_name': 'ShipmentDetails',
             'id_column': 'shipment_detail_id',
             'fields': ['quantity_on_packing_slip']
         },
         'received_product': {
             'table_name': 'ReceivedProducts',
             'id_column': 'received_product_id',
             'fields': ['quantity_received']
         }
     }

     if entity_type not in entity_info:
         flash('Invalid entity type.', 'error')
         logging.error(f"Invalid entity type received: {entity_type}")
         return redirect(url_for('purchase_management'))

     entity = entity_info[entity_type]
     table_name = entity['table_name']
     id_column = entity['id_column']
     fields = entity['fields']

     if action == 'update':
         if entity_type == 'received_product':
             # Handle updating a received product
             new_quantity_received = request.form.get('quantity_received')

             # Validate the new_quantity_received
             try:
                 new_quantity_received = int(new_quantity_received)
                 if new_quantity_received < 0:
                     raise ValueError("Quantity received cannot be negative.")
             except ValueError as ve:
                 flash(str(ve), 'error')
                 logging.error(f"Invalid quantity_received: {new_quantity_received}")
                 return redirect(url_for('purchase_management'))

             # Step 1: Fetch the original quantity_received and idProductInfo
             original_query = """
                 SELECT quantity_received, idProductInfo
                 FROM ReceivedProducts
                 WHERE received_product_id = %s
             """
             original_data = fetch_one(original_query, params=(item_id,))

             if not original_data:
                 flash('Received product not found.', 'error')
                 logging.error(f"ReceivedProduct with ID {item_id} not found.")
                 return redirect(url_for('purchase_management'))

             original_quantity = original_data.get('quantity_received', 0)
             product_id = original_data.get('idProductInfo')

             # Step 2: Calculate the difference
             difference = new_quantity_received - original_quantity

             # Step 3: Adjust Importtoys inventory (clamped to zero)
             if difference < 0:
                 # Check current Importtoys inventory
                 inventory_item_query = """
                     SELECT Importtoys
                     FROM Inventory
                     WHERE inventory_item_id = (
                         SELECT inventory_item_id FROM ProductInfo WHERE idProductInfo = %s
                     )
                 """
                 inventory_data = fetch_one(inventory_item_query, params=(product_id,))
                 current_importtoys = inventory_data.get('Importtoys', 0) if inventory_data else 0

                 # Determine how many to deduct without going negative
                 to_deduct = min(-difference, current_importtoys)
                 if to_deduct > 0:
                     update_success, update_message = update_importtoys_inventory(product_id, -to_deduct)
                     if update_success:
                         flash(f'Inventory reduced by {to_deduct} unit(s).', 'info')
                         logging.info(f"Deducted {to_deduct} from Importtoys inventory for product_id {product_id}.")
                     else:
                         flash(f'Inventory update failed: {update_message}', 'warning')
                         logging.warning(f"Failed to deduct Importtoys inventory for product_id {product_id}: {update_message}")
                 else:
                     flash('Inventory is already at zero; no stock deducted.', 'info')

             elif difference > 0:
                 # For positive adjustment, simply add to inventory
                 update_success, update_message = update_importtoys_inventory(product_id, difference)
                 if update_success:
                     flash('Received product and Importtoys inventory updated successfully.', 'success')
                     logging.info(f"Increased Importtoys inventory for product_id {product_id} by {difference}.")
                 else:
                     flash(f'Inventory update failed: {update_message}', 'warning')
                     logging.warning(f"Failed to increase Importtoys inventory for product_id {product_id}: {update_message}")
             else:
                 flash('No changes detected in quantity received.', 'info')

             # Step 4: Update the ReceivedProducts record
             update_received_query = """
                 UPDATE ReceivedProducts
                 SET quantity_received = %s
                 WHERE received_product_id = %s
             """
             update_received_params = (new_quantity_received, item_id)
             success = execute_query(update_received_query, params=update_received_params)
             if success:
                 flash('Received product updated successfully.', 'success')
                 logging.info(f"Updated ReceivedProducts for ID {item_id}.")
             else:
                 flash('Failed to update received product.', 'error')
                 logging.error(f"Failed to update ReceivedProducts for ID {item_id}.")

         else:
             # Handle updating other entities (purchase_detail, shipment_detail)
             update_data = {}
             update_params = []
             set_clause_parts = []
             for field in fields:
                 value = request.form.get(field)
                 if value is not None and value != '':
                     update_data[field] = value
                     set_clause_parts.append(f"{field} = %s")
                     update_params.append(value)

             if not update_data:
                 flash('No data provided for update.', 'error')
                 logging.warning(f"No data provided for updating {entity_type} with ID {item_id}.")
                 return redirect(url_for('purchase_management'))

             set_clause = ", ".join(set_clause_parts)
             update_query = f"UPDATE {table_name} SET {set_clause} WHERE {id_column} = %s"
             update_params.append(item_id)
             logging.debug(f"Update Query: {update_query}")
             logging.debug(f"Update Params: {update_params}")

             success = execute_query(update_query, params=update_params)

             if success:
                 flash(f'{entity_type.replace("_", " ").title()} updated successfully.', 'success')
                 logging.info(f"{entity_type.replace('_', ' ').title()} with ID {item_id} updated successfully.")
             else:
                 flash(f'Failed to update {entity_type.replace("_", " ")}.', 'error')
                 logging.error(f"Failed to update {entity_type.replace('_', ' ')} with ID {item_id}.")

     elif action == 'delete':
         if entity_type == 'received_product':
             # Retrieve the quantity_received and product_id before deletion
             original_query = """
                 SELECT quantity_received, idProductInfo
                 FROM ReceivedProducts
                 WHERE received_product_id = %s
             """
             original_data = fetch_one(original_query, params=(item_id,))

             if not original_data:
                 flash('Received product not found.', 'error')
                 logging.error(f"ReceivedProduct with ID {item_id} not found.")
                 return redirect(url_for('purchase_management'))

             quantity_received = original_data.get('quantity_received', 0)
             product_id = original_data.get('idProductInfo')

             # Step 1: Delete the ReceivedProducts record
             delete_query = f"DELETE FROM {table_name} WHERE {id_column} = %s"
             delete_params = (item_id,)
             logging.debug(f"Delete Query: {delete_query}")
             logging.debug(f"Delete Params: {delete_params}")

             delete_success = execute_query(delete_query, params=delete_params)

             if delete_success:
                 # Step 2: Deduct the quantity from Importtoys inventory
                 if quantity_received != 0:
                     update_success, update_message = update_importtoys_inventory(product_id, -quantity_received)
                     if update_success:
                         flash('Received product deleted and Importtoys inventory updated successfully.', 'success')
                         logging.info(f"Deleted ReceivedProduct ID {item_id} and updated Importtoys inventory for product_id {product_id} by -{quantity_received}.")
                     else:
                         flash(f'Received product deleted but failed to update Importtoys inventory: {update_message}', 'warning')
                         logging.warning(f"Deleted ReceivedProduct ID {item_id} but failed to update Importtoys inventory for product_id {product_id}: {update_message}")
                 else:
                     flash('Received product deleted successfully.', 'success')
                     logging.info(f"Deleted ReceivedProduct ID {item_id} with no inventory changes.")
             else:
                 flash('Failed to delete received product.', 'error')
                 logging.error(f"Failed to delete ReceivedProducts for ID {item_id}.")

         else:
             # Handle deleting other entities (purchase_detail, shipment_detail)
             delete_query = f"DELETE FROM {table_name} WHERE {id_column} = %s"
             delete_params = (item_id,)
             logging.debug(f"Delete Query: {delete_query}")
             logging.debug(f"Delete Params: {delete_params}")

             success = execute_query(delete_query, params=delete_params)

             if success:
                 flash(f'{entity_type.replace("_", " ").title()} deleted successfully.', 'success')
                 logging.info(f"{entity_type.replace('_', ' ').title()} with ID {item_id} deleted successfully.")
             else:
                 flash(f'Failed to delete {entity_type.replace("_", " ")}.', 'error')
                 logging.error(f"Failed to delete {entity_type.replace('_', ' ')} with ID {item_id}.")
     else:
         flash('Invalid action.', 'error')
         logging.error(f"Invalid action received: {action} for entity type: {entity_type}")

     return redirect(url_for('purchase_management'))
