"""Strict, bounded CSV imports through the normal journaled official-URL writer."""
import csv
import datetime as dt
import hashlib
import io
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from icost_reader import IcostError
from icost_requests import canonical, prepare, request_id

COLUMNS = ('type', 'book', 'category', 'amount', 'currency', 'account', 'from_account', 'to_account',
           'date', 'time', 'note', 'no_count', 'no_budget', 'request_id')
MAX_ROWS = 50
MAX_BYTES = 1024 * 1024


def batch_id(value):
    request_id(value)
    if len(value) > 40:
        raise IcostError('INVALID_BATCH_ID', 'Batch IDs are limited to 40 characters')
    return value


def parse_csv(file, identity):
    batch_id(identity)
    with Path(file).open('rb') as stream:
        content = stream.read(MAX_BYTES + 1)
    if len(content) > MAX_BYTES:
        raise IcostError('CSV_TOO_LARGE', 'CSV is limited to 1 MiB')
    try:
        text = content.decode('utf-8-sig')
        reader = csv.DictReader(io.StringIO(text, newline=''), strict=True)
        headers = reader.fieldnames
        if (not headers or len(headers) != len(set(headers)) or set(headers) - set(COLUMNS) or
                not {'type', 'book', 'amount', 'date'} <= set(headers)):
            raise IcostError('CSV_HEADER_INVALID', 'Use unique known headers, including type,book,amount,date')
        rows = []
        identities = set()
        for index, row in enumerate(reader, 1):
            if index > MAX_ROWS:
                raise IcostError('CSV_TOO_MANY_ROWS', f'CSV is limited to {MAX_ROWS} records')
            if None in row or any(value is None for value in row.values()):
                raise IcostError('CSV_ROW_INVALID', f'Row {index} has missing or extra cells')
            for flag in ('no_count', 'no_budget'):
                if row.get(flag, '') not in ('', '0', '1'):
                    raise IcostError('CSV_ROW_INVALID', f'Row {index}: {flag} must be empty, 0 or 1')
            if not row['date']:
                raise IcostError('CSV_ROW_INVALID', f'Row {index} requires an explicit date')
            row_id = row.get('request_id') or f'import_{identity}_r{index:04d}'
            request_id(row_id)
            if row_id in identities:
                raise IcostError('CSV_DUPLICATE_REQUEST_ID', f'Row {index} repeats a request ID')
            identities.add(row_id)
            options = SimpleNamespace(
                type=row['type'], book=row['book'], category=row.get('category') or None,
                amount=row['amount'], currency=row.get('currency') or 'CNY',
                account=row.get('account') or None, from_account=row.get('from_account') or None,
                to_account=row.get('to_account') or None, date=row['date'], time=row.get('time') or '00:00',
                note=row.get('note', ''), no_count=row.get('no_count') == '1', no_budget=row.get('no_budget') == '1',
                request_id=row_id, confirm=True, embed_request_id=True,
            )
            rows.append(options)
        if not rows:
            raise IcostError('CSV_EMPTY', 'CSV must contain at least one record')
    except (UnicodeError, csv.Error) as error:
        raise IcostError('CSV_INVALID', 'Expected strict UTF-8 CSV, with quoted multiline values where needed') from error
    return rows, hashlib.sha256(content).hexdigest()


def preflight(options, reader):
    rows, file_hash = parse_csv(options.file, options.batch_id)
    response = reader({'action': 'catalog'})
    if response.get('meta', {}).get('sourceChangedAfterCapture'):
        raise IcostError('SOURCE_CHANGED', 'Source changed after catalog capture; no automatic retry')
    plans = []
    for index, row in enumerate(rows, 1):
        try:
            intent, url = prepare(row, response['data'])
        except IcostError as error:
            raise IcostError('CSV_ROW_INVALID', f'Row {index}: {error.code}: {error}') from error
        plans.append({'row': index, 'intent': intent, 'url': url})
    manifest = {'format': 'icost-csv-v1', 'fileSha256': file_hash, 'rows': [plan['intent'] for plan in plans]}
    plan_hash = hashlib.sha256(canonical(manifest).encode('utf-8')).hexdigest()
    return rows, plans, manifest, plan_hash


def run_import(options, reader, opener, directory, store_factory, submit_record):
    if options.confirm and not options.plan_hash:
        raise IcostError('IMPORT_PLAN_REQUIRED', 'Preview first, then confirm with the returned --plan-hash')
    rows, plans, manifest, plan_hash = preflight(options, reader)
    if options.plan_hash and options.plan_hash != plan_hash:
        raise IcostError('IMPORT_PLAN_CHANGED', 'CSV contents or resolved intents differ from the acknowledged plan')
    if not options.confirm:
        # Reading local batch state is optional here; confirmation always verifies it atomically.
        return {'status': 'dry-run', 'data': {'batchId': options.batch_id, 'planHash': plan_hash,
                'rowCount': len(rows), 'rows': plans, 'openedUrl': False, 'requiresPlanHash': True}}
    with store_factory(directory) as connection:
        previous = connection.execute('SELECT plan_hash,manifest FROM imports WHERE batch_id=?', (options.batch_id,)).fetchone()
        if previous and (previous['plan_hash'] != plan_hash or previous['manifest'] != canonical(manifest)):
            raise IcostError('IMPORT_BATCH_MISMATCH', 'Batch ID belongs to another manifest; preserve the journal')
        if previous is None:
            for existing in connection.execute('SELECT batch_id,manifest FROM imports'):
                if json.loads(existing['manifest']).get('fileSha256') == manifest['fileSha256']:
                    raise IcostError('IMPORT_FILE_ALREADY_REGISTERED', 'The same file already belongs to another batch; do not change batch ID to replay it')
            connection.execute('INSERT INTO imports VALUES(?,?,?,?)',
                               (options.batch_id, plan_hash, canonical(manifest), dt.datetime.now(dt.timezone.utc).isoformat()))
            connection.commit()
    results = []
    for index, (row, plan) in enumerate(zip(rows, plans), 1):
        attempted = delivered = False

        def dispatch(url):
            nonlocal attempted, delivered
            attempted = True
            opener(url)
            delivered = True

        try:
            result = submit_record(row, reader, dispatch, directory, expected_intent=plan['intent'])
        except Exception as error:
            cause = getattr(error, 'code', 'IMPORT_ROW_FAILED')
            result = {'status': 'pending' if attempted else 'error',
                      'code': 'POST_DISPATCH_FAILURE' if attempted else cause,
                      'message': str(error)[:500], 'data': {'requestId': row.request_id,
                      'openedUrl': (True if delivered else None) if attempted else False, 'causeCode': cause}}
        results.append({'row': index, 'requestId': row.request_id, **result})
        if result['status'] not in ('confirmed', 'already-recorded'):
            return {'status': 'pending', 'code': 'IMPORT_STOPPED',
                    'data': {'batchId': options.batch_id, 'planHash': plan_hash, 'rowCount': len(rows),
                             'stoppedAt': index, 'stoppedRequestId': row.request_id, 'rows': results,
                             'message': 'Stopped at the first unconfirmed row; no later rows were dispatched'}}
    opened = any(result['data']['openedUrl'] is True for result in results)
    return {'status': 'confirmed' if opened else 'already-recorded',
            'data': {'batchId': options.batch_id, 'planHash': plan_hash, 'rowCount': len(rows),
                     'rows': results, 'openedUrl': opened}}


def show_import(identity, directory, validate_store, validate_file):
    batch_id(identity)
    database = directory / 'operations.sqlite3'
    if directory.is_symlink() or database.is_symlink():
        raise IcostError('UNSAFE_STATE_PATH', 'Journal paths cannot be symbolic links')
    if not database.is_file():
        raise IcostError('IMPORT_NOT_FOUND', 'No local import exists for that batch ID')
    validate_file(database.stat())
    connection = sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)
    connection.row_factory = sqlite3.Row
    try:
        validate_store(connection)
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='imports'").fetchone():
            raise IcostError('IMPORT_NOT_FOUND', 'No local imports exist in the original journal')
        row = connection.execute('SELECT * FROM imports WHERE batch_id=?', (identity,)).fetchone()
        if row is None:
            raise IcostError('IMPORT_NOT_FOUND', 'No local import exists for that batch ID')
        manifest = json.loads(row['manifest'])
        progress = []
        for intent in manifest['rows']:
            operation = connection.execute('SELECT status,record_id,last_error FROM operations WHERE request_id=?',
                                           (intent['requestId'],)).fetchone()
            progress.append({'requestId': intent['requestId'], 'status': operation['status'] if operation else 'unattempted',
                             'recordId': operation['record_id'] if operation else None,
                             'lastError': operation['last_error'] if operation else None})
        return {'batchId': identity, 'planHash': row['plan_hash'], 'createdAt': row['created_at'],
                'manifest': manifest, 'operations': progress, 'freshReadback': False}
    finally:
        connection.close()
