#!/usr/bin/env python3
"""Build only: pinned official runtime and wheel; no downloads on user's installation."""
from __future__ import annotations
import argparse, hashlib, json, os, shutil, subprocess, sys, urllib.request, zipfile
from pathlib import Path, PurePosixPath
ROOT=Path(__file__).resolve().parent.parent
LOCK=json.loads((ROOT/'packaging/DEPENDENCIES.json').read_text(encoding='utf-8'))
VERSION='0.8.1-preview'
BASE='GeminiDock-Windows'

def sha(p):
    with p.open('rb') as f: return hashlib.file_digest(f,'sha256').hexdigest()

def safe_extract(src,dest):
    with zipfile.ZipFile(src) as z:
        if z.testzip() is not None: raise ValueError('corrupt dependency')
        for info in z.infolist():
            p=PurePosixPath(info.filename)
            if p.is_absolute() or '..' in p.parts or '\\' in info.filename or any(':' in s for s in p.parts) or ((info.external_attr>>16)&0o170000)==0o120000: raise ValueError('unsafe ZIP member')
            if info.is_dir(): continue
            target=dest.joinpath(*p.parts);target.parent.mkdir(parents=True,exist_ok=True)
            with z.open(info) as reader, target.open('wb') as writer: shutil.copyfileobj(reader,writer)

def dep(which,cache,download):
    meta=LOCK[which]; path=cache/meta['filename']
    if not path.exists():
        if not download: raise FileNotFoundError(f'build input missing: {meta["filename"]}')
        tmp=path.with_suffix(path.suffix+'.part')
        with urllib.request.urlopen(meta['url'],timeout=120) as r,tmp.open('wb') as f: shutil.copyfileobj(r,f)
        if sha(tmp)!=meta['sha256']: tmp.unlink();raise ValueError('dependency checksum mismatch')
        os.replace(tmp,path)
    if sha(path)!=meta['sha256']: raise ValueError(f'checksum mismatch: {path.name}')
    return path

def zip_dir(root,out):
    with zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED,compresslevel=9) as z:
        for f in sorted(root.rglob('*')):
            if f.is_symlink(): raise ValueError('unexpected symlink')
            if f.is_file():
                info=zipfile.ZipInfo(f.relative_to(root).as_posix(),date_time=(2026,12,29,0,0,0));info.compress_type=zipfile.ZIP_DEFLATED;info.external_attr=0o100644<<16;z.writestr(info,f.read_bytes())
    with zipfile.ZipFile(out) as z: assert z.testzip() is None

def relative_launcher():
    # Keep the cmd source itself ASCII. Do not call CALL (it reparses % / ^)
    # or chcp; %~dp0 is supplied by cmd, not interpolated at build time.
    return (b'@echo off\r\nsetlocal DisableDelayedExpansion\r\n'
            b'"%~dp0runtime\\python.exe" -B -X utf8 "%~dp0geminidock.py" %*\r\n'
            b'exit /b %errorlevel%\r\n')


def verify_payload(root, expected):
    """Read known regular files only. Never descend into unknown directories."""
    import hashlib, os, stat
    from pathlib import Path
    root = Path(root)
    dirs = {parent.as_posix() for s in expected for parent in Path(s).parents}
    pending = [(root, '.')]
    seen = set()
    while pending:
        path, rel = pending.pop()
        st = path.lstat()
        if not stat.S_ISDIR(st.st_mode) or getattr(st, 'st_file_attributes', 0) & 0x400:
            raise ValueError('unexpected directory or reparse point; nothing removed')
        with os.scandir(path) as entries:
            for entry in entries:
                key = entry.name if rel == '.' else rel + '/' + entry.name
                if key not in expected and key not in dirs:
                    raise ValueError('unlisted application content; move it outside app or archive via upgrade')
                info = entry.stat(follow_symlinks=False)
                if getattr(info, 'st_file_attributes', 0) & 0x400 or stat.S_ISLNK(info.st_mode):
                    raise ValueError('reparse point or symlink; nothing removed')
                if key in dirs and key not in expected and stat.S_ISDIR(info.st_mode):
                    pending.append((Path(entry.path), key))
                    continue
                if key not in expected or not stat.S_ISREG(info.st_mode):
                    raise ValueError('wrong member type; nothing removed')
                with open(entry.path, 'rb') as f:
                    if hashlib.file_digest(f, 'sha256').hexdigest() != expected[key]:
                        raise ValueError('modified application file; move it outside app or archive via upgrade')
                seen.add(key)
    if seen != set(expected):
        raise ValueError('incomplete application; repair via reinstall')


def uninstall_inputs(stage):
    payload_files = sorted(f.relative_to(stage) for f in stage.rglob('*') if f.is_file())
    dirs = sorted({d for f in payload_files for d in f.parents if d != Path('.')},
                  key=lambda x:(-len(x.parts), str(x)))
    def win(path):
        name = path.as_posix()
        if any(c in name for c in '$"\r\n'):
            raise ValueError('cannot embed member safely in NSIS')
        return name.replace('/', chr(92))
    # The marker is removed only after all other payload files & dirs succeeded.
    manifest = stage.parent/'uninstall-files.nsh'
    manifest.write_text(''.join('ClearErrors\nDelete "$INSTDIR\\app\\'+win(f)+'"\nIfErrors unrefuse\n'
                                for f in payload_files if f.as_posix() != '.gde-payload-v1')
                        + ''.join('ClearErrors\nRMDir "$INSTDIR\\app\\'+win(d)+'"\nIfErrors unrefuse\n'
                                  for d in dirs), encoding='utf-8')
    guards=stage.parent/'uninstall-guards.nsh'
    guards.write_text(''.join('!insertmacro GuardExisting "$INSTDIR\\app\\'+win(f)+'" unrefuse\n'
                              for f in [*dirs, *payload_files]), encoding='utf-8')
    # Native inventory and SHA checks live in the uninstaller, not in the
    # untrusted application tree. The runtime is not executed before validation.
    check = stage.parent/'uninstall-checks.nsh'
    lines=[]
    for idx, d in enumerate([Path('.'), *dirs]):
        prefix = '$INSTDIR\\app'+('' if d == Path('.') else '\\'+win(d))
        names = sorted({x.name for x in [*payload_files,*dirs] if x.parent == d})
        lines += ['ClearErrors', 'FindFirst $0 $1 "'+prefix+'\\*.*"', 'IfErrors unrefuse',
                  f'listing_{idx}:','StrCmp $1 "." listnext_'+str(idx),'StrCmp $1 ".." listnext_'+str(idx)]
        lines += [f'StrCmp $1 "{win(Path(n))}" listnext_{idx}' for n in names]
        lines += ['FindClose $0','Goto unrefuse',f'listnext_{idx}:','ClearErrors','FindNext $0 $1',
                  f'IfErrors listend_{idx} listing_{idx}',f'listend_{idx}:','FindClose $0']
    for f in payload_files:
        lines += ['StrCpy $VerifyPath "$INSTDIR\\app\\'+win(f)+'"', 'StrCpy $VerifyExpected "'+sha(stage/f)+'"',
                  'Call un.VerifyHash','StrCmp $VerifyResult "ok" +1 unrefuse']
    check.write_text('\n'.join(lines)+'\n', encoding='utf-8')
    return manifest, guards, check


def main():
    p=argparse.ArgumentParser();p.add_argument('--deps',type=Path,required=True);p.add_argument('--out',type=Path,required=True);p.add_argument('--stage',type=Path,required=True);p.add_argument('--download',action='store_true');p.add_argument('--makensis',type=Path);a=p.parse_args()
    deps,out,stage=[v.resolve() for v in (a.deps,a.out,a.stage)]
    deps.mkdir(parents=True,exist_ok=True);out.mkdir(parents=True,exist_ok=True)
    # Refuse pre-existing staging contents rather than remove any user directory.
    stage.mkdir(exist_ok=False,parents=True)
    runtime=stage/'runtime';site=runtime/'site-packages';runtime.mkdir();site.mkdir()
    safe_extract(dep('python',deps,a.download),runtime);safe_extract(dep('comtypes',deps,a.download),site)
    (runtime/'python314._pth').write_text('python314.zip\n.\n..\nsite-packages\n',encoding='ascii')
    files=['desk.py','Desktop.html','Start.cmd','START-HERE.txt','LICENSE','README.md','README_CN.md','CHANGELOG.md','THIRD_PARTY.md','SECURITY.md','BUILD.md','packaging/DEPENDENCIES.json','docs/images/web.png','docs/images/manual.png','gd_account.py','gd_native.py','gd_web.py','gd_cdp.py','geminidock.py','mcp_server.py','gd_manage.py','gd_config.py','install.py','uninstall.py']
    for name in files:
        src=ROOT/name
        if not src.is_file(): raise FileNotFoundError(name)
        (stage/name).parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(src,stage/name)
    for name in ['scripts','examples','skills']:
        for f in sorted((ROOT/name).rglob('*')):
            if name=='scripts' and f.name not in {'setup_agent.py','doctor.py','account_probe.py'}:
                continue
            if f.is_file() and '__pycache__' not in f.parts and f.suffix not in ('.pyc','.log'):
                dest=stage/f.relative_to(ROOT);dest.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(f,dest)
    if not (stage/'scripts/account_probe.py').is_file():
        raise FileNotFoundError('build requires scripts/account_probe.py')
    # Relative ASCII launchers avoid embedded user path/codepage dependence.
    for name in ('geminidock.cmd','gemini-app-run.cmd'):
        (stage/name).write_bytes(relative_launcher())
    (stage/'.gde-payload-v1').write_text('GEMINIDOCK-ENHANCED-PAYLOAD-v1',encoding='ascii')
    (stage/'PACKAGE-INFO.txt').write_text(f'{BASE} {VERSION}\nWindows x64 preview | unsigned | live Gemini service unverified\n',encoding='utf-8')
    shutil.copy2(ROOT/'packaging/DEPENDENCIES.json',stage/'DEPENDENCIES.json')
    zip_dir(stage,out/(BASE+'-Portable-x64.zip'))
    if a.makensis:
        manifest, guards, check = uninstall_inputs(stage)
        result=out/(BASE+'-Setup-x64.exe')
        flag='/D' if os.name=='nt' else '-D'
        charset = ['/INPUTCHARSET', 'UTF8'] if os.name=='nt' else ['-INPUTCHARSET', 'UTF8']
        subprocess.run([str(a.makensis),*charset,flag+'PAYLOAD='+str(stage),flag+'UNINSTALL_LIST='+str(manifest),flag+'UNINSTALL_GUARDS='+str(guards),flag+'PAYLOAD_CHECK='+str(check),flag+'OUTPUT='+str(result),str(ROOT/'packaging/setup.nsi')],check=True)
        if not result.is_file() or result.read_bytes()[:2]!=b'MZ': raise ValueError('missing PE installer')
    for f in sorted(out.iterdir()):
        if f.is_file(): print(sha(f),f.name)

if __name__=='__main__': main()
