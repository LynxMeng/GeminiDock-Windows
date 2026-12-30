#!/usr/bin/env python3
"""Stdio MCP server for GeminiDock-Windows — 与原版 macOS 版工具名、参数、返回结构保持一致。

工具：
  dispatch(dir, brief_text, timeout?, timeout_min?, model?, background?, wait_seconds?)
  followup(conv_id, dir, text, timeout?, timeout_min?, model?, background?, wait_seconds?)
  status(all?, task_id?)

零第三方依赖；tools/call 走线程池并发，长任务等待期间 status / ping 立即返回。
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

sys.dont_write_bytecode = True  # also protects direct/persistent interpreter entry points

SCRIPT_DIR = Path(__file__).resolve().parent
CLI_BIN = Path(os.environ.get("GEMINIDOCK_BIN") or os.environ.get("GEMINI_APP_RUN_BIN") or (SCRIPT_DIR / "geminidock.py"))

_STATE_ENV = os.environ.get("GEMINIDOCK_STATE_DIR") or os.environ.get("GEMINI_APP_RUN_STATE_DIR")
if _STATE_ENV and _STATE_ENV.strip():
    STATE_DIR = Path(_STATE_ENV.strip())
elif os.name == "nt":
    STATE_DIR = Path(os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")) / "GeminiDock-Win"
else:
    STATE_DIR = Path.home() / ".local" / "share" / "geminidock-win"

DEFAULT_WAIT_SECONDS = 145.0
BACKGROUND_PROBE_SECONDS = 2.5
MAX_SYNC_WAIT_SECONDS = 165.0
BRIEF_TTL_SECONDS = 86400.0

MAX_RESULT_BYTES = 256 * 1024
MAX_VERIFY_BYTES = 64 * 1024 * 1024  # bounded full-file verification; never hash just the excerpt
MAX_LOG_BYTES = 16 * 1024
MAX_META_BYTES = 256 * 1024
MAX_BRIEF_BYTES = 1024 * 1024
_TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}\Z")

_STDOUT_LOCK = threading.Lock()


# Short-lived receipts let a live stdio session distinguish "not admitted yet"
# from a late admission rejection. Durable accepted tasks use CLI metadata only.
_STARTUP_LOCK = threading.Lock()
_STARTUP: dict = {}


def _remember_startup(tid: str, proc, project: Path, parent: str, log: Path) -> None:
    now = time.monotonic()
    with _STARTUP_LOCK:
        for key, row in list(_STARTUP.items()):
            if now - row[0] > 900:
                _STARTUP.pop(key, None)
        if len(_STARTUP) >= 128:
            _STARTUP.pop(next(iter(_STARTUP)))
        _STARTUP[tid] = (now, proc, project, parent, log)


def _remove_private(*paths: Path) -> None:
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _reap_detached_proc(proc: subprocess.Popen, *paths: Path) -> None:
    try:
        proc.wait()
    finally:
        _remove_private(*paths)


def _spawn_kwargs() -> dict:
    kw: dict = {"stdin": subprocess.DEVNULL}
    if os.name == "nt":
        kw["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    return kw


SERVER_INFO = {"name": "geminidock-win", "version": "0.8.1-preview"}
PROTOCOL_VERSION = "2024-11-05"

TOOLS = [
    {
        "name": "dispatch",
        "description": (
            "使用配置的本机 Gemini 后端派发一个独立的编码/文档/调研任务，"
            "成果写回 <dir>/.gemini-task/<task_id>/result.md。默认最多等待 145 秒，超时未完成则保留后台进程并优雅返回 "
            "running 状态与 task_id/conv_id（不触发客户端 3 分钟报错）；传 background=true 可在 2.5 秒健康检查后立即后台返回。"
            "等待期间可查询 status。maybe_sent=true 表示可能已发送，null 表示未知；不要自动重派。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dir": {"type": "string", "description": "目标项目文件夹绝对路径"},
                "brief_text": {"type": "string", "description": "任务书正文内容（会完整内联进发给 Gemini 的消息）"},
                "timeout": {"type": "number", "description": "后台任务自身总超时（分钟），默认 15", "default": 15},
                "timeout_min": {
                    "type": "number",
                    "description": "可选：显式指定分钟单位的后台总超时（优先于 timeout）",
                },
                "model": {"type": "string", "description": "可选：指定模型名称（实验性）；不传则沿用界面当前模型"},
                "background": {
                    "type": "boolean",
                    "description": "是否异步后台派发（仅短检不阻塞），默认 false",
                    "default": False,
                },
                "wait_seconds": {
                    "type": "number",
                    "description": "同步模式下 MCP 最多等待秒数（默认 145，上限 165；超时不杀任务，转为返回 running）",
                    "default": 145,
                },
            },
            "required": ["dir", "brief_text"],
        },
    },
    {
        "name": "followup",
        "description": (
            "网页端目前不能核实同一账号，不能追问；网页 conv_id 仅作任务引用。仅在已验证的项目及会话上追问。原生任务模式通过上轮结果续接；请使用本轮返回的新 conv_id。默认最多等待 145 秒，超时不杀进程转为返回 running；"
            "传 background=true 可异步后台执行。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conv_id": {"type": "string", "description": "要追问的会话 ID（dispatch 返回的 conv_id）"},
                "dir": {"type": "string", "description": "目标项目文件夹绝对路径"},
                "text": {"type": "string", "description": "追问内容"},
                "timeout": {"type": "number", "description": "后台任务自身总超时（分钟），默认 15", "default": 15},
                "timeout_min": {
                    "type": "number",
                    "description": "可选：显式指定分钟单位的后台总超时（优先于 timeout）",
                },
                "model": {"type": "string", "description": "可选：指定模型名称（实验性）"},
                "background": {
                    "type": "boolean",
                    "description": "是否异步后台派发（仅短检不阻塞），默认 false",
                    "default": False,
                },
                "wait_seconds": {
                    "type": "number",
                    "description": "同步模式下 MCP 最多等待秒数（默认 145，上限 165；超时不杀任务，转为返回 running）",
                    "default": 145,
                },
            },
            "required": ["conv_id", "dir", "text"],
        },
    },
    {
        "name": "status",
        "description": "查看 GeminiDock 任务状态；传入 task_id 时直接返回该任务结构化状态及已完成且 SHA-256 相符的 result.md 摘录。清单仅报告记录状态，不读取正文；maybe_sent=true 或 null 时不要重派。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "all": {"type": "boolean", "description": "是否包含全部历史任务（未传 task_id 时生效）", "default": False},
                "task_id": {"type": "string", "description": "可选，指定任务 ID（如 20261229-093500）或 PID 查询单任务详情与 result.md"},
            },
        },
    },
]


def _cleanup_old_files(folder: Path, max_age_sec: float = BRIEF_TTL_SECONDS) -> None:
    if not folder.is_dir():
        return
    cutoff = time.time() - max_age_sec
    for item in folder.iterdir():
        try:
            if item.is_file() and item.stat().st_mtime < cutoff:
                item.unlink()
        except OSError:
            continue


def _read_json_safe(path: Path) -> dict:
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        with path.open("rb") as file:
            raw = file.read(MAX_META_BYTES + 1)
        if len(raw) > MAX_META_BYTES:
            return {}
        data = json.loads(raw.decode("utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, UnicodeError, ValueError, RecursionError):
        return {}


def _bounded_text(file, limit: int) -> tuple[str, bool]:
    raw = file.read(limit + 1)
    return raw[:limit].decode("utf-8", errors="replace"), len(raw) > limit


def _log_excerpt(path: Path) -> str:
    try:
        with path.open("rb") as file:
            text, cut = _bounded_text(file, MAX_LOG_BYTES)
        return text.strip() + (" …[truncated]" if cut else "")
    except OSError:
        return ""


def _result_path(meta: dict) -> Path:
    # Never open a path printed by a child; metadata must identify its own
    # ordinary result file, without following an out-of-project symlink/junction.
    tid, directory = meta.get("task_id"), meta.get("dir")
    if not isinstance(tid, str) or not _TASK_ID.fullmatch(tid) or not isinstance(directory, str) or not Path(directory).is_absolute():
        raise ValueError("任务记录的项目或任务 ID 无效")
    project = Path(directory)
    if project.resolve(strict=True) != project:
        raise ValueError("项目目录已移动或重定向")
    expected = project / ".gemini-task" / tid / "result.md"
    raw = meta.get("result_path")
    if not isinstance(raw, str) or Path(raw) != expected or expected.resolve() != expected:
        raise ValueError("结果路径不属于该项目任务")
    return expected


def _file_identity(st):
    # Stat the name and handle separately, including NT reparse points/junctions.
    # st_ino / st_dev alone do not detect changes to the same file during a read.
    if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or
            getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("结果不是项目任务的独立普通文件")
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _result_fields(meta: dict) -> dict:
    expected = _result_path(meta)
    if meta.get("status") != "completed":
        # Running files and partial output (including after timeout) were never sealed.
        return {"result_path": str(expected), "result": ""}
    digest = meta.get("result_sha256")
    if (meta.get("exit_code") != 0 or not isinstance(digest, str) or
            not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise ValueError("没有可验证的完成记录和 SHA-256（包括无摘要的旧记录）")
    identity = _file_identity(expected.lstat())
    if not 0 < identity[2] <= MAX_VERIFY_BYTES:
        raise ValueError("结果为空或超过 64 MiB 验证上限")
    flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0) |
             getattr(os, "O_NOFOLLOW", 0))
    h = hashlib.sha256()
    prefix = bytearray()
    count = 0
    # One open handle: the exact bytes used for the excerpt are fed to the hash.
    with os.fdopen(os.open(expected, flags), "rb") as source:
        if _file_identity(os.fstat(source.fileno())) != identity:
            raise ValueError("打开时结果文件已变化")
        while True:
            chunk = source.read(min(65536, identity[2] - count + 1))
            if not chunk:
                break
            count += len(chunk)
            if count > identity[2]:
                raise ValueError("验证时结果文件已增长")
            h.update(chunk)
            if len(prefix) < MAX_RESULT_BYTES:
                prefix.extend(chunk[:MAX_RESULT_BYTES-len(prefix)])
        if (count != identity[2] or h.hexdigest() != digest or
                _file_identity(os.fstat(source.fileno())) != identity or
                _result_path(meta) != expected or _file_identity(expected.lstat()) != identity):
            raise ValueError("任务结果或路径已变化，无法核实 SHA-256")
    fields = {"result_path": str(expected), "result": prefix.decode("utf-8", errors="replace"),
              "result_sha256": digest}
    if count > len(prefix):
        fields["result_truncated"] = True
    return fields


def _task_record(tid: str) -> dict:
    if not _TASK_ID.fullmatch(tid):
        return {}
    record = _read_json_safe(STATE_DIR / "tasks" / (tid + ".json"))
    if tid.startswith("mcp-") and record.get("request_id") != tid[4:]:
        return {}
    return record if record.get("task_id") == tid else {}


def _find_task_by_id(tid: str) -> dict:
    record = _task_record(tid)
    if record or not re.fullmatch(r"[0-9]{1,12}", tid):
        return record
    # Historical status(PID) compatibility only. A reused PID is ambiguous.
    match = {}
    for path in (STATE_DIR / "tasks").glob("*.json"):
        meta = _task_record(path.stem)
        if str(meta.get("pid", "")) == tid:
            if match:
                return {}
            match = meta
    return match


def _correlated_record(tid: str, pid: int, project: Path, parent: str) -> dict:
    meta = _task_record(tid)
    if not meta:
        return {}
    if (meta.get("request_id") != tid[4:] or meta.get("pid") != pid or
            Path(str(meta.get("dir") or "")) != project or meta.get("parent_conv_id") != parent):
        raise ValueError("任务记录与本次请求不匹配，不返回结果")
    return meta


def _payload(fields: dict) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(fields, ensure_ascii=False, indent=2)}]}


def _delivery(meta=None) -> dict:
    # This is an uncertainty flag, not a send receipt. Never infer "not sent"
    # from missing metadata, an exit code, or a worker's stdout/stderr.
    flag = (meta or {}).get("maybe_sent")
    return {"maybe_sent": flag if type(flag) is bool else None, "do_not_resend": True}


def _capabilities(meta: dict) -> dict:
    if meta.get("backend") == "web" and not meta.get("account_binding"):
        return {"followup_supported": False, "followup_reason": "网页端无可信账号绑定，不支持追问"}
    if type(meta.get("followup_supported")) is bool:
        return {"followup_supported": meta["followup_supported"],
                "followup_reason": str(meta.get("followup_reason") or "")}
    return {}


def _failed(message: str, tid="", meta=None, *, status="failed", rc=None) -> dict:
    fields = {"status": status, "error": message, **_delivery(meta)}
    if tid:
        fields["task_id"] = tid
    if rc is not None:
        fields["exit_code"] = rc
    if status == "result_unverified":
        fields["result"] = ""
    return {"isError": True, **_payload(fields)}


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        handle = k32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return ctypes.get_last_error() == 5
        try:
            code = ctypes.c_ulong(0)
            if k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == 259
            return False
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _resolve_timeout_minutes(args: dict) -> float:
    raw = args.get("timeout_min")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raw = args.get("timeout")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return 15.0
    val = float(raw)
    if not math.isfinite(val) or val <= 0:
        raise ValueError("timeout/timeout_min 必须大于 0")
    return val


def _resolve_wait_seconds(args: dict) -> float:
    raw = args.get("wait_seconds")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return DEFAULT_WAIT_SECONDS
    seconds = float(raw)
    if not math.isfinite(seconds):
        raise ValueError("wait_seconds 必须是有限数")
    return seconds


def _require_str_arg(args: dict, key: str) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"缺少必填字符串参数: {key}")
    return val


def _run_dispatch(
    project_dir: str,
    brief_text: str,
    timeout: float,
    conv_id: str = "",
    background: bool = False,
    wait_seconds: float = DEFAULT_WAIT_SECONDS,
    model: str = "",
) -> dict:
    project = Path(project_dir).expanduser().resolve()
    if not project.is_dir():
        raise ValueError("项目目录不存在")
    if len(brief_text.encode("utf-8")) > MAX_BRIEF_BYTES:
        raise ValueError("任务书超过 1 MiB")
    if len(conv_id) > 512:
        raise ValueError("会话 ID 过长")
    briefs_dir = STATE_DIR / "mcp-briefs"
    logs_dir = STATE_DIR / "mcp-logs"
    briefs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    logs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    _cleanup_old_files(briefs_dir)
    _cleanup_old_files(logs_dir)

    request_id = uuid.uuid4().hex
    tid = "mcp-" + request_id
    brief_path = briefs_dir / f"brief-{request_id}.md"
    out_path = logs_dir / f"out-{request_id}.log"
    log_path = logs_dir / f"run-{request_id}.log"
    cmd = [sys.executable, "-I", "-B", "-X", "utf8", str(CLI_BIN), "--dir", str(project), "--brief", str(brief_path), "--timeout", str(timeout)]
    if conv_id:
        cmd.extend(["--conv-id", conv_id])
    if (model or "").strip():
        cmd.extend(["--model", model.strip()])
    env = dict(os.environ, GEMINIDOCK_REQUEST_ID=request_id)
    with brief_path.open("x", encoding="utf-8") as file:
        file.write(brief_text)
    try:
        with out_path.open("xb") as out, log_path.open("xb") as log:
            proc = subprocess.Popen(cmd, stdout=out, stderr=log, env=env, close_fds=True, **_spawn_kwargs())
    except Exception:
        _remove_private(brief_path, out_path)
        raise

    effective_wait = BACKGROUND_PROBE_SECONDS if background else min(max(0.1, float(wait_seconds)), MAX_SYNC_WAIT_SECONDS)
    deadline = time.monotonic() + effective_wait
    rc: int | None = None
    while True:
        rc = proc.poll()
        if rc is not None:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.25, remaining))

    if rc is None:
        # A UUID alone isn't proof that admission succeeded. Wait for an exact
        # request/child/parent/project match before ever claiming "running".
        meta = {}
        probe_end = time.monotonic() + 0.5
        try:
            while time.monotonic() < probe_end:
                rc = proc.poll()
                if rc is not None or _correlated_record(tid, proc.pid, project, conv_id):
                    break
                time.sleep(0.05)
            if rc is None:
                meta = _correlated_record(tid, proc.pid, project, conv_id)
                recorded = meta.get("status")
                if recorded == "completed" and meta.get("conv_id"):
                    try:
                        result = _result_fields(meta)
                    except (ValueError, OSError, RuntimeError) as exc:
                        return _failed(str(exc), tid, meta, status="result_unverified")
                    return _payload({"status": "done", "task_id": tid, "conv_id": meta["conv_id"],
                                     "parent_conv_id": conv_id, **_delivery(meta), **_capabilities(meta), **result})
                if recorded in ("failed", "timeout", "interrupted", "exited"):
                    return _failed(str(meta.get("error") or "任务未完成"), tid, meta,
                                   status=recorded, rc=meta.get("exit_code"))
                stage = "running" if meta else "starting"
                if not meta:
                    _remember_startup(tid, proc, project, conv_id, log_path)
                fields = {
                    "status": stage, "task_id": tid, "pid": proc.pid, **_delivery(meta), **_capabilities(meta),
                    "conv_id": (meta.get("conv_id") or "") if meta else "",
                    "parent_conv_id": conv_id, "result_path": str(_result_path(meta)) if meta else "",
                    "log_path": str(log_path),
                    "message": ("任务已在后台执行，稍后查询 status(task_id=...)；请勿重派。" if meta else
                                "请求尚未登记成功；此 ID 仅供轮询，不是有效会话。若记录始终未出现，请检查运行日志，不要自动重派。"),
                }
                return _payload(fields)
        except (OSError, RuntimeError, ValueError) as exc:
            return _failed(str(exc), tid, meta)
        finally:
            if rc is None:
                threading.Thread(target=_reap_detached_proc, args=(proc, out_path, brief_path), daemon=True).start()

    meta = {}
    try:
        meta = _correlated_record(tid, proc.pid, project, conv_id)
        if rc != 0:
            err = str(meta.get("error") or _log_excerpt(log_path) or _log_excerpt(out_path) or f"exit {rc}")
            return _failed(f"执行失败 (exit {rc}): {err}", tid, meta, rc=rc)
        if not meta or meta.get("status") != "completed" or not meta.get("conv_id"):
            return _failed("子进程未产生可核对的已完成任务及会话记录；不使用输入会话或标准输出来猜测结果", tid, meta)
        try:
            result = _result_fields(meta)
        except (ValueError, OSError, RuntimeError) as exc:
            return _failed(str(exc), tid, meta, status="result_unverified")
        fields = {"status": "done", "task_id": tid, "conv_id": meta["conv_id"],
                  "parent_conv_id": conv_id, **_delivery(meta), **_capabilities(meta), **result}
        if meta.get("model"):
            fields["model"] = str(meta["model"])
        return _payload(fields)
    except (OSError, RuntimeError, ValueError) as exc:
        return _failed(str(exc), tid, meta)
    finally:
        _remove_private(brief_path, out_path)


def _run_status(show_all: bool = False, task_id: str = "") -> dict:
    tid = (task_id or "").strip()
    if tid:
        with _STARTUP_LOCK:
            pending = _STARTUP.get(tid)
            if pending and time.monotonic() - pending[0] > 900:
                _STARTUP.pop(tid, None)
                pending = None
        if pending:
            _, child, project, parent, log = pending
            try:
                meta = _correlated_record(tid, child.pid, project, parent)
            except (ValueError, OSError, RuntimeError) as exc:
                return _failed(str(exc), tid)
            if not meta:
                rc = child.poll()
                if rc is None:
                    return _payload({"status": "starting", "task_id": tid, "pid": child.pid, **_delivery(),
                                     "parent_conv_id": parent, "conv_id": "", "result_path": ""})
                # Check again after poll: metadata may have arrived before exit.
                try:
                    meta = _correlated_record(tid, child.pid, project, parent)
                except (ValueError, OSError, RuntimeError) as exc:
                    return _failed(str(exc), tid)
                if not meta:
                    return _failed(f"任务未登记成功 (exit {rc}): {_log_excerpt(log)}", tid, rc=rc)
            with _STARTUP_LOCK:
                _STARTUP.pop(tid, None)
        else:
            meta = _find_task_by_id(tid)
        if not meta:
            return _failed(f"未找到任务记录：{tid}", tid)
        status_val = str(meta.get("status") or "unknown")
        error_val = str(meta.get("error") or "")
        pid_raw = meta.get("pid")
        try:
            pid_int = int(pid_raw) if pid_raw is not None else 0
        except (TypeError, ValueError):
            pid_int = 0
        if status_val in ("queued", "dispatching", "running") and pid_int > 0 and not _pid_alive(pid_int):
            refreshed = _find_task_by_id(tid)
            if refreshed:
                meta = refreshed
                status_val = str(meta.get("status") or "unknown")
                error_val = str(meta.get("error") or "")
            if status_val in ("queued", "dispatching", "running"):
                status_val = "exited"
                error_val = error_val or "轮询进程已异常退出"
        try:
            result_fields = _result_fields(meta)
        except (ValueError, OSError, RuntimeError) as exc:
            return _failed(str(exc), tid, meta, status="result_unverified")
        payload = {
            "task_id": str(meta.get("task_id") or tid),
            "status": status_val,
            "conv_id": meta.get("conv_id") or "",
            "dir": meta.get("dir") or "",
            "pid": meta.get("pid"),
            "elapsed_sec": meta.get("elapsed_sec"),
            "error": error_val,
            "exit_code": meta.get("exit_code"),
            "parent_conv_id": meta.get("parent_conv_id") or "",
            **_delivery(meta), **_capabilities(meta), **result_fields,
        }
        if meta.get("model"):
            payload["model"] = str(meta["model"])
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}]}

    # Reuse the CLI's read-only task selection, not its human-readable listing.
    # In particular never parse uncertainty from localized text or transmit raw
    # metadata (e.g. account/profile bindings) as a side effect of listing.
    cmd = [sys.executable, "-I", "-B", "-X", "utf8", str(CLI_BIN), "status", "--json"] + (["--all"] if show_all else [])
    with tempfile.TemporaryFile() as output:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                              close_fds=True, timeout=20)
        output.seek(0)
        raw = output.read(MAX_BRIEF_BYTES + 1)
    if proc.returncode or len(raw) > MAX_BRIEF_BYTES:
        return _failed("任务清单不可用或过大；请按 task_id 查询", rc=proc.returncode)
    try:
        listing = json.loads(raw)
        groups = {}
        for key in ("running", "recent"):
            rows = listing[key]
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise ValueError
            groups[key] = [{"task_id": row.get("task_id"), "record_status": row.get("status"),
                            **_delivery(row)} for row in rows]
    except (ValueError, TypeError, KeyError, RecursionError):
        return _failed("任务清单格式无效；请按 task_id 查询")
    return _payload({"status": "listed", "message": "正在运行的任务与最近任务记录；按 task_id 验证结果。",
                     **groups, **_delivery()})


def handle_request(req: dict) -> dict | None:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    if method == "notifications/initialized" or req_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        raw_args = params.get("arguments")
        if raw_args is None:
            args = {}
        elif isinstance(raw_args, dict):
            args = raw_args
        else:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Invalid params: arguments must be an object", "data": _delivery({"maybe_sent": False})}}
        try:
            if name == "dispatch":
                res = _run_dispatch(
                    _require_str_arg(args, "dir"),
                    _require_str_arg(args, "brief_text"),
                    _resolve_timeout_minutes(args),
                    background=bool(args.get("background", False)),
                    wait_seconds=_resolve_wait_seconds(args),
                    model=str(args.get("model") or ""),
                )
            elif name == "followup":
                res = _run_dispatch(
                    _require_str_arg(args, "dir"),
                    _require_str_arg(args, "text"),
                    _resolve_timeout_minutes(args),
                    conv_id=_require_str_arg(args, "conv_id"),
                    background=bool(args.get("background", False)),
                    wait_seconds=_resolve_wait_seconds(args),
                    model=str(args.get("model") or ""),
                )
            elif name == "status":
                res = _run_status(
                    bool(args.get("all", False)),
                    task_id=str(args.get("task_id") or ""),
                )
            else:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown tool: {name}", "data": _delivery({"maybe_sent": False})}}
        except (TypeError, ValueError) as exc:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"Invalid params: {exc}", "data": _delivery()}}
        return {"jsonrpc": "2.0", "id": req_id, "result": res}

    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def _emit_json(payload: dict) -> None:
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    with _STDOUT_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def _dispatch_worker(req: dict) -> None:
    try:
        resp = handle_request(req)
    except Exception as exc:
        req_id = req.get("id")
        if req_id is None:
            return
        resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": f"Internal error: {exc}", "data": _delivery()}}
    if resp is not None:
        _emit_json(resp)


def main() -> int:
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    with (concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="mcp-worker") as pool,
          concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="mcp-status") as queries):
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                _emit_json({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}})
                continue
            if not isinstance(req, dict):
                _emit_json({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}})
                continue
            if req.get("method") == "tools/call":
                params = req.get("params")
                executor = queries if isinstance(params, dict) and params.get("name") == "status" else pool
                executor.submit(_dispatch_worker, req)
            else:
                _dispatch_worker(req)
    return 0


if __name__ == "__main__":
    sys.exit(main())
