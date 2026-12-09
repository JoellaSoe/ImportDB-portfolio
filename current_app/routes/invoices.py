"""Invoice screens, receipt totals, and invoice PDF endpoints."""

from datetime import date, datetime
import os
import shlex

from flask import abort, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required
from werkzeug.datastructures import FileStorage
from werkzeug.utils import secure_filename

from db import execute_query, fetch_all, fetch_one, get_db
from invoice_workspace import insert_invoice_lines, load_invoice_workspace, parse_invoice_lines
from product_files import allowed_pdf_file


def _save_invoice_pdf(file: FileStorage) -> str | None:
    if not file or not file.filename:
        return None
    filename = secure_filename(file.filename)
    ext = os.path.splitext(filename)[1].lower()
    if not allowed_pdf_file(filename, file.mimetype):
        return None
    # prevent collisions
    ts = datetime.now().strftime("%Y%m%d%H%M%S")
    final = secure_filename(f"{ts}_{filename}")
    path = os.path.join(current_app.config["INVOICE_UPLOAD_DIR"], final)
    file.save(path)
    return final


@login_required
def invoices_list():
    q = (request.args.get('q') or '').strip()
    date_from = (request.args.get('date_from') or '').strip()
    date_to = (request.args.get('date_to') or '').strip()
    completed = request.args.get('completed', 'all')
    if completed not in ('all', '1', '0'):
        completed = 'all'
    page = max(request.args.get('page', 1, type=int) or 1, 1)
    params = []
    where = "WHERE 1=1"

    for value in (date_from, date_to):
        if value:
            try:
                date.fromisoformat(value)
            except ValueError:
                abort(400, description='Use a valid invoice date (YYYY-MM-DD).')
    if date_from and date_to and date_from > date_to:
        abort(400, description='The start date must be on or before the end date.')
    if date_from:
        where += ' AND i.invoice_date >= %s'
        params.append(date_from)
    if date_to:
        where += ' AND i.invoice_date <= %s'
        params.append(date_to)
    if completed != 'all':
        where += ' AND COALESCE(i.completed, 0) = %s'
        params.append(int(completed))

    if q:
        try:
            terms = shlex.split(q)
        except ValueError:
            terms = q.split()

        for term in terms:
            like = f"%{term}%"
            where += """
                AND (
                    i.supplier_name LIKE %s
                    OR i.invoice_number LIKE %s
                    OR EXISTS (
                        SELECT 1
                        FROM InvoiceItems ii
                        LEFT JOIN ProductInfo p
                            ON p.idProductInfo = ii.idProductInfo
                        WHERE ii.invoice_id = i.invoice_id
                          AND (
                              p.ProductTitle LIKE %s
                              OR p.Barcode LIKE %s
                              OR p.ASIN LIKE %s
                              OR p.Modelnumber LIKE %s
                          )
                    )
                )
            """
            params += [like, like, like, like, like, like]

    sql = f"""
        SELECT i.invoice_id, i.supplier_name, i.invoice_number, i.invoice_date,
               i.pdf_filename, i.completed, i.comment
        FROM Invoices i
        {where}
        ORDER BY i.invoice_date DESC, i.invoice_id DESC
        LIMIT 11 OFFSET %s
    """

    rows = fetch_all(sql, tuple(params) + ((page - 1) * 10,))
    has_next = len(rows) > 10
    rows = rows[:10]

    load_invoice_workspace(rows, fetch_all)
    return render_template('invoices_list.html', invoices=rows, q=q,
                           page=page, has_next=has_next, date_from=date_from,
                           date_to=date_to, completed=completed)


@login_required
def delete_invoice(invoice_id):
    inv = fetch_one("SELECT * FROM Invoices WHERE invoice_id=%s", (invoice_id,))
    if not inv:
        flash('Invoice not found.', 'error')
        return redirect(url_for('invoices_list'))

    # Delete from Invoices → InvoiceItems are removed automatically (ON DELETE CASCADE)
    execute_query("DELETE FROM Invoices WHERE invoice_id=%s", (invoice_id,))

    # Delete the PDF file if it exists
    if inv.get('pdf_filename'):
        path = os.path.join(current_app.config["INVOICE_UPLOAD_DIR"], inv['pdf_filename'])
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception as e:
            print("Warning: couldn't delete file:", e)

    flash(f"Invoice {inv['invoice_number']} deleted.", 'success')
    return redirect(url_for('invoices_list'))


@login_required
def toggle_invoice_complete(invoice_id):
    if not fetch_one("SELECT invoice_id FROM Invoices WHERE invoice_id=%s", (invoice_id,)):
        abort(404)
    completed = request.form.get('completed')
    if completed not in ('0', '1'):
        abort(400)
    if not execute_query("""
        UPDATE Invoices
        SET completed = %s
        WHERE invoice_id = %s
    """, (int(completed), invoice_id)):
        return jsonify({'status': 'error'}), 503
    return {"status": "ok"}


@login_required
def invoices_new():
    if request.method == 'POST':
        supplier_name  = request.form.get('supplier_name', '').strip()
        invoice_number = request.form.get('invoice_number', '').strip()
        invoice_date   = request.form.get('invoice_date', '').strip()
        pdf_file       = request.files.get('pdf_file')

        if not supplier_name or not invoice_number or not invoice_date:
            flash('Supplier, invoice number, and date are required.', 'error')
            return redirect(url_for('invoices_new'))

        try:
            product_ids, quantities = parse_invoice_lines(request.form)
        except ValueError as error:
            flash(str(error), 'error')
            return redirect(url_for('invoices_new'))

        pdf_filename = _save_invoice_pdf(pdf_file)

        conn = get_db()
        conn.start_transaction()
        cur = conn.cursor(dictionary=True)

        try:
            # 1) Insert invoice
            cur.execute("""
                INSERT INTO Invoices (supplier_name, invoice_number, invoice_date, pdf_filename, created_by)
                VALUES (%s, %s, %s, %s, %s)
            """, (supplier_name, invoice_number, invoice_date, pdf_filename, current_user.username))
            new_invoice_id = cur.lastrowid

            # Save product quantities in the same transaction
            insert_invoice_lines(
                cur=cur,
                invoice_id=new_invoice_id,
                product_ids=product_ids,
                quantities=quantities
            )

            conn.commit()

            flash('Invoice created.', 'success')
            return redirect(url_for('invoice_detail', invoice_id=new_invoice_id))

        except Exception:
            conn.rollback()
            raise
        finally:
            try:
                cur.close()
            except Exception:
                pass

    return render_template('invoices_new.html')


@login_required
def invoice_set_comment(invoice_id):
    inv = fetch_one("SELECT invoice_id FROM Invoices WHERE invoice_id=%s", (invoice_id,))
    if not inv:
        abort(404)

    comment = (request.form.get("comment") or "").strip()

    if not execute_query(
        "UPDATE Invoices SET comment=%s WHERE invoice_id=%s",
        (comment if comment else None, invoice_id)
    ):
        return jsonify({'ok': False}), 503

    return jsonify({"ok": True})


@login_required
def invoice_detail(invoice_id):
    inv = fetch_one("SELECT * FROM Invoices WHERE invoice_id=%s", (invoice_id,))
    if not inv:
        abort(404)

    load_invoice_workspace([inv], fetch_all)
    return render_template('invoice_detail.html', inv=inv, lines=inv['lines'])


@login_required
def invoice_pdf(invoice_id):
    inv = fetch_one("SELECT pdf_filename FROM Invoices WHERE invoice_id=%s", (invoice_id,))
    if not inv or not inv.get('pdf_filename'):
        abort(404)
    path = os.path.join(current_app.config["INVOICE_UPLOAD_DIR"], inv['pdf_filename'])
    if not os.path.exists(path):
        abort(404)
    # Serve inline
    return send_file(path, mimetype='application/pdf', as_attachment=False, download_name=os.path.basename(path))


@login_required
def invoice_edit(invoice_id):
    inv = fetch_one("SELECT * FROM Invoices WHERE invoice_id=%s", (invoice_id,))
    if not inv:
        abort(404)

    load_invoice_workspace([inv], fetch_all)
    lines = inv['lines']

    if request.method == 'POST':
        supplier_name  = request.form.get('supplier_name', '').strip()
        invoice_number = request.form.get('invoice_number', '').strip()
        invoice_date   = request.form.get('invoice_date', '').strip()
        pdf_file       = request.files.get('pdf_file')

        if not supplier_name or not invoice_number or not invoice_date:
            flash('Supplier, invoice number, and date are required.', 'error')
            return redirect(url_for('invoice_edit', invoice_id=invoice_id))

        try:
            product_ids, quantities = parse_invoice_lines(request.form)
        except ValueError as error:
            flash(str(error), 'error')
            return redirect(url_for('invoice_edit', invoice_id=invoice_id))

        conn = get_db()
        conn.start_transaction()
        cur = conn.cursor(dictionary=True)

        try:
            pdf_filename = inv['pdf_filename']
            if pdf_file:
                pdf_filename = _save_invoice_pdf(pdf_file)

            cur.execute("""
                UPDATE Invoices
                SET supplier_name=%s,
                    invoice_number=%s,
                    invoice_date=%s,
                    pdf_filename=%s
                WHERE invoice_id=%s
            """, (supplier_name, invoice_number, invoice_date, pdf_filename, invoice_id))

            # Replace saved product quantities
            cur.execute("DELETE FROM InvoiceItems WHERE invoice_id=%s", (invoice_id,))

            # Save product quantities in the same transaction
            insert_invoice_lines(
                cur=cur,
                invoice_id=invoice_id,
                product_ids=product_ids,
                quantities=quantities
            )

            conn.commit()

            flash('Invoice updated.', 'success')
            return redirect(url_for('invoice_detail', invoice_id=invoice_id))

        except Exception:
            conn.rollback()
            raise
        finally:
            try:
                cur.close()
            except Exception:
                pass

    return render_template(
        'invoices_edit.html',
        inv=inv,
        lines=lines
    )


@login_required
def received_unlinked():
    return redirect(url_for('received_products'))


@login_required
def api_product_receiving_context():
    product_id = request.args.get('product_id', type=int)

    if not product_id:
        return jsonify({'ok': False, 'error': 'product_id required'}), 400

    received_rows = fetch_all("""
        SELECT rp.received_product_id, rp.quantity_received, rp.received_date,
               s.shipment_date, rp.shipment_id, s.packing_slip_number,
               s.supplier_name, p.purchase_order_number, p.date_of_purchase
        FROM ReceivedProducts rp
        LEFT JOIN Shipments s ON s.shipment_id = rp.shipment_id
        LEFT JOIN Purchases p ON p.purchase_id = s.purchase_id
        WHERE rp.idProductInfo = %s
        ORDER BY rp.received_date DESC, rp.received_product_id DESC
    """, (product_id,))

    total_row = fetch_one("""
        SELECT COALESCE(SUM(quantity_invoiced), 0) AS quantity
        FROM InvoiceItems WHERE idProductInfo = %s
    """, (product_id,))
    invoice_id = request.args.get('invoice_id', type=int)
    current_row = fetch_one("""
        SELECT COALESCE(SUM(quantity_invoiced), 0) AS quantity
        FROM InvoiceItems WHERE idProductInfo = %s AND invoice_id = %s
    """, (product_id, invoice_id)) if invoice_id else None

    purchase_lines = fetch_all("""
        SELECT
            pd.purchase_detail_id,
            pd.purchase_id,
            pd.quantity_ordered,
            pd.price_per_unit,
            pd.currency,
            pd.price_includes_tax,
            pd.location,

            p.purchase_order_number,
            p.date_of_purchase,
            p.supplier_name
        FROM PurchaseDetails pd
        JOIN Purchases p
            ON p.purchase_id = pd.purchase_id
        WHERE pd.idProductInfo = %s
        ORDER BY p.date_of_purchase DESC, pd.purchase_detail_id DESC
    """, (product_id,))

    return jsonify({
        'ok': True,
        'received_rows': received_rows,
        'purchase_lines': purchase_lines,
        'total_invoiced_other': int((total_row or {}).get('quantity') or 0) - int((current_row or {}).get('quantity') or 0)
    })
