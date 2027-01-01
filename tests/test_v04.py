"""Offline unit tests for v0.4 full-auto Realm writes (icost_realm.py + CLI wiring).

No live Realm, no live iCost app, no URL openers: a fake writeContext reader,
a fake Realm writer, and patch-injected app lifecycle hooks are used.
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

import base64
from contextlib import ExitStack, redirect_stdout
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import icost
import icost_realm
from icost_reader import IcostError

DAILY_BOOK = '0E5A0000-0000-4000-8000-000000000002'
TEST_BOOK = '0E5A0000-0000-4000-8000-000000000001'
OTHER_BOOK = '0E5A0000-0000-4000-8000-000000000003'
NOW = 1798000000000.0


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def split_flags(args):
    """Parse writer flags into (set_fields, expect_fields) with schema-typed values."""
    sets, expects = {}, {}
    i = 0
    while i < len(args):
        flag = args[i]
        if flag.startswith('--set-') or flag.startswith('--expect-'):
            action, kind = flag[2:].split('-', 1)
            field = args[i + 1]
            if kind == 'null':
                value = None
                i += 2
            else:
                raw = args[i + 2]
                if kind == 'int':
                    value = int(raw)
                elif kind == 'double':
                    value = float(raw)
                elif kind == 'bool':
                    value = raw in ('1', 'true')
                else:
                    value = raw
                i += 3
            (sets if action == 'set' else expects)[field] = value
        else:
            i += 1
    return sets, expects


class RealmFixture:
    """Fake reader + state for writeContext and the four Realm write plans."""

    def __init__(self, realm_file):
        self.realm_file = Path(realm_file)
        self.sha = sha256(realm_file)
        self.calls = []
        self.changed = False
        self.writer_calls = []
        self.noop_writer = False
        self.fail_writer = None
        self.vanish_target_on_write = False
        self.app_running_flag = False
        self.quit_called = 0
        self.launch_called = 0
        self.books = [
            {'id': DAILY_BOOK, 'title': '日常', 'status': 0, 'archived': False, 'currency': None},
            {'id': TEST_BOOK, 'title': 'Agent CLI 测试', 'status': 0, 'archived': False, 'currency': None},
            {'id': OTHER_BOOK, 'title': 'Investment', 'status': 0, 'archived': False, 'currency': None},
        ]
        self.categories = [
            {'id': 'cat-food', 'title': '餐饮日常', 'bookId': DAILY_BOOK, 'status': 0, 'type': 0,
             'deleted': False, 'archived': False, 'iconName': 'color_icon_28'},
            {'id': 'cat-salary', 'title': '劳动收入', 'bookId': DAILY_BOOK, 'status': 0, 'type': 1,
             'deleted': False, 'archived': False, 'iconName': 'color_icon_0'},
            {'id': 'cat-fun', 'title': '兴趣娱乐', 'bookId': DAILY_BOOK, 'status': 0, 'type': 0,
             'deleted': False, 'archived': False, 'iconName': 'color_icon_118'},
            {'id': 'cat-other', 'title': '其他支出', 'bookId': OTHER_BOOK, 'status': 0, 'type': 0,
             'deleted': False, 'archived': False, 'iconName': 'color_icon_1'},
        ]
        self.accounts = [
            self.account('acc-cny', 'Test Account CNY', 'CNY', '0', modifyTp=100.0),
            self.account('acc-cny2', 'Test Account CNY 2', 'CNY', '5.25', modifyTp=101.0),
            self.account('acc-usd', 'Test Account USD', 'USD', '3.5', modifyTp=102.0),
            self.account('acc-jpy', 'Test Account JPY', 'JPY', '100', modifyTp=103.0),
            self.account('acc-hkd', 'Test Account HKD', 'HKD', '7', modifyTp=104.0),
            self.account('acc-hidden', 'Hidden Account', 'CNY', '0', modifyTp=105.0, hidden=True),
            self.account('acc-archived', 'Archived Account', 'CNY', '0', modifyTp=106.0, archived=True),
            self.account('acc-closed', 'Closed Account', 'CNY', '0', modifyTp=107.0, status=0),
        ]
        self.anchors = {}
        self.touch = {'acc-cny': {'id': 'REC1', 'price': '12', 'modifyTp': 1796000000000.0,
                                  'syncStatus': 1, 'status': 0}}
        self.future_record_count = 0
        self.future_anchor_count = 0
        self.currency_rates = {'base': 'CNY', 'rates': {'usd': 0.1495, 'hkd': 1.08, 'jpy': 20.5},
                               'sourceModelId': 'cur-model-1', 'sourceTimestamp': 1.0}
        self.records = {}
        self.add_record(self.record('REC1'))
        self.add_record(self.record('REC-TRANSFER', type=3, accountId=None))
        self.add_record(self.record('REC-ANCHOR', type=2, accountId='acc-cny', categoryId=None,
                                    categoryIconTitle='金额调整', categoryIconName='金额调整',
                                    remark='Adjust the amount to ¥0'))
        self.add_record(self.record('REC-CLAIM', financialContext={'claimStatusType': 1, 'claimId': 'claim-1'}))
        self.add_record(self.record('REC-CLAIM-PARTIAL', financialContext={'claimStatusType': 3, 'claimId': 'claim-3'}))
        self.add_record(self.record('REC-CLAIM-SHARED', financialContext={'claimStatusType': 0, 'claimId': 'claim-shared'}))
        self.add_record(self.record('REC-CLAIM-SHARED-4', type=4, financialContext={'claimStatusType': 1, 'claimId': 'claim-shared'}))
        self.add_record(self.record('REC-INCOME-CLAIM', type=1, financialContext={'claimStatusType': 0, 'claimId': 'claim-inc'}))
        self.add_record(self.record('REC-CANCELLED-CLAIM', fromAccountId='acc-cny',
                                    financialContext={'claimStatusType': 0, 'claimId': 'CLM-CANC', 'isCustomClaim': False, 'realClaimPrice': None}))
        self.add_record(self.record('REC-REFUND', financialContext={'refundPrice': '2.00'}))
        self.add_record(self.record('REC-FEE', financialContext={'feePrice': '1.00'}))
        self.add_record(self.record('REC-INSTALL', financialContext={'totalInstallmentCount': 3}))
        self.add_record(self.record('REC-LINK', fromAccountId='acc-cny'))
        self.add_record(self.record('REC-LINK-TO', toAccountId='acc-cny'))
        self.add_record(self.record('REC-LINK-MISMATCH', fromAccountId='acc-cny2'))
        self.add_record(self.record('REC-INCOME-LINK', type=1, fromAccountId='acc-cny'))
        self.add_record(self.record('REC-DELETED', status=2))
        self.add_record(self.record('REC-USD', currency='USD', rates='{"CNY":{"USD":0.1495},"USD":{"USD":1}}',
                                    accountId='acc-usd'))
        self.add_record(self.record('REC-TESTBOOK', bookId=TEST_BOOK, categoryId=None, accountId=None,
                                    remark='icost-cli-poc:abc'))
        self.add_record(self.record('REC-INCOME', type=1, categoryId='cat-salary',
                                    categoryIconTitle='劳动收入', categoryIconName='color_icon_0'))

    @staticmethod
    def account(pk, title, currency, price, **overrides):
        row = {'id': pk, 'title': title, 'currency': currency, 'rawPrice': price, 'status': 1,
               'archived': False, 'hidden': False, 'noUsedToRecord': False, 'accountType': 0,
               'depositType': 1, 'preferBookKey': None, 'modifyTp': 100.0, 'syncStatus': 1}
        row.update(overrides)
        return row

    @staticmethod
    def record(pk, **overrides):
        row = {'id': pk, 'bookId': DAILY_BOOK, 'categoryId': 'cat-food', 'categoryIconTitle': '餐饮日常',
               'categoryIconName': 'color_icon_28', 'amount': '12', 'currency': 'CNY',
               'rates': '{"CNY":{"CNY":1}}', 'accountId': 'acc-cny',
               'remark': 'icost-cli:req-' + pk.lower() + '\nlunch', 'timestamp': 1796000000000.0,
               'modifyTp': 1796000000000.0, 'syncStatus': 1, 'status': 0, 'type': 0,
               'noCount': False, 'noBudget': False, 'fromAccountId': None, 'toAccountId': None,
               'financialContext': {'claimStatusType': 0, 'refundStatusType': 0, 'transferType': 0,
                                    'combinationFlag': 0, 'totalInstallmentCount': 0,
                                    'currentInstallmentIndex': 0, 'isCustomClaim': False,
                                    'isOriginInstallment': False, 'isAutoRecord': False,
                                    'isNotCountAsset': False, 'feePrice': None, 'discountPrice': None,
                                    'refundPrice': None, 'claimId': None, 'refundRelatedPkey': None,
                                    'feeRelatedPkey': None, 'discountRelatedPkey': None,
                                    'installmentPKey': None, 'originalInstallmentPKey': None,
                                    'combinationRelatedPkey': None, 'autoAccountKey': None,
                                    'extraPrice': None}}
        row.update(overrides)
        return row

    def add_record(self, row):
        self.records[row['id']] = row

    def account_by_id(self, pk):
        return next((a for a in self.accounts if a['id'] == pk), None)

    def write_context(self, request):
        data = {'books': copy.deepcopy(self.books), 'categories': copy.deepcopy(self.categories),
                'accounts': copy.deepcopy(self.accounts), 'record': None, 'account': None,
                'touchRecord': None, 'anchors': [], 'currencyRates': copy.deepcopy(self.currency_rates),
                'futureRecordCount': None, 'futureAnchorCount': None}
        if 'recordId' in request:
            rec = self.records.get(request['recordId'])
            data['record'] = copy.deepcopy(rec) if rec else None
            cid = (rec.get('financialContext') or {}).get('claimId') if rec else None
            if cid:
                data['claimGroup'] = [copy.deepcopy(r) for r in self.records.values()
                                      if (r.get('financialContext') or {}).get('claimId') == cid]
        if 'accountId' in request:
            acct = self.account_by_id(request['accountId'])
            data['account'] = copy.deepcopy(acct) if acct else None
            if acct:
                data['touchRecord'] = copy.deepcopy(self.touch.get(request['accountId']))
                anchors = sorted(self.anchors.get(request['accountId'], []), key=lambda a: -a['timestamp'])
                data['anchors'] = copy.deepcopy(anchors[:5])
                if 'nowEpochMs' in request:
                    data['futureRecordCount'] = self.future_record_count
                    data['futureAnchorCount'] = self.future_anchor_count
        return data

    def __call__(self, request):
        self.calls.append(copy.deepcopy(request))
        if request.get('action') == 'doctor':
            return {'data': {'realmReadable': True}, 'meta': {'appVersion': '4.7.0', 'schemaVersion': 25101000101}}
        if request.get('action') != 'writeContext':
            raise AssertionError('Unexpected reader action: ' + str(request.get('action')))
        return {'data': self.write_context(request),
                'meta': {'sourceSha256AtCapture': self.sha, 'sourceChangedAfterCapture': self.changed,
                         'appVersion': '4.7.0', 'schemaVersion': 25101000101}}

    def _apply_update(self, args):
        cls = args[args.index('--class') + 1]
        pk = args[args.index('--pKey') + 1]
        sets, _expects = split_flags(args)
        if cls == 'ICRecordModel':
            rec = self.records[pk]
            mapping = {'price': 'amount', 'mutipleBookPkey': 'bookId', 'typePkey': 'categoryId',
                       'typeIconTitle': 'categoryIconTitle', 'typeIconName': 'categoryIconName',
                       'accountID': 'accountId', 'fromAccountID': 'fromAccountId', 'toAccountID': 'toAccountId'}
            for field, value in sets.items():
                rec[mapping.get(field, field)] = value
            if 'accountID' in sets and sets['accountID'] is None:
                rec['accountId'] = None
        elif cls == 'ICAssetModel':
            acct = self.account_by_id(pk)
            if 'accountName' in sets:
                acct['title'] = sets['accountName']
            for field in ('modifyTp', 'syncStatus'):
                if field in sets:
                    acct[field] = sets[field]
            touch_pk = args[args.index('--touch-pKey') + 1] if '--touch-pKey' in args else None
            if touch_pk:
                # Same-value price touch only; no business field changes.
                pass
            if self.vanish_target_on_write:
                self.accounts = [a for a in self.accounts if a['id'] != pk]
                self.touch.pop(pk, None)

    def _apply_anchor(self, args):
        pk = args[args.index('--pKey') + 1]
        account_pk = args[args.index('--account-pKey') + 1]
        fields, _expects = split_flags(args)
        acct = self.account_by_id(account_pk)
        anchor = {
            'id': pk, 'bookId': fields.get('mutipleBookPkey'), 'categoryId': fields.get('typePkey'),
            'amount': fields.get('price'), 'currency': fields.get('currency'), 'type': fields.get('type'),
            'status': fields.get('status'), 'remark': fields.get('remark'),
            'accountId': fields.get('accountID'), 'fromAccountId': fields.get('fromAccountID'),
            'toAccountId': fields.get('toAccountID'), 'timestamp': fields.get('timestamp'),
            'modifyTp': fields.get('modifyTp'), 'syncStatus': fields.get('syncStatus'),
            'noCount': False, 'noBudget': False,
            'financialContext': {'assetUpdateType': fields.get('assetUpdateType'),
                                 'claimStatusType': fields.get('claimStatusType'),
                                 'refundStatusType': fields.get('refundStatusType'),
                                 'transferType': fields.get('transferType'),
                                 'totalInstallmentCount': fields.get('totalInstallmentCount'),
                                 'currentInstallmentIndex': fields.get('currentInstallmentIndex')},
        }
        acct['rawPrice'] = fields.get('price')
        self.anchors.setdefault(account_pk, []).insert(0, anchor)

    def _apply_tx(self, path):
        mapping = {'price': 'amount', 'mutipleBookPkey': 'bookId', 'typePkey': 'categoryId',
                   'typeIconTitle': 'categoryIconTitle', 'typeIconName': 'categoryIconName',
                   'accountID': 'accountId', 'fromAccountID': 'fromAccountId', 'toAccountID': 'toAccountId',
                   'isNotCountOutcome': 'noCount', 'isNoCountBudget': 'noBudget'}
        lines = Path(path).read_text(encoding='utf-8').splitlines()
        ops, current = [], None
        for line in lines:
            parts = line.split(' ')
            if parts[0] in ('update', 'create', 'delete'):
                current = {'op': parts[0], 'cls': parts[1], 'pk': parts[2], 'set': {}, 'expect': {}}
                ops.append(current)
            else:
                action, kind, name = parts[0], parts[1], parts[2]
                token = parts[3] if len(parts) > 3 else ''
                if kind == 'null':
                    val = None
                elif kind == 'bool':
                    val = token in ('1', 'true')
                elif kind == 'int':
                    val = int(token)
                elif kind == 'double':
                    val = float(token)
                elif kind == 'string':
                    val = '' if token == '-' else base64.b64decode(token).decode('utf-8')
                else:
                    val = token
                current[action][name] = val
        for op in ops:
            if op['op'] == 'update' and op['cls'] == 'ICRecordModel':
                rec = self.records[op['pk']]
                for name, expected in op['expect'].items():
                    if name == 'discountPrice':
                        actual = (rec.get('financialContext') or {}).get('discountPrice')
                    else:
                        actual = rec.get(mapping.get(name, name))
                    if isinstance(expected, (int, float)) and not isinstance(expected, bool) and isinstance(actual, (int, float)):
                        equal = float(expected) == float(actual)
                    else:
                        equal = (expected or None) == (actual or None) if name in ('mutipleBookPkey', 'accountID', 'fromAccountID', 'toAccountID') else expected == actual
                    if not equal:
                        raise IcostError('LOCK_MISMATCH', f'{name} expected {expected!r} actual {actual!r}')
                for field, value in op['set'].items():
                    rec[mapping.get(field, field)] = value

    def fake_writer(self, args):
        self.writer_calls.append(list(args))
        if self.fail_writer:
            raise IcostError(self.fail_writer, 'simulated writer failure')
        op = args[0]
        if op == 'update' and not self.noop_writer:
            self._apply_update(args)
        elif op == 'tx' and not self.noop_writer:
            self._apply_tx(args[args.index('--tx-file') + 1])
        elif op == 'create-balance-anchor' and not self.noop_writer:
            self._apply_anchor(args)
        return {'ok': True, 'op': op, 'format': 23, 'schemaVersion': 25101000101,
                'headerAfter': {'slots': [23, 23]}, 'sha256Before': self.sha}


class V04Tests(unittest.TestCase):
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
        return self.run_cli([*args, '--plan-hash', dry['data']['planHash'], '--confirm'])

    # ------------------------------------------------------------------ doctor / policy

    def test_doctor_advertises_direct_realm_writes_and_keeps_legacy_policy(self):
        code, result = self.run_cli(['doctor'])
        self.assertEqual(code, 0)
        policy = result['data']['writePolicy']
        self.assertFalse(policy['accountManagement']['write'])
        self.assertFalse(policy['accountManagement']['officialUrlWrite'])
        self.assertEqual(policy['accountManagement']['directRealmAccountCommands'],
                         ['account rename', 'account balance-adjust'])
        self.assertTrue(policy['realBooksAllowed'])
        self.assertTrue(policy['requiresConfirmation'])
        self.assertEqual(policy['directRealmWriteVerification'], 'live-verified-dedicated-test-account-and-poc-book')
        realm = policy['directRealmWrites']
        self.assertEqual((realm['fileFormat'], realm['schemaVersion']), (23, 26081900101))
        self.assertEqual(realm['schemaVersions'], [25101000101, 26081900101])
        self.assertEqual(realm['defaultMode'], 'dry-run')
        self.assertTrue(realm['preWriteFullDataBackup'])
        self.assertTrue(realm['formatUpgradeDisabled'])
        self.assertFalse(realm['urlsOpened'])
        for name in ('record edit', 'record delete', 'account rename', 'account balance-adjust'):
            self.assertEqual(realm['capabilities'][name]['status'], 'live-verified')
        self.assertNotIn('edit', policy['unsupported'])
        self.assertNotIn('delete', policy['unsupported'])
        self.assertNotIn('account-create', policy['unsupported'])
        self.assertIn('account-create-live-sync', policy['unsupported'])
        self.assertEqual(self.fixture.writer_calls, [])
        self.assertFalse(self.directory.exists())
        self.assertEqual(self.urls, [])

    def test_legacy_accounts_subcommands_remain_invalid(self):
        for action in ('create', 'edit', 'archive', 'delete', 'adjust-balance'):
            code, result = self.run_cli(['accounts', action])
            self.assertEqual((code, result['code']), (1, 'INVALID_ARGUMENTS'))
        self.assertEqual(self.urls, [])

    # ------------------------------------------------------------------ record edit

    def test_record_edit_dry_run_defaults_and_does_not_write_or_dispatch(self):
        code, result = self.run_cli(['record', 'edit', 'REC1', '--amount', '15.5', '--note', 'dinner'])
        self.assertEqual(code, 0)
        data = result['data']
        self.assertEqual(result['status'], 'dry-run')
        self.assertEqual(data['changes'][0], {'field': 'amount', 'from': '12', 'to': '15.5'})
        self.assertEqual(data['after']['amount'], '15.5')
        self.assertEqual(data['after']['remark'], 'icost-cli:req-rec1\ndinner')
        self.assertEqual(data['after']['syncStatus'], 0)
        self.assertEqual(data['after']['modifyTp'], NOW)
        self.assertEqual(data['planHash'], icost_realm._plan_hash({
            'kind': 'record-edit', 'targetId': 'REC1',
            'before': icost_realm._record_core(self.fixture.records['REC1']),
            'after': icost_realm._record_core({**self.fixture.records['REC1'], 'amount': '15.5', 'remark': 'icost-cli:req-rec1\ndinner'})}))
        self.assertFalse(data['directRealmWrite'] is False)
        self.assertTrue(data['openedUrl'] is False)
        self.assertTrue(data['wouldWrite'])
        self.assertTrue(data['requiresConfirm'])
        self.assertFalse(data['readbackVerified'])
        self.assertIsNone(data['backupPath'])
        self.assertEqual(self.fixture.writer_calls, [])
        self.assertFalse(self.directory.exists())
        self.assertEqual(self.urls, [])

    def test_record_edit_requires_a_change_and_rejects_conflicting_options(self):
        code, result = self.run_cli(['record', 'edit', 'REC1'])
        self.assertEqual((code, result['code']), (1, 'INVALID_ARGUMENTS'))
        code, result = self.run_cli(['record', 'edit', 'REC1', '--account', 'acc-cny2', '--clear-account'])
        self.assertEqual((code, result['code']), (1, 'INVALID_ARGUMENTS'))

    def test_record_edit_rejects_complex_records(self):
        cases = [('REC-TRANSFER', 'EDIT_UNSUPPORTED_RECORD'), ('REC-ANCHOR', 'EDIT_UNSUPPORTED_RECORD'),
                 ('REC-CLAIM', 'EDIT_UNSUPPORTED_RECORD'), ('REC-CLAIM-PARTIAL', 'EDIT_UNSUPPORTED_RECORD'),
                 ('REC-CLAIM-SHARED', 'EDIT_UNSUPPORTED_RECORD'), ('REC-INCOME-CLAIM', 'EDIT_UNSUPPORTED_RECORD'),
                 ('REC-REFUND', 'EDIT_UNSUPPORTED_RECORD'), ('REC-FEE', 'EDIT_UNSUPPORTED_RECORD'),
                 ('REC-INSTALL', 'EDIT_UNSUPPORTED_RECORD'), ('REC-LINK-TO', 'EDIT_UNSUPPORTED_RECORD'),
                 ('REC-LINK-MISMATCH', 'EDIT_UNSUPPORTED_RECORD'), ('REC-INCOME-LINK', 'EDIT_UNSUPPORTED_RECORD'),
                 ('REC-DELETED', 'RECORD_NOT_ACTIVE')]
        for record_id, code_name in cases:
            with self.subTest(record_id=record_id):
                code, result = self.run_cli(['record', 'edit', record_id, '--amount', '13'])
                self.assertEqual((code, result['code']), (1, code_name), result)
        code, result = self.run_cli(['record', 'edit', 'MISSING', '--amount', '13'])
        self.assertEqual((code, result['code']), (1, 'NOT_FOUND'))

    def test_record_edit_cancelled_claim_and_from_account_expense(self):
        # 1. Amount edit on standalone cancelled_like type=0 (claimStatusType=0, claimId, fromAccountId)
        code, dry = self.run_cli(['record', 'edit', 'REC-CANCELLED-CLAIM', '--amount', '29.90'])
        self.assertEqual(code, 0, dry)
        self.assertEqual(dry['data']['changes'], [{'field': 'amount', 'from': '12', 'to': '29.9'}])
        self.assertTrue(any('claimId' in w for w in dry['data']['warnings']))
        code, res = self.run_cli(['record', 'edit', 'REC-CANCELLED-CLAIM', '--amount', '29.90',
                                  '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual(code, 0, res)
        self.assertTrue(res['data']['readbackVerified'])
        self.assertEqual(self.fixture.writer_calls[0][0], 'update')
        rec = self.fixture.records['REC-CANCELLED-CLAIM']
        self.assertEqual((rec['amount'], rec['accountId'], rec['fromAccountId']), ('29.9', 'acc-cny', 'acc-cny'))
        self.assertEqual((rec['financialContext']['claimId'], rec['financialContext']['claimStatusType'],
                          rec['financialContext']['isCustomClaim'], rec['financialContext']['realClaimPrice']),
                         ('CLM-CANC', 0, False, None))

        # 2. Account change syncs both accountID and legacy fromAccountID via tx while preserving claim metadata
        code, dry2 = self.run_cli(['record', 'edit', 'REC-CANCELLED-CLAIM', '--account', 'acc-cny2'])
        self.assertEqual(code, 0, dry2)
        self.assertEqual(dry2['data']['changes'], [{'field': 'account', 'from': 'Test Account CNY', 'to': 'Test Account CNY 2'}])
        self.assertTrue(any('fromAccountID' in w for w in dry2['data']['warnings']))
        code, res2 = self.run_cli(['record', 'edit', 'REC-CANCELLED-CLAIM', '--account', 'acc-cny2',
                                   '--plan-hash', dry2['data']['planHash'], '--confirm'])
        self.assertEqual(code, 0, res2)
        self.assertTrue(res2['data']['readbackVerified'])
        self.assertEqual(self.fixture.writer_calls[1][0], 'tx')
        self.assertEqual((rec['accountId'], rec['fromAccountId']), ('acc-cny2', 'acc-cny2'))
        self.assertEqual((rec['financialContext']['claimId'], rec['financialContext']['claimStatusType']), ('CLM-CANC', 0))

        # 3. --clear-account clears both accountID and legacy fromAccountID
        code, dry3 = self.run_cli(['record', 'edit', 'REC-LINK', '--clear-account'])
        self.assertEqual(code, 0, dry3)
        code, res3 = self.run_cli(['record', 'edit', 'REC-LINK', '--clear-account',
                                   '--plan-hash', dry3['data']['planHash'], '--confirm'])
        self.assertEqual(code, 0, res3)
        self.assertTrue(res3['data']['readbackVerified'])
        self.assertIsNone(self.fixture.records['REC-LINK']['accountId'])
        self.assertIsNone(self.fixture.records['REC-LINK']['fromAccountId'])

    def test_record_edit_amount_uses_exact_currency_precision(self):
        code, result = self.run_cli(['record', 'edit', 'REC1', '--amount', '12.001'])
        self.assertEqual((code, result['code']), (1, 'INVALID_AMOUNT'))
        code, result = self.run_cli(['record', 'edit', 'REC1', '--amount', '0'])
        self.assertEqual((code, result['code']), (1, 'INVALID_AMOUNT'))
        code, result = self.run_cli(['record', 'edit', 'REC1', '--amount', '12.50'])
        self.assertEqual((code, result['data']['after']['amount']), (0, '12.5'))
        code, result = self.run_cli(['record', 'edit', 'REC1', '--amount', '12'])
        self.assertEqual((code, result['code']), (1, 'NO_CHANGE'))

    def test_record_edit_date_time_use_shanghai_timezone(self):
        code, result = self.run_cli(['record', 'edit', 'REC1', '--date', '2026-01-02', '--time', '03:04'])
        self.assertEqual(code, 0)
        after = result['data']['after']
        self.assertEqual((after['date'], after['time']), ('2026-01-02', '03:04'))
        self.assertEqual(after['timestamp'], 1767294240000.0)
        for bad in (['--date', '2026-02-30'], ['--time', '24:00'], ['--date', '2026/01/02']):
            code, result = self.run_cli(['record', 'edit', 'REC1', *bad])
            self.assertEqual(code, 1)
            self.assertIn(result['code'], ('INVALID_DATE', 'INVALID_TIME'))

    def test_record_edit_currency_change_builds_rates_from_cny_default_rates(self):
        code, result = self.run_cli(['record', 'edit', 'REC1', '--currency', 'usd', '--account', 'acc-usd'])
        self.assertEqual(code, 0, result)
        after = result['data']['after']
        self.assertEqual((after['currency'], after['rates'], after['accountId']),
                         ('USD', '{"CNY":{"USD":0.1495},"USD":{"USD":1}}', 'acc-usd'))
        code, result = self.run_cli(['record', 'edit', 'REC-USD', '--currency', 'CNY', '--clear-account'])
        self.assertEqual(code, 0, result)
        self.assertEqual((result['data']['after']['currency'], result['data']['after']['rates'],
                          result['data']['after']['accountId']), ('CNY', '{"CNY":{"CNY":1}}', None))

    def test_record_edit_cross_currency_change_and_missing_rate(self):
        # v0.5: changing currency on the same CNY account is a supported cross-currency edit.
        code, result = self.run_cli(['record', 'edit', 'REC1', '--currency', 'USD'])
        self.assertEqual(code, 0, result)
        self.assertEqual((result['data']['after']['currency'], result['data']['after']['rates'],
                          result['data']['after']['accountId']),
                         ('USD', '{"CNY":{"USD":0.1495}}', 'acc-cny'))
        self.assertTrue(result['data']['exchangeRate']['required'])
        self.assertEqual(result['data']['exchangeRate']['source'], 'icost-currency-table')
        self.assertEqual(result['data']['exchangeRate']['conversion']['accountAmount'], '80.27')
        code, result = self.run_cli(['record', 'edit', 'REC1', '--currency', 'EUR', '--clear-account'])
        self.assertEqual((code, result['code']), (1, 'UNSUPPORTED_CURRENCY'))
        self.fixture.currency_rates = None
        code, result = self.run_cli(['record', 'edit', 'REC1', '--currency', 'USD', '--clear-account'])
        self.assertEqual((code, result['code']), (1, 'UNSUPPORTED_CURRENCY'))
        code, result = self.run_cli(['record', 'edit', 'REC1', '--currency', 'USD'])
        self.assertEqual((code, result['code']), (1, 'UNSUPPORTED_CURRENCY'))
        # An explicit --rate works on a CNY account even without the iCost currency table.
        code, result = self.run_cli(['record', 'edit', 'REC1', '--currency', 'USD', '--rate', '7.05'])
        self.assertEqual(code, 0, result)
        self.assertEqual(result['data']['after']['rates'], '{"CNY":{"USD":0.14184397163120566}}')

    def test_record_edit_account_selection_rules(self):
        for selector, code_name in (('acc-hidden', 'NOT_FOUND'), ('acc-archived', 'NOT_FOUND'),
                                    ('acc-closed', 'NOT_FOUND'), ('acc-jpy', 'ACCOUNT_CURRENCY_MISMATCH')):
            with self.subTest(selector=selector):
                code, result = self.run_cli(['record', 'edit', 'REC1', '--account', selector])
                self.assertEqual((code, result['code']), (1, code_name), result)
        code, result = self.run_cli(['record', 'edit', 'REC1', '--account', 'Test Account CNY 2'])
        self.assertEqual(code, 0)
        self.assertEqual(result['data']['after']['accountId'], 'acc-cny2')
        code, result = self.run_cli(['record', 'edit', 'REC1', '--clear-account'])
        self.assertEqual(code, 0)
        self.assertIsNone(result['data']['after']['accountId'])
        self.assertEqual(result['data']['changes'], [{'field': 'account', 'from': 'Test Account CNY', 'to': None}])

    def test_record_edit_protected_test_book_stays_account_free_and_book_move_needs_category(self):
        code, result = self.run_cli(['record', 'edit', 'REC-TESTBOOK', '--account', 'acc-cny'])
        self.assertEqual((code, result['code']), (1, 'WRITE_SCOPE_DENIED'))
        code, result = self.run_cli(['record', 'edit', 'REC1', '--book', 'Investment'])
        self.assertEqual((code, result['code']), (1, 'CATEGORY_BOOK_MISMATCH'))
        code, result = self.run_cli(['record', 'edit', 'REC1', '--book', 'Investment', '--category', 'cat-other'])
        self.assertEqual(code, 0, result)
        self.assertEqual((result['data']['after']['bookId'], result['data']['after']['categoryId'],
                          result['data']['after']['category']), (OTHER_BOOK, 'cat-other', '其他支出'))

    def test_record_edit_confirm_writes_and_verifies_readback(self):
        code, result = self.confirm(['record', 'edit', 'REC1', '--amount', '15.5', '--note', 'dinner'])
        self.assertEqual(code, 0, result)
        self.assertEqual(result['status'], 'confirmed')
        data = result['data']
        self.assertTrue(data['readbackVerified'])
        self.assertEqual((data['format'], data['schemaVersion']), (23, 25101000101))
        self.assertEqual(data['after']['amount'], '15.5')
        self.assertEqual(data['readback']['record']['amount'], '15.5')
        self.assertEqual(self.fixture.records['REC1']['amount'], '15.5')
        self.assertEqual(self.fixture.records['REC1']['remark'], 'icost-cli:req-rec1\ndinner')
        self.assertEqual(self.fixture.records['REC1']['modifyTp'], NOW)
        self.assertEqual(self.fixture.records['REC1']['syncStatus'], 0)
        self.assertTrue(Path(data['backupPath']).is_dir())
        self.assertTrue(Path(data['backupManifestPath']).is_file())
        self.assertTrue((Path(data['backupPath']) / 'Data' / 'Library' / 'Application Support' / 'default.realm').is_file())
        self.assertTrue((Path(data['backupPath']) / 'Data' / 'Documents' / 'note.txt').is_file())
        args = self.fixture.writer_calls[0]
        self.assertEqual(args[:4], ['update', '--realm', str(self.realm), '--allow-copy'])
        self.assertIn('--expected-sha256', args)
        self.assertEqual(args[args.index('--expected-sha256') + 1], self.fixture.sha)
        sets, _expects = split_flags(args)
        self.assertEqual(sets['price'], '15.5')
        self.assertEqual(sets['remark'], 'icost-cli:req-rec1\ndinner')
        self.assertEqual(sets['syncStatus'], 0)
        self.assertIsInstance(sets['modifyTp'], float)
        self.assertEqual(self.urls, [])
        self.assertFalse(data['openedUrl'])
        self.assertEqual(data['appWasRunning'], False)

    def test_record_edit_confirm_refuses_running_app_unless_quit_or_restart(self):
        self.fixture.app_running_flag = True
        code, result = self.run_cli(['record', 'edit', 'REC1', '--amount', '15', '--confirm'])
        self.assertEqual((code, result['code']), (1, 'APP_RUNNING'))
        self.assertEqual(self.fixture.writer_calls, [])
        self.assertFalse((self.directory / 'backups').exists())
        code, result = self.confirm(['record', 'edit', 'REC1', '--amount', '15'])
        self.assertEqual((code, result['code']), (1, 'APP_RUNNING'))
        dry = self.run_cli(['record', 'edit', 'REC1', '--amount', '15', '--dry-run'])[1]
        code, result = self.run_cli(['record', 'edit', 'REC1', '--amount', '15', '--plan-hash',
                                     dry['data']['planHash'], '--confirm', '--restart-app'])
        self.assertEqual(code, 0, result)
        self.assertEqual((self.fixture.quit_called, self.fixture.launch_called), (1, 1))
        self.assertEqual((result['data']['appWasRunning'], result['data']['appQuit'],
                          result['data']['appRestarted']), (True, True, True))

    def test_record_edit_confirm_quit_app_leaves_app_closed(self):
        self.fixture.app_running_flag = True
        dry = self.run_cli(['record', 'edit', 'REC1', '--amount', '15', '--dry-run'])[1]
        code, result = self.run_cli(['record', 'edit', 'REC1', '--amount', '15', '--plan-hash',
                                     dry['data']['planHash'], '--confirm', '--quit-app'])
        self.assertEqual(code, 0, result)
        self.assertEqual((self.fixture.quit_called, self.fixture.launch_called), (1, 0))
        self.assertEqual((result['data']['appQuit'], result['data']['appRestarted']), (True, False))

    def test_record_edit_plan_hash_mismatch_and_bad_plan_hash(self):
        code, result = self.run_cli(['record', 'edit', 'REC1', '--amount', '15', '--plan-hash', '0' * 64, '--confirm'])
        self.assertEqual((code, result['code']), (1, 'PLAN_CHANGED'))
        code, result = self.run_cli(['record', 'edit', 'REC1', '--amount', '15', '--plan-hash', 'XYZ', '--dry-run'])
        self.assertEqual((code, result['code']), (1, 'INVALID_ARGUMENTS'))
        self.assertEqual(self.fixture.writer_calls, [])
        self.assertFalse((self.directory / 'backups').exists())

    def test_record_edit_readback_mismatch_returns_pending(self):
        self.fixture.noop_writer = True
        code, result = self.confirm(['record', 'edit', 'REC1', '--amount', '15'])
        self.assertEqual((code, result['status'], result['code']), (2, 'pending', 'READBACK_MISMATCH'))
        self.assertFalse(result['data']['readbackVerified'])
        self.assertTrue(result['data']['diffs'])
        self.assertTrue(Path(result['data']['backupPath']).is_dir())

    def test_record_edit_writer_error_propagates_and_backup_exists(self):
        self.fixture.fail_writer = 'REALM_CHANGED'
        code, result = self.confirm(['record', 'edit', 'REC1', '--amount', '15'])
        self.assertEqual((code, result['status'], result['code']), (1, 'error', 'REALM_CHANGED'))
        self.assertEqual(self.fixture.records['REC1']['amount'], '12')

    def test_record_edit_source_changed_after_capture_refused(self):
        self.fixture.changed = True
        code, result = self.run_cli(['record', 'edit', 'REC1', '--amount', '15'])
        self.assertEqual((code, result['code']), (1, 'SOURCE_CHANGED'))

    def test_record_edit_operation_lock_busy(self):
        import fcntl
        import os
        self.directory.mkdir(mode=0o700)
        fd = os.open(self.directory / 'operations.lock', os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            dry = self.run_cli(['record', 'edit', 'REC1', '--amount', '15', '--dry-run'])[1]
            code, result = self.run_cli(['record', 'edit', 'REC1', '--amount', '15', '--plan-hash',
                                         dry['data']['planHash'], '--confirm'])
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        self.assertEqual((code, result['code']), (1, 'OPERATION_BUSY'))

    # ------------------------------------------------------------------ record delete

    def test_record_delete_dry_run_and_confirm(self):
        code, dry = self.run_cli(['record', 'delete', 'REC1', '--dry-run'])
        self.assertEqual(code, 0)
        self.assertEqual(dry['data']['changes'], [{'field': 'status', 'from': 0, 'to': 2}])
        self.assertEqual((dry['data']['after']['status'], dry['data']['after']['syncStatus'],
                          dry['data']['after']['modifyTp']), (2, 0, NOW))
        code, result = self.run_cli(['record', 'delete', 'REC1', '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual(code, 0, result)
        self.assertEqual(result['status'], 'confirmed')
        self.assertTrue(result['data']['readbackVerified'])
        self.assertEqual((self.fixture.records['REC1']['status'], self.fixture.records['REC1']['syncStatus'],
                          self.fixture.records['REC1']['modifyTp']), (2, 0, NOW))
        args = self.fixture.writer_calls[0]
        self.assertEqual(args[args.index('--class') + 1], 'ICRecordModel')

    def test_record_delete_rejects_complex_or_inactive_records(self):
        for record_id in ('REC-TRANSFER', 'REC-ANCHOR', 'REC-CLAIM', 'REC-REFUND'):
            code, result = self.run_cli(['record', 'delete', record_id])
            self.assertEqual((code, result['code']), (1, 'DELETE_UNSUPPORTED_RECORD'))
        for record_id in ('REC-DELETED',):
            code, result = self.run_cli(['record', 'delete', record_id])
            self.assertEqual((code, result['code']), (1, 'RECORD_NOT_ACTIVE'))
        code, result = self.run_cli(['record', 'delete', 'MISSING'])
        self.assertEqual((code, result['code']), (1, 'NOT_FOUND'))

    def test_record_delete_id_validation(self):
        for record_id in ('', 'x' * 513):
            code, result = self.run_cli(['record', 'delete', record_id])
            self.assertEqual((code, result['code']), (1, 'INVALID_ARGUMENTS'))

    # ------------------------------------------------------------------ account rename

    def test_account_rename_dry_run_and_confirm_with_touch(self):
        code, dry = self.run_cli(['account', 'rename', 'Test Account CNY', '--name', '  Renamed Account  '])
        self.assertEqual(code, 0, dry)
        self.assertEqual(dry['data']['changes'], [{'field': 'title', 'from': 'Test Account CNY', 'to': 'Renamed Account'}])
        self.assertEqual(dry['data']['after']['syncStatus'], 0)
        self.assertEqual(dry['data']['after']['modifyTp'], NOW)
        self.assertFalse(any('unavailable' in w for w in dry['data']['warnings']))
        code, result = self.run_cli(['account', 'rename', 'acc-cny', '--name', 'Renamed Account',
                                     '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual(code, 0, result)
        self.assertEqual(result['status'], 'confirmed')
        self.assertTrue(result['data']['readbackVerified'])
        self.assertEqual(self.fixture.account_by_id('acc-cny')['title'], 'Renamed Account')
        self.assertEqual(self.fixture.account_by_id('acc-cny')['syncStatus'], 0)
        args = self.fixture.writer_calls[0]
        self.assertEqual(args[args.index('--class') + 1], 'ICAssetModel')
        self.assertEqual(args[args.index('--touch-pKey') + 1], 'REC1')
        self.assertEqual(args[args.index('--touch-field') + 1], 'price')

    def test_account_rename_confirm_by_old_name_reads_back_by_stable_id(self):
        # Regression for blind-test BUG-1: dry-run and confirm both address the
        # account by its OLD NAME; the write renames it, and readback must use
        # the pKey captured in the plan instead of re-resolving the old name.
        code, dry = self.run_cli(['account', 'rename', 'Test Account CNY', '--name', 'Renamed By Name'])
        self.assertEqual(code, 0, dry)
        self.assertEqual(dry['data']['target'], {'type': 'account', 'id': 'acc-cny'})
        self.assertEqual(dry['data']['planHash'], icost_realm._plan_hash({
            'kind': 'account-rename', 'targetId': 'acc-cny',
            'before': icost_realm._account_core({'id': 'acc-cny', 'title': 'Test Account CNY', 'currency': 'CNY',
                                                 'rawPrice': '0', 'status': 1, 'archived': False, 'hidden': False,
                                                 'noUsedToRecord': False, 'accountType': 0, 'depositType': 1,
                                                 'preferBookKey': None, 'modifyTp': 100.0, 'syncStatus': 1}),
            'after': {**icost_realm._account_core({'id': 'acc-cny', 'title': 'Test Account CNY', 'currency': 'CNY',
                                                   'rawPrice': '0', 'status': 1, 'archived': False, 'hidden': False,
                                                   'noUsedToRecord': False, 'accountType': 0, 'depositType': 1,
                                                   'preferBookKey': None, 'modifyTp': 100.0, 'syncStatus': 1}),
                      'title': 'Renamed By Name'},
            'extra': {'touchRecordId': 'REC1', 'touchPrice': '12'}}))
        code, result = self.run_cli(['account', 'rename', 'Test Account CNY', '--name', 'Renamed By Name',
                                     '--plan-hash', dry['data']['planHash'], '--confirm', '--restart-app'])
        self.assertEqual(code, 0, result)
        self.assertEqual(result['status'], 'confirmed')
        self.assertTrue(result['data']['readbackVerified'])
        self.assertEqual(result['data']['readback']['account']['title'], 'Renamed By Name')
        self.assertEqual(self.fixture.account_by_id('acc-cny')['title'], 'Renamed By Name')
        self.assertEqual(result['data']['changes'], [{'field': 'title', 'from': 'Test Account CNY', 'to': 'Renamed By Name'}])
        # Readback requests must address the account by pKey, never the renamed old name.
        rb_calls = [c for c in self.fixture.calls if c.get('action') == 'writeContext' and 'accountId' in c]
        self.assertTrue(rb_calls)
        for call in rb_calls:
            self.assertEqual(call['accountId'], 'acc-cny')
        # A second confirm with the same old name now finds nothing and writes nothing new.
        before_writes = len(self.fixture.writer_calls)
        code, again = self.run_cli(['account', 'rename', 'Test Account CNY', '--name', 'Another'])
        self.assertEqual((code, again['code']), (1, 'NOT_FOUND'))
        self.assertEqual(len(self.fixture.writer_calls), before_writes)

    def test_account_rename_readback_target_missing_returns_pending(self):
        self.fixture.vanish_target_on_write = True
        code, dry = self.run_cli(['account', 'rename', 'Test Account CNY', '--name', 'Vanished Account'])
        self.assertEqual(code, 0, dry)
        code, result = self.run_cli(['account', 'rename', 'Test Account CNY', '--name', 'Vanished Account',
                                     '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual((code, result['status'], result['code']), (2, 'pending', 'READBACK_MISMATCH'))
        data = result['data']
        self.assertFalse(data['readbackVerified'])
        self.assertIsNone(data['readback'])
        self.assertTrue(Path(data['backupPath']).is_dir())
        self.assertEqual(data['diffs'][0]['field'], 'target')
        self.assertEqual(data['diffs'][0]['expected'], 'acc-cny')
        self.assertEqual(data['diffs'][0]['error'], 'NOT_FOUND')

    def test_restart_app_only_launches_when_needed(self):
        # App not running + write failure before commit => no launch side effect.
        self.fixture.app_running_flag = False
        self.fixture.fail_writer = 'REALM_CHANGED'
        dry = self.run_cli(['record', 'edit', 'REC1', '--amount', '15', '--dry-run'])[1]
        code, result = self.run_cli(['record', 'edit', 'REC1', '--amount', '15', '--plan-hash',
                                     dry['data']['planHash'], '--confirm', '--restart-app'])
        self.assertEqual((code, result['code']), (1, 'REALM_CHANGED'))
        self.assertEqual((self.fixture.quit_called, self.fixture.launch_called), (0, 0))
        # App running + write failure after quit => App is relaunched to restore it.
        self.fixture.fail_writer = 'REALM_COMMIT_FAILED'
        self.fixture.app_running_flag = True
        code, result = self.run_cli(['record', 'edit', 'REC1', '--amount', '15', '--plan-hash',
                                     dry['data']['planHash'], '--confirm', '--restart-app'])
        self.assertEqual((code, result['code']), (1, 'REALM_COMMIT_FAILED'))
        self.assertEqual((self.fixture.quit_called, self.fixture.launch_called), (1, 1))
        self.assertTrue(self.fixture.app_running_flag)
        # App not running + successful write with --restart-app => launched for UI/sync refresh.
        self.fixture.fail_writer = None
        self.fixture.app_running_flag = False
        code, result = self.run_cli(['record', 'edit', 'REC1', '--amount', '15', '--plan-hash',
                                     dry['data']['planHash'], '--confirm', '--restart-app'])
        self.assertEqual(code, 0, result)
        self.assertEqual((self.fixture.quit_called, self.fixture.launch_called), (1, 2))
        self.assertEqual((result['data']['appWasRunning'], result['data']['appQuit'],
                          result['data']['appRestarted']), (False, False, True))

    def test_account_rename_without_touch_record_warns(self):
        self.fixture.touch = {}
        code, result = self.run_cli(['account', 'rename', 'acc-cny', '--name', 'Renamed'])
        self.assertEqual(code, 0)
        self.assertTrue(any('same-value refresh trigger is unavailable' in w for w in result['data']['warnings']))
        code, result = self.confirm(['account', 'rename', 'acc-cny', '--name', 'Renamed'])
        self.assertEqual(code, 0, result)
        self.assertNotIn('--touch-pKey', self.fixture.writer_calls[0])

    def test_account_rename_validation_matrix(self):
        code, result = self.run_cli(['account', 'rename', 'MISSING', '--name', 'X'])
        self.assertEqual((code, result['code']), (1, 'NOT_FOUND'))
        for selector in ('acc-archived', 'acc-closed'):
            code, result = self.run_cli(['account', 'rename', selector, '--name', 'X'])
            self.assertEqual((code, result['code']), (1, 'ACCOUNT_NOT_ACTIVE'))
        code, result = self.run_cli(['account', 'rename', 'acc-hidden', '--name', 'Hidden Renamed'])
        self.assertEqual(code, 0, result)
        self.assertTrue(any('hidden or not used for recording' in w for w in result['data']['warnings']))
        code, result = self.run_cli(['account', 'rename', 'acc-cny', '--name', 'Test Account CNY'])
        self.assertEqual((code, result['code']), (1, 'ACCOUNT_NAME_UNCHANGED'))
        code, result = self.run_cli(['account', 'rename', 'acc-cny', '--name', 'Test Account CNY 2'])
        self.assertEqual((code, result['code']), (1, 'ACCOUNT_NAME_DUPLICATE'))
        for bad in ('', '   ', 'x' * 101, 'bad\u0001name', 'line\nbreak'):
            code, result = self.run_cli(['account', 'rename', 'acc-cny', '--name', bad])
            self.assertEqual((code, result['code']), (1, 'ACCOUNT_NAME_INVALID'), bad)
        code, result = self.run_cli(['account', 'rename', 'acc-cny', '--name', 'Hidden Account'])
        self.assertEqual((code, result['code']), (1, 'ACCOUNT_NAME_DUPLICATE'))

    # ------------------------------------------------------------------ balance adjust

    def test_balance_adjust_dry_run_and_confirm_anchor_fields(self):
        code, dry = self.run_cli(['account', 'balance-adjust', 'acc-cny', '--to', '123.45'])
        self.assertEqual(code, 0, dry)
        anchor = dry['data']['after']['anchor']
        pkey = anchor['id']
        self.assertRegex(pkey, r'^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$')
        self.assertEqual((anchor['type'], anchor['assetUpdateType'], anchor['status'],
                          anchor['syncStatus'], anchor['amount'], anchor['remark'], anchor['accountId'],
                          anchor['currency'], anchor['bookId'], anchor['categoryId']),
                         (2, 0, 1, 0, '123.45', 'Adjust the amount to ¥123.45', 'acc-cny',
                          'CNY', None, None))
        self.assertEqual(dry['data']['changes'][0], {'field': 'rawPrice', 'from': '0', 'to': '123.45'})
        self.clock[0] += 250.0
        code, result = self.run_cli(['account', 'balance-adjust', 'acc-cny', '--to', '123.45',
                                     '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual(code, 0, result)
        self.assertEqual(result['status'], 'confirmed')
        self.assertTrue(result['data']['readbackVerified'])
        self.assertEqual(result['data']['planHash'], dry['data']['planHash'])
        self.assertEqual(result['data']['after']['anchor']['id'], pkey)
        self.assertEqual(result['data']['readback']['anchor']['id'], pkey)
        self.assertEqual(self.fixture.account_by_id('acc-cny')['rawPrice'], '123.45')
        anchor = self.fixture.anchors['acc-cny'][0]
        self.assertEqual((anchor['id'], anchor['type'], anchor['status'], anchor['syncStatus'], anchor['amount'],
                          anchor['bookId'], anchor['categoryId'], anchor['accountId']),
                         (pkey, 2, 1, 0, '123.45', None, None, 'acc-cny'))
        sets, _expects = split_flags(self.fixture.writer_calls[0])
        self.assertEqual(sets['pKey'], pkey)
        self.assertEqual(anchor['financialContext']['assetUpdateType'], 0)
        args = self.fixture.writer_calls[0]
        self.assertEqual(args[0], 'create-balance-anchor')
        self.assertEqual(args[args.index('--account-pKey') + 1], 'acc-cny')
        self.assertEqual(args[args.index('--account-expect-price') + 1], '0')
        sets, _expects = split_flags(args)
        self.assertEqual((sets['type'], sets['assetUpdateType'], sets['status'], sets['syncStatus'],
                          sets['price'], sets['remark'], sets['typeIconTitle'], sets['mutipleBookPkey'],
                          sets['typePkey']), (2, 0, 1, 0, '123.45', 'Adjust the amount to ¥123.45', '金额调整', None, None))

    def test_balance_adjust_remark_symbols_negative_zero_and_currency(self):
        self.fixture.account_by_id('acc-usd')['rawPrice'] = '-30.14862'
        code, result = self.run_cli(['account', 'balance-adjust', 'acc-usd', '--to', '0'])
        self.assertEqual(code, 0, result)
        self.assertEqual(result['data']['after']['anchor']['remark'], 'Adjust the amount to $0.00')
        self.fixture.account_by_id('acc-usd')['rawPrice'] = '5'
        code, result = self.run_cli(['account', 'balance-adjust', 'acc-usd', '--to', '30'])
        self.assertEqual(result['data']['after']['anchor']['remark'], 'Adjust the amount to $30.00')
        code, result = self.run_cli(['account', 'balance-adjust', 'acc-usd', '--to', '-30.15'])
        self.assertEqual(code, 0, result)
        self.assertEqual(result['data']['after']['anchor']['remark'], 'Adjust the debt to $30.15')
        self.fixture.account_by_id('acc-hkd')['rawPrice'] = '0'
        code, result = self.run_cli(['account', 'balance-adjust', 'acc-hkd', '--to', '1000'])
        self.assertEqual(result['data']['after']['anchor']['remark'], 'Adjust the amount to HK$1,000.00')
        code, result = self.run_cli(['account', 'balance-adjust', 'acc-jpy', '--to', '0'])
        self.assertEqual((code, result['code']), (1, 'UNSUPPORTED_CURRENCY'))

    def test_balance_adjust_negative_zero_normalizes_to_positive_zero(self):
        self.assertEqual(icost_realm.fixed_amount('-0', 'CNY', allow_zero=True, allow_negative=True),
                         ('0', icost_realm.Decimal('0.00')))
        zero, dec = icost_realm.fixed_amount('-0.00', 'CNY', allow_zero=True, allow_negative=True)
        self.assertEqual(zero, '0')
        self.assertFalse(dec.is_signed())
        self.assertEqual(icost_realm._format_remark('0', dec, 'CNY'), 'Adjust the amount to ¥0.00')
        self.assertEqual(icost_realm._format_remark('0', icost_realm.Decimal('-0.00'), 'CNY'),
                         'Adjust the amount to ¥0.00')
        self.clock[0] = NOW
        for raw in ('-0', '-0.0', '-0.00'):
            with self.subTest(raw=raw):
                self.fixture.account_by_id('acc-cny')['rawPrice'] = '3.21'
                code, result = self.run_cli(['account', 'balance-adjust', 'acc-cny', '--to', raw])
                self.assertEqual(code, 0, result)
                anchor = result['data']['after']['anchor']
                self.assertEqual((anchor['amount'], anchor['remark']), ('0', 'Adjust the amount to ¥0.00'))
                self.assertEqual(result['data']['after']['rawPrice'], '0')
                self.clock[0] += 1000.0
        # confirm path also writes the normalized remark
        self.fixture.account_by_id('acc-cny')['rawPrice'] = '3.21'
        code, result = self.confirm(['account', 'balance-adjust', 'acc-cny', '--to', '-0.00'])
        self.assertEqual(code, 0, result)
        self.assertEqual(result['data']['readback']['anchor']['remark'], 'Adjust the amount to ¥0.00')
        self.assertEqual(self.fixture.anchors['acc-cny'][0]['remark'], 'Adjust the amount to ¥0.00')

    def test_balance_adjust_validation_matrix(self):
        code, result = self.run_cli(['account', 'balance-adjust', 'MISSING', '--to', '1'])
        self.assertEqual((code, result['code']), (1, 'NOT_FOUND'))
        for selector in ('acc-hidden', 'acc-archived', 'acc-closed'):
            code, result = self.run_cli(['account', 'balance-adjust', selector, '--to', '1'])
            self.assertEqual((code, result['code']), (1, 'ACCOUNT_NOT_ACTIVE'))
        code, result = self.run_cli(['account', 'balance-adjust', 'acc-cny', '--to', '0'])
        self.assertEqual((code, result['code']), (1, 'BALANCE_UNCHANGED'))
        for bad in ('1.001', 'abc', '1e3', '', '  '):
            code, result = self.run_cli(['account', 'balance-adjust', 'acc-cny', '--to', bad])
            self.assertEqual((code, result['code']), (1, 'INVALID_AMOUNT'), bad)
        self.fixture.future_record_count = 1
        code, result = self.run_cli(['account', 'balance-adjust', 'acc-cny', '--to', '1'])
        self.assertEqual((code, result['code']), (1, 'FUTURE_RECORDS_UNSUPPORTED'))
        self.fixture.future_record_count = 0
        self.fixture.future_anchor_count = 1
        code, result = self.run_cli(['account', 'balance-adjust', 'acc-cny', '--to', '1'])
        self.assertEqual((code, result['code']), (1, 'ANCHOR_TIME_CONFLICT'))
        self.fixture.future_anchor_count = 0
        self.fixture.anchors['acc-cny'] = [{'id': 'FUTURE', 'timestamp': NOW + 1000.0}]
        code, result = self.run_cli(['account', 'balance-adjust', 'acc-cny', '--to', '1'])
        self.assertEqual((code, result['code']), (1, 'ANCHOR_TIME_CONFLICT'))
        self.fixture.account_by_id('acc-cny')['rawPrice'] = 'not-a-number'
        code, result = self.run_cli(['account', 'balance-adjust', 'acc-cny', '--to', '1'])
        self.assertEqual((code, result['code']), (1, 'ACCOUNT_BALANCE_UNREADABLE'))

    def test_balance_adjust_sequential_history_and_readback_mismatch(self):
        for target in ('1.25', '0'):
            code, result = self.confirm(['account', 'balance-adjust', 'acc-cny', '--to', target])
            self.assertEqual(code, 0, result)
            self.assertTrue(result['data']['readbackVerified'])
            self.assertEqual(self.fixture.account_by_id('acc-cny')['rawPrice'], target)
            self.clock[0] += 1000.0
        self.fixture.noop_writer = True
        code, result = self.confirm(['account', 'balance-adjust', 'acc-cny', '--to', '9'])
        self.assertEqual((code, result['status'], result['code']), (2, 'pending', 'READBACK_MISMATCH'))

    def test_account_type_warning_for_non_cash_credit_account(self):
        self.fixture.account_by_id('acc-cny')['accountType'] = 4
        code, result = self.run_cli(['account', 'balance-adjust', 'acc-cny', '--to', '1'])
        self.assertEqual(code, 0)
        self.assertTrue(any('not a plain cash/credit account' in w for w in result['data']['warnings']))

    # ------------------------------------------------------------------ helpers & guards

    def test_app_running_is_fail_closed_when_process_check_fails(self):
        self.assertTrue(icost_realm.app_running.__name__ == 'app_running')
        with patch('icost_realm.subprocess.run', side_effect=OSError('pgrep missing')):
            self.assertTrue(icost_realm.app_running())
        with patch('icost_realm.subprocess.run', side_effect=TimeoutError('pgrep timeout')):
            self.assertTrue(icost_realm.app_running())
        class Result:
            returncode = 1
        with patch('icost_realm.subprocess.run', return_value=Result()):
            self.assertFalse(icost_realm.app_running())

    def test_writer_missing_is_reported_before_any_plan_or_dispatch(self):
        self.writer.unlink()
        code, result = self.run_cli(['record', 'edit', 'REC1', '--amount', '15'])
        self.assertEqual((code, result['code']), (1, 'WRITER_UNAVAILABLE'))
        self.assertEqual(self.fixture.calls, [])
        self.assertEqual(self.urls, [])

    def test_live_path_uses_allow_live_and_copy_path_uses_allow_copy(self):
        plan = {'writer': {'op': 'update', 'args': ['--class', 'ICAssetModel', '--pKey', 'X']}}
        copy_cmd = icost_realm._writer_command(plan, Path('/tmp/clone/Data/Library/Application Support/default.realm'), 'a' * 64)
        self.assertIn('--allow-copy', copy_cmd)
        self.assertNotIn('--allow-live', copy_cmd)
        live = icost_realm.LIVE_REALM
        live_cmd = icost_realm._writer_command(plan, live, 'b' * 64)
        self.assertIn('--allow-live', live_cmd)
        self.assertNotIn('--allow-copy', live_cmd)
        self.assertEqual(live_cmd[live_cmd.index('--expected-sha256') + 1], 'b' * 64)

    def test_fixed_amount_and_typed_flags_use_schema_types(self):
        self.assertEqual(icost_realm.fixed_amount('12.50', 'CNY')[0], '12.5')
        self.assertEqual(icost_realm.fixed_amount('100.00', 'JPY')[0], '100')
        self.assertEqual(icost_realm.fixed_amount('-0.00', 'CNY', allow_zero=True, allow_negative=True)[0], '0')
        self.assertEqual(icost_realm.fixed_amount('1234.500', 'KWD')[0], '1234.5')
        flags = icost_realm._typed_flags('set', {'modifyTp': 12, 'syncStatus': 0, 'price': '5', 'ok': True},
                                         {'modifyTp': 'double', 'syncStatus': 'int', 'price': 'string', 'ok': 'bool'})
        self.assertEqual(flags, ['--set-double', 'modifyTp', '12.0', '--set-int', 'syncStatus', '0',
                                 '--set-string', 'price', '5', '--set-bool', 'ok', '1'])

    def test_backup_realm_data_copies_full_tree_and_verifies_manifest(self):
        backup_dir, manifest = icost_realm.backup_realm_data(self.realm, self.directory, 'unit-test')
        backup_dir, manifest = Path(backup_dir), Path(manifest)
        self.assertTrue(str(backup_dir).endswith('-unit-test'))
        self.assertTrue((backup_dir / 'Data' / 'Documents' / 'note.txt').is_file())
        self.assertTrue((backup_dir / 'Data' / 'Library' / 'Application Support' / 'default.realm').is_file())
        manifest_data = json.loads(manifest.read_text())
        self.assertTrue(manifest_data.get('equal', True) if isinstance(manifest_data, dict) else True)

    def test_no_openers_or_real_realm_paths_are_used_by_dry_run_commands(self):
        for args in (['record', 'edit', 'REC1', '--amount', '13'],
                     ['record', 'delete', 'REC1'],
                     ['account', 'rename', 'acc-cny', '--name', 'Other Name'],
                     ['account', 'balance-adjust', 'acc-cny', '--to', '2']):
            code, result = self.run_cli(args)
            self.assertEqual((code, result['data']['openedUrl']), (0, False), args)
        self.assertEqual(self.urls, [])
        self.assertEqual(self.fixture.writer_calls, [])
        self.assertFalse(self.directory.exists())

    def test_launch_app_defaults_to_hidden_background_and_supports_foreground(self):
        with patch.dict(os.environ, {}, clear=False), patch('icost_realm.subprocess.run') as run:
            os.environ.pop('ICOST_FOREGROUND', None)
            icost_realm.launch_app()
            self.assertEqual(run.call_args.args[0],
                             ['/usr/bin/open', '-g', '-j', '-b', icost_realm.APP_BUNDLE])
        with patch('icost_realm.subprocess.run') as run:
            icost_realm.launch_app(background=False)
            self.assertEqual(run.call_args.args[0],
                             ['/usr/bin/open', '-b', icost_realm.APP_BUNDLE])
        with patch.dict(os.environ, {'ICOST_FOREGROUND': '1'}), patch('icost_realm.subprocess.run') as run:
            icost_realm.launch_app()
            self.assertEqual(run.call_args.args[0],
                             ['/usr/bin/open', '-b', icost_realm.APP_BUNDLE])

    def test_restart_app_passes_hidden_background_or_foreground_to_open(self):
        self.fixture.app_running_flag = False
        dry = self.run_cli(['record', 'edit', 'REC1', '--amount', '15', '--dry-run'])[1]
        plan_hash = dry['data']['planHash']

        def run_real_launch(extra_args, env=None):
            with ExitStack() as stack:
                if env is not None:
                    stack.enter_context(patch.dict(os.environ, env, clear=False))
                else:
                    stack.enter_context(patch.dict(os.environ, {}, clear=False))
                    os.environ.pop('ICOST_FOREGROUND', None)
                stack.enter_context(patch('icost_realm.realm_source', return_value=self.realm))
                stack.enter_context(patch('icost_realm.writer_path', return_value=self.writer))
                stack.enter_context(patch('icost_realm.app_running', return_value=False))
                stack.enter_context(patch('icost_realm.run_writer', side_effect=self.fixture.fake_writer))
                stack.enter_context(patch('icost_realm.now_ms', side_effect=lambda: self.clock[0]))
                stack.enter_context(patch('icost_realm.time.sleep', return_value=None))
                stack.enter_context(patch('icost.open_url', side_effect=AssertionError('No real opener permitted')))
                run_mock = stack.enter_context(patch('icost_realm.subprocess.run'))
                with redirect_stdout(io.StringIO()) as output:
                    code = icost.main(['record', 'edit', 'REC1', '--amount', '15', '--plan-hash',
                                       plan_hash, '--confirm', '--restart-app', *extra_args, '--json'],
                                      reader=self.fixture, opener=self.urls.append, directory=self.directory)
                return code, json.loads(output.getvalue()), run_mock.call_args.args[0]

        code, res, cmd = run_real_launch([])
        self.assertEqual(code, 0, res)
        self.assertEqual(cmd, ['/usr/bin/open', '-g', '-j', '-b', icost_realm.APP_BUNDLE])

        # Reset fixture amount back to 15->16 for a second confirm with --foreground.
        dry2 = self.run_cli(['record', 'edit', 'REC1', '--amount', '16', '--dry-run'])[1]
        plan_hash = dry2['data']['planHash']
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {}, clear=False))
            os.environ.pop('ICOST_FOREGROUND', None)
            stack.enter_context(patch('icost_realm.realm_source', return_value=self.realm))
            stack.enter_context(patch('icost_realm.writer_path', return_value=self.writer))
            stack.enter_context(patch('icost_realm.app_running', return_value=False))
            stack.enter_context(patch('icost_realm.run_writer', side_effect=self.fixture.fake_writer))
            stack.enter_context(patch('icost_realm.now_ms', side_effect=lambda: self.clock[0]))
            stack.enter_context(patch('icost_realm.time.sleep', return_value=None))
            stack.enter_context(patch('icost.open_url', side_effect=AssertionError('No real opener permitted')))
            run_mock = stack.enter_context(patch('icost_realm.subprocess.run'))
            with redirect_stdout(io.StringIO()) as output:
                code = icost.main(['record', 'edit', 'REC1', '--amount', '16', '--plan-hash',
                                   plan_hash, '--confirm', '--restart-app', '--foreground', '--json'],
                                  reader=self.fixture, opener=self.urls.append, directory=self.directory)
            self.assertEqual(code, 0, output.getvalue())
            self.assertEqual(run_mock.call_args.args[0], ['/usr/bin/open', '-b', icost_realm.APP_BUNDLE])

        dry3 = self.run_cli(['record', 'edit', 'REC1', '--amount', '17', '--dry-run'])[1]
        plan_hash = dry3['data']['planHash']
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {'ICOST_FOREGROUND': '1'}, clear=False))
            stack.enter_context(patch('icost_realm.realm_source', return_value=self.realm))
            stack.enter_context(patch('icost_realm.writer_path', return_value=self.writer))
            stack.enter_context(patch('icost_realm.app_running', return_value=False))
            stack.enter_context(patch('icost_realm.run_writer', side_effect=self.fixture.fake_writer))
            stack.enter_context(patch('icost_realm.now_ms', side_effect=lambda: self.clock[0]))
            stack.enter_context(patch('icost_realm.time.sleep', return_value=None))
            stack.enter_context(patch('icost.open_url', side_effect=AssertionError('No real opener permitted')))
            run_mock = stack.enter_context(patch('icost_realm.subprocess.run'))
            with redirect_stdout(io.StringIO()) as output:
                code = icost.main(['record', 'edit', 'REC1', '--amount', '17', '--plan-hash',
                                   plan_hash, '--confirm', '--restart-app', '--json'],
                                  reader=self.fixture, opener=self.urls.append, directory=self.directory)
            self.assertEqual(code, 0, output.getvalue())
            self.assertEqual(run_mock.call_args.args[0], ['/usr/bin/open', '-b', icost_realm.APP_BUNDLE])

    def test_record_edit_builtin_default_book_null_and_empty_consistency(self):
        # Add default book + global status=1 and status=0 categories + default-book records (None and '')
        self.fixture.books.insert(0, {
            'id': 'default', 'name': 'default', 'title': '主默认账本',
            'status': 0, 'archived': False, 'isDefault': True, 'isBuiltinDefault': True,
        })
        self.fixture.categories.extend([
            {'id': '0food', 'title': '餐饮', 'bookId': '', 'type': 0, 'status': 1,
             'archived': False, 'deleted': False, 'iconName': 'food_1'},
            {'id': 'def-cat2', 'title': '咖啡', 'bookId': None, 'type': 0, 'status': 0,
             'archived': False, 'deleted': False, 'iconName': 'coffee_1'},
        ])
        self.fixture.records['DEF-NULL'] = {
            **self.fixture.records['REC1'], 'id': 'DEF-NULL', 'bookId': None,
            'categoryId': '0food', 'categoryIconTitle': '餐饮', 'categoryIconName': 'food_1',
            'accountId': None, 'remark': 'null book', 'status': 1,
        }
        self.fixture.records['DEF-EMPTY'] = {
            **self.fixture.records['REC1'], 'id': 'DEF-EMPTY', 'bookId': '',
            'categoryId': 'def-cat2', 'categoryIconTitle': '咖啡', 'categoryIconName': 'coffee_1',
            'accountId': None, 'remark': 'empty book', 'status': 0,
        }

        # Edit existing default-book records (both null and "") without specifying --book
        code, res = self.confirm(['record', 'edit', 'DEF-NULL', '--amount', '18.00', '--category', '咖啡'])
        self.assertEqual((code, res['status']), (0, 'confirmed'), res)
        self.assertIsNone(self.fixture.records['DEF-NULL']['bookId'])
        self.assertEqual(self.fixture.records['DEF-NULL']['categoryId'], 'def-cat2')

        code, res = self.confirm(['record', 'edit', 'DEF-EMPTY', '--note', 'updated empty book'])
        self.assertEqual((code, res['status']), (0, 'confirmed'), res)
        self.assertEqual(self.fixture.records['DEF-EMPTY']['bookId'], '')

        # --book default on DEF-EMPTY alone -> NO_CHANGE (already in default book)
        code, err = self.run_cli(['record', 'edit', 'DEF-EMPTY', '--book', 'default'])
        self.assertEqual((code, err['code']), (1, 'NO_CHANGE'))

        # Move custom-book REC1 -> --book default (sets mutipleBookPkey to None)
        # First clear account so we test pure book+category move cleanly
        code, res = self.confirm(['record', 'edit', 'REC1', '--book', 'default', '--category', '餐饮'])
        self.assertEqual((code, res['status']), (0, 'confirmed'), res)
        self.assertIsNone(self.fixture.records['REC1']['bookId'])
        self.assertEqual(self.fixture.records['REC1']['categoryId'], '0food')
        self.assertEqual(res['data']['after']['book'], '主默认账本')

        # Move DEF-EMPTY -> custom book ('日常')
        code, res = self.confirm(['record', 'edit', 'DEF-EMPTY', '--book', '日常', '--category', '餐饮日常'])
        self.assertEqual((code, res['status']), (0, 'confirmed'), res)
        self.assertEqual(self.fixture.records['DEF-EMPTY']['bookId'], DAILY_BOOK)

    def test_record_edit_strip_marker_flag_and_backward_compat(self):
        # Default without --strip-marker preserves existing icost-cli marker
        self.fixture.records['REC1']['remark'] = 'icost-cli:wx_abc_001\n午饭 麦当劳'
        code, res = self.run_cli(['record', 'edit', 'REC1', '--note', '午饭 麦当劳'])
        self.assertEqual((code, res['code']), (1, 'NO_CHANGE'))

        # Explicit --strip-marker alone removes only leading icost-cli line
        code, dry = self.run_cli(['record', 'edit', 'REC1', '--strip-marker'])
        self.assertEqual((code, dry['status']), (0, 'dry-run'), dry)
        self.assertEqual(dry['data']['after']['remark'], '午饭 麦当劳')
        self.assertTrue(any('stripped' in w for w in dry['data']['warnings']))
        code, conf = self.confirm(['record', 'edit', 'REC1', '--strip-marker'])
        self.assertEqual((code, conf['status']), (0, 'confirmed'), conf)
        self.assertEqual(self.fixture.records['REC1']['remark'], '午饭 麦当劳')

        # Repeating --strip-marker on marker-less remark is NO_CHANGE
        code, err = self.run_cli(['record', 'edit', 'REC1', '--strip-marker'])
        self.assertEqual((code, err['code']), (1, 'NO_CHANGE'))

        # Combining --strip-marker with --note replaces text without prepending marker
        self.fixture.records['REC1']['remark'] = 'icost-cli:wx_abc_002\n旧正文'
        code, conf = self.confirm(['record', 'edit', 'REC1', '--strip-marker', '--note', '新正文'])
        self.assertEqual((code, conf['status']), (0, 'confirmed'), conf)
        self.assertEqual(self.fixture.records['REC1']['remark'], '新正文')

        # Single-line marker-only remark strips cleanly to empty string
        self.fixture.records['REC1']['remark'] = 'icost-cli:only_key_123'
        code, conf = self.confirm(['record', 'edit', 'REC1', '--strip-marker'])
        self.assertEqual((code, conf['status']), (0, 'confirmed'), conf)
        self.assertEqual(self.fixture.records['REC1']['remark'], '')

    def test_record_edit_never_invents_a_marker_for_plain_remarks(self):
        self.fixture.records['REC1']['remark'] = '旧备注'
        code, dry = self.run_cli(['record', 'edit', 'REC1', '--note', '新备注'])
        self.assertEqual((code, dry['status']), (0, 'dry-run'), dry)
        self.assertEqual(dry['data']['after']['remark'], '新备注')
        self.assertFalse(dry['data']['after']['remark'].startswith('icost-cli:'))
        self.assertFalse(any('marker' in warning for warning in dry['data']['warnings']))
        code, conf = self.confirm(['record', 'edit', 'REC1', '--note', '新备注'])
        self.assertEqual((code, conf['status']), (0, 'confirmed'), conf)
        self.assertEqual(self.fixture.records['REC1']['remark'], '新备注')

        # --strip-marker still works on marker-less remarks and never adds one.
        code, conf = self.confirm(['record', 'edit', 'REC1', '--strip-marker', '--note', '纯文本'])
        self.assertEqual((code, conf['status']), (0, 'confirmed'), conf)
        self.assertEqual(self.fixture.records['REC1']['remark'], '纯文本')

        # Clearing the note on a plain record leaves it empty instead of a marker.
        code, conf = self.confirm(['record', 'edit', 'REC1', '--note', ''])
        self.assertEqual((code, conf['status']), (0, 'confirmed'), conf)
        self.assertEqual(self.fixture.records['REC1']['remark'], '')


if __name__ == '__main__':
    unittest.main()
