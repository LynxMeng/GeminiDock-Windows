"""Only synthetic fixtures, never the workstation profile."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import identity_flags as p

PRIVATE = "fixture@example.invalid"
READY = (11111, 22222, (33333, 44444))
NOW = 1800000000000
HIT = dict(kind=50000, depth=0, props={"name":"Google 账号 (" + PRIVATE + ")"})


class PointerTests(unittest.TestCase):
    def setUp(self):
        enter = self.enterContext
        self.home = Path(enter(tempfile.TemporaryDirectory()))
        self.cfg = self.home / "local/Google/Gemini/Config/account_config"
        self.ptr = self.home / "roaming/Gemini/flags/active_account.json"
        self.cache = self.ptr.with_name("user1.json")
        self.cfg.parent.mkdir(parents=True)
        self.ptr.parent.mkdir(parents=True)
        self.cfg.write_bytes(b'\x22\x05user1\x32\x09\x0a\x05user1\x10\x01\x32\x09\x0a\x05user2\x10\x02')
        self.pointer("user1")
        self.payload({"oPEP7c": PRIVATE})
        enter(patch.dict(os.environ, LOCALAPPDATA=str(self.home/"local"), APPDATA=str(self.home/"roaming"),
                         GEMINIDOCK_USER_ALIAS="", GEMINI_APP_RUN_USER_ALIAS=""))
        enter(patch.object(p.time,"sleep"))
        enter(patch.object(p.time,"time_ns",return_value=NOW*1000000))
        self.ctx = enter(patch.object(p.probe,"context",return_value=READY))
        self.auto = enter(patch.object(p.locator,"collect",return_value=HIT))
        self.hover = enter(patch.object(p.hover,"collect",return_value=HIT))
        self.io = enter(patch.object(p,"read_file",wraps=p.read_file))
        self.forbidden = [enter(patch(name,side_effect=AssertionError)) for name in (
            "gd_account._snapshot","gd_account._records","gd_account._read",
            "gd_native._send_inputs","gd_native.NativeGemini","socket.socket.connect","subprocess.Popen",
            "os.listdir", "os.scandir")]

    def pointer(self,value):
        self.ptr.write_text(json.dumps({"activeAccountId":value}), encoding="utf8")

    def payload(self, value, stamp=NOW):
        self.cache.write_text(json.dumps({"rawWizPayload": json.dumps(value), "updatedAtMs":stamp}),
                              encoding="utf8")

    def check(self, reason):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = p.main()
        for fn in self.forbidden:
            fn.assert_not_called()
        for call in self.io.call_args_list:
            self.assertIn(call.args[0], (self.cfg,self.ptr,self.cache))
        for secret in ("11111", PRIVATE, "user1", "secret", str(self.home), "22222"):
            self.assertNotIn(secret,out.getvalue()+err.getvalue())
        data = json.loads(out.getvalue())
        self.assertEqual(data["reason"],reason)
        self.assertIs(data["authorized"],False)
        self.assertEqual(code,0 if reason=="ALIAS_CACHE_WINDOW_CORRELATED" else 13)
        return data

    def test_match(self):
        report = self.check("ALIAS_CACHE_WINDOW_CORRELATED")
        self.assertEqual(report["reads"],3)
        self.assertEqual(self.auto.call_count,3)
        self.assertEqual(self.io.call_count,21)
        self.assertTrue(report["alias_match"] and report["window_match"])

    def test_inverted(self):
        self.payload({"oPEP7c":"other@example.invalid"})
        self.check("WINDOW_ADDRESS_MISMATCH")

    def test_pointer_cannot_override(self):
        self.pointer("user2")
        self.check("POINTER_CONFIG_MISMATCH")
        self.auto.assert_not_called()
        self.assertEqual(self.io.call_count,2)

    def test_address_is_not_map(self):
        self.pointer(PRIVATE)
        self.assertTrue(self.check("WINDOW_ONLY")["window_match"])
        self.assertTrue(all(c.args[0]!=self.cache for c in self.io.call_args_list))

    def test_opaque_or_default_never_used_as_path(self):
        for value, reason in [("default","DEFAULT_POINTER"),("../secret","OPAQUE_POINTER"),
                              ("1234567890123456789","OPAQUE_POINTER")]:
            self.pointer(value)
            self.check(reason)
        self.auto.assert_not_called()
        self.assertTrue(all(c.args[0]!=self.cache for c in self.io.call_args_list))

    def test_nested_or_similar_fields_not_evidence(self):
        self.payload({"email":PRIVATE,"data":{"oPEP7c":PRIVATE}})
        self.check("ALIAS_ONLY")
        self.auto.assert_not_called()

    def test_missing_cache(self):
        self.cache.unlink()
        self.check("CACHE_ABSENT")
        self.auto.assert_not_called()

    def test_missing_pointer(self):
        self.ptr.unlink()
        self.check("POINTER_ABSENT")

    def test_hardlink(self):
        os.link(self.cache,self.cache.with_suffix(".copy"))
        self.check("UNSAFE_FILE")

    def test_oversize(self):
        self.ptr.write_bytes(b"x"*8193)
        self.check("POINTER_SIZE")

    def test_unknown_or_stale_timestamp(self):
        for stamp in (NOW+1, NOW-301000, True, None):
            self.payload({"oPEP7c":PRIVATE},stamp)
            self.check("CACHE_NOT_FRESH")

    def test_duplicate_fields(self):
        self.ptr.write_text('{"activeAccountId":"user1","activeAccountId":"user1"}')
        self.check("POINTER_INVALID")
        self.pointer("user1")
        self.cache.write_text(json.dumps({"rawWizPayload":'{"oPEP7c":"a","oPEP7c":"b"}'}))
        self.check("PAYLOAD_INVALID")

    def test_alias_constraints(self):
        with patch.dict(os.environ,GEMINIDOCK_USER_ALIAS="user2"):
            self.check("CONSTRAINT_MISMATCH")
        self.auto.assert_not_called()

    def test_bad_wire(self):
        self.cfg.write_bytes(self.cfg.read_bytes()+b'\x22\x05user1')
        self.check("CONFIG_UNVERIFIED")
        self.auto.assert_not_called()

    def test_switch_during_read(self):
        def swap(*args):
            self.pointer("user2")
            return HIT
        self.auto.side_effect=swap
        self.check("POINTER_CONFIG_MISMATCH")

    def test_changed_cache(self):
        def swap(*args):
            self.payload({"oPEP7c":"other@example.invalid"})
            return HIT
        self.auto.side_effect=swap
        self.check("LOCAL_CHANGED")

    def test_window_replaced(self):
        self.ctx.side_effect=[READY, p.probe.Stop("WINDOW_CHANGED")]
        self.check("WINDOW_CHANGED")

    def test_window_signal_change(self):
        self.auto.side_effect=[HIT,dict(HIT,props={"name":"账号 b@example.invalid"})]
        self.check("WINDOW_SIGNAL_CHANGED")

    def test_overlay_stops(self):
        self.auto.side_effect=ValueError("POPUP_OR_OVERLAY")
        self.check("POPUP_OR_OVERLAY")
        self.hover.assert_not_called()

    def test_no_account_marker(self):
        self.auto.return_value=dict(HIT,props={"name":PRIVATE})
        self.check("WINDOW_SIGNAL_UNVERIFIED")

    def test_fallback_only_on_initial_absence(self):
        self.auto.side_effect=ValueError("NO_ACCOUNT_ADDRESS")
        self.assertEqual(self.check("ALIAS_CACHE_WINDOW_CORRELATED")["window"],"hover")
        self.assertEqual(self.hover.call_count,3)

    def test_exception_redaction(self):
        self.auto.side_effect=ValueError(PRIVATE)
        self.check("PROVIDER_ERROR")
        self.auto.side_effect=RuntimeError("secret")
        self.check("PROBE_ERROR")
