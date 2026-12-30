"""Optional isolated browser integration. Synthetic local page only, never a real account."""
import os, sys, tempfile, threading, time
from pathlib import Path
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from unittest.mock import patch
from playwright.sync_api import sync_playwright
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import desk,gd_cdp as cdp, gd_web
fixture = """<!doctype html><meta charset="utf-8"><textarea data-test-id="prompt-input"></textarea><button class="send-button" onclick="ask()">发送</button>
<script>
let edit=document.querySelector('textarea');window.clicks=0;
function ask(){
 window.clicks++;
 let user=document.createElement('user-query'); user.innerText=edit.value; document.body.append(user);
 edit.value='';
 let r=document.createElement('model-response'); document.body.append(r);
 history.pushState({},'','/app/mock123');r.innerText='生成中';r.setAttribute('data-turn-status','streaming');
 setTimeout(()=>{r.innerText='合成回答 · 欢迎使用 <script> 2+2=4';r.setAttribute('data-turn-status','settled')},500);
}
</script>"""
class Local(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type','text/html;charset=utf-8')
        self.end_headers()
        self.wfile.write(fixture.encode())
def serve(server):
    threading.Thread(target=server.serve_forever,daemon=True).start()

with tempfile.TemporaryDirectory() as folder, sync_playwright() as pw, desk.Server() as server, ThreadingHTTPServer(('127.0.0.1',0), Local) as site:
    profile=Path(folder)/'专用 Chrome'
    marker=cdp._marker(profile,True)
    browser=pw.chromium.launch_persistent_context(str(profile), executable_path=cdp.find_browser(),headless=True,
        args=['--enable-automation','--disable-background-networking','--remote-debugging-port=0','--host-resolver-rules=MAP * ~NOTFOUND,EXCLUDE 127.0.0.1','--geminidock-owner='+marker])
    port=int((profile/'DevToolsActivePort').read_text().splitlines()[0])
    cdp._ACTIVE[port]=profile
    origin='http://127.0.0.1:'+str(site.server_port)
    def op():
        try: conn=cdp.attach_page(port,origin+'/app',test_origin=origin)
        except Exception:
            import traceback;traceback.print_exc();raise
        return desk.PanelWeb(conn,test_origin=origin)
    serve(server);serve(site)
    with patch.object(desk,'open_tab',op):
        page=browser.new_page()
        page.set_default_timeout(30000)
        page.on('pageerror',lambda err:print('page error',err))
        page.goto('http://'+server.host+'/#'+server.key)
        page.screenshot(path=str(Path(folder)/'before.png'))
        if os.getenv('PANEL_IMAGE'):page.screenshot(path=os.environ['PANEL_IMAGE'])
        assert page.is_visible('#open')
        page.fill('#question','中文问题：2+2=?\n第二行。')
        page.click('#open')
        page.wait_for_selector('#confirmRow')
        assert page.is_disabled('#send')
        page.check('#confirm')
        page.click('#send')
        page.wait_for_selector('#reset:enabled')
        print('panel:',page.inner_text('#status'))
        target=next(p for p in browser.pages if p.url.startswith(origin))
        print('target:',target.evaluate('[window.clicks,document.body.innerText]'))
        assert target.evaluate('window.clicks')==1
        assert '2+2=4' in page.input_value('#answer')
        assert page.is_disabled('#open')
        with page.expect_download() as dl: page.click('#save')
        text=dl.value.path().read_text(encoding='utf8')
        assert '第二行' in text and '合成回答' in text
        print('PASS Chinese multiline / one click / delayed answer / Markdown download')
        page.on('dialog',lambda d:d.accept())
        page.click('#reset');page.fill('#question','should not send')
        page.click('#open');page.wait_for_selector('#confirmRow')
        new=next(p for p in browser.pages if p.url==origin+'/app')
        new.fill('textarea','草稿')
        page.check('#confirm');page.click('#send')
        page.wait_for_selector('#reset:enabled')
        assert '保留' in page.inner_text('#status') and new.input_value('textarea')=='草稿' and new.evaluate('window.clicks')==0
        print('PASS real draft preserved / no submission')
        page.goto('http://'+server.host+'/')
        page.fill('#question','你好');page.fill('#answer','手动回答')
        assert page.is_disabled('#web')
        with page.expect_download() as dl:page.click('#save')
        assert '手动回答' in dl.value.path().read_text()
        print('PASS manual desktop worksheet via loopback / Markdown download')
    browser.close()
    server.shutdown();site.shutdown()
