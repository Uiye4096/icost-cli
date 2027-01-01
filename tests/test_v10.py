"""Offline unit tests for v1.0: combination, recurring, installment, template, images, and system."""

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
import tempfile
import unittest
from unittest.mock import patch

import icost
import icost_reconcile
import icost_regular
from icost_requests import TIMEZONE

BOOK_DAILY = '0E5A0000-0000-4000-8000-000000000002'
BOOK_TEST = '0E5A0000-0000-4000-8000-000000000001'
ACCT_1 = '0E5A0000-0000-4000-8000-000000000101'
ACCT_2 = '0E5A0000-0000-4000-8000-000000000201'
ACCT_USD = '22222222-2222-4222-8222-222222222222'
ACCT_DEBT = '0E5A0000-0000-4000-8000-000000000202'
CAT_FOOD = '0E5A0000-0000-4000-8000-0000000000010food'
CAT_INC = '0E5A0000-0000-4000-8000-0000000000010inc'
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
        'id': rid, 'bookId': BOOK_TEST, 'categoryId': CAT_FOOD,
        'categoryIconTitle': '餐饮', 'categoryIconName': 'food_1',
        'amount': '100', 'currency': 'CNY', 'type': 0, 'status': 1,
        'remark': '', 'claimRemark': None, 'imageKeys': '', 'hasImagesData': False,
        'accountId': ACCT_1, 'fromAccountId': None, 'toAccountId': None,
        'noCount': False, 'noBudget': False, 'tagKeys': '', 'tagIds': [],
        'rates': fc['rates'], 'timestamp': 1796090400000.0, 'modifyTp': 1796090400000.0,
        'syncStatus': 1, 'locationName': None, 'locationShortName': None, 'locationInfo': None,
        'financialContext': fc,
    }
    base.update(overrides)
    return base


class V10Fixture:
    def __init__(self):
        self.sha = 'd' * 64
        self.books = [
            {'id': BOOK_DAILY, 'title': '日常', 'status': 0, 'archived': False, 'currency': 'CNY',
             'type': 0, 'iconName': 'icon_58', 'iconColorHex': '#FAC74E', 'customIconUrl': None,
             'iconStyle': 0, 'isDefault': False, 'modifyTp': 0.0, 'syncStatus': 1, 'timestamp': 0.0},
            {'id': BOOK_TEST, 'title': 'Agent CLI 测试', 'status': 0, 'archived': False, 'currency': 'CNY',
             'type': 0, 'iconName': 'icon_58', 'iconColorHex': '#FAC74E', 'customIconUrl': None,
             'iconStyle': 0, 'isDefault': False, 'modifyTp': 0.0, 'syncStatus': 1, 'timestamp': 0.0},
        ]
        self.categories = [
            {'id': CAT_FOOD, 'title': '餐饮', 'bookId': BOOK_TEST, 'type': 0, 'level': 0,
             'parentId': None, 'status': 0, 'deleted': False, 'archived': False,
             'iconName': 'food_1', 'imageName': 'food_1', 'iconStyle': 0, 'iconColorHex': None,
             'customIconUrl': None, 'index': 0, 'isDefault': 0, 'timestamp': 0.0, 'modifyTp': 0.0, 'syncStatus': 1},
            {'id': CAT_INC, 'title': '工资', 'bookId': BOOK_TEST, 'type': 1, 'level': 0,
             'parentId': None, 'status': 0, 'deleted': False, 'archived': False,
             'iconName': 'inc_1', 'imageName': 'inc_1', 'iconStyle': 0, 'iconColorHex': None,
             'customIconUrl': None, 'index': 0, 'isDefault': 0, 'timestamp': 0.0, 'modifyTp': 0.0, 'syncStatus': 1},
        ]
        self.accounts = [
            {'id': ACCT_1, 'title': '测试账户A', 'currency': 'CNY', 'status': 1,
             'archived': False, 'hidden': False, 'noUsedToRecord': False, 'isNoCount': False,
             'isHiddenCount': False, 'accountType': 0, 'depositType': 1, 'rawPrice': '100',
             'preferBookKey': None, 'classifyName': '其他银行', 'iconColorHex': '', 'groupId': None,
             'borrowStartTp': 0.0, 'borrowEndTp': 0.0, 'remark': '', 'modifyTp': 1000.0, 'syncStatus': 1, 'timestamp': 0.0},
            {'id': ACCT_2, 'title': '测试账户B', 'currency': 'CNY', 'status': 1,
             'archived': False, 'hidden': False, 'noUsedToRecord': False, 'isNoCount': False,
             'isHiddenCount': False, 'accountType': 0, 'depositType': 1, 'rawPrice': '50',
             'preferBookKey': None, 'classifyName': '其他银行', 'iconColorHex': '', 'groupId': None,
             'borrowStartTp': 0.0, 'borrowEndTp': 0.0, 'remark': '', 'modifyTp': 1000.0, 'syncStatus': 1, 'timestamp': 0.0},
            {'id': ACCT_USD, 'title': '美元户', 'currency': 'USD', 'status': 1,
             'archived': False, 'hidden': False, 'noUsedToRecord': False, 'isNoCount': False,
             'isHiddenCount': False, 'accountType': 0, 'depositType': 1, 'rawPrice': '0',
             'preferBookKey': None, 'classifyName': '其他银行', 'iconColorHex': '', 'groupId': None,
             'borrowStartTp': 0.0, 'borrowEndTp': 0.0, 'remark': '', 'modifyTp': 1000.0, 'syncStatus': 1, 'timestamp': 0.0},
            {'id': ACCT_DEBT, 'title': '借入账户', 'currency': 'CNY', 'status': 1,
             'archived': False, 'hidden': False, 'noUsedToRecord': False, 'isNoCount': False,
             'isHiddenCount': False, 'accountType': 2, 'depositType': 0, 'rawPrice': '0',
             'preferBookKey': None, 'classifyName': '借入', 'iconColorHex': '', 'groupId': None,
             'borrowStartTp': 1000.0, 'borrowEndTp': 0.0, 'remark': '', 'modifyTp': 1000.0, 'syncStatus': 1, 'timestamp': 0.0},
        ]
        self.tags = [
            {'id': TAG_1, 'title': '日常标签', 'groupId': None, 'index': 0, 'colorhex': '#FF0000',
             'archived': False, 'status': 0, 'syncStatus': 1, 'modifyTp': 0.0, 'timestamp': 0.0},
        ]
        self.records = [
            _rec('A0000000-0000-4000-8000-000000000001', type=2, amount='100', accountId=ACCT_1,
                 bookId=None, categoryId=None, timestamp=1796000000000.0),
            _rec('A0000000-0000-4000-8000-000000000002', type=2, amount='50', accountId=ACCT_2,
                 bookId=None, categoryId=None, timestamp=1796000000000.0),
            _rec('0E5A0000-0000-4000-8000-000000000302_principal_1', type=0, amount='100',
                 timestamp=1735171215000.0,
                 financialContext=_ctx_defaults(installmentPKey='0E5A0000-0000-4000-8000-000000000302',
                                              currentInstallmentIndex=1, totalInstallmentCount=2,
                                              isNotCountAsset=True)),
        ]
        self.regular_plans = [
            {
                'id': '0E5A0000-0000-4000-8000-000000000302',
                'name': 'SampleLaptop', 'isInstallment': True, 'installmentType': 0,
                'price': '200', 'totalInterest': '10', 'currency': 'CNY',
                'maxCount': 2, 'handledCount': 1, 'installmentPrices': '100;100',
                'interestPrices': '5;5', 'installmentAccountId': ACCT_1,
                'bookId': BOOK_TEST, 'categoryId': CAT_FOOD, 'categoryIconTitle': '餐饮',
                'installmentStartTp': 1735171215000.0, 'startTimestamp': 1735171215000.0,
                'endTimestamp': 64092211200000.0, 'workingTp': 1735171215000.0,
                'repeatType': 2, 'interval': 1, 'status': 0, 'syncStatus': 1, 'modifyTp': 100.0,
                'isArchived': False, 'isPaused': False, 'isClaim': False, 'isNoCount': False, 'isNoBudge': True,
            }
        ]
        self.templates = []
        self.image_models = [
            {'id': 'IMG-LOCAL-001', 'imageByteLength': 12345, 'status': 0, 'syncStatus': 1,
             'modifyTp': 1000.0, 'timestamp': 1000.0},
        ]
        self.records.append(_rec(
            'B0000000-0000-4000-8000-000000000001',
            amount='25', imageKeys='http://imgcdn.icostapp.com/test.jpg,IMG-LOCAL-001',
            hasImagesData=False, timestamp=1795900000000.0,
        ))

    def meta(self):
        return {'sourceSha256AtCapture': self.sha, 'sourceChangedAfterCapture': False,
                'appVersion': '4.7.0', 'schemaVersion': 25101000101}

    def reader(self, req):
        action = req['action']
        if action == 'doctor':
            return {'schemaVersion': 25101000101, 'data': {'realmReadable': True, 'modelsCount': 25}, 'meta': self.meta()}
        if action == 'fullAudit':
            return {'schemaVersion': 25101000101, 'meta': self.meta(), 'data': {
                'books': copy.deepcopy(self.books), 'categories': copy.deepcopy(self.categories),
                'accounts': copy.deepcopy(self.accounts), 'tags': copy.deepcopy(self.tags),
                'tagGroups': [], 'regularPlans': copy.deepcopy(self.regular_plans),
                'templates': copy.deepcopy(self.templates), 'budgets': [], 'savings': [],
                'currencyRates': None, 'records': copy.deepcopy(self.records), 'total': len(self.records),
            }}
        if action == 'regularPlans':
            inst_recs = [r for r in self.records if (r.get('financialContext') or {}).get('installmentPKey')]
            return {'schemaVersion': 25101000101, 'meta': self.meta(), 'data': {
                'items': copy.deepcopy(self.regular_plans),
                'installmentRecords': copy.deepcopy(inst_recs),
                'books': copy.deepcopy(self.books), 'categories': copy.deepcopy(self.categories),
                'accounts': copy.deepcopy(self.accounts), 'tags': copy.deepcopy(self.tags),
            }}
        if action == 'templates':
            return {'schemaVersion': 25101000101, 'meta': self.meta(), 'data': {
                'items': copy.deepcopy(self.templates),
                'books': copy.deepcopy(self.books), 'categories': copy.deepcopy(self.categories),
                'accounts': copy.deepcopy(self.accounts),
            }}
        if action == 'images':
            img_recs = [r for r in self.records if r.get('imageKeys') or r.get('hasImagesData')]
            return {'schemaVersion': 25101000101, 'meta': self.meta(), 'data': {
                'imageModels': copy.deepcopy(self.image_models),
                'records': copy.deepcopy(img_recs),
                'books': copy.deepcopy(self.books), 'categories': copy.deepcopy(self.categories),
                'accounts': copy.deepcopy(self.accounts),
            }}
        if action == 'systemTables':
            return {'schemaVersion': 25101000101, 'meta': self.meta(), 'data': {
                'tableCounts': [{'name': f'class_T{i}', 'rows': i} for i in range(25)],
                'users': [{'id': 'U1', 'userName': 'TestUser', 'url': None, 'hasAvatarData': False,
                           'status': 1, 'syncStatus': 1, 'modifyTp': 1.0, 'timestamp': 1.0}],
                'vipMemberships': [],
                'defaultStyles': [{'id': 'DS1', 'title': '日常', 'iconName': 'icon_58', 'status': 0}],
                'userDefaults': [{'id': 'ICUserDefaultSyncModel_saveWeekBeginDay:', 'value': '2', 'status': 1}],
                'icloudBackups': [{'id': 'IC1', 'device': 'Mac', 'recordCount': 10, 'status': 0}],
                'importHistory': [],
            }}
        if action == 'writeContext':
            anchors = {}
            for r in self.records:
                if r.get('status') in (0, 1) and r.get('type') == 2 and r.get('accountId'):
                    anchors[r['accountId']] = {'id': r['id'], 'timestamp': r['timestamp'], 'amount': r['amount']}
            combo_group = []
            if req.get('combinationId'):
                cid = req['combinationId']
                by_id = {r['id']: r for r in self.records}
                c = by_id.get(cid)
                if c:
                    main = c
                    if (c['financialContext'].get('combinationFlag') or 0) == 0:
                        main = by_id.get(c['financialContext'].get('combinationRelatedPkey'), c)
                    combo_group.append(main)
                    for r in self.records:
                        if r['id'] != main['id'] and (r['financialContext'].get('combinationRelatedPkey') or '') == main['id']:
                            combo_group.append(r)
            reg_item = None
            if req.get('regularId'):
                reg_item = next((p for p in self.regular_plans if p['id'] == req['regularId']), None)
            tpl_item = None
            if req.get('templateId'):
                tpl_item = next((t for t in self.templates if t['id'] == req['templateId']), None)
            return {'schemaVersion': 25101000101, 'meta': self.meta(), 'data': {
                'books': copy.deepcopy(self.books), 'categories': copy.deepcopy(self.categories),
                'accounts': copy.deepcopy(self.accounts), 'tags': copy.deepcopy(self.tags),
                'tagGroups': [], 'latestAnchorsByAccount': anchors,
                'existingRecordPkeys': [r['id'] for r in self.records],
                'combinationGroup': copy.deepcopy(combo_group),
                'regularPlans': copy.deepcopy(self.regular_plans) if (req.get('includeRegularPlans') or req.get('regularId')) else [],
                'regularPlan': copy.deepcopy(reg_item),
                'templates': copy.deepcopy(self.templates) if (req.get('includeTemplates') or req.get('templateId')) else [],
                'template': copy.deepcopy(tpl_item),
                'savings': [], 'budgets': [], 'sortRows': [], 'assetGroups': [],
            }}
        raise AssertionError(f'Unexpected reader action {action}')

    def apply_tx(self, tx_text):
        ops = []
        cur = None
        for line in tx_text.splitlines():
            line = line.strip()
            if not line:
                continue
            tok = line.split()
            if tok[0] in ('create', 'update', 'delete'):
                cur = {'op': tok[0], 'cls': tok[1], 'pk': tok[2], 'expect': {}, 'set': {}}
                ops.append(cur)
            elif tok[0] in ('expect', 'set'):
                kind, field = tok[1], tok[2]
                if kind == 'null':
                    val = None
                elif kind in ('string', 'binary'):
                    import base64
                    raw = '' if tok[3] == '-' else base64.b64decode(tok[3]).decode('utf-8') if kind == 'string' else tok[3]
                    val = raw
                elif kind == 'int':
                    val = int(tok[3])
                elif kind == 'double':
                    val = float(tok[3])
                elif kind == 'bool':
                    val = tok[3] in ('1', 'true')
                else:
                    raise AssertionError(kind)
                cur[tok[0]][field] = val

        for op in ops:
            cls, pk = op['cls'], op['pk']
            if cls == 'ICRecordModel':
                if op['op'] == 'create':
                    if any(r['id'] == pk for r in self.records):
                        raise AssertionError(f'DUPLICATE_PKEY {pk}')
                    s = op['set']
                    self.records.append(_rec(
                        pk,
                        type=s['type'], amount=s['price'], currency=s['currency'],
                        bookId=s.get('mutipleBookPkey'), categoryId=s.get('typePkey'),
                        categoryIconTitle=s.get('typeIconTitle'), categoryIconName=s.get('typeIconName'),
                        accountId=s.get('accountID'), fromAccountId=s.get('fromAccountID'), toAccountId=s.get('toAccountID'),
                        remark=s.get('remark'), status=s['status'], syncStatus=s['syncStatus'],
                        timestamp=s['timestamp'], modifyTp=s['modifyTp'],
                        noCount=bool(s.get('isNotCountOutcome')), noBudget=bool(s.get('isNoCountBudget')),
                        financialContext=_ctx_defaults(
                            combinationFlag=s.get('combinationFlag', 0),
                            combinationRelatedPkey=s.get('combinationRelatedPkey'),
                            rates=s.get('rates', '{"CNY":{"CNY":1}}'),
                        ),
                    ))
                elif op['op'] == 'update':
                    rec = next(r for r in self.records if r['id'] == pk)
                    for k, v in op['set'].items():
                        rec[k] = v
            elif cls == 'ICAssetModel':
                acct = next(a for a in self.accounts if a['id'] == pk)
                if 'price' in op['expect']:
                    assert acct['rawPrice'] == op['expect']['price'], (acct['rawPrice'], op['expect']['price'])
                if 'price' in op['set']:
                    acct['rawPrice'] = op['set']['price']
            elif cls == 'PSRegularAccountingModel':
                if op['op'] == 'create':
                    if any(p['id'] == pk for p in self.regular_plans):
                        raise AssertionError(f'DUPLICATE_PKEY {pk}')
                    s = op['set']
                    self.regular_plans.append({
                        'id': pk,
                        'name': s['name'], 'price': s['price'], 'currency': s['currency'],
                        'symbol': s.get('symbol'), 'type': s['type'], 'repeatType': s['repeatType'],
                        'interval': s['interval'], 'repeatDays': s.get('repeatDays'),
                        'startTimestamp': s['startTimestamp'], 'endTimestamp': s['endTimestamp'],
                        'workingTp': s['workingTp'], 'maxCount': s['maxCount'], 'handledCount': s['handledCount'],
                        'bookId': s.get('mutipleBookPkey'), 'categoryId': s.get('typePkey'),
                        'categoryIconTitle': s.get('typeIconTitle'), 'categoryIconName': s.get('typeIconName'),
                        'accountId': s.get('accountID'), 'toAccountId': s.get('toAccountID'),
                        'remark': s.get('remark'), 'isClaim': s.get('isClaim'), 'isNoCount': s.get('isNoCount'),
                        'isNoBudge': s.get('isNoBudge'), 'isArchived': s.get('isArchived'),
                        'isPaused': s.get('isPaused'), 'isInstallment': s.get('isInstallment'),
                        'tagKeys': s.get('tagKeys'), 'templateId': s.get('templateId'),
                        'status': s['status'], 'syncStatus': s['syncStatus'], 'modifyTp': s['modifyTp'],
                    })
                elif op['op'] == 'update':
                    plan = next(p for p in self.regular_plans if p['id'] == pk)
                    for k, v in op['set'].items():
                        plan[k] = v
            elif cls == 'ICTempleteModel':
                if op['op'] == 'create':
                    if any(t['id'] == pk for t in self.templates):
                        raise AssertionError(f'DUPLICATE_PKEY {pk}')
                    s = op['set']
                    self.templates.append({
                        'id': pk, 'templateName': s['templateName'], 'type': s['type'],
                        'sourceType': s['sourceType'], 'price': s.get('price'), 'currency': s['currency'],
                        'feePrice': s.get('feePrice'), 'discountPrice': s.get('discountPrice'),
                        'bookId': s.get('mutipleBookPkey'), 'categoryId': s.get('typePkey'),
                        'categoryIconTitle': s.get('typeIconTitle'), 'categoryIconName': s.get('typeIconName'),
                        'accountId': s.get('accountID'), 'fromAccountId': s.get('fromAccountID'),
                        'toAccountId': s.get('toAccountID'), 'remark': s.get('remark'),
                        'canClaim': s.get('canClaim'), 'index': s['index'], 'isHidden': s.get('isHidden'),
                        'status': s['status'], 'syncStatus': s['syncStatus'], 'modifyTp': s['modifyTp'],
                    })
                elif op['op'] == 'update':
                    tpl = next(t for t in self.templates if t['id'] == pk)
                    for k, v in op['set'].items():
                        tpl[k] = v
        return {'ok': True, 'format': 23, 'schemaVersion': 25101000101, 'op': 'tx'}


class V10Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state_dir = self.temp.name
        self.fx = V10Fixture()

    def tearDown(self):
        self.temp.cleanup()

    def run_cli(self, args):
        def fake_run_writer(writer_args):
            if writer_args[0] == 'tx':
                idx = writer_args.index('--tx-file')
                with open(writer_args[idx + 1], encoding='utf-8') as f:
                    tx_text = f.read()
                return self.fx.apply_tx(tx_text)
            raise AssertionError(writer_args)

        with patch('icost_realm.app_running', return_value=False), \
                patch('icost_realm.sha256_file', side_effect=lambda _: self.fx.sha), \
                patch('icost_realm.backup_realm_data', return_value=('/tmp/bak', '/tmp/man.json')), \
                patch('icost_realm.run_writer', side_effect=fake_run_writer), \
                patch('icost_realm.writer_path') as wp:
            wp.return_value.is_file.return_value = True
            with patch('os.access', return_value=True), redirect_stdout(io.StringIO()) as out:
                code = icost.main([*args, '--json'], reader=self.fx.reader, directory=self.state_dir)
        return code, json.loads(out.getvalue())

    def confirm(self, args):
        c1, dry = self.run_cli([*args, '--dry-run'])
        self.assertEqual(c1, 0, dry)
        c2, res = self.run_cli([*args, '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual(c2, 0, res)
        self.assertTrue(res['data']['readbackVerified'], res)
        return res

    def test_doctor_exposes_v10_capabilities(self):
        c, res = self.run_cli(['doctor'])
        self.assertEqual(c, 0)
        v10 = res['data']['writePolicy']['directRealmWrites']['v10Capabilities']
        for key in ('combination', 'recurring', 'installment', 'template', 'images', 'system', 'realm25TablesMatrix'):
            self.assertIn(key, v10)

    def test_combination_crud_guards_and_reconcile(self):
        # Guard: < 2 splits rejected
        c, err = self.run_cli(['combination', 'create', '--book', BOOK_TEST, '--category', '餐饮',
                               '--split', f'{ACCT_1}=10'])
        self.assertEqual(c, 1)
        self.assertEqual(err['code'], 'INVALID_ARGUMENTS')
        # Guard: duplicate split account rejected
        c, err = self.run_cli(['combination', 'create', '--book', BOOK_TEST, '--category', '餐饮',
                               '--split', f'{ACCT_1}=10', '--split', f'{ACCT_1}=20'])
        self.assertEqual(c, 1)
        self.assertEqual(err['code'], 'DUPLICATE_SPLIT_ACCOUNT')
        # Guard: --amount mismatch rejected
        c, err = self.run_cli(['combination', 'create', '--book', BOOK_TEST, '--category', '餐饮',
                               '--split', f'{ACCT_1}=10', '--split', f'{ACCT_2}=20', '--amount', '35'])
        self.assertEqual(c, 1)
        self.assertEqual(err['code'], 'COMBINATION_AMOUNT_MISMATCH')
        # Guard: currency mismatch rejected
        c, err = self.run_cli(['combination', 'create', '--book', BOOK_TEST, '--category', '餐饮',
                               '--split', f'{ACCT_1}=10', '--split', f'{ACCT_USD}=20'])
        self.assertEqual(c, 1)
        self.assertEqual(err['code'], 'ACCOUNT_CURRENCY_MISMATCH')

        # Create post-anchor combination (100 - 30 = 70, 50 - 20 = 30)
        res = self.confirm(['combination', 'create', '--book', BOOK_TEST, '--category', '餐饮',
                            '--split', '测试账户A=30', '--split', '测试账户B=20',
                            '--amount', '50', '--date', '2026-12-27', '--time', '12:00',
                            '--note', '合单测试', '--tag', '日常标签'])
        main_id = res['data']['target']['id']
        self.assertEqual(self.fx.accounts[0]['rawPrice'], '70')
        self.assertEqual(self.fx.accounts[1]['rawPrice'], '30')

        # Read-only list / show & reconcile
        c, lst = self.run_cli(['combination', 'list'])
        self.assertEqual(c, 0)
        self.assertEqual(lst['data']['summary']['totalGroups'], 1)
        self.assertEqual(lst['data']['items'][0]['status'], 'matched')
        child_id = lst['data']['items'][0]['splits'][0]['id']
        c, sh = self.run_cli(['combination', 'show', child_id])
        self.assertEqual(c, 0)
        self.assertEqual(sh['data']['item']['id'], main_id)
        c, rec = self.run_cli(['reconcile'])
        self.assertEqual(c, 0)
        self.assertEqual(rec['data']['summary']['accountsMismatched'], 0)

        # Delete via child ID -> restores balances and deletes all 3 rows
        self.confirm(['combination', 'delete', child_id])
        self.assertEqual(self.fx.accounts[0]['rawPrice'], '100')
        self.assertEqual(self.fx.accounts[1]['rawPrice'], '50')
        c, rec = self.run_cli(['reconcile'])
        self.assertEqual(rec['data']['summary']['accountsMismatched'], 0)

        # Re-create with exact same parameters avoids status=2 pKey collision
        res2 = self.confirm(['combination', 'create', '--book', BOOK_TEST, '--category', '餐饮',
                             '--split', '测试账户A=30', '--split', '测试账户B=20',
                             '--amount', '50', '--date', '2026-12-27', '--time', '12:00',
                             '--note', '合单测试', '--tag', '日常标签'])
        self.assertNotEqual(res2['data']['target']['id'], main_id)

    def test_recurring_crud_and_installment_guards(self):
        # Create monthly recurring (days=1,15)
        res = self.confirm(['recurring', 'create', '--name', '房租周期', '--type', 'expense',
                            '--amount', '1500', '--repeat', 'monthly', '--days', '1,15',
                            '--book', BOOK_TEST, '--category', '餐饮', '--account', '测试账户A',
                            '--start-date', '2026-12-01', '--max-count', '12', '--note', '房租'])
        pid = res['data']['target']['id']

        # Edit amount and days
        self.confirm(['recurring', 'edit', '房租周期', '--amount', '1600', '--days', '5,20', '--no-budget'])
        # Pause / Resume / Archive / Unarchive
        self.confirm(['recurring', 'pause', pid])
        self.confirm(['recurring', 'resume', pid])
        self.confirm(['recurring', 'archive', pid])
        self.confirm(['recurring', 'unarchive', pid])

        c, sh = self.run_cli(['recurring', 'show', pid])
        self.assertEqual(c, 0)
        self.assertEqual(sh['data']['item']['amount'], '1600')
        self.assertEqual(sh['data']['item']['repeatDays'], [5, 20])
        self.assertTrue(sh['data']['item']['isNoBudget'])

        # Weekly recurring + Transfer recurring
        self.confirm(['recurring', 'create', '--name', '周报销', '--type', 'expense',
                      '--amount', '50', '--repeat', 'weekly', '--days', 'mon,fri',
                      '--book', BOOK_TEST, '--category', '餐饮', '--claim'])
        self.confirm(['recurring', 'create', '--name', '月转储', '--type', 'transfer',
                      '--amount', '200', '--repeat', 'daily', '--interval', '7',
                      '--from-account', '测试账户A', '--to-account', '测试账户B'])

        # Yearly repeat refused & invalid interval <= 0 refused
        c, err = self.run_cli(['recurring', 'create', '--name', '年费', '--type', 'expense',
                               '--amount', '99', '--repeat', 'yearly', '--book', BOOK_TEST, '--category', '餐饮'])
        self.assertEqual(c, 1)
        self.assertEqual(err['code'], 'UNSUPPORTED_REPEAT_TYPE')
        for bad_iv in ('0', '-1'):
            c, err = self.run_cli(['recurring', 'create', '--name', '坏间隔', '--type', 'expense',
                                   '--amount', '99', '--repeat', 'daily', '--interval', bad_iv,
                                   '--book', BOOK_TEST, '--category', '餐饮'])
            self.assertEqual(c, 1)
            self.assertEqual(err['code'], 'INVALID_ARGUMENTS')

        # Delete and recreate avoids collision
        self.confirm(['recurring', 'delete', pid])
        res2 = self.confirm(['recurring', 'create', '--name', '房租周期', '--type', 'expense',
                             '--amount', '1500', '--repeat', 'monthly', '--days', '1,15',
                             '--book', BOOK_TEST, '--category', '餐饮', '--account', '测试账户A',
                             '--start-date', '2026-12-01', '--max-count', '12', '--note', '房租'])
        self.assertNotEqual(res2['data']['target']['id'], pid)

        # Installment list/show + v1.1 guardrails
        c, il = self.run_cli(['installment', 'list'])
        self.assertEqual(c, 0)
        self.assertEqual(il['data']['summary']['total'], 1)
        c, ish = self.run_cli(['installment', 'show', 'SampleLaptop'])
        self.assertEqual(c, 0)
        self.assertEqual(ish['data']['item']['linkedRecordCount'], 1)
        # v1.1: edit on non-credit fixture account -> ACCOUNT_NOT_CREDIT; delete without --delete-records/--keep-records -> INVALID_ARGUMENTS
        c, err = self.run_cli(['installment', 'edit', 'SampleLaptop', '--name', '新名'])
        self.assertEqual((c, err['code']), (1, 'ACCOUNT_NOT_CREDIT'))
        c, err = self.run_cli(['installment', 'delete', 'SampleLaptop'])
        self.assertEqual((c, err['code']), (1, 'INVALID_ARGUMENTS'))
        # Cannot touch installment via recurring edit/delete
        c, err = self.run_cli(['recurring', 'delete', '0E5A0000-0000-4000-8000-000000000302'])
        self.assertEqual(c, 1)
        self.assertEqual(err['code'], 'REGULAR_PLAN_NOT_FOUND')

    def test_template_images_and_system(self):
        res = self.confirm(['template', 'create', '--name', '早饭模板', '--type', 'expense',
                            '--amount', '15', '--book', BOOK_TEST, '--category', '餐饮',
                            '--account', '测试账户A', '--note', '豆浆油条'])
        tid = res['data']['target']['id']
        self.confirm(['template', 'edit', '早饭模板', '--amount', '18', '--hidden'])
        c, tl = self.run_cli(['template', 'list'])
        self.assertEqual(c, 0)
        self.assertEqual(tl['data']['summary']['total'], 0)  # hidden excluded by default
        c, tl_all = self.run_cli(['template', 'list', '--all'])
        self.assertEqual(tl_all['data']['summary']['total'], 1)
        c, tsh = self.run_cli(['template', 'show', tid])
        self.assertEqual(tsh['data']['item']['amount'], '18')
        self.confirm(['template', 'delete', tid])
        res2 = self.confirm(['template', 'create', '--name', '早饭模板', '--type', 'expense',
                             '--amount', '15', '--book', BOOK_TEST, '--category', '餐饮',
                             '--account', '测试账户A', '--note', '豆浆油条'])
        self.assertNotEqual(res2['data']['target']['id'], tid)

        # Images read-only + write guards
        c, img_l = self.run_cli(['images', 'list'])
        self.assertEqual(c, 0)
        self.assertEqual(img_l['data']['summary']['imageModelCount'], 1)
        self.assertEqual(img_l['data']['summary']['recordWithImagesCount'], 1)
        c, img_sh = self.run_cli(['images', 'show', 'IMG-LOCAL-001'])
        self.assertEqual(c, 0)
        for act in ('add', 'delete'):
            c, err = self.run_cli(['images', act, 'IMG-LOCAL-001'])
            self.assertEqual(c, 1)
            self.assertEqual(err['code'], 'IMAGE_WRITE_UNSUPPORTED')

        # System read-only views
        c, st = self.run_cli(['system', 'tables'])
        self.assertEqual(c, 0)
        self.assertEqual(st['data']['tableTotal'], 25)
        c, ss = self.run_cli(['system', 'settings'])
        self.assertEqual(c, 0)
        self.assertEqual(len(ss['data']['userDefaults']), 1)
        c, sp = self.run_cli(['system', 'profile'])
        self.assertEqual(c, 0)
        self.assertEqual(sp['data']['users'][0]['userName'], 'TestUser')


if __name__ == '__main__':
    unittest.main()
