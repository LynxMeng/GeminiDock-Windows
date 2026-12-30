"""No live UI, model, or identity material."""
from contextlib import redirect_stdout, redirect_stderr
from dataclasses import replace
from io import StringIO
import json
import subprocess
import sys
import unittest
from unittest.mock import patch

import gd_account as account
from scripts import identity_probe as p

PRIVATE = "private-person@example.invalid"
READY = ("ready", 111, 222, "1.29.3.0")


def fixture(n):
    obs = account.parse_config(b'\x22\x05user' + str(n).encode() + b'\x32\x01a\x32\x01b')
    return replace(obs, matches=1, key="secret-key-" + str(n), constraint="unset"), {"userAlias": obs.alias}


A, B = fixture(1), fixture(2)


def hit(name, **kw):
    return dict(kind=50000, depth=0, props=dict(name=name, **kw))


class IdentityTests(unittest.TestCase):
    def setUp(self):
        def mock(obj, attr, **kw):
            return self.enterContext(patch.object(obj, attr, **kw))
        self.window = mock(p.account_probe, "window_context", return_value=READY)
        self.start = mock(p, "process_start", return_value=(4, 1))
        self.snapshot = mock(account, "_snapshot", return_value=A)
        self.collect = mock(p.identity_uia, "collect", return_value=hit(PRIVATE))
        mock(p.time, "sleep")
        self.forbidden = [mock(p.identity_uia.native, name, side_effect=AssertionError())
                          for name in ("NativeGemini", "_send_inputs")]
        self.forbidden.append(self.enterContext(patch("socket.socket.connect", side_effect=AssertionError())))

    def tearDown(self):
        for operation in self.forbidden:
            operation.assert_not_called()

    def check(self, expected, prompts=1):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err), patch("builtins.input", return_value="") as read:
            rc = p.main()
        self.assertEqual(read.call_count, prompts)
        for value in (PRIVATE, "secret-key", "user1", "user2", "私密", "111", "222"):
            self.assertNotIn(value, out.getvalue() + err.getvalue())
        row = json.loads(out.getvalue())
        self.assertIs(row["authorized"], False)
        self.assertEqual(row["reason"], expected)
        self.assertEqual(rc, 0 if expected == p.PASS else 13)
        return row["stages"]

    def sequence(self, a, b, c):
        self.snapshot.side_effect = [A]*6 + [B]*6 + [A]*6
        self.collect.side_effect = [a]*3 + [b]*3 + [c]*3

    def test_opaque_record_no_local_email(self):
        self.sequence(hit(PRIVATE), hit("other@example.invalid"), hit(PRIVATE))
        rows = self.check(p.PASS, 3)
        for k in ("window_group", "alias_group", "record_group"):
            self.assertEqual([r[k] for r in rows], [1, 2, 1])
        self.assertEqual(rows[0]["local_addresses"], 0)
        self.assertEqual(self.collect.call_count, 9)
        self.assertEqual(self.snapshot.call_count, 18)

    def test_direct_alias(self):
        self.sequence(hit("账号 user1"), hit("账号 user2"), hit("账号 user1"))
        self.assertEqual(self.check(p.PASS, 3)[0]["signal"], "alias_match")

    def test_labels_only(self):
        self.sequence(hit("账号 私密甲"), hit("账号 私密乙"), hit("账号 私密甲"))
        self.assertEqual(self.check(p.PASS, 3)[0]["signal"], "label_only")

    def test_mismatch(self):
        self.snapshot.return_value = A[0], dict(A[1], email="other@example.invalid")
        self.check("ACCOUNT_MISMATCH")

    def test_static_missing_or_ambiguous_stops_before_switch(self):
        for obj, code in [(hit("Google 帐号"), "STATIC_LABEL"), (hit(""), "MISSING_ATTRIBUTES"),
                          (hit("设置"), "NO_ACCOUNT_MARKER"), (hit("user2"), "ACCOUNT_MISMATCH"),
                          (hit(PRIVATE, help="other@example.invalid"), "MULTIPLE_CANDIDATES")]:
            self.collect.return_value = obj
            self.check(code)

    def test_stale(self):
        self.check("CONFIG_NOT_REFRESHED", 2)

    def test_constant_window_label(self):
        self.sequence(*[hit(PRIVATE)]*3)
        self.check("STATIC_LABEL", 2)

    def test_wrong_return(self):
        self.sequence(hit(PRIVATE), hit("other@example.invalid"), hit("third@example.invalid"))
        self.check("WINDOW_RETURN_MISMATCH", 3)

    def test_source_change(self):
        self.sequence(hit(PRIVATE), hit("", help="other@example.invalid"), hit(PRIVATE))
        self.check("SOURCE_CHANGED", 2)

    def test_restart_same_handles(self):
        self.start.side_effect = [(1, 2), (1, 3)]
        self.check("WINDOW_CHANGED")

    def test_ambiguous_or_version(self):
        for ctx, code in [(("ambiguous", 0, 0, ""), "MULTIPLE_WINDOWS"),
                          ((*READY[:3], "1.30"), "VERSION_UNVERIFIED")]:
            self.window.return_value = ctx
            self.check(code)
        self.collect.assert_not_called()

    def test_window_changed(self):
        self.window.side_effect = [READY, ("ready", 111, 333, READY[-1])]
        self.check("WINDOW_CHANGED")

    def test_record_churn(self):
        self.snapshot.side_effect = [A, (A[0], dict(A[1], mounted=[PRIVATE]))]
        self.check("CONFIG_CHANGED")

    def test_moving_signal(self):
        self.collect.side_effect = [hit(PRIVATE), hit("user1")]
        self.check("UI_UNSTABLE")

    def test_conflict_and_duplicate(self):
        for obs in (replace(A[0], reason="CONSTRAINT_CONFLICT"),
                    account.parse_config(b'\x22\x05user1'*2)):
            self.snapshot.return_value = obs, {}
            self.check(obs.reason)
        self.collect.assert_not_called()

    def test_pinned(self):
        self.snapshot.return_value = replace(A[0], constraint="match"), A[1]
        self.check("SWITCH_CONSTRAINED")

    def test_exception_redaction(self):
        self.collect.side_effect = ValueError(PRIVATE)
        self.check("PROVIDER_ERROR")
        self.collect.side_effect = RuntimeError(PRIVATE)
        self.check("PROBE_ERROR")

    def test_timeout_terminates_worker(self):
        code = "import time; from scripts.identity_probe import bounded; bounded(lambda:time.sleep(5),.05)"
        proc = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True,
                              timeout=4, cwd=p.Path(p.__file__).resolve().parents[1])
        self.assertEqual(proc.returncode, 13)
        self.assertEqual(json.loads(proc.stdout)["reason"], "TIMEOUT")
        self.assertFalse(proc.stderr)
