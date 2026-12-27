"""Accounting templates (`ICTempleteModel`), read-only image attachments (`ICImageRecordModel`),
and read-only system/sync metadata tables (v1.0).

Verified against iCost 4.7.0 (schema 25101000101, Realm format 23):
  * `ICTempleteModel` (`ICTemplateManager addTemplateModel:completion:` / `deleteTemplate:`):
      - `status=0` active, `status=2` soft-deleted; `sourceType=0` user template
        (`sourceType=1` is linked to `PSRegularAccountingModel`).
      - `index` auto-increments past existing active templates of the same `type`.
      - Full-auto guarded CRUD: `template list/show/create/edit/delete`.
  * `ICImageRecordModel` + `ICRecordModel.imageKeys` (`ICImageOSSUploader.swift` /
    `ICRemoteFileOSSUploader+Token.swift`):
      - Read-only `images list/show`.
      - Offline image writes are explicitly blocked (`IMAGE_WRITE_UNSUPPORTED`): ARM64
        disassembly proves `ICImageOSSUploader` uploads to Qiniu CDN
        (`http://imgcdn.icostapp.com`) using remote `qnk` keys (`makeUploadToken(forKey:)`)
        and `ICRemoteFileOSSUploader+Token` fetches Tencent COS STS credentials from
        `https://serverless.icostapp.com/api/backupfile/token`.
  * System tables (`ICUserModel`, `ICVipMembershipModel`, `ICUserDefaultSyncModel`,
    `ICMutipleBookDefaultStyleModel`, `ICICloudDataModel`, `ICImportHistoryModel`,
    `ICRecordBudgeModel`, `ICRecordDefaultBudgeModel`, `PSNewRecordTypeSnapshot`,
    `ICBaseSyncModel`, `PSSyncRecord`):
      - Read-only `system tables / settings / profile`.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import re

from icost_currencies import currency_code
from icost_reader import IcostError
from icost_realm import _plan_hash, fixed_amount, tx_create, tx_update
from icost_reconcile import _parse_date_range
from icost_reimburse import _deterministic_pkey
from icost_requests import (TIMEZONE, active_books, active_categories, categories_for_book,
                            is_default_book, resolve, resolve_book_ref, same_book_id)
import icost_realm as _realm_module


def now_ms():
    return _realm_module.now_ms()


UUID_RE = re.compile(r'^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$')
KINDS = ('template-create', 'template-edit', 'template-delete')


# --------------------------------------------------------------------------- template read-only

def _project_template(row: dict, books_by_id: dict, categories_by_id: dict, accounts_by_id: dict) -> dict:
    rtype = row.get('type') or 0
    rtype_name = {0: 'expense', 1: 'income', 3: 'transfer'}.get(rtype, f'type({rtype})')
    bid = row.get('bookId') or None
    cid = row.get('categoryId') or None
    aid = row.get('accountId') or None
    fid = row.get('fromAccountId') or None
    tid = row.get('toAccountId') or None
    return {
        'id': row['id'],
        'templateName': row.get('templateName'),
        'type': rtype,
        'typeName': rtype_name,
        'sourceType': row.get('sourceType') or 0,
        'amount': row.get('price'),
        'currency': row.get('currency'),
        'feePrice': row.get('feePrice'),
        'discountPrice': row.get('discountPrice'),
        'bookId': bid,
        'book': (books_by_id.get(bid) or {}).get('title') if bid else None,
        'categoryId': cid,
        'category': (categories_by_id.get(cid) or {}).get('title') if cid else row.get('categoryIconTitle'),
        'categoryIconTitle': row.get('categoryIconTitle'),
        'categoryIconName': row.get('categoryIconName'),
        'accountId': aid,
        'account': (accounts_by_id.get(aid) or {}).get('title') if aid else None,
        'fromAccountId': fid,
        'fromAccount': (accounts_by_id.get(fid) or {}).get('title') if fid else None,
        'toAccountId': tid,
        'toAccount': (accounts_by_id.get(tid) or {}).get('title') if tid else None,
        'remark': row.get('remark'),
        'canClaim': bool(row.get('canClaim')),
        'index': row.get('index') or 0,
        'isHidden': bool(row.get('isHidden')),
        'status': row.get('status'),
        'syncStatus': row.get('syncStatus'),
        'modifyTp': row.get('modifyTp'),
    }


def _resolve_template(items: list[dict], selector: str, *, include_deleted: bool = False) -> dict:
    scoped = [t for t in items if include_deleted or t.get('status') != 2]
    by_id = [t for t in scoped if t.get('id') == selector]
    if len(by_id) == 1:
        return by_id[0]
    by_name = [t for t in scoped if t.get('templateName') == selector]
    if len(by_name) == 1:
        return by_name[0]
    if len(by_name) > 1:
        raise IcostError('AMBIGUOUS_TARGET', f'Multiple templates match {selector!r}; pass stable ID')
    raise IcostError('TEMPLATE_NOT_FOUND', f'No template found for {selector!r}')


def format_template_list(data: dict, *, book: str | None = None, plan_type: str = 'all',
                         include_all: bool = False) -> dict:
    if plan_type not in ('all', 'expense', 'income', 'transfer'):
        raise IcostError('INVALID_ARGUMENTS', f'Unsupported template type filter: {plan_type}')
    books_by_id = {b['id']: b for b in data.get('books', [])}
    accounts_by_id = {a['id']: a for a in data.get('accounts', [])}
    categories_by_id = {c['id']: c for c in data.get('categories', [])}
    selected_book = resolve_book_ref(active_books(data.get('books', [])), book) if book else None
    book_id = (None if is_default_book(selected_book) else selected_book['id']) if selected_book else None
    type_map = {'expense': 0, 'income': 1, 'transfer': 3}

    items = []
    for row in data.get('items', []):
        if not include_all:
            if row.get('status') == 2 or row.get('isHidden') or row.get('sourceType') == 1:
                continue
        proj = _project_template(row, books_by_id, categories_by_id, accounts_by_id)
        if selected_book is not None and not same_book_id(proj.get('bookId'), book_id):
            continue
        if plan_type != 'all' and proj.get('type') != type_map[plan_type]:
            continue
        items.append(proj)
    items.sort(key=lambda x: (x.get('type') or 0, x.get('index') or 0, x['id']))
    return {'readOnly': True, 'items': items, 'summary': {'total': len(items)}}


def format_template_show(data: dict, selector: str) -> dict:
    books_by_id = {b['id']: b for b in data.get('books', [])}
    accounts_by_id = {a['id']: a for a in data.get('accounts', [])}
    categories_by_id = {c['id']: c for c in data.get('categories', [])}
    row = _resolve_template(data.get('items', []), selector, include_deleted=True)
    return {'readOnly': True, 'item': _project_template(row, books_by_id, categories_by_id, accounts_by_id)}


# --------------------------------------------------------------------------- template write context / plan / verify

def load_context(kind, options, reader, realm_path):
    from icost_realm import capture
    return capture({'action': 'writeContext', 'includeTemplates': True}, reader, realm_path)


def _next_available_pkey(tag: str, seed: dict, existing: set[str]) -> str:
    attempt = 0
    while True:
        payload = seed if attempt == 0 else {**seed, '_attempt': attempt}
        cand = _deterministic_pkey(tag, payload)
        if cand not in existing:
            existing.add(cand)
            return cand
        attempt += 1


def _active_non_debt_account(accounts: list[dict], selector: str, currency: str | None, book_id: str | None) -> dict:
    candidates = [a for a in accounts if a.get('status') == 1 and not a.get('archived')
                  and not a.get('hidden') and not a.get('noUsedToRecord')
                  and a.get('accountType') != 2]
    acct = resolve(candidates, selector)
    acur = acct.get('currency') or 'CNY'
    if currency is not None and acur != currency:
        raise IcostError('ACCOUNT_CURRENCY_MISMATCH', f'Account currency {acur} must equal {currency}')
    if book_id:
        scope = acct.get('preferBookKey')
        if scope not in (None, '') and (not isinstance(scope, str) or book_id not in scope.split(',')):
            raise IcostError('ACCOUNT_BOOK_MISMATCH', 'Account book scope does not include the target book')
    return acct


def _plan_template_create(options, ctx: dict) -> dict:
    name = (options.name or '').strip()
    if not name or '\n' in name or '\r' in name or len(name) > 100:
        raise IcostError('INVALID_ARGUMENTS', 'Template --name must be 1..100 single-line characters')
    rtype_name = getattr(options, 'record_type', 'expense') or 'expense'
    if rtype_name not in ('expense', 'income', 'transfer'):
        raise IcostError('INVALID_ARGUMENTS', '--type must be expense, income, or transfer')
    rtype = {'expense': 0, 'income': 1, 'transfer': 3}[rtype_name]

    existing_templates = ctx.get('templates') or []
    for t in existing_templates:
        if t.get('status') != 2 and (t.get('templateName') or '').casefold() == name.casefold():
            raise IcostError('DUPLICATE_TEMPLATE_NAME', f'Template {name!r} already exists')

    book = resolve_book_ref(active_books(ctx.get('books', [])), options.book) if getattr(options, 'book', None) else None
    book_id = None if (book is None or is_default_book(book)) else book['id']
    scope_book_id = ('default' if is_default_book(book) else book['id']) if book else None
    accounts = ctx.get('accounts', [])

    cur = currency_code(options.currency) if getattr(options, 'currency', None) else None
    cat = None
    acct = from_acct = to_acct = None
    if rtype in (0, 1):
        if getattr(options, 'category', None):
            if not book:
                raise IcostError('INVALID_ARGUMENTS', '--book is required when specifying --category')
            cats = categories_for_book(ctx.get('categories', []), book_id, record_type=rtype, active_only=True)
            cat = resolve(cats, options.category)
        if getattr(options, 'account', None):
            acct = _active_non_debt_account(accounts, options.account, cur, scope_book_id)
            cur = cur or (acct.get('currency') or 'CNY')
    else:
        if getattr(options, 'from_account', None):
            from_acct = _active_non_debt_account(accounts, options.from_account, cur, scope_book_id)
            cur = cur or (from_acct.get('currency') or 'CNY')
        if getattr(options, 'to_account', None):
            to_acct = _active_non_debt_account(accounts, options.to_account, cur, scope_book_id)
            cur = cur or (to_acct.get('currency') or 'CNY')
        if from_acct and to_acct and from_acct['id'] == to_acct['id']:
            raise IcostError('INVALID_ARGUMENTS', '--from-account and --to-account must differ')

    cur = cur or 'CNY'
    amt_text = None
    if getattr(options, 'amount', None) is not None:
        amt_text, amt_dec = fixed_amount(options.amount, cur, allow_zero=True)
        if amt_dec < 0:
            raise IcostError('INVALID_AMOUNT', 'Template --amount cannot be negative')

    fee_text = None
    if getattr(options, 'fee', None) is not None:
        fee_text, fee_dec = fixed_amount(options.fee, cur, allow_zero=True)
        if fee_dec < 0:
            raise IcostError('INVALID_AMOUNT', 'Template --fee cannot be negative')
    discount_text = None
    if getattr(options, 'discount', None) is not None:
        discount_text, disc_dec = fixed_amount(options.discount, cur, allow_zero=True)
        if disc_dec < 0:
            raise IcostError('INVALID_AMOUNT', 'Template --discount cannot be negative')

    note = getattr(options, 'note', '') or ''
    if '\n' in note or '\r' in note or len(note) > 300:
        raise IcostError('INVALID_NOTE', 'Note must be a single line up to 300 characters')

    same_type_indices = [t.get('index') or 0 for t in existing_templates if t.get('status') != 2 and t.get('type') == rtype]
    next_index = (max(same_type_indices) + 1) if same_type_indices else 0

    existing_pkeys = {t['id'] for t in existing_templates if t.get('id')}
    explicit_id = getattr(options, 'template_id', None)
    if explicit_id is not None:
        if not UUID_RE.fullmatch(explicit_id):
            raise IcostError('INVALID_ARGUMENTS', '--id must be an uppercase UUID')
        if explicit_id in existing_pkeys:
            raise IcostError('DUPLICATE_PKEY', f'Template ID already exists: {explicit_id}')
        pkey = explicit_id
    else:
        pkey = _next_available_pkey('template', {
            'name': name, 'type': rtype, 'book': book_id, 'cat': cat['id'] if cat else None,
            'amt': amt_text, 'cur': cur,
        }, existing_pkeys)

    now = now_ms()
    fields = {
        'modifyTp': now, 'syncStatus': 0, 'status': 0, 'timestamp': now,
        'type': rtype, 'sourceType': 0, 'templateName': name, 'price': amt_text,
        'typeIconName': cat['imageName'] if cat else None,
        'typeIconTitle': cat['title'] if cat else None,
        'typePkey': cat['id'] if cat else None,
        'remark': note, 'currency': cur,
        'feePrice': fee_text, 'discountPrice': discount_text,
        'mutipleBookPkey': book_id,
        'accountID': acct['id'] if acct else None,
        'fromAccountID': from_acct['id'] if from_acct else None,
        'toAccountID': to_acct['id'] if to_acct else None,
        'recordArchivedString': None,
        'canClaim': bool(getattr(options, 'claim', False)) and rtype == 0,
        'index': next_index,
        'isHidden': bool(getattr(options, 'hidden', False)),
    }
    ops = [tx_create('ICTempleteModel', pkey, fields)]
    payload = {'kind': 'template-create', 'pKey': pkey, 'name': name, 'type': rtype, 'price': amt_text}
    return {
        'kind': 'template-create',
        'targetId': pkey,
        'target': {'type': 'template', 'id': pkey},
        'planHash': _plan_hash(payload),
        'before': None,
        'after': {'id': pkey, 'templateName': name, 'type': rtype, 'amount': amt_text,
                  'currency': cur, 'index': next_index, 'status': 0, 'syncStatus': 0},
        'changes': [{'field': 'ICTempleteModel', 'from': None, 'to': pkey}],
        'warnings': [],
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'templateId': pkey},
        'checkTemplate': {'id': pkey, 'templateName': name, 'type': rtype, 'price': amt_text,
                          'currency': cur, 'index': next_index, 'status': 0, 'syncStatus': 0, 'modifyTp': now},
    }


def _plan_template_edit(options, ctx: dict) -> dict:
    templates = ctx.get('templates') or []
    target = _resolve_template(templates, options.target, include_deleted=False)
    cur = target.get('currency') or 'CNY'
    updates = {}
    expect = {
        'status': target.get('status'),
        'templateName': target.get('templateName'),
        'modifyTp': target.get('modifyTp'),
        'syncStatus': target.get('syncStatus'),
    }
    if getattr(options, 'name', None) is not None:
        nm = options.name.strip()
        if not nm or '\n' in nm or '\r' in nm or len(nm) > 100:
            raise IcostError('INVALID_ARGUMENTS', 'Template --name must be 1..100 single-line characters')
        for t in templates:
            if t['id'] != target['id'] and t.get('status') != 2 and (t.get('templateName') or '').casefold() == nm.casefold():
                raise IcostError('DUPLICATE_TEMPLATE_NAME', f'Template {nm!r} already exists')
        updates['templateName'] = nm
    if getattr(options, 'amount', None) is not None:
        amt_text, amt_dec = fixed_amount(options.amount, cur, allow_zero=True)
        if amt_dec < 0:
            raise IcostError('INVALID_AMOUNT', 'Template --amount cannot be negative')
        updates['price'] = amt_text
    if getattr(options, 'note', None) is not None:
        if '\n' in options.note or '\r' in options.note or len(options.note) > 300:
            raise IcostError('INVALID_NOTE', 'Note must be a single line up to 300 characters')
        updates['remark'] = options.note
    if getattr(options, 'fee', None) is not None:
        fee_text, fee_dec = fixed_amount(options.fee, cur, allow_zero=True)
        if fee_dec < 0:
            raise IcostError('INVALID_AMOUNT', 'Template --fee cannot be negative')
        updates['feePrice'] = fee_text
    if getattr(options, 'discount', None) is not None:
        disc_text, disc_dec = fixed_amount(options.discount, cur, allow_zero=True)
        if disc_dec < 0:
            raise IcostError('INVALID_AMOUNT', 'Template --discount cannot be negative')
        updates['discountPrice'] = disc_text
    if getattr(options, 'claim', False) and getattr(options, 'no_claim', False):
        raise IcostError('INVALID_ARGUMENTS', 'Cannot combine --claim and --no-claim')
    if getattr(options, 'claim', False):
        if target.get('type') != 0:
            raise IcostError('INVALID_ARGUMENTS', '--claim only applies to expense templates')
        updates['canClaim'] = True
    elif getattr(options, 'no_claim', False):
        updates['canClaim'] = False
    if getattr(options, 'hidden', False) and getattr(options, 'visible', False):
        raise IcostError('INVALID_ARGUMENTS', 'Cannot combine --hidden and --visible')
    if getattr(options, 'hidden', False):
        updates['isHidden'] = True
    elif getattr(options, 'visible', False):
        updates['isHidden'] = False
    if not updates:
        raise IcostError('NO_CHANGES', 'No template fields specified to edit')

    now = now_ms()
    updates['modifyTp'] = now
    updates['syncStatus'] = 0
    ops = [tx_update('ICTempleteModel', target['id'], expect, updates)]
    payload = {'kind': 'template-edit', 'id': target['id'],
               'updates': {k: v for k, v in updates.items() if k != 'modifyTp'}}
    return {
        'kind': 'template-edit',
        'targetId': target['id'],
        'target': {'type': 'template', 'id': target['id']},
        'planHash': _plan_hash(payload),
        'before': {'id': target['id'], 'templateName': target.get('templateName'), 'price': target.get('price')},
        'after': {'id': target['id'], **{k: v for k, v in updates.items()}},
        'changes': [{'field': k, 'from': target.get(k if k != 'price' else 'price'), 'to': v}
                    for k, v in updates.items() if k not in ('modifyTp', 'syncStatus')],
        'warnings': [],
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'templateId': target['id']},
        'checkUpdates': {'id': target['id'], **updates},
    }


def _plan_template_delete(options, ctx: dict) -> dict:
    templates = ctx.get('templates') or []
    target = _resolve_template(templates, options.target, include_deleted=False)
    expect = {
        'status': target.get('status'),
        'templateName': target.get('templateName'),
        'modifyTp': target.get('modifyTp'),
        'syncStatus': target.get('syncStatus'),
    }
    now = now_ms()
    updates = {'status': 2, 'modifyTp': now, 'syncStatus': 0}
    ops = [tx_update('ICTempleteModel', target['id'], expect, updates)]
    payload = {'kind': 'template-delete', 'id': target['id'], 'status': 2}
    return {
        'kind': 'template-delete',
        'targetId': target['id'],
        'target': {'type': 'template', 'id': target['id']},
        'planHash': _plan_hash(payload),
        'before': {'id': target['id'], 'templateName': target.get('templateName'), 'status': target.get('status')},
        'after': {'id': target['id'], 'status': 2, 'syncStatus': 0},
        'changes': [{'field': 'status', 'from': target.get('status'), 'to': 2}],
        'warnings': ['Soft-deleting ICTempleteModel (status=2, syncStatus=0)'],
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'templateId': target['id']},
        'checkUpdates': {'id': target['id'], **updates},
    }


def plan(kind, options, ctx: dict) -> dict:
    if kind == 'template-create':
        return _plan_template_create(options, ctx)
    if kind == 'template-edit':
        return _plan_template_edit(options, ctx)
    if kind == 'template-delete':
        return _plan_template_delete(options, ctx)
    raise IcostError('INVALID_ARGUMENTS', f'Unsupported template write kind: {kind}')


def verify(plan_data: dict, rb_data: dict):
    got = rb_data.get('template')
    diffs = []
    if not got:
        diffs.append({'field': 'template', 'expected': plan_data['targetId'], 'actual': None})
        return False, {'template': None}, diffs
    expected = plan_data.get('checkTemplate') or plan_data.get('checkUpdates') or {}
    for k, ev in expected.items():
        gv = got.get(k)
        if isinstance(ev, float) or isinstance(gv, float):
            eq = isinstance(ev, (int, float)) and isinstance(gv, (int, float)) and float(ev) == float(gv)
        else:
            eq = ev == gv
        if not eq:
            diffs.append({'field': k, 'expected': ev, 'actual': gv})
    return not diffs, {'template': got}, diffs


# --------------------------------------------------------------------------- read-only: images & system tables

def format_images_list(data: dict, *, book: str | None = None,
                       from_date: str | None = None, to_date: str | None = None) -> dict:
    from_ms, to_ms = _parse_date_range(from_date, to_date)
    books_by_id = {b['id']: b for b in data.get('books', [])}
    accounts_by_id = {a['id']: a for a in data.get('accounts', [])}
    categories_by_id = {c['id']: c for c in data.get('categories', [])}
    image_models = {m['id']: m for m in data.get('imageModels', [])}
    selected_book = resolve_book_ref(active_books(data.get('books', [])), book) if book else None
    book_id = (None if is_default_book(selected_book) else selected_book['id']) if selected_book else None

    items = []
    for r in data.get('records', []):
        ts = r.get('timestamp') or 0
        if selected_book is not None and not same_book_id(r.get('bookId'), book_id):
            continue
        if from_ms is not None and ts < from_ms:
            continue
        if to_ms is not None and ts >= to_ms:
            continue
        keys = [k.strip() for k in str(r.get('imageKeys') or '').split(',') if k.strip()]
        entries = []
        for k in keys:
            if k.startswith('http'):
                entries.append({'key': k, 'storage': 'remote-qiniu-oss', 'localImageModel': None})
            else:
                entries.append({'key': k, 'storage': 'local-realm-image', 'localImageModel': image_models.get(k)})
        bid = r.get('bookId') or None
        aid = r.get('accountId') or None
        cid = r.get('categoryId') or None
        items.append({
            'recordId': r['id'],
            'type': r.get('type'),
            'amount': r.get('amount'),
            'currency': r.get('currency'),
            'book': (books_by_id.get(bid) or {}).get('title') if bid else None,
            'account': (accounts_by_id.get(aid) or {}).get('title') if aid else None,
            'category': (categories_by_id.get(cid) or {}).get('title') if cid else r.get('categoryIconTitle'),
            'date': dt.datetime.fromtimestamp(ts / 1000, TIMEZONE).strftime('%Y-%m-%d'),
            'hasInlineImagesData': bool(r.get('hasImagesData')),
            'imageKeys': keys,
            'attachments': entries,
        })

    return {
        'readOnly': True,
        'writePolicy': 'read-only (offline image writes refused: IMAGE_WRITE_UNSUPPORTED)',
        'binaryEvidence': {
            'ossUploader': '_TtC5iCost18ICImageOSSUploader (iCost/ICImageOSSUploader.swift): Qiniu CDN http://imgcdn.icostapp.com + remote qnk + makeUploadToken(forKey:)',
            'stsToken': '_TtC5iCost28ICRemoteFileOSSUploaderToken (iCost/ICRemoteFileOSSUploader+Token.swift): Tencent QCloudCOSXML + https://serverless.icostapp.com/api/backupfile/token',
        },
        'imageModels': list(image_models.values()),
        'records': items,
        'summary': {
            'imageModelCount': len(image_models),
            'recordWithImagesCount': len(items),
        },
    }


def format_images_show(data: dict, target: str) -> dict:
    listing = format_images_list(data)
    for rec in listing['records']:
        if rec['recordId'] == target or target in rec['imageKeys']:
            return {'readOnly': True, 'kind': 'record-attachment', 'item': rec}
    for m in listing['imageModels']:
        if m['id'] == target:
            return {'readOnly': True, 'kind': 'image-model', 'item': m}
    raise IcostError('IMAGE_NOT_FOUND', f'No image model or record attachment found for {target!r}')


def format_system_view(data: dict, section: str) -> dict:
    if section == 'tables':
        return {
            'readOnly': True,
            'tableCounts': data.get('tableCounts', []),
            'tableTotal': len(data.get('tableCounts', [])),
        }
    if section == 'settings':
        return {
            'readOnly': True,
            'userDefaults': data.get('userDefaults', []),
            'defaultStyles': data.get('defaultStyles', []),
        }
    if section == 'profile':
        return {
            'readOnly': True,
            'users': data.get('users', []),
            'vipMemberships': data.get('vipMemberships', []),
            'icloudBackups': data.get('icloudBackups', []),
            'importHistory': data.get('importHistory', []),
        }
    raise IcostError('INVALID_ARGUMENTS', f'Unsupported system section: {section}')
