"""Opt-in isolated-clone integration test for v0.6 tag/category/account writes.

Runs only when ICOST_CLONE_REALM points at a COPY of an iCost default.realm
(never the live container file).  The test copies that file into a temporary
Data/Library/"Application Support"/default.realm layout and exercises the real
CLI, the real bin/icost-realm-writer (tx / update) and fresh hash-verified
readback.  Full-table dumps (writer `dump`) are diffed after every command to
assert that only the targeted rows changed.  It never quits or launches iCost
and never dispatches a URL.

Example:
  ICOST_CLONE_REALM=/path/to/isolated/Data/Library/'Application Support'/default.realm \
      python3 -m unittest tests/test_v06_clone_integration.py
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
import copy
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
from icost_reader import IcostError

REPO = Path(__file__).resolve().parent.parent
WRITER = REPO / 'bin' / 'icost-realm-writer'
TEST_BOOK = '0E5A0000-0000-4000-8000-000000000001'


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


class V06CloneIntegration(unittest.TestCase):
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
        self.temp = tempfile.TemporaryDirectory(prefix='icost-v06-clone-')
        self.root = Path(self.temp.name)
        self.realm = self.root / 'Data' / 'Library' / 'Application Support' / 'default.realm'
        self.realm.parent.mkdir(parents=True)
        shutil.copyfile(self.source, self.realm)
        (self.root / 'Data' / 'Documents').mkdir()
        (self.root / 'Data' / 'Documents' / 'note.txt').write_text('clone evidence file')
        self.directory = self.root / 'state'
        self.env = patch.dict(os.environ, {'ICOST_REALM_PATH': str(self.realm),
                                           'ICOST_REALM_WRITER': str(WRITER)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def read(self, request, path=None):
        return icost_reader.capture(request, source=path or self.realm)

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
        self.assertIsNone(dry['data']['backupPath'])
        code, result = self.cli([*args, '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual(code, 0, (label, result))
        self.assertEqual(result['status'], 'confirmed', (label, result))
        self.assertTrue(result['data']['readbackVerified'], (label, result))
        self.assertEqual(result['data']['format'], 23)
        self.assertIn(result['data']['schemaVersion'], icost_reader.SUPPORTED_SCHEMAS)
        backup = Path(result['data']['backupPath'])
        self.assertTrue((backup / 'Data' / 'Library' / 'Application Support' / 'default.realm').is_file())
        manifest = Path(result['data']['backupManifestPath'])
        self.assertTrue(manifest.is_file())
        self.assertNotIn('.v23.backup', ' '.join(p.name for p in self.realm.parent.iterdir()))
        return dry, result

    def dump(self, path=None):
        with tempfile.TemporaryDirectory(prefix='icost-v06-dump-') as directory:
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

    def plain_record(self):
        listing = self.read({'action': 'records', 'bookId': TEST_BOOK, 'limit': 500, 'offset': 0,
                             'fromEpochMs': None, 'toEpochMs': None})['data']['items']
        for item in listing:
            ctx = self.read({'action': 'writeContext', 'recordId': item['id']})['data']
            rec = ctx.get('record')
            if rec and rec.get('status') in (0, 1) and rec.get('type') in (0, 1):
                return rec
        self.skipTest('No plain active record in the dedicated test book')

    def test_tag_group_record_clone_flow(self):
        baseline = self.dump()
        code, created = self.confirm(['tag', 'create', '--name', 'CLI-TEST-标签1', '--color', '#FF8800'], 'tag1')
        tag1 = created['data']['target']['id']
        after1 = self.dump()
        self.assertOnlyChanged(baseline, after1,
                               {'class_ICRecordTagModel': {('pKey', tag1)}}, 'tag create')
        tag_row = next(r for r in after1['class_ICRecordTagModel'] if r['pKey'] == tag1)
        self.assertEqual((tag_row['title'], tag_row['index'], tag_row['status'], tag_row['syncStatus'], tag_row['colorhex']),
                         ('CLI-TEST-标签1', 217, 0, 0, '#FF8800'))
        code, created = self.confirm(['tag-group', 'create', '--name', 'CLI-TEST-组A'], 'group')
        group = created['data']['target']['id']
        after2 = self.dump()
        self.assertOnlyChanged(after1, after2,
                               {'class_ICRecordTagGroupModel': {('pKey', group)}}, 'group create')
        row = next(r for r in after2['class_ICRecordTagGroupModel'] if r['pKey'] == group)
        self.assertEqual((row['title'], row['status'], row['syncStatus'], row['index']), ('CLI-TEST-组A', 0, 0, 10))
        code, created = self.confirm(['tag', 'create', '--name', 'CLI-TEST-标签2', '--group', 'CLI-TEST-组A'], 'tag2')
        tag2 = created['data']['target']['id']
        after3 = self.dump()
        self.assertOnlyChanged(after2, after3,
                               {'class_ICRecordTagModel': {('pKey', tag2)}}, 'tag2 create')
        # move + position touches both group members
        code, moved = self.confirm(['tag', 'move-group', 'CLI-TEST-标签1', '--group', 'CLI-TEST-组A',
                                    '--position', '0'], 'move')
        after4 = self.dump()
        self.assertOnlyChanged(after3, after4,
                               {'class_ICRecordTagModel': {('pKey', tag1), ('pKey', tag2)}}, 'tag move')
        code, reordered = self.confirm(['tag', 'reorder', '--group', 'CLI-TEST-组A',
                                        '--order', 'CLI-TEST-标签2,CLI-TEST-标签1'], 'reorder')
        after5 = self.dump()
        self.assertOnlyChanged(after4, after5,
                               {'class_ICRecordTagModel': {('pKey', tag1), ('pKey', tag2)}}, 'tag reorder')
        code, renamed = self.confirm(['tag', 'rename', 'CLI-TEST-标签1', '--name', 'CLI-TEST-标签1改'], 'rename')
        after6 = self.dump()
        self.assertOnlyChanged(after5, after6,
                               {'class_ICRecordTagModel': {('pKey', tag1)}}, 'tag rename')
        code, archived = self.confirm(['tag', 'archive', 'CLI-TEST-标签1改'], 'archive')
        after7 = self.dump()
        self.assertOnlyChanged(after6, after7,
                               {'class_ICRecordTagModel': {('pKey', tag1)}}, 'tag archive')
        code, unarchived = self.confirm(['tag', 'unarchive', 'CLI-TEST-标签1改'], 'unarchive')
        after8 = self.dump()
        self.assertOnlyChanged(after7, after8,
                               {'class_ICRecordTagModel': {('pKey', tag1)}}, 'tag unarchive')

        # record edit tags / mark / address on the test book's plain record
        rec = self.plain_record()
        rec_id = rec['id']
        code, edited = self.confirm(['record', 'edit', rec_id, '--add-tag', 'CLI-TEST-标签1改',
                                     '--add-tag', 'CLI-TEST-标签2', '--no-count', '--no-budget',
                                     '--location', '成都市高新区天府广场', '--location-short', '天府广场',
                                     '--lat', '30.6570', '--lng', '104.0657'], 'record edit')
        after9 = self.dump()
        self.assertOnlyChanged(after8, after9,
                               {'class_ICRecordModel': {('pKey', rec_id)}}, 'record edit')
        row = next(r for r in after9['class_ICRecordModel'] if r['pKey'] == rec_id)
        self.assertEqual((row['tagKeys'], row['isNotCountOutcome'], row['isNoCountBudget'],
                          row['locationName'], row['locationShortName'], row['locationInfo'], row['syncStatus']),
                         (tag1 + '#' + tag2, True, True, '成都市高新区天府广场', '天府广场',
                          '30.6570,104.0657', 0))
        code, removed = self.confirm(['record', 'edit', rec_id, '--remove-tag', 'CLI-TEST-标签2',
                                      '--clear-location', '--count', '--budget'], 'record remove tag')
        after10 = self.dump()
        self.assertOnlyChanged(after9, after10,
                               {'class_ICRecordModel': {('pKey', rec_id)}}, 'record remove tag')
        # tag delete strip-records: tag + record changed in one transaction
        code, deleted = self.confirm(['tag', 'delete', 'CLI-TEST-标签1改', '--force', '--strip-records'], 'tag delete')
        after11 = self.dump()
        self.assertOnlyChanged(after10, after11,
                               {'class_ICRecordTagModel': {('pKey', tag1)},
                                'class_ICRecordModel': {('pKey', rec_id)}}, 'tag delete strip')
        self.assertFalse(any(r['pKey'] == tag1 for r in after11['class_ICRecordTagModel']))
        row = next(r for r in after11['class_ICRecordModel'] if r['pKey'] == rec_id)
        self.assertIn(row.get('tagKeys'), (None, ''))
        # tag group delete moves member tag back to default (groupId null)
        code, deleted_group = self.confirm(['tag-group', 'delete', 'CLI-TEST-组A', '--force'], 'group delete')
        after12 = self.dump()
        self.assertOnlyChanged(after11, after12,
                               {'class_ICRecordTagGroupModel': {('pKey', group)},
                                'class_ICRecordTagModel': {('pKey', tag2)}}, 'group delete')
        self.assertFalse(any(r['pKey'] == group for r in after12['class_ICRecordTagGroupModel']))
        row = next(r for r in after12['class_ICRecordTagModel'] if r['pKey'] == tag2)
        self.assertIsNone(row['groupId'])
        # strip-records left an empty-string tagKeys on the record (no dangling reference)
        self.assertIn(row.get('tagKeys'), (None, ''))

    def test_category_clone_flow(self):
        baseline = self.dump()
        info = self.read({'action': 'catalog'})['data']
        test_cats = [c for c in info['categories'] if c['bookId'] == TEST_BOOK and not c['deleted']]
        tops = sorted([c for c in test_cats if c['level'] == 0 and c['type'] == 0 and not c['archived']],
                      key=lambda c: c['index'])
        self.assertTrue(tops, 'test book needs a top-level expense category')
        parent = tops[0]
        rec = self.plain_record()
        rec_id = rec['id']
        original = self.read({'action': 'writeContext', 'recordId': rec_id})['data']['record']

        code, created = self.confirm(['category', 'create', '--book', 'Agent CLI 测试', '--name', 'CLI-TEST-分类A',
                                      '--icon', 'digital_1', '--type', 'expense'], 'cat A')
        cat_a = created['data']['target']['id']
        after1 = self.dump()
        self.assertOnlyChanged(baseline, after1,
                               {'class_ICRecordTypeModelV2': {('pKey', cat_a)}}, 'cat create A')
        row = next(r for r in after1['class_ICRecordTypeModelV2'] if r['pKey'] == cat_a)
        self.assertEqual((row['level'], row['isDefault'], row['status'], row['syncStatus'], row['index']),
                         (0, 0, 0, 0, max(c['index'] for c in tops) + 1))
        code, created = self.confirm(['category', 'create', '--book', 'Agent CLI 测试', '--name', 'CLI-TEST-子类C',
                                      '--icon', 'food_1', '--parent', parent['title']], 'cat C')
        cat_c = created['data']['target']['id']
        after2 = self.dump()
        self.assertOnlyChanged(after1, after2,
                               {'class_ICRecordTypeModelV2': {('pKey', cat_c)}}, 'cat create C')
        code, created = self.confirm(['category', 'create', '--book', 'Agent CLI 测试', '--name', 'CLI-TEST-分类B',
                                      '--icon', 'shop_1'], 'cat B')
        cat_b = created['data']['target']['id']
        after3 = self.dump()
        self.assertOnlyChanged(after2, after3,
                               {'class_ICRecordTypeModelV2': {('pKey', cat_b)}}, 'cat create B')
        code, edited = self.confirm(['category', 'edit', 'CLI-TEST-分类A', '--book', 'Agent CLI 测试',
                                     '--name', 'CLI-TEST-分类A改', '--icon', 'color_digital_11',
                                     '--style', '3', '--color', '#FFCC00'], 'cat edit A')
        after4 = self.dump()
        self.assertOnlyChanged(after3, after4,
                               {'class_ICRecordTypeModelV2': {('pKey', cat_a)}}, 'cat edit A')
        row = next(r for r in after4['class_ICRecordTypeModelV2'] if r['pKey'] == cat_a)
        self.assertEqual((row['title'], row['imageName'], row['iconStyle'], row['iconColorHex']),
                         ('CLI-TEST-分类A改', 'color_digital_11', 3, '#FFCC00'))
        plan_path = self.root / 'batch.json'
        plan_path.write_text(json.dumps({'items': [
            {'book': 'Agent CLI 测试', 'title': 'CLI-TEST-分类B', 'icon': 'color_digital_11',
             'style': 3, 'color': '#112233'},
            {'id': cat_c, 'icon': 'food_2', 'color': '#FFAA00'},
        ]}))
        code, batched = self.confirm(['category', 'batch-icon', '--plan', str(plan_path)], 'cat batch')
        after5 = self.dump()
        self.assertOnlyChanged(after4, after5,
                               {'class_ICRecordTypeModelV2': {('pKey', cat_b), ('pKey', cat_c)}}, 'cat batch')
        # reorder top-level expense siblings by swapping the two new categories (adjacent last indexes)
        cats_now = self.read({'action': 'catalog'})['data']['categories']
        active_tops = sorted([c for c in cats_now if c['bookId'] == TEST_BOOK and c['type'] == 0 and
                              c['level'] == 0 and not c['deleted'] and not c['archived']],
                             key=lambda c: c['index'])
        names = [c['title'] for c in active_tops]
        i, j = names.index('CLI-TEST-分类A改'), names.index('CLI-TEST-分类B')
        self.assertEqual(abs(i - j), 1, 'new categories should be adjacent siblings')
        names[i], names[j] = names[j], names[i]
        code, reordered = self.confirm(['category', 'reorder', '--book', 'Agent CLI 测试', '--parent', 'top',
                                        '--type', '0', '--order', ','.join(names)], 'cat reorder')
        after6 = self.dump()
        self.assertOnlyChanged(after5, after6,
                               {'class_ICRecordTypeModelV2': {('pKey', cat_a), ('pKey', cat_b)}}, 'cat reorder')
        code, archived = self.confirm(['category', 'archive', 'CLI-TEST-分类B', '--book', 'Agent CLI 测试'], 'cat archive')
        after7 = self.dump()
        self.assertOnlyChanged(after6, after7,
                               {'class_ICRecordTypeModelV2': {('pKey', cat_b)}}, 'cat archive')
        code, unarchived = self.confirm(['category', 'unarchive', 'CLI-TEST-分类B', '--book', 'Agent CLI 测试'], 'cat unarchive')
        after8 = self.dump()
        self.assertOnlyChanged(after7, after8,
                               {'class_ICRecordTypeModelV2': {('pKey', cat_b)}}, 'cat unarchive')
        # move the test record into C, then rename C with --sync-records (record relabel in same tx)
        self.assertEqual(original['bookId'], TEST_BOOK)
        code, recat = self.confirm(['record', 'edit', rec_id, '--category', 'CLI-TEST-子类C'], 'record recat')
        after9 = self.dump()
        self.assertOnlyChanged(after8, after9,
                               {'class_ICRecordModel': {('pKey', rec_id)}}, 'record recat')
        code, renamed = self.confirm(['category', 'edit', 'CLI-TEST-子类C', '--book', 'Agent CLI 测试',
                                      '--name', 'CLI-TEST-子类C改', '--sync-records'], 'cat sync-records')
        after10 = self.dump()
        self.assertOnlyChanged(after9, after10,
                               {'class_ICRecordTypeModelV2': {('pKey', cat_c)},
                                'class_ICRecordModel': {('pKey', rec_id)}}, 'cat sync-records')
        row = next(r for r in after10['class_ICRecordModel'] if r['pKey'] == rec_id)
        self.assertEqual((row['typePkey'], row['typeIconTitle'], row['typeIconName']),
                         (cat_c, 'CLI-TEST-子类C改', 'food_2'))
        # delete C with --migrate-to parent: category soft-deleted + record triple migrated in same tx
        code, deleted = self.confirm(['category', 'delete', 'CLI-TEST-子类C改', '--book', 'Agent CLI 测试',
                                      '--migrate-to', parent['title']], 'cat delete migrate')
        after11 = self.dump()
        self.assertOnlyChanged(after10, after11,
                               {'class_ICRecordTypeModelV2': {('pKey', cat_c)},
                                'class_ICRecordModel': {('pKey', rec_id)}}, 'cat delete migrate')
        row = next(r for r in after11['class_ICRecordTypeModelV2'] if r['pKey'] == cat_c)
        self.assertTrue(row['isDeleted'])
        self.assertEqual(row['status'], 0)
        row = next(r for r in after11['class_ICRecordModel'] if r['pKey'] == rec_id)
        self.assertEqual((row['typePkey'], row['typeIconTitle'], row['typeIconName']),
                         (parent['id'], parent['title'], parent['imageName']))
        # delete the remaining two temporary categories
        code, deleted = self.confirm(['category', 'delete', 'CLI-TEST-分类A改', '--book', 'Agent CLI 测试'], 'cat delete A')
        after12 = self.dump()
        self.assertOnlyChanged(after11, after12,
                               {'class_ICRecordTypeModelV2': {('pKey', cat_a)}}, 'cat delete A')
        code, deleted = self.confirm(['category', 'delete', 'CLI-TEST-分类B', '--book', 'Agent CLI 测试'], 'cat delete B')
        after13 = self.dump()
        self.assertOnlyChanged(after12, after13,
                               {'class_ICRecordTypeModelV2': {('pKey', cat_b)}}, 'cat delete B')
        # restore the record to its original category
        code, restored = self.confirm(['record', 'edit', rec_id, '--category', original['categoryId']], 'record restore')
        after14 = self.dump()
        self.assertOnlyChanged(after13, after14,
                               {'class_ICRecordModel': {('pKey', rec_id)}}, 'record restore category')
        row = next(r for r in after14['class_ICRecordModel'] if r['pKey'] == rec_id)
        self.assertEqual((row['typePkey'], row['typeIconTitle'], row['typeIconName']),
                         (original['categoryId'], original['categoryIconTitle'], original['categoryIconName']))

    def test_account_clone_flow(self):
        baseline = self.dump()
        ctx = self.read({'action': 'writeContext'})['data']
        acct = next((a for a in ctx['accounts'] if a['title'] == 'Agent CLI 测试账户'), None)
        if acct is None:
            self.skipTest('dedicated test account is absent in this clone')
        acct_id = acct['id']
        original_logo = acct['classifyName']
        original_color = acct['iconColorHex']
        original_group = acct['groupId']
        groups = ctx['assetGroups']
        other_group = next(g for g in groups if g['id'] != original_group)
        # set-logo (logo + color)
        code, edited = self.confirm(['account', 'set-logo', acct_id, '--logo', '招商银行', '--color', '#4164BA'], 'logo')
        after1 = self.dump()
        self.assertOnlyChanged(baseline, after1,
                               {'class_ICAssetModel': {('pKey', acct_id)}}, 'set-logo')
        row = next(r for r in after1['class_ICAssetModel'] if r['pKey'] == acct_id)
        self.assertEqual((row['classifyName'], row['iconColorHex'], row['syncStatus']), ('招商银行', '#4164BA', 0))
        # restore exact original logo/color (including the stored empty-string color)
        restore_args = ['account', 'set-logo', acct_id, '--logo', original_logo]
        restore_args += ['--clear-color'] if original_color is None else ['--color', original_color]
        code, restored = self.confirm(restore_args, 'logo restore')
        after2 = self.dump()
        self.assertOnlyChanged(after1, after2,
                               {'class_ICAssetModel': {('pKey', acct_id)}}, 'set-logo restore')
        row = next(r for r in after2['class_ICAssetModel'] if r['pKey'] == acct_id)
        self.assertEqual((row['classifyName'], row['iconColorHex']), (original_logo, original_color))
        # move-group and restore
        code, moved = self.confirm(['account', 'move-group', acct_id, '--group', other_group['id']], 'move group')
        after3 = self.dump()
        self.assertOnlyChanged(after2, after3,
                               {'class_ICAssetModel': {('pKey', acct_id)}}, 'move-group')
        row = next(r for r in after3['class_ICAssetModel'] if r['pKey'] == acct_id)
        self.assertEqual(row['groupId'], other_group['id'])
        restore_group = ['account', 'move-group', acct_id]
        restore_group += ['--none'] if original_group is None else ['--group', original_group]
        code, restored = self.confirm(restore_group, 'move group restore')
        after4 = self.dump()
        self.assertOnlyChanged(after3, after4,
                               {'class_ICAssetModel': {('pKey', acct_id)}}, 'move-group restore')
        row = next(r for r in after4['class_ICAssetModel'] if r['pKey'] == acct_id)
        self.assertEqual(row['groupId'], original_group)
        # --book default reorder: swap first two entries, verify all modelType=0 rows, restore order
        rows_before = self.read({'action': 'writeContext'})['data']['sortRows']
        sort_ids = {('pKey', r['id']) for r in rows_before}
        default_order = json.loads(rows_before[0]['bookAccountIDsJson'])['default']
        swapped = list(default_order)
        swapped[0], swapped[1] = swapped[1], swapped[0]
        code, reordered = self.confirm(['account', 'reorder', '--book', 'default', '--order', ','.join(swapped)], 'reorder default')
        after5 = self.dump()
        changed = self.changed_rows(after4, after5)
        self.assertEqual(set(changed), {'class_ICAssetSortModel'})
        self.assertEqual(changed['class_ICAssetSortModel'], sort_ids)
        rows_after = self.read({'action': 'writeContext'})['data']['sortRows']
        for row in rows_after:
            self.assertEqual(json.loads(row['bookAccountIDsJson'])['default'], swapped)
        code, restored = self.confirm(['account', 'reorder', '--book', 'default', '--order', ','.join(default_order)], 'reorder default restore')
        after6 = self.dump()
        changed = self.changed_rows(after5, after6)
        self.assertEqual(set(changed), {'class_ICAssetSortModel'})
        rows_after = self.read({'action': 'writeContext'})['data']['sortRows']
        for row in rows_after:
            book = json.loads(row['bookAccountIDsJson'])
            self.assertEqual(book['default'], default_order)
        # global reorder: reverse the complete account list; every modelType=0 sort row changes
        accounts = [a['id'] for a in self.read({'action': 'writeContext'})['data']['accounts']]
        code, reordered = self.confirm(['account', 'reorder', '--order', ','.join(reversed(accounts))], 'reorder global')
        after7 = self.dump()
        changed = self.changed_rows(after6, after7)
        self.assertEqual(set(changed), {'class_ICAssetSortModel'})
        self.assertEqual(changed['class_ICAssetSortModel'], sort_ids)
        # account create appends the new pKey to every sort row and book list in the same tx
        code, created = self.confirm(['account', 'create', '--name', 'CLI-TEST-新账户', '--currency', 'CNY',
                                      '--type', 'cash', '--logo', '招商银行', '--color', '#4164BA',
                                      '--group', other_group['id'], '--balance', '12.34'], 'account create')
        new_id = created['data']['target']['id']
        after8 = self.dump()
        self.assertOnlyChanged(after7, after8,
                               {'class_ICAssetModel': {('pKey', new_id)},
                                'class_ICAssetSortModel': sort_ids}, 'account create')
        new_row = next(r for r in after8['class_ICAssetModel'] if r['pKey'] == new_id)
        self.assertEqual((new_row['accountName'], new_row['currency'], new_row['price'], new_row['classifyName'],
                          new_row['iconColorHex'], new_row['groupId'], new_row['status'], new_row['accountType'],
                          new_row['depositType'], new_row['syncStatus']),
                         ('CLI-TEST-新账户', 'CNY', '12.34', '招商银行', '#4164BA', other_group['id'], 1, 0, 1, 0))
        for row in self.read({'action': 'writeContext'})['data']['sortRows']:
            _pl, values, book = icost_accounts._sort_row(row)
            self.assertIn(new_id, values)
            for listing in book.values():
                self.assertIn(new_id, listing)
        # negative real-writer guards are exercised in test_writer_negative_guards_on_clone

    def test_writer_negative_guards_on_clone(self):
        def run_tx(text, path=None):
            target = path or self.realm
            with tempfile.TemporaryDirectory(prefix='icost-v06-tx-') as directory:
                tx = Path(directory) / 'tx.txt'
                tx.write_text(text)
                result = subprocess.run([str(WRITER), 'tx', '--realm', str(target), '--allow-copy',
                                         '--expected-sha256', sha256(target), '--tx-file', str(tx)],
                                        capture_output=True, text=True, timeout=60)
            payload = json.loads(result.stdout.strip().splitlines()[-1]) if result.stdout.strip() else {}
            return result.returncode, payload

        dump = self.dump()
        tags = dump['class_ICRecordTagModel']
        record = next(r for r in dump['class_ICRecordModel']
                      if r.get('type') == 0 and r.get('status') in (0, 1))
        type3 = next((r for r in dump['class_ICRecordModel']
                      if r.get('type') == 3 and r.get('status') in (0, 1)), None)
        sort_chart = next((r for r in dump['class_ICAssetSortModel'] if r.get('modelType') == 1), None)
        tag_pk = tags[0]['pKey']
        rec_pk = record['pKey']
        sha = sha256(self.realm)
        before = self.realm.read_bytes()

        def b64(text):
            import base64
            return base64.b64encode(text.encode()).decode()

        code, payload = run_tx(
            f"create ICRecordTagModel {tag_pk}\n"
            f"set double modifyTp 1\n"
            f"set int syncStatus 0\n"
            f"set int status 0\n"
            f"set double timestamp 1\n"
            f"set string title {b64('dup')}\n"
            f"set int index 999\n"
            f"set null groupId\n"
            f"set null colorhex\n"
            f"set bool isArchived false\n")
        self.assertNotEqual(code, 0)
        self.assertEqual(payload.get('code'), 'DUPLICATE_PKEY', payload)

        code, payload = run_tx(
            f"update ICRecordTagModel {tag_pk}\n"
            f"expect string title {b64('wrong-title')}\n"
            f"set string title {b64('changed')}\n")
        self.assertNotEqual(code, 0)
        self.assertEqual(payload.get('code'), 'LOCK_MISMATCH', payload)

        code, payload = run_tx(
            f"update ICRecordModel {rec_pk}\n"
            f"expect int type {record['type']}\n"
            f"set string tagKeys {b64('#bad-token')}\n")
        self.assertNotEqual(code, 0)
        self.assertEqual(payload.get('code'), 'INVALID_ARGUMENT', payload)

        if type3 is not None:
            code, payload = run_tx(
                f"update ICRecordModel {type3['pKey']}\n"
                f"expect int type {type3['type']}\n"
                f"set string price {b64('99')}\n")
            self.assertNotEqual(code, 0)
            self.assertEqual(payload.get('code'), 'UNSUPPORTED_RECORD_TYPE', payload)
        if sort_chart is not None:
            code, payload = run_tx(
                f"update ICAssetSortModel {sort_chart['pKey']}\n"
                f"expect int modelType {sort_chart['modelType']}\n"
                f"set string bookAccountIDsJson {b64('{}')}\n")
            self.assertNotEqual(code, 0)
            self.assertEqual(payload.get('code'), 'WRITE_SCOPE_DENIED', payload)
        # failed transactions must leave the file untouched
        self.assertEqual(sha256(self.realm), sha)
        self.assertEqual(self.realm.read_bytes(), before)

        # format 23 guard: header slots [24,24] are refused before any write
        bad = self.root / 'bad-format' / 'Data' / 'Library' / 'Application Support' / 'default.realm'
        bad.parent.mkdir(parents=True)
        shutil.copyfile(self.realm, bad)
        data = bytearray(bad.read_bytes())
        data[20] = 24
        data[21] = 24
        bad.write_bytes(bytes(data))
        bad_sha = sha256(bad)
        with patch.dict(os.environ, {'ICOST_REALM_PATH': str(bad)}):
            code, dry = self.cli(['tag', 'create', '--name', '格式守卫'], path=bad)
            self.assertEqual(code, 0, dry)
            code, result = self.cli(['tag', 'create', '--name', '格式守卫', '--plan-hash',
                                     dry['data']['planHash'], '--confirm'], path=bad)
        self.assertEqual((code, result['status'], result['code']), (1, 'error', 'FORMAT_UNSUPPORTED'))
        self.assertEqual(sha256(bad), bad_sha)
        # real writer directly reports FORMAT_UNSUPPORTED on the corrupted header
        info = subprocess.run([str(WRITER), 'info', str(bad)], capture_output=True, text=True, timeout=30)
        self.assertNotEqual(info.returncode, 0)
        self.assertEqual(json.loads(info.stdout.strip().splitlines()[-1]).get('code'), 'FORMAT_UNSUPPORTED')


if __name__ == '__main__':
    unittest.main()
