"""Recurring accounting & installment plans (`PSRegularAccountingModel`, 56 fields) (v1.0–v1.1).

Verified against iCost 4.7.0 (schema 25101000101, Realm format 23, ARM64 disassembly of
`ICRegularAccountingEditViewController`, `PSRegularAccountingHelper`,
`PSRegularAccountingModel`, and `ICInstallmentEditViewController`):
  * Ordinary recurring (`isInstallment=false`):
      - `repeatType`: 0=daily, 1=weekly, 2=monthly (note: `handleRegularAction` only
        dispatches repeatType 0/1/2; yearly is not executed in `handleRegularAction`).
      - `repeatDays`: NSKeyedArchiver binary plist array of 0-based ints
        (weekly: 0=Sun..6=Sat; monthly: 0..30 for day 1..31).
      - `type`: 0=expense, 1=income, 3=transfer (`accountID`=from, `toAccountID`=to).
      - Full-auto guarded CRUD: `recurring list/show/create/edit/pause/resume/archive/
        unarchive/delete` (single Realm tx, default dry-run, `--confirm`, full backup,
        fresh readback).
  * Installment plans (`isInstallment=true`):
      - `installment list` & `installment show` (expands `installmentPrices`,
        `interestPrices`, `handledCount`/`maxCount`, `quotaRecoveredAmount`, and linked
        `ICRecordModel` `_principal_N` / `_interest_N` / `transferType=5,6` creation rows).
      - Full-auto guarded writes (`installment create/edit/archive/unarchive/delete`)
        added in v1.1 via `icost_installment.py`.
"""
from __future__ import annotations

import base64
import datetime as dt
from decimal import Decimal
import json
import plistlib
import re

from icost_currencies import currency_code
from icost_reader import IcostError
from icost_realm import (_parse_date, _plan_hash, _resolve_edit_tag,
                         REMARK_SYMBOLS, fixed_amount, tx_create, tx_update)
from icost_reimburse import _deterministic_pkey
from icost_requests import (MAX_RECORD_TAGS, TIMEZONE, active_books, active_categories,
                            categories_for_book, is_default_book, resolve,
                            resolve_book_ref, same_book_id)
import icost_realm as _realm_module


def now_ms():
    return _realm_module.now_ms()


UUID_RE = re.compile(r'^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$')
KINDS = (
    'recurring-create', 'recurring-edit', 'recurring-pause', 'recurring-resume',
    'recurring-archive', 'recurring-unarchive', 'recurring-delete',
)
DEFAULT_FAR_END_MS = 64092211200000.0  # 4000-01-01 in iCost PSRegularAccountingModel
WEEKDAY_NAMES = ('sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat')
WEEKDAY_ALIASES = {
    '0': 0, 'sun': 0, 'sunday': 0,
    '1': 1, 'mon': 1, 'monday': 1,
    '2': 2, 'tue': 2, 'tuesday': 2,
    '3': 3, 'wed': 3, 'wednesday': 3,
    '4': 4, 'thu': 4, 'thursday': 4,
    '5': 5, 'fri': 5, 'friday': 5,
    '6': 6, 'sat': 6, 'saturday': 6,
}


# --------------------------------------------------------------------------- repeatDays NSKeyedArchiver codec

def decode_repeat_days(b64: str | None) -> list[int]:
    if not b64:
        return []
    try:
        raw = base64.b64decode(b64, validate=True)
        if not raw:
            return []
        pl = plistlib.loads(raw)
        if not isinstance(pl, dict) or pl.get('$archiver') != 'NSKeyedArchiver':
            return []
        objs = pl.get('$objects') or []
        root = objs[pl['$top']['root'].data]
        items = []
        for uid in root.get('NS.objects') or []:
            val = objs[uid.data]
            if isinstance(val, int):
                items.append(val)
        return sorted(set(items))
    except Exception:
        return []


def encode_repeat_days(values: list[int]) -> str | None:
    if not values:
        return None
    uniq = sorted(set(int(v) for v in values))
    objects = [
        '$null',
        {'NS.objects': [plistlib.UID(i + 2) for i in range(len(uniq))],
         '$class': plistlib.UID(len(uniq) + 2)},
        *uniq,
        {'$classname': 'NSMutableArray', '$classes': ['NSMutableArray', 'NSArray', 'NSObject']},
    ]
    pl = {
        '$version': 100000,
        '$archiver': 'NSKeyedArchiver',
        '$top': {'root': plistlib.UID(1)},
        '$objects': objects,
    }
    return base64.b64encode(plistlib.dumps(pl, fmt=plistlib.FMT_BINARY, sort_keys=False)).decode('ascii')


def _parse_days_arg(repeat_type: int, raw: str | None, start_dt: dt.datetime) -> list[int]:
    if repeat_type == 0:
        if raw:
            raise IcostError('INVALID_ARGUMENTS', '--days is not applicable to --repeat daily')
        return []
    if repeat_type == 1:
        if not raw:
            # Python weekday: Mon=0..Sun=6 -> iCost (Sun=0..Sat=6) = (weekday + 1) % 7
            return [(start_dt.weekday() + 1) % 7]
        out = []
        for tok in raw.split(','):
            t = tok.strip().lower()
            if t not in WEEKDAY_ALIASES:
                raise IcostError('INVALID_ARGUMENTS', f'Invalid weekday {tok!r}; use sun..sat or 0..6')
            out.append(WEEKDAY_ALIASES[t])
        return sorted(set(out))
    if repeat_type == 2:
        if not raw:
            return [start_dt.day - 1]
        out = []
        for tok in raw.split(','):
            t = tok.strip()
            if not re.fullmatch(r'\d+', t):
                raise IcostError('INVALID_ARGUMENTS', f'Invalid month day {tok!r}; use 1..31')
            d = int(t)
            if not 1 <= d <= 31:
                raise IcostError('INVALID_ARGUMENTS', f'Month day {d} out of range 1..31')
            out.append(d - 1)
        return sorted(set(out))
    raise IcostError('INVALID_ARGUMENTS', f'Unsupported repeatType: {repeat_type}')


def _compute_working_tp(repeat_type: int, start_ts: float, now_ts: float, repeat_days_0: list[int]) -> float:
    base_ts = max(start_ts, now_ts)
    if repeat_type == 0 or not repeat_days_0:
        return base_ts
    base_dt = dt.datetime.fromtimestamp(base_ts / 1000, TIMEZONE)
    start_dt = dt.datetime.fromtimestamp(start_ts / 1000, TIMEZONE)
    tod = start_dt.time()
    day_set = set(repeat_days_0)
    if repeat_type == 1:
        for offset in range(7):
            cand_date = (base_dt + dt.timedelta(days=offset)).date()
            wd = (cand_date.weekday() + 1) % 7
            if wd in day_set:
                cand_dt = dt.datetime.combine(cand_date, tod, TIMEZONE)
                return round(cand_dt.timestamp() * 1000, 3)
        return base_ts
    if repeat_type == 2:
        import calendar
        for offset in range(60):
            cand_date = (base_dt + dt.timedelta(days=offset)).date()
            last_day = calendar.monthrange(cand_date.year, cand_date.month)[1]
            matches = (cand_date.day - 1) in day_set
            if not matches and 30 in day_set and cand_date.day == last_day:
                matches = True
            if matches:
                cand_dt = dt.datetime.combine(cand_date, tod, TIMEZONE)
                return round(cand_dt.timestamp() * 1000, 3)
        return base_ts
    return base_ts


def _format_days_human(repeat_type: int, days_0: list[int]) -> list:
    if repeat_type == 1:
        return [WEEKDAY_NAMES[d] for d in days_0 if 0 <= d <= 6]
    if repeat_type == 2:
        return [d + 1 for d in days_0 if 0 <= d <= 30]
    return []


def _recurring_status(plan: dict) -> str:
    if plan.get('status') == 2:
        return 'deleted'
    if plan.get('isArchived'):
        return 'archived'
    if plan.get('isPaused'):
        return 'paused'
    mc = plan.get('maxCount') or 0
    hc = plan.get('handledCount') or 0
    if mc > 0 and hc >= mc:
        return 'completed'
    return 'active'


def _project_recurring(plan: dict, books_by_id: dict, categories_by_id: dict, accounts_by_id: dict) -> dict:
    days_0 = decode_repeat_days(plan.get('repeatDays'))
    rep = plan.get('repeatType') or 0
    rep_name = {0: 'daily', 1: 'weekly', 2: 'monthly', 3: 'yearly'}.get(rep, f'unknown({rep})')
    rtype = plan.get('type') or 0
    rtype_name = {0: 'expense', 1: 'income', 3: 'transfer'}.get(rtype, f'type({rtype})')
    aid = plan.get('accountId') or None
    tid = plan.get('toAccountId') or None
    bid = plan.get('bookId') or None
    cid = plan.get('categoryId') or None
    start_ts = plan.get('startTimestamp') or 0
    end_ts = plan.get('endTimestamp') or 0
    work_ts = plan.get('workingTp') or 0
    return {
        'id': plan['id'],
        'name': plan.get('name'),
        'state': _recurring_status(plan),
        'type': rtype,
        'typeName': rtype_name,
        'amount': plan.get('price'),
        'currency': plan.get('currency'),
        'symbol': plan.get('symbol'),
        'repeatType': rep,
        'repeatName': rep_name,
        'interval': plan.get('interval') or 1,
        'repeatDays': _format_days_human(rep, days_0),
        'repeatDaysRaw': days_0,
        'maxCount': plan.get('maxCount') or 0,
        'handledCount': plan.get('handledCount') or 0,
        'startDate': dt.datetime.fromtimestamp(start_ts / 1000, TIMEZONE).strftime('%Y-%m-%d') if start_ts else None,
        'endDate': (None if end_ts >= DEFAULT_FAR_END_MS - 86400000 else
                    dt.datetime.fromtimestamp(end_ts / 1000, TIMEZONE).strftime('%Y-%m-%d')) if end_ts else None,
        'nextRunDate': dt.datetime.fromtimestamp(work_ts / 1000, TIMEZONE).strftime('%Y-%m-%d') if work_ts else None,
        'startTimestamp': start_ts,
        'endTimestamp': end_ts,
        'workingTp': work_ts,
        'bookId': bid,
        'book': (books_by_id.get(bid) or {}).get('title') if bid else None,
        'categoryId': cid,
        'category': (categories_by_id.get(cid) or {}).get('title') if cid else plan.get('categoryIconTitle'),
        'accountId': aid,
        'account': (accounts_by_id.get(aid) or {}).get('title') if aid else None,
        'toAccountId': tid,
        'toAccount': (accounts_by_id.get(tid) or {}).get('title') if tid else None,
        'remark': plan.get('remark'),
        'isClaim': bool(plan.get('isClaim')),
        'isNoCount': bool(plan.get('isNoCount')),
        'isNoBudget': bool(plan.get('isNoBudge')),
        'isPaused': bool(plan.get('isPaused')),
        'isArchived': bool(plan.get('isArchived')),
        'tagKeys': plan.get('tagKeys'),
        'templateId': plan.get('templateId'),
        'status': plan.get('status'),
        'syncStatus': plan.get('syncStatus'),
        'modifyTp': plan.get('modifyTp'),
    }


def _project_installment(plan: dict, linked_records: list[dict],
                         books_by_id: dict, categories_by_id: dict, accounts_by_id: dict) -> dict:
    iaid = plan.get('installmentAccountId') or plan.get('accountId') or None
    bid = plan.get('bookId') or None
    cid = plan.get('categoryId') or None
    principals = [p for p in str(plan.get('installmentPrices') or '').split(';') if p]
    interests = [p for p in str(plan.get('interestPrices') or '').split(';') if p]
    handled = plan.get('handledCount') or 0
    max_c = plan.get('maxCount') or 0
    start_ts = plan.get('installmentStartTp') or plan.get('startTimestamp') or 0
    if plan.get('status') == 2:
        state = 'deleted'
    elif plan.get('isArchived'):
        state = 'archived'
    elif max_c > 0 and handled >= max_c:
        state = 'completed'
    else:
        state = 'active'
    return {
        'id': plan['id'],
        'name': plan.get('name'),
        'state': state,
        'installmentType': plan.get('installmentType') or 0,
        'totalPrincipal': plan.get('price'),
        'totalInterest': plan.get('totalInterest'),
        'currency': plan.get('currency'),
        'maxCount': max_c,
        'handledCount': handled,
        'remainingCount': max(0, max_c - handled),
        'quotaRecoveredAmount': plan.get('quotaRecoveredAmount'),
        'installmentPrices': principals,
        'interestPrices': interests,
        'roundType': plan.get('roundType'),
        'deductType': plan.get('deductType'),
        'remainderType': plan.get('remainderType'),
        'incluedInDebtType': plan.get('incluedInDebtType'),
        'interestIncluedInDebtType': plan.get('interestIncluedInDebtType'),
        'isInterestNotOccupy': bool(plan.get('isInterestNotOccupy')),
        'isClaim': bool(plan.get('isClaim')),
        'isNoCount': bool(plan.get('isNoCount')),
        'isNoBudget': bool(plan.get('isNoBudge')),
        'isArchived': bool(plan.get('isArchived')),
        'installmentAccountId': iaid,
        'installmentAccount': (accounts_by_id.get(iaid) or {}).get('title') if iaid else None,
        'bookId': bid,
        'book': (books_by_id.get(bid) or {}).get('title') if bid else None,
        'categoryId': cid,
        'category': (categories_by_id.get(cid) or {}).get('title') if cid else plan.get('categoryIconTitle'),
        'startDate': dt.datetime.fromtimestamp(start_ts / 1000, TIMEZONE).strftime('%Y-%m-%d') if start_ts else None,
        'originRecordId': plan.get('originRecordId'),
        'originalInstallmentPKey': plan.get('originalInstallmentPKey'),
        'linkedRecordCount': len(linked_records),
        'linkedRecords': linked_records,
        'status': plan.get('status'),
        'syncStatus': plan.get('syncStatus'),
    }


def _resolve_plan(plans: list[dict], selector: str, *, is_installment: bool, include_deleted: bool = False) -> dict:
    scoped = [p for p in plans if bool(p.get('isInstallment')) == is_installment
              and (include_deleted or p.get('status') != 2)]
    by_id = [p for p in scoped if p.get('id') == selector]
    if len(by_id) == 1:
        return by_id[0]
    by_name = [p for p in scoped if p.get('name') == selector]
    if len(by_name) == 1:
        return by_name[0]
    if len(by_name) > 1:
        raise IcostError('AMBIGUOUS_TARGET', f'Multiple plans match {selector!r}; pass stable ID')
    raise IcostError('REGULAR_PLAN_NOT_FOUND', f'No matching plan found for {selector!r}')


# --------------------------------------------------------------------------- read-only: recurring / installment list & show

def format_recurring_list(data: dict, *, book: str | None = None, plan_type: str = 'all',
                          status: str = 'all', include_deleted: bool = False) -> dict:
    if plan_type not in ('all', 'expense', 'income', 'transfer'):
        raise IcostError('INVALID_ARGUMENTS', f'Unsupported recurring type filter: {plan_type}')
    if status not in ('all', 'active', 'paused', 'archived', 'completed', 'deleted'):
        raise IcostError('INVALID_ARGUMENTS', f'Unsupported recurring status filter: {status}')
    books_by_id = {b['id']: b for b in data.get('books', [])}
    accounts_by_id = {a['id']: a for a in data.get('accounts', [])}
    categories_by_id = {c['id']: c for c in data.get('categories', [])}
    selected_book = resolve_book_ref(active_books(data.get('books', [])), book) if book else None
    book_id = (None if is_default_book(selected_book) else selected_book['id']) if selected_book else None

    type_map = {'expense': 0, 'income': 1, 'transfer': 3}
    items = []
    for p in data.get('items', []):
        if p.get('isInstallment'):
            continue
        if not include_deleted and p.get('status') == 2:
            continue
        proj = _project_recurring(p, books_by_id, categories_by_id, accounts_by_id)
        if selected_book is not None and not same_book_id(proj.get('bookId'), book_id):
            continue
        if plan_type != 'all' and proj.get('type') != type_map[plan_type]:
            continue
        if status != 'all' and proj['state'] != status:
            continue
        items.append(proj)
    items.sort(key=lambda x: (x['state'] != 'active', x.get('name') or '', x['id']))
    return {
        'readOnly': True,
        'items': items,
        'summary': {'total': len(items)},
    }


def format_recurring_show(data: dict, selector: str) -> dict:
    books_by_id = {b['id']: b for b in data.get('books', [])}
    accounts_by_id = {a['id']: a for a in data.get('accounts', [])}
    categories_by_id = {c['id']: c for c in data.get('categories', [])}
    plan = _resolve_plan(data.get('items', []), selector, is_installment=False, include_deleted=True)
    return {'readOnly': True, 'item': _project_recurring(plan, books_by_id, categories_by_id, accounts_by_id)}


def format_installment_list(data: dict, *, account: str | None = None,
                            status: str = 'all', include_deleted: bool = False) -> dict:
    if status not in ('all', 'active', 'completed', 'archived', 'deleted'):
        raise IcostError('INVALID_ARGUMENTS', f'Unsupported installment status filter: {status}')
    books_by_id = {b['id']: b for b in data.get('books', [])}
    accounts_by_id = {a['id']: a for a in data.get('accounts', [])}
    categories_by_id = {c['id']: c for c in data.get('categories', [])}
    acct_id = resolve([a for a in data.get('accounts', []) if a.get('status') == 1], account)['id'] if account else None

    inst_records = data.get('installmentRecords', [])
    by_plan: dict[str, list[dict]] = {}
    for r in inst_records:
        ipk = (r.get('financialContext') or {}).get('installmentPKey')
        if ipk:
            by_plan.setdefault(ipk, []).append(r)

    items = []
    for p in data.get('items', []):
        if not p.get('isInstallment'):
            continue
        if not include_deleted and p.get('status') == 2:
            continue
        linked = by_plan.get(p['id'], [])
        proj = _project_installment(p, linked, books_by_id, categories_by_id, accounts_by_id)
        if acct_id is not None and proj.get('installmentAccountId') != acct_id:
            continue
        if status != 'all' and proj['state'] != status:
            continue
        items.append(proj)
    items.sort(key=lambda x: (x['state'] != 'active', x.get('name') or '', x['id']))
    return {
        'writePolicy': 'full-auto guarded CRUD (create/edit/delete/archive/unarchive via single Realm tx; default dry-run)',
        'items': items,
        'summary': {'total': len(items)},
    }


def format_installment_show(data: dict, selector: str) -> dict:
    books_by_id = {b['id']: b for b in data.get('books', [])}
    accounts_by_id = {a['id']: a for a in data.get('accounts', [])}
    categories_by_id = {c['id']: c for c in data.get('categories', [])}
    plan = _resolve_plan(data.get('items', []), selector, is_installment=True, include_deleted=True)
    linked = [
        r for r in data.get('installmentRecords', [])
        if (r.get('financialContext') or {}).get('installmentPKey') == plan['id']
    ]
    linked.sort(key=lambda r: ((r.get('financialContext') or {}).get('currentInstallmentIndex') or 0,
                               r.get('timestamp') or 0, r['id']))
    return {
        'writePolicy': 'full-auto guarded CRUD (create/edit/delete/archive/unarchive via single Realm tx; default dry-run)',
        'item': _project_installment(plan, linked, books_by_id, categories_by_id, accounts_by_id),
    }


# --------------------------------------------------------------------------- write context / plan / verify

def load_context(kind, options, reader, realm_path):
    from icost_realm import capture
    return capture({'action': 'writeContext', 'includeRegularPlans': True}, reader, realm_path)


def _next_available_pkey(tag: str, seed: dict, existing: set[str]) -> str:
    attempt = 0
    while True:
        payload = seed if attempt == 0 else {**seed, '_attempt': attempt}
        cand = _deterministic_pkey(tag, payload)
        if cand not in existing:
            existing.add(cand)
            return cand
        attempt += 1


def _active_non_debt_account(accounts: list[dict], selector: str, currency: str | None, book_id: str | None) -> dict:
    candidates = [a for a in accounts if a.get('status') == 1 and not a.get('archived')
                  and not a.get('hidden') and not a.get('noUsedToRecord')
                  and a.get('accountType') != 2]
    acct = resolve(candidates, selector)
    acur = acct.get('currency') or 'CNY'
    if currency is not None and acur != currency:
        raise IcostError('ACCOUNT_CURRENCY_MISMATCH', f'Account currency {acur} must equal {currency}')
    if book_id:
        scope = acct.get('preferBookKey')
        if scope not in (None, '') and (not isinstance(scope, str) or book_id not in scope.split(',')):
            raise IcostError('ACCOUNT_BOOK_MISMATCH', 'Account book scope does not include the target book')
    return acct


def _plan_recurring_create(options, ctx: dict) -> dict:
    name = (options.name or '').strip()
    if not name or '\n' in name or '\r' in name or len(name) > 100:
        raise IcostError('INVALID_ARGUMENTS', 'Recurring plan --name must be 1..100 single-line characters')
    rtype_name = getattr(options, 'record_type', 'expense') or 'expense'
    if rtype_name not in ('expense', 'income', 'transfer'):
        raise IcostError('INVALID_ARGUMENTS', '--type must be expense, income, or transfer')
    rtype = {'expense': 0, 'income': 1, 'transfer': 3}[rtype_name]

    repeat_name = options.repeat
    if repeat_name not in ('daily', 'weekly', 'monthly'):
        raise IcostError('UNSUPPORTED_REPEAT_TYPE',
                         f'Only daily, weekly, and monthly repeats are executed by iCost handleRegularAction; got {repeat_name!r}')
    repeat_type = {'daily': 0, 'weekly': 1, 'monthly': 2}[repeat_name]
    interval = getattr(options, 'interval', None)
    if interval is None:
        interval = 1
    if not isinstance(interval, int) or isinstance(interval, bool) or interval < 1 or interval > 365:
        raise IcostError('INVALID_ARGUMENTS', '--interval must be an integer 1..365')
    max_count = getattr(options, 'max_count', None)
    if max_count is None:
        max_count = 0
    if not isinstance(max_count, int) or max_count < 0 or max_count > 10000:
        raise IcostError('INVALID_ARGUMENTS', '--max-count must be an integer 0..10000')

    book = resolve_book_ref(active_books(ctx.get('books', [])), options.book) if getattr(options, 'book', None) else None
    book_id = None if (book is None or is_default_book(book)) else book['id']
    scope_book_id = ('default' if is_default_book(book) else book['id']) if book else None
    accounts = ctx.get('accounts', [])

    explicit_cur = currency_code(options.currency) if getattr(options, 'currency', None) else None
    cur = explicit_cur
    cat = None
    acct = None
    to_acct = None
    if rtype in (0, 1):
        if not getattr(options, 'category', None):
            raise IcostError('INVALID_ARGUMENTS', '--category is required for expense/income recurring plan')
        if not book:
            raise IcostError('INVALID_ARGUMENTS', '--book is required when specifying --category')
        cats = categories_for_book(ctx.get('categories', []), book_id, record_type=rtype, active_only=True)
        cat = resolve(cats, options.category)
        if getattr(options, 'account', None):
            acct = _active_non_debt_account(accounts, options.account, cur, scope_book_id)
            cur = cur or (acct.get('currency') or 'CNY')
    else:
        if not getattr(options, 'from_account', None) or not getattr(options, 'to_account', None):
            raise IcostError('INVALID_ARGUMENTS', '--from-account and --to-account are required for transfer recurring plan')
        acct = _active_non_debt_account(accounts, options.from_account, cur, scope_book_id)
        cur = cur or (acct.get('currency') or 'CNY')
        to_acct = _active_non_debt_account(accounts, options.to_account, cur, scope_book_id)
        if acct['id'] == to_acct['id']:
            raise IcostError('INVALID_ARGUMENTS', '--from-account and --to-account must differ')

    cur = cur or 'CNY'
    amt_text, amt_dec = fixed_amount(options.amount, cur)
    if amt_dec <= 0:
        raise IcostError('INVALID_AMOUNT', 'Recurring plan --amount must be positive')

    now = now_ms()
    now_local = dt.datetime.fromtimestamp(now / 1000, TIMEZONE)
    if getattr(options, 'start_date', None):
        sd = _parse_date(options.start_date)
    else:
        sd = now_local.date()
    start_dt = dt.datetime(sd.year, sd.month, sd.day, 9, 0, 0, 0, tzinfo=TIMEZONE)
    start_ts = round(start_dt.timestamp() * 1000, 3)

    if getattr(options, 'end_date', None):
        ed = _parse_date(options.end_date)
        end_dt = dt.datetime(ed.year, ed.month, ed.day, 23, 59, 59, 0, tzinfo=TIMEZONE)
        end_ts = round(end_dt.timestamp() * 1000, 3)
        if end_ts <= start_ts:
            raise IcostError('INVALID_DATE', '--end-date must be after start date')
    else:
        end_ts = DEFAULT_FAR_END_MS

    days_0 = _parse_days_arg(repeat_type, getattr(options, 'days', None), start_dt)
    repeat_days_b64 = encode_repeat_days(days_0)
    today_floor_ts = round(dt.datetime(now_local.year, now_local.month, now_local.day,
                                       9, 0, 0, 0, tzinfo=TIMEZONE).timestamp() * 1000, 3)
    working_tp = _compute_working_tp(repeat_type, start_ts, today_floor_ts, days_0)

    note = getattr(options, 'note', '') or ''
    if '\n' in note or '\r' in note or len(note) > 300:
        raise IcostError('INVALID_NOTE', 'Note must be a single line up to 300 characters')

    raw_tags = []
    for t in (getattr(options, 'tag', None) or []):
        if t:
            raw_tags.append(t)
    if getattr(options, 'tags', None):
        raw_tags.extend([x.strip() for x in options.tags.split(',') if x.strip()])
    all_tags = ctx.get('tags', [])
    tag_ids = []
    for sel in raw_tags:
        tag = _resolve_edit_tag(all_tags, sel)
        if tag['id'] not in tag_ids:
            tag_ids.append(tag['id'])
    if len(tag_ids) > MAX_RECORD_TAGS:
        raise IcostError('INVALID_TAG_LIMIT', f'At most {MAX_RECORD_TAGS} tags are allowed')
    tag_keys = '#'.join(tag_ids) if tag_ids else None

    existing_pkeys = {p['id'] for p in (ctx.get('regularPlans') or []) if p.get('id')}
    explicit_id = getattr(options, 'plan_id', None)
    if explicit_id is not None:
        if not UUID_RE.fullmatch(explicit_id):
            raise IcostError('INVALID_ARGUMENTS', '--id must be an uppercase UUID')
        if explicit_id in existing_pkeys:
            raise IcostError('DUPLICATE_PKEY', f'Regular plan ID already exists: {explicit_id}')
        pkey = explicit_id
    else:
        pkey = _next_available_pkey('recurring-plan', {
            'name': name, 'type': rtype, 'repeat': repeat_type, 'interval': interval,
            'days': days_0, 'price': amt_text, 'currency': cur, 'book': book_id,
            'cat': cat['id'] if cat else None, 'acc': acct['id'] if acct else None,
            'to': to_acct['id'] if to_acct else None, 'start': start_ts,
        }, existing_pkeys)

    fields = {
        'modifyTp': now, 'syncStatus': 0, 'status': 0, 'timestamp': now,
        'templateId': None, 'name': name, 'repeatType': repeat_type,
        'startTimestamp': start_ts, 'endTimestamp': end_ts, 'repeatDays': repeat_days_b64,
        'symbol': REMARK_SYMBOLS.get(cur, cur), 'workingTp': working_tp,
        'price': amt_text, 'accountID': acct['id'] if acct else None, 'currency': cur,
        'mutipleBookPkey': book_id,
        'typePkey': cat['id'] if cat else None,
        'remark': note,
        'typeIconTitle': cat['title'] if cat else None,
        'toAccountID': to_acct['id'] if to_acct else None,
        'typeIconName': cat['imageName'] if cat else None,
        'feePrice': None, 'feeAccountID': None, 'discountPrice': None, 'discountAccountID': None,
        'isClaim': bool(getattr(options, 'claim', False)) and rtype == 0,
        'isNoCount': bool(getattr(options, 'no_count', False)),
        'isNoBudge': bool(getattr(options, 'no_budget', False)),
        'isArchived': False, 'isPaused': bool(getattr(options, 'paused', False)),
        'type': rtype, 'recordType': 0, 'interval': interval,
        'maxCount': max_count, 'handledCount': 0,
        'isInstallment': False, 'installmentType': 0, 'totalInterest': None,
        'deductType': 0, 'remainderType': 0, 'roundType': 0,
        'isInterestNotOccupy': False, 'installmentFractionDigits': 2,
        'quotaRecoveredAmount': None, 'incluedInDebtType': 0, 'interestIncluedInDebtType': 0,
        'installmentPrices': None, 'interestPrices': None, 'installmentStartTp': 0.0,
        'installmentAccountId': None, 'originRecordId': None, 'originalInstallmentPkey': None,
        'tagKeys': tag_keys, 'ungeneratedCount': 0, 'interestFractionDigits': 0,
    }
    ops = [tx_create('PSRegularAccountingModel', pkey, fields)]
    payload = {'kind': 'recurring-create', 'pKey': pkey, 'name': name, 'price': amt_text,
               'repeatType': repeat_type, 'days': days_0, 'workingTp': working_tp}
    return {
        'kind': 'recurring-create',
        'targetId': pkey,
        'target': {'type': 'recurring', 'id': pkey},
        'planHash': _plan_hash(payload),
        'before': None,
        'after': {
            'id': pkey, 'name': name, 'type': rtype, 'amount': amt_text, 'currency': cur,
            'repeat': repeat_name, 'interval': interval, 'repeatDays': _format_days_human(repeat_type, days_0),
            'isPaused': fields['isPaused'], 'maxCount': max_count, 'workingTp': working_tp,
            'status': 0, 'syncStatus': 0,
        },
        'changes': [{'field': 'PSRegularAccountingModel', 'from': None, 'to': pkey}],
        'warnings': [
            'Recurring plans execute automatically inside iCost when workingTp <= now and isPaused=false',
        ],
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'regularId': pkey},
        'checkPlan': {
            'id': pkey, 'name': name, 'price': amt_text, 'currency': cur, 'type': rtype,
            'repeatType': repeat_type, 'interval': interval, 'repeatDays': repeat_days_b64,
            'isPaused': fields['isPaused'], 'isArchived': False, 'isInstallment': False,
            'status': 0, 'syncStatus': 0, 'modifyTp': now,
        },
    }


def _plan_recurring_edit(options, ctx: dict) -> dict:
    plans = ctx.get('regularPlans') or []
    target = _resolve_plan(plans, options.target, is_installment=False, include_deleted=False)

    cur = target.get('currency') or 'CNY'
    rep = target.get('repeatType') or 0
    updates = {}
    expect = {
        'status': target.get('status'),
        'isInstallment': False,
        'modifyTp': target.get('modifyTp'),
        'syncStatus': target.get('syncStatus'),
        'price': target.get('price'),
        'name': target.get('name'),
        'isPaused': bool(target.get('isPaused')),
        'isArchived': bool(target.get('isArchived')),
    }

    if getattr(options, 'name', None) is not None:
        nm = options.name.strip()
        if not nm or '\n' in nm or '\r' in nm or len(nm) > 100:
            raise IcostError('INVALID_ARGUMENTS', 'Recurring plan --name must be 1..100 single-line characters')
        updates['name'] = nm
    if getattr(options, 'amount', None) is not None:
        amt_text, amt_dec = fixed_amount(options.amount, cur)
        if amt_dec <= 0:
            raise IcostError('INVALID_AMOUNT', 'Recurring plan --amount must be positive')
        updates['price'] = amt_text
    if getattr(options, 'interval', None) is not None:
        if options.interval < 1 or options.interval > 365:
            raise IcostError('INVALID_ARGUMENTS', '--interval must be 1..365')
        updates['interval'] = options.interval
    if getattr(options, 'max_count', None) is not None:
        if options.max_count < 0 or options.max_count > 10000:
            raise IcostError('INVALID_ARGUMENTS', '--max-count must be 0..10000')
        updates['maxCount'] = options.max_count
    if getattr(options, 'note', None) is not None:
        if '\n' in options.note or '\r' in options.note or len(options.note) > 300:
            raise IcostError('INVALID_NOTE', 'Note must be single-line up to 300 characters')
        updates['remark'] = options.note
    if getattr(options, 'no_count', False) and getattr(options, 'count', False):
        raise IcostError('INVALID_ARGUMENTS', 'Cannot combine --no-count and --count')
    if getattr(options, 'no_count', False):
        updates['isNoCount'] = True
    elif getattr(options, 'count', False):
        updates['isNoCount'] = False
    if getattr(options, 'no_budget', False) and getattr(options, 'budget', False):
        raise IcostError('INVALID_ARGUMENTS', 'Cannot combine --no-budget and --budget')
    if getattr(options, 'no_budget', False):
        updates['isNoBudge'] = True
    elif getattr(options, 'budget', False):
        updates['isNoBudge'] = False
    if getattr(options, 'claim', False) and getattr(options, 'no_claim', False):
        raise IcostError('INVALID_ARGUMENTS', 'Cannot combine --claim and --no-claim')
    if getattr(options, 'claim', False):
        if target.get('type') != 0:
            raise IcostError('INVALID_ARGUMENTS', '--claim only applies to expense recurring plans')
        updates['isClaim'] = True
    elif getattr(options, 'no_claim', False):
        updates['isClaim'] = False

    now = now_ms()
    if getattr(options, 'days', None) is not None:
        start_dt = dt.datetime.fromtimestamp((target.get('startTimestamp') or now) / 1000, TIMEZONE)
        days_0 = _parse_days_arg(rep, options.days, start_dt)
        updates['repeatDays'] = encode_repeat_days(days_0)
        updates['workingTp'] = _compute_working_tp(rep, target.get('startTimestamp') or now, now, days_0)

    if getattr(options, 'end_date', None) and getattr(options, 'clear_end_date', False):
        raise IcostError('INVALID_ARGUMENTS', 'Cannot combine --end-date and --clear-end-date')
    if getattr(options, 'end_date', None):
        ed = _parse_date(options.end_date)
        end_ts = round(dt.datetime(ed.year, ed.month, ed.day, 23, 59, 59, 0, tzinfo=TIMEZONE).timestamp() * 1000, 3)
        if end_ts <= (target.get('startTimestamp') or 0):
            raise IcostError('INVALID_DATE', '--end-date must be after startTimestamp')
        updates['endTimestamp'] = end_ts
    elif getattr(options, 'clear_end_date', False):
        updates['endTimestamp'] = DEFAULT_FAR_END_MS

    if not updates:
        raise IcostError('NO_CHANGES', 'No recurring fields specified to edit')

    updates['modifyTp'] = now
    updates['syncStatus'] = 0
    ops = [tx_update('PSRegularAccountingModel', target['id'], expect, updates)]
    changes = [{'field': k, 'from': target.get(k if k != 'price' else 'price'), 'to': v}
               for k, v in updates.items() if k not in ('modifyTp', 'syncStatus')]
    payload = {'kind': 'recurring-edit', 'id': target['id'],
               'updates': {k: v for k, v in updates.items() if k != 'modifyTp'}}
    return {
        'kind': 'recurring-edit',
        'targetId': target['id'],
        'target': {'type': 'recurring', 'id': target['id']},
        'planHash': _plan_hash(payload),
        'before': {'id': target['id'], 'name': target.get('name'), 'price': target.get('price')},
        'after': {'id': target['id'], **{k: v for k, v in updates.items()}},
        'changes': changes,
        'warnings': [],
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'regularId': target['id']},
        'checkUpdates': {'id': target['id'], **updates},
    }


def _plan_recurring_state(kind: str, options, ctx: dict) -> dict:
    plans = ctx.get('regularPlans') or []
    target = _resolve_plan(plans, options.target, is_installment=False, include_deleted=False)
    expect = {
        'status': target.get('status'),
        'isInstallment': False,
        'isPaused': bool(target.get('isPaused')),
        'isArchived': bool(target.get('isArchived')),
        'modifyTp': target.get('modifyTp'),
        'syncStatus': target.get('syncStatus'),
    }
    now = now_ms()
    if kind == 'recurring-pause':
        if target.get('isPaused'):
            raise IcostError('NO_CHANGES', 'Recurring plan is already paused')
        updates = {'isPaused': True, 'modifyTp': now, 'syncStatus': 0}
    elif kind == 'recurring-resume':
        if not target.get('isPaused'):
            raise IcostError('NO_CHANGES', 'Recurring plan is already active (not paused)')
        updates = {'isPaused': False, 'modifyTp': now, 'syncStatus': 0}
    elif kind == 'recurring-archive':
        if target.get('isArchived'):
            raise IcostError('NO_CHANGES', 'Recurring plan is already archived')
        updates = {'isArchived': True, 'modifyTp': now, 'syncStatus': 0}
    elif kind == 'recurring-unarchive':
        if not target.get('isArchived'):
            raise IcostError('NO_CHANGES', 'Recurring plan is not archived')
        updates = {'isArchived': False, 'modifyTp': now, 'syncStatus': 0}
    elif kind == 'recurring-delete':
        updates = {'status': 2, 'modifyTp': now, 'syncStatus': 0}
    else:
        raise IcostError('INVALID_ARGUMENTS', f'Unsupported recurring state kind: {kind}')

    ops = [tx_update('PSRegularAccountingModel', target['id'], expect, updates)]
    payload = {'kind': kind, 'id': target['id'],
               'updates': {k: v for k, v in updates.items() if k != 'modifyTp'}}
    return {
        'kind': kind,
        'targetId': target['id'],
        'target': {'type': 'recurring', 'id': target['id']},
        'planHash': _plan_hash(payload),
        'before': {'id': target['id'], 'name': target.get('name'),
                   'isPaused': bool(target.get('isPaused')),
                   'isArchived': bool(target.get('isArchived')),
                   'status': target.get('status')},
        'after': {'id': target['id'], **{k: v for k, v in updates.items()}},
        'changes': [{'field': k, 'from': target.get(k), 'to': v}
                    for k, v in updates.items() if k not in ('modifyTp', 'syncStatus')],
        'warnings': (['Soft-deleting PSRegularAccountingModel (status=2, syncStatus=0); generated past records remain intact']
                     if kind == 'recurring-delete' else []),
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'regularId': target['id']},
        'checkUpdates': {'id': target['id'], **updates},
    }


def plan(kind, options, ctx: dict) -> dict:
    if kind == 'recurring-create':
        return _plan_recurring_create(options, ctx)
    if kind == 'recurring-edit':
        return _plan_recurring_edit(options, ctx)
    if kind in ('recurring-pause', 'recurring-resume', 'recurring-archive', 'recurring-unarchive', 'recurring-delete'):
        return _plan_recurring_state(kind, options, ctx)
    raise IcostError('INVALID_ARGUMENTS', f'Unsupported recurring write kind: {kind}')


def verify(plan_data: dict, rb_data: dict):
    got = rb_data.get('regularPlan')
    diffs = []
    if not got:
        diffs.append({'field': 'regularPlan', 'expected': plan_data['targetId'], 'actual': None})
        return False, {'regularPlan': None}, diffs
    if plan_data['kind'] == 'recurring-create':
        exp = plan_data['checkPlan']
        for k, ev in exp.items():
            gv = got.get('price' if k == 'price' else k)
            if isinstance(ev, float) or isinstance(gv, float):
                eq = isinstance(ev, (int, float)) and isinstance(gv, (int, float)) and float(ev) == float(gv)
            else:
                eq = ev == gv
            if not eq:
                diffs.append({'field': k, 'expected': ev, 'actual': gv})
    else:
        exp = plan_data['checkUpdates']
        for k, ev in exp.items():
            gv = got.get(k)
            if isinstance(ev, float) or isinstance(gv, float):
                eq = isinstance(ev, (int, float)) and isinstance(gv, (int, float)) and float(ev) == float(gv)
            else:
                eq = ev == gv
            if not eq:
                diffs.append({'field': k, 'expected': ev, 'actual': gv})
    return not diffs, {'regularPlan': got}, diffs
