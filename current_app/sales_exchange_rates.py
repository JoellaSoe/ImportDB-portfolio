"""Free ECB reference rates, cached separately from sales data."""
import json
import os
import re
import time
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from threading import Lock
from xml.etree import ElementTree

import requests

ECB_URL = 'https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml'
_lock = Lock()


def parse_rates(payload):
    if len(payload) > 100_000 or b'<!DOCTYPE' in payload.upper():
        raise ValueError('Invalid exchange rate document.')
    root = ElementTree.fromstring(payload)
    day = next((node for node in root.iter() if node.get('time')), None)
    if day is None:
        raise ValueError('Missing exchange rate date.')
    rate_date = date.fromisoformat(day.get('time'))
    if rate_date > datetime.now(timezone.utc).date():
        raise ValueError('Invalid exchange rate date.')
    rates = {'EUR': '1'}
    for node in day:
        currency = node.get('currency', '')
        rate = Decimal(node.get('rate', 'NaN'))
        if not re.fullmatch('[A-Z]{3}', currency) or not rate.is_finite() or rate <= 0:
            raise ValueError('Invalid exchange rate.')
        rates[currency] = str(rate)
    if 'USD' not in rates or 'GBP' not in rates:
        raise ValueError('Incomplete exchange rate document.')
    return {'date': rate_date.isoformat(), 'rates': rates}


def get_rates(cache_path):
    """Refresh hourly; keep last good rates and back off five minutes on failure."""
    path = Path(cache_path)
    with _lock:
        try:
            cached = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            cached = {}
        now = time.time()
        ttl = 300 if cached.get('refresh_failed') else 3600
        if not 0 <= now - cached.get('attempted', 0) < ttl:
            try:
                response = requests.get(ECB_URL, timeout=(2, 3))
                response.raise_for_status()
                cached = dict(parse_rates(response.content), attempted=now, refresh_failed=False)
            except (requests.RequestException, ValueError, InvalidOperation, ElementTree.ParseError):
                cached.update(attempted=now, refresh_failed=True)
            # A cache write failure must not hide successfully fetched rates.
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
                temp.write_text(json.dumps(cached), encoding='utf-8')
                os.chmod(temp, 0o600)
                os.replace(temp, path)
            except OSError:
                pass
        if not cached.get('rates'):
            raise ValueError('Exchange rates are temporarily unavailable. Original currency totals remain available.')
        return cached


def euro_total(amounts, rates):
    if not isinstance(amounts, dict) or len(amounts) > 40:
        raise ValueError('Invalid currency totals.')
    total = Decimal(0)
    missing = []
    for currency, amount in amounts.items():
        if not re.fullmatch('[A-Z]{3}', currency):
            raise ValueError('Invalid currency.')
        try:
            value = Decimal(str(amount))
        except InvalidOperation:
            raise ValueError('Invalid revenue amount.') from None
        if not value.is_finite() or abs(value) > Decimal('1000000000000'):
            raise ValueError('Invalid revenue amount.')
        if value == 0:
            continue
        if currency not in rates:
            missing.append(currency)
            continue
        rate = Decimal(rates[currency])
        if not rate.is_finite() or rate <= 0:
            raise ValueError('Invalid exchange rate.')
        # ECB quotes currency units per euro, so conversion divides by the rate.
        total += value / rate
    if missing:
        raise ValueError('No ECB rate for: ' + ', '.join(sorted(missing)) + '. Euro total is unavailable.')
    return str(total.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))
