"""Shared Amazon SP-API clients used by the legacy web workflows."""

import logging
import os
import time

import requests
from requests.exceptions import HTTPError
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from security import redact_sensitive


class AmazonAPI:
    BASE_URL = 'https://sellingpartnerapi-eu.amazon.com'
    TOKEN_URL = "https://api.amazon.com/auth/o2/token"

    def __init__(self, client_id=None, client_secret=None, refresh_token=None, seller_id=None, timeout=30, region=None):
        logging.info("Initializing AmazonAPI instance")

        region_norm = (region or "eu").strip().lower()
        use_na = region_norm in ("na", "north_america", "north-america", "americas", "us")

        # IMPORTANT: set self.BASE_URL because your methods use self.BASE_URL
        if use_na:
            self.BASE_URL = "https://sellingpartnerapi-na.amazon.com"
            default_refresh_env = "AMAZON_REFRESH_TOKEN_NA"
            default_seller_env = "AMAZON_SELLER_ID_AMERICAS"
        else:
            self.BASE_URL = "https://sellingpartnerapi-eu.amazon.com"
            default_refresh_env = "AMAZON_REFRESH_TOKEN"
            default_seller_env = "AMAZON_SELLER_ID_EUROPE"

        self.client_id = client_id or os.environ.get("AMAZON_CLIENT_ID")
        self.client_secret = client_secret or os.environ.get("AMAZON_CLIENT_SECRET")

        self.refresh_token = refresh_token or os.environ.get(default_refresh_env)
        self.seller_id = seller_id or os.environ.get(default_seller_env)

        self.access_token = None
        self.access_token_expires_at = 0
        self.timeout = timeout

    def _raise_for_status_with_body(self, resp, method, url):
        """
        Like resp.raise_for_status(), but includes the response body (JSON/text)
        in the exception message so you can see the actual SP-API error payload.
        """
        if resp.ok:
            return

        try:
            body = resp.json()
        except Exception:
            body = resp.text

        msg = f"{method} {url} -> {resp.status_code}\nResponse body: {body}"
        raise requests.exceptions.HTTPError(msg, response=resp)

    def create_headers(self):
        if (
            not self.access_token
            or time.time() >= self.access_token_expires_at
        ):
            logging.info("No access token; fetching new token...")
            self.get_access_token()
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
            token_json = resp.json()
            token = token_json.get('access_token')
            expires_in = token_json.get('expires_in', 3600)

            if not token:
                raise ValueError("Access token not found in response")

            self.access_token = token
            self.access_token_expires_at = time.time() + expires_in - 60

            logging.info("Successfully retrieved new Amazon access token")
            return token
        except requests.exceptions.RequestException as e:
            logging.error(f"Failed to get access token: {e}")
            raise

    @staticmethod
    def _log_sp_api_response(operation, resp, body=None):
        request_id = (
            resp.headers.get("x-amzn-RequestId")
            or resp.headers.get("x-amz-request-id")
            or "unavailable"
        )
        safe_body = redact_sensitive(body) if body is not None else None
        if isinstance(safe_body, dict) and "url" in safe_body:
            safe_body = {**safe_body, "url": "[REDACTED PRESIGNED URL]"}
        logging.info(
            "Amazon SP-API %s response: status=%s request_id=%s body=%s",
            operation,
            resp.status_code,
            request_id,
            safe_body,
        )

    def create_report_document_rdt(self, document_path):
        """Create a short-lived RDT for one exact report-document path."""
        url = f"{self.BASE_URL}/tokens/2021-03-01/restrictedDataToken"
        body = {
            "restrictedResources": [{"method": "GET", "path": document_path}]
        }
        resp = requests.post(
            url,
            headers=self.create_headers(),
            json=body,
            timeout=self.timeout,
        )
        try:
            response_body = resp.json()
        except ValueError:
            response_body = {"raw": resp.text}
        self._log_sp_api_response("createRestrictedDataToken", resp, response_body)
        self._raise_for_status_with_body(resp, "POST", url)

        token = response_body.get("restrictedDataToken")
        if not token:
            raise ValueError("restrictedDataToken missing from Tokens API response")
        return token

    def get_report_document_with_rdt(self, document_path, restricted_data_token):
        """Fetch report-document metadata using an RDT instead of the LWA token."""
        url = f"{self.BASE_URL}{document_path}"
        resp = requests.get(
            url,
            headers={
                "x-amz-access-token": restricted_data_token,
                "Content-Type": "application/json",
            },
            timeout=self.timeout,
        )
        try:
            response_body = resp.json()
        except ValueError:
            response_body = {"raw": resp.text}
        self._log_sp_api_response("getReportDocument (RDT)", resp, response_body)
        self._raise_for_status_with_body(resp, "GET", url)
        return response_body

    def _retry_if_transient(self, exc: Exception) -> bool:
        """Retry network failures, throttles, and server errors, not permanent 4xx responses."""
        if isinstance(exc, HTTPError):
            resp = getattr(exc, 'response', None)
            if resp is not None:
                status = resp.status_code
                return status in {408, 425, 429} or status >= 500
        return True

    @retry(
        retry=retry_if_exception(lambda exc: AmazonAPI._retry_if_transient(None, exc)),
        wait=wait_exponential(multiplier=1, min=2, max=60),
        stop=stop_after_attempt(5),
        reraise=True
    )
    def get(self, endpoint, params=None):
        url = f"{self.BASE_URL}/{endpoint}"
        headers = self.create_headers()
        try:
            resp = requests.get(url, headers=headers, params=params, timeout=self.timeout)
            if resp.status_code == 401:
                logging.warning("Access token may be expired; refreshing and retrying...")
                self.access_token = self.get_access_token()
                headers = self.create_headers()
                resp = requests.get(url, headers=headers, params=params, timeout=self.timeout)
            self._raise_for_status_with_body(resp, "GET", url)
            return resp.json()
        except requests.exceptions.RequestException as e:
            status = getattr(resp, "status_code", "N/A") if resp is not None else "N/A"
            logging.error("GET request to %s failed: %s (status=%s)", url, e, status)
            raise

    def put(self, endpoint, json_data, params=None):
        url = f"{self.BASE_URL}/{endpoint}"
        headers = self.create_headers()
        resp = None
        try:
            resp = requests.put(url, headers=headers, json=json_data, params=params, timeout=self.timeout)
            if resp.status_code == 401:
                logging.warning("Access token expired. Refreshing token...")
                self.access_token = self.get_access_token()
                headers = self.create_headers()
                resp = requests.put(url, headers=headers, json=json_data, params=params, timeout=self.timeout)

            if not resp.ok:
                logging.error(
                    "PUT request to %s failed. Status code: %s. Headers: %s. Response body: %s",
                    url, resp.status_code, resp.headers, resp.text
                )
            self._raise_for_status_with_body(resp, "PUT", url)
            return resp.json()
        except Exception as e:
            logging.error("PUT request to %s encountered an exception: %s", url, e)
            raise

    def get_binary(self, endpoint, params=None):
        url = f"{self.BASE_URL}/{endpoint}"
        headers = self.create_headers()
        try:
            resp = requests.get(url, headers=headers, params=params, timeout=self.timeout)
            if resp.status_code == 401:
                logging.warning("Access token may be expired; refreshing and retrying...")
                self.access_token = self.get_access_token()
                headers = self.create_headers()
                resp = requests.get(url, headers=headers, params=params, timeout=self.timeout)
            resp.raise_for_status()
            return resp
        except requests.exceptions.RequestException as e:
            status = getattr(resp, "status_code", "N/A") if resp is not None else "N/A"
            logging.error("GET request to %s failed: %s (status=%s)", url, e, status)
            raise

    def post(self, endpoint, json_data=None, params=None):
        """
        POST JSON to Selling Partner API, refreshing the token on 401, with retry.
        :param endpoint: path under BASE_URL, e.g. 'inbound/fba/2024-03-20/inboundPlans'
        :param json_data: dict to send as JSON body
        :param params: optional dict of query params
        """
        url = f"{self.BASE_URL}/{endpoint}"
        headers = self.create_headers()
        try:
            resp = requests.post(
                url,
                headers=headers,
                json=json_data,
                params=params,
                timeout=self.timeout
            )
            # on auth failure, get a fresh token and retry once
            if resp.status_code == 401:
                logging.warning("Access token expired or unauthorized; refreshing and retrying POST...")
                self.access_token = self.get_access_token()
                headers = self.create_headers()
                resp = requests.post(
                    url,
                    headers=headers,
                    json=json_data,
                    params=params,
                    timeout=self.timeout
                )
            # log if bad
            if not resp.ok:
                logging.error(
                    "POST %s failed: %s\nHeaders: %s\nBody: %s",
                    url, resp.status_code, resp.headers, resp.text
                )
            self._raise_for_status_with_body(resp, "POST", url)
            # attempt to parse JSON, else return raw text
            try:
                return resp.json()
            except ValueError:
                logging.warning("POST %s returned non‑JSON response", url)
                return resp.text
        except Exception as e:
            logging.error("Exception during POST to %s: %s", url, e)
            raise

    def delete(self, endpoint, params=None):
        """
        DELETE request to Selling Partner API, refreshing the token on 401.
        """
        url = f"{self.BASE_URL}/{endpoint}"
        headers = self.create_headers()

        try:
            resp = requests.delete(
                url,
                headers=headers,
                params=params,
                timeout=self.timeout
            )

            if resp.status_code == 401:
                logging.warning("Access token expired or unauthorized; refreshing and retrying DELETE...")
                self.access_token = self.get_access_token()
                headers = self.create_headers()
                resp = requests.delete(
                    url,
                    headers=headers,
                    params=params,
                    timeout=self.timeout
                )

            if not resp.ok:
                logging.error(
                    "DELETE %s failed: %s\nHeaders: %s\nBody: %s",
                    url, resp.status_code, resp.headers, resp.text
                )

            self._raise_for_status_with_body(resp, "DELETE", url)

            try:
                return resp.json()
            except ValueError:
                if resp.text and resp.text.strip():
                    return resp.text
                return {"ok": True}

        except Exception as e:
            logging.error("Exception during DELETE to %s: %s", url, e)
            raise


amazon_api = AmazonAPI()
amazon_api_na = AmazonAPI(region="na")
