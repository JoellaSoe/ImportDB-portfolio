"""Shared descriptions for Amazon listing error codes."""
import re

from fba_restock import read_encrypted, save_encrypted
from fba_restock_worker import worker_lock


MAX_DESCRIPTION_LENGTH = 1000
DEFAULT_DESCRIPTIONS = {
    '18304': 'Your account does not qualify, Due to your business being located outside of this store',
}


def error_description_code(value):
    code = str(value or '').strip().upper()
    return code if re.fullmatch(r'[A-Z0-9_.-]{1,80}', code) else ''


def read_error_descriptions(directory):
    path = directory / 'error-descriptions' / 'entries.enc'
    return {**DEFAULT_DESCRIPTIONS, **(read_encrypted(path) or {})}


def save_error_description(directory, code, description):
    code = error_description_code(code)
    if not code:
        raise ValueError('Enter a valid Amazon error code.')
    if description is not None:
        description = description.strip()
        if not 1 <= len(description) <= MAX_DESCRIPTION_LENGTH:
            raise ValueError(f'Enter a description of 1 to {MAX_DESCRIPTION_LENGTH} characters.')

    directory = directory / 'error-descriptions'
    path = directory / 'entries.enc'
    with worker_lock(directory) as acquired:
        if not acquired:
            raise BlockingIOError('Error descriptions are being updated.')
        descriptions = read_encrypted(path) or {}
        if description is None and code not in DEFAULT_DESCRIPTIONS:
            descriptions.pop(code, None)
        else:
            descriptions[code] = description or ''
        save_encrypted(path, descriptions)
