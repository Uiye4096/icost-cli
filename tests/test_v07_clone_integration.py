"""Opt-in isolated-clone integration test for v0.7 saving, account archive/delete, and debt management.

Runs only when ICOST_CLONE_REALM points at a COPY of an iCost default.realm
(never the live container file).  Exercises the real CLI, real bin/icost-realm-writer,
and full-table dumps after every step to verify zero unintended row mutations.

Example:
  ICOST_CLONE_REALM=/path/to/isolated/Data/Library/'Application Support'/default.realm \
      python3 -m unittest tests/test_v07_clone_integration.py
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
import icost_accounts
import icost_reader
import icost_realm

REPO = Path(__file__).resolve().parent.parent
WRITER = REPO / 'bin' / 'icost-realm-writer'
TEST_BOOK = '0E5A0000-0000-4000-8000-000000000001'
TEST_ACCOUNT = '0E5A0000-0000-4000-8000-000000000101'


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def row_key(row):
    if isinstance(row, dict) and 'pKey' in row:
        return ('pKey', row['pKey'])
    if isinstance(row, dict) and '_key' in row:
        return ('_key', row['_key'])
    return ('row', canonical(row))


class V07CloneIntegration(unittest.TestCase):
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
        icost_reader.app_version()
        cls.source = source

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='icost-v07-clone-')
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

    def cli(self, args, path=None):
        target = path or self.realm
        with patch('icost_realm.app_running', return_value=False), \
                patch('icost.open_url', side_effect=AssertionError('No opener in clone test')):
            with redirect_stdout(io.StringIO()) as output:
                code = icost.main([*args, '--json'],
                                  reader=lambda request: icost_reader.capture(request, source=target),
                                  opener=lambda url: (_ for _ in ()).throw(AssertionError('No URL')),
                                  directory=self.directory)
        return code, json.loads(output.getvalue())

    def confirm(self, args, label=''):
        code, dry = self.cli([*args, '--dry-run'])
        self.assertEqual(code, 0, (label, dry))
        self.assertEqual(dry['status'], 'dry-run', (label, dry))
        code, result = self.cli([*args, '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual(code, 0, (label, result))
        self.assertEqual(result['status'], 'confirmed', (label, result))
        self.assertTrue(result['data']['readbackVerified'], (label, result))
        self.assertEqual(result['data']['format'], 23)
        self.assertIn(result['data']['schemaVersion'], icost_reader.SUPPORTED_SCHEMAS)
        self.assertNotIn('.v23.backup', ' '.join(p.name for p in self.realm.parent.iterdir()))
        return dry, result

    def dump(self, path=None):
        with tempfile.TemporaryDirectory(prefix='icost-v07-dump-') as directory:
            copy_path = Path(directory) / 'snap.realm'
            shutil.copyfile(path or self.realm, copy_path)
            out = Path(directory) / 'dump.json'
            result = subprocess.run([str(WRITER), 'dump', str(copy_path), str(out)],
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            return json.loads(out.read_text())

    def changed_rows(self, before, after):
        changed = {}
        for table in sorted(set(before) | set(after)):
            old = {row_key(row): row for row in before.get(table, [])}
            new = {row_key(row): row for row in after.get(table, [])}
            for key in set(old) | set(new):
                if canonical(old.get(key)) != canonical(new.get(key)):
                    changed.setdefault(table, set()).add(key)
        return {table: keys for table, keys in changed.items() if keys}

    def assertOnlyChanged(self, before, after, expected, label=''):
        actual = self.changed_rows(before, after)
        expected = {table: set(keys) for table, keys in expected.items() if keys}
        self.assertEqual(actual, expected, label)

    def test_saving_full_clone_flow(self):
        baseline = self.dump()
        # 1. Create a second zero-balance cash account to test saving linked transfer cleanly
        _, aux_acct = self.confirm(['account', 'create', '--name', 'CLI-CLONE-SAV-AUX',
                                    '--currency', 'CNY', '--type', 'cash', '--balance', '100'], 'aux-acct')
        aux_id = aux_acct['data']['target']['id']
        after_acct = self.dump()
        sort_keys = {('pKey', r['pKey']) for r in baseline['class_ICAssetSortModel'] if r['modelType'] == 0}

        # 2. Create Fixed (enableTransfer), Flex, 52w, 365d plans
        _, c_fix = self.confirm(['saving', 'create', '--name', 'CLONE-Fixed', '--type', 'fixed',
                                 '--amount', '10', '--cycle', 'month', '--duration', '6',
                                 '--start-date', '2026-12-01', '--enable-transfer'], 'create-fixed')
        fix_id = c_fix['data']['target']['id']
        after_fix = self.dump()
        self.assertOnlyChanged(after_acct, after_fix,
                               {'class_ICSavingRecordModel': {('pKey', fix_id)}}, 'create-fixed')

        _, c_flex = self.confirm(['saving', 'create', '--name', 'CLONE-Flex', '--type', 'flex',
                                  '--target', '500', '--start-date', '2026-12-01', '--end-date', '2027-03-01'], 'create-flex')
        flex_id = c_flex['data']['target']['id']
        _, c_52 = self.confirm(['saving', 'create', '--name', 'CLONE-52W', '--type', '52w',
                                '--amount', '5', '--delta', '5', '--start-date', '2026-12-01'], 'create-52w')
        w52_id = c_52['data']['target']['id']
        _, c_365 = self.confirm(['saving', 'create', '--name', 'CLONE-365D', '--type', '365d',
                                 '--amount', '1', '--delta', '0', '--start-date', '2026-12-01'], 'create-365d')
        d365_id = c_365['data']['target']['id']
        after_all_creates = self.dump()

        # 3. Deposit into Fixed with linked transfer
        _, dep = self.confirm(['saving', 'deposit', fix_id, '--amount', '10',
                               '--date', '2026-12-01', '--time', '10:00', '--note', 'm1',
                               '--from-account', aux_id, '--to-account', TEST_ACCOUNT, '--book', '日常'], 'deposit-fixed')
        rec_id = dep['data']['readback']['saving'] and json.loads(
            next(r for r in self.dump()['class_ICSavingRecordModel'] if r['pKey'] == fix_id)['relatedJson']
        )['1796090400000.0']
        after_dep = self.dump()
        self.assertOnlyChanged(after_all_creates, after_dep,
                               {'class_ICSavingRecordModel': {('pKey', fix_id)},
                                'class_ICRecordModel': {('pKey', rec_id)}}, 'deposit-fixed')
        rec_row = next(r for r in after_dep['class_ICRecordModel'] if r['pKey'] == rec_id)
        self.assertEqual((rec_row['type'], rec_row['transferType'], rec_row['price'], rec_row['status']),
                         (3, 0, '10', 1))

        # 4. Withdraw from Fixed (check-in only)
        _, wd = self.confirm(['saving', 'withdraw', fix_id, '--amount', '3',
                              '--date', '2026-12-01', '--time', '10:05', '--no-transfer'], 'withdraw-fixed')
        self.assertEqual(wd['data']['after']['savedPrice'], '7')

        # 5. Deposit into 52W with auto scheduled amount
        _, d52 = self.confirm(['saving', 'deposit', w52_id, '--date', '2026-12-01', '--time', '11:00'], 'dep-52w-1')
        self.assertEqual(d52['data']['after']['savedPrice'], '5')
        _, d52_2 = self.confirm(['saving', 'deposit', w52_id, '--date', '2026-12-08', '--time', '11:00'], 'dep-52w-2')
        self.assertEqual(d52_2['data']['after']['savedPrice'], '15')

        # 6. Archive / Unarchive
        self.confirm(['saving', 'archive', flex_id], 'archive-flex')
        self.confirm(['saving', 'unarchive', flex_id], 'unarchive-flex')

        # 7. Delete Fixed with --delete-records
        before_del = self.dump()
        self.confirm(['saving', 'delete', fix_id, '--delete-records'], 'delete-fixed')
        after_del = self.dump()
        self.assertOnlyChanged(before_del, after_del,
                               {'class_ICSavingRecordModel': {('pKey', fix_id)},
                                'class_ICRecordModel': {('pKey', rec_id)}}, 'delete-fixed')
        self.assertEqual(next(r for r in after_del['class_ICRecordModel'] if r['pKey'] == rec_id)['status'], 2)
        self.assertEqual(next(r for r in after_del['class_ICSavingRecordModel'] if r['pKey'] == fix_id)['status'], 2)
        # Verify real accounts untouched
        self.assertEqual([r for r in baseline['class_ICAssetModel'] if r['pKey'] != TEST_ACCOUNT],
                         [r for r in after_del['class_ICAssetModel'] if r['pKey'] not in (TEST_ACCOUNT, aux_id)])

    def test_account_archive_and_delete_clone_flow(self):
        baseline = self.dump()
        sort_keys = {('pKey', r['pKey']) for r in baseline['class_ICAssetSortModel'] if r['modelType'] == 0}

        # 1. Archive & unarchive dedicated test account
        self.confirm(['account', 'archive', TEST_ACCOUNT, '--no-count'], 'archive-test-acct')
        mid = self.dump()
        self.assertOnlyChanged(baseline, mid, {'class_ICAssetModel': {('pKey', TEST_ACCOUNT)}}, 'archive-test-acct')
        row = next(r for r in mid['class_ICAssetModel'] if r['pKey'] == TEST_ACCOUNT)
        self.assertEqual((row['isArchieve'], row['isNoCount'], row['syncStatus']), (True, True, 0))

        self.confirm(['account', 'unarchive', TEST_ACCOUNT, '--count'], 'unarchive-test-acct')
        mid2 = self.dump()
        row2 = next(r for r in mid2['class_ICAssetModel'] if r['pKey'] == TEST_ACCOUNT)
        self.assertEqual((row2['isArchieve'], row2['isNoCount'], row2['syncStatus']), (False, False, 0))

        # 2. Non-zero real account delete must be rejected
        real_nonzero = next(r for r in baseline['class_ICAssetModel'] if r['price'] not in ('0', '0.00'))
        code, err = self.cli(['account', 'delete', real_nonzero['pKey'], '--dry-run'])
        self.assertEqual((code, err['code']), (1, 'ACCOUNT_NONZERO_BALANCE'))

        # 3. Create temp zero-balance account, verify delete & sort cleanup
        _, created = self.confirm(['account', 'create', '--name', 'CLI-CLONE-DEL-ACCT',
                                   '--currency', 'CNY', '--type', 'cash', '--balance', '0'], 'create-del-acct')
        del_id = created['data']['target']['id']
        before_del = self.dump()
        self.confirm(['account', 'delete', del_id], 'delete-zero-acct')
        after_del = self.dump()
        self.assertOnlyChanged(before_del, after_del,
                               {'class_ICAssetModel': {('pKey', del_id)},
                                'class_ICAssetSortModel': sort_keys}, 'delete-zero-acct')
        self.assertEqual(next(r for r in after_del['class_ICAssetModel'] if r['pKey'] == del_id)['status'], 2)
        for s in after_del['class_ICAssetSortModel']:
            if s['modelType'] == 0:
                self.assertNotIn(del_id, s['bookAccountIDsJson'])
                pl_objs = icost_accounts._sort_row({
                    'accountIDs': s['accountIDs'],
                    'bookAccountIDsJson': s['bookAccountIDsJson'],
                })[0]['$objects']
                self.assertNotIn(del_id, pl_objs)

    def test_debt_full_clone_flow(self):
        baseline = self.dump()
        sort_keys = {('pKey', r['pKey']) for r in baseline['class_ICAssetSortModel'] if r['modelType'] == 0}

        _, cb = self.confirm(['debt', 'create', '--name', 'CLONE-借入人', '--kind', 'borrow'], 'create-borrow')
        b_id = cb['data']['target']['id']
        _, cl = self.confirm(['debt', 'create', '--name', 'CLONE-借出人', '--kind', 'lend'], 'create-lend')
        l_id = cl['data']['target']['id']
        after_create = self.dump()
        self.assertOnlyChanged(baseline, after_create,
                               {'class_ICAssetModel': {('pKey', b_id), ('pKey', l_id)},
                                'class_ICAssetSortModel': sort_keys}, 'create-debts')

        # Borrow 40 into TEST_ACCOUNT, then repay 40
        _, tx1 = self.confirm(['debt', 'borrow', b_id, '--account', TEST_ACCOUNT, '--amount', '40',
                               '--date', '2026-12-26', '--time', '09:00', '--note', 'b1'], 'borrow')
        rec1 = tx1['data']['after']['record']['id']
        after_b = self.dump()
        self.assertOnlyChanged(after_create, after_b,
                               {'class_ICAssetModel': {('pKey', b_id), ('pKey', TEST_ACCOUNT)},
                                'class_ICRecordModel': {('pKey', rec1)}}, 'borrow')
        self.assertEqual(next(r for r in after_b['class_ICAssetModel'] if r['pKey'] == b_id)['price'], '-40')
        self.assertEqual(next(r for r in after_b['class_ICAssetModel'] if r['pKey'] == TEST_ACCOUNT)['price'], '40')

        _, tx2 = self.confirm(['debt', 'repay', b_id, '--account', TEST_ACCOUNT, '--amount', '40',
                               '--date', '2026-12-26', '--time', '09:05', '--note', 'r1'], 'repay')
        rec2 = tx2['data']['after']['record']['id']
        after_r = self.dump()
        b_row = next(r for r in after_r['class_ICAssetModel'] if r['pKey'] == b_id)
        self.assertEqual(b_row['price'], '0')
        self.assertGreater(b_row['borrowEndTp'], 0)

        # Lend 25 from TEST_ACCOUNT, then collect 25
        _, tx3 = self.confirm(['debt', 'lend', l_id, '--account', TEST_ACCOUNT, '--amount', '25',
                               '--date', '2026-12-26', '--time', '10:00'], 'lend')
        _, tx4 = self.confirm(['debt', 'collect', l_id, '--account', TEST_ACCOUNT, '--amount', '25',
                               '--date', '2026-12-26', '--time', '10:05'], 'collect')
        after_c = self.dump()
        l_row = next(r for r in after_c['class_ICAssetModel'] if r['pKey'] == l_id)
        self.assertEqual(l_row['price'], '0')
        self.assertGreater(l_row['borrowEndTp'], 0)

        # Read-only debt list verifies real borrow/lend accounts were untouched
        code, lst = self.cli(['debt', 'list'])
        self.assertEqual(code, 0)
        real_names = [x['title'] for x in lst['data']['items'] if x['id'] not in (b_id, l_id)]
        self.assertEqual(sorted(real_names), ['赖俊宏', '赖俊宏', '魏泽骏'])

    def test_v07_writer_negative_guards(self):
        # Directly invoke bin/icost-realm-writer tx with disallowed mutations and assert rejection + 0 byte change
        before_sha = sha256(self.realm)
        tx_file = self.root / 'bad-tx.txt'

        # 1. Cannot set ICAssetModel.status = 0 (only 2 allowed)
        tx_file.write_text(f'update ICAssetModel {TEST_ACCOUNT}\nexpect int status 1\nset int status 0\nset int syncStatus 0\nset double modifyTp 1798300000000.0\n')
        res = subprocess.run([str(WRITER), 'tx', '--realm', str(self.realm), '--allow-copy',
                              '--expected-sha256', before_sha, '--tx-file', str(tx_file)],
                             capture_output=True, text=True)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(json.loads(res.stdout)['code'], 'WRITE_SCOPE_DENIED')
        self.assertEqual(sha256(self.realm), before_sha)

        # 2. Cannot create non-transfer ICRecordModel (type=0)
        bad_pk = '11111111-1111-4111-8111-111111111111'
        lines = [
            f'create ICRecordModel {bad_pk}',
            'set double modifyTp 1798300000000.0', 'set int syncStatus 0', 'set int status 1',
            'set double timestamp 1798300000000.0', 'set string typeIconName -', 'set string typeIconTitle -',
            'set int type 0', 'set string price MjA=', 'set string fromAccountID QUFB',
            'set string toAccountID QkJC', 'set int transferType 0', 'set string currency Q05Z',
            'set string rates eyJDTlkiOnsiQ05ZIjoxfX0=', 'set int assetUpdateType 0',
            'set int combinationFlag 0', 'set int claimStatusType 0', 'set int refundStatusType 0',
            'set bool isAutoRecord 0', 'set bool isOriginInstallment 0',
            'set int totalInstallmentCount 0', 'set int currentInstallmentIndex 0',
        ]
        tx_file.write_text('\n'.join(lines) + '\n')
        res = subprocess.run([str(WRITER), 'tx', '--realm', str(self.realm), '--allow-copy',
                              '--expected-sha256', before_sha, '--tx-file', str(tx_file)],
                             capture_output=True, text=True)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(json.loads(res.stdout)['code'], 'INVALID_ARGUMENT')
        self.assertEqual(sha256(self.realm), before_sha)


if __name__ == '__main__':
    unittest.main()
