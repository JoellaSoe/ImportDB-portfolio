"""Bulk All Orders reports -> replacement SKU/day snapshots, without storing PII."""
import csv
import gzip
import io
import json
import os
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

import requests

REPORT_TYPE = 'GET_FLAT_FILE_ALL_ORDERS_DATA_BY_ORDER_DATE_GENERAL'
ENDPOINT = 'reports/2021-06-30/reports'
MAX_BYTES = 100 * 1024 * 1024
CHANNELS = {
    'ATVPDKIKX0DER': 'amazon.com', 'A1PA6795UKMFR9': 'amazon.de',
    'A1F83G8C2ARO7P': 'amazon.co.uk', 'A13V1IB3VIYZZH': 'amazon.fr',
    'A1RKKUPIHCS9HS': 'amazon.es', 'APJ6JRA9NG5V4': 'amazon.it',
    'AMEN7PMS3EDWL': 'amazon.com.be', 'A1805IZSGTT6HS': 'amazon.nl',
    'A28R8C7NBKEWEA': 'amazon.ie',
    'A2NODRKZP88ZB9': 'amazon.se', 'A1C3SOZRARQ6R3': 'amazon.pl',
    'A33AVAJ2PDY3EV': 'amazon.com.tr', 'A2EUQ1WTGCTBG2': 'amazon.ca',
    'A1AM78C64UM0Y8': 'amazon.com.mx',
}
NA = {'ATVPDKIKX0DER', 'A2EUQ1WTGCTBG2', 'A1AM78C64UM0Y8'}


class ReportImportError(ValueError):
    pass


def make_windows(start, end, today=None):
    today = today or datetime.now(timezone.utc).date()
    if start > end or end >= today or start < today - timedelta(days=730):
        raise ReportImportError('Choose completed days within the past two years, with start before end.')
    windows = []
    while start <= end:
        last = min(start + timedelta(days=29), end)
        windows.append({'start': start.isoformat(), 'end': last.isoformat(), 'status': 'WAITING'})
        start = last + timedelta(days=1)
    return windows


def timestamp(value, end=False):
    return value + ('T23:59:59Z' if end else 'T00:00:00Z')


def save_state(path, state):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(state, indent=2), encoding='utf-8')
    os.chmod(temp, 0o600)
    os.replace(temp, path)


def parse_orders(payload, marketplace, start, end):
    if marketplace not in CHANNELS:
        raise ReportImportError('Unsupported marketplace.')
    if len(payload) > MAX_BYTES:
        raise ReportImportError('Report is too large.')
    try:
        text = payload.decode('utf-8-sig')
    except UnicodeDecodeError:
        raise ReportImportError('Report must be an Amazon UTF-8 tab-delimited All Orders report.') from None
    reader = csv.DictReader(io.StringIO(text), delimiter='\t')
    required = {'amazon-order-id', 'purchase-date', 'order-status', 'sku', 'asin',
                'quantity', 'currency', 'item-price', 'sales-channel', 'item-status'}
    if not reader.fieldnames or not required.issubset(reader.fieldnames):
        raise ReportImportError('Report is missing required All Orders columns.')
    rows = {}
    orders = defaultdict(set)
    identities = {}
    currencies = set()
    counts = {'included_items': 0, 'excluded_pending_cancelled': 0, 'other_channels': 0, 'duplicates': 0}
    for number, raw in enumerate(reader, 2):
        if not any(raw.values()):
            continue
        if raw.get('sales-channel', '').strip().lower() != CHANNELS[marketplace]:
            counts['other_channels'] += 1
            continue
        status = raw['order-status'].strip().lower().replace(' ', '')
        item_status = raw['item-status'].strip().lower().replace(' ', '')
        if status in {'cancelled', 'canceled', 'pending', 'pendingavailability'} or item_status in {'cancelled', 'canceled', 'pending', 'unfulfillable'}:
            counts['excluded_pending_cancelled'] += 1
            continue
        if status not in {'shipped', 'unshipped', 'partiallyshipped', 'shipping', 'invoiceunconfirmed'} or item_status not in {'shipped', 'unshipped', 'shipping'}:
            raise ReportImportError(f'Unsupported order/item status on row {number}; no data imported.')
        try:
            bought = datetime.fromisoformat(raw['purchase-date'].strip().replace('Z', '+00:00'))
            if bought.tzinfo is None:
                raise ValueError()
            day = bought.astimezone(timezone.utc).date()
            qty = int(raw['quantity'])
            amount = Decimal(raw['item-price'])
            if qty <= 0 or not amount.is_finite() or amount < 0 or amount > Decimal('99999999.99'):
                raise ValueError()
        except (ValueError, InvalidOperation):
            raise ReportImportError(f'Invalid quantity, price or timestamp on row {number}; no data imported.') from None
        if not start <= day <= end:
            raise ReportImportError('Report contains orders outside the verified request dates.')
        sku, asin, currency, order_id = (raw[k].strip() for k in ('sku', 'asin', 'currency', 'amazon-order-id'))
        if not sku or len(sku) > 100 or not re.fullmatch(r'[A-Z0-9]{10}', asin) or not re.fullmatch(r'[A-Z]{3}', currency) or not order_id:
            raise ReportImportError(f'Missing/invalid sales identifiers on row {number}.')
        item_id = (raw.get('order-item-id') or '').strip()
        identity = (order_id, item_id) if item_id else (order_id, sku)
        signature = (sku, asin, day, currency, qty, amount)
        if identity in identities:
            if item_id and identities[identity] == signature:
                counts['duplicates'] += 1
                continue
            raise ReportImportError('Ambiguous repeated order item; cannot safely count this report.')
        identities[identity] = signature
        key = (sku, day)
        row = rows.setdefault(key, {'sku': sku, 'asin': asin, 'date': day, 'currency': currency,
                                   'units': 0, 'items': 0, 'orders': 0, 'revenue': Decimal(0)})
        if row['asin'] != asin or row['currency'] != currency:
            raise ReportImportError('Conflicting ASIN or currency for a SKU/day.')
        row['units'] += qty
        row['items'] += 1
        # item-price already represents the line total: never multiply it by quantity.
        row['revenue'] += amount
        orders[key].add(order_id)
        currencies.add(currency)
        counts['included_items'] += 1
    if len(currencies) > 1:
        raise ReportImportError('Multiple currencies in one marketplace report; manual review required.')
    for key, row in rows.items():
        row['orders'] = len(orders[key])
    return list(rows.values()), counts


def download_document(api, document_id, http_get=requests.get):
    document = api.get('reports/2021-06-30/documents/' + document_id) or {}
    url = document.get('url', '')
    if not url.startswith('https://'):
        raise ReportImportError('Amazon did not supply a secure document URL.')
    try:
        with http_get(url, timeout=(10, 60), stream=True) as response:
            response.raise_for_status()
            chunks, size = [], 0
            for chunk in response.iter_content(65536):
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ReportImportError('Report is too large.')
                chunks.append(chunk)
        data = b''.join(chunks)
    except requests.RequestException:
        raise ReportImportError('Amazon report download failed; retry later.') from None
    if document.get('compressionAlgorithm') == 'GZIP' or data[:2] == b'\x1f\x8b':
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
            data = compressed.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ReportImportError('Decompressed report is too large.')
    return data


def import_snapshot(conn, marketplace, start, end, rows, backup_path):
    if not rows:
        raise ReportImportError('No eligible orders in this report. Review required; existing metrics were not changed.')
    cursor = conn.cursor(dictionary=True)
    lock = 'sales-report-' + marketplace
    locked = False
    try:
        cursor.execute('SELECT GET_LOCK(%s,0) AS acquired', (lock,))
        locked = cursor.fetchone()['acquired'] == 1
        if not locked:
            raise ReportImportError('Another sales report import is running for this marketplace.')
        conn.commit()
        conn.start_transaction()
        cursor.execute('SELECT sku_id,seller_sku,asin FROM skus WHERE marketplace_id=%s FOR UPDATE', (marketplace,))
        skus = {r['seller_sku']: r for r in cursor.fetchall()}
        cursor.execute('SELECT om.* FROM order_metrics om JOIN skus s ON s.sku_id=om.sku_id '
                       'WHERE s.marketplace_id=%s AND om.metric_date BETWEEN %s AND %s FOR UPDATE', (marketplace, start, end))
        before = cursor.fetchall()
        # Per-attempt snapshots retain the original values even after a crash/retry.
        save_state(Path(backup_path), {'marketplace': marketplace, 'start': str(start), 'end': str(end),
                                     'metrics_before': [dict(r, metric_date=str(r['metric_date']), total_sales=str(r['total_sales'])) for r in before],
                                     'skus_before': list(skus.values())})
        for row in rows:
            existing = skus.get(row['sku'])
            if existing and existing['asin'] and existing['asin'] != row['asin']:
                raise ReportImportError('Existing SKU has a different ASIN; import stopped without changes.')
            if not existing:
                cursor.execute('INSERT INTO skus(seller_sku,asin,marketplace_id,item_condition) VALUES(%s,%s,%s,%s)',
                               (row['sku'], row['asin'], marketplace, 'New'))
                existing = skus[row['sku']] = {'sku_id': cursor.lastrowid, 'asin': row['asin']}
            elif not existing['asin']:
                cursor.execute('UPDATE skus SET asin=%s WHERE sku_id=%s', (row['asin'], existing['sku_id']))
                existing['asin'] = row['asin']
        # A complete report is a replacement snapshot for this marketplace/window.
        # Zero previously stored SKU/days absent from the new snapshot (e.g. cancellations).
        cursor.execute('UPDATE order_metrics om JOIN skus s ON s.sku_id=om.sku_id '
                       'SET om.unit_count=0,om.order_item_count=0,om.order_count=0,om.total_sales=0 '
                       'WHERE s.marketplace_id=%s AND om.metric_date BETWEEN %s AND %s', (marketplace, start, end))
        for row in rows:
            cursor.execute('INSERT INTO order_metrics(sku_id,metric_date,unit_count,order_item_count,order_count,total_sales,currency_code) '
                           'VALUES(%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE '
                           'unit_count=VALUES(unit_count),order_item_count=VALUES(order_item_count),order_count=VALUES(order_count),'
                           'total_sales=VALUES(total_sales),currency_code=VALUES(currency_code)',
                           (skus[row['sku']]['sku_id'], row['date'], row['units'], row['items'], row['orders'], row['revenue'], row['currency']))
        conn.commit()
        return {'rows': len(rows), 'units': sum(r['units'] for r in rows)}
    except Exception:
        conn.rollback()
        raise
    finally:
        if locked:
            cursor.execute('SELECT RELEASE_LOCK(%s)', (lock,))
            cursor.fetchone()
        cursor.close()


def process_step(api, state, import_report):
    """One create/poll/import step; never infer zero sales from CANCELLED/FATAL."""
    item = next((w for w in state['windows'] if w['status'] != 'IMPORTED'), None)
    if item is None:
        state['status'] = 'DONE'
        return state
    market = state['marketplace']
    if not item.get('report_id'):
        result = api.post(ENDPOINT, json_data={'reportType': REPORT_TYPE, 'marketplaceIds': [market],
                          'dataStartTime': timestamp(item['start']), 'dataEndTime': timestamp(item['end'], True)}) or {}
        if not result.get('reportId'):
            raise ReportImportError('Amazon did not return a report ID.')
        item.update(report_id=result['reportId'], status='IN_QUEUE')
        return state
    report = api.get(ENDPOINT + '/' + item['report_id']) or {}
    def same_time(actual, expected):
        try:
            a = datetime.fromisoformat(actual.replace('Z', '+00:00'))
            b = datetime.fromisoformat(expected.replace('Z', '+00:00'))
            return a.tzinfo is not None and a == b
        except (ValueError, AttributeError):
            return False
    if (report.get('reportType') != REPORT_TYPE or report.get('marketplaceIds') != [market]
            or not same_time(report.get('dataStartTime'), timestamp(item['start']))
            or not same_time(report.get('dataEndTime'), timestamp(item['end'], True))):
        raise ReportImportError('Amazon report metadata does not match the requested marketplace and dates.')
    status = report.get('processingStatus')
    item['status'] = status
    if status in ('FATAL', 'CANCELLED'):
        raise ReportImportError('Amazon did not produce the report (' + status + '); no metrics were changed.')
    if status not in ('DONE', 'IN_QUEUE', 'IN_PROGRESS'):
        raise ReportImportError('Unknown Amazon report status.')
    if status == 'DONE':
        if not report.get('reportDocumentId'):
            raise ReportImportError('Completed report has no document.')
        item['result'] = import_report(report, item)
        item['status'] = 'IMPORTED'
        if all(w['status'] == 'IMPORTED' for w in state['windows']):
            state['status'] = 'DONE'
    return state
