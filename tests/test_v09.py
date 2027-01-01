"""Offline unit tests for v0.9: refund, discount, fee, budget, book, and batch."""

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
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import icost
import icost_reconcile
from icost_reader import IcostError
from icost_requests import TIMEZONE, canonical

BOOK_DAILY = '0E5A0000-0000-4000-8000-000000000002'
BOOK_TEST = '0E5A0000-0000-4000-8000-000000000001'
ACCT_TEST = '0E5A0000-0000-4000-8000-000000000101'
ACCT_DEST = '0E5A0000-0000-4000-8000-000000000201'
ACCT_ALT = '0E5A0000-0000-4000-8000-000000000204'
ACCT_USD = '22222222-2222-4222-8222-222222222222'
ACCT_DEBT = '0E5A0000-0000-4000-8000-000000000202'
CAT_FOOD = '11111111-1111-4111-8111-111111111111'
CAT_MEAL = '11111111-1111-4111-8111-111111111113'
CAT_TRAN = '11111111-1111-4111-8111-111111111114'
CAT_INC = '11111111-1111-4111-8111-111111111112'
CAT_TEST = '0E5A0000-0000-4000-8000-0000000000010food'
CAT_TEST_SUB = '0E5A0000-0000-4000-8000-0000000000010threemeals'
TAG_1 = 'AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA'
TAG_2 = 'BBBBBBBB-BBBB-4BBB-8BBB-BBBBBBBBBBBB'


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
        'id': rid, 'bookId': BOOK_DAILY, 'categoryId': CAT_FOOD,
        'categoryIconTitle': '餐饮', 'categoryIconName': 'food_1',
        'amount': '100', 'currency': 'CNY', 'type': 0, 'status': 1,
        'remark': '', 'claimRemark': None,
        'accountId': ACCT_TEST, 'fromAccountId': None, 'toAccountId': None,
        'noCount': False, 'noBudget': False, 'tagKeys': '', 'tagIds': [],
        'rates': fc['rates'], 'timestamp': 1796090400000.0, 'modifyTp': 1796090400000.0,
        'syncStatus': 1, 'locationName': None, 'locationShortName': None, 'locationInfo': None,
        'financialContext': fc,
    }
    base.update(overrides)
    return base


class V09Fixture:
    def __init__(self):
        self.sha = 'c' * 64
        self.books = [
            {'id': BOOK_DAILY, 'title': '日常', 'status': 0, 'archived': False, 'currency': 'CNY',
             'type': 0, 'iconName': 'icon_58', 'iconColorHex': '#FAC74E', 'customIconUrl': None,
             'iconStyle': 0, 'isDefault': False, 'modifyTp': 0.0, 'syncStatus': 1, 'timestamp': 0.0},
            {'id': BOOK_TEST, 'title': 'Agent CLI 测试', 'status': 0, 'archived': False, 'currency': 'CNY',
             'type': 0, 'iconName': 'icon_58', 'iconColorHex': '#FAC74E', 'customIconUrl': None,
             'iconStyle': 0, 'isDefault': False, 'modifyTp': 0.0, 'syncStatus': 1, 'timestamp': 0.0},
        ]
        self.categories = [
            {'id': CAT_FOOD, 'title': '餐饮', 'bookId': BOOK_DAILY, 'type': 0, 'level': 0,
             'parentId': None, 'status': 0, 'deleted': False, 'archived': False,
             'iconName': 'food_1', 'imageName': 'food_1', 'iconStyle': 0, 'iconColorHex': None,
             'customIconUrl': None, 'index': 0, 'isDefault': 0, 'timestamp': 0.0, 'modifyTp': 0.0, 'syncStatus': 1},
            {'id': CAT_MEAL, 'title': '三餐', 'bookId': BOOK_DAILY, 'type': 0, 'level': 1,
             'parentId': CAT_FOOD, 'status': 0, 'deleted': False, 'archived': False,
             'iconName': 'food_17', 'imageName': 'food_17', 'iconStyle': 0, 'iconColorHex': None,
             'customIconUrl': None, 'index': 0, 'isDefault': 0, 'timestamp': 0.0, 'modifyTp': 0.0, 'syncStatus': 1},
            {'id': CAT_TRAN, 'title': '交通', 'bookId': BOOK_DAILY, 'type': 0, 'level': 0,
             'parentId': None, 'status': 0, 'deleted': False, 'archived': False,
             'iconName': 'icon_83', 'imageName': 'icon_83', 'iconStyle': 0, 'iconColorHex': None,
             'customIconUrl': None, 'index': 1, 'isDefault': 0, 'timestamp': 0.0, 'modifyTp': 0.0, 'syncStatus': 1},
            {'id': CAT_INC, 'title': '工资', 'bookId': BOOK_DAILY, 'type': 1, 'level': 0,
             'parentId': None, 'status': 0, 'deleted': False, 'archived': False,
             'iconName': 'inc_1', 'imageName': 'inc_1', 'iconStyle': 0, 'iconColorHex': None,
             'customIconUrl': None, 'index': 0, 'isDefault': 0, 'timestamp': 0.0, 'modifyTp': 0.0, 'syncStatus': 1},
            {'id': CAT_TEST, 'title': '餐饮', 'bookId': BOOK_TEST, 'type': 0, 'level': 0,
             'parentId': None, 'status': 0, 'deleted': False, 'archived': False,
             'iconName': '餐饮', 'imageName': '餐饮', 'iconStyle': 0, 'iconColorHex': None,
             'customIconUrl': None, 'index': 0, 'isDefault': 1, 'timestamp': 0.0, 'modifyTp': 0.0, 'syncStatus': 1},
            {'id': CAT_TEST_SUB, 'title': '三餐', 'bookId': BOOK_TEST, 'type': 0, 'level': 1,
             'parentId': CAT_TEST, 'status': 0, 'deleted': False, 'archived': False,
             'iconName': 'test_food_17', 'imageName': 'test_food_17', 'iconStyle': 0, 'iconColorHex': None,
             'customIconUrl': None, 'index': 0, 'isDefault': 1, 'timestamp': 0.0, 'modifyTp': 0.0, 'syncStatus': 1},
        ]
        self.accounts = [
            {'id': ACCT_TEST, 'title': 'Agent CLI 测试账户', 'currency': 'CNY', 'status': 1,
             'archived': False, 'hidden': False, 'noUsedToRecord': False, 'isNoCount': False,
             'isHiddenCount': False, 'accountType': 0, 'depositType': 1, 'rawPrice': '0',
             'preferBookKey': None, 'classifyName': '其他银行', 'iconColorHex': '', 'groupId': None,
             'borrowStartTp': 0.0, 'borrowEndTp': 0.0, 'remark': '', 'modifyTp': 1000.0, 'syncStatus': 1, 'timestamp': 0.0},
            {'id': ACCT_DEST, 'title': '测试钱包账户', 'currency': 'CNY', 'status': 1,
             'archived': False, 'hidden': False, 'noUsedToRecord': False, 'isNoCount': False,
             'isHiddenCount': False, 'accountType': 0, 'depositType': 1, 'rawPrice': '0',
             'preferBookKey': None, 'classifyName': '其他银行', 'iconColorHex': '', 'groupId': None,
             'borrowStartTp': 0.0, 'borrowEndTp': 0.0, 'remark': '', 'modifyTp': 1000.0, 'syncStatus': 1, 'timestamp': 0.0},
            {'id': ACCT_ALT, 'title': '备用卡', 'currency': 'CNY', 'status': 1,
             'archived': False, 'hidden': False, 'noUsedToRecord': False, 'isNoCount': False,
             'isHiddenCount': False, 'accountType': 0, 'depositType': 1, 'rawPrice': '0',
             'preferBookKey': None, 'classifyName': '银行', 'iconColorHex': '', 'groupId': None,
             'borrowStartTp': 0.0, 'borrowEndTp': 0.0, 'remark': '', 'modifyTp': 1000.0, 'syncStatus': 1, 'timestamp': 0.0},
            {'id': ACCT_USD, 'title': 'USD钱包', 'currency': 'USD', 'status': 1,
             'archived': False, 'hidden': False, 'noUsedToRecord': False, 'isNoCount': False,
             'isHiddenCount': False, 'accountType': 0, 'depositType': 1, 'rawPrice': '0',
             'preferBookKey': None, 'classifyName': '美元', 'iconColorHex': '', 'groupId': None,
             'borrowStartTp': 0.0, 'borrowEndTp': 0.0, 'remark': '', 'modifyTp': 1000.0, 'syncStatus': 1, 'timestamp': 0.0},
            {'id': ACCT_DEBT, 'title': '借入账户', 'currency': 'CNY', 'status': 1,
             'archived': False, 'hidden': False, 'noUsedToRecord': False, 'isNoCount': False,
             'isHiddenCount': False, 'accountType': 2, 'depositType': 0, 'rawPrice': '0',
             'preferBookKey': None, 'classifyName': '借入', 'iconColorHex': '', 'groupId': None,
             'borrowStartTp': 0.0, 'borrowEndTp': 0.0, 'remark': '', 'modifyTp': 1000.0, 'syncStatus': 1, 'timestamp': 0.0},
        ]
        self.tags = [
            {'id': TAG_1, 'title': '差旅', 'groupId': None, 'index': 0, 'colorhex': None,
             'archived': False, 'status': 0, 'syncStatus': 1, 'modifyTp': 0.0, 'timestamp': 0.0},
            {'id': TAG_2, 'title': '报销', 'groupId': None, 'index': 1, 'colorhex': None,
             'archived': False, 'status': 0, 'syncStatus': 1, 'modifyTp': 0.0, 'timestamp': 0.0},
        ]
        self.tag_groups = []
        self.regular_plans = []
        self.savings = []
        self.budgets = []
        self.records = []
        self.currency_rates = {'base': 'CNY', 'rates': {'usd': 0.14}, 'sourceModelId': 'CUR-1', 'sourceTimestamp': 1796000000000.0}

    def _latest_anchors(self):
        out = {}
        for r in self.records:
            if r.get('status') in (0, 1) and r.get('type') == 2 and r.get('accountId'):
                aid = r['accountId']
                ts = r.get('timestamp') or 0
                prev = out.get(aid)
                if not prev or ts > prev['timestamp'] or (ts == prev['timestamp'] and r['id'] > prev['id']):
                    out[aid] = {'id': r['id'], 'timestamp': ts, 'amount': r.get('amount')}
        return out

    def reader(self, request):
        action = request['action']
        if action == 'doctor':
            return {'schemaVersion': 25101000101,
                    'data': {'realmReadable': True, 'realmVersion': '20.2.0', 'nodeVersion': 'v24.11.1', 'modelsCount': 26},
                    'meta': {'sourceSha256AtCapture': self.sha}}
        if action == 'books':
            inc = bool(request.get('includeArchived'))
            items = [copy.deepcopy(b) for b in self.books if (b.get('status') in (0, 1) if inc else (b.get('status') in (0, 1) and not b.get('archived')))]
            return {'schemaVersion': 25101000101, 'data': {'items': items}, 'meta': {'sourceSha256AtCapture': self.sha}}
        if action == 'budgets':
            return {'schemaVersion': 25101000101,
                    'data': {'items': copy.deepcopy(self.budgets), 'books': copy.deepcopy(self.books),
                             'categories': copy.deepcopy(self.categories)},
                    'meta': {'sourceSha256AtCapture': self.sha}}
        if action == 'fullAudit':
            rows = [copy.deepcopy(r) for r in self.records if r.get('status') in (0, 1)]
            return {'schemaVersion': 25101000101,
                    'data': {'books': copy.deepcopy(self.books), 'categories': copy.deepcopy(self.categories),
                             'accounts': copy.deepcopy(self.accounts), 'tags': copy.deepcopy(self.tags),
                             'tagGroups': copy.deepcopy(self.tag_groups),
                             'regularPlans': copy.deepcopy(self.regular_plans),
                             'budgets': copy.deepcopy(self.budgets),
                             'savings': copy.deepcopy(self.savings),
                             'currencyRates': copy.deepcopy(self.currency_rates),
                             'records': rows, 'total': len(rows)},
                    'meta': {'sourceSha256AtCapture': self.sha}}
        if action != 'writeContext':
            raise AssertionError('Unexpected reader action: ' + action)

        rec = next((copy.deepcopy(r) for r in self.records if r['id'] == request.get('recordId')), None) if request.get('recordId') else None
        rec_map = {rid: next((copy.deepcopy(r) for r in self.records if r['id'] == rid), None)
                   for rid in request.get('recordIds', [])}
        refund_group = []
        rk_raw = request.get('refundKey') or ((rec or {}).get('financialContext') or {}).get('refundRelatedPkey')
        if rk_raw:
            wanted = {t.strip() for t in str(rk_raw).split(',') if t.strip()}
            for r in self.records:
                rtoks = {t.strip() for t in str((r.get('financialContext') or {}).get('refundRelatedPkey') or '').split(',') if t.strip()}
                if rtoks & wanted:
                    refund_group.append(copy.deepcopy(r))
        fee_pair = []
        fk = request.get('feeKey') or (rec['id'] if rec else None)
        if fk:
            seen = set()
            center = next((r for r in self.records if r['id'] == fk), None)
            if center:
                seen.add(center['id'])
                fee_pair.append(copy.deepcopy(center))
                pfk = (center.get('financialContext') or {}).get('feeRelatedPkey')
                if pfk:
                    p = next((r for r in self.records if r['id'] == pfk), None)
                    if p and p['id'] not in seen:
                        seen.add(p['id'])
                        fee_pair.append(copy.deepcopy(p))
            for r in self.records:
                if (r.get('financialContext') or {}).get('feeRelatedPkey') == fk and r['id'] not in seen:
                    seen.add(r['id'])
                    fee_pair.append(copy.deepcopy(r))

        batch_records = []
        if request.get('batchId'):
            bid = request['batchId']
            import_re = re.compile(r'^icost-cli:import_' + re.escape(bid) + r'_r[0-9]+(?:\n|$)')
            direct_re = re.compile(r'^icost-cli:' + re.escape(bid) + r'(?:\n|$)')
            req_set = set(request.get('batchRequestIds') or [])
            for r in self.records:
                if r.get('status') not in (0, 1):
                    continue
                rm = r.get('remark') or ''
                if not rm.startswith('icost-cli:'):
                    continue
                matched = bool(import_re.match(rm) or direct_re.match(rm))
                if not matched and req_set:
                    tok = rm[10:].split('\n', 1)[0]
                    if tok in req_set:
                        matched = True
                if matched:
                    batch_records.append(copy.deepcopy(r))

        budget_item = next((copy.deepcopy(b) for b in self.budgets if b['id'] == request.get('budgetId')), None) if request.get('budgetId') else None
        book_item = next((copy.deepcopy(b) for b in self.books if b['id'] == request.get('bookId')), None) if request.get('bookId') else None
        existing_pkeys = [r['id'] for r in self.records] if request.get('includeRecordPkeys') else None
        existing_rks = None
        if request.get('includeRecordPkeys'):
            rks = set()
            for r in self.records:
                raw_rk = (r.get('financialContext') or {}).get('refundRelatedPkey') or ''
                for tok in str(raw_rk).split(','):
                    if tok.strip():
                        rks.add(tok.strip())
            existing_rks = sorted(rks)
        return {
            'schemaVersion': 25101000101,
            'data': {
                'books': copy.deepcopy(self.books),
                'categories': copy.deepcopy(self.categories),
                'accounts': copy.deepcopy(self.accounts),
                'tags': copy.deepcopy(self.tags),
                'tagGroups': copy.deepcopy(self.tag_groups),
                'savings': copy.deepcopy(self.savings),
                'budgets': copy.deepcopy(self.budgets),
                'budget': budget_item,
                'book': book_item,
                'existingRecordPkeys': existing_pkeys,
                'existingRefundKeys': existing_rks,
                'record': rec,
                'recordMap': rec_map,
                'claimGroup': [],
                'refundGroup': refund_group,
                'feePair': fee_pair,
                'batchRecords': batch_records,
                'latestAnchorsByAccount': self._latest_anchors(),
                'currencyRates': copy.deepcopy(self.currency_rates),
            },
            'meta': {'sourceSha256AtCapture': self.sha},
        }

    def apply_tx(self, ops):
        for item in ops:
            op, cls, pk = item['op'], item['class'], item['pKey']
            sets = item.get('set', {})
            if cls == 'ICRecordModel':
                if op == 'create':
                    if any(r['id'] == pk for r in self.records):
                        raise IcostError('DUPLICATE_PKEY', f'ICRecordModel pKey already exists: {pk}')
                    fc = _ctx_defaults(
                        claimStatusType=sets.get('claimStatusType', 0),
                        claimId=sets.get('claimId'),
                        isCustomClaim=sets.get('isCustomClaim', False),
                        realClaimPrice=sets.get('realClaimPrice'),
                        refundPrice=sets.get('refundPrice'),
                        refundRelatedPkey=sets.get('refundRelatedPkey'),
                        refundStatusType=sets.get('refundStatusType', 0),
                        transferType=sets.get('transferType', 0),
                        feePrice=sets.get('feePrice'),
                        feeRelatedPkey=sets.get('feeRelatedPkey'),
                        feeInAssetPkey=sets.get('feeInAssetPkey'),
                        discountPrice=sets.get('discountPrice'),
                        rates=sets.get('rates', '{"CNY":{"CNY":1}}'),
                    )
                    self.records.append(_rec(
                        pk, type=sets['type'], status=sets['status'], syncStatus=sets['syncStatus'],
                        amount=sets['price'], currency=sets['currency'], rates=sets['rates'],
                        bookId=sets.get('mutipleBookPkey'), categoryId=sets.get('typePkey'),
                        categoryIconTitle=sets.get('typeIconTitle'), categoryIconName=sets.get('typeIconName'),
                        accountId=sets.get('accountID') or None,
                        fromAccountId=sets.get('fromAccountID') or None,
                        toAccountId=sets.get('toAccountID') or None,
                        remark=sets.get('remark'), timestamp=sets['timestamp'], modifyTp=sets['modifyTp'],
                        financialContext=fc,
                    ))
                elif op == 'update':
                    rec = next(r for r in self.records if r['id'] == pk)
                    for k, v in sets.items():
                        if k == 'price':
                            rec['amount'] = v
                        elif k == 'mutipleBookPkey':
                            rec['bookId'] = v
                        elif k == 'typePkey':
                            rec['categoryId'] = v
                        elif k == 'typeIconTitle':
                            rec['categoryIconTitle'] = v
                        elif k == 'typeIconName':
                            rec['categoryIconName'] = v
                        elif k == 'accountID':
                            rec['accountId'] = v
                        elif k == 'fromAccountID':
                            rec['fromAccountId'] = v
                        elif k == 'toAccountID':
                            rec['toAccountId'] = v
                        elif k == 'isNotCountOutcome':
                            rec['noCount'] = v
                        elif k == 'isNoCountBudget':
                            rec['noBudget'] = v
                        elif k in ('discountPrice', 'refundPrice', 'refundRelatedPkey', 'refundStatusType',
                                   'feePrice', 'feeRelatedPkey', 'feeInAssetPkey', 'claimStatusType', 'transferType'):
                            rec['financialContext'][k] = v
                        else:
                            rec[k] = v
            elif cls == 'ICAssetModel':
                acct = next(a for a in self.accounts if a['id'] == pk)
                if 'price' in sets:
                    acct['rawPrice'] = sets['price']
            elif cls == 'ICBudgetModel':
                if op == 'create':
                    if any(b['id'] == pk for b in self.budgets):
                        raise IcostError('DUPLICATE_PKEY', f'ICBudgetModel pKey already exists: {pk}')
                    self.budgets.append({
                        'id': pk, 'budgetType': sets['budgetType'], 'year': sets['year'],
                        'month': sets['month'], 'yearForWeekOfYear': sets['yearForWeekOfYear'],
                        'weekOfYear': sets['weekOfYear'], 'budget': sets.get('budget'),
                        'isDefault': sets['isDefault'], 'bookId': sets.get('mutipleBookPkey'),
                        'categoryBudgets': sets.get('categoryBudgets'),
                        'noCountCategory': sets.get('noCountCategory'),
                        'status': sets['status'], 'syncStatus': sets['syncStatus'],
                        'modifyTp': sets['modifyTp'], 'timestamp': sets['timestamp'],
                    })
                elif op == 'update':
                    b = next(x for x in self.budgets if x['id'] == pk)
                    b.update(sets)
            elif cls == 'ICMutipleBookModel':
                if op == 'create':
                    self.books.append({
                        'id': pk, 'title': sets['title'], 'status': sets['status'],
                        'archived': sets['isArchived'], 'currency': sets.get('currency'),
                        'type': sets['type'], 'iconName': sets['iconName'],
                        'iconColorHex': sets.get('iconColorHex'), 'customIconUrl': sets.get('customIconUrl'),
                        'iconStyle': sets['iconStyle'], 'isDefault': sets['isDefault'],
                        'modifyTp': sets['modifyTp'], 'syncStatus': sets['syncStatus'], 'timestamp': sets['timestamp'],
                    })
                elif op == 'update':
                    bk = next(x for x in self.books if x['id'] == pk)
                    for k, v in sets.items():
                        if k == 'isArchived':
                            bk['archived'] = v
                        else:
                            bk[k] = v
            elif cls == 'ICRecordTypeModelV2' and op == 'create':
                self.categories.append({
                    'id': pk, 'title': sets['title'], 'bookId': sets['bookId'],
                    'type': sets['type'], 'level': sets['level'], 'parentId': sets.get('releatedTypePkey'),
                    'status': sets['status'], 'deleted': sets['isDeleted'], 'archived': sets['isArchived'],
                    'iconName': sets['imageName'], 'imageName': sets['imageName'],
                    'iconStyle': sets['iconStyle'], 'iconColorHex': sets.get('iconColorHex'),
                    'customIconUrl': sets.get('customIconUrl'), 'index': sets['index'],
                    'isDefault': sets['isDefault'], 'timestamp': sets['timestamp'],
                    'modifyTp': sets['modifyTp'], 'syncStatus': sets['syncStatus'],
                })

    def apply_writer_update(self, args):
        cls = args[args.index('--class') + 1]
        pk = args[args.index('--pKey') + 1]
        sets = {}
        i = 0
        while i < len(args):
            tok = args[i]
            if tok == '--set-null':
                sets[args[i + 1]] = None
                i += 2
            elif tok == '--set-string':
                sets[args[i + 1]] = args[i + 2]
                i += 3
            elif tok == '--set-int':
                sets[args[i + 1]] = int(args[i + 2])
                i += 3
            elif tok == '--set-double':
                sets[args[i + 1]] = float(args[i + 2])
                i += 3
            elif tok == '--set-bool':
                sets[args[i + 1]] = args[i + 2] == '1'
                i += 3
            else:
                i += 1
        self.apply_tx([{'op': 'update', 'class': cls, 'pKey': pk, 'set': sets}])


class V09Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='icost-v09-test-')
        self.root = Path(self.temp.name)
        self.realm = self.root / 'Data' / 'Library' / 'Application Support' / 'default.realm'
        self.realm.parent.mkdir(parents=True)
        self.realm.write_bytes(b'dummy-realm')
        self.directory = self.root / 'state'
        self.writer = self.root / 'writer'
        self.writer.write_text('#!/bin/sh\nexit 0\n')
        self.writer.chmod(0o755)
        self.fixture = V09Fixture()
        self.fixture.sha = hashlib.sha256(self.realm.read_bytes()).hexdigest()
        self.clock = 1796500000000.0
        self.env = patch.dict(os.environ, {'ICOST_REALM_PATH': str(self.realm),
                                           'ICOST_REALM_WRITER': str(self.writer)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def _next_now(self):
        self.clock += 100.0
        return self.clock

    def cli(self, args):
        def fake_tx(ops):
            self.fixture.apply_tx(ops)
            return {'ok': True, 'op': 'tx', 'format': 23, 'schemaVersion': 25101000101}

        def fake_run_writer(wargs, **_):
            if wargs[0] == 'update':
                self.fixture.apply_writer_update(wargs)
                return {'ok': True, 'op': 'update', 'format': 23, 'schemaVersion': 25101000101}
            return {'ok': True, 'op': wargs[0], 'format': 23, 'schemaVersion': 25101000101}

        with patch('icost_realm.app_running', return_value=False), \
                patch('icost_realm.now_ms', side_effect=self._next_now), \
                patch('icost_realm.backup_realm_data', return_value=(str(self.root / 'bak'), str(self.root / 'man.json'))), \
                patch('icost_realm.run_writer', side_effect=fake_run_writer), \
                patch('icost_realm._tx_file_text', side_effect=lambda ops: (fake_tx(ops), 'tx\n')[1]):
            with redirect_stdout(io.StringIO()) as out:
                code = icost.main([*args, '--json'], reader=self.fixture.reader, directory=self.directory)
        return code, json.loads(out.getvalue())

    def confirm(self, args):
        code, dry = self.cli([*args, '--dry-run'])
        self.assertEqual(code, 0, dry)
        self.assertEqual(dry['status'], 'dry-run', dry)
        code, res = self.cli([*args, '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual(code, 0, res)
        self.assertEqual(res['status'], 'confirmed', res)
        self.assertTrue(res['data']['readbackVerified'], res)
        return dry, res

    # ------------------------------------------------------------------ 1. Refund + Discount + Fee

    def test_refund_create_multi_delete_and_anchor_guard(self):
        # Anchor at ts=1796000000000, balance=1000 on ACCT_TEST and 500 on ACCT_DEST
        self.fixture.records.append(_rec('ANC-1', type=2, amount='1000', accountId=ACCT_TEST, timestamp=1796000000000.0))
        self.fixture.records.append(_rec('ANC-2', type=2, amount='500', accountId=ACCT_DEST, timestamp=1796000000000.0))
        self.fixture.accounts[1]['rawPrice'] = '500'
        # Post-anchor expense of 100 on ACCT_TEST -> rawPrice becomes 900
        self.fixture.accounts[0]['rawPrice'] = '900'
        self.fixture.records.append(_rec('EXP-1', amount='100', accountId=ACCT_TEST, timestamp=1796050000000.0))
        # Pre-anchor expense of 80 (before ANC-1)
        self.fixture.records.append(_rec('EXP-PRE', amount='80', accountId=ACCT_TEST, timestamp=1795000000000.0))

        # Partial refund 40 -> ACCT_DEST (post-anchor: 500 -> 540)
        _, r1 = self.confirm(['refund', 'create', 'EXP-1', '--amount', '40', '--to-account', ACCT_DEST,
                              '--date', '2026-12-27', '--time', '12:00', '--note', 'part-1'])
        ref1_id = r1['data']['after']['refundRecordId']
        self.assertEqual(self.fixture.accounts[1]['rawPrice'], '540')
        self.assertEqual(self.fixture.accounts[0]['rawPrice'], '900')  # origin account unchanged

        # Second partial refund 25 on same expense -> comma-separated refundRelatedPkey, rawPrice 540 -> 565
        _, r2 = self.confirm(['refund', 'create', 'EXP-1', '--amount', '25', '--to-account', ACCT_DEST,
                              '--date', '2026-12-27', '--time', '13:00'])
        ref2_id = r2['data']['after']['refundRecordId']
        self.assertEqual(self.fixture.accounts[1]['rawPrice'], '565')
        orig = next(r for r in self.fixture.records if r['id'] == 'EXP-1')
        self.assertEqual(orig['financialContext']['refundPrice'], '65')
        self.assertIn(',', orig['financialContext']['refundRelatedPkey'])

        # Exceeding remaining (35) rejected
        code, err = self.cli(['refund', 'create', 'EXP-1', '--amount', '36'])
        self.assertEqual((code, err['code']), (1, 'REFUND_EXCEEDS_REMAINING'))

        # Read-only refund list & show + reconcile 0 mismatches
        code, rlist = self.cli(['refund', 'list'])
        self.assertEqual(code, 0)
        self.assertEqual(rlist['data']['summary']['totalGroups'], 1)
        self.assertEqual(rlist['data']['summary']['totalRefundRecords'], 2)
        self.assertEqual(rlist['data']['groups'][0]['refundSum'], '65')
        code, rec = self.cli(['reconcile'])
        self.assertEqual((code, rec['data']['summary']['accountsMismatched']), (0, 0))

        # Pre-anchor refund (before ANC-2 at 2026-11-30) must NOT change ACCT_DEST rawPrice!
        pre_date = dt.datetime.fromtimestamp(1795500000000.0 / 1000, TIMEZONE).strftime('%Y-%m-%d')
        _, rpre = self.confirm(['refund', 'create', 'EXP-PRE', '--amount', '30', '--to-account', ACCT_DEST,
                                '--date', pre_date, '--time', '10:00'])
        ref_pre_id = rpre['data']['after']['refundRecordId']
        self.assertEqual(self.fixture.accounts[1]['rawPrice'], '565')  # unchanged!
        code, rec = self.cli(['reconcile'])
        self.assertEqual((code, rec['data']['summary']['accountsMismatched']), (0, 0))

        # Delete pre-anchor refund -> rawPrice still unchanged!
        self.confirm(['refund', 'delete', ref_pre_id])
        self.assertEqual(self.fixture.accounts[1]['rawPrice'], '565')

        # Delete ref2 -> origin refundPrice 65->40, single token remains, rawPrice 565->540
        self.confirm(['refund', 'delete', ref2_id])
        self.assertEqual(self.fixture.accounts[1]['rawPrice'], '540')
        self.assertEqual(orig['financialContext']['refundPrice'], '40')
        self.assertNotIn(',', orig['financialContext']['refundRelatedPkey'])

        # Delete ref1 -> origin cleared to None, rawPrice 540->500
        self.confirm(['refund', 'delete', ref1_id])
        self.assertEqual(self.fixture.accounts[1]['rawPrice'], '500')
        self.assertIsNone(orig['financialContext']['refundPrice'])
        self.assertIsNone(orig['financialContext']['refundRelatedPkey'])

        # Recreate refund with IDENTICAL parameters after soft-delete -> must derive new collision-free pKey
        _, r1_re = self.confirm(['refund', 'create', 'EXP-1', '--amount', '40', '--to-account', ACCT_DEST,
                                 '--date', '2026-12-27', '--time', '12:00', '--note', 'part-1'])
        ref1_re_id = r1_re['data']['after']['refundRecordId']
        self.assertNotEqual(ref1_re_id, ref1_id)
        self.assertNotEqual(r1_re['data']['after']['refundGroupKey'], r1['data']['after']['refundGroupKey'])
        self.assertEqual(self.fixture.accounts[1]['rawPrice'], '540')
        code, rec = self.cli(['reconcile'])
        self.assertEqual((code, rec['data']['summary']['accountsMismatched']), (0, 0))
        self.confirm(['refund', 'delete', ref1_re_id])
        self.assertEqual(self.fixture.accounts[1]['rawPrice'], '500')

        # Deleting an origin type=0 ID directly must be rejected
        code, err = self.cli(['refund', 'delete', 'EXP-1'])
        self.assertEqual((code, err['code']), (1, 'REFUND_UNSUPPORTED_RECORD'))

    def test_record_edit_discount_and_guards(self):
        self.fixture.records.append(_rec('EXP-D', amount='50', accountId=ACCT_TEST))
        self.fixture.records.append(_rec('INC-D', type=1, categoryId=CAT_INC, amount='50', accountId=ACCT_TEST))

        # Set discount 5.50 -> '5.5'; balance untouched
        _, res = self.confirm(['record', 'edit', 'EXP-D', '--discount', '5.50'])
        self.assertEqual(res['data']['after']['discountPrice'], '5.5')
        self.assertEqual(self.fixture.accounts[0]['rawPrice'], '0')

        # Can edit note on record that already has discountPrice
        _, res2 = self.confirm(['record', 'edit', 'EXP-D', '--note', 'with-disc'])
        self.assertEqual(res2['data']['after']['discountPrice'], '5.5')

        # Cannot lower amount below existing discountPrice
        code, err = self.cli(['record', 'edit', 'EXP-D', '--amount', '4'])
        self.assertEqual((code, err['code']), (1, 'INVALID_DISCOUNT'))

        # Discount > amount rejected; negative rejected; income rejected
        code, err = self.cli(['record', 'edit', 'EXP-D', '--discount', '51'])
        self.assertEqual((code, err['code']), (1, 'INVALID_DISCOUNT'))
        code, err = self.cli(['record', 'edit', 'EXP-D', '--discount', '-1'])
        self.assertEqual((code, err['code']), (1, 'INVALID_AMOUNT'))
        code, err = self.cli(['record', 'edit', 'INC-D', '--discount', '1'])
        self.assertEqual((code, err['code']), (1, 'EDIT_UNSUPPORTED_RECORD'))

        # Clear discount
        _, res3 = self.confirm(['record', 'edit', 'EXP-D', '--clear-discount'])
        self.assertIsNone(res3['data']['after']['discountPrice'])

    def test_fee_set_edit_delete_guards_and_anchor(self):
        self.fixture.records.append(_rec('ANC-T', type=2, amount='1000', accountId=ACCT_TEST, timestamp=1796000000000.0))
        self.fixture.records.append(_rec('ANC-D', type=2, amount='500', accountId=ACCT_DEST, timestamp=1796000000000.0))
        # Post-anchor transfer 100 ACCT_TEST -> ACCT_DEST
        self.fixture.accounts[0]['rawPrice'] = '900'
        self.fixture.accounts[1]['rawPrice'] = '600'
        self.fixture.records.append(_rec('XFER-1', type=3, categoryId=None, categoryIconTitle='转账',
                                         categoryIconName='转账', amount='100', accountId=None,
                                         fromAccountId=ACCT_TEST, toAccountId=ACCT_DEST, timestamp=1796050000000.0))
        # Pre-anchor transfer
        self.fixture.records.append(_rec('XFER-PRE', type=3, categoryId=None, categoryIconTitle='转账',
                                         categoryIconName='转账', amount='50', accountId=None,
                                         fromAccountId=ACCT_TEST, toAccountId=ACCT_DEST, timestamp=1795000000000.0))
        # Ordinary expense (pre-anchor so ACCT_TEST rawPrice stays 900; should be rejected by fee set)
        self.fixture.records.append(_rec('EXP-PLAIN', amount='20', accountId=ACCT_TEST, timestamp=1795000000000.0))

        code, err = self.cli(['fee', 'set', 'EXP-PLAIN', '--amount', '1'])
        self.assertEqual((code, err['code']), (1, 'FEE_UNSUPPORTED_RECORD'))

        # Set fee 2.5 on post-anchor XFER-1 -> deducts ACCT_TEST 900 -> 897.5
        _, f1 = self.confirm(['fee', 'set', 'XFER-1', '--amount', '2.5'])
        fee_id = f1['data']['after']['feeId']
        self.assertEqual(self.fixture.accounts[0]['rawPrice'], '897.5')

        # Edit fee to 3.5 on ACCT_DEST -> ACCT_TEST back 900, ACCT_DEST 600 -> 596.5
        self.confirm(['fee', 'set', 'XFER-1', '--amount', '3.5', '--account', ACCT_DEST])
        self.assertEqual(self.fixture.accounts[0]['rawPrice'], '900')
        self.assertEqual(self.fixture.accounts[1]['rawPrice'], '596.5')
        code, rec = self.cli(['reconcile'])
        self.assertEqual((code, rec['data']['summary']['accountsMismatched']), (0, 0))

        # Pre-anchor transfer fee must NOT change rawPrice!
        self.confirm(['fee', 'set', 'XFER-PRE', '--amount', '1.5', '--account', ACCT_TEST])
        self.assertEqual(self.fixture.accounts[0]['rawPrice'], '900')
        self.confirm(['fee', 'delete', 'XFER-PRE'])
        self.assertEqual(self.fixture.accounts[0]['rawPrice'], '900')

        # Fee list & delete on XFER-1 restores ACCT_DEST 596.5 -> 600
        code, flist = self.cli(['fee', 'list'])
        self.assertEqual((code, flist['data']['summary']['totalPairs']), (0, 1))
        self.confirm(['fee', 'delete', fee_id])
        self.assertEqual(self.fixture.accounts[1]['rawPrice'], '600')
        code, rec = self.cli(['reconcile'])
        self.assertEqual((code, rec['data']['summary']['accountsMismatched']), (0, 0))

        # Re-set identical fee (2.5 on ACCT_TEST) -> delete -> re-set IDENTICAL params -> must avoid soft-deleted pKey!
        _, f_re1 = self.confirm(['fee', 'set', 'XFER-1', '--amount', '2.5'])
        self.assertNotEqual(f_re1['data']['after']['feeId'], fee_id)
        self.assertEqual(self.fixture.accounts[0]['rawPrice'], '897.5')
        self.confirm(['fee', 'delete', f_re1['data']['after']['feeId']])
        self.assertEqual(self.fixture.accounts[0]['rawPrice'], '900')
        _, f_re2 = self.confirm(['fee', 'set', 'XFER-1', '--amount', '2.5'])
        self.assertNotIn(f_re2['data']['after']['feeId'], (fee_id, f_re1['data']['after']['feeId']))
        self.assertEqual(self.fixture.accounts[0]['rawPrice'], '897.5')
        code, rec = self.cli(['reconcile'])
        self.assertEqual((code, rec['data']['summary']['accountsMismatched']), (0, 0))
        self.confirm(['fee', 'delete', f_re2['data']['after']['feeId']])
        self.assertEqual(self.fixture.accounts[0]['rawPrice'], '900')

        # D3 regression: editing an existing active status=0 fee partner must verify cleanly (not READBACK_MISMATCH)
        self.fixture.records.append(_rec('XFER-S0', type=3, categoryId=None, categoryIconTitle='转账',
                                         categoryIconName='转账', amount='20', accountId=None,
                                         fromAccountId=ACCT_TEST, toAccountId=ACCT_DEST, timestamp=1795000000000.0,
                                         status=0,
                                         financialContext={'transferType': 0, 'feePrice': '0.21',
                                                           'feeRelatedPkey': 'FEE-S0', 'feeInAssetPkey': ACCT_TEST}))
        self.fixture.records.append(_rec('FEE-S0', type=3, categoryId=None, categoryIconTitle='转账手续费',
                                         categoryIconName='转账', amount='0.21', accountId=ACCT_TEST,
                                         timestamp=1795000000001.0, status=0,
                                         financialContext={'transferType': 1}))
        _, f_s0 = self.confirm(['fee', 'set', 'XFER-S0', '--amount', '0.50', '--account', ACCT_DEST])
        self.assertEqual(f_s0['data']['readback']['fee']['status'], 0)
        self.assertEqual(f_s0['data']['readback']['fee']['amount'], '0.5')
        self.assertEqual(self.fixture.accounts[0]['rawPrice'], '900')
        code, rec = self.cli(['reconcile'])
        self.assertEqual((code, rec['data']['summary']['accountsMismatched']), (0, 0))

    # ------------------------------------------------------------------ 2. Budget

    def test_budget_crud_and_guards(self):
        # Create monthly budget with total 1000 and category 餐饮=600, exclude 交通
        _, b1 = self.confirm(['budget', 'set', '--book', BOOK_DAILY, '--type', 'month',
                              '--year', '2026', '--month', '12', '--total', '1000',
                              '--category', '餐饮=600', '--exclude-category', '交通', '--default'])
        bid1 = b1['data']['after']['id']
        self.assertEqual(b1['data']['after']['totalBudget'], '1000')
        self.assertTrue(b1['data']['after']['isDefault'])

        # Child category sum > parent rejected
        code, err = self.cli(['budget', 'set', '--book', BOOK_DAILY, '--type', 'month',
                              '--year', '2026', '--month', '12', '--category', '三餐=700'])
        self.assertEqual((code, err['code']), (1, 'BUDGET_AMOUNT_CONFLICT'))

        # Top-level sum > total rejected
        code, err = self.cli(['budget', 'set', '--book', BOOK_DAILY, '--type', 'month',
                              '--year', '2026', '--month', '12', '--total', '500'])
        self.assertEqual((code, err['code']), (1, 'BUDGET_AMOUNT_CONFLICT'))

        # Create weekly budget and mark --default (clears previous default? Wait: different budgetType stays default;
        # create another monthly budget for 2027-01 with --default -> clears 2026-12 default!)
        _, b2 = self.confirm(['budget', 'set', '--book', BOOK_DAILY, '--type', 'month',
                              '--year', '2027', '--month', '1', '--total', '1200', '--default'])
        self.assertFalse(self.fixture.budgets[0]['isDefault'])
        self.assertTrue(self.fixture.budgets[1]['isDefault'])

        # List & show
        code, bl = self.cli(['budget', 'list', '--book', BOOK_DAILY])
        self.assertEqual((code, bl['data']['summary']['totalBudgets']), (0, 2))
        code, bs = self.cli(['budget', 'show', bid1])
        self.assertEqual((code, bs['data']['item']['periodKey']), (0, '2026-12'))

        # Delete
        self.confirm(['budget', 'delete', bid1])
        self.assertEqual(self.fixture.budgets[0]['status'], 2)

        # Recreate budget with IDENTICAL parameters -> must derive new collision-free pKey
        _, b1_re = self.confirm(['budget', 'set', '--book', BOOK_DAILY, '--type', 'month',
                                 '--year', '2026', '--month', '12', '--total', '1000',
                                 '--category', '餐饮=600', '--exclude-category', '交通', '--default'])
        self.assertNotEqual(b1_re['data']['after']['id'], bid1)

    # ------------------------------------------------------------------ 3. Book

    def test_book_create_rename_archive_unarchive(self):
        _, c = self.confirm(['book', 'create', '--name', '测试账本V09', '--currency', 'CNY', '--no-seed-categories'])
        new_bid = c['data']['after']['id']
        code, err = self.cli(['book', 'create', '--name', '测试账本V09'])
        self.assertEqual((code, err['code']), (1, 'BOOK_NAME_DUPLICATE'))

        self.confirm(['book', 'rename', new_bid, '--name', '重命名账本V09'])
        code, err = self.cli(['book', 'rename', new_bid, '--name', '日常'])
        self.assertEqual((code, err['code']), (1, 'BOOK_NAME_DUPLICATE'))

        self.confirm(['book', 'archive', new_bid])
        # books list hides archived by default, --all includes it
        code, bl1 = self.cli(['books', 'list'])
        self.assertFalse(any(b['id'] == new_bid for b in bl1['data']['items']))
        code, bl2 = self.cli(['books', 'list', '--all'])
        self.assertTrue(any(b['id'] == new_bid and b['archived'] for b in bl2['data']['items']))

        self.confirm(['book', 'unarchive', new_bid])
        code, bshow = self.cli(['books', 'show', new_bid])
        self.assertEqual((code, bshow['data']['item']['title']), (0, '重命名账本V09'))

        # Cannot archive the last active book
        self.confirm(['book', 'archive', new_bid])
        self.confirm(['book', 'archive', BOOK_TEST])
        code, err = self.cli(['book', 'archive', BOOK_DAILY])
        self.assertEqual((code, err['code']), (1, 'CANNOT_ARCHIVE_LAST_BOOK'))

    # ------------------------------------------------------------------ 4. Batch rollback & batch edit

    def test_batch_rollback_anchor_aware_and_batch_edit(self):
        # Anchor at ts=1796000000000, rawPrice=1000 -> plus 2 post-anchor expenses (20, 30) -> rawPrice=950
        self.fixture.records.append(_rec('ANC-B', type=2, amount='1000', accountId=ACCT_TEST, timestamp=1796000000000.0))
        self.fixture.records.append(_rec('B-PRE', amount='50', accountId=ACCT_TEST,
                                         remark='icost-cli:import_b09_r0001\npre', timestamp=1795000000000.0))
        self.fixture.records.append(_rec('B-1', amount='20', accountId=ACCT_TEST,
                                         remark='icost-cli:import_b09_r0002\npost1', timestamp=1796050000000.0))
        self.fixture.records.append(_rec('B-2', amount='30', accountId=ACCT_TEST,
                                         remark='icost-cli:import_b09_r0003\npost2', timestamp=1796060000000.0))
        self.fixture.accounts[0]['rawPrice'] = '950'

        # Confirm WITHOUT --plan-hash must fail!
        code, err = self.cli(['batch', 'edit', '--batch-id', 'b09', '--category', '交通', '--confirm'])
        self.assertEqual((code, err['code']), (1, 'PLAN_HASH_REQUIRED'))
        code, err = self.cli(['batch', 'rollback', 'b09', '--confirm'])
        self.assertEqual((code, err['code']), (1, 'PLAN_HASH_REQUIRED'))

        # Batch edit: reclassify + append note + add tag
        _, ed = self.confirm(['batch', 'edit', '--batch-id', 'b09', '--category', '交通',
                              '--append-note', 'reviewed', '--add-tag', '差旅'])
        self.assertEqual(ed['data']['after']['modifiedCount'], 3)
        for rid in ('B-PRE', 'B-1', 'B-2'):
            r = next(x for x in self.fixture.records if x['id'] == rid)
            self.assertEqual(r['categoryId'], CAT_TRAN)
            self.assertTrue(r['remark'].startswith('icost-cli:import_b09_r'))
            self.assertTrue(r['remark'].endswith('\nreviewed'))
            self.assertEqual(r['tagKeys'], TAG_1)

        # Batch edit heterogeneous rejection (mix BOOK_DAILY + BOOK_TEST with --category)
        self.fixture.records.append(_rec('OTHER-BOOK', bookId=BOOK_TEST, categoryId=CAT_TEST, accountId=None))
        code, err = self.cli(['batch', 'edit', '--ids', 'B-1,OTHER-BOOK', '--category', '餐饮'])
        self.assertEqual((code, err['code']), (1, 'BATCH_HETEROGENEOUS_RECORDS'))

        # Batch rollback: reverses B-1 (20) + B-2 (30) -> +50 (950 -> 1000), skips B-PRE!
        _, rb = self.confirm(['batch', 'rollback', 'b09'])
        self.assertEqual(rb['data']['after']['rolledBackCount'], 3)
        self.assertEqual(rb['data']['after']['preAnchorSkippedCount'], 1)
        self.assertEqual(self.fixture.accounts[0]['rawPrice'], '1000')
        code, rec = self.cli(['reconcile'])
        self.assertEqual((code, rec['data']['summary']['accountsMismatched']), (0, 0))

    def test_batch_rollback_resolves_imports_journal_custom_request_ids(self):
        # Create operations.sqlite3 with an imports row having custom request_id
        self.directory.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.directory / 'operations.sqlite3')
        conn.execute('CREATE TABLE operations (request_id TEXT PRIMARY KEY, intent TEXT NOT NULL, status TEXT NOT NULL, updated_at TEXT NOT NULL, record_id TEXT, last_error TEXT)')
        conn.execute('CREATE TABLE imports (batch_id TEXT PRIMARY KEY, plan_hash TEXT NOT NULL, manifest TEXT NOT NULL, created_at TEXT NOT NULL)')
        manifest = {'format': 'icost-csv-v1', 'fileSha256': 'a' * 64, 'rows': [{'requestId': 'custom_req_99'}]}
        conn.execute('INSERT INTO imports VALUES (?, ?, ?, ?)', ('b_custom', 'h', canonical(manifest), '2026-12-27T00:00:00Z'))
        conn.commit()
        conn.close()

        self.fixture.records.append(_rec('C-1', amount='15', accountId=ACCT_TEST, remark='icost-cli:custom_req_99\nhi'))
        self.fixture.accounts[0]['rawPrice'] = '-15'
        _, rb = self.confirm(['batch', 'rollback', 'b_custom'])
        self.assertEqual(rb['data']['after']['rolledBackCount'], 1)
        self.assertEqual(self.fixture.accounts[0]['rawPrice'], '0')

    def test_doctor_exposes_v09_capabilities(self):
        code, doc = self.cli(['doctor'])
        self.assertEqual(code, 0)
        self.assertIn('v09Capabilities', doc['data']['writePolicy']['directRealmWrites'])

    def test_default_book_budgets_batch_edit_and_book_guards(self):
        self.fixture.books.insert(0, {
            'id': 'default', 'name': 'default', 'title': '主默认账本',
            'status': 0, 'archived': False, 'isDefault': True, 'isBuiltinDefault': True,
        })
        self.fixture.categories.extend([
            {'id': '0food', 'title': '餐饮', 'bookId': '', 'type': 0, 'level': 0,
             'parentId': None, 'status': 1, 'deleted': False, 'archived': False, 'imageName': 'food_1'},
            {'id': 'def-sub', 'title': '咖啡', 'bookId': None, 'type': 0, 'level': 0,
             'parentId': None, 'status': 0, 'deleted': False, 'archived': False, 'imageName': 'coffee_1'},
        ])

        # Budget set / list / show / delete for --book default
        _, b_def = self.confirm(['budget', 'set', '--book', 'default', '--type', 'month',
                                 '--year', '2026', '--month', '12', '--total', '2000', '--category', '餐饮=800'])
        bid = b_def['data']['after']['id']
        self.assertIsNone(b_def['data']['after']['bookId'])
        self.assertEqual(b_def['data']['after']['book'], '主默认账本')
        code, bl = self.cli(['budget', 'list', '--book', '默认账本'])
        self.assertEqual((code, bl['data']['summary']['totalBudgets']), (0, 1))
        code, bs = self.cli(['budget', 'show', '--book', 'default', '--type', 'month', '--year', '2026', '--month', '12'])
        self.assertEqual((code, bs['data']['item']['id']), (0, bid))
        self.confirm(['budget', 'delete', '--book', 'default', '--type', 'month', '--year', '2026', '--month', '12'])

        # Built-in default book cannot be renamed or archived via ICMutipleBookModel
        code, err = self.cli(['book', 'rename', 'default', '--name', '新名'])
        self.assertEqual((code, err['code']), (1, 'BOOK_PROTECTED'))
        code, err = self.cli(['book', 'archive', 'default'])
        self.assertEqual((code, err['code']), (1, 'CANNOT_ARCHIVE_DEFAULT_BOOK'))

        # Batch edit across mixed bookId=None and bookId='' records in default book
        self.fixture.records.append(_rec('D-NULL', bookId=None, categoryId='0food', accountId=ACCT_TEST))
        self.fixture.records.append(_rec('D-EMPTY', bookId='', categoryId='0food', accountId=ACCT_TEST))
        _, be = self.confirm(['batch', 'edit', '--ids', 'D-NULL,D-EMPTY', '--category', '咖啡'])
        self.assertEqual(be['data']['after']['modifiedCount'], 2)
        for rid in ('D-NULL', 'D-EMPTY'):
            self.assertEqual(next(r for r in self.fixture.records if r['id'] == rid)['categoryId'], 'def-sub')

    def test_batch_edit_ids_file_and_strip_marker_large_single_tx(self):
        # Create 65 marker-bearing records (> legacy MAX_BATCH_SIZE=50) + 1 plain record without marker
        ids = []
        for i in range(65):
            rid = f'SM-{i:03d}'
            ids.append(rid)
            self.fixture.records.append(
                _rec(rid, bookId=BOOK_DAILY, categoryId=CAT_FOOD, accountId=ACCT_TEST,
                     remark=f'icost-cli:wx26_test_{i:03d}\n可读备注 {i}')
            )
        self.fixture.records.append(
            _rec('SM-PLAIN', bookId=BOOK_DAILY, categoryId=CAT_FOOD, accountId=ACCT_TEST,
                 remark='无前缀记录')
        )
        ids_file = self.root / 'ids.txt'
        ids_file.write_text('# comment line\n' + '\n'.join(ids + ['SM-PLAIN']) + '\n', encoding='utf-8')

        # Without --strip-marker, >50 records still hits BATCH_TOO_LARGE
        code, err = self.cli(['batch', 'edit', '--ids-file', str(ids_file), '--no-count'])
        self.assertEqual((code, err['code']), (1, 'BATCH_TOO_LARGE'))

        # Symlink --ids-file is rejected
        sym = self.root / 'ids_sym.txt'
        sym.symlink_to(ids_file)
        code, err = self.cli(['batch', 'edit', '--ids-file', str(sym), '--strip-marker'])
        self.assertEqual((code, err['code']), (1, 'INVALID_ARGUMENTS'))

        # With --strip-marker, all 65 marker records update atomically in one tx; plain record skipped
        code, dry = self.cli(['batch', 'edit', '--ids-file', str(ids_file), '--strip-marker'])
        self.assertEqual((code, dry['status']), (0, 'dry-run'), dry)
        self.assertEqual(dry['data']['after']['modifiedCount'], 65)
        self.assertEqual(dry['data']['after']['skippedUnchangedCount'], 1)
        self.assertEqual(dry['data']['after']['skippedUnchangedIds'], ['SM-PLAIN'])
        _, conf = self.confirm(['batch', 'edit', '--ids-file', str(ids_file), '--strip-marker'])
        self.assertEqual(conf['data']['after']['modifiedCount'], 65)
        rec_map = {r['id']: r for r in self.fixture.records}
        self.assertEqual(rec_map['SM-000']['remark'], '可读备注 0')
        self.assertEqual(rec_map['SM-064']['remark'], '可读备注 64')
        self.assertEqual(rec_map['SM-PLAIN']['remark'], '无前缀记录')

        # type=4 native reimbursement UUID remark is strictly refused
        self.fixture.records.append(
            _rec('SM-T4', type=4, bookId=BOOK_DAILY, categoryId=None, accountId=ACCT_TEST,
                 remark='98F52060-0AED-4238-B638-DC91A670D196')
        )
        t4_file = self.root / 't4.txt'
        t4_file.write_text('SM-T4\n', encoding='utf-8')
        code, err = self.cli(['batch', 'edit', '--ids-file', str(t4_file), '--strip-marker'])
        self.assertEqual((code, err['code']), (1, 'BATCH_UNSUPPORTED_RECORD'))

        # Combining --strip-marker + --append-note strips marker and appends cleanly
        self.fixture.records.append(
            _rec('SM-APP', bookId=BOOK_DAILY, categoryId=CAT_FOOD, accountId=ACCT_TEST,
                 remark='icost-cli:app_01\n原正文')
        )
        app_file = self.root / 'app.txt'
        app_file.write_text('SM-APP\n', encoding='utf-8')
        _, app_conf = self.confirm(['batch', 'edit', '--ids-file', str(app_file),
                                    '--strip-marker', '--append-note', '补充'])
        self.assertEqual(app_conf['data']['after']['modifiedCount'], 1)
        self.assertEqual(next(r for r in self.fixture.records if r['id'] == 'SM-APP')['remark'], '原正文\n补充')

    def test_batch_edit_book_migration_and_guards(self):
        # Built-in default book + its own categories (bookId None/""), matching real layout.
        self.fixture.books.insert(0, {
            'id': 'default', 'name': 'default', 'title': '主默认账本',
            'status': 0, 'archived': False, 'currency': None, 'type': 0,
            'iconName': None, 'iconColorHex': None, 'customIconUrl': None, 'iconStyle': 0,
            'isDefault': True, 'isBuiltinDefault': True, 'modifyTp': 0.0, 'syncStatus': 1, 'timestamp': 0.0,
        })
        self.fixture.books.append({
            'id': '0E5A0000-0000-4000-8000-000000000099', 'title': '归档账本', 'status': 0,
            'archived': True, 'currency': 'CNY', 'type': 0, 'iconName': 'icon_58',
            'iconColorHex': '#FAC74E', 'customIconUrl': None, 'iconStyle': 0,
            'isDefault': False, 'isBuiltinDefault': False, 'modifyTp': 0.0, 'syncStatus': 1, 'timestamp': 0.0,
        })
        self.fixture.categories.extend([
            {'id': '0food', 'title': '餐饮', 'bookId': '', 'type': 0, 'level': 0,
             'parentId': None, 'status': 1, 'deleted': False, 'archived': False,
             'iconName': 'food_1', 'imageName': 'food_1', 'iconStyle': 0, 'iconColorHex': None,
             'customIconUrl': None, 'index': 0, 'isDefault': 1, 'timestamp': 0.0, 'modifyTp': 0.0, 'syncStatus': 1},
            {'id': 'def-coffee', 'title': '咖啡', 'bookId': None, 'type': 0, 'level': 1,
             'parentId': '0food', 'status': 0, 'deleted': False, 'archived': False,
             'iconName': 'coffee_1', 'imageName': 'coffee_1', 'iconStyle': 0, 'iconColorHex': None,
             'customIconUrl': None, 'index': 1, 'isDefault': 1, 'timestamp': 0.0, 'modifyTp': 0.0, 'syncStatus': 1},
            {'id': 'def-inc', 'title': '意外收入', 'bookId': None, 'type': 1, 'level': 0,
             'parentId': None, 'status': 0, 'deleted': False, 'archived': False,
             'iconName': 'inc_1', 'imageName': 'inc_1', 'iconStyle': 0, 'iconColorHex': None,
             'customIconUrl': None, 'index': 0, 'isDefault': 1, 'timestamp': 0.0, 'modifyTp': 0.0, 'syncStatus': 1},
        ])
        self.fixture.records.extend([
            _rec('D-NULL', bookId=None, categoryId='0food', categoryIconTitle='Food',
                 categoryIconName='color_icon_28', accountId=ACCT_TEST),
            _rec('D-EMPTY', bookId='', categoryId='0food', categoryIconTitle='Food',
                 categoryIconName='color_icon_28', accountId=ACCT_TEST),
            _rec('D-NONE-CAT', bookId=None, categoryId=None, categoryIconTitle=None,
                 categoryIconName=None, accountId=ACCT_TEST),
            _rec('MOVE-1', bookId=BOOK_DAILY, categoryId=CAT_FOOD, categoryIconTitle='餐饮',
                 categoryIconName='food_1', accountId=None),
            _rec('MOVE-2', bookId=BOOK_DAILY, categoryId=CAT_MEAL, categoryIconTitle='三餐',
                 categoryIconName='food_17', accountId=ACCT_TEST),
            _rec('ALREADY', bookId=BOOK_DAILY, categoryId=CAT_MEAL, categoryIconTitle='三餐',
                 categoryIconName='food_17', accountId=ACCT_TEST),
            _rec('IN-TARGET-MISMATCH', bookId=BOOK_TEST, categoryId=CAT_MEAL, categoryIconTitle='三餐',
                 categoryIconName='food_17', accountId=None),
            _rec('MIX-INC', type=1, bookId=None, categoryId='def-inc', categoryIconTitle='意外收入',
                 categoryIconName='inc_1', accountId=ACCT_TEST),
            _rec('CLAIM-OK', bookId=None, categoryId='0food', categoryIconTitle='Food',
                 categoryIconName='color_icon_28', accountId=ACCT_TEST,
                 financialContext={'claimId': 'CLAIM-STANDALONE', 'claimStatusType': 0}),
        ])

        # 1. Move default-book records (null and "" storage) into 日常; category resolves in target book
        #    and record icon snapshot triple is refreshed; account balance untouched.
        before_price = self.fixture.accounts[0]['rawPrice']
        code, dry = self.cli(['batch', 'edit', '--ids', 'D-NULL,D-EMPTY', '--book', '日常', '--category', '三餐'])
        self.assertEqual(code, 0, dry)
        self.assertEqual(dry['status'], 'dry-run')
        self.assertEqual(dry['data']['after']['modifiedCount'], 2)
        self.assertTrue(any('Moving 2 record(s)' in w for w in dry['data']['warnings']))
        for item in dry['data']['after']['records']:
            self.assertEqual(item['bookId'], BOOK_DAILY)
            self.assertEqual(item['categoryId'], CAT_MEAL)
            self.assertEqual(item['categoryIconTitle'], '三餐')
            self.assertEqual(item['categoryIconName'], 'food_17')
        _, conf = self.confirm(['batch', 'edit', '--ids', 'D-NULL,D-EMPTY', '--book', '日常', '--category', '三餐'])
        self.assertEqual(conf['data']['after']['modifiedCount'], 2)
        rec_map = {r['id']: r for r in self.fixture.records}
        for rid in ('D-NULL', 'D-EMPTY'):
            self.assertEqual(rec_map[rid]['bookId'], BOOK_DAILY)
            self.assertEqual(rec_map[rid]['categoryId'], CAT_MEAL)
            self.assertEqual(rec_map[rid]['categoryIconTitle'], '三餐')
            self.assertEqual(rec_map[rid]['categoryIconName'], 'food_17')
            self.assertEqual(rec_map[rid]['syncStatus'], 0)
        self.assertEqual(self.fixture.accounts[0]['rawPrice'], before_price)

        # 2. Title collision: --category 三餐 resolves in target book (BOOK_TEST), not source book
        _, conf2 = self.confirm(['batch', 'edit', '--ids', 'MOVE-1', '--book', 'Agent CLI 测试',
                                 '--category', '三餐'])
        rec_map = {r['id']: r for r in self.fixture.records}
        self.assertEqual(rec_map['MOVE-1']['bookId'], BOOK_TEST)
        self.assertEqual(rec_map['MOVE-1']['categoryId'], CAT_TEST_SUB)
        self.assertEqual(rec_map['MOVE-1']['categoryIconTitle'], '三餐')
        self.assertEqual(rec_map['MOVE-1']['categoryIconName'], 'test_food_17')

        # 3. Move back to built-in default book: mutipleBookPkey stored as null
        _, conf3 = self.confirm(['batch', 'edit', '--ids', 'MOVE-2', '--book', 'default',
                                 '--category', '咖啡'])
        rec_map = {r['id']: r for r in self.fixture.records}
        self.assertIsNone(rec_map['MOVE-2']['bookId'])
        self.assertEqual(rec_map['MOVE-2']['categoryId'], 'def-coffee')
        self.assertEqual(rec_map['MOVE-2']['categoryIconTitle'], '咖啡')
        self.assertEqual(rec_map['MOVE-2']['categoryIconName'], 'coffee_1')

        # 4. Moving without --category is rejected unless the existing category already belongs to target
        code, err = self.cli(['batch', 'edit', '--ids', 'D-NONE-CAT', '--book', '日常'])
        self.assertEqual((code, err['code']), (1, 'BOOK_CATEGORY_MISMATCH'))
        # Passing --category supplies the missing category in the target book
        _, none_cat_conf = self.confirm(['batch', 'edit', '--ids', 'D-NONE-CAT', '--book', '日常',
                                         '--category', '三餐'])
        rec_map = {r['id']: r for r in self.fixture.records}
        self.assertEqual(rec_map['D-NONE-CAT']['bookId'], BOOK_DAILY)
        self.assertEqual(rec_map['D-NONE-CAT']['categoryId'], CAT_MEAL)
        self.assertEqual(rec_map['D-NONE-CAT']['categoryIconTitle'], '三餐')
        self.assertEqual(rec_map['D-NONE-CAT']['categoryIconName'], 'food_17')
        code, err = self.cli(['batch', 'edit', '--ids', 'MOVE-1', '--book', '日常'])
        self.assertEqual((code, err['code']), (1, 'BOOK_CATEGORY_MISMATCH'))
        # Record whose category already belongs to 日常 but bookId points elsewhere: --book only repairs bookId
        _, fix = self.confirm(['batch', 'edit', '--ids', 'IN-TARGET-MISMATCH', '--book', '日常'])
        rec_map = {r['id']: r for r in self.fixture.records}
        self.assertEqual(rec_map['IN-TARGET-MISMATCH']['bookId'], BOOK_DAILY)
        self.assertEqual(rec_map['IN-TARGET-MISMATCH']['categoryId'], CAT_MEAL)
        # Already in target with same category: NO_CHANGE
        code, err = self.cli(['batch', 'edit', '--ids', 'ALREADY', '--book', '日常'])
        self.assertEqual((code, err['code']), (1, 'NO_CHANGE'))

        # 5. Standalone cancelled_like claimId expense can move (claim metadata untouched)
        _, claim_conf = self.confirm(['batch', 'edit', '--ids', 'CLAIM-OK', '--book', '日常',
                                      '--category', '交通'])
        rec_map = {r['id']: r for r in self.fixture.records}
        self.assertEqual(rec_map['CLAIM-OK']['bookId'], BOOK_DAILY)
        self.assertEqual(rec_map['CLAIM-OK']['categoryId'], CAT_TRAN)
        self.assertEqual(rec_map['CLAIM-OK']['financialContext']['claimId'], 'CLAIM-STANDALONE')

        # 6. --ids-file + --book raises the single-tx cap to 5000 (65 records > legacy 50)
        big_ids = []
        for i in range(65):
            rid = f'BM-{i:03d}'
            big_ids.append(rid)
            self.fixture.records.append(
                _rec(rid, bookId=None, categoryId='0food', categoryIconTitle='Food',
                     categoryIconName='color_icon_28', accountId=ACCT_TEST))
        big_file = self.root / 'big_ids.txt'
        big_file.write_text('\n'.join(big_ids) + '\n', encoding='utf-8')
        _, big_conf = self.confirm(['batch', 'edit', '--ids-file', str(big_file),
                                    '--book', '日常', '--category', '交通'])
        self.assertEqual(big_conf['data']['after']['modifiedCount'], 65)
        rec_map = {r['id']: r for r in self.fixture.records}
        self.assertTrue(all(rec_map[rid]['bookId'] == BOOK_DAILY and rec_map[rid]['categoryId'] == CAT_TRAN
                            for rid in big_ids))
        # 5001 IDs exceeds the extended cap
        too_many = self.root / 'too_many.txt'
        too_many.write_text('\n'.join([f'X-{i}' for i in range(5001)]) + '\n', encoding='utf-8')
        code, err = self.cli(['batch', 'edit', '--ids-file', str(too_many), '--book', '日常', '--no-count'])
        self.assertEqual((code, err['code']), (1, 'BATCH_TOO_LARGE'))
        # --ids (not --ids-file) keeps the legacy 50 cap even with --book
        code, err = self.cli(['batch', 'edit', '--ids', ','.join(big_ids[:51]), '--book', '日常', '--no-count'])
        self.assertEqual((code, err['code']), (1, 'BATCH_TOO_LARGE'))

        # 7. Guardrails: non-simple types / linked context records are refused before any write
        guard_cases = [
            ('G-T2', {'type': 2}, None),
            ('G-T3', {'type': 3, 'categoryId': None, 'accountId': None}, None),
            ('G-T4', {'type': 4, 'categoryId': None}, None),
            ('G-T5', {'type': 5, 'categoryId': None}, None),
            ('G-INST', {'financialContext': {'installmentPKey': 'INST-1'}}, None),
            ('G-COMB', {'financialContext': {'combinationRelatedPkey': 'COMB-1'}}, None),
            ('G-REF', {'financialContext': {'refundRelatedPkey': 'REF-1'}}, None),
            ('G-CLAIM3', {'financialContext': {'claimStatusType': 3, 'claimId': 'C-3'}}, None),
        ]
        for rid, overrides, _ in guard_cases:
            base = {'bookId': None, 'categoryId': '0food', 'categoryIconTitle': 'Food',
                    'categoryIconName': 'color_icon_28'}
            base.update(overrides)
            self.fixture.records.append(_rec(rid, **base))
            code, err = self.cli(['batch', 'edit', '--ids', rid, '--book', '日常', '--category', '交通'])
            self.assertEqual((code, err['code']), (1, 'BATCH_UNSUPPORTED_RECORD'), (rid, err))

        # 8. Heterogeneous types with --category, bad/archived books, category missing in target
        code, err = self.cli(['batch', 'edit', '--ids', 'MIX-INC,ALREADY', '--book', '日常',
                              '--category', '三餐'])
        self.assertEqual((code, err['code']), (1, 'BATCH_HETEROGENEOUS_RECORDS'))
        code, err = self.cli(['batch', 'edit', '--ids', 'ALREADY', '--book', '不存在的账本',
                              '--category', '三餐'])
        self.assertEqual((code, err['code']), (1, 'NOT_FOUND'))
        code, err = self.cli(['batch', 'edit', '--ids', 'ALREADY', '--book', '归档账本',
                              '--category', '三餐'])
        self.assertEqual((code, err['code']), (1, 'NOT_FOUND'))
        code, err = self.cli(['batch', 'edit', '--ids', 'ALREADY', '--book', '日常',
                              '--category', '咖啡'])
        self.assertEqual((code, err['code']), (1, 'NOT_FOUND'))
        code, err = self.cli(['batch', 'edit', '--ids', 'ALREADY', '--book', '  ',
                              '--category', '三餐'])
        self.assertEqual((code, err['code']), (1, 'INVALID_BOOK'))

        # 9. Account book-scope guard (preferBookKey) and protected PoC test book stays account-free
        self.fixture.accounts[2]['preferBookKey'] = BOOK_TEST  # ACCT_ALT
        self.fixture.records.append(
            _rec('SCOPED', bookId=BOOK_TEST, categoryId=CAT_TEST_SUB, categoryIconTitle='三餐',
                 categoryIconName='test_food_17', accountId=ACCT_ALT))
        code, err = self.cli(['batch', 'edit', '--ids', 'SCOPED', '--book', '日常', '--category', '三餐'])
        self.assertEqual((code, err['code']), (1, 'ACCOUNT_BOOK_MISMATCH'))
        code, err = self.cli(['batch', 'edit', '--ids', 'ALREADY', '--book', 'Agent CLI 测试',
                              '--category', '三餐'])
        self.assertEqual((code, err['code']), (1, 'WRITE_SCOPE_DENIED'))


if __name__ == '__main__':
    unittest.main()
