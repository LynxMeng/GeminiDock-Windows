"""Synthetic UIA structure. No calls into a live Windows desktop."""
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from scripts import identity_locator as loc


def rect(left, top, right, bottom):
    return NS(left=left, top=top, right=right, bottom=bottom)


class Node:
    CurrentProcessId = 20
    CurrentIsOffscreen = CurrentIsPassword = False
    CurrentIsEnabled = True
    CurrentAutomationId = ""
    CurrentBoundingRectangle = rect(-260, 188, -180, 268)

    def __init__(self, parent, role=50000, name="帐号 (fake@example.invalid)"):
        self.parent = parent
        self.CurrentControlType = role
        self.name = Mock(return_value=name)

    @property
    def CurrentName(self):
        return self.name()


class AutomaticLocatorTests(unittest.TestCase):
    def setUp(self):
        self.win = Node(None, 50032)
        self.win.CurrentBoundingRectangle = rect(-2100, 0, 0, 1200)
        self.doc = Node(self.win, 50030)
        self.button = Node(self.doc)
        self.listing = NS(Length=1, GetElement=Mock(return_value=self.button))
        self.win.FindAll = Mock(return_value=self.listing)
        self.uia = NS(CreatePropertyCondition=Mock(return_value="condition"),
                      RawViewWalker=NS(GetParentElement=lambda n: n.parent),
                      CompareElements=lambda n, m: n is m,
                      ElementFromPoint=Mock(return_value=self.button))
        mod = NS(tagPOINT=lambda x, y: (x, y), TreeScope_Descendants=4,
                 UIA_ControlTypePropertyId=30003)
        self.enterContext(patch.object(loc, "_scale", return_value=2))
        self.enterContext(patch.object(loc.native, "_load_uia", return_value=(self.uia, mod)))
        self.enterContext(patch.object(loc.native, "app_exe", return_value="synthetic"))
        self.verify = self.enterContext(patch.object(loc.native, "_verified_uia_window",
                                                     return_value=(self.win, 20)))

    def tearDown(self):
        self.doc.name.assert_not_called()
        self.win.name.assert_not_called()

    def fails(self, reason):
        with self.assertRaisesRegex(ValueError, "^" + reason + "$") as blocked:
            loc.collect(10, 20)
        self.assertIn(reason, loc.REASONS)
        self.assertIsNone(blocked.exception.__context__)

    def test_physical_center_and_scoped_button_only(self):
        self.button.CurrentAutomationId = "profile"
        self.assertEqual(loc.collect(10, 20), dict(kind=50000, depth=0, props=dict(
            name="帐号 (fake@example.invalid)", automation="profile")))
        self.uia.CreatePropertyCondition.assert_called_once_with(30003, 50000)
        self.win.FindAll.assert_called_once_with(4, "condition")
        self.uia.ElementFromPoint.assert_called_once_with((-220, 228))
        self.assertEqual(self.verify.call_count, 2)

    def test_unrelated_buttons_never_read(self):
        other = [Node(self.doc), Node(self.doc), Node(self.doc), Node(self.doc),
                 Node(Node(self.doc, 50007)), Node(Node(self.doc, 50004))]
        other[0].CurrentBoundingRectangle = rect(-1000, 550, -900, 620)
        other[1].CurrentBoundingRectangle = rect(-1000, 10, 0, 120)
        other[2].CurrentIsOffscreen = True
        other[3].CurrentIsPassword = True
        self.listing.Length = len(other) + 1
        self.listing.GetElement.side_effect = other + [self.button]
        self.assertEqual(loc.collect(10, 20)["kind"], 50000)
        for item in other:
            item.name.assert_not_called()

    def test_changed_name(self):
        self.button.name.side_effect = ["one@example.invalid", "two@example.invalid"]
        self.fails("UI_UNSTABLE")

    def test_overlay_same_process(self):
        overlay = Node(self.win)
        self.uia.ElementFromPoint.return_value = overlay
        self.fails("POPUP_OR_OVERLAY")
        overlay.name.assert_not_called()

    def test_duplicated_button_even_same_address(self):
        self.listing.Length = 2
        self.listing.GetElement.side_effect = [self.button, Node(self.doc)]
        self.fails("MULTIPLE_CANDIDATES")

    def test_ambiguous_address(self):
        self.button.name.return_value = "one@example.invalid two@example.invalid"
        self.fails("MULTIPLE_CANDIDATES")

    def test_no_address(self):
        self.button.name.return_value = "Google 账号"
        self.fails("NO_ACCOUNT_ADDRESS")

    def test_no_button(self):
        self.listing.Length = 0
        self.fails("NO_ACCOUNT_CONTROL")

    def test_wrong_process(self):
        self.doc.CurrentProcessId = 21
        self.fails("UNTRUSTED_REGION")
        self.button.name.assert_not_called()

    def test_stale_window(self):
        self.verify.side_effect = [(self.win, 20), (Node(None, 50032), 20)]
        self.fails("WINDOW_CHANGED")

    def test_error_redacted(self):
        self.button.name.side_effect = ValueError("confidential@example.invalid")
        self.fails("PROVIDER_ERROR")

    def test_bounded_count(self):
        self.listing.Length = 513
        self.fails("CONTROL_LIMIT")
        self.listing.GetElement.assert_not_called()
