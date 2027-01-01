#!/usr/bin/env python3
"""Read snapshots, suggest accounts and prepare reviewed CSVs; never submit entries."""
from __future__ import annotations
import argparse
from collections import Counter, defaultdict
import csv
import datetime as dt
from decimal import Decimal, InvalidOperation, localcontext
import io
import json
import os
from pathlib import Path
import re
import sys
from types import SimpleNamespace

def _resolve_root():
    candidates = [Path(__file__).resolve().parents[3]]
    env_root = os.environ.get('ICOST_CLI_ROOT')
    if env_root:
        candidates.append(Path(env_root).expanduser())
    candidates.extend([Path.home() / 'Code/icost-cli', Path.home() / '.icost-cli'])
    for candidate in candidates:
        if (candidate / 'src' / 'icost_requests.py').is_file():
            return candidate
    return Path.home() / 'Code/icost-cli'


ROOT = _resolve_root()
SRC = ROOT / 'src'
sys.path.insert(0, str(SRC))
import icost_ledger
from icost_reader import IcostError, capture
from icost_requests import (TIMEZONE, RECORD_TYPES, active_books, is_default_book, resolve,
                            resolve_book_ref, same_book_id, select_account, prepare,
                            matching_record, record_matches_intent, request_id)
from export_finance import prepare as prepare_snapshot, capture_finance
from icost_importer import COLUMNS, MAX_ROWS, MAX_BYTES


def _state_dir():
    return Path(os.environ.get('ICOST_STATE_DIR', Path.home() / 'Library/Application Support/icost-cli'))


def _ledger():
    try:
        return icost_ledger.load(_state_dir())
    except IcostError:
        return {'version': icost_ledger.LEDGER_VERSION, 'requests': {}}


def _ledger_duplicate(intent, data):
    entry = icost_ledger.lookup(_ledger(), intent['requestId'])
    if not entry:
        return None
    row = next((r for r in data['records'] if r.get('id') == entry['recordId'] and r.get('status') in (0, 1)), None)
    if row is None:
        return None
    # Raises READBACK_MISMATCH when the recorded row no longer matches the intent.
    return record_matches_intent(row, intent)


def private_file(path, text):
    path = Path(path).expanduser()
    if path.resolve().is_relative_to(ROOT):
        raise ValueError('个人数据输出须在项目目录之外')
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Never overwrite a previously reviewed artifact or follow an existing link.
    with path.open('x', encoding='utf-8') as stream:
        os.chmod(path, 0o600)
        stream.write(text)


def snapshot_file(path):
    text = Path(path).expanduser().read_text(encoding='utf-8')
    if text.lstrip().startswith('<'):
        match = re.search(r'<script type="application/json" id="finance-data">(.*?)</script>', text, re.S)
        if not match:
            raise ValueError('不是支持的财务快照 HTML')
        text = match.group(1)
    value = json.loads(text)
    if len(value['records']) != value['total']:
        raise ValueError('快照记录数不完整')
    return value


def suggest(data, book, currency, kind='expense', category=None, merchant=None):
    selected = resolve_book_ref(active_books(data['books']), book)
    eligible = {}
    for account in data['accounts']:
        try:
            value = select_account(data, account['id'], currency, selected['id'])
            eligible[value['id']] = value
        except IcostError:
            continue
    reference = dt.datetime.fromisoformat(data['meta']['capturedAt']).astimezone(TIMEZONE).date()
    ledger_ids = {entry['recordId'] for entry in _ledger()['requests'].values()
                  if isinstance(entry, dict) and isinstance(entry.get('recordId'), str)}
    history = []
    for row in data['records']:
        date = dt.date.fromisoformat(row['date'])
        if (row['status'] in (0, 1) and row['type'] == RECORD_TYPES[kind] and
                same_book_id(row['bookId'], selected['id']) and row['currency'] == currency and
                0 <= (reference-date).days < 90 and
                not row.get('excludedReasons') and
                row.get('id') not in ledger_ids and
                not (row.get('remark') or '').startswith('icost-cli:')):
            history.append(row)
    recent = [r for r in history if (reference-dt.date.fromisoformat(r['date'])).days < 30]
    by_category = [r for r in history if r['categoryId'] == category] if category else []
    by_merchant = [r for r in history if merchant.casefold() in (r.get('remark') or '').casefold()] if merchant else []
    pools = [('merchant90', by_merchant), ('category90', by_category), ('recent30', recent), ('all90', history)]
    basis, sample = next(((label, rs) for label, rs in pools if len(rs) >= 3), ('all90', history))
    counts = Counter(r['accountId'] for r in sample if r['accountId'] in eligible)
    candidates = []
    for identity, n in counts.most_common(2):
        candidates.append({'id': identity, 'title': eligible[identity]['title'], 'support': n,
            'sampleTotal': len(sample), 'shareOfAllSamples': n / len(sample),
            'counts': {label: sum(r['accountId'] == identity for r in rs) for label, rs in pools}})
    return {'capturedAt': data['meta']['capturedAt'], 'sourceChangedAfterCapture': data['meta'].get('sourceChangedAfterCapture'),
            'bookId': selected['id'], 'currency': currency, 'type': kind, 'basis': basis,
            'samples90': len(history), 'sampleTotal': len(sample),
            'unavailableOrUnboundSamples': sum(r['accountId'] not in eligible for r in sample),
            'candidates': candidates, 'historyOnly': True,
            'note': '比例是样本频率，不是正确率；付款证据优先，候选不等于已授权选择。'}


def options(row, source):
    for key in ('type', 'book', 'amount', 'currency', 'date', 'time', 'note'):
        if not isinstance(row.get(key), str):
            raise ValueError(f'{key} 必须明确提供文本，不能猜测或使用浮点金额')
    if not row['date'] or not row['time']:
        raise ValueError('日期和分钟时间需要核实；缺失时先列为 review')
    identity = row.get('request_id')
    if not identity:
        external = row.get('sourceId')
        if not isinstance(external, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', external):
            raise ValueError('缺少可用来源交易号；请提供并持久保存 request_id')
        identity = 'fin_' + source + '_' + external
    request_id(identity)
    for key in ('no_count', 'no_budget'):
        if not isinstance(row.get(key, False), bool):
            raise ValueError(f'{key} 必须为布尔值')
    return SimpleNamespace(type=row['type'], book=row['book'], amount=row['amount'],
        currency=row['currency'], date=row['date'], time=row['time'], note=row['note'],
        category=row.get('category'), account=row.get('account'), from_account=row.get('from_account'),
        to_account=row.get('to_account'), request_id=identity,
        no_count=row.get('no_count', False), no_budget=row.get('no_budget', False))


def amount_equal(a, b):
    try:
        return Decimal(a) == Decimal(b)
    except (InvalidOperation, TypeError):
        return False


def review_import(data, document):
    source = document['source']
    if not isinstance(source, str) or not re.fullmatch(r'[a-z0-9]{1,12}', source):
        raise ValueError('source 为稳定来源账号命名空间，限 1–12 位小写字母或数字')
    incoming = document['rows']
    if not incoming or document.get('expectedRows') != len(incoming):
        raise ValueError('expectedRows 必须与全部交易行数一致，包含 exclude/review 行')
    source_rows = [row.get('sourceRow') for row in incoming]
    if any(type(n) is not int or n < 1 for n in source_rows) or len(source_rows) != len(set(source_rows)):
        raise ValueError('每个来源行号必须为唯一正整数')
    if data['meta'].get('sourceChangedAfterCapture'):
        raise ValueError('源文件在捕获后变化，不能用这份快照准备导入')
    report = []
    for row in incoming:
        item = {'sourceRow': row['sourceRow'], 'status': 'review'}
        disposition = row.get('disposition')
        if disposition in ('exclude', 'review'):
            if not row.get('reason'):
                raise ValueError('exclude/review 行必须说明理由')
            item.update(status=disposition, reason=row['reason'])
        elif disposition == 'include':
            try:
                opt = options(row, source)
                intent, _ = prepare(opt, data)
                item.update(intent=intent, csv={key: getattr(opt, key, '') for key in COLUMNS})
                for flag in ('no_count', 'no_budget'):
                    item['csv'][flag] = str(int(getattr(opt, flag)))
                if not data['range']['from'] <= intent['date'] < data['range']['toExclusive']:
                    item['reason'] = 'outside-snapshot-range'
                else:
                    marker = 'icost-cli:' + intent['requestId']
                    marked = [r for r in data['records'] if r['status'] in (0, 1) and
                              ((r.get('remark') or '') == marker or (r.get('remark') or '').startswith(marker+'\n'))]
                    match = matching_record({'records': marked}, intent) if marked else _ledger_duplicate(intent, data)
                    if match:
                        item.update(status='duplicate', reason='same-request-and-complete-intent', recordId=match['id'])
                    else:
                        similar = [r['id'] for r in data['records'] if r['status'] in (0, 1) and
                            r['type'] == RECORD_TYPES[intent['action']] and r['currency'] == intent['currency'] and
                            r['date'] == intent['date'] and amount_equal(r['amount'], intent['amount'])]
                        if similar:
                            item.update(reason='same-day-type-currency-amount', possibleRecordIds=similar)
                        else:
                            item.update(status='ready', reason='no-match-in-covered-snapshot')
            except (ValueError, IcostError) as error:
                item['reason'] = getattr(error, 'code', str(error))
        else:
            raise ValueError('每行需明确 disposition: include/exclude/review')
        report.append(item)
    by_id, by_amount = defaultdict(list), defaultdict(list)
    for item in report:
        if 'intent' not in item:
            continue
        intent = item['intent']
        by_id[intent['requestId']].append(item)
        by_amount[(intent['action'], intent['date'], intent['currency'], intent['amount'])].append(item)
    for group in by_id.values():
        if len(group) < 2:
            continue
        if any(i['intent'] != group[0]['intent'] for i in group[1:]):
            for item in group:
                item.update(status='review', reason='source-id-intent-conflict')
        elif group[0]['status'] == 'ready':
            for item in group[1:]:
                item.update(status='duplicate', reason='identical-source-row', duplicateOf=group[0]['sourceRow'])
    for group in by_amount.values():
        if len({i['intent']['requestId'] for i in group}) > 1:
            for item in group:
                if item['status'] == 'ready':
                    item.update(status='review', reason='possible-overlap-within-import')
    totals = defaultdict(lambda: Decimal(0))
    with localcontext() as context:
        context.prec = max(28, max((len(i['intent']['amount']) for i in report if i['status'] == 'ready'), default=0) + len(str(len(report))) + 2)
        for item in report:
            if item['status'] == 'ready':
                intent = item['intent']
                totals[(intent['currency'], intent['action'])] += Decimal(intent['amount'])
    return {'capturedAt': data['meta']['capturedAt'], 'range': data['range'],
        'counts': dict(Counter(i['status'] for i in report)), 'rows': report,
        'readyTotals': [{'currency': c, 'type': t, 'amount': str(v)} for (c,t),v in sorted(totals.items())],
        'canExport': not any(i['status'] == 'review' for i in report),
        'freshWritePreflightRequired': True, 'submitted': False}


def export_review(report, out):
    if not report['canExport']:
        raise ValueError('存在待核对行；先解决并重新 review，不生成可发送文件')
    rows = [item['csv'] for item in report['rows'] if item['status'] == 'ready']
    files = []
    for start in range(0, len(rows), MAX_ROWS):
        buffer = io.StringIO(newline='')
        writer = csv.DictWriter(buffer, fieldnames=COLUMNS)
        writer.writeheader();writer.writerows(rows[start:start+MAX_ROWS])
        text = buffer.getvalue()
        if len(text.encode('utf-8')) > MAX_BYTES:
            raise ValueError('分片超过 CLI 大小上限；减少备注或拆成更小批次后重审')
        files.append((Path(out)/f'part-{start//MAX_ROWS+1:03}.csv', text))
    if any(path.exists() for path, _ in files):
        raise ValueError('输出文件已存在；保留已确认文件，不覆盖')
    for path, text in files:
        private_file(path, text)
    return [str(path) for path, _ in files]


def table(args):
    path = Path(args.file).expanduser()
    if path.stat().st_size > 20*1024*1024:
        raise ValueError('账单超过 20 MiB，请先选择所需范围')
    numeric = []
    if path.suffix.lower() == '.xlsx':
        import openpyxl
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=False)
        try:
            if not args.sheet and len(workbook.sheetnames) != 1:
                return {'sheets': workbook.sheetnames, 'requiresSheet': True}
            sheet = workbook[args.sheet] if args.sheet else workbook.active
            raw = []
            for n, row in enumerate(sheet.iter_rows(min_row=args.header_row), args.header_row):
                values = []
                for cell in row:
                    value = cell.value
                    if cell.data_type == 'f':
                        raise ValueError('账单包含公式；请提供保存为值的账单，不能将公式当作金额')
                    if cell.data_type == 'n' and value is not None:
                        numeric.append(cell.coordinate)
                    values.append('' if value is None else value.isoformat(sep=' ') if isinstance(value, dt.datetime) else str(value))
                raw.append((n,values))
                if len(raw) > args.limit:break
        finally:
            workbook.close()
    else:
        with path.open(encoding=args.encoding, newline='') as stream:
            raw = []
            for n, row in enumerate(csv.reader(stream),1):
                if n < args.header_row:continue
                raw.append((n,row))
                if len(raw) > args.limit:break
    return {'rows': [{'sourceRow':n,'cells':row} for n,row in raw[:args.limit]],
            'truncated':len(raw)>args.limit,'numericCells':numeric,
            'note':'原表文本，未推断表头、交易状态或收支方向；Excel 数字交易号可能已丢失精度。'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    p=sub.add_parser('snapshot');p.add_argument('--output',required=True);p.add_argument('--from',dest='start');p.add_argument('--to',dest='end')
    p=sub.add_parser('suggest');p.add_argument('--snapshot',required=True);p.add_argument('--book',required=True);p.add_argument('--currency',required=True);p.add_argument('--type',choices=['expense','income'],default='expense');p.add_argument('--category');p.add_argument('--merchant')
    p=sub.add_parser('review');p.add_argument('--snapshot',required=True);p.add_argument('--input',required=True);p.add_argument('--output',required=True);p.add_argument('--csv-dir')
    p=sub.add_parser('table');p.add_argument('--file',required=True);p.add_argument('--encoding',default='utf-8-sig');p.add_argument('--header-row',type=int,default=1);p.add_argument('--sheet');p.add_argument('--limit',type=int,default=40)
    args=parser.parse_args()
    if args.command=='snapshot':
        if bool(args.start)!=bool(args.end):raise ValueError('--from 与 --to 需同时提供')
        if args.start:
            start,end=dt.date.fromisoformat(args.start),dt.date.fromisoformat(args.end)
            payload=capture({'action':'finance','fromEpochMs':dt.datetime.combine(start,dt.time(),TIMEZONE).timestamp()*1000,
                             'toEpochMs':dt.datetime.combine(end,dt.time(),TIMEZONE).timestamp()*1000})
            data=prepare_snapshot(payload,start,end)
        else:data=capture_finance()
        private_file(args.output,json.dumps(data,ensure_ascii=False,allow_nan=False))
        result={'output':args.output,'total':data['total'],'meta':data['meta'],'range':data['range']}
    elif args.command=='suggest':
        result=suggest(snapshot_file(args.snapshot),args.book,args.currency,args.type,args.category,args.merchant)
    elif args.command=='review':
        result=review_import(snapshot_file(args.snapshot),json.loads(Path(args.input).expanduser().read_text()))
        private_file(args.output,json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False))
        files=export_review(result,args.csv_dir) if args.csv_dir else []
        result={key:result[key] for key in ('capturedAt','counts','readyTotals','canExport','submitted')}
        result.update(report=args.output,csvFiles=files)
    else:
        if not 1<=args.limit<=10000 or args.header_row<1:raise ValueError('limit 为 1–10000，header-row 为正整数')
        result=table(args)
    print(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False))


if __name__=='__main__':
    try:main()
    except (ValueError, OSError, KeyError, IcostError, ImportError) as error:
        print(json.dumps({'error':str(error),'code':getattr(error,'code','HELPER_ERROR')},ensure_ascii=False),file=sys.stderr)
        raise SystemExit(1)
