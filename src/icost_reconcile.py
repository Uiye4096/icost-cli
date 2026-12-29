"""Read-only full-ledger balance reconciliation, reference integrity audit, and duplicate scan (v0.8).

All commands in this module are strictly read-only:
  * `icost reconcile`  Recomputes theoretical balances for every active account from its
                       latest type=2 balance anchor + subsequent deltas (all record types,
                       cross-currency rates + ROUND_HALF_EVEN) and audits claim/refund/fee/
                       tag/category/book/account/combination/installment integrity.
  * `icost dedupe`     Scans for likely duplicate records within a configurable time window
                       (default +/- 120s) + same amount + same currency + same account
                       (optionally same category). Pure read-only; never deletes anything.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
import json
import re

from icost_currencies import CURRENCY_DIGITS
from icost_reader import IcostError
from icost_realm import (_decimal_or_none, _rate_from_rates_json, _table_cross_rate)
from icost_requests import (TIMEZONE, active_books, is_default_book,
                            is_default_book_id, resolve, resolve_book_ref, same_book_id)

UUID_RE = re.compile(r'^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$')
WINDOW_MAX_DAYS = 365
DEFAULT_HISTORY_START_MS = int(dt.datetime(2020, 1, 1, tzinfo=TIMEZONE).timestamp() * 1000)


# --------------------------------------------------------------------------- snapshot fetching

def fetch_records_windowed(reader, from_epoch_ms: int, to_epoch_ms: int,
                           *, window_days: int = WINDOW_MAX_DAYS) -> dict:
    """Fetch records across an arbitrary date range via contiguous <=367-day `finance` windows.

    Avoids the 367-day single-window limit in `src/realm-reader.cjs` `finance` while deduplicating
    records by primary key.
    """
    if not isinstance(window_days, int) or not 1 <= window_days <= 367:
        raise IcostError('INVALID_ARGUMENTS', 'window_days must be 1..367')
    if to_epoch_ms <= from_epoch_ms:
        raise IcostError('INVALID_DATE', 'toEpochMs must be greater than fromEpochMs')
    span_ms = window_days * 86400000
    cursor = from_epoch_ms
    seen: dict[str, dict] = {}
    books, categories, accounts = [], [], []
    metas = []
    schema_version = None
    while cursor < to_epoch_ms:
        chunk_end = min(cursor + span_ms, to_epoch_ms)
        resp = reader({'action': 'finance', 'fromEpochMs': cursor, 'toEpochMs': chunk_end})
        data = resp.get('data') or {}
        if schema_version is None:
            schema_version = resp.get('schemaVersion')
        books = data.get('books', books)
        categories = data.get('categories', categories)
        accounts = data.get('accounts', accounts)
        if resp.get('meta'):
            metas.append(resp['meta'])
        for rec in data.get('records', []):
            rid = rec.get('id')
            if rid and rid not in seen:
                seen[rid] = rec
        cursor = chunk_end
    records = sorted(seen.values(), key=lambda r: (r.get('timestamp') or 0, r.get('id') or ''))
    first_sha = metas[0].get('sourceSha256AtCapture') if metas else None
    source_drifted = any(m.get('sourceSha256AtCapture') != first_sha for m in metas[1:]) if first_sha else False
    meta = dict(metas[-1]) if metas else {}
    if source_drifted:
        meta['sourceChangedBetweenWindows'] = True
    return {
        'schemaVersion': schema_version,
        'meta': meta,
        'data': {
            'books': books, 'categories': categories, 'accounts': accounts,
            'tags': [], 'tagGroups': [], 'regularPlans': [], 'savings': [],
            'currencyRates': None, 'records': records, 'total': len(records),
            'fetchMode': 'windowed-finance',
        },
    }


def fetch_full_snapshot(reader, *, windowed: bool = False,
                        from_epoch_ms: int | None = None,
                        to_epoch_ms: int | None = None) -> dict:
    """Load full active history, preferring atomic `fullAudit` and falling back to <=367d windows."""
    if not windowed:
        try:
            resp = reader({'action': 'fullAudit'})
            if isinstance(resp, dict) and isinstance(resp.get('data'), dict) and 'records' in resp['data']:
                resp['data'].setdefault('fetchMode', 'fullAudit')
                return resp
        except IcostError as error:
            if error.code != 'INVALID_QUERY':
                raise
    start = DEFAULT_HISTORY_START_MS if from_epoch_ms is None else from_epoch_ms
    end = int((dt.datetime.now(TIMEZONE) + dt.timedelta(days=2)).timestamp() * 1000) if to_epoch_ms is None else to_epoch_ms
    return fetch_records_windowed(reader, start, end)


# --------------------------------------------------------------------------- helpers

def _quantize(value: Decimal, currency: str) -> str:
    digits = CURRENCY_DIGITS.get(currency, 2)
    q = Decimal(1) if digits == 0 else Decimal(10) ** (-digits)
    with localcontext() as ctx:
        ctx.prec = max(34, len(value.as_tuple().digits) + digits + 6)
        rounded = value.quantize(q, rounding=ROUND_HALF_EVEN)
        if rounded == 0:
            rounded = Decimal(0).quantize(q)
    text = format(rounded, 'f')
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    return text or '0'


def _convert_for_account(rec: dict, acct_currency: str, currency_rates: dict | None):
    amt = _decimal_or_none(rec.get('amount'))
    if amt is None:
        return None, 'unreadable-amount'
    rcur = rec.get('currency') or acct_currency
    if rcur == acct_currency:
        return amt, 'same-currency'
    rate = _rate_from_rates_json(rec.get('rates'), acct_currency, rcur)
    source = 'record-rates'
    if rate is None and currency_rates is not None:
        rate = _table_cross_rate(currency_rates, acct_currency, rcur)
        source = 'currency-table-fallback'
    if rate is None or rate <= 0:
        return None, 'rate-unavailable'
    digits = CURRENCY_DIGITS.get(acct_currency, 2)
    q = Decimal(1) if digits == 0 else Decimal(10) ** (-digits)
    with localcontext() as ctx:
        ctx.prec = max(34, len(amt.as_tuple().digits) + digits + 12)
        converted = (amt / rate).quantize(q, rounding=ROUND_HALF_EVEN)
    return converted, source


def _parse_date_range(from_date: str | None, to_date: str | None):
    from_ms = to_ms = None
    if from_date is not None:
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', from_date):
            raise IcostError('INVALID_DATE', 'Expected YYYY-MM-DD for --from')
        d = dt.date.fromisoformat(from_date)
        from_ms = dt.datetime.combine(d, dt.time(), TIMEZONE).timestamp() * 1000
    if to_date is not None:
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', to_date):
            raise IcostError('INVALID_DATE', 'Expected YYYY-MM-DD for --to')
        d = dt.date.fromisoformat(to_date)
        to_ms = dt.datetime.combine(d, dt.time(), TIMEZONE).timestamp() * 1000
    if from_ms is not None and to_ms is not None and from_ms >= to_ms:
        raise IcostError('INVALID_DATE', '--from must be earlier than --to')
    return from_ms, to_ms


# --------------------------------------------------------------------------- account balance formula

def account_latest_anchor(ctx: dict, account_id: str | None) -> dict | None:
    """Resolve the latest active type=2 balance anchor for `account_id` from writeContext."""
    if not account_id:
        return None
    by_acct = ctx.get('latestAnchorsByAccount')
    if isinstance(by_acct, dict) and account_id in by_acct:
        return by_acct[account_id]
    acct = ctx.get('account')
    if acct and acct.get('id') == account_id and isinstance(ctx.get('anchors'), list) and ctx['anchors']:
        return ctx['anchors'][0]
    records = ctx.get('records')
    if isinstance(records, list):
        anchors = [r for r in records if r.get('status') in (0, 1) and r.get('type') == 2 and r.get('accountId') == account_id]
        if anchors:
            anchors.sort(key=lambda r: (r.get('timestamp') or 0, r.get('id') or ''))
            a = anchors[-1]
            return {'id': a.get('id'), 'timestamp': a.get('timestamp') or 0, 'amount': a.get('amount')}
    return None


def is_after_anchor(rec_ts: float, rec_id: str, anchor: dict | None) -> bool:
    """True when a non-anchor record affects current account balance relative to `anchor`."""
    if anchor is None:
        return True
    a_ts = anchor.get('timestamp') or 0
    a_id = anchor.get('id') or ''
    return rec_ts > a_ts or (rec_ts == a_ts and rec_id != a_id)


def recompute_account_balances(data: dict, *, account_selector: str | None = None) -> dict:
    """Verify every active (status=1) account balance using the verified anchor + delta formula."""
    records = [r for r in data.get('records', []) if r.get('status') in (0, 1)]
    all_accounts = data.get('accounts', [])
    currency_rates = data.get('currencyRates')
    candidates = [a for a in all_accounts if a.get('status') == 1]
    if account_selector is not None:
        target = resolve(candidates, account_selector)
        candidates = [target]

    # Single-pass O(R) bucketing of anchors and non-anchor records per involved account.
    anchors_by_account: dict[str, list[dict]] = {}
    records_by_account: dict[str, list[dict]] = {}
    candidate_ids = {a['id'] for a in candidates}
    for r in records:
        if r.get('type') == 2:
            aid = r.get('accountId')
            if aid in candidate_ids:
                anchors_by_account.setdefault(aid, []).append(r)
        else:
            acc = r.get('accountId')
            frm = r.get('fromAccountId')
            to = r.get('toAccountId')
            if acc in candidate_ids:
                records_by_account.setdefault(acc, []).append(r)
            if frm in candidate_ids and frm != acc:
                records_by_account.setdefault(frm, []).append(r)
            if to in candidate_ids and to != acc and to != frm:
                records_by_account.setdefault(to, []).append(r)

    items = []
    mismatches = []
    anomalies = []
    for acct in candidates:
        aid = acct['id']
        acur = acct.get('currency') or 'CNY'
        anchors = anchors_by_account.get(aid) or []
        if anchors:
            last_anchor = max(anchors, key=lambda r: (r.get('timestamp') or 0, r.get('id') or ''))
            anchor_val = _decimal_or_none(last_anchor.get('amount'))
            bal = anchor_val if anchor_val is not None else Decimal(0)
            anchor_ts = last_anchor.get('timestamp')
            anchor_id = last_anchor.get('id')
            after = [
                r for r in records_by_account.get(aid, ())
                if (r.get('timestamp') or 0) > anchor_ts
                or ((r.get('timestamp') or 0) == anchor_ts and r.get('id') != anchor_id)
            ]
        else:
            last_anchor = None
            bal = Decimal(0)
            anchor_ts = None
            anchor_id = None
            after = list(records_by_account.get(aid, ()))

        fallback_records = []
        missing_rate_records = []
        unknown_type_records = []
        skipped_not_count = 0
        for rec in after:
            ctx = rec.get('financialContext') or {}
            if ctx.get('isNotCountAsset'):
                skipped_not_count += 1
                continue
            rtype = rec.get('type')
            cst = ctx.get('claimStatusType') or 0
            tt = ctx.get('transferType') or 0
            acc = rec.get('accountId')
            frm = rec.get('fromAccountId')
            to = rec.get('toAccountId')

            amt, rate_src = _convert_for_account(rec, acur, currency_rates)
            if amt is None:
                missing_rate_records.append({'id': rec.get('id'), 'reason': rate_src,
                                             'currency': rec.get('currency'), 'amount': rec.get('amount')})
                continue
            if rate_src == 'currency-table-fallback':
                fallback_records.append({'id': rec.get('id'), 'currency': rec.get('currency'),
                                         'amount': rec.get('amount')})

            if rtype in (0, 7):
                if rtype == 0 and cst == 3:
                    # Partial-reimbursement leftover: original cST=1 already deducted full amount.
                    pass
                elif ctx.get('isOriginInstallment'):
                    ep = _decimal_or_none(ctx.get('extraPrice'))
                    if ep is not None and ep > 0 and acc == aid:
                        bal -= ep
                    elif acc == aid:
                        bal -= amt
                elif acc == aid:
                    bal -= amt
            elif rtype == 1:
                if acc == aid:
                    bal += amt
            elif rtype == 3:
                if tt == 0:
                    if frm == aid:
                        bal -= amt
                    if to == aid:
                        bal += amt
                elif tt in (1, 4):
                    if acc == aid:
                        bal -= amt
                elif tt in (3, 6):
                    if frm == aid:
                        bal -= amt
                elif tt == 5:
                    if to == aid:
                        bal += amt
                else:
                    unknown_type_records.append({'id': rec.get('id'), 'type': rtype, 'transferType': tt})
            elif rtype == 4:
                if cst in (0, 1):
                    if acc == aid:
                        bal -= amt
                    elif cst == 1 and not acc and frm == aid:
                        anomalies.append({
                            'kind': 'legacy-claim-missing-accountId',
                            'accountId': aid, 'account': acct.get('title'), 'recordId': rec.get('id'),
                            'message': 'Post-anchor cST=1 record has empty accountId; iCost binary skips accountID=null',
                        })
                elif cst == 2:
                    if to == aid:
                        bal += amt
                elif cst == 4:
                    # Excess income: cST=2 already credited full receipt to toAccountId.
                    pass
                else:
                    unknown_type_records.append({'id': rec.get('id'), 'type': rtype, 'claimStatusType': cst})
            elif rtype == 5:
                if acc == aid:
                    bal += amt
            else:
                unknown_type_records.append({'id': rec.get('id'), 'type': rtype})

        computed_str = _quantize(bal, acur)
        raw_str = acct.get('rawPrice') or '0'
        raw_dec = _decimal_or_none(raw_str)
        computed_dec = Decimal(computed_str)
        diff_dec = (computed_dec - raw_dec) if raw_dec is not None else None
        diff_str = _quantize(diff_dec, acur) if diff_dec is not None else None
        matched = (diff_dec == Decimal(0)) and not missing_rate_records and not unknown_type_records

        entry = {
            'accountId': aid,
            'account': acct.get('title'),
            'currency': acur,
            'accountType': acct.get('accountType'),
            'archived': bool(acct.get('archived')),
            'hidden': bool(acct.get('hidden')),
            'rawPrice': raw_str,
            'computedPrice': computed_str,
            'diff': diff_str,
            'matched': matched,
            'anchorId': anchor_id,
            'anchorPrice': last_anchor.get('amount') if last_anchor else None,
            'anchorTimestamp': anchor_ts,
            'recordCountAfterAnchor': len(after),
            'skippedNotCountAsset': skipped_not_count,
            'fallbackRateRecords': fallback_records,
            'missingRateRecords': missing_rate_records,
            'unknownTypeRecords': unknown_type_records,
        }
        items.append(entry)
        if not matched:
            mismatches.append(entry)

    return {
        'totalAccounts': len(items),
        'matchedCount': sum(1 for x in items if x['matched']),
        'mismatchCount': len(mismatches),
        'items': items,
        'mismatches': mismatches,
        'anomalies': anomalies,
    }


# --------------------------------------------------------------------------- integrity audit

def scan_integrity(data: dict, *, stale_claim_days: int = 30) -> dict:
    from icost_reimburse import classify_claim_groups

    records = [r for r in data.get('records', []) if r.get('status') in (0, 1)]
    books_by_id = {b['id']: b for b in data.get('books', [])}
    accounts_by_id = {a['id']: a for a in data.get('accounts', [])}
    categories_by_id = {c['id']: c for c in data.get('categories', [])}
    tags_by_id = {t['id']: t for t in data.get('tags', [])}
    plans_by_id = {p['id']: p for p in data.get('regularPlans', [])}

    # 1. Claims
    claim_analysis = classify_claim_groups(records, accounts_by_id, categories_by_id, books_by_id,
                                           stale_claim_days=stale_claim_days)

    # 2. Refunds
    refund_groups: dict[str, list[dict]] = {}
    refund_missing_key = []
    for r in records:
        ctx = r.get('financialContext') or {}
        rk = ctx.get('refundRelatedPkey') or ''
        rp = _decimal_or_none(ctx.get('refundPrice'))
        if rk:
            refund_groups.setdefault(rk, []).append(r)
        elif r.get('type') == 5 or (rp is not None and rp != 0):
            refund_missing_key.append({'id': r.get('id'), 'type': r.get('type'),
                                       'amount': r.get('amount'), 'refundPrice': ctx.get('refundPrice')})
    dangling_refunds = []
    refund_amount_mismatches = []
    for rk, members in sorted(refund_groups.items()):
        origins = [m for m in members if m.get('type') != 5]
        refunds = [m for m in members if m.get('type') == 5]
        if len(origins) != 1 or not refunds:
            dangling_refunds.append({
                'refundRelatedPkey': rk, 'originCount': len(origins), 'refundCount': len(refunds),
                'recordIds': [m.get('id') for m in members],
            })
            continue
        orig = origins[0]
        orig_rp = _decimal_or_none((orig.get('financialContext') or {}).get('refundPrice')) or Decimal(0)
        sum_ref = sum(((_decimal_or_none(x.get('amount')) or Decimal(0)) for x in refunds), Decimal(0))
        if orig_rp != sum_ref:
            refund_amount_mismatches.append({
                'refundRelatedPkey': rk, 'originId': orig.get('id'),
                'originRefundPrice': str(orig_rp), 'refundRecordSum': str(sum_ref),
            })

    # 3. Fees
    recs_by_id = {r['id']: r for r in records}
    referenced_fee_ids = set()
    dangling_fee_links = []
    fee_price_mismatches = []
    fee_account_mismatches = []
    for r in records:
        ctx = r.get('financialContext') or {}
        fk = ctx.get('feeRelatedPkey') or ''
        if not fk:
            continue
        referenced_fee_ids.add(fk)
        partner = recs_by_id.get(fk)
        if partner is None:
            dangling_fee_links.append({'recordId': r.get('id'), 'feeRelatedPkey': fk, 'reason': 'missing-or-deleted'})
            continue
        p_ctx = partner.get('financialContext') or {}
        if partner.get('type') != 3 or p_ctx.get('transferType') != 1:
            dangling_fee_links.append({'recordId': r.get('id'), 'feeRelatedPkey': fk, 'reason': 'partner-not-fee-type'})
        main_fp = _decimal_or_none(ctx.get('feePrice'))
        part_p = _decimal_or_none(partner.get('amount'))
        if main_fp is not None and part_p is not None and main_fp != part_p:
            fee_price_mismatches.append({'recordId': r.get('id'), 'feeRecordId': fk,
                                         'feePrice': str(main_fp), 'partnerAmount': str(part_p)})
        in_asset = ctx.get('feeInAssetPkey') or ''
        if in_asset and partner.get('accountId') and in_asset != partner.get('accountId'):
            fee_account_mismatches.append({
                'recordId': r.get('id'), 'feeRecordId': fk,
                'feeInAssetPkey': in_asset, 'partnerAccountId': partner.get('accountId'),
                'note': 'Known iCost quirk: feeInAssetPkey differs from partner.accountId; trust partner.accountId',
            })
    orphan_fee_records = [
        {'id': r.get('id'), 'amount': r.get('amount'), 'accountId': r.get('accountId')}
        for r in records
        if r.get('type') == 3 and (r.get('financialContext') or {}).get('transferType') == 1
        and r.get('id') not in referenced_fee_ids
    ]

    # 4. Tags (when tag catalog is available)
    dangling_tag_tokens: dict[str, int] = {}
    dangling_tag_records = 0
    malformed_tag_records = []
    for r in records:
        raw_tags = r.get('tagKeys')
        if not raw_tags:
            continue
        tokens = raw_tags.split('#')
        if any(not UUID_RE.fullmatch(t) for t in tokens):
            malformed_tag_records.append({'id': r.get('id'), 'tagKeys': raw_tags})
        if tags_by_id:
            has_dangling = False
            for t in tokens:
                if t and t not in tags_by_id:
                    dangling_tag_tokens[t] = dangling_tag_tokens.get(t, 0) + 1
                    has_dangling = True
            if has_dangling:
                dangling_tag_records += 1

    # 5. Categories & References
    orphan_categories = []
    deleted_categories = []
    category_book_mismatches = []
    missing_books = []
    missing_accounts = []
    for r in records:
        cid = r.get('categoryId')
        bid = r.get('bookId')
        if bid and bid not in books_by_id:
            missing_books.append({'recordId': r.get('id'), 'bookId': bid})
        if cid:
            cat = categories_by_id.get(cid)
            if cat is None:
                orphan_categories.append({'recordId': r.get('id'), 'categoryId': cid,
                                          'categoryIconTitle': r.get('categoryIconTitle')})
            else:
                if cat.get('deleted'):
                    deleted_categories.append({'recordId': r.get('id'), 'categoryId': cid,
                                               'categoryTitle': cat.get('title')})
                if bid and cat.get('bookId') and cat.get('bookId') != bid:
                    category_book_mismatches.append({'recordId': r.get('id'), 'recordBookId': bid,
                                                     'categoryId': cid, 'categoryBookId': cat.get('bookId')})
        for field in ('accountId', 'fromAccountId', 'toAccountId'):
            aid = r.get(field)
            if aid and aid not in accounts_by_id:
                missing_accounts.append({'recordId': r.get('id'), 'field': field, 'accountId': aid})

    # 6. Combination records (avoid double-counting!)
    combo_parents = [r for r in records if (r.get('financialContext') or {}).get('combinationFlag') == 1]
    combo_children = [r for r in records if (r.get('financialContext') or {}).get('combinationFlag') == 0
                      and (r.get('financialContext') or {}).get('combinationRelatedPkey')]
    combo_issues = []
    for parent in combo_parents:
        rel_str = (parent.get('financialContext') or {}).get('combinationRelatedPkey') or ''
        child_ids = [c.strip() for c in rel_str.split(',') if c.strip()]
        children = [recs_by_id[cid] for cid in child_ids if cid in recs_by_id]
        missing_children = [cid for cid in child_ids if cid not in recs_by_id]
        parent_amt = _decimal_or_none(parent.get('amount')) or Decimal(0)
        child_sum = sum(((_decimal_or_none(c.get('amount')) or Decimal(0)) for c in children), Decimal(0))
        if missing_children or parent_amt != child_sum:
            combo_issues.append({
                'parentId': parent.get('id'), 'expectedChildren': child_ids,
                'missingChildren': missing_children, 'parentAmount': str(parent_amt),
                'childrenSum': str(child_sum),
            })

    # 7. Installments
    from icost_installment import compute_account_installment_price, format_decimal_str
    inst_records = [r for r in records if (r.get('financialContext') or {}).get('installmentPKey')
                    or (r.get('type') == 3 and (r.get('financialContext') or {}).get('transferType') in (4, 5, 6))]
    dangling_inst_plans = []
    deleted_plan_records = []
    if plans_by_id:
        for r in inst_records:
            ipk = (r.get('financialContext') or {}).get('installmentPKey')
            if ipk and ipk not in plans_by_id:
                dangling_inst_plans.append({'recordId': r.get('id'), 'installmentPKey': ipk})
            elif ipk and plans_by_id[ipk].get('status') == 2:
                deleted_plan_records.append({'recordId': r.get('id'), 'installmentPKey': ipk})

    inst_plans = [p for p in plans_by_id.values() if p.get('isInstallment')]
    active_inst_plans = [p for p in inst_plans if p.get('status') != 2]
    creation_by_plan: dict[str, list[dict]] = {}
    for r in inst_records:
        fc = r.get('financialContext') or {}
        if r.get('type') == 3 and fc.get('transferType') in (5, 6) and fc.get('installmentPKey'):
            creation_by_plan.setdefault(fc['installmentPKey'], []).append(r)

    missing_creation_plans = []
    price_array_mismatches = []
    for p in active_inst_plans:
        pid = p['id']
        if not creation_by_plan.get(pid):
            missing_creation_plans.append(pid)
        mc = int(p.get('maxCount') or 0)
        p_arr = [_decimal_or_none(x) for x in str(p.get('installmentPrices') or '').split(';') if x]
        total_p = _decimal_or_none(p.get('price'))
        if mc <= 0 or len(p_arr) != mc or any(x is None for x in p_arr) or (total_p is not None and sum(p_arr, Decimal(0)) != total_p):
            price_array_mismatches.append({'planId': pid, 'field': 'installmentPrices',
                                           'maxCount': mc, 'arrayLen': len(p_arr), 'price': p.get('price')})
        tot_i = _decimal_or_none(p.get('totalInterest')) or Decimal(0)
        i_arr = [_decimal_or_none(x) for x in str(p.get('interestPrices') or '').split(';') if x]
        if tot_i > 0:
            if len(i_arr) != mc or any(x is None for x in i_arr) or sum(i_arr, Decimal(0)) != tot_i:
                price_array_mismatches.append({'planId': pid, 'field': 'interestPrices',
                                               'maxCount': mc, 'arrayLen': len(i_arr), 'totalInterest': p.get('totalInterest')})

    account_inst_prices = []
    for acct in data.get('accounts', []):
        if acct.get('status') != 1 or acct.get('accountType') != 1:
            continue
        aid = acct['id']
        computed_ip = compute_account_installment_price(inst_plans, aid)
        stored_ip = acct.get('installmentPrice')
        has_active = any((p.get('installmentAccountId') or p.get('accountId')) == aid for p in active_inst_plans)
        stored_dec = _decimal_or_none(stored_ip)
        computed_dec = _decimal_or_none(computed_ip) or Decimal(0)
        if has_active or (stored_dec is not None and stored_dec != 0):
            stored_norm = format_decimal_str(stored_dec) if stored_dec is not None else None
            has_unfinished = any(
                (p.get('installmentAccountId') or p.get('accountId')) == aid
                and int(p.get('handledCount') or 0) < int(p.get('maxCount') or 0)
                for p in active_inst_plans
            )
            account_inst_prices.append({
                'accountId': aid,
                'account': acct.get('title'),
                'storedInstallmentPrice': stored_ip,
                'computedInstallmentPrice': computed_ip,
                'hasUnfinishedPlan': has_unfinished,
                'matched': stored_norm == computed_ip,
            })

    return {
        'claims': {
            'totalGroups': claim_analysis['summary']['totalGroups'],
            'pendingCount': claim_analysis['summary']['pendingCount'],
            'inFlightCount': claim_analysis['summary']['inFlightCount'],
            'staleInFlightCount': len(claim_analysis['staleInFlight']),
            'staleInFlight': claim_analysis['staleInFlight'],
            'cancelledLikeCount': claim_analysis['summary']['cancelledLikeCount'],
            'unknownShapeCount': claim_analysis['summary']['unknownShapeCount'],
            'unknownGroups': claim_analysis['unknownGroups'],
            'missingClaimIdCount': len(claim_analysis['missingClaimId']),
            'missingClaimId': claim_analysis['missingClaimId'],
            'equationMismatches': claim_analysis['equationMismatches'],
        },
        'refunds': {
            'groupCount': len(refund_groups),
            'missingKeyCount': len(refund_missing_key),
            'missingKey': refund_missing_key,
            'danglingGroupCount': len(dangling_refunds),
            'danglingGroups': dangling_refunds,
            'amountMismatchCount': len(refund_amount_mismatches),
            'amountMismatches': refund_amount_mismatches,
        },
        'fees': {
            'danglingLinkCount': len(dangling_fee_links),
            'danglingLinks': dangling_fee_links,
            'orphanFeeCount': len(orphan_fee_records),
            'orphanFeeRecords': orphan_fee_records,
            'priceMismatchCount': len(fee_price_mismatches),
            'priceMismatches': fee_price_mismatches,
            'feeInAssetMismatchCount': len(fee_account_mismatches),
            'feeInAssetMismatches': fee_account_mismatches,
        },
        'tags': {
            'catalogChecked': bool(tags_by_id),
            'danglingTokenCount': len(dangling_tag_tokens),
            'danglingRecordCount': dangling_tag_records,
            'danglingTokens': [{'pKey': k, 'count': v} for k, v in sorted(dangling_tag_tokens.items())],
            'malformedRecordCount': len(malformed_tag_records),
            'malformedRecords': malformed_tag_records,
        },
        'categories': {
            'orphanCategoryCount': len(orphan_categories),
            'orphanCategories': orphan_categories[:50],
            'deletedCategoryRecordCount': len(deleted_categories),
            'deletedCategoryRecords': deleted_categories[:50],
            'bookMismatchCount': len(category_book_mismatches),
            'bookMismatches': category_book_mismatches[:50],
        },
        'references': {
            'missingBookRefCount': len(missing_books),
            'missingBookRefs': missing_books[:50],
            'missingAccountRefCount': len(missing_accounts),
            'missingAccountRefs': missing_accounts[:50],
        },
        'combinations': {
            'parentCount': len(combo_parents),
            'childCount': len(combo_children),
            'parentIds': [p.get('id') for p in combo_parents],
            'issueCount': len(combo_issues),
            'issues': combo_issues,
            'doubleCountWarning': (
                f'Detected {len(combo_parents)} combination parent record(s) (combinationFlag=1, accountId=null); '
                'skip combinationFlag=1 parents in expense/income totals to avoid double-counting child records.'
                if combo_parents else None
            ),
        },
        'installments': {
            'planCount': len(inst_plans),
            'activePlanCount': len(active_inst_plans),
            'recordCount': len(inst_records),
            'danglingPlanRefCount': len(dangling_inst_plans),
            'danglingPlanRefs': dangling_inst_plans,
            'deletedPlanRecordCount': len(deleted_plan_records),
            'deletedPlanRecords': deleted_plan_records,
            'missingCreationRecordCount': len(missing_creation_plans),
            'missingCreationPlanIds': missing_creation_plans,
            'priceArrayMismatchCount': len(price_array_mismatches),
            'priceArrayMismatches': price_array_mismatches,
            'accountInstallmentPriceMismatchCount': sum(1 for x in account_inst_prices if not x['matched']),
            'activeAccountInstallmentPriceMismatchCount': sum(
                1 for x in account_inst_prices if not x['matched'] and x.get('hasUnfinishedPlan')
            ),
            'accountInstallmentPrices': account_inst_prices,
        },
    }


def _monthly_cli_preview(records: list[dict]) -> list[dict]:
    """Non-authoritative CLI predicate monthly breakdown (skips combination parents)."""
    by_month: dict[str, dict] = {}
    for r in records:
        ctx = r.get('financialContext') or {}
        if ctx.get('combinationFlag') == 1:
            continue
        if r.get('noCount'):
            continue
        rtype = r.get('type')
        cst = ctx.get('claimStatusType') or 0
        tt = ctx.get('transferType') or 0
        rst = ctx.get('refundStatusType') or 0
        bucket = None
        if rtype == 0 or (rtype == 3 and tt == 1) or (rtype == 4 and cst == 3):
            bucket = 'expense'
        elif rtype == 1 or (rtype == 3 and tt == 2) or (rtype == 4 and cst == 4) or (rtype == 5 and rst == 1):
            bucket = 'income'
        if bucket is None:
            continue
        amt = _decimal_or_none(r.get('amount'))
        if amt is None:
            continue
        cur = r.get('currency') or 'CNY'
        month = dt.datetime.fromtimestamp((r.get('timestamp') or 0) / 1000, TIMEZONE).strftime('%Y-%m')
        entry = by_month.setdefault(month, {'month': month, 'expense': {}, 'income': {}})
        entry[bucket][cur] = entry[bucket].get(cur, Decimal(0)) + amt
    out = []
    for month in sorted(by_month):
        entry = by_month[month]
        out.append({
            'month': month,
            'expense': {c: _quantize(v, c) for c, v in sorted(entry['expense'].items())},
            'income': {c: _quantize(v, c) for c, v in sorted(entry['income'].items())},
        })
    return out


def format_reconcile(data: dict, *, account_selector: str | None = None,
                       stale_claim_days: int = 30, include_monthly: bool = False) -> dict:
    balances = recompute_account_balances(data, account_selector=account_selector)
    integrity = scan_integrity(data, stale_claim_days=stale_claim_days)
    result = {
        'readOnly': True,
        'fetchMode': data.get('fetchMode', 'fullAudit'),
        'totalRecordsScanned': len([r for r in data.get('records', []) if r.get('status') in (0, 1)]),
        'balances': balances,
        'integrity': integrity,
        'summary': {
            'accountsChecked': balances['totalAccounts'],
            'accountsMatched': balances['matchedCount'],
            'accountsMismatched': balances['mismatchCount'],
            'pendingClaims': integrity['claims']['pendingCount'],
            'inFlightClaims': integrity['claims']['inFlightCount'],
            'staleInFlightClaims': integrity['claims']['staleInFlightCount'],
            'danglingTagRecords': integrity['tags']['danglingRecordCount'],
            'danglingRefundGroups': integrity['refunds']['danglingGroupCount'],
            'danglingFeeLinks': integrity['fees']['danglingLinkCount'],
            'orphanCategories': integrity['categories']['orphanCategoryCount'],
            'combinationParents': integrity['combinations']['parentCount'],
            'installmentPriceArrayMismatches': integrity['installments']['priceArrayMismatchCount'],
            'missingInstallmentCreationRecords': integrity['installments']['missingCreationRecordCount'],
            'accountInstallmentPriceMismatches': integrity['installments']['accountInstallmentPriceMismatchCount'],
            'activeAccountInstallmentPriceMismatches': integrity['installments']['activeAccountInstallmentPriceMismatchCount'],
        },
    }
    if include_monthly:
        result['monthlyPreview'] = {
            'basis': 'CLI predicate preview (excludes combinationFlag=1 parents & noCount records); not an App UI certification',
            'months': _monthly_cli_preview([r for r in data.get('records', []) if r.get('status') in (0, 1)]),
        }
    return result


# --------------------------------------------------------------------------- read-only duplicate scan

def format_dedupe(data: dict, *, window_seconds: int = 120,
                    book: str | None = None, account: str | None = None,
                    from_date: str | None = None, to_date: str | None = None,
                    same_category: bool = False, include_transfers: bool = True) -> dict:
    if not isinstance(window_seconds, int) or window_seconds < 0 or window_seconds > 86400:
        raise IcostError('INVALID_ARGUMENTS', '--window must be an integer between 0 and 86400 seconds')
    from_ms, to_ms = _parse_date_range(from_date, to_date)
    books_by_id = {b['id']: b for b in data.get('books', [])}
    accounts_by_id = {a['id']: a for a in data.get('accounts', [])}
    categories_by_id = {c['id']: c for c in data.get('categories', [])}

    selected_book = resolve_book_ref(active_books(data.get('books', [])), book) if book else None
    book_id = (None if is_default_book(selected_book) else selected_book['id']) if selected_book else None
    account_id = resolve([a for a in data.get('accounts', []) if a.get('status') == 1], account)['id'] if account else None

    records = [r for r in data.get('records', []) if r.get('status') in (0, 1) and r.get('type') != 2]
    filtered = []
    for r in records:
        if not include_transfers and r.get('type') == 3:
            continue
        if selected_book is not None and not same_book_id(r.get('bookId'), book_id):
            continue
        if account_id is not None and account_id not in (r.get('accountId'), r.get('fromAccountId'), r.get('toAccountId')):
            continue
        ts = r.get('timestamp') or 0
        if from_ms is not None and ts < from_ms:
            continue
        if to_ms is not None and ts >= to_ms:
            continue
        filtered.append(r)

    buckets: dict[tuple, list[dict]] = {}
    for r in filtered:
        amt = _decimal_or_none(r.get('amount'))
        if amt is None:
            continue
        cur = r.get('currency') or 'CNY'
        amt_norm = amt.normalize()
        cst = (r.get('financialContext') or {}).get('claimStatusType') or 0
        acct_key = (r.get('accountId') or '', r.get('fromAccountId') or '', r.get('toAccountId') or '')
        key = (r.get('type'), cst, str(amt_norm), cur, acct_key, r.get('categoryId') if same_category else None)
        buckets.setdefault(key, []).append(r)

    window_ms = window_seconds * 1000
    groups = []
    candidate_records = 0
    for key, rows in buckets.items():
        if len(rows) < 2:
            continue
        rows.sort(key=lambda r: (r.get('timestamp') or 0, r.get('id') or ''))
        cluster = [rows[0]]
        for r in rows[1:]:
            if abs((r.get('timestamp') or 0) - (cluster[-1].get('timestamp') or 0)) <= window_ms:
                cluster.append(r)
            else:
                if len(cluster) >= 2:
                    groups.append(cluster)
                    candidate_records += len(cluster)
                cluster = [r]
        if len(cluster) >= 2:
            groups.append(cluster)
            candidate_records += len(cluster)

    groups.sort(key=lambda g: -(g[0].get('timestamp') or 0))
    formatted_groups = []
    for idx, cluster in enumerate(groups, 1):
        first = cluster[0]
        span_sec = round(((cluster[-1].get('timestamp') or 0) - (first.get('timestamp') or 0)) / 1000.0, 3)
        aid = first.get('accountId') or None
        fid = first.get('fromAccountId') or None
        tid = first.get('toAccountId') or None
        cid = first.get('categoryId') or None
        formatted_groups.append({
            'groupIndex': idx,
            'type': first.get('type'),
            'amount': first.get('amount'),
            'currency': first.get('currency'),
            'accountId': aid,
            'account': (accounts_by_id.get(aid) or {}).get('title') if aid else None,
            'fromAccountId': fid,
            'fromAccount': (accounts_by_id.get(fid) or {}).get('title') if fid else None,
            'toAccountId': tid,
            'toAccount': (accounts_by_id.get(tid) or {}).get('title') if tid else None,
            'categoryId': cid if same_category else None,
            'category': (categories_by_id.get(cid) or {}).get('title') if same_category and cid else None,
            'count': len(cluster),
            'spanSeconds': span_sec,
            'records': [
                {
                    'id': r.get('id'),
                    'timestamp': r.get('timestamp'),
                    'date': dt.datetime.fromtimestamp((r.get('timestamp') or 0) / 1000, TIMEZONE).strftime('%Y-%m-%d'),
                    'time': dt.datetime.fromtimestamp((r.get('timestamp') or 0) / 1000, TIMEZONE).strftime('%H:%M:%S'),
                    'bookId': r.get('bookId'),
                    'book': (books_by_id.get('default') if is_default_book_id(r.get('bookId'))
                             else books_by_id.get(r.get('bookId')) or {}).get('title'),
                    'categoryId': r.get('categoryId'),
                    'category': (categories_by_id.get(r.get('categoryId')) or {}).get('title') or r.get('categoryIconTitle'),
                    'remark': r.get('remark'),
                    'syncStatus': r.get('syncStatus'),
                    'claimId': (r.get('financialContext') or {}).get('claimId'),
                    'claimStatusType': (r.get('financialContext') or {}).get('claimStatusType'),
                    'installmentPKey': (r.get('financialContext') or {}).get('installmentPKey'),
                    'isAutoRecord': bool((r.get('financialContext') or {}).get('isAutoRecord')),
                }
                for r in cluster
            ],
        })

    return {
        'readOnly': True,
        'autoDelete': False,
        'windowSeconds': window_seconds,
        'sameCategory': same_category,
        'includeTransfers': include_transfers,
        'totalRecordsScanned': len(filtered),
        'candidateGroupCount': len(formatted_groups),
        'candidateRecordCount': candidate_records,
        'groups': formatted_groups,
    }
