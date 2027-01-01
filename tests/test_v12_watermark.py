"""v1.2.4: watermark-free record add, local request ledger and readback polling."""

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

import copy
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

import icost
import icost_ledger
from icost_reader import IcostError
from test_icost import FixtureReader

NOW_MS = 1798000000000


def make_reader():
    reader = FixtureReader()
    reader.books.append(dict(id='book-daily', title='日常', currency='CNY', status=0, archived=False))
    reader.categories.extend([
        dict(id='cat-food', title='餐饮', bookId='book-daily', type=0, status=0, deleted=False, archived=False),
        dict(id='cat-snack', title='零食', bookId='book-daily', type=0, status=0, deleted=False, archived=False),
        dict(id='cat-drink', title='饮品', bookId='book-daily', type=0, status=0, deleted=False, archived=False),
        dict(id='cat-salary', title='工资', bookId='book-daily', type=1, status=0, deleted=False, archived=False),
    ])
    reader.accounts = [dict(id='acct-cash', title='现金', currency='CNY', status=1, archived=False,
                            hidden=False, noUsedToRecord=False, preferBookKey=None,
                            accountType=0, depositType=1)]
    return reader


def app_record(reader, url, record_id, *, timestamp=None, remark=None, **overrides):
    """Mirror what the iCost URL handler would persist for a dispatched URL."""
    parsed = urlsplit(url)
    params = parse_qs(parsed.query, keep_blank_values=True)

    def first(name, default=''):
        return params.get(name, [default])[0]

    kind = {'expense': 0, 'income': 1, 'transfer': 3}[parsed.netloc]
    book_title = first('book')
    book_id = None
    if book_title:
        book_id = next(b['id'] for b in reader.books
                       if b.get('title') == book_title and b.get('status') in (0, 1) and not b.get('archived'))
    category_title = first('category')
    category_id = None
    if category_title:
        category_id = next(c['id'] for c in reader.categories
                           if c.get('title') == category_title and c.get('type') == kind)
    account_title = first('account')
    account_id = next((a['id'] for a in reader.accounts if a.get('title') == account_title), None) if account_title else None
    from_title, to_title = first('from_account'), first('to_account')
    from_id = next((a['id'] for a in reader.accounts if a.get('title') == from_title), None) if from_title else None
    to_id = next((a['id'] for a in reader.accounts if a.get('title') == to_title), None) if to_title else None
    if timestamp is None:
        date_text = first('date')
        if date_text:
            day = date_text.replace('.', '-')
            hhmm = first('time', '00:00')
            hh, mm = (int(part) for part in hhmm.split(':'))
            timestamp = (icost.date_epoch(day) + hh * 3600 + mm * 60) * 1000
        else:
            timestamp = NOW_MS
    row = {
        'id': record_id, 'bookId': book_id, 'categoryId': category_id,
        'remark': first('remark') if remark is None else remark,
        'amount': first('amount'), 'currency': first('currency', 'CNY'),
        'accountId': account_id, 'noCount': first('noCount', '0') == '1',
        'noBudget': first('noBudget', '0') == '1', 'type': kind, 'status': 0,
        'timestamp': timestamp, 'modifyTp': NOW_MS,
        'fromAccountId': from_id, 'toAccountId': to_id,
        'tagKeys': None, 'financialContext': {'transferType': 0},
    }
    row.update(overrides)
    reader.records.append(row)
    return row


class WatermarkTestBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.directory = self.root / 'state'
        self.reader = make_reader()
        self.urls = []

    def tearDown(self):
        self.temp.cleanup()

    def record_args(self, request_id='wm_1', note='爆米花', *, category='餐饮', amount='12.50',
                    date='2026-11-03', time='08:30', extra=()):
        args = ['record', 'add', '--book', '日常', '--category', category, '--amount', amount,
                '--date', date, '--time', time, '--request-id', request_id]
        if note is not None:
            args += ['--note', note]
        return args + list(extra)

    def run_cli(self, args, *, reader=None, opener=None, directory=None):
        with redirect_stdout(io.StringIO()) as out:
            code = icost.main([*args, '--json'], reader=reader or self.reader,
                              opener=opener or self.urls.append,
                              directory=directory or self.directory)
        return code, json.loads(out.getvalue())

    def opener(self, record_id='REC-1', **kwargs):
        def open_url(url):
            self.urls.append(url)
            app_record(self.reader, url, record_id, **kwargs)
        return open_url

    def ledger_file(self, directory=None):
        return (directory or self.directory) / 'request-ledger.json'

    def load_ledger(self, directory=None):
        return json.loads(self.ledger_file(directory).read_text(encoding='utf-8'))


class NoWatermarkTests(WatermarkTestBase):
    def test_default_remark_is_the_plain_note_and_never_a_marker(self):
        code, result = self.run_cli(self.record_args(note='爆米花'))
        self.assertEqual((code, result['status']), (0, 'dry-run'), result)
        data = result['data']
        self.assertEqual(data['intent']['remark'], '爆米花')
        self.assertEqual(data['intent']['note'], '爆米花')
        params = parse_qs(urlsplit(data['url']).query, keep_blank_values=True)
        self.assertEqual(params['remark'], ['爆米花'])
        self.assertNotIn('icost-cli:', unquote(data['url']))
        self.assertNotIn('icost-cli:', json.dumps(data, ensure_ascii=False))

    def test_no_note_means_empty_remark(self):
        code, result = self.run_cli(self.record_args(note=None))
        self.assertEqual((code, result['status']), (0, 'dry-run'), result)
        self.assertEqual(result['data']['intent']['remark'], '')
        params = parse_qs(urlsplit(result['data']['url']).query, keep_blank_values=True)
        self.assertEqual(params['remark'], [''])

    def test_confirm_stores_plain_remark_and_writes_private_ledger(self):
        code, result = self.run_cli(self.record_args('wm_note') + ['--confirm'], opener=self.opener('REC-NOTE'))
        self.assertEqual((code, result['status']), (0, 'confirmed'), result)
        self.assertEqual(result['data']['recordId'], 'REC-NOTE')
        stored = self.reader.records[-1]
        self.assertEqual(stored['remark'], '爆米花')
        self.assertFalse(stored['remark'].startswith('icost-cli:'))
        ledger = self.load_ledger()
        entry = ledger['requests']['wm_note']
        self.assertEqual(set(entry), {'recordId', 'fingerprint', 'createdAt'})
        self.assertEqual(entry['recordId'], 'REC-NOTE')
        self.assertTrue(entry['fingerprint'].startswith('sha256:'))
        self.assertEqual(len(entry['fingerprint']), len('sha256:') + 64)
        self.assertTrue(entry['createdAt'])
        self.assertEqual(self.ledger_file().stat().st_mode & 0o777, 0o600)
        self.assertEqual(ledger['version'], 1)

    def test_confirm_without_note_stores_empty_remark_and_accepts_null_remark(self):
        code, result = self.run_cli(self.record_args('wm_empty', note=None) + ['--confirm'],
                                    opener=self.opener('REC-EMPTY'))
        self.assertEqual((code, result['status']), (0, 'confirmed'), result)
        self.assertEqual(self.reader.records[-1]['remark'], '')

        # An App that stores NULL for an empty remark must still confirm.
        def null_opener(url):
            self.urls.append(url)
            row = app_record(self.reader, url, 'REC-NULL')
            row['remark'] = None
        code, result = self.run_cli(self.record_args('wm_null', note=None) + ['--confirm'], opener=null_opener)
        self.assertEqual((code, result['status']), (0, 'confirmed'), result)
        self.assertEqual(result['data']['recordId'], 'REC-NULL')

    def test_dry_run_reads_ledger_after_confirmation(self):
        code, first = self.run_cli(self.record_args('wm_dry') + ['--confirm'], opener=self.opener('REC-DRY'))
        self.assertEqual((code, first['status']), (0, 'confirmed'), first)
        code, preview = self.run_cli(self.record_args('wm_dry'))
        self.assertEqual((code, preview['status']), (0, 'dry-run'), preview)
        self.assertEqual(preview['data']['existingRecordId'], 'REC-DRY')
        self.assertFalse(preview['data']['wouldDispatch'])
        self.assertEqual(preview['data']['operationStatus'], 'confirmed')
        self.assertEqual(self.urls, [self.urls[0]])

    def test_ledger_path_environment_override(self):
        override = self.root / 'override' / 'ledger.json'
        with patch.dict(os.environ, {icost_ledger.LEDGER_ENV: str(override)}):
            code, result = self.run_cli(self.record_args('wm_env') + ['--confirm'], opener=self.opener('REC-ENV'))
            self.assertEqual((code, result['status']), (0, 'confirmed'), result)
            self.assertTrue(override.is_file())
            self.assertFalse(self.ledger_file().exists())
            self.assertEqual(override.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(override.read_text())['requests']['wm_env']['recordId'], 'REC-ENV')
            code, repeat = self.run_cli(self.record_args('wm_env') + ['--confirm'])
            self.assertEqual((code, repeat['status']), (0, 'already-recorded'), repeat)
            self.assertEqual(len(self.urls), 1)


class IdempotencyTests(WatermarkTestBase):
    def test_same_request_id_is_idempotent_across_calls(self):
        args = self.record_args('idem_1') + ['--confirm']
        code, first = self.run_cli(args, opener=self.opener('REC-IDEM'))
        self.assertEqual((code, first['status']), (0, 'confirmed'), first)
        for _ in range(2):
            code, repeat = self.run_cli(args)
            self.assertEqual((code, repeat['status']), (0, 'already-recorded'), repeat)
            self.assertEqual(repeat['data']['recordId'], 'REC-IDEM')
            self.assertFalse(repeat['data']['openedUrl'])
        self.assertEqual(len(self.urls), 1)
        self.assertEqual(len(self.reader.records), 1)

    def test_changed_intent_for_used_request_id_is_rejected(self):
        code, first = self.run_cli(self.record_args('idem_change', amount='12.50') + ['--confirm'],
                                   opener=self.opener('REC-CHG'))
        self.assertEqual((code, first['status']), (0, 'confirmed'), first)
        code, changed = self.run_cli(self.record_args('idem_change', amount='13.50') + ['--confirm'])
        self.assertEqual((code, changed['code']), (1, 'REQUEST_ID_INTENT_MISMATCH'), changed)
        self.assertEqual(len(self.urls), 1)

    def test_ledger_alone_rejects_reused_request_id_with_different_intent(self):
        code, first = self.run_cli(self.record_args('ledger_only', amount='12.50') + ['--confirm'],
                                   opener=self.opener('REC-LEDGER'))
        self.assertEqual((code, first['status']), (0, 'confirmed'), first)
        # Simulate a missing sqlite journal while the private ledger survives.
        for name in ('operations.sqlite3', 'operations.lock'):
            (self.directory / name).unlink()
        code, changed = self.run_cli(self.record_args('ledger_only', amount='13.50') + ['--confirm'])
        self.assertEqual((code, changed['code']), (1, 'REQUEST_ID_INTENT_MISMATCH'), changed)
        self.assertEqual(len(self.urls), 1)

    def test_ledger_alone_returns_already_recorded_without_journal(self):
        code, first = self.run_cli(self.record_args('ledger_keep') + ['--confirm'], opener=self.opener('REC-KEEP'))
        self.assertEqual((code, first['status']), (0, 'confirmed'), first)
        for name in ('operations.sqlite3', 'operations.lock'):
            (self.directory / name).unlink()
        code, repeat = self.run_cli(self.record_args('ledger_keep') + ['--confirm'])
        self.assertEqual((code, repeat['status']), (0, 'already-recorded'), repeat)
        self.assertEqual(repeat['data']['recordId'], 'REC-KEEP')
        self.assertEqual(len(self.urls), 1)

    def test_deleted_record_never_reopens_request(self):
        code, first = self.run_cli(self.record_args('idem_deleted') + ['--confirm'],
                                   opener=self.opener('REC-DEL'))
        self.assertEqual((code, first['status']), (0, 'confirmed'), first)
        self.reader.records = [row for row in self.reader.records if row['id'] != 'REC-DEL']
        code, repeat = self.run_cli(self.record_args('idem_deleted') + ['--confirm'])
        self.assertEqual((code, repeat['status'], repeat['code']), (2, 'pending', 'PREVIOUS_ATTEMPT_NOT_RETRIED'), repeat)
        self.assertFalse(repeat['data']['openedUrl'])
        self.assertEqual(len(self.urls), 1)

    def test_confirmed_journal_without_ledger_is_recovered_and_backfilled(self):
        args = self.record_args('journal_recover')
        opts = icost.parser().parse_args(args)
        reader = self.reader
        rows = [{'id': 'REC-JOURNAL', 'bookId': 'book-daily', 'categoryId': 'cat-food', 'remark': '爆米花',
                 'amount': '12.50', 'currency': 'CNY', 'accountId': None, 'noCount': False, 'noBudget': False,
                 'type': 0, 'status': 0,
                 'timestamp': (icost.date_epoch('2026-11-03') + 8 * 3600 + 30 * 60) * 1000,
                 'fromAccountId': None, 'toAccountId': None, 'financialContext': {'transferType': 0}, 'tagKeys': None}]
        reader.records.extend(rows)
        before = icost.read_context(opts, reader)
        intent, _ = icost.prepare(opts, before['data'])
        with icost.operation_store(self.directory) as connection:
            icost.store_state(connection, opts.request_id, intent, 'confirmed', 'REC-JOURNAL')
        opener = lambda url: self.fail('journal recovery must not re-dispatch')
        result = icost.submit(opts, reader, opener, self.directory)
        self.assertEqual(result['status'], 'already-recorded', result)
        self.assertEqual(result['data']['recordId'], 'REC-JOURNAL')
        self.assertEqual(self.load_ledger()['requests']['journal_recover']['recordId'], 'REC-JOURNAL')

    def test_corrupt_ledger_fails_closed_before_dispatch(self):
        self.directory.mkdir(mode=0o700)
        self.ledger_file().write_text('{not json', encoding='utf-8')
        code, result = self.run_cli(self.record_args('corrupt') + ['--confirm'], opener=self.opener('REC-BAD'))
        self.assertEqual((code, result['code']), (1, 'STATE_FORMAT_UNSUPPORTED'), result)
        self.assertEqual(self.urls, [])
        self.assertEqual(self.ledger_file().read_text(encoding='utf-8'), '{not json')

    def test_symlinked_ledger_is_rejected_without_touching_target(self):
        self.directory.mkdir(mode=0o700)
        target = self.root / 'unrelated.json'
        target.write_text('keep', encoding='utf-8')
        self.ledger_file().symlink_to(target)
        code, result = self.run_cli(self.record_args('symlink') + ['--confirm'], opener=self.opener('REC-SYM'))
        self.assertEqual((code, result['code']), (1, 'UNSAFE_STATE_PATH'), result)
        self.assertEqual(self.urls, [])
        self.assertEqual(target.read_text(encoding='utf-8'), 'keep')

    def test_fingerprint_is_normalised_and_sensitive_to_identity_fields(self):
        base = {'id': 'r', 'bookId': None, 'type': 0, 'amount': '12.50', 'accountId': '',
                'categoryId': 'cat-food', 'timestamp': 1793635200000.0, 'remark': '爆米花'}
        baseline = icost_ledger.fingerprint(base)
        self.assertEqual(icost_ledger.fingerprint({**base, 'bookId': ''}), baseline)
        self.assertEqual(icost_ledger.fingerprint({**base, 'bookId': 'default'}), baseline)
        self.assertEqual(icost_ledger.fingerprint({**base, 'amount': '12.5'}), baseline)
        self.assertEqual(icost_ledger.fingerprint({**base, 'timestamp': 1793635200000}), baseline)
        self.assertEqual(icost_ledger.fingerprint({**base, 'accountId': None}), baseline)
        for field, value in (('bookId', 'book-daily'), ('type', 1), ('amount', '12.51'),
                             ('accountId', 'acct-cash'), ('categoryId', 'cat-snack'),
                             ('timestamp', 1793635200001), ('remark', '爆米花 ')):
            with self.subTest(field=field):
                self.assertNotEqual(icost_ledger.fingerprint({**base, field: value}), baseline)


class SameTimeDistinctRecordsTests(WatermarkTestBase):
    def test_same_timestamp_different_products_are_matched_by_identity(self):
        # An older record for another product at the exact same date/time is baseline, not our record.
        existing = app_record(self.reader, 'icost://expense?amount=12.50&currency=CNY&remark='
                              '%E9%9B%B6%E9%A3%9F&category=%E9%9B%B6%E9%A3%9F&book=%E6%97%A5%E5%B8%B8'
                              '&date=2026.11.03&time=08%3A30&noCount=0&noBudget=0&account=',
                              'REC-EXISTING')
        self.assertEqual(existing['categoryId'], 'cat-snack')
        code, first = self.run_cli(self.record_args('same_t1', note='爆米花', category='餐饮',
                                                    amount='12.50') + ['--confirm'],
                                   opener=self.opener('REC-FOOD'))
        self.assertEqual((code, first['status']), (0, 'confirmed'), first)
        self.assertEqual(first['data']['recordId'], 'REC-FOOD')
        code, second = self.run_cli(self.record_args('same_t2', note='可乐', category='饮品',
                                                     amount='12.50') + ['--confirm'],
                                    opener=self.opener('REC-DRINK'))
        self.assertEqual((code, second['status']), (0, 'confirmed'), second)
        self.assertEqual(second['data']['recordId'], 'REC-DRINK')
        ledger = self.load_ledger()['requests']
        self.assertEqual(ledger['same_t1']['recordId'], 'REC-FOOD')
        self.assertEqual(ledger['same_t2']['recordId'], 'REC-DRINK')
        self.assertNotEqual(icost_ledger.fingerprint(self.reader.records[0]),
                            icost_ledger.fingerprint(self.reader.records[-1]))

    def test_same_amount_same_time_same_note_but_different_category_still_distinguished(self):
        # Same timestamp, amount and note, different category: the full intent check
        # still separates the second (new) record from the first (already in baseline).
        code, first = self.run_cli(self.record_args('cat_1', note='同一备注', category='餐饮',
                                                    amount='8.00') + ['--confirm'],
                                   opener=self.opener('REC-CAT-FOOD'))
        self.assertEqual((code, first['status']), (0, 'confirmed'), first)
        code, second = self.run_cli(self.record_args('cat_2', note='同一备注', category='零食',
                                                     amount='8.00') + ['--confirm'],
                                    opener=self.opener('REC-CAT-SNACK'))
        self.assertEqual((code, second['status']), (0, 'confirmed'), second)
        self.assertEqual(second['data']['recordId'], 'REC-CAT-SNACK')
        self.assertEqual(self.load_ledger()['requests']['cat_1']['recordId'], 'REC-CAT-FOOD')
        self.assertEqual(self.load_ledger()['requests']['cat_2']['recordId'], 'REC-CAT-SNACK')

    def test_unrelated_concurrent_new_record_is_ignored(self):
        def opener(url):
            self.urls.append(url)
            app_record(self.reader, url, 'REC-UNRELATED-AMOUNT',
                       remark='爆米花', amount='99.99')
            app_record(self.reader, url, 'REC-TARGET')
        code, result = self.run_cli(self.record_args('concurrent_1', note='爆米花', amount='12.50') + ['--confirm'],
                                    opener=opener)
        self.assertEqual((code, result['status']), (0, 'confirmed'), result)
        self.assertEqual(result['data']['recordId'], 'REC-TARGET')

    def test_ambiguous_identical_new_records_are_not_confirmed(self):
        def opener(url):
            self.urls.append(url)
            app_record(self.reader, url, 'REC-DUP-A')
            app_record(self.reader, url, 'REC-DUP-B')
        code, result = self.run_cli(self.record_args('ambiguous_1') + ['--confirm'], opener=opener)
        self.assertEqual((code, result['status'], result['code']), (2, 'pending', 'READBACK_FAILED'), result)
        self.assertEqual(icost.show_operation('ambiguous_1', self.directory)['status'], 'unknown')


class EmbedAndLegacyTests(WatermarkTestBase):
    def test_embed_request_id_flag_restores_marker_behaviour(self):
        args = self.record_args('embed_1', note='爆米花', extra=['--embed-request-id'])
        code, dry = self.run_cli(args)
        self.assertEqual((code, dry['status']), (0, 'dry-run'), dry)
        self.assertEqual(dry['data']['intent']['remark'], 'icost-cli:embed_1\n爆米花')
        params = parse_qs(urlsplit(dry['data']['url']).query)
        self.assertEqual(params['remark'], ['icost-cli:embed_1\n爆米花'])
        code, result = self.run_cli(args + ['--confirm'], opener=self.opener('REC-EMBED'))
        self.assertEqual((code, result['status']), (0, 'confirmed'), result)
        self.assertEqual(self.reader.records[-1]['remark'], 'icost-cli:embed_1\n爆米花')
        code, repeat = self.run_cli(args + ['--confirm'])
        self.assertEqual((code, repeat['status']), (0, 'already-recorded'), repeat)
        self.assertEqual(self.load_ledger()['requests']['embed_1']['recordId'], 'REC-EMBED')

    def test_embed_request_id_without_note_uses_bare_marker(self):
        args = self.record_args('embed_2', note=None, extra=['--embed-request-id'])
        code, dry = self.run_cli(args)
        self.assertEqual((code, dry['status']), (0, 'dry-run'), dry)
        self.assertEqual(dry['data']['intent']['remark'], 'icost-cli:embed_2')
        code, result = self.run_cli(args + ['--confirm'], opener=self.opener('REC-EMBED2'))
        self.assertEqual((code, result['status']), (0, 'confirmed'), result)
        self.assertEqual(self.reader.records[-1]['remark'], 'icost-cli:embed_2')

    def test_legacy_prefixed_record_is_recognised_and_backfilled_without_note_watermark(self):
        legacy = {'id': 'REC-LEGACY', 'bookId': 'book-daily', 'categoryId': 'cat-food',
                  'remark': 'icost-cli:legacy_1\n爆米花', 'amount': '12.50', 'currency': 'CNY',
                  'accountId': None, 'noCount': False, 'noBudget': False, 'type': 0, 'status': 0,
                  'timestamp': (icost.date_epoch('2026-11-03') + 8 * 3600 + 30 * 60) * 1000,
                  'fromAccountId': None, 'toAccountId': None, 'financialContext': {'transferType': 0},
                  'tagKeys': None}
        self.reader.records.append(legacy)
        args = self.record_args('legacy_1')
        code, dry = self.run_cli(args)
        self.assertEqual((code, dry['status']), (0, 'dry-run'), dry)
        self.assertEqual(dry['data']['intent']['remark'], '爆米花')
        self.assertEqual(dry['data']['existingRecordId'], 'REC-LEGACY')
        self.assertFalse(dry['data']['wouldDispatch'])
        code, result = self.run_cli(args + ['--confirm'])
        self.assertEqual((code, result['status']), (0, 'already-recorded'), result)
        self.assertEqual(result['data']['recordId'], 'REC-LEGACY')
        self.assertFalse(result['data']['openedUrl'])
        self.assertEqual(self.urls, [])
        self.assertEqual(self.load_ledger()['requests']['legacy_1']['recordId'], 'REC-LEGACY')
        self.assertEqual(self.reader.records[0]['remark'], 'icost-cli:legacy_1\n爆米花')

    def test_legacy_bare_marker_with_empty_note_is_recognised(self):
        self.reader.records.append({
            'id': 'REC-LEGACY-EMPTY', 'bookId': 'book-daily', 'categoryId': 'cat-food',
            'remark': 'icost-cli:legacy_2', 'amount': '9.90', 'currency': 'CNY',
            'accountId': None, 'noCount': False, 'noBudget': False, 'type': 0, 'status': 0,
            'timestamp': (icost.date_epoch('2026-11-03') + 8 * 3600 + 30 * 60) * 1000,
            'fromAccountId': None, 'toAccountId': None, 'financialContext': {'transferType': 0},
            'tagKeys': None,
        })
        code, result = self.run_cli(self.record_args('legacy_2', note=None, amount='9.90') + ['--confirm'])
        self.assertEqual((code, result['status']), (0, 'already-recorded'), result)
        self.assertEqual(result['data']['recordId'], 'REC-LEGACY-EMPTY')
        self.assertEqual(self.urls, [])

    def test_legacy_marker_with_changed_note_is_a_mismatch(self):
        self.reader.records.append({
            'id': 'REC-LEGACY-OLD', 'bookId': 'book-daily', 'categoryId': 'cat-food',
            'remark': 'icost-cli:legacy_3', 'amount': '12.50', 'currency': 'CNY',
            'accountId': None, 'noCount': False, 'noBudget': False, 'type': 0, 'status': 0,
            'timestamp': (icost.date_epoch('2026-11-03') + 8 * 3600 + 30 * 60) * 1000,
            'fromAccountId': None, 'toAccountId': None, 'financialContext': {'transferType': 0},
            'tagKeys': None,
        })
        code, result = self.run_cli(self.record_args('legacy_3', note='爆米花') + ['--confirm'])
        self.assertEqual((code, result['code']), (1, 'READBACK_MISMATCH'), result)
        self.assertEqual(self.urls, [])


class ReadbackPollingTests(WatermarkTestBase):
    POLL_ENV = {'ICOST_READBACK_TIMEOUT': '2', 'ICOST_READBACK_INTERVAL': '0.005'}

    def test_delayed_app_write_is_confirmed_within_poll_window(self):
        pending = {}
        polls = []

        def base_opener(url):
            self.urls.append(url)
            pending['url'] = url

        def reader(query):
            if query['action'] == 'recordBaseline' and 'url' in pending:
                polls.append(query)
                if len(polls) < 4:
                    # First polls see the pre-dispatch baseline only.
                    response = self.reader(query)
                    response['data'] = {'items': [], 'total': 0}
                    return response
                if 'written' not in pending:
                    pending['written'] = True
                    app_record(self.reader, pending['url'], 'REC-DELAYED')
            return self.reader(query)

        with patch.dict(os.environ, self.POLL_ENV):
            code, result = self.run_cli(self.record_args('poll_delay') + ['--confirm'],
                                        reader=reader, opener=base_opener)
        self.assertEqual((code, result['status']), (0, 'confirmed'), result)
        self.assertEqual(result['data']['recordId'], 'REC-DELAYED')
        self.assertEqual(len(self.urls), 1)
        self.assertGreaterEqual(len(polls), 4)

    def test_transient_snapshot_and_source_errors_are_retried(self):
        state = {'attempt': 0}

        def base_opener(url):
            self.urls.append(url)
            state['url'] = url

        def reader(query):
            if query['action'] == 'recordBaseline' and 'url' in state:
                state['attempt'] += 1
                if state['attempt'] == 1:
                    raise IcostError('SNAPSHOT_CHANGED', 'Source changed during capture; no automatic retry')
                if state['attempt'] == 2:
                    response = self.reader(query)
                    response['meta']['sourceChangedAfterCapture'] = True
                    return response
                if not state.get('written'):
                    state['written'] = True
                    app_record(self.reader, state['url'], 'REC-TRANSIENT')
            return self.reader(query)

        with patch.dict(os.environ, self.POLL_ENV):
            code, result = self.run_cli(self.record_args('poll_transient') + ['--confirm'],
                                        reader=reader, opener=base_opener)
        self.assertEqual((code, result['status']), (0, 'confirmed'), result)
        self.assertEqual(result['data']['recordId'], 'REC-TRANSIENT')
        self.assertGreaterEqual(state['attempt'], 3)

    def test_transient_record_lookup_error_is_retried(self):
        state = {'lookup_failures': 1, 'dispatched': False}

        def base_opener(url):
            self.urls.append(url)
            state['dispatched'] = True
            app_record(self.reader, url, 'REC-LOOKUP')

        def reader(query):
            if query['action'] == 'recordLookup' and state['dispatched'] and state['lookup_failures']:
                state['lookup_failures'] -= 1
                raise IcostError('READER_TIMEOUT', 'Temporary-copy reader timed out')
            return self.reader(query)

        with patch.dict(os.environ, self.POLL_ENV):
            code, result = self.run_cli(self.record_args('poll_lookup') + ['--confirm'],
                                        reader=reader, opener=base_opener)
        self.assertEqual((code, result['status']), (0, 'confirmed'), result)
        self.assertEqual(result['data']['recordId'], 'REC-LOOKUP')

    def test_persistent_read_errors_end_as_readback_failed(self):
        state = {'dispatched': False}

        def base_opener(url):
            self.urls.append(url)
            state['dispatched'] = True

        def reader(query):
            if query['action'] == 'recordBaseline' and state['dispatched']:
                raise IcostError('SNAPSHOT_CHANGED', 'Source changed during capture; no automatic retry')
            return self.reader(query)

        with patch.dict(os.environ, {'ICOST_READBACK_TIMEOUT': '0.03', 'ICOST_READBACK_INTERVAL': '0.005'}):
            code, result = self.run_cli(self.record_args('poll_errors') + ['--confirm'],
                                        reader=reader, opener=base_opener)
        self.assertEqual((code, result['status'], result['code']), (2, 'pending', 'READBACK_FAILED'), result)
        self.assertEqual(icost.show_operation('poll_errors', self.directory)['status'], 'unknown')

    def test_clean_reads_without_record_end_as_readback_pending(self):
        state = {'attempts': 0, 'dispatched': False}

        def opener(url):
            self.urls.append(url)
            state['dispatched'] = True

        def reader(query):
            if query['action'] == 'recordBaseline' and state['dispatched']:
                state['attempts'] += 1
            return self.reader(query)

        with patch.dict(os.environ, {'ICOST_READBACK_TIMEOUT': '0.03', 'ICOST_READBACK_INTERVAL': '0.005'}):
            code, result = self.run_cli(self.record_args('poll_pending') + ['--confirm'],
                                        reader=reader, opener=opener)
        self.assertEqual((code, result['status'], result['code']), (2, 'pending', 'READBACK_PENDING'), result)
        self.assertGreaterEqual(state['attempts'], 2)
        self.assertEqual(icost.show_operation('poll_pending', self.directory)['status'], 'pending')
        code, repeat = self.run_cli(self.record_args('poll_pending') + ['--confirm'])
        self.assertEqual((code, repeat['code']), (2, 'PREVIOUS_ATTEMPT_NOT_RETRIED'), repeat)

    def test_zero_timeout_keeps_single_attempt_semantics(self):
        state = {'attempts': 0, 'dispatched': False}

        def opener(url):
            self.urls.append(url)
            state['dispatched'] = True

        def reader(query):
            if query['action'] == 'recordBaseline' and state['dispatched']:
                state['attempts'] += 1
            return self.reader(query)

        with patch.dict(os.environ, {'ICOST_READBACK_TIMEOUT': '0', 'ICOST_READBACK_INTERVAL': '0'}):
            code, result = self.run_cli(self.record_args('poll_zero') + ['--confirm'],
                                        reader=reader, opener=opener)
        self.assertEqual((code, result['status'], result['code']), (2, 'pending', 'READBACK_PENDING'), result)
        self.assertEqual(state['attempts'], 1)

    def test_mismatched_new_record_fails_fast_and_is_not_retried(self):
        state = {'attempts': 0}

        def base_opener(url):
            self.urls.append(url)
            app_record(self.reader, url, 'REC-WRONG-CATEGORY', categoryId='cat-snack')

        def reader(query):
            if query['action'] == 'recordBaseline' and self.urls:
                state['attempts'] += 1
            return self.reader(query)

        with patch.dict(os.environ, self.POLL_ENV):
            code, result = self.run_cli(self.record_args('poll_mismatch') + ['--confirm'],
                                        reader=reader, opener=base_opener)
        self.assertEqual((code, result['status'], result['code']), (2, 'pending', 'READBACK_FAILED'), result)
        self.assertEqual(state['attempts'], 1)
        self.assertEqual(icost.show_operation('poll_mismatch', self.directory)['status'], 'unknown')


if __name__ == '__main__':
    unittest.main()
