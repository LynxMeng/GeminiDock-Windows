"""Independent Win 1.29.3-inspired component & CLI tests. Every UI node/value
below is synthetic. These tests never attach to a user's Gemini/Windows UI.
"""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import gd_native as n
import geminidock as cli

DOC, EDIT, BTN, WINDOW = 50030, 50004, 50000, 50032
PID = 4411
TOKEN = "QA_PRIVATE_SYNTHETIC"
LABEL = "问问 Gemini"


class Pattern:
    def __init__(self, value):
        self.value = value

    def QueryInterface(self, _):
        return self.value


class Node:
    def __init__(self, p, kind, name="", css="", aid="", text="", val="", pid=PID):
        self.parent = p
        self.children = []
        if p is not None:
            p.children.append(self)
        self.CurrentProcessId = pid
        self.CurrentControlType = kind
        self.CurrentName = name
        self.CurrentClassName = css
        self.CurrentAutomationId = aid
        self.CurrentIsEnabled = True
        self.CurrentIsOffscreen = False
        self.CurrentIsPassword = False
        self.text = text
        self.val = val
        self.pattern_reads = []
        self.range_requests = []

    def FindAll(self, scope, condition):
        def all_nodes(node):
            for child in node.children:
                yield child
                yield from all_nodes(child)
        found = [node for node in all_nodes(self)
                 if condition is None or node.CurrentControlType == condition]
        return NS(Length=len(found), GetElement=found.__getitem__)

    def GetCurrentPattern(self, kind):
        self.pattern_reads.append(kind)
        if kind == 10014 and self.text is not None:
            def text(size):
                self.range_requests.append(size)
                return self.text if size < 0 else self.text[:size]
            return Pattern(NS(DocumentRange=NS(GetText=text)))
        if kind == 10002 and self.val is not None:
            return Pattern(NS(CurrentValue=self.val))
        raise RuntimeError("synthetic pattern unavailable")


def actor():
    a = object.__new__(n.NativeGemini)
    a.hwnd, a.pid = 1248, PID
    a._verified_exe = Path("QA-Gemini.exe")
    a.win = Node(None, WINDOW, "Gemini")
    a.UIA = NS(TreeScope_Descendants=4, UIA_ControlTypePropertyId=30003,
               IUIAutomationTextPattern=10014, IUIAutomationValuePattern=10002)
    a.uia = NS(RawViewWalker=NS(GetParentElement=lambda e: e.parent),
               CreatePropertyCondition=lambda k, value: value, CreateTrueCondition=lambda: None,
               CompareElements=lambda x, y: x is y,
               ElementFromHandle=lambda h: a.win if h == a.hwnd else None)
    a.log = lambda *_: None
    return a


def doc(parent, name="Google Gemini", text=""):
    return Node(parent, DOC, name, aid="RootWebArea", text=text)


def edit(parent, val="", text="", css="ql-editor ql-blank"):
    return Node(parent, EDIT, "Enter a prompt for Gemini", val=val, text=text, css=css)


def isolated_env(path):
    env = {k: v for k, v in os.environ.items() if k.upper() in
           {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "LANG", "LC_ALL"}}
    env.update(HOME=str(path), USERPROFILE=str(path), LOCALAPPDATA=str(path), APPDATA=str(path),
               GEMINIDOCK_STATE_DIR=str(path / "state"), GEMINIDOCK_PROFILE_DIR=str(path / "profile"),
               TEMP=str(path), TMP=str(path), TMPDIR=str(path), PYTHONDONTWRITEBYTECODE="1")
    return env


class QAScopeAndEditor(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(n, "_window_pid", return_value=PID))
        self.stack.enter_context(patch.object(n, "_verified_process", return_value=True))

    def test_root_chosen_by_composer_not_first_last_or_title(self):
        for selected_first in (False, True):
            with self.subTest(selected_first=selected_first):
                a = actor()
                roots = [doc(a.win, text=TOKEN), doc(a.win, text=TOKEN)]
                main, other = roots if selected_first else roots[::-1]
                main.text = "QA_selected"
                edit(main)
                actual = Node(main, BTN, "New chat")
                Node(other, BTN, "New chat")
                self.assertIs(a._doc(), main)
                self.assertEqual(a._doc_text(), ("Google Gemini", "QA_selected"))
                self.assertEqual(a._find_new_chat_element(), actual)
                self.assertNotIn(10014, other.pattern_reads, "foreign document text was accessed")

    def test_unrelated_root_not_authority_and_new_chat_must_not_touch_ui(self):
        a = actor()
        doc(a.win, text=TOKEN)
        edit(a.win)  # only one root, but the editor is not part of it
        acted = Mock(side_effect=AssertionError("focus or input before document binding"))
        a._temporarily_visible = acted
        a._invoke = acted
        with self.assertRaises((n.PageNotReady, n.ConvNotFound)):
            a.new_chat(timeout=0.1)
        acted.assert_not_called()
        self.assertIsNone(a._doc())

    def test_two_composers_and_reparented_composer_refuse_return(self):
        a = actor()
        one, two = doc(a.win), doc(a.win)
        e1, e2 = edit(one), edit(two)
        self.assertIsNone(a._doc())
        one.children.remove(e1)
        self.assertIs(a._doc(), two)
        a._bound_doc, a._bound_marker, a._bound_mount = two, "", ""
        two.children.remove(e2)
        one.children.append(e2)
        e2.parent = one
        self.assertFalse(a._same_context(""))

    def test_cross_process_ancestor_does_not_grant_broader_visible_root(self):
        a = actor()
        root = doc(a.win)
        el = edit(Node(root, 50033, pid=PID + 1))
        self.assertIsNone(a._doc())
        self.assertFalse(el.pattern_reads)

    def test_blank_corroboration_on_same_editor_only_and_literal_draft_denied(self):
        a = actor()
        root = doc(a.win)
        e = edit(root)
        for value, content, css, expected in [
            ("问问\u00a0Gemini", "", "ql-editor ql-blank", True),
            (LABEL, LABEL, "ql-editor ql-blank", False),  # stale marker + real typing
            (LABEL, None, "ql-editor ql-blank", False),
            (LABEL, "", "ql-editor", False),
            ("问问\u00a0Gemini", " ", "ql-editor ql-blank", False),
            ("问问\u00a0Gemini"+TOKEN, "", "ql-editor ql-blank", False),
            (None, "", "ql-editor ql-blank", False),
        ]:
            with self.subTest(value=value, content=content, css=css):
                e.val, e.text, e.CurrentClassName = value, content, css
                got, allowed = a._value()
                self.assertEqual(allowed, expected)
                if isinstance(value, str):
                    self.assertEqual(got, value, "must not normalize actual draft/prompt bytes")
        self.assertNotIn(10014, root.pattern_reads, "must not use document text for blank proof")

    def test_account_or_draft_gate_prevents_simulated_send(self):
        # Exercise final shared send gate. No mock is allowed to emit a key event.
        a = actor()
        root = doc(a.win)
        e = edit(root, LABEL, LABEL)
        a._bound_doc, a._bound_marker, a._bound_mount = root, "", ""
        with patch.object(n, "_send_inputs", side_effect=AssertionError("key event")) as send, \
             patch.object(a, "_focus_window", side_effect=AssertionError("focus")) as focus, \
             patch.object(n, "_user32", NS(GetForegroundWindow=lambda: 1248, IsIconic=lambda h: 0)):
            for raw, content, authorized in [(LABEL, LABEL, True), ("", "", False)]:
                with self.subTest(authorized=authorized):
                    e.val, e.text = raw, content
                    with self.assertRaises((n.PageNotReady, n.ConvNotFound)):
                        a._submit("synthetic", lambda *_: None, before_send=lambda: authorized)
            focus.assert_not_called()
            send.assert_not_called()


class QACLI(unittest.TestCase):
    def test_live_shape_through_cli_then_literal_draft_negative_control(self):
        # This is not a live client. Use the real CLI -> real gd_native UIA logic;
        # replace the OS and COM provider with a two-root synthetic topology.
        a = actor()
        a.win.CurrentNativeWindowHandle = a.hwnd
        foreign = doc(a.win, TOKEN+"-first-title", TOKEN+"-first-transcript")
        main = doc(a.win, TOKEN+"-second-title", TOKEN+"-second-transcript")
        editor = edit(main, "问问\u00a0Gemini", "")
        windows = dict(status="ready", matched=1, hidden=0, visible=1, minimized=0)
        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(patch.object(n, "_user32", object()))
            enter(patch.object(n, "_window_pid", return_value=PID))
            enter(patch.object(n, "_verified_process", return_value=True))
            enter(patch.object(n, "native_window_probe", create=True, return_value=(windows, a.hwnd)))
            enter(patch.object(n, "app_exe", return_value=Path("/"+TOKEN+"/Gemini.exe")))
            enter(patch.object(n, "app_version", return_value="1.29.3.0"))
            enter(patch.object(n, "_load_uia", return_value=(a.uia, a.UIA)))
            enter(patch.object(n, "NativeGemini", return_value=a))
            private = enter(patch.object(n, "connected_folders_info", side_effect=AssertionError("private folders")))
            aliases = enter(patch.object(n, "account_alias", side_effect=AssertionError("private account")))
            keys = enter(patch.object(n, "_send_inputs", side_effect=AssertionError("key event")))
            launch = enter(patch.object(n.subprocess, "Popen", side_effect=AssertionError("launch")))
            for text, expect_rc, status in [("", 0, "ui_preflight_pass"), (LABEL, 11, "blank_unconfirmed")]:
                editor.text = text
                with self.subTest(text=text), contextlib.redirect_stdout(io.StringIO()) as out, \
                     contextlib.redirect_stderr(io.StringIO()) as err:
                    rc = cli.main(["native-probe", "--json"])
                    self.assertEqual(rc, expect_rc)
                    self.assertNotIn(TOKEN, out.getvalue() + err.getvalue())
                    r = json.loads(out.getvalue())
                    self.assertEqual((r["status"], r["root_webarea_count"], r["doc_scoped"]), (status, 2, True))
                    self.assertEqual((r["exact_placeholder"], r["normalized_placeholder"]), (False, True))
                    self.assertEqual(r["model_call"], "not_tested")
            self.assertTrue(main.range_requests, "probe must check bounded scoped text capability")
            self.assertTrue(all(type(size) is int and 0 <= size <= 1 for size in main.range_requests),
                            "probe must never request full conversation text")
            self.assertNotIn(10014, foreign.pattern_reads, "probe must not query adjacent transcript")
            for blocked in private, aliases, keys, launch:
                blocked.assert_not_called()

    def test_probe_duplicate_visible_windows_avoids_uia_or_launch(self):
        # Real probe including OS-window classification, with only the Win32
        # and signed-image metadata seams replaced. A hidden window is not
        # equivalent to a second visible one. No UIA is acquired on ambiguity.
        class Win32:
            @staticmethod
            def EnumWindows(cb, unused):
                for handle in (1102, 2104):
                    if not cb(handle, 0):
                        return 0
                return 1

            @staticmethod
            def GetClassNameW(hwnd, target, size):
                target.value = "Chrome_WidgetWin_1"
                return len(target.value)

            @staticmethod
            def GetWindowTextW(hwnd, target, size):
                target.value = "Gemini"
                return len(target.value)

        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(patch.object(n, "_user32", Win32()))
            enter(patch.object(n, "_WNDENUMPROC", lambda cb: cb))
            enter(patch.object(n, "_window_pid", return_value=PID))
            enter(patch.object(n, "_app_pids", return_value={PID}))
            enter(patch.object(n, "app_exe", return_value=Path("/"+TOKEN+"/Gemini.exe")))
            enter(patch.object(n, "app_version", return_value="1.29.3.0"))
            enter(patch.object(n, "_verified_process", return_value=True))
            hidden = enter(patch.object(n, "_window_visibility", create=True, return_value="visible"))
            load = enter(patch.object(n, "_load_uia", side_effect=AssertionError("unexpected UIA query")))
            launch = enter(patch.object(n.subprocess, "Popen", side_effect=AssertionError("unexpected launch")))
            for flags in (["native-probe", "--json"], ["check", "--backend", "native", "--json"]):
                with self.subTest(flags=flags), contextlib.redirect_stdout(io.StringIO()) as out, \
                     contextlib.redirect_stderr(io.StringIO()) as err:
                    rc = cli.main(flags)
                    self.assertEqual(rc, 11)
                    self.assertNotIn(TOKEN, out.getvalue()+err.getvalue())
                    r = json.loads(out.getvalue())
                    self.assertEqual((r["status"], r["visible_windows"], r["ok"]), ("ambiguous", 2, False))
            load.assert_not_called()
            launch.assert_not_called()
            hidden.side_effect = lambda hwnd: "hidden" if hwnd == 1102 else "visible"
            self.assertEqual(n.find_main_window(), 2104)
            load.assert_not_called()
            launch.assert_not_called()

    def test_no_active_account_cli_exits_before_native_or_web_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            brief = base / "brief.md"
            brief.write_text(TOKEN, encoding="utf-8")
            with patch.dict(os.environ, isolated_env(base), clear=True), \
                 patch.object(n, "active_account_key", return_value=""), \
                 patch.object(cli, "_run_native", side_effect=AssertionError("native called")) as native, \
                 patch.object(cli, "_run_web", side_effect=AssertionError("web called")) as web, \
                 contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                for mode in ("task", "chat"):
                    rc = cli.main(["--backend", "native", "--native-mode", mode,
                                   "--dir", str(base), "--brief", str(brief)])
                    self.assertEqual(rc, 13)
                self.assertNotIn(TOKEN, out.getvalue() + err.getvalue())
                self.assertFalse((base / ".gemini-task").exists())
                native.assert_not_called()
                web.assert_not_called()

    def test_actual_cli_probe_is_json_fail_closed_with_no_disclosures_or_files(self):
        # Use an empty synthetic user profile; even on Windows replace the OS
        # enumeration seams first to avoid inspecting a host or genuine window.
        with tempfile.TemporaryDirectory(prefix=TOKEN) as tmp:
            home = Path(tmp)
            script = ("import sys;from unittest.mock import patch;sys.path.insert(0,sys.argv.pop(1));"
                      "import gd_native as n,geminidock as c;"
                      "n.app_exe=lambda: None;n._app_pids=lambda: set();"
                      "def_deny=lambda *a,**k:(_ for _ in ()).throw(AssertionError('unexpected transport'));"
                      "c._run_web=c._run_native=c.open_web=def_deny;"
                      "n.available_account_aliases=lambda:['QA_PRIVATE_ALIAS'];"
                      "n.connected_folders_info=lambda:{'accounts':[{'mounted':['QA_PRIVATE_FOLDER']}]};"
                      "sys.exit(c.main(sys.argv[1:]))")
            for flags in (["native-probe", "--json"], ["check", "--backend", "native", "--json"]):
                with self.subTest(flags=flags):
                    cp = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script,
                                         str(ROOT), *flags], cwd=home, env=isolated_env(home),
                                        capture_output=True, encoding="utf8", timeout=15,
                                        stdin=subprocess.DEVNULL)
                    self.assertEqual(cp.returncode, 11, cp.stdout + cp.stderr)
                    text = cp.stdout + cp.stderr
                    self.assertNotIn(TOKEN, text)
                    for secret in ("QA_PRIVATE_ALIAS", "QA_PRIVATE_FOLDER", sys.executable):
                        self.assertNotIn(secret, text)
                    result = json.loads(cp.stdout)
                    self.assertIs(result.get("ok"), False)
                    self.assertEqual(result.get("account_authorization"), "not_checked")
                    self.assertEqual(result.get("model_call"), "not_tested")
                    self.assertEqual(list(home.iterdir()), [], "read-only preflight created files")


if __name__ == "__main__":
    unittest.main()
