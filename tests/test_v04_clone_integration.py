"""Opt-in isolated-clone integration test for v0.4 Realm writes.

Runs only when ICOST_CLONE_REALM points at a COPY of an iCost default.realm
(never the live container file).  The test copies that file into a temporary
Data/Library/"Application Support"/default.realm layout, then exercises all four
capabilities through the real CLI, the real bin/icost-realm-writer and fresh
hash-verified snapshot readback.  It never quits or launches the iCost app.

Example:
  ICOST_CLONE_REALM=/path/to/isolated/Data/Library/'Application Support'/default.realm \
      python3 -m unittest tests/test_v04_clone_integration.py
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
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import icost
import icost_reader
import icost_realm
import icost_reconcile
from icost_reader import IcostError

REPO = Path(__file__).resolve().parent.parent
WRITER = REPO / 'bin' / 'icost-realm-writer'


class V04CloneIntegration(unittest.TestCase):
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
        self.temp = tempfile.TemporaryDirectory(prefix='icost-v04-clone-')
        root = Path(self.temp.name)
        self.realm = root / 'Data' / 'Library' / 'Application Support' / 'default.realm'
        self.realm.parent.mkdir(parents=True)
        shutil.copyfile(self.source, self.realm)
        self.directory = root / 'state'
        self.env = patch.dict(os.environ, {'ICOST_REALM_PATH': str(self.realm),
                                           'ICOST_REALM_WRITER': str(WRITER)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def cli(self, args):
        # The clone write must never require quitting/relaunching the live iCost app.
        with patch('icost_realm.app_running', return_value=False), patch('icost.open_url', side_effect=AssertionError('No opener in clone test')):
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
        return result

    def find_simple_record(self):
        books = self.read({'action': 'books'})['data']['items']
        ordered = sorted(books, key=lambda b: (b.get('title') != '日常', b.get('title') or ''))
        for book in ordered:
            if book.get('status') not in (0, 1) or book.get('archived'):
                continue
            listing = self.read({'action': 'records', 'bookId': book['id'], 'limit': 100, 'offset': 0,
                                 'fromEpochMs': None, 'toEpochMs': None})['data']['items']
            for item in listing:
                ctx = self.read({'action': 'writeContext', 'recordId': item['id']})['data']
                rec = ctx.get('record')
                if not rec or rec.get('status') not in (0, 1) or rec.get('type') not in (0, 1):
                    continue
                try:
                    icost_realm.ensure_simple_record(rec, 'edit')
                except IcostError:
                    continue
                return rec, ctx
        return None, None

    def test_all_four_capabilities_on_isolated_clone(self):
        # -------- 1. record edit + 2. record delete
        rec, ctx = self.find_simple_record()
        self.assertIsNotNone(rec, 'No plain type 0/1 record found in the clone')
        original_remark = rec.get('remark') or ''
        note = 'v04 clone integration note'
        result = self.confirm(['record', 'edit', rec['id'], '--note', note])
        self.assertEqual(result['data']['after']['remark'].split('\n')[-1], note)
        self.assertEqual(result['data']['after']['amount'], rec['amount'])
        after = self.read({'action': 'recordLookup', 'recordId': rec['id']})['data']['item']
        self.assertEqual(after['remark'], result['data']['after']['remark'])
        self.assertEqual(after['syncStatus'], 0)
        self.assertEqual((after['amount'], after['currency'], after['bookId']), (rec['amount'], rec['currency'], rec['bookId']))
        result = self.confirm(['record', 'delete', rec['id']])
        self.assertEqual(result['data']['after']['status'], 2)
        deleted = self.read({'action': 'recordLookup', 'recordId': rec['id']})['data']['item']
        self.assertEqual((deleted['status'], deleted['syncStatus']), (2, 0))

        # -------- 3. account rename by OLD NAME (and rename back by NEW NAME) on the clone.
        # Regression for blind-test BUG-1: confirm by name must read back by pKey.
        accounts = self.read({'action': 'accounts'})['data']['items']
        titles = [a.get('title') for a in accounts]
        target = next((a for a in accounts
                       if a.get('status') == 1 and not a.get('archived') and a.get('title')
                       and titles.count(a['title']) == 1), None)
        self.assertIsNotNone(target, 'No active uniquely named account found in the clone')
        new_name = (target['title'] + ' · v04clone')[:100]
        if new_name == target['title']:
            new_name = 'v04clone account'
        if any(a['title'] == new_name and a['id'] != target['id'] for a in accounts):
            new_name = 'v04clone account 2'
        self.assertNotIn(new_name, titles)
        code, dry = self.cli(['account', 'rename', target['title'], '--name', new_name, '--dry-run'])
        self.assertEqual(code, 0, dry)
        self.assertEqual(dry['data']['target'], {'type': 'account', 'id': target['id']})
        code, result = self.cli(['account', 'rename', target['title'], '--name', new_name,
                                 '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual(code, 0, result)
        self.assertEqual(result['status'], 'confirmed', result)
        self.assertTrue(result['data']['readbackVerified'])
        self.assertEqual(result['data']['after']['title'], new_name)
        self.assertEqual(result['data']['readback']['account']['title'], new_name)
        renamed = self.read({'action': 'accountLookup', 'accountId': target['id']})['data']['item']
        self.assertEqual((renamed['title'], renamed['syncStatus'], renamed['rawPrice']),
                         (new_name, 0, result['data']['after']['rawPrice']))
        # Rename back addressing the account by its NEW name.
        result = self.confirm(['account', 'rename', new_name, '--name', target['title']])
        self.assertEqual(result['data']['readback']['account']['title'], target['title'])
        restored = self.read({'action': 'accountLookup', 'accountId': target['id']})['data']['item']
        self.assertEqual((restored['title'], restored['rawPrice'], restored['currency']),
                         (target['title'], target['rawPrice'], target['currency']))

        # -------- 4. balance-adjust with a native type=2 anchor on the clone
        chosen = None
        for account in accounts:
            if account.get('currency') not in ('CNY', 'USD', 'HKD'):
                continue
            if account.get('status') != 1 or account.get('archived') or account.get('hidden'):
                continue
            if icost_realm._decimal_or_none(account.get('rawPrice')) is None:
                continue
            state = self.read({'action': 'writeContext', 'accountId': account['id'],
                               'nowEpochMs': icost_realm.now_ms()})['data']
            if state.get('futureRecordCount') or state.get('futureAnchorCount'):
                continue
            chosen = account
            break
        self.assertIsNotNone(chosen, 'No eligible CNY/USD/HKD account without future records found in the clone')
        if chosen is not None:
            current = icost_realm._decimal_or_none(chosen['rawPrice'])
            target_text = '3.45' if current == icost_realm.Decimal('2.34') else '2.34'
            code, dry = self.cli(['account', 'balance-adjust', chosen['id'], '--to', target_text, '--dry-run'])
            self.assertEqual(code, 0, dry)
            dry_pkey = dry['data']['after']['anchor']['id']
            code, result = self.cli(['account', 'balance-adjust', chosen['id'], '--to', target_text,
                                     '--plan-hash', dry['data']['planHash'], '--confirm'])
            self.assertEqual(code, 0, result)
            self.assertEqual(result['status'], 'confirmed', result)
            self.assertTrue(result['data']['readbackVerified'])
            self.assertEqual(result['data']['after']['anchor']['id'], dry_pkey)
            self.assertEqual(result['data']['after']['rawPrice'], target_text)
            anchor = self.read({'action': 'accountAnchors', 'accountId': chosen['id'], 'limit': 1})['data']['items'][0]
            self.assertEqual((anchor['id'], anchor['type'], anchor['status'], anchor['syncStatus'],
                              anchor['amount'], anchor['accountId'], anchor['bookId'], anchor['categoryId']),
                             (dry_pkey, 2, 1, 0, target_text,
                              chosen['id'], None, None))
            self.assertTrue(anchor['remark'].startswith('Adjust the '))
            adjusted = self.read({'action': 'accountLookup', 'accountId': chosen['id']})['data']['item']
            self.assertEqual(adjusted['rawPrice'], target_text)

            # BUG-2 regression: --to -0 must write a positive-zero remark.
            symbol = icost_realm.REMARK_SYMBOLS[chosen['currency']]
            code, dry0 = self.cli(['account', 'balance-adjust', chosen['id'], '--to', '-0', '--dry-run'])
            self.assertEqual(code, 0, dry0)
            self.assertEqual((dry0['data']['after']['anchor']['amount'], dry0['data']['after']['anchor']['remark']),
                             ('0', f'Adjust the amount to {symbol}0.00'))
            code, result0 = self.cli(['account', 'balance-adjust', chosen['id'], '--to', '-0.00',
                                      '--plan-hash', dry0['data']['planHash'], '--confirm'])
            self.assertEqual(code, 0, result0)
            self.assertTrue(result0['data']['readbackVerified'])
            anchor0 = self.read({'action': 'accountAnchors', 'accountId': chosen['id'], 'limit': 1})['data']['items'][0]
            self.assertEqual((anchor0['amount'], anchor0['remark']), ('0', f'Adjust the amount to {symbol}0.00'))
            self.assertEqual(self.read({'action': 'accountLookup', 'accountId': chosen['id']})['data']['item']['rawPrice'], '0')

    def test_default_book_queries_and_record_edit_consistency(self):
        books = self.read({'action': 'books'})['data']['items']
        self.assertTrue(any(b['id'] == 'default' and b.get('isBuiltinDefault') for b in books))
        def_cats = self.read({'action': 'categories', 'bookId': 'default'})['data']['items']
        self.assertTrue(len(def_cats) > 0)
        exp_cat = next((c for c in def_cats if c.get('type') == 0), None)
        self.assertIsNotNone(exp_cat)

        def_recs = self.read({'action': 'records', 'bookId': 'default', 'limit': 20, 'offset': 0})['data']
        all_recs = self.read({'action': 'records', 'allBooks': True, 'limit': 20, 'offset': 0})['data']
        self.assertGreaterEqual(all_recs['total'], def_recs['total'])

        # Move a custom-book simple record to --book default and verify mutipleBookPkey=None + default list hit
        rec, _ = self.find_simple_record()
        if rec and rec.get('bookId') not in (None, ''):
            orig_book = rec['bookId']
            orig_cat = rec['categoryId']
            exp_cat_same_type = next((c for c in def_cats if c.get('type') == rec.get('type')), exp_cat)
            result = self.confirm(['record', 'edit', rec['id'], '--book', 'default', '--category', exp_cat_same_type['id']])
            self.assertIsNone(result['data']['readback']['record']['bookId'])
            looked = self.read({'action': 'recordLookup', 'recordId': rec['id']})['data']['item']
            self.assertIsNone(looked['bookId'])
            # Restore back to original custom book
            restored = self.confirm(['record', 'edit', rec['id'], '--book', orig_book, '--category', orig_cat])
            self.assertEqual(restored['data']['readback']['record']['bookId'], orig_book)

        # Edit an existing default-book record (covering null or '' mutipleBookPkey) if present
        for want_empty in (False, True):
            def_simple = None
            for r in def_recs['items']:
                if want_empty and r.get('bookId') != '':
                    continue
                if not want_empty and r.get('bookId') is not None:
                    continue
                full_r = self.read({'action': 'recordLookup', 'recordId': r['id']})['data']['item']
                try:
                    icost_realm.ensure_simple_record(full_r, 'edit')
                    def_simple = full_r
                    break
                except IcostError:
                    continue
            if def_simple is not None:
                new_note = f'clone-default-book-{"empty" if want_empty else "null"}'
                res_def = self.confirm(['record', 'edit', def_simple['id'], '--note', new_note])
                self.assertEqual(res_def['data']['readback']['record']['remark'], new_note)
                self.assertEqual(res_def['data']['readback']['record']['bookId'], def_simple['bookId'])

    def test_cancelled_claim_and_from_account_record_edit_and_reconcile(self):
        snap = self.read({'action': 'fullAudit'})['data']
        cny_accounts = [a for a in snap.get('accounts', [])
                        if a.get('status') == 1 and not a.get('archived') and not a.get('hidden')
                        and not a.get('noUsedToRecord') and a.get('currency') == 'CNY'
                        and a.get('preferBookKey') in (None, '')]
        target = next((r for r in snap.get('records', [])
                       if r.get('status') in (0, 1) and r.get('type') == 0
                       and (r.get('financialContext') or {}).get('claimId')
                       and ((r.get('financialContext') or {}).get('claimStatusType') or 0) == 0
                       and r.get('fromAccountId') not in (None, '')
                       and r.get('fromAccountId') == r.get('accountId')
                       and not (r.get('financialContext') or {}).get('refundRelatedPkey')
                       and not (r.get('financialContext') or {}).get('feeRelatedPkey')
                       and not (r.get('financialContext') or {}).get('discountRelatedPkey')
                       and not (r.get('financialContext') or {}).get('installmentPKey')
                       and not (r.get('financialContext') or {}).get('combinationRelatedPkey')
                       and not (r.get('financialContext') or {}).get('autoAccountKey')
                       and (r.get('financialContext') or {}).get('discountPrice') in (None, '')), None)
        if target is not None and len(cny_accounts) >= 2:
            alt_acct = next(a for a in cny_accounts if a['id'] != target['accountId'])
            orig_amt = target['amount']
            new_amt = '29.9' if str(orig_amt) != '29.9' else '30.1'
            res_amt = self.confirm(['record', 'edit', target['id'], '--amount', new_amt])
            self.assertEqual(res_amt['data']['readback']['record']['amount'], new_amt)
            after_amt = self.read({'action': 'writeContext', 'recordId': target['id']})['data']['record']
            self.assertEqual(after_amt['financialContext']['claimId'], target['financialContext']['claimId'])
            self.assertEqual(after_amt['financialContext']['claimStatusType'] or 0, 0)
            self.assertEqual(after_amt['fromAccountId'], target['fromAccountId'])

            res_acct = self.confirm(['record', 'edit', target['id'], '--account', alt_acct['id']])
            self.assertEqual(res_acct['data']['readback']['record']['accountId'], alt_acct['id'])
            after_acct = self.read({'action': 'writeContext', 'recordId': target['id']})['data']['record']
            self.assertEqual(after_acct['accountId'], alt_acct['id'])
            self.assertEqual(after_acct['fromAccountId'], alt_acct['id'])
            self.assertEqual(after_acct['financialContext']['claimId'], target['financialContext']['claimId'])

            # Restore original amount & account and verify reconcile closes cleanly
            self.confirm(['record', 'edit', target['id'], '--amount', str(orig_amt), '--account', target['accountId']])
            snap_after = self.read({'action': 'fullAudit'})['data']
            bal = icost_reconcile.recompute_account_balances(snap_after)
            integ = icost_reconcile.scan_integrity(snap_after)
            self.assertEqual(bal['mismatchCount'], 0, bal.get('mismatches'))
            self.assertEqual(integ['claims']['equationMismatches'], [])
            self.assertEqual(integ['claims']['unknownGroups'], [])


if __name__ == '__main__':
    unittest.main()
