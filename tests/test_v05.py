"""Offline unit tests for v0.5 cross-currency record editing and rate handling.

Covers the real-ledger rates JSON protocol (CNY / account-currency entries),
explicit --rate semantics, iCost currency-table lookup with stale-source warning,
account-balance projection, half-up minor-unit rounding, invalid-rate rejection,
and plan-hash / readback integration through the real CLI.  No live Realm, no
live iCost app, no URL openers.
"""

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

from contextlib import ExitStack, redirect_stdout
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import icost
import icost_realm
import test_v04
from test_v04 import NOW, RealmFixture, split_flags

SAMPLE_ACCOUNT = 'acc-sample'
HKD_ACCOUNT = 'acc-hkd'

TABLE = {'base': 'CNY', 'rates': {'usd': 0.1495, 'hkd': 1.08, 'jpy': 20.5, 'eur': 0.13},
         'sourceModelId': 'cur-model-1', 'sourceTimestamp': 1.0}


class V05Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.realm = root / 'Data' / 'Library' / 'Application Support' / 'default.realm'
        self.realm.parent.mkdir(parents=True)
        self.realm.write_bytes(b'FAKE-REALM-SNAPSHOT')
        (root / 'Data' / 'Documents').mkdir()
        (root / 'Data' / 'Documents' / 'note.txt').write_text('extra tree file')
        self.directory = root / 'state'
        self.writer = root / 'icost-realm-writer'
        self.writer.write_text('#!/bin/sh\nexit 1\n')
        self.writer.chmod(0o755)
        self.fixture = RealmFixture(self.realm)
        self.fixture.currency_rates = json.loads(json.dumps(TABLE))
        self.fixture.accounts.append(self.fixture.account(SAMPLE_ACCOUNT, 'SampleCard', 'CNY', '100', modifyTp=110.0))
        self.fixture.add_record(self.fixture.record(
            'REC-SAMPLE', accountId=SAMPLE_ACCOUNT, amount='12', currency='CNY', rates='{"CNY":{"CNY":1}}', remark='sample'))
        self.fixture.add_record(self.fixture.record(
            'REC-SAMPLE-USD', accountId=SAMPLE_ACCOUNT, amount='12', currency='USD',
            rates='{"CNY":{"USD":0.14184397163120566}}', remark='sample'))
        self.fixture.add_record(self.fixture.record(
            'REC-HKD-CNY', accountId=HKD_ACCOUNT, amount='100', currency='CNY',
            rates='{"CNY":{"CNY":1}}', remark='legacy hkd account record'))
        self.fixture.add_record(self.fixture.record(
            'REC-HKD-USD', accountId=HKD_ACCOUNT, amount='10', currency='USD',
            rates='{"CNY":{"USD":0.1495},"HKD":{"USD":0.13842592592592592}}'))
        self.fixture.add_record(self.fixture.record(
            'REC-DEC', accountId=SAMPLE_ACCOUNT, amount='12.5', currency='CNY', rates='{"CNY":{"CNY":1}}'))
        self.clock = [NOW]
        self.urls = []

    def tearDown(self):
        self.temp.cleanup()

    def run_cli(self, args):
        stack = ExitStack()
        with stack:
            stack.enter_context(patch('icost_realm.realm_source', return_value=self.realm))
            stack.enter_context(patch('icost_realm.writer_path', return_value=self.writer))
            stack.enter_context(patch('icost_realm.app_running', side_effect=lambda: self.fixture.app_running_flag))
            stack.enter_context(patch('icost_realm.quit_app', side_effect=self._fake_quit))
            stack.enter_context(patch('icost_realm.launch_app', side_effect=self._fake_launch))
            stack.enter_context(patch('icost_realm.run_writer', side_effect=self.fixture.fake_writer))
            stack.enter_context(patch('icost_realm.now_ms', side_effect=lambda: self.clock[0]))
            stack.enter_context(patch('icost_realm.time.sleep', return_value=None))
            stack.enter_context(patch('icost.open_url', side_effect=AssertionError('No real opener permitted')))
            with redirect_stdout(io.StringIO()) as output:
                code = icost.main([*args, '--json'], reader=self.fixture,
                                  opener=self.urls.append, directory=self.directory)
        return code, json.loads(output.getvalue())

    def _fake_quit(self):
        self.fixture.quit_called += 1
        self.fixture.app_running_flag = False

    def _fake_launch(self):
        self.fixture.launch_called += 1
        self.fixture.app_running_flag = True

    def confirm(self, args):
        code, dry = self.run_cli([*args, '--dry-run'])
        self.assertEqual(code, 0, dry)
        self.assertEqual(dry['status'], 'dry-run', dry)
        code, result = self.run_cli([*args, '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual(code, 0, result)
        self.assertEqual(result['status'], 'confirmed', result)
        self.assertTrue(result['data']['readbackVerified'])
        self.assertEqual((result['data']['format'], result['data']['schemaVersion']), (23, 25101000101))
        return dry, result

    # ------------------------------------------------------------ rate protocol

    def test_rate_builder_matches_observed_real_ledger_shapes(self):
        table = TABLE
        cases = [
            ('CNY', 'CNY', None, '{"CNY":{"CNY":1}}', False, 'same-currency', 'CNY'),
            ('USD', 'CNY', None, '{"CNY":{"USD":0.1495}}', True, 'icost-currency-table', 'CNY'),
            ('USD', 'USD', None, '{"CNY":{"USD":0.1495},"USD":{"USD":1}}', False, 'icost-currency-table', 'CNY'),
            ('CNY', 'HKD', None, '{"CNY":{"CNY":1},"HKD":{"CNY":0.9259259259259259}}', True, 'icost-currency-table', 'HKD'),
            ('USD', 'HKD', None, '{"CNY":{"USD":0.1495},"HKD":{"USD":0.13842592592592592}}', True, 'icost-currency-table', 'HKD'),
            ('USD', 'CNY', Decimal('7.05'), '{"CNY":{"USD":0.14184397163120566}}', True, 'explicit', 'CNY'),
            ('USD', 'HKD', Decimal('7.82'),
             '{"CNY":{"USD":0.1381074168797954},"HKD":{"USD":0.1278772378516624}}', True, 'explicit', 'HKD'),
            ('CNY', 'HKD', Decimal('1.17'),
             '{"CNY":{"CNY":1},"HKD":{"CNY":0.8547008547008547}}', True, 'explicit', 'HKD'),
            ('USD', None, Decimal('7.05'), '{"CNY":{"USD":0.14184397163120566}}', True, 'explicit', 'CNY'),
            ('USD', None, None, '{"CNY":{"USD":0.1495}}', True, 'icost-currency-table', 'CNY'),
            ('JPY', 'CNY', None, '{"CNY":{"JPY":20.5}}', True, 'icost-currency-table', 'CNY'),
        ]
        for record_currency, account_currency, explicit, rates, required, source, reference in cases:
            with self.subTest(record=record_currency, account=account_currency, explicit=explicit):
                built = icost_realm._build_cross_currency_rates(
                    record_currency, account_currency, table, explicit, now=NOW)
                self.assertEqual(built['ratesJson'], rates)
                self.assertEqual((built['required'], built['source'], built['referenceCurrency']),
                                 (required, source, reference))
                # JSON structure: CNY first, then the non-CNY account currency when relevant.
                parsed = json.loads(built['ratesJson'])
                self.assertEqual(list(parsed), ['CNY'] + ([account_currency] if account_currency not in (None, 'CNY') else []))
                self.assertIn(record_currency, parsed['CNY'])
                # Round-trip: parsing the stored JSON number and formatting it again is stable.
                value = parsed['CNY'][record_currency]
                token = icost_realm._format_rate_number(Decimal(repr(float(value))))
                self.assertEqual(icost_realm._format_rate_number(Decimal(token)), token)

    def test_currency_change_to_usd_on_cny_account_with_explicit_rate(self):
        code, dry = self.run_cli(['record', 'edit', 'REC-SAMPLE', '--currency', 'USD', '--rate', '7.05'])
        self.assertEqual(code, 0, dry)
        self.assertEqual(dry['status'], 'dry-run')
        data = dry['data']
        after = data['after']
        self.assertEqual((after['currency'], after['rates'], after['accountId'], after['amount']),
                         ('USD', '{"CNY":{"USD":0.14184397163120566}}', SAMPLE_ACCOUNT, '12'))
        self.assertEqual(data['changes'], [
            {'field': 'currency', 'from': 'CNY', 'to': 'USD'},
            {'field': 'rates', 'from': '{"CNY":{"CNY":1}}', 'to': '{"CNY":{"USD":0.14184397163120566}}'},
        ])
        rate = data['exchangeRate']
        self.assertEqual((rate['required'], rate['recordCurrency'], rate['accountCurrency'],
                          rate['referenceCurrency'], rate['source']),
                         (True, 'USD', 'CNY', 'CNY', 'explicit'))
        self.assertEqual((rate['display'], rate['rate'], rate['ratesPath'], rate['ratesValue']),
                         ('1 USD = 7.05 CNY', '7.05', 'CNY.USD', '0.14184397163120566'))
        self.assertIsNone(rate['currencyTable'])
        conv = rate['conversion']
        self.assertEqual((conv['recordAmount'], conv['accountAmount'], conv['accountCurrency'],
                          conv['minorUnits'], conv['rounding'], conv['rateSource']),
                         ('12', '84.6', 'CNY', 2, 'ROUND_HALF_EVEN', 'record-rates'))
        self.assertEqual(len(data['accountImpact']), 1)
        impact = data['accountImpact'][0]
        self.assertEqual((impact['role'], impact['accountId'], impact['account'], impact['currency'],
                          impact['rawPriceBefore'], impact['recordContributionBefore'],
                          impact['recordContributionAfter'], impact['delta'], impact['projectedRawPrice'],
                          impact['projected']),
                         ('same', SAMPLE_ACCOUNT, 'SampleCard', 'CNY', '100', '-12', '-84.6', '-72.6', '27.4', True))
        self.assertTrue(any('1 USD = 7.05 CNY' in w for w in data['warnings']))
        self.assertTrue(any('no automatic FX settlement' in w for w in data['warnings']))
        self.assertTrue(data['openedUrl'] is False)
        self.assertEqual(self.fixture.writer_calls, [])
        self.assertFalse(self.directory.exists())

        # Confirm: plan-hash bound to the rate; writer gets currency+rates; readback verified.
        code, result = self.run_cli(['record', 'edit', 'REC-SAMPLE', '--currency', 'USD', '--rate', '7.05',
                                     '--plan-hash', data['planHash'], '--confirm'])
        self.assertEqual(code, 0, result)
        self.assertEqual(result['status'], 'confirmed')
        self.assertTrue(result['data']['readbackVerified'])
        self.assertEqual(result['data']['exchangeRate'], rate)
        sets, expects = split_flags(self.fixture.writer_calls[0])
        self.assertEqual((sets['currency'], sets['rates'], expects['currency'], expects['rates']),
                         ('USD', '{"CNY":{"USD":0.14184397163120566}}', 'CNY', '{"CNY":{"CNY":1}}'))
        rec = self.fixture.records['REC-SAMPLE']
        self.assertEqual((rec['currency'], rec['rates'], rec['amount'], rec['syncStatus'], rec['modifyTp']),
                         ('USD', '{"CNY":{"USD":0.14184397163120566}}', '12', 0, NOW))
        # Direct Realm write never edits the cached account balance.
        self.assertEqual(self.fixture.account_by_id(SAMPLE_ACCOUNT)['rawPrice'], '100')

    def test_currency_change_to_usd_uses_stale_table_with_warning(self):
        code, dry = self.run_cli(['record', 'edit', 'REC-SAMPLE', '--currency', 'USD'])
        self.assertEqual(code, 0, dry)
        data = dry['data']
        self.assertEqual(data['after']['rates'], '{"CNY":{"USD":0.1495}}')
        rate = data['exchangeRate']
        self.assertEqual((rate['required'], rate['source'], rate['display'], rate['rate'], rate['ratesValue']),
                         (True, 'icost-currency-table', '1 USD = 6.688963210702341 CNY', '6.688963210702341', '0.1495'))
        self.assertEqual((rate['currencyTable']['sourceModelId'], rate['currencyTable']['stale']),
                         ('cur-model-1', True))
        self.assertEqual(rate['conversion']['accountAmount'], '80.27')
        impact = data['accountImpact'][0]
        self.assertEqual((impact['recordContributionBefore'], impact['recordContributionAfter'],
                          impact['delta'], impact['projectedRawPrice']),
                         ('-12', '-80.27', '-68.27', '31.73'))
        self.assertTrue(any('currency table is' in w and 'days old' in w for w in data['warnings']))
        self.assertTrue(any('1 USD = 6.688963210702341 CNY' in w for w in data['warnings']))

    def test_update_rate_and_switch_back_to_cny_on_existing_cross_currency_record(self):
        code, dry = self.run_cli(['record', 'edit', 'REC-SAMPLE-USD', '--rate', '7.2'])
        self.assertEqual(code, 0, dry)
        data = dry['data']
        self.assertEqual(data['changes'], [
            {'field': 'rates', 'from': '{"CNY":{"USD":0.14184397163120566}}',
             'to': '{"CNY":{"USD":0.1388888888888889}}'}])
        self.assertEqual(data['after']['currency'], 'USD')
        self.assertEqual(data['after']['amount'], '12')
        self.assertEqual((data['exchangeRate']['source'], data['exchangeRate']['display'],
                          data['exchangeRate']['rate']),
                         ('explicit', '1 USD = 7.2 CNY', '7.2'))
        impact = data['accountImpact'][0]
        self.assertEqual((impact['recordContributionBefore'], impact['recordContributionAfter'],
                          impact['delta'], impact['projectedRawPrice']),
                         ('-84.6', '-86.4', '-1.8', '98.2'))
        _dry, result = self.confirm(['record', 'edit', 'REC-SAMPLE-USD', '--rate', '7.2'])
        self.assertEqual(result['data']['readback']['record']['rates'], '{"CNY":{"USD":0.1388888888888889}}')
        # Same rate again is a no-op.
        code, again = self.run_cli(['record', 'edit', 'REC-SAMPLE-USD', '--rate', '7.2'])
        self.assertEqual((code, again['code']), (1, 'NO_CHANGE'))
        # Switching back to CNY drops the cross-currency entry and raises the account balance.
        code, back = self.run_cli(['record', 'edit', 'REC-SAMPLE-USD', '--currency', 'CNY'])
        self.assertEqual(code, 0, back)
        back_impact = back['data']['accountImpact'][0]
        self.assertEqual((back['data']['after']['rates'], back['data']['exchangeRate']['required'],
                          back['data']['exchangeRate']['source']),
                         ('{"CNY":{"CNY":1}}', False, 'same-currency'))
        self.assertEqual((back_impact['recordContributionBefore'], back_impact['recordContributionAfter'],
                          back_impact['delta'], back_impact['projectedRawPrice']),
                         ('-86.4', '-12', '74.4', '174.4'))
        _dry, result = self.confirm(['record', 'edit', 'REC-SAMPLE-USD', '--currency', 'CNY'])
        self.assertEqual((result['data']['after']['currency'], result['data']['after']['rates']),
                         ('CNY', '{"CNY":{"CNY":1}}'))

    def test_invalid_and_non_applicable_rates_are_rejected(self):
        rec_before = json.loads(json.dumps(self.fixture.records['REC-SAMPLE-USD']))
        for bad in ('0', '0.0', '-7.05', 'NaN', 'nan', 'Infinity', 'inf', '1e3', '7,05', 'abc', '',
                    '10000000000', '0.0000000001'):
            with self.subTest(rate=bad):
                code, result = self.run_cli(['record', 'edit', 'REC-SAMPLE-USD', '--rate', bad])
                self.assertEqual((code, result['code']), (1, 'INVALID_RATE'), result)
        for args in (['record', 'edit', 'REC-SAMPLE', '--rate', '7.05'],
                     ['record', 'edit', 'REC-SAMPLE', '--clear-account', '--rate', '7.05'],
                     ['record', 'edit', 'REC-USD', '--rate', '7.05'],
                     ['record', 'edit', 'REC1', '--currency', 'USD', '--account', 'acc-usd', '--rate', '7.05']):
            with self.subTest(args=args):
                code, result = self.run_cli(args)
                self.assertEqual((code, result['code']), (1, 'RATE_NOT_APPLICABLE'), result)
        self.assertEqual(self.fixture.records['REC-SAMPLE-USD'], rec_before)
        self.assertEqual(self.fixture.writer_calls, [])
        self.assertFalse(self.directory.exists())

    def test_rate_on_non_cny_account_builds_account_and_cny_quotes(self):
        # Explicit rate: 1 USD = 7.82 HKD on an HKD account; CNY quote comes from the table's CNY->HKD.
        code, dry = self.run_cli(['record', 'edit', 'REC-HKD-CNY', '--currency', 'USD', '--rate', '7.82'])
        self.assertEqual(code, 0, dry)
        data = dry['data']
        self.assertEqual((data['after']['currency'], data['after']['rates'], data['after']['accountId']),
                         ('USD', '{"CNY":{"USD":0.1381074168797954},"HKD":{"USD":0.1278772378516624}}', HKD_ACCOUNT))
        rate = data['exchangeRate']
        self.assertEqual((rate['required'], rate['referenceCurrency'], rate['source'], rate['display'],
                          rate['ratesPath'], rate['ratesValue']),
                         (True, 'HKD', 'explicit', '1 USD = 7.82 HKD', 'HKD.USD', '0.1278772378516624'))
        self.assertEqual(rate['currencyTable']['sourceModelId'], 'cur-model-1')
        self.assertEqual(rate['conversion']['accountAmount'], '782')
        impact = data['accountImpact'][0]
        self.assertEqual((impact['accountId'], impact['currency'], impact['rawPriceBefore'],
                          impact['recordContributionBefore'], impact['recordContributionAfter'],
                          impact['delta'], impact['projectedRawPrice']),
                         (HKD_ACCOUNT, 'HKD', '7', '-108', '-782', '-674', '-667'))
        # Table-only cross-currency on the same HKD account: 1 USD = 0.1495/1.08 HKD.
        code, dry = self.run_cli(['record', 'edit', 'REC-HKD-CNY', '--currency', 'USD'])
        self.assertEqual(code, 0, dry)
        data = dry['data']
        self.assertEqual(data['after']['rates'],
                         '{"CNY":{"USD":0.1495},"HKD":{"USD":0.13842592592592592}}')
        self.assertEqual((data['exchangeRate']['source'], data['exchangeRate']['display'],
                          data['exchangeRate']['conversion']['accountAmount']),
                         ('icost-currency-table', '1 USD = 7.224080267558528 HKD', '722.41'))

    def test_account_change_reports_old_and_new_account_impacts(self):
        code, dry = self.run_cli(['record', 'edit', 'REC1', '--account', 'acc-cny2'])
        self.assertEqual(code, 0, dry)
        impacts = dry['data']['accountImpact']
        self.assertEqual([entry['role'] for entry in impacts], ['old', 'new'])
        old, new = impacts
        self.assertEqual((old['accountId'], old['rawPriceBefore'], old['recordContributionBefore'],
                          old['recordContributionAfter'], old['delta'], old['projectedRawPrice']),
                         ('acc-cny', '0', '-12', '0', '12', '12'))
        self.assertEqual((new['accountId'], new['rawPriceBefore'], new['recordContributionBefore'],
                          new['recordContributionAfter'], new['delta'], new['projectedRawPrice']),
                         ('acc-cny2', '5.25', '0', '-12', '-12', '-6.75'))
        self.assertIsNone(old['conversionAfter'])
        self.assertIsNone(new['conversionBefore'])
        self.assertEqual(dry['data']['exchangeRate']['source'], 'same-currency')
        self.assertFalse(dry['data']['exchangeRate']['required'])

    def test_legacy_cross_currency_rates_fallback_and_unavailable_preview(self):
        # REC-HKD-CNY (CNY 100 on HKD account) has legacy rates {"CNY":{"CNY":1}} with no HKD entry.
        code, dry = self.run_cli(['record', 'edit', 'REC-HKD-CNY', '--amount', '120'])
        self.assertEqual(code, 0, dry)
        data = dry['data']
        self.assertEqual(data['after']['rates'], '{"CNY":{"CNY":1}}')  # unchanged snapshot
        rate = data['exchangeRate']
        self.assertEqual((rate['source'], rate['ratesValue'], rate['conversion']['rateSource'],
                          rate['conversion']['accountAmount']),
                         ('currency-table-fallback', '0.9259259259259259', 'currency-table-fallback', '129.6'))
        self.assertTrue(any('fell back to the iCost CNY currency table' in w for w in data['warnings']))
        # Without a table the preview cannot project the account balance, but the edit is still possible.
        self.fixture.currency_rates = None
        code, dry = self.run_cli(['record', 'edit', 'REC-HKD-CNY', '--amount', '120'])
        self.assertEqual(code, 0, dry)
        data = dry['data']
        self.assertEqual((data['exchangeRate']['source'], data['exchangeRate']['display'],
                          data['exchangeRate']['conversion']),
                         ('unavailable', None, None))
        impact = data['accountImpact'][0]
        self.assertIsNone(impact['recordContributionBefore'])
        self.assertIsNone(impact['projectedRawPrice'])
        self.assertFalse(impact['projected'])
        self.assertTrue(any('could not be determined' in w for w in data['warnings']))
        self.assertTrue(any('Projected account balance is unavailable' in w for w in data['warnings']))

    def test_currency_change_validates_existing_amount_precision(self):
        code, result = self.run_cli(['record', 'edit', 'REC-DEC', '--currency', 'JPY'])
        self.assertEqual((code, result['code']), (1, 'INVALID_AMOUNT'), result)
        code, dry = self.run_cli(['record', 'edit', 'REC-DEC', '--currency', 'JPY', '--amount', '13'])
        self.assertEqual(code, 0, dry)
        data = dry['data']
        self.assertEqual((data['after']['amount'], data['after']['rates'], data['after']['currency']),
                         ('13', '{"CNY":{"JPY":20.5}}', 'JPY'))
        self.assertEqual(data['exchangeRate']['conversion']['accountAmount'], '0.63')  # 13 / 20.5

    def test_plan_hash_binds_the_rate_and_missing_table_blocks_without_rate(self):
        code, dry_a = self.run_cli(['record', 'edit', 'REC-SAMPLE', '--currency', 'USD', '--rate', '7.05'])
        self.assertEqual(code, 0, dry_a)
        code, dry_b = self.run_cli(['record', 'edit', 'REC-SAMPLE', '--currency', 'USD', '--rate', '7.2'])
        self.assertEqual(code, 0, dry_b)
        self.assertNotEqual(dry_a['data']['planHash'], dry_b['data']['planHash'])
        code, result = self.run_cli(['record', 'edit', 'REC-SAMPLE', '--currency', 'USD', '--rate', '7.05',
                                     '--plan-hash', dry_b['data']['planHash'], '--confirm'])
        self.assertEqual((code, result['code']), (1, 'PLAN_CHANGED'))
        self.assertEqual(self.fixture.writer_calls, [])
        # Without --rate and without the currency table a foreign currency change is refused.
        self.fixture.currency_rates = None
        code, result = self.run_cli(['record', 'edit', 'REC-SAMPLE', '--currency', 'USD'])
        self.assertEqual((code, result['code']), (1, 'UNSUPPORTED_CURRENCY'))
        code, result = self.run_cli(['record', 'edit', 'REC-SAMPLE', '--currency', 'EUR', '--rate', '7.8'])
        self.assertEqual(code, 0, result)  # explicit rate works on a CNY account without the table

    def test_move_cross_currency_record_to_same_currency_account_rewrites_rates(self):
        # REC-HKD-CNY is CNY 100 on an HKD account; move it to a CNY account: rates become CNY->CNY only.
        code, dry = self.run_cli(['record', 'edit', 'REC-HKD-CNY', '--account', 'acc-cny2'])
        self.assertEqual(code, 0, dry)
        data = dry['data']
        self.assertEqual((data['after']['accountId'], data['after']['currency'], data['after']['rates']),
                         ('acc-cny2', 'CNY', '{"CNY":{"CNY":1}}'))
        self.assertFalse(data['exchangeRate']['required'])
        impacts = {entry['role']: entry for entry in data['accountImpact']}
        self.assertEqual((impacts['old']['accountId'], impacts['old']['recordContributionBefore'],
                          impacts['old']['recordContributionAfter']),
                         (HKD_ACCOUNT, '-108', '0'))
        self.assertEqual((impacts['new']['accountId'], impacts['new']['recordContributionBefore'],
                          impacts['new']['recordContributionAfter']),
                         ('acc-cny2', '0', '-100'))

    def test_account_conversion_rounds_half_even_at_minor_units(self):
        # Live iCost probes: 0.01 USD at CNY->USD 2 -> 0.005 CNY -> 0.00;
        # 0.03 -> 0.015 -> 0.02; 0.05 -> 0.025 -> 0.02 (banker's rounding).
        rates = '{"CNY":{"USD":2}}'
        cases = [('0.01', '0'), ('0.02', '0.01'), ('0.03', '0.02'), ('0.05', '0.02'),
                 ('0.07', '0.04'), ('0.01', '0')]
        for amount, expected in cases:
            with self.subTest(amount=amount):
                conv = icost_realm._convert_amount(amount, 'USD', 'CNY', rates, None)
                self.assertEqual((conv['accountAmount'], conv['rounding']), (expected, 'ROUND_HALF_EVEN'))
        # Explicit 7.05 rate: 0.01 USD -> 0.0705 CNY -> 0.07 (live verified -0.07).
        conv = icost_realm._convert_amount('0.01', 'USD', 'CNY', '{"CNY":{"USD":0.14184397163120566}}', None)
        self.assertEqual(conv['accountAmount'], '0.07')

    def test_doctor_advertises_v05_rate_policy(self):
        code, result = self.run_cli(['doctor'])
        self.assertEqual(code, 0)
        realm = result['data']['writePolicy']['directRealmWrites']
        cap = realm['capabilities']['record edit']
        self.assertIn('--rate', cap['fields'])
        self.assertEqual(realm['ratePolicy']['explicitRate'],
                         '--rate NUM means 1 unit of record currency = NUM units of account currency (or CNY when no account is bound)')
        self.assertIn('crossCurrency', cap)
        self.assertIn('ROUND_HALF_EVEN', realm['ratePolicy']['accountConversion'])
        self.assertNotIn('fx', result['data']['writePolicy']['unsupported'])


if __name__ == '__main__':
    unittest.main()
