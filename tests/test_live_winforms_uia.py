"""Live UIA against a self-created WinForms mock window.

Production verification still requires Gemini.exe. This test patches process
checks only inside the test harness so identity_locator.collect can read the
mock HWND. Results are mock evidence, never Gemini client authorization.
"""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gd_account as account
import gd_native as native
import geminidock as cli
from scripts import identity_locator as loc
from scripts.identity_probe import MAIL


CSC = Path(r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe")
SOURCE = Path(__file__).with_name("mock_account_window.cs")
WIRE_A = b"\x22\x05user1\x32\x09\x0a\x05user1\x10\x01\x32\x09\x0a\x05user2\x10\x02"
WIRE_B = b"\x22\x05user2\x32\x09\x0a\x05user1\x10\x01\x32\x09\x0a\x05user2\x10\x02"


def _compile(exe: Path):
    if not CSC.is_file():
        raise unittest.SkipTest("csc.exe missing")
    cmd = [str(CSC), "/nologo", "/target:winexe", "/r:System.Windows.Forms.dll",
           "/r:System.Drawing.dll", "/out:" + str(exe), str(SOURCE)]
    subprocess.check_call(cmd)


class LiveWinFormsUiaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.name != "nt":
            raise unittest.SkipTest("Windows only")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.exe = cls.root / "MockAccountWindow.exe"
        cls.state = cls.root / "state.json"
        cls.command = cls.root / "command.txt"
        _compile(cls.exe)
        cls.proc = subprocess.Popen([str(cls.exe), str(cls.state), str(cls.command)])
        deadline = time.time() + 8
        while time.time() < deadline:
            if cls.state.is_file():
                data = json.loads(cls.state.read_text(encoding="utf-8"))
                if data.get("hwnd") and data.get("pid") == cls.proc.pid:
                    cls.hwnd = int(data["hwnd"])
                    cls.pid = int(data["pid"])
                    break
            time.sleep(0.05)
        else:
            cls.proc.kill()
            cls.proc.wait(timeout=3)
            raise RuntimeError("mock window did not publish hwnd")

    @classmethod
    def tearDownClass(cls):
        try:
            cls.command.write_text("quit", encoding="utf-8")
            cls.proc.wait(timeout=3)
        except Exception:
            cls.proc.kill()
            cls.proc.wait(timeout=3)
        cls.tmp.cleanup()

    def send(self, command):
        if self.command.exists():
            self.command.unlink()
        self.command.write_text(command, encoding="utf-8")
        deadline = time.time() + 3
        expect = {}
        if command.startswith("account:"):
            expect["account"] = command.split(":", 1)[1]
        elif command.startswith("lang:"):
            expect["lang"] = command.split(":", 1)[1]
        elif command.startswith("place:"):
            expect["place"] = command.split(":", 1)[1]
        elif command.startswith("origin:"):
            pass
        elif command == "duplicate:on":
            expect["duplicate"] = True
        elif command == "duplicate:off":
            expect["duplicate"] = False
        elif command == "overlay:on":
            expect["overlay"] = True
        elif command == "overlay:off":
            expect["overlay"] = False
        elif command == "menu:on":
            expect["menu"] = True
            expect["overlay"] = True
        elif command == "menu:off":
            expect["menu"] = False
            expect["overlay"] = False
        while time.time() < deadline:
            if not self.command.exists() and self.state.is_file():
                data = json.loads(self.state.read_text(encoding="utf-8"))
                if all(data.get(key) == value for key, value in expect.items()):
                    time.sleep(0.12)
                    return data
            time.sleep(0.04)
        self.fail("mock command timeout: " + command)

    def locate(self):
        with patch.object(native, "app_exe", return_value=self.exe), \
             patch.object(native, "_verified_process", return_value=True):
            return loc.collect(self.hwnd, self.pid)

    def locate_reason(self):
        with self.assertRaises(ValueError) as blocked:
            self.locate()
        return blocked.exception.args[0]

    def address_of(self, hit):
        found = MAIL.findall(hit["props"]["name"])
        self.assertEqual(len(found), 1)
        return found[0]

    def production_denied(self, wire=WIRE_A):
        root = Path(tempfile.mkdtemp())
        cfg = root / "Google/Gemini/Config/account_config"
        reg = root / "Gemini/connected_folders.json"
        project = root / "Synthetic"
        brief = project / "brief.md"
        cfg.parent.mkdir(parents=True)
        reg.parent.mkdir()
        project.mkdir()
        brief.write_text("SYNTHETIC", encoding="utf-8")
        cfg.write_bytes(wire)
        reg.write_text(json.dumps({"accounts": {
            "opaque-a": {"userAlias": "user1", "email": "alpha@example.invalid"},
            "opaque-b": {"userAlias": "user2", "email": "beta@example.invalid"},
        }}), encoding="utf-8")
        env = dict(LOCALAPPDATA=str(root), GEMINIDOCK_USER_ALIAS="",
                   GEMINI_APP_RUN_USER_ALIAS="", GEMINIDOCK_NATIVE_DISABLE="0")
        state = root / "state"
        with patch.dict(os.environ, env), \
             patch.object(cli, "STATE_DIR", state), \
             patch.object(cli, "TASKS_DIR", state / "tasks"), \
             patch.object(cli, "LOCK_FILE", state / "lock"), \
             patch.object(cli, "LOG_FILE", state / "log"), \
             patch.object(native, "native_installed", return_value=True), \
             patch.object(native, "NativeGemini", side_effect=AssertionError), \
             patch.object(cli, "_run_web", side_effect=AssertionError), \
             patch.object(native, "_send_inputs", side_effect=AssertionError):
            args = cli.build_parser().parse_args([
                "--backend", "native", "--native-mode", "chat",
                "--dir", str(project), "--brief", str(brief)])
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                rc = cli.cmd_run(args)
            self.assertEqual(rc, 13)
            self.assertFalse((state / "tasks").exists())
            self.assertFalse(native.active_account_key())
            return err.getvalue()

    def test_01_current_account_avatar_button(self):
        self.send("duplicate:off")
        self.send("overlay:off")
        self.send("menu:off")
        self.send("lang:zh")
        self.send("place:top-right")
        self.send("account:A")
        hit = self.locate()
        self.assertEqual(hit["kind"], 50000)
        self.assertEqual(hit["depth"], 0)
        self.assertEqual(self.address_of(hit), "alpha@example.invalid")
        self.assertIn("\u8d26\u53f7", hit["props"]["name"])

    def test_02_chinese_ui_and_control_positions(self):
        self.send("lang:zh")
        self.send("account:A")
        for place in ("top-right", "top-left", "bottom-left"):
            self.send("place:" + place)
            hit = self.locate()
            self.assertEqual(self.address_of(hit), "alpha@example.invalid")
        self.send("lang:en")
        self.send("place:top-right")
        hit = self.locate()
        self.assertEqual(self.address_of(hit), "alpha@example.invalid")
        self.assertIn("Account", hit["props"]["name"])

    def test_03_overlay_and_popup_menu(self):
        self.send("lang:zh")
        self.send("place:top-right")
        self.send("account:A")
        self.send("overlay:on")
        self.assertEqual(self.locate_reason(), "POPUP_OR_OVERLAY")
        self.send("overlay:off")
        self.send("menu:on")
        time.sleep(0.2)
        self.assertEqual(self.locate_reason(), "POPUP_OR_OVERLAY")
        self.send("menu:off")
        hit = self.locate()
        self.assertEqual(self.address_of(hit), "alpha@example.invalid")

    def test_04_simulated_account_switch(self):
        self.send("overlay:off")
        self.send("menu:off")
        self.send("duplicate:off")
        self.send("account:A")
        first = self.address_of(self.locate())
        self.send("account:B")
        second = self.address_of(self.locate())
        self.send("account:A")
        third = self.address_of(self.locate())
        self.assertEqual((first, second, third),
                         ("alpha@example.invalid", "beta@example.invalid",
                          "alpha@example.invalid"))

    def test_05_window_and_config_mismatch_still_denied(self):
        self.send("account:B")
        hit = self.locate()
        self.assertEqual(self.address_of(hit), "beta@example.invalid")
        err = self.production_denied(WIRE_A)
        self.assertIn("[CANDIDATE_ONLY]", err)

    def test_06_switch_during_queue_still_zero_send(self):
        self.send("account:A")
        self.locate()
        self.send("account:B")
        self.locate()
        err = self.production_denied(WIRE_B)
        self.assertIn("[CANDIDATE_ONLY]", err)
        self.send("account:A")

    def test_07_duplicate_candidates_rejected(self):
        self.send("account:A")
        self.send("duplicate:on")
        self.assertEqual(self.locate_reason(), "MULTIPLE_CANDIDATES")
        self.send("duplicate:off")
        self.locate()

    def test_08_wrong_account_zero_send(self):
        self.send("account:B")
        self.assertEqual(self.address_of(self.locate()), "beta@example.invalid")
        err = self.production_denied(WIRE_A)
        self.assertIn("[CANDIDATE_ONLY]", err)
        self.assertEqual(self.address_of(self.locate()), "beta@example.invalid")

    def _spawn(self, folder):
        state = folder / "state.json"
        command = folder / "command.txt"
        proc = subprocess.Popen([str(self.exe), str(state), str(command)])
        self.addCleanup(self._quit, proc, command)
        deadline = time.time() + 8
        while time.time() < deadline:
            if state.is_file():
                data = json.loads(state.read_text(encoding="utf-8"))
                if data.get("hwnd") and data.get("pid") == proc.pid:
                    command.write_text("origin:520,20", encoding="utf-8")
                    move_deadline = time.time() + 3
                    while time.time() < move_deadline and command.exists():
                        time.sleep(0.04)
                    time.sleep(0.15)
                    data = json.loads(state.read_text(encoding="utf-8"))
                    return proc, state, command, int(data["hwnd"]), int(data["pid"])
            time.sleep(0.05)
        proc.kill()
        self.fail("second mock window did not publish hwnd")

    def _quit(self, proc, command):
        if proc.poll() is not None:
            return
        try:
            command.write_text("quit", encoding="utf-8")
            proc.wait(timeout=3)
        except Exception:
            proc.kill()
            proc.wait(timeout=3)

    def test_09_restart_invalidates_old_hwnd(self):
        from scripts import identity_probe as probe
        first_dir = Path(tempfile.mkdtemp())
        proc1, state1, command1, hwnd1, pid1 = self._spawn(first_dir)
        start1 = probe.process_start(pid1)
        self._quit(proc1, command1)
        second_dir = Path(tempfile.mkdtemp())
        proc2, state2, command2, hwnd2, pid2 = self._spawn(second_dir)
        try:
            start2 = probe.process_start(pid2)
            if pid2 == pid1:
                self.assertNotEqual(start2, start1)
            with patch.object(native, "app_exe", return_value=self.exe), \
                 patch.object(native, "_verified_process", return_value=True):
                hit = loc.collect(hwnd2, pid2)
                self.assertEqual(self.address_of(hit), "alpha@example.invalid")
                with self.assertRaises(ValueError):
                    loc.collect(hwnd1, pid1)
            err = self.production_denied(WIRE_A)
            self.assertIn("[CANDIDATE_ONLY]", err)
        finally:
            self._quit(proc2, command2)

    def test_10_two_mock_windows_do_not_authorize_dispatch(self):
        self.send("overlay:off")
        self.send("menu:off")
        self.send("duplicate:off")
        self.send("account:A")
        folder = Path(tempfile.mkdtemp())
        proc, state, command, hwnd, pid = self._spawn(folder)
        try:
            with patch.object(native, "app_exe", return_value=self.exe), \
                 patch.object(native, "_verified_process", return_value=True):
                first = loc.collect(self.hwnd, self.pid)
                second = loc.collect(hwnd, pid)
            self.assertEqual(self.address_of(first), "alpha@example.invalid")
            self.assertEqual(self.address_of(second), "alpha@example.invalid")
            err = self.production_denied(WIRE_A)
            self.assertIn("[CANDIDATE_ONLY]", err)
        finally:
            self._quit(proc, command)



if __name__ == "__main__":
    unittest.main(verbosity=2)
