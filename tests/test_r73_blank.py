"""Synthetic composer-only UIA snapshots. No real user values or UI exported.

Windows v1.29.3 reported exact != placeholder but normalized == placeholder.
The specific formatting and the editor TextPattern are NOT known from that test.
"""
import contextlib
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gd_native as g

ZH = "问问 Gemini"
EN = "Ask Gemini"


class Editor:
    def __init__(self, value="", mark="ql-editor ql-blank", text=""):
        self.value = value
        self.mark = mark
        self.text = text
        self.CurrentName = "Enter a prompt for Gemini"
        self.last_requested = None
        self.focused = False

    @property
    def CurrentClassName(self):
        return self.mark() if callable(self.mark) else self.mark

    @property
    def CurrentValue(self):
        return self.value() if callable(self.value) else self.value

    def GetCurrentPattern(self, pattern):
        if pattern == 10014 and self.text is None:
            raise ValueError("no text pattern")
        if pattern not in (10002, 10014):
            raise AssertionError(pattern)
        return self

    def QueryInterface(self, interface):
        return self

    @property
    def DocumentRange(self):
        return self

    def GetText(self, count):
        self.last_requested = count
        text = self.text() if callable(self.text) else self.text
        if not isinstance(text, str):
            return text
        return text[:count] if count >= 0 else text

    def SetFocus(self):
        self.focused = True


def actor(editor, all_edits=None):
    obj = object.__new__(g.NativeGemini)
    obj.UIA = NS(IUIAutomationValuePattern=1, IUIAutomationTextPattern=2)
    obj.uia = NS(CompareElements=lambda x, y: x is y)
    obj._find_all = lambda _type: [editor] if all_edits is None else all_edits
    obj._doc = Mock(side_effect=AssertionError("may not inspect surrounding doc text"))
    return obj


class BlankTests(unittest.TestCase):
    def test_known_empty_and_localized_values_kept_raw(self):
        for value in ("", EN, ZH, "描述任务", "接着提问"):
            with self.subTest(value=value):
                e = Editor(value)
                self.assertEqual(actor(e)._value(), (value, True))

    def test_synthetic_presentations_with_marker_and_empty_editor_text(self):
        for value in ("问问\xa0Gemini", "\ufeff问问 Gemini", "问问\u202fGemini\r\n",
                      "\u200bAsk   Gemini\u200b", "  问问 Gemini  "):
            with self.subTest(value=repr(value)):
                e = Editor(value)
                self.assertEqual(actor(e)._value(), (value, True))
                self.assertIn(e.last_requested, range(1, 9))  # never return a full draft

    def test_refuse_untrusted_value_and_whitespace_only_even_with_blank_marker(self):
        for value in ("  ", "\u200b", "\u00a0", ZH + "我的笔记", ZH + "\u200bX", "问问\u202e Gemini",
                      "Ｇemini", "问问 Ｇｅｍｉｎｉ", "Ask\u202e Gemini", "ASK GEMINI", "X" * 1024):
            with self.subTest(value=repr(value[:18])):
                self.assertEqual(actor(Editor(value))._value(), (value, False))

    def test_draft_literal_placeholder_and_markup_drift_fail_closed(self):
        for v in (ZH, "问问\xa0Gemini", EN, ""):
            for mark in ("ql-editor", "ql-editor ql-blank-x", ""):
                with self.subTest(v=v, mark=mark):
                    self.assertEqual(actor(Editor(v, mark))._value(), (v, False))
        for content in (ZH, "x", " ", "\u200b", "\n"):
            with self.subTest(content=content):
                e = Editor("问问\xa0Gemini", text=content)
                self.assertEqual(actor(e)._value(), (e.value, False))

    def test_no_text_pattern_for_nonempty_or_broken_value_refuses(self):
        for v, text in (("", None), ("", "real draft"), (ZH, None), ("问问\xa0Gemini", None), (ZH, 0), (ZH, "draft")):
            with self.subTest(v=v, text=text):
                self.assertFalse(actor(Editor(v, text=text))._value()[1])
        for value in (None, False):
            self.assertEqual(actor(Editor(value))._value(), ("", False))

    def test_changing_value_or_mark_or_identity_is_not_blank(self):
        def varying(*values):
            return iter(values).__next__
        for value, mark in ((varying(ZH, "user draft"), "ql-editor ql-blank"),
                            (ZH, varying("ql-editor ql-blank", "ql-editor ql-blank", "ql-editor"))):
            self.assertFalse(actor(Editor(value, mark))._value()[1])
        e = Editor(ZH)
        a = actor(e)
        a._edit = Mock(side_effect=[e, Editor(ZH)])
        self.assertFalse(a._value()[1])

    def test_text_range_changes_after_first_empty_read_refuse(self):
        for raw in ("", ZH, "问问\xa0Gemini"):
            for changed in ("X", " ", "\u200b", None, False):
                with self.subTest(raw=repr(raw), changed=repr(changed)):
                    values = iter(("", changed))
                    e = Editor(raw, text=values.__next__)
                    self.assertEqual(actor(e)._value(), (raw, False))

    def test_missing_or_multiple_editors_refuses(self):
        for rows in ([], [Editor(), Editor()]):
            self.assertEqual(actor(None, rows)._value(), ("", False))

    def test_new_chat_does_not_invoke_or_type_when_blank_unknown(self):
        e = Editor("问问\xa0Gemini", text="my draft")
        a = actor(e)
        a._doc = Mock(return_value=object())  # scope preflight, not composer text
        a._temporarily_visible = contextlib.nullcontext
        a.wait_idle = Mock()
        a._find_new_chat_element = Mock()
        with self.assertRaises(g.PageNotReady):
            a.new_chat()
        a._find_new_chat_element.assert_not_called()
        self.assertFalse(a._type_prompt("SYNTHETIC", lambda: True))
        self.assertFalse(e.focused)

if __name__ == "__main__":
    unittest.main()
