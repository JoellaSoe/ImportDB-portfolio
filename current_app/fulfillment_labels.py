"""Barcode generation and PDF rendering shared by shipment and container labels."""

import platform

from flask import render_template_string
from markupsafe import escape
import pdfkit


ROWS = 11


COLS = 4


LABELS_PER_PAGE = ROWS * COLS  # 44 labels per page


LABELS_GRID_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>FNSKU Labels</title>
  <style>
    body {
      margin: 0;
      padding: 0;
      font-family: sans-serif;
      font-size: 9px;
    }
    /* One table per page, with page break after each table */
    .page {
      page-break-after: always;
      width: 100%;
      margin: 0 auto;
    }
    table {
      border-collapse: collapse;
      margin: 0 auto;
    }
    tr {
      page-break-inside: avoid;
    }
    td {
      width: 50mm;       /* 60 mm wide cells */
      height: 25.5mm;    /* 31.2 mm tall cells */
      vertical-align: middle;
      text-align: center;
      border: none;      /* no border outline */
      overflow: hidden;
      padding: 0;        /* remove default cell padding */
    }
    .label-wrapper {
      width: 50mm;
      height: 25.5mm;
      box-sizing: border-box;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      overflow: hidden;
    }
    .barcode {
      width: 100%;
      max-width: 46mm;
      height: auto;
      max-height: 12mm;      /* adjust as needed */
      object-fit: contain;
    }
    .fnsku,
    .product-title,
    .condition {
      width: 52mm;       /* slightly narrower than 60 mm for side padding */
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      margin: 0 auto;
    }
    .fnsku {
      font-size: 10pt;
      margin-top: 0;
    }
    .product-title {
      margin-top: 1mm;
    }
    .condition {
      font-weight: bold;
      margin-top: 1mm;
    }
  </style>
</head>
<body>
{% for page_labels in all_pages %}
  <div class="page">
    <table>
      {% for row in range(ROWS) %}
        <tr>
          {% for col in range(COLS) %}
            {% set index = col * ROWS + row %}
            {% if index < page_labels|length %}
              {% set label = page_labels[index] %}
              <td>
                <div class="label-wrapper">
                  <img class="barcode"
                       src="data:image/png;base64,{{ label.barcode_image }}"
                       alt="Barcode" />
                  <div class="fnsku">{{ label.fnsku }}</div>
                  <div class="product-title">{{ label.product_title }}</div>
                  <div class="condition">{{ label.condition }}</div>
                </div>
              </td>
            {% else %}
              <td></td>
            {% endif %}
          {% endfor %}
        </tr>
      {% endfor %}
    </table>
  </div>
{% endfor %}
</body>
</html>
"""


def chunk_list(lst, n):
    """Split list into chunks of n items."""
    return [lst[i:i + n] for i in range(0, len(lst), n)]


def generate_barcode_base64(fnsku):
    import io, base64
    from barcode import get_barcode_class
    from barcode.writer import ImageWriter

    code128 = get_barcode_class('code128')
    rv = io.BytesIO()
    my_code = code128(fnsku, writer=ImageWriter())
    # Pass the writer options when writing the barcode image
    my_code.write(rv, options={'write_text': False})
    return base64.b64encode(rv.getvalue()).decode('utf-8')


def generate_product_labels_pdf(fnsku, amount, title=""):
    barcode_image = generate_barcode_base64(fnsku)
    product_title = escape((title or "").strip())[:40]
    all_labels = [
        {
            'barcode_image': barcode_image,
            'fnsku': fnsku,
            'product_title': product_title,
            'condition': "New",
        }
        for _ in range(amount)
    ]
    return render_product_labels_pdf(all_labels)


def render_product_labels_pdf(all_labels):
    pages = chunk_list(all_labels, LABELS_PER_PAGE)
    html = render_template_string(
        LABELS_GRID_TEMPLATE,
        all_pages=pages,
        ROWS=ROWS,
        COLS=COLS,
        LABELS_PER_PAGE=LABELS_PER_PAGE
    )

    options = {
        'page-size': 'A4',
        'margin-top': '9mm',
        'margin-right': '5mm',
        'margin-bottom': '5mm',
        'margin-left': '6mm',
        'dpi': '300',
        'image-dpi': '400',
        'image-quality': '100',
        'zoom': '1.0',
        'disable-smart-shrinking': ''
    }

    if platform.system() == "Windows":
        wkhtmltopdf_path = r"C:\Program Files\wkhtmltopdf\bin\wkhtmltopdf.exe"
    elif platform.system() == "Linux":
        wkhtmltopdf_path = "/usr/local/bin/wkhtmltopdf"
    else:
        wkhtmltopdf_path = "wkhtmltopdf"

    config_pdf = pdfkit.configuration(wkhtmltopdf=wkhtmltopdf_path)
    return pdfkit.from_string(html, False, configuration=config_pdf, options=options)
