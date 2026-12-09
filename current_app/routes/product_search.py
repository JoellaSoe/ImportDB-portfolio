"""Product search and search-result pages."""

import shlex

from flask import flash, redirect, render_template, request, url_for
from flask_login import login_required

from db import fetch_all, fetch_one
from forms import BulkDeleteForm, SearchFormVoorraad, UpdateImporttoysForm
from product_inventory import PRODUCT_INVENTORY_FIELDS


ALLOWED_SORT_COLUMNS = {
    'ProductInfo.ProductTitle': 'ProductInfo.ProductTitle',
    'Inventory.Importtoys': 'Inventory.Importtoys',
    'Inventory.Amazon': 'ProductInventory.Amazon',
    'Inventory.GlobalUSA': 'ProductInventory.GlobalUSA',
    'Inventory.Zapfilment': 'ProductInventory.Zapfilment',
    'Inventory.outbound': 'ProductInventory.outbound',
    'Inventory.printed_usa': 'ProductInventory.printed_usa'
}


@login_required
def search():
    # --- Read GET params early (do not overwrite these names) ---
    selected_location_param = request.args.get('location')
    selected_stelling_ids = request.args.getlist('stelling')   # strings from querystring
    selected_product_ids  = request.args.getlist('product')    # strings from querystring
    free_text_param       = request.args.get('free_text', '').strip() if request.method == 'GET' else ''

    form = SearchFormVoorraad()

    # --- Build choices (rename query result to avoid clobbering) ---
    all_products = fetch_all("SELECT idProductInfo, ASIN, ProductTitle FROM active_products AS ProductInfo ORDER BY ProductTitle ASC")
    form.product.choices = (
        [(0, '-- All Products --')] +
        [(p['idProductInfo'], f"{p['ASIN']} - {p['ProductTitle']}") for p in all_products]
        if all_products else [(0, 'No Products Available')]
    )

    locations = fetch_all("SELECT DISTINCT Location FROM stellingen ORDER BY Location ASC")
    form.location.choices = (
        [('0', '-- All Locations --')] +
        [(str(loc['Location']), str(loc['Location'])) for loc in locations]
        if locations else [('0', 'No Locations Available')]
    )

    # NOTE: stelling choices are likely loaded via AJAX Select2; if you also render static choices, populate here.
    # form.stelling.choices = [...]

    # --- Pre-fill form values from GET when present ---
    if request.method == 'GET':
        # location
        if selected_location_param:
            form.location.data = str(selected_location_param)
        else:
            # default only if not provided
            form.location.data = '0'

        # multiple selects come as strings; WTForms often expects list of ints
        try:
            form.product.data = [int(x) for x in selected_product_ids] if selected_product_ids else []
        except ValueError:
            form.product.data = []

        try:
            form.stelling.data = [int(x) for x in selected_stelling_ids] if selected_stelling_ids else []
        except ValueError:
            form.stelling.data = []

        # free text (if you added this field)
        if hasattr(form, 'free_text'):
            form.free_text.data = free_text_param

        # If user submitted via GET (bookmark/share), route them
        if free_text_param:
            return redirect(url_for('search_results', query=free_text_param))

        if selected_product_ids and not selected_stelling_ids:
            return redirect(url_for('product_voorraad', product_ids=selected_product_ids))
        if selected_stelling_ids and not selected_product_ids:
            return redirect(url_for('stelling_products', stelling_ids=selected_stelling_ids))
        if selected_product_ids and selected_stelling_ids:
            flash('Please select either products or stellingen, not both.', 'warning')
            return redirect(url_for('search'))

        # fall-through: render the page
        return render_template('search.html', form=form)

    # --- POST handling (kept for backward-compat or non-demo use) ---
    if request.method == 'POST' and form.validate_on_submit():
        # free text wins
        if hasattr(form, 'free_text') and form.free_text.data and form.free_text.data.strip():
            return redirect(url_for('search_results', query=form.free_text.data.strip()))

        selected_location = form.location.data if str(form.location.data) != '0' else None
        selected_stellingen_post = form.stelling.data or []   # list[int]
        selected_products_post   = form.product.data or []    # list[int]

        if selected_products_post and not selected_stellingen_post:
            return redirect(url_for('product_voorraad', product_ids=selected_products_post))
        if selected_stellingen_post and not selected_products_post:
            return redirect(url_for('stelling_products', stelling_ids=selected_stellingen_post))
        if selected_products_post and selected_stellingen_post:
            flash('Please select either products or stellingen, not both.', 'warning')
            return redirect(url_for('search'))

        flash('Please select at least one search criterion.', 'warning')
        return redirect(url_for('search'))

    # default render
    return render_template('search.html', form=form)


@login_required
def search_ajax():
    # Retrieve GET parameters
    query = request.args.get('query', '').strip()
    sort_by = request.args.get('sort_by', '').strip()
    sort_order = request.args.get('sort_order', 'ASC').upper()

    # Validate sort parameters (default if invalid)
    if sort_by not in ALLOWED_SORT_COLUMNS:
        sort_by = 'ProductInfo.ProductTitle'
    if sort_order not in ['ASC', 'DESC']:
        sort_order = 'ASC'

    try:
        page = int(request.args.get('page', 1))
        per_page = int(request.args.get('per_page', 50))
    except ValueError:
        page = 1
        per_page = 50
    offset = (page - 1) * per_page

    # Base SQL for fetching products
    sql = """
        SELECT
            ProductInfo.idProductInfo,
            ProductInfo.ASIN,
            ProductInfo.ProductTitle,
            ProductInfo.ProductNotes,
            ProductInfo.Image,
            ProductInfo.inventory_multiplier,
            Inventory.Importtoys,
            COALESCE(ProductInventory.GlobalUSA, 0) AS GlobalUSA,
            COALESCE(ProductInventory.Amazon, 0) AS Amazon,
            COALESCE(ProductInventory.Zapfilment, 0) AS Zapfilment,
            COALESCE(ProductInventory.outbound, 0) AS outbound,
            COALESCE(ProductInventory.printed_usa, 0) AS printed_usa,
            Inventory.inventory_item_id
        FROM
            active_products AS ProductInfo
        LEFT JOIN Inventory ON ProductInfo.inventory_item_id = Inventory.inventory_item_id
        LEFT JOIN ProductInventory ON ProductInventory.idProductInfo = ProductInfo.idProductInfo
        WHERE 1=1
    """
    params = []

    # Build search conditions: split query into terms
    if query:
        try:
            terms = shlex.split(query)
        except ValueError:
            terms = query.split()
        for term in terms:
            sql += " AND (ProductInfo.ASIN LIKE %s OR ProductInfo.ProductTitle LIKE %s OR ProductInfo.Modelnumber LIKE %s OR ProductInfo.Barcode LIKE %s OR ProductInfo.ASIN_US LIKE %s)"
            params.extend([f"%{term}%", f"%{term}%", f"%{term}%", f"%{term}%", f"%{term}%"])

    # Build ordering, limit, and offset
    sql += f" ORDER BY {ALLOWED_SORT_COLUMNS[sort_by]} {sort_order} LIMIT %s OFFSET %s"
    params.extend([per_page, offset])

    # Fetch the paginated results
    products = fetch_all(sql, params=params)

    for product in products:
        multiplier = int(product.get("inventory_multiplier") or 1)
        if multiplier < 1:
            multiplier = 1

        product["inventory_multiplier"] = multiplier
        product["is_set"] = multiplier > 1

        if product.get("Importtoys") is not None:
            product["Importtoys"] = int(product["Importtoys"] or 0) // multiplier

    # --- Now, get the total count of matching results ---
    count_sql = """
        SELECT COUNT(DISTINCT ProductInfo.idProductInfo) as total
        FROM active_products AS ProductInfo
        LEFT JOIN Inventory ON ProductInfo.inventory_item_id = Inventory.inventory_item_id
        WHERE 1=1
    """
    count_params = []
    if query:
        for term in terms:
            count_sql += " AND (ProductInfo.ASIN LIKE %s OR ProductInfo.ProductTitle LIKE %s OR ProductInfo.Modelnumber LIKE %s OR ProductInfo.Barcode LIKE %s)"
            count_params.extend([f"%{term}%", f"%{term}%", f"%{term}%", f"%{term}%"])
    count_result = fetch_one(count_sql, params=count_params)
    total_results = int(count_result["total"]) if count_result and "total" in count_result else 0

    # Prepare WTForms for each product (if applicable)
    forms = {}
    for product in products:
        form = UpdateImporttoysForm()
        form.inventory_item_id.data = product.get("inventory_item_id")
        form.Importtoys.data = product.get("Importtoys")
        forms[str(product.get("idProductInfo"))] = form

    return render_template(
        'search_results_partial.html',
        products=products,
        total_results=total_results,
        page=page,
        per_page=per_page,
        forms=forms,
        selected_columns=set()  # or your actual selected columns
    )


@login_required
def search_results():
    query = request.args.get('query', '').strip()
    volume_mismatch = request.args.get('volume_mismatch')
    sort_by = request.args.get('sort_by', '').strip()
    sort_order = request.args.get('sort_order', 'ASC').upper()
    bulk_delete_form = BulkDeleteForm()

    try:
        page = int(request.args.get('page', 1))
        per_page = int(request.args.get('per_page', 50))
        if page < 1 or per_page < 1:
            raise ValueError
        offset = (page - 1) * per_page
    except ValueError:
        flash('Invalid pagination parameters.', 'error')
        return redirect(url_for('search_results'))

    # Remove any filters referencing the removed AM tables.
    filters = []
    selected_columns = set()
    additional_columns = set()

    for key in request.args:
        if key.startswith('column_'):
            filter_id = key.split('_')[1]
            table = request.args.get(f'table_{filter_id}', '').strip()
            column = request.args.get(f'column_{filter_id}', '').strip()
            try:
                min_value = float(request.args.get(f'min_{filter_id}', '').strip())
            except ValueError:
                min_value = None
            try:
                max_value = float(request.args.get(f'max_{filter_id}', '').strip())
            except ValueError:
                max_value = None
            if table and column:
                if table == "Inventory" and column in PRODUCT_INVENTORY_FIELDS:
                    table = "ProductInventory"
                filters.append((table, column, min_value, max_value))
                selected_columns.add((table, column))
                # No additional columns since AM tables are removed

    selected_columns_list = ', '.join([f'{table}.{column}' for table, column in selected_columns])
    additional_columns_list = ', '.join(additional_columns)
    select_clause = ""
    if selected_columns_list:
        select_clause += f", {selected_columns_list}"
    if additional_columns_list:
        select_clause += f", {additional_columns_list}"

    ALLOWED_SORT_COLUMNS = {
        'Inventory.Importtoys': 'Inventory.Importtoys',
        'Inventory.GlobalUSA': 'ProductInventory.GlobalUSA',
        'Inventory.Amazon': 'ProductInventory.Amazon',
        'Inventory.Zapfilment': 'ProductInventory.Zapfilment',
        'Inventory.outbound': 'ProductInventory.outbound',
        'Inventory.printed_usa': 'ProductInventory.printed_usa',
        'ProductInfo.Width': 'ProductInfo.Width',
        'ProductInfo.Height': 'ProductInfo.Height',
        'ProductInfo.Length': 'ProductInfo.Length',
        'ProductInfo.Weight': 'ProductInfo.Weight',
        'ProductInfo.Volume': 'ProductInfo.Volume',
        'ProductInfo.ProductTitle': 'ProductInfo.ProductTitle',
        'ProductInfo.ProductNotes': 'ProductInfo.ProductNotes'
    }

    # Volume mismatch functionality is no longer available.
    if volume_mismatch:
        flash("Volume mismatch functionality is not available.", "error")
        return redirect(url_for('search_results'))

    base_sql = f"""
        SELECT
            ProductInfo.idProductInfo,
            ProductInfo.ASIN,
            ProductInfo.ProductTitle,
            ProductInfo.ProductNotes,
            ProductInfo.Image,
            ProductInfo.inventory_multiplier,
            Inventory.Importtoys,
            COALESCE(ProductInventory.GlobalUSA, 0) AS GlobalUSA,
            COALESCE(ProductInventory.Amazon, 0) AS Amazon,
            COALESCE(ProductInventory.Zapfilment, 0) AS Zapfilment,
            COALESCE(ProductInventory.outbound, 0) AS outbound,
            COALESCE(ProductInventory.printed_usa, 0) AS printed_usa,
            Inventory.inventory_item_id
            {select_clause}
        FROM
            active_products AS ProductInfo
        LEFT JOIN Inventory ON ProductInfo.inventory_item_id = Inventory.inventory_item_id
        LEFT JOIN ProductInventory ON ProductInventory.idProductInfo = ProductInfo.idProductInfo
    """

    params = []
    where_clauses = []

    if query:
        try:
            terms = shlex.split(query)
        except ValueError:
            terms = query.split()

        for term in terms:
            where_clauses.append("(ProductInfo.ASIN LIKE %s OR ProductInfo.ProductTitle LIKE %s OR ProductInfo.Modelnumber LIKE %s OR ProductInfo.Barcode LIKE %s OR ProductInfo.ASIN_US LIKE %s)")
            params.extend([f"%{term}%", f"%{term}%", f"%{term}%", f"%{term}%", f"%{term}%"])

    if where_clauses:
        base_sql += " WHERE " + " AND ".join(where_clauses)
    else:
        base_sql += " WHERE 1=1"

    for table, column, min_val, max_val in filters:
        if min_val is not None and max_val is not None:
            base_sql += f" AND ({table}.{column} BETWEEN %s AND %s)"
            params.extend([min_val, max_val])

    base_sql += " GROUP BY ProductInfo.idProductInfo"

    if sort_by in ALLOWED_SORT_COLUMNS:
        sort_order = 'ASC' if sort_order == 'ASC' else 'DESC'
        sort_column = ALLOWED_SORT_COLUMNS[sort_by]
        base_sql += f" ORDER BY {sort_column} {sort_order}"
    else:
        base_sql += " ORDER BY ProductInfo.ProductTitle ASC"

    base_sql += " LIMIT %s OFFSET %s"
    params.extend([per_page, offset])

    products = fetch_all(base_sql, params=params)

    forms = {}

    for product in products:
        multiplier = int(product.get("inventory_multiplier") or 1)
        if multiplier < 1:
            multiplier = 1

        product["inventory_multiplier"] = multiplier
        product["is_set"] = multiplier > 1

        if product.get("Importtoys") is not None:
            product["Importtoys"] = int(product["Importtoys"] or 0) // multiplier

        form = UpdateImporttoysForm()
        form.inventory_item_id.data = product.get("inventory_item_id")
        form.Importtoys.data = product.get("Importtoys")

        forms[str(product.get("idProductInfo"))] = form

    count_sql = """
        SELECT COUNT(DISTINCT ProductInfo.idProductInfo) as total
        FROM
            active_products AS ProductInfo
        LEFT JOIN Inventory ON ProductInfo.inventory_item_id = Inventory.inventory_item_id
    """

    count_params = []
    count_where_clauses = []

    if query:
        try:
            terms = shlex.split(query)
        except ValueError:
            terms = query.split()

        for term in terms:
            count_where_clauses.append("(ProductInfo.ASIN LIKE %s OR ProductInfo.ProductTitle LIKE %s OR ProductInfo.Modelnumber LIKE %s OR ProductInfo.Barcode LIKE %s)")
            count_params.extend([f"%{term}%", f"%{term}%", f"%{term}%", f"%{term}%"])

    if count_where_clauses:
        count_sql += " WHERE " + " AND ".join(count_where_clauses)
    else:
        count_sql += " WHERE 1=1"

    for table, column, min_val, max_val in filters:
        if min_val is not None and max_val is not None:
            count_sql += f" AND ({table}.{column} BETWEEN %s AND %s)"
            count_params.extend([min_val, max_val])

    count_response = fetch_one(count_sql, params=count_params)
    total_results_count = int(count_response['total']) if count_response and 'total' in count_response else 0

    return render_template(
        'search_results.html',
        products=products,
        total_results=total_results_count,
        selected_columns=selected_columns,
        additional_columns=additional_columns,
        page=page,
        per_page=per_page,
        forms=forms,
        bulk_delete_form=bulk_delete_form
    )
