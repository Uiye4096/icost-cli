#!/usr/bin/env python3
"""Opt-in v0.2 live previews; never dispatches, never creates operation journals."""
from contextlib import redirect_stdout
import csv
import datetime as dt
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace

import accept_readonly
import icost
from icost_importer import COLUMNS
from icost_reader import IcostError, capture
from icost_requests import RECORD_TYPES, prepare, active_books


def verify(*, reader=None):
    baseline = accept_readonly.verify(reader=reader)
    source = capture if reader is None else reader
    catalog = source({'action': 'catalog'})
    accept_readonly.require(not catalog['meta']['sourceChangedAfterCapture'], 'Catalog changed after capture')
    context = catalog['data']
    books = [book for book in active_books(context['books']) if book['id'] != icost.TEST_ID]
    outcomes = {}
    choices = []
    attempts = []
    with tempfile.TemporaryDirectory(prefix='icost-v02-acceptance-') as directory:
        state = Path(directory) / 'no-journal'

        def blocked(url):
            attempts.append(True)
            raise IcostError('ACCEPTANCE_DISPATCH_BLOCKED', 'Live acceptance cannot open URLs')

        def run(arguments):
            accept_readonly.require('--confirm' not in arguments, 'Live acceptance cannot confirm')
            with redirect_stdout(io.StringIO()) as output:
                code = icost.main([*arguments, '--json'], reader=reader, opener=blocked, directory=state)
            result = json.loads(output.getvalue())
            accept_readonly.require(code == 0 and result['apiVersion'] == 2, 'Read-only v0.2 command failed')
            return result

        before = run(['records', 'list', '--book', icost.TEST_ID])['data']
        accounts = run(['accounts', 'list'])['data']['items']
        day = dt.datetime.now(icost.TIMEZONE).date().isoformat()
        for kind in RECORD_TYPES:
            selected = None
            for book in books:
                base = dict(book=book['id'], type=kind, amount='0.01', currency='CNY',
                            request_id='v02_readonly_' + kind, note='Read-only capability preview',
                            category=None, account=None, from_account=None, to_account=None,
                            date=day, time='08:30', no_count=False, no_budget=False)
                if kind == 'transfer':
                    candidates = [dict(from_account=a['id'], to_account=b['id']) for a in accounts for b in accounts
                                  if a['id'] != b['id'] and a['currency'] == b['currency'] == 'CNY']
                else:
                    candidates = [dict(category=c['id']) for c in context['categories']
                                  if c['bookId'] == book['id'] and c['type'] == RECORD_TYPES[kind]]
                for candidate in candidates:
                    options = SimpleNamespace(**{**base, **candidate})
                    try: prepare(options, context)
                    except IcostError: continue
                    selected = options
                    break
                if selected: break
            if selected is None:
                outcomes[kind] = {'status': 'unavailable', 'reason': 'No eligible real book/category or distinct CNY accounts; no data was created'}
                continue
            arguments = ['record', 'add', '--book', selected.book, '--type', kind, '--amount', '0.01',
                         '--request-id', selected.request_id, '--date', day, '--time', '08:30',
                         '--note', selected.note, '--dry-run']
            for flag, value in [('category', selected.category), ('from-account', selected.from_account), ('to-account', selected.to_account)]:
                if value: arguments.extend(['--' + flag, value])
            preview = run(arguments)
            accept_readonly.require(preview['status'] == 'dry-run' and preview['data']['openedUrl'] is False,
                                    'Capability preview attempted dispatch')
            accept_readonly.require(preview['data']['intent']['noCount'] is False and
                                    preview['data']['intent']['noBudget'] is False, 'Real-book defaults differ')
            outcomes[kind] = {'status': 'passed', 'mode': 'preview-only'}
            choices.append(selected)
        if choices:
            file = Path(directory) / 'private-preview.csv'
            with file.open('w', encoding='utf-8', newline='') as stream:
                writer = csv.DictWriter(stream, fieldnames=COLUMNS)
                writer.writeheader()
                for choice in choices:
                    writer.writerow({key: getattr(choice, key, '') or '' for key in COLUMNS})
            file.chmod(0o600)
            preview = run(['records', 'import', '--file', str(file), '--batch-id', 'readonly_v02', '--dry-run'])
            accept_readonly.require(preview['status'] == 'dry-run' and preview['data']['rowCount'] == len(choices), 'CSV preflight failed')
            outcomes['csvImport'] = {'status': 'passed', 'mode': 'preview-only', 'rows': len(choices)}
        else:
            outcomes['csvImport'] = {'status': 'unavailable', 'reason': 'No eligible real-book preview rows'}
        after = run(['records', 'list', '--book', icost.TEST_ID])['data']
        accept_readonly.require(after == before and not attempts and not state.exists(), 'Acceptance changed state or attempted dispatch')
    return {'apiVersion': 2, 'status': 'ok', 'data': {'baselineChecks': baseline['data']['checks'],
            'capabilities': outcomes, 'accountsQuery': 'passed', 'testBookUnchanged': True,
            'writeRequestsDispatched': 0, 'visualQaPerformed': False},
            'meta': {'completedAt': dt.datetime.now(dt.timezone.utc).isoformat(), 'cloudFreshness': 'unknown'}}


def main():
    if sys.argv[1:] not in ([], ['--json']):
        print('Usage: python3 src/accept_v02_readonly.py [--json]', file=sys.stderr)
        return 1
    try: result = verify()
    except Exception as error:
        result = {'apiVersion': 2, 'status': 'error', 'code': getattr(error, 'code', 'ACCEPTANCE_FAILED'), 'message': str(error)}
    print(json.dumps(result, ensure_ascii=False, indent=None if '--json' in sys.argv else 2))
    return 0 if result['status'] == 'ok' else 1


if __name__ == '__main__': sys.exit(main())
