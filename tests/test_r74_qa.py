"""Independent 0.7.4 acceptance fixture. No live desktop, files, account, or model.

Use the real CLI and native element/document/blank logic; replace only the OS/UIA provider.
The extra layout code point below is synthetic, NOT a claim about a user's actual text.
"""
import contextlib
import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import test_r73_qa as q

n, cli = q.n, q.cli
LABEL = "问问 Gemini"
MIRROR = LABEL + "\u200b"
PRIVATE = "QA_SYNTHETIC_DO_NOT_EXPORT_74"
SELECTOR = "打开模式选择器，当前模式为“Neon”"


class QA74ReadOnlyNativePreflight(unittest.TestCase):
    def exercise(self, *, state="empty", version=(1, 29, 3, 0), selector=True,
                 enum_error=False, drift=False, foreign_first=True):
        a = q.actor()
        a.win.CurrentNativeWindowHandle = a.hwnd
        docs = [q.doc(a.win, PRIVATE, PRIVATE) for _ in range(2)]
        main, foreign = docs[::-1] if foreign_first else docs
        ed = q.edit(main, MIRROR, MIRROR)
        if selector:
            q.Node(main, q.BTN, SELECTOR)
        q.Node(foreign, q.BTN, SELECTOR)
        q.Node(foreign, q.BTN, "发送")
        if state == "typed":
            ed.CurrentClassName = "ql-editor"
            ed.val = ed.text = LABEL
            q.Node(main, q.BTN, "发送")
        elif state == "stale":
            q.Node(main, q.BTN, "发送")
        elif state == "mismatch":
            ed.text = PRIVATE
        if enum_error:
            real_find = main.FindAll
            def find(scope, kind):
                if kind == q.BTN:
                    raise RuntimeError(PRIVATE)
                return real_find(scope, kind)
            main.FindAll = find

        windows = dict(status="ready", matched=1, hidden=0, visible=1, minimized=0)
        with contextlib.ExitStack() as st:
            enter = st.enter_context
            enter(patch.object(n, "_user32", object()))
            enter(patch.object(n, "_window_pid", return_value=q.PID))
            enter(patch.object(n, "_verified_process", return_value=True))
            enter(patch.object(n, "native_window_probe", return_value=(windows, a.hwnd)))
            enter(patch.object(n, "app_exe", return_value=Path("/") / PRIVATE / "Gemini.exe"))
            enter(patch.object(n, "app_version", return_value=".".join(map(str, version))))
            enter(patch.object(n, "_file_version", return_value=version))
            enter(patch.object(n, "_load_uia", return_value=(a.uia, a.UIA)))
            enter(patch.object(n, "NativeGemini", return_value=a))
            blocked = [enter(patch.object(obj, name, side_effect=AssertionError(name))) for obj, name in
                       [(n, "account_alias"), (n, "connected_folders_info"), (n, "_send_inputs"),
                        (a, "_focus_window"), (a, "_invoke"), (a, "_submit"), (a, "connect"),
                        (cli, "_run_native"), (cli, "_run_web"), (n.subprocess, "Popen")]]
            if drift:
                inspect = a._inspect_blank
                count = [0]
                def inspect_and_transition(e):
                    raw, flags = inspect(e)
                    if count[0] == 0:
                        q.Node(main, q.BTN, "发送")
                    count[0] += 1
                    return raw, flags
                enter(patch.object(a, "_inspect_blank", side_effect=inspect_and_transition))

            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                rc = cli.main(["native-probe", "--json"])
            report = json.loads(out.getvalue())
            self.assertEqual(err.getvalue(), "")
            printable = json.dumps(report, ensure_ascii=False)
            for secret in [PRIVATE, MIRROR, LABEL, SELECTOR, "QA-Gemini.exe"]:
                self.assertNotIn(secret, printable)
            self.assertTrue(report["verified_window"] and report["doc_scoped"])
            self.assertEqual((report["visible_windows"], report["root_webarea_count"]), (1, 2))
            self.assertTrue(report["doc_text_readable"])
            self.assertEqual(report["model_call"], "not_tested")
            self.assertEqual((report["account_authorization"], report["folder_authorization"],
                              report["task_activity"]), ("not_checked",) * 3)
            self.assertIs(report["launch_attempted"], False)
            for mock in blocked:
                mock.assert_not_called()
            self.assertFalse(foreign.pattern_reads)
            self.assertTrue(main.range_requests and all(n == 1 for n in main.range_requests))
            self.assertTrue(all(0 < n <= 97 for n in ed.range_requests))
            if drift:
                self.assertEqual(count[0], 2)
            return rc, report

    def test_independent_mirrored_positive_in_both_document_orders(self):
        for first in [True, False]:
            with self.subTest(foreign_first=first):
                rc, r = self.exercise(foreign_first=first)
                self.assertEqual((rc, r["status"], r["ok"]), (0, "ui_preflight_pass", True))
                for flag in ["decorated_placeholder_candidate", "editor_text_equals_value",
                             "send_controls_clear", "mirrored_placeholder_confirmed", "blank_confirmed"]:
                    self.assertIs(r[flag], True, flag)
                self.assertIs(r["editor_text_empty"], False)
                self.assertIs(r["exact_placeholder"], False)

    def test_literal_active_draft_never_authorizes_send(self):
        rc, r = self.exercise(state="typed")
        self.assertEqual((rc, r["status"], r["blank_confirmed"]), (11, "blank_unconfirmed", False))

    def test_stale_css_and_sendable_draft_blocks(self):
        rc, r = self.exercise(state="stale")
        self.assertEqual((rc, r["status"], r["blank_confirmed"]), (11, "blank_unconfirmed", False))

    def test_other_version_and_disagreeing_patterns_refuse(self):
        for args in [dict(version=(1, 29, 3, 1)), dict(version=(0, 0, 0, 0)), dict(state="mismatch")]:
            with self.subTest(args=args):
                rc, r = self.exercise(**args)
                self.assertEqual((rc, r["ok"], r["blank_confirmed"]), (11, False, False))

    def test_missing_enumeration_not_proof_no_send(self):
        for args in [dict(enum_error=True), dict(selector=False)]:
            with self.subTest(args=args):
                rc, r = self.exercise(**args)
                self.assertEqual((rc, r["ok"], r["blank_confirmed"]), (11, False, False))

    def test_changed_between_independent_cli_observations_denied(self):
        rc, r = self.exercise(drift=True)
        self.assertEqual((rc, r["status"], r["blank_confirmed"]), (11, "blank_changed", False))


if __name__ == "__main__":
    unittest.main()
