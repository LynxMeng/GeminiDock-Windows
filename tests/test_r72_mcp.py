"""Independent 0.7.2 stdio contract checks. All files/worker/jobs are synthetic."""
import hashlib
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

# The real stdio entry point spawns this deliberately inert test worker instead
# of Gemini. It refuses to run without -B and never touches a network or UI.
WORKER = r"""
import hashlib, json, os, sys, time
from pathlib import Path
assert sys.dont_write_bytecode, "subprocess must receive -B"
if sys.argv[1] == "status":
    assert "--json" in sys.argv
    print(json.dumps({"running": [], "recent": [{"task_id":"test", "status":"failed",
                    "maybe_sent":True, "account_binding":"DO_NOT_DISCLOSE_BINDING"}]}))
    raise SystemExit(0)
def arg(k):
    return sys.argv[sys.argv.index(k)+1] if k in sys.argv else ""
project, state = Path(arg("--dir")), Path(os.environ["GEMINIDOCK_STATE_DIR"])
rid = os.environ["GEMINIDOCK_REQUEST_ID"]
tid = "mcp-" + rid
file = project / ".gemini-task" / tid / "result.md"
file.parent.mkdir(parents=True)
record = state / "tasks" / (tid + ".json")
record.parent.mkdir(parents=True, exist_ok=True)
mode = Path(arg("--brief")).read_text(encoding="utf8")
meta = dict(task_id=tid, request_id=rid, pid=os.getpid(), dir=str(project), result_path=str(file),
            conv_id="", parent_conv_id=arg("--conv-id"), backend="web", account_binding="")
def save():
    tmp=record.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta), encoding="utf8")
    tmp.replace(record)
if mode in ("ambiguous", "async-ambiguous"):
    meta.update(status="running", maybe_sent=True); save()
    if mode == "async-ambiguous": time.sleep(4)
    meta.update(status="failed", exit_code=14, error="Synthetic ambiguous receipt"); save()
    raise SystemExit(14)
body=b"x" * (256*1024) + b"original suffix"
file.write_bytes(body)
meta.update(status="completed", exit_code=0, conv_id="local-"+tid,
            result_sha256=hashlib.sha256(body).hexdigest())
if mode == "tampered": file.write_bytes(body[:-1]+b"!")
if mode == "missing": file.unlink()
if mode == "legacy": del meta["result_sha256"]
if mode == "unfinished":
    meta.update(status="timeout", exit_code=124, maybe_sent=True); save()
    raise SystemExit(124)
save()
"""


class TestMCP72(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.home = Path(t.name).resolve()
        self.project = self.home / "synthetic"
        self.project.mkdir()
        self.state = self.home / "state"
        worker = self.home / "worker.py"
        worker.write_text(WORKER, encoding="utf8")
        self.env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home), LOCALAPPDATA=str(self.home),
                        GEMINIDOCK_STATE_DIR=str(self.state), GEMINIDOCK_BIN=str(worker))

    def rpc(self, method, params=None):
        msg = {"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}}
        proc = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", str(ROOT / "mcp_server.py")],
                              env=self.env, input=json.dumps(msg)+"\n", capture_output=True,
                              text=True, encoding="utf8", check=True, timeout=15)
        self.assertEqual(proc.stderr, "")
        return json.loads(proc.stdout)["result"]

    def tool(self, name, **args):
        res = self.rpc("tools/call", {"name":name, "arguments":args})
        data = json.loads(res["content"][0]["text"])
        self.assertIn("maybe_sent", data)
        self.assertIs(data["do_not_resend"], True)
        return bool(res.get("isError")), data

    def send(self, brief, **options):
        return self.tool("dispatch", dir=str(self.project), brief_text=brief, **options)

    def test_sync_and_poll_reject_missing_legacy_and_suffix_tampering(self):
        for mode in ["missing", "legacy", "tampered"]:
            with self.subTest(mode=mode):
                failed, data = self.send(mode)
                self.assertTrue(failed)
                poll = self.tool("status", task_id=data["task_id"])
                self.assertTrue(poll[0])
                for item in [data, poll[1]]:
                    self.assertEqual((item["status"],item["result"]), ("result_unverified", ""))
                    self.assertNotIn("result_sha256", item)

    def test_verified_prefix_full_digest_and_web_capability(self):
        failed, data = self.send("good")
        self.assertFalse(failed)
        meta = json.loads((self.state / "tasks" / (data["task_id"]+".json")).read_bytes())
        self.assertEqual(len(data["result"]), mcp.MAX_RESULT_BYTES)
        self.assertTrue(data["result_truncated"])
        self.assertEqual(data["result_sha256"], hashlib.sha256(Path(data["result_path"]).read_bytes()).hexdigest())
        self.assertFalse(data["followup_supported"])
        self.assertIn("账号", data["followup_reason"])
        with patch.object(os, "open", wraps=os.open) as opened:
            self.assertEqual(mcp._result_fields(meta)["result"], data["result"])
        self.assertEqual(opened.call_count, 1, "never reopen result to read its excerpt")
        self.assertEqual(data["result_sha256"], self.tool("status", task_id=data["task_id"])[1]["result_sha256"])
        self.assertIn("账号", [t for t in self.rpc("tools/list")["tools"] if t["name"]=="followup"][0]["description"])
        self.assertEqual(self.rpc("initialize")["serverInfo"]["version"], "0.8.1-preview")

    def test_hardlink_and_verify_limit(self):
        _, data = self.send("good")
        f = Path(data["result_path"])
        alias = self.home / "alias"
        os.link(f, alias)
        failed, bad = self.tool("status", task_id=data["task_id"])
        self.assertTrue(failed)
        self.assertEqual(bad["result"], "")
        alias.unlink()
        with f.open("wb") as stream:
            stream.truncate(mcp.MAX_VERIFY_BYTES+1)
        failed, bad = self.tool("status", task_id=data["task_id"])
        self.assertTrue(failed)
        self.assertEqual(bad["result"], "")
        self.assertIn("64 MiB", bad["error"])

    def test_sync_failed_marker_and_partial_timeout_without_bytes(self):
        for mode, code in [("ambiguous",14), ("unfinished",124)]:
            with self.subTest(mode=mode):
                failed, err = self.send(mode)
                self.assertTrue(failed)
                self.assertEqual(err["exit_code"], code)
                self.assertIs(err["maybe_sent"], True)
                self.assertNotIn("result", err)
                failed, poll = self.tool("status", task_id=err["task_id"])
                self.assertFalse(failed)
                self.assertIs(poll["maybe_sent"], True)
                self.assertEqual(poll["result"], "")

    def test_async_ambiguous_is_pollable_never_resubmitted(self):
        failed, pending = self.send("async-ambiguous", background=True)
        self.assertFalse(failed)
        self.assertEqual(pending["status"], "running")
        self.assertIs(pending["maybe_sent"], True)
        deadline = time.monotonic()+8
        while time.monotonic() < deadline:
            _, poll = self.tool("status", task_id=pending["task_id"])
            if poll["status"] == "failed":
                break
            time.sleep(.1)
        self.assertEqual(poll["status"], "failed")
        self.assertIs(poll["maybe_sent"], True)
        self.assertEqual(len(list((self.state/"tasks").glob("*.json"))), 1)

    def test_status_listing_minimizes_and_preserves_uncertainty(self):
        failed, data = self.tool("status", all=True)
        self.assertFalse(failed)
        self.assertIs(data["recent"][0]["maybe_sent"], True)
        self.assertTrue(data["recent"][0]["do_not_resend"])
        self.assertNotIn("DO_NOT_DISCLOSE_BINDING", str(data))
        self.assertNotIn("result", data["recent"][0])
        failed, missing = self.tool("status", task_id="absent")
        self.assertTrue(failed)
        self.assertIsNone(missing["maybe_sent"])


if __name__ == "__main__":
    unittest.main()
