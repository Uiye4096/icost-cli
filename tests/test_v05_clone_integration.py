"""Opt-in isolated-clone integration test for v0.5 cross-currency edits.

Runs only when ICOST_CLONE_REALM points at a COPY of an iCost default.realm
(never the live container file).  The test copies that file into a temporary
Data/Library/"Application Support"/default.realm layout and exercises the real
CLI, the real bin/icost-realm-writer and fresh hash-verified snapshot readback:
CNY account record -> USD with explicit --rate -> back to CNY -> USD with the
iCost CNY currency table -> rate update --rate 7.2 -> back to CNY.  It never
quits or launches the iCost app.

Example:
  ICOST_CLONE_REALM=/path/to/isolated/Data/Library/'Application Support'/default.realm \
      python3 -m unittest tests/test_v05_clone_integration.py
"""

import sys as _sys
from pathlib import Path as _Path

_REPO_ROOT = _Path(__file__).resolve().parent.parent
for _entry in (str(_REPO_ROOT / 'src'), str(_Path(__file__).resolve().parent)):
    if _entry not in _sys.path:
        _sys.path.insert(0, _entry)

import os as _os
_os.environ.setdefault('ICOST_NO_UPDATE_CHECK', '1')

from contextlib import redirect_stdout
from decimal import Decimal, ROUND_HALF_EVEN
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import icost
import icost_currencies
import icost_reader
import icost_realm
from icost_reader import IcostError

REPO = Path(__file__).resolve().parent.parent
WRITER = REPO / 'bin' / 'icost-realm-writer'


class V05CloneIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw = os.environ.get('ICOST_CLONE_REALM')
        if not raw:
            raise unittest.SkipTest('ICOST_CLONE_REALM is not set; opt-in isolated-clone test skipped')
        source = Path(raw)
        if not source.is_file():
            raise unittest.SkipTest(f'ICOST_CLONE_REALM is not a file: {source}')
        if source.resolve() == icost_reader.LIVE_REALM.resolve():
            raise AssertionError('Refusing to run clone integration against the live Realm file')
        if not WRITER.is_file() or not os.access(WRITER, os.X_OK):
            raise unittest.SkipTest(f'Realm writer binary is missing: {WRITER}; run scripts/build_realm_writer.sh')
        try:
            icost_reader.app_version()
        except IcostError as error:
            raise unittest.SkipTest(str(error))
        cls.source = source

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='icost-v05-clone-')
        root = Path(self.temp.name)
        self.realm = root / 'Data' / 'Library' / 'Application Support' / 'default.realm'
        self.realm.parent.mkdir(parents=True)
        shutil.copyfile(self.source, self.realm)
        (root / 'Data' / 'Documents').mkdir()
        (root / 'Data' / 'Documents' / 'note.txt').write_text('clone evidence file')
        self.directory = root / 'state'
        self.env = patch.dict(os.environ, {'ICOST_REALM_PATH': str(self.realm),
                                           'ICOST_REALM_WRITER': str(WRITER)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def cli(self, args):
        with patch('icost_realm.app_running', return_value=False), \
                patch('icost.open_url', side_effect=AssertionError('No opener in clone test')):
            with redirect_stdout(io.StringIO()) as output:
                code = icost.main([*args, '--json'], directory=self.directory)
        return code, json.loads(output.getvalue())

    def read(self, request):
        return icost_reader.capture(request, source=self.realm)

    def confirm(self, args):
        code, dry = self.cli([*args, '--dry-run'])
        self.assertEqual(code, 0, dry)
        self.assertEqual(dry['status'], 'dry-run', dry)
        self.assertIsNone(dry['data']['backupPath'])
        code, result = self.cli([*args, '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual(code, 0, result)
        self.assertEqual(result['status'], 'confirmed', result)
        self.assertTrue(result['data']['readbackVerified'])
        self.assertEqual(result['data']['format'], 23)
        self.assertIn(result['data']['schemaVersion'], icost_reader.SUPPORTED_SCHEMAS)
        backup = Path(result['data']['backupPath'])
        self.assertTrue((backup / 'Data' / 'Library' / 'Application Support' / 'default.realm').is_file())
        self.assertTrue(Path(result['data']['backupManifestPath']).is_file())
        return dry, result

    def find_cny_record_on_cny_account(self):
        books = self.read({'action': 'books'})['data']['items']
        ordered = sorted(books, key=lambda b: (b.get('title') != '日常', b.get('title') or ''))
        for book in ordered:
            if book.get('status') not in (0, 1) or book.get('archived'):
                continue
            if book.get('title') == 'Agent CLI 测试':
                continue
            listing = self.read({'action': 'records', 'bookId': book['id'], 'limit': 100, 'offset': 0,
                                 'fromEpochMs': None, 'toEpochMs': None})['data']['items']
            for item in listing:
                ctx = self.read({'action': 'writeContext', 'recordId': item['id']})['data']
                rec = ctx.get('record')
                if not rec or rec.get('status') not in (0, 1) or rec.get('type') not in (0, 1):
                    continue
                if rec.get('currency') != 'CNY' or not rec.get('accountId'):
                    continue
                try:
                    icost_realm.ensure_simple_record(rec, 'edit')
                except IcostError:
                    continue
                account = next((a for a in ctx.get('accounts', []) if a['id'] == rec['accountId']), None)
                if not account or account.get('currency') != 'CNY':
                    continue
                if icost_realm._decimal_or_none(account.get('rawPrice')) is None:
                    continue
                return rec, account
        return None, None

    def find_cross_currency_record(self):
        books = self.read({'action': 'books'})['data']['items']
        for book in books:
            if book.get('status') not in (0, 1) or book.get('archived') or book.get('title') == 'Agent CLI 测试':
                continue
            listing = self.read({'action': 'records', 'bookId': book['id'], 'limit': 200, 'offset': 0,
                                 'fromEpochMs': None, 'toEpochMs': None})['data']['items']
            for item in listing:
                ctx = self.read({'action': 'writeContext', 'recordId': item['id']})['data']
                rec = ctx.get('record')
                if not rec or rec.get('status') not in (0, 1) or rec.get('type') not in (0, 1):
                    continue
                if rec.get('currency') == 'CNY' or not rec.get('accountId'):
                    continue
                try:
                    icost_realm.ensure_simple_record(rec, 'edit')
                except IcostError:
                    continue
                account = next((a for a in ctx.get('accounts', []) if a['id'] == rec['accountId']), None)
                if account and account.get('currency') == 'CNY':
                    return rec, account, ctx
        return None, None, None

    def test_cross_currency_edit_sequence_on_isolated_clone(self):
        rec, account = self.find_cny_record_on_cny_account()
        self.assertIsNotNone(rec, 'No plain CNY record on a CNY account found in the clone')
        amount = rec['amount']
        raw_price = Decimal(account['rawPrice'])
        digits = icost_currencies.CURRENCY_DIGITS['CNY']
        expected_before = -(Decimal(amount).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_EVEN))

        # 1. CNY -> USD with explicit rate 7.05; dry-run exposes source, conversion and projection.
        code, dry = self.cli(['record', 'edit', rec['id'], '--currency', 'USD', '--rate', '7.05', '--dry-run'])
        self.assertEqual(code, 0, dry)
        data = dry['data']
        expected_rate_json = '{"CNY":{"USD":%s}}' % icost_realm._format_rate_number(Decimal('1') / Decimal('7.05'))
        self.assertEqual((data['after']['currency'], data['after']['rates'], data['after']['accountId'], data['after']['amount']),
                         ('USD', expected_rate_json, account['id'], amount))
        rate = data['exchangeRate']
        self.assertEqual((rate['required'], rate['source'], rate['referenceCurrency'], rate['display'], rate['rate']),
                         (True, 'explicit', 'CNY', '1 USD = 7.05 CNY', '7.05'))
        expected_after = -(Decimal(amount) * Decimal('7.05')).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_EVEN)
        self.assertEqual(rate['conversion']['accountAmount'], icost_realm._format_money_text(-expected_after, digits))
        impact = data['accountImpact'][0]
        self.assertEqual((impact['role'], impact['accountId'], impact['rawPriceBefore'], impact['projected']),
                         ('same', account['id'], account['rawPrice'], True))
        self.assertEqual(impact['delta'], icost_realm._format_money_text(expected_after - expected_before, digits))
        self.assertEqual(impact['projectedRawPrice'],
                         icost_realm._format_money_text(raw_price + expected_after - expected_before, digits))
        code, result = self.cli(['record', 'edit', rec['id'], '--currency', 'USD', '--rate', '7.05',
                                 '--plan-hash', data['planHash'], '--confirm'])
        self.assertEqual(code, 0, result)
        self.assertEqual(result['status'], 'confirmed')
        self.assertTrue(result['data']['readbackVerified'])
        stored = self.read({'action': 'recordLookup', 'recordId': rec['id']})['data']['item']
        self.assertEqual((stored['currency'], stored['rates'], stored['amount'], stored['syncStatus'], stored['accountId']),
                         ('USD', expected_rate_json, amount, 0, account['id']))
        self.assertEqual(self.read({'action': 'accountLookup', 'accountId': account['id']})['data']['item']['rawPrice'],
                         account['rawPrice'])

        # 2. Back to CNY: cross-currency rate removed, projection reverses.
        code, dry = self.cli(['record', 'edit', rec['id'], '--currency', 'CNY', '--dry-run'])
        self.assertEqual(code, 0, dry)
        self.assertEqual((dry['data']['after']['currency'], dry['data']['after']['rates']),
                         ('CNY', '{"CNY":{"CNY":1}}'))
        self.assertFalse(dry['data']['exchangeRate']['required'])
        self.assertEqual(dry['data']['exchangeRate']['source'], 'same-currency')
        back_impact = dry['data']['accountImpact'][0]
        self.assertEqual(back_impact['delta'], icost_realm._format_money_text(expected_before - expected_after, digits))
        _dry, result = self.confirm(['record', 'edit', rec['id'], '--currency', 'CNY'])
        self.assertEqual(result['data']['after']['currency'], 'CNY')
        stored = self.read({'action': 'recordLookup', 'recordId': rec['id']})['data']['item']
        self.assertEqual((stored['currency'], stored['rates'], stored['amount']), ('CNY', '{"CNY":{"CNY":1}}', amount))

        # 3. CNY -> USD with the iCost CNY currency table (no --rate).
        table = self.read({'action': 'currencyRates'})['data']
        self.assertEqual(table['base'], 'CNY')
        usd_rate = Decimal(repr(float(table['rates']['usd'])))
        code, dry = self.cli(['record', 'edit', rec['id'], '--currency', 'USD', '--dry-run'])
        self.assertEqual(code, 0, dry)
        expected_table_json = '{"CNY":{"USD":%s}}' % icost_realm._format_rate_number(usd_rate)
        self.assertEqual(dry['data']['after']['rates'], expected_table_json)
        table_rate = dry['data']['exchangeRate']
        self.assertEqual((table_rate['source'], table_rate['currencyTable']['sourceModelId']),
                         ('icost-currency-table', table['sourceModelId']))
        expected_table_after = -(Decimal(amount) / usd_rate).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_EVEN)
        self.assertEqual(table_rate['conversion']['accountAmount'],
                         icost_realm._format_money_text(-expected_table_after, digits))
        _dry, result = self.confirm(['record', 'edit', rec['id'], '--currency', 'USD'])
        self.assertEqual(result['data']['after']['rates'], expected_table_json)
        self.assertTrue(any('currency table is' in w for w in result['data']['warnings']))

        # 4. Update the rate on the existing cross-currency record without changing currency.
        code, dry = self.cli(['record', 'edit', rec['id'], '--rate', '7.2', '--dry-run'])
        self.assertEqual(code, 0, dry)
        expected_72 = '{"CNY":{"USD":%s}}' % icost_realm._format_rate_number(Decimal(1) / Decimal('7.2'))
        self.assertEqual((dry['data']['after']['currency'], dry['data']['after']['rates']),
                         ('USD', expected_72))
        self.assertEqual(dry['data']['changes'], [
            {'field': 'rates', 'from': expected_table_json, 'to': expected_72}])
        self.assertEqual(dry['data']['exchangeRate']['display'], '1 USD = 7.2 CNY')
        _dry, result = self.confirm(['record', 'edit', rec['id'], '--rate', '7.2'])
        self.assertEqual(result['data']['readback']['record']['rates'], expected_72)

        # 5. Restore CNY.
        _dry, result = self.confirm(['record', 'edit', rec['id'], '--currency', 'CNY'])
        stored = self.read({'action': 'recordLookup', 'recordId': rec['id']})['data']['item']
        self.assertEqual((stored['currency'], stored['rates'], stored['amount'], stored['accountId']),
                         ('CNY', '{"CNY":{"CNY":1}}', amount, account['id']))
        self.assertEqual(self.read({'action': 'accountLookup', 'accountId': account['id']})['data']['item']['rawPrice'],
                         account['rawPrice'])

        # 6. Existing cross-currency record (dry-run only): existing rates parsed, no rewrite.
        cross, cross_account, _ctx = self.find_cross_currency_record()
        if cross is not None:
            code, dry = self.cli(['record', 'edit', cross['id'], '--note', 'v05 clone preview', '--dry-run'])
            self.assertEqual(code, 0, dry)
            info = dry['data']['exchangeRate']
            self.assertEqual((info['required'], info['source'], info['recordCurrency'], info['accountCurrency']),
                             (True, 'existing-rates', cross['currency'], cross_account['currency']))
            self.assertEqual(dry['data']['after']['rates'], cross['rates'])  # unchanged snapshot
            self.assertIsNotNone(dry['data']['after']['currency'])
            if info['conversion'] is not None:
                self.assertEqual(info['conversion']['accountCurrency'], cross_account['currency'])
            else:
                # Legacy snapshots may lack the account-currency entry; the CLI reports it explicitly.
                self.assertIn(info['source'], ('existing-rates', 'currency-table-fallback', 'unavailable'))


if __name__ == '__main__':
    unittest.main()
