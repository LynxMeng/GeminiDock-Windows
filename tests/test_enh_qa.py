"""Independent, offline public-interface checks (no Gemini/Chrome/agent installation).
Run: python -m unittest discover -s tests -p test_enh_qa.py -v
The concurrency test simulates only wall-clock time; workers, files and processes are real.
"""
import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CLI, MCP = ROOT / "geminidock.py", ROOT / "mcp_server.py"


class IndependentQA(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="gd-independent-")
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.home = self.tmp / "测试 Home (QA)"
        self.proj = self.tmp / "A 工具" / "Project (一)"
        for p in (self.home, self.proj, self.tmp / "state", self.tmp / "scratch"):
            p.mkdir(parents=True)
        self.env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "WINDIR", "COMSPEC", "PATHEXT",
                                               "SYSTEMDRIVE", "LANG") if k in os.environ}
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home), LOCALAPPDATA=str(self.home / "Local"),
                        APPDATA=str(self.home / "Roaming"), TMPDIR=str(self.tmp / "scratch"),
                        TMP=str(self.tmp / "scratch"), TEMP=str(self.tmp / "scratch"),
                        XDG_CONFIG_HOME=str(self.home / "cfg"), XDG_STATE_HOME=str(self.home / "st"),
                        XDG_CACHE_HOME=str(self.home / "cache"), PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1",
                        GEMINIDOCK_STATE_DIR=str(self.tmp / "state"), GEMINIDOCK_PROFILE_DIR=str(self.tmp / "profile"))
        self.brief = self.proj / "brief 一.md"
        self.brief.write_text("Offline synthetic exercise.", encoding="utf-8")

    def invoke(self, *argv, stdin=None):
        return subprocess.run([sys.executable, "-B", "-X", "utf8", *map(str, argv)], cwd=ROOT, env=self.env,
                              input=stdin, capture_output=True, encoding="utf-8", timeout=30)

    def test_public_diagnostics_safe_and_logs_metadata_only(self):
        marker = "OFFLINE_QA_BODY_SHOULD_NOT_BE_SHOWN"
        (self.tmp / "state" / "geminidock.log").write_text(marker, encoding="utf8")
        d = self.invoke(CLI, "doctor", "--skip-check", "--dir", self.proj, "--json")
        self.assertEqual(d.returncode, 0, d.stderr + d.stdout)
        checks = json.loads(d.stdout)
        self.assertTrue(any(row["item"] == "MCP 握手" and row["status"] == "PASS" for row in checks), checks)
        self.assertTrue(any("授权" in row["item"] and row["status"] == "UNVERIFIED" for row in checks))
        l = self.invoke(CLI, "logs", "--json")
        self.assertEqual(l.returncode, 0, l.stderr)
        self.assertEqual(json.loads(l.stdout)[0]["bytes"], len(marker))
        self.assertNotIn(marker, l.stdout + l.stderr)
        self.assertFalse((self.tmp / "profile").exists())

    def test_public_cli_help_version_status(self):
        h = self.invoke(CLI, "--help")
        self.assertEqual(h.returncode, 0, h.stderr)
        for flag in ("--dir", "--brief", "--conv-id", "--backend", "--attach"):
            self.assertIn(flag, h.stdout)
        v = self.invoke(CLI, "version")
        self.assertEqual(v.returncode, 0, v.stderr)
        self.assertRegex(v.stdout, r'\d+\.\d+')
        s = self.invoke(CLI, "status", "--json")
        self.assertEqual(s.returncode, 0, s.stderr)
        self.assertEqual(json.loads(s.stdout)["recent"], [])
        self.assertFalse((self.tmp / "profile").exists(), "read-only status unexpectedly opened a web profile")

    def test_missing_required_attachment_does_not_dispatch(self):
        missing = self.proj / "不存在.txt"
        r = self.invoke(CLI, "--dir", self.proj, "--brief", self.brief, "--attach", missing, "--backend", "web")
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn(missing.name, r.stderr + r.stdout)
        self.assertFalse((self.proj / ".gemini-task").exists())
        self.assertFalse((self.tmp / "profile").exists())

    def test_stdio_negotiation_and_real_status_error(self):
        def msg(i, method, params=None):
            return {"jsonrpc": "2.0", "id": i, "method": method, "params": params or {}}
        req = [msg(1, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                    "clientInfo": {"name": "offline-qa", "version": "1"}}),
               {"jsonrpc": "2.0", "method": "notifications/initialized"},
               msg(2, "tools/list"), msg(3, "ping"),
               msg(4, "tools/call", {"name": "status", "arguments": {"task_id": "20261201-000000"}}),
               msg(5, "tools/call", {"name": "followup", "arguments": {"dir": str(self.proj)}})]
        r = self.invoke(MCP, stdin="".join(json.dumps(x, ensure_ascii=False) + "\n" for x in req))
        self.assertEqual(r.returncode, 0, r.stderr)
        replies = [json.loads(line) for line in r.stdout.splitlines()]
        self.assertEqual(len(replies), 5)
        got = {x["id"]: x for x in replies}
        self.assertEqual(got[1]["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual({t["name"] for t in got[2]["result"]["tools"]}, {"dispatch", "followup", "status"})
        self.assertEqual(got[3]["result"], {})
        self.assertTrue(got[4]["result"]["isError"], got[4])
        self.assertEqual(got[5]["error"]["code"], -32602)
        self.assertFalse((self.proj / ".gemini-task").exists())
        self.assertFalse((self.tmp / "profile").exists())


    def test_config_real_entry_preserves_unrelated_bytes_and_edits(self):
        from codecs import BOM_UTF8
        import tomllib
        setup = ROOT / "scripts" / "setup_agent.py"
        home = self.home / "Codex (临时)"
        home.mkdir()
        self.env["CODEX_HOME"] = str(home)
        conf = home / "config.toml"
        orig = BOM_UTF8 + ('# 中文注释\r\n[mcp_servers.other] # unrelated header\r\n'
                           'command="unchanged"\r\n[projects."工作 1"] # keep\r\n'
                           'label="offline-marker"\r\n').encode("utf-8")
        conf.write_bytes(orig)
        def setup_cli(*opts):
            r = self.invoke(setup, "--agent", "codex", *opts)
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        setup_cli("--dry-run")
        self.assertEqual(conf.read_bytes(), orig)
        setup_cli()
        once = conf.read_bytes()
        self.assertIn(orig, once)
        self.assertIn("geminidock-win", tomllib.loads(once.decode("utf-8-sig"))["mcp_servers"])
        setup_cli()
        self.assertEqual(conf.read_bytes(), once)
        change = b'[profiles.extra] # user edit afterwards\r\nmode="QA"\r\n'
        conf.write_bytes(once + change)
        setup_cli("--remove")
        self.assertEqual(conf.read_bytes(), orig + change, "only the generated entry should be removed")

    def test_native_lookup_exact_project_and_current_account_only(self):
        loc = Path(self.env["LOCALAPPDATA"])
        conf = loc / "Google" / "Gemini" / "Config" / "account_config"
        conf.parent.mkdir(parents=True)
        mounts = loc / "Gemini" / "connected_folders.json"
        mounts.parent.mkdir(parents=True)
        a, b = self.tmp / "A" / "alpha", self.tmp / "B" / "alpha"
        private = a.with_name("alpha-private")
        for folder in (a, b, private):
            folder.mkdir(parents=True, exist_ok=True)
        mounts.write_text(json.dumps({"accounts": {
            "test-id-A": {"userAlias": "testA", "mounted": [str(a)]},
            "test-id-B": {"userAlias": "testB", "mounted": [str(b)]}}}), encoding="utf-8")
        def resolve(folder):
            r = self.invoke(CLI, "resolve-mount", "--json", "--dir", folder)
            return r, json.loads(r.stdout) if r.stdout.strip().startswith("{") else {}
        conf.write_text("testA", encoding="utf8")
        r, match = resolve(a)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(match.get("mount_dir"), str(a))
        for denied in (b, private):
            _, data = resolve(denied)
            self.assertFalse(data.get("mount_dir"), data)
        # Changing a requested alias must not switch accounts.
        self.env["GEMINIDOCK_USER_ALIAS"] = "testB"
        _, data = resolve(b)
        self.assertFalse(data.get("mount_dir"), data)
        self.assertNotIn(str(b), data.get("connected_folders") or [])
        del self.env["GEMINIDOCK_USER_ALIAS"]
        conf.unlink()
        _, data = resolve(a)
        self.assertFalse(data.get("mount_dir"), data)
        self.assertFalse(data.get("connected_folders"), data)

    def test_frozen_clock_real_processes_cross_project_status_storage(self):
        other = self.tmp / "B工具" / self.proj.name
        other.mkdir(parents=True)
        n = 32
        code = r"""
import json,sys
from pathlib import Path
from unittest.mock import patch
import geminidock as g
class Same(g.datetime.datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026,12,1,0,0,0,tzinfo=tz)
proj=Path(sys.argv[1])
g.ensure_state_dirs()
with patch.object(g.datetime,"datetime",Same):
    task_id,task_dir=g.create_task_dir(proj)
assert task_dir.parent == proj/".gemini-task"
g.save_json(g.TASKS_DIR/(task_id+".json"),{"task_id":task_id,"qa_marker":sys.argv[2],"dir":str(proj)})
print(json.dumps([task_id,sys.argv[2],str(proj)]))
"""
        def worker(i):
            p = [self.proj, other][i % 2]
            r = self.invoke("-c", code, p, i)
            self.assertEqual(r.returncode, 0, r.stderr)
            return json.loads(r.stdout)
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            rows = list(pool.map(worker, range(n)))
        self.assertEqual(len({row[0] for row in rows}), n, "cross-project ID collision")
        taskstore = self.tmp / "state" / "tasks"
        self.assertEqual(len(list(taskstore.glob("*.json"))), n)
        for tid, marker, project in rows:
            self.assertTrue((Path(project) / ".gemini-task" / tid).is_dir())
            record = json.loads((taskstore / (tid + ".json")).read_text(encoding="utf-8"))
            self.assertEqual((record["qa_marker"], record["dir"]), (marker, project))


if __name__ == "__main__":
    unittest.main()
