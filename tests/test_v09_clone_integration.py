"""Opt-in isolated-clone integration test for v0.9 refund, discount, fee, budget, book, and batch.

Runs only when ICOST_CLONE_REALM points at a COPY of an iCost default.realm
(never the live container file). Exercises the real CLI, real bin/icost-realm-writer,
and full-table dumps + `icost reconcile` after every step.

Example:
  ICOST_CLONE_REALM=/path/to/isolated/Data/Library/'Application Support'/default.realm \
      python3 -m unittest tests/test_v09_clone_integration.py
"""

import sys as _sys
from pathlib import Path as _Path

_REPO_ROOT = _Path(__file__).resolve().parent.parent
for _entry in (str(_REPO_ROOT / 'src'), str(_Path(__file__).resolve().parent)):
    if _entry not in _sys.path:
        _sys.path.insert(0, _entry)

import os as _os
_os.environ.setdefault('ICOST_NO_UPDATE_CHECK', '1')

import base64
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
import uuid

import icost
import icost_reader
from icost_requests import TIMEZONE

REPO = Path(__file__).resolve().parent.parent
WRITER = REPO / 'bin' / 'icost-realm-writer'
TEST_BOOK = '0E5A0000-0000-4000-8000-000000000001'
TEST_ACCOUNT = '0E5A0000-0000-4000-8000-000000000101'


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def b64(s):
    return '-' if s == '' else base64.b64encode(s.encode('utf-8')).decode('ascii')


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def row_key(row):
    if isinstance(row, dict) and 'pKey' in row:
        return ('pKey', row['pKey'])
    if isinstance(row, dict) and '_key' in row:
        return ('_key', row['_key'])
    return ('row', canonical(row))


class V09CloneIntegration(unittest.TestCase):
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
            raise unittest.SkipTest(f'Realm writer binary is missing: {WRITER}')
        icost_reader.app_version()
        cls.source = source
        # The protected test book is identified by its unique active title; its
        # stable pKey can differ between ledger snapshots (e.g. recreated books).
        cls.test_book = TEST_BOOK
        try:
            books = icost_reader.capture({'action': 'books'}, source=source)['data']['items']
            matches = [b for b in books if b.get('title') == 'Agent CLI 测试'
                       and b.get('status') in (0, 1) and not b.get('archived')]
            if len(matches) == 1:
                cls.test_book = matches[0]['id']
        except Exception:
            pass

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='icost-v09-clone-')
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

    def assertReconciled(self, label=''):
        code, rec = self.cli(['reconcile'])
        self.assertEqual(code, 0, (label, rec))
        self.assertEqual(rec['data']['summary']['accountsMismatched'], 0, (label, rec['data']['balances']['mismatches']))

    def dump(self):
        with tempfile.TemporaryDirectory(prefix='icost-v09-dump-') as directory:
            copy_path = Path(directory) / 'snap.realm'
            shutil.copyfile(self.realm, copy_path)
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

    def _writer_tx(self, lines):
        tx_file = self.root / f'tx-{uuid.uuid4().hex}.txt'
        tx_file.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        res = subprocess.run([str(WRITER), 'tx', '--realm', str(self.realm), '--allow-copy',
                              '--expected-sha256', sha256(self.realm), '--tx-file', str(tx_file)],
                             capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stdout or res.stderr)

    def _create_plain_expense_and_anchor(self, aux_id):
        # Create pre-anchor expense (2026-12-20) and post-anchor expense (2026-12-28) via tx + anchor between them
        pre_pk = str(uuid.uuid4()).upper()
        post_pk = str(uuid.uuid4()).upper()
        anc_pk = str(uuid.uuid4()).upper()
        pre_ts = dt.datetime(2026, 12, 20, 10, 0, tzinfo=TIMEZONE).timestamp() * 1000
        anc_ts = dt.datetime(2026, 12, 25, 10, 0, tzinfo=TIMEZONE).timestamp() * 1000
        post_ts = dt.datetime(2026, 12, 28, 10, 0, tzinfo=TIMEZONE).timestamp() * 1000
        cat_pk = f'{self.test_book}0food'

        def exp_lines(pk, amt, ts, note):
            return [
                f'create ICRecordModel {pk}',
                f'set double modifyTp {ts}', 'set int syncStatus 0', 'set int status 1',
                f'set double timestamp {ts}', 'set int type 0', 'set int transferType 0',
                f'set string price {b64(amt)}', 'set string currency Q05Z',
                f'set string rates {b64("{\"CNY\":{\"CNY\":1}}")}',
                f'set string mutipleBookPkey {b64(self.test_book)}',
                f'set string typePkey {b64(cat_pk)}',
                f'set string typeIconTitle {b64("餐饮")}',
                f'set string typeIconName {b64("餐饮")}',
                f'set string accountID {b64(aux_id)}',
                f'set string remark {b64(note)}',
                'set int assetUpdateType 0', 'set int combinationFlag 0',
                'set int claimStatusType 0', 'set int refundStatusType 0',
                'set bool isAutoRecord 0', 'set bool isOriginInstallment 0',
                'set int totalInstallmentCount 0', 'set int currentInstallmentIndex 0',
            ]

        # Wait: writer tx only creates type=3/4/5, so create via reimburse or create anchor via balance-adjust,
        # OR use plain record? Wait: in real clone, we can test pre-anchor/post-anchor via transfer & fee & reimburse,
        # AND test expense via pre-existing plain record or `icost_realm`? Wait: `icost_realm` record-create isn't direct;
        # wait in real DB we already have plain type=0 records, OR we can seed via writer? Remember writer tx create
        # allows type=4 cST=0, type=3, type=5 — let's check if we need plain type=0 creation in clone test:
        # We can pick a plain type=0 record in clone OR create via `realm` JS on the disposable clone before running!
        return pre_pk, anc_pk, post_pk, pre_ts, anc_ts, post_ts

    def _seed_clone_records(self, aux_id, aux_id2, recs):
        """Seed synthetic test records in the isolated clone using Realm JS (disposable test setup)."""
        script = r"""
const Realm = require('../node_modules/realm');
const realm = new Realm({path: process.argv[1]});
const rows = JSON.parse(process.argv[2]);
realm.write(() => {
  for (const r of rows) {
    realm.create('ICRecordModel', r);
  }
  if (process.argv[3]) {
    for (const [aid, price] of JSON.parse(process.argv[3])) {
      const a = realm.objectForPrimaryKey('ICAssetModel', aid);
      if (a) a.price = price;
    }
  }
});
realm.close();
Realm.shutdown();
"""
        # Use a temp copy so format 23 stays 23? NO! Realm JS upgrades to format 24 if opened read-write!
        # Good catch! We must NEVER open self.realm with Realm JS in clone tests, or format 23 check fails!
        raise NotImplementedError('Never open self.realm with Realm JS')

    def test_refund_discount_fee_budget_book_batch_clone(self):
        baseline = self.dump()
        before_sha = sha256(self.realm)

        # 1. Read-only baseline checks
        self.assertReconciled('baseline')
        for cmd in (['refund', 'list'], ['fee', 'list'], ['budget', 'list'], ['books', 'list', '--all']):
            code, res = self.cli(cmd)
            self.assertEqual(code, 0, (cmd, res))
        self.assertEqual(sha256(self.realm), before_sha)

        # 2. Create two auxiliary zero-balance cash accounts
        _, aux1 = self.confirm(['account', 'create', '--name', 'CLI-CLONE-V09-A1',
                                '--currency', 'CNY', '--type', 'cash', '--balance', '0'], 'aux1')
        aux1_id = aux1['data']['target']['id']
        _, aux2 = self.confirm(['account', 'create', '--name', 'CLI-CLONE-V09-A2',
                                '--currency', 'CNY', '--type', 'cash', '--balance', '0'], 'aux2')
        aux2_id = aux2['data']['target']['id']

        # 3. Budget CRUD on the protected test book
        before_bg = self.dump()
        _, bg1 = self.confirm(['budget', 'set', '--book', self.test_book, '--type', 'month',
                               '--year', '2026', '--month', '12', '--total', '1000',
                               '--category', '餐饮=600', '--exclude-category', '交通', '--default'], 'budget-create')
        bg_id = bg1['data']['after']['id']
        after_bg1 = self.dump()
        self.assertOnlyChanged(before_bg, after_bg1, {'class_ICBudgetModel': {('pKey', bg_id)}}, 'budget-create')
        code, blist = self.cli(['budget', 'list', '--book', self.test_book])
        self.assertEqual(code, 0)
        self.assertTrue(any(b['id'] == bg_id and b['totalBudget'] == '1000' for b in blist['data']['items']))
        self.confirm(['budget', 'set', '--book', self.test_book, '--type', 'month',
                      '--year', '2026', '--month', '12', '--total', '1500', '--category', '餐饮=800'], 'budget-edit')
        self.confirm(['budget', 'delete', bg_id], 'budget-delete')
        after_bg_del = self.dump()
        self.assertEqual(next(b for b in after_bg_del['class_ICBudgetModel'] if b['pKey'] == bg_id)['status'], 2)

        # 4. Book CRUD (create with preset categories, rename, archive, unarchive)
        before_bk = self.dump()
        _, bk_c = self.confirm(['book', 'create', '--name', 'CLI-CLONE-BOOK-V09', '--currency', 'CNY'], 'book-create')
        bk_id = bk_c['data']['after']['id']
        self.assertGreaterEqual(bk_c['data']['after']['seededCategories'], 50)
        after_bk_c = self.dump()
        seeded_pks = {('pKey', c['pKey']) for c in after_bk_c['class_ICRecordTypeModelV2'] if c['bookId'] == bk_id}
        self.assertOnlyChanged(before_bk, after_bk_c, {
            'class_ICMutipleBookModel': {('pKey', bk_id)},
            'class_ICRecordTypeModelV2': seeded_pks,
        }, 'book-create')
        self.confirm(['book', 'rename', bk_id, '--name', 'CLI-CLONE-BOOK-RENAMED'], 'book-rename')
        self.confirm(['book', 'archive', bk_id], 'book-archive')
        code, bl_active = self.cli(['books', 'list'])
        self.assertFalse(any(b['id'] == bk_id for b in bl_active['data']['items']))
        code, bl_all = self.cli(['books', 'list', '--all'])
        self.assertTrue(any(b['id'] == bk_id and b['archived'] for b in bl_all['data']['items']))
        self.confirm(['book', 'unarchive', bk_id], 'book-unarchive')

        # 5. Anchor + Transfer + Fee (pre-anchor & post-anchor)
        # Create pre-anchor transfer (ts in 2026-12-20), then anchor aux1=100 & aux2=50 (now), then post-anchor transfer
        pre_xfer = str(uuid.uuid4()).upper()
        pre_ts = dt.datetime(2026, 12, 20, 10, 0, tzinfo=TIMEZONE).timestamp() * 1000
        self._writer_tx([
            f'create ICRecordModel {pre_xfer}',
            f'set double modifyTp {pre_ts}', 'set int syncStatus 0', 'set int status 1',
            f'set double timestamp {pre_ts}', 'set int type 3', 'set int transferType 0',
            f'set string price {b64("20")}', 'set string currency Q05Z',
            f'set string rates {b64("{\"CNY\":{\"CNY\":1}}")}',
            f'set string mutipleBookPkey {b64(self.test_book)}',
            'set null typePkey', f'set string typeIconTitle {b64("转账")}', f'set string typeIconName {b64("转账")}',
            'set null accountID', f'set string fromAccountID {b64(aux1_id)}', f'set string toAccountID {b64(aux2_id)}',
            f'set string remark {b64("pre-anchor-xfer")}',
            'set int assetUpdateType 0', 'set int combinationFlag 0',
            'set int claimStatusType 0', 'set int refundStatusType 0',
            'set bool isAutoRecord 0', 'set bool isOriginInstallment 0',
            'set int totalInstallmentCount 0', 'set int currentInstallmentIndex 0',
        ])
        self.confirm(['account', 'balance-adjust', aux1_id, '--to', '100'], 'anc-aux1')
        self.confirm(['account', 'balance-adjust', aux2_id, '--to', '50'], 'anc-aux2')
        self.assertReconciled('after-anchors')

        # Pre-anchor fee set & delete must keep aux1='100'
        self.confirm(['fee', 'set', pre_xfer, '--amount', '2', '--account', aux1_id], 'pre-fee-set')
        d_pf = self.dump()
        self.assertEqual(next(a for a in d_pf['class_ICAssetModel'] if a['pKey'] == aux1_id)['price'], '100')
        self.assertReconciled('after-pre-fee-set')
        self.confirm(['fee', 'delete', pre_xfer], 'pre-fee-del')
        self.assertReconciled('after-pre-fee-del')

        # Post-anchor transfer 30: aux1 100->70, aux2 50->80
        post_xfer = str(uuid.uuid4()).upper()
        post_ts = dt.datetime.now(TIMEZONE).timestamp() * 1000 + 5000
        self._writer_tx([
            f'create ICRecordModel {post_xfer}',
            f'set double modifyTp {post_ts}', 'set int syncStatus 0', 'set int status 1',
            f'set double timestamp {post_ts}', 'set int type 3', 'set int transferType 0',
            f'set string price {b64("30")}', 'set string currency Q05Z',
            f'set string rates {b64("{\"CNY\":{\"CNY\":1}}")}',
            f'set string mutipleBookPkey {b64(self.test_book)}',
            'set null typePkey', f'set string typeIconTitle {b64("转账")}', f'set string typeIconName {b64("转账")}',
            'set null accountID', f'set string fromAccountID {b64(aux1_id)}', f'set string toAccountID {b64(aux2_id)}',
            f'set string remark {b64("post-anchor-xfer")}',
            'set int assetUpdateType 0', 'set int combinationFlag 0',
            'set int claimStatusType 0', 'set int refundStatusType 0',
            'set bool isAutoRecord 0', 'set bool isOriginInstallment 0',
            'set int totalInstallmentCount 0', 'set int currentInstallmentIndex 0',
            f'update ICAssetModel {aux1_id}', f'expect string price {b64("100")}', f'set string price {b64("70")}',
            f'update ICAssetModel {aux2_id}', f'expect string price {b64("50")}', f'set string price {b64("80")}',
        ])
        _, f_post1 = self.confirm(['fee', 'set', post_xfer, '--amount', '1.5', '--account', aux1_id], 'post-fee-set')
        f_post1_id = f_post1['data']['after']['feeId']
        d_f1 = self.dump()
        self.assertEqual(next(a for a in d_f1['class_ICAssetModel'] if a['pKey'] == aux1_id)['price'], '68.5')
        self.assertReconciled('after-post-fee-set')
        self.confirm(['fee', 'set', post_xfer, '--amount', '2.5', '--account', aux2_id], 'post-fee-edit')
        d_f2 = self.dump()
        self.assertEqual(next(a for a in d_f2['class_ICAssetModel'] if a['pKey'] == aux1_id)['price'], '70')
        self.assertEqual(next(a for a in d_f2['class_ICAssetModel'] if a['pKey'] == aux2_id)['price'], '77.5')
        self.assertReconciled('after-post-fee-edit')
        self.confirm(['fee', 'delete', post_xfer], 'post-fee-del')
        self.assertReconciled('after-post-fee-del')

        # Regression: re-set IDENTICAL fee after soft-delete must avoid DUPLICATE_PKEY
        _, f_post_re = self.confirm(['fee', 'set', post_xfer, '--amount', '1.5', '--account', aux1_id], 'post-fee-reset-same')
        self.assertNotEqual(f_post_re['data']['after']['feeId'], f_post1_id)
        self.assertEqual(next(a for a in self.dump()['class_ICAssetModel'] if a['pKey'] == aux1_id)['price'], '68.5')
        self.assertReconciled('after-post-fee-reset-same')
        self.confirm(['fee', 'delete', post_xfer], 'post-fee-reset-del')
        self.assertEqual(next(a for a in self.dump()['class_ICAssetModel'] if a['pKey'] == aux1_id)['price'], '70')
        self.assertReconciled('after-post-fee-reset-del')

        # D3 regression: editing an existing baseline status=0 fee partner must verify cleanly (not READBACK_MISMATCH)
        recs_by_pk = {r['pKey']: r for r in baseline['class_ICRecordModel']}
        s0_fee_host = next((
            r for r in baseline['class_ICRecordModel']
            if r.get('status') in (0, 1) and r.get('type') == 3 and r.get('transferType') == 0
            and r.get('feeRelatedPkey') and r['feeRelatedPkey'] in recs_by_pk
            and recs_by_pk[r['feeRelatedPkey']].get('status') == 0
            and recs_by_pk[r['feeRelatedPkey']].get('currency') == 'CNY'
            and not r.get('claimId') and not r.get('refundRelatedPkey')
            and not r.get('installmentPKey') and not r.get('combinationRelatedPkey')
        ), None)
        if s0_fee_host is not None:
            old_fee_amt = recs_by_pk[s0_fee_host['feeRelatedPkey']]['price']
            _, s0_res = self.confirm(['fee', 'set', s0_fee_host['pKey'], '--amount', '0.5'], 'd3-status0-fee-edit')
            self.assertEqual(s0_res['data']['readback']['fee']['status'], 0)
            self.assertEqual(s0_res['data']['readback']['fee']['amount'], '0.5')
            self.assertReconciled('after-d3-status0-fee-edit')
            self.confirm(['fee', 'set', s0_fee_host['pKey'], '--amount', old_fee_amt], 'd3-status0-fee-restore')
            self.assertReconciled('after-d3-status0-fee-restore')

        # 6. Discount + Refund + Batch on real plain type=0 records in clone:
        # Pick an existing active plain type=0 record in baseline for discount edit test,
        # and verify pre-anchor refund on an old expense keeps its account balance untouched!
        plain_exp = next(
            r for r in baseline['class_ICRecordModel']
            if r.get('status') in (0, 1) and r.get('type') == 0 and r.get('currency') == 'CNY'
            and not r.get('claimId') and not r.get('refundRelatedPkey')
            and not r.get('feeRelatedPkey') and not r.get('installmentPKey')
            and not r.get('combinationRelatedPkey')
            and (r.get('discountPrice') in (None, '', '0'))
            and float(r.get('price') or 0) >= 10
            and r.get('mutipleBookPkey')
        )
        self.confirm(['record', 'edit', plain_exp['pKey'], '--discount', '1.5'], 'discount-set')
        self.assertReconciled('after-discount-set')
        self.confirm(['record', 'edit', plain_exp['pKey'], '--clear-discount'], 'discount-clear')
        self.assertReconciled('after-discount-clear')

        # Pre-anchor refund (on plain_exp with timestamp=2026-12-20 into aux2_id which has anchor now!)
        _, ref_pre = self.confirm(['refund', 'create', plain_exp['pKey'], '--amount', '5',
                                   '--to-account', aux2_id, '--date', '2026-12-20', '--time', '12:00'], 'pre-refund-create')
        self.assertEqual(next(a for a in self.dump()['class_ICAssetModel'] if a['pKey'] == aux2_id)['price'], '80')
        self.assertReconciled('after-pre-refund-create')
        self.confirm(['refund', 'delete', ref_pre['data']['after']['refundRecordId']], 'pre-refund-delete')
        self.assertReconciled('after-pre-refund-delete')

        # Post-anchor refund (into aux2_id after anchor -> 80 -> 85 -> 80)
        post_ref_date = dt.datetime.fromtimestamp(post_ts / 1000 + 60, TIMEZONE).strftime('%Y-%m-%d')
        post_ref_time = dt.datetime.fromtimestamp(post_ts / 1000 + 60, TIMEZONE).strftime('%H:%M')
        _, ref_post = self.confirm(['refund', 'create', plain_exp['pKey'], '--amount', '5',
                                    '--to-account', aux2_id, '--date', post_ref_date, '--time', post_ref_time], 'post-refund-create')
        self.assertEqual(next(a for a in self.dump()['class_ICAssetModel'] if a['pKey'] == aux2_id)['price'], '85')
        self.assertReconciled('after-post-refund-create')
        self.confirm(['refund', 'delete', ref_post['data']['after']['refundRecordId']], 'post-refund-delete')
        self.assertEqual(next(a for a in self.dump()['class_ICAssetModel'] if a['pKey'] == aux2_id)['price'], '80')
        self.assertReconciled('after-post-refund-delete')

        # Regression: recreate refund with IDENTICAL parameters after soft-delete -> must avoid DUPLICATE_PKEY
        _, ref_post_re = self.confirm(['refund', 'create', plain_exp['pKey'], '--amount', '5',
                                       '--to-account', aux2_id, '--date', post_ref_date, '--time', post_ref_time],
                                      'post-refund-recreate-same')
        self.assertNotEqual(ref_post_re['data']['after']['refundRecordId'], ref_post['data']['after']['refundRecordId'])
        self.assertNotEqual(ref_post_re['data']['after']['refundGroupKey'], ref_post['data']['after']['refundGroupKey'])
        self.assertEqual(next(a for a in self.dump()['class_ICAssetModel'] if a['pKey'] == aux2_id)['price'], '85')
        self.assertReconciled('after-post-refund-recreate-same')
        self.confirm(['refund', 'delete', ref_post_re['data']['after']['refundRecordId']], 'post-refund-recreate-del')
        self.assertEqual(next(a for a in self.dump()['class_ICAssetModel'] if a['pKey'] == aux2_id)['price'], '80')
        self.assertReconciled('after-post-refund-recreate-del')

        # 7. Batch edit & batch rollback on clone plain records (marked with icost-cli:import_v09clone_r1..2)
        # Pick 2 active plain type=0 records and tag their remark with icost-cli:import_v09clone_r1/r2 via record edit
        plain_pair = [
            r for r in baseline['class_ICRecordModel']
            if r['pKey'] != plain_exp['pKey']
            and r.get('status') in (0, 1) and r.get('type') == 0 and r.get('currency') == 'CNY'
            and r.get('mutipleBookPkey') == plain_exp['mutipleBookPkey']
            and not r.get('claimId') and not r.get('refundRelatedPkey')
            and not r.get('feeRelatedPkey') and not r.get('installmentPKey')
            and not r.get('combinationRelatedPkey')
            and not (r.get('remark') or '').startswith('icost-cli:')
        ][:2]
        self.assertEqual(len(plain_pair), 2)
        # Batch edit by --ids (add note & no-count, then restore)
        _, be = self.confirm(['batch', 'edit', '--ids', f'{plain_pair[0]["pKey"]},{plain_pair[1]["pKey"]}',
                              '--append-note', 'v09-batch-edit-check', '--no-count'], 'batch-edit-ids')
        self.assertEqual(be['data']['after']['modifiedCount'], 2)
        self.assertReconciled('after-batch-edit')

        # Mark two unbound plain records (from TEST_BOOK or moved unbound) with batch prefix and test
        # batch edit --batch-id + batch rollback (one pre-anchor on aux1_id, one post-anchor on aux1_id = 70 -> 60 -> 70)
        p_pre = plain_pair[0]
        p_post = plain_pair[1]
        # Rebind both onto aux1_id in newly created bk_id and update aux1_id price by -post_amt (70 - 10 = 60)
        self.confirm(['record', 'edit', p_pre['pKey'], '--book', bk_id, '--category', '餐饮',
                      '--account', aux1_id, '--amount', '5', '--date', '2026-12-20', '--time', '09:00'], 'prep-pre')
        self.confirm(['record', 'edit', p_post['pKey'], '--book', bk_id, '--category', '餐饮',
                      '--account', aux1_id, '--amount', '10',
                      '--date', post_ref_date, '--time', post_ref_time], 'prep-post')
        self._writer_tx([
            f'update ICRecordModel {p_pre["pKey"]}',
            f'expect string price {b64("5")}',
            f'set string remark {b64("icost-cli:import_v09rb_r0001")}',
            f'update ICRecordModel {p_post["pKey"]}',
            f'expect string price {b64("10")}',
            f'set string remark {b64("icost-cli:import_v09rb_r0002")}',
            f'update ICAssetModel {aux1_id}',
            f'expect string price {b64("70")}',
            f'set string price {b64("60")}',
        ])
        _, be2 = self.confirm(['batch', 'edit', '--batch-id', 'v09rb', '--category', '交通',
                               '--append-note', 'batch-reviewed'], 'batch-edit-id')
        self.assertEqual(be2['data']['after']['modifiedCount'], 2)
        _, rb = self.confirm(['batch', 'rollback', 'v09rb'], 'batch-rollback')
        self.assertEqual(rb['data']['after']['rolledBackCount'], 2)
        self.assertEqual(rb['data']['after']['preAnchorSkippedCount'], 1)
        self.assertEqual(next(a for a in self.dump()['class_ICAssetModel'] if a['pKey'] == aux1_id)['price'], '70')
        # Re-adjust any pre-existing account rawPrice touched by moving plain_pair off their original accounts
        # (only if plain_pair had post-anchor original accounts, check via reconcile? Actually plain_pair[0/1] might be
        # pre-anchor on their original accounts; let's assert aux1_id & aux2_id reconcile 0 diff!)
        code, rec_aux1 = self.cli(['reconcile', '--account', aux1_id])
        self.assertEqual((code, rec_aux1['data']['summary']['accountsMismatched']), (0, 0))
        code, rec_aux2 = self.cli(['reconcile', '--account', aux2_id])
        self.assertEqual((code, rec_aux2['data']['summary']['accountsMismatched']), (0, 0))

        # 8. Negative guardrails on real records (0 bytes changed)
        before_neg = sha256(self.realm)
        code, err = self.cli(['fee', 'set', plain_exp['pKey'], '--amount', '1'])
        self.assertEqual((code, err['code']), (1, 'FEE_UNSUPPORTED_RECORD'))
        code, err = self.cli(['refund', 'delete', plain_exp['pKey']])
        self.assertEqual((code, err['code']), (1, 'REFUND_UNSUPPORTED_RECORD'))
        code, err = self.cli(['batch', 'edit', '--ids', plain_pair[0]['pKey'], '--count', '--confirm'])
        self.assertEqual((code, err['code']), (1, 'PLAN_HASH_REQUIRED'))
        self.assertEqual(sha256(self.realm), before_neg)

        def _simple_plain_raw(r):
            if r.get('type') != 0 or r.get('currency') != 'CNY':
                return False
            if r.get('toAccountID') not in (None, ''):
                return False
            fa = r.get('fromAccountID') or None
            aid = r.get('accountID') or None
            if fa is not None and aid is not None and fa != aid:
                return False
            for field in ('claimId', 'realClaimPrice', 'refundPrice', 'refundRelatedPkey', 'feePrice',
                          'feeRelatedPkey', 'discountRelatedPkey', 'installmentPKey',
                          'originalInstallmentPKey', 'combinationRelatedPkey', 'extraPrice',
                          'autoAccountKey', 'feeInAssetPkey', 'discountInAssetPkey'):
                if r.get(field) not in (None, ''):
                    return False
            if r.get('claimStatusType') not in (0, None):
                return False
            if r.get('refundStatusType') not in (0, None):
                return False
            if r.get('transferType') not in (0, None):
                return False
            if r.get('isCustomClaim') is True or r.get('isOriginInstallment') is True \
                    or r.get('isNotCountAsset') is True or r.get('isAutoRecord') is True:
                return False
            if r.get('combinationFlag') not in (0, None) or r.get('assetUpdateType') not in (0, None):
                return False
            dp = r.get('discountPrice')
            if dp not in (None, '') and float(dp) != 0:
                return False
            return True

        # 9. v1.0.4: --strip-marker via batch edit --ids-file (with plain skip) and record edit
        state9 = self.dump()
        sm_rows = [r for r in state9['class_ICRecordModel']
                   if r.get('status') in (0, 1) and r['pKey'] != plain_exp['pKey']
                   and r['pKey'] not in (plain_pair[0]['pKey'], plain_pair[1]['pKey'])
                   and _simple_plain_raw(r)][:2]
        self.assertEqual(len(sm_rows), 2)
        sm_ids = [r['pKey'] for r in sm_rows]
        self._writer_tx([
            f'update ICRecordModel {sm_ids[0]}',
            f'expect string price {b64(sm_rows[0]["price"])}',
            f'set string remark {b64("icost-cli:v104_clone_01" + chr(10) + "克隆正文一")}',
            f'update ICRecordModel {sm_ids[1]}',
            f'expect string price {b64(sm_rows[1]["price"])}',
            f'set string remark {b64("无前缀保持不变")}',
        ])
        ids_file = self.root / 'sm_ids.txt'
        ids_file.write_text('\n'.join(sm_ids) + '\n', encoding='utf-8')
        _, sm_res = self.confirm(['batch', 'edit', '--ids-file', str(ids_file), '--strip-marker'], 'strip-marker-batch')
        self.assertEqual(sm_res['data']['after']['modifiedCount'], 1)
        self.assertEqual(sm_res['data']['after']['skippedUnchangedCount'], 1)
        by_pk = {r['pKey']: r for r in self.dump()['class_ICRecordModel']}
        self.assertEqual(by_pk[sm_ids[0]]['remark'], '克隆正文一')
        self.assertEqual(by_pk[sm_ids[1]]['remark'], '无前缀保持不变')
        self.assertReconciled('after strip-marker')

        # 10. v1.0.5: cross-book migration via batch edit --ids-file --book --category (60 records, one tx)
        state = self.dump()
        touched_pks = {plain_exp['pKey'], plain_pair[0]['pKey'], plain_pair[1]['pKey'],
                       pre_xfer, post_xfer, *sm_ids}
        move_recs = [r for r in state['class_ICRecordModel']
                     if r.get('status') in (0, 1) and r['pKey'] not in touched_pks and _simple_plain_raw(r)][:60]
        self.assertEqual(len(move_recs), 60)
        target_cat = next(c for c in state['class_ICRecordTypeModelV2']
                          if c.get('bookId') == bk_id and c.get('type') == 0
                          and c.get('status') in (0, 1) and not c.get('isDeleted')
                          and c.get('title') == '交通')
        move_ids = [r['pKey'] for r in move_recs]
        move_file = self.root / 'v105_move_ids.txt'
        move_file.write_text('\n'.join(move_ids) + '\n', encoding='utf-8')

        before_move = self.dump()
        before_move_sha = sha256(self.realm)
        # Moving without --category is refused when the source category does not belong to the target book
        code, err = self.cli(['batch', 'edit', '--ids', move_ids[0], '--book', bk_id])
        self.assertEqual((code, err['code']), (1, 'BOOK_CATEGORY_MISMATCH'))
        self.assertEqual(sha256(self.realm), before_move_sha)

        _, mv = self.confirm(['batch', 'edit', '--ids-file', str(move_file), '--book', bk_id,
                              '--category', '交通'], 'v105-batch-move')
        self.assertEqual(mv['data']['after']['modifiedCount'], 60)
        after_move = self.dump()
        # Only the 60 record rows changed; every account row is byte-identical
        self.assertOnlyChanged(before_move, after_move, {
            'class_ICRecordModel': {('pKey', rid) for rid in move_ids}}, 'v105-batch-move')
        by_pk = {r['pKey']: r for r in after_move['class_ICRecordModel']}
        for rid in move_ids:
            row = by_pk[rid]
            self.assertEqual(row['mutipleBookPkey'], bk_id)
            self.assertEqual(row['typePkey'], target_cat['pKey'])
            self.assertEqual(row['typeIconTitle'], target_cat['title'])
            self.assertEqual(row['typeIconName'], target_cat['imageName'])
        self.assertReconciled('after v105 batch move')

        # Guardrail: an anchor (type=2) in the ids file is rejected with 0 bytes changed
        anchor = next(r for r in after_move['class_ICRecordModel']
                      if r.get('type') == 2 and r.get('status') in (0, 1))
        guard_file = self.root / 'v105_guard_ids.txt'
        guard_file.write_text(anchor['pKey'] + '\n', encoding='utf-8')
        guard_sha = sha256(self.realm)
        code, err = self.cli(['batch', 'edit', '--ids-file', str(guard_file), '--book', bk_id,
                              '--category', '交通'])
        self.assertEqual((code, err['code']), (1, 'BATCH_UNSUPPORTED_RECORD'))
        self.assertEqual(sha256(self.realm), guard_sha)

        # Move one record into the built-in default book (mutipleBookPkey stored as null)
        default_cats = [c for c in after_move['class_ICRecordTypeModelV2']
                        if c.get('bookId') in (None, '') and c.get('type') == 0
                        and c.get('status') in (0, 1) and not c.get('isDeleted')
                        and not c.get('isArchived')]
        title_counts = {}
        for cat in default_cats:
            title_counts[cat['title']] = title_counts.get(cat['title'], 0) + 1
        def_cat = next(c for c in default_cats if title_counts[c['title']] == 1)
        rec_to_default = move_recs[0]['pKey']
        self.confirm(['batch', 'edit', '--ids', rec_to_default, '--book', 'default',
                      '--category', def_cat['title']], 'v105-move-default')
        row = next(r for r in self.dump()['class_ICRecordModel'] if r['pKey'] == rec_to_default)
        self.assertIsNone(row['mutipleBookPkey'])
        self.assertEqual(row['typePkey'], def_cat['pKey'])
        self.assertEqual(row['typeIconTitle'], def_cat['title'])
        self.assertEqual(row['typeIconName'], def_cat['imageName'])
        self.assertReconciled('after v105 move default')


if __name__ == '__main__':
    unittest.main()
