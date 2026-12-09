"""Serial, resumable report worker. No web request waits for Amazon generation."""
import argparse
import hashlib
import json
import logging
import os
import time
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import mysql.connector
from dotenv import load_dotenv

from amazon_api import AmazonAPI
from sales_reports import (CHANNELS, NA, ReportImportError, download_document,
                           import_snapshot, make_windows, parse_orders, process_step, save_state)


@contextmanager
def worker_lock(directory):
    handle = (directory / '.worker.lock').open('a+b')
    acquired = False
    try:
        if os.name == 'nt':
            import msvcrt
            if handle.tell() == 0:
                handle.write(b'0'); handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                acquired = True
            except OSError:
                pass
        else:
            import fcntl
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except BlockingIOError:
                pass
        yield acquired
    finally:
        if acquired and os.name == 'nt':
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        handle.close()


def db_config():
    from config import Config
    return Config.CLONE_DB if Config.USE_CLONE else Config.NEW_DB


def target(config):
    return {key: config.get(key) for key in ('host', 'port', 'database')}


def enqueue(directory, market, start, end, config, job_id=None):
    if market not in CHANNELS:
        raise ReportImportError('Choose a supported marketplace.')
    windows = make_windows(start, end)
    for existing_path in Path(directory).glob('*.json'):
        try:
            existing = json.loads(existing_path.read_text(encoding='utf-8'))
            if (existing.get('status') in ('QUEUED', 'RUNNING') and existing.get('target') == target(config)
                    and existing.get('marketplace') == market
                    and [(w['start'], w['end']) for w in existing['windows']] == [(w['start'], w['end']) for w in windows]):
                return existing['id']
        except (ValueError, KeyError, OSError):
            continue
    job_id = job_id or uuid.uuid4().hex
    path = Path(directory) / (job_id + '.json')
    if path.exists():
        return job_id
    state = {'id': job_id, 'marketplace': market, 'status': 'QUEUED',
             'created': datetime.now(timezone.utc).isoformat(), 'target': target(config),
             'windows': windows, 'last_step': 0, 'next_step': 0, 'failures': 0}
    save_state(path, state)
    return job_id


def automatic_markets(config):
    conn = mysql.connector.connect(**config)
    cursor = conn.cursor()
    try:
        cursor.execute('SELECT DISTINCT marketplace_id FROM skus WHERE is_active=1')
        markets = [r[0] for r in cursor.fetchall() if r[0] in CHANNELS and r[0] != 'A33AVAJ2PDY3EV']
    finally:
        cursor.close(); conn.close()
    # Ireland is an enabled sales market even before its first SKU/report import.
    return sorted(set(markets) | {'A28R8C7NBKEWEA'})


def weekly_jobs(directory, config, today=None):
    today = today or datetime.now(ZoneInfo('Europe/Amsterdam')).date()
    this_monday = today - timedelta(days=today.weekday())
    start, end = this_monday - timedelta(days=7), this_monday - timedelta(days=1)
    for market in automatic_markets(config):
        job_id = hashlib.sha256(('weekly-' + json.dumps(target(config), sort_keys=True) + '-' + market + '-' + str(start)).encode()).hexdigest()[:32]
        enqueue(directory, market, start, end, config, job_id)


def daily_jobs(directory, config, today=None):
    today = today or datetime.now(ZoneInfo('Europe/Amsterdam')).date()
    end = today - timedelta(days=1)
    for market in automatic_markets(config):
        # Separate from old 30-day daily jobs, including ones already completed.
        job_id = hashlib.sha256(('daily-7d-' + json.dumps(target(config), sort_keys=True) + '-' + market + '-' + str(end)).encode()).hexdigest()[:32]
        enqueue(directory, market, end - timedelta(days=6), end, config, job_id)


def run(directory, config, once=False, max_minutes=60):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    with worker_lock(directory) as acquired:
        if not acquired:
            return
        deadline = time.monotonic() + max_minutes * 60
        apis = {}
        throttle = directory / '.last-api-step'
        while time.monotonic() < deadline:
            states = []
            for path in directory.glob('*.json'):
                try:
                    state = json.loads(path.read_text(encoding='utf-8'))
                except (ValueError, OSError):
                    logging.warning('Skipped unreadable sales report state file')
                    continue
                if state['target'] == target(config) and state['status'] in ('QUEUED', 'RUNNING'):
                    states.append((path, state))
            if not states:
                return
            states.sort(key=lambda pair: (pair[1].get('next_step', 0), pair[1].get('last_step', 0)))
            path, state = states[0]
            previous = float(throttle.read_text()) if throttle.exists() else 0
            wait = max(state.get('next_step', 0), previous + 65) - time.time()
            if wait > 0:
                if once:
                    return
                time.sleep(min(wait, 30))
                continue
            market = state['marketplace']
            region = 'na' if market in NA else 'eu'
            if region not in apis:
                apis[region] = AmazonAPI(region=region)
            api = apis[region]
            # Persist the throttle before network I/O, including failed/restarted steps.
            throttle.write_text(str(time.time()))
            state.update(status='RUNNING', last_step=time.time())
            save_state(path, state)
            def import_report(report, window):
                payload = download_document(api, report['reportDocumentId'])
                start, end = date.fromisoformat(window['start']), date.fromisoformat(window['end'])
                rows, counts = parse_orders(payload, market, start, end)
                conn = mysql.connector.connect(**config)
                try:
                    backup = directory / 'backups' / (state['id'] + '-' + window['start'] + '-' + uuid.uuid4().hex + '.json')
                    result = import_snapshot(conn, market, start, end, rows, backup)
                    (directory / '.coverage-version').write_text(uuid.uuid4().hex)
                    result['counts'] = counts
                    result['backup'] = str(backup)
                    return result
                finally:
                    conn.close()
            try:
                process_step(api, state, import_report)
                state.update(failures=0, next_step=time.time() + 65)
                state.pop('error', None)
            except ReportImportError as error:
                state.update(status='ERROR', error=str(error))
            except Exception as error:
                state['failures'] = state.get('failures', 0) + 1
                state['next_step'] = time.time() + min(3600, 120 * 2 ** min(state['failures'], 5))
                response = getattr(error, 'response', None)
                code = getattr(response, 'status_code', None)
                state['error'] = 'Report step failed' + (f' (HTTP {code})' if code else '') + '; retry scheduled.'
                if code in (400, 401, 403) or state['failures'] >= 6:
                    state.update(status='ERROR', error='Report step failed; check Amazon permissions/report availability, then resume.')
            save_state(path, state)
            logging.info('sales.report job=%s marketplace=%s status=%s imported_windows=%s',
                         state['id'], market, state['status'], sum(w['status'] == 'IMPORTED' for w in state['windows']))
            if once:
                return


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--state-dir', type=Path, default=Path(__file__).parent / 'instance/sales-report-jobs')
    parser.add_argument('--apply', action='store_true', help='Explicitly authorize report requests and metric imports')
    parser.add_argument('--daily', action='store_true', help='Queue the last 7 completed days for active marketplaces except Turkey')
    parser.add_argument('--weekly', action='store_true', help='Queue the previous Monday-Sunday for active marketplaces except Turkey')
    parser.add_argument('--once', action='store_true')
    parser.add_argument('--max-minutes', type=int, default=60)
    args = parser.parse_args()
    if not args.apply:
        parser.error('Use --apply to authorize requests and database imports.')
    load_dotenv(Path(__file__).parent / '.env')
    config = db_config()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    if args.daily:
        daily_jobs(args.state_dir, config)
    if args.weekly:
        weekly_jobs(args.state_dir, config)
    run(args.state_dir, config, args.once, args.max_minutes)


if __name__ == '__main__':
    main()
