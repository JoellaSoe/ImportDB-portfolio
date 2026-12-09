"""Owner-only, read-only analytics over SKU-level order metrics."""
import logging
import json
import os
import re
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from db import get_db

sales_bp = Blueprint('sales_dashboard', __name__)
OWNER_ID = '13'
MARKETS = {
    'ATVPDKIKX0DER': 'United States', 'A1PA6795UKMFR9': 'Germany',
    'A1F83G8C2ARO7P': 'United Kingdom', 'A13V1IB3VIYZZH': 'France',
    'A1RKKUPIHCS9HS': 'Spain', 'APJ6JRA9NG5V4': 'Italy',
    'AMEN7PMS3EDWL': 'Belgium', 'A1805IZSGTT6HS': 'Netherlands',
    'A28R8C7NBKEWEA': 'Ireland',
    'A2NODRKZP88ZB9': 'Sweden', 'A1C3SOZRARQ6R3': 'Poland',
    'A33AVAJ2PDY3EV': 'Turkey', 'A2EUQ1WTGCTBG2': 'Canada',
    'A1AM78C64UM0Y8': 'Mexico',
}


def query(sql, params=()):
    conn = get_db()
    if conn is None:
        raise RuntimeError('Sales database unavailable')
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(sql, params)
        return cursor.fetchall()
    finally:
        cursor.close()


def coverage():
    # Avoid a full historical scan on every filter change.
    key = ('sales_dashboard_coverage', bool(current_app.config.get('USE_CLONE')))
    cached = current_app.extensions.get(key)
    marker = report_directory() / '.coverage-version'
    version = marker.read_text() if marker.exists() else ''
    if cached and len(cached) == 3 and cached[2] == version and time.monotonic() - cached[0] < 300:
        return cached[1]
    rows = query('SELECT currency_code, MIN(metric_date) AS first_date, '
                 'MAX(metric_date) AS latest_date FROM order_metrics GROUP BY currency_code')
    markets = query('SELECT DISTINCT marketplace_id FROM skus ORDER BY marketplace_id')
    data = {'first': min((r['first_date'] for r in rows), default=None),
            'latest': max((r['latest_date'] for r in rows), default=None),
            'currencies': sorted(r['currency_code'] for r in rows),
            'markets': [(market, MARKETS.get(market, market)) for market in
                        sorted({r['marketplace_id'] for r in markets} | {'A28R8C7NBKEWEA'})]}
    current_app.extensions[key] = (time.monotonic(), data, version)
    return data


def parse_filters(args, metadata):
    end_default = metadata['latest'] or date.today()
    start_default = end_default - timedelta(days=29)
    errors = []
    f = {name: args.get(name, '').strip() for name in
         ('q', 'marketplace', 'currency', 'min_units', 'max_units', 'min_orders', 'min_items', 'min_sales')}
    f['sort'] = args.get('sort', 'units')
    for key, default in [('start', start_default), ('end', end_default)]:
        try:
            f[key] = date.fromisoformat(args.get(key) or default.isoformat())
        except ValueError:
            f[key] = default
            errors.append('Use a valid date for ' + key + '.')
    if f['start'] > f['end']:
        errors.append('The start date must be before the end date.')
    if (f['end'] - f['start']).days > 730:
        errors.append('Choose a date range of up to two years.')
    if len(f['q']) > 200:
        errors.append('Keep the search to 200 characters or fewer.')
    if f['marketplace'] and f['marketplace'] not in dict(metadata['markets']):
        errors.append('Choose a valid marketplace.')
    if f['currency'] and f['currency'] not in metadata['currencies']:
        errors.append('Choose a valid currency.')
    for key in ('min_units', 'max_units', 'min_orders', 'min_items', 'min_sales'):
        if f[key]:
            try:
                value = Decimal(f[key])
                if not value.is_finite() or value < 0 or value > 10**12 or (key != 'min_sales' and value != int(value)):
                    raise ValueError()
            except (InvalidOperation, ValueError, OverflowError):
                errors.append('Enter a valid nonnegative ' + key.replace('_', ' ') + '.')
    if f['sort'] not in ('units', 'orders', 'items', 'sales'):
        errors.append('Choose a valid ranking metric.')
    if (f['sort'] == 'sales' or f['min_sales']) and not f['currency']:
        errors.append('Select one currency to rank or filter by revenue.')
    if not errors and f['min_units'] and f['max_units'] and Decimal(f['min_units']) > Decimal(f['max_units']):
        errors.append('Minimum units cannot exceed maximum units.')
    return f, errors


def load_sales(f, metadata):
    where = ['om.metric_date BETWEEN %s AND %s']
    params = [f['start'], f['end']]
    for key, column in [('marketplace', 's.marketplace_id'), ('currency', 'om.currency_code')]:
        if f[key]:
            where.append(column + ' = %s')
            params.append(f[key])
    if f['q']:
        where.append('(s.asin LIKE %s OR s.seller_sku LIKE %s OR EXISTS '
                     '(SELECT 1 FROM ProductInfo p WHERE p.ASIN=s.asin AND p.ProductTitle LIKE %s))')
        params.extend(['%' + f['q'] + '%'] * 3)
    common = ' FROM order_metrics om JOIN skus s ON s.sku_id=om.sku_id WHERE ' + ' AND '.join(where)
    having, hparams = [], []
    for key, aggregate, operator in [('min_units', 'SUM(om.unit_count)', '>='),
                                      ('max_units', 'SUM(om.unit_count)', '<='),
                                      ('min_orders', 'SUM(om.order_count)', '>='),
                                      ('min_items', 'SUM(om.order_item_count)', '>='),
                                      ('min_sales', 'SUM(om.total_sales)', '>=')]:
        if f[key]:
            having.append(aggregate + ' ' + operator + ' %s')
            hparams.append(Decimal(f[key]))
    revenue = 'SUM(om.total_sales)' if f['currency'] else 'NULL'
    order = {'units': 'units', 'orders': 'orders', 'items': 'items', 'sales': 'revenue'}[f['sort']]
    ranked = query('SELECT s.asin, SUM(om.unit_count) AS units, SUM(om.order_count) AS orders, '
                   'SUM(om.order_item_count) AS items, ' + revenue + ' AS revenue' + common +
                   ' GROUP BY s.asin' + (' HAVING ' + ' AND '.join(having) if having else '') +
                   ' ORDER BY ' + order + ' DESC, s.asin ASC', tuple(params + hparams))
    totals = {'units': sum(int(r['units'] or 0) for r in ranked),
              'orders': sum(int(r['orders'] or 0) for r in ranked), 'asins': len(ranked), 'revenue': {}}
    chart = []
    if ranked:
        ids = [r['asin'] for r in ranked]
        placeholders = ','.join(['%s'] * len(ids))
        # Aggregate ProductInfo separately so variants cannot multiply sales rows.
        products = query('SELECT ASIN, MIN(ProductTitle) AS title, MIN(Image) AS image '
                         'FROM ProductInfo WHERE ASIN IN (' + placeholders + ') GROUP BY ASIN', tuple(ids))
        titles = {r['ASIN']: r for r in products}
        for row in ranked:
            row.update(titles.get(row['asin'], {'title': '', 'image': ''}))
        daily = query('SELECT om.metric_date, om.currency_code, SUM(om.unit_count) AS units, '
                      'SUM(om.order_count) AS orders, SUM(om.total_sales) AS revenue' + common +
                      ' AND s.asin IN (' + placeholders + ') GROUP BY om.metric_date, om.currency_code '
                      'ORDER BY om.metric_date', tuple(params + ids))
        bydate = {}
        for row in daily:
            day = bydate.setdefault(row['metric_date'], {'units': 0, 'orders': 0, 'revenue': {}})
            day['units'] += int(row['units'] or 0)
            day['orders'] += int(row['orders'] or 0)
            currency = row['currency_code']
            day['revenue'][currency] = float(row['revenue'] or 0)
            totals['revenue'][currency] = totals['revenue'].get(currency, Decimal(0)) + (row['revenue'] or Decimal(0))
        day = f['start']
        while day <= f['end']:
            in_coverage = metadata['first'] <= day <= metadata['latest']
            value = bydate.get(day, {'units': 0, 'orders': 0, 'revenue': {}})
            chart.append({'date': day.isoformat(), 'units': value['units'] if in_coverage else None,
                          'orders': value['orders'] if in_coverage else None,
                          'revenue': value['revenue'] if in_coverage else None})
            day += timedelta(days=1)
    return ranked, totals, chart


@sales_bp.route('/sales-dashboard')
@login_required
def dashboard():
    if str(current_user.id) != OWNER_ID:
        abort(403)
    try:
        metadata = coverage()
        filters, errors = parse_filters(request.args, metadata)
        ranked, totals, chart = ([], {'units': 0, 'orders': 0, 'asins': 0, 'revenue': {}}, [])
        if not errors and metadata['latest']:
            ranked, totals, chart = load_sales(filters, metadata)
    except Exception:
        logging.exception('Sales dashboard query failed')
        abort(503, description='Sales data could not be loaded. Please try again.')
    try:
        page = max(1, int(request.args.get('page', 1)))
    except ValueError:
        page = 1
    pages = max(1, (len(ranked) + 49) // 50)
    page = min(page, pages)
    return render_template('sales_dashboard.html', filters=filters, errors=errors, metadata=metadata,
                           totals=totals, chart=chart, rows=ranked[(page-1)*50:page*50],
                           page=page, pages=pages, today=date.today(), report_jobs=report_jobs(),
                           backfill_start=date(datetime.now(timezone.utc).year, 1, 1),
                           backfill_end=datetime.now(timezone.utc).date()-timedelta(days=1))


def report_directory():
    return Path(os.getenv('SALES_REPORT_STATE_DIR') or Path(current_app.instance_path) / 'sales-report-jobs')


@sales_bp.route('/sales-dashboard/euro-total', methods=['POST'])
@login_required
def converted_revenue():
    if str(current_user.id) != OWNER_ID:
        abort(403)
    from sales_exchange_rates import euro_total, get_rates
    amounts = request.get_json(silent=True)
    try:
        # Validate before network access; EUR-only and empty totals need no feed.
        euro_total(amounts, {currency: '1' for currency in amounts} if isinstance(amounts, dict) else {})
        if isinstance(amounts, dict) and all(currency == 'EUR' for currency in amounts):
            result = {'total': euro_total(amounts, {'EUR': '1'}), 'date': None, 'cached_fallback': False}
        else:
            rates = get_rates(Path(current_app.instance_path) / 'euro-exchange-rates.json')
            result = {'total': euro_total(amounts, rates['rates']), 'date': rates['date'],
                      'cached_fallback': bool(rates.get('refresh_failed'))}
        response = jsonify(result)
    except ValueError as error:
        response = jsonify(error=str(error))
        response.status_code = 503
    response.headers['Cache-Control'] = 'no-store'
    return response


def report_jobs():
    from sales_report_worker import target
    config = current_app.config['CLONE_DB'] if current_app.config.get('USE_CLONE') else current_app.config['NEW_DB']
    jobs = []
    for path in report_directory().glob('*.json'):
        try:
            state = json.loads(path.read_text(encoding='utf-8'))
            if state.get('target') == target(config):
                state['market_label'] = MARKETS.get(state['marketplace'], state['marketplace'])
                state['imported'] = sum(w['status'] == 'IMPORTED' for w in state['windows'])
                jobs.append(state)
        except (ValueError, KeyError, OSError):
            logging.warning('Could not read a sales report job state')
    return sorted(jobs, key=lambda j: j['created'], reverse=True)[:20]


def start_report_worker():
    directory = report_directory()
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    env = os.environ.copy()
    config = current_app.config['CLONE_DB'] if current_app.config.get('USE_CLONE') else current_app.config['NEW_DB']
    # Pass credentials through the private environment, never command arguments/state files.
    for key in ('host', 'user', 'password', 'database', 'port'):
        env['DB_' + {'database': 'NAME'}.get(key, key.upper())] = str(config[key])
    env['USE_CLONE'] = '0'
    options = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {'start_new_session': True}
    with (directory / 'worker.log').open('ab') as output:
        os.chmod(directory / 'worker.log', 0o600)
        subprocess.Popen([sys.executable, str(Path(__file__).with_name('sales_report_worker.py')),
                          '--apply', '--state-dir', str(directory), '--max-minutes', '60'],
                         cwd=current_app.root_path, env=env, stdout=output, stderr=output, **options)


@sales_bp.route('/sales-dashboard/reports', methods=['POST'])
@login_required
def request_reports():
    if str(current_user.id) != OWNER_ID:
        abort(403)
    from sales_reports import ReportImportError, save_state
    from sales_report_worker import enqueue, target
    config = current_app.config['CLONE_DB'] if current_app.config.get('USE_CLONE') else current_app.config['NEW_DB']
    try:
        job_id = request.form.get('resume', '')
        if job_id:
            if not re.fullmatch(r'[a-f0-9]{32}', job_id):
                raise ReportImportError('Invalid report job.')
            path = report_directory() / (job_id + '.json')
            if not path.exists():
                raise ReportImportError('Report job not found.')
            state = json.loads(path.read_text(encoding='utf-8'))
            if state['target'] != target(config):
                raise ReportImportError('This report job belongs to a different database.')
            if state['status'] == 'ERROR':
                for window in state['windows']:
                    if window['status'] in ('CANCELLED', 'FATAL'):
                        window.pop('report_id', None)
                        window['status'] = 'WAITING'
                state.update(status='QUEUED', failures=0, next_step=0)
                state.pop('error', None)
                save_state(path, state)
        else:
            start = date.fromisoformat(request.form.get('start', ''))
            end = date.fromisoformat(request.form.get('end', ''))
            enqueue(report_directory(), request.form.get('marketplace', ''), start, end, config)
        start_report_worker()
        flash('Report job queued. Refresh to follow progress; Amazon generation runs in the background.', 'success')
    except (ReportImportError, ValueError) as error:
        flash(str(error), 'danger')
    except Exception:
        logging.exception('Could not start sales report worker')
        flash('Could not start the report worker. Check the server log and resume the queued job.', 'danger')
    return redirect(url_for('sales_dashboard.dashboard'))
