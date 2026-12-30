"""Synthetic Win32/UIA state transitions only. Never launch or inspect real Gemini."""
import ctypes
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import gd_native as g


class _Win:
    def __init__(self, windows, enum_ok=True):
        self.windows = windows
        self.enum_ok = enum_ok

    def EnumWindows(self, cb, _):
        for h in self.windows:
            if not cb(h, 0):
                return 0
        return self.enum_ok

    def GetWindowThreadProcessId(self, h, p):
        p._obj.value = self.windows[h.value][0]
        return int(bool(p._obj.value))

    def GetClassNameW(self, h, buf, size):
        buf.value = self.windows[h.value][1]
        return len(buf.value)

    def GetWindowTextW(self, h, buf, size):
        buf.value = self.windows[h.value][2]
        return len(buf.value)


class WindowSelection(unittest.TestCase):
    def probe(self, vis=(), pids=None, bad=(), *, enum_ok=True, other=None):
        windows = {i: (pid, "Chrome_WidgetWin_1", "Gemini") for i, (pid, _) in enumerate(vis, 1)}
        if other:
            windows.update(other)
        statuses = {i: s for i, (_, s) in enumerate(vis, 1)}
        pids = ({p for p, _ in vis} or {1}) if pids is None else pids
        with patch.object(g, "_app_pids", return_value=pids), patch.object(g, "_WNDENUMPROC", lambda cb: cb), \
             patch.object(g, "_user32", _Win(windows, enum_ok)), \
             patch.object(g, "_window_visibility", side_effect=lambda h: statuses[h]), \
             patch.object(g, "_verified_process", side_effect=lambda _, pid: pid not in bad), \
             patch.object(g, "app_exe", return_value=Path("/fixture/app-1.29.3/Gemini.exe")):
            return g.native_window_probe()

    def test_visible_with_hidden_and_other_apps(self):
        row, hwnd = self.probe([(1, "hidden"), (2, "visible")], other={10: (5, "Chrome_WidgetWin_1", "Gemini")})
        self.assertEqual((row["status"], row["matched"], row["hidden"], row["visible"], hwnd),
                         ("ready", 2, 1, 1, 2))

    def test_two_visible_windows_including_minimized_are_ambiguous(self):
        for vis in ([(1, "visible"), (1, "visible")], [(1, "visible"), (1, "minimized")]):
            row, hwnd = self.probe(vis)
            self.assertEqual((row["status"], hwnd), ("ambiguous", None))

    def test_unverified_unseen_or_minimized_never_trigger_duplicate_launch(self):
        for items,bad,status in (([(1,"visible")], [1], "identity_unverified"),
                                 ([(1,"hidden")], [], "hidden_only"),
                                 ([(1,"minimized")], [], "minimized"),
                                 ([(1,"unknown"), (1,"visible")], [], "visibility_unknown"),
                                 ([], [], "no_match")):
            row, hwnd = self.probe(items, bad=bad)
            self.assertEqual((row["status"], hwnd), (status,None))
            gem = object.__new__(g.NativeGemini)
            gem.log = Mock()
            with patch.object(g, "native_window_probe", return_value=(row,None)), \
                 patch.object(g, "_load_uia", return_value=(Mock(),Mock())), \
                 patch.object(g, "app_exe", return_value=Path("/fixture/app-1.29.3/Gemini.exe")), \
                 patch.object(g.subprocess, "Popen") as popen:
                with self.assertRaises(g.PageNotReady):
                    gem.connect(launch=True)
                popen.assert_not_called()

    def test_enum_failure_and_no_process_are_distinct(self):
        for kwargs,status in (({"enum_ok":False}, "enumeration_failed"), ({"pids":set()}, "not_running")):
            row, hwnd = self.probe(**kwargs)
            self.assertEqual((row["status"], hwnd), (status,None))

    def test_partial_process_snapshot_is_not_absence(self):
        lib = Mock()
        lib.CreateToolhelp32Snapshot.return_value = 22
        with patch.object(g.os, "name", "nt"), patch.object(ctypes, "WinDLL", return_value=lib, create=True), \
             patch.object(ctypes, "get_last_error", return_value=18, create=True) as err:
            lib.Process32FirstW.return_value = 0
            with self.assertRaises(g.PageNotReady):
                g._app_pids()
            lib.CloseHandle.assert_called_once_with(22)
            def first(_snap, ptr):
                ptr._obj.szExeFile = "GEMINI.EXE"
                ptr._obj.th32ProcessID = 98
                return 1
            lib.Process32FirstW.side_effect = first
            lib.Process32NextW.return_value = 0
            self.assertEqual(g._app_pids(), {98})
            err.return_value = 5
            with self.assertRaises(g.PageNotReady):
                g._app_pids()
            self.assertEqual(lib.CloseHandle.call_count, 3)

    def test_cloak_and_visibility_win32(self):
        user = Mock()
        user.IsWindow.return_value = 1
        lib = Mock()
        def cloak(h, code, ptr, size):
            self.assertEqual(code, 14)
            self.assertEqual(size, ctypes.sizeof(g.wt.DWORD))
            ptr._obj.value = 1
            return 0
        lib.DwmGetWindowAttribute.side_effect = cloak
        with patch.object(g, "_user32", user), patch.object(ctypes, "WinDLL", return_value=lib, create=True):
            user.IsWindowVisible.return_value = 0
            self.assertEqual(g._window_visibility(42), "hidden")
            lib.DwmGetWindowAttribute.assert_not_called()
            user.IsWindowVisible.return_value = 1
            self.assertEqual(g._window_visibility(42), "hidden")
            lib.DwmGetWindowAttribute.side_effect = None
            lib.DwmGetWindowAttribute.return_value = -1
            self.assertEqual(g._window_visibility(42), "unknown")
            lib.DwmGetWindowAttribute.return_value = 0
            user.IsIconic.return_value = 1
            self.assertEqual(g._window_visibility(42), "minimized")
            user.IsIconic.return_value = 0
            self.assertEqual(g._window_visibility(42), "visible")


class ConnectFixture(unittest.TestCase):
    def test_warmup_queries_type_only(self):
        element = Mock()
        uia, mod, win = Mock(), NS(TreeScope_Subtree=7, UIA_ControlTypePropertyId=30003), Mock()
        win.FindFirst.return_value = element
        self.assertTrue(g._warm_scoped_uia(uia, mod, win))
        uia.CreatePropertyCondition.assert_called_once_with(30003, 50020)
        win.FindFirst.assert_called_once_with(7, uia.CreatePropertyCondition.return_value)
        self.assertEqual(element.mock_calls, [])
        win.FindFirst.side_effect = OSError("stale")
        self.assertFalse(g._warm_scoped_uia(uia, mod, win))

    def test_wrong_handle_or_owner_refused_before_warmup(self):
        for ui_hwnd, ui_pid, owner, allow in ((132,5,5,True),(133,6,5,True),(133,5,7,True),(133,5,5,False)):
            root = NS(CurrentNativeWindowHandle=ui_hwnd, CurrentProcessId=ui_pid)
            uia = Mock()
            uia.ElementFromHandle.return_value = root
            with patch.object(g, "_window_pid", return_value=owner), patch.object(g, "_verified_process", return_value=allow):
                with self.assertRaises(g.PageNotReady):
                    g._verified_uia_window(uia, 133, Path("/fixture/app-1.2/Gemini.exe"), expected_pid=5)

    def test_connect_cold_warm_sequence(self):
        gem = object.__new__(g.NativeGemini)
        gem.log = Mock()
        gem._edit = Mock(side_effect=[None, object()])
        gem._doc = Mock(return_value=object())
        gem._doc_text = Mock(side_effect=AssertionError("no page text"))
        uia = Mock()
        root = NS(CurrentNativeWindowHandle=133,CurrentProcessId=44)
        with patch.object(g,"_load_uia",return_value=(uia,Mock())), \
             patch.object(g,"find_main_window",return_value=133), \
             patch.object(g,"app_exe",return_value=Path("/fixture/app-1.29.3/Gemini.exe")), \
             patch.object(g,"_verified_uia_window",return_value=(root,44)) as verify, \
             patch.object(g,"_warm_scoped_uia",return_value=True) as warm, patch.object(g.time,"sleep"):
            result = gem.connect(launch=False)
        self.assertIs(result,gem)
        warm.assert_called_once()
        self.assertGreaterEqual(verify.call_count,2)
        gem._doc_text.assert_not_called()

    def test_final_window_recheck_blocks_switch(self):
        gem = object.__new__(g.NativeGemini)
        gem.log = Mock()
        gem._edit = Mock(return_value=object())
        gem._doc = Mock(return_value=object())
        with patch.object(g,"_load_uia",return_value=(Mock(),Mock())), \
             patch.object(g,"find_main_window",side_effect=[133,134]), \
             patch.object(g,"app_exe",return_value=Path("/fixture/app-1.29.3/Gemini.exe")), \
             patch.object(g,"_verified_uia_window",return_value=(Mock(),44)):
            with self.assertRaises(g.PageNotReady):
                gem.connect(launch=False)

    def test_timeout_never_reads_page_or_types(self):
        gem = object.__new__(g.NativeGemini)
        gem.log = Mock()
        for edited, message in ((None, "输入框"), (object(), "文档")):
            gem._edit = Mock(return_value=edited)
            gem._doc = Mock(return_value=None)
            gem._doc_text = Mock(side_effect=AssertionError("no page text"))
            with patch.object(g,"_load_uia",return_value=(Mock(),Mock())), \
                 patch.object(g,"find_main_window",return_value=133), \
                 patch.object(g,"_verified_uia_window",return_value=(Mock(),44)), \
                 patch.object(g,"app_exe",return_value=Path("/fixture/app-1.29.3/Gemini.exe")), \
                 patch.object(g,"_warm_scoped_uia"), patch.object(g.time,"monotonic",side_effect=[0,1,20]), \
                 patch.object(g.time,"sleep"), patch.object(g,"_send_inputs") as send:
                with self.assertRaisesRegex(g.PageNotReady, message):
                    gem.connect(launch=False,timeout=2)
                send.assert_not_called()
                gem._doc_text.assert_not_called()


if __name__ == "__main__":
    unittest.main()
