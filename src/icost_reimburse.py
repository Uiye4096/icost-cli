"""Reimbursement ledger (read-only) and atomic create/settle/delete (v0.8).

Verified against iCost 4.7.0 (schema 25101000101, Realm format 23):
  * 6 claim group shapes by (type, claimStatusType):
      - pending:              [(4, 0)]
      - in_flight:            [(4, 1) x N]
      - settled_full/batch:   [(4, 1) x N, (4, 2)]
      - settled_partial:      [(0, 3), (4, 1) x N, (4, 2)]
      - settled_excess/batch: [(4, 1) x N, (4, 2), (4, 4)]
      - cancelled_like:       [(0, 0)]  (ordinary expense retaining claimId)
  * Settling a pending claim updates orig cST 0->1, creates receipt (4, 2) with
    remark=orig.typePkey / typeIconTitle=typeIconName='报销入账', and for partial/excess
    creates self-paid (0, 3) (or --stay-pending (4, 0)) / excess income (4, 4) in one tx.
"""
from __future__ import annotations

from collections import Counter
import datetime as dt
from decimal import Decimal
import json
import re
import uuid

from icost_currencies import CURRENCY_DIGITS, currency_code
from icost_reader import IcostError
from icost_realm import (_account_impact, _build_cross_currency_rates, _convert_amount,
                         _decimal_or_none, _parse_date, _parse_rate_input, _parse_time,
                         _plan_hash, _record_lock_fields, _resolve_edit_tag,
                         fixed_amount, tx_create, tx_update)
from icost_reconcile import _parse_date_range, _quantize, account_latest_anchor, is_after_anchor
from icost_requests import (MAX_RECORD_TAGS, TEST_ID, TEST_NAME, TIMEZONE, active_books,
                            active_categories, categories_for_book, is_default_book,
                            is_default_book_id, resolve, resolve_book_ref, same_book_id)
import icost_realm as _realm_module


def now_ms():
    return _realm_module.now_ms()


UUID_RE = re.compile(r'^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$')
KINDS = ('reimburse-create', 'reimburse-settle', 'reimburse-delete')
SETTLED_SHAPES = ('settled_full', 'settled_partial', 'settled_excess', 'settled_batch', 'settled_batch_excess')
STATUS_FILTERS = ('all', 'pending', 'in_flight', 'settled', 'cancelled', 'unknown')


def _deterministic_pkey(tag: str, payload: dict) -> str:
    canonical_text = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f'icost-cli:{tag}:' + canonical_text)).upper()


def _same_currency_rates(currency: str) -> str:
    if currency == 'CNY':
        return '{"CNY":{"CNY":1}}'
    return json.dumps({currency: {currency: 1}}, separators=(',', ':'))


def _record_defaults() -> dict:
    return {
        'typePkey': None, 'remark': '', 'mutipleBookPkey': None,
        'accountID': None, 'fromAccountID': '', 'toAccountID': '',
        'claimStatusType': 0, 'claimId': None, 'isCustomClaim': False, 'realClaimPrice': None,
        'refundPrice': None, 'refundRelatedPkey': None, 'transferType': 0,
        'feePrice': None, 'feeRelatedPkey': None, 'feeInAssetPkey': None,
        'discountPrice': None, 'discountRelatedPkey': None, 'discountInAssetPkey': None,
        'autoAccountKey': None, 'isAutoRecord': False,
        'isNoCountBudget': False, 'isNotCountOutcome': False,
        'images': None, 'imageKeys': '',
        'totalInstallmentCount': 0, 'currentInstallmentIndex': 0,
        'installmentPKey': None, 'originalInstallmentPKey': None, 'isOriginInstallment': False,
        'isNotCountAsset': False,
        'locationName': None, 'locationInfo': None, 'locationShortName': None,
        'tagKeys': '', 'refundStatusType': 0, 'refundRemark': None, 'claimRemark': None,
        'assetUpdateType': 0, 'combinationFlag': 0, 'combinationRelatedPkey': None, 'extraPrice': None,
    }


def _project_claim_member(rec: dict, accounts_by_id: dict, categories_by_id: dict, books_by_id: dict) -> dict:
    ctx = rec.get('financialContext') or {}
    aid = rec.get('accountId') or None
    fid = rec.get('fromAccountId') or None
    tid = rec.get('toAccountId') or None
    bid = rec.get('bookId') or None
    cid = rec.get('categoryId') or None
    ts = rec.get('timestamp') or 0
    local = dt.datetime.fromtimestamp(ts / 1000, TIMEZONE)
    return {
        'id': rec.get('id'),
        'type': rec.get('type'),
        'claimStatusType': ctx.get('claimStatusType') or 0,
        'claimId': ctx.get('claimId'),
        'amount': rec.get('amount'),
        'currency': rec.get('currency'),
        'realClaimPrice': ctx.get('realClaimPrice'),
        'isCustomClaim': bool(ctx.get('isCustomClaim')),
        'bookId': bid,
        'book': (books_by_id.get(bid) or {}).get('title') if bid else None,
        'categoryId': cid,
        'category': (categories_by_id.get(cid) or {}).get('title') if cid else rec.get('categoryIconTitle'),
        'categoryIconTitle': rec.get('categoryIconTitle'),
        'categoryIconName': rec.get('categoryIconName'),
        'accountId': aid,
        'account': (accounts_by_id.get(aid) or {}).get('title') if aid else None,
        'fromAccountId': fid,
        'fromAccount': (accounts_by_id.get(fid) or {}).get('title') if fid else None,
        'toAccountId': tid,
        'toAccount': (accounts_by_id.get(tid) or {}).get('title') if tid else None,
        'remark': rec.get('remark'),
        'claimRemark': rec.get('claimRemark'),
        'date': local.strftime('%Y-%m-%d'),
        'time': local.strftime('%H:%M:%S'),
        'timestamp': ts,
        'modifyTp': rec.get('modifyTp'),
        'status': rec.get('status'),
        'syncStatus': rec.get('syncStatus'),
    }


def _classify_shape(members: list[dict]) -> tuple[str, str]:
    counts = Counter((m.get('type'), (m.get('financialContext') or {}).get('claimStatusType') or 0) for m in members)
    if counts == Counter({(4, 0): 1}):
        return 'pending', 'pending'
    if counts == Counter({(0, 0): 1}):
        return 'cancelled_like', 'cancelled'
    n_cst1 = counts.get((4, 1), 0)
    n_cst2 = counts.get((4, 2), 0)
    n_cst3 = counts.get((0, 3), 0)
    n_cst4 = counts.get((4, 4), 0)
    other = sum(v for k, v in counts.items() if k not in ((4, 1), (4, 2), (0, 3), (4, 4)))
    if other == 0 and n_cst1 >= 1:
        if n_cst2 == 0 and n_cst3 == 0 and n_cst4 == 0:
            return 'in_flight', 'in_flight'
        if n_cst2 == 1 and n_cst3 == 0 and n_cst4 == 0:
            return ('settled_full' if n_cst1 == 1 else 'settled_batch'), 'settled'
        if n_cst2 == 1 and n_cst3 == 1 and n_cst4 == 0:
            return 'settled_partial', 'settled'
        if n_cst2 == 1 and n_cst3 == 0 and n_cst4 == 1:
            return ('settled_excess' if n_cst1 == 1 else 'settled_batch_excess'), 'settled'
    return 'unknown', 'unknown'


def classify_claim_groups(records: list[dict], accounts_by_id: dict, categories_by_id: dict,
                          books_by_id: dict, *, stale_claim_days: int = 30) -> dict:
    """Aggregate active claim-related records by claimId and verify equations."""
    active = [r for r in records if r.get('status') in (0, 1)]
    by_claim: dict[str, list[dict]] = {}
    missing_claim_id = []
    for r in active:
        ctx = r.get('financialContext') or {}
        cid = ctx.get('claimId') or ''
        if cid:
            by_claim.setdefault(cid, []).append(r)
        elif r.get('type') == 4 or (ctx.get('claimStatusType') or 0) != 0:
            missing_claim_id.append({
                'id': r.get('id'), 'type': r.get('type'),
                'claimStatusType': ctx.get('claimStatusType'), 'amount': r.get('amount'),
            })

    now = now_ms()
    stale_ms = stale_claim_days * 86400000
    groups = []
    unknown_groups = []
    stale_in_flight = []
    equation_mismatches = []

    by_currency: dict[str, dict[str, Decimal]] = {}

    def _add_cur(cur: str, key: str, val: Decimal):
        slot = by_currency.setdefault(cur, {
            'pendingAmount': Decimal(0), 'inFlightAmount': Decimal(0),
            'originalSettledAmount': Decimal(0), 'receivedAmount': Decimal(0),
            'selfPaidAmount': Decimal(0), 'excessAmount': Decimal(0),
        })
        slot[key] += val

    for cid, members in by_claim.items():
        members_sorted = sorted(members, key=lambda r: ((r.get('financialContext') or {}).get('claimStatusType') or 0,
                                                        r.get('timestamp') or 0, r.get('id') or ''))
        shape, status_bucket = _classify_shape(members_sorted)
        cur = members_sorted[0].get('currency') or 'CNY'
        cst0 = [m for m in members_sorted if m.get('type') == 4 and ((m.get('financialContext') or {}).get('claimStatusType') or 0) == 0]
        cst1 = [m for m in members_sorted if m.get('type') == 4 and ((m.get('financialContext') or {}).get('claimStatusType') or 0) == 1]
        cst2 = [m for m in members_sorted if m.get('type') == 4 and ((m.get('financialContext') or {}).get('claimStatusType') or 0) == 2]
        cst3 = [m for m in members_sorted if m.get('type') == 0 and ((m.get('financialContext') or {}).get('claimStatusType') or 0) == 3]
        cst4 = [m for m in members_sorted if m.get('type') == 4 and ((m.get('financialContext') or {}).get('claimStatusType') or 0) == 4]

        orig_sum = sum(((_decimal_or_none(m.get('amount')) or Decimal(0)) for m in (cst0 + cst1)), Decimal(0))
        if shape == 'cancelled_like':
            orig_sum = sum(((_decimal_or_none(m.get('amount')) or Decimal(0)) for m in members_sorted), Decimal(0))
        recv_sum = sum(((_decimal_or_none(m.get('amount')) or Decimal(0)) for m in cst2), Decimal(0))
        self_sum = sum(((_decimal_or_none(m.get('amount')) or Decimal(0)) for m in cst3), Decimal(0))
        excess_sum = sum(((_decimal_or_none(m.get('amount')) or Decimal(0)) for m in cst4), Decimal(0))
        pending_sum = sum(((_decimal_or_none(m.get('amount')) or Decimal(0)) for m in cst0), Decimal(0))
        claimed_expected = Decimal(0)
        for m in cst1:
            rcp = _decimal_or_none((m.get('financialContext') or {}).get('realClaimPrice'))
            claimed_expected += rcp if rcp is not None else (_decimal_or_none(m.get('amount')) or Decimal(0))

        anomalies = []
        equations_ok = True
        if len({m.get('currency') or 'CNY' for m in members_sorted}) > 1:
            anomalies.append('mixed-currencies-in-claim-group')
            equations_ok = False
        if shape in SETTLED_SHAPES:
            if shape == 'settled_full' and recv_sum != orig_sum:
                anomalies.append(f'settled_full receipt {recv_sum} != original {orig_sum}')
                equations_ok = False
            elif shape == 'settled_partial' and recv_sum + self_sum != orig_sum:
                anomalies.append(f'settled_partial receipt {recv_sum} + selfPaid {self_sum} != original {orig_sum}')
                equations_ok = False
            elif shape in ('settled_excess', 'settled_batch_excess') and recv_sum - orig_sum != excess_sum:
                anomalies.append(f'settled_excess receipt {recv_sum} - original {orig_sum} != excess {excess_sum}')
                equations_ok = False
            if cst1 and len(cst1) == 1:
                rcp = _decimal_or_none((cst1[0].get('financialContext') or {}).get('realClaimPrice'))
                if rcp is not None and rcp != recv_sum:
                    anomalies.append(f'realClaimPrice {rcp} != receipt {recv_sum}')
                    equations_ok = False
        if shape == 'unknown':
            anomalies.append('unrecognized-claim-group-shape')
            equations_ok = False

        if not equations_ok and shape != 'unknown':
            equation_mismatches.append({'claimId': cid, 'shape': shape, 'anomalies': anomalies})

        if status_bucket == 'pending':
            _add_cur(cur, 'pendingAmount', pending_sum)
        elif status_bucket == 'in_flight':
            _add_cur(cur, 'inFlightAmount', claimed_expected)
            oldest_ts = min(m.get('timestamp') or 0 for m in members_sorted)
            if now - oldest_ts > stale_ms:
                stale_in_flight.append({
                    'claimId': cid, 'ageDays': int((now - oldest_ts) // 86400000),
                    'originalAmount': _quantize(orig_sum, cur), 'currency': cur,
                })
        elif status_bucket == 'settled':
            _add_cur(cur, 'originalSettledAmount', orig_sum)
            _add_cur(cur, 'receivedAmount', recv_sum)
            _add_cur(cur, 'selfPaidAmount', self_sum)
            _add_cur(cur, 'excessAmount', excess_sum)

        projected_members = [_project_claim_member(m, accounts_by_id, categories_by_id, books_by_id)
                             for m in members_sorted]
        primary = projected_members[0]
        to_acct_id = (cst2[0].get('toAccountId') if cst2 else (cst1[0].get('toAccountId') if cst1 else None)) or None
        to_acct_name = (accounts_by_id.get(to_acct_id) or {}).get('title') if to_acct_id else None

        uncollected = Decimal(0)
        if status_bucket == 'pending':
            uncollected = pending_sum
        elif status_bucket == 'in_flight':
            uncollected = claimed_expected

        group_obj = {
            'claimId': cid,
            'shape': shape,
            'status': status_bucket,
            'currency': cur,
            'memberCount': len(projected_members),
            'originalAmount': _quantize(orig_sum, cur),
            'claimedAmount': _quantize(claimed_expected if cst1 else (pending_sum if cst0 else Decimal(0)), cur),
            'receivedAmount': _quantize(recv_sum, cur),
            'selfPaidAmount': _quantize(self_sum, cur),
            'excessAmount': _quantize(excess_sum, cur),
            'pendingAmount': _quantize(pending_sum, cur),
            'uncollectedAmount': _quantize(uncollected, cur),
            'primaryRecordId': primary['id'],
            'date': primary['date'],
            'timestamp': primary['timestamp'],
            'bookId': primary['bookId'],
            'book': primary['book'],
            'fromAccountId': primary['accountId'] or primary['fromAccountId'],
            'fromAccount': primary['account'] or primary['fromAccount'],
            'toAccountId': to_acct_id,
            'toAccount': to_acct_name,
            'category': primary['category'],
            'remark': primary['remark'],
            'equationsOk': equations_ok,
            'anomalies': anomalies,
            'records': projected_members,
        }
        groups.append(group_obj)
        if shape == 'unknown':
            unknown_groups.append({'claimId': cid, 'memberCount': len(projected_members),
                                   'types': [(m['type'], m['claimStatusType']) for m in projected_members]})

    groups.sort(key=lambda g: (-(g['timestamp'] or 0), g['claimId']))

    currency_totals = {}
    for cur, vals in sorted(by_currency.items()):
        currency_totals[cur] = {
            'pendingAmount': _quantize(vals['pendingAmount'], cur),
            'inFlightAmount': _quantize(vals['inFlightAmount'], cur),
            'uncollectedAmount': _quantize(vals['pendingAmount'] + vals['inFlightAmount'], cur),
            'originalSettledAmount': _quantize(vals['originalSettledAmount'], cur),
            'receivedAmount': _quantize(vals['receivedAmount'], cur),
            'selfPaidAmount': _quantize(vals['selfPaidAmount'], cur),
            'excessAmount': _quantize(vals['excessAmount'], cur),
        }

    counts_by_shape = Counter(g['shape'] for g in groups)
    counts_by_status = Counter(g['status'] for g in groups)
    return {
        'groups': groups,
        'unknownGroups': unknown_groups,
        'staleInFlight': stale_in_flight,
        'missingClaimId': missing_claim_id,
        'equationMismatches': equation_mismatches,
        'summary': {
            'totalGroups': len(groups),
            'pendingCount': counts_by_status.get('pending', 0),
            'inFlightCount': counts_by_status.get('in_flight', 0),
            'settledCount': counts_by_status.get('settled', 0),
            'cancelledLikeCount': counts_by_status.get('cancelled', 0),
            'unknownShapeCount': counts_by_status.get('unknown', 0),
            'shapeCounts': dict(sorted(counts_by_shape.items())),
            'byCurrency': currency_totals,
        },
    }


# --------------------------------------------------------------------------- read-only formatting

def format_reimburse_list(data: dict, *, status: str = 'all', book: str | None = None,
                          account: str | None = None, from_date: str | None = None,
                          to_date: str | None = None) -> dict:
    if status not in STATUS_FILTERS:
        raise IcostError('INVALID_ARGUMENTS', f'Unknown --status {status!r}; expected one of {", ".join(STATUS_FILTERS)}')
    from_ms, to_ms = _parse_date_range(from_date, to_date)
    books_by_id = {b['id']: b for b in data.get('books', [])}
    accounts_by_id = {a['id']: a for a in data.get('accounts', [])}
    categories_by_id = {c['id']: c for c in data.get('categories', [])}

    selected_book = resolve_book_ref(active_books(data.get('books', [])), book) if book else None
    book_id = (None if is_default_book(selected_book) else selected_book['id']) if selected_book else None
    account_id = resolve([a for a in data.get('accounts', []) if a.get('status') == 1], account)['id'] if account else None

    records = [r for r in data.get('records', []) if r.get('status') in (0, 1)]
    if selected_book is not None or account_id is not None or from_ms is not None or to_ms is not None:
        # Filter at group level after classification so multi-member groups stay intact.
        pass
    classified = classify_claim_groups(records, accounts_by_id, categories_by_id, books_by_id)
    groups = classified['groups']
    filtered = []
    for g in groups:
        if status != 'all' and g['status'] != status:
            continue
        if selected_book is not None and not any(same_book_id(m.get('bookId'), book_id) for m in g['records']):
            continue
        if account_id is not None and not any(account_id in (m.get('accountId'), m.get('fromAccountId'), m.get('toAccountId')) for m in g['records']):
            continue
        if from_ms is not None and (g['timestamp'] or 0) < from_ms:
            continue
        if to_ms is not None and (g['timestamp'] or 0) >= to_ms:
            continue
        filtered.append(g)

    filtered_by_cur: dict[str, dict[str, Decimal]] = {}
    for g in filtered:
        cur = g['currency']
        slot = filtered_by_cur.setdefault(cur, {
            'originalAmount': Decimal(0), 'receivedAmount': Decimal(0),
            'uncollectedAmount': Decimal(0), 'selfPaidAmount': Decimal(0), 'excessAmount': Decimal(0),
        })
        slot['originalAmount'] += _decimal_or_none(g['originalAmount']) or Decimal(0)
        slot['receivedAmount'] += _decimal_or_none(g['receivedAmount']) or Decimal(0)
        slot['uncollectedAmount'] += _decimal_or_none(g['uncollectedAmount']) or Decimal(0)
        slot['selfPaidAmount'] += _decimal_or_none(g['selfPaidAmount']) or Decimal(0)
        slot['excessAmount'] += _decimal_or_none(g['excessAmount']) or Decimal(0)

    return {
        'readOnly': True,
        'fetchMode': data.get('fetchMode', 'fullAudit'),
        'statusFilter': status,
        'items': filtered,
        'total': len(filtered),
        'filteredTotals': {
            cur: {k: _quantize(v, cur) for k, v in vals.items()}
            for cur, vals in sorted(filtered_by_cur.items())
        },
        'summary': classified['summary'],
        'missingClaimId': classified['missingClaimId'],
    }


def format_reimburse_show(data: dict, selector: str) -> dict:
    if not isinstance(selector, str) or not selector.strip() or len(selector) > 512:
        raise IcostError('INVALID_ARGUMENTS', 'A claimId or member record ID is required')
    selector = selector.strip()
    books_by_id = {b['id']: b for b in data.get('books', [])}
    accounts_by_id = {a['id']: a for a in data.get('accounts', [])}
    categories_by_id = {c['id']: c for c in data.get('categories', [])}
    records = [r for r in data.get('records', []) if r.get('status') in (0, 1)]
    classified = classify_claim_groups(records, accounts_by_id, categories_by_id, books_by_id)
    for g in classified['groups']:
        if g['claimId'] == selector or any(m['id'] == selector for m in g['records']):
            return {'readOnly': True, 'group': g}
    raise IcostError('CLAIM_NOT_FOUND', f'No active reimbursement group matches {selector!r}')


# --------------------------------------------------------------------------- write context

def load_context(kind, options, reader, realm_path):
    from icost_realm import capture
    if kind == 'reimburse-create':
        return capture({'action': 'writeContext'}, reader, realm_path)
    target = getattr(options, 'target', None)
    if not isinstance(target, str) or not target.strip() or len(target) > 512:
        raise IcostError('INVALID_ARGUMENTS', 'A claimId or record ID (pKey) is required')
    target = target.strip()
    return capture({'action': 'writeContext', 'recordId': target, 'claimId': target}, reader, realm_path)


# --------------------------------------------------------------------------- write: create

def _resolve_timestamp(options) -> float:
    date_raw = getattr(options, 'date', None)
    time_raw = getattr(options, 'time', None)
    if time_raw is not None and date_raw is None:
        d = dt.datetime.now(TIMEZONE).date()
        hh, mm = _parse_time(time_raw)
        local = dt.datetime(d.year, d.month, d.day, hh, mm, 0, 0, tzinfo=TIMEZONE)
        return round(local.timestamp() * 1000, 3)
    if date_raw is not None:
        d = _parse_date(date_raw)
        hh, mm = _parse_time(time_raw) if time_raw is not None else (0, 0)
        local = dt.datetime(d.year, d.month, d.day, hh, mm, 0, 0, tzinfo=TIMEZONE)
        return round(local.timestamp() * 1000, 3)
    return now_ms()


def _resolve_create_tags(options, ctx) -> str:
    selectors = []
    for v in getattr(options, 'tag', None) or []:
        if not isinstance(v, str) or not v.strip():
            raise IcostError('INVALID_ARGUMENTS', '--tag must be non-empty')
        selectors.append(v.strip())
    raw_csv = getattr(options, 'tags', None)
    if raw_csv is not None:
        parts = [p.strip() for p in raw_csv.split(',')]
        if raw_csv.strip() != '' and any(not p for p in parts):
            raise IcostError('INVALID_ARGUMENTS', '--tags contains an empty item')
        selectors.extend(p for p in parts if p)
    if not selectors:
        return ''
    tags = ctx.get('tags') or []
    ids = []
    for sel in selectors:
        t = _resolve_edit_tag(tags, sel)
        if t['id'] not in ids:
            ids.append(t['id'])
    if len(ids) > MAX_RECORD_TAGS:
        raise IcostError('TOO_MANY_TAGS', f'A record may carry at most {MAX_RECORD_TAGS} tags')
    return '#'.join(ids)


def plan_create(options, ctx):
    books = active_books(ctx.get('books', []))
    book = resolve_book_ref(books, options.book)
    target_book_id = None if is_default_book(book) else book['id']
    if (book['id'] == TEST_ID) != (book['title'] == TEST_NAME):
        raise IcostError('WRITE_SCOPE_DENIED', 'Protected test book name and stable ID must still match')
    is_test_book = book['id'] == TEST_ID

    cat_candidates = categories_for_book(ctx.get('categories', []), target_book_id, record_type=0, active_only=True)
    category = resolve(cat_candidates, options.category)

    account = None
    if getattr(options, 'account', None):
        acct_candidates = [a for a in ctx.get('accounts', []) if a.get('status') == 1
                           and not a.get('archived') and not a.get('hidden')
                           and not a.get('noUsedToRecord') and a.get('accountType') != 2]
        account = resolve(acct_candidates, options.account)
        scope = account.get('preferBookKey')
        if scope not in (None, ''):
            tokens = scope.split(',') if isinstance(scope, str) else []
            allowed = any(tok in ('default', '') for tok in tokens) if is_default_book_id(target_book_id) else (target_book_id in tokens)
            if not isinstance(scope, str) or not allowed:
                raise IcostError('ACCOUNT_BOOK_MISMATCH', 'Account book scope does not include the target book')

    cur_raw = getattr(options, 'currency', None)
    if cur_raw is not None:
        currency = currency_code(cur_raw)
    elif account is not None:
        currency = account.get('currency') or 'CNY'
    else:
        currency = 'CNY'

    explicit_rate = _parse_rate_input(getattr(options, 'rate', None)) if getattr(options, 'rate', None) is not None else None
    amount_str, _ = fixed_amount(options.amount, currency, allow_zero=False)
    note = getattr(options, 'note', None) or ''
    if len(note) > 2000 or '\0' in note:
        raise IcostError('INVALID_NOTE', 'Note must be at most 2000 characters without NUL')
    ts = _resolve_timestamp(options)
    tag_keys = _resolve_create_tags(options, ctx)
    no_count = is_test_book or bool(getattr(options, 'no_count', False))
    no_budget = is_test_book or bool(getattr(options, 'no_budget', False))

    now = now_ms()
    acct_cur = account.get('currency') if account is not None else None
    built = _build_cross_currency_rates(currency, acct_cur, ctx.get('currencyRates'), explicit_rate, now=now)
    rates_json = built['ratesJson']

    explicit_id = getattr(options, 'record_id', None)
    explicit_claim_id = getattr(options, 'claim_id', None)
    seed = {
        'bookId': target_book_id, 'categoryId': category['id'], 'amount': amount_str,
        'currency': currency, 'accountId': account['id'] if account else None,
        'timestamp': ts, 'note': note, 'tagKeys': tag_keys,
    }
    if explicit_id is not None:
        if not UUID_RE.fullmatch(explicit_id):
            raise IcostError('INVALID_ARGUMENTS', '--id must be an uppercase UUID')
        pkey = explicit_id
    else:
        pkey = _deterministic_pkey('reimburse-create-rec', seed)
    if explicit_claim_id is not None:
        if not UUID_RE.fullmatch(explicit_claim_id):
            raise IcostError('INVALID_ARGUMENTS', '--claim-id must be an uppercase UUID')
        claim_id = explicit_claim_id
    else:
        claim_id = _deterministic_pkey('reimburse-create-claim', seed)

    fields = {
        **_record_defaults(),
        'modifyTp': now, 'syncStatus': 0, 'status': 1, 'timestamp': ts,
        'type': 4, 'claimStatusType': 0, 'claimId': claim_id,
        'isCustomClaim': False, 'realClaimPrice': None,
        'price': amount_str, 'currency': currency, 'rates': rates_json,
        'mutipleBookPkey': target_book_id,
        'typePkey': category['id'], 'typeIconTitle': category.get('title') or '',
        'typeIconName': category.get('iconName') or '',
        'accountID': account['id'] if account else None,
        'fromAccountID': account['id'] if account else '',
        'toAccountID': '',
        'remark': note, 'tagKeys': tag_keys,
        'isNotCountOutcome': no_count, 'isNoCountBudget': no_budget,
    }
    ops = [tx_create('ICRecordModel', pkey, fields)]
    changes = [
        {'field': 'record', 'from': None, 'to': pkey},
        {'field': 'claimId', 'from': None, 'to': claim_id},
        {'field': 'amount', 'from': None, 'to': amount_str},
    ]
    account_impact = []
    warnings = ['Pending reimbursement (type=4, claimStatusType=0) is excluded from expense totals until settled or cancelled']
    if is_test_book:
        warnings.append('Protected PoC book forces noCount=true and noBudget=true')
    expect_account_price = None
    if account is not None:
        raw_dec = _decimal_or_none(account.get('rawPrice'))
        if raw_dec is None:
            raise IcostError('ACCOUNT_BALANCE_UNREADABLE', 'Account rawPrice is not readable')
        conv = _convert_amount(amount_str, currency, acct_cur, rates_json, ctx.get('currencyRates'))
        if conv is None:
            raise IcostError('UNSUPPORTED_CURRENCY', 'Cannot convert reimbursement amount to account currency; pass --rate')
        anchor = account_latest_anchor(ctx, account['id'])
        if is_after_anchor(ts, pkey, anchor):
            delta_dec = -Decimal(conv['accountAmount'])
            new_acct_price = _quantize(raw_dec + delta_dec, acct_cur)
            ops.append(tx_update('ICAssetModel', account['id'], {'price': account['rawPrice']}, {'price': new_acct_price}))
            changes.append({'field': f'account:{account["title"]}:rawPrice', 'from': account['rawPrice'], 'to': new_acct_price})
            expect_account_price = new_acct_price
        else:
            delta_dec = Decimal(0)
            new_acct_price = account['rawPrice']
            expect_account_price = account['rawPrice']
            warnings.append(f'Record timestamp is on or before {account["title"]} latest type=2 balance anchor; account rawPrice is unchanged')
        account_impact.append({
            'role': 'origin', 'accountId': account['id'], 'account': account['title'], 'currency': acct_cur,
            'rawPriceBefore': account['rawPrice'], 'delta': _quantize(delta_dec, acct_cur),
            'projectedRawPrice': new_acct_price, 'conversion': conv,
        })

    after_proj = {
        'id': pkey, 'claimId': claim_id, 'type': 4, 'claimStatusType': 0,
        'bookId': target_book_id, 'book': book['title'],
        'categoryId': category['id'], 'category': category.get('title'),
        'amount': amount_str, 'currency': currency, 'rates': rates_json,
        'accountId': account['id'] if account else None,
        'account': account['title'] if account else None,
        'remark': note, 'tagKeys': tag_keys, 'noCount': no_count, 'noBudget': no_budget,
        'timestamp': ts, 'status': 1, 'syncStatus': 0,
    }
    payload = {'kind': 'reimburse-create', 'targetId': pkey, 'seed': seed}
    return {
        'kind': 'reimburse-create', 'targetId': pkey,
        'target': {'type': 'reimburse', 'id': pkey, 'claimId': claim_id},
        'planHash': _plan_hash(payload),
        'before': None,
        'after': after_proj,
        'changes': changes,
        'warnings': warnings,
        'accountImpact': account_impact,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'recordId': pkey, 'claimId': claim_id,
                            'accountId': account['id']} if account else {'recordId': pkey, 'claimId': claim_id},
        'expectRecord': after_proj,
        'expectAccountPrice': expect_account_price,
    }


# --------------------------------------------------------------------------- write: settle

def _ensure_settle_eligible(orig: dict, claim_group: list[dict]):
    if orig.get('status') not in (0, 1):
        raise IcostError('RECORD_NOT_ACTIVE', 'Only active pending reimbursement records can be settled')
    ctx = orig.get('financialContext') or {}
    if orig.get('type') != 4 or (ctx.get('claimStatusType') or 0) != 0:
        raise IcostError('CLAIM_NOT_PENDING', 'Target record is not a pending reimbursement (type=4, claimStatusType=0)')
    if not ctx.get('claimId'):
        raise IcostError('CLAIM_NOT_PENDING', 'Pending reimbursement lacks a claimId')
    for field in ('installmentPKey', 'originalInstallmentPKey', 'refundRelatedPkey', 'combinationRelatedPkey', 'feeRelatedPkey'):
        if ctx.get(field) not in (None, ''):
            raise IcostError('CLAIM_UNSUPPORTED_RECORD', f'Record carries linked field {field}; settle in iCost App')
    for field in ('discountPrice', 'refundPrice', 'feePrice'):
        val = _decimal_or_none(ctx.get(field))
        if ctx.get(field) not in (None, '') and (val is None or val != 0):
            raise IcostError('CLAIM_UNSUPPORTED_RECORD', f'Record carries {field}={ctx.get(field)}; settle in iCost App')
    active_members = [m for m in claim_group if m.get('status') in (0, 1)]
    if len(active_members) != 1 or active_members[0].get('id') != orig.get('id'):
        raise IcostError('CLAIM_ALREADY_SETTLED', 'Claim group already has multiple records or is not a single pending record')


def plan_settle(options, ctx):
    claim_group = ctx.get('claimGroup') or []
    rec = ctx.get('record')
    if rec is None:
        active_members = [m for m in claim_group if m.get('status') in (0, 1)]
        if len(active_members) == 1:
            rec = active_members[0]
        elif len(active_members) > 1:
            raise IcostError('CLAIM_ALREADY_SETTLED', 'Claim group is already settled or has multiple members')
        else:
            raise IcostError('CLAIM_NOT_FOUND', 'No pending reimbursement matches that recordId or claimId')
    _ensure_settle_eligible(rec, claim_group)

    r_ctx = rec.get('financialContext') or {}
    claim_id = r_ctx['claimId']
    rec_cur = rec.get('currency') or 'CNY'
    orig_dec = _decimal_or_none(rec.get('amount'))
    if orig_dec is None or orig_dec <= 0:
        raise IcostError('INVALID_AMOUNT', 'Original pending reimbursement amount is invalid')
    orig_text = _quantize(orig_dec, rec_cur)

    to_candidates = [a for a in ctx.get('accounts', []) if a.get('status') == 1
                     and not a.get('archived') and not a.get('hidden')
                     and not a.get('noUsedToRecord') and a.get('accountType') != 2]
    to_acct = resolve(to_candidates, options.to_account)
    if (to_acct.get('currency') or 'CNY') != rec_cur:
        raise IcostError('ACCOUNT_CURRENCY_MISMATCH',
                         f'Reimbursement account currency {to_acct.get("currency")} must match record currency {rec_cur}')
    if rec.get('bookId'):
        scope = to_acct.get('preferBookKey')
        if scope not in (None, '') and (not isinstance(scope, str) or rec['bookId'] not in scope.split(',')):
            raise IcostError('ACCOUNT_BOOK_MISMATCH', 'Destination account book scope does not include the record book')

    if getattr(options, 'amount', None) is not None:
        settle_text, settle_dec = fixed_amount(options.amount, rec_cur, allow_zero=False)
    else:
        settle_text, settle_dec = orig_text, orig_dec

    stay_pending = bool(getattr(options, 'stay_pending', False))
    if stay_pending and settle_dec >= orig_dec:
        raise IcostError('INVALID_ARGUMENTS', '--stay-pending applies only to partial settlements (amount < original amount)')

    now = now_ms()
    if getattr(options, 'date', None) is not None or getattr(options, 'time', None) is not None:
        receipt_ts = _resolve_timestamp(options)
    else:
        receipt_ts = now
    if receipt_ts < (rec.get('timestamp') or 0):
        raise IcostError('INVALID_DATE', 'Settlement date/time cannot be earlier than the original record timestamp')

    note = getattr(options, 'note', None)
    if note is not None and (len(note) > 2000 or '\0' in note):
        raise IcostError('INVALID_NOTE', 'Note must be at most 2000 characters without NUL')
    claim_remark = note if note is not None else (rec.get('remark') or '')

    orig_acct_id = rec.get('accountId') or None
    orig_acct = next((a for a in ctx.get('accounts', []) if a.get('id') == orig_acct_id), None) if orig_acct_id else None
    rates_json = rec.get('rates') or _same_currency_rates(rec_cur)

    # 1. Update original cST=0 -> 1
    orig_expect = _record_lock_fields(rec)
    orig_expect['claimStatusType'] = 0
    orig_expect['claimId'] = claim_id
    is_custom = settle_dec != orig_dec
    orig_sets = {
        'claimStatusType': 1,
        'toAccountID': to_acct['id'],
        'fromAccountID': orig_acct_id or '',
        'isCustomClaim': is_custom,
        'realClaimPrice': settle_text,
        'modifyTp': now,
        'syncStatus': 0,
    }
    if stay_pending:
        # iCost setNetPrice: sets orig.price = realClaimPrice so orig (cST=1) + remainder (cST=0) == total
        orig_sets['price'] = settle_text

    ops = [tx_update('ICRecordModel', rec['id'], orig_expect, orig_sets)]

    seed = {
        'claimId': claim_id, 'origId': rec['id'], 'toAccountId': to_acct['id'],
        'settleAmount': settle_text, 'origAmount': orig_text, 'stayPending': stay_pending,
        'receiptTs': receipt_ts,
    }
    # 2. Create cST=2 receipt record
    receipt_pkey = _deterministic_pkey('reimburse-receipt', seed)
    receipt_fields = {
        **_record_defaults(),
        'modifyTp': now, 'syncStatus': 0, 'status': 1, 'timestamp': receipt_ts,
        'type': 4, 'claimStatusType': 2, 'claimId': claim_id,
        'isCustomClaim': False, 'realClaimPrice': None,
        'price': settle_text, 'currency': rec_cur, 'rates': rates_json,
        'mutipleBookPkey': rec.get('bookId'),
        'typePkey': None, 'typeIconTitle': '报销入账', 'typeIconName': '报销入账',
        'accountID': None, 'fromAccountID': orig_acct_id or '', 'toAccountID': to_acct['id'],
        'remark': rec.get('categoryId') or '',
        'claimRemark': claim_remark,
        'tagKeys': '',
    }
    ops.append(tx_create('ICRecordModel', receipt_pkey, receipt_fields))

    created_extra = []
    mode_label = 'full'
    if settle_dec < orig_dec:
        rem_dec = orig_dec - settle_dec
        rem_text = _quantize(rem_dec, rec_cur)
        if stay_pending:
            mode_label = 'partial-stay-pending'
            rem_pkey = _deterministic_pkey('reimburse-stay-pending-rec', seed)
            rem_claim_id = _deterministic_pkey('reimburse-stay-pending-claim', seed)
            rem_fields = {
                **_record_defaults(),
                'modifyTp': now, 'syncStatus': 0, 'status': 1, 'timestamp': rec.get('timestamp') or now,
                'type': 4, 'claimStatusType': 0, 'claimId': rem_claim_id,
                'isCustomClaim': False, 'realClaimPrice': None,
                'price': rem_text, 'currency': rec_cur, 'rates': rates_json,
                'mutipleBookPkey': rec.get('bookId'),
                'typePkey': rec.get('categoryId'),
                'typeIconTitle': rec.get('categoryIconTitle') or '',
                'typeIconName': rec.get('categoryIconName') or '',
                'accountID': orig_acct_id, 'fromAccountID': orig_acct_id or '', 'toAccountID': '',
                'remark': rec.get('remark') or '',
                'tagKeys': rec.get('tagKeys') or '',
            }
            ops.append(tx_create('ICRecordModel', rem_pkey, rem_fields))
            created_extra.append({'kind': 'stay-pending', 'id': rem_pkey, 'claimId': rem_claim_id,
                                  'type': 4, 'claimStatusType': 0, 'amount': rem_text})
        else:
            mode_label = 'partial'
            self_pkey = _deterministic_pkey('reimburse-self-paid', seed)
            self_fields = {
                **_record_defaults(),
                'modifyTp': now, 'syncStatus': 0, 'status': 1, 'timestamp': (rec.get('timestamp') or now) + 1.0,
                'type': 0, 'claimStatusType': 3, 'claimId': claim_id,
                'isCustomClaim': False, 'realClaimPrice': None,
                'price': rem_text, 'currency': rec_cur, 'rates': rates_json,
                'mutipleBookPkey': rec.get('bookId'),
                'typePkey': rec.get('categoryId'),
                'typeIconTitle': rec.get('categoryIconTitle') or '',
                'typeIconName': rec.get('categoryIconName') or '',
                'accountID': orig_acct_id, 'fromAccountID': orig_acct_id or '', 'toAccountID': '',
                'remark': rec.get('remark') or '',
                'claimRemark': claim_remark,
                'tagKeys': rec.get('tagKeys') or '',
            }
            ops.append(tx_create('ICRecordModel', self_pkey, self_fields))
            created_extra.append({'kind': 'self-paid', 'id': self_pkey, 'claimId': claim_id,
                                  'type': 0, 'claimStatusType': 3, 'amount': rem_text})
    elif settle_dec > orig_dec:
        mode_label = 'excess'
        exc_dec = settle_dec - orig_dec
        exc_text = _quantize(exc_dec, rec_cur)
        exc_pkey = _deterministic_pkey('reimburse-excess', seed)
        exc_fields = {
            **_record_defaults(),
            'modifyTp': now, 'syncStatus': 0, 'status': 1, 'timestamp': receipt_ts + 1.0,
            'type': 4, 'claimStatusType': 4, 'claimId': claim_id,
            'isCustomClaim': False, 'realClaimPrice': None,
            'price': exc_text, 'currency': rec_cur, 'rates': rates_json,
            'mutipleBookPkey': rec.get('bookId'),
            'typePkey': None, 'typeIconTitle': '报销收入', 'typeIconName': '报销',
            'accountID': to_acct['id'], 'fromAccountID': orig_acct_id or '', 'toAccountID': '',
            'remark': rec.get('categoryId') or '',
            'claimRemark': claim_remark,
            'tagKeys': '',
        }
        ops.append(tx_create('ICRecordModel', exc_pkey, exc_fields))
        created_extra.append({'kind': 'excess-income', 'id': exc_pkey, 'claimId': claim_id,
                              'type': 4, 'claimStatusType': 4, 'amount': exc_text})

    # 4. Update destination account rawPrice (+settle_dec only if receipt_ts is after latest type=2 anchor)
    to_raw = _decimal_or_none(to_acct.get('rawPrice'))
    if to_raw is None:
        raise IcostError('ACCOUNT_BALANCE_UNREADABLE', 'Destination account rawPrice is not readable')
    to_anchor = account_latest_anchor(ctx, to_acct['id'])
    settle_warnings = [f'Settlement mode: {mode_label}; all records commit atomically in one Realm transaction']
    if is_after_anchor(receipt_ts, receipt_pkey, to_anchor):
        to_delta = settle_dec
        new_to_price = _quantize(to_raw + settle_dec, rec_cur)
        ops.append(tx_update('ICAssetModel', to_acct['id'], {'price': to_acct['rawPrice']}, {'price': new_to_price}))
    else:
        to_delta = Decimal(0)
        new_to_price = to_acct['rawPrice']
        settle_warnings.append(f'Receipt timestamp is on or before {to_acct["title"]} latest type=2 balance anchor; destination rawPrice is unchanged')

    account_impact = [{
        'role': 'to', 'accountId': to_acct['id'], 'account': to_acct['title'], 'currency': rec_cur,
        'rawPriceBefore': to_acct['rawPrice'], 'delta': _quantize(to_delta, rec_cur), 'projectedRawPrice': new_to_price,
    }]
    if orig_acct is not None and orig_acct['id'] != to_acct['id']:
        account_impact.append({
            'role': 'origin', 'accountId': orig_acct['id'], 'account': orig_acct['title'],
            'currency': orig_acct.get('currency'),
            'rawPriceBefore': orig_acct['rawPrice'], 'delta': '0',
            'projectedRawPrice': orig_acct['rawPrice'],
            'note': 'Origin account already absorbed original expense when marked pending (cST=0)',
        })

    changes = [
        {'field': 'claimStatusType', 'from': 0, 'to': 1},
        {'field': 'realClaimPrice', 'from': None, 'to': settle_text},
        {'field': 'receiptRecord', 'from': None, 'to': receipt_pkey},
    ]
    if to_delta != 0:
        changes.append({'field': f'account:{to_acct["title"]}:rawPrice', 'from': to_acct['rawPrice'], 'to': new_to_price})
    for ex in created_extra:
        changes.append({'field': ex['kind'], 'from': None, 'to': ex['id']})

    before_proj = {
        'claimId': claim_id, 'originalRecordId': rec['id'], 'claimStatusType': 0,
        'originalAmount': orig_text, 'currency': rec_cur,
        'originAccountId': orig_acct_id, 'originAccount': orig_acct['title'] if orig_acct else None,
        'toAccountRawPrice': to_acct['rawPrice'],
    }
    after_proj = {
        'claimId': claim_id, 'mode': mode_label,
        'originalRecordId': rec['id'], 'claimStatusType': 1,
        'originalAmount': settle_text if stay_pending else orig_text,
        'settledAmount': settle_text, 'currency': rec_cur,
        'receiptRecordId': receipt_pkey,
        'toAccountId': to_acct['id'], 'toAccount': to_acct['title'],
        'toAccountRawPrice': new_to_price,
        'extraRecords': created_extra,
    }
    record_ids = [rec['id'], receipt_pkey] + [ex['id'] for ex in created_extra]
    payload = {'kind': 'reimburse-settle', 'targetId': rec['id'], 'seed': seed}
    return {
        'kind': 'reimburse-settle', 'targetId': rec['id'],
        'target': {'type': 'reimburse', 'id': rec['id'], 'claimId': claim_id},
        'planHash': _plan_hash(payload),
        'before': before_proj,
        'after': after_proj,
        'changes': changes,
        'warnings': settle_warnings,
        'accountImpact': account_impact,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'claimId': claim_id, 'recordIds': record_ids, 'accountId': to_acct['id']},
        'expectRecordIds': record_ids,
        'expectToAccountId': to_acct['id'],
        'expectToAccountPrice': new_to_price,
        'expectOrigClaimStatus': 1,
    }


# --------------------------------------------------------------------------- write: delete (atomic whole group)

def plan_delete(options, ctx):
    claim_group = ctx.get('claimGroup') or []
    rec = ctx.get('record')
    if not claim_group and rec is not None:
        claim_group = [rec]
    active_members = [m for m in claim_group if m.get('status') in (0, 1)]
    if not active_members:
        raise IcostError('CLAIM_NOT_FOUND', 'No active reimbursement group matches that ID')

    for m in active_members:
        mctx = m.get('financialContext') or {}
        if m.get('type') not in (0, 4):
            raise IcostError('CLAIM_UNSUPPORTED_RECORD', 'Claim group contains unexpected record type')
        if not mctx.get('claimId'):
            raise IcostError('CLAIM_UNSUPPORTED_RECORD', f'Record {m["id"]} has no claimId; not a reimbursement record (use record delete)')
        for field in ('installmentPKey', 'originalInstallmentPKey', 'refundRelatedPkey', 'combinationRelatedPkey', 'feeRelatedPkey'):
            if mctx.get(field) not in (None, ''):
                raise IcostError('CLAIM_UNSUPPORTED_RECORD', f'Member {m["id"]} carries linked field {field}; delete in iCost App')
        for field in ('discountPrice', 'refundPrice', 'feePrice'):
            val = _decimal_or_none(mctx.get(field))
            if mctx.get(field) not in (None, '') and (val is None or val != 0):
                raise IcostError('CLAIM_UNSUPPORTED_RECORD', f'Member {m["id"]} carries non-zero {field}')
    if not any(m.get('type') == 4 for m in active_members):
        raise IcostError('CLAIM_UNSUPPORTED_RECORD', 'Target is not an active type=4 reimbursement group; ordinary type=0 expenses must use `record delete`')

    accounts_by_id = {a['id']: a for a in ctx.get('accounts', [])}
    currency_rates = ctx.get('currencyRates')
    acct_deltas: dict[str, Decimal] = {}
    skipped_pre_anchor = set()
    for m in active_members:
        mctx = m.get('financialContext') or {}
        if mctx.get('isNotCountAsset'):
            continue
        rtype = m.get('type')
        cst = mctx.get('claimStatusType') or 0
        m_ts = m.get('timestamp') or 0
        m_id = m.get('id') or ''
        if rtype == 4 and cst in (0, 1):
            aid = m.get('accountId') or None
            if aid and aid in accounts_by_id:
                anchor = account_latest_anchor(ctx, aid)
                if not is_after_anchor(m_ts, m_id, anchor):
                    skipped_pre_anchor.add(accounts_by_id[aid].get('title') or aid)
                    continue
                acur = accounts_by_id[aid].get('currency') or 'CNY'
                conv = _convert_amount(m.get('amount'), m.get('currency'), acur, m.get('rates'), currency_rates)
                if conv is None:
                    raise IcostError('UNSUPPORTED_CURRENCY', f'Cannot reverse amount for account {aid}')
                acct_deltas[aid] = acct_deltas.get(aid, Decimal(0)) + Decimal(conv['accountAmount'])
        elif rtype == 4 and cst == 2:
            tid = m.get('toAccountId') or None
            if tid and tid in accounts_by_id:
                anchor = account_latest_anchor(ctx, tid)
                if not is_after_anchor(m_ts, m_id, anchor):
                    skipped_pre_anchor.add(accounts_by_id[tid].get('title') or tid)
                    continue
                acur = accounts_by_id[tid].get('currency') or 'CNY'
                conv = _convert_amount(m.get('amount'), m.get('currency'), acur, m.get('rates'), currency_rates)
                if conv is None:
                    raise IcostError('UNSUPPORTED_CURRENCY', f'Cannot reverse amount for account {tid}')
                acct_deltas[tid] = acct_deltas.get(tid, Decimal(0)) - Decimal(conv['accountAmount'])

    now = now_ms()
    ops = []
    changes = []
    for m in active_members:
        ops.append(tx_update('ICRecordModel', m['id'], _record_lock_fields(m),
                             {'status': 2, 'syncStatus': 0, 'modifyTp': now}))
        changes.append({'field': f'record:{m["id"]}:status', 'from': m.get('status'), 'to': 2})

    account_impact = []
    expected_account_prices = {}
    for aid, delta in sorted(acct_deltas.items()):
        if delta == 0:
            continue
        acct = accounts_by_id[aid]
        acur = acct.get('currency') or 'CNY'
        raw_dec = _decimal_or_none(acct.get('rawPrice'))
        if raw_dec is None:
            raise IcostError('ACCOUNT_BALANCE_UNREADABLE', f'Account {aid} rawPrice is not readable')
        new_price = _quantize(raw_dec + delta, acur)
        ops.append(tx_update('ICAssetModel', aid, {'price': acct['rawPrice']}, {'price': new_price}))
        changes.append({'field': f'account:{acct["title"]}:rawPrice', 'from': acct['rawPrice'], 'to': new_price})
        expected_account_prices[aid] = new_price
        account_impact.append({
            'role': 'reverse', 'accountId': aid, 'account': acct['title'], 'currency': acur,
            'rawPriceBefore': acct['rawPrice'], 'delta': _quantize(delta, acur), 'projectedRawPrice': new_price,
        })

    warnings = ['Soft-deletes all active records in the claim group atomically (status=2, syncStatus=0); iCost purges them on next launch with sync ON']
    if skipped_pre_anchor:
        warnings.append('Records on or before latest type=2 balance anchor do not alter current rawPrice for: ' + ', '.join(sorted(skipped_pre_anchor)))

    claim_id = ((active_members[0].get('financialContext') or {}).get('claimId')) or active_members[0]['id']
    member_ids = [m['id'] for m in active_members]
    payload = {'kind': 'reimburse-delete', 'claimId': claim_id, 'memberIds': sorted(member_ids)}
    return {
        'kind': 'reimburse-delete', 'targetId': claim_id,
        'target': {'type': 'reimburse', 'id': claim_id, 'memberIds': member_ids},
        'planHash': _plan_hash(payload),
        'before': {'claimId': claim_id, 'memberCount': len(active_members), 'memberIds': member_ids},
        'after': {'claimId': claim_id, 'status': 2, 'deletedMemberIds': member_ids},
        'changes': changes,
        'warnings': warnings,
        'accountImpact': account_impact,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'recordIds': member_ids},
        'expectDeletedIds': member_ids,
        'expectAccountPrices': expected_account_prices,
    }


# --------------------------------------------------------------------------- dispatch & readback

def plan(kind, options, ctx):
    if kind == 'reimburse-create':
        return plan_create(options, ctx)
    if kind == 'reimburse-settle':
        return plan_settle(options, ctx)
    if kind == 'reimburse-delete':
        return plan_delete(options, ctx)
    raise IcostError('INTERNAL_ERROR', f'Unknown reimburse kind {kind}')


def verify(plan_obj, data):
    kind = plan_obj['kind']
    diffs = []
    if kind == 'reimburse-create':
        rec = data.get('record')
        exp = plan_obj['expectRecord']
        if not rec:
            diffs.append({'field': 'record', 'expected': exp['id'], 'actual': None})
        else:
            rctx = rec.get('financialContext') or {}
            checks = [
                ('id', rec.get('id'), exp['id']),
                ('type', rec.get('type'), 4),
                ('claimStatusType', rctx.get('claimStatusType'), 0),
                ('claimId', rctx.get('claimId'), exp['claimId']),
                ('amount', rec.get('amount'), exp['amount']),
                ('currency', rec.get('currency'), exp['currency']),
                ('accountId', rec.get('accountId') or None, exp['accountId']),
                ('status', rec.get('status'), 1),
                ('syncStatus', rec.get('syncStatus'), 0),
            ]
            for f, got, wanted in checks:
                if got != wanted:
                    diffs.append({'field': f, 'expected': wanted, 'actual': got})
        if plan_obj.get('expectAccountPrice') is not None:
            acct = data.get('account')
            if not acct or acct.get('rawPrice') != plan_obj['expectAccountPrice']:
                diffs.append({'field': 'account.rawPrice', 'expected': plan_obj['expectAccountPrice'],
                              'actual': acct.get('rawPrice') if acct else None})
        return not diffs, {'record': rec, 'account': data.get('account')}, diffs

    if kind == 'reimburse-settle':
        rec_map = data.get('recordMap') or {}
        for rid in plan_obj['expectRecordIds']:
            row = rec_map.get(rid)
            if not row or row.get('status') != 1 or row.get('syncStatus') != 0:
                diffs.append({'field': f'record:{rid}', 'expected': 'active syncStatus=0',
                              'actual': row.get('status') if row else None})
        orig_row = rec_map.get(plan_obj['targetId'])
        if orig_row and (orig_row.get('financialContext') or {}).get('claimStatusType') != 1:
            diffs.append({'field': 'orig.claimStatusType', 'expected': 1,
                          'actual': (orig_row.get('financialContext') or {}).get('claimStatusType')})
        acct = data.get('account')
        if not acct or acct.get('rawPrice') != plan_obj['expectToAccountPrice']:
            diffs.append({'field': 'toAccount.rawPrice', 'expected': plan_obj['expectToAccountPrice'],
                          'actual': acct.get('rawPrice') if acct else None})
        return not diffs, {'records': rec_map, 'toAccount': acct}, diffs

    if kind == 'reimburse-delete':
        rec_map = data.get('recordMap') or {}
        for rid in plan_obj['expectDeletedIds']:
            row = rec_map.get(rid)
            if not row or row.get('status') != 2 or row.get('syncStatus') != 0:
                diffs.append({'field': f'record:{rid}.status', 'expected': 2,
                              'actual': row.get('status') if row else None})
        accts_by_id = {a['id']: a for a in data.get('accounts', [])}
        for aid, wanted in plan_obj['expectAccountPrices'].items():
            got = (accts_by_id.get(aid) or {}).get('rawPrice')
            if got != wanted:
                diffs.append({'field': f'account:{aid}.rawPrice', 'expected': wanted, 'actual': got})
        return not diffs, {'records': rec_map}, diffs

    raise IcostError('INTERNAL_ERROR', f'Unknown reimburse kind {kind}')
