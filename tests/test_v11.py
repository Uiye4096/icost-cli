"""Offline unit tests for v1.1: full-auto installment writes and reconcile checks."""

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
from decimal import Decimal
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import icost
import icost_installment
import icost_reconcile
from icost_requests import TIMEZONE

BOOK_TEST = '0E5A0000-0000-4000-8000-000000000001'
ACCT_CREDIT = 'AAAAAAAA-1111-4111-8111-111111111111'
ACCT_CREDIT_2 = 'AAAAAAAA-2222-4222-8222-222222222222'
ACCT_CASH = 'BBBBBBBB-1111-4111-8111-111111111111'
ACCT_DEBT = 'CCCCCCCC-1111-4111-8111-111111111111'
CAT_EXP = 'CAT-EXP-1'


def _acct(pk, title, *, account_type=1, raw_price='0', installment_price=None, status=1, currency='CNY'):
    return {
        'id': pk, 'title': title, 'currency': currency, 'status': status,
        'archived': False, 'hidden': False, 'noUsedToRecord': False,
        'isNoCount': False, 'isHiddenCount': False,
        'accountType': account_type, 'depositType': 0, 'rawPrice': raw_price,
        'preferBookKey': None, 'classifyName': '信用卡' if account_type == 1 else '现金',
        'iconColorHex': '', 'groupId': None, 'borrowStartTp': 0, 'borrowEndTp': 0,
        'installmentPrice': installment_price, 'debtLimit': '1000' if account_type == 1 else None,
        'remark': '', 'modifyTp': 1700000000000.0, 'syncStatus': 1, 'timestamp': 0,
    }


def _rec(pk, *, rtype=0, amount='10', account_id=None, from_id=None, to_id=None,
         ts=1735000000000.0, status=1, ctx=None, book_id=BOOK_TEST, cat_id=CAT_EXP):
    fc = {
        'claimStatusType': 0, 'claimId': None, 'isCustomClaim': False, 'realClaimPrice': None,
        'refundPrice': None, 'refundRelatedPkey': None, 'refundStatusType': 0,
        'transferType': 0, 'feePrice': None, 'feeRelatedPkey': None, 'feeInAssetPkey': None,
        'discountPrice': None, 'discountRelatedPkey': None, 'discountInAssetPkey': None,
        'rates': '{"CNY":{"CNY":1}}', 'totalInstallmentCount': 0, 'currentInstallmentIndex': 0,
        'installmentPKey': None, 'originalInstallmentPKey': None, 'isOriginInstallment': False,
        'isNotCountAsset': False, 'assetUpdateType': 0, 'combinationFlag': 0,
        'combinationRelatedPkey': None, 'extraPrice': None, 'autoAccountKey': None, 'isAutoRecord': False,
    }
    if ctx:
        fc.update(ctx)
    return {
        'id': pk, 'bookId': book_id, 'categoryId': cat_id, 'amount': amount, 'currency': 'CNY',
        'type': rtype, 'status': status, 'remark': 'test', 'accountId': account_id,
        'fromAccountId': from_id, 'toAccountId': to_id, 'noCount': False, 'noBudget': False,
        'tagKeys': None, 'timestamp': ts, 'modifyTp': ts, 'syncStatus': 1,
        'categoryIconTitle': '餐饮', 'categoryIconName': 'food_1', 'rates': fc['rates'],
        'financialContext': fc,
    }


class FakeV11Store:
    def __init__(self):
        self.books = [{'id': BOOK_TEST, 'title': 'Agent CLI 测试', 'currency': 'CNY',
                       'isDefault': True, 'archived': False, 'status': 0}]
        self.categories = [{
            'id': CAT_EXP, 'title': '餐饮', 'type': 0, 'bookId': BOOK_TEST,
            'imageName': 'food_1', 'iconColorHex': '#FF0000', 'iconStyle': 0,
            'level': 0, 'parentId': None, 'deleted': False, 'archived': False, 'status': 0, 'index': 0,
        }, {
            'id': '0digital', 'title': 'Digital', 'type': 0, 'bookId': '',
            'imageName': 'color_work_16', 'iconColorHex': '#B5DAFE', 'iconStyle': 3,
            'level': 0, 'parentId': None, 'deleted': False, 'archived': False, 'status': 1, 'index': 29,
        }, {
            'id': 'GLOBAL-FOOD-BUILTIN', 'title': '餐饮', 'type': 0, 'bookId': '',
            'imageName': 'food_1', 'iconColorHex': '#FF0000', 'iconStyle': 0,
            'level': 0, 'parentId': None, 'deleted': False, 'archived': False, 'status': 1, 'index': 1,
        }]
        self.accounts = [
            _acct(ACCT_CREDIT, '测试信用卡A', account_type=1, raw_price='0'),
            _acct(ACCT_CREDIT_2, '测试信用卡B', account_type=1, raw_price='100'),
            _acct(ACCT_CASH, '测试现金', account_type=0, raw_price='500'),
            _acct(ACCT_DEBT, '测试借入', account_type=2, raw_price='-200'),
        ]
        self.tags = [{'id': '11111111-1111-4111-8111-111111111111', 'title': '分期标签', 'archived': False, 'status': 0}]
        self.anchor_ts = dt.datetime(2026, 12, 1, 12, 0, tzinfo=TIMEZONE).timestamp() * 1000
        self.records = [
            _rec('ANC-CREDIT-1', rtype=2, amount='0', account_id=ACCT_CREDIT, ts=self.anchor_ts, cat_id=None, book_id=None),
            _rec('ANC-CREDIT-2', rtype=2, amount='100', account_id=ACCT_CREDIT_2, ts=self.anchor_ts, cat_id=None, book_id=None),
            _rec('ANC-CASH-1', rtype=2, amount='500', account_id=ACCT_CASH, ts=self.anchor_ts, cat_id=None, book_id=None),
            _rec('ANC-DEBT-1', rtype=2, amount='-200', account_id=ACCT_DEBT, ts=self.anchor_ts, cat_id=None, book_id=None),
        ]
        self.regular_plans = []
        self.sha = 'a' * 64

    def meta(self):
        return {'appVersion': '4.7.0', 'schemaVersion': 25101000101,
                'sourceSha256AtCapture': self.sha, 'sourceChangedAfterCapture': False}

    def reader(self, req):
        action = req['action']
        if action == 'doctor':
            return {'schemaVersion': 25101000101, 'data': {'realmReadable': True, 'modelsCount': 25}, 'meta': self.meta()}
        if action == 'fullAudit':
            return {'schemaVersion': 25101000101, 'meta': self.meta(), 'data': {
                'books': copy.deepcopy(self.books), 'categories': copy.deepcopy(self.categories),
                'accounts': copy.deepcopy(self.accounts), 'tags': copy.deepcopy(self.tags),
                'tagGroups': [], 'regularPlans': copy.deepcopy(self.regular_plans),
                'templates': [], 'budgets': [], 'savings': [], 'currencyRates': None,
                'records': copy.deepcopy([r for r in self.records if r.get('status') in (0, 1)]),
                'total': len([r for r in self.records if r.get('status') in (0, 1)]),
            }}
        if action == 'regularPlans':
            inst_recs = [r for r in self.records
                         if r.get('status') in (0, 1) and ((r.get('financialContext') or {}).get('installmentPKey')
                         or (r.get('type') == 3 and (r.get('financialContext') or {}).get('transferType') in (4, 5, 6)))]
            return {'schemaVersion': 25101000101, 'meta': self.meta(), 'data': {
                'items': copy.deepcopy(self.regular_plans),
                'installmentRecords': copy.deepcopy(inst_recs),
                'books': copy.deepcopy(self.books), 'categories': copy.deepcopy(self.categories),
                'accounts': copy.deepcopy(self.accounts), 'tags': copy.deepcopy(self.tags),
            }}
        if action == 'writeContext':
            anchors = {}
            for r in self.records:
                if r.get('status') in (0, 1) and r.get('type') == 2 and r.get('accountId'):
                    anchors[r['accountId']] = {'id': r['id'], 'timestamp': r['timestamp'], 'amount': r['amount']}
            reg_item = next((p for p in self.regular_plans if p['id'] == req.get('regularId')), None) if req.get('regularId') else None
            target_inst = req.get('installmentId')
            inst_recs = []
            if req.get('includeInstallmentRecords') or target_inst is not None:
                for r in self.records:
                    if r.get('status') not in (0, 1):
                        continue
                    fc = r.get('financialContext') or {}
                    if target_inst is not None:
                        if fc.get('installmentPKey') == target_inst:
                            inst_recs.append(r)
                    elif fc.get('installmentPKey') or (r.get('type') == 3 and fc.get('transferType') in (4, 5, 6)):
                        inst_recs.append(r)
            aid = req.get('accountId')
            acct_refs = [copy.deepcopy(r) for r in self.records
                         if r.get('status') in (0, 1) and aid and aid in (r.get('accountId'), r.get('fromAccountId'), r.get('toAccountId'))] if aid else []
            rec_map = {r['id']: copy.deepcopy(r) for r in self.records if r['id'] in set(req.get('recordIds') or [])} if req.get('recordIds') else {}
            return {'schemaVersion': 25101000101, 'meta': self.meta(), 'data': {
                'books': copy.deepcopy(self.books), 'categories': copy.deepcopy(self.categories),
                'accounts': copy.deepcopy(self.accounts), 'tags': copy.deepcopy(self.tags),
                'tagGroups': [], 'latestAnchorsByAccount': anchors,
                'existingRecordPkeys': [r['id'] for r in self.records],
                'regularPlans': copy.deepcopy(self.regular_plans) if (req.get('includeRegularPlans') or req.get('regularId')) else [],
                'regularPlan': copy.deepcopy(reg_item),
                'installmentRecords': copy.deepcopy(inst_recs),
                'account': next((copy.deepcopy(a) for a in self.accounts if a['id'] == aid), None),
                'accountRefs': acct_refs,
                'accountTemplateRefs': [],
                'sortRows': [],
                'recordMap': rec_map,
            }}
        raise AssertionError(f'Unexpected reader action: {action}')

    def apply_tx(self, tx_text):
        ops = []
        for raw in tx_text.splitlines():
            tok = raw.strip().split()
            if not tok:
                continue
            if tok[0] in ('create', 'update', 'delete'):
                ops.append({'op': tok[0], 'cls': tok[1], 'pk': tok[2], 'set': {}})
            elif tok[0] == 'set':
                kind, field = tok[1], tok[2]
                if kind == 'null':
                    val = None
                elif kind == 'string':
                    import base64
                    val = '' if tok[3] == '-' else base64.b64decode(tok[3]).decode('utf-8')
                elif kind == 'binary':
                    val = None if tok[3] == '-' else tok[3]
                elif kind == 'int':
                    val = int(tok[3])
                elif kind == 'double':
                    val = float(tok[3])
                elif kind == 'bool':
                    val = tok[3] in ('1', 'true')
                else:
                    raise AssertionError(kind)
                ops[-1]['set'][field] = val

        for op in ops:
            cls, pk, s = op['cls'], op['pk'], op['set']
            if cls == 'PSRegularAccountingModel':
                if op['op'] == 'create':
                    assert not any(p['id'] == pk for p in self.regular_plans), f'duplicate plan {pk}'
                    self.regular_plans.append({
                        'id': pk, 'name': s['name'], 'type': s['type'], 'recordType': s['recordType'],
                        'price': s['price'], 'currency': s['currency'], 'symbol': s['symbol'],
                        'repeatType': s['repeatType'], 'interval': s['interval'], 'repeatDays': s.get('repeatDays'),
                        'maxCount': s['maxCount'], 'handledCount': s['handledCount'], 'ungeneratedCount': s['ungeneratedCount'],
                        'startTimestamp': s['startTimestamp'], 'endTimestamp': s['endTimestamp'],
                        'workingTp': s['workingTp'], 'installmentStartTp': s['installmentStartTp'],
                        'bookId': s.get('mutipleBookPkey'), 'categoryId': s.get('typePkey'),
                        'categoryIconTitle': s.get('typeIconTitle'), 'categoryIconName': s.get('typeIconName'),
                        'accountId': s.get('accountID'), 'toAccountId': s.get('toAccountID'),
                        'installmentAccountId': s.get('installmentAccountId'),
                        'originRecordId': s.get('originRecordId'),
                        'originalInstallmentPKey': s.get('originalInstallmentPkey'),
                        'isInstallment': s['isInstallment'], 'installmentType': s['installmentType'],
                        'totalInterest': s.get('totalInterest'), 'deductType': s['deductType'],
                        'remainderType': s['remainderType'], 'roundType': s['roundType'],
                        'isInterestNotOccupy': s['isInterestNotOccupy'],
                        'installmentFractionDigits': s['installmentFractionDigits'],
                        'interestFractionDigits': s['interestFractionDigits'],
                        'quotaRecoveredAmount': s.get('quotaRecoveredAmount'),
                        'incluedInDebtType': s['incluedInDebtType'],
                        'interestIncluedInDebtType': s['interestIncluedInDebtType'],
                        'installmentPrices': s.get('installmentPrices'),
                        'interestPrices': s.get('interestPrices'),
                        'remark': s.get('remark'), 'isClaim': s['isClaim'],
                        'isNoCount': s['isNoCount'], 'isNoBudge': s['isNoBudge'],
                        'isArchived': s['isArchived'], 'isPaused': s['isPaused'],
                        'tagKeys': s.get('tagKeys'), 'templateId': s.get('templateId'),
                        'status': s['status'], 'syncStatus': s['syncStatus'], 'modifyTp': s['modifyTp'],
                    })
                else:
                    row = next(p for p in self.regular_plans if p['id'] == pk)
                    for k, v in s.items():
                        row[k] = v
            elif cls == 'ICRecordModel':
                if op['op'] == 'create':
                    assert not any(r['id'] == pk for r in self.records), f'duplicate record {pk}'
                    rec = _rec(
                        pk, rtype=s['type'], amount=s['price'],
                        account_id=s.get('accountID'), from_id=s.get('fromAccountID'), to_id=s.get('toAccountID'),
                        ts=s['timestamp'], status=s['status'], book_id=s.get('mutipleBookPkey'),
                        cat_id=s.get('typePkey'),
                        ctx={
                            'transferType': s['transferType'],
                            'totalInstallmentCount': s['totalInstallmentCount'],
                            'currentInstallmentIndex': s['currentInstallmentIndex'],
                            'installmentPKey': s.get('installmentPKey'),
                            'originalInstallmentPKey': s.get('originalInstallmentPKey'),
                            'isOriginInstallment': s['isOriginInstallment'],
                            'isNotCountAsset': s['isNotCountAsset'],
                            'rates': s.get('rates'),
                        },
                    )
                    rec['syncStatus'] = s['syncStatus']
                    rec['modifyTp'] = s['modifyTp']
                    self.records.append(rec)
                else:
                    row = next(r for r in self.records if r['id'] == pk)
                    for k, v in s.items():
                        row[k] = v
            elif cls == 'ICAssetModel':
                row = next(a for a in self.accounts if a['id'] == pk)
                if 'price' in s:
                    row['rawPrice'] = s['price']
                for k in ('installmentPrice', 'modifyTp', 'syncStatus', 'status'):
                    if k in s:
                        row[k] = s[k]
        self.sha = 'b' * 64
        return {'ok': True, 'format': 23, 'schemaVersion': 25101000101}


class InstallmentV11UnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.realm_file = self.root / 'default.realm'
        self.realm_file.write_bytes(b'fake-realm')
        self.state_dir = self.root / 'state'
        self.writer_bin = self.root / 'icost-realm-writer'
        self.writer_bin.write_text('#!/bin/sh\nexit 0\n')
        self.writer_bin.chmod(0o755)
        self.store = FakeV11Store()

        def fake_run_writer(args):
            tx_path = Path(args[args.index('--tx-file') + 1])
            return self.store.apply_tx(tx_path.read_text(encoding='utf-8'))

        for p in (
            patch('icost_realm.realm_source', return_value=self.realm_file),
            patch('icost_realm.writer_path', return_value=self.writer_bin),
            patch('icost_realm.app_running', return_value=False),
            patch('icost_realm.sha256_file', side_effect=lambda _: self.store.sha),
            patch('icost_realm.backup_realm_data', return_value=(str(self.root / 'bak'), str(self.root / 'bak.json'))),
            patch('icost_realm.run_writer', side_effect=fake_run_writer),
        ):
            p.start()
            self.addCleanup(p.stop)

    def run_cli(self, argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = icost.main([*argv, '--json'], reader=self.store.reader, directory=self.state_dir)
        return code, json.loads(buf.getvalue())

    def confirm(self, argv):
        c1, dry = self.run_cli(argv)
        self.assertEqual(c1, 0, dry)
        self.assertEqual(dry['status'], 'dry-run')
        c2, res = self.run_cli([*argv, '--confirm', '--plan-hash', dry['data']['planHash']])
        self.assertEqual(c2, 0, res)
        self.assertEqual(res['status'], 'confirmed', res)
        self.assertTrue(res['data']['readbackVerified'], res)
        return res

    def test_schedule_math_and_rounding_modes(self):
        p, i = icost_installment.compute_installment_schedules(Decimal('100'), Decimal('0'), 3, round_type=0, remainder_type=0)
        self.assertEqual([str(x) for x in p], ['33.34', '33.33', '33.33'])
        self.assertEqual(i, [])

        p, i = icost_installment.compute_installment_schedules(Decimal('100'), Decimal('3'), 3, round_type=1, remainder_type=1, deduct_type=1)
        self.assertEqual([str(x) for x in p], ['33.33', '33.33', '33.34'])
        self.assertEqual([str(x) for x in i], ['3', '0', '0'])

        p, i = icost_installment.compute_installment_schedules(Decimal('100'), Decimal('1'), 3, round_type=2, remainder_type=0, deduct_type=2)
        self.assertEqual([str(x) for x in p], ['33.32', '33.34', '33.34'])
        self.assertEqual([str(x) for x in i], ['0', '0', '1'])

        # roundType=0 must be NSNumberFormatterRoundHalfUp (6), NOT HalfEven (4): 1.05 / 2 = 0.525 -> 0.53
        p, i = icost_installment.compute_installment_schedules(Decimal('1.05'), Decimal('0.03'), 2, round_type=0, remainder_type=1)
        self.assertEqual([str(x) for x in p], ['0.53', '0.52'])
        self.assertEqual([str(x) for x in i], ['0.02', '0.01'])

    def test_create_per_period_at_creation_pre_anchor_and_delete(self):
        # 1. Create per-period debt mode: rawPrice stays 0, installmentPrice becomes 30.9
        r1 = self.confirm([
            'installment', 'create', '--name', '测试分期1', '--amount', '30.00', '--periods', '3',
            '--total-interest', '0.90', '--account', '测试信用卡A', '--book', BOOK_TEST, '--category', '餐饮',
            '--start-date', '2026-12-20', '--debt-mode', 'per-period', '--tag', '分期标签', '--note', '首单',
        ])
        p1 = r1['data']['target']['id']
        a1 = self.store.accounts[0]
        self.assertEqual(a1['rawPrice'], '0')
        self.assertEqual(a1['installmentPrice'], '30.9')
        self.assertTrue(r1['data']['after']['creationIsNotCountAsset'])

        # Simulate App generating period 1 (_principal_1 status=0, _interest_1 status=0)
        self.store.records.append(_rec(
            f'{p1}_principal_1', rtype=0, amount='10', account_id=ACCT_CREDIT,
            ts=dt.datetime(2026, 12, 20, 9, 1, tzinfo=TIMEZONE).timestamp() * 1000, status=0,
            ctx={'totalInstallmentCount': 3, 'currentInstallmentIndex': 1, 'installmentPKey': p1,
                 'originalInstallmentPKey': p1, 'isNotCountAsset': False},
        ))
        self.store.records.append(_rec(
            f'{p1}_interest_1', rtype=3, amount='0.3', account_id=ACCT_CREDIT,
            ts=dt.datetime(2026, 12, 20, 9, 2, tzinfo=TIMEZONE).timestamp() * 1000, status=0,
            ctx={'transferType': 4, 'totalInstallmentCount': 3, 'currentInstallmentIndex': 1,
                 'installmentPKey': p1, 'originalInstallmentPKey': p1, 'isNotCountAsset': False},
        ))
        self.store.regular_plans[0]['handledCount'] = 1
        a1['rawPrice'] = '-10.3'
        a1['installmentPrice'] = '20.6'

        c, rec = self.run_cli(['reconcile'])
        self.assertEqual((c, rec['data']['summary']['accountsMismatched']), (0, 0))

        # 2. Edit plan -> soft-deletes old plan + _principal_1 + _interest_1 + old creation record,
        # creates replacement plan with originalInstallmentPKey=p1 and at-creation debt mode + interest at creation!
        r_ed = self.confirm([
            'installment', 'edit', p1, '--amount', '60', '--periods', '3', '--per-interest', '0.5',
            '--debt-mode', 'at-creation', '--interest-debt-mode', 'at-creation', '--claim',
        ])
        p2 = r_ed['data']['target']['id']
        self.assertNotEqual(p2, p1)
        self.assertEqual(r_ed['data']['after']['originalInstallmentPKey'], p1)
        self.assertEqual(a1['rawPrice'], '-61.5')
        self.assertEqual(a1['installmentPrice'], '61.5')
        c, rec = self.run_cli(['reconcile'])
        self.assertEqual((c, rec['data']['summary']['accountsMismatched']), (0, 0))

        # 3. Archive & unarchive
        self.confirm(['installment', 'archive', p2])
        self.assertTrue(next(p for p in self.store.regular_plans if p['id'] == p2)['isArchived'])
        self.confirm(['installment', 'unarchive', p2])
        self.assertFalse(next(p for p in self.store.regular_plans if p['id'] == p2)['isArchived'])

        # 4. Pre-anchor creation on ACCT_CREDIT_2 (anchor is 2026-12-01, rawPrice=100): must NOT change rawPrice!
        r_pre = self.confirm([
            'installment', 'create', '--name', '锚前分期', '--amount', '40', '--periods', '2',
            '--total-interest', '2', '--account', ACCT_CREDIT_2, '--book', BOOK_TEST, '--category', '餐饮',
            '--start-date', '2026-11-15', '--debt-mode', 'at-creation', '--interest-debt-mode', 'per-period',
        ])
        self.assertEqual(self.store.accounts[1]['rawPrice'], '100')
        self.assertEqual(self.store.accounts[1]['installmentPrice'], '42')
        c, rec = self.run_cli(['reconcile'])
        self.assertEqual((c, rec['data']['summary']['accountsMismatched']), (0, 0))

        # 5. Delete --keep-records on pre-anchor plan -> rawPrice stays 100, installmentPrice -> 0, plan status=2
        self.confirm(['installment', 'delete', r_pre['data']['target']['id'], '--keep-records'])
        self.assertEqual(self.store.accounts[1]['rawPrice'], '100')
        self.assertEqual(self.store.accounts[1]['installmentPrice'], '0')

        # 6. Delete --delete-records on p2 -> rawPrice restored to 0, installmentPrice -> 0
        self.confirm(['installment', 'delete', p2, '--delete-records'])
        self.assertEqual(a1['rawPrice'], '0')
        self.assertEqual(a1['installmentPrice'], '0')
        c, rec = self.run_cli(['reconcile'])
        self.assertEqual((c, rec['data']['summary']['accountsMismatched']), (0, 0))

        # 7. Recreate with identical params as r1 avoids DUPLICATE_PKEY on plan & creation record
        r_again = self.confirm([
            'installment', 'create', '--name', '测试分期1', '--amount', '30.00', '--periods', '3',
            '--total-interest', '0.90', '--account', '测试信用卡A', '--book', BOOK_TEST, '--category', '餐饮',
            '--start-date', '2026-12-20', '--debt-mode', 'per-period', '--tag', '分期标签', '--note', '首单',
        ])
        self.assertNotEqual(r_again['data']['target']['id'], p1)
        self.assertNotEqual(r_again['data']['after']['creationRecordId'], r1['data']['after']['creationRecordId'])

        # 8. Omitting --start-date keeps planHash & pKey deterministic even as now_ms() advances
        ticks = iter([1798269000100.0, 1798269005999.0])
        with patch('icost_installment.now_ms', side_effect=lambda: next(ticks)):
            r_now = self.confirm([
                'installment', 'create', '--name', '今日默认日期分期', '--amount', '20', '--periods', '2',
                '--account', '测试信用卡A', '--book', BOOK_TEST, '--category', '餐饮',
            ])
        self.confirm(['installment', 'delete', r_now['data']['target']['id'], '--delete-records'])

    def test_negative_guardrails_and_doctor(self):
        # Non-credit accounts rejected
        for bad_acct in ('测试现金', '测试借入'):
            c, err = self.run_cli([
                'installment', 'create', '--name', '坏账户', '--amount', '30', '--periods', '3',
                '--account', bad_acct, '--book', BOOK_TEST, '--category', '餐饮',
            ])
            self.assertEqual((c, err['code']), (1, 'ACCOUNT_NOT_CREDIT'))

        # Invalid periods / amounts / negative interest / conflicting flags
        for args, code in [
            (['--periods', '0'], 'INVALID_ARGUMENTS'),
            (['--periods', '481'], 'INVALID_ARGUMENTS'),
            (['--amount', '0'], 'INVALID_AMOUNT'),
            (['--amount', '-10'], 'INVALID_AMOUNT'),
            (['--total-interest', '-1'], 'INVALID_AMOUNT'),
            (['--total-interest', '1', '--per-interest', '0.5'], 'INVALID_ARGUMENTS'),
            (['--paid-periods', '3'], 'INVALID_ARGUMENTS'),
            (['--interest-debt-mode', 'at-creation'], 'INVALID_ARGUMENTS'),
        ]:
            base = ['installment', 'create', '--name', '测试', '--amount', '30', '--periods', '3',
                    '--account', ACCT_CREDIT, '--book', BOOK_TEST, '--category', '餐饮']
            # Replace overridden flags cleanly
            merged = list(base)
            i = 0
            while i < len(args):
                k = args[i]
                if k in merged and i + 1 < len(args) and not args[i + 1].startswith('--'):
                    idx = merged.index(k)
                    merged[idx + 1] = args[i + 1]
                    i += 2
                else:
                    merged.append(k)
                    i += 1
            c, err = self.run_cli(merged)
            self.assertEqual((c, err['code']), (1, code), (args, err))

        # Linked settled reimbursement / originRecordId guards
        self.store.regular_plans.append({
            'id': '99999999-1111-4111-8111-111111111111', 'name': '已报销分期',
            'isInstallment': True, 'installmentType': 0, 'price': '30', 'totalInterest': '0',
            'currency': 'CNY', 'maxCount': 3, 'handledCount': 1, 'ungeneratedCount': 1,
            'installmentPrices': '10;10;10', 'interestPrices': None,
            'installmentAccountId': ACCT_CREDIT, 'originalInstallmentPKey': '99999999-1111-4111-8111-111111111111',
            'originRecordId': None, 'status': 0, 'syncStatus': 1, 'modifyTp': 1.0,
        })
        self.store.records.append(_rec(
            '99999999-1111-4111-8111-111111111111_principal_1', rtype=4, amount='10', account_id=ACCT_CREDIT,
            ctx={'claimStatusType': 1, 'claimId': 'CLM-1', 'installmentPKey': '99999999-1111-4111-8111-111111111111'},
        ))
        c, err = self.run_cli(['installment', 'delete', '99999999-1111-4111-8111-111111111111', '--delete-records'])
        self.assertEqual((c, err['code']), (1, 'INSTALLMENT_LINKED_SETTLEMENT'))
        c, err = self.run_cli(['installment', 'edit', '99999999-1111-4111-8111-111111111111', '--name', '新名'])
        self.assertEqual((c, err['code']), (1, 'INSTALLMENT_LINKED_SETTLEMENT'))

        # doctor exposes v11Capabilities; list/show omit misleading readOnly=True (O2)
        c, doc = self.run_cli(['doctor'])
        self.assertEqual(c, 0)
        self.assertIn('v11Capabilities', doc['data']['writePolicy']['directRealmWrites'])
        c, il = self.run_cli(['installment', 'list'])
        self.assertEqual(c, 0)
        self.assertNotIn('INSTALLMENT_WRITE_UNSUPPORTED', il['data']['writePolicy'])
        self.assertNotIn('readOnly', il['data'])

    def test_legacy_global_builtin_category_edit_and_reconcile_summary(self):
        # Legacy plan using built-in global category (status=1, bookId='') and bookId=None
        legacy_id = '0E5A0000-0000-4000-8000-000000000302'
        self.store.regular_plans.append({
            'id': legacy_id, 'name': 'SampleLaptop',
            'isInstallment': True, 'installmentType': 0, 'price': '300', 'totalInterest': '0',
            'currency': 'CNY', 'maxCount': 3, 'handledCount': 0, 'ungeneratedCount': 0,
            'installmentPrices': '100;100;100', 'interestPrices': None,
            'deductType': 0, 'remainderType': 0, 'roundType': 0,
            'incluedInDebtType': 0, 'interestIncluedInDebtType': 0, 'isInterestNotOccupy': True,
            'installmentFractionDigits': 2, 'interestFractionDigits': 0,
            'installmentAccountId': ACCT_CREDIT, 'originalInstallmentPKey': legacy_id,
            'bookId': None, 'categoryId': '0digital', 'originRecordId': None,
            'installmentStartTp': self.store.anchor_ts + 10000, 'startTimestamp': self.store.anchor_ts + 10000,
            'workingTp': self.store.anchor_ts + 10000, 'endTimestamp': 4102444800000.0,
            'isClaim': False, 'isNoCount': False, 'isNoBudge': False,
            'isArchived': False, 'isPaused': False, 'status': 0, 'syncStatus': 1, 'modifyTp': 1.0,
        })
        self.store.accounts[0]['installmentPrice'] = '999'  # deliberate mismatch for reconcile summary O3 check

        c, ish = self.run_cli(['installment', 'show', legacy_id])
        self.assertEqual(c, 0)
        self.assertNotIn('readOnly', ish['data'])

        c, rec = self.run_cli(['reconcile'])
        self.assertEqual(c, 0)
        self.assertEqual(rec['data']['summary']['accountInstallmentPriceMismatches'], 1)
        self.assertEqual(rec['data']['summary']['activeAccountInstallmentPriceMismatches'], 1)

        # Edit without --category preserves built-in global status=1 category '0digital' (D1)
        r_ed = self.confirm(['installment', 'edit', legacy_id, '--name', 'SampleLaptop Pro'])
        new_id = r_ed['data']['target']['id']
        new_plan = next(p for p in self.store.regular_plans if p['id'] == new_id)
        self.assertEqual(new_plan['categoryId'], '0digital')

        # Edit with explicit --category 'Digital' resolves built-in global status=1
        r_ed2 = self.confirm(['installment', 'edit', new_id, '--category', 'Digital', '--amount', '330'])
        new_id2 = r_ed2['data']['target']['id']
        self.assertEqual(next(p for p in self.store.regular_plans if p['id'] == new_id2)['categoryId'], '0digital')

        # Edit with --book BOOK_TEST --category '餐饮' prefers book active status=0 over global status=1 '餐饮' (no AMBIGUOUS)
        r_ed3 = self.confirm(['installment', 'edit', new_id2, '--book', BOOK_TEST, '--category', '餐饮'])
        new_id3 = r_ed3['data']['target']['id']
        self.assertEqual(next(p for p in self.store.regular_plans if p['id'] == new_id3)['categoryId'], CAT_EXP)

        c, rec2 = self.run_cli(['reconcile'])
        self.assertEqual((c, rec2['data']['summary']['accountInstallmentPriceMismatches']), (0, 0))
        self.assertEqual(rec2['data']['summary']['activeAccountInstallmentPriceMismatches'], 0)

    def test_account_delete_with_anchors_guardrails(self):
        # Cannot combine --keep-records and --delete-anchors
        c, err = self.run_cli(['account', 'delete', ACCT_CREDIT, '--keep-records', '--delete-anchors'])
        self.assertEqual((c, err['code']), (1, 'INVALID_ARGUMENTS'))
        # ACCT_CREDIT has only type=2 anchor with balance 0 -> --delete-anchors succeeds
        res = self.confirm(['account', 'delete', ACCT_CREDIT, '--delete-anchors'])
        self.assertEqual(res['data']['after']['status'], 2)
        # Verify anchor record soft-deleted
        anc = next(r for r in self.store.records if r['id'] == 'ANC-CREDIT-1')
        self.assertEqual(anc['status'], 2)
        # Adding a non-anchor record on ACCT_CREDIT_2 (even if zeroed) refuses --delete-anchors
        self.store.accounts[1]['rawPrice'] = '0'
        self.store.records.append(_rec('EXP-ON-C2', rtype=0, amount='10', account_id=ACCT_CREDIT_2))
        c, err = self.run_cli(['account', 'delete', ACCT_CREDIT_2, '--delete-anchors'])
        self.assertEqual((c, err['code']), (1, 'ACCOUNT_IN_USE_COMPLEX'))


if __name__ == '__main__':
    unittest.main()
