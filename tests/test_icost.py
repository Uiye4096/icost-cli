"""Offline tests. All URL dispatches and Realm reads are replaced by fixtures."""

import sys as _sys
from pathlib import Path as _Path

_REPO_ROOT = _Path(__file__).resolve().parent.parent
for _entry in (str(_REPO_ROOT / 'src'), str(_Path(__file__).resolve().parent)):
    if _entry not in _sys.path:
        _sys.path.insert(0, _entry)

import os as _os
_os.environ.setdefault('ICOST_NO_UPDATE_CHECK', '1')

import copy
from contextlib import closing, redirect_stdout
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import tempfile
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import icost
import icost_reader

REAL_OPEN_URL = icost.open_url


def setUpModule():
    global opener_block
    opener_block = patch('icost.open_url', side_effect=AssertionError('Tests must never dispatch a real URL'))
    opener_block.start()


def tearDownModule():
    opener_block.stop()


def options(**changes):
    values = dict(book=icost.TEST_NAME, category='应用软件', amount='0.01', currency='CNY',
                  request_id='offline_001', note='', confirm=True)
    values.update(changes)
    return SimpleNamespace(**values)


class FixtureReader:
    def __init__(self):
        self.books = [dict(id=icost.TEST_ID, title=icost.TEST_NAME, status=0, archived=False)]
        self.categories = [dict(id='category-1', title='应用软件', bookId=icost.TEST_ID,
                                status=0, type=0, deleted=False, archived=False)]
        self.accounts = []
        self.records = []
        self.calls = []
        self.changed = False

    def context(self, remark):
        rows = [copy.deepcopy(row) for row in self.records if row['status'] in (0, 1) and
                (row['remark'] == remark or row['remark'].startswith(remark + '\n'))]
        return dict(books=copy.deepcopy(self.books), categories=copy.deepcopy(self.categories),
                    records=rows[:2], matchCount=len(rows), accounts=copy.deepcopy(self.accounts))

    def __call__(self, query):
        self.calls.append(copy.deepcopy(query))
        action = query['action']
        if action == 'context': data = self.context(query['marker'])
        elif action == 'books': data = {'items': copy.deepcopy(self.books)}
        elif action == 'categories': data = {'items': copy.deepcopy(self.categories)}
        elif action == 'accounts':
            data = {'items': [copy.deepcopy(row) for row in self.accounts
                             if (query.get('includeInactive') or (row['status'] == 1 and not row['hidden'] and not row['archived']))
                             and (query.get('currency') is None or row['currency'] == query['currency'])]}
        elif action == 'catalog': data = self.context('no-marker-match')
        elif action == 'records':
            rows = [copy.deepcopy(row) for row in self.records if row['bookId'] == query['bookId'] and row['status'] in (0, 1)]
            rows = [row for row in rows if (query.get('fromEpochMs') is None or row['timestamp'] >= query['fromEpochMs']) and
                    (query.get('toEpochMs') is None or row['timestamp'] < query['toEpochMs'])]
            rows = [row for row in rows if query.get('currency') is None or row['currency'] == query['currency']]
            rows.sort(key=lambda row: (-row['timestamp'], row['id']))
            offset, limit = query['offset'], query['limit']
            data = {'items': rows[offset:offset + limit], 'total': len(rows), 'limit': limit, 'offset': offset}
        elif action == 'doctor': data = {'realmReadable': True}
        else: raise AssertionError('Unexpected reader action')
        return {'data': data, 'meta': {'sourceChangedAfterCapture': self.changed, 'cloudFreshness': 'unknown',
                'appVersion': '4.7.0', 'schemaVersion': 25101000101,
                'recordTimestampUnit': 'unix-milliseconds', 'modifyTimestampUnit': 'unix-milliseconds'}}

    def saved_row(self, opts=None, **changes):
        opts = opts or options()
        intent, _ = icost.prepare(opts, self.context(icost.marker(opts)))
        row = dict(id='offline-record-1', bookId=intent['bookId'], categoryId=intent['categoryId'],
                   remark=intent['remark'], amount=intent['amount'], currency=intent['currency'],
                   accountId=intent['accountId'], noCount=intent['noCount'], noBudget=intent['noBudget'],
                   type={'expense': 0, 'income': 1, 'transfer': 3}[intent['action']], status=0, timestamp=0,
                   fromAccountId=intent.get('fromAccountId'), toAccountId=intent.get('toAccountId'),
                   financialContext={'transferType': 0})
        if intent.get('date'):
            hour, minute = map(int, intent.get('time', '00:00').split(':'))
            row['timestamp'] = (icost.date_epoch(intent['date']) + hour * 3600 + minute * 60) * 1000
        row.update(changes)
        return row


class WriteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name) / 'state'
        self.reader = FixtureReader()
        self.urls = []

    def tearDown(self): self.temp.cleanup()

    def submit(self, opts=None, opener=None):
        return icost.submit(opts or options(), self.reader, opener or self.urls.append, self.directory)

    def test_complete_readback_confirms_and_repeat_never_opens(self):
        def save(url):
            self.urls.append(url)
            self.reader.records.append(self.reader.saved_row())
        first = self.submit(opener=save)
        self.assertEqual(first['status'], 'confirmed')
        second = self.submit(opener=save)
        self.assertEqual(second['status'], 'already-recorded')
        self.assertFalse(second['data']['openedUrl'])
        self.assertEqual(len(self.urls), 1)
        self.assertEqual(len(self.reader.records), 1)

    def test_pending_never_replays_then_can_resolve_by_fresh_read(self):
        self.assertEqual(self.submit()['status'], 'pending')
        result = self.submit()
        self.assertEqual(result['code'], 'PREVIOUS_ATTEMPT_NOT_RETRIED')
        self.assertFalse(result['data']['openedUrl'])
        self.reader.records.append(self.reader.saved_row())
        self.assertEqual(self.submit()['status'], 'already-recorded')
        self.assertEqual(len(self.urls), 1)

    def test_same_request_different_intent_rejected(self):
        self.submit()
        for changed in [options(amount='2'), options(note='different')]:
            with self.assertRaisesRegex(icost.IcostError, 'different intent'):
                self.submit(changed)
        self.assertEqual(len(self.urls), 1)

    def test_existing_record_without_local_journal_is_verified(self):
        self.reader.records.append(self.reader.saved_row())
        result = self.submit()
        self.assertEqual(result['status'], 'already-recorded')
        self.assertEqual(self.urls, [])
        self.assertEqual(icost.show_operation('offline_001', self.directory)['status'], 'confirmed')

    def test_changed_note_rejected_even_without_local_journal(self):
        self.reader.records = [self.reader.saved_row(options(note='previous note'))]
        with self.assertRaises(icost.IcostError): self.submit()
        self.assertEqual(self.urls, [])

    def test_existing_marked_record_all_fields_checked(self):
        variants = [dict(amount='0.02'), dict(currency='USD'), dict(accountId='real-account'),
                    dict(noBudget=False), dict(noCount=False), dict(bookId='another-book'),
                    dict(categoryId='wrong-category'), dict(type=1), dict(id=None),
                    dict(fromAccountId='real-account'), dict(toAccountId='real-account')]
        for change in variants:
            with self.subTest(change=change):
                self.reader.records = [self.reader.saved_row(**change)]
                with self.assertRaises(icost.IcostError): self.submit()
        self.assertEqual(self.urls, [])

    def test_duplicate_marker_rejected_before_dispatch(self):
        self.reader.records = [self.reader.saved_row(), self.reader.saved_row(id='second')]
        with self.assertRaises(icost.IcostError): self.submit()
        self.assertEqual(self.urls, [])

    def test_opener_is_called_only_after_durable_pending_record(self):
        def check(_):
            operation = icost.show_operation('offline_001', self.directory)
            self.assertEqual(operation['status'], 'pending')
            raise subprocess.TimeoutExpired('fake-opener', 15)
        result = self.submit(opener=check)
        self.assertEqual(result['code'], 'DISPATCH_UNCERTAIN')
        self.assertIsNone(result['data']['openedUrl'])
        self.assertEqual(self.submit()['code'], 'PREVIOUS_ATTEMPT_NOT_RETRIED')

    def test_crash_after_pending_does_not_make_request_retryable(self):
        def interrupt(_): raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt): self.submit(opener=interrupt)
        self.assertEqual(icost.show_operation('offline_001', self.directory)['status'], 'pending')
        self.assertEqual(self.submit()['code'], 'PREVIOUS_ATTEMPT_NOT_RETRIED')
        self.assertEqual(self.urls, [])

    def test_lost_confirmed_record_does_not_reopen(self):
        self.reader.records = [self.reader.saved_row()]
        self.submit()
        self.reader.records = []
        self.assertEqual(self.submit()['status'], 'pending')
        self.assertEqual(self.urls, [])

    def test_changed_source_before_dispatch_rejected(self):
        self.reader.changed = True
        with self.assertRaises(icost.IcostError): self.submit()
        self.assertEqual(self.urls, [])

    def test_changed_source_after_dispatch_stays_unconfirmed(self):
        def change(_): self.reader.changed = True
        self.assertEqual(self.submit(opener=change)['code'], 'READBACK_FAILED')
        self.assertEqual(icost.show_operation('offline_001', self.directory)['status'], 'unknown')

    def test_readback_mismatch_after_dispatch_not_success(self):
        def wrong(_): self.reader.records.append(self.reader.saved_row(accountId='real-account'))
        self.assertEqual(self.submit(opener=wrong)['status'], 'pending')

    def test_concurrent_lock_rejected(self):
        with icost.operation_store(self.directory):
            with self.assertRaises(icost.IcostError) as error: self.submit()
            self.assertEqual(error.exception.code, 'OPERATION_BUSY')
        self.assertEqual(self.urls, [])

    def test_private_state_and_database_modes(self):
        self.submit()
        self.assertEqual(self.directory.stat().st_mode & 0o777, 0o700)
        for name in ['operations.lock', 'operations.sqlite3']:
            self.assertEqual((self.directory / name).stat().st_mode & 0o777, 0o600)

    def test_hardlinked_database_is_rejected_before_changing_target_permissions(self):
        self.directory.mkdir()
        source = Path(self.temp.name) / 'unrelated.realm'
        source.write_bytes(b'untouched')
        source.chmod(0o644)
        (self.directory / 'operations.sqlite3').hardlink_to(source)
        with self.assertRaises(icost.IcostError): self.submit()
        with self.assertRaises(icost.IcostError): icost.show_operation('offline_001', self.directory)
        self.assertEqual(source.stat().st_mode & 0o777, 0o644)
        self.assertEqual(source.read_bytes(), b'untouched')
        self.assertEqual(self.urls, [])

    def test_hardlinked_lock_is_rejected_before_changing_target_permissions(self):
        self.directory.mkdir()
        source = Path(self.temp.name) / 'unrelated.realm'
        source.write_bytes(b'untouched')
        source.chmod(0o644)
        (self.directory / 'operations.lock').hardlink_to(source)
        with self.assertRaises(icost.IcostError): self.submit()
        self.assertEqual(source.stat().st_mode & 0o777, 0o644)
        self.assertEqual(source.read_bytes(), b'untouched')
        self.assertEqual(self.urls, [])

    def test_empty_existing_journal_is_not_silently_reinitialized(self):
        self.directory.mkdir()
        (self.directory / 'operations.sqlite3').touch()
        with self.assertRaises(icost.IcostError) as error: self.submit()
        self.assertEqual(error.exception.code, 'STATE_FORMAT_UNSUPPORTED')
        self.assertEqual(self.urls, [])

    def test_foreign_database_preserved_without_new_operation_table(self):
        self.directory.mkdir()
        database = self.directory / 'operations.sqlite3'
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute('CREATE TABLE unrelated (value TEXT)')
            connection.execute("INSERT INTO unrelated VALUES ('keep')")
        with self.assertRaises(icost.IcostError): self.submit()
        with closing(sqlite3.connect(database)) as connection, connection:
            self.assertEqual(connection.execute('SELECT * FROM unrelated').fetchall(), [('keep',)])
            self.assertEqual(connection.execute("SELECT name FROM sqlite_master WHERE name='operations'").fetchall(), [])
        self.assertEqual(self.urls, [])

    def test_original_v0_layout_is_recognized_without_losing_pending_intent(self):
        self.submit()
        database = self.directory / 'operations.sqlite3'
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute('PRAGMA application_id=0')
            connection.execute('PRAGMA user_version=0')
            connection.execute('DROP TABLE imports')
        self.assertEqual(icost.show_operation('offline_001', self.directory)['status'], 'pending')
        self.assertEqual(self.submit()['code'], 'PREVIOUS_ATTEMPT_NOT_RETRIED')
        with closing(sqlite3.connect(database)) as connection, connection:
            self.assertEqual(connection.execute('PRAGMA application_id').fetchone()[0], icost.STORE_ID)
            self.assertEqual(connection.execute('SELECT count(*) FROM operations').fetchone()[0], 1)
        self.assertEqual(len(self.urls), 1)

    def test_cross_process_lock_is_enforced(self):
        program = ('import icost,sys; from pathlib import Path\n'
                   'try:\n with icost.operation_store(Path(sys.argv[1])): print("UNEXPECTED")\n'
                   'except icost.IcostError as error: print(error.code)\n')
        with icost.operation_store(self.directory):
            child = subprocess.run([sys.executable, '-c', program, str(self.directory)],
                                   cwd=Path(icost.__file__).parent, capture_output=True, text=True, timeout=5)
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertEqual(child.stdout.strip(), 'OPERATION_BUSY')

    def test_symlink_state_rejected(self):
        real = Path(self.temp.name) / 'real'
        real.mkdir()
        self.directory.symlink_to(real, target_is_directory=True)
        with self.assertRaises(icost.IcostError): self.submit()


class ValidationTests(unittest.TestCase):
    def setUp(self): self.reader = FixtureReader()

    def test_url_uses_documented_keys_and_percent_encoded_values(self):
        opts = options(note='A+B / #&?\n中文')
        intent, url = icost.prepare(opts, self.reader.context(icost.marker(opts)))
        from urllib.parse import unquote, urlsplit
        native = {unquote(k): unquote(v) for k, v in
                  (pair.split('=', 1) for pair in urlsplit(url).query.split('&'))}
        self.assertEqual(native['book'], icost.TEST_NAME)
        self.assertEqual(native['remark'], intent['remark'])
        self.assertEqual(native['amount'], '0.01')
        self.assertEqual(native['account'], '')
        self.assertEqual(native['noBudget'], '1')
        self.assertEqual(native['noCount'], '1')
        self.assertNotIn('bookId=', url)
        self.assertIn('%20', url)
        self.assertIn('%2B', url)

    def test_decimal_canonicalization_is_exact(self):
        for raw, expected in [('0.01', '0.01'), ('001.20', '1.20'), ('.1', '0.10'), ('2', '2.00'),
                              ('123456789012345678901234567890.01', '123456789012345678901234567890.01')]:
            self.assertEqual(icost.amount_text(raw), expected)
        for raw in ['0', '-1', 'NaN', 'Infinity', '1.001', '1e2', '', '1,23', '9' * 61]:
            with self.subTest(raw=raw), self.assertRaises(icost.IcostError): icost.amount_text(raw)

    def test_names_ambiguous_and_stable_ids_supported(self):
        rows = [dict(id='a', title='same'), dict(id='b', title='same')]
        with self.assertRaises(icost.IcostError): icost.resolve(rows, 'same')
        self.assertEqual(icost.resolve(rows, 'b')['id'], 'b')

    def test_write_scope_requires_both_name_and_id(self):
        for opts in [options(book='日常'), options(currency='USD')]:
            with self.assertRaises(icost.IcostError): icost.prepare(opts, self.reader.context(icost.marker(opts)))
        self.reader.books[0]['title'] = 'renamed'
        with self.assertRaises(icost.IcostError): icost.prepare(options(book=icost.TEST_ID), self.reader.context('x'))

    def test_category_must_be_unique_active_expense_in_test_book(self):
        for change in [dict(deleted=True), dict(archived=True), dict(status=2), dict(type=1), dict(bookId='other')]:
            reader = FixtureReader()
            reader.categories[0].update(change)
            with self.subTest(change=change), self.assertRaises(icost.IcostError):
                icost.prepare(options(), reader.context('x'))
        self.reader.categories *= 2
        with self.assertRaises(icost.IcostError): icost.prepare(options(), self.reader.context('x'))

    def test_name_collisions_are_rejected_even_when_using_stable_ids(self):
        self.reader.books.append(dict(id='other', title=icost.TEST_NAME, status=0, archived=False))
        with self.assertRaises(icost.IcostError):
            icost.prepare(options(book=icost.TEST_ID), self.reader.context('x'))
        self.reader.books[-1]['archived'] = True
        with self.assertRaises(icost.IcostError):
            icost.prepare(options(book=icost.TEST_ID), self.reader.context('x'))
        self.reader = FixtureReader()
        self.reader.categories.append({**self.reader.categories[0], 'id': 'other-category'})
        with self.assertRaises(icost.IcostError):
            icost.prepare(options(category='category-1'), self.reader.context('x'))
        self.reader.categories[-1]['deleted'] = True
        with self.assertRaises(icost.IcostError):
            icost.prepare(options(category='category-1'), self.reader.context('x'))

    def test_invalid_request_ids_and_notes(self):
        for value in ['x&book=real', '', '../x', 'x' * 65, '中文']:
            with self.assertRaises(icost.IcostError): icost.validate_write_options(options(request_id=value))
        for value in ['x' * 2001, 'a\0b']:
            with self.assertRaises(icost.IcostError): icost.validate_write_options(options(note=value))

    def test_date_boundaries_use_local_midnight_and_half_open_range(self):
        self.assertEqual(icost.date_epoch('2026-11-03'), 1793635200)
        self.assertEqual(icost.date_epoch('2026-11-04') - icost.date_epoch('2026-11-03'), 86400)
        for value in ['20261103', '2026-02-30', 'not-a-date']:
            with self.assertRaises(icost.IcostError): icost.date_epoch(value)


class CliTests(unittest.TestCase):
    def test_background_delivery_requests_hidden_launch_without_front_activation(self):
        for background, expected in [(False, []), (True, ['-g', '-j'])]:
            with self.subTest(background=background), patch('icost.subprocess.run') as run:
                REAL_OPEN_URL('icost://expense?amount=0.01', background=background)
                self.assertEqual(run.call_args.args[0], ['/usr/bin/open', *expected, '-b',
                    'com.gostraight.smallAccountBook', 'icost://expense?amount=0.01'])
        with patch.dict(os.environ, {}, clear=False), patch('icost.subprocess.run') as run:
            os.environ.pop('ICOST_FOREGROUND', None)
            REAL_OPEN_URL('icost://asset_main')
            self.assertEqual(run.call_args.args[0][:3], ['/usr/bin/open', '-g', '-j'])
        with patch.dict(os.environ, {'ICOST_FOREGROUND': '1'}), patch('icost.subprocess.run') as run:
            REAL_OPEN_URL('icost://asset_main')
            self.assertEqual(run.call_args.args[0], ['/usr/bin/open', '-b',
                'com.gostraight.smallAccountBook', 'icost://asset_main'])
        for extra in ([], ['--background']):
            parsed_add = icost.parser().parse_args(['record', 'add', '--book', 'offline',
                '--amount', '0.01', '--request-id', 'offline-background', *extra])
            self.assertTrue(parsed_add.background)
            self.assertFalse(parsed_add.foreground)
            parsed_imp = icost.parser().parse_args(['records', 'import', '--file', 'offline.csv',
                '--batch-id', 'offline', *extra])
            self.assertTrue(parsed_imp.background)
            self.assertFalse(parsed_imp.foreground)
        self.assertTrue(icost.parser().parse_args(['record', 'add', '--book', 'offline',
            '--amount', '0.01', '--request-id', 'offline-fg', '--foreground']).foreground)
        self.assertTrue(icost.parser().parse_args(['records', 'import', '--file', 'offline.csv',
            '--batch-id', 'offline', '--foreground']).foreground)

    def test_default_cli_confirmation_uses_hidden_opener(self):
        for index, extra in enumerate(([], ['--background'])):
            with self.subTest(extra=extra), patch.dict(os.environ, {}, clear=False), \
                    patch('icost.open_url', REAL_OPEN_URL), \
                    patch('icost.subprocess.run') as run, redirect_stdout(io.StringIO()):
                os.environ.pop('ICOST_FOREGROUND', None)
                code = icost.main(self.write_args() + ['--confirm', '--json', *extra],
                                  reader=self.reader, directory=self.directory / str(index))
            self.assertEqual(code, 2)  # Mock does not create a record; pending is expected.
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0][:5],
                             ['/usr/bin/open', '-g', '-j', '-b', 'com.gostraight.smallAccountBook'])

    def test_foreground_flag_and_env_override_hidden_opener(self):
        with patch('icost.open_url', REAL_OPEN_URL), \
                patch('icost.subprocess.run') as run, redirect_stdout(io.StringIO()):
            code = icost.main(self.write_args() + ['--confirm', '--foreground', '--json'],
                              reader=self.reader, directory=self.directory / 'fg')
        self.assertEqual(code, 2)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][:3], ['/usr/bin/open', '-b', 'com.gostraight.smallAccountBook'])

        with patch.dict(os.environ, {'ICOST_FOREGROUND': '1'}), \
                patch('icost.open_url', REAL_OPEN_URL), \
                patch('icost.subprocess.run') as run, redirect_stdout(io.StringIO()):
            code = icost.main(self.write_args() + ['--confirm', '--json'],
                              reader=self.reader, directory=self.directory / 'env-fg')
        self.assertEqual(code, 2)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][:3], ['/usr/bin/open', '-b', 'com.gostraight.smallAccountBook'])

        with patch.dict(os.environ, {'ICOST_FOREGROUND': '1'}), \
                patch('icost.open_url', REAL_OPEN_URL), \
                patch('icost.subprocess.run') as run, redirect_stdout(io.StringIO()):
            code = icost.main(self.write_args() + ['--confirm', '--background', '--json'],
                              reader=self.reader, directory=self.directory / 'explicit-bg')
        self.assertEqual(code, 2)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][:5],
                         ['/usr/bin/open', '-g', '-j', '-b', 'com.gostraight.smallAccountBook'])

        with redirect_stdout(io.StringIO()) as output:
            code = icost.main(self.write_args() + ['--background', '--foreground', '--json'],
                              reader=self.reader, directory=self.directory / 'conflict')
        self.assertEqual((code, json.loads(output.getvalue())['code']), (1, 'INVALID_ARGUMENTS'))

    def setUp(self):
        self.reader = FixtureReader()
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name) / 'state'
        self.urls = []

    def tearDown(self): self.temp.cleanup()

    def run_cli(self, args):
        with redirect_stdout(io.StringIO()) as output:
            code = icost.main(args, reader=self.reader, opener=self.urls.append, directory=self.directory)
        return code, json.loads(output.getvalue())

    def write_args(self):
        return ['record', 'add', '--book', icost.TEST_NAME, '--category', '应用软件', '--amount', '0.01',
                '--request-id', 'offline_001']

    def test_default_write_mode_is_dry_run_and_does_not_create_state(self):
        code, output = self.run_cli(self.write_args() + ['--json'])
        self.assertEqual((code, output['status']), (0, 'dry-run'))
        self.assertFalse(output['data']['openedUrl'])
        self.assertFalse(self.directory.exists())
        self.assertEqual(self.urls, [])

    def test_json_flag_before_or_after_command(self):
        for args in [['--json', 'books', 'list'], ['books', 'list', '--json']]:
            self.assertEqual(self.run_cli(args)[1]['status'], 'ok')

    def test_api_version_on_success_preview_and_error(self):
        for args in [['doctor'], self.write_args(), ['missing']]:
            self.assertEqual(self.run_cli(args)[1]['apiVersion'], 2)

    def test_post_dispatch_storage_failure_stays_pending_and_never_replays(self):
        original = icost.store_state
        count = 0
        def fail_after_dispatch(*args, **kwargs):
            nonlocal count
            count += 1
            if count > 1: raise sqlite3.OperationalError('synthetic disk full')
            return original(*args, **kwargs)
        with patch('icost.store_state', side_effect=fail_after_dispatch):
            code, result = self.run_cli(self.write_args() + ['--confirm'])
        self.assertEqual((code, result['code']), (2, 'POST_DISPATCH_FAILURE'))
        self.assertTrue(result['data']['openedUrl'])
        self.assertEqual(icost.show_operation('offline_001', self.directory)['status'], 'pending')
        self.run_cli(self.write_args() + ['--confirm'])
        self.assertEqual(len(self.urls), 1)

    def test_storage_failure_before_dispatch_never_opens(self):
        with patch('icost.store_state', side_effect=sqlite3.OperationalError('synthetic commit failure')):
            code, result = self.run_cli(self.write_args() + ['--confirm'])
        self.assertEqual((code, result['code']), (1, 'STATE_UNAVAILABLE'))
        self.assertEqual(self.urls, [])

    def test_corrupt_journal_fails_closed_with_clear_code(self):
        self.directory.mkdir()
        database = self.directory / 'operations.sqlite3'
        database.write_bytes(b'not a sqlite journal')
        code, result = self.run_cli(self.write_args() + ['--confirm'])
        self.assertEqual((code, result['code']), (1, 'STATE_CORRUPT'))
        self.assertEqual(database.read_bytes(), b'not a sqlite journal')
        self.assertEqual(self.urls, [])

    def test_parser_errors_are_structured_json(self):
        for args in [[], ['missing'], self.write_args() + ['--confirm', '--dry-run']]:
            code, output = self.run_cli(args + ['--json'])
            self.assertEqual((code, output['code']), (1, 'INVALID_ARGUMENTS'))
        self.assertEqual(self.urls, [])

    def test_invalid_page_and_date_fail_before_reader(self):
        base = ['records', 'list', '--book', icost.TEST_NAME]
        for extra in [['--limit', '0'], ['--limit', '501'], ['--offset', '-1'],
                      ['--from', '2026-11-03', '--to', '2026-11-03']]:
            code, result = self.run_cli(base + extra)
            self.assertEqual(code, 1)
            self.assertEqual(result['status'], 'error')
        self.assertEqual(self.reader.calls, [])

    def test_record_query_passes_bounded_dates_to_reader(self):
        code, output = self.run_cli(['records', 'list', '--book', icost.TEST_NAME,
                                    '--from', '2026-11-03', '--to', '2026-11-04', '--limit', '1'])
        self.assertEqual(code, 0)
        query = self.reader.calls[-1]
        self.assertEqual(query['bookId'], icost.TEST_ID)
        self.assertEqual(query['limit'], 1)
        self.assertEqual(query['fromEpochMs'], icost.date_epoch('2026-11-03') * 1000)
        self.assertEqual(output['meta']['dateInterval'], '[from,to)')

    def test_unconfirmed_result_has_nonzero_exit_and_operation_show(self):
        code, result = self.run_cli(self.write_args() + ['--confirm'])
        self.assertEqual((code, result['status']), (2, 'pending'))
        code, result = self.run_cli(['operations', 'show', 'offline_001'])
        self.assertEqual(code, 0)
        self.assertEqual(result['data']['status'], 'pending')
        self.assertEqual(result['data']['requestId'], 'offline_001')
        self.assertIsNone(result['data']['recordId'])
        self.assertNotIn('request_id', result['data'])
        self.assertEqual(len(self.urls), 1)

    def test_pending_preview_never_suggests_another_dispatch(self):
        self.run_cli(self.write_args() + ['--confirm'])
        code, output = self.run_cli(self.write_args())
        self.assertEqual((code, output['status']), (0, 'dry-run'))
        self.assertFalse(output['data']['wouldDispatch'])
        self.assertEqual(output['data']['operationStatus'], 'pending')
        code, output = self.run_cli(self.write_args() + ['--note', 'changed'])
        self.assertEqual((code, output['code']), (1, 'REQUEST_ID_INTENT_MISMATCH'))
        self.assertEqual(len(self.urls), 1)

    def test_unknown_operation_does_not_initialize_state(self):
        code, result = self.run_cli(['operations', 'show', 'none'])
        self.assertEqual((code, result['code']), (1, 'OPERATION_NOT_FOUND'))

    def test_builtin_default_book_and_all_books_queries_and_url_add(self):
        self.reader.books.insert(0, {
            'id': 'default', 'name': 'default', 'title': '主默认账本',
            'status': 0, 'archived': False, 'isDefault': True, 'isBuiltinDefault': True,
        })
        self.reader.categories.extend([
            dict(id='0food', title='餐饮', bookId='', status=1, type=0, deleted=False, archived=False),
            dict(id='def-inc', title='工资', bookId=None, status=0, type=1, deleted=False, archived=False),
        ])
        for alias in ('default', '默认账本', '主默认账本'):
            code, shown = self.run_cli(['books', 'show', alias])
            self.assertEqual((code, shown['data']['item']['id']), (0, 'default'))
        code, cats = self.run_cli(['categories', 'list', '--book', 'default'])
        self.assertEqual(code, 0)
        self.assertEqual(self.reader.calls[-1]['bookId'], 'default')

        code, recs = self.run_cli(['records', 'list', '--book', '默认账本', '--limit', '10'])
        self.assertEqual(code, 0)
        self.assertEqual(self.reader.calls[-1]['bookId'], 'default')
        self.assertEqual(recs['meta']['bookScope'], 'default')

        code, all_recs = self.run_cli(['records', 'list', '--all-books', '--limit', '10'])
        self.assertEqual(code, 0)
        self.assertTrue(self.reader.calls[-1].get('allBooks'))
        self.assertNotIn('bookId', self.reader.calls[-1])
        self.assertEqual(all_recs['meta']['bookScope'], 'all-books')

        for bad in (['records', 'list'], ['records', 'list', '--book', 'default', '--all-books']):
            code, err = self.run_cli(bad)
            self.assertEqual((code, err['code']), (1, 'INVALID_ARGUMENTS'))

        # record add --book default: URL omits book= and readback matches null or "" mutipleBookPkey
        def confirm_default(note_tag, stored_book_id):
            req_id = f'def_add_{note_tag}'
            args = ['record', 'add', '--book', 'default', '--category', '餐饮',
                    '--amount', '12.50', '--request-id', req_id, '--confirm']
            def opener(url):
                from urllib.parse import parse_qs, urlparse
                self.urls.append(url)
                qs = parse_qs(urlparse(url).query)
                self.assertNotIn('book', qs)
                self.assertEqual(qs['category'], ['餐饮'])
                self.reader.records.append({
                    'id': f'REC-{note_tag}', 'bookId': stored_book_id, 'categoryId': '0food',
                    'amount': '12.50', 'currency': 'CNY', 'type': 0, 'status': 1,
                    'remark': f'icost-cli:{req_id}', 'accountId': None,
                    'fromAccountId': None, 'toAccountId': None,
                    'noCount': False, 'noBudget': False, 'timestamp': 1793635200000,
                })
            state_dir = Path(self.temp.name) / f'state-{note_tag}'
            with redirect_stdout(io.StringIO()) as out:
                c = icost.main(args + ['--json'], reader=self.reader, opener=opener, directory=state_dir)
            res = json.loads(out.getvalue())
            self.assertEqual((c, res['status']), (0, 'confirmed'), res)

        confirm_default('null', None)
        confirm_default('empty', '')

        # CSV import with book=default / 默认账本 omits book= in URL
        csv_path = Path(self.temp.name) / 'default_book.csv'
        csv_path.write_text(
            'type,book,category,amount,currency,date,note\n'
            'expense,default,餐饮,9.90,CNY,2026-12-27,默认账本测试\n'
            'income,默认账本,工资,100.00,CNY,2026-12-27,薪资\n',
            encoding='utf-8',
        )
        # Provide catalog action on reader
        orig_reader = self.reader
        def cat_reader(q):
            if q['action'] == 'catalog':
                return {'data': {'books': copy.deepcopy(orig_reader.books),
                                 'categories': copy.deepcopy(orig_reader.categories),
                                 'accounts': copy.deepcopy(orig_reader.accounts)},
                        'meta': {'sourceChangedAfterCapture': False}}
            return orig_reader(q)
        with redirect_stdout(io.StringIO()) as out:
            c = icost.main(['records', 'import', '--file', str(csv_path), '--batch-id', 'defcsv', '--dry-run', '--json'],
                           reader=cat_reader, opener=self.urls.append, directory=self.directory)
        imp = json.loads(out.getvalue())
        self.assertEqual((c, imp['status']), (0, 'dry-run'), imp)
        for r in imp['data']['rows']:
            self.assertEqual(r['intent']['bookId'], 'default')
            self.assertNotIn('book=', r['url'])
        self.assertFalse(self.directory.exists())


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / 'live.realm'
        self.source.write_bytes(b'offline source bytes')
        self.info = self.root / 'Info.plist'
        self.info.write_bytes(plistlib.dumps({'CFBundleShortVersionString': '4.7.0'}))

    def tearDown(self): self.temp.cleanup()

    def capture(self, **kwargs):
        return icost_reader.capture({'action': 'doctor'}, source=self.source, info_path=self.info, **kwargs)

    def set_version(self, version):
        self.info.write_bytes(plistlib.dumps({'CFBundleShortVersionString': version}))

    def reader_result(self, schema=25101000101):
        return subprocess.CompletedProcess([], 0, json.dumps({'schemaVersion': schema, 'data': {'realmReadable': True}}), '')

    def test_version_mismatch_refused_before_opening_snapshot(self):
        self.set_version('future')
        with patch('icost_reader.subprocess.run') as run, self.assertRaises(icost.IcostError) as error:
            self.capture()
        self.assertEqual(error.exception.code, 'APP_VERSION_UNSUPPORTED')
        run.assert_not_called()

    def test_supported_patch_series_passes_read_and_write_without_warning(self):
        for version, series, schema in (('4.7.0', '4.7.x', 25101000101), ('4.7.2', '4.7.x', 25101000101),
                                        ('4.7.10', '4.7.x', 25101000101), ('4.8.0', '4.8.x', 26081900101),
                                        ('4.8.3', '4.8.x', 26081900101)):
            with self.subTest(version=version):
                self.set_version(version)
                for for_write in (False, True):
                    with patch('icost_reader.subprocess.run', return_value=self.reader_result(schema)):
                        response = self.capture(for_write=for_write)
                    self.assertEqual(response['meta']['appVersion'], version)
                    self.assertEqual(response['meta']['appVersionSeries'], series)
                    self.assertEqual(response['meta']['schemaVersion'], schema)
                    self.assertTrue(response['meta']['appVersionTested'])
                    self.assertNotIn('warnings', response['meta'])

    def test_both_supported_schemas_pass_for_both_series(self):
        for version, schema in (('4.7.0', 25101000101), ('4.7.2', 26081900101),
                                ('4.8.0', 25101000101), ('4.8.0', 26081900101)):
            with self.subTest(version=version, schema=schema):
                self.set_version(version)
                with patch('icost_reader.subprocess.run', return_value=self.reader_result(schema)):
                    response = self.capture(for_write=True)
                self.assertEqual(response['meta']['schemaVersion'], schema)
                self.assertNotIn('warnings', response['meta'])

    def test_newer_series_with_matching_schema_allows_read_only_with_warning(self):
        self.set_version('4.9.0')
        with patch('icost_reader.subprocess.run', return_value=self.reader_result(26081900101)):
            response = self.capture()
        self.assertEqual(response['meta']['appVersion'], '4.9.0')
        self.assertEqual(response['meta']['appVersionSeries'], '4.9.x')
        self.assertEqual(response['meta']['schemaVersion'], 26081900101)
        self.assertFalse(response['meta']['appVersionTested'])
        warnings = response['meta']['warnings']
        self.assertEqual(len(warnings), 1)
        self.assertIn('4.9.0', warnings[0])
        self.assertIn('4.7.x, 4.8.x', warnings[0])
        self.assertIn('read-only', warnings[0])
        self.assertIn('icost update', warnings[0])
        self.assertIn('brew upgrade Uiye4096/tap/icost-cli', warnings[0])
        self.assertIn('https://github.com/Uiye4096/icost-cli/issues', warnings[0])
        self.assertIn('icost doctor --json', warnings[0])

    def test_newer_series_with_matching_schema_blocks_writes_until_opt_in(self):
        self.set_version('4.9.0')
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('ICOST_ALLOW_UNTESTED_APP_VERSION', None)
            with patch('icost_reader.subprocess.run') as run, self.assertRaises(icost.IcostError) as error:
                self.capture(for_write=True)
            self.assertEqual(error.exception.code, 'APP_VERSION_UNSUPPORTED')
            self.assertIn('ICOST_ALLOW_UNTESTED_APP_VERSION=1', str(error.exception))
            self.assertIn('icost update', str(error.exception))
            self.assertIn('brew upgrade Uiye4096/tap/icost-cli', str(error.exception))
            self.assertIn('https://github.com/Uiye4096/icost-cli/issues', str(error.exception))
            self.assertIn('icost doctor --json', str(error.exception))
            run.assert_not_called()
        with patch.dict(os.environ, {'ICOST_ALLOW_UNTESTED_APP_VERSION': '1'}), \
             patch('icost_reader.subprocess.run', return_value=self.reader_result(26081900101)):
            response = self.capture(for_write=True)
        self.assertEqual(response['meta']['appVersion'], '4.9.0')
        self.assertFalse(response['meta']['appVersionTested'])
        self.assertIn('ICOST_ALLOW_UNTESTED_APP_VERSION=1', response['meta']['warnings'][0])

    def test_capture_for_write_and_realm_wrapper_forward_write_policy(self):
        self.set_version('4.9.0')
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('ICOST_ALLOW_UNTESTED_APP_VERSION', None)
            with self.assertRaises(icost.IcostError) as error:
                icost_reader.capture_for_write({'action': 'writeContext'}, source=self.source, info_path=self.info)
            self.assertEqual(error.exception.code, 'APP_VERSION_UNSUPPORTED')
        import icost_realm
        calls = []

        def fake_raw(request, *, source, info_path=icost_reader.APP_INFO, for_write=False):
            calls.append((request, source, for_write))
            return {'data': {'ok': True}, 'meta': {'sourceSha256AtCapture': 'abc'},
                    'schemaVersion': 25101000101}

        with patch.object(icost_realm, '_raw_capture', fake_raw):
            response = icost_realm.capture({'action': 'writeContext'}, fake_raw, self.source)
        self.assertEqual(calls, [({'action': 'writeContext'}, self.source, True)])
        self.assertTrue(response['meta']['sourceSha256AtCapture'])

    def test_wrong_schema_is_rejected_for_every_version_and_opt_in(self):
        cases = [('4.7.0', False, None), ('4.7.2', True, None), ('4.8.0', False, None),
                 ('4.8.0', False, '1'), ('4.8.0', True, '1'), ('4.9.0', False, None),
                 ('4.9.0', True, '1'), ('4.6.0', True, '1')]
        for version, for_write, opt_in in cases:
            with self.subTest(version=version, for_write=for_write, opt_in=opt_in):
                self.set_version(version)
                env = {} if opt_in is None else {'ICOST_ALLOW_UNTESTED_APP_VERSION': opt_in}
                with patch.dict(os.environ, env, clear=False):
                    if opt_in is None:
                        os.environ.pop('ICOST_ALLOW_UNTESTED_APP_VERSION', None)
                    with patch('icost_reader.subprocess.run', return_value=self.reader_result(99)), \
                         self.assertRaises(icost.IcostError) as error:
                        self.capture(for_write=for_write)
                self.assertEqual(error.exception.code, 'SCHEMA_UNSUPPORTED')
                self.assertIn('icost update', str(error.exception))
        self.set_version('future')
        with patch('icost_reader.subprocess.run', return_value=self.reader_result(99)), \
             self.assertRaises(icost.IcostError) as error:
            self.capture()
        self.assertEqual(error.exception.code, 'APP_VERSION_UNSUPPORTED')

    def test_record_confirm_selects_write_capture(self):
        opts = icost.parser().parse_args(['record', 'add', '--book', 'b', '--category', 'c',
                                          '--amount', '1.00', '--request-id', 'r1', '--confirm'])
        seen = []

        def fake_read(request):
            return {'data': {}}

        def fake_write(request):
            seen.append(request)
            raise icost.IcostError('APP_VERSION_UNSUPPORTED', 'write capture selected')

        with patch.object(icost, 'capture', fake_read), patch.object(icost, 'capture_for_write', fake_write):
            with self.assertRaises(icost.IcostError) as error:
                icost.execute(opts, icost.capture, lambda url: None, self.root / 'state')
        self.assertEqual(error.exception.code, 'APP_VERSION_UNSUPPORTED')
        self.assertEqual(len(seen), 1)

    def test_schema_error_and_top_level_fallback_include_issue_feedback_link(self):
        self.set_version('4.7.0')
        with patch('icost_reader.subprocess.run', return_value=self.reader_result(99)), \
             self.assertRaises(icost.IcostError) as error:
            self.capture()
        self.assertEqual(error.exception.code, 'SCHEMA_UNSUPPORTED')
        self.assertIn('icost update', str(error.exception))
        self.assertIn('brew upgrade Uiye4096/tap/icost-cli', str(error.exception))
        self.assertIn('https://github.com/Uiye4096/icost-cli/issues', str(error.exception))
        self.assertIn('icost doctor --json', str(error.exception))

        def failing_reader(request):
            raise icost.IcostError('SCHEMA_UNSUPPORTED', 'opened schema is not one of 25101000101, 26081900101')

        with patch('icost.capture', failing_reader), redirect_stdout(io.StringIO()) as out:
            code = icost.main(['doctor', '--json'], opener=lambda url: None, directory=self.root / 'state')
        payload = json.loads(out.getvalue())
        self.assertEqual((code, payload['code']), (1, 'SCHEMA_UNSUPPORTED'))
        self.assertEqual(payload['message'].count('https://github.com/Uiye4096/icost-cli/issues'), 1)
        self.assertIn('icost update', payload['message'])
        self.assertIn('icost doctor --json', payload['message'])

    def test_doctor_surfaces_version_warning_and_policy(self):
        warning = 'iCost 4.9.0 is outside the validated 4.7.x, 4.8.x series; read-only access allowed'

        def fake_reader(request):
            self.assertEqual(request, {'action': 'doctor'})
            return {'data': {'realmReadable': True},
                    'meta': {'appVersion': '4.9.0', 'appVersionTested': False,
                             'schemaVersion': 26081900101, 'warnings': [warning]},
                    'schemaVersion': 26081900101}

        with patch('icost.capture', fake_reader), redirect_stdout(io.StringIO()) as out:
            code = icost.main(['doctor', '--json'], opener=lambda url: None, directory=self.root / 'state')
        payload = json.loads(out.getvalue())
        self.assertEqual((code, payload['status']), (0, 'ok'))
        self.assertEqual(payload['meta']['warnings'], [warning])
        policy = payload['data']['appVersionPolicy']
        self.assertEqual(policy['validatedSeries'], '4.7.x, 4.8.x')
        self.assertEqual(policy['schemaVersion'], 26081900101)
        self.assertEqual(policy['schemaVersions'], [25101000101, 26081900101])
        self.assertEqual(policy['updateCommand'], 'icost update')
        direct = payload['data']['writePolicy']['directRealmWrites']
        self.assertEqual((direct['fileFormat'], direct['schemaVersion']), (23, 26081900101))
        self.assertEqual(direct['schemaVersions'], [25101000101, 26081900101])
        self.assertNotIn('update', payload['data'])

    def test_doctor_without_check_update_stays_offline(self):
        def fake_reader(request):
            return {'data': {'realmReadable': True},
                    'meta': {'appVersion': '4.8.0', 'appVersionTested': True,
                             'schemaVersion': 26081900101},
                    'schemaVersion': 26081900101}

        with patch('icost.capture', fake_reader), \
             patch('icost_update.check_for_update', side_effect=AssertionError('doctor must stay offline')) as check, \
             redirect_stdout(io.StringIO()) as out:
            code = icost.main(['doctor', '--json'], opener=lambda url: None, directory=self.root / 'state')
        payload = json.loads(out.getvalue())
        self.assertEqual((code, payload['status']), (0, 'ok'))
        check.assert_not_called()
        self.assertNotIn('update', payload['data'])

    def test_doctor_check_update_appends_update_advice(self):
        info = {'currentVersion': '1.0.8', 'latestVersion': '1.1.0', 'latestTag': 'v1.1.0',
                'updateAvailable': True, 'installMethod': 'homebrew', 'installPath': '/opt/homebrew/Cellar/icost-cli/1.0.8/libexec',
                'releaseUrl': 'https://github.com/Uiye4096/icost-cli/releases/tag/v1.1.0',
                'publishedAt': None, 'releaseSource': 'api',
                'recommendedCommand': 'brew update && brew upgrade Uiye4096/tap/icost-cli',
                'checkedAt': '2026-12-27T00:00:00+00:00'}

        def fake_reader(request):
            return {'data': {'realmReadable': True},
                    'meta': {'appVersion': '4.8.0', 'appVersionTested': True,
                             'schemaVersion': 26081900101},
                    'schemaVersion': 26081900101}

        with patch('icost.capture', fake_reader), \
             patch('icost_update.check_for_update', return_value=dict(info)) as check, \
             redirect_stdout(io.StringIO()) as out:
            code = icost.main(['doctor', '--check-update', '--json'], opener=lambda url: None,
                              directory=self.root / 'state')
        payload = json.loads(out.getvalue())
        self.assertEqual((code, payload['status']), (0, 'ok'))
        check.assert_called_once_with()
        update = payload['data']['update']
        self.assertTrue(update['checked'])
        self.assertTrue(update['updateAvailable'])
        self.assertEqual(update['latestVersion'], '1.1.0')
        self.assertEqual(update['recommendedCommand'], 'brew update && brew upgrade Uiye4096/tap/icost-cli')
        self.assertIn('1.0.8 -> 1.1.0', update['advice'])
        self.assertIn('brew update && brew upgrade Uiye4096/tap/icost-cli', update['advice'])

    def test_doctor_check_update_network_failure_keeps_doctor_ok(self):
        def fake_reader(request):
            return {'data': {'realmReadable': True},
                    'meta': {'appVersion': '4.8.0', 'appVersionTested': True,
                             'schemaVersion': 26081900101},
                    'schemaVersion': 26081900101}

        failure = icost.IcostError('UPDATE_CHECK_FAILED', 'GitHub Releases API returned HTTP 403')
        with patch('icost.capture', fake_reader), \
             patch('icost_update.check_for_update', side_effect=failure), \
             redirect_stdout(io.StringIO()) as out:
            code = icost.main(['doctor', '--check-update', '--json'], opener=lambda url: None,
                              directory=self.root / 'state')
        payload = json.loads(out.getvalue())
        self.assertEqual((code, payload['status']), (0, 'ok'))
        update = payload['data']['update']
        self.assertFalse(update['checked'])
        self.assertEqual(update['error']['code'], 'UPDATE_CHECK_FAILED')
        self.assertIn('Could not check for updates', update['advice'])

    def test_source_and_copy_must_match(self):
        with patch('icost_reader.digest', side_effect=['a', 'b']), self.assertRaises(icost.IcostError): self.capture()

    def test_reader_never_receives_live_file_and_snapshot_is_cleaned(self):
        copies = []
        def read(command, **kwargs):
            path = Path(command[-1])
            copies.append(path)
            self.assertNotEqual(path, self.source)
            self.assertEqual(path.read_bytes(), self.source.read_bytes())
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            return subprocess.CompletedProcess(command, 0, json.dumps({'schemaVersion': 25101000101, 'data': {}}), '')
        with patch('icost_reader.subprocess.run', side_effect=read): result = self.capture()
        self.assertFalse(copies[0].exists())
        self.assertEqual(result['meta']['cloudFreshness'], 'unknown')
        self.assertFalse(result['meta']['sourceChangedAfterCapture'])
        self.assertEqual(self.source.read_bytes(), b'offline source bytes')

    def test_schema_mismatch_and_dependency_errors_are_clear(self):
        bad_schema = subprocess.CompletedProcess([], 0, json.dumps({'schemaVersion': 99, 'data': {}}), '')
        missing = subprocess.CompletedProcess([], 1, '', json.dumps({'code': 'DEPENDENCY_MISSING', 'message': 'Install dependencies'}))
        for result in [bad_schema, missing]:
            with patch('icost_reader.subprocess.run', return_value=result), self.assertRaises(icost.IcostError): self.capture()

    def test_copy_hash_is_checked_independently_of_source_hash(self):
        with patch('icost_reader.digest', side_effect=['same', 'same', 'different']), self.assertRaises(icost.IcostError):
            self.capture()

    def test_reader_timeout_cleans_snapshot(self):
        copies = []
        def timeout(command, **kwargs):
            copies.append(Path(command[-1]))
            raise subprocess.TimeoutExpired(command, 60)
        with patch('icost_reader.subprocess.run', side_effect=timeout), self.assertRaises(icost.IcostError) as error:
            self.capture()
        self.assertEqual(error.exception.code, 'READER_TIMEOUT')
        self.assertFalse(copies[0].parent.exists())

    def test_invalid_reader_shape_is_rejected(self):
        for value in [None, [], {'schemaVersion': 25101000101}, {'schemaVersion': 25101000101, 'data': []}]:
            result = subprocess.CompletedProcess([], 0, json.dumps(value), '')
            with patch('icost_reader.subprocess.run', return_value=result), self.assertRaises(icost.IcostError) as error:
                self.capture()
            self.assertEqual(error.exception.code, 'INVALID_READER_OUTPUT')

    def test_source_change_after_capture_is_reported_not_hidden(self):
        result = subprocess.CompletedProcess([], 0, json.dumps({'schemaVersion': 25101000101, 'data': {}}), '')
        with patch('icost_reader.subprocess.run', return_value=result), patch('icost_reader.digest', side_effect=['a', 'a', 'a', 'b']):
            response = self.capture()
        self.assertTrue(response['meta']['sourceChangedAfterCapture'])
        self.assertEqual(response['meta']['sourceSha256AtCapture'], 'a')

    def test_symlink_source_refused(self):
        link = self.root / 'link.realm'
        link.symlink_to(self.source)
        with self.assertRaises(icost.IcostError):
            icost_reader.capture({'action': 'doctor'}, source=link, info_path=self.info)

    def test_reader_engine_selection_and_fallback(self):
        with patch.dict(os.environ, {'ICOST_READER_ENGINE': 'node'}), \
             patch('icost_reader.shutil.which', return_value='/usr/bin/node'):
            cmd, native = icost_reader._reader_command(self.source)
        self.assertFalse(native)
        self.assertEqual(cmd[0], '/usr/bin/node')
        self.assertTrue(cmd[1].endswith('realm-reader.cjs'))

        with patch.dict(os.environ, {'ICOST_READER_ENGINE': 'auto'}), \
             patch('icost_reader._native_reader_path', return_value=Path('/fake/icost-realm-writer')):
            cmd, native = icost_reader._reader_command(self.source)
        self.assertTrue(native)
        self.assertEqual(cmd, ['/fake/icost-realm-writer', 'query', str(self.source)])

        # Older binary lacking `query` falls back to Node cleanly in auto mode.
        calls = []
        def run_side_effect(command, **kwargs):
            calls.append(command)
            if command[0] == '/fake/icost-realm-writer':
                return subprocess.CompletedProcess(command, 2, '{"ok":false,"code":"INVALID_ARGUMENT","error":"unknown command: query"}\n', '')
            return subprocess.CompletedProcess(command, 0, json.dumps({'schemaVersion': 25101000101, 'data': {'ok': True}}), '')
        with patch.dict(os.environ, {'ICOST_READER_ENGINE': 'auto'}), \
             patch('icost_reader._native_reader_path', return_value=Path('/fake/icost-realm-writer')), \
             patch('icost_reader.shutil.which', return_value='/usr/bin/node'), \
             patch('icost_reader.subprocess.run', side_effect=run_side_effect):
            resp = self.capture()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], '/fake/icost-realm-writer')
        self.assertEqual(calls[1][0], '/usr/bin/node')
        self.assertEqual(resp['data'], {'ok': True})


if __name__ == '__main__':
    unittest.main()
