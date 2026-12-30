from __future__ import annotations
import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import geminidock as gd
from gd_web import ConvNotFound

class ManagementTests(unittest.TestCase):
    def test_native_auto_not_chat_without_mount(self):
        with patch('gd_native.active_account_key',return_value='synthetic-grant'), patch('gd_native.resolve_mount',return_value={'ok':True,'mount_dir':''}), patch.dict(os.environ,{},clear=True):
            with self.assertRaises(ConvNotFound): gd._native_target(Path('C:/fake'), 'auto')
            self.assertEqual(gd._native_target(Path('C:/fake'),'chat')[1],'chat')
    def test_native_unknown_account_blocks_explicit_chat(self):
        with patch('gd_native.active_account_key',return_value=''):
            with self.assertRaises(ConvNotFound): gd._native_target(Path('C:/fake'),'chat')
    def test_safe_management_real_cli(self):
        with tempfile.TemporaryDirectory() as t:
            base=Path(t); home=base/'合成 home';home.mkdir()
            env=dict(os.environ,HOME=str(home),USERPROFILE=str(home),LOCALAPPDATA=str(base/'appdata'),XDG_STATE_HOME=str(base/'state'),GEMINIDOCK_STATE_DIR=str(base/'gd'),CODEX_HOME=str(home/'.codex'),PYTHONUTF8='1')
            for args in [('version',),('doctor','--skip-check','--json'),('config',),('logs','--json')]:
                r=subprocess.run([sys.executable,'-B',str(ROOT/'geminidock.py'),*args],cwd=ROOT,env=env,capture_output=True,text=True,encoding='utf-8',timeout=25)
                self.assertEqual(r.returncode,0,r.stderr)
                if args[0]=='doctor':
                    rows=json.loads(r.stdout); self.assertIn('UNVERIFIED',{row['status'] for row in rows});self.assertIn({'item':'MCP 握手','status':'PASS','detail':'仅 stdio 初始化/工具发现'},rows)
                elif args[0]=='logs': self.assertEqual(json.loads(r.stdout),[])
            self.assertFalse((home/'.codex/config.toml').exists())
            self.assertFalse((base/'gd/chrome-profile').exists())
if __name__=='__main__': unittest.main()
