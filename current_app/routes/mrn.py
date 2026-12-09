"""MRN review and checkmark endpoints."""

from flask import flash, jsonify, redirect, render_template, request, url_for
from flask_login import login_required

from db import execute_query, fetch_all, fetch_one
from forms import ToggleCheckmarkForm


@login_required
def mrn():
    q = (request.args.get('q') or '').strip()
    params = []
    where = "WHERE COALESCE(NULLIF(TRIM(mrn), ''), '') <> ''"  # exclude empty mrn
    limit_clause = ""

    if q:
        like = f"%{q.lower()}%"
        where += """
            AND (
                LOWER(shipment_confirmation_id) LIKE %s
                OR LOWER(trackingId) LIKE %s
                OR LOWER(mrn) LIKE %s
            )
        """
        params = [like, like, like]
        limit_clause = "LIMIT 500"  # only limit when searching

    sql = f"""
        SELECT id, shipment_confirmation_id, trackingId, mrn, done
        FROM shipment_boxes
        {where}
        ORDER BY done ASC, shipment_confirmation_id DESC, trackingId DESC
        {limit_clause}
    """
    box_info = fetch_all(sql, tuple(params))
    form = ToggleCheckmarkForm()
    return render_template('mrn.html', box_info=box_info, form=form, q=q)


@login_required
def toggle_checkmark_mrn(id):
    form = ToggleCheckmarkForm()
    if form.validate_on_submit():
        # Fetch current checkmark status
        query = "SELECT done FROM shipment_boxes WHERE id = %s"
        result = fetch_one(query, (id,))
        if result:
            new_status = 0 if result['done'] else 1
            update_query = "UPDATE shipment_boxes SET done = %s WHERE id = %s"
            execute_query(update_query, (new_status, id))
            flash('Checkmark status updated successfully.', 'success')
        else:
            flash('Shipment box not found.', 'error')
    else:
        flash('Invalid form submission.', 'error')
    return redirect(url_for('mrn'))


@login_required
def api_mrn_search():
    q = (request.args.get('q') or '').strip()
    params = []
    where = "WHERE COALESCE(NULLIF(TRIM(mrn), ''), '') <> ''"  # exclude empty mrn
    limit_clause = ""

    if q:
        like = f"%{q.lower()}%"
        where += """
            AND (
                LOWER(shipment_confirmation_id) LIKE %s
                OR LOWER(trackingId) LIKE %s
                OR LOWER(mrn) LIKE %s
            )
        """
        params = [like, like, like]
        limit_clause = "LIMIT 500"

    sql = f"""
        SELECT id, shipment_confirmation_id, trackingId, mrn, done
        FROM shipment_boxes
        {where}
        ORDER BY done ASC, shipment_confirmation_id DESC, trackingId DESC
        {limit_clause}
    """
    rows = fetch_all(sql, tuple(params))

    rows_html = render_template(
        '_mrn_rows.html',
        rows=rows,
        form=ToggleCheckmarkForm(),
        q=q
    )
    return jsonify({"rows_html": rows_html, "total": len(rows)})
