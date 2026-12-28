import sys as _sys
from pathlib import Path as _Path

_REPO_ROOT = _Path(__file__).resolve().parent.parent
for _entry in (str(_REPO_ROOT / 'src'), str(_Path(__file__).resolve().parent)):
    if _entry not in _sys.path:
        _sys.path.insert(0, _entry)

import os as _os
_os.environ.setdefault('ICOST_NO_UPDATE_CHECK', '1')

import datetime as dt
import json
import re
import unittest
from export_finance import minor_units, prepare, build_html


def record(**kw):
    return dict({'id':'r1','bookId':'b1','categoryId':'c1','amount':'12.34','currency':'CNY',
        'type':0,'status':1,'remark':'<script>alert(1)</script>','accountId':None,
        'noCount':False,'timestamp':1793635200000,'financialContext':{}}, **kw)


def payload(records):
    return prepare({'data':{'records':records,'total':len(records),'books':[], 'categories':[], 'accounts':[]},
        'meta':{'capturedAt':'2026-11-03T01:00:00Z','sourceSha256AtCapture':'not-exported'}},
        dt.date(2025,12,1),dt.date(2026,11,4))


class ExportTests(unittest.TestCase):
    def test_exact_currency_units(self):
        for raw, currency, want in [('0.10','CNY',10),('1','JPY',1),('1.234','KWD',1234),
            ('1.234','CNY',None),('1.0','JPY',1),('1.2','JPY',None),
            ('','CNY',None),(None,'CNY',None),('NaN','CNY',None),('2','ZZZ',None),
            ('1e2','CNY',None),('9007199254740992','JPY',None),('-2.30','CNY',-230)]:
            self.assertEqual(minor_units(raw,currency),want)

    def test_special_records_remain_visible_but_not_aggregated(self):
        records=[record(), record(type=3), record(noCount=True), record(amount='-1'),
            record(financialContext={'refundPrice':'0.01'}),
            record(financialContext={'totalInstallmentCount':12}),
            record(financialContext={'rates':'{"CNY":1}', 'noBudget':True, 'isNotCountAsset':True}),
            record(currency=None), record(type=99)]
        result=payload(records)
        self.assertEqual(len(result['records']),9)
        self.assertEqual([i for i,r in enumerate(result['records']) if not r['excludedReasons']],[0,6])
        self.assertEqual(result['records'][0]['date'],'2026-11-03')
        self.assertEqual(result['months'],['2025-12']+[f'2026-{m:02}' for m in range(1,12)])

    def test_embedded_text_roundtrip_and_self_contained(self):
        value=payload([record()]);html=build_html(value)
        embedded=re.search(r'<script type="application/json" id="finance-data">(.*?)</script>',html,re.S).group(1)
        self.assertNotIn('<script>',embedded)
        self.assertEqual(json.loads(embedded)['records'][0]['remark'],'<script>alert(1)</script>')
        self.assertNotIn('sourceSha256AtCapture',embedded)
        self.assertNotIn('src="app.js"',html)
        self.assertNotIn('href="styles.css"',html)

    def test_incomplete_and_unsafe_aggregates_fail(self):
        from icost_reader import IcostError
        with self.assertRaises(IcostError):
            payload([record(currency='JPY',amount='9007199254740991'),record(currency='JPY',amount='1')])


if __name__=='__main__':unittest.main()
