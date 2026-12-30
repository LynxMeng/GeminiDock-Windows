"""Synthetic snapshots and mocked keyboard only. No application connection."""
import unittest
from unittest.mock import Mock, patch

import gd_native as native


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        for name in ("_user32", "_send_inputs"):
            mock = patch.object(native, name)
            self.addCleanup(mock.stop)
            setattr(self, name, mock.start())
        self._user32.GetForegroundWindow.return_value = 7
        self._send_inputs.return_value = 2
        g = self.g = object.__new__(native.NativeGemini)
        for method in ("_focus_window", "_same_context", "_type_prompt",
                       "_composer_focused", "_has_user_marker"):
            setattr(g, method, Mock(return_value=True))
        g._is_iconic = Mock(return_value=False)
        g._edit, g._restore_focus, g.log = Mock(), Mock(), Mock()
        g._doc, g.uia, g._turn_nodes = Mock(), Mock(), Mock(return_value=[])
        self.empty = dict(stop=False, blank=True)
        self.typed = dict(stop=False, blank=False, send_btn=True, composer="fixture", doc_len=1)
        self.receipt = dict(blank=True, doc_len=2)
        g.snapshot = Mock(side_effect=[self.empty, self.typed, self.receipt])

    def test_pre_enter_failure_is_not_uncertain(self):
        self.g.snapshot.side_effect = [self.empty, RuntimeError()]
        with self.assertRaises(RuntimeError):
            self.g._submit("fixture", self.g.log)
        self._send_inputs.assert_not_called()

    def test_receipt_read_failure_after_enter(self):
        self.g.snapshot.side_effect = [self.empty, self.typed, RuntimeError("sensitive")]
        with self.assertRaises(native.MaybeSent) as error:
            self.g._submit("fixture", self.g.log)
        self.assertNotIn("sensitive", str(error.exception))
        self._send_inputs.assert_called_once()
        self.g._restore_focus.assert_called_once()

    def test_marker_failure_after_enter(self):
        self.g._has_user_marker.side_effect = native.ConvNotFound("changed")
        with self.assertRaises(native.MaybeSent):
            self.g._submit("fixture", self.g.log, receipt_marker="fixture")
        self._send_inputs.assert_called_once()

    def test_chat_uses_confirmed_receipt_without_rereading(self):
        callback = Mock()
        with self.assertRaises(native.ReplyTimeout):
            self.g.ask("fixture", marker="fixture", on_sent=callback, timeout_sec=0)
        callback.assert_called_once_with(self.receipt)
        self.assertEqual(self.g.snapshot.call_count, 3)

    def test_task_uses_confirmed_receipt_without_rereading(self):
        callback = Mock()
        with self.assertRaises(native.ReplyTimeout):
            self.g.ask_task("fixture", "unused", marker="fixture", on_sent=callback, timeout_sec=0)
        callback.assert_called_once_with(self.receipt)
        self.assertEqual(self.g.snapshot.call_count, 3)

    def test_callback_failure_is_uncertain_and_never_retried(self):
        callback = Mock(side_effect=OSError("sensitive"))
        with self.assertRaises(native.MaybeSent) as error:
            self.g.ask("fixture", marker="fixture", on_sent=callback, timeout_sec=0)
        self.assertNotIn("sensitive", str(error.exception))
        callback.assert_called_once()
        self._send_inputs.assert_called_once()
        self.g._restore_focus.assert_called_once()
