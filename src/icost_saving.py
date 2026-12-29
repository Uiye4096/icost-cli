"""Saving plans (ICSavingRecordModel): Fixed / Flexing / 52-weeks / 365-days (v0.7).

Observed iCost 4.7.0 protocol (static binary analysis + schema dump 2026-12-26):
  * Single Realm table ``ICSavingRecordModel`` (24 fields):
      planType: 0=fixed, 1=flex, 2=52w, 3=365d
      cycleType: 0=day, 1=week, 2=month, 3=year (52w=1, 365d=0)
      continuousTime: positive integer string for fixed/52w/365d; "" for flex
      endTp: start+cycles for fixed, user end-date for flex, start+364d for 52w,
             start+1y for 365d
      clickjs: JSON object keyed by timestamp-ms string ->
               {"price": "<amount or -amount>", "currency": "<CUR>", "remark": "<note>"}
      savedPrice: algebraic decimal sum of all clickjs[*]["price"] entries
      relatedJson: JSON object {"<timestamp-ms string>": "<ICRecordModel.pKey>"}
                   linking deposits/withdrawals to type=3 transfer records
      status: 0=active, 2=soft-deleted (sync purge when iCloud sync ON)
      isArchived: bool
  * Linked transfers create ICRecordModel(type=3, transferType=0, status=1, syncStatus=0)
    with positive price and fromAccountID/toAccountID.
"""
from __future__ import annotations

import calendar
import datetime as dt
from decimal import Decimal
import json
import re
import uuid

from icost_categories import _icon_and_color
from icost_currencies import CURRENCY_DIGITS, currency_code
from icost_reader import IcostError
from icost_realm import (_decimal_or_none, _plan_hash, _record_lock_fields,
                         fixed_amount, tx_create, tx_update)
from icost_requests import (TEST_ID, TIMEZONE, active_books, canonical,
                            is_default_book, resolve, resolve_book_ref)
import icost_realm as _realm_module


def now_ms():
    return _realm_module.now_ms()


UUID_RE = re.compile(r'^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$')
PLAN_TYPE_NAMES = {
    'fixed': 0, '0': 0,
    'flex': 1, 'flexing': 1, 'free': 1, '1': 1,
    '52w': 2, '52-weeks': 2, 'five-two': 2, '52': 2, '2': 2,
    '365d': 3, '365-days': 3, '365': 3, '3': 3,
}
PLAN_TYPE_LABELS = {0: 'fixed', 1: 'flex', 2: '52w', 3: '365d'}
CYCLE_TYPE_NAMES = {'day': 0, '0': 0, 'week': 1, '1': 1, 'month': 2, '2': 2, 'year': 3, '3': 3}
CYCLE_TYPE_LABELS = {0: 'day', 1: 'week', 2: 'month', 3: 'year'}
MIN_DEPOSIT_INTERVAL_MS = 60000

SAVING_RECORD_DEFAULTS = {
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

def _deterministic_pkey(prefix: str, seed: dict) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f'icost-cli:{prefix}:' + canonical(seed))).upper()


def _parse_plan_type(value) -> int:
    if isinstance(value, bool) or value is None:
        raise IcostError('INVALID_ARGUMENTS', 'planType must be fixed, flex, 52w or 365d')
    key = str(value).strip().casefold()
    if key not in PLAN_TYPE_NAMES:
        raise IcostError('INVALID_ARGUMENTS', f'Unknown saving plan type {value!r}; expected fixed, flex, 52w or 365d')
    return PLAN_TYPE_NAMES[key]


def _parse_cycle_type(value) -> int:
    if isinstance(value, bool) or value is None:
        raise IcostError('INVALID_ARGUMENTS', 'cycleType must be day, week, month or year')
    key = str(value).strip().casefold()
    if key not in CYCLE_TYPE_NAMES:
        raise IcostError('INVALID_ARGUMENTS', f'Unknown cycle type {value!r}; expected day, week, month or year')
    return CYCLE_TYPE_NAMES[key]


def _validate_plan_name(name: str) -> str:
    if not isinstance(name, str):
        raise IcostError('INVALID_ARGUMENTS', 'Plan name must be text')
    trimmed = name.strip()
    if not trimmed or len(trimmed) > 100:
        raise IcostError('INVALID_ARGUMENTS', 'Plan name must be 1..100 characters after trimming')
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in trimmed):
        raise IcostError('INVALID_ARGUMENTS', 'Plan name must not contain control characters')
    return trimmed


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


def _date_to_ms(d: dt.date, hour=0, minute=0) -> float:
    local = dt.datetime(d.year, d.month, d.day, hour, minute, 0, 0, tzinfo=TIMEZONE)
    return round(local.timestamp() * 1000, 3)


def _add_months(d: dt.date, months: int) -> dt.date:
    month_idx = (d.month - 1) + months
    year = d.year + month_idx // 12
    month = (month_idx % 12) + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return dt.date(year, month, day)


def _add_cycles(start: dt.date, cycle_type: int, count: int) -> dt.date:
    if cycle_type == 0:
        return start + dt.timedelta(days=count)
    if cycle_type == 1:
        return start + dt.timedelta(weeks=count)
    if cycle_type == 2:
        return _add_months(start, count)
    if cycle_type == 3:
        return _add_months(start, count * 12)
    raise IcostError('INVALID_ARGUMENTS', f'Unsupported cycleType {cycle_type}')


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


def _parse_json_dict(raw, field_name: str) -> dict:
    if raw is None or raw == '':
        return {}
    if not isinstance(raw, str):
        raise IcostError('INVALID_SAVING_DATA', f'Saving {field_name} must be a JSON string')
    try:
        parsed = json.loads(raw)
    except ValueError as error:
        raise IcostError('INVALID_SAVING_DATA', f'Saving {field_name} is malformed JSON: {error}') from error
    if not isinstance(parsed, dict):
        raise IcostError('INVALID_SAVING_DATA', f'Saving {field_name} must be a JSON object')
    return dict(parsed)


def _ts_key(ts_ms: float) -> str:
    if float(ts_ms).is_integer():
        return f'{int(ts_ms)}.0'
    return repr(float(ts_ms))


def _ts_num(key: str) -> float:
    try:
        return float(key)
    except ValueError:
        return 0.0


def _clickjs_entries(clickjs_dict: dict) -> list[dict]:
    entries = []
    for k, v in clickjs_dict.items():
        if isinstance(v, dict):
            price = str(v.get('price') if v.get('price') is not None else '0')
            remark = v.get('remark')
            cur = v.get('currency')
        else:
            price = str(v)
            remark = None
            cur = None
        entries.append({'tsKey': k, 'timestamp': _ts_num(k), 'price': price, 'currency': cur, 'remark': remark})
    entries.sort(key=lambda item: (item['timestamp'], item['tsKey']))
    return entries


def _sum_clickjs(clickjs_dict: dict, currency: str) -> tuple[Decimal, str]:
    total = Decimal(0)
    for entry in _clickjs_entries(clickjs_dict):
        dec = _decimal_or_none(entry['price'])
        if dec is None:
            raise IcostError('INVALID_SAVING_DATA', f'Invalid price in clickjs entry {entry["tsKey"]!r}')
        total += dec
    return total, _decimal_str(total, currency)


def _same_currency_rates(currency: str) -> str:
    if currency == 'CNY':
        return '{"CNY":{"CNY":1}}'
    return json.dumps({currency: {currency: 1}}, separators=(',', ':'))


def resolve_saving(plans, selector, *, include_deleted=False):
    if not isinstance(selector, str) or not selector or len(selector) > 512:
        raise IcostError('INVALID_ARGUMENTS', 'Saving plan must be a non-empty name or stable ID')
    pool = plans if include_deleted else [p for p in plans if p.get('status') != 2]
    by_id = [p for p in pool if p.get('id') == selector]
    matches = by_id if by_id else [p for p in pool if p.get('planName') == selector]
    if not matches:
        raise IcostError('SAVING_NOT_FOUND', f'No saving plan matches {selector!r}; run `icost saving list`')
    if len(matches) > 1:
        raise IcostError('SAVING_AMBIGUOUS', f'Multiple saving plans match {selector!r}; pass the stable ID')
    return matches[0]


def project_saving(row: dict) -> dict:
    if row is None:
        return None
    click = {}
    related = {}
    try:
        click = _parse_json_dict(row.get('clickjs'), 'clickjs')
    except IcostError:
        click = {}
    try:
        related = _parse_json_dict(row.get('relatedJson'), 'relatedJson')
    except IcostError:
        related = {}
    cur = row.get('currency') or 'CNY'
    saved_dec = _decimal_or_none(row.get('savedPrice')) or Decimal(0)
    start_dec = _decimal_or_none(row.get('startPrice')) or Decimal(0)
    target_dec = _decimal_or_none(row.get('targetPrice'))
    total_saved = saved_dec + start_dec
    progress = None
    if target_dec is not None and target_dec > 0:
        progress = round(float(total_saved / target_dec * Decimal(100)), 2)
    entries = _clickjs_entries(click)
    return {
        'id': row.get('id'),
        'planName': row.get('planName'),
        'planType': row.get('planType'),
        'planTypeName': PLAN_TYPE_LABELS.get(row.get('planType'), 'unknown'),
        'cycleType': row.get('cycleType'),
        'cycleTypeName': CYCLE_TYPE_LABELS.get(row.get('cycleType'), 'unknown'),
        'currency': cur,
        'depositPrice': row.get('depositPrice'),
        'deltaPrice': row.get('deltaPrice'),
        'startPrice': row.get('startPrice'),
        'savedPrice': row.get('savedPrice'),
        'targetPrice': row.get('targetPrice'),
        'totalSaved': _decimal_str(total_saved, cur),
        'progressPercent': progress,
        'continuousTime': row.get('continuousTime'),
        'startTp': row.get('startTp'),
        'endTp': row.get('endTp'),
        'iconName': row.get('iconName'),
        'iconStyle': row.get('iconStyle'),
        'iconColorHex': row.get('iconColorHex'),
        'enableTransfer': bool(row.get('enableTransfer')),
        'archived': bool(row.get('isArchived') if 'isArchived' in row else row.get('archived')),
        'status': row.get('status'),
        'syncStatus': row.get('syncStatus'),
        'modifyTp': row.get('modifyTp'),
        'timestamp': row.get('timestamp'),
        'entryCount': len(entries),
        'linkedTransferCount': len(related),
    }


def _saving_locks(row: dict) -> dict:
    return {
        'planName': row.get('planName'),
        'iconName': row.get('iconName'),
        'iconColorHex': row.get('iconColorHex'),
        'iconStyle': row.get('iconStyle'),
        'planType': row.get('planType'),
        'startTp': row.get('startTp'),
        'endTp': row.get('endTp'),
        'cycleType': row.get('cycleType'),
        'depositPrice': row.get('depositPrice'),
        'currency': row.get('currency'),
        'continuousTime': row.get('continuousTime'),
        'targetPrice': row.get('targetPrice'),
        'savedPrice': row.get('savedPrice'),
        'enableTransfer': bool(row.get('enableTransfer')),
        'startPrice': row.get('startPrice'),
        'deltaPrice': row.get('deltaPrice'),
        'relatedJson': row.get('relatedJson'),
        'clickjs': row.get('clickjs'),
        'isArchived': bool(row.get('archived')),
        'status': row.get('status'),
        'syncStatus': row.get('syncStatus'),
        'modifyTp': row.get('modifyTp'),
    }


# --------------------------------------------------------------------- read-only views

def format_savings_list(data: dict, *, plan_type=None, include_archived=False, archived_only=False) -> dict:
    items = [p for p in data.get('items', []) if p.get('status') != 2]
    if plan_type is not None:
        pt = _parse_plan_type(plan_type)
        items = [p for p in items if p.get('planType') == pt]
    if archived_only:
        items = [p for p in items if p.get('archived')]
    elif not include_archived:
        items = [p for p in items if not p.get('archived')]
    projected = [project_saving(p) for p in items]
    return {'items': projected, 'total': len(projected)}


def format_saving_show(data: dict, selector: str) -> dict:
    row = resolve_saving(data.get('items', []), selector)
    projected = project_saving(row)
    click = _parse_json_dict(row.get('clickjs'), 'clickjs')
    related = _parse_json_dict(row.get('relatedJson'), 'relatedJson')
    records = data.get('relatedRecords') or {}
    accounts_by_id = {a['id']: a for a in data.get('accounts', [])}
    entries = []
    for entry in _clickjs_entries(click):
        rec_id = related.get(entry['tsKey'])
        rec = records.get(rec_id) if rec_id else None
        from_acct = accounts_by_id.get(rec.get('fromAccountId')) if rec else None
        to_acct = accounts_by_id.get(rec.get('toAccountId')) if rec else None
        entries.append({
            **entry,
            'recordId': rec_id,
            'record': None if rec is None else {
                'id': rec.get('id'), 'status': rec.get('status'), 'price': rec.get('amount'),
                'currency': rec.get('currency'), 'fromAccountId': rec.get('fromAccountId'),
                'fromAccount': from_acct.get('title') if from_acct else None,
                'toAccountId': rec.get('toAccountId'),
                'toAccount': to_acct.get('title') if to_acct else None,
                'syncStatus': rec.get('syncStatus'),
            },
        })
    next_amount = None
    if row.get('planType') in (2, 3):
        first = _decimal_or_none(row.get('depositPrice')) or Decimal(0)
        delta = _decimal_or_none(row.get('deltaPrice')) or Decimal(0)
        dep_count = sum(1 for e in entries if (_decimal_or_none(e['price']) or Decimal(0)) > 0)
        max_periods = 52 if row.get('planType') == 2 else 365
        if dep_count < max_periods:
            next_amount = _decimal_str(first + delta * dep_count, row.get('currency') or 'CNY')
    return {
        'plan': projected,
        'entries': entries,
        'relatedJson': related,
        'nextScheduledAmount': next_amount,
    }


# --------------------------------------------------------------------- context

def load_context(kind, options, reader, realm_path):
    from icost_realm import capture, _raw_capture
    req = {'action': 'writeContext'}
    if kind != 'saving-create':
        if reader is _raw_capture and isinstance(getattr(options, 'saving', None), str) and options.saving and len(options.saving) <= 512:
            return capture({'action': 'writeContext', 'savingSelector': options.saving}, reader, realm_path)
        initial = capture({'action': 'writeContext'}, reader, realm_path)
        plan_row = resolve_saving(initial.get('data', {}).get('savings', []), options.saving)
        req['savingId'] = plan_row['id']
    return capture(req, reader, realm_path)


# --------------------------------------------------------------------- create

def plan_create(options, ctx):
    plans = ctx.get('savings', [])
    name = _validate_plan_name(options.name)
    if any(p.get('status') != 2 and p.get('planName') == name for p in plans):
        raise IcostError('SAVING_TITLE_CONFLICT', f'An active saving plan named {name!r} already exists')
    plan_type = _parse_plan_type(options.plan_type)
    currency = currency_code(getattr(options, 'currency', None) or 'CNY')
    icon_raw = getattr(options, 'icon', None) or 'finance_1'
    style_raw = getattr(options, 'style', None)
    color_raw = getattr(options, 'color', None)
    icon_name, icon_style, color = _icon_and_color(icon_raw, style_raw, color_raw)

    start_raw = getattr(options, 'start_date', None)
    start_date = _parse_date(start_raw) if start_raw is not None else dt.datetime.now(TIMEZONE).date()
    start_tp = _date_to_ms(start_date)

    start_amt_raw = getattr(options, 'start_amount', None)
    if start_amt_raw is not None:
        start_price, _ = fixed_amount(start_amt_raw, currency, allow_zero=True)
    else:
        start_price = '0'

    enable_transfer = bool(getattr(options, 'enable_transfer', False))
    deposit_price = ''
    delta_price = ''
    continuous_time = ''
    target_price = ''

    if plan_type == 0:  # fixed
        if getattr(options, 'amount', None) is None:
            raise IcostError('INVALID_ARGUMENTS', 'Fixed saving plan requires --amount')
        deposit_price, dep_dec = fixed_amount(options.amount, currency, allow_zero=False)
        if getattr(options, 'cycle', None) is None:
            raise IcostError('INVALID_ARGUMENTS', 'Fixed saving plan requires --cycle (day|week|month|year)')
        cycle_type = _parse_cycle_type(options.cycle)
        duration = getattr(options, 'duration', None)
        if duration is None or isinstance(duration, bool) or not isinstance(duration, int) or not (1 <= duration <= 3650):
            raise IcostError('INVALID_ARGUMENTS', 'Fixed saving plan requires integer --duration in 1..3650')
        continuous_time = str(duration)
        end_date = _add_cycles(start_date, cycle_type, duration)
        end_tp = _date_to_ms(end_date)
        if getattr(options, 'target', None) is not None:
            target_price, _ = fixed_amount(options.target, currency, allow_zero=False)
        else:
            target_price = _decimal_str(dep_dec * Decimal(duration), currency)
    elif plan_type == 1:  # flex
        if getattr(options, 'target', None) is None:
            raise IcostError('INVALID_ARGUMENTS', 'Flexing saving plan requires --target')
        target_price, _ = fixed_amount(options.target, currency, allow_zero=False)
        if getattr(options, 'end_date', None) is None:
            raise IcostError('INVALID_ARGUMENTS', 'Flexing saving plan requires --end-date YYYY-MM-DD')
        end_date = _parse_date(options.end_date)
        if end_date <= start_date:
            raise IcostError('INVALID_DATE_RANGE', 'Flexing saving plan --end-date must be after --start-date')
        end_tp = _date_to_ms(end_date)
        cycle_type = 0
    elif plan_type == 2:  # 52w
        if getattr(options, 'amount', None) is None:
            raise IcostError('INVALID_ARGUMENTS', '52-week saving plan requires first --amount')
        deposit_price, dep_dec = fixed_amount(options.amount, currency, allow_zero=False)
        delta_raw = getattr(options, 'delta', None)
        if delta_raw is not None:
            delta_price, delta_dec = fixed_amount(delta_raw, currency, allow_zero=True)
        else:
            delta_price, delta_dec = '0', Decimal(0)
        cycle_type = 1
        continuous_time = '52'
        end_date = start_date + dt.timedelta(days=364)
        end_tp = _date_to_ms(end_date)
        total_dec = Decimal(52) * dep_dec + Decimal(52 * 51 // 2) * delta_dec
        target_price = _decimal_str(total_dec, currency)
    else:  # 365d
        if getattr(options, 'amount', None) is None:
            raise IcostError('INVALID_ARGUMENTS', '365-day saving plan requires first --amount')
        deposit_price, dep_dec = fixed_amount(options.amount, currency, allow_zero=False)
        delta_raw = getattr(options, 'delta', None)
        if delta_raw is not None:
            delta_price, delta_dec = fixed_amount(delta_raw, currency, allow_zero=True)
        else:
            delta_price, delta_dec = '0', Decimal(0)
        cycle_type = 0
        continuous_time = '365'
        end_date = _add_months(start_date, 12)
        end_tp = _date_to_ms(end_date)
        total_dec = Decimal(365) * dep_dec + Decimal(365 * 364 // 2) * delta_dec
        target_price = _decimal_str(total_dec, currency)

    explicit_id = getattr(options, 'saving_id', None)
    if explicit_id is not None:
        if not isinstance(explicit_id, str) or not UUID_RE.fullmatch(explicit_id):
            raise IcostError('INVALID_ARGUMENTS', '--id must be an uppercase UUID')
        if any(p.get('id') == explicit_id for p in plans):
            raise IcostError('DUPLICATE_PKEY', f'A saving plan with pKey {explicit_id} already exists')
        pkey = explicit_id
    else:
        pkey = _deterministic_pkey('saving', {
            'planName': name, 'planType': plan_type, 'cycleType': cycle_type, 'currency': currency,
            'startTp': start_tp, 'endTp': end_tp, 'depositPrice': deposit_price,
            'deltaPrice': delta_price, 'targetPrice': target_price, 'startPrice': start_price,
        })

    now = now_ms()
    fields = {
        'modifyTp': now, 'syncStatus': 0, 'status': 0, 'timestamp': now,
        'planName': name, 'iconName': icon_name, 'iconColorHex': color, 'iconStyle': icon_style,
        'planType': plan_type, 'startTp': start_tp, 'endTp': end_tp, 'cycleType': cycle_type,
        'depositPrice': deposit_price, 'currency': currency, 'continuousTime': continuous_time,
        'targetPrice': target_price, 'savedPrice': '0', 'enableTransfer': enable_transfer,
        'startPrice': start_price, 'deltaPrice': delta_price, 'relatedJson': '{}',
        'clickjs': '{}', 'isArchived': False,
    }
    after = project_saving({'id': pkey, **fields})
    payload = {'kind': 'saving-create', 'targetId': pkey, 'after': {k: fields[k] for k in (
        'planName', 'planType', 'cycleType', 'currency', 'startTp', 'endTp', 'depositPrice',
        'deltaPrice', 'targetPrice', 'startPrice', 'continuousTime', 'enableTransfer',
        'iconName', 'iconStyle', 'iconColorHex')}}
    warnings = ['Saving plan creation uses direct Realm write; restart iCost (--restart-app) to refresh Saving UI and sync']
    return {
        'kind': 'saving-create', 'targetId': pkey, 'target': {'type': 'saving', 'id': pkey},
        'planHash': _plan_hash(payload),
        'before': None, 'after': after,
        'changes': [{'field': 'created', 'from': None, 'to': after}],
        'warnings': warnings,
        'writer': {'op': 'tx', 'ops': [tx_create('ICSavingRecordModel', pkey, fields)]},
        'readbackRequest': {'savingId': pkey},
        'check': {'action': 'create-saving', 'saving': after},
    }


# --------------------------------------------------------------------- deposit / withdraw

def _resolve_transfer_context(options, ctx, currency: str):
    from_sel = getattr(options, 'from_account', None)
    to_sel = getattr(options, 'to_account', None)
    no_transfer = bool(getattr(options, 'no_transfer', False))
    if no_transfer and (from_sel is not None or to_sel is not None):
        raise IcostError('INVALID_ARGUMENTS', '--no-transfer cannot be combined with --from-account / --to-account')
    if (from_sel is None) != (to_sel is None):
        raise IcostError('INVALID_ARGUMENTS', '--from-account and --to-account must be provided together')
    if from_sel is None:
        return None
    from icost_accounts import resolve_account
    accounts = [a for a in ctx.get('accounts', []) if a.get('status') == 1 and not a.get('archived')
                and not a.get('hidden') and not a.get('noUsedToRecord')]
    from_acct = resolve_account(accounts, from_sel)
    to_acct = resolve_account(accounts, to_sel)
    if from_acct['id'] == to_acct['id']:
        raise IcostError('INVALID_ACCOUNTS', '--from-account and --to-account must be different')
    if from_acct.get('currency') != currency or to_acct.get('currency') != currency:
        raise IcostError('ACCOUNT_CURRENCY_MISMATCH',
                         f'Transfer accounts must match saving plan currency {currency}')
    books = active_books(ctx.get('books', []))
    book_sel = getattr(options, 'book', None)
    if book_sel is not None:
        book = resolve_book_ref(books, book_sel)
    else:
        non_poc = [b for b in books if b.get('id') != TEST_ID and not is_default_book(b)]
        if len(non_poc) == 1:
            book = non_poc[0]
        else:
            raise IcostError('INVALID_ARGUMENTS', 'Specify --book for linked transfer record')
    if book.get('id') == TEST_ID:
        raise IcostError('WRITE_SCOPE_DENIED', 'Protected PoC test book cannot carry account-linked transfers')
    book_key = 'default' if is_default_book(book) else book['id']
    for acct in (from_acct, to_acct):
        scope = acct.get('preferBookKey')
        if scope not in (None, ''):
            tokens = scope.split(',') if isinstance(scope, str) else []
            allowed = any(tok in ('default', '') for tok in tokens) if is_default_book(book) else (book_key in tokens)
            if not isinstance(scope, str) or not allowed:
                raise IcostError('ACCOUNT_BOOK_MISMATCH', f'Account {acct["title"]!r} is restricted from book {book["title"]!r}')
    return {'from': from_acct, 'to': to_acct, 'book': book}


def _plan_saving_move(kind: str, options, ctx):
    is_withdraw = (kind == 'saving-withdraw')
    plan_row = ctx.get('saving')
    if plan_row is None:
        raise IcostError('SAVING_NOT_FOUND', 'Saving plan no longer exists in fresh snapshot')
    if plan_row.get('status') == 2:
        raise IcostError('SAVING_DELETED', 'Deleted saving plan cannot be modified')
    if plan_row.get('archived'):
        raise IcostError('SAVING_ARCHIVED', 'Archived saving plan cannot be modified; unarchive it first')
    currency = plan_row.get('currency') or 'CNY'
    click = _parse_json_dict(plan_row.get('clickjs'), 'clickjs')
    related = _parse_json_dict(plan_row.get('relatedJson'), 'relatedJson')

    raw_amt = getattr(options, 'amount', None)
    if raw_amt is None:
        if not is_withdraw and plan_row.get('planType') in (2, 3):
            first = _decimal_or_none(plan_row.get('depositPrice')) or Decimal(0)
            delta = _decimal_or_none(plan_row.get('deltaPrice')) or Decimal(0)
            dep_count = sum(1 for e in _clickjs_entries(click) if (_decimal_or_none(e['price']) or Decimal(0)) > 0)
            max_periods = 52 if plan_row.get('planType') == 2 else 365
            if dep_count >= max_periods:
                raise IcostError('INVALID_ARGUMENTS', 'All scheduled periods are already filled; pass explicit --amount')
            amt_dec = first + delta * dep_count
            if amt_dec <= 0:
                raise IcostError('INVALID_AMOUNT', 'Computed period amount must be positive')
            amt_str, amt_dec = fixed_amount(_decimal_str(amt_dec, currency), currency, allow_zero=False)
        else:
            raise IcostError('INVALID_ARGUMENTS', f'{kind} requires --amount')
    else:
        amt_str, amt_dec = fixed_amount(raw_amt, currency, allow_zero=False)

    current_saved_dec, _ = _sum_clickjs(click, currency)
    if is_withdraw and amt_dec > current_saved_dec:
        raise IcostError('SAVING_INSUFFICIENT_BALANCE',
                         f'Cannot withdraw {amt_str} {currency}; current saved amount is {_decimal_str(current_saved_dec, currency)}')

    date_raw = getattr(options, 'date', None)
    time_raw = getattr(options, 'time', None)
    if time_raw is not None and date_raw is None:
        d = dt.datetime.now(TIMEZONE).date()
        hh, mm = _parse_time(time_raw)
        ts_ms = _date_to_ms(d, hh, mm)
    elif date_raw is not None:
        d = _parse_date(date_raw)
        hh, mm = _parse_time(time_raw) if time_raw is not None else (0, 0)
        ts_ms = _date_to_ms(d, hh, mm)
    else:
        ts_ms = round(now_ms())
    for existing_k in click:
        if abs(ts_ms - _ts_num(existing_k)) < MIN_DEPOSIT_INTERVAL_MS:
            raise IcostError('SAVING_MIN_INTERVAL',
                             'Saving entries must be at least 1 minute apart (iCost minDepositInterval); pass --date/--time')

    note = getattr(options, 'note', None) or ''
    if len(note) > 2000 or '\0' in note:
        raise IcostError('INVALID_NOTE', 'Note must be at most 2000 characters without NUL')

    transfer = _resolve_transfer_context(options, ctx, currency)
    if transfer is None and plan_row.get('enableTransfer') and not bool(getattr(options, 'no_transfer', False)):
        raise IcostError('TRANSFER_ACCOUNTS_REQUIRED',
                         'This saving plan has enableTransfer=true; pass --from-account and --to-account (or --no-transfer)')

    ts_key = _ts_key(ts_ms)
    signed_price = f'-{amt_str}' if is_withdraw else amt_str
    new_click = dict(click)
    new_click[ts_key] = {'price': signed_price, 'currency': currency, 'remark': note}
    _, new_saved_str = _sum_clickjs(new_click, currency)

    now = now_ms()
    new_related = dict(related)
    ops = []
    created_record = None
    if transfer is not None:
        from_acct = transfer['from']
        to_acct = transfer['to']
        book = transfer['book']
        rec_pkey = _deterministic_pkey('saving-transfer', {
            'savingId': plan_row['id'], 'tsKey': ts_key, 'from': from_acct['id'],
            'to': to_acct['id'], 'amount': amt_str, 'kind': kind,
        })
        new_related[ts_key] = rec_pkey
        rec_fields = {
            **SAVING_RECORD_DEFAULTS,
            'modifyTp': now, 'syncStatus': 0, 'status': 1, 'timestamp': ts_ms,
            'typeIconName': '转账', 'typeIconTitle': '转账', 'type': 3,
            'price': amt_str, 'remark': note, 'mutipleBookPkey': None if is_default_book(book) else book['id'],
            'fromAccountID': from_acct['id'], 'toAccountID': to_acct['id'],
            'currency': currency, 'rates': _same_currency_rates(currency),
        }
        ops.append(tx_create('ICRecordModel', rec_pkey, rec_fields))
        created_record = {'id': rec_pkey, **rec_fields}

    new_click_json = json.dumps(new_click, ensure_ascii=False, separators=(',', ':'))
    new_related_json = json.dumps(new_related, ensure_ascii=False, separators=(',', ':'))
    plan_sets = {
        'clickjs': new_click_json,
        'savedPrice': new_saved_str,
        'modifyTp': now,
        'syncStatus': 0,
    }
    if new_related_json != (plan_row.get('relatedJson') or ''):
        plan_sets['relatedJson'] = new_related_json
    ops.insert(0, tx_update('ICSavingRecordModel', plan_row['id'], _saving_locks(plan_row), plan_sets))

    before = project_saving(plan_row)
    after_row = dict(plan_row)
    after_row.update({'clickjs': new_click_json, 'savedPrice': new_saved_str,
                      'relatedJson': new_related_json, 'modifyTp': now, 'syncStatus': 0})
    after = project_saving(after_row)
    payload = {'kind': kind, 'targetId': plan_row['id'], 'tsKey': ts_key, 'signedPrice': signed_price,
               'transfer': None if transfer is None else {'from': transfer['from']['id'], 'to': transfer['to']['id'],
                                                          'book': transfer['book']['id']}}
    changes = [
        {'field': 'savedPrice', 'from': plan_row.get('savedPrice'), 'to': new_saved_str},
        {'field': 'entryAdded', 'from': None, 'to': {'tsKey': ts_key, 'price': signed_price, 'remark': note}},
    ]
    if created_record:
        changes.append({'field': 'transferRecord', 'from': None, 'to': created_record['id']})
    warnings = ['Restart iCost (--restart-app) to refresh Saving UI and sync']
    if created_record:
        warnings.append('Linked type=3 transfer record created; iCost recalculates account balances on launch/sync')
    return {
        'kind': kind, 'targetId': plan_row['id'], 'target': {'type': 'saving', 'id': plan_row['id']},
        'planHash': _plan_hash(payload), 'before': before, 'after': after,
        'changes': changes, 'warnings': warnings,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'savingId': plan_row['id'],
                            **({'recordIds': [created_record['id']]} if created_record else {})},
        'check': {'action': 'move-saving', 'saving': after, 'clickjs': new_click_json,
                  'relatedJson': new_related_json, 'createdRecord': created_record},
    }


# --------------------------------------------------------------------- archive / unarchive / delete

def _plan_saving_archive(kind: str, options, ctx):
    target_archived = (kind == 'saving-archive')
    plan_row = ctx.get('saving')
    if plan_row is None:
        raise IcostError('SAVING_NOT_FOUND', 'Saving plan no longer exists in fresh snapshot')
    if plan_row.get('status') == 2:
        raise IcostError('SAVING_DELETED', 'Deleted saving plan cannot be archived/unarchived')
    if bool(plan_row.get('archived')) == target_archived:
        raise IcostError('NOTHING_TO_CHANGE', f'Saving plan is already {"archived" if target_archived else "active"}')
    now = now_ms()
    sets = {'isArchived': target_archived, 'modifyTp': now, 'syncStatus': 0}
    before = project_saving(plan_row)
    after_row = dict(plan_row)
    after_row.update({'isArchived': target_archived, 'archived': target_archived, 'modifyTp': now, 'syncStatus': 0})
    after = project_saving(after_row)
    payload = {'kind': kind, 'targetId': plan_row['id'], 'archived': target_archived}
    return {
        'kind': kind, 'targetId': plan_row['id'], 'target': {'type': 'saving', 'id': plan_row['id']},
        'planHash': _plan_hash(payload), 'before': before, 'after': after,
        'changes': [{'field': 'archived', 'from': before['archived'], 'to': target_archived}],
        'warnings': ['Restart iCost (--restart-app) to refresh Saving UI and sync'],
        'writer': {'op': 'tx', 'ops': [tx_update('ICSavingRecordModel', plan_row['id'], _saving_locks(plan_row), sets)]},
        'readbackRequest': {'savingId': plan_row['id']},
        'check': {'action': 'archive-saving', 'saving': after},
    }


def plan_delete(options, ctx):
    plan_row = ctx.get('saving')
    if plan_row is None:
        raise IcostError('SAVING_NOT_FOUND', 'Saving plan no longer exists in fresh snapshot')
    if plan_row.get('status') == 2:
        raise IcostError('SAVING_DELETED', 'Saving plan is already deleted')
    keep_records = bool(getattr(options, 'keep_records', False))
    delete_records = bool(getattr(options, 'delete_records', False))
    if keep_records and delete_records:
        raise IcostError('INVALID_ARGUMENTS', '--keep-records and --delete-records are mutually exclusive')

    related = _parse_json_dict(plan_row.get('relatedJson'), 'relatedJson')
    saving_refs = ctx.get('savingRefs') or {}
    linked_active = []
    for rid in related.values():
        rec = saving_refs.get(rid)
        if rec and rec.get('status') in (0, 1):
            linked_active.append(rec)
    if linked_active and not (keep_records or delete_records):
        raise IcostError('SAVING_HAS_LINKED_RECORDS',
                         f'Saving plan has {len(linked_active)} active linked transfer record(s); pass --keep-records or --delete-records')

    now = now_ms()
    ops = [tx_update('ICSavingRecordModel', plan_row['id'], _saving_locks(plan_row),
                     {'status': 2, 'syncStatus': 0, 'modifyTp': now})]
    deleted_ids = []
    if delete_records:
        for rec in linked_active:
            if rec.get('type') != 3:
                raise IcostError('UNSUPPORTED_RECORD_TYPE',
                                 f'Linked record {rec.get("id")} is type={rec.get("type")}, expected transfer type=3')
            ops.append(tx_update('ICRecordModel', rec['id'], _record_lock_fields(rec),
                                 {'status': 2, 'syncStatus': 0, 'modifyTp': now}))
            deleted_ids.append(rec['id'])

    before = project_saving(plan_row)
    after_row = dict(plan_row)
    after_row.update({'status': 2, 'syncStatus': 0, 'modifyTp': now})
    after = project_saving(after_row)
    payload = {'kind': 'saving-delete', 'targetId': plan_row['id'], 'deleteRecords': bool(delete_records),
               'deletedRecordIds': deleted_ids}
    changes = [{'field': 'status', 'from': plan_row.get('status'), 'to': 2}]
    if deleted_ids:
        changes.append({'field': 'deletedLinkedRecords', 'from': len(deleted_ids), 'to': 0})
    warnings = ['Soft delete sets ICSavingRecordModel.status=2, syncStatus=0 and modifyTp=now; with iCloud sync ON iCost purges the row on next launch']
    if deleted_ids:
        warnings.append(f'Also soft-deleted {len(deleted_ids)} linked type=3 transfer record(s)')
    elif linked_active:
        warnings.append(f'Kept {len(linked_active)} linked transfer record(s) untouched (--keep-records)')
    return {
        'kind': 'saving-delete', 'targetId': plan_row['id'], 'target': {'type': 'saving', 'id': plan_row['id']},
        'planHash': _plan_hash(payload), 'before': before, 'after': after,
        'changes': changes, 'warnings': warnings,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'savingId': plan_row['id'],
                            **({'recordIds': deleted_ids} if deleted_ids else {})},
        'check': {'action': 'delete-saving', 'saving': after, 'deletedRecordIds': deleted_ids},
    }


# --------------------------------------------------------------------- verify

def _cmp(expected, actual, fields, prefix=''):
    diffs = []
    for field in fields:
        exp, got = expected.get(field), (actual or {}).get(field)
        if field in ('modifyTp', 'timestamp', 'startTp', 'endTp') and isinstance(exp, (int, float)) and isinstance(got, (int, float)):
            equal = float(exp) == float(got)
        else:
            equal = exp == got
        if not equal:
            diffs.append({'field': prefix + field, 'expected': exp, 'actual': got})
    return diffs


def verify(plan, data):
    check = plan['check']
    action = check['action']
    expected = check['saving']
    actual_raw = data.get('saving') or next((s for s in data.get('savings', []) if s.get('id') == expected['id']), None)
    actual = project_saving(actual_raw) if actual_raw else None
    diffs = []
    if actual is None:
        diffs.append({'field': 'saving', 'expected': expected['id'], 'actual': None})
        return False, {'saving': None}, diffs
    if action in ('create-saving', 'move-saving', 'archive-saving'):
        diffs += _cmp(expected, actual, ('id', 'planName', 'planType', 'cycleType', 'currency',
                                         'depositPrice', 'deltaPrice', 'startPrice', 'savedPrice', 'targetPrice',
                                         'continuousTime', 'startTp', 'endTp', 'iconName', 'iconStyle',
                                         'iconColorHex', 'enableTransfer', 'archived', 'status', 'syncStatus', 'modifyTp'))
    if action == 'move-saving':
        if actual_raw.get('clickjs') != check['clickjs']:
            diffs.append({'field': 'clickjs', 'expected': check['clickjs'], 'actual': actual_raw.get('clickjs')})
        if check.get('createdRecord'):
            rec_exp = check['createdRecord']
            rec_got = (data.get('recordMap') or {}).get(rec_exp['id'])
            if rec_got is None:
                diffs.append({'field': f'record.{rec_exp["id"]}', 'expected': 'present', 'actual': None})
            else:
                if rec_got.get('amount') != rec_exp['price'] or rec_got.get('type') != 3 or rec_got.get('status') != 1:
                    diffs.append({'field': f'record.{rec_exp["id"]}', 'expected': rec_exp, 'actual': rec_got})
    elif action == 'delete-saving':
        diffs += _cmp(expected, actual, ('status', 'syncStatus', 'modifyTp'))
        rmap = data.get('recordMap') or {}
        for rid in check.get('deletedRecordIds') or []:
            r = rmap.get(rid)
            if r is None or r.get('status') != 2 or r.get('syncStatus') != 0:
                diffs.append({'field': f'deletedRecord.{rid}', 'expected': 'status=2,syncStatus=0', 'actual': r})
    return not diffs, {'saving': actual}, diffs


PLANNERS = {
    'saving-create': plan_create,
    'saving-deposit': lambda o, c: _plan_saving_move('saving-deposit', o, c),
    'saving-withdraw': lambda o, c: _plan_saving_move('saving-withdraw', o, c),
    'saving-archive': lambda o, c: _plan_saving_archive('saving-archive', o, c),
    'saving-unarchive': lambda o, c: _plan_saving_archive('saving-unarchive', o, c),
    'saving-delete': plan_delete,
}
KINDS = set(PLANNERS)


def plan(kind, options, ctx):
    fn = PLANNERS.get(kind)
    if fn is None:
        raise IcostError('INVALID_ARGUMENTS', f'Unsupported saving plan kind: {kind}')
    return fn(options, ctx)
