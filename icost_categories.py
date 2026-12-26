"""Category management and offline icon catalog (v0.6).

Categories live in ``ICRecordTypeModelV2``.  Every write is planned against a
fresh writeContext snapshot and committed by the native writer ``tx`` command
in one all-or-nothing Realm transaction.

Observed iCost 4.7.0 semantics (2026-12-26 read-only research):
  * delete is a soft delete: ``isDeleted=true`` (never ``status=2``), the row
    is kept; archive is ``isArchived=true``;
  * records snapshot the category triple ``typePkey`` + ``typeIconTitle`` +
    ``typeIconName``; deleting a category with active records is refused unless
    ``--migrate-to`` rewrites the triple on every referencing record in the
    same transaction (all record types are relabeled, never orphaned);
  * global default rows (``bookId`` null/empty, e.g. ``0food``) and rows whose
    book no longer exists are protected from every write;
  * a category with children cannot be deleted; archive supports
    ``--include-children``;
  * icon names come from the bundled offline catalog (plain style 0 or
    ``color_*`` style 3); emoji writes are refused while their iconStyle is
    unverified;
  * batch-icon validates every row before opening the write transaction.
"""
from __future__ import annotations

import csv
import io
import json
from pathlib import Path
import re
import uuid

from icost_catalog import catalog, search_icons, catalog_meta
from icost_reader import IcostError
from icost_realm import (_plan_hash, _record_lock_fields, tx_create, tx_update)
import icost_realm as _realm_module


def now_ms():
    return _realm_module.now_ms()

TITLE_MAX = 50
MAX_BATCH_ROWS = 500
MAX_BATCH_BYTES = 2 * 1024 * 1024
UUID_RE = re.compile(r'^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$')
TYPE_NAMES = {'expense': 0, 'income': 1, '支出': 0, '收入': 1}


# --------------------------------------------------------------------- helpers

def _deterministic_pkey(prefix: str, seed: dict) -> str:
    from icost_requests import canonical
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f'icost-cli:{prefix}:' + canonical(seed))).upper()


def _has_control(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in text)


def validate_category_title(value) -> str:
    if not isinstance(value, str):
        raise IcostError('INVALID_CATEGORY_TITLE', 'Category title must be text')
    trimmed = value.strip()
    if not trimmed or len(trimmed) > TITLE_MAX:
        raise IcostError('INVALID_CATEGORY_TITLE', f'Category title must be 1..{TITLE_MAX} characters after trimming')
    if _has_control(trimmed):
        raise IcostError('INVALID_CATEGORY_TITLE', 'Category title must not contain control characters')
    return trimmed


def parse_category_type(value, *, default=None):
    if value is None:
        return default
    if isinstance(value, bool):
        raise IcostError('INVALID_TYPE', 'Category type must be expense/income or 0/1')
    if isinstance(value, int):
        if value in (0, 1):
            return value
        raise IcostError('INVALID_TYPE', 'Category type must be expense/income or 0/1')
    if isinstance(value, str):
        text = value.strip()
        if text in ('0', '1'):
            return int(text)
        key = text.casefold()
        if key in TYPE_NAMES:
            return TYPE_NAMES[key]
    raise IcostError('INVALID_TYPE', 'Category type must be expense/income or 0/1')


def parse_icon_style(value):
    if value is None:
        return None
    if isinstance(value, bool):
        raise IcostError('ICON_STYLE_UNVERIFIED', 'iconStyle must be 0 (plain) or 3 (color background)')
    if isinstance(value, int):
        if value in (0, 3):
            return value
        raise IcostError('ICON_STYLE_UNVERIFIED', 'iconStyle must be 0 (plain) or 3 (color background)')
    if isinstance(value, str):
        text = value.strip().casefold()
        if text in ('0', 'plain'):
            return 0
        if text in ('3', 'color', 'colour'):
            return 3
    raise IcostError('ICON_STYLE_UNVERIFIED', 'iconStyle must be 0 (plain) or 3 (color background)')


def resolve_book(books, selector, *, active_only=True):
    if not isinstance(selector, str) or not selector or len(selector) > 512:
        raise IcostError('INVALID_ARGUMENTS', 'Book must be a non-empty name or stable ID')
    pool = [b for b in books if b.get('status') == 0 and not b.get('archived')] if active_only else list(books)
    matches = [b for b in pool if b.get('id') == selector]
    if not matches:
        matches = [b for b in pool if b.get('title') == selector]
    if not matches:
        if active_only and any(b.get('id') == selector or b.get('title') == selector for b in books):
            raise IcostError('BOOK_NOT_ACTIVE', f'Book {selector!r} is archived or inactive')
        raise IcostError('BOOK_NOT_FOUND', f'No active book matches {selector!r}; run `icost books list`')
    if len(matches) > 1:
        raise IcostError('BOOK_AMBIGUOUS', f'Multiple books match {selector!r}; pass the stable book ID')
    return matches[0]


def resolve_category(categories, selector, *, books=None, book=None, type_=None, level=None, parent=None):
    """Resolve one category by stable ID, exact title, or ``book:title``.

    Optional ``book`` / ``type`` / ``level`` / ``parent`` filters disambiguate
    duplicate titles.  Deleted rows are included deliberately so callers can
    reject them with a clear error instead of reporting not-found.
    """
    if not isinstance(selector, str) or not selector or len(selector) > 512:
        raise IcostError('INVALID_ARGUMENTS', 'Category selector must be a non-empty name or stable ID')
    books = books or []
    exact = [c for c in categories if c.get('id') == selector]
    if exact:
        return exact[0]
    cands = list(categories)
    if book is not None:
        book_row = resolve_book(books, book, active_only=False) if books else None
        book_id = book_row['id'] if book_row else book
        cands = [c for c in cands if c.get('bookId') == book_id]
    if type_ is not None:
        parsed_type = parse_category_type(type_)
        cands = [c for c in cands if c.get('type') == parsed_type]
    if level is not None:
        if level not in (0, 1):
            raise IcostError('INVALID_ARGUMENTS', '--level must be 0 or 1')
        cands = [c for c in cands if c.get('level') == level]
    if parent is not None:
        if parent in ('top', 'none', 'root', ''):
            cands = [c for c in cands if not c.get('parentId')]
        else:
            parent_pool = [c for c in categories if c.get('level') == 0 and not c.get('deleted')]
            p_by_id = [c for c in parent_pool if c.get('id') == parent]
            p_matches = p_by_id or [c for c in parent_pool if c.get('title') == parent]
            if len(p_matches) != 1:
                raise IcostError('PARENT_NOT_FOUND' if not p_matches else 'PARENT_AMBIGUOUS',
                                 f'Parent category {parent!r} does not match a unique active top-level category')
            cands = [c for c in cands if c.get('parentId') == p_matches[0]['id']]
    matches = [c for c in cands if c.get('id') == selector]
    if not matches:
        matches = [c for c in cands if c.get('title') == selector]
    if not matches and ':' in selector:
        book_part, title_part = selector.split(':', 1)
        book_id = None
        if books:
            b_by_id = [b for b in books if b.get('id') == book_part]
            b_matches = b_by_id or [b for b in books if b.get('title') == book_part]
            if len(b_matches) == 1:
                book_id = b_matches[0]['id']
        if book_id is not None:
            matches = [c for c in cands if c.get('bookId') == book_id and c.get('title') == title_part]
    if not matches:
        raise IcostError('CATEGORY_NOT_FOUND', f'No category matches {selector!r}; run `icost categories list --book <book>` or pass a stable ID')
    if len(matches) > 1:
        raise IcostError('CATEGORY_AMBIGUOUS', f'Multiple categories match {selector!r}; pass a stable ID or add --book/--type/--level/--parent')
    return matches[0]


def _core(cat: dict) -> dict:
    return {'id': cat.get('id'), 'bookId': cat.get('bookId'), 'type': cat.get('type'),
            'level': cat.get('level'), 'parentId': cat.get('parentId') or None,
            'title': cat.get('title'), 'imageName': cat.get('imageName'),
            'iconStyle': cat.get('iconStyle'), 'iconColorHex': cat.get('iconColorHex'),
            'index': cat.get('index'), 'archived': bool(cat.get('archived')),
            'deleted': bool(cat.get('deleted')), 'oldModifyTp': cat.get('modifyTp')}


def project_category(cat: dict) -> dict:
    return {
        'id': cat.get('id'), 'title': cat.get('title'), 'bookId': cat.get('bookId'),
        'type': cat.get('type'), 'level': cat.get('level'), 'parentId': cat.get('parentId') or None,
        'status': cat.get('status'), 'deleted': bool(cat.get('deleted')),
        'archived': bool(cat.get('archived')), 'iconName': cat.get('imageName'),
        'imageName': cat.get('imageName'), 'iconStyle': cat.get('iconStyle'),
        'iconColorHex': cat.get('iconColorHex'), 'customIconUrl': cat.get('customIconUrl'),
        'index': cat.get('index'), 'isDefault': cat.get('isDefault'),
        'timestamp': cat.get('timestamp'), 'modifyTp': cat.get('modifyTp'),
        'syncStatus': cat.get('syncStatus'),
    }


CATEGORY_COMPARE_FIELDS = ('title', 'bookId', 'type', 'level', 'parentId', 'status', 'deleted', 'archived',
                           'iconName', 'imageName', 'iconStyle', 'iconColorHex', 'customIconUrl', 'index',
                           'isDefault', 'timestamp', 'modifyTp', 'syncStatus')


def category_locks(cat: dict) -> dict:
    return {
        'title': cat.get('title'), 'imageName': cat.get('imageName'), 'iconStyle': cat.get('iconStyle'),
        'iconColorHex': cat.get('iconColorHex'), 'customIconUrl': cat.get('customIconUrl'),
        'index': cat.get('index'), 'isDeleted': bool(cat.get('deleted')),
        'isArchived': bool(cat.get('archived')), 'bookId': cat.get('bookId'),
        'type': cat.get('type'), 'level': cat.get('level'),
        'releatedTypePkey': cat.get('parentId') or None, 'isDefault': cat.get('isDefault'),
        'status': cat.get('status'), 'timestamp': cat.get('timestamp'),
        'modifyTp': cat.get('modifyTp'), 'syncStatus': cat.get('syncStatus'),
    }


def _require_writable_target(cat, books, *, allow_archived=False, allow_deleted=False):
    if cat.get('bookId') in (None, ''):
        raise IcostError('CATEGORY_PROTECTED',
                         f'Category {cat.get("title")!r} ({cat.get("id")}) is a global default row (no bookId) and cannot be changed')
    if books and not any(b.get('id') == cat.get('bookId') for b in books):
        raise IcostError('CATEGORY_BOOK_MISSING',
                         f'Category {cat.get("title")!r} belongs to book {cat.get("bookId")} which no longer exists')
    if cat.get('deleted') and not allow_deleted:
        raise IcostError('CATEGORY_DELETED', f'Category {cat.get("title")!r} is deleted and cannot be changed')
    if cat.get('archived') and not allow_archived:
        raise IcostError('CATEGORY_ARCHIVED', f'Category {cat.get("title")!r} is archived; unarchive it first')


def _siblings(categories, *, book_id, type_, level, parent_id, exclude_id=None):
    return [c for c in categories
            if c.get('id') != exclude_id and c.get('bookId') == book_id and c.get('type') == type_
            and c.get('level') == level and (c.get('parentId') or None) == parent_id
            and not c.get('deleted')]


def _resolve_parent(categories, parent_selector, *, book_id, type_, books):
    if parent_selector in (None, '', 'top', 'none', 'root'):
        return None
    pool = [c for c in categories if c.get('bookId') == book_id and c.get('type') == type_
            and c.get('level') == 0 and not c.get('deleted')]
    by_id = [c for c in pool if c.get('id') == parent_selector]
    if by_id:
        parent = by_id[0]
    else:
        matches = [c for c in pool if c.get('title') == parent_selector]
        if not matches:
            matches = [c for c in categories if c.get('id') == parent_selector or
                       (c.get('title') == parent_selector and c.get('level') == 0 and not c.get('deleted'))]
        if not matches:
            raise IcostError('PARENT_NOT_FOUND', f'Parent category {parent_selector!r} does not exist')
        if len(matches) > 1:
            raise IcostError('PARENT_AMBIGUOUS', f'Multiple top-level categories match {parent_selector!r}; pass a stable ID or --book/--type')
        parent = matches[0]
    if parent.get('bookId') != book_id or parent.get('type') != type_ or parent.get('level') != 0:
        raise IcostError('INVALID_PARENT',
                         'Parent must be a top-level (level 0) category in the same book and type; cross-book/cross-type/nested parents are refused')
    if parent.get('archived'):
        raise IcostError('CATEGORY_ARCHIVED', f'Parent category {parent.get("title")!r} is archived')
    _require_writable_target(parent, books)
    return parent


def _icon_and_color(icon, style, color, *, current=None, clear_color=False):
    """Return (imageName, iconStyle, iconColorHex) resolving catalog validation."""
    cat = catalog()
    if clear_color and color is not None:
        raise IcostError('INVALID_ARGUMENTS', '--color and --clear-color are mutually exclusive')
    current = current or {}
    image_name = current.get('imageName')
    icon_style = current.get('iconStyle')
    if icon is not None or style is not None:
        parsed_style = parse_icon_style(style)
        name = icon if icon is not None else image_name
        if name is None:
            raise IcostError('INVALID_ICON', 'An icon name is required (--icon)')
        image_name, icon_style = cat.resolve_icon(name, parsed_style)
    if clear_color:
        icon_color = None
    elif color is not None:
        icon_color = cat.validate_color(color)
    else:
        icon_color = current.get('iconColorHex')
    return image_name, icon_style, icon_color


def _parse_order(raw, candidates, label):
    if not isinstance(raw, str) or not raw.strip():
        raise IcostError('INVALID_ORDER', f'--order must list every active {label} exactly once')
    parts = [part.strip() for part in raw.split(',')]
    if any(not part for part in parts):
        raise IcostError('INVALID_ORDER', '--order contains an empty item')
    by_id = {c['id']: c for c in candidates}
    by_title = {}
    for c in candidates:
        by_title.setdefault(c['title'], []).append(c)
    ordered, seen = [], set()
    for part in parts:
        if part in by_id:
            item = by_id[part]
        else:
            matches = by_title.get(part, [])
            if len(matches) != 1:
                raise IcostError('INVALID_ORDER',
                                 f'--order item {part!r} does not match a unique active {label} in scope')
            item = matches[0]
        if item['id'] in seen:
            raise IcostError('INVALID_ORDER', f'--order repeats {item["title"]!r}')
        seen.add(item['id'])
        ordered.append(item)
    missing = [c['title'] for c in candidates if c['id'] not in seen]
    if missing:
        raise IcostError('INVALID_ORDER', f'--order is incomplete; missing: {", ".join(missing[:10])}')
    return ordered


def _diff_fields(before, after, fields):
    return [{'field': f, 'from': before.get(f), 'to': after.get(f)}
            for f in fields if before.get(f) != after.get(f)]


# --------------------------------------------------------------------- context

def load_context(kind, options, reader, realm_path):
    from icost_realm import capture
    first = capture({'action': 'writeContext'}, reader, realm_path)
    if kind in ('category-edit', 'category-delete'):
        cat = resolve_category(
            first['data'].get('categories', []), options.category,
            books=first['data'].get('books', []), book=getattr(options, 'book', None),
            type_=getattr(options, 'type', None), level=getattr(options, 'level', None),
            parent=getattr(options, 'parent', None))
        second = capture({'action': 'writeContext', 'categoryId': cat['id']}, reader, realm_path)
        if second['meta']['sourceSha256AtCapture'] != first['meta']['sourceSha256AtCapture']:
            raise IcostError('SOURCE_CHANGED', 'Source changed between write-context captures; retry')
        return second
    return first


# --------------------------------------------------------------------- create

def plan_create(options, ctx):
    categories = ctx.get('categories', [])
    books = ctx.get('books', [])
    if not getattr(options, 'book', None):
        raise IcostError('INVALID_ARGUMENTS', 'category create requires --book')
    book = resolve_book(books, options.book)
    type_ = parse_category_type(getattr(options, 'type', None), default=0)
    if getattr(options, 'icon', None) is None:
        raise IcostError('INVALID_ICON', 'category create requires --icon NAME; run `icost categories icons --search`')
    title = validate_category_title(options.name)
    parent_selector = getattr(options, 'parent', None)
    parent = _resolve_parent(categories, parent_selector, book_id=book['id'], type_=type_, books=books)
    parent_id = parent['id'] if parent else None
    level = 1 if parent else 0
    explicit_level = getattr(options, 'level', None)
    if explicit_level is not None:
        if explicit_level not in (0, 1):
            raise IcostError('INVALID_ARGUMENTS', '--level must be 0 or 1')
        if explicit_level != level:
            raise IcostError('INVALID_ARGUMENTS',
                             '--level 1 requires --parent <top-level category>; --level 0 cannot be combined with --parent')
    image_name, icon_style, icon_color = _icon_and_color(
        options.icon, getattr(options, 'style', None), getattr(options, 'color', None))
    siblings = _siblings(categories, book_id=book['id'], type_=type_, level=level, parent_id=parent_id)
    key = title.casefold()
    if any((c.get('title') or '').casefold() == key for c in siblings):
        raise IcostError('CATEGORY_TITLE_CONFLICT',
                         f'A category named {title!r} already exists under the same book/type/level/parent')
    max_index = max([c.get('index', 0) for c in siblings], default=-1)
    new_index = max_index + 1
    explicit_id = getattr(options, 'category_id', None)
    if explicit_id is not None:
        if not isinstance(explicit_id, str) or not UUID_RE.fullmatch(explicit_id):
            raise IcostError('INVALID_ARGUMENTS', '--id must be an uppercase UUID')
        if any(c.get('id') == explicit_id for c in categories):
            raise IcostError('DUPLICATE_PKEY', f'A category with pKey {explicit_id} already exists')
        pkey = explicit_id
    else:
        seed = {'kind': 'category-create', 'bookId': book['id'], 'type': type_, 'level': level,
                'parentId': parent_id, 'title': title, 'imageName': image_name,
                'iconStyle': icon_style, 'iconColorHex': icon_color, 'index': new_index}
        pkey = _deterministic_pkey('category', seed)
    now = now_ms()
    create_set = {
        'modifyTp': now, 'syncStatus': 0, 'status': 0, 'timestamp': now, 'index': new_index,
        'type': type_, 'title': title, 'imageName': image_name, 'bookId': book['id'],
        'iconColorHex': icon_color, 'iconStyle': icon_style, 'customIconUrl': None,
        'level': level, 'releatedTypePkey': parent_id, 'isDefault': 0, 'isDeleted': False,
        'isArchived': False,
    }
    new_cat = {
        'id': pkey, 'title': title, 'bookId': book['id'], 'type': type_, 'level': level,
        'parentId': parent_id, 'status': 0, 'deleted': False, 'archived': False,
        'iconName': image_name, 'imageName': image_name, 'iconStyle': icon_style,
        'iconColorHex': icon_color, 'customIconUrl': None, 'index': new_index, 'isDefault': 0,
        'timestamp': now, 'modifyTp': now, 'syncStatus': 0,
    }
    payload = {'kind': 'category-create', 'targetId': pkey,
               'before': {'maxIndex': max_index, 'siblingCount': len(siblings),
                          'bookId': book['id'], 'type': type_, 'level': level, 'parentId': parent_id},
               'after': {'category': {k: new_cat[k] for k in ('id', 'title', 'bookId', 'type', 'level',
                                                               'parentId', 'imageName', 'iconStyle',
                                                               'iconColorHex', 'index', 'isDefault')}}}
    warnings = ['New categories use status=0, isDefault=0, syncStatus=0 and index = sibling max + 1; '
                'restart iCost (--restart-app) and verify the new category and icon render']
    if book['id'] == '0E5A0000-0000-4000-8000-000000000001':
        warnings.append('Category created in the dedicated test book Agent CLI 测试')
    return {
        'kind': 'category-create', 'targetId': pkey, 'target': {'type': 'category', 'id': pkey},
        'planHash': _plan_hash(payload),
        'before': {'book': {'id': book['id'], 'title': book['title']}, 'type': type_, 'level': level,
                   'parent': {'id': parent['id'], 'title': parent['title']} if parent else None,
                   'maxIndex': max_index, 'siblingCount': len(siblings)},
        'after': {'category': project_category(new_cat)},
        'changes': [{'field': 'created', 'from': None, 'to': {k: new_cat[k] for k in (
            'id', 'title', 'bookId', 'type', 'level', 'parentId', 'imageName', 'iconStyle',
            'iconColorHex', 'index')}}],
        'warnings': warnings,
        'writer': {'op': 'tx', 'ops': [tx_create('ICRecordTypeModelV2', pkey, create_set)]},
        'readbackRequest': {'categoryId': pkey},
        'check': {'action': 'create', 'categoryId': pkey, 'category': project_category(new_cat)},
    }


# --------------------------------------------------------------------- edit

def plan_edit(options, ctx):
    categories = ctx.get('categories', [])
    books = ctx.get('books', [])
    cat = resolve_category(categories, options.category, books=books, book=getattr(options, 'book', None),
                           type_=getattr(options, 'type', None), level=getattr(options, 'level', None),
                           parent=getattr(options, 'parent', None))
    _require_writable_target(cat, books)
    if not any([getattr(options, 'name', None) is not None, getattr(options, 'icon', None) is not None,
                getattr(options, 'style', None) is not None, getattr(options, 'color', None) is not None,
                getattr(options, 'clear_color', False)]):
        raise IcostError('INVALID_ARGUMENTS', 'category edit needs at least one of --name, --icon, --style, --color, --clear-color')
    old_title = cat.get('title')
    if getattr(options, 'name', None) is not None:
        title = validate_category_title(options.name)
    else:
        title = old_title
    if title != old_title:
        siblings = _siblings(categories, book_id=cat.get('bookId'), type_=cat.get('type'),
                             level=cat.get('level'), parent_id=cat.get('parentId') or None,
                             exclude_id=cat['id'])
        if any((c.get('title') or '').casefold() == title.casefold() for c in siblings):
            raise IcostError('CATEGORY_TITLE_CONFLICT',
                             f'Another category in the same book/type/level/parent is already named {title!r}')
    image_name, icon_style, icon_color = _icon_and_color(
        getattr(options, 'icon', None), getattr(options, 'style', None), getattr(options, 'color', None),
        current=cat, clear_color=bool(getattr(options, 'clear_color', False)))
    changed = {}
    if title != old_title:
        changed['title'] = title
    if image_name != cat.get('imageName'):
        changed['imageName'] = image_name
    if icon_style != cat.get('iconStyle'):
        changed['iconStyle'] = icon_style
    if (icon_color or None) != (cat.get('iconColorHex') or None):
        changed['iconColorHex'] = icon_color
    if not changed:
        raise IcostError('NOTHING_TO_CHANGE', 'The category already matches the requested name/icon/style/color')
    now = now_ms()
    sets = dict(changed)
    sets['modifyTp'] = now
    sets['syncStatus'] = 0
    after = project_category(cat)
    for field, value in changed.items():
        after[field] = value
        if field == 'imageName':
            after['iconName'] = value
    after['modifyTp'] = now
    after['syncStatus'] = 0
    ops = [tx_update('ICRecordTypeModelV2', cat['id'], category_locks(cat), sets)]
    sync_records = bool(getattr(options, 'sync_records', False))
    refs = ctx.get('categoryRefs') or []
    synced = []
    if sync_records and refs and ('title' in changed or 'imageName' in changed):
        for rec in refs:
            locks = _record_lock_fields(rec)
            ops.append(tx_update('ICRecordModel', rec['id'], locks, {
                'typeIconTitle': title, 'typeIconName': image_name,
                'modifyTp': now, 'syncStatus': 0}))
            synced.append({'id': rec['id'], 'old': rec})
    payload = {'kind': 'category-edit', 'targetId': cat['id'], 'before': _core(cat),
               'after': {**_core({**cat, **changed}), 'oldModifyTp': cat.get('modifyTp')},
               'syncedRecordIds': [r['id'] for r in synced]}
    warnings = ['Restart iCost (--restart-app) and verify the category name/icon renders']
    if ('title' in changed or 'imageName' in changed) and refs and not synced:
        warnings.append(f'{len(refs)} active record(s) store categoryIconTitle/categoryIconName snapshots and are left '
                        'unchanged (matching App edit behaviour that leaves old snapshots); pass --sync-records to rewrite them in the same transaction')
    if synced:
        warnings.append(f'{len(synced)} active record(s) will have typeIconTitle/typeIconName refreshed in the same transaction')
    changes = _diff_fields(project_category(cat), after,
                           ('title', 'iconName', 'imageName', 'iconStyle', 'iconColorHex'))
    if synced:
        changes.append({'field': 'recordsSynced', 'from': None, 'to': len(synced)})
    return {
        'kind': 'category-edit', 'targetId': cat['id'], 'target': {'type': 'category', 'id': cat['id']},
        'planHash': _plan_hash(payload), 'before': project_category(cat), 'after': after,
        'changes': changes, 'warnings': warnings,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'categoryId': cat['id'], 'recordIds': [r['id'] for r in synced][:5000]},
        'check': {'action': 'edit', 'category': after, 'syncedRefs': [r['id'] for r in synced],
                  'records': [{'id': r['id'], 'old': r['old']} for r in synced],
                  'modifyTp': now, 'expectedTitle': title, 'expectedIconName': image_name},
    }


# --------------------------------------------------------------------- batch-icon

def _normalize_batch_row(raw, index, default_book):
    def pick(names):
        found = [(name, raw[name]) for name in names if name in raw and raw[name] not in (None, '')]
        if len(found) > 1:
            # identical duplicates are fine, conflicting are not
            values = {str(v) for _, v in found}
            if len(values) > 1:
                raise IcostError('INVALID_BATCH_ROW', f'Row {index}: conflicting values for {"/".join(names)}')
        return found[0][1] if found else None
    locator_id = pick(('id', 'pKey', 'pkey'))
    book = pick(('book', 'bookId', 'book_id')) or default_book
    title = pick(('title', 'name'))
    type_raw = pick(('type',))
    level_raw = pick(('level',))
    parent_raw = pick(('parent',))
    icon = pick(('icon', 'image', 'imageName'))
    style_raw = pick(('style', 'iconStyle'))
    color_present = any(name in raw for name in ('color', 'iconColorHex'))
    color = raw.get('color', raw.get('iconColorHex')) if color_present else None
    clear_present = any(name in raw for name in ('clearColor', 'clear_color', 'clear-color'))
    clear_color = bool(raw.get('clearColor', raw.get('clear_color', raw.get('clear-color')))) if clear_present else False
    if locator_id is not None and (book is not None or title is not None):
        # book may come from --book default; only reject when the row itself mixed both locators
        if any(name in raw and raw[name] not in (None, '') for name in ('book', 'bookId', 'book_id', 'title', 'name')):
            raise IcostError('INVALID_BATCH_ROW', f'Row {index}: use either id/pKey or book+title, not both')
    if locator_id is None and title is None:
        raise IcostError('INVALID_BATCH_ROW', f'Row {index}: a row needs id/pKey or book+title')
    if locator_id is not None and title is None:
        book = None if not any(name in raw and raw[name] not in (None, '') for name in ('book', 'bookId', 'book_id')) else book
    if title is not None and not book:
        raise IcostError('INVALID_BATCH_ROW', f'Row {index}: book is required when locating by title')
    if icon is None and not color_present and not clear_color and style_raw is None:
        raise IcostError('INVALID_BATCH_ROW', f'Row {index}: nothing to change (provide icon, style, color or clearColor)')
    if clear_color and color_present and color not in (None, ''):
        raise IcostError('INVALID_BATCH_ROW', f'Row {index}: color and clearColor are mutually exclusive')
    if level_raw not in (None, '', 0, 1, '0', '1'):
        raise IcostError('INVALID_BATCH_ROW', f'Row {index}: level must be 0 or 1')
    level = int(level_raw) if level_raw not in (None, '') else None
    return {'row': index, 'id': locator_id, 'book': book, 'title': title,
            'type': parse_category_type(type_raw) if type_raw not in (None, '') else None,
            'level': level, 'parent': parent_raw if parent_raw not in (None, '') else None,
            'icon': icon, 'style': style_raw if style_raw not in (None, '') else None,
            'colorPresent': color_present, 'color': color, 'clearColor': clear_color}


def _parse_batch_file(path, default_book):
    if not isinstance(path, str) or not path:
        raise IcostError('INVALID_BATCH_FILE', '--plan FILE is required')
    file_path = Path(path).expanduser()
    try:
        st = file_path.stat()
    except OSError as error:
        raise IcostError('INVALID_BATCH_FILE', f'Cannot read batch file {path}: {error}') from error
    if not file_path.is_file() or st.st_size > MAX_BATCH_BYTES:
        raise IcostError('INVALID_BATCH_FILE', f'Batch file must be a regular file up to {MAX_BATCH_BYTES} bytes')
    try:
        text = file_path.read_bytes().decode('utf-8-sig')
    except (OSError, UnicodeDecodeError) as error:
        raise IcostError('INVALID_BATCH_FILE', f'Batch file must be UTF-8 text: {error}') from error
    stripped = text.strip()
    if not stripped:
        raise IcostError('INVALID_BATCH_FILE', 'Batch file is empty')
    rows = []
    if file_path.suffix.lower() == '.json' or stripped[0] in '[{':
        try:
            payload = json.loads(stripped)
        except ValueError as error:
            raise IcostError('INVALID_BATCH_FILE', f'Batch JSON is invalid: {error}') from error
        items = payload.get('items') if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            raise IcostError('INVALID_BATCH_FILE', 'Batch JSON must be an array or {"items": [...]}')
        allowed = {'id', 'pKey', 'pkey', 'book', 'bookId', 'book_id', 'title', 'name', 'type', 'level',
                   'parent', 'icon', 'image', 'imageName', 'style', 'iconStyle', 'color', 'iconColorHex',
                   'clearColor', 'clear_color', 'clear-color'}
        for pos, item in enumerate(items, 1):
            if not isinstance(item, dict):
                raise IcostError('INVALID_BATCH_ROW', f'Row {pos}: JSON item must be an object')
            unknown = sorted(set(item) - allowed)
            if unknown:
                raise IcostError('INVALID_BATCH_ROW', f'Row {pos}: unknown keys {", ".join(unknown)}')
            rows.append(_normalize_batch_row(item, pos, default_book))
    else:
        try:
            reader = csv.DictReader(io.StringIO(stripped))
            header = [name.strip() for name in (reader.fieldnames or [])]
            if not header:
                raise IcostError('INVALID_BATCH_FILE', 'Batch CSV needs a header row')
            allowed = {'id', 'pKey', 'pkey', 'book', 'bookId', 'book_id', 'title', 'name', 'type', 'level',
                       'parent', 'icon', 'image', 'imageName', 'style', 'iconStyle', 'color', 'iconColorHex',
                       'clearColor', 'clear_color', 'clear-color'}
            unknown = sorted(set(header) - allowed)
            if unknown:
                raise IcostError('INVALID_BATCH_ROW', f'Unknown CSV columns: {", ".join(unknown)}')
            for pos, raw in enumerate(reader, 2):
                if None in raw:
                    raise IcostError('INVALID_BATCH_ROW', f'Row {pos}: more fields than the header')
                raw = {k.strip(): (v.strip() if isinstance(v, str) else v) for k, v in raw.items() if k is not None}
                if not any(v not in (None, '') for v in raw.values()):
                    continue
                if raw.get('clearColor') is not None and str(raw.get('clearColor')).strip().lower() in ('true', '1', 'yes'):
                    raw['clearColor'] = True
                rows.append(_normalize_batch_row(raw, pos, default_book))
        except csv.Error as error:
            raise IcostError('INVALID_BATCH_FILE', f'Batch CSV is invalid: {error}') from error
    if not rows:
        raise IcostError('INVALID_BATCH_FILE', 'Batch file has no data rows')
    if len(rows) > MAX_BATCH_ROWS:
        raise IcostError('INVALID_BATCH_FILE', f'Batch file exceeds {MAX_BATCH_ROWS} rows')
    return rows


def plan_batch_icon(options, ctx):
    categories = ctx.get('categories', [])
    books = ctx.get('books', [])
    default_book = getattr(options, 'book', None)
    if default_book is not None:
        resolve_book(books, default_book)
    rows = _parse_batch_file(getattr(options, 'plan', None) or getattr(options, 'file', None), default_book)
    now = now_ms()
    changes, unchanged, ops = [], [], []
    seen_ids = set()
    for row in rows:
        try:
            if row['id'] is not None:
                cat = resolve_category(categories, row['id'], books=books)
            else:
                book_row = resolve_book(books, row['book'])
                cat = resolve_category(categories, row['title'], books=books, book=book_row['id'],
                                       type_=row['type'], level=row['level'], parent=row['parent'])
            _require_writable_target(cat, books)
            if cat['id'] in seen_ids:
                raise IcostError('INVALID_BATCH_ROW', f"duplicate target category {cat['title']!r} ({cat['id']})")
            seen_ids.add(cat['id'])
            clear = row['clearColor'] or (row['colorPresent'] and row['color'] in (None, ''))
            image_name, icon_style, icon_color = _icon_and_color(
                row['icon'], row['style'], None if clear else (row['color'] if row['colorPresent'] else None),
                current=cat, clear_color=clear)
        except IcostError as error:
            raise IcostError(error.code, f"Batch row {row['row']}: {error}") from error
        changed = {}
        if image_name != cat.get('imageName'):
            changed['imageName'] = image_name
        if icon_style != cat.get('iconStyle'):
            changed['iconStyle'] = icon_style
        if (icon_color or None) != (cat.get('iconColorHex') or None):
            changed['iconColorHex'] = icon_color
        before = {'imageName': cat.get('imageName'), 'iconStyle': cat.get('iconStyle'),
                  'iconColorHex': cat.get('iconColorHex')}
        if not changed:
            unchanged.append({'row': row['row'], 'id': cat['id'], 'title': cat.get('title'),
                              'bookId': cat.get('bookId'), 'reason': 'no-change',
                              'current': before})
            continue
        sets = dict(changed)
        sets['modifyTp'] = now
        sets['syncStatus'] = 0
        ops.append(tx_update('ICRecordTypeModelV2', cat['id'], category_locks(cat), sets))
        after = project_category(cat)
        for field, value in changed.items():
            after[field] = value
            if field == 'imageName':
                after['iconName'] = value
        after['modifyTp'] = now
        after['syncStatus'] = 0
        changes.append({'row': row['row'], 'id': cat['id'], 'title': cat.get('title'),
                        'bookId': cat.get('bookId'), 'before': before,
                        'after': {'imageName': after['imageName'], 'iconStyle': after['iconStyle'],
                                  'iconColorHex': after['iconColorHex']},
                        'changedFields': sorted(changed), '_after': after, '_before': project_category(cat)})
    if not ops:
        raise IcostError('NOTHING_TO_CHANGE', f'All {len(rows)} batch row(s) already match their requested icons/colors')
    expected = [{k: v for k, v in item.items() if not k.startswith('_')} for item in changes]
    check_rows = [{'id': item['id'], 'after': item['_after'], 'before': item['_before']} for item in changes]
    check_unchanged = [{'id': item['id'], 'core': _core(next(c for c in categories if c['id'] == item['id']))}
                       for item in unchanged]
    payload = {'kind': 'category-batch-icon', 'before': [item['_before'] for item in changes],
               'after': [{k: v for k, v in item['_after'].items() if k != 'modifyTp'} for item in changes],
               'unchanged': [item['id'] for item in unchanged]}
    return {
        'kind': 'category-batch-icon', 'targetId': 'categories', 'target': {'type': 'categories', 'id': None},
        'planHash': _plan_hash(payload), 'before': {'count': len(rows), 'changed': len(changes),
                                                     'unchanged': len(unchanged), 'rows': rows},
        'after': {'changed': len(changes), 'unchanged': len(unchanged), 'items': expected},
        'changes': expected, 'warnings': [
            f'Single transaction updating {len(changes)} category row(s); {len(unchanged)} unchanged row(s) are skipped',
            'Record categoryIconTitle/categoryIconName snapshots are not rewritten by batch-icon; restart iCost (--restart-app) and verify icons'],
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {},
        'check': {'action': 'batch', 'rows': check_rows, 'unchanged': check_unchanged},
        'extraData': {'unchangedRows': [{'row': r['row'], 'id': r['id'], 'title': r['title'],
                                         'reason': r['reason']} for r in unchanged],
                      'batchSummary': {'rows': len(rows), 'changed': len(changes), 'unchanged': len(unchanged)}},
    }


# --------------------------------------------------------------------- reorder

def plan_reorder(options, ctx):
    categories = ctx.get('categories', [])
    books = ctx.get('books', [])
    if not getattr(options, 'book', None):
        raise IcostError('INVALID_ARGUMENTS', 'category reorder requires --book')
    book = resolve_book(books, options.book)
    parent_selector = getattr(options, 'parent', None)
    req_type = getattr(options, 'type', None)
    if parent_selector in (None, '', 'top', 'none', 'root'):
        parent = None
        type_ = parse_category_type(req_type, default=0)
        level = 0
        parent_id = None
    else:
        pool = [c for c in categories if c.get('bookId') == book['id'] and c.get('level') == 0 and not c.get('deleted')]
        by_id = [c for c in pool if c.get('id') == parent_selector]
        matches = by_id or [c for c in pool if c.get('title') == parent_selector]
        if not matches:
            raise IcostError('PARENT_NOT_FOUND', f'No top-level category matches {parent_selector!r} in book {book["title"]!r}')
        if len(matches) > 1:
            raise IcostError('PARENT_AMBIGUOUS', f'Multiple top-level categories match {parent_selector!r}; pass a stable ID')
        parent = matches[0]
        if parent.get('archived'):
            raise IcostError('CATEGORY_ARCHIVED', f'Parent category {parent["title"]!r} is archived')
        if parent.get('bookId') in (None, ''):
            raise IcostError('CATEGORY_PROTECTED', 'Global default categories cannot be reordered')
        type_ = parent['type']
        if req_type is not None and parse_category_type(req_type) != type_:
            raise IcostError('INVALID_ARGUMENTS', '--type conflicts with the parent category type')
        level = 1
        parent_id = parent['id']
    natural = {c['id']: i for i, c in enumerate(categories)}
    siblings = [c for c in categories if c.get('bookId') == book['id'] and c.get('type') == type_
                and c.get('level') == level and (c.get('parentId') or None) == parent_id
                and not c.get('deleted') and not c.get('archived')]
    siblings.sort(key=lambda c: (c.get('index', 0), natural[c['id']]))
    if not siblings:
        raise IcostError('INVALID_ORDER', 'No active sibling categories to reorder in this scope')
    ordered = _parse_order(options.order, siblings, 'category')
    if [c['id'] for c in ordered] == [c['id'] for c in siblings]:
        raise IcostError('NOTHING_TO_CHANGE', 'Categories already have that order')
    sorted_indexes = sorted(c.get('index', 0) for c in siblings)
    target_index = {c['id']: sorted_indexes[pos] for pos, c in enumerate(ordered)}
    now = now_ms()
    ops, changes, expected_rows = [], [], []
    for c in siblings:
        new_index = target_index[c['id']]
        changed = new_index != c.get('index')
        if changed:
            ops.append(tx_update('ICRecordTypeModelV2', c['id'], category_locks(c),
                                 {'index': new_index, 'modifyTp': now, 'syncStatus': 0}))
            changes.append({'field': 'index', 'categoryId': c['id'], 'title': c.get('title'),
                            'from': c.get('index'), 'to': new_index})
        after = project_category(c)
        after['index'] = new_index
        if changed:
            after['modifyTp'] = now
            after['syncStatus'] = 0
        expected_rows.append({'id': c['id'], 'title': c.get('title'), 'changed': changed, 'after': after})
    before_order = [{'id': c['id'], 'title': c.get('title'), 'index': c.get('index')} for c in siblings]
    after_order = [{'id': c['id'], 'title': c.get('title'), 'index': target_index[c['id']]} for c in ordered]
    payload = {'kind': 'category-reorder', 'bookId': book['id'], 'parentId': parent_id, 'type': type_,
               'before': before_order, 'after': after_order}
    return {
        'kind': 'category-reorder', 'targetId': parent_id or ('book:' + book['id']),
        'target': {'type': 'category', 'id': parent_id} if parent_id else {'type': 'category-top', 'id': None},
        'planHash': _plan_hash(payload),
        'before': {'book': {'id': book['id'], 'title': book['title']}, 'type': type_,
                   'parent': {'id': parent['id'], 'title': parent['title']} if parent else None,
                   'order': before_order},
        'after': {'order': after_order},
        'changes': changes,
        'warnings': ['Sibling categories receive a permutation of their existing index value set '
                     '(no cross-scope index collisions); restart iCost (--restart-app) and verify the order in the UI'],
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {},
        'check': {'action': 'reorder', 'rows': expected_rows},
    }


# --------------------------------------------------------------------- archive

def _plan_archive(options, ctx, archive: bool):
    categories = ctx.get('categories', [])
    books = ctx.get('books', [])
    cat = resolve_category(categories, options.category, books=books, book=getattr(options, 'book', None),
                           type_=getattr(options, 'type', None), level=getattr(options, 'level', None),
                           parent=getattr(options, 'parent', None))
    _require_writable_target(cat, books, allow_archived=True)
    if bool(cat.get('archived')) == archive and cat.get('level') != 0:
        raise IcostError('NOTHING_TO_CHANGE', 'Category is already archived' if archive else 'Category is already active')
    include_children = bool(getattr(options, 'include_children', False))
    children = [c for c in categories if (c.get('parentId') or None) == cat['id'] and not c.get('deleted')]
    affected_children = [c for c in children if (bool(c.get('archived')) != archive) and
                         not (c.get('bookId') in (None, '') or (books and not any(b.get('id') == c.get('bookId') for b in books)))]
    if archive and cat.get('level') == 0 and affected_children and not include_children:
        raise IcostError('CATEGORY_HAS_CHILDREN',
                         f'Category {cat.get("title")!r} has {len(affected_children)} active child categor(ies); '
                         'pass --include-children to archive the parent and all active children together')
    rows = []  # (cat, changed)
    if bool(cat.get('archived')) != archive:
        rows.append((cat, True))
    else:
        rows.append((cat, False))
    if include_children:
        for child in children:
            if child.get('bookId') in (None, '') or (books and not any(b.get('id') == child.get('bookId') for b in books)):
                continue
            if bool(child.get('archived')) != archive:
                rows.append((child, True))
            elif archive is False:
                pass
    changed_rows = [(c, True) for c, changed in rows if changed]
    if not changed_rows:
        raise IcostError('NOTHING_TO_CHANGE', 'Categories already match the requested archive state')
    now = now_ms()
    ops, expected_rows, changes = [], [], []
    for item, _ in rows:
        changed = bool(item.get('archived')) != archive
        if changed:
            ops.append(tx_update('ICRecordTypeModelV2', item['id'], category_locks(item),
                                 {'isArchived': archive, 'modifyTp': now, 'syncStatus': 0}))
            changes.append({'field': 'archived', 'categoryId': item['id'], 'title': item.get('title'),
                            'from': bool(item.get('archived')), 'to': archive})
        after = project_category(item)
        after['archived'] = archive
        if changed:
            after['modifyTp'] = now
            after['syncStatus'] = 0
        expected_rows.append({'id': item['id'], 'changed': changed, 'after': after})
    kind = 'category-archive' if archive else 'category-unarchive'
    payload = {'kind': kind, 'targetId': cat['id'], 'before': _core(cat),
               'after': {**_core({**cat, 'archived': archive}), 'oldModifyTp': cat.get('modifyTp')},
               'children': [{'id': c['id'], 'title': c.get('title'), 'archived': archive}
                            for c, changed in changed_rows if c['id'] != cat['id']]}
    warnings = ['Archived categories stay in the database and keep their records; iCost hides them from the picker']
    if include_children and len(changed_rows) > 1:
        warnings.append(f'{len(changed_rows) - 1} child categor(ies) will be archived/unarchived in the same transaction')
    return {
        'kind': kind, 'targetId': cat['id'], 'target': {'type': 'category', 'id': cat['id']},
        'planHash': _plan_hash(payload), 'before': project_category(cat),
        'after': {'category': expected_rows[0]['after'],
                  'children': [r['after'] for r in expected_rows[1:]]},
        'changes': changes, 'warnings': warnings,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'categoryId': cat['id']},
        'check': {'action': 'archive', 'rows': expected_rows},
    }


def plan_archive(options, ctx):
    return _plan_archive(options, ctx, True)


def plan_unarchive(options, ctx):
    return _plan_archive(options, ctx, False)


# --------------------------------------------------------------------- delete

def plan_delete(options, ctx):
    categories = ctx.get('categories', [])
    books = ctx.get('books', [])
    cat = resolve_category(categories, options.category, books=books, book=getattr(options, 'book', None),
                           type_=getattr(options, 'type', None), level=getattr(options, 'level', None),
                           parent=getattr(options, 'parent', None))
    _require_writable_target(cat, books)
    children = [c for c in categories if (c.get('parentId') or None) == cat['id'] and not c.get('deleted')]
    active_children = [c for c in children if not c.get('archived')]
    archived_children = [c for c in children if c.get('archived')]
    if active_children:
        raise IcostError('CATEGORY_HAS_CHILDREN',
                         f'Category {cat.get("title")!r} has {len(active_children)} active child categor(ies) '
                         f'({", ".join(c.get("title", "") for c in active_children[:5])}); delete/archive the children first '
                         'or use `category archive --include-children`')
    if archived_children:
        raise IcostError('CATEGORY_HAS_ARCHIVED_CHILDREN',
                         f'Category {cat.get("title")!r} has {len(archived_children)} archived child categor(ies); '
                         'restore or remove them first (they cannot be silently orphaned)')
    template_refs = ctx.get('templateRefs') or []
    if template_refs:
        names = ', '.join(str(t.get('name')) for t in template_refs[:5])
        raise IcostError('CATEGORY_IN_USE_TEMPLATE',
                         f'Category {cat.get("title")!r} is referenced by {len(template_refs)} recurring template(s) '
                         f'({names}); change or remove them in iCost before deleting the category')
    budget_refs = ctx.get('budgetRefs') or []
    if budget_refs:
        raise IcostError('CATEGORY_IN_USE_BUDGET',
                         f'Category {cat.get("title")!r} is referenced by {len(budget_refs)} budget row(s); '
                         'remove it from those budgets in iCost before deleting the category')
    refs = ctx.get('categoryRefs') or []
    if len(refs) > 5000:
        raise IcostError('CATEGORY_TOO_MANY_RECORDS',
                         f'Category is referenced by {len(refs)} active records; readback verification is capped at 5000')
    migrate_selector = getattr(options, 'migrate_to', None)
    target = None
    if migrate_selector is not None:
        target = resolve_category(categories, migrate_selector, books=books, book=cat.get('bookId'))
        if target['id'] == cat['id']:
            raise IcostError('INVALID_MIGRATE_TARGET', '--migrate-to cannot be the category being deleted')
        if target.get('bookId') != cat.get('bookId') or target.get('type') != cat.get('type'):
            raise IcostError('INVALID_MIGRATE_TARGET',
                             '--migrate-to must be an active category in the same book and same type')
        _require_writable_target(target, books)
    if refs and target is None:
        raise IcostError('CATEGORY_IN_USE',
                         f'Category {cat.get("title")!r} is referenced by {len(refs)} active record(s); '
                         'pass --migrate-to <target-category> to migrate them in the same transaction (records are never orphaned)')
    now = now_ms()
    ops, migrated = [], []
    for rec in refs:
        locks = _record_lock_fields(rec)
        ops.append(tx_update('ICRecordModel', rec['id'], locks, {
            'typePkey': target['id'], 'typeIconTitle': target.get('title'),
            'typeIconName': target.get('imageName'), 'modifyTp': now, 'syncStatus': 0}))
        migrated.append({'id': rec['id'], 'old': rec})
    ops.append(tx_update('ICRecordTypeModelV2', cat['id'], category_locks(cat),
                         {'isDeleted': True, 'modifyTp': now, 'syncStatus': 0}))
    after = project_category(cat)
    after['deleted'] = True
    after['modifyTp'] = now
    after['syncStatus'] = 0
    target_core = _core(target) if target else None
    payload = {'kind': 'category-delete', 'targetId': cat['id'], 'before': _core(cat),
               'after': {'deleted': True, 'targetId': target['id'] if target else None,
                         'records': [r['id'] for r in migrated]},
               'targetBefore': target_core}
    changes = [{'field': 'deleted', 'from': False, 'to': True, 'categoryId': cat['id'], 'title': cat.get('title')}]
    for item in migrated:
        old = item['old']
        changes.append({'field': 'categoryMigration', 'recordId': old['id'], 'amount': old.get('amount'),
                        'remark': old.get('remark'), 'from': {'typePkey': old.get('categoryId'),
                        'typeIconTitle': old.get('categoryIconTitle'), 'typeIconName': old.get('categoryIconName')},
                        'to': {'typePkey': target['id'], 'typeIconTitle': target.get('title'),
                               'typeIconName': target.get('imageName')}})
    warnings = ['Delete is a soft delete (isDeleted=true): the row stays in the Realm and iCost hides it; '
                'it is not restorable through the CLI without restoring a backup']
    if migrated:
        warnings.append(f'{len(migrated)} active record(s) will be migrated to {target.get("title")!r} '
                        f'({target["id"]}) in the same transaction')
    return {
        'kind': 'category-delete', 'targetId': cat['id'], 'target': {'type': 'category', 'id': cat['id']},
        'planHash': _plan_hash(payload), 'before': project_category(cat),
        'after': {'category': after, 'migrateTo': project_category(target) if target else None,
                  'migratedRecords': [{'id': r['id'], 'old': r['old']} for r in migrated]},
        'changes': changes, 'warnings': warnings,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'categoryId': cat['id'], 'recordIds': [r['id'] for r in migrated][:5000]},
        'check': {'action': 'delete', 'category': after, 'migrateTo': target_core,
                  'records': [{'id': r['id'], 'old': r['old']} for r in migrated], 'modifyTp': now},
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


def _record_relabel_ok(old, got, *, expected_triple, now):
    diffs = []
    checks = {'typePkey': expected_triple[0], 'typeIconTitle': expected_triple[1],
              'typeIconName': expected_triple[2], 'modifyTp': now, 'syncStatus': 0}
    untouched = ('amount', 'remark', 'timestamp', 'bookId', 'accountId', 'currency', 'rates', 'status',
                 'type', 'noCount', 'noBudget', 'tagKeys', 'locationName', 'locationShortName',
                 'locationInfo')
    for field, exp in checks.items():
        value = got.get('categoryId') if field == 'typePkey' else (
            got.get('categoryIconTitle') if field == 'typeIconTitle' else (
                got.get('categoryIconName') if field == 'typeIconName' else got.get(field)))
        if field == 'modifyTp':
            equal = float(value or 0) == float(exp)
        else:
            equal = value == exp
        if not equal:
            diffs.append({'field': field, 'expected': exp, 'actual': value})
    for field in untouched:
        old_value, new_value = old.get(field), got.get(field)
        if field == 'timestamp' and isinstance(old_value, (int, float)) and isinstance(new_value, (int, float)):
            equal = float(old_value) == float(new_value)
        else:
            equal = old_value == new_value
        if not equal:
            diffs.append({'field': field, 'expected': old_value, 'actual': new_value})
    return diffs


def verify(plan, data):
    check = plan['check']
    action = check['action']
    categories = data.get('categories', [])
    by_id = {c['id']: c for c in categories}
    if action == 'create':
        actual = by_id.get(check['categoryId']) or (data.get('category') or None)
        diffs = []
        if actual is None:
            diffs.append({'field': 'category', 'expected': check['categoryId'], 'actual': None})
        else:
            diffs += _cmp(check['category'], actual, CATEGORY_COMPARE_FIELDS)
            peers = [c for c in categories if c['id'] != actual['id'] and c.get('bookId') == actual.get('bookId')
                     and c.get('type') == actual.get('type') and c.get('level') == actual.get('level')
                     and (c.get('parentId') or None) == (actual.get('parentId') or None)
                     and not c.get('deleted') and (c.get('title') or '').casefold() == (actual.get('title') or '').casefold()]
            if peers:
                diffs.append({'field': 'titleUniqueness', 'expected': 'unique',
                              'actual': [p['id'] for p in peers]})
        return not diffs, {'category': actual, 'totalCategories': len(categories)}, diffs
    if action == 'edit':
        actual = by_id.get(check['category']['id'])
        diffs = []
        if actual is None:
            diffs.append({'field': 'category', 'expected': check['category']['id'], 'actual': None})
        else:
            diffs += _cmp(check['category'], actual, CATEGORY_COMPARE_FIELDS)
        record_map = data.get('recordMap') or {}
        for item in check.get('records', []):
            got = record_map.get(item['id'])
            if got is None:
                diffs.append({'field': f'record.{item["id"]}', 'expected': 'present', 'actual': None})
                continue
            diffs += [{'field': f'record.{item["id"]}.{d["field"]}', 'expected': d['expected'], 'actual': d['actual']}
                      for d in _record_relabel_ok(item['old'], got,
                                                  expected_triple=(None, check['expectedTitle'], check['expectedIconName']),
                                                  now=check['modifyTp'])
                      if not d['field'].startswith('typePkey')]
            if got.get('categoryId') != item['old'].get('categoryId'):
                diffs.append({'field': f'record.{item["id"]}.categoryId', 'expected': item['old'].get('categoryId'),
                              'actual': got.get('categoryId')})
        # unsynced records keep their snapshots; the category row is the source of truth
        refs = data.get('categoryRefs') or []
        return not diffs, {'category': actual, 'referencingRecords': len(refs)}, diffs
    if action == 'batch':
        diffs = []
        states = []
        for item in check['rows']:
            actual = by_id.get(item['id'])
            if actual is None:
                diffs.append({'field': f'category.{item["id"]}', 'expected': 'present', 'actual': None})
                continue
            diffs += _cmp(item['after'], actual, CATEGORY_COMPARE_FIELDS, prefix=f'category.{item["id"]}.')
            states.append({'id': item['id'], 'title': actual.get('title'), 'imageName': actual.get('imageName'),
                           'iconStyle': actual.get('iconStyle'), 'iconColorHex': actual.get('iconColorHex'),
                           'syncStatus': actual.get('syncStatus')})
        for item in check.get('unchanged', []):
            actual = by_id.get(item['id'])
            if actual is None:
                diffs.append({'field': f'unchanged.{item["id"]}', 'expected': 'present', 'actual': None})
                continue
            for field, exp in item['core'].items():
                got = actual.get(field)
                if field in ('oldModifyTp', 'timestamp') and isinstance(exp, (int, float)) and isinstance(got, (int, float)):
                    equal = float(exp) == float(got)
                elif field == 'oldModifyTp':
                    equal = float(exp or 0) == float(actual.get('modifyTp') or 0)
                else:
                    equal = exp == got
                if not equal:
                    diffs.append({'field': f'unchanged.{item["id"]}.{field}', 'expected': exp,
                                  'actual': got if field != 'oldModifyTp' else actual.get('modifyTp')})
        return not diffs, {'categories': states}, diffs
    if action == 'reorder':
        diffs = []
        order = []
        for item in check['rows']:
            actual = by_id.get(item['id'])
            if actual is None:
                diffs.append({'field': f'category.{item["id"]}', 'expected': 'present', 'actual': None})
                continue
            diffs += _cmp(item['after'], actual, CATEGORY_COMPARE_FIELDS, prefix=f'category.{item["id"]}.')
            order.append({'id': item['id'], 'title': item['title'], 'index': actual.get('index')})
        order.sort(key=lambda entry: entry['index'] if entry['index'] is not None else 10**9)
        return not diffs, {'order': order}, diffs
    if action == 'archive':
        diffs = []
        states = []
        for item in check['rows']:
            actual = by_id.get(item['id'])
            if actual is None:
                diffs.append({'field': f'category.{item["id"]}', 'expected': 'present', 'actual': None})
                continue
            diffs += _cmp(item['after'], actual, CATEGORY_COMPARE_FIELDS, prefix=f'category.{item["id"]}.')
            states.append({'id': item['id'], 'title': actual.get('title'), 'archived': actual.get('archived'),
                           'deleted': actual.get('deleted'), 'syncStatus': actual.get('syncStatus')})
        return not diffs, {'categories': states}, diffs
    if action == 'delete':
        diffs = []
        actual = by_id.get(check['category']['id']) or data.get('category')
        if actual is None:
            diffs.append({'field': 'category', 'expected': check['category']['id'], 'actual': None})
        else:
            diffs += _cmp(check['category'], actual, CATEGORY_COMPARE_FIELDS)
        target = check.get('migrateTo')
        if target is not None:
            t_actual = by_id.get(target['id'])
            if t_actual is None:
                diffs.append({'field': 'migrateTo', 'expected': target['id'], 'actual': None})
            else:
                diffs += _cmp(target, t_actual, tuple(k for k in target if k != 'oldModifyTp'), prefix='migrateTo.')
        refs = data.get('categoryRefs') or []
        if refs:
            diffs.append({'field': 'categoryRefs', 'expected': 0, 'actual': len(refs)})
        record_map = data.get('recordMap') or {}
        for item in check.get('records', []):
            got = record_map.get(item['id'])
            if got is None:
                diffs.append({'field': f'record.{item["id"]}', 'expected': 'present', 'actual': None})
                continue
            diffs += [{'field': f'record.{item["id"]}.{d["field"]}', 'expected': d['expected'], 'actual': d['actual']}
                      for d in _record_relabel_ok(item['old'], got,
                                                  expected_triple=(target['id'], target['title'], target['imageName']),
                                                  now=check['modifyTp'])]
        return not diffs, {'category': actual, 'migrateTo': by_id.get(target['id']) if target else None,
                           'remainingRefs': len(refs), 'migratedRecords': len(record_map)}, diffs
    raise IcostError('INTERNAL_ERROR', f'Unknown category verification action: {action}')


PLANNERS = {
    'category-create': plan_create,
    'category-edit': plan_edit,
    'category-batch-icon': plan_batch_icon,
    'category-reorder': plan_reorder,
    'category-archive': plan_archive,
    'category-unarchive': plan_unarchive,
    'category-delete': plan_delete,
}
KINDS = set(PLANNERS)


def plan(kind, options, ctx):
    fn = PLANNERS.get(kind)
    if fn is None:
        raise IcostError('INVALID_ARGUMENTS', f'Unsupported category plan kind: {kind}')
    return fn(options, ctx)
