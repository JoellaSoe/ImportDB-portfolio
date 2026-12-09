import logging
import os
import requests
from requests.exceptions import HTTPError
from tenacity import retry, retry_if_exception, wait_exponential, stop_after_attempt


class AmazonAPI:
    BASE_URL = "https://sellingpartnerapi-eu.amazon.com"
    TOKEN_URL = "https://api.amazon.com/auth/o2/token"

    def __init__(self, client_id=None, client_secret=None, refresh_token=None, seller_id=None, timeout=30, region=None):
        logging.info("Initializing AmazonAPI instance")

        region_norm = (region or "eu").strip().lower()
        use_na = region_norm in ("na", "north_america", "north-america", "americas", "us")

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
        self.timeout = timeout

    def _raise_for_status_with_body(self, resp, method, url):
        if resp.ok:
            return

        try:
            body = resp.json()
        except Exception:
            body = resp.text

        msg = f"{method} {url} -> {resp.status_code}\nResponse body: {body}"
        raise requests.exceptions.HTTPError(msg, response=resp)

    def create_headers(self):
        if not self.access_token:
            logging.info("No access token; fetching new token...")
            self.access_token = self.get_access_token()
        return {
            "x-amz-access-token": self.access_token,
            "Content-Type": "application/json",
        }

    def get_access_token(self):
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        data = {
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }
        try:
            resp = requests.post(self.TOKEN_URL, headers=headers, data=data)
            resp.raise_for_status()
            token_json = resp.json()
            token = token_json.get("access_token")

            if not token:
                raise ValueError("Access token not found in response")

            logging.info("Successfully retrieved new access token.")
            return token
        except requests.exceptions.RequestException as e:
            logging.error(f"Failed to get access token: {e}")
            raise

    def _retry_if_not_404(self, exc: Exception) -> bool:
        if isinstance(exc, HTTPError):
            resp = getattr(exc, "response", None)
            if resp is not None and resp.status_code == 404:
                return False
        return True

    @retry(
        retry=retry_if_exception(lambda exc: AmazonAPI._retry_if_not_404(None, exc)),
        wait=wait_exponential(multiplier=1, min=2, max=60),
        stop=stop_after_attempt(5),
        reraise=True,
    )
    def get(self, endpoint, params=None):
        url = f"{self.BASE_URL}/{endpoint}"
        headers = self.create_headers()
        resp = None
        try:
            resp = requests.get(url, headers=headers, params=params, timeout=self.timeout)
            if resp.status_code in [401, 403]:
                logging.warning("Access token may be expired; refreshing and retrying...")
                self.access_token = self.get_access_token()
                headers = self.create_headers()
                resp = requests.get(url, headers=headers, params=params, timeout=self.timeout)
            self._raise_for_status_with_body(resp, "GET", url)
            return resp.json()
        except requests.exceptions.RequestException as e:
            status = getattr(resp, "status_code", "N/A") if resp else "N/A"
            logging.error("GET request to %s failed: %s (status=%s)", url, e, status)
            raise

    def put(self, endpoint, json_data, params=None):
        url = f"{self.BASE_URL}/{endpoint}"
        headers = self.create_headers()
        resp = None
        try:
            resp = requests.put(url, headers=headers, json=json_data, params=params, timeout=self.timeout)
            if resp.status_code in [401, 403]:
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

    def patch(self, endpoint, json_data, params=None):
        url = f"{self.BASE_URL}/{endpoint}"
        headers = self.create_headers()
        resp = None
        try:
            resp = requests.patch(
                url,
                headers=headers,
                json=json_data,
                params=params,
                timeout=self.timeout,
            )
            if resp.status_code in (401, 403):
                logging.warning(
                    "Access token expired or unauthorized; refreshing and retrying PATCH..."
                )
                self.access_token = self.get_access_token()
                headers = self.create_headers()
                resp = requests.patch(
                    url,
                    headers=headers,
                    json=json_data,
                    params=params,
                    timeout=self.timeout,
                )

            if not resp.ok:
                logging.error(
                    "PATCH request to %s failed. Status code: %s. Headers: %s. "
                    "Response body: %s",
                    url,
                    resp.status_code,
                    resp.headers,
                    resp.text,
                )

            self._raise_for_status_with_body(resp, "PATCH", url)
            try:
                return resp.json()
            except ValueError:
                logging.warning("PATCH %s returned non-JSON response", url)
                return resp.text
        except Exception as e:
            logging.error("PATCH request to %s encountered an exception: %s", url, e)
            raise

    def get_binary(self, endpoint, params=None):
        url = f"{self.BASE_URL}/{endpoint}"
        headers = self.create_headers()
        resp = None
        try:
            resp = requests.get(url, headers=headers, params=params, timeout=self.timeout)
            if resp.status_code in [401, 403]:
                logging.warning("Access token may be expired; refreshing and retrying...")
                self.access_token = self.get_access_token()
                headers = self.create_headers()
                resp = requests.get(url, headers=headers, params=params, timeout=self.timeout)
            resp.raise_for_status()
            return resp
        except requests.exceptions.RequestException as e:
            status = getattr(resp, "status_code", "N/A") if resp else "N/A"
            logging.error("GET request to %s failed: %s (status=%s)", url, e, status)
            raise

    def post(self, endpoint, json_data=None, params=None):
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

            if resp.status_code in (401, 403):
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

            if not resp.ok:
                logging.error(
                    "POST %s failed: %s\nHeaders: %s\nBody: %s",
                    url, resp.status_code, resp.headers, resp.text
                )

            self._raise_for_status_with_body(resp, "POST", url)

            try:
                return resp.json()
            except ValueError:
                logging.warning("POST %s returned non-JSON response", url)
                return resp.text

        except Exception as e:
            logging.error("Exception during POST to %s: %s", url, e)
            raise


amazon_api = AmazonAPI()
amazon_api_na = AmazonAPI(region="na")
