"""Synthetic fixtures only, including CLI subprocesses with isolated profiles."""
from __future__ import annotations
import codecs
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import gd_config as c
import install


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / "测试 & (!50%)"
        self.home.mkdir()
        self.prefix = self.home / "bin (中文)"
        self.env = mock.patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home),
            "CODEX_HOME": str(self.home / ".codex"), "CLAUDE_CONFIG_DIR": "",
            "XDG_STATE_HOME": str(self.home / "state"), "LOCALAPPDATA": str(self.home / "local"),
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def run_script(self, script, *args, ok=True):
        p = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / script), *map(str, args)],
                           env=os.environ.copy(), cwd=self.home, capture_output=True, encoding="utf8", timeout=15)
        self.assertEqual(p.returncode == 0, ok, (p.stdout, p.stderr))
        return p.stdout + p.stderr

    def setup(self, *args, ok=True):
        return self.run_script("scripts/setup_agent.py", *args, ok=ok)

    def put(self, agent, data):
        p = c.target(agent)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def backups(self):
        return sorted(c.Store().root.glob("*.snapshot"))

    def test_install_remove_default_does_not_read_host(self):
        p = self.put("codex", b"deliberately malformed")
        self.run_script("install.py", "--prefix", self.prefix)
        self.assertTrue((self.prefix / "geminidock.cmd").exists())
        self.assertEqual(p.read_bytes(), b"deliberately malformed")
        self.run_script("uninstall.py", "--prefix", self.prefix, "--all")
        self.assertFalse((self.prefix / "geminidock.cmd").exists())
        self.assertEqual(p.read_bytes(), b"deliberately malformed")

    def test_dry_run_no_config_no_state(self):
        self.run_script("install.py", "--prefix", self.prefix, "--agent", "codex", "--dry-run")
        self.assertEqual(list(self.home.iterdir()), [])
        self.setup("--list")
        self.assertEqual(list(self.home.iterdir()), [])

    def test_quoted_multiline_and_nested_toml_preserved(self):
        original = codecs.BOM_UTF8 + ('title = """不要删\r\n[mcp_servers.fake]\r\n"""\r\n'
             '[mcp_servers."other.name"] # keep; not an owned section\r\ncommand="py"\r\n'
             '[projects."a.b".meta] # trailing\r\nnote = "keep"').encode()
        p = self.put("codex", original)
        name = 'a.b 项目(1) "p"'
        self.setup("--agent", "codex", "--name", name)
        result = p.read_bytes()
        self.assertTrue(result.startswith(original))
        self.assertIn(name, c.load_doc(result, True)[0]["mcp_servers"])
        self.setup("--agent", "codex", "--name", name)
        self.assertEqual(p.read_bytes(), result)
        self.assertEqual(len(self.backups()), 1)
        self.setup("--agent", "codex", "--name", name, "--remove")
        self.assertEqual(p.read_bytes(), original)

    def test_no_final_newline_then_user_adds_section(self):
        original = b'[project] # keep\nx = 1'
        p = self.put("codex", original)
        self.setup("--agent", "codex")
        with p.open("ab") as f:
            f.write(b"[safe] # mine\ny = 2\n")
        self.setup("--agent", "codex", "--remove")
        self.assertEqual(p.read_bytes(), original + b"\n[safe] # mine\ny = 2\n")

    def test_unowned_legacy_or_foreign_same_name_preserved(self):
        for variant in ('[mcp_servers.geminidock-win]', '[mcp_servers."geminidock-win"] # hi',
                        '[ "mcp_servers" . "geminidock-win" ]'):
            original = (variant + '\ncommand="other"\n[projects.example] # do not delete\nx=12').encode()
            p = self.put("codex", original)
            self.setup("--agent", "codex", ok=False)
            self.setup("--agent", "codex", "--remove")
            self.assertEqual(p.read_bytes(), original)
            self.assertEqual(self.backups(), [])

    def test_identical_preexisting_not_claimed(self):
        obj = c.entry(sys.executable, ROOT / "mcp_server.py", True)
        p = self.put("codex", c.toml_block(c.DEFAULT, obj, "\n").encode())
        orig = p.read_bytes()
        self.setup("--agent", "codex")
        self.setup("--agent", "codex", "--remove")
        self.assertEqual(p.read_bytes(), orig)
        self.assertEqual(c.Store().read(), {})

    def test_abort_whole_install_on_invalid_second_target(self):
        orig = b'{"mcpServers": 100, "credential": "TEST_FAKE_DO_NOT_LOG"}'
        p = self.put("cursor", orig)
        log = self.run_script("install.py", "--prefix", self.prefix, "--agent", "codex", "--agent", "cursor", ok=False)
        self.assertNotIn("TEST_FAKE", log)
        self.assertEqual(p.read_bytes(), orig)
        self.assertFalse(c.target("codex").exists())
        self.assertFalse(self.prefix.exists())
        self.assertEqual(self.backups(), [])

    def test_json_formatting_bom_and_user_fields(self):
        orig = codecs.BOM_UTF8 + b'{\r\n "flag": true, "mcpServers": { "x" : {"env":{"X":"TEST_FAKE"}}  }\r\n}'
        p = self.put("cursor", orig)
        self.setup("--agent", "cursor")
        changed = p.read_bytes().replace(b'"flag": true', b'"flag": false')
        p.write_bytes(changed)
        self.setup("--agent", "cursor", "--remove")
        self.assertEqual(p.read_bytes(), orig.replace(b'"flag": true', b'"flag": false'))

    def test_user_modified_owned_section_will_not_overwrite(self):
        self.setup("--agent", "codex", "cursor")
        for agent in ("codex", "cursor"):
            p = c.target(agent)
            old = p.read_bytes()
            altered = old.replace(b"tool_timeout_sec = 3600", b"tool_timeout_sec = 3601") if agent == "codex" else old.replace(b'"command":', b'"command" : ')
            p.write_bytes(altered)
            self.setup("--agent", agent, "--remove", ok=False)
            self.setup("--agent", agent, "--repair", ok=False)
            self.assertEqual(p.read_bytes(), altered)

    def test_unsupported_or_invalid_files_kept(self):
        for agent, data in (("codex", b'invalid ?'), ("cursor", b'{"x":1,"x":2}'),
                            ("claude", b'["private"]'), ("antigravity", b"\xff")):
            p = self.put(agent, data)
            self.setup("--agent", agent, ok=False)
            self.assertEqual(p.read_bytes(), data)

    def test_manual_backup_restores_only_our_entry(self):
        p = self.put("codex", b"flag=true\n")
        self.setup("--agent", "codex", "--backup")
        ident = self.backups()[0].stem
        self.setup("--agent", "codex")
        p.write_bytes(p.read_bytes().replace(b"flag=true", b"flag=false"))
        self.setup("--restore", ident)
        self.assertEqual(p.read_bytes(), b"flag=false\n")

    def test_upgrade_and_restore_previous_managed_version(self):
        self.setup("--agent", "cursor", "--python", "/synthetic/old.exe")
        p = c.target("cursor")
        old_data = p.read_bytes()
        self.setup("--agent", "cursor", "--python", "/synthetic/new.exe")
        self.assertNotEqual(p.read_bytes(), old_data)
        self.setup("--restore", self.backups()[-1].stem)
        self.assertEqual(p.read_bytes(), old_data)

    def test_automatic_restore_refuses_overwritten_config(self):
        self.setup("--agent", "cursor")
        p = c.target("cursor")
        altered = b" " + p.read_bytes()
        p.write_bytes(altered)
        self.setup("--restore", self.backups()[0].stem, ok=False)
        self.assertEqual(p.read_bytes(), altered)

    def test_backup_permission_and_ids(self):
        self.setup("--agent", "claude")
        self.setup("--agent", "claude", "--backup")
        ids = self.backups()
        self.assertEqual(len(ids), 2)
        self.assertNotEqual(ids[0], ids[1])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(ids[0].stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(ids[0].parent.stat().st_mode), 0o700)
        self.setup("--restore", "../bad", ok=False)

    def test_injected_failure_rolls_back_every_written_target(self):
        orig = c.write_target
        fail = (self.prefix / "b").as_posix()
        with c.transaction() as plan:
            plan.wrapper(self.prefix / "a", b"a")
            plan.wrapper(self.prefix / "b", b"b")
            def fail_second(k, data, expected):
                if Path(k).as_posix() == fail and data is not None:
                    raise OSError("synthetic")
                return orig(k, data, expected)
            with mock.patch.object(c, "write_target", side_effect=fail_second), self.assertRaises(OSError):
                plan.execute("test")
        self.assertFalse((self.prefix / "a").exists())
        self.assertFalse((self.prefix / "b").exists())
        self.assertEqual(c.Store().read(), {})
        self.assertFalse(c.Store().pending.exists())

    def test_crash_journal_resume_preserves_external_edits(self):
        with c.transaction() as plan:
            key = str(self.home / "interrupted.txt")
            plan.add(key, None, b"new")
            ident = plan.store.save("test", plan.changes, plan.before, plan.after)
            c.replace_file(plan.store.pending, ident.encode(), None)
            c.write_target(key, b"new", None)
        Path(key).write_bytes(b"external")
        self.setup("--recover", ok=False)
        self.assertEqual(Path(key).read_bytes(), b"external")
        Path(key).write_bytes(b"new")  # revert only synthetic external edit
        self.setup("--recover")
        self.assertFalse(Path(key).exists())

    def test_compare_before_write_and_edited_wrapper(self):
        with c.transaction() as plan:
            target = self.home / "compare"
            plan.wrapper(target, b"ours")
            target.write_bytes(b"racer")
            with self.assertRaises(c.Conflict):
                plan.execute("raced")
            self.assertEqual(target.read_bytes(), b"racer")
        self.run_script("install.py", "--prefix", self.prefix)
        w = self.prefix / "geminidock.cmd"
        w.write_bytes(b"custom edits")
        self.run_script("install.py", "--prefix", self.prefix, ok=False)
        self.run_script("uninstall.py", "--prefix", self.prefix, ok=False)
        self.assertEqual(w.read_bytes(), b"custom edits")

    def test_uninstall_all_cannot_remove_other_runtime(self):
        other = self.home / "different-app"
        with mock.patch.object(c, "ROOT", other):
            with c.transaction() as plan:
                plan.host("codex", sys.executable)
                plan.execute("other-install")
        old = c.target("codex").read_bytes()
        self.setup("--agent", "codex", ok=False)
        self.setup("--agent", "codex", "--remove", ok=False)
        self.run_script("install.py", "--prefix", self.prefix, "--agent", "cursor")
        self.run_script("uninstall.py", "--prefix", self.prefix, "--all")
        self.assertEqual(c.target("codex").read_bytes(), old)
        self.assertFalse(c.target("cursor").exists())
        self.assertEqual(c.Store().read()["host:codex:geminidock-win"]["owner"], str(other))

    def test_user_path_plan_never_claims_preexisting_preserves_type_and_spacing(self):
        target = r"C:\工具 (v1)\bin"
        old = c.encoded([1, "C:\\one;;C:\\two;"])
        new, rec = c.path_edit(old, target, None)
        self.assertEqual(json.loads(new), [1, json.loads(old)[1] + ";" + target])
        self.assertEqual(c.path_edit(new, target, rec), (new, rec))
        self.assertEqual(c.path_edit(new, target, rec, True), (old, None))
        other = c.encoded([2, target.upper()])
        self.assertEqual(c.path_edit(other, target, None), (other, None))
        self.assertEqual(c.path_edit(other, target, None, True), (other, None))
        one, rec = c.path_edit(None, target, None)
        self.assertEqual(c.path_edit(one, target, rec, True), (None, None))
        edited = c.encoded([2, r"C:\before;" + target + r";C:\after"])
        self.assertEqual(json.loads(c.path_edit(edited, target, rec, True)[0]), [2, r"C:\before;C:\after"])
        with self.assertRaises(c.Conflict):
            c.path_edit(c.encoded([2, target + ";" + target]), target, rec, True)
        with self.assertRaises(c.Conflict):
            c.path_edit(None, r"C:\bad;unsafe", None)

    def test_manual_snapshot_refuses_modified_managed_target(self):
        self.setup("--agent", "cursor")
        p = c.target("cursor")
        p.write_bytes(p.read_bytes().replace(b'"command":', b'"command" : '))
        self.setup("--agent", "cursor", "--backup", ok=False)
        self.assertEqual(len(self.backups()), 1)

    def test_wrapper_encoding_and_argv(self):
        from pathlib import PureWindowsPath as W
        base = W(r"C:\测试 (A&B)! 50%\🌙")
        files = install.wrapper_files(base/"app/runtime/python.exe",base/"app/geminidock.py",base/"bin")
        self.assertEqual(set(files), set(install.NAMES))
        text = files[install.NAMES[0]].decode("ascii")
        self.assertIn(r'"%~dp0..\app\runtime\python.exe" -B -X utf8 "%~dp0..\app\geminidock.py" %*', text)
        self.assertNotIn("chcp", text.lower())
        self.assertIn("DisableDelayedExpansion", text)
        self.assertIn("exit /b %errorlevel%", text)
        self.assertNotIn("call ", text.lower())
        with self.assertRaises(c.Conflict):
            install.wrapper_files('x"oops', base/"app/geminidock.py", base/"bin")

    @unittest.skipUnless(os.name == "nt", "Windows cmd.exe required: real argument/Unicode transport")
    def test_windows_cmd_unicode_subprocess(self):
        # Supply Unicode and literal percent signs through the native environment
        # (not a Unicode batch driver or CALL), isolating the generated launcher.
        script = self.home / "probe.py"
        script.write_text("import sys,json;print(json.dumps(sys.argv[1:]));sys.exit(29)", encoding="utf8")
        for name, body in install.wrapper_files(sys.executable, script, self.home).items():
            (self.home/name).write_bytes(body)
        argv = ["中文 🌙", "x & y", "(hi)!", "A%VALUE%Z", "二 words"]
        env = dict(os.environ, **{f"GD_T{i}":v for i,v in enumerate(argv)})
        command = 'geminidock.cmd ' + ' '.join(f'"%GD_T{i}%"' for i in range(len(argv)))
        res = subprocess.run(f'cmd.exe /d /v:off /c {command}', executable=os.environ["COMSPEC"],
                             cwd=self.home, env=env, capture_output=True, timeout=20)
        self.assertEqual(res.returncode, 29, res.stderr)
        self.assertEqual(json.loads(res.stdout), argv)

    @unittest.skipIf(os.name == "nt", "Windows junctions require separate native QA")
    def test_symlink_refused_without_reading_destination(self):
        p = c.target("codex")
        p.parent.mkdir(parents=True)
        alt = self.home / "unrelated"
        alt.write_bytes(b"DO_NOT_TOUCH")
        p.symlink_to(alt)
        self.setup("--agent", "codex", ok=False)
        self.assertEqual(alt.read_bytes(), b"DO_NOT_TOUCH")


if __name__ == "__main__":
    unittest.main()
