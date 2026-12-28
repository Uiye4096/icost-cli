"""Account book (ICMutipleBookModel) read-only views and guarded writes (v0.9).

Verified against iCost 4.7.0 (schema 25101000101, Realm format 23) and live ICMutipleBookModel rows:
  * `status`: 0 and 1 = active (App-created books can be status=1), 2 = soft-deleted
  * `type`: 0 = standard ledger book, 8 = investment book
  * `isArchived`: false (active) / true (archived)
  * `isDefault`: bool (false on multi-books; protected against archive)
  * `iconName` default `"icon_58"`, `iconColorHex` default `"#FAC74E"`, `iconStyle` 0 or 3
  * `book create` also seeds standard type=0/1 preset categories (ICRecordTypeModelV2)
    from `presetCategory.plist` in the same transaction unless `--no-seed-categories` is set.
"""
from __future__ import annotations

from pathlib import Path
import plistlib
import re

from icost_currencies import currency_code
from icost_reader import IcostError
from icost_realm import _plan_hash, tx_create, tx_update
from icost_reimburse import _deterministic_pkey
from icost_requests import is_default_book, resolve, resolve_book_ref
import icost_realm as _realm_module


def now_ms():
    return _realm_module.now_ms()


KINDS = ('book-create', 'book-rename', 'book-archive', 'book-unarchive')
UUID_RE = re.compile(r'^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$')
HEX_COLOR_RE = re.compile(r'^#(?:[0-9A-Fa-f]{6}|[0-9A-Fa-f]{8})$')
DEFAULT_BOOK_ICON = 'icon_58'
DEFAULT_BOOK_COLOR = '#FAC74E'
PRESET_CATEGORY_PLIST = Path('/Applications/iCost.app/Contents/Resources/presetCategory.plist')


def _validate_book_title(title: str) -> str:
    if not isinstance(title, str):
        raise IcostError('BOOK_NAME_INVALID', 'Book name must be text')
    trimmed = title.strip()
    if not trimmed or len(trimmed) > 100:
        raise IcostError('BOOK_NAME_INVALID', 'Book name must be 1..100 characters after trimming')
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in trimmed):
        raise IcostError('BOOK_NAME_INVALID', 'Book name must not contain control characters')
    return trimmed


def _load_preset_categories(book_id: str, now: float) -> list[dict]:
    """Build standard preset ICRecordTypeModelV2 ops matching iCost type=0 book seeding."""
    if not PRESET_CATEGORY_PLIST.is_file():
        return []
    try:
        with PRESET_CATEGORY_PLIST.open('rb') as stream:
            data = plistlib.load(stream)
    except (OSError, ValueError, plistlib.InvalidFileException):
        return []
    if not isinstance(data, list) or not data or not isinstance(data[0], list):
        return []
    b0 = data[0]
    ops = []
    seen_pkeys = set()
    for rtype, group in enumerate(b0[:2]):
        if not isinstance(group, list):
            continue
        for idx, item in enumerate(group):
            code = (item.get('code') or '').strip()
            title = (item.get('title') or '').strip()
            img = (item.get('imageName') or '').strip()
            if not code or not title or not img:
                continue
            parent_pk = f'{book_id}{rtype}{code}'
            if parent_pk in seen_pkeys:
                continue
            seen_pkeys.add(parent_pk)
            ops.append(tx_create('ICRecordTypeModelV2', parent_pk, {
                'modifyTp': now, 'syncStatus': 0, 'status': 0, 'timestamp': now,
                'index': idx, 'type': rtype, 'title': title, 'imageName': img,
                'bookId': book_id, 'iconColorHex': None, 'iconStyle': 0,
                'customIconUrl': None, 'level': 0, 'releatedTypePkey': None,
                'isDefault': 0, 'isDeleted': False, 'isArchived': False,
            }))
            subs = item.get('subTypes') or []
            for s_idx, sub in enumerate(subs):
                scode = (sub.get('code') or '').strip()
                stitle = (sub.get('title') or '').strip()
                simg = (sub.get('imageName') or '').strip()
                if not scode or not stitle or not simg:
                    continue
                sub_pk = f'{book_id}{rtype}{scode}'
                if sub_pk in seen_pkeys:
                    continue
                seen_pkeys.add(sub_pk)
                ops.append(tx_create('ICRecordTypeModelV2', sub_pk, {
                    'modifyTp': now, 'syncStatus': 0, 'status': 0, 'timestamp': now,
                    'index': s_idx, 'type': rtype, 'title': stitle, 'imageName': simg,
                    'bookId': book_id, 'iconColorHex': None, 'iconStyle': 0,
                    'customIconUrl': None, 'level': 1, 'releatedTypePkey': parent_pk,
                    'isDefault': 0, 'isDeleted': False, 'isArchived': False,
                }))
    return ops


# --------------------------------------------------------------------------- context

def load_context(kind, options, reader, realm_path):
    from icost_realm import capture
    req = {'action': 'writeContext'}
    return capture(req, reader, realm_path)


# --------------------------------------------------------------------------- write: create / rename / archive / unarchive

def plan_create(options, ctx):
    title = _validate_book_title(options.name)
    all_books = [b for b in ctx.get('books', []) if b.get('status') in (0, 1)]
    if title.casefold() == 'default' or title == '默认账本' or any((b.get('title') or '').strip() == title for b in all_books):
        raise IcostError('BOOK_NAME_DUPLICATE', f'A book named {title!r} already exists')

    book_id = getattr(options, 'book_id', None)
    if book_id is not None:
        book_id = book_id.strip().upper()
        if not UUID_RE.fullmatch(book_id):
            raise IcostError('INVALID_ARGUMENTS', '--id must be a valid UUID')
        if any(b.get('id') == book_id for b in ctx.get('books', [])):
            raise IcostError('DUPLICATE_PKEY', f'Book ID {book_id} already exists')
    else:
        used_book_pkeys = {b['id'] for b in ctx.get('books', []) if b.get('id')}
        book_seed = {'title': title, 'count': len(ctx.get('books', []))}
        attempt = 0
        while True:
            cur_seed = book_seed if attempt == 0 else {**book_seed, 'attempt': attempt}
            book_id = _deterministic_pkey('book-create', cur_seed)
            if book_id not in used_book_pkeys:
                break
            attempt += 1

    cur = getattr(options, 'currency', None)
    if cur is not None:
        cur = currency_code(cur)

    icon_name = (getattr(options, 'icon', None) or DEFAULT_BOOK_ICON).strip()
    if not icon_name or len(icon_name) > 100:
        raise IcostError('INVALID_ARGUMENTS', '--icon must be 1..100 characters')

    color = getattr(options, 'color', None)
    if color is not None:
        color = color.strip()
        if not HEX_COLOR_RE.fullmatch(color):
            raise IcostError('INVALID_ARGUMENTS', '--color must be #RRGGBB or #AARRGGBB')
    else:
        color = DEFAULT_BOOK_COLOR

    style = getattr(options, 'style', None)
    if style is not None:
        if style not in (0, 3):
            raise IcostError('INVALID_ARGUMENTS', '--style must be 0 or 3')
    else:
        style = 0

    now = now_ms()
    book_fields = {
        'modifyTp': now, 'syncStatus': 0, 'status': 0, 'timestamp': now,
        'type': 0, 'title': title, 'iconName': icon_name, 'iconColorHex': color,
        'customIconUrl': None, 'iconStyle': style, 'currency': cur,
        'isDefault': False, 'isArchived': False,
    }
    ops = [tx_create('ICMutipleBookModel', book_id, book_fields)]
    seeded_count = 0
    if not bool(getattr(options, 'no_seed_categories', False)):
        cat_ops = _load_preset_categories(book_id, now)
        ops.extend(cat_ops)
        seeded_count = len(cat_ops)

    after = {'id': book_id, **book_fields, 'archived': False, 'seededCategories': seeded_count}
    changes = [{'field': 'book', 'from': None, 'to': title}]
    if seeded_count:
        changes.append({'field': 'seededCategories', 'from': 0, 'to': seeded_count})
    warnings = ['Book create writes ICMutipleBookModel (status=0, type=0, syncStatus=0) in one tx']
    payload = {
        'kind': 'book-create', 'targetId': book_id,
        'after': {'title': title, 'currency': cur, 'iconName': icon_name,
                  'iconColorHex': color, 'iconStyle': style, 'seededCategories': seeded_count},
    }
    return {
        'kind': 'book-create', 'targetId': book_id,
        'target': {'type': 'book', 'id': book_id},
        'planHash': _plan_hash(payload),
        'before': None, 'after': after, 'changes': changes, 'warnings': warnings,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'bookId': book_id},
        'expectBookId': book_id,
        'expectFields': {'title': title, 'status': 0, 'archived': False, 'syncStatus': 0, 'currency': cur},
        'expectSeededCount': seeded_count,
    }


def plan_rename(options, ctx):
    candidates = [b for b in ctx.get('books', []) if b.get('status') in (0, 1)]
    book = resolve_book_ref(candidates, options.book, active_only=False, allow_synthetic=False)
    if is_default_book(book):
        raise IcostError('BOOK_PROTECTED', 'Built-in default book cannot be renamed through ICMutipleBookModel')
    new_title = _validate_book_title(options.name)
    if new_title == book.get('title'):
        raise IcostError('BOOK_NAME_UNCHANGED', 'New book name is identical to the current name')
    if any(b['id'] != book['id'] and (b.get('title') or '').strip() == new_title for b in candidates):
        raise IcostError('BOOK_NAME_DUPLICATE', f'Another book already uses the name {new_title!r}')

    now = now_ms()
    expect = {
        'title': book.get('title'), 'status': book.get('status'),
        'isArchived': bool(book.get('archived')), 'modifyTp': book.get('modifyTp'),
    }
    sets = {'title': new_title, 'modifyTp': now, 'syncStatus': 0}
    ops = [tx_update('ICMutipleBookModel', book['id'], expect, sets)]

    before = dict(book)
    after = dict(book)
    after['title'] = new_title
    after['modifyTp'] = now
    after['syncStatus'] = 0

    payload = {'kind': 'book-rename', 'targetId': book['id'], 'before': {'title': book.get('title')}, 'after': {'title': new_title}}
    return {
        'kind': 'book-rename', 'targetId': book['id'],
        'target': {'type': 'book', 'id': book['id']},
        'planHash': _plan_hash(payload),
        'before': before, 'after': after,
        'changes': [{'field': 'title', 'from': book.get('title'), 'to': new_title}],
        'warnings': ['Book rename writes ICMutipleBookModel (syncStatus=0); restart iCost to refresh UI/sync'],
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'bookId': book['id']},
        'expectBookId': book['id'],
        'expectFields': {'title': new_title, 'status': book.get('status'), 'archived': bool(book.get('archived')), 'syncStatus': 0},
    }


def plan_archive(options, ctx, *, archive: bool):
    all_active = [b for b in ctx.get('books', []) if b.get('status') in (0, 1)]
    book = resolve_book_ref(all_active, options.book, active_only=False, allow_synthetic=False)
    currently_archived = bool(book.get('archived'))
    if archive and currently_archived:
        raise IcostError('BOOK_ALREADY_ARCHIVED', f'Book {book.get("title")!r} is already archived')
    if not archive and not currently_archived:
        raise IcostError('BOOK_NOT_ARCHIVED', f'Book {book.get("title")!r} is not archived')
    if archive:
        if book.get('isDefault') or is_default_book(book):
            raise IcostError('CANNOT_ARCHIVE_DEFAULT_BOOK', 'Default book cannot be archived')
        unarchived = [b for b in all_active if not b.get('archived') and not is_default_book(b)]
        if len(unarchived) <= 1:
            raise IcostError('CANNOT_ARCHIVE_LAST_BOOK', 'Cannot archive the only remaining active book')

    now = now_ms()
    expect = {
        'title': book.get('title'), 'status': book.get('status'),
        'isArchived': currently_archived, 'modifyTp': book.get('modifyTp'),
    }
    sets = {'isArchived': archive, 'modifyTp': now, 'syncStatus': 0}
    ops = [tx_update('ICMutipleBookModel', book['id'], expect, sets)]

    before = dict(book)
    after = dict(book)
    after['archived'] = archive
    after['modifyTp'] = now
    after['syncStatus'] = 0

    kind = 'book-archive' if archive else 'book-unarchive'
    payload = {'kind': kind, 'targetId': book['id'], 'before': {'archived': currently_archived}, 'after': {'archived': archive}}
    return {
        'kind': kind, 'targetId': book['id'],
        'target': {'type': 'book', 'id': book['id']},
        'planHash': _plan_hash(payload),
        'before': before, 'after': after,
        'changes': [{'field': 'archived', 'from': currently_archived, 'to': archive}],
        'warnings': [f'Book {"archive" if archive else "unarchive"} sets isArchived={str(archive).lower()}, syncStatus=0'],
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'bookId': book['id']},
        'expectBookId': book['id'],
        'expectFields': {'title': book.get('title'), 'status': book.get('status'), 'archived': archive, 'syncStatus': 0},
    }


def plan(kind, options, ctx):
    if kind == 'book-create':
        return plan_create(options, ctx)
    if kind == 'book-rename':
        return plan_rename(options, ctx)
    if kind == 'book-archive':
        return plan_archive(options, ctx, archive=True)
    if kind == 'book-unarchive':
        return plan_archive(options, ctx, archive=False)
    raise IcostError('INTERNAL_ERROR', f'Unknown book kind {kind}')


def verify(plan_obj, data):
    bid = plan_obj['expectBookId']
    book = data.get('book') or next((b for b in data.get('books', []) if b.get('id') == bid), None)
    diffs = []
    if book is None:
        diffs.append({'field': 'book', 'expected': bid, 'actual': None})
        return False, {'book': None}, diffs
    for field, exp in plan_obj['expectFields'].items():
        got = book.get(field)
        if field == 'currency':
            if (got or None) != (exp or None):
                diffs.append({'field': field, 'expected': exp, 'actual': got})
        elif got != exp:
            diffs.append({'field': field, 'expected': exp, 'actual': got})
    seeded = plan_obj.get('expectSeededCount')
    if seeded:
        actual_seeded = sum(1 for c in data.get('categories', []) if c.get('bookId') == bid and not c.get('deleted'))
        if actual_seeded < seeded:
            diffs.append({'field': 'seededCategories', 'expected': seeded, 'actual': actual_seeded})
    return not diffs, {'book': book}, diffs
