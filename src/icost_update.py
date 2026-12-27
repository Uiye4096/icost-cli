"""Check for and install icost-cli updates from GitHub Releases.

`icost update --check` only queries
https://api.github.com/repos/Uiye4096/icost-cli/releases/latest and compares the
release tag with this checkout's package.json version.  `icost update` then
upgrades through the detected install channel:

  * homebrew  — path inside a Homebrew Cellar (e.g. /opt/homebrew/Cellar/icost-cli/):
                `brew update && brew upgrade Uiye4096/tap/icost-cli`
  * git       — an install.sh / `git clone` checkout containing `.git`:
                `git fetch --tags origin` -> clean-tree check ->
                `git pull --ff-only origin main` ->
                `REALM_DISABLE_ANALYTICS=1 npm install --omit=dev --no-audit --no-fund` ->
                `./scripts/install-writer.sh --tag <latest>`
  * unknown   — nothing is modified; the one-line installer command is suggested.

All network access happens only when this module is invoked explicitly
(`icost update` / `icost doctor --check-update`); plain `icost doctor` stays offline.
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import time
import urllib.error
import urllib.request

from icost_reader import IcostError

ROOT = Path(__file__).resolve().parent.parent
REPO = 'Uiye4096/icost-cli'
RELEASES_API = f'https://api.github.com/repos/{REPO}/releases/latest'
RELEASES_PAGE = f'https://github.com/{REPO}/releases'
WEB_LATEST_URL = f'https://github.com/{REPO}/releases/latest'
ISSUES_URL = f'https://github.com/{REPO}/issues'
HOMEBREW_FORMULA = 'Uiye4096/tap/icost-cli'
HOMEBREW_UPDATE_COMMAND = f'brew update && brew upgrade {HOMEBREW_FORMULA}'
INSTALL_SH_URL = f'https://raw.githubusercontent.com/{REPO}/main/scripts/install.sh'
INSTALL_SH_COMMAND = f'curl -fsSL {INSTALL_SH_URL} | bash'
CHECK_TIMEOUT = 15
OPEN_ATTEMPTS = 2
OPEN_RETRY_DELAY = 0.3
REALM_NATIVE_REL = Path('node_modules/realm/prebuilds/node/realm.node')
REALM_REBUILD_ATTEMPTS = 3
REALM_REBUILD_DELAY = 2.0
COMMAND_TIMEOUT = 900
VERSION_RE = re.compile(r'^v?(\d+(?:\.\d+)*)$')
OUTPUT_TAIL = 500


def normalize_version(value) -> str:
    if not isinstance(value, str):
        raise IcostError('UPDATE_CHECK_FAILED', 'Latest release tag is missing or not a string')
    match = VERSION_RE.fullmatch(value.strip())
    if not match:
        raise IcostError('UPDATE_CHECK_FAILED', f'Release tag is not a dotted numeric version: {value!r}')
    return match.group(1)


def version_key(value: str) -> tuple[int, ...]:
    return tuple(int(part) for part in normalize_version(value).split('.'))


def is_newer(latest: str, current: str) -> bool:
    left, right = version_key(latest), version_key(current)
    size = max(len(left), len(right))
    return left + (0,) * (size - len(left)) > right + (0,) * (size - len(right))


def current_version(root: Path | None = None) -> str:
    path = (root or ROOT) / 'package.json'
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
        version = payload['version']
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise IcostError('VERSION_UNAVAILABLE', f'Cannot read icost-cli version from {path}') from error
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        raise IcostError('VERSION_UNAVAILABLE', f'Invalid icost-cli version in {path}: {version!r}')
    return version


def detect_install_method(root: Path | None = None) -> str:
    resolved = (root or ROOT).resolve()
    parts = resolved.parts
    if 'Cellar' in parts and 'icost-cli' in parts:
        return 'homebrew'
    if (resolved / '.git').exists():
        return 'git'
    return 'unknown'


def recommended_command(method: str) -> str:
    if method == 'homebrew':
        return HOMEBREW_UPDATE_COMMAND
    if method == 'git':
        return 'icost update'
    return INSTALL_SH_COMMAND


def update_advice(info: dict) -> str:
    if info.get('updateAvailable'):
        command = info.get('recommendedCommand') or 'icost update'
        return (f"Update available: icost-cli {info['currentVersion']} -> {info['latestVersion']}. "
                f"Run `{command}` to upgrade. Release: {info['releaseUrl']}")
    return (f"icost-cli {info['currentVersion']} is up to date "
            f"(latest release: {info.get('latestTag') or 'v' + str(info['latestVersion'])}).")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _read_with_retry(opener, request, *, timeout: int):
    """Read one response, retrying once on transport-level connection resets/timeouts."""
    last_error = None
    for attempt in range(OPEN_ATTEMPTS):
        try:
            with opener(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            last_error = error
            if attempt + 1 < OPEN_ATTEMPTS:
                time.sleep(OPEN_RETRY_DELAY)
    raise last_error


def _fetch_web_latest(*, timeout: int = CHECK_TIMEOUT) -> dict:
    """Fallback when the unauthenticated GitHub API is rate limited (HTTP 403/429).

    The public /releases/latest page answers with a 302 to /releases/tag/<tag>,
    which GitHub does not subject to the 60/hour API limit.
    """
    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(WEB_LATEST_URL, headers={'User-Agent': 'icost-cli'})
    location = ''
    last_error = None
    for attempt in range(OPEN_ATTEMPTS):
        try:
            with opener.open(request, timeout=timeout) as response:
                location = response.headers.get('Location') or response.geturl()
            last_error = None
            break
        except urllib.error.HTTPError as error:
            if error.code in (301, 302, 303, 307, 308):
                location = error.headers.get('Location') or ''
                last_error = None
                break
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            last_error = error
            if attempt + 1 < OPEN_ATTEMPTS:
                time.sleep(OPEN_RETRY_DELAY)
    if last_error is not None:
        raise last_error
    match = re.search(r'/releases/tag/([^/?#]+)', location or '')
    if not match:
        raise IcostError('UPDATE_CHECK_FAILED', 'GitHub releases/latest redirect did not contain a release tag')
    tag = match.group(1)
    return {
        'tag': tag,
        'version': normalize_version(tag),
        'url': f'{RELEASES_PAGE}/tag/{tag}',
        'publishedAt': None,
        'source': 'web-redirect',
    }


def fetch_latest_release(*, urlopen=None, timeout: int = CHECK_TIMEOUT) -> dict:
    opener = urlopen or urllib.request.urlopen
    try:
        version = current_version()
    except IcostError:
        version = 'unknown'
    headers = {
        'Accept': 'application/vnd.github+json',
        'User-Agent': f'icost-cli/{version}',
        'X-GitHub-Api-Version': '2022-11-28',
    }
    token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
    if token and urlopen is None:
        headers['Authorization'] = f'Bearer {token.strip()}'
    request = urllib.request.Request(RELEASES_API, headers=headers)
    try:
        body = _read_with_retry(opener, request, timeout=timeout)
        if isinstance(body, bytes):
            body = body.decode('utf-8')
        payload = json.loads(body)
    except urllib.error.HTTPError as error:
        if error.code in (403, 429) or 500 <= error.code < 600:
            try:
                return _fetch_web_latest(timeout=timeout)
            except Exception as fallback_error:
                raise IcostError(
                    'UPDATE_CHECK_FAILED',
                    f'GitHub Releases API returned HTTP {error.code} and the web fallback failed '
                    f'({fallback_error}); retry later or visit {RELEASES_PAGE}') from error
        raise IcostError('UPDATE_CHECK_FAILED',
                         f'GitHub Releases API returned HTTP {error.code}; retry later or visit {RELEASES_PAGE}') from error
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
        # API connections can reset independently of github.com; the public
        # releases/latest redirect is a no-quota fallback for the same check.
        try:
            return _fetch_web_latest(timeout=timeout)
        except Exception as fallback_error:
            raise IcostError(
                'UPDATE_CHECK_FAILED',
                f'Could not check GitHub Releases ({error}); web fallback failed ({fallback_error}); '
                f'check network access or visit {RELEASES_PAGE}') from error
    if not isinstance(payload, dict) or not isinstance(payload.get('tag_name'), str):
        raise IcostError('UPDATE_CHECK_FAILED', 'GitHub Releases API returned an unexpected payload')
    if payload.get('draft') or payload.get('prerelease'):
        raise IcostError('UPDATE_CHECK_FAILED', 'Latest GitHub release is a draft or prerelease; refusing to auto-update')
    tag = payload['tag_name'].strip()
    latest = normalize_version(tag)
    html_url = payload.get('html_url')
    release_url = html_url if isinstance(html_url, str) and html_url else f'{RELEASES_PAGE}/tag/{tag}'
    published_at = payload.get('published_at')
    return {
        'tag': tag,
        'version': latest,
        'url': release_url,
        'publishedAt': published_at if isinstance(published_at, str) else None,
        'source': 'api',
    }


def check_for_update(root: Path | None = None, *, urlopen=None, timeout: int = CHECK_TIMEOUT) -> dict:
    base = root or ROOT
    version = current_version(base)
    method = detect_install_method(base)
    release = fetch_latest_release(urlopen=urlopen, timeout=timeout)
    return {
        'currentVersion': version,
        'latestVersion': release['version'],
        'latestTag': release['tag'],
        'updateAvailable': is_newer(release['version'], version),
        'installMethod': method,
        'installPath': str(base.resolve()),
        'releaseUrl': release['url'],
        'publishedAt': release['publishedAt'],
        'releaseSource': release.get('source'),
        'recommendedCommand': recommended_command(method),
        'checkedAt': dt.datetime.now(dt.timezone.utc).isoformat(),
    }


def _exec(command, *, cwd: Path | None = None, env: dict | None = None,
          timeout: float = COMMAND_TIMEOUT):
    try:
        return subprocess.run(command, cwd=str(cwd) if cwd else None, env=env,
                              capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as error:
        raise IcostError('UPDATE_FAILED', f'Required command not found: {command[0]}') from error
    except subprocess.TimeoutExpired as error:
        raise IcostError('UPDATE_FAILED', f'Command timed out after {timeout}s: {" ".join(command)}') from error
    except OSError as error:
        raise IcostError('UPDATE_FAILED', f'Could not run {" ".join(command)}: {error}') from error


def _run_ok(command, *, cwd: Path | None = None, env: dict | None = None,
            timeout: float = COMMAND_TIMEOUT):
    result = _exec(command, cwd=cwd, env=env, timeout=timeout)
    if result.returncode != 0:
        detail = '\n'.join(part.strip() for part in (result.stderr or '', result.stdout or '') if part and part.strip())
        detail = detail[-OUTPUT_TAIL:]
        raise IcostError('UPDATE_FAILED',
                         f'`{" ".join(command)}` failed (exit {result.returncode})'
                         + (f': {detail}' if detail else ''))
    return result


def _update_homebrew(steps: list[str], timeout: float) -> None:
    for command in (['brew', 'update'], ['brew', 'upgrade', HOMEBREW_FORMULA]):
        _run_ok(command, timeout=timeout)
        steps.append(' '.join(command))


def _ensure_realm_native(base: Path, *, env: dict, timeout: float, steps: list[str]) -> None:
    """prebuild-install downloads realm.node from GitHub Releases; retry transient failures."""
    native = base / REALM_NATIVE_REL
    if native.is_file():
        return
    for attempt in range(1, REALM_REBUILD_ATTEMPTS + 1):
        _exec(['npm', 'rebuild', 'realm', '--foreground-scripts'], cwd=base, env=env, timeout=timeout)
        steps.append(f'REALM_DISABLE_ANALYTICS=1 npm rebuild realm --foreground-scripts (attempt {attempt})')
        if native.is_file():
            return
        if attempt < REALM_REBUILD_ATTEMPTS:
            time.sleep(REALM_REBUILD_DELAY * attempt)
    raise IcostError(
        'UPDATE_FAILED',
        'Realm native module is missing after npm install; '
        'check network access to GitHub Releases and retry `icost update`')


def _update_git(base: Path, latest_tag: str, steps: list[str], timeout: float) -> None:
    _run_ok(['git', '-C', str(base), 'fetch', '--tags', 'origin'], timeout=timeout)
    steps.append('git fetch --tags origin')
    status = _exec(['git', '-C', str(base), 'status', '--porcelain'], timeout=timeout)
    if status.returncode != 0:
        detail = ((status.stderr or '') + (status.stdout or '')).strip()[-OUTPUT_TAIL:]
        raise IcostError('UPDATE_FAILED', f'`git status --porcelain` failed (exit {status.returncode}): {detail}')
    if status.stdout.strip():
        raise IcostError('GIT_WORKTREE_DIRTY',
                         'Working tree has uncommitted changes; commit or stash them before running `icost update`')
    branch = _exec(['git', '-C', str(base), 'symbolic-ref', '--quiet', '--short', 'HEAD'], timeout=timeout)
    if branch.returncode != 0:
        # install.sh checks out a release tag (detached HEAD); return to main before pulling.
        checkout = _exec(['git', '-C', str(base), 'checkout', 'main'], timeout=timeout)
        if checkout.returncode == 0:
            steps.append('git checkout main')
        else:
            _run_ok(['git', '-C', str(base), 'checkout', '-B', 'main', 'origin/main'], timeout=timeout)
            steps.append('git checkout -B main origin/main')
    _run_ok(['git', '-C', str(base), 'pull', '--ff-only', 'origin', 'main'], timeout=timeout)
    steps.append('git pull --ff-only origin main')
    env = dict(os.environ)
    env['REALM_DISABLE_ANALYTICS'] = '1'
    _run_ok(['npm', 'install', '--omit=dev', '--no-audit', '--no-fund'], cwd=base, env=env, timeout=timeout)
    steps.append('REALM_DISABLE_ANALYTICS=1 npm install --omit=dev --no-audit --no-fund')
    if not (base / REALM_NATIVE_REL).is_file():
        _ensure_realm_native(base, env=env, timeout=timeout, steps=steps)
    _run_ok(['./scripts/install-writer.sh', '--tag', latest_tag], cwd=base, timeout=timeout)
    steps.append(f'./scripts/install-writer.sh --tag {latest_tag}')


def update(root: Path | None = None, *, check_only: bool = False, urlopen=None,
           timeout: float = COMMAND_TIMEOUT) -> dict:
    base = root or ROOT
    info = check_for_update(base, urlopen=urlopen)
    if check_only:
        return info
    result = dict(info)
    result.update({'updated': False, 'alreadyLatest': not info['updateAvailable'], 'steps': []})
    if not info['updateAvailable']:
        return result
    method = info['installMethod']
    steps = result['steps']
    if method == 'homebrew':
        _update_homebrew(steps, timeout)
    elif method == 'git':
        _update_git(base, info['latestTag'], steps, timeout)
    else:
        raise IcostError(
            'UPDATE_METHOD_UNKNOWN',
            'Could not detect how icost-cli is installed (expected a Homebrew Cellar path or a git checkout). '
            f'Reinstall with: {INSTALL_SH_COMMAND}')
    result['updated'] = True
    try:
        result['updatedVersion'] = current_version(base)
    except IcostError:
        result['updatedVersion'] = info['latestVersion']
    return result
