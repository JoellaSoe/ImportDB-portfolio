"""Keepa product-history import and search."""

import logging
import os

from flask import jsonify, render_template, request
from flask_login import login_required
import requests

from db import execute_query, fetch_all, get_db
from product_queries import estimate_3month_sales_from_rank


def import_keepa_csv(code, domain):
    ACCESS_KEY = os.getenv("KEEPA_API_KEY")

    def fail(message):
        return False, code, None, None, message

    base_url = f"https://api.keepa.com/product?key={ACCESS_KEY}&domain={domain}"
    code = code.strip()
    logging.info(f"Code: {code}, Domain: {domain}")

    if code.upper().startswith("B0") and len(code) == 10:
        url = f"{base_url}&asin={code}&history=1&buybox=1"
    else:
        if not code.isdigit():
            return fail("Input is not ASIN or EAN.")
        url = f"{base_url}&code={code}&history=1&buybox=1"

    resp = requests.get(url)
    data = resp.json()

    if "products" not in data or not data["products"]:
        return fail("Product not found.")

    product = data["products"][0]

    asin = product.get("asin")
    if not asin:
        return fail("Could not determine ASIN from Keepa response.")

    title = product.get("title")
    raw_images = product.get("images", [])

    images = [
        f"https://m.media-amazon.com/images/I/{img.get('l') or img.get('m')}"
        for img in raw_images
        if img.get("l") or img.get("m")
    ]

    logging.info(f"Title: {title}, Images: {images}")

    csv_datasets = product.get("csv", [])

    execute_query(
        "DELETE FROM keepa_csv_points WHERE asin = %s AND domain = %s",
        (asin, domain)
    )

    conn = get_db()
    cursor = conn.cursor()
    batch = []

    for dataset_index, dataset in enumerate(csv_datasets):
        if not dataset:
            continue

        it = iter(dataset)
        for ts, value in zip(it, it):
            batch.append((asin, domain, dataset_index, ts, value))

            if len(batch) >= 2000:
                cursor.executemany("""
                    INSERT INTO keepa_csv_points
                    (asin, domain, dataset_index, ts, value)
                    VALUES (%s, %s, %s, %s, %s)
                """, batch)
                conn.commit()
                batch = []

    if batch:
        cursor.executemany("""
            INSERT INTO keepa_csv_points
            (asin, domain, dataset_index, ts, value)
            VALUES (%s, %s, %s, %s, %s)
        """, batch)
        conn.commit()

    cursor.close()

    return True, asin, title, images, None


def dictify(rows):
    return [{"ts": r[0], "value": r[1]} for r in rows]


@login_required
def refresh_keepa_route(asin):
    logging.info(f"Refreshing page for: {asin}")
    keepa_domain = int(request.args.get("keepa_domain", 3))

    ok = import_keepa_csv(asin, keepa_domain)

    if not ok:
        return jsonify({"success": False, "error": asin}), 500

    return jsonify({"success": True})


@login_required
def keepa_search():
    asin = request.args.get("asin")
    result_msg = None
    title = None
    images = None

    keepa_domain = (
        request.args.get("keepa_domain")
        or request.form.get("keepa_domain")
        or 3
    )
    keepa_domain = int(keepa_domain)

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

    graph = {
        "amazon": [],
        "new": [],
        "used": [],
        "rank": [],
        "buybox": [],
    }

    if request.method == "POST":
        search_term = request.form.get("asin") or asin

        if search_term:
            asin = search_term  # keep search bar filled with original input

            ok, resolved, title, images, error_msg = import_keepa_csv(search_term, keepa_domain)

            logging.info(
                "import_keepa_csv returned: ok=%s resolved=%s title=%s images=%s",
                ok, resolved, title, images
            )

            if ok:
                asin = resolved
                result_msg = f"Imported successfully for {resolved}"

                graph["amazon"] = fetch_all("""
                    SELECT ts, value
                    FROM keepa_csv_points
                    WHERE asin = %s AND domain = %s AND dataset_index = 0 AND value > 0
                    ORDER BY ts
                """, (asin, keepa_domain))

                graph["new"] = fetch_all("""
                    SELECT ts, value
                    FROM keepa_csv_points
                    WHERE asin = %s AND domain = %s AND dataset_index = 1 AND value > 0
                    ORDER BY ts
                """, (asin, keepa_domain))

                graph["used"] = fetch_all("""
                    SELECT ts, value
                    FROM keepa_csv_points
                    WHERE asin = %s AND domain = %s AND dataset_index = 2 AND value > 0
                    ORDER BY ts
                """, (asin, keepa_domain))

                graph["rank"] = fetch_all("""
                    SELECT ts, value
                    FROM keepa_csv_points
                    WHERE asin = %s AND domain = %s AND dataset_index = 3 AND value > 0
                    ORDER BY ts
                """, (asin, keepa_domain))

                graph["buybox"] = fetch_all("""
                    SELECT ts, value
                    FROM keepa_csv_points
                    WHERE asin = %s AND domain = %s AND dataset_index = 18 AND value > 0
                    ORDER BY ts
                """, (asin, keepa_domain))

            else:
                result_msg = resolved
                title = None
                images = None

    buybox_values = [p["value"] for p in graph["buybox"]]
    cleaned = [v for v in buybox_values if 1 <= v <= 500000]

    if cleaned:
        last_buybox = cleaned[-1] / 100
        avg_buybox = (sum(cleaned) / len(cleaned)) / 100
    else:
        last_buybox = None
        avg_buybox = None

    monthly_sold = None
    if graph["rank"]:
        monthly_sold = estimate_3month_sales_from_rank(asin, keepa_domain)

    logging.info("Monthly sold: " + str(monthly_sold))

    return render_template(
        "keepa_search.html",
        asin=asin,
        result_msg=result_msg,
        graph=graph,
        title=title,
        images=images,
        keepa_domain=keepa_domain,
        last_buybox=last_buybox,
        avg_buybox=avg_buybox,
        currency=currency,
        monthly_sold=monthly_sold,
    )
