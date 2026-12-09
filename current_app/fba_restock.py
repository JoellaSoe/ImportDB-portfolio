"""Encrypted daily FBA recommendations from the latest completed snapshot."""
import base64
import csv
import hashlib
import io
import json
import os
import re
import uuid
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet

MARKETS = {'A1PA6795UKMFR9': 'Germany', 'A1F83G8C2ARO7P': 'United Kingdom'}
REPORT_TYPE = 'GET_RESTOCK_INVENTORY_RECOMMENDATIONS_REPORT'
REPORTS = 'reports/2021-06-30/reports'
MAX_BYTES = 50 * 1024 * 1024


def local_today():
    return datetime.now(ZoneInfo('Europe/Amsterdam')).date()


def cache_directory():
    account = os.environ.get('AMAZON_SELLER_ID_EUROPE') or os.environ.get('AMAZON_REFRESH_TOKEN')
    if not account:
        raise ValueError('Amazon account configuration is missing.')
    base = Path(os.environ.get('FBA_RESTOCK_DIR') or Path(__file__).resolve().parent / 'instance' / 'fba-restock')
    return base / hashlib.sha256(account.encode()).hexdigest()[:16]


def cipher():
    secret = os.environ.get('FBA_RESTOCK_ENCRYPTION_KEY') or os.environ.get('AMAZON_CLIENT_SECRET')
    if not secret:
        raise ValueError('Restock encryption configuration is missing.')
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(('fba-restock-v1:' + secret).encode()).digest()))


def save_encrypted(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        temp.write_bytes(cipher().encrypt(json.dumps(data).encode()))
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def read_encrypted(path):
    path = Path(path)
    if not path.exists():
        return None
    return json.loads(cipher().decrypt(path.read_bytes()))


def parse_restock(payload, marketplace):
    if marketplace not in MARKETS or len(payload) > MAX_BYTES:
        raise ValueError('Invalid marketplace or oversized report.')
    text = payload.decode('utf-8-sig')
    reader = csv.DictReader(io.StringIO(text), delimiter='\t')
    normalize = lambda name: re.sub(r'[^a-z0-9]', '', name.lower())
    fields = {normalize(name): name for name in reader.fieldnames or []}
    required = {'merchantsku', 'recommendedreplenishmentqty'}
    if not required.issubset(fields):
        raise ValueError('Restock report is missing recommendation columns.')
    result = {}
    countries = {'A1PA6795UKMFR9': {'DE', 'GERMANY', 'DEUTSCHLAND'},
                 'A1F83G8C2ARO7P': {'UK', 'GB', 'UNITED KINGDOM'}}[marketplace]
    for raw in reader:
        row = {key: (raw.get(column) or '').strip() for key, column in fields.items()}
        if row.get('country') and row['country'].upper() not in countries:
            continue
        if row.get('condition') and row['condition'].lower() not in {'new', 'neu'}:
            continue
        sku = row['merchantsku']
        if not sku or sku.startswith(('amzn.gr.', 'Amazon.Found.')):
            continue
        quantity = None
        value = row['recommendedreplenishmentqty']
        if value:
            try:
                number = Decimal(value)
                if number.is_finite() and number >= 0 and number == number.to_integral_value():
                    quantity = int(number)
            except InvalidOperation:
                pass
        suggestion = {'quantity': quantity, 'shipDate': row.get('recommendedshipdate') or None}
        if sku in result and result[sku] != suggestion:
            raise ValueError('Conflicting recommendations for one SKU.')
        result[sku] = suggestion
    return result


def latest_suggestions(marketplace, skus, directory=None, today=None):
    today = today or local_today()
    result = {'snapshotDate': None, 'status': 'unavailable', 'items': {}}
    if marketplace not in MARKETS:
        return {**result, 'status': 'unsupported'}
    directory = Path(directory) if directory is not None else cache_directory()
    candidates=[]
    for path in directory.glob(f'????-??-??-{marketplace}.enc'):
        try:
            snapshot_date=date.fromisoformat(path.name[:10])
        except ValueError:
            continue
        if snapshot_date<=today:
            candidates.append((snapshot_date,path))
    if not candidates:
        return result
    snapshot_date,path=max(candidates,key=lambda entry:entry[0])
    snapshot = read_encrypted(path)
    if snapshot.get('date') != snapshot_date.isoformat() or snapshot.get('marketplaceId') != marketplace:
        raise ValueError('Restock snapshot identity mismatch.')
    return {**result, 'snapshotDate':snapshot_date.isoformat(), 'status': 'ready', 'items': {sku: snapshot['items'][sku] for sku in skus if sku in snapshot['items']}}


# Keep older running route handlers working during a deployment/reload.
yesterday_suggestions = latest_suggestions
