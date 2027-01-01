"""Offline original-currency and account regressions; no live URLs or financial data."""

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
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import icost
from icost_currencies import CURRENCY_DIGITS, currency_code
from icost_importer import COLUMNS, parse_csv
from icost_reader import IcostError
from test_icost import options
from test_v02 import catalog


def setUpModule():
    global block
    block = patch('icost.open_url', side_effect=AssertionError('No real opener permitted'))
    block.start()


def tearDownModule(): block.stop()


class V03Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name) / 'no-state-unless-confirmed'
        self.file = Path(self.temp.name) / 'multi.csv'
        self.reader = catalog()
        self.urls = []
        for code in ('USD', 'JPY', 'KWD'):
            for suffix in ('a', 'b'):
                self.reader.accounts.append(dict(id=f'{code}-{suffix}', title=f'{code} account {suffix}', currency=code,
                                                status=1, hidden=False, archived=False, noUsedToRecord=False,
                                                preferBookKey=None, rawPrice='123.4500'))

    def tearDown(self): self.temp.cleanup()

    def opts(self, **changes):
        return options(**dict(dict(book='offline-book', category='offline-expense', type='expense',
                                   account=None, from_account=None, to_account=None, date=None, time=None,
                                   no_count=False, no_budget=False), **changes))

    def run_cli(self, args, opener=None):
        with redirect_stdout(io.StringIO()) as output:
            code = icost.main([*args, '--json'], reader=self.reader, opener=opener or self.urls.append,
                              directory=self.directory)
        return code, json.loads(output.getvalue())

    def write_csv(self, rows):
        with self.file.open('w', encoding='utf-8', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=COLUMNS)
            writer.writeheader()
            writer.writerows(rows)

    def test_currency_catalog_is_app_supported_and_uses_iso_not_cldr_display_precision(self):
        self.assertEqual(len(CURRENCY_DIGITS), 106)
        self.assertEqual({code: CURRENCY_DIGITS[code] for code in ('CNY', 'USD', 'JPY', 'KWD', 'IQD', 'MMK', 'AFN', 'MGA')},
                         {'CNY': 2, 'USD': 2, 'JPY': 0, 'KWD': 3, 'IQD': 3, 'MMK': 2, 'AFN': 2, 'MGA': 2})
        for code in ('ZZZ', 'BTC', '', ' USD', 'ıqd', None):
            with self.subTest(code=code), self.assertRaises(IcostError): currency_code(code)
        self.assertEqual(currency_code('usd'), 'USD')

    def test_every_currency_accepts_its_exact_minor_unit_without_float_rounding(self):
        for code, digits in CURRENCY_DIGITS.items():
            raw = '1' if digits == 0 else '0.' + '0' * (digits - 1) + '1'
            with self.subTest(code=code):
                self.assertEqual(icost.amount_text(raw, code), raw)
        for raw, code, expected in [('100.00', 'JPY', '100'), ('1.2300', 'USD', '1.23'),
                                    ('1.234', 'KWD', '1.234'), ('1', 'IQD', '1.000'),
                                    ('123456789012345678901234567890.001', 'KWD', '123456789012345678901234567890.001')]:
            self.assertEqual(icost.amount_text(raw, code), expected)
        for raw, code in [('1.01', 'JPY'), ('0.001', 'USD'), ('1.2345', 'KWD'), ('1e2', 'USD'),
                          ('NaN', 'JPY'), ('0', 'KWD'), ('-1', 'USD')]:
            with self.subTest(raw=raw, code=code), self.assertRaises(IcostError): icost.amount_text(raw, code)

    def test_currency_list_does_not_access_database_state_or_opener(self):
        code, result = self.run_cli(['currencies', 'list'])
        self.assertEqual((code, len(result['data']['items'])), (0, 106))
        self.assertFalse(result['meta']['liveCurrencySettings'])
        self.assertEqual(self.reader.calls, [])
        self.assertFalse(self.directory.exists())
        self.assertEqual(self.urls, [])

    def test_expense_income_keep_original_currency_and_exact_amount(self):
        for code, amount in [('USD', '1.23'), ('HKD', '2.50'), ('EUR', '3.10'), ('JPY', '100.00'), ('KWD', '1.234')]:
            for kind, category in [('expense', 'offline-expense'), ('income', 'offline-income')]:
                opts = self.opts(currency=code.lower(), amount=amount, type=kind, category=category,
                                 account=f'{code}-a' if code in ('USD', 'JPY', 'KWD') else None,
                                 request_id=f'{kind}_{code}')
                intent, url = icost.prepare(opts, self.reader.context('x'))
                self.assertEqual(intent['currency'], code)
                self.assertEqual(parse_qs(urlsplit(url).query)['currency'], [code])
                self.assertEqual(intent['amount'], icost.amount_text(amount, code))
                def save(url):
                    self.urls.append(url)
                    self.reader.records.append(self.reader.saved_row(opts, id=opts.request_id))
                self.assertEqual(icost.submit(opts, self.reader, save, self.directory)['status'], 'confirmed')
                self.assertEqual(icost.submit(opts, self.reader, save, self.directory)['status'], 'already-recorded')
        self.assertEqual(len(self.urls), 10)

    def test_same_currency_transfer_supports_zero_and_three_fractional_units(self):
        for code, amount in [('USD', '2.50'), ('JPY', '100'), ('KWD', '1.234')]:
            opts = self.opts(type='transfer', category=None, currency=code, amount=amount,
                             from_account=f'{code}-a', to_account=f'{code}-b', request_id=f'transfer_{code}',
                             date='2026-11-03', time='21:02')
            intent, url = icost.prepare(opts, self.reader.context('x'))
            self.assertEqual((intent['currency'], intent['amount']), (code, amount))
            self.assertEqual(parse_qs(urlsplit(url).query)['fee'], ['0'])
            def save(url):
                self.urls.append(url)
                self.reader.records.append(self.reader.saved_row(opts, id=opts.request_id))
            self.assertEqual(icost.submit(opts, self.reader, save, self.directory)['status'], 'confirmed')
        self.assertEqual(len(self.urls), 3)

    def test_cross_currency_binding_and_transfer_are_rejected_before_dispatch(self):
        for opts in [self.opts(currency='USD', account='cash'), self.opts(currency='CNY', account='USD-a'),
                     self.opts(type='transfer', category=None, currency='USD', from_account='USD-a', to_account='JPY-a',
                               date='2026-11-03', time='21:02')]:
            with self.assertRaises(IcostError) as error:
                icost.submit(opts, self.reader, self.urls.append, self.directory)
            self.assertEqual(error.exception.code, 'ACCOUNT_CURRENCY_MISMATCH')
        self.assertEqual(self.urls, [])

    def test_account_status_is_one_and_zero_is_not_accepted_as_active(self):
        opts = self.opts(account='cash')
        self.assertEqual(icost.prepare(opts, self.reader.context('x'))[0]['accountId'], 'cash')
        self.reader.accounts[0]['status'] = 0
        with self.assertRaises(IcostError): icost.prepare(opts, self.reader.context('x'))
        result = self.run_cli(['accounts', 'list'])[1]['data']['items']
        self.assertNotIn('cash', [item['id'] for item in result])
        self.assertIn('cash', [item['id'] for item in self.run_cli(['accounts', 'list', '--all'])[1]['data']['items']])

    def test_account_preferred_book_is_exact_comma_separated_scope_not_substring(self):
        for scope in (None, '', 'offline-book', 'other,offline-book'):
            self.reader.accounts[0]['preferBookKey'] = scope
            self.assertEqual(icost.prepare(self.opts(account='cash'), self.reader.context('x'))[0]['accountId'], 'cash')
        for scope in ('other', 'offline-book-longer', 'default', ['offline-book']):
            self.reader.accounts[0]['preferBookKey'] = scope
            with self.assertRaises(IcostError) as error:
                icost.prepare(self.opts(account='cash'), self.reader.context('x'))
            self.assertEqual(error.exception.code, 'ACCOUNT_BOOK_MISMATCH')
        del self.reader.accounts[0]['preferBookKey']
        with self.assertRaises(IcostError) as error: icost.prepare(self.opts(account='cash'), self.reader.context('x'))
        self.assertEqual(error.exception.code, 'ACCOUNT_SCOPE_UNKNOWN')

    def test_account_show_can_inspect_archived_hidden_and_unknown_states_without_reactivation(self):
        row = self.reader.accounts[-1]
        row.update(hidden=True, archived=True, status=7)
        code, result = self.run_cli(['accounts', 'show', row['id']])
        self.assertEqual(code, 0)
        self.assertEqual(result['data']['item'], row)
        self.assertEqual(result['meta']['balanceVerification'], 'unverified')
        self.assertNotIn(row['id'], [a['id'] for a in self.run_cli(['accounts', 'list'])[1]['data']['items']])
        self.assertFalse(self.directory.exists())
        self.assertEqual(self.urls, [])

    def test_account_currency_filter_keeps_raw_balance_text_and_show_by_stable_id(self):
        code, result = self.run_cli(['accounts', 'list', '--currency', 'usd'])
        self.assertEqual(code, 0)
        self.assertEqual([row['id'] for row in result['data']['items']], ['USD-a', 'USD-b'])
        self.assertEqual(result['data']['items'][0]['rawPrice'], '123.4500')
        self.assertEqual(self.run_cli(['accounts', 'show', 'USD-a'])[1]['data']['item']['currency'], 'USD')
        self.reader.accounts[-1]['title'] = self.reader.accounts[-2]['title']
        self.assertEqual(self.run_cli(['accounts', 'show', self.reader.accounts[-1]['title']])[1]['code'], 'AMBIGUOUS')
        self.assertEqual(self.run_cli(['accounts', 'show', self.reader.accounts[-1]['id']])[0], 0)

    def test_account_and_record_filters_validate_currency_before_capture(self):
        for args in [['accounts', 'list', '--currency', 'ZZZ'],
                     ['records', 'list', '--book', 'offline-book', '--currency', 'ZZZ']]:
            self.assertEqual(self.run_cli(args)[1]['code'], 'UNSUPPORTED_CURRENCY')
        self.assertEqual(self.reader.calls, [])

    def test_record_currency_filter_does_not_merge_or_reformat_historical_amounts(self):
        for code in ('USD', 'JPY'):
            self.reader.records.append(self.reader.saved_row(self.opts(currency=code, amount='100', request_id=code),
                                                             id=code, amount='100.000000'))
        code, result = self.run_cli(['records', 'list', '--book', 'offline-book', '--currency', 'usd'])
        self.assertEqual((code, result['data']['total']), (0, 1))
        self.assertEqual(result['data']['items'][0]['amount'], '100.000000')
        self.assertEqual(self.reader.calls[-1]['currency'], 'USD')

    def test_existing_marker_in_wrong_currency_never_confirms(self):
        opts = self.opts(currency='USD', account='USD-a')
        self.reader.records.append(self.reader.saved_row(opts, currency='CNY'))
        with self.assertRaises(IcostError) as error: icost.submit(opts, self.reader, self.urls.append, self.directory)
        self.assertEqual(error.exception.code, 'READBACK_MISMATCH')
        self.assertEqual(self.urls, [])

    def test_unknown_original_currency_request_is_not_retried_or_reinterpreted(self):
        opts = self.opts(currency='USD')
        self.assertEqual(icost.submit(opts, self.reader, self.urls.append, self.directory)['status'], 'pending')
        self.assertEqual(icost.submit(opts, self.reader, self.urls.append, self.directory)['code'], 'PREVIOUS_ATTEMPT_NOT_RETRIED')
        with self.assertRaises(IcostError) as error:
            icost.submit(self.opts(currency='EUR'), self.reader, self.urls.append, self.directory)
        self.assertEqual(error.exception.code, 'REQUEST_ID_INTENT_MISMATCH')
        self.reader.records.append(self.reader.saved_row(opts))
        self.assertEqual(icost.submit(opts, self.reader, self.urls.append, self.directory)['status'], 'already-recorded')
        self.assertEqual(len(self.urls), 1)

    def test_mixed_currency_csv_previews_confirms_and_deduplicates_without_fx(self):
        self.write_csv([
            dict(type='expense', book='offline-book', category='offline-expense', currency='USD', amount='1.23',
                 date='2026-11-03', account='USD-a'),
            dict(type='income', book='offline-book', category='offline-income', currency='JPY', amount='100.00', date='2026-11-03'),
            dict(type='transfer', book='offline-book', currency='KWD', amount='1.234', date='2026-11-03',
                 from_account='KWD-a', to_account='KWD-b'),
        ])
        args = ['records', 'import', '--file', str(self.file), '--batch-id', 'multi']
        code, preview = self.run_cli(args)
        self.assertEqual(code, 0)
        self.assertEqual([p['intent']['currency'] for p in preview['data']['rows']], ['USD', 'JPY', 'KWD'])
        self.assertFalse(self.directory.exists())
        rows, _ = parse_csv(self.file, 'multi')
        def save(url):
            self.urls.append(url)
            identity = parse_qs(urlsplit(url).query)['remark'][0].split('\n')[0].split(':', 1)[1]
            row = next(r for r in rows if r.request_id == identity)
            self.reader.records.append(self.reader.saved_row(row, id=identity))
        confirmed = [*args, '--confirm', '--plan-hash', preview['data']['planHash']]
        self.assertEqual(self.run_cli(confirmed, opener=save)[1]['status'], 'confirmed')
        self.assertEqual(self.run_cli(confirmed, opener=save)[1]['status'], 'already-recorded')
        self.assertEqual(len(self.urls), 3)

    def test_invalid_precision_in_last_csv_row_blocks_entire_batch(self):
        self.write_csv([
            dict(type='expense', book='offline-book', category='offline-expense', currency='USD', amount='1.23', date='2026-11-03'),
            dict(type='income', book='offline-book', category='offline-income', currency='JPY', amount='0.01', date='2026-11-03'),
        ])
        code, result = self.run_cli(['records', 'import', '--file', str(self.file), '--batch-id', 'invalid'])
        self.assertEqual((code, result['code']), (1, 'CSV_ROW_INVALID'))
        self.assertFalse(self.directory.exists())
        self.assertEqual(self.urls, [])

    def test_v03_live_acceptance_driver_is_exercisable_entirely_offline(self):
        import accept_readonly
        import accept_v03_readonly
        self.reader.categories[0]['id'] = icost.TEST_ID + '0software'
        self.reader.records = [self.reader.saved_row(id=accept_readonly.EXPECTED_RECORD, timestamp=1793638005026.212)]
        result = accept_v03_readonly.verify(reader=self.reader)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['data']['writeRequestsDispatched'], 0)
        self.assertFalse(result['data']['accountWritesImplemented'])
        self.assertEqual(result['data']['currencies'], ['CNY', 'JPY', 'KWD', 'USD'])
        self.assertEqual(result['data']['mixedCurrencyCsvPreviewRows'], 12)
        self.assertEqual(len(self.reader.records), 1)
        self.assertFalse(self.directory.exists())

    def test_no_fake_account_mutators_are_advertised_or_dispatchable(self):
        code, doctor = self.run_cli(['doctor'])
        self.assertEqual(code, 0)
        self.assertEqual(len(doctor['data']['writePolicy']['supportedCurrencies']), 106)
        self.assertFalse(doctor['data']['writePolicy']['accountManagement']['write'])
        for action in ('create', 'edit', 'archive', 'delete', 'adjust-balance'):
            self.assertEqual(self.run_cli(['accounts', action])[1]['code'], 'INVALID_ARGUMENTS')
        self.assertEqual(self.urls, [])
        self.assertFalse(self.directory.exists())

    def test_protected_test_book_remains_cny_and_account_free(self):
        for change in [dict(currency='USD'), dict(currency='JPY', amount='1'), dict(account='cash')]:
            with self.assertRaises(IcostError):
                icost.prepare(self.opts(book=icost.TEST_ID, category='category-1', **change), self.reader.context('x'))


if __name__ == '__main__': unittest.main()
