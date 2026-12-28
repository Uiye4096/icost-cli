"""Offline tests for the 24-hour local update-check cache and lightweight reminder."""

import sys as _sys
from pathlib import Path as _Path

_REPO_ROOT = _Path(__file__).resolve().parent.parent
for _entry in (str(_REPO_ROOT / 'src'), str(_Path(__file__).resolve().parent)):
    if _entry not in _sys.path:
        _sys.path.insert(0, _entry)

from contextlib import redirect_stderr, redirect_stdout
import datetime as dt
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import icost
import icost_update


def _iso(when: dt.datetime) -> str:
    return when.astimezone(dt.timezone.utc).isoformat()


def _release(tag='v9.9.9', *, url=None):
    return {
        'tag': tag,
        'version': icost_update.normalize_version(tag),
        'url': url or f'https://github.com/Uiye4096/icost-cli/releases/tag/{tag}',
        'publishedAt': '2026-12-28T00:00:00Z',
        'source': 'api',
    }


class _Response:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self.payload).encode('utf-8')


def _opener(tag='v9.9.9'):
    payload = {'tag_name': tag, 'html_url': f'https://github.com/Uiye4096/icost-cli/releases/tag/{tag}',
               'published_at': '2026-12-28T00:00:00Z', 'draft': False, 'prerelease': False}

    def urlopen(request, timeout=None):
        return _Response(payload)

    return urlopen


def _refuse(request, timeout=None):
    raise OSError('offline test')


class UpdateCacheTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='icost-update-cache-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / 'state'
        self.cache = self.root / 'update-check.json'
        self.environment = patch.dict(os.environ, {
            'ICOST_UPDATE_CACHE_PATH': str(self.cache),
            'ICOST_NO_UPDATE_CHECK': '0',
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.real_spawn = icost_update.spawn_update_refresh
        self.spawn_guard = patch.object(
            icost_update, 'spawn_update_refresh',
            side_effect=AssertionError('unexpected background refresh'))
        self.spawn_guard.start()
        self.addCleanup(self.spawn_guard.stop)

    def write_cache(self, latest='9.9.9', *, checked_at=None, release_url=None):
        when = checked_at or dt.datetime.now(dt.timezone.utc)
        release_url = release_url or f'https://github.com/Uiye4096/icost-cli/releases/tag/v{latest}'
        self.cache.write_text(json.dumps({
            'checkedAt': _iso(when),
            'latestVersion': latest,
            'releaseUrl': release_url,
        }), encoding='utf-8')
        return when

    def run_cli(self, args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = icost.main(list(args), opener=lambda url: None, directory=self.state)
        return code, out.getvalue(), err.getvalue()

    @staticmethod
    def no_spawn(*args, **kwargs):
        raise AssertionError('fresh cache must not spawn a background refresh')


class FreshCacheHintTests(UpdateCacheTestCase):
    def test_fresh_cache_hit_returns_json_update_hint_without_network(self):
        self.write_cache('9.9.9')
        current = icost_update.current_version()
        with patch.object(icost_update, 'spawn_update_refresh', side_effect=self.no_spawn) as spawn, \
             patch.object(icost_update, 'fetch_latest_release',
                          side_effect=AssertionError('cache hit must not use the network')) as fetch:
            code, out, err = self.run_cli(['currencies', 'list', '--json'])
        payload = json.loads(out)
        hint = payload['meta']['updateHint']
        self.assertEqual(code, 0)
        self.assertEqual(payload['status'], 'ok')
        self.assertEqual(hint, {
            'currentVersion': current,
            'latestVersion': '9.9.9',
            'releaseUrl': 'https://github.com/Uiye4096/icost-cli/releases/tag/v9.9.9',
            'command': 'icost update',
            'message': f'Update available: v{current} → v9.9.9 (run: icost update)',
        })
        self.assertEqual(err, '')
        spawn.assert_not_called()
        fetch.assert_not_called()

    def test_cli_entry_keeps_json_parseable_with_ascii_stdout(self):
        self.write_cache('9.9.9')
        env = dict(os.environ)
        env.update({'ICOST_UPDATE_CACHE_PATH': str(self.cache), 'ICOST_NO_UPDATE_CHECK': '0',
                    'PYTHONIOENCODING': 'ascii'})
        result = subprocess.run(
            [_sys.executable, str(_REPO_ROOT / 'src' / 'icost.py'), 'currencies', 'list', '--json'],
            env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload['status'], 'ok')
        self.assertEqual(payload['meta']['updateHint']['latestVersion'], '9.9.9')
        self.assertIn('\\u2192', result.stdout)
        self.assertEqual(result.stderr, '')

    def test_text_mode_prints_one_line_to_stderr_and_keeps_stdout_json_clean(self):
        self.write_cache('9.9.9')
        current = icost_update.current_version()
        with patch.object(icost_update, 'spawn_update_refresh', side_effect=self.no_spawn):
            code, out, err = self.run_cli(['currencies', 'list'])
        payload = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(
            err,
            f'[icost-cli] Update available: v{current} → v9.9.9 (run: icost update)\n')
        self.assertNotIn('[icost-cli] Update available', out)
        self.assertEqual(payload['meta']['updateHint']['latestVersion'], '9.9.9')

    def test_same_or_older_cached_version_produces_no_hint(self):
        current = icost_update.current_version()
        for latest in (current, '0.0.1'):
            with self.subTest(latest=latest):
                self.write_cache(latest)
                with patch.object(icost_update, 'spawn_update_refresh', side_effect=self.no_spawn), \
                     patch.object(icost_update, 'fetch_latest_release',
                                  side_effect=AssertionError('no network')):
                    code, out, err = self.run_cli(['currencies', 'list', '--json'])
                payload = json.loads(out)
                self.assertEqual(code, 0)
                self.assertNotIn('updateHint', payload.get('meta', {}))
                self.assertEqual(err, '')

    def test_23h59m_cache_is_still_fresh(self):
        self.write_cache('9.9.9', checked_at=dt.datetime.now(dt.timezone.utc)
                         - dt.timedelta(hours=23, minutes=59))
        with patch.object(icost_update, 'spawn_update_refresh', side_effect=self.no_spawn):
            code, out, _ = self.run_cli(['currencies', 'list', '--json'])
        payload = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(payload['meta']['updateHint']['latestVersion'], '9.9.9')


class DisabledAndRefreshTests(UpdateCacheTestCase):
    def test_no_update_check_env_disables_hint_and_background_refresh(self):
        self.write_cache('9.9.9')
        with patch.dict(os.environ, {'ICOST_NO_UPDATE_CHECK': '1'}), \
             patch.object(icost_update, 'spawn_update_refresh',
                          side_effect=AssertionError('disabled must not spawn')) as spawn, \
             patch.object(icost_update, 'fetch_latest_release',
                          side_effect=AssertionError('disabled must not use the network')):
            code, out, err = self.run_cli(['currencies', 'list', '--json'])
        payload = json.loads(out)
        self.assertEqual(code, 0)
        self.assertNotIn('updateHint', payload.get('meta', {}))
        self.assertEqual(err, '')
        spawn.assert_not_called()

        self.cache.unlink()
        with patch.dict(os.environ, {'ICOST_NO_UPDATE_CHECK': '1'}), \
             patch.object(icost_update, 'spawn_update_refresh',
                          side_effect=AssertionError('disabled must not spawn')) as spawn2:
            code, out, _ = self.run_cli(['currencies', 'list', '--json'])
        self.assertEqual(code, 0)
        self.assertNotIn('updateHint', json.loads(out).get('meta', {}))
        spawn2.assert_not_called()

    def test_truthy_no_update_check_variants_disable(self):
        for value in ('1', 'true', 'TRUE', 'yes', 'on'):
            with self.subTest(value=value):
                self.write_cache('9.9.9')
                with patch.dict(os.environ, {'ICOST_NO_UPDATE_CHECK': value}):
                    code, out, err = self.run_cli(['currencies', 'list', '--json'])
                self.assertEqual(code, 0)
                self.assertNotIn('updateHint', json.loads(out).get('meta', {}))
                self.assertEqual(err, '')

    def test_exact_24h_boundary_is_stale(self):
        when = dt.datetime(2026, 12, 28, 0, 0, 0, tzinfo=dt.timezone.utc)
        self.write_cache('9.9.9', checked_at=when)
        self.assertIsNotNone(icost_update.fresh_update_cache(
            self.cache, now=when + dt.timedelta(hours=23, minutes=59, seconds=59)))
        self.assertIsNone(icost_update.fresh_update_cache(
            self.cache, now=when + dt.timedelta(seconds=icost_update.CACHE_TTL_SECONDS)))

    def test_error_response_omits_update_hint(self):
        self.write_cache('9.9.9')

        def failing_reader(request):
            raise icost.IcostError('STATE_UNAVAILABLE', 'boom')

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = icost.main(['accounts', 'list', '--json'], reader=failing_reader,
                              opener=lambda url: None, directory=self.state)
        payload = json.loads(out.getvalue())
        self.assertEqual((code, payload['status'], payload['code']), (1, 'error', 'STATE_UNAVAILABLE'))
        self.assertNotIn('updateHint', payload.get('meta', {}))
        self.assertEqual(err.getvalue(), '')

    def test_closed_or_broken_stderr_never_pollutes_stdout_or_changes_exit(self):
        self.write_cache('9.9.9')
        with patch.object(icost.sys, 'stderr', None), redirect_stdout(io.StringIO()) as out:
            code = icost.main(['currencies', 'list'], opener=lambda url: None,
                              directory=self.state)
        self.assertEqual(code, 0)
        self.assertNotIn('[icost-cli]', out.getvalue())
        self.assertEqual(json.loads(out.getvalue())['status'], 'ok')

        class BrokenStderr:
            def write(self, text):
                raise BrokenPipeError('closed pipe')

            def flush(self):
                raise BrokenPipeError('closed pipe')

        with patch.object(icost.sys, 'stderr', BrokenStderr()),              redirect_stdout(io.StringIO()) as out2:
            code = icost.main(['currencies', 'list'], opener=lambda url: None,
                              directory=self.state)
        self.assertEqual(code, 0)
        self.assertNotIn('[icost-cli]', out2.getvalue())
        self.assertEqual(json.loads(out2.getvalue())['status'], 'ok')

    def test_invalid_home_expansion_in_cache_path_is_silently_ignored(self):
        with patch.dict(os.environ, {
                'ICOST_UPDATE_CACHE_PATH': '~icost-no-such-user-xyz/update-check.json'}):
            self.assertIsNone(icost_update.read_update_cache())
            self.assertFalse(icost_update.write_update_cache('9.9.9', 'https://example.com'))
            self.assertFalse(self.real_spawn())
            code, out, err = self.run_cli(['currencies', 'list', '--json'])
        self.assertEqual(code, 0)
        self.assertNotIn('updateHint', json.loads(out).get('meta', {}))
        self.assertEqual(err, '')

    def test_expired_cache_is_ignored_and_spawns_detached_refresh(self):
        self.write_cache('9.9.9', checked_at=dt.datetime.now(dt.timezone.utc)
                         - dt.timedelta(hours=25))
        calls = []

        def fake_spawn(path=None):
            calls.append(path)
            return True

        with patch.object(icost_update, 'spawn_update_refresh', side_effect=fake_spawn), \
             patch.object(icost_update, 'fetch_latest_release',
                          side_effect=AssertionError('parent must not fetch')):
            code, out, err = self.run_cli(['currencies', 'list', '--json'])
        payload = json.loads(out)
        self.assertEqual(code, 0)
        self.assertNotIn('updateHint', payload.get('meta', {}))
        self.assertEqual(err, '')
        self.assertEqual(calls, [self.cache])

    def test_missing_cache_spawns_background_refresh_and_next_command_sees_hint(self):
        calls = []

        def fake_spawn(path=None):
            calls.append(path)
            return True

        with patch.object(icost_update, 'spawn_update_refresh', side_effect=fake_spawn), \
             patch.object(icost_update, 'fetch_latest_release',
                          side_effect=AssertionError('parent must not fetch')):
            code, out, _ = self.run_cli(['currencies', 'list', '--json'])
        self.assertEqual(code, 0)
        self.assertNotIn('updateHint', json.loads(out).get('meta', {}))
        self.assertEqual(calls, [self.cache])
        # The detached child writes the cache; the very next command sees the hint.
        self.write_cache('9.9.9')
        with patch.object(icost_update, 'spawn_update_refresh', side_effect=self.no_spawn):
            code, out, _ = self.run_cli(['currencies', 'list', '--json'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['meta']['updateHint']['latestVersion'], '9.9.9')
        self.assertEqual(len(calls), 1)

    def test_corrupt_cache_is_ignored_silently_and_refresh_spawned(self):
        cases = [
            '{not valid json',
            json.dumps({'checkedAt': 'not-a-date', 'latestVersion': '9.9.9', 'releaseUrl': 'https://x'}),
            json.dumps({'checkedAt': _iso(dt.datetime.now(dt.timezone.utc)),
                        'latestVersion': 999, 'releaseUrl': 'https://x'}),
            json.dumps({'checkedAt': _iso(dt.datetime.now(dt.timezone.utc)),
                        'latestVersion': 'nightly', 'releaseUrl': 'https://x'}),
            json.dumps(['unexpected']),
        ]
        for content in cases:
            with self.subTest(content=content):
                self.cache.write_text(content, encoding='utf-8')
                calls = []
                with patch.object(icost_update, 'spawn_update_refresh',
                                  side_effect=lambda path=None: calls.append(path) or True):
                    code, out, err = self.run_cli(['currencies', 'list', '--json'])
                self.assertEqual(code, 0)
                self.assertNotIn('updateHint', json.loads(out).get('meta', {}))
                self.assertEqual(err, '')
                self.assertEqual(calls, [self.cache])

    def test_cache_path_that_is_a_directory_is_tolerated(self):
        directory = self.root / 'cache-dir'
        directory.mkdir()
        calls = []
        with patch.dict(os.environ, {'ICOST_UPDATE_CACHE_PATH': str(directory)}), \
             patch.object(icost_update, 'spawn_update_refresh',
                          side_effect=lambda path=None: calls.append(path) or True):
            code, out, err = self.run_cli(['currencies', 'list', '--json'])
        self.assertEqual(code, 0)
        self.assertNotIn('updateHint', json.loads(out).get('meta', {}))
        self.assertEqual(err, '')
        self.assertEqual(calls, [directory])

    def test_future_timestamp_is_treated_as_stale(self):
        self.write_cache('9.9.9', checked_at=dt.datetime.now(dt.timezone.utc)
                         + dt.timedelta(hours=1))
        calls = []
        with patch.object(icost_update, 'spawn_update_refresh',
                          side_effect=lambda path=None: calls.append(path) or True):
            code, out, _ = self.run_cli(['currencies', 'list', '--json'])
        self.assertEqual(code, 0)
        self.assertNotIn('updateHint', json.loads(out).get('meta', {}))
        self.assertEqual(calls, [self.cache])

    def test_update_command_skips_automatic_hint_and_refresh(self):
        info = {'currentVersion': '1.0.0', 'latestVersion': '9.9.9', 'updateAvailable': True,
                'updated': True, 'alreadyLatest': False, 'steps': []}
        with patch.object(icost_update, 'spawn_update_refresh',
                          side_effect=AssertionError('update must not spawn')), \
             patch('icost_update.update', return_value=dict(info)):
            code, out, _ = self.run_cli(['update', '--json'])
        payload = json.loads(out)
        self.assertEqual((code, payload['status']), (0, 'ok'))
        self.assertNotIn('updateHint', payload.get('meta', {}))


class CacheFileAndExplicitCheckTests(UpdateCacheTestCase):
    def test_update_cache_path_default_override_and_not_in_backups(self):
        home = self.root / 'home'
        self.assertFalse((home / 'Library').exists())
        with patch.dict(os.environ, {'HOME': str(home), 'ICOST_UPDATE_CACHE_PATH': '',
                                     'ICOST_STATE_DIR': ''}):
            default = icost_update.update_cache_path()
        self.assertEqual(default, home / 'Library' / 'Application Support' / 'icost-cli' / 'update-check.json')
        self.assertNotIn('backups', default.parts)
        self.assertEqual(default.name, 'update-check.json')

        with patch.dict(os.environ, {'ICOST_UPDATE_CACHE_PATH': '',
                                     'ICOST_STATE_DIR': str(self.root / 'alt')}):
            self.assertEqual(icost_update.update_cache_path(),
                             self.root / 'alt' / 'update-check.json')
        override = self.root / 'custom' / 'check.json'
        with patch.dict(os.environ, {'ICOST_UPDATE_CACHE_PATH': str(override)}):
            self.assertEqual(icost_update.update_cache_path(), override)

    def test_write_cache_structure_is_exact_and_atomic(self):
        when = dt.datetime(2026, 12, 28, 1, 2, 3, tzinfo=dt.timezone.utc)
        self.assertTrue(icost_update.write_update_cache(
            'v9.9.9', 'https://github.com/Uiye4096/icost-cli/releases/tag/v9.9.9',
            path=self.cache, checked_at=when))
        payload = json.loads(self.cache.read_text(encoding='utf-8'))
        self.assertEqual(set(payload), {'checkedAt', 'latestVersion', 'releaseUrl'})
        self.assertEqual(payload['checkedAt'], '2026-12-28T01:02:03+00:00')
        self.assertEqual(payload['latestVersion'], '9.9.9')
        self.assertEqual(payload['releaseUrl'],
                         'https://github.com/Uiye4096/icost-cli/releases/tag/v9.9.9')
        self.assertEqual(self.cache.stat().st_mode & 0o777, 0o600)

    def test_refresh_cache_offline_is_silent_and_preserves_existing_file(self):
        self.write_cache('1.2.0')
        before = self.cache.read_bytes()
        with patch.object(icost_update, 'OPEN_RETRY_DELAY', 0), \
             patch.object(icost_update, '_fetch_web_latest',
                          side_effect=icost.IcostError('UPDATE_CHECK_FAILED', 'offline')):
            self.assertFalse(icost_update.refresh_update_cache(urlopen=_refuse))
        self.assertEqual(self.cache.read_bytes(), before)

    def test_refresh_cache_success_updates_file(self):
        self.assertTrue(icost_update.refresh_update_cache(urlopen=_opener('v9.9.9')))
        payload = json.loads(self.cache.read_text(encoding='utf-8'))
        self.assertEqual(payload['latestVersion'], '9.9.9')
        self.assertTrue(icost_update._parse_timestamp(payload['checkedAt']) is not None)

    def test_refresh_cache_passes_short_timeout(self):
        with patch.object(icost_update, 'fetch_latest_release',
                          return_value=_release('v9.9.9')) as fetch:
            self.assertTrue(icost_update.refresh_update_cache())
        fetch.assert_called_once_with(urlopen=None, timeout=icost_update.CACHE_REFRESH_TIMEOUT,
                                      attempts=1)
        self.assertLessEqual(icost_update.CACHE_REFRESH_TIMEOUT, 2)

    def test_check_for_update_tolerates_invalid_cache_path_override(self):
        base = self.root / 'checkout'
        base.mkdir()
        (base / 'package.json').write_text(json.dumps({'version': '1.0.0'}), encoding='utf-8')
        (base / '.git').mkdir()
        with patch.dict(os.environ, {
                'ICOST_UPDATE_CACHE_PATH': '~icost-no-such-user-xyz/update-check.json'}), \
             patch.object(icost_update, 'OPEN_RETRY_DELAY', 0):
            result = icost_update.check_for_update(base, urlopen=_opener('v9.9.9'))
        self.assertTrue(result['updateAvailable'])
        self.assertEqual(result['latestVersion'], '9.9.9')

    def test_spawn_update_refresh_is_detached_with_silent_stdio(self):
        seen = []

        class FakeProcess:
            pass

        def fake_popen(command, **kwargs):
            seen.append((list(command), kwargs))
            return FakeProcess()

        with patch.dict(os.environ, {'GITHUB_TOKEN': 'x', 'GH_TOKEN': 'y'}), \
             patch.object(icost_update.subprocess, 'Popen', side_effect=fake_popen):
            self.assertTrue(self.real_spawn(self.cache))
        self.assertEqual(len(seen), 1)
        command, kwargs = seen[0]
        self.assertEqual(command[0], _sys.executable or 'python3')
        self.assertTrue(command[1].endswith('icost_update.py'))
        self.assertEqual(command[2:], ['--refresh-cache'])
        self.assertIs(kwargs['stdin'], subprocess.DEVNULL)
        self.assertIs(kwargs['stdout'], subprocess.DEVNULL)
        self.assertIs(kwargs['stderr'], subprocess.DEVNULL)
        self.assertTrue(kwargs['close_fds'])
        self.assertTrue(kwargs['start_new_session'])
        self.assertEqual(kwargs['env']['ICOST_UPDATE_CACHE_PATH'], str(self.cache))
        self.assertNotIn('GITHUB_TOKEN', kwargs['env'])
        self.assertNotIn('GH_TOKEN', kwargs['env'])

        with patch.object(icost_update.subprocess, 'Popen', side_effect=OSError('denied')):
            self.assertFalse(self.real_spawn(self.cache))

    def test_refresh_cache_failure_write_returns_false(self):
        blocker = self.root / 'blocker'
        blocker.write_text('not a directory', encoding='utf-8')
        target = blocker / 'update-check.json'
        self.assertFalse(icost_update.write_update_cache('9.9.9', 'https://x', path=target))
        self.assertFalse(icost_update.refresh_update_cache(
            path=target, urlopen=_opener('v9.9.9')))

    def test_update_check_refreshes_cache_and_reports_hint(self):
        with patch.object(icost_update, 'fetch_latest_release',
                          return_value=_release('v9.9.9')) as fetch:
            code, out, _ = self.run_cli(['update', '--check', '--json'])
        payload = json.loads(out)
        self.assertEqual((code, payload['status']), (0, 'ok'))
        self.assertEqual(payload['latestVersion'], '9.9.9')
        self.assertTrue(payload['updateAvailable'])
        fetch.assert_called_once()
        cached = json.loads(self.cache.read_text(encoding='utf-8'))
        self.assertEqual(set(cached), {'checkedAt', 'latestVersion', 'releaseUrl'})
        self.assertEqual(cached['latestVersion'], '9.9.9')
        self.assertEqual(cached['releaseUrl'],
                         'https://github.com/Uiye4096/icost-cli/releases/tag/v9.9.9')
        self.assertNotIn('updateHint', payload.get('meta', {}))

    def test_doctor_check_update_refreshes_cache(self):
        def fake_reader(request):
            self.assertEqual(request, {'action': 'doctor'})
            return {'data': {'realmReadable': True},
                    'meta': {'appVersion': '4.8.0', 'appVersionTested': True,
                             'schemaVersion': 26081900101},
                    'schemaVersion': 26081900101}

        with patch.object(icost_update, 'fetch_latest_release',
                          return_value=_release('v9.9.9')) as fetch, \
             patch.object(icost_update, 'spawn_update_refresh', side_effect=self.no_spawn):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = icost.main(['doctor', '--check-update', '--json'], reader=fake_reader,
                                  opener=lambda url: None, directory=self.state)
        payload = json.loads(out.getvalue())
        self.assertEqual((code, payload['status']), (0, 'ok'))
        self.assertTrue(payload['data']['update']['checked'])
        self.assertEqual(payload['data']['update']['latestVersion'], '9.9.9')
        self.assertEqual(payload['meta']['updateHint']['latestVersion'], '9.9.9')
        self.assertEqual(err.getvalue(), '')
        fetch.assert_called_once()
        cached = json.loads(self.cache.read_text(encoding='utf-8'))
        self.assertEqual(cached['latestVersion'], '9.9.9')
        self.assertEqual(set(cached), {'checkedAt', 'latestVersion', 'releaseUrl'})

    def test_plain_update_also_refreshes_cache(self):
        base = self.root / 'pkg'
        base.mkdir()
        (base / 'package.json').write_text(json.dumps({'version': '9.9.9'}), encoding='utf-8')
        with patch.object(icost_update, '_exec',
                          side_effect=AssertionError('already latest must run no commands')):
            result = icost_update.update(base, urlopen=_opener('v9.9.9'))
        self.assertTrue(result['alreadyLatest'])
        cached = json.loads(self.cache.read_text(encoding='utf-8'))
        self.assertEqual(cached['latestVersion'], '9.9.9')
        self.assertEqual(set(cached), {'checkedAt', 'latestVersion', 'releaseUrl'})

    def test_failed_doctor_check_update_preserves_existing_cache(self):
        self.write_cache('1.2.0')
        before = self.cache.read_bytes()

        def fake_reader(request):
            return {'data': {'realmReadable': True},
                    'meta': {'appVersion': '4.8.0', 'appVersionTested': True,
                             'schemaVersion': 26081900101},
                    'schemaVersion': 26081900101}

        failure = icost.IcostError('UPDATE_CHECK_FAILED', 'offline')
        with patch.object(icost_update, 'fetch_latest_release', side_effect=failure):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = icost.main(['doctor', '--check-update', '--json'], reader=fake_reader,
                                  opener=lambda url: None, directory=self.state)
        payload = json.loads(out.getvalue())
        self.assertEqual((code, payload['status']), (0, 'ok'))
        self.assertFalse(payload['data']['update']['checked'])
        self.assertEqual(self.cache.read_bytes(), before)
        self.assertEqual(err.getvalue(), '')


if __name__ == '__main__':
    unittest.main()
