import copy
import csv
import datetime as dt
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

HERE=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('finance_helper', HERE/'scripts/finance_helper.py')
h=importlib.util.module_from_spec(spec);spec.loader.exec_module(h)
import icost_ledger

os.environ.setdefault('ICOST_REQUEST_LEDGER_PATH',
                      str(Path(tempfile.gettempdir()) / f'icost-skill-test-{os.getpid()}-missing-ledger.json'))


def fixture(records=None):
    accounts=[{'id':str(i),'title':'账户'+str(i),'status':1,'archived':False,'hidden':False,
               'noUsedToRecord':False,'currency':'CNY','preferBookKey':None} for i in range(1,4)]
    records=records or []
    return {'books':[{'id':'b','title':'日常','status':0,'archived':False}], 'accounts':accounts,
            'categories':[{'id':'c','bookId':'b','title':'餐饮','type':0,'status':0,'archived':False,'deleted':False}],
            'records':records,'total':len(records),'meta':{'capturedAt':'2026-11-05T08:00:00+00:00','sourceChangedAfterCapture':False},
            'range':{'from':'2026-01-01','toExclusive':'2026-11-06','timezone':'Asia/Shanghai'}}


def transaction(identity='r', **kwargs):
    date=dt.datetime(2026,11,1,12,30,tzinfo=h.TIMEZONE)
    return dict({'id':identity,'bookId':'b','categoryId':'c','accountId':'1','fromAccountId':None,'toAccountId':None,
                 'amount':'30.00','currency':'CNY','type':0,'status':1,'date':'2026-11-01','timestamp':date.timestamp()*1000,
                 'remark':'午饭','noCount':False,'noBudget':False,'excludedReasons':[], 'financialContext':{}},**kwargs)


def row(number=1, **kwargs):
    return dict({'sourceRow':number,'sourceId':str(number),'disposition':'include','type':'expense','book':'b',
                 'category':'c','account':'1','amount':'30.00','currency':'CNY','date':'2026-11-01','time':'12:30','note':'午饭'},**kwargs)


def doc(*rows):
    return {'source':'test','expectedRows':len(rows),'rows':list(rows)}


class Helpers(unittest.TestCase):
    def test_candidates_filter_unavailable_keep_full_denominator(self):
        data=fixture([transaction(str(i),accountId='1' if i<8 else '2') for i in range(10)])
        data['accounts'][0]['hidden']=True
        result=h.suggest(data,'日常','CNY',category='c')
        self.assertEqual([a['id'] for a in result['candidates']],['2'])
        self.assertEqual(result['candidates'][0]['shareOfAllSamples'],.2)
        self.assertEqual(result['unavailableOrUnboundSamples'],8)

    def test_merchant_history_overrides_general_frequency_and_income_is_separate(self):
        rs=[transaction(str(i),accountId='1') for i in range(10)]
        rs += [transaction('s'+str(i),accountId='2',remark='工具订阅') for i in range(4)]
        rs += [transaction('income',accountId='3',type=1,remark='工具订阅')]
        result=h.suggest(fixture(rs),'b','CNY',merchant='工具订阅')
        self.assertEqual(result['basis'],'merchant90')
        self.assertEqual(result['candidates'][0]['id'],'2')
        self.assertEqual(result['sampleTotal'],4)

    def test_account_scope_currency_and_duplicate_names_are_respected(self):
        data=fixture([transaction('r'+str(i),accountId=str(i%3+1)) for i in range(6)])
        data['accounts'][0]['preferBookKey']='other'
        data['accounts'][1]['currency']='USD'
        data['accounts'].append(dict(data['accounts'][2],id='4',status=0))
        self.assertEqual(h.suggest(data,'b','CNY')['candidates'],[])

    def test_only_full_intent_and_marker_prove_duplicate(self):
        same=transaction(remark='icost-cli:fin_test_1\n午饭')
        result=h.review_import(fixture([same]),doc(row()))
        self.assertEqual(result['rows'][0]['status'],'duplicate')
        different=dict(same,amount='31.00')
        result=h.review_import(fixture([different]),doc(row()))
        self.assertEqual(result['rows'][0]['status'],'review')
        self.assertEqual(result['rows'][0]['reason'],'READBACK_MISMATCH')

    def test_watermarkless_duplicate_is_proven_by_the_local_request_ledger(self):
        data=fixture([transaction(remark='午饭')])
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path=Path(tmp)/'request-ledger.json'
            with mock.patch.dict(os.environ,{'ICOST_REQUEST_LEDGER_PATH':str(ledger_path)}):
                ledger=icost_ledger.load(Path(tmp))
                icost_ledger.remember(ledger,'fin_test_1',data['records'][0])
                icost_ledger.save(Path(tmp),ledger)
                result=h.review_import(data,doc(row()))
                self.assertEqual(result['rows'][0]['status'],'duplicate')
                self.assertEqual(result['rows'][0]['recordId'],'r')
                changed=fixture([transaction(remark='午饭',amount='31.00')])
                mismatch=h.review_import(changed,doc(row()))
                self.assertEqual(mismatch['rows'][0]['status'],'review')
                self.assertEqual(mismatch['rows'][0]['reason'],'READBACK_MISMATCH')

    def test_suggest_excludes_cli_recorded_rows_from_history(self):
        rs=[transaction(str(i),accountId='1') for i in range(6)]
        data=fixture(rs)
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path=Path(tmp)/'request-ledger.json'
            with mock.patch.dict(os.environ,{'ICOST_REQUEST_LEDGER_PATH':str(ledger_path)}):
                ledger=icost_ledger.load(Path(tmp))
                for index in range(4):
                    icost_ledger.remember(ledger,'req_'+str(index),data['records'][index])
                icost_ledger.save(Path(tmp),ledger)
                result=h.suggest(data,'b','CNY')
            self.assertEqual(result['samples90'],2)

    def test_similar_manual_entry_never_auto_skipped(self):
        result=h.review_import(fixture([transaction()]),doc(row()))
        self.assertEqual(result['rows'][0]['status'],'review')
        self.assertFalse(result['canExport'])
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):h.export_review(result,tmp)
            self.assertEqual(list(Path(tmp).iterdir()),[])

    def test_same_id_conflict_blocks_both_rows(self):
        result=h.review_import(fixture(),doc(row(),row(2,sourceId='1',amount='31.00')))
        self.assertEqual(result['counts'],{'review':2})
        same=h.review_import(fixture(),doc(row(),row(2,sourceId='1')))
        self.assertEqual(same['counts'],{'ready':1,'duplicate':1})

    def test_cross_source_like_rows_are_reviewed_inside_batch(self):
        result=h.review_import(fixture(),doc(row(),row(2)))
        self.assertEqual(result['counts'],{'review':2})
        self.assertTrue(all(r['reason']=='possible-overlap-within-import' for r in result['rows']))

    def test_all_source_rows_accounted_for_and_exclusions_have_reasons(self):
        document=doc(row(),{'sourceRow':2,'disposition':'exclude','reason':'关闭'},
                     {'sourceRow':3,'disposition':'review','reason':'退款'})
        result=h.review_import(fixture(),document)
        self.assertEqual(result['counts'],{'ready':1,'exclude':1,'review':1})
        document['expectedRows']=2
        with self.assertRaises(ValueError):h.review_import(fixture(),document)

    def test_missing_currency_float_amount_and_uncovered_history_do_not_pass(self):
        for changes in ({'currency':''},{'amount':30.0},{'date':'2025-01-01'},{'time':''}):
            self.assertEqual(h.review_import(fixture(),doc(row(**changes)))['rows'][0]['status'],'review')
        data=fixture();data['meta']['sourceChangedAfterCapture']=True
        with self.assertRaises(ValueError):h.review_import(data,doc(row()))

    def test_csv_roundtrip_chunking_preserves_text_and_does_not_overwrite(self):
        items=[row(i,amount=str(i)+'.00',note='中文, café\n=文本，不执行') for i in range(1,52)]
        result=h.review_import(fixture(),doc(*items))
        self.assertEqual(result['counts'],{'ready':51})
        with tempfile.TemporaryDirectory() as tmp:
            files=h.export_review(result,tmp)
            self.assertEqual(len(files),2)
            decoded=[]
            for name in files:
                p=Path(name)
                self.assertEqual(p.stat().st_mode&0o777,0o600)
                with p.open(newline='') as f:decoded.extend(csv.DictReader(f))
            self.assertEqual(len(decoded),51)
            self.assertEqual(decoded[0]['note'],items[0]['note'])
            self.assertEqual(decoded[0]['request_id'],'fin_test_1')
            with self.assertRaises(ValueError):h.export_review(result,tmp)

    def test_table_preserves_leading_zero_and_detects_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'bill.csv';p.write_text('导出说明\n交易号,金额\n0000123,30.00\n0000124,40.00\n')
            args=SimpleNamespace(file=str(p),encoding='utf-8-sig',header_row=2,limit=2,sheet=None)
            value=h.table(args)
            self.assertTrue(value['truncated'])
            self.assertEqual(value['rows'][1],{'sourceRow':3,'cells':['0000123','30.00']})

    def test_totals_do_not_round_large_supported_decimal_text(self):
        result=h.review_import(fixture(),doc(row(amount='123456789012345678901234567890.01'),row(2,amount='0.02')))
        self.assertEqual(result['readyTotals'][0]['amount'],'123456789012345678901234567890.03')

    @unittest.skipUnless(importlib.util.find_spec('openpyxl'), 'optional XLSX reader not installed')
    def test_xlsx_formula_rejected_and_text_ids_preserved(self):
        import openpyxl
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'bill.xlsx';w=openpyxl.Workbook();s=w.active
            s.append(['交易号','金额']);s.append(['0000123','30.00']);w.save(p);w.close()
            args=SimpleNamespace(file=str(p),header_row=1,limit=40,sheet=None)
            self.assertEqual(h.table(args)['rows'][1]['cells'],['0000123','30.00'])
            w=openpyxl.load_workbook(p);w.active['B2']='=1+2';w.save(p);w.close()
            with self.assertRaises(ValueError):h.table(args)

    def test_suggest_supports_builtin_default_book_null_and_empty_records(self):
        data=fixture()
        data['books'].insert(0,{'id':'default','name':'default','title':'默认账本','status':0,'archived':False,'isDefault':True,'isBuiltinDefault':True})
        data['records']=[
            dict(id='d1',bookId=None,categoryId='c1',amount='10.00',currency='CNY',type=0,status=1,remark='咖啡',accountId='1',date='2026-11-02',excludedReasons=[]),
            dict(id='d2',bookId='',categoryId='c1',amount='12.00',currency='CNY',type=0,status=0,remark='咖啡',accountId='1',date='2026-11-02',excludedReasons=[]),
            dict(id='d3',bookId=None,categoryId='c1',amount='15.00',currency='CNY',type=0,status=1,remark='咖啡',accountId='1',date='2026-11-03',excludedReasons=[]),
        ]
        res=h.suggest(data,'default','CNY',merchant='咖啡')
        self.assertEqual(res['bookId'],'default')
        self.assertEqual(res['samples90'],3)
        self.assertEqual(res['candidates'][0]['id'],'1')

    def test_status_one_book_and_category_are_active(self):
        data=fixture([transaction()])
        data['books'][0]['status']=1
        data['categories'][0]['status']=1
        result=h.suggest(data,'日常','CNY',category='c')
        self.assertEqual((result['bookId'],result['samples90']),('b',1))
        opts=SimpleNamespace(type='expense',book='日常',amount='5.00',currency='CNY',date='2026-11-01',
                             time='12:30',note='status one',category='餐饮',account='1',from_account=None,
                             to_account=None,request_id='status_one_req',no_count=False,no_budget=False,
                             tag=None,tags=None)
        intent,url=h.prepare(opts,data)
        self.assertEqual((intent['bookId'],intent['categoryId']),('b','c'))
        self.assertIn('book=',url)


if __name__=='__main__':unittest.main()
