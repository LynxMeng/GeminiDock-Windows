"""GeminiDock-Windows portable panel. Explicit web-only transport, no native fallback."""
from __future__ import annotations
import json
import os
from pathlib import Path
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import gd_cdp as cdp
from gd_web import GeminiWeb, SendFailed, MaybeSent

ROOT = Path(__file__).resolve().parent
PORT = 18768
IDLE = 30 * 60


class PanelWeb(GeminiWeb):
    """Never reattach to a different document after accepting the blank page."""
    pinned = None

    def _frame(self):
        f = super()._frame()
        if self.pinned and (f.get("id"),f.get("loaderId")) != self.pinned:
            raise RuntimeError("Document changed")
        return f


def open_tab():
    # Keep the desktop, the existing CLI browser and the quick panel independent.
    base = Path(os.environ['LOCALAPPDATA'])
    if not base.is_absolute():
        raise ValueError()
    profile = base / 'GeminiDock-Win' / 'panel-browser'
    cdp.ensure_browser(PORT, profile, headless=False)
    url = cdp.OFFICIAL_ORIGIN + '/app'
    channel = cdp.attach_page(PORT, url, create_url=url)
    try:
        web = PanelWeb(channel)
        channel.call('Page.bringToFront')
        return web
    except Exception:
        channel.close()
        raise


class Panel:
    def __init__(self):
        self.lock = threading.Lock()
        self.web = None
        self.ticket = ''
        self.until = 0

    def detach(self):
        old, self.web, self.ticket = self.web, None, ''
        if old:
            try:
                old.cdp.close()
            except Exception:
                pass

    def action(self, body):
        if not self.lock.acquire(blocking=False):
            return dict(code='BUSY')
        try:
            if body == {'op':'open'}:
                self.detach()
                try:
                    self.web = open_tab()
                except cdp.BrowserNotFound:
                    return dict(code='NO_BROWSER')
                except Exception:
                    return dict(code='OPEN_FAILED')
                self.ticket = secrets.token_hex(24)
                self.until = time.monotonic() + 600
                return dict(code='READY', ticket=self.ticket)
            if body.keys() != {'op','ticket','text','confirmed'} or body['op'] != 'send':
                return dict(code='INVALID')
            if not self.web or not self.ticket or self.ticket != body['ticket'] or time.monotonic() > self.until:
                return dict(code='EXPIRED')
            text = body['text']
            if body['confirmed'] is not True or type(text) is not str or not 0 < len(text.strip()) <= 32000:
                return dict(code='INVALID')
            if any(ord(x)<32 and x not in '\r\n\t' or 0xd800<=ord(x)<=0xdfff for x in text):
                return dict(code='INVALID')
            self.ticket = ''  # consume before CDP work, never retry or reuse the tab
            try:
                return self.send_once(text.strip().replace('\r\n','\n'))
            finally:
                self.detach()
        finally:
            self.lock.release()

    def send_once(self, prompt):
        w = self.web
        try:
            st = w._wait_document(18, ('ok',), '新会话', settle_sec=.8)
            path = urlsplit(st['url']).path
            if (path not in ('/app','/app/') or st.get('convId') or st.get('count') or
                    st.get('stop') or not st.get('composer') or st.get('composerLen') or
                    not w._eval('window.__gd.emptyComposer() && !window.__gd.userEls().length')):
                return dict(code='NOT_EMPTY')
            w._expected_path = path
            frame = w._frame()
            bound = (frame['id'],frame['loaderId'],frame['url'])
            w.pinned = bound[:2]
            if not all(bound) or frame['url'] != st['url'] or w._doc[:2] != bound[:2]:
                return dict(code='NOT_READY')
        except Exception:
            return dict(code='NOT_READY')

        def verify():
            now = w._frame()
            if (now['id'], now['loaderId'], now['url']) != bound:
                raise SendFailed('Document changed')
            if not w._eval('!window.__gd.userEls().length && !window.__gd.responseEls().length'):
                raise SendFailed('Nonempty turn')

        try:
            result = w.ask(prompt, timeout_sec=240, stable_sec=2.5, poll_sec=.55,
                           before_send=verify)
            text = result['text'].strip()
            if text and len(text) <= 2_000_000:
                return dict(code='OK', text=text)
        except MaybeSent:
            pass
        except SendFailed:
            return dict(code='NOT_SENT')
        except Exception:
            pass
        return dict(code='UNCERTAIN')


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    def __init__(self):
        super().__init__(('127.0.0.1',0), Handler)
        self.host = '127.0.0.1:' + str(self.server_port)
        self.key = secrets.token_hex(32)
        self.panel = Panel()
        self.last = time.monotonic()
        self.timeout = 1

    def handle_error(self, request, client_address):
        pass


class Handler(BaseHTTPRequestHandler):
    timeout = 8
    def log_message(self, *args):
        pass

    def respond(self, status, data=b'', kind='application/json'):
        self.send_response(status)
        for key,value in [('Content-Type', kind+'; charset=utf-8'), ('Cache-Control','no-store'),
                          ('Content-Length',str(len(data))), ('X-Content-Type-Options','nosniff'),
                          ('Referrer-Policy','no-referrer'), ('X-Frame-Options','DENY'),
                          ('Content-Security-Policy',"default-src 'none'; connect-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")]:
            self.send_header(key,value)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.headers.get('Host') != self.server.host or self.path != '/':
            return self.respond(404)
        self.respond(200, (ROOT/'Desktop.html').read_bytes(), 'text/html')

    def do_POST(self):
        s = self.server
        if (self.path != '/action' or self.headers.get('Host') != s.host or
                self.headers.get('Origin') != 'http://'+s.host or
                self.headers.get('Content-Type') != 'application/json' or
                self.headers.get('Transfer-Encoding') or
                not secrets.compare_digest(self.headers.get('X-Panel-Key','').encode(), s.key.encode())):
            # Windows can reset a socket closed with unread POST data, hiding
            # the 403. Discard only bounded, explicitly framed bytes. Never
            # decode an unauthenticated request or invoke a panel action.
            sizes = self.headers.get_all('Content-Length', [])
            if len(sizes) == 1 and not self.headers.get('Transfer-Encoding'):
                try:
                    size = int(sizes[0])
                    if 0 < size <= 400000:
                        self.rfile.read(size)
                except (ValueError, OSError):
                    pass
            return self.respond(403)
        try:
            n = int(self.headers.get('Content-Length','0'))
            if not 0 < n <= 400000:
                raise ValueError
            body = json.loads(self.rfile.read(n).decode())
            if not isinstance(body,dict):
                raise ValueError
        except (ValueError,RecursionError,TimeoutError):
            return self.respond(400)
        s.last = time.monotonic()
        result = s.panel.action(body)
        s.last = time.monotonic()
        self.respond(200,json.dumps(result,ensure_ascii=False).encode())


def main():
    with Server() as server:
        print('GeminiDock-Windows 0.8.1-preview  ·  本地面板\n使用期间请保留此窗口。关闭窗口可停止面板。')
        link = 'http://'+server.host+'/#'+server.key
        try:
            os.startfile(link)
        except OSError:
            print('请在本机浏览器打开以下临时地址，请勿分享。\n'+link)
        try:
            while time.monotonic()-server.last < IDLE:
                server.handle_request()
        except KeyboardInterrupt:
            pass
        finally:
            server.panel.detach()


if __name__ == '__main__':
    main()
