"""Offline unit tests for v0.7: saving plans, account archive/delete, and borrow/lend debt management."""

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
import copy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import icost
import icost_accounts
import icost_debt
import icost_realm
import icost_saving
from icost_reader import IcostError

BOOK_DAILY = '0E5A0000-0000-4000-8000-000000000002'
BOOK_TEST = '0E5A0000-0000-4000-8000-000000000001'
ACCT_TEST = '0E5A0000-0000-4000-8000-000000000101'
ACCT_CASH = '0E5A0000-0000-4000-8000-000000000201'
ACCT_DEBT_BORROW = '0E5A0000-0000-4000-8000-000000000202'
ACCT_DEBT_LEND = '0E5A0000-0000-4000-8000-000000000203'
GRP_COMMON = '0E5A0000-0000-4000-8000-000000000301'
SORT_ID = 'C2314454-0000-0000-0000-000000000001'


def _plist_b64(pkeys):
    import base64
    import plistlib
    objects = ['$null', {'$class': plistlib.UID(len(pkeys) + 2),
                         'NS.objects': [plistlib.UID(i + 2) for i in range(len(pkeys))]},
               *pkeys, {'$classes': ['NSArray', 'NSObject'], '$classname': 'NSArray'}]
    pl = {'$archiver': 'NSKeyedArchiver', '$objects': objects, '$top': {'root': plistlib.UID(1)}, '$version': 100000}
    return base64.b64encode(plistlib.dumps(pl, fmt=plistlib.FMT_BINARY, sort_keys=False)).decode('ascii')


class V07Fixture:
    def __init__(self):
        self.sha = 'a' * 64
        self.books = [
            {'id': BOOK_DAILY, 'title': '日常', 'status': 0, 'archived': False, 'currency': 'CNY'},
            {'id': BOOK_TEST, 'title': 'Agent CLI 测试', 'status': 0, 'archived': False, 'currency': 'CNY'},
        ]
        self.categories = [
            {'id': 'CAT-EXP', 'title': '餐饮', 'bookId': BOOK_DAILY, 'type': 0, 'level': 0,
             'parentId': None, 'status': 0, 'deleted': False, 'archived': False,
             'iconName': 'food_1', 'imageName': 'food_1', 'iconStyle': 0, 'iconColorHex': None,
             'customIconUrl': None, 'index': 0, 'isDefault': 0, 'timestamp': 0.0, 'modifyTp': 0.0, 'syncStatus': 1},
        ]
        self.accounts = [
            {'id': ACCT_TEST, 'title': 'Agent CLI 测试账户', 'currency': 'CNY', 'status': 1,
             'archived': False, 'hidden': False, 'noUsedToRecord': False, 'isNoCount': False,
             'isHiddenCount': False, 'accountType': 0, 'depositType': 1, 'rawPrice': '0',
             'preferBookKey': None, 'classifyName': '其他银行', 'iconColorHex': '', 'groupId': GRP_COMMON,
             'borrowStartTp': 1798216350280.0, 'borrowEndTp': 0.0, 'remark': '',
             'modifyTp': 1798223682264.0, 'syncStatus': 1, 'timestamp': 0.0},
            {'id': ACCT_CASH, 'title': '测试现金账户', 'currency': 'CNY', 'status': 1,
             'archived': False, 'hidden': False, 'noUsedToRecord': False, 'isNoCount': False,
             'isHiddenCount': False, 'accountType': 0, 'depositType': 1, 'rawPrice': '100',
             'preferBookKey': None, 'classifyName': '现金钱包', 'iconColorHex': None, 'groupId': None,
             'borrowStartTp': 1738035651951.0, 'borrowEndTp': 0.0, 'remark': '',
             'modifyTp': 1754577294796.0, 'syncStatus': 1, 'timestamp': 0.0},
            {'id': ACCT_DEBT_BORROW, 'title': '赖俊宏', 'currency': 'CNY', 'status': 1,
             'archived': False, 'hidden': False, 'noUsedToRecord': False, 'isNoCount': False,
             'isHiddenCount': False, 'accountType': 2, 'depositType': 0, 'rawPrice': '0',
             'preferBookKey': None, 'classifyName': '借入', 'iconColorHex': None, 'groupId': None,
             'borrowStartTp': 1734065709000.0, 'borrowEndTp': 0.0, 'remark': '',
             'modifyTp': 1734238532369.0, 'syncStatus': 1, 'timestamp': 0.0},
            {'id': ACCT_DEBT_LEND, 'title': '赖俊宏', 'currency': 'CNY', 'status': 1,
             'archived': False, 'hidden': False, 'noUsedToRecord': False, 'isNoCount': False,
             'isHiddenCount': False, 'accountType': 2, 'depositType': 1, 'rawPrice': '0',
             'preferBookKey': None, 'classifyName': '借出', 'iconColorHex': None, 'groupId': None,
             'borrowStartTp': 1734685970031.0, 'borrowEndTp': 1734772404000.0, 'remark': '24.12.21还',
             'modifyTp': 1734686010498.0, 'syncStatus': 1, 'timestamp': 0.0},
        ]
        self.asset_groups = [
            {'id': GRP_COMMON, 'title': 'Common', 'bookId': None, 'isCommon': True,
             'status': 0, 'syncStatus': 1, 'modifyTp': 0.0, 'timestamp': 0.0},
        ]
        self.sort_rows = [
            {'id': SORT_ID, 'pKey': SORT_ID, 'modelType': 0, 'status': 0, 'modifyTp': 1000.0,
             'timestamp': 1000.0, 'syncStatus': 1,
             'accountIDs': _plist_b64([ACCT_CASH, ACCT_DEBT_BORROW, ACCT_DEBT_LEND, ACCT_TEST]),
             'bookAccountIDsJson': json.dumps({'default': [ACCT_CASH, ACCT_TEST],
                                               BOOK_DAILY: [ACCT_CASH, ACCT_TEST]}, separators=(',', ':'))},
        ]
        self.records = [
            {'id': 'REC-BORROW-1', 'bookId': None, 'categoryId': None, 'amount': '500', 'currency': 'CNY',
             'type': 3, 'status': 1, 'remark': '', 'accountId': None,
             'fromAccountId': ACCT_DEBT_BORROW, 'toAccountId': ACCT_CASH, 'noCount': False, 'noBudget': False,
             'tagKeys': None, 'timestamp': 1734065709000.0, 'modifyTp': 1734238532381.0, 'syncStatus': 1,
             'financialContext': {'transferType': 0}},
            {'id': 'REC-REPAY-1', 'bookId': None, 'categoryId': None, 'amount': '500', 'currency': 'CNY',
             'type': 3, 'status': 1, 'remark': None, 'accountId': None,
             'fromAccountId': ACCT_CASH, 'toAccountId': ACCT_DEBT_BORROW, 'noCount': False, 'noBudget': False,
             'tagKeys': None, 'timestamp': 1734342931453.0, 'modifyTp': 1734342944964.0, 'syncStatus': 1,
             'financialContext': {'transferType': 0}},
        ]
        self.savings = []
        self.template_refs = []
        self.tags = []
        self.tag_groups = []
        self.fail_writer = None

    def reader(self, request):
        action = request['action']
        if action == 'doctor':
            return {'schemaVersion': 25101000101,
                    'data': {'realmReadable': True, 'realmVersion': '20.2.0', 'nodeVersion': 'v24.11.1', 'modelsCount': 26},
                    'meta': {'sourceSha256AtCapture': self.sha}}
        if action == 'savings':
            rel = {}
            for s in self.savings:
                try:
                    parsed = json.loads(s.get('relatedJson') or '{}')
                except ValueError:
                    parsed = {}
                for rid in parsed.values():
                    rec = next((r for r in self.records if r['id'] == rid), None)
                    if rec:
                        rel[rid] = copy.deepcopy(rec)
            return {'schemaVersion': 25101000101,
                    'data': {'items': copy.deepcopy(self.savings), 'relatedRecords': rel,
                             'accounts': copy.deepcopy(self.accounts)},
                    'meta': {'sourceSha256AtCapture': self.sha}}
        if action == 'debts':
            debts = [a for a in self.accounts if a.get('accountType') == 2]
            ids = {a['id'] for a in debts}
            recs = [r for r in self.records if r.get('status') in (0, 1) and (
                r.get('accountId') in ids or r.get('fromAccountId') in ids or r.get('toAccountId') in ids)]
            return {'schemaVersion': 25101000101,
                    'data': {'accounts': copy.deepcopy(debts), 'allAccounts': copy.deepcopy(self.accounts),
                             'records': copy.deepcopy(recs)},
                    'meta': {'sourceSha256AtCapture': self.sha}}
        if action == 'writeContext':
            aid = request.get('accountId')
            acct = next((a for a in self.accounts if a['id'] == aid), None) if aid else None
            acct_refs = [r for r in self.records if r.get('status') in (0, 1) and aid and (
                r.get('accountId') == aid or r.get('fromAccountId') == aid or r.get('toAccountId') == aid)]
            sid = request.get('savingId')
            sav = next((s for s in self.savings if s['id'] == sid), None) if sid else None
            sav_refs = {}
            if sav and sav.get('relatedJson'):
                for rid in json.loads(sav['relatedJson']).values():
                    r = next((x for x in self.records if x['id'] == rid), None)
                    if r:
                        sav_refs[rid] = copy.deepcopy(r)
            rmap = {rid: copy.deepcopy(next((r for r in self.records if r['id'] == rid), None))
                    for rid in (request.get('recordIds') or [])}
            return {'schemaVersion': 25101000101,
                    'data': {'books': copy.deepcopy(self.books), 'categories': copy.deepcopy(self.categories),
                             'accounts': copy.deepcopy(self.accounts), 'account': copy.deepcopy(acct),
                             'accountRefs': copy.deepcopy(acct_refs),
                             'accountTemplateRefs': copy.deepcopy(self.template_refs) if aid else [],
                             'assetGroups': copy.deepcopy(self.asset_groups),
                             'sortRows': copy.deepcopy(self.sort_rows),
                             'savings': copy.deepcopy(self.savings), 'saving': copy.deepcopy(sav),
                             'savingRefs': sav_refs, 'recordMap': rmap,
                             'tags': [], 'tagGroups': []},
                    'meta': {'sourceSha256AtCapture': self.sha}}
        raise AssertionError(f'unexpected reader action: {action}')

    def apply_tx(self, tx_path):
        if self.fail_writer:
            raise IcostError(self.fail_writer, 'Injected writer failure')
        ops = []
        for line in Path(tx_path).read_text(encoding='utf-8').splitlines():
            parts = line.split()
            if not parts:
                continue
            if parts[0] in ('create', 'update', 'delete'):
                ops.append({'op': parts[0], 'class': parts[1], 'pk': parts[2], 'expect': {}, 'set': {}})
            elif parts[0] in ('expect', 'set'):
                kind, field = parts[1], parts[2]
                if kind == 'null':
                    val = None
                elif kind == 'int':
                    val = int(parts[3])
                elif kind == 'double':
                    val = float(parts[3])
                elif kind == 'bool':
                    val = parts[3] == '1'
                elif kind == 'string':
                    import base64
                    val = '' if parts[3] == '-' else base64.b64decode(parts[3]).decode('utf-8')
                elif kind == 'binary':
                    val = '' if parts[3] == '-' else parts[3]
                ops[-1][parts[0]][field] = val
        for op in ops:
            cls, pk, sets = op['class'], op['pk'], op['set']
            if cls == 'ICSavingRecordModel':
                if op['op'] == 'create':
                    row = {'id': pk, 'archived': sets['isArchived'], **{k: v for k, v in sets.items() if k != 'isArchived'}}
                    self.savings.append(row)
                else:
                    row = next(s for s in self.savings if s['id'] == pk)
                    for k, v in sets.items():
                        row['archived' if k == 'isArchived' else k] = v
            elif cls == 'ICAssetModel':
                if op['op'] == 'create':
                    self.accounts.append({
                        'id': pk, 'title': sets['accountName'], 'currency': sets['currency'],
                        'status': sets['status'], 'archived': sets['isArchieve'], 'hidden': sets['isHidden'],
                        'noUsedToRecord': sets['noUsedToRecord'], 'isNoCount': sets['isNoCount'],
                        'isHiddenCount': sets['isHiddenCount'], 'accountType': sets['accountType'],
                        'depositType': sets['depositType'], 'rawPrice': sets['price'],
                        'preferBookKey': sets['preferBookKey'], 'classifyName': sets['classifyName'],
                        'iconColorHex': sets['iconColorHex'], 'groupId': sets['groupId'],
                        'borrowStartTp': sets['borrowStartTp'], 'borrowEndTp': sets['borrowEndTp'],
                        'remark': sets['remark'], 'modifyTp': sets['modifyTp'],
                        'syncStatus': sets['syncStatus'], 'timestamp': sets['timestamp'],
                    })
                else:
                    row = next(a for a in self.accounts if a['id'] == pk)
                    mapping = {'accountName': 'title', 'price': 'rawPrice', 'isArchieve': 'archived',
                               'isHidden': 'hidden'}
                    for k, v in sets.items():
                        row[mapping.get(k, k)] = v
            elif cls == 'ICAssetSortModel':
                row = next(s for s in self.sort_rows if s['id'] == pk)
                row.update(sets)
            elif cls == 'ICRecordModel':
                if op['op'] == 'create':
                    self.records.append({
                        'id': pk, 'bookId': sets['mutipleBookPkey'], 'categoryId': sets['typePkey'],
                        'amount': sets['price'], 'currency': sets['currency'], 'type': sets['type'],
                        'status': sets['status'], 'remark': sets['remark'], 'accountId': sets['accountID'],
                        'fromAccountId': sets['fromAccountID'], 'toAccountId': sets['toAccountID'],
                        'noCount': sets['isNotCountOutcome'], 'noBudget': sets['isNoCountBudget'],
                        'tagKeys': sets['tagKeys'], 'timestamp': sets['timestamp'],
                        'modifyTp': sets['modifyTp'], 'syncStatus': sets['syncStatus'],
                        'financialContext': {'transferType': sets['transferType']},
                    })
                else:
                    row = next(r for r in self.records if r['id'] == pk)
                    if 'status' in sets:
                        row['status'] = sets['status']
                    if 'accountID' in sets:
                        row['accountId'] = sets['accountID']
                    if 'modifyTp' in sets:
                        row['modifyTp'] = sets['modifyTp']
                    if 'syncStatus' in sets:
                        row['syncStatus'] = sets['syncStatus']
        return {'ok': True, 'op': 'tx', 'format': 23, 'schemaVersion': 25101000101}


class V07Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='icost-v07-unit-')
        self.root = Path(self.temp.name)
        self.realm = self.root / 'Data' / 'Library' / 'Application Support' / 'default.realm'
        self.realm.parent.mkdir(parents=True)
        self.realm.write_bytes(b'dummy-realm')
        self.writer = self.root / 'icost-realm-writer'
        self.writer.write_text('#!/bin/sh\nexit 0\n')
        self.writer.chmod(0o755)
        self.state = self.root / 'state'
        self.fixture = V07Fixture()
        self.fixture.sha = icost_realm.sha256_file(self.realm)
        self.patches = [
            patch.dict(os.environ, {'ICOST_REALM_PATH': str(self.realm), 'ICOST_REALM_WRITER': str(self.writer)}),
            patch('icost_realm.app_running', return_value=False),
            patch('icost_realm.capture', side_effect=lambda req, reader, _p: reader(req)),
            patch('icost_realm.run_writer', side_effect=lambda args: self.fixture.apply_tx(args[args.index('--tx-file') + 1])),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.temp.cleanup()

    def cli(self, args):
        with redirect_stdout(io.StringIO()) as out:
            code = icost.main([*args, '--json'], reader=self.fixture.reader,
                              opener=lambda u: (_ for _ in ()).throw(AssertionError('No opener')),
                              directory=self.state)
        return code, json.loads(out.getvalue())

    def confirm(self, args):
        code, dry = self.cli([*args, '--dry-run'])
        self.assertEqual((code, dry['status']), (0, 'dry-run'), dry)
        self.assertIsNone(dry['data']['backupPath'])
        code, res = self.cli([*args, '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual((code, res['status']), (0, 'confirmed'), res)
        self.assertTrue(res['data']['readbackVerified'])
        return dry, res

    # ------------------------------------------------------------ Saving tests

    def test_saving_create_all_four_types_and_guards(self):
        # Empty list first
        code, lst = self.cli(['saving', 'list'])
        self.assertEqual((code, lst['data']['total']), (0, 0))

        # Fixed
        _, r_fix = self.confirm(['saving', 'create', '--name', 'FixedPlan', '--type', 'fixed',
                                 '--amount', '100', '--cycle', 'month', '--duration', '12',
                                 '--start-date', '2026-12-01', '--enable-transfer'])
        p_fix = r_fix['data']['after']
        self.assertEqual((p_fix['planType'], p_fix['cycleType'], p_fix['continuousTime'], p_fix['targetPrice']),
                         (0, 2, '12', '1200'))
        self.assertTrue(p_fix['enableTransfer'])

        # Flex
        _, r_flex = self.confirm(['saving', 'create', '--name', 'FlexPlan', '--type', 'flex',
                                  '--target', '5000', '--start-date', '2026-12-01', '--end-date', '2027-06-01'])
        self.assertEqual((r_flex['data']['after']['planType'], r_flex['data']['after']['targetPrice']), (1, '5000'))

        # 52w
        _, r_52 = self.confirm(['saving', 'create', '--name', 'W52Plan', '--type', '52w',
                                '--amount', '10', '--delta', '10', '--start-date', '2026-12-01'])
        self.assertEqual((r_52['data']['after']['planType'], r_52['data']['after']['cycleType'],
                          r_52['data']['after']['continuousTime'], r_52['data']['after']['targetPrice']),
                         (2, 1, '52', '13780'))

        # 365d
        _, r_365 = self.confirm(['saving', 'create', '--name', 'D365Plan', '--type', '365d',
                                 '--amount', '1', '--delta', '1', '--start-date', '2026-12-01'])
        self.assertEqual((r_365['data']['after']['planType'], r_365['data']['after']['cycleType'],
                          r_365['data']['after']['continuousTime'], r_365['data']['after']['targetPrice']),
                         (3, 0, '365', '66795'))

        # Duplicate name rejected
        code, err = self.cli(['saving', 'create', '--name', 'FixedPlan', '--type', 'flex',
                              '--target', '100', '--end-date', '2027-01-01', '--dry-run'])
        self.assertEqual((code, err['code']), (1, 'SAVING_TITLE_CONFLICT'))

        # Emoji icon rejected
        code, err = self.cli(['saving', 'create', '--name', 'EmojiBad', '--type', 'flex',
                              '--target', '100', '--end-date', '2027-01-01', '--icon', 'emoji_food_1', '--dry-run'])
        self.assertEqual((code, err['code']), (1, 'ICON_STYLE_UNVERIFIED'))

        # Filter list
        code, lst = self.cli(['saving', 'list', '--type', '52w'])
        self.assertEqual([x['planName'] for x in lst['data']['items']], ['W52Plan'])

    def test_saving_deposit_withdraw_transfer_archive_delete(self):
        self.confirm(['saving', 'create', '--name', 'TripFund', '--type', 'fixed',
                      '--amount', '200', '--cycle', 'week', '--duration', '4',
                      '--start-date', '2026-12-01', '--enable-transfer'])

        # enableTransfer=true requires --from-account & --to-account (or --no-transfer)
        code, err = self.cli(['saving', 'deposit', 'TripFund', '--amount', '200',
                              '--date', '2026-12-01', '--time', '10:00', '--dry-run'])
        self.assertEqual((code, err['code']), (1, 'TRANSFER_ACCOUNTS_REQUIRED'))

        # Deposit with linked transfer
        _, dep = self.confirm(['saving', 'deposit', 'TripFund', '--amount', '200',
                               '--date', '2026-12-01', '--time', '10:00', '--note', 'week 1',
                               '--from-account', '测试现金账户', '--to-account', 'Agent CLI 测试账户',
                               '--book', '日常'])
        self.assertEqual(dep['data']['after']['savedPrice'], '200')
        self.assertEqual(dep['data']['after']['linkedTransferCount'], 1)

        # Min 1 minute interval guard
        code, err = self.cli(['saving', 'deposit', 'TripFund', '--amount', '200',
                              '--date', '2026-12-01', '--time', '10:00', '--no-transfer', '--dry-run'])
        self.assertEqual((code, err['code']), (1, 'SAVING_MIN_INTERVAL'))

        # Overdraw rejected
        code, err = self.cli(['saving', 'withdraw', 'TripFund', '--amount', '250',
                              '--date', '2026-12-01', '--time', '10:05', '--no-transfer', '--dry-run'])
        self.assertEqual((code, err['code']), (1, 'SAVING_INSUFFICIENT_BALANCE'))

        # Valid withdraw (check-in only)
        _, wd = self.confirm(['saving', 'withdraw', 'TripFund', '--amount', '50',
                              '--date', '2026-12-01', '--time', '10:05', '--note', 'partial', '--no-transfer'])
        self.assertEqual(wd['data']['after']['savedPrice'], '150')

        # Show
        code, shown = self.cli(['saving', 'show', 'TripFund'])
        self.assertEqual(code, 0)
        self.assertEqual(len(shown['data']['entries']), 2)
        self.assertEqual(shown['data']['entries'][0]['record']['fromAccount'], '测试现金账户')

        # Archive blocks deposit; unarchive restores
        self.confirm(['saving', 'archive', 'TripFund'])
        code, err = self.cli(['saving', 'deposit', 'TripFund', '--amount', '50',
                              '--date', '2026-12-01', '--time', '10:10', '--no-transfer', '--dry-run'])
        self.assertEqual((code, err['code']), (1, 'SAVING_ARCHIVED'))
        self.confirm(['saving', 'unarchive', 'TripFund'])

        # Delete with linked record requires explicit policy
        code, err = self.cli(['saving', 'delete', 'TripFund', '--dry-run'])
        self.assertEqual((code, err['code']), (1, 'SAVING_HAS_LINKED_RECORDS'))

        # Delete with --delete-records soft-deletes linked type=3 record too
        _, deleted = self.confirm(['saving', 'delete', 'TripFund', '--delete-records'])
        self.assertEqual(deleted['data']['after']['status'], 2)
        self.assertEqual(self.fixture.records[-1]['status'], 2)

    def test_saving_52w_auto_amount(self):
        self.confirm(['saving', 'create', '--name', '52W', '--type', '52w',
                      '--amount', '10', '--delta', '5', '--start-date', '2026-12-01'])
        _, d1 = self.confirm(['saving', 'deposit', '52W', '--date', '2026-12-01', '--time', '09:00'])
        self.assertEqual(d1['data']['after']['savedPrice'], '10')
        _, d2 = self.confirm(['saving', 'deposit', '52W', '--date', '2026-12-08', '--time', '09:00'])
        self.assertEqual(d2['data']['after']['savedPrice'], '25')

    # ------------------------------------------------------------ Account archive / delete

    def test_account_archive_unarchive_and_delete_guards(self):
        _, ar = self.confirm(['account', 'archive', ACCT_TEST, '--no-count'])
        self.assertTrue(ar['data']['after']['archived'])
        self.assertTrue(ar['data']['after']['isNoCount'])
        _, un = self.confirm(['account', 'unarchive', ACCT_TEST, '--count'])
        self.assertFalse(un['data']['after']['archived'])
        self.assertFalse(un['data']['after']['isNoCount'])

        # Non-zero balance rejected
        code, err = self.cli(['account', 'delete', ACCT_CASH, '--dry-run'])
        self.assertEqual((code, err['code']), (1, 'ACCOUNT_NONZERO_BALANCE'))

        # Template reference rejected
        self.fixture.template_refs = [{'id': 'TPL-1', 'name': 'Mac', 'status': 0}]
        code, err = self.cli(['account', 'delete', ACCT_TEST, '--dry-run'])
        self.assertEqual((code, err['code']), (1, 'ACCOUNT_IN_USE_TEMPLATE'))
        self.fixture.template_refs = []

        # Active plain record blocks delete unless --keep-records
        self.fixture.records.append({
            'id': 'REC-PLAIN-1', 'bookId': BOOK_DAILY, 'categoryId': 'CAT-EXP', 'amount': '0.01',
            'currency': 'CNY', 'type': 0, 'status': 1, 'remark': '', 'accountId': ACCT_TEST,
            'fromAccountId': None, 'toAccountId': None, 'noCount': False, 'noBudget': False,
            'tagKeys': None, 'timestamp': 1798216400000.0, 'modifyTp': 1798216400000.0,
            'syncStatus': 1, 'financialContext': {'transferType': 0},
        })
        code, err = self.cli(['account', 'delete', ACCT_TEST, '--dry-run'])
        self.assertEqual((code, err['code']), (1, 'ACCOUNT_IN_USE'))

        # --keep-records detaches plain record, soft-deletes account, cleans sort rows
        _, deleted = self.confirm(['account', 'delete', ACCT_TEST, '--keep-records'])
        self.assertEqual(deleted['data']['after']['status'], 2)
        rec = next(r for r in self.fixture.records if r['id'] == 'REC-PLAIN-1')
        self.assertIsNone(rec['accountId'])
        # Sort row cleaned
        _, values, book = icost_accounts._sort_row(self.fixture.sort_rows[0])
        self.assertNotIn(ACCT_TEST, values)
        self.assertNotIn(ACCT_TEST, book['default'])

        # Debt account with active transfer cannot use --keep-records
        code, err = self.cli(['account', 'delete', ACCT_DEBT_BORROW, '--keep-records', '--dry-run'])
        self.assertEqual((code, err['code']), (1, 'ACCOUNT_IN_USE_COMPLEX'))

        # Verify _plist_remove also evicted ACCT_TEST from $objects
        pl_objs = icost_accounts._sort_row(self.fixture.sort_rows[0])[0]['$objects']
        self.assertNotIn(ACCT_TEST, pl_objs)

    def test_hidden_account_archive_is_hidden_count_polarity(self):
        hidden_id = 'AAAAAAAA-1111-4111-8111-111111111111'
        self.fixture.accounts.append({
            'id': hidden_id, 'title': 'HiddenTest', 'currency': 'CNY', 'status': 1,
            'archived': False, 'hidden': True, 'noUsedToRecord': False, 'isNoCount': False,
            'isHiddenCount': True, 'accountType': 0, 'depositType': 1, 'rawPrice': '0',
            'preferBookKey': None, 'classifyName': '其他银行', 'iconColorHex': '', 'groupId': None,
            'borrowStartTp': 0.0, 'borrowEndTp': 0.0, 'remark': '',
            'modifyTp': 1000.0, 'syncStatus': 1, 'timestamp': 0.0,
        })
        _, ar = self.confirm(['account', 'archive', hidden_id, '--no-count'])
        self.assertTrue(ar['data']['after']['archived'])
        self.assertFalse(ar['data']['after']['isHiddenCount'])
        self.assertFalse(ar['data']['after']['isNoCount'])
        _, un = self.confirm(['account', 'unarchive', hidden_id, '--count'])
        self.assertFalse(un['data']['after']['archived'])
        self.assertTrue(un['data']['after']['isHiddenCount'])

    # ------------------------------------------------------------ Debt tests

    def test_debt_list_show_create_and_lifecycle(self):
        code, lst = self.cli(['debt', 'list'])
        self.assertEqual((code, lst['data']['total']), (0, 2))
        borrow_row = next(x for x in lst['data']['items'] if x['id'] == ACCT_DEBT_BORROW)
        self.assertEqual((borrow_row['kind'], borrow_row['borrowedTotal'], borrow_row['repaidTotal'], borrow_row['settled']),
                         ('borrow', '500', '500', True))

        # Ambiguous same-name disambiguation & non-debt account error
        code, err = self.cli(['debt', 'show', '赖俊宏'])
        self.assertEqual((code, err['code']), (1, 'ACCOUNT_AMBIGUOUS'))
        code, err = self.cli(['debt', 'show', '测试现金账户'])
        self.assertEqual((code, err['code']), (1, 'NOT_A_DEBT_ACCOUNT'))
        code, shown = self.cli(['debt', 'show', '赖俊宏', '--kind', 'borrow'])
        self.assertEqual((code, len(shown['data']['records'])), (0, 2))

        # Create borrow and lend accounts
        _, cb = self.confirm(['debt', 'create', '--name', '测试借入方', '--kind', 'borrow'])
        self.assertEqual((cb['data']['after']['account']['accountType'],
                          cb['data']['after']['account']['depositType'],
                          cb['data']['after']['account']['classifyName']),
                         (2, 0, '借入'))
        _, cl = self.confirm(['debt', 'create', '--name', '测试借出方', '--kind', 'lend'])
        self.assertEqual((cl['data']['after']['account']['accountType'],
                          cl['data']['after']['account']['depositType'],
                          cl['data']['after']['account']['classifyName']),
                         (2, 1, '借出'))

        # Kind mismatch guard
        code, err = self.cli(['debt', 'lend', '测试借入方', '--account', '测试现金账户', '--amount', '10', '--dry-run'])
        self.assertEqual((code, err['code']), (1, 'DEBT_KIND_MISMATCH'))

        # Borrow 30 -> repay 30 (settles borrowEndTp)
        _, b1 = self.confirm(['debt', 'borrow', '测试借入方', '--account', '测试现金账户', '--amount', '30',
                              '--date', '2026-12-26', '--time', '11:00', '--note', 'test borrow'])
        self.assertEqual((b1['data']['after']['debtAccount']['rawPrice'],
                          b1['data']['after']['counterpartyAccount']['rawPrice']),
                         ('-30', '130'))
        _, r1 = self.confirm(['debt', 'repay', '测试借入方', '--account', '测试现金账户', '--amount', '30',
                              '--date', '2026-12-26', '--time', '11:05', '--note', 'test repay'])
        self.assertEqual((r1['data']['after']['debtAccount']['rawPrice'],
                          r1['data']['after']['counterpartyAccount']['rawPrice']),
                         ('0', '100'))
        self.assertGreater(r1['data']['after']['debtAccount']['borrowEndTp'], 0)

        # Lend 25 -> collect 25
        _, l1 = self.confirm(['debt', 'lend', '测试借出方', '--account', '测试现金账户', '--amount', '25',
                              '--date', '2026-12-26', '--time', '12:00'])
        self.assertEqual((l1['data']['after']['debtAccount']['rawPrice'],
                          l1['data']['after']['counterpartyAccount']['rawPrice']),
                         ('25', '75'))
        _, c1 = self.confirm(['debt', 'collect', '测试借出方', '--account', '测试现金账户', '--amount', '25',
                              '--date', '2026-12-26', '--time', '12:05'])
        self.assertEqual((c1['data']['after']['debtAccount']['rawPrice'],
                          c1['data']['after']['counterpartyAccount']['rawPrice']),
                         ('0', '100'))
        self.assertGreater(c1['data']['after']['debtAccount']['borrowEndTp'], 0)

    def test_doctor_advertises_v07_capabilities(self):
        code, doc = self.cli(['doctor'])
        self.assertEqual(code, 0)
        wp = doc['data']['writePolicy']
        self.assertIn('saving create', wp['savingManagement']['write'])
        self.assertIn('debt borrow', wp['debtManagement']['write'])
        self.assertIn('account archive', wp['accountManagement']['extended']['directRealmCommands'])
        self.assertIn('account delete', wp['accountManagement']['extended']['directRealmCommands'])
        self.assertNotIn('account-archive', wp['unsupported'])
        self.assertNotIn('account-delete', wp['unsupported'])


if __name__ == '__main__':
    unittest.main()
