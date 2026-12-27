"""Budget management (ICBudgetModel) read-only views and guarded writes (v0.9).

Verified against iCost 4.7.0 (schema 25101000101, Realm format 23) and live ICBudgetModel rows:
  * `budgetType`: 0 = month, 1 = year, 2 = week
  * `status`: 1 = active, 2 = soft-deleted
  * `mutipleBookPkey`: target book pKey (or null for legacy global/default book)
  * `budget`: decimal string (total budget; "" or null when unset)
  * `categoryBudgets`: JSON dict `{categoryId: decimalString}`
  * `noCountCategory`: JSON list `[categoryId, ...]`
  * `isDefault`: bool (at most one active default per (mutipleBookPkey, budgetType))
  * Invariant enforced by iCost: total budget >= sum of top-level included category budgets.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import json
import re

from icost_reader import IcostError
from icost_realm import (_decimal_or_none, _plan_hash, fixed_amount, tx_create, tx_update)
from icost_reconcile import _quantize
from icost_reimburse import _deterministic_pkey
from icost_requests import (TIMEZONE, active_books, active_categories, categories_for_book,
                            is_default_book, resolve, resolve_book_ref)
import icost_realm as _realm_module


def now_ms():
    return _realm_module.now_ms()


KINDS = ('budget-set', 'budget-delete')
PERIOD_TO_TYPE = {'month': 0, 'year': 1, 'week': 2}
TYPE_TO_PERIOD = {0: 'month', 1: 'year', 2: 'week'}


def _parse_category_budgets(raw: str | None) -> dict[str, str]:
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(k): ('' if v is None else str(v)) for k, v in parsed.items()}


def _parse_no_count_categories(raw: str | None) -> list[str]:
    if not raw or not isinstance(raw, str):
        return []
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(parsed, list):
        return []
    return [str(x) for x in parsed if isinstance(x, str) and x]


def _serialize_category_budgets(mapping: dict[str, str]) -> str | None:
    if not mapping:
        return None
    return json.dumps(mapping, ensure_ascii=False, sort_keys=True)


def _serialize_no_count(items: list[str]) -> str | None:
    if not items:
        return None
    return json.dumps(items, ensure_ascii=False)


def _project_budget(row: dict, books_by_id: dict, categories_by_id: dict) -> dict:
    bid = row.get('bookId') or None
    book = books_by_id.get(bid) if bid else None
    cur = (book or {}).get('currency') or 'CNY'
    btype = row.get('budgetType')
    period = TYPE_TO_PERIOD.get(btype, f'unknown({btype})')
    cat_map = _parse_category_budgets(row.get('categoryBudgets'))
    no_count = _parse_no_count_categories(row.get('noCountCategory'))
    no_count_set = set(no_count)

    cat_items = []
    top_sum = Decimal(0)
    for cid, amt_str in sorted(cat_map.items()):
        cat = categories_by_id.get(cid)
        amt_dec = _decimal_or_none(amt_str)
        level = cat.get('level') if cat else None
        if amt_dec is not None and cid not in no_count_set and (level in (0, None)):
            top_sum += amt_dec
        cat_items.append({
            'categoryId': cid,
            'category': (cat or {}).get('title'),
            'level': level,
            'parentId': (cat or {}).get('parentId'),
            'amount': amt_str,
            'excluded': cid in no_count_set,
        })

    no_count_items = [
        {'categoryId': cid, 'category': (categories_by_id.get(cid) or {}).get('title')}
        for cid in no_count
    ]
    total_str = row.get('budget')
    total_dec = _decimal_or_none(total_str)
    if btype == 0:
        period_key = f'{row.get("year"):04d}-{row.get("month"):02d}'
    elif btype == 1:
        period_key = f'{row.get("year"):04d}'
    elif btype == 2:
        period_key = f'{row.get("yearForWeekOfYear"):04d}-W{row.get("weekOfYear"):02d}'
    else:
        period_key = str(row.get('year'))

    default_book_title = next((b.get('title') for b in books_by_id.values() if is_default_book(b)), None)
    return {
        'id': row.get('id'),
        'bookId': bid,
        'book': (book or {}).get('title') if bid else default_book_title,
        'currency': cur,
        'budgetType': btype,
        'periodType': period,
        'periodKey': period_key,
        'year': row.get('year'),
        'month': row.get('month'),
        'yearForWeekOfYear': row.get('yearForWeekOfYear'),
        'weekOfYear': row.get('weekOfYear'),
        'totalBudget': total_str if total_str not in (None, '') else None,
        'topLevelCategorySum': _quantize(top_sum, cur),
        'isDefault': bool(row.get('isDefault')),
        'categoryBudgets': cat_items,
        'rawCategoryBudgets': cat_map,
        'noCountCategories': no_count_items,
        'rawNoCountCategories': no_count,
        'status': row.get('status'),
        'syncStatus': row.get('syncStatus'),
        'modifyTp': row.get('modifyTp'),
        'timestamp': row.get('timestamp'),
    }


def _period_fields(period_type: str, year: int | None, month: int | None, week: int | None) -> dict:
    now_local = dt.datetime.fromtimestamp(now_ms() / 1000, TIMEZONE).date()
    btype = PERIOD_TO_TYPE[period_type]
    y = year if year is not None else now_local.year
    if not 2000 <= y <= 2100:
        raise IcostError('INVALID_DATE', 'year must be between 2000 and 2100')

    if btype == 0:
        m = month if month is not None else now_local.month
        if not 1 <= m <= 12:
            raise IcostError('INVALID_DATE', 'month must be between 1 and 12')
        if week is not None:
            raise IcostError('INVALID_ARGUMENTS', '--week only applies to --type week')
        d = dt.date(y, m, 1)
        iso_y, iso_w, _ = d.isocalendar()
        return {'budgetType': 0, 'year': y, 'month': m, 'yearForWeekOfYear': iso_y, 'weekOfYear': iso_w}

    if btype == 1:
        if month is not None or week is not None:
            raise IcostError('INVALID_ARGUMENTS', '--month and --week do not apply to --type year')
        d = dt.date(y, 1, 1)
        iso_y, iso_w, _ = d.isocalendar()
        return {'budgetType': 1, 'year': y, 'month': 1, 'yearForWeekOfYear': iso_y, 'weekOfYear': iso_w}

    # week
    if month is not None:
        raise IcostError('INVALID_ARGUMENTS', '--month does not apply to --type week; pass --year and --week')
    w = week if week is not None else now_local.isocalendar()[1]
    if not 1 <= w <= 53:
        raise IcostError('INVALID_DATE', 'week must be between 1 and 53')
    try:
        d = dt.date.fromisocalendar(y, w, 1)
    except ValueError as error:
        raise IcostError('INVALID_DATE', f'Invalid ISO week {y}-W{w:02d}') from error
    return {'budgetType': 2, 'year': d.year, 'month': d.month, 'yearForWeekOfYear': y, 'weekOfYear': w}


def _matches_period(row: dict, book_id: str | None, period: dict) -> bool:
    if (row.get('bookId') or None) != (book_id or None):
        return False
    if row.get('budgetType') != period['budgetType']:
        return False
    bt = period['budgetType']
    if bt == 0:
        return row.get('year') == period['year'] and row.get('month') == period['month']
    if bt == 1:
        return row.get('year') == period['year']
    return row.get('yearForWeekOfYear') == period['yearForWeekOfYear'] and row.get('weekOfYear') == period['weekOfYear']


# --------------------------------------------------------------------------- read-only: list / show

def format_budget_list(data: dict, *, book: str | None = None, period_type: str = 'all',
                       year: int | None = None, month: int | None = None,
                       include_deleted: bool = False) -> dict:
    if period_type not in ('all', 'month', 'year', 'week'):
        raise IcostError('INVALID_ARGUMENTS', f'Unsupported budget period type: {period_type}')
    books = data.get('books', [])
    books_by_id = {b['id']: b for b in books}
    categories_by_id = {c['id']: c for c in data.get('categories', [])}
    has_book_filter = book is not None
    selected_book = resolve_book_ref(active_books(books), book) if has_book_filter else None
    book_id = (None if is_default_book(selected_book) else selected_book['id']) if selected_book else None

    rows = data.get('items', [])
    out = []
    for row in rows:
        if not include_deleted and row.get('status') == 2:
            continue
        if has_book_filter and (row.get('bookId') or None) != book_id:
            continue
        if period_type != 'all' and row.get('budgetType') != PERIOD_TO_TYPE[period_type]:
            continue
        if year is not None and row.get('year') != year and row.get('yearForWeekOfYear') != year:
            continue
        if month is not None and row.get('month') != month:
            continue
        out.append(_project_budget(row, books_by_id, categories_by_id))

    out.sort(key=lambda b: (-(b.get('year') or 0), -(b.get('month') or 0), -(b.get('weekOfYear') or 0),
                            b.get('budgetType') or 0, b.get('id') or ''))
    return {
        'readOnly': True,
        'summary': {
            'totalBudgets': len(out),
            'activeBudgets': sum(1 for b in out if b['status'] != 2),
            'defaultBudgets': sum(1 for b in out if b['status'] != 2 and b['isDefault']),
        },
        'items': out,
    }


def format_budget_show(data: dict, target: str | None = None, *, book: str | None = None,
                       period_type: str = 'month', year: int | None = None,
                       month: int | None = None, week: int | None = None) -> dict:
    books = data.get('books', [])
    books_by_id = {b['id']: b for b in books}
    categories_by_id = {c['id']: c for c in data.get('categories', [])}
    rows = data.get('items', [])

    if target:
        hit = next((r for r in rows if r.get('id') == target.strip()), None)
        if hit is None:
            raise IcostError('BUDGET_NOT_FOUND', f'No budget exists with ID {target!r}')
        return {'readOnly': True, 'item': _project_budget(hit, books_by_id, categories_by_id)}

    if not book:
        raise IcostError('INVALID_ARGUMENTS', 'Provide a budget ID or --book with period flags')
    book_obj = resolve_book_ref(active_books(books), book)
    target_book_id = None if is_default_book(book_obj) else book_obj['id']
    period = _period_fields(period_type, year, month, week)
    matches = [r for r in rows if r.get('status') != 2 and _matches_period(r, target_book_id, period)]
    if not matches:
        raise IcostError('BUDGET_NOT_FOUND', 'No active budget matches that book and period')
    matches.sort(key=lambda r: (r.get('timestamp') or 0, r.get('id') or ''))
    return {'readOnly': True, 'item': _project_budget(matches[-1], books_by_id, categories_by_id)}


# --------------------------------------------------------------------------- context

def load_context(kind, options, reader, realm_path):
    from icost_realm import capture
    req = {'action': 'writeContext', 'includeBudgets': True}
    if kind == 'budget-delete' and getattr(options, 'target', None):
        req['budgetId'] = options.target.strip()
    return capture(req, reader, realm_path)


# --------------------------------------------------------------------------- write: set / delete

def _parse_cat_assignment(raw: str) -> tuple[str, str]:
    if not isinstance(raw, str) or '=' not in raw:
        raise IcostError('INVALID_ARGUMENTS', f'Expected CATEGORY=AMOUNT for --category; got {raw!r}')
    cat_sel, amt_str = raw.split('=', 1)
    cat_sel = cat_sel.strip()
    amt_str = amt_str.strip()
    if not cat_sel or not amt_str:
        raise IcostError('INVALID_ARGUMENTS', f'Expected non-empty CATEGORY=AMOUNT; got {raw!r}')
    return cat_sel, amt_str


def _resolve_book_expense_category(categories: list[dict], book_id: str | None, selector: str) -> dict:
    candidates = categories_for_book(categories, book_id, record_type=0, active_only=True)
    return resolve(candidates, selector)


def plan_set(options, ctx):
    books = ctx.get('books', [])
    book = resolve_book_ref(active_books(books), options.book)
    target_book_id = None if is_default_book(book) else book['id']
    cur = book.get('currency') or 'CNY'

    period_type = getattr(options, 'period_type', 'month') or 'month'
    period = _period_fields(
        period_type,
        getattr(options, 'year', None),
        getattr(options, 'month', None),
        getattr(options, 'week', None),
    )

    has_total = getattr(options, 'total', None) is not None
    cat_assigns = getattr(options, 'category', None) or []
    remove_cats = getattr(options, 'remove_category', None) or []
    exclude_cats = getattr(options, 'exclude_category', None) or []
    include_cats = getattr(options, 'include_category', None) or []
    set_default = bool(getattr(options, 'default', False))
    clear_default = bool(getattr(options, 'no_default', False))

    if not any([has_total, cat_assigns, remove_cats, exclude_cats, include_cats, set_default, clear_default]):
        raise IcostError('INVALID_ARGUMENTS', 'budget set needs at least one value (--total, --category, --exclude-category, --default, etc.)')
    if set_default and clear_default:
        raise IcostError('INVALID_ARGUMENTS', '--default and --no-default are mutually exclusive')

    all_budgets = ctx.get('budgets') or []
    active_budgets = [b for b in all_budgets if b.get('status') != 2]
    matching = [b for b in active_budgets if _matches_period(b, target_book_id, period)]
    matching.sort(key=lambda b: (b.get('timestamp') or 0, b.get('id') or ''))
    existing = matching[-1] if matching else None

    categories = ctx.get('categories', [])
    categories_by_id = {c['id']: c for c in categories}
    books_by_id = {b['id']: b for b in books}

    cat_map = _parse_category_budgets(existing.get('categoryBudgets')) if existing else {}
    no_count = _parse_no_count_categories(existing.get('noCountCategory')) if existing else []

    for raw in cat_assigns:
        sel, amt_raw = _parse_cat_assignment(raw)
        cat = _resolve_book_expense_category(categories, target_book_id, sel)
        amt_text, _ = fixed_amount(amt_raw, cur, allow_zero=True)
        cat_map[cat['id']] = amt_text

    for sel in remove_cats:
        cat = _resolve_book_expense_category(categories, target_book_id, sel)
        cat_map.pop(cat['id'], None)

    for sel in exclude_cats:
        cat = _resolve_book_expense_category(categories, target_book_id, sel)
        if cat['id'] not in no_count:
            no_count.append(cat['id'])

    for sel in include_cats:
        cat = _resolve_book_expense_category(categories, target_book_id, sel)
        if cat['id'] in no_count:
            no_count.remove(cat['id'])

    no_count_set = set(no_count)
    # Sum top-level included category budgets; also check child sums <= parent if parent set.
    top_sum = Decimal(0)
    child_sums: dict[str, Decimal] = {}
    for cid, amt_str in cat_map.items():
        if cid in no_count_set:
            continue
        amt_dec = _decimal_or_none(amt_str)
        if amt_dec is None:
            continue
        cat = categories_by_id.get(cid)
        if cat and cat.get('level') == 1 and cat.get('parentId'):
            pid = cat['parentId']
            child_sums[pid] = child_sums.get(pid, Decimal(0)) + amt_dec
        else:
            top_sum += amt_dec

    for pid, csum in child_sums.items():
        parent_raw = cat_map.get(pid)
        parent_dec = _decimal_or_none(parent_raw)
        if parent_dec is not None and parent_dec < csum:
            pname = (categories_by_id.get(pid) or {}).get('title') or pid
            raise IcostError('BUDGET_AMOUNT_CONFLICT',
                             f'Parent category {pname!r} budget {parent_raw} cannot be less than child sum {_quantize(csum, cur)}')

    warnings = []
    if has_total:
        total_text, total_dec = fixed_amount(options.total, cur, allow_zero=True)
        if total_dec < top_sum:
            raise IcostError('BUDGET_AMOUNT_CONFLICT',
                             f'Total budget {total_text} cannot be less than top-level category sum {_quantize(top_sum, cur)}')
        new_budget_str = total_text
    else:
        existing_total_str = existing.get('budget') if existing else None
        existing_total_dec = _decimal_or_none(existing_total_str)
        if existing_total_dec is not None:
            if existing_total_dec < top_sum:
                raise IcostError('BUDGET_AMOUNT_CONFLICT',
                                 f'Existing total budget {existing_total_str} is smaller than new category sum {_quantize(top_sum, cur)}; pass --total')
            new_budget_str = existing_total_str
        elif top_sum > 0:
            new_budget_str = _quantize(top_sum, cur)
            warnings.append(f'No --total specified; defaulted total budget to top-level category sum {new_budget_str}')
        else:
            new_budget_str = ''

    if set_default:
        new_is_default = True
    elif clear_default:
        new_is_default = False
    else:
        new_is_default = bool(existing.get('isDefault')) if existing else False

    new_cat_json = _serialize_category_budgets(cat_map)
    new_nc_json = _serialize_no_count(no_count)

    now = now_ms()
    ops = []
    changes = []

    if set_default:
        for other in active_budgets:
            if (existing and other['id'] == existing['id']):
                continue
            if (other.get('bookId') or None) == target_book_id and other.get('budgetType') == period['budgetType'] and other.get('isDefault'):
                ops.append(tx_update('ICBudgetModel', other['id'],
                                     {'isDefault': True, 'modifyTp': other.get('modifyTp')},
                                     {'isDefault': False, 'modifyTp': now, 'syncStatus': 0}))
                changes.append({'field': f'otherDefault:{other["id"]}:isDefault', 'from': True, 'to': False})

    if existing is None:
        used_budget_pkeys = {b['id'] for b in all_budgets if b.get('id')}
        budget_seed = {
            'bookId': target_book_id, 'period': period, 'total': new_budget_str,
            'catMap': cat_map, 'noCount': no_count, 'isDefault': new_is_default,
        }
        attempt = 0
        while True:
            cur_seed = budget_seed if attempt == 0 else {**budget_seed, 'attempt': attempt}
            budget_pk = _deterministic_pkey('budget-create', cur_seed)
            if budget_pk not in used_budget_pkeys:
                break
            attempt += 1
        fields = {
            'modifyTp': now, 'syncStatus': 0, 'status': 1, 'timestamp': now,
            'budgetType': period['budgetType'], 'year': period['year'], 'month': period['month'],
            'yearForWeekOfYear': period['yearForWeekOfYear'], 'weekOfYear': period['weekOfYear'],
            'budget': new_budget_str, 'isDefault': new_is_default, 'mutipleBookPkey': target_book_id,
            'categoryBudgets': new_cat_json, 'noCountCategory': new_nc_json,
        }
        ops.append(tx_create('ICBudgetModel', budget_pk, fields))
        before = None
        after_row = {'id': budget_pk, 'bookId': target_book_id, **fields}
        after_proj = _project_budget(after_row, books_by_id, categories_by_id)
        changes.append({'field': 'budgetRecord', 'from': None, 'to': budget_pk})
        mode = 'create'
    else:
        budget_pk = existing['id']
        sets = {}
        if (existing.get('budget') or '') != (new_budget_str or ''):
            sets['budget'] = new_budget_str
            changes.append({'field': 'totalBudget', 'from': existing.get('budget'), 'to': new_budget_str})
        if (existing.get('categoryBudgets') or None) != (new_cat_json or None):
            sets['categoryBudgets'] = new_cat_json
            changes.append({'field': 'categoryBudgets', 'from': _parse_category_budgets(existing.get('categoryBudgets')), 'to': cat_map})
        if (existing.get('noCountCategory') or None) != (new_nc_json or None):
            sets['noCountCategory'] = new_nc_json
            changes.append({'field': 'noCountCategory', 'from': _parse_no_count_categories(existing.get('noCountCategory')), 'to': no_count})
        if bool(existing.get('isDefault')) != new_is_default:
            sets['isDefault'] = new_is_default
            changes.append({'field': 'isDefault', 'from': bool(existing.get('isDefault')), 'to': new_is_default})
        if not sets and not ops:
            raise IcostError('NO_CHANGE', 'Nothing would change: budget already matches requested values')
        sets['modifyTp'] = now
        sets['syncStatus'] = 0
        sets['timestamp'] = now
        expect = {
            'budget': existing.get('budget'),
            'categoryBudgets': existing.get('categoryBudgets'),
            'noCountCategory': existing.get('noCountCategory'),
            'isDefault': bool(existing.get('isDefault')),
            'status': existing.get('status'),
            'modifyTp': existing.get('modifyTp'),
        }
        ops.append(tx_update('ICBudgetModel', budget_pk, expect, sets))
        before = _project_budget(existing, books_by_id, categories_by_id)
        after_row = dict(existing)
        after_row.update({
            'budget': new_budget_str, 'categoryBudgets': new_cat_json,
            'noCountCategory': new_nc_json, 'isDefault': new_is_default,
            'modifyTp': now, 'syncStatus': 0, 'timestamp': now,
        })
        after_proj = _project_budget(after_row, books_by_id, categories_by_id)
        mode = 'edit'

    warnings.append('Budget changes write ICBudgetModel (status=1, syncStatus=0) in one tx; verify display on iCost relaunch')
    payload = {
        'kind': 'budget-set', 'targetId': budget_pk, 'mode': mode,
        'bookId': book['id'], 'period': period,
        'before': ({'budget': existing.get('budget'), 'categoryBudgets': existing.get('categoryBudgets'),
                    'noCountCategory': existing.get('noCountCategory'), 'isDefault': bool(existing.get('isDefault')),
                    'modifyTp': existing.get('modifyTp')} if existing else None),
        'after': {'budget': new_budget_str, 'categoryBudgets': new_cat_json,
                  'noCountCategory': new_nc_json, 'isDefault': new_is_default},
    }
    return {
        'kind': 'budget-set', 'targetId': budget_pk,
        'target': {'type': 'budget', 'id': budget_pk, 'bookId': book['id']},
        'planHash': _plan_hash(payload),
        'before': before, 'after': after_proj, 'changes': changes, 'warnings': warnings,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'budgetId': budget_pk},
        'expectBudgetId': budget_pk,
        'expectFields': {
            'budget': new_budget_str, 'categoryBudgets': new_cat_json,
            'noCountCategory': new_nc_json, 'isDefault': new_is_default,
            'status': 1 if existing is None else existing.get('status'), 'syncStatus': 0,
        },
    }


def plan_delete(options, ctx):
    books = ctx.get('books', [])
    books_by_id = {b['id']: b for b in books}
    categories_by_id = {c['id']: c for c in ctx.get('categories', [])}
    all_budgets = ctx.get('budgets') or []

    target = getattr(options, 'target', None)
    if target:
        row = next((b for b in all_budgets if b.get('id') == target.strip()), None)
        if row is None:
            raise IcostError('BUDGET_NOT_FOUND', f'No budget exists with ID {target!r}')
    else:
        if not getattr(options, 'book', None):
            raise IcostError('INVALID_ARGUMENTS', 'Provide a budget ID or --book with period flags')
        book = resolve_book_ref(active_books(books), options.book)
        target_book_id = None if is_default_book(book) else book['id']
        period = _period_fields(
            getattr(options, 'period_type', 'month') or 'month',
            getattr(options, 'year', None),
            getattr(options, 'month', None),
            getattr(options, 'week', None),
        )
        matches = [b for b in all_budgets if b.get('status') != 2 and _matches_period(b, target_book_id, period)]
        if not matches:
            raise IcostError('BUDGET_NOT_FOUND', 'No active budget matches that book and period')
        matches.sort(key=lambda b: (b.get('timestamp') or 0, b.get('id') or ''))
        row = matches[-1]

    if row.get('status') == 2:
        raise IcostError('BUDGET_NOT_ACTIVE', 'Budget is already deleted')

    now = now_ms()
    expect = {
        'status': row.get('status'), 'modifyTp': row.get('modifyTp'), 'syncStatus': row.get('syncStatus'),
    }
    ops = [tx_update('ICBudgetModel', row['id'], expect, {'status': 2, 'syncStatus': 0, 'modifyTp': now})]
    before = _project_budget(row, books_by_id, categories_by_id)
    after = dict(before)
    after['status'] = 2
    after['syncStatus'] = 0
    after['modifyTp'] = now

    payload = {'kind': 'budget-delete', 'targetId': row['id'], 'before': before, 'after': {'status': 2}}
    return {
        'kind': 'budget-delete', 'targetId': row['id'],
        'target': {'type': 'budget', 'id': row['id']},
        'planHash': _plan_hash(payload),
        'before': before, 'after': after,
        'changes': [{'field': 'status', 'from': row.get('status'), 'to': 2}],
        'warnings': ['Soft delete sets status=2, syncStatus=0 on ICBudgetModel'],
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'budgetId': row['id']},
        'expectBudgetId': row['id'],
        'expectFields': {'status': 2, 'syncStatus': 0},
    }


def plan(kind, options, ctx):
    if kind == 'budget-set':
        return plan_set(options, ctx)
    if kind == 'budget-delete':
        return plan_delete(options, ctx)
    raise IcostError('INTERNAL_ERROR', f'Unknown budget kind {kind}')


def verify(plan_obj, data):
    bid = plan_obj['expectBudgetId']
    item = data.get('budget') or next((b for b in (data.get('budgets') or []) if b.get('id') == bid), None)
    diffs = []
    if item is None:
        diffs.append({'field': 'budget', 'expected': bid, 'actual': None})
        return False, {'budget': None}, diffs
    for field, exp in plan_obj['expectFields'].items():
        got = item.get(field)
        if field in ('budget', 'categoryBudgets', 'noCountCategory'):
            if (got or None) != (exp or None):
                diffs.append({'field': field, 'expected': exp, 'actual': got})
        elif got != exp:
            diffs.append({'field': field, 'expected': exp, 'actual': got})
    return not diffs, {'budget': item}, diffs
