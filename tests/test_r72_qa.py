"""Independent 0.7.2 regression checks on synthetic data. No account, browser, or real host."""
import contextlib
import io
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1]


def _isolated(check):
    with tempfile.TemporaryDirectory(prefix="gd-r72-qa-") as td:
        temp = Path(td).resolve()
        project = temp / "资料 QA (local)"
        project.mkdir()
        env = {k: v for k, v in os.environ.items() if k in
               {"PATH", "SYSTEMROOT", "SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "LANG", "LC_ALL"}}
        env.update(HOME=td, USERPROFILE=td, TEMP=td, TMP=td, TMPDIR=td,
                   APPDATA=str(temp / "roaming"), LOCALAPPDATA=td,
                   CODEX_HOME=str(temp / "codex"), XDG_CONFIG_HOME=str(temp / "config"),
                   GEMINIDOCK_STATE_DIR=str(temp / "state"), GEMINIDOCK_PROFILE_DIR=str(temp / "profile"))
        r = subprocess.run([sys.executable, "-B", "-X", "utf8", str(Path(__file__).resolve()),
                            "--synthetic", check, str(project)], stdin=subprocess.DEVNULL,
                           capture_output=True, encoding="utf8", timeout=25, cwd=SOURCE, env=env)
        if r.returncode != 0:
            raise AssertionError(f"{check}: exit {r.returncode}\n{r.stdout}\n{r.stderr}")


def _scenario(check, project):
    sys.path.insert(0, str(SOURCE))
    import geminidock as g
    import gd_native as n
    import gd_web as w
    import mcp_server as m
    import gd_manage as mg
    import install
    brief = project / "brief.md"
    brief.write_text("QA_SYNTHETIC_BRIEF_07", encoding="utf8")
    args = ["--dir", str(project), "--brief", str(brief)]

    def gd(extra, include_args=True):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = g.main((args if include_args else []) + extra)
        return rc, out.getvalue(), err.getvalue()

    def call_payload(res):
        text = res["content"][0]["text"]
        try:
            return json.loads(text)
        except (ValueError, TypeError):
            return {"error": text}

    def body_record():
        with patch.object(g, "_run_web", return_value={"text": "FIRST_SYNTHETIC", "conv_id": "qa-first"}) as web:
            rc, _, err = gd(["--backend", "web"])
            assert rc == 0 and web.call_count == 1, (rc, err)
        return json.loads(next(g.TASKS_DIR.glob("*.json")).read_bytes())

    # Fail hard instead of falling through to either transport. Only a specific stub may replace this guard.
    with patch.object(g, "open_web", side_effect=AssertionError("browser unexpectedly opened")), \
         patch.object(n, "native_installed", return_value=False), \
         patch.object(g, "_run_native", side_effect=AssertionError("native dispatch attempted")):
        if check == "route":
            with patch.object(g, "_run_web", side_effect=AssertionError("web dispatch attempted")) as web:
                for mode in ("task", "chat"):
                    for flags, env_mode in ((["--native-mode", mode], ""),
                                            ([], mode), (["--backend", "web"], mode)):
                        with patch.dict(os.environ, {"GEMINIDOCK_NATIVE_MODE": env_mode}):
                            rc, _, _ = gd(flags)
                        assert rc != 0 and not web.called, (mode, flags, rc, web.call_count)
            assert not (project / ".gemini-task").exists()
        elif check == "mcp-route":
            # Real stdio parent and normal CLI admission in a real worker process.
            # Both provider functions are stubs; no regression can transmit even this synthetic prompt.
            wrapper = project / "guarded_worker.py"
            invoked = project / "transport-called"
            wrapper.write_text("import sys, pathlib\nfrom unittest.mock import patch\n"
                + f"sys.path.insert(0,{str(SOURCE)!r})\n"
                + "import geminidock as g, gd_native as n\n"
                + f"flag=pathlib.Path({str(invoked)!r})\n"
                + "def stop(*a,**kw): flag.write_text('called'); raise AssertionError('no transport allowed')\n"
                + "with patch.object(n,'native_installed',return_value=False), "
                + "patch.object(g,'_run_web',side_effect=stop), patch.object(g,'_run_native',side_effect=stop):\n"
                + " sys.exit(g.main(sys.argv[1:]))\n", encoding="utf8")
            args = {"dir": str(project), "brief_text": "QA synthetic task only"}
            request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "dispatch", "arguments": args}}
            child = subprocess.run([sys.executable, "-B", "-X", "utf8", str(SOURCE/"mcp_server.py")],
                                   input=json.dumps(request)+"\n", capture_output=True, encoding="utf8",
                                   timeout=8, env=dict(os.environ, GEMINIDOCK_NATIVE_MODE="task",
                                                       GEMINIDOCK_BIN=str(wrapper)))
            assert child.returncode == 0, child.stderr
            response = json.loads(child.stdout)["result"]
            data = call_payload(response)
            assert response.get("isError") is True and not invoked.exists(), data
            assert data.get("exit_code") == 2, data
            assert not (project / ".gemini-task").exists()
        elif check == "followup":
            meta = body_record()
            assert not w.GeminiWeb.account_binding(None)
            with patch.object(g, "_run_web", side_effect=AssertionError("web followup dispatched")) as web:
                rc, _, err = gd(["--backend", "web", "--conv-id", meta["conv_id"]])
                assert rc == 13 and not web.called, (rc, err)
                assert ("网页" in err or "web" in err.lower()) and ("账号" in err or "account" in err.lower()), err
        elif check == "digest":
            meta = body_record()
            tid = meta["task_id"]
            path = Path(meta["result_path"])
            record = g.TASKS_DIR / (tid + ".json")
            assert "FIRST_SYNTHETIC" in call_payload(m._run_status(task_id=tid)).get("result", "")
            # Only the last byte differs outside the reply cap. A prefix-only check cannot detect this.
            original = (b"QA_UNVERIFIED_RESULT" * 20000) + b"0"
            valid = dict(meta, result_sha256=hashlib.sha256(original).hexdigest())
            path.write_bytes(original)
            g.save_json(record, valid)
            positive = call_payload(m._run_status(task_id=tid))
            assert positive.get("result_truncated") and positive["result"].startswith("QA_UNVERIFIED_RESULT")
            path.write_bytes(original[:-1] + b"1")
            for label in ("changed", "missing-hash", "missing-file"):
                if label == "missing-hash":
                    path.write_bytes(b"QA_UNVERIFIED_RESULT")
                    g.save_json(record, {k: v for k, v in meta.items() if k != "result_sha256"})
                if label == "missing-file":
                    g.save_json(record, meta)
                    path.unlink()
                res = m._run_status(task_id=tid)
                got = call_payload(res)
                assert not got.get("result") and "QA_UNVERIFIED_RESULT" not in str(res), (label, str(res)[:400])
                assert res.get("isError") or got.get("error") or got.get("result_status") or got.get("result_integrity"), (label, got)
        elif check == "poll":
            meta = body_record()
            record = g.TASKS_DIR / (meta["task_id"] + ".json")
            completed = record.read_bytes()
            g.save_json(record, dict(meta, status="running", exit_code=None))
            def finish(_pid):
                record.write_bytes(completed)  # only the simulated worker writes
                return False
            with patch.object(g, "pid_alive", side_effect=finish):
                rc, out, _ = gd(["status", "--json"], include_args=False)
            assert rc == 0 and json.loads(out)["recent"][0]["status"] == "completed", out
            assert record.read_bytes() == completed, "poll altered the finished record"
        elif check == "ambiguous":
            req = "d" * 32
            with patch.dict(os.environ, {"GEMINIDOCK_REQUEST_ID": req}), \
                 patch.object(g, "_run_web", side_effect=w.MaybeSent("synthetic click uncertain")) as web:
                rc, _, _ = gd(["--backend", "web"])
            assert rc == 14 and web.call_count == 1
            assert call_payload(m._run_status(task_id="mcp-" + req)).get("maybe_sent") is True
        elif check == "native":
            marker = "任务 ID：qa071"
            for assistant, user in (("Gemini said", "You said"), ("Gemini 说", "你说")):
                first = user + "\n" + marker + "\n" + assistant + "\nFIRST"
                assert n._reply_after_marker(first, marker) == (True, "FIRST"), first
                got = n._reply_after_marker(first + "\n" + user + "\nNEXT\n" + assistant + "\nSECOND", marker)
                assert got in ((True, "FIRST"), (False, "")), got
            base = Path(os.environ["LOCALAPPDATA"]) / "Google" / "Gemini"
            for name in ("app-1.9", "app-1.10", "app-1.2"):
                (base / name).mkdir(parents=True)
                (base / name / "Gemini.exe").touch()
            assert n.app_exe().parent.name == "app-1.10", n.app_exe()
        elif check == "doctor":
            with contextlib.redirect_stdout(io.StringIO()):
                assert install.main(["--prefix", str(project / "bin"), "--agent", "codex"]) == 0
            conf = Path(os.environ["CODEX_HOME"]) / "config.toml"
            untouched = b"# Synthetic, no current registration\n"
            conf.write_bytes(untouched)
            with contextlib.redirect_stdout(io.StringIO()) as report:
                mg.doctor(["--json"])
            rows = json.loads(report.getvalue())
            reg = [a for a in rows if "配置" in a["item"] or "登记" in a["item"] or "注册" in a["item"]]
            assert any(a["item"] == "宿主 MCP 配置" and a["status"] == "MISSING" for a in reg), reg
            assert any("实际连接" in a["item"] and a["status"] == "UNVERIFIED" for a in rows), rows
            assert any(a["item"] == "MCP 握手" and a["status"] == "PASS" for a in rows)
            assert conf.read_bytes() == untouched
        else:
            raise ValueError(check)


class IndependentRevisionTests(unittest.TestCase):
    def test_task_or_chat_is_not_automatically_sent_to_web(self):
        _isolated("route")

    def test_real_stdio_mcp_inherits_task_mode_without_web_dispatch(self):
        _isolated("mcp-route")

    def test_no_web_resume_without_reliable_binding(self):
        _isolated("followup")

    def test_verified_status_body_or_no_body(self):
        _isolated("digest")

    def test_status_does_not_overwrite_racing_completion(self):
        _isolated("poll")

    def test_uncertain_delivery_survives_poll_and_is_not_replayed(self):
        _isolated("ambiguous")

    def test_synthetic_bilingual_turn_and_semantic_version(self):
        _isolated("native")

    def test_lost_host_entry_distinct_from_local_stdio(self):
        _isolated("doctor")


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--synthetic":
        _scenario(sys.argv[2], Path(sys.argv[3]))
    else:
        unittest.main()
