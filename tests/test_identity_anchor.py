"""Regression for a center miss before the first 078 read."""
import contextlib
import io
import json
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch
from scripts import identity_anchor as a

PRIVATE = "private@example.invalid"
HIT = dict(kind=50000, depth=0, props={"name": "账号 " + PRIVATE})


class AnchorTests(unittest.TestCase):
    def setUp(self):
        def mock(obj, name, value=None):
            return self.enterContext(patch.object(obj, name, return_value=value))
        self.context = mock(a.probe, "context", (31234, 41234, (11, 99)))
        self.entries = {"private-key": ("user1", {PRIVATE})}
        self.state = mock(a.check, "snapshot", (NS(key="private-key", alias="user1"), self.entries, None))
        mock(a.time, "sleep")
        self.hover = mock(a.hover, "collect", HIT)
        mock(a.hover, "_pointer", (925, 30, 1))
        self.node = NS(CurrentName=HIT["props"]["name"], CurrentProcessId=41234,
                       CurrentControlType=50000, CurrentIsOffscreen=False,
                       CurrentIsPassword=False, CurrentIsEnabled=True,
                       CurrentBoundingRectangle=NS(left=900, top=10, right=950, bottom=60))
        self.listing = NS(Length=1, GetElement=Mock(return_value=self.node))
        win = NS(FindAll=Mock(return_value=self.listing), CurrentProcessId=41234,
                 CurrentBoundingRectangle=NS(left=0, top=0, right=1000, bottom=800))
        mod = NS(tagPOINT=lambda x,y:NS(x=x,y=y), UIA_ControlTypePropertyId=30003, TreeScope_Descendants=4)
        uia = NS(ElementFromPoint=Mock(return_value=self.node), CompareElements=lambda x,y:x is y,
                 CreatePropertyCondition=Mock(), RawViewWalker=NS(GetParentElement=lambda node:win))
        mock(a.native, "_load_uia", (uia, mod))
        mock(a.native, "_verified_uia_window", (win, 41234))
        mock(a.native, "app_exe")
        self.center = mock(a.center, "classify", "DIRECT")
        self.auto = mock(a.auto, "collect", HIT)
        self.away = mock(a.point, "away", "SAME_NAME")
        self.forbidden = [mock(a.native, n) for n in ("_send_inputs", "NativeGemini")]
        self.forbidden.append(self.enterContext(patch("socket.socket.connect")))

    def run_check(self, code):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = a.main()
        for mock in self.forbidden:
            mock.assert_not_called()
        for private in (PRIVATE, "user1", "private-key", "31234", "41234"):
            self.assertNotIn(private, out.getvalue() + err.getvalue())
        data = json.loads(out.getvalue())
        self.assertIs(data["authorized"], False)
        self.assertEqual(data["reason"], code)
        self.assertEqual(rc, 0 if code == "UNIQUE_ADDRESS_MATCH" else 13)
        return data

    def test_original_overlay_retains_comparison(self):
        self.entries["private-key"] = ("user1", set())
        self.center.side_effect = ["CHILD", "FOREIGN_PROCESS"]
        self.auto.side_effect = ValueError("POPUP_OR_OVERLAY")
        data = self.run_check("POPUP_OR_OVERLAY")
        self.assertEqual(data["comparison"], "NO_SHARED_IDENTIFIER")
        self.assertEqual(data["reads"], 3)
        self.assertEqual(data["center_hover"], "CHILD")
        self.assertEqual(data["center_away"], "FOREIGN_PROCESS")

    def test_positive_diagnostic(self):
        data = self.run_check("UNIQUE_ADDRESS_MATCH")
        self.assertEqual(data["enumerated"], 1)
        self.assertTrue(data["passes_scope"])

    def test_non_direct_cannot_pass(self):
        for code in a.center.REASONS - {"DIRECT"}:
            self.center.return_value = code
            self.run_check("CENTER_NOT_DIRECT")

    def test_077_miss_keeps_evidence(self):
        self.auto.side_effect = ValueError("NO_ACCOUNT_ADDRESS")
        self.assertEqual(self.run_check("AUTO_NOT_REPRODUCED")["reads"], 3)

    def test_other_account(self):
        self.entries["private-key"] = ("user1", {"other@example.invalid"})
        self.run_check("ACCOUNT_MISMATCH")
        self.auto.assert_not_called()

    def test_conflicting_locator(self):
        self.auto.return_value = dict(HIT, props={"name":"other@example.invalid"})
        self.run_check("LOCATOR_CONFLICT")

    def test_duplicate(self):
        self.listing.Length = 2
        self.run_check("MULTIPLE_CANDIDATES")

    def test_hover_only(self):
        self.away.return_value = "ADDRESS_ABSENT"
        self.run_check("POINT_NOT_REPRODUCED")

    def test_lost_anchor(self):
        self.node.CurrentName = "other@example.invalid"
        self.run_check("WINDOW_SIGNAL_CHANGED")

    def test_changed_record(self):
        self.state.side_effect = [self.state.return_value, None]
        self.run_check("CONFIG_CHANGED")
        self.hover.assert_not_called()

    def test_replaced_window(self):
        self.context.side_effect = [self.context.return_value, a.probe.Stop("WINDOW_CHANGED")]
        self.run_check("WINDOW_CHANGED")

    def test_redaction(self):
        self.center.return_value = PRIVATE
        self.run_check("PROVIDER_ERROR")
        self.hover.side_effect = RuntimeError(PRIVATE)
        self.run_check("PROBE_ERROR")
