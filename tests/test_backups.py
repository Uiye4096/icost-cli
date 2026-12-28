"""Offline unit tests for v1.2.0 safe backup listing, pruning and cleanup hints."""

import sys as _sys
from pathlib import Path as _Path

_REPO_ROOT = _Path(__file__).resolve().parent.parent
for _entry in (str(_REPO_ROOT / 'src'), str(_Path(__file__).resolve().parent)):
    if _entry not in _sys.path:
        _sys.path.insert(0, _entry)

import os as _os
_os.environ.setdefault('ICOST_NO_UPDATE_CHECK', '1')

from contextlib import redirect_stdout
import datetime as dt
import io
import json
import os
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch

import icost
import icost_backups
import icost_realm
from icost_reader import IcostError


def _iso(when: dt.datetime) -> str:
    return when.astimezone(dt.timezone.utc).isoformat()


def _write_manifest(snapshot: Path, *, created_at, operation='record-edit',
                    source_path='/private/data', legacy=False, extra=None):
    manifest = {
        'createdAt': _iso(created_at),
        'entries': [{'relpath': 'Data', 'type': 'dir'}],
    }
    if legacy:
        manifest.update({'kind': operation, 'src': source_path})
    else:
        manifest.update({'operation': operation, 'sourcePath': source_path})
    if extra:
        manifest.update(extra)
    (snapshot / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')


def _make_snapshot(root: Path, name: str, created_at, *, payload_bytes=100,
                   operation='record-edit', legacy=False, extra=None) -> Path:
    snapshot = root / name
    snapshot.mkdir(parents=True)
    data_dir = snapshot / 'Data'
    data_dir.mkdir()
    (data_dir / 'payload.bin').write_bytes(b'x' * payload_bytes)
    _write_manifest(snapshot, created_at=created_at, operation=operation, legacy=legacy, extra=extra)
    return snapshot


class BackupFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='icost-backups-test-')
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / 'state'
        self.backups = self.state / 'backups'
        self.backups.mkdir(parents=True)
        self.now = dt.datetime.now(dt.timezone.utc)

    def snapshot(self, suffix: str, created_at: dt.datetime, **kwargs) -> Path:
        stamp = created_at.strftime('%Y%m%d-%H%M%S')
        return _make_snapshot(self.backups, f'realm-{stamp}-{suffix}', created_at, **kwargs)

    def cli(self, argv, *, reader=None):
        reader = reader or HealthyReader()
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = icost.main([*argv, '--json'], reader=reader, directory=self.state)
        return code, json.loads(buffer.getvalue())


class HealthyReader:
    """Minimal read-only reader whose fullAudit reconciles with 0 mismatches."""

    def __init__(self, accounts=None, *, fail=False):
        self.accounts = accounts if accounts is not None else []
        self.fail = fail

    def __call__(self, request):
        if self.fail:
            raise IcostError('REALM_UNAVAILABLE', 'simulated unreadable live Realm')
        if request.get('action') == 'fullAudit':
            return {
                'schemaVersion': 26081900101,
                'meta': {'appVersion': '4.8.0', 'schemaVersion': 26081900101},
                'data': {
                    'fetchMode': 'fullAudit', 'records': [], 'books': [], 'categories': [],
                    'tags': [], 'regularPlans': [], 'templates': [], 'budgets': [], 'savings': [],
                    'currencyRates': None, 'accounts': self.accounts,
                },
            }
        raise IcostError('UNEXPECTED_ACTION', f'unexpected reader action: {request}')


class BackupsListWhitelistTests(BackupFixture):
    def test_only_strict_whitelist_snapshots_are_listed(self):
        # Valid snapshots: alias manifest (operation/sourcePath) and legacy manifest (kind/src).
        valid_new = self.snapshot('record-edit', self.now - dt.timedelta(hours=3), payload_bytes=10)
        valid_legacy = self.snapshot('account-rename', self.now - dt.timedelta(hours=2),
                                     payload_bytes=20, legacy=True)
        # Invalid / foreign entries that must be ignored completely.
        (self.backups / 'notes.txt').write_text('keep me', encoding='utf-8')
        bundle = self.backups / 'icost-cli-private-history-demo.bundle'
        bundle.write_bytes(b'private bundle')
        foreign_dir = self.backups / 'manual-backup'
        foreign_dir.mkdir()
        _write_manifest(foreign_dir, created_at=self.now)
        plain_file = self.backups / 'realm-20261228-120000-plainfile'
        plain_file.write_text('not a dir', encoding='utf-8')

        no_manifest = self.backups / 'realm-20261228-120001-no-manifest'
        no_manifest.mkdir()
        bad_json = self.backups / 'realm-20261228-120002-bad-json'
        bad_json.mkdir()
        (bad_json / 'manifest.json').write_text('{bad json', encoding='utf-8')
        missing_fields = self.backups / 'realm-20261228-120003-missing-fields'
        missing_fields.mkdir()
        (missing_fields / 'manifest.json').write_text(json.dumps({'createdAt': _iso(self.now)}), encoding='utf-8')
        bad_time = self.backups / 'realm-20261228-120004-bad-time'
        bad_time.mkdir()
        (bad_time / 'manifest.json').write_text(json.dumps({
            'createdAt': 'not-a-time', 'operation': 'record-edit', 'sourcePath': '/private/data',
        }), encoding='utf-8')
        bad_entries = self.backups / 'realm-20261228-120005-bad-entries'
        bad_entries.mkdir()
        (bad_entries / 'manifest.json').write_text(json.dumps({
            'createdAt': _iso(self.now), 'operation': 'record-edit',
            'sourcePath': '/private/data', 'entries': 'not-a-list',
        }), encoding='utf-8')
        short_name = self.backups / 'realm-2026122-120006-short'
        short_name.mkdir()
        _write_manifest(short_name, created_at=self.now)
        manifest_dir = self.backups / 'realm-20261228-120007-manifest-dir'
        (manifest_dir / 'manifest.json').mkdir(parents=True)
        manifest_link = self.backups / 'realm-20261228-120008-manifest-link'
        manifest_link.mkdir()
        target_manifest = Path(self.tmp.name) / 'outside-manifest.json'
        target_manifest.write_text(json.dumps({
            'createdAt': _iso(self.now), 'operation': 'record-edit', 'sourcePath': '/private/data',
        }), encoding='utf-8')
        (manifest_link / 'manifest.json').symlink_to(target_manifest)

        # Symlink child pointing at a real, valid snapshot outside the root.
        outside = Path(self.tmp.name) / 'outside-snapshot'
        outside.mkdir()
        _write_manifest(outside, created_at=self.now)
        (self.backups / 'realm-20261228-120009-link').symlink_to(outside)
        # Symlink child pointing at another valid snapshot inside the root is also not a real direct child.
        (self.backups / 'realm-20261228-120010-inner-link').symlink_to(valid_new)

        report = icost_backups.list_report(self.state)
        names = [item['name'] for item in report['items']]
        self.assertEqual(names, [valid_legacy.name, valid_new.name])
        self.assertEqual(report['backups'], report['items'])
        self.assertEqual(report['count'], 2)
        for item in report['items']:
            self.assertEqual(item['id'], item['name'])
            self.assertIn(item['operation'], ('record-edit', 'account-rename'))
            self.assertEqual(item['path'], str(self.backups / item['name']))
            self.assertGreater(item['sizeBytes'], 0)
            self.assertTrue(item['sizeHuman'])
        self.assertFalse(report['cleanupRecommended'])
        self.assertEqual(report['thresholds']['count'], 5)
        self.assertEqual(report['thresholds']['bytes'], 300 * 1024 * 1024)

    def test_icost_backup_dir_env_override(self):
        other = Path(self.tmp.name) / 'custom-backups'
        other.mkdir()
        _make_snapshot(other, 'realm-20261228-120000-env', self.now)
        with patch.dict(os.environ, {'ICOST_BACKUP_DIR': str(other)}):
            report = icost_backups.list_report(self.state)
        self.assertEqual(report['directory'], str(other))
        self.assertEqual(report['count'], 1)

    def test_list_sorted_by_created_at_descending_not_directory_name(self):
        # Names increase with time, but createdAt is deliberately reversed for the first two.
        a = _make_snapshot(self.backups, 'realm-20261228-100000-a', self.now - dt.timedelta(days=2),
                           operation='record-delete')
        b = _make_snapshot(self.backups, 'realm-20261228-110000-b', self.now - dt.timedelta(days=1),
                           operation='tag-create')
        c = _make_snapshot(self.backups, 'realm-20261228-090000-c', self.now, operation='account-rename')
        report = icost_backups.list_report(self.state)
        self.assertEqual([item['name'] for item in report['items']], [c.name, b.name, a.name])
        self.assertEqual([item['operation'] for item in report['items']],
                         ['account-rename', 'tag-create', 'record-delete'])
        self.assertEqual(report['totalBytes'],
                         sum(icost_backups.tree_size(p) for p in (a, b, c)))

    def test_tree_size_does_not_follow_symlinks(self):
        snap = self.snapshot('record-edit', self.now, payload_bytes=7)
        outside_file = Path(self.tmp.name) / 'outside-large.bin'
        outside_file.write_bytes(b'y' * 4096)
        (snap / 'Data' / 'link-out.bin').symlink_to(outside_file)
        report = icost_backups.list_report(self.state)
        self.assertEqual(report['items'][0]['sizeBytes'], 7 + len((snap / 'manifest.json').read_bytes()))

    def test_cleanup_recommendation_thresholds(self):
        for i in range(4):
            self.snapshot(f'k{i}', self.now - dt.timedelta(hours=i + 1), payload_bytes=8)
        report = icost_backups.list_report(self.state)
        self.assertEqual(report['count'], 4)
        self.assertFalse(report['cleanupRecommended'])

        self.snapshot('k4', self.now - dt.timedelta(hours=5), payload_bytes=8)
        report = icost_backups.list_report(self.state)
        self.assertEqual(report['count'], 5)
        self.assertTrue(report['cleanupRecommended'])

    def test_large_total_bytes_triggers_cleanup_recommendation(self):
        for i in range(2):
            snap = self.snapshot(f'small{i}', self.now - dt.timedelta(hours=i + 1), payload_bytes=8)
        big = self.snapshot('big', self.now, payload_bytes=8)
        with (big / 'Data' / 'sparse.bin').open('wb') as stream:
            stream.truncate(300 * 1024 * 1024)
        report = icost_backups.list_report(self.state)
        self.assertEqual(report['count'], 3)
        self.assertGreaterEqual(report['totalBytes'], 300 * 1024 * 1024)
        self.assertTrue(report['cleanupRecommended'])


class BackupsPruneTests(BackupFixture):
    def setUp(self):
        super().setUp()
        self.created = []
        for i in range(5):
            when = self.now - dt.timedelta(hours=10 - i)  # oldest..newest
            self.created.append(self.snapshot(f'item{i}', when, payload_bytes=100 + i))

    def test_default_dry_run_keeps_newest_three_and_deletes_nothing(self):
        code, first = self.cli(['backups', 'prune', '--dry-run'])
        self.assertEqual(code, 0)
        self.assertEqual(first['status'], 'dry-run')
        data = first['data']
        self.assertEqual(data['policy']['keep'], 3)
        self.assertTrue(data['policy']['defaultKeep'])
        self.assertEqual(data['deleteCount'], 2)
        self.assertEqual(data['keepCount'], 3)
        self.assertEqual(set(data['toDelete']), {self.created[0].name, self.created[1].name})
        self.assertEqual(data['toKeep'], [self.created[4].name, self.created[3].name, self.created[2].name])
        self.assertEqual(data['reclaimBytes'], sum(icost_backups.tree_size(p) for p in self.created[:2]))
        self.assertTrue(data['reclaimHuman'])
        self.assertTrue(data['healthCheck']['checked'])
        self.assertTrue(data['healthCheck']['passed'])
        self.assertEqual(len(data['planHash']), 64)
        self.assertFalse(data['noChange'])
        for path in self.created:
            self.assertTrue(path.is_dir(), path)
        _, second = self.cli(['backups', 'prune'])
        self.assertEqual(second['data']['planHash'], data['planHash'])

    def test_confirm_requires_matching_plan_hash(self):
        _, preview = self.cli(['backups', 'prune'])
        code, result = self.cli(['backups', 'prune', '--confirm'])
        self.assertEqual(code, 1)
        self.assertEqual(result['code'], 'PLAN_HASH_REQUIRED')
        code, result = self.cli(['backups', 'prune', '--confirm', '--plan-hash', '0' * 64])
        self.assertEqual(code, 1)
        self.assertEqual(result['code'], 'PLAN_CHANGED')
        for path in self.created:
            self.assertTrue(path.is_dir(), path)

    def test_confirm_with_matching_hash_deletes_only_whitelisted(self):
        bundle = self.backups / 'private-history.bundle'
        bundle.write_bytes(b'bundle data')
        foreign = self.backups / 'keep-me.txt'
        foreign.write_text('x', encoding='utf-8')
        outside = Path(self.tmp.name) / 'outside-target.bin'
        outside.write_bytes(b'outside')
        link = self.created[0] / 'Data' / 'out-link.bin'
        link.symlink_to(outside)
        _, preview = self.cli(['backups', 'prune'])
        code, result = self.cli(['backups', 'prune', '--confirm', '--plan-hash', preview['data']['planHash']])
        self.assertEqual(code, 0, result)
        self.assertEqual(result['status'], 'ok')
        data = result['data']
        self.assertEqual(set(data['deleted']), {self.created[0].name, self.created[1].name})
        self.assertEqual(data['deletedCount'], 2)
        self.assertEqual(data['freedBytes'], preview['data']['reclaimBytes'])
        self.assertEqual(data['remainingCount'], 3)
        self.assertFalse(self.created[0].exists())
        self.assertFalse(self.created[1].exists())
        for path in self.created[2:]:
            self.assertTrue(path.is_dir(), path)
        self.assertTrue(bundle.is_file())
        self.assertTrue(foreign.is_file())
        self.assertTrue(outside.is_file())
        _, listed = self.cli(['backups', 'list'])
        self.assertEqual(listed['data']['count'], 3)
        self.assertTrue(set(data['deleted']).isdisjoint(item['name'] for item in listed['data']['items']))

    def test_plan_drift_between_dry_run_and_confirm_is_rejected(self):
        _, preview = self.cli(['backups', 'prune'])
        # A newer snapshot shifts the keep window; the old plan hash must be rejected.
        self.snapshot('newer', self.now + dt.timedelta(hours=1), payload_bytes=5)
        code, result = self.cli(['backups', 'prune', '--confirm', '--plan-hash', preview['data']['planHash']])
        self.assertEqual(code, 1)
        self.assertEqual(result['code'], 'PLAN_CHANGED')
        for path in self.created:
            self.assertTrue(path.is_dir(), path)

    def test_all_and_keep_zero_delete_every_whitelisted_snapshot(self):
        bundle = self.backups / 'private.bundle'
        bundle.write_bytes(b'keep')
        _, preview = self.cli(['backups', 'prune', '--all'])
        self.assertEqual(preview['data']['policy']['mode'], 'all')
        self.assertEqual(preview['data']['policy']['keep'], 0)
        self.assertEqual(preview['data']['deleteCount'], 5)
        code, result = self.cli(['backups', 'prune', '--all', '--confirm',
                                 '--plan-hash', preview['data']['planHash']])
        self.assertEqual(code, 0, result)
        self.assertEqual(result['data']['deletedCount'], 5)
        self.assertEqual(result['data']['remainingCount'], 0)
        self.assertTrue(bundle.is_file())
        _, zero = self.cli(['backups', 'prune', '--keep', '0'])
        self.assertEqual(zero['data']['policy']['keep'], 0)
        self.assertEqual(zero['code'], 'NO_CHANGE')
        self.assertEqual(zero['data']['deleteCount'], 0)

    def test_invalid_policy_combinations_are_rejected(self):
        for argv in (
            ['backups', 'prune', '--all', '--keep', '2'],
            ['backups', 'prune', '--all', '--older-than', '7d'],
            ['backups', 'prune', '--keep', '-1'],
            ['backups', 'prune', '--older-than', '7'],
            ['backups', 'prune', '--older-than', '-3d'],
        ):
            code, result = self.cli(argv)
            self.assertEqual(code, 1, argv)
            self.assertEqual(result['code'], 'INVALID_ARGUMENTS', argv)

    def test_older_than_alone_and_combined_with_keep(self):
        # Rebuild a mixed-age set: newest recent, then an old snapshot inside the keep window.
        for path in self.created:
            path.rename(Path(self.tmp.name) / ('stash-' + path.name))
        recent = self.snapshot('recent', self.now - dt.timedelta(days=1), payload_bytes=11)
        old_mid = self.snapshot('oldmid', self.now - dt.timedelta(days=40), payload_bytes=12)
        old_deep = self.snapshot('olddeep', self.now - dt.timedelta(days=50), payload_bytes=13)
        old_deeper = self.snapshot('olddeeper', self.now - dt.timedelta(days=60), payload_bytes=14)

        _, age_only = self.cli(['backups', 'prune', '--older-than', '30d'])
        self.assertEqual(age_only['data']['policy']['mode'], 'older-than')
        self.assertEqual(set(age_only['data']['toDelete']),
                         {old_mid.name, old_deep.name, old_deeper.name})
        self.assertEqual(age_only['data']['toKeep'], [recent.name])

        _, combined = self.cli(['backups', 'prune', '--keep', '2', '--older-than', '30d'])
        self.assertEqual(combined['data']['policy']['mode'], 'keep-and-older-than')
        self.assertEqual(set(combined['data']['toDelete']), {old_deep.name, old_deeper.name})
        self.assertEqual(set(combined['data']['toKeep']), {recent.name, old_mid.name})

    def test_no_change_dry_run_and_confirm_are_harmless(self):
        # Keep 10 of 5 -> no deletion planned; distractor entries must remain untouched.
        bundle = self.backups / 'private-history.bundle'
        bundle.write_bytes(b'keep')
        code, preview = self.cli(['backups', 'prune', '--keep', '10'])
        self.assertEqual(code, 0)
        self.assertEqual(preview['status'], 'dry-run')
        self.assertEqual(preview['code'], 'NO_CHANGE')
        self.assertEqual(preview['data']['deleteCount'], 0)
        self.assertTrue(preview['data']['noChange'])
        self.assertEqual(preview['data']['toDelete'], [])
        code, confirm = self.cli(['backups', 'prune', '--keep', '10', '--confirm'])
        self.assertEqual(code, 0)
        self.assertEqual(confirm['status'], 'ok')
        self.assertEqual(confirm['code'], 'NO_CHANGE')
        self.assertEqual(confirm['data']['deleted'], [])
        self.assertTrue(bundle.is_file())
        self.assertEqual(len(list(self.backups.iterdir())), 6)

    def test_unusable_realm_health_gate_refuses_unless_forced(self):
        reader = HealthyReader(fail=True)
        _, preview = self.cli(['backups', 'prune'], reader=reader)
        self.assertFalse(preview['data']['healthCheck']['passed'])
        self.assertTrue(preview['data']['healthCheck']['checked'])
        self.assertTrue(preview['data']['wouldRefuse'])
        code, refused = self.cli(['backups', 'prune', '--confirm',
                                  '--plan-hash', preview['data']['planHash']], reader=reader)
        self.assertEqual(code, 1)
        self.assertEqual(refused['code'], 'BACKUP_PRUNE_HEALTH_CHECK_FAILED')
        for path in self.created:
            self.assertTrue(path.is_dir(), path)

        code, forced_preview = self.cli(['backups', 'prune', '--force'], reader=reader)
        self.assertTrue(forced_preview['data']['healthCheck']['skipped'])
        self.assertTrue(forced_preview['data']['healthCheck']['forced'])
        code, forced = self.cli(['backups', 'prune', '--confirm', '--force',
                                 '--plan-hash', forced_preview['data']['planHash']], reader=reader)
        self.assertEqual(code, 0, forced)
        self.assertEqual(forced['data']['deletedCount'], 2)

    def test_mismatched_accounts_health_gate_refuses_unless_forced(self):
        account = {
            'id': 'ACCT-1', 'title': 'Cash', 'currency': 'CNY', 'status': 1,
            'accountType': 0, 'rawPrice': '10', 'preferBookKey': None,
            'archived': False, 'hidden': False,
        }
        reader = HealthyReader(accounts=[account])
        _, preview = self.cli(['backups', 'prune'], reader=reader)
        self.assertEqual(preview['data']['healthCheck']['accountsMismatched'], 1)
        self.assertFalse(preview['data']['healthCheck']['passed'])
        code, refused = self.cli(['backups', 'prune', '--confirm',
                                  '--plan-hash', preview['data']['planHash']], reader=reader)
        self.assertEqual(code, 1)
        self.assertEqual(refused['code'], 'BACKUP_PRUNE_HEALTH_CHECK_FAILED')
        self.assertIn('--force', refused['message'])
        for path in self.created:
            self.assertTrue(path.is_dir(), path)
        code, forced = self.cli(['backups', 'prune', '--confirm', '--force',
                                 '--plan-hash', preview['data']['planHash']], reader=reader)
        self.assertEqual(code, 0, forced)
        self.assertEqual(forced['data']['deletedCount'], 2)


class DoctorAndWriteHintTests(BackupFixture):
    class DoctorReader:
        def __call__(self, request):
            if request.get('action') == 'doctor':
                return {'schemaVersion': 26081900101,
                        'data': {'realmReadable': True, 'modelsCount': 25, 'realmVersion': '20.2.0'},
                        'meta': {'appVersion': '4.8.0', 'schemaVersion': 26081900101}}
            raise IcostError('UNEXPECTED_ACTION', str(request))

    def test_doctor_reports_backups_without_hint_below_threshold(self):
        for i in range(4):
            self.snapshot(f'd{i}', self.now - dt.timedelta(hours=i + 1), payload_bytes=16)
        code, payload = self.cli(['doctor'], reader=self.DoctorReader())
        self.assertEqual(code, 0, payload)
        backups = payload['data']['backups']
        self.assertEqual(backups['directory'], str(self.backups))
        self.assertEqual(backups['count'], 4)
        self.assertEqual(backups['totalBytes'], icost_backups.list_report(self.state)['totalBytes'])
        self.assertTrue(backups['totalHuman'])
        self.assertFalse(backups['cleanupRecommended'])
        self.assertNotIn('hint', backups)
        self.assertNotIn('hint', payload['data'])
        self.assertNotIn('warnings', payload['data'])
        self.assertNotIn('warnings', payload.get('meta', {}))

    def test_doctor_hints_cleanup_at_count_and_byte_thresholds(self):
        for i in range(5):
            self.snapshot(f'd{i}', self.now - dt.timedelta(hours=i + 1), payload_bytes=16)
        code, payload = self.cli(['doctor'], reader=self.DoctorReader())
        self.assertEqual(code, 0, payload)
        backups = payload['data']['backups']
        self.assertEqual(backups['count'], 5)
        self.assertTrue(backups['cleanupRecommended'])
        self.assertIn('icost backups prune', backups['hint'])
        self.assertIn('icost backups prune', payload['data']['hint'])
        self.assertTrue(any('icost backups prune' in item for item in payload['data']['warnings']))
        self.assertTrue(any('icost backups prune' in item for item in payload['meta']['warnings']))
        self.assertTrue(any('icost backups prune' in item for item in payload['warnings']))

    def test_doctor_hints_cleanup_at_byte_threshold(self):
        for i in range(2):
            self.snapshot(f'b{i}', self.now - dt.timedelta(hours=i + 1), payload_bytes=8)
        big = self.snapshot('big', self.now, payload_bytes=8)
        with (big / 'Data' / 'big.bin').open('wb') as stream:
            stream.truncate(300 * 1024 * 1024)
        code, payload = self.cli(['doctor'], reader=self.DoctorReader())
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload['data']['backups']['cleanupRecommended'])
        self.assertIn('icost backups prune', payload['data']['hint'])

    def test_backup_summary_and_hint_attachment(self):
        for i in range(4):
            self.snapshot(f's{i}', self.now - dt.timedelta(hours=i + 1), payload_bytes=8)
        result = {'status': 'confirmed', 'data': {'readbackVerified': True}}
        icost_backups.attach_backup_summary(result, self.state)
        self.assertEqual(result['data']['backupSummary']['count'], 4)
        self.assertFalse(result['data']['backupSummary']['cleanupRecommended'])
        self.assertNotIn('backupHint', result['data'])

        self.snapshot('s4', self.now, payload_bytes=8)
        result2 = {'status': 'confirmed', 'data': {}}
        icost_backups.attach_backup_summary(result2, self.state)
        self.assertEqual(result2['data']['backupSummary']['count'], 5)
        self.assertTrue(result2['data']['backupSummary']['cleanupRecommended'])
        self.assertIn('icost backups prune', result2['data']['backupHint'])

    def test_confirmed_realm_write_includes_backup_summary(self):
        for i in range(5):
            self.snapshot(f'w{i}', self.now - dt.timedelta(hours=i + 1), payload_bytes=8)
        realm = Path(self.tmp.name) / 'default.realm'
        realm.write_bytes(b'fake realm')
        options = types.SimpleNamespace(confirm=True, plan_hash=None, record_id='REC1',
                                        quit_app=False, restart_app=False)
        with patch('icost_realm.realm_source', return_value=realm), \
                patch('icost_realm._confirm',
                      return_value={'status': 'confirmed', 'data': {'readbackVerified': True}, 'meta': {}}):
            result = icost_realm.run('record-edit', options, HealthyReader(), self.state)
        self.assertEqual(result['status'], 'confirmed')
        self.assertEqual(result['data']['backupSummary']['count'], 5)
        self.assertTrue(result['data']['backupSummary']['cleanupRecommended'])
        self.assertIn('icost backups prune', result['data']['backupHint'])


if __name__ == '__main__':
    unittest.main()
