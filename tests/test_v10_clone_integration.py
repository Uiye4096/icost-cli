"""Opt-in isolated-clone integration test for v1.0 combination, recurring, installment, template, images, system.

Runs only when ICOST_CLONE_REALM points at a COPY of an iCost default.realm
(never the live container file). Exercises the real CLI, real bin/icost-realm-writer,
and full-table dumps + `icost reconcile` after every step.

Example:
  ICOST_CLONE_REALM=/tmp/isolated/default.realm \
      python3 -m unittest tests/test_v10_clone_integration.py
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


class V10CloneIntegration(unittest.TestCase):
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

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='icost-v10-clone-')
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
        return rec

    def dump(self):
        with tempfile.TemporaryDirectory(prefix='icost-v10-dump-') as directory:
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

    def test_v10_complete_clone_workflow(self):
        before_sha = sha256(self.realm)
        rec0 = self.assertReconciled('baseline')
        base_acct_count = rec0['data']['summary']['accountsChecked']

        # 1. Read-only checks on all v1.0 tables
        for cmd in (['combination', 'list'], ['recurring', 'list'], ['installment', 'list'],
                    ['template', 'list'], ['images', 'list'], ['system', 'tables'],
                    ['system', 'settings'], ['system', 'profile'], ['doctor']):
            c, r = self.cli(cmd)
            self.assertEqual(c, 0, (cmd, r))
        c, st = self.cli(['system', 'tables'])
        self.assertEqual(st['data']['tableTotal'], 25)
        c, il = self.cli(['installment', 'list'])
        self.assertEqual(c, 0, il)
        plans = il['data']['items']
        self.assertGreaterEqual(len(plans), 1)
        plan = next((p for p in plans if (p.get('linkedRecordCount') or 0) > 0), plans[0])
        c, ish = self.cli(['installment', 'show', plan['id']])
        self.assertEqual(c, 0, ish)
        self.assertEqual(ish['data']['item']['linkedRecordCount'], plan.get('linkedRecordCount') or 0)
        c, err = self.cli(['installment', 'edit', plan['id']])
        self.assertEqual((c, err['code']), (1, 'NO_CHANGES'))
        c, err = self.cli(['installment', 'delete', plan['id']])
        self.assertEqual((c, err['code']), (1, 'INVALID_ARGUMENTS'))
        for act in ('add', 'delete'):
            c, err = self.cli(['images', act, 'X'])
            self.assertEqual(c, 1)
            self.assertEqual(err['code'], 'IMAGE_WRITE_UNSUPPORTED')
        self.assertEqual(sha256(self.realm), before_sha)

        # 2. Setup two auxiliary accounts with anchors
        _, aux1 = self.confirm(['account', 'create', '--name', 'CLI-CLONE-V10-A1',
                                '--currency', 'CNY', '--type', 'cash', '--balance', '0'], 'aux1')
        aux1_id = aux1['data']['target']['id']
        _, aux2 = self.confirm(['account', 'create', '--name', 'CLI-CLONE-V10-A2',
                                '--currency', 'CNY', '--type', 'cash', '--balance', '0'], 'aux2')
        aux2_id = aux2['data']['target']['id']
        self.confirm(['account', 'balance-adjust', aux1_id, '--to', '100'], 'adj1')
        self.confirm(['account', 'balance-adjust', aux2_id, '--to', '50'], 'adj2')

        # 3. Combination create (post-anchor splits across aux1 and aux2) -> reconcile -> delete -> recreate
        before_combo = self.dump()
        _, cmb1 = self.confirm([
            'combination', 'create', '--book', TEST_BOOK, '--category', '餐饮',
            '--split', f'{aux1_id}=30.5', '--split', f'{aux2_id}=19.5',
            '--amount', '50', '--date', '2026-12-28', '--time', '12:00', '--note', 'v10合单克隆实测',
        ], 'combo-create-post')
        main_id = cmb1['data']['target']['id']
        after_combo = self.dump()
        changed_combo = self.changed_rows(before_combo, after_combo)
        self.assertEqual(set(changed_combo.keys()), {'class_ICRecordModel', 'class_ICAssetModel'})
        self.assertEqual(len(changed_combo['class_ICRecordModel']), 3)
        self.assertEqual(changed_combo['class_ICAssetModel'], {('pKey', aux1_id), ('pKey', aux2_id)})

        rec_post = self.assertReconciled('combo-post-anchor')
        self.assertEqual(rec_post['data']['summary']['accountsChecked'], base_acct_count + 2)
        c, csh = self.cli(['combination', 'show', main_id])
        self.assertEqual(c, 0)
        self.assertEqual(csh['data']['item']['status'], 'matched')
        self.assertEqual(csh['data']['item']['totalAmount'], '50')

        # Pre-anchor combination must leave account rawPrice unchanged and still reconcile!
        _, cmb_pre = self.confirm([
            'combination', 'create', '--book', TEST_BOOK, '--category', '餐饮',
            '--split', f'{aux1_id}=10', '--split', f'{aux2_id}=5',
            '--date', '2024-01-01', '--time', '12:00', '--note', 'v10锚前合单',
        ], 'combo-create-pre')
        self.assertReconciled('combo-pre-anchor')

        # Delete both combinations -> balances restored to 100 & 50, reconcile 0 mismatches
        self.confirm(['combination', 'delete', main_id], 'combo-delete-post')
        self.confirm(['combination', 'delete', cmb_pre['data']['target']['id']], 'combo-delete-pre')
        self.assertReconciled('combo-deleted')
        c, a1 = self.cli(['accounts', 'show', aux1_id])
        self.assertEqual(a1['data']['item']['rawPrice'], '100')
        c, a2 = self.cli(['accounts', 'show', aux2_id])
        self.assertEqual(a2['data']['item']['rawPrice'], '50')

        # Recreate identical combination after status=2 soft-delete -> pKey collision avoided!
        _, cmb_recreate = self.confirm([
            'combination', 'create', '--book', TEST_BOOK, '--category', '餐饮',
            '--split', f'{aux1_id}=30.5', '--split', f'{aux2_id}=19.5',
            '--amount', '50', '--date', '2026-12-28', '--time', '12:00', '--note', 'v10合单克隆实测',
        ], 'combo-recreate')
        self.assertNotEqual(cmb_recreate['data']['target']['id'], main_id)
        self.confirm(['combination', 'delete', cmb_recreate['data']['target']['id']], 'combo-recreate-del')
        self.assertReconciled('combo-recreate-deleted')

        # 4. Recurring CRUD + delete + recreate collision avoidance
        before_rec = self.dump()
        _, reg1 = self.confirm([
            'recurring', 'create', '--name', 'CLI-V10-月付', '--type', 'expense',
            '--amount', '28.5', '--repeat', 'monthly', '--days', '1,15',
            '--book', TEST_BOOK, '--category', '餐饮', '--account', aux1_id,
            '--start-date', '2026-12-01', '--max-count', '6', '--note', 'v10周期',
        ], 'recurring-create')
        reg_id = reg1['data']['target']['id']
        after_rec = self.dump()
        self.assertEqual(self.changed_rows(before_rec, after_rec),
                         {'class_PSRegularAccountingModel': {('pKey', reg_id)}})
        self.confirm(['recurring', 'edit', reg_id, '--amount', '30', '--days', '10,20'], 'recurring-edit')
        self.confirm(['recurring', 'pause', reg_id], 'recurring-pause')
        self.confirm(['recurring', 'resume', reg_id], 'recurring-resume')
        self.confirm(['recurring', 'archive', reg_id], 'recurring-archive')
        self.confirm(['recurring', 'unarchive', reg_id], 'recurring-unarchive')
        self.confirm(['recurring', 'delete', reg_id], 'recurring-delete')
        _, reg2 = self.confirm([
            'recurring', 'create', '--name', 'CLI-V10-月付', '--type', 'expense',
            '--amount', '28.5', '--repeat', 'monthly', '--days', '1,15',
            '--book', TEST_BOOK, '--category', '餐饮', '--account', aux1_id,
            '--start-date', '2026-12-01', '--max-count', '6', '--note', 'v10周期',
        ], 'recurring-recreate')
        self.assertNotEqual(reg2['data']['target']['id'], reg_id)
        self.confirm(['recurring', 'delete', reg2['data']['target']['id']], 'recurring-recreate-del')

        # 5. Template CRUD + delete + recreate collision avoidance
        before_tpl = self.dump()
        _, tpl1 = self.confirm([
            'template', 'create', '--name', 'CLI-V10-模板', '--type', 'expense',
            '--amount', '12.5', '--book', TEST_BOOK, '--category', '餐饮', '--account', aux1_id,
            '--note', 'v10模板测试',
        ], 'template-create')
        tpl_id = tpl1['data']['target']['id']
        after_tpl = self.dump()
        self.assertEqual(self.changed_rows(before_tpl, after_tpl),
                         {'class_ICTempleteModel': {('pKey', tpl_id)}})
        self.confirm(['template', 'edit', tpl_id, '--amount', '15', '--hidden'], 'template-edit')
        self.confirm(['template', 'delete', tpl_id], 'template-delete')
        _, tpl2 = self.confirm([
            'template', 'create', '--name', 'CLI-V10-模板', '--type', 'expense',
            '--amount', '12.5', '--book', TEST_BOOK, '--category', '餐饮', '--account', aux1_id,
            '--note', 'v10模板测试',
        ], 'template-recreate')
        self.assertNotEqual(tpl2['data']['target']['id'], tpl_id)
        self.confirm(['template', 'delete', tpl2['data']['target']['id']], 'template-recreate-del')

        self.assertReconciled('final')


if __name__ == '__main__':
    unittest.main()
