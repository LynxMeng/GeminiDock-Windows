"""Offline pack inventory tests; opt-in Windows checks on a pristine disposable hosted VM."""
from __future__ import annotations
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("gde_pack_build", ROOT / "packaging/build.py")
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)
NSIS = (ROOT / 'packaging/setup.nsi').read_text(encoding='utf-8')


class PackComponents(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name) / 'app'
        (self.root / 'sub').mkdir(parents=True)
        self.expected = {}
        for rel, val in {'.gde-payload-v1':b'owner', 'entry.py':b'# offline',
                         'sub/example.txt':'测试'.encode('utf-8')}.items():
            (self.root / rel).write_bytes(val)
            self.expected[rel] = hashlib.sha256(val).hexdigest()

    def test_relative_cmd_ascii_no_codepage_and_explicit_result(self):
        script = build.relative_launcher().decode('ascii').lower()
        self.assertNotIn('chcp', script)
        self.assertNotIn('call ', script)
        self.assertIn('disableDelayedExpansion'.lower(), script)
        self.assertIn('"%~dp0runtime\\python.exe" -b -x utf8 "%~dp0geminidock.py" %*', script)
        self.assertTrue(script.endswith('exit /b %errorlevel%\r\n'))
        self.assertNotRegex(script.replace('\r\n', ''), '[\r\n]')

    def test_reference_inventory_agrees_with_generated_native_assets(self):
        build.verify_payload(self.root, self.expected)
        manifest, guards, checks = build.uninstall_inputs(self.root)
        m, g, c = [p.read_text(encoding='utf8') for p in (manifest, guards, checks)]
        self.assertEqual(c.count('Call un.VerifyHash'), len(self.expected))
        for name, digest in self.expected.items():
            win = name.replace('/', '\\')
            self.assertIn(f'StrCpy $VerifyPath "$INSTDIR\\app\\{win}"\nStrCpy $VerifyExpected "{digest}"', c)
            self.assertIn(f'GuardExisting "$INSTDIR\\app\\{win}" unrefuse', g)
            self.assertIn(f'StrCmp $1 "{Path(name).name}" listnext_', c)
            if not name.startswith('.gde-'):
                self.assertIn(f'Delete "$INSTDIR\\app\\{win}"\nIfErrors unrefuse', m)
        self.assertNotIn('Delete "$INSTDIR\\app\\.gde-payload-v1"', m)

    def test_mismatches_stop_without_deleting_or_reading_unknown_subtree(self):
        files = self.root / 'foreign'
        files.mkdir()
        (files / 'user-note.txt').write_bytes(b'preserve')
        with self.assertRaisesRegex(ValueError, 'unlisted'):
            build.verify_payload(self.root, self.expected)
        self.assertEqual((files / 'user-note.txt').read_bytes(), b'preserve')
        (files / 'user-note.txt').unlink()
        files.rmdir()
        (self.root / 'entry.py').write_bytes(b'# user change')
        with self.assertRaisesRegex(ValueError, 'modified'):
            build.verify_payload(self.root, self.expected)
        self.assertEqual((self.root / 'entry.py').read_bytes(), b'# user change')
        (self.root / 'entry.py').unlink()
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            build.verify_payload(self.root, self.expected)

    def test_linked_known_file_refused_by_reference_inventory(self):
        p = self.root / 'entry.py'
        real = self.root.parent / 'outside'
        p.rename(real)
        try:
            p.symlink_to(real)
        except OSError as e:
            self.skipTest(f'filesystem cannot create symlink ({e.errno})')
        with self.assertRaisesRegex(ValueError, 'symlink|reparse'):
            build.verify_payload(self.root, self.expected)
        self.assertEqual(real.read_bytes(), b'# offline')

    def test_static_lifecycle_checkpoints_and_nonrecursive_archive(self):
        core = NSIS[NSIS.index('Section "核心程序'):NSIS.index('!macro OPTIONAL_AGENT')]
        un = NSIS[NSIS.index('Section "Uninstall"'):]
        self.assertNotIn('RMDir /r', NSIS)
        self.assertNotIn('RequireAbsent "$INSTDIR\\app.previous"', core)
        self.assertIn('SelectSlot previous', core)
        self.assertIn('RequireAbsent "$PrevApp"', core)
        self.assertIn('Rename "$PrevApp" "$INSTDIR\\app"', core)
        self.assertIn('WriteUninstaller "$INSTDIR\\Uninstall.exe"\n    IfErrors regfailed', core)
        self.assertIn('ReadRegStr $1 HKCU "${ARP}"', NSIS)
        self.assertEqual(core.count('!insertmacro RegStrChecked'), 4)
        self.assertEqual(core.count('!insertmacro EnsureLink'), 3)
        self.assertIn('GeminiDock-Windows.lnk',core)
        self.assertIn('GeminiDock-Windows.lnk',un)
        self.assertIn('IShellLink::GetArguments', NSIS)
        self.assertLess(un.index('!include "${PAYLOAD_CHECK}"'), un.index('ExecWait'))
        self.assertLess(un.index('!include "${UNINSTALL_LIST}"'), un.index('DeleteRegValue HKCU'))
        self.assertIn('IfErrors unrestorebase', un)
        self.assertNotIn('DeleteRegKey HKCU', un)
        self.assertIn('CryptHashData', NSIS)
        for call in re.findall(r'^\s*ExecWait .+$', NSIS, re.M):
            self.assertIn(' -B ', call)

    def test_generator_rejects_unsafe_nsis_member(self):
        # This test uses a build filename, not an NSIS expression or fixture execution.
        (self.root / 'cost$.txt').touch()
        with self.assertRaisesRegex(ValueError, 'embed'):
            build.uninstall_inputs(self.root)


def disposable():
    return (os.name == 'nt' and os.environ.get('GDE_EPHEMERAL_WINDOWS') == '1'
            and os.environ.get('GITHUB_ACTIONS') == 'true'
            and os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted')


@unittest.skipUnless(disposable(), 'Opt-in pristine hosted Windows runner with staged runtime/setup required')
class DisposableWindows(unittest.TestCase):
    """Not run against a user PC. No online provider/host/login."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='gde-r72-')
        self.addCleanup(tmp.cleanup)
        # Windows TEMP can be an 8.3 alias. The installer requires canonical paths.
        self.t = Path(tmp.name).resolve()
        self.env = dict(os.environ, GEMINIDOCK_STATE_DIR=str(self.t/'state'),
                        GEMINIDOCK_PROFILE_DIR=str(self.t/'profile'))
        self.stage = Path(os.environ['GDE_STAGED_APP'])
        self.setup = Path(os.environ['GDE_SETUP_EXE'])

    def test_relative_command_unicode_args_percent_and_rc(self):
        td=self.t/'中文 %TOKEN% 50% ! 🌙'
        (td/'runtime').mkdir(parents=True)
        shutil.copytree(self.stage/'runtime', td/'runtime', dirs_exist_ok=True)
        for name in ('geminidock.cmd','gemini-app-run.cmd'):
            shutil.copy2(self.stage/name, td/name)
        (td/'local_probe.py').write_text('flag=True\n', encoding='ascii')
        (td/'geminidock.py').write_text('import sys,json,local_probe\nprint(json.dumps([sys.argv[1:],sys.dont_write_bytecode]))\nsys.exit(23)\n',encoding='ascii')
        args=['中文 🌙','x & y','(hi)!','literal %TOKEN%']
        env=dict(self.env,TOKEN='should-not-expand')
        env.update({f'GDARG{i}':v for i,v in enumerate(args)})
        for name in ('geminidock.cmd','gemini-app-run.cmd'):
            for flags in (subprocess.CREATE_NO_WINDOW,subprocess.CREATE_NEW_CONSOLE):
                with self.subTest(name=name,flags=flags):
                    (td/'driver.cmd').write_bytes(('@echo off\r\nsetlocal DisableDelayedExpansion\r\n"%~dp0'+name+'" '
                        +' '.join(f'"%GDARG{i}%"' for i in range(len(args)))+'\r\n').encode('ascii'))
                    r=subprocess.run([env['COMSPEC'],'/d','/v:off','/c','driver.cmd'],cwd=td,
                                     env=env,capture_output=True,timeout=30,creationflags=flags)
                    self.assertEqual(r.returncode,23,r.stderr)
                    self.assertEqual(json.loads(r.stdout),[args,True])
                    self.assertEqual(list(td.rglob('*.pyc')),[])

    def test_setup_repeated_upgrade_refusal_and_reinstall(self):
        import winreg
        key=r'Software\Microsoft\Windows\CurrentVersion\Uninstall\GeminiDockEnhanced'
        root=self.t/'测试 %P% ! install'
        menu=Path(os.environ['APPDATA'])/'Microsoft/Windows/Start Menu/Programs/GeminiDock Enhanced'
        def registered():
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER,key,0,winreg.KEY_READ|winreg.KEY_WOW64_64KEY) as k:
                    return winreg.QueryValueEx(k,'InstallLocation')[0]
            except FileNotFoundError:
                return None
        self.assertIsNone(registered(),'not a pristine runner')
        self.assertFalse(menu.exists(),'refuse any existing Start Menu folder')
        def run(exe,args):
            # Wait for the entire NSIS self-copy uninstall process tree, not just its launcher.
            ps="[Console]::OutputEncoding=[Text.Encoding]::UTF8; "+(
                "$p=Start-Process -FilePath $env:GDE_TEST_EXE -ArgumentList $env:GDE_TEST_ARGS -Wait -PassThru; exit $p.ExitCode")
            result = subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-Command',ps],
                                  env=dict(self.env,GDE_TEST_EXE=str(exe),GDE_TEST_ARGS=args,GDE_SETUP_DIAGNOSTICS='1'),
                                  capture_output=True,timeout=180)
            print(f'{exe.name} exit={result.returncode} root={root.exists()} owned={(root/".gde-owned-v1").exists()} app={(root/"app").exists()} registered={bool(registered())}', flush=True)
            self.assertFalse(result.stderr, result.stderr)
            return result.returncode
        def install(upgrade=False):
            return run(self.setup,('/S /ALLOWUPGRADE ' if upgrade else '/S ')+f'/D={root}')
        def uninstall():
            return run(root/'Uninstall.exe','/S')
        def direct_uninstall():
            # NSIS ordinarily returns the parent stub's status. Run a separate
            # copy with its documented _?= option to read the actual result.
            copy=self.t/'Uninstall-copy.exe'
            shutil.copy2(root/'Uninstall.exe', copy)
            return run(copy,f'/S _?={root}')
        # Inject a foreign link: installation must stop without optional setup or overwriting it.
        menu.mkdir()
        foreign=menu/'卸载.lnk'
        foreign.write_bytes(b'SYNTHETIC NON-LINK')
        self.assertEqual(install(),43, 'the foreign shortcut must stop registration')
        self.assertEqual(foreign.read_bytes(),b'SYNTHETIC NON-LINK')
        self.assertTrue((root/'.gde-owned-v1').is_file())
        foreign.unlink() # only remove the synthetic fault this test created
        self.assertEqual(install(True),0)
        self.assertEqual(Path(registered()),root)
        for i in (1,2):
            (root/'app'/f'keep-{i}.txt').write_text(str(i),encoding='ascii')
            self.assertEqual(install(True),0)
        self.assertGreaterEqual(len(list(root.glob('app.previous.*'))),3)
        for i in (1,2):
            copies=list(root.glob(f'app.previous.*/keep-{i}.txt'))
            self.assertEqual(len(copies),1)
            self.assertEqual(copies[0].read_text(encoding='ascii'),str(i))
        user=root/'app'/'keep-user.txt'
        user.write_bytes(b'unknown')
        self.assertEqual(direct_uninstall(),58, "foreign file must fail inventory validation")
        self.assertEqual(user.read_bytes(),b'unknown')
        self.assertEqual(Path(registered()),root)
        self.assertTrue((root/'app/runtime/python.exe').is_file())
        user.unlink()
        actual={f.relative_to(root/'app') for f in (root/'app').rglob('*') if f.is_file()}
        expected={f.relative_to(self.stage) for f in self.stage.rglob('*') if f.is_file()}
        self.assertEqual(actual,expected)
        # A modified known file has the right name and size but a different hash.
        info=root/'app'/'PACKAGE-INFO.txt'
        original=info.read_bytes()
        altered=bytes([original[0] ^ 1])+original[1:]
        info.write_bytes(altered)
        self.assertEqual(direct_uninstall(),78, 'modified file must fail SHA-256 verification')
        self.assertEqual(info.read_bytes(),altered)
        self.assertEqual(Path(registered()),root)
        info.write_bytes(original)
        self.assertEqual(direct_uninstall(),0)
        self.assertFalse((root/'app').exists())
        self.assertIsNone(registered())
        self.assertTrue((root/'.gde-owned-v1').is_file(), 'archive-bearing roots must retain their ownership')
        self.assertEqual(install(),0)
        self.assertEqual(Path(registered()),root)
        uninstall()
        self.assertIsNone(registered())
        self.assertFalse(menu.exists())
