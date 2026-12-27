"""Read iCost through disposable, verified copies; never open the live Realm."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
APP_INFO = Path('/Applications/iCost.app/Contents/Info.plist')
LIVE_REALM = Path.home() / 'Library/Containers/com.gostraight.smallAccountBook/Data/Library/Application Support/default.realm'
SUPPORTED_APP = '4.7.0'  # baseline patch of the fully validated 4.7.x series
SUPPORTED_APP_SERIES = '4.7.x'
SUPPORTED_SCHEMA = 25101000101
ALLOW_UNTESTED_APP_ENV = 'ICOST_ALLOW_UNTESTED_APP_VERSION'
ISSUES_URL = 'https://github.com/Uiye4096/icost-cli/issues'
ISSUE_FEEDBACK_GUIDANCE = (
    'Please report your iCost version and the output of `icost doctor --json` at '
    f'{ISSUES_URL} so support can be added.'
)
TESTED_APP_VERSION = re.compile(r'4\.7(?:\.\d+)*')
RECOGNIZED_APP_VERSION = re.compile(r'\d+\.\d+(?:\.\d+)*')


class IcostError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def digest(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def is_tested_app_version(version: str) -> bool:
    """The 4.7.x patch series is the fully validated iCost line."""
    return bool(TESTED_APP_VERSION.fullmatch(version))


def untested_app_version_allowed() -> bool:
    return os.environ.get(ALLOW_UNTESTED_APP_ENV, '').strip() == '1'


def app_version(info_path: Path = APP_INFO, *, for_write: bool = False) -> str:
    try:
        with info_path.open('rb') as stream:
            version = plistlib.load(stream)['CFBundleShortVersionString']
    except (OSError, ValueError, KeyError, plistlib.InvalidFileException) as error:
        raise IcostError('APP_UNAVAILABLE', 'Cannot read iCost application version') from error
    if is_tested_app_version(version):
        return version
    if not RECOGNIZED_APP_VERSION.fullmatch(version):
        raise IcostError('APP_VERSION_UNSUPPORTED',
                         f'Validated series is {SUPPORTED_APP_SERIES}; found unrecognized version {version!r}. '
                         + ISSUE_FEEDBACK_GUIDANCE)
    if for_write and not untested_app_version_allowed():
        raise IcostError('APP_VERSION_UNSUPPORTED',
                         f'iCost {version} is outside the validated {SUPPORTED_APP_SERIES} series; '
                         f'write commands require {SUPPORTED_APP_SERIES} or {ALLOW_UNTESTED_APP_ENV}=1 '
                         f'(Realm schema {SUPPORTED_SCHEMA} is still enforced). ' + ISSUE_FEEDBACK_GUIDANCE)
    return version


def version_warnings(version: str, *, for_write: bool = False) -> list[str]:
    if is_tested_app_version(version):
        return []
    if for_write:
        return [f'iCost {version} is outside the validated {SUPPORTED_APP_SERIES} series; '
                f'writes allowed only because {ALLOW_UNTESTED_APP_ENV}=1 and the Realm schema '
                f'({SUPPORTED_SCHEMA}) matched. ' + ISSUE_FEEDBACK_GUIDANCE]
    return [f'iCost {version} is outside the validated {SUPPORTED_APP_SERIES} series; '
            f'read-only access allowed because the Realm schema ({SUPPORTED_SCHEMA}) matched. '
            + ISSUE_FEEDBACK_GUIDANCE]


def capture(request: dict, *, source: Path = LIVE_REALM,
            info_path: Path = APP_INFO, for_write: bool = False) -> dict:
    version = app_version(info_path, for_write=for_write)
    if source.is_symlink() or not source.is_file():
        raise IcostError('REALM_UNAVAILABLE', 'Live Realm is missing or is a symbolic link')
    node = shutil.which('node')
    if not node:
        raise IcostError('NODE_UNAVAILABLE', 'Node.js is required; install project dependencies first')
    captured_at = dt.datetime.now(dt.timezone.utc).isoformat()
    before = digest(source)
    with tempfile.TemporaryDirectory(prefix='icost-cli-') as directory:
        os.chmod(directory, 0o700)
        copy = Path(directory) / 'snapshot.realm'
        shutil.copyfile(source, copy)
        os.chmod(copy, 0o600)
        if before != digest(source) or before != digest(copy):
            raise IcostError('SNAPSHOT_CHANGED', 'Source changed during capture; no automatic retry')
        try:
            result = subprocess.run(
                [node, str(ROOT / 'src' / 'realm-reader.cjs'), str(copy)],
                input=json.dumps(request), capture_output=True, text=True, timeout=60,
            )
        except subprocess.TimeoutExpired as error:
            raise IcostError('READER_TIMEOUT', 'Temporary-copy reader timed out') from error
        if result.returncode:
            try:
                failure = json.loads(result.stderr)
                code, message = failure['code'], failure['message']
            except (ValueError, KeyError, TypeError):
                code, message = 'READER_FAILED', result.stderr.strip()[:600]
            raise IcostError(code, message)
        try:
            response = json.loads(result.stdout)
        except ValueError as error:
            raise IcostError('INVALID_READER_OUTPUT', 'Reader did not return valid JSON') from error
        if not isinstance(response, dict) or not isinstance(response.get('data'), dict):
            raise IcostError('INVALID_READER_OUTPUT', 'Reader response must contain an object data field')
        if response.get('schemaVersion') != SUPPORTED_SCHEMA:
            raise IcostError('SCHEMA_UNSUPPORTED',
                             f'Reader returned unvalidated schema {response.get("schemaVersion")!r}; '
                             f'expected {SUPPORTED_SCHEMA}. ' + ISSUE_FEEDBACK_GUIDANCE)
    changed_after = before != digest(source)
    response['meta'] = {
        'appVersion': version,
        'appVersionSeries': SUPPORTED_APP_SERIES,
        'appVersionTested': is_tested_app_version(version),
        'schemaVersion': response.pop('schemaVersion'),
        'capturedAt': captured_at,
        'sourceSha256AtCapture': before,
        'sourceChangedAfterCapture': changed_after,
        'cloudFreshness': 'unknown',
        'recordTimestampUnit': 'unix-milliseconds',
        'modifyTimestampUnit': 'unix-milliseconds',
        'snapshotMethod': 'hash-verified disposable copy, not an SDK-pinned live transaction',
    }
    warnings = version_warnings(version, for_write=for_write)
    if warnings:
        response['meta']['warnings'] = warnings
    return response


def capture_for_write(request: dict, *, source: Path = LIVE_REALM,
                      info_path: Path = APP_INFO) -> dict:
    """Capture for write commands; untested iCost versions need explicit opt-in."""
    return capture(request, source=source, info_path=info_path, for_write=True)
