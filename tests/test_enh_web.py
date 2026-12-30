"""Offline checks of CDP boundaries, delivery and per-turn attribution (no Google account)."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import gd_cdp as c
import gd_web as w


class CDPBoundary(unittest.TestCase):
    def test_exact_origin(self):
        for url in ("https://gemini.google.com/app", "https://GEMINI.google.com:443/app"):
            self.assertTrue(c.origin_matches(url, c.OFFICIAL_ORIGIN))
        for url in ("http://gemini.google.com/", "https://example.org/app", "https://gemini.google.com:81/app",
                    "https://gemini.google.com.example.org/", "https://user@gemini.google.com/", ""):
            self.assertFalse(c.origin_matches(url, c.OFFICIAL_ORIGIN), url)

    def test_local_test_origin_explicit_only(self):
        with mock.patch.dict(os.environ, GEMINIDOCK_BASE_URL="http://127.0.0.1:8123"):
            self.assertEqual(c.trusted_origin(), c.OFFICIAL_ORIGIN)
        self.assertEqual(c.trusted_origin("http://127.0.0.1:8123"), "http://127.0.0.1:8123")
        for bad in ("http://localhost:80", "https://example.org", "http://127.0.0.1:8123/path"):
            with self.assertRaises(ValueError):
                c.trusted_origin(bad)

    def test_foreign_url_never_opens_or_adopts_a_tab(self):
        with mock.patch.object(c, "http_json") as http:
            with self.assertRaises(c.CDPError):
                c.attach_page(8123, "https://example.org")
            http.assert_not_called()

    def test_create_failure_never_selects_first_tab(self):
        with mock.patch.dict(c._ACTIVE, {8123:Path("dedicated")}), mock.patch.object(c, "_owner_ws"), \
                mock.patch.object(c, "http_json", side_effect=OSError), mock.patch.object(c, "CDPSession") as session:
            with self.assertRaises(OSError):
                c.attach_page(8123, c.OFFICIAL_ORIGIN)
            session.assert_not_called()

    def test_refuse_nonempty_legacy_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp); (p / "sentinel").touch()
            with self.assertRaises(c.BrowserStartFailed):
                c._marker(p, create=True)
            self.assertFalse((p / c._OWNER_MARKER).exists())

    def test_close_requires_matched_owner(self):
        with mock.patch.object(c, "browser_version", return_value={"Browser":"test"}), \
                mock.patch.object(c, "_owner_ws", side_effect=c.BrowserStartFailed()), \
                mock.patch.object(c.WebSocket, "connect") as connect:
            self.assertFalse(c.close_browser(8123, profile_dir=Path(".")))
            connect.assert_not_called()

    def test_redirect_before_any_sensitive_cdp_operation(self):
        sess = mock.Mock()
        def frame(method, params=None, **kw):
            if method == "Page.getFrameTree":
                return {"frameTree":{"frame":{"id":"frame", "loaderId":"one", "url":"https://example.org/page"}}}
            return {}
        sess.call.side_effect = frame
        web = w.GeminiWeb(sess)
        for op in (lambda:web.fill_prompt("synthetic"), lambda:web._eval("window.__gd.lastText()")):
            with self.assertRaises(w.UntrustedPage): op()
        self.assertFalse(any(call.args[0].startswith("Runtime.") and call.args[0] != "Runtime.enable"
                             for call in sess.call.call_args_list))

    def test_replaced_document_refused_without_late_read(self):
        web = object.__new__(w.GeminiWeb)
        web.origin, web._turn, web._doc = c.OFFICIAL_ORIGIN, "token", ("frame","a","doc")
        web.cdp = mock.Mock()
        web._frame = lambda: {"url":c.OFFICIAL_ORIGIN, "id":"frame", "loaderId":"b"}
        with self.assertRaises(w.UntrustedPage):
            web._eval("window.__gd.fresh('token',true)")
        web.cdp.call.assert_not_called()


class Harness(w.GeminiWeb):
    def __init__(self, *, fresh=None, click=True, begin=True):
        self._turn = self._expected_path = None
        self.fresh, self.click, self.begin = fresh, click, begin
        self.nclick = self.nfill = 0

    def state(self):
        return {"account":"ok", "composer":True, "convId":"original"}

    def fill_prompt(self, prompt):
        self.nfill += 1

    def _eval(self, expr, **kw):
        if ".begin(" in expr:
            return self.begin
        if ".submitOnce(" in expr:
            self.nclick += 1
            if isinstance(self.click, Exception):
                raise self.click
            return {"ok":self.click}
        if ".fresh(" in expr:
            return self.fresh if not self.fresh else dict(self.fresh, text=self.fresh["text"] if ",true)" in expr else None)
        raise AssertionError(expr)


class Transaction(unittest.TestCase):
    def test_missing_file_aborts_before_fill_or_click(self):
        web = Harness()
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(w.SendFailed, 'missing.txt'):
            web.ask("example", attach=[str(Path(tmp)/"missing.txt")])
        self.assertEqual((web.nfill,web.nclick), (0,0))

    def test_missing_upload_receipt_aborts(self):
        web = Harness()
        with mock.patch.object(web, "upload_files", return_value=(False, "sample.txt incomplete")), \
                self.assertRaisesRegex(w.SendFailed, "sample.txt"):
            web.ask("example", attach=["sample.txt"])
        self.assertEqual((web.nfill,web.nclick), (0,0))

    def test_draft_not_replaced(self):
        web = Harness(begin=False)
        with self.assertRaises(w.SendFailed): web.ask("example")
        self.assertEqual((web.nfill,web.nclick), (0,0))

    def test_before_send_hook_can_block(self):
        web = Harness()
        with self.assertRaises(w.ConvNotFound):
            web.ask("example", before_send=mock.Mock(side_effect=w.ConvNotFound()))
        self.assertEqual(web.nclick, 0)

    def test_no_replay_on_ambiguous_click(self):
        web = Harness(click=c.CDPError("lost reply"))
        with self.assertRaises(w.MaybeSent): web.ask("example")
        self.assertEqual(web.nclick, 1)

    def test_stale_answer_not_returned_on_timeout(self):
        web = Harness()
        with self.assertRaises(w.ReplyTimeout) as cm: web.ask("example", timeout_sec=0)
        self.assertEqual(cm.exception.partial, "")
        self.assertEqual(web.nclick, 1)

    def test_confirmed_partial_is_not_success(self):
        web = Harness(fresh={"text":"new fragment"})
        with self.assertRaises(w.ReplyTimeout) as cm: web.ask("example", timeout_sec=0)
        self.assertEqual(cm.exception.partial, "new fragment")

    def test_complete_new_reply(self):
        web = Harness(fresh={"text":"new answer", "size":10, "sig":"x", "composer":True, "turn":"settled",
                             "convId":"new", "url":"https://gemini.google.com/app/new"})
        self.assertEqual(web.ask("example", stable_sec=0, timeout_sec=1)["text"], "new answer\n")
        self.assertEqual(web.nclick, 1)

    @unittest.skipUnless(shutil.which("node"), "node unavailable for isolated JS unit")
    def test_actual_page_helpers_require_new_unique_node(self):
        # Pure JS in Node's synthetic document; no browser, network, credentials or user files.
        before = """global.window=global; global.location={pathname:'/app/one',href:'synthetic'};
global.document={querySelectorAll:()=>[]};"""
        after = """
const g=window.__gd, old={text:'old'}, neu={text:'new',isConnected:true,getAttribute:()=>''};
let nodes=[old], value='', clicks=0, receipts=[], users=[];
global.Node={DOCUMENT_POSITION_FOLLOWING:4};
g.userEls=()=>users;g.userText=u=>u.text;
g.responseEls=()=>nodes;g.emptyComposer=()=>value==='';g.value=()=>value;g.stopVisible=()=>false;
g.receipts=()=>receipts;g.fileNames=()=>[];g.composer=()=>true;
g.sendButton=()=>({disabled:false,getAttribute:()=>'',click:()=>clicks++});
g.toMd=e=>e.text;g.turnStatus=()=>'';g.ui=()=>'synthetic';
const a=require('assert/strict');
a(g.begin('id'));value='prompt';
a(!g.submitOnce('id','prompt',['sample.txt']).ok);a.equal(clicks,0);
receipts=['sample.txt'];a(g.submitOnce('id','prompt',['sample.txt']).ok);
a(!g.submitOnce('id','prompt',['sample.txt']).ok);a.equal(clicks,1);
a.equal(g.fresh('id',true),null);
nodes=[old,neu];a.equal(g.fresh('id',true),null);  // not an attributable user/answer pair
users=[{text:'different prompt',isConnected:true,compareDocumentPosition:()=>4}];
a.equal(g.fresh('id',true),null);users[0].text='prompt';a.equal(g.fresh('id',true).text,'new');
nodes=[old,{...neu}];a.equal(g.fresh('id',true),null);
location.pathname='/app/other';a.throws(()=>g.fresh('id',true));"""
        out = subprocess.run(["node","-"], input=before+w._JS_LIB+after, capture_output=True,text=True,timeout=10)
        self.assertEqual(out.returncode, 0, out.stderr)


if __name__ == "__main__":
    unittest.main()
