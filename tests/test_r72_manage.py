"""0.7.2 local registration, no-cache and wrapper regression tests, synthetic homes only."""
from __future__ import annotations

import base64
import contextlib
import io
import json
import os
from pathlib import Path, PureWindowsPath as W
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import gd_config as c
import gd_manage
import install


class Registrations(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.base = Path(t.name) / "synthetic"
        self.base.mkdir()
        self.enter = patch.dict(os.environ, dict(HOME=str(self.base), USERPROFILE=str(self.base),
            LOCALAPPDATA=str(self.base/"local"), CODEX_HOME=str(self.base/"codex"),
            XDG_STATE_HOME=str(self.base/"state"), CLAUDE_CONFIG_DIR=""))
        self.enter.start()
        self.addCleanup(self.enter.stop)

    def register(self, agent="codex", name=c.DEFAULT):
        with c.transaction() as plan:
            plan.host(agent, sys.executable, name=name)
            plan.execute("synthetic-register")

    def result(self, agent="codex"):
        return c.registration_statuses(c.Store().read(), [agent])

    def assert_status(self, val, agent="codex"):
        self.assertEqual(self.result(agent), [(agent,val)])

    def test_toml_json_commands_args_and_format_ownership(self):
        for agent in ("codex","cursor"):
            self.register(agent)
            self.assert_status("PASS", agent)
            f=c.target(agent); original=f.read_bytes()
            actual=c.load_doc(original,agent=="codex")[0]["mcp_servers" if agent=="codex" else "mcpServers"][c.DEFAULT]
            self.assertEqual(actual["args"], ["-B", str(ROOT/"mcp_server.py")])
            for a,b in ((b"command",b"changed_command"), (b"-B", b"-E"),
                        (b"command =",b"command  =") if agent=="codex" else (b'"command":',b'"command" :')):
                changed=original.replace(a,b); self.assertNotEqual(original,changed)
                f.write_bytes(changed); self.assert_status("MISMATCH", agent)
                self.assertEqual(f.read_bytes(),changed)
            f.write_bytes(b"" if agent=="codex" else b'{"mcpServers":{}}')
            self.assert_status("MISSING",agent)
            f.unlink(); self.assert_status("MISSING",agent)

    def test_never_read_unselected_foreign_or_redirected_path(self):
        self.register("cursor"); self.register("codex")
        records=c.Store().read()
        records["host:claude:private"]={"owner":"another installation","path":str(self.base/"unrelated")}
        with patch.object(c,"filebytes",wraps=c.filebytes) as reads:
            self.assertEqual(c.registration_statuses(records,["codex","claude"]),[("codex","PASS")])
            self.assertEqual([str(args.args[0]) for args in reads.call_args_list],[str(c.target("codex"))])
        records["host:codex:"+c.DEFAULT]["path"]=str(self.base/"invalid-private-path")
        with patch.object(c,"filebytes",side_effect=AssertionError("read forbidden")):
            self.assertEqual(c.registration_statuses(records,["codex"]),[("codex","MISMATCH")])
            self.assertEqual(c.registration_statuses({},None),[])

    def test_doctor_missing_stays_readonly_and_separate_from_handshake(self):
        secret = "SYNTHETIC_PRIVATE_DATA_NOT_OUTPUT"
        self.register("codex",name=secret)
        cfg=c.target("codex"); cfg.write_text('private_value="' + secret + '"\n')
        original=c.Store().ledger.read_bytes()
        out=io.StringIO()
        with contextlib.redirect_stdout(out):
            rc=gd_manage.doctor(["--json","--agent","codex"])
        rows={r["item"]:r["status"] for r in json.loads(out.getvalue())}
        self.assertEqual(rc,1)
        self.assertEqual(rows["宿主 MCP 配置"],"MISSING")
        self.assertEqual(rows["MCP 握手"],"PASS")
        self.assertEqual(rows["宿主实际连接"],"UNVERIFIED")
        self.assertNotIn(secret,out.getvalue())
        self.assertNotIn(str(self.base),out.getvalue())
        self.assertEqual(c.Store().ledger.read_bytes(), original)

    def test_malformed_duplicate_config_is_not_pass(self):
        self.register("cursor"); f=c.target("cursor")
        for content in (b'{"private":"private",}',b'{"mcpServers": {}, "mcpServers": {}}',b'[]'):
            f.write_bytes(content); self.assert_status("UNVERIFIED", "cursor")
            self.assertEqual(f.read_bytes(),content)
        out=io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(gd_manage.doctor(["--json","--agent","cursor"]),1)
        self.assertNotIn(str(self.base),out.getvalue())
        self.assertEqual(next(row["status"] for row in json.loads(out.getvalue())
                              if row["item"]=="宿主 MCP 配置"),"UNVERIFIED")

    def test_legacy_record_repair_is_explicit_and_preserves_backups(self):
        def old(python, server, toml):
            return {"command":str(python),"args":[str(server)],"env":{"PYTHONIOENCODING":"utf-8"}}
        with patch.object(c,"entry",old):
            self.register("cursor")
        f=c.target("cursor"); original=f.read_bytes()
        self.assert_status("MISMATCH","cursor")
        self.assertEqual(f.read_bytes(),original)
        r=subprocess.run([sys.executable,"-B",str(ROOT/"scripts/setup_agent.py"),
                          "--repair","--agent","cursor"],env=os.environ.copy(),capture_output=True,timeout=10)
        self.assertEqual(r.returncode,0,r.stderr)
        self.assert_status("PASS","cursor")
        self.assertEqual(len(list(c.Store().root.glob("*.snapshot"))),2)
        # User change puts it beyond the authority of explicit repair thereafter.
        f.write_bytes(f.read_bytes().replace(b'-B',b'-E')); changed=f.read_bytes()
        r=subprocess.run([sys.executable,"-B",str(ROOT/"scripts/setup_agent.py"),
                          "--repair","--agent","cursor"],env=os.environ.copy(),capture_output=True,timeout=10)
        self.assertNotEqual(r.returncode,0)
        self.assertEqual(f.read_bytes(),changed)
        self.assertEqual(len(list(c.Store().root.glob("*.snapshot"))),2)

    def test_direct_management_entrypoints_do_not_write_in_app_tree(self):
        app=self.base/"app"; scripts=app/"scripts"; scripts.mkdir(parents=True)
        for p in ROOT.glob("*.py"): shutil.copy2(p,app/p.name)
        for p in ("setup_agent.py","doctor.py"): shutil.copy2(ROOT/"scripts"/p,scripts/p)
        env=dict(os.environ);env.pop("PYTHONDONTWRITEBYTECODE",None);env.pop("PYTHONPYCACHEPREFIX",None)
        env["GEMINIDOCK_STATE_DIR"]=str(self.base/"app-state")
        for rel,args in (("install.py",["--dry-run"]),("uninstall.py",["--dry-run"]),
                         ("scripts/setup_agent.py",["--list"]),("scripts/doctor.py",["--json"])):
            r=subprocess.run([sys.executable,str(app/rel),*args],env=env,capture_output=True,timeout=20)
            self.assertEqual(r.returncode,0,(rel,r.stderr))
            self.assertEqual(list(app.rglob("*.pyc")),[],rel)
        (app/"gd_account.py").rename(app/"missing.synthetic")
        r=subprocess.run([sys.executable,str(scripts/"doctor.py"),"--json"],env=env,capture_output=True,timeout=20)
        self.assertEqual(r.returncode,1)
        self.assertIn(b"gd_account.py",r.stdout)

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell 5.1 and cmd.exe required")
    def test_windows_custom_unicode_sidecar_argv_exit(self):
        # Deliberately force the custom-source fallback using an unrelated
        # Unicode CLI directory. Never alter PowerShell's execution policy.
        launches=self.base/"启动器 50%"; launches.mkdir()
        custom=self.base/"脚本 🌙"; custom.mkdir()
        script=custom/"check.py"
        script.write_text("import sys,json;print(json.dumps(sys.argv[1:]));raise SystemExit(37)",encoding="utf8")
        files=install.wrapper_files(sys.executable,script,launches)
        self.assertIn(install.SIDECAR,files)
        for name, content in files.items():
            (launches/name).write_bytes(content)
        ps=Path(os.environ["SystemRoot"])/"System32/WindowsPowerShell/v1.0/powershell.exe"
        if not ps.is_file():
            self.skipTest("Windows PowerShell unavailable; custom fallback not verified")
        policy=subprocess.run([str(ps),"-NoProfile","-NonInteractive","-Command","Get-ExecutionPolicy"],
                              capture_output=True,timeout=15)
        self.assertEqual(policy.returncode,0,policy.stderr)
        if policy.stdout.strip().lower() in (b"restricted",b"allsigned"):
            self.skipTest("Machine policy disallows unsigned local scripts; no bypass")
        argv=["中文 🌙", "x & y", "(hi)!", "x%VALUE%z", ""]
        env=dict(os.environ,**{f"GD_SIDE{i}":v for i,v in enumerate(argv)})
        command='geminidock.cmd '+' '.join(f'"%GD_SIDE{i}%"' if v else '""' for i,v in enumerate(argv))
        run=subprocess.run(f'cmd.exe /d /v:off /c {command}',executable=os.environ["COMSPEC"],
                           cwd=launches,env=env,capture_output=True,timeout=20)
        self.assertEqual(run.returncode,37,run.stderr)
        self.assertEqual(json.loads(run.stdout),argv)

    def test_odd_paths_fallback_and_ledger_protection(self):
        python=W(r"F:\测试 %X%!\python.exe"); cli=W(r"E:\🌙 x\geminidock.py")
        paths=install.wrapper_files(python,cli,W(r"C:\different\bin"))
        ps=paths[install.SIDECAR].decode("ascii")
        for s in (python,cli):
            self.assertIn(base64.b64encode(str(s).encode()).decode(),ps)
        wrapper=paths[install.NAMES[0]].decode("ascii")
        self.assertIn(r'-File "%~dp0gd-launch.ps1" %*',wrapper)
        self.assertNotIn("chcp",wrapper.lower());self.assertNotIn("executionpolicy",wrapper.lower())
        self.assertIn("$child.ExitCode",ps); self.assertIn("'-B'",ps)
        p=self.base/install.SIDECAR
        with c.transaction() as plan:
            plan.wrapper(p,paths[install.SIDECAR]); plan.execute("synthetic-helper")
        p.write_bytes(b"user stuff")
        with c.transaction() as plan, self.assertRaises(c.Conflict):
            plan.wrapper(p,None)
        self.assertEqual(p.read_bytes(),b"user stuff")


if __name__ == "__main__":
    unittest.main()
