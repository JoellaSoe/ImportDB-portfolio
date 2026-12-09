#!/usr/bin/env python3
"""
Standalone script to create or cancel Amazon FBA shipments via the Selling Partner API.
Usage:
  python manage_shipments.py create --payload PATH_TO_JSON
  python manage_shipments.py cancel --shipment-id YOUR_SHIPMENT_ID
"""
import os
import json
import logging
import argparse
import requests
from tenacity import retry, wait_exponential, stop_after_attempt

# Load credentials from config or environment
def load_config():
    config_path = os.path.join(os.path.dirname(__file__), 'config', 'amazon_creds.json')
    if os.path.exists(config_path):
        with open(config_path, 'r', encoding='utf-8') as f:
            return json.load(f)
    return {}

config = load_config()

class AmazonAPI:
    BASE_URL = 'https://sellingpartnerapi-eu.amazon.com'
    TOKEN_URL = 'https://api.amazon.com/auth/o2/token'

    def __init__(self, client_id, client_secret, refresh_token, seller_id, timeout=30):
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self.seller_id = seller_id
        self.access_token = None
        self.timeout = timeout
        logging.basicConfig(level=logging.INFO)
        logging.info('AmazonAPI ready')

    def create_headers(self):
        if not self.access_token:
            self.access_token = self.get_access_token()
        return {
            'x-amz-access-token': self.access_token,
            'Content-Type': 'application/json'
        }

    def get_access_token(self):
        data = {
            'grant_type': 'refresh_token',
            'refresh_token': self.refresh_token,
            'client_id': self.client_id,
            'client_secret': self.client_secret,
        }
        resp = requests.post(self.TOKEN_URL, headers={'Content-Type':'application/x-www-form-urlencoded'}, data=data)
        resp.raise_for_status()
        token = resp.json().get('access_token')
        if not token:
            raise RuntimeError('No access token returned')
        return token

    @retry(wait=wait_exponential(multiplier=1, min=2, max=30), stop=stop_after_attempt(3), reraise=True)
    def post(self, endpoint, data):
        url = f"{self.BASE_URL}/{endpoint}"
        headers = self.create_headers()
        resp = requests.post(url, headers=headers, json=data, timeout=self.timeout)
        if resp.status_code in (401, 403):
            self.access_token = None
            headers = self.create_headers()
            resp = requests.post(url, headers=headers, json=data, timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    @retry(wait=wait_exponential(multiplier=1, min=2, max=30), stop=stop_after_attempt(3), reraise=True)
    def delete(self, endpoint):
        url = f"{self.BASE_URL}/{endpoint}"
        headers = self.create_headers()
        resp = requests.delete(url, headers=headers, timeout=self.timeout)
        if resp.status_code in (401, 403):
            self.access_token = None
            headers = self.create_headers()
            resp = requests.delete(url, headers=headers, timeout=self.timeout)
        resp.raise_for_status()
        return resp.json() if resp.text else {'status': 'deleted'}

# Initialize API client
def init_api():
    creds = {
        'client_id': os.getenv('AMAZON_CLIENT_ID') or config.get('lwa_client_id'),
        'client_secret': os.getenv('AMAZON_CLIENT_SECRET') or config.get('lwa_client_secret'),
        'refresh_token': os.getenv('AMAZON_REFRESH_TOKEN') or config.get('refresh_token'),
        'seller_id': os.getenv('AMAZON_SELLER_ID') or config.get('seller_id')
    }
    for key, val in creds.items():
        if not val:
            raise KeyError(f'Missing Amazon credential: {key}')
    return AmazonAPI(**creds)


def main():
    parser = argparse.ArgumentParser(description='Create or cancel Amazon FBA shipments')
    sub = parser.add_subparsers(dest='action', required=True)

    c1 = sub.add_parser('create', help='Create a new shipment')
    c1.add_argument('--payload', required=True, help='JSON file path with shipment plan')

    c2 = sub.add_parser('cancel', help='Cancel an existing shipment')
    c2.add_argument('--shipment-id', required=True, help='ID of shipment to cancel')

    args = parser.parse_args()
    api = init_api()

    if args.action == 'create':
        with open(args.payload, 'r', encoding='utf-8') as f:
            data = json.load(f)
        resp = api.post('inbound/fba/2024-03-20/inboundShipments', data)
        print(json.dumps(resp, indent=2))

    elif args.action == 'cancel':
        endpoint = f'inbound/fba/2024-03-20/inboundShipments/{args.shipment_id}'
        resp = api.delete(endpoint)
        print(json.dumps(resp, indent=2))

if __name__ == '__main__':
    main()
