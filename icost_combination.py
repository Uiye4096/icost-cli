"""Combination (multi-account split payment) ledger and atomic create/delete (v1.0).

Verified against iCost 4.7.0 (schema 25101000101, Realm format 23, ARM64 disassembly of
`ICRecordDataManager setupCombinationIfNeedWithRecordModel:combineAccounts:` and
`removeRecord:`) and 3 real combination groups (9 rows):
  * Main record (`combinationFlag=1`, `status=1`): `accountID=null`, `fromAccountID=null`,
    `price = sum(child.price)`, `combinationRelatedPkey = "CHILD1,CHILD2,..."`,
    carries `remark`, `tagKeys`, `isNotCountOutcome`, `isNoCountBudget`.
  * Child records (`combinationFlag=0`, `status=0`): `combinationRelatedPkey = main.pKey`,
    each carries its own `accountID` and split `price`, same `mutipleBookPkey` / `typePkey` /
    `typeIconTitle` / `typeIconName` / `currency` / `timestamp`.
  * Balance model: main record has `accountID=null` (0 balance impact); each child deducts
    (type=0) or credits (type=1) its `accountID` ONLY when timestamp is after that
    account's latest `type=2` anchor.
  * Deletion (`removeRecord:`): soft-deleting the main record atomically soft-deletes all
    active child rows (`status=2, syncStatus=0`) and reverses post-anchor child account
    balances in one Realm write transaction.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import json
import re

from icost_currencies import CURRENCY_DIGITS, currency_code
from icost_reader import IcostError
from icost_realm import (_decimal_or_none, _parse_date, _parse_time, _plan_hash,
                         _record_lock_fields, _resolve_edit_tag, fixed_amount,
                         tx_create, tx_update)
from icost_reconcile import _parse_date_range, _quantize, account_latest_anchor, is_after_anchor
from icost_reimburse import _deterministic_pkey, _record_defaults
from icost_requests import (MAX_RECORD_TAGS, TIMEZONE, active_books, active_categories,
                            categories_for_book, is_default_book, is_default_book_id,
                            resolve, resolve_book_ref, same_book_id)
import icost_realm as _realm_module


def now_ms():
    return _realm_module.now_ms()


UUID_RE = re.compile(r'^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$')
KINDS = ('combination-create', 'combination-delete')


def _same_currency_rates(currency: str) -> str:
    if currency == 'CNY':
        return '{"CNY":{"CNY":1}}'
    return json.dumps({currency: {currency: 1}}, separators=(',', ':'))


def _resolve_timestamp(options) -> float:
    now_local = dt.datetime.fromtimestamp(now_ms() / 1000, TIMEZONE)
    d = _parse_date(options.date) if getattr(options, 'date', None) is not None else now_local.date()
    if getattr(options, 'time', None) is not None:
        hh, mm = _parse_time(options.time)
    elif getattr(options, 'date', None) is not None:
        hh, mm = 12, 0
    else:
        hh, mm = now_local.hour, now_local.minute
    target = dt.datetime(d.year, d.month, d.day, hh, mm, 0, 0, tzinfo=TIMEZONE)
    return round(target.timestamp() * 1000, 3)


def _active_non_debt_account(accounts: list[dict], selector: str, currency: str | None, book_id: str | None) -> dict:
    candidates = [a for a in accounts if a.get('status') == 1 and not a.get('archived')
                  and not a.get('hidden') and not a.get('noUsedToRecord')
                  and a.get('accountType') != 2]
    acct = resolve(candidates, selector)
    acur = acct.get('currency') or 'CNY'
    if currency is not None and acur != currency:
        raise IcostError('ACCOUNT_CURRENCY_MISMATCH',
                         f'Account {acct.get("title")} currency {acur} must equal {currency}')
    if book_id:
        scope = acct.get('preferBookKey')
        if scope not in (None, '') and (not isinstance(scope, str) or book_id not in scope.split(',')):
            raise IcostError('ACCOUNT_BOOK_MISMATCH',
                             f'Account {acct.get("title")} book scope does not include the target book')
    return acct


def _parse_split_arg(raw: str) -> tuple[str, str]:
    if not isinstance(raw, str) or '=' not in raw:
        raise IcostError('INVALID_ARGUMENTS', f'Expected --split ACCOUNT=AMOUNT; got {raw!r}')
    acct_sel, amt_raw = raw.rsplit('=', 1)
    acct_sel = acct_sel.strip()
    amt_raw = amt_raw.strip()
    if not acct_sel or not amt_raw:
        raise IcostError('INVALID_ARGUMENTS', f'Expected --split ACCOUNT=AMOUNT; got {raw!r}')
    return acct_sel, amt_raw


def _project_member(rec: dict, accounts_by_id: dict, categories_by_id: dict, books_by_id: dict) -> dict:
    ctx = rec.get('financialContext') or {}
    aid = rec.get('accountId') or None
    bid = rec.get('bookId') or None
    cid = rec.get('categoryId') or None
    ts = rec.get('timestamp') or 0
    local = dt.datetime.fromtimestamp(ts / 1000, TIMEZONE)
    return {
        'id': rec.get('id'),
        'type': rec.get('type'),
        'combinationFlag': ctx.get('combinationFlag') or 0,
        'combinationRelatedPkey': ctx.get('combinationRelatedPkey'),
        'amount': rec.get('amount'),
        'currency': rec.get('currency'),
        'bookId': bid,
        'book': (books_by_id.get(bid) or {}).get('title') if bid else None,
        'categoryId': cid,
        'category': (categories_by_id.get(cid) or {}).get('title') if cid else rec.get('categoryIconTitle'),
        'accountId': aid,
        'account': (accounts_by_id.get(aid) or {}).get('title') if aid else None,
        'remark': rec.get('remark'),
        'noCount': bool(rec.get('noCount')),
        'noBudget': bool(rec.get('noBudget')),
        'tagIds': rec.get('tagIds') or [],
        'claimId': ctx.get('claimId'),
        'claimStatusType': ctx.get('claimStatusType') or 0,
        'date': local.strftime('%Y-%m-%d'),
        'time': local.strftime('%H:%M:%S'),
        'timestamp': ts,
        'status': rec.get('status'),
        'syncStatus': rec.get('syncStatus'),
    }


def _build_combination_groups(records: list[dict], accounts_by_id: dict,
                              categories_by_id: dict, books_by_id: dict) -> list[dict]:
    active = [r for r in records if r.get('status') in (0, 1)]
    by_id = {r['id']: r for r in active}
    parents = [r for r in active if (r.get('financialContext') or {}).get('combinationFlag') == 1]
    claimed_child_ids: set[str] = set()
    groups: list[dict] = []

    for parent in parents:
        ctx = parent.get('financialContext') or {}
        rel_raw = ctx.get('combinationRelatedPkey') or ''
        listed_ids = [t.strip() for t in str(rel_raw).split(',') if t.strip()]
        children_map: dict[str, dict] = {}
        missing_child_ids: list[str] = []
        for cid in listed_ids:
            if cid in by_id:
                children_map[cid] = by_id[cid]
            else:
                missing_child_ids.append(cid)
        for r in active:
            rctx = r.get('financialContext') or {}
            if (rctx.get('combinationFlag') or 0) == 0 and (rctx.get('combinationRelatedPkey') or '') == parent['id']:
                children_map[r['id']] = r
        children = sorted(children_map.values(), key=lambda r: (r.get('timestamp') or 0, r.get('id') or ''))
        for c in children:
            claimed_child_ids.add(c['id'])
        cur = parent.get('currency') or 'CNY'
        parent_amt = _decimal_or_none(parent.get('amount')) or Decimal(0)
        child_sum = sum(((_decimal_or_none(c.get('amount')) or Decimal(0)) for c in children), Decimal(0))
        reverse_mismatch = [
            c['id'] for c in children
            if ((c.get('financialContext') or {}).get('combinationRelatedPkey') or '') != parent['id']
        ]
        if missing_child_ids or len(children) < 2 or reverse_mismatch:
            grp_status = 'orphan'
        elif parent_amt != child_sum or bool(parent.get('accountId')):
            grp_status = 'mismatch'
        else:
            grp_status = 'matched'
        proj_parent = _project_member(parent, accounts_by_id, categories_by_id, books_by_id)
        proj_children = [_project_member(c, accounts_by_id, categories_by_id, books_by_id) for c in children]
        groups.append({
            'id': parent['id'],
            'status': grp_status,
            'type': parent.get('type'),
            'currency': cur,
            'totalAmount': _quantize(parent_amt, cur),
            'childrenSum': _quantize(child_sum, cur),
            'splitCount': len(proj_children),
            'missingChildren': missing_child_ids,
            'reverseMismatchChildren': reverse_mismatch,
            'main': proj_parent,
            'splits': proj_children,
            'bookId': proj_parent['bookId'],
            'book': proj_parent['book'],
            'categoryId': proj_parent['categoryId'],
            'category': proj_parent['category'],
            'remark': proj_parent['remark'],
            'date': proj_parent['date'],
            'time': proj_parent['time'],
            'timestamp': proj_parent['timestamp'],
        })

    for r in active:
        rctx = r.get('financialContext') or {}
        if (rctx.get('combinationFlag') or 0) == 0 and rctx.get('combinationRelatedPkey') and r['id'] not in claimed_child_ids:
            proj = _project_member(r, accounts_by_id, categories_by_id, books_by_id)
            cur = r.get('currency') or 'CNY'
            amt = _decimal_or_none(r.get('amount')) or Decimal(0)
            groups.append({
                'id': r['id'],
                'status': 'orphan',
                'type': r.get('type'),
                'currency': cur,
                'totalAmount': None,
                'childrenSum': _quantize(amt, cur),
                'splitCount': 1,
                'missingChildren': [],
                'reverseMismatchChildren': [],
                'main': None,
                'splits': [proj],
                'bookId': proj['bookId'],
                'book': proj['book'],
                'categoryId': proj['categoryId'],
                'category': proj['category'],
                'remark': proj['remark'],
                'date': proj['date'],
                'time': proj['time'],
                'timestamp': proj['timestamp'],
            })

    groups.sort(key=lambda g: (-(g['timestamp'] or 0), g['id']))
    return groups


# --------------------------------------------------------------------------- read-only: list / show

def format_combination_list(data: dict, *, status: str = 'all', book: str | None = None,
                            account: str | None = None, from_date: str | None = None,
                            to_date: str | None = None) -> dict:
    if status not in ('all', 'matched', 'mismatch', 'orphan'):
        raise IcostError('INVALID_ARGUMENTS', f'Unsupported combination status filter: {status}')
    from_ms, to_ms = _parse_date_range(from_date, to_date)
    books_by_id = {b['id']: b for b in data.get('books', [])}
    accounts_by_id = {a['id']: a for a in data.get('accounts', [])}
    categories_by_id = {c['id']: c for c in data.get('categories', [])}
    selected_book = resolve_book_ref(active_books(data.get('books', [])), book) if book else None
    book_id = (None if is_default_book(selected_book) else selected_book['id']) if selected_book else None
    acct_id = resolve([a for a in data.get('accounts', []) if a.get('status') == 1], account)['id'] if account else None

    groups = _build_combination_groups(data.get('records', []), accounts_by_id, categories_by_id, books_by_id)
    filtered = []
    for g in groups:
        if status != 'all' and g['status'] != status:
            continue
        if selected_book is not None and not same_book_id(g.get('bookId'), book_id):
            continue
        if acct_id is not None:
            involved = {s.get('accountId') for s in g['splits'] if s.get('accountId')}
            if g['main'] and g['main'].get('accountId'):
                involved.add(g['main']['accountId'])
            if acct_id not in involved:
                continue
        if from_ms is not None and (g.get('timestamp') or 0) < from_ms:
            continue
        if to_ms is not None and (g.get('timestamp') or 0) >= to_ms:
            continue
        filtered.append(g)

    by_status = {}
    for g in filtered:
        by_status[g['status']] = by_status.get(g['status'], 0) + 1
    return {
        'readOnly': True,
        'fetchMode': data.get('fetchMode', 'fullAudit'),
        'items': filtered,
        'summary': {
            'totalGroups': len(filtered),
            'byStatus': by_status,
        },
    }


def format_combination_show(data: dict, target: str) -> dict:
    books_by_id = {b['id']: b for b in data.get('books', [])}
    accounts_by_id = {a['id']: a for a in data.get('accounts', [])}
    categories_by_id = {c['id']: c for c in data.get('categories', [])}
    groups = _build_combination_groups(data.get('records', []), accounts_by_id, categories_by_id, books_by_id)
    matches = []
    for g in groups:
        member_ids = {s['id'] for s in g['splits']}
        if g['main']:
            member_ids.add(g['main']['id'])
        if target in member_ids:
            matches.append(g)
    if not matches:
        raise IcostError('RECORD_NOT_FOUND', f'No active combination group found for {target}')
    return {'readOnly': True, 'item': matches[0]}


# --------------------------------------------------------------------------- write context / plan / verify

def load_context(kind, options, reader, realm_path):
    from icost_realm import capture
    if kind == 'combination-create':
        return capture({'action': 'writeContext', 'includeRecordPkeys': True}, reader, realm_path)
    if kind == 'combination-delete':
        return capture({'action': 'writeContext', 'combinationId': options.target}, reader, realm_path)
    raise IcostError('INVALID_ARGUMENTS', f'Unsupported combination write kind: {kind}')


def _next_available_pkey(tag: str, seed: dict, existing: set[str]) -> str:
    attempt = 0
    while True:
        payload = seed if attempt == 0 else {**seed, '_attempt': attempt}
        cand = _deterministic_pkey(tag, payload)
        if cand not in existing:
            existing.add(cand)
            return cand
        attempt += 1


def _plan_combination_create(options, ctx: dict) -> dict:
    splits_raw = getattr(options, 'split', None) or []
    if len(splits_raw) < 2:
        raise IcostError('INVALID_ARGUMENTS', 'combination create requires at least 2 --split ACCOUNT=AMOUNT options')
    rtype_name = getattr(options, 'record_type', 'expense') or 'expense'
    if rtype_name not in ('expense', 'income'):
        raise IcostError('INVALID_ARGUMENTS', '--type must be expense or income')
    rtype = 0 if rtype_name == 'expense' else 1

    book = resolve_book_ref(active_books(ctx.get('books', [])), options.book)
    target_book_id = None if is_default_book(book) else book['id']
    cats = categories_for_book(ctx.get('categories', []), target_book_id, record_type=rtype, active_only=True)
    cat = resolve(cats, options.category)

    explicit_cur = currency_code(options.currency) if getattr(options, 'currency', None) else None
    cur = explicit_cur
    accounts = ctx.get('accounts', [])
    parsed_splits = []
    seen_acct_ids: set[str] = set()
    for idx, raw in enumerate(splits_raw):
        acct_sel, amt_raw = _parse_split_arg(raw)
        acct = _active_non_debt_account(accounts, acct_sel, cur, 'default' if is_default_book(book) else book['id'])
        if cur is None:
            cur = acct.get('currency') or 'CNY'
        if acct['id'] in seen_acct_ids:
            raise IcostError('DUPLICATE_SPLIT_ACCOUNT',
                             f'Duplicate split account {acct.get("title")}; each split must target a distinct account')
        seen_acct_ids.add(acct['id'])
        amt_text, amt_dec = fixed_amount(amt_raw, cur)
        if amt_dec <= 0:
            raise IcostError('INVALID_AMOUNT', f'Split amount must be positive; got {amt_raw!r}')
        parsed_splits.append({'index': idx, 'account': acct, 'amountText': amt_text, 'amountDec': amt_dec})

    assert cur is not None
    total_dec = sum((s['amountDec'] for s in parsed_splits), Decimal(0))
    total_text = _quantize(total_dec, cur)
    if getattr(options, 'amount', None) is not None:
        exp_text, exp_dec = fixed_amount(options.amount, cur)
        if exp_dec != total_dec:
            raise IcostError('COMBINATION_AMOUNT_MISMATCH',
                             f'--amount ({exp_text}) does not equal sum of splits ({total_text})')

    note = getattr(options, 'note', '') or ''
    if '\n' in note or '\r' in note or len(note) > 300:
        raise IcostError('INVALID_NOTE', 'Note must be a single line up to 300 characters')
    no_count = bool(getattr(options, 'no_count', False))
    no_budget = bool(getattr(options, 'no_budget', False))

    raw_tags = []
    for t in (getattr(options, 'tag', None) or []):
        if t:
            raw_tags.append(t)
    if getattr(options, 'tags', None):
        raw_tags.extend([x.strip() for x in options.tags.split(',') if x.strip()])
    all_tags = ctx.get('tags', [])
    tag_ids: list[str] = []
    for sel in raw_tags:
        tag = _resolve_edit_tag(all_tags, sel)
        if tag['id'] not in tag_ids:
            tag_ids.append(tag['id'])
    if len(tag_ids) > MAX_RECORD_TAGS:
        raise IcostError('INVALID_TAG_LIMIT', f'At most {MAX_RECORD_TAGS} tags are allowed per record')
    tag_keys = '#'.join(tag_ids) if tag_ids else ''

    ts = _resolve_timestamp(options)
    now = now_ms()
    existing_pkeys = set(ctx.get('existingRecordPkeys') or [])

    explicit_id = getattr(options, 'record_id', None)
    if explicit_id is not None:
        if not UUID_RE.fullmatch(explicit_id):
            raise IcostError('INVALID_ARGUMENTS', '--id must be an uppercase UUID')
        if explicit_id in existing_pkeys:
            raise IcostError('DUPLICATE_PKEY', f'Record ID already exists: {explicit_id}')
        main_pkey = explicit_id
        existing_pkeys.add(main_pkey)
    else:
        main_pkey = _next_available_pkey('combination-main', {
            'book': book['id'], 'cat': cat['id'], 'type': rtype, 'total': total_text,
            'ts': ts, 'splits': [(s['account']['id'], s['amountText']) for s in parsed_splits],
        }, existing_pkeys)

    child_entries = []
    for s in parsed_splits:
        child_pkey = _next_available_pkey('combination-child', {
            'main': main_pkey, 'index': s['index'], 'account': s['account']['id'], 'amount': s['amountText'],
        }, existing_pkeys)
        child_entries.append({**s, 'pKey': child_pkey})
    child_pkeys = [c['pKey'] for c in child_entries]

    rates_str = _same_currency_rates(cur)
    main_fields = {
        **_record_defaults(),
        'modifyTp': now, 'syncStatus': 0, 'status': 1, 'timestamp': ts,
        'type': rtype, 'price': total_text, 'currency': cur, 'rates': rates_str,
        'mutipleBookPkey': target_book_id,
        'typePkey': cat['id'], 'typeIconTitle': cat['title'], 'typeIconName': cat['imageName'],
        'accountID': None, 'fromAccountID': None, 'toAccountID': '',
        'remark': note, 'tagKeys': tag_keys,
        'isNotCountOutcome': no_count, 'isNoCountBudget': no_budget,
        'combinationFlag': 1, 'combinationRelatedPkey': ','.join(child_pkeys),
    }

    ops = [tx_create('ICRecordModel', main_pkey, main_fields)]
    account_checks = {}
    account_changes = []
    for c in child_entries:
        acct = c['account']
        child_fields = {
            **_record_defaults(),
            'modifyTp': now, 'syncStatus': 0, 'status': 0, 'timestamp': ts,
            'type': rtype, 'price': c['amountText'], 'currency': cur, 'rates': rates_str,
            'mutipleBookPkey': target_book_id,
            'typePkey': cat['id'], 'typeIconTitle': cat['title'], 'typeIconName': cat['imageName'],
            'accountID': acct['id'], 'fromAccountID': None, 'toAccountID': None,
            'remark': None, 'tagKeys': None,
            'isNotCountOutcome': False, 'isNoCountBudget': False,
            'combinationFlag': 0, 'combinationRelatedPkey': main_pkey,
        }
        ops.append(tx_create('ICRecordModel', c['pKey'], child_fields))

        anchor = account_latest_anchor(ctx, acct['id'])
        after_anchor = is_after_anchor(ts, c['pKey'], anchor)
        old_raw = acct.get('rawPrice') or '0'
        if after_anchor:
            old_dec = _decimal_or_none(old_raw) or Decimal(0)
            delta = -c['amountDec'] if rtype == 0 else c['amountDec']
            new_raw = _quantize(old_dec + delta, cur)
            ops.append(tx_update('ICAssetModel', acct['id'], {'price': old_raw}, {'price': new_raw}))
        else:
            new_raw = old_raw
        account_checks[acct['id']] = {'rawPrice': new_raw, 'afterAnchor': after_anchor, 'account': acct.get('title')}
        account_changes.append({'field': f'account:{acct.get("title")}.rawPrice', 'from': old_raw, 'to': new_raw})

    payload = {
        'kind': 'combination-create', 'mainPkey': main_pkey, 'childPkeys': child_pkeys,
        'book': book['id'], 'category': cat['id'], 'type': rtype, 'total': total_text,
        'splits': [(c['account']['id'], c['amountText']) for c in child_entries],
        'ts': ts, 'accountChecks': account_checks,
    }
    return {
        'kind': 'combination-create',
        'targetId': main_pkey,
        'target': {'type': 'combination', 'id': main_pkey},
        'planHash': _plan_hash(payload),
        'before': {'main': None, 'splits': []},
        'after': {
            'id': main_pkey, 'type': rtype, 'amount': total_text, 'currency': cur,
            'book': book['title'], 'category': cat['title'],
            'splits': [{'id': c['pKey'], 'accountId': c['account']['id'],
                        'account': c['account']['title'], 'amount': c['amountText']}
                       for c in child_entries],
            'accountBalances': account_checks,
        },
        'changes': [
            {'field': 'combinationMain', 'from': None, 'to': main_pkey},
            {'field': 'splitChildren', 'from': [], 'to': child_pkeys},
            *account_changes,
        ],
        'warnings': [
            'Combination create writes 1 main record (combinationFlag=1, accountID=null) and '
            f'{len(child_entries)} split child rows (combinationFlag=0, status=0) in one tx',
        ],
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'combinationId': main_pkey},
        'checkMain': {
            'id': main_pkey, 'type': rtype, 'amount': total_text, 'currency': cur,
            'combinationFlag': 1, 'combinationRelatedPkey': ','.join(child_pkeys),
            'accountId': None, 'status': 1, 'syncStatus': 0, 'modifyTp': now,
        },
        'checkChildren': {
            c['pKey']: {
                'id': c['pKey'], 'type': rtype, 'amount': c['amountText'], 'currency': cur,
                'combinationFlag': 0, 'combinationRelatedPkey': main_pkey,
                'accountId': c['account']['id'], 'status': 0, 'syncStatus': 0, 'modifyTp': now,
            }
            for c in child_entries
        },
        'accountChecks': account_checks,
    }


def _plan_combination_delete(options, ctx: dict) -> dict:
    group = ctx.get('combinationGroup') or []
    active = [r for r in group if r.get('status') in (0, 1)]
    if not active:
        raise IcostError('RECORD_NOT_FOUND', f'No active combination group found for {options.target}')
    mains = [r for r in active if (r.get('financialContext') or {}).get('combinationFlag') == 1]
    if len(mains) != 1:
        raise IcostError('COMBINATION_MALFORMED',
                         f'Expected exactly 1 active combinationFlag=1 main record; found {len(mains)}')
    main = mains[0]
    mctx = main.get('financialContext') or {}
    if mctx.get('claimId'):
        raise IcostError('COMBINATION_LINKED_TO_CLAIM', 'Combination main record carries a claimId; delete claim or unlink first')
    if mctx.get('refundRelatedPkey'):
        raise IcostError('COMBINATION_LINKED_TO_REFUND', 'Combination main record carries refund linkage')
    if mctx.get('installmentPKey'):
        raise IcostError('COMBINATION_LINKED_TO_INSTALLMENT', 'Combination main record carries installment linkage')
    if mctx.get('feeRelatedPkey'):
        raise IcostError('COMBINATION_LINKED_TO_FEE', 'Combination main record carries fee linkage')

    children = [r for r in active if r['id'] != main['id']]
    if not children:
        raise IcostError('COMBINATION_MALFORMED', 'Combination main record has no active child splits')
    for c in children:
        cctx = c.get('financialContext') or {}
        if cctx.get('claimId') or cctx.get('refundRelatedPkey') or cctx.get('installmentPKey') or cctx.get('feeRelatedPkey'):
            raise IcostError('COMBINATION_MALFORMED', f'Split child {c["id"]} carries unsupported linkage')

    accounts_by_id = {a['id']: a for a in ctx.get('accounts', [])}
    now = now_ms()
    ops = []
    # Aggregate anchor-aware balance reversals per account
    acct_deltas: dict[str, Decimal] = {}
    acct_cur: dict[str, str] = {}
    for c in children:
        aid = c.get('accountId')
        if not aid or aid not in accounts_by_id:
            continue
        cur = accounts_by_id[aid].get('currency') or c.get('currency') or 'CNY'
        acct_cur[aid] = cur
        anchor = account_latest_anchor(ctx, aid)
        if is_after_anchor(c.get('timestamp') or 0, c['id'], anchor):
            amt = _decimal_or_none(c.get('amount')) or Decimal(0)
            rev = amt if c.get('type') == 0 else -amt
            acct_deltas[aid] = acct_deltas.get(aid, Decimal(0)) + rev

    for rec in [main, *children]:
        lock = _record_lock_fields(rec)
        lock['combinationFlag'] = (rec.get('financialContext') or {}).get('combinationFlag') or 0
        lock['combinationRelatedPkey'] = (rec.get('financialContext') or {}).get('combinationRelatedPkey')
        ops.append(tx_update('ICRecordModel', rec['id'], lock, {
            'status': 2, 'syncStatus': 0, 'modifyTp': now,
        }))

    account_checks = {}
    account_changes = []
    for aid, rev in sorted(acct_deltas.items()):
        acct = accounts_by_id[aid]
        old_raw = acct.get('rawPrice') or '0'
        old_dec = _decimal_or_none(old_raw) or Decimal(0)
        new_raw = _quantize(old_dec + rev, acct_cur[aid])
        if rev != Decimal(0):
            ops.append(tx_update('ICAssetModel', aid, {'price': old_raw}, {'price': new_raw}))
        account_checks[aid] = {'rawPrice': new_raw, 'account': acct.get('title')}
        account_changes.append({'field': f'account:{acct.get("title")}.rawPrice', 'from': old_raw, 'to': new_raw})

    member_ids = [main['id'], *[c['id'] for c in children]]
    payload = {
        'kind': 'combination-delete', 'mainId': main['id'], 'memberIds': member_ids,
        'accountChecks': account_checks,
    }
    return {
        'kind': 'combination-delete',
        'targetId': main['id'],
        'target': {'type': 'combination', 'id': main['id']},
        'planHash': _plan_hash(payload),
        'before': {
            'mainId': main['id'],
            'amount': main.get('amount'),
            'splits': [{'id': c['id'], 'accountId': c.get('accountId'), 'amount': c.get('amount')} for c in children],
        },
        'after': {'deletedIds': member_ids, 'status': 2, 'accountBalances': account_checks},
        'changes': [
            {'field': 'deletedCombinationMembers', 'from': member_ids, 'to': [2] * len(member_ids)},
            *account_changes,
        ],
        'warnings': [
            f'Soft-deleting combination group {main["id"]} ({len(member_ids)} rows) in one tx; '
            'iCost purges status=2 rows on next launch with sync ON',
        ],
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'combinationId': main['id']},
        'deletedIds': member_ids,
        'expectModifyTp': now,
        'accountChecks': account_checks,
    }


def plan(kind, options, ctx: dict) -> dict:
    if kind == 'combination-create':
        return _plan_combination_create(options, ctx)
    if kind == 'combination-delete':
        return _plan_combination_delete(options, ctx)
    raise IcostError('INVALID_ARGUMENTS', f'Unsupported combination write kind: {kind}')


def verify(plan_data: dict, rb_data: dict):
    kind = plan_data['kind']
    diffs = []
    group = rb_data.get('combinationGroup') or []
    by_id = {r['id']: r for r in group}
    accounts_by_id = {a['id']: a for a in rb_data.get('accounts', [])}

    if kind == 'combination-create':
        exp_main = plan_data['checkMain']
        got_main = by_id.get(exp_main['id'])
        if not got_main:
            diffs.append({'field': 'main', 'expected': exp_main['id'], 'actual': None})
        else:
            gctx = got_main.get('financialContext') or {}
            checks = {
                'type': exp_main['type'], 'amount': exp_main['amount'], 'currency': exp_main['currency'],
                'status': exp_main['status'], 'syncStatus': exp_main['syncStatus'],
                'accountId': None,
                'combinationFlag': exp_main['combinationFlag'],
                'combinationRelatedPkey': exp_main['combinationRelatedPkey'],
            }
            actuals = {
                'type': got_main.get('type'), 'amount': got_main.get('amount'), 'currency': got_main.get('currency'),
                'status': got_main.get('status'), 'syncStatus': got_main.get('syncStatus'),
                'accountId': got_main.get('accountId') or None,
                'combinationFlag': gctx.get('combinationFlag'),
                'combinationRelatedPkey': gctx.get('combinationRelatedPkey'),
            }
            for k, ev in checks.items():
                if actuals[k] != ev:
                    diffs.append({'field': f'main.{k}', 'expected': ev, 'actual': actuals[k]})
        for cid, exp_c in plan_data['checkChildren'].items():
            got_c = by_id.get(cid)
            if not got_c:
                diffs.append({'field': f'child.{cid}', 'expected': 'present', 'actual': None})
                continue
            cctx = got_c.get('financialContext') or {}
            if got_c.get('status') != exp_c['status'] or got_c.get('syncStatus') != exp_c['syncStatus']:
                diffs.append({'field': f'child.{cid}.status', 'expected': exp_c['status'], 'actual': got_c.get('status')})
            if got_c.get('amount') != exp_c['amount'] or got_c.get('accountId') != exp_c['accountId']:
                diffs.append({'field': f'child.{cid}.amount/account', 'expected': (exp_c['amount'], exp_c['accountId']),
                              'actual': (got_c.get('amount'), got_c.get('accountId'))})
            if (cctx.get('combinationFlag') or 0) != 0 or cctx.get('combinationRelatedPkey') != exp_c['combinationRelatedPkey']:
                diffs.append({'field': f'child.{cid}.link', 'expected': exp_c['combinationRelatedPkey'],
                              'actual': cctx.get('combinationRelatedPkey')})
    elif kind == 'combination-delete':
        for mid in plan_data['deletedIds']:
            got = by_id.get(mid)
            if not got:
                diffs.append({'field': f'deleted.{mid}', 'expected': 'status=2', 'actual': None})
                continue
            if got.get('status') != 2 or got.get('syncStatus') != 0:
                diffs.append({'field': f'deleted.{mid}', 'expected': {'status': 2, 'syncStatus': 0},
                              'actual': {'status': got.get('status'), 'syncStatus': got.get('syncStatus')}})
    else:
        raise IcostError('INTERNAL_ERROR', f'Unknown combination kind {kind}')

    for aid, exp_a in (plan_data.get('accountChecks') or {}).items():
        got_a = accounts_by_id.get(aid)
        if not got_a or got_a.get('rawPrice') != exp_a['rawPrice']:
            diffs.append({'field': f'account.{aid}.rawPrice', 'expected': exp_a['rawPrice'],
                          'actual': got_a.get('rawPrice') if got_a else None})

    return not diffs, {'combinationGroup': group}, diffs
