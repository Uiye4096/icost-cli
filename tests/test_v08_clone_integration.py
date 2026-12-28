"""Opt-in isolated-clone integration test for v0.8 reimburse, reconcile, dedupe, and transfer.

Runs only when ICOST_CLONE_REALM points at a COPY of an iCost default.realm
(never the live container file). Exercises the real CLI, real bin/icost-realm-writer,
and full-table dumps after every step to verify zero unintended row mutations.

Example:
  ICOST_CLONE_REALM=/path/to/isolated/Data/Library/'Application Support'/default.realm \
      python3 -m unittest tests/test_v08_clone_integration.py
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
import uuid

import icost
import icost_reader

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


class V08CloneIntegration(unittest.TestCase):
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
        self.temp = tempfile.TemporaryDirectory(prefix='icost-v08-clone-')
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
        return dry, result

    def dump(self, path=None):
        with tempfile.TemporaryDirectory(prefix='icost-v08-dump-') as directory:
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

    def test_reconcile_dedupe_and_reimburse_full_flow(self):
        baseline = self.dump()
        before_sha = sha256(self.realm)

        # 1. Read-only reconcile & dedupe & reimburse list on untouched clone
        code, rec = self.cli(['reconcile', '--include-monthly'])
        self.assertEqual(code, 0)
        self.assertEqual(rec['data']['summary']['accountsMismatched'], 0)
        self.assertEqual(rec['data']['integrity']['claims']['unknownShapeCount'], 0)
        self.assertEqual(rec['data']['integrity']['claims']['equationMismatches'], [])
        code, ded = self.cli(['dedupe', '--window', '120'])
        self.assertEqual(code, 0)
        self.assertTrue(ded['data']['readOnly'])
        code, rlist = self.cli(['reimburse', 'list'])
        self.assertEqual(code, 0)
        self.assertEqual(rlist['data']['summary']['unknownShapeCount'], 0)
        self.assertEqual(sha256(self.realm), before_sha)

        # 2. Create auxiliary zero-balance cash account
        _, aux = self.confirm(['account', 'create', '--name', 'CLI-CLONE-REIMB-AUX',
                               '--currency', 'CNY', '--type', 'cash', '--balance', '0'], 'aux')
        aux_id = aux['data']['target']['id']

        # 3a. Create pending reimbursement on TEST_BOOK + TEST_ACCOUNT, then full settle -> aux_id
        after_aux = self.dump()
        _, c1 = self.confirm([
            'reimburse', 'create', '--book', TEST_BOOK, '--category', '餐饮',
            '--account', TEST_ACCOUNT, '--amount', '50', '--date', '2026-12-27', '--time', '12:00',
            '--note', 'clone-full',
        ], 'reimb-create-full')
        r1 = c1['data']['target']['id']
        clm1 = c1['data']['target']['claimId']
        after_c1 = self.dump()
        self.assertOnlyChanged(after_aux, after_c1, {
            'class_ICRecordModel': {('pKey', r1)},
            'class_ICAssetModel': {('pKey', TEST_ACCOUNT)},
        }, 'reimb-create-full')

        _, s1 = self.confirm([
            'reimburse', 'settle', r1, '--to-account', aux_id,
            '--date', '2026-12-27', '--time', '13:00',
        ], 'reimb-settle-full')
        rec1 = s1['data']['after']['receiptRecordId']
        after_s1 = self.dump()
        self.assertOnlyChanged(after_c1, after_s1, {
            'class_ICRecordModel': {('pKey', r1), ('pKey', rec1)},
            'class_ICAssetModel': {('pKey', aux_id)},
        }, 'reimb-settle-full')
        _, rec_check1 = self.cli(['reconcile'])
        self.assertEqual(rec_check1['data']['summary']['accountsMismatched'], 0)

        # 3b. Partial settle (self-paid)
        _, c2 = self.confirm([
            'reimburse', 'create', '--book', TEST_BOOK, '--category', '餐饮',
            '--account', TEST_ACCOUNT, '--amount', '40', '--date', '2026-12-27', '--time', '14:00',
        ], 'reimb-create-part')
        r2 = c2['data']['target']['id']
        clm2 = c2['data']['target']['claimId']
        _, s2 = self.confirm([
            'reimburse', 'settle', clm2, '--to-account', aux_id, '--amount', '25',
            '--date', '2026-12-27', '--time', '15:00',
        ], 'reimb-settle-part')
        self.assertEqual(s2['data']['after']['mode'], 'partial')
        _, rec_check2 = self.cli(['reconcile'])
        self.assertEqual(rec_check2['data']['summary']['accountsMismatched'], 0)

        # 3c. Partial settle (--stay-pending)
        _, c3 = self.confirm([
            'reimburse', 'create', '--book', TEST_BOOK, '--category', '餐饮',
            '--account', TEST_ACCOUNT, '--amount', '30', '--date', '2026-12-27', '--time', '16:00',
        ], 'reimb-create-stay')
        r3 = c3['data']['target']['id']
        _, s3 = self.confirm([
            'reimburse', 'settle', r3, '--to-account', aux_id, '--amount', '10',
            '--date', '2026-12-27', '--time', '17:00', '--stay-pending',
        ], 'reimb-settle-stay')
        r3_rem = s3['data']['after']['extraRecords'][0]['id']
        _, rec_check3 = self.cli(['reconcile'])
        self.assertEqual(rec_check3['data']['summary']['accountsMismatched'], 0)

        # 3d. Excess settle
        _, c4 = self.confirm([
            'reimburse', 'create', '--book', TEST_BOOK, '--category', '餐饮',
            '--account', TEST_ACCOUNT, '--amount', '20', '--date', '2026-12-27', '--time', '18:00',
        ], 'reimb-create-exc')
        r4 = c4['data']['target']['id']
        _, s4 = self.confirm([
            'reimburse', 'settle', r4, '--to-account', aux_id, '--amount', '27.5',
            '--date', '2026-12-27', '--time', '19:00',
        ], 'reimb-settle-exc')
        self.assertEqual(s4['data']['after']['mode'], 'excess')
        _, rec_check4 = self.cli(['reconcile'])
        self.assertEqual(rec_check4['data']['summary']['accountsMismatched'], 0)

        # Delete all test claim groups -> both accounts back to '0'
        for cid in (clm1, clm2, r3, r3_rem, r4):
            self.confirm(['reimburse', 'delete', cid], f'reimb-del-{cid}')
        after_dels = self.dump()
        self.assertEqual(next(a for a in after_dels['class_ICAssetModel'] if a['pKey'] == TEST_ACCOUNT)['price'], '0')
        self.assertEqual(next(a for a in after_dels['class_ICAssetModel'] if a['pKey'] == aux_id)['price'], '0')
        # Real accounts untouched
        self.assertEqual([a for a in baseline['class_ICAssetModel'] if a['pKey'] != TEST_ACCOUNT],
                         [a for a in after_dels['class_ICAssetModel'] if a['pKey'] not in (TEST_ACCOUNT, aux_id)])

    def test_transfer_edit_delete_and_negative_guards_clone(self):
        baseline = self.dump()
        _, aux = self.confirm(['account', 'create', '--name', 'CLI-CLONE-XFER-AUX',
                               '--currency', 'CNY', '--type', 'cash', '--balance', '0'], 'aux-xfer')
        aux_id = aux['data']['target']['id']
        self.confirm(['account', 'balance-adjust', aux_id, '--to', '100'], 'aux-xfer-anchor')

        # Create a plain type=3, transferType=0 transfer aux_id -> TEST_ACCOUNT for 25 using writer tx
        xfer_pk = str(uuid.uuid4()).upper()
        tx_file = self.root / 'create-xfer.txt'
        import base64
        def b64(s):
            return '-' if s == '' else base64.b64encode(s.encode('utf-8')).decode('ascii')
        lines = [
            f'create ICRecordModel {xfer_pk}',
            'set double modifyTp 1798300000000.0',
            'set int syncStatus 0',
            'set int status 1',
            'set double timestamp 1798350000000.0',
            'set int type 3',
            'set int transferType 0',
            f'set string price {b64("25")}',
            'set string currency Q05Z',
            f'set string rates {b64("{\"CNY\":{\"CNY\":1}}")}',
            f'set string mutipleBookPkey {b64(TEST_BOOK)}',
            'set null typePkey',
            f'set string typeIconTitle {b64("转账")}',
            f'set string typeIconName {b64("转账")}',
            'set null accountID',
            f'set string fromAccountID {b64(aux_id)}',
            f'set string toAccountID {b64(TEST_ACCOUNT)}',
            f'set string remark {b64("clone-xfer")}',
            'set int assetUpdateType 0',
            'set int combinationFlag 0',
            'set int claimStatusType 0',
            'set int refundStatusType 0',
            'set bool isAutoRecord 0',
            'set bool isOriginInstallment 0',
            'set int totalInstallmentCount 0',
            'set int currentInstallmentIndex 0',
            f'update ICAssetModel {aux_id}',
            'expect string price MTAw',
            'set string price NzU',
            f'update ICAssetModel {TEST_ACCOUNT}',
            'expect string price MA==',
            'set string price MjU=',
        ]
        tx_file.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        res = subprocess.run([str(WRITER), 'tx', '--realm', str(self.realm), '--allow-copy',
                              '--expected-sha256', sha256(self.realm), '--tx-file', str(tx_file)],
                             capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stdout or res.stderr)

        # Edit transfer amount 25 -> 40 and note
        before_edit = self.dump()
        self.confirm(['transfer', 'edit', xfer_pk, '--amount', '40', '--note', 'edited-xfer'], 'xfer-edit')
        after_edit = self.dump()
        self.assertOnlyChanged(before_edit, after_edit, {
            'class_ICRecordModel': {('pKey', xfer_pk)},
            'class_ICAssetModel': {('pKey', aux_id), ('pKey', TEST_ACCOUNT)},
        }, 'xfer-edit')
        self.assertEqual(next(a for a in after_edit['class_ICAssetModel'] if a['pKey'] == aux_id)['price'], '60')
        self.assertEqual(next(a for a in after_edit['class_ICAssetModel'] if a['pKey'] == TEST_ACCOUNT)['price'], '40')
        _, rec_e = self.cli(['reconcile'])
        self.assertEqual(rec_e['data']['summary']['accountsMismatched'], 0)

        # Soft-delete transfer -> restores aux_id=100, TEST_ACCOUNT=0
        self.confirm(['transfer', 'delete', xfer_pk], 'xfer-delete')
        after_del = self.dump()
        self.assertEqual(next(r for r in after_del['class_ICRecordModel'] if r['pKey'] == xfer_pk)['status'], 2)
        self.assertEqual(next(a for a in after_del['class_ICAssetModel'] if a['pKey'] == aux_id)['price'], '100')
        self.assertEqual(next(a for a in after_del['class_ICAssetModel'] if a['pKey'] == TEST_ACCOUNT)['price'], '0')

        # Negative guards against real complex records in the clone (0 byte changes)
        sha_before_guards = sha256(self.realm)
        plain_exp = next((r for r in baseline['class_ICRecordModel']
                          if r['status'] in (0, 1) and r['type'] == 0 and not r.get('claimId')), None)
        if plain_exp:
            # D1: reimburse delete must refuse plain type=0 expense
            c, e = self.cli(['reimburse', 'delete', plain_exp['pKey']])
            self.assertEqual((c, e['code']), (1, 'CLAIM_UNSUPPORTED_RECORD'))
        fee_rec = next((r for r in baseline['class_ICRecordModel']
                        if r['status'] in (0, 1) and r['type'] == 3 and r['transferType'] == 1), None)
        if fee_rec:
            c, e = self.cli(['transfer', 'delete', fee_rec['pKey']])
            self.assertEqual((c, e['code']), (1, 'UNSUPPORTED_TRANSFER_TYPE'))
        inst_rec = next((r for r in baseline['class_ICRecordModel']
                         if r['status'] in (0, 1) and r['type'] == 3 and r['transferType'] == 6), None)
        if inst_rec:
            c, e = self.cli(['transfer', 'edit', inst_rec['pKey'], '--amount', '10'])
            self.assertEqual((c, e['code']), (1, 'UNSUPPORTED_TRANSFER_TYPE'))
        settled_claim = next((r for r in baseline['class_ICRecordModel']
                              if r['status'] in (0, 1) and r['type'] == 4 and r['claimStatusType'] == 1), None)
        if settled_claim:
            c, e = self.cli(['reimburse', 'settle', settled_claim['pKey'], '--to-account', TEST_ACCOUNT])
            self.assertEqual((c, e['code']), (1, 'CLAIM_NOT_PENDING'))
        # D5: C++ writer secondary guard rejects cross-currency and debt-linked type=3 tt=0 transfers directly
        fx_xfer = next((r for r in baseline['class_ICRecordModel']
                        if r['status'] in (0, 1) and r['type'] == 3 and r['transferType'] == 0
                        and r.get('fromAccountID') and r.get('toAccountID')
                        and any(a['pKey'] == r['toAccountID'] and a['currency'] != r['currency']
                                for a in baseline['class_ICAssetModel'])), None)
        if fx_xfer:
            bad_tx = self.root / 'bad-fx.txt'
            bad_tx.write_text(f"update ICRecordModel {fx_xfer['pKey']}\nexpect int transferType 0\nset double modifyTp 1798300000000.0\nset int syncStatus 0\nset string price {b64('9.9')}\n")
            r_fx = subprocess.run([str(WRITER), 'tx', '--realm', str(self.realm), '--allow-copy',
                                   '--expected-sha256', sha_before_guards, '--tx-file', str(bad_tx)],
                                  capture_output=True, text=True)
            self.assertNotEqual(r_fx.returncode, 0)
            self.assertEqual(json.loads(r_fx.stdout)['code'], 'UNSUPPORTED_TRANSFER_TYPE')
        debt_ids = {a['pKey'] for a in baseline['class_ICAssetModel'] if a.get('accountType') == 2}
        debt_xfer = next((r for r in baseline['class_ICRecordModel']
                          if r['status'] in (0, 1) and r['type'] == 3 and r['transferType'] == 0
                          and (r.get('fromAccountID') in debt_ids or r.get('toAccountID') in debt_ids)), None)
        if debt_xfer:
            bad_tx2 = self.root / 'bad-debt.txt'
            bad_tx2.write_text(f"update ICRecordModel {debt_xfer['pKey']}\nexpect int transferType 0\nset double modifyTp 1798300000000.0\nset int syncStatus 0\nset string price {b64('9.9')}\n")
            r_dt = subprocess.run([str(WRITER), 'tx', '--realm', str(self.realm), '--allow-copy',
                                   '--expected-sha256', sha_before_guards, '--tx-file', str(bad_tx2)],
                                  capture_output=True, text=True)
            self.assertNotEqual(r_dt.returncode, 0)
            self.assertEqual(json.loads(r_dt.stdout)['code'], 'TRANSFER_LINKED_TO_DEBT')
        self.assertEqual(sha256(self.realm), sha_before_guards)

        # D2 + D3: Pre-anchor real transfer with mutipleBookPkey='' edit/delete & cross-anchor date edit keep reconcile N/N
        active_accts = {a['pKey']: a for a in baseline['class_ICAssetModel'] if a.get('status') == 1}
        pre_empty_book_xfer = next((
            r for r in baseline['class_ICRecordModel']
            if r['status'] in (0, 1) and r['type'] == 3 and r['transferType'] == 0
            and r.get('mutipleBookPkey') == ''
            and r.get('fromAccountID') in active_accts and r.get('toAccountID') in active_accts
            and active_accts[r['fromAccountID']]['accountType'] != 2
            and active_accts[r['toAccountID']]['accountType'] != 2
            and active_accts[r['fromAccountID']]['currency'] == r['currency']
            and active_accts[r['toAccountID']]['currency'] == r['currency']
            and not r.get('feeRelatedPkey') and not r.get('installmentPKey')
        ), None)
        if pre_empty_book_xfer:
            pk_pre = pre_empty_book_xfer['pKey']
            self.confirm(['transfer', 'edit', pk_pre, '--amount', '111', '--note', 'blind-pre-empty-book'], 'pre-empty-book-edit')
            _, rec_p1 = self.cli(['reconcile'])
            self.assertEqual(rec_p1['data']['summary']['accountsMismatched'], 0)
            self.confirm(['transfer', 'edit', pk_pre, '--date', '2026-12-27', '--time', '12:00'], 'cross-anchor-move')
            _, rec_p1b = self.cli(['reconcile'])
            self.assertEqual(rec_p1b['data']['summary']['accountsMismatched'], 0)
            self.confirm(['transfer', 'delete', pk_pre], 'pre-empty-book-del')
            _, rec_p2 = self.cli(['reconcile'])
            self.assertEqual(rec_p2['data']['summary']['accountsMismatched'], 0)

        # D2: Pre-anchor reimburse create + settle + delete on TEST_ACCOUNT (anchor is 2026-12-26)
        _, cr_pre = self.confirm([
            'reimburse', 'create', '--book', TEST_BOOK, '--category', '餐饮',
            '--account', TEST_ACCOUNT, '--amount', '15', '--date', '2025-01-01', '--time', '12:00',
        ], 'pre-anchor-reimb-create')
        r_pre_pk = cr_pre['data']['target']['id']
        self.confirm([
            'reimburse', 'settle', r_pre_pk, '--to-account', aux_id,
            '--date', '2025-01-02', '--time', '12:00',
        ], 'pre-anchor-reimb-settle')
        _, rec_pr1 = self.cli(['reconcile'])
        self.assertEqual(rec_pr1['data']['summary']['accountsMismatched'], 0)
        self.confirm(['reimburse', 'delete', r_pre_pk], 'pre-anchor-reimb-delete')
        _, rec_pr2 = self.cli(['reconcile'])
        self.assertEqual(rec_pr2['data']['summary']['accountsMismatched'], 0)


if __name__ == '__main__':
    unittest.main()
