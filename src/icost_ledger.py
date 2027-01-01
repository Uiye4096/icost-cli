"""Local request ledger: requestId -> record mapping without visible remark markers.

v1.2.4 removes the default ``icost-cli:<request-id>`` remark watermark from
``icost record add``.  Idempotency and readback identification now live in a
private local JSON index instead of the user-visible remark ("request-ledger.json"
inside the CLI state directory; ``ICOST_REQUEST_LEDGER_PATH`` overrides it for
tests).  Historical records that still carry the old marker prefix are matched
by the record matcher, and are recorded here once recognised.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

from icost_reader import IcostError

LEDGER_ENV = 'ICOST_REQUEST_LEDGER_PATH'
LEDGER_FILENAME = 'request-ledger.json'
LEDGER_VERSION = 1
# The visible-remark independent identity fields of a stored record.
FINGERPRINT_FIELDS = ('bookId', 'type', 'amount', 'accountId', 'categoryId', 'timestamp', 'remark')


def ledger_path(directory):
    override = os.environ.get(LEDGER_ENV)
    if override:
        return Path(override).expanduser()
    return Path(directory) / LEDGER_FILENAME


def _normalize_book(value):
    return 'default' if value in (None, '', 'default') else value


def _normalize_decimal(value):
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return str(value)
    if not amount.is_finite():
        return str(value)
    text = format(amount, 'f')
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    if text in ('', '-0'):
        text = '0'
    return text


def _normalize_timestamp(value):
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if number.is_integer():
        return int(number)
    return round(number, 3)


def fingerprint(record):
    """Stable SHA-256 over the visible-remark independent record identity.

    Fields: bookId, type, amount, accountId, categoryId, timestamp, remark
    (normalised so null/"" default-book ids and trailing decimal zeros do not
    change the digest).
    """
    payload = {
        'bookId': _normalize_book(record.get('bookId')),
        'type': record.get('type'),
        'amount': _normalize_decimal(record.get('amount')),
        'accountId': record.get('accountId') or None,
        'categoryId': record.get('categoryId') or None,
        'timestamp': _normalize_timestamp(record.get('timestamp')),
        'remark': record.get('remark') or '',
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return 'sha256:' + hashlib.sha256(encoded).hexdigest()


def _require_regular(path):
    if path.is_symlink():
        raise IcostError('UNSAFE_STATE_PATH', 'Request ledger cannot be a symbolic link')
    if not path.exists():
        return False
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        raise IcostError('UNSAFE_STATE_PATH', 'Request ledger must be a single-link regular file owned by the current user')
    return True


def _ensure_parent(path):
    parent = path.parent
    if parent.is_symlink():
        raise IcostError('UNSAFE_STATE_PATH', 'Request ledger directory cannot be a symbolic link')
    if not parent.exists():
        parent.mkdir(parents=True, mode=0o700)
        parent.chmod(0o700)
    elif not parent.is_dir() or parent.stat().st_uid != os.getuid():
        raise IcostError('UNSAFE_STATE_PATH', 'Request ledger directory must be owned by the current user')


def _empty():
    return {'version': LEDGER_VERSION, 'requests': {}}


def _validate(payload):
    if (not isinstance(payload, dict) or payload.get('version') != LEDGER_VERSION or
            not isinstance(payload.get('requests'), dict)):
        raise IcostError('STATE_FORMAT_UNSUPPORTED',
                         'Unrecognized request ledger layout; preserve it and do not replay requests')
    for key, entry in payload['requests'].items():
        if (not isinstance(key, str) or not key or not isinstance(entry, dict) or
                not isinstance(entry.get('recordId'), str) or not entry['recordId'] or
                not isinstance(entry.get('fingerprint'), str) or not entry['fingerprint'] or
                not isinstance(entry.get('createdAt'), str) or not entry['createdAt']):
            raise IcostError('STATE_FORMAT_UNSUPPORTED',
                             'Unrecognized request ledger entry; preserve it and do not replay requests')
    return payload


def load(directory):
    path = ledger_path(directory)
    if not _require_regular(path):
        return _empty()
    try:
        text = path.read_text(encoding='utf-8')
    except OSError as error:
        raise IcostError('STATE_UNAVAILABLE', 'Request ledger could not be read') from error
    try:
        payload = json.loads(text)
    except ValueError as error:
        raise IcostError('STATE_FORMAT_UNSUPPORTED',
                         'Request ledger is not valid JSON; preserve it and do not replay requests') from error
    return _validate(payload)


def save(directory, payload):
    _validate(payload)
    path = ledger_path(directory)
    _require_regular(path)
    _ensure_parent(path)
    if path.is_symlink():
        raise IcostError('UNSAFE_STATE_PATH', 'Request ledger cannot be a symbolic link')
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + '\n'
    descriptor, temporary = tempfile.mkstemp(prefix='.request-ledger-', suffix='.tmp', dir=str(path.parent))
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        try:
            directory_fd = os.open(str(path.parent), os.O_RDONLY)
        except OSError:
            directory_fd = None
        if directory_fd is not None:
            try:
                os.fsync(directory_fd)
            except OSError:
                pass
            finally:
                os.close(directory_fd)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    try:
        path.chmod(0o600)
    except OSError:
        pass


def lookup(ledger, request_id):
    entry = ledger.get('requests', {}).get(request_id)
    return dict(entry) if entry is not None else None


def remember(ledger, request_id, record, *, created_at=None):
    entry = {
        'recordId': record['id'],
        'fingerprint': fingerprint(record),
        'createdAt': created_at or dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    ledger.setdefault('requests', {})[request_id] = entry
    return dict(entry)


def matches(entry, record):
    return bool(entry and record and record.get('id') == entry.get('recordId') and
                entry.get('fingerprint') == fingerprint(record))
