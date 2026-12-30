"""Exercise real CLI/lock state transitions in a temporary profile with fake UI."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import gd_account as account
import gd_native as native
import geminidock as cli
from scripts import binding_lab


class BetaDispatch(unittest.TestCase):
    def setUp(self):
        enter = self.enterContext
        self.root = Path(enter(tempfile.TemporaryDirectory())).resolve()
        self.cfg = self.root / "Google/Gemini/Config/account_config"
        self.reg = self.root / "Gemini/connected_folders.json"
        self.project = self.root / "Synthetic"
        self.project.mkdir()
        self.brief = self.project / "brief.md"
        self.brief.write_text("SYNTHETIC ONLY", encoding="utf8")
        self.cfg.parent.mkdir(parents=True)
        self.reg.parent.mkdir()
        self.cfg.write_bytes(b"user1")
        self.reg.write_text(json.dumps({"accounts": {
            "first-private": {"userAlias":"user1","mounted":[str(self.project)]},
            "second-private": {"userAlias":"user2","mounted":[]}}}),encoding="utf8")
        enter(patch.dict(os.environ, LOCALAPPDATA=str(self.root), GEMINIDOCK_USER_ALIAS="",
                         GEMINI_APP_RUN_USER_ALIAS="", GEMINIDOCK_REQUEST_ID="",
                         GEMINIDOCK_MODEL="", GEMINI_APP_DEFAULT_MODEL=""))
        state = self.root / "state"
        for k,v in (("STATE_DIR",state), ("TASKS_DIR",state/"tasks"), ("LOCK_FILE",state/"lock"),
                    ("LOG_FILE",state/"log")):
            enter(patch.object(cli,k,v))
        self.ui = enter(patch.object(native, "NativeGemini"))
        self.web = enter(patch.object(cli, "_run_web", side_effect=AssertionError))
        self.net = enter(patch("socket.socket.connect", side_effect=AssertionError))
        self.inputs = enter(patch.object(native, "_send_inputs", side_effect=AssertionError))
        self.sent = 0
        self.ui.return_value.ask.side_effect = self.ask

    def tearDown(self):
        self.web.assert_not_called()
        self.net.assert_not_called()
        self.inputs.assert_not_called()
        self.assertEqual(account.rejection(), "UNVERIFIED")

    def ask(self, prompt, *, before_send, on_sent, **kw):
        before_send()
        self.sent += 1
        on_sent({})
        return {"text": "synthetic reply"}

    def call(self, *flags):
        args = cli.build_parser().parse_args(["--backend","native","--native-mode","chat",
                "--dir",str(self.project),"--brief",str(self.brief),*flags])
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc = cli.cmd_run(args)
        self.assertNotIn("first-private", err.getvalue())
        self.assertNotIn("second-private", err.getvalue())
        return rc, err.getvalue()

    def replace_config(self, raw):
        tmp = self.cfg.with_suffix(".next")
        tmp.write_bytes(raw)
        tmp.replace(self.cfg)

    def test_wire_reason_and_no_task(self):
        self.cfg.write_bytes(b'\x22\x05user1\x32\x09\x0a\x05user1\x10\x01\x32\x09\x0a\x05user2\x10\x02')
        rc, err = self.call()
        self.assertEqual(rc,13)
        self.assertIn("[CANDIDATE_ONLY]",err)
        self.assertFalse(cli.TASKS_DIR.exists())
        self.ui.assert_not_called()

    def test_wire_denied_before_grants_all_modes(self):
        self.cfg.write_bytes(b'\x22\x05user1\x32\x09\x0a\x05user1\x10\x01\x32\x09\x0a\x05user2\x10\x02')
        with patch.object(account, "_read", wraps=account._read) as reads:
            for mode in ("chat", "auto", "task"):
                for alias, reason in (("", "CANDIDATE_ONLY"), ("user1", "CANDIDATE_ONLY"),
                                      ("user2", "CONSTRAINT_MISMATCH")):
                    with patch.dict(os.environ, GEMINIDOCK_USER_ALIAS=alias):
                        rc, err = self.call("--native-mode", mode)
                    self.assertEqual(rc, 13)
                    self.assertIn("[" + reason + "]", err)
            self.assertEqual([c.args[1] for c in reads.call_args_list], ["CONFIG"] * 18)
        self.assertFalse(cli.TASKS_DIR.exists())
        self.ui.assert_not_called()

    def test_wire_to_legacy_during_preflight_stays_denied(self):
        wire = b'\x22\x05user1\x32\x01x'
        with patch.object(account, "_read", side_effect=[wire, b"user1"]) as reads:
            with account.dispatch_scope():
                self.assertFalse(native.active_account_key())
                self.assertEqual(account.rejection(), "CHANGED")
                self.assertFalse(native.active_account_key())
            self.assertEqual([c.args[1] for c in reads.call_args_list], ["CONFIG"] * 2)

    def test_constraint_reason_resets(self):
        with patch.dict(os.environ,GEMINIDOCK_USER_ALIAS="user2"):
            rc, err = self.call()
            self.assertEqual(rc,13)
            self.assertIn("[CONSTRAINT_MISMATCH]",err)
        self.assertEqual(self.call()[0],0)
        self.assertEqual(self.sent,1)

    def test_real_queue_aba(self):
        original = cli.dispatch_lock
        @contextlib.contextmanager
        def queue(*args,**kwargs):
            with original(*args,**kwargs):
                self.replace_config(b"user2")
                self.replace_config(b"user1")
                yield
        with patch.object(cli,"dispatch_lock",queue):
            rc, err = self.call()
        self.assertEqual(rc,13)
        self.assertIn("[BINDING_CHANGED]",err)
        self.ui.assert_not_called()
        self.assertEqual(self.sent,0)

    def test_change_before_model(self):
        self.ui.return_value.enter_chat_mode.side_effect = lambda: self.replace_config(b"user2")
        self.assertEqual(self.call("--model","synthetic")[0],13)
        self.ui.return_value.set_model.assert_not_called()
        self.ui.return_value.ask.assert_not_called()

    def test_change_in_model_selection(self):
        def select(*args,**kw):
            self.replace_config(b"user2")
            return "synthetic"
        self.ui.return_value.set_model.side_effect = select
        self.assertEqual(self.call("--model","synthetic")[0],13)
        self.ui.return_value.ask.assert_not_called()

    def test_observed_submission_then_switch(self):
        def switched(*args,**kw):
            response = self.ask(*args,**kw)
            self.replace_config(b"user2")
            return response
        self.ui.return_value.ask.side_effect = switched
        self.assertEqual(self.call()[0],13)
        record, = cli._task_records()
        self.assertTrue(record["maybe_sent"])
        self.assertEqual(self.sent,1)
        self.assertFalse(Path(record["result_path"]).exists())

    def test_legacy_conversation_isolation(self):
        self.assertEqual(self.call()[0],0)
        original, = cli._task_records()
        self.assertEqual(self.call("--conv-id",original["conv_id"])[0],0)
        self.replace_config(b"user2")
        self.assertEqual(self.call("--conv-id",original["conv_id"])[0],13)
        self.assertEqual(self.sent,2)

    def test_denial_latches_until_end_of_dispatch(self):
        with account.dispatch_scope():
            self.assertTrue(native.active_account_key())
            self.cfg.rename(self.cfg.with_suffix(".old"))
            self.assertFalse(native.active_account_key())
            self.cfg.with_suffix(".old").rename(self.cfg)
            self.assertFalse(native.active_account_key())
        self.assertTrue(native.active_account_key())

    def test_lab_does_not_create_production_authority(self):
        self.cfg.write_bytes(b'\x22\x05user1\x32\x01x')
        self.assertEqual(binding_lab.run(), dict(status="PASS", synthetic=True,
                         checks=22, passed=22, authorized=False))
        self.assertEqual(self.call()[0],13)
        self.ui.assert_not_called()

    def synthetic_window(self):
        # Only the test supplies a window and independent table. Keep the real
        # parser, temporary files, queue, CLI, metadata and follow-up validation.
        wire = b'\x22\x05user1\x32\x09\x0a\x05user1\x10\x01\x32\x09\x0a\x05user2\x10\x02'
        self.cfg.write_bytes(wire)
        self.frame = binding_lab.Frame(
            (("a@example.invalid","first-private"), ("b@example.invalid","second-private")),
            "a@example.invalid", wire, self.reg.read_bytes())
        self.now = 0

        def synthetic_key():
            current = binding_lab.replace(self.frame, wire=self.cfg.read_bytes(),
                                          registry=self.reg.read_bytes())
            try:
                identity = binding_lab.resolve(current, self.now)
            except binding_lab.Denied:
                return ""
            return {("a@example.invalid","first-private","user1"): "test-a",
                    ("b@example.invalid","second-private","user2"): "test-b"}.get(identity[2:], "")
        self.enterContext(patch.object(native, "active_account_key", side_effect=synthetic_key))

    def test_synthetic_wire_chat_and_followup(self):
        self.synthetic_window()
        self.assertEqual(self.call()[0],0)
        record, = cli._task_records()
        self.assertEqual(record["status"], "completed")
        self.assertEqual(self.call("--conv-id", record["conv_id"])[0], 0)
        self.cfg.write_bytes(self.frame.wire.replace(b"user1",b"user2",1))
        self.frame = binding_lab.replace(self.frame, address="b@example.invalid")
        self.assertEqual(self.call("--conv-id", record["conv_id"])[0], 13)
        self.assertEqual(self.sent,2)

    def test_synthetic_wire_inverted_before_queue(self):
        self.synthetic_window()
        self.frame = binding_lab.replace(self.frame, address="b@example.invalid")
        self.assertEqual(self.call()[0],13)
        self.assertFalse(cli.TASKS_DIR.exists())
        self.ui.assert_not_called()

    def test_synthetic_wire_expired_in_queue(self):
        self.synthetic_window()
        original = cli.dispatch_lock
        @contextlib.contextmanager
        def expire(*args,**kwargs):
            with original(*args,**kwargs):
                self.now = self.frame.expires
                yield
        with patch.object(cli,"dispatch_lock",expire):
            self.assertEqual(self.call()[0],13)
        self.ui.assert_not_called()
        self.assertEqual(self.sent,0)

    def test_synthetic_wire_mismatch_at_final_callback(self):
        self.synthetic_window()
        def switched(*args,**kw):
            self.frame = binding_lab.replace(self.frame,address="b@example.invalid")
            return self.ask(*args,**kw)
        self.ui.return_value.ask.side_effect = switched
        self.assertEqual(self.call()[0],13)
        self.assertEqual(self.sent,0)

    def test_synthetic_wire_identity_never_grants_mount(self):
        self.synthetic_window()
        self.assertEqual(self.call("--native-mode", "task")[0],13)
        self.ui.assert_not_called()
        self.assertEqual(self.sent,0)
