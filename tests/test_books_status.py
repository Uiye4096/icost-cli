"""Regression tests for v1.2.2 active-status semantics: status 0 and 1 are active, status 2 is soft-deleted."""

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
import io
import json
import tempfile
import unittest
from types import SimpleNamespace

import icost
import icost_accounts
import icost_books
import icost_budget
import icost_installment
import icost_regular
import icost_saving
import icost_template
from icost_reader import IcostError
from icost_requests import active_books, active_categories, categories_for_book, resolve_book_ref

BOOK_ZERO = '0E5A0000-0000-4000-8000-000000000010'
BOOK_ONE = '0E5A0000-0000-4000-8000-000000000011'
BOOK_DELETED = '0E5A0000-0000-4000-8000-000000000012'
BOOK_ONE_ARCHIVED = '0E5A0000-0000-4000-8000-000000000013'
CAT_FOOD = '11111111-1111-4111-8111-111111111111'
CAT_TRAN = '11111111-1111-4111-8111-111111111112'
CAT_INC = '11111111-1111-4111-8111-111111111113'
CAT_DELETED_STATUS = '11111111-1111-4111-8111-111111111114'
CAT_DELETED_FLAG = '11111111-1111-4111-8111-111111111115'
CAT_ARCHIVED = '11111111-1111-4111-8111-111111111116'
CAT_ZERO_BOOK = '11111111-1111-4111-8111-111111111117'
CAT_GLOBAL = '11111111-1111-4111-8111-111111111118'


def make_book(pk, title, status=0, archived=False):
    return {
        'id': pk, 'title': title, 'status': status, 'archived': archived, 'currency': 'CNY',
        'type': 0, 'iconName': 'icon_58', 'iconColorHex': '#FAC74E', 'customIconUrl': None,
        'iconStyle': 0, 'isDefault': False, 'modifyTp': 0.0, 'syncStatus': 1, 'timestamp': 0.0,
    }


def make_category(pk, title, book_id, status=0, *, type_=0, deleted=False, archived=False):
    return {
        'id': pk, 'title': title, 'bookId': book_id, 'type': type_, 'level': 0,
        'parentId': None, 'status': status, 'deleted': deleted, 'archived': archived,
        'iconName': 'food_1', 'imageName': 'food_1', 'iconStyle': 0, 'iconColorHex': None,
        'customIconUrl': None, 'index': 0, 'isDefault': 0, 'timestamp': 0.0,
        'modifyTp': 0.0, 'syncStatus': 1,
    }


def make_budget(pk, book_id, status=1, *, budget_type=0, year=2026, month=12, total='1000'):
    return {
        'id': pk, 'budgetType': budget_type, 'year': year, 'month': month,
        'yearForWeekOfYear': 2026, 'weekOfYear': 1, 'budget': total, 'isDefault': status == 1,
        'bookId': book_id, 'categoryBudgets': None, 'noCountCategory': None,
        'status': status, 'syncStatus': 1, 'modifyTp': 1.0, 'timestamp': 1.0,
    }


def make_record(rid, book_id, category_id, status=1):
    return {
        'id': rid, 'bookId': book_id, 'categoryId': category_id, 'amount': '10.00',
        'currency': 'CNY', 'type': 0, 'status': status, 'remark': '', 'accountId': None,
        'fromAccountId': None, 'toAccountId': None, 'noCount': False, 'noBudget': False,
        'timestamp': 1796090400000.0, 'modifyTp': 1796090400000.0,
    }


class StatusFixture:
    def __init__(self):
        self.sha = 'd' * 64
        self.default_book = {
            'id': 'default', 'name': 'default', 'title': '默认账本', 'status': 0,
            'archived': False, 'currency': None, 'type': 0, 'iconName': None,
            'iconColorHex': None, 'customIconUrl': None, 'iconStyle': 0, 'isDefault': True,
            'isBuiltinDefault': True, 'styleId': None, 'modifyTp': 0.0, 'syncStatus': 1, 'timestamp': 0.0,
        }
        self.books = [
            make_book(BOOK_ZERO, 'Zero Book', status=0),
            make_book(BOOK_ONE, 'One Book', status=1),
            make_book(BOOK_DELETED, 'Deleted Book', status=2),
            make_book(BOOK_ONE_ARCHIVED, 'One Archived Book', status=1, archived=True),
        ]
        self.categories = [
            make_category(CAT_FOOD, '餐饮', BOOK_ONE, status=1),
            make_category(CAT_TRAN, '交通', BOOK_ONE, status=0),
            make_category(CAT_INC, '工资', BOOK_ONE, status=1, type_=1),
            make_category(CAT_DELETED_STATUS, '状态二分类', BOOK_ONE, status=2),
            make_category(CAT_DELETED_FLAG, '已删分类', BOOK_ONE, status=1, deleted=True),
            make_category(CAT_ARCHIVED, '归档分类', BOOK_ONE, status=1, archived=True),
            make_category(CAT_ZERO_BOOK, '零账本分类', BOOK_ZERO, status=0),
            make_category(CAT_GLOBAL, '全局分类', '', status=1),
        ]
        self.budgets = [
            make_budget('BUDGET-ONE', BOOK_ONE, status=1),
            make_budget('BUDGET-ONE-DELETED', BOOK_ONE, status=2),
            make_budget('BUDGET-ZERO', BOOK_ZERO, status=1, total='500'),
        ]
        self.records = [
            make_record('R-ONE-STATUS-1', BOOK_ONE, CAT_FOOD, status=1),
            make_record('R-ONE-STATUS-0', BOOK_ONE, CAT_TRAN, status=0),
            make_record('R-ONE-DELETED', BOOK_ONE, CAT_FOOD, status=2),
            make_record('R-ZERO', BOOK_ZERO, CAT_ZERO_BOOK, status=1),
        ]

    def meta(self):
        return {'sourceSha256AtCapture': self.sha, 'sourceChangedAfterCapture': False}

    def all_books(self):
        return [copy.deepcopy(self.default_book)] + copy.deepcopy(self.books)

    def reader(self, request):
        action = request['action']
        if action == 'books':
            include_archived = bool(request.get('includeArchived'))
            items = [
                copy.deepcopy(b) for b in [self.default_book] + self.books
                if (b['status'] in (0, 1) if include_archived else
                    (b['status'] in (0, 1) and not b['archived']))
            ]
            return {'schemaVersion': 25101000101, 'data': {'items': items}, 'meta': self.meta()}
        if action == 'categories':
            book_id = request['bookId']
            if book_id == 'default':
                items = [copy.deepcopy(c) for c in self.categories
                         if c['bookId'] in (None, '') and c['status'] in (0, 1)
                         and not c['archived'] and not c['deleted']]
            else:
                items = [copy.deepcopy(c) for c in self.categories
                         if c['bookId'] == book_id and c['status'] in (0, 1)
                         and not c['archived'] and not c['deleted']]
            return {'schemaVersion': 25101000101, 'data': {'items': items}, 'meta': self.meta()}
        if action == 'records':
            if request.get('allBooks'):
                rows = [r for r in self.records if r['status'] in (0, 1)]
            else:
                rows = [r for r in self.records
                        if r['status'] in (0, 1) and r['bookId'] == request['bookId']]
            offset, limit = request.get('offset', 0), request.get('limit', 20)
            return {'schemaVersion': 25101000101,
                    'data': {'items': copy.deepcopy(rows[offset:offset + limit]),
                             'total': len(rows), 'offset': offset, 'limit': limit},
                    'meta': self.meta()}
        if action == 'budgets':
            return {'schemaVersion': 25101000101,
                    'data': {'items': copy.deepcopy(self.budgets), 'books': self.all_books(),
                             'categories': copy.deepcopy(self.categories)},
                    'meta': self.meta()}
        if action == 'fullAudit':
            rows = [r for r in self.records if r['status'] in (0, 1)]
            return {'schemaVersion': 25101000101,
                    'data': {'books': self.all_books(), 'categories': copy.deepcopy(self.categories),
                             'accounts': [], 'tags': [], 'tagGroups': [], 'regularPlans': [],
                             'templates': [], 'budgets': copy.deepcopy(self.budgets), 'savings': [],
                             'currencyRates': None, 'records': copy.deepcopy(rows), 'total': len(rows)},
                    'meta': self.meta()}
        if action == 'writeContext':
            return {'schemaVersion': 25101000101,
                    'data': {'books': self.all_books(), 'categories': copy.deepcopy(self.categories),
                             'accounts': [], 'tags': [], 'tagGroups': [], 'savings': [],
                             'budgets': copy.deepcopy(self.budgets), 'currencyRates': None,
                             'latestAnchorsByAccount': {}},
                    'meta': self.meta()}
        raise AssertionError('Unexpected reader action: ' + action)


class BooksStatusTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='icost-books-status-')
        self.fixture = StatusFixture()
        self.directory = _Path(self.temp.name) / 'state'

    def tearDown(self):
        self.temp.cleanup()

    def cli(self, args):
        with redirect_stdout(io.StringIO()) as out:
            code = icost.main([*args, '--json'], reader=self.fixture.reader,
                              directory=self.directory)
        return code, json.loads(out.getvalue())

    def test_books_list_and_show_include_status_one_and_exclude_status_two(self):
        code, res = self.cli(['books', 'list'])
        self.assertEqual(code, 0, res)
        ids = [b['id'] for b in res['data']['items']]
        self.assertIn(BOOK_ZERO, ids)
        self.assertIn(BOOK_ONE, ids)
        self.assertNotIn(BOOK_DELETED, ids)
        self.assertNotIn(BOOK_ONE_ARCHIVED, ids)
        status_one = next(b for b in res['data']['items'] if b['id'] == BOOK_ONE)
        self.assertEqual(status_one['status'], 1)

        code, all_res = self.cli(['books', 'list', '--all'])
        self.assertEqual(code, 0, all_res)
        all_ids = [b['id'] for b in all_res['data']['items']]
        self.assertIn(BOOK_ONE_ARCHIVED, all_ids)
        self.assertNotIn(BOOK_DELETED, all_ids)

        for selector in (BOOK_ONE, 'One Book'):
            code, shown = self.cli(['books', 'show', selector])
            self.assertEqual(code, 0, shown)
            self.assertEqual((shown['data']['item']['id'], shown['data']['item']['status']), (BOOK_ONE, 1))

        code, deleted = self.cli(['books', 'show', BOOK_DELETED])
        self.assertEqual((code, deleted['code']), (1, 'NOT_FOUND'))
        code, deleted_by_name = self.cli(['books', 'show', 'Deleted Book'])
        self.assertEqual((code, deleted_by_name['code']), (1, 'NOT_FOUND'))

    def test_records_categories_and_budgets_work_for_status_one_book(self):
        code, recs = self.cli(['records', 'list', '--book', 'One Book', '--limit', '20'])
        self.assertEqual(code, 0, recs)
        self.assertEqual(recs['meta']['bookScope'], BOOK_ONE)
        self.assertEqual(sorted(r['id'] for r in recs['data']['items']),
                         ['R-ONE-STATUS-0', 'R-ONE-STATUS-1'])
        self.assertNotIn('R-ONE-DELETED', [r['id'] for r in recs['data']['items']])

        code, recs_by_id = self.cli(['records', 'list', '--book', BOOK_ONE, '--limit', '20'])
        self.assertEqual(code, 0, recs_by_id)
        self.assertEqual(recs_by_id['data']['total'], 2)

        code, cats = self.cli(['categories', 'list', '--book', 'One Book'])
        self.assertEqual(code, 0, cats)
        self.assertEqual(sorted(c['id'] for c in cats['data']['items']),
                         sorted([CAT_FOOD, CAT_TRAN, CAT_INC]))
        code, cats_default = self.cli(['categories', 'list', '--book', 'default'])
        self.assertEqual(code, 0, cats_default)
        self.assertEqual([c['id'] for c in cats_default['data']['items']], [CAT_GLOBAL])

        code, budgets = self.cli(['budget', 'list', '--book', 'One Book'])
        self.assertEqual(code, 0, budgets)
        self.assertEqual(budgets['data']['summary']['totalBudgets'], 1)
        self.assertEqual([b['id'] for b in budgets['data']['items']], ['BUDGET-ONE'])
        self.assertEqual(budgets['data']['items'][0]['book'], 'One Book')
        self.assertEqual(budgets['data']['summary']['activeBudgets'], 1)

        code, shown = self.cli(['budget', 'show', '--book', 'One Book', '--type', 'month',
                                '--year', '2026', '--month', '12'])
        self.assertEqual(code, 0, shown)
        self.assertEqual(shown['data']['item']['id'], 'BUDGET-ONE')

        code, shown_by_id = self.cli(['budget', 'show', 'BUDGET-ONE-DELETED'])
        self.assertEqual(code, 0, shown_by_id)
        self.assertEqual(shown_by_id['data']['item']['status'], 2)

    def test_active_helpers_accept_both_status_values_and_reject_status_two(self):
        books = self.fixture.all_books()
        self.assertEqual([b['id'] for b in active_books(books)], ['default', BOOK_ZERO, BOOK_ONE])
        self.assertEqual(resolve_book_ref(active_books(books), 'One Book')['id'], BOOK_ONE)
        with self.assertRaises(IcostError) as raised:
            resolve_book_ref(active_books(books), 'Deleted Book')
        self.assertEqual(raised.exception.code, 'NOT_FOUND')

        cats = self.fixture.categories
        self.assertEqual(
            [c['id'] for c in categories_for_book(cats, BOOK_ONE, record_type=0, active_only=True)],
            [CAT_FOOD, CAT_TRAN])
        self.assertEqual(
            [c['id'] for c in categories_for_book(cats, BOOK_ONE, record_type=1, active_only=True)],
            [CAT_INC])
        self.assertEqual(
            [c['id'] for c in categories_for_book(cats, 'default', record_type=0, active_only=True)],
            [CAT_GLOBAL])
        active_ids = {c['id'] for c in active_categories(cats)}
        self.assertTrue({CAT_FOOD, CAT_TRAN, CAT_INC, CAT_ZERO_BOOK, CAT_GLOBAL} <= active_ids)
        self.assertFalse({CAT_DELETED_STATUS, CAT_DELETED_FLAG, CAT_ARCHIVED} & active_ids)

    def test_book_write_plans_accept_status_one_in_locks_and_readback(self):
        book_one = self.fixture.books[1]
        book_zero = self.fixture.books[0]
        ctx = {'books': [self.fixture.default_book, book_zero, book_one]}

        plan = icost_books.plan_rename(SimpleNamespace(book='One Book', name='One Book Renamed'), ctx)
        self.assertEqual(plan['expectFields']['status'], 1)
        after = dict(book_one)
        after.update(title='One Book Renamed', status=1, archived=False, syncStatus=0,
                     modifyTp=plan['after']['modifyTp'])
        ok, _, diffs = icost_books.verify(plan, {'book': after})
        self.assertTrue(ok, diffs)
        ok_wrong_status, _, diffs_wrong = icost_books.verify(plan, {'book': {**after, 'status': 0}})
        self.assertFalse(ok_wrong_status)
        self.assertTrue(any(d['field'] == 'status' for d in diffs_wrong))

        archived_plan = icost_books.plan_archive(SimpleNamespace(book='One Book'), ctx, archive=True)
        self.assertEqual(archived_plan['expectFields']['status'], 1)
        archived_after = dict(book_one, archived=True, syncStatus=0, modifyTp=archived_plan['after']['modifyTp'])
        ok, _, diffs = icost_books.verify(archived_plan, {'book': archived_after})
        self.assertTrue(ok, diffs)

        archived_ctx = {'books': [self.fixture.default_book, book_zero,
                                  make_book(BOOK_ONE_ARCHIVED, 'One Archived Book', status=1, archived=True)]}
        unarchive_plan = icost_books.plan_archive(SimpleNamespace(book='One Archived Book'),
                                                  archived_ctx, archive=False)
        self.assertEqual(unarchive_plan['expectFields']['status'], 1)
        unarchived_after = make_book(BOOK_ONE_ARCHIVED, 'One Archived Book', status=1, archived=False)
        unarchived_after.update(syncStatus=0, modifyTp=unarchive_plan['after']['modifyTp'])
        ok, _, diffs = icost_books.verify(unarchive_plan, {'book': unarchived_after})
        self.assertTrue(ok, diffs)

        with self.assertRaises(IcostError) as duplicate:
            icost_books.plan_create(SimpleNamespace(name='One Book', no_seed_categories=True), ctx)
        self.assertEqual(duplicate.exception.code, 'BOOK_NAME_DUPLICATE')

        created = icost_books.plan_create(
            SimpleNamespace(name='Brand New Book', no_seed_categories=True), ctx)
        self.assertEqual(created['expectFields']['status'], 0)

    def test_other_models_keep_both_active_statuses_and_exclude_two(self):
        groups = [
            {'id': 'G0', 'title': 'Group Zero', 'status': 0},
            {'id': 'G1', 'title': 'Group One', 'status': 1},
            {'id': 'G2', 'title': 'Group Deleted', 'status': 2},
        ]
        self.assertEqual(icost_accounts.resolve_asset_group(groups, 'Group Zero')['id'], 'G0')
        self.assertEqual(icost_accounts.resolve_asset_group(groups, 'Group One')['id'], 'G1')
        with self.assertRaises(IcostError) as inactive:
            icost_accounts.resolve_asset_group(groups, 'Group Deleted')
        self.assertEqual(inactive.exception.code, 'GROUP_NOT_ACTIVE')

        categories = [
            make_category('C-STATUS-1', 'StatusOne', BOOK_ONE, status=1),
            make_category('C-STATUS-2', 'StatusTwo', BOOK_ONE, status=2),
        ]
        self.assertEqual(
            icost_installment._resolve_installment_category(categories, 'StatusOne', book_id=BOOK_ONE)['id'],
            'C-STATUS-1')
        with self.assertRaises(IcostError):
            icost_installment._resolve_installment_category(categories, 'StatusTwo', book_id=BOOK_ONE)

        budgets = [
            make_budget('B-0', BOOK_ONE, status=0),
            make_budget('B-1', BOOK_ONE, status=1),
            make_budget('B-2', BOOK_ONE, status=2),
        ]
        budget_data = {'items': budgets, 'books': self.fixture.all_books(),
                       'categories': self.fixture.categories}
        listed = icost_budget.format_budget_list(budget_data, book=BOOK_ONE)
        self.assertEqual(sorted(b['id'] for b in listed['items']), ['B-0', 'B-1'])
        self.assertEqual(listed['summary']['activeBudgets'], 2)
        deleted_only = {'items': [budgets[2]], 'books': self.fixture.all_books(),
                        'categories': self.fixture.categories}
        with self.assertRaises(IcostError):
            icost_budget.format_budget_show(deleted_only, book=BOOK_ONE, period_type='month',
                                            year=2026, month=12)

        templates = [
            {'id': 'T-0', 'templateName': 'T0', 'type': 0, 'status': 0, 'isHidden': False, 'sourceType': 0},
            {'id': 'T-1', 'templateName': 'T1', 'type': 0, 'status': 1, 'isHidden': False, 'sourceType': 0},
            {'id': 'T-2', 'templateName': 'T2', 'type': 0, 'status': 2, 'isHidden': False, 'sourceType': 0},
        ]
        template_data = {'items': templates, 'books': self.fixture.all_books(),
                         'categories': self.fixture.categories, 'accounts': []}
        self.assertEqual(sorted(t['id'] for t in icost_template.format_template_list(template_data)['items']),
                         ['T-0', 'T-1'])

        plans = [
            {'id': 'P-1', 'name': 'P1', 'isInstallment': False, 'status': 1},
            {'id': 'P-2', 'name': 'P2', 'isInstallment': False, 'status': 2},
        ]
        self.assertEqual(icost_regular._resolve_plan(plans, 'P1', is_installment=False)['id'], 'P-1')
        with self.assertRaises(IcostError):
            icost_regular._resolve_plan(plans, 'P2', is_installment=False)
        self.assertEqual(icost_regular._recurring_status(plans[0]), 'active')
        self.assertEqual(icost_regular._recurring_status(plans[1]), 'deleted')

        savings = [
            {'id': 'S-0', 'planName': 'S0', 'status': 0, 'planType': 0, 'currency': 'CNY'},
            {'id': 'S-1', 'planName': 'S1', 'status': 1, 'planType': 0, 'currency': 'CNY'},
            {'id': 'S-2', 'planName': 'S2', 'status': 2, 'planType': 0, 'currency': 'CNY'},
        ]
        self.assertEqual(sorted(s['id'] for s in icost_saving.format_savings_list({'items': savings})['items']),
                         ['S-0', 'S-1'])
        self.assertEqual(icost_saving.resolve_saving(savings, 'S1')['id'], 'S-1')
        with self.assertRaises(IcostError):
            icost_saving.resolve_saving(savings, 'S2')


if __name__ == '__main__':
    unittest.main()
