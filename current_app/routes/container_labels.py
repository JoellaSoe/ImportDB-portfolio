"""Container label and packing-slip PDF endpoints."""

from io import BytesIO
import logging
import platform
import re

from flask import Response, abort, jsonify, make_response, render_template_string, request
from flask_login import login_required
import pdfkit
from PyPDF2 import PdfReader, PdfWriter

from container_data import _safe_int, get_container_upload_lines_with_mixes
from db import fetch_one, get_db
from fulfillment_labels import generate_product_labels_pdf


FOUR_LABELS_MULTIPAGE_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>4-Labels PDF</title>
<style>
  @page { size: A4 portrait; margin: 0; }
  html, body { margin: 0; padding: 0; font-family: Arial, Helvetica, sans-serif; color: #000; }

  .page{
    width: 210mm;
    height: 297mm;
    display: table;
    table-layout: fixed;
    border-collapse: collapse;
    page-break-after: always;
  }
  .row{ display: table-row; height: 148.5mm; }
  .cell{
    display: table-cell;
    width: 105mm;
    height: 148.5mm;
    vertical-align: top;
    padding: 0;
  }
  .cell-clip{
    width: 105mm;
    height: 148.5mm;
    box-sizing: border-box;
    padding: 10mm;
    overflow: hidden;
  }

  /* ===== Label 3-section layout (wkhtmltopdf-safe) ===== */
  .label{
    height: 100%;
    width: 100%;
    display: table;
    table-layout: fixed;
  }

  .top{ display: table-row; }
  .top-left, .top-right{
    display: table-cell;
    vertical-align: top;
  }
  .top-left{ width: 28mm; }
  .top-right{ padding-left: 4mm; }

  .bottom{ display: table-row; }
  .bottom-cell{
    display: table-cell;
    vertical-align: top;
    padding-top: 2mm;
    text-align: center;
  }

  /* Typography */
  .big-letter{
    font-weight: 900;
    font-size: 72pt;
    line-height: .85;
    text-align: left;
    margin-top: 2mm;
  }

  .container-hero{
    font-weight: 900;
    font-size: 34pt;
    line-height: .92;
    margin: 1mm 0 1.5mm 0;
    overflow-wrap: anywhere;
    word-break: break-word;
  }

  .usa{
    font-weight: 800;
    font-size: 12pt;
    letter-spacing: 1pt;
    line-height: 1;
    margin: 2mm 0 .8mm 0;
  }

  .meta{
    font-size: 12.5pt;
    font-weight: 600;
    line-height: 1.25;
    margin: 0;
  }
  .meta + .meta{ margin-top: 1mm; }

  .title{
    font-weight: 900;
    font-size: 16.5pt;
    line-height: 1.15;
    margin: 0 0 4mm 0;
  }

  .line{
    font-size: 13pt;
    font-weight: 500;
    line-height: 1.25;
    margin: 0;
  }

  .line + .line{ margin-top: 1.8mm; }
  .gap-after{ margin-bottom: 3.8mm; }
  .code-list{
    font-size: 11pt;
    text-align: left;
    margin: 2mm auto 0 auto;
    max-width: 78mm;
  }
  .code-list-title{
    font-weight: 900;
    margin-bottom: 1mm;
  }
  .code-list div{
    margin-top: .8mm;
  }
  .mix-items{
    width: 100%;
    border-collapse: collapse;
    table-layout: fixed;
    margin-top: 5mm;
    font-size: 13pt;
    line-height: 1.45;
  }
  .mix-items th{
    text-align: left;
    font-weight: 900;
    padding: 0 3mm 1.2mm 0;
  }
  .mix-items td{
    text-align: left;
    padding: .8mm 3mm .8mm 0;
    vertical-align: top;
  }
  .mix-items .asin-col{ width: 31mm; }
  .mix-items .fnsku-col{ width: 31mm; }
  .mix-items .qty{
    text-align: right;
    width: 12mm;
  }

  /* IMPORTANT: don’t destroy normal words */
  .title, .line, .meta, .usa{
    overflow-wrap: normal;
    word-break: normal;
    hyphens: none;
  }

  /* Allow wrapping only for long unbroken IDs */
  .code{
    overflow-wrap: anywhere;
    word-break: break-word;
  }
</style>


</head>
<body>
{% for page in pages %}
  <div class="page">

    <div class="row">
      {% for lab in page[0:2] %}
        <div class="cell">
          <div class="cell-clip">

            <table class="label">
                <tr class="top">
                    <td class="top-left">
                    <div class="big-letter">{{ lab.pallet_letter or '-' }}</div>
                    </td>

                    <td class="top-right">
                    <div class="usa">USA container</div>
                    {% if lab.container_number %}<div class="container-hero">{{ lab.container_number }}</div>{% endif %}

                    {% set pairs=[] %}
                    {% if lab.boxes %}{% set _ = pairs.append('Boxes: ' ~ lab.boxes) %}{% endif %}
                    {% if lab.pallets %}{% set _ = pairs.append('Pallets: ' ~ lab.pallets) %}{% endif %}
                    {% if pairs %}<div class="meta">{{ pairs|join('  |  ') }}</div>{% endif %}
                    </td>
                </tr>

                <tr class="bottom">
                    <td class="bottom-cell" colspan="2">
                    <div class="title">{{ lab.title }}</div>

                    {% if lab.msku %}<div class="line code">SKU: {{ lab.msku }}</div>{% endif %}
                    {% if lab.child_items %}
                      <table class="mix-items">
                        <thead>
                          <tr><th class="asin-col">ASIN</th><th class="fnsku-col">FNSKU</th><th class="qty">Qty</th></tr>
                        </thead>
                        <tbody>
                          {% for item in lab.child_items %}
                            <tr>
                              <td class="code">{{ item.asin }}</td>
                              <td class="code">{{ item.fnsku }}</td>
                              <td class="qty">{{ item.qty }}</td>
                            </tr>
                          {% endfor %}
                        </tbody>
                      </table>
                    {% else %}
                      {% if lab.amount %}<div class="line gap-after">{{ lab.amount }}</div>{% endif %}
                      <div class="line code">ASIN: {{ lab.asin }}</div>
                      {% if lab.fnsku %}<div class="line code">FNSKU: {{ lab.fnsku }}</div>{% endif %}
                    {% endif %}
                    {% if lab.barcode_value %}<div class="line code">Barcode: {{ lab.barcode_value }}</div>{% endif %}
                    </td>
                </tr>
            </table>


          </div>
        </div>
      {% endfor %}
    </div>

    <div class="row">
      {% for lab in page[2:4] %}
        <div class="cell">
          <div class="cell-clip">

            <table class="label">
                <tr class="top">
                    <td class="top-left">
                    <div class="big-letter">{{ lab.pallet_letter or '-' }}</div>
                    </td>

                    <td class="top-right">
                    <div class="usa">USA container</div>
                    {% if lab.container_number %}<div class="container-hero">{{ lab.container_number }}</div>{% endif %}

                    {% set pairs=[] %}
                    {% if lab.boxes %}{% set _ = pairs.append('Boxes: ' ~ lab.boxes) %}{% endif %}
                    {% if lab.pallets %}{% set _ = pairs.append('Pallets: ' ~ lab.pallets) %}{% endif %}
                    {% if pairs %}<div class="meta">{{ pairs|join('  |  ') }}</div>{% endif %}
                    </td>
                </tr>

                <tr class="bottom">
                    <td class="bottom-cell" colspan="2">
                    <div class="title">{{ lab.title }}</div>

                    {% if lab.msku %}<div class="line code">SKU: {{ lab.msku }}</div>{% endif %}
                    {% if lab.child_items %}
                      <table class="mix-items">
                        <thead>
                          <tr><th class="asin-col">ASIN</th><th class="fnsku-col">FNSKU</th><th class="qty">Qty</th></tr>
                        </thead>
                        <tbody>
                          {% for item in lab.child_items %}
                            <tr>
                              <td class="code">{{ item.asin }}</td>
                              <td class="code">{{ item.fnsku }}</td>
                              <td class="qty">{{ item.qty }}</td>
                            </tr>
                          {% endfor %}
                        </tbody>
                      </table>
                    {% else %}
                      {% if lab.amount %}<div class="line gap-after">{{ lab.amount }}</div>{% endif %}
                      <div class="line code">ASIN: {{ lab.asin }}</div>
                      {% if lab.fnsku %}<div class="line code">FNSKU: {{ lab.fnsku }}</div>{% endif %}
                    {% endif %}
                    {% if lab.barcode_value %}<div class="line code">Barcode: {{ lab.barcode_value }}</div>{% endif %}
                    </td>
                </tr>
            </table>


          </div>
        </div>
      {% endfor %}
    </div>

  </div>
{% endfor %}
</body>

</html>
"""


def allocations_from_pallet_summary(pallet_summary: str):
    s = (pallet_summary or '').strip().upper()
    if not s:
        return []

    # find patterns like: Q(3) or Q:3 or Q=3
    matches = re.findall(r'([A-Z]{1,3})\s*(?:\(\s*(\d+)\s*\)|[:=]\s*(\d+))', s)
    out = []
    for letter, a, b in matches:
        qty = a or b
        try:
            qty_i = int(qty)
        except ValueError:
            continue
        if qty_i > 0:
            out.append({'letter': letter, 'boxes': qty_i})

    return out


@login_required
def container_line_four_labels_pdf():
    data = request.get_json(silent=True) or {}

    def clean_list(value):
        if isinstance(value, list):
            raw_items = value
        else:
            raw_items = str(value or '').replace(";", ",").split(",")
        out = []
        seen = set()
        for item in raw_items:
            cleaned = str(item or '').strip()
            if not cleaned or cleaned in seen:
                continue
            seen.add(cleaned)
            out.append(cleaned)
        return out

    asin = str(data.get('asin') or '').strip()
    fnsku = str(data.get('fnsku') or '').strip()
    msku = str(data.get('msku') or '').strip()
    amount = str(data.get('amount') or '').strip()
    container_number = str(data.get('container_number') or '').strip()
    title_override = str(data.get('title') or data.get('title_override') or '').strip()
    child_asins = clean_list(data.get('child_asins'))
    child_fnskus = clean_list(data.get('child_fnskus'))
    raw_child_items = data.get("child_items")
    if isinstance(raw_child_items, list):
        child_items = [
            {
                "asin": str(item.get("asin") or "").strip(),
                "fnsku": str(item.get("fnsku") or "").strip(),
                "qty": str(item.get("qty") or "").strip(),
            }
            for item in raw_child_items
            if isinstance(item, dict)
        ]
        child_items = [item for item in child_items if item["asin"] or item["fnsku"] or item["qty"]]
    else:
        child_qtys = [str(item or "").strip() for item in str(data.get("child_qtys") or "").replace(";", ",").split(",")]
        child_qtys = [item for item in child_qtys if item]
        child_items = [
            {
                "asin": child_asins[i] if i < len(child_asins) else "",
                "fnsku": child_fnskus[i] if i < len(child_fnskus) else "",
                "qty": child_qtys[i] if i < len(child_qtys) else "",
            }
            for i in range(max(len(child_asins), len(child_fnskus), len(child_qtys)))
        ]

    pallet_summary = str(data.get('pallet_summary') or '').strip()

    if not asin and not title_override:
        abort(400, "asin or title is required")
    if not pallet_summary:
        abort(400, "pallet_summary is required")

    alloc = allocations_from_pallet_summary(pallet_summary)
    if not alloc:
        abort(400, f"Could not read pallet_summary: {pallet_summary}")

    prow = fetch_one("SELECT ProductTitle, AmountCarton, Barcode FROM ProductInfo WHERE ASIN=%s OR ASIN_US=%s", (asin, asin)) if asin else None
    title = title_override or (prow['ProductTitle'] if prow and prow.get('ProductTitle') else asin)
    if not amount and prow and prow.get('AmountCarton') is not None:
        amount = str(prow['AmountCarton']).strip()
    display_amount = f"{amount} X + BC" if amount else ""
    barcode_value = prow['Barcode'] if prow and prow.get('Barcode') else ""

    # pages: list of pages; each page has 4 labels
    pages = []
    for a in alloc:
        letter = a['letter']
        boxes = a['boxes']
        for _ in range(boxes):
            base = {
                'title': title,
                'amount': display_amount,
                'asin': asin,
                'fnsku': fnsku,
                'msku': msku,
                'child_asins': child_asins,
                'child_fnskus': child_fnskus,
                'child_items': child_items,
                'barcode_value': barcode_value,
                'pallet_letter': letter,
                'container_number': container_number,
                'boxes': boxes,

                'pallets': a.get('pallets'),
            }
            pages.append([dict(base) for _ in range(4)])

    html = render_template_string(FOUR_LABELS_MULTIPAGE_HTML, pages=pages)

    if platform.system() == 'Windows':
        wkpath = r"C:\Program Files\wkhtmltopdf\bin\wkhtmltopdf.exe"
    else:
        wkpath = '/usr/local/bin/wkhtmltopdf'
    config = pdfkit.configuration(wkhtmltopdf=wkpath)

    options = {
        'orientation': 'Portrait',
        'margin-top':'0mm','margin-bottom':'0mm','margin-left':'0mm','margin-right':'0mm',
        'load-error-handling': 'ignore',
        'load-media-error-handling': 'ignore',

        'disable-smart-shrinking': '',

        'zoom': '1',
    }
    pdf = pdfkit.from_string(html, False, configuration=config, options=options)
    return Response(pdf, mimetype='application/pdf',
                    headers={'Content-Disposition': 'inline; filename="four_labels.pdf"'})


@login_required
def container_import_mixed_box_print_labels(upload_id: int, mixed_box_id: int):
    rows = get_container_upload_lines_with_mixes(upload_id)
    parent = next((r for r in rows if r.get("row_type") == "mix_parent" and int(r.get("mixed_box_id") or 0) == int(mixed_box_id)), None)
    children = [r for r in rows if r.get("row_type") == "mix_child" and int(r.get("parent_mixed_box_id") or 0) == int(mixed_box_id)]
    if not parent:
        return jsonify({"ok": False, "error": "Gemengde doos niet gevonden"}), 404
    if not children:
        return jsonify({"ok": False, "error": "De Mix heeft geen onderliggende producten"}), 400

    cartons = _safe_int(parent.get("cartons")) or 0
    if cartons < 1:
        return jsonify({"ok": False, "error": "Het aantal gemengde dozen moet minimaal 1 zijn"}), 400

    writer = PdfWriter()
    for child in children:
        fnsku = (child.get("FNSKU") or "").strip()
        if not fnsku:
            return jsonify({"ok": False, "error": f"No FNSKU for child line {child.get('line_id')}"}), 400
        amount = (_safe_int(child.get("items")) or 0) * cartons
        if amount < 1:
            continue
        pdf_bytes = generate_product_labels_pdf(
            fnsku,
            amount,
            child.get("ProductTitle") or child.get("name") or "",
        )
        if not pdf_bytes:
            return jsonify({"ok": False, "error": f"Label print failed for {fnsku}"}), 400
        reader = PdfReader(BytesIO(pdf_bytes))
        for page in reader.pages:
            writer.add_page(page)

    output = BytesIO()
    writer.write(output)
    output.seek(0)
    response = make_response(output.getvalue())
    response.headers["Content-Type"] = "application/pdf"
    response.headers["Content-Disposition"] = f'inline; filename="mixed_labels_{upload_id}_{mixed_box_id}.pdf"'
    return response


@login_required
def container_import_print_labels_only(upload_id: int, line_id: int):
    data = request.get_json(silent=True) or {}

    try:
        amount = int(data.get("amount") or 0)
    except Exception:
        amount = 0

    try:
        cartons = int(data.get("cartons") or 0)
    except Exception:
        cartons = 0

    try:
        in_carton = int(data.get("in_carton") or 0)
    except Exception:
        in_carton = 0

    split_per_carton = bool(data.get("split_per_carton"))

    if amount < 1:
        return jsonify({"ok": False, "error": "Ongeldig aantal"}), 400

    conn = get_db()
    if conn is None:
        return jsonify({"ok": False, "error": "Database niet beschikbaar"}), 500

    cur = None
    try:
        cur = conn.cursor(dictionary=True)

        cur.execute("""
            SELECT
                l.line_id,
                l.upload_id,
                l.idProductInfo,
                l.ASIN,
                l.FNSKU,
                l.mixed_box_id,
                COALESCE(l.printed, 0) AS printed,
                COALESCE(NULLIF(TRIM(p.ProductTitle), ''), NULLIF(TRIM(l.name), ''), '') AS ProductTitle,
                COALESCE(NULLIF(TRIM(l.cartons), ''), '0') AS db_cartons,
                COALESCE(l.in_carton, 0) AS db_in_carton,
                COALESCE(p.usa_carton, 0) AS product_in_carton
            FROM container_upload_lines l
            LEFT JOIN ProductInfo p ON p.idProductInfo = l.idProductInfo
            WHERE l.line_id=%s AND l.upload_id=%s
        """, (line_id, upload_id))
        line = cur.fetchone()

        if not line:
            return jsonify({"ok": False, "error": "Regel niet gevonden in deze container"}), 404

        if line.get("mixed_box_id"):
            return jsonify({"ok": False, "error": "Labels voor onderdelen worden via de Mix geprint"}), 409

        if cartons < 1:
            try:
                cartons = int(float(line.get("db_cartons") or 0))
            except Exception:
                cartons = 0

        if in_carton < 1:
            try:
                in_carton = int(line.get("db_in_carton") or 0)
            except Exception:
                in_carton = 0

        if in_carton < 1:
            try:
                in_carton = int(line.get("product_in_carton") or 0)
            except Exception:
                in_carton = 0

        fnsku = (line.get("FNSKU") or "").strip()
        if not fnsku:
            return jsonify({"ok": False, "error": "Geen FNSKU gevonden voor deze regel"}), 400

        title = (line.get("ProductTitle") or "").strip()

        SHEET_SIZE = 44

        def split_qty(qty: int) -> list[int]:
            runs = []
            remaining = int(qty)
            while remaining > 0:
                piece = min(SHEET_SIZE, remaining)
                runs.append(piece)
                remaining -= piece
            return runs

        print_runs = []

        if split_per_carton:
            if cartons < 1:
                return jsonify({"ok": False, "error": "Ongeldig aantal dozen voor labels per doos"}), 400
            if in_carton < 1:
                return jsonify({"ok": False, "error": "Ongeldig aantal stuks per doos"}), 400

            expected_total = cartons * in_carton
            if expected_total != amount:
                return jsonify({
                    "ok": False,
                    "error": f"Split-per-carton mismatch: cartons × in_carton = {expected_total}, amount = {amount}"
                }), 400

            for _ in range(cartons):
                print_runs.extend(split_qty(in_carton))
        else:
            print_runs = split_qty(amount)

        writer = PdfWriter()

        for run_qty in print_runs:
            pdf_bytes = generate_product_labels_pdf(fnsku, run_qty, title)
            if not pdf_bytes:
                return jsonify({
                    "ok": False,
                    "error": f"Empty PDF returned for amount {run_qty}"
                }), 400

            reader = PdfReader(BytesIO(pdf_bytes))
            for page in reader.pages:
                writer.add_page(page)

        output = BytesIO()
        writer.write(output)
        output.seek(0)

        response = make_response(output.getvalue())
        response.headers["Content-Type"] = "application/pdf"
        response.headers["Content-Disposition"] = (
            f'inline; filename="labels_upload_{upload_id}_line_{line_id}.pdf"'
        )
        return response

    except Exception as e:
        logging.exception("Failed print-labels-only upload_id=%s line_id=%s", upload_id, line_id)
        return jsonify({"ok": False, "error": str(e)}), 400

    finally:
        try:
            if cur:
                cur.close()
            conn.close()
        except Exception:
            pass
