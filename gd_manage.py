"""Safe local management commands. Never start a provider by default."""
from __future__ import annotations
import argparse
import importlib.util
import json
import os
import platform
import shutil
import subprocess
import sys
sys.dont_write_bytecode = True  # Never write application-tree caches from a direct launch.
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _run_script(rel: str, args: list[str]) -> int:
    p = ROOT / rel
    if not p.is_file():
        print('缺少管理脚本，请修复安装。', file=sys.stderr)
        return 2
    try:
        return subprocess.run([sys.executable, '-B', '-X', 'utf8', str(p), *args], timeout=120).returncode
    except (OSError, subprocess.TimeoutExpired):
        print('管理操作无法完成或超时；请检查安装环境。', file=sys.stderr)
        return 2


def _state_dir() -> Path:
    custom = os.environ.get('GEMINIDOCK_STATE_DIR') or os.environ.get('GEMINI_APP_RUN_STATE_DIR')
    if custom:
        return Path(custom)
    if os.name == 'nt':
        return Path(os.environ.get('LOCALAPPDATA') or (Path.home()/'AppData'/'Local'))/'GeminiDock-Win'
    return Path.home()/'.local'/'share'/'geminidock-win'


def doctor(args: list[str]) -> int:
    p = argparse.ArgumentParser(prog='geminidock doctor', description='只读本机预检，不打开 Gemini/网页/账号，不进行真实任务。')
    p.add_argument('--backend', choices=['native','web','auto'], default='auto')
    p.add_argument('--skip-check', action='store_true', help='兼容旧参数；默认始终跳过真实调用')
    p.add_argument('--json', action='store_true')
    p.add_argument('--dir', type=Path, help='显式检查一个目录是否存在/可访问（不是 Gemini 授权）')
    import gd_config
    p.add_argument('--agent', action='append', choices=gd_config.AGENTS, help='只核对指定宿主的本安装托管项；不会运行宿主')
    o = p.parse_args(args)
    items=[]
    def record(name, status, detail): items.append(dict(item=name,status=status,detail=detail))
    record('Python','PASS' if sys.version_info >= (3,11) else 'FAIL',platform.python_version())
    record('运行平台','PASS' if os.name=='nt' and platform.machine().lower() in ('amd64','x86_64') else 'WARN',platform.system()+' '+platform.machine())
    missing=[x for x in ('geminidock.py','gd_native.py','gd_account.py','gd_web.py','gd_cdp.py','mcp_server.py','gd_manage.py') if not (ROOT/x).is_file()]
    record('核心文件','FAIL' if missing else 'PASS','缺失: '+','.join(missing) if missing else '全部存在')
    for cmd in ('codex','claude'):
        record(cmd+' CLI','PASS' if shutil.which(cmd) else 'WARN','已发现' if shutil.which(cmd) else '未发现（可选）')
    record('comtypes','PASS' if importlib.util.find_spec('comtypes') else 'WARN','已发现' if importlib.util.find_spec('comtypes') else '缺少（仅 native 需要）')
    if os.name=='nt':
        try:
            import gd_native as native
            installed=native.native_installed()
            record('Gemini Desktop','PASS' if installed else 'WARN','已安装' if installed else '未检测到；可选后端')
            if installed:
                record('Gemini 窗口','PASS' if native.find_main_window() else 'WARN','仅检查窗口是否可发现，不读取界面内容')
        except Exception:
            record('Gemini Desktop','WARN','无法可靠检测；请手工核对官方客户端')
    else: record('Gemini Desktop','UNVERIFIED','仅 Windows 原生可测')
    record('账号/授权/自动化','UNVERIFIED','不会读取登录凭据或执行真实任务；需本人现场核对')
    if o.dir is not None:
        record('指定目录','PASS' if o.dir.is_dir() and os.access(o.dir,os.R_OK) else 'FAIL','仅存在与读取权限，不证明 Gemini 获授权')
    # Test stdio without starting or attaching any provider; finite deadline.
    try:
        msgs=[{'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2024-11-05','capabilities':{},'clientInfo':{'name':'doctor','version':'1'}}},{'jsonrpc':'2.0','method':'notifications/initialized'},{'jsonrpc':'2.0','id':2,'method':'tools/list','params':{}}]
        r=subprocess.run([sys.executable,'-B','-X','utf8',str(ROOT/'mcp_server.py')],input=''.join(json.dumps(m)+'\n' for m in msgs),stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,encoding='utf-8',timeout=15)
        out={m.get('id'):m for m in map(json.loads,r.stdout.splitlines())}
        passed=r.returncode==0 and 'result' in out.get(1,{}) and {t['name'] for t in out.get(2,{}).get('result',{}).get('tools',[])} >= {'dispatch','followup','status'}
        record('MCP 握手','PASS' if passed else 'FAIL','仅 stdio 初始化/工具发现')
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired): record('MCP 握手','FAIL','启动/协议/超时错误')
    try:
        checks = gd_config.registration_statuses(gd_config.Store().read(), o.agent)
        if checks:
            for i, (agent, status) in enumerate(checks, 1):
                record(f'登记 {agent} #{i}', status, {
                    'PASS': '本安装归属、配置位置、实际命令及参数与托管记录相符',
                    'MISSING': '托管配置文件或登记项不存在；未修改',
                    'MISMATCH': '位置、实际配置或归属标记不一致；未修改',
                    'UNVERIFIED': '无法安全读取或解析；未执行配置命令',
                }[status])
            summary = next((st for st in ('MISMATCH','MISSING','UNVERIFIED') if any(v == st for _, v in checks)), 'PASS')
            record('宿主 MCP 配置', summary, f'已核对本安装选定的 {len(checks)} 个托管项；不含宿主运行验证')
        else:
            record('宿主 MCP 配置', 'NOT_CONFIGURED', '所选范围未登记本安装托管项；未读取任何其他宿主配置')
    except Exception:
        record('宿主 MCP 配置','UNVERIFIED','无法安全核对管理台账；未检查其他宿主配置')
    record('宿主实际连接', 'UNVERIFIED', '未启动宿主，未验证宿主加载登记项、连接或工具调用')
    if o.json: print(json.dumps(items,ensure_ascii=False))
    else:
        for row in items: print(f"[{row['status']}] {row['item']}：{row['detail']}")
    # Inability to validate a stored registration is a nonzero diagnostic.
    # Live host/credential checks are intentionally out of scope and do not fail it.
    blocking = any(row['status'] in ('FAIL','MISSING','MISMATCH') or
                   (row['item'] == '宿主 MCP 配置' and row['status'] == 'UNVERIFIED')
                   for row in items)
    return int(blocking)


def logs(args: list[str]) -> int:
    p=argparse.ArgumentParser(prog='geminidock logs',description='只显示日志存在性、大小及时间，不回显任务内容。')
    p.add_argument('--json',action='store_true'); o=p.parse_args(args)
    # Logs may contain historical private data, so never dump their raw text.
    out=[]
    for name in ('geminidock.log','geminidock.log.1','geminidock.log.2','geminidock.log.3'):
        f=_state_dir()/name
        try:
            if f.is_symlink() or not f.is_file(): continue
            s=f.stat();out.append({'file':name,'bytes':s.st_size,'modified':int(s.st_mtime)})
        except OSError: continue
    if o.json: print(json.dumps(out,ensure_ascii=False))
    else:
        for row in out: print(f"{row['file']}：{row['bytes']} 字节")
        if not out: print('无日志。')
        print('不输出历史正文，避免误泄露；详细日志请在本机审查。')
    return 0


def dispatch(argv: list[str]) -> int:
    cmd,*args=argv
    if cmd=='doctor': return doctor(args)
    if cmd=='logs': return logs(args)
    if cmd=='config': return _run_script('scripts/setup_agent.py', ['--list', *args])
    if cmd in ('backup','restore','repair'): return _run_script('scripts/setup_agent.py',['--'+cmd,*args])
    if cmd=='uninstall': return _run_script('uninstall.py',args)
    return 2
