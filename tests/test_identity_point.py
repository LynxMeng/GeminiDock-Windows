"""0.7.8: synthetic UIA identities only, no client or backend."""
import contextlib
import io
import json
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from scripts import identity_point as p

SECRET = "secret@example.invalid"
HIT = dict(kind=50000, depth=0, props={"name": "账号 " + SECRET})
CTX = 12345, 23456, (123, 234)
MISS = ValueError("NO_ACCOUNT_ADDRESS")


class PointTests(unittest.TestCase):
    def setUp(self):
        def mock(obj, name, val=None):
            return self.enterContext(patch.object(obj, name, return_value=val))
        self.context = mock(p.probe, "context", CTX)
        entries = {"private-row": ("user1", {SECRET})}
        self.snapshot = mock(p.check, "snapshot", (NS(alias="user1", key="private-row"), entries, None))
        self.auto = mock(p.auto, "collect", HIT)
        self.hover = mock(p.hover, "collect", HIT)
        mock(p.time, "sleep")
        self.forbidden = [mock(p.native, name) for name in ("NativeGemini", "_send_inputs")]
        self.forbidden.append(self.enterContext(patch("socket.socket.connect")))
        self.node = NS(CurrentProcessId=CTX[1], CurrentControlType=50000,
                       CurrentName=HIT["props"]["name"], CurrentIsPassword=False,
                       CurrentIsOffscreen=False, CurrentIsEnabled=True,
                       CurrentBoundingRectangle=NS(left=900, top=10, right=950, bottom=60))
        self.listing = NS(Length=1, GetElement=Mock(return_value=self.node))
        self.win = NS(FindAll=Mock(return_value=self.listing),
                      CurrentBoundingRectangle=NS(left=0, top=0, right=1000, bottom=800),
                      CurrentProcessId=CTX[1])
        self.uia = NS(CreatePropertyCondition=Mock(), CompareElements=lambda x,y: x is y,
                      ElementFromPoint=Mock(return_value=self.node),
                      RawViewWalker=NS(GetParentElement=lambda _: self.win))
        mod = NS(tagPOINT=lambda x,y:NS(x=x,y=y), UIA_ControlTypePropertyId=30003, TreeScope_Descendants=4)
        mock(p.native, "_load_uia", (self.uia, mod))
        mock(p.native, "_verified_uia_window", (self.win, CTX[1]))
        mock(p.native, "app_exe")
        mock(p.hover, "_pointer", (925, 35, 1))
        mock(p.auto, "_scale", 1)
        self.enterContext(patch.object(p.ctypes, "WinDLL", create=True,
                                      return_value=NS(GetPhysicalCursorPos=Mock(return_value=1))))

    def run_probe(self, reason):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = p.main()
        for guard in self.forbidden:
            guard.assert_not_called()
        for value in (SECRET, "private-row", "user1", "12345", "23456"):
            self.assertNotIn(value, out.getvalue() + err.getvalue())
        data = json.loads(out.getvalue())
        self.assertFalse(data["authorized"])
        self.assertEqual(data["reason"], reason)
        self.assertEqual(rc, 0 if reason == "UNIQUE_ADDRESS_MATCH" else 13)
        return data

    def test_auto_no_manual_prompt(self):
        self.assertEqual(self.run_probe("UNIQUE_ADDRESS_MATCH")["mode"], "automatic")
        self.hover.assert_not_called()

    def test_delayed_provider(self):
        self.auto.side_effect = [MISS, HIT, HIT, HIT, HIT]
        self.assertEqual(self.run_probe("UNIQUE_ADDRESS_MATCH")["settled"], "FOUND")
        self.hover.assert_not_called()

    def test_actual_077_miss_but_point_stable(self):
        self.auto.side_effect = MISS
        self.snapshot.return_value[1]["private-row"] = ("user1", set())
        data = self.run_probe("NO_SHARED_IDENTIFIER")
        self.assertEqual(data["reads"], 3)
        self.assertEqual(data["away"], "SAME_NAME")
        self.assertTrue(data["passes_scope"] and data["center_same"])
        self.assertEqual(data["enumerated"], 1)
        self.assertEqual(data["during"], "NO_ACCOUNT_ADDRESS")

    def test_not_listed(self):
        self.auto.side_effect = MISS
        self.listing.Length = 0
        self.assertEqual(self.run_probe("UNIQUE_ADDRESS_MATCH")["enumerated"], 0)

    def test_ambiguous_no_fallback(self):
        self.auto.side_effect = ValueError("MULTIPLE_CANDIDATES")
        self.run_probe("MULTIPLE_CANDIDATES")
        self.hover.assert_not_called()

    def test_hover_wrong_account(self):
        self.auto.side_effect = MISS
        self.snapshot.return_value[1]["private-row"] = ("user1", {"other@example.invalid"})
        self.run_probe("ACCOUNT_MISMATCH")

    def test_disagreement(self):
        self.auto.side_effect = [MISS, MISS, dict(HIT, props={"name":"other@example.invalid"})]
        self.run_probe("LOCATOR_CONFLICT")

    def test_change_after_initial(self):
        self.auto.side_effect = [HIT, MISS]
        self.run_probe("WINDOW_SIGNAL_CHANGED")
        self.hover.assert_not_called()

    def test_signal_change_during_hover(self):
        self.auto.side_effect = MISS
        self.hover.side_effect = [HIT, dict(HIT,props={"name":"other@example.invalid"})]
        self.run_probe("WINDOW_SIGNAL_CHANGED")

    def test_no_read_on_different_element(self):
        self.auto.side_effect = MISS
        self.uia.ElementFromPoint.side_effect = [self.node, self.node, NS(CurrentProcessId=CTX[1])]
        data = self.run_probe("POINT_NOT_REPRODUCED")
        self.assertEqual(data["away"], "OTHER_ELEMENT")

    def test_hover_only_address(self):
        self.auto.side_effect = MISS
        def lookup(point):
            if self.uia.ElementFromPoint.call_count == 3:
                self.node.CurrentName = "账号"
            return self.node
        self.uia.ElementFromPoint.side_effect = lookup
        data = self.run_probe("POINT_NOT_REPRODUCED")
        self.assertEqual(data["away"], "ADDRESS_ABSENT")
        self.assertEqual(data["comparison"], "UNIQUE_ADDRESS_MATCH")

    def test_config_change(self):
        self.snapshot.side_effect = [self.snapshot.return_value, None]
        self.run_probe("CONFIG_CHANGED")

    def test_restart(self):
        self.context.side_effect = [CTX, p.probe.Stop("WINDOW_CHANGED")]
        self.run_probe("WINDOW_CHANGED")

    def test_private_error(self):
        self.auto.side_effect = MISS
        self.hover.side_effect = ValueError(SECRET)
        self.run_probe("PROVIDER_ERROR")
