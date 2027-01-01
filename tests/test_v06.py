"""Offline unit tests for v0.6 tag/category/account management.

A fake writeContext reader + stateful fake native writer (update + tx) exercise
the real CLI, planners, packet hashing, optimistic locks and readback
verification without any live Realm, iCloud account, iCost process or URL
opener.  The stateful tx fake parses the exact tx-file protocol the real C++
writer consumes.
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

from contextlib import ExitStack, redirect_stdout
import base64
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
import icost_accounts
import icost_catalog
import icost_realm
import icost_requests
from icost_reader import IcostError
from test_v04 import NOW, split_flags
import re as _re
_TOKEN_RE = _re.compile(r'^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$')

DAILY_BOOK = '0E5A0000-0000-4000-8000-000000000002'
TEST_BOOK = '0E5A0000-0000-4000-8000-000000000001'
OTHER_BOOK = '0E5A0000-0000-4000-8000-000000000003'
TAG1 = '11111111-1111-4111-8111-111111111111'
TAG2 = '22222222-2222-4222-8222-222222222222'
TAG3 = '33333333-3333-4333-8333-333333333333'
TAG_ARCH = '44444444-4444-4444-8444-444444444444'
DANGLING = 'AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA'
GROUP1 = '55555555-5555-4555-8555-555555555555'
GROUP2 = '66666666-6666-4666-8666-666666666666'
CAT_FOOD = 'CAT00000-0000-4000-8000-000000000001'
CAT_CHILD = 'CAT00000-0000-4000-8000-000000000002'
CAT_SOFT = 'CAT00000-0000-4000-8000-000000000003'
CAT_INCOME = 'CAT00000-0000-4000-8000-000000000004'
CAT_DAILY = 'CAT00000-0000-4000-8000-000000000005'
CAT_ARCHIVED = 'CAT00000-0000-4000-8000-000000000006'
ACC_TEST = 'ACC00000-0000-4000-8000-000000000001'
ACC_OTHER = 'ACC00000-0000-4000-8000-000000000002'
ACC_LOAN = 'ACC00000-0000-4000-8000-000000000003'
SORT1 = 'SORT0000-0000-4000-8000-000000000001'
SORT2 = 'SORT0000-0000-4000-8000-000000000002'
REC1 = 'REC00000-0000-4000-8000-000000000001'
REC2 = 'REC00000-0000-4000-8000-000000000002'


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def make_plist(values):
    pl = {'$archiver': 'NSKeyedArchiver', '$version': 100000,
          '$objects': ['$null', {'$class': None, 'NS.objects': []}]}
    pl['$objects'][1]['$class'] = None
    for value in values:
        pl['$objects'].append(value)
    class_index = len(pl['$objects'])
    pl['$objects'].append({'$classes': ['NSArray', 'NSObject'], '$classname': 'NSArray'})
    pl['$objects'][1] = {'$class': __import__('plistlib').UID(class_index),
                         'NS.objects': [__import__('plistlib').UID(i + 2) for i in range(len(values))]}
    pl['$top'] = {'root': __import__('plistlib').UID(1)}
    return base64.b64encode(__import__('plistlib').dumps(pl, fmt=__import__('plistlib').FMT_BINARY,
                                                         sort_keys=False)).decode('ascii')


def make_sort_row(row_id, values, book):
    return {'id': row_id, 'pKey': row_id, 'modelType': 0, 'status': 0, 'modifyTp': 100.0,
            'timestamp': 100.0, 'syncStatus': 1, 'accountIDs': make_plist(values),
            'bookAccountIDsJson': json.dumps(book, ensure_ascii=False, separators=(',', ':'))}


class V06Fixture:
    def __init__(self, realm_file):
        self.realm_file = Path(realm_file)
        self.sha = sha256(realm_file)
        self.changed = False
        self.writer_calls = []
        self.writer_files = []
        self.noop_writer = False
        self.fail_writer = None
        self.writer_format = 23
        self.app_running_flag = False
        self.quit_called = 0
        self.launch_called = 0
        self.books = [
            {'id': DAILY_BOOK, 'title': '日常', 'status': 0, 'archived': False, 'currency': None},
            {'id': TEST_BOOK, 'title': 'Agent CLI 测试', 'status': 0, 'archived': False, 'currency': None},
            {'id': OTHER_BOOK, 'title': 'Investment', 'status': 0, 'archived': False, 'currency': None},
        ]
        self.tags = [
            self.tag(TAG1, '旅行', None, 2),
            self.tag(TAG2, '报销', GROUP1, 3),
            self.tag(TAG3, '学习', GROUP1, 4),
            self.tag(TAG_ARCH, '归档标签', GROUP2, 5, archived=True),
        ]
        self.tagGroups = [
            self.group(GROUP1, '生活', 1), self.group(GROUP2, '工作', 2),
        ]
        self.categories = [
            self.category('0food', 'Food', '', 0, 0, None, index=0, isDefault=1, status=1),
            self.category(CAT_FOOD, '餐饮', TEST_BOOK, 0, 0, None, index=0, isDefault=1),
            self.category(CAT_CHILD, '外卖', TEST_BOOK, 0, 1, CAT_FOOD, index=0, isDefault=1),
            self.category(CAT_SOFT, '应用软件', TEST_BOOK, 0, 0, None, index=1, isDefault=1, imageName='digital_1'),
            self.category(CAT_INCOME, '工资', TEST_BOOK, 1, 0, None, index=0, isDefault=1, imageName='salary_1'),
            self.category(CAT_ARCHIVED, '旧分类', TEST_BOOK, 0, 0, None, index=2, archived=True),
            self.category(CAT_DAILY, '日常餐饮', DAILY_BOOK, 0, 0, None, index=0),
        ]
        self.accounts = [
            self.account(ACC_TEST, '测试账户', 'CNY', '0', classifyName='其他银行', iconColorHex='',
                         groupId=GROUP1, modifyTp=100.0),
            self.account(ACC_OTHER, '另一个账户', 'CNY', '5.25', classifyName='招商银行', iconColorHex='#4164BA',
                         groupId=None, modifyTp=101.0),
            self.account(ACC_LOAN, '借入A', 'CNY', '0', classifyName='借入', iconColorHex=None,
                         groupId=None, accountType=2, depositType=0, modifyTp=102.0),
        ]
        self.assetGroups = [
            {'id': GROUP1, 'title': 'Common', 'bookId': None, 'isCommon': True, 'status': 0,
             'syncStatus': 1, 'modifyTp': 100.0, 'timestamp': 100.0},
            {'id': GROUP2, 'title': 'Other', 'bookId': None, 'isCommon': True, 'status': 0,
             'syncStatus': 1, 'modifyTp': 100.0, 'timestamp': 100.0},
        ]
        self.sortRows = [
            make_sort_row(SORT1, [ACC_TEST, ACC_OTHER, ACC_LOAN], {'default': [ACC_OTHER, ACC_LOAN], DAILY_BOOK: [ACC_TEST, ACC_OTHER, ACC_LOAN]}),
            make_sort_row(SORT2, [ACC_OTHER, ACC_TEST, ACC_LOAN], {'default': [ACC_OTHER, ACC_LOAN], DAILY_BOOK: [ACC_OTHER, ACC_TEST, ACC_LOAN]}),
        ]
        self.records = {}
        self.add_record(self.record(REC1, bookId=TEST_BOOK, categoryId=CAT_SOFT, categoryIconTitle='应用软件',
                                    categoryIconName='digital_1', accountId=None, amount='0.01', tagKeys=None))
        self.add_record(self.record(REC2, tagKeys='#' + TAG1 + '#' + DANGLING, remark='dangling'))
        self.add_record(self.record('REC-LEADING', tagKeys='#' + TAG2, remark='leading'))
        self.add_record(self.record('REC-CLAIM', type=4, tagKeys=TAG1 + '#' + TAG3))
        self.templates = []
        self.budgets = []

    @staticmethod
    def tag(pk, title, group_id, index, archived=False):
        return {'id': pk, 'title': title, 'groupId': group_id, 'index': index, 'colorhex': None,
                'archived': archived, 'status': 0, 'syncStatus': 1, 'modifyTp': 100.0, 'timestamp': 100.0}

    @staticmethod
    def group(pk, title, index, archived=False):
        return {'id': pk, 'title': title, 'index': index, 'archived': archived, 'status': 0,
                'syncStatus': 1, 'modifyTp': 100.0, 'timestamp': 0.0}

    @staticmethod
    def category(pk, title, book_id, type_, level, parent_id, **overrides):
        row = {'id': pk, 'title': title, 'bookId': book_id, 'type': type_, 'level': level,
               'parentId': parent_id, 'status': 0, 'deleted': False, 'archived': False,
               'iconName': 'digital_1', 'imageName': 'digital_1', 'iconStyle': 0,
               'iconColorHex': None, 'customIconUrl': None, 'index': 0, 'isDefault': 0,
               'timestamp': 100.0, 'modifyTp': 100.0, 'syncStatus': 1}
        row.update(overrides)
        row['iconName'] = row['imageName']
        return row

    @staticmethod
    def account(pk, title, currency, price, **overrides):
        row = {'id': pk, 'title': title, 'currency': currency, 'rawPrice': price, 'status': 1,
               'archived': False, 'hidden': False, 'noUsedToRecord': False, 'accountType': 0,
               'depositType': 1, 'preferBookKey': None, 'classifyName': '其他银行',
               'iconColorHex': '', 'groupId': None, 'modifyTp': 100.0, 'syncStatus': 1, 'timestamp': 0.0}
        row.update(overrides)
        return row

    @staticmethod
    def record(pk, **overrides):
        row = {'id': pk, 'bookId': DAILY_BOOK, 'categoryId': CAT_FOOD,
               'categoryIconTitle': '餐饮', 'categoryIconName': 'digital_1', 'amount': '12',
               'currency': 'CNY', 'rates': '{"CNY":{"CNY":1}}', 'accountId': ACC_TEST,
               'remark': 'icost-cli:req-' + pk.lower() + '\nlunch',
               'timestamp': 1796000000000.0, 'modifyTp': 1796000000000.0, 'syncStatus': 1,
               'status': 0, 'type': 0, 'noCount': False, 'noBudget': False,
               'fromAccountId': None, 'toAccountId': None, 'tagKeys': None,
               'locationName': None, 'locationShortName': None, 'locationInfo': None,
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

    def record_by_id(self, pk):
        return self.records.get(pk)

    def detail(self, row):
        out = copy.deepcopy(row)
        out['tagKeys'] = row.get('tagKeys')
        out['tagIds'] = [t for t in (row.get('tagKeys') or '').split('#') if t]
        return out

    def account_by_id(self, pk):
        return next((a for a in self.accounts if a['id'] == pk), None)

    def tag_by_id(self, pk):
        return next((t for t in self.tags if t['id'] == pk), None)

    def group_by_id(self, pk):
        return next((g for g in self.tagGroups if g['id'] == pk), None)

    def category_by_id(self, pk):
        return next((c for c in self.categories if c['id'] == pk), None)

    def sort_by_id(self, pk):
        return next((r for r in self.sortRows if r['id'] == pk), None)

    def write_context(self, request):
        data = {'books': copy.deepcopy(self.books), 'categories': copy.deepcopy(self.categories),
                'accounts': copy.deepcopy(self.accounts), 'tags': copy.deepcopy(self.tags),
                'tagGroups': copy.deepcopy(self.tagGroups), 'assetGroups': copy.deepcopy(self.assetGroups),
                'sortRows': copy.deepcopy(self.sortRows),
                'record': None, 'account': None, 'touchRecord': None, 'anchors': [],
                'currencyRates': None, 'futureRecordCount': None, 'futureAnchorCount': None,
                'tag': None, 'tagRefs': [], 'tagGroup': None, 'category': None,
                'categoryRefs': [], 'templateRefs': [], 'budgetRefs': [], 'recordMap': {}}
        if 'recordId' in request:
            row = self.record_by_id(request['recordId'])
            data['record'] = self.detail(row) if row else None
        if 'accountId' in request:
            acct = self.account_by_id(request['accountId'])
            data['account'] = copy.deepcopy(acct) if acct else None
        if 'tagId' in request:
            tag = self.tag_by_id(request['tagId'])
            data['tag'] = copy.deepcopy(tag) if tag else None
            for row in self.records.values():
                if row.get('status') in (0, 1) and request['tagId'] in [t for t in (row.get('tagKeys') or '').split('#') if t]:
                    data['tagRefs'].append(self.detail(row))
        if 'tagGroupId' in request:
            group = self.group_by_id(request['tagGroupId'])
            data['tagGroup'] = copy.deepcopy(group) if group else None
        if 'categoryId' in request:
            cat = self.category_by_id(request['categoryId'])
            data['category'] = copy.deepcopy(cat) if cat else None
            for row in self.records.values():
                if row.get('status') in (0, 1) and row.get('categoryId') == request['categoryId']:
                    data['categoryRefs'].append(self.detail(row))
            data['templateRefs'] = [copy.deepcopy(t) for t in self.templates if t.get('typePkey') == request['categoryId']]
            for budget in self.budgets:
                hit = False
                if budget.get('categoryBudgets'):
                    try:
                        hit = request['categoryId'] in json.loads(budget['categoryBudgets'])
                    except ValueError:
                        pass
                if not hit and budget.get('noCountCategory'):
                    try:
                        hit = request['categoryId'] in json.loads(budget['noCountCategory'])
                    except ValueError:
                        pass
                if hit:
                    data['budgetRefs'].append({'id': budget['id'], 'status': budget.get('status', 0)})
        for rid in request.get('recordIds', []) or []:
            row = self.record_by_id(rid)
            data['recordMap'][rid] = self.detail(row) if row else None
        return data

    def __call__(self, request):
        if request.get('action') == 'doctor':
            return {'data': {'realmReadable': True}, 'meta': {'appVersion': '4.7.0', 'schemaVersion': 25101000101}}
        meta = {'sourceSha256AtCapture': self.sha, 'sourceChangedAfterCapture': self.changed,
                'appVersion': '4.7.0', 'schemaVersion': 25101000101}
        if request.get('action') == 'context':
            book = next((b for b in self.books if b['title'] == request.get('book') or b['id'] == request.get('book')), None)
            book_id = book['id'] if book else None
            marker = request.get('marker')
            matches = [self.detail(r) for r in self.records.values()
                       if r.get('status') in (0, 1) and isinstance(r.get('remark'), str) and
                       (r['remark'] == marker or r['remark'].startswith(marker + '\n'))]
            return {'data': {'books': copy.deepcopy(self.books),
                             'categories': copy.deepcopy([c for c in self.categories if c['bookId'] == book_id]),
                             'accounts': copy.deepcopy(self.accounts), 'tags': copy.deepcopy(self.tags),
                             'records': matches[:2], 'matchCount': len(matches)}, 'meta': meta}
        if request.get('action') == 'tags':
            return {'data': self.tags_payload(), 'meta': meta}
        if request.get('action') == 'assetGroups':
            return {'data': {'items': copy.deepcopy(self.assetGroups)}, 'meta': meta}
        if request.get('action') != 'writeContext':
            raise AssertionError('Unexpected reader action: ' + str(request.get('action')))
        return {'data': self.write_context(request), 'meta': meta}

    def tags_payload(self):
        token_re = _TOKEN_RE
        tag_ids = {t['id'] for t in self.tags}
        usage, dangling = {}, {}
        tagged = multi = malformed = leading = dangling_records = dangling_occ = 0
        for row in self.records.values():
            if row.get('status') not in (0, 1):
                continue
            raw = row.get('tagKeys')
            if not isinstance(raw, str) or raw == '':
                continue
            tagged += 1
            if raw.startswith('#'):
                leading += 1
            tokens = raw.split('#')
            non_empty = [t for t in tokens if t]
            if any(not token_re.fullmatch(t) for t in tokens):
                malformed += 1
            if len(non_empty) > 1:
                multi += 1
            has_dangling = False
            seen = set()
            for token in non_empty:
                if token not in tag_ids:
                    dangling_occ += 1
                    dangling[token] = dangling.get(token, 0) + 1
                    has_dangling = True
                    continue
                if token in seen:
                    continue
                seen.add(token)
                usage[token] = usage.get(token, 0) + 1
            if has_dangling:
                dangling_records += 1
        group_by_id = {g['id']: g for g in self.tagGroups}
        groups = []
        for g in sorted(self.tagGroups, key=lambda x: x['index']):
            members = [t for t in self.tags if t.get('groupId') == g['id']]
            groups.append({**copy.deepcopy(g), 'tagCount': len(members),
                           'activeTagCount': len([t for t in members if not t.get('archived')])})
        tags = []
        for t in sorted(self.tags, key=lambda x: x['index']):
            tags.append({**copy.deepcopy(t),
                         'groupTitle': (group_by_id.get(t.get('groupId')) or {}).get('title'),
                         'usageCount': usage.get(t['id'], 0), 'usageActiveCount': usage.get(t['id'], 0),
                         'templateUsageCount': 0})
        keys = sorted(dangling)
        return {'groups': groups, 'tags': tags,
                'dangling': {'pKeyCount': len(keys), 'distinctPKeys': len(keys),
                             'recordCount': dangling_records, 'occurrences': dangling_occ,
                             'pKeys': keys, 'counts': dangling},
                'summary': {'totalTags': len(self.tags),
                            'activeTags': len([t for t in self.tags if not t.get('archived')]),
                            'archivedTags': len([t for t in self.tags if t.get('archived')]),
                            'ungroupedTags': len([t for t in self.tags if not t.get('groupId')]),
                            'activeUngroupedTags': len([t for t in self.tags if not t.get('groupId') and not t.get('archived')]),
                            'totalGroups': len(self.tagGroups),
                            'activeGroups': len([g for g in self.tagGroups if not g.get('archived')]),
                            'archivedGroups': len([g for g in self.tagGroups if g.get('archived')]),
                            'taggedRecords': tagged, 'multiTagRecords': multi,
                            'malformedTagKeysRecords': malformed, 'leadingHashRecords': leading,
                            'danglingPKeys': len(keys), 'danglingRecordCount': dangling_records,
                            'danglingOccurrences': dangling_occ, 'templateTaggedRecords': 0}}

    # ------------------------------------------------------------ fake writer
    RECORD_MAP = {'price': 'amount', 'remark': 'remark', 'timestamp': 'timestamp', 'modifyTp': 'modifyTp',
                  'syncStatus': 'syncStatus', 'status': 'status', 'mutipleBookPkey': 'bookId',
                  'typePkey': 'categoryId', 'typeIconTitle': 'categoryIconTitle',
                  'typeIconName': 'categoryIconName', 'accountID': 'accountId', 'currency': 'currency',
                  'rates': 'rates', 'tagKeys': 'tagKeys', 'isNotCountOutcome': 'noCount',
                  'isNoCountBudget': 'noBudget', 'locationName': 'locationName',
                  'locationShortName': 'locationShortName', 'locationInfo': 'locationInfo'}
    TAG_MAP = {'title': 'title', 'index': 'index', 'groupId': 'groupId', 'colorhex': 'colorhex',
               'isArchived': 'archived', 'status': 'status', 'modifyTp': 'modifyTp',
               'syncStatus': 'syncStatus', 'timestamp': 'timestamp'}
    GROUP_MAP = {'title': 'title', 'index': 'index', 'isArchived': 'archived', 'status': 'status',
                 'modifyTp': 'modifyTp', 'syncStatus': 'syncStatus', 'timestamp': 'timestamp'}
    CATEGORY_MAP = {'title': 'title', 'imageName': 'imageName', 'iconStyle': 'iconStyle',
                    'iconColorHex': 'iconColorHex', 'isDeleted': 'deleted', 'isArchived': 'archived',
                    'index': 'index', 'modifyTp': 'modifyTp', 'syncStatus': 'syncStatus',
                    'customIconUrl': 'customIconUrl', 'status': 'status', 'type': 'type', 'level': 'level',
                    'bookId': 'bookId', 'releatedTypePkey': 'parentId', 'isDefault': 'isDefault',
                    'timestamp': 'timestamp'}
    ASSET_MAP = {'accountName': 'title', 'price': 'rawPrice', 'currency': 'currency', 'status': 'status',
                 'isArchieve': 'archived', 'isHidden': 'hidden', 'noUsedToRecord': 'noUsedToRecord',
                 'accountType': 'accountType', 'depositType': 'depositType', 'preferBookKey': 'preferBookKey',
                 'classifyName': 'classifyName', 'iconColorHex': 'iconColorHex', 'groupId': 'groupId',
                 'modifyTp': 'modifyTp', 'syncStatus': 'syncStatus', 'timestamp': 'timestamp'}
    SORT_MAP = {'accountIDs': 'accountIDs', 'bookAccountIDsJson': 'bookAccountIDsJson',
                'modifyTp': 'modifyTp', 'timestamp': 'timestamp', 'syncStatus': 'syncStatus'}

    def _collection(self, cls):
        return {'ICRecordModel': self.records, 'ICRecordTagModel': self.tags,
                'ICRecordTagGroupModel': self.tagGroups, 'ICRecordTypeModelV2': self.categories,
                'ICAssetModel': self.accounts, 'ICAssetSortModel': self.sortRows}[cls]

    def _lookup(self, cls, pk):
        coll = self._collection(cls)
        if isinstance(coll, dict):
            return coll.get(pk)
        return next((x for x in coll if x['id'] == pk), None)

    def _delete(self, cls, pk):
        coll = self._collection(cls)
        if isinstance(coll, dict):
            coll.pop(pk, None)
        else:
            coll[:] = [x for x in coll if x['id'] != pk]

    def _apply_mapped(self, cls, obj, mapping, fields):
        for name, value in fields.items():
            key = mapping.get(name, name)
            obj[key] = value
        if cls == 'ICRecordTypeModelV2':
            obj['iconName'] = obj.get('imageName')
        if cls == 'ICRecordModel':
            obj['tagIds'] = [t for t in (obj.get('tagKeys') or '').split('#') if t]

    def _apply_update(self, args):
        cls = args[args.index('--class') + 1]
        pk = args[args.index('--pKey') + 1]
        sets, _expects = split_flags(args)
        obj = self._lookup(cls, pk)
        if obj is None:
            raise IcostError('TARGET_NOT_FOUND', 'missing ' + pk)
        mapping = {'ICRecordModel': self.RECORD_MAP, 'ICAssetModel': self.ASSET_MAP}[cls]
        if cls == 'ICAssetModel' and 'accountName' in sets:
            obj['title'] = sets['accountName']
            sets = {k: v for k, v in sets.items() if k != 'accountName'}
        self._apply_mapped(cls, obj, mapping, sets)

    def _parse_tx_value(self, kind, token):
        if kind == 'null':
            return None
        if kind == 'bool':
            return token in ('1', 'true')
        if kind == 'int':
            return int(token)
        if kind == 'double':
            return float(token)
        if kind == 'string':
            return '' if token == '-' else base64.b64decode(token).decode('utf-8')
        if kind == 'binary':
            return '' if token == '-' else token  # fixture keeps base64 data as text
        raise IcostError('INVALID_ARGUMENT', 'bad tx kind ' + kind)

    def _apply_tx(self, path):
        lines = Path(path).read_text().splitlines()
        ops, current = [], None
        for line in lines:
            parts = line.split(' ')
            if parts[0] in ('update', 'create', 'delete'):
                current = {'op': parts[0], 'cls': parts[1], 'pk': parts[2], 'set': {}, 'expect': {}}
                ops.append(current)
            else:
                action, kind, name = parts[0], parts[1], parts[2]
                token = parts[3] if len(parts) > 3 else ''
                current[action][name] = self._parse_tx_value(kind, token)
        maps = {'ICRecordModel': self.RECORD_MAP, 'ICAssetModel': self.ASSET_MAP,
                'ICRecordTypeModelV2': self.CATEGORY_MAP, 'ICRecordTagModel': self.TAG_MAP,
                'ICRecordTagGroupModel': self.GROUP_MAP, 'ICAssetSortModel': self.SORT_MAP}
        for op in ops:
            cls, pk, mapping = op['cls'], op['pk'], maps[op['cls']]
            if op['op'] == 'create':
                if self._lookup(cls, pk) is not None:
                    raise IcostError('DUPLICATE_PKEY', 'exists ' + pk)
                obj = {'id': pk}
                self._apply_mapped(cls, obj, mapping, op['set'])
                if cls == 'ICRecordModel':
                    obj['tagIds'] = []
                coll = self._collection(cls)
                if isinstance(coll, dict):
                    coll[pk] = obj
                else:
                    coll.append(obj)
                continue
            obj = self._lookup(cls, pk)
            if obj is None:
                raise IcostError('TARGET_NOT_FOUND', 'missing ' + pk)
            for name, expected in op['expect'].items():
                key = mapping.get(name, name)
                actual = obj.get(key)
                if isinstance(expected, (int, float)) and not isinstance(expected, bool) and isinstance(actual, (int, float)):
                    equal = float(expected) == float(actual)
                else:
                    equal = expected == actual
                if not equal:
                    raise IcostError('LOCK_MISMATCH', f'{cls}.{name} expected {expected!r} actual {actual!r}')
            if op['op'] == 'delete':
                self._delete(cls, pk)
            else:
                self._apply_mapped(cls, obj, mapping, op['set'])
        return ops

    def fake_writer(self, args):
        self.writer_calls.append(list(args))
        if self.fail_writer:
            raise IcostError(self.fail_writer, 'simulated writer failure')
        op = args[0]
        if not self.noop_writer:
            if op == 'update':
                self._apply_update(args)
            elif op == 'tx':
                path = args[args.index('--tx-file') + 1]
                self.writer_files.append(Path(path))
                self._apply_tx(path)
        return {'ok': True, 'op': op, 'format': self.writer_format, 'schemaVersion': 25101000101,
                'headerAfter': {'slots': [23, 23]}, 'sha256Before': self.sha}


class V06Tests(unittest.TestCase):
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
        self.fixture = V06Fixture(self.realm)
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
            stack.enter_context(patch('icost.open_url', side_effect=lambda url: self.urls.append(url)))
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

    def dry(self, args):
        before = len(self.fixture.writer_calls)
        code, result = self.run_cli([*args, '--dry-run'])
        self.assertEqual(code, 0, result)
        self.assertEqual(result['status'], 'dry-run', result)
        self.assertIsNone(result['data']['backupPath'])
        self.assertFalse(result['data']['readbackVerified'])
        self.assertEqual(len(self.fixture.writer_calls), before, 'dry-run must not call the writer')
        return result

    def confirm(self, args):
        dry = self.dry(args)
        code, result = self.run_cli([*args, '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual(code, 0, result)
        self.assertEqual(result['status'], 'confirmed', result)
        self.assertTrue(result['data']['readbackVerified'])
        self.assertEqual((result['data']['format'], result['data']['schemaVersion']), (23, 25101000101))
        self.assertTrue(Path(result['data']['backupManifestPath']).is_file())
        return dry, result

    def error(self, args):
        before = len(self.fixture.writer_calls)
        code, result = self.run_cli(args)
        self.assertEqual(code, 1, result)
        self.assertEqual(result['status'], 'error', result)
        self.assertEqual(len(self.fixture.writer_calls), before)
        return result['code']

    # ================================================================ read-only

    def test_tags_list_show_groups_audit_and_usage(self):
        code, result = self.run_cli(['tags', 'list'])
        self.assertEqual(code, 0)
        data = result['data']
        self.assertEqual(data['summary']['totalTags'], 4)
        self.assertEqual(data['summary']['activeTags'], 3)
        self.assertEqual(data['summary']['taggedRecords'], 3)  # REC2, REC-LEADING, REC-CLAIM
        self.assertEqual(data['summary']['danglingPKeys'], 1)
        self.assertEqual(data['summary']['leadingHashRecords'], 2)
        self.assertEqual({t['title'] for t in data['tags']}, {'旅行', '报销', '学习'})
        code, result = self.run_cli(['tags', 'list', '--all'])
        self.assertEqual(len(result['data']['tags']), 4)
        code, result = self.run_cli(['tags', 'list', '--group', '生活'])
        self.assertEqual({t['title'] for t in result['data']['tags']}, {'报销', '学习'})
        code, result = self.run_cli(['tags', 'show', '旅行'])
        self.assertEqual(code, 0)
        self.assertEqual(result['data']['tag']['id'], TAG1)
        code, result = self.run_cli(['tag-groups', 'list'])
        self.assertEqual([g['title'] for g in result['data']['groups']], ['生活', '工作'])
        code, result = self.run_cli(['tags', 'audit'])
        self.assertEqual(result['data']['dangling']['pKeys'], [DANGLING])
        self.assertEqual(result['data']['duplicateTitles'], [])

    def test_categories_icons_and_account_logos_offline_catalogs(self):
        code, result = self.run_cli(['categories', 'icons', '--style', 'plain', '--search', 'digital', '--limit', '3'])
        self.assertEqual(code, 0)
        self.assertEqual(result['data']['count'], 3)
        self.assertEqual(result['data']['counts']['plain'], 722)
        self.assertEqual(result['data']['counts']['color'], 722)
        code, result = self.run_cli(['categories', 'icons', '--style', 'emoji', '--limit', '2'])
        self.assertEqual(result['data']['items'][0]['writable'], False)
        code, result = self.run_cli(['categories', 'icons', '--style', 'preset'])
        self.assertEqual(result['data']['total'], 27)
        code, result = self.run_cli(['accounts', 'logos', '--kind', 'account', '--search', '支付宝'])
        self.assertEqual(result['data']['total'], 1)
        self.assertEqual(result['data']['items'][0]['asset'], 'account_5pSv5LuY5a6d')
        code, result = self.run_cli(['accounts', 'logos', '--kind', 'bank', '--search', '招商'])
        self.assertGreaterEqual(result['data']['total'], 1)
        self.assertIn('招商银行', [x['name'] for x in result['data']['items']])
        code, result = self.run_cli(['accounts', 'groups'])
        self.assertEqual([g['title'] for g in result['data']['items']], ['Common', 'Other'])

    def test_catalog_validators_reject_invalid_and_emoji_writes(self):
        cat = icost_catalog.catalog()
        with self.assertRaises(IcostError) as caught:
            cat.resolve_icon('color_digital_11', 0)
        self.assertEqual(caught.exception.code, 'INVALID_ICON')
        with self.assertRaises(IcostError) as caught:
            cat.resolve_icon('digital_1', 3)
        self.assertEqual(caught.exception.code, 'INVALID_ICON')
        with self.assertRaises(IcostError) as caught:
            cat.resolve_icon('emoji_1', None)
        self.assertEqual(caught.exception.code, 'ICON_STYLE_UNVERIFIED')
        with self.assertRaises(IcostError) as caught:
            cat.validate_color('#12345')
        self.assertEqual(caught.exception.code, 'INVALID_COLOR')
        self.assertEqual(cat.validate_color('#aabbcc'), '#AABBCC')
        self.assertIsNone(cat.validate_color(''))
        with self.assertRaises(IcostError) as caught:
            cat.validate_logo('不存在的银行')
        self.assertEqual(caught.exception.code, 'INVALID_LOGO')

    # ================================================================ tags

    def test_tag_create_dry_run_confirm_fields_and_index(self):
        dry = self.dry(['tag', 'create', '--name', 'CLI-TEST-标签1', '--group', '生活', '--color', '#ff8800'])
        self.assertEqual(self.fixture.writer_calls, [])
        self.assertEqual(len(self.fixture.tags), 4)
        self.assertEqual(dry['data']['before']['maxIndex'], 5)
        self.assertEqual(dry['data']['after']['tag']['index'], 6)
        self.assertEqual(dry['data']['after']['tag']['colorhex'], '#FF8800')
        self.assertTrue(dry['data']['wouldWrite'] and dry['data']['requiresConfirm'])
        dry2 = self.dry(['tag', 'create', '--name', 'CLI-TEST-标签1', '--group', '生活', '--color', '#ff8800'])
        self.assertEqual(dry['data']['planHash'], dry2['data']['planHash'], 'plan hash must be time-independent')
        code, result = self.run_cli(['tag', 'create', '--name', 'CLI-TEST-标签1', '--group', '生活', '--color', '#ff8800',
                                     '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual(code, 0, result)
        self.assertEqual(result['status'], 'confirmed', result)
        self.assertTrue(result['data']['readbackVerified'])
        new_id = result['data']['target']['id']
        tag = self.fixture.tag_by_id(new_id)
        self.assertEqual((tag['title'], tag['groupId'], tag['index'], tag['status'], tag['syncStatus']), ('CLI-TEST-标签1', GROUP1, 6, 0, 0))
        self.assertEqual(tag['timestamp'], NOW)
        self.assertEqual(len(self.fixture.tags), 5)
        self.assertEqual([Path(p).exists() for p in self.fixture.writer_files], [False])
        self.assertIn('--tx-file', self.fixture.writer_calls[0])

    def test_tag_create_validations(self):
        self.assertEqual(self.error(['tag', 'create', '--name', '旅行']), 'TAG_TITLE_CONFLICT')
        self.assertEqual(self.error(['tag', 'create', '--name', '']), 'INVALID_TAG_TITLE')
        self.assertEqual(self.error(['tag', 'create', '--name', 'bad#name']), 'INVALID_TAG_TITLE')
        self.assertEqual(self.error(['tag', 'create', '--name', 'x' * 51]), 'INVALID_TAG_TITLE')
        self.assertEqual(self.error(['tag', 'create', '--name', '新', '--group', '不存在']), 'GROUP_NOT_FOUND')
        self.assertEqual(self.error(['tag', 'create', '--name', '新', '--color', '#123']), 'INVALID_COLOR')
        self.assertEqual(self.error(['tag', 'create', '--name', '新', '--id', 'not-a-uuid']), 'INVALID_ARGUMENTS')

    def test_tag_rename_color_archive_unarchive(self):
        dry, result = self.confirm(['tag', 'rename', '旅行', '--name', '出远门'])
        self.assertEqual(result['data']['after']['title'], '出远门')
        self.assertEqual(self.fixture.tag_by_id(TAG1)['title'], '出远门')
        self.assertEqual(self.error(['tag', 'rename', '出远门', '--name', '报销']), 'TAG_TITLE_CONFLICT')
        dry, result = self.confirm(['tag', 'set-color', '出远门', '--color', '#112233'])
        self.assertEqual(self.fixture.tag_by_id(TAG1)['colorhex'], '#112233')
        dry, result = self.confirm(['tag', 'set-color', '出远门', '--none'])
        self.assertIsNone(self.fixture.tag_by_id(TAG1)['colorhex'])
        dry, result = self.confirm(['tag', 'archive', '出远门'])
        self.assertTrue(self.fixture.tag_by_id(TAG1)['archived'])
        self.assertEqual(self.error(['tag', 'archive', '出远门']), 'NOTHING_TO_CHANGE')
        dry, result = self.confirm(['tag', 'unarchive', '出远门'])
        self.assertFalse(self.fixture.tag_by_id(TAG1)['archived'])
        self.assertEqual(self.error(['tag', 'rename', '不存在', '--name', 'x']), 'TAG_NOT_FOUND')

    def test_tag_move_group_and_position(self):
        dry, result = self.confirm(['tag', 'move', '旅行', '--group', '生活'])
        self.assertEqual(self.fixture.tag_by_id(TAG1)['groupId'], GROUP1)
        self.assertEqual(self.fixture.tag_by_id(TAG1)['index'], 2)  # no position -> keeps index
        self.assertEqual(self.error(['tag', 'move-group', '旅行', '--group', '生活']), 'NOTHING_TO_CHANGE')
        dry, result = self.confirm(['tag', 'move-group', '旅行', '--group', '生活', '--position', '0'])
        tag = self.fixture.tag_by_id(TAG1)
        self.assertGreater(tag['index'], 5)
        self.assertLess(tag['index'], self.fixture.tag_by_id(TAG2)['index'])
        self.assertEqual(self.fixture.tag_by_id(TAG2)['index'], 7)
        self.assertEqual(self.fixture.tag_by_id(TAG3)['index'], 8)
        dry, result = self.confirm(['tag', 'move-group', '旅行', '--none'])
        self.assertIsNone(self.fixture.tag_by_id(TAG1)['groupId'])
        self.assertEqual(self.error(['tag', 'move-group', '旅行', '--group', '生活', '--none']), 'INVALID_ARGUMENTS')

    def test_tag_reorder_permutation_and_global_high_indexes(self):
        self.assertEqual(self.error(['tag', 'reorder', '--group', '生活', '--order', '报销']), 'INVALID_ORDER')
        self.assertEqual(self.error(['tag', 'reorder', '--group', '生活', '--order', '报销,报销']), 'INVALID_ORDER')
        self.assertEqual(self.error(['tag', 'reorder', '--group', '生活', '--order', '报销,旅行']), 'INVALID_ORDER')
        self.assertEqual(self.error(['tag', 'reorder', '--group', '生活', '--order', '报销,学习']), 'NOTHING_TO_CHANGE')
        dry, result = self.confirm(['tag', 'reorder', '--group', '生活', '--order', '学习,报销'])
        self.assertEqual(self.fixture.tag_by_id(TAG3)['index'], 6)
        self.assertEqual(self.fixture.tag_by_id(TAG2)['index'], 7)
        self.assertEqual(self.fixture.tag_by_id(TAG1)['index'], 2)  # other group untouched
        indexes = [t['index'] for t in self.fixture.tags]
        self.assertEqual(len(indexes), len(set(indexes)))
        self.assertEqual(result['data']['readback']['order'][0]['id'], TAG3)

    def test_tag_delete_guards_strip_and_leave_dangling(self):
        self.assertEqual(self.error(['tag', 'delete', '旅行']), 'DANGLING_POLICY_REQUIRED')
        self.assertEqual(self.error(['tag', 'delete', '旅行', '--strip-records']), 'FORCE_REQUIRED')
        self.assertEqual(self.error(['tag', 'delete', '旅行', '--force']), 'DANGLING_POLICY_REQUIRED')
        self.assertEqual(self.error(['tag', 'delete', '旅行', '--force', '--strip-records', '--leave-dangling']), 'INVALID_ARGUMENTS')
        # strip: REC2 (leading # + dangling) -> clean TAG1 removed, dangling kept without leading #
        dry, result = self.confirm(['tag', 'delete', '旅行', '--force', '--strip-records'])
        self.assertIsNone(self.fixture.tag_by_id(TAG1))
        self.assertEqual(result['data']['after']['policy'], 'strip-records')
        self.assertEqual(result['data']['after']['affectedRecordCount'], 2)
        self.assertEqual(self.fixture.record_by_id(REC2)['tagKeys'], DANGLING)
        self.assertEqual(self.fixture.record_by_id('REC-CLAIM')['tagKeys'], TAG3)
        self.assertEqual(self.fixture.record_by_id('REC-LEADING')['tagKeys'], '#' + TAG2)  # untouched
        # leave-dangling: deleting 学习 keeps tokens on REC-CLAIM, no record rewrite
        before_rec = copy.deepcopy(self.fixture.record_by_id('REC-CLAIM'))
        code, result = self.run_cli(['tag', 'delete', '学习', '--force', '--leave-dangling', '--confirm'])
        self.assertEqual(code, 0, result)
        self.assertEqual(result['status'], 'confirmed', result)
        self.assertIsNone(self.fixture.tag_by_id(TAG3))
        self.assertEqual(self.fixture.record_by_id('REC-CLAIM'), before_rec)
        self.assertEqual(result['data']['after']['danglingRecordCount'], 1)

    def test_tag_group_create_rename_archive_reorder_delete(self):
        dry = self.dry(['tag-group', 'create', '--name', '新组A', '--after', '生活'])
        self.assertEqual(dry['data']['after']['group']['index'], 1)
        self.assertEqual(dry['data']['after']['reordered'], [{'id': GROUP1, 'title': '生活', 'to': 0}])
        code, result = self.run_cli(['tag-group', 'create', '--name', '新组A', '--after', '生活',
                                     '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual(code, 0, result)
        new_group = result['data']['target']['id']
        self.assertEqual(self.fixture.group_by_id(new_group)['timestamp'], 0.0)
        self.assertEqual(self.fixture.group_by_id(GROUP1)['index'], 0)
        self.assertEqual(self.fixture.group_by_id(GROUP2)['index'], 2)
        self.assertEqual(self.error(['tag-group', 'create', '--name', '生活']), 'GROUP_TITLE_CONFLICT')
        dry, result = self.confirm(['tag-group', 'rename', '新组A', '--name', '新组B'])
        self.assertEqual(self.fixture.group_by_id(new_group)['title'], '新组B')
        dry, result = self.confirm(['tag-group', 'archive', '新组B'])
        self.assertTrue(self.fixture.group_by_id(new_group)['archived'])
        dry, result = self.confirm(['tag-group', 'unarchive', '新组B'])
        self.assertFalse(self.fixture.group_by_id(new_group)['archived'])
        dry, result = self.confirm(['tag-group', 'reorder', '--order', '新组B,生活,工作'])
        self.assertEqual([self.fixture.group_by_id(g)['index'] for g in (new_group, GROUP1, GROUP2)], [0, 1, 2])
        self.assertEqual(self.error(['tag-group', 'reorder', '--order', '新组B,生活']), 'INVALID_ORDER')
        # delete group moves member tags to default group in the same transaction
        code, result = self.run_cli(['tag-group', 'delete', '生活', '--force', '--confirm'])
        self.assertEqual(code, 0, result)
        self.assertIsNone(self.fixture.group_by_id(GROUP1))
        self.assertIsNone(self.fixture.tag_by_id(TAG2)['groupId'])
        self.assertIsNone(self.fixture.tag_by_id(TAG3)['groupId'])
        self.assertEqual(self.error(['tag-group', 'delete', '工作']), 'FORCE_REQUIRED')

    # ================================================================ record tags/mark/address

    def test_record_edit_tags_preserve_dangling_and_clean_leading_hash(self):
        dry, result = self.confirm(['record', 'edit', REC2, '--add-tag', '报销'])
        self.assertEqual(self.fixture.record_by_id(REC2)['tagKeys'], TAG1 + '#' + DANGLING + '#' + TAG2)
        self.assertEqual(result['data']['changes'][0]['field'], 'tags')
        dry, result = self.confirm(['record', 'edit', REC2, '--remove-tag', '旅行'])
        self.assertEqual(self.fixture.record_by_id(REC2)['tagKeys'], DANGLING + '#' + TAG2)
        dry, result = self.confirm(['record', 'edit', REC2, '--remove-tag-key', DANGLING])
        self.assertEqual(self.fixture.record_by_id(REC2)['tagKeys'], TAG2)
        # leading-hash legacy record gets a clean string when its tag is removed
        dry, result = self.confirm(['record', 'edit', 'REC-LEADING', '--remove-tag', '报销'])
        self.assertEqual(self.fixture.record_by_id('REC-LEADING')['tagKeys'], '')
        # --tags replaces and drops dangling tokens with a warning
        self.fixture.record_by_id(REC2)['tagKeys'] = TAG1 + '#' + DANGLING
        dry = self.dry(['record', 'edit', REC2, '--tags', '旅行,学习'])
        self.assertTrue(any('dangling' in w for w in dry['data']['warnings']))
        code, result = self.run_cli(['record', 'edit', REC2, '--tags', '旅行,学习',
                                     '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual(code, 0, result)
        self.assertEqual(self.fixture.record_by_id(REC2)['tagKeys'], TAG1 + '#' + TAG3)
        # add existing tag is a no-op
        self.assertEqual(self.error(['record', 'edit', REC2, '--add-tag', '旅行']), 'NO_CHANGE')
        self.assertEqual(self.error(['record', 'edit', REC2, '--add-tag', '归档标签']), 'TAG_ARCHIVED')
        self.assertEqual(self.error(['record', 'edit', REC2, '--add-tag', '不存在']), 'TAG_NOT_FOUND')
        self.assertEqual(self.error(['record', 'edit', REC2, '--add-tag', 'bad#tag']), 'INVALID_TAG_SELECTOR')
        self.assertEqual(self.error(['record', 'edit', REC2, '--tags', '旅行', '--add-tag', '学习']), 'INVALID_ARGUMENTS')
        self.assertEqual(self.error(['record', 'edit', REC2, '--clear-tags', '--remove-tag', '旅行']), 'INVALID_ARGUMENTS')
        self.assertEqual(self.error(['record', 'edit', REC2, '--remove-tag-key', 'not-uuid']), 'INVALID_ARGUMENTS')
        self.assertEqual(self.error(['record', 'edit', REC2, '--tags', '旅行,学习, x']), 'TAG_NOT_FOUND')
        # >8 tags rejected (9 distinct tags)
        for i in range(9):
            self.fixture.tags.append(self.fixture.tag('T%08d-0000-4000-8000-000000000000' % i, '临时%d' % i, None, 100 + i))
        self.assertEqual(self.error(['record', 'edit', REC2, '--tags', ','.join('临时%d' % i for i in range(9))]), 'TOO_MANY_TAGS')
        self.fixture.tags = [t for t in self.fixture.tags if not t['title'].startswith('临时')]
        # clear-tags preserves null/"" convention: REC1 tagKeys is null -> stays null
        dry, result = self.confirm(['record', 'edit', REC1, '--clear-tags', '--no-count'])
        self.assertIsNone(self.fixture.record_by_id(REC1)['tagKeys'])

    def test_record_edit_mark_and_address_fields(self):
        dry, result = self.confirm(['record', 'edit', REC1, '--no-count', '--no-budget'])
        self.assertEqual(self.fixture.record_by_id(REC1)['noCount'], True)
        self.assertEqual(self.fixture.record_by_id(REC1)['noBudget'], True)
        self.assertIn('isNotCountOutcome', self.fixture.writer_calls[-1])
        dry, result = self.confirm(['record', 'edit', REC1, '--count', '--budget'])
        self.assertEqual(self.fixture.record_by_id(REC1)['noCount'], False)
        self.assertEqual(self.fixture.record_by_id(REC1)['noBudget'], False)
        self.assertEqual(self.error(['record', 'edit', REC1, '--count', '--no-count']), 'INVALID_ARGUMENTS')
        self.assertEqual(self.error(['record', 'edit', REC1, '--budget', '--no-budget']), 'INVALID_ARGUMENTS')
        dry, result = self.confirm(['record', 'edit', REC1, '--location', '成都市高新区天府广场',
                                    '--location-short', '天府广场', '--lat', '30.6570', '--lng', '104.0657'])
        rec = self.fixture.record_by_id(REC1)
        self.assertEqual(rec['locationName'], '成都市高新区天府广场')
        self.assertEqual(rec['locationShortName'], '天府广场')
        self.assertEqual(rec['locationInfo'], '30.6570,104.0657')
        self.assertEqual(self.error(['record', 'edit', REC1, '--lat', '30.1']), 'INVALID_LOCATION')
        self.assertEqual(self.error(['record', 'edit', REC1, '--lat', '91', '--lng', '0']), 'INVALID_LOCATION')
        self.assertEqual(self.error(['record', 'edit', REC1, '--lat', '0', '--lng', '-181']), 'INVALID_LOCATION')
        self.assertEqual(self.error(['record', 'edit', REC1, '--clear-location', '--location', 'x']), 'INVALID_ARGUMENTS')
        dry, result = self.confirm(['record', 'edit', REC1, '--clear-location'])
        rec = self.fixture.record_by_id(REC1)
        self.assertIsNone(rec['locationName'])
        self.assertIsNone(rec['locationShortName'])
        self.assertIsNone(rec['locationInfo'])
        self.assertEqual(self.error(['record', 'edit', REC1, '--clear-location']), 'NO_CHANGE')
        # combined single write
        dry, result = self.confirm(['record', 'edit', REC1, '--add-tag', '旅行', '--no-count',
                                    '--location', '家', '--lat', '30', '--lng', '104'])
        rec = self.fixture.record_by_id(REC1)
        self.assertEqual((rec['tagKeys'], rec['noCount'], rec['locationName'], rec['locationInfo']),
                         (TAG1, True, '家', '30,104'))
        # non-plain records remain refused
        self.assertEqual(self.error(['record', 'edit', 'REC-CLAIM', '--add-tag', '学习']), 'EDIT_UNSUPPORTED_RECORD')

    def test_record_add_url_tags_encoding_intent_and_readback(self):
        args = ['record', 'add', '--book', '日常', '--category', '日常餐饮', '--amount', '12', '--account', '测试账户',
                '--request-id', 'tagreq1', '--tag', '报销', '--tag', '旅行', '--tags', '报销,学习']
        code, result = self.run_cli(args)
        self.assertEqual(code, 0, result)
        self.assertEqual(result['status'], 'dry-run', result)
        data = result['data']
        self.assertEqual(data['intent']['tagIds'], [TAG2, TAG1, TAG3])
        self.assertEqual(data['intent']['tagNames'], ['报销', '旅行', '学习'])
        self.assertIn('tag=' + '%E6%8A%A5%E9%94%80%23%E6%97%85%E8%A1%8C%23%E5%AD%A6%E4%B9%A0', data['url'])
        self.assertNotIn('#', data['url'].split('?', 1)[1])
        self.assertEqual(self.error(['record', 'add', '--book', '日常', '--category', '日常餐饮', '--amount', '12',
                                     '--request-id', 'r1', '--tag', '不存在']), 'TAG_NOT_FOUND')
        self.assertEqual(self.error(['record', 'add', '--book', '日常', '--category', '日常餐饮', '--amount', '12',
                                     '--request-id', 'r1', '--tag', '归档标签']), 'TAG_ARCHIVED')
        self.assertEqual(self.error(['record', 'add', '--book', '日常', '--category', '日常餐饮', '--amount', '12',
                                     '--request-id', 'r1', '--tag', 'bad#tag']), 'INVALID_TAG_SELECTOR')
        # matching_record verifies tagKeys exactly
        intent, _url = icost_requests.prepare(self._add_options(['--tag', '报销', '--tag', '旅行']),
                                              self.fixture({'action': 'context', 'book': '日常', 'marker': 'icost-cli:r2'})['data'])
        row = self.fixture.record('X', remark=intent['remark'], tagKeys=TAG2, categoryId=CAT_DAILY,
                                  categoryIconTitle='日常餐饮', accountId=ACC_TEST)  # missing TAG1
        with self.assertRaises(IcostError) as caught:
            icost_requests.matching_record({'records': [self.fixture.detail(row)], 'matchCount': 1}, intent)
        self.assertEqual(caught.exception.code, 'READBACK_MISMATCH')
        row['tagKeys'] = TAG2 + '#' + TAG1
        matched = icost_requests.matching_record({'records': [self.fixture.detail(row)], 'matchCount': 1}, intent)
        self.assertEqual(matched['tagKeys'], TAG2 + '#' + TAG1)

    @staticmethod
    def _add_options(extra):
        import argparse
        p = icost.parser()
        return p.parse_args(['record', 'add', '--book', '日常', '--category', '日常餐饮', '--amount', '12',
                             '--account', '测试账户', '--request-id', 'r2', *extra])

    # ================================================================ categories

    def test_category_create_top_child_and_validations(self):
        dry = self.dry(['category', 'create', '--book', 'Agent CLI 测试', '--name', 'CLI-TEST-分类A',
                        '--icon', 'color_digital_11', '--color', '#ffcc00'])
        self.assertEqual(dry['data']['after']['category']['index'], 3)
        self.assertEqual(dry['data']['after']['category']['iconStyle'], 3)
        self.assertEqual(dry['data']['after']['category']['iconColorHex'], '#FFCC00')
        dry2 = self.dry(['category', 'create', '--book', 'Agent CLI 测试', '--name', 'CLI-TEST-分类A',
                         '--icon', 'color_digital_11', '--color', '#ffcc00'])
        self.assertEqual(dry['data']['planHash'], dry2['data']['planHash'])
        code, result = self.run_cli(['category', 'create', '--book', 'Agent CLI 测试', '--name', 'CLI-TEST-分类A',
                                     '--icon', 'color_digital_11', '--color', '#ffcc00',
                                     '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual(code, 0, result)
        new_id = result['data']['target']['id']
        cat = self.fixture.category_by_id(new_id)
        self.assertEqual((cat['index'], cat['isDefault'], cat['status'], cat['level'], cat['parentId']), (3, 0, 0, 0, None))
        self.assertEqual((cat['imageName'], cat['iconStyle'], cat['iconColorHex']), ('color_digital_11', 3, '#FFCC00'))
        dry, result = self.confirm(['category', 'create', '--book', 'Agent CLI 测试', '--name', 'CLI-TEST-子类',
                                    '--icon', 'food_2', '--parent', '餐饮'])
        child = self.fixture.category_by_id(result['data']['target']['id'])
        self.assertEqual((child['level'], child['parentId']), (1, CAT_FOOD))
        self.assertEqual(child['index'], 1)  # child of 餐饮: existing 外卖 index 0
        self.assertEqual(self.error(['category', 'create', '--book', 'Agent CLI 测试', '--name', '餐饮', '--icon', 'food_1']), 'CATEGORY_TITLE_CONFLICT')
        self.assertEqual(self.error(['category', 'create', '--book', 'Agent CLI 测试', '--name', '新', '--icon', 'emoji_1']), 'ICON_STYLE_UNVERIFIED')
        self.assertEqual(self.error(['category', 'create', '--book', 'Agent CLI 测试', '--name', '新', '--icon', 'nope']), 'INVALID_ICON')
        self.assertEqual(self.error(['category', 'create', '--book', 'Agent CLI 测试', '--name', '新', '--icon', 'food_1', '--parent', '外卖']), 'PARENT_NOT_FOUND')
        self.assertEqual(self.error(['category', 'create', '--book', 'Agent CLI 测试', '--name', '新', '--icon', 'food_1', '--parent', '餐饮', '--level', '0']), 'INVALID_ARGUMENTS')
        self.assertEqual(self.error(['category', 'create', '--book', 'Agent CLI 测试', '--name', '新', '--icon', 'food_1', '--color', '#12']), 'INVALID_COLOR')
        self.assertEqual(self.error(['category', 'create', '--book', '不存在', '--name', '新', '--icon', 'food_1']), 'BOOK_NOT_FOUND')

    def test_category_edit_sync_records_protection_and_validation(self):
        dry, result = self.confirm(['category', 'edit', '应用软件', '--book', 'Agent CLI 测试', '--name', '软件',
                                    '--icon', 'digital_2', '--sync-records'])
        cat = self.fixture.category_by_id(CAT_SOFT)
        self.assertEqual((cat['title'], cat['imageName'], cat['syncStatus']), ('软件', 'digital_2', 0))
        rec = self.fixture.record_by_id(REC1)
        self.assertEqual((rec['categoryIconTitle'], rec['categoryIconName'], rec['syncStatus']), ('软件', 'digital_2', 0))
        self.assertIn('--tx-file', self.fixture.writer_calls[-1])
        self.assertEqual(result['data']['readback']['referencingRecords'], 1)
        # without --sync-records the record snapshot is untouched and a warning is emitted
        dry, result = self.confirm(['category', 'edit', '软件', '--book', 'Agent CLI 测试', '--name', '软件2'])
        self.assertEqual(self.fixture.category_by_id(CAT_SOFT)['title'], '软件2')
        self.assertEqual(self.fixture.record_by_id(REC1)['categoryIconTitle'], '软件')
        self.assertTrue(any('--sync-records' in w for w in dry['data']['warnings']))
        self.assertEqual(self.error(['category', 'edit', '0food', '--book', '日常', '--name', 'X']), 'CATEGORY_PROTECTED')
        self.assertEqual(self.error(['category', 'edit', '旧分类', '--book', 'Agent CLI 测试', '--name', 'X']), 'CATEGORY_ARCHIVED')
        self.assertEqual(self.error(['category', 'edit', '餐饮', '--book', 'Agent CLI 测试', '--name', '软件2']), 'CATEGORY_TITLE_CONFLICT')
        self.assertEqual(self.error(['category', 'edit', '餐饮', '--book', 'Agent CLI 测试', '--name', '餐饮']), 'NOTHING_TO_CHANGE')
        self.assertEqual(self.error(['category', 'edit', '餐饮', '--book', 'Agent CLI 测试', '--icon', 'emoji_1']), 'ICON_STYLE_UNVERIFIED')
        self.assertEqual(self.error(['category', 'edit', '餐饮', '--book', 'Agent CLI 测试', '--icon', 'color_digital_11', '--style', '0']), 'INVALID_ICON')
        self.assertEqual(self.error(['category', 'edit', '餐饮', '--color', '#fff']), 'INVALID_COLOR')

    def test_category_batch_json_csv_and_all_or_nothing(self):
        plan = Path(self.temp.name) / 'batch.json'
        plan.write_text(json.dumps({'items': [
            {'book': 'Agent CLI 测试', 'title': '应用软件', 'icon': 'color_digital_11', 'style': 3, 'color': '#112233'},
            {'id': CAT_CHILD, 'icon': 'food_2', 'color': '#FFAA00'},
            {'id': CAT_FOOD, 'icon': 'digital_1'},  # already matches -> unchanged row
        ]}))
        dry = self.dry(['category', 'batch-icon', '--plan', str(plan)])
        self.assertEqual(dry['data']['batchSummary'], {'rows': 3, 'changed': 2, 'unchanged': 1})
        self.assertEqual(dry['data']['changed'] if 'changed' in dry['data'] else dry['data']['batchSummary']['changed'], 2)
        self.assertEqual(len(dry['data']['changes']), 2)
        self.assertTrue(all(len(c['changedFields']) >= 1 for c in dry['data']['changes']))
        code, result = self.run_cli(['category', 'batch-icon', '--plan', str(plan),
                                     '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual(code, 0, result)
        self.assertTrue(result['data']['readbackVerified'])
        self.assertEqual(self.fixture.category_by_id(CAT_SOFT)['iconStyle'], 3)
        self.assertEqual(self.fixture.category_by_id(CAT_SOFT)['iconColorHex'], '#112233')
        self.assertEqual(self.fixture.category_by_id(CAT_CHILD)['imageName'], 'food_2')
        self.assertEqual(self.fixture.category_by_id(CAT_CHILD)['iconColorHex'], '#FFAA00')
        self.assertEqual(len(self.fixture.writer_calls), 1)  # single transaction
        # CSV variant
        csv_path = Path(self.temp.name) / 'batch.csv'
        csv_path.write_text('id,icon,style,color\n' + CAT_FOOD + ',color_food_1,3,#00AA00\n', encoding='utf-8')
        dry = self.dry(['category', 'batch-icon', '--file', str(csv_path)])
        self.assertEqual(dry['data']['batchSummary']['changed'], 1)
        self.assertEqual(self.fixture.category_by_id(CAT_FOOD)['imageName'], 'digital_1')
        # invalid icon rejects the whole batch before any write
        bad = Path(self.temp.name) / 'bad.json'
        bad.write_text(json.dumps([{'id': CAT_FOOD, 'icon': 'nope'}, {'id': CAT_CHILD, 'icon': 'food_2'}]))
        self.assertEqual(self.error(['category', 'batch-icon', '--plan', str(bad)]), 'INVALID_ICON')
        dup = Path(self.temp.name) / 'dup.json'
        dup.write_text(json.dumps([{'id': CAT_FOOD, 'icon': 'food_1'}, {'id': CAT_FOOD, 'icon': 'food_2'}]))
        self.assertEqual(self.error(['category', 'batch-icon', '--plan', str(dup)]), 'INVALID_BATCH_ROW')
        unknown = Path(self.temp.name) / 'unknown.json'
        unknown.write_text(json.dumps([{'id': CAT_FOOD, 'icon': 'food_1', 'bogus': 1}]))
        self.assertEqual(self.error(['category', 'batch-icon', '--plan', str(unknown)]), 'INVALID_BATCH_ROW')
        self.assertEqual(self.error(['category', 'batch-icon', '--plan', str(Path(self.temp.name) / 'missing.json')]), 'INVALID_BATCH_FILE')
        protected = Path(self.temp.name) / 'protected.json'
        protected.write_text(json.dumps([{'id': '0food', 'icon': 'food_1'}]))
        self.assertEqual(self.error(['category', 'batch-icon', '--plan', str(protected)]), 'CATEGORY_PROTECTED')

    def test_category_reorder_and_archive(self):
        order = [CAT_FOOD, CAT_SOFT, CAT_INCOME, CAT_ARCHIVED]
        # archived sibling is excluded from active siblings; missing active siblings rejected
        self.assertEqual(self.error(['category', 'reorder', '--book', 'Agent CLI 测试', '--parent', 'top',
                                     '--type', '0', '--order', '餐饮']), 'INVALID_ORDER')
        self.assertEqual(self.error(['category', 'reorder', '--book', 'Agent CLI 测试', '--parent', 'top',
                                     '--type', '0', '--order', '餐饮,应用软件,不存在']), 'INVALID_ORDER')
        dry, result = self.confirm(['category', 'reorder', '--book', 'Agent CLI 测试', '--parent', 'top',
                                    '--type', '0', '--order', '应用软件,餐饮'])
        self.assertEqual(self.fixture.category_by_id(CAT_FOOD)['index'], 1)
        self.assertEqual(self.fixture.category_by_id(CAT_SOFT)['index'], 0)
        self.assertEqual(self.fixture.category_by_id(CAT_ARCHIVED)['index'], 2)
        self.assertEqual(self.error(['category', 'reorder', '--book', 'Agent CLI 测试', '--parent', 'top',
                                     '--type', '0', '--order', '应用软件,餐饮']), 'NOTHING_TO_CHANGE')
        # child reorder
        dry, result = self.confirm(['category', 'create', '--book', 'Agent CLI 测试', '--name', '堂食',
                                    '--icon', 'food_1', '--parent', '餐饮'])
        new_child = result['data']['target']['id']
        dry, result = self.confirm(['category', 'reorder', '--book', 'Agent CLI 测试', '--parent', '餐饮',
                                    '--order', '堂食,外卖'])
        self.assertEqual(self.fixture.category_by_id(new_child)['index'], 0)
        self.assertEqual(self.fixture.category_by_id(CAT_CHILD)['index'], 1)
        # archive parent with active children requires --include-children
        self.assertEqual(self.error(['category', 'archive', '餐饮', '--book', 'Agent CLI 测试']), 'CATEGORY_HAS_CHILDREN')
        dry, result = self.confirm(['category', 'archive', '餐饮', '--book', 'Agent CLI 测试', '--include-children'])
        for cid in (CAT_FOOD, CAT_CHILD, new_child):
            self.assertTrue(self.fixture.category_by_id(cid)['archived'])
        dry, result = self.confirm(['category', 'unarchive', '餐饮', '--book', 'Agent CLI 测试', '--include-children'])
        self.assertFalse(self.fixture.category_by_id(CAT_FOOD)['archived'])
        self.assertFalse(self.fixture.category_by_id(CAT_CHILD)['archived'])
        self.assertEqual(self.error(['category', 'archive', '0food', '--book', '日常']), 'CATEGORY_PROTECTED')

    def test_category_delete_guards_and_migration(self):
        # category with active records refuses without --migrate-to (REC1 is under CAT_SOFT)
        self.assertEqual(self.error(['category', 'delete', '应用软件', '--book', 'Agent CLI 测试']), 'CATEGORY_IN_USE')
        # children guard
        self.assertEqual(self.error(['category', 'delete', '餐饮', '--book', 'Agent CLI 测试']), 'CATEGORY_HAS_CHILDREN')
        # active child guard; archived child blocks too
        self.fixture.category_by_id(CAT_CHILD)['archived'] = True
        self.assertEqual(self.error(['category', 'delete', '餐饮', '--book', 'Agent CLI 测试']), 'CATEGORY_HAS_ARCHIVED_CHILDREN')
        self.fixture.category_by_id(CAT_CHILD)['archived'] = False
        # global default row protected
        self.assertEqual(self.error(['category', 'delete', '0food', '--book', '日常']), 'CATEGORY_PROTECTED')
        # template and budget references block deletion
        self.fixture.templates.append({'id': 'TPL1', 'name': '模板A', 'typePkey': CAT_SOFT,
                                       'typeIconTitle': '应用软件', 'typeIconName': 'digital_1', 'status': 1})
        self.assertEqual(self.error(['category', 'delete', '应用软件', '--book', 'Agent CLI 测试', '--migrate-to', '餐饮']),
                         'CATEGORY_IN_USE_TEMPLATE')
        self.fixture.templates.clear()
        self.fixture.budgets.append({'id': 'BUD1', 'status': 1, 'categoryBudgets': json.dumps({CAT_SOFT: '100'}),
                                     'noCountCategory': None})
        self.assertEqual(self.error(['category', 'delete', '应用软件', '--book', 'Agent CLI 测试', '--migrate-to', '餐饮']),
                         'CATEGORY_IN_USE_BUDGET')
        self.fixture.budgets.clear()
        # invalid migrate targets
        self.assertEqual(self.error(['category', 'delete', '应用软件', '--book', 'Agent CLI 测试', '--migrate-to', '应用软件']),
                         'INVALID_MIGRATE_TARGET')
        self.assertEqual(self.error(['category', 'delete', '应用软件', '--book', 'Agent CLI 测试', '--migrate-to', '工资']),
                         'INVALID_MIGRATE_TARGET')
        # add a type 4 record referencing CAT_SOFT too: relabel-only migration must handle it
        self.fixture.add_record(self.fixture.record('REC-T4', categoryId=CAT_SOFT, categoryIconTitle='应用软件',
                                                    categoryIconName='digital_1', type=4, accountId=None))
        self.fixture.add_record(self.fixture.record('REC-ARCH', categoryId=CAT_SOFT, status=2))
        dry = self.dry(['category', 'delete', '应用软件', '--book', 'Agent CLI 测试', '--migrate-to', '餐饮'])
        self.assertEqual(len(dry['data']['changes']), 3)  # deleted + 2 active record migrations
        code, result = self.run_cli(['category', 'delete', '应用软件', '--book', 'Agent CLI 测试',
                                     '--migrate-to', '餐饮', '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual(code, 0, result)
        self.assertTrue(result['data']['readbackVerified'])
        deleted = self.fixture.category_by_id(CAT_SOFT)
        self.assertTrue(deleted['deleted'])
        self.assertFalse(deleted['archived'])
        self.assertEqual(deleted['status'], 0)
        for rid in (REC1, 'REC-T4'):
            rec = self.fixture.record_by_id(rid)
            self.assertEqual((rec['categoryId'], rec['categoryIconTitle'], rec['categoryIconName']),
                             (CAT_FOOD, '餐饮', 'digital_1'))
        self.assertEqual(self.fixture.record_by_id('REC-ARCH')['categoryId'], CAT_SOFT)  # deleted record untouched
        self.assertEqual(self.error(['category', 'delete', '餐饮', '--book', 'Agent CLI 测试']), 'CATEGORY_HAS_CHILDREN')

    # ================================================================ accounts

    def test_account_create_clone_fields_and_sort_append(self):
        dry = self.dry(['account', 'create', '--name', 'CLI-TEST-新账户', '--currency', 'CNY', '--type', 'cash',
                        '--logo', '招商银行', '--color', '#4164BA', '--group', 'Other', '--balance', '12.34'])
        self.assertEqual(len(dry['data']['after']['sortRows']), 2)
        self.assertEqual(dry['data']['after']['account']['classifyName'], '招商银行')
        dry2 = self.dry(['account', 'create', '--name', 'CLI-TEST-新账户', '--currency', 'CNY', '--type', 'cash',
                         '--logo', '招商银行', '--color', '#4164BA', '--group', 'Other', '--balance', '12.34'])
        self.assertEqual(dry['data']['planHash'], dry2['data']['planHash'])
        code, result = self.run_cli(['account', 'create', '--name', 'CLI-TEST-新账户', '--currency', 'CNY', '--type', 'cash',
                                     '--logo', '招商银行', '--color', '#4164BA', '--group', 'Other', '--balance', '12.34',
                                     '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual(code, 0, result)
        self.assertTrue(result['data']['readbackVerified'])
        new_id = result['data']['target']['id']
        acct = self.fixture.account_by_id(new_id)
        self.assertEqual((acct['title'], acct['currency'], acct['rawPrice'], acct['classifyName'], acct['iconColorHex'], acct['groupId'], acct['status'], acct['syncStatus']),
                         ('CLI-TEST-新账户', 'CNY', '12.34', '招商银行', '#4164BA', GROUP2, 1, 0))
        self.assertEqual((acct['accountType'], acct['depositType'], acct['borrowStartTp'] if 'borrowStartTp' in acct else NOW),
                         (0, 1, NOW))
        for row in self.fixture.sortRows:
            _pl, values, book = icost_accounts._sort_row(row)
            self.assertIn(new_id, values)
            for key, listing in book.items():
                self.assertIn(new_id, listing)
            self.assertEqual(row['timestamp'], NOW)
        # validations
        self.assertEqual(self.error(['account', 'create', '--name', '测试账户']), 'ACCOUNT_NAME_DUPLICATE')
        self.assertEqual(self.error(['account', 'create', '--name', '新', '--currency', 'XXX']), 'UNSUPPORTED_CURRENCY')
        self.assertEqual(self.error(['account', 'create', '--name', '新', '--logo', '不存在']), 'INVALID_LOGO')
        self.assertEqual(self.error(['account', 'create', '--name', '新', '--type', 'credit', '--deposit-type', '1']), 'INVALID_ACCOUNT_TYPE')
        self.assertEqual(self.error(['account', 'create', '--name', '新', '--type', 'loan', '--logo', '招商银行']), 'INVALID_LOGO')
        self.assertEqual(self.error(['account', 'create', '--name', '新', '--color', 'red']), 'INVALID_COLOR')
        self.assertEqual(self.error(['account', 'create', '--name', '新', '--group', '不存在']), 'GROUP_NOT_FOUND')
        self.assertEqual(self.error(['account', 'create', '--name', '新', '--balance', '1.234']), 'INVALID_AMOUNT')

    def test_account_set_logo_and_move_group(self):
        dry, result = self.confirm(['account', 'set-logo', '测试账户', '--logo', '招商银行', '--color', '#4164BA'])
        acct = self.fixture.account_by_id(ACC_TEST)
        self.assertEqual((acct['classifyName'], acct['iconColorHex']), ('招商银行', '#4164BA'))
        self.assertEqual(acct['syncStatus'], 0)
        self.assertEqual(self.error(['account', 'set-logo', '测试账户', '--logo', '招商银行', '--color', '#4164BA']), 'NOTHING_TO_CHANGE')
        dry, result = self.confirm(['account', 'set-logo', '测试账户', '--color', '#112233'])
        self.assertEqual(self.fixture.account_by_id(ACC_TEST)['iconColorHex'], '#112233')
        self.assertEqual(self.fixture.account_by_id(ACC_TEST)['classifyName'], '招商银行')
        dry, result = self.confirm(['account', 'set-logo', '测试账户', '--clear-color'])
        self.assertIsNone(self.fixture.account_by_id(ACC_TEST)['iconColorHex'])
        self.assertEqual(self.error(['account', 'set-logo', '测试账户', '--logo', '不存在']), 'INVALID_LOGO')
        self.assertEqual(self.error(['account', 'set-logo', '测试账户', '--logo', '借入']), 'INVALID_LOGO')
        self.assertEqual(self.error(['account', 'set-logo', '测试账户', '--color', '#12345']), 'INVALID_COLOR')
        self.assertEqual(self.error(['account', 'set-logo', '测试账户']), 'INVALID_ARGUMENTS')
        # move group
        dry, result = self.confirm(['account', 'move-group', '测试账户', '--group', 'Other'])
        self.assertEqual(self.fixture.account_by_id(ACC_TEST)['groupId'], GROUP2)
        self.assertEqual(self.error(['account', 'move-group', '测试账户', '--group', 'Other']), 'NOTHING_TO_CHANGE')
        dry, result = self.confirm(['account', 'move-group', '测试账户', '--none'])
        self.assertIsNone(self.fixture.account_by_id(ACC_TEST)['groupId'])
        dry, result = self.confirm(['account', 'move-group', '测试账户', '--group', 'Common'])
        self.assertEqual(self.fixture.account_by_id(ACC_TEST)['groupId'], GROUP1)
        self.assertEqual(self.error(['account', 'move-group', '测试账户']), 'INVALID_ARGUMENTS')
        self.assertEqual(self.error(['account', 'move-group', '测试账户', '--group', '不存在']), 'GROUP_NOT_FOUND')

    def test_account_reorder_global_and_book_scopes(self):
        order = [ACC_OTHER, ACC_TEST, ACC_LOAN]
        # row1 already has that order; row2 must change
        dry = self.dry(['account', 'reorder', '--order', ','.join(order)])
        self.assertEqual(len(dry['data']['changes']), 1)
        code, result = self.run_cli(['account', 'reorder', '--order', ','.join(order),
                                     '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual(code, 0, result)
        self.assertTrue(result['data']['readbackVerified'])
        for row in self.fixture.sortRows:
            _pl, values, book = icost_accounts._sort_row(row)
            self.assertEqual(values, order)
            self.assertEqual(book['default'], [ACC_OTHER, ACC_LOAN])
            self.assertEqual(book[DAILY_BOOK], [ACC_OTHER, ACC_TEST, ACC_LOAN])
        self.assertEqual(self.error(['account', 'reorder', '--order', ','.join(order)]), 'NOTHING_TO_CHANGE')
        self.assertEqual(self.error(['account', 'reorder', '--order', 'ACC-OTHER-ONLY' if False else '另一个账户,测试账户']), 'INVALID_ORDER')
        self.assertEqual(self.error(['account', 'reorder', '--order', ','.join(order + [ACC_TEST])]), 'INVALID_ORDER')
        # --book default scope only changes the default list
        dry, result = self.confirm(['account', 'reorder', '--book', 'default', '--order', f'{ACC_LOAN},{ACC_OTHER}'])
        book = json.loads(self.fixture.sortRows[0]['bookAccountIDsJson'])
        self.assertEqual(book['default'], [ACC_LOAN, ACC_OTHER])
        self.assertEqual(book[DAILY_BOOK], [ACC_OTHER, ACC_TEST, ACC_LOAN])
        _pl, values, _b = icost_accounts._sort_row(self.fixture.sortRows[0])
        self.assertEqual(values, order)
        # unknown pKey in a sort list refuses the reorder
        self.fixture.sortRows[0]['accountIDs'] = make_plist(order + ['UNKNOWN-ACCOUNT'])
        self.assertEqual(self.error(['account', 'reorder', '--order', ','.join(order)]), 'SORT_LIST_UNKNOWN_ACCOUNT')

    # ================================================================ engine guards

    def test_format_guard_app_running_plan_hash_and_backup(self):
        self.fixture.writer_format = 22
        dry = self.dry(['tag', 'create', '--name', '格式守卫'])
        code, result = self.run_cli(['tag', 'create', '--name', '格式守卫',
                                     '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual((code, result['status'], result['code']), (1, 'error', 'FORMAT_UNSUPPORTED'))
        self.assertEqual(len(self.fixture.tags), 5)  # the fake writer committed; the guard refuses to accept format 22
        self.fixture.writer_format = 23
        # app running guard
        self.fixture.app_running_flag = True
        dry = self.dry(['tag', 'create', '--name', '格式守卫2'])
        code, result = self.run_cli(['tag', 'create', '--name', '格式守卫2', '--confirm'])
        self.assertEqual((code, result['code']), (1, 'APP_RUNNING'))
        self.fixture.app_running_flag = False
        code, result = self.run_cli(['tag', 'create', '--name', '格式守卫2', '--plan-hash', '0' * 64, '--confirm'])
        self.assertEqual((code, result['code']), (1, 'PLAN_CHANGED'))
        # --quit-app clears guard and relaunches when --restart-app is passed
        self.fixture.app_running_flag = True
        code, result = self.run_cli(['tag', 'create', '--name', '格式守卫2', '--quit-app', '--restart-app', '--confirm'])
        self.assertEqual(code, 0, result)
        self.assertTrue(result['data']['appWasRunning'])
        self.assertTrue(result['data']['appQuit'])
        self.assertTrue(result['data']['appRestarted'])
        self.assertEqual(self.fixture.quit_called, 1)
        self.assertEqual(self.fixture.launch_called, 1)
        self.assertTrue(self.fixture.app_running_flag)
        self.assertTrue(Path(result['data']['backupPath']).is_dir())
        self.assertEqual(self.urls, [])
        self.assertEqual(result['data']['openedUrl'], False)

    def test_tx_lock_mismatch_propagates(self):
        plan = ['category', 'edit', '应用软件', '--book', 'Agent CLI 测试', '--name', '软件X']
        dry = self.dry(plan)
        self.fixture.fail_writer = 'LOCK_MISMATCH'
        code, result = self.run_cli([*plan, '--plan-hash', dry['data']['planHash'], '--confirm'])
        self.assertEqual((code, result['status'], result['code']), (1, 'error', 'LOCK_MISMATCH'))
        self.assertEqual(self.fixture.category_by_id(CAT_SOFT)['title'], '应用软件')

    def test_doctor_policy_advertises_v06_and_keeps_legacy_fields(self):
        code, result = self.run_cli(['doctor'])
        self.assertEqual(code, 0)
        policy = result['data']['writePolicy']
        self.assertFalse(policy['accountManagement']['write'])
        self.assertEqual(policy['accountManagement']['directRealmAccountCommands'],
                         ['account rename', 'account balance-adjust'])
        self.assertTrue(policy['accountManagement']['extended']['write'])
        self.assertIn('tag create', policy['tagManagement']['write'])
        self.assertIn('category batch-icon', policy['categoryManagement']['write'])
        self.assertIn('account create', policy['accountManagement']['extended']['directRealmCommands'])
        self.assertEqual(policy['offlineCatalog']['counts']['plain'], 722)
        self.assertNotIn('account-create', policy['unsupported'])
        self.assertNotIn('account-archive', policy['unsupported'])
        self.assertNotIn('account-delete', policy['unsupported'])
        self.assertIn('account archive', policy['accountManagement']['extended']['directRealmCommands'])
        self.assertIn('account delete', policy['accountManagement']['extended']['directRealmCommands'])
        self.assertNotIn('fx', policy['unsupported'])


if __name__ == '__main__':
    unittest.main()
