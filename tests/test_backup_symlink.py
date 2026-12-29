"""Regression tests for v1.2.3: backups preserve symlink modes under umask 022."""

import sys as _sys
from pathlib import Path as _Path

_REPO_ROOT = _Path(__file__).resolve().parent.parent
for _entry in (str(_REPO_ROOT / 'src'), str(_Path(__file__).resolve().parent)):
    if _entry not in _sys.path:
        _sys.path.insert(0, _entry)

import os as _os
_os.environ.setdefault('ICOST_NO_UPDATE_CHECK', '1')

import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

import icost_realm
from icost_reader import IcostError


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


@unittest.skipUnless(hasattr(os, 'lchmod'), 'requires platform os.lchmod (macOS)')
class BackupSymlinkModeTests(unittest.TestCase):
    """A Data tree with 0700 symlinks must round-trip through backup verification."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='icost-backup-symlink-')
        self.addCleanup(self.tmp.cleanup)
        old_umask = os.umask(0o022)
        self.addCleanup(os.umask, old_umask)

        root = Path(self.tmp.name)
        self.container = root / 'Container'
        self.data = self.container / 'Data'
        self.realm = self.data / 'Library' / 'Application Support' / 'default.realm'
        self.realm.parent.mkdir(parents=True)
        self.realm.write_bytes(b'mock-realm-data')
        self.docs = self.data / 'Documents'
        self.docs.mkdir()
        self.caches = self.data / 'Library' / 'Caches'
        self.caches.mkdir()

        self.report = self.docs / 'report.txt'
        self.report.write_bytes(b'spending report\n')
        self.secret = self.docs / 'secret.txt'
        self.secret.write_bytes(b'private note\n')
        self.dangling = self.docs / 'dangling-link'
        os.symlink('missing-target', self.dangling)
        self.file_link = self.docs / 'report-link'
        os.symlink('report.txt', self.file_link)
        self.dir_link = self.docs / 'caches-link'
        os.symlink('../Library/Caches', self.dir_link)

        # Reproduce the iCost sandbox container: 0700 directories and symlinks,
        # ordinary files keep their own distinct modes.
        os.chmod(self.container, 0o700)
        os.chmod(self.data, 0o700)
        os.chmod(self.realm.parent, 0o700)
        os.chmod(self.docs, 0o700)
        os.chmod(self.caches, 0o700)
        os.chmod(self.realm, 0o644)
        os.chmod(self.report, 0o640)
        os.chmod(self.secret, 0o600)
        for link in (self.dangling, self.file_link, self.dir_link):
            os.lchmod(link, 0o700)

        self.base_ns = 1_700_000_000_123_456_789
        for path in (self.report, self.secret, self.realm):
            os.utime(path, ns=(self.base_ns, self.base_ns))
        for directory in (self.data, self.realm.parent, self.docs, self.caches):
            os.utime(directory, ns=(self.base_ns + 1, self.base_ns + 1))
        for link in (self.dangling, self.file_link, self.dir_link):
            os.utime(link, ns=(self.base_ns + 2, self.base_ns + 2), follow_symlinks=False)

        self.state = root / 'state'
        self.source_entries = icost_realm._scan_tree(self.data)

    def test_backup_under_umask_022_round_trips_0700_symlinks_and_file_modes(self):
        self.assertEqual(_mode(self.dangling), 0o700)

        backup_dir, manifest_path = icost_realm.backup_realm_data(
            self.realm, self.state, 'unit-symlink')
        backup_dir, manifest_path = Path(backup_dir), Path(manifest_path)
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        dest = backup_dir / 'Data'

        verify = manifest['backupVsManifest']
        self.assertTrue(verify['equal'])
        self.assertEqual(verify['changedCount'], 0)
        self.assertEqual(verify['changed'], [])
        self.assertEqual((verify['addedCount'], verify['removedCount']), (0, 0))
        self.assertTrue(manifest['srcDriftDuringBackup']['equal'])
        self.assertEqual(manifest['entries'], self.source_entries)
        self.assertEqual(manifest['linkCount'], 3)
        self.assertEqual(_mode(dest), 0o700)

        for link in (self.dangling, self.file_link, self.dir_link):
            copied = dest / link.relative_to(self.data)
            self.assertTrue(copied.is_symlink(), copied)
            self.assertEqual(os.readlink(copied), os.readlink(link))
            self.assertEqual(_mode(copied), 0o700, copied)
            self.assertEqual(os.lstat(copied).st_mtime_ns, self.base_ns + 2)
            self.assertEqual(_mode(link), 0o700, f'source link changed: {link}')

        self.assertEqual(_mode(dest / 'Documents'), 0o700)
        self.assertEqual(_mode(dest / 'Library' / 'Caches'), 0o700)
        self.assertEqual(_mode(dest / 'Library' / 'Application Support'), 0o700)

        for source, expected_mode in (
                (self.report, 0o640), (self.secret, 0o600), (self.realm, 0o644)):
            copied = dest / source.relative_to(self.data)
            self.assertFalse(copied.is_symlink())
            self.assertEqual(_mode(copied), expected_mode, copied)
            self.assertEqual(copied.read_bytes(), source.read_bytes())
            self.assertEqual(os.lstat(copied).st_mtime_ns, self.base_ns)

        self.assertEqual(icost_realm._scan_tree(self.data), self.source_entries)

    def test_unrestored_symlink_mode_still_fails_manifest_verification(self):
        # Exercise the stream-copy path where os.lchmod restores symlink modes under umask 022.
        with patch.object(icost_realm, '_try_clone_tree', return_value=False), \
             patch('icost_realm.os.lchmod', create=True) as lchmod:
            with self.assertRaises(IcostError) as raised:
                icost_realm.backup_realm_data(self.realm, self.state, 'unit-symlink-broken')

        self.assertGreaterEqual(lchmod.call_count, 1)
        self.assertEqual(raised.exception.code, 'BACKUP_FAILED')
        self.assertIn('Backup verification failed against its manifest', str(raised.exception))


if __name__ == '__main__':
    unittest.main()
