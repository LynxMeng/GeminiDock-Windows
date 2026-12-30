"""Offline CLI orchestration. Only adapters are synthetic; disk, locking, and processes are real."""
from __future__ import annotations

import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "geminidock.py"

# Always run in a fresh interpreter so passing the previous task cannot depend on global objects.
ADAPTER = r"""
from pathlib import Path
from types import SimpleNamespace
import sys, os, json, types
import geminidock as g
from gd_web import ConvNotFound, SendFailed
scratch=Path(os.environ['HOME'])
events=scratch/'events.jsonl'
def emit(name, value=''):
    with events.open('a',encoding='utf-8') as f: f.write(json.dumps([name,value])+'\n')
def current(): return (scratch/'account').read_text().strip()
def mount(project, *, expected_binding):
    assert expected_binding == current()
    return {'mount_dir': (scratch/'mount').read_text().strip()}
def before(cb):
    if (scratch/'swap').exists(): (scratch/'account').write_text('other')
    cb()
class Native:
    def __init__(self, **kw): pass
    def connect(self, **kw): emit('connect')
    def new_chat(self, **kw): emit('new')
    def enter_chat_mode(self): emit('chat')
    def setup_task_chat(self, where, *, expected_binding):
        assert expected_binding == current()
        emit('mount', where)
    def ask_task(self, prompt, result_path, *, before_send, on_sent, **kw):
        before(before_send)
        emit('sent',prompt)
        on_sent({})
        result_path.write_text('合成任务结果\n\nDONE\n',encoding='utf-8')
        return {'text':'合成任务结果','already_written':True}
    def ask(self,prompt,*,before_send,on_sent, **kw):
        before(before_send); emit('sent',prompt); on_sent({})
        return {'text':'合成回答'}
    def verify_fingerprint(self, proof, **kw): emit('fingerprint',proof)
sys.modules['gd_native']=SimpleNamespace(active_account_key=current,resolve_mount=mount,
                                         NativeGemini=Native,native_available=lambda: True)
class FakeWeb:
    def __init__(self): self.cdp=SimpleNamespace(close=lambda: None)
    def account_binding(self): return current()
    def open_new_chat(self,*a,**k): emit('web-new')
    def open_existing_conversation(self,*a,**k): emit('web-marker',a[0])
    def open_conversation(self,*a,**k): emit('web-existing',a[1])
    def state(self): return {}
    def ask(self,prompt,*,before_send,on_sent,**kw):
        before(before_send); emit('sent',prompt); on_sent({'convId':'webtest'})
        return {'text':'合成网页回复','conv_id':'webtest'}
w=FakeWeb();g.open_web=lambda *a:(w.cdp,w,False)
sys.exit(g.main(sys.argv[1:]))
"""


class CoreTest(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.home = Path(td.name).resolve()
        self.a = self.home / "A" / "项目 (同名)"
        self.b = self.home / "B" / self.a.name
        self.a.mkdir(parents=True)
        self.b.mkdir(parents=True)
        self.brief = self.home / "任务书.md"
        self.brief.write_text("纯合成任务", encoding="utf-8")
        (self.home / "mount").write_text(str(self.a), encoding="utf-8")
        (self.home / "account").write_text("registry-key-a")
        self.state = self.home / "state"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("GEMINI", "GEMINIDOCK"))}
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home), LOCALAPPDATA=str(self.home),
                        GEMINIDOCK_STATE_DIR=str(self.state), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")

    def cmd(self, *args, mode="native", project=None, env=None, backend_stub=True):
        return subprocess.run([sys.executable, "-B", *(["-c", ADAPTER] if backend_stub else [str(CLI)]),
                               "--backend", mode, "--dir", str(project or self.a),
                               "--brief", str(self.brief), *map(str, args)],
                              env=env or self.env, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=25)

    def get(self, r):
        self.assertEqual(r.returncode, 0, r.stderr)
        path = Path(r.stdout.strip().splitlines()[-1])
        self.assertEqual(path.name, "result.md")
        return json.loads((self.state / "tasks" / (path.parent.name + ".json")).read_text(encoding="utf-8"))

    def events(self, key="sent"):
        path = self.home / "events.jsonl"
        return [v for k, v in map(json.loads, path.read_text(encoding="utf-8").splitlines()) if k == key] if path.is_file() else []

    def test_native_restart_actual_id_origin_artifact_and_request(self):
        env = self.env | {"GEMINIDOCK_REQUEST_ID": uuid.uuid4().hex}
        one = self.get(self.cmd("--native-mode", "task", env=env))
        self.assertEqual(one["task_id"], "mcp-" + env["GEMINIDOCK_REQUEST_ID"])
        self.assertEqual(one["request_id"], env["GEMINIDOCK_REQUEST_ID"])
        self.assertEqual(one["conv_id"], "app-" + one["task_id"])
        two = self.get(self.cmd("--conv-id", one["conv_id"]))
        self.assertNotEqual(one["conv_id"], two["conv_id"])
        self.assertEqual(two["conv_id"], "app-" + two["task_id"])
        self.assertEqual(two["parent_conv_id"], one["conv_id"])
        self.assertIn(".gemini-task/" + one["task_id"] + "/result.md", self.events()[-1])
        self.assertNotEqual(self.cmd("--native-mode", "task", env=env).returncode, 0)
        self.assertEqual(len(self.events()), 2)

    def test_cross_project_account_mode_and_missing_origin_never_send(self):
        one = self.get(self.cmd("--native-mode", "task"))
        cid = one["conv_id"]
        for args, project, mode in [
            (["--conv-id", cid], self.b, "native"),
            (["--conv-id", cid], self.a, "web"),
            (["--conv-id", "app-unknown"], self.a, "native"),
            (["--conv-id", "../" + cid], self.a, "native"),
            (["--conv-id", cid, "--native-mode", "chat"], self.a, "native"),
        ]:
            with self.subTest(args=args, project=project, mode=mode):
                self.assertEqual(self.cmd(*args, project=project, mode=mode).returncode, 13)
        (self.home / "mount").write_text("")
        self.assertEqual(self.cmd("--conv-id", cid).returncode, 13)
        (self.home / "mount").write_text(str(self.a), encoding="utf-8")
        (self.home / "account").write_text("registry-key-b")
        self.assertEqual(self.cmd("--conv-id", cid).returncode, 13)
        self.assertEqual(len(self.events()), 1)

    def test_legacy_status_readable_but_no_unbound_authorization(self):
        (self.state / "tasks").mkdir(parents=True)
        old = {"task_id": "20260101-123456", "conv_id": "app-20260101-123456",
               "dir": str(self.a), "status": "completed", "exit_code": 0}
        (self.state / "tasks" / (old["task_id"] + ".json")).write_text(json.dumps(old))
        r = subprocess.run([sys.executable, str(CLI), "status", "--json"], cwd=ROOT,
                           env=self.env, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(json.loads(r.stdout)["recent"], [old])
        self.assertEqual(self.cmd("--conv-id", old["conv_id"]).returncode, 13)
        self.assertFalse(self.events())

    def test_missing_or_modified_result_and_linked_task_root(self):
        one = self.get(self.cmd("--native-mode", "task"))
        prev = Path(one["result_path"])
        prev.write_text("other result\nDONE\n")
        self.assertEqual(self.cmd("--conv-id", one["conv_id"]).returncode, 13)
        prev.unlink()
        self.assertEqual(self.cmd("--conv-id", one["conv_id"]).returncode, 13)
        self.assertEqual(len(self.events()), 1)
        try:
            (self.b / ".gemini-task").symlink_to(self.a / ".gemini-task", target_is_directory=True)
        except OSError as exc:
            self.skipTest("local OS did not permit creating directory symlinks: " + str(exc))
        self.assertNotEqual(self.cmd("--native-mode", "chat", project=self.b).returncode, 0)

    def test_missing_or_unsupported_attachments_early_exit(self):
        att = self.home / "资料;真实文件名(＋).txt"
        att.write_text("synthetic")
        self.assertEqual(self.cmd("--attach", att, backend_stub=False).returncode, 2)
        self.assertEqual(self.cmd("--attach", self.home / "absent", mode="web", backend_stub=False).returncode, 2)
        self.assertFalse((self.a / ".gemini-task").exists())

    def test_explicit_unknown_backend_and_wrong_origin_refuse_without_opening(self):
        for r in (self.cmd(mode="wbe", backend_stub=False),
                  self.cmd(mode="web", env=self.env | {"GEMINIDOCK_BASE_URL":"http://127.0.0.1:9876"}, backend_stub=False),
                  self.cmd("--native-mode", "task", mode="web", backend_stub=False)):
            self.assertEqual(r.returncode, 2, r.stderr)
        self.assertFalse((self.a / ".gemini-task").exists())

    def test_web_account_profile_binding_after_restart_and_absence(self):
        one = self.get(self.cmd(mode="web"))
        self.assertEqual(self.get(self.cmd("--conv-id", one["conv_id"], mode="web"))["parent_conv_id"], "webtest")
        env = self.env | {"GEMINIDOCK_PROFILE_DIR": str(self.home / "other-profile")}
        self.assertEqual(self.cmd("--conv-id", "webtest", mode="web", env=env).returncode, 13)
        for key in ("other", ""):
            (self.home / "account").write_text(key)
            self.assertEqual(self.cmd("--conv-id", "webtest", mode="web").returncode, 13)
        self.assertEqual(len(self.events()), 2)

    def test_check_again_at_last_send_boundary(self):
        one = self.get(self.cmd())
        (self.home / "swap").touch()
        self.assertEqual(self.cmd("--conv-id", one["conv_id"]).returncode, 13)
        self.assertEqual(len(self.events()), 1)

    def test_concurrent_processes_project_status_and_recovery_after_app_crash(self):
        script = ("from pathlib import Path; import geminidock as g,sys,os; "
                  "tid,p=g.create_task_dir(Path(sys.argv[1])); "
                  "g.save_json(g.TASKS_DIR/(tid+'.json'),dict(task_id=tid,dir=str(p.parent.parent))); print(tid)")
        def run(i):
            project = self.a if i % 2 == 0 else self.b
            child = subprocess.run([sys.executable, "-B", "-c", script, str(project)],
                                   env=self.env, cwd=ROOT, capture_output=True, text=True, check=True)
            return child.stdout.strip(), project
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(run, range(18)))
        self.assertEqual(len({tid for tid, p in results}), 18)
        for tid, project in results:
            self.assertEqual(json.loads((self.state / "tasks" / (tid + ".json")).read_text(encoding="utf-8"))["dir"], str(project))
        crash = subprocess.run([sys.executable, "-B", "-c",
            "import os, geminidock as g\nwith g.dispatch_lock('crash', 1): os._exit(7)"],env=self.env,cwd=ROOT)
        self.assertEqual(crash.returncode, 7)
        self.get(self.cmd())
        self.assertFalse((self.state / "dispatch.lock").exists())

if __name__ == "__main__":
    unittest.main()
