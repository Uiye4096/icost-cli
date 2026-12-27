"""Local finance viewer: cached page plus explicit, read-only snapshot refresh."""
from __future__ import annotations
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import plistlib
import shlex
import subprocess
import sys
import threading
import time
from urllib.request import build_opener, ProxyHandler
from export_finance import ROOT, build_html, capture_finance
from icost_reader import IcostError

PORT = 51241
URL = f'http://127.0.0.1:{PORT}'
SESSION = 'icost-finance-viewer'
SERVICE = 'icost-finance-viewer-v1'
DIRECTORY = Path.home() / 'Library/Application Support/icost-cli/finance'


class FinanceServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, capture_fn=capture_finance):
        super().__init__(address, Handler)
        self.capture_fn = capture_fn
        self.refresh_lock = threading.Lock()
        self.html = None
        self.payload = None
        self.origin = f'http://127.0.0.1:{self.server_port}'

    def refresh(self):
        payload = self.capture_fn()
        html = build_html(payload).encode('utf-8')
        # Publish only after the entire capture and render have succeeded.
        self.html, self.payload = html, payload
        return payload


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send_body(self, status, body, content_type='application/json; charset=utf-8'):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Frame-Options', 'DENY')
        self.end_headers()
        self.wfile.write(body)

    def valid_host(self):
        if self.headers.get('Host') != self.server.origin.removeprefix('http://'):
            self.send_body(403, {'error': '仅允许本机页面访问'})
            return False
        return True

    def do_GET(self):
        if not self.valid_host():
            return
        if self.path == '/healthz':
            self.send_body(200, {'service': SERVICE, 'ready': self.server.html is not None})
        elif self.path == '/' and self.server.html is not None:
            self.send_body(200, self.server.html, 'text/html; charset=utf-8')
        elif self.path == '/':
            self.send_body(503, {'error': '页面正在准备，请稍后重试'})
        else:
            self.send_body(404, {'error': '页面不存在'})

    def do_POST(self):
        if not self.valid_host():
            return
        if self.path != '/refresh':
            self.send_body(404, {'error': '接口不存在'})
            return
        if (self.headers.get('Origin') != self.server.origin or
                self.headers.get('X-Icost-Refresh') != '1' or
                self.headers.get('Content-Length', '0') != '0' or
                self.headers.get('Transfer-Encoding')):
            self.send_body(403, {'error': '请从本机财务页面刷新'})
            return
        if not self.server.refresh_lock.acquire(blocking=False):
            self.send_body(409, {'error': '另一页面正在刷新，请稍后再试'})
            return
        try:
            payload = self.server.refresh()
            self.send_body(200, {'capturedAt': payload['meta']['capturedAt']})
        except IcostError as error:
            self.send_body(503, {'code': error.code, 'error': '读取未完成，已保留原快照。请稍后重试。'})
        except Exception:
            self.send_body(500, {'error': '刷新未完成，已保留原快照。'})
        finally:
            self.server.refresh_lock.release()


def health():
    try:
        with build_opener(ProxyHandler({})).open(URL + '/healthz', timeout=1) as response:
            return json.load(response)
    except (OSError, ValueError):
        return None


def launch(open_browser=True):
    state = health()
    if state and state.get('service') != SERVICE:
        raise RuntimeError('本机页面端口已被其他程序占用')
    if not state:
        DIRECTORY.mkdir(parents=True, exist_ok=True, mode=0o700)
        log = DIRECTORY / 'viewer.log'
        fd = os.open(log, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        os.close(fd)
        # No login item or recurring polling. Reopening this launcher starts it when needed.
        command = shlex.join([sys.executable, str(ROOT / 'src' / 'finance_server.py'), '--serve'])
        command += ' >> ' + shlex.quote(str(log)) + ' 2>&1'
        env = dict(os.environ, PATH='/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin')
        result = subprocess.run(['/opt/homebrew/bin/tmux', 'new-session', '-d', '-s', SESSION, command],
                                env=env, capture_output=True, text=True)
        if result.returncode and 'duplicate session' not in result.stderr:
            raise RuntimeError('无法启动本机读取接口')
    # Bounded startup wait; no periodic database reads.
    deadline = time.monotonic() + 75
    while time.monotonic() < deadline:
        state = health()
        if state and state.get('service') == SERVICE and state.get('ready'):
            if open_browser:
                subprocess.run(['/usr/bin/open', '-a', '/Applications/ego lite.app', URL + '/'], check=True)
            return
        time.sleep(.25)
    raise RuntimeError('读取接口未能就绪，请查看本机 viewer.log')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--serve', action='store_true')
    parser.add_argument('--start-only', action='store_true')
    parser.add_argument('--install-app', action='store_true')
    args = parser.parse_args()
    if args.install_app:
        app = Path.home() / 'Applications/iCost 财务.app'
        if app.exists():
            raise RuntimeError('应用入口已存在，未覆盖')
        executable = app / 'Contents/MacOS/finance'
        executable.parent.mkdir(parents=True)
        executable.write_text('#!/bin/sh\nexport PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin\nexec ' +
                              shlex.join([sys.executable, str(ROOT / 'src' / 'finance_server.py')]) + '\n')
        executable.chmod(0o755)
        with (app / 'Contents/Info.plist').open('wb') as stream:
            plistlib.dump({'CFBundleExecutable': 'finance', 'CFBundleIdentifier': 'local.icost.finance-viewer',
                          'CFBundleName': 'iCost 财务', 'CFBundlePackageType': 'APPL',
                          'CFBundleVersion': '1', 'LSUIElement': True}, stream)
        print(app)
    elif args.serve:
        server = FinanceServer(('127.0.0.1', PORT))
        server.refresh()
        server.serve_forever()
    else:
        launch(open_browser=not args.start_only)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        if len(sys.argv) == 1:
            subprocess.run(['/usr/bin/osascript', '-e',
                            'display alert "iCost 财务未能打开" message "请稍后重新打开。若仍失败，请检查本机读取接口。"'])
        raise SystemExit(str(error)) from error
