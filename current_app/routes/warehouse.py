"""Warehouse locations, stock display, and pallet controls."""

from collections import defaultdict
import logging
import shlex

from flask import flash, jsonify, make_response, redirect, render_template, request, url_for
from flask_login import login_required

from db import execute_query, fetch_all, fetch_one
from forms import EmptyStellingForm, ManageProductsForStellingForm, ManageStellingenForProductForm
from inventory_audit import audit_stellinginhoud
from product_locations import format_search_term, load_location_groups


@login_required
def empty_stellingen_page():
    selected_location = request.args.get('location')

    # Locations with unreserved empties (for dropdown)
    locations_sql = """
        SELECT DISTINCT s.Location
        FROM stellingen s
        LEFT JOIN stellinginhoud sh ON s.StellingId = sh.StellingId
        LEFT JOIN stelling_reservations r ON r.reserved_stelling_id = s.StellingId
        WHERE sh.StellingId IS NULL
          AND COALESCE(r.reserve_count, 0) = 0
        ORDER BY s.Location
    """
    locations = [row['Location'] for row in fetch_all(locations_sql)]

    # Main list: only empties that are NOT reserved
    sql = """
        SELECT s.StellingId, s.StellingNaam, s.Location
        FROM stellingen s
        LEFT JOIN stellinginhoud sh ON s.StellingId = sh.StellingId
        LEFT JOIN stelling_reservations r ON r.reserved_stelling_id = s.StellingId
        WHERE sh.StellingId IS NULL
          AND COALESCE(r.reserve_count, 0) = 0
    """
    params = []
    if selected_location:
        sql += " AND s.Location = %s"
        params.append(selected_location)

    sql += """
        ORDER BY
            CAST(SUBSTRING_INDEX(s.StellingNaam, '_', 1) AS UNSIGNED),
            SUBSTRING_INDEX(SUBSTRING_INDEX(s.StellingNaam, '_', 2), '_', -1),
            CAST(SUBSTRING_INDEX(s.StellingNaam, '_', -1) AS UNSIGNED)
    """

    stellingen = fetch_all(sql, params=params)

    # Count of unreserved empties (respecting location filter)
    count_sql = """
        SELECT COUNT(*) AS total
        FROM stellingen s
        LEFT JOIN stellinginhoud sh ON s.StellingId = sh.StellingId
        LEFT JOIN stelling_reservations r ON r.reserved_stelling_id = s.StellingId
        WHERE sh.StellingId IS NULL
          AND COALESCE(r.reserve_count, 0) = 0
    """
    count_params = []
    if selected_location:
        count_sql += " AND s.Location = %s"
        count_params.append(selected_location)

    total_count = fetch_one(count_sql, params=count_params)['total']

    return render_template(
        'empty_stellingen.html',
        stellingen=stellingen,
        locations=locations,
        selected_location=selected_location,
        total_count=total_count
    )


@login_required
def get_stellingen_by_location():
    location    = request.args.get('location', type=str)
    search_term = request.args.get('q',        type=str, default='')

    if search_term:
        search_term = format_search_term(search_term)

    # Always select Location now
    base_sql = """
        SELECT StellingId, StellingNaam, Location
        FROM stellingen
    """
    params = []
    clauses = []

    if location and location != '0':
        clauses.append("Location = %s")
        params.append(location)
    if search_term:
        clauses.append("StellingNaam LIKE %s")
        params.append('%' + search_term + '%')

    if clauses:
        base_sql += " WHERE " + " AND ".join(clauses)

    base_sql += """
        ORDER BY
          CAST(SUBSTRING_INDEX(StellingNaam, '_', 1) AS UNSIGNED),
          SUBSTRING_INDEX(SUBSTRING_INDEX(StellingNaam, '_', 2), '_', -1),
          CAST(SUBSTRING_INDEX(StellingNaam, '_', -1) AS UNSIGNED)
    """

    stellingen = fetch_all(base_sql, tuple(params))

    # Build the Select2 payload, showing “Naam (Location)”
    stellingen_formatted = [
        {
            'id':   st['StellingId'],
            'text': f"{st['StellingNaam']} ({st['Location']})"
        }
        for st in stellingen
    ]
    return jsonify({'results': stellingen_formatted})


@login_required
def fetch_stellingen(product_id):
    location = request.args.get('location')
    search_term = request.args.get('q', type=str, default='')

    if search_term:
        search_term = format_search_term(search_term)

    if product_id:  # When a product is selected, filter by it.
        query = """
            SELECT s.StellingId, s.StellingNaam, s.Location, CASE sh.IsLarge WHEN 1 THEN 'Groot' ELSE 'Euro' end as IsLarge
            FROM stellinginhoud sh
            JOIN stellingen s ON sh.StellingId = s.StellingId
            WHERE sh.idProductInfo = %s
        """
        params = [product_id]

        if location:
            query += " AND s.Location = %s"
            params.append(location)

        if search_term:
            query += " AND s.StellingNaam LIKE %s"
            params.append(search_term + '%')

        query += " ORDER BY s.StellingNaam ASC"
        stellingen = fetch_all(query, tuple(params))
        logging.debug(f"Query: {query}, Result: {stellingen}")
    else:  # Occupied stellingen, optionally filtered by location and name.
        query = """
            SELECT DISTINCT s.StellingId, s.StellingNaam, s.Location, CASE sh.IsLarge WHEN 1 THEN 'Groot' ELSE 'Euro' end as IsLarge
            FROM stellingen s
            JOIN stellinginhoud sh ON s.StellingId = sh.StellingId
            WHERE 1=1
        """
        params = []
        if location:
            query += " AND s.Location = %s"
            params.append(location)
        if search_term:
            query += " AND s.StellingNaam LIKE %s"
            params.append(search_term + '%')
        query += " ORDER BY s.StellingNaam ASC"
        stellingen = fetch_all(query, tuple(params))

    # build an array of {id, text} (including Location)
    results = [
        {
          'id':   r['StellingId'],
          'text': f"{r['StellingNaam']} ({r['Location']}), {r['IsLarge']}"
        }
        for r in stellingen
    ]
    logging.debug(results)
    return jsonify({'results': results})


@login_required
def product_voorraad():
    product_ids = request.args.getlist('product_ids', type=int)

    if not product_ids:
        flash('No products selected for voorraad.', 'warning')
        return redirect(url_for('search'))

    # Fetch products based on selected IDs
    query_products = f"""
        SELECT idProductInfo, ASIN, ProductTitle, Image, Carton, Country
        FROM active_products AS ProductInfo
        WHERE idProductInfo IN ({','.join(['%s']*len(product_ids))})
    """
    products = fetch_all(query_products, tuple(product_ids))

    if not products:
        flash('No products found for the selected IDs.', 'info')
        return redirect(url_for('search'))

    location_groups_by_product = load_location_groups(fetch_all, product_ids)
    product_stellingen = {}
    for pid, group in location_groups_by_product.items():
        by_location = defaultdict(list)
        for shelf in group['own']:
            by_location[shelf['Location']].append(shelf)
        product_stellingen[pid] = dict(by_location)

    return render_template('product_voorraad.html', products=products, product_stellingen=product_stellingen,
                           location_groups_by_product=location_groups_by_product)


@login_required
def stelling_products():
    stelling_ids = request.args.getlist('stelling_ids', type=int)

    if not stelling_ids:
        flash('No stellingen selected for viewing products.', 'warning')
        return redirect(url_for('search'))

    # Fetch stellingen based on selected IDs
    query_stellingen = f"""
        SELECT
            s.StellingId,
            s.StellingNaam,
            s.Location,
            CASE
                WHEN COUNT(sh.id) = 0 THEN NULL
                WHEN MIN(COALESCE(sh.IsLarge, 0)) = MAX(COALESCE(sh.IsLarge, 0)) AND MAX(COALESCE(sh.IsLarge, 0)) = 1 THEN 'Blok/120'
                WHEN MIN(COALESCE(sh.IsLarge, 0)) = MAX(COALESCE(sh.IsLarge, 0)) AND MAX(COALESCE(sh.IsLarge, 0)) = 0 THEN 'EU'
                ELSE 'Mixed'
            END AS PalletType
        FROM stellingen s
        LEFT JOIN stellinginhoud sh ON sh.StellingId = s.StellingId
        WHERE s.StellingId IN ({','.join(['%s']*len(stelling_ids))})
        GROUP BY s.StellingId, s.StellingNaam, s.Location
    """

    stellingen = fetch_all(query_stellingen, tuple(stelling_ids))

    if not stellingen:
        flash('No stellingen found for the selected IDs.', 'info')
        return redirect(url_for('search'))

    # Fetch products per stelling with Stickered status
    query_products = f"""
        SELECT
            sh.StellingId,
            p.idProductInfo,
            p.ProductTitle,
            sh.Stickered
        FROM stellinginhoud sh
        JOIN active_products p ON sh.idProductInfo = p.idProductInfo
        WHERE sh.StellingId IN ({','.join(['%s']*len(stelling_ids))})
        ORDER BY
            CAST(SUBSTRING_INDEX(p.ProductTitle, '_', 1) AS UNSIGNED),
            SUBSTRING_INDEX(SUBSTRING_INDEX(p.ProductTitle, '_', 2), '_', -1),
            CAST(SUBSTRING_INDEX(p.ProductTitle, '_', -1) AS UNSIGNED)
    """
    products = fetch_all(query_products, tuple(stelling_ids))

    # Organize products by stelling, including Stickered status
    stelling_products = {}
    for prod in products:
        sid = prod['StellingId']
        if sid not in stelling_products:
            stelling_products[sid] = []
        # Append a dictionary with idProductInfo, ProductTitle, and Stickered status
        stelling_products[sid].append({
            'idProductInfo': prod['idProductInfo'],
            'ProductTitle': prod['ProductTitle'],
            'Stickered': prod['Stickered']
        })

    # Instantiate the EmptyStellingForm
    empty_stelling_forms = {
        stelling['StellingId']: EmptyStellingForm(stelling_id=stelling['StellingId'])
        for stelling in stellingen
    }

    return render_template('stelling_products.html',
                           stellingen=stellingen,
                           stelling_products=stelling_products,
                           empty_stelling_forms=empty_stelling_forms)


@login_required
def search_products():
    search_term = request.args.get('q', '').strip()
    stelling_id = request.args.get('stelling_id', type=int)

    base_select = """
        SELECT
            idProductInfo AS id,
            CONCAT(
                COALESCE(ASIN, ''),
                CASE WHEN ASIN_US IS NOT NULL AND ASIN_US <> '' THEN CONCAT(' / US: ', ASIN_US) ELSE '' END,
                ' - ',
                ProductTitle
            ) AS text
        FROM active_products AS ProductInfo
    """
    where_clauses = []
    params = []

    if search_term:
        # Split the search term into individual words (using shlex to support quoted phrases)
        try:
            search_terms = shlex.split(search_term)
        except ValueError:
            search_terms = search_term.split()

        # For each term, search across ProductTitle, ASIN, US ASIN, Modelnumber, and Barcode.
        for term in search_terms:
            where_clauses.append(
                "(ProductTitle LIKE %s OR ASIN LIKE %s OR ASIN_US LIKE %s OR Modelnumber LIKE %s OR Barcode LIKE %s)"
            )
            params.extend([f"%{term}%", f"%{term}%", f"%{term}%", f"%{term}%", f"%{term}%"])

    if stelling_id:
        # Exclude products already associated with the given stelling.
        where_clauses.append("idProductInfo NOT IN (SELECT idProductInfo FROM stellinginhoud WHERE StellingId = %s)")
        params.append(stelling_id)

    if where_clauses:
        where_statement = " WHERE " + " AND ".join(where_clauses)
    else:
        where_statement = ""

    final_query = f"{base_select} {where_statement} ORDER BY ProductTitle ASC LIMIT 500"

    try:
        products = fetch_all(final_query, tuple(params))
    except Exception as e:
        logging.error(f"Error fetching products: {e}")
        return jsonify({'results': []}), 500

    results = [{'id': p['id'], 'text': p['text']} for p in products]
    return jsonify({'results': results})


@login_required
def get_empty_stellingen_by_location():
    location = request.args.get('location', type=str, default='')
    search_term = request.args.get('q', type=str, default='')

    if search_term:
        search_term = format_search_term(search_term)

    base_query = """
        SELECT s.StellingId, s.StellingNaam, s.Location
        FROM stellingen s
        LEFT JOIN stellinginhoud sh ON s.StellingId = sh.StellingId
        LEFT JOIN stelling_reservations r ON r.reserved_stelling_id = s.StellingId
    """
    conditions = ["sh.StellingId IS NULL", "COALESCE(r.reserve_count,0)=0"]
    params = []

    if location and location != '0':
        conditions.append("s.Location = %s")
        params.append(location)

    if search_term:
        conditions.append("s.StellingNaam LIKE %s")
        params.append('%' + search_term + '%')

    if conditions:
        base_query += " WHERE " + " AND ".join(conditions)

    base_query += """
    ORDER BY
        CAST(SUBSTRING_INDEX(s.StellingNaam, '_', 1) AS UNSIGNED),
        SUBSTRING_INDEX(SUBSTRING_INDEX(s.StellingNaam, '_', 2), '_', -1),
        CAST(SUBSTRING_INDEX(s.StellingNaam, '_', -1) AS UNSIGNED)
    """

    stellingen = fetch_all(base_query, tuple(params))

    # **Include Location in the `text` field**
    stellingen_formatted = [
        {
            'id':   st['StellingId'],
            'text': f"{st['StellingNaam']} ({st['Location']})"
        }
        for st in stellingen
    ]
    return jsonify({'results': stellingen_formatted})


@login_required
def adjust_stickered(stelling_id, product_id):
    try:
        # 1) load before state
        before = fetch_one(
            """SELECT id, StellingId, idProductInfo, Stickered FROM stellinginhoud
            WHERE StellingId = %s AND idProductInfo = %s""",
            (stelling_id, product_id)
        )

        # 2) apply the update
        data = request.get_json()
        new_status = int(data.get("stickered", 0))
        execute_query(
            "UPDATE stellinginhoud SET Stickered = %s "
            "WHERE StellingId = %s AND idProductInfo = %s",
            (new_status, stelling_id, product_id)
        )

        # 3) load after state
        after = fetch_one(
            "SELECT id, StellingId, idProductInfo, Stickered FROM stellinginhoud "
            "WHERE StellingId = %s AND idProductInfo = %s",
            (stelling_id, product_id)
        )

        # 4) audit it
        audit_stellinginhoud('UPDATE', before_row=before, after_row=after)

        return jsonify({"success": True})
    except Exception as e:
        logging.error(f"Error updating stickered status: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@login_required
def bulk_set_pallet_size():
    if request.method == 'POST':
        stelling_ids = request.form.getlist('stelling_ids', type=int)
        size_mode    = request.form.get('size_mode')  # 'large' or 'euro'

        if not stelling_ids or size_mode not in ('large', 'euro'):
            flash("Select at least one stelling and choose Large or Euro.", "warning")
            return redirect(url_for('bulk_set_pallet_size'))

        new_val = 1 if size_mode == 'large' else 0

        try:
            # Update all rows in those stellingen
            for sid in stelling_ids:
                # fetch rows (for audit)
                rows = fetch_all(
                    "SELECT id, StellingId, idProductInfo, Stickered, IsLarge "
                    "FROM stellinginhoud WHERE StellingId=%s",
                    (sid,)
                )
                # update
                execute_query(
                    "UPDATE stellinginhoud SET IsLarge=%s WHERE StellingId=%s",
                    (new_val, sid)
                )
                # audit each row after
                for r in rows:
                    after = fetch_one(
                        "SELECT id, StellingId, idProductInfo, Stickered, IsLarge "
                        "FROM stellinginhoud WHERE id=%s",
                        (r['id'],)
                    )
                    audit_stellinginhoud('UPDATE', before_row=r, after_row=after)

            flash("Pallet sizes updated.", "success")
        except Exception as e:
            logging.error(f"bulk_set_pallet_size error: {e}")
            flash(f"Error updating pallet size: {str(e)}", "danger")

        return redirect(url_for('bulk_set_pallet_size'))

    response = make_response(render_template('bulk_set_pallet_size.html'))
    response.cache_control.no_store = True
    return response


@login_required
def empty_stelling():
    form = EmptyStellingForm()
    if form.validate_on_submit():
        stelling_id = form.stelling_id.data
        logging.debug(f"Attempting to empty stelling with ID: {stelling_id}")

        # 1) fetch all rows before deletion
        rows = fetch_all(
            "SELECT id,StellingId,idProductInfo,Stickered FROM stellinginhoud WHERE StellingId=%s",
            (stelling_id,)
        )

        try:
            # Delete all associations from stellinginhoud where StellingId matches
            execute_query("""
                DELETE FROM stellinginhoud
                WHERE StellingId = %s
            """, (stelling_id,))
            logging.info(f"All products removed from stelling ID: {stelling_id}")
            for r in rows:
                audit_stellinginhoud('DELETE', before_row=r, after_row=None)
                logging.info(f"Audit log entry created for deletion: {r}")
            flash("Stelling emptied successfully.", "success")
        except Exception as e:
            logging.error(f"Error emptying stelling ID {stelling_id}: {e}")
            flash(f"An error occurred while emptying the stelling: {str(e)}", "danger")
    else:
        logging.warning("EmptyStellingForm validation failed.")
        flash("Invalid request.", "danger")

    # Redirect back to the stelling_products page with the same stelling_ids
    # Assuming stelling_products expects 'stelling_ids' as query parameters
    return redirect(request.referrer or url_for('search'))


@login_required
def manage_products_for_stelling(stelling_id):
    logging.debug(f"Accessing manage_products_for_stelling for stelling_id: {stelling_id}")

    # Fetch stelling details
    stelling_records = fetch_all(
        "SELECT StellingId, StellingNaam FROM stellingen WHERE StellingId = %s",
        (stelling_id,)
    )

    if not stelling_records:
        logging.warning(f"Stelling with id {stelling_id} not found.")
        flash("Stelling not found.", "warning")
        return redirect(url_for('search'))

    # Assuming fetch_all returns a list of dictionaries
    stelling = stelling_records[0]

    # Fetch products currently in this stelling to populate remove_products choices
    products_in_stelling = fetch_all(
        """SELECT p.idProductInfo, p.ProductTitle
           FROM stellinginhoud sh
           JOIN active_products p ON sh.idProductInfo = p.idProductInfo
           WHERE sh.StellingId = %s
           ORDER BY p.ProductTitle ASC""",
        (stelling_id,)
    )

    product_ids_in_stelling = [p['idProductInfo'] for p in products_in_stelling]

    # Fetch all products
    all_products = fetch_all(
        "SELECT idProductInfo, ProductTitle FROM active_products AS ProductInfo ORDER BY ProductTitle ASC"
    )

    # Products not in this stelling
    products_not_in_stelling = [p for p in all_products if p['idProductInfo'] not in product_ids_in_stelling]

    form = ManageProductsForStellingForm()

    # Populate form choices
    form.add_products.choices = [(p['idProductInfo'], p['ProductTitle']) for p in products_not_in_stelling]
    form.remove_products.choices = [(p['idProductInfo'], p['ProductTitle']) for p in products_in_stelling]

    if form.validate_on_submit():
        logging.debug("Form has been submitted and validated successfully.")
        logging.debug(f"Form add_products: {form.add_products.data}")
        logging.debug(f"Form remove_products: {form.remove_products.data}")
        logging.debug(f"Stickered value: {form.stickered.data}")

        if form.submit_add.data and form.add_products.data:
            logging.debug(f"Attempting to add products: {form.add_products.data}")
            try:
                # Get the stickered value as integer
                stickered_value = int(form.stickered.data)
                logging.debug(f"Stickered value processed: {stickered_value}")

                # Assuming add_products data is a list of integers
                product_ids_to_add = form.add_products.data
                logging.debug(f"Processed product_ids to add: {product_ids_to_add}")

                for pid in product_ids_to_add:
                    logging.debug(f"Processing product_id: {pid}")
                    # Check if association exists
                    existing = fetch_one("""
                        SELECT 1 FROM stellinginhoud
                        WHERE StellingId = %s AND idProductInfo = %s
                        LIMIT 1
                    """, (stelling_id, pid))
                    logging.debug(f"Existing association for ProductId {pid} and StellingId {stelling_id}: {existing}")

                    if not existing:
                        logging.debug(f"Inserting association: ProductId={pid}, StellingId={stelling_id}, Stickered={stickered_value}")
                        execute_query("""
                            INSERT INTO stellinginhoud (StellingId, idProductInfo, Stickered)
                            VALUES (%s, %s, %s)
                        """, (stelling_id, pid, stickered_value))
                        new_row = fetch_one(
                            """SELECT id,StellingId,idProductInfo,Stickered FROM stellinginhoud
                            WHERE StellingId=%s AND idProductInfo=%s""",
                            (stelling_id, pid)
                        )
                        audit_stellinginhoud('INSERT', before_row=None, after_row=new_row)
                        logging.info(f"Audit log entry created for insertion: {new_row}")
                        logging.info(f"Inserted association: ProductId={pid}, StellingId={stelling_id}, Stickered={stickered_value}")
                        # Only if the user chose a size for the added products
                        size_mode = request.form.get('size_mode', 'leave')
                        if 'submit_add' in request.form and size_mode in ('large', 'euro'):
                            new_val = 1 if size_mode == 'large' else 0
                            product_ids = request.form.getlist('add_products')  # list of idProductInfo strings
                            if product_ids:
                                placeholders = ','.join(['%s'] * len(product_ids))
                                params = [new_val, stelling['StellingId']] + product_ids + [new_val]
                                execute_query(f"""
                                    UPDATE stellinginhoud
                                    SET IsLarge = %s
                                    WHERE StellingId = %s
                                    AND idProductInfo IN ({placeholders})
                                    AND (IsLarge IS NULL OR IsLarge <> %s)
                                """, tuple(params))
                    else:
                        logging.info(f"Association already exists for ProductId={pid}, StellingId={stelling_id}")

                flash("Products added successfully.", "success")
                logging.debug("Products added successfully. Redirecting...")
                return redirect(url_for('manage_products_for_stelling', stelling_id=stelling_id))
            except ValueError as ve:
                logging.error(f"ValueError during adding products: {ve}")
                flash("Invalid product IDs or stickered value provided.", "danger")
            except Exception as e:
                logging.error(f"Exception during adding products: {e}")
                flash(f"An error occurred while adding products: {str(e)}", "danger")

        if form.submit_remove.data and form.remove_products.data:
            logging.debug(f"Attempting to remove products: {form.remove_products.data}")
            try:
                for pid in form.remove_products.data:
                    # fetch before
                    old_row = fetch_one(
                        "SELECT id, StellingId, idProductInfo, Stickered FROM stellinginhoud "
                        "WHERE StellingId = %s AND idProductInfo = %s",
                        (stelling_id, pid)
                    )
                    logging.debug(f"Removing association: ProductId={pid}, StellingId={stelling_id}")
                    execute_query("""
                        DELETE FROM stellinginhoud
                        WHERE StellingId = %s AND idProductInfo = %s
                    """, (stelling_id, pid))
                    audit_stellinginhoud('DELETE', before_row=old_row, after_row=None)
                flash("Products removed successfully.", "success")
                logging.debug("Products removed successfully. Redirecting...")
                return redirect(url_for('manage_products_for_stelling', stelling_id=stelling_id))
            except Exception as e:
                logging.error(f"Exception during removing products: {e}")
                flash(f"An error occurred while removing products: {str(e)}", "danger")

    else:
        if request.method == 'POST':
            logging.warning("Form validation failed.")
            logging.debug(f"Form errors: {form.errors}")

    return render_template('manage_products_for_stelling.html', form=form, stelling=stelling)


@login_required
def manage_stellingen_for_product(product_id):
    logging.debug(f"Accessing manage_stellingen_for_product for product_id: {product_id}")

    # Fetch product details
    product = fetch_one(
        "SELECT idProductInfo, ProductTitle FROM ProductInfo WHERE idProductInfo = %s",
        (product_id,)
    )
    if not product:
        logging.warning(f"Product with id {product_id} not found.")
        flash("Product not found.", "warning")
        return redirect(url_for('search'))

    logging.debug(f"Fetched product: {product}")

    # Fetch stellingen currently associated with the product
    stellingen_for_product = fetch_all("""
        SELECT s.StellingId, s.StellingNaam
        FROM stellinginhoud sh
        JOIN stellingen s ON sh.StellingId = s.StellingId
        WHERE sh.idProductInfo = %s
        ORDER BY s.StellingNaam ASC
    """, (product_id,))

    logging.debug(f"Stellingen currently associated with product {product_id}: {stellingen_for_product}")

    # Fetch distinct locations for populating the location field
    locations = fetch_all("SELECT DISTINCT Location FROM stellingen ORDER BY Location ASC")
    logging.debug(f"Fetched locations: {locations}")

    form = ManageStellingenForProductForm()
        # Prepend the “All Locations” choice
    if locations:
        form.location.choices = [
            (0, '-- All Locations --')
        ] + [
            (loc['Location'], loc['Location'])
            for loc in locations
        ]
    else:
        form.location.choices = [
            (0, 'No Locations Available')
        ]

    # On initial GET, default to “All Locations”
    if request.method == 'GET':
        chosen = request.args.get('location', '0')
        form.location.data = chosen

    logging.debug(f"Location choices set to: {form.location.choices}")

    logging.debug(f"Remove stellingen choices set to: {form.remove_stellingen.choices}")
    logging.debug(f"Form stellingen add: {form.add_stellingen.data}")

    if form.validate_on_submit():
        selected = form.location.data
        logging.debug("Form has been submitted and validated successfully.")
        logging.debug(f"Form stellingen add: {form.add_stellingen.data}")
        logging.debug(f"Stickered value: {form.stickered.data}")
        if form.submit_add.data and form.add_stellingen.data:
            logging.debug(f"Attempting to add stellingen: {form.add_stellingen.data}")
            logging.debug(f"Submit_add.data: {form.submit_add.data}")
            try:
                # Get the stickered value as integer
                stickered_value = int(form.stickered.data)
                logging.debug(f"Stickered value processed: {stickered_value}")

                # Assuming add_stellingen data is a list of integers
                stelling_ids = form.add_stellingen.data
                logging.debug(f"Processed stelling_ids: {stelling_ids}")

                for sid in stelling_ids:
                    logging.debug(f"Processing stelling_id: {sid}")
                    # Check if association exists
                    existing = fetch_one("""
                        SELECT 1 FROM stellinginhoud
                        WHERE StellingId = %s AND idProductInfo = %s
                        LIMIT 1
                    """, (sid, product_id))
                    logging.debug(f"Existing association for StellingId {sid} and ProductId {product_id}: {existing}")

                    if not existing:
                        logging.debug(f"Inserting association: StellingId={sid}, ProductId={product_id}, Stickered={stickered_value}")
                        execute_query("""
                            INSERT INTO stellinginhoud (StellingId, idProductInfo, Stickered)
                            VALUES (%s, %s, %s)
                        """, (sid, product_id, stickered_value))
                        logging.info(f"Inserted association: StellingId={sid}, ProductId={product_id}, Stickered={stickered_value}")
                        # audit the insert
                        new_row = fetch_one(
                            "SELECT id, StellingId, idProductInfo, Stickered FROM stellinginhoud "
                            "WHERE StellingId = %s AND idProductInfo = %s",
                            (sid, product_id)
                        )
                        audit_stellinginhoud('INSERT', before_row=None, after_row=new_row)
                        size_mode = request.form.get('size_mode', 'leave')
                        if 'submit_add' in request.form and size_mode in ('large', 'euro'):
                            new_val = 1 if size_mode == 'large' else 0
                            stelling_ids = request.form.getlist('add_stellingen')  # list of StellingId strings
                            if stelling_ids:
                                placeholders = ','.join(['%s'] * len(stelling_ids))
                                params = [new_val, product['idProductInfo']] + stelling_ids + [new_val]
                                execute_query(f"""
                                    UPDATE stellinginhoud
                                    SET IsLarge = %s
                                    WHERE idProductInfo = %s
                                    AND StellingId IN ({placeholders})
                                    AND (IsLarge IS NULL OR IsLarge <> %s)
                                """, tuple(params))
                    else:
                        logging.info(f"Association already exists for StellingId={sid}, ProductId={product_id}")

                flash("Stellingen added successfully.", "success")
                logging.debug("Stellingen added successfully. Redirecting...")
                return redirect(
                    url_for(
                        'manage_stellingen_for_product',
                        product_id=product_id,
                        location=selected
                    )
                )
            except ValueError as ve:
                logging.error(f"ValueError during adding stellingen: {ve}")
                flash("Invalid stelling IDs or stickered value provided.", "danger")
            except Exception as e:
                logging.error(f"Exception during adding stellingen: {e}")
                flash(f"An error occurred while adding stellingen: {str(e)}", "danger")

        if form.submit_remove.data and form.remove_stellingen.data:
            # Existing remove handling
            logging.debug(f"Attempting to remove stellingen: {form.remove_stellingen.data}")
            try:
                for sid in form.remove_stellingen.data:
                    # fetch before
                    old_row = fetch_one(
                        "SELECT id, StellingId, idProductInfo, Stickered FROM stellinginhoud "
                        "WHERE StellingId = %s AND idProductInfo = %s",
                        (sid, product_id)
                    )
                    logging.debug(f"Removing association: StellingId={sid}, ProductId={product_id}")
                    execute_query("""
                        DELETE FROM stellinginhoud
                        WHERE StellingId = %s AND idProductInfo = %s
                    """, (sid, product_id))
                    logging.info(f"Removed association: StellingId={sid}, ProductId={product_id}")
                    # audit the delete
                    audit_stellinginhoud('DELETE', before_row=old_row, after_row=None)
                flash("Stellingen removed successfully.", "success")
                logging.debug("Stellingen removed successfully. Redirecting...")
                return redirect(url_for('manage_stellingen_for_product', product_id=product_id))
            except Exception as e:
                logging.error(f"Exception during removing stellingen: {e}")
                flash(f"An error occurred while removing stellingen: {str(e)}", "danger")

    else:
        if request.method == 'POST':
            logging.warning("Form validation failed.")
            logging.debug(f"Form errors: {form.errors}")

    return render_template('manage_stellingen_for_product.html', form=form, product=product,
                           location_groups=load_location_groups(fetch_all, [product_id]).get(product_id))


@login_required
def move_pallets():
    # Read filter params for GET
    product_id    = request.args.get('product_id', type=int)
    dest_location = request.args.get('dest_location', default=None, type=str)

    if request.method == 'POST':
        source_ids       = request.form.getlist('source_stelling_ids', type=int)
        destination_id   = request.form.get('destination_stelling_id', type=int)
        size_mode        = request.form.get('size_mode', 'leave')  # 'leave' | 'large' | 'euro'

        if not source_ids or not destination_id:
            flash("Please select at least one source stelling and a destination.", "warning")
            return redirect(url_for('move_pallets',
                                    product_id=product_id,
                                    dest_location=dest_location))

        # 1) gather all rows to move (include IsLarge for proper audit)
        all_rows = []
        for src_id in source_ids:
            rows = fetch_all(
                "SELECT id, StellingId, idProductInfo, Stickered, IsLarge "
                "FROM stellinginhoud WHERE StellingId = %s",
                (src_id,)
            )
            all_rows.extend(rows)

        # 2) perform the move (and optionally set IsLarge)
        try:
            for row in all_rows:
                before = row.copy()

                if size_mode == 'large':
                    execute_query(
                        "UPDATE stellinginhoud SET StellingId = %s, IsLarge = 1 WHERE id = %s",
                        (destination_id, row['id'])
                    )
                elif size_mode == 'euro':
                    execute_query(
                        "UPDATE stellinginhoud SET StellingId = %s, IsLarge = 0 WHERE id = %s",
                        (destination_id, row['id'])
                    )
                else:
                    execute_query(
                        "UPDATE stellinginhoud SET StellingId = %s WHERE id = %s",
                        (destination_id, row['id'])
                    )

                after = fetch_one(
                    "SELECT id, StellingId, idProductInfo, Stickered, IsLarge "
                    "FROM stellinginhoud WHERE id = %s",
                    (row['id'],)
                )

                # 3) audit
                audit_stellinginhoud('UPDATE', before_row=before, after_row=after)

            flash("Pallets moved successfully.", "success")
        except Exception as e:
            logging.error(f"Error moving pallets: {e}")
            flash(f"An error occurred while moving pallets: {str(e)}", "danger")

        return redirect(url_for('move_pallets',
                                product_id=product_id,
                                dest_location=dest_location))

    # ------- GET: load options for the page -------
    # Dest locations dropdown
    dest_locations = fetch_all(
        "SELECT DISTINCT Location FROM stellingen ORDER BY Location"
    )

    product_choice = None
    if product_id:
        product_choice = fetch_one(
            "SELECT idProductInfo, ASIN, ProductTitle FROM ProductInfo WHERE idProductInfo=%s",
            (product_id,)
        )

    return render_template(
        'move_pallets.html',
        dest_locations=dest_locations,
        dest_location=dest_location,
        product_id=product_id,
        product_choice=product_choice
    )
