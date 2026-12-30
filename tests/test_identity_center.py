"""Offline center hit tests. The strict fake exposes no text or action APIs."""
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from scripts import identity_center as center


class Node:
    CurrentProcessId = 87
    CurrentIsPassword = CurrentIsOffscreen = CurrentIsKeyboardFocusable = False
    CurrentIsEnabled = True
    CurrentBoundingRectangle = NS(left=-240, top=60, right=-161, bottom=121)

    def __init__(self, kind, parent=None):
        self.CurrentControlType = kind
        self.parent = parent
        self.GetCurrentPropertyValue = Mock(return_value=False)


class CenterTests(unittest.TestCase):
    def setUp(self):
        self.target = Node(50000)
        self.image = Node(50006, self.target)
        self.text = Node(50020, self.image)
        self.mod = NS(tagPOINT=lambda x, y: (x, y))
        self.walk = Mock(side_effect=lambda node: node.parent)
        self.uia = NS(CompareElements=lambda a, b: a is b,
                      ElementFromPoint=Mock(), RawViewWalker=NS(GetParentElement=self.walk))
        self.user = NS(WindowFromPhysicalPoint=Mock(return_value=51), GetAncestor=Mock(return_value=50))
        self.enterContext(patch.object(center.ctypes, "WinDLL", create=True, return_value=self.user))
        self.pid = self.enterContext(patch.object(center.native, "_window_pid", return_value=87))

    def check(self, node, result):
        self.uia.ElementFromPoint.return_value = node
        code = center.classify(self.uia, self.mod, 50, 87, self.target)
        self.assertIn(code, center.REASONS)
        self.assertEqual(code, result)

    def test_direct_physical_negative(self):
        self.check(self.target, "DIRECT")
        self.uia.ElementFromPoint.assert_called_once_with((-201, 90))
        point = self.user.WindowFromPhysicalPoint.call_args.args[0]
        self.assertEqual((point.x, point.y), (-201, 90))
        self.user.GetAncestor.assert_called_once_with(51, 2)
        self.walk.assert_not_called()
        self.target.GetCurrentPropertyValue.assert_not_called()

    def test_child_bounded_to_two_parents(self):
        self.check(self.image, "CHILD")
        self.check(self.text, "CHILD")
        self.walk.reset_mock()
        self.check(Node(50020, self.text), "UNRELATED")
        self.assertEqual(self.walk.call_count, 2)
        for node in (self.text, self.image):
            self.assertEqual({call.args[0] for call in node.GetCurrentPropertyValue.call_args_list},
                             {30028, 30031, 30036, 30041, 30043})

    def test_nested_button_and_unrelated_peer(self):
        self.check(Node(50000), "UNRELATED")
        self.check(Node(50006, Node(50000, self.target)), "UNRELATED")
        self.check(Node(50020), "UNRELATED")
        self.check(Node(50004, self.target), "UNRELATED")

    def test_missing_hit_and_tooltip(self):
        self.check(None, "EMPTY")
        self.check(Node(50022), "POPUP")

    def test_wrong_pid(self):
        self.image.CurrentProcessId = 12
        self.check(self.image, "FOREIGN_PROCESS")
        self.check(self.text, "FOREIGN_PROCESS")

    def test_outside_center(self):
        self.image.CurrentBoundingRectangle = NS(left=-270, top=60, right=-201, bottom=100)
        self.check(self.image, "UNRELATED")
        self.check(self.text, "UNRELATED")

    def test_interactive_or_unknown(self):
        self.image.CurrentIsKeyboardFocusable = True
        self.check(self.image, "INTERACTIVE")
        self.image.CurrentIsKeyboardFocusable = False
        self.image.GetCurrentPropertyValue.side_effect = lambda p: p == 30031
        self.check(self.text, "INTERACTIVE")
        self.image.GetCurrentPropertyValue.side_effect = None
        self.image.GetCurrentPropertyValue.return_value = None
        self.check(self.image, "INTERACTIVE")

    def test_win32_rejections_do_not_hit_test(self):
        self.pid.return_value = 99
        self.check(self.target, "FOREIGN_PROCESS")
        self.pid.return_value = 87
        self.user.GetAncestor.return_value = 60
        self.check(self.target, "POPUP")
        self.user.WindowFromPhysicalPoint.return_value = None
        self.check(self.target, "EMPTY")
        self.uia.ElementFromPoint.assert_not_called()

    def test_bad_target(self):
        self.target.CurrentIsOffscreen = True
        self.check(self.target, "INVALID_TARGET")
        self.user.WindowFromPhysicalPoint.assert_not_called()

    def test_redacted_exception(self):
        self.uia.ElementFromPoint.side_effect = RuntimeError("private")
        self.check(None, "PROVIDER_ERROR")
