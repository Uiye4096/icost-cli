"""Export a local, offline finance HTML from one verified disposable CLI snapshot."""
from __future__ import annotations
import argparse
import datetime as dt
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import re
import tempfile
from zoneinfo import ZoneInfo
from icost_currencies import CURRENCY_DIGITS
from icost_reader import capture, IcostError

ROOT = Path(__file__).resolve().parent.parent
UI = ROOT / 'prototype/finance'
TZ = ZoneInfo('Asia/Shanghai')
MAX_SAFE = 2**53 - 1
SPECIAL_GROUPS = {
    '报销': ['claimStatusType', 'claimId', 'isCustomClaim', 'realClaimPrice'],
    '退款': ['refundPrice', 'refundRelatedPkey', 'refundStatusType'],
    '手续费': ['feePrice', 'feeRelatedPkey'],
    '优惠': ['discountPrice', 'discountRelatedPkey'],
    '分期': ['totalInstallmentCount', 'currentInstallmentIndex', 'installmentPKey', 'originalInstallmentPKey', 'isOriginInstallment'],
    '组合或额外金额': ['combinationFlag', 'combinationRelatedPkey', 'extraPrice'],
    '转账上下文': ['transferType'],
    '资产调整': ['assetUpdateType'],
}


def nonzero(value):
    if value in (None, '', False, 0):
        return False
    try:
        return Decimal(str(value)) != 0
    except InvalidOperation:
        return True


def minor_units(raw, currency):
    """No rounding, unknown currencies and malformed amounts remain unavailable."""
    if currency not in CURRENCY_DIGITS or not isinstance(raw, str) or len(raw) > 100:
        return None
    if not re.fullmatch(r'-?\d+(?:\.\d+)?', raw):
        return None
    value = Decimal(raw)
    # Limit coefficient length before Decimal arithmetic to avoid context rounding.
    if len(value.as_tuple().digits) > 20:
        return None
    value *= 10 ** CURRENCY_DIGITS[currency]
    if value != value.to_integral_value() or abs(value) > MAX_SAFE:
        return None
    return int(value)


def prepare(response, start, end):
    data = response['data']
    if len(data['records']) != data['total']:
        raise IcostError('INCOMPLETE_EXPORT', 'Record count does not match snapshot total')
    records, totals = [], {}
    for original in data['records']:
        row = dict(original)
        row['date'] = dt.datetime.fromtimestamp(row['timestamp'] / 1000, TZ).date().isoformat()
        row['minor'] = minor_units(row['amount'], row['currency'])
        reasons = []
        if row['type'] == 3:
            reasons.append('转账')
        elif row['type'] not in (0, 1):
            reasons.append('未知类型')
        if row['noCount']:
            reasons.append('不计收支')
        context = row.get('financialContext', {})
        for label, keys in SPECIAL_GROUPS.items():
            if any(nonzero(context.get(key)) for key in keys):
                reasons.append(label)
        if row['minor'] is None:
            reasons.append('金额或币种待核对')
        elif row['minor'] < 0:
            reasons.append('负金额待核对')
        row['excludedReasons'] = reasons
        if not reasons:
            currency = row['currency']
            totals[currency] = totals.get(currency, 0) + row['minor']
            if totals[currency] > MAX_SAFE:
                raise IcostError('AMOUNT_RANGE', 'Aggregate exceeds exact browser integer range')
        records.append(row)
    months = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        months.append(f'{year:04d}-{month:02d}')
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    # end is exclusive; do not add an empty month if it falls on the first.
    if end.day == 1 and months[-1] == end.strftime('%Y-%m'):
        months.pop()
    meta = {key: value for key, value in response['meta'].items() if key != 'sourceSha256AtCapture'}
    return {**data, 'records': records, 'meta': meta, 'months': months,
            'range': {'from': start.isoformat(), 'toExclusive': end.isoformat(), 'timezone': str(TZ)},
            'currencyDigits': CURRENCY_DIGITS}


def build_html(payload):
    html = (UI / 'index.html').read_text()
    html = html.replace('财务 · Paseo 界面原型', '财务 · iCost 本地快照')
    for name in ['styles.css', 'motion.css']:
        html = html.replace(f'<link rel="stylesheet" href="{name}">', '<style>' + (UI / name).read_text() + '</style>')
    html = html.replace('<script src="app.js" defer></script>', '')
    serialized = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), allow_nan=False).replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
    return html.replace('</body>', '<style>' + (UI / 'live.css').read_text() + '</style>\n<script type="application/json" id="finance-data">' + serialized + '</script>\n<script>' + (UI / 'live.js').read_text() + '</script>\n</body>')


def capture_finance():
    """One fresh read, shared by the offline export and local refresh button."""
    today = dt.datetime.now(TZ).date()
    month_index = today.year * 12 + today.month - 1 - 11
    start = dt.date(month_index // 12, month_index % 12 + 1, 1)
    end = today + dt.timedelta(days=1)
    response = capture({'action': 'finance',
        'fromEpochMs': dt.datetime.combine(start, dt.time(), TZ).timestamp() * 1000,
        'toEpochMs': dt.datetime.combine(end, dt.time(), TZ).timestamp() * 1000})
    return prepare(response, start, end)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=Path.home() / 'Library/Application Support/icost-cli/finance/finance-live.html')
    args = parser.parse_args()
    payload = capture_finance()
    html = build_html(payload)
    output = args.output.expanduser().absolute()
    # Keep personal exports outside the source tree, including resolved symlink paths.
    if output.resolve().is_relative_to(ROOT):
        parser.error('真实数据 HTML 请保存到项目目录之外')
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=output.parent, delete=False) as stream:
            temp = Path(stream.name)
            os.chmod(temp, 0o600)
            stream.write(html)
        os.replace(temp, output)
    finally:
        if temp is not None and temp.exists():
            temp.unlink()
    print(json.dumps({'output': str(output), 'records': payload['total'], 'range': payload['range'],
                      'capturedAt': payload['meta']['capturedAt'],
                      'sourceChangedAfterCapture': payload['meta']['sourceChangedAfterCapture'],
                      'cloudFreshness': 'unknown'}, ensure_ascii=False))


if __name__ == '__main__':
    try:
        main()
    except IcostError as error:
        raise SystemExit(f'{error.code}: {error}') from error
