"""0.7.2 CLI regression checks, isolated files and synthetic adapters only."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import gd_native
import gd_web
import geminidock as cli


class CoreRevisionTest(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext if hasattr(self, 'enterContext') else self._enter
        self.home = Path(stack(tempfile.TemporaryDirectory()))
        self.project = self.home / "project"
        self.project.mkdir()
        self.brief = self.home / "brief.md"
        self.brief.write_text("OFFLINE-SYNTHETIC-CONTENT", encoding="utf-8")
        self.state = self.home / "state"
        stack(patch.multiple(cli, STATE_DIR=self.state, TASKS_DIR=self.state / "tasks",
                             PROFILE_DIR=self.state / "profile", LOCK_FILE=self.state / "lock",
                             LOG_FILE=self.state / "log"))
        self.win_startup_env = {k: os.environ[k] for k in ('SYSTEMROOT', 'WINDIR') if k in os.environ}
        stack(patch.dict(os.environ, clear=True, HOME=str(self.home), USERPROFILE=str(self.home),
                         LOCALAPPDATA=str(self.home)))
        stack(patch.object(gd_native, "native_installed", return_value=False))
        stack(patch.object(gd_native, "active_account_key", return_value=None))
        self.web = Mock()
        # Use the actual production identity method, not an invented synthetic account key.
        self.web.account_binding.side_effect = lambda: gd_web.GeminiWeb.account_binding(None)
        self.web.state.return_value = {}
        self.web.ask.return_value = {"text": "synthetic reply", "conv_id": "offline-ticket"}
        self.open = stack(patch.object(cli, "open_web", return_value=(self.web.cdp, self.web, False)))
        self.native = stack(patch.object(cli, "_run_native",
                                         side_effect=AssertionError("unexpected native interaction")))

    def _enter(self, cm):  # Python 3.10
        value = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        return value

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def dispatch(self, *args):
        return self.run_cli("--dir", str(self.project), "--brief", str(self.brief), *args)

    def test_native_modes_do_not_deliver_to_web_or_create_task(self):
        for env, flags in [
            ({}, ["--native-mode", "task"]), ({"GEMINIDOCK_NATIVE_MODE": " TaSk "}, []),
            ({"GEMINIDOCK_NATIVE_MODE": "chat"}, []),
            ({"GEMINIDOCK_NATIVE_MODE": "task"}, ["--backend", "web"]),
            ({"GEMINIDOCK_NATIVE_MODE": "task"}, ["--native-mode", "auto"]),
            ({"GEMINIDOCK_NATIVE_MODE": "task"}, ["--native-mode", "chat", "--backend", "native"]),
            ({"GEMINIDOCK_NATIVE_MODE": "tasKk"}, []),
            ({"GEMINIDOCK_NATIVE_MODE": "task", "GEMINIDOCK_REQUEST_ID": "e"*32}, []),
        ]:
            with self.subTest(env=env, flags=flags), patch.dict(os.environ, env):
                self.assertEqual(self.dispatch(*flags)[0], 2)
                self.open.assert_not_called()
                self.native.assert_not_called()
                self.assertFalse(self.state.exists())
                self.assertFalse((self.project / ".gemini-task").exists())

    def test_mcp_stdio_inherited_task_runs_real_cli_without_browser_entry(self):
        # Exact CLI/exception module bytes; the only installed adapters are inert sentinels.
        root = Path(cli.__file__).resolve().parent
        sandbox = self.home / "app"
        sandbox.mkdir()
        for name in ("geminidock.py", "gd_web.py"):
            shutil.copyfile(root / name, sandbox / name)
        (sandbox / "gd_native.py").write_text(
            "from pathlib import Path\nimport json,os\ndef native_installed():\n"
            "    Path(__file__).with_suffix('.probe').write_text(json.dumps(["
            "os.environ['GEMINIDOCK_NATIVE_MODE'],os.environ['GEMINIDOCK_REQUEST_ID']]))\n"
            "    return False\n", encoding="utf-8")
        (sandbox / "gd_cdp.py").write_text(
            "from pathlib import Path\n"
            "CDPError=WebSocketError=RuntimeError\nCDPSession=object\norigin_matches=trusted_origin=None\n"
            "def ensure_browser(*a, **kw):\n"
            "    Path(__file__).with_suffix('.probe').touch()\n"
            "    raise RuntimeError('offline sentinel')\n", encoding="utf-8")
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "dispatch", "arguments": {"dir": str(self.project),
                          "brief_text": "OFFLINE-SYNTHETIC-CONTENT", "wait_seconds": 8}}}
        child_env = dict(os.environ, **self.win_startup_env, GEMINIDOCK_NATIVE_MODE="task",
                         GEMINIDOCK_BIN=str(sandbox / "geminidock.py"), GEMINIDOCK_STATE_DIR=str(self.state),
                         TEMP=str(self.home), TMP=str(self.home))
        proc = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", str(root / "mcp_server.py")],
                              env=child_env, input=json.dumps(req) + "\n", encoding="utf-8",
                              capture_output=True, timeout=15, cwd=self.home)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)["result"]
        self.assertTrue(result.get("isError"), result)
        inherited, request_id = json.loads((sandbox / "gd_native.probe").read_text())
        self.assertEqual(inherited, "task")
        self.assertRegex(request_id, r"^[0-9a-f]{32}$")
        self.assertFalse((sandbox / "gd_cdp.probe").exists(), "an inherited task invoked the offline browser sentinel")
        fields = json.loads(result["content"][0]["text"])
        self.assertIn("exit 2", fields["error"])
        self.assertFalse((self.project / ".gemini-task").exists())
        self.assertNotIn("OFFLINE-SYNTHETIC-CONTENT", proc.stdout)

    def test_unbound_web_can_dispatch_but_is_explicitly_not_resumable(self):
        rc, _, err = self.dispatch("--backend", "web")
        self.assertEqual(rc, 0, err)
        self.assertIn("不支持追问", err)
        [record] = cli._task_records()
        self.assertFalse(record["followup_supported"])
        self.assertIn("账号", record["followup_reason"])
        self.open.reset_mock()
        rc, _, err = self.dispatch("--backend", "web", "--conv-id", "offline-ticket")
        self.assertEqual(rc, 13)
        self.assertIn("不支持追问", err)
        self.open.assert_not_called()
        self.assertEqual(self.web.ask.call_count, 1)

    def test_web_refuses_identity_change_before_navigation_or_upload(self):
        self.web.account_binding.side_effect = None
        self.web.account_binding.return_value = "first-synthetic-account"
        self.assertEqual(self.dispatch("--backend", "web")[0], 0)
        self.web.account_binding.return_value = "second-synthetic-account"
        self.assertEqual(self.dispatch("--backend", "web", "--conv-id", "offline-ticket")[0], 13)
        self.web.open_conversation.assert_not_called()
        self.web.open_existing_conversation.assert_not_called()
        self.assertEqual(self.web.ask.call_count, 1)

    def test_closed_worker_status_rereads_and_never_writes(self):
        cli.TASKS_DIR.mkdir(parents=True)
        path = cli.TASKS_DIR / "synthetic.json"
        start = {"task_id": "synthetic", "status": "running", "pid": 113}
        finish = dict(start, status="completed", exit_code=0, result_sha256="f"*64)
        path.write_text(json.dumps(start), encoding="utf-8")
        def finish_then_exit(pid):
            path.write_text(json.dumps(finish), encoding="utf-8")
            return False
        with patch.object(cli, "pid_alive", side_effect=finish_then_exit), patch.object(cli, "save_json", wraps=cli.save_json) as save:
            rc, out, _ = self.run_cli("status", "--json")
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["recent"], [finish])
            save.assert_not_called()
        self.assertEqual(path.read_bytes(), json.dumps(finish).encode())

    def test_gone_worker_is_display_only_and_empty_status_creates_nothing(self):
        self.assertEqual(self.run_cli("status", "--json")[0], 0)
        self.assertFalse(self.state.exists())
        cli.TASKS_DIR.mkdir(parents=True)
        path = cli.TASKS_DIR / "gone.json"
        record = {"task_id": "gone", "status": "queued", "pid": 113}
        original = json.dumps(record).encode()
        path.write_bytes(original)
        with patch.object(cli, "pid_alive", return_value=False), patch.object(cli, "save_json", wraps=cli.save_json) as save:
            rc, out, _ = self.run_cli("status", "--json")
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["recent"][0]["status"], "exited")
            save.assert_not_called()
        self.assertEqual(path.read_bytes(), original)

    def test_maybe_sent_is_part_of_first_terminal_publication(self):
        self.web.ask.side_effect = gd_web.MaybeSent("synthetic uncertain click")
        terminal = []
        save = cli.save_json
        def observe(path, record):
            if record.get("status") == "failed": terminal.append(record.get("maybe_sent"))
            return save(path, record)
        with patch.object(cli, "save_json", side_effect=observe):
            self.assertNotEqual(self.dispatch("--backend", "web")[0], 0)
        self.assertEqual(terminal, [True])

    def test_late_timeout_after_send_keeps_no_retry_signal_without_conversation_id(self):
        def timed_out(*args, on_sent, **kwargs):
            on_sent({})
            raise gd_web.ReplyTimeout("synthetic timeout", "")
        self.web.ask.side_effect = timed_out
        self.assertEqual(self.dispatch("--backend", "web")[0], 124)
        [record] = cli._task_records()
        self.assertIs(record.get("maybe_sent"), True)
        # The Web adapter can time out after its one click even without a fresh DOM receipt.
        self.web.ask.side_effect = gd_web.ReplyTimeout("no correlated receipt", "")
        self.assertEqual(self.dispatch("--backend", "web")[0], 124)
        self.assertTrue(all(r.get("maybe_sent") is True for r in cli._task_records()))

if __name__ == "__main__":
    unittest.main()
