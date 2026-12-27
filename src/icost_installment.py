"""Installment plans (`PSRegularAccountingModel`, `isInstallment=true`) full-auto CRUD (v1.1).

Verified against iCost 4.7.0 (schema 25101000101, Realm format 23, ARM64 disassembly of
`ICInstallmentEditViewController`, `PSRegularAccountingHelper`,
`PSRegularAccountingModel`, `ICInstallmentViewController`, and `ICAssetDataManager`):
  * `installment create`:
      - Expense installment (`installmentType=0, type=0, repeatType=2, interval=0`) bound
        to an active credit account (`accountType=1`).
      - Precomputes `installmentPrices` and `interestPrices` matching `saveInstallmentPrices`
        (`0x100334288`) & `interceptionDecimal:maximumFractionDigits:` (`0x1003348b8`) with
        `roundType` (0=half-up / NSNumberFormatterRoundHalfUp=6, 1=down/floor, 2=up/ceil),
        `remainderType` (0=first, 1=last), and `deductType` (0=equal, 1=all-first, 2=all-last).
      - Single atomic Realm `tx`:
          1. Creates `PSRegularAccountingModel` (`isInstallment=true`, `workingTp=startTimestamp`,
             `handledCount=ungeneratedCount=paidPeriods`, `repeatDays` NSKeyedArchiver).
          2. Creates `ICRecordModel` creation entry (`type=3, transferType=6`, `status=1`,
             `fromAccountID=accountId`, `isNotCountAsset=(incluedInDebtType==0)`,
             `price=ic_installmentRemainingPrice` if `interestIncluedInDebtType==1` else
             `ic_installmentRemainingPrinciple`, `typeIconTitle/Name='分期创建'`).
          3. Updates `ICAssetModel.price` (anchor-aware, only if `isNotCountAsset==false` and
             creation record is after the account's latest `type=2` anchor) and
             `ICAssetModel.installmentPrice` (sum of `ic_installmentRemainingPrice` across
             active installment plans on the account).
      - When iCost launches/restarts, `PSRegularAccountingHelper.handleRegularAction`
        (`0x1000a9788`) automatically picks up any due periods (`workingTp <= now` and
        `handledCount < maxCount`) and generates `_principal_N` / `_interest_N` rows.
  * `installment edit`:
      - Mirrors `ICInstallmentEditViewController.saveInstallmentAction` (`0x1003ace2c`):
        soft-deletes the old plan (`status=2`) and old active non-`type=5` linked records,
        creates a replacement plan preserving `originalInstallmentPkey`, creates a new
        `type=3, transferType=6` creation record, and updates `ICAssetModel.price`
        (anchor-aware net delta) and `installmentPrice` in one `tx`.
  * `installment delete`:
      - Mirrors `PSRegularAccountingHelper.deleteInstallmentPlan:deleteRecords:` (`0x1000af27c`):
        requires explicit `--delete-records` or `--keep-records`; soft-deletes the plan
        (and linked non-`type=5` records if `--delete-records`), reverses anchor-aware
        `ICAssetModel.price`, and recomputes `ICAssetModel.installmentPrice`.
  * `installment archive` / `installment unarchive`:
      - Toggles `isArchived` (`status=0/1` active plans) with `modifyTp=now, syncStatus=0`.
"""
from __future__ import annotations

import calendar
import datetime as dt
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_HALF_UP, ROUND_UP, localcontext
import re

from icost_currencies import CURRENCY_DIGITS, currency_code
from icost_reader import IcostError
from icost_realm import (_decimal_or_none, _parse_date, _parse_time, _plan_hash,
                         _resolve_edit_tag, REMARK_SYMBOLS, fixed_amount,
                         tx_create, tx_update)
from icost_reconcile import account_latest_anchor, is_after_anchor
from icost_regular import (DEFAULT_FAR_END_MS, UUID_RE, _next_available_pkey,
                           _resolve_plan, encode_repeat_days)
from icost_requests import (MAX_RECORD_TAGS, TIMEZONE, active_books, active_categories,
                            is_default_book, resolve, resolve_book_ref)
import icost_realm as _realm_module


def now_ms():
    return _realm_module.now_ms()


KINDS = (
    'installment-create',
    'installment-edit',
    'installment-archive',
    'installment-unarchive',
    'installment-delete',
)

MAX_INSTALLMENT_PERIODS = 480

DEDUCT_MAP = {'equal': 0, 'first': 1, 'last': 2}
REMAINDER_MAP = {'first': 0, 'last': 1}
ROUND_MAP = {'half-up': 0, 'down': 1, 'up': 2}
DEBT_MODE_MAP = {'per-period': 0, 'at-creation': 1}


def _add_months(moment: dt.datetime, months: int) -> dt.datetime:
    total_m = (moment.month - 1) + months
    year = moment.year + total_m // 12
    month = (total_m % 12) + 1
    last_day = calendar.monthrange(year, month)[1]
    return moment.replace(year=year, month=month, day=min(moment.day, last_day))


def format_decimal_str(val: Decimal) -> str:
    if val == 0:
        return '0'
    text = format(val, 'f')
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    return text or '0'


def _rounding_mode(round_type: int):
    if round_type == 1:
        return ROUND_DOWN
    if round_type == 2:
        return ROUND_UP
    return ROUND_HALF_UP


def compute_installment_schedules(
    principal: Decimal,
    total_interest: Decimal,
    max_count: int,
    *,
    deduct_type: int = 0,
    remainder_type: int = 0,
    round_type: int = 0,
    fraction_digits: int = 2,
    interest_fraction_digits: int = 0,
) -> tuple[list[Decimal], list[Decimal]]:
    """Compute principal & interest per-period arrays matching `PSRegularAccountingModel.saveInstallmentPrices`."""
    if not isinstance(max_count, int) or max_count < 1 or max_count > MAX_INSTALLMENT_PERIODS:
        raise IcostError('INVALID_ARGUMENTS', f'--periods must be an integer 1..{MAX_INSTALLMENT_PERIODS}')
    if principal <= 0:
        raise IcostError('INVALID_AMOUNT', 'Installment principal --amount must be positive')
    if total_interest < 0:
        raise IcostError('INVALID_AMOUNT', 'Installment interest must not be negative')
    if not 0 <= fraction_digits <= 3:
        raise IcostError('INVALID_ARGUMENTS', '--fraction-digits must be 0..3')

    rmode = _rounding_mode(round_type)
    rem_idx = 0 if remainder_type == 0 else max_count - 1
    qp = Decimal(1) if fraction_digits == 0 else Decimal(10) ** (-fraction_digits)

    with localcontext() as ctx:
        ctx.prec = max(34, len(principal.as_tuple().digits) + len(total_interest.as_tuple().digits) + 12)
        per_p = (principal / Decimal(max_count)).quantize(qp, rounding=rmode)
        rem_p = principal - per_p * Decimal(max_count)
        principals = [per_p] * max_count
        principals[rem_idx] = principals[rem_idx] + rem_p
        if any(p < 0 for p in principals):
            raise IcostError('INVALID_AMOUNT', 'Rounding rule yields negative period principal; adjust amount, periods, or --round')

        if total_interest <= 0:
            interests: list[Decimal] = []
        elif deduct_type == 1:
            interests = [total_interest] + [Decimal(0)] * (max_count - 1)
        elif deduct_type == 2:
            interests = [Decimal(0)] * (max_count - 1) + [total_interest]
        else:
            idigits = fraction_digits if fraction_digits != 0 else interest_fraction_digits
            qi = Decimal(1) if idigits == 0 else Decimal(10) ** (-idigits)
            per_i = (total_interest / Decimal(max_count)).quantize(qi, rounding=rmode)
            rem_i = total_interest - per_i * Decimal(max_count)
            interests = [per_i] * max_count
            interests[rem_idx] = interests[rem_idx] + rem_i
            if any(i < 0 for i in interests):
                raise IcostError('INVALID_AMOUNT', 'Rounding rule yields negative period interest; adjust interest, periods, or --round')

    return principals, interests


def plan_remaining_amounts(plan: dict) -> tuple[Decimal, Decimal, Decimal]:
    """Return (remaining_total, remaining_principal, remaining_interest) matching `PSRegularAccountingModel`."""
    max_c = int(plan.get('maxCount') or 0)
    handled = int(plan.get('handledCount') or 0)
    if max_c <= 0 or handled >= max_c:
        return Decimal(0), Decimal(0), Decimal(0)
    price = _decimal_or_none(plan.get('price')) or Decimal(0)
    total_int = _decimal_or_none(plan.get('totalInterest')) or Decimal(0)
    p_list = [_decimal_or_none(x) or Decimal(0)
              for x in str(plan.get('installmentPrices') or '').split(';') if x]
    i_list = [_decimal_or_none(x) or Decimal(0)
              for x in str(plan.get('interestPrices') or '').split(';') if x]
    paid_p = sum(p_list[:handled], Decimal(0))
    paid_i = sum(i_list[:handled], Decimal(0))
    rem_p = max(Decimal(0), price - paid_p)
    rem_i = max(Decimal(0), total_int - paid_i)
    rem_total = max(Decimal(0), (price + total_int) - (paid_p + paid_i))
    return rem_total, rem_p, rem_i


def compute_account_installment_price(plans: list[dict], account_id: str) -> str:
    """Compute `ICAssetModel.installmentPrice` matching `getInstallmentRemainPriceWithAssetId:` (`0x1000a8c18`)."""
    total = Decimal(0)
    for p in plans:
        if p.get('status') == 2 or not p.get('isInstallment'):
            continue
        iaid = p.get('installmentAccountId') or p.get('accountId')
        if iaid != account_id:
            continue
        rem_total, _, _ = plan_remaining_amounts(p)
        total += rem_total
    return format_decimal_str(total)


def _record_balance_delta(rec: dict, account_id: str) -> Decimal:
    """Signed balance contribution of an active record to `account_id` (aligned with iCost binary)."""
    if rec.get('status') not in (0, 1):
        return Decimal(0)
    ctx = rec.get('financialContext') or {}
    if ctx.get('isNotCountAsset'):
        return Decimal(0)
    amt = _decimal_or_none(rec.get('amount'))
    if amt is None:
        return Decimal(0)
    rtype = rec.get('type')
    tt = ctx.get('transferType') or 0
    cst = ctx.get('claimStatusType') or 0
    acc = rec.get('accountId')
    frm = rec.get('fromAccountId')
    to = rec.get('toAccountId')

    if rtype in (0, 7):
        if rtype == 0 and cst == 3:
            return Decimal(0)
        if ctx.get('isOriginInstallment'):
            ep = _decimal_or_none(ctx.get('extraPrice'))
            if ep is not None and ep > 0 and acc == account_id:
                return -ep
        return -amt if acc == account_id else Decimal(0)
    if rtype == 1:
        return amt if acc == account_id else Decimal(0)
    if rtype == 3:
        if tt == 0:
            d = Decimal(0)
            if frm == account_id:
                d -= amt
            if to == account_id:
                d += amt
            return d
        if tt in (1, 4):
            return -amt if acc == account_id else Decimal(0)
        if tt in (3, 6):
            return -amt if frm == account_id else Decimal(0)
        if tt == 5:
            return amt if to == account_id else Decimal(0)
        return Decimal(0)
    if rtype == 4:
        if cst in (0, 1) and acc == account_id:
            return -amt
        if cst == 2 and to == account_id:
            return amt
        return Decimal(0)
    if rtype == 5:
        return amt if acc == account_id else Decimal(0)
    return Decimal(0)


def _active_credit_account(accounts: list[dict], selector: str, book_id: str | None) -> dict:
    active = [a for a in accounts if a.get('status') == 1 and not a.get('archived')
              and not a.get('hidden') and not a.get('noUsedToRecord')]
    acct = resolve(active, selector)
    if acct.get('accountType') != 1:
        raise IcostError('ACCOUNT_NOT_CREDIT',
                         f"Installment plans require a credit account (accountType=1); got {acct.get('title')!r} (accountType={acct.get('accountType')})")
    acur = acct.get('currency') or 'CNY'
    if acur not in CURRENCY_DIGITS:
        raise IcostError('UNSUPPORTED_CURRENCY', f'Unsupported installment account currency: {acur}')
    if book_id:
        scope = acct.get('preferBookKey')
        if scope not in (None, '') and (not isinstance(scope, str) or book_id not in scope.split(',')):
            raise IcostError('ACCOUNT_BOOK_MISMATCH', 'Credit account book scope does not include the target book')
    return acct


def _validate_name(raw: str | None) -> str:
    name = (raw or '').strip()
    if not name or '\n' in name or '\r' in name or len(name) > 100:
        raise IcostError('INVALID_ARGUMENTS', 'Installment --name must be 1..100 single-line characters')
    return name


def _validate_note(raw: str | None) -> str | None:
    if raw is None or raw == '':
        return None
    if '\n' in raw or '\r' in raw or len(raw) > 300:
        raise IcostError('INVALID_NOTE', 'Note must be a single line up to 300 characters')
    return raw


def _resolve_tags(ctx: dict, options) -> str | None:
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
    return '#'.join(tag_ids) if tag_ids else None


def _build_creation_record_fields(
    *,
    creation_pkey: str,
    plan_pkey: str,
    original_pkey: str,
    plan_fields: dict,
    creation_price: str,
) -> dict:
    return {
        'modifyTp': plan_fields['timestamp'],
        'syncStatus': 0,
        'status': 1,
        'timestamp': plan_fields['startTimestamp'],
        'typeIconName': '分期创建',
        'typeIconTitle': '分期创建',
        'type': 3,
        'price': creation_price,
        'typePkey': None,
        'remark': plan_fields['name'],
        'mutipleBookPkey': plan_fields['mutipleBookPkey'],
        'accountID': None,
        'fromAccountID': plan_fields['installmentAccountId'],
        'toAccountID': None,
        'claimStatusType': 0,
        'claimId': None,
        'isCustomClaim': False,
        'realClaimPrice': None,
        'refundPrice': None,
        'refundRelatedPkey': None,
        'transferType': 6,
        'feePrice': None,
        'feeRelatedPkey': None,
        'feeInAssetPkey': None,
        'discountPrice': None,
        'discountRelatedPkey': None,
        'discountInAssetPkey': None,
        'autoAccountKey': None,
        'isAutoRecord': False,
        'isNoCountBudget': False,
        'isNotCountOutcome': False,
        'currency': plan_fields['currency'],
        'rates': None,
        'images': None,
        'imageKeys': None,
        'totalInstallmentCount': plan_fields['maxCount'],
        'currentInstallmentIndex': 0,
        'installmentPKey': plan_pkey,
        'originalInstallmentPKey': original_pkey,
        'isOriginInstallment': False,
        'isNotCountAsset': (plan_fields['incluedInDebtType'] == 0),
        'locationName': None,
        'locationInfo': None,
        'locationShortName': None,
        'tagKeys': None,
        'refundStatusType': 0,
        'refundRemark': None,
        'claimRemark': None,
        'assetUpdateType': 0,
        'combinationFlag': 0,
        'combinationRelatedPkey': None,
        'extraPrice': None,
    }


def _account_tx_updates(
    ctx: dict,
    accounts_by_id: dict[str, dict],
    delta_by_acct: dict[str, Decimal],
    inst_price_by_acct: dict[str, str],
    *,
    now: float,
) -> tuple[list[dict], dict[str, dict]]:
    ops = []
    checks: dict[str, dict] = {}
    affected_ids = sorted(set(delta_by_acct) | set(inst_price_by_acct))
    for aid in affected_ids:
        acct = accounts_by_id.get(aid)
        if not acct:
            raise IcostError('ACCOUNT_NOT_FOUND', f'Referenced account not found: {aid}')
        cur = acct.get('currency') or 'CNY'
        digits = CURRENCY_DIGITS.get(cur, 2)
        q = Decimal(1) if digits == 0 else Decimal(10) ** (-digits)
        raw_before = _decimal_or_none(acct.get('rawPrice'))
        if raw_before is None:
            raise IcostError('ACCOUNT_BALANCE_UNREADABLE', f'Unreadable rawPrice on account {aid}')
        delta = delta_by_acct.get(aid, Decimal(0))
        new_raw_dec = (raw_before + delta).quantize(q, rounding=ROUND_HALF_EVEN)
        new_raw_str = format_decimal_str(new_raw_dec)

        updates: dict = {}
        expect: dict = {'status': acct.get('status')}
        if delta != 0:
            expect['price'] = acct.get('rawPrice')
            updates['price'] = new_raw_str
        if aid in inst_price_by_acct:
            old_ip = acct.get('installmentPrice')
            new_ip = inst_price_by_acct[aid]
            if old_ip != new_ip:
                expect['installmentPrice'] = old_ip
                updates['installmentPrice'] = new_ip
        if updates:
            updates['modifyTp'] = now
            updates['syncStatus'] = 0
            ops.append(tx_update('ICAssetModel', aid, expect, updates))
        checks[aid] = {
            'id': aid,
            'title': acct.get('title'),
            'rawPriceBefore': acct.get('rawPrice'),
            'rawPrice': updates.get('price', acct.get('rawPrice')),
            'installmentPriceBefore': acct.get('installmentPrice'),
            'installmentPrice': updates.get('installmentPrice', acct.get('installmentPrice')),
        }
    return ops, checks


# --------------------------------------------------------------------------- context

def load_context(kind, options, reader, realm_path):
    from icost_realm import capture
    return capture({
        'action': 'writeContext',
        'includeRegularPlans': True,
        'includeInstallmentRecords': True,
        'includeRecordPkeys': True,
    }, reader, realm_path)


# --------------------------------------------------------------------------- planners

def _parse_start_tp(start_date_str: str | None, time_str: str | None, now: float) -> tuple[dt.datetime, float]:
    now_local = dt.datetime.fromtimestamp(now / 1000, TIMEZONE)
    if not start_date_str:
        if time_str:
            hh, mm = _parse_time(time_str)
            start_dt = dt.datetime(now_local.year, now_local.month, now_local.day, hh, mm, 0, 0, tzinfo=TIMEZONE)
            return start_dt, round(start_dt.timestamp() * 1000, 3)
        return now_local, now
    sd = _parse_date(start_date_str)
    if time_str:
        hh, mm = _parse_time(time_str)
    elif sd == now_local.date():
        # Today without explicit --time: use `now` (matches ICInstallmentEditViewController.p_initDatas)
        # so workingTp <= now and App handleRegularAction executes period 1 on launch.
        return now_local, now
    else:
        hh, mm = 9, 0
    start_dt = dt.datetime(sd.year, sd.month, sd.day, hh, mm, 0, 0, tzinfo=TIMEZONE)
    return start_dt, round(start_dt.timestamp() * 1000, 3)


def _build_plan_and_creation_payload(
    *,
    ctx: dict,
    name: str,
    book: dict,
    cat: dict,
    acct: dict,
    principal_dec: Decimal,
    interest_dec: Decimal,
    max_count: int,
    paid_periods: int,
    deduct_type: int,
    remainder_type: int,
    round_type: int,
    fraction_digits: int,
    keep_integer_interest: bool,
    inclued_in_debt_type: int,
    interest_inclued_in_debt_type: int,
    is_interest_not_occupy: bool,
    quota_recovered: str | None,
    is_claim: bool,
    is_no_count: bool,
    is_no_budget: bool,
    tag_keys: str | None,
    remark: str | None,
    start_dt: dt.datetime,
    installment_start_tp: float,
    end_ts: float,
    now: float,
    plan_pkey: str,
    original_pkey: str,
    creation_pkey: str,
) -> tuple[dict, dict, dict]:
    cur = acct.get('currency') or 'CNY'
    if paid_periods < 0 or paid_periods >= max_count:
        raise IcostError('INVALID_ARGUMENTS', f'--paid-periods must be 0..{max_count - 1}')
    if interest_inclued_in_debt_type == 1 and inclued_in_debt_type == 0:
        raise IcostError('INVALID_ARGUMENTS',
                         '--interest-debt-mode at-creation requires --debt-mode at-creation')

    interest_frac = 0 if (fraction_digits != 0 or keep_integer_interest) else 2
    principals, interests = compute_installment_schedules(
        principal_dec, interest_dec, max_count,
        deduct_type=deduct_type, remainder_type=remainder_type, round_type=round_type,
        fraction_digits=fraction_digits, interest_fraction_digits=interest_frac,
    )
    principals_str = ';'.join(format_decimal_str(x) for x in principals)
    interests_str = ';'.join(format_decimal_str(x) for x in interests) if interests else None

    if paid_periods > 0:
        eff_start_dt = _add_months(start_dt, paid_periods)
        start_ts = round(eff_start_dt.timestamp() * 1000, 3)
    else:
        start_ts = installment_start_tp

    if end_ts < start_ts:
        raise IcostError('INVALID_DATE', '--end-date must not be earlier than effective start timestamp')

    repeat_days_b64 = encode_repeat_days([start_dt.day - 1])
    price_str = format_decimal_str(principal_dec)
    interest_str = format_decimal_str(interest_dec)

    plan_dict_for_rem = {
        'price': price_str,
        'totalInterest': interest_str,
        'maxCount': max_count,
        'handledCount': paid_periods,
        'installmentPrices': principals_str,
        'interestPrices': interests_str,
    }
    rem_total, rem_p, _ = plan_remaining_amounts(plan_dict_for_rem)
    creation_price_dec = rem_total if interest_inclued_in_debt_type == 1 else rem_p
    if creation_price_dec <= 0:
        raise IcostError('INVALID_AMOUNT', 'Remaining installment debt at creation must be positive')
    creation_price_str = format_decimal_str(creation_price_dec)

    if quota_recovered is not None:
        qr_text, qr_dec = fixed_amount(quota_recovered, cur, allow_zero=True)
        if qr_dec > principal_dec:
            raise IcostError('INVALID_AMOUNT', '--quota-recovered cannot exceed total principal')
        quota_recovered_val = qr_text
    else:
        quota_recovered_val = None

    plan_fields = {
        'modifyTp': now,
        'syncStatus': 0,
        'status': 0,
        'timestamp': now,
        'templateId': None,
        'name': name,
        'repeatType': 2,
        'startTimestamp': start_ts,
        'endTimestamp': end_ts,
        'repeatDays': repeat_days_b64,
        'symbol': REMARK_SYMBOLS.get(cur, cur),
        'workingTp': start_ts,
        'price': price_str,
        'accountID': None,
        'currency': cur,
        'mutipleBookPkey': book['id'],
        'typePkey': cat['id'],
        'remark': remark,
        'typeIconTitle': cat['title'],
        'toAccountID': None,
        'typeIconName': cat['imageName'],
        'feePrice': None,
        'feeAccountID': None,
        'discountPrice': None,
        'discountAccountID': None,
        'isClaim': bool(is_claim),
        'isNoCount': bool(is_no_count),
        'isNoBudge': bool(is_no_budget),
        'isArchived': False,
        'isPaused': False,
        'type': 0,
        'recordType': 0,
        'interval': 0,
        'maxCount': max_count,
        'handledCount': paid_periods,
        'isInstallment': True,
        'installmentType': 0,
        'totalInterest': interest_str,
        'deductType': deduct_type,
        'remainderType': remainder_type,
        'roundType': round_type,
        'isInterestNotOccupy': bool(is_interest_not_occupy),
        'installmentFractionDigits': fraction_digits,
        'quotaRecoveredAmount': quota_recovered_val,
        'incluedInDebtType': inclued_in_debt_type,
        'interestIncluedInDebtType': interest_inclued_in_debt_type,
        'installmentPrices': principals_str,
        'interestPrices': interests_str,
        'installmentStartTp': installment_start_tp,
        'installmentAccountId': acct['id'],
        'originRecordId': None,
        'originalInstallmentPkey': original_pkey,
        'tagKeys': tag_keys,
        'ungeneratedCount': paid_periods,
        'interestFractionDigits': interest_frac,
    }
    creation_fields = _build_creation_record_fields(
        creation_pkey=creation_pkey,
        plan_pkey=plan_pkey,
        original_pkey=original_pkey,
        plan_fields=plan_fields,
        creation_price=creation_price_str,
    )
    projected_plan = {
        'id': plan_pkey,
        'name': name,
        'isInstallment': True,
        'installmentType': 0,
        'price': price_str,
        'totalInterest': interest_str,
        'currency': cur,
        'maxCount': max_count,
        'handledCount': paid_periods,
        'ungeneratedCount': paid_periods,
        'installmentPrices': principals_str,
        'interestPrices': interests_str,
        'deductType': deduct_type,
        'remainderType': remainder_type,
        'roundType': round_type,
        'incluedInDebtType': inclued_in_debt_type,
        'interestIncluedInDebtType': interest_inclued_in_debt_type,
        'isInterestNotOccupy': bool(is_interest_not_occupy),
        'installmentAccountId': acct['id'],
        'originalInstallmentPKey': original_pkey,
        'bookId': book['id'],
        'categoryId': cat['id'],
        'startTimestamp': start_ts,
        'installmentStartTp': installment_start_tp,
        'workingTp': start_ts,
        'status': 0,
        'syncStatus': 0,
    }
    return plan_fields, creation_fields, projected_plan


def _resolve_installment_category(
    categories: list[dict],
    selector: str | None,
    *,
    book_id: str | None,
    preserve_id: str | None = None,
) -> dict:
    """Resolve an expense category (type=0), supporting both book active (status=0) and built-in global (status=0/1, bookId=''|None)."""
    allowed_books = {book_id, '', None} if book_id else {'', None}
    if selector is None:
        if not preserve_id:
            raise IcostError('INVALID_ARGUMENTS', '--category is required')
        hits = [
            c for c in categories
            if c.get('id') == preserve_id
            and c.get('type') == 0
            and not c.get('deleted')
            and not c.get('archived')
            and c.get('status') in (0, 1)
            and c.get('bookId') in allowed_books
        ]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise IcostError('AMBIGUOUS', f'Multiple categories match ID {preserve_id!r}')
        raise IcostError('NOT_FOUND', f'No active or built-in category matches {preserve_id!r}')

    book_active = [
        c for c in active_categories(categories)
        if c.get('type') == 0 and (c.get('bookId') == book_id if book_id else c.get('bookId') in ('', None))
    ]
    global_active = [
        c for c in active_categories(categories)
        if c.get('type') == 0 and c.get('bookId') in ('', None)
    ]
    global_builtin = [
        c for c in categories
        if c.get('type') == 0 and c.get('bookId') in ('', None)
        and not c.get('deleted') and not c.get('archived') and c.get('status') in (0, 1)
    ]
    last_err = None
    for pool in (book_active, global_active, global_builtin):
        if not pool:
            continue
        try:
            return resolve(pool, selector)
        except IcostError as exc:
            if exc.code == 'NOT_FOUND':
                last_err = exc
                continue
            raise
    raise last_err or IcostError('NOT_FOUND', f'No unique active or built-in category matches {selector!r}')


def _plan_installment_create(options, ctx: dict) -> dict:
    name = _validate_name(options.name)
    book = resolve_book_ref(active_books(ctx.get('books', [])), options.book)
    eff_book_id = None if is_default_book(book) else book['id']
    acct = _active_credit_account(ctx.get('accounts', []), options.account, eff_book_id)
    cur = acct.get('currency') or 'CNY'

    cat = _resolve_installment_category(ctx.get('categories', []), options.category, book_id=eff_book_id)

    _, principal_dec = fixed_amount(options.amount, cur)
    periods = options.periods
    if not isinstance(periods, int) or isinstance(periods, bool) or periods < 1 or periods > MAX_INSTALLMENT_PERIODS:
        raise IcostError('INVALID_ARGUMENTS', f'--periods must be an integer 1..{MAX_INSTALLMENT_PERIODS}')

    if getattr(options, 'total_interest', None) is not None and getattr(options, 'per_interest', None) is not None:
        raise IcostError('INVALID_ARGUMENTS', 'Cannot combine --total-interest and --per-interest')
    if getattr(options, 'per_interest', None) is not None:
        _, per_i_dec = fixed_amount(options.per_interest, cur, allow_zero=True)
        interest_dec = per_i_dec * Decimal(periods)
    elif getattr(options, 'total_interest', None) is not None:
        _, interest_dec = fixed_amount(options.total_interest, cur, allow_zero=True)
    else:
        interest_dec = Decimal(0)

    paid_periods = getattr(options, 'paid_periods', 0) or 0
    deduct_type = DEDUCT_MAP[getattr(options, 'deduct', 'equal') or 'equal']
    remainder_type = REMAINDER_MAP[getattr(options, 'remainder', 'first') or 'first']
    round_type = ROUND_MAP[getattr(options, 'round_mode', 'half-up') or 'half-up']
    fraction_digits = getattr(options, 'fraction_digits', None)
    if fraction_digits is None:
        fraction_digits = CURRENCY_DIGITS[cur]
    keep_int = bool(getattr(options, 'keep_integer_interest', False))
    debt_mode = DEBT_MODE_MAP[getattr(options, 'debt_mode', 'per-period') or 'per-period']
    int_debt_mode = DEBT_MODE_MAP[getattr(options, 'interest_debt_mode', 'per-period') or 'per-period']
    is_int_not_occupy = not bool(getattr(options, 'interest_occupies_limit', False))
    quota_rec = getattr(options, 'quota_recovered', None)
    remark = _validate_note(getattr(options, 'note', None))
    tag_keys = _resolve_tags(ctx, options)

    now = now_ms()
    now_local_date = dt.datetime.fromtimestamp(now / 1000, TIMEZONE).date()
    start_dt, inst_start_tp = _parse_start_tp(getattr(options, 'start_date', None), getattr(options, 'time', None), now)
    start_date_key = getattr(options, 'start_date', None) or start_dt.strftime('%Y-%m-%d')
    time_key = getattr(options, 'time', None) or ('now' if start_dt.date() == now_local_date else '09:00')
    if getattr(options, 'end_date', None):
        ed = _parse_date(options.end_date)
        end_ts = round(dt.datetime(ed.year, ed.month, ed.day, 23, 59, 59, 0, tzinfo=TIMEZONE).timestamp() * 1000, 3)
    else:
        end_ts = DEFAULT_FAR_END_MS

    existing_plan_pkeys = {p['id'] for p in (ctx.get('regularPlans') or []) if p.get('id')}
    existing_rec_pkeys = set(ctx.get('existingRecordPkeys') or [])

    explicit_id = getattr(options, 'plan_id', None)
    if explicit_id is not None:
        if not UUID_RE.fullmatch(explicit_id):
            raise IcostError('INVALID_ARGUMENTS', '--id must be an uppercase UUID')
        if explicit_id in existing_plan_pkeys:
            raise IcostError('DUPLICATE_PKEY', f'Installment plan ID already exists: {explicit_id}')
        plan_pkey = explicit_id
    else:
        plan_pkey = _next_available_pkey('installment-plan', {
            'name': name, 'account': acct['id'], 'book': eff_book_id, 'cat': cat['id'],
            'price': str(principal_dec), 'interest': str(interest_dec), 'periods': periods,
            'paid': paid_periods, 'startDate': start_date_key, 'timeKey': time_key,
            'debt': debt_mode, 'intDebt': int_debt_mode,
        }, existing_plan_pkeys)

    creation_pkey = _next_available_pkey('installment-creation', {
        'plan': plan_pkey, 'account': acct['id'], 'startDate': start_date_key, 'timeKey': time_key,
    }, existing_rec_pkeys)

    plan_fields, creation_fields, proj_plan = _build_plan_and_creation_payload(
        ctx=ctx, name=name, book=book, cat=cat, acct=acct,
        principal_dec=principal_dec, interest_dec=interest_dec,
        max_count=periods, paid_periods=paid_periods,
        deduct_type=deduct_type, remainder_type=remainder_type, round_type=round_type,
        fraction_digits=fraction_digits, keep_integer_interest=keep_int,
        inclued_in_debt_type=debt_mode, interest_inclued_in_debt_type=int_debt_mode,
        is_interest_not_occupy=is_int_not_occupy, quota_recovered=quota_rec,
        is_claim=bool(getattr(options, 'claim', False)),
        is_no_count=bool(getattr(options, 'no_count', False)),
        is_no_budget=bool(getattr(options, 'no_budget', False)),
        tag_keys=tag_keys, remark=remark,
        start_dt=start_dt, installment_start_tp=inst_start_tp, end_ts=end_ts,
        now=now, plan_pkey=plan_pkey, original_pkey=plan_pkey, creation_pkey=creation_pkey,
    )

    accounts_by_id = {a['id']: a for a in ctx.get('accounts', [])}
    sim_plans = list(ctx.get('regularPlans') or []) + [proj_plan]
    inst_price_by_acct = {acct['id']: compute_account_installment_price(sim_plans, acct['id'])}

    delta_by_acct: dict[str, Decimal] = {}
    anchor = account_latest_anchor(ctx, acct['id'])
    if not creation_fields['isNotCountAsset'] and is_after_anchor(creation_fields['timestamp'], creation_pkey, anchor):
        delta_by_acct[acct['id']] = -Decimal(creation_fields['price'])

    acct_ops, acct_checks = _account_tx_updates(ctx, accounts_by_id, delta_by_acct, inst_price_by_acct, now=now)
    ops = [
        tx_create('PSRegularAccountingModel', plan_pkey, plan_fields),
        tx_create('ICRecordModel', creation_pkey, creation_fields),
        *acct_ops,
    ]
    payload = {
        'kind': 'installment-create', 'planId': plan_pkey, 'creationId': creation_pkey,
        'accountId': acct['id'], 'price': plan_fields['price'], 'totalInterest': plan_fields['totalInterest'],
        'periods': periods, 'startDate': start_date_key, 'timeKey': time_key,
        'debtMode': debt_mode, 'interestDebtMode': int_debt_mode,
        'delta': str(delta_by_acct.get(acct['id'], Decimal(0))),
    }
    return {
        'kind': 'installment-create',
        'targetId': plan_pkey,
        'target': {'type': 'installment', 'id': plan_pkey},
        'planHash': _plan_hash(payload),
        'before': None,
        'after': {
            'id': plan_pkey,
            'name': name,
            'accountId': acct['id'],
            'account': acct.get('title'),
            'totalPrincipal': plan_fields['price'],
            'totalInterest': plan_fields['totalInterest'],
            'maxCount': periods,
            'handledCount': paid_periods,
            'installmentPrices': plan_fields['installmentPrices'].split(';'),
            'interestPrices': plan_fields['interestPrices'].split(';') if plan_fields['interestPrices'] else [],
            'creationRecordId': creation_pkey,
            'creationRecordAmount': creation_fields['price'],
            'creationIsNotCountAsset': creation_fields['isNotCountAsset'],
            'workingTp': plan_fields['workingTp'],
            'accountImpact': acct_checks[acct['id']],
        },
        'changes': [
            {'field': 'PSRegularAccountingModel', 'from': None, 'to': plan_pkey},
            {'field': 'ICRecordModel(creation)', 'from': None, 'to': creation_pkey},
            *[{'field': f"account.{aid}.rawPrice", 'from': c['rawPriceBefore'], 'to': c['rawPrice']}
              for aid, c in acct_checks.items() if c['rawPriceBefore'] != c['rawPrice']],
            *[{'field': f"account.{aid}.installmentPrice", 'from': c['installmentPriceBefore'], 'to': c['installmentPrice']}
              for aid, c in acct_checks.items() if c['installmentPriceBefore'] != c['installmentPrice']],
        ],
        'warnings': [
            'iCost PSRegularAccountingHelper will generate due periods when workingTp <= now on next App launch/restart',
        ],
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {
            'includeRegularPlans': True,
            'regularId': plan_pkey,
            'installmentId': plan_pkey,
            'includeInstallmentRecords': True,
            'accountId': acct['id'],
        },
        'checkPlan': {
            'id': plan_pkey, 'name': name, 'isInstallment': True, 'installmentType': 0,
            'price': plan_fields['price'], 'totalInterest': plan_fields['totalInterest'],
            'maxCount': periods, 'handledCount': paid_periods, 'ungeneratedCount': paid_periods,
            'installmentPrices': plan_fields['installmentPrices'],
            'interestPrices': plan_fields['interestPrices'],
            'installmentAccountId': acct['id'], 'originalInstallmentPKey': plan_pkey,
            'status': 0, 'syncStatus': 0,
        },
        'checkCreationRecord': {
            'id': creation_pkey, 'type': 3, 'transferType': 6, 'status': 1, 'syncStatus': 0,
            'amount': creation_fields['price'], 'fromAccountId': acct['id'],
            'installmentPKey': plan_pkey, 'originalInstallmentPKey': plan_pkey,
            'isNotCountAsset': creation_fields['isNotCountAsset'],
        },
        'checkAccounts': acct_checks,
    }


def _linked_records_for_plan(ctx: dict, plan_id: str) -> list[dict]:
    out = []
    for r in (ctx.get('installmentRecords') or []):
        if r.get('status') not in (0, 1):
            continue
        fc = r.get('financialContext') or {}
        if fc.get('installmentPKey') == plan_id and not fc.get('isOriginInstallment'):
            out.append(r)
    return out


def _assert_linked_records_safe_to_delete(linked: list[dict]):
    for r in linked:
        if r.get('type') == 5:
            continue
        fc = r.get('financialContext') or {}
        if r.get('type') == 4 and (fc.get('claimStatusType') or 0) != 0:
            raise IcostError('INSTALLMENT_LINKED_SETTLEMENT',
                             f"Linked record {r['id']} has settled reimbursement (claimStatusType={fc.get('claimStatusType')}); use --keep-records")
        for f in ('refundRelatedPkey', 'feeRelatedPkey', 'discountRelatedPkey', 'combinationRelatedPkey'):
            if fc.get(f):
                raise IcostError('INSTALLMENT_LINKED_SETTLEMENT',
                                 f"Linked record {r['id']} carries {f}; use --keep-records")


def _plan_installment_delete(options, ctx: dict) -> dict:
    plans = ctx.get('regularPlans') or []
    target = _resolve_plan(plans, options.target, is_installment=True, include_deleted=False)
    del_recs = bool(getattr(options, 'delete_records', False))
    keep_recs = bool(getattr(options, 'keep_records', False))
    if del_recs == keep_recs:
        raise IcostError('INVALID_ARGUMENTS', 'Specify either --delete-records or --keep-records')

    if target.get('originRecordId') and del_recs:
        raise IcostError('INSTALLMENT_ORIGIN_RECORD_LINKED',
                         f"Plan {target['id']} is linked to originRecordId={target['originRecordId']}; offline delete with --delete-records refuses origin record reset")

    linked = _linked_records_for_plan(ctx, target['id'])
    to_soft_delete = [r for r in linked if r.get('type') != 5] if del_recs else []
    if del_recs:
        _assert_linked_records_safe_to_delete(to_soft_delete)

    now = now_ms()
    expect_plan = {
        'status': target.get('status'),
        'isInstallment': True,
        'modifyTp': target.get('modifyTp'),
        'syncStatus': target.get('syncStatus'),
    }
    ops = [tx_update('PSRegularAccountingModel', target['id'], expect_plan, {
        'status': 2, 'modifyTp': now, 'syncStatus': 0,
    })]

    accounts_by_id = {a['id']: a for a in ctx.get('accounts', [])}
    delta_by_acct: dict[str, Decimal] = {}
    for r in to_soft_delete:
        ops.append(tx_update('ICRecordModel', r['id'], {
            'status': r.get('status'),
            'syncStatus': r.get('syncStatus'),
            'modifyTp': r.get('modifyTp'),
        }, {'status': 2, 'modifyTp': now, 'syncStatus': 0}))
        for aid in {x for x in (r.get('accountId'), r.get('fromAccountId'), r.get('toAccountId')) if x}:
            anchor = account_latest_anchor(ctx, aid)
            if is_after_anchor(r.get('timestamp') or 0, r['id'], anchor):
                d = _record_balance_delta(r, aid)
                if d != 0:
                    delta_by_acct[aid] = delta_by_acct.get(aid, Decimal(0)) - d

    iaid = target.get('installmentAccountId') or target.get('accountId')
    sim_plans = [({**p, 'status': 2} if p['id'] == target['id'] else p) for p in plans]
    inst_price_by_acct: dict[str, str] = {}
    if iaid and iaid in accounts_by_id:
        inst_price_by_acct[iaid] = compute_account_installment_price(sim_plans, iaid)

    acct_ops, acct_checks = _account_tx_updates(ctx, accounts_by_id, delta_by_acct, inst_price_by_acct, now=now)
    ops.extend(acct_ops)

    deleted_ids = [r['id'] for r in to_soft_delete]
    kept_ids = [r['id'] for r in linked if r['id'] not in set(deleted_ids)]
    payload = {
        'kind': 'installment-delete', 'id': target['id'],
        'deleteRecords': del_recs, 'deletedRecordIds': sorted(deleted_ids),
    }
    return {
        'kind': 'installment-delete',
        'targetId': target['id'],
        'target': {'type': 'installment', 'id': target['id']},
        'planHash': _plan_hash(payload),
        'before': {
            'id': target['id'], 'name': target.get('name'), 'status': target.get('status'),
            'linkedRecordCount': len(linked),
        },
        'after': {
            'id': target['id'], 'status': 2, 'deleteRecords': del_recs,
            'deletedRecordIds': deleted_ids, 'keptRecordIds': kept_ids,
            'accountImpacts': acct_checks,
        },
        'changes': [
            {'field': f"PSRegularAccountingModel.{target['id']}.status", 'from': target.get('status'), 'to': 2},
            *[{'field': f"ICRecordModel.{rid}.status", 'from': 'active', 'to': 2} for rid in deleted_ids],
            *[{'field': f"account.{aid}.rawPrice", 'from': c['rawPriceBefore'], 'to': c['rawPrice']}
              for aid, c in acct_checks.items() if c['rawPriceBefore'] != c['rawPrice']],
            *[{'field': f"account.{aid}.installmentPrice", 'from': c['installmentPriceBefore'], 'to': c['installmentPrice']}
              for aid, c in acct_checks.items() if c['installmentPriceBefore'] != c['installmentPrice']],
        ],
        'warnings': (
            ['Soft-deleting plan and all non-refund linked records (status=2, syncStatus=0)']
            if del_recs else
            ['Soft-deleting plan only; linked historical records are preserved intact']
        ),
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {
            'includeRegularPlans': True,
            'regularId': target['id'],
            'installmentId': target['id'],
            'includeInstallmentRecords': True,
            **({'accountId': iaid} if iaid else {}),
        },
        'checkPlanDeleted': {'id': target['id'], 'status': 2, 'syncStatus': 0, 'modifyTp': now},
        'expectedKeptIds': kept_ids,
        'checkAccounts': acct_checks,
    }


def _plan_installment_archive(kind: str, options, ctx: dict) -> dict:
    plans = ctx.get('regularPlans') or []
    target = _resolve_plan(plans, options.target, is_installment=True, include_deleted=False)
    want_archived = (kind == 'installment-archive')
    if bool(target.get('isArchived')) == want_archived:
        raise IcostError('NO_CHANGES', f"Installment plan is already {'archived' if want_archived else 'unarchived'}")
    now = now_ms()
    expect = {
        'status': target.get('status'),
        'isInstallment': True,
        'isArchived': bool(target.get('isArchived')),
        'modifyTp': target.get('modifyTp'),
        'syncStatus': target.get('syncStatus'),
    }
    updates = {'isArchived': want_archived, 'modifyTp': now, 'syncStatus': 0}
    ops = [tx_update('PSRegularAccountingModel', target['id'], expect, updates)]
    payload = {'kind': kind, 'id': target['id'], 'isArchived': want_archived}
    return {
        'kind': kind,
        'targetId': target['id'],
        'target': {'type': 'installment', 'id': target['id']},
        'planHash': _plan_hash(payload),
        'before': {'id': target['id'], 'name': target.get('name'), 'isArchived': bool(target.get('isArchived'))},
        'after': {'id': target['id'], 'isArchived': want_archived, 'syncStatus': 0, 'modifyTp': now},
        'changes': [{'field': 'isArchived', 'from': bool(target.get('isArchived')), 'to': want_archived}],
        'warnings': [],
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'regularId': target['id']},
        'checkUpdates': {'id': target['id'], **updates},
    }


def _plan_installment_edit(options, ctx: dict) -> dict:
    plans = ctx.get('regularPlans') or []
    target = _resolve_plan(plans, options.target, is_installment=True, include_deleted=False)
    if target.get('originRecordId'):
        raise IcostError('INSTALLMENT_ORIGIN_RECORD_LINKED',
                         f"Plan {target['id']} is linked to originRecordId={target['originRecordId']}; offline edit is refused")
    if (target.get('installmentType') or 0) != 0:
        raise IcostError('UNSUPPORTED_INSTALLMENT_TYPE', 'Only expense installments (installmentType=0) can be edited offline')

    linked = _linked_records_for_plan(ctx, target['id'])
    to_soft_delete = [r for r in linked if r.get('type') != 5]
    _assert_linked_records_safe_to_delete(to_soft_delete)

    has_change = any(
        getattr(options, attr, None) not in (None, False, [])
        for attr in ('name', 'amount', 'periods', 'total_interest', 'per_interest', 'account', 'book',
                     'category', 'start_date', 'time', 'end_date', 'paid_periods', 'deduct', 'remainder',
                     'round_mode', 'fraction_digits', 'keep_integer_interest', 'debt_mode',
                     'interest_debt_mode', 'interest_occupies_limit', 'no_interest_occupies_limit',
                     'quota_recovered', 'clear_quota_recovered', 'claim', 'no_claim', 'no_count',
                     'count', 'no_budget', 'budget', 'note', 'tag', 'tags', 'clear_tags')
    )
    if not has_change:
        raise IcostError('NO_CHANGES', 'No installment fields specified to edit')

    old_book_id = target.get('bookId') or None
    books = active_books(ctx.get('books', []))
    if getattr(options, 'book', None) is not None:
        book = resolve_book_ref(books, options.book)
        eff_book_id = None if is_default_book(book) else book['id']
        cat_book_ids = {eff_book_id, '', None}
    elif old_book_id:
        book = resolve(books, old_book_id)
        eff_book_id = book['id']
        cat_book_ids = {book['id'], '', None}
    else:
        default_books = [b for b in books if b.get('isDefault')]
        book = default_books[0] if default_books else books[0]
        eff_book_id = None
        cat_book_ids = {book['id'], '', None}

    old_acct_id = target.get('installmentAccountId') or target.get('accountId')
    acct_sel = getattr(options, 'account', None) or old_acct_id
    if not acct_sel:
        raise IcostError('INVALID_ARGUMENTS', '--account is required when existing plan has no installmentAccountId')
    acct = _active_credit_account(ctx.get('accounts', []), acct_sel, eff_book_id)
    cur = acct.get('currency') or 'CNY'

    cat = _resolve_installment_category(
        ctx.get('categories', []),
        getattr(options, 'category', None),
        book_id=eff_book_id,
        preserve_id=target.get('categoryId'),
    )
    book_ref = {'id': eff_book_id}

    name = _validate_name(options.name if getattr(options, 'name', None) is not None else target.get('name'))
    periods = getattr(options, 'periods', None) if getattr(options, 'periods', None) is not None else int(target.get('maxCount') or 0)
    if not isinstance(periods, int) or isinstance(periods, bool) or periods < 1 or periods > MAX_INSTALLMENT_PERIODS:
        raise IcostError('INVALID_ARGUMENTS', f'--periods must be an integer 1..{MAX_INSTALLMENT_PERIODS}')

    if getattr(options, 'amount', None) is not None:
        _, principal_dec = fixed_amount(options.amount, cur)
    else:
        _, principal_dec = fixed_amount(str(target.get('price') or '0'), cur)

    if getattr(options, 'total_interest', None) is not None and getattr(options, 'per_interest', None) is not None:
        raise IcostError('INVALID_ARGUMENTS', 'Cannot combine --total-interest and --per-interest')
    if getattr(options, 'per_interest', None) is not None:
        _, per_i_dec = fixed_amount(options.per_interest, cur, allow_zero=True)
        interest_dec = per_i_dec * Decimal(periods)
    elif getattr(options, 'total_interest', None) is not None:
        _, interest_dec = fixed_amount(options.total_interest, cur, allow_zero=True)
    else:
        _, interest_dec = fixed_amount(str(target.get('totalInterest') or '0'), cur, allow_zero=True)

    paid_periods = getattr(options, 'paid_periods', None)
    if paid_periods is None:
        paid_periods = int(target.get('ungeneratedCount') or 0)
    deduct_type = DEDUCT_MAP[options.deduct] if getattr(options, 'deduct', None) is not None else int(target.get('deductType') or 0)
    remainder_type = REMAINDER_MAP[options.remainder] if getattr(options, 'remainder', None) is not None else int(target.get('remainderType') or 0)
    round_type = ROUND_MAP[options.round_mode] if getattr(options, 'round_mode', None) is not None else int(target.get('roundType') or 0)
    fraction_digits = getattr(options, 'fraction_digits', None)
    if fraction_digits is None:
        fraction_digits = int(target.get('installmentFractionDigits') if target.get('installmentFractionDigits') is not None else CURRENCY_DIGITS[cur])
    keep_int = bool(getattr(options, 'keep_integer_interest', False)) or (
        fraction_digits == 0 and int(target.get('interestFractionDigits') or 0) == 0 and getattr(options, 'fraction_digits', None) is None
    )
    debt_mode = DEBT_MODE_MAP[options.debt_mode] if getattr(options, 'debt_mode', None) is not None else int(target.get('incluedInDebtType') or 0)
    int_debt_mode = DEBT_MODE_MAP[options.interest_debt_mode] if getattr(options, 'interest_debt_mode', None) is not None else int(target.get('interestIncluedInDebtType') or 0)

    if getattr(options, 'interest_occupies_limit', False) and getattr(options, 'no_interest_occupies_limit', False):
        raise IcostError('INVALID_ARGUMENTS', 'Cannot combine --interest-occupies-limit and --no-interest-occupies-limit')
    if getattr(options, 'interest_occupies_limit', False):
        is_int_not_occupy = False
    elif getattr(options, 'no_interest_occupies_limit', False):
        is_int_not_occupy = True
    else:
        is_int_not_occupy = bool(target.get('isInterestNotOccupy'))

    if getattr(options, 'quota_recovered', None) and getattr(options, 'clear_quota_recovered', False):
        raise IcostError('INVALID_ARGUMENTS', 'Cannot combine --quota-recovered and --clear-quota-recovered')
    if getattr(options, 'clear_quota_recovered', False):
        quota_rec = None
    elif getattr(options, 'quota_recovered', None) is not None:
        quota_rec = options.quota_recovered
    else:
        quota_rec = target.get('quotaRecoveredAmount')

    if getattr(options, 'claim', False) and getattr(options, 'no_claim', False):
        raise IcostError('INVALID_ARGUMENTS', 'Cannot combine --claim and --no-claim')
    is_claim = True if getattr(options, 'claim', False) else (False if getattr(options, 'no_claim', False) else bool(target.get('isClaim')))
    if getattr(options, 'no_count', False) and getattr(options, 'count', False):
        raise IcostError('INVALID_ARGUMENTS', 'Cannot combine --no-count and --count')
    is_no_count = True if getattr(options, 'no_count', False) else (False if getattr(options, 'count', False) else bool(target.get('isNoCount')))
    if getattr(options, 'no_budget', False) and getattr(options, 'budget', False):
        raise IcostError('INVALID_ARGUMENTS', 'Cannot combine --no-budget and --budget')
    is_no_budget = True if getattr(options, 'no_budget', False) else (False if getattr(options, 'budget', False) else bool(target.get('isNoBudge')))

    if getattr(options, 'note', None) is not None:
        remark = _validate_note(options.note)
    else:
        remark = target.get('remark')

    if getattr(options, 'clear_tags', False):
        tag_keys = None
    elif getattr(options, 'tag', None) or getattr(options, 'tags', None):
        tag_keys = _resolve_tags(ctx, options)
    else:
        tag_keys = target.get('tagKeys')

    now = now_ms()
    if getattr(options, 'start_date', None) or getattr(options, 'time', None):
        old_dt = dt.datetime.fromtimestamp((target.get('installmentStartTp') or target.get('startTimestamp') or now) / 1000, TIMEZONE)
        sd_str = getattr(options, 'start_date', None) or old_dt.strftime('%Y-%m-%d')
        tm_str = getattr(options, 'time', None) or old_dt.strftime('%H:%M')
        start_dt, inst_start_tp = _parse_start_tp(sd_str, tm_str, now)
    else:
        inst_start_tp = float(target.get('installmentStartTp') or target.get('startTimestamp') or now)
        start_dt = dt.datetime.fromtimestamp(inst_start_tp / 1000, TIMEZONE)

    if getattr(options, 'end_date', None):
        ed = _parse_date(options.end_date)
        end_ts = round(dt.datetime(ed.year, ed.month, ed.day, 23, 59, 59, 0, tzinfo=TIMEZONE).timestamp() * 1000, 3)
    else:
        end_ts = float(target.get('endTimestamp') or DEFAULT_FAR_END_MS)

    existing_plan_pkeys = {p['id'] for p in plans if p.get('id')}
    existing_rec_pkeys = set(ctx.get('existingRecordPkeys') or [])
    orig_pkey = target.get('originalInstallmentPKey') or target['id']
    new_plan_pkey = _next_available_pkey('installment-plan-edit', {
        'old': target['id'], 'orig': orig_pkey, 'name': name, 'price': str(principal_dec),
        'interest': str(interest_dec), 'periods': periods, 'paid': paid_periods, 'start': inst_start_tp,
    }, existing_plan_pkeys)
    new_creation_pkey = _next_available_pkey('installment-creation-edit', {
        'plan': new_plan_pkey, 'account': acct['id'], 'start': inst_start_tp,
    }, existing_rec_pkeys)

    plan_fields, creation_fields, proj_plan = _build_plan_and_creation_payload(
        ctx=ctx, name=name, book=book_ref, cat=cat, acct=acct,
        principal_dec=principal_dec, interest_dec=interest_dec,
        max_count=periods, paid_periods=paid_periods,
        deduct_type=deduct_type, remainder_type=remainder_type, round_type=round_type,
        fraction_digits=fraction_digits, keep_integer_interest=keep_int,
        inclued_in_debt_type=debt_mode, interest_inclued_in_debt_type=int_debt_mode,
        is_interest_not_occupy=is_int_not_occupy, quota_recovered=quota_rec,
        is_claim=is_claim, is_no_count=is_no_count, is_no_budget=is_no_budget,
        tag_keys=tag_keys, remark=remark,
        start_dt=start_dt, installment_start_tp=inst_start_tp, end_ts=end_ts,
        now=now, plan_pkey=new_plan_pkey, original_pkey=orig_pkey, creation_pkey=new_creation_pkey,
    )

    ops = [
        tx_update('PSRegularAccountingModel', target['id'], {
            'status': target.get('status'),
            'isInstallment': True,
            'modifyTp': target.get('modifyTp'),
            'syncStatus': target.get('syncStatus'),
        }, {'status': 2, 'modifyTp': now, 'syncStatus': 0}),
    ]
    accounts_by_id = {a['id']: a for a in ctx.get('accounts', [])}
    delta_by_acct: dict[str, Decimal] = {}
    for r in to_soft_delete:
        ops.append(tx_update('ICRecordModel', r['id'], {
            'status': r.get('status'),
            'syncStatus': r.get('syncStatus'),
            'modifyTp': r.get('modifyTp'),
        }, {'status': 2, 'modifyTp': now, 'syncStatus': 0}))
        for aid in {x for x in (r.get('accountId'), r.get('fromAccountId'), r.get('toAccountId')) if x}:
            anchor = account_latest_anchor(ctx, aid)
            if is_after_anchor(r.get('timestamp') or 0, r['id'], anchor):
                d = _record_balance_delta(r, aid)
                if d != 0:
                    delta_by_acct[aid] = delta_by_acct.get(aid, Decimal(0)) - d

    new_anchor = account_latest_anchor(ctx, acct['id'])
    if not creation_fields['isNotCountAsset'] and is_after_anchor(creation_fields['timestamp'], new_creation_pkey, new_anchor):
        delta_by_acct[acct['id']] = delta_by_acct.get(acct['id'], Decimal(0)) - Decimal(creation_fields['price'])

    sim_plans = [({**p, 'status': 2} if p['id'] == target['id'] else p) for p in plans] + [proj_plan]
    inst_price_by_acct: dict[str, str] = {}
    for aid in {x for x in (old_acct_id, acct['id']) if x and x in accounts_by_id}:
        inst_price_by_acct[aid] = compute_account_installment_price(sim_plans, aid)

    acct_ops, acct_checks = _account_tx_updates(ctx, accounts_by_id, delta_by_acct, inst_price_by_acct, now=now)
    ops.extend([
        tx_create('PSRegularAccountingModel', new_plan_pkey, plan_fields),
        tx_create('ICRecordModel', new_creation_pkey, creation_fields),
        *acct_ops,
    ])

    deleted_ids = [r['id'] for r in to_soft_delete]
    payload = {
        'kind': 'installment-edit', 'oldId': target['id'], 'newId': new_plan_pkey,
        'creationId': new_creation_pkey, 'deletedRecordIds': sorted(deleted_ids),
        'price': plan_fields['price'], 'totalInterest': plan_fields['totalInterest'],
        'periods': periods, 'paid': paid_periods,
    }
    return {
        'kind': 'installment-edit',
        'targetId': new_plan_pkey,
        'target': {'type': 'installment', 'id': new_plan_pkey},
        'planHash': _plan_hash(payload),
        'before': {
            'id': target['id'], 'name': target.get('name'),
            'price': target.get('price'), 'totalInterest': target.get('totalInterest'),
            'maxCount': target.get('maxCount'), 'handledCount': target.get('handledCount'),
            'deletedOldRecordIds': deleted_ids,
        },
        'after': {
            'id': new_plan_pkey, 'replacedPlanId': target['id'],
            'originalInstallmentPKey': orig_pkey,
            'name': name, 'accountId': acct['id'], 'account': acct.get('title'),
            'totalPrincipal': plan_fields['price'], 'totalInterest': plan_fields['totalInterest'],
            'maxCount': periods, 'handledCount': paid_periods,
            'installmentPrices': plan_fields['installmentPrices'].split(';'),
            'interestPrices': plan_fields['interestPrices'].split(';') if plan_fields['interestPrices'] else [],
            'creationRecordId': new_creation_pkey,
            'creationRecordAmount': creation_fields['price'],
            'accountImpacts': acct_checks,
        },
        'changes': [
            {'field': f"PSRegularAccountingModel.{target['id']}.status", 'from': target.get('status'), 'to': 2},
            {'field': 'PSRegularAccountingModel(new)', 'from': None, 'to': new_plan_pkey},
            {'field': 'ICRecordModel(creation)', 'from': None, 'to': new_creation_pkey},
            *[{'field': f"ICRecordModel.{rid}.status", 'from': 'active', 'to': 2} for rid in deleted_ids],
            *[{'field': f"account.{aid}.rawPrice", 'from': c['rawPriceBefore'], 'to': c['rawPrice']}
              for aid, c in acct_checks.items() if c['rawPriceBefore'] != c['rawPrice']],
            *[{'field': f"account.{aid}.installmentPrice", 'from': c['installmentPriceBefore'], 'to': c['installmentPrice']}
              for aid, c in acct_checks.items() if c['installmentPriceBefore'] != c['installmentPrice']],
        ],
        'warnings': [
            'Follows ICInstallmentEditViewController.saveInstallmentAction: replaces plan with new pKey sharing originalInstallmentPkey and regenerates periods from start',
        ],
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {
            'includeRegularPlans': True,
            'regularId': new_plan_pkey,
            'includeInstallmentRecords': True,
            'accountId': acct['id'],
        },
        'oldPlanId': target['id'],
        'deletedOldIds': deleted_ids,
        'checkPlan': {
            'id': new_plan_pkey, 'name': name, 'isInstallment': True, 'installmentType': 0,
            'price': plan_fields['price'], 'totalInterest': plan_fields['totalInterest'],
            'maxCount': periods, 'handledCount': paid_periods, 'ungeneratedCount': paid_periods,
            'installmentPrices': plan_fields['installmentPrices'],
            'interestPrices': plan_fields['interestPrices'],
            'installmentAccountId': acct['id'], 'originalInstallmentPKey': orig_pkey,
            'status': 0, 'syncStatus': 0,
        },
        'checkCreationRecord': {
            'id': new_creation_pkey, 'type': 3, 'transferType': 6, 'status': 1, 'syncStatus': 0,
            'amount': creation_fields['price'], 'fromAccountId': acct['id'],
            'installmentPKey': new_plan_pkey, 'originalInstallmentPKey': orig_pkey,
            'isNotCountAsset': creation_fields['isNotCountAsset'],
        },
        'checkAccounts': acct_checks,
    }


def plan(kind, options, ctx: dict) -> dict:
    if kind == 'installment-create':
        return _plan_installment_create(options, ctx)
    if kind == 'installment-edit':
        return _plan_installment_edit(options, ctx)
    if kind == 'installment-delete':
        return _plan_installment_delete(options, ctx)
    if kind in ('installment-archive', 'installment-unarchive'):
        return _plan_installment_archive(kind, options, ctx)
    raise IcostError('INVALID_ARGUMENTS', f'Unsupported installment write kind: {kind}')


def _check_accounts(check_accounts: dict, rb_data: dict, diffs: list[dict]):
    accounts_by_id = {a['id']: a for a in (rb_data.get('accounts') or [])}
    for aid, exp in (check_accounts or {}).items():
        got = accounts_by_id.get(aid)
        if not got:
            diffs.append({'field': f'account.{aid}', 'expected': 'present', 'actual': None})
            continue
        if got.get('rawPrice') != exp.get('rawPrice'):
            diffs.append({'field': f'account.{aid}.rawPrice', 'expected': exp.get('rawPrice'), 'actual': got.get('rawPrice')})
        if (got.get('installmentPrice') or None) != (exp.get('installmentPrice') or None):
            diffs.append({'field': f'account.{aid}.installmentPrice',
                          'expected': exp.get('installmentPrice'), 'actual': got.get('installmentPrice')})


def verify(plan_data: dict, rb_data: dict):
    kind = plan_data['kind']
    got = rb_data.get('regularPlan')
    diffs: list[dict] = []
    if not got:
        diffs.append({'field': 'regularPlan', 'expected': plan_data['targetId'], 'actual': None})
        return False, {'regularPlan': None}, diffs

    if kind in ('installment-archive', 'installment-unarchive'):
        for k, ev in plan_data['checkUpdates'].items():
            gv = got.get(k)
            eq = (float(ev) == float(gv)) if (isinstance(ev, float) or isinstance(gv, float)) and isinstance(ev, (int, float)) and isinstance(gv, (int, float)) else (ev == gv)
            if not eq:
                diffs.append({'field': k, 'expected': ev, 'actual': gv})
        return not diffs, {'regularPlan': got}, diffs

    if kind == 'installment-delete':
        for k, ev in plan_data['checkPlanDeleted'].items():
            gv = got.get(k)
            eq = (float(ev) == float(gv)) if (isinstance(ev, float) or isinstance(gv, float)) and isinstance(ev, (int, float)) and isinstance(gv, (int, float)) else (ev == gv)
            if not eq:
                diffs.append({'field': k, 'expected': ev, 'actual': gv})
        inst_recs = rb_data.get('installmentRecords') or []
        got_ids = sorted(r['id'] for r in inst_recs if r.get('status') in (0, 1))
        exp_kept = sorted(plan_data.get('expectedKeptIds') or [])
        if got_ids != exp_kept:
            diffs.append({'field': 'installmentRecords', 'expected': exp_kept, 'actual': got_ids})
        _check_accounts(plan_data.get('checkAccounts') or {}, rb_data, diffs)
        return not diffs, {'regularPlan': got, 'installmentRecords': inst_recs}, diffs

    # installment-create / installment-edit
    for k, ev in plan_data['checkPlan'].items():
        gv = got.get(k)
        eq = (float(ev) == float(gv)) if (isinstance(ev, float) or isinstance(gv, float)) and isinstance(ev, (int, float)) and isinstance(gv, (int, float)) else (ev == gv)
        if not eq:
            diffs.append({'field': k, 'expected': ev, 'actual': gv})

    inst_recs = rb_data.get('installmentRecords') or []
    cre = plan_data['checkCreationRecord']
    cre_row = next((r for r in inst_recs if r.get('id') == cre['id']), None)
    if not cre_row:
        diffs.append({'field': 'creationRecord', 'expected': cre['id'], 'actual': None})
    else:
        fc = cre_row.get('financialContext') or {}
        checks = {
            'type': (cre['type'], cre_row.get('type')),
            'transferType': (cre['transferType'], fc.get('transferType')),
            'status': (cre['status'], cre_row.get('status')),
            'syncStatus': (cre['syncStatus'], cre_row.get('syncStatus')),
            'amount': (cre['amount'], cre_row.get('amount')),
            'fromAccountId': (cre['fromAccountId'], cre_row.get('fromAccountId')),
            'installmentPKey': (cre['installmentPKey'], fc.get('installmentPKey')),
            'originalInstallmentPKey': (cre['originalInstallmentPKey'], fc.get('originalInstallmentPKey')),
            'isNotCountAsset': (cre['isNotCountAsset'], fc.get('isNotCountAsset')),
        }
        for fname, (ev, gv) in checks.items():
            if ev != gv:
                diffs.append({'field': f'creationRecord.{fname}', 'expected': ev, 'actual': gv})

    if kind == 'installment-edit':
        all_plans = {p['id']: p for p in (rb_data.get('regularPlans') or [])}
        old_row = all_plans.get(plan_data['oldPlanId'])
        if not old_row or old_row.get('status') != 2:
            diffs.append({'field': f"oldPlan.{plan_data['oldPlanId']}.status", 'expected': 2,
                          'actual': old_row.get('status') if old_row else None})
        active_ids = {r['id'] for r in inst_recs if r.get('status') in (0, 1)}
        still_alive = [rid for rid in (plan_data.get('deletedOldIds') or []) if rid in active_ids]
        if still_alive:
            diffs.append({'field': 'deletedOldRecords', 'expected': [], 'actual': still_alive})

    _check_accounts(plan_data.get('checkAccounts') or {}, rb_data, diffs)
    return not diffs, {'regularPlan': got, 'creationRecord': cre_row, 'installmentRecords': inst_recs}, diffs
