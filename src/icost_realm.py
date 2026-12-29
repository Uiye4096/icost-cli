"""Full-auto safe Realm writes for iCost 4.7.x / 4.8.x (format 23, schema 25101000101 / 26081900101).

Four guarded capabilities:
  * record-edit      edit a plain type 0/1 record (amount / category / note / date / time /
                     book / account / currency / cross-currency --rate)
  * record-delete    soft delete (status=2, syncStatus=0, modifyTp=now)
  * account-rename   rename an account (accountName/modifyTp/syncStatus, optional
                     same-value record price touch as a UI cache refresh trigger)
  * account-balance-adjust  create a native type=2 balance anchor (assetUpdateType=0)
                     and update the derived account price in the same transaction

Every write defaults to dry-run.  `--confirm` re-captures a fresh snapshot under the
operation lock, checks the optimistic lock and the plan hash, backs up the whole iCost
Data directory with a SHA-256 manifest, requires iCost to be closed (or quits it via
--quit-app / --restart-app), then runs bin/icost-realm-writer (Realm Core 13.22.0
Object Store C API, disable_format_upgrade=true, format 23 + schema asserted before and
after) and verifies the result with a brand-new snapshot.

Policy boundary (validated, see README / CLI_CONTRACT):
  * only plain type 0/1 records without claim/refund/installment/combination/auto links;
  * type 2/3/4 records and linked records are refused;
  * cross-currency records keep a real-ledger rates snapshot built from an explicit
    --rate (1 record unit = N account-currency units) or the newest CNY defaultRates
    in the same snapshot; conversion is previewed with ROUND_HALF_EVEN minor units
    (verified live: 0.01 USD @ CNY->USD 2 -> 0.00 CNY, 0.03 -> 0.02, 0.05 -> 0.02);
  * balance-adjust is limited to currencies with an observed iCost remark symbol
    (CNY, USD, HKD) and rejects future-dated records for the account.
"""
from __future__ import annotations

import base64
import datetime as dt
from decimal import Decimal, InvalidOperation, localcontext
import fcntl
import hashlib
import importlib
import json
import math
import os
from decimal import ROUND_HALF_EVEN
from pathlib import Path
import re
import shutil
import stat
import subprocess
import time
import uuid

from icost_currencies import CURRENCY_DIGITS, currency_code
from icost_reader import (IcostError, LIVE_REALM, SUPPORTED_SCHEMAS, SUPPORTED_SCHEMA_TEXT,
                          capture as _raw_capture, digest as _digest)
from icost_requests import (TEST_ID, TEST_NAME, TIMEZONE, active_books, active_categories,
                            amount_text, canonical, categories_for_book, date_epoch,
                            foreground_env, is_default_book, is_default_book_id,
                            resolve, resolve_book_ref, same_book_id, synthetic_default_book)

ROOT = Path(__file__).resolve().parent.parent
WRITER_PATH = ROOT / 'bin' / 'icost-realm-writer'
EXPECTED_FORMAT = 23
EXPECTED_SCHEMAS = tuple(SUPPORTED_SCHEMAS)
EXPECTED_SCHEMA = EXPECTED_SCHEMAS[-1]
APP_PROCESS = '/Applications/iCost.app/Contents/MacOS/iCost'
APP_BUNDLE = 'com.gostraight.smallAccountBook'
BACKUP_APPDATA_RELATIVE = Path('Library/Application Support/default.realm')

# Realm schema property kinds for every field the writer may set or lock.  Python JSON
# parsing cannot distinguish 12 from 12.0, so flags are typed from this table instead of
# from the Python runtime type.
RECORD_FIELD_TYPES = {
    'pKey': 'string', 'modifyTp': 'double', 'syncStatus': 'int', 'status': 'int',
    'timestamp': 'double', 'typeIconName': 'string', 'typeIconTitle': 'string', 'type': 'int',
    'price': 'string', 'typePkey': 'string', 'remark': 'string', 'mutipleBookPkey': 'string',
    'accountID': 'string', 'fromAccountID': 'string', 'toAccountID': 'string',
    'claimStatusType': 'int', 'claimId': 'string', 'isCustomClaim': 'bool',
    'realClaimPrice': 'string', 'refundPrice': 'string', 'refundRelatedPkey': 'string',
    'transferType': 'int', 'feePrice': 'string', 'feeRelatedPkey': 'string', 'feeInAssetPkey': 'string',
    'discountPrice': 'string', 'discountRelatedPkey': 'string', 'discountInAssetPkey': 'string',
    'autoAccountKey': 'string', 'isAutoRecord': 'bool', 'isNoCountBudget': 'bool',
    'isNotCountOutcome': 'bool', 'currency': 'string', 'rates': 'string', 'images': 'data',
    'imageKeys': 'string', 'totalInstallmentCount': 'int', 'currentInstallmentIndex': 'int',
    'installmentPKey': 'string', 'originalInstallmentPKey': 'string', 'isOriginInstallment': 'bool',
    'isNotCountAsset': 'bool', 'locationName': 'string', 'locationInfo': 'string',
    'locationShortName': 'string', 'tagKeys': 'string', 'refundStatusType': 'int',
    'refundRemark': 'string', 'claimRemark': 'string', 'assetUpdateType': 'int',
    'combinationFlag': 'int', 'combinationRelatedPkey': 'string', 'extraPrice': 'string',
}
ASSET_FIELD_TYPES = {
    'accountName': 'string', 'price': 'string', 'currency': 'string', 'status': 'int',
    'isArchieve': 'bool', 'isHidden': 'bool', 'noUsedToRecord': 'bool', 'accountType': 'int',
    'depositType': 'int', 'preferBookKey': 'string', 'modifyTp': 'double', 'syncStatus': 'int',
    'timestamp': 'double', 'classifyName': 'string', 'iconColorHex': 'string', 'groupId': 'string',
    'debtLimit': 'string', 'remark': 'string', 'customIconUrl': 'string', 'repaymentDate': 'string',
    'billDate': 'string', 'noInterestDateNumber': 'int', 'isNoCount': 'bool', 'isHiddenCount': 'bool',
    'shouldAlarm': 'bool', 'alarmTime': 'double', 'extraDays': 'int', 'isCountBillDate': 'bool',
    'installmentPrice': 'string', 'loanType': 'int', 'rateString': 'string', 'loanPrice': 'string',
    'loanInterestPrice': 'string', 'loanTotalPrice': 'string', 'loanCount': 'int',
    'loanHandledCount': 'int', 'loanPerMonthPrices': 'string', 'loanPerMonthInterestPrices': 'string',
    'loanPerMonthPrinciplePrices': 'string', 'loanStartTp': 'double', 'loanPerMonthRates': 'string',
    'loanCustomPricesJson': 'string', 'lovePaymentType': 'int', 'relation': 'int',
    'borrowStartTp': 'double', 'borrowEndTp': 'double',
}
TAG_FIELD_TYPES = {
    'pKey': 'string', 'modifyTp': 'double', 'syncStatus': 'int', 'status': 'int', 'timestamp': 'double',
    'title': 'string', 'index': 'int', 'groupId': 'string', 'colorhex': 'string', 'isArchived': 'bool',
}
TAG_GROUP_FIELD_TYPES = {
    'pKey': 'string', 'modifyTp': 'double', 'syncStatus': 'int', 'status': 'int', 'timestamp': 'double',
    'title': 'string', 'index': 'int', 'isArchived': 'bool',
}
CATEGORY_FIELD_TYPES = {
    'pKey': 'string', 'modifyTp': 'double', 'syncStatus': 'int', 'status': 'int', 'timestamp': 'double',
    'index': 'int', 'type': 'int', 'title': 'string', 'imageName': 'string', 'bookId': 'string',
    'iconColorHex': 'string', 'iconStyle': 'int', 'customIconUrl': 'string', 'level': 'int',
    'releatedTypePkey': 'string', 'isDefault': 'int', 'isDeleted': 'bool', 'isArchived': 'bool',
}
ASSET_SORT_FIELD_TYPES = {
    'pKey': 'string', 'modifyTp': 'double', 'syncStatus': 'int', 'status': 'int', 'timestamp': 'double',
    'accountIDs': 'binary', 'bookAccountIDsJson': 'string', 'modelType': 'int',
}
SAVING_FIELD_TYPES = {
    'pKey': 'string', 'modifyTp': 'double', 'syncStatus': 'int', 'status': 'int', 'timestamp': 'double',
    'planName': 'string', 'iconName': 'string', 'iconColorHex': 'string', 'iconStyle': 'int',
    'planType': 'int', 'startTp': 'double', 'endTp': 'double', 'cycleType': 'int',
    'depositPrice': 'string', 'currency': 'string', 'continuousTime': 'string', 'targetPrice': 'string',
    'savedPrice': 'string', 'enableTransfer': 'bool', 'startPrice': 'string', 'deltaPrice': 'string',
    'relatedJson': 'string', 'clickjs': 'string', 'isArchived': 'bool',
}
BUDGET_FIELD_TYPES = {
    'pKey': 'string', 'modifyTp': 'double', 'syncStatus': 'int', 'status': 'int', 'timestamp': 'double',
    'budgetType': 'int', 'year': 'int', 'month': 'int', 'yearForWeekOfYear': 'int', 'weekOfYear': 'int',
    'budget': 'string', 'isDefault': 'bool', 'mutipleBookPkey': 'string',
    'categoryBudgets': 'string', 'noCountCategory': 'string',
}
BOOK_FIELD_TYPES = {
    'pKey': 'string', 'modifyTp': 'double', 'syncStatus': 'int', 'status': 'int', 'timestamp': 'double',
    'type': 'int', 'title': 'string', 'iconName': 'string', 'iconColorHex': 'string',
    'customIconUrl': 'string', 'iconStyle': 'int', 'currency': 'string',
    'isDefault': 'bool', 'isArchived': 'bool',
}
REGULAR_FIELD_TYPES = {
    'pKey': 'string', 'modifyTp': 'double', 'syncStatus': 'int', 'status': 'int', 'timestamp': 'double',
    'templateId': 'string', 'name': 'string', 'repeatType': 'int', 'startTimestamp': 'double',
    'endTimestamp': 'double', 'repeatDays': 'binary', 'symbol': 'string', 'workingTp': 'double',
    'price': 'string', 'accountID': 'string', 'currency': 'string', 'mutipleBookPkey': 'string',
    'typePkey': 'string', 'remark': 'string', 'typeIconTitle': 'string', 'toAccountID': 'string',
    'typeIconName': 'string', 'feePrice': 'string', 'feeAccountID': 'string', 'discountPrice': 'string',
    'discountAccountID': 'string', 'isClaim': 'bool', 'isNoCount': 'bool', 'isNoBudge': 'bool',
    'isArchived': 'bool', 'isPaused': 'bool', 'type': 'int', 'recordType': 'int', 'interval': 'int',
    'maxCount': 'int', 'handledCount': 'int', 'isInstallment': 'bool', 'installmentType': 'int',
    'totalInterest': 'string', 'deductType': 'int', 'remainderType': 'int', 'roundType': 'int',
    'isInterestNotOccupy': 'bool', 'installmentFractionDigits': 'int', 'quotaRecoveredAmount': 'string',
    'incluedInDebtType': 'int', 'interestIncluedInDebtType': 'int', 'installmentPrices': 'string',
    'interestPrices': 'string', 'installmentStartTp': 'double', 'installmentAccountId': 'string',
    'originRecordId': 'string', 'originalInstallmentPkey': 'string', 'tagKeys': 'string',
    'ungeneratedCount': 'int', 'interestFractionDigits': 'int',
}
TEMPLATE_FIELD_TYPES = {
    'pKey': 'string', 'modifyTp': 'double', 'syncStatus': 'int', 'status': 'int', 'timestamp': 'double',
    'type': 'int', 'sourceType': 'int', 'templateName': 'string', 'price': 'string',
    'typeIconName': 'string', 'typeIconTitle': 'string', 'typePkey': 'string', 'remark': 'string',
    'currency': 'string', 'feePrice': 'string', 'discountPrice': 'string', 'mutipleBookPkey': 'string',
    'accountID': 'string', 'fromAccountID': 'string', 'toAccountID': 'string',
    'recordArchivedString': 'string', 'canClaim': 'bool', 'index': 'int', 'isHidden': 'bool',
}
TX_FIELD_TYPES = {
    'ICRecordModel': RECORD_FIELD_TYPES,
    'ICAssetModel': ASSET_FIELD_TYPES,
    'ICRecordTypeModelV2': CATEGORY_FIELD_TYPES,
    'ICRecordTagModel': TAG_FIELD_TYPES,
    'ICRecordTagGroupModel': TAG_GROUP_FIELD_TYPES,
    'ICAssetSortModel': ASSET_SORT_FIELD_TYPES,
    'ICSavingRecordModel': SAVING_FIELD_TYPES,
    'ICBudgetModel': BUDGET_FIELD_TYPES,
    'ICMutipleBookModel': BOOK_FIELD_TYPES,
    'PSRegularAccountingModel': REGULAR_FIELD_TYPES,
    'ICTempleteModel': TEMPLATE_FIELD_TYPES,
}

# App-observed currency symbols for the generated `Adjust the amount to ...` remark.
# Only currencies seen in the real type=2 history are enabled for balance-adjust.
REMARK_SYMBOLS = {'CNY': '¥', 'USD': '$', 'HKD': 'HK$'}

MARKER_RE = re.compile(r'^(icost-cli:[A-Za-z0-9_-]{1,64})(?:\n|$)')
STRIP_MARKER_RE = re.compile(r'^icost-cli:[^\n\r]+(?:\r?\n|$)')

# Fields that mark a record as linked / complex rather than a plain type 0/1 record.
# Note: claimId on standalone cancelled_like type=0 (claimStatusType=0) expenses is
# evaluated separately in ensure_simple_record() so historical cancelled claims can be edited safely.
LINKED_CONTEXT_FIELDS = (
    'refundRelatedPkey', 'feeRelatedPkey', 'discountRelatedPkey',
    'installmentPKey', 'originalInstallmentPKey', 'combinationRelatedPkey',
    'autoAccountKey', 'extraPrice',
)
LINKED_CONTEXT_ENUMS = ('claimStatusType', 'refundStatusType', 'transferType', 'combinationFlag',
                        'totalInstallmentCount', 'currentInstallmentIndex')
LINKED_CONTEXT_BOOLS = ('isCustomClaim', 'isOriginInstallment', 'isAutoRecord', 'isNotCountAsset')


# --------------------------------------------------------------------------- helpers

def realm_source() -> Path:
    """Live iCost Realm path; ICOST_REALM_PATH is a local rehearsal/test-only override."""
    override = os.environ.get('ICOST_REALM_PATH')
    return Path(override) if override else LIVE_REALM


def is_live_realm(path: Path) -> bool:
    try:
        return path.resolve(strict=False) == LIVE_REALM.resolve(strict=False)
    except OSError:
        return False


def data_directory(realm_path: Path) -> Path:
    """Container Data directory for a Realm at Data/Library/Application Support/default.realm."""
    return realm_path.parents[2]


def writer_path() -> Path:
    override = os.environ.get('ICOST_REALM_WRITER')
    return Path(override) if override else WRITER_PATH


def sha256_file(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def now_ms() -> float:
    return round(time.time() * 1000, 3)


def new_pkey() -> str:
    return str(uuid.uuid4()).upper()


def _plan_hash(payload: dict) -> str:
    return hashlib.sha256(canonical(payload).encode('utf-8')).hexdigest()


def _private_state(directory: Path):
    if directory.is_symlink():
        raise IcostError('UNSAFE_STATE_PATH', 'State directory cannot be a symbolic link')
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    if directory.stat().st_uid != os.getuid():
        raise IcostError('UNSAFE_STATE_PATH', 'State directory must belong to the current user')
    directory.chmod(0o700)


def _validate_state_file(info):
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        raise IcostError('UNSAFE_STATE_PATH', 'State files must be single-link regular files owned by the current user')


class write_lock:
    """Mutual exclusion with official-URL submissions (same operations.lock file)."""

    def __init__(self, directory: Path):
        self.directory = directory
        self.descriptor = None

    def __enter__(self):
        _private_state(self.directory)
        path = self.directory / 'operations.lock'
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            _validate_state_file(os.fstat(descriptor))
            os.fchmod(descriptor, 0o600)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise IcostError('OPERATION_BUSY', 'Another submission or Realm write holds the local operation lock') from error
        except Exception:
            os.close(descriptor)
            raise
        self.descriptor = descriptor
        return self

    def __exit__(self, *_):
        if self.descriptor is not None:
            try:
                fcntl.flock(self.descriptor, fcntl.LOCK_UN)
            finally:
                os.close(self.descriptor)
                self.descriptor = None
        return False


def app_running() -> bool:
    try:
        result = subprocess.run(['pgrep', '-f', APP_PROCESS], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        # Fail closed: if process state cannot be checked, treat the App as running.
        return True
    return result.returncode == 0


def quit_app(timeout: float = 20.0):
    try:
        subprocess.run(['osascript', '-e', 'tell application "iCost" to quit'],
                       capture_output=True, text=True, timeout=15, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise IcostError('APP_QUIT_FAILED', f'Could not request iCost to quit gracefully: {error}') from error
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not app_running():
            return
        time.sleep(0.25)
    raise IcostError('APP_QUIT_FAILED', 'iCost did not exit after the graceful quit request; stop it manually and retry')


def launch_app(*, background=None):
    if background is None:
        background = not foreground_env()
    arguments = ['/usr/bin/open']
    if background:
        arguments.extend(['-g', '-j'])
    arguments.extend(['-b', APP_BUNDLE])
    try:
        subprocess.run(arguments, capture_output=True, text=True, timeout=20, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise IcostError('APP_LAUNCH_FAILED', f'Could not relaunch iCost: {error}') from error


# --------------------------------------------------------------------------- values

def fixed_amount(value: str, currency: str, *, allow_zero: bool = False,
                 allow_negative: bool = False):
    """Validate a decimal amount at exact ISO minor units; return (normalised_text, Decimal)."""
    code = currency_code(currency)
    digits = CURRENCY_DIGITS[code]
    if not isinstance(value, str):
        raise IcostError('INVALID_AMOUNT', 'Amount must be decimal text')
    text = value.strip()
    if len(text) > 60 or not re.fullmatch(r'-?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)', text):
        raise IcostError('INVALID_AMOUNT', 'Amount must be plain decimal text without exponents or separators')
    amount = Decimal(text)
    if not amount.is_finite():
        raise IcostError('INVALID_AMOUNT', 'Amount must be finite')
    if amount < 0 and not allow_negative:
        raise IcostError('INVALID_AMOUNT', 'Amount must not be negative')
    if amount == 0 and not allow_zero:
        raise IcostError('INVALID_AMOUNT', 'Amount must be positive')
    with localcontext() as context:
        context.prec = max(28, len(amount.as_tuple().digits) + digits + 1)
        exact = amount.quantize(Decimal(1).scaleb(-digits))
        if exact != amount:
            raise IcostError('INVALID_AMOUNT', f'{code} requires an exact amount at {digits} fractional digits; rounding is not allowed')
        if exact == 0:
            # Drop the negative-zero sign so "-0"/"-0.00" formats as positive zero.
            exact = Decimal(0).quantize(Decimal(1).scaleb(-digits))
    text_out = format(exact, 'f')
    if '.' in text_out:
        text_out = text_out.rstrip('0').rstrip('.')
    if text_out in ('', '-0'):
        text_out = '0'
    return text_out, exact


def _marker_prefix(remark):
    if not remark:
        return None
    match = MARKER_RE.match(remark)
    return match.group(1) if match else None


def _strip_marker_prefix(remark):
    if not remark:
        return ''
    match = STRIP_MARKER_RE.match(remark)
    return remark[match.end():] if match else remark


def _local_time(timestamp_ms):
    return dt.datetime.fromtimestamp(timestamp_ms / 1000, TIMEZONE)


def _parse_date(value):
    if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value or ''):
        raise IcostError('INVALID_DATE', 'Expected a valid YYYY-MM-DD date')
    try:
        return dt.date.fromisoformat(value)
    except ValueError as error:
        raise IcostError('INVALID_DATE', 'Expected a valid YYYY-MM-DD date') from error


def _parse_time(value):
    if not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', value or ''):
        raise IcostError('INVALID_TIME', 'Expected HH:mm')
    hour, minute = (int(part) for part in value.split(':'))
    return hour, minute


def _decimal_or_none(text):
    if text is None or text == '':
        return None
    try:
        value = Decimal(str(text))
    except (InvalidOperation, TypeError):
        return None
    return value if value.is_finite() else None


RATE_MIN = Decimal('0.000000001')
RATE_MAX = Decimal('1000000000')
RATE_PRECISION = 17
RATE_STALE_DAYS = 30
RATE_PLAIN_RE = re.compile(r'(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)')


def _parse_rate_input(value):
    """Parse --rate: 1 unit of record currency = NUM units of reference currency."""
    if not isinstance(value, str):
        raise IcostError('INVALID_RATE', '--rate must be plain positive decimal text')
    text = value.strip()
    if len(text) > 60 or not RATE_PLAIN_RE.fullmatch(text):
        raise IcostError('INVALID_RATE', '--rate must be a plain positive decimal such as 7.05; '
                                         'exponents, signs, NaN/Infinity and separators are not allowed')
    try:
        amount = Decimal(text)
    except InvalidOperation as error:
        raise IcostError('INVALID_RATE', '--rate is not a valid decimal') from error
    if not amount.is_finite() or amount <= 0:
        raise IcostError('INVALID_RATE', '--rate must be a finite number greater than zero')
    if amount < RATE_MIN or amount > RATE_MAX:
        raise IcostError('INVALID_RATE', '--rate is outside the supported range 0.000000001..1000000000')
    return amount


def _rate_applicable(record_currency, account_currency):
    """True when the record currency needs conversion against the account (or CNY when unbound)."""
    if account_currency is not None:
        return record_currency != account_currency
    return record_currency != 'CNY'


def _currency_table_rate(currency_rates, code):
    if not isinstance(currency_rates, dict) or currency_rates.get('base') not in (None, 'CNY'):
        raise IcostError('UNSUPPORTED_CURRENCY', 'CNY currency table is unavailable; pass --rate or clear the account')
    rates = currency_rates.get('rates')
    if not isinstance(rates, dict):
        raise IcostError('UNSUPPORTED_CURRENCY', 'CNY default rates are unavailable; pass --rate or clear the account')
    raw = rates.get(code.lower())
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise IcostError('UNSUPPORTED_CURRENCY', f'No usable CNY default rate for {code}; pass --rate or clear the account')
    value = Decimal(repr(float(raw)))
    if not value.is_finite() or value < RATE_MIN or value > RATE_MAX:
        raise IcostError('UNSUPPORTED_CURRENCY', f'No usable CNY default rate for {code}; pass --rate or clear the account')
    return value


def _currency_table_soft_rate(currency_rates, code):
    if code == 'CNY':
        return Decimal(1)
    try:
        return _currency_table_rate(currency_rates, code)
    except IcostError:
        return None


def _currency_table_meta(currency_rates, now=None):
    if not isinstance(currency_rates, dict) or not isinstance(currency_rates.get('rates'), dict):
        return None
    timestamp = currency_rates.get('sourceTimestamp')
    meta = {'base': currency_rates.get('base') or 'CNY', 'sourceModelId': currency_rates.get('sourceModelId'),
            'sourceTimestamp': timestamp, 'sourceTimestampIso': None, 'ageDays': None, 'stale': None}
    if isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool) and timestamp > 0:
        try:
            moment = dt.datetime.fromtimestamp(timestamp / 1000, dt.timezone.utc)
            meta['sourceTimestampIso'] = moment.isoformat()
            age_days = int(((now if now is not None else now_ms()) - timestamp) // 86400000)
            meta['ageDays'] = age_days
            meta['stale'] = age_days > RATE_STALE_DAYS
        except (OverflowError, OSError, ValueError):
            pass
    return meta


def _format_rate_number(value: Decimal) -> str:
    """Format a rate as a compact JSON number that round-trips through IEEE-754 doubles."""
    with localcontext() as context:
        context.prec = RATE_PRECISION
        rounded = +value
    number = float(rounded)
    if not math.isfinite(number) or number <= 0:
        raise IcostError('INVALID_RATE', 'Rate is not representable as a positive finite number')
    text = repr(number)
    if 'e' in text or 'E' in text:
        text = format(Decimal(text), 'f')
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    if text in ('', '-0'):
        return '0'
    return text


def _format_money_text(value: Decimal, digits: int) -> str:
    with localcontext() as context:
        context.prec = max(28, len(value.as_tuple().digits) + digits + 2)
        rounded = value.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_EVEN)
        if rounded == 0:
            rounded = Decimal(0).quantize(Decimal(1).scaleb(-digits))
    text = format(rounded, 'f')
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    return text or '0'


def _rates_json(entries):
    parts = []
    for base, inner in entries.items():
        items = ','.join(f'"{code}":{_format_rate_number(value)}' for code, value in inner.items())
        parts.append(f'"{base}":{{{items}}}')
    return '{' + ','.join(parts) + '}'


def _build_cross_currency_rates(record_currency, account_currency, currency_rates, explicit_rate=None, now=None):
    """Build the iCost ICCRecordModel.rates snapshot from the observed real-ledger protocol.

    Real ledger shape (format 23):
      * key CNY -> record currency: 1 CNY = value record currency (ICCurrencyModel.defaultRates,
        lowercase keys, 1 for CNY);
      * key account currency (when it is not CNY) -> record currency: 1 account unit = value record currency.
    `explicit_rate` is expressed as 1 record currency = explicit_rate account currency (or CNY when
    the account is absent), so account conversion is `amount * explicit_rate`.
    """
    code = currency_code(record_currency)
    account = currency_code(account_currency) if account_currency is not None else None
    required = _rate_applicable(code, account)
    if explicit_rate is not None:
        if not required:
            raise IcostError('RATE_NOT_APPLICABLE',
                             f'--rate applies only when record currency {code} differs from the account currency '
                             f'{account or "CNY"}')
        reference = account if account is not None else 'CNY'
        table_meta = None
        if reference != 'CNY' and code != 'CNY':
            try:
                cny_to_reference = _currency_table_rate(currency_rates, reference)
            except IcostError as error:
                raise IcostError('UNSUPPORTED_CURRENCY',
                                 f'Explicit --rate on a {reference} account also needs the iCost CNY currency table '
                                 f'for the CNY quote, but no usable CNY->{reference} rate is available') from error
            cny_value = cny_to_reference / explicit_rate
            table_meta = _currency_table_meta(currency_rates, now)
        else:
            cny_value = Decimal(1) / explicit_rate if code != 'CNY' else Decimal(1)
        entries = {'CNY': {code: cny_value}}
        account_value = None
        if account is not None and account != 'CNY':
            account_value = Decimal(1) / explicit_rate
            entries[account] = {code: account_value}
        rates_json = _rates_json(entries)
        stored_value = account_value if reference == account and account_value is not None else cny_value
        return {
            'ratesJson': rates_json, 'required': True, 'source': 'explicit',
            'recordCurrency': code, 'accountCurrency': account, 'referenceCurrency': reference,
            'ratesPath': f'{reference}.{code}', 'ratesValue': _format_rate_number(stored_value),
            'displayRate': explicit_rate, 'display': f'1 {code} = {_format_rate_number(explicit_rate)} {reference}',
            'currencyTable': table_meta,
        }
    if code == 'CNY' and (account is None or account == 'CNY'):
        return {
            'ratesJson': '{"CNY":{"CNY":1}}', 'required': False, 'source': 'same-currency',
            'recordCurrency': 'CNY', 'accountCurrency': account, 'referenceCurrency': 'CNY',
            'ratesPath': None, 'ratesValue': None, 'displayRate': None, 'display': None,
            'currencyTable': None,
        }
    cny_value = Decimal(1) if code == 'CNY' else _currency_table_rate(currency_rates, code)
    entries = {'CNY': {code: cny_value}}
    account_value = None
    if account is not None and account != 'CNY':
        if account == code:
            account_value = Decimal(1)
        else:
            cny_to_account = _currency_table_rate(currency_rates, account)
            account_value = cny_value / cny_to_account
        entries[account] = {code: account_value}
    table_meta = _currency_table_meta(currency_rates, now)
    if required:
        reference = account if account is not None else 'CNY'
        stored_value = account_value if reference == account and account_value is not None else cny_value
        display_rate = Decimal(1) / stored_value
        return {
            'ratesJson': _rates_json(entries), 'required': True, 'source': 'icost-currency-table',
            'recordCurrency': code, 'accountCurrency': account, 'referenceCurrency': reference,
            'ratesPath': f'{reference}.{code}', 'ratesValue': _format_rate_number(stored_value),
            'displayRate': display_rate,
            'display': f'1 {code} = {_format_rate_number(display_rate)} {reference}',
            'currencyTable': table_meta,
        }
    # Same-currency foreign account (e.g. USD record on a USD account): no account conversion,
    # but the rates snapshot keeps the CNY quote used by book statistics.
    display_rate = Decimal(1) / cny_value
    return {
        'ratesJson': _rates_json(entries), 'required': False, 'source': 'icost-currency-table',
        'recordCurrency': code, 'accountCurrency': account, 'referenceCurrency': 'CNY',
        'ratesPath': f'CNY.{code}', 'ratesValue': _format_rate_number(cny_value),
        'displayRate': display_rate,
        'display': f'1 {code} = {_format_rate_number(display_rate)} CNY',
        'currencyTable': table_meta,
    }


def _rate_from_rates_json(rates_json, base_currency, record_currency):
    if not isinstance(rates_json, str) or not rates_json:
        return None
    try:
        data = json.loads(rates_json)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    inner = data.get(base_currency)
    if not isinstance(inner, dict):
        return None
    raw = inner.get(record_currency)
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None
    try:
        if isinstance(raw, str):
            text = raw.strip()
            if not text or len(text) > 80:
                return None
            value = Decimal(text)
        else:
            value = Decimal(repr(float(raw)))
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() and value > 0 else None


def _table_cross_rate(currency_rates, base_currency, record_currency):
    """Table-derived rate: units of record currency per 1 unit of base currency."""
    record_value = _currency_table_soft_rate(currency_rates, record_currency)
    if record_value is None:
        return None
    if base_currency == 'CNY':
        return record_value
    base_value = _currency_table_soft_rate(currency_rates, base_currency)
    if base_value is None:
        return None
    return record_value / base_value


def _convert_amount(amount_text, record_currency, account_currency, rates_json, currency_rates):
    """Convert a record amount to account currency using the same formula observed in real iCost data."""
    if account_currency is None:
        return None
    digits = CURRENCY_DIGITS.get(account_currency)
    amount = _decimal_or_none(amount_text)
    if digits is None or amount is None:
        return None
    if record_currency == account_currency:
        return {
            'accountCurrency': account_currency, 'recordAmount': str(amount_text),
            'accountAmount': _format_money_text(amount, digits), 'minorUnits': digits,
            'rounding': 'ROUND_HALF_EVEN', 'rateUsed': '1', 'rateSource': 'same-currency',
            'formula': 'recordAmount (same currency)',
        }
    rate = _rate_from_rates_json(rates_json, account_currency, record_currency)
    source = 'record-rates'
    if rate is None:
        rate = _table_cross_rate(currency_rates, account_currency, record_currency)
        source = 'currency-table-fallback'
    if rate is None:
        return None
    with localcontext() as context:
        context.prec = max(34, len(amount.as_tuple().digits) + digits + 12)
        converted = amount / rate
    return {
        'accountCurrency': account_currency, 'recordAmount': str(amount_text),
        'accountAmount': _format_money_text(converted, digits), 'minorUnits': digits,
        'rounding': 'ROUND_HALF_EVEN', 'rateUsed': _format_rate_number(rate), 'rateSource': source,
        'formula': 'recordAmount / rates[accountCurrency][recordCurrency]',
    }


def _existing_exchange_info(record_currency, account_currency, rates_json, currency_rates, now=None):
    code = currency_code(record_currency)
    account = currency_code(account_currency) if account_currency is not None else None
    required = _rate_applicable(code, account)
    if not required:
        if code == 'CNY':
            return {
                'required': False, 'recordCurrency': code, 'accountCurrency': account,
                'referenceCurrency': 'CNY', 'source': 'same-currency',
                'display': None, 'rate': None, 'ratesPath': None, 'ratesValue': None,
                'ratesJson': rates_json, 'currencyTable': None,
            }
        cny_value = _rate_from_rates_json(rates_json, 'CNY', code)
        source = 'existing-rates'
        table_meta = None
        if cny_value is None:
            cny_value = _currency_table_soft_rate(currency_rates, code)
            if cny_value is not None:
                source = 'currency-table-fallback'
                table_meta = _currency_table_meta(currency_rates, now)
        display_rate = Decimal(1) / cny_value if cny_value is not None else None
        return {
            'required': False, 'recordCurrency': code, 'accountCurrency': account,
            'referenceCurrency': 'CNY', 'source': source,
            'display': f'1 {code} = {_format_rate_number(display_rate)} CNY' if display_rate else None,
            'rate': _format_rate_number(display_rate) if display_rate else None,
            'ratesPath': f'CNY.{code}' if cny_value is not None else None,
            'ratesValue': _format_rate_number(cny_value) if cny_value is not None else None,
            'ratesJson': rates_json, 'currencyTable': table_meta,
        }
    reference = account if account is not None else 'CNY'
    value = _rate_from_rates_json(rates_json, reference, code)
    source = 'existing-rates'
    table_meta = None
    if value is None:
        value = _table_cross_rate(currency_rates, reference, code)
        if value is not None:
            source = 'currency-table-fallback'
            table_meta = _currency_table_meta(currency_rates, now)
        else:
            source = 'unavailable'
    display_rate = Decimal(1) / value if value is not None else None
    return {
        'required': True, 'recordCurrency': code, 'accountCurrency': account,
        'referenceCurrency': reference, 'source': source,
        'display': f'1 {code} = {_format_rate_number(display_rate)} {reference}' if display_rate else None,
        'rate': _format_rate_number(display_rate) if display_rate else None,
        'ratesPath': f'{reference}.{code}' if value is not None else None,
        'ratesValue': _format_rate_number(value) if value is not None else None,
        'ratesJson': rates_json, 'currencyTable': table_meta,
    }


def _record_bound_contribution(record, account_id, account_currency, currency_rates):
    if account_id is None or (record.get('accountId') or None) != account_id:
        return Decimal(0), None
    conversion = _convert_amount(record.get('amount'), record.get('currency'), account_currency,
                                 record.get('rates'), currency_rates)
    if conversion is None:
        return None, None
    value = Decimal(conversion['accountAmount'])
    if record.get('type') == 0:
        value = -value
    elif record.get('type') != 1:
        return Decimal(0), conversion
    return value, conversion


def _account_impact(ctx, before_rec, after_rec, currency_rates):
    old_id = before_rec.get('accountId') or None
    new_id = after_rec.get('accountId') or None
    if old_id == new_id:
        if old_id is None:
            return []
        targets = [(old_id, 'same')]
    else:
        targets = []
        if old_id:
            targets.append((old_id, 'old'))
        if new_id:
            targets.append((new_id, 'new'))
    impacts = []
    for account_id, role in targets:
        account = _account_of(ctx, account_id)
        entry = {'role': role, 'accountId': account_id, 'account': (account or {}).get('title'),
                 'currency': (account or {}).get('currency'), 'rawPriceBefore': (account or {}).get('rawPrice'),
                 'recordContributionBefore': None, 'recordContributionAfter': None, 'delta': None,
                 'projectedRawPrice': None, 'conversionBefore': None, 'conversionAfter': None,
                 'projected': False,
                 'basis': 'current rawPrice + rounded converted record delta; iCost recalculates account balances on next launch/sync'}
        if account is None:
            entry['error'] = 'ACCOUNT_NOT_FOUND'
            impacts.append(entry)
            continue
        currency = account.get('currency')
        digits = CURRENCY_DIGITS.get(currency)
        before_value, before_conv = _record_bound_contribution(before_rec, account_id, currency, currency_rates)
        after_value, after_conv = _record_bound_contribution(after_rec, account_id, currency, currency_rates)
        if (before_rec.get('accountId') or None) == account_id:
            entry['conversionBefore'] = before_conv
        if (after_rec.get('accountId') or None) == account_id:
            entry['conversionAfter'] = after_conv
        if digits is not None:
            if before_value is not None:
                entry['recordContributionBefore'] = _format_money_text(before_value, digits)
            if after_value is not None:
                entry['recordContributionAfter'] = _format_money_text(after_value, digits)
        raw_value = _decimal_or_none(account.get('rawPrice'))
        if before_value is not None and after_value is not None:
            delta = after_value - before_value
            entry['delta'] = _format_money_text(delta, digits) if digits is not None else str(delta)
            if raw_value is not None and digits is not None:
                entry['projectedRawPrice'] = _format_money_text(raw_value + delta, digits)
                entry['projected'] = True
        impacts.append(entry)
    return impacts


def _validate_existing_amount(value, currency):
    """Keep the stored amount text but reject values that cannot represent the new currency."""
    code = currency_code(currency)
    digits = CURRENCY_DIGITS[code]
    amount = _decimal_or_none(value)
    if amount is None or amount < 0:
        raise IcostError('INVALID_AMOUNT', 'Existing record amount is not a finite non-negative decimal; pass --amount')
    with localcontext() as context:
        context.prec = max(28, len(amount.as_tuple().digits) + digits + 2)
        exact = amount.quantize(Decimal(1).scaleb(-digits))
        if exact != amount:
            raise IcostError('INVALID_AMOUNT',
                             f'Existing amount {value} does not fit {code} precision ({digits} fractional digits); pass --amount')
    return str(value)


# --------------------------------------------------------------------------- projections

def _ctx_index(ctx, cache_key, list_key):
    idx = ctx.get(cache_key)
    items = ctx.get(list_key)
    if not isinstance(items, list):
        return {}
    if isinstance(idx, dict) and idx.get('_len') == len(items):
        return idx
    built = {item.get('id'): item for item in items if isinstance(item, dict) and 'id' in item}
    built['_len'] = len(items)
    ctx[cache_key] = built
    return built


def _book_name(ctx, book_id):
    if is_default_book_id(book_id):
        b = _ctx_index(ctx, '_idx_books', 'books').get('default')
        if b is None:
            b = next((x for x in ctx.get('books', []) if is_default_book(x)), None)
        return b.get('title') if b else synthetic_default_book()['title']
    b = _ctx_index(ctx, '_idx_books', 'books').get(book_id)
    return b.get('title') if b else None


def _category_of(ctx, category_id):
    return _ctx_index(ctx, '_idx_categories', 'categories').get(category_id)


def _account_of(ctx, account_id):
    return _ctx_index(ctx, '_idx_accounts', 'accounts').get(account_id)


def project_record(rec, ctx):
    local = _local_time(rec['timestamp'])
    account = _account_of(ctx, rec.get('accountId')) if rec.get('accountId') else None
    return {
        'id': rec['id'], 'bookId': rec.get('bookId'), 'book': _book_name(ctx, rec.get('bookId')),
        'categoryId': rec.get('categoryId'), 'category': (_category_of(ctx, rec.get('categoryId')) or {}).get('title'),
        'categoryIconTitle': rec.get('categoryIconTitle'), 'categoryIconName': rec.get('categoryIconName'),
        'amount': rec.get('amount'), 'currency': rec.get('currency'), 'rates': rec.get('rates'),
        'accountId': rec.get('accountId') or None, 'account': (account or {}).get('title'),
        'remark': rec.get('remark'), 'date': local.strftime('%Y-%m-%d'), 'time': local.strftime('%H:%M'),
        'timestamp': rec.get('timestamp'), 'modifyTp': rec.get('modifyTp'), 'syncStatus': rec.get('syncStatus'),
        'status': rec.get('status'), 'type': rec.get('type'),
        'noCount': rec.get('noCount'), 'noBudget': rec.get('noBudget'),
        'discountPrice': (rec.get('discountPrice') if 'discountPrice' in rec
                          else (rec.get('financialContext') or {}).get('discountPrice')) or None,
        'tagKeys': rec.get('tagKeys') if 'tagKeys' in rec else None,
        'locationName': rec.get('locationName') if 'locationName' in rec else None,
        'locationShortName': rec.get('locationShortName') if 'locationShortName' in rec else None,
        'locationInfo': rec.get('locationInfo') if 'locationInfo' in rec else None,
    }


def project_account(ctx):
    account = ctx.get('account')
    if not account:
        return None
    return {
        'id': account['id'], 'title': account['title'], 'currency': account['currency'],
        'rawPrice': account['rawPrice'], 'status': account['status'], 'archived': account['archived'],
        'hidden': account['hidden'], 'noUsedToRecord': account['noUsedToRecord'],
        'accountType': account['accountType'], 'depositType': account['depositType'],
        'preferBookKey': account['preferBookKey'], 'modifyTp': account['modifyTp'],
        'syncStatus': account['syncStatus'],
    }


def _record_core(rec):
    """Business fields bound into the plan hash (syncStatus excluded: App may sync independently)."""
    return {
        'id': rec.get('id'), 'bookId': rec.get('bookId'), 'categoryId': rec.get('categoryId'),
        'categoryIconTitle': rec.get('categoryIconTitle'), 'categoryIconName': rec.get('categoryIconName'),
        'amount': rec.get('amount'), 'currency': rec.get('currency'), 'rates': rec.get('rates'),
        'accountId': rec.get('accountId') or None, 'fromAccountId': rec.get('fromAccountId') or None,
        'remark': rec.get('remark'),
        'timestamp': rec.get('timestamp'), 'type': rec.get('type'), 'status': rec.get('status'),
        'noCount': rec.get('noCount'), 'noBudget': rec.get('noBudget'), 'modifyTp': rec.get('modifyTp'),
        'discountPrice': (rec.get('discountPrice') if 'discountPrice' in rec
                          else (rec.get('financialContext') or {}).get('discountPrice')) or None,
        'tagKeys': rec.get('tagKeys') if 'tagKeys' in rec else None,
        'locationName': rec.get('locationName') if 'locationName' in rec else None,
        'locationShortName': rec.get('locationShortName') if 'locationShortName' in rec else None,
        'locationInfo': rec.get('locationInfo') if 'locationInfo' in rec else None,
    }


def _account_core(account):
    return {
        'id': account['id'], 'title': account['title'], 'currency': account['currency'],
        'rawPrice': account['rawPrice'], 'status': account['status'], 'archived': account['archived'],
        'hidden': account['hidden'], 'noUsedToRecord': account['noUsedToRecord'],
        'accountType': account['accountType'], 'depositType': account['depositType'],
        'preferBookKey': account['preferBookKey'], 'modifyTp': account['modifyTp'],
    }


def ensure_simple_record(rec, action: str, *, claim_group: list[dict] | None = None):
    code = f'{action.upper()}_UNSUPPORTED_RECORD'
    if rec.get('type') not in (0, 1):
        raise IcostError(code, 'Only plain type 0 (expense) / 1 (income) records can be changed directly; '
                               'transfers, balance anchors and claim/reimbursement records require the App')
    context = rec.get('financialContext') or {}
    if rec.get('toAccountId') not in (None, ''):
        raise IcostError(code, 'Record carries from/to account linkage')
    from_acct = rec.get('fromAccountId') or None
    acct_id = rec.get('accountId') or None
    if from_acct is not None:
        if rec.get('type') != 0:
            raise IcostError(code, 'Record carries from/to account linkage')
        if acct_id is not None and from_acct != acct_id:
            raise IcostError(code, 'Record carries mismatched fromAccountId linkage; handle it in the iCost App')
    if context.get('claimId') not in (None, ''):
        if rec.get('type') != 0:
            raise IcostError(code, 'Record carries linked context field claimId; handle it in the iCost App')
        if context.get('realClaimPrice') not in (None, ''):
            raise IcostError(code, 'Record carries linked context field realClaimPrice; handle it in the iCost App')
        if claim_group is not None:
            active_others = [m for m in claim_group if m.get('status') in (0, 1) and m.get('id') != rec.get('id')]
            if active_others:
                raise IcostError(code, 'Record shares claimId with active reimbursement records; handle it in the iCost App')
    for field in LINKED_CONTEXT_FIELDS:
        if context.get(field) not in (None, ''):
            raise IcostError(code, f'Record carries linked context field {field}; handle it in the iCost App')
    for field in LINKED_CONTEXT_ENUMS:
        if context.get(field) not in (0, None):
            raise IcostError(code, f'Record carries non-default {field}={context.get(field)}; handle it in the iCost App')
    for field in LINKED_CONTEXT_BOOLS:
        if context.get(field) is True:
            raise IcostError(code, f'Record carries non-default {field}; handle it in the iCost App')
    # feeInAssetPkey / discountInAssetPkey are intentionally NOT rejected on their
    # own: real plain records can carry legacy/empty-amount links while feePrice and
    # discountPrice are null. Plain type=0 expenses may also carry intra-record
    # discountPrice (no discountRelatedPkey, does not affect account balance).
    fee_val = _decimal_or_none(context.get('feePrice'))
    if context.get('feePrice') not in (None, '') and (fee_val is None or fee_val != 0):
        raise IcostError(code, f'Record carries feePrice={context.get("feePrice")}; handle it in the iCost App')
    disc_val = _decimal_or_none(context.get('discountPrice'))
    if context.get('discountPrice') not in (None, '') and (disc_val is None or (disc_val != 0 and rec.get('type') != 0)):
        raise IcostError(code, f'Record carries discountPrice={context.get("discountPrice")}; handle it in the iCost App')
    refund = _decimal_or_none(context.get('refundPrice'))
    if context.get('refundPrice') not in (None, '') and (refund is None or refund != 0):
        raise IcostError(code, 'Record carries a refund amount; handle it in the iCost App')


# --------------------------------------------------------------------------- capture

def capture(request, reader, realm_path: Path):
    if reader is _raw_capture:
        response = _raw_capture(request, source=realm_path, for_write=True)
    else:
        response = reader(request)
    if not isinstance(response, dict) or not isinstance(response.get('data'), dict):
        raise IcostError('INVALID_READER_OUTPUT', 'Reader response must contain an object data field')
    meta = response.get('meta') or {}
    if meta.get('sourceChangedAfterCapture'):
        raise IcostError('SOURCE_CHANGED', 'Source changed after capture; retry with a fresh snapshot')
    if not meta.get('sourceSha256AtCapture'):
        raise IcostError('INVALID_READER_OUTPUT', 'Reader metadata lacks sourceSha256AtCapture')
    return response


def _record_context(reader, realm_path: Path, record_id: str):
    return capture({'action': 'writeContext', 'recordId': record_id}, reader, realm_path)


def _resolve_account(accounts, selector):
    if not isinstance(selector, str) or not selector or len(selector) > 512:
        raise IcostError('INVALID_ARGUMENTS', 'Account must be a non-empty name or stable ID')
    return resolve(accounts, selector)


def _account_context(reader, realm_path: Path, selector: str | None = None, now_epoch=None, target_id=None):
    def by_id(account_id):
        request = {'action': 'writeContext', 'accountId': account_id}
        if now_epoch is not None:
            request['nowEpochMs'] = now_epoch
        return capture(request, reader, realm_path)

    if target_id is not None:
        # Fresh readback after a write must use the stable pKey: the account name
        # may already have changed (e.g. account rename confirmed by old name).
        if not isinstance(target_id, str) or not target_id:
            raise IcostError('INVALID_ARGUMENTS', 'Account id must be a non-empty stable ID')
        second = by_id(target_id)
        if not second['data'].get('account'):
            raise IcostError('NOT_FOUND', 'Account no longer exists in the fresh snapshot')
        return second

    if reader is _raw_capture and isinstance(selector, str) and selector and len(selector) <= 512:
        request = {'action': 'writeContext', 'accountSelector': selector}
        if now_epoch is not None:
            request['nowEpochMs'] = now_epoch
        single = capture(request, reader, realm_path)
        account = _resolve_account(single['data'].get('accounts', []), selector)
        if not single['data'].get('account') or single['data']['account'].get('id') != account['id']:
            raise IcostError('NOT_FOUND', 'Account no longer exists in the fresh snapshot')
        return single

    first = capture({'action': 'writeContext'}, reader, realm_path)
    account = _resolve_account(first['data'].get('accounts', []), selector)
    second = by_id(account['id'])
    if second['meta']['sourceSha256AtCapture'] != first['meta']['sourceSha256AtCapture']:
        raise IcostError('SOURCE_CHANGED', 'Source changed between write-context captures; retry')
    if not second['data'].get('account'):
        raise IcostError('NOT_FOUND', 'Account no longer exists in the fresh snapshot')
    return second


# --------------------------------------------------------------------------- backup

_CLONEFILE_FN = None
_CLONEFILE_PROBED = False
_CLONE_NOFOLLOW = 0x0001
_CRITICAL_BACKUP_PREFIXES = ('Library/Application Support/', 'CloudKit/')


def _get_clonefile():
    global _CLONEFILE_FN, _CLONEFILE_PROBED
    if not _CLONEFILE_PROBED:
        _CLONEFILE_PROBED = True
        if os.uname().sysname == 'Darwin':
            try:
                import ctypes
                libc = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
                fn = libc.clonefile
                fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
                fn.restype = ctypes.c_int
                _CLONEFILE_FN = fn
            except (OSError, AttributeError):
                _CLONEFILE_FN = None
    return _CLONEFILE_FN


def _try_clone_tree(src: Path, dst: Path) -> bool:
    """Attempt an APFS CoW directory clone on macOS; return True on success."""
    fn = _get_clonefile()
    if fn is None:
        return False
    try:
        rc = fn(os.fsencode(src), os.fsencode(dst), _CLONE_NOFOLLOW)
    except OSError:
        return False
    if rc == 0:
        return True
    if dst.exists() or dst.is_symlink():
        try:
            shutil.rmtree(dst)
        except OSError:
            pass
    return False


def _is_critical_relpath(relpath: str) -> bool:
    return relpath.startswith(_CRITICAL_BACKUP_PREFIXES)


def _scan_tree_with_sigs(root: Path, *, hash_all: bool = True, hash_critical_only: bool = False):
    """Walk `root` via os.scandir (no symlink traversal) and collect manifest entries.

    When `hash_all` is True, computes SHA-256 for every regular file.
    When `hash_all` is False and `hash_critical_only` is True, hashes critical
    persistence subtrees (Application Support, CloudKit) and records stat signatures
    for all other regular files so drift detection stays exact without redundant reads.
    """
    entries = []
    sigs = {}
    root_str = str(root)
    stack = [(root_str, '')]
    while stack:
        cur, rel_prefix = stack.pop()
        with os.scandir(cur) as iterator:
            for de in iterator:
                rel = de.name if not rel_prefix else f'{rel_prefix}/{de.name}'
                st = de.stat(follow_symlinks=False)
                mode = st.st_mode
                entry = {'relpath': rel, 'mode': stat.S_IMODE(mode), 'mtime_ns': st.st_mtime_ns}
                if stat.S_ISLNK(mode):
                    entry['type'] = 'link'
                    entry['target'] = os.readlink(de.path)
                elif stat.S_ISDIR(mode):
                    entry['type'] = 'dir'
                    stack.append((de.path, rel))
                elif stat.S_ISFIFO(mode):
                    entry['type'] = 'fifo'
                elif stat.S_ISREG(mode):
                    entry['type'] = 'file'
                    entry['size'] = st.st_size
                    entry['nlink'] = st.st_nlink
                    sigs[rel] = (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, mode, st.st_nlink)
                    if hash_all or (hash_critical_only and _is_critical_relpath(rel)):
                        with open(de.path, 'rb') as stream:
                            entry['sha256'] = hashlib.file_digest(stream, 'sha256').hexdigest()
                else:
                    entry['type'] = 'other'
                entries.append(entry)
    entries.sort(key=lambda e: e['relpath'])
    return entries, sigs


def _scan_tree(root: Path):
    entries, _ = _scan_tree_with_sigs(root, hash_all=True)
    return entries


def _entry_for(full: Path, root: Path):
    st = os.lstat(full)
    entry = {'relpath': os.path.relpath(full, root), 'mode': stat.S_IMODE(st.st_mode), 'mtime_ns': st.st_mtime_ns}
    if stat.S_ISLNK(st.st_mode):
        entry['type'] = 'link'
        entry['target'] = os.readlink(full)
    elif stat.S_ISDIR(st.st_mode):
        entry['type'] = 'dir'
    elif stat.S_ISFIFO(st.st_mode):
        entry['type'] = 'fifo'
    elif stat.S_ISREG(st.st_mode):
        entry['type'] = 'file'
        entry['size'] = st.st_size
        entry['nlink'] = st.st_nlink
        entry['sha256'] = sha256_file(full)
    else:
        entry['type'] = 'other'
    return entry


def _copy_tree(src: Path, dst: Path):
    os.makedirs(dst, mode=0o700)
    skipped = []
    for dirpath, dirnames, filenames in os.walk(src, topdown=True, followlinks=False):
        dirnames.sort()
        filenames.sort()
        rel = os.path.relpath(dirpath, src)
        target_dir = dst if rel == '.' else dst / rel
        target_dir.mkdir(parents=True, exist_ok=True)
        if rel != '.':
            st = os.lstat(dirpath)
            os.chmod(target_dir, stat.S_IMODE(st.st_mode))
            os.utime(target_dir, ns=(st.st_atime_ns, st.st_mtime_ns))
        for name in list(dirnames):
            full = Path(dirpath) / name
            st = os.lstat(full)
            if stat.S_ISLNK(st.st_mode):
                dirnames.remove(name)
                try:
                    os.symlink(os.readlink(full), target_dir / name)
                    os.lchown(target_dir / name, st.st_uid, st.st_gid)
                except PermissionError:
                    pass
        for name in filenames:
            full = Path(dirpath) / name
            out = target_dir / name
            st = os.lstat(full)
            if stat.S_ISLNK(st.st_mode):
                try:
                    os.symlink(os.readlink(full), out)
                    os.lchown(out, st.st_uid, st.st_gid)
                except PermissionError:
                    pass
            elif stat.S_ISFIFO(st.st_mode):
                os.mkfifo(out, stat.S_IMODE(st.st_mode))
                os.chmod(out, stat.S_IMODE(st.st_mode))
                os.utime(out, ns=(st.st_atime_ns, st.st_mtime_ns), follow_symlinks=False)
            elif stat.S_ISREG(st.st_mode):
                with full.open('rb') as fin, out.open('wb') as fout:
                    shutil.copyfileobj(fin, fout, 1 << 20)
                os.chmod(out, stat.S_IMODE(st.st_mode))
                os.utime(out, ns=(st.st_atime_ns, st.st_mtime_ns))
            else:
                skipped.append(os.path.relpath(full, src))
    return skipped


def _restore_metadata(dst: Path, entries, *, dirs_only: bool = False):
    for entry in sorted(entries, key=lambda e: e['relpath'].count('/'), reverse=True):
        if dirs_only and entry['type'] != 'dir':
            continue
        full = dst / entry['relpath']
        if entry['type'] in ('dir', 'file', 'fifo'):
            try:
                os.chmod(full, entry['mode'])
                os.utime(full, ns=(entry['mtime_ns'], entry['mtime_ns']))
            except OSError:
                pass
        elif entry['type'] == 'link':
            if hasattr(os, 'lchmod'):
                try:
                    os.lchmod(full, entry['mode'])
                except OSError:
                    pass
            try:
                os.utime(full, ns=(entry['mtime_ns'], entry['mtime_ns']), follow_symlinks=False)
            except OSError:
                pass


def _compare_entries(expected, actual):
    a = {e['relpath']: e for e in expected}
    b = {e['relpath']: e for e in actual}
    added = sorted(set(b) - set(a))
    removed = sorted(set(a) - set(b))
    changed = []
    for key in sorted(set(a) & set(b)):
        if a[key] != b[key]:
            changed.append(key)
    return {'equal': not (added or removed or changed), 'added': added[:20], 'removed': removed[:20],
            'changed': changed[:20], 'addedCount': len(added), 'removedCount': len(removed),
            'changedCount': len(changed)}


def _compare_clone_verify(before_meta, copied_full):
    """Verify every copied entry matches pre-clone metadata and critical SHA-256 digests."""
    a = {e['relpath']: e for e in before_meta}
    b = {e['relpath']: e for e in copied_full}
    added = sorted(set(b) - set(a))
    removed = sorted(set(a) - set(b))
    changed = []
    for key in sorted(set(a) & set(b)):
        ea = a[key]
        eb = b[key]
        if ea['type'] == 'file' and 'sha256' not in ea:
            eb_cmp = {k: v for k, v in eb.items() if k != 'sha256'}
            if ea != eb_cmp:
                changed.append(key)
        elif ea != eb:
            changed.append(key)
    return {'equal': not (added or removed or changed), 'added': added[:20], 'removed': removed[:20],
            'changed': changed[:20], 'addedCount': len(added), 'removedCount': len(removed),
            'changedCount': len(changed)}


def backup_realm_data(realm_path: Path, directory: Path, kind: str):
    """Full copy of the iCost container Data directory with a per-file SHA-256 manifest."""
    src = data_directory(realm_path)
    if not src.is_dir() or src.is_symlink():
        raise IcostError('BACKUP_FAILED', f'iCost Data directory unavailable for backup: {src}')
    _private_state(directory)
    backups = directory / 'backups'
    backups.mkdir(parents=True, mode=0o700, exist_ok=True)
    backups.chmod(0o700)
    stamp = time.strftime('%Y%m%d-%H%M%S')
    base = backups / f'realm-{stamp}-{kind}'
    counter = 1
    while base.exists():
        counter += 1
        base = backups / f'realm-{stamp}-{kind}-{counter}'
    base.mkdir(mode=0o700)
    dest = base / 'Data'
    manifest_path = base / 'manifest.json'
    before_meta, before_sigs = _scan_tree_with_sigs(src, hash_all=False, hash_critical_only=True)
    cloned = _try_clone_tree(src, dest)
    if cloned:
        skipped = []
        _restore_metadata(dest, before_meta, dirs_only=True)
    else:
        before_full, _ = _scan_tree_with_sigs(src, hash_all=True)
        skipped = _copy_tree(src, dest)
        _restore_metadata(dest, before_full)
    after_meta, after_sigs = _scan_tree_with_sigs(src, hash_all=False, hash_critical_only=True)
    copied, _ = _scan_tree_with_sigs(dest, hash_all=True)
    if cloned:
        src_drift = _compare_entries(before_meta, after_meta)
        if src_drift['equal'] and before_sigs != after_sigs:
            diff_keys = sorted(k for k in set(before_sigs) | set(after_sigs)
                               if before_sigs.get(k) != after_sigs.get(k))
            src_drift = {'equal': False, 'added': [], 'removed': [], 'changed': diff_keys[:20],
                         'addedCount': 0, 'removedCount': 0, 'changedCount': len(diff_keys)}
        verify = _compare_clone_verify(before_meta, copied)
        manifest_entries = copied
    else:
        after_full, _ = _scan_tree_with_sigs(src, hash_all=True)
        src_drift = _compare_entries(before_full, after_full)
        verify = _compare_entries(before_full, copied)
        manifest_entries = before_full
    total_data_bytes = sum(e['size'] for e in manifest_entries if e['type'] == 'file')
    manifest = {
        'createdAt': dt.datetime.now(dt.timezone.utc).isoformat(),
        'kind': kind,
        'operation': kind,
        'src': str(src),
        'sourcePath': str(src),
        'backupDataPath': str(dest),
        'cloneMethod': 'apfs-clonefile' if cloned else 'stream-copy',
        'totalDataBytes': total_data_bytes,
        'entryCount': len(manifest_entries),
        'fileCount': sum(1 for e in manifest_entries if e['type'] == 'file'),
        'fifoCount': sum(1 for e in manifest_entries if e['type'] == 'fifo'),
        'linkCount': sum(1 for e in manifest_entries if e['type'] == 'link'),
        'skippedOther': skipped,
        'srcDriftDuringBackup': src_drift,
        'backupVsManifest': verify,
        'entries': manifest_entries,
    }
    with manifest_path.open('w', encoding='utf-8') as stream:
        json.dump(manifest, stream, separators=(',', ':'), sort_keys=True, ensure_ascii=False)
    os.chmod(manifest_path, 0o600)
    if not src_drift['equal']:
        raise IcostError('SOURCE_CHANGED', 'iCost Data changed while the backup was being copied; quit iCost and retry')
    if not verify['equal']:
        raise IcostError('BACKUP_FAILED', 'Backup verification failed against its manifest; nothing was written')
    return str(base), str(manifest_path)


# --------------------------------------------------------------------------- writer

def run_writer(args, *, timeout: float = 120.0):
    executable = writer_path()
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise IcostError('WRITER_UNAVAILABLE', f'Realm writer is missing: {executable}; build it with scripts/build_realm_writer.sh')
    try:
        result = subprocess.run([str(executable), *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise IcostError('WRITER_TIMEOUT', 'Realm writer timed out; inspect the database and backup before retrying') from error
    except OSError as error:
        raise IcostError('WRITER_FAILED', f'Could not start Realm writer: {error}') from error
    try:
        payload = json.loads(result.stdout.strip().splitlines()[-1]) if result.stdout.strip() else None
    except (ValueError, IndexError):
        payload = None
    if result.returncode != 0 or not isinstance(payload, dict) or not payload.get('ok'):
        code = (payload or {}).get('code') or 'WRITER_FAILED'
        message = (payload or {}).get('error') or (result.stderr or result.stdout or 'Realm writer failed').strip()[:600]
        raise IcostError(code, message)
    return payload


def _typed_flags(prefix: str, fields: dict, types: dict):
    args = []
    for name, value in fields.items():
        kind = types.get(name)
        if kind is None:
            raise IcostError('INVALID_ARGUMENTS', f'Unknown schema field {name}')
        if value is None:
            args.extend([f'--{prefix}-null', name])
        elif kind == 'bool':
            args.extend([f'--{prefix}-bool', name, '1' if value else '0'])
        elif kind == 'int':
            if isinstance(value, bool) or not isinstance(value, int):
                raise IcostError('INVALID_ARGUMENTS', f'Field {name} must be an integer')
            args.extend([f'--{prefix}-int', name, str(value)])
        elif kind == 'double':
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise IcostError('INVALID_ARGUMENTS', f'Field {name} must be a number')
            args.extend([f'--{prefix}-double', name, repr(float(value))])
        elif kind == 'string':
            if not isinstance(value, str):
                raise IcostError('INVALID_ARGUMENTS', f'Field {name} must be a string')
            args.extend([f'--{prefix}-string', name, value])
        else:
            raise IcostError('INVALID_ARGUMENTS', f'Field {name} cannot be set to a non-null value')
    return args


def tx_update(cls, pkey, expect, set_fields):
    return {'op': 'update', 'class': cls, 'pKey': pkey, 'expect': dict(expect), 'set': dict(set_fields)}


def tx_create(cls, pkey, set_fields):
    return {'op': 'create', 'class': cls, 'pKey': pkey, 'set': dict(set_fields)}


def tx_delete(cls, pkey, expect):
    return {'op': 'delete', 'class': cls, 'pKey': pkey, 'expect': dict(expect)}


def _tx_file_text(ops):
    lines = []
    for item in ops:
        kind, cls, pkey = item['op'], item['class'], item['pKey']
        if kind not in ('update', 'create', 'delete'):
            raise IcostError('INVALID_ARGUMENTS', f'Unsupported tx op: {kind}')
        if not isinstance(pkey, str) or not pkey or any(ch.isspace() for ch in pkey):
            raise IcostError('INVALID_ARGUMENTS', 'tx pKey must be non-empty text without whitespace')
        types = TX_FIELD_TYPES.get(cls)
        if types is None:
            raise IcostError('INVALID_ARGUMENTS', f'Unsupported tx class: {cls}')
        lines.append(f'{kind} {cls} {pkey}')
        for action in ('expect', 'set'):
            for name, value in item.get(action, {}).items():
                field_type = types.get(name)
                if field_type is None:
                    raise IcostError('INVALID_ARGUMENTS', f'Unknown schema field {cls}.{name}')
                if value is None:
                    lines.append(f'{action} null {name}')
                elif field_type == 'bool':
                    if not isinstance(value, bool):
                        raise IcostError('INVALID_ARGUMENTS', f'Field {cls}.{name} must be a boolean')
                    lines.append(f"{action} bool {name} {'1' if value else '0'}")
                elif field_type == 'int':
                    if isinstance(value, bool) or not isinstance(value, int):
                        raise IcostError('INVALID_ARGUMENTS', f'Field {cls}.{name} must be an integer')
                    lines.append(f'{action} int {name} {value}')
                elif field_type == 'double':
                    if isinstance(value, bool) or not isinstance(value, (int, float)):
                        raise IcostError('INVALID_ARGUMENTS', f'Field {cls}.{name} must be a number')
                    lines.append(f'{action} double {name} {repr(float(value))}')
                elif field_type == 'string':
                    if not isinstance(value, str):
                        raise IcostError('INVALID_ARGUMENTS', f'Field {cls}.{name} must be a string')
                    token = base64.b64encode(value.encode('utf-8')).decode('ascii')
                    lines.append(f'{action} string {name} {token or "-"}')
                elif field_type == 'binary':
                    try:
                        raw = bytes(value) if isinstance(value, (bytes, bytearray)) else base64.b64decode(value)
                    except Exception as error:
                        raise IcostError('INVALID_ARGUMENTS', f'Field {cls}.{name} must be base64 binary') from error
                    token = base64.b64encode(raw).decode('ascii')
                    lines.append(f'{action} binary {name} {token or "-"}')
                else:
                    raise IcostError('INVALID_ARGUMENTS', f'Field {cls}.{name} has unsupported type {field_type}')
    return '\n'.join(lines) + '\n'


def _writer_command(plan, realm_path: Path, expected_sha: str):
    op = plan['writer']['op']
    args = [op, '--realm', str(realm_path),
            '--allow-live' if is_live_realm(realm_path) else '--allow-copy',
            '--expected-sha256', expected_sha]
    args.extend(plan['writer']['args'])
    return args


# --------------------------------------------------------------------------- planning

def _changed_record_fields(before, after):
    changed = {}
    if before.get('amount') != after.get('amount'):
        changed['price'] = after['amount']
    if before.get('remark') != after.get('remark'):
        changed['remark'] = after['remark']
    if before.get('timestamp') != after.get('timestamp'):
        changed['timestamp'] = after['timestamp']
    if (before.get('bookId') or None) != (after.get('bookId') or None):
        changed['mutipleBookPkey'] = after.get('bookId')
    if any(before.get(k) != after.get(k) for k in ('categoryId', 'categoryIconTitle', 'categoryIconName')):
        changed['typePkey'] = after.get('categoryId')
        changed['typeIconTitle'] = after.get('categoryIconTitle')
        changed['typeIconName'] = after.get('categoryIconName')
    if (before.get('accountId') or None) != (after.get('accountId') or None):
        changed['accountID'] = after.get('accountId')
    if (before.get('fromAccountId') or None) != (after.get('fromAccountId') or None):
        changed['fromAccountID'] = after.get('fromAccountId')
    if before.get('currency') != after.get('currency'):
        changed['currency'] = after.get('currency')
    if before.get('rates') != after.get('rates'):
        changed['rates'] = after.get('rates')
    if 'tagKeys' in after and before.get('tagKeys') != after.get('tagKeys'):
        changed['tagKeys'] = after.get('tagKeys')
    if 'noCount' in after and bool(before.get('noCount')) != bool(after.get('noCount')):
        changed['isNotCountOutcome'] = bool(after.get('noCount'))
    if 'noBudget' in after and bool(before.get('noBudget')) != bool(after.get('noBudget')):
        changed['isNoCountBudget'] = bool(after.get('noBudget'))
    before_dp = (before.get('discountPrice') if 'discountPrice' in before
                 else (before.get('financialContext') or {}).get('discountPrice')) or None
    if 'discountPrice' in after and before_dp != (after.get('discountPrice') or None):
        changed['discountPrice'] = after.get('discountPrice') or None
    for field in ('locationName', 'locationShortName', 'locationInfo'):
        if field in after and before.get(field) != after.get(field):
            changed[field] = after.get(field)
    return changed


def _changes_list(before, after):
    out = []
    if before['amount'] != after['amount']:
        out.append({'field': 'amount', 'from': before['amount'], 'to': after['amount']})
    if before['currency'] != after['currency']:
        out.append({'field': 'currency', 'from': before['currency'], 'to': after['currency']})
    if before['rates'] != after['rates']:
        out.append({'field': 'rates', 'from': before['rates'], 'to': after['rates']})
    if before['categoryId'] != after['categoryId'] or before['categoryIconTitle'] != after['categoryIconTitle']:
        out.append({'field': 'category', 'from': before['category'] or before['categoryId'],
                    'to': after['category'] or after['categoryId']})
    if before['accountId'] != after['accountId']:
        out.append({'field': 'account', 'from': before['account'] or before['accountId'],
                    'to': after['account'] or after['accountId']})
    if before['remark'] != after['remark']:
        out.append({'field': 'remark', 'from': before['remark'], 'to': after['remark']})
    if (before.get('bookId') or None) != (after.get('bookId') or None):
        out.append({'field': 'book', 'from': before['book'] or before['bookId'],
                    'to': after['book'] or after['bookId']})
    if before['date'] != after['date']:
        out.append({'field': 'date', 'from': before['date'], 'to': after['date']})
    if before['time'] != after['time']:
        out.append({'field': 'time', 'from': before['time'], 'to': after['time']})
    if before['status'] != after['status']:
        out.append({'field': 'status', 'from': before['status'], 'to': after['status']})
    if before.get('tagKeys') != after.get('tagKeys'):
        out.append({'field': 'tags', 'from': before.get('tagKeys'), 'to': after.get('tagKeys')})
    if before.get('noCount') != after.get('noCount'):
        out.append({'field': 'noCount', 'from': before.get('noCount'), 'to': after.get('noCount')})
    if before.get('noBudget') != after.get('noBudget'):
        out.append({'field': 'noBudget', 'from': before.get('noBudget'), 'to': after.get('noBudget')})
    if (before.get('discountPrice') or None) != (after.get('discountPrice') or None):
        out.append({'field': 'discountPrice', 'from': before.get('discountPrice') or None,
                    'to': after.get('discountPrice') or None})
    for field in ('locationName', 'locationShortName', 'locationInfo'):
        if before.get(field) != after.get(field):
            out.append({'field': field, 'from': before.get(field), 'to': after.get(field)})
    return out


def _record_lock_fields(rec):
    return {
        'price': rec.get('amount'), 'remark': rec.get('remark'), 'timestamp': rec.get('timestamp'),
        'type': rec.get('type'), 'status': rec.get('status'), 'mutipleBookPkey': rec.get('bookId'),
        'typePkey': rec.get('categoryId'), 'typeIconTitle': rec.get('categoryIconTitle'),
        'typeIconName': rec.get('categoryIconName'), 'accountID': rec.get('accountId'),
        'currency': rec.get('currency'), 'rates': rec.get('rates'), 'modifyTp': rec.get('modifyTp'),
        'syncStatus': rec.get('syncStatus'),
        'tagKeys': rec.get('tagKeys') if 'tagKeys' in rec else None,
        'isNotCountOutcome': rec.get('noCount') if 'noCount' in rec else False,
        'isNoCountBudget': rec.get('noBudget') if 'noBudget' in rec else False,
        'discountPrice': (rec.get('financialContext') or {}).get('discountPrice'),
        'locationName': rec.get('locationName') if 'locationName' in rec else None,
        'locationShortName': rec.get('locationShortName') if 'locationShortName' in rec else None,
        'locationInfo': rec.get('locationInfo') if 'locationInfo' in rec else None,
    }



TAG_PKEY_RE = re.compile(r'^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$')
LOCATION_NAME_MAX = 300
LOCATION_SHORT_MAX = 100
MAX_RECORD_TAGS = 8


def _resolve_edit_tag(tags, selector, *, allow_archived=False, code_prefix='TAG'):
    if not isinstance(selector, str) or not selector or len(selector) > 512:
        raise IcostError('INVALID_ARGUMENTS', 'Tag selector must be a non-empty name or stable ID')
    if '#' in selector:
        raise IcostError('INVALID_TAG_SELECTOR', 'Tag selector must not contain #; pass the tag title or stable ID')
    by_id = [t for t in tags if t.get('id') == selector]
    matches = by_id if by_id else [t for t in tags if t.get('title') == selector]
    if not by_id and not allow_archived:
        active = [t for t in matches if not t.get('archived')]
        if matches and not active:
            raise IcostError('TAG_ARCHIVED', f'Tag {selector!r} is archived; unarchive it or use another tag')
        matches = active
    if not matches:
        raise IcostError('TAG_NOT_FOUND', f'No tag matches {selector!r}; run `icost tags list`')
    if len(matches) > 1:
        raise IcostError('TAG_AMBIGUOUS', f'Multiple tags match {selector!r}; pass the stable tag ID')
    return matches[0]


def _parse_optional_selectors(values):
    out = []
    for value in values or []:
        if not isinstance(value, str) or not value.strip():
            raise IcostError('INVALID_ARGUMENTS', 'Tag selectors must be non-empty')
        out.append(value.strip())
    return out


def _validate_location_name(value, field, max_len):
    if not isinstance(value, str):
        raise IcostError('INVALID_LOCATION', f'{field} must be text')
    trimmed = value.strip()
    if not trimmed or len(trimmed) > max_len:
        raise IcostError('INVALID_LOCATION', f'{field} must be 1..{max_len} characters after trimming')
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in trimmed):
        raise IcostError('INVALID_LOCATION', f'{field} must not contain control characters')
    return trimmed


def _validate_coord(value, field, limit):
    if not isinstance(value, str):
        raise IcostError('INVALID_LOCATION', f'{field} must be decimal text')
    text = value.strip()
    if len(text) > 40 or not re.fullmatch(r'-?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)', text):
        raise IcostError('INVALID_LOCATION', f'{field} must be a plain decimal number')
    try:
        number = Decimal(text)
    except InvalidOperation as error:
        raise IcostError('INVALID_LOCATION', f'{field} must be a finite decimal') from error
    if not number.is_finite() or abs(number) > Decimal(limit):
        raise IcostError('INVALID_LOCATION', f'{field} must be within -{limit}..{limit}')
    return text


def _location_candidates(options, rec):
    """Return dict of field -> candidate value (or None to clear) for changed location fields."""
    clear = bool(getattr(options, 'clear_location', False))
    name = getattr(options, 'location', None)
    short = getattr(options, 'location_short', None)
    lat = getattr(options, 'lat', None)
    lng = getattr(options, 'lng', None)
    if not any([clear, name is not None, short is not None, lat is not None, lng is not None]):
        return {}
    if clear and any([name is not None, short is not None, lat is not None, lng is not None]):
        raise IcostError('INVALID_ARGUMENTS', '--clear-location cannot be combined with location fields')
    if clear:
        return {'locationName': None, 'locationShortName': None, 'locationInfo': None}
    if (lat is None) != (lng is None):
        raise IcostError('INVALID_LOCATION', '--lat and --lng must be provided together')
    out = {}
    if name is not None:
        out['locationName'] = _validate_location_name(name, '--location', LOCATION_NAME_MAX)
    if short is not None:
        out['locationShortName'] = _validate_location_name(short, '--location-short', LOCATION_SHORT_MAX)
    if lat is not None:
        lat_text = _validate_coord(lat, '--lat', 90)
        lng_text = _validate_coord(lng, '--lng', 180)
        out['locationInfo'] = f'{lat_text},{lng_text}'
    return out


def _apply_tags_edit(options, rec, ctx, warnings):
    """Compute the new raw tagKeys value (None/'' preserved) and append warnings."""
    raw_tags = getattr(options, 'tags', None)
    add_values = _parse_optional_selectors(getattr(options, 'add_tag', None))
    remove_values = _parse_optional_selectors(getattr(options, 'remove_tag', None))
    remove_keys = _parse_optional_selectors(getattr(options, 'remove_tag_key', None))
    clear_tags = bool(getattr(options, 'clear_tags', False))
    if raw_tags is not None and (add_values or remove_values or remove_keys or clear_tags):
        raise IcostError('INVALID_ARGUMENTS',
                         '--tags is mutually exclusive with --add-tag, --remove-tag, --remove-tag-key and --clear-tags')
    if clear_tags and (add_values or remove_values or remove_keys):
        raise IcostError('INVALID_ARGUMENTS', '--clear-tags is mutually exclusive with --add-tag/--remove-tag/--remove-tag-key')
    for key in remove_keys:
        if not TAG_PKEY_RE.fullmatch(key):
            raise IcostError('INVALID_ARGUMENTS', '--remove-tag-key requires an uppercase tag pKey (UUID)')
    tags = ctx.get('tags')
    if tags is None:
        raise IcostError('INTERNAL_ERROR', 'Record edit tag options require the tags list in the write context')
    raw = rec.get('tagKeys')
    raw = raw if isinstance(raw, str) else ('' if raw == '' else raw)
    orig_tokens = [token for token in (raw or '').split('#') if token]
    dangling = [token for token in orig_tokens if not any(t.get('id') == token for t in tags)]
    if raw_tags is not None:
        parts = [part.strip() for part in raw_tags.split(',')]
        if any(not part for part in parts) and raw_tags.strip() != '':
            raise IcostError('INVALID_ARGUMENTS', '--tags contains an empty item')
        selectors = [part for part in parts if part]
        resolved, seen = [], set()
        for selector in selectors:
            tag = _resolve_edit_tag(tags, selector)
            if tag['id'] in seen:
                continue
            seen.add(tag['id'])
            resolved.append(tag)
        if len(resolved) > MAX_RECORD_TAGS:
            raise IcostError('TOO_MANY_TAGS', f'A record may carry at most {MAX_RECORD_TAGS} tags (requested {len(resolved)})')
        tokens = [tag['id'] for tag in resolved]
        new_raw = '#'.join(tokens) if tokens else (None if raw is None else '')
        if dangling:
            warnings.append(f'--tags replaces tagKeys and drops {len(dangling)} dangling tag token(s): '
                            + ', '.join(dangling[:5]))
        return new_raw
    if clear_tags:
        return None if raw is None else ''
    tokens = list(orig_tokens)
    if add_values:
        for selector in add_values:
            tag = _resolve_edit_tag(tags, selector)
            if tag['id'] in tokens:
                warnings.append(f'Tag {tag["title"]!r} is already present on the record (no-op)')
            else:
                tokens.append(tag['id'])
        if len(tokens) > MAX_RECORD_TAGS:
            raise IcostError('TOO_MANY_TAGS', f'A record may carry at most {MAX_RECORD_TAGS} tags (would become {len(tokens)})')
    if remove_values:
        for selector in remove_values:
            tag = _resolve_edit_tag(tags, selector, allow_archived=True)
            if tag['id'] in tokens:
                tokens.remove(tag['id'])
            else:
                warnings.append(f'Tag {tag["title"]!r} is not present on the record (no-op)')
    if remove_keys:
        for key in remove_keys:
            if key in tokens:
                tokens.remove(key)
            else:
                warnings.append(f'Dangling tag token {key} is not present on the record (no-op)')
    if tokens == orig_tokens:
        # Preserve the exact stored representation (null / "" / legacy leading "#").
        return raw
    if dangling:
        warnings.append(f'Record tagKeys keeps {len(dangling)} dangling tag token(s): {", ".join(dangling[:5])}')
    return '#'.join(tokens) if tokens else (None if raw is None else '')


def _plan_record_edit(options, ctx):
    rec = ctx['record']
    if rec is None:
        raise IcostError('NOT_FOUND', 'No record exists for that stable ID in the fresh snapshot')
    if rec.get('status') not in (0, 1):
        raise IcostError('RECORD_NOT_ACTIVE', 'Only active records (status 0/1) can be edited; this record is deleted or unknown')
    ensure_simple_record(rec, 'edit', claim_group=ctx.get('claimGroup'))

    strip_marker = bool(getattr(options, 'strip_marker', False))
    if not any([options.amount is not None, options.category is not None, options.note is not None,
                strip_marker,
                options.date is not None, options.time is not None, options.book is not None,
                options.account is not None, options.clear_account, options.currency is not None,
                getattr(options, 'rate', None) is not None,
                getattr(options, 'tags', None) is not None, bool(getattr(options, 'add_tag', None)),
                bool(getattr(options, 'remove_tag', None)), bool(getattr(options, 'remove_tag_key', None)),
                bool(getattr(options, 'clear_tags', False)),
                bool(getattr(options, 'no_count', False)), bool(getattr(options, 'count', False)),
                bool(getattr(options, 'no_budget', False)), bool(getattr(options, 'budget', False)),
                getattr(options, 'location', None) is not None, getattr(options, 'location_short', None) is not None,
                getattr(options, 'lat', None) is not None, getattr(options, 'lng', None) is not None,
                bool(getattr(options, 'clear_location', False)),
                getattr(options, 'discount', None) is not None, bool(getattr(options, 'clear_discount', False))]):
        raise IcostError('INVALID_ARGUMENTS', 'record edit needs at least one field option to change')
    if getattr(options, 'discount', None) is not None and getattr(options, 'clear_discount', False):
        raise IcostError('INVALID_ARGUMENTS', '--discount and --clear-discount are mutually exclusive')
    if options.clear_account and options.account is not None:
        raise IcostError('INVALID_ARGUMENTS', '--account and --clear-account are mutually exclusive')
    if getattr(options, 'no_count', False) and getattr(options, 'count', False):
        raise IcostError('INVALID_ARGUMENTS', '--no-count and --count are mutually exclusive')
    if getattr(options, 'no_budget', False) and getattr(options, 'budget', False):
        raise IcostError('INVALID_ARGUMENTS', '--no-budget and --budget are mutually exclusive')
    if options.note is not None and (len(options.note) > 2000 or '\0' in options.note):
        raise IcostError('INVALID_NOTE', 'Note must be at most 2000 characters without NUL')
    if options.date is not None:
        _parse_date(options.date)
    if options.time is not None:
        _parse_time(options.time)
    explicit_rate = _parse_rate_input(getattr(options, 'rate', None)) if getattr(options, 'rate', None) is not None else None

    before = project_record(rec, ctx)
    after = dict(rec)

    currency = options.currency.upper() if options.currency is not None else rec.get('currency')
    if options.currency is not None:
        currency = currency_code(options.currency)

    book_id = rec.get('bookId')
    if options.book is not None:
        if not options.book:
            raise IcostError('INVALID_BOOK', 'Book must be a non-empty name or stable ID')
        book = resolve_book_ref(active_books(ctx.get('books', [])), options.book)
        book_id = None if is_default_book(book) else book['id']
    if is_default_book_id(book_id):
        target_book = next((b for b in ctx.get('books', []) if is_default_book(b)), synthetic_default_book())
    else:
        target_book = next((b for b in ctx.get('books', []) if b.get('id') == book_id), None)
        if target_book is None:
            raise IcostError('INVALID_BOOK', 'Target book no longer exists in the fresh snapshot')
        if (book_id == TEST_ID) != (target_book.get('title') == TEST_NAME):
            raise IcostError('WRITE_SCOPE_DENIED', 'Protected test book name and stable ID must still match')

    old_account_id = rec.get('accountId') or None
    old_account = _account_of(ctx, old_account_id) if old_account_id else None
    account_id = old_account_id
    if options.clear_account:
        account_id = None
    elif options.account is not None:
        if not options.account:
            raise IcostError('INVALID_ACCOUNT', 'Account must be a non-empty name or stable ID')
        candidates = [a for a in ctx.get('accounts', []) if a.get('status') == 1 and not a.get('archived')
                      and not a.get('hidden') and not a.get('noUsedToRecord')]
        account = resolve(candidates, options.account)
        if account.get('currency') != currency:
            raise IcostError('ACCOUNT_CURRENCY_MISMATCH',
                             f"Account currency {account.get('currency')} must equal the edit currency {currency}; "
                             'pass --currency or select a matching-currency account')
        scope = account.get('preferBookKey')
        if scope not in (None, ''):
            tokens = scope.split(',') if isinstance(scope, str) else []
            allowed = any(tok in ('default', '') for tok in tokens) if is_default_book_id(book_id) else (book_id in tokens)
            if not isinstance(scope, str) or not allowed:
                raise IcostError('ACCOUNT_BOOK_MISMATCH', 'Account book scope does not include the target book')
        account_id = account['id']
    if account_id is not None:
        account = _account_of(ctx, account_id)
        if account is None:
            raise IcostError('ACCOUNT_NOT_FOUND', 'Record account does not exist in the fresh snapshot')
        # A record may now remain on its account while its currency differs from the
        # account currency: this is a cross-currency record.  The rates snapshot and
        # projected account balance are reported in the dry-run plan.
        scope = account.get('preferBookKey')
        if scope not in (None, ''):
            tokens = scope.split(',') if isinstance(scope, str) else []
            allowed = any(tok in ('default', '') for tok in tokens) if is_default_book_id(book_id) else (book_id in tokens)
            if not isinstance(scope, str) or not allowed:
                raise IcostError('ACCOUNT_BOOK_MISMATCH', 'Account book scope does not include the target book')
    if book_id == TEST_ID and account_id is not None:
        raise IcostError('WRITE_SCOPE_DENIED', 'Protected PoC book stays account-free; select another explicit book')

    category = _category_of(ctx, rec.get('categoryId'))
    if options.category is not None:
        if not options.category:
            raise IcostError('INVALID_CATEGORY', 'Category must be a non-empty name or stable ID')
        candidates = categories_for_book(ctx.get('categories', []), book_id, record_type=rec.get('type'), active_only=True)
        category = resolve(candidates, options.category)
    elif not same_book_id(book_id, rec.get('bookId')):
        valid = (category is not None and same_book_id(category.get('bookId'), book_id)
                 and category.get('type') == rec.get('type')
                 and bool(categories_for_book([category], book_id, record_type=rec.get('type'), active_only=True)))
        if not valid:
            raise IcostError('CATEGORY_BOOK_MISMATCH',
                             'Moving a record to another book requires --category in that book')
    elif category is None:
        raise IcostError('INVALID_CATEGORY', 'Current category no longer exists; pass --category explicitly')

    amount = rec.get('amount')
    if options.amount is not None:
        amount, _ = fixed_amount(options.amount, currency, allow_zero=False)
    elif currency != rec.get('currency'):
        amount = _validate_existing_amount(amount, currency)

    remark = rec.get('remark') or ''
    marker_stripped = False
    if strip_marker:
        if options.note is not None:
            marker_stripped = bool(STRIP_MARKER_RE.match(remark))
            remark = options.note
        else:
            stripped = _strip_marker_prefix(remark)
            marker_stripped = (stripped != remark)
            remark = stripped
    elif options.note is not None:
        marker = _marker_prefix(rec.get('remark'))
        remark = (marker + '\n' + options.note) if marker and options.note else (marker if marker else options.note)

    timestamp = rec['timestamp']
    if options.date is not None or options.time is not None:
        local = _local_time(timestamp)
        if options.time is not None:
            date_value = _parse_date(options.date) if options.date is not None else local.date()
            hour, minute = _parse_time(options.time)
            new_local = dt.datetime(date_value.year, date_value.month, date_value.day, hour, minute, 0, 0, tzinfo=TIMEZONE)
        else:
            date_value = _parse_date(options.date)
            new_local = local.replace(year=date_value.year, month=date_value.month, day=date_value.day)
        timestamp = round(new_local.timestamp() * 1000, 3)

    new_account = _account_of(ctx, account_id) if account_id is not None else None
    old_account_currency = old_account.get('currency') if old_account else None
    new_account_currency = new_account.get('currency') if new_account else None
    now = now_ms()
    cross_before = _rate_applicable(rec.get('currency'), old_account_currency)
    cross_after = _rate_applicable(currency, new_account_currency)
    need_rebuild = (currency != rec.get('currency')) or (explicit_rate is not None) or (cross_before != cross_after)
    built = None
    if need_rebuild:
        built = _build_cross_currency_rates(currency, new_account_currency, ctx.get('currencyRates'),
                                            explicit_rate, now=now)
        rates = built['ratesJson']
    else:
        rates = rec.get('rates')

    after.update({
        'bookId': book_id, 'categoryId': category['id'],
        'categoryIconTitle': category.get('title'), 'categoryIconName': category.get('iconName'),
        'amount': amount, 'currency': currency, 'rates': rates, 'accountId': account_id,
        'remark': remark, 'timestamp': timestamp,
    })
    if old_account_id != account_id and rec.get('fromAccountId') not in (None, ''):
        after['fromAccountId'] = account_id if account_id is not None else None
    extra_warnings = []
    has_tag_option = any([getattr(options, 'tags', None) is not None, bool(getattr(options, 'add_tag', None)),
                          bool(getattr(options, 'remove_tag', None)), bool(getattr(options, 'remove_tag_key', None)),
                          bool(getattr(options, 'clear_tags', False))])
    if has_tag_option:
        after['tagKeys'] = _apply_tags_edit(options, rec, ctx, extra_warnings)
    if getattr(options, 'no_count', False) or getattr(options, 'count', False):
        after['noCount'] = bool(getattr(options, 'no_count', False))
    if getattr(options, 'no_budget', False) or getattr(options, 'budget', False):
        after['noBudget'] = bool(getattr(options, 'no_budget', False))
    raw_discount = (rec.get('financialContext') or {}).get('discountPrice')
    effective_amount_dec = Decimal(amount)
    if getattr(options, 'clear_discount', False):
        if rec.get('type') != 0:
            raise IcostError('EDIT_UNSUPPORTED_RECORD', 'Discount is only supported on type=0 expense records')
        after['discountPrice'] = None
    elif getattr(options, 'discount', None) is not None:
        if rec.get('type') != 0:
            raise IcostError('EDIT_UNSUPPORTED_RECORD', 'Discount is only supported on type=0 expense records')
        disc_text, disc_dec = fixed_amount(options.discount, currency, allow_zero=True)
        if disc_dec > effective_amount_dec:
            raise IcostError('INVALID_DISCOUNT',
                             f'Discount {disc_text} cannot exceed record amount {amount}')
        after['discountPrice'] = None if disc_dec == 0 else disc_text
    else:
        existing_disc = _decimal_or_none(raw_discount)
        if existing_disc is not None and existing_disc > effective_amount_dec:
            raise IcostError('INVALID_DISCOUNT',
                             f'Existing discount {raw_discount} exceeds new record amount {amount}; pass --discount or --clear-discount')
    location_candidates = _location_candidates(options, rec)
    for field, candidate in location_candidates.items():
        if (rec.get(field) or None) != (candidate or None):
            after[field] = candidate
        else:
            after[field] = rec.get(field)

    if built is not None:
        exchange = {
            'required': built['required'], 'recordCurrency': built['recordCurrency'],
            'accountCurrency': built['accountCurrency'], 'referenceCurrency': built['referenceCurrency'],
            'source': built['source'], 'display': built['display'],
            'rate': _format_rate_number(built['displayRate']) if built.get('displayRate') is not None else None,
            'ratesPath': built['ratesPath'], 'ratesValue': built['ratesValue'], 'ratesJson': built['ratesJson'],
            'currencyTable': built['currencyTable'], 'conversion': None,
        }
    else:
        exchange = _existing_exchange_info(currency, new_account_currency, rates, ctx.get('currencyRates'), now=now)
    exchange['conversion'] = _convert_amount(amount, currency, new_account_currency, rates, ctx.get('currencyRates'))
    impact = _account_impact(ctx, rec, after, ctx.get('currencyRates'))

    after_display = project_record(after, ctx)
    changes = _changed_record_fields(rec, after)
    if not changes:
        raise IcostError('NO_CHANGE', 'Nothing would change: the record already matches the requested values')

    after_display['modifyTp'] = now
    after_display['syncStatus'] = 0

    sets = dict(changes)
    sets['modifyTp'] = now
    sets['syncStatus'] = 0
    expectations = _record_lock_fields(rec)
    if 'fromAccountID' in sets:
        expectations['fromAccountID'] = rec.get('fromAccountId')
        writer_block = {'op': 'tx', 'ops': [tx_update('ICRecordModel', rec['id'], expectations, sets)]}
    else:
        writer_block = {'op': 'update',
                        'args': ['--class', 'ICRecordModel', '--pKey', rec['id'],
                                 *_typed_flags('expect', expectations, RECORD_FIELD_TYPES),
                                 *_typed_flags('set', sets, RECORD_FIELD_TYPES)]}
    before_core = _record_core(rec)
    after_core = _record_core(after)
    payload = {'kind': 'record-edit', 'targetId': rec['id'], 'before': before_core, 'after': after_core}
    plan = {
        'kind': 'record-edit', 'targetId': rec['id'], 'target': {'type': 'record', 'id': rec['id']},
        'planHash': _plan_hash(payload), 'before': before, 'after': after_display,
        'changes': _changes_list(before, after_display),
        'warnings': _edit_warnings(options, rec, after, exchange, impact, new_account_currency, now,
                                   new_account.get('title') if new_account else None) + extra_warnings,
        'exchangeRate': exchange, 'accountImpact': impact,
        'writer': writer_block,
        'checkRecord': {**after_display, 'timestamp': timestamp},
        'afterProjection': after_display,
    }
    if 'fromAccountID' in sets:
        plan['expectFromAccountId'] = after.get('fromAccountId')
    rec_ctx = rec.get('financialContext') or {}
    if rec_ctx.get('claimId') not in (None, ''):
        plan['preserveClaimContext'] = {
            'claimId': rec_ctx.get('claimId'),
            'claimStatusType': rec_ctx.get('claimStatusType') or 0,
            'realClaimPrice': rec_ctx.get('realClaimPrice'),
            'isCustomClaim': bool(rec_ctx.get('isCustomClaim')),
        }
    return plan


def _edit_warnings(options, rec, after, exchange=None, impact=None, account_currency=None, now=None,
                   account_title=None):
    warnings = []
    old_account_id = rec.get('accountId') or None
    new_account_id = after.get('accountId') or None
    if (options.account is not None or options.clear_account) and old_account_id != new_account_id:
        warnings.append('Changing account changes the derived balances of both the old and new account when iCost recalculates')
    if options.currency is not None and options.currency.upper() != rec.get('currency'):
        warnings.append('Changing currency also rewrites the record rates snapshot; verify the account balance and statistics in iCost after sync')
    if getattr(options, 'rate', None) is not None:
        warnings.append('--rate was written into the record rates snapshot; no automatic FX settlement or transfer is performed')
    exchange = exchange or {}
    conversion = exchange.get('conversion')
    if exchange.get('required'):
        if conversion:
            warnings.append(f"Cross-currency record: account {account_title or new_account_id} ({account_currency}) "
                            f"receives converted amount {conversion.get('accountAmount')} {account_currency} from "
                            f"{conversion.get('recordAmount')} {exchange.get('recordCurrency')} "
                            f"({exchange.get('display') or 'existing rates'}); iCost recalculates balances on next launch/sync")
        else:
            warnings.append('Cross-currency account conversion could not be determined from the rates snapshot or currency table; pass --rate or refresh in iCost')
    if exchange.get('source') == 'currency-table-fallback':
        warnings.append('Existing rates snapshot has no usable entry for the account currency; the preview fell back to the iCost CNY currency table; pass --rate to refresh the record rates')
    table = exchange.get('currencyTable')
    if isinstance(table, dict) and table.get('stale'):
        warnings.append(f"iCost CNY currency table is {table.get('ageDays')} days old "
                        f"(source {table.get('sourceModelId')} at {table.get('sourceTimestampIso')}); verify the rate or pass --rate")
    if impact and any(entry.get('role') in ('same', 'new') and entry.get('projectedRawPrice') is None for entry in impact):
        warnings.append('Projected account balance is unavailable for at least one account (unreadable rawPrice or conversion); iCost still recalculates on next launch')
    if options.book is not None and not same_book_id(after.get('bookId'), rec.get('bookId')):
        warnings.append('Moving the record to another book changes book statistics')
    if bool(getattr(options, 'strip_marker', False)) and _strip_marker_prefix(rec.get('remark')) != (rec.get('remark') or ''):
        warnings.append('The leading icost-cli request marker is stripped from the remark (--strip-marker); idempotency anchor will be removed')
    elif _marker_prefix(rec.get('remark')):
        warnings.append('The existing icost-cli request marker is preserved at the start of the remark')
    if (rec.get('financialContext') or {}).get('claimId') not in (None, ''):
        warnings.append('Record retains historical claimId (claimStatusType=0); claim metadata is preserved unchanged')
    if (rec.get('fromAccountId') or None) != (after.get('fromAccountId') or None):
        if after.get('fromAccountId'):
            warnings.append('Legacy fromAccountID on this type=0 expense was synced with the new accountID')
        else:
            warnings.append('Legacy fromAccountID on this type=0 expense was cleared with --clear-account')
    return warnings
def _plan_record_delete(options, ctx):
    rec = ctx['record']
    if rec is None:
        raise IcostError('NOT_FOUND', 'No record exists for that stable ID in the fresh snapshot')
    if rec.get('status') not in (0, 1):
        raise IcostError('RECORD_NOT_ACTIVE', 'Only active records (status 0/1) can be soft-deleted; this record is already deleted or unknown')
    ensure_simple_record(rec, 'delete', claim_group=ctx.get('claimGroup'))
    before = project_record(rec, ctx)
    now = now_ms()
    after = dict(before)
    after['status'] = 2
    after['modifyTp'] = now
    after['syncStatus'] = 0
    expectations = _record_lock_fields(rec)
    sets = {'status': 2, 'modifyTp': now, 'syncStatus': 0}
    payload = {'kind': 'record-delete', 'targetId': rec['id'],
               'before': _record_core(rec), 'after': {'status': 2}}
    warnings = ['Soft delete sets status=2, syncStatus=0 and a fresh modifyTp; with iCloud sync on iCost physically purges the row on next launch']
    if rec.get('accountId'):
        warnings.append('The related account balance is recalculated by iCost when it opens')
    return {
        'kind': 'record-delete', 'targetId': rec['id'], 'target': {'type': 'record', 'id': rec['id']},
        'planHash': _plan_hash(payload), 'before': before, 'after': after,
        'changes': _changes_list(before, after), 'warnings': warnings,
        'writer': {'op': 'update',
                   'args': ['--class', 'ICRecordModel', '--pKey', rec['id'],
                            *_typed_flags('expect', expectations, RECORD_FIELD_TYPES), *_typed_flags('set', sets, RECORD_FIELD_TYPES)]},
        'checkRecord': after, 'expectStatus': 2, 'expectModifyTp': now,
    }


def _validate_account_name(name: str):
    if not isinstance(name, str):
        raise IcostError('ACCOUNT_NAME_INVALID', 'New account name must be text')
    trimmed = name.strip()
    if not trimmed or len(trimmed) > 100:
        raise IcostError('ACCOUNT_NAME_INVALID', 'New account name must be 1..100 characters after trimming')
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in trimmed):
        raise IcostError('ACCOUNT_NAME_INVALID', 'New account name must not contain control characters')
    return trimmed


def _plan_account_rename(options, ctx):
    account = ctx['account']
    if not account:
        raise IcostError('NOT_FOUND', 'Account no longer exists in the fresh snapshot')
    if account.get('status') != 1 or account.get('archived'):
        raise IcostError('ACCOUNT_NOT_ACTIVE', 'Only active, non-archived accounts can be renamed')
    new_name = _validate_account_name(options.name)
    if new_name == account['title']:
        raise IcostError('ACCOUNT_NAME_UNCHANGED', 'New account name is identical to the current name')
    duplicates = [a for a in ctx.get('accounts', []) if a['id'] != account['id'] and a.get('title') == new_name]
    if duplicates:
        raise IcostError('ACCOUNT_NAME_DUPLICATE', 'Another account (including hidden/archived accounts) already uses that name')
    now = now_ms()
    before = project_account(ctx)
    after = dict(before)
    after['title'] = new_name
    after['modifyTp'] = now
    after['syncStatus'] = 0
    touch = ctx.get('touchRecord')
    expectations = {
        'accountName': account['title'], 'price': account['rawPrice'], 'currency': account['currency'],
        'status': account['status'], 'isArchieve': account['archived'], 'isHidden': account['hidden'],
        'noUsedToRecord': account['noUsedToRecord'], 'accountType': account['accountType'],
        'depositType': account['depositType'], 'preferBookKey': account['preferBookKey'],
        'modifyTp': account['modifyTp'], 'syncStatus': account['syncStatus'],
    }
    sets = {'accountName': new_name, 'modifyTp': now, 'syncStatus': 0}
    writer_args = ['--class', 'ICAssetModel', '--pKey', account['id'],
                   *_typed_flags('expect', expectations, ASSET_FIELD_TYPES), *_typed_flags('set', sets, ASSET_FIELD_TYPES)]
    if touch:
        writer_args.extend(['--touch-pKey', touch['id'], '--touch-field', 'price'])
    payload = {'kind': 'account-rename', 'targetId': account['id'],
               'before': _account_core(account), 'after': {**_account_core(account), 'title': new_name},
               'extra': {'touchRecordId': touch['id'] if touch else None,
                         'touchPrice': touch['price'] if touch else None}}
    warnings = ['Account renames are persisted immediately; if iCost UI still shows the old name, restart iCost (--restart-app) or make another record change']
    if not touch:
        warnings.append('No active record references this account; the same-value refresh trigger is unavailable')
    if account.get('hidden') or account.get('noUsedToRecord'):
        warnings.append('Account is hidden or not used for recording; verify the display in iCost after sync')
    return {
        'kind': 'account-rename', 'targetId': account['id'],
        'target': {'type': 'account', 'id': account['id']},
        'planHash': _plan_hash(payload), 'before': before, 'after': after,
        'changes': [{'field': 'title', 'from': before['title'], 'to': new_name}],
        'warnings': warnings,
        'writer': {'op': 'update', 'args': writer_args},
        'checkAccount': {**after, 'id': account['id'], 'currency': account['currency'],
                         'rawPrice': account['rawPrice'], 'status': account['status'],
                         'archived': account['archived'], 'hidden': account['hidden'],
                         'noUsedToRecord': account['noUsedToRecord'], 'accountType': account['accountType'],
                         'depositType': account['depositType'], 'preferBookKey': account['preferBookKey']},
        'touch': touch, 'expectModifyTp': now,
    }


def _format_remark(target_text: str, target_decimal: Decimal, currency: str):
    symbol = REMARK_SYMBOLS.get(currency)
    if symbol is None:
        raise IcostError('UNSUPPORTED_CURRENCY', f'balance-adjust is verified only for CNY, USD and HKD accounts; got {currency}')
    if target_decimal == 0:
        target_decimal = Decimal(0)
    if target_decimal < 0:
        return f'Adjust the debt to {symbol}{abs(target_decimal):,.2f}'
    return f'Adjust the amount to {symbol}{target_decimal:,.2f}'


def _anchor_pkey(payload: dict):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, 'icost-cli:balance-anchor:' + canonical(payload))).upper()


def _plan_balance_adjust(options, ctx):
    account = ctx['account']
    if not account:
        raise IcostError('NOT_FOUND', 'Account no longer exists in the fresh snapshot')
    if account.get('status') != 1 or account.get('archived') or account.get('hidden'):
        raise IcostError('ACCOUNT_NOT_ACTIVE', 'Balance adjust requires an active, non-archived, non-hidden account')
    currency = account['currency']
    if currency not in REMARK_SYMBOLS:
        raise IcostError('UNSUPPORTED_CURRENCY', f'balance-adjust is verified only for CNY, USD and HKD accounts; got {currency}')
    if currency not in CURRENCY_DIGITS:
        raise IcostError('UNSUPPORTED_CURRENCY', f'Currency {currency} has no ISO precision entry')
    target_text, target_decimal = fixed_amount(options.target, currency, allow_zero=True, allow_negative=True)
    current_decimal = _decimal_or_none(account.get('rawPrice'))
    if current_decimal is None:
        raise IcostError('ACCOUNT_BALANCE_UNREADABLE', 'Account rawPrice is not a finite decimal; refusing to adjust')
    delta = target_decimal - current_decimal
    if delta == 0:
        raise IcostError('BALANCE_UNCHANGED', 'Account already matches the requested target balance')
    now = now_ms()
    if ctx.get('futureAnchorCount'):
        raise IcostError('ANCHOR_TIME_CONFLICT', 'Account has future-dated balance anchors; a new anchor now would not be the latest')
    if ctx.get('futureRecordCount'):
        raise IcostError('FUTURE_RECORDS_UNSUPPORTED', 'Account has future-dated records; balance adjustment needs the iCost App')
    anchors = ctx.get('anchors') or []
    latest = anchors[0] if anchors else None
    if latest and (latest.get('timestamp') or 0) >= now:
        raise IcostError('ANCHOR_TIME_CONFLICT', 'Latest balance anchor timestamp is not earlier than now')

    # Protocol template: match authenticated real type=2 anchor fields.
    remark = _format_remark(target_text, target_decimal, currency)
    before = {'accountId': account['id'], 'account': account['title'], 'currency': currency,
              'rawPrice': account['rawPrice'], 'status': account['status'],
              'archived': account['archived'], 'hidden': account['hidden'],
              'noUsedToRecord': account['noUsedToRecord'], 'accountType': account['accountType'],
              'depositType': account['depositType'], 'preferBookKey': account['preferBookKey'],
              'modifyTp': account['modifyTp'], 'syncStatus': account['syncStatus'],
              'latestAnchorId': latest['id'] if latest else None,
              'latestAnchorTimestamp': latest['timestamp'] if latest else None}
    payload = {'kind': 'account-balance-adjust', 'targetId': account['id'],
               'before': {'rawPrice': account['rawPrice'], 'currency': currency, 'status': account['status'],
                          'archived': account['archived'], 'hidden': account['hidden'],
                          'accountType': account['accountType'], 'depositType': account['depositType'],
                          'modifyTp': account['modifyTp'], 'latestAnchorId': latest['id'] if latest else None},
               'after': {'rawPrice': target_text, 'remark': remark},
               'extra': {'delta': str(delta)}}
    # Deterministic pKey derived from the plan payload: dry-run and confirm show the
    # same anchor ID for the same plan; a retry after a committed write derives a
    # new ID from the changed account state (and duplicate pKeys are still refused).
    pkey = _anchor_pkey(payload)
    after = {
        'accountId': account['id'], 'account': account['title'], 'currency': currency,
        'rawPrice': target_text,
        'anchor': {'id': pkey, 'type': 2, 'status': 1, 'syncStatus': 0, 'assetUpdateType': 0,
                   'amount': target_text, 'remark': remark, 'timestamp': now, 'modifyTp': now,
                   'accountId': account['id'], 'currency': currency, 'bookId': None, 'categoryId': None},
    }
    fields = _anchor_fields(account, pkey, target_text, remark, now)
    warnings = ['Creating a type=2 balance anchor anchors the account at now; earlier-recorded entries do not change the current balance afterwards']
    if account.get('accountType') not in (0, 1):
        warnings.append(f"Account type {account.get('accountType')} is not a plain cash/credit account; verify the balance and statistics in iCost")
    if account.get('noUsedToRecord'):
        warnings.append('Account is flagged noUsedToRecord; verify the display in iCost')
    return {
        'kind': 'account-balance-adjust', 'targetId': account['id'],
        'target': {'type': 'account', 'id': account['id']},
        'planHash': _plan_hash(payload), 'before': before, 'after': after,
        'changes': [{'field': 'rawPrice', 'from': account['rawPrice'], 'to': target_text},
                    {'field': 'anchorRecord', 'from': latest['id'] if latest else None, 'to': pkey}],
        'warnings': warnings,
        'writer': {'op': 'create-balance-anchor',
                   'args': ['--pKey', pkey, '--account-pKey', account['id'],
                            '--account-expect-price', account['rawPrice'], *_typed_flags('set', fields, RECORD_FIELD_TYPES)]},
        'anchor': {'id': pkey, 'amount': target_text, 'remark': remark, 'timestamp': now, 'modifyTp': now},
        'expectRawPrice': target_text, 'expectModifyTp': now,
    }


def _anchor_fields(account, pkey, target_text, remark, now):
    """Complete ICRecordModel field template for a native type=2 balance anchor."""
    return {
        'pKey': pkey, 'modifyTp': now, 'syncStatus': 0, 'status': 1, 'timestamp': now,
        'typeIconName': '金额调整', 'typeIconTitle': '金额调整', 'type': 2, 'price': target_text,
        'typePkey': None, 'remark': remark, 'mutipleBookPkey': None, 'accountID': account['id'],
        'fromAccountID': None, 'toAccountID': None, 'claimStatusType': 0, 'claimId': None,
        'isCustomClaim': False, 'realClaimPrice': None, 'refundPrice': None, 'refundRelatedPkey': None,
        'transferType': 0, 'feePrice': None, 'feeRelatedPkey': None, 'feeInAssetPkey': None,
        'discountPrice': None, 'discountRelatedPkey': None, 'discountInAssetPkey': None,
        'autoAccountKey': None, 'isAutoRecord': False, 'isNoCountBudget': False, 'isNotCountOutcome': False,
        'currency': account['currency'], 'rates': None, 'images': None, 'imageKeys': None,
        'totalInstallmentCount': 0, 'currentInstallmentIndex': 0, 'installmentPKey': None,
        'originalInstallmentPKey': None, 'isOriginInstallment': False, 'isNotCountAsset': False,
        'locationName': None, 'locationInfo': None, 'locationShortName': None, 'tagKeys': None,
        'refundStatusType': 0, 'refundRemark': None, 'claimRemark': None, 'assetUpdateType': 0,
        'combinationFlag': 0, 'combinationRelatedPkey': None, 'extraPrice': None,
    }


# --------------------------------------------------------------------------- readback

def _verify_record_after(expected, actual):
    diffs = []
    if actual is None:
        return False, [{'field': 'record', 'expected': 'present', 'actual': None}]
    for field in ('amount', 'currency', 'rates', 'remark', 'timestamp', 'bookId', 'categoryId',
                  'categoryIconTitle', 'categoryIconName', 'accountId', 'status', 'type', 'modifyTp', 'syncStatus',
                  'noCount', 'noBudget', 'discountPrice', 'tagKeys', 'locationName', 'locationShortName', 'locationInfo'):
        exp = expected.get(field)
        got = actual.get(field)
        if isinstance(exp, float) or isinstance(got, float):
            equal = isinstance(exp, (int, float)) and isinstance(got, (int, float)) and float(exp) == float(got)
        elif field in ('bookId', 'categoryId', 'accountId', 'discountPrice', 'tagKeys',
                       'locationName', 'locationShortName', 'locationInfo'):
            equal = (exp or None) == (got or None)
        else:
            equal = exp == got
        if not equal:
            diffs.append({'field': field, 'expected': exp, 'actual': got})
    return not diffs, diffs


def _verify_readback(plan, rb_resp):
    data = rb_resp['data']
    kind = plan['kind']
    module = _management_module(kind)
    if module is not None:
        return module.verify(plan, data)
    if kind in ('record-edit', 'record-delete'):
        rec = data.get('record')
        actual = project_record(rec, data) if rec else None
        expected = plan['checkRecord']
        ok, diffs = _verify_record_after(expected, actual)
        if 'expectFromAccountId' in plan:
            exp_from = plan['expectFromAccountId'] or None
            got_from = (rec.get('fromAccountId') or None) if rec else None
            if exp_from != got_from:
                diffs.append({'field': 'fromAccountId', 'expected': exp_from, 'actual': got_from})
        if 'preserveClaimContext' in plan and rec is not None:
            fc = rec.get('financialContext') or {}
            for cfield, cexp in plan['preserveClaimContext'].items():
                if cfield == 'claimStatusType':
                    cgot = fc.get(cfield) or 0
                elif cfield == 'isCustomClaim':
                    cgot = bool(fc.get(cfield))
                else:
                    cgot = fc.get(cfield) or None
                    cexp = cexp or None
                if cexp != cgot:
                    diffs.append({'field': f'financialContext.{cfield}', 'expected': cexp, 'actual': cgot})
        return not diffs, {'record': actual}, diffs
    if kind == 'account-rename':
        account = data.get('account')
        actual_account = project_account({'account': account}) if account else None
        diffs = []
        expected = plan['checkAccount']
        if actual_account is None:
            diffs.append({'field': 'account', 'expected': expected['id'], 'actual': None})
        else:
            for field in ('title', 'currency', 'rawPrice', 'status', 'archived', 'hidden', 'noUsedToRecord',
                          'accountType', 'depositType', 'preferBookKey', 'modifyTp', 'syncStatus'):
                if expected.get(field) != actual_account.get(field):
                    diffs.append({'field': field, 'expected': expected.get(field), 'actual': actual_account.get(field)})
        touch_expected = plan.get('touch')
        touch_actual = data.get('touchRecord')
        if touch_expected:
            if not touch_actual or touch_actual.get('id') != touch_expected['id'] or touch_actual.get('price') != touch_expected['price']:
                diffs.append({'field': 'touchRecord', 'expected': touch_expected, 'actual': touch_actual})
        return not diffs, {'account': actual_account, 'touchRecord': touch_actual}, diffs
    if kind == 'account-balance-adjust':
        account = data.get('account')
        actual_account = project_account({'account': account}) if account else None
        anchors = data.get('anchors') or []
        anchor = anchors[0] if anchors else None
        diffs = []
        if not actual_account or actual_account.get('rawPrice') != plan['expectRawPrice']:
            diffs.append({'field': 'rawPrice', 'expected': plan['expectRawPrice'],
                          'actual': actual_account.get('rawPrice') if actual_account else None})
        expected = plan['anchor']
        if not anchor or anchor.get('id') != expected['id']:
            diffs.append({'field': 'latestAnchorId', 'expected': expected['id'], 'actual': anchor.get('id') if anchor else None})
        else:
            checks = {'amount': expected['amount'], 'type': 2, 'status': 1, 'syncStatus': 0,
                      'accountId': plan['targetId'], 'currency': actual_account['currency'] if actual_account else None,
                      'bookId': None, 'categoryId': None, 'remark': expected['remark']}
            for field, value in checks.items():
                if anchor.get(field) != value:
                    diffs.append({'field': f'anchor.{field}', 'expected': value, 'actual': anchor.get(field)})
            if float(anchor.get('timestamp')) != float(expected['timestamp']):
                diffs.append({'field': 'anchor.timestamp', 'expected': expected['timestamp'], 'actual': anchor.get('timestamp')})
            if float(anchor.get('modifyTp')) != float(expected['modifyTp']):
                diffs.append({'field': 'anchor.modifyTp', 'expected': expected['modifyTp'], 'actual': anchor.get('modifyTp')})
            if (anchor.get('financialContext') or {}).get('assetUpdateType') != 0:
                diffs.append({'field': 'anchor.assetUpdateType', 'expected': 0,
                              'actual': (anchor.get('financialContext') or {}).get('assetUpdateType')})
        return not diffs, {'account': actual_account, 'anchor': anchor, 'anchors': anchors}, diffs
    raise IcostError('INTERNAL_ERROR', f'Unknown plan kind {kind}')


# --------------------------------------------------------------------------- execution

_KIND_TO_MODULE = {
    'tag-create': 'icost_tags', 'tag-rename': 'icost_tags', 'tag-set-color': 'icost_tags',
    'tag-archive': 'icost_tags', 'tag-unarchive': 'icost_tags', 'tag-move-group': 'icost_tags',
    'tag-reorder': 'icost_tags', 'tag-delete': 'icost_tags',
    'tag-group-create': 'icost_tags', 'tag-group-rename': 'icost_tags',
    'tag-group-archive': 'icost_tags', 'tag-group-unarchive': 'icost_tags',
    'tag-group-reorder': 'icost_tags', 'tag-group-delete': 'icost_tags',
    'category-create': 'icost_categories', 'category-edit': 'icost_categories',
    'category-batch-icon': 'icost_categories', 'category-reorder': 'icost_categories',
    'category-delete': 'icost_categories', 'category-archive': 'icost_categories',
    'category-unarchive': 'icost_categories',
    'account-create': 'icost_accounts', 'account-set-logo': 'icost_accounts',
    'account-move-group': 'icost_accounts', 'account-reorder': 'icost_accounts',
    'account-archive': 'icost_accounts', 'account-unarchive': 'icost_accounts',
    'account-delete': 'icost_accounts',
    'saving-create': 'icost_saving', 'saving-deposit': 'icost_saving',
    'saving-withdraw': 'icost_saving', 'saving-archive': 'icost_saving',
    'saving-unarchive': 'icost_saving', 'saving-delete': 'icost_saving',
    'debt-create': 'icost_debt', 'debt-borrow': 'icost_debt', 'debt-lend': 'icost_debt',
    'debt-repay': 'icost_debt', 'debt-collect': 'icost_debt',
    'reimburse-create': 'icost_reimburse', 'reimburse-settle': 'icost_reimburse',
    'reimburse-delete': 'icost_reimburse',
    'transfer-edit': 'icost_transfer', 'transfer-delete': 'icost_transfer',
    'refund-create': 'icost_refund_fee', 'refund-delete': 'icost_refund_fee',
    'fee-set': 'icost_refund_fee', 'fee-delete': 'icost_refund_fee',
    'budget-set': 'icost_budget', 'budget-delete': 'icost_budget',
    'book-create': 'icost_books', 'book-rename': 'icost_books',
    'book-archive': 'icost_books', 'book-unarchive': 'icost_books',
    'batch-rollback': 'icost_batch', 'batch-edit': 'icost_batch',
    'combination-create': 'icost_combination', 'combination-delete': 'icost_combination',
    'recurring-create': 'icost_regular', 'recurring-edit': 'icost_regular',
    'recurring-pause': 'icost_regular', 'recurring-resume': 'icost_regular',
    'recurring-archive': 'icost_regular', 'recurring-unarchive': 'icost_regular',
    'recurring-delete': 'icost_regular',
    'installment-create': 'icost_installment', 'installment-edit': 'icost_installment',
    'installment-archive': 'icost_installment', 'installment-unarchive': 'icost_installment',
    'installment-delete': 'icost_installment',
    'template-create': 'icost_template', 'template-edit': 'icost_template',
    'template-delete': 'icost_template',
}
_LOADED_MANAGEMENT_MODULES = {}


def _management_module(kind):
    mod_name = _KIND_TO_MODULE.get(kind)
    if mod_name is None:
        return None
    module = _LOADED_MANAGEMENT_MODULES.get(mod_name)
    if module is None:
        module = importlib.import_module(mod_name)
        _LOADED_MANAGEMENT_MODULES[mod_name] = module
    return module


def build_plan(kind, options, ctx):
    module = _management_module(kind)
    if module is not None:
        return module.plan(kind, options, ctx)
    if kind == 'record-edit':
        return _plan_record_edit(options, ctx)
    if kind == 'record-delete':
        return _plan_record_delete(options, ctx)
    if kind == 'account-rename':
        return _plan_account_rename(options, ctx)
    if kind == 'account-balance-adjust':
        return _plan_balance_adjust(options, ctx)
    raise IcostError('INVALID_ARGUMENTS', f'Unsupported Realm write kind: {kind}')


def _load_context(kind, options, reader, realm_path, target_id=None, directory=None):
    module = _management_module(kind)
    if module is not None:
        if hasattr(module, 'load_context_with_dir'):
            return module.load_context_with_dir(kind, options, reader, realm_path, directory)
        return module.load_context(kind, options, reader, realm_path)
    if kind in ('record-edit', 'record-delete'):
        return _record_context(reader, realm_path, options.record_id)
    if kind == 'account-rename':
        return _account_context(reader, realm_path, None if target_id is not None else options.account,
                                target_id=target_id)
    if kind == 'account-balance-adjust':
        return _account_context(reader, realm_path, None if target_id is not None else options.account,
                                now_epoch=now_ms(), target_id=target_id)
    raise IcostError('INVALID_ARGUMENTS', f'Unsupported Realm write kind: {kind}')


def _management_readback(plan, reader, realm_path):
    request = {'action': 'writeContext'}
    request.update(plan.get('readbackRequest') or {})
    return capture(request, reader, realm_path)


def _public_plan_data(plan, mode, **extra):
    data = {
        'kind': plan['kind'], 'mode': mode, 'target': plan['target'],
        'planHash': plan['planHash'], 'before': plan['before'], 'after': plan['after'],
        'changes': plan['changes'], 'warnings': list(plan['warnings']),
        'backupPath': None, 'backupManifestPath': None,
        'format': None, 'schemaVersion': None, 'readbackVerified': False,
        'directRealmWrite': True, 'openedUrl': False,
        'wouldWrite': mode == 'dry-run', 'requiresConfirm': mode == 'dry-run',
    }
    for key in ('exchangeRate', 'accountImpact'):
        if key in plan:
            data[key] = plan[key]
    if plan.get('extraData'):
        data.update(plan['extraData'])
    data.update(extra)
    return data


def _dry_run(kind, options, reader, directory, realm_path):
    if not writer_path().is_file() or not os.access(writer_path(), os.X_OK):
        raise IcostError('WRITER_UNAVAILABLE', f'Realm writer is missing: {writer_path()}; build it with scripts/build_realm_writer.sh')
    response = _load_context(kind, options, reader, realm_path, directory=directory)
    plan = build_plan(kind, options, response['data'])
    if getattr(options, 'plan_hash', None) and options.plan_hash != plan['planHash']:
        raise IcostError('PLAN_CHANGED', 'Supplied --plan-hash does not match the freshly computed plan')
    data = _public_plan_data(plan, 'dry-run', appRunning=app_running(), writerAvailable=True)
    return {'status': 'dry-run', 'data': data, 'meta': response.get('meta', {})}


def _confirm(kind, options, reader, directory, realm_path):
    with write_lock(directory):
        was_running = app_running()
        if was_running and not (options.quit_app or options.restart_app):
            raise IcostError('APP_RUNNING', 'iCost is running; quit it gracefully or pass --quit-app / --restart-app')
        quit_done = False
        restarted = False
        result = None
        try:
            if was_running:
                quit_app()
                quit_done = True
                time.sleep(0.5)
            result = _perform_write(kind, options, reader, directory, realm_path)
        finally:
            # Relaunch when we actually quit a running App (always restore it, even
            # on failure), or when the write completed and the caller asked for a
            # restart to refresh the UI/sync. A failed write never launches a new App.
            if options.restart_app and (quit_done or result is not None):
                try:
                    if getattr(options, 'foreground', False):
                        launch_app(background=False)
                    else:
                        launch_app()
                    restarted = True
                except IcostError as error:
                    if result is None:
                        raise
                    result['data']['warnings'] = list(result['data'].get('warnings', [])) + [str(error)]
            if result is not None:
                result['data']['appWasRunning'] = was_running
                result['data']['appQuit'] = quit_done
                result['data']['appRestarted'] = restarted
        return result


def _perform_write(kind, options, reader, directory, realm_path):
    response = _load_context(kind, options, reader, realm_path, directory=directory)
    plan = build_plan(kind, options, response['data'])
    if getattr(options, 'plan_hash', None) and options.plan_hash != plan['planHash']:
        raise IcostError('PLAN_CHANGED', 'Supplied --plan-hash does not match the freshly computed plan')
    expected_sha = response['meta']['sourceSha256AtCapture']
    if sha256_file(realm_path) != expected_sha:
        raise IcostError('SOURCE_CHANGED', 'Realm file changed after capture; retry with a fresh snapshot')
    backup_dir, manifest_path = backup_realm_data(realm_path, directory, kind)
    if sha256_file(realm_path) != expected_sha:
        raise IcostError('SOURCE_CHANGED', 'Realm file changed during backup; nothing was written')
    if plan['writer']['op'] == 'tx':
        _private_state(directory)
        tx_path = directory / f'tx-{uuid.uuid4().hex}.txt'
        fd = os.open(tx_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                stream.write(_tx_file_text(plan['writer']['ops']))
            writer_args = ['tx', '--realm', str(realm_path),
                           '--allow-live' if is_live_realm(realm_path) else '--allow-copy',
                           '--expected-sha256', expected_sha, '--tx-file', str(tx_path)]
            writer_result = run_writer(writer_args)
        finally:
            try:
                tx_path.unlink()
            except OSError:
                pass
    else:
        writer_args = _writer_command(plan, realm_path, expected_sha)
        writer_result = run_writer(writer_args)
    if writer_result.get('format') != EXPECTED_FORMAT or writer_result.get('schemaVersion') not in EXPECTED_SCHEMAS:
        raise IcostError('FORMAT_UNSUPPORTED',
                         f'Realm writer did not confirm format 23 / supported schema ({SUPPORTED_SCHEMA_TEXT})')
    data = {
        'kind': plan['kind'], 'mode': 'confirm', 'target': plan['target'],
        'planHash': plan['planHash'], 'before': plan['before'], 'after': plan['after'],
        'changes': plan['changes'], 'warnings': list(plan['warnings']),
        'backupPath': backup_dir, 'backupManifestPath': manifest_path,
        'format': writer_result.get('format'), 'schemaVersion': writer_result.get('schemaVersion'),
        'readbackVerified': False, 'directRealmWrite': True, 'openedUrl': False,
        'writer': writer_result, 'readback': None,
    }
    for key in ('exchangeRate', 'accountImpact'):
        if key in plan:
            data[key] = plan[key]
    if plan.get('extraData'):
        data.update(plan['extraData'])
    # Read back by the stable target pKey captured in the plan, never by a
    # user-supplied account name that a rename may have just changed.
    try:
        if _management_module(kind) is not None:
            rb_resp = _management_readback(plan, reader, realm_path)
        else:
            rb_resp = _load_context(kind, options, reader, realm_path, target_id=plan['targetId'])
    except IcostError as error:
        data['diffs'] = [{'field': 'target', 'expected': plan['targetId'], 'actual': None,
                          'error': error.code, 'message': str(error)[:300]}]
        return {'status': 'pending', 'code': 'READBACK_MISMATCH',
                'message': 'Write committed but the fresh readback could not resolve the target; inspect the backup and database',
                'data': data, 'meta': response.get('meta', {})}
    ok, rb_state, diffs = _verify_readback(plan, rb_resp)
    data['readbackVerified'] = bool(ok)
    data['readback'] = rb_state
    if not ok:
        data['diffs'] = diffs
        return {'status': 'pending', 'code': 'READBACK_MISMATCH',
                'message': 'Write committed but fresh readback did not match the expected after-state; inspect the backup and database',
                'data': data, 'meta': rb_resp.get('meta', {})}
    return {'status': 'confirmed', 'data': data, 'meta': rb_resp.get('meta', {})}


def run(kind, options, reader, directory):
    """Entry point called by icost.py execute(); options.confirm selects confirm vs dry-run."""
    realm_path = realm_source()
    if realm_path.is_symlink() or not realm_path.is_file():
        raise IcostError('REALM_UNAVAILABLE', 'iCost Realm is missing or is a symbolic link')
    if _management_module(kind) is None:
        if kind in ('record-edit', 'record-delete'):
            if not isinstance(getattr(options, 'record_id', None), str) or not options.record_id or len(options.record_id) > 512:
                raise IcostError('INVALID_ARGUMENTS', 'A stable record ID (pKey) is required')
        elif kind in ('account-rename', 'account-balance-adjust'):
            if not isinstance(getattr(options, 'account', None), str) or not options.account or len(options.account) > 512:
                raise IcostError('INVALID_ARGUMENTS', 'An account name or stable ID is required')
    if getattr(options, 'plan_hash', None) is not None:
        if not re.fullmatch(r'[0-9a-f]{64}', options.plan_hash):
            raise IcostError('INVALID_ARGUMENTS', '--plan-hash must be 64 lowercase hex characters')
    if kind in ('batch-rollback', 'batch-edit') and options.confirm and not getattr(options, 'plan_hash', None):
        raise IcostError('PLAN_HASH_REQUIRED', f'{kind} requires --plan-hash from a dry-run preview when confirming')
    if options.confirm:
        result = _confirm(kind, options, reader, directory, realm_path)
        if result.get('status') == 'confirmed':
            from icost_backups import attach_backup_summary
            attach_backup_summary(result, directory)
        return result
    return _dry_run(kind, options, reader, directory, realm_path)
