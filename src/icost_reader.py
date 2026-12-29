"""Read iCost through disposable, verified copies; never open the live Realm."""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
APP_INFO = Path('/Applications/iCost.app/Contents/Info.plist')
LIVE_REALM = Path.home() / 'Library/Containers/com.gostraight.smallAccountBook/Data/Library/Application Support/default.realm'
SUPPORTED_APP = '4.8.0'  # latest fully validated baseline of the 4.7.x / 4.8.x series
SUPPORTED_APP_SERIES = '4.7.x, 4.8.x'
SUPPORTED_SCHEMAS = (25101000101, 26081900101)  # iCost 4.7.x and 4.8.x share fileFormat 23
SUPPORTED_SCHEMA = SUPPORTED_SCHEMAS[-1]
ALLOW_UNTESTED_APP_ENV = 'ICOST_ALLOW_UNTESTED_APP_VERSION'
READER_ENGINE_ENV = 'ICOST_READER_ENGINE'
NATIVE_READER_PATH = ROOT / 'bin' / 'icost-realm-writer'
ISSUES_URL = 'https://github.com/Uiye4096/icost-cli/issues'
UPDATE_COMMAND = 'icost update'
HOMEBREW_UPGRADE_COMMAND = 'brew upgrade Uiye4096/tap/icost-cli'
UPDATE_HINT = f'Try `{UPDATE_COMMAND}` (or `{HOMEBREW_UPGRADE_COMMAND}`) first to upgrade to the latest version.'
ISSUE_FEEDBACK_GUIDANCE = (
    f'{UPDATE_HINT} If you are already on the latest version, please report your iCost version and '
    f'the output of `icost doctor --json` at {ISSUES_URL}.'
)
TESTED_APP_VERSION = re.compile(r'4\.(?:7|8)(?:\.\d+)*')
APP_SERIES = re.compile(r'(\d+\.\d+)(?:\.\d+)*')
RECOGNIZED_APP_VERSION = re.compile(r'\d+\.\d+(?:\.\d+)*')
SUPPORTED_SCHEMA_TEXT = ' or '.join(str(schema) for schema in SUPPORTED_SCHEMAS)


class IcostError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def digest(path: Path) -> str:
    import hashlib
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def is_tested_app_version(version: str) -> bool:
    """The iCost 4.7.x and 4.8.x series are the fully validated lines."""
    return bool(TESTED_APP_VERSION.fullmatch(version))


def is_supported_schema(schema) -> bool:
    return isinstance(schema, int) and not isinstance(schema, bool) and schema in SUPPORTED_SCHEMAS


def app_series(version: str) -> str | None:
    match = APP_SERIES.fullmatch(version)
    return f'{match.group(1)}.x' if match else None


def untested_app_version_allowed() -> bool:
    return os.environ.get(ALLOW_UNTESTED_APP_ENV, '').strip() == '1'


def app_version(info_path: Path = APP_INFO, *, for_write: bool = False) -> str:
    import plistlib
    try:
        with info_path.open('rb') as stream:
            version = plistlib.load(stream)['CFBundleShortVersionString']
    except (OSError, ValueError, KeyError, plistlib.InvalidFileException) as error:
        raise IcostError('APP_UNAVAILABLE', 'Cannot read iCost application version') from error
    if is_tested_app_version(version):
        return version
    if not RECOGNIZED_APP_VERSION.fullmatch(version):
        raise IcostError('APP_VERSION_UNSUPPORTED',
                         f'Validated series are {SUPPORTED_APP_SERIES}; found unrecognized version {version!r}. '
                         + ISSUE_FEEDBACK_GUIDANCE)
    if for_write and not untested_app_version_allowed():
        raise IcostError('APP_VERSION_UNSUPPORTED',
                         f'iCost {version} is outside the validated {SUPPORTED_APP_SERIES} series; '
                         f'write commands require {SUPPORTED_APP_SERIES} or {ALLOW_UNTESTED_APP_ENV}=1 '
                         f'(Realm schema {SUPPORTED_SCHEMA_TEXT} is still enforced). ' + ISSUE_FEEDBACK_GUIDANCE)
    return version


def version_warnings(version: str, *, for_write: bool = False) -> list[str]:
    if is_tested_app_version(version):
        return []
    if for_write:
        return [f'iCost {version} is outside the validated {SUPPORTED_APP_SERIES} series; '
                f'writes allowed only because {ALLOW_UNTESTED_APP_ENV}=1 and the Realm schema '
                f'({SUPPORTED_SCHEMA_TEXT}) matched. ' + ISSUE_FEEDBACK_GUIDANCE]
    return [f'iCost {version} is outside the validated {SUPPORTED_APP_SERIES} series; '
            f'read-only access allowed because the Realm schema ({SUPPORTED_SCHEMA_TEXT}) matched. '
            + ISSUE_FEEDBACK_GUIDANCE]


def _native_reader_path() -> Path | None:
    override = os.environ.get('ICOST_REALM_WRITER', '').strip()
    candidate = Path(override) if override else NATIVE_READER_PATH
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return candidate
    return None


def _reader_command(copy: Path) -> tuple[list[str], bool]:
    """Select native Realm Core 13.22.0 reader when available, else Node helper.

    Returns (argv, using_native).
    """
    engine = os.environ.get(READER_ENGINE_ENV, 'auto').strip().lower()
    if engine not in ('', 'auto', 'native', 'node'):
        raise IcostError('INVALID_ARGUMENTS', f'{READER_ENGINE_ENV} must be auto, native, or node')
    if engine != 'node':
        native = _native_reader_path()
        if native is not None:
            return [str(native), 'query', str(copy)], True
        if engine == 'native':
            raise IcostError('WRITER_UNAVAILABLE',
                             f'Native Realm reader is missing: {NATIVE_READER_PATH}; build it with scripts/build_realm_writer.sh')
    node = shutil.which('node')
    if not node:
        raise IcostError('NODE_UNAVAILABLE', 'Node.js is required; install project dependencies first')
    return [node, str(ROOT / 'src' / 'realm-reader.cjs'), str(copy)], False


def capture(request: dict, *, source: Path = LIVE_REALM,
            info_path: Path = APP_INFO, for_write: bool = False) -> dict:
    version = app_version(info_path, for_write=for_write)
    if source.is_symlink() or not source.is_file():
        raise IcostError('REALM_UNAVAILABLE', 'Live Realm is missing or is a symbolic link')
    captured_at = dt.datetime.now(dt.timezone.utc).isoformat()
    before = digest(source)
    with tempfile.TemporaryDirectory(prefix='icost-cli-') as directory:
        os.chmod(directory, 0o700)
        copy = Path(directory) / 'snapshot.realm'
        shutil.copyfile(source, copy)
        os.chmod(copy, 0o600)
        if before != digest(source) or before != digest(copy):
            raise IcostError('SNAPSHOT_CHANGED', 'Source changed during capture; no automatic retry')
        command, using_native = _reader_command(copy)
        payload_text = json.dumps(request)
        try:
            result = subprocess.run(
                command, input=payload_text, capture_output=True, text=True, timeout=60,
            )
        except subprocess.TimeoutExpired as error:
            raise IcostError('READER_TIMEOUT', 'Temporary-copy reader timed out') from error
        # Graceful fallback if an older prebuilt binary lacks `query` or a synthetic copy is non-format-23.
        if using_native and result.returncode in (1, 2) and os.environ.get(READER_ENGINE_ENV, 'auto').strip().lower() in ('', 'auto'):
            combined = (result.stdout or '') + (result.stderr or '')
            if 'unknown command: query' in combined or 'unsupported Realm file format' in combined:
                node = shutil.which('node')
                if not node:
                    raise IcostError('NODE_UNAVAILABLE', 'Node.js is required; install project dependencies first')
                try:
                    result = subprocess.run(
                        [node, str(ROOT / 'src' / 'realm-reader.cjs'), str(copy)],
                        input=payload_text, capture_output=True, text=True, timeout=60,
                    )
                except subprocess.TimeoutExpired as error:
                    raise IcostError('READER_TIMEOUT', 'Temporary-copy reader timed out') from error
        if result.returncode:
            try:
                failure = json.loads(result.stderr)
                code, message = failure['code'], failure['message']
            except (ValueError, KeyError, TypeError):
                code, message = 'READER_FAILED', (result.stderr or result.stdout).strip()[:600]
            raise IcostError(code, message)
        try:
            response = json.loads(result.stdout)
        except ValueError as error:
            raise IcostError('INVALID_READER_OUTPUT', 'Reader did not return valid JSON') from error
        if not isinstance(response, dict) or not isinstance(response.get('data'), dict):
            raise IcostError('INVALID_READER_OUTPUT', 'Reader response must contain an object data field')
        if not is_supported_schema(response.get('schemaVersion')):
            raise IcostError('SCHEMA_UNSUPPORTED',
                             f'Reader returned unvalidated schema {response.get("schemaVersion")!r}; '
                             f'expected {SUPPORTED_SCHEMA_TEXT}. ' + ISSUE_FEEDBACK_GUIDANCE)
    changed_after = before != digest(source)
    response['meta'] = {
        'appVersion': version,
        'appVersionSeries': app_series(version),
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
