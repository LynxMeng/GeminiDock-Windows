"""No provider, credentials, desktop or real project."""
import http.client
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import Mock,patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import desk


class Sessions(unittest.TestCase):
    def setUp(self):
        self.panel=desk.Panel()
        self.web=w=Mock()
        url='https://gemini.google.com/app'
        w._doc=('a','b','c')
        w._wait_document.return_value=dict(url=url,composer=True,count=0)
        w._frame.return_value=dict(id='a',loaderId='b',url=url)
        w._eval.return_value=True
        def answer(prompt, **opts):
            opts['before_send']()
            return {'text':'中文 answer'}
        w.ask.side_effect=answer
        with patch.object(desk,'open_tab',return_value=w):
            self.ticket=self.panel.action({'op':'open'})['ticket']
    def send(self,**opts):
        data=dict(op='send',text='你好',confirmed=True,ticket=self.ticket)
        data.update(opts)
        return self.panel.action(data)['code']
    def test_once(self):
        self.assertEqual(self.send(),'OK')
        self.assertEqual(self.send(),'EXPIRED')
        self.web.ask.assert_called_once()
    def test_no_unconfirmed(self):
        for kw in (dict(text=' '),dict(confirmed=False),dict(confirmed=1),dict(attach=['x']),dict(text='x'*32001)):
            self.assertEqual(self.send(**kw),'INVALID')
        self.web.ask.assert_not_called()
    def test_no_reuse(self):
        self.assertEqual(self.send(ticket='wrong'),'EXPIRED')
        self.panel.until=0
        self.assertEqual(self.send(),'EXPIRED')
        self.web.ask.assert_not_called()
    def test_timeout_never_retried(self):
        for ex in (desk.MaybeSent(),TimeoutError(),OSError()):
            self.setUp()
            self.web.ask.side_effect=ex
            self.assertEqual(self.send(),'UNCERTAIN')
            self.assertEqual(self.send(),'EXPIRED')
            self.web.ask.assert_called_once()
    def test_draft(self):
        self.web._wait_document.return_value['composerLen']=1
        self.assertEqual(self.send(),'NOT_EMPTY')
        self.web.ask.assert_not_called()
    def test_changed_document(self):
        self.web._frame.return_value['loaderId']='c'
        self.assertEqual(self.send(),'NOT_READY')
        self.web.ask.assert_not_called()
    def test_new_user_turn_at_last_boundary(self):
        self.web._eval.side_effect=[True,False]
        self.assertEqual(self.send(),'NOT_SENT')
    def test_busy(self):
        with self.panel.lock:
            self.assertEqual(self.send(),'BUSY')
        self.web.ask.assert_not_called()
    def test_pin(self):
        w=desk.PanelWeb(Mock())
        w.pinned=('a','b')
        with patch.object(desk.GeminiWeb,'_frame',return_value={'id':'a','loaderId':'c'}):
            with self.assertRaises(RuntimeError):w._frame()


class Local(unittest.TestCase):
    def test_local_access(self):
        with desk.Server() as s:
            t=threading.Thread(target=s.serve_forever,daemon=True)
            t.start()
            try:
                def call(overrides):
                    conn=http.client.HTTPConnection('127.0.0.1',s.server_port,timeout=10)
                    h={'Host':s.host,'Origin':'http://'+s.host,'X-Panel-Key':s.key,'Content-Type':'application/json'}
                    h.update(overrides)
                    conn.request('POST','/action',b'{}',h)
                    r=conn.getresponse()
                    r.read()
                    conn.close()
                    return r.status
                self.assertEqual(call({}),200)
                with patch.object(s.panel, 'action') as action:
                    for key in ['Host','Origin','X-Panel-Key','Content-Type']:
                        self.assertEqual(call({key:'bad'}),403)
                    action.assert_not_called()
                conn=http.client.HTTPConnection('127.0.0.1',s.server_port,timeout=10)
                conn.request('GET','/')
                r=conn.getresponse()
                content=r.read()
                self.assertIn(b'GeminiDock-Windows',content)
                self.assertNotIn(s.key.encode(),content)
                self.assertEqual(r.getheader('X-Frame-Options'),'DENY')
                conn.close()
            finally:
                s.shutdown()
                t.join()

if __name__=='__main__':unittest.main()
