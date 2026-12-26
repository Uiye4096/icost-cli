"""Guarded transfer edit and soft-delete for simple type=3, transferType=0 transfers (v0.8).

Scope & guardrails:
  * Only active (status 0/1) same-currency plain transfers (type=3, transferType=0)
    with no fee, discount, refund, claim, installment, combination, or auto linkage.
  * Fee transfers (transferType=1), installment transfers (transferType=4/6), and
    cross-currency transfers are rejected with UNSUPPORTED_TRANSFER_TYPE.
  * Transfers linked to saving plans (ICSavingRecordModel.relatedJson) or debt
    accounts (ICAssetModel.accountType=2) are rejected with dedicated codes so
    plan/debt metadata cannot desync.
  * Updates ICRecordModel and affected ICAssetModel.price values atomically in one tx.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import json
import re

from icost_currencies import CURRENCY_DIGITS
from icost_reader import IcostError
from icost_realm import (_decimal_or_none, _local_time, _marker_prefix, _parse_date,
                         _parse_time, _plan_hash, _record_lock_fields, _strip_marker_prefix,
                         fixed_amount, tx_update)
from icost_reconcile import _quantize, account_latest_anchor, is_after_anchor
from icost_requests import (TEST_ID, TEST_NAME, TIMEZONE, active_books,
                            is_default_book, is_default_book_id, resolve, resolve_book_ref)
import icost_realm as _realm_module


def now_ms():
    return _realm_module.now_ms()


KINDS = ('transfer-edit', 'transfer-delete')


def _saving_linked_record_ids(savings: list[dict]) -> set[str]:
    linked = set()
    for s in savings or []:
        if s.get('status') == 2:
            continue
        raw = s.get('relatedJson')
        if not isinstance(raw, str) or not raw:
            continue
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict):
            for rid in parsed.values():
                if isinstance(rid, str) and rid:
                    linked.add(rid)
    return linked


def ensure_simple_transfer(rec: dict, accounts_by_id: dict, savings: list[dict], action: str):
    if rec.get('status') not in (0, 1):
        raise IcostError('RECORD_NOT_ACTIVE', f'Only active transfers (status 0/1) can be {action}ed')
    if rec.get('type') != 3:
        raise IcostError('UNSUPPORTED_TRANSFER_TYPE', 'Target record is not a type=3 transfer')
    ctx = rec.get('financialContext') or {}
    tt = ctx.get('transferType')
    if tt != 0:
        raise IcostError('UNSUPPORTED_TRANSFER_TYPE',
                         f'Only plain transferType=0 transfers are supported; got transferType={tt}')
    for field in ('feeRelatedPkey', 'discountRelatedPkey', 'refundRelatedPkey', 'claimId',
                  'installmentPKey', 'originalInstallmentPKey', 'combinationRelatedPkey',
                  'autoAccountKey', 'extraPrice'):
        if ctx.get(field) not in (None, ''):
            raise IcostError('UNSUPPORTED_TRANSFER_TYPE',
                             f'Transfer carries linked context field {field}; handle it in the iCost App')
    for field in ('claimStatusType', 'refundStatusType', 'combinationFlag',
                  'totalInstallmentCount', 'currentInstallmentIndex'):
        if ctx.get(field) not in (0, None):
            raise IcostError('UNSUPPORTED_TRANSFER_TYPE',
                             f'Transfer carries non-default {field}={ctx.get(field)}')
    for field in ('isCustomClaim', 'isOriginInstallment', 'isAutoRecord', 'isNotCountAsset'):
        if ctx.get(field) is True:
            raise IcostError('UNSUPPORTED_TRANSFER_TYPE', f'Transfer carries non-default {field}=true')
    for field in ('feePrice', 'discountPrice', 'refundPrice'):
        val = _decimal_or_none(ctx.get(field))
        if ctx.get(field) not in (None, '') and (val is None or val != 0):
            raise IcostError('UNSUPPORTED_TRANSFER_TYPE',
                             f'Transfer carries {field}={ctx.get(field)}; handle it in the iCost App')

    from_id = rec.get('fromAccountId') or None
    to_id = rec.get('toAccountId') or None
    if not from_id or not to_id or from_id == to_id:
        raise IcostError('UNSUPPORTED_TRANSFER_TYPE', 'Transfer must have two distinct from/to accounts')
    from_acct = accounts_by_id.get(from_id)
    to_acct = accounts_by_id.get(to_id)
    if from_acct is None or to_acct is None:
        raise IcostError('ACCOUNT_NOT_FOUND', 'Transfer source or destination account no longer exists')
    if from_acct.get('accountType') == 2 or to_acct.get('accountType') == 2:
        raise IcostError('TRANSFER_LINKED_TO_DEBT',
                         'Transfer involves a borrow/lend debt account; use `icost debt` commands instead')
    if rec.get('id') in _saving_linked_record_ids(savings):
        raise IcostError('TRANSFER_LINKED_TO_SAVING',
                         'Transfer is linked to an active saving plan; manage it via `icost saving` commands')

    rec_cur = rec.get('currency') or 'CNY'
    if (from_acct.get('currency') or 'CNY') != rec_cur or (to_acct.get('currency') or 'CNY') != rec_cur:
        raise IcostError('UNSUPPORTED_TRANSFER_TYPE',
                         'Cross-currency transfers are outside safe direct-write scope; handle in iCost App')
    return from_acct, to_acct


def _project_transfer(rec: dict, ctx: dict) -> dict:
    accounts_by_id = {a['id']: a for a in ctx.get('accounts', [])}
    books_by_id = {b['id']: b for b in ctx.get('books', [])}
    fid = rec.get('fromAccountId') or None
    tid = rec.get('toAccountId') or None
    bid = rec.get('bookId') or None
    local = _local_time(rec['timestamp'])
    return {
        'id': rec['id'],
        'type': rec.get('type'),
        'transferType': (rec.get('financialContext') or {}).get('transferType', 0),
        'amount': rec.get('amount'),
        'currency': rec.get('currency'),
        'fromAccountId': fid,
        'fromAccount': (accounts_by_id.get(fid) or {}).get('title') if fid else None,
        'toAccountId': tid,
        'toAccount': (accounts_by_id.get(tid) or {}).get('title') if tid else None,
        'bookId': bid,
        'book': (books_by_id.get(bid) or {}).get('title') if bid else None,
        'remark': rec.get('remark'),
        'date': local.strftime('%Y-%m-%d'),
        'time': local.strftime('%H:%M'),
        'timestamp': rec.get('timestamp'),
        'modifyTp': rec.get('modifyTp'),
        'status': rec.get('status'),
        'syncStatus': rec.get('syncStatus'),
    }


# --------------------------------------------------------------------------- context

def load_context(kind, options, reader, realm_path):
    from icost_realm import capture
    rid = getattr(options, 'record_id', None)
    if not isinstance(rid, str) or not rid.strip() or len(rid) > 512:
        raise IcostError('INVALID_ARGUMENTS', 'A stable transfer record ID (pKey) is required')
    return capture({'action': 'writeContext', 'recordId': rid.strip()}, reader, realm_path)


# --------------------------------------------------------------------------- edit

def _resolve_active_transfer_account(accounts: list[dict], selector: str, currency: str, book_id: str | None) -> dict:
    candidates = [a for a in accounts if a.get('status') == 1 and not a.get('archived')
                  and not a.get('hidden') and not a.get('noUsedToRecord') and a.get('accountType') != 2]
    acct = resolve(candidates, selector)
    if (acct.get('currency') or 'CNY') != currency:
        raise IcostError('ACCOUNT_CURRENCY_MISMATCH',
                         f'Account currency {acct.get("currency")} must equal transfer currency {currency}')
    if book_id:
        scope = acct.get('preferBookKey')
        if scope not in (None, '') and (not isinstance(scope, str) or book_id not in scope.split(',')):
            raise IcostError('ACCOUNT_BOOK_MISMATCH', 'Account book scope does not include the target book')
    return acct


def plan_edit(options, ctx):
    rec = ctx.get('record')
    if rec is None:
        raise IcostError('NOT_FOUND', 'No record exists for that stable ID in the fresh snapshot')
    accounts_by_id = {a['id']: a for a in ctx.get('accounts', [])}
    old_from, old_to = ensure_simple_transfer(rec, accounts_by_id, ctx.get('savings') or [], 'edit')

    strip_marker = bool(getattr(options, 'strip_marker', False))
    if not any([
        getattr(options, 'amount', None) is not None,
        getattr(options, 'from_account', None) is not None,
        getattr(options, 'to_account', None) is not None,
        getattr(options, 'note', None) is not None,
        strip_marker,
        getattr(options, 'date', None) is not None,
        getattr(options, 'time', None) is not None,
        getattr(options, 'book', None) is not None,
        bool(getattr(options, 'clear_book', False)),
    ]):
        raise IcostError('INVALID_ARGUMENTS', 'transfer edit needs at least one option to change')
    if getattr(options, 'book', None) is not None and getattr(options, 'clear_book', False):
        raise IcostError('INVALID_ARGUMENTS', '--book and --clear-book are mutually exclusive')
    if getattr(options, 'note', None) is not None and (len(options.note) > 2000 or '\0' in options.note):
        raise IcostError('INVALID_NOTE', 'Note must be at most 2000 characters without NUL')
    if getattr(options, 'date', None) is not None:
        _parse_date(options.date)
    if getattr(options, 'time', None) is not None:
        _parse_time(options.time)

    cur = rec.get('currency') or 'CNY'
    old_amt_dec = _decimal_or_none(rec.get('amount'))
    if old_amt_dec is None or old_amt_dec <= 0:
        raise IcostError('INVALID_AMOUNT', 'Existing transfer amount is not valid')
    old_amt_str = _quantize(old_amt_dec, cur)

    if getattr(options, 'amount', None) is not None:
        new_amt_str, new_amt_dec = fixed_amount(options.amount, cur, allow_zero=False)
        if new_amt_dec == old_amt_dec:
            new_amt_str = rec.get('amount')
    else:
        new_amt_str, new_amt_dec = rec.get('amount'), old_amt_dec

    book_id = rec.get('bookId')
    if getattr(options, 'clear_book', False):
        book_id = None
    elif getattr(options, 'book', None) is not None:
        book = resolve_book_ref(active_books(ctx.get('books', [])), options.book)
        if (book['id'] == TEST_ID) != (book.get('title') == TEST_NAME):
            raise IcostError('WRITE_SCOPE_DENIED', 'Protected test book name and stable ID must still match')
        book_id = None if is_default_book(book) else book['id']

    new_from = (_resolve_active_transfer_account(ctx.get('accounts', []), options.from_account, cur, book_id)
                if getattr(options, 'from_account', None) is not None else old_from)
    new_to = (_resolve_active_transfer_account(ctx.get('accounts', []), options.to_account, cur, book_id)
              if getattr(options, 'to_account', None) is not None else old_to)

    if new_from['id'] == new_to['id']:
        raise IcostError('SAME_ACCOUNT_TRANSFER', 'Source and destination accounts must differ')
    if book_id:
        for acct in (new_from, new_to):
            scope = acct.get('preferBookKey')
            if scope not in (None, '') and (not isinstance(scope, str) or book_id not in scope.split(',')):
                raise IcostError('ACCOUNT_BOOK_MISMATCH', 'Account book scope does not include the target book')

    remark = rec.get('remark') or ''
    marker_stripped = False
    if strip_marker:
        if getattr(options, 'note', None) is not None:
            marker_stripped = (_strip_marker_prefix(remark) != remark)
            remark = options.note
        else:
            stripped = _strip_marker_prefix(remark)
            marker_stripped = (stripped != remark)
            remark = stripped
    elif getattr(options, 'note', None) is not None:
        marker = _marker_prefix(rec.get('remark'))
        remark = (marker + '\n' + options.note) if marker and options.note else (marker if marker else options.note)

    timestamp = rec['timestamp']
    if getattr(options, 'date', None) is not None or getattr(options, 'time', None) is not None:
        local = _local_time(timestamp)
        if getattr(options, 'time', None) is not None:
            d_val = _parse_date(options.date) if getattr(options, 'date', None) is not None else local.date()
            hh, mm = _parse_time(options.time)
            new_local = dt.datetime(d_val.year, d_val.month, d_val.day, hh, mm, 0, 0, tzinfo=TIMEZONE)
        else:
            d_val = _parse_date(options.date)
            new_local = local.replace(year=d_val.year, month=d_val.month, day=d_val.day)
        timestamp = round(new_local.timestamp() * 1000, 3)

    rec_sets = {}
    if new_amt_str != rec.get('amount'):
        rec_sets['price'] = new_amt_str
    if new_from['id'] != old_from['id']:
        rec_sets['fromAccountID'] = new_from['id']
    if new_to['id'] != old_to['id']:
        rec_sets['toAccountID'] = new_to['id']
    if remark != (rec.get('remark') or ''):
        rec_sets['remark'] = remark
    if timestamp != rec.get('timestamp'):
        rec_sets['timestamp'] = timestamp
    if (book_id or None) != (rec.get('bookId') or None):
        rec_sets['mutipleBookPkey'] = book_id

    if not rec_sets:
        raise IcostError('NO_CHANGE', 'Nothing would change: the transfer already matches the requested values')

    now = now_ms()
    rec_sets['modifyTp'] = now
    rec_sets['syncStatus'] = 0

    expect_rec = _record_lock_fields(rec)
    expect_rec['transferType'] = 0
    expect_rec['fromAccountID'] = old_from['id']
    expect_rec['toAccountID'] = old_to['id']

    ops = [tx_update('ICRecordModel', rec['id'], expect_rec, rec_sets)]

    # Recompute net balance deltas across old/new from/to accounts using each account's latest type=2 anchor
    old_ts = rec['timestamp']
    old_contrib: dict[str, Decimal] = {}
    new_contrib: dict[str, Decimal] = {}
    for aid, sign in ((old_from['id'], -1), (old_to['id'], 1)):
        if is_after_anchor(old_ts, rec['id'], account_latest_anchor(ctx, aid)):
            old_contrib[aid] = old_contrib.get(aid, Decimal(0)) + (old_amt_dec * sign)
    for aid, sign in ((new_from['id'], -1), (new_to['id'], 1)):
        if is_after_anchor(timestamp, rec['id'], account_latest_anchor(ctx, aid)):
            new_contrib[aid] = new_contrib.get(aid, Decimal(0)) + (new_amt_dec * sign)

    acct_objs = {old_from['id']: old_from, old_to['id']: old_to, new_from['id']: new_from, new_to['id']: new_to}
    acct_deltas: dict[str, Decimal] = {
        aid: new_contrib.get(aid, Decimal(0)) - old_contrib.get(aid, Decimal(0))
        for aid in acct_objs
    }
    expected_account_prices = {}
    account_impact = []
    changes = []

    before_proj = _project_transfer(rec, ctx)
    after_rec = dict(rec)
    after_rec.update({
        'amount': new_amt_str, 'fromAccountId': new_from['id'], 'toAccountId': new_to['id'],
        'remark': remark, 'timestamp': timestamp, 'bookId': book_id, 'modifyTp': now, 'syncStatus': 0,
    })
    after_proj = _project_transfer(after_rec, ctx)

    for key, label in (('amount', 'amount'), ('fromAccount', 'fromAccount'), ('toAccount', 'toAccount'),
                       ('book', 'book'), ('remark', 'remark'), ('date', 'date'), ('time', 'time')):
        if before_proj.get(key) != after_proj.get(key):
            changes.append({'field': label, 'from': before_proj.get(key), 'to': after_proj.get(key)})

    pre_anchor_untouched = []
    for aid, delta in sorted(acct_deltas.items()):
        acct = acct_objs[aid]
        raw_dec = _decimal_or_none(acct.get('rawPrice'))
        if raw_dec is None:
            raise IcostError('ACCOUNT_BALANCE_UNREADABLE', f'Account {acct.get("title")} rawPrice is unreadable')
        new_price = _quantize(raw_dec + delta, cur)
        if delta != 0:
            ops.append(tx_update('ICAssetModel', aid, {'price': acct['rawPrice']}, {'price': new_price}))
            expected_account_prices[aid] = new_price
            changes.append({'field': f'account:{acct["title"]}:rawPrice', 'from': acct['rawPrice'], 'to': new_price})
        else:
            expected_account_prices[aid] = acct['rawPrice']
            if not is_after_anchor(old_ts, rec['id'], account_latest_anchor(ctx, aid)) and not is_after_anchor(timestamp, rec['id'], account_latest_anchor(ctx, aid)):
                pre_anchor_untouched.append(acct.get('title') or aid)
        account_impact.append({
            'accountId': aid, 'account': acct.get('title'), 'currency': cur,
            'rawPriceBefore': acct['rawPrice'], 'delta': _quantize(delta, cur),
            'projectedRawPrice': new_price,
        })

    warnings = ['Transfer edit updates ICRecordModel and affected post-anchor account rawPrices atomically in one tx']
    if marker_stripped:
        warnings.append('The leading icost-cli request marker is stripped from the remark (--strip-marker); idempotency anchor will be removed')
    if pre_anchor_untouched:
        warnings.append('Transfer timestamp stays on or before latest type=2 anchor for ' + ', '.join(sorted(pre_anchor_untouched)) + '; rawPrice unchanged')

    payload = {'kind': 'transfer-edit', 'targetId': rec['id'], 'before': before_proj, 'after': {
        'amount': new_amt_str, 'fromAccountId': new_from['id'], 'toAccountId': new_to['id'],
        'remark': remark, 'timestamp': timestamp, 'bookId': book_id,
    }}
    return {
        'kind': 'transfer-edit', 'targetId': rec['id'],
        'target': {'type': 'transfer', 'id': rec['id']},
        'planHash': _plan_hash(payload),
        'before': before_proj,
        'after': after_proj,
        'changes': changes,
        'warnings': warnings,
        'accountImpact': account_impact,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'recordId': rec['id']},
        'expectRecord': after_proj,
        'expectAccountPrices': expected_account_prices,
    }


# --------------------------------------------------------------------------- delete

def plan_delete(options, ctx):
    rec = ctx.get('record')
    if rec is None:
        raise IcostError('NOT_FOUND', 'No record exists for that stable ID in the fresh snapshot')
    accounts_by_id = {a['id']: a for a in ctx.get('accounts', [])}
    from_acct, to_acct = ensure_simple_transfer(rec, accounts_by_id, ctx.get('savings') or [], 'delete')

    cur = rec.get('currency') or 'CNY'
    amt_dec = _decimal_or_none(rec.get('amount'))
    if amt_dec is None or amt_dec <= 0:
        raise IcostError('INVALID_AMOUNT', 'Transfer amount is invalid')

    now = now_ms()
    expect_rec = _record_lock_fields(rec)
    expect_rec['transferType'] = 0
    expect_rec['fromAccountID'] = from_acct['id']
    expect_rec['toAccountID'] = to_acct['id']
    ops = [tx_update('ICRecordModel', rec['id'], expect_rec,
                     {'status': 2, 'syncStatus': 0, 'modifyTp': now})]

    from_raw = _decimal_or_none(from_acct.get('rawPrice'))
    to_raw = _decimal_or_none(to_acct.get('rawPrice'))
    if from_raw is None or to_raw is None:
        raise IcostError('ACCOUNT_BALANCE_UNREADABLE', 'Transfer account rawPrice is unreadable')

    rec_ts = rec.get('timestamp') or 0
    from_after = is_after_anchor(rec_ts, rec['id'], account_latest_anchor(ctx, from_acct['id']))
    to_after = is_after_anchor(rec_ts, rec['id'], account_latest_anchor(ctx, to_acct['id']))

    from_delta = amt_dec if from_after else Decimal(0)
    to_delta = -amt_dec if to_after else Decimal(0)
    new_from_price = _quantize(from_raw + from_delta, cur) if from_after else from_acct['rawPrice']
    new_to_price = _quantize(to_raw + to_delta, cur) if to_after else to_acct['rawPrice']

    changes = [{'field': 'status', 'from': rec.get('status'), 'to': 2}]
    if from_after:
        ops.append(tx_update('ICAssetModel', from_acct['id'], {'price': from_acct['rawPrice']}, {'price': new_from_price}))
        changes.append({'field': f'account:{from_acct["title"]}:rawPrice', 'from': from_acct['rawPrice'], 'to': new_from_price})
    if to_after:
        ops.append(tx_update('ICAssetModel', to_acct['id'], {'price': to_acct['rawPrice']}, {'price': new_to_price}))
        changes.append({'field': f'account:{to_acct["title"]}:rawPrice', 'from': to_acct['rawPrice'], 'to': new_to_price})

    before_proj = _project_transfer(rec, ctx)
    after_proj = dict(before_proj)
    after_proj['status'] = 2
    after_proj['modifyTp'] = now
    after_proj['syncStatus'] = 0

    account_impact = [
        {'role': 'from', 'accountId': from_acct['id'], 'account': from_acct['title'], 'currency': cur,
         'rawPriceBefore': from_acct['rawPrice'], 'delta': _quantize(from_delta, cur), 'projectedRawPrice': new_from_price},
        {'role': 'to', 'accountId': to_acct['id'], 'account': to_acct['title'], 'currency': cur,
         'rawPriceBefore': to_acct['rawPrice'], 'delta': _quantize(to_delta, cur), 'projectedRawPrice': new_to_price},
    ]
    warnings = ['Soft delete sets status=2, syncStatus=0 and reverses post-anchor account balances; iCost purges the row on next launch with sync ON']
    pre_anchor_names = [a['title'] for ok, a in ((from_after, from_acct), (to_after, to_acct)) if not ok]
    if pre_anchor_names:
        warnings.append('Transfer is on or before latest type=2 anchor for ' + ', '.join(sorted(pre_anchor_names)) + '; rawPrice unchanged')

    payload = {'kind': 'transfer-delete', 'targetId': rec['id'], 'before': before_proj, 'after': {'status': 2}}
    return {
        'kind': 'transfer-delete', 'targetId': rec['id'],
        'target': {'type': 'transfer', 'id': rec['id']},
        'planHash': _plan_hash(payload),
        'before': before_proj,
        'after': after_proj,
        'changes': changes,
        'warnings': warnings,
        'accountImpact': account_impact,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'recordId': rec['id']},
        'expectRecord': after_proj,
        'expectAccountPrices': {from_acct['id']: new_from_price, to_acct['id']: new_to_price},
    }


# --------------------------------------------------------------------------- dispatch & readback

def plan(kind, options, ctx):
    if kind == 'transfer-edit':
        return plan_edit(options, ctx)
    if kind == 'transfer-delete':
        return plan_delete(options, ctx)
    raise IcostError('INTERNAL_ERROR', f'Unknown transfer kind {kind}')


def verify(plan_obj, data):
    rec = data.get('record')
    exp = plan_obj['expectRecord']
    diffs = []
    if not rec:
        diffs.append({'field': 'record', 'expected': exp['id'], 'actual': None})
    else:
        for f_rec, f_exp in (('amount', 'amount'), ('remark', 'remark'), ('status', 'status'), ('syncStatus', 'syncStatus')):
            if rec.get(f_rec) != exp.get(f_exp):
                diffs.append({'field': f_rec, 'expected': exp.get(f_exp), 'actual': rec.get(f_rec)})
        for f_rec, f_exp in (('fromAccountId', 'fromAccountId'), ('toAccountId', 'toAccountId'), ('bookId', 'bookId')):
            if (rec.get(f_rec) or None) != (exp.get(f_exp) or None):
                diffs.append({'field': f_rec, 'expected': exp.get(f_exp) or None, 'actual': rec.get(f_rec) or None})
        if float(rec.get('timestamp') or 0) != float(exp.get('timestamp') or 0):
            diffs.append({'field': 'timestamp', 'expected': exp.get('timestamp'), 'actual': rec.get('timestamp')})
        if float(rec.get('modifyTp') or 0) != float(exp.get('modifyTp') or 0):
            diffs.append({'field': 'modifyTp', 'expected': exp.get('modifyTp'), 'actual': rec.get('modifyTp')})

    accts_by_id = {a['id']: a for a in data.get('accounts', [])}
    for aid, wanted in plan_obj['expectAccountPrices'].items():
        got = (accts_by_id.get(aid) or {}).get('rawPrice')
        if got != wanted:
            diffs.append({'field': f'account:{aid}.rawPrice', 'expected': wanted, 'actual': got})

    return not diffs, {'record': rec, 'accounts': {aid: accts_by_id.get(aid) for aid in plan_obj['expectAccountPrices']}}, diffs
