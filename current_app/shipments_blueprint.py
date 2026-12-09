from flask import Blueprint, request, jsonify, render_template, current_app, make_response
from flask_login import login_required
from functools import wraps
import logging
import requests
from datetime import datetime, timedelta, timezone
import re
from requests.exceptions import HTTPError
from db import fetch_all, fetch_one, execute_query, get_db
from roles import ROLE_ADMIN, role_required_minimum
from security import redact_sensitive
import time
import json
from urllib.parse import quote

log = logging.getLogger("shipments")

ship_bp = Blueprint(
    'shipments',
    __name__,
    template_folder='templates'
)

@ship_bp.before_request
@login_required
def _require_shipments_login():
    return None

ISO_DATE_RE   = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ISO_Z_RE      = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{3})?)?Z$")
BAD_SUFFIX_RE = re.compile(r"^T00:00(?::\d{2}(?:\.\d{3})?)?Z$")
# Simple per‑marketplace cache
_summaries_cache: dict[str, tuple[list, datetime]] = {}
_SUMMARIES_CACHE_TTL = timedelta(minutes=15)


def _normalize_iso_z(value: str) -> str:
    """
    Accepts:
      - date only: 'YYYY-MM-DD' -> 'YYYY-MM-DDT00:00:00Z'
      - full Z time: 'YYYY-MM-DDTHH:mmZ' or with :ss(.SSS) -> unchanged
    Raises ValueError if empty or looks like 'T00:00Z'.
    """
    if not value or value.strip() == "":
        raise ValueError("missing datetime (empty string)")
    v = value.strip()
    if BAD_SUFFIX_RE.match(v):
        # this is the actual bad value Amazon complained about
        raise ValueError("invalid datetime (date part missing)")
    if ISO_DATE_RE.match(v):
        return f"{v}T00:00:00Z"
    if ISO_Z_RE.match(v):
        return v
    # try to coerce common inputs like 'YYYY-MM-DDTHH:MM' (no Z)
    try:
        # fromisoformat can't parse trailing 'Z', so handle both
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        raise ValueError(f"unsupported datetime format: {v!r}")

def _walk_and_fix_datetimes(obj):
    """
    Recursively walk payload and normalize typical datetime keys that the
    Inbound 2024-03-20 API uses.
    """
    # keys we often see for these calls
    datetime_keys = {
        "startDateTime",
        "endDateTime",
        "earliestShipDateTime",
        "latestShipDateTime",
        "earliestDeliveryDateTime",
        "latestDeliveryDateTime",
        "shipDateTime",
        "pickupDateTime",
    }
    if isinstance(obj, dict):
        for k, v in list(obj.items()):
            if isinstance(v, (dict, list)):
                _walk_and_fix_datetimes(v)
            elif isinstance(v, str) and k in datetime_keys:
                obj[k] = _normalize_iso_z(v)
    elif isinstance(obj, list):
        for item in obj:
            _walk_and_fix_datetimes(item)

def _has_problem(resp_json: dict, code: str) -> bool:
    probs = resp_json.get("operationProblems") or resp_json.get("operation", {}).get("operationProblems") or []
    return any(p.get("code") == code for p in probs if isinstance(p, dict))

def list_prep_details(api, marketplace_id: str, mskus: list[str]) -> dict:
    """
    Ask Amazon what prep is required for these MSKUs.
    """
    resp = api.post(
        'inbound/fba/2024-03-20/items/prepDetails',
        json_data={
            "marketplaceId": marketplace_id,
            "mskus": mskus
        }
    )
    return resp


def set_prep_details(api, marketplace_id: str, msku_prep_details: list[dict]) -> dict:
    return api.post(
        'inbound/fba/2024-03-20/items/prepDetails',
        json_data={
            "marketplaceId": marketplace_id,
            "mskuPrepDetails": msku_prep_details
        }
    )


def _get_prep_details(marketplace_id: str, mskus: list[str]) -> dict:
    # Amazon expects a comma-separated list, with literal SKU %, + and commas
    # encoded once here and once again by requests' query-string encoding.
    encoded = [m.replace('%', '%25').replace('+', '%2B').replace(',', '%2C') for m in mskus]
    params = {"marketplaceId": marketplace_id, "mskus": ','.join(encoded)}
    return current_app.amazon_api.get("inbound/fba/2024-03-20/items/prepDetails", params=params)

def log_route(func):
    """
    Decorator to log route metadata without request or response bodies.
    """
    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            json_keys = sorted((request.get_json(silent=True) or {}).keys())
        except Exception:
            json_keys = []
        log.info(
            "Entering %s method=%s path=%s args=%s json_keys=%s",
            func.__name__,
            request.method,
            request.path,
            redact_sensitive(dict(request.args)),
            json_keys,
        )
        result = func(*args, **kwargs)
        response = make_response(result)
        log.info(
            "Exiting %s status=%s content_length=%s",
            func.__name__,
            response.status,
            response.calculate_content_length(),
        )
        return response
    return wrapper


def get_summaries_cached(marketplace_id: str):
    now = datetime.now(timezone.utc)
    entry = _summaries_cache.get(marketplace_id)
    if entry:
        summaries, ts = entry
        # still fresh?
        if now - ts < _SUMMARIES_CACHE_TTL:
            log.info(f"Using cached summaries for {marketplace_id}")
            return summaries

    # otherwise fetch anew
    log.info(f"Fetching new summaries for {marketplace_id}")
    summaries = get_summaries(marketplace_id)
    _summaries_cache[marketplace_id] = (summaries, now)
    return summaries


@ship_bp.route('/shipments/new')
@log_route
def new_shipment_page():
    return render_template('partials/new_shipment.html')


@ship_bp.route('/fba/planning')
@role_required_minimum(ROLE_ADMIN)
def fba_planning_page():
    from fba_planning_dashboard import page
    return page()


@ship_bp.route('/fba/planning/export')
@role_required_minimum(ROLE_ADMIN)
def fba_planning_export():
    from fba_planning_dashboard import export
    return export()


@ship_bp.route('/fba/planning/drafts', methods=['POST'])
@role_required_minimum(ROLE_ADMIN)
def fba_planning_drafts():
    from fba_planning_dashboard import drafts
    return drafts()


FBA_NEW_MARKETPLACES = {
    'A1PA6795UKMFR9', 'A13V1IB3VIYZZH', 'A1RKKUPIHCS9HS',
    'APJ6JRA9NG5V4', 'A1F83G8C2ARO7P',
}


@ship_bp.route('/api/fba-new/restock-suggestions')
@log_route
def restock_suggestions():
    from fba_restock import latest_suggestions
    try:
        response = latest_suggestions(request.args.get('marketplaceId'), request.args.getlist('sellerSku')[:100])
        return jsonify(response), 200
    except Exception:
        log.exception('Could not read latest restock suggestions')
        return jsonify({'status': 'unavailable', 'items': {}, 'error': 'Amazon suggestions are unavailable.'}), 503


@ship_bp.route('/api/fba-new/clone-listings', methods=['POST'])
@log_route
def resolve_clone_listings():
    """Resolve products to eligible destination SKUs before creating any plan."""
    data = request.get_json(silent=True) or {}
    destination = data.get('marketplaceId')
    source = data.get('sourceMarketplaceId')
    items = data.get('items')
    if destination not in FBA_NEW_MARKETPLACES or source not in FBA_NEW_MARKETPLACES:
        return jsonify({'error': 'Choose a supported source and destination country.'}), 400
    if not isinstance(items, list) or not items or len(items) > 100:
        return jsonify({'error': 'Provide between 1 and 100 products to clone.'}), 400
    mapped = []
    try:
        for item in items:
            if not isinstance(item, dict) or not item.get('sellerSku'):
                return jsonify({'error': 'Each source product needs a sellerSku.'}), 400
            product = fetch_one(
                'SELECT p.idProductInfo, p.ASIN, p.ProductTitle AS title, '
                'p.Image AS image, p.AmountCarton AS amountCarton '
                'FROM skus s JOIN active_products p ON p.ASIN = s.asin '
                'WHERE s.seller_sku = %s AND s.marketplace_id = %s',
                (item['sellerSku'], source),
            )
            if not product:
                return jsonify({'error': f"Source product not found: {item['sellerSku']}"}), 409
            rows = fetch_all(
                'SELECT seller_sku FROM skus WHERE asin = %s AND marketplace_id = %s '
                'AND is_active = 1 AND item_condition = %s',
                (product['ASIN'], destination, 'New'),
            )
            candidates = list(dict.fromkeys(r['seller_sku'] for r in rows if r.get('seller_sku')))
            eligible = [sku for sku in candidates if not sku.startswith(('amzn.gr.', 'Amazon.Found.'))
                        and is_sku_viable(sku, destination)]
            if item['sellerSku'] in eligible:
                sku = item['sellerSku']
            elif len(eligible) == 1:
                sku = eligible[0]
            else:
                reason = 'No eligible listing' if not eligible else 'Several eligible SKUs; choose the product manually'
                return jsonify({'error': f"{reason} for {product['title']} ({product['ASIN']}) in the destination."}), 409
            mapped.append({'sourceSku': item['sellerSku'], 'listing': {
                'sellerSku': sku, 'asin': product['ASIN'], 'title': product['title'],
                'image': product.get('image') or '', 'amountCarton': product.get('amountCarton') or 0,
                'productId': product['idProductInfo'], 'viable': True,
            }})
        return jsonify({'items': mapped}), 200
    except HTTPError as err:
        return jsonify({'error': 'Could not verify destination listings with Amazon.'}), err.response.status_code if err.response is not None else 502
    except Exception:
        log.exception('Failed to resolve shipment clone listings')
        return jsonify({'error': 'Could not resolve destination listings.'}), 500


@ship_bp.route('/api/fba-new/plans/<plan_id>/cancel-for-replacement', methods=['POST'])
@role_required_minimum(ROLE_ADMIN)
@log_route
def cancel_plan_for_replacement(plan_id):
    """Reject replacement once any shipment has left the preparation states."""
    cancellation_requested = False
    try:
        connection = get_db()
        if connection is None:
            return jsonify({'error': 'Could not verify local label/stock processing. No cancellation was requested.', 'noMutation': True}), 503
        cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute('SELECT printed, subtracted, dpd_labels FROM amazon_shipments WHERE plan_id = %s', (plan_id,))
            local_shipments = cursor.fetchall()
        finally:
            cursor.close()
        api = current_app.amazon_api
        try:
            plan = api.get(f'inbound/fba/2024-03-20/inboundPlans/{plan_id}')
        except HTTPError as err:
            # A rejected create can return a plan ID that never becomes a plan.
            # A 404 alone is insufficient: verify the recorded create operation.
            operation_id = (request.get_json(silent=True) or {}).get('failedCreateOperationId')
            if err.response is not None and err.response.status_code == 404 and not local_shipments and isinstance(operation_id, str) and 0 < len(operation_id) <= 128:
                operation = api.get(f'inbound/fba/2024-03-20/operations/{quote(operation_id, safe="")}')
                if operation.get('operation') == 'createInboundPlan' and operation.get('operationStatus') in {'FAILED', 'FAILURE', 'FATAL', 'CANCELLED'}:
                    return jsonify({'replacementReady': True, 'cancellationSynced': True}), 200
            raise
        if plan.get('status') == 'ERRORED' and not plan.get('shipments') and not local_shipments:
            return jsonify({'replacementReady': True, 'cancellationSynced': True}), 200
        if plan.get('status') == 'VOIDED':
            return jsonify({'alreadyCancelled': True}), 200
        if plan.get('status') != 'ACTIVE' or any(
            shipment.get('status') not in {'UNCONFIRMED', 'WORKING', 'READY_TO_SHIP', 'CANCELLED', 'DELETED', 'ABANDONED'}
            for shipment in plan.get('shipments', [])
        ):
            return jsonify({'error': 'This shipment is no longer being prepared and cannot be replaced here.'}), 409
        for local in local_shipments:
            labels = local.get('dpd_labels')
            if isinstance(labels, str):
                try:
                    labels = json.loads(labels)
                except ValueError:
                    pass
            if local.get('printed') or local.get('subtracted') or labels:
                return jsonify({'error': 'Labels or stock processing have already started for this plan. It cannot be replaced from this workspace.'}), 409
        cancellation_requested = True
        response = api.put(f'inbound/fba/2024-03-20/inboundPlans/{plan_id}/cancellation', json_data={})
        return jsonify(response), 200
    except HTTPError as err:
        return jsonify({'error': 'Amazon rejected cancellation of the original plan.', 'noMutation': not cancellation_requested}), err.response.status_code if err.response is not None else 502
    except Exception:
        log.exception('Failed to cancel plan for replacement')
        return jsonify({'error': 'Could not cancel the original plan.', 'noMutation': not cancellation_requested}), 500


@ship_bp.route('/api/fba-new/plans/<plan_id>/sync-cancellation', methods=['POST'])
@role_required_minimum(ROLE_ADMIN)
@log_route
def sync_replacement_cancellation(plan_id):
    try:
        plan = current_app.amazon_api.get(f'inbound/fba/2024-03-20/inboundPlans/{plan_id}')
        if plan.get('status') != 'VOIDED':
            return jsonify({'error': 'Amazon has not marked the original plan cancelled yet.'}), 409
        if not execute_query("UPDATE amazon_shipments SET shipment_status = 'CANCELLED' WHERE plan_id = %s", (plan_id,)):
            return jsonify({'error': 'The plan is cancelled at Amazon but the local shipment list could not be updated. Retry this step.'}), 503
        return jsonify({'cancelled': True}), 200
    except Exception:
        log.exception('Failed to sync replacement cancellation')
        return jsonify({'error': 'Could not sync the cancelled shipment.'}), 500


@ship_bp.route('/api/asin-info')
@log_route
def asin_info():
    '''
    Retrieves catalog item details via getCatalogItem and FBA inbound eligibility (v1) for a given ASIN and marketplace.
    '''
    asin = request.args.get('asin')
    marketplace_id = request.args.get('marketplaceId')
    if not asin or not marketplace_id:
        return jsonify({'error': 'Missing asin or marketplaceId parameter'}), 400

    api = current_app.amazon_api
    try:
        # 1) getCatalogItem operation for single ASIN
        catalog_item = api.get(
            f'catalog/2022-04-01/items/{asin}',
            params={
                'marketplaceIds': marketplace_id,
                'includedData': 'summaries,attributes,identifiers,images'
            }
        )

        # 2) FBA Inbound Eligibility API (v1) - eligibility preview
        eligibility_resp = api.get(
            'fba/inbound/v1/eligibility/itemPreview',
            params={
                'marketplaceIds': marketplace_id,
                'asin': asin,
                'program': 'INBOUND'
            }
        )
        # 3) FBA search listing items
        listings = api.get(
            'listings/2021-08-01/items/seller-id-placeholder',
            params={
                'marketplaceIds': marketplace_id,
                'asin': asin
            }
        )
        # flatten response to core eligibility data
        eligibility = eligibility_resp.get('body', eligibility_resp)
        log.info(f"Listings response: {listings}")

        return jsonify({'catalog': catalog_item, 'eligibility': eligibility}), 200

    except HTTPError as he:
        # Extract detailed Amazon error message
        try:
            err_json = he.response.json()
            err = err_json.get('errors', [{}])[0]
            message = err.get('message', '')
            details = err.get('details', '')
            full_msg = f"{message}" + (f" - {details}" if details else "")
        except Exception:
            full_msg = he.response.text or str(he)
        log.error(f'HTTPError fetching ASIN {asin}: {full_msg}')
        return jsonify({'error': full_msg}), he.response.status_code or 500

    except Exception:
        log.exception(f'Unexpected error fetching ASIN {asin}')
        raise

@ship_bp.route('/api/inbound-plan/<plan_id>/packing-options', methods=['POST'])
@log_route
def generate_packing_options(plan_id):
    try:
        resp = current_app.amazon_api.post(
            f'inbound/fba/2024-03-20/inboundPlans/{plan_id}/packingOptions',
            json_data={}
        )
        return jsonify(resp), 200
    except HTTPError as he:
        return jsonify({ "error": he.response.text }), he.response.status_code or 500

@ship_bp.route("/api/inbound-prep/resolve", methods=["POST"])
@log_route
def resolve_inbound_prep():
    api = current_app.amazon_api
    data = request.get_json(force=True) or {}

    marketplace_id = data.get("marketplaceId")
    mskus = data.get("mskus") or []

    if not marketplace_id or not isinstance(mskus, list) or not mskus:
        return jsonify({"error": "marketplaceId and non-empty mskus[] required"}), 400

    try:
        prep_get = _get_prep_details(marketplace_id, mskus)
        log.info(f"Prep GET response: {prep_get}")

        payload = _build_set_prep_payload(prep_get)

        # This fixes your first 400 where you sent [].
        if not payload["mskuPrepDetails"]:
            return jsonify({
                "message": "No prepTypes returned for these MSKUs; nothing to set.",
                "prepGet": prep_get,
            }), 200

        payload = _build_set_prep_payload(prep_get)

        # nothing to set
        if not payload["mskuPrepDetails"]:
            return jsonify({
                "message": "No prepTypes returned for these MSKUs; nothing to set.",
                "prepGet": prep_get,
            }), 200

        # send marketplaceId + use PUT
        set_payload = {
            "marketplaceId": marketplace_id,
            "mskuPrepDetails": payload["mskuPrepDetails"],
        }

        log.info(f"Putting setPrepDetails payload: {set_payload}")

        prep_set = api.post(
            "inbound/fba/2024-03-20/items/prepDetails",
            json_data=set_payload
        )


        return jsonify({
            "prepGet": prep_get,
            "prepSet": prep_set,
            "sent": payload
        }), 200

    except HTTPError as he:
        try:
            err_json = he.response.json()
            msg = err_json.get("errors", [{}])[0].get("message", he.response.text)
        except Exception:
            msg = he.response.text or str(he)
        log.error(f"Error resolving prep details: {msg}")
        return jsonify({"error": msg}), he.response.status_code or 500


@ship_bp.route('/api/products')
@log_route
def get_products():
    q = request.args.get('q', '').strip()
    if q:
        products = fetch_all(
            "SELECT idProductInfo, ASIN, ProductTitle FROM active_products AS ProductInfo WHERE ProductTitle LIKE %s OR ASIN LIKE %s LIMIT 50",
            (f"%{q}%", f"%{q}%")
        )
    else:
        products = []
    return jsonify([{"id": p["idProductInfo"], "text": f'{p["ProductTitle"]} ({p["ASIN"]})'} for p in products])


@ship_bp.route('/api/summaries')
@log_route
def summaries_api():
    marketplace_id = request.args.get('marketplaceId')
    if not marketplace_id:
        return jsonify({'error': 'Missing marketplaceId parameter'}), 400

    rows = fetch_all(
        """
        SELECT seller_sku, asin
          FROM skus
         WHERE marketplace_id = %s
        """,
        (marketplace_id,)
    )

    filtered = []
    for r in rows:
        sku = r['seller_sku']
        if not sku:
            continue
        if sku.startswith("amzn.gr.") or sku.startswith("Amazon.Found."):
            continue
        if re.match(r'^B0[A-Z0-9]{8,}$', sku):
            continue
        filtered.append({
            'sellerSku': sku,
            'asin':      r['asin']
        })

    return jsonify({
        'payload': {
            'inventorySummaries': filtered
        }
    }), 200


@ship_bp.route('/api/get_listings')
@log_route
def get_listings():
    marketplace_id = request.args.get('marketplaceId')
    product_id     = request.args.get('productId', type=int)
    if not marketplace_id or not product_id:
        return jsonify({'error': 'Missing marketplaceId or productId'}), 400

    row = fetch_one(
        "SELECT ASIN, ProductTitle AS title, Image AS image, AmountCarton "
        "FROM active_products AS ProductInfo WHERE idProductInfo = %s",
        (product_id,)
    )
    log.info(row)
    if not row:
        return jsonify({'error': 'Product not found'}), 404

    asin, title, image = row['ASIN'], row['title'], row.get('image', '')
    amount_carton = row.get('AmountCarton') or 0

    sku_rows = fetch_all(
        "SELECT seller_sku FROM skus WHERE asin = %s AND marketplace_id = %s",
        (asin, marketplace_id)
    )
    skus = list(dict.fromkeys(r['seller_sku'] for r in sku_rows if r['seller_sku']))
    log.info(f"SKUs: {skus}")

    listings = []
    for sku in skus:
        viable = is_sku_viable(sku, marketplace_id=marketplace_id)
        listings.append({
            'sellerSku': sku,
            'asin':      asin,
            'title':     title,
            'image':     image,
            'amountCarton': amount_carton,
            'viable':    viable
        })

    return jsonify(listings), 200


@ship_bp.route('/api/inbound-plan/<plan_id>/packing-options', methods=['GET'])
@log_route
def list_packing_options(plan_id):
    api = current_app.amazon_api
    try:
        resp = api.get(
            f'inbound/fba/2024-03-20/inboundPlans/{plan_id}/packingOptions',
            params={"paginationToken": request.args["paginationToken"]}
            if request.args.get("paginationToken") else None,
        )
        return jsonify(resp), 200
    except HTTPError as he:
        log.error(f"Error listing packing options for {plan_id}: {he}")
        return jsonify({ "error": he.response.text }), he.response.status_code or 500


@ship_bp.route('/api/inbound-plan/<plan_id>/packing-groups/<group_id>/items', methods=['GET'])
@log_route
def get_packing_group_items(plan_id, group_id):
    api = current_app.amazon_api
    try:
        resp = api.get(
            f'inbound/fba/2024-03-20/inboundPlans/{plan_id}'
            f'/packingGroups/{group_id}/items',
            params={"paginationToken": request.args["paginationToken"]}
            if request.args.get("paginationToken") else None,
        )
        return jsonify(resp), 200
    except HTTPError as he:
        log.error(f"Error fetching items for plan={plan_id}, group={group_id}: {he}")
        return jsonify({ "error": he.response.text }), he.response.status_code or 500

@ship_bp.route('/api/inbound-plan/<plan_id>/packing-options/<option_id>/confirmation', methods=['POST'])
@log_route
def confirm_packing_option(plan_id, option_id):
    """
    Confirm the chosen packing option for this inbound plan.
    Returns the confirmed packingGroups array (so you can pull out the packingGroupId).
    """
    try:
        resp = current_app.amazon_api.post(
            f'inbound/fba/2024-03-20/inboundPlans/{plan_id}/packingOptions/{option_id}/confirmation',
            json_data={}
        )
        return jsonify(resp), 200

    except HTTPError as he:
        # try extracting a nice error message
        try:
            err_json = he.response.json()
            msg = err_json.get('errors', [{}])[0].get('message', he.response.text)
        except Exception:
            msg = he.response.text or str(he)
        log.error(f'Error confirming packing option {option_id} for plan {plan_id}: {msg}')
        return jsonify({'error': msg}), he.response.status_code or 500

    except Exception:
        log.exception(f'Unexpected error in confirm_packing_option for plan={plan_id}, option={option_id}')
        return jsonify({'error': 'Internal server error'}), 500


@ship_bp.route('/api/inbound-plan/<plan_id>/packingInformation',methods=['POST'])
@log_route
def set_packing_information(plan_id):
    api     = current_app.amazon_api
    payload = request.get_json(force=True)
    log.info(f"Payload for set packing information: {payload}")
    # 1) Validate the wrapper your client is sending
    if not isinstance(payload, dict) or 'packageGroupings' not in payload:
        return jsonify({
            'error': 'Request JSON must include a "packageGroupings" array'
        }), 400

    try:
        # 2) Call the correct SP‑API endpoint
        resp = api.post(
            f'inbound/fba/2024-03-20/inboundPlans/{plan_id}/packingInformation',
            json_data=payload
        )
        return jsonify(resp), 200

    except HTTPError as he:
        # Extract and log SP‑API errors
        try:
            err = he.response.json().get('errors', [{}])[0].get('message', he.response.text)
        except Exception:
            err = str(he)
        log.error(
            f'Error setting packing information for plan={plan_id}: {err}'
        )
        return jsonify({'error': err}), he.response.status_code or 500

    except Exception:
        log.exception(
            f'Unexpected error in set_packing_information for plan={plan_id}'
        )
        return jsonify({'error': 'Internal server error'}), 500

@ship_bp.route('/api/inbound/fba/2024-03-20/inboundPlans/<plan_id>/placementOptions', methods=['POST'])
@log_route
def generate_placement_options(plan_id):
    api = current_app.amazon_api

    try:
        resp = api.post(f'inbound/fba/2024-03-20/inboundPlans/{plan_id}/placementOptions',
                        json_data={}
        )
        return jsonify(resp), 200
    except HTTPError as he:
        # Extract and log SP‑API errors
        try:
            err = he.response.json().get('errors', [{}])[0].get('message', he.response.text)
        except Exception:
            err = str(he)
        log.error(
            f'Error generating placement options for plan={plan_id}: {err}'
        )
        return jsonify({'error': err}), he.response.status_code or 500

    except Exception:
        log.exception(
            f'Unexpected error in generate_placement_options for plan={plan_id}'
        )
        return jsonify({'error': 'Internal server error'}), 500


@ship_bp.route('/api/inbound/fba/2024-03-20/inboundPlans/<plan_id>/placementOptions', methods=['GET'])
@log_route
def list_placement_options(plan_id):
    api = current_app.amazon_api

    try:
        resp = api.get(f'inbound/fba/2024-03-20/inboundPlans/{plan_id}/placementOptions',
            params={"paginationToken": request.args["paginationToken"]}
            if request.args.get("paginationToken") else None,
        )
        return jsonify(resp), 200
    except HTTPError as he:
        # Extract and log SP‑API errors
        try:
            err = he.response.json().get('errors', [{}])[0].get('message', he.response.text)
        except Exception:
            err = str(he)
        log.error(
            f'Error generating placement options for plan={plan_id}: {err}'
        )
        return jsonify({'error': err}), he.response.status_code or 500

    except Exception:
        log.exception(
            f'Unexpected error in generate_placement_options for plan={plan_id}'
        )
        return jsonify({'error': 'Internal server error'}), 500

def get_summaries(marketplace_id):
    start_date = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    api = current_app.amazon_api

    params = {
        'granularityType': 'Marketplace',
        'granularityId': marketplace_id,
        'marketplaceIds': marketplace_id,
        'startDateTime': start_date,
        'details': 'true'
    }
    all_summaries = []
    next_token = None

    while True:
        if next_token:
            params['nextToken'] = next_token
        else:
            params.pop('nextToken', None)

        response = api.get('fba/inventory/v1/summaries', params=params)
        if not response or 'payload' not in response:
            log.warning("No payload in inventory response or empty response.")
            break

        pagination = response.get('pagination', {})
        next_token = pagination.get('nextToken')

        page_summaries = response['payload'].get('inventorySummaries', [])
        filtered_page = []
        for inv_item in page_summaries:
            seller_sku = inv_item.get('sellerSku', '')
            if not seller_sku:
                continue
            if seller_sku.startswith("amzn.gr.") or seller_sku.startswith("Amazon.Found."):
                continue
            if re.match(r'^B0[A-Z0-9]{8,}$', seller_sku):
                continue
            filtered_page.append(inv_item)

        all_summaries.append(filtered_page)

        if not next_token:
            break

    log.info(f"Total pages of inventory summaries fetched: {len(all_summaries)}")
    return all_summaries


def get_seller_skus_for_asin(paged_summaries, target_asin):
    skus = []
    for page in paged_summaries:
        for item in page:
            if item.get('asin') == target_asin:
                skus.append(item['sellerSku'])
    return skus


def is_sku_viable(seller_sku, marketplace_id):
    result = check_listing_status(seller_sku, marketplace_id)
    if result == "NOT_FOUND":
        return False

    summaries = result.get("summaries", [])
    for summary in summaries:
        flags = summary.get("status", [])
        if "BUYABLE" in flags:
            return True
        elif "DISCOVERABLE" in flags:
            return True

    return False


def check_listing_status(seller_sku, marketplace_id):
    api = current_app.amazon_api
    merchant_id = "seller-id-placeholder"
    path = f"listings/2021-08-01/items/{merchant_id}/{quote(seller_sku, safe='')}"

    try:
        resp = api.get(path, params={"marketplaceIds": marketplace_id})
        data = resp.json() if hasattr(resp, "json") else resp
        return data
    except HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            return "NOT_FOUND"
        raise


def listinboundPlans(planId):
    api = current_app.amazon_api

    path = f"inbound/fba/2024-03-20/inboundPlans/{planId}"

    try:
        response = api.get(path)
        return response
    except HTTPError as e:
        return e

@ship_bp.route('/api/box-specs', methods=['POST'])
@log_route
def box_specs():
    data = request.get_json(force=True) or {}
    mskus = data.get('mskus')
    if not isinstance(mskus, list) or not mskus:
        return jsonify({'error':'Provide a non-empty JSON array of "mskus"'}), 400

    placeholders = ",".join(["%s"] * len(mskus))
    query = f"""
      SELECT s.seller_sku    AS sku,
             p.Carton         AS cartonType,
             p.WeightCarton   AS weightCarton,
             p.AmountCarton   AS amountCarton,
             p.Weight         AS unitWeight
        FROM skus s
        JOIN active_products p ON s.asin = p.ASIN
       WHERE s.seller_sku IN ({placeholders})
    """
    query_params = tuple(mskus)
    if data.get('marketplaceId'):
        query += " AND s.marketplace_id = %s"
        query_params += (data['marketplaceId'],)

    try:
        rows = fetch_all(query, query_params)
        log.debug(f"Box specs: {rows}")
    except Exception as e:
        log.exception("Error querying box_specs")
        return jsonify({'error': str(e)}), 500

    specs = {
      r['sku']: {
        'cartonType':   r['cartonType'],
        'weightCarton': r['weightCarton'],
        'amountCarton': r['amountCarton'],
        'unitWeight':   r['unitWeight'],  # IMPORTANT
      }
      for r in rows
    }
    return jsonify({'specs': specs}), 200



@ship_bp.route('/api/inbound/fba/2024-03-20/inboundPlans/<plan_id>/transportationOptions', methods=['POST'])
@log_route
def generate_transportation_options(plan_id):
    api = current_app.amazon_api
    payload = request.get_json(force=True) or {}
    log.info(f"Payload confirm Transportation (raw): {payload}")

    # Normalize & validate datetimes to avoid 'T00:00Z'
    try:
        _walk_and_fix_datetimes(payload)
    except ValueError as ve:
        msg = f"Invalid datetime in transportationOptions payload: {ve}"
        log.error(msg)
        return jsonify({"error": msg}), 400

    try:
        resp = api.post(
            f'inbound/fba/2024-03-20/inboundPlans/{plan_id}/transportationOptions',
            json_data=payload
        )
        return jsonify(resp), 200

    except HTTPError as he:
        try:
            err_json = he.response.json()
            errs = err_json.get("errors") or []
            messages = [e.get("message", "") for e in errs if isinstance(e, dict)]

            # Drop WARNING lines (like the PCP-LTL warning)
            non_warning = [m for m in messages if m and not m.strip().upper().startswith("WARNING:")]

            # Prefer explicit ERROR lines if present
            error_lines = [m for m in non_warning if m.strip().upper().startswith("ERROR:")]

            msg = (error_lines[0] if error_lines else (non_warning[0] if non_warning else (messages[0] if messages else he.response.text)))
        except Exception:
            msg = he.response.text or str(he)

        log.error(f'Error generating transportation options for plan={plan_id}: {msg}')
        return jsonify({'error': msg}), he.response.status_code or 500

    except Exception:
        log.exception('Unexpected error in generate_transportation_options')
        return jsonify({'error': 'Internal server error'}), 500


@ship_bp.route('/api/inbound/fba/2024-03-20/inboundPlans/<plan_id>/shipments/<shipment_id>/deliveryWindowOptions', methods=['POST'])
@log_route
def generate_delivery_window_options(plan_id, shipment_id):
    api = current_app.amazon_api

    try:
        resp = api.post(f'inbound/fba/2024-03-20/inboundPlans/{plan_id}/shipments/{shipment_id}/deliveryWindowOptions',
                        json_data={}
        )
        return jsonify(resp), 200
    except HTTPError as he:
        # Extract and log SP‑API errors
        try:
            err = he.response.json().get('errors', [{}])[0].get('message', he.response.text)
        except Exception:
            err = str(he)
        log.error(
            f'Error generating delivery window options for plan={plan_id}: {err}'
        )
        return jsonify({'error': err}), he.response.status_code or 500

    except Exception:
        log.exception(
            f'Unexpected error in generate_transportation_options for plan={plan_id}'
        )
        return jsonify({'error': 'Internal server error'}), 500

@ship_bp.route(
    "/api/inbound/fba/2024-03-20/inboundPlans/<plan_id>/transportationOptions/<shipment_id>",
    methods=["GET"]
)
def list_transportation_options(plan_id, shipment_id):
    api = current_app.amazon_api
    next_token = None
    seen_tokens = set()
    option_count = 0
    own_parcels = 0
    partnered_parcels = 0
    own_ups = False

    marketplace_id = request.args.get("marketplaceId", "")
    is_uk = (marketplace_id == "A1F83G8C2ARO7P")  # UK marketplaceId from your dropdown

    log.info(f"is_uk={is_uk} marketplace_id={marketplace_id}")

    try:
        while True:
            params = {"shipmentId": shipment_id, "pageSize": 20}
            if next_token:
                params["paginationToken"] = next_token

            resp = api.get(
                f"inbound/fba/2024-03-20/inboundPlans/{plan_id}/transportationOptions",
                params=params,
            )
            for opt in resp.get("transportationOptions", []):
                option_count += 1
                sm = opt.get("shippingMode")
                ss = opt.get("shippingSolution")

                carrier_raw = opt.get("carrier")

                carrier_alpha = None
                carrier_name = None

                if isinstance(carrier_raw, dict):
                    carrier_alpha = carrier_raw.get("alphaCode") or carrier_raw.get("AlphaCode")
                    carrier_name  = carrier_raw.get("name") or carrier_raw.get("Name")
                elif isinstance(carrier_raw, str):
                    carrier_name = carrier_raw.strip()

                if sm != "GROUND_SMALL_PARCEL":
                    continue
                name_u = (carrier_name or '').strip().upper()
                alpha_u = (carrier_alpha or '').strip().upper()
                is_ups = alpha_u in {'UPS', 'UPSN', 'UPSI'} or name_u == 'UPS' or name_u.startswith('UPS ') or 'UNITED PARCEL SERVICE' in name_u
                if ss == 'USE_YOUR_OWN_CARRIER':
                    own_parcels += 1
                    own_ups = own_ups or is_ups
                if ss == 'AMAZON_PARTNERED_CARRIER':
                    partnered_parcels += 1

                if is_uk:
                    is_dpd = ("DPD" in name_u) or (alpha_u in {"DPD", "PARLN"})
                    if ss == "USE_YOUR_OWN_CARRIER" and is_dpd:
                        return jsonify(opt), 200
                    continue


                # Non-UK: ONLY partnered UPS
                if ss == "AMAZON_PARTNERED_CARRIER" and is_ups:
                    return jsonify(opt), 200

            next_token = (resp.get("pagination") or {}).get("nextToken")
            if not next_token:
                expected = 'own-carrier DPD' if is_uk else 'Amazon-partnered UPS'
                message = f'Amazon returned {option_count} transport options, but no {expected} parcel option for this shipment.'
                if own_ups and not is_uk:
                    message += ' Its UPS options require booking UPS yourself; they are not Amazon-partnered quotes.'
                message += ' Retry this step to request fresh quotes for this existing plan. If Seller Central offers the required service, you can complete transport there.'
                log.warning('No preferred transport for plan=%s shipment=%s: total=%s partnered_parcels=%s own_parcels=%s own_ups=%s',
                            plan_id, shipment_id, option_count, partnered_parcels, own_parcels, own_ups)
                return jsonify({'error': message, 'code': 'PREFERRED_TRANSPORT_UNAVAILABLE',
                                'transportSummary': {'total': option_count, 'partneredParcels': partnered_parcels,
                                                     'ownCarrierParcels': own_parcels, 'ownCarrierUps': own_ups}}), 409
            if next_token in seen_tokens or len(seen_tokens) >= 99:
                return jsonify({'error': 'Amazon transport pagination did not finish. Retry to retrieve all options.',
                                'code': 'TRANSPORT_PAGINATION_INCOMPLETE'}), 502
            seen_tokens.add(next_token)

    except HTTPError as he:
        err = he.response.json().get("errors", [{}])[0].get("message", he.response.text)
        log.error(f"HTTPError listing transportation options: {err}")
        return jsonify({"error": err}), he.response.status_code or 500

    except Exception:
        log.exception("Unexpected error in list_transportation_options")
        return jsonify({"error": "Internal server error"}), 500


@ship_bp.route('/api/inbound/fba/2024-03-20/inboundPlans/<plan_id>/shipments/<shipment_id>/deliveryWindowOptions', methods=['GET'])
@log_route
def list_delivery_window_options(plan_id, shipment_id):
    api = current_app.amazon_api

    try:
        resp = api.get(f'inbound/fba/2024-03-20/inboundPlans/{plan_id}/shipments/{shipment_id}/deliveryWindowOptions',
            params={"paginationToken": request.args["paginationToken"]}
            if request.args.get("paginationToken") else None,
        )
        return jsonify(resp), 200
    except HTTPError as he:
        # Extract and log SP‑API errors
        try:
            err = he.response.json().get('errors', [{}])[0].get('message', he.response.text)
        except Exception:
            err = str(he)
        log.error(
            f'Error generating delivery window options for plan={plan_id}: {err}'
        )
        return jsonify({'error': err}), he.response.status_code or 500

    except Exception:
        log.exception(
            f'Unexpected error in generate_transportation_options for plan={plan_id}'
        )
        return jsonify({'error': 'Internal server error'}), 500


@ship_bp.route(
    '/api/inbound/fba/2024-03-20/operations/<operationId>',
    methods=['GET']
)
def get_inbound_operation_status(operationId):
    api = current_app.amazon_api
    try:
        resp = api.get(f'inbound/fba/2024-03-20/operations/{operationId}')
        if isinstance(resp, dict):
            resp["operationId"] = operationId
        return jsonify(resp), 200

    except HTTPError as he:
        try:
            err = he.response.json().get('errors', [{}])[0].get('message', he.response.text)
        except Exception:
            err = he.response.text or str(he)
        log.error(f'Error checking operation status for {operationId}: {err}')
        return jsonify({'error': err}), he.response.status_code or 500

    except Exception:
        log.exception(f'Unexpected error checking operation status for {operationId}')
        return jsonify({'error': 'Internal server error'}), 500


@ship_bp.route('/api/inbound-plan/<plan_id>/placement-options/<option_id>/confirmation', methods=['POST'])
@log_route
def confirm_placement_option(plan_id, option_id):
    """
    Confirm the chosen packing option for this inbound plan.
    Returns the confirmed packingGroups array (so you can pull out the packingGroupId).
    """
    try:
        resp = current_app.amazon_api.post(
            f'inbound/fba/2024-03-20/inboundPlans/{plan_id}/placementOptions/{option_id}/confirmation',
            json_data={}
        )
        return jsonify(resp), 200

    except HTTPError as he:
        # try extracting a nice error message
        try:
            err_json = he.response.json()
            msg = err_json.get('errors', [{}])[0].get('message', he.response.text)
        except Exception:
            msg = he.response.text or str(he)
        log.error(f'Error confirming packing option {option_id} for plan {plan_id}: {msg}')
        return jsonify({'error': msg}), he.response.status_code or 500

    except Exception:
        log.exception(f'Unexpected error in confirm_packing_option for plan={plan_id}, option={option_id}')
        return jsonify({'error': 'Internal server error'}), 500


@ship_bp.route('/api/inbound/fba/2024-03-20/inboundPlans/<plan_id>/transportationOptions/confirmation', methods=['POST'])
@log_route
def confirm_transportation_option(plan_id):
    """
    Confirm the chosen packing option for this inbound plan.
    Returns the confirmed packingGroups array (so you can pull out the packingGroupId).
    """
    payload = request.get_json(force=True)
    log.info(f"Payload confirm Transportation: {payload}")

    try:
        resp = current_app.amazon_api.post(
            f'inbound/fba/2024-03-20/inboundPlans/{plan_id}/transportationOptions/confirmation',
            json_data=payload
        )
        return jsonify(resp), 200

    except HTTPError as he:
        # try extracting a nice error message
        try:
            err_json = he.response.json()
            msg = err_json.get('errors', [{}])[0].get('message', he.response.text)
        except Exception:
            msg = he.response.text or str(he)
        log.error(f'Error confirming transportation options for plan {plan_id}: {msg}')
        return jsonify({'error': msg}), he.response.status_code or 500

    except Exception:
        log.exception(f'Unexpected error in confirm_packing_option for plan={plan_id}')
        return jsonify({'error': 'Internal server error'}), 500

@ship_bp.route('/api/inbound/fba/2024-03-20/inboundPlans/<plan_id>/shipments/<shipment_id>/deliveryWindowOptions/<delivery_window_option_id>/confirmation', methods=['POST'])
@log_route
def confirm_delivery_window_option(plan_id, shipment_id, delivery_window_option_id):
    """
    Confirm the chosen packing option for this inbound plan.
    Returns the confirmed packingGroups array (so you can pull out the packingGroupId).
    """
    try:
        resp = current_app.amazon_api.post(
            f'inbound/fba/2024-03-20/inboundPlans/{plan_id}/shipments/{shipment_id}/deliveryWindowOptions/{delivery_window_option_id}/confirmation',
            json_data={}
        )
        return jsonify(resp), 200

    except HTTPError as he:
        # try extracting a nice error message
        try:
            err_json = he.response.json()
            msg = err_json.get('errors', [{}])[0].get('message', he.response.text)
        except Exception:
            msg = he.response.text or str(he)
        log.error(f'Error confirming transportation options for plan {plan_id}: {msg}')
        return jsonify({'error': msg}), he.response.status_code or 500

    except Exception:
        log.exception(f'Unexpected error in confirm_packing_option for plan={plan_id}')
        return jsonify({'error': 'Internal server error'}), 500

@ship_bp.route('/api/inbound-plan', methods=['POST'])
@log_route
def create_inbound_plan():
    """
    Create an FBA Inbound Plan (v2024-03-20).
    Expects JSON:
      {
        "destinationMarketplace": "A1PA6795UKMFR9",
        "prepOwner": SELLER,             # optional
        "labelOwner": "SELLER",        # optional
        "items": [
          {"msku": "MY-SKU-1", "quantity": 10},
          {"msku": "MY-SKU-2", "quantity": 5}
        ]
      }
    """
    address_name = "Importtoys"
    company_name = "IMPORTTOYS B.V."
    address_line1 = "Amperestraat 1"
    city = "Purmerend"
    postal_code = "1446TP"
    phone_number = "+31651405467"
    email = "contact-1@example.test"

    api = current_app.amazon_api
    data = request.get_json(force=True)

    marketplace = data.get('destinationMarketplace')
    items = data.get('items', [])
    if not marketplace:
        return jsonify({'error': 'Missing destinationMarketplace field'}), 400
    if not isinstance(items, list) or not items:
        return jsonify({'error': 'items must be a non-empty list'}), 400

    label_owner = data.get('labelOwner', 'SELLER')

    # Legacy caller defaults are replaced with Amazon's current per-SKU owners
    # before the plan is submitted.
    requested_prep_owner = data.get('prepOwner')
    prep_owner_first = requested_prep_owner if requested_prep_owner else "NONE"

    def _extract_spapi_error_text(obj) -> str:
        # Accept dict responses or raw strings
        if isinstance(obj, str):
            return obj
        if not isinstance(obj, dict):
            return str(obj)

        # Common SP-API error locations
        errs = obj.get("errors") or []
        if errs and isinstance(errs, list) and isinstance(errs[0], dict):
            return (errs[0].get("message") or "") + " " + (errs[0].get("details") or "")

        # Operations problems (inbound often returns these)
        probs = obj.get("operationProblems") or obj.get("operation", {}).get("operationProblems") or []
        if probs and isinstance(probs, list) and isinstance(probs[0], dict):
            return (probs[0].get("message") or "") + " " + (probs[0].get("details") or "")

        return str(obj)

    def build_payload(prep_owner_value: str) -> dict:
        plan_items = []
        for idx, it in enumerate(items):
            sku = it.get('msku')
            qty = it.get('quantity')
            if not sku or not isinstance(qty, int) or qty < 1:
                raise ValueError(f'Invalid item at index {idx}: need "msku" and positive int "quantity"')
            plan_items.append({
                'msku': sku,
                'quantity': qty,
                'prepOwner': prep_owner_value,
                'labelOwner': label_owner
            })

        source_address = {
            "name": address_name,
            "companyName": company_name,
            "addressLine1": address_line1,
            "city": city,
            "postalCode": postal_code,
            "countryCode": "NL",
            "phoneNumber": phone_number,
            "email": email
        }

        plan_name = f"FBA Plan {datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')} UTC"

        return {
            "name": plan_name,
            "sourceAddress": source_address,
            "destinationMarketplaces": [marketplace],
            "items": plan_items
        }

    create_started = False
    try:
        payload = build_payload(prep_owner_first)
        details = {}
        skus = [it['msku'] for it in payload['items']]
        for offset in range(0, len(skus), 100):
            response = _get_prep_details(marketplace, skus[offset:offset + 100])
            if response.get('errors'):
                return jsonify({'error': _extract_spapi_error_text(response), 'noMutation': True}), 400
            details.update({d['msku']: d for d in response.get('mskuPrepDetails', [])})
        constraints = {'NONE_ONLY': ['NONE'], 'SELLER_ONLY': ['SELLER'], 'AMAZON_ONLY': ['AMAZON']}
        item_owners = {}
        for item in payload['items']:
            sku = item['msku']
            if sku not in details:
                return jsonify({'error': f'Amazon returned no preparation requirements for {sku}. Retry to fetch them again.', 'noMutation': True}), 409
            detail = details[sku]
            prep_constraint = detail.get('prepOwnerConstraint')
            label_constraint = detail.get('labelOwnerConstraint')
            if any(c and c not in constraints for c in (prep_constraint, label_constraint)):
                return jsonify({'error': f'Unknown Amazon ownership requirement for {sku}.', 'noMutation': True}), 409
            prep_allowed = constraints.get(prep_constraint, ['SELLER', 'AMAZON'])
            label_allowed = constraints.get(label_constraint, ['SELLER', 'AMAZON'])
            if detail.get('allOwnersConstraint') == 'MUST_MATCH':
                common = [owner for owner in prep_allowed if owner in label_allowed]
                if not common:
                    return jsonify({'error': f'Conflicting Amazon ownership requirements for {sku}.', 'noMutation': True}), 409
                item['prepOwner'] = item['labelOwner'] = common[0]
            else:
                item['prepOwner'] = prep_allowed[0]
                item['labelOwner'] = label_allowed[0]
            item_owners[sku] = {'prepOwner': item['prepOwner'], 'labelOwner': item['labelOwner']}

        def do_post(p):
            return api.post('inbound/fba/2024-03-20/inboundPlans', json_data=p)

        create_started = True
        plan_response = do_post(payload)

        # Let the page resolve prep and await the resulting operation before
        # retrying. Retrying here raced Amazon's asynchronous prep update.
        if isinstance(plan_response, dict) and _has_problem(plan_response, "FBA_INB_0182"):
            if not plan_response.get("operationId"):
                return jsonify({"error": "FBA_INB_0182: " + _extract_spapi_error_text(plan_response)}), 400

        if isinstance(plan_response, dict) and plan_response.get('errors') and not plan_response.get('operationId'):
            return jsonify({'error': _extract_spapi_error_text(plan_response)}), 400

        if isinstance(plan_response, dict):
            plan_response = {**plan_response, 'itemOwners': item_owners}
        return jsonify(plan_response), 200


    except ValueError as ve:
        return jsonify({'error': str(ve)}), 400

    except HTTPError as he:
        try:
            err_json = he.response.json()
            msg = err_json.get('errors', [{}])[0].get('message', he.response.text)
        except Exception:
            msg = he.response.text or str(he)
        log.error(f'Error creating inbound plan: {msg}')
        return jsonify({'error': msg, 'noMutation': not create_started}), he.response.status_code or 500

    except Exception:
        log.exception('Unexpected error creating inbound plan')
        return jsonify({'error': 'Internal server error', 'noMutation': not create_started}), 500


def _build_set_prep_payload(prep_get_resp: dict) -> dict:
    details = prep_get_resp.get("mskuPrepDetails") or []
    out = []

    for d in details:
        msku = d.get("msku")
        prep_types = d.get("prepTypes") or None
        prep_cat = d.get("prepCategory")

        # If Amazon returns no prepTypes, skip (nothing to set)
        if not msku or not prep_types:
            continue

        item = {
            "msku": msku,
            "prepTypes": ["ITEM_NO_PREP"],
            "prepCategory": "NONE",
        }

        out.append(item)

    return {"mskuPrepDetails": out}


if __name__ == "__main__":
    from app import app
    with app.app_context():
        print(listinboundPlans('wfb4ec8e0f-00c5-4f49-8e6d-ea063c878876'))
