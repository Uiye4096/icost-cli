"""Offline unit tests for v0.8: reimburse, reconcile, dedupe, and transfer edit/delete."""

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
import datetime as dt
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import icost
import icost_reconcile
import icost_reimburse
import icost_transfer
from icost_reader import IcostError
from icost_requests import TIMEZONE

BOOK_DAILY = '0E5A0000-0000-4000-8000-000000000002'
BOOK_TEST = '0E5A0000-0000-4000-8000-000000000001'
ACCT_TEST = '0E5A0000-0000-4000-8000-000000000101'
ACCT_DEST = '0E5A0000-0000-4000-8000-000000000201'
ACCT_ALT = '0E5A0000-0000-4000-8000-000000000204'
ACCT_USD = '22222222-2222-4222-8222-222222222222'
ACCT_DEBT = '0E5A0000-0000-4000-8000-000000000202'
CAT_EXP = '11111111-1111-4111-8111-111111111111'
CAT_INC = '11111111-1111-4111-8111-111111111112'
CAT_TEST = '0E5A0000-0000-4000-8000-0000000000010food'
TAG_1 = 'AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA'


def _ctx_defaults(**overrides):
    base = {
        'claimStatusType': 0, 'claimId': None, 'isCustomClaim': False, 'realClaimPrice': None,
        'refundPrice': None, 'refundRelatedPkey': None, 'refundStatusType': 0,
        'transferType': 0, 'feePrice': None, 'feeRelatedPkey': None,
        'discountPrice': None, 'discountRelatedPkey': None, 'rates': '{"CNY":{"CNY":1}}',
        'totalInstallmentCount': 0, 'currentInstallmentIndex': 0, 'installmentPKey': None,
        'originalInstallmentPKey': None, 'isOriginInstallment': False, 'isNotCountAsset': False,
        'assetUpdateType': 0, 'combinationFlag': 0, 'combinationRelatedPkey': None, 'extraPrice': None,
        'autoAccountKey': None, 'isAutoRecord': False, 'feeInAssetPkey': None, 'discountInAssetPkey': None,
    }
    base.update(overrides)
    return base


def _rec(rid, **overrides):
    fc = _ctx_defaults(**(overrides.pop('financialContext', {}) or {}))
    base = {
        'id': rid, 'bookId': BOOK_DAILY, 'categoryId': CAT_EXP,
        'categoryIconTitle': '餐饮', 'categoryIconName': 'food_1',
        'amount': '100', 'currency': 'CNY', 'type': 0, 'status': 1,
        'remark': '', 'claimRemark': None,
        'accountId': ACCT_TEST, 'fromAccountId': ACCT_TEST, 'toAccountId': None,
        'noCount': False, 'noBudget': False, 'tagKeys': '', 'tagIds': [],
        'rates': fc['rates'], 'timestamp': 1796090400000.0, 'modifyTp': 1796090400000.0,
        'syncStatus': 1, 'locationName': None, 'locationShortName': None, 'locationInfo': None,
        'financialContext': fc,
    }
    base.update(overrides)
    return base


class V08Fixture:
    def __init__(self, *, finance_only=False):
        self.sha = 'b' * 64
        self.finance_only = finance_only
        self.books = [
            {'id': BOOK_DAILY, 'title': '日常', 'status': 0, 'archived': False, 'currency': 'CNY'},
            {'id': BOOK_TEST, 'title': 'Agent CLI 测试', 'status': 0, 'archived': False, 'currency': 'CNY'},
        ]
        self.categories = [
            {'id': CAT_EXP, 'title': '餐饮', 'bookId': BOOK_DAILY, 'type': 0, 'level': 0,
             'parentId': None, 'status': 0, 'deleted': False, 'archived': False,
             'iconName': 'food_1', 'imageName': 'food_1', 'iconStyle': 0, 'iconColorHex': None,
             'customIconUrl': None, 'index': 0, 'isDefault': 0, 'timestamp': 0.0, 'modifyTp': 0.0, 'syncStatus': 1},
            {'id': CAT_INC, 'title': '工资', 'bookId': BOOK_DAILY, 'type': 1, 'level': 0,
             'parentId': None, 'status': 0, 'deleted': False, 'archived': False,
             'iconName': 'inc_1', 'imageName': 'inc_1', 'iconStyle': 0, 'iconColorHex': None,
             'customIconUrl': None, 'index': 0, 'isDefault': 0, 'timestamp': 0.0, 'modifyTp': 0.0, 'syncStatus': 1},
            {'id': CAT_TEST, 'title': '餐饮', 'bookId': BOOK_TEST, 'type': 0, 'level': 0,
             'parentId': None, 'status': 0, 'deleted': False, 'archived': False,
             'iconName': '餐饮', 'imageName': '餐饮', 'iconStyle': 0, 'iconColorHex': None,
             'customIconUrl': None, 'index': 0, 'isDefault': 1, 'timestamp': 0.0, 'modifyTp': 0.0, 'syncStatus': 1},
        ]
        self.accounts = [
            {'id': ACCT_TEST, 'title': 'Agent CLI 测试账户', 'currency': 'CNY', 'status': 1,
             'archived': False, 'hidden': False, 'noUsedToRecord': False, 'isNoCount': False,
             'isHiddenCount': False, 'accountType': 0, 'depositType': 1, 'rawPrice': '1000',
             'preferBookKey': None, 'classifyName': '其他银行', 'iconColorHex': '', 'groupId': None,
             'borrowStartTp': 0.0, 'borrowEndTp': 0.0, 'remark': '', 'modifyTp': 1000.0, 'syncStatus': 1, 'timestamp': 0.0},
            {'id': ACCT_DEST, 'title': '测试钱包账户', 'currency': 'CNY', 'status': 1,
             'archived': False, 'hidden': False, 'noUsedToRecord': False, 'isNoCount': False,
             'isHiddenCount': False, 'accountType': 0, 'depositType': 1, 'rawPrice': '500',
             'preferBookKey': None, 'classifyName': '其他银行', 'iconColorHex': '', 'groupId': None,
             'borrowStartTp': 0.0, 'borrowEndTp': 0.0, 'remark': '', 'modifyTp': 1000.0, 'syncStatus': 1, 'timestamp': 0.0},
            {'id': ACCT_ALT, 'title': '备用卡', 'currency': 'CNY', 'status': 1,
             'archived': False, 'hidden': False, 'noUsedToRecord': False, 'isNoCount': False,
             'isHiddenCount': False, 'accountType': 0, 'depositType': 1, 'rawPrice': '200',
             'preferBookKey': None, 'classifyName': '银行', 'iconColorHex': '', 'groupId': None,
             'borrowStartTp': 0.0, 'borrowEndTp': 0.0, 'remark': '', 'modifyTp': 1000.0, 'syncStatus': 1, 'timestamp': 0.0},
            {'id': ACCT_USD, 'title': 'USD钱包', 'currency': 'USD', 'status': 1,
             'archived': False, 'hidden': False, 'noUsedToRecord': False, 'isNoCount': False,
             'isHiddenCount': False, 'accountType': 0, 'depositType': 1, 'rawPrice': '100',
             'preferBookKey': None, 'classifyName': '美元', 'iconColorHex': '', 'groupId': None,
             'borrowStartTp': 0.0, 'borrowEndTp': 0.0, 'remark': '', 'modifyTp': 1000.0, 'syncStatus': 1, 'timestamp': 0.0},
            {'id': ACCT_DEBT, 'title': '借入账户', 'currency': 'CNY', 'status': 1,
             'archived': False, 'hidden': False, 'noUsedToRecord': False, 'isNoCount': False,
             'isHiddenCount': False, 'accountType': 2, 'depositType': 0, 'rawPrice': '-50',
             'preferBookKey': None, 'classifyName': '借入', 'iconColorHex': '', 'groupId': None,
             'borrowStartTp': 0.0, 'borrowEndTp': 0.0, 'remark': '', 'modifyTp': 1000.0, 'syncStatus': 1, 'timestamp': 0.0},
        ]
        self.tags = [
            {'id': TAG_1, 'title': '差旅', 'groupId': None, 'index': 0, 'colorhex': None,
             'archived': False, 'status': 0, 'syncStatus': 1, 'modifyTp': 0.0, 'timestamp': 0.0},
        ]
        self.tag_groups = []
        self.regular_plans = []
        self.savings = []
        self.records = []
        self.currency_rates = {'base': 'CNY', 'rates': {'usd': 0.14}, 'sourceModelId': 'CUR-1', 'sourceTimestamp': 1796000000000.0}
        self.finance_calls = []

    def reader(self, request):
        action = request['action']
        if action == 'doctor':
            return {'schemaVersion': 25101000101,
                    'data': {'realmReadable': True, 'realmVersion': '20.2.0', 'nodeVersion': 'v24.11.1', 'modelsCount': 26},
                    'meta': {'sourceSha256AtCapture': self.sha}}
        if action == 'finance':
            fms, tms = request['fromEpochMs'], request['toEpochMs']
            self.finance_calls.append((fms, tms))
            rows = [copy.deepcopy(r) for r in self.records
                    if r.get('status') in (0, 1) and fms <= (r.get('timestamp') or 0) < tms]
            return {'schemaVersion': 25101000101,
                    'data': {'books': copy.deepcopy(self.books), 'categories': copy.deepcopy(self.categories),
                             'accounts': copy.deepcopy(self.accounts), 'records': rows, 'total': len(rows)},
                    'meta': {'sourceSha256AtCapture': self.sha}}
        if action == 'fullAudit':
            if self.finance_only:
                raise IcostError('INVALID_QUERY', 'fullAudit disabled in finance-only mock')
            rows = [copy.deepcopy(r) for r in self.records if r.get('status') in (0, 1)]
            return {'schemaVersion': 25101000101,
                    'data': {'books': copy.deepcopy(self.books), 'categories': copy.deepcopy(self.categories),
                             'accounts': copy.deepcopy(self.accounts), 'tags': copy.deepcopy(self.tags),
                             'tagGroups': copy.deepcopy(self.tag_groups),
                             'regularPlans': copy.deepcopy(self.regular_plans),
                             'savings': copy.deepcopy(self.savings),
                             'currencyRates': copy.deepcopy(self.currency_rates),
                             'records': rows, 'total': len(rows)},
                    'meta': {'sourceSha256AtCapture': self.sha}}
        if action == 'writeContext':
            rid = request.get('recordId')
            rec = next((copy.deepcopy(r) for r in self.records if r['id'] == rid), None) if rid else None
            cid = (rec.get('financialContext') or {}).get('claimId') if rec is not None else None
            if not cid:
                cid = request.get('claimId')
            cgroup = [copy.deepcopy(r) for r in self.records
                      if cid and (r.get('financialContext') or {}).get('claimId') == cid]
            aid = request.get('accountId')
            acct = next((copy.deepcopy(a) for a in self.accounts if a['id'] == aid), None) if aid else None
            rmap = {xid: copy.deepcopy(next((r for r in self.records if r['id'] == xid), None))
                    for xid in (request.get('recordIds') or [])}
            latest_anchors = {}
            for r in self.records:
                if r.get('status') in (0, 1) and r.get('type') == 2 and r.get('accountId'):
                    aid_k = r['accountId']
                    prev = latest_anchors.get(aid_k)
                    ts_k = r.get('timestamp') or 0
                    if prev is None or ts_k > prev['timestamp'] or (ts_k == prev['timestamp'] and r['id'] > prev['id']):
                        latest_anchors[aid_k] = {'id': r['id'], 'timestamp': ts_k, 'amount': r.get('amount')}
            return {'schemaVersion': 25101000101,
                    'data': {'books': copy.deepcopy(self.books), 'categories': copy.deepcopy(self.categories),
                             'accounts': copy.deepcopy(self.accounts), 'tags': copy.deepcopy(self.tags),
                             'tagGroups': copy.deepcopy(self.tag_groups),
                             'savings': copy.deepcopy(self.savings),
                             'currencyRates': copy.deepcopy(self.currency_rates),
                             'record': rec, 'claimGroup': cgroup, 'account': acct,
                             'latestAnchorsByAccount': latest_anchors, 'recordMap': rmap},
                    'meta': {'sourceSha256AtCapture': self.sha}}
        raise AssertionError(f'unexpected action: {action}')

    def apply_tx(self, tx_path):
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
                ops[-1][parts[0]][field] = val
        for op in ops:
            cls, pk, sets = op['class'], op['pk'], op['set']
            if cls == 'ICAssetModel':
                row = next(a for a in self.accounts if a['id'] == pk)
                if 'price' in sets:
                    row['rawPrice'] = sets['price']
            elif cls == 'ICRecordModel':
                if op['op'] == 'create':
                    fc = _ctx_defaults(
                        claimStatusType=sets['claimStatusType'], claimId=sets.get('claimId'),
                        isCustomClaim=sets['isCustomClaim'], realClaimPrice=sets.get('realClaimPrice'),
                        transferType=sets['transferType'], rates=sets['rates'],
                    )
                    self.records.append({
                        'id': pk, 'bookId': sets.get('mutipleBookPkey'), 'categoryId': sets.get('typePkey'),
                        'categoryIconTitle': sets.get('typeIconTitle'), 'categoryIconName': sets.get('typeIconName'),
                        'amount': sets['price'], 'currency': sets['currency'], 'type': sets['type'],
                        'status': sets['status'], 'remark': sets.get('remark'), 'claimRemark': sets.get('claimRemark'),
                        'accountId': sets.get('accountID'), 'fromAccountId': sets.get('fromAccountID'),
                        'toAccountId': sets.get('toAccountID'), 'noCount': sets['isNotCountOutcome'],
                        'noBudget': sets['isNoCountBudget'], 'tagKeys': sets.get('tagKeys'),
                        'rates': sets['rates'], 'timestamp': sets['timestamp'], 'modifyTp': sets['modifyTp'],
                        'syncStatus': sets['syncStatus'], 'financialContext': fc,
                    })
                else:
                    row = next(r for r in self.records if r['id'] == pk)
                    mapping = {'price': 'amount', 'fromAccountID': 'fromAccountId', 'toAccountID': 'toAccountId',
                               'accountID': 'accountId', 'mutipleBookPkey': 'bookId'}
                    fc_fields = {'claimStatusType', 'claimId', 'isCustomClaim', 'realClaimPrice'}
                    for k, v in sets.items():
                        if k in fc_fields:
                            row['financialContext'][k] = v
                        else:
                            row[mapping.get(k, k)] = v
        return {'ok': True, 'op': 'tx', 'format': 23, 'schemaVersion': 25101000101}


class V08Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='icost-v08-test-')
        self.root = Path(self.temp.name)
        self.realm = self.root / 'Data' / 'Library' / 'Application Support' / 'default.realm'
        self.realm.parent.mkdir(parents=True)
        self.realm.write_bytes(b'fake-realm')
        self.writer = self.root / 'writer'
        self.writer.write_text('#!/bin/sh\nexit 0\n')
        self.writer.chmod(0o755)
        self.state = self.root / 'state'
        self.fx = V08Fixture()

    def tearDown(self):
        self.temp.cleanup()

    def cli(self, args, *, fixture=None):
        fx = fixture or self.fx
        def fake_run(wargs, **_):
            tx_idx = wargs.index('--tx-file') + 1
            return fx.apply_tx(wargs[tx_idx])

        with patch.dict(os.environ, {'ICOST_REALM_PATH': str(self.realm), 'ICOST_REALM_WRITER': str(self.writer)}), \
                patch('icost_realm.sha256_file', return_value=fx.sha), \
                patch('icost_realm.app_running', return_value=False), \
                patch('icost_realm.run_writer', side_effect=fake_run):
            with redirect_stdout(io.StringIO()) as out:
                code = icost.main([*args, '--json'], reader=fx.reader,
                                  opener=lambda _: (_ for _ in ()).throw(AssertionError('no opener')),
                                  directory=self.state)
        return code, json.loads(out.getvalue())

    def confirm(self, args):
        code, dry = self.cli([*args, '--dry-run'])
        self.assertEqual(code, 0, dry)
        self.assertEqual(dry['status'], 'dry-run')
        code, res = self.cli([*args, '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual(code, 0, res)
        self.assertEqual(res['status'], 'confirmed', res)
        self.assertTrue(res['data']['readbackVerified'])
        return dry, res

    # ------------------------------------------------------------------ 1. reimburse read + windowed
    def test_reimburse_list_all_6_shapes_and_windowed_fetch(self):
        ts_2024 = dt.datetime(2024, 6, 1, 10, 0, tzinfo=TIMEZONE).timestamp() * 1000
        ts_2025 = dt.datetime(2025, 6, 1, 10, 0, tzinfo=TIMEZONE).timestamp() * 1000
        ts_2026 = dt.datetime(2026, 11, 1, 10, 0, tzinfo=TIMEZONE).timestamp() * 1000
        self.fx.records = [
            # 1. pending (4, 0) in 2026
            _rec('R-PEND', type=4, amount='120', timestamp=ts_2026,
                 financialContext={'claimStatusType': 0, 'claimId': 'CLM-PEND'}),
            # 2. settled_full (4,1)+(4,2) in 2024
            _rec('R-FULL-1', type=4, amount='200', timestamp=ts_2024,
                 financialContext={'claimStatusType': 1, 'claimId': 'CLM-FULL', 'realClaimPrice': '200'}),
            _rec('R-FULL-2', type=4, amount='200', timestamp=ts_2024 + 5000, accountId=None, toAccountId=ACCT_DEST,
                 categoryId=None, categoryIconTitle='报销入账', categoryIconName='报销入账', remark=CAT_EXP,
                 financialContext={'claimStatusType': 2, 'claimId': 'CLM-FULL'}),
            # 3. settled_partial (4,1)+(4,2)+(0,3) in 2025
            _rec('R-PART-1', type=4, amount='300', timestamp=ts_2025,
                 financialContext={'claimStatusType': 1, 'claimId': 'CLM-PART', 'realClaimPrice': '220', 'isCustomClaim': True}),
            _rec('R-PART-2', type=4, amount='220', timestamp=ts_2025 + 5000, accountId=None, toAccountId=ACCT_DEST,
                 categoryId=None, categoryIconTitle='报销入账', categoryIconName='报销入账', remark=CAT_EXP,
                 financialContext={'claimStatusType': 2, 'claimId': 'CLM-PART'}),
            _rec('R-PART-3', type=0, amount='80', timestamp=ts_2025 + 1.0,
                 financialContext={'claimStatusType': 3, 'claimId': 'CLM-PART'}),
            # 4. settled_excess (4,1)+(4,2)+(4,4)
            _rec('R-EXC-1', type=4, amount='50', timestamp=ts_2025 + 10000,
                 financialContext={'claimStatusType': 1, 'claimId': 'CLM-EXC', 'realClaimPrice': '60', 'isCustomClaim': True}),
            _rec('R-EXC-2', type=4, amount='60', timestamp=ts_2025 + 15000, accountId=None, toAccountId=ACCT_DEST,
                 categoryId=None, categoryIconTitle='报销入账', categoryIconName='报销入账', remark=CAT_EXP,
                 financialContext={'claimStatusType': 2, 'claimId': 'CLM-EXC'}),
            _rec('R-EXC-4', type=4, amount='10', timestamp=ts_2025 + 15001, accountId=ACCT_DEST, toAccountId='',
                 categoryId=None, categoryIconTitle='报销收入', categoryIconName='报销', remark=CAT_EXP,
                 financialContext={'claimStatusType': 4, 'claimId': 'CLM-EXC'}),
            # 5. cancelled_like (0,0) with claimId
            _rec('R-CANC', type=0, amount='45', timestamp=ts_2025 + 20000,
                 financialContext={'claimStatusType': 0, 'claimId': 'CLM-CANC'}),
            # 6. in_flight (4,1) without (4,2)
            _rec('R-INF', type=4, amount='75', timestamp=ts_2024 + 50000,
                 financialContext={'claimStatusType': 1, 'claimId': 'CLM-INF', 'realClaimPrice': '75'}),
        ]

        code, res = self.cli(['reimburse', 'list'])
        self.assertEqual(code, 0)
        summary = res['data']['summary']
        self.assertEqual(summary['totalGroups'], 6)
        self.assertEqual(summary['shapeCounts'], {
            'cancelled_like': 1, 'in_flight': 1, 'pending': 1,
            'settled_excess': 1, 'settled_full': 1, 'settled_partial': 1,
        })
        self.assertEqual(summary['byCurrency']['CNY']['pendingAmount'], '120')
        self.assertEqual(summary['byCurrency']['CNY']['inFlightAmount'], '75')
        self.assertEqual(summary['byCurrency']['CNY']['uncollectedAmount'], '195')
        self.assertEqual(summary['byCurrency']['CNY']['receivedAmount'], '480')
        self.assertEqual(summary['byCurrency']['CNY']['selfPaidAmount'], '80')
        self.assertEqual(summary['byCurrency']['CNY']['excessAmount'], '10')

        # Status filter
        _, pend = self.cli(['reimburse', 'list', '--status', 'pending'])
        self.assertEqual(pend['data']['total'], 1)
        self.assertEqual(pend['data']['items'][0]['claimId'], 'CLM-PEND')

        # Show by record ID OR claim ID
        _, sh1 = self.cli(['reimburse', 'show', 'R-PART-3'])
        _, sh2 = self.cli(['reimburse', 'show', 'CLM-PART'])
        self.assertEqual(sh1['data']['group']['claimId'], 'CLM-PART')
        self.assertEqual(sh1['data']['group']['shape'], 'settled_partial')
        self.assertTrue(sh1['data']['group']['equationsOk'])
        self.assertEqual(sh1['data']['group'], sh2['data']['group'])

        # Continuous <=367d windowed fallback catches 2024 + 2025 + 2026 records across multiple windows
        self.fx.finance_only = True
        code_w, res_w = self.cli(['reimburse', 'list'])
        self.assertEqual(code_w, 0)
        self.assertEqual(res_w['data']['fetchMode'], 'windowed-finance')
        self.assertEqual(res_w['data']['summary']['totalGroups'], 6)
        self.assertGreaterEqual(len(self.fx.finance_calls), 6)
        for fms, tms in self.fx.finance_calls:
            self.assertLessEqual(tms - fms, 367 * 86400000)

    # ------------------------------------------------------------------ 2. reimburse create / settle / delete
    def test_reimburse_create_settle_full_partial_excess_stay_pending_and_delete(self):
        # Create pending reimbursement
        _, created = self.confirm([
            'reimburse', 'create', '--book', '日常', '--category', '餐饮',
            '--account', ACCT_TEST, '--amount', '100', '--date', '2026-12-20', '--time', '12:00',
            '--note', 'team lunch', '--tag', '差旅',
        ])
        rec_id = created['data']['target']['id']
        claim_id = created['data']['target']['claimId']
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_TEST)['rawPrice'], '900')

        # 2a. Full settle
        _, s_full = self.confirm([
            'reimburse', 'settle', rec_id, '--to-account', ACCT_DEST,
            '--date', '2026-12-21', '--time', '09:00',
        ])
        self.assertEqual(s_full['data']['after']['mode'], 'full')
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_DEST)['rawPrice'], '600')
        receipt = next(r for r in self.fx.records if (r.get('financialContext') or {}).get('claimStatusType') == 2)
        self.assertEqual(receipt['remark'], CAT_EXP)
        self.assertEqual(receipt['categoryIconTitle'], '报销入账')

        # Already settled cannot be settled again
        code_err, err = self.cli(['reimburse', 'settle', claim_id, '--to-account', ACCT_DEST])
        self.assertEqual((code_err, err['code']), (1, 'CLAIM_ALREADY_SETTLED'))

        # Atomic group delete restores both accounts
        _, deleted = self.confirm(['reimburse', 'delete', claim_id])
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_TEST)['rawPrice'], '1000')
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_DEST)['rawPrice'], '500')

        # 2b. Partial settle (self-paid)
        _, c2 = self.confirm([
            'reimburse', 'create', '--book', '日常', '--category', '餐饮',
            '--account', ACCT_TEST, '--amount', '200', '--date', '2026-12-22', '--time', '12:00',
        ])
        id2 = c2['data']['target']['id']
        _, s_part = self.confirm([
            'reimburse', 'settle', id2, '--to-account', ACCT_DEST, '--amount', '140',
            '--date', '2026-12-22', '--time', '18:00',
        ])
        self.assertEqual(s_part['data']['after']['mode'], 'partial')
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_TEST)['rawPrice'], '800')
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_DEST)['rawPrice'], '640')
        self.confirm(['reimburse', 'delete', id2])

        # 2c. Partial settle --stay-pending
        _, c3 = self.confirm([
            'reimburse', 'create', '--book', '日常', '--category', '餐饮',
            '--account', ACCT_TEST, '--amount', '100', '--date', '2026-12-23', '--time', '12:00',
        ])
        id3 = c3['data']['target']['id']
        _, s_stay = self.confirm([
            'reimburse', 'settle', id3, '--to-account', ACCT_DEST, '--amount', '40',
            '--date', '2026-12-23', '--time', '18:00', '--stay-pending',
        ])
        self.assertEqual(s_stay['data']['after']['mode'], 'partial-stay-pending')
        rem_id = s_stay['data']['after']['extraRecords'][0]['id']
        rem_rec = next(r for r in self.fx.records if r['id'] == rem_id)
        self.assertEqual((rem_rec['type'], rem_rec['amount']), (4, '60'))
        self.confirm(['reimburse', 'delete', id3])
        self.confirm(['reimburse', 'delete', rem_id])

        # 2d. Excess settle
        _, c4 = self.confirm([
            'reimburse', 'create', '--book', '日常', '--category', '餐饮',
            '--account', ACCT_TEST, '--amount', '80', '--date', '2026-12-24', '--time', '12:00',
        ])
        id4 = c4['data']['target']['id']
        _, s_exc = self.confirm([
            'reimburse', 'settle', id4, '--to-account', ACCT_DEST, '--amount', '95',
            '--date', '2026-12-24', '--time', '18:00',
        ])
        self.assertEqual(s_exc['data']['after']['mode'], 'excess')
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_TEST)['rawPrice'], '920')
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_DEST)['rawPrice'], '595')
        self.confirm(['reimburse', 'delete', id4])
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_TEST)['rawPrice'], '1000')
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_DEST)['rawPrice'], '500')

    # ------------------------------------------------------------------ 3. reconcile & dedupe
    def test_reconcile_balances_and_integrity_anomalies_and_dedupe(self):
        # Set rawPrice to match exact formula for ACCT_TEST (1000), ACCT_DEST (500), ACCT_USD (100)
        # ACCT_TEST: anchor 1200 @ ts=1000; after: -100 (exp) -100 (cST=0) -100 (cST=1) + 0 (cST=3) -> 900
        # Wait: let's set ACCT_TEST rawPrice='900', ACCT_DEST rawPrice='600', ACCT_ALT rawPrice='200'
        self.fx.accounts[0]['rawPrice'] = '900'
        self.fx.accounts[1]['rawPrice'] = '100'
        self.fx.accounts[2]['rawPrice'] = '-0.01'  # negative 1900-01-01 record -0.01 -> mismatch if not included, match if included!
        self.fx.accounts[3]['rawPrice'] = '100'
        self.fx.accounts[4]['rawPrice'] = '-50'
        self.fx.records = [
            _rec('ANCH-1', type=2, amount='1200', accountId=ACCT_TEST, fromAccountId=None,
                 categoryId=None, timestamp=1000.0),
            _rec('EXP-1', type=0, amount='100', accountId=ACCT_TEST, timestamp=2000.0),
            _rec('EXP-SKIP', type=0, amount='999', accountId=ACCT_TEST, timestamp=2500.0,
                 financialContext={'isNotCountAsset': True}),
            # Partial claim on ACCT_TEST -> ACCT_DEST: orig 200, received 100, self-paid 100
            _rec('C1', type=4, amount='200', accountId=ACCT_TEST, fromAccountId=ACCT_TEST, toAccountId=ACCT_DEST,
                 timestamp=3000.0, financialContext={'claimStatusType': 1, 'claimId': 'CLM-1', 'realClaimPrice': '100', 'isCustomClaim': True}),
            _rec('C2', type=4, amount='100', accountId=None, fromAccountId=ACCT_TEST, toAccountId=ACCT_DEST,
                 categoryId=None, timestamp=3100.0, financialContext={'claimStatusType': 2, 'claimId': 'CLM-1'}),
            _rec('C3', type=0, amount='100', accountId=ACCT_TEST, fromAccountId=ACCT_TEST, timestamp=3001.0,
                 financialContext={'claimStatusType': 3, 'claimId': 'CLM-1'}),
            # 1900-01-01 negative epoch on ACCT_ALT (no anchor)
            _rec('OLD-1900', type=0, amount='0.01', accountId=ACCT_ALT, timestamp=-2209190743000.0),
            # Borrow 50 on ACCT_DEBT from ACCT_DEBT -> ACCT_ALT? No, from ACCT_DEBT -> ACCT_ALT would change ALT. Put on USD? No, keep rawPrice=-50 via anchor!
            _rec('ANCH-DEBT', type=2, amount='-50', accountId=ACCT_DEBT, fromAccountId=None, categoryId=None, timestamp=1000.0),
            # Anchor on USD 100
            _rec('ANCH-USD', type=2, amount='100', currency='USD', accountId=ACCT_USD, fromAccountId=None, categoryId=None, timestamp=1000.0),
            # Combination parent + 2 children + dangling tag + orphan category + orphan fee
            _rec('COMBO-P', type=0, amount='30', accountId=None, fromAccountId=None, timestamp=4000.0,
                 financialContext={'combinationFlag': 1, 'combinationRelatedPkey': 'COMBO-C1,COMBO-C2'}),
            _rec('COMBO-C1', type=0, amount='15', accountId=ACCT_ALT, timestamp=4000.0, status=0,
                 financialContext={'combinationFlag': 0, 'combinationRelatedPkey': 'COMBO-P', 'isNotCountAsset': True}),
            _rec('COMBO-C2', type=0, amount='15', accountId=ACCT_DEST, timestamp=4000.0, status=0,
                 financialContext={'combinationFlag': 0, 'combinationRelatedPkey': 'COMBO-P', 'isNotCountAsset': True}),
            # Duplicate pair within 30s (same amount, currency, account) -> excluded from asset count so balances stay clean
            _rec('DUP-1', type=0, amount='25.00', accountId=ACCT_TEST, timestamp=5000000.0,
                 categoryId='MISSING-CAT', tagKeys='BBBBBBBB-BBBB-4BBB-8BBB-BBBBBBBBBBBB',
                 financialContext={'isNotCountAsset': True}),
            _rec('DUP-2', type=0, amount='25', accountId=ACCT_TEST, timestamp=5030000.0,
                 categoryId=CAT_EXP, financialContext={'isNotCountAsset': True}),
        ]

        code, rec_res = self.cli(['reconcile', '--include-monthly'])
        self.assertEqual(code, 0, rec_res)
        d = rec_res['data']
        self.assertEqual(d['summary']['accountsChecked'], 5)
        self.assertEqual(d['summary']['accountsMatched'], 5)
        self.assertEqual(d['summary']['accountsMismatched'], 0)
        self.assertEqual(d['integrity']['tags']['danglingRecordCount'], 1)
        self.assertEqual(d['integrity']['categories']['orphanCategoryCount'], 1)
        self.assertEqual(d['integrity']['combinations']['parentCount'], 1)
        self.assertIn('doubleCountWarning', d['integrity']['combinations'])
        self.assertTrue(d['monthlyPreview']['months'])

        # Dedupe within 120s finds DUP-1 & DUP-2
        code_d, ded = self.cli(['dedupe', '--window', '120'])
        self.assertEqual(code_d, 0)
        self.assertEqual(ded['data']['candidateGroupCount'], 1)
        self.assertEqual([r['id'] for r in ded['data']['groups'][0]['records']], ['DUP-1', 'DUP-2'])
        self.assertTrue(ded['data']['readOnly'])
        self.assertFalse(ded['data']['autoDelete'])

        # Tighter window 10s or --same-category finds 0
        _, ded_tight = self.cli(['dedupe', '--window', '10'])
        self.assertEqual(ded_tight['data']['candidateGroupCount'], 0)
        _, ded_cat = self.cli(['dedupe', '--window', '120', '--same-category'])
        self.assertEqual(ded_cat['data']['candidateGroupCount'], 0)

    # ------------------------------------------------------------------ 4. transfer edit / delete + guards
    def test_transfer_edit_delete_and_guards(self):
        self.fx.records = [
            _rec('XFER-1', type=3, amount='100', categoryId=None, categoryIconTitle='转账', categoryIconName='转账',
                 accountId=None, fromAccountId=ACCT_TEST, toAccountId=ACCT_DEST,
                 remark='icost-cli:req-1\ninitial', timestamp=1796090400000.0),
            _rec('XFER-FEE', type=3, amount='50', categoryId=None, accountId=None,
                 fromAccountId=ACCT_TEST, toAccountId=ACCT_DEST,
                 financialContext={'transferType': 0, 'feePrice': '1', 'feeRelatedPkey': 'FEE-PARTNER'}),
            _rec('XFER-TT1', type=3, amount='1', categoryId=None, accountId=ACCT_TEST,
                 fromAccountId=None, toAccountId=None, financialContext={'transferType': 1}),
            _rec('XFER-INST', type=3, amount='500', categoryId=None, accountId=None,
                 fromAccountId=ACCT_TEST, toAccountId=None, financialContext={'transferType': 6, 'installmentPKey': 'P1'}),
            _rec('XFER-FX', type=3, amount='10', currency='USD', categoryId=None, accountId=None,
                 fromAccountId=ACCT_TEST, toAccountId=ACCT_USD, financialContext={'transferType': 0}),
            _rec('XFER-DEBT', type=3, amount='20', categoryId=None, accountId=None,
                 fromAccountId=ACCT_DEBT, toAccountId=ACCT_TEST, financialContext={'transferType': 0}),
            _rec('XFER-SAV', type=3, amount='30', categoryId=None, accountId=None,
                 fromAccountId=ACCT_TEST, toAccountId=ACCT_DEST, financialContext={'transferType': 0}),
        ]
        self.fx.savings = [{'id': 'SAV-1', 'status': 0, 'relatedJson': json.dumps({'1': 'XFER-SAV'})}]

        # Edit amount + swap/change fromAccount -> ACCT_ALT + preserve icost-cli marker
        _, edited = self.confirm([
            'transfer', 'edit', 'XFER-1', '--amount', '150', '--from-account', ACCT_ALT,
            '--note', 'updated', '--date', '2026-12-25', '--time', '14:30',
        ])
        self.assertEqual(edited['data']['after']['amount'], '150')
        self.assertEqual(edited['data']['after']['remark'], 'icost-cli:req-1\nupdated')
        # Old from ACCT_TEST got +100 -> 1100; new from ACCT_ALT got -150 -> 50; to ACCT_DEST got +50 -> 550
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_TEST)['rawPrice'], '1100')
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_ALT)['rawPrice'], '50')
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_DEST)['rawPrice'], '550')

        # Soft-delete XFER-1 reverses ACCT_ALT (+150 -> 200) and ACCT_DEST (-150 -> 400)
        _, deleted = self.confirm(['transfer', 'delete', 'XFER-1'])
        self.assertEqual(deleted['data']['after']['status'], 2)
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_ALT)['rawPrice'], '200')
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_DEST)['rawPrice'], '400')

        # Guards
        for bad_id, expected_code in [
            ('XFER-FEE', 'UNSUPPORTED_TRANSFER_TYPE'),
            ('XFER-TT1', 'UNSUPPORTED_TRANSFER_TYPE'),
            ('XFER-INST', 'UNSUPPORTED_TRANSFER_TYPE'),
            ('XFER-FX', 'UNSUPPORTED_TRANSFER_TYPE'),
            ('XFER-DEBT', 'TRANSFER_LINKED_TO_DEBT'),
            ('XFER-SAV', 'TRANSFER_LINKED_TO_SAVING'),
        ]:
            code, err = self.cli(['transfer', 'delete', bad_id])
            self.assertEqual((code, err['code']), (1, expected_code), bad_id)

    def test_reimburse_and_transfer_extra_guards_and_reconcile_refunds_fees(self):
        # 1. reimburse create on TEST_ID forces noCount=True, noBudget=True
        _, c_test = self.confirm([
            'reimburse', 'create', '--book', BOOK_TEST, '--category', '餐饮',
            '--amount', '12.34', '--date', '2026-12-26', '--time', '08:00',
        ])
        self.assertTrue(c_test['data']['after']['noCount'])
        self.assertTrue(c_test['data']['after']['noBudget'])
        rec_t = c_test['data']['target']['id']

        # Negative guards on settle
        code, err = self.cli(['reimburse', 'settle', rec_t, '--to-account', ACCT_USD])
        self.assertEqual((code, err['code']), (1, 'ACCOUNT_CURRENCY_MISMATCH'))
        code, err = self.cli(['reimburse', 'settle', rec_t, '--to-account', ACCT_DEST, '--amount', '20', '--stay-pending'])
        self.assertEqual((code, err['code']), (1, 'INVALID_ARGUMENTS'))
        code, err = self.cli(['reimburse', 'settle', rec_t, '--to-account', ACCT_DEST, '--date', '2026-12-25'])
        self.assertEqual((code, err['code']), (1, 'INVALID_DATE'))
        self.confirm(['reimburse', 'delete', rec_t])

        # 2. transfer edit swap fromAccount <-> toAccount + --book / --clear-book
        self.fx.records.append(
            _rec('XFER-SWAP', type=3, amount='100', bookId=BOOK_DAILY, categoryId=None,
                 accountId=None, fromAccountId=ACCT_TEST, toAccountId=ACCT_DEST,
                 timestamp=1796090400000.0)
        )
        # Swap ACCT_TEST -> ACCT_DEST into ACCT_DEST -> ACCT_TEST and clear book
        _, swapped = self.confirm([
            'transfer', 'edit', 'XFER-SWAP', '--from-account', ACCT_DEST, '--to-account', ACCT_TEST,
            '--clear-book',
        ])
        self.assertIsNone(swapped['data']['after']['bookId'])
        # ACCT_TEST: +200 (1000 -> 1200), ACCT_DEST: -200 (500 -> 300)
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_TEST)['rawPrice'], '1200')
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_DEST)['rawPrice'], '300')

        # transfer edit rejects UNSUPPORTED_TRANSFER_TYPE (e.g. fee transfer)
        self.fx.records.append(
            _rec('XFER-FEE2', type=3, amount='50', categoryId=None, accountId=None,
                 fromAccountId=ACCT_TEST, toAccountId=ACCT_DEST,
                 financialContext={'transferType': 0, 'feePrice': '1', 'feeRelatedPkey': 'F2'})
        )
        code, err = self.cli(['transfer', 'edit', 'XFER-FEE2', '--amount', '60'])
        self.assertEqual((code, err['code']), (1, 'UNSUPPORTED_TRANSFER_TYPE'))

        # 3. reconcile detects dangling refund, orphan fee, feeInAsset mismatch, stale in-flight claim, equation mismatch
        old_ts = dt.datetime(2025, 1, 1, 10, 0, tzinfo=TIMEZONE).timestamp() * 1000
        self.fx.records.extend([
            _rec('REF-ORIG', type=0, amount='50', financialContext={'refundPrice': '20', 'refundRelatedPkey': 'REF-GRP-1', 'isNotCountAsset': True}),
            _rec('REF-ORPHAN', type=5, amount='15', financialContext={'refundRelatedPkey': None, 'isNotCountAsset': True}),
            _rec('FEE-MAIN', type=3, amount='100', accountId=None, fromAccountId=ACCT_TEST, toAccountId=ACCT_DEST,
                 financialContext={'feePrice': '2', 'feeRelatedPkey': 'FEE-SUB', 'feeInAssetPkey': ACCT_DEST, 'isNotCountAsset': True}),
            _rec('FEE-SUB', type=3, amount='2', accountId=ACCT_TEST, fromAccountId=None, toAccountId=None,
                 financialContext={'transferType': 1, 'isNotCountAsset': True}),
            _rec('FEE-ORPHAN', type=3, amount='1', accountId=ACCT_TEST, fromAccountId=None, toAccountId=None,
                 financialContext={'transferType': 1, 'isNotCountAsset': True}),
            _rec('CLM-STALE', type=4, amount='88', timestamp=old_ts,
                 financialContext={'claimStatusType': 1, 'claimId': 'CLM-STALE-ID', 'realClaimPrice': '88', 'isNotCountAsset': True}),
            _rec('CLM-BAD-1', type=4, amount='100', timestamp=old_ts,
                 financialContext={'claimStatusType': 1, 'claimId': 'CLM-BAD-ID', 'realClaimPrice': '90', 'isNotCountAsset': True}),
            _rec('CLM-BAD-2', type=4, amount='80', accountId=None, toAccountId=ACCT_DEST, timestamp=old_ts + 1000,
                 financialContext={'claimStatusType': 2, 'claimId': 'CLM-BAD-ID', 'isNotCountAsset': True}),
        ])
        _, rec_res = self.cli(['reconcile', '--stale-claim-days', '30'])
        integ = rec_res['data']['integrity']
        self.assertEqual(integ['refunds']['missingKeyCount'], 1)
        self.assertEqual(integ['refunds']['danglingGroupCount'], 1)
        self.assertEqual(integ['fees']['orphanFeeCount'], 1)
        self.assertEqual(integ['fees']['feeInAssetMismatchCount'], 1)
        self.assertGreaterEqual(integ['claims']['staleInFlightCount'], 1)
        self.assertEqual(len(integ['claims']['equationMismatches']), 1)

    def test_v08_blind_test_regressions_d1_d2_d3_d4_d6(self):
        # D1: reimburse delete must reject plain type=0 expenses (with or without claimId)
        self.fx.records = [
            _rec('PLAIN-EXP', type=0, amount='17', accountId=ACCT_TEST, timestamp=2000.0),
            _rec('CANC-EXP', type=0, amount='25', accountId=ACCT_TEST, timestamp=2100.0,
                 financialContext={'claimStatusType': 0, 'claimId': 'CLM-CANC-ONLY'}),
        ]
        for bad_id in ('PLAIN-EXP', 'CANC-EXP'):
            code, err = self.cli(['reimburse', 'delete', bad_id])
            self.assertEqual((code, err['code']), (1, 'CLAIM_UNSUPPORTED_RECORD'), bad_id)
            self.assertEqual(next(r for r in self.fx.records if r['id'] == bad_id)['status'], 1)
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_TEST)['rawPrice'], '1000')

        # D2 + D3 + D6: anchor-aware rawPrice, mutipleBookPkey='' readback, and 100.0 vs 100 NO_CHANGE
        anchor_ts = dt.datetime(2026, 12, 25, 0, 0, tzinfo=TIMEZONE).timestamp() * 1000
        pre_ts = dt.datetime(2026, 12, 20, 12, 0, tzinfo=TIMEZONE).timestamp() * 1000
        post_ts = dt.datetime(2026, 12, 27, 12, 0, tzinfo=TIMEZONE).timestamp() * 1000
        self.fx.accounts[0]['rawPrice'] = '1000'
        self.fx.accounts[1]['rawPrice'] = '500'
        self.fx.accounts[2]['rawPrice'] = '0'
        self.fx.accounts[3]['rawPrice'] = '0'
        self.fx.accounts[4]['rawPrice'] = '0'
        self.fx.records = [
            _rec('ANCH-T', type=2, amount='1000', accountId=ACCT_TEST, fromAccountId=None, categoryId=None, timestamp=anchor_ts),
            _rec('ANCH-D', type=2, amount='500', accountId=ACCT_DEST, fromAccountId=None, categoryId=None, timestamp=anchor_ts),
            # Pre-anchor plain transfer with bookId='' and amount='100.0'
            _rec('PRE-XFER', type=3, amount='100.0', bookId='', categoryId=None,
                 accountId=None, fromAccountId=ACCT_TEST, toAccountId=ACCT_DEST, timestamp=pre_ts),
        ]
        # D6: equivalent numeric amount '100' on '100.0' returns NO_CHANGE
        c_nc, e_nc = self.cli(['transfer', 'edit', 'PRE-XFER', '--amount', '100'])
        self.assertEqual((c_nc, e_nc['code']), (1, 'NO_CHANGE'))

        # D2 + D3: Pre-anchor transfer edit (amount 100.0 -> 120) keeps rawPrice unchanged and passes readback with bookId=''
        _, ed_pre = self.confirm(['transfer', 'edit', 'PRE-XFER', '--amount', '120', '--note', 'pre-edit'])
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_TEST)['rawPrice'], '1000')
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_DEST)['rawPrice'], '500')
        _, rec1 = self.cli(['reconcile'])
        self.assertEqual(rec1['data']['summary']['accountsMismatched'], 0)

        # D2: Cross-anchor edit (move PRE-XFER from pre_ts -> 2026-12-27 post-anchor) adjusts balances by -120 / +120
        self.confirm(['transfer', 'edit', 'PRE-XFER', '--date', '2026-12-27', '--time', '10:00'])
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_TEST)['rawPrice'], '880')
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_DEST)['rawPrice'], '620')
        _, rec2 = self.cli(['reconcile'])
        self.assertEqual(rec2['data']['summary']['accountsMismatched'], 0)

        # D2: Cross-anchor edit back (2026-12-27 -> 2026-12-20 pre-anchor) restores 1000 / 500
        self.confirm(['transfer', 'edit', 'PRE-XFER', '--date', '2026-12-20', '--time', '10:00'])
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_TEST)['rawPrice'], '1000')
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_DEST)['rawPrice'], '500')
        _, rec3 = self.cli(['reconcile'])
        self.assertEqual(rec3['data']['summary']['accountsMismatched'], 0)

        # D2 + D3: Pre-anchor transfer delete keeps rawPrice unchanged and passes readback with bookId=''
        self.confirm(['transfer', 'delete', 'PRE-XFER'])
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_TEST)['rawPrice'], '1000')
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_DEST)['rawPrice'], '500')
        _, rec4 = self.cli(['reconcile'])
        self.assertEqual(rec4['data']['summary']['accountsMismatched'], 0)

        # D2: Pre-anchor reimburse create + pre-anchor reimburse settle + pre-anchor reimburse delete keep balances unchanged & reconcile N/N
        _, r_pre = self.confirm([
            'reimburse', 'create', '--book', '日常', '--category', '餐饮',
            '--account', ACCT_TEST, '--amount', '55', '--date', '2026-12-20', '--time', '12:00',
        ])
        r_pre_id = r_pre['data']['target']['id']
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_TEST)['rawPrice'], '1000')
        _, rec5 = self.cli(['reconcile'])
        self.assertEqual(rec5['data']['summary']['accountsMismatched'], 0)

        self.confirm([
            'reimburse', 'settle', r_pre_id, '--to-account', ACCT_DEST,
            '--date', '2026-12-21', '--time', '12:00',
        ])
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_DEST)['rawPrice'], '500')
        _, rec6 = self.cli(['reconcile'])
        self.assertEqual(rec6['data']['summary']['accountsMismatched'], 0)

        self.confirm(['reimburse', 'delete', r_pre_id])
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_TEST)['rawPrice'], '1000')
        self.assertEqual(next(a for a in self.fx.accounts if a['id'] == ACCT_DEST)['rawPrice'], '500')
        _, rec7 = self.cli(['reconcile'])
        self.assertEqual(rec7['data']['summary']['accountsMismatched'], 0)

        # D4: windowed list records include syncStatus / categoryIconTitle / categoryIconName
        self.fx.records.append(_rec('WIN-CHK', type=4, amount='10', timestamp=post_ts,
                                    financialContext={'claimStatusType': 0, 'claimId': 'CLM-WIN'}))
        self.fx.finance_only = True
        _, wres = self.cli(['reimburse', 'list', '--windowed'])
        m0 = wres['data']['items'][0]['records'][0]
        self.assertIn('syncStatus', m0)
        self.assertIn('categoryIconTitle', m0)
        self.assertIn('categoryIconName', m0)

    def test_doctor_reports_v08_policy(self):
        code, doc = self.cli(['doctor'])
        self.assertEqual(code, 0)
        wp = doc['data']['writePolicy']
        self.assertIn('reimburseManagement', wp)
        self.assertIn('reconcileAndDedupe', wp)
        self.assertIn('transferManagement', wp)
        self.assertIn('v08Capabilities', wp['directRealmWrites'])

    def test_transfer_edit_strip_marker(self):
        self.fx.records = [
            _rec('XFER-M', type=3, amount='100', categoryId=None, categoryIconTitle='转账', categoryIconName='转账',
                 accountId=None, fromAccountId=ACCT_TEST, toAccountId=ACCT_DEST,
                 remark='icost-cli:req-xfer-99\n跨卡转账\n第二行', timestamp=1796090400000.0),
        ]
        # Default without --strip-marker preserves marker
        code, err = self.cli(['transfer', 'edit', 'XFER-M', '--note', '跨卡转账\n第二行'])
        self.assertEqual((code, err['code']), (1, 'NO_CHANGE'))

        # Explicit --strip-marker removes only first line
        _, dry = self.cli(['transfer', 'edit', 'XFER-M', '--strip-marker'])
        self.assertEqual(dry['data']['after']['remark'], '跨卡转账\n第二行')
        self.assertTrue(any('stripped' in w for w in dry['data']['warnings']))
        self.confirm(['transfer', 'edit', 'XFER-M', '--strip-marker'])
        self.assertEqual(self.fx.records[0]['remark'], '跨卡转账\n第二行')

        # Repeating --strip-marker returns NO_CHANGE
        code, err = self.cli(['transfer', 'edit', 'XFER-M', '--strip-marker'])
        self.assertEqual((code, err['code']), (1, 'NO_CHANGE'))


if __name__ == '__main__':
    unittest.main()
