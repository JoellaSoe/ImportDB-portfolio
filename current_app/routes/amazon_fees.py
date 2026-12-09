"""Amazon fee estimates and fee audit screens."""

from flask import current_app, jsonify, render_template, request
from flask_login import login_required
from requests.exceptions import HTTPError

from amazon_marketplaces import MARKETPLACES
from db import close_db, fetch_all, fetch_one, get_db
import fee_rate_calculator


def extract_fba_final_fee(amazon_resp: dict) -> tuple[float | None, str | None]:
    """
    Returns (amount, currency) from FeeType == 'FBAFees' -> FinalFee.
    """
    try:
        result = amazon_resp.get("payload", {}).get("FeesEstimateResult", {})
        if result.get("Status") != "Success":
            return None, None

        fee_list = result.get("FeesEstimate", {}).get("FeeDetailList", []) or []
        for fee in fee_list:
            if fee.get("FeeType") == "FBAFees":
                final_fee = fee.get("FinalFee") or {}
                amt = final_fee.get("Amount")
                cur = final_fee.get("CurrencyCode")
                if amt is None:
                    return None, cur
                return float(amt), cur
        return None, None
    except Exception:
        return None, None


@login_required
def fees_estimate_for_asin_from_db(asin, marketplace_id):
    """
    Browser-callable endpoint:
      /fees-estimate/B0TEST0013/A1RKKUPIHCS9HS

    Pulls latest offer price from DB for THIS seller + marketplace,
    then calls SP-API Fees: getMyFeesEstimateForASIN.
    """

    # If you have seller_id stored elsewhere, keep it there.
    # Using the seller you gave earlier:
    seller_id = "seller-id-placeholder"

    # Grab latest offer for this ASIN+marketplace+seller
    query = """
    SELECT
      o.offer_id,
      o.sku_id,
      s.asin,
      o.marketplace_id,
      o.currency_code,
      o.fulfillment_channel,
      o.offer_condition,
      o.listing_price,
      o.shipping_price,
      o.landed_price,
      o.is_buy_box,
      o.is_prime,
      o.last_updated
    FROM offers o
    JOIN skus s
      ON s.sku_id = o.sku_id
     AND s.marketplace_id = o.marketplace_id
    WHERE s.asin = %s
      AND o.marketplace_id = %s
      AND o.seller_id = %s
    ORDER BY o.last_updated DESC
    LIMIT 1;
    """
    rows = fetch_all(query, (asin, marketplace_id, seller_id))
    if not rows:
        return jsonify({
            "error": "No offer found in DB for this ASIN/marketplace/seller",
            "asin": asin,
            "marketplace_id": marketplace_id,
            "seller_id": seller_id,
        }), 404

    offer = rows[0]

    # Prices/currency
    currency = (offer.get("currency_code") or "EUR").upper()

    # MySQL decimals may come back as Decimal, str, or float depending on driver.
    # Normalize safely:
    def to_float(v, default=0.0):
        if v is None:
            return float(default)
        try:
            return float(v)
        except Exception:
            return float(default)

    listing_price = to_float(offer.get("listing_price"))
    shipping_price = to_float(offer.get("shipping_price"), 0.0)

    endpoint = f"products/fees/v0/items/{asin}/feesEstimate"

    payload = {
        "FeesEstimateRequest": {
            "MarketplaceId": marketplace_id,
            "IdType": "ASIN",
            "IdValue": asin,
            "IsAmazonFulfilled": True,
            "Identifier": f"db:{offer.get('offer_id')}:{asin}:{marketplace_id}",
            "PriceToEstimateFees": {
                "ListingPrice": {"CurrencyCode": currency, "Amount": listing_price},
                "Shipping": {"CurrencyCode": currency, "Amount": shipping_price},
            },
        }
    }

    try:
        resp = current_app.amazon_api.post(endpoint, json_data=payload)

        return jsonify({
            "request": {
                "asin": asin,
                "marketplace_id": marketplace_id,
                "seller_id": seller_id,
                "listing_price": listing_price,
                "shipping_price": shipping_price,
                "currency": currency,
                "identifier": payload["FeesEstimateRequest"]["Identifier"],
            },
            "db_offer": offer,
            "amazon_response": resp,
        })
    except Exception as e:
        return jsonify({
            "error": "Failed to fetch fees estimate from Amazon",
            "details": str(e),
            "request": {
                "asin": asin,
                "marketplace_id": marketplace_id,
                "seller_id": seller_id,
                "listing_price": listing_price,
                "shipping_price": shipping_price,
                "currency": currency,
            },
        }), 500


@login_required
def fee_audit():
    return render_template("fee_audit.html")


@login_required
def api_fee_audit():
    import time
    t0 = time.perf_counter()
    # Validate + clamp query params
    try:
        limit = int(request.args.get("limit", 0))
    except (TypeError, ValueError):
        limit = 200
    try:
        offset = int(request.args.get("offset", 0))
    except (TypeError, ValueError):
        offset = 0

    if limit < 0:
        limit = 200
    if limit > 0 and limit > 1000:
        limit = 1000
    if offset < 0:
        offset = 0

    sql_base = """
        SELECT
            p.inventory_item_id,
            inv.Importtoys AS importtoys,
            p.ASIN AS asin,
            p.ProductTitle AS product_title,
            p.Image AS image,

            c.item_name,
            c.marketplace_id,

            c.item_length,
            c.length_unit,
            c.item_width,
            c.width_unit,
            c.item_height,
            c.height_unit,
            c.item_weight,
            c.weight_unit,

            p.Length AS our_length,
            p.Width  AS our_width,
            p.Height AS our_height,
            p.Weight AS our_weight,

            s.sku_id AS sku_id,

            -- Stored Amazon fee estimate (DB)
            f.fba_fees AS amazon_fba_fees,
            f.referral_fee AS amazon_referral_fee,
            f.currency_code AS amazon_fee_currency,
            f.listing_price AS amazon_fee_listing_price,
            f.updated_at AS amazon_fee_updated_at

        FROM active_products p
        JOIN Inventory inv
            ON inv.inventory_item_id = p.inventory_item_id
        JOIN catalog c
            ON p.ASIN = c.asin

        -- map ASIN + marketplace => sku_id
        JOIN skus s
            ON s.asin = p.ASIN
        AND s.marketplace_id = c.marketplace_id

        -- stored fee estimates (may be missing)
        LEFT JOIN fees_estimates f
            ON f.sku_id = s.sku_id
        AND f.marketplace_id = s.marketplace_id

        WHERE p.ASIN IS NOT NULL
        AND p.ASIN <> ''

        AND p.Length IS NOT NULL
        AND p.Width  IS NOT NULL
        AND p.Height IS NOT NULL
        AND p.Weight IS NOT NULL

        AND c.item_length IS NOT NULL
        AND c.item_width  IS NOT NULL
        AND c.item_height IS NOT NULL
        AND c.item_weight IS NOT NULL
        AND c.length_unit IS NOT NULL
        AND c.width_unit  IS NOT NULL
        AND c.height_unit IS NOT NULL
        AND c.weight_unit IS NOT NULL

        AND inv.Importtoys IS NOT NULL
        AND inv.Importtoys != 0

        -- only rows where we actually have a fee in DB
        AND f.sku_id IS NOT NULL
    """
    if limit == 0:
        sql = sql_base
        params = ()
    else:
        sql = sql_base + "\nLIMIT %s OFFSET %s"
        params = (limit, offset)

    conn = None
    cur = None
    try:
        conn = get_db()
        if conn is None:
            return jsonify({"error": "Database connection not available"}), 500

        cur = conn.cursor(dictionary=True)
        cur.execute(sql, params)
        raw_rows = cur.fetchall()
        total_input_rows = len(raw_rows)

        result = fee_rate_calculator.audit_fee_differences(raw_rows, MARKETPLACES)
        rows_out = result.get("rows") or []

        sort_key = (request.args.get("sort") or "importtoys").strip().lower()
        sort_dir = (request.args.get("dir") or "desc").strip().lower()
        reverse_primary = (sort_dir != "asc")

        def _as_float(v, default=0.0) -> float:
            try:
                if v is None:
                    return float(default)
                return float(v)
            except Exception:
                return float(default)

        def _as_int(v, default=0) -> int:
            try:
                if v is None:
                    return int(default)
                return int(float(v))
            except Exception:
                return int(default)

        def _asin(v) -> str:
            return ("" if v is None else str(v)).strip()

        if sort_key == "delta":
            # Primary: delta_fee (dir)
            # Secondary: inventory_importtoys DESC (always)
            rows_out.sort(
                key=lambda r: (_as_float(r.get("delta_fee")), _as_int(r.get("inventory_importtoys"))),
                reverse=reverse_primary,
            )
            # Ensure secondary is Importtoys DESC regardless of dir by stable re-sort within equal delta
            # (stable sort: second pass first)
            rows_out.sort(
                key=lambda r: _as_int(r.get("inventory_importtoys")),
                reverse=True,
            )
            rows_out.sort(
                key=lambda r: _as_float(r.get("delta_fee")),
                reverse=reverse_primary,
            )
        else:
            # sort=importtoys (default)
            # Primary: inventory_importtoys (dir)
            # Secondary: asin ASC (stable)
            rows_out.sort(key=lambda r: _asin(r.get("asin")))
            rows_out.sort(
                key=lambda r: _as_int(r.get("inventory_importtoys")),
                reverse=reverse_primary,
            )

        result["rows"] = rows_out

        duration_ms = int((time.perf_counter() - t0) * 1000)

        result.setdefault("meta", {})
        result["meta"]["total_input_rows"] = total_input_rows
        result["meta"]["total_kept_rows"] = len(result.get("rows") or [])
        result["meta"]["duration_ms"] = duration_ms
        return jsonify(result)

    finally:
        try:
            if cur is not None:
                cur.close()
        finally:
            try:
                if conn is not None:
                    close_db(conn)
            except Exception:
                pass


@login_required
def api_fees_estimates_batch():
    SELLER_ID = "seller-id-placeholder"
    MAX_ITEMS = 25  # keep small to avoid throttling

    data = request.get_json(silent=True) or {}
    items = data.get("items") or []
    if not isinstance(items, list):
        return jsonify({"ok": False, "error": "items must be a list"}), 400

    items = items[:MAX_ITEMS]

    def _to_float(v, default=0.0):
        try:
            if v is None:
                return float(default)
            return float(v)
        except Exception:
            try:
                if isinstance(v, str):
                    return float(v.strip().replace(",", "."))
            except Exception:
                pass
            return float(default)

    def _extract_fba_final_fee(amazon_resp: dict):
        try:
            result = amazon_resp.get("payload", {}).get("FeesEstimateResult", {})
            if result.get("Status") != "Success":
                return None, None, result.get("Error")
            fee_list = result.get("FeesEstimate", {}).get("FeeDetailList", []) or []
            for fee in fee_list:
                if fee.get("FeeType") == "FBAFees":
                    final_fee = fee.get("FinalFee") or {}
                    amt = final_fee.get("Amount")
                    cur = final_fee.get("CurrencyCode")
                    return (float(amt) if amt is not None else None), cur, None
            return None, None, {"message": "No FBAFees in FeeDetailList"}
        except Exception as e:
            return None, None, {"message": str(e)}

    out = {}
    errors = {}

    for it in items:
        asin = (it.get("asin") or "").strip()
        marketplace_id = str(it.get("marketplace_id") or "").strip()
        if not asin or not marketplace_id:
            continue

        key = f"{asin}:{marketplace_id}"

        offer_q = """
            SELECT
              o.offer_id,
              o.listing_price,
              o.shipping_price,
              o.currency_code
            FROM offers o
            JOIN skus s
              ON s.sku_id = o.sku_id
             AND s.marketplace_id = o.marketplace_id
            WHERE s.asin = %s
              AND o.marketplace_id = %s
              AND o.seller_id = %s
            ORDER BY o.is_buy_box DESC, o.last_updated DESC
            LIMIT 1;
        """
        offer = fetch_one(offer_q, (asin, marketplace_id, SELLER_ID))
        if not offer:
            errors[key] = {"error": "no_offer"}
            continue

        listing_price = _to_float(offer.get("listing_price"))
        shipping_price = _to_float(offer.get("shipping_price"), 0.0)
        currency = (offer.get("currency_code") or "EUR").upper()

        endpoint = f"products/fees/v0/items/{asin}/feesEstimate"
        payload = {
            "FeesEstimateRequest": {
                "MarketplaceId": marketplace_id,
                "IdType": "ASIN",
                "IdValue": asin,
                "IsAmazonFulfilled": True,
                "Identifier": f"fee_audit_batch:{asin}:{marketplace_id}:{offer.get('offer_id')}",
                "PriceToEstimateFees": {
                    "ListingPrice": {"CurrencyCode": currency, "Amount": listing_price},
                    "Shipping": {"CurrencyCode": currency, "Amount": shipping_price},
                },
            }
        }

        try:
            amazon_resp = current_app.amazon_api.post(endpoint, json_data=payload)
        except HTTPError as e:
            resp = getattr(e, "response", None)
            status = getattr(resp, "status_code", None)
            errors[key] = {"error": "http_error", "status_code": status}
            continue
        except Exception as e:
            errors[key] = {"error": "exception", "message": str(e)}
            continue

        amt, cur, err = _extract_fba_final_fee(amazon_resp)
        if amt is None:
            errors[key] = {"error": "no_fba_fee", "detail": err}
            continue

        out[key] = {
            "amazon_fee": amt,
            "currency": cur,
        }

    return jsonify({"ok": True, "fees": out, "errors": errors})
