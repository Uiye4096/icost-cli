"""Tag and tag-group management (v0.6).

Tags and tag groups live in ``ICRecordTagModel`` / ``ICRecordTagGroupModel``.
Tags are global (not per book); records reference tag pKeys in the
``ICRecordModel.tagKeys`` string (``#``-joined uppercase pKeys).  Every write
is planned against one fresh writeContext snapshot and committed by the native
writer ``tx`` command in a single all-or-nothing transaction.

Safety rules:
  * titles are unique (case-insensitive) and cannot contain control characters
    or ``#`` (it is the tagKeys/URL delimiter);
  * new rows get ``status=0``, ``syncStatus=0``, ``timestamp=now`` (groups keep
    the observed ``timestamp=0``), ``index = global max + 1``;
  * deleting a tag requires both ``--force`` and an explicit dangling policy
    (``--strip-records`` cleans referencing records in the same transaction;
    ``--leave-dangling`` mirrors the historical App behaviour and warns);
  * deleting a tag group moves its member tags back to the default group
    (``groupId=null``) or a requested target group in the same transaction.
"""
from __future__ import annotations

import uuid

from icost_catalog import catalog
from icost_reader import IcostError
from icost_realm import (TAG_FIELD_TYPES, TAG_GROUP_FIELD_TYPES, _plan_hash, new_pkey,
                         tx_create, tx_delete, tx_update, _record_lock_fields)
import icost_realm as _realm_module


def now_ms():
    return _realm_module.now_ms()

TAG_TITLE_MAX = 50
GROUP_TITLE_MAX = 30
UUID_RE = __import__('re').compile(r'^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$')


# --------------------------------------------------------------------- helpers

def _deterministic_pkey(prefix: str, seed: dict) -> str:
    from icost_requests import canonical
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f'icost-cli:{prefix}:' + canonical(seed))).upper()


def _has_control(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in text)


def validate_tag_title(value, *, code='INVALID_TAG_TITLE') -> str:
    if not isinstance(value, str):
        raise IcostError(code, 'Tag title must be text')
    trimmed = value.strip()
    if not trimmed or len(trimmed) > TAG_TITLE_MAX:
        raise IcostError(code, f'Tag title must be 1..{TAG_TITLE_MAX} characters after trimming')
    if _has_control(trimmed) or '#' in trimmed:
        raise IcostError(code, 'Tag title must not contain control characters or #')
    return trimmed


def validate_group_title(value) -> str:
    if not isinstance(value, str):
        raise IcostError('INVALID_GROUP_TITLE', 'Tag group title must be text')
    trimmed = value.strip()
    if not trimmed or len(trimmed) > GROUP_TITLE_MAX:
        raise IcostError('INVALID_GROUP_TITLE', f'Tag group title must be 1..{GROUP_TITLE_MAX} characters after trimming')
    if _has_control(trimmed):
        raise IcostError('INVALID_GROUP_TITLE', 'Tag group title must not contain control characters')
    return trimmed


def _title_key(title: str) -> str:
    return (title or '').casefold()


def tag_row(tag: dict) -> dict:
    return {k: tag.get(k) for k in ('id', 'title', 'groupId', 'index', 'colorhex', 'archived',
                                    'status', 'syncStatus', 'modifyTp', 'timestamp')}


def group_row(group: dict) -> dict:
    return {k: group.get(k) for k in ('id', 'title', 'index', 'archived', 'status', 'syncStatus',
                                      'modifyTp', 'timestamp')}


def tag_locks(tag: dict) -> dict:
    return {
        'title': tag.get('title'), 'index': tag.get('index'), 'groupId': tag.get('groupId'),
        'colorhex': tag.get('colorhex'), 'isArchived': bool(tag.get('archived')),
        'status': tag.get('status'), 'modifyTp': tag.get('modifyTp'),
        'syncStatus': tag.get('syncStatus'), 'timestamp': tag.get('timestamp'),
    }


def group_locks(group: dict) -> dict:
    return {
        'title': group.get('title'), 'index': group.get('index'),
        'isArchived': bool(group.get('archived')), 'status': group.get('status'),
        'modifyTp': group.get('modifyTp'), 'syncStatus': group.get('syncStatus'),
        'timestamp': group.get('timestamp'),
    }


def resolve_tag(tags, selector, *, include_archived=True) -> dict:
    if not isinstance(selector, str) or not selector or len(selector) > 512:
        raise IcostError('INVALID_ARGUMENTS', 'Tag selector must be a non-empty name or stable ID')
    pool = list(tags) if include_archived else [t for t in tags if not t.get('archived')]
    by_id = [t for t in pool if t.get('id') == selector]
    matches = by_id if by_id else [t for t in pool if t.get('title') == selector]
    if not matches:
        raise IcostError('TAG_NOT_FOUND', f'No tag matches {selector!r}; run `icost tags list --all`')
    if len(matches) > 1:
        raise IcostError('TAG_AMBIGUOUS', f'Multiple tags match {selector!r}; pass the stable ID')
    return matches[0]


def resolve_group(groups, selector) -> dict:
    if not isinstance(selector, str) or not selector or len(selector) > 512:
        raise IcostError('INVALID_ARGUMENTS', 'Tag group selector must be a non-empty name or stable ID')
    by_id = [g for g in groups if g.get('id') == selector]
    matches = by_id if by_id else [g for g in groups if g.get('title') == selector]
    if not matches:
        raise IcostError('GROUP_NOT_FOUND', f'No tag group matches {selector!r}; run `icost tag-groups list --all`')
    if len(matches) > 1:
        raise IcostError('GROUP_AMBIGUOUS', f'Multiple tag groups match {selector!r}; pass the stable ID')
    return matches[0]


def _group_order_maps(ctx):
    groups = ctx.get('tagGroups', [])
    natural = {g['id']: i for i, g in enumerate(groups)}
    active = sorted([g for g in groups if not g.get('archived')], key=lambda g: (g['index'], natural[g['id']]))
    return groups, active, natural


def _group_members(tags, group_id):
    natural = {t['id']: i for i, t in enumerate(tags)}
    members = [t for t in tags if t.get('groupId') == group_id and not t.get('archived')]
    members.sort(key=lambda t: (t['index'], natural[t['id']]))
    return members


def _parse_order(raw, candidates, label):
    """Parse a comma-separated order list; must be an exact permutation of candidates."""
    if not isinstance(raw, str) or not raw.strip():
        raise IcostError('INVALID_ORDER', f'--order must list every active {label} exactly once')
    parts = [part.strip() for part in raw.split(',')]
    if any(not part for part in parts):
        raise IcostError('INVALID_ORDER', '--order contains an empty item')
    by_id = {c['id']: c for c in candidates}
    by_title = {}
    for c in candidates:
        by_title.setdefault(c['title'], []).append(c)
    ordered = []
    seen = set()
    for part in parts:
        if part in by_id:
            item = by_id[part]
        else:
            matches = by_title.get(part, [])
            if len(matches) != 1:
                raise IcostError('INVALID_ORDER', f'--order item {part!r} does not match a unique active {label} in scope')
            item = matches[0]
        if item['id'] in seen:
            raise IcostError('INVALID_ORDER', f'--order repeats {item["title"]!r}')
        seen.add(item['id'])
        ordered.append(item)
    missing = [c['title'] for c in candidates if c['id'] not in seen]
    if missing:
        raise IcostError('INVALID_ORDER', f'--order is incomplete; missing: {", ".join(missing[:10])}')
    return ordered


def _insert_position(ctx, members, options, new_label='new item'):
    """Return (insert_index, reordered_members+[None]) for --position/--after/--before."""
    selected = [name for name in ('position', 'after', 'before') if getattr(options, name, None) is not None]
    if len(selected) > 1:
        raise IcostError('INVALID_ARGUMENTS', '--position, --after and --before are mutually exclusive')
    if not selected:
        return None, None
    if options.position is not None:
        if isinstance(options.position, bool) or not isinstance(options.position, int):
            raise IcostError('INVALID_ARGUMENTS', '--position must be an integer')
        if options.position < 0 or options.position > len(members):
            raise IcostError('INVALID_ARGUMENTS', f'--position must be between 0 and {len(members)}')
        return options.position, None
    selector = options.after if options.after is not None else options.before
    by_id = {m['id']: i for i, m in enumerate(members)}
    by_title = {}
    for i, m in enumerate(members):
        by_title.setdefault(m['title'], []).append(i)
    if selector in by_id:
        at = by_id[selector]
    else:
        hits = by_title.get(selector, [])
        if len(hits) != 1:
            raise IcostError('TAG_NOT_FOUND' if not hits else 'TAG_AMBIGUOUS',
                             f'Reference tag {selector!r} is not a unique active member of the target group')
        at = hits[0]
    return (at + 1 if options.after is not None else at), None


def _tag_core(tag: dict) -> dict:
    """Business fields bound into plan hashes (syncStatus/new modifyTp excluded)."""
    return {'id': tag.get('id'), 'title': tag.get('title'), 'groupId': tag.get('groupId'),
            'index': tag.get('index'), 'colorhex': tag.get('colorhex'),
            'archived': bool(tag.get('archived')), 'timestamp': tag.get('timestamp'),
            'oldModifyTp': tag.get('modifyTp')}


def _group_core(group: dict) -> dict:
    return {'id': group.get('id'), 'title': group.get('title'), 'index': group.get('index'),
            'archived': bool(group.get('archived')), 'timestamp': group.get('timestamp'),
            'oldModifyTp': group.get('modifyTp')}


def _tag_project(tag: dict) -> dict:
    return tag_row(tag)


def _diff_fields(before: dict, after: dict, fields):
    out = []
    for field in fields:
        if before.get(field) != after.get(field):
            out.append({'field': field, 'from': before.get(field), 'to': after.get(field)})
    return out


# --------------------------------------------------------------------- creators

def plan_tag_create(options, ctx):
    tags = ctx.get('tags', [])
    groups = ctx.get('tagGroups', [])
    title = validate_tag_title(options.title)
    if any(_title_key(t.get('title')) == _title_key(title) for t in tags):
        raise IcostError('TAG_TITLE_CONFLICT', f'A tag named {title!r} already exists (including archived tags)')
    group_id = None
    group = None
    if getattr(options, 'group', None) is not None:
        group = resolve_group(groups, options.group)
        if group.get('archived'):
            raise IcostError('GROUP_ARCHIVED', f'Tag group {group["title"]!r} is archived and cannot receive tags')
        group_id = group['id']
    colorhex = None
    if getattr(options, 'color', None) is not None:
        colorhex = catalog().validate_color(options.color, field='colorhex')
        if colorhex is None:
            raise IcostError('INVALID_COLOR', '--color must be #RRGGBB or #AARRGGBB')
    now = now_ms()
    max_index = max([t.get('index', 0) for t in tags], default=0)
    members = _group_members(tags, group_id) if group_id is not None else _group_members(tags, None)
    insert_at, _ = _insert_position(ctx, members, options)
    new_index = max_index + 1
    reordered = []
    if insert_at is not None:
        base = max_index + 1
        final_ids = [m['id'] for m in members]
        final_ids.insert(insert_at, None)
        for pos, item_id in enumerate(final_ids):
            if item_id is None:
                new_index = base + pos
            else:
                member = next(m for m in members if m['id'] == item_id)
                reordered.append({'id': member['id'], 'title': member['title'],
                                  'from': member['index'], 'to': base + pos, '_member': member})
    explicit_id = getattr(options, 'tag_id', None)
    if explicit_id is not None:
        if not isinstance(explicit_id, str) or not UUID_RE.fullmatch(explicit_id):
            raise IcostError('INVALID_ARGUMENTS', '--id must be an uppercase UUID')
        pkey = explicit_id
        if any(t.get('id') == pkey for t in tags):
            raise IcostError('DUPLICATE_PKEY', f'A tag with pKey {pkey} already exists')
    else:
        seed = {'kind': 'tag-create', 'title': title, 'groupId': group_id, 'colorhex': colorhex,
                'index': new_index, 'reorder': [{'id': r['id'], 'to': r['to']} for r in reordered]}
        pkey = _deterministic_pkey('tag', seed)
    new_tag = {'id': pkey, 'title': title, 'groupId': group_id, 'index': new_index,
               'colorhex': colorhex, 'archived': False, 'status': 0, 'syncStatus': 0,
               'modifyTp': now, 'timestamp': now}
    ops = []
    for item in reordered:
        member = item['_member']
        ops.append(tx_update('ICRecordTagModel', member['id'], tag_locks(member),
                             {'index': item['to'], 'modifyTp': now, 'syncStatus': 0}))
    create_set = {'modifyTp': now, 'syncStatus': 0, 'status': 0, 'timestamp': now, 'title': title,
                  'index': new_index, 'groupId': group_id, 'colorhex': colorhex, 'isArchived': False}
    ops.append(tx_create('ICRecordTagModel', pkey, create_set))
    stable_new = {k: v for k, v in _tag_core(new_tag).items() if k not in ('oldModifyTp', 'timestamp')}
    payload = {'kind': 'tag-create', 'targetId': pkey,
               'before': {'maxIndex': max_index, 'reordered': [{'id': r['id'], 'from': r['from']} for r in reordered]},
               'after': {'tag': stable_new,
                         'reordered': [{'id': r['id'], 'to': r['to']} for r in reordered]}}
    warnings = ['Tags are global (not scoped to a book); the new tag appears in every book once iCost syncs']
    if group is None:
        warnings.append('Tag is created in the default (ungrouped) group')
    changes = [{'field': 'created', 'from': None, 'to': {'id': pkey, 'title': title, 'groupId': group_id,
                                                          'index': new_index, 'colorhex': colorhex}}]
    for item in reordered:
        changes.append({'field': 'index', 'tagId': item['id'], 'title': item['title'],
                        'from': item['from'], 'to': item['to']})
    return {
        'kind': 'tag-create', 'targetId': pkey, 'target': {'type': 'tag', 'id': pkey},
        'planHash': _plan_hash(payload), 'before': {'maxIndex': max_index, 'group': group['title'] if group else None,
                                                    'members': [_tag_core(m) for m in members]},
        'after': {'tag': _tag_project(new_tag), 'reordered': [{'id': r['id'], 'title': r['title'], 'to': r['to']} for r in reordered]},
        'changes': changes, 'warnings': warnings,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'tagId': pkey},
        'check': {'action': 'create', 'tag': _tag_project(new_tag),
                  'reordered': [{'id': r['id'], 'to': r['to']} for r in reordered]},
    }


def plan_group_create(options, ctx):
    groups = ctx.get('tagGroups', [])
    title = validate_group_title(options.title)
    if any(_title_key(g.get('title')) == _title_key(title) for g in groups):
        raise IcostError('GROUP_TITLE_CONFLICT', f'A tag group named {title!r} already exists')
    now = now_ms()
    all_groups, active, natural = _group_order_maps(ctx)
    reorder_changes = []
    if getattr(options, 'index', None) is not None:
        if getattr(options, 'after', None) is not None:
            raise IcostError('INVALID_ARGUMENTS', '--index and --after are mutually exclusive')
        if isinstance(options.index, bool) or not isinstance(options.index, int) or options.index < 0:
            raise IcostError('INVALID_ARGUMENTS', '--index must be a non-negative integer')
        new_index = options.index
    elif getattr(options, 'after', None) is not None:
        target = resolve_group(groups, options.after)
        ids = [g['id'] for g in active]
        if target['id'] not in ids:
            raise IcostError('GROUP_ARCHIVED', f'Reference group {target["title"]!r} is archived')
        at = ids.index(target['id'])
        order_ids = ids[:at + 1] + [None] + ids[at + 1:]
        new_index = at + 1
        for pos, gid in enumerate(order_ids):
            if gid is None:
                continue
            group = next(g for g in active if g['id'] == gid)
            if group['index'] != pos:
                reorder_changes.append({'id': group['id'], 'title': group['title'], 'from': group['index'], 'to': pos, '_group': group})
    else:
        new_index = max([g.get('index', 0) for g in groups], default=-1) + 1
    explicit_id = getattr(options, 'group_id', None)
    if explicit_id is not None:
        if not isinstance(explicit_id, str) or not UUID_RE.fullmatch(explicit_id):
            raise IcostError('INVALID_ARGUMENTS', '--id must be an uppercase UUID')
        if any(g.get('id') == explicit_id for g in groups):
            raise IcostError('DUPLICATE_PKEY', f'A tag group with pKey {explicit_id} already exists')
        pkey = explicit_id
    else:
        seed = {'kind': 'tag-group-create', 'title': title, 'index': new_index,
                'reorder': [{'id': r['id'], 'to': r['to']} for r in reorder_changes]}
        pkey = _deterministic_pkey('tag-group', seed)
    new_group = {'id': pkey, 'title': title, 'index': new_index, 'archived': False, 'status': 0,
                 'syncStatus': 0, 'modifyTp': now, 'timestamp': 0.0}
    ops = []
    for item in reorder_changes:
        group = item['_group']
        ops.append(tx_update('ICRecordTagGroupModel', group['id'], group_locks(group),
                             {'index': item['to'], 'modifyTp': now, 'syncStatus': 0}))
    ops.append(tx_create('ICRecordTagGroupModel', pkey, {
        'modifyTp': now, 'syncStatus': 0, 'status': 0, 'timestamp': 0.0, 'title': title,
        'index': new_index, 'isArchived': False}))
    stable_new = {k: v for k, v in _group_core(new_group).items() if k != 'oldModifyTp'}
    payload = {'kind': 'tag-group-create', 'targetId': pkey,
               'before': {'maxIndex': max([g.get('index', 0) for g in groups], default=-1),
                          'reordered': [{'id': r['id'], 'from': r['from']} for r in reorder_changes]},
               'after': {'group': stable_new,
                         'reordered': [{'id': r['id'], 'to': r['to']} for r in reorder_changes]}}
    changes = [{'field': 'created', 'from': None, 'to': {'id': pkey, 'title': title, 'index': new_index}}]
    for item in reorder_changes:
        changes.append({'field': 'index', 'groupId': item['id'], 'title': item['title'],
                        'from': item['from'], 'to': item['to']})
    return {
        'kind': 'tag-group-create', 'targetId': pkey, 'target': {'type': 'tag-group', 'id': pkey},
        'planHash': _plan_hash(payload),
        'before': {'maxIndex': max([g.get('index', 0) for g in groups], default=-1),
                   'groups': [_group_core(g) for g in groups]},
        'after': {'group': group_row(new_group),
                  'reordered': [{'id': r['id'], 'title': r['title'], 'to': r['to']} for r in reorder_changes]},
        'changes': changes,
        'warnings': ['Tag groups are global; the group appears in iCost after restart/sync'],
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'tagGroupId': pkey, 'tagId': pkey},
        'check': {'action': 'create', 'group': group_row(new_group),
                  'reordered': [{'id': r['id'], 'to': r['to']} for r in reorder_changes]},
    }


# --------------------------------------------------------------------- updates

def _plan_tag_update(options, ctx, *, kind, fields_setter, changes_builder, warnings=None, payload_extra=None):
    tags = ctx.get('tags', [])
    tag = resolve_tag(tags, options.tag)
    now = now_ms()
    set_fields = fields_setter(tag)
    if not set_fields:
        raise IcostError('NOTHING_TO_CHANGE', 'The tag already matches the requested values')
    set_fields = dict(set_fields)
    set_fields['modifyTp'] = now
    set_fields['syncStatus'] = 0
    after = dict(tag_row(tag))
    for key, value in set_fields.items():
        if key in ('modifyTp', 'syncStatus'):
            continue
        field_map = {'isArchived': 'archived', 'colorhex': 'colorhex', 'groupId': 'groupId', 'title': 'title'}
        after[field_map.get(key, key)] = value
    after['modifyTp'] = now
    after['syncStatus'] = 0
    payload = {'kind': kind, 'targetId': tag['id'], 'before': _tag_core(tag), 'after': _tag_core({**after, 'modifyTp': tag.get('modifyTp')})}
    if payload_extra:
        payload['extra'] = payload_extra
    return {
        'kind': kind, 'targetId': tag['id'], 'target': {'type': 'tag', 'id': tag['id']},
        'planHash': _plan_hash(payload), 'before': tag_row(tag), 'after': after,
        'changes': changes_builder(tag_row(tag), after), 'warnings': list(warnings or []),
        'writer': {'op': 'tx', 'ops': [tx_update('ICRecordTagModel', tag['id'], tag_locks(tag), set_fields)]},
        'readbackRequest': {'tagId': tag['id']},
        'check': {'action': 'update', 'tag': after},
    }


def plan_tag_rename(options, ctx):
    tags = ctx.get('tags', [])
    tag = resolve_tag(tags, options.tag)
    title = validate_tag_title(options.title)
    conflict = [t for t in tags if t['id'] != tag['id'] and _title_key(t.get('title')) == _title_key(title)]
    if conflict:
        raise IcostError('TAG_TITLE_CONFLICT', f'Another tag is already named {title!r} (case-insensitive)')

    def setter(current):
        if title == current.get('title'):
            raise IcostError('NOTHING_TO_CHANGE', 'New tag title is identical to the current title')
        return {'title': title}

    def changes(before, after):
        return [{'field': 'title', 'from': before['title'], 'to': after['title']}]

    return _plan_tag_update(options, ctx, kind='tag-rename', fields_setter=setter, changes_builder=changes,
                            warnings=['Records store tag pKeys, so no record rewrites are required; '
                                      'official URL tag= uses the title, so use the new title'])


def plan_tag_set_color(options, ctx):
    tags = ctx.get('tags', [])
    tag = resolve_tag(tags, options.tag)
    if getattr(options, 'none', False):
        target = None
    else:
        if getattr(options, 'color', None) is None:
            raise IcostError('INVALID_ARGUMENTS', 'tag set-color requires --color HEX or --none')
        target = catalog().validate_color(options.color, field='colorhex')
        if target is None:
            raise IcostError('INVALID_COLOR', '--color must be #RRGGBB or #AARRGGBB')

    def setter(current):
        if (current.get('colorhex') or None) == target:
            raise IcostError('NOTHING_TO_CHANGE', 'Tag already has that color')
        return {'colorhex': target}

    def changes(before, after):
        return [{'field': 'colorhex', 'from': before['colorhex'], 'to': after['colorhex']}]

    return _plan_tag_update(options, ctx, kind='tag-set-color', fields_setter=setter, changes_builder=changes)


def _plan_tag_archive(options, ctx, archive: bool):
    kind = 'tag-archive' if archive else 'tag-unarchive'

    def setter(current):
        if bool(current.get('archived')) == archive:
            raise IcostError('NOTHING_TO_CHANGE', 'Tag is already archived' if archive else 'Tag is already active')
        return {'isArchived': archive}

    def changes(before, after):
        return [{'field': 'archived', 'from': before['archived'], 'to': after['archived']}]

    warnings = ['Archived tags stay attached to existing records; they are hidden from the picker'] if archive else []
    return _plan_tag_update(options, ctx, kind=kind, fields_setter=setter, changes_builder=changes,
                            warnings=warnings)


def plan_tag_archive(options, ctx):
    return _plan_tag_archive(options, ctx, True)


def plan_tag_unarchive(options, ctx):
    return _plan_tag_archive(options, ctx, False)


def plan_tag_move_group(options, ctx):
    tags = ctx.get('tags', [])
    groups = ctx.get('tagGroups', [])
    tag = resolve_tag(tags, options.tag)
    target_group = None
    target_id = None
    if getattr(options, 'none', False) and getattr(options, 'group', None) is not None:
        raise IcostError('INVALID_ARGUMENTS', '--group and --none are mutually exclusive')
    if not getattr(options, 'none', False):
        if getattr(options, 'group', None) is None:
            raise IcostError('INVALID_ARGUMENTS', 'tag move-group requires --group GROUP or --none')
        target_group = resolve_group(groups, options.group)
        if target_group.get('archived'):
            raise IcostError('GROUP_ARCHIVED', f'Target tag group {target_group["title"]!r} is archived')
        target_id = target_group['id']
    if tag.get('groupId') == target_id:
        if not any(getattr(options, name, None) is not None for name in ('position', 'after', 'before')):
            raise IcostError('NOTHING_TO_CHANGE', 'Tag is already in that group')
    if tag.get('archived') and any(getattr(options, name, None) is not None for name in ('position', 'after', 'before')):
        raise IcostError('INVALID_ARGUMENTS', 'Cannot position an archived tag inside a group')
    now = now_ms()
    max_index = max([t.get('index', 0) for t in tags], default=0)
    target_members = [m for m in _group_members(tags, target_id) if m['id'] != tag['id']]
    insert_at, _ = _insert_position(ctx, target_members, options)
    final_order = []
    moved_index = tag['index']
    if insert_at is not None:
        base = max_index + 1
        final_ids = [m['id'] for m in target_members]
        final_ids.insert(insert_at, tag['id'])
        for pos, item_id in enumerate(final_ids):
            item = tag if item_id == tag['id'] else next(m for m in target_members if m['id'] == item_id)
            final_order.append({'id': item['id'], 'title': item['title'],
                                'from': item['index'], 'to': base + pos, '_tag': item})
            if item_id == tag['id']:
                moved_index = base + pos
    ops = [tx_update('ICRecordTagModel', tag['id'], tag_locks(tag),
                     {'groupId': target_id, 'index': moved_index, 'modifyTp': now, 'syncStatus': 0})]
    reindexed = []
    for item in final_order:
        if item['id'] == tag['id']:
            continue
        if item['to'] != item['from']:
            member = item['_tag']
            ops.append(tx_update('ICRecordTagModel', member['id'], tag_locks(member),
                                 {'index': item['to'], 'modifyTp': now, 'syncStatus': 0}))
            reindexed.append(item)
    after = dict(tag_row(tag))
    after['groupId'] = target_id
    after['index'] = moved_index
    after['modifyTp'] = now
    after['syncStatus'] = 0
    payload = {'kind': 'tag-move-group', 'targetId': tag['id'], 'before': _tag_core(tag),
               'after': _tag_core({**after, 'modifyTp': tag.get('modifyTp')}),
               'reindexed': [{'id': r['id'], 'from': r['from'], 'to': r['to']} for r in reindexed]}
    changes = [{'field': 'groupId', 'from': tag.get('groupId'), 'to': target_id}]
    if moved_index != tag.get('index'):
        changes.append({'field': 'index', 'from': tag.get('index'), 'to': moved_index})
    for item in reindexed:
        changes.append({'field': 'index', 'tagId': item['id'], 'title': item['title'],
                        'from': item['from'], 'to': item['to']})
    return {
        'kind': 'tag-move-group', 'targetId': tag['id'], 'target': {'type': 'tag', 'id': tag['id']},
        'planHash': _plan_hash(payload), 'before': tag_row(tag), 'after': after,
        'changes': changes,
        'warnings': ['Moved tags keep their index unless --position/--after/--before is given; '
                     'the target group is renumbered to global high indexes when positioning'],
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'tagId': tag['id']},
        'check': {'action': 'update', 'tag': after,
                  'reindexed': [{'id': r['id'], 'to': r['to'], 'modifyTp': now} for r in reindexed]},
    }


def plan_tag_reorder(options, ctx):
    tags = ctx.get('tags', [])
    groups = ctx.get('tagGroups', [])
    if getattr(options, 'ungrouped', False):
        if getattr(options, 'group', None) is not None:
            raise IcostError('INVALID_ARGUMENTS', '--group and --ungrouped are mutually exclusive')
        group_id, group = None, None
    else:
        if getattr(options, 'group', None) is None:
            raise IcostError('INVALID_ARGUMENTS', 'tag reorder requires --group GROUP or --ungrouped')
        group = resolve_group(groups, options.group)
        if group.get('archived'):
            raise IcostError('GROUP_ARCHIVED', f'Tag group {group["title"]!r} is archived')
        group_id = group['id']
    members = _group_members(tags, group_id)
    if not members:
        raise IcostError('INVALID_ORDER', 'The selected group has no active tags to reorder')
    ordered = _parse_order(options.order, members, 'tag')
    if [m['id'] for m in ordered] == [m['id'] for m in members]:
        raise IcostError('NOTHING_TO_CHANGE', 'Tags are already in that order')
    now = now_ms()
    base = max([t.get('index', 0) for t in tags], default=0) + 1
    ops = []
    changes = []
    expected = []
    for pos, member in enumerate(ordered):
        new_index = base + pos
        ops.append(tx_update('ICRecordTagModel', member['id'], tag_locks(member),
                             {'index': new_index, 'modifyTp': now, 'syncStatus': 0}))
        changes.append({'field': 'index', 'tagId': member['id'], 'title': member['title'],
                        'from': member['index'], 'to': new_index})
        expected.append({'id': member['id'], 'title': member['title'], 'index': new_index,
                         'oldIndex': member['index']})
    payload = {'kind': 'tag-reorder', 'groupId': group_id,
               'before': [{'id': m['id'], 'index': m['index']} for m in members],
               'after': [{'id': e['id'], 'index': e['index']} for e in expected]}
    return {
        'kind': 'tag-reorder', 'targetId': group_id or 'ungrouped',
        'target': {'type': 'tag-group' if group_id else 'tag-ungrouped', 'id': group_id},
        'planHash': _plan_hash(payload),
        'before': {'groupId': group_id, 'group': group['title'] if group else None,
                   'order': [{'id': m['id'], 'title': m['title'], 'index': m['index']} for m in members]},
        'after': {'groupId': group_id, 'group': group['title'] if group else None,
                  'order': [{'id': e['id'], 'title': e['title'], 'index': e['index']} for e in expected]},
        'changes': changes,
        'warnings': ['Reordered tags receive new global high indexes (global max + 1 ...) to keep ICRecordTagModel.index '
                     'unique and increasing; archived tags keep their indexes. Restart iCost and confirm the order holds.'],
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'tagGroupId': group_id} if group_id else {},
        'check': {'action': 'reorder', 'groupId': group_id, 'groupIdIsNull': group_id is None,
                  'tags': expected, 'modifyTp': now},
    }


# --------------------------------------------------------------------- deletes

def plan_tag_delete(options, ctx):
    tags = ctx.get('tags', [])
    tag = resolve_tag(tags, options.tag)
    strip = bool(getattr(options, 'strip_records', False))
    leave = bool(getattr(options, 'leave_dangling', False))
    if strip and leave:
        raise IcostError('INVALID_ARGUMENTS', '--strip-records and --leave-dangling are mutually exclusive')
    if not strip and not leave:
        raise IcostError('DANGLING_POLICY_REQUIRED',
                         'tag delete requires an explicit dangling policy: --strip-records (clean records) '
                         'or --leave-dangling (keep historical raw tokens)')
    if not getattr(options, 'force', False):
        raise IcostError('FORCE_REQUIRED', 'tag delete is irreversible; pass --force together with the chosen policy')
    refs = ctx.get('tagRefs')
    if refs is None:
        raise IcostError('INTERNAL_ERROR', 'tag delete preflight context lacks tagRefs')
    if len(refs) > 5000:
        raise IcostError('TAG_TOO_MANY_RECORDS',
                         f'Tag is referenced by {len(refs)} active records; readback verification is capped at 5000, handle this tag in iCost')
    now = now_ms()
    ops = []
    record_updates = []
    if strip:
        for rec in refs:
            raw = rec.get('tagKeys')
            tokens = [token for token in (raw or '').split('#') if token]
            remaining = [token for token in tokens if token != tag['id']]
            new_raw = '' if not remaining else '#'.join(remaining)
            if raw is None:
                new_raw = None
            locks = _record_lock_fields(rec)
            locks['tagKeys'] = raw
            ops.append(tx_update('ICRecordModel', rec['id'], locks,
                                 {'tagKeys': new_raw, 'modifyTp': now, 'syncStatus': 0}))
            record_updates.append({'id': rec['id'], 'beforeTagKeys': raw, 'afterTagKeys': new_raw,
                                   'title': rec.get('remark'), 'bookId': rec.get('bookId'),
                                   'amount': rec.get('amount'), 'timestamp': rec.get('timestamp')})
    tag_lock = tag_locks(tag)
    ops.append(tx_delete('ICRecordTagModel', tag['id'], tag_lock))
    payload = {'kind': 'tag-delete', 'targetId': tag['id'],
               'before': {'tag': _tag_core(tag),
                          'records': [{'id': r['id'], 'tagKeys': r.get('tagKeys'), 'oldModifyTp': r.get('modifyTp')}
                                      for r in refs]},
               'after': {'deleted': tag['id'], 'policy': 'strip' if strip else 'leave',
                         'records': [{'id': u['id'], 'tagKeys': u['afterTagKeys']} for u in record_updates]}}
    warnings = ['Hard delete is irreversible except by restoring the full backup; verify in iCost after restart/sync '
                'that the tag does not reappear']
    if leave and refs:
        warnings.append(f'--leave-dangling keeps raw tagKeys on {len(refs)} active record(s); iCost hides unknown tag '
                        'pKeys but the stored strings keep this dangling reference')
    if strip and refs:
        warnings.append(f'{len(refs)} active record(s) will have this tag removed from tagKeys (unknown dangling tokens '
                        'on those records are preserved)')
    changes = [{'field': 'deleted', 'from': tag_row(tag), 'to': None}]
    for update in record_updates:
        changes.append({'field': 'tagKeys', 'recordId': update['id'],
                        'from': update['beforeTagKeys'], 'to': update['afterTagKeys']})
    return {
        'kind': 'tag-delete', 'targetId': tag['id'], 'target': {'type': 'tag', 'id': tag['id']},
        'planHash': _plan_hash(payload), 'before': tag_row(tag),
        'after': {'deleted': tag['id'], 'policy': 'strip-records' if strip else 'leave-dangling',
                  'affectedRecordCount': len(refs) if strip else 0,
                  'danglingRecordCount': len(refs) if leave else 0,
                  'affectedRecords': record_updates},
        'changes': changes, 'warnings': warnings,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'tagId': tag['id'], 'recordIds': [r['id'] for r in refs][:5000]},
        'check': {'action': 'delete', 'tagId': tag['id'], 'strip': strip, 'refs': len(refs),
                  'records': ([{'id': u['id'], 'tagKeys': u['afterTagKeys'],
                                'old': next(r for r in refs if r['id'] == u['id'])} for u in record_updates]
                              if strip else [{'id': r['id'], 'old': r} for r in refs]),
                  'modifyTp': now},
    }


def _plan_group_update(options, ctx, *, kind, setter, changes_builder, warnings=None):
    groups = ctx.get('tagGroups', [])
    group = resolve_group(groups, options.group)
    now = now_ms()
    set_fields = setter(group)
    if not set_fields:
        raise IcostError('NOTHING_TO_CHANGE', 'The tag group already matches the requested values')
    set_fields = dict(set_fields)
    set_fields['modifyTp'] = now
    set_fields['syncStatus'] = 0
    after = dict(group_row(group))
    for key, value in set_fields.items():
        if key in ('modifyTp', 'syncStatus'):
            continue
        after[{'isArchived': 'archived'}.get(key, key)] = value
    after['modifyTp'] = now
    after['syncStatus'] = 0
    payload = {'kind': kind, 'targetId': group['id'], 'before': _group_core(group),
               'after': _group_core({**after, 'modifyTp': group.get('modifyTp')})}
    return {
        'kind': kind, 'targetId': group['id'], 'target': {'type': 'tag-group', 'id': group['id']},
        'planHash': _plan_hash(payload), 'before': group_row(group), 'after': after,
        'changes': changes_builder(group_row(group), after), 'warnings': list(warnings or []),
        'writer': {'op': 'tx', 'ops': [tx_update('ICRecordTagGroupModel', group['id'], group_locks(group), set_fields)]},
        'readbackRequest': {'tagGroupId': group['id']},
        'check': {'action': 'update-group', 'group': after},
    }


def plan_group_rename(options, ctx):
    groups = ctx.get('tagGroups', [])
    group = resolve_group(groups, options.group)
    title = validate_group_title(options.title)
    if any(g['id'] != group['id'] and _title_key(g.get('title')) == _title_key(title) for g in groups):
        raise IcostError('GROUP_TITLE_CONFLICT', f'Another tag group is already named {title!r} (case-insensitive)')

    def setter(current):
        if title == current.get('title'):
            raise IcostError('NOTHING_TO_CHANGE', 'New group title is identical to the current title')
        return {'title': title}

    def changes(before, after):
        return [{'field': 'title', 'from': before['title'], 'to': after['title']}]

    return _plan_group_update(options, ctx, kind='tag-group-rename', setter=setter, changes_builder=changes)


def _plan_group_archive(options, ctx, archive: bool):
    def setter(current):
        if bool(current.get('archived')) == archive:
            raise IcostError('NOTHING_TO_CHANGE', 'Group is already archived' if archive else 'Group is already active')
        return {'isArchived': archive}

    def changes(before, after):
        return [{'field': 'archived', 'from': before['archived'], 'to': after['archived']}]

    warnings = ['Archived groups keep their member tags; verify picker visibility in iCost'] if archive else []
    return _plan_group_update(options, ctx, kind='tag-group-archive' if archive else 'tag-group-unarchive',
                              setter=setter, changes_builder=changes, warnings=warnings)


def plan_group_archive(options, ctx):
    return _plan_group_archive(options, ctx, True)


def plan_group_unarchive(options, ctx):
    return _plan_group_archive(options, ctx, False)


def plan_group_reorder(options, ctx):
    groups = ctx.get('tagGroups', [])
    _all, active, _natural = _group_order_maps(ctx)
    if not active:
        raise IcostError('INVALID_ORDER', 'No active tag groups to reorder')
    ordered = _parse_order(options.order, active, 'tag group')
    now = now_ms()
    ops = []
    changes = []
    expected = []
    new_index = {g['id']: pos for pos, g in enumerate(ordered)}
    for pos, group in enumerate(ordered):
        target = new_index[group['id']]
        if group['index'] == target:
            expected.append({'id': group['id'], 'title': group['title'], 'index': target,
                             'oldIndex': group['index'], 'changed': False})
            continue
        ops.append(tx_update('ICRecordTagGroupModel', group['id'], group_locks(group),
                             {'index': target, 'modifyTp': now, 'syncStatus': 0}))
        changes.append({'field': 'index', 'groupId': group['id'], 'title': group['title'],
                        'from': group['index'], 'to': target})
        expected.append({'id': group['id'], 'title': group['title'], 'index': target,
                         'oldIndex': group['index'], 'changed': True})
    if not ops:
        raise IcostError('NOTHING_TO_CHANGE', 'Tag groups already have that order and contiguous indexes')
    payload = {'kind': 'tag-group-reorder',
               'before': [{'id': g['id'], 'index': g['index']} for g in active],
               'after': [{'id': g['id'], 'index': new_index[g['id']]} for g in active]}
    warnings = ['Group indexes are rewritten as contiguous 0..n-1 over active groups; archived groups keep their indexes. '
                'Existing duplicate index 0 groups are normalised on first reorder.']
    return {
        'kind': 'tag-group-reorder', 'targetId': 'tag-groups', 'target': {'type': 'tag-groups', 'id': None},
        'planHash': _plan_hash(payload),
        'before': {'order': [{'id': g['id'], 'title': g['title'], 'index': g['index']} for g in active]},
        'after': {'order': [{'id': g['id'], 'title': g['title'], 'index': new_index[g['id']]} for g in active]},
        'changes': changes, 'warnings': warnings,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {},
        'check': {'action': 'group-reorder', 'groups': expected, 'modifyTp': now},
    }


def plan_group_delete(options, ctx):
    groups = ctx.get('tagGroups', [])
    tags = ctx.get('tags', [])
    group = resolve_group(groups, options.group)
    if not getattr(options, 'force', False):
        raise IcostError('FORCE_REQUIRED', 'tag-group delete is irreversible; pass --force (member tags are moved, never orphaned)')
    target_id = None
    target = None
    if getattr(options, 'move_tags_to', None) is not None:
        target = resolve_group(groups, options.move_tags_to)
        if target['id'] == group['id']:
            raise IcostError('INVALID_ARGUMENTS', '--move-tags-to cannot be the group being deleted')
        if target.get('archived'):
            raise IcostError('GROUP_ARCHIVED', f'Target tag group {target["title"]!r} is archived')
        target_id = target['id']
    members = [t for t in tags if t.get('groupId') == group['id']]
    now = now_ms()
    ops = []
    changes = [{'field': 'deleted', 'from': group_row(group), 'to': None}]
    for tag in members:
        ops.append(tx_update('ICRecordTagModel', tag['id'], tag_locks(tag),
                             {'groupId': target_id, 'modifyTp': now, 'syncStatus': 0}))
        changes.append({'field': 'groupId', 'tagId': tag['id'], 'title': tag['title'],
                        'from': group['id'], 'to': target_id})
    ops.append(tx_delete('ICRecordTagGroupModel', group['id'], group_locks(group)))
    payload = {'kind': 'tag-group-delete', 'targetId': group['id'], 'before': _group_core(group),
               'after': {'deleted': group['id'], 'targetGroupId': target_id,
                         'tags': [{'id': t['id'], 'from': group['id'], 'to': target_id} for t in members]}}
    warnings = ['The group row is physically deleted; its member tags are moved in the same transaction '
                + (f'to {target["title"]!r}' if target else 'back to the default group (groupId=null)')]
    if not members:
        warnings.append('The group has no member tags')
    return {
        'kind': 'tag-group-delete', 'targetId': group['id'], 'target': {'type': 'tag-group', 'id': group['id']},
        'planHash': _plan_hash(payload), 'before': group_row(group),
        'after': {'deleted': group['id'], 'moveTagsTo': target_id,
                  'movedTags': [{'id': t['id'], 'title': t['title'], 'fromGroupId': group['id'], 'toGroupId': target_id}
                                for t in members]},
        'changes': changes, 'warnings': warnings,
        'writer': {'op': 'tx', 'ops': ops},
        'readbackRequest': {'tagGroupId': group['id']},
        'check': {'action': 'group-delete', 'groupId': group['id'], 'targetGroupId': target_id,
                  'tags': [{'id': t['id'], 'old': t} for t in members], 'modifyTp': now},
    }


# --------------------------------------------------------------------- verifiers
# Every verifier receives the plan and the fresh writeContext snapshot data and
# returns (ok, readback_state, diffs).

def _cmp(expected, actual, fields, prefix=''):
    diffs = []
    for field in fields:
        exp = expected.get(field)
        got = actual.get(field) if actual is not None else None
        if exp != got:
            diffs.append({'field': prefix + field, 'expected': exp, 'actual': got})
    return diffs


def verify(plan, data):
    check = plan['check']
    action = check['action']
    kind = plan['kind']
    if action == 'create':
        tag_expected = check.get('tag')
        if tag_expected is not None:
            tags = data.get('tags', [])
            actual = next((t for t in tags if t['id'] == tag_expected['id']), None)
            diffs = []
            if actual is None:
                diffs.append({'field': 'tag', 'expected': tag_expected['id'], 'actual': None})
            else:
                diffs += _cmp(tag_expected, actual,
                              ('title', 'groupId', 'index', 'colorhex', 'archived', 'status', 'syncStatus',
                               'modifyTp', 'timestamp'))
            by_id = {t['id']: t for t in tags}
            for item in check.get('reordered', []):
                got = by_id.get(item['id'])
                if got is None or got.get('index') != item['to'] or got.get('syncStatus') != 0 or \
                        float(got.get('modifyTp') or 0) != float(tag_expected['modifyTp']):
                    diffs.append({'field': f'reordered.{item["id"]}.index', 'expected': item['to'],
                                  'actual': None if got is None else {'index': got.get('index'), 'syncStatus': got.get('syncStatus'), 'modifyTp': got.get('modifyTp')}})
            if not diffs:
                indexes = [t['index'] for t in tags]
                if len(indexes) != len(set(indexes)):
                    diffs.append({'field': 'indexUniqueness', 'expected': 'unique', 'actual': 'duplicate'})
            return not diffs, {'tag': actual, 'totalTags': len(tags)}, diffs
        group_expected = check.get('group')
        groups = data.get('tagGroups', [])
        actual = next((g for g in groups if g['id'] == group_expected['id']), None)
        diffs = []
        if actual is None:
            diffs.append({'field': 'tagGroup', 'expected': group_expected['id'], 'actual': None})
        else:
            diffs += _cmp(group_expected, actual,
                          ('title', 'index', 'archived', 'status', 'syncStatus', 'modifyTp', 'timestamp'))
        by_id = {g['id']: g for g in groups}
        for item in check.get('reordered', []):
            got = by_id.get(item['id'])
            if got is None or got.get('index') != item['to'] or got.get('syncStatus') != 0 or \
                    float(got.get('modifyTp') or 0) != float(group_expected['modifyTp']):
                diffs.append({'field': f'reordered.{item["id"]}.index', 'expected': item['to'],
                              'actual': None if got is None else {'index': got.get('index'), 'syncStatus': got.get('syncStatus')}})
        return not diffs, {'tagGroup': actual, 'totalGroups': len(groups)}, diffs
    if action == 'update':
        expected = check['tag']
        actual = next((t for t in data.get('tags', []) if t['id'] == expected['id']), None)
        diffs = []
        if actual is None:
            diffs.append({'field': 'tag', 'expected': expected['id'], 'actual': None})
        else:
            diffs += _cmp(expected, actual,
                          ('title', 'groupId', 'index', 'colorhex', 'archived', 'status', 'syncStatus',
                           'modifyTp', 'timestamp'))
        for item in check.get('reindexed', []):
            got = next((t for t in data.get('tags', []) if t['id'] == item['id']), None)
            if got is None or got.get('index') != item['to'] or got.get('syncStatus') != 0 or \
                    float(got.get('modifyTp') or 0) != float(item['modifyTp']):
                diffs.append({'field': f'reindexed.{item["id"]}', 'expected': item,
                              'actual': None if got is None else {'index': got.get('index'),
                                                                  'syncStatus': got.get('syncStatus'),
                                                                  'modifyTp': got.get('modifyTp')}})
        return not diffs, {'tag': actual}, diffs
    if action == 'update-group':
        expected = check['group']
        actual = next((g for g in data.get('tagGroups', []) if g['id'] == expected['id']), None)
        diffs = []
        if actual is None:
            diffs.append({'field': 'tagGroup', 'expected': expected['id'], 'actual': None})
        else:
            diffs += _cmp(expected, actual,
                          ('title', 'index', 'archived', 'status', 'syncStatus', 'modifyTp', 'timestamp'))
        return not diffs, {'tagGroup': actual}, diffs
    if action == 'reorder':
        by_id = {t['id']: t for t in data.get('tags', [])}
        diffs = []
        actual_list = []
        for item in check['tags']:
            got = by_id.get(item['id'])
            actual_list.append({'id': item['id'], 'index': got.get('index') if got else None})
            if got is None:
                diffs.append({'field': f'tag.{item["id"]}', 'expected': 'present', 'actual': None})
                continue
            expected_group = None if check.get('groupIdIsNull') else check.get('groupId')
            checks = {'index': item['index'], 'groupId': expected_group, 'syncStatus': 0}
            for field, value in checks.items():
                if got.get(field) != value:
                    diffs.append({'field': f'tag.{item["id"]}.{field}', 'expected': value, 'actual': got.get(field)})
            if float(got.get('modifyTp') or 0) != float(check['modifyTp']):
                diffs.append({'field': f'tag.{item["id"]}.modifyTp', 'expected': check['modifyTp'], 'actual': got.get('modifyTp')})
            if got.get('title') != item['title']:
                diffs.append({'field': f'tag.{item["id"]}.title', 'expected': item['title'], 'actual': got.get('title')})
        indexes = [t['index'] for t in data.get('tags', [])]
        if len(indexes) != len(set(indexes)):
            diffs.append({'field': 'indexUniqueness', 'expected': 'unique', 'actual': 'duplicate'})
        return not diffs, {'order': actual_list, 'totalTags': len(by_id)}, diffs
    if action == 'delete':
        diffs = []
        actual_tag = data.get('tag')
        if actual_tag is not None:
            diffs.append({'field': 'tag', 'expected': None, 'actual': actual_tag})
        by_ref = {r['id']: r for r in data.get('tagRefs', [])}
        record_map = data.get('recordMap') or {}
        records_state = []
        for item in check.get('records', []):
            old = item['old']
            got = record_map.get(item['id'])
            records_state.append({'id': item['id'],
                                  'tagKeys': None if got is None else got.get('tagKeys')})
            if got is None:
                diffs.append({'field': f'record.{item["id"]}', 'expected': 'present', 'actual': None})
                continue
            if check.get('strip'):
                expected_tag_keys = item['tagKeys']
                checks = {
                    'tagKeys': expected_tag_keys,
                    'modifyTp': check['modifyTp'],
                    'syncStatus': 0,
                    'amount': old.get('amount'), 'remark': old.get('remark'),
                    'timestamp': old.get('timestamp'), 'bookId': old.get('bookId'),
                    'categoryId': old.get('categoryId'), 'accountId': old.get('accountId'),
                    'currency': old.get('currency'), 'rates': old.get('rates'),
                    'status': old.get('status'), 'type': old.get('type'),
                    'noCount': old.get('noCount'), 'noBudget': old.get('noBudget'),
                    'locationName': old.get('locationName'), 'locationShortName': old.get('locationShortName'),
                    'locationInfo': old.get('locationInfo'),
                }
                for field, value in checks.items():
                    got_value = got.get(field)
                    if field in ('modifyTp', 'timestamp') and value is not None and got_value is not None:
                        equal = float(value) == float(got_value)
                    else:
                        equal = value == got_value
                    if not equal:
                        diffs.append({'field': f'record.{item["id"]}.{field}', 'expected': value, 'actual': got_value})
            else:
                # --leave-dangling must not modify the referencing records at all.
                for field in ('tagKeys', 'modifyTp', 'syncStatus', 'amount', 'remark', 'timestamp', 'status'):
                    value = old.get(field)
                    got_value = got.get(field)
                    equal = (float(value) == float(got_value)) if field in ('modifyTp', 'timestamp') and value is not None and got_value is not None else value == got_value
                    if not equal:
                        diffs.append({'field': f'record.{item["id"]}.{field}', 'expected': value, 'actual': got_value})
        if check.get('strip'):
            if by_ref:
                diffs.append({'field': 'tagRefs', 'expected': 0, 'actual': len(by_ref)})
            return not diffs, {'tag': None, 'referencingRecords': 0, 'recordsUpdated': records_state}, diffs
        if check.get('refs', 0) and len(by_ref) != check['refs']:
            diffs.append({'field': 'tagRefs', 'expected': check['refs'], 'actual': len(by_ref)})
        return not diffs, {'tag': None, 'referencingRecords': len(by_ref), 'danglingRecords': records_state}, diffs
    if action == 'group-reorder':
        by_id = {g['id']: g for g in data.get('tagGroups', [])}
        diffs = []
        state = []
        for item in check['groups']:
            got = by_id.get(item['id'])
            state.append({'id': item['id'], 'index': got.get('index') if got else None})
            if got is None or got.get('index') != item['index']:
                diffs.append({'field': f'group.{item["id"]}.index', 'expected': item['index'],
                              'actual': None if got is None else got.get('index')})
            if item.get('changed'):
                if got is None or got.get('syncStatus') != 0 or float(got.get('modifyTp') or 0) != float(check['modifyTp']):
                    diffs.append({'field': f'group.{item["id"]}.touch', 'expected': {'syncStatus': 0, 'modifyTp': check['modifyTp']},
                                  'actual': None if got is None else {'syncStatus': got.get('syncStatus'), 'modifyTp': got.get('modifyTp')}})
        return not diffs, {'groups': state}, diffs
    if action == 'group-delete':
        diffs = []
        actual_group = data.get('tagGroup')
        if actual_group is not None:
            diffs.append({'field': 'tagGroup', 'expected': None, 'actual': actual_group})
        by_id = {t['id']: t for t in data.get('tags', [])}
        moved = []
        for item in check.get('tags', []):
            got = by_id.get(item['id'])
            expected_group = check.get('targetGroupId')
            if got is None:
                diffs.append({'field': f'tag.{item["id"]}', 'expected': 'present', 'actual': None})
                continue
            moved.append({'id': item['id'], 'groupId': got.get('groupId')})
            if got.get('groupId') != expected_group:
                diffs.append({'field': f'tag.{item["id"]}.groupId', 'expected': expected_group, 'actual': got.get('groupId')})
            if got.get('syncStatus') != 0 or float(got.get('modifyTp') or 0) != float(check['modifyTp']):
                diffs.append({'field': f'tag.{item["id"]}.touch', 'expected': {'syncStatus': 0, 'modifyTp': check['modifyTp']},
                              'actual': {'syncStatus': got.get('syncStatus'), 'modifyTp': got.get('modifyTp')}})
        return not diffs, {'tagGroup': None, 'movedTags': moved}, diffs
    raise IcostError('INTERNAL_ERROR', f'Unknown tag verification action: {action}')


# --------------------------------------------------------------------- read helpers

def format_tags_list(data, *, include_archived=False, group_filter=None):
    tags = data.get('tags', [])
    groups = data.get('groups', [])
    summary = data.get('summary', {})
    dangling = data.get('dangling', {})
    if not include_archived:
        tags = [t for t in tags if not t.get('archived')]
        groups = [g for g in groups if not g.get('archived')]
    group_sel = None
    ungrouped_only = False
    if group_filter is not None:
        if group_filter in ('ungrouped', 'none', 'default'):
            ungrouped_only = True
        else:
            all_groups = data.get('groups', [])
            group_sel = resolve_group(all_groups, group_filter)
    grouped = []
    used = set()
    for group in groups:
        if group_sel is not None and group['id'] != group_sel['id']:
            continue
        members = [t for t in tags if t.get('groupId') == group['id']]
        used.update(t['id'] for t in members)
        grouped.append({**group, 'tags': members})
    if group_sel is None or ungrouped_only:
        members = [t for t in tags if not t.get('groupId')]
        used.update(t['id'] for t in members)
        if group_sel is None:
            grouped.append({'id': None, 'title': '默认分组 (ungrouped)', 'index': None, 'archived': False,
                            'tags': members, 'tagCount': len(members),
                            'activeTagCount': len([t for t in members if not t.get('archived')])})
        elif ungrouped_only:
            grouped = [{'id': None, 'title': '默认分组 (ungrouped)', 'index': None, 'archived': False,
                        'tags': members, 'tagCount': len(members),
                        'activeTagCount': len([t for t in members if not t.get('archived')])}]
    if group_sel is not None or ungrouped_only:
        tags = [t for t in tags if t['id'] in used]
    result = {
        'groups': grouped,
        'tags': tags,
        'dangling': dangling,
        'summary': summary,
        'filters': {'includeArchived': include_archived, 'group': group_filter},
    }
    return result


# --------------------------------------------------------------------- dispatch

def load_context(kind, options, reader, realm_path):
    from icost_realm import capture, _raw_capture
    if kind == 'tag-delete' and reader is _raw_capture and isinstance(getattr(options, 'tag', None), str) and options.tag and len(options.tag) <= 512:
        return capture({'action': 'writeContext', 'tagSelector': options.tag}, reader, realm_path)
    first = capture({'action': 'writeContext'}, reader, realm_path)
    if kind == 'tag-delete':
        tag = resolve_tag(first['data'].get('tags', []), options.tag)
        second = capture({'action': 'writeContext', 'tagId': tag['id']}, reader, realm_path)
        if second['meta']['sourceSha256AtCapture'] != first['meta']['sourceSha256AtCapture']:
            raise IcostError('SOURCE_CHANGED', 'Source changed between write-context captures; retry')
        return second
    return first


PLANNERS = {
    'tag-create': plan_tag_create,
    'tag-rename': plan_tag_rename,
    'tag-set-color': plan_tag_set_color,
    'tag-archive': plan_tag_archive,
    'tag-unarchive': plan_tag_unarchive,
    'tag-move-group': plan_tag_move_group,
    'tag-reorder': plan_tag_reorder,
    'tag-delete': plan_tag_delete,
    'tag-group-create': plan_group_create,
    'tag-group-rename': plan_group_rename,
    'tag-group-archive': plan_group_archive,
    'tag-group-unarchive': plan_group_unarchive,
    'tag-group-reorder': plan_group_reorder,
    'tag-group-delete': plan_group_delete,
}
KINDS = set(PLANNERS)


def plan(kind, options, ctx):
    fn = PLANNERS.get(kind)
    if fn is None:
        raise IcostError('INVALID_ARGUMENTS', f'Unsupported tag plan kind: {kind}')
    return fn(options, ctx)
