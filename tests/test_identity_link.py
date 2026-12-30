"""Only synthetic fixtures, never the workstation profile."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import identity_flags as p, identity_link as link

PRIVATE = "fixture@example.invalid"
READY = (11111, 22222, (33333, 44444))
NOW = 1800000000000
HIT = dict(kind=50000, depth=0, props={"name":"Google 账号 (" + PRIVATE + ")"})


class LinkTests(unittest.TestCase):
    def setUp(self):
        enter = self.enterContext
        self.home = Path(enter(tempfile.TemporaryDirectory()))
        self.cfg = self.home / "local/Google/Gemini/Config/account_config"
        self.ptr = self.home / "roaming/Gemini/flags/active_account.json"
        self.cache = self.ptr.with_name("cc6d96611cffa9f02c3626f0.json")
        self.cfg.parent.mkdir(parents=True)
        self.ptr.parent.mkdir(parents=True)
        self.cfg.write_bytes(b'\x22\x05user1\x32\x09\x0a\x05user1\x10\x01\x32\x09\x0a\x05user2\x10\x02')
        self.pointer(self.cache.stem)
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
            code = link.main()
        for fn in self.forbidden:
            fn.assert_not_called()
        for call in self.io.call_args_list:
            self.assertIn(call.args[0], (self.cfg,self.ptr,self.cache))
        for secret in (self.cache.stem, "11111", PRIVATE, "user1", "secret", str(self.home), "22222"):
            self.assertNotIn(secret,out.getvalue()+err.getvalue())
        data = json.loads(out.getvalue())
        self.assertEqual(data["reason"],reason)
        self.assertIs(data["authorized"],False)
        self.assertEqual(code,13)
        return data

    def test_exact_published_convention(self):
        self.assertEqual(link.cache_name(PRIVATE), self.cache.stem)
        self.assertEqual(link.cache_name("Abc-XYZ_7"), "Abc-XYZ_7")
        self.assertEqual(len(link.cache_name("a"*65)), 24)
        out = self.check("WINDOW_KEY_MATCH")
        self.assertEqual(out["reads"], 3)
        self.assertEqual(self.auto.call_count, 3)
        self.assertTrue(out["cache_window_match"] and out["pointer_window_key"])

    def test_stable_unlinked_payload(self):
        self.auto.return_value = dict(HIT, props={"name":"Google 账号 (other@example.invalid)"})
        self.payload({}, stamp=0)
        result = self.check("NO_WINDOW_LINK")
        self.assertEqual(result, dict(status="BLOCKED", reason="NO_WINDOW_LINK",
            authorized=False, reads=3, stable=True, window="automatic",
            pointer_window_key=False, cache_present=True, payload_present=True,
            cache_fresh=False, cache_address=False, cache_subject=False,
            cache_window_match=False, pointer_subject_match=False))

    def test_session_join_offline_only(self):
        from scripts import session_lab
        self.assertEqual(session_lab.run(), dict(status="PASS", synthetic=True,
                         checks=17, passed=17, authorized=False))
        for fn in self.forbidden:
            fn.assert_not_called()
        self.io.assert_not_called()
        self.ctx.assert_not_called()

    def test_key_without_cache(self):
        self.cache.unlink()
        self.assertFalse(self.check("WINDOW_KEY_MATCH")["cache_present"])

    def test_wrong_address(self):
        self.payload({"oPEP7c": "other@example.invalid"})
        self.check("CACHE_WINDOW_MISMATCH")

    def test_case_not_normalized(self):
        self.cache.unlink()
        self.auto.return_value = dict(HIT, props={"name": "账号 " + PRIVATE.upper()})
        self.check("NO_WINDOW_LINK")

    def test_subject_bridge(self):
        self.cache = self.ptr.with_name("123456789.json")
        self.pointer(self.cache.stem)
        self.payload({"S06Grb":self.cache.stem, "oPEP7c":PRIVATE})
        self.check("WINDOW_SUBJECT_MATCH")

    def test_wrong_subject(self):
        self.cache = self.ptr.with_name("123456789.json")
        self.pointer(self.cache.stem)
        self.payload({"S06Grb":"987654321","oPEP7c":PRIVATE})
        self.check("POINTER_SUBJECT_MISMATCH")

    def test_arbitrary_opaque(self):
        self.cache = self.ptr.with_name("secret-id.json")
        self.pointer(self.cache.stem)
        self.payload({"oPEP7c":PRIVATE})
        self.check("CACHE_ADDRESS_ONLY")

    def test_nested_and_unknown_ignored(self):
        self.payload({"account":{"oPEP7c":PRIVATE},"email":PRIVATE})
        self.assertFalse(self.check("WINDOW_KEY_MATCH")["cache_address"])

    def test_stale_even_when_exact(self):
        self.payload({"oPEP7c":PRIVATE}, NOW-301000)
        self.check("CACHE_NOT_FRESH")

    def test_reserved_names(self):
        for value in ("active_account","ACTIVE_ACCOUNT","con","NuL","aux","prn","COM1","LPT9",
                      "../secret","a:b","secret\\x"):
            self.pointer(value)
            self.check("UNSAFE_POINTER")
        self.auto.assert_not_called()

    def test_denied_constraint(self):
        with patch.dict(os.environ,GEMINIDOCK_USER_ALIAS="user2"):
            self.check("CONSTRAINT_MISMATCH")
        self.auto.assert_not_called()

    def test_hardlink(self):
        os.link(self.cache,self.cache.with_suffix(".other"))
        self.check("UNSAFE_FILE")

    def test_duplicate_fields(self):
        self.cache.write_text(json.dumps(dict(rawWizPayload='{"S06Grb":1,"S06Grb":2}')))
        self.check("PAYLOAD_INVALID")

    def test_mid_read_replacement(self):
        def replace(*args):
            self.payload({"oPEP7c":"other@example.invalid"})
            return HIT
        self.auto.side_effect = replace
        self.check("LOCAL_CHANGED")

    def test_window_switch(self):
        self.auto.side_effect = [HIT,dict(HIT,props={"name":"账号 other@example.invalid"})]
        self.check("WINDOW_SIGNAL_CHANGED")

    def test_fallback(self):
        self.auto.side_effect = ValueError("NO_ACCOUNT_ADDRESS")
        self.assertEqual(self.check("WINDOW_KEY_MATCH")["window"], "hover")
        self.assertEqual(self.hover.call_count,3)

    def test_overlay_never_falls_back(self):
        self.auto.side_effect = ValueError("POPUP_OR_OVERLAY")
        self.check("POPUP_OR_OVERLAY")
        self.hover.assert_not_called()

    def test_redacted_provider(self):
        self.auto.side_effect=ValueError(PRIVATE)
        self.check("PROVIDER_ERROR")
