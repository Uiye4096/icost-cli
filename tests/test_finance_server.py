import sys as _sys
from pathlib import Path as _Path

_REPO_ROOT = _Path(__file__).resolve().parent.parent
for _entry in (str(_REPO_ROOT / 'src'), str(_Path(__file__).resolve().parent)):
    if _entry not in _sys.path:
        _sys.path.insert(0, _entry)

import os as _os
_os.environ.setdefault('ICOST_NO_UPDATE_CHECK', '1')

import copy
from http.client import HTTPConnection
import threading
import unittest
from finance_server import FinanceServer
from icost_reader import IcostError
from test_export_finance import payload, record


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.value=payload([record()])
        self.calls=0
        def capture():
            self.calls+=1
            return copy.deepcopy(self.value)
        self.server=FinanceServer(('127.0.0.1',0),capture)
        self.server.refresh()
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.thread.join()

    def request(self,method,path,headers=None):
        conn=HTTPConnection('127.0.0.1',self.server.server_port,timeout=3)
        conn.request(method,path,headers=headers or {})
        response=conn.getresponse();body=response.read();status=response.status
        conn.close();return status,body

    def headers(self):
        return {'Origin':self.server.origin,'X-Icost-Refresh':'1'}

    def test_refresh_replaces_cached_page_and_get_does_not_capture(self):
        before=self.request('GET','/')[1]
        self.assertEqual(self.calls,1)
        self.value['meta']['capturedAt']='2026-11-04T01:00:00Z'
        self.assertEqual(self.request('POST','/refresh',self.headers())[0],200)
        after=self.request('GET','/')[1]
        self.assertNotEqual(before,after)
        self.assertEqual(self.calls,2)

    def test_failure_preserves_old_page(self):
        before=self.request('GET','/')[1]
        def fail():raise IcostError('SNAPSHOT_CHANGED','private detail')
        self.server.capture_fn=fail
        status,body=self.request('POST','/refresh',self.headers())
        self.assertEqual(status,503)
        self.assertNotIn(b'private detail',body)
        self.assertEqual(self.request('GET','/')[1],before)

    def test_duplicate_refresh_returns_busy(self):
        self.server.refresh_lock.acquire()
        try:self.assertEqual(self.request('POST','/refresh',self.headers())[0],409)
        finally:self.server.refresh_lock.release()
        self.assertEqual(self.calls,1)

    def test_only_fixed_local_refresh_route(self):
        self.assertEqual(self.request('POST','/refresh')[0],403)
        self.assertEqual(self.request('POST','/refresh',{'Origin':'https://example.com','X-Icost-Refresh':'1'})[0],403)
        self.assertEqual(self.request('GET','/',{'Host':'example.com'})[0],403)
        self.assertEqual(self.request('GET','/../../default.realm')[0],404)
        self.assertEqual(self.request('POST','/record',self.headers())[0],404)
        self.assertEqual(self.calls,1)


if __name__=='__main__':unittest.main()
