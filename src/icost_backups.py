"""Safe, whitelist-only management of full-data write backups.

Only snapshot directories that are direct, non-symlink children of the backup
root, match ``realm-YYYYMMDD-HHMMSS-*`` and contain a parseable manifest.json
with the expected fields are ever listed or eligible for deletion.  Everything
else in the backup root (private git bundles, manual files, symlinks, broken
or foreign directories) is ignored and never touched.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil

from icost_reader import IcostError
from icost_requests import canonical

BACKUP_DIR_ENV = 'ICOST_BACKUP_DIR'
BACKUP_SUBDIR = 'backups'
SNAPSHOT_NAME_RE = re.compile(r'^realm-\d{8}-\d{6}-')
OLDER_THAN_RE = re.compile(r'^(\d+)d$')
CLEANUP_COUNT_THRESHOLD = 5
CLEANUP_BYTES_THRESHOLD = 300 * 1024 * 1024
DEFAULT_KEEP = 3
CLEANUP_HINT = (
    'Local write backups reached the cleanup threshold (count >= 5 or total >= 300 MB). '
    'After verifying your accounts are correct (icost reconcile --json), run `icost backups prune` '
    '(preview with `--dry-run`, then re-run with `--plan-hash <hash> --confirm`) to remove old snapshots.'
)
CLEANUP_COMMAND = 'icost backups prune'


def human_size(size_bytes: int) -> str:
    """Format a byte count with binary units, e.g. 1536 -> 1.5 KB."""
    value = float(max(0, int(size_bytes)))
    if value < 1024:
        return f'{int(value)} B'
    for unit in ('KB', 'MB', 'GB', 'TB'):
        value /= 1024.0
        if value < 1024.0 or unit == 'TB':
            return f'{value:.1f} {unit}'
    return f'{value:.1f} TB'


def _default_state_directory() -> Path:
    override = os.environ.get('ICOST_STATE_DIR')
    if override:
        return Path(override)
    return Path.home() / 'Library' / 'Application Support' / 'icost-cli'


def backup_root(directory: Path | str | None = None) -> Path:
    """Resolve the backup root; ICOST_BACKUP_DIR overrides the default location."""
    override = os.environ.get(BACKUP_DIR_ENV)
    if override:
        return Path(override)
    base = Path(directory) if directory is not None else _default_state_directory()
    return base / BACKUP_SUBDIR


def _parse_timestamp(value) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _manifest_value(manifest: dict, *keys: str) -> str | None:
    for key in keys:
        value = manifest.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def read_manifest(snapshot: Path) -> dict | None:
    """Return a normalized manifest for a snapshot directory, or None if invalid."""
    manifest_path = snapshot / 'manifest.json'
    try:
        if manifest_path.is_symlink() or not manifest_path.is_file():
            return None
        if manifest_path.resolve().parent != snapshot.resolve():
            return None
        with manifest_path.open('r', encoding='utf-8') as stream:
            raw = json.load(stream)
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(raw, dict):
        return None
    created_at = _parse_timestamp(raw.get('createdAt'))
    if created_at is None:
        return None
    operation = _manifest_value(raw, 'operation', 'kind')
    source_path = _manifest_value(raw, 'sourcePath', 'src')
    if operation is None or source_path is None:
        return None
    if 'entries' in raw and not isinstance(raw['entries'], list):
        return None
    return {
        'createdAt': raw['createdAt'],
        'createdAtParsed': created_at,
        'operation': operation,
        'sourcePath': source_path,
        'raw': raw,
    }


def tree_size(root: Path) -> int:
    """Total size of regular files below root, never following symlinks."""
    total = 0
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
            except OSError:
                continue
    return total


def _snapshot_entry(root: Path, root_real: Path, candidate: Path) -> dict | None:
    """Validate one direct child against the strict whitelist."""
    if not SNAPSHOT_NAME_RE.match(candidate.name):
        return None
    try:
        if candidate.is_symlink() or not candidate.is_dir():
            return None
        real = candidate.resolve(strict=True)
    except OSError:
        return None
    if real == root_real or real.parent != root_real:
        return None
    manifest = read_manifest(candidate)
    if manifest is None:
        return None
    size_bytes = tree_size(candidate)
    return {
        'id': candidate.name,
        'name': candidate.name,
        'createdAt': manifest['createdAt'],
        'operation': manifest['operation'],
        'sourcePath': manifest['sourcePath'],
        'sizeBytes': size_bytes,
        'sizeHuman': human_size(size_bytes),
        'path': str(candidate),
        '_createdAtParsed': manifest['createdAtParsed'],
        '_path': candidate,
    }


def scan_backups(directory: Path | str | None = None) -> tuple[Path, list[dict]]:
    """Return (backup_root, whitelisted snapshots sorted newest first)."""
    root = backup_root(directory)
    root_abs = root if root.is_absolute() else (Path.cwd() / root)
    try:
        if root.is_symlink() or not root.is_dir():
            return root_abs, []
        root_real = root.resolve(strict=True)
        children = list(os.scandir(root))
    except OSError:
        return root_abs, []
    snapshots = []
    for entry in children:
        candidate = root_abs / entry.name
        item = _snapshot_entry(root_abs, root_real, candidate)
        if item is not None:
            snapshots.append(item)
    snapshots.sort(key=lambda item: (item['_createdAtParsed'], item['name']), reverse=True)
    return root_abs, snapshots


def _public_item(item: dict) -> dict:
    return {key: value for key, value in item.items() if not key.startswith('_')}


def is_cleanup_recommended(count: int, total_bytes: int) -> bool:
    return count >= CLEANUP_COUNT_THRESHOLD or total_bytes >= CLEANUP_BYTES_THRESHOLD


def thresholds() -> dict:
    return {
        'count': CLEANUP_COUNT_THRESHOLD,
        'bytes': CLEANUP_BYTES_THRESHOLD,
        'bytesHuman': human_size(CLEANUP_BYTES_THRESHOLD),
    }


def list_report(directory: Path | str | None = None) -> dict:
    root, snapshots = scan_backups(directory)
    items = [_public_item(item) for item in snapshots]
    total_bytes = sum(item['sizeBytes'] for item in items)
    count = len(items)
    return {
        'directory': str(root),
        'items': items,
        'backups': items,
        'count': count,
        'totalBytes': total_bytes,
        'totalHuman': human_size(total_bytes),
        'cleanupRecommended': is_cleanup_recommended(count, total_bytes),
        'thresholds': thresholds(),
    }


def backup_summary(directory: Path | str | None = None) -> dict:
    report = list_report(directory)
    return {
        'count': report['count'],
        'totalBytes': report['totalBytes'],
        'totalHuman': report['totalHuman'],
        'cleanupRecommended': report['cleanupRecommended'],
    }


def cleanup_hint(summary: dict | None = None) -> str:
    if summary is not None and not summary.get('cleanupRecommended'):
        return ''
    return CLEANUP_HINT


def attach_backup_summary(result: dict, directory: Path | str | None = None) -> dict:
    """Attach backupSummary (and threshold-only backupHint) to a confirmed write."""
    data = result.get('data')
    if not isinstance(data, dict):
        data = {}
        result['data'] = data
    try:
        summary = backup_summary(directory)
    except Exception:
        summary = {'count': 0, 'totalBytes': 0, 'totalHuman': '0 B', 'cleanupRecommended': False}
    data['backupSummary'] = summary
    if summary.get('cleanupRecommended'):
        data['backupHint'] = CLEANUP_HINT
    return result


# --------------------------------------------------------------------------- prune

def _parse_policy(options) -> dict:
    keep = getattr(options, 'keep', None)
    older_raw = getattr(options, 'older_than', None)
    delete_all = bool(getattr(options, 'all', False))
    if delete_all and (keep is not None or older_raw is not None):
        raise IcostError('INVALID_ARGUMENTS', '--all cannot be combined with --keep or --older-than')
    if keep is not None:
        if isinstance(keep, bool) or not isinstance(keep, int) or keep < 0:
            raise IcostError('INVALID_ARGUMENTS', '--keep must be a non-negative integer')
    older_days = None
    if older_raw is not None:
        match = OLDER_THAN_RE.fullmatch(str(older_raw))
        if not match:
            raise IcostError('INVALID_ARGUMENTS', '--older-than must look like <N>d (for example 30d)')
        older_days = int(match.group(1))
    if delete_all:
        return {'mode': 'all', 'keep': 0, 'olderThanDays': None, 'defaultKeep': False}
    if keep is None and older_days is None:
        return {'mode': 'keep', 'keep': DEFAULT_KEEP, 'olderThanDays': None, 'defaultKeep': True}
    if older_days is None:
        return {'mode': 'keep', 'keep': keep, 'olderThanDays': None, 'defaultKeep': False}
    if keep is None:
        return {'mode': 'older-than', 'keep': None, 'olderThanDays': older_days, 'defaultKeep': False}
    return {'mode': 'keep-and-older-than', 'keep': keep, 'olderThanDays': older_days, 'defaultKeep': False}


def _select(snapshots: list[dict], policy: dict, now: dt.datetime | None = None) -> tuple[list[dict], list[dict]]:
    now = now or dt.datetime.now(dt.timezone.utc)
    mode = policy['mode']
    keep_count = policy.get('keep')
    kept_by_count: set[str] = set()
    if mode in ('keep', 'keep-and-older-than') and keep_count is not None:
        kept_by_count = {item['name'] for item in snapshots[:keep_count]}
    cutoff = None
    if policy.get('olderThanDays') is not None:
        cutoff = now - dt.timedelta(days=policy['olderThanDays'])
    to_delete, to_keep = [], []
    for item in snapshots:
        if mode == 'all':
            delete = True
        elif mode == 'keep':
            delete = item['name'] not in kept_by_count
        elif mode == 'older-than':
            delete = item['_createdAtParsed'] < cutoff
        else:  # keep-and-older-than: outside newest N AND older than cutoff
            delete = item['name'] not in kept_by_count and item['_createdAtParsed'] < cutoff
        (to_delete if delete else to_keep).append(item)
    return to_delete, to_keep


def _plan_hash(policy: dict, to_delete: list[dict]) -> str:
    payload = {
        'policy': {
            'mode': policy['mode'],
            'keep': policy.get('keep'),
            'olderThanDays': policy.get('olderThanDays'),
        },
        'toDelete': [
            {'name': item['name'], 'sizeBytes': item['sizeBytes']}
            for item in sorted(to_delete, key=lambda entry: entry['name'])
        ],
    }
    return hashlib.sha256(canonical(payload).encode('utf-8')).hexdigest()


def _health_check(reader, *, force: bool) -> dict:
    if force:
        return {'checked': False, 'skipped': True, 'forced': True, 'passed': None,
                'reason': '--force skips the reconcile health gate'}
    try:
        from icost_reconcile import fetch_full_snapshot, format_reconcile
        response = fetch_full_snapshot(reader)
        formatted = format_reconcile(response.get('data', {}))
        summary = formatted['summary']
        mismatched = int(summary['accountsMismatched'])
        return {
            'checked': True,
            'passed': mismatched == 0,
            'accountsChecked': int(summary['accountsChecked']),
            'accountsMismatched': mismatched,
            'readOnly': True,
        }
    except Exception as error:  # noqa: BLE001 - any reconcile failure must fail closed
        return {
            'checked': True,
            'passed': False,
            'accountsChecked': None,
            'accountsMismatched': None,
            'readOnly': True,
            'error': {'code': getattr(error, 'code', 'RECONCILE_FAILED'), 'message': str(error)[:500]},
        }


def _health_failure_message(health: dict) -> str:
    if health.get('error'):
        return (f"Backup prune health check failed: live Realm could not be reconciled "
                f"({health['error']['code']}: {health['error']['message']}). "
                f"Run `icost reconcile --json` and review before pruning; pass --force to override.")
    return (f"Backup prune health check failed: {health.get('accountsMismatched')} account(s) mismatched "
            f"in `icost reconcile`. Fix or review account balances before pruning; pass --force to override.")


def _validate_for_delete(root_real: Path, snapshot: dict) -> str | None:
    """Second-pass safety check immediately before rmtree."""
    candidate = snapshot['_path']
    try:
        if candidate.is_symlink() or not candidate.is_dir():
            return 'not a real directory'
        real = candidate.resolve(strict=True)
    except OSError as error:
        return f'unresolvable: {error}'
    if real == root_real or real.parent != root_real:
        return 'outside backup root'
    if not SNAPSHOT_NAME_RE.match(candidate.name):
        return 'name is not a snapshot name'
    if read_manifest(candidate) is None:
        return 'manifest.json is missing or invalid'
    return None


def run_backups_list(options, directory) -> dict:
    report = list_report(directory)
    return {'status': 'ok', 'data': report, 'meta': {'readOnly': True}}


def run_backups_prune(options, reader, directory) -> dict:
    policy = _parse_policy(options)
    root, snapshots = scan_backups(directory)
    to_delete, to_keep = _select(snapshots, policy)
    reclaim_bytes = sum(item['sizeBytes'] for item in to_delete)
    plan_hash = _plan_hash(policy, to_delete)
    force = bool(getattr(options, 'force', False))
    confirm = bool(getattr(options, 'confirm', False))
    plan = {
        'directory': str(root),
        'policy': policy,
        'thresholds': thresholds(),
        'totalCount': len(snapshots),
        'totalBytes': sum(item['sizeBytes'] for item in snapshots),
        'toDelete': [item['name'] for item in to_delete],
        'toDeleteItems': [_public_item(item) for item in to_delete],
        'toKeep': [item['name'] for item in to_keep],
        'toKeepItems': [_public_item(item) for item in to_keep],
        'deleteCount': len(to_delete),
        'keepCount': len(to_keep),
        'reclaimBytes': reclaim_bytes,
        'reclaimHuman': human_size(reclaim_bytes),
        'planHash': plan_hash,
    }
    health = _health_check(reader, force=force)
    plan['healthCheck'] = health
    if not confirm:
        supplied = getattr(options, 'plan_hash', None)
        if supplied is not None:
            if not isinstance(supplied, str) or not re.fullmatch(r'[0-9a-f]{64}', supplied):
                raise IcostError('INVALID_ARGUMENTS', '--plan-hash must be 64 lowercase hex characters')
            if supplied != plan_hash:
                raise IcostError('PLAN_CHANGED',
                                 'Supplied --plan-hash does not match the freshly computed backup prune plan')
        plan['mode'] = 'dry-run'
        plan['dryRun'] = True
        plan['noChange'] = len(to_delete) == 0
        result = {'status': 'dry-run', 'data': plan,
                  'meta': {'readOnly': True, 'deletedCount': 0}}
        if len(to_delete) == 0:
            result['code'] = 'NO_CHANGE'
            plan['message'] = 'No eligible snapshots to delete; nothing would be removed'
        if not health.get('passed') and health.get('checked'):
            plan['wouldRefuse'] = True
        return result

    # --confirm: nothing to delete is a harmless no-op even without a plan hash.
    if len(to_delete) > 0:
        supplied = getattr(options, 'plan_hash', None)
        if not supplied:
            raise IcostError('PLAN_HASH_REQUIRED',
                             'backups prune --confirm requires --plan-hash from a dry-run preview')
        if not isinstance(supplied, str) or not re.fullmatch(r'[0-9a-f]{64}', supplied):
            raise IcostError('INVALID_ARGUMENTS', '--plan-hash must be 64 lowercase hex characters')
        if supplied != plan_hash:
            raise IcostError('PLAN_CHANGED',
                             'Supplied --plan-hash does not match the freshly computed backup prune plan; '
                             're-run the dry-run preview')
        if health.get('checked') and not health.get('passed'):
            raise IcostError('BACKUP_PRUNE_HEALTH_CHECK_FAILED', _health_failure_message(health))

    deleted: list[str] = []
    deleted_items: list[dict] = []
    skipped: list[dict] = []
    freed_bytes = 0
    try:
        root_real = root.resolve(strict=True)
    except OSError:
        root_real = root
    for item in to_delete:
        reason = _validate_for_delete(root_real, item)
        if reason is not None:
            skipped.append({'name': item['name'], 'reason': reason})
            continue
        try:
            shutil.rmtree(item['_path'])
        except OSError as error:
            skipped.append({'name': item['name'], 'reason': f'delete failed: {error}'})
            continue
        deleted.append(item['name'])
        deleted_items.append(_public_item(item))
        freed_bytes += item['sizeBytes']

    remaining = list_report(directory)
    plan.update({
        'mode': 'confirm',
        'dryRun': False,
        'noChange': len(to_delete) == 0,
        'deleted': deleted,
        'deletedItems': deleted_items,
        'deletedCount': len(deleted),
        'freedBytes': freed_bytes,
        'freedHuman': human_size(freed_bytes),
        'skipped': skipped,
        'skippedCount': len(skipped),
        'remainingCount': remaining['count'],
        'remainingBytes': remaining['totalBytes'],
        'remainingHuman': remaining['totalHuman'],
        'remainingCleanupRecommended': remaining['cleanupRecommended'],
    })
    if len(to_delete) == 0:
        plan['message'] = 'No eligible snapshots to delete; nothing was removed'
        return {'status': 'ok', 'code': 'NO_CHANGE', 'data': plan, 'meta': {'deletedCount': 0}}
    return {'status': 'ok', 'data': plan, 'meta': {'deletedCount': len(deleted)}}
