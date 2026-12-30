"""Real stdio/server + synthetic worker contract tests; no Gemini/profile/network."""
import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import mcp_server as mcp

WORKER = r'''
import hashlib, json, os, sys, time
from pathlib import Path
def arg(flag, default=""):
    return sys.argv[sys.argv.index(flag)+1] if flag in sys.argv else default
project = Path(arg("--dir"))
state = Path(os.environ["GEMINIDOCK_STATE_DIR"])
req = os.environ["GEMINIDOCK_REQUEST_ID"]
tid = "mcp-" + req
brief = Path(arg("--brief")).read_text(encoding="utf8")
parent = arg("--conv-id")
task = project / ".gemini-task" / tid
task.mkdir(parents=True)
result = task / "result.md"
meta_dir = state / "tasks"
meta_dir.mkdir(parents=True, exist_ok=True)
record = meta_dir / (tid + ".json")
meta = dict(task_id=tid, pid=os.getpid(), dir=str(project), request_id=req,
            result_path=str(result), parent_conv_id=parent, conv_id="", status="queued")
def save():
    tmp = record.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta), encoding="utf8")
    tmp.replace(record)
if brief == "late-reject":
    time.sleep(1.5)
if brief in ("reject", "late-reject"):
    print("scope mismatch", file=sys.stderr)
    raise SystemExit(13)
if brief == "no-record":
    print(project / "fake-output")
    raise SystemExit(0)
if brief == "late":
    time.sleep(1.4)
save()
if brief == "slow":
    time.sleep(1.0)
result.write_text(("x" * (300 * 1024) if brief == "big" else brief) + "\nDONE\n", encoding="utf8")
meta.update(conv_id="app-"+tid, status="completed", exit_code=0,
            result_sha256=hashlib.sha256(result.read_bytes()).hexdigest())
if brief == "foreign-project": meta["dir"] = str(project.parent)
if brief == "wrong-parent": meta["parent_conv_id"] = "elsewhere"
if brief == "wrong-pid": meta["pid"] = os.getpid() + 1
if brief == "unscoped-path": meta["result_path"] = str(project / "fake-output")
if brief == "stale-request": meta["request_id"] = "old"
if brief == "missing-result": result.unlink()
save()
# A valid-looking stdout path must never override a task record.
print(project / "fake-output")
'''


class McpCorrelationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.project = self.home / "synthetic-project"
        self.project.mkdir()
        self.state = self.home / "state"
        self.worker = self.home / "stub.py"
        self.worker.write_text(WORKER, encoding="utf8")
        (self.project / "fake-output").write_text("DO NOT DISCLOSE", encoding="utf8")
        for ctx in (patch.object(mcp, "STATE_DIR", self.state), patch.object(mcp, "CLI_BIN", self.worker),
                    patch.dict(os.environ, {"GEMINIDOCK_STATE_DIR": str(self.state), "GEMINIDOCK_BIN": str(self.worker)})):
            ctx.start()
            self.addCleanup(ctx.stop)

    @staticmethod
    def content(result):
        return json.loads(result["content"][0]["text"])

    def launch(self, text, parent="", **options):
        return mcp._run_dispatch(str(self.project), text, 1, conv_id=parent, **options)

    def test_fresh_conversation_not_input_or_stdout(self):
        first = self.content(self.launch("seed"))
        second = self.content(self.launch("追问", first["conv_id"]))
        self.assertEqual(second["conv_id"], "app-" + second["task_id"])
        self.assertNotEqual(first["conv_id"], second["conv_id"])
        self.assertEqual(second["parent_conv_id"], first["conv_id"])
        self.assertEqual(second["result"], "追问\nDONE\n")
        status = self.content(mcp._run_status(task_id=second["task_id"]))
        for field in ("conv_id", "parent_conv_id", "result", "task_id"):
            self.assertEqual(status[field], second[field])

    def test_foreign_stale_missing_or_malformed_child_fails_closed(self):
        for text in ("reject", "foreign-project", "wrong-parent", "wrong-pid", "unscoped-path",
                     "stale-request", "missing-result", "no-record"):
            with self.subTest(text=text):
                result = self.launch(text, "app-parent")
                self.assertTrue(result["isError"])
                self.assertNotIn("DO NOT DISCLOSE", str(result))
                if text == "reject":
                    self.assertIn("exit 13", str(result))

    def test_async_does_not_borrow_parent_handle(self):
        with patch.object(mcp, "BACKGROUND_PROBE_SECONDS", 0.1):
            running = self.content(self.launch("slow", "app-origin", background=True))
        self.assertEqual(running["status"], "running")
        self.assertEqual(running["conv_id"], "")
        self.assertEqual(running["parent_conv_id"], "app-origin")
        self.assertRegex(running["task_id"], r"^mcp-[0-9a-f]{32}$")
        self.wait_finished(running["task_id"])

    def wait_finished(self, tid):
        end = time.monotonic() + 8
        while time.monotonic() < end:
            res = mcp._run_status(task_id=tid)
            if not res.get("isError") and self.content(res)["status"] == "completed":
                break
            time.sleep(0.025)
        else:
            self.fail("not seen completed")
        final = self.content(mcp._run_status(task_id=tid))
        self.assertEqual(final["conv_id"], "app-" + tid)
        while list((self.state / "mcp-briefs").glob("*.md")) and time.monotonic() < end:
            time.sleep(0.025)
        self.assertFalse(list((self.state / "mcp-briefs").glob("*.md")))

    def test_starting_is_not_admitted_or_completed(self):
        running = self.content(self.launch("late", "app-origin", wait_seconds=0.1))
        self.assertEqual((running["status"], running["result_path"], running["conv_id"]), ("starting", "", ""))
        self.assertEqual(self.content(mcp._run_status(task_id=running["task_id"]))["status"], "starting")
        self.wait_finished(running["task_id"])

    def test_late_rejection_is_not_running_forever(self):
        early = self.content(self.launch("late-reject", "app-parent", wait_seconds=0.1))
        self.assertEqual(early["status"], "starting")
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            polled = mcp._run_status(task_id=early["task_id"])
            if polled.get("isError"):
                self.assertIn("exit 13", str(polled))
                self.assertIn("scope mismatch", str(polled))
                return
            time.sleep(0.05)
        self.fail("late child failure not reported")

    def test_result_truncation_and_path_boundaries(self):
        data = self.content(self.launch("big"))
        self.assertTrue(data["result_truncated"])
        self.assertEqual(len(data["result"]), mcp.MAX_RESULT_BYTES)
        self.assertTrue(self.content(mcp._run_status(task_id=data["task_id"]))["result_truncated"])
        self.assertTrue(mcp._run_status(task_id="../unrelated").get("isError"))

    def test_alias_pid_must_be_unique_legacy_records(self):
        d = self.state / "tasks"
        d.mkdir(parents=True)
        for tid in ("20250101-111111", "20250102-222222"):
            (d / (tid + ".json")).write_text(json.dumps(dict(pid=12345, task_id=tid)), encoding="utf8")
        self.assertFalse(mcp._find_task_by_id("12345"))
        self.assertEqual(mcp._find_task_by_id("20250102-222222")["pid"], 12345)

    def test_concurrent_children_distinct_task_and_output(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            items = list(pool.map(lambda i: self.content(self.launch(str(i))), range(12)))
        self.assertEqual(len({r["task_id"] for r in items}), 12)
        for i, r in enumerate(items):
            self.assertEqual(r["result"], f"{i}\nDONE\n")
            self.assertEqual(r["conv_id"], "app-" + r["task_id"])

    def test_symlink_result_not_read(self):
        data = self.content(self.launch("sample"))
        path = Path(data["result_path"])
        path.unlink()
        try:
            path.symlink_to(self.project / "fake-output")
        except (OSError, NotImplementedError) as e:
            self.skipTest("test requires local symlink support: " + str(e))
        result = mcp._run_status(task_id=data["task_id"])
        self.assertTrue(result["isError"])
        self.assertNotIn("DO NOT DISCLOSE", str(result))

    def test_real_cli_refuses_unregistered_or_cross_project_origin(self):
        import hashlib
        # Only the negative admission path is run: the backend is never opened.
        parent_id = "synthetic-origin"
        other = self.home / "same-name" / self.project.name
        result = other / ".gemini-task" / parent_id / "result.md"
        result.parent.mkdir(parents=True)
        result.write_text("synthetic data only", encoding="utf8")
        tasks = self.state / "tasks"
        tasks.mkdir(parents=True)
        meta = dict(task_id=parent_id, dir=str(other), task_dir=str(result.parent),
                    backend="web", binding_version=1, conv_id="known", account_binding="fixture-only",
                    status="completed", exit_code=0, result_path=str(result),
                    result_sha256=hashlib.sha256(result.read_bytes()).hexdigest())
        (tasks / (parent_id + ".json")).write_text(json.dumps(meta), encoding="utf8")
        profile = self.home / "empty-profile"
        env = {"HOME": str(self.home), "USERPROFILE": str(self.home),
               "GEMINIDOCK_PROFILE_DIR": str(profile), "GEMINIDOCK_BACKEND": "web"}
        with patch.object(mcp, "CLI_BIN", ROOT / "geminidock.py"), patch.dict(os.environ, env):
            for cid in ("not-registered", "known"):
                with self.subTest(cid=cid):
                    rejected = self.launch("synthetic followup", cid)
                    self.assertTrue(rejected["isError"])
                    self.assertIn("exit 13", rejected["content"][0]["text"])
            self.assertFalse((self.project / ".gemini-task").exists())
            self.assertFalse(profile.exists())

    def test_actual_stdio_reopen_preserves_authoritative_ids(self):
        def request(method, params=None):
            msg = dict(jsonrpc="2.0", id=1, method=method, params=params or {})
            proc = subprocess.run([sys.executable, "-I", "-X", "utf8", str(ROOT / "mcp_server.py")],
                                  input=json.dumps(msg) + "\n", capture_output=True, text=True,
                                  encoding="utf8", timeout=12, check=True)
            self.assertFalse(proc.stderr)
            return json.loads(proc.stdout)["result"]
        self.assertEqual(request("initialize")["serverInfo"]["name"], "geminidock-win")
        self.assertEqual([t["name"] for t in request("tools/list")["tools"]], ["dispatch", "followup", "status"])
        data = self.content(request("tools/call", {"name": "followup", "arguments": {
            "dir": str(self.project), "text": "你好", "conv_id": "app-previous"}}))
        self.assertEqual(data["result"], "你好\nDONE\n")
        got = self.content(request("tools/call", {"name": "status", "arguments": {"task_id": data["task_id"]}}))
        self.assertEqual(got["conv_id"], data["conv_id"])
        self.assertNotEqual(got["conv_id"], got["parent_conv_id"])


if __name__ == "__main__":
    unittest.main()
