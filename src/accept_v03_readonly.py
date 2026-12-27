#!/usr/bin/env python3
"""Opt-in live account/currency previews. No real opener, mutations or default journals."""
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
import accept_v02_readonly
import icost
from icost_currencies import CURRENCY_DIGITS
from icost_importer import COLUMNS
from icost_reader import IcostError, capture
from icost_requests import RECORD_TYPES, active_books, prepare


def verify(*, reader=None):
    baseline = accept_v02_readonly.verify(reader=reader)
    source = capture if reader is None else reader
    response = source({'action': 'catalog'})
    accept_readonly.require(not response['meta']['sourceChangedAfterCapture'], 'Catalog changed after capture')
    context = response['data']
    books = [b for b in active_books(context['books']) if b['id'] != icost.TEST_ID]
    accounts = [a for a in context['accounts'] if a['status'] == 1 and not a['archived'] and not a['hidden']]
    codes = sorted({a['currency'] for a in accounts if a['currency'] in CURRENCY_DIGITS})
    outcomes, choices, attempts = {}, [], []
    day = dt.datetime.now(icost.TIMEZONE).date().isoformat()
    with tempfile.TemporaryDirectory(prefix='icost-v03-acceptance-') as directory:
        state = Path(directory) / 'no-journal'

        def blocked(url):
            attempts.append(True)
            raise IcostError('ACCEPTANCE_DISPATCH_BLOCKED', 'Live acceptance cannot dispatch')

        def run(arguments):
            accept_readonly.require('--confirm' not in arguments, 'Live acceptance cannot confirm')
            with redirect_stdout(io.StringIO()) as output:
                code = icost.main([*arguments, '--json'], reader=source, opener=blocked, directory=state)
            result = json.loads(output.getvalue())
            accept_readonly.require(code == 0 and result['apiVersion'] == 2, 'v0.3 read-only command failed')
            accept_readonly.require(not result.get('meta', {}).get('sourceChangedAfterCapture'), 'Source changed after read')
            return result

        before = run(['records', 'list', '--book', icost.TEST_ID])['data']
        listed = run(['accounts', 'list'])['data']['items']
        accept_readonly.require({a['id'] for a in listed} == {a['id'] for a in accounts}, 'Account status projection differs')
        all_rows = run(['accounts', 'list', '--all'])['data']['items']
        accept_readonly.require(len(all_rows) == len(context['accounts']), 'All-account projection differs')
        accept_readonly.require(len(run(['currencies', 'list'])['data']['items']) == 106, 'Currency catalog differs')
        for code in codes:
            filtered = run(['accounts', 'list', '--currency', code])['data']['items']
            accept_readonly.require(len(filtered) == sum(a['currency'] == code for a in accounts), 'Currency-filtered account count differs')
            if filtered:
                shown = run(['accounts', 'show', filtered[0]['id']])['data']['item']
                accept_readonly.require(shown == filtered[0], 'Account show changed raw data')
            outcomes[code] = {}
            eligible = [a for a in accounts if a['currency'] == code and not a['noUsedToRecord']]
            for kind in RECORD_TYPES:
                selected = None
                for book in books:
                    if kind == 'transfer':
                        candidates = [dict(category=None, account=None, from_account=a['id'], to_account=b['id'])
                                      for a in eligible for b in eligible if a['id'] != b['id']]
                    else:
                        categories = [c for c in context['categories'] if c['bookId'] == book['id'] and c['type'] == RECORD_TYPES[kind]]
                        candidates = [dict(category=c['id'], account=a['id'], from_account=None, to_account=None)
                                      for c in categories for a in eligible]
                    for candidate in candidates:
                        options = SimpleNamespace(book=book['id'], type=kind, currency=code,
                                                  amount='1' if CURRENCY_DIGITS[code] == 0 else '0.' + '0' * (CURRENCY_DIGITS[code] - 1) + '1',
                                                  request_id=f'v03_readonly_{kind}_{code}', note='Read-only account/currency preview',
                                                  date=day, time='08:30', no_count=False, no_budget=False, **candidate)
                        try: prepare(options, context)
                        except IcostError: continue
                        selected = options
                        break
                    if selected: break
                if selected is None:
                    outcomes[code][kind] = 'unavailable: no unambiguous eligible same-currency account/category combination'
                    continue
                args = ['record', 'add', '--type', kind, '--book', selected.book, '--currency', code,
                        '--amount', selected.amount, '--request-id', selected.request_id, '--date', day,
                        '--time', selected.time, '--note', selected.note, '--dry-run']
                for key in ('category', 'account', 'from_account', 'to_account'):
                    if getattr(selected, key): args.extend(['--' + key.replace('_', '-'), getattr(selected, key)])
                preview = run(args)
                accept_readonly.require(preview['status'] == 'dry-run' and preview['data']['openedUrl'] is False,
                                        'Preview attempted dispatch')
                accept_readonly.require(preview['data']['intent']['currency'] == code, 'Preview changed currency')
                outcomes[code][kind] = 'passed: preview-only'
                choices.append(selected)
            page = run(['records', 'list', '--book', books[0]['id'], '--currency', code, '--limit', '20']) if books else None
            if page:
                accept_readonly.require(all(r['currency'] == code for r in page['data']['items']), 'Record currency filter differs')
        if choices:
            file = Path(directory) / 'private-multi-preview.csv'
            with file.open('w', encoding='utf-8', newline='') as stream:
                writer = csv.DictWriter(stream, fieldnames=COLUMNS)
                writer.writeheader()
                writer.writerows({key: getattr(row, key, '') or '' for key in COLUMNS} for row in choices)
            file.chmod(0o600)
            preview = run(['records', 'import', '--file', str(file), '--batch-id', 'readonly_v03', '--dry-run'])
            accept_readonly.require(preview['data']['rowCount'] == len(choices), 'Mixed-currency CSV row count differs')
        after = run(['records', 'list', '--book', icost.TEST_ID])['data']
        accept_readonly.require(after == before and not attempts and not state.exists(), 'Acceptance changed state or dispatched')
    return {'apiVersion': 2, 'status': 'ok', 'data': {'baseline': baseline['data'],
            'visibleAccountCount': len(accounts), 'currencies': codes, 'previews': outcomes,
            'mixedCurrencyCsvPreviewRows': len(choices), 'accountWritesImplemented': False,
            'testBookUnchanged': True, 'writeRequestsDispatched': 0, 'visualQaPerformed': False},
            'meta': {'completedAt': dt.datetime.now(dt.timezone.utc).isoformat(), 'cloudFreshness': 'unknown'}}


def main():
    if sys.argv[1:] not in ([], ['--json']):
        print('Usage: python3 src/accept_v03_readonly.py [--json]', file=sys.stderr)
        return 1
    try: result = verify()
    except Exception as error:
        result = {'apiVersion': 2, 'status': 'error', 'code': getattr(error, 'code', 'ACCEPTANCE_FAILED'), 'message': str(error)}
    print(json.dumps(result, ensure_ascii=False, indent=None if '--json' in sys.argv else 2))
    return 0 if result['status'] == 'ok' else 1


if __name__ == '__main__': sys.exit(main())
