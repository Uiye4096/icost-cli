"""Offline iCost 4.7.0 icon / logo catalogs and strict validators.

The bundled snapshot ``assets/icost-catalog.json`` is generated from the
installed iCost.app resources by ``scripts/build_catalog.py`` (iconTypes,
colorTypes, emojiTypes, presetCategory, banks and Assets.car account_* names).
No app-bundle file is read at request time; this keeps validation deterministic
and versioned with the CLI.

Write rules (from the 2026-12-26 read-only research):
  * category iconStyle is 0 (plain icon) or 3 (color-background ``color_*`` icon);
  * iconStyle=0 names must exist in iconTypes.plist or the legacy preset-only list;
  * iconStyle=3 names must be ``color_<plain>`` present in colorTypes.plist;
  * emoji icons are listed read-only but cannot be written (style unverified);
  * iconColorHex may be null, "", #RRGGBB or #AARRGGBB;
  * account classifyName must be one of banks.plist (480), account_* assets (83,
    including the special 支付宝 asset) - never a free-form value.
"""
from __future__ import annotations

import json
from pathlib import Path
import re

from icost_reader import IcostError

ROOT = Path(__file__).resolve().parent.parent
CATALOG_PATH = ROOT / 'assets' / 'icost-catalog.json'
HEX_COLOR_RE = re.compile(r'^#[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?$')


class Catalog:
    def __init__(self, payload: dict):
        self.payload = payload
        self.meta = payload.get('meta', {})
        icons = payload.get('icons', {})
        self.plain_groups = list(icons.get('plainGroups', []))
        self.color_groups = list(icons.get('colorGroups', []))
        self.emoji_groups = list(icons.get('emojiGroups', []))
        self.plain_entries = list(icons.get('plain', []))
        self.color_entries = list(icons.get('color', []))
        self.emoji_entries = list(icons.get('emoji', []))
        self.preset_only = list(icons.get('presetOnly', []))
        self.plain = {}
        for item in self.plain_entries:
            self.plain.setdefault(item['name'], item)
        self.color = {}
        for item in self.color_entries:
            self.color.setdefault(item['name'], item)
        self.emoji = {}
        for item in self.emoji_entries:
            self.emoji.setdefault(item['name'], item)
        self.preset_only_names = {item['name'] for item in self.preset_only}
        self.plain_writable = set(self.plain) | self.preset_only_names
        self.color_writable = set(self.color)
        self.banks = list(payload.get('banks', []))
        self.bank_by_name = {item['name']: item for item in self.banks}
        self.account_logos = list(payload.get('accountLogos', []))
        self.account_logo_by_name = {item['name']: item for item in self.account_logos}
        self.legal_classify = set(self.bank_by_name) | set(self.account_logo_by_name)

    # ------------------------------------------------------------- categories
    def icon_entries(self, style='all'):
        if style == 'plain':
            return [dict(item, style=0, writable=True) for item in self.plain_entries] + [
                {'name': item['name'], 'title': item.get('title'), 'group': 'preset-only',
                 'style': 0, 'writable': True, 'presetOnly': True} for item in self.preset_only]
        if style == 'color':
            return [dict(item, style=3, writable=True) for item in self.color_entries]
        if style == 'emoji':
            return [dict(item, style=None, writable=False, emoji=True) for item in self.emoji_entries]
        if style == 'preset':
            return [dict(item, style=0, writable=True, presetOnly=True) for item in self.preset_only]
        if style == 'all':
            return (self.icon_entries('plain') + self.icon_entries('color') + self.icon_entries('emoji'))
        raise IcostError('INVALID_ARGUMENTS', 'Icon style must be plain, color, emoji, preset or all')

    def icon_counts(self):
        return {
            'plain': len(self.plain), 'color': len(self.color), 'emoji': len(self.emoji),
            'presetOnly': len(self.preset_only), 'plainWritable': len(self.plain_writable),
            'colorWritable': len(self.color_writable),
            'banks': len(self.bank_by_name), 'accountLogos': len(self.account_logo_by_name),
        }

    def validate_color(self, value, *, field='iconColorHex', allow_empty=True):
        if value is None:
            return None
        if not isinstance(value, str):
            raise IcostError('INVALID_COLOR', f'{field} must be text')
        if value == '':
            if allow_empty:
                return None
            raise IcostError('INVALID_COLOR', f'{field} must be #RRGGBB or #AARRGGBB')
        if not HEX_COLOR_RE.fullmatch(value):
            raise IcostError('INVALID_COLOR', f'{field} must be #RRGGBB or #AARRGGBB; got {value!r}')
        return value.upper()

    def resolve_icon(self, name, style=None, *, allow_preset_only=True):
        """Return (imageName, iconStyle) or raise INVALID_ICON / ICON_STYLE_UNVERIFIED."""
        if not isinstance(name, str) or not name or len(name) > 100 or name != name.strip():
            raise IcostError('INVALID_ICON', 'Icon name must be a non-empty exact catalog name')
        if name in self.emoji or name.startswith('emoji_'):
            raise IcostError('ICON_STYLE_UNVERIFIED',
                             'Emoji icons are listed read-only: their iconStyle value is unverified and cannot be written')
        if style is not None:
            if isinstance(style, bool) or not isinstance(style, int) or style not in (0, 3):
                raise IcostError('ICON_STYLE_UNVERIFIED', 'iconStyle must be 0 (plain) or 3 (color background)')
        plain_ok = name in self.plain_writable and (allow_preset_only or name in self.plain)
        color_ok = name in self.color_writable
        if style is None:
            if color_ok:
                return name, 3
            if plain_ok:
                return name, 0
            raise IcostError('INVALID_ICON', f'Unknown category icon: {name!r}; run `icost categories icons --search`')
        if style == 3:
            if not color_ok:
                if name in self.plain_writable:
                    raise IcostError('INVALID_ICON',
                                     f'iconStyle=3 requires a color_* name; plain icon {name!r} cannot be used with style 3')
                raise IcostError('INVALID_ICON', f'Unknown color category icon: {name!r}')
            return name, 3
        if not plain_ok:
            if color_ok:
                raise IcostError('INVALID_ICON',
                                 f'iconStyle=0 requires a plain icon name; color icon {name!r} requires style 3')
            raise IcostError('INVALID_ICON', f'Unknown plain category icon: {name!r}')
        return name, 0

    # --------------------------------------------------------------- accounts
    def validate_logo(self, classify):
        if not isinstance(classify, str) or not classify or len(classify) > 100 or classify != classify.strip():
            raise IcostError('INVALID_LOGO', 'Account logo (classifyName) must be a non-empty catalog name')
        if classify not in self.legal_classify:
            raise IcostError('INVALID_LOGO',
                             f'Unknown account logo: {classify!r}; run `icost accounts logos --search` for the 480 banks and 83 account icons')
        return classify

    def logo_entries(self, kind='all'):
        if kind == 'bank':
            return [{'name': item['name'], 'kind': 'bank', 'group': item['group']} for item in self.banks]
        if kind == 'account':
            return [{'name': item['name'], 'kind': 'account', 'group': None,
                     'asset': item.get('asset'), 'base64Alias': item.get('base64Alias')}
                    for item in self.account_logos]
        if kind == 'all':
            return self.logo_entries('bank') + self.logo_entries('account')
        raise IcostError('INVALID_ARGUMENTS', 'Logo kind must be bank, account or all')


_CATALOG = None


def catalog() -> Catalog:
    global _CATALOG
    if _CATALOG is None:
        try:
            payload = json.loads(CATALOG_PATH.read_text(encoding='utf-8'))
        except (OSError, ValueError) as error:
            raise IcostError('CATALOG_UNAVAILABLE',
                             f'Bundled iCost catalog is missing or invalid: {CATALOG_PATH} ({error})') from error
        _CATALOG = Catalog(payload)
    return _CATALOG


def catalog_meta():
    item = catalog()
    return {
        'source': 'bundled snapshot generated from /Applications/iCost.app resources',
        'appVersion': item.meta.get('appVersion'),
        'bundleVersion': item.meta.get('bundleVersion'),
        'generatedAt': item.meta.get('generatedAt'),
        'sources': item.meta.get('sources', {}),
        'notes': item.meta.get('notes'),
    }


def search_icons(style='all', group=None, search=None, limit=None, offset=0):
    item = catalog()
    entries = item.icon_entries(style)
    if group:
        entries = [row for row in entries if row.get('group') == group]
    if search:
        needle = search.casefold()
        entries = [row for row in entries
                   if needle in (row.get('name') or '').casefold()
                   or needle in (row.get('title') or '').casefold()
                   or needle in (row.get('group') or '').casefold()]
    total = len(entries)
    if offset:
        entries = entries[offset:]
    if limit is not None:
        entries = entries[:limit]
    return {'style': style, 'group': group, 'search': search, 'total': total,
            'count': len(entries), 'offset': offset, 'limit': limit, 'items': entries,
            'counts': item.icon_counts(), 'catalog': catalog_meta(),
            'groups': {'plain': item.plain_groups, 'color': item.color_groups, 'emoji': item.emoji_groups}}


def search_logos(kind='all', search=None, limit=None, offset=0):
    item = catalog()
    entries = item.logo_entries(kind)
    if search:
        needle = search.casefold()
        entries = [row for row in entries
                   if needle in (row.get('name') or '').casefold()
                   or needle in (row.get('group') or '').casefold()]
    total = len(entries)
    if offset:
        entries = entries[offset:]
    if limit is not None:
        entries = entries[:limit]
    return {'kind': kind, 'search': search, 'total': total, 'count': len(entries),
            'offset': offset, 'limit': limit, 'items': entries,
            'counts': item.icon_counts(), 'catalog': catalog_meta(),
            'colorFormats': item.payload.get('colorFormats')}
