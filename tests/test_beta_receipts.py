"""Exercise account changes around simulated receipt and task polling only."""
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import gd_native as native


class BetaReceipts(unittest.TestCase):
    def setUp(self):
        g = self.g = object.__new__(native.NativeGemini)
        for method in ("_focus_window", "_same_context", "_type_prompt",
                       "_composer_focused", "_has_user_marker"):
            setattr(g, method, Mock(return_value=True))
        g._is_iconic = Mock(return_value=False)
        g._edit, g._restore_focus, g.log = Mock(), Mock(), Mock()
        g._consume_steer_file = Mock(return_value="")
        g.interject = Mock()
        self.empty = dict(stop=False, blank=True)
        self.typed = dict(stop=False, blank=False, send_btn=True, composer="fixture", doc_len=1)
        self.receipt = dict(blank=True, doc_len=2)
        g.snapshot = Mock(side_effect=[self.empty, self.typed, self.receipt])
        self.send = self.mock_attr(native, "_send_inputs", return_value=2)
        self.mock_attr(native, "_user32").GetForegroundWindow.return_value = 1
        self.mock_attr(native.time, "sleep")
        self.exists = self.mock_attr(Path, "is_file", return_value=False)
        self.read = self.mock_attr(Path, "read_text", return_value="fixture\nDONE")

    def mock_attr(self, obj, name, **kwargs):
        p = patch.object(obj, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def test_switch_before_receipt_blocks_read(self):
        verify = Mock(side_effect=[None, None, False])
        with self.assertRaises(native.MaybeSent):
            self.g._submit("fixture", self.g.log, before_send=verify, receipt_marker="fixture")
        self.send.assert_called_once()
        self.assertEqual(self.g.snapshot.call_count, 2)
        self.g._has_user_marker.assert_not_called()

    def test_switch_during_receipt_blocks_acceptance(self):
        verify = Mock(side_effect=[None, None, None, native.ConvNotFound("sensitive")])
        notify = Mock()
        with self.assertRaises(native.MaybeSent) as error:
            self.g.ask_task("fixture", "unused", before_send=verify, marker="fixture", on_sent=notify)
        self.assertNotIn("sensitive", str(error.exception))
        self.send.assert_called_once()
        self.g._has_user_marker.assert_called_once()
        notify.assert_not_called()
        self.g._consume_steer_file.assert_not_called()

    def test_second_poll_checks_before_reading_again(self):
        self.g.snapshot.side_effect = [self.empty, self.typed, self.typed, self.receipt]
        verify = Mock(side_effect=[None, None, None, None, False])
        with self.assertRaises(native.MaybeSent):
            self.g._submit("fixture", self.g.log, before_send=verify, receipt_marker="fixture")
        self.send.assert_called_once()
        self.assertEqual(verify.call_count, 5)
        self.assertEqual(self.g.snapshot.call_count, 3)

    def test_task_first_poll_preserves_pending_steer(self):
        self.g._submit = Mock(return_value=self.receipt)
        self.g._consume_steer_file.return_value = "pending"
        with self.assertRaises(native.MaybeSent):
            self.g.ask_task("fixture", "unused", before_send=lambda: False, steer_file="pending")
        self.g._submit.assert_called_once()
        self.g._consume_steer_file.assert_not_called()
        self.g.interject.assert_not_called()
        self.exists.assert_not_called()

    def test_task_later_poll_blocks_steer_even_without_result(self):
        self.g._submit = Mock(return_value=self.receipt)
        verify = Mock(side_effect=[None, OSError("sensitive")])
        with self.assertRaises(native.MaybeSent) as error:
            self.g.ask_task("fixture", "unused", before_send=verify, steer_file="pending")
        self.assertNotIn("sensitive", str(error.exception))
        self.g._submit.assert_called_once()
        self.g._consume_steer_file.assert_called_once_with("pending")
        self.g.interject.assert_not_called()
        self.read.assert_not_called()

    def test_task_switch_before_result_read(self):
        self.g._submit = Mock(return_value=self.receipt)
        self.exists.return_value = True
        verify = Mock(side_effect=[None, False])
        with self.assertRaises(native.MaybeSent):
            self.g.ask_task("fixture", "unused", before_send=verify)
        self.read.assert_not_called()
        self.g._submit.assert_called_once()
