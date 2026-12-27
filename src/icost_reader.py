"""Read iCost through disposable, verified copies; never open the live Realm."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
APP_INFO = Path('/Applications/iCost.app/Contents/Info.plist')
LIVE_REALM = Path.home() / 'Library/Containers/com.gostraight.smallAccountBook/Data/Library/Application Support/default.realm'
SUPPORTED_APP = '4.7.0'
SUPPORTED_SCHEMA = 25101000101


class IcostError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def digest(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def app_version(info_path: Path = APP_INFO) -> str:
    try:
        with info_path.open('rb') as stream:
            version = plistlib.load(stream)['CFBundleShortVersionString']
    except (OSError, ValueError, KeyError, plistlib.InvalidFileException) as error:
        raise IcostError('APP_UNAVAILABLE', 'Cannot read iCost application version') from error
    if version != SUPPORTED_APP:
        raise IcostError('APP_VERSION_UNSUPPORTED', f'Validated version is {SUPPORTED_APP}; found {version}')
    return version


def capture(request: dict, *, source: Path = LIVE_REALM,
            info_path: Path = APP_INFO) -> dict:
    version = app_version(info_path)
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
            raise IcostError('SCHEMA_UNSUPPORTED', 'Reader returned an unvalidated schema')
    changed_after = before != digest(source)
    response['meta'] = {
        'appVersion': version,
        'schemaVersion': response.pop('schemaVersion'),
        'capturedAt': captured_at,
        'sourceSha256AtCapture': before,
        'sourceChangedAfterCapture': changed_after,
        'cloudFreshness': 'unknown',
        'recordTimestampUnit': 'unix-milliseconds',
        'modifyTimestampUnit': 'unix-milliseconds',
        'snapshotMethod': 'hash-verified disposable copy, not an SDK-pinned live transaction',
    }
    return response
