#!/usr/bin/env python3
"""Generate assets/icost-catalog.json from the installed iCost.app resources.

Sources (all read-only, offline):
  en.lproj/iconTypes.plist   plain category icons (722 unique names)
  en.lproj/colorTypes.plist  color-background category icons (722)
  en.lproj/emojiTypes.plist  emoji category icons (1,336; read-only, style unverified)
  presetCategory.plist       legacy preset category icon names (109; 27 not in iconTypes)
  banks.plist                bank/institution logos for account classifyName (480 unique)
  Assets.car                 account_* asset names (83) and resource existence checks

The CLI ships the generated snapshot; it never reads the app bundle at runtime.
Re-run this script after an iCost upgrade and re-run the test suite.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
from pathlib import Path
import plistlib
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
APP = Path('/Applications/iCost.app/Contents/Resources')
OUT = ROOT / 'assets' / 'icost-catalog.json'
INFO = Path('/Applications/iCost.app/Contents/Info.plist')
ACCOUNT_SPECIAL = {'5pSv5LuY5a6d': '支付宝'}  # base64("支付宝"); observed classifyName is 支付宝


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_plist(name: str):
    return plistlib.loads((APP / name).read_bytes())


def grouped_entries(name: str):
    entries = []
    groups = []
    for group_item in load_plist(name):
        for group, items in group_item.items():
            groups.append(group)
            for item in items:
                entries.append({'name': item['imageName'], 'title': item.get('title'), 'group': group})
    return entries, groups


def walk_preset(node, names: dict):
    if isinstance(node, dict):
        if 'imageName' in node:
            names.setdefault(node['imageName'], node.get('title'))
        for value in node.values():
            walk_preset(value, names)
    elif isinstance(node, list):
        for value in node:
            walk_preset(value, names)


def asset_names() -> set:
    result = subprocess.run(['assetutil', '--info', str(APP / 'Assets.car')],
                            capture_output=True, text=True, check=True)
    names = set()

    def walk(node):
        if isinstance(node, dict):
            if isinstance(node.get('Name'), str):
                names.add(node['Name'])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(json.loads(result.stdout))
    return names


def main():
    info = plistlib.loads(INFO.read_bytes())
    plain, plain_groups = grouped_entries('en.lproj/iconTypes.plist')
    color, color_groups = grouped_entries('en.lproj/colorTypes.plist')
    emoji, emoji_groups = grouped_entries('en.lproj/emojiTypes.plist')
    preset_names = {}
    walk_preset(load_plist('presetCategory.plist'), preset_names)
    plain_names = {item['name'] for item in plain}
    color_names = {item['name'] for item in color}
    preset_only = [{'name': name, 'title': preset_names[name]} for name in sorted(set(preset_names) - plain_names)]
    banks = []
    seen = set()
    for group_item in load_plist('banks.plist'):
        for group, names in group_item.items():
            for name in names:
                if name not in seen:
                    seen.add(name)
                    banks.append({'name': name, 'group': group})
    assets = asset_names()
    account_assets = sorted(name for name in assets if name.startswith('account_'))
    account_logos = []
    for asset in account_assets:
        raw = asset[len('account_'):]
        name = ACCOUNT_SPECIAL.get(raw, raw)
        account_logos.append({'name': name, 'asset': asset, 'base64Alias': raw if raw in ACCOUNT_SPECIAL else None})
    account_logos.sort(key=lambda item: item['name'])
    missing = {
        'plain': sorted(plain_names - assets),
        'color': sorted(color_names - assets),
        'emoji': sorted({item['name'] for item in emoji} - assets),
        'banks': sorted({item['name'] for item in banks} - assets),
        'preset': sorted(set(preset_names) - assets),
    }
    if any(missing.values()):
        raise SystemExit('Assets.car is missing catalog entries: ' + json.dumps({k: v[:10] for k, v in missing.items()}))
    sources = ['en.lproj/iconTypes.plist', 'en.lproj/colorTypes.plist', 'en.lproj/emojiTypes.plist',
               'presetCategory.plist', 'banks.plist', 'Assets.car']
    catalog = {
        'meta': {
            'appVersion': info.get('CFBundleShortVersionString'),
            'bundleVersion': info.get('CFBundleVersion'),
            'generatedAt': dt.date.today().isoformat(),
            'sourceDir': str(APP),
            'sources': {name: sha256(APP / name) for name in sources},
            'notes': 'Generated offline from the iCost app bundle; assets verified via assetutil --info.',
        },
        'icons': {
            'plain': plain, 'plainGroups': plain_groups,
            'color': color, 'colorGroups': color_groups,
            'emoji': emoji, 'emojiGroups': emoji_groups,
            'presetOnly': preset_only,
        },
        'banks': banks,
        'accountLogos': account_logos,
        'colorFormats': ['#RRGGBB', '#AARRGGBB', '', None],
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(catalog, ensure_ascii=False, separators=(',', ':')) + '\n', encoding='utf-8')
    summary = {
        'out': str(OUT), 'bytes': OUT.stat().st_size,
        'plainUnique': len(plain_names), 'colorUnique': len(color_names),
        'emojiUnique': len({item['name'] for item in emoji}), 'presetOnly': len(preset_only),
        'banks': len(banks), 'accountLogos': len(account_logos),
        'plainGroups': len(plain_groups), 'emojiGroups': len(emoji_groups),
    }
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == '__main__':
    sys.exit(main())
