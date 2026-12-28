"""Offline tests for `icost update`, install-method detection and `doctor --check-update`."""

import sys as _sys
from pathlib import Path as _Path

_REPO_ROOT = _Path(__file__).resolve().parent.parent
for _entry in (str(_REPO_ROOT / 'src'), str(_Path(__file__).resolve().parent)):
    if _entry not in _sys.path:
        _sys.path.insert(0, _entry)

import os as _os
_os.environ.setdefault('ICOST_NO_UPDATE_CHECK', '1')

import io
import json
import os
import subprocess
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import icost
import icost_update


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        if isinstance(self.body, (bytes, bytearray)):
            return bytes(self.body)
        if isinstance(self.body, str):
            return self.body.encode('utf-8')
        return json.dumps(self.body).encode('utf-8')


def api_opener(tag='v1.1.0', *, html_url=None, draft=False, prerelease=False, seen=None):
    payload = {
        'tag_name': tag,
        'html_url': html_url if html_url is not None else f'https://github.com/Uiye4096/icost-cli/releases/tag/{tag}',
        'published_at': '2026-12-27T00:00:00Z',
        'draft': draft,
        'prerelease': prerelease,
    }

    def urlopen(request, timeout=None):
        if seen is not None:
            seen.append((request, timeout))
        return FakeResponse(payload)

    return urlopen


def make_root(parent, version='1.0.8', method='git'):
    if method == 'homebrew':
        root = Path(parent) / 'opt' / 'homebrew' / 'Cellar' / 'icost-cli' / version / 'libexec'
    elif method == 'git':
        root = Path(parent) / 'checkout'
    else:
        root = Path(parent) / 'plain'
    root.mkdir(parents=True, exist_ok=True)
    (root / 'package.json').write_text(json.dumps({'name': 'icost-cli-local-helper', 'version': version}), encoding='utf-8')
    if method == 'git':
        (root / '.git').mkdir()
    return root


def info_for(root, method, *, update_available=True, current='1.0.8', latest='1.1.0'):
    return {
        'currentVersion': current, 'latestVersion': latest, 'latestTag': f'v{latest}',
        'updateAvailable': update_available, 'installMethod': method,
        'installPath': str(Path(root).resolve()),
        'releaseUrl': f'https://github.com/Uiye4096/icost-cli/releases/tag/v{latest}',
        'publishedAt': None, 'releaseSource': 'api',
        'recommendedCommand': icost_update.recommended_command(method),
        'checkedAt': '2026-12-27T00:00:00+00:00',
    }


class MockRunner:
    def __init__(self, overrides=None):
        self.calls = []
        self.overrides = overrides or {}

    def __call__(self, command, *, cwd=None, env=None, timeout=None):
        self.calls.append({'command': list(command), 'cwd': str(cwd) if cwd is not None else None,
                           'env': dict(env) if env is not None else None, 'timeout': timeout})
        key = tuple(command[:4]) if command and command[0] == 'git' else tuple(command)
        if key in self.overrides:
            return self.overrides[key]
        if command[:1] == ['git'] and len(command) >= 4 and command[3] == 'symbolic-ref':
            return subprocess.CompletedProcess(command, 0, 'main\n', '')
        return subprocess.CompletedProcess(command, 0, '', '')


class VersionAndDetectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cache_env = patch.dict(os.environ, {
            'ICOST_UPDATE_CACHE_PATH': str(self.root / 'update-check.json')})
        self.cache_env.start()
        self.addCleanup(self.cache_env.stop)

    def tearDown(self):
        self.temp.cleanup()

    def test_detect_install_method(self):
        self.assertEqual(icost_update.detect_install_method(make_root(self.root / 'a', method='homebrew')), 'homebrew')
        usr_local = self.root / 'b' / 'usr' / 'local' / 'Cellar' / 'icost-cli' / '1.1.0' / 'libexec'
        self.assertEqual(icost_update.detect_install_method(usr_local), 'homebrew')
        self.assertEqual(icost_update.detect_install_method(make_root(self.root / 'c', method='git')), 'git')
        self.assertEqual(icost_update.detect_install_method(make_root(self.root / 'd', method='unknown')), 'unknown')
        self.assertEqual(icost_update.detect_install_method(self.root / 'missing'), 'unknown')

    def test_recommended_commands(self):
        self.assertEqual(icost_update.recommended_command('homebrew'),
                         'brew update && brew upgrade Uiye4096/tap/icost-cli')
        self.assertEqual(icost_update.recommended_command('git'), 'icost update')
        self.assertEqual(icost_update.recommended_command('unknown'),
                         'curl -fsSL https://raw.githubusercontent.com/Uiye4096/icost-cli/main/scripts/install.sh | bash')

    def test_version_comparison(self):
        for latest, current, expected in (('1.1.0', '1.0.8', True), ('1.0.8', '1.0.8', False),
                                          ('1.0.7', '1.0.8', False), ('1.0.10', '1.0.8', True),
                                          ('v1.1.0', '1.0.8', True), ('1.1', '1.1.0', False),
                                          ('2.0', '1.9.9', True), ('1.0.8.1', '1.0.8', True)):
            with self.subTest(latest=latest, current=current):
                self.assertEqual(icost_update.is_newer(latest, current), expected)
        self.assertEqual(icost_update.normalize_version('v1.2.3'), '1.2.3')
        for bad in ('nightly', '', 'v', '1.2.3-beta', None):
            with self.assertRaises(icost.IcostError):
                icost_update.normalize_version(bad)

    def test_current_version_reads_package_json(self):
        root = make_root(self.root / 'pkg', version='1.2.3')
        self.assertEqual(icost_update.current_version(root), '1.2.3')
        (root / 'package.json').write_text('{}', encoding='utf-8')
        with self.assertRaises(icost.IcostError) as error:
            icost_update.current_version(root)
        self.assertEqual(error.exception.code, 'VERSION_UNAVAILABLE')


class CheckForUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cache_env = patch.dict(os.environ, {
            'ICOST_UPDATE_CACHE_PATH': str(self.root / 'update-check.json')})
        self.cache_env.start()
        self.addCleanup(self.cache_env.stop)

    def tearDown(self):
        self.temp.cleanup()

    def test_check_reports_available_update_for_git_install(self):
        base = make_root(self.root / 'git', version='1.0.8', method='git')
        seen = []
        result = icost_update.check_for_update(base, urlopen=api_opener('v1.1.0', seen=seen))
        self.assertEqual(len(seen), 1)
        request, timeout = seen[0]
        self.assertEqual(request.full_url, 'https://api.github.com/repos/Uiye4096/icost-cli/releases/latest')
        self.assertEqual(request.get_header('Accept'), 'application/vnd.github+json')
        self.assertEqual(request.get_header('User-agent'),
                         f'icost-cli/{icost_update.current_version()}')
        self.assertEqual(timeout, icost_update.CHECK_TIMEOUT)
        self.assertEqual(result['currentVersion'], '1.0.8')
        self.assertEqual(result['latestVersion'], '1.1.0')
        self.assertEqual(result['latestTag'], 'v1.1.0')
        self.assertTrue(result['updateAvailable'])
        self.assertEqual(result['installMethod'], 'git')
        self.assertEqual(result['releaseUrl'], 'https://github.com/Uiye4096/icost-cli/releases/tag/v1.1.0')
        self.assertEqual(result['recommendedCommand'], 'icost update')
        self.assertEqual(result['releaseSource'], 'api')
        self.assertIn('checkedAt', result)
        for key in ('currentVersion', 'latestVersion', 'updateAvailable', 'installMethod',
                    'releaseUrl', 'recommendedCommand'):
            self.assertIn(key, result)

    def test_check_homebrew_up_to_date(self):
        base = make_root(self.root / 'brew', version='1.1.0', method='homebrew')
        result = icost_update.check_for_update(base, urlopen=api_opener('v1.1.0'))
        self.assertFalse(result['updateAvailable'])
        self.assertEqual(result['installMethod'], 'homebrew')
        self.assertEqual(result['recommendedCommand'], 'brew update && brew upgrade Uiye4096/tap/icost-cli')
        self.assertIn('up to date', icost_update.update_advice(result))

    def test_check_unknown_method_still_returns_structured_check(self):
        base = make_root(self.root / 'plain', version='1.0.8', method='unknown')
        result = icost_update.check_for_update(base, urlopen=api_opener('v1.2.0'))
        self.assertEqual(result['installMethod'], 'unknown')
        self.assertTrue(result['updateAvailable'])
        self.assertIn('install.sh', result['recommendedCommand'])
        advice = icost_update.update_advice(result)
        self.assertIn('1.0.8 -> 1.2.0', advice)
        self.assertIn('install.sh', advice)

    def test_check_rejects_draft_prelease_bad_tag_and_bad_payload(self):
        base = make_root(self.root / 'bad', version='1.0.8', method='git')
        for opener in (api_opener('v1.1.0', draft=True), api_opener('v1.1.0', prerelease=True),
                       api_opener('nightly'), lambda request, timeout=None: FakeResponse(['not', 'a', 'dict']),
                       lambda request, timeout=None: FakeResponse({'html_url': 'x'})):
            with self.subTest():
                with self.assertRaises(icost.IcostError) as error:
                    icost_update.check_for_update(base, urlopen=opener)
                self.assertEqual(error.exception.code, 'UPDATE_CHECK_FAILED')

    def test_network_and_http_errors_raise_update_check_failed(self):
        base = make_root(self.root / 'net', version='1.0.8', method='git')

        def refuse(request, timeout=None):
            raise urllib.error.URLError('offline')

        with patch.object(icost_update, '_fetch_web_latest',
                          side_effect=icost.IcostError('UPDATE_CHECK_FAILED', 'web also offline')) as web:
            with self.assertRaises(icost.IcostError) as error:
                icost_update.check_for_update(base, urlopen=refuse)
        web.assert_called_once()
        self.assertEqual(error.exception.code, 'UPDATE_CHECK_FAILED')
        self.assertIn('Could not check GitHub Releases', str(error.exception))
        self.assertIn('web fallback failed', str(error.exception))

        fallback = {'tag': 'v1.1.0', 'version': '1.1.0',
                    'url': 'https://github.com/Uiye4096/icost-cli/releases/tag/v1.1.0',
                    'publishedAt': None, 'source': 'web-redirect'}
        with patch.object(icost_update, '_fetch_web_latest', return_value=dict(fallback)) as web:
            result = icost_update.check_for_update(base, urlopen=refuse)
        web.assert_called_once()
        self.assertEqual((result['latestVersion'], result['releaseSource']), ('1.1.0', 'web-redirect'))

        def not_found(request, timeout=None):
            raise urllib.error.HTTPError(icost_update.RELEASES_API, 404, 'Not Found', {}, None)

        with self.assertRaises(icost.IcostError) as error:
            icost_update.check_for_update(base, urlopen=not_found)
        self.assertEqual(error.exception.code, 'UPDATE_CHECK_FAILED')
        self.assertIn('HTTP 404', str(error.exception))

    def test_transient_connection_reset_is_retried(self):
        base = make_root(self.root / 'flaky', version='1.0.8', method='git')
        calls = []

        def flaky(request, timeout=None):
            calls.append(request)
            if len(calls) == 1:
                raise ConnectionResetError(54, 'Connection reset by peer')
            return FakeResponse({'tag_name': 'v1.1.0', 'html_url': 'https://example.invalid/rel',
                                 'published_at': None, 'draft': False, 'prerelease': False})

        with patch.object(icost_update, 'OPEN_RETRY_DELAY', 0):
            result = icost_update.check_for_update(base, urlopen=flaky)
        self.assertEqual(len(calls), 2)
        self.assertEqual((result['latestVersion'], result['releaseSource']), ('1.1.0', 'api'))
        self.assertTrue(result['updateAvailable'])

    def test_rate_limited_api_falls_back_to_web_redirect(self):
        base = make_root(self.root / 'rate', version='1.0.8', method='git')

        def forbidden(request, timeout=None):
            raise urllib.error.HTTPError(icost_update.RELEASES_API, 403, 'Forbidden', {}, None)

        fallback = {'tag': 'v1.1.0', 'version': '1.1.0',
                    'url': 'https://github.com/Uiye4096/icost-cli/releases/tag/v1.1.0',
                    'publishedAt': None, 'source': 'web-redirect'}
        with patch.object(icost_update, '_fetch_web_latest', return_value=dict(fallback)) as web:
            result = icost_update.check_for_update(base, urlopen=forbidden)
        web.assert_called_once()
        self.assertEqual(result['latestVersion'], '1.1.0')
        self.assertTrue(result['updateAvailable'])
        self.assertEqual(result['releaseSource'], 'web-redirect')
        self.assertEqual(result['releaseUrl'], fallback['url'])

        with patch.object(icost_update, '_fetch_web_latest', side_effect=icost.IcostError('UPDATE_CHECK_FAILED', 'no redirect')) as web2:
            with self.assertRaises(icost.IcostError) as error:
                icost_update.check_for_update(base, urlopen=forbidden)
        web2.assert_called_once()
        self.assertIn('HTTP 403', str(error.exception))
        self.assertIn('web fallback failed', str(error.exception))

    def test_web_fallback_parses_redirect_location(self):
        def fake_build_opener(handler):
            class Opener:
                def open(self, request, timeout=None):
                    raise urllib.error.HTTPError(icost_update.WEB_LATEST_URL, 302, 'Found',
                                                 {'Location': 'https://github.com/Uiye4096/icost-cli/releases/tag/v1.1.0'}, None)
            return Opener()

        with patch('icost_update.urllib.request.build_opener', side_effect=fake_build_opener):
            result = icost_update._fetch_web_latest()
        self.assertEqual(result['tag'], 'v1.1.0')
        self.assertEqual(result['version'], '1.1.0')
        self.assertEqual(result['source'], 'web-redirect')
        self.assertEqual(result['url'], 'https://github.com/Uiye4096/icost-cli/releases/tag/v1.1.0')

    def test_web_fallback_rejects_missing_tag(self):
        class NoLocationResponse(FakeResponse):
            headers = {}

            def geturl(self):
                return icost_update.WEB_LATEST_URL

        def fake_build_opener(handler):
            class Opener:
                def open(self, request, timeout=None):
                    return NoLocationResponse('')
            return Opener()

        with patch('icost_update.urllib.request.build_opener', side_effect=fake_build_opener):
            with self.assertRaises(icost.IcostError) as error:
                icost_update._fetch_web_latest()
        self.assertEqual(error.exception.code, 'UPDATE_CHECK_FAILED')


class UpdateRunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cache_env = patch.dict(os.environ, {
            'ICOST_UPDATE_CACHE_PATH': str(self.root / 'update-check.json')})
        self.cache_env.start()
        self.addCleanup(self.cache_env.stop)

    def tearDown(self):
        self.temp.cleanup()

    def test_check_only_never_installs(self):
        base = make_root(self.root / 'git', version='1.0.8', method='git')
        with patch.object(icost_update, '_exec', side_effect=AssertionError('no commands in --check')):
            result = icost_update.update(base, check_only=True, urlopen=api_opener('v1.1.0'))
        self.assertTrue(result['updateAvailable'])
        self.assertNotIn('updated', result)
        self.assertNotIn('steps', result)

    def test_already_latest_runs_no_commands(self):
        base = make_root(self.root / 'brew', version='1.1.0', method='homebrew')
        with patch.object(icost_update, '_exec', side_effect=AssertionError('already latest')):
            result = icost_update.update(base, urlopen=api_opener('v1.1.0'))
        self.assertTrue(result['alreadyLatest'])
        self.assertFalse(result['updated'])
        self.assertEqual(result['steps'], [])

    def test_homebrew_update_runs_brew_update_and_upgrade(self):
        base = make_root(self.root / 'brew', version='1.0.8', method='homebrew')
        runner = MockRunner()
        with patch.object(icost_update, 'check_for_update', return_value=info_for(base, 'homebrew')), \
             patch.object(icost_update, '_exec', side_effect=runner):
            result = icost_update.update(base)
        self.assertEqual([call['command'] for call in runner.calls],
                         [['brew', 'update'], ['brew', 'upgrade', 'Uiye4096/tap/icost-cli']])
        self.assertTrue(result['updated'])
        self.assertFalse(result['alreadyLatest'])
        self.assertEqual(result['steps'], ['brew update', 'brew upgrade Uiye4096/tap/icost-cli'])
        self.assertEqual(result['updatedVersion'], '1.0.8')  # mocked package.json is unchanged

    def test_homebrew_failure_reports_command_and_output(self):
        base = make_root(self.root / 'brewfail', version='1.0.8', method='homebrew')
        runner = MockRunner({('brew', 'upgrade', 'Uiye4096/tap/icost-cli'): subprocess.CompletedProcess(
            ['brew', 'upgrade', 'Uiye4096/tap/icost-cli'], 1, '', 'Error: boom')})
        with patch.object(icost_update, 'check_for_update', return_value=info_for(base, 'homebrew')), \
             patch.object(icost_update, '_exec', side_effect=runner):
            with self.assertRaises(icost.IcostError) as error:
                icost_update.update(base)
        self.assertEqual(error.exception.code, 'UPDATE_FAILED')
        self.assertIn('brew upgrade Uiye4096/tap/icost-cli', str(error.exception))
        self.assertIn('exit 1', str(error.exception))
        self.assertIn('boom', str(error.exception))

    def test_git_update_runs_documented_sequence(self):
        base = make_root(self.root / 'git', version='1.0.8', method='git')
        native = base / icost_update.REALM_NATIVE_REL
        native.parent.mkdir(parents=True)
        native.write_bytes(b'stub')
        runner = MockRunner()
        with patch.object(icost_update, 'check_for_update', return_value=info_for(base, 'git')), \
             patch.object(icost_update, '_exec', side_effect=runner):
            result = icost_update.update(base)
        commands = [call['command'] for call in runner.calls]
        self.assertEqual(commands, [
            ['git', '-C', str(base), 'fetch', '--tags', 'origin'],
            ['git', '-C', str(base), 'status', '--porcelain'],
            ['git', '-C', str(base), 'symbolic-ref', '--quiet', '--short', 'HEAD'],
            ['git', '-C', str(base), 'pull', '--ff-only', 'origin', 'main'],
            ['npm', 'install', '--omit=dev', '--no-audit', '--no-fund'],
            ['./scripts/install-writer.sh', '--tag', 'v1.1.0'],
        ])
        npm_call = runner.calls[4]
        self.assertEqual(npm_call['cwd'], str(base))
        self.assertEqual(npm_call['env'].get('REALM_DISABLE_ANALYTICS'), '1')
        writer_call = runner.calls[5]
        self.assertEqual(writer_call['cwd'], str(base))
        self.assertTrue(result['updated'])
        self.assertEqual(result['steps'], [
            'git fetch --tags origin',
            'git pull --ff-only origin main',
            'REALM_DISABLE_ANALYTICS=1 npm install --omit=dev --no-audit --no-fund',
            './scripts/install-writer.sh --tag v1.1.0',
        ])

    def test_git_update_returns_detached_head_to_main(self):
        base = make_root(self.root / 'detached', version='1.0.8', method='git')
        native = base / icost_update.REALM_NATIVE_REL
        native.parent.mkdir(parents=True)
        native.write_bytes(b'stub')
        detached = subprocess.CompletedProcess([], 1, '', 'fatal: not on a branch')
        runner = MockRunner({('git', '-C', str(base), 'symbolic-ref'): detached})
        with patch.object(icost_update, 'check_for_update', return_value=info_for(base, 'git')), \
             patch.object(icost_update, '_exec', side_effect=runner):
            result = icost_update.update(base)
        checkout = [call['command'] for call in runner.calls if 'checkout' in call['command']]
        self.assertEqual(checkout, [['git', '-C', str(base), 'checkout', 'main']])
        self.assertIn('git checkout main', result['steps'])
        pull_index = [call['command'] for call in runner.calls].index(['git', '-C', str(base), 'pull', '--ff-only', 'origin', 'main'])
        checkout_index = [call['command'] for call in runner.calls].index(['git', '-C', str(base), 'checkout', 'main'])
        self.assertLess(checkout_index, pull_index)

    def test_git_update_retries_missing_realm_native(self):
        base = make_root(self.root / 'gitretry', version='1.0.8', method='git')
        native = base / icost_update.REALM_NATIVE_REL
        runner = MockRunner()
        state = {'rebuilds': 0}

        def exec_with_native(command, *, cwd=None, env=None, timeout=None):
            result = runner(command, cwd=cwd, env=env, timeout=timeout)
            if list(command) == ['npm', 'rebuild', 'realm', '--foreground-scripts']:
                state['rebuilds'] += 1
                if state['rebuilds'] == 2:
                    native.parent.mkdir(parents=True, exist_ok=True)
                    native.write_bytes(b'stub')
            return result

        with patch.object(icost_update, 'check_for_update', return_value=info_for(base, 'git')), \
             patch.object(icost_update, '_exec', side_effect=exec_with_native), \
             patch.object(icost_update.time, 'sleep') as sleep:
            result = icost_update.update(base)
        self.assertEqual(state['rebuilds'], 2)
        self.assertTrue(native.is_file())
        rebuild_calls = [call for call in runner.calls if call['command'][:2] == ['npm', 'rebuild']]
        self.assertEqual(len(rebuild_calls), 2)
        self.assertEqual(rebuild_calls[0]['cwd'], str(base))
        self.assertEqual(rebuild_calls[0]['env'].get('REALM_DISABLE_ANALYTICS'), '1')
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(result['steps'][-2:], [
            'REALM_DISABLE_ANALYTICS=1 npm rebuild realm --foreground-scripts (attempt 2)',
            './scripts/install-writer.sh --tag v1.1.0',
        ])

    def test_git_update_fails_when_realm_native_stays_missing(self):
        base = make_root(self.root / 'gitmissing', version='1.0.8', method='git')
        runner = MockRunner()
        with patch.object(icost_update, 'check_for_update', return_value=info_for(base, 'git')), \
             patch.object(icost_update, '_exec', side_effect=runner), \
             patch.object(icost_update.time, 'sleep') as sleep:
            with self.assertRaises(icost.IcostError) as error:
                icost_update.update(base)
        self.assertEqual(error.exception.code, 'UPDATE_FAILED')
        self.assertIn('Realm native module', str(error.exception))
        rebuild_calls = [call for call in runner.calls if call['command'][:2] == ['npm', 'rebuild']]
        self.assertEqual(len(rebuild_calls), 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertFalse(any(call['command'][0] == './scripts/install-writer.sh' for call in runner.calls))

    def test_git_update_dirty_worktree_is_refused_before_pull(self):
        base = make_root(self.root / 'dirty', version='1.0.8', method='git')
        dirty = subprocess.CompletedProcess([], 0, ' M package.json\n', '')
        runner = MockRunner({('git', '-C', str(base), 'status'): dirty})
        with patch.object(icost_update, 'check_for_update', return_value=info_for(base, 'git')), \
             patch.object(icost_update, '_exec', side_effect=runner):
            with self.assertRaises(icost.IcostError) as error:
                icost_update.update(base)
        self.assertEqual(error.exception.code, 'GIT_WORKTREE_DIRTY')
        self.assertEqual([call['command'] for call in runner.calls], [
            ['git', '-C', str(base), 'fetch', '--tags', 'origin'],
            ['git', '-C', str(base), 'status', '--porcelain'],
        ])

    def test_unknown_install_method_with_update_available_is_refused(self):
        base = make_root(self.root / 'plain', version='1.0.8', method='unknown')
        with patch.object(icost_update, 'check_for_update', return_value=info_for(base, 'unknown')), \
             patch.object(icost_update, '_exec', side_effect=AssertionError('no commands')):
            with self.assertRaises(icost.IcostError) as error:
                icost_update.update(base)
        self.assertEqual(error.exception.code, 'UPDATE_METHOD_UNKNOWN')
        self.assertIn('install.sh', str(error.exception))

        with patch.object(icost_update, 'check_for_update', return_value=info_for(base, 'unknown', update_available=False)), \
             patch.object(icost_update, '_exec', side_effect=AssertionError('no commands')):
            result = icost_update.update(base)
        self.assertTrue(result['alreadyLatest'])
        self.assertFalse(result['updated'])

    def test_cli_update_check_returns_structured_json(self):
        info = info_for(self.root, 'git')
        with patch('icost_update.check_for_update', return_value=dict(info)) as check, \
             redirect_stdout(io.StringIO()) as out:
            code = icost.main(['update', '--check', '--json'], opener=lambda url: None,
                              directory=self.root / 'state')
        payload = json.loads(out.getvalue())
        self.assertEqual((code, payload['status'], payload['apiVersion']), (0, 'ok', 2))
        check.assert_called_once_with(icost_update.ROOT, urlopen=None)
        for key in ('currentVersion', 'latestVersion', 'updateAvailable', 'installMethod',
                    'releaseUrl', 'recommendedCommand'):
            self.assertEqual(payload[key], info[key])
            self.assertEqual(payload['data'][key], info[key])

    def test_cli_update_installs_and_reports_steps(self):
        result = dict(info_for(self.root, 'homebrew'), updated=True, alreadyLatest=False,
                      steps=['brew update', 'brew upgrade Uiye4096/tap/icost-cli'], updatedVersion='1.1.0')
        with patch('icost_update.update', return_value=result) as run, \
             redirect_stdout(io.StringIO()) as out:
            code = icost.main(['update', '--json'], opener=lambda url: None,
                              directory=self.root / 'state')
        payload = json.loads(out.getvalue())
        run.assert_called_once_with(check_only=False)
        self.assertEqual((code, payload['status'], payload['updated']), (0, 'ok', True))
        self.assertEqual(payload['steps'], result['steps'])
        self.assertEqual(payload['data']['updatedVersion'], '1.1.0')

    def test_cli_update_failure_uses_standard_error_envelope(self):
        def boom(**kwargs):
            raise icost.IcostError('UPDATE_METHOD_UNKNOWN', 'Could not detect how icost-cli is installed')

        with patch('icost_update.update', side_effect=boom), \
             redirect_stdout(io.StringIO()) as out:
            code = icost.main(['update', '--json'], opener=lambda url: None,
                              directory=self.root / 'state')
        payload = json.loads(out.getvalue())
        self.assertEqual((code, payload['status'], payload['code']), (1, 'error', 'UPDATE_METHOD_UNKNOWN'))

    def test_parse_update_and_doctor_flags(self):
        options = icost.parser().parse_args(['update', '--check'])
        self.assertEqual((options.command, options.check), ('update', True))
        options = icost.parser().parse_args(['update'])
        self.assertEqual((options.command, options.check), ('update', False))
        options = icost.parser().parse_args(['doctor'])
        self.assertFalse(options.check_update)
        options = icost.parser().parse_args(['doctor', '--check-update'])
        self.assertTrue(options.check_update)


if __name__ == '__main__':
    unittest.main()
