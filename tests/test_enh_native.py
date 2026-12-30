"""Offline native guard tests; no Gemini process, UI, credentials, or model."""
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import gd_native as n


def item(name="", path="", desc="", cl="folder-chip"):
    return NS(CurrentName=name, CurrentHelpText=path, CurrentFullDescription=desc, CurrentClassName=cl)


class Account(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.cfg = self.home / "Google/Gemini/Config/account_config"
        self.reg = self.home / "Gemini/connected_folders.json"
        self.cfg.parent.mkdir(parents=True)
        self.reg.parent.mkdir()
        self.cfg.write_bytes(b"user1\x10\x02")
        self.mounts = {"k1": {"userAlias": "user1", "mounted": ["C:/工作/(New) & A", "C:/"]},
                       "k2": {"userAlias": "user2", "mounted": ["D:/工作/(New) & A"]}}
        self.save()
        env = patch.dict(os.environ, {"LOCALAPPDATA": str(self.home), "GEMINIDOCK_USER_ALIAS": "", "GEMINI_APP_RUN_USER_ALIAS": ""})
        env.start()
        self.addCleanup(env.stop)

    def save(self):
        self.reg.write_text(json.dumps({"accounts": self.mounts}), encoding="utf-8")

    def test_alias_constraint_no_spill(self):
        self.assertTrue(n.active_account_key())
        self.assertNotIn("k1", n.active_account_key())
        self.assertEqual(n.available_account_aliases(), ["user1", "user2"])
        self.assertEqual(n.resolve_mount("c:/工作/(new) & a")["folder_mode"], "exact")
        self.assertEqual(n.resolve_mount("c:/工作/(new) & a/child")["folder_mode"], "parent")
        self.assertEqual(n.resolve_mount("c:/工作/(new) & alpha")["folder_mode"], "unconnected")
        self.assertEqual(n.resolve_mount("d:/工作/(new) & a")["folder_mode"], "unconnected")
        with patch.dict(os.environ, {"GEMINIDOCK_USER_ALIAS": "user2"}):
            self.assertEqual(n.active_account_key(), "")
            self.assertEqual(n.connected_folders_info()["accounts"], [])
            self.assertEqual(n.resolve_mount("d:/工作/(new) & a")["reason"], "account_unverified")
        self.assertNotIn("k2", repr(n.connected_folders_info()))

    def test_unknown_duplicate_and_user_confirmed_switch(self):
        original = n.active_account_key()
        self.cfg.unlink()
        self.assertEqual(n.connected_mounts(), [])
        self.cfg.write_bytes(b"user2")
        self.assertNotEqual(n.active_account_key(), original)
        self.assertEqual(n.connected_mounts(), ["D:/工作/(New) & A"])
        self.mounts["k3"] = self.mounts["k2"]
        self.save()
        self.assertFalse(n.active_account_key())
        self.assertEqual(n.connected_folders_info()["accounts"], [])

    def test_unrecognized_config_not_guessed(self):
        for data in (b"", b"user1\nuser2", b'user1 to user2', b"user1@example.invalid"):
            self.cfg.write_bytes(data)
            self.assertFalse(n.user_alias())
            self.assertEqual(n.connected_mounts(), [])

    def test_real_cli_synthetic(self):
        res = subprocess.run([sys.executable, str(ROOT / "geminidock.py"), "resolve-mount", "--dir", "C:/工作/(New) & A", "--json"],
                             capture_output=True, text=True, encoding="utf-8", timeout=10,
                             env={**os.environ, "GEMINIDOCK_STATE_DIR": str(self.home / "state"), "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual((data["active_user_alias"], data["folder_mode"]), ("user1", "exact"))


class Folder(unittest.TestCase):
    def test_ui_exact_path_only(self):
        target = "C:/Shared/工具 (a)&b"
        want = n._windows_path(target)
        yes = item("工具 (a)&b", "c:\\shared\\工具 (A)&B")
        other = item("工具 (a)&b", "D:/Shared/工具 (a)&b")
        prefix = item("工具", target + "-private")
        self.assertIs(n._unique_folder_item([other, prefix, yes], want), yes)
        for batch in ([other, prefix], [item("工具 (a)&b")], [yes, yes],
                      [item("Name\n" + target, "D:/Shared/工具 (a)&b")], [item("Folder: " + target)]):
            with self.assertRaises(n.PageNotReady):
                n._unique_folder_item(batch, want)

    def test_postcondition_bound_to_chip(self):
        g = object.__new__(n.NativeGemini)
        g._buttons = Mock(return_value=[("移除附加的文件夹", item(cl="remove")), ("abc", item("abc"))])
        self.assertFalse(g.folder_attached("C:/proj/abc"))
        g._buttons.return_value[1] = ("abc", item("abc", "D:/proj/abc"))
        self.assertFalse(g.folder_attached("C:/proj/abc"))
        g._buttons.return_value[1] = ("abc", item("abc", "c:/PROJ/abc"))
        self.assertTrue(g.folder_attached("C:/proj/abc"))
        g._buttons.return_value.append(("abc", item("abc", "D:/proj/abc")))
        self.assertFalse(g.folder_attached("C:/proj/abc"))

    def test_selection_postcondition_blocks_send(self):
        g = object.__new__(n.NativeGemini)
        g._foreground_is_self = g._focus_window = Mock(return_value=True)
        g._is_iconic = Mock(return_value=False)
        g._restore_focus = g._mouse_click_element = Mock(return_value=True)
        g.folder_attached = Mock(return_value=False)
        g._has_remove_folder_button = Mock(return_value=False)
        g._find_folder_chip = Mock(return_value=("folder", object()))
        target = Mock(CurrentName="C:/proj/abc", CurrentHelpText="", CurrentFullDescription="", CurrentClassName="folder-menu-item")
        g._find_all = Mock(return_value=[target])
        g.UIA = Mock()
        with patch.object(n, "_user32", NS(GetForegroundWindow=lambda: 10)), patch.object(n, "active_account_key", return_value="fixture"), patch.object(n, "connected_mounts", return_value=["C:/proj/abc"]):
            with self.assertRaisesRegex(n.PageNotReady, "无法从附件"):
                g.attach_folder("C:/proj/abc", timeout=0)
        target.GetCurrentPattern.return_value.QueryInterface.return_value.Select.assert_called_once()

    def test_special_paths(self):
        for val in ["project", "C:relative", "C:/a/../b", "C:/proj/file:stream", "C:/proj."]:
            self.assertFalse(n._windows_path(val))
        self.assertTrue(n._windows_path("//server/share/docs/汉字"))
        self.assertTrue(n._is_root_like("D:/"))


class Input(unittest.TestCase):
    def test_utf16_and_short_write(self):
        seen = []
        def send(keys):
            seen.extend((k.ki.wScan, k.ki.dwFlags) for k in keys)
            return len(keys)
        value = "中文A日本語한국🙂𠀋"
        with patch.object(n, "_send_inputs", side_effect=send):
            self.assertTrue(n._type_text(value))
            units = b"".join(int(scan).to_bytes(2, "little") for scan, flags in seen if flags == n.KEYEVENTF_UNICODE)
            self.assertEqual(units.decode("utf-16-le"), value)
            before = len(seen)
            self.assertFalse(n._type_text("a\ud800"))
            self.assertEqual(len(seen), before)
        with patch.object(n, "_send_inputs", return_value=1):
            self.assertFalse(n._type_text("🙂"))
        with patch.object(n, "_send_inputs") as send:
            self.assertFalse(n._type_text("🙂", guard=lambda: False))
            send.assert_not_called()

    def test_no_fallback_to_search_input(self):
        g = object.__new__(n.NativeGemini)
        editor = item("", cl="ql-editor")
        g._find_all = Mock(return_value=[item("Search", cl="search"), editor])
        self.assertIs(g._edit(), editor)
        g._find_all.return_value.append(item("", cl="ql-editor"))
        self.assertIsNone(g._edit())
        g._find_all.return_value = [item("Search", cl="search")]
        self.assertIsNone(g._edit())

    def test_draft_and_focus_no_input(self):
        g = object.__new__(n.NativeGemini)
        edit = Mock()
        g._edit = Mock(return_value=edit)
        g._value = Mock(return_value=("user draft", False))
        g._composer_focused = Mock(return_value=False)
        with patch.object(n, "_send_inputs") as send:
            self.assertFalse(g._type_prompt("test", lambda: True))
            edit.SetFocus.assert_not_called()
            g._value.return_value = ("", True)
            self.assertFalse(g._type_prompt("test", lambda: True))
            send.assert_not_called()
        g.snapshot = Mock(return_value={"stop": False, "blank": False, "composer": ""})
        with patch.object(n, "backup_draft") as backup, self.assertRaises(n.PageNotReady):
            g._submit("test", lambda *a: None)
        backup.assert_not_called()

    def test_no_enter_when_context_changes(self):
        g = object.__new__(n.NativeGemini)
        g.snapshot = Mock(side_effect=[{"stop": False, "blank": True},
                                      {"stop":False, "blank":False, "composer":"test", "send_btn":True, "doc_len":1}])
        g._same_context = Mock(side_effect=[True, False])
        g._is_iconic = Mock(return_value=False)
        g._focus_window = g._type_prompt = Mock(return_value=True)
        g._restore_focus = Mock()
        g._edit = Mock()
        with patch.object(n, "_user32", NS(GetForegroundWindow=lambda: 10)), patch.object(n, "_send_inputs") as send, self.assertRaises(n.SendFailed):
            g._submit("test", lambda s: None)
        send.assert_not_called()

    def test_steer_no_stop_or_typing_when_unsafe(self):
        g = object.__new__(n.NativeGemini)
        g.log = Mock()
        g._temporarily_visible = contextlib.nullcontext
        g._focus_window = g._foreground_is_self = Mock(return_value=True)
        g._stop_generation = Mock()
        g._submit = Mock()
        for marker, context, value in [("", True, ("", True)), ("task-1", False, ("", True)),
                                       ("task-1", True, ("draft", False)), ("task-1", True, ("", False))]:
            g._same_context = Mock(return_value=context)
            g._value = Mock(return_value=value)
            with self.assertRaises(n.PageNotReady):
                g.interject("test", marker=marker)
        g._stop_generation.assert_not_called()
        g._submit.assert_not_called()

    def test_success_submits_once_only_after_typed_text_and_marker(self):
        g = object.__new__(n.NativeGemini)
        g.snapshot = Mock(side_effect=[
            {"stop":False, "blank":True}, {"stop":False, "blank":False, "composer":"hey", "send_btn":True, "doc_len":10},
            {"blank":True, "doc_len":15}])
        g._same_context = g._focus_window = g._type_prompt = g._composer_focused = Mock(return_value=True)
        g._edit = g._restore_focus = Mock()
        g._is_iconic = Mock(return_value=False)
        g._has_user_marker = Mock(return_value=True)
        verify = Mock()
        with patch.object(n, "_user32", NS(GetForegroundWindow=lambda: 10)), patch.object(n, "_send_inputs", return_value=2) as send:
            g._submit("hey", lambda *_: None, before_send=verify, receipt_marker="task-1")
        send.assert_called_once()
        g._has_user_marker.assert_called_once_with("task-1")
        self.assertGreaterEqual(verify.call_count, 2)

    def test_user_turn_not_document_substring(self):
        g = object.__new__(n.NativeGemini)
        def run(classes):
            elems = [Mock(CurrentClassName=c, CurrentName="任务 ID：hex01") for c in classes]
            for elem in elems:
                elem.GetCurrentPattern.side_effect = RuntimeError("fixture: no TextPattern")
            nodes = NS(Length=len(elems), GetElement=lambda i: elems[i])
            doc = Mock()
            doc.FindAll.return_value = nodes
            g._doc = Mock(return_value=doc)
            g.UIA = g.uia = Mock()
            return g._has_user_marker("任务 ID：hex01")
        self.assertFalse(run(["sidebar", "model-response", "ql-editor"]))
        self.assertTrue(run(["user-query", "ql-editor"]))
        self.assertFalse(run(["user-query", "user-query"]))

    def test_multi_window_is_not_first_match(self):
        class Win:
            def EnumWindows(_, cb, arg):
                cb(10, 0)
                cb(20, 0)
            def GetWindowThreadProcessId(_, hwnd, ptr):
                ptr._obj.value = 70
            def GetClassNameW(_, hwnd, buf, size):
                buf.value = "Chrome_WidgetWin_1"
            def GetWindowTextW(_, hwnd, buf, size):
                buf.value = "Gemini"
        with patch.object(n, "_user32", Win()), patch.object(n, "_WNDENUMPROC", lambda cb: cb), patch.object(n, "_app_pids", return_value={70}):
            with self.assertRaises(n.PageNotReady):
                n.find_main_window()


if __name__ == "__main__":
    unittest.main()
