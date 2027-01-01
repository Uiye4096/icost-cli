#!/usr/bin/env python3
"""Local iCost queries, original-currency writes and recoverable CSV imports."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import datetime as dt
from decimal import Decimal, InvalidOperation
import fcntl
import json
import math
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import time

import icost_ledger
from icost_reader import (IcostError, capture, capture_for_write, ALLOW_UNTESTED_APP_ENV,
                          ISSUES_URL, ISSUE_FEEDBACK_GUIDANCE, SUPPORTED_APP_SERIES,
                          SUPPORTED_SCHEMA, SUPPORTED_SCHEMAS, SUPPORTED_SCHEMA_TEXT)
from icost_currencies import CURRENCY_DIGITS, currency_code, currency_items

from icost_requests import (TEST_ID, TEST_NAME, TIMEZONE, RECORD_TYPES, request_id, amount_text, date_epoch,
                            resolve, resolve_book_ref, is_default_book, same_book_id, active_books, active_categories,
                            canonical, validate_write_options, marker, prepare, matching_record,
                            record_matches_intent, allowed_remarks, uses_embedded_marker, foreground_env)

API_VERSION = 2
STORE_ID = 0x49434F53
STORE_COLUMNS = ('request_id', 'intent', 'status', 'updated_at', 'record_id', 'last_error')
DEFAULT_READBACK_TIMEOUT = 10.0
DEFAULT_READBACK_INTERVAL = 0.5
NON_RETRYABLE_READBACK_CODES = ('READBACK_MISMATCH', 'DUPLICATE_RECORDS')


def utc_now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def state_directory():
    return Path(os.environ.get('ICOST_STATE_DIR', Path.home() / 'Library/Application Support/icost-cli'))


def private_state(directory):
    if directory.is_symlink():
        raise IcostError('UNSAFE_STATE_PATH', 'State directory cannot be a symbolic link')
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    if directory.stat().st_uid != os.getuid():
        raise IcostError('UNSAFE_STATE_PATH', 'State directory must belong to the current user')
    directory.chmod(0o700)


def validate_state_file(info):
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        raise IcostError('UNSAFE_STATE_PATH', 'State files must be single-link regular files owned by the current user')


def validate_store(connection):
    identity = connection.execute('PRAGMA application_id').fetchone()[0]
    version = connection.execute('PRAGMA user_version').fetchone()[0]
    columns = tuple(row[1] for row in connection.execute('PRAGMA table_info(operations)'))
    if (identity, version) not in ((STORE_ID, 1), (STORE_ID, 2), (0, 0)) or columns != STORE_COLUMNS:
        raise IcostError('STATE_FORMAT_UNSUPPORTED', 'Unrecognized operation journal; preserve it and do not initialize or replay requests')
    if version == 2:
        expected = ('batch_id', 'plan_hash', 'manifest', 'created_at')
        actual = tuple(row[1] for row in connection.execute('PRAGMA table_info(imports)'))
        if actual != expected:
            raise IcostError('STATE_FORMAT_UNSUPPORTED', 'Import journal layout is invalid; preserve the database')


@contextmanager
def operation_store(directory):
    private_state(directory)
    lock_path = directory / 'operations.lock'
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    connection = None
    try:
        validate_state_file(os.fstat(descriptor))
        os.fchmod(descriptor, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise IcostError('OPERATION_BUSY', 'Another submission holds the local operation lock') from error
        database = directory / 'operations.sqlite3'
        if database.is_symlink():
            raise IcostError('UNSAFE_STATE_PATH', 'Operation database cannot be a symbolic link')
        new_database = not database.exists()
        if not new_database:
            validate_state_file(database.stat())
        connection = sqlite3.connect(database)
        database.chmod(0o600)
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA synchronous=FULL')
        connection.execute('PRAGMA fullfsync=ON')
        if new_database:
            connection.execute('''CREATE TABLE operations (
                request_id TEXT PRIMARY KEY, intent TEXT NOT NULL, status TEXT NOT NULL,
                updated_at TEXT NOT NULL, record_id TEXT, last_error TEXT
            )''')
        validate_store(connection)
        # Migrate recognized layouts without replacing operations or pending attempts.
        if connection.execute('PRAGMA user_version').fetchone()[0] < 2:
            connection.execute('CREATE TABLE imports (batch_id TEXT PRIMARY KEY, plan_hash TEXT NOT NULL, manifest TEXT NOT NULL, created_at TEXT NOT NULL)')
        connection.execute(f'PRAGMA application_id={STORE_ID}')
        connection.execute('PRAGMA user_version=2')
        connection.commit()
        yield connection
    finally:
        if connection is not None:
            connection.close()
        os.close(descriptor)


def store_state(connection, identity, intent, status, record_id=None, error=None):
    connection.execute('''INSERT INTO operations VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(request_id) DO UPDATE SET status=excluded.status,
        updated_at=excluded.updated_at, record_id=excluded.record_id, last_error=excluded.last_error''',
        (identity, canonical(intent), status, utc_now(), record_id, error))
    connection.commit()


def show_operation(identity, directory):
    request_id(identity)
    database = directory / 'operations.sqlite3'
    if directory.is_symlink() or database.is_symlink():
        raise IcostError('UNSAFE_STATE_PATH', 'Operation paths cannot be symbolic links')
    if not database.is_file():
        raise IcostError('OPERATION_NOT_FOUND', 'No local operation exists for that request ID')
    validate_state_file(database.stat())
    connection = sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)
    connection.row_factory = sqlite3.Row
    try:
        validate_store(connection)
        row = connection.execute('SELECT * FROM operations WHERE request_id=?', (identity,)).fetchone()
    finally:
        connection.close()
    if row is None:
        raise IcostError('OPERATION_NOT_FOUND', 'No local operation exists for that request ID')
    return {'requestId': row['request_id'], 'intent': json.loads(row['intent']),
            'status': row['status'], 'updatedAt': row['updated_at'],
            'recordId': row['record_id'], 'lastError': row['last_error']}


def open_url(url, *, background=None):
    if background is None:
        background = not foreground_env()
    arguments = ['/usr/bin/open']
    if background:
        arguments.extend(['-g', '-j'])
    arguments.extend(['-b', 'com.gostraight.smallAccountBook', url])
    subprocess.run(arguments, check=True, capture_output=True, text=True, timeout=15)


def read_context(options, reader):
    response = reader({'action': 'context', 'book': options.book, 'marker': 'icost-cli:' + options.request_id})
    if response.get('meta', {}).get('sourceChangedAfterCapture'):
        raise IcostError('SOURCE_CHANGED', 'Source changed after capture; submission requires a fresh stable read')
    return response


def readback_timing():
    """Readback poll window (bounded so an async App write can land before giving up)."""
    def seconds(name, default):
        raw = os.environ.get(name)
        if raw is None or raw.strip() == '':
            return default
        try:
            value = float(raw)
        except ValueError:
            return default
        if not math.isfinite(value) or value < 0:
            return default
        return value
    return (seconds('ICOST_READBACK_TIMEOUT', DEFAULT_READBACK_TIMEOUT),
            seconds('ICOST_READBACK_INTERVAL', DEFAULT_READBACK_INTERVAL))


def read_baseline(book_id, reader):
    """Active record IDs already present in the target book before dispatch."""
    response = reader({'action': 'recordBaseline', 'bookId': book_id})
    if response.get('meta', {}).get('sourceChangedAfterCapture'):
        raise IcostError('SOURCE_CHANGED', 'Source changed after capture; readback requires a fresh stable read')
    items = response.get('data', {}).get('items')
    if not isinstance(items, list):
        raise IcostError('INVALID_READER_OUTPUT', 'Reader baseline response must contain an items list')
    return {item['id'] for item in items
            if isinstance(item, dict) and isinstance(item.get('id'), str) and item['id']}


def lookup_record(record_id, reader):
    response = reader({'action': 'recordLookup', 'recordId': record_id})
    if response.get('meta', {}).get('sourceChangedAfterCapture'):
        raise IcostError('SOURCE_CHANGED', 'Source changed after capture; readback requires a fresh stable read')
    item = response.get('data', {}).get('item')
    return item if isinstance(item, dict) else None


def _candidate_identity(row, intent):
    """Cheap identity filter for a record that appeared after the baseline snapshot."""
    if row.get('status') not in (0, 1):
        return False
    if (row.get('remark') or '') not in allowed_remarks(intent):
        return False
    if uses_embedded_marker(intent):
        return True
    if not same_book_id(row.get('bookId'), intent['bookId']):
        return False
    if row.get('type') != RECORD_TYPES[intent['action']]:
        return False
    try:
        return Decimal(row.get('amount')) == Decimal(intent['amount'])
    except (InvalidOperation, TypeError, ValueError):
        return False


def _scan_new_records(intent, reader, baseline_ids):
    response = reader({'action': 'recordBaseline', 'bookId': intent['bookId']})
    meta = response.get('meta', {}) or {}
    if meta.get('sourceChangedAfterCapture'):
        raise IcostError('SOURCE_CHANGED', 'Source changed after capture; readback requires a fresh stable read')
    items = response.get('data', {}).get('items')
    if not isinstance(items, list):
        raise IcostError('INVALID_READER_OUTPUT', 'Reader baseline response must contain an items list')
    new_ids = [item['id'] for item in items
               if isinstance(item, dict) and isinstance(item.get('id'), str) and item['id']
               and item['id'] not in baseline_ids]
    if not new_ids:
        return None, meta
    candidates = []
    for record_id in new_ids:
        row_response = reader({'action': 'recordLookup', 'recordId': record_id})
        meta = row_response.get('meta', {}) or meta
        if meta.get('sourceChangedAfterCapture'):
            raise IcostError('SOURCE_CHANGED', 'Source changed after capture; readback requires a fresh stable read')
        row = row_response.get('data', {}).get('item')
        if not isinstance(row, dict):
            continue
        if _candidate_identity(row, intent):
            candidates.append(row)
    if not candidates:
        return None, meta
    matched, failure = [], None
    for row in candidates:
        try:
            record_matches_intent(row, intent)
            matched.append(row)
        except IcostError as error:
            failure = failure or error
    if len(matched) == 1:
        return matched[0], meta
    if len(matched) > 1:
        raise IcostError('DUPLICATE_RECORDS', 'Multiple new active records match the request intent')
    raise failure or IcostError('READBACK_MISMATCH', 'Record does not match the complete authorized intent')


def _poll_new_record(intent, reader, baseline_ids, timeout, interval):
    """Poll fresh snapshots until the new record is visible or the window closes."""
    deadline = time.monotonic() + timeout
    saw_clean_read = False
    last_meta = {}
    last_error = None
    while True:
        try:
            row, meta = _scan_new_records(intent, reader, baseline_ids)
            saw_clean_read = True
            last_meta = meta
            last_error = None
            if row is not None:
                return row, None, meta
        except IcostError as error:
            if error.code in NON_RETRYABLE_READBACK_CODES:
                return None, error, last_meta
            last_error = error
        except Exception as error:  # transient reader/IO failure while iCost is writing
            last_error = error
        if interval <= 0 or time.monotonic() >= deadline:
            break
        time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
    if last_error is not None and not saw_clean_read:
        return None, last_error, last_meta
    return None, None, last_meta


def _remember_ledger(directory, request_id_value, record):
    ledger = icost_ledger.load(directory)
    icost_ledger.remember(ledger, request_id_value, record)
    icost_ledger.save(directory, ledger)


def submit(options, reader, opener, directory, *, expected_intent=None):
    validate_write_options(options)
    with operation_store(directory) as connection:
        before = read_context(options, reader)
        intent, url = prepare(options, before['data'])
        if expected_intent is not None and canonical(intent) != canonical(expected_intent):
            raise IcostError('IMPORT_PLAN_CHANGED', 'Resolved row intent changed after preflight; no dispatch')
        previous = connection.execute('SELECT * FROM operations WHERE request_id=?', (options.request_id,)).fetchone()
        if previous and previous['intent'] != canonical(intent):
            raise IcostError('REQUEST_ID_INTENT_MISMATCH', 'This request ID already belongs to a different intent')
        ledger = icost_ledger.load(directory)
        entry = icost_ledger.lookup(ledger, options.request_id)
        if entry is not None:
            row = lookup_record(entry['recordId'], reader)
            if row is None or row.get('status') not in (0, 1):
                if previous is not None:
                    store_state(connection, options.request_id, intent, 'unknown',
                                previous['record_id'], previous['last_error'] or
                                'No matching active record in fresh readback; never replay automatically')
                return {'status': 'pending', 'code': 'PREVIOUS_ATTEMPT_NOT_RETRIED',
                        'data': {'requestId': options.request_id, 'openedUrl': False}, 'meta': before.get('meta', {})}
            try:
                record_matches_intent(row, intent)
            except IcostError:
                if previous is None:
                    raise IcostError('REQUEST_ID_INTENT_MISMATCH',
                                     'This request ID already belongs to a different intent')
                raise
            store_state(connection, options.request_id, intent, 'confirmed', row['id'])
            return {'status': 'already-recorded', 'data': {'requestId': options.request_id,
                    'recordId': row['id'], 'openedUrl': False}, 'meta': before.get('meta', {})}
        if previous is not None and previous['status'] == 'confirmed' and previous['record_id']:
            row = lookup_record(previous['record_id'], reader)
            if row is not None and row.get('status') in (0, 1):
                try:
                    record_matches_intent(row, intent)
                except IcostError:
                    row = None
            else:
                row = None
            if row is not None:
                _remember_ledger(directory, options.request_id, row)
                return {'status': 'already-recorded', 'data': {'requestId': options.request_id,
                        'recordId': row['id'], 'openedUrl': False}, 'meta': before.get('meta', {})}
        record = matching_record(before['data'], intent)
        if record:
            _remember_ledger(directory, options.request_id, record)
            store_state(connection, options.request_id, intent, 'confirmed', record['id'])
            return {'status': 'already-recorded', 'data': {'requestId': options.request_id,
                    'recordId': record['id'], 'openedUrl': False}, 'meta': before.get('meta', {})}
        if previous:
            store_state(connection, options.request_id, intent, 'unknown',
                        previous['record_id'], previous['last_error'] or
                        'No matching active record in fresh readback; never replay automatically')
            return {'status': 'pending', 'code': 'PREVIOUS_ATTEMPT_NOT_RETRIED',
                    'data': {'requestId': options.request_id, 'openedUrl': False}, 'meta': before.get('meta', {})}
        baseline_ids = read_baseline(intent['bookId'], reader)
        store_state(connection, options.request_id, intent, 'pending')
        try:
            opener(url)
        except Exception as error:
            store_state(connection, options.request_id, intent, 'unknown', error=str(error)[:500])
            return {'status': 'pending', 'code': 'DISPATCH_UNCERTAIN',
                    'data': {'requestId': options.request_id, 'openedUrl': None, 'dispatchAttempted': True}}
        timeout, interval = readback_timing()
        record, failure, meta = _poll_new_record(intent, reader, baseline_ids, timeout, interval)
        if failure is not None:
            store_state(connection, options.request_id, intent, 'unknown', error=str(failure)[:500])
            return {'status': 'pending', 'code': 'READBACK_FAILED',
                    'data': {'requestId': options.request_id, 'openedUrl': True}}
        if record:
            store_state(connection, options.request_id, intent, 'confirmed', record['id'])
            _remember_ledger(directory, options.request_id, record)
            return {'status': 'confirmed', 'data': {'requestId': options.request_id,
                    'recordId': record['id'], 'openedUrl': True}, 'meta': meta}
        store_state(connection, options.request_id, intent, 'pending',
                    error='Not visible in readback window; no automatic retry')
        return {'status': 'pending', 'code': 'READBACK_PENDING',
                'data': {'requestId': options.request_id, 'openedUrl': True}, 'meta': meta}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise IcostError('INVALID_ARGUMENTS', message)


def parser():
    root = Parser(prog='icost', description=__doc__, epilog='--json is accepted before or after a command.')
    root.add_argument('--json', action='store_true', help='Structured output; accepted at any command level')
    commands = root.add_subparsers(dest='command', required=True)
    def add_icon_options(target):
        target.add_argument('--style', choices=('all', 'plain', 'color', 'emoji', 'preset'), default='all')
        target.add_argument('--group')
        target.add_argument('--search')
        target.add_argument('--limit', type=int)
        target.add_argument('--offset', type=int, default=0)
    def add_logo_options(target):
        target.add_argument('--kind', choices=('all', 'bank', 'account'), default='all')
        target.add_argument('--search')
        target.add_argument('--limit', type=int)
        target.add_argument('--offset', type=int, default=0)
    doctor = commands.add_parser('doctor')
    doctor.add_argument('--check-update', action='store_true',
                        help='Also query GitHub Releases for a newer icost-cli version (network; off by default)')
    update = commands.add_parser('update', help='Update icost-cli to the latest GitHub release')
    update.add_argument('--check', action='store_true',
                        help='Only check whether a newer release exists; do not install')
    backups = commands.add_parser('backups', help='List or safely prune full-data write backups')
    backups_actions = backups.add_subparsers(dest='action', required=True)
    backups_actions.add_parser('list', help='List whitelisted write backup snapshots (read-only)')
    prune = backups_actions.add_parser('prune', help='Safely delete old whitelisted write backups (dry-run by default)')
    prune_mode = prune.add_mutually_exclusive_group()
    prune_mode.add_argument('--dry-run', action='store_true', help='Preview deletions without touching disk (default)')
    prune_mode.add_argument('--confirm', action='store_true',
                            help='Execute deletion; requires --plan-hash from a dry-run preview')
    prune.add_argument('--keep', type=int, help='Keep the newest N snapshots (default: 3)')
    prune.add_argument('--older-than', dest='older_than',
                       help='Only delete snapshots older than <N>d; may combine with --keep')
    prune.add_argument('--all', action='store_true', help='Select all whitelisted snapshots (same as --keep 0)')
    prune.add_argument('--plan-hash', help='Dry-run plan hash bound to the planned deletion set')
    prune.add_argument('--force', action='store_true', help='Skip the reconcile health gate (use with care)')
    for name in ('books', 'accounts', 'categories', 'records', 'currencies'):
        group = commands.add_parser(name)
        actions = group.add_subparsers(dest='action', required=True)
        action = actions.add_parser('list')
        if name in ('accounts', 'records'):
            action.add_argument('--currency', help='Filter original currency code, no conversion')
        if name == 'books':
            action.add_argument('--all', action='store_true', help='Include archived books')
            actions.add_parser('show').add_argument('book', help='Exact book name or stable ID, includes archived')
        if name == 'accounts':
            action.add_argument('--all', action='store_true', help='Include hidden, archived and other raw states')
            actions.add_parser('show').add_argument('account', help='Exact name or stable ID, includes inactive items')
            add_logo_options(actions.add_parser('logos', help='List/search the offline account logo catalog'))
            actions.add_parser('groups', help='List asset groups')
        if name == 'categories':
            add_icon_options(actions.add_parser('icons', help='List/search the offline category icon catalog'))
            action.add_argument('--book', required=True, help='Exact active name, stable ID, or "default"')
        if name == 'records':
            action.add_argument('--book', help='Filter by active book name, stable ID, or "default"')
            action.add_argument('--all-books', action='store_true', help='Query across all books including the built-in default book')
        if name == 'records':
            action.add_argument('--limit', type=int, default=20)
            action.add_argument('--offset', type=int, default=0)
            action.add_argument('--from', dest='from_date')
            action.add_argument('--to', dest='to_date', help='Exclusive end date, Asia/Shanghai')
            batch = actions.add_parser('import', help='Strict CSV import; defaults to preview')
            batch.add_argument('--file', required=True)
            batch.add_argument('--batch-id', required=True)
            batch.add_argument('--plan-hash')
            batch.add_argument('--background', action='store_true', default=True, help='Compatibility option: hidden background launch is already the default')
            batch.add_argument('--foreground', action='store_true', help='Bring iCost to the foreground instead of launching hidden in the background')
            mode = batch.add_mutually_exclusive_group()
            mode.add_argument('--confirm', action='store_true')
            mode.add_argument('--dry-run', action='store_true')
    operations = commands.add_parser('operations').add_subparsers(dest='action', required=True)
    operations.add_parser('show').add_argument('request_id')
    writes = commands.add_parser('record').add_subparsers(dest='action', required=True)
    add = writes.add_parser('add')
    for name in ('book', 'amount', 'request-id'):
        add.add_argument('--' + name, required=True)
    add.add_argument('--type', choices=('expense', 'income', 'transfer'), default='expense')
    for name in ('category', 'account', 'from-account', 'to-account', 'date', 'time'):
        add.add_argument('--' + name)
    add.add_argument('--no-count', action='store_true')
    add.add_argument('--no-budget', action='store_true')
    add.add_argument('--tag', action='append', help='Tag name or stable ID; repeat for multiple tags (official URL tag= uses # joining)')
    add.add_argument('--tags', help='Comma-separated tag names or stable IDs')
    add.add_argument('--currency', default='CNY')
    add.add_argument('--note', default='')
    add.add_argument('--embed-request-id', action='store_true',
                     help='Legacy compatibility: prefix remark with icost-cli:<request-id> (default off; remark is exactly --note)')
    add.add_argument('--background', action='store_true', default=True, help='Compatibility option: hidden background launch is already the default')
    add.add_argument('--foreground', action='store_true', help='Bring iCost to the foreground instead of launching hidden in the background')
    mode = add.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true')
    mode.add_argument('--confirm', action='store_true')
    def add_realm_write_mode(target):
        mode = target.add_mutually_exclusive_group()
        mode.add_argument('--dry-run', action='store_true')
        mode.add_argument('--confirm', action='store_true')
        target.add_argument('--plan-hash', help='Optional dry-run plan hash binding the current state')
        target.add_argument('--quit-app', action='store_true', help='Gracefully quit iCost before writing; leave it closed')
        target.add_argument('--restart-app', action='store_true', help='Gracefully quit iCost before writing and relaunch it afterwards in hidden background to refresh UI/sync')
        target.add_argument('--foreground', action='store_true', help='Bring iCost to the foreground when --restart-app launches it (default: hidden background)')
    edit = writes.add_parser('edit', help='Edit a plain type 0/1 record via the guarded Realm writer; defaults to dry-run')
    edit.add_argument('record_id', help='Stable record ID (pKey)')
    for name in ('amount', 'category', 'note', 'date', 'time', 'book', 'account', 'currency'):
        edit.add_argument('--' + name)
    edit.add_argument('--strip-marker', action='store_true',
                      help='Explicitly strip a leading icost-cli:<id> line from remark (default preserves an existing marker; never creates one)')
    edit.add_argument('--rate', help='Cross-currency rate: 1 record-currency unit = RATE account-currency units '
                                    '(or CNY when no account is bound); default reads the iCost CNY currency table')
    edit.add_argument('--clear-account', action='store_true')
    edit.add_argument('--tags', help='Replace all tags: comma-separated tag names or stable IDs (empty string clears)')
    edit.add_argument('--add-tag', action='append', help='Add a tag by name or stable ID; repeatable')
    edit.add_argument('--remove-tag', action='append', help='Remove a tag by name or stable ID; repeatable')
    edit.add_argument('--remove-tag-key', action='append', help='Remove a raw tag token pKey (e.g. a dangling deleted tag); repeatable')
    edit.add_argument('--clear-tags', action='store_true', help='Clear all tags (keeps null vs "" storage convention)')
    edit.add_argument('--no-count', action='store_true', help='Mark: exclude from expense/income statistics')
    edit.add_argument('--count', action='store_true', help='Mark: include in statistics (clear no-count)')
    edit.add_argument('--no-budget', action='store_true', help='Mark: exclude from budget')
    edit.add_argument('--budget', action='store_true', help='Mark: include in budget (clear no-budget)')
    edit.add_argument('--location', help='Address full location name')
    edit.add_argument('--location-short', help='Address short location name')
    edit.add_argument('--lat', help='Latitude (-90..90); requires --lng')
    edit.add_argument('--lng', help='Longitude (-180..180); requires --lat')
    edit.add_argument('--clear-location', action='store_true', help='Clear locationName/locationShortName/locationInfo')
    edit.add_argument('--discount', help='Intra-record discount amount (>= 0 and <= record amount; type=0 expense only)')
    edit.add_argument('--clear-discount', action='store_true', help='Clear discountPrice (set null)')
    add_realm_write_mode(edit)
    delete = writes.add_parser('delete', help='Soft delete a plain type 0/1 record; defaults to dry-run')
    delete.add_argument('record_id', help='Stable record ID (pKey)')
    add_realm_write_mode(delete)
    account = commands.add_parser('account').add_subparsers(dest='action', required=True)
    rename = account.add_parser('rename', help='Rename an account via the guarded Realm writer; defaults to dry-run')
    rename.add_argument('account', help='Exact name or stable ID')
    rename.add_argument('--name', required=True, help='New account name')
    add_realm_write_mode(rename)
    adjust = account.add_parser('balance-adjust', help='Adjust an account balance with a native type=2 anchor; defaults to dry-run')
    adjust.add_argument('account', help='Exact name or stable ID')
    adjust.add_argument('--to', dest='target', required=True, help='Target balance (may be negative or zero)')
    add_realm_write_mode(adjust)
    # ---------------------------------------------------------------- v0.6 tags
    tags = commands.add_parser('tags', help='Tag read-only views: list, show, groups, audit')
    tags_actions = tags.add_subparsers(dest='action', required=True)
    tags_list = tags_actions.add_parser('list')
    tags_list.add_argument('--all', action='store_true', help='Include archived tags and groups')
    tags_list.add_argument('--group', help='Filter one group (name/ID), or "ungrouped"')
    tags_show = tags_actions.add_parser('show')
    tags_show.add_argument('tag', help='Exact tag title or stable ID')
    tags_groups = tags_actions.add_parser('groups')
    tags_groups.add_argument('--all', action='store_true')
    tags_actions.add_parser('audit')
    tag_groups = commands.add_parser('tag-groups', help='Tag group read-only view')
    tag_groups_actions = tag_groups.add_subparsers(dest='action', required=True)
    tgl = tag_groups_actions.add_parser('list')
    tgl.add_argument('--all', action='store_true')

    tag = commands.add_parser('tag').add_subparsers(dest='action', required=True)
    tc = tag.add_parser('create', help='Create a tag; defaults to dry-run')
    tc.add_argument('--name', dest='title', required=True)
    tc.add_argument('--group')
    tc.add_argument('--color')
    tc.add_argument('--id', dest='tag_id')
    tc.add_argument('--position', type=int)
    tc.add_argument('--after')
    tc.add_argument('--before')
    add_realm_write_mode(tc)
    tr = tag.add_parser('rename', help='Rename a tag; defaults to dry-run')
    tr.add_argument('tag')
    tr.add_argument('--name', dest='title', required=True)
    add_realm_write_mode(tr)
    tsc = tag.add_parser('set-color', help='Set or clear a tag color; defaults to dry-run')
    tsc.add_argument('tag')
    tsc.add_argument('--color')
    tsc.add_argument('--none', action='store_true')
    add_realm_write_mode(tsc)
    for name in ('archive', 'unarchive'):
        p = tag.add_parser(name, help=f'{name.capitalize()} a tag; defaults to dry-run')
        p.add_argument('tag')
        add_realm_write_mode(p)
    for name in ('move-group', 'move'):
        tm = tag.add_parser(name, help='Move a tag to another group (or default); defaults to dry-run')
        tm.add_argument('tag')
        tm.add_argument('--group')
        tm.add_argument('--none', action='store_true')
        tm.add_argument('--position', type=int)
        tm.add_argument('--after')
        tm.add_argument('--before')
        add_realm_write_mode(tm)
    tro = tag.add_parser('reorder', help='Reorder active tags inside one group; defaults to dry-run')
    tro.add_argument('--group')
    tro.add_argument('--ungrouped', action='store_true')
    tro.add_argument('--order', required=True, help='Comma-separated complete order of active tag names/IDs')
    add_realm_write_mode(tro)
    td = tag.add_parser('delete', help='Hard-delete a tag (requires --force and an explicit dangling policy); defaults to dry-run')
    td.add_argument('tag')
    td.add_argument('--force', action='store_true')
    td.add_argument('--strip-records', action='store_true')
    td.add_argument('--leave-dangling', action='store_true')
    add_realm_write_mode(td)

    tg = commands.add_parser('tag-group').add_subparsers(dest='action', required=True)
    tgc = tg.add_parser('create', help='Create a tag group; defaults to dry-run')
    tgc.add_argument('--name', dest='title', required=True)
    tgc.add_argument('--index', type=int)
    tgc.add_argument('--after')
    tgc.add_argument('--id', dest='group_id')
    add_realm_write_mode(tgc)
    tgr = tg.add_parser('rename', help='Rename a tag group; defaults to dry-run')
    tgr.add_argument('group')
    tgr.add_argument('--name', dest='title', required=True)
    add_realm_write_mode(tgr)
    for name in ('archive', 'unarchive'):
        p = tg.add_parser(name, help=f'{name.capitalize()} a tag group; defaults to dry-run')
        p.add_argument('group')
        add_realm_write_mode(p)
    tgro = tg.add_parser('reorder', help='Reorder active tag groups; defaults to dry-run')
    tgro.add_argument('--order', required=True, help='Comma-separated complete order of active tag group names/IDs')
    add_realm_write_mode(tgro)
    tgd = tg.add_parser('delete', help='Hard-delete a tag group and move its tags (requires --force); defaults to dry-run')
    tgd.add_argument('group')
    tgd.add_argument('--move-tags-to')
    tgd.add_argument('--force', action='store_true')
    add_realm_write_mode(tgd)

    # ---------------------------------------------------------------- v0.6 categories
    icons = commands.add_parser('category').add_subparsers(dest='action', required=True)
    def add_category_filters(target):
        target.add_argument('--book')
        target.add_argument('--type')
        target.add_argument('--level', type=int, choices=(0, 1))
        target.add_argument('--parent')
    add_icon_options(icons.add_parser('icons', help='List/search the offline category icon catalog'))
    cc = icons.add_parser('create', help='Create a top-level or child category; defaults to dry-run')
    cc.add_argument('--book', required=True)
    cc.add_argument('--name', required=True)
    cc.add_argument('--icon', required=True)
    cc.add_argument('--style')
    cc.add_argument('--color')
    cc.add_argument('--type', default='expense')
    cc.add_argument('--parent')
    cc.add_argument('--level', type=int, choices=(0, 1))
    cc.add_argument('--id', dest='category_id')
    add_realm_write_mode(cc)
    ce = icons.add_parser('edit', help='Edit a category name/icon/style/color; defaults to dry-run')
    ce.add_argument('category', help='Stable ID, exact title, or book:title')
    add_category_filters(ce)
    ce.add_argument('--name')
    ce.add_argument('--icon')
    ce.add_argument('--style')
    ce.add_argument('--color')
    ce.add_argument('--clear-color', action='store_true')
    ce.add_argument('--sync-records', action='store_true')
    add_realm_write_mode(ce)
    cb = icons.add_parser('batch-icon', help='Batch edit category icons/colors from JSON or CSV; defaults to dry-run')
    cb.add_argument('--plan', help='JSON or CSV batch file')
    cb.add_argument('--file', help='Alias of --plan')
    cb.add_argument('--book', help='Default book for rows that omit it')
    cb.add_argument('--only-changed', action='store_true', help='Unchanged rows are always skipped and reported')
    add_realm_write_mode(cb)
    cr = icons.add_parser('reorder', help='Reorder sibling categories; defaults to dry-run')
    cr.add_argument('--book', required=True)
    cr.add_argument('--type')
    cr.add_argument('--parent', help='Top-level parent selector or "top" (default: top)')
    cr.add_argument('--order', required=True, help='Comma-separated complete order of active siblings')
    add_realm_write_mode(cr)
    cd = icons.add_parser('delete', help='Soft-delete (isDeleted=true) a category, migrating records with --migrate-to; defaults to dry-run')
    cd.add_argument('category')
    add_category_filters(cd)
    cd.add_argument('--migrate-to')
    add_realm_write_mode(cd)
    for name in ('archive', 'unarchive'):
        p = icons.add_parser(name, help=f'{name.capitalize()} a category; defaults to dry-run')
        p.add_argument('category')
        add_category_filters(p)
        p.add_argument('--include-children', action='store_true')
        add_realm_write_mode(p)

    # ---------------------------------------------------------------- v0.6 accounts
    ac = account.add_parser('create', help='Create an account and append it to the asset sort rows; defaults to dry-run')
    ac.add_argument('--name', required=True)
    ac.add_argument('--currency', default='CNY')
    ac.add_argument('--type', dest='account_type')
    ac.add_argument('--deposit-type')
    ac.add_argument('--logo')
    ac.add_argument('--color')
    ac.add_argument('--group')
    ac.add_argument('--no-group', action='store_true')
    ac.add_argument('--balance')
    ac.add_argument('--id', dest='account_id')
    add_realm_write_mode(ac)
    asl = account.add_parser('set-logo', help='Set an account logo (classifyName) and/or color; defaults to dry-run')
    asl.add_argument('account')
    asl.add_argument('--logo', '--classify', dest='logo')
    asl.add_argument('--color')
    asl.add_argument('--clear-color', action='store_true')
    add_realm_write_mode(asl)
    amg = account.add_parser('move-group', help='Move an account to an asset group or ungroup; defaults to dry-run')
    amg.add_argument('account')
    amg.add_argument('--group')
    amg.add_argument('--none', action='store_true')
    add_realm_write_mode(amg)
    aro = account.add_parser('reorder', help='Reorder accounts in the asset sort rows; defaults to dry-run')
    aro.add_argument('--order', required=True, help='Comma-separated complete permutation of the candidate accounts')
    aro.add_argument('--book', help='Only reorder bookAccountIDsJson[book] (or "default"); omit for global accountIDs')
    add_realm_write_mode(aro)
    add_icon_options(account.add_parser('logos', help='List/search the offline account logo catalog'))
    # ---------------------------------------------------------------- v0.7 account archive / delete
    aar = account.add_parser('archive', help='Archive an account (isArchieve=true); defaults to dry-run')
    aar.add_argument('account')
    aar_cnt = aar.add_mutually_exclusive_group()
    aar_cnt.add_argument('--no-count', action='store_true', help='Also set isNoCount=true (exclude from total assets)')
    aar_cnt.add_argument('--count', action='store_true', help='Set isNoCount=false')
    add_realm_write_mode(aar)
    auar = account.add_parser('unarchive', help='Unarchive an account (isArchieve=false); defaults to dry-run')
    auar.add_argument('account')
    auar.add_argument('--count', action='store_true', help='Also clear isNoCount=false')
    add_realm_write_mode(auar)
    adel = account.add_parser('delete', help='Soft-delete a zero-balance account (status=2 + clean sort rows); defaults to dry-run')
    adel.add_argument('account')
    adel.add_argument('--keep-records', action='store_true', help='Detach plain type 0/1 records (accountID=null) when balance is 0')
    adel.add_argument('--delete-anchors', action='store_true', help='Soft-delete pure type=2 balance anchors when balance is 0')
    add_realm_write_mode(adel)

    # ---------------------------------------------------------------- v0.7 saving plans
    for s_cmd in ('saving', 'savings'):
        sp = commands.add_parser(s_cmd, help='Saving plans (Fixed / Flexing / 52-weeks / 365-days)')
        sa = sp.add_subparsers(dest='action', required=True)
        sl = sa.add_parser('list', help='List saving plans')
        sl.add_argument('--type', dest='plan_type', help='Filter: fixed, flex, 52w, 365d')
        sl.add_argument('--archived', action='store_true', help='Show archived plans only')
        sl.add_argument('--all', action='store_true', help='Include both active and archived plans')
        ss = sa.add_parser('show', help='Show saving plan details, entries and linked transfers')
        ss.add_argument('saving', help='Exact plan name or stable ID')
        sc = sa.add_parser('create', help='Create a saving plan; defaults to dry-run')
        sc.add_argument('--name', required=True)
        sc.add_argument('--type', dest='plan_type', required=True, choices=('fixed', 'flex', 'flexing', 'free', '52w', '52-weeks', '365d', '365-days'))
        sc.add_argument('--currency', default='CNY')
        sc.add_argument('--amount', help='Deposit amount per cycle (fixed) or first period (52w/365d)')
        sc.add_argument('--target', help='Target amount (required for flex; optional override for fixed)')
        sc.add_argument('--delta', help='Incremental amount per period (52w/365d)')
        sc.add_argument('--start-amount', help='Pre-existing saved amount (startPrice)')
        sc.add_argument('--cycle', choices=('day', 'week', 'month', 'year'), help='Cycle for fixed plan')
        sc.add_argument('--duration', type=int, help='Number of cycles for fixed plan (continuousTime)')
        sc.add_argument('--start-date', help='YYYY-MM-DD (default today Asia/Shanghai)')
        sc.add_argument('--end-date', help='YYYY-MM-DD (required for flex)')
        sc.add_argument('--icon', help='Icon name from offline catalog (default finance_1)')
        sc.add_argument('--style', help='Icon style 0 (plain) or 3 (color)')
        sc.add_argument('--color', help='Icon color #RRGGBB or #AARRGGBB')
        sc.add_argument('--enable-transfer', action='store_true', help='Enable Record Transfer linkage')
        sc.add_argument('--id', dest='saving_id')
        add_realm_write_mode(sc)
        for m_name in ('deposit', 'withdraw'):
            sm = sa.add_parser(m_name, help=f'{m_name.capitalize()} into/from a saving plan; defaults to dry-run')
            sm.add_argument('saving', help='Exact plan name or stable ID')
            sm.add_argument('--amount', help='Amount (optional for 52w/365d deposit: uses next scheduled period)')
            sm.add_argument('--date', help='YYYY-MM-DD (Asia/Shanghai)')
            sm.add_argument('--time', help='HH:mm (Asia/Shanghai)')
            sm.add_argument('--note', default='')
            sm.add_argument('--from-account', help='Transfer source account (when recording transfer)')
            sm.add_argument('--to-account', help='Transfer destination account (when recording transfer)')
            sm.add_argument('--book', help='Book for linked transfer record')
            sm.add_argument('--no-transfer', action='store_true', help='Record check-in only even if enableTransfer=true')
            add_realm_write_mode(sm)
        for a_name in ('archive', 'unarchive'):
            sar = sa.add_parser(a_name, help=f'{a_name.capitalize()} a saving plan; defaults to dry-run')
            sar.add_argument('saving', help='Exact plan name or stable ID')
            add_realm_write_mode(sar)
        sdel = sa.add_parser('delete', help='Soft-delete a saving plan (status=2); defaults to dry-run')
        sdel.add_argument('saving', help='Exact plan name or stable ID')
        sdel_mode = sdel.add_mutually_exclusive_group()
        sdel_mode.add_argument('--keep-records', action='store_true')
        sdel_mode.add_argument('--delete-records', action='store_true')
        add_realm_write_mode(sdel)

    # ---------------------------------------------------------------- v0.7 borrow/lend debts
    for d_cmd in ('debt', 'debts'):
        dp = commands.add_parser(d_cmd, help='Borrow & lend debt accounts and transfers')
        da = dp.add_subparsers(dest='action', required=True)
        dl = da.add_parser('list', help='List borrow/lend accounts with balances and settlement status')
        dl.add_argument('--kind', choices=('all', 'borrow', 'lend'), default='all')
        dl.add_argument('--status', choices=('all', 'open', 'settled'), default='all')
        dl.add_argument('--all', action='store_true', help='Include archived debt accounts')
        ds = da.add_parser('show', help='Show a debt account and its transfer history')
        ds.add_argument('debt_account', help='Exact name or stable ID')
        ds.add_argument('--kind', choices=('borrow', 'lend'), help='Disambiguate same-name borrow/lend accounts')
        dc = da.add_parser('create', help='Create a borrow or lend account (accountType=2); defaults to dry-run')
        dc.add_argument('--name', required=True)
        dc.add_argument('--kind', required=True, choices=('borrow', 'lend'))
        dc.add_argument('--currency', default='CNY')
        dc.add_argument('--remark', default='')
        dc.add_argument('--color')
        dc.add_argument('--group')
        dc.add_argument('--no-group', action='store_true')
        dc.add_argument('--id', dest='debt_id')
        add_realm_write_mode(dc)
        for tx_name in ('borrow', 'lend', 'repay', 'collect'):
            dtx = da.add_parser(tx_name, help=f'Record a {tx_name} transfer on a debt account; defaults to dry-run')
            dtx.add_argument('debt_account', help='Debt account name or stable ID')
            dtx.add_argument('--account', required=True, help='Counterparty cash/bank/credit account')
            dtx.add_argument('--amount', required=True, help='Positive transfer amount')
            dtx.add_argument('--date', help='YYYY-MM-DD (Asia/Shanghai)')
            dtx.add_argument('--time', help='HH:mm (Asia/Shanghai)')
            dtx.add_argument('--note', default='')
            dtx.add_argument('--book', help='Optional book (defaults to null as in iCost)')
            add_realm_write_mode(dtx)

    # ---------------------------------------------------------------- v0.8 reimburse / reconcile / dedupe / transfer
    reimb = commands.add_parser('reimburse', help='Reimbursement ledger and settlement (type=4)')
    ra = reimb.add_subparsers(dest='action', required=True)
    rl = ra.add_parser('list', help='List reimbursement groups across full history')
    rl.add_argument('--status', choices=('all', 'pending', 'in_flight', 'settled', 'cancelled', 'unknown'),
                    default='all')
    rl.add_argument('--book', help='Filter by book name or ID')
    rl.add_argument('--account', help='Filter by involved account name or ID')
    rl.add_argument('--from', dest='from_date', help='Inclusive start date YYYY-MM-DD (Asia/Shanghai)')
    rl.add_argument('--to', dest='to_date', help='Exclusive end date YYYY-MM-DD (Asia/Shanghai)')
    rl.add_argument('--windowed', action='store_true', help='Fetch via contiguous <=367-day finance windows')
    rsh = ra.add_parser('show', help='Show one reimbursement group by claimId or member recordId')
    rsh.add_argument('target', help='claimId or member recordId (pKey)')
    rsh.add_argument('--windowed', action='store_true', help='Fetch via contiguous <=367-day finance windows')
    rc = ra.add_parser('create', help='Create a pending reimbursement (type=4, cST=0); defaults to dry-run')
    rc.add_argument('--book', required=True, help='Exact active book name or ID')
    rc.add_argument('--category', required=True, help='Expense category name or ID in the book')
    rc.add_argument('--amount', required=True, help='Positive decimal amount')
    rc.add_argument('--account', help='Optional origin payment account')
    rc.add_argument('--currency', help='ISO currency code (defaults to account currency or CNY)')
    rc.add_argument('--rate', help='Cross-currency rate (1 record unit = RATE account units)')
    rc.add_argument('--date', help='YYYY-MM-DD (Asia/Shanghai)')
    rc.add_argument('--time', help='HH:mm (Asia/Shanghai)')
    rc.add_argument('--note', default='')
    rc.add_argument('--no-count', action='store_true')
    rc.add_argument('--no-budget', action='store_true')
    rc.add_argument('--tag', action='append', help='Tag name or ID (repeatable)')
    rc.add_argument('--tags', help='Comma-separated tag names or IDs')
    rc.add_argument('--id', dest='record_id', help='Optional explicit uppercase UUID for the record')
    rc.add_argument('--claim-id', help='Optional explicit uppercase UUID for claimId')
    add_realm_write_mode(rc)
    rset = ra.add_parser('settle', help='Settle a pending reimbursement (full/partial/excess); defaults to dry-run')
    rset.add_argument('target', help='Pending recordId (pKey) or claimId')
    rset.add_argument('--to-account', required=True, help='Destination account receiving the reimbursement')
    rset.add_argument('--amount', help='Settled amount (defaults to full original amount)')
    rset.add_argument('--date', help='Receipt YYYY-MM-DD (Asia/Shanghai; default now)')
    rset.add_argument('--time', help='Receipt HH:mm (Asia/Shanghai)')
    rset.add_argument('--note', help='Optional claimRemark text')
    rset.add_argument('--stay-pending', action='store_true',
                      help='On partial settlement, leave remainder as a new pending (4,0) record instead of self-paid (0,3)')
    add_realm_write_mode(rset)
    rdel = ra.add_parser('delete', help='Atomically soft-delete a reimbursement group (status=2); defaults to dry-run')
    rdel.add_argument('target', help='claimId or member recordId (pKey)')
    add_realm_write_mode(rdel)

    rec_cmd = commands.add_parser('reconcile', help='Read-only full-ledger balance & integrity reconciliation')
    rec_cmd.add_argument('--account', help='Optional single account name or ID to check')
    rec_cmd.add_argument('--stale-claim-days', type=int, default=30,
                         help='Flag in-flight claims older than N days (default 30)')
    rec_cmd.add_argument('--include-monthly', action='store_true',
                         help='Include non-authoritative CLI predicate monthly expense/income preview')
    rec_cmd.add_argument('--windowed', action='store_true', help='Fetch via contiguous <=367-day finance windows')

    ded_cmd = commands.add_parser('dedupe', help='Read-only duplicate candidate scan (never auto-deletes)')
    ded_cmd.add_argument('--window', type=int, default=120, help='Time window in seconds (default 120)')
    ded_cmd.add_argument('--book', help='Filter by book name or ID')
    ded_cmd.add_argument('--account', help='Filter by account name or ID')
    ded_cmd.add_argument('--from', dest='from_date', help='Inclusive start date YYYY-MM-DD (Asia/Shanghai)')
    ded_cmd.add_argument('--to', dest='to_date', help='Exclusive end date YYYY-MM-DD (Asia/Shanghai)')
    ded_cmd.add_argument('--same-category', action='store_true', help='Require matching categoryId')
    ded_cmd.add_argument('--no-transfers', action='store_true', help='Exclude type=3 transfers from scan')
    ded_cmd.add_argument('--windowed', action='store_true', help='Fetch via contiguous <=367-day finance windows')

    xfer = commands.add_parser('transfer', help='Edit or soft-delete plain same-currency transfers (type=3, tt=0)')
    xa = xfer.add_subparsers(dest='action', required=True)
    xe = xa.add_parser('edit', help='Edit a plain type=3, transferType=0 transfer; defaults to dry-run')
    xe.add_argument('record_id', help='Stable transfer record ID (pKey)')
    xe.add_argument('--amount', help='New positive transfer amount')
    xe.add_argument('--from-account', help='New source account')
    xe.add_argument('--to-account', help='New destination account')
    xe.add_argument('--note', help='New remark text')
    xe.add_argument('--strip-marker', action='store_true',
                    help='Explicitly strip a leading icost-cli:<id> line from remark (default preserves an existing marker; never creates one)')
    xe.add_argument('--date', help='YYYY-MM-DD (Asia/Shanghai)')
    xe.add_argument('--time', help='HH:mm (Asia/Shanghai)')
    xe.add_argument('--book', help='Assign book name or ID')
    xe.add_argument('--clear-book', action='store_true', help='Clear mutipleBookPkey (set null)')
    add_realm_write_mode(xe)
    xd = xa.add_parser('delete', help='Soft-delete a plain type=3, transferType=0 transfer; defaults to dry-run')
    xd.add_argument('record_id', help='Stable transfer record ID (pKey)')
    add_realm_write_mode(xd)

    # ---------------------------------------------------------------- v0.9 refund / fee / budget / book / batch
    ref_cmd = commands.add_parser('refund', help='Refund (type=5) ledger and guarded writes')
    ref_a = ref_cmd.add_subparsers(dest='action', required=True)
    ref_l = ref_a.add_parser('list', help='List refund groups across full history')
    ref_l.add_argument('--status', choices=('all', 'matched', 'orphan', 'mismatch'), default='all')
    ref_l.add_argument('--book', help='Filter by book name or ID')
    ref_l.add_argument('--account', help='Filter by account name or ID')
    ref_l.add_argument('--from', dest='from_date', help='Inclusive start date YYYY-MM-DD (Asia/Shanghai)')
    ref_l.add_argument('--to', dest='to_date', help='Exclusive end date YYYY-MM-DD (Asia/Shanghai)')
    ref_l.add_argument('--windowed', action='store_true', help='Fetch via contiguous <=367-day finance windows')
    ref_sh = ref_a.add_parser('show', help='Show one refund group by ID or refundRelatedPkey')
    ref_sh.add_argument('target', help='Refund record ID, origin expense ID, or refundRelatedPkey')
    ref_sh.add_argument('--windowed', action='store_true')
    ref_c = ref_a.add_parser('create', help='Create a type=5 refund linked to a type=0 expense; defaults to dry-run')
    ref_c.add_argument('target', help='Origin expense record ID (pKey)')
    ref_c.add_argument('--amount', help='Refund amount (defaults to remaining refundable amount)')
    ref_c.add_argument('--to-account', help='Destination account receiving the refund (defaults to origin account)')
    ref_c.add_argument('--date', help='Refund YYYY-MM-DD (Asia/Shanghai; default now)')
    ref_c.add_argument('--time', help='Refund HH:mm (Asia/Shanghai)')
    ref_c.add_argument('--note', default='', help='Optional refundRemark text')
    add_realm_write_mode(ref_c)
    ref_d = ref_a.add_parser('delete', help='Soft-delete a type=5 refund and reverse origin/balance; defaults to dry-run')
    ref_d.add_argument('target', help='type=5 refund record ID (pKey) or unique refundRelatedPkey')
    add_realm_write_mode(ref_d)

    fee_cmd = commands.add_parser('fee', help='Transfer fee (type=3, transferType=1) ledger and guarded writes')
    fee_a = fee_cmd.add_subparsers(dest='action', required=True)
    fee_l = fee_a.add_parser('list', help='List transfer fee pairs across full history')
    fee_l.add_argument('--book', help='Filter by book name or ID')
    fee_l.add_argument('--account', help='Filter by account name or ID')
    fee_l.add_argument('--from', dest='from_date', help='Inclusive start date YYYY-MM-DD (Asia/Shanghai)')
    fee_l.add_argument('--to', dest='to_date', help='Exclusive end date YYYY-MM-DD (Asia/Shanghai)')
    fee_l.add_argument('--windowed', action='store_true')
    fee_sh = fee_a.add_parser('show', help='Show one fee pair by transfer ID or fee ID')
    fee_sh.add_argument('target', help='Main transfer ID or fee record ID')
    fee_sh.add_argument('--windowed', action='store_true')
    fee_s = fee_a.add_parser('set', help='Create or edit a transfer fee on a plain type=3, transferType=0 transfer; defaults to dry-run')
    fee_s.add_argument('target', help='Main transfer record ID (pKey)')
    fee_s.add_argument('--amount', required=True, help='Positive fee amount')
    fee_s.add_argument('--account', help='Account charged the fee (defaults to existing fee account or fromAccount)')
    add_realm_write_mode(fee_s)
    fee_d = fee_a.add_parser('delete', help='Soft-delete a transfer fee and clear main transfer links; defaults to dry-run')
    fee_d.add_argument('target', help='Fee record ID or main transfer ID')
    add_realm_write_mode(fee_d)

    for b_cmd in ('budget', 'budgets'):
        bg_cmd = commands.add_parser(b_cmd, help='Budget management (ICBudgetModel)')
        bg_a = bg_cmd.add_subparsers(dest='action', required=True)
        bg_l = bg_a.add_parser('list', help='List budgets')
        bg_l.add_argument('--book', help='Filter by book name or ID')
        bg_l.add_argument('--type', dest='period_type', choices=('all', 'month', 'year', 'week'), default='all')
        bg_l.add_argument('--year', type=int)
        bg_l.add_argument('--month', type=int)
        bg_l.add_argument('--all', action='store_true', help='Include soft-deleted budgets')
        bg_sh = bg_a.add_parser('show', help='Show one budget by ID or book+period')
        bg_sh.add_argument('target', nargs='?', help='Budget ID (pKey)')
        bg_sh.add_argument('--book', help='Book name or ID when looking up by period')
        bg_sh.add_argument('--type', dest='period_type', choices=('month', 'year', 'week'), default='month')
        bg_sh.add_argument('--year', type=int)
        bg_sh.add_argument('--month', type=int)
        bg_sh.add_argument('--week', type=int)
        bg_set = bg_a.add_parser('set', help='Create or update a book total/category budget; defaults to dry-run')
        bg_set.add_argument('--book', required=True, help='Target book name or ID')
        bg_set.add_argument('--type', dest='period_type', choices=('month', 'year', 'week'), default='month')
        bg_set.add_argument('--year', type=int)
        bg_set.add_argument('--month', type=int)
        bg_set.add_argument('--week', type=int)
        bg_set.add_argument('--total', help='Total budget amount (>= sum of top-level category budgets)')
        bg_set.add_argument('--category', action='append', help='Set category budget as CATEGORY=AMOUNT (repeatable)')
        bg_set.add_argument('--remove-category', action='append', help='Remove a category budget entry (repeatable)')
        bg_set.add_argument('--exclude-category', action='append', help='Add category to noCountCategory (repeatable)')
        bg_set.add_argument('--include-category', action='append', help='Remove category from noCountCategory (repeatable)')
        bg_set.add_argument('--default', action='store_true', help='Mark as default budget for this book and period type')
        bg_set.add_argument('--no-default', action='store_true', help='Unmark isDefault')
        add_realm_write_mode(bg_set)
        bg_del = bg_a.add_parser('delete', help='Soft-delete a budget (status=2); defaults to dry-run')
        bg_del.add_argument('target', nargs='?', help='Budget ID (pKey)')
        bg_del.add_argument('--book', help='Book name or ID when deleting by period')
        bg_del.add_argument('--type', dest='period_type', choices=('month', 'year', 'week'), default='month')
        bg_del.add_argument('--year', type=int)
        bg_del.add_argument('--month', type=int)
        bg_del.add_argument('--week', type=int)
        add_realm_write_mode(bg_del)

    bk_cmd = commands.add_parser('book', help='Account book management (ICMutipleBookModel)')
    bk_a = bk_cmd.add_subparsers(dest='action', required=True)
    bk_c = bk_a.add_parser('create', help='Create an account book and seed preset categories; defaults to dry-run')
    bk_c.add_argument('--name', required=True, help='Unique book name')
    bk_c.add_argument('--currency', help='Optional ISO currency code (default: null / system CNY)')
    bk_c.add_argument('--icon', help='Icon name (default icon_58)')
    bk_c.add_argument('--color', help='Icon color #RRGGBB or #AARRGGBB (default #FAC74E)')
    bk_c.add_argument('--style', type=int, choices=(0, 3), help='Icon style 0 or 3 (default 0)')
    bk_c.add_argument('--no-seed-categories', action='store_true', help='Create the book without seeding preset categories')
    bk_c.add_argument('--id', dest='book_id', help='Optional explicit uppercase UUID')
    add_realm_write_mode(bk_c)
    bk_r = bk_a.add_parser('rename', help='Rename an account book; defaults to dry-run')
    bk_r.add_argument('book', help='Exact book name or stable ID')
    bk_r.add_argument('--name', required=True, help='New book name')
    add_realm_write_mode(bk_r)
    for b_act in ('archive', 'unarchive'):
        bp = bk_a.add_parser(b_act, help=f'{b_act.capitalize()} an account book; defaults to dry-run')
        bp.add_argument('book', help='Exact book name or stable ID')
        add_realm_write_mode(bp)

    bat_cmd = commands.add_parser('batch', help='Single-transaction batch rollback and batch edit')
    bat_a = bat_cmd.add_subparsers(dest='action', required=True)
    bat_rb = bat_a.add_parser('rollback', help='Soft-delete all active simple records of a batch-id and reverse post-anchor balances; defaults to dry-run')
    bat_rb.add_argument('batch_id', help='Batch ID (matches icost-cli:import_<batch-id>_rN, icost-cli:<batch-id>, or imports journal)')
    add_realm_write_mode(bat_rb)
    bat_ed = bat_a.add_parser('edit', help='Batch edit category, remark, tags or marks in one tx; defaults to dry-run')
    bat_ed.add_argument('--batch-id', help='Select active simple records by batch ID')
    bat_ed.add_argument('--ids', help='Comma-separated record IDs (pKeys)')
    bat_ed.add_argument('--ids-file', help='Path to file with record IDs (one per line or comma-separated; # comments ignored)')
    bat_ed.add_argument('--id', action='append', help='Single record ID (repeatable)')
    bat_ed.add_argument('--book', help='Move records to target active book (name, ID, or "default"); resolves --category in target book, refreshes typeIconTitle/typeIconName, and raises the --ids-file batch cap to 5000')
    bat_ed.add_argument('--category', help='New category name or ID (requires homogeneous type; resolved in --book when provided, else homogeneous source book)')
    bat_ed.add_argument('--append-note', help='Append text to remark (preserves an existing icost-cli marker unless --strip-marker)')
    bat_ed.add_argument('--strip-marker', action='store_true',
                        help='Explicitly strip leading icost-cli:<id> line from remark; raises edit batch cap to 5000')
    bat_ed.add_argument('--tags', help='Replace all tags: comma-separated names or IDs')
    bat_ed.add_argument('--add-tag', action='append', help='Add tag (repeatable)')
    bat_ed.add_argument('--remove-tag', action='append', help='Remove tag (repeatable)')
    bat_ed.add_argument('--clear-tags', action='store_true', help='Clear all tags')
    bat_ed.add_argument('--no-count', action='store_true')
    bat_ed.add_argument('--count', action='store_true')
    bat_ed.add_argument('--no-budget', action='store_true')
    bat_ed.add_argument('--budget', action='store_true')
    add_realm_write_mode(bat_ed)

    jobs = commands.add_parser('imports').add_subparsers(dest='action', required=True)
    jobs.add_parser('show').add_argument('batch_id')

    # ---------------------------------------------------------------- v1.0 combination / recurring / installment / template / images / system
    cmb_cmd = commands.add_parser('combination', help='Combination (multi-account split) records (ICRecordModel combinationFlag)')
    cmb_a = cmb_cmd.add_subparsers(dest='action', required=True)
    cmb_l = cmb_a.add_parser('list', help='List combination split groups across full history')
    cmb_l.add_argument('--status', choices=('all', 'matched', 'mismatch', 'orphan'), default='all')
    cmb_l.add_argument('--book', help='Filter by book name or ID')
    cmb_l.add_argument('--account', help='Filter by split account name or ID')
    cmb_l.add_argument('--from', dest='from_date', help='Inclusive start date YYYY-MM-DD (Asia/Shanghai)')
    cmb_l.add_argument('--to', dest='to_date', help='Exclusive end date YYYY-MM-DD (Asia/Shanghai)')
    cmb_l.add_argument('--windowed', action='store_true')
    cmb_sh = cmb_a.add_parser('show', help='Show one combination group by main or child ID')
    cmb_sh.add_argument('target', help='Main or split child record ID (pKey)')
    cmb_sh.add_argument('--windowed', action='store_true')
    cmb_c = cmb_a.add_parser('create', help='Create a combination main + split child records in one tx; defaults to dry-run')
    cmb_c.add_argument('--book', required=True, help='Exact active book name or ID')
    cmb_c.add_argument('--category', required=True, help='Category name or ID matching --type')
    cmb_c.add_argument('--split', action='append', required=True,
                       help='Split account and amount as ACCOUNT=AMOUNT (repeatable, at least 2)')
    cmb_c.add_argument('--type', dest='record_type', choices=('expense', 'income'), default='expense')
    cmb_c.add_argument('--amount', help='Optional expected total (must equal sum of splits)')
    cmb_c.add_argument('--currency', help='ISO currency code (defaults to split account currency)')
    cmb_c.add_argument('--date', help='YYYY-MM-DD (Asia/Shanghai)')
    cmb_c.add_argument('--time', help='HH:mm (Asia/Shanghai)')
    cmb_c.add_argument('--note', default='')
    cmb_c.add_argument('--tag', action='append', help='Tag name or ID (repeatable)')
    cmb_c.add_argument('--tags', help='Comma-separated tag names or IDs')
    cmb_c.add_argument('--no-count', action='store_true')
    cmb_c.add_argument('--no-budget', action='store_true')
    cmb_c.add_argument('--id', dest='record_id', help='Optional explicit uppercase UUID for main record')
    add_realm_write_mode(cmb_c)
    cmb_d = cmb_a.add_parser('delete', help='Atomically soft-delete a combination main + all split children; defaults to dry-run')
    cmb_d.add_argument('target', help='Main or split child record ID (pKey)')
    add_realm_write_mode(cmb_d)

    rec_p = commands.add_parser('recurring', help='Recurring accounting plans (PSRegularAccountingModel, isInstallment=false)')
    rec_a = rec_p.add_subparsers(dest='action', required=True)
    rec_l = rec_a.add_parser('list', help='List recurring accounting plans')
    rec_l.add_argument('--book', help='Filter by book name or ID')
    rec_l.add_argument('--type', dest='plan_type', choices=('all', 'expense', 'income', 'transfer'), default='all')
    rec_l.add_argument('--status', choices=('all', 'active', 'paused', 'archived', 'completed', 'deleted'), default='all')
    rec_l.add_argument('--all', action='store_true', help='Include soft-deleted plans')
    rec_sh = rec_a.add_parser('show', help='Show one recurring plan by name or ID')
    rec_sh.add_argument('target', help='Plan name or stable ID (pKey)')
    rec_c = rec_a.add_parser('create', help='Create an ordinary recurring accounting plan; defaults to dry-run')
    rec_c.add_argument('--name', required=True, help='Plan name')
    rec_c.add_argument('--type', dest='record_type', choices=('expense', 'income', 'transfer'), default='expense')
    rec_c.add_argument('--amount', required=True, help='Positive recurring amount')
    rec_c.add_argument('--repeat', required=True, help='Repeat schedule: daily, weekly, or monthly')
    rec_c.add_argument('--interval', type=int, default=1, help='Repeat interval >= 1 (default 1)')
    rec_c.add_argument('--days', help='Weekly (sun..sat or 0..6) or monthly (1..31) comma-separated days')
    rec_c.add_argument('--book', help='Target book name or ID')
    rec_c.add_argument('--category', help='Category name or ID (required for expense/income)')
    rec_c.add_argument('--account', help='Account name or ID (for expense/income)')
    rec_c.add_argument('--from-account', help='Source account (required for transfer)')
    rec_c.add_argument('--to-account', help='Destination account (required for transfer)')
    rec_c.add_argument('--currency', help='ISO currency code')
    rec_c.add_argument('--start-date', help='YYYY-MM-DD (Asia/Shanghai; default today)')
    rec_c.add_argument('--end-date', help='Optional end date YYYY-MM-DD (Asia/Shanghai)')
    rec_c.add_argument('--max-count', type=int, default=0, help='Maximum executions (0 = unlimited)')
    rec_c.add_argument('--note', default='')
    rec_c.add_argument('--tag', action='append')
    rec_c.add_argument('--tags')
    rec_c.add_argument('--no-count', action='store_true')
    rec_c.add_argument('--no-budget', action='store_true')
    rec_c.add_argument('--claim', action='store_true')
    rec_c.add_argument('--paused', action='store_true')
    rec_c.add_argument('--id', dest='plan_id', help='Optional explicit uppercase UUID')
    add_realm_write_mode(rec_c)
    rec_e = rec_a.add_parser('edit', help='Edit a recurring accounting plan; defaults to dry-run')
    rec_e.add_argument('target', help='Plan name or stable ID (pKey)')
    rec_e.add_argument('--name')
    rec_e.add_argument('--amount')
    rec_e.add_argument('--interval', type=int)
    rec_e.add_argument('--days')
    rec_e.add_argument('--end-date')
    rec_e.add_argument('--clear-end-date', action='store_true')
    rec_e.add_argument('--max-count', type=int)
    rec_e.add_argument('--note')
    rec_e.add_argument('--no-count', action='store_true')
    rec_e.add_argument('--count', action='store_true')
    rec_e.add_argument('--no-budget', action='store_true')
    rec_e.add_argument('--budget', action='store_true')
    rec_e.add_argument('--claim', action='store_true')
    rec_e.add_argument('--no-claim', action='store_true')
    add_realm_write_mode(rec_e)
    for r_act in ('pause', 'resume', 'archive', 'unarchive', 'delete'):
        rp = rec_a.add_parser(r_act, help=f'{r_act.capitalize()} a recurring plan; defaults to dry-run')
        rp.add_argument('target', help='Plan name or stable ID (pKey)')
        add_realm_write_mode(rp)

    inst_p = commands.add_parser('installment', help='Installment plans (PSRegularAccountingModel, isInstallment=true)')
    inst_a = inst_p.add_subparsers(dest='action', required=True)
    inst_l = inst_a.add_parser('list', help='List installment plans')
    inst_l.add_argument('--account', help='Filter by installment account name or ID')
    inst_l.add_argument('--status', choices=('all', 'active', 'completed', 'archived', 'deleted'), default='all')
    inst_l.add_argument('--all', action='store_true', help='Include soft-deleted plans')
    inst_sh = inst_a.add_parser('show', help='Show one installment plan and all linked records')
    inst_sh.add_argument('target', help='Installment plan name or stable ID (pKey)')

    inst_c = inst_a.add_parser('create', help='Create an expense installment plan + creation record + update account installmentPrice; defaults to dry-run')
    inst_c.add_argument('--name', required=True, help='Installment plan name')
    inst_c.add_argument('--amount', required=True, help='Total principal amount (> 0)')
    inst_c.add_argument('--periods', type=int, required=True, help='Number of monthly installments (1..480)')
    inst_c.add_argument('--account', required=True, help='Active credit account (accountType=1) name or ID')
    inst_c.add_argument('--book', required=True, help='Target active book name or ID')
    inst_c.add_argument('--category', required=True, help='Expense category name or ID in --book')
    inst_c.add_argument('--total-interest', help='Total interest (>= 0; mutually exclusive with --per-interest)')
    inst_c.add_argument('--per-interest', help='Per-period interest (>= 0; mutually exclusive with --total-interest)')
    inst_c.add_argument('--start-date', help='First period date YYYY-MM-DD (Asia/Shanghai; default today)')
    inst_c.add_argument('--time', help='Optional HH:mm for start date (default now if today, 09:00 otherwise)')
    inst_c.add_argument('--end-date', help='Optional end date YYYY-MM-DD (default 4000-01-01)')
    inst_c.add_argument('--paid-periods', type=int, default=0, help='Periods already paid before creation (0..periods-1)')
    inst_c.add_argument('--deduct', choices=('equal', 'first', 'last'), default='equal', help='Interest distribution mode')
    inst_c.add_argument('--remainder', choices=('first', 'last'), default='first', help='Remainder allocation period')
    inst_c.add_argument('--round', dest='round_mode', choices=('half-up', 'down', 'up'), default='half-up', help='Per-period rounding mode (0=half-up 四舍五入, 1=down 向下舍去, 2=up 向上进位)')
    inst_c.add_argument('--fraction-digits', type=int, choices=(0, 1, 2, 3), help='Per-period decimal digits (default account currency minor units)')
    inst_c.add_argument('--keep-integer-interest', action='store_true', help='Keep integer interest when --fraction-digits 0')
    inst_c.add_argument('--debt-mode', choices=('per-period', 'at-creation'), default='per-period', help='How principal counts into account debt/balance')
    inst_c.add_argument('--interest-debt-mode', choices=('per-period', 'at-creation'), default='per-period', help='How interest counts into account debt/balance (requires --debt-mode at-creation for at-creation)')
    inst_c.add_argument('--interest-occupies-limit', action='store_true', help='Count remaining interest toward credit limit (sets isInterestNotOccupy=false)')
    inst_c.add_argument('--quota-recovered', help='Optional special quota recovered amount')
    inst_c.add_argument('--claim', action='store_true', help='Generate periods as reimbursable (type=4)')
    inst_c.add_argument('--no-count', action='store_true')
    inst_c.add_argument('--no-budget', action='store_true')
    inst_c.add_argument('--note')
    inst_c.add_argument('--tag', action='append')
    inst_c.add_argument('--tags')
    inst_c.add_argument('--id', dest='plan_id', help='Optional explicit uppercase UUID')
    add_realm_write_mode(inst_c)

    inst_e = inst_a.add_parser('edit', help='Edit an installment plan (replaces plan preserving originalInstallmentPkey & soft-deletes old generated records); defaults to dry-run')
    inst_e.add_argument('target', help='Installment plan name or stable ID (pKey)')
    inst_e.add_argument('--name')
    inst_e.add_argument('--amount')
    inst_e.add_argument('--periods', type=int)
    inst_e.add_argument('--account')
    inst_e.add_argument('--book')
    inst_e.add_argument('--category')
    inst_e.add_argument('--total-interest')
    inst_e.add_argument('--per-interest')
    inst_e.add_argument('--start-date')
    inst_e.add_argument('--time')
    inst_e.add_argument('--end-date')
    inst_e.add_argument('--paid-periods', type=int)
    inst_e.add_argument('--deduct', choices=('equal', 'first', 'last'))
    inst_e.add_argument('--remainder', choices=('first', 'last'))
    inst_e.add_argument('--round', dest='round_mode', choices=('half-up', 'down', 'up'))
    inst_e.add_argument('--fraction-digits', type=int, choices=(0, 1, 2, 3))
    inst_e.add_argument('--keep-integer-interest', action='store_true')
    inst_e.add_argument('--debt-mode', choices=('per-period', 'at-creation'))
    inst_e.add_argument('--interest-debt-mode', choices=('per-period', 'at-creation'))
    inst_e.add_argument('--interest-occupies-limit', action='store_true')
    inst_e.add_argument('--no-interest-occupies-limit', action='store_true')
    inst_e.add_argument('--quota-recovered')
    inst_e.add_argument('--clear-quota-recovered', action='store_true')
    inst_e.add_argument('--claim', action='store_true')
    inst_e.add_argument('--no-claim', action='store_true')
    inst_e.add_argument('--no-count', action='store_true')
    inst_e.add_argument('--count', action='store_true')
    inst_e.add_argument('--no-budget', action='store_true')
    inst_e.add_argument('--budget', action='store_true')
    inst_e.add_argument('--note')
    inst_e.add_argument('--tag', action='append')
    inst_e.add_argument('--tags')
    inst_e.add_argument('--clear-tags', action='store_true')
    add_realm_write_mode(inst_e)

    inst_d = inst_a.add_parser('delete', help='Soft-delete an installment plan (requires --delete-records or --keep-records); defaults to dry-run')
    inst_d.add_argument('target', help='Installment plan name or stable ID (pKey)')
    inst_d.add_argument('--delete-records', action='store_true', help='Soft-delete plan and linked non-refund records and reverse account balances')
    inst_d.add_argument('--keep-records', action='store_true', help='Soft-delete plan only and keep generated records intact')
    add_realm_write_mode(inst_d)

    for inst_act in ('archive', 'unarchive'):
        ip = inst_a.add_parser(inst_act, help=f'{inst_act.capitalize()} an installment plan; defaults to dry-run')
        ip.add_argument('target', help='Installment plan name or stable ID (pKey)')
        add_realm_write_mode(ip)

    tpl_p = commands.add_parser('template', help='Accounting templates (ICTempleteModel)')
    tpl_a = tpl_p.add_subparsers(dest='action', required=True)
    tpl_l = tpl_a.add_parser('list', help='List accounting templates')
    tpl_l.add_argument('--book', help='Filter by book name or ID')
    tpl_l.add_argument('--type', dest='plan_type', choices=('all', 'expense', 'income', 'transfer'), default='all')
    tpl_l.add_argument('--all', action='store_true', help='Include hidden, sourceType=1, and deleted templates')
    tpl_sh = tpl_a.add_parser('show', help='Show one template by name or ID')
    tpl_sh.add_argument('target', help='Template name or stable ID (pKey)')
    tpl_c = tpl_a.add_parser('create', help='Create an accounting template; defaults to dry-run')
    tpl_c.add_argument('--name', required=True, help='Unique template name')
    tpl_c.add_argument('--type', dest='record_type', choices=('expense', 'income', 'transfer'), default='expense')
    tpl_c.add_argument('--amount', help='Optional default amount')
    tpl_c.add_argument('--book', help='Target book name or ID')
    tpl_c.add_argument('--category', help='Category name or ID (requires --book)')
    tpl_c.add_argument('--account', help='Account name or ID (expense/income)')
    tpl_c.add_argument('--from-account', help='Source account (transfer)')
    tpl_c.add_argument('--to-account', help='Destination account (transfer)')
    tpl_c.add_argument('--currency', help='ISO currency code')
    tpl_c.add_argument('--note', default='')
    tpl_c.add_argument('--fee', help='Optional default fee amount')
    tpl_c.add_argument('--discount', help='Optional default discount amount')
    tpl_c.add_argument('--claim', action='store_true')
    tpl_c.add_argument('--hidden', action='store_true')
    tpl_c.add_argument('--id', dest='template_id', help='Optional explicit uppercase UUID')
    add_realm_write_mode(tpl_c)
    tpl_e = tpl_a.add_parser('edit', help='Edit an accounting template; defaults to dry-run')
    tpl_e.add_argument('target', help='Template name or stable ID (pKey)')
    tpl_e.add_argument('--name')
    tpl_e.add_argument('--amount')
    tpl_e.add_argument('--note')
    tpl_e.add_argument('--fee')
    tpl_e.add_argument('--discount')
    tpl_e.add_argument('--claim', action='store_true')
    tpl_e.add_argument('--no-claim', action='store_true')
    tpl_e.add_argument('--hidden', action='store_true')
    tpl_e.add_argument('--visible', action='store_true')
    add_realm_write_mode(tpl_e)
    tpl_d = tpl_a.add_parser('delete', help='Soft-delete an accounting template (status=2); defaults to dry-run')
    tpl_d.add_argument('target', help='Template name or stable ID (pKey)')
    add_realm_write_mode(tpl_d)

    img_p = commands.add_parser('images', help='Image attachments (ICImageRecordModel & ICRecordModel.imageKeys; read-only)')
    img_a = img_p.add_subparsers(dest='action', required=True)
    img_l = img_a.add_parser('list', help='List image attachments and ICImageRecordModel rows')
    img_l.add_argument('--book', help='Filter by book name or ID')
    img_l.add_argument('--from', dest='from_date')
    img_l.add_argument('--to', dest='to_date')
    img_sh = img_a.add_parser('show', help='Show image attachment metadata for a record or image ID')
    img_sh.add_argument('target', help='Record ID, image key/URL, or ICImageRecordModel ID')
    for img_guard in ('add', 'delete'):
        img_g = img_a.add_parser(img_guard, help=f'Refused offline ({img_guard}): IMAGE_WRITE_UNSUPPORTED')
        img_g.add_argument('target', nargs='?')
        add_realm_write_mode(img_g)

    sys_p = commands.add_parser('system', help='Read-only Realm system/sync/profile/settings tables')
    sys_a = sys_p.add_subparsers(dest='action', required=True)
    sys_a.add_parser('tables', help='List all 25 Realm tables and row counts')
    sys_a.add_parser('settings', help='Show synced preference settings (ICUserDefaultSyncModel & default book style)')
    sys_a.add_parser('profile', help='Show user profile, VIP, iCloud backup, and import history metadata')
    return root


TAG_KINDS = {'create': 'tag-create', 'rename': 'tag-rename', 'set-color': 'tag-set-color',
             'archive': 'tag-archive', 'unarchive': 'tag-unarchive', 'move-group': 'tag-move-group',
             'move': 'tag-move-group', 'reorder': 'tag-reorder', 'delete': 'tag-delete'}
TAG_GROUP_KINDS = {'create': 'tag-group-create', 'rename': 'tag-group-rename',
                   'archive': 'tag-group-archive', 'unarchive': 'tag-group-unarchive',
                   'reorder': 'tag-group-reorder', 'delete': 'tag-group-delete'}
CATEGORY_KINDS = {'create': 'category-create', 'edit': 'category-edit',
                  'batch-icon': 'category-batch-icon', 'reorder': 'category-reorder',
                  'delete': 'category-delete', 'archive': 'category-archive',
                  'unarchive': 'category-unarchive'}
ACCOUNT_KINDS = {'create': 'account-create', 'set-logo': 'account-set-logo',
                 'move-group': 'account-move-group', 'reorder': 'account-reorder',
                 'archive': 'account-archive', 'unarchive': 'account-unarchive',
                 'delete': 'account-delete'}
SAVING_KINDS = {'create': 'saving-create', 'deposit': 'saving-deposit', 'withdraw': 'saving-withdraw',
                'archive': 'saving-archive', 'unarchive': 'saving-unarchive', 'delete': 'saving-delete'}
DEBT_KINDS = {'create': 'debt-create', 'borrow': 'debt-borrow', 'lend': 'debt-lend',
              'repay': 'debt-repay', 'collect': 'debt-collect'}
REIMBURSE_KINDS = {'create': 'reimburse-create', 'settle': 'reimburse-settle', 'delete': 'reimburse-delete'}
TRANSFER_KINDS = {'edit': 'transfer-edit', 'delete': 'transfer-delete'}
REFUND_KINDS = {'create': 'refund-create', 'delete': 'refund-delete'}
FEE_KINDS = {'set': 'fee-set', 'delete': 'fee-delete'}
BUDGET_KINDS = {'set': 'budget-set', 'delete': 'budget-delete'}
BOOK_KINDS = {'create': 'book-create', 'rename': 'book-rename', 'archive': 'book-archive', 'unarchive': 'book-unarchive'}
BATCH_KINDS = {'rollback': 'batch-rollback', 'edit': 'batch-edit'}
COMBINATION_KINDS = {'create': 'combination-create', 'delete': 'combination-delete'}
RECURRING_KINDS = {'create': 'recurring-create', 'edit': 'recurring-edit', 'pause': 'recurring-pause',
                   'resume': 'recurring-resume', 'archive': 'recurring-archive',
                   'unarchive': 'recurring-unarchive', 'delete': 'recurring-delete'}
INSTALLMENT_KINDS = {'create': 'installment-create', 'edit': 'installment-edit',
                     'archive': 'installment-archive', 'unarchive': 'installment-unarchive',
                     'delete': 'installment-delete'}
TEMPLATE_KINDS = {'create': 'template-create', 'edit': 'template-edit', 'delete': 'template-delete'}


def execute(options, reader, opener, directory):
    write_reader = capture_for_write if reader is capture else reader
    if options.command == 'update':
        from icost_update import update as run_update
        result = run_update(check_only=bool(getattr(options, 'check', False)))
        # Keep the standard data envelope and also expose the documented fields at top level.
        return {'status': 'ok', 'data': result, 'meta': {}, **result}
    if options.command == 'backups':
        from icost_backups import run_backups_list, run_backups_prune
        if options.action == 'list':
            return run_backups_list(options, directory)
        return run_backups_prune(options, reader, directory)
    if options.command == 'record' and options.action in ('edit', 'delete'):
        from icost_realm import run as run_realm_write
        return run_realm_write('record-' + options.action, options, reader, directory)
    if options.command == 'account' and options.action == 'rename':
        from icost_realm import run as run_realm_write
        return run_realm_write('account-rename', options, reader, directory)
    if options.command == 'account' and options.action == 'balance-adjust':
        from icost_realm import run as run_realm_write
        return run_realm_write('account-balance-adjust', options, reader, directory)
    if options.command == 'tag':
        from icost_realm import run as run_realm_write
        return run_realm_write(TAG_KINDS[options.action], options, reader, directory)
    if options.command == 'tag-group':
        from icost_realm import run as run_realm_write
        return run_realm_write(TAG_GROUP_KINDS[options.action], options, reader, directory)
    if options.command == 'category' and options.action != 'icons':
        from icost_realm import run as run_realm_write
        return run_realm_write(CATEGORY_KINDS[options.action], options, reader, directory)
    if options.command == 'account' and options.action in ACCOUNT_KINDS:
        from icost_realm import run as run_realm_write
        return run_realm_write(ACCOUNT_KINDS[options.action], options, reader, directory)
    if options.command in ('saving', 'savings'):
        if options.action in SAVING_KINDS:
            from icost_realm import run as run_realm_write
            return run_realm_write(SAVING_KINDS[options.action], options, reader, directory)
        from icost_saving import format_savings_list, format_saving_show
        response = reader({'action': 'savings'})
        data = response['data']
        meta = response.get('meta', {})
        if options.action == 'list':
            formatted = format_savings_list(data, plan_type=getattr(options, 'plan_type', None),
                                            include_archived=bool(getattr(options, 'all', False)),
                                            archived_only=bool(getattr(options, 'archived', False)))
            return {'status': 'ok', 'data': formatted, 'meta': meta,
                    'schemaVersion': response.get('schemaVersion')}
        if options.action == 'show':
            formatted = format_saving_show(data, options.saving)
            return {'status': 'ok', 'data': formatted, 'meta': meta,
                    'schemaVersion': response.get('schemaVersion')}
    if options.command in ('debt', 'debts'):
        if options.action in DEBT_KINDS:
            from icost_realm import run as run_realm_write
            return run_realm_write(DEBT_KINDS[options.action], options, reader, directory)
        from icost_debt import format_debts_list, format_debt_show
        response = reader({'action': 'debts'})
        data = response['data']
        meta = response.get('meta', {})
        if options.action == 'list':
            formatted = format_debts_list(data, kind=getattr(options, 'kind', 'all'),
                                          status=getattr(options, 'status', 'all'),
                                          include_archived=bool(getattr(options, 'all', False)))
            return {'status': 'ok', 'data': formatted, 'meta': meta,
                    'schemaVersion': response.get('schemaVersion')}
        if options.action == 'show':
            formatted = format_debt_show(data, options.debt_account, kind=getattr(options, 'kind', None))
            return {'status': 'ok', 'data': formatted, 'meta': meta,
                    'schemaVersion': response.get('schemaVersion')}
    if options.command == 'reimburse':
        if options.action in REIMBURSE_KINDS:
            from icost_realm import run as run_realm_write
            return run_realm_write(REIMBURSE_KINDS[options.action], options, reader, directory)
        from icost_reconcile import fetch_full_snapshot
        from icost_reimburse import format_reimburse_list, format_reimburse_show
        response = fetch_full_snapshot(reader, windowed=bool(getattr(options, 'windowed', False)))
        data = response['data']
        meta = response.get('meta', {})
        if options.action == 'list':
            formatted = format_reimburse_list(
                data,
                status=getattr(options, 'status', 'all'),
                book=getattr(options, 'book', None),
                account=getattr(options, 'account', None),
                from_date=getattr(options, 'from_date', None),
                to_date=getattr(options, 'to_date', None),
            )
            return {'status': 'ok', 'data': formatted, 'meta': meta,
                    'schemaVersion': response.get('schemaVersion')}
        if options.action == 'show':
            formatted = format_reimburse_show(data, options.target)
            return {'status': 'ok', 'data': formatted, 'meta': meta,
                    'schemaVersion': response.get('schemaVersion')}
    if options.command == 'reconcile':
        from icost_reconcile import fetch_full_snapshot, format_reconcile
        response = fetch_full_snapshot(reader, windowed=bool(getattr(options, 'windowed', False)))
        formatted = format_reconcile(
            response['data'],
            account_selector=getattr(options, 'account', None),
            stale_claim_days=getattr(options, 'stale_claim_days', 30),
            include_monthly=bool(getattr(options, 'include_monthly', False)),
        )
        return {'status': 'ok', 'data': formatted, 'meta': response.get('meta', {}),
                'schemaVersion': response.get('schemaVersion')}
    if options.command == 'dedupe':
        from icost_reconcile import fetch_full_snapshot, format_dedupe
        response = fetch_full_snapshot(reader, windowed=bool(getattr(options, 'windowed', False)))
        formatted = format_dedupe(
            response['data'],
            window_seconds=getattr(options, 'window', 120),
            book=getattr(options, 'book', None),
            account=getattr(options, 'account', None),
            from_date=getattr(options, 'from_date', None),
            to_date=getattr(options, 'to_date', None),
            same_category=bool(getattr(options, 'same_category', False)),
            include_transfers=not bool(getattr(options, 'no_transfers', False)),
        )
        return {'status': 'ok', 'data': formatted, 'meta': response.get('meta', {}),
                'schemaVersion': response.get('schemaVersion')}
    if options.command == 'transfer':
        from icost_realm import run as run_realm_write
        return run_realm_write(TRANSFER_KINDS[options.action], options, reader, directory)
    if options.command == 'refund':
        if options.action in REFUND_KINDS:
            from icost_realm import run as run_realm_write
            return run_realm_write(REFUND_KINDS[options.action], options, reader, directory)
        from icost_reconcile import fetch_full_snapshot
        from icost_refund_fee import format_refund_list, format_refund_show
        response = fetch_full_snapshot(reader, windowed=bool(getattr(options, 'windowed', False)))
        if options.action == 'list':
            formatted = format_refund_list(
                response['data'],
                status=getattr(options, 'status', 'all'),
                book=getattr(options, 'book', None),
                account=getattr(options, 'account', None),
                from_date=getattr(options, 'from_date', None),
                to_date=getattr(options, 'to_date', None),
            )
            return {'status': 'ok', 'data': formatted, 'meta': response.get('meta', {}),
                    'schemaVersion': response.get('schemaVersion')}
        if options.action == 'show':
            formatted = format_refund_show(response['data'], options.target)
            return {'status': 'ok', 'data': formatted, 'meta': response.get('meta', {}),
                    'schemaVersion': response.get('schemaVersion')}
    if options.command == 'fee':
        if options.action in FEE_KINDS:
            from icost_realm import run as run_realm_write
            return run_realm_write(FEE_KINDS[options.action], options, reader, directory)
        from icost_reconcile import fetch_full_snapshot
        from icost_refund_fee import format_fee_list, format_fee_show
        response = fetch_full_snapshot(reader, windowed=bool(getattr(options, 'windowed', False)))
        if options.action == 'list':
            formatted = format_fee_list(
                response['data'],
                book=getattr(options, 'book', None),
                account=getattr(options, 'account', None),
                from_date=getattr(options, 'from_date', None),
                to_date=getattr(options, 'to_date', None),
            )
            return {'status': 'ok', 'data': formatted, 'meta': response.get('meta', {}),
                    'schemaVersion': response.get('schemaVersion')}
        if options.action == 'show':
            formatted = format_fee_show(response['data'], options.target)
            return {'status': 'ok', 'data': formatted, 'meta': response.get('meta', {}),
                    'schemaVersion': response.get('schemaVersion')}
    if options.command in ('budget', 'budgets'):
        if options.action in BUDGET_KINDS:
            from icost_realm import run as run_realm_write
            return run_realm_write(BUDGET_KINDS[options.action], options, reader, directory)
        from icost_budget import format_budget_list, format_budget_show
        response = reader({'action': 'budgets'})
        if options.action == 'list':
            formatted = format_budget_list(
                response['data'],
                book=getattr(options, 'book', None),
                period_type=getattr(options, 'period_type', 'all'),
                year=getattr(options, 'year', None),
                month=getattr(options, 'month', None),
                include_deleted=bool(getattr(options, 'all', False)),
            )
            return {'status': 'ok', 'data': formatted, 'meta': response.get('meta', {}),
                    'schemaVersion': response.get('schemaVersion')}
        if options.action == 'show':
            formatted = format_budget_show(
                response['data'],
                target=getattr(options, 'target', None),
                book=getattr(options, 'book', None),
                period_type=getattr(options, 'period_type', 'month'),
                year=getattr(options, 'year', None),
                month=getattr(options, 'month', None),
                week=getattr(options, 'week', None),
            )
            return {'status': 'ok', 'data': formatted, 'meta': response.get('meta', {}),
                    'schemaVersion': response.get('schemaVersion')}
    if options.command == 'book':
        from icost_realm import run as run_realm_write
        return run_realm_write(BOOK_KINDS[options.action], options, reader, directory)
    if options.command == 'batch':
        from icost_realm import run as run_realm_write
        return run_realm_write(BATCH_KINDS[options.action], options, reader, directory)
    if options.command == 'combination':
        if options.action in COMBINATION_KINDS:
            from icost_realm import run as run_realm_write
            return run_realm_write(COMBINATION_KINDS[options.action], options, reader, directory)
        from icost_reconcile import fetch_full_snapshot
        from icost_combination import format_combination_list, format_combination_show
        response = fetch_full_snapshot(reader, windowed=bool(getattr(options, 'windowed', False)))
        if options.action == 'list':
            formatted = format_combination_list(
                response['data'],
                status=getattr(options, 'status', 'all'),
                book=getattr(options, 'book', None),
                account=getattr(options, 'account', None),
                from_date=getattr(options, 'from_date', None),
                to_date=getattr(options, 'to_date', None),
            )
            return {'status': 'ok', 'data': formatted, 'meta': response.get('meta', {}),
                    'schemaVersion': response.get('schemaVersion')}
        if options.action == 'show':
            formatted = format_combination_show(response['data'], options.target)
            return {'status': 'ok', 'data': formatted, 'meta': response.get('meta', {}),
                    'schemaVersion': response.get('schemaVersion')}
    if options.command == 'recurring':
        if options.action in RECURRING_KINDS:
            from icost_realm import run as run_realm_write
            return run_realm_write(RECURRING_KINDS[options.action], options, reader, directory)
        from icost_regular import format_recurring_list, format_recurring_show
        response = reader({'action': 'regularPlans'})
        if options.action == 'list':
            formatted = format_recurring_list(
                response['data'],
                book=getattr(options, 'book', None),
                plan_type=getattr(options, 'plan_type', 'all'),
                status=getattr(options, 'status', 'all'),
                include_deleted=bool(getattr(options, 'all', False)),
            )
            return {'status': 'ok', 'data': formatted, 'meta': response.get('meta', {}),
                    'schemaVersion': response.get('schemaVersion')}
        if options.action == 'show':
            formatted = format_recurring_show(response['data'], options.target)
            return {'status': 'ok', 'data': formatted, 'meta': response.get('meta', {}),
                    'schemaVersion': response.get('schemaVersion')}
    if options.command == 'installment':
        if options.action in INSTALLMENT_KINDS:
            from icost_realm import run as run_realm_write
            return run_realm_write(INSTALLMENT_KINDS[options.action], options, reader, directory)
        from icost_regular import format_installment_list, format_installment_show
        response = reader({'action': 'regularPlans'})
        if options.action == 'list':
            formatted = format_installment_list(
                response['data'],
                account=getattr(options, 'account', None),
                status=getattr(options, 'status', 'all'),
                include_deleted=bool(getattr(options, 'all', False)),
            )
            return {'status': 'ok', 'data': formatted, 'meta': response.get('meta', {}),
                    'schemaVersion': response.get('schemaVersion')}
        if options.action == 'show':
            formatted = format_installment_show(response['data'], options.target)
            return {'status': 'ok', 'data': formatted, 'meta': response.get('meta', {}),
                    'schemaVersion': response.get('schemaVersion')}
    if options.command == 'template':
        if options.action in TEMPLATE_KINDS:
            from icost_realm import run as run_realm_write
            return run_realm_write(TEMPLATE_KINDS[options.action], options, reader, directory)
        from icost_template import format_template_list, format_template_show
        response = reader({'action': 'templates'})
        if options.action == 'list':
            formatted = format_template_list(
                response['data'],
                book=getattr(options, 'book', None),
                plan_type=getattr(options, 'plan_type', 'all'),
                include_all=bool(getattr(options, 'all', False)),
            )
            return {'status': 'ok', 'data': formatted, 'meta': response.get('meta', {}),
                    'schemaVersion': response.get('schemaVersion')}
        if options.action == 'show':
            formatted = format_template_show(response['data'], options.target)
            return {'status': 'ok', 'data': formatted, 'meta': response.get('meta', {}),
                    'schemaVersion': response.get('schemaVersion')}
    if options.command == 'images':
        if options.action in ('add', 'delete'):
            raise IcostError(
                'IMAGE_WRITE_UNSUPPORTED',
                'Image attachments cannot be written offline: ICImageOSSUploader (iCost/ICImageOSSUploader.swift) '
                'uploads to Qiniu CDN (http://imgcdn.icostapp.com) using remote qnk keys & makeUploadToken(forKey:), '
                'and ICRemoteFileOSSUploader+Token fetches Tencent COS STS tokens from '
                'https://serverless.icostapp.com/api/backupfile/token; use `images list/show` (read-only).',
            )
        from icost_template import format_images_list, format_images_show
        response = reader({'action': 'images'})
        if options.action == 'list':
            formatted = format_images_list(
                response['data'],
                book=getattr(options, 'book', None),
                from_date=getattr(options, 'from_date', None),
                to_date=getattr(options, 'to_date', None),
            )
            return {'status': 'ok', 'data': formatted, 'meta': response.get('meta', {}),
                    'schemaVersion': response.get('schemaVersion')}
        if options.action == 'show':
            formatted = format_images_show(response['data'], options.target)
            return {'status': 'ok', 'data': formatted, 'meta': response.get('meta', {}),
                    'schemaVersion': response.get('schemaVersion')}
    if options.command == 'system':
        from icost_template import format_system_view
        response = reader({'action': 'systemTables'})
        formatted = format_system_view(response['data'], options.action)
        return {'status': 'ok', 'data': formatted, 'meta': response.get('meta', {}),
                'schemaVersion': response.get('schemaVersion')}
    if options.command in ('category', 'categories') and options.action == 'icons':
        from icost_catalog import search_icons
        limit = getattr(options, 'limit', None)
        offset = getattr(options, 'offset', 0) or 0
        if limit is not None and not 1 <= limit <= 1000:
            raise IcostError('INVALID_PAGE', 'limit must be 1..1000')
        if not 0 <= offset <= 1000000:
            raise IcostError('INVALID_PAGE', 'offset must be 0..1000000')
        data = search_icons(style=getattr(options, 'style', None) or 'all',
                            group=getattr(options, 'group', None),
                            search=getattr(options, 'search', None), limit=limit, offset=offset)
        return {'status': 'ok', 'data': data, 'meta': {'catalogSource': data['catalog']['source']}}
    if options.command in ('account', 'accounts') and options.action == 'logos':
        from icost_catalog import search_logos
        limit = getattr(options, 'limit', None)
        offset = getattr(options, 'offset', 0) or 0
        if limit is not None and not 1 <= limit <= 1000:
            raise IcostError('INVALID_PAGE', 'limit must be 1..1000')
        if not 0 <= offset <= 1000000:
            raise IcostError('INVALID_PAGE', 'offset must be 0..1000000')
        data = search_logos(kind=getattr(options, 'kind', None) or 'all',
                            search=getattr(options, 'search', None), limit=limit, offset=offset)
        return {'status': 'ok', 'data': data, 'meta': {'catalogSource': data['catalog']['source']}}
    if options.command == 'accounts' and options.action == 'groups':
        return {'status': 'ok', **reader({'action': 'assetGroups'})}
    if options.command in ('tags', 'tag-groups'):
        response = reader({'action': 'tags'})
        data = response['data']
        meta = response.get('meta', {})
        if options.command == 'tag-groups' or options.action == 'groups':
            groups = data.get('groups', [])
            if not getattr(options, 'all', False):
                groups = [g for g in groups if not g.get('archived')]
            return {'status': 'ok', 'data': {'groups': groups, 'summary': data.get('summary', {})},
                    'meta': meta, 'schemaVersion': response.get('schemaVersion')}
        if options.action == 'list':
            from icost_tags import format_tags_list
            formatted = format_tags_list(data, include_archived=bool(getattr(options, 'all', False)),
                                         group_filter=getattr(options, 'group', None))
            return {'status': 'ok', 'data': formatted, 'meta': meta,
                    'schemaVersion': response.get('schemaVersion')}
        if options.action == 'show':
            from icost_tags import resolve_tag
            tag = resolve_tag(data.get('tags', []), options.tag, include_archived=True)
            group = next((g for g in data.get('groups', []) if g.get('id') == tag.get('groupId')), None)
            return {'status': 'ok', 'data': {'tag': tag, 'group': group,
                                              'dangling': data.get('dangling', {}),
                                              'summary': data.get('summary', {})},
                    'meta': meta, 'schemaVersion': response.get('schemaVersion')}
        if options.action == 'audit':
            tags = data.get('tags', [])
            groups = data.get('groups', [])
            titles, indexes, group_indexes = {}, {}, {}
            for item in tags:
                titles.setdefault((item.get('title') or '').casefold(), []).append(item['id'])
                indexes.setdefault(item.get('index'), []).append(item['id'])
            for item in groups:
                group_indexes.setdefault(item.get('index'), []).append(item['id'])
            return {'status': 'ok', 'data': {
                'summary': data.get('summary', {}), 'dangling': data.get('dangling', {}),
                'duplicateTitles': [{'title': k, 'ids': v} for k, v in titles.items() if len(v) > 1],
                'duplicateTagIndexes': [{'index': k, 'ids': v} for k, v in indexes.items() if len(v) > 1],
                'duplicateGroupIndexes': [{'index': k, 'ids': v} for k, v in group_indexes.items() if len(v) > 1],
                'tagsWithoutUsage': [{'id': t['id'], 'title': t['title']} for t in tags
                                     if not t.get('archived') and not t.get('usageCount')],
            }, 'meta': meta, 'schemaVersion': response.get('schemaVersion')}
    if options.command == 'currencies':
        return {'status': 'ok', 'data': {'items': currency_items(), 'defaultCurrency': 'CNY'},
                'meta': {'catalogSource': 'iCost 4.7.0 supportCurrencyList', 'minorUnitsSource': 'ISO 4217 2026-09-17; legacy BGN=2', 'liveCurrencySettings': False}}
    if options.command == 'records' and options.action == 'import':
        from icost_importer import run_import
        result = run_import(options, write_reader if options.confirm else reader, opener, directory, operation_store, submit)
        if options.confirm and result.get('status') in ('confirmed', 'already-recorded'):
            from icost_backups import attach_backup_summary
            attach_backup_summary(result, directory)
        return result
    if options.command == 'imports':
        from icost_importer import show_import
        return {'status': 'ok', 'data': show_import(options.batch_id, directory, validate_store, validate_state_file)}
    if options.command == 'operations':
        return {'status': 'ok', 'data': show_operation(options.request_id, directory)}
    if options.command == 'record':
        validate_write_options(options)
        if options.confirm:
            result = submit(options, write_reader, opener, directory)
            if result.get('status') in ('confirmed', 'already-recorded'):
                from icost_backups import attach_backup_summary
                attach_backup_summary(result, directory)
            return result
        response = read_context(options, reader)
        intent, url = prepare(options, response['data'])
        record = matching_record(response['data'], intent)
        ledger_entry = icost_ledger.lookup(icost_ledger.load(directory), options.request_id)
        if record is None and ledger_entry is not None:
            row = lookup_record(ledger_entry['recordId'], reader)
            if row is not None and row.get('status') in (0, 1):
                record_matches_intent(row, intent)
                record = row
        try:
            previous = show_operation(options.request_id, directory)
        except IcostError as error:
            if error.code != 'OPERATION_NOT_FOUND':
                raise
            previous = None
        if previous and canonical(previous['intent']) != canonical(intent):
            raise IcostError('REQUEST_ID_INTENT_MISMATCH', 'This request ID already belongs to a different intent')
        return {'status': 'dry-run', 'data': {'intent': intent, 'url': url,
                'openedUrl': False, 'existingRecordId': record['id'] if record else None,
                'operationStatus': previous['status'] if previous else None,
                'wouldDispatch': not previous and ledger_entry is None and record is None},
                'meta': response.get('meta', {})}
    if options.command == 'doctor':
        response = reader({'action': 'doctor'})
        response['data']['writePolicy'] = {
            'actions': ['expense', 'income', 'transfer'], 'currency': 'CNY',
            'defaultCurrency': 'CNY', 'supportedCurrencies': list(CURRENCY_DIGITS),
            'currencyPrecision': 'ISO-4217-exact-no-rounding', 'sameCurrencyAccountsOnly': True,
            'accountManagement': {'read': True, 'write': False, 'activeStatus': 1,
                                  'officialUrlWrite': False,
                                  'directRealmAccountCommands': ['account rename', 'account balance-adjust'],
                                  'extended': {
                                      'write': True,
                                      'directRealmCommands': ['account create', 'account set-logo',
                                                               'account move-group', 'account reorder',
                                                               'account archive', 'account unarchive',
                                                               'account delete'],
                                      'notImplemented': [],
                                      'deletePolicy': 'account delete requires balance == 0, no regular/installment templates, and no active records (or --keep-records for plain type 0/1 records only); sets status=2, syncStatus=0 and removes pKey from all modelType=0 ICAssetSortModel rows in one tx',
                                      'note': 'legacy accountManagement.write/officialUrlWrite/directRealmAccountCommands fields are kept for compatibility; extended holds v0.6/v0.7 commands',
                                      'verification': {'account create': 'clone-verified; temporary account create+delete cycle live-tested (with sort row cleanup)',
                                                       'account set-logo': 'live-verified 2026-12-26 with iCloud sync ON on dedicated test account (logo/color set -> syncStatus 1 -> restored to exact baseline)',
                                                       'account move-group': 'live-verified 2026-12-26 with iCloud sync ON on dedicated test account (moved to Other and back to Common, syncStatus 1)',
                                                       'account reorder': '--book default live-verified 2026-12-26 (swap + restore on all 3 modelType=0 sort rows, syncStatus 1, content restored); global exact permutation clone-verified',
                                                       'account archive/unarchive': 'live-verified 2026-12-26 with iCloud sync ON on dedicated test account (isArchieve/isNoCount -> syncStatus 1 -> restored); hidden account isHiddenCount polarity binary+unit verified',
                                                       'account delete': 'live-verified 2026-12-26 on temporary zero-balance accounts (status=2 + sort row plist compaction -> purged on launch, no resurrection on relaunch); --keep-records clone/unit-verified'},
                                  }},
            'savingManagement': {
                'defaultMode': 'dry-run', 'requiresConfirm': True, 'requiresFullBackup': True,
                'read': ['saving list', 'saving show'],
                'write': ['saving create', 'saving deposit', 'saving withdraw', 'saving archive', 'saving unarchive', 'saving delete'],
                'planTypes': ['fixed', 'flex', '52w', '365d'],
                'deletePolicy': 'soft delete status=2, syncStatus=0; plans with linked type=3 transfer records require --keep-records or --delete-records',
                'verification': {
                    'liveVerified': ['saving create (fixed/flex/52w/365d)', 'saving deposit (with linked type=3 transfer + account balance recompute)',
                                     'saving deposit (52w auto-amount)', 'saving withdraw (--no-transfer)',
                                     'saving archive', 'saving unarchive', 'saving delete (including --delete-records)'],
                    'cloneVerified': ['saving withdraw (check-in)', 'saving delete --keep-records'],
                    'note': 'tested 2026-12-26 with iCloud sync ON using temporary CLI-LIVE-* saving plans + dedicated test account; all test plans deleted and purged (0 rows at baseline)',
                },
            },
            'debtManagement': {
                'defaultMode': 'dry-run', 'requiresConfirm': True, 'requiresFullBackup': True,
                'read': ['debt list', 'debt show'],
                'write': ['debt create', 'debt borrow', 'debt lend', 'debt repay', 'debt collect'],
                'protocol': 'ICAssetModel(accountType=2, depositType=0 borrow / 1 lend) + ICRecordModel(type=3, transferType=0)',
                'verification': {
                    'liveVerified': ['debt create (borrow/lend)', 'debt borrow', 'debt repay', 'debt lend', 'debt collect'],
                    'note': 'tested 2026-12-26 with iCloud sync ON using temporary CLI-LIVE-* debt accounts + dedicated test account; real debt accounts untouched and temp entities purged',
                },
            },
            'reimburseManagement': {
                'defaultMode': 'dry-run', 'requiresConfirm': True, 'requiresFullBackup': True,
                'read': ['reimburse list', 'reimburse show'],
                'write': ['reimburse create', 'reimburse settle', 'reimburse delete'],
                'groupShapes': ['pending', 'in_flight', 'settled_full', 'settled_partial', 'settled_excess',
                                'settled_batch', 'settled_batch_excess', 'cancelled_like'],
                'settleModes': ['full', 'partial (self-paid type=0,cST=3)', 'partial --stay-pending (new pending type=4,cST=0)',
                                'excess (income type=4,cST=4)'],
                'deletePolicy': 'soft-deletes all active records in the claim group atomically (status=2, syncStatus=0) and reverses account rawPrices in one tx',
                'verification': {
                    'liveVerified': ['reimburse create (type=4, cST=0 -> syncStatus 1)',
                                     'reimburse settle full (cST=0->1 + (4,2) -> syncStatus 1)',
                                     'reimburse settle partial (cST=0->1 + (4,2) + (0,3) -> syncStatus 1)',
                                     'reimburse settle excess (cST=0->1 + (4,2) + (4,4) -> syncStatus 1)',
                                     'reimburse delete (atomic group purge, balances restored to 0)'],
                    'cloneVerified': ['reimburse settle --stay-pending (orig.price=settle + new (4,0))',
                                      'continuous <=367-day windowed fallback fetch'],
                    'note': 'tested 2026-12-26 with iCloud sync ON in Agent CLI 测试 book using Agent CLI 测试账户 + temporary CLI-LIVE-V08-AUX; all test records/accounts purged and real accounts 0 diff',
                },
            },
            'reconcileAndDedupe': {
                'readOnly': True,
                'commands': ['reconcile', 'dedupe'],
                'balanceFormula': 'latest type=2 anchor + subsequent non-anchor deltas (all types, cST=0/1 deducts accountID, cST=2 credits toAccountID, cST=3/4 0, rates FX + ROUND_HALF_EVEN)',
                'integrityChecks': ['claims', 'refunds', 'fees', 'tags', 'categories', 'references', 'combinations', 'installments'],
                'dedupePolicy': 'read-only candidate scan (default +/-120s, same amount/currency/account); never auto-deletes',
                'verification': {'liveReadVerified': 'all active accounts reconciled with 0.00 diff; all claim groups recognised with 0 unknown shapes / 0 equation mismatches'},
            },
            'transferManagement': {
                'defaultMode': 'dry-run', 'requiresConfirm': True, 'requiresFullBackup': True,
                'write': ['transfer edit', 'transfer delete'],
                'scope': 'same-currency plain transfers (type=3, transferType=0) without fee/discount/refund/claim/installment/combination/saving/debt links',
                'guardError': 'UNSUPPORTED_TRANSFER_TYPE',
                'verification': {
                    'liveVerified': ['transfer edit (swap from/to + amount + note + date/time -> syncStatus 1, both account balances recomputed)',
                                     'transfer delete (status=2 purged on launch, no resurrection, balances restored to 0)'],
                    'cloneVerified': ['UNSUPPORTED_TRANSFER_TYPE guards on transferType=1/6 and linked records', 'TRANSFER_LINKED_TO_DEBT / TRANSFER_LINKED_TO_SAVING guards'],
                    'note': 'tested 2026-12-26 with iCloud sync ON in Agent CLI 测试 book using Agent CLI 测试账户 + temporary CLI-LIVE-V08-AUX; purged with 0 diff on real accounts/records',
                },
            },
            'tagManagement': {
                'global': True, 'defaultMode': 'dry-run', 'requiresConfirm': True, 'requiresFullBackup': True,
                'read': ['tags list', 'tags show', 'tags groups', 'tags audit', 'tag-groups list'],
                'write': ['tag create', 'tag rename', 'tag set-color', 'tag archive', 'tag unarchive',
                          'tag move-group', 'tag reorder', 'tag delete', 'tag-group create', 'tag-group rename',
                          'tag-group archive', 'tag-group unarchive', 'tag-group reorder', 'tag-group delete'],
                'recordAddTagOptions': ['--tag', '--tags'],
                'recordEditTagOptions': ['--tags', '--add-tag', '--remove-tag', '--remove-tag-key', '--clear-tags'],
                'deletePolicy': 'tag delete is a physical delete and requires --force plus exactly one of --strip-records / --leave-dangling; archive is the default safe alternative; tag-group delete moves member tags back to the default group (or --move-tags-to) in the same transaction',
                'verification': {
                    'liveVerified': ['tag create', 'tag rename', 'tag set-color', 'tag archive', 'tag unarchive',
                                     'tag move-group', 'tag reorder', 'tag delete --strip-records', 'tag-group create',
                                     'tag-group delete', 'record add --tag (official URL tag=)', 'record edit tags/marks/address'],
                    'cloneVerified': ['tag-group rename', 'tag-group archive', 'tag-group unarchive', 'tag-group reorder',
                                      'tag delete --leave-dangling', 'record edit --tags replace', '--clear-tags', '--remove-tag-key'],
                    'tagDeleteLiveEvidence': 'with iCloud sync ON, temporary tags deleted physically (one referenced tag with --strip-records and one unreferenced tag) stayed absent after sync, relaunch and a second explicit restart; no resurrection observed; final tags audit matched the pre-test baseline',
                    'testEntities': 'only temporary CLI-LIVE tags/group; all removed; real tags/groups 0 changes',
                },
            },
            'categoryManagement': {
                'read': ['categories list', 'categories icons'],
                'write': ['category create', 'category edit', 'category batch-icon', 'category reorder',
                          'category delete', 'category archive', 'category unarchive'],
                'icons': 'offline bundled catalog generated from installed /Applications/iCost.app resources',
                'deletePolicy': 'soft delete isDeleted=true (never status=2); active records require --migrate-to (rewrites typePkey+typeIconTitle+typeIconName in the same transaction, all record types relabel-only); active children, templates and budgets block deletion; global default rows (no bookId) are protected',
                'verification': {
                    'liveVerified': ['category create', 'category edit', 'category edit --sync-records', 'category batch-icon',
                                     'category reorder (temp children under temp parent)', 'category archive', 'category unarchive',
                                     'category delete --migrate-to', 'category delete (no records)'],
                    'cloneVerified': ['category archive --include-children', 'category reorder with real siblings',
                                      'category delete guards (active children/templates/budgets/global default rows)', 'category batch-icon CSV'],
                    'note': 'live test used 3 temporary categories in the test book only; all remain as soft-deleted rows (isDeleted=true, status=0, syncStatus=1) after rebuild/relaunch; real category rows 0 changes',
                },
            },
            'recordExtendedFields': {
                'mark': ['--no-count', '--count', '--no-budget', '--budget'],
                'address': ['--location', '--location-short', '--lat', '--lng', '--clear-location'],
                'verification': {
                    'liveVerified': ['record edit --add-tag', '--remove-tag', '--no-count', '--count', '--no-budget', '--budget',
                                     '--location', '--location-short', '--lat', '--lng', '--clear-location', 'record add --tag official URL'],
                    'cloneVerified': ['record edit --tags replace', '--clear-tags', '--remove-tag-key', 'record add --tags multi'],
                    'note': 'on the dedicated test book PoC record, tags/marks/location synced (syncStatus 1) and persisted; final stored tagKeys is empty string instead of baseline null (both mean no tags; the null-vs-"" convention is preserved by edits but cannot restore null once a tag was attached). Live record add returned pending READBACK_FAILED immediately after URL dispatch because the snapshot raced the App write; the record appeared with tagKeys=<tag pKey> and noCount/noBudget true and was removed by record delete + App purge',
                },
            },
            'offlineCatalog': {
                'path': 'assets/icost-catalog.json',
                'source': 'generated from /Applications/iCost.app iconTypes/colorTypes/emojiTypes/presetCategory/banks/Assets.car',
                'counts': __import__('icost_catalog').catalog().icon_counts(),
                'emojiWrites': 'refused (ICON_STYLE_UNVERIFIED)',
                'colorFormats': ['#RRGGBB', '#AARRGGBB'],
            },
            'defaultBookSupport': {
                'bookId': 'default',
                'aliases': ['default', '默认账本'],
                'recordStorage': 'ICRecordModel.mutipleBookPkey == null or ""',
                'categoryStorage': 'ICRecordTypeModelV2.bookId == null or "" (status 0 or 1)',
                'styleSource': 'ICMutipleBookDefaultStyleModel',
                'recordsListAllBooks': '--all-books',
                'urlScheme': 'omits book query parameter when writing to built-in default book',
            },
            'requiresConfirmation': True, 'realBooksAllowed': True,
            'launchPolicy': 'hidden-background',
            'financialAggregation': False, 'csvImport': True,
            'csvImportMode': 'official-url-per-row', 'nativeFileImport': False,
            'writeVerification': 'partial-live-official-url',
            'directRealmWriteVerification': 'live-verified-dedicated-test-account-and-poc-book',
            'transferRequiresExplicitDateTime': True,
            'transferLiveVerification': 'failed-default-date-explicit-date-pending',
            'unsupported': ['native-xlsx-import', 'automatic-fx-settlement',
                            'currency-exchange-transfers', 'transfer-fees',
                            'record-create-direct-realm', 'category-cascade-delete',
                            'emoji-icon-write', 'account-create-live-sync'],
            'directRealmWrites': {
                'engine': 'Realm Core 13.22.0 Object Store C API (bin/icost-realm-writer)',
                'fileFormat': 23, 'schemaVersion': SUPPORTED_SCHEMA,
                'schemaVersions': list(SUPPORTED_SCHEMAS),
                'defaultMode': 'dry-run', 'requiresConfirm': True,
                'optionalPlanHash': '--plan-hash binds the dry-run plan to confirm',
                'preWriteFullDataBackup': True, 'backupSha256Verified': True,
                'optimisticLock': 'whole-file sha256 + expected field values checked inside the Realm write transaction',
                'formatUpgradeDisabled': True, 'freshReadbackVerification': True,
                'appRunningGuard': 'confirm returns APP_RUNNING unless --quit-app or --restart-app is passed',
                'urlsOpened': False, 'requestMarkerPreserved': True,
                'ratePolicy': {
                    'explicitRate': '--rate NUM means 1 unit of record currency = NUM units of account currency (or CNY when no account is bound)',
                    'autoSource': 'newest ICCurrencyModel identifier=CNY defaultRates in the same fresh snapshot',
                    'ratesJson': '{"CNY":{"<CUR>":<rate>},"<ACCOUNT_CUR>":{"<CUR>":<rate>}} with CNY first; CNY->CNY=1; numbers are 17-significant-digit JSON numbers',
                    'accountConversion': 'recordAmount / rates[accountCurrency][recordCurrency], rounded ROUND_HALF_EVEN to the account-currency ISO minor units for the dry-run projection',
                    'invalidRates': 'INVALID_RATE for non-decimal, <=0, NaN/Infinity or out-of-range (1e-9..1e9) values; UNSUPPORTED_CURRENCY when the table lacks a usable rate; RATE_NOT_APPLICABLE when record currency equals the account currency (or CNY with no account)',
                    'rateSources': ['explicit --rate', 'ICCurrencyModel CNY defaultRates (same snapshot)', 'existing record rates when unchanged'],
                    'noSilentOneToOne': 'cross-currency conversion never falls back to an implicit 1:1 rate; missing rates are rejected or reported as unavailable',
                },
                'liveVerificationEnvironment': {
                    'ledger': 'protected PoC test book for record edit/delete tests; dedicated test account lives in a regular book',
                    'account': 'dedicated test account Agent CLI 测试账户 (CNY, balance 0, created 2026-12-26) for rename, balance-adjust, account change and cross-currency rate tests',
                    'realAccountsTouched': False,
                },
                'crossCurrencyLiveVerification': 'live-verified 2026-12-26 with sync ON on dedicated test account: 0.01 CNY -> 0.01 USD at explicit --rate 7.05 (rates {"CNY":{"USD":0.14184397163120566}}), account rawPrice -0.01 -> -0.07 exactly as previewed, syncStatus 0->1, no revert; tie probes confirmed ROUND_HALF_EVEN (0.01@2 -> 0.00, 0.03@2 -> 0.02, 0.05@2 -> 0.02); edit back to CNY -> -0.01; soft delete restored baseline (final full-table diff 0 changes)',
                'capabilities': {
                    'record edit': {
                        'status': 'live-verified',
                        'scope': 'plain type 0/1 records, plus standalone cancelled-claim type=0 expenses (claimStatusType=0 without active/settled claim group members) and matching/legacy fromAccountId expenses; transfers, anchors, active/partial/settled claims, refunds, installments, fees, toAccountId and mismatched fromAccountId are rejected',
                        'fields': ['amount', 'category', 'note', 'date', 'time', 'book', 'account', '--clear-account', 'currency', '--rate'],
                        'currencyNote': 'changing currency rewrites rates; a record may keep a different-currency account (cross-currency). --account still requires the target account currency to match the edit currency; use --clear-account for an unbound record',
                        'crossCurrency': {
                            'supported': True,
                            'ratesJson': '{"CNY":{"<CUR>":<1 CNY in CUR>},"<ACCOUNT_CUR>":{"<CUR>":<1 ACCOUNT_CUR in CUR>}}; CNY records use {"CNY":{"CNY":1}}',
                            'entries': 'CNY quote (always) plus account-currency quote whenever the account currency is not CNY; values are compact JSON numbers',
                            'explicitRate': '--rate NUM means 1 unit of record currency = NUM units of account currency (or CNY when no account is bound)',
                            'explicitRateScope': 'only when record currency differs from the account currency, or from CNY when unbound; otherwise RATE_NOT_APPLICABLE',
                            'autoRate': 'newest ICCurrencyModel identifier=CNY defaultRates from the same fresh snapshot; dry-run reports sourceModelId/sourceTimestamp/age and warns when older than 30 days',
                            'accountConversion': 'record amount / rates[accountCurrency][recordCurrency], rounded ROUND_HALF_EVEN to account-currency ISO minor units',
                            'preview': 'record edit dry-run/confirm data adds exchangeRate (source, display, rate, ratesPath, ratesValue, conversion, currencyTable) and accountImpact (old/new/same account contributions, delta, projectedRawPrice, marked projected)',
                            'noAutomaticWriteToAccount': 'the direct write only updates the record; iCost recalculates IAssetModel.price on next launch/sync',
                        },
                        'liveEvidence': 'with sync ON: CNY->USD currency edit and account set/clear edits reached syncStatus 1 and persisted; dedicated test account cross-currency 0.01 CNY -> 0.01 USD at --rate 7.05 persisted (syncStatus 1), account rawPrice recomputed -0.01 -> -0.07 matching the dry-run projection (see V05_CROSS_CURRENCY_RATES.md)',
                    },
                    'record delete': {
                        'status': 'live-verified',
                        'scope': 'plain type 0/1 records only; soft delete writes status=2, syncStatus=0 and modifyTp=now; iCost purges the row on next launch with sync ON',
                    },
                    'account rename': {
                        'status': 'live-verified',
                        'scope': 'active non-archived account; unique trimmed name 1..100 chars; optional same-value price touch on an active record where available',
                        'liveEvidence': 'dedicated test account renamed and renamed back with sync ON; syncStatus 0->1 within ~12s, persisted across iCost relaunch, no revert',
                    },
                    'account balance-adjust': {
                        'status': 'live-verified',
                        'scope': 'CNY/USD/HKD active non-hidden non-archived account; target may be zero or negative; future-dated records/anchors rejected',
                        'protocol': 'native type=2 assetUpdateType=0 status=1 syncStatus=0 anchor (remark Adjust the amount/debt to ...) + ICAssetModel.price updated in the same transaction',
                        'liveEvidence': 'dedicated test account adjusted 0->1.25->0 with sync ON; balance formula matched to the cent (1.25 minus 0.01 record = 1.24; unbound/removed back to 1.25); anchor syncStatus 0->1; no revert',
                    },
                },
                'uiRefresh': 'confirm --restart-app relaunches iCost; UI window content could not be captured in the test session (no Accessibility/Screen Recording permission), so persistence and sync were verified by fresh Realm readback and App relaunch',
                'notExposed': ['transfer/refund/installment/fee/discount/claim record edits', 'creating plain type 0/1 records without the official URL scheme', 'category cascade delete', 'emoji icon writes'],
                'v11Capabilities': {
                    'installment': 'installment list/show/create/edit/archive/unarchive/delete (PSRegularAccountingModel isInstallment=true + type=3 transferType=6 creation record + ICAssetModel.installmentPrice & anchor-aware rawPrice; aligned with ICInstallmentEditViewController.saveInstallmentAction & PSRegularAccountingHelper.handleInstallment/deleteInstallmentPlan)',
                    'reconcile': 'accounts for type=3 transferType=5/6 installment creation, extraPrice origin records, installment price arrays, and credit account installmentPrice checks',
                },
                'v10Capabilities': {
                    'combination': 'combination list/show/create/delete (1 main combinationFlag=1, accountID=null, status=1 + N split children combinationFlag=0, status=0, anchor-aware child account balances in one tx)',
                    'recurring': 'recurring list/show/create/edit/pause/resume/archive/unarchive/delete (PSRegularAccountingModel isInstallment=false, repeatType 0/1/2 + NSKeyedArchiver repeatDays)',
                    'installment': 'upgraded in v1.1 to full-auto guarded CRUD (create/edit/archive/unarchive/delete); see v11Capabilities.installment',
                    'template': 'template list/show/create/edit/delete (ICTempleteModel)',
                    'images': 'images list/show (read-only ICImageRecordModel & imageKeys; offline writes refused IMAGE_WRITE_UNSUPPORTED with Qiniu/Tencent COS STS ARM64 binary proof)',
                    'system': 'system tables/settings/profile (read-only audit of all 25 Realm tables, ICUserModel, ICVipMembershipModel, ICUserDefaultSyncModel, ICMutipleBookDefaultStyleModel, ICICloudDataModel, ICImportHistoryModel)',
                    'realm25TablesMatrix': 'docs/V10_COMPLETE_COVERAGE.md',
                },
                'v09Capabilities': {
                    'refund': 'refund list/show/create/delete (type=5, refundRelatedPkey multi-token group key, anchor-aware destination account balance)',
                    'discount': 'record edit --discount / --clear-discount (intra-record discountPrice >= 0 and <= amount on type=0 expenses)',
                    'fee': 'fee list/show/set/delete for plain same-currency type=3, transferType=0 transfers (type=3, transferType=1 partner, anchor-aware balance; ordinary records & cross-currency guarded)',
                    'budget': 'budget list/show/set/delete (ICBudgetModel month/year/week total & category budgets, noCountCategory, isDefault, total >= top-level category sum)',
                    'book': 'books list [--all] / books show (includes built-in default book id="default") + book create (with preset categories) / rename / archive / unarchive (ICMutipleBookModel)',
                    'batch': 'batch rollback <batch-id> + batch edit (--batch-id or --ids/--ids-file/--id; single Realm tx, requires --plan-hash on --confirm, anchor-aware rollback; v1.0.5 adds --book cross-book migration resolving --category/typeIconTitle/typeIconName in the target book with a 5000-record --ids-file cap and account-scope/protected-book guards)',
                },
                'v08Capabilities': {
                    'reimburse': 'reimburse list/show (6 claim group shapes across full history), reimburse create (type=4, cST=0), reimburse settle (full/partial/excess/--stay-pending in one tx), reimburse delete (atomic group soft delete)',
                    'reconcile': 'read-only full-ledger balance recomputation (anchor + all-type deltas + rates + ROUND_HALF_EVEN) + claim/refund/fee/tag/category/book/account/combination/installment integrity audit',
                    'dedupe': 'read-only duplicate candidate scan within configurable time window (default +/-120s) + same amount/currency/account',
                    'transfer': 'transfer edit/delete for simple same-currency type=3, transferType=0 transfers (UNSUPPORTED_TRANSFER_TYPE for fees/installments/cross-currency; guarded against saving/debt links)',
                },
                'v07Capabilities': {
                    'saving management': 'saving list/show/create/deposit/withdraw/archive/unarchive/delete (Fixed/Flexing/52w/365d; clickjs + savedPrice + optional type=3 relatedJson transfer)',
                    'account archive/delete': 'account archive/unarchive (isArchieve/isNoCount/isHiddenCount) + guarded account delete (zero balance + no active records or --keep-records for plain records + sort row cleanup)',
                    'debt management': 'debt list/show/create/borrow/lend/repay/collect (accountType=2 borrow/lend + type=3 transfer)',
                },
                'v06Capabilities': {
                    'record tags': 'record add --tag/--tags (official URL tag=, #-encoded) + record edit --tags/--add-tag/--remove-tag/--remove-tag-key/--clear-tags',
                    'record mark/address': 'record edit --no-count/--count/--no-budget/--budget + --location/--location-short/--lat/--lng/--clear-location',
                    'tag management': 'tag create/rename/set-color/archive/unarchive/move-group/reorder/delete + tag-group create/rename/archive/unarchive/reorder/delete (one tx each)',
                    'category management': 'category create/edit/batch-icon/reorder/delete(--migrate-to)/archive/unarchive (one tx each)',
                    'category icons': 'offline catalog 722 plain + 722 color + 1336 emoji (read-only) + 27 preset-only',
                    'account management': 'account create (clone-verified only), account set-logo, account move-group, account reorder, accounts logos, accounts groups',
                    'note': 'live sync verification is recorded in docs/V06_TAGS_CATEGORIES_ACCOUNTS.md and the delivery note; commands marked clone-verified have no live iCloud test',
                },
                'note': 'doctor always reads the live Realm through a disposable read-only snapshot; ICOST_REALM_PATH only redirects write commands and clone tests',
            },
        }
        response['data']['appVersionPolicy'] = {
            'validatedSeries': SUPPORTED_APP_SERIES,
            'schemaVersion': SUPPORTED_SCHEMA,
            'schemaVersions': list(SUPPORTED_SCHEMAS),
            'readOnlyOutsideSeries': 'allowed with a meta.warnings entry when the Realm schema matches',
            'writeOutsideSeries': f'refused unless {ALLOW_UNTESTED_APP_ENV}=1 and the Realm schema matches',
            'allowUntestedEnv': ALLOW_UNTESTED_APP_ENV,
            'updateCommand': 'icost update',
        }
        from icost_backups import list_report, CLEANUP_HINT, CLEANUP_COMMAND
        backup_report = list_report(directory)
        backup_info = {
            'directory': backup_report['directory'],
            'count': backup_report['count'],
            'totalBytes': backup_report['totalBytes'],
            'totalHuman': backup_report['totalHuman'],
            'cleanupRecommended': backup_report['cleanupRecommended'],
            'thresholds': backup_report['thresholds'],
            'cleanupCommand': CLEANUP_COMMAND,
        }
        response['data']['backups'] = backup_info
        if backup_info['cleanupRecommended']:
            backup_info['hint'] = CLEANUP_HINT
            response['data']['hint'] = CLEANUP_HINT
            response['data']['warnings'] = list(response['data'].get('warnings') or []) + [CLEANUP_HINT]
            response.setdefault('meta', {}).setdefault('warnings', [])
            if CLEANUP_HINT not in response['meta']['warnings']:
                response['meta']['warnings'] = list(response['meta']['warnings']) + [CLEANUP_HINT]
            response['warnings'] = [CLEANUP_HINT]
        if getattr(options, 'check_update', False):
            from icost_update import check_for_update, update_advice
            try:
                update_info = check_for_update()
                update_info['checked'] = True
                update_info['advice'] = update_advice(update_info)
            except Exception as error:
                code = error.code if isinstance(error, IcostError) else 'UPDATE_CHECK_FAILED'
                update_info = {'checked': False,
                               'error': {'code': code, 'message': str(error)},
                               'advice': f'Could not check for updates: {error}'}
            response['data']['update'] = update_info
        return {'status': 'ok', **response}
    if options.command == 'accounts':
        query = {'action': 'accounts', 'includeInactive': options.action == 'show' or options.all}
        if getattr(options, 'currency', None) is not None:
            query['currency'] = currency_code(options.currency)
        response = reader(query)
        if options.action == 'show':
            response['data'] = {'item': resolve(response['data']['items'], options.account)}
        response.setdefault('meta', {}).update(accountActiveStatus=1, balanceVerification='unverified')
        return {'status': 'ok', **response}
    if options.command == 'books':
        query = {'action': 'books'}
        if getattr(options, 'all', False) or options.action == 'show':
            query['includeArchived'] = True
        response = reader(query)
        if options.action == 'show':
            response['data'] = {'item': resolve_book_ref(response['data']['items'], options.book, active_only=False)}
        return {'status': 'ok', **response}
    start = end = currency = None
    if options.command == 'records':
        if getattr(options, 'all_books', False) and getattr(options, 'book', None) is not None:
            raise IcostError('INVALID_ARGUMENTS', 'Use either --book or --all-books, not both')
        if not getattr(options, 'all_books', False) and not getattr(options, 'book', None):
            raise IcostError('INVALID_ARGUMENTS', 'records list requires --book <name|id|default> or --all-books')
        if options.currency is not None:
            currency = currency_code(options.currency)
        if not 1 <= options.limit <= 500 or not 0 <= options.offset <= 1000000:
            raise IcostError('INVALID_PAGE', 'limit must be 1..500 and offset 0..1000000')
        start, end = date_epoch(options.from_date), date_epoch(options.to_date)
        if start is not None and end is not None and start >= end:
            raise IcostError('INVALID_DATE_RANGE', 'Expected from < to for half-open [from,to) dates')
    if options.command == 'records' and getattr(options, 'all_books', False):
        request = {'action': 'records', 'allBooks': True}
        book_scope = 'all-books'
    else:
        books = reader({'action': 'books'})
        book = resolve_book_ref(active_books(books['data']['items']), options.book)
        request = {'action': options.command, 'bookId': book['id']}
        book_scope = book['id']
    if currency is not None:
        request['currency'] = currency
    if options.command == 'records':
        request.update(limit=options.limit, offset=options.offset,
                       fromEpochMs=start * 1000 if start is not None else None,
                       toEpochMs=end * 1000 if end is not None else None)
    response = reader(request)
    if options.command == 'records':
        response.setdefault('meta', {})['dateTimezone'] = 'Asia/Shanghai'
        response['meta']['dateInterval'] = '[from,to)'
        response['meta']['bookScope'] = book_scope
    return {'status': 'ok', **response}


def main(argv=None, *, reader=None, opener=None, directory=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    json_output = '--json' in arguments
    explicit_background = '--background' in arguments
    explicit_foreground = '--foreground' in arguments
    arguments = [arg for arg in arguments if arg != '--json']
    attempted = delivered = False
    options = None

    def dispatch(url):
        nonlocal attempted, delivered
        attempted = True
        if opener is None:
            if getattr(options, 'foreground', False):
                open_url(url, background=False)
            elif explicit_background:
                open_url(url, background=True)
            else:
                open_url(url)
        else:
            opener(url)
        delivered = True

    try:
        options = parser().parse_args(arguments)
        if explicit_background and explicit_foreground:
            raise IcostError('INVALID_ARGUMENTS', 'Use either --background or --foreground, not both')
        result = execute(options, capture if reader is None else reader, dispatch,
                         state_directory() if directory is None else Path(directory))
        code = 2 if result['status'] == 'pending' else 0
    except Exception as error:
        if isinstance(error, IcostError):
            error_code = error.code
        elif isinstance(error, sqlite3.DatabaseError):
            error_code = 'STATE_CORRUPT' if getattr(error, 'sqlite_errorname', '') in ('SQLITE_CORRUPT', 'SQLITE_NOTADB') else 'STATE_UNAVAILABLE'
        elif isinstance(error, OSError):
            error_code = 'IO_ERROR'
        else:
            error_code = 'INTERNAL_ERROR'
        message = str(error)
        if error_code in ('APP_VERSION_UNSUPPORTED', 'SCHEMA_UNSUPPORTED') and ISSUES_URL not in message:
            room = max(0, 600 - len(ISSUE_FEEDBACK_GUIDANCE) - 1)
            message = f'{message[:room].rstrip()} {ISSUE_FEEDBACK_GUIDANCE}'
        else:
            message = message[:600]
        result = {'status': 'error', 'code': error_code, 'message': message}
        code = 1
        if attempted:
            result = {'status': 'pending', 'code': 'POST_DISPATCH_FAILURE',
                      'message': 'Result could not be persisted or verified after dispatch; do not resend',
                      'data': {'requestId': getattr(options, 'request_id', None),
                               'batchId': getattr(options, 'batch_id', None), 'dispatchAttempted': True,
                               'openedUrl': True if delivered else None, 'causeCode': error_code}}
            code = 2
    result['apiVersion'] = API_VERSION
    update_hint = None
    if result.get('status') != 'error':
        try:
            from icost_update import auto_update_hint
            update_hint = auto_update_hint(getattr(options, 'command', None))
        except Exception:
            update_hint = None
        if update_hint is not None:
            meta = result.get('meta')
            if not isinstance(meta, dict):
                meta = {}
                result['meta'] = meta
            meta['updateHint'] = update_hint
            if not json_output and sys.stderr is not None:
                try:
                    print(f"[icost-cli] {update_hint['message']}", file=sys.stderr)
                except UnicodeEncodeError:
                    try:
                        line = f"[icost-cli] {update_hint['message']}".replace('→', '->')
                        print(line.encode('ascii', 'replace').decode('ascii'), file=sys.stderr)
                    except Exception:
                        pass
                except Exception:
                    pass
    indent = None if json_output else 2
    output = json.dumps(result, ensure_ascii=False, indent=indent)
    encoding = getattr(sys.stdout, 'encoding', None) or 'utf-8'
    try:
        output.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        output = json.dumps(result, ensure_ascii=True, indent=indent)
    print(output)
    return code


if __name__ == '__main__':
    sys.exit(main())
