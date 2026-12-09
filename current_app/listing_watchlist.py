"""Shared listing watches stored alongside the encrypted review snapshots."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fba_restock import read_encrypted, save_encrypted
from fba_restock_worker import worker_lock


CHECK_INTERVAL = timedelta(minutes=30)


def listing_key(row):
    return row['market'], row['sku'], row['asin']


def error_count(row):
    return sum(issue.get('severity') == 'ERROR' for issue in row['issues'])


def read_watchlist(directory):
    return read_encrypted(directory / 'watchlist' / 'entries.enc') or []


@contextmanager
def edit_watchlist(directory):
    with worker_lock(directory / 'watchlist') as acquired:
        if not acquired:
            raise BlockingIOError('The watchlist is being updated.')
        entries = read_watchlist(directory)
        yield entries
        save_encrypted(directory / 'watchlist' / 'entries.enc', entries)


def add_watch(directory, row, title):
    with edit_watchlist(directory) as entries:
        if not any(listing_key(entry) == listing_key(row) for entry in entries):
            entries.append({
                'id': uuid4().hex, 'market': row['market'], 'sku': row['sku'], 'asin': row['asin'],
                'title': title, 'started_buyable': 'BUYABLE' in row['status'],
                'started_with_errors': error_count(row) > 0,
            })


def remove_watch(directory, watch_id):
    with edit_watchlist(directory) as entries:
        entries[:] = [entry for entry in entries if entry['id'] != watch_id]


def watches_due(entries, now=None):
    cutoff = (now or datetime.now(timezone.utc)) - CHECK_INTERVAL
    return [entry for entry in entries if not entry.get('checked_at')
            or datetime.fromisoformat(entry['checked_at']) <= cutoff]


def watch_recovery(entry):
    if entry.get('check_status') != 'checked':
        return []
    return [label for recovered, label in (
        (entry['buyable'] and not entry['started_buyable'], 'Buyable'),
        (entry['error_count'] == 0 and entry['started_with_errors'], 'Errors cleared'),
    ) if recovered]


def record_watch_checks(directory, results):
    checked_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
    with edit_watchlist(directory) as entries:
        for entry in entries:
            if entry['id'] not in results:
                continue
            status, row = results[entry['id']]
            entry.update(checked_at=checked_at, check_status=status)
            if status == 'checked':
                entry.update(buyable='BUYABLE' in row['status'], error_count=error_count(row))
                if watch_recovery(entry):
                    entry['ready_since'] = entry.get('ready_since') or checked_at
                else:
                    entry.pop('ready_since', None)
