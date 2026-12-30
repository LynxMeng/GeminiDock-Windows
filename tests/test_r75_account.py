"""Synthetic identities only. Exercise the production gate separately from the probe."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gd_account as account
import gd_native as native
import geminidock as cli
from gd_web import ConvNotFound
from gd_native import NativeGemini as NativeClass


F4 = b'\x22\x05user1'
LIST = b'\x32\x09\x0a\x05user1\x10\x01\x32\x09\x0a\x05user2\x10\x02'
WIRE = F4 + LIST


class Parsing(unittest.TestCase):
    def test_wire_is_diagnostic_only(self):
        self.assertEqual(len(WIRE), 29)
        for frame in (WIRE, LIST + F4, LIST[:11] + F4 + LIST[11:]):
            obs = account.parse_config(frame)
            self.assertEqual((obs.reason, obs.format, obs.alias), ("CANDIDATE_ONLY", "wire", "user1"))
            self.assertEqual(len(obs.siblings), 2)
            self.assertNotIn("user1", repr(obs))

    def test_never_pick_first_last_or_duplicate(self):
        for raw in (LIST, F4, F4 + WIRE, WIRE + b'\x22\x05user2', F4 + b'\x32\x00',
                    WIRE+b'\x3a\x00', b'\x20\x01'+LIST, b'\x22\x05us\xffr1'+LIST,
                    b'\x22\x05hello'+LIST, b'\x22\x05user0\x3a\x03new',b'\x22\x00'+LIST):
            self.assertFalse(account.parse_config(raw).alias)

    def test_wire_lengths_tags_truncation_and_limits(self):
        for raw in (b'', b'\x22\xff', b'\x00', b'\xa2\x00'+WIRE[1:],
                    b'\x22\x85\0'+WIRE[2:], WIRE+b'\x80'*8, WIRE[:-1],
                    WIRE+b'\xff\xff\xff\xff\x1f', b'\x22\x81\x20',
                    WIRE + b'\x32\x01x'*64, b'x'*(account.CONFIG_LIMIT+1)):
            self.assertFalse(account.parse_config(raw).alias)
        # A cut at a full sibling boundary can still parse, but cannot be authorized.
        for end in range(1, len(WIRE)):
            self.assertNotEqual(account.parse_config(WIRE[:end]).reason, "LEGACY")

    def test_legacy_fixtures_and_unknown_trailers(self):
        for raw in (b'user1', b'user1\x10\x02', b'user1\r\n'):
            self.assertEqual(account.parse_config(raw).reason, "LEGACY")
        for raw in (b'user1\0', b'user1\x10', b'"user1', b'user1\nuser2',
                    b'user1@invalid', b'user1\x01\x02\x03', b'user1'+WIRE):
            self.assertNotEqual(account.parse_config(raw).reason, "LEGACY")


class Bindings(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.cfg = self.root/'Google/Gemini/Config/account_config'
        self.reg = self.root/'Gemini/connected_folders.json'
        for f in self.cfg,self.reg:
            f.parent.mkdir(parents=True)
        self.cfg.write_bytes(WIRE)
        self.write_registry("user1","user2")
        stack.enter_context(patch.dict(os.environ, LOCALAPPDATA=str(self.root),
                            GEMINI_APP_RUN_USER_ALIAS="", GEMINIDOCK_USER_ALIAS=""))
        self.brief = self.root/'brief.md'
        self.brief.write_text("TEST",encoding="utf8")
        self.ui = stack.enter_context(patch.object(native,"NativeGemini"))
        self.web = stack.enter_context(patch.object(cli,"_run_web"))
        self.keys = stack.enter_context(patch.object(native,"_send_inputs"))

    def tearDown(self):
        self.keys.assert_not_called()
        self.web.assert_not_called()

    def write_registry(self,*aliases):
        rows = {f"id{i}":{"userAlias":a,"mounted":[str(self.root)]} for i,a in enumerate(aliases)}
        self.reg.write_text(json.dumps({"accounts":rows}),encoding="utf8")

    def reject(self):
        self.assertEqual(native.active_account_key(),"")
        self.assertFalse(native.connected_mounts())
        with self.assertRaises(ConvNotFound):
            cli._native_target(self.root, "chat")

    def test_exact_29_byte_shape_does_not_grant_any_capability(self):
        obs = account.observe()
        self.assertEqual((obs.reason,obs.matches,obs.constraint),("CANDIDATE_ONLY",1,"unset"))
        self.assertFalse(native.account_alias())
        self.reject()
        self.assertFalse(native.resolve_mount(str(self.root))["ok"])
        for pos in range(1,len(WIRE)):
            self.cfg.write_bytes(WIRE[:pos])
            self.assertFalse(native.active_account_key())

    def test_matching_constraint_never_forces_wire(self):
        with patch.dict(os.environ,GEMINIDOCK_USER_ALIAS="user1"):
            self.assertEqual(account.observe().constraint,"match")
            self.reject()
            with patch.dict(os.environ,GEMINI_APP_RUN_USER_ALIAS="user2"):
                self.assertEqual(account.observe().reason,"CONSTRAINT_CONFLICT")
                self.reject()
        with patch.dict(os.environ,GEMINI_APP_RUN_USER_ALIAS="user2"):
            self.assertEqual(account.observe().reason,"CONSTRAINT_MISMATCH")
            self.reject()

    def test_zero_duplicate_and_wrong_identity(self):
        for raw in WIRE,b"user1":
            self.cfg.write_bytes(raw)
            for aliases,reason in [(("user2",),"NO_MATCH"),(("user1","user1"),"MULTIPLE_MATCHES")]:
                self.write_registry(*aliases)
                self.assertEqual(account.observe().reason,reason)
                self.reject()

    def test_registry_invalid_duplicate_and_limit(self):
        self.cfg.write_bytes(b"user1")
        for data,reason in [
            (b'{"accounts":{},"accounts":{}}',"DUPLICATE_JSON_KEY"),
            (b'{"accounts":{"x":{"userAlias":"user2","userAlias":"user1"}}}',"DUPLICATE_JSON_KEY"),
            (b'{"accounts":{"x":{"userAlias":"user1"},"x":{"userAlias":"user2"}}}',"DUPLICATE_JSON_KEY"),
            (b'{"accounts":{"":{"userAlias":"user1"}}}',"INVALID_REGISTRY"),
            (b'{"accounts":[]}',"INVALID_REGISTRY"), (b'\xff',"INVALID_REGISTRY"),
            (b'['*1500+b']'*1500,"INVALID_REGISTRY"),
            (b'x'*(account.REGISTRY_LIMIT+1),"REGISTRY_LIMIT")]:
            self.reg.write_bytes(data)
            self.assertEqual(account.observe().reason,reason)
            self.reject()

    def test_missing_and_large_config(self):
        self.cfg.unlink()
        self.assertEqual(account.observe().reason,"CONFIG_IO")
        self.cfg.write_bytes(b'x'*(account.CONFIG_LIMIT+1))
        self.assertEqual(account.observe().reason,"CONFIG_LIMIT")
        self.reject()
        with patch.dict(os.environ,LOCALAPPDATA='relative'):
            self.assertEqual(account.observe().reason,"NO_LOCALAPPDATA")
            self.reject()

    def test_switch_during_double_read(self):
        reg=self.reg.read_bytes()
        for after,alias in ((reg,b"user2"),(reg+b' ',b"user1")):
            with patch.object(account,"_read",side_effect=[b"user1",reg,after,alias]):
                self.assertEqual(account.observe().reason,"CHANGED")
            with patch.object(account,"_read",side_effect=[b"user1",reg,after,alias]):
                self.assertFalse(native.active_account_key())

    def test_initial_denial_no_queue_no_ui_no_web(self):
        for raw,expected in [(WIRE,""),(b"user1","user2")]:
            self.cfg.write_bytes(raw)
            with patch.dict(os.environ,GEMINIDOCK_USER_ALIAS=expected), \
                 patch.object(cli,"create_task_dir") as create, contextlib.redirect_stderr(io.StringIO()):
                for mode in "chat","task":
                    args=cli.build_parser().parse_args(["--dir",str(self.root),"--brief",str(self.brief),
                                                        "--backend","native","--native-mode",mode])
                    self.assertEqual(cli.cmd_run(args),13)
                create.assert_not_called()
                self.ui.assert_not_called()

    def test_switched_after_queue_or_before_input(self):
        args=cli.build_parser().parse_args(["--dir",str(self.root),"--backend","native","--native-mode","chat"])
        self.cfg.write_bytes(b"user1")
        key=native.active_account_key()
        self.assertTrue(key)
        run=lambda: cli._run_native("tid","test",[], "", 1, args, Mock(),Mock(),account_binding=key)
        self.cfg.write_bytes(b"user2")
        with self.assertRaises(ConvNotFound):
            run()
        self.ui.assert_not_called()
        with self.assertRaises(ConvNotFound):
            cli._native_target(self.root,"chat",origin={"account_binding":key,"native_mode":"chat"})
        self.cfg.write_bytes(b"user1")
        send=Mock()
        def ask(prompt, *, before_send, **kwargs):
            self.cfg.write_bytes(WIRE)
            before_send()
            send()
        self.ui.return_value.ask.side_effect=ask
        with self.assertRaises(ConvNotFound):
            run()
        self.ui.return_value.ask.assert_called_once()
        send.assert_not_called()

    def test_malformed_secondary_alias_prevents_binding(self):
        self.cfg.write_bytes(b'user1')
        for alias in ('user1 ', 'user1\0', 'user\ud800', ''):
            self.write_registry('user1',alias)
            self.assertEqual(account.observe().reason,'INVALID_REGISTRY')
            self.reject()

    def test_mount_cannot_borrow_other_identity_between_reads(self):
        a = ('user1','A',{'mounted':[]})
        b = ('user2','B',{'mounted':[str(self.root)]})
        with patch.object(native, '_active_record',side_effect=[a,b,a]):
            data=native.resolve_mount(str(self.root))
            self.assertFalse(data['ok'])
            self.assertEqual(data['connected_folders'],[])
        with patch.object(native, '_active_record',side_effect=[a,b,b]):
            with self.assertRaises(ConvNotFound):
                cli._native_target(self.root,'task')
        with patch.object(native, '_active_record',return_value=b):
            self.assertEqual(native.connected_mounts(expected_binding='A'),[])
        with patch.object(native, '_active_record',side_effect=[b,('user2','B',{})]):
            self.assertFalse(native.resolve_mount(str(self.root))['ok'])

    def test_attach_refuses_changed_binding_before_ui(self):
        self.cfg.write_bytes(b'user1')
        previous = native.active_account_key()
        self.cfg.write_bytes(b'user2')
        # Invoke the original method via an isolated unpatched class reference.
        with self.assertRaises(ConvNotFound):
            NativeClass.attach_folder(Mock(), 'C:/test', expected_binding=previous)
