"""0.7.4 native compatibility regression tests; all nodes/formatting synthetic."""
import contextlib
import unittest
from unittest.mock import patch

from test_r73_qa import actor, doc, edit, Node, BTN, PID, LABEL, n

# The live diagnostics disclosed shape and length, not the actual extra character.
RAW = LABEL + "\u200b"
MODE = "打开模式选择器，当前模式为“Neon”"


class Blank1293(unittest.TestCase):
    def setUp(self):
        self.a = a = actor()
        a.win.CurrentNativeWindowHandle = a.hwnd
        self.d = doc(a.win)
        self.e = edit(self.d, RAW, RAW)
        self.mode = Node(self.d, BTN, MODE)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        for key, val in (("_file_version", (1, 29, 3, 0)), ("find_main_window", a.hwnd),
                         ("_verified_process", True), ("_window_pid", PID)):
            self.stack.enter_context(patch.object(n, key, return_value=val))

    def obs(self):
        raw, f = self.a._inspect_blank(self.e)
        self.assertEqual(raw, self.e.val)
        self.assertNotIn(raw, list(f.values()))
        return f

    def test_distinguishes_two_positive_routes_without_logging_or_page_reads(self):
        f = self.obs()
        self.assertIs(f["blank_confirmed"], True)
        self.assertIs(f["editor_text_empty"], False)
        self.assertIs(f["editor_text_equals_value"], True)
        self.assertIs(f["send_controls_clear"], True)
        self.assertIs(f["mirrored_placeholder_confirmed"], True)
        self.assertGreaterEqual(self.e.range_requests.count(len(RAW)+1), 2)
        self.assertEqual(self.d.pattern_reads, [])
        self.e.text = ""
        f = self.obs()
        self.assertIs(f["blank_confirmed"], True)
        self.assertIs(f["editor_text_empty"], True)
        self.assertIs(f["mirrored_placeholder_confirmed"], False)

    def test_missing_anchor_or_unexpected_control_metadata(self):
        for name, enabled, offscreen in (("", True, False), ("发送", None, False),
                ("Stop generating", True, False), ("发送消息", True, False), ("test", True, None)):
            with self.subTest(name=name, enabled=enabled, offscreen=offscreen):
                b = Node(self.d, BTN, name)
                b.CurrentIsEnabled, b.CurrentIsOffscreen = enabled, offscreen
                self.assertFalse(self.obs()["blank_confirmed"])
                self.d.children.remove(b)
        self.mode.CurrentName = "Other"
        self.assertFalse(self.obs()["blank_confirmed"])

    def test_invalid_uia_booleans_do_not_prove_a_visible_editor_doc_or_window(self):
        for node in (self.a.win, self.d, self.e):
            for key, invalid in (("CurrentIsOffscreen", None), ("CurrentIsEnabled", 2)):
                with self.subTest(role=node.CurrentControlType, prop=key):
                    with patch.object(node, key, invalid):
                        self.assertFalse(self.obs()["blank_confirmed"])

    def test_no_unknown_form_can_open_mirrored_route(self):
        for value in (LABEL, "\ufeff"+LABEL, LABEL+"\u202e", LABEL+"  ", "Ask Gemini", " ",
                      LABEL+"private", "问问 Ｇemini", "问问\u00a0Gemini"):
            with self.subTest(length=len(value)):
                self.e.val = self.e.text = value
                self.assertFalse(self.obs()["blank_confirmed"])

    def test_scoped_nodes_cannot_escape_or_be_replaced_during_sampling(self):
        def t_body(mode):
            find = self.d.FindAll
            observed = []
            def move(scope, kind):
                if kind == BTN:
                    observed.append(1)
                    if len(observed) == 2:
                        if mode == "replace":
                            self.d.children.remove(self.mode)
                            self.mode = Node(self.d, BTN, MODE)
                        elif mode == "reparent":
                            self.mode.parent = self.a.win
                return find(scope, kind)
            with patch.object(self.d, "FindAll", move):
                self.assertFalse(self.obs()["blank_confirmed"])
                self.assertGreaterEqual(len(observed), 2)
        for mode in ("replace", "reparent"):
            with self.subTest(mode=mode):
                t_body(mode)

    def test_hidden_suffix_and_stale_css_and_nonmatching_value_preserve_draft(self):
        for cls, text in (("ql-editor", RAW), ("ql-editor ql-blank", RAW+"x"),
                          ("ql-editor ql-blank", LABEL+"\ufeff")):
            with self.subTest(css=cls, length=len(text)):
                self.e.CurrentClassName, self.e.text = cls, text
                self.assertFalse(self.obs()["blank_confirmed"])


if __name__ == "__main__":
    unittest.main()
