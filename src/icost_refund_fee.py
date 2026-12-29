"""Refund (type=5) and transfer fee (type=3, transferType=1) ledger and guarded writes (v0.9).

Verified against iCost 4.7.0 (schema 25101000101, Realm format 23) and 6 real type=5
refund groups + 32 real transferType=1 fee pairs:
  * Refund protocol (`ICRecordRefundManager.refundRecordToAsset` / `cancelRefundWithRecord`):
      - Origin (type=0): `refundPrice` stores cumulative refunded decimal text;
        `refundRelatedPkey` stores a group UUID (or comma-separated UUIDs for multiple
        refunds on the same origin); `refundStatusType=0`. Origin `price` does NOT change.
      - Refund record (`type=5`, `refundStatusType=0`): `price`=refund amount,
        `accountID`=destination account, `typePkey`=origin categoryId,
        `typeIconTitle="退款入账"`, `typeIconName="退款"`, `mutipleBookPkey`=origin bookId,
        `refundRelatedPkey`=new group UUID, `refundRemark`=note.
      - Account balance: origin account is unchanged; destination `accountID += price`
        ONLY when refund timestamp is after that account's latest type=2 anchor.
  * Fee protocol (`type=3, transferType=1`):
      - Supported on plain same-currency transfers (`type=3, transferType=0`) without
        claim/refund/discount/installment/combination/saving/debt linkage.
      - Main transfer stores `feePrice`, `feeRelatedPkey` (=partner pKey), `feeInAssetPkey`.
      - Partner fee row (`type=3, transferType=1`) stores `price`, `accountID` (=fee account),
        `fromAccountID=null`, `toAccountID=null`, `typePkey=null`,
        `typeIconTitle="转账手续费"`, `typeIconName="转账"`, `timestamp = main.timestamp + 1 ms`.
      - Account balance: fee `accountID -= price` ONLY when fee timestamp is after that
        account's latest type=2 anchor.
      - Ordinary type=0/1 records and cross-currency fees are rejected with explicit guardrails.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import json
import re
import uuid

from icost_currencies import CURRENCY_DIGITS
from icost_reader import IcostError
from icost_realm import (_decimal_or_none, _parse_date, _parse_time, _plan_hash,
                         _record_lock_fields, fixed_amount, tx_create, tx_update)
from icost_reconcile import _parse_date_range, _quantize, account_latest_anchor, is_after_anchor
from icost_reimburse import _deterministic_pkey, _record_defaults
from icost_requests import TIMEZONE, active_books, is_default_book, resolve, resolve_book_ref, same_book_id
from icost_transfer import _saving_linked_record_ids
import icost_realm as _realm_module


def now_ms():
    return _realm_module.now_ms()


UUID_RE = re.compile(r'^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$')
KINDS = ('refund-create', 'refund-delete', 'fee-set', 'fee-delete')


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


def _active_non_debt_account(accounts: list[dict], selector: str, currency: str, book_id: str | None) -> dict:
    candidates = [a for a in accounts if a.get('status') == 1 and not a.get('archived')
                  and not a.get('hidden') and not a.get('noUsedToRecord')
                  and a.get('accountType') != 2]
    acct = resolve(candidates, selector)
    if (acct.get('currency') or 'CNY') != currency:
        raise IcostError('ACCOUNT_CURRENCY_MISMATCH',
                         f'Account currency {acct.get("currency")} must equal {currency}')
    if book_id:
        scope = acct.get('preferBookKey')
        if scope not in (None, '') and (not isinstance(scope, str) or book_id not in scope.split(',')):
            raise IcostError('ACCOUNT_BOOK_MISMATCH', 'Account book scope does not include the record book')
    return acct


# --------------------------------------------------------------------------- read-only: refund list / show

def _refund_tokens(rec: dict) -> list[str]:
    raw = (rec.get('financialContext') or {}).get('refundRelatedPkey') or ''
    return [t.strip() for t in str(raw).split(',') if t.strip()]


def _project_refund_record(rec: dict, accounts_by_id: dict, categories_by_id: dict, books_by_id: dict) -> dict:
    ctx = rec.get('financialContext') or {}
    aid = rec.get('accountId') or None
    bid = rec.get('bookId') or None
    cid = rec.get('categoryId') or None
    ts = rec.get('timestamp') or 0
    local = dt.datetime.fromtimestamp(ts / 1000, TIMEZONE)
    return {
        'id': rec.get('id'),
        'type': rec.get('type'),
        'amount': rec.get('amount'),
        'currency': rec.get('currency'),
        'refundPrice': ctx.get('refundPrice'),
        'refundRelatedPkey': ctx.get('refundRelatedPkey'),
        'refundStatusType': ctx.get('refundStatusType') or 0,
        'accountId': aid,
        'account': (accounts_by_id.get(aid) or {}).get('title') if aid else None,
        'bookId': bid,
        'book': (books_by_id.get(bid) or {}).get('title') if bid else None,
        'categoryId': cid,
        'category': (categories_by_id.get(cid) or {}).get('title') if cid else rec.get('categoryIconTitle'),
        'remark': rec.get('remark'),
        'date': local.strftime('%Y-%m-%d'),
        'time': local.strftime('%H:%M:%S'),
        'timestamp': ts,
        'status': rec.get('status'),
        'syncStatus': rec.get('syncStatus'),
    }


def _build_refund_groups(records: list[dict], accounts_by_id: dict, categories_by_id: dict,
                         books_by_id: dict) -> list[dict]:
    active = [r for r in records if r.get('status') in (0, 1)]
    token_to_recs: dict[str, list[dict]] = {}
    orphan_rows: list[dict] = []

    for r in active:
        tokens = _refund_tokens(r)
        rp = _decimal_or_none((r.get('financialContext') or {}).get('refundPrice'))
        if tokens:
            for tok in tokens:
                token_to_recs.setdefault(tok, []).append(r)
        elif r.get('type') == 5 or (rp is not None and rp != 0):
            orphan_rows.append(r)

    # Union-Find across tokens so multi-refund origins (comma-separated tokens) merge into one group.
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x

    def union(a: str, b: str):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for r in active:
        toks = _refund_tokens(r)
        for t in toks:
            parent.setdefault(t, t)
        for t in toks[1:]:
            union(toks[0], t)

    clusters: dict[str, dict[str, dict]] = {}
    cluster_tokens: dict[str, list[str]] = {}
    for tok, recs in sorted(token_to_recs.items()):
        root = find(tok)
        slot = clusters.setdefault(root, {})
        cluster_tokens.setdefault(root, [])
        if tok not in cluster_tokens[root]:
            cluster_tokens[root].append(tok)
        for r in recs:
            slot[r['id']] = r

    groups = []
    for root, rec_map in clusters.items():
        members = sorted(rec_map.values(), key=lambda r: (r.get('timestamp') or 0, r.get('id') or ''))
        origins = [m for m in members if m.get('type') != 5]
        refunds = [m for m in members if m.get('type') == 5]
        cur = members[0].get('currency') or 'CNY'
        orig = origins[0] if len(origins) == 1 else None
        orig_amt = (_decimal_or_none(orig.get('amount')) or Decimal(0)) if orig else Decimal(0)
        orig_rp = (_decimal_or_none((orig.get('financialContext') or {}).get('refundPrice')) or Decimal(0)) if orig else Decimal(0)
        ref_sum = sum(((_decimal_or_none(x.get('amount')) or Decimal(0)) for x in refunds), Decimal(0))
        if len(origins) == 1 and refunds:
            grp_status = 'matched' if orig_rp == ref_sum else 'mismatch'
        else:
            grp_status = 'orphan'
        proj_origins = [_project_refund_record(m, accounts_by_id, categories_by_id, books_by_id) for m in origins]
        proj_refunds = [_project_refund_record(m, accounts_by_id, categories_by_id, books_by_id) for m in refunds]
        primary = proj_refunds[-1] if proj_refunds else proj_origins[0]
        groups.append({
            'groupKey': ','.join(sorted(cluster_tokens[root])),
            'tokens': sorted(cluster_tokens[root]),
            'status': grp_status,
            'currency': cur,
            'originId': orig.get('id') if orig else None,
            'originalAmount': _quantize(orig_amt, cur) if orig else None,
            'recordedRefundPrice': _quantize(orig_rp, cur) if orig else None,
            'refundSum': _quantize(ref_sum, cur),
            'netAmount': _quantize(orig_amt - ref_sum, cur) if orig else None,
            'refundCount': len(proj_refunds),
            'origins': proj_origins,
            'refunds': proj_refunds,
            'date': primary['date'],
            'timestamp': primary['timestamp'],
            'bookId': (proj_origins[0]['bookId'] if proj_origins else primary['bookId']),
            'book': (proj_origins[0]['book'] if proj_origins else primary['book']),
        })

    for r in orphan_rows:
        proj = _project_refund_record(r, accounts_by_id, categories_by_id, books_by_id)
        cur = r.get('currency') or 'CNY'
        amt = _decimal_or_none(r.get('amount')) or Decimal(0)
        is_ref = r.get('type') == 5
        groups.append({
            'groupKey': r.get('id'),
            'tokens': [],
            'status': 'orphan',
            'currency': cur,
            'originId': None if is_ref else r.get('id'),
            'originalAmount': None if is_ref else _quantize(amt, cur),
            'recordedRefundPrice': proj.get('refundPrice'),
            'refundSum': _quantize(amt, cur) if is_ref else '0',
            'netAmount': None,
            'refundCount': 1 if is_ref else 0,
            'origins': [] if is_ref else [proj],
            'refunds': [proj] if is_ref else [],
            'date': proj['date'],
            'timestamp': proj['timestamp'],
            'bookId': proj['bookId'],
            'book': proj['book'],
        })

    groups.sort(key=lambda g: (-(g['timestamp'] or 0), g['groupKey']))
    return groups


def format_refund_list(data: dict, *, status: str = 'all', book: str | None = None,
                       account: str | None = None, from_date: str | None = None,
                       to_date: str | None = None) -> dict:
    if status not in ('all', 'matched', 'orphan', 'mismatch'):
        raise IcostError('INVALID_ARGUMENTS', f'Unsupported refund status filter: {status}')
    from_ms, to_ms = _parse_date_range(from_date, to_date)
    books_by_id = {b['id']: b for b in data.get('books', [])}
    accounts_by_id = {a['id']: a for a in data.get('accounts', [])}
    categories_by_id = {c['id']: c for c in data.get('categories', [])}
    selected_book = resolve_book_ref(active_books(data.get('books', [])), book) if book else None
    book_id = (None if is_default_book(selected_book) else selected_book['id']) if selected_book else None
    acct_id = resolve([a for a in data.get('accounts', []) if a.get('status') == 1], account)['id'] if account else None

    groups = _build_refund_groups(data.get('records', []), accounts_by_id, categories_by_id, books_by_id)
    filtered = []
    for g in groups:
        if status != 'all' and g['status'] != status:
            continue
        members = g['origins'] + g['refunds']
        if selected_book is not None and not any(same_book_id(m.get('bookId'), book_id) for m in members):
            continue
        if acct_id is not None and not any(m.get('accountId') == acct_id for m in members):
            continue
        if from_ms is not None and not any((m.get('timestamp') or 0) >= from_ms for m in members):
            continue
        if to_ms is not None and not any((m.get('timestamp') or 0) < to_ms for m in members):
            continue
        filtered.append(g)

    totals_by_cur: dict[str, Decimal] = {}
    for g in filtered:
        cur = g['currency']
        totals_by_cur[cur] = totals_by_cur.get(cur, Decimal(0)) + (_decimal_or_none(g['refundSum']) or Decimal(0))

    return {
        'readOnly': True,
        'fetchMode': data.get('fetchMode', 'fullAudit'),
        'summary': {
            'totalGroups': len(filtered),
            'totalRefundRecords': sum(g['refundCount'] for g in filtered),
            'matchedCount': sum(1 for g in filtered if g['status'] == 'matched'),
            'mismatchCount': sum(1 for g in filtered if g['status'] == 'mismatch'),
            'orphanCount': sum(1 for g in filtered if g['status'] == 'orphan'),
            'totalRefundByCurrency': {c: _quantize(v, c) for c, v in sorted(totals_by_cur.items())},
        },
        'groups': filtered,
    }


def format_refund_show(data: dict, target: str) -> dict:
    if not isinstance(target, str) or not target.strip():
        raise IcostError('INVALID_ARGUMENTS', 'Refund ID, origin ID, or refundRelatedPkey is required')
    t = target.strip()
    books_by_id = {b['id']: b for b in data.get('books', [])}
    accounts_by_id = {a['id']: a for a in data.get('accounts', [])}
    categories_by_id = {c['id']: c for c in data.get('categories', [])}
    groups = _build_refund_groups(data.get('records', []), accounts_by_id, categories_by_id, books_by_id)
    for g in groups:
        if t in g['tokens'] or g['groupKey'] == t or any(m['id'] == t for m in g['origins'] + g['refunds']):
            return {'readOnly': True, 'group': g}
    raise IcostError('REFUND_NOT_FOUND', f'No refund group matches {target!r}')


# --------------------------------------------------------------------------- read-only: fee list / show

def _build_fee_items(records: list[dict], accounts_by_id: dict, books_by_id: dict) -> list[dict]:
    active = [r for r in records if r.get('status') in (0, 1)]
    by_id = {r['id']: r for r in active}
    seen_fee_ids = set()
    items = []

    def _proj_side(r: dict | None) -> dict | None:
        if r is None:
            return None
        aid = r.get('accountId') or None
        fid = r.get('fromAccountId') or None
        tid = r.get('toAccountId') or None
        bid = r.get('bookId') or None
        ts = r.get('timestamp') or 0
        local = dt.datetime.fromtimestamp(ts / 1000, TIMEZONE)
        return {
            'id': r.get('id'),
            'type': r.get('type'),
            'transferType': (r.get('financialContext') or {}).get('transferType') or 0,
            'amount': r.get('amount'),
            'currency': r.get('currency'),
            'accountId': aid,
            'account': (accounts_by_id.get(aid) or {}).get('title') if aid else None,
            'fromAccountId': fid,
            'fromAccount': (accounts_by_id.get(fid) or {}).get('title') if fid else None,
            'toAccountId': tid,
            'toAccount': (accounts_by_id.get(tid) or {}).get('title') if tid else None,
            'bookId': bid,
            'book': (books_by_id.get(bid) or {}).get('title') if bid else None,
            'date': local.strftime('%Y-%m-%d'),
            'time': local.strftime('%H:%M:%S'),
            'timestamp': ts,
        }

    for r in active:
        ctx = r.get('financialContext') or {}
        fk = ctx.get('feeRelatedPkey') or ''
        fp = _decimal_or_none(ctx.get('feePrice'))
        if not fk and (fp is None or fp == 0):
            continue
        partner = by_id.get(fk) if fk else None
        if partner is not None:
            seen_fee_ids.add(partner['id'])
        in_asset = ctx.get('feeInAssetPkey') or None
        issues = []
        if not fk:
            issues.append('missing-feeRelatedPkey')
        elif partner is None:
            issues.append('missing-fee-partner')
        else:
            p_ctx = partner.get('financialContext') or {}
            if partner.get('type') != 3 or (p_ctx.get('transferType') or 0) != 1:
                issues.append('partner-not-transferType-1')
            part_amt = _decimal_or_none(partner.get('amount'))
            if fp is not None and part_amt is not None and fp != part_amt:
                issues.append('feePrice-amount-mismatch')
            if in_asset and partner.get('accountId') and in_asset != partner.get('accountId'):
                issues.append('feeInAssetPkey-differs-from-partner-accountId')
        status = 'matched' if not issues else ('dangling' if partner is None else 'warning')
        main_p = _proj_side(r)
        fee_p = _proj_side(partner)
        items.append({
            'mainId': r.get('id'),
            'feeId': partner.get('id') if partner else (fk or None),
            'status': status,
            'issues': issues,
            'currency': r.get('currency'),
            'feeAmount': (partner.get('amount') if partner else ctx.get('feePrice')),
            'feePriceField': ctx.get('feePrice'),
            'feeInAssetPkey': in_asset,
            'feeAccountId': (partner.get('accountId') if partner else in_asset),
            'feeAccount': (accounts_by_id.get((partner.get('accountId') if partner else in_asset) or '') or {}).get('title'),
            'main': main_p,
            'fee': fee_p,
            'date': (fee_p or main_p)['date'],
            'timestamp': (fee_p or main_p)['timestamp'],
        })

    for r in active:
        ctx = r.get('financialContext') or {}
        if r.get('type') == 3 and (ctx.get('transferType') or 0) == 1 and r.get('id') not in seen_fee_ids:
            fee_p = _proj_side(r)
            items.append({
                'mainId': None,
                'feeId': r.get('id'),
                'status': 'orphan',
                'issues': ['orphan-fee-record'],
                'currency': r.get('currency'),
                'feeAmount': r.get('amount'),
                'feePriceField': None,
                'feeInAssetPkey': None,
                'feeAccountId': r.get('accountId'),
                'feeAccount': (accounts_by_id.get(r.get('accountId') or '') or {}).get('title'),
                'main': None,
                'fee': fee_p,
                'date': fee_p['date'],
                'timestamp': fee_p['timestamp'],
            })

    items.sort(key=lambda x: (-(x['timestamp'] or 0), x['feeId'] or x['mainId'] or ''))
    return items


def format_fee_list(data: dict, *, book: str | None = None, account: str | None = None,
                    from_date: str | None = None, to_date: str | None = None) -> dict:
    from_ms, to_ms = _parse_date_range(from_date, to_date)
    books_by_id = {b['id']: b for b in data.get('books', [])}
    accounts_by_id = {a['id']: a for a in data.get('accounts', [])}
    selected_book = resolve_book_ref(active_books(data.get('books', [])), book) if book else None
    book_id = (None if is_default_book(selected_book) else selected_book['id']) if selected_book else None
    acct_id = resolve([a for a in data.get('accounts', []) if a.get('status') == 1], account)['id'] if account else None

    items = _build_fee_items(data.get('records', []), accounts_by_id, books_by_id)
    filtered = []
    for item in items:
        sides = [s for s in (item['main'], item['fee']) if s is not None]
        if selected_book is not None and not any(same_book_id(s.get('bookId'), book_id) for s in sides):
            continue
        if acct_id is not None and not any(acct_id in (s.get('accountId'), s.get('fromAccountId'), s.get('toAccountId')) for s in sides):
            continue
        if from_ms is not None and not any((s.get('timestamp') or 0) >= from_ms for s in sides):
            continue
        if to_ms is not None and not any((s.get('timestamp') or 0) < to_ms for s in sides):
            continue
        filtered.append(item)

    totals_by_cur: dict[str, Decimal] = {}
    for item in filtered:
        cur = item['currency'] or 'CNY'
        amt = _decimal_or_none(item['feeAmount']) or Decimal(0)
        totals_by_cur[cur] = totals_by_cur.get(cur, Decimal(0)) + amt

    return {
        'readOnly': True,
        'fetchMode': data.get('fetchMode', 'fullAudit'),
        'summary': {
            'totalPairs': len(filtered),
            'matchedCount': sum(1 for x in filtered if x['status'] == 'matched'),
            'warningCount': sum(1 for x in filtered if x['status'] == 'warning'),
            'danglingCount': sum(1 for x in filtered if x['status'] == 'dangling'),
            'orphanCount': sum(1 for x in filtered if x['status'] == 'orphan'),
            'totalFeeByCurrency': {c: _quantize(v, c) for c, v in sorted(totals_by_cur.items())},
        },
        'items': filtered,
    }


def format_fee_show(data: dict, target: str) -> dict:
    if not isinstance(target, str) or not target.strip():
        raise IcostError('INVALID_ARGUMENTS', 'Main transfer ID or fee record ID is required')
    t = target.strip()
    books_by_id = {b['id']: b for b in data.get('books', [])}
    accounts_by_id = {a['id']: a for a in data.get('accounts', [])}
    items = _build_fee_items(data.get('records', []), accounts_by_id, books_by_id)
    for item in items:
        if item['mainId'] == t or item['feeId'] == t:
            return {'readOnly': True, 'item': item}
    raise IcostError('FEE_NOT_FOUND', f'No fee record or fee-linked transfer matches {target!r}')


# --------------------------------------------------------------------------- context

def load_context(kind, options, reader, realm_path):
    from icost_realm import capture
    target = getattr(options, 'target', None)
    if not isinstance(target, str) or not target.strip() or len(target) > 512:
        raise IcostError('INVALID_ARGUMENTS', 'A valid record ID is required')
    t = target.strip()
    if kind == 'refund-delete':
        from icost_realm import _raw_capture
        if reader is _raw_capture and UUID_RE.fullmatch(t):
            return capture({'action': 'writeContext', 'recordId': t, 'refundFallbackKey': t}, reader, realm_path)
        first = capture({'action': 'writeContext', 'recordId': t}, reader, realm_path)
        if first['data'].get('record') is None and UUID_RE.fullmatch(t):
            return capture({'action': 'writeContext', 'refundKey': t}, reader, realm_path)
        return first
    if kind == 'fee-set':
        return capture({'action': 'writeContext', 'recordId': t, 'feeKey': t, 'includeRecordPkeys': True},
                       reader, realm_path)
    if kind == 'fee-delete':
        return capture({'action': 'writeContext', 'recordId': t, 'feeKey': t}, reader, realm_path)
    if kind == 'refund-create':
        return capture({'action': 'writeContext', 'recordId': t, 'includeRecordPkeys': True}, reader, realm_path)
    return capture({'action': 'writeContext', 'recordId': t}, reader, realm_path)


# --------------------------------------------------------------------------- write: refund create / delete

def _ensure_refund_origin_eligible(rec: dict):
    if rec.get('status') not in (0, 1):
        raise IcostError('RECORD_NOT_ACTIVE', 'Only active records (status 0/1) can be refunded')
    if rec.get('type') != 0:
        raise IcostError('REFUND_UNSUPPORTED_RECORD',
                         'Only type=0 expense records can be refunded directly via CLI')
    ctx = rec.get('financialContext') or {}
    if rec.get('fromAccountId') not in (None, '') or rec.get('toAccountId') not in (None, ''):
        raise IcostError('REFUND_UNSUPPORTED_RECORD', 'Origin record carries from/to account linkage')
    for field in ('claimId', 'feeRelatedPkey', 'discountRelatedPkey',
                  'installmentPKey', 'originalInstallmentPKey', 'combinationRelatedPkey',
                  'autoAccountKey', 'extraPrice'):
        if ctx.get(field) not in (None, ''):
            raise IcostError('REFUND_UNSUPPORTED_RECORD',
                             f'Origin record carries complex context field {field}; handle in iCost App')
    for field in ('claimStatusType', 'refundStatusType', 'transferType', 'combinationFlag',
                  'totalInstallmentCount', 'currentInstallmentIndex'):
        if ctx.get(field) not in (0, None):
            raise IcostError('REFUND_UNSUPPORTED_RECORD',
                             f'Origin record carries non-default {field}={ctx.get(field)}')
    for field in ('isCustomClaim', 'isOriginInstallment', 'isAutoRecord', 'isNotCountAsset'):
        if ctx.get(field) is True:
            raise IcostError('REFUND_UNSUPPORTED_RECORD', f'Origin record carries {field}=true')
    fee_val = _decimal_or_none(ctx.get('feePrice'))
    if ctx.get('feePrice') not in (None, '') and (fee_val is None or fee_val != 0):
        raise IcostError('REFUND_UNSUPPORTED_RECORD', 'Origin record carries a feePrice')


def plan_refund_create(options, ctx):
    rec = ctx.get('record')
    if rec is None:
        raise IcostError('NOT_FOUND', 'No record exists for that stable ID')
    _ensure_refund_origin_eligible(rec)

    cur = rec.get('currency') or 'CNY'
    orig_dec = _decimal_or_none(rec.get('amount'))
    if orig_dec is None or orig_dec <= 0:
        raise IcostError('INVALID_AMOUNT', 'Origin expense amount is not valid')

    refund_group = [m for m in (ctx.get('refundGroup') or []) if m.get('status') in (0, 1)]
    active_refunds = [m for m in refund_group if m.get('type') == 5]
    existing_sum = sum(((_decimal_or_none(m.get('amount')) or Decimal(0)) for m in active_refunds), Decimal(0))
    recorded_rp = _decimal_or_none((rec.get('financialContext') or {}).get('refundPrice')) or Decimal(0)
    already_refunded = max(existing_sum, recorded_rp)
    remaining = orig_dec - already_refunded
    if remaining <= 0:
        raise IcostError('ALREADY_REFUNDED', 'This expense is already fully refunded')

    if getattr(options, 'amount', None) is not None:
        ref_text, ref_dec = fixed_amount(options.amount, cur, allow_zero=False)
        if ref_dec > remaining:
            raise IcostError('REFUND_EXCEEDS_REMAINING',
                             f'Refund amount {ref_text} exceeds remaining refundable amount {_quantize(remaining, cur)}')
    else:
        ref_dec = remaining
        ref_text = _quantize(ref_dec, cur)

    to_selector = getattr(options, 'to_account', None) or rec.get('accountId')
    if not to_selector:
        raise IcostError('ACCOUNT_REQUIRED', 'Origin expense has no account; pass --to-account')
    to_acct = _active_non_debt_account(ctx.get('accounts', []), to_selector, cur, rec.get('bookId'))

    if getattr(options, 'date', None) is not None:
        _parse_date(options.date)
    if getattr(options, 'time', None) is not None:
        _parse_time(options.time)
    note = getattr(options, 'note', '') or ''
    if len(note) > 2000 or '\0' in note:
        raise IcostError('INVALID_NOTE', 'Note must be at most 2000 characters without NUL')

    now = now_ms()
    if getattr(options, 'date', None) is not None or getattr(options, 'time', None) is not None:
        refund_ts = _resolve_timestamp(options)
    else:
        refund_ts = max(now, (rec.get('timestamp') or 0) + 1.0)
    if refund_ts < (rec.get('timestamp') or 0):
        raise IcostError('INVALID_DATE', 'Refund timestamp cannot be earlier than the original expense timestamp')

    old_rk = ((rec.get('financialContext') or {}).get('refundRelatedPkey') or '').strip()
    seed = {
        'origId': rec['id'], 'toAccountId': to_acct['id'], 'amount': ref_text,
        'oldRk': old_rk, 'dateOpt': getattr(options, 'date', None), 'timeOpt': getattr(options, 'time', None),
        'note': note,
    }
    used_pkeys = set(ctx.get('existingRecordPkeys') or [])
    used_pkeys.update(m.get('id') for m in (ctx.get('refundGroup') or []) if m.get('id'))
    used_rks = set(ctx.get('existingRefundKeys') or [])
    for m in (ctx.get('refundGroup') or []):
        for tok in _refund_tokens(m):
            used_rks.add(tok)
    attempt = 0
    while True:
        cur_seed = seed if attempt == 0 else {**seed, 'attempt': attempt}
        new_rk = _deterministic_pkey('refund-group', cur_seed)
        refund_pk = _deterministic_pkey('refund-record', cur_seed)
        if refund_pk not in used_pkeys and new_rk not in used_rks:
            break
        attempt += 1
    new_orig_rk = new_rk if not old_rk else f'{old_rk},{new_rk}'
    new_refund_price = _quantize(already_refunded + ref_dec, cur)

    orig_expect = _record_lock_fields(rec)
    orig_expect['refundPrice'] = (rec.get('financialContext') or {}).get('refundPrice')
    orig_expect['refundRelatedPkey'] = (rec.get('financialContext') or {}).get('refundRelatedPkey')
    orig_expect['refundStatusType'] = (rec.get('financialContext') or {}).get('refundStatusType') or 0
    orig_sets = {
        'refundPrice': new_refund_price,
        'refundRelatedPkey': new_orig_rk,
        'refundStatusType': 0,
        'modifyTp': now,
        'syncStatus': 0,
    }

    refund_fields = {
        **_record_defaults(),
        'modifyTp': now, 'syncStatus': 0, 'status': 1, 'timestamp': refund_ts,
        'type': 5, 'price': ref_text, 'currency': cur, 'rates': '{}',
        'typePkey': rec.get('categoryId') or None,
        'typeIconTitle': '退款入账', 'typeIconName': '退款',
        'mutipleBookPkey': rec.get('bookId') or None,
        'accountID': to_acct['id'], 'fromAccountID': '', 'toAccountID': '',
        'remark': None, 'refundRemark': note,
        'refundRelatedPkey': new_rk, 'refundPrice': None, 'refundStatusType': 0,
    }

    ops = [
        tx_update('ICRecordModel', rec['id'], orig_expect, orig_sets),
        tx_create('ICRecordModel', refund_pk, refund_fields),
    ]

    to_raw = _decimal_or_none(to_acct.get('rawPrice'))
    if to_raw is None:
        raise IcostError('ACCOUNT_BALANCE_UNREADABLE', f'Account {to_acct.get("title")} rawPrice is unreadable')
    after_anchor = is_after_anchor(refund_ts, refund_pk, account_latest_anchor(ctx, to_acct['id']))
    new_to_price = _quantize(to_raw + ref_dec, cur) if after_anchor else to_acct['rawPrice']
    changes = [
        {'field': 'origin.refundPrice', 'from': (rec.get('financialContext') or {}).get('refundPrice'), 'to': new_refund_price},
        {'field': 'origin.refundRelatedPkey', 'from': old_rk or None, 'to': new_orig_rk},
        {'field': 'refundRecord', 'from': None, 'to': refund_pk},
    ]
    warnings = ['Refund create updates origin refundPrice/refundRelatedPkey and creates type=5 refund atomically in one tx']
    if after_anchor:
        ops.append(tx_update('ICAssetModel', to_acct['id'], {'price': to_acct['rawPrice']}, {'price': new_to_price}))
        changes.append({'field': f'account:{to_acct["title"]}:rawPrice', 'from': to_acct['rawPrice'], 'to': new_to_price})
    else:
        warnings.append(f'Refund timestamp is on or before latest type=2 anchor for {to_acct["title"]}; rawPrice unchanged')

    account_impact = [{
        'role': 'refundTo', 'accountId': to_acct['id'], 'account': to_acct['title'], 'currency': cur,
        'rawPriceBefore': to_acct['rawPrice'], 'delta': ref_text if after_anchor else '0',
        'projectedRawPrice': new_to_price, 'afterAnchor': after_anchor,
    }]

    local_dt = dt.datetime.fromtimestamp(refund_ts / 1000, TIMEZONE)
    before = {
        'originId': rec['id'], 'originalAmount': rec.get('amount'),
        'refundPrice': (rec.get('financialContext') or {}).get('refundPrice'),
        'refundRelatedPkey': old_rk or None,
    }
    after = {
        'originId': rec['id'], 'originalAmount': rec.get('amount'),
        'refundPrice': new_refund_price, 'refundRelatedPkey': new_orig_rk,
        'refundRecordId': refund_pk, 'refundGroupKey': new_rk,
        'refundAmount': ref_text, 'currency': cur,
        'toAccountId': to_acct['id'], 'toAccount': to_acct['title'],
        'date': local_dt.strftime('%Y-%m-%d'), 'time': local_dt.strftime('%H:%M'),
        'timestamp': refund_ts, 'modifyTp': now,
    }
    payload = {
        'kind': 'refund-create', 'targetId': rec['id'],
        'before': {'originId': rec['id'], 'modifyTp': rec.get('modifyTp'), 'refundPrice': before['refundPrice'],
                   'refundRelatedPkey': before['refundRelatedPkey']},
        'after': {'refundRecordId': refund_pk, 'refundGroupKey': new_rk, 'refundAmount': ref_text,
                  'toAccountId': to_acct['id'], 'note': note},
    }
    return {
        'kind': 'refund-create', 'targetId': rec['id'],
        'target': {'type': 'refund', 'id': refund_pk, 'originId': rec['id'], 'refundGroupKey': new_rk},
        'planHash': _plan_hash(payload),
        'before': before, 'after': after, 'changes': changes, 'warnings': warnings,
        'accountImpact': account_impact,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'recordId': rec['id'], 'refundKey': new_rk},
        'expectOriginId': rec['id'], 'expectOrigRefundPrice': new_refund_price,
        'expectOrigRefundKey': new_orig_rk,
        'expectRefundId': refund_pk, 'expectRefundAmount': ref_text, 'expectRefundAccount': to_acct['id'],
        'expectAccountPrices': {to_acct['id']: new_to_price},
    }


def plan_refund_delete(options, ctx):
    rec = ctx.get('record')
    group = [m for m in (ctx.get('refundGroup') or []) if m.get('status') in (0, 1)]

    if rec is not None:
        if rec.get('status') not in (0, 1):
            raise IcostError('RECORD_NOT_ACTIVE', 'Refund record is already deleted or inactive')
        if rec.get('type') != 5:
            raise IcostError('REFUND_UNSUPPORTED_RECORD',
                             'Target record is not a type=5 refund record; pass the type=5 refund ID or refundRelatedPkey')
        refund_rec = rec
    else:
        refund_candidates = [m for m in group if m.get('type') == 5]
        if not refund_candidates:
            raise IcostError('NOT_FOUND', 'No active type=5 refund record matches that ID or refundRelatedPkey')
        if len(refund_candidates) > 1:
            raise IcostError('AMBIGUOUS_TARGET', 'Multiple active refund records match; pass the specific type=5 refund ID')
        refund_rec = refund_candidates[0]

    cur = refund_rec.get('currency') or 'CNY'
    ref_amt = _decimal_or_none(refund_rec.get('amount'))
    if ref_amt is None or ref_amt <= 0:
        raise IcostError('INVALID_AMOUNT', 'Refund record amount is invalid')

    rk = ((refund_rec.get('financialContext') or {}).get('refundRelatedPkey') or '').strip()
    origins = [m for m in group if m.get('type') != 5 and m.get('id') != refund_rec['id']]
    other_refunds = [m for m in group if m.get('type') == 5 and m.get('id') != refund_rec['id']]

    now = now_ms()
    ref_expect = _record_lock_fields(refund_rec)
    ref_expect['refundRelatedPkey'] = (refund_rec.get('financialContext') or {}).get('refundRelatedPkey')
    ref_expect['refundStatusType'] = (refund_rec.get('financialContext') or {}).get('refundStatusType') or 0
    ops = [tx_update('ICRecordModel', refund_rec['id'], ref_expect, {'status': 2, 'syncStatus': 0, 'modifyTp': now})]
    changes = [{'field': f'refund:{refund_rec["id"]}:status', 'from': refund_rec.get('status'), 'to': 2}]
    warnings = ['Soft delete sets status=2, syncStatus=0 on type=5 refund and updates origin metadata atomically in one tx']

    expect_origin = None
    if len(origins) == 1:
        orig = origins[0]
        orig_ctx = orig.get('financialContext') or {}
        orig_tokens = [t.strip() for t in str(orig_ctx.get('refundRelatedPkey') or '').split(',') if t.strip()]
        remaining_tokens = [t for t in orig_tokens if t != rk]
        old_rp = _decimal_or_none(orig_ctx.get('refundPrice')) or Decimal(0)
        new_rp_dec = max(Decimal(0), old_rp - ref_amt)
        if not remaining_tokens or new_rp_dec == 0:
            new_rp_val = None
            new_rk_val = None
        else:
            new_rp_val = _quantize(new_rp_dec, orig.get('currency') or cur)
            new_rk_val = ','.join(remaining_tokens)
        orig_expect = _record_lock_fields(orig)
        orig_expect['refundPrice'] = orig_ctx.get('refundPrice')
        orig_expect['refundRelatedPkey'] = orig_ctx.get('refundRelatedPkey')
        orig_expect['refundStatusType'] = orig_ctx.get('refundStatusType') or 0
        ops.append(tx_update('ICRecordModel', orig['id'], orig_expect, {
            'refundPrice': new_rp_val, 'refundRelatedPkey': new_rk_val,
            'refundStatusType': 0, 'modifyTp': now, 'syncStatus': 0,
        }))
        changes.append({'field': 'origin.refundPrice', 'from': orig_ctx.get('refundPrice'), 'to': new_rp_val})
        changes.append({'field': 'origin.refundRelatedPkey', 'from': orig_ctx.get('refundRelatedPkey'), 'to': new_rk_val})
        expect_origin = {'id': orig['id'], 'refundPrice': new_rp_val, 'refundRelatedPkey': new_rk_val}
    elif not origins:
        warnings.append('Origin expense was not found or already deleted; orphan type=5 refund is soft-deleted alone')
    else:
        raise IcostError('REFUND_CORRUPTED_GROUP', 'Multiple origin records share the same refund key; resolve in iCost App')

    accounts_by_id = {a['id']: a for a in ctx.get('accounts', [])}
    aid = refund_rec.get('accountId') or None
    expect_account_prices = {}
    account_impact = []
    if aid and aid in accounts_by_id:
        acct = accounts_by_id[aid]
        raw_dec = _decimal_or_none(acct.get('rawPrice'))
        if raw_dec is None:
            raise IcostError('ACCOUNT_BALANCE_UNREADABLE', f'Account {acct.get("title")} rawPrice is unreadable')
        after_anchor = is_after_anchor(refund_rec.get('timestamp') or 0, refund_rec['id'],
                                       account_latest_anchor(ctx, aid))
        delta = -ref_amt if after_anchor else Decimal(0)
        new_price = _quantize(raw_dec + delta, cur) if after_anchor else acct['rawPrice']
        if after_anchor:
            ops.append(tx_update('ICAssetModel', aid, {'price': acct['rawPrice']}, {'price': new_price}))
            changes.append({'field': f'account:{acct["title"]}:rawPrice', 'from': acct['rawPrice'], 'to': new_price})
        else:
            warnings.append(f'Refund is on or before latest type=2 anchor for {acct["title"]}; rawPrice unchanged')
        expect_account_prices[aid] = new_price
        account_impact.append({
            'role': 'refundAccount', 'accountId': aid, 'account': acct.get('title'), 'currency': cur,
            'rawPriceBefore': acct['rawPrice'], 'delta': _quantize(delta, cur), 'projectedRawPrice': new_price,
            'afterAnchor': after_anchor,
        })

    before = {
        'refundRecordId': refund_rec['id'], 'refundAmount': refund_rec.get('amount'), 'currency': cur,
        'refundGroupKey': rk or None, 'originId': expect_origin['id'] if expect_origin else None,
        'accountId': aid, 'status': refund_rec.get('status'),
    }
    after = dict(before)
    after['status'] = 2
    after['modifyTp'] = now
    if expect_origin:
        after['originRefundPrice'] = expect_origin['refundPrice']
        after['originRefundRelatedPkey'] = expect_origin['refundRelatedPkey']

    payload = {'kind': 'refund-delete', 'targetId': refund_rec['id'], 'before': before, 'after': {'status': 2}}
    rec_ids = [refund_rec['id']]
    if expect_origin:
        rec_ids.append(expect_origin['id'])
    return {
        'kind': 'refund-delete', 'targetId': refund_rec['id'],
        'target': {'type': 'refund', 'id': refund_rec['id']},
        'planHash': _plan_hash(payload),
        'before': before, 'after': after, 'changes': changes, 'warnings': warnings,
        'accountImpact': account_impact,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'recordId': refund_rec['id'], 'recordIds': rec_ids, **({'refundKey': rk} if rk else {})},
        'expectRefundId': refund_rec['id'],
        'expectOrigin': expect_origin,
        'expectAccountPrices': expect_account_prices,
    }


# --------------------------------------------------------------------------- write: fee set / delete

def _ensure_fee_host_transfer(rec: dict, accounts_by_id: dict, savings: list[dict]):
    if rec.get('status') not in (0, 1):
        raise IcostError('RECORD_NOT_ACTIVE', 'Only active transfers (status 0/1) can manage fees')
    if rec.get('type') != 3 or (rec.get('financialContext') or {}).get('transferType') != 0:
        raise IcostError('FEE_UNSUPPORTED_RECORD',
                         'Fee creation/editing is limited to plain type=3, transferType=0 transfers; '
                         'ordinary type=0/1 records and installment transfers are rejected')
    ctx = rec.get('financialContext') or {}
    for field in ('discountRelatedPkey', 'refundRelatedPkey', 'claimId',
                  'installmentPKey', 'originalInstallmentPKey', 'combinationRelatedPkey',
                  'autoAccountKey', 'extraPrice'):
        if ctx.get(field) not in (None, ''):
            raise IcostError('FEE_UNSUPPORTED_RECORD', f'Transfer carries complex field {field}')
    for field in ('claimStatusType', 'refundStatusType', 'combinationFlag',
                  'totalInstallmentCount', 'currentInstallmentIndex'):
        if ctx.get(field) not in (0, None):
            raise IcostError('FEE_UNSUPPORTED_RECORD', f'Transfer carries non-default {field}={ctx.get(field)}')
    for field in ('isCustomClaim', 'isOriginInstallment', 'isAutoRecord', 'isNotCountAsset'):
        if ctx.get(field) is True:
            raise IcostError('FEE_UNSUPPORTED_RECORD', f'Transfer carries {field}=true')
    for field in ('discountPrice', 'refundPrice'):
        val = _decimal_or_none(ctx.get(field))
        if ctx.get(field) not in (None, '') and (val is None or val != 0):
            raise IcostError('FEE_UNSUPPORTED_RECORD', f'Transfer carries {field}={ctx.get(field)}')
    if rec.get('id') in _saving_linked_record_ids(savings):
        raise IcostError('TRANSFER_LINKED_TO_SAVING', 'Transfer is linked to an active saving plan')
    fid, tid = rec.get('fromAccountId') or None, rec.get('toAccountId') or None
    if not fid or not tid or fid == tid:
        raise IcostError('FEE_UNSUPPORTED_RECORD', 'Transfer must have distinct from/to accounts')
    fa, ta = accounts_by_id.get(fid), accounts_by_id.get(tid)
    if fa is None or ta is None:
        raise IcostError('ACCOUNT_NOT_FOUND', 'Transfer source or destination account no longer exists')
    if fa.get('accountType') == 2 or ta.get('accountType') == 2:
        raise IcostError('TRANSFER_LINKED_TO_DEBT', 'Transfer involves a borrow/lend debt account')
    cur = rec.get('currency') or 'CNY'
    if (fa.get('currency') or 'CNY') != cur or (ta.get('currency') or 'CNY') != cur:
        raise IcostError('FEE_UNSUPPORTED_RECORD', 'Cross-currency transfers are unsupported for fee direct write')
    return fa, ta


def plan_fee_set(options, ctx):
    main = ctx.get('record')
    if main is None:
        raise IcostError('NOT_FOUND', 'No transfer record exists for that stable ID')
    accounts_by_id = {a['id']: a for a in ctx.get('accounts', [])}
    _ensure_fee_host_transfer(main, accounts_by_id, ctx.get('savings') or [])

    cur = main.get('currency') or 'CNY'
    fee_text, fee_dec = fixed_amount(options.amount, cur, allow_zero=False)

    main_ctx = main.get('financialContext') or {}
    existing_fk = main_ctx.get('feeRelatedPkey') or None
    fee_pair = [m for m in (ctx.get('feePair') or []) if m.get('status') in (0, 1) and m.get('id') != main['id']]
    partner = next((m for m in fee_pair if m.get('id') == existing_fk), None) if existing_fk else None
    if existing_fk and partner is None:
        raise IcostError('FEE_DANGLING_LINK', f'Transfer already points to missing fee record {existing_fk}; clean it with `fee delete` first')
    if partner is not None and (partner.get('type') != 3 or (partner.get('financialContext') or {}).get('transferType') != 1):
        raise IcostError('FEE_UNSUPPORTED_RECORD', 'Linked fee partner is not a type=3, transferType=1 record')

    acct_selector = getattr(options, 'account', None)
    if acct_selector is not None:
        new_acct = _active_non_debt_account(ctx.get('accounts', []), acct_selector, cur, main.get('bookId'))
    elif partner is not None and partner.get('accountId'):
        new_acct = accounts_by_id.get(partner['accountId'])
        if new_acct is None:
            raise IcostError('ACCOUNT_NOT_FOUND', 'Existing fee account no longer exists; pass --account')
    else:
        new_acct = accounts_by_id[main['fromAccountId']]

    now = now_ms()
    main_expect = _record_lock_fields(main)
    main_expect['transferType'] = 0
    main_expect['feePrice'] = main_ctx.get('feePrice')
    main_expect['feeRelatedPkey'] = main_ctx.get('feeRelatedPkey')
    main_expect['feeInAssetPkey'] = main_ctx.get('feeInAssetPkey')

    ops = []
    changes = []
    warnings = []
    acct_deltas: dict[str, Decimal] = {}
    acct_objs: dict[str, dict] = {new_acct['id']: new_acct}

    if partner is None:
        fee_ts = round((main.get('timestamp') or 0) + 1.0, 3)
        fee_seed = {'mainId': main['id'], 'feeAccountId': new_acct['id'], 'amount': fee_text, 'feeTs': fee_ts}
        used_pkeys = set(ctx.get('existingRecordPkeys') or [])
        used_pkeys.update(m.get('id') for m in (ctx.get('feePair') or []) if m.get('id'))
        attempt = 0
        while True:
            cur_seed = fee_seed if attempt == 0 else {**fee_seed, 'attempt': attempt}
            fee_pk = _deterministic_pkey('transfer-fee', cur_seed)
            if fee_pk not in used_pkeys:
                break
            attempt += 1
        fee_fields = {
            **_record_defaults(),
            'modifyTp': now, 'syncStatus': 0, 'status': 1, 'timestamp': fee_ts,
            'type': 3, 'transferType': 1, 'price': fee_text, 'currency': cur,
            'rates': main.get('rates') or _same_currency_rates(cur),
            'typePkey': None, 'typeIconTitle': '转账手续费', 'typeIconName': '转账',
            'mutipleBookPkey': main.get('bookId') or None,
            'accountID': new_acct['id'], 'fromAccountID': None, 'toAccountID': None,
            'remark': None,
        }
        ops.append(tx_create('ICRecordModel', fee_pk, fee_fields))
        ops.append(tx_update('ICRecordModel', main['id'], main_expect, {
            'feePrice': fee_text, 'feeRelatedPkey': fee_pk, 'feeInAssetPkey': new_acct['id'],
            'modifyTp': now, 'syncStatus': 0,
        }))
        if is_after_anchor(fee_ts, fee_pk, account_latest_anchor(ctx, new_acct['id'])):
            acct_deltas[new_acct['id']] = -fee_dec
        else:
            acct_deltas[new_acct['id']] = Decimal(0)
            warnings.append(f'Fee timestamp is on or before latest type=2 anchor for {new_acct["title"]}; rawPrice unchanged')
        changes.append({'field': 'feeRecord', 'from': None, 'to': fee_pk})
        changes.append({'field': 'feePrice', 'from': None, 'to': fee_text})
        changes.append({'field': 'feeAccount', 'from': None, 'to': new_acct['title']})
        mode = 'create'
    else:
        old_fee_dec = _decimal_or_none(partner.get('amount')) or Decimal(0)
        old_aid = partner.get('accountId') or None
        if old_aid and old_aid in accounts_by_id:
            acct_objs[old_aid] = accounts_by_id[old_aid]
        if old_fee_dec == fee_dec and old_aid == new_acct['id'] and (main_ctx.get('feePrice') or None) == fee_text and main_ctx.get('feeInAssetPkey') == new_acct['id']:
            raise IcostError('NO_CHANGE', 'Nothing would change: fee amount and account already match')
        fee_pk = partner['id']
        fee_ts = partner.get('timestamp') or round((main.get('timestamp') or 0) + 1.0, 3)
        part_expect = _record_lock_fields(partner)
        part_expect['transferType'] = 1
        part_sets = {'modifyTp': now, 'syncStatus': 0}
        if partner.get('amount') != fee_text:
            part_sets['price'] = fee_text
            changes.append({'field': 'feePrice', 'from': partner.get('amount'), 'to': fee_text})
        if old_aid != new_acct['id']:
            part_sets['accountID'] = new_acct['id']
            changes.append({'field': 'feeAccount', 'from': (accounts_by_id.get(old_aid or '') or {}).get('title'), 'to': new_acct['title']})
        ops.append(tx_update('ICRecordModel', fee_pk, part_expect, part_sets))
        ops.append(tx_update('ICRecordModel', main['id'], main_expect, {
            'feePrice': fee_text, 'feeInAssetPkey': new_acct['id'], 'modifyTp': now, 'syncStatus': 0,
        }))
        old_contrib: dict[str, Decimal] = {}
        new_contrib: dict[str, Decimal] = {}
        if old_aid and is_after_anchor(fee_ts, fee_pk, account_latest_anchor(ctx, old_aid)):
            old_contrib[old_aid] = -old_fee_dec
        if is_after_anchor(fee_ts, fee_pk, account_latest_anchor(ctx, new_acct['id'])):
            new_contrib[new_acct['id']] = -fee_dec
        for aid in acct_objs:
            acct_deltas[aid] = new_contrib.get(aid, Decimal(0)) - old_contrib.get(aid, Decimal(0))
        mode = 'edit'

    expect_account_prices = {}
    account_impact = []
    for aid, delta in sorted(acct_deltas.items()):
        acct = acct_objs[aid]
        raw_dec = _decimal_or_none(acct.get('rawPrice'))
        if raw_dec is None:
            raise IcostError('ACCOUNT_BALANCE_UNREADABLE', f'Account {acct.get("title")} rawPrice is unreadable')
        new_price = _quantize(raw_dec + delta, cur) if delta != 0 else acct['rawPrice']
        if delta != 0:
            ops.append(tx_update('ICAssetModel', aid, {'price': acct['rawPrice']}, {'price': new_price}))
            changes.append({'field': f'account:{acct["title"]}:rawPrice', 'from': acct['rawPrice'], 'to': new_price})
        expect_account_prices[aid] = new_price
        account_impact.append({
            'accountId': aid, 'account': acct.get('title'), 'currency': cur,
            'rawPriceBefore': acct['rawPrice'], 'delta': _quantize(delta, cur), 'projectedRawPrice': new_price,
        })

    warnings.append('Transfer fee set/edit updates main transfer, type=3/transferType=1 partner, and post-anchor account balances in one tx')
    before = {
        'mainId': main['id'], 'feeId': partner['id'] if partner else None,
        'feeAmount': partner.get('amount') if partner else None,
        'feeAccountId': partner.get('accountId') if partner else None,
    }
    after = {
        'mode': mode, 'mainId': main['id'], 'feeId': fee_pk,
        'feeAmount': fee_text, 'currency': cur,
        'feeAccountId': new_acct['id'], 'feeAccount': new_acct['title'],
        'timestamp': fee_ts, 'modifyTp': now,
    }
    payload = {
        'kind': 'fee-set', 'targetId': main['id'],
        'before': {**before, 'mainModifyTp': main.get('modifyTp')},
        'after': {'mode': mode, 'mainId': main['id'], 'feeId': fee_pk,
                  'feeAmount': fee_text, 'feeAccountId': new_acct['id']},
    }
    return {
        'kind': 'fee-set', 'targetId': main['id'],
        'target': {'type': 'fee', 'id': fee_pk, 'mainId': main['id']},
        'planHash': _plan_hash(payload),
        'before': before, 'after': after, 'changes': changes, 'warnings': warnings,
        'accountImpact': account_impact,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'recordId': main['id'], 'feeKey': fee_pk},
        'expectMainId': main['id'], 'expectFeeId': fee_pk,
        'expectFeeStatus': 1 if partner is None else partner.get('status'),
        'expectFeeAmount': fee_text, 'expectFeeAccountId': new_acct['id'],
        'expectAccountPrices': expect_account_prices,
    }


def plan_fee_delete(options, ctx):
    pair = [m for m in (ctx.get('feePair') or []) if m.get('status') in (0, 1)]
    rec = ctx.get('record')
    if rec is None:
        raise IcostError('NOT_FOUND', 'No record exists for that stable ID')
    if rec.get('status') not in (0, 1):
        raise IcostError('RECORD_NOT_ACTIVE', 'Target record is already deleted or inactive')

    r_ctx = rec.get('financialContext') or {}
    if rec.get('type') == 3 and (r_ctx.get('transferType') or 0) == 1:
        fee_rec = rec
        main_rec = next((m for m in pair if m.get('id') != fee_rec['id']
                         and (m.get('financialContext') or {}).get('feeRelatedPkey') == fee_rec['id']), None)
    elif rec.get('type') == 3 and (r_ctx.get('transferType') or 0) == 0:
        fk = r_ctx.get('feeRelatedPkey') or None
        if not fk:
            raise IcostError('FEE_NOT_FOUND', 'Transfer has no linked fee record')
        main_rec = rec
        fee_rec = next((m for m in pair if m.get('id') == fk), None)
        if fee_rec is None:
            raise IcostError('FEE_NOT_FOUND', f'Linked fee partner {fk} was not found or already deleted')
    else:
        raise IcostError('FEE_UNSUPPORTED_RECORD', 'Target must be a transfer fee (type=3, tt=1) or its parent transfer')

    cur = fee_rec.get('currency') or 'CNY'
    fee_amt = _decimal_or_none(fee_rec.get('amount'))
    if fee_amt is None or fee_amt <= 0:
        raise IcostError('INVALID_AMOUNT', 'Fee record amount is invalid')

    now = now_ms()
    fee_expect = _record_lock_fields(fee_rec)
    fee_expect['transferType'] = 1
    ops = [tx_update('ICRecordModel', fee_rec['id'], fee_expect, {'status': 2, 'syncStatus': 0, 'modifyTp': now})]
    changes = [{'field': f'fee:{fee_rec["id"]}:status', 'from': fee_rec.get('status'), 'to': 2}]
    warnings = ['Soft delete sets status=2, syncStatus=0 on fee partner and clears main transfer fee pointers in one tx']

    if main_rec is not None:
        m_ctx = main_rec.get('financialContext') or {}
        main_expect = _record_lock_fields(main_rec)
        main_expect['transferType'] = 0
        main_expect['feePrice'] = m_ctx.get('feePrice')
        main_expect['feeRelatedPkey'] = m_ctx.get('feeRelatedPkey')
        main_expect['feeInAssetPkey'] = m_ctx.get('feeInAssetPkey')
        ops.append(tx_update('ICRecordModel', main_rec['id'], main_expect, {
            'feePrice': None, 'feeRelatedPkey': None, 'feeInAssetPkey': None,
            'modifyTp': now, 'syncStatus': 0,
        }))
        changes.append({'field': 'main.feePrice', 'from': m_ctx.get('feePrice'), 'to': None})
        changes.append({'field': 'main.feeRelatedPkey', 'from': m_ctx.get('feeRelatedPkey'), 'to': None})

    accounts_by_id = {a['id']: a for a in ctx.get('accounts', [])}
    aid = fee_rec.get('accountId') or None
    expect_account_prices = {}
    account_impact = []
    if aid and aid in accounts_by_id:
        acct = accounts_by_id[aid]
        raw_dec = _decimal_or_none(acct.get('rawPrice'))
        if raw_dec is None:
            raise IcostError('ACCOUNT_BALANCE_UNREADABLE', f'Account {acct.get("title")} rawPrice is unreadable')
        after_anchor = is_after_anchor(fee_rec.get('timestamp') or 0, fee_rec['id'],
                                       account_latest_anchor(ctx, aid))
        delta = fee_amt if after_anchor else Decimal(0)
        new_price = _quantize(raw_dec + delta, cur) if after_anchor else acct['rawPrice']
        if after_anchor:
            ops.append(tx_update('ICAssetModel', aid, {'price': acct['rawPrice']}, {'price': new_price}))
            changes.append({'field': f'account:{acct["title"]}:rawPrice', 'from': acct['rawPrice'], 'to': new_price})
        else:
            warnings.append(f'Fee is on or before latest type=2 anchor for {acct["title"]}; rawPrice unchanged')
        expect_account_prices[aid] = new_price
        account_impact.append({
            'role': 'feeAccount', 'accountId': aid, 'account': acct.get('title'), 'currency': cur,
            'rawPriceBefore': acct['rawPrice'], 'delta': _quantize(delta, cur), 'projectedRawPrice': new_price,
            'afterAnchor': after_anchor,
        })

    before = {
        'feeId': fee_rec['id'], 'mainId': main_rec['id'] if main_rec else None,
        'feeAmount': fee_rec.get('amount'), 'currency': cur,
        'feeAccountId': aid, 'status': fee_rec.get('status'),
    }
    after = dict(before)
    after['status'] = 2
    after['modifyTp'] = now
    payload = {'kind': 'fee-delete', 'targetId': fee_rec['id'], 'before': before, 'after': {'status': 2}}
    rec_ids = [fee_rec['id']]
    if main_rec is not None:
        rec_ids.append(main_rec['id'])
    return {
        'kind': 'fee-delete', 'targetId': fee_rec['id'],
        'target': {'type': 'fee', 'id': fee_rec['id']},
        'planHash': _plan_hash(payload),
        'before': before, 'after': after, 'changes': changes, 'warnings': warnings,
        'accountImpact': account_impact,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'recordId': fee_rec['id'], 'recordIds': rec_ids, 'feeKey': fee_rec['id']},
        'expectFeeId': fee_rec['id'],
        'expectMainId': main_rec['id'] if main_rec else None,
        'expectAccountPrices': expect_account_prices,
    }


# --------------------------------------------------------------------------- dispatch & readback

def plan(kind, options, ctx):
    if kind == 'refund-create':
        return plan_refund_create(options, ctx)
    if kind == 'refund-delete':
        return plan_refund_delete(options, ctx)
    if kind == 'fee-set':
        return plan_fee_set(options, ctx)
    if kind == 'fee-delete':
        return plan_fee_delete(options, ctx)
    raise IcostError('INTERNAL_ERROR', f'Unknown refund/fee kind {kind}')


def verify(plan_obj, data):
    kind = plan_obj['kind']
    diffs = []
    accts_by_id = {a['id']: a for a in data.get('accounts', [])}
    for aid, wanted in plan_obj.get('expectAccountPrices', {}).items():
        got = (accts_by_id.get(aid) or {}).get('rawPrice')
        if got != wanted:
            diffs.append({'field': f'account:{aid}.rawPrice', 'expected': wanted, 'actual': got})

    if kind == 'refund-create':
        group = data.get('refundGroup') or []
        by_id = {m['id']: m for m in group}
        orig = data.get('record') or by_id.get(plan_obj['expectOriginId'])
        ref = by_id.get(plan_obj['expectRefundId'])
        if not orig:
            diffs.append({'field': 'origin', 'expected': plan_obj['expectOriginId'], 'actual': None})
        else:
            o_ctx = orig.get('financialContext') or {}
            if (o_ctx.get('refundPrice') or None) != plan_obj['expectOrigRefundPrice']:
                diffs.append({'field': 'origin.refundPrice', 'expected': plan_obj['expectOrigRefundPrice'],
                              'actual': o_ctx.get('refundPrice')})
            if (o_ctx.get('refundRelatedPkey') or None) != plan_obj['expectOrigRefundKey']:
                diffs.append({'field': 'origin.refundRelatedPkey', 'expected': plan_obj['expectOrigRefundKey'],
                              'actual': o_ctx.get('refundRelatedPkey')})
        if not ref or ref.get('type') != 5 or ref.get('status') != 1:
            diffs.append({'field': 'refundRecord', 'expected': plan_obj['expectRefundId'], 'actual': ref})
        else:
            if ref.get('amount') != plan_obj['expectRefundAmount']:
                diffs.append({'field': 'refundRecord.amount', 'expected': plan_obj['expectRefundAmount'], 'actual': ref.get('amount')})
            if (ref.get('accountId') or None) != plan_obj['expectRefundAccount']:
                diffs.append({'field': 'refundRecord.accountId', 'expected': plan_obj['expectRefundAccount'], 'actual': ref.get('accountId')})
        return not diffs, {'origin': orig, 'refund': ref}, diffs

    if kind == 'refund-delete':
        group = data.get('refundGroup') or []
        by_id = {m['id']: m for m in group}
        ref = data.get('record') or by_id.get(plan_obj['expectRefundId'])
        if not ref or ref.get('status') != 2:
            diffs.append({'field': 'refundRecord.status', 'expected': 2, 'actual': ref.get('status') if ref else None})
        eo = plan_obj.get('expectOrigin')
        rec_map = data.get('recordMap') or {}
        orig = (rec_map.get(eo['id']) or by_id.get(eo['id'])) if eo else None
        if eo is not None:
            if not orig:
                diffs.append({'field': 'origin', 'expected': eo['id'], 'actual': None})
            else:
                o_ctx = orig.get('financialContext') or {}
                if (o_ctx.get('refundPrice') or None) != (eo['refundPrice'] or None):
                    diffs.append({'field': 'origin.refundPrice', 'expected': eo['refundPrice'], 'actual': o_ctx.get('refundPrice')})
                if (o_ctx.get('refundRelatedPkey') or None) != (eo['refundRelatedPkey'] or None):
                    diffs.append({'field': 'origin.refundRelatedPkey', 'expected': eo['refundRelatedPkey'], 'actual': o_ctx.get('refundRelatedPkey')})
        return not diffs, {'refund': ref, 'origin': orig}, diffs

    if kind == 'fee-set':
        pair = data.get('feePair') or []
        by_id = {m['id']: m for m in pair}
        main = data.get('record') or by_id.get(plan_obj['expectMainId'])
        fee = by_id.get(plan_obj['expectFeeId'])
        if not main:
            diffs.append({'field': 'main', 'expected': plan_obj['expectMainId'], 'actual': None})
        else:
            m_ctx = main.get('financialContext') or {}
            if m_ctx.get('feePrice') != plan_obj['expectFeeAmount']:
                diffs.append({'field': 'main.feePrice', 'expected': plan_obj['expectFeeAmount'], 'actual': m_ctx.get('feePrice')})
            if m_ctx.get('feeRelatedPkey') != plan_obj['expectFeeId']:
                diffs.append({'field': 'main.feeRelatedPkey', 'expected': plan_obj['expectFeeId'], 'actual': m_ctx.get('feeRelatedPkey')})
            if m_ctx.get('feeInAssetPkey') != plan_obj['expectFeeAccountId']:
                diffs.append({'field': 'main.feeInAssetPkey', 'expected': plan_obj['expectFeeAccountId'], 'actual': m_ctx.get('feeInAssetPkey')})
        exp_fee_status = plan_obj.get('expectFeeStatus', 1)
        if not fee or fee.get('type') != 3 or (fee.get('financialContext') or {}).get('transferType') != 1 or fee.get('status') not in (0, 1) or fee.get('status') != exp_fee_status:
            diffs.append({'field': 'feeRecord', 'expected': plan_obj['expectFeeId'], 'actual': fee})
        else:
            if fee.get('amount') != plan_obj['expectFeeAmount']:
                diffs.append({'field': 'feeRecord.amount', 'expected': plan_obj['expectFeeAmount'], 'actual': fee.get('amount')})
            if (fee.get('accountId') or None) != plan_obj['expectFeeAccountId']:
                diffs.append({'field': 'feeRecord.accountId', 'expected': plan_obj['expectFeeAccountId'], 'actual': fee.get('accountId')})
        return not diffs, {'main': main, 'fee': fee}, diffs

    if kind == 'fee-delete':
        pair = data.get('feePair') or []
        by_id = {m['id']: m for m in pair}
        fee = data.get('record') or by_id.get(plan_obj['expectFeeId'])
        if not fee or fee.get('status') != 2:
            diffs.append({'field': 'feeRecord.status', 'expected': 2, 'actual': fee.get('status') if fee else None})
        mid = plan_obj.get('expectMainId')
        rec_map = data.get('recordMap') or {}
        main = (rec_map.get(mid) or by_id.get(mid)) if mid else None
        if mid:
            if not main:
                diffs.append({'field': 'main', 'expected': mid, 'actual': None})
            else:
                m_ctx = main.get('financialContext') or {}
                for f in ('feePrice', 'feeRelatedPkey', 'feeInAssetPkey'):
                    if (m_ctx.get(f) or None) is not None:
                        diffs.append({'field': f'main.{f}', 'expected': None, 'actual': m_ctx.get(f)})
        return not diffs, {'fee': fee, 'main': main}, diffs

    raise IcostError('INTERNAL_ERROR', f'Unknown refund/fee kind {kind}')
