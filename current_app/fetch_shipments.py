#!/usr/bin/env python3
import os
import json
import logging
from datetime import datetime, timedelta, timezone
import requests
from tenacity import retry, retry_if_exception, wait_exponential, stop_after_attempt
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

from db import fetch_all, fetch_one, execute_query
from inbound_worker_support import configure_fetch_logger, load_config

# ---------------- logging for this script only ----------------
APP_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.environ.get("FETCH_SHIPMENTS_LOG", os.path.join(APP_DIR, "fetch_shipments.log"))
os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)


logger = configure_fetch_logger(LOG_PATH)

# ---------------- config & API ----------------

CONFIG_PATH = os.path.join(os.path.dirname(__file__), 'config', 'amazon_creds.json')
config = load_config(CONFIG_PATH)


def is_retryable_request_error(exc):
    """Retry transient network/server failures, but not permanent 4xx responses."""
    response = getattr(exc, "response", None)
    if response is not None:
        return response.status_code == 429 or response.status_code >= 500
    return isinstance(exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout))

class AmazonAPI:
    BASE_URL = 'https://sellingpartnerapi-eu.amazon.com'
    TOKEN_URL = 'https://api.amazon.com/auth/o2/token'

    def __init__(self, client_id, client_secret, refresh_token, seller_id, timeout=30):
        logger.info('Initializing AmazonAPI instance')
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self.seller_id = seller_id
        self.access_token = None
        self.timeout = timeout

    def create_headers(self):
        if not self.access_token:
            logger.info('No access token; fetching new token...')
            self.access_token = self.get_access_token()
        return {
            'x-amz-access-token': self.access_token,
            'Content-Type': 'application/json'
        }

    def get_access_token(self):
        headers = {'Content-Type': 'application/x-www-form-urlencoded'}
        data = {
            'grant_type': 'refresh_token',
            'refresh_token': self.refresh_token,
            'client_id': self.client_id,
            'client_secret': self.client_secret,
        }
        try:
            resp = requests.post(self.TOKEN_URL, headers=headers, data=data)
            resp.raise_for_status()
            token = resp.json().get('access_token')
            if not token:
                raise ValueError('Access token not found in response')
            logger.info('Successfully retrieved new access token')
            return token
        except requests.exceptions.RequestException as e:
            logger.error(f'Failed to get access token: {e}')
            raise

    @retry(
        retry=retry_if_exception(is_retryable_request_error),
        wait=wait_exponential(multiplier=1, min=2, max=60),
        stop=stop_after_attempt(5),
        reraise=True,
    )
    def get(self, endpoint, params=None):
        url = f"{self.BASE_URL}/{endpoint}"
        headers = self.create_headers()
        try:
            resp = requests.get(url, headers=headers, params=params, timeout=self.timeout)
            if resp.status_code in (401, 403):
                logger.warning('Access token may be expired; refreshing and retrying...')
                self.access_token = self.get_access_token()
                headers = self.create_headers()
                resp = requests.get(url, headers=headers, params=params, timeout=self.timeout)
            resp.raise_for_status()
            return resp.json()
        except requests.exceptions.RequestException as e:
            logger.error(f'GET request to {url} failed: {e} (response: {getattr(resp, "text", "N/A")})')
            raise

amazon_api = AmazonAPI(
    client_id=os.environ.get('AMAZON_CLIENT_ID') or config.get('lwa_client_id'),
    client_secret=os.environ.get('AMAZON_CLIENT_SECRET') or config.get('lwa_client_secret'),
    refresh_token=os.environ.get('AMAZON_REFRESH_TOKEN') or config.get('refresh_token'),
    seller_id=os.environ.get('AMAZON_SELLER_ID_EUROPE') or config.get('seller_id_europe')
)

def save_shipment(shipment):
    shipment_name = shipment.get('shipmentName') or 'Unnamed Shipment (N/A)'
    shipment_status = shipment.get('shipmentStatus') or 'N/A'
    shipment_confirmation_id = shipment.get('shipmentConfirmationId')

    sql_shipment = '''
    INSERT INTO amazon_shipments
      (plan_id, shipment_id, shipment_name, shipment_confirmation_id,
       shipment_status, boxes, item, shipment_details)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
    ON DUPLICATE KEY UPDATE
      plan_id            = VALUES(plan_id),
      shipment_name      = VALUES(shipment_name),
      shipment_confirmation_id = VALUES(shipment_confirmation_id),
      shipment_status    = VALUES(shipment_status),
      boxes              = VALUES(boxes),
      item               = VALUES(item),
      shipment_details   = VALUES(shipment_details)
    '''
    data = (
        shipment.get('planId'),
        shipment.get('shipmentId'),
        shipment_name,
        shipment_confirmation_id,
        shipment_status,
        json.dumps(shipment.get('boxes', [])),
        json.dumps(shipment.get('item', {})),
        json.dumps(shipment.get('shipment_details', {}))
    )
    if execute_query(sql_shipment, data):
        logger.info(f"Shipment {shipment.get('shipmentId')} saved/updated.")
    else:
        logger.error(f"Error saving shipment {shipment.get('shipmentId')}")

    boxes = shipment.get('boxes', [])
    for box in boxes:
        boxId = box.get('boxId')
        if boxId:
            upsert_box_sql = '''
            INSERT IGNORE INTO shipment_boxes
              (shipment_confirmation_id, boxId)
            VALUES (%s, %s)
            '''
            if not execute_query(upsert_box_sql, (shipment_confirmation_id, boxId)):
                logger.error(f"Error upserting box {boxId} for shipment {shipment.get('shipmentId')}")

        for item in box.get('items', []):
            asin = item.get('asin') or ''
            msku = item.get('msku') or ''
            fnsku = item.get('fnsku') or ''
            if asin or msku or fnsku:
                upsert_item_sql = '''
                INSERT INTO shipment_items
                  (shipment_confirmation_id, ASIN, MSKU, FNSKU)
                VALUES (%s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                  ASIN = VALUES(ASIN),
                  MSKU = VALUES(MSKU),
                  FNSKU = VALUES(FNSKU)
                '''
                if not execute_query(upsert_item_sql, (shipment_confirmation_id, asin, msku, fnsku)):
                    logger.error(f"Error upserting item for shipment {shipment.get('shipmentId')}")

def shipment_exists(shipment_id):
    sql = 'SELECT 1 FROM amazon_shipments WHERE shipment_id = %s'
    return fetch_one(sql, (shipment_id,)) is not None

def _positive_env_int(name, default):
    try:
        return max(1, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        logger.warning("Invalid %s value; using %s", name, default)
        return default


def iter_recent_inbound_plans(api=amazon_api, lookback_days=None, max_pages=None):
    """Yield recently updated plans across Amazon's paginated response."""
    lookback_days = lookback_days or _positive_env_int("FETCH_SHIPMENTS_LOOKBACK_DAYS", 21)
    max_pages = max_pages or _positive_env_int("FETCH_SHIPMENTS_MAX_PAGES", 20)
    cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    next_token = None
    seen_tokens = set()

    for page_number in range(1, max_pages + 1):
        params = {
            "pageSize": 30,
            "sortBy": "LAST_UPDATED_TIME",
            "sortOrder": "DESC",
        }
        if next_token:
            params["paginationToken"] = next_token

        response = api.get("inbound/fba/2024-03-20/inboundPlans", params=params)
        plans = response.get("inboundPlans", []) or []
        reached_cutoff = False
        eligible_count = 0

        for plan in plans:
            timestamp = plan.get("lastUpdatedAt") or plan.get("createdAt")
            try:
                updated_at = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
            except (TypeError, ValueError):
                updated_at = None
            if updated_at and updated_at < cutoff:
                reached_cutoff = True
                continue
            eligible_count += 1
            yield plan

        logger.info(
            "Inbound plan page %s: received=%s eligible=%s cutoff=%s",
            page_number,
            len(plans),
            eligible_count,
            cutoff.date(),
        )

        next_token = (response.get("pagination") or {}).get("nextToken")
        if reached_cutoff or not next_token:
            return
        if next_token in seen_tokens:
            raise RuntimeError("Amazon returned a repeated inbound-plan pagination token")
        seen_tokens.add(next_token)

    logger.warning("Stopped inbound-plan pagination after %s pages", max_pages)


def _build_shipment_record(plan_id, shipment_id, api=amazon_api):
    shipment_details = api.get(
        f"inbound/fba/2024-03-20/inboundPlans/{plan_id}/shipments/{shipment_id}"
    )
    boxes_resp = api.get(
        f"inbound/fba/2024-03-20/inboundPlans/{plan_id}/shipments/{shipment_id}/boxes"
    )

    normalized = []
    for box in boxes_resp.get("boxes", []) or []:
        dimensions = box.get("dimensions") or {}
        weight = box.get("weight") or {}
        items = [
            {
                "msku": item.get("msku", ""),
                "quantity": item.get("quantity", 0),
                "asin": item.get("asin", ""),
                "fnsku": item.get("fnsku", ""),
            }
            for item in box.get("items", []) or []
        ]
        normalized.append({
            "dimensions": (
                f"{dimensions.get('length')}x{dimensions.get('width')}x{dimensions.get('height')} "
                f"({dimensions.get('unitOfMeasurement')})"
            ),
            "weight": f"{weight.get('value')} {weight.get('unit')}",
            "items": sorted(items, key=lambda item: (item["msku"], item["asin"], item["fnsku"])),
            "boxId": box.get("boxId"),
            "trackingId": box.get("trackingId"),
        })

    combined = {}
    for box in normalized:
        key = (
            box["dimensions"],
            box["weight"],
            tuple((item["msku"], item["quantity"], item["asin"], item["fnsku"]) for item in box["items"]),
        )
        if key in combined:
            combined[key]["count"] += 1
        else:
            combined[key] = {**box, "count": 1}

    return {
        "planId": plan_id,
        "shipmentId": shipment_id,
        "shipmentName": shipment_details.get("name"),
        "shipmentConfirmationId": shipment_details.get("shipmentConfirmationId", ""),
        "shipmentStatus": shipment_details.get("status"),
        "boxes": list(combined.values()),
        "item": {
            "selectedTransportationOptionId": shipment_details.get("selectedTransportationOptionId"),
            "amazonReferenceId": shipment_details.get("amazonReferenceId"),
            "destination": shipment_details.get("destination"),
            "dates": shipment_details.get("dates"),
            "source": shipment_details.get("source"),
            "placementOptionId": shipment_details.get("placementOptionId"),
        },
        "shipment_details": shipment_details,
    }


def check_and_insert_new_shipments(api=amazon_api, lookback_days=None, missing_only=False):
    stats = {"plans": 0, "shipments": 0, "existing": 0, "plan_errors": 0, "shipment_errors": 0}
    logger.info("Checking for new shipments...")

    try:
        plans = iter_recent_inbound_plans(api=api, lookback_days=lookback_days)
        for plan in plans:
            plan_id = plan.get("inboundPlanId")
            stats["plans"] += 1
            if not plan_id:
                stats["plan_errors"] += 1
                logger.error("Skipping inbound plan without inboundPlanId")
                continue

            try:
                details = api.get(f"inbound/fba/2024-03-20/inboundPlans/{plan_id}")
            except Exception as exc:
                stats["plan_errors"] += 1
                logger.error("Skipping inbound plan %s after API error: %s", plan_id, exc)
                continue

            for shipment in details.get("shipments", []) or []:
                shipment_id = shipment.get("shipmentId")
                if not shipment_id:
                    stats["shipment_errors"] += 1
                    logger.error("Skipping shipment without shipmentId in plan %s", plan_id)
                    continue
                if missing_only and shipment_exists(shipment_id):
                    stats["existing"] += 1
                    continue
                try:
                    save_shipment(_build_shipment_record(plan_id, shipment_id, api=api))
                    stats["shipments"] += 1
                except Exception as exc:
                    stats["shipment_errors"] += 1
                    logger.error(
                        "Skipping shipment %s in plan %s after API/save error: %s",
                        shipment_id,
                        plan_id,
                        exc,
                    )
    except Exception as exc:
        logger.error("Unable to continue listing inbound plans: %s", exc)

    logger.info(
        "Finished processing shipments: plans=%s shipments=%s existing=%s plan_errors=%s shipment_errors=%s",
        stats["plans"],
        stats["shipments"],
        stats["existing"],
        stats["plan_errors"],
        stats["shipment_errors"],
    )
    return stats


def find_shipment_id_by_confirmation_id(plan_id: str, shipment_confirmation_id: str) -> str | None:
    """
    Given a plan_id + shipment_confirmation_id, find the matching shipment_id by
    iterating shipments under the plan and checking their shipmentConfirmationId.
    """
    details = amazon_api.get(f'inbound/fba/2024-03-20/inboundPlans/{plan_id}')
    shipments = details.get('shipments', [])

    logger.info(f"Plan {plan_id} has {len(shipments)} shipments; searching for confirmation id {shipment_confirmation_id}")

    for s in shipments:
        shipment_id = s.get('shipmentId')
        if not shipment_id:
            continue

        sd = amazon_api.get(f'inbound/fba/2024-03-20/inboundPlans/{plan_id}/shipments/{shipment_id}')
        conf = sd.get('shipmentConfirmationId', '')

        if conf == shipment_confirmation_id:
            logger.info(f"Matched shipment_confirmation_id={shipment_confirmation_id} to shipment_id={shipment_id}")
            return shipment_id

    logger.warning(f"No shipment found in plan {plan_id} with shipment_confirmation_id={shipment_confirmation_id}")
    return None


def fetch_and_upsert_single_shipment(plan_id: str, shipment_id: str):
    """Fetch one shipment and its boxes, then upsert it idempotently."""
    logger.info("Manually fetching shipment %s from plan %s", shipment_id, plan_id)
    save_shipment(_build_shipment_record(plan_id, shipment_id))
    logger.info("Manual upsert completed for shipment_id=%s", shipment_id)


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description="Synchronize EU/UK FBA inbound shipments")
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=None,
        help="Override the recent-plan lookback window",
    )
    parser.add_argument(
        "--missing-only",
        action="store_true",
        help="Insert only shipment IDs that are absent from amazon_shipments",
    )
    args = parser.parse_args()

    from app import app  # imports app; fetch logger is restored immediately afterwards
    logger = configure_fetch_logger(LOG_PATH)
    with app.app_context():
        check_and_insert_new_shipments(
            lookback_days=args.lookback_days,
            missing_only=args.missing_only,
        )


# if __name__ == '__main__':
#     from app import app
#     logger = configure_fetch_logger(LOG_PATH)
#     with app.app_context():
#         plan_id = "wf4cb5c9ae-46db-45d3-857c-d1c31219facb"
#         shipment_confirmation_id = "FBA15LF2HWK4"

#         shipment_id = find_shipment_id_by_confirmation_id(plan_id, shipment_confirmation_id)
#         if shipment_id:
#             fetch_and_upsert_single_shipment(plan_id, shipment_id)
#         else:
#             logger.error("Cannot upsert: shipment_id not found for given confirmation id.")
