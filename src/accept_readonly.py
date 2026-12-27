#!/usr/bin/env python3
"""Opt-in live acceptance. Reads the existing test record; URL dispatch is blocked."""
from contextlib import redirect_stdout
import datetime as dt
import io
import json
from pathlib import Path
import sys
import tempfile
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import icost
from icost_reader import IcostError

EXPECTED_RECORD = '0E5A0000-0000-4000-8000-000000000401'


def require(condition, description):
    if not condition:
        raise IcostError('ACCEPTANCE_FAILED', description)


def verify(*, reader=None):
    checks = []
    attempted = []
    with tempfile.TemporaryDirectory(prefix='icost-acceptance-') as directory:
        state = Path(directory) / 'state-must-not-be-created'

        def block_dispatch(url):
            attempted.append(True)
            raise IcostError('ACCEPTANCE_DISPATCH_BLOCKED', 'Acceptance cannot open any URL')

        def run(*arguments):
            require('--confirm' not in arguments, 'Acceptance must never request confirmation')
            with redirect_stdout(io.StringIO()) as output:
                code = icost.main([*arguments, '--json'], reader=reader, opener=block_dispatch, directory=state)
            response = json.loads(output.getvalue())
            require(code == 0, f"Command failed: {arguments[0]} ({response.get('code', 'unknown')})")
            require(response.get('apiVersion') == 2, 'Unrecognized CLI contract version')
            require(response['meta']['cloudFreshness'] == 'unknown', 'Cloud freshness must remain unknown')
            require(response['meta']['sourceChangedAfterCapture'] is False, 'Source changed after capture')
            return response

        doctor = run('doctor')
        require(doctor['data']['realmReadable'] is True, 'Realm was not readable')
        require(doctor['data']['writePolicy']['realBooksAllowed'] is True and
                doctor['data']['writePolicy']['requiresConfirmation'] is True, 'Explicit-confirmation policy changed')
        checks.append('doctor-and-write-policy')
        books = run('books', 'list')['data']['items']
        require(len([row for row in books if row['id'] == icost.TEST_ID and row['title'] == icost.TEST_NAME]) == 1,
                'Expected one matching test book')
        categories = run('categories', 'list', '--book', icost.TEST_ID)['data']['items']
        require(len([row for row in categories if row['id'] == icost.TEST_ID + '0software' and row['type'] == 0]) == 1,
                'Known test category missing or ambiguous')
        checks.append('known-book-and-category')
        before = run('records', 'list', '--book', icost.TEST_ID, '--limit', '20')
        require(before['data']['total'] == 1 and len(before['data']['items']) == 1, 'Test book must still contain one record')
        row = before['data']['items'][0]
        require(row['id'] == EXPECTED_RECORD and row['amount'] == '0.01' and row['currency'] == 'CNY',
                'Known test record identity or money differs')
        require(row['accountId'] is None and row.get('fromAccountId') in (None, '') and
                row.get('toAccountId') in (None, '') and row['noCount'] is True and row['noBudget'] is True,
                'Known test record accounts or flags differ')
        require(row['type'] == 0 and row['status'] == 0 and row['bookId'] == icost.TEST_ID and
                row['categoryId'] == icost.TEST_ID + '0software', 'Known test record direction or associations differ')
        require(before['meta']['recordTimestampUnit'] == 'unix-milliseconds', 'Unexpected timestamp unit')
        day = dt.datetime.fromtimestamp(row['timestamp'] / 1000, ZoneInfo('Asia/Shanghai')).date()
        inside = run('records', 'list', '--book', icost.TEST_ID,
                     '--from', day.isoformat(), '--to', (day + dt.timedelta(days=1)).isoformat())
        outside = run('records', 'list', '--book', icost.TEST_ID, '--to', day.isoformat())
        require(inside['data']['total'] == 1 and outside['data']['total'] == 0, 'Local-date half-open filtering failed')
        page = run('records', 'list', '--book', icost.TEST_ID, '--limit', '1', '--offset', '1')
        require(page['data']['items'] == [] and page['data']['total'] == 1, 'Pagination failed')
        checks.extend(['existing-record', 'half-open-dates', 'pagination'])
        preview = run('record', 'add', '--book', icost.TEST_NAME, '--category', '应用软件',
                      '--amount', '0.01', '--request-id', 'readonly_acceptance_preview',
                      '--note', 'Read-only + # & / 中文', '--dry-run')
        require(preview['status'] == 'dry-run' and preview['data']['openedUrl'] is False, 'Expected a non-dispatching preview')
        url = preview['data']['url']
        parameters = parse_qs(urlsplit(url).query, keep_blank_values=True)
        require('Agent%20CLI%20' in url and '%2B' in url, 'URL encoding failed')
        require(parameters['account'] == [''] and parameters['book'] == [icost.TEST_NAME] and
                parameters['noCount'] == ['1'] and parameters['noBudget'] == ['1'], 'Preview scope or exclusions differ')
        checks.append('dry-run-and-url-encoding')
        after = run('records', 'list', '--book', icost.TEST_ID, '--limit', '20')
        require(after['data']['total'] == 1 and after['data']['items'] == before['data']['items'], 'Test book changed during acceptance')
        require(not attempted and not state.exists(), 'Acceptance attempted dispatch or created an operation journal')
        checks.extend(['test-book-unchanged', 'no-dispatch-or-journal'])
    return {'apiVersion': 2, 'status': 'ok', 'data': {'mode': 'read-only-and-dry-run',
            'checks': checks, 'writeRequestsDispatched': 0, 'testRecordCount': 1},
            'meta': {'appVersion': doctor['meta']['appVersion'], 'schemaVersion': doctor['meta']['schemaVersion'],
                     'completedAt': dt.datetime.now(dt.timezone.utc).isoformat(), 'cloudFreshness': 'unknown'}}


def main():
    if sys.argv[1:] not in ([], ['--json']):
        print('Usage: python3 src/accept_readonly.py [--json]', file=sys.stderr)
        return 1
    try:
        result = verify()
    except Exception as error:
        result = {'apiVersion': 2, 'status': 'error', 'code': getattr(error, 'code', 'ACCEPTANCE_FAILED'),
                  'message': str(error)}
    print(json.dumps(result, ensure_ascii=False, indent=None if '--json' in sys.argv else 2))
    return 0 if result['status'] == 'ok' else 1


if __name__ == '__main__':
    sys.exit(main())
