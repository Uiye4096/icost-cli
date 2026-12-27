"""Guarded single-transaction batch rollback and batch edit (v0.9).

Both commands use `bin/icost-realm-writer tx` so every record mutation and
post-anchor account balance update commits atomically in a single Realm write
transaction, require `--plan-hash` on `--confirm`, back up the full `Data`
directory, and verify every affected record/account via fresh readback:
  * `batch rollback <batch-id>`: resolves active simple type=0/1 records belonging
    to `<batch-id>` (matching `icost-cli:import_<batch-id>_rN`, `icost-cli:<batch-id>`,
    or request IDs stored in the local `imports` journal), soft-deletes them
    (`status=2, syncStatus=0, modifyTp=now`), and reverses post-anchor account
    `rawPrice` deltas using each account's latest `type=2` anchor.
  * `batch edit`: reclassifies (`--category`), moves records to another active
    book (`--book`, resolving `--category` in the target book and refreshing the
    record's `typeIconTitle`/`typeIconName` snapshot), appends notes
    (`--append-note`), edits tags (`--add-tag`, `--remove-tag`, `--tags`,
    `--clear-tags`), or toggles `--no-count`/`--count`/`--no-budget`/`--budget`
    across a `--batch-id` or explicit `--ids`/`--id`/`--ids-file` list of active
    simple type=0/1 records.  `--ids-file` combined with `--book` raises the
    single-transaction cap to 5000 records (like `--strip-marker`) so a large
    cross-book migration commits with one backup per batch.
"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from icost_currencies import CURRENCY_DIGITS
from icost_reader import IcostError
from icost_realm import (_apply_tags_edit, _convert_amount, _decimal_or_none,
                         _marker_prefix, _plan_hash, _record_lock_fields, _strip_marker_prefix,
                         ensure_simple_record, project_record, tx_update)
from icost_reconcile import _quantize, account_latest_anchor, is_after_anchor
from icost_requests import (TEST_ID, TEST_NAME, active_books, active_categories,
                            categories_for_book, is_default_book, is_default_book_id,
                            request_id, resolve, resolve_book_ref, same_book_id)
import icost_realm as _realm_module


def now_ms():
    return _realm_module.now_ms()


KINDS = ('batch-rollback', 'batch-edit')
MAX_BATCH_SIZE = 50
MAX_STRIP_MARKER_BATCH_SIZE = 5000
MAX_EXTENDED_BATCH_SIZE = 5000


def _validate_batch_id(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise IcostError('INVALID_BATCH_ID', 'A non-empty batch ID is required')
    bid = value.strip()
    request_id(bid)
    if len(bid) > 40:
        raise IcostError('INVALID_BATCH_ID', 'Batch IDs are limited to 40 characters')
    return bid


def _journal_request_ids(batch_id: str, directory: Path | None) -> list[str]:
    if directory is None:
        return []
    db_path = Path(directory) / 'operations.sqlite3'
    if not db_path.is_file() or db_path.is_symlink() or Path(directory).is_symlink():
        return []
    try:
        conn = sqlite3.connect(db_path.resolve().as_uri() + '?mode=ro', uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return []
    try:
        has_tbl = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='imports'").fetchone()
        if not has_tbl:
            return []
        row = conn.execute('SELECT manifest FROM imports WHERE batch_id=?', (batch_id,)).fetchone()
        if row is None:
            return []
        manifest = json.loads(row['manifest'])
        ids = [r.get('requestId') for r in manifest.get('rows', []) if isinstance(r.get('requestId'), str) and r.get('requestId')]
        return ids[:500]
    except (sqlite3.Error, ValueError, TypeError):
        return []
    finally:
        conn.close()


def _read_ids_file(path_raw: str) -> list[str]:
    p = Path(path_raw).expanduser()
    if p.is_symlink():
        raise IcostError('INVALID_ARGUMENTS', f'--ids-file must not be a symlink: {path_raw}')
    if not p.is_file():
        raise IcostError('INVALID_ARGUMENTS', f'--ids-file does not exist or is not a regular file: {path_raw}')
    try:
        content = p.read_text(encoding='utf-8')
    except OSError as error:
        raise IcostError('INVALID_ARGUMENTS', f'Cannot read --ids-file: {error}') from error
    tokens: list[str] = []
    for line in content.splitlines():
        s = line.strip()
        if not s or s.startswith('#'):
            continue
        for part in s.split(','):
            tok = part.strip()
            if tok:
                tokens.append(tok)
    if not tokens:
        raise IcostError('INVALID_ARGUMENTS', '--ids-file contains no record IDs')
    return tokens


def _parse_id_list(options) -> list[str]:
    ids_raw = getattr(options, 'ids', None)
    ids_file = getattr(options, 'ids_file', None)
    id_items = getattr(options, 'id', None) or []
    out: list[str] = []
    seen = set()
    if ids_raw is not None:
        for part in str(ids_raw).split(','):
            tok = part.strip()
            if not tok:
                raise IcostError('INVALID_ARGUMENTS', '--ids contains an empty record ID')
            if tok not in seen:
                seen.add(tok)
                out.append(tok)
    if ids_file is not None:
        for tok in _read_ids_file(ids_file):
            if tok not in seen:
                seen.add(tok)
                out.append(tok)
    for item in id_items:
        tok = str(item).strip()
        if not tok:
            raise IcostError('INVALID_ARGUMENTS', '--id must be non-empty')
        if tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def _effective_edit_limit(options) -> int:
    if bool(getattr(options, 'strip_marker', False)):
        return MAX_STRIP_MARKER_BATCH_SIZE
    book = getattr(options, 'book', None)
    if getattr(options, 'ids_file', None) is not None and isinstance(book, str) and book.strip():
        return MAX_EXTENDED_BATCH_SIZE
    return MAX_BATCH_SIZE


def _account_allows_book(account: dict | None, target_book_id: str | None) -> bool:
    """Mirror record edit's account book-scope guard (preferBookKey)."""
    scope = (account or {}).get('preferBookKey')
    if scope in (None, ''):
        return True
    if not isinstance(scope, str):
        return False
    tokens = scope.split(',')
    if is_default_book_id(target_book_id):
        return any(tok in ('default', '') for tok in tokens)
    return target_book_id in tokens


# --------------------------------------------------------------------------- context

def load_context_with_dir(kind, options, reader, realm_path, directory=None):
    from icost_realm import capture
    if kind == 'batch-rollback':
        bid = _validate_batch_id(options.batch_id)
        req_ids = _journal_request_ids(bid, directory)
        req = {'action': 'writeContext', 'batchId': bid}
        if req_ids:
            req['batchRequestIds'] = req_ids
        return capture(req, reader, realm_path)

    # batch-edit
    bid = getattr(options, 'batch_id', None)
    id_list = _parse_id_list(options)
    if bid is not None and id_list:
        raise IcostError('INVALID_ARGUMENTS', '--batch-id and --ids/--ids-file/--id are mutually exclusive')
    if bid is None and not id_list:
        raise IcostError('INVALID_ARGUMENTS', 'batch edit requires --batch-id or --ids/--ids-file/--id')
    if bid is not None:
        bid = _validate_batch_id(bid)
        req_ids = _journal_request_ids(bid, directory)
        req = {'action': 'writeContext', 'batchId': bid}
        if req_ids:
            req['batchRequestIds'] = req_ids
        return capture(req, reader, realm_path)
    limit = _effective_edit_limit(options)
    if len(id_list) > limit:
        raise IcostError('BATCH_TOO_LARGE', f'Batch edit is limited to {limit} records (got {len(id_list)})')
    return capture({'action': 'writeContext', 'recordIds': id_list}, reader, realm_path)


def load_context(kind, options, reader, realm_path):
    return load_context_with_dir(kind, options, reader, realm_path, None)


# --------------------------------------------------------------------------- helpers

def _resolve_batch_targets(options, ctx, *, action: str) -> tuple[str, list[dict]]:
    limit = _effective_edit_limit(options) if action == 'edit' else MAX_BATCH_SIZE
    bid = getattr(options, 'batch_id', None)
    if bid is not None:
        bid = _validate_batch_id(bid)
        records = [r for r in (ctx.get('batchRecords') or []) if r.get('status') in (0, 1)]
        if not records:
            raise IcostError('BATCH_NOT_FOUND', f'No active records found for batch ID {bid!r}')
        if len(records) > limit:
            raise IcostError('BATCH_TOO_LARGE',
                             f'Batch {bid!r} has {len(records)} active records (max {limit})')
        source_label = f'batch:{bid}'
    else:
        id_list = _parse_id_list(options)
        if not id_list:
            raise IcostError('INVALID_ARGUMENTS', 'Provide --batch-id or --ids/--ids-file/--id')
        if len(id_list) > limit:
            raise IcostError('BATCH_TOO_LARGE', f'Batch is limited to {limit} records (got {len(id_list)})')
        rec_map = ctx.get('recordMap') or {}
        records = []
        for rid in id_list:
            rec = rec_map.get(rid)
            if rec is None:
                raise IcostError('NOT_FOUND', f'Record {rid!r} was not found')
            if rec.get('status') not in (0, 1):
                raise IcostError('RECORD_NOT_ACTIVE', f'Record {rid!r} is not active (status={rec.get("status")})')
            records.append(rec)
        source_label = f'ids:{len(records)}'

    for rec in records:
        try:
            ensure_simple_record(rec, action)
        except IcostError as error:
            raise IcostError('BATCH_UNSUPPORTED_RECORD',
                             f'Record {rec["id"]} cannot be batch-{action}ed: {error}') from error
    return source_label, records


# --------------------------------------------------------------------------- batch rollback

def plan_rollback(options, ctx):
    bid = _validate_batch_id(options.batch_id)
    _, records = _resolve_batch_targets(options, ctx, action='rollback')

    accounts_by_id = {a['id']: a for a in ctx.get('accounts', [])}
    currency_rates = ctx.get('currencyRates')
    now = now_ms()

    ops = []
    changes = []
    warnings = [
        f'Batch rollback soft-deletes {len(records)} active simple record(s) (status=2, syncStatus=0) in one tx',
        'Pre-anchor records (on or before latest type=2 anchor) keep account rawPrice unchanged',
    ]

    acct_deltas: dict[str, Decimal] = {}
    pre_anchor_skipped = 0
    affected_records = []

    for rec in records:
        proj = project_record(rec, ctx)
        expect = _record_lock_fields(rec)
        ops.append(tx_update('ICRecordModel', rec['id'], expect,
                             {'status': 2, 'syncStatus': 0, 'modifyTp': now}))
        changes.append({'field': f'record:{rec["id"]}:status', 'from': rec.get('status'), 'to': 2})

        aid = rec.get('accountId') or None
        after_anchor = False
        delta_acct = None
        if aid and aid in accounts_by_id:
            acct = accounts_by_id[aid]
            acur = acct.get('currency') or 'CNY'
            anchor = account_latest_anchor(ctx, aid)
            after_anchor = is_after_anchor(rec.get('timestamp') or 0, rec['id'], anchor)
            if after_anchor:
                conv_amt, _ = _convert_amount_decimal(rec, acur, currency_rates)
                if conv_amt is None:
                    raise IcostError('UNSUPPORTED_CURRENCY',
                                     f'Cannot convert record {rec["id"]} ({rec.get("currency")}) to account {acct.get("title")} ({acur})')
                # Reversing expense (type=0) adds +amt; reversing income (type=1) subtracts -amt.
                rev = conv_amt if rec.get('type') == 0 else -conv_amt
                acct_deltas[aid] = acct_deltas.get(aid, Decimal(0)) + rev
                delta_acct = _quantize(rev, acur)
            else:
                pre_anchor_skipped += 1
                delta_acct = '0'

        affected_records.append({
            **proj,
            'afterAnchor': after_anchor if aid else None,
            'accountDelta': delta_acct,
        })

    expect_account_prices = {}
    account_impact = []
    for aid, delta in sorted(acct_deltas.items()):
        acct = accounts_by_id[aid]
        acur = acct.get('currency') or 'CNY'
        raw_dec = _decimal_or_none(acct.get('rawPrice'))
        if raw_dec is None:
            raise IcostError('ACCOUNT_BALANCE_UNREADABLE', f'Account {acct.get("title")} rawPrice is unreadable')
        new_price = _quantize(raw_dec + delta, acur) if delta != 0 else acct['rawPrice']
        if delta != 0:
            ops.append(tx_update('ICAssetModel', aid, {'price': acct['rawPrice']}, {'price': new_price}))
            changes.append({'field': f'account:{acct["title"]}:rawPrice', 'from': acct['rawPrice'], 'to': new_price})
        expect_account_prices[aid] = new_price
        account_impact.append({
            'accountId': aid, 'account': acct.get('title'), 'currency': acur,
            'rawPriceBefore': acct['rawPrice'], 'delta': _quantize(delta, acur),
            'projectedRawPrice': new_price,
        })

    before = {
        'batchId': bid,
        'recordCount': len(affected_records),
        'records': affected_records,
    }
    after = {
        'batchId': bid,
        'rolledBackCount': len(affected_records),
        'preAnchorSkippedCount': pre_anchor_skipped,
        'status': 2,
        'modifyTp': now,
        'recordIds': [r['id'] for r in records],
    }
    payload = {
        'kind': 'batch-rollback', 'batchId': bid,
        'recordIds': [r['id'] for r in records],
        'modifyTps': [r.get('modifyTp') for r in records],
        'accountDeltas': {aid: str(d) for aid, d in sorted(acct_deltas.items())},
    }
    return {
        'kind': 'batch-rollback', 'targetId': bid,
        'target': {'type': 'batch', 'id': bid, 'recordCount': len(records)},
        'planHash': _plan_hash(payload),
        'before': before, 'after': after, 'changes': changes, 'warnings': warnings,
        'accountImpact': account_impact,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'recordIds': [r['id'] for r in records]},
        'expectRecords': {r['id']: {'status': 2, 'syncStatus': 0, 'modifyTp': now} for r in records},
        'expectAccountPrices': expect_account_prices,
    }


def _convert_amount_decimal(rec: dict, acct_currency: str, currency_rates: dict | None):
    conv = _convert_amount(rec.get('amount'), rec.get('currency'), acct_currency,
                           rec.get('rates'), currency_rates)
    if conv is None:
        return None, 'rate-unavailable'
    return Decimal(conv['accountAmount']), conv.get('rateSource')


# --------------------------------------------------------------------------- batch edit

def _append_note_text(existing_remark: str | None, append_text: str, *, strip_marker: bool = False) -> str:
    raw = existing_remark or ''
    if strip_marker:
        body = _strip_marker_prefix(raw)
        out = f'{body}\n{append_text}' if body else append_text
    else:
        marker = _marker_prefix(raw)
        if marker:
            body = raw[len(marker):]
            if body.startswith('\n'):
                body = body[1:]
            new_body = f'{body}\n{append_text}' if body else append_text
            out = f'{marker}\n{new_body}'
        else:
            out = f'{raw}\n{append_text}' if raw else append_text
    if len(out) > 2000:
        raise IcostError('INVALID_NOTE', 'Resulting remark would exceed 2000 characters')
    return out


def plan_edit(options, ctx):
    source_label, records = _resolve_batch_targets(options, ctx, action='edit')

    book_sel = getattr(options, 'book', None)
    cat_sel = getattr(options, 'category', None)
    append_note = getattr(options, 'append_note', None)
    strip_marker = bool(getattr(options, 'strip_marker', False))
    raw_tags = getattr(options, 'tags', None)
    add_tag = getattr(options, 'add_tag', None)
    remove_tag = getattr(options, 'remove_tag', None)
    clear_tags = bool(getattr(options, 'clear_tags', False))
    no_count = bool(getattr(options, 'no_count', False))
    count = bool(getattr(options, 'count', False))
    no_budget = bool(getattr(options, 'no_budget', False))
    budget = bool(getattr(options, 'budget', False))

    has_tag_opt = any([raw_tags is not None, bool(add_tag), bool(remove_tag), clear_tags])
    if not any([book_sel is not None, cat_sel is not None, append_note is not None, strip_marker, has_tag_opt,
                no_count, count, no_budget, budget]):
        raise IcostError('INVALID_ARGUMENTS',
                         'batch edit requires at least one mutation (--book, --category, --append-note, --strip-marker, tags, or marks)')
    if no_count and count:
        raise IcostError('INVALID_ARGUMENTS', '--no-count and --count are mutually exclusive')
    if no_budget and budget:
        raise IcostError('INVALID_ARGUMENTS', '--no-budget and --budget are mutually exclusive')
    if append_note is not None:
        if not isinstance(append_note, str) or not append_note or len(append_note) > 500 or '\0' in append_note:
            raise IcostError('INVALID_NOTE', '--append-note must be 1..500 characters without NUL')

    target_book = None
    target_book_id = None
    if book_sel is not None:
        if not isinstance(book_sel, str) or not book_sel.strip():
            raise IcostError('INVALID_BOOK', '--book must be a non-empty name or stable ID')
        target_book = resolve_book_ref(active_books(ctx.get('books', [])), book_sel.strip())
        target_book_id = None if is_default_book(target_book) else target_book['id']
        if target_book_id == TEST_ID and target_book.get('title') != TEST_NAME:
            raise IcostError('WRITE_SCOPE_DENIED', 'Protected test book name and stable ID must still match')

    target_cat = None
    if cat_sel is not None:
        types = {r.get('type') for r in records}
        if target_book is not None:
            if len(types) != 1:
                raise IcostError('BATCH_HETEROGENEOUS_RECORDS',
                                 '--category requires all target records to share the same type (0 or 1)')
            resolve_bid = target_book_id
        else:
            book_ids = {None if is_default_book_id(r.get('bookId')) else r.get('bookId') for r in records}
            if len(book_ids) != 1 or len(types) != 1:
                raise IcostError('BATCH_HETEROGENEOUS_RECORDS',
                                 '--category requires all target records to belong to the same book and type (0 or 1)')
            resolve_bid = next(iter(book_ids))
        rtype = next(iter(types))
        candidates = categories_for_book(ctx.get('categories', []), resolve_bid, record_type=rtype, active_only=True)
        target_cat = resolve(candidates, cat_sel)
    elif target_book is not None:
        valid_by_type: dict[int, set[str]] = {}
        for rec in records:
            if same_book_id(rec.get('bookId'), target_book_id):
                continue
            cid = rec.get('categoryId') or None
            if cid is None:
                raise IcostError(
                    'BOOK_CATEGORY_MISMATCH',
                    f'Record {rec["id"]} has no category; pass --category for target book {target_book["title"]!r}',
                )
            rt = rec.get('type')
            if rt not in valid_by_type:
                valid_by_type[rt] = {c['id'] for c in categories_for_book(
                    ctx.get('categories', []), target_book_id, record_type=rt, active_only=True)}
            if cid not in valid_by_type[rt]:
                raise IcostError(
                    'BOOK_CATEGORY_MISMATCH',
                    f'Record {rec["id"]} category {cid!r} does not belong to target book {target_book["title"]!r}; pass --category',
                )

    now = now_ms()
    ops = []
    changes = []
    warnings = []
    before_items = []
    after_items = []
    skipped_unchanged = []
    expect_records = {}

    tag_opts = SimpleNamespace(
        tags=raw_tags, add_tag=add_tag, remove_tag=remove_tag,
        remove_tag_key=None, clear_tags=clear_tags,
    )
    accounts_by_id = {a['id']: a for a in ctx.get('accounts', [])}

    for rec in records:
        before_proj = project_record(rec, ctx)
        sets = {}
        after_rec = dict(rec)

        if target_book is not None and not same_book_id(rec.get('bookId'), target_book_id):
            aid = rec.get('accountId') or None
            acct = accounts_by_id.get(aid) if aid else None
            if acct is not None and not _account_allows_book(acct, target_book_id):
                raise IcostError(
                    'ACCOUNT_BOOK_MISMATCH',
                    f'Account {acct.get("title")} book scope does not include target book {target_book["title"]!r}',
                )
            if target_book_id == TEST_ID and aid is not None:
                raise IcostError('WRITE_SCOPE_DENIED',
                                 'Protected PoC book stays account-free; select another explicit book')
            sets['mutipleBookPkey'] = target_book_id
            after_rec['bookId'] = target_book_id

        if target_cat is not None:
            if (rec.get('categoryId') != target_cat['id'] or
                    rec.get('categoryIconTitle') != target_cat.get('title') or
                    rec.get('categoryIconName') != target_cat.get('iconName')):
                sets['typePkey'] = target_cat['id']
                sets['typeIconTitle'] = target_cat.get('title')
                sets['typeIconName'] = target_cat.get('iconName')
                after_rec['categoryId'] = target_cat['id']
                after_rec['categoryIconTitle'] = target_cat.get('title')
                after_rec['categoryIconName'] = target_cat.get('iconName')

        if append_note is not None:
            new_remark = _append_note_text(rec.get('remark'), append_note, strip_marker=strip_marker)
            if new_remark != (rec.get('remark') or ''):
                sets['remark'] = new_remark
                after_rec['remark'] = new_remark
        elif strip_marker:
            new_remark = _strip_marker_prefix(rec.get('remark'))
            if new_remark != (rec.get('remark') or ''):
                sets['remark'] = new_remark
                after_rec['remark'] = new_remark

        if has_tag_opt:
            tag_warnings: list[str] = []
            new_tag_keys = _apply_tags_edit(tag_opts, rec, ctx, tag_warnings)
            for w in tag_warnings:
                if w not in warnings:
                    warnings.append(w)
            if new_tag_keys != rec.get('tagKeys'):
                sets['tagKeys'] = new_tag_keys
                after_rec['tagKeys'] = new_tag_keys

        if no_count or count:
            new_nc = bool(no_count)
            if bool(rec.get('noCount')) != new_nc:
                sets['isNotCountOutcome'] = new_nc
                after_rec['noCount'] = new_nc

        if no_budget or budget:
            new_nb = bool(no_budget)
            if bool(rec.get('noBudget')) != new_nb:
                sets['isNoCountBudget'] = new_nb
                after_rec['noBudget'] = new_nb

        if not sets:
            skipped_unchanged.append(rec['id'])
            continue

        sets['modifyTp'] = now
        sets['syncStatus'] = 0
        ops.append(tx_update('ICRecordModel', rec['id'], _record_lock_fields(rec), sets))

        after_proj = project_record(after_rec, ctx)
        after_proj['modifyTp'] = now
        after_proj['syncStatus'] = 0
        before_items.append(before_proj)
        after_items.append(after_proj)
        expect_records[rec['id']] = after_proj
        changes.append({
            'recordId': rec['id'],
            'fields': sorted(k for k in sets if k not in ('modifyTp', 'syncStatus')),
        })

    if not ops:
        raise IcostError('NO_CHANGE', 'Nothing would change: all matched records already satisfy the requested values')

    if target_book is not None:
        moved = sum(1 for ch in changes if 'mutipleBookPkey' in ch['fields'])
        if moved:
            warnings.append(f'Moving {moved} record(s) to book {target_book["title"]!r}')
    if strip_marker:
        warnings.append('Leading icost-cli request markers are stripped from affected remarks (--strip-marker); idempotency anchors will be removed')
    warnings.append(f'Batch edit updates {len(ops)} simple record(s) atomically in one Realm tx')
    before = {'source': source_label, 'targetCount': len(records), 'records': before_items}
    after = {
        'source': source_label, 'modifiedCount': len(ops),
        'skippedUnchangedCount': len(skipped_unchanged),
        'skippedUnchangedIds': skipped_unchanged,
        'records': after_items,
    }
    payload = {
        'kind': 'batch-edit', 'source': source_label,
        'before': [{'id': b['id'], 'bookId': b.get('bookId'), 'categoryId': b['categoryId'], 'remark': b['remark'],
                    'tagKeys': b['tagKeys'], 'noCount': b['noCount'], 'noBudget': b['noBudget'],
                    'modifyTp': b['modifyTp']} for b in before_items],
        'after': [{'id': a['id'], 'bookId': a.get('bookId'), 'categoryId': a['categoryId'], 'remark': a['remark'],
                   'tagKeys': a['tagKeys'], 'noCount': a['noCount'], 'noBudget': a['noBudget']} for a in after_items],
    }
    target_id = getattr(options, 'batch_id', None) or records[0]['id']
    return {
        'kind': 'batch-edit', 'targetId': target_id,
        'target': {'type': 'batch', 'id': target_id, 'source': source_label, 'modifiedCount': len(ops)},
        'planHash': _plan_hash(payload),
        'before': before, 'after': after, 'changes': changes, 'warnings': warnings,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'recordIds': list(expect_records.keys())},
        'expectRecords': expect_records,
    }


def plan(kind, options, ctx):
    if kind == 'batch-rollback':
        return plan_rollback(options, ctx)
    if kind == 'batch-edit':
        return plan_edit(options, ctx)
    raise IcostError('INTERNAL_ERROR', f'Unknown batch kind {kind}')


def verify(plan_obj, data):
    rec_map = data.get('recordMap') or {}
    diffs = []
    if plan_obj['kind'] == 'batch-rollback':
        for rid, exp in plan_obj['expectRecords'].items():
            rec = rec_map.get(rid)
            if rec is None:
                diffs.append({'field': f'{rid}', 'expected': 'present', 'actual': None})
                continue
            if rec.get('status') != exp['status']:
                diffs.append({'field': f'{rid}.status', 'expected': exp['status'], 'actual': rec.get('status')})
            if rec.get('syncStatus') != exp['syncStatus']:
                diffs.append({'field': f'{rid}.syncStatus', 'expected': exp['syncStatus'], 'actual': rec.get('syncStatus')})
            if float(rec.get('modifyTp') or 0) != float(exp['modifyTp']):
                diffs.append({'field': f'{rid}.modifyTp', 'expected': exp['modifyTp'], 'actual': rec.get('modifyTp')})
        accts_by_id = {a['id']: a for a in data.get('accounts', [])}
        for aid, wanted in plan_obj.get('expectAccountPrices', {}).items():
            got = (accts_by_id.get(aid) or {}).get('rawPrice')
            if got != wanted:
                diffs.append({'field': f'account:{aid}.rawPrice', 'expected': wanted, 'actual': got})
        return not diffs, {'records': rec_map, 'accounts': {aid: accts_by_id.get(aid) for aid in plan_obj.get('expectAccountPrices', {})}}, diffs

    # batch-edit
    for rid, exp in plan_obj['expectRecords'].items():
        rec = rec_map.get(rid)
        if rec is None:
            diffs.append({'field': rid, 'expected': 'present', 'actual': None})
            continue
        actual = project_record(rec, data)
        for field in ('bookId', 'categoryId', 'categoryIconTitle', 'categoryIconName', 'remark',
                      'tagKeys', 'noCount', 'noBudget', 'syncStatus'):
            if field in ('bookId', 'categoryId', 'tagKeys'):
                if (actual.get(field) or None) != (exp.get(field) or None):
                    diffs.append({'field': f'{rid}.{field}', 'expected': exp.get(field), 'actual': actual.get(field)})
            elif actual.get(field) != exp.get(field):
                diffs.append({'field': f'{rid}.{field}', 'expected': exp.get(field), 'actual': actual.get(field)})
        if float(actual.get('modifyTp') or 0) != float(exp['modifyTp']):
            diffs.append({'field': f'{rid}.modifyTp', 'expected': exp['modifyTp'], 'actual': actual.get('modifyTp')})
    return not diffs, {'records': rec_map}, diffs
