#!/usr/bin/env python3
import requests
import json
import mysql.connector
import logging
import re
import time
import random
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
from datetime import datetime, timedelta, timezone
from tenacity import retry, wait_exponential, stop_after_attempt, retry_if_exception_type, retry_if_exception
import argparse
import csv
import gzip
import io
from typing import Iterable, Dict, Optional, Tuple, List
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
REPO_ROOT = BASE_DIR.parents[1]
load_dotenv(REPO_ROOT / ".env", override=True)
load_dotenv(REPO_ROOT / "current_app" / ".env", override=True)

##############################################
#   Logging Setup
##############################################

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

##############################################
#   Database Connection
##############################################

def get_db_connection(
    host = os.getenv('DB_HOST'),
    user = os.getenv('DB_USER'),
    password = os.getenv('DB_PASSWORD'),
    database = os.getenv('DB_NAME'),
    port = int(os.getenv('DB_PORT', '3306'))
):
    logging.info(f"Attempting to connect to MySQL: host={host}, db={database}, port={port} with user={user}")
    try:
        connection = mysql.connector.connect(
            host=host,
            user=user,
            password=password,
            database=database,
            port=port
        )
        logging.info(f"Successfully connected to MySQL database '{database}' at {host}:{port}")
        return connection
    except mysql.connector.Error as err:
        logging.error(f"Error connecting to the database: {err}")
        raise

##############################################
#   Load Config (for Amazon Credentials)
##############################################

def load_config(file_path):
    logging.info(f"Loading config from {file_path}")
    with open(file_path, 'r', encoding="utf-8") as file:
        config_data = json.load(file)
    logging.info("Config loaded successfully")
    return config_data

OWN_SELLER_IDS = {
    (os.getenv("AMAZON_SELLER_ID_EUROPE") or "").strip(),
    (os.getenv("AMAZON_SELLER_ID_AMERICAS") or "").strip(),
    (os.getenv("AMAZON_SELLER_ID_AUSTRALIA") or "").strip(),
}

OWN_SELLER_IDS = {seller_id for seller_id in OWN_SELLER_IDS if seller_id}

def is_own_seller_id(seller_id: str) -> bool:
    return (seller_id or "").strip() in OWN_SELLER_IDS

##############################################
#   Amazon SP-API Utility Classes
##############################################

def _is_retryable_http_exc(exc: Exception) -> bool:
    # Tenacity will call this; return True to retry
    import requests
    from requests import HTTPError, ConnectionError, Timeout

    if isinstance(exc, (ConnectionError, Timeout)):
        return True

    if isinstance(exc, HTTPError) and exc.response is not None:
        code = exc.response.status_code
        # retry 429 (throttle) and server errors; also 408 Request Timeout
        return code == 429 or code == 408 or (500 <= code < 600)

    # our custom throttle exception is always retryable
    return isinstance(exc, Throttled)


class TokenBucketLimiter:
    def __init__(self, rate_per_sec: float = 1.0, capacity: int = 1):
        self.rate = float(rate_per_sec)
        self.capacity = max(1, int(capacity))
        self.tokens = float(self.capacity)
        self.last = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self):
        with self._lock:
            now = time.monotonic()
            elapsed = now - self.last
            self.last = now
            self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
            if self.tokens < 1.0:
                need = 1.0 - self.tokens
                sleep_for = need / self.rate
                time.sleep(sleep_for)
                self.tokens = 0.0  # consume after sleep below
            else:
                self.tokens -= 1.0


class Throttled(Exception):
    def __init__(self, retry_after=None, msg=""):
        super().__init__(msg)
        self.retry_after = retry_after

def _before_sleep_throttle(retry_state):
    # If we raised Throttled with a Retry-After, sleep exactly that (plus tiny jitter)
    exc = retry_state.outcome.exception() if retry_state.outcome else None
    if isinstance(exc, Throttled) and exc.retry_after:
        try:
            ra = float(exc.retry_after)
        except Exception:
            ra = 0.0
        sleep_for = max(0.0, ra) + random.uniform(0, 0.5)
        logging.warning("429 Retry-After=%s; sleeping %.2fs before retry...", exc.retry_after, sleep_for)
        time.sleep(sleep_for)


class AmazonAPI:
    TOKEN_URL = "https://api.amazon.com/auth/o2/token"

    def __init__(self, client_id, client_secret, refresh_token, seller_id, timeout=30, region="EU"):
        logging.info("Initializing AmazonAPI instance")

        region_norm = (region or "EU").strip().upper()
        if region_norm == "NA":
            self.BASE_URL = "https://sellingpartnerapi-na.amazon.com"
        else:
            self.BASE_URL = "https://sellingpartnerapi-eu.amazon.com"

        self.region = region_norm
        self.client_id = (client_id or "").strip().strip('"').strip("'")
        self.client_secret = (client_secret or "").strip().strip('"').strip("'")
        self.refresh_token = (refresh_token or "").strip().strip('"').strip("'")
        self.seller_id = (seller_id or "").strip().strip('"').strip("'")
        if self.seller_id and not is_own_seller_id(self.seller_id):
            raise RuntimeError(
                f"Configured seller_id={self.seller_id} is not one of our allowed seller IDs: {sorted(OWN_SELLER_IDS)}"
            )
        self.access_token = None
        self.timeout = timeout

        logging.info(
            "AmazonAPI initialized with seller_id=%s region=%s base_url=%s",
            self.seller_id,
            self.region,
            self.BASE_URL,
        )

        self._endpoint_limiters = {
            "fba/inventory/v1/summaries": TokenBucketLimiter(1.0, 1),
            "products/pricing/v0/price": TokenBucketLimiter(1.0, 1),
            "products/pricing/v0/listings": TokenBucketLimiter(1.0, 1),
            "catalog/2022-04-01/items": TokenBucketLimiter(1.0, 1),
            "sales/v1/orderMetrics": TokenBucketLimiter(1.0, 1),
            "products/fees/v0/listings": TokenBucketLimiter(1.0, 1),
            "reports/2021-06-30/reports": TokenBucketLimiter(0.5, 1),
            "reports/2021-06-30/documents": TokenBucketLimiter(0.5, 1),
        }
        self._default_limiter = TokenBucketLimiter(1.0, 1)

    def create_headers(self):
        if not self.access_token:
            logging.info("No access token found, fetching a new one.")
            self.access_token = self.get_access_token()
        return {
            "x-amz-access-token": self.access_token,
            "Content-Type": "application/json",
        }

    def get_access_token(self):
        logging.info("Attempting to retrieve new access token")
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        data = {
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }
        r = requests.post(self.TOKEN_URL, headers=headers, data=data, timeout=15)
        if r.status_code == 401:
            raise requests.HTTPError(
                "401 from LWA token endpoint; check client/secret/refresh_token",
                response=r
            )
        r.raise_for_status()
        token = r.json().get("access_token")
        if not token:
            raise ValueError("Access token not found in LWA response")
        logging.info("Access token successfully retrieved")
        return token

    @retry(
        retry=retry_if_exception(_is_retryable_http_exc),
        wait=wait_exponential(multiplier=1, min=2, max=60),
        stop=stop_after_attempt(8),
        reraise=True,
        before_sleep=_before_sleep_throttle,
    )
    def get(self, endpoint, params=None):
        logging.info("GET %s, params=%s", endpoint, params)
        return self._make_request(endpoint, method="GET", params=params)

    @retry(
        retry=retry_if_exception(_is_retryable_http_exc),
        wait=wait_exponential(multiplier=1, min=2, max=60),
        stop=stop_after_attempt(8),
        reraise=True,
        before_sleep=_before_sleep_throttle,
    )
    def post(self, endpoint, data=None):
        logging.info("POST %s, data=%s", endpoint, data)
        return self._make_request(endpoint, method="POST", data=data)

    def _limiter_for(self, endpoint_path: str) -> TokenBucketLimiter:
        for key, lim in self._endpoint_limiters.items():
            if endpoint_path.startswith(key):
                return lim
        return self._default_limiter

    def _rate_limited(self, endpoint_path: str):
        limiter = self._limiter_for(endpoint_path)
        limiter.acquire()

    def _make_request(self, endpoint, method="GET", params=None, data=None):
        url_path = endpoint.lstrip("/")
        url = f"{self.BASE_URL}/{url_path}"
        headers = self.create_headers()

        def do_request(hdrs):
            if method == "GET":
                return requests.get(url, headers=hdrs, params=params, timeout=self.timeout)
            return requests.post(url, headers=hdrs, json=data, timeout=self.timeout)

        self._rate_limited(url_path)
        r = do_request(headers)

        if r.status_code in (401, 403):
            logging.warning(
                "Unauthorized/Forbidden (%s). Refreshing access token and retrying once.",
                r.status_code
            )
            self.access_token = self.get_access_token()
            headers = self.create_headers()
            self._rate_limited(url_path)
            r = do_request(headers)

        if r.status_code == 429:
            ra = r.headers.get("Retry-After")
            logging.warning("429 from %s; Retry-After=%s", url, ra)
            raise Throttled(retry_after=ra, msg=f"429 {url}")

        if 500 <= r.status_code < 600:
            logging.warning("%s from %s; body=%s", r.status_code, url, r.text[:200])
            r.raise_for_status()

        r.raise_for_status()
        return r.json()

    @staticmethod
    def _chunks(seq, n):
        for i in range(0, len(seq), n):
            yield seq[i:i + n]

    def fetch_pricing_for_skus(self, skus, marketplace_id):
        out = {}
        for group in self._chunks([s for s in (skus or []) if s], 20):
            params = {"MarketplaceId": marketplace_id, "Skus": ",".join(group), "ItemType": "Sku"}
            js = self.get("products/pricing/v0/price", params=params)
            for item in (js.get("payload") or []):
                sku = item.get("SKU") or item.get("sellerSku")
                if sku:
                    out[sku] = item
            time.sleep(0.1)
        return out


    # ---------- Helpers ----------

    @staticmethod
    def _chunks(seq, n):
        for i in range(0, len(seq), n):
            yield seq[i:i + n]

    def fetch_pricing_for_skus(self, skus, marketplace_id):
        """
        Batch pricing: up to 20 SKUs per request (SP-API limit).
        Returns a dict keyed by SKU with the raw payload per item.
        """
        out = {}
        for group in self._chunks([s for s in (skus or []) if s], 20):
            params = {"MarketplaceId": marketplace_id, "Skus": ",".join(group), "ItemType": "Sku"}
            js = self.get("products/pricing/v0/price", params=params)  # retried smartly
            for item in (js.get("payload") or []):
                sku = item.get("SKU") or item.get("sellerSku")
                if sku:
                    out[sku] = item
            time.sleep(0.1)  # tiny pause to be gentle
        return out

COUNTRY_MARKETPLACES = {
    "Germany": ("DE", "A1PA6795UKMFR9", "EU"),
    "UK": ("UK", "A1F83G8C2ARO7P", "EU"),
    "France": ("FR", "A13V1IB3VIYZZH", "EU"),
    "Spain": ("ES", "A1RKKUPIHCS9HS", "EU"),
    "Italy": ("IT", "APJ6JRA9NG5V4", "EU"),
    "Belgium": ("BE", "AMEN7PMS3EDWL", "EU"),
    "Ireland": ("IE", "A28R8C7NBKEWEA", "EU"),
    "Netherlands": ("NL", "A1805IZSGTT6HS", "EU"),
    "Poland": ("PL", "A1C3SOZRARQ6R3", "EU"),
    "Sweden": ("SE", "A2NODRKZP88ZB9", "EU"),
    "Turkey": ("TR", "A33AVAJ2PDY3EV", "EU"),

    "United States": ("US", "ATVPDKIKX0DER", "NA"),
    "Canada": ("CA", "A2EUQ1WTGCTBG2", "NA"),
    "Mexico": ("MX", "A1AM78C64UM0Y8", "NA"),
    "Brazil": ("BR", "A2Q3Y263D00KWC", "NA"),
}

MARKETPLACE_CURRENCY = {
    "A1PA6795UKMFR9": "EUR",  # DE
    "A1F83G8C2ARO7P": "GBP",  # UK
    "A13V1IB3VIYZZH": "EUR",  # FR
    "A1RKKUPIHCS9HS": "EUR",  # ES
    "APJ6JRA9NG5V4": "EUR",   # IT
    "AMEN7PMS3EDWL": "EUR",   # BE
    "A28R8C7NBKEWEA": "EUR",  # IE
    "A1805IZSGTT6HS": "EUR",  # NL
    "A1C3SOZRARQ6R3": "PLN",  # PL
    "A2NODRKZP88ZB9": "SEK",  # SE
    "A33AVAJ2PDY3EV": "TRY",  # TR

    "ATVPDKIKX0DER": "USD",   # US
    "A2EUQ1WTGCTBG2": "CAD",  # CA
    "A1AM78C64UM0Y8": "MXN",  # MX
    "A2Q3Y263D00KWC": "BRL",  # BR
}

##############################################
#   Services for Fees, Inventory, Catalog, Pricing,
#   Listing Offers, Order Metrics
##############################################


class FeesService:
    def __init__(self, api_instance):
        logging.info("Initializing FeesService")
        self.api_instance = api_instance

    def get_fees_estimate_for_sku(
        self,
        sku: str,
        marketplace_id: str,
        price: float,
        currency_code: str
    ):
        body = {
            "FeesEstimateRequest": {
                "MarketplaceId": marketplace_id,
                "Identifier": f"request-{sku}",
                "IsAmazonFulfilled": True,
                "PriceToEstimateFees": {
                    "ListingPrice": {
                        "CurrencyCode": currency_code,
                        "Amount": price
                    }
                }
            }
        }
        return self.api_instance.post(
            f'products/fees/v0/listings/{sku}/feesEstimate',
            data=body
        )


class InventoryService:
    def __init__(self, api_instance):
        logging.info("Initializing InventoryService")
        self.api_instance = api_instance

    def get_inventory_summaries(self, marketplace_id):
        logging.info(f"Retrieving inventory summaries for marketplace_id={marketplace_id}")
        start_date = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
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

            response = self.api_instance.get('fba/inventory/v1/summaries', params=params)
            if not response or 'payload' not in response:
                logging.warning("No payload in inventory response or empty response.")
                break

            pagination = response.get('pagination', {})
            next_token = pagination.get('nextToken')

            # 1) Grab the returned summaries
            page_summaries = response['payload'].get('inventorySummaries', [])

            # 2) Filter them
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

        logging.info(f"Total pages of inventory summaries fetched: {len(all_summaries)}")
        return all_summaries


class CatalogService:
    def __init__(self, api_instance):
        logging.info("Initializing CatalogService")
        self.api_instance = api_instance

    def get_catalog_item(
        self,
        asin,
        marketplace_ids,
        included_data='summaries,dimensions,images,classifications',
        locale=None
    ):
        params = {
            'marketplaceIds': ','.join(marketplace_ids),
            'includedData': included_data,
            'sellerId': self.api_instance.seller_id
        }
        if locale:
            params['locale'] = locale
        return self.api_instance.get(f'catalog/2022-04-01/items/{asin}', params=params)

class PricingService:
    def __init__(self, api_instance):
        logging.info("Initializing PricingService")
        self.api_instance = api_instance

    def get_pricing(self, sku, marketplace_id):
        params = {
            'MarketplaceId': marketplace_id,
            'Skus': sku,
            'ItemType': 'Sku'
        }
        return self.api_instance.get('products/pricing/v0/price', params=params)

class ListingOffersService:
    def __init__(self, api_instance):
        logging.info("Initializing ListingOffersService")
        self.api_instance = api_instance

    def get_listing_offers(self, sku, marketplace_id):
        params = {
            'MarketplaceId': marketplace_id,
            'ItemCondition': 'New'
        }
        try:
            logging.info(f"Fetching listing offers for SKU = {sku}, MarketplaceId={marketplace_id}")
            return self.api_instance.get(f'products/pricing/v0/listings/{sku}/offers', params=params)
        except requests.exceptions.RequestException as e:
            if hasattr(e, 'response') and e.response is not None:
                response_data = e.response.json()
                errors = response_data.get("errors", [])
                if any(error.get("code") == "InvalidInput" and "invalid SKU" in error.get("message", "") for error in errors):
                    logging.warning(f"Invalid SKU for marketplace: {sku}. Skipping.")
                    return None
            logging.error(f"Error fetching listing offers for SKU = {sku}: {e}")
            raise

class OrderMetricsService:
    def __init__(self, api_instance):
        logging.info("Initializing OrderMetricsService")
        self.api_instance = api_instance

    def get_order_metrics(self, marketplace_id, interval, granularity, sku=None, asin=None):
        params = {
            'marketplaceIds': marketplace_id,
            'interval': interval,
            'granularity': granularity
        }
        if sku:
            params['sku'] = sku
        if asin:
            params['asin'] = asin
        return self.api_instance.get('sales/v1/orderMetrics', params=params)

def pick_skus_for_offers_refresh(db_connection, marketplace_id: str, limit: int, seller_id: str) -> dict[str, str]:
    sql = """
        SELECT s.seller_sku, s.asin
        FROM skus s
        LEFT JOIN inventory_am iam
          ON iam.sku_id = s.sku_id
        LEFT JOIN (
            SELECT sku_id, marketplace_id, MAX(last_updated) AS last_updated
            FROM offers
            WHERE marketplace_id = %s AND seller_id = %s
            GROUP BY sku_id, marketplace_id
        ) my
          ON my.sku_id = s.sku_id AND my.marketplace_id = s.marketplace_id
        WHERE s.marketplace_id = %s
          AND COALESCE(s.is_active, 1) = 1
          AND s.asin IS NOT NULL AND s.asin <> ''
          AND (
                COALESCE(iam.total_quantity, 0) > 0
                OR COALESCE(iam.inbound_quantity, 0) > 0
                OR EXISTS (
                    SELECT 1
                    FROM active_products pi
                    JOIN Inventory inv ON inv.inventory_item_id = pi.inventory_item_id
                    LEFT JOIN ProductInventory pinv ON pinv.idProductInfo = pi.idProductInfo
                    WHERE (pi.ASIN = s.asin OR pi.ASIN_US = s.asin)
                      AND (
                            COALESCE(inv.Importtoys, 0) <> 0
                            OR COALESCE(pinv.Amazon, 0) <> 0
                            OR COALESCE(pinv.GlobalUSA, 0) <> 0
                          )
                )
                OR EXISTS (
                    SELECT 1
                    FROM active_products pi
                    WHERE pi.ASIN = s.asin OR pi.ASIN_US = s.asin
                )
              )
        ORDER BY
          CASE
            WHEN COALESCE(iam.total_quantity, 0) > 0 OR COALESCE(iam.inbound_quantity, 0) > 0 THEN 0
            WHEN EXISTS (
                SELECT 1
                FROM active_products pi
                JOIN Inventory inv ON inv.inventory_item_id = pi.inventory_item_id
                LEFT JOIN ProductInventory pinv ON pinv.idProductInfo = pi.idProductInfo
                WHERE (pi.ASIN = s.asin OR pi.ASIN_US = s.asin)
                  AND (
                        COALESCE(inv.Importtoys, 0) <> 0
                        OR COALESCE(pinv.Amazon, 0) <> 0
                        OR COALESCE(pinv.GlobalUSA, 0) <> 0
                      )
            ) THEN 1
            WHEN EXISTS (
                SELECT 1
                FROM active_products pi
                WHERE pi.ASIN = s.asin OR pi.ASIN_US = s.asin
            ) THEN 2
            ELSE 3
          END ASC,
          COALESCE(my.last_updated, '1970-01-01') ASC
        LIMIT %s;
    """
    with db_connection.cursor(dictionary=True) as cur:
        cur.execute(sql, (marketplace_id, seller_id, marketplace_id, limit))
        rows = cur.fetchall()
    return {r["seller_sku"]: (r.get("asin") or "") for r in rows}

def pick_skus_for_fees_refresh(db_connection, marketplace_id: str, limit: int, seller_id: str) -> dict[str, dict]:
    sql = """
        SELECT s.seller_sku, s.asin, my.listing_price
        FROM skus s
        LEFT JOIN inventory_am iam
          ON iam.sku_id = s.sku_id
        JOIN (
            SELECT o1.sku_id, o1.marketplace_id, o1.listing_price, o1.last_updated
            FROM offers o1
            JOIN (
                SELECT sku_id, marketplace_id, MAX(last_updated) AS last_updated
                FROM offers
                WHERE marketplace_id = %s AND seller_id = %s
                GROUP BY sku_id, marketplace_id
            ) mx
              ON mx.sku_id = o1.sku_id
             AND mx.marketplace_id = o1.marketplace_id
             AND mx.last_updated = o1.last_updated
            WHERE o1.seller_id = %s
        ) my
          ON my.sku_id = s.sku_id AND my.marketplace_id = s.marketplace_id
        LEFT JOIN fees_estimates f
          ON f.sku_id = s.sku_id AND f.marketplace_id = s.marketplace_id
        WHERE s.marketplace_id = %s
          AND COALESCE(s.is_active, 1) = 1
          AND s.asin IS NOT NULL AND s.asin <> ''
          AND my.listing_price > 0
          AND (
                COALESCE(iam.total_quantity, 0) > 0
                OR COALESCE(iam.inbound_quantity, 0) > 0
                OR EXISTS (
                    SELECT 1
                    FROM active_products pi
                    JOIN Inventory inv ON inv.inventory_item_id = pi.inventory_item_id
                    LEFT JOIN ProductInventory pinv ON pinv.idProductInfo = pi.idProductInfo
                    WHERE (pi.ASIN = s.asin OR pi.ASIN_US = s.asin)
                      AND (
                            COALESCE(inv.Importtoys, 0) <> 0
                            OR COALESCE(pinv.Amazon, 0) <> 0
                            OR COALESCE(pinv.GlobalUSA, 0) <> 0
                          )
                )
                OR EXISTS (
                    SELECT 1
                    FROM active_products pi
                    WHERE pi.ASIN = s.asin OR pi.ASIN_US = s.asin
                )
              )
          AND (
                f.sku_id IS NULL
                OR f.listing_price <> my.listing_price
                OR COALESCE(f.updated_at, '1970-01-01') < (NOW() - INTERVAL 1 DAY)
              )
        ORDER BY
          CASE
            WHEN COALESCE(iam.total_quantity, 0) > 0 OR COALESCE(iam.inbound_quantity, 0) > 0 THEN 0
            WHEN EXISTS (
                SELECT 1
                FROM active_products pi
                JOIN Inventory inv ON inv.inventory_item_id = pi.inventory_item_id
                LEFT JOIN ProductInventory pinv ON pinv.idProductInfo = pi.idProductInfo
                WHERE (pi.ASIN = s.asin OR pi.ASIN_US = s.asin)
                  AND (
                        COALESCE(inv.Importtoys, 0) <> 0
                        OR COALESCE(pinv.Amazon, 0) <> 0
                        OR COALESCE(pinv.GlobalUSA, 0) <> 0
                      )
            ) THEN 1
            WHEN EXISTS (
                SELECT 1
                FROM active_products pi
                WHERE pi.ASIN = s.asin OR pi.ASIN_US = s.asin
            ) THEN 2
            ELSE 3
          END ASC,
          COALESCE(f.updated_at, '1970-01-01') ASC
        LIMIT %s;
    """
    with db_connection.cursor(dictionary=True) as cur:
        cur.execute(sql, (marketplace_id, seller_id, seller_id, marketplace_id, limit))
        rows = cur.fetchall()

    return {
        r["seller_sku"]: {
            "asin": (r.get("asin") or ""),
            "price": float(r.get("listing_price") or 0.0),
        }
        for r in rows
    }


##############################################
#   Local DB "Find SKUs" Logic
##############################################

def get_skus_from_amazon_data_db(connection, marketplace_id):
    """
    Returns a list of seller_sku from 'skus' table in AmazonData DB
    for the specified marketplace_id.
    """
    logging.info(f"Getting SKUs from DB for marketplace_id={marketplace_id}")
    query = """
        SELECT seller_sku
        FROM skus
        WHERE marketplace_id = %s
    """
    try:
        with connection.cursor(dictionary=True) as cur:
            cur.execute(query, (marketplace_id,))
            rows = cur.fetchall()
            sku_list = [row['seller_sku'] for row in rows]
            logging.info(f"Retrieved {len(sku_list)} SKUs from DB for marketplace_id={marketplace_id}")
            return sku_list
    except mysql.connector.Error as e:
        logging.error(f"Error retrieving skus from AmazonData: {e}")
        return []

def get_existing_sku_asin_map(connection, marketplace_id):
    """
    Returns a dict {sku: asin} from the skus table for the specified marketplace_id.
    """
    logging.info(f"Fetching all existing SKUs + ASIN from DB for marketplace_id={marketplace_id}")
    query = """
        SELECT seller_sku, asin
        FROM skus
        WHERE marketplace_id = %s
        ORDER BY COALESCE(enriched_at, '1970-01-01') ASC
    """
    sku_asin_map = {}
    try:
        with connection.cursor(dictionary=True) as cur:
            cur.execute(query, (marketplace_id,))
            rows = cur.fetchall()
            for row in rows:
                sku_asin_map[row["seller_sku"]] = row["asin"]
    except mysql.connector.Error as e:
        logging.error(f"Error retrieving SKUs from DB: {e}")

    logging.info(f"Fetched {len(sku_asin_map)} existing SKUs from DB.")
    return sku_asin_map

def get_unique_asins_from_productinfo_with_inventory(connection, limit: int = 5000) -> list[str]:
    """
    Return DISTINCT ASINs from active_products
    but only for products that have inventory in Inventory.Importtoys.
    """

    sql = """
        SELECT DISTINCT p.ASIN
        FROM active_products p
        JOIN Inventory i
            ON i.inventory_item_id = p.inventory_item_id
        WHERE
            p.ASIN IS NOT NULL
            AND p.ASIN <> ''
            AND COALESCE(i.Importtoys, 0) > 0
        LIMIT %s
    """

    with connection.cursor(dictionary=True) as cur:
        cur.execute(sql, (limit,))
        rows = cur.fetchall()

    return [r["ASIN"].strip() for r in rows if r.get("ASIN")]

def find_new_skus(api_instance, marketplace_name, marketplace_id, db_connection):
    """
    Compare DB SKUs with the FBA Inventory SKUs; return the difference as "new" SKUs.
    """
    logging.info(f"Finding new SKUs for marketplace {marketplace_name} ({marketplace_id})")

    # Get DB SKUs
    db_skus = get_skus_from_amazon_data_db(db_connection, marketplace_id)
    if db_skus is None:
        logging.error(f"Could not retrieve SKUs from the database for {marketplace_name}")
        return []

    # Get Inventory SKUs
    inv_service = InventoryService(api_instance)
    all_inventory_summaries = inv_service.get_inventory_summaries(marketplace_id)
    flattened_inventory = [item for page in all_inventory_summaries for item in page]
    inventory_skus = [x.get('sellerSku') for x in flattened_inventory]

    # Identify new SKUs
    new_skus = set(inventory_skus) - set(db_skus)
    logging.info(f"Found {len(new_skus)} new SKUs for marketplace {marketplace_name}")
    return list(new_skus)

##############################################
#   Insert/Upsert Functions
##############################################

def upsert_catalog(
    connection,
    asin,
    marketplace_id,
    item_name,
    brand,
    adult_product,
    browse_node_id=None,
    browse_node_name=None,
    browse_node_path=None,
    length=None,
    length_unit=None,
    width=None,
    width_unit=None,
    height=None,
    height_unit=None,
    weight=None,
    weight_unit=None
):
    sql = """
        INSERT INTO catalog (
            asin,
            marketplace_id,
            item_name,
            brand,
            adult_product,
            browse_node_id,
            browse_node_name,
            browse_node_path,
            item_length,
            length_unit,
            item_width,
            width_unit,
            item_height,
            height_unit,
            item_weight,
            weight_unit,
            last_refreshed,
            is_active
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), 1)
        ON DUPLICATE KEY UPDATE
            item_name         = VALUES(item_name),
            brand             = VALUES(brand),
            adult_product     = VALUES(adult_product),
            browse_node_id    = VALUES(browse_node_id),
            browse_node_name  = VALUES(browse_node_name),
            browse_node_path  = VALUES(browse_node_path),
            item_length       = VALUES(item_length),
            length_unit       = VALUES(length_unit),
            item_width        = VALUES(item_width),
            width_unit        = VALUES(width_unit),
            item_height       = VALUES(item_height),
            height_unit       = VALUES(height_unit),
            item_weight       = VALUES(item_weight),
            weight_unit       = VALUES(weight_unit),
            last_refreshed    = NOW(),
            is_active         = 1
    """

    with connection.cursor() as cur:
        cur.execute(sql, (
            asin,
            marketplace_id,
            item_name,
            brand,
            1 if adult_product else 0,
            browse_node_id,
            browse_node_name,
            browse_node_path,
            length,
            length_unit,
            width,
            width_unit,
            height,
            height_unit,
            weight,
            weight_unit
        ))
    connection.commit()

def mark_catalog_inactive(connection, marketplace_id: str):
    sql = "UPDATE catalog SET is_active = 0 WHERE marketplace_id = %s"
    with connection.cursor() as cur:
        cur.execute(sql, (marketplace_id,))
    connection.commit()

def mark_skus_inactive(connection, marketplace_id: str):
    sql = "UPDATE skus SET is_active = 0 WHERE marketplace_id = %s"
    with connection.cursor() as cur:
        cur.execute(sql, (marketplace_id,))
    connection.commit()

def upsert_sku_report(connection, seller_sku, asin, marketplace_id, item_condition='New'):
    """
    Report discovery upsert:
      - updates report_updated_at
      - does NOT touch enriched_at
      - does NOT overwrite ASIN with blank
      - marks SKUs found in reports as active
    """
    sql_insert = """
    INSERT INTO skus (
        seller_sku, asin, marketplace_id, item_condition, is_active, report_updated_at
    )
    VALUES (%s, %s, %s, %s, 1, CURRENT_TIMESTAMP)
    ON DUPLICATE KEY UPDATE
        asin = COALESCE(NULLIF(VALUES(asin), ''), asin),
        item_condition = VALUES(item_condition),
        is_active = 1,
        report_updated_at = CURRENT_TIMESTAMP
    """
    with connection.cursor() as cur:
        cur.execute(sql_insert, (seller_sku, asin, marketplace_id, item_condition))
        connection.commit()

        if cur.lastrowid:
            return cur.lastrowid

        cur.execute("""
            SELECT sku_id
            FROM skus
            WHERE seller_sku=%s AND marketplace_id=%s
            LIMIT 1
        """, (seller_sku, marketplace_id))
        row = cur.fetchone()
        return row[0] if row else None


def upsert_sku(connection, seller_sku, asin, marketplace_id, item_condition='New'):
    sql_insert = """
    INSERT INTO skus (
        seller_sku, asin, marketplace_id, item_condition, is_active
    )
    VALUES (%s, %s, %s, %s, 1)
    ON DUPLICATE KEY UPDATE
        asin = COALESCE(NULLIF(VALUES(asin), ''), asin),
        item_condition = VALUES(item_condition),
        is_active = 1,
        enriched_at = CURRENT_TIMESTAMP,
        updated_at = CURRENT_TIMESTAMP
    """
    with connection.cursor() as cur:
        cur.execute(sql_insert, (seller_sku, asin, marketplace_id, item_condition))
        connection.commit()

        if cur.lastrowid:
            return cur.lastrowid
        else:
            sql_sel = """
              SELECT sku_id FROM skus
              WHERE seller_sku=%s AND marketplace_id=%s
              LIMIT 1
            """
            cur.execute(sql_sel, (seller_sku, marketplace_id))
            row = cur.fetchone()
            return row[0] if row else None

def insert_inventory(connection, sku_id, total_quantity, inbound_quantity, condition_note='NewItem'):
    sql = """
    INSERT INTO inventory_am (
        sku_id,
        total_quantity,
        inbound_quantity,
        last_updated_time,
        condition_note
    )
    VALUES (%s, %s, %s, NOW(), %s)
    ON DUPLICATE KEY UPDATE
        total_quantity = VALUES(total_quantity),
        inbound_quantity = VALUES(inbound_quantity),
        last_updated_time = VALUES(last_updated_time)
    """
    with connection.cursor() as cur:
        cur.execute(sql, (sku_id, total_quantity, inbound_quantity, condition_note))
    connection.commit()

def insert_offer(
    connection,
    sku_id,
    fulfillment_channel,
    offer_condition,
    landed_price,
    listing_price,
    shipping_price,
    is_buy_box,
    is_prime,
    marketplace_id,
    currency_code,
    seller_id
):
    seller_id = (seller_id or "").strip()

    if not is_own_seller_id(seller_id):
        logging.warning(
            "Blocked insert_offer for non-own seller_id=%s sku_id=%s marketplace_id=%s",
            seller_id,
            sku_id,
            marketplace_id
        )
        return False

    sql = """
    INSERT INTO offers (
        sku_id,
        fulfillment_channel,
        offer_condition,
        landed_price,
        listing_price,
        shipping_price,
        is_buy_box,
        is_prime,
        marketplace_id,
        currency_code,
        seller_id,
        last_updated
    )
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
    """

    with connection.cursor() as cur:
        cur.execute(sql, (
            sku_id,
            fulfillment_channel,
            offer_condition,
            landed_price,
            listing_price,
            shipping_price,
            1 if is_buy_box else 0,
            1 if is_prime else 0,
            marketplace_id,
            currency_code,
            seller_id
        ))

    connection.commit()
    return True

def insert_order_metric(
    connection,
    sku_id,
    metric_date,
    unit_count,
    order_item_count,
    order_count,
    total_sales,
    currency_code
):
    sql = """
    INSERT INTO order_metrics (
        sku_id,
        metric_date,
        unit_count,
        order_item_count,
        order_count,
        total_sales,
        currency_code
    )
    VALUES (%s, %s, %s, %s, %s, %s, %s)
    ON DUPLICATE KEY UPDATE
        unit_count = VALUES(unit_count),
        order_item_count = VALUES(order_item_count),
        order_count = VALUES(order_count),
        total_sales = VALUES(total_sales),
        currency_code = VALUES(currency_code)
    """
    with connection.cursor() as cur:
        cur.execute(sql, (
            sku_id,
            metric_date,
            unit_count,
            order_item_count,
            order_count,
            total_sales,
            currency_code
        ))
    connection.commit()

##############################################
#   Insert Logic for Catalog, Inventory, Offers,
#   Order Metrics, Fees
##############################################

def process_fees_estimate_single_table(connection, fees_response, sku_id):
    logging.info("Full fees response:\n%s", json.dumps(fees_response, indent=2))
    payload = fees_response.get("payload", {})
    result = payload.get("FeesEstimateResult", {})
    status = result.get("Status", "")
    if status != "Success":
        logging.warning(f"Fees estimate status not 'Success': {status}")
        return

    fees_iden = result.get("FeesEstimateIdentifier", {})
    marketplace_id = fees_iden.get("MarketplaceId", "")

    listing_price = fees_iden.get("PriceToEstimateFees", {}) \
                             .get("ListingPrice", {}) \
                             .get("Amount", 0.0)

    fees_est = result.get("FeesEstimate", {})
    fee_details_list = fees_est.get("FeeDetailList", [])
    currency_code = "EUR"
    fba_fees_amount = 0.0
    referral_fee_amount = 0.0

    for fee_detail in fee_details_list:
        fee_type = fee_detail.get("FeeType", "")
        if fee_type == "FBAFees":
            final = fee_detail.get("FinalFee") or {}
            fba_fees_amount = float(final.get("Amount") or 0.0)
            currency_code = final.get("CurrencyCode") or currency_code
        elif fee_type == "ReferralFee":
            final = fee_detail.get("FinalFee") or {}
            referral_fee_amount = float(final.get("Amount") or 0.0)
            currency_code = final.get("CurrencyCode") or currency_code


    sql = """
        INSERT INTO fees_estimates (
            sku_id,
            marketplace_id,
            listing_price,
            currency_code,
            fba_fees,
            referral_fee,
            updated_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, NOW()) AS new_row
        ON DUPLICATE KEY UPDATE
            listing_price  = new_row.listing_price,
            currency_code  = new_row.currency_code,
            fba_fees       = new_row.fba_fees,
            referral_fee   = new_row.referral_fee,
            updated_at     = NOW()
    """
    with connection.cursor() as cur:
        cur.execute(sql, (
            sku_id,
            marketplace_id,
            listing_price,
            currency_code,
            fba_fees_amount,
            referral_fee_amount
        ))
        rows_affected = cur.rowcount

        # Now grab any server-side warnings/info
        cur.execute("SHOW WARNINGS")
        warnings = cur.fetchall()  # list of tuples: (Level, Code, Message)

        logging.info(
            "SQL upsert completed — rows affected: %d; warnings: %s",
            rows_affected,
            warnings
        )

    connection.commit()

def build_classification_path(node: dict) -> str:
    """
    Builds full path from Amazon classification node with parent chain.
    Example:
    Toys & Games > Hobbies > Model Building > Pre-Built & Diecast Models > Scaled Models
    """
    parts = []
    cur = node or {}

    while cur:
        name = (cur.get("displayName") or "").strip()
        if name:
            parts.append(name)
        cur = cur.get("parent") or {}

    parts.reverse()
    return " > ".join(parts)

def process_catalog_data(connection, catalog_data_list: list):
    for catalog_item in catalog_data_list:
        asin = catalog_item.get("asin", "")
        summaries = catalog_item.get("summaries", [])
        dimensions = catalog_item.get("dimensions", [])
        classifications_by_market = catalog_item.get("classifications", [])

        for summ in summaries:
            mkt_id = summ.get("marketplaceId", "")
            item_name = summ.get("itemName", "Unknown")
            brand = summ.get("brand", "Unknown")
            adult_prod = summ.get("adultProduct", False)

            browse = summ.get("browseClassification", {}) or {}
            browse_node_id = browse.get("classificationId")
            browse_node_name = browse.get("displayName")
            browse_node_path = None

            # Find matching marketplace classifications block
            market_classes = []
            for cls_block in classifications_by_market:
                if cls_block.get("marketplaceId") == mkt_id:
                    market_classes = cls_block.get("classifications", []) or []
                    break

            # Find the exact selected classification object so we can build full path
            if browse_node_id and market_classes:
                for cls in market_classes:
                    if str(cls.get("classificationId")) == str(browse_node_id):
                        browse_node_path = build_classification_path(cls)
                        break

            # Fallback if Amazon gave browse node name but full classification list did not match
            if not browse_node_path and browse_node_name:
                browse_node_path = browse_node_name

            length = width = height = weight = None
            length_unit = width_unit = height_unit = weight_unit = None

            for dim in dimensions:
                if dim.get("marketplaceId") != mkt_id:
                    continue

                item = dim.get("item", {}) or {}

                length = item.get("length", {}).get("value")
                length_unit = item.get("length", {}).get("unit")

                width = item.get("width", {}).get("value")
                width_unit = item.get("width", {}).get("unit")

                height = item.get("height", {}).get("value")
                height_unit = item.get("height", {}).get("unit")

                weight = item.get("weight", {}).get("value")
                weight_unit = item.get("weight", {}).get("unit")
                break

            upsert_catalog(
                connection,
                asin=asin,
                marketplace_id=mkt_id,
                item_name=item_name,
                brand=brand,
                adult_product=adult_prod,
                browse_node_id=browse_node_id,
                browse_node_name=browse_node_name,
                browse_node_path=browse_node_path,
                length=length,
                length_unit=length_unit,
                width=width,
                width_unit=width_unit,
                height=height,
                height_unit=height_unit,
                weight=weight,
                weight_unit=weight_unit
            )


def process_inventory_summaries(connection, inventory_summary_list, marketplace_id):
    for summary_obj in inventory_summary_list:
        asin = summary_obj.get("asin", "")
        seller_sku = summary_obj.get("sellerSku", "")
        condition = summary_obj.get("condition", "NewItem")

        inventory_details = summary_obj.get("inventoryDetails", {})
        total_qty = inventory_details.get("fulfillableQuantity", 0)
        inbound_qty = (
            inventory_details.get("inboundWorkingQuantity", 0)
            + inventory_details.get("inboundShippedQuantity", 0)
            + inventory_details.get("inboundReceivingQuantity", 0)
        )

        sku_id = upsert_sku(
            connection,
            seller_sku=seller_sku,
            asin=asin,
            marketplace_id=marketplace_id,
            item_condition=condition
        )
        if not sku_id:
            logging.error(f"Failed to upsert SKU for seller_sku = {seller_sku}")
            continue

        insert_inventory(
            connection=connection,
            sku_id=sku_id,
            total_quantity=total_qty,
            inbound_quantity=inbound_qty,
            condition_note=condition
        )

def process_listing_offers(connection, listing_offers_data):
    """
    For each SKU’s offer payload:
      1) Upsert the SKU to get sku_id.
      2) DELETE old offers only for our own seller IDs.
      3) INSERT only offers where SellerId is one of our own seller IDs.
    """
    for offers_result in listing_offers_data:
        payload = offers_result.get("payload", {})
        sku_str = payload.get("SKU", "")
        mkt_id = payload.get("marketplaceId", "")
        currency_code = MARKETPLACE_CURRENCY.get(mkt_id, "EUR")

        sku_id = upsert_sku(
            connection,
            seller_sku=sku_str,
            asin="",
            marketplace_id=mkt_id,
            item_condition="New"
        )

        if not sku_id:
            logging.error(f"Failed to upsert SKU {sku_str} on {mkt_id}; skipping offers.")
            continue

        own_seller_ids = list(OWN_SELLER_IDS)

        if not own_seller_ids:
            logging.error("OWN_SELLER_IDS is empty. Refusing to process offers.")
            continue

        placeholders = ",".join(["%s"] * len(own_seller_ids))

        with connection.cursor() as cur:
            delete_sql = f"""
                DELETE FROM offers
                WHERE sku_id = %s
                  AND marketplace_id = %s
                  AND seller_id IN ({placeholders})
            """

            cur.execute(delete_sql, (sku_id, mkt_id, *own_seller_ids))
            connection.commit()

        inserted_count = 0
        skipped_count = 0

        for off in payload.get("Offers", []):
            offer_seller_id = (off.get("SellerId") or "").strip()

            if not is_own_seller_id(offer_seller_id):
                skipped_count += 1
                continue

            listing_price = off.get("ListingPrice", {}).get("Amount", 0.0)
            shipping_price = off.get("Shipping", {}).get("Amount", 0.0)
            landed_price = listing_price + shipping_price

            inserted = insert_offer(
                connection,
                sku_id=sku_id,
                fulfillment_channel=off.get("FulfillmentChannel", ""),
                offer_condition=off.get("ItemCondition", "New"),
                landed_price=landed_price,
                listing_price=listing_price,
                shipping_price=shipping_price,
                is_buy_box=off.get("IsBuyBoxWinner", False),
                is_prime=off.get("PrimeInformation", {}).get("IsPrime", False),
                marketplace_id=mkt_id,
                currency_code=currency_code,
                seller_id=offer_seller_id
            )

            if inserted:
                inserted_count += 1

        logging.info(
            "Offers processed for sku_id=%s marketplace_id=%s: inserted own=%s, skipped other sellers=%s",
            sku_id,
            mkt_id,
            inserted_count,
            skipped_count
        )


def process_pricing_data(connection, pricing_data_list: list, seller_id: str):
    for pricing_entry in pricing_data_list:
        payloads = pricing_entry.get("payload", [])
        for payload in payloads:
            seller_sku = payload.get("SellerSKU", "")
            product = payload.get("Product", {})
            identifiers = product.get("Identifiers", {})
            sku_identifier = identifiers.get("SKUIdentifier", {})
            marketplace_id = sku_identifier.get("MarketplaceId", "")
            asin = identifiers.get("MarketplaceASIN", {}).get("ASIN", "")

            offers = product.get("Offers", [])
            if not offers:
                logging.warning(f"No Offers found in pricing data for SKU = {seller_sku}")
                continue

            buying_price = offers[0].get("BuyingPrice", {})
            listing_price = buying_price.get("ListingPrice", {}).get("Amount", 0.0)
            landed_price = buying_price.get("LandedPrice", {}).get("Amount", 0.0)
            shipping_price = buying_price.get("Shipping", {}).get("Amount", 0.0)
            currency_code = buying_price.get("ListingPrice", {}).get("CurrencyCode", "EUR")

            sku_id = upsert_sku(
                connection,
                seller_sku=seller_sku,
                asin=asin,
                marketplace_id=marketplace_id,
                item_condition="New"
            )
            if not sku_id:
                logging.error(f"Failed to upsert SKU for seller_sku = {seller_sku} in pricing data")
                continue

            insert_offer(
                connection,
                sku_id=sku_id,
                fulfillment_channel=buying_price.get("FulfillmentChannel", "Merchant"),
                offer_condition=offers[0].get("ItemCondition", "New"),
                landed_price=landed_price,
                listing_price=listing_price,
                shipping_price=shipping_price,
                is_buy_box=False,
                is_prime=True,
                marketplace_id=marketplace_id,
                currency_code=currency_code,
                seller_id=seller_id
            )

def process_order_metrics(connection, order_metrics_list, marketplace_id):
    for metric_block in order_metrics_list:
        for metric in metric_block.get("payload", []):
            interval = metric.get("interval", "")
            try:
                metric_date = interval.split("T")[0]
            except Exception:
                logging.error(f"Bad interval format: {interval}")
                continue

            sku = metric.get("sellerSku", "")
            if not sku:
                logging.error(f"No sellerSku in metric: {metric}")
                continue

            sku_id = upsert_sku(
                connection,
                seller_sku=sku,
                asin="",
                marketplace_id=marketplace_id,
                item_condition="New"
            )
            if not sku_id:
                logging.error(f"Failed upserting SKU {sku} for metrics")
                continue

            insert_order_metric(
                connection,
                sku_id=sku_id,
                metric_date=metric_date,
                unit_count=metric.get("unitCount", 0),
                order_item_count=metric.get("orderItemCount", 0),
                order_count=metric.get("orderCount", 0),
                total_sales=metric.get("totalSales", {}).get("amount", 0.0),
                currency_code=MARKETPLACE_CURRENCY.get(marketplace_id, "EUR")
            )
###############################################
#       Listing reports
###############################################

class ReportsService:
    """
    Reports API v2021-06-30 workflow:
      1) createReport
      2) poll getReport until processingStatus == DONE
      3) getReportDocument -> download URL (possibly gzipped)
    """
    def __init__(self, api_instance):
        self.api = api_instance

    def create_report(self, report_type: str, marketplace_ids: List[str], report_options: Optional[dict] = None) -> str:
        body = {
            "reportType": report_type,
            "marketplaceIds": marketplace_ids,
        }
        if report_options:
            body["reportOptions"] = report_options
        resp = self.api.post("reports/2021-06-30/reports", data=body)
        report_id = (resp or {}).get("reportId")
        if not report_id:
            raise RuntimeError(f"createReport returned no reportId: {resp}")
        return report_id

    def get_report(self, report_id: str) -> dict:
        return self.api.get(f"reports/2021-06-30/reports/{report_id}")

    def wait_report_done(self, report_id: str, max_wait_seconds: int = 900, poll_every_seconds: int = 5) -> dict:
        waited = 0
        while waited <= max_wait_seconds:
            r = self.get_report(report_id) or {}
            status = r.get("processingStatus")
            if status == "DONE":
                return r
            if status in ("CANCELLED", "FATAL"):
                raise RuntimeError(f"Report {report_id} failed with status={status}: {r}")
            time.sleep(poll_every_seconds)
            waited += poll_every_seconds
        raise TimeoutError(f"Report {report_id} did not reach DONE within {max_wait_seconds}s")

    def get_report_document(self, report_document_id: str) -> dict:
        return self.api.get(f"reports/2021-06-30/documents/{report_document_id}")

    def download_report_bytes(self, url: str) -> bytes:
        # NOTE: reportDocument download is a pre-signed URL; do NOT send SP-API auth headers.
        r = requests.get(url, timeout=120)
        r.raise_for_status()
        return r.content

    def download_and_decode_document(self, report_document_id: str) -> str:
        doc = self.get_report_document(report_document_id) or {}
        url = doc.get("url")
        if not url:
            raise RuntimeError(f"getReportDocument returned no url: {doc}")

        raw = self.download_report_bytes(url)

        # Amazon may indicate GZIP in the document metadata.
        # Some accounts get plain TSV even if compressionAlgorithm missing.
        algo = (doc.get("compressionAlgorithm") or "").upper()
        if algo == "GZIP":
            raw = gzip.decompress(raw)

        # Reports are typically UTF-8; fallback to latin-1 if needed.
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("latin-1", errors="replace")


def _parse_tsv(text: str) -> Iterable[Dict[str, str]]:
    # Normalize newlines; handle huge files efficiently
    buf = io.StringIO(text)
    reader = csv.DictReader(buf, delimiter="\t")
    for row in reader:
        # DictReader can return None keys if header is weird; ignore those
        row = {k: (v or "").strip() for k, v in row.items() if k}
        if row:
            yield row


def _extract_sku_asin_from_listings_row(row: Dict[str, str]) -> Tuple[str, str]:
    normalized = {str(k).strip().lower(): (v or "").strip() for k, v in row.items() if k}

    sku = (
        normalized.get("seller-sku")
        or normalized.get("seller_sku")
        or normalized.get("sku")
        or normalized.get("sellersku")
        or ""
    ).strip()

    asin = next((normalized[key] for key in ("asin1", "asin", "asin 1", "asin-1")
                 if re.fullmatch(r"[A-Z0-9]{10}", normalized.get(key, ""))), "")
    # product-id can be UPC/EAN; only use an explicitly typed ASIN or ISBN-10.
    if not asin:
        product_id = (normalized.get("product-id") or normalized.get("product_id")
                      or normalized.get("product id") or "")
        product_type = (normalized.get("product-id-type") or normalized.get("product_id_type")
                        or normalized.get("product id type") or "").upper()
        if product_type in ("1", "ASIN") and re.fullmatch(r"[A-Z0-9]{10}", product_id):
            asin = product_id
        elif product_type in ("2", "ISBN") and re.fullmatch(r"[0-9]{9}[0-9X]", product_id):
            checksum = sum((10 - i) * (10 if char == "X" else int(char))
                           for i, char in enumerate(product_id))
            if checksum % 11 == 0:
                asin = product_id

    return sku, asin


def discover_and_upsert_skus_from_reports(
    api_instance,
    db_connection,
    marketplace_id: str,
    include_all: bool = True,
    include_inactive: bool = True,
    include_stranded: bool = True,
) -> int:
    reports = ReportsService(api_instance)

    report_types = []
    if include_all:
        report_types.append("GET_MERCHANT_LISTINGS_ALL_DATA")
    if include_inactive:
        report_types.append("GET_MERCHANT_LISTINGS_INACTIVE_DATA")
    if include_stranded:
        report_types.append("GET_STRANDED_INVENTORY_UI_DATA")

    seen = set()
    upserted = 0

    for rt in report_types:
        report_id = reports.create_report(rt, [marketplace_id])
        meta = reports.wait_report_done(report_id)
        doc_id = meta.get("reportDocumentId")
        if not doc_id:
            raise RuntimeError(f"Report {report_id} DONE but no reportDocumentId: {meta}")

        tsv = reports.download_and_decode_document(doc_id)
        rows = list(_parse_tsv(tsv))

        if rt == "GET_MERCHANT_LISTINGS_ALL_DATA":
            mark_skus_inactive(db_connection, marketplace_id)
            logging.info("Marked existing SKUs inactive before applying all-listings report for marketplace=%s", marketplace_id)

        for row in rows:
            sku, asin = _extract_sku_asin_from_listings_row(row)
            if not sku:
                continue

            if not asin:
                # Keep a known mapping active when the report supplies only a barcode.
                # Never insert that barcode or guess an ASIN for a new SKU.
                with db_connection.cursor() as cur:
                    cur.execute("SELECT asin FROM skus WHERE seller_sku=%s AND marketplace_id=%s",
                                (sku, marketplace_id))
                    existing = cur.fetchone()
                if existing and re.fullmatch(r"[A-Z0-9]{10}", existing[0] or ""):
                    asin = existing[0]
                else:
                    logging.warning("Skipping listing without a valid ASIN: marketplace=%s sku=%s",
                                    marketplace_id, sku)
                    continue

            # Keep your existing “used/garbage listing” filters:
            if sku.startswith("amzn.gr.") or sku.startswith("Amazon.Found."):
                continue
            if re.match(r"^B0[A-Z0-9]{8,}$", sku):
                continue

            key = (marketplace_id, sku)
            if key in seen:
                continue
            seen.add(key)

            # NOTE: you already use upsert_sku() elsewhere
            sku_id = upsert_sku_report(
                connection=db_connection,
                seller_sku=sku,
                asin=asin,
                marketplace_id=marketplace_id,
                item_condition="New",
            )
            if sku_id:
                upserted += 1

    return upserted



##############################################
#   fetch_sku_data: Use ASIN from Inventory or DB
##############################################

def recent_active_skus_from_inventory(api_instance, marketplace_id, candidate_skus: list) -> set:
    """
    Return SKUs that appear 'active' in the last 30 days inventory snapshot:
    >0 fulfillable OR inbound (working/shipped/receiving).
    Only returns those that are also in `candidate_skus` to keep it tight.
    """
    inv_service = InventoryService(api_instance)
    pages = inv_service.get_inventory_summaries(marketplace_id)
    flat = [item for page in pages for item in page]

    cand = set(candidate_skus)
    active = set()
    for inv in flat:
        sku = inv.get("sellerSku")
        if not sku or sku not in cand:
            continue
        d = inv.get("inventoryDetails", {}) or {}
        qty = (d.get("fulfillableQuantity", 0) or 0)
        inbound = (d.get("inboundWorkingQuantity", 0) or 0) + (d.get("inboundShippedQuantity", 0) or 0) + (d.get("inboundReceivingQuantity", 0) or 0)
        if qty > 0 or inbound > 0:
            active.add(sku)
    return active


def fetch_sku_data(api_instance, sku_to_asin_map, marketplace_id, do_catalog=True, do_offers=True, do_metrics=True, do_fees=True):
    """
    Fetch data for SKUs with:
    - Batched pricing (20 SKUs/request) reused for fees & gating metrics.
    - Order metrics only for 'active' SKUs (stock/inbound) or with non-zero price.
    - Gentle parallelism (4 workers) for per-SKU calls, with per-endpoint rate limits.
    """
    catalog_service = CatalogService(api_instance) if do_catalog else None
    offers_service = ListingOffersService(api_instance) if do_offers else None
    order_metrics_service = OrderMetricsService(api_instance) if do_metrics else None
    fees_service = FeesService(api_instance) if do_fees else None

    all_catalog_data = []
    all_pricing_data = []
    all_listing_offers = []
    all_order_metrics = []
    all_fees_estimates = []

    skus = list(sku_to_asin_map.keys())

    def get_asin(sku: str) -> str:
        v = sku_to_asin_map.get(sku)
        if isinstance(v, dict):
            return (v.get("asin") or "")
        return (v or "")

    def get_db_price(sku: str) -> float:
        v = sku_to_asin_map.get(sku)
        if isinstance(v, dict):
            try:
                return float(v.get("price") or 0.0)
            except Exception:
                return 0.0
        return 0.0

    pricing_map = {}

    need_pricing = do_offers or do_metrics  # fees-only does NOT need pricing
    if need_pricing:
        pricing_map = api_instance.fetch_pricing_for_skus(skus, marketplace_id)

    def get_my_listing_price(sku: str) -> float:
        # Prefer DB price when running fees-only (or if pricing API had no offer)
        dbp = get_db_price(sku)
        if not need_pricing:
            return dbp

        item = pricing_map.get(sku) or {}
        product = (item.get("Product") or {})
        offers = (product.get("Offers") or [])
        if offers:
            buying = offers[0].get("BuyingPrice", {}) or {}
            p = (buying.get("ListingPrice", {}) or {}).get("Amount", 0.0) or 0.0
            try:
                p = float(p)
            except Exception:
                p = 0.0
            if p > 0:
                return p

        return dbp

    # --- Active SKUs from inventory snapshot (last 30d) ---
    active_by_inventory = set()
    if do_metrics:
        active_by_inventory = recent_active_skus_from_inventory(api_instance, marketplace_id, skus)

    # Worker to fetch per-SKU pieces (catalog, offers, metrics-if-active, fees-if-priced)
    def _work_one(sku: str):
        asin = get_asin(sku)
        out = {
            "catalog": None,
            "offers": None,
            "order_metrics": None,
            "fees": None,  # tuple (fees_response, sku) or None
        }

        # (A) Catalog
        if do_catalog:
            try:
                if asin:
                    cat_item = catalog_service.get_catalog_item(asin, [marketplace_id])
                    if cat_item:
                        out["catalog"] = cat_item
            except Exception as e:
                logging.error(f"Error fetching catalog data for ASIN={asin}: {e}")

        # (B) Offers
        if do_offers:
            try:
                lo = offers_service.get_listing_offers(sku, marketplace_id)
                if lo:
                    out["offers"] = lo
            except Exception as e:
                logging.error(f"Error fetching listing offers for SKU = {sku}: {e}")

        # (C) Order Metrics (only if active/priced)
        if do_metrics:
            try:
                my_price = get_my_listing_price(sku)
                if (sku in active_by_inventory) or (my_price > 0):
                    interval = f"{(datetime.now(timezone.utc) - timedelta(days=30)).isoformat()}--{datetime.now(timezone.utc).isoformat()}"
                    om = order_metrics_service.get_order_metrics(marketplace_id, interval, "Day", sku=sku)
                    if om:
                        for metric_item in om.get("payload", []):
                            metric_item["sellerSku"] = sku
                        out["order_metrics"] = om
                else:
                    logging.info(f"Skipping order metrics for SKU={sku}: no recent stock/inbound and no price.")
            except Exception as e:
                logging.error(f"Error fetching order metrics for SKU = {sku}: {e}")

        # (D) Fees (only if price > 0)
        if do_fees:
            try:
                my_price = get_my_listing_price(sku)
                if my_price > 0:
                    fr = fees_service.get_fees_estimate_for_sku(
                        sku=sku,
                        marketplace_id=marketplace_id,
                        price=my_price,
                        currency_code=MARKETPLACE_CURRENCY.get(marketplace_id, "EUR")
                    )
                    if fr:
                        out["fees"] = (fr, sku)
                else:
                    logging.info(f"Skipping fees for SKU = {sku}, zero or missing price.")
            except Exception as e:
                logging.error(f"Error fetching fees for SKU = {sku}: {e}")

        return out

    # --- Run per-SKU work in a small pool ---
    max_workers = 4  # gentle parallelism
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futures = {ex.submit(_work_one, sku): sku for sku in skus}
        for fut in as_completed(futures):
            res = fut.result()
            if res.get("catalog"):
                all_catalog_data.append(res["catalog"])
            if res.get("offers"):
                all_listing_offers.append(res["offers"])
            if res.get("order_metrics"):
                all_order_metrics.append(res["order_metrics"])
            if res.get("fees"):
                all_fees_estimates.append(res["fees"])

    return {
        "catalog_data": all_catalog_data,
        "pricing_data": all_pricing_data,
        "listing_offers": all_listing_offers,
        "order_metrics": all_order_metrics,
        "fees_estimates": all_fees_estimates
    }


def process_fetched_data(
    db_connection,
    fetched_data,
    sku_to_asin_map,
    marketplace_id,
    seller_id
):
    """
    Central method that takes the fetched_data dict from `fetch_sku_data()`
    and inserts/updates everything in MySQL.
    """
    # Catalog
    if fetched_data["catalog_data"]:
        process_catalog_data(db_connection, fetched_data["catalog_data"])

    # Listing Offers
    if fetched_data["listing_offers"]:
        process_listing_offers(db_connection, fetched_data["listing_offers"])

    # Pricing
    if fetched_data["pricing_data"]:
        process_pricing_data(db_connection, fetched_data["pricing_data"], seller_id)

    # Order Metrics
    if fetched_data["order_metrics"]:
        process_order_metrics(db_connection, fetched_data["order_metrics"], marketplace_id)

    # Fees
    if fetched_data["fees_estimates"]:
        def _asin_for(s: str) -> str:
            v = sku_to_asin_map.get(s, "")
            if isinstance(v, dict):
                return (v.get("asin") or "")
            return (v or "")

        for (fees_resp, sku) in fetched_data["fees_estimates"]:
            sku_id = upsert_sku(
                connection=db_connection,
                seller_sku=sku,
                asin=_asin_for(sku),
                marketplace_id=marketplace_id,
                item_condition="New"
            )
            if sku_id:
                process_fees_estimate_single_table(db_connection, fees_resp, sku_id)


##############################################
#   Insert New SKUs
##############################################

def process_new_skus_and_insert(api_instance, marketplace_name, marketplace_id, db_connection, limit_new_skus=50):
    """
    1) Find new SKUs (compare DB with inventory).
    2) Insert baseline inventory data for them.
    3) Fetch data (Catalog, Pricing, etc.).
    4) Insert into DB.
    """
    logging.info(f"Processing new SKUs for marketplace {marketplace_name} ({marketplace_id})")
    new_skus = find_new_skus(api_instance, marketplace_name, marketplace_id, db_connection)
    if not new_skus:
        logging.info(f"No new SKUs found for {marketplace_name}")
        return

    # Limit
    limited_skus = new_skus[:limit_new_skus]
    logging.info(f"Limiting new SKUs to {len(limited_skus)} from total {len(new_skus)}.")

    # Grab all inventory again just so we can map SKU->ASIN
    inv_service = InventoryService(api_instance)
    all_inventory_summaries = inv_service.get_inventory_summaries(marketplace_id)
    flattened_summaries = [item for page in all_inventory_summaries for item in page]

    sku_to_asin_map = {}
    filtered_inventory = []
    for record in flattened_summaries:
        sku = record.get("sellerSku")
        if sku in limited_skus:
            filtered_inventory.append(record)
            asin = record.get("asin", "")
            sku_to_asin_map[sku] = asin

    # Insert baseline inventory rows
    process_inventory_summaries(db_connection, filtered_inventory, marketplace_id)

    # Fetch data
    fetched_data = fetch_sku_data(api_instance, sku_to_asin_map, marketplace_id)
    process_fetched_data(
        db_connection=db_connection,
        fetched_data=fetched_data,
        sku_to_asin_map=sku_to_asin_map,
        marketplace_id=marketplace_id,
        seller_id=api_instance.seller_id
    )
    logging.info("Done inserting new SKUs data.")

##############################################
#   Update Existing SKUs in Batches
##############################################

def process_existing_skus_in_batches(api_instance, marketplace_id, db_connection, batch_size=200):
    """
    1) Retrieve all existing SKUs (and their ASIN) from the DB.
    2) Split them into batches of `batch_size`.
    3) For each batch, fetch from Amazon and update DB.
    """
    logging.info("Updating existing SKUs in batches.")
    sku_asin_map = get_existing_sku_asin_map(db_connection, marketplace_id)
    all_skus = list(sku_asin_map.keys())
    logging.info(f"Found {len(all_skus)} existing SKUs to update.")

    # Break into batches
    for i in range(0, len(all_skus), batch_size):
        batch_skus = all_skus[i : i + batch_size]
        batch_map = {sku: sku_asin_map[sku] for sku in batch_skus}
        logging.info(f"Processing batch {i//batch_size + 1} with {len(batch_skus)} SKUs.")
        fetched_data = fetch_sku_data(api_instance, batch_map, marketplace_id)
        process_fetched_data(
            db_connection=db_connection,
            fetched_data=fetched_data,
            sku_to_asin_map=batch_map,
            marketplace_id=marketplace_id,
            seller_id=api_instance.seller_id
        )
        logging.info(f"Finished batch {i//batch_size + 1}.")

    logging.info("Done updating existing SKUs in batches.")

##############################################
#   Update a Single SKU (Call from Flask)
##############################################

def update_single_sku(api_instance, marketplace_id, db_connection, single_sku):
    """
    1) Look up `single_sku` in DB for its ASIN.
    2) If not found, optionally try to fetch from Inventory or handle error.
    3) Fetch data from Amazon. Insert/Update in DB.
    """
    logging.info(f"Updating single SKU = {single_sku}")
    query = """
        SELECT asin FROM skus
        WHERE seller_sku = %s AND marketplace_id = %s
        LIMIT 1
    """
    with db_connection.cursor(dictionary=True) as cur:
        cur.execute(query, (single_sku, marketplace_id))
        row = cur.fetchone()

    if row:
        asin = row["asin"]
        logging.info(f"Found single SKU in DB, ASIN={asin}. Fetching updates from Amazon.")
        sku_to_asin_map = {single_sku: asin}
    else:
        logging.warning(f"SKU={single_sku} not found in DB. Attempting to get from Inventory.")
        # Attempt to find it in Amazon inventory
        inv_service = InventoryService(api_instance)
        all_inventory_summaries = inv_service.get_inventory_summaries(marketplace_id)
        flattened = [item for page in all_inventory_summaries for item in page]
        asin = None
        for item in flattened:
            if item.get("sellerSku") == single_sku:
                asin = item.get("asin", "")
                # Insert baseline inventory row
                process_inventory_summaries(db_connection, [item], marketplace_id)
                break
        if asin is None:
            logging.error(f"SKU={single_sku} not found in Amazon inventory either. Aborting.")
            return
        sku_to_asin_map = {single_sku: asin}

    # Now fetch & process
    fetched_data = fetch_sku_data(api_instance, sku_to_asin_map, marketplace_id)
    process_fetched_data(
        db_connection=db_connection,
        fetched_data=fetched_data,
        sku_to_asin_map=sku_to_asin_map,
        marketplace_id=marketplace_id,
        seller_id=api_instance.seller_id
    )
    logging.info(f"Done updating single SKU={single_sku}.")

def log_progress(processed: int, total: int, last_logged_pct: int) -> int:
    if total == 0:
        return last_logged_pct

    pct = int((processed / total) * 100)

    if pct > last_logged_pct:
        logging.info("Catalog refresh progress: %d%% (%d/%d)", pct, processed, total)
        return pct

    return last_logged_pct

def refresh_catalog_for_productinfo_asins(api_instance, db_connection, marketplace_id: str, limit: int = 5000):
    mark_catalog_inactive(db_connection, marketplace_id)
    asins = get_unique_asins_from_productinfo_with_inventory(db_connection, limit=limit)
    total = len(asins)

    catalog_service = CatalogService(api_instance)

    logging.info("Starting catalog refresh for %d ASINs", total)

    last_logged_pct = -1
    processed = 0

    for asin in asins:
        try:
            js = catalog_service.get_catalog_item(asin, [marketplace_id])
            if js:
                process_catalog_data(db_connection, [js])
        except Exception as e:
            logging.warning("Catalog refresh failed for ASIN=%s: %s", asin, e)

        processed += 1
        last_logged_pct = log_progress(processed, total, last_logged_pct)

    logging.info("Catalog refresh complete.")
##############################################
#   Main
##############################################

def main():
    parser = argparse.ArgumentParser(
        description="Fetch and process Amazon SP-API data per country."
    )

    parser.add_argument(
        '--country',
        choices=list(COUNTRY_MARKETPLACES.keys()),
        default='Germany',
        help="Which Amazon marketplace country to run against."
    )
    parser.add_argument(
        '--mode',
        choices=['new', 'existing', 'single', 'report', 'catalog', 'refresh'],
        required=True
    )
    parser.add_argument(
        '--what',
        type=str, default="offers,fees",
        help="Comma list: offers,fees,metrics,catalog (default offers,fees)"
    )
    parser.add_argument(
        '--max-seconds',
        type=int,
        default=900,
        help="Stop after N seconds (default 900=15min)"
    )
    parser.add_argument(
        '--limit',
        type=int,
        default=50,
        help="In mode=new, limit new SKUs inserted; ignored in existing/single."
    )
    parser.add_argument(
        '--limit-existing',
        type=int,
        default=0,
        help="In mode=existing, cap total SKUs processed to this number (0 = no cap)."
    )
    parser.add_argument(
        '--batch-size',
        type=int,
        default=200,
        help="Batch size for updating existing SKUs (mode=existing)."
    )
    parser.add_argument(
        '--sku',
        type=str,
        help="Single SKU to update (mode=single)."
    )
    parser.add_argument(
        '--reports',
        type=str,
        default="all,inactive,stranded",
        help="Comma list: all,inactive,stranded (e.g. --reports inactive,stranded)"
    )

    args = parser.parse_args()

    marketplace_name, marketplace_id, region = COUNTRY_MARKETPLACES[args.country]

    client_id = os.getenv('AMAZON_CLIENT_ID')
    client_secret = os.getenv('AMAZON_CLIENT_SECRET')

    if region == "NA":
        refresh_token = os.getenv('AMAZON_REFRESH_TOKEN_NA')
        seller_id = os.getenv('AMAZON_SELLER_ID_AMERICAS')
    else:
        refresh_token = os.getenv('AMAZON_REFRESH_TOKEN')
        seller_id = os.getenv('AMAZON_SELLER_ID_EUROPE')

    if not client_id:
        raise RuntimeError("AMAZON_CLIENT_ID is not set")
    if not client_secret:
        raise RuntimeError("AMAZON_CLIENT_SECRET is not set")
    if not refresh_token:
        raise RuntimeError(f"Refresh token not set for region {region}")
    if not seller_id:
        raise RuntimeError(f"Seller ID not set for region {region}")

    logging.info(
        "Running country=%s marketplace=%s region=%s seller_id=%s",
        args.country,
        marketplace_id,
        region,
        seller_id,
    )

    api_instance = AmazonAPI(
        client_id=client_id,
        client_secret=client_secret,
        refresh_token=refresh_token,
        seller_id=seller_id,
        region=region,
    )

    db_connection = get_db_connection()

    try:
        if args.mode == 'new':
            process_new_skus_and_insert(
                api_instance,
                marketplace_name,
                marketplace_id,
                db_connection,
                limit_new_skus=args.limit
            )

        elif args.mode == 'existing':
            if args.limit_existing > 0:
                from collections import OrderedDict
                full_map = get_existing_sku_asin_map(db_connection, marketplace_id)
                limited_map = OrderedDict(list(full_map.items())[: args.limit_existing])

                fetched_data = fetch_sku_data(api_instance, limited_map, marketplace_id)
                process_fetched_data(
                    db_connection=db_connection,
                    fetched_data=fetched_data,
                    sku_to_asin_map=limited_map,
                    marketplace_id=marketplace_id,
                    seller_id=api_instance.seller_id
                )
                logging.info(
                    "Processed initial batch of %s SKUs (limit=%s).",
                    len(limited_map),
                    args.limit_existing
                )
            else:
                process_existing_skus_in_batches(
                    api_instance,
                    marketplace_id,
                    db_connection,
                    batch_size=args.batch_size
                )

        elif args.mode == 'single':
            if not args.sku:
                logging.error("You must provide --sku for mode=single.")
                return
            update_single_sku(
                api_instance,
                marketplace_id,
                db_connection,
                args.sku
            )

        elif args.mode == 'report':
            wanted = {x.strip().lower() for x in (args.reports or "").split(",") if x.strip()}

            include_all = "all" in wanted
            include_inactive = "inactive" in wanted
            include_stranded = "stranded" in wanted

            if not (include_all or include_inactive or include_stranded):
                logging.error("No valid reports selected. Use --reports all,inactive,stranded")
                return

            n = discover_and_upsert_skus_from_reports(
                api_instance,
                db_connection,
                marketplace_id,
                include_all=include_all,
                include_inactive=include_inactive,
                include_stranded=include_stranded,
            )
            logging.info(
                "Report discovery complete (%s): upserted %s SKUs for %s (%s)",
                args.reports,
                n,
                args.country,
                marketplace_id
            )

        elif args.mode == 'catalog':
            refresh_catalog_for_productinfo_asins(
                api_instance=api_instance,
                db_connection=db_connection,
                marketplace_id=marketplace_id,
                limit=5000
            )

        elif args.mode == "refresh":
            what = {x.strip().lower() for x in (args.what or "").split(",") if x.strip()}
            do_offers = ("offers" in what) or ("all" in what)
            do_fees = ("fees" in what) or ("all" in what)
            do_metrics = ("metrics" in what) or ("all" in what)
            do_catalog = ("catalog" in what) or ("all" in what)

            deadline = time.monotonic() + max(60, int(args.max_seconds))
            remaining = int(args.limit_existing or args.limit)

            SELLER_ID = api_instance.seller_id
            if not SELLER_ID:
                raise RuntimeError(f"Seller ID is not set for region {region}")

            total_skus_processed = 0
            loops = 0

            while time.monotonic() < deadline and remaining > 0:
                loops += 1

                fees_only = do_fees and (not do_offers) and (not do_metrics) and (not do_catalog)

                if fees_only:
                    sku_map = pick_skus_for_fees_refresh(
                        db_connection=db_connection,
                        marketplace_id=marketplace_id,
                        limit=remaining,
                        seller_id=SELLER_ID,
                    )
                else:
                    sku_map = pick_skus_for_offers_refresh(
                        db_connection=db_connection,
                        marketplace_id=marketplace_id,
                        limit=remaining,
                        seller_id=SELLER_ID,
                    )

                if not sku_map:
                    logging.info("refresh: no eligible SKUs found (loop %s).", loops)
                    break

                fetched_data = fetch_sku_data(
                    api_instance=api_instance,
                    sku_to_asin_map=sku_map,
                    marketplace_id=marketplace_id,
                    do_catalog=do_catalog,
                    do_offers=do_offers,
                    do_metrics=do_metrics,
                    do_fees=do_fees,
                )

                process_fetched_data(
                    db_connection=db_connection,
                    fetched_data=fetched_data,
                    sku_to_asin_map=sku_map,
                    marketplace_id=marketplace_id,
                    seller_id=api_instance.seller_id,
                )

                n = len(sku_map)
                total_skus_processed += n
                remaining -= n

                time.sleep(0.2)

                if time.monotonic() + 5.0 >= deadline:
                    break

            logging.info(
                "refresh done: loops=%s processed_skus=%s max_seconds=%s",
                loops,
                total_skus_processed,
                args.max_seconds
            )

    finally:
        db_connection.close()
        logging.info("Database connection closed.")

if __name__ == "__main__":
    main()
    logging.info("Script executed directly.")
