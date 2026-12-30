"""Synthetic, strict read-only point provider. No Windows client required."""
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

from scripts import identity_uia as i


def rect(left, top, right, bottom):
    return NS(left=left, top=top, right=right, bottom=bottom)


class Element:
    CurrentProcessId = 7
    CurrentIsPassword = CurrentIsOffscreen = False
    CurrentIsEnabled = True
    CurrentBoundingRectangle = rect(-170, 90, -90, 170)
    CurrentAutomationId = CurrentHelpText = ""

    def __init__(self, parent, role, name=""):
        self.parent, self.CurrentControlType = parent, role
        self.name = name
        self.reads = 0

    @property
    def CurrentName(self):
        self.reads += 1
        return self.name


class HoverTests(unittest.TestCase):
    def setUp(self):
        self.win = Element(None, 50032)
        self.win.CurrentBoundingRectangle = rect(-1800, 0, 0, 1200)
        self.doc = Element(self.win, 50030)
        self.button = Element(self.doc, 50000, "账号 Alpha")
        self.image = Element(self.button, 50006)
        self.hit = self.image
        self.point = (-130, 120, 2)
        self.uia = NS(ElementFromPoint=lambda pt: self.hit,
                      CompareElements=lambda a, b: a is b,
                      RawViewWalker=NS(GetParentElement=lambda n: n.parent))
        self.verify = self.enterContext(patch.object(i.native, "_verified_uia_window",
                                                     return_value=(self.win, 7)))
        self.enterContext(patch.object(i.native, "_load_uia",
                                      return_value=(self.uia, NS(tagPOINT=lambda x, y: (x, y)))))
        self.enterContext(patch.object(i.native, "app_exe", return_value="synthetic"))
        self.pointer = self.enterContext(patch.object(i, "_pointer", return_value=self.point))

    def test_scaled_negative_coordinates_verified_twice(self):
        self.assertEqual(i.collect(2, 7), dict(kind=50000, depth=1, props={"name": "账号 Alpha"}))
        self.assertEqual(self.verify.call_count, 2)
        self.assertEqual(self.image.reads + self.doc.reads + self.win.reads, 0)

    def test_foreign_parent_or_unbounded_chain_never_reads_name(self):
        self.doc.CurrentProcessId = 9
        with self.assertRaisesRegex(ValueError, "UNTRUSTED_REGION"):
            i.collect(2, 7)
        self.doc.CurrentProcessId = 7
        self.doc.parent = self.doc
        with self.assertRaisesRegex(ValueError, "UNTRUSTED_REGION"):
            i.collect(2, 7)
        self.assertEqual(self.button.reads, 0)

    def test_unsafe_ancestor_and_tooltip(self):
        for kind in (50004, 50007, 50022, 50029):
            self.doc.CurrentControlType = kind
            with self.assertRaisesRegex(ValueError, "POPUP_OR_OVERLAY|UNTRUSTED_REGION"):
                i.collect(2, 7)
        self.assertEqual(self.button.reads, 0)

    def test_text_alone(self):
        self.hit = Element(self.doc, 50020)
        with self.assertRaisesRegex(ValueError, "NO_ACCOUNT_CONTROL"):
            i.collect(2, 7)
        self.assertEqual(self.hit.reads, 0)

    def test_nested_actions(self):
        self.image.CurrentControlType = 50011
        with self.assertRaisesRegex(ValueError, "MULTIPLE_CONTROLS"):
            i.collect(2, 7)
        self.assertEqual(self.button.reads + self.image.reads, 0)

    def test_missing_and_optional_attributes(self):
        self.image.parent = self.doc
        with self.assertRaisesRegex(ValueError, "MISSING_ATTRIBUTES"):
            i.collect(2, 7)
        self.image.CurrentHelpText = "Google 帐号"
        self.assertEqual(i.collect(2, 7)["props"], {"help": "Google 帐号"})

    def test_center_not_hit_tested(self):
        self.pointer.return_value = (-900, 600, 2)
        self.uia.ElementFromPoint = lambda pt: self.fail()
        with self.assertRaisesRegex(ValueError, "UNTRUSTED_REGION"):
            i.collect(2, 7)

    def test_window_replaced(self):
        self.verify.side_effect = [(self.win, 7), (Element(None, 50032), 7)]
        with self.assertRaisesRegex(ValueError, "WINDOW_CHANGED"):
            i.collect(2, 7)

    def test_pointer_moved(self):
        self.pointer.side_effect = [self.point, (-111, 130, 2)]
        with self.assertRaisesRegex(ValueError, "POINTER_MOVED"):
            i.collect(2, 7)

    def test_provider_error_redacted(self):
        self.pointer.side_effect = ValueError("secret")
        with self.assertRaisesRegex(ValueError, "^PROVIDER_ERROR$") as caught:
            i.collect(2, 7)
        self.assertIsNone(caught.exception.__context__)
