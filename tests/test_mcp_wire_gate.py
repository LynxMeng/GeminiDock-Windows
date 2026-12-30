"""Auto/MCP wire identity failure must stay native exit 13.

A placeholder Gemini.exe path is created only so resolve_backend(auto) selects
native. The placeholder is never launched: account verification fails first.
This is not a Gemini Desktop install or a real client run.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "geminidock.py"
WIRE = bytes.fromhex(
    "2205757365723132090a057573657231100132090a0575736572321002"
)


def prepare(root: Path):
    project = root / "Synthetic"
    brief = project / "brief.md"
    cfg = root / "Google/Gemini/Config/account_config"
    exe = root / "Google/Gemini/app-1.29.3.0/Gemini.exe"
    reg = root / "Gemini/connected_folders.json"
    project.mkdir()
    brief.write_text("SYNTHETIC MCP CHAT ONLY", encoding="utf-8")
    cfg.parent.mkdir(parents=True)
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"placeholder-not-gemini")
    reg.parent.mkdir()
    cfg.write_bytes(WIRE)
    reg.write_text(json.dumps({"accounts": {
        "opaque-a": {"userAlias": "user1"},
        "opaque-b": {"userAlias": "user2"},
    }}), encoding="utf-8")
    return project, brief


class McpWireGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.project, self.brief = prepare(self.root)
        self.state = self.root / "state"
        self.env = os.environ.copy()
        self.env.update({
            "LOCALAPPDATA": str(self.root),
            "GEMINIDOCK_STATE_DIR": str(self.state),
            "GEMINIDOCK_BIN": str(CLI),
            "GEMINIDOCK_USER_ALIAS": "",
            "GEMINI_APP_RUN_USER_ALIAS": "",
            "GEMINIDOCK_NATIVE_DISABLE": "0",
            "GEMINIDOCK_BACKEND": "",
            "GEMINI_APP_RUN_BACKEND": "",
        })

    def tearDown(self):
        self.tmp.cleanup()

    def test_auto_cli_selects_native_and_exits_13(self):
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(CLI),
             "--dir", str(self.project), "--brief", str(self.brief)],
            env=self.env, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(proc.returncode, 13)
        self.assertIn("[CANDIDATE_ONLY]", proc.stderr)
        self.assertNotIn("网页", proc.stderr)
        self.assertFalse((self.state / "tasks").exists())
        self.assertFalse((self.project / ".gemini-task").exists())

    def test_mcp_dispatch_reports_exit_13_without_retry_or_web(self):
        env = self.env
        code = r"""
import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import mcp_server as mcp
project = sys.argv[2]
result = mcp._run_dispatch(project, "SYNTHETIC MCP CHAT ONLY", 1, wait_seconds=8)
print(json.dumps({
    "isError": bool(result.get("isError")),
    "text": result.get("content", [{}])[0].get("text", ""),
}, ensure_ascii=False))
"""
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", "-c", code, str(ROOT), str(self.project)],
            env=env, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(payload["isError"])
        self.assertIn("exit 13", payload["text"])
        self.assertIn("CANDIDATE_ONLY", payload["text"])
        self.assertNotIn("gemini.google.com", payload["text"])
        tasks = list((self.state / "tasks").glob("*.json")) if (self.state / "tasks").exists() else []
        self.assertEqual(tasks, [])


if __name__ == "__main__":
    unittest.main()
