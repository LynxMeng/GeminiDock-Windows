"""Explicit Chat still requires a verified native account.

Wire identity failure must stay exit 13. It must not create a task, type,
send, retry, or fall back to the web backend.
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


WIRE = b"\x22\x05user1\x32\x09\x0a\x05user1\x10\x01\x32\x09\x0a\x05user2\x10\x02"


class ChatWireGateTests(unittest.TestCase):
    def setUp(self):
        enter = self.enterContext
        self.root = Path(enter(tempfile.TemporaryDirectory())).resolve()
        self.cfg = self.root / "Google/Gemini/Config/account_config"
        self.reg = self.root / "Gemini/connected_folders.json"
        self.project = self.root / "Synthetic"
        self.project.mkdir()
        self.brief = self.project / "brief.md"
        self.brief.write_text("SYNTHETIC CHAT ONLY", encoding="utf-8")
        self.cfg.parent.mkdir(parents=True)
        self.reg.parent.mkdir()
        self.cfg.write_bytes(WIRE)
        self.reg.write_text(json.dumps({"accounts": {
            "opaque-a": {"userAlias": "user1", "email": "alpha@example.invalid"},
            "opaque-b": {"userAlias": "user2", "email": "beta@example.invalid"},
        }}), encoding="utf-8")
        enter(patch.dict(os.environ, LOCALAPPDATA=str(self.root), GEMINIDOCK_USER_ALIAS="",
                         GEMINI_APP_RUN_USER_ALIAS="", GEMINIDOCK_NATIVE_DISABLE="0",
                         GEMINIDOCK_NATIVE_MODE="auto", GEMINIDOCK_BACKEND="",
                         GEMINI_APP_RUN_BACKEND=""))
        state = self.root / "state"
        for key, value in (("STATE_DIR", state), ("TASKS_DIR", state / "tasks"),
                           ("LOCK_FILE", state / "lock"), ("LOG_FILE", state / "log")):
            enter(patch.object(cli, key, value))
        enter(patch.object(native, "native_installed", return_value=True))
        self.ui = enter(patch.object(native, "NativeGemini", side_effect=AssertionError))
        self.web = enter(patch.object(cli, "_run_web", side_effect=AssertionError))
        self.inputs = enter(patch.object(native, "_send_inputs", side_effect=AssertionError))
        self.net = enter(patch("socket.socket.connect", side_effect=AssertionError))

    def tearDown(self):
        self.ui.assert_not_called()
        self.web.assert_not_called()
        self.inputs.assert_not_called()
        self.net.assert_not_called()

    def run_cli(self, *flags):
        args = cli.build_parser().parse_args([
            "--dir", str(self.project), "--brief", str(self.brief), *flags])
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc = cli.cmd_run(args)
        return rc, err.getvalue()

    def test_explicit_chat_wire_exits_13_without_task_or_web(self):
        rc, err = self.run_cli("--backend", "native", "--native-mode", "chat")
        self.assertEqual(rc, 13)
        self.assertIn("[CANDIDATE_ONLY]", err)
        self.assertFalse(cli.TASKS_DIR.exists())
        self.assertFalse(native.active_account_key())

    def test_auto_backend_with_native_installed_does_not_fall_back_to_web(self):
        rc, err = self.run_cli("--backend", "auto", "--native-mode", "chat")
        self.assertEqual(rc, 13)
        self.assertIn("[CANDIDATE_ONLY]", err)
        self.assertFalse(cli.TASKS_DIR.exists())

    def test_default_auto_backend_stays_native_when_installed(self):
        rc, err = self.run_cli()
        self.assertEqual(rc, 13)
        self.assertIn("[CANDIDATE_ONLY]", err)
        self.assertFalse(cli.TASKS_DIR.exists())

    def test_chat_cannot_use_web_when_native_mode_is_explicit(self):
        rc, err = self.run_cli("--backend", "web", "--native-mode", "chat")
        self.assertEqual(rc, 2)
        self.assertIn("不能降级到 web", err)
        self.assertFalse(cli.TASKS_DIR.exists())

    def test_alias_constraint_cannot_turn_chat_into_web_or_grant_wire(self):
        with patch.dict(os.environ, GEMINIDOCK_USER_ALIAS="user1"):
            rc, err = self.run_cli("--backend", "native", "--native-mode", "chat")
        self.assertEqual(rc, 13)
        self.assertIn("[CANDIDATE_ONLY]", err)
        self.assertFalse(cli.TASKS_DIR.exists())

    def test_wire_chat_does_not_open_registry_or_create_task(self):
        with patch.object(account, "_read", wraps=account._read) as reads:
            rc, _ = self.run_cli("--backend", "native", "--native-mode", "chat")
        self.assertEqual(rc, 13)
        self.assertEqual([call.args[1] for call in reads.call_args_list], ["CONFIG", "CONFIG"])
        self.assertFalse(cli.TASKS_DIR.exists())


if __name__ == "__main__":
    unittest.main()
