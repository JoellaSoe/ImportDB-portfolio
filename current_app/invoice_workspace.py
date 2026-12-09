"""Invoice workspace queries, line validation, and line persistence."""

from collections import defaultdict


def load_invoice_workspace(invoices, fetch_all):
    if not invoices:
        return

    invoice_ids = tuple(inv["invoice_id"] for inv in invoices)
    placeholders = ", ".join(["%s"] * len(invoice_ids))
    lines = fetch_all(f"""
        SELECT it.invoice_id, it.invoice_item_id, it.idProductInfo,
               it.quantity_invoiced, p.ASIN, p.ProductTitle,
               COALESCE((
                   SELECT SUM(previous.quantity_invoiced)
                   FROM InvoiceItems previous
                   WHERE previous.idProductInfo = it.idProductInfo
               ), 0) AS total_quantity_invoiced
        FROM InvoiceItems it
        JOIN Invoices i ON i.invoice_id = it.invoice_id
        LEFT JOIN ProductInfo p ON p.idProductInfo = it.idProductInfo
        WHERE it.invoice_id IN ({placeholders})
        ORDER BY it.invoice_id, it.invoice_item_id
    """, invoice_ids)

    by_invoice = defaultdict(list)
    product_ids = tuple(dict.fromkeys(line["idProductInfo"] for line in lines))
    received_by_product = defaultdict(list)
    if product_ids:
        product_placeholders = ", ".join(["%s"] * len(product_ids))
        received_rows = fetch_all(f"""
            SELECT rp.received_product_id, rp.idProductInfo, rp.shipment_id,
                   rp.received_date, rp.quantity_received,
                   s.shipment_date, s.packing_slip_number, s.supplier_name
            FROM ReceivedProducts rp
            LEFT JOIN Shipments s ON s.shipment_id = rp.shipment_id
            WHERE rp.idProductInfo IN ({product_placeholders})
            ORDER BY rp.received_date DESC, rp.received_product_id DESC
        """, product_ids)
        for row in received_rows:
            received_by_product[row["idProductInfo"]].append(row)

    for line in lines:
        line["total_quantity_invoiced"] = int(line["total_quantity_invoiced"] or 0)
        line["receipts"] = received_by_product[line["idProductInfo"]]
        line["quantity_received"] = sum(int(row["quantity_received"] or 0) for row in line["receipts"])
        by_invoice[line["invoice_id"]].append(line)

    for invoice in invoices:
        invoice["lines"] = by_invoice[invoice["invoice_id"]]
        invoice["quantity_invoiced"] = sum(int(line["quantity_invoiced"] or 0) for line in invoice["lines"])


def parse_invoice_lines(form):
    """Reject malformed rows instead of silently shifting quantities between products."""
    products = form.getlist('line_product_id')
    quantities = form.getlist('line_quantity')
    if not products or len(products) != len(quantities):
        raise ValueError('Add a product and quantity for every invoice line.')
    try:
        products = [int(value) for value in products]
        quantities = [int(value) for value in quantities]
    except (TypeError, ValueError):
        raise ValueError('Product IDs and invoice quantities must be whole numbers.') from None
    if any(value <= 0 for value in products) or any(value < 0 for value in quantities):
        raise ValueError('Choose a valid product and a quantity of zero or more.')
    return products, quantities


def insert_invoice_lines(*, cur, invoice_id, product_ids, quantities):
    """Save invoice quantities; receipts are product history, not allocations."""
    for idx, product_id in enumerate(product_ids):
        if not product_id:
            continue
        quantity = quantities[idx] if idx < len(quantities) else 0
        if quantity < 0:
            raise ValueError('Invoice quantities cannot be negative.')
        cur.execute("""
            INSERT INTO InvoiceItems (invoice_id, idProductInfo, quantity_invoiced)
            VALUES (%s, %s, %s)
        """, (invoice_id, product_id, quantity))
