"""Replay synthetic UI and 29-byte local profiles across the diagnostic / CLI boundary.

The anonymous Windows report is expected output only. Neither the probe nor
production receives a report, expected account, or credential from this file.
"""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import gd_native
import geminidock as cli
from scripts import identity_anchor as probe

EXPECTED = json.loads((Path(__file__).parent / "fixtures/anchor079.json").read_text("utf-8"))


class BoundaryTests(unittest.TestCase):
    def setUp(self):
        enter = self.enterContext
        self.root = Path(enter(tempfile.TemporaryDirectory()))
        self.cfg = self.root / "Google/Gemini/Config/account_config"
        self.reg = self.root / "Gemini/connected_folders.json"
        self.brief = self.root / "synthetic.md"
        self.brief.write_text("SYNTHETIC", encoding="utf-8")
        self.cfg.parent.mkdir(parents=True)
        self.reg.parent.mkdir()
        enter(patch.dict(os.environ, LOCALAPPDATA=str(self.root), GEMINI_APP_RUN_USER_ALIAS="",
                         GEMINIDOCK_USER_ALIAS="", GEMINIDOCK_NATIVE_DISABLE="0"))
        enter(patch.object(gd_native, "native_installed", return_value=True))
        enter(patch.object(probe.probe, "context", return_value=(11, 22, (33, 44))))
        enter(patch.object(probe.time, "sleep"))
        self.hover = enter(patch.object(probe.hover, "collect"))
        self.auto = enter(patch.object(probe.auto, "collect"))
        enter(patch.object(probe, "locate", side_effect=self.locate))
        enter(patch.object(probe.point, "away", return_value="SAME_NAME"))
        enter(patch.object(probe, "center_status", return_value="DIRECT"))
        self.forbidden = [enter(patch(name, side_effect=AssertionError)) for name in (
            "geminidock.create_task_dir", "geminidock._run_web", "geminidock._run_native",
            "gd_native.NativeGemini", "gd_native._send_inputs", "socket.socket.connect",
            "subprocess.Popen")]

    @staticmethod
    def locate(ctx, hit, report):
        report.update(enumerated=1, passes_scope=True, center_hover="DIRECT")
        return object(), object()

    def sample(self, alias, mailbox, explicit=False):
        frame = b'\x22\x05' + alias.encode() + b'\x32\x09\x0a\x05user1\x10\x01\x32\x09\x0a\x05user2\x10\x02'
        self.assertEqual(len(frame), 29)
        self.cfg.write_bytes(frame)
        rows = {"opaque-a": {"userAlias": "user1", "mounted": [str(self.root)]},
                "opaque-b": {"userAlias": "user2", "mounted": [str(self.root)]}}
        if explicit:
            rows["opaque-a"]["email"] = "a@example.invalid"
        self.reg.write_text(json.dumps({"accounts": rows}), encoding="utf-8")
        hit = dict(kind=50000, depth=0, props={"name": f"Google 账号 ({mailbox})"})
        self.auto.return_value = self.hover.return_value = hit
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = probe.main()
        result = json.loads(out.getvalue())
        self.assertFalse(result["authorized"])
        self.assertEqual(rc, 0 if result["status"] == "PASS" else 13)
        self.assertFalse(gd_native.active_account_key())
        self.assertFalse(gd_native.resolve_mount(str(self.root))["ok"])
        with contextlib.redirect_stderr(io.StringIO()):
            for backend in ("native", "auto"):
                for mode in ("chat", "task", "auto"):
                    args = cli.build_parser().parse_args(["--dir", str(self.root), "--brief",
                        str(self.brief), "--backend", backend, "--native-mode", mode])
                    self.assertEqual(cli.cmd_run(args), 13)
        for action in self.forbidden:
            action.assert_not_called()
        return result

    def test_report_matches_even_if_account_mapping_is_reversed(self):
        for a, b in (("a", "b"), ("b", "a")):
            for alias, mailbox in (("user1", a), ("user2", b), ("user1", a)):
                self.assertEqual(self.sample(alias, mailbox + "@example.invalid"), EXPECTED)

    def test_explicit_match_is_still_diagnostic_only(self):
        result = self.sample("user1", "a@example.invalid", explicit=True)
        self.assertEqual(result["reason"], "UNIQUE_ADDRESS_MATCH")

    def test_wrong_explicit_owner_is_rejected(self):
        result = self.sample("user2", "a@example.invalid", explicit=True)
        self.assertEqual(result["reason"], "ACCOUNT_MISMATCH")

    def test_alias_constraint_cannot_supply_a_missing_identity(self):
        with patch.dict(os.environ, GEMINIDOCK_USER_ALIAS="user1", GEMINI_APP_RUN_USER_ALIAS="user1"):
            self.assertEqual(self.sample("user1", "b@example.invalid"), EXPECTED)
