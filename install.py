#!/usr/bin/env python3
"""用户级启动器安装。宿主注册与 PATH 均须显式选择，不联网。"""
from __future__ import annotations

import argparse
import os
import sys
sys.dont_write_bytecode = True  # Never write application-tree caches from a direct launch.
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gd_config as cfg

REPO = Path(__file__).resolve().parent
CLI = REPO / "geminidock.py"
NAMES = ("geminidock.cmd", "gemini-app-run.cmd")


def default_prefix():
    return Path.home() / ".local" / "bin"


SIDECAR = "gd-launch.ps1"


def _cmd_path(value, prefix):
    """ASCII literals are independent of cmd.exe's code page. Never embed Unicode."""
    import ntpath
    from pathlib import PureWindowsPath
    s = str(value)
    if not s or '"' in s or any(ord(ch) < 32 for ch in s):
        raise cfg.Conflict("启动路径含不受支持的字符。")
    # Explicit Windows paths are also used by cross-platform packaging tests.
    pathmod = ntpath if PureWindowsPath(s).drive else os.path
    if not pathmod.isabs(s):
        raise cfg.Conflict("启动器需要绝对程序路径。")
    if prefix is not None:
        try:
            relative = pathmod.relpath(s, str(prefix))
        except ValueError:  # independent Windows drives
            relative = None
        if relative and relative.isascii():
            return '"%~dp0' + relative.replace("/", "\\").replace("%", "%%") + '"'
    if s.isascii():
        return '"' + s.replace("%", "%%") + '"'
    return None


def _powershell_sidecar(python_exe, cli):
    # Source is ASCII. Fixed paths are data, not a PowerShell expression. Native
    # argv is encoded for CommandLineToArgvW; no cmd /c, shell or Invoke-Expression.
    # ProcessStartInfo inherits the wrapper's three standard handles and working dir.
    import base64
    def b64(path):
        return base64.b64encode(str(path).encode("utf8")).decode("ascii")
    script = r"""$ErrorActionPreference = 'Stop'
function FixedPath([string]$b64) {
    return [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b64))
}
function NativeArg([AllowEmptyString()][string]$s) {
    $s = [regex]::Replace($s, '(\\*)"', '${1}${1}\"')
    return '"' + [regex]::Replace($s, '(\\+)$', '${1}${1}') + '"'
}
try {
    $p = New-Object System.Diagnostics.ProcessStartInfo
    $p.UseShellExecute = $false
    $p.FileName = FixedPath 'PYTHON_PATH'
    $all = @('-B', '-X', 'utf8', (FixedPath 'CLI_PATH')) + $args
    $p.Arguments = (($all | ForEach-Object { NativeArg $_ }) -join ' ')
    $child = [Diagnostics.Process]::Start($p)
    try { $child.WaitForExit(); $rc = $child.ExitCode } finally { $child.Dispose() }
    exit $rc
} catch {
    [Console]::Error.WriteLine('GeminiDock launcher could not start the configured runtime.')
    exit 1
}
"""
    return script.replace("PYTHON_PATH", b64(python_exe)).replace("CLI_PATH", b64(cli)).replace("\n", "\r\n").encode("ascii")


def wrapper_files(python_exe, cli, prefix):
    python_cmd, cli_cmd = _cmd_path(python_exe, prefix), _cmd_path(cli, prefix)
    files = {}
    if python_cmd and cli_cmd:
        launch = python_cmd + " -B -X utf8 " + cli_cmd + " %*"
    else:
        # Custom source/prefix on different volumes or with non-ASCII relative
        # components. Respect the machine's PowerShell execution policy; no bypass.
        files[SIDECAR] = _powershell_sidecar(python_exe, cli)
        launch = (r'"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"'
                  r' -NoLogo -NoProfile -NonInteractive -File "%~dp0gd-launch.ps1" %*')
    body = "\r\n".join(("@echo off", "setlocal EnableExtensions DisableDelayedExpansion",
                        'set "ERRORLEVEL="', launch, "exit /b %errorlevel%", ""))
    for name in NAMES:
        files[name] = body.encode("ascii")
    return files


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--prefix", type=Path, default=default_prefix())
    p.add_argument("--add-path", action="store_true", help="追加用户 PATH（仅 Windows）")
    p.add_argument("--agent", action="append", default=[], choices=cfg.AGENTS, help="仅配置显式列出的宿主（可重复）")
    p.add_argument("--dry-run", action="store_true", help="不写文件、不改注册表、不启动宿主")
    args = p.parse_args(argv)
    try:
        if not CLI.is_file() or (args.agent and not (REPO / "mcp_server.py").is_file()):
            raise cfg.Conflict("安装源缺少 CLI 或 MCP 服务。")
        prefix = cfg.guarded(args.prefix.expanduser().absolute())
        wrappers = wrapper_files(sys.executable, CLI, prefix)
        with cfg.transaction(args.dry_run) as plan:
            for name in (*NAMES, SIDECAR):
                plan.wrapper(prefix / name, wrappers.get(name))
            for agent in dict.fromkeys(args.agent):
                plan.host(agent, sys.executable)
            if args.add_path:
                plan.path(prefix)
            ident = plan.execute("install", args.dry_run)
        print("试运行：未写入。" if args.dry_run else "已完成；无需启动任何宿主。备份 ID：" + (ident or "无变更"))
        return 0
    except Exception as exc:
        return cfg.cli_error(exc)


if __name__ == "__main__":
    sys.exit(main())
