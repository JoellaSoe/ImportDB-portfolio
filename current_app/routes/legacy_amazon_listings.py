"""Legacy marketplace, listing, and listing availability pages."""

import json
import logging

from flask import flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from requests.exceptions import HTTPError

from amazon_listing_data import (
    _amazon_bulk_delete_find_rows, _amazon_inventory_for_sku, _amazon_safe_int, _api_for_marketplace_id,
    _apply_listing_availability, _delete_listing_item, _internal_inventory_for_listing_search,
    _mark_local_listing_inactive, _sync_local_amazon_listing_rows, _token_decode, _token_encode,
)
from amazon_marketplaces import MARKETPLACES, REGION_BY_MARKETPLACE_ID, _mp_by_id
from amazon_web_client import amazon_api, amazon_api_na
from db import fetch_all


@login_required
def amazon_marketplace_participations():
    """
    Basic SP-API connectivity test:
    GET /sellers/v1/marketplaceParticipations
    """
    try:
        data = amazon_api.get("sellers/v1/marketplaceParticipations")
        return jsonify({"ok": True, "data": data}), 200

    except HTTPError as e:
        resp = getattr(e, "response", None)
        status = resp.status_code if resp is not None else 500
        body = None
        try:
            body = resp.json() if resp is not None else None
        except Exception:
            body = resp.text if resp is not None else None

        logging.exception("SP-API sellers marketplaceParticipations failed")
        return jsonify({
            "ok": False,
            "status_code": status,
            "error": str(e),
            "amazon_response": body,
        }), status

    except Exception as e:
        logging.exception("Unexpected error calling SP-API sellers marketplaceParticipations")
        return jsonify({"ok": False, "error": str(e)}), 500


@login_required
def amazon_listings_restrictions(asin: str):

    country = request.args.get("country")
    code = request.args.get("code")
    marketplace_id = request.args.get("marketplaceId")

    # Resolve marketplace
    marketplace = None

    if marketplace_id:
        marketplace = next((m for m in MARKETPLACES if m["id"] == marketplace_id), None)

    elif code:
        marketplace = next((m for m in MARKETPLACES if m["code"].upper() == code.upper()), None)

    elif country:
        marketplace = next((m for m in MARKETPLACES if m["country"].lower() == country.lower()), None)

    if not marketplace:
        return jsonify({
            "ok": False,
            "error": "Provide one of: marketplaceId, code, or country",
            "examples": [
                "/listing-restrictions/B0TEST0011?code=DE",
                "/listing-restrictions/B0TEST0011?country=Germany",
                "/listing-restrictions/B0TEST0011?marketplaceId=A1PA6795UKMFR9"
            ]
        }), 400

    marketplace_id = marketplace["id"]
    region = marketplace["region"]

    if region == 'NA':
        seller_id = amazon_api_na.seller_id
        api = amazon_api_na
    elif region == 'EU':
        seller_id = amazon_api.seller_id
        api = amazon_api
    else:
        return jsonify({"ok": False, "error": f"Unsupported region: {region}"}), 400

    params = {
        "asin": asin,
        "sellerId": seller_id,
        "marketplaceIds": marketplace_id,
        "conditionType": request.args.get("conditionType", "new_new"),
    }

    reason_locale = request.args.get("reasonLocale")
    if reason_locale:
        params["reasonLocale"] = reason_locale

    try:
        data = api.get("listings/2021-08-01/restrictions", params=params)

        return jsonify({
            "ok": True,
            "asin": asin,
            "marketplace": marketplace,
            "data": data
        }), 200

    except HTTPError as e:
        resp = getattr(e, "response", None)
        status = resp.status_code if resp is not None else 500
        body = None
        try:
            body = resp.json() if resp is not None else None
        except Exception:
            body = resp.text if resp is not None else None

        logging.exception("SP-API restrictions call failed")

        return jsonify({
            "ok": False,
            "asin": asin,
            "marketplace": marketplace,
            "status_code": status,
            "error": str(e),
            "amazon_response": body,
        }), status

    except Exception as e:
        logging.exception("Unexpected error calling SP-API restrictions")
        return jsonify({
            "ok": False,
            "asin": asin,
            "marketplace": marketplace,
            "error": str(e),
        }), 500


@login_required
def notbuybox(marketplace_id):
    query = """
    WITH seller_offer AS (
      SELECT
        o.sku_id,
        MIN(o.listing_price) AS listing_price,
        MAX(COALESCE(o.is_buy_box, 0)) AS any_buy_box,
        MAX(o.last_updated) AS last_updated
      FROM offers AS o
      JOIN skus AS sk ON o.sku_id = sk.sku_id
      LEFT JOIN active_products AS pi ON sk.asin = pi.ASIN
      LEFT JOIN Inventory AS inv ON pi.inventory_item_id = inv.inventory_item_id
      WHERE
        o.marketplace_id = %s
        AND o.seller_id      = %s
        AND o.listing_price IS NOT NULL
        AND inv.Importtoys   <> 0
        AND sk.item_condition = 'New'  -- Only consider new items
      GROUP BY o.sku_id
      HAVING MAX(COALESCE(o.is_buy_box, 0)) = 0
    )
    SELECT
      so.listing_price       AS your_price,
      so.any_buy_box         AS is_buy_box,
      so.last_updated,
      so.sku_id,
      pi.ProductTitle,
      pi.Image,
      sk.seller_sku,
      sk.asin,
      inv.Importtoys
    FROM seller_offer AS so
    JOIN skus AS sk ON so.sku_id = sk.sku_id
    LEFT JOIN active_products AS pi ON sk.asin = pi.ASIN
    LEFT JOIN Inventory AS inv ON pi.inventory_item_id = inv.inventory_item_id
    ORDER BY inv.Importtoys DESC, pi.ProductTitle ASC;
    """
    params = (marketplace_id, 'seller-id-placeholder')
    results = fetch_all(query, params)

    return render_template(
      'notbuybox.html',
      nonBuyBox=results,
      marketplaces=MARKETPLACES,
      current_mp=marketplace_id
    )


@login_required
def amazon_listings_new():
    ctx = {
        "region": "eu",
        "marketplace_ids": "A1PA6795UKMFR9",
        "sku": "",
        "product_type": "",
        "requirements": "LISTING",
        "schema_required": None,
        "schema_properties": None,
        "schema_url": None,
        "attributes_json": "{\n}\n",
        "submit_result": None,
        "error": None,
    }

    def _marketplace_list(s: str):
        return [x.strip() for x in (s or "").split(",") if x.strip()]

    if request.method == "GET":
        # optional prefills
        ctx["region"] = request.args.get("region", ctx["region"])
        ctx["marketplace_ids"] = request.args.get("marketplace_ids", ctx["marketplace_ids"])
        ctx["product_type"] = request.args.get("product_type", ctx["product_type"])
        ctx["sku"] = request.args.get("sku", ctx["sku"])
        return render_template("amazon_listings_new.html", **ctx)

    payload = request.form.to_dict(flat=True)
    action = (payload.get("action") or "").strip()

    ctx["region"] = (payload.get("region") or "eu").strip().lower()
    ctx["marketplace_ids"] = (payload.get("marketplace_ids") or "").strip()
    ctx["sku"] = (payload.get("sku") or "").strip()
    ctx["product_type"] = (payload.get("product_type") or "").strip()
    ctx["requirements"] = (payload.get("requirements") or "LISTING").strip()
    ctx["attributes_json"] = payload.get("attributes_json") or "{\n}\n"

    api = amazon_api_na if ctx["region"] in ("na", "us", "americas") else amazon_api
    mkt = _marketplace_list(ctx["marketplace_ids"])

    try:
        if not mkt:
            ctx["error"] = "Missing marketplace_ids"
            return render_template("amazon_listings_new.html", **ctx)

        if action == "submit_listing":
            if not ctx["sku"]:
                ctx["error"] = "Missing sku"
                return render_template("amazon_listings_new.html", **ctx)
            if not ctx["product_type"]:
                ctx["error"] = "Missing product_type"
                return render_template("amazon_listings_new.html", **ctx)

            # Parse attributes JSON
            try:
                attributes = json.loads(ctx["attributes_json"])
                if not isinstance(attributes, dict):
                    raise ValueError("attributes_json must be a JSON object")
            except Exception as e:
                ctx["error"] = f"Invalid attributes_json: {e}"
                return render_template("amazon_listings_new.html", **ctx)

            # putListingsItems
            endpoint = f"listings/2021-08-01/items/{api.seller_id}/{ctx['sku']}"
            body = {
                "productType": ctx["product_type"],
                "requirements": ctx["requirements"],
                "attributes": attributes,
            }

            ctx["submit_result"] = api.put(
                endpoint,
                json_data=body,
                params={"marketplaceIds": mkt},
            )

            return render_template("amazon_listings_new.html", **ctx)

        ctx["error"] = f"Unknown action: {action}"
        return render_template("amazon_listings_new.html", **ctx)

    except Exception as e:
        ctx["error"] = str(e)
        return render_template("amazon_listings_new.html", **ctx)


@login_required
def amazon_listings():
    return render_template("amazon_listings.html")


@login_required
def amazon_listings_bulk_delete():
    q = (request.values.get("q") or "").strip()
    identifier_type = (request.values.get("identifier_type") or "ASIN").strip().upper()
    if identifier_type not in {"ASIN", "SKU"}:
        identifier_type = "ASIN"
    rows = []
    delete_results = []
    lookup_errors = []
    internal_inventory = []
    internal_inventory_error = None

    def hydrate_rows(found_rows):
        hydrated = []

        for row in found_rows:
            marketplace_id = row["marketplace_id"]
            seller_sku = row["seller_sku"]
            amazon_api = _api_for_marketplace_id(marketplace_id)

            hydrated_row = dict(row)
            hydrated_row["delete_token"] = _token_encode(marketplace_id, seller_sku)

            try:
                inv = _amazon_inventory_for_sku(
                    marketplace_id=marketplace_id,
                    seller_sku=seller_sku,
                    amazon_api=amazon_api,
                )
                hydrated_row.update(_apply_listing_availability(hydrated_row, inv))
                hydrated_row["inventory_error"] = None

            except Exception as e:
                logging.exception(
                    "Inventory lookup failed for marketplace_id=%s seller_sku=%s",
                    marketplace_id,
                    seller_sku,
                )
                hydrated_row.update({
                    "has_any_stock": False,
                    "total_quantity": 0,
                    "fulfillable_quantity": 0,
                    "reserved_quantity": 0,
                    "inbound_working_quantity": 0,
                    "inbound_shipped_quantity": 0,
                    "inbound_receiving_quantity": 0,
                    "inbound_total_quantity": 0,
                    "researching_quantity": 0,
                    "unfulfillable_quantity": 0,
                    "listing_quantity": max(
                        0, _amazon_safe_int(hydrated_row.get("listing_quantity"))
                    ),
                    "safe_to_delete": False,
                    "note": "Amazon inventory could not be verified; deletion blocked",
                    "inventory_error": str(e),
                })

            hydrated.append(hydrated_row)

        return hydrated

    if request.method == "POST":
        action = (request.form.get("action") or "").strip()

        if action == "lookup":
            if not q:
                flash("Enter an ASIN or SKU.", "warning")
                return redirect(url_for("amazon_listings_bulk_delete"))

            try:
                rows, lookup_errors = _amazon_bulk_delete_find_rows(
                    q,
                    identifier_type,
                )
                lookup_errors.extend(_sync_local_amazon_listing_rows(rows))
                if not rows:
                    flash(f"No Amazon listings found for '{q}'.", "warning")
                else:
                    rows = hydrate_rows(rows)
            except Exception as e:
                logging.exception("Bulk delete lookup failed")
                flash(f"Lookup failed: {e}", "danger")

        elif action == "delete_selected":
            selected = request.form.getlist("selected")

            if not q:
                flash("Missing query.", "warning")
                return redirect(url_for("amazon_listings_bulk_delete"))

            if not selected:
                flash("Select at least one listing to delete.", "warning")
                try:
                    rows, lookup_errors = _amazon_bulk_delete_find_rows(
                        q,
                        identifier_type,
                    )
                    lookup_errors.extend(_sync_local_amazon_listing_rows(rows))
                    rows = hydrate_rows(rows)
                except Exception as e:
                    logging.exception("Bulk delete reload failed")
                    flash(f"Reload failed: {e}", "danger")

                try:
                    internal_inventory = _internal_inventory_for_listing_search(
                        q,
                        identifier_type,
                        rows,
                    )
                    internal_inventory_error = None
                except Exception as e:
                    logging.exception(
                        "Internal inventory lookup failed for query=%s type=%s",
                        q,
                        identifier_type,
                    )
                    internal_inventory = []
                    internal_inventory_error = str(e)

                return render_template(
                    "delete_listings.html",
                    q=q,
                    identifier_type=identifier_type,
                    rows=rows,
                    delete_results=[],
                    lookup_errors=lookup_errors,
                    internal_inventory=internal_inventory,
                    internal_inventory_error=internal_inventory_error,
                )

            try:
                live_rows_by_marketplace = {}
                successfully_deleted = set()

                for token in selected:
                    try:
                        marketplace_id, seller_sku = _token_decode(token)
                    except Exception:
                        delete_results.append({
                            "state": "error",
                            "marketplace_label": "Unknown",
                            "seller_sku": "Unknown",
                            "message": "Invalid selection token",
                        })
                        continue

                    mp = _mp_by_id(marketplace_id)
                    mp_label = f'{mp["code"]} - {mp["country"]}' if mp else marketplace_id

                    if not mp:
                        delete_results.append({
                            "state": "error",
                            "marketplace_label": mp_label,
                            "seller_sku": seller_sku,
                            "message": "Unsupported marketplace",
                        })
                        continue

                    amazon_api = _api_for_marketplace_id(marketplace_id)
                    if marketplace_id not in live_rows_by_marketplace:
                        fresh_rows, fresh_errors = _amazon_bulk_delete_find_rows(
                            q,
                            identifier_type,
                            marketplace_ids=[marketplace_id],
                        )
                        if fresh_errors:
                            lookup_errors.extend(fresh_errors)
                        live_rows_by_marketplace[marketplace_id] = {
                            row["seller_sku"]: row for row in fresh_rows
                        }

                    live_row = live_rows_by_marketplace[marketplace_id].get(seller_sku)
                    if not live_row:
                        delete_results.append({
                            "state": "error",
                            "marketplace_label": mp_label,
                            "seller_sku": seller_sku,
                            "message": "Listing was not returned by the fresh Amazon search",
                        })
                        continue

                    inv = _amazon_inventory_for_sku(
                        marketplace_id=marketplace_id,
                        seller_sku=seller_sku,
                        amazon_api=amazon_api,
                    )
                    inv = _apply_listing_availability(live_row, inv)

                    if inv["has_any_stock"]:
                        delete_results.append({
                            "state": "error",
                            "marketplace_label": mp_label,
                            "seller_sku": seller_sku,
                            "message": (
                                "Blocked because Amazon stock exists "
                                f"(total={inv['total_quantity']}, "
                                f"fulfillable={inv['fulfillable_quantity']}, "
                                f"reserved={inv['reserved_quantity']}, "
                                f"inbound={inv['inbound_total_quantity']}, "
                                f"researching={inv['researching_quantity']}, "
                                f"unfulfillable={inv['unfulfillable_quantity']}, "
                                f"listing availability={inv['listing_quantity']})"
                            ),
                        })
                        continue

                    try:
                        resp = _delete_listing_item(
                            marketplace_id=marketplace_id,
                            seller_sku=seller_sku,
                            amazon_api=amazon_api,
                        )
                        response_status = str(
                            (resp or {}).get("status") if isinstance(resp, dict) else ""
                        ).strip().upper()
                        if response_status != "ACCEPTED":
                            raise RuntimeError(
                                "Amazon did not accept the deletion "
                                f"(status={response_status or 'missing'})"
                            )

                        db_updated, local_row_found = _mark_local_listing_inactive(
                            marketplace_id,
                            seller_sku,
                        )

                        logging.info(
                            "Deleted Amazon listing marketplace_id=%s seller_sku=%s region=%s by user=%s response=%s",
                            marketplace_id,
                            seller_sku,
                            REGION_BY_MARKETPLACE_ID.get(marketplace_id, "EU"),
                            current_user.username,
                            resp,
                        )

                        successfully_deleted.add((marketplace_id, seller_sku))
                        if not db_updated:
                            result_state = "warning"
                            result_message = (
                                "Deleted on Amazon, but the local SKU could not be marked inactive"
                            )
                        elif local_row_found:
                            result_state = "success"
                            result_message = "Deleted on Amazon and marked inactive locally"
                        else:
                            result_state = "success"
                            result_message = (
                                "Deleted on Amazon; SKU was not present in the local database"
                            )
                        delete_results.append({
                            "state": result_state,
                            "marketplace_label": mp_label,
                            "seller_sku": seller_sku,
                            "message": result_message,
                        })
                    except Exception as e:
                        logging.exception(
                            "Delete failed marketplace_id=%s seller_sku=%s region=%s",
                            marketplace_id,
                            seller_sku,
                            REGION_BY_MARKETPLACE_ID.get(marketplace_id, "EU"),
                        )
                        delete_results.append({
                            "state": "error",
                            "marketplace_label": mp_label,
                            "seller_sku": seller_sku,
                            "message": str(e),
                        })

                rows, lookup_errors = _amazon_bulk_delete_find_rows(
                    q,
                    identifier_type,
                )
                rows = [
                    row
                    for row in rows
                    if (row["marketplace_id"], row["seller_sku"])
                    not in successfully_deleted
                ]
                rows = hydrate_rows(rows)

            except Exception as e:
                logging.exception("Bulk delete execution failed")
                flash(f"Delete failed: {e}", "danger")

    elif request.method == "GET" and q:
        try:
            rows, lookup_errors = _amazon_bulk_delete_find_rows(q, identifier_type)
            lookup_errors.extend(_sync_local_amazon_listing_rows(rows))
            rows = hydrate_rows(rows)
        except Exception as e:
            logging.exception("Bulk delete GET lookup failed")
            flash(f"Lookup failed: {e}", "danger")

    if q:
        try:
            internal_inventory = _internal_inventory_for_listing_search(
                q,
                identifier_type,
                rows,
            )
        except Exception as e:
            logging.exception(
                "Internal inventory lookup failed for query=%s type=%s",
                q,
                identifier_type,
            )
            internal_inventory_error = str(e)

    return render_template(
        "delete_listings.html",
        q=q,
        identifier_type=identifier_type,
        rows=rows,
        delete_results=delete_results,
        lookup_errors=lookup_errors,
        internal_inventory=internal_inventory,
        internal_inventory_error=internal_inventory_error,
    )
