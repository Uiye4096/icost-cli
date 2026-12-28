"""Opt-in isolated-clone integration test for v1.1 installment writes & reconcile.

Runs only when ICOST_CLONE_REALM points at a COPY of an iCost default.realm
(never the live container file). Exercises the real CLI, real src/realm-reader.cjs,
real bin/icost-realm-writer, and full-table dumps + `icost reconcile` after every step.

Example:
  ICOST_CLONE_REALM=/path/to/isolated/Data/Library/'Application Support'/default.realm \
      python3 -m unittest tests/test_v11_clone_integration.py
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
import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import icost
import icost_reader
from icost_requests import TIMEZONE

ROOT = Path(__file__).resolve().parent.parent
WRITER = ROOT / 'bin' / 'icost-realm-writer'
TEST_BOOK = '0E5A0000-0000-4000-8000-000000000001'


def sha256(path: Path) -> str:
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def normalize_row(row):
    return {k: v for k, v in row.items() if k != '_key'}


@unittest.skipUnless(os.environ.get('ICOST_CLONE_REALM'), 'set ICOST_CLONE_REALM to a copy of default.realm to run')
class InstallmentV11CloneIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw = os.environ.get('ICOST_CLONE_REALM')
        if not raw:
            raise unittest.SkipTest('ICOST_CLONE_REALM is not set')
        source = Path(raw)
        if not source.is_file():
            raise unittest.SkipTest(f'ICOST_CLONE_REALM is not a file: {source}')
        if source.resolve() == icost_reader.LIVE_REALM.resolve():
            raise AssertionError('Refusing to run clone integration against the live Realm file')
        if not WRITER.is_file() or not os.access(WRITER, os.X_OK):
            raise unittest.SkipTest(f'Realm writer binary is missing: {WRITER}')
        cls.source = source

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='icost-v11-clone-')
        self.root = Path(self.temp.name)
        self.realm = self.root / 'Data' / 'Library' / 'Application Support' / 'default.realm'
        self.realm.parent.mkdir(parents=True)
        shutil.copyfile(self.source, self.realm)
        self.directory = self.root / 'state'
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
                code = icost.main([*args, '--json'],
                                  reader=lambda request: icost_reader.capture(request, source=self.realm),
                                  opener=lambda url: (_ for _ in ()).throw(AssertionError('No URL')),
                                  directory=self.directory)
        return code, json.loads(output.getvalue())

    def confirm(self, args, label=''):
        c1, dry = self.cli([*args, '--dry-run'])
        self.assertEqual(c1, 0, (label, dry))
        self.assertEqual(dry['status'], 'dry-run', (label, dry))
        c2, res = self.cli([*args, '--confirm', '--plan-hash', dry['data']['planHash']])
        self.assertEqual(c2, 0, (label, res))
        self.assertEqual(res['status'], 'confirmed', (label, res))
        self.assertTrue(res['data']['readbackVerified'], (label, res))
        self.assertEqual(res['data']['format'], 23)
        self.assertIn(res['data']['schemaVersion'], icost_reader.SUPPORTED_SCHEMAS)
        return res

    def assertReconciled(self, label=''):
        code, rec = self.cli(['reconcile'])
        self.assertEqual(code, 0, (label, rec))
        self.assertEqual(rec['data']['summary']['accountsMismatched'], 0, (label, rec['data']['balances']['mismatches']))
        self.assertEqual(rec['data']['summary']['installmentPriceArrayMismatches'], 0, label)
        self.assertEqual(rec['data']['summary']['missingInstallmentCreationRecords'], 0, label)
        self.assertEqual(rec['data']['summary']['activeAccountInstallmentPriceMismatches'], 0, label)
        return rec

    def dump(self):
        with tempfile.TemporaryDirectory(prefix='icost-v11-dump-') as directory:
            copy_path = Path(directory) / 'snap.realm'
            shutil.copyfile(self.realm, copy_path)
            out = Path(directory) / 'dump.json'
            proc = subprocess.run([str(WRITER), 'dump', str(copy_path), str(out)],
                                  capture_output=True, text=True, check=True)
            self.assertTrue(json.loads(proc.stdout)['ok'])
            return json.loads(out.read_text(encoding='utf-8'))

    def changed_rows(self, before, after):
        diffs = {}
        for table in set(before) | set(after):
            if table == 'metadata':
                continue
            b_rows = before.get(table, [])
            a_rows = after.get(table, [])
            key_field = 'pKey' if (b_rows and 'pKey' in b_rows[0]) or (a_rows and 'pKey' in a_rows[0]) else '_key'
            b_map = {(key_field, r[key_field]): normalize_row(r) for r in b_rows}
            a_map = {(key_field, r[key_field]): normalize_row(r) for r in a_rows}
            changed = {k for k in set(b_map) | set(a_map) if b_map.get(k) != a_map.get(k)}
            if changed:
                diffs[table] = changed
        return diffs

    def test_v11_installment_clone_full_workflow(self):
        self.assertReconciled('baseline')

        # Create isolated cash + credit test accounts (never touch existing real accounts!)
        cash_res = self.confirm(['account', 'create', '--name', 'CLI-CLONE-V11-CASH',
                                 '--currency', 'CNY', '--type', 'cash', '--balance', '0'], 'cash-create')
        cash_id = cash_res['data']['target']['id']
        cred_res = self.confirm(['account', 'create', '--name', 'CLI-CLONE-V11-CREDIT',
                                 '--currency', 'CNY', '--type', 'credit', '--balance', '10'], 'credit-create')
        cred_id = cred_res['data']['target']['id']
        self.confirm(['account', 'balance-adjust', cred_id, '--to', '0'], 'cred-anchor')

        # Guard: non-credit account refused without modifying Realm
        sha_before_neg = sha256(self.realm)
        c, err = self.cli([
            'installment', 'create', '--name', '坏现金分期', '--amount', '30', '--periods', '3',
            '--account', cash_id, '--book', TEST_BOOK, '--category', '餐饮',
        ])
        self.assertEqual((c, err['code']), (1, 'ACCOUNT_NOT_CREDIT'))
        self.assertEqual(sha256(self.realm), sha_before_neg)

        # 1. Create per-period installment -> installmentPrice='30.9', rawPrice='0'
        before_c1 = self.dump()
        r1 = self.confirm([
            'installment', 'create', '--name', '克隆测试分期A', '--amount', '30.00', '--periods', '3',
            '--total-interest', '0.90', '--account', cred_id, '--book', TEST_BOOK, '--category', '餐饮',
            '--start-date', '2026-12-28', '--time', '10:00', '--debt-mode', 'per-period',
        ], 'inst-create-per-period')
        p1 = r1['data']['target']['id']
        c1_id = r1['data']['after']['creationRecordId']
        after_c1 = self.dump()
        self.assertEqual(self.changed_rows(before_c1, after_c1), {
            'class_PSRegularAccountingModel': {('pKey', p1)},
            'class_ICRecordModel': {('pKey', c1_id)},
            'class_ICAssetModel': {('pKey', cred_id)},
        })
        rec1 = self.assertReconciled('after-create-per-period')
        cred_ip = next(x for x in rec1['data']['integrity']['installments']['accountInstallmentPrices'] if x['accountId'] == cred_id)
        self.assertTrue(cred_ip['matched'])
        self.assertEqual(cred_ip['computedInstallmentPrice'], '30.9')

        # 2. Edit installment -> replaces plan, switches to at-creation + interest at creation (-61.5)
        r_ed = self.confirm([
            'installment', 'edit', p1, '--amount', '60', '--periods', '3', '--per-interest', '0.5',
            '--debt-mode', 'at-creation', '--interest-debt-mode', 'at-creation',
        ], 'inst-edit')
        p2 = r_ed['data']['target']['id']
        self.assertNotEqual(p2, p1)
        self.assertReconciled('after-edit')
        c, acct_sh = self.cli(['accounts', 'show', cred_id])
        self.assertEqual(c, 0)
        self.assertEqual(acct_sh['data']['item']['rawPrice'], '-61.5')
        self.assertEqual(acct_sh['data']['item']['installmentPrice'], '61.5')

        # 3. Archive / unarchive
        self.confirm(['installment', 'archive', p2], 'inst-archive')
        self.confirm(['installment', 'unarchive', p2], 'inst-unarchive')

        # 4. Pre-anchor at-creation installment (before 2026-12-26 anchor) -> rawPrice stays -61.5, installmentPrice becomes 91.5
        pre_date = (dt.datetime.now(TIMEZONE).date() - dt.timedelta(days=30)).strftime('%Y-%m-%d')
        r_pre = self.confirm([
            'installment', 'create', '--name', '克隆锚前分期', '--amount', '30', '--periods', '2',
            '--account', cred_id, '--book', TEST_BOOK, '--category', '餐饮',
            '--start-date', pre_date, '--time', '09:00', '--debt-mode', 'at-creation',
        ], 'inst-create-pre-anchor')
        p_pre = r_pre['data']['target']['id']
        self.assertReconciled('after-pre-anchor')
        _, acct_sh2 = self.cli(['accounts', 'show', cred_id])
        self.assertEqual(acct_sh2['data']['item']['rawPrice'], '-61.5')
        self.assertEqual(acct_sh2['data']['item']['installmentPrice'], '91.5')

        # 5. Delete pre-anchor with --keep-records & p2 with --delete-records -> rawPrice=0, installmentPrice=0
        self.confirm(['installment', 'delete', p_pre, '--keep-records'], 'inst-del-keep')
        self.confirm(['installment', 'delete', p2, '--delete-records'], 'inst-del-records')
        self.assertReconciled('after-deletes')
        _, acct_sh3 = self.cli(['accounts', 'show', cred_id])
        self.assertEqual(acct_sh3['data']['item']['rawPrice'], '0')
        self.assertEqual(acct_sh3['data']['item']['installmentPrice'], '0')

        # 6. Recreate identical parameters to r1 -> avoids DUPLICATE_PKEY
        r_re = self.confirm([
            'installment', 'create', '--name', '克隆测试分期A', '--amount', '30.00', '--periods', '3',
            '--total-interest', '0.90', '--account', cred_id, '--book', TEST_BOOK, '--category', '餐饮',
            '--start-date', '2026-12-28', '--time', '10:00', '--debt-mode', 'per-period',
        ], 'inst-recreate')
        self.assertNotEqual(r_re['data']['target']['id'], p1)
        self.confirm(['installment', 'delete', r_re['data']['target']['id'], '--delete-records'], 'inst-re-del')
        self.assertReconciled('final')

        # 7. Legacy editable plans (prefer plans bound to built-in global status=1 categories) can be
        # edited WITHOUT --category while preserving their original category (D1). Plans are discovered
        # dynamically so the test does not depend on any particular clone's plan names.
        c, il = self.cli(['installment', 'list'])
        self.assertEqual(c, 0)
        self.assertNotIn('readOnly', il['data'])
        legacy = [
            it for it in il['data']['items']
            if it.get('state') != 'deleted' and not it.get('originRecordId')
            and (it.get('installmentType') or 0) == 0 and it.get('categoryId')
        ]
        legacy.sort(key=lambda it: (not str(it.get('categoryId') or '').startswith('0'), it.get('name') or '', it['id']))
        for index, item in enumerate(legacy[:2]):
            label = f'legacy-{index + 1}'
            c, ish = self.cli(['installment', 'show', item['id']])
            self.assertEqual(c, 0, (label, ish))
            self.assertNotIn('readOnly', ish['data'])
            original_cat = ish['data']['item']['categoryId']
            edited = self.confirm(['installment', 'edit', item['id'],
                                   '--name', f'CLI-CLONE-V11-LEGACY-{index + 1}'], f'{label}-edit')
            c, ish2 = self.cli(['installment', 'show', edited['data']['target']['id']])
            self.assertEqual(c, 0, (label, ish2))
            self.assertEqual(ish2['data']['item']['categoryId'], original_cat, label)
            self.assertReconciled(f'after-{label}-edit')

        # 8. --delete-anchors refuses when kept type=3 creation record remains on cred_id,
        # and succeeds on a zero-balance account that only has a type=2 anchor
        c, err = self.cli(['account', 'delete', cred_id, '--delete-anchors'])
        self.assertEqual((c, err['code']), (1, 'ACCOUNT_IN_USE_COMPLEX'))
        cred2_res = self.confirm(['account', 'create', '--name', 'CLI-CLONE-V11-CRED2',
                                  '--currency', 'CNY', '--type', 'credit', '--balance', '10'], 'cred2-create')
        cred2_id = cred2_res['data']['target']['id']
        self.confirm(['account', 'balance-adjust', cred2_id, '--to', '0'], 'cred2-anchor')
        self.confirm(['account', 'delete', cred2_id, '--delete-anchors'], 'cred2-delete-anchors')
        self.assertReconciled('after-cred2-delete')


if __name__ == '__main__':
    unittest.main()
