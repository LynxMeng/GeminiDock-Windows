"""Defensive 0.7.4 blank predicate tests against an in-memory UIA provider.

No live Gemini, accounts, mounts, networks, keyboard events or Windows APIs.
DELTA is a representative one-character decoration, not a user's actual value.
This fixture intentionally exercises real NativeGemini document and blank logic.
"""
import contextlib
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from test_r73_qa import actor, doc, edit, Node, BTN, PID, LABEL, TOKEN, n


# The 1.29.3.0 sample supplied lengths (10/9), not the private raw code points.
DELTA = LABEL + "\u200b"


class MirroredPlaceholderContract(unittest.TestCase):
    def setUp(self):
        self.a = a = actor()
        a._verified_exe = Path("/isolated/app-1.29.3/Gemini.exe")
        a.win.CurrentNativeWindowHandle = a.hwnd
        self.other = doc(a.win, name="other", text=TOKEN)
        self.root = doc(a.win)
        self.editor = edit(self.root, DELTA, DELTA)
        self.buttons = [Node(self.root, BTN, name) for name in
                        ("共享屏幕", "麦克风", "上传和工具", "打开模式选择器，当前模式为“Neon”")]
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        enter = self.stack.enter_context
        self.pid = enter(patch.object(n, "_window_pid", return_value=PID))
        self.image = enter(patch.object(n, "_verified_process", return_value=True))
        self.version = enter(patch.object(n, "_file_version", return_value=(1, 29, 3, 0)))
        enter(patch.object(n, "app_exe", return_value=a._verified_exe))
        enter(patch.object(n, "native_window_probe", return_value=(dict(
            status="ready", matched=1, visible=1, hidden=0, minimized=0), a.hwnd)))
        self.keys = enter(patch.object(n, "_send_inputs", side_effect=AssertionError("input")))
        self.launch = enter(patch.object(n.subprocess, "Popen", side_effect=AssertionError("launch")))
        self.focus = enter(patch.object(a, "_focus_window", side_effect=AssertionError("focus")))
        self.buttons_root_FindAll = self.root.FindAll

    def tearDown(self):
        self.keys.assert_not_called()
        self.launch.assert_not_called()
        self.focus.assert_not_called()
        self.assertEqual(self.other.pattern_reads, [], "must not read sibling transcript")
        self.assertTrue(all(not (length < 0 or length > 97) for length in
                            self.editor.range_requests), "unbounded editor text inspection")

    def allowed(self):
        raw, confirmed = self.a._value()
        self.assertTrue(isinstance(confirmed, bool))
        # Never normalize pending/typed contents as a side effect.
        self.assertEqual(raw, self.editor.val)
        return confirmed

    def test_matching_1293_positive_control_scoped_buttons_only(self):
        Node(self.other, BTN, "发送")  # unrelated root must not supply positive/negative state
        self.assertTrue(self.allowed())

    def test_typed_negative_and_stale_exact_label_preserve_draft(self):
        for value, css in ((LABEL, "ql-editor"), (LABEL, "ql-editor ql-blank"),
                           (DELTA, "ql-editor"), ("Ask Gemini", "ql-editor ql-blank")):
            with self.subTest(length=len(value), css=css):
                self.editor.val = self.editor.text = value
                self.editor.CurrentClassName = css
                self.assertFalse(self.allowed())

    def test_visible_enabled_send_disagrees_even_if_marker_stale(self):
        Node(self.root, BTN, "发送消息")
        self.assertFalse(self.allowed())

    def test_partial_enumeration_and_foreign_control_never_prove_zero(self):
        for bad in ("count", "item", "foreign", "empty"):
            with self.subTest(case=bad):
                def find(scope, kind):
                    rows = self.buttons_root_FindAll(scope, kind)
                    if kind != BTN:
                        return rows
                    if bad == "count":
                        return NS(Length=99999999, GetElement=rows.GetElement)
                    if bad == "item":
                        def element(i):
                            if i == rows.Length - 1:
                                raise OSError("unavailable item")
                            return rows.GetElement(i)
                        return NS(Length=rows.Length, GetElement=element)
                    if bad == "empty":
                        return NS(Length=0, GetElement=lambda _: None)
                    self.buttons[-1].CurrentProcessId = PID+1
                    return rows
                self.root.FindAll = find
                try:
                    self.assertFalse(self.allowed())
                finally:
                    self.buttons[-1].CurrentProcessId = PID
                    self.root.FindAll = self.buttons_root_FindAll

    def test_unknown_button_name_state_or_nonunique_anchor_is_not_zero(self):
        first = self.buttons[0]
        changes = [("CurrentName", ""), ("CurrentName", "  "), ("CurrentName", None),
                   ("CurrentName", "Q"*257), ("CurrentIsEnabled", None),
                   ("CurrentIsEnabled", "0"), ("CurrentIsOffscreen", 2),
                   ("CurrentName", self.buttons[-1].CurrentName)]
        for prop, value in changes:
            with self.subTest(property=prop):
                original = getattr(first, prop)
                setattr(first, prop, value)
                try:
                    self.assertFalse(self.allowed())
                finally:
                    setattr(first, prop, original)
        self.buttons[-1].CurrentName = "generic model"
        self.assertFalse(self.allowed())

    def test_scoped_send_or_stop_states_follow_visible_enabled_pair(self):
        # The user's metric was explicitly visible AND enabled, not the number
        # of send nodes in the tree. Valid hidden/disabled properties are
        # distinct from unreadable data and can never prove blank on their own.
        control = Node(self.root, BTN, "发送消息")
        for name in ("发送消息", "Send message", "停止", "Stop response"):
            control.CurrentName = name
            for enabled, off, clear in ((True,False,False), (False,False,True),
                                        (True,True,True), (False,True,True)):
                with self.subTest(enabled=enabled, offscreen=off):
                    control.CurrentIsEnabled, control.CurrentIsOffscreen = enabled, off
                    self.assertEqual(self.allowed(), clear)
                    self.editor.CurrentClassName = "ql-editor"
                    try:
                        self.assertFalse(self.allowed())
                    finally:
                        self.editor.CurrentClassName = "ql-editor ql-blank"

    def test_wrong_target_version_or_unverified_process_refuses(self):
        for version, verified in (((1, 29, 3, 1), True), ((1, 29, 2, 0), True),
                                  (None, True), ((1, 29, 3, 0), False)):
            with self.subTest(version=version, ok=verified):
                self.version.return_value = version
                self.image.return_value = verified
                self.assertFalse(self.allowed())

    def test_different_late_char_or_overlong_prefix_is_not_equal(self):
        for text in (LABEL+"\ufeff", DELTA+"x", DELTA+" "*200):
            with self.subTest(size=len(text)):
                self.editor.text = text
                self.assertFalse(self.allowed())

    def test_scope_and_marker_still_bound_on_final_read(self):
        for kind in ("marker", "document"):
            with self.subTest(transition=kind):
                seen = []
                def changing(scope, condition):
                    result = self.buttons_root_FindAll(scope, condition)
                    if condition == BTN:
                        seen.append(1)
                        if len(seen) == 1:
                            if kind == "marker":
                                self.editor.CurrentClassName = "ql-editor"
                            else:
                                self.root.children.remove(self.editor)
                                self.other.children.append(self.editor)
                                self.editor.parent = self.other
                    return result
                self.root.FindAll = changing
                try:
                    self.assertFalse(self.allowed())
                finally:
                    self.root.FindAll = self.buttons_root_FindAll
                    self.editor.CurrentClassName = "ql-editor ql-blank"
                    if self.editor.parent is self.other:
                        self.other.children.remove(self.editor)
                        self.root.children.append(self.editor)
                        self.editor.parent = self.root

    def test_unknown_label_and_different_normalization_do_not_authorize(self):
        for raw in ("Ask Gemini\u200b", "问问\u200d Gemini", "问问 Gemini\n\n",
                    "问问 Ｇemini", "描述任务\u200b", "问问 Gemini\x00", "问问 GeminiX"):
            with self.subTest(size=len(raw)):
                self.editor.val = self.editor.text = raw
                self.assertFalse(self.allowed())

    def test_recheck_scoped_send_after_first_observation(self):
        scans = []
        def changing(scope, kind):
            if kind == BTN:
                scans.append(1)
                if len(scans) == 2:
                    Node(self.root, BTN, "发送消息")
            return self.buttons_root_FindAll(scope, kind)
        self.root.FindAll = changing
        self.assertFalse(self.allowed())
        self.assertGreaterEqual(len(scans), 2)


if __name__ == "__main__":
    unittest.main()
