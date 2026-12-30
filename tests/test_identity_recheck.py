"""Synthetic account registry and provider only."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from scripts import identity_recheck as r

MAIL = "user2@example.invalid"
KEY = "private-key-00001"
OTHER = "private-key-00002"
CTX = (555, 666, (777, 888))


def hit(label="", **kw):
    return dict(kind=50000, depth=0, props=dict(name=f"账号 {label} ({MAIL})", **kw))


class Recheck(unittest.TestCase):
    def setUp(self):
        enter = self.enterContext
        root = Path(enter(tempfile.TemporaryDirectory()))
        enter(patch.dict(os.environ, LOCALAPPDATA=str(root), GEMINIDOCK_USER_ALIAS="",
                         GEMINI_APP_RUN_USER_ALIAS=""))
        self.cfg = root / "Google/Gemini/Config/account_config"
        self.cfg.parent.mkdir(parents=True)
        self.cfg.write_bytes(b'\x22\x05user1\x32\x01a\x32\x01b')
        self.file = root / "Gemini/connected_folders.json"
        self.file.parent.mkdir()
        self.rows = {KEY: dict(userAlias="user1", mounted=[MAIL], byChat={"id": MAIL}),
                     OTHER: dict(userAlias="user2")}
        self.save()
        self.context = enter(patch.object(r.probe, "context", return_value=CTX))
        self.collect = enter(patch.object(r.locator, "collect", return_value=hit()))
        enter(patch("time.sleep"))
        self.guards = [enter(patch(name, side_effect=AssertionError))
                       for name in ("gd_native.NativeGemini", "gd_native._send_inputs",
                                    "socket.socket.connect", "subprocess.Popen")]
        self.root = root

    def save(self):
        self.file.write_text(json.dumps(dict(accounts=self.rows)), encoding="utf-8")

    def run_check(self, expected):
        files = lambda: {f: f.read_bytes() for f in self.root.rglob("*") if f.is_file()}
        before = files()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            status = r.main()
        self.assertEqual(files(), before)
        for guard in self.guards:
            guard.assert_not_called()
        for v in (MAIL, KEY, OTHER, "user1", "user2", "555", str(self.root)):
            self.assertNotIn(v, out.getvalue())
        data = json.loads(out.getvalue())
        self.assertEqual(data["reason"], expected)
        self.assertIs(data["authorized"], False)
        self.assertEqual(status, 0 if expected == "UNIQUE_ADDRESS_MATCH" else 13)
        return data

    def test_no_shared_field_or_mailbox_alias(self):
        data = self.run_check("NO_SHARED_IDENTIFIER")
        self.assertEqual(data["alias_hits"], 0)
        self.assertTrue(data["automatic_location"])
        self.assertEqual(self.collect.call_count, 3)
        self.assertEqual(self.context.call_count, 6)

    def test_direct_address_does_not_authorize(self):
        self.rows[KEY]["email"] = MAIL
        self.save()
        self.run_check("UNIQUE_ADDRESS_MATCH")
        self.assertFalse(r.account.legacy_record()[1])

    def test_other_owner(self):
        self.rows[OTHER]["emailAddress"] = MAIL
        self.save()
        self.run_check("ACCOUNT_MISMATCH")

    def test_duplicate_owner(self):
        for row in self.rows.values():
            row["userEmail"] = MAIL
        self.save()
        self.run_check("AMBIGUOUS_IDENTITY")

    def test_conflicting_local(self):
        self.rows[KEY].update(email=MAIL, userEmail="another@example.invalid")
        self.save()
        self.run_check("AMBIGUOUS_IDENTITY")

    def test_separate_alias_and_key(self):
        self.collect.return_value = hit("user1", automation=KEY)
        data = self.run_check("TOKEN_ONLY")
        self.assertEqual((data["alias_hits"], data["key_hits"]), (1, 1))

    def test_no_partial_key(self):
        self.collect.return_value = hit("prefix"+KEY)
        self.run_check("NO_SHARED_IDENTIFIER")

    def test_key_fragment_is_diagnostic_only(self):
        self.rows["account:" + MAIL] = self.rows.pop(KEY)
        self.save()
        self.assertEqual(self.run_check("TOKEN_ONLY")["key_address_hits"], 1)

    def test_wrong_alias_or_key(self):
        for value in ("user2", OTHER):
            self.collect.return_value = hit(value)
            self.run_check("ACCOUNT_MISMATCH")

    def test_duplicate_field(self):
        self.cfg.write_bytes(self.cfg.read_bytes() + b'\x22\x05user2')
        self.run_check("DUPLICATE_FIELD4")
        self.collect.assert_not_called()

    def test_moved_signal(self):
        self.collect.side_effect = [hit(), hit("user1")]
        self.run_check("WINDOW_SIGNAL_CHANGED")

    def test_switched_record(self):
        with patch.object(r, "snapshot", side_effect=[(1,), (2,)]):
            self.run_check("CONFIG_CHANGED")

    def test_alias_constraints(self):
        with patch.dict(os.environ, GEMINIDOCK_USER_ALIAS="user2"):
            self.run_check("CONSTRAINT_MISMATCH")
        self.collect.assert_not_called()

    def test_provider_redaction(self):
        self.collect.side_effect = ValueError(MAIL)
        self.run_check("PROVIDER_ERROR")
        self.collect.side_effect = RuntimeError(KEY)
        self.run_check("PROBE_ERROR")
