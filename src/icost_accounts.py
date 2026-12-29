"""Account extension: logo library, productized creation, groups and ordering (v0.6).

Observed iCost 4.7.0 structure (2026-12-26 read-only research):
  * account icons are ``ICAssetModel.classifyName`` values from banks.plist
    (480 banks) plus 83 ``account_*`` asset names (including 支付宝), with an
    optional ``iconColorHex`` background;
  * grouping is ``ICAssetModel.groupId`` -> ``ICAssetGroupModel`` (null means
    auto-group by accountType/depositType);
  * account ordering lives in ``ICAssetSortModel`` rows with ``modelType=0``
    (three rows in the live ledger): ``accountIDs`` is an NSKeyedArchiver
    binary plist array (stored as Realm data, base64 over JSON) and
    ``bookAccountIDsJson`` is compact JSON ``{"default": [...], "<bookId>": [...]}``.
    All modelType=0 rows are updated in the same transaction; other modelType
    rows (chartIDs) are never touched.

Safety rules:
  * account create validates name, currency, accountType/depositType, logo and
    color, clones the complete observed 47-field ICAssetModel template with a
    deterministic UUID pKey, and appends the pKey to every modelType=0 sort row
    (accountIDs + every bookAccountIDsJson list) in the same transaction;
  * reorder requires an exact permutation of the candidate accounts (all
    accounts for the global order, or the union of the selected --book lists);
    each existing list keeps its membership and is reordered relative to it;
    accountIDs plists are edited by reordering existing NSKeyedArchiver UIDs so
    the object table layout is preserved byte-for-byte;
  * account archive/delete are not implemented (unverified area of the App).
"""
from __future__ import annotations

from decimal import Decimal
import base64
import json
import plistlib
import re
import uuid

from icost_catalog import catalog, search_logos, catalog_meta
from icost_currencies import currency_code
from icost_reader import IcostError
from icost_realm import (_decimal_or_none, _plan_hash, _record_lock_fields, _validate_account_name,
                         fixed_amount, tx_create, tx_update)
import icost_realm as _realm_module


def now_ms():
    return _realm_module.now_ms()

UUID_RE = re.compile(r'^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$')
ACCOUNT_TYPE_NAMES = {'cash': 0, 'debit': 0, 'checking': 0, 'fund': 0, 'credit': 1, 'loan': 2,
                      'borrow': 2, 'lend': 2, 'transit': 3, 'transitcard': 3, 'investment': 4,
                      'invest': 4, 'stock': 4}
DEFAULT_DEPOSIT = {0: 1, 1: 0, 2: 0, 3: 1, 4: 1}
ASSET_DEFAULTS = {
    'status': 1, 'isArchieve': False, 'isHidden': False, 'noUsedToRecord': False,
    'debtLimit': '', 'remark': '', 'repaymentDate': None, 'customIconUrl': None,
    'billDate': None, 'noInterestDateNumber': 0, 'isNoCount': False, 'isHiddenCount': False,
    'shouldAlarm': False, 'alarmTime': 0.0, 'extraDays': 0, 'isCountBillDate': False,
    'installmentPrice': None, 'loanType': 0, 'rateString': None, 'loanPrice': None,
    'loanInterestPrice': None, 'loanTotalPrice': None, 'loanCount': 0, 'loanHandledCount': 0,
    'loanPerMonthPrices': None, 'loanPerMonthInterestPrices': None,
    'loanPerMonthPrinciplePrices': None, 'loanStartTp': 0.0, 'loanPerMonthRates': None,
    'loanCustomPricesJson': None, 'preferBookKey': None, 'lovePaymentType': 0,
    'relation': 0, 'borrowEndTp': 0.0,
}
PROJECT_FIELDS = ('title', 'currency', 'rawPrice', 'status', 'archived', 'hidden', 'noUsedToRecord',
                  'accountType', 'depositType', 'preferBookKey', 'classifyName', 'iconColorHex',
                  'groupId', 'modifyTp', 'syncStatus', 'timestamp')


# --------------------------------------------------------------------- helpers

def _deterministic_pkey(prefix: str, seed: dict) -> str:
    from icost_requests import canonical
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f'icost-cli:{prefix}:' + canonical(seed))).upper()


def resolve_account(accounts, selector):
    if not isinstance(selector, str) or not selector or len(selector) > 512:
        raise IcostError('INVALID_ARGUMENTS', 'Account must be a non-empty name or stable ID')
    by_id = [a for a in accounts if a.get('id') == selector]
    matches = by_id if by_id else [a for a in accounts if a.get('title') == selector]
    if not matches:
        raise IcostError('ACCOUNT_NOT_FOUND', f'No account matches {selector!r}; run `icost accounts list --all`')
    if len(matches) > 1:
        raise IcostError('ACCOUNT_AMBIGUOUS', f'Multiple accounts match {selector!r}; pass the stable account ID')
    return matches[0]


def resolve_asset_group(groups, selector):
    if not isinstance(selector, str) or not selector or len(selector) > 512:
        raise IcostError('INVALID_ARGUMENTS', 'Asset group must be a non-empty name or stable ID')
    by_id = [g for g in groups if g.get('id') == selector]
    matches = by_id if by_id else [g for g in groups if g.get('title') == selector]
    if not matches:
        raise IcostError('GROUP_NOT_FOUND', f'No asset group matches {selector!r}; run `icost accounts groups`')
    if len(matches) > 1:
        raise IcostError('GROUP_AMBIGUOUS', f'Multiple asset groups match {selector!r}; pass the stable group ID')
    if matches[0].get('status') not in (0, 1):
        raise IcostError('GROUP_NOT_ACTIVE', f'Asset group {matches[0].get("title")!r} is inactive')
    return matches[0]


def parse_account_type(value, *, default=None):
    if value is None:
        return default
    if isinstance(value, bool):
        raise IcostError('INVALID_ACCOUNT_TYPE', 'accountType must be 0..4 or cash/credit/loan/transit/investment')
    if isinstance(value, int):
        if 0 <= value <= 4:
            return value
        raise IcostError('INVALID_ACCOUNT_TYPE', 'accountType must be 0..4')
    if isinstance(value, str):
        text = value.strip()
        if text in ('0', '1', '2', '3', '4'):
            return int(text)
        key = text.casefold()
        if key in ACCOUNT_TYPE_NAMES:
            return ACCOUNT_TYPE_NAMES[key]
    raise IcostError('INVALID_ACCOUNT_TYPE', 'accountType must be 0..4 or cash/credit/loan/transit/investment')


def _parse_deposit_type(value, *, default=None):
    if value is None:
        return default
    if isinstance(value, bool):
        raise IcostError('INVALID_ARGUMENTS', 'depositType must be 0 or 1')
    if isinstance(value, int):
        if value in (0, 1):
            return value
    elif isinstance(value, str) and value.strip() in ('0', '1'):
        return int(value.strip())
    raise IcostError('INVALID_ARGUMENTS', 'depositType must be 0 or 1')


def _core(acct: dict) -> dict:
    return {'id': acct.get('id'), 'title': acct.get('title'), 'currency': acct.get('currency'),
            'rawPrice': acct.get('rawPrice'), 'status': acct.get('status'),
            'archived': acct.get('archived'), 'hidden': acct.get('hidden'),
            'noUsedToRecord': acct.get('noUsedToRecord'), 'accountType': acct.get('accountType'),
            'depositType': acct.get('depositType'), 'preferBookKey': acct.get('preferBookKey'),
            'classifyName': acct.get('classifyName'), 'iconColorHex': acct.get('iconColorHex'),
            'groupId': acct.get('groupId'), 'oldModifyTp': acct.get('modifyTp')}


def project_account(acct: dict) -> dict:
    if acct is None:
        return None
    return {
        'id': acct.get('id'), 'title': acct.get('title'), 'currency': acct.get('currency'),
        'rawPrice': acct.get('rawPrice'), 'status': acct.get('status'),
        'archived': acct.get('archived'), 'hidden': acct.get('hidden'),
        'noUsedToRecord': acct.get('noUsedToRecord'), 'accountType': acct.get('accountType'),
        'depositType': acct.get('depositType'), 'preferBookKey': acct.get('preferBookKey'),
        'classifyName': acct.get('classifyName'), 'iconColorHex': acct.get('iconColorHex'),
        'groupId': acct.get('groupId'), 'modifyTp': acct.get('modifyTp'),
        'syncStatus': acct.get('syncStatus'), 'timestamp': acct.get('timestamp'),
    }


def account_locks(acct: dict) -> dict:
    return {
        'accountName': acct.get('title'), 'price': acct.get('rawPrice'), 'currency': acct.get('currency'),
        'status': acct.get('status'), 'isArchieve': acct.get('archived'), 'isHidden': acct.get('hidden'),
        'noUsedToRecord': acct.get('noUsedToRecord'), 'accountType': acct.get('accountType'),
        'depositType': acct.get('depositType'), 'preferBookKey': acct.get('preferBookKey'),
        'classifyName': acct.get('classifyName'), 'iconColorHex': acct.get('iconColorHex'),
        'groupId': acct.get('groupId'), 'modifyTp': acct.get('modifyTp'),
        'syncStatus': acct.get('syncStatus'), 'timestamp': acct.get('timestamp'),
    }


def _require_active_account(acct):
    if acct.get('status') != 1 or acct.get('archived'):
        raise IcostError('ACCOUNT_NOT_ACTIVE', 'Only active, non-archived accounts can be changed')


def validate_account_logo(logo, account_type, deposit_type):
    logo = catalog().validate_logo(logo)
    if account_type == 2:
        expected = '借入' if deposit_type == 0 else '借出'
        if logo != expected:
            raise IcostError('INVALID_LOGO',
                             f'Borrow/lend accounts (accountType=2, depositType={deposit_type}) must use logo {expected!r}')
    elif logo in ('借入', '借出'):
        raise IcostError('INVALID_LOGO', f'Logo {logo!r} is reserved for accountType=2 borrow/lend accounts')
    return logo


# --------------------------------------------------------------------- sort-row codecs

def _sort_row(row):
    try:
        raw = base64.b64decode(row.get('accountIDs') or '', validate=True)
        pl = plistlib.loads(raw)
    except Exception as error:
        raise IcostError('SORT_PLIST_INVALID', f'Sort row {row.get("id")} accountIDs is not a readable NSKeyedArchiver plist: {error}') from error
    if (not isinstance(pl, dict) or pl.get('$archiver') != 'NSKeyedArchiver' or
            not isinstance(pl.get('$objects'), list) or '$top' not in pl):
        raise IcostError('SORT_PLIST_INVALID', f'Sort row {row.get("id")} accountIDs is not an NSKeyedArchiver archive')
    try:
        root = pl['$objects'][pl['$top']['root'].data]
        if not isinstance(root, dict) or 'NS.objects' not in root:
            raise ValueError('root is not an NSArray')
        arrays = root['NS.objects']
        values = []
        for uid in arrays:
            if not isinstance(uid, plistlib.UID):
                raise ValueError('NS.objects item is not a UID')
            value = pl['$objects'][uid.data]
            if not isinstance(value, str):
                raise ValueError('array item is not a string')
            values.append(value)
    except Exception as error:
        raise IcostError('SORT_PLIST_INVALID', f'Sort row {row.get("id")} accountIDs array is malformed: {error}') from error
    if len(values) != len(set(values)):
        raise IcostError('SORT_PLIST_INVALID', f'Sort row {row.get("id")} accountIDs contains duplicate pKeys')
    try:
        book = json.loads(row.get('bookAccountIDsJson') or '')
    except ValueError as error:
        raise IcostError('SORT_JSON_INVALID', f'Sort row {row.get("id")} bookAccountIDsJson is not valid JSON: {error}') from error
    if not isinstance(book, dict) or any(not isinstance(k, str) or not isinstance(v, list) or
                                         any(not isinstance(x, str) for x in v) for k, v in book.items()):
        raise IcostError('SORT_JSON_INVALID', f'Sort row {row.get("id")} bookAccountIDsJson must map strings to string arrays')
    for key, values_list in book.items():
        if len(values_list) != len(set(values_list)):
            raise IcostError('SORT_JSON_INVALID', f'Sort row {row.get("id")} book list {key!r} contains duplicate pKeys')
    return pl, values, book


def _plist_dumps(pl) -> str:
    return base64.b64encode(plistlib.dumps(pl, fmt=plistlib.FMT_BINARY, sort_keys=False)).decode('ascii')


def _plist_with_order(pl, new_order):
    """Reorder existing UID references in NS.objects, preserving the object table."""
    root = pl['$objects'][pl['$top']['root'].data]
    uids_by_value = {}
    for uid in root['NS.objects']:
        value = pl['$objects'][uid.data]
        uids_by_value.setdefault(value, []).append(uid)
    if sorted(new_order) != sorted(uids_by_value.keys()):
        raise IcostError('INTERNAL_ERROR', 'Sort plist reorder is not a permutation of existing values')
    new_uids = []
    for value in new_order:
        bucket = uids_by_value[value]
        if len(bucket) == 1:
            new_uids.append(bucket[0])
        else:
            new_uids.append(bucket.pop(0))
    root['NS.objects'] = new_uids
    return pl


def _plist_append(pl, pkey):
    root = pl['$objects'][pl['$top']['root'].data]
    existing = [pl['$objects'][uid.data] for uid in root['NS.objects']]
    if pkey in existing:
        return pl
    index = len(pl['$objects'])
    pl['$objects'].append(pkey)
    root['NS.objects'].append(plistlib.UID(index))
    return pl


def _plist_remove(pl, pkey):
    objs = pl['$objects']
    root = objs[pl['$top']['root'].data]
    kept_values = [objs[uid.data] for uid in root['NS.objects'] if objs[uid.data] != pkey]
    class_obj = objs[root['$class'].data]
    new_objs = [
        '$null',
        {'$class': plistlib.UID(len(kept_values) + 2),
         'NS.objects': [plistlib.UID(i + 2) for i in range(len(kept_values))]},
        *kept_values,
        class_obj,
    ]
    return {'$archiver': pl['$archiver'], '$objects': new_objs,
            '$top': {'root': plistlib.UID(1)}, '$version': pl['$version']}


def _book_json_dumps(book) -> str:
    return json.dumps(book, ensure_ascii=False, separators=(',', ':'))


# --------------------------------------------------------------------- context

def load_context(kind, options, reader, realm_path):
    from icost_realm import capture, _raw_capture
    req = {'action': 'writeContext'}
    if kind == 'account-delete':
        if reader is _raw_capture and isinstance(getattr(options, 'account', None), str) and options.account and len(options.account) <= 512:
            return capture({'action': 'writeContext', 'accountSelector': options.account}, reader, realm_path)
        initial = capture({'action': 'writeContext'}, reader, realm_path)
        acct = resolve_account(initial.get('data', {}).get('accounts', []), options.account)
        req['accountId'] = acct['id']
    return capture(req, reader, realm_path)


# --------------------------------------------------------------------- set-logo

def plan_set_logo(options, ctx):
    accounts = ctx.get('accounts', [])
    acct = resolve_account(accounts, options.account)
    _require_active_account(acct)
    logo = getattr(options, 'logo', None)
    color = getattr(options, 'color', None)
    clear_color = bool(getattr(options, 'clear_color', False))
    if logo is None and color is None and not clear_color:
        raise IcostError('INVALID_ARGUMENTS', 'account set-logo needs --logo NAME, --color HEX or --clear-color')
    if clear_color and color is not None:
        raise IcostError('INVALID_ARGUMENTS', '--color and --clear-color are mutually exclusive')
    cat = catalog()
    new_logo = (validate_account_logo(logo, acct.get('accountType'), acct.get('depositType'))
                if logo is not None else acct.get('classifyName'))
    if logo is None and acct.get('accountType') == 2:
        validate_account_logo(new_logo, acct.get('accountType'), acct.get('depositType'))
    if clear_color:
        new_color = None
    elif color is not None:
        # An explicit empty string restores the stored empty-string convention
        # (live accounts use both "" and null); hex values are validated.
        new_color = '' if color == '' else cat.validate_color(color)
    else:
        new_color = acct.get('iconColorHex')
    changed = {}
    if new_logo != acct.get('classifyName'):
        changed['classifyName'] = new_logo
    if (new_color or None) != (acct.get('iconColorHex') or None):
        changed['iconColorHex'] = new_color
    if not changed:
        raise IcostError('NOTHING_TO_CHANGE', 'Account already uses that logo/color')
    now = now_ms()
    sets = dict(changed)
    sets['modifyTp'] = now
    sets['syncStatus'] = 0
    after = project_account(acct)
    after.update(changed)
    after['modifyTp'] = now
    after['syncStatus'] = 0
    payload = {'kind': 'account-set-logo', 'targetId': acct['id'], 'before': _core(acct),
               'after': {**_core(acct), **changed}}
    changes = [{'field': field, 'from': acct.get(field), 'to': value} for field, value in changed.items()]
    warnings = ['iCost caches account logo/color fields; restart iCost (--restart-app) and verify the asset page',
                'only the dedicated test account may be used for live sync tests']
    return {
        'kind': 'account-set-logo', 'targetId': acct['id'], 'target': {'type': 'account', 'id': acct['id']},
        'planHash': _plan_hash(payload), 'before': project_account(acct), 'after': after,
        'changes': changes, 'warnings': warnings,
        'writer': {'op': 'tx', 'ops': [tx_update('ICAssetModel', acct['id'], account_locks(acct), sets)]},
        'readbackRequest': {},
        'check': {'action': 'update-account', 'account': after},
    }


# --------------------------------------------------------------------- move-group

def plan_move_group(options, ctx):
    accounts = ctx.get('accounts', [])
    groups = ctx.get('assetGroups', [])
    acct = resolve_account(accounts, options.account)
    _require_active_account(acct)
    if getattr(options, 'none', False) and getattr(options, 'group', None) is not None:
        raise IcostError('INVALID_ARGUMENTS', '--group and --none are mutually exclusive')
    if not getattr(options, 'none', False) and getattr(options, 'group', None) is None:
        raise IcostError('INVALID_ARGUMENTS', 'account move-group requires --group GROUP or --none')
    if getattr(options, 'none', False):
        target_id, target_title = None, None
    else:
        group = resolve_asset_group(groups, options.group)
        target_id, target_title = group['id'], group['title']
    if (acct.get('groupId') or None) == target_id:
        raise IcostError('NOTHING_TO_CHANGE', 'Account is already in that group')
    now = now_ms()
    sets = {'groupId': target_id, 'modifyTp': now, 'syncStatus': 0}
    after = project_account(acct)
    after['groupId'] = target_id
    after['modifyTp'] = now
    after['syncStatus'] = 0
    payload = {'kind': 'account-move-group', 'targetId': acct['id'], 'before': _core(acct),
               'after': {**_core(acct), 'groupId': target_id}}
    warnings = ['iCost caches asset groups (accountsArray); restart iCost (--restart-app) and verify the new group',
                'groupId=null means the automatic grouping by accountType/depositType']
    return {
        'kind': 'account-move-group', 'targetId': acct['id'], 'target': {'type': 'account', 'id': acct['id']},
        'planHash': _plan_hash(payload), 'before': project_account(acct), 'after': after,
        'changes': [{'field': 'groupId', 'from': acct.get('groupId'), 'to': target_id}],
        'warnings': warnings,
        'writer': {'op': 'tx', 'ops': [tx_update('ICAssetModel', acct['id'], account_locks(acct), sets)]},
        'readbackRequest': {},
        'check': {'action': 'update-account', 'account': after, 'targetGroup': {
            'id': target_id, 'title': target_title}},
    }


# --------------------------------------------------------------------- create

def plan_create(options, ctx):
    accounts = ctx.get('accounts', [])
    books = ctx.get('books', [])
    groups = ctx.get('assetGroups', [])
    sort_rows = ctx.get('sortRows') or []
    name = _validate_account_name(options.name)
    duplicate = [a for a in accounts if a.get('title') == name]
    if duplicate:
        raise IcostError('ACCOUNT_NAME_DUPLICATE', 'Another account (including hidden/archived accounts) already uses that name')
    currency = currency_code(getattr(options, 'currency', None) or 'CNY')
    acct_type = parse_account_type(getattr(options, 'account_type', None), default=0)
    deposit = _parse_deposit_type(getattr(options, 'deposit_type', None), default=DEFAULT_DEPOSIT[acct_type])
    if acct_type == 0 and deposit != 1:
        raise IcostError('INVALID_ACCOUNT_TYPE', 'accountType 0 (cash/fund) requires depositType 1')
    if acct_type == 1 and deposit != 0:
        raise IcostError('INVALID_ACCOUNT_TYPE', 'accountType 1 (credit) requires depositType 0')
    if acct_type in (3, 4) and deposit != 1:
        raise IcostError('INVALID_ACCOUNT_TYPE', f'accountType {acct_type} requires depositType 1 (observed iCost layout)')
    cat = catalog()
    logo = getattr(options, 'logo', None) or '其他银行'
    logo = validate_account_logo(logo, acct_type, deposit)
    color = cat.validate_color(getattr(options, 'color', None)) if getattr(options, 'color', None) is not None else None
    if getattr(options, 'no_group', False) and getattr(options, 'group', None) is not None:
        raise IcostError('INVALID_ARGUMENTS', '--group and --no-group are mutually exclusive')
    group_id = None
    group = None
    if getattr(options, 'group', None) is not None:
        group = resolve_asset_group(groups, options.group)
        group_id = group['id']
    balance_raw = getattr(options, 'balance', None)
    if balance_raw is None:
        balance_text = '0'
        try:
            balance_text, _ = fixed_amount('0', currency, allow_zero=True)
        except IcostError:
            pass
    else:
        balance_text, _ = fixed_amount(balance_raw, currency, allow_zero=True, allow_negative=True)
    if not sort_rows:
        raise IcostError('SORT_ROWS_MISSING', 'No ICAssetSortModel modelType=0 row exists; refusing to create an account that would be invisible')
    decoded_rows = []
    for row in sort_rows:
        pl, values, book = _sort_row(row)
        decoded_rows.append({'row': row, 'plist': pl, 'values': values, 'book': book})
    explicit_id = getattr(options, 'account_id', None)
    if explicit_id is not None:
        if not isinstance(explicit_id, str) or not UUID_RE.fullmatch(explicit_id):
            raise IcostError('INVALID_ARGUMENTS', '--id must be an uppercase UUID')
        if any(a.get('id') == explicit_id for a in accounts):
            raise IcostError('DUPLICATE_PKEY', f'An account with pKey {explicit_id} already exists')
        pkey = explicit_id
    else:
        seed = {'kind': 'account-create', 'name': name, 'currency': currency, 'accountType': acct_type,
                'depositType': deposit, 'classifyName': logo, 'iconColorHex': color,
                'groupId': group_id, 'price': balance_text}
        pkey = _deterministic_pkey('account', seed)
    now = now_ms()
    create_fields = {
        **ASSET_DEFAULTS, 'modifyTp': now, 'syncStatus': 0, 'timestamp': 0.0,
        'depositType': deposit, 'accountType': acct_type, 'price': balance_text,
        'classifyName': logo, 'accountName': name, 'iconColorHex': color,
        'currency': currency, 'groupId': group_id, 'borrowStartTp': now,
    }
    ops = [tx_create('ICAssetModel', pkey, create_fields)]
    sort_expected = []
    sort_changes = []
    for decoded in decoded_rows:
        row = decoded['row']
        new_values = list(decoded['values'])
        pl = decoded['plist']
        if pkey not in new_values:
            pl = _plist_append(pl, pkey)
            new_values = new_values + [pkey]
        new_book = {}
        for key, values_list in decoded['book'].items():
            new_book[key] = values_list if pkey in values_list else values_list + [pkey]
        new_account_ids = _plist_dumps(pl)
        new_book_json = _book_json_dumps(new_book)
        if new_values == decoded['values'] and new_book == decoded['book']:
            continue
        locks = {'accountIDs': row.get('accountIDs'), 'bookAccountIDsJson': row.get('bookAccountIDsJson'),
                 'modifyTp': row.get('modifyTp'), 'timestamp': row.get('timestamp'),
                 'syncStatus': row.get('syncStatus')}
        ops.append(tx_update('ICAssetSortModel', row['id'], locks, {
            'accountIDs': new_account_ids, 'bookAccountIDsJson': new_book_json,
            'modifyTp': now, 'timestamp': now, 'syncStatus': 0}))
        sort_changes.append({'id': row['id'], 'before': {'accountIDs': decoded['values'],
                                                         'book': decoded['book']},
                             'after': {'accountIDs': new_values, 'book': new_book}})
        sort_expected.append({'id': row['id'], 'accountIDs': new_values, 'book': new_book,
                              'modifyTp': now, 'timestamp': now, 'syncStatus': 0})
    if not sort_expected:
        raise IcostError('SORT_ROWS_UNCHANGED', 'New account pKey is already present in every sort row; nothing to append')
    new_account = {
        'id': pkey, 'title': name, 'currency': currency, 'rawPrice': balance_text, 'status': 1,
        'archived': False, 'hidden': False, 'noUsedToRecord': False, 'accountType': acct_type,
        'depositType': deposit, 'preferBookKey': None, 'classifyName': logo,
        'iconColorHex': color, 'groupId': group_id, 'modifyTp': now, 'syncStatus': 0, 'timestamp': 0.0,
    }
    payload = {'kind': 'account-create', 'targetId': pkey,
               'before': {'sortRowIds': [r['id'] for r in sort_expected]},
               'after': {'account': {k: new_account[k] for k in ('id', 'title', 'currency', 'accountType',
                                                                 'depositType', 'classifyName', 'iconColorHex',
                                                                 'groupId', 'rawPrice')},
                         'sortRows': [{'id': s['id'], 'accountCount': len(s['accountIDs']),
                                       'bookCounts': {k: len(v) for k, v in s['book'].items()}}
                                      for s in sort_expected]}}
    warnings = ['account create is clone-verified only (not live-verified); account archive/delete are not implemented',
                f'Appended {pkey} to accountIDs and every bookAccountIDsJson list in all {len(sort_expected)} modelType=0 sort row(s)',
                'iCost caches the account list; restart iCost (--restart-app) and verify the account, its logo and initial balance',
                'accountIDs plist keeps its original NSKeyedArchiver object table; only the NS.objects UID order grows by one entry']
    if balance_text != '0':
        warnings.append(f'Initial balance {balance_text} {currency} is written directly; iCost recalculates balances from records on launch')
    return {
        'kind': 'account-create', 'targetId': pkey, 'target': {'type': 'account', 'id': pkey},
        'planHash': _plan_hash(payload),
        'before': {'accountCount': len(accounts), 'sortRows': [
            {'id': d['row']['id'], 'accountIDs': d['values'], 'book': d['book']} for d in decoded_rows]},
        'after': {'account': project_account(new_account),
                  'sortRows': [{k: v for k, v in s.items() if k not in ('modifyTp', 'timestamp')}
                               for s in sort_expected]},
        'changes': [{'field': 'created', 'from': None, 'to': {k: new_account[k] for k in (
            'id', 'title', 'currency', 'accountType', 'depositType', 'classifyName', 'iconColorHex',
            'groupId', 'rawPrice')}}] + [
            {'field': 'sortRow', 'sortRowId': c['id'],
             'from': {'accountCount': len(c['before']['accountIDs'])},
             'to': {'accountCount': len(c['after']['accountIDs'])}} for c in sort_changes],
        'warnings': warnings,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {},
        'check': {'action': 'create-account', 'account': new_account, 'sortRows': sort_expected},
    }


# --------------------------------------------------------------------- reorder

def _parse_account_order(raw, candidates, accounts_by_id):
    if not isinstance(raw, str) or not raw.strip():
        raise IcostError('INVALID_ORDER', '--order must list every candidate account exactly once')
    parts = [part.strip() for part in raw.split(',')]
    if any(not part for part in parts):
        raise IcostError('INVALID_ORDER', '--order contains an empty item')
    by_title = {}
    for cid in candidates:
        title = accounts_by_id[cid].get('title')
        by_title.setdefault(title, []).append(cid)
    ordered, seen = [], set()
    for part in parts:
        if part in accounts_by_id and part in candidates:
            cid = part
        else:
            matches = by_title.get(part, [])
            if len(matches) != 1:
                raise IcostError('INVALID_ORDER',
                                 f'--order item {part!r} does not match a unique account in the candidate scope')
            cid = matches[0]
        if cid in seen:
            raise IcostError('INVALID_ORDER', f'--order repeats account {accounts_by_id[cid].get("title")!r}')
        seen.add(cid)
        ordered.append(cid)
    missing = [cid for cid in candidates if cid not in seen]
    if missing:
        names = ', '.join((accounts_by_id.get(cid) or {}).get('title', cid) for cid in missing[:10])
        raise IcostError('INVALID_ORDER', f'--order is incomplete; missing {len(missing)} account(s): {names}')
    return ordered


def plan_reorder(options, ctx):
    accounts = ctx.get('accounts', [])
    books = ctx.get('books', [])
    sort_rows = ctx.get('sortRows') or []
    if not sort_rows:
        raise IcostError('SORT_ROWS_MISSING', 'No ICAssetSortModel modelType=0 row exists to reorder')
    accounts_by_id = {a['id']: a for a in accounts}
    decoded_rows = []
    all_row_ids = set()
    for row in sort_rows:
        pl, values, book = _sort_row(row)
        unknown = [x for x in values if x not in accounts_by_id]
        for key, values_list in book.items():
            unknown += [x for x in values_list if x not in accounts_by_id]
        if unknown:
            raise IcostError('SORT_LIST_UNKNOWN_ACCOUNT',
                             f'Sort row {row.get("id")} references account pKey(s) absent from ICAssetModel: {", ".join(sorted(set(unknown))[:5])}; refusing to reorder')
        decoded_rows.append({'row': row, 'plist': pl, 'values': values, 'book': book})
        all_row_ids.update(values)
        for values_list in book.values():
            all_row_ids.update(values_list)
    book_key = None
    book_title = None
    if getattr(options, 'book', None) is not None:
        raw_book = options.book
        if raw_book == 'default':
            book_key, book_title = 'default', 'default'
        else:
            if not books:
                raise IcostError('BOOK_NOT_FOUND', 'No books available in snapshot')
            from icost_categories import resolve_book
            from icost_requests import is_default_book
            b = resolve_book(books, raw_book)
            if is_default_book(b):
                book_key, book_title = 'default', b.get('title') or 'default'
            else:
                book_key, book_title = b['id'], b['title']
        candidates = []
        seen = set()
        for d in decoded_rows:
            for cid in d['book'].get(book_key, []):
                if cid not in seen:
                    seen.add(cid)
                    candidates.append(cid)
        if not candidates:
            raise IcostError('BOOK_ORDER_MISSING', f'No sort row contains a bookAccountIDsJson list for {raw_book!r}')
    else:
        candidates = [a['id'] for a in accounts]
    ordered = _parse_account_order(options.order, candidates, accounts_by_id)
    now = now_ms()
    ops, expected_rows, before_rows, changes = [], [], [], []
    excluded = [cid for cid in candidates if cid not in all_row_ids]
    for d in decoded_rows:
        row = d['row']
        values = d['values']
        if book_key is None:
            new_values = [cid for cid in ordered if cid in set(values)]
            if len(new_values) != len(values):
                raise IcostError('SORT_LIST_UNKNOWN_ACCOUNT', f'Sort row {row.get("id")} accountIDs has values outside the candidate scope')
            new_book = {}
            for key, values_list in d['book'].items():
                membership = set(values_list)
                new_list = [cid for cid in ordered if cid in membership]
                if len(new_list) != len(values_list):
                    raise IcostError('SORT_LIST_UNKNOWN_ACCOUNT', f'Sort row {row.get("id")} book list {key!r} has values outside the candidate scope')
                new_book[key] = new_list
        else:
            new_values = list(values)
            new_book = dict(d['book'])
            if book_key in d['book']:
                membership = set(d['book'][book_key])
                new_list = [cid for cid in ordered if cid in membership]
                if len(new_list) != len(d['book'][book_key]):
                    raise IcostError('SORT_LIST_UNKNOWN_ACCOUNT', f'Sort row {row.get("id")} book list {book_key!r} has values outside the candidate scope')
                new_book[book_key] = new_list
        if new_values == values and new_book == d['book']:
            continue
        pl = d['plist']
        if new_values != values:
            pl = _plist_with_order(pl, new_values)
        new_account_ids = _plist_dumps(pl) if new_values != values else row.get('accountIDs')
        new_book_json = _book_json_dumps(new_book) if new_book != d['book'] else row.get('bookAccountIDsJson')
        locks = {'accountIDs': row.get('accountIDs'), 'bookAccountIDsJson': row.get('bookAccountIDsJson'),
                 'modifyTp': row.get('modifyTp'), 'timestamp': row.get('timestamp'),
                 'syncStatus': row.get('syncStatus')}
        ops.append(tx_update('ICAssetSortModel', row['id'], locks, {
            'accountIDs': new_account_ids, 'bookAccountIDsJson': new_book_json,
            'modifyTp': now, 'timestamp': now, 'syncStatus': 0}))
        before_rows.append({'id': row['id'], 'accountIDs': values, 'book': d['book']})
        expected_rows.append({'id': row['id'], 'accountIDs': new_values, 'book': new_book,
                              'modifyTp': now, 'timestamp': now, 'syncStatus': 0})
        changes.append({'field': 'reorder', 'sortRowId': row['id'],
                        'from': {'accountIDs': values, 'book': d['book']},
                        'to': {'accountIDs': new_values, 'book': new_book}})
    if not ops:
        raise IcostError('NOTHING_TO_CHANGE', 'Account order is already identical in every modelType=0 sort row')
    scope = {'mode': 'book', 'bookKey': book_key, 'bookTitle': book_title} if book_key is not None else {
        'mode': 'global', 'bookKey': None, 'bookTitle': None}
    payload = {'kind': 'account-reorder', 'scope': scope,
               'before': [{'id': r['id'], 'accountIDs': r['accountIDs'], 'book': r['book']} for r in before_rows],
               'after': [{'id': r['id'], 'accountIDs': r['accountIDs'], 'book': r['book']} for r in expected_rows]}
    warnings = [f'Reordered {len(ops)} modelType=0 sort row(s) in one transaction; restart iCost (--restart-app) and verify the account order',
                'Each existing sort list keeps its membership; the order is applied relative to each list']
    if book_key is not None:
        warnings.append(f'Only bookAccountIDsJson[{book_key!r}] was changed; accountIDs and other book lists are untouched')
    if excluded:
        warnings.append('Accounts absent from every sort list are not added or reordered: ' +
                        ', '.join(accounts_by_id.get(cid, {}).get('title', cid) for cid in excluded))
    return {
        'kind': 'account-reorder', 'targetId': 'account-sort', 'target': {'type': 'account-sort', 'id': None},
        'planHash': _plan_hash(payload),
        'before': {'scope': scope, 'candidateCount': len(candidates), 'candidates': [
            {'id': cid, 'title': accounts_by_id[cid].get('title')} for cid in candidates],
            'order': ordered, 'sortRows': before_rows},
        'after': {'scope': scope, 'order': ordered, 'sortRows': [
            {'id': r['id'], 'accountIDs': r['accountIDs'], 'book': r['book']} for r in expected_rows]},
        'changes': changes, 'warnings': warnings,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {},
        'check': {'action': 'reorder-accounts', 'sortRows': expected_rows},
    }


# --------------------------------------------------------------------- archive / unarchive / delete

def _project_archive_account(acct: dict) -> dict:
    base = project_account(acct)
    base['isNoCount'] = bool(acct.get('isNoCount'))
    base['isHiddenCount'] = bool(acct.get('isHiddenCount'))
    return base


def _archive_locks(acct: dict) -> dict:
    locks = account_locks(acct)
    locks['isNoCount'] = bool(acct.get('isNoCount'))
    locks['isHiddenCount'] = bool(acct.get('isHiddenCount'))
    return locks


def plan_archive(options, ctx):
    accounts = ctx.get('accounts', [])
    acct = resolve_account(accounts, options.account)
    if acct.get('status') != 1:
        raise IcostError('ACCOUNT_NOT_ACTIVE', 'Only status=1 accounts can be archived')
    if acct.get('archived'):
        raise IcostError('NOTHING_TO_CHANGE', 'Account is already archived')
    no_count_flag = bool(getattr(options, 'no_count', False))
    count_flag = bool(getattr(options, 'count', False))
    if no_count_flag and count_flag:
        raise IcostError('INVALID_ARGUMENTS', '--no-count and --count are mutually exclusive')
    if acct.get('hidden'):
        # iCost archieveAsset:notCount: sets isHiddenCount = !notCount when isHidden=true
        new_no_count = bool(acct.get('isNoCount'))
        new_hidden_count = False if no_count_flag else (True if count_flag else bool(acct.get('isHiddenCount')))
    else:
        new_no_count = True if no_count_flag else (False if count_flag else bool(acct.get('isNoCount')))
        new_hidden_count = bool(acct.get('isHiddenCount'))
    now = now_ms()
    sets = {'isArchieve': True, 'modifyTp': now, 'syncStatus': 0}
    if new_no_count != bool(acct.get('isNoCount')):
        sets['isNoCount'] = new_no_count
    if new_hidden_count != bool(acct.get('isHiddenCount')):
        sets['isHiddenCount'] = new_hidden_count
    before = _project_archive_account(acct)
    after = dict(before)
    after.update({'archived': True, 'isNoCount': new_no_count, 'isHiddenCount': new_hidden_count,
                  'modifyTp': now, 'syncStatus': 0})
    changes = [{'field': 'archived', 'from': False, 'to': True}]
    if 'isNoCount' in sets:
        changes.append({'field': 'isNoCount', 'from': before['isNoCount'], 'to': new_no_count})
    if 'isHiddenCount' in sets:
        changes.append({'field': 'isHiddenCount', 'from': before['isHiddenCount'], 'to': new_hidden_count})
    payload = {'kind': 'account-archive', 'targetId': acct['id'], 'before': _core(acct),
               'after': {**_core(acct), 'archived': True, 'isNoCount': new_no_count,
                         'isHiddenCount': new_hidden_count}}
    warnings = ['Archived accounts cannot be used for new records in iCost; restart iCost (--restart-app) to refresh UI and sync']
    if new_no_count:
        warnings.append('isNoCount=true excludes this account from total asset statistics')
    return {
        'kind': 'account-archive', 'targetId': acct['id'], 'target': {'type': 'account', 'id': acct['id']},
        'planHash': _plan_hash(payload), 'before': before, 'after': after,
        'changes': changes, 'warnings': warnings,
        'writer': {'op': 'tx', 'ops': [tx_update('ICAssetModel', acct['id'], _archive_locks(acct), sets)]},
        'readbackRequest': {},
        'check': {'action': 'archive-account', 'account': after},
    }


def plan_unarchive(options, ctx):
    accounts = ctx.get('accounts', [])
    acct = resolve_account(accounts, options.account)
    if acct.get('status') != 1:
        raise IcostError('ACCOUNT_NOT_ACTIVE', 'Only status=1 accounts can be unarchived')
    if not acct.get('archived'):
        raise IcostError('NOTHING_TO_CHANGE', 'Account is not archived')
    count_flag = bool(getattr(options, 'count', False))
    if acct.get('hidden'):
        new_no_count = bool(acct.get('isNoCount'))
        new_hidden_count = True if count_flag else bool(acct.get('isHiddenCount'))
    else:
        new_no_count = False if count_flag else bool(acct.get('isNoCount'))
        new_hidden_count = bool(acct.get('isHiddenCount'))
    now = now_ms()
    sets = {'isArchieve': False, 'modifyTp': now, 'syncStatus': 0}
    if new_no_count != bool(acct.get('isNoCount')):
        sets['isNoCount'] = new_no_count
    if new_hidden_count != bool(acct.get('isHiddenCount')):
        sets['isHiddenCount'] = new_hidden_count
    before = _project_archive_account(acct)
    after = dict(before)
    after.update({'archived': False, 'isNoCount': new_no_count, 'isHiddenCount': new_hidden_count,
                  'modifyTp': now, 'syncStatus': 0})
    changes = [{'field': 'archived', 'from': True, 'to': False}]
    if 'isNoCount' in sets:
        changes.append({'field': 'isNoCount', 'from': before['isNoCount'], 'to': new_no_count})
    if 'isHiddenCount' in sets:
        changes.append({'field': 'isHiddenCount', 'from': before['isHiddenCount'], 'to': new_hidden_count})
    payload = {'kind': 'account-unarchive', 'targetId': acct['id'], 'before': _core(acct),
               'after': {**_core(acct), 'archived': False, 'isNoCount': new_no_count,
                         'isHiddenCount': new_hidden_count}}
    warnings = ['Unarchived account; restart iCost (--restart-app) to refresh UI and sync']
    return {
        'kind': 'account-unarchive', 'targetId': acct['id'], 'target': {'type': 'account', 'id': acct['id']},
        'planHash': _plan_hash(payload), 'before': before, 'after': after,
        'changes': changes, 'warnings': warnings,
        'writer': {'op': 'tx', 'ops': [tx_update('ICAssetModel', acct['id'], _archive_locks(acct), sets)]},
        'readbackRequest': {},
        'check': {'action': 'archive-account', 'account': after},
    }


def plan_delete(options, ctx):
    accounts = ctx.get('accounts', [])
    acct = resolve_account(accounts, options.account)
    if acct.get('status') != 1:
        raise IcostError('ACCOUNT_NOT_ACTIVE', 'Only status=1 accounts can be deleted')
    balance = _decimal_or_none(acct.get('rawPrice'))
    if balance is None:
        raise IcostError('ACCOUNT_BALANCE_UNREADABLE', 'Account rawPrice is unreadable; refusing to delete')
    if balance != Decimal(0):
        raise IcostError('ACCOUNT_NONZERO_BALANCE',
                         f'Account {acct["title"]!r} has non-zero balance {acct["rawPrice"]} {acct["currency"]}; settle or zero it before deleting')
    template_refs = ctx.get('accountTemplateRefs') or []
    if template_refs:
        raise IcostError('ACCOUNT_IN_USE_TEMPLATE',
                         f'Account {acct["title"]!r} is referenced by {len(template_refs)} regular/installment template(s); remove them in iCost first')
    refs = ctx.get('accountRefs') or []
    keep_records = bool(getattr(options, 'keep_records', False))
    delete_anchors = bool(getattr(options, 'delete_anchors', False))
    if keep_records and delete_anchors:
        raise IcostError('INVALID_ARGUMENTS', 'Cannot combine --keep-records and --delete-anchors')
    if refs and not keep_records and not delete_anchors:
        raise IcostError('ACCOUNT_IN_USE',
                         f'Account {acct["title"]!r} still has {len(refs)} active record(s); migrate/delete them first or pass --keep-records for plain records')
    detach_records = []
    delete_anchor_records = []
    if refs and delete_anchors:
        if acct.get('accountType') == 2:
            raise IcostError('ACCOUNT_IN_USE_COMPLEX',
                             'Borrow/lend accounts with active records cannot be deleted with --delete-anchors')
        for r in refs:
            if r.get('type') != 2 or r.get('accountId') != acct['id'] or r.get('fromAccountId') or r.get('toAccountId'):
                raise IcostError('ACCOUNT_IN_USE_COMPLEX',
                                 f'Record {r.get("id")} (type={r.get("type")}) is not a pure type=2 anchor on this account; cannot use --delete-anchors')
            delete_anchor_records.append(r)
    elif refs and keep_records:
        if acct.get('accountType') == 2:
            raise IcostError('ACCOUNT_IN_USE_COMPLEX',
                             'Borrow/lend accounts with active records cannot be deleted with --keep-records')
        for r in refs:
            if r.get('type') not in (0, 1) or r.get('fromAccountId') == acct['id'] or r.get('toAccountId') == acct['id']:
                raise IcostError('ACCOUNT_IN_USE_COMPLEX',
                                 f'Record {r.get("id")} (type={r.get("type")}) is a transfer/anchor/complex record that cannot be safely detached with --keep-records')
            fc = r.get('financialContext') or {}
            if fc.get('feeInAssetPkey') == acct['id'] or fc.get('discountInAssetPkey') == acct['id']:
                raise IcostError('ACCOUNT_IN_USE_COMPLEX',
                                 f'Record {r.get("id")} references this account as fee/discount asset and cannot be detached with --keep-records')
            if r.get('accountId') == acct['id']:
                detach_records.append(r)

    sort_rows = ctx.get('sortRows') or []
    now = now_ms()
    ops = [tx_update('ICAssetModel', acct['id'], account_locks(acct),
                     {'status': 2, 'syncStatus': 0, 'modifyTp': now})]
    for r in detach_records:
        ops.append(tx_update('ICRecordModel', r['id'], _record_lock_fields(r),
                             {'accountID': None, 'modifyTp': now, 'syncStatus': 0}))
    for r in delete_anchor_records:
        ops.append(tx_update('ICRecordModel', r['id'], _record_lock_fields(r),
                             {'status': 2, 'modifyTp': now, 'syncStatus': 0}))
    sort_expected = []
    for row in sort_rows:
        pl, values, book = _sort_row(row)
        new_values = [x for x in values if x != acct['id']]
        new_book = {k: [x for x in v if x != acct['id']] for k, v in book.items()}
        if new_values == values and new_book == book:
            continue
        if new_values != values:
            pl = _plist_remove(pl, acct['id'])
        new_account_ids = _plist_dumps(pl) if new_values != values else row.get('accountIDs')
        new_book_json = _book_json_dumps(new_book) if new_book != book else row.get('bookAccountIDsJson')
        locks = {'accountIDs': row.get('accountIDs'), 'bookAccountIDsJson': row.get('bookAccountIDsJson'),
                 'modifyTp': row.get('modifyTp'), 'timestamp': row.get('timestamp'),
                 'syncStatus': row.get('syncStatus')}
        ops.append(tx_update('ICAssetSortModel', row['id'], locks, {
            'accountIDs': new_account_ids, 'bookAccountIDsJson': new_book_json,
            'modifyTp': now, 'timestamp': now, 'syncStatus': 0}))
        sort_expected.append({'id': row['id'], 'accountIDs': new_values, 'book': new_book,
                              'modifyTp': now, 'timestamp': now, 'syncStatus': 0})

    before = project_account(acct)
    after = dict(before)
    after.update({'status': 2, 'modifyTp': now, 'syncStatus': 0})
    changes = [{'field': 'status', 'from': acct.get('status'), 'to': 2}]
    if detach_records:
        changes.append({'field': 'detachedRecordCount', 'from': len(detach_records), 'to': 0})
    if delete_anchor_records:
        changes.append({'field': 'deletedAnchorCount', 'from': len(delete_anchor_records), 'to': 0})
    if sort_expected:
        changes.append({'field': 'sortRowsCleaned', 'from': len(sort_expected), 'to': 0})
    payload = {'kind': 'account-delete', 'targetId': acct['id'], 'before': _core(acct),
               'detachedRecordIds': [r['id'] for r in detach_records],
               'deletedAnchorIds': [r['id'] for r in delete_anchor_records],
               'sortRowIds': [s['id'] for s in sort_expected]}
    warnings = ['Soft delete sets ICAssetModel.status=2, syncStatus=0 and modifyTp=now; with iCloud sync ON iCost purges the row on next launch',
                'Account pKey is also removed from all modelType=0 ICAssetSortModel rows in the same transaction']
    if detach_records:
        warnings.append(f'--keep-records detached accountID=null on {len(detach_records)} plain record(s)')
    if delete_anchor_records:
        warnings.append(f'--delete-anchors soft-deleted {len(delete_anchor_records)} type=2 balance anchor(s)')
    rec_ids = [r['id'] for r in (detach_records + delete_anchor_records)[:5000]]
    return {
        'kind': 'account-delete', 'targetId': acct['id'], 'target': {'type': 'account', 'id': acct['id']},
        'planHash': _plan_hash(payload), 'before': before, 'after': after,
        'changes': changes, 'warnings': warnings,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'accountId': acct['id'],
                            **({'recordIds': rec_ids} if rec_ids else {})},
        'check': {'action': 'delete-account', 'account': after,
                  'detachedRecordIds': [r['id'] for r in detach_records],
                  'deletedAnchorIds': [r['id'] for r in delete_anchor_records],
                  'sortRows': sort_expected},
    }


# --------------------------------------------------------------------- verifiers

def _cmp(expected, actual, fields, prefix=''):
    diffs = []
    for field in fields:
        exp, got = expected.get(field), (actual or {}).get(field)
        if field in ('modifyTp', 'timestamp') and isinstance(exp, (int, float)) and isinstance(got, (int, float)):
            equal = float(exp) == float(got)
        else:
            equal = exp == got
        if not equal:
            diffs.append({'field': prefix + field, 'expected': exp, 'actual': got})
    return diffs


def _verify_sort_rows(expected_rows, data):
    diffs = []
    rows = {row['id']: row for row in data.get('sortRows', [])}
    for expected in expected_rows:
        row = rows.get(expected['id'])
        if row is None:
            diffs.append({'field': f'sortRow.{expected["id"]}', 'expected': 'present', 'actual': None})
            continue
        try:
            _pl, values, book = _sort_row(row)
        except IcostError as error:
            diffs.append({'field': f'sortRow.{expected["id"]}.decode', 'expected': 'valid', 'actual': str(error)})
            continue
        if values != expected['accountIDs']:
            diffs.append({'field': f'sortRow.{expected["id"]}.accountIDs', 'expected': expected['accountIDs'],
                          'actual': values})
        if book != expected['book']:
            diffs.append({'field': f'sortRow.{expected["id"]}.bookAccountIDsJson',
                          'expected': expected['book'], 'actual': book})
        if 'modifyTp' in expected:
            diffs += _cmp(expected, row, ('modifyTp', 'timestamp', 'syncStatus'),
                          prefix=f'sortRow.{expected["id"]}.')
    return diffs


def verify(plan, data):
    check = plan['check']
    action = check['action']
    if action == 'update-account':
        expected = check['account']
        actual = next((a for a in data.get('accounts', []) if a.get('id') == expected['id']), None)
        diffs = []
        if actual is None:
            diffs.append({'field': 'account', 'expected': expected['id'], 'actual': None})
        else:
            diffs += _cmp(expected, actual, PROJECT_FIELDS)
            if check.get('targetGroup') and check['targetGroup']['id'] is not None:
                group = next((g for g in data.get('assetGroups', []) if g.get('id') == check['targetGroup']['id']), None)
                if group is None or group.get('title') != check['targetGroup']['title']:
                    diffs.append({'field': 'targetGroup', 'expected': check['targetGroup'], 'actual': group})
        return not diffs, {'account': actual}, diffs
    if action == 'create-account':
        expected = check['account']
        actual = next((a for a in data.get('accounts', []) if a.get('id') == expected['id']), None)
        diffs = []
        if actual is None:
            diffs.append({'field': 'account', 'expected': expected['id'], 'actual': None})
        else:
            diffs += _cmp(expected, actual, PROJECT_FIELDS)
            duplicates = [a['id'] for a in data.get('accounts', [])
                          if a.get('id') != actual['id'] and a.get('title') == actual.get('title')]
            if duplicates:
                diffs.append({'field': 'accountNameUniqueness', 'expected': 'unique', 'actual': duplicates})
        diffs += _verify_sort_rows(check['sortRows'], data)
        return not diffs, {'account': actual, 'sortRowCount': len(data.get('sortRows', []))}, diffs
    if action == 'archive-account':
        expected = check['account']
        actual = next((a for a in data.get('accounts', []) if a.get('id') == expected['id']), None)
        diffs = []
        if actual is None:
            diffs.append({'field': 'account', 'expected': expected['id'], 'actual': None})
        else:
            diffs += _cmp(expected, actual, (*PROJECT_FIELDS, 'isNoCount', 'isHiddenCount'))
        return not diffs, {'account': actual}, diffs
    if action == 'delete-account':
        expected = check['account']
        actual = next((a for a in data.get('accounts', []) if a.get('id') == expected['id']), None)
        diffs = []
        if actual is None:
            diffs.append({'field': 'account', 'expected': expected['id'], 'actual': None})
        else:
            diffs += _cmp(expected, actual, ('status', 'syncStatus', 'modifyTp'))
        record_map = data.get('recordMap') or {}
        for rid in check.get('detachedRecordIds') or []:
            r = record_map.get(rid)
            if r is None or r.get('accountId') is not None or r.get('syncStatus') != 0:
                diffs.append({'field': f'detachedRecord.{rid}', 'expected': None, 'actual': r})
        for rid in check.get('deletedAnchorIds') or []:
            r = record_map.get(rid)
            if r is None or r.get('status') != 2 or r.get('syncStatus') != 0:
                diffs.append({'field': f'deletedAnchor.{rid}', 'expected': 2, 'actual': r})
        diffs += _verify_sort_rows(check.get('sortRows') or [], data)
        return not diffs, {'account': actual, 'detachedCount': len(check.get('detachedRecordIds') or [])}, diffs
    if action == 'reorder-accounts':
        diffs = _verify_sort_rows(check['sortRows'], data)
        states = [{'id': r['id'], 'accountIDs': r['accountIDs'], 'bookCounts': {k: len(v) for k, v in r['book'].items()}}
                  for r in check['sortRows']]
        return not diffs, {'sortRows': states}, diffs
    raise IcostError('INTERNAL_ERROR', f'Unknown account verification action: {action}')


PLANNERS = {
    'account-create': plan_create,
    'account-set-logo': plan_set_logo,
    'account-move-group': plan_move_group,
    'account-reorder': plan_reorder,
    'account-archive': plan_archive,
    'account-unarchive': plan_unarchive,
    'account-delete': plan_delete,
}
KINDS = set(PLANNERS)


def plan(kind, options, ctx):
    fn = PLANNERS.get(kind)
    if fn is None:
        raise IcostError('INVALID_ARGUMENTS', f'Unsupported account plan kind: {kind}')
    return fn(options, ctx)
