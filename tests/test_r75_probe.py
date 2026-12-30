"""Read-only account diagnostic contract, synthetic local profiles and no live provider."""
from base64 import b64encode
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import replace
from hashlib import sha256
from io import StringIO
from itertools import cycle
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import gd_native
from scripts import account_probe as probe


READY = ("ready", 4831201, 9851024, "1.29.3.0")
PRIVATE = "synthetic-private-token@example.invalid"
A, B = "user1", "user2"


def frame(alias):
    # Opaque list entries are held constant; the only varying field is 4.
    return b'\x22\x05' + alias.encode() + b'\x32\x09\x0a\x05user1\x10\x01\x32\x09\x0a\x05user2\x10\x02'


class ProbeTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        enter = stack.enter_context
        self.home = Path(enter(tempfile.TemporaryDirectory()))
        self.cfg = self.home / "Google/Gemini/Config/account_config"
        self.reg = self.home / "Gemini/connected_folders.json"
        self.cfg.parent.mkdir(parents=True)
        self.reg.parent.mkdir()
        self.cfg.write_bytes(frame(A))
        self.reg.write_text(json.dumps({"accounts": {
            "private-key-A": {"userAlias": A, "mounted": [PRIVATE]},
            "private-key-B": {"userAlias": B, "mounted": [PRIVATE]},
        }}), encoding="utf-8")
        enter(patch.dict(os.environ, LOCALAPPDATA=str(self.home), GEMINIDOCK_USER_ALIAS="",
                         GEMINI_APP_RUN_USER_ALIAS="", GEMINIDOCK_STATE_DIR=str(self.home/"state")))
        enter(patch("time.sleep"))
        self.window = enter(patch.object(probe, "window_context", return_value=READY))
        self.no_ui = [enter(patch.object(gd_native, name, side_effect=AssertionError(PRIVATE)))
                      for name in ("_load_uia", "_send_inputs", "NativeGemini")]
        self.no_ui.append(enter(patch("subprocess.Popen", side_effect=AssertionError(PRIVATE))))
        self.no_ui.append(enter(patch("socket.socket.connect", side_effect=AssertionError(PRIVATE))))

    def tearDown(self):
        for operation in self.no_ui:
            operation.assert_not_called()

    def invoke(self, *args, confirm=None):
        out, err = StringIO(), StringIO()
        with patch("builtins.input", side_effect=confirm or EOFError) as answer, \
                redirect_stdout(out), redirect_stderr(err):
            rc = probe.main(list(args))
        text = out.getvalue() + err.getvalue()
        for secret in (A, B, "private-key", PRIVATE, self.home.name, str(READY[1]),
                       str(READY[2]), frame(A).hex(), frame(B).hex(), "Traceback"):
            self.assertNotIn(secret, text)
        for alias, key in ((A, "private-key-A"), (B, "private-key-B")):
            binding = f"geminidock/native-account/v1\0{key}\0{alias}".encode()
            for raw in (alias.encode(), key.encode(), frame(alias), binding):
                self.assertNotIn(b64encode(raw).decode(), text)
                self.assertNotIn(sha256(raw).hexdigest(), text)
        if "--single" in args:
            answer.assert_not_called()
        report = json.loads(out.getvalue())
        self.assertIs(report["authorized"], False)
        self.assertEqual(rc, {"PASS": 0, "BLOCKED": 13}[report["status"]])
        return report

    def test_single_does_not_write_even_with_unique_candidate(self):
        def snapshot():
            return {f: (f.read_bytes(), f.stat().st_mtime_ns) for f in self.home.rglob("*") if f.is_file()}
        before = snapshot()
        report = self.invoke("--single")
        self.assertEqual((report["status"], report["reason"]), ("BLOCKED", "SINGLE_ONLY"))
        self.assertEqual(len(report["stages"]), 1)
        stage = report["stages"][0]
        self.assertEqual(stage["fields"], [[4, 2, 5], [6, 2, 9], [6, 2, 9]])
        self.assertEqual((stage["matches"], stage["constraint"]), (1, "unset"))
        self.assertEqual(before, snapshot())
        self.assertFalse((self.home / "state").exists())

    def test_interactive_manual_switch_real_parser_never_grants_dispatch(self):
        switches = iter((A, B, A))
        def switch(*_):
            self.cfg.write_bytes(frame(next(switches)))
            return ""
        report = self.invoke("--interactive", confirm=switch)
        self.assertEqual((report["status"], report["reason"]), ("PASS", "ABA_CORRELATED"))
        stages = report["stages"]
        self.assertEqual([r["phase"] for r in stages], ["A", "B", "A2"])
        self.assertTrue(all(r["stable"] and r["matches"] == 1 for r in stages))
        for key in ("alias_group", "record_group"):
            a, b, again = [row[key] for row in stages]
            self.assertIsInstance(a, int)
            self.assertIsInstance(b, int)
            self.assertEqual(a, again)
            self.assertNotEqual(a, b)
        self.assertEqual(gd_native.active_account_key(), "")

    def samples(self):
        first = probe.gd_account.observe()
        self.cfg.write_bytes(frame(B))
        second = probe.gd_account.observe()
        self.cfg.write_bytes(frame(A))
        return first, second

    def sequence(self, rows, windows=(READY, READY, READY)):
        stages = iter(zip(rows, windows))
        with patch.object(probe.gd_account, "observe") as read:
            def switch(*_):
                read.return_value, self.window.return_value = next(stages)
                return ""
            return self.invoke("--interactive", confirm=switch)

    def test_ambiguous_or_stale_evidence_is_inconclusive(self):
        a, b = self.samples()
        cases = {
            "no change": (a, a, a),
            "not restored": (a, b, b),
            "reordered only": (a, replace(a, siblings=a.siblings[::-1]), a),
            "different record on return": (a, b, replace(a, key="private-key-C")),
            "same record for both": (a, replace(b, key=a.key), a),
            "duplicate": (a, replace(b, matches=2), a),
            "conflict": (a, replace(b, constraint="conflict"), a),
            "mismatch": (a, replace(b, constraint="mismatch"), a),
        }
        for case, rows in cases.items():
            with self.subTest(case=case):
                self.assertEqual(self.sequence(rows)["status"], "BLOCKED")

    def test_changed_process_window_or_version_is_inconclusive(self):
        a, b = self.samples()
        for middle in (("ambiguous", 0, 0, ""), ("ready", 48, *READY[2:]),
                       ("ready", READY[1], 628, READY[3]), (*READY[:3], "9.9.9.9")):
            with self.subTest(context=middle):
                report = self.sequence((a, b, a), (READY, middle, READY))
                self.assertEqual(report["status"], "BLOCKED")

    def test_mid_read_switch_does_not_count_as_stable(self):
        a, b = self.samples()
        with patch.object(probe.gd_account, "observe", side_effect=cycle((a, b))) as read:
            report = self.invoke("--interactive", confirm=lambda *_: "")
        self.assertEqual(report["status"], "BLOCKED")
        self.assertFalse(report["stages"][0]["stable"])
        self.assertLess(read.call_count, 100)

    def test_interrupted_confirmation_and_private_exception_fail_quietly(self):
        self.assertEqual(self.invoke("--interactive", confirm=EOFError(PRIVATE))["status"], "BLOCKED")
        with patch.object(probe.gd_account, "observe", side_effect=OSError(PRIVATE)):
            self.assertEqual(self.invoke("--single")["status"], "BLOCKED")

    def test_interactive_single_and_unexpected_input(self):
        report = self.invoke("--interactive", confirm=iter(["S"]))
        self.assertEqual((report["reason"], len(report["stages"])), ("SINGLE_ONLY", 1))
        with patch.object(probe, "_sample") as sample:
            report = self.invoke("--interactive", confirm=iter([PRIVATE]))
            self.assertEqual(report["reason"], "CANCELLED")
            sample.assert_not_called()

    def test_timeout_discontinues_sampling_and_hides_context(self):
        with patch.object(probe, "_sample", side_effect=TimeoutError(PRIVATE)) as sample:
            report = self.invoke("--interactive", confirm=iter([""]))
            sample.assert_called_once()
            self.assertEqual((report["status"], report["reason"]), ("BLOCKED", "TIMEOUT"))

    def test_observation_metadata_does_not_echo_untrusted_labels(self):
        a, _ = self.samples()
        forged = replace(a, constraint=PRIVATE, format=PRIVATE, reason=PRIVATE)
        self.window.return_value = (PRIVATE, 0, 0, PRIVATE)
        with patch.object(probe.gd_account, "observe", return_value=forged):
            report = self.invoke("--single")
        stage = report["stages"][0]
        self.assertEqual((stage["constraint"], stage["format"], stage["reason"], stage["window"]),
                         ("unknown", "unknown", "UNKNOWN", "identity_unverified"))

    def test_list_order_and_changed_payloads_are_distinct(self):
        a, b = self.samples()
        swapped = self.sequence((a, replace(b, siblings=b.siblings[::-1]), a))
        self.assertEqual([r["list_change"] for r in swapped["stages"]],
                         ["initial", "reordered", "reordered"])
        changed = self.sequence((a, replace(b, siblings=(PRIVATE.encode(),)), a))
        self.assertEqual((changed["status"], changed["reason"]), ("BLOCKED", "LIST_CHANGED"))


if __name__ == "__main__":
    unittest.main()
