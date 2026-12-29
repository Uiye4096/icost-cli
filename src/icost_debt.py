"""Borrow / Lend debt accounts and records (ICAssetModel accountType=2 + ICRecordModel type=3) (v0.7).

Observed iCost 4.7.0 protocol (real ledger dump + static binary analysis 2026-12-26):
  * Borrow account: ICAssetModel with accountType=2, depositType=0, classifyName="借入"
    - price < 0 means still owed; price == "0" means settled
  * Lend account:   ICAssetModel with accountType=2, depositType=1, classifyName="借出"
    - price > 0 means still receivable; price == "0" means settled
  * Borrow / Repay / Lend / Collect records are standard ICRecordModel(type=3, transferType=0,
    status=1, syncStatus=0, mutipleBookPkey=null, typePkey=null, typeIconName="转账",
    typeIconTitle="转账") bidirectional transfers with positive price:
      - borrow:  from=debt, to=cash   (debt price -= amt, cash price += amt)
      - repay:   from=cash, to=debt   (debt price += amt, cash price -= amt)
      - lend:    from=cash, to=debt   (debt price += amt, cash price -= amt)
      - collect: from=debt, to=cash   (debt price -= amt, cash price += amt)
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import json
import re
import uuid

from icost_accounts import (ASSET_DEFAULTS, _book_json_dumps, _deterministic_pkey,
                            _plist_append, _plist_dumps, _sort_row,
                            account_locks, project_account, resolve_account,
                            resolve_asset_group)
from icost_catalog import catalog
from icost_currencies import CURRENCY_DIGITS, currency_code
from icost_reader import IcostError
from icost_realm import (_decimal_or_none, _plan_hash, _validate_account_name,
                         fixed_amount, tx_create, tx_update)
from icost_requests import TEST_ID, TIMEZONE, active_books, is_default_book, resolve, resolve_book_ref
import icost_realm as _realm_module


def now_ms():
    return _realm_module.now_ms()


UUID_RE = re.compile(r'^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$')
DEBT_KINDS = {'borrow': 0, 'lend': 1}
DEBT_KIND_LABELS = {0: 'borrow', 1: 'lend'}
DEBT_CLASSIFY_NAMES = {0: '借入', 1: '借出'}

DEBT_RECORD_DEFAULTS = {
    'typePkey': None, 'accountID': None, 'claimStatusType': 0, 'claimId': None,
    'isCustomClaim': False, 'realClaimPrice': None, 'refundPrice': None, 'refundRelatedPkey': None,
    'transferType': 0, 'feePrice': None, 'feeRelatedPkey': None, 'feeInAssetPkey': None,
    'discountPrice': None, 'discountRelatedPkey': None, 'discountInAssetPkey': None,
    'autoAccountKey': None, 'isAutoRecord': False, 'isNoCountBudget': False, 'isNotCountOutcome': False,
    'images': None, 'imageKeys': '', 'totalInstallmentCount': 0, 'currentInstallmentIndex': 0,
    'installmentPKey': None, 'originalInstallmentPKey': None, 'isOriginInstallment': False,
    'isNotCountAsset': False, 'locationName': None, 'locationInfo': None, 'locationShortName': None,
    'tagKeys': None, 'refundStatusType': 0, 'refundRemark': None, 'claimRemark': None,
    'assetUpdateType': 0, 'combinationFlag': 0, 'combinationRelatedPkey': None, 'extraPrice': None,
}


# --------------------------------------------------------------------- helpers

def _decimal_str(value: Decimal, currency: str) -> str:
    digits = CURRENCY_DIGITS.get(currency, 2)
    q = Decimal(1) if digits == 0 else Decimal(10) ** (-digits)
    if value == 0:
        return '0'
    quantized = value.quantize(q)
    text = format(quantized, 'f')
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    return text or '0'


def _same_currency_rates(currency: str) -> str:
    if currency == 'CNY':
        return '{"CNY":{"CNY":1}}'
    return json.dumps({currency: {currency: 1}}, separators=(',', ':'))


def _parse_date(text: str) -> dt.date:
    if not isinstance(text, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', text.strip()):
        raise IcostError('INVALID_DATE', f'Date must be YYYY-MM-DD; got {text!r}')
    try:
        return dt.date.fromisoformat(text.strip())
    except ValueError as error:
        raise IcostError('INVALID_DATE', f'Invalid calendar date {text!r}') from error


def _parse_time(text: str) -> tuple[int, int]:
    if not isinstance(text, str) or not re.fullmatch(r'\d{2}:\d{2}', text.strip()):
        raise IcostError('INVALID_TIME', f'Time must be HH:mm; got {text!r}')
    hh, mm = (int(x) for x in text.strip().split(':'))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise IcostError('INVALID_TIME', f'Invalid time {text!r}')
    return hh, mm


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


def resolve_debt_account(accounts, selector, *, kind=None):
    if not isinstance(selector, str) or not selector or len(selector) > 512:
        raise IcostError('INVALID_ARGUMENTS', 'Debt account must be a non-empty name or stable ID')
    pool_all_debt = [a for a in accounts if a.get('accountType') == 2 and a.get('status') == 1]
    pool = pool_all_debt
    if kind is not None:
        dep = DEBT_KINDS[kind] if kind in DEBT_KINDS else kind
        pool = [a for a in pool_all_debt if a.get('depositType') == dep]
    by_id = [a for a in pool if a.get('id') == selector]
    matches = by_id if by_id else [a for a in pool if a.get('title') == selector]
    if not matches:
        if kind is not None:
            wrong_kind = [a for a in pool_all_debt if a.get('id') == selector or a.get('title') == selector]
            if wrong_kind:
                raise IcostError('DEBT_KIND_MISMATCH',
                                 f'Debt account {selector!r} is not a {kind} account (accountType=2, depositType={dep})')
        all_match = [a for a in accounts if a.get('id') == selector or a.get('title') == selector]
        if all_match and all(a.get('accountType') != 2 for a in all_match):
            raise IcostError('NOT_A_DEBT_ACCOUNT', f'Account {selector!r} is not a borrow/lend account (accountType=2)')
        raise IcostError('DEBT_ACCOUNT_NOT_FOUND', f'No borrow/lend account matches {selector!r}; run `icost debt list`')
    if len(matches) > 1:
        raise IcostError('ACCOUNT_AMBIGUOUS', f'Multiple debt accounts match {selector!r}; pass the stable account ID or --kind')
    return matches[0]


def _summarize_debt(acct: dict, records: list[dict], accounts_by_id: dict | None = None) -> tuple[dict, list[dict]]:
    aid = acct['id']
    cur = acct.get('currency') or 'CNY'
    dep = acct.get('depositType')
    kind_label = DEBT_KIND_LABELS.get(dep, 'unknown')
    in_total = Decimal(0)
    out_total = Decimal(0)
    other_count = 0
    history = []
    for r in records:
        if r.get('status') not in (0, 1):
            continue
        is_from = r.get('fromAccountId') == aid
        is_to = r.get('toAccountId') == aid
        is_acct = r.get('accountId') == aid
        if not (is_from or is_to or is_acct):
            continue
        amt = _decimal_or_none(r.get('amount')) or Decimal(0)
        direction = 'other'
        if r.get('type') == 3 and (is_from or is_to):
            if is_from:
                out_total += amt
                direction = 'borrow' if dep == 0 else 'collect'
            else:
                in_total += amt
                direction = 'repay' if dep == 0 else 'lend'
        else:
            other_count += 1
        counterparty_id = r.get('toAccountId') if is_from else (r.get('fromAccountId') if is_to else None)
        counterparty = (accounts_by_id or {}).get(counterparty_id)
        history.append({
            'id': r.get('id'),
            'direction': direction,
            'type': r.get('type'),
            'amount': r.get('amount'),
            'currency': r.get('currency'),
            'fromAccountId': r.get('fromAccountId'),
            'toAccountId': r.get('toAccountId'),
            'counterpartyId': counterparty_id,
            'counterparty': counterparty.get('title') if counterparty else None,
            'remark': r.get('remark'),
            'timestamp': r.get('timestamp'),
            'syncStatus': r.get('syncStatus'),
        })
    raw_dec = _decimal_or_none(acct.get('rawPrice')) or Decimal(0)
    transfer_net = (in_total - out_total) if dep == 0 else (in_total - out_total)
    # borrow: in=repay, out=borrow -> net = repaid - borrowed (<=0)
    # lend:   in=lend,  out=collect -> net = lent - collected (>=0)
    settled = raw_dec == Decimal(0)
    summary = {
        **project_account(acct),
        'kind': kind_label,
        'remark': acct.get('remark') or '',
        'borrowStartTp': acct.get('borrowStartTp') or 0,
        'borrowEndTp': acct.get('borrowEndTp') or 0,
        'isNoCount': bool(acct.get('isNoCount')),
        'isHiddenCount': bool(acct.get('isHiddenCount')),
        'borrowedTotal': _decimal_str(out_total, cur) if dep == 0 else None,
        'repaidTotal': _decimal_str(in_total, cur) if dep == 0 else None,
        'lentTotal': _decimal_str(in_total, cur) if dep == 1 else None,
        'collectedTotal': _decimal_str(out_total, cur) if dep == 1 else None,
        'computedTransferBalance': _decimal_str(transfer_net, cur),
        'outstandingAmount': _decimal_str(abs(raw_dec), cur),
        'settled': settled,
        'statusLabel': 'settled' if settled else 'open',
        'transferCount': len(history) - other_count,
        'otherRecordCount': other_count,
    }
    return summary, history


# --------------------------------------------------------------------- read-only views

def format_debts_list(data: dict, *, kind='all', status='all', include_archived=False) -> dict:
    accounts = [a for a in data.get('accounts', []) if a.get('accountType') == 2 and a.get('status') == 1]
    if not include_archived:
        accounts = [a for a in accounts if not a.get('archived')]
    if kind in DEBT_KINDS:
        dep = DEBT_KINDS[kind]
        accounts = [a for a in accounts if a.get('depositType') == dep]
    elif kind != 'all':
        raise IcostError('INVALID_ARGUMENTS', f'Unknown debt kind {kind!r}; expected all, borrow or lend')
    if status not in ('all', 'open', 'settled'):
        raise IcostError('INVALID_ARGUMENTS', f'Unknown debt status filter {status!r}; expected all, open or settled')
    records = data.get('records', [])
    accounts_by_id = {a['id']: a for a in data.get('allAccounts', [])}
    items = []
    for acct in accounts:
        summary, _ = _summarize_debt(acct, records, accounts_by_id)
        if status == 'open' and summary['settled']:
            continue
        if status == 'settled' and not summary['settled']:
            continue
        items.append(summary)
    return {'items': items, 'total': len(items)}


def format_debt_show(data: dict, selector: str, *, kind=None) -> dict:
    acct = resolve_debt_account(data.get('allAccounts') or data.get('accounts', []), selector, kind=kind)
    accounts_by_id = {a['id']: a for a in data.get('allAccounts', [])}
    summary, history = _summarize_debt(acct, data.get('records', []), accounts_by_id)
    return {'debt': summary, 'records': history}


# --------------------------------------------------------------------- context

def load_context(kind, options, reader, realm_path):
    from icost_realm import capture, _raw_capture
    req = {'action': 'writeContext'}
    if kind != 'debt-create':
        expected_kind = 'borrow' if kind in ('debt-borrow', 'debt-repay') else 'lend'
        if reader is _raw_capture and isinstance(getattr(options, 'debt_account', None), str) and options.debt_account and len(options.debt_account) <= 512:
            return capture({'action': 'writeContext', 'accountSelector': options.debt_account,
                            'accountKind': expected_kind}, reader, realm_path)
        initial = capture({'action': 'writeContext'}, reader, realm_path)
        debt_acct = resolve_debt_account(initial.get('data', {}).get('accounts', []),
                                         options.debt_account, kind=expected_kind)
        req['accountId'] = debt_acct['id']
    return capture(req, reader, realm_path)


# --------------------------------------------------------------------- create

def plan_create(options, ctx):
    accounts = ctx.get('accounts', [])
    groups = ctx.get('assetGroups', [])
    sort_rows = ctx.get('sortRows') or []
    name = _validate_account_name(options.name)
    if any(a.get('title') == name for a in accounts):
        raise IcostError('ACCOUNT_NAME_DUPLICATE',
                         'Another account (including hidden/archived accounts) already uses that name')
    kind_raw = (getattr(options, 'kind', None) or '').strip().casefold()
    if kind_raw not in DEBT_KINDS:
        raise IcostError('INVALID_ARGUMENTS', '--kind must be borrow or lend')
    deposit = DEBT_KINDS[kind_raw]
    classify_name = DEBT_CLASSIFY_NAMES[deposit]
    currency = currency_code(getattr(options, 'currency', None) or 'CNY')
    cat = catalog()
    color = cat.validate_color(getattr(options, 'color', None)) if getattr(options, 'color', None) is not None else None
    remark = getattr(options, 'remark', None) or ''
    if len(remark) > 500 or '\0' in remark:
        raise IcostError('INVALID_NOTE', 'Remark must be at most 500 characters without NUL')
    if getattr(options, 'no_group', False) and getattr(options, 'group', None) is not None:
        raise IcostError('INVALID_ARGUMENTS', '--group and --no-group are mutually exclusive')
    group_id = None
    if getattr(options, 'group', None) is not None:
        group_id = resolve_asset_group(groups, options.group)['id']
    if not sort_rows:
        raise IcostError('SORT_ROWS_MISSING', 'No ICAssetSortModel modelType=0 row exists')
    decoded_rows = []
    for row in sort_rows:
        pl, values, book = _sort_row(row)
        decoded_rows.append({'row': row, 'plist': pl, 'values': values, 'book': book})

    explicit_id = getattr(options, 'debt_id', None)
    if explicit_id is not None:
        if not isinstance(explicit_id, str) or not UUID_RE.fullmatch(explicit_id):
            raise IcostError('INVALID_ARGUMENTS', '--id must be an uppercase UUID')
        if any(a.get('id') == explicit_id for a in accounts):
            raise IcostError('DUPLICATE_PKEY', f'An account with pKey {explicit_id} already exists')
        pkey = explicit_id
    else:
        pkey = _deterministic_pkey('debt-account', {
            'name': name, 'kind': kind_raw, 'currency': currency, 'groupId': group_id, 'color': color,
        })

    now = now_ms()
    create_fields = {
        **ASSET_DEFAULTS,
        'modifyTp': now, 'syncStatus': 0, 'timestamp': 0.0,
        'depositType': deposit, 'accountType': 2, 'price': '0',
        'classifyName': classify_name, 'accountName': name, 'remark': remark,
        'iconColorHex': color, 'currency': currency, 'groupId': group_id,
        'borrowStartTp': now, 'borrowEndTp': 0.0,
    }
    ops = [tx_create('ICAssetModel', pkey, create_fields)]
    sort_expected = []
    for decoded in decoded_rows:
        row = decoded['row']
        pl = decoded['plist']
        new_values = list(decoded['values'])
        if pkey not in new_values:
            pl = _plist_append(pl, pkey)
            new_values = new_values + [pkey]
        new_book = {k: (v if pkey in v else v + [pkey]) for k, v in decoded['book'].items()}
        if new_values == decoded['values'] and new_book == decoded['book']:
            continue
        locks = {'accountIDs': row.get('accountIDs'), 'bookAccountIDsJson': row.get('bookAccountIDsJson'),
                 'modifyTp': row.get('modifyTp'), 'timestamp': row.get('timestamp'),
                 'syncStatus': row.get('syncStatus')}
        ops.append(tx_update('ICAssetSortModel', row['id'], locks, {
            'accountIDs': _plist_dumps(pl), 'bookAccountIDsJson': _book_json_dumps(new_book),
            'modifyTp': now, 'timestamp': now, 'syncStatus': 0}))
        sort_expected.append({'id': row['id'], 'accountIDs': new_values, 'book': new_book,
                              'modifyTp': now, 'timestamp': now, 'syncStatus': 0})
    if not sort_expected:
        raise IcostError('SORT_ROWS_UNCHANGED', 'New debt account pKey is already present in every sort row')

    new_account = {
        'id': pkey, 'title': name, 'currency': currency, 'rawPrice': '0', 'status': 1,
        'archived': False, 'hidden': False, 'noUsedToRecord': False, 'accountType': 2,
        'depositType': deposit, 'preferBookKey': None, 'classifyName': classify_name,
        'iconColorHex': color, 'groupId': group_id, 'modifyTp': now, 'syncStatus': 0, 'timestamp': 0.0,
        'kind': kind_raw, 'remark': remark, 'borrowStartTp': now, 'borrowEndTp': 0.0,
    }
    payload = {'kind': 'debt-create', 'targetId': pkey,
               'account': {'id': pkey, 'title': name, 'kind': kind_raw, 'currency': currency,
                           'classifyName': classify_name, 'groupId': group_id}}
    warnings = ['Created borrow/lend account (accountType=2) and appended it to all modelType=0 sort rows; restart iCost (--restart-app) to refresh UI and sync']
    return {
        'kind': 'debt-create', 'targetId': pkey, 'target': {'type': 'debt', 'id': pkey},
        'planHash': _plan_hash(payload),
        'before': {'accountCount': len(accounts)},
        'after': {'account': new_account},
        'changes': [{'field': 'created', 'from': None, 'to': new_account}],
        'warnings': warnings,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'accountId': pkey},
        'check': {'action': 'create-debt', 'account': new_account, 'sortRows': sort_expected},
    }


# --------------------------------------------------------------------- borrow / lend / repay / collect

def _plan_debt_tx(kind: str, options, ctx):
    expected_dep = 0 if kind in ('debt-borrow', 'debt-repay') else 1
    expected_kind = DEBT_KIND_LABELS[expected_dep]
    debt_acct = ctx.get('account') or resolve_debt_account(ctx.get('accounts', []), options.debt_account, kind=expected_kind)
    if debt_acct.get('accountType') != 2 or debt_acct.get('depositType') != expected_dep:
        raise IcostError('DEBT_KIND_MISMATCH',
                         f'{kind} requires a {expected_kind} account (accountType=2, depositType={expected_dep})')
    if debt_acct.get('status') != 1 or debt_acct.get('archived'):
        raise IcostError('ACCOUNT_NOT_ACTIVE', f'Debt account {debt_acct["title"]!r} is archived or inactive')

    currency = debt_acct.get('currency') or 'CNY'
    cash_candidates = [a for a in ctx.get('accounts', [])
                       if a.get('status') == 1 and not a.get('archived') and not a.get('hidden')
                       and not a.get('noUsedToRecord') and a.get('accountType') != 2]
    cash_acct = resolve_account(cash_candidates, options.account)
    if cash_acct.get('currency') != currency:
        raise IcostError('ACCOUNT_CURRENCY_MISMATCH',
                         f'Counterparty account currency {cash_acct.get("currency")} must match debt account currency {currency}')

    amt_str, amt_dec = fixed_amount(options.amount, currency, allow_zero=False)
    debt_price_dec = _decimal_or_none(debt_acct.get('rawPrice'))
    cash_price_dec = _decimal_or_none(cash_acct.get('rawPrice'))
    if debt_price_dec is None or cash_price_dec is None:
        raise IcostError('ACCOUNT_BALANCE_UNREADABLE', 'Account rawPrice is unreadable')

    book_id = None
    if getattr(options, 'book', None) is not None:
        book = resolve_book_ref(active_books(ctx.get('books', [])), options.book)
        if book.get('id') == TEST_ID:
            raise IcostError('WRITE_SCOPE_DENIED', 'Protected PoC test book cannot carry account-linked transfers')
        scope = cash_acct.get('preferBookKey')
        if scope not in (None, ''):
            tokens = scope.split(',') if isinstance(scope, str) else []
            allowed = any(tok in ('default', '') for tok in tokens) if is_default_book(book) else (book['id'] in tokens)
            if not isinstance(scope, str) or not allowed:
                raise IcostError('ACCOUNT_BOOK_MISMATCH', f'Account {cash_acct["title"]!r} is restricted from book {book["title"]!r}')
        book_id = None if is_default_book(book) else book['id']

    note = getattr(options, 'note', None) or ''
    if len(note) > 2000 or '\0' in note:
        raise IcostError('INVALID_NOTE', 'Note must be at most 2000 characters without NUL')

    ts_ms = _resolve_timestamp(options)
    now = now_ms()

    if kind in ('debt-borrow', 'debt-collect'):
        from_acct, to_acct = debt_acct, cash_acct
        debt_delta = -amt_dec
        cash_delta = amt_dec
    else:  # debt-repay, debt-collect... wait: debt-repay & debt-lend: cash -> debt
        from_acct, to_acct = cash_acct, debt_acct
        debt_delta = amt_dec
        cash_delta = -amt_dec

    new_debt_dec = debt_price_dec + debt_delta
    new_cash_dec = cash_price_dec + cash_delta
    new_debt_price = _decimal_str(new_debt_dec, currency)
    new_cash_price = _decimal_str(new_cash_dec, currency)

    rec_pkey = _deterministic_pkey('debt-transfer', {
        'kind': kind, 'debtId': debt_acct['id'], 'cashId': cash_acct['id'],
        'amount': amt_str, 'timestamp': ts_ms, 'note': note,
        'debtBefore': debt_acct.get('rawPrice'), 'cashBefore': cash_acct.get('rawPrice'),
    })
    rec_fields = {
        **DEBT_RECORD_DEFAULTS,
        'modifyTp': now, 'syncStatus': 0, 'status': 1, 'timestamp': ts_ms,
        'typeIconName': '转账', 'typeIconTitle': '转账', 'type': 3,
        'price': amt_str, 'remark': note, 'mutipleBookPkey': book_id,
        'fromAccountID': from_acct['id'], 'toAccountID': to_acct['id'],
        'currency': currency, 'rates': _same_currency_rates(currency),
    }

    debt_sets = {'price': new_debt_price, 'modifyTp': now, 'syncStatus': 0}
    if kind in ('debt-borrow', 'debt-lend'):
        if not (debt_acct.get('borrowStartTp') or 0):
            debt_sets['borrowStartTp'] = ts_ms
        if (debt_acct.get('borrowEndTp') or 0) != 0:
            debt_sets['borrowEndTp'] = 0.0
    else:  # repay / collect
        if new_debt_dec == Decimal(0):
            debt_sets['borrowEndTp'] = ts_ms

    debt_locks = account_locks(debt_acct)
    debt_locks['borrowStartTp'] = float(debt_acct.get('borrowStartTp') or 0.0)
    debt_locks['borrowEndTp'] = float(debt_acct.get('borrowEndTp') or 0.0)

    cash_locks = account_locks(cash_acct)
    cash_sets = {'price': new_cash_price, 'modifyTp': now, 'syncStatus': 0}

    ops = [
        tx_create('ICRecordModel', rec_pkey, rec_fields),
        tx_update('ICAssetModel', debt_acct['id'], debt_locks, debt_sets),
        tx_update('ICAssetModel', cash_acct['id'], cash_locks, cash_sets),
    ]

    before = {
        'debtAccount': {**project_account(debt_acct), 'borrowStartTp': debt_acct.get('borrowStartTp'),
                        'borrowEndTp': debt_acct.get('borrowEndTp')},
        'counterpartyAccount': project_account(cash_acct),
    }
    after_debt = {**before['debtAccount'], 'rawPrice': new_debt_price, 'modifyTp': now, 'syncStatus': 0}
    if 'borrowStartTp' in debt_sets:
        after_debt['borrowStartTp'] = debt_sets['borrowStartTp']
    if 'borrowEndTp' in debt_sets:
        after_debt['borrowEndTp'] = debt_sets['borrowEndTp']
    after_cash = {**before['counterpartyAccount'], 'rawPrice': new_cash_price, 'modifyTp': now, 'syncStatus': 0}
    after_rec = {'id': rec_pkey, 'type': 3, 'transferType': 0, 'status': 1, 'syncStatus': 0,
                 'amount': amt_str, 'currency': currency, 'fromAccountId': from_acct['id'],
                 'toAccountId': to_acct['id'], 'timestamp': ts_ms, 'modifyTp': now, 'remark': note}

    payload = {'kind': kind, 'targetId': debt_acct['id'], 'cashId': cash_acct['id'],
               'amount': amt_str, 'timestamp': ts_ms, 'note': note,
               'debtBefore': debt_acct.get('rawPrice'), 'cashBefore': cash_acct.get('rawPrice')}
    changes = [
        {'field': 'transferRecord', 'from': None, 'to': rec_pkey},
        {'field': 'debtRawPrice', 'from': debt_acct.get('rawPrice'), 'to': new_debt_price},
        {'field': 'counterpartyRawPrice', 'from': cash_acct.get('rawPrice'), 'to': new_cash_price},
    ]
    warnings = ['Created type=3 transfer and updated both account rawPrices in one transaction; restart iCost (--restart-app) to refresh UI and sync']
    return {
        'kind': kind, 'targetId': debt_acct['id'], 'target': {'type': 'debt', 'id': debt_acct['id']},
        'planHash': _plan_hash(payload),
        'before': before,
        'after': {'debtAccount': after_debt, 'counterpartyAccount': after_cash, 'record': after_rec},
        'changes': changes, 'warnings': warnings,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'accountId': debt_acct['id'], 'recordIds': [rec_pkey]},
        'check': {'action': 'debt-tx', 'debt': after_debt, 'cash': after_cash, 'record': after_rec},
    }


# --------------------------------------------------------------------- verify

def _cmp(expected, actual, fields, prefix=''):
    diffs = []
    for field in fields:
        exp, got = expected.get(field), (actual or {}).get(field)
        if field in ('modifyTp', 'timestamp', 'borrowStartTp', 'borrowEndTp') and isinstance(exp, (int, float)) and isinstance(got, (int, float)):
            equal = float(exp) == float(got)
        else:
            equal = exp == got
        if not equal:
            diffs.append({'field': prefix + field, 'expected': exp, 'actual': got})
    return diffs


def verify(plan, data):
    check = plan['check']
    action = check['action']
    if action == 'create-debt':
        expected = check['account']
        actual = next((a for a in data.get('accounts', []) if a.get('id') == expected['id']), None)
        diffs = []
        if actual is None:
            diffs.append({'field': 'account', 'expected': expected['id'], 'actual': None})
        else:
            diffs += _cmp(expected, actual, ('id', 'title', 'currency', 'rawPrice', 'status',
                                             'accountType', 'depositType', 'classifyName', 'iconColorHex',
                                             'groupId', 'modifyTp', 'syncStatus', 'borrowStartTp', 'borrowEndTp'))
        from icost_accounts import _verify_sort_rows
        diffs += _verify_sort_rows(check['sortRows'], data)
        return not diffs, {'account': actual}, diffs
    if action == 'debt-tx':
        diffs = []
        exp_debt = check['debt']
        exp_cash = check['cash']
        exp_rec = check['record']
        got_debt = next((a for a in data.get('accounts', []) if a.get('id') == exp_debt['id']), None)
        got_cash = next((a for a in data.get('accounts', []) if a.get('id') == exp_cash['id']), None)
        got_rec = (data.get('recordMap') or {}).get(exp_rec['id'])
        if got_debt is None:
            diffs.append({'field': 'debtAccount', 'expected': exp_debt['id'], 'actual': None})
        else:
            diffs += _cmp(exp_debt, got_debt, ('rawPrice', 'modifyTp', 'syncStatus', 'borrowStartTp', 'borrowEndTp'),
                          prefix='debt.')
        if got_cash is None:
            diffs.append({'field': 'counterpartyAccount', 'expected': exp_cash['id'], 'actual': None})
        else:
            diffs += _cmp(exp_cash, got_cash, ('rawPrice', 'modifyTp', 'syncStatus'), prefix='cash.')
        if got_rec is None:
            diffs.append({'field': 'record', 'expected': exp_rec['id'], 'actual': None})
        else:
            diffs += _cmp(exp_rec, got_rec, ('amount', 'currency', 'type', 'status', 'syncStatus',
                                             'fromAccountId', 'toAccountId', 'timestamp', 'modifyTp', 'remark'),
                          prefix='record.')
        return not diffs, {'debtAccount': got_debt, 'counterpartyAccount': got_cash, 'record': got_rec}, diffs
    raise IcostError('INTERNAL_ERROR', f'Unknown debt verification action: {action}')


PLANNERS = {
    'debt-create': plan_create,
    'debt-borrow': lambda o, c: _plan_debt_tx('debt-borrow', o, c),
    'debt-lend': lambda o, c: _plan_debt_tx('debt-lend', o, c),
    'debt-repay': lambda o, c: _plan_debt_tx('debt-repay', o, c),
    'debt-collect': lambda o, c: _plan_debt_tx('debt-collect', o, c),
}
KINDS = set(PLANNERS)


def plan(kind, options, ctx):
    fn = PLANNERS.get(kind)
    if fn is None:
        raise IcostError('INVALID_ARGUMENTS', f'Unsupported debt plan kind: {kind}')
    return fn(options, ctx)
