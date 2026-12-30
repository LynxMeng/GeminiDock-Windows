"""Counterexamples for the missing window-to-record identity join.

These tests use synthetic files only. A matching mailbox, alias constraint,
queue order or mock window label cannot authorize wire dispatch.
"""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gd_account as account
import gd_native as native
import geminidock as cli


WIRE_A = b"\x22\x05user1\x32\x09\x0a\x05user1\x10\x01\x32\x09\x0a\x05user2\x10\x02"
WIRE_B = b"\x22\x05user2\x32\x09\x0a\x05user1\x10\x01\x32\x09\x0a\x05user2\x10\x02"


class IdentityGapTests(unittest.TestCase):
    def setUp(self):
        enter = self.enterContext
        self.root = Path(enter(tempfile.TemporaryDirectory())).resolve()
        self.cfg = self.root / "Google/Gemini/Config/account_config"
        self.reg = self.root / "Gemini/connected_folders.json"
        self.project = self.root / "Synthetic"
        self.project.mkdir()
        self.brief = self.project / "brief.md"
        self.brief.write_text("SYNTHETIC ONLY", encoding="utf-8")
        self.cfg.parent.mkdir(parents=True)
        self.reg.parent.mkdir()
        enter(patch.dict(os.environ, LOCALAPPDATA=str(self.root), GEMINIDOCK_USER_ALIAS="",
                         GEMINI_APP_RUN_USER_ALIAS="", GEMINIDOCK_NATIVE_DISABLE="0",
                         GEMINIDOCK_REQUEST_ID="", GEMINIDOCK_MODEL="",
                         GEMINI_APP_DEFAULT_MODEL=""))
        state = self.root / "state"
        for key, value in (("STATE_DIR", state), ("TASKS_DIR", state / "tasks"),
                           ("LOCK_FILE", state / "lock"), ("LOG_FILE", state / "log")):
            enter(patch.object(cli, key, value))
        enter(patch.object(native, "native_installed", return_value=True))
        self.ui = enter(patch.object(native, "NativeGemini", side_effect=AssertionError))
        self.web = enter(patch.object(cli, "_run_web", side_effect=AssertionError))
        self.net = enter(patch("socket.socket.connect", side_effect=AssertionError))
        self.inputs = enter(patch.object(native, "_send_inputs", side_effect=AssertionError))

    def tearDown(self):
        self.ui.assert_not_called()
        self.web.assert_not_called()
        self.net.assert_not_called()
        self.inputs.assert_not_called()

    def write_registry(self, rows):
        self.reg.write_text(json.dumps({"accounts": rows}), encoding="utf-8")

    def dispatch(self, mode="chat"):
        args = cli.build_parser().parse_args([
            "--backend", "native", "--native-mode", mode, "--dir", str(self.project),
            "--brief", str(self.brief)])
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc = cli.cmd_run(args)
        return rc, err.getvalue()

    def test_reversed_window_and_record_mapping_still_exits_13(self):
        self.cfg.write_bytes(WIRE_A)
        for rows in (
            {"opaque-a": {"userAlias": "user1", "email": "alpha@example.invalid"},
             "opaque-b": {"userAlias": "user2", "email": "beta@example.invalid"}},
            {"opaque-a": {"userAlias": "user1", "email": "beta@example.invalid"},
             "opaque-b": {"userAlias": "user2", "email": "alpha@example.invalid"}},
        ):
            self.write_registry(rows)
            rc, err = self.dispatch()
            self.assertEqual(rc, 13)
            self.assertIn("[CANDIDATE_ONLY]", err)
            self.assertFalse(cli.TASKS_DIR.exists())
            self.assertFalse(native.active_account_key())

    def test_duplicate_and_stale_records_cannot_authorize_wire(self):
        self.cfg.write_bytes(WIRE_A)
        self.write_registry({
            "opaque-a": {"userAlias": "user1", "email": "alpha@example.invalid"},
            "opaque-a2": {"userAlias": "user1", "email": "alpha@example.invalid"},
        })
        rc, err = self.dispatch()
        self.assertEqual(rc, 13)
        self.assertIn("[CANDIDATE_ONLY]", err)
        stale = self.reg.with_suffix(".stale")
        self.reg.replace(stale)
        self.write_registry({
            "opaque-old": {"userAlias": "user1", "email": "alpha@example.invalid"},
        })
        rc, err = self.dispatch("task")
        self.assertEqual(rc, 13)
        self.assertFalse(cli.TASKS_DIR.exists())

    def test_constraint_and_single_saved_account_cannot_authorize_wire(self):
        self.cfg.write_bytes(WIRE_A)
        self.write_registry({"only": {"userAlias": "user1", "email": "alpha@example.invalid"}})
        with patch.dict(os.environ, GEMINIDOCK_USER_ALIAS="user1",
                        GEMINI_APP_RUN_USER_ALIAS="user1"):
            rc, err = self.dispatch()
        self.assertEqual(rc, 13)
        self.assertIn("[CANDIDATE_ONLY]", err)
        with patch.dict(os.environ, GEMINIDOCK_USER_ALIAS="user1",
                        GEMINI_APP_RUN_USER_ALIAS="user2"):
            rc, err = self.dispatch()
        self.assertEqual(rc, 13)
        self.assertIn("[CONSTRAINT_CONFLICT]", err)

    def test_queue_aba_on_wire_never_sends(self):
        self.cfg.write_bytes(WIRE_A)
        self.write_registry({
            "opaque-a": {"userAlias": "user1"},
            "opaque-b": {"userAlias": "user2"},
        })
        original = cli.dispatch_lock

        @contextlib.contextmanager
        def queue(*args, **kwargs):
            with original(*args, **kwargs):
                self.cfg.write_bytes(WIRE_B)
                self.cfg.write_bytes(WIRE_A)
                yield

        with patch.object(cli, "dispatch_lock", queue):
            rc, err = self.dispatch()
        self.assertEqual(rc, 13)
        self.assertIn("[CANDIDATE_ONLY]", err)
        self.assertEqual(self.ui.call_count, 0)
        self.assertFalse(cli.TASKS_DIR.exists())

    def test_wire_dispatch_does_not_open_folder_grants(self):
        self.cfg.write_bytes(WIRE_A)
        self.write_registry({"opaque-a": {"userAlias": "user1", "mounted": [str(self.project)]}})
        with patch.object(account, "_read", wraps=account._read) as reads:
            rc, _ = self.dispatch()
        self.assertEqual(rc, 13)
        self.assertEqual([call.args[1] for call in reads.call_args_list], ["CONFIG", "CONFIG"])

    def test_observe_duplicate_alias_is_not_dispatch_identity(self):
        self.cfg.write_bytes(WIRE_A)
        self.write_registry({
            "opaque-a": {"userAlias": "user1"},
            "opaque-b": {"userAlias": "user1"},
        })
        obs = account.observe()
        self.assertEqual(obs.format, "wire")
        self.assertEqual(obs.reason, "MULTIPLE_MATCHES")
        with account.dispatch_scope():
            self.assertEqual(native.active_account_key(), "")
            self.assertEqual(account.rejection(), "CANDIDATE_ONLY")

    def test_swapped_opaque_records_still_exit_13(self):
        self.cfg.write_bytes(WIRE_A)
        self.write_registry({
            "opaque-b": {"userAlias": "user1", "email": "beta@example.invalid"},
            "opaque-a": {"userAlias": "user2", "email": "alpha@example.invalid"},
        })
        rc, err = self.dispatch()
        self.assertEqual(rc, 13)
        self.assertIn("[CANDIDATE_ONLY]", err)
        self.assertFalse(cli.TASKS_DIR.exists())

    def test_double_read_change_never_authorizes_wire(self):
        self.cfg.write_bytes(WIRE_A)
        self.write_registry({"opaque-a": {"userAlias": "user1"}})
        with patch.object(account, "_read", side_effect=[WIRE_A, WIRE_B]):
            with account.dispatch_scope():
                self.assertEqual(native.active_account_key(), "")
                self.assertEqual(account.rejection(), "CHANGED")
        rc, err = self.dispatch()
        self.assertEqual(rc, 13)
        self.assertFalse(cli.TASKS_DIR.exists())

    def test_followup_cannot_reuse_prior_binding_on_wire(self):
        self.cfg.write_bytes(WIRE_A)
        self.write_registry({"opaque-a": {"userAlias": "user1"}})
        origin = dict(account_binding="prior-binding", native_mode="chat",
                      mount_binding="", backend="native", dir=str(self.project))
        args = cli.build_parser().parse_args([
            "--backend", "native", "--native-mode", "chat", "--dir", str(self.project),
            "--brief", str(self.brief), "--conv-id", "app-synthetic01"])
        err = io.StringIO()
        with patch.object(cli, "_followup_origin", return_value=origin), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc = cli.cmd_run(args)
        self.assertEqual(rc, 13)
        self.assertIn("[CANDIDATE_ONLY]", err.getvalue())
        self.assertFalse(cli.TASKS_DIR.exists())

    def test_saved_diagnostic_report_cannot_authorize_wire(self):
        self.cfg.write_bytes(WIRE_A)
        self.write_registry({"opaque-a": {"userAlias": "user1", "email": "alpha@example.invalid"}})
        report = self.root / "identity_link.json"
        report.write_text('{"status":"PASS","reason":"WINDOW_KEY_MATCH","authorized":true}',
                          encoding="utf-8")
        rc, err = self.dispatch()
        self.assertEqual(rc, 13)
        self.assertIn("[CANDIDATE_ONLY]", err)
        self.assertFalse(native.active_account_key())

    def test_restart_or_reused_pid_is_window_changed(self):
        from scripts import identity_probe as probe
        ready = ("ready", 111, 222, "1.29.3.0")
        with patch.object(probe.account_probe, "window_context", return_value=ready), \
             patch.object(probe, "process_start", side_effect=[(1, 2), (1, 9)]):
            first = probe.context(None)
            with self.assertRaises(probe.Stop) as stopped:
                probe.context(first)
        self.assertEqual(stopped.exception.args, ("WINDOW_CHANGED",))

    def test_multiple_windows_are_rejected_before_sampling(self):
        from scripts import identity_probe as probe
        with patch.object(probe.account_probe, "window_context",
                          return_value=("ambiguous", 0, 0, "")):
            with self.assertRaises(probe.Stop) as stopped:
                probe.context(None)
        self.assertEqual(stopped.exception.args, ("MULTIPLE_WINDOWS",))


if __name__ == "__main__":
    unittest.main()
