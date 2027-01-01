"""Offline v0.2 coverage. Real financial writes and the real opener are blocked."""

import sys as _sys
from pathlib import Path as _Path

_REPO_ROOT = _Path(__file__).resolve().parent.parent
for _entry in (str(_REPO_ROOT / 'src'), str(_Path(__file__).resolve().parent)):
    if _entry not in _sys.path:
        _sys.path.insert(0, _entry)

import os as _os
_os.environ.setdefault('ICOST_NO_UPDATE_CHECK', '1')
_os.environ.setdefault('ICOST_READBACK_TIMEOUT', '0')
_os.environ.setdefault('ICOST_READBACK_INTERVAL', '0')

from contextlib import redirect_stdout
import csv
import io
import json
from pathlib import Path
import tempfile
import sqlite3
from contextlib import closing
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import icost
import icost_importer
from icost_reader import IcostError
from test_icost import FixtureReader, options, REAL_OPEN_URL


def setUpModule():
    global block
    block = patch('icost.open_url', side_effect=AssertionError('No real URL allowed'))
    block.start()


def tearDownModule(): block.stop()


def catalog():
    reader = FixtureReader()
    reader.books.append(dict(id='offline-book', title='离线日常账本', currency='CNY', status=0, archived=False))
    reader.categories.extend([
        dict(id='offline-expense', title='应用软件', bookId='offline-book', type=0, status=0, deleted=False, archived=False),
        dict(id='offline-income', title='工资', bookId='offline-book', type=1, status=0, deleted=False, archived=False),
    ])
    reader.accounts = [dict(id=identity, title=title, currency='CNY', status=1, archived=False, hidden=False, noUsedToRecord=False, preferBookKey=None)
                       for identity, title in [('cash', '现金账户'), ('bank', '银行卡账户')]]
    return reader


class V02Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name) / 'state'
        self.file = Path(self.temp.name) / 'statement with spaces.csv'
        self.reader = catalog()
        self.urls = []

    def tearDown(self): self.temp.cleanup()

    def opts(self, **changes):
        values = dict(book='offline-book', category='应用软件', type='expense', account=None,
                      from_account=None, to_account=None, date=None, time=None, no_count=False, no_budget=False)
        values.update(changes)
        return options(**values)

    def run_cli(self, arguments, *, reader=None, opener=None):
        with redirect_stdout(io.StringIO()) as stream:
            code = icost.main([*arguments, '--json'], reader=reader or self.reader,
                              opener=opener or self.urls.append, directory=self.directory)
        return code, json.loads(stream.getvalue())

    def csv(self, rows=None):
        rows = rows or [
            dict(type='expense', book='offline-book', category='应用软件', amount='1.20', date='2026-11-01', note='A+B & # 中文'),
            dict(type='income', book='offline-book', category='offline-income', amount='2.50', date='2026-11-02', account='cash'),
            dict(type='transfer', book='offline-book', amount='3.00', date='2026-11-03', from_account='cash', to_account='bank'),
        ]
        with self.file.open('w', encoding='utf-8', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=icost_importer.COLUMNS)
            writer.writeheader()
            writer.writerows(rows)
        return rows

    def import_args(self, identity='batch1'):
        return ['records', 'import', '--file', str(self.file), '--batch-id', identity]

    def preview(self, identity='batch1'):
        code, result = self.run_cli(self.import_args(identity))
        self.assertEqual(code, 0, result)
        return result['data']['planHash']

    def save(self, url):
        self.urls.append(url)
        identity = parse_qs(urlsplit(url).query)['remark'][0].split('\n')[0].split(':', 1)[1]
        batch_rows, _ = icost_importer.parse_csv(self.file, 'batch1')
        row = next(row for row in batch_rows if row.request_id == identity)
        self.reader.records.append(self.reader.saved_row(row, id='saved-' + identity))

    def test_real_book_expense_defaults_to_normal_counting(self):
        opts = self.opts()
        intent, url = icost.prepare(opts, self.reader.context('x'))
        self.assertEqual(intent['bookId'], 'offline-book')
        self.assertFalse(intent['noCount'])
        self.assertFalse(intent['noBudget'])
        self.assertEqual(parse_qs(urlsplit(url).query)['noCount'], ['0'])
        excluded, _ = icost.prepare(self.opts(no_count=True, no_budget=True), self.reader.context('x'))
        self.assertTrue(excluded['noCount'])
        self.assertTrue(excluded['noBudget'])

    def test_protected_test_book_identity_and_account_isolation_remain_enforced(self):
        with self.assertRaises(IcostError):
            icost.prepare(self.opts(book=icost.TEST_ID, account='cash'), self.reader.context('x'))
        with self.assertRaises(IcostError):
            icost.prepare(self.opts(book=icost.TEST_ID, type='transfer', category=None,
                                    from_account='cash', to_account='bank'), self.reader.context('x'))
        self.reader.books[0]['id'] = 'impostor'
        with self.assertRaises(IcostError):
            icost.prepare(self.opts(book=icost.TEST_NAME), self.reader.context('x'))

    def test_income_and_selected_account_confirm_by_full_readback(self):
        opts = self.opts(type='income', category='工资', account='cash')
        def save(url):
            self.urls.append(url)
            self.reader.records.append(self.reader.saved_row(opts))
        result = icost.submit(opts, self.reader, save, self.directory)
        self.assertEqual(result['status'], 'confirmed')
        self.assertEqual(urlsplit(self.urls[0]).netloc, 'income')
        self.assertEqual(parse_qs(urlsplit(self.urls[0]).query)['account'], ['现金账户'])
        self.assertEqual(icost.submit(opts, self.reader, save, self.directory)['status'], 'already-recorded')
        self.assertEqual(len(self.urls), 1)

    def test_plain_transfer_uses_distinct_accounts_and_type_three(self):
        opts = self.opts(type='transfer', category=None, from_account='cash', to_account='bank',
                         date='2026-11-03', time='21:02')
        intent, url = icost.prepare(opts, self.reader.context('x'))
        params = parse_qs(urlsplit(url).query)
        self.assertEqual((params['from_account'], params['to_account']), (['现金账户'], ['银行卡账户']))
        self.assertNotIn('category', params)
        self.assertEqual(params['fee'], ['0'])
        self.assertEqual(params['discount'], ['0'])
        row = self.reader.saved_row(opts)
        self.assertEqual(row['type'], 3)
        context = dict(records=[row], matchCount=1)
        self.assertEqual(icost.matching_record(context, intent)['id'], row['id'])
        for changes in [dict(type=2), dict(fromAccountId='bank'), dict(toAccountId='cash'),
                        dict(financialContext={'transferType': 1}), dict(accountId='cash'),
                        dict(financialContext={'transferType': 0, 'feePrice': '0.50'}),
                        dict(financialContext={'transferType': 0, 'discountPrice': '1.00'})]:
            with self.subTest(changes=changes), self.assertRaises(IcostError):
                icost.matching_record(dict(records=[{**row, **changes}], matchCount=1), intent)
        def save(url):
            self.urls.append(url)
            self.reader.records.append(row)
        self.assertEqual(icost.submit(opts, self.reader, save, self.directory)['status'], 'confirmed')

    def test_transfer_missing_datetime_refused_before_read_or_dispatch(self):
        base = ['record', 'add', '--type', 'transfer', '--book', 'offline-book',
                '--from-account', 'cash', '--to-account', 'bank', '--amount', '0.01',
                '--request-id', 'undated-transfer', '--confirm']
        def forbidden_read(query):
            self.fail('Invalid transfer must fail before reading the database')
        for extra in ([], ['--date', '2026-11-03']):
            code, result = self.run_cli(base + extra, reader=forbidden_read)
            self.assertNotEqual(code, 0)
            self.assertEqual(result['code'], 'TRANSFER_DATETIME_REQUIRED')
        self.assertEqual(self.urls, [])
        self.assertFalse(self.directory.exists())

    def test_historical_transfer_date_fails_and_retry_never_resends(self):
        opts = self.opts(type='transfer', category=None, from_account='cash', to_account='bank',
                         date='2026-11-03', time='21:02')
        row = self.reader.saved_row(opts, timestamp=-2209190743000)
        def save(url):
            self.urls.append(url)
            self.reader.records.append(row)
        result = icost.submit(opts, self.reader, save, self.directory)
        self.assertEqual((result['status'], result['code']), ('pending', 'READBACK_FAILED'))
        with self.assertRaises(IcostError) as error:
            icost.submit(opts, self.reader, save, self.directory)
        self.assertEqual(error.exception.code, 'READBACK_MISMATCH')
        self.assertEqual(len(self.urls), 1)
        intent, _ = icost.prepare(opts, self.reader.context('x'))
        for key in ('date', 'time'):
            del intent[key]
        with self.assertRaises(IcostError) as error:
            icost.matching_record(dict(records=[row]), intent)
        self.assertEqual(error.exception.code, 'READBACK_MISMATCH')

    def test_status_one_save_confirms_and_does_not_dispatch_twice(self):
        opts = self.opts()
        def save(url):
            self.urls.append(url)
            self.reader.records.append(self.reader.saved_row(opts, status=1))
        self.assertEqual(icost.submit(opts, self.reader, save, self.directory)['status'], 'confirmed')
        self.assertEqual(icost.submit(opts, self.reader, save, self.directory)['status'], 'already-recorded')
        self.assertEqual(len(self.urls), 1)

    def test_deleted_or_unknown_record_status_cannot_confirm(self):
        opts = self.opts()
        intent, _ = icost.prepare(opts, self.reader.context('x'))
        for status in (2, 3, -1, None):
            with self.subTest(status=status), self.assertRaises(IcostError) as error:
                icost.matching_record(dict(records=[self.reader.saved_row(opts, status=status)]), intent)
            self.assertEqual(error.exception.code, 'READBACK_MISMATCH')

    def test_transfer_accounts_required_distinct_recordable_and_same_currency(self):
        for change in [dict(from_account=None), dict(to_account='cash'), dict(account='cash'), dict(category='应用软件')]:
            fields = dict(type='transfer', category=None, from_account='cash', to_account='bank',
                          date='2026-11-03', time='21:02')
            fields.update(change)
            with self.subTest(change=change), self.assertRaises(IcostError):
                icost.prepare(self.opts(**fields), self.reader.context('x'))
        for change in [dict(currency='USD'), dict(currency=None), dict(hidden=True), dict(archived=True),
                       dict(noUsedToRecord=True), dict(status=0), dict(id=None)]:
            reader = catalog()
            reader.accounts[0].update(change)
            with self.subTest(change=change), self.assertRaises(IcostError):
                icost.prepare(self.opts(account='现金账户'), reader.context('x'))

    def test_inactive_account_name_collision_cannot_be_bypassed_with_id(self):
        self.reader.accounts.append({**self.reader.accounts[0], 'id': 'other', 'archived': True})
        with self.assertRaises(IcostError): icost.prepare(self.opts(account='cash'), self.reader.context('x'))

    def test_income_cannot_use_expense_category(self):
        with self.assertRaises(IcostError): icost.prepare(self.opts(type='income'), self.reader.context('x'))

    def test_explicit_dates_use_official_dotted_format_and_verify_local_minute(self):
        opts = self.opts(date='2026-11-03', time='08:30')
        intent, url = icost.prepare(opts, self.reader.context('x'))
        params = parse_qs(urlsplit(url).query)
        self.assertEqual((params['date'], params['time']), (['2026.11.03'], ['08:30']))
        row = self.reader.saved_row(opts)
        self.assertIsNotNone(icost.matching_record(dict(records=[row]), intent))
        row['timestamp'] += 60000
        with self.assertRaises(IcostError): icost.matching_record(dict(records=[row]), intent)
        for changes in [dict(time='08:30'), dict(date='2026-11-03', time='24:00'), dict(date='2026-02-30')]:
            with self.assertRaises(IcostError): icost.prepare(self.opts(**changes), self.reader.context('x'))

    def test_cli_accepts_income_transfer_and_accounts_without_opening(self):
        code, result = self.run_cli(['accounts', 'list'])
        self.assertEqual(code, 0)
        self.assertEqual(len(result['data']['items']), 2)
        base = ['record', 'add', '--book', 'offline-book', '--amount', '0.01', '--request-id', 'offline_cli']
        for extra in [['--type', 'income', '--category', '工资', '--account', 'cash'],
                      ['--type', 'transfer', '--from-account', 'cash', '--to-account', 'bank',
                       '--date', '2026-11-03', '--time', '21:02']]:
            code, result = self.run_cli(base + extra)
            self.assertEqual((code, result['status']), (0, 'dry-run'))
            self.assertEqual(result['apiVersion'], 2)
        self.assertEqual(self.urls, [])
        self.assertFalse(self.directory.exists())

    def test_csv_preview_all_types_is_bounded_and_side_effect_free(self):
        self.csv()
        code, result = self.run_cli(self.import_args())
        self.assertEqual((code, result['status']), (0, 'dry-run'))
        data = result['data']
        self.assertEqual(data['rowCount'], 3)
        self.assertEqual(len(data['planHash']), 64)
        self.assertEqual([row['intent']['action'] for row in data['rows']], ['expense', 'income', 'transfer'])
        self.assertEqual(data['rows'][0]['intent']['time'], '00:00')
        self.assertEqual(data['rows'][0]['intent']['requestId'], 'import_batch1_r0001')
        self.assertEqual(self.urls, [])
        self.assertFalse(self.directory.exists())

    def test_csv_default_confirmation_uses_hidden_opener(self):
        self.csv()
        plan = self.preview()
        with patch('icost.open_url', REAL_OPEN_URL), patch('icost.subprocess.run') as run, \
                redirect_stdout(io.StringIO()) as output:
            code = icost.main(self.import_args() + ['--confirm', '--plan-hash', plan, '--json'],
                              reader=self.reader, directory=self.directory)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(output.getvalue())['code'], 'IMPORT_STOPPED')
        run.assert_called_once()  # No saved row: stop after the first delivery.
        self.assertEqual(run.call_args.args[0][:5],
                         ['/usr/bin/open', '-g', '-j', '-b', 'com.gostraight.smallAccountBook'])

    def test_csv_invalid_last_row_prevents_all_writes_and_journal_creation(self):
        self.csv([dict(type='expense', book='offline-book', category='应用软件', amount='1', date='2026-11-03'),
                  dict(type='income', book='offline-book', category='工资', amount='=1+2', date='2026-11-03')])
        code, result = self.run_cli(self.import_args() + ['--confirm', '--plan-hash', '0' * 64])
        self.assertEqual((code, result['code']), (1, 'CSV_ROW_INVALID'))
        self.assertEqual(self.urls, [])
        self.assertFalse(self.directory.exists())

    def test_csv_malformed_headers_flags_dates_duplicates_and_limits_fail_closed(self):
        bad_inputs = ['type,book,amount,date,fee\nexpense,offline-book,1,2026-11-03,0.5\n',
                      'type,type,book,amount,date\nexpense,expense,x,1,2026-11-03\n',
                      'type,book,amount,date\nexpense,x,1,2026-11-03,extra\n']
        for content in bad_inputs:
            self.file.write_text(content)
            self.assertEqual(self.run_cli(self.import_args())[0], 1)
        for row in [dict(date=''), dict(no_count='yes'), dict(type='unknown')]:
            self.csv([{**dict(type='expense', book='offline-book', category='应用软件', amount='1', date='2026-11-03'), **row}])
            self.assertEqual(self.run_cli(self.import_args())[0], 1)
        self.csv([dict(type='expense', book='offline-book', category='应用软件', amount='1', date='2026-11-03')] * 51)
        self.assertEqual(self.run_cli(self.import_args())[1]['code'], 'CSV_TOO_MANY_ROWS')
        self.file.write_bytes(b'x' * (icost_importer.MAX_BYTES + 1))
        self.assertEqual(self.run_cli(self.import_args())[1]['code'], 'CSV_TOO_LARGE')
        self.assertEqual(self.urls, [])
        self.assertFalse(self.directory.exists())

    def test_confirm_requires_matching_plan_hash(self):
        self.csv()
        self.assertEqual(self.run_cli(self.import_args() + ['--confirm'])[1]['code'], 'IMPORT_PLAN_REQUIRED')
        self.assertEqual(self.run_cli(self.import_args() + ['--confirm', '--plan-hash', '0' * 64])[1]['code'], 'IMPORT_PLAN_CHANGED')
        self.assertEqual(self.urls, [])
        self.assertFalse(self.directory.exists())

    def test_complete_import_deduplicates_every_row_on_repetition(self):
        self.csv()
        digest = self.preview()
        args = self.import_args() + ['--confirm', '--plan-hash', digest]
        code, result = self.run_cli(args, opener=self.save)
        self.assertEqual((code, result['status']), (0, 'confirmed'))
        self.assertEqual(len(self.urls), 3)
        code, result = self.run_cli(args, opener=self.save)
        self.assertEqual((code, result['status']), (0, 'already-recorded'))
        self.assertEqual(len(self.urls), 3)
        before = len(self.reader.calls)
        code, result = self.run_cli(['imports', 'show', 'batch1'])
        self.assertEqual(code, 0)
        self.assertEqual([row['status'] for row in result['data']['operations']], ['confirmed'] * 3)
        self.assertFalse(result['data']['freshReadback'])
        self.assertEqual(before, len(self.reader.calls))

    def test_pending_import_stops_then_resumes_by_readback_without_resending(self):
        self.csv()
        digest = self.preview()
        args = self.import_args() + ['--confirm', '--plan-hash', digest]
        code, result = self.run_cli(args)
        self.assertEqual((code, result['code']), (2, 'IMPORT_STOPPED'))
        self.assertEqual(result['data']['stoppedAt'], 1)
        self.assertEqual(len(self.urls), 1)
        self.run_cli(args)
        self.assertEqual(len(self.urls), 1)
        first = icost_importer.parse_csv(self.file, 'batch1')[0][0]
        self.reader.records.append(self.reader.saved_row(first))
        code, result = self.run_cli(args, opener=self.save)
        self.assertEqual((code, result['status']), (0, 'confirmed'))
        self.assertEqual(len(self.urls), 3)

    def test_process_interrupt_keeps_batch_and_pending_row_without_replay(self):
        self.csv()
        digest = self.preview()
        args = self.import_args() + ['--confirm', '--plan-hash', digest]
        def interrupted(url):
            self.urls.append(url)
            raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt): self.run_cli(args, opener=interrupted)
        _, status = self.run_cli(['imports', 'show', 'batch1'])
        self.assertEqual([row['status'] for row in status['data']['operations']], ['pending', 'unattempted', 'unattempted'])
        self.run_cli(args)
        self.assertEqual(len(self.urls), 1)

    def test_changed_file_cannot_replace_existing_batch_manifest(self):
        rows = self.csv()
        digest = self.preview()
        self.run_cli(self.import_args() + ['--confirm', '--plan-hash', digest])
        rows[0]['amount'] = '99'
        self.csv(rows)
        changed = self.preview()
        code, result = self.run_cli(self.import_args() + ['--confirm', '--plan-hash', changed])
        self.assertEqual((code, result['code']), (1, 'IMPORT_BATCH_MISMATCH'))
        self.assertEqual(len(self.urls), 1)

    def test_identical_file_under_another_batch_is_not_a_retry_escape(self):
        self.csv()
        self.run_cli(self.import_args() + ['--confirm', '--plan-hash', self.preview()])
        digest = self.preview('another')
        code, result = self.run_cli(self.import_args('another') + ['--confirm', '--plan-hash', digest])
        self.assertEqual((code, result['code']), (1, 'IMPORT_FILE_ALREADY_REGISTERED'))
        self.assertEqual(len(self.urls), 1)

    def test_plan_drift_between_preflight_and_second_row_stops_before_dispatch(self):
        self.csv()
        digest = self.preview()
        original = self.reader
        def changing(query):
            if query['action'] == 'context' and query['marker'].endswith('r0002'):
                next(row for row in original.categories if row['id'] == 'offline-income')['title'] = 'renamed'
            return original(query)
        code, result = self.run_cli(self.import_args() + ['--confirm', '--plan-hash', digest], reader=changing, opener=self.save)
        self.assertEqual((code, result['status']), (2, 'pending'))
        self.assertEqual(result['data']['stoppedAt'], 2)
        self.assertEqual(result['data']['rows'][-1]['code'], 'IMPORT_PLAN_CHANGED')
        self.assertEqual(len(self.urls), 1)

    def test_explicit_csv_request_ids_are_unique_and_preserved(self):
        row = dict(type='expense', book='offline-book', category='应用软件', amount='1', date='2026-11-03', request_id='bank_source_001')
        self.csv([row])
        _, result = self.run_cli(self.import_args())
        self.assertEqual(result['data']['rows'][0]['intent']['requestId'], 'bank_source_001')
        self.csv([row, row])
        self.assertEqual(self.run_cli(self.import_args())[1]['code'], 'CSV_DUPLICATE_REQUEST_ID')

    def test_overlapping_files_with_explicit_request_ids_do_not_duplicate_records(self):
        first = dict(type='expense', book='offline-book', category='应用软件', amount='1', date='2026-11-03', request_id='bank_source_001')
        self.csv([first])
        self.run_cli(self.import_args() + ['--confirm', '--plan-hash', self.preview()], opener=self.save)
        self.csv([first, {**first, 'amount': '2', 'request_id': 'bank_source_002'}])
        digest = self.preview('incremental')
        code, result = self.run_cli(self.import_args('incremental') + ['--confirm', '--plan-hash', digest], opener=self.save)
        self.assertEqual((code, result['status']), (0, 'confirmed'))
        self.assertEqual(result['data']['rows'][0]['status'], 'already-recorded')
        self.assertEqual(len(self.urls), 2)
        self.assertEqual(len(self.reader.records), 2)

    def test_original_version_one_journal_migrates_without_replaying_pending_request(self):
        opts = options()
        icost.submit(opts, self.reader, self.urls.append, self.directory)
        database = self.directory / 'operations.sqlite3'
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute('DROP TABLE imports')
            connection.execute('PRAGMA user_version=1')
        self.reader.records.append(self.reader.saved_row(opts))
        result = icost.submit(opts, self.reader, self.urls.append, self.directory)
        self.assertEqual(result['status'], 'already-recorded')
        self.assertEqual(len(self.urls), 1)
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute('PRAGMA user_version').fetchone()[0], 2)
            self.assertEqual(connection.execute('SELECT count(*) FROM operations').fetchone()[0], 1)

    def test_import_post_dispatch_storage_failure_is_explicitly_unknown(self):
        self.csv()
        digest = self.preview()
        original = icost.store_state
        calls = 0
        def fail(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls > 1: raise sqlite3.OperationalError('synthetic disk full')
            return original(*args, **kwargs)
        with patch('icost.store_state', side_effect=fail):
            code, result = self.run_cli(self.import_args() + ['--confirm', '--plan-hash', digest])
        self.assertEqual((code, result['code']), (2, 'IMPORT_STOPPED'))
        row = result['data']['rows'][0]
        self.assertEqual(row['status'], 'pending')
        self.assertEqual(row['code'], 'POST_DISPATCH_FAILURE')
        self.assertTrue(row['data']['openedUrl'])
        self.assertEqual(icost.show_operation('import_batch1_r0001', self.directory)['status'], 'pending')
        self.run_cli(self.import_args() + ['--confirm', '--plan-hash', digest])
        self.assertEqual(len(self.urls), 1)

    def test_multiline_notes_utf8_bom_and_formula_text_remain_data(self):
        note = '=HYPERLINK("icost://expense")\n+ # & 中文'
        self.csv([dict(type='expense', book='offline-book', category='应用软件', amount='1', date='2026-11-03', note=note)])
        self.file.write_bytes(b'\xef\xbb\xbf' + self.file.read_bytes())
        _, result = self.run_cli(self.import_args())
        self.assertEqual(result['data']['rows'][0]['intent']['note'], note)
        self.assertEqual(self.urls, [])

    def test_v02_acceptance_driver_uses_previews_only_with_configured_fixture_accounts(self):
        import accept_readonly
        import accept_v02_readonly
        self.reader.categories[0]['id'] = icost.TEST_ID + '0software'
        self.reader.records = [self.reader.saved_row(options(), id=accept_readonly.EXPECTED_RECORD,
                                                     timestamp=1793638005026.212)]
        result = accept_v02_readonly.verify(reader=self.reader)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['data']['writeRequestsDispatched'], 0)
        self.assertTrue(all(value['status'] == 'passed' for value in result['data']['capabilities'].values()))
        self.assertEqual(len(self.reader.records), 1)
        self.assertEqual(self.urls, [])

    def test_unknown_import_show_does_not_create_state(self):
        code, result = self.run_cli(['imports', 'show', 'absent'])
        self.assertEqual((code, result['code']), (1, 'IMPORT_NOT_FOUND'))
        self.assertFalse(self.directory.exists())


if __name__ == '__main__': unittest.main()
