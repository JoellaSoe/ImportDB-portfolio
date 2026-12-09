"""Request and download one restock report per morning for Germany and the UK."""
import argparse
import gzip
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from fba_restock import (MARKETS, MAX_BYTES, REPORT_TYPE, REPORTS, cache_directory,
                         local_today, parse_restock, read_encrypted, save_encrypted)


def load_environment():
    # Keep the worker independent of Flask, database connections and web startup.
    root = Path(__file__).resolve().parent.parent
    inherited = set(os.environ)
    for path in (root / '.env', root / 'current_app' / '.env'):
        if not path.exists():
            continue
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            match = re.match(r'^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$', line)
            if not match:
                continue
            key, value = match.groups()
            if value.startswith(('"', "'")) and value.endswith(value[0]):
                value = value[1:-1]
            else:
                value = re.split(r'\s+#', value, maxsplit=1)[0].strip()
            if key not in inherited:
                os.environ[key] = value


class RestockAPI:
    def __init__(self):
        self.token = None

    def call(self, path, body=None, params=None):
        if not self.token:
            payload = urllib.parse.urlencode({'grant_type': 'refresh_token',
                'client_id': os.environ['AMAZON_CLIENT_ID'], 'client_secret': os.environ['AMAZON_CLIENT_SECRET'],
                'refresh_token': os.environ['AMAZON_REFRESH_TOKEN']}).encode()
            request = urllib.request.Request('https://api.amazon.com/auth/o2/token', data=payload,
                headers={'Content-Type': 'application/x-www-form-urlencoded'})
            with urllib.request.urlopen(request, timeout=30) as response:
                self.token = json.load(response)['access_token']
        url = 'https://sellingpartnerapi-eu.amazon.com/' + path
        if params:
            url += '?' + urllib.parse.urlencode(params)
        request = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
            headers={'x-amz-access-token': self.token, 'Content-Type': 'application/json'})
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)

    def download(self, document_id):
        document = self.call('reports/2021-06-30/documents/' + urllib.parse.quote(document_id, safe=''))
        if urllib.parse.urlparse(document['url']).scheme != 'https':
            raise ValueError('Report download must use HTTPS.')
        with urllib.request.urlopen(document['url'], timeout=60) as response:
            payload = response.read(MAX_BYTES + 1)
        if len(payload) > MAX_BYTES:
            raise ValueError('Report is too large.')
        if document.get('compressionAlgorithm') == 'GZIP':
            import io
            with gzip.GzipFile(fileobj=io.BytesIO(payload)) as stream:
                payload = stream.read(MAX_BYTES + 1)
        elif document.get('compressionAlgorithm'):
            raise ValueError('Unknown report compression.')
        return payload


@contextmanager
def worker_lock(directory):
    directory.mkdir(parents=True, exist_ok=True)
    handle = (directory / '.worker.lock').open('a+b')
    acquired = False
    try:
        if os.name == 'nt':
            import msvcrt
            handle.write(b'0'); handle.flush(); handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1); acquired = True
            except OSError:
                pass
        else:
            import fcntl
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB); acquired = True
            except BlockingIOError:
                pass
        yield acquired
    finally:
        if acquired and os.name == 'nt':
            handle.seek(0); msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        handle.close()


def step(api, directory, market, day):
    snapshot_path = directory / f'{day}-{market}.enc'
    if snapshot_path.exists():
        return True
    state_path = directory / f'pending-{day}-{market}.enc'
    state = read_encrypted(state_path) or {'date': day, 'marketplaceId': market}
    if not state.get('reportId'):
        if state.get('requestStarted'):
            # Recover a report whose create response was interrupted.
            reports = api.call(REPORTS, params={'reportTypes': REPORT_TYPE,
                'marketplaceIds': market, 'createdSince': state['requestStarted'], 'pageSize': 100})
            matches = [r for r in reports.get('reports', []) if r.get('reportType') == REPORT_TYPE and r.get('marketplaceIds') == [market]]
            if not matches:
                # Give Amazon time to expose an accepted create request before retrying.
                started = datetime.fromisoformat(state['requestStarted'])
                if (datetime.now(timezone.utc) - started).total_seconds() >= 120:
                    state.pop('requestStarted', None)
                    save_encrypted(state_path, state)
                return False
            state['reportId'] = matches[0]['reportId']
        else:
            state['requestStarted'] = datetime.now(timezone.utc).isoformat()
            save_encrypted(state_path, state)
            response = api.call(REPORTS, {'reportType': REPORT_TYPE, 'marketplaceIds': [market]})
            state['reportId'] = response['reportId']
        save_encrypted(state_path, state)
        return False
    report = api.call(REPORTS + '/' + urllib.parse.quote(state['reportId'], safe=''))
    if report.get('reportType') != REPORT_TYPE or report.get('marketplaceIds') != [market]:
        raise ValueError('Amazon report identity mismatch.')
    status = report.get('processingStatus')
    if status in {'IN_QUEUE', 'IN_PROGRESS'}:
        return False
    if status != 'DONE':
        raise ValueError('Amazon did not produce a completed report: ' + str(status))
    items = parse_restock(api.download(report['reportDocumentId']), market)
    save_encrypted(snapshot_path, {'date': day, 'marketplaceId': market, 'reportId': state['reportId'],
        'downloadedAt': datetime.now(timezone.utc).isoformat(), 'items': items})
    state_path.unlink(missing_ok=True)
    logging.info('%s restock snapshot saved: %s, %s SKUs', MARKETS[market], day, len(items))
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--max-minutes', type=int, default=45)
    parser.add_argument('--once', action='store_true', help='Advance each report by one step.')
    parser.add_argument('--log-path', help='Write safe progress messages to this log file.')
    args = parser.parse_args()
    load_environment()
    if args.log_path:
        Path(args.log_path).parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s', filename=args.log_path)
    directory = cache_directory()
    with worker_lock(directory) as acquired:
        if not acquired:
            logging.info('Another restock worker is running.'); return 0
        day = local_today().isoformat()
        api = RestockAPI(); pending = set(MARKETS); failures = set()
        deadline = time.monotonic() + args.max_minutes * 60
        while pending:
            for market in list(pending):
                try:
                    if step(api, directory, market, day):
                        pending.remove(market)
                except Exception as error:
                    # Exceptions may carry credentials or a presigned download URL.
                    logging.error('%s report step failed: %s%s', MARKETS[market], type(error).__name__,
                        ' HTTP ' + str(error.code) if isinstance(error, urllib.error.HTTPError) else '')
                    api.token = None
                    if isinstance(error, ValueError) or isinstance(error, urllib.error.HTTPError) and error.code in {400, 403, 404}:
                        failures.add(market); pending.remove(market)
            if args.once or not pending:
                break
            if time.monotonic() >= deadline:
                logging.error('Reports not ready before timeout; saved checkpoints can resume.'); return 1
            time.sleep(20)
        return 0 if (not pending or args.once) and not failures else 1


if __name__ == '__main__':
    raise SystemExit(main())
