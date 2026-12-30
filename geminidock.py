#!/usr/bin/env python3
"""
geminidock.py — GeminiDock-Windows 支持 Gemini 桌面应用和网页端。

用法:
  geminidock --dir <项目文件夹> --brief <任务书.md> [--timeout 分钟] [--attach 文件 ...] [--model 名称]
  geminidock --dir <项目文件夹> --conv-id <会话ID> --brief <追问.md>     # 仅可验证账号的原生任务
  geminidock login          在独立浏览器配置里登录 Gemini（只需一次）
  geminidock native-probe --json  只读原生 UI 预检（不启动客户端或发送）
  geminidock check --backend native  原生 UI 预检（明确指定时允许启动已核验的客户端）
  geminidock status [--all] [--json]
  geminidock close          关闭后台浏览器
  geminidock version

退出码（沿用原版 macOS 版的编号习惯）:
  0 成功；2 参数错误；11 浏览器不可用/未登录/页面异常；13 对话不存在或账号身份、授权无法确认；
  14 发送失败；124 超时；130 中断
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import hashlib
import math
import json
import os
import re
import sys
import tempfile
import time
import uuid
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True  # Direct CLI must not leave unowned files in the app tree.

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

VERSION = "0.8.1-preview"
WEB_FOLLOWUP_REASON = "网页端未提供可验证的账号身份，不支持追问；会话 ID 仅供查看记录。"

# --------------------------------------------------------------------------- #
# 配置（均可用环境变量覆盖）
# --------------------------------------------------------------------------- #


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


BASE_URL = "https://gemini.google.com"
DEBUG_PORT = int(os.environ.get("GEMINIDOCK_PORT", "18766"))
HEADLESS = not _env_flag("GEMINIDOCK_HEADFUL", False)

_STATE_ENV = os.environ.get("GEMINIDOCK_STATE_DIR") or os.environ.get("GEMINI_APP_RUN_STATE_DIR")
if _STATE_ENV and _STATE_ENV.strip():
    STATE_DIR = Path(_STATE_ENV.strip())
elif os.name == "nt":
    STATE_DIR = Path(os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")) / "GeminiDock-Win"
else:
    STATE_DIR = Path.home() / ".local" / "share" / "geminidock-win"

PROFILE_DIR = Path(os.environ.get("GEMINIDOCK_PROFILE_DIR") or (STATE_DIR / "chrome-profile"))
TASKS_DIR = STATE_DIR / "tasks"
LOCK_FILE = STATE_DIR / "dispatch.lock"
LOG_FILE = STATE_DIR / "geminidock.log"

DEFAULT_TIMEOUT_MIN = 15.0
DEFAULT_POLL_SEC = 1.0
MODEL_NAMES_HINT = "如 Fast / Thinking / Pro，或界面显示的模型名（实验性，无法核实则不发送）"


def _reconfigure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def eprint(*args, **kwargs) -> None:
    print(*args, file=sys.stderr, **kwargs)


def log_line(text: str) -> None:
    """Human-readable local stderr; persistent diagnostics use allowlisted fields only."""
    # Raw upstream strings can include prompts, account labels, paths or snippets.
    # Only retain a tiny typed event on disk (including stderr captured by the MCP worker).
    tag = re.match(r"^\[((?:mcp-[a-f0-9]{32}|\d{8}-\d{6}-[a-f0-9]{32}))\]", text)
    event = next((key for word, key in (
        ("MAYBE_SENT", "delivery_uncertain"), ("未预期异常", "unexpected_error"),
        ("失败", "failed"), ("超时", "timeout"), ("被中断", "interrupted"),
        ("提示词已送达", "sent"), ("完成，用时", "completed"), ("开始 ·", "started")
    ) if word in text), "progress")
    row = {"ts": time.time(), "event": event, "task_id": tag[1] if tag else ""}
    if os.environ.get("GEMINIDOCK_REQUEST_ID"):
        eprint("GeminiDock:", event, row["task_id"])
    else:
        eprint(text)
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if LOG_FILE.is_symlink():
            return
        if LOG_FILE.exists() and LOG_FILE.stat().st_size >= 1024 * 1024:
            # Concurrent rotations may omit a diagnostic, never corrupt a task status.
            for pos in (3, 2, 1):
                src = Path(str(LOG_FILE) + f".{pos - 1}") if pos > 1 else LOG_FILE
                if src.exists():
                    os.replace(src, Path(str(LOG_FILE) + f".{pos}"))
        fd = os.open(LOG_FILE, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=True) + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# 状态与工具函数
# --------------------------------------------------------------------------- #


def ensure_state_dirs() -> None:
    for d in (STATE_DIR, TASKS_DIR, STATE_DIR / "mcp-briefs", STATE_DIR / "mcp-logs"):
        d.mkdir(parents=True, exist_ok=True, mode=0o700)


def pid_alive(pid: int) -> bool:
    """跨平台进程存活判断。注意：Windows 上 os.kill(pid, 0) 会直接杀掉进程，绝不能用。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        handle = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED：进程存在但无权限
        try:
            code = ctypes.c_ulong(0)
            if k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == 259  # STILL_ACTIVE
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


def read_json(path: Path) -> dict:
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        with path.open("rb") as stream:
            data = stream.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            return {}
        data = json.loads(data.decode("utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_json(path: Path, data: dict) -> None:
    # Each writer owns its staging file; a status reader sees the old or the new JSON.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + "-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False, indent=2)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


def fmt_duration(sec: float) -> str:
    sec = max(0.0, float(sec))
    if sec < 60:
        return f"{sec:.0f}秒"
    if sec < 3600:
        return f"{sec / 60:.1f}分钟"
    return f"{sec / 3600:.1f}小时"


def create_task_dir(project_dir: Path) -> tuple[str, Path]:
    """Claim the ID in shared state before creating its per-project output directory."""
    request = os.environ.get("GEMINIDOCK_REQUEST_ID", "")
    if request and not re.fullmatch(r"[a-f0-9]{32}", request):
        raise ValueError("无效 MCP request ID")
    ensure_state_dirs()
    task_root = project_dir / ".gemini-task"
    task_root.mkdir(exist_ok=True, mode=0o700)
    if task_root.resolve(strict=True) != project_dir.resolve(strict=True) / ".gemini-task":
        raise ValueError(".gemini-task 必须是项目内实际目录，不接受重定向")
    while True:
        task_id = "mcp-" + request if request else (
            datetime.datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex
        )
        claim = TASKS_DIR / (task_id + ".json")
        try:
            fd = os.open(claim, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            if request:
                raise ValueError("MCP request ID 已被使用；未发送")
            continue
        os.close(fd)
        # A crash before metadata is written leaves at most an inert reservation.
        try:
            (task_root / task_id).mkdir(mode=0o700)
            return task_id, task_root / task_id
        except OSError:
            claim.unlink()
            raise


def _canonical(path) -> str:
    return os.path.normcase(str(Path(path).resolve(strict=True)))


def _save_host_result(path, text):
    # Do not follow a result symlink. Replace the directory entry with a private regular file.
    if path.parent.resolve(strict=True) != path.parent or path.is_symlink():
        raise ValueError("输出路径已被重定向，未写入")
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".result-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp)


def _verified_result(meta, project_dir):
    """Resolve the known result inside this exact project, not a path supplied by a caller."""
    try:
        tid = meta["task_id"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", tid):
            return False
        project = project_dir.resolve(strict=True)
        expected = project / ".gemini-task" / tid / "result.md"
        if (_canonical(meta["dir"]) != _canonical(project) or
                expected.resolve(strict=True) != expected or
                _canonical(meta["result_path"]) != _canonical(expected) or
                not expected.is_file()):
            return False
        if not expected.stat().st_size:
            return False
        # Bind to the completed artifact; missing/modified results are not resumable.
        digest = meta.get("result_sha256") or ""
        return bool(digest and digest == _result_digest(expected))
    except (TypeError, ValueError, KeyError, OSError, RuntimeError):
        return False


def _result_digest(path):
    if path.resolve(strict=True) != path or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError("结果不是此任务独立目录内的普通文件")
    h = hashlib.sha256()
    with path.open("rb") as result:
        for chunk in iter(lambda: result.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _followup_origin(cid, project_dir, backend):
    from gd_web import ConvNotFound

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", cid):
        raise ConvNotFound("会话 ID 格式无效")
    records = [r for r in _task_records() if r.get("conv_id") == cid]
    if not records:
        raise ConvNotFound("找不到此会话的已验证本地记录，请重新派发")
    for record in records:
        if any(not isinstance(record.get(k,""), str) for k in
               ("backend", "dir", "account_binding", "native_mode", "profile_binding")) or (
                type(record.get("binding_version")) is not int or
                not isinstance(record.get("finished_ts", 0), (int, float)) or
                not isinstance(record.get("started_ts", 0), (int, float))):
            raise ConvNotFound("会话绑定记录无效或属于无绑定的旧版本，请重新派发")
    # A reused remote conversation ID must never select another account/project by mtime.
    keys = {(r.get("binding_version"), r.get("backend"), r.get("dir"), r.get("account_binding"),
             r.get("native_mode"), r.get("profile_binding")) for r in records}
    if len(keys) != 1:
        raise ConvNotFound("同一会话指向不一致的账号、项目或模式")
    origin = max(records, key=lambda r: (r.get("finished_ts") or r.get("started_ts") or 0, r["_mtime"]))
    if backend == "web" and origin.get("backend") == "web" and not origin.get("account_binding", "").strip():
        raise ConvNotFound(WEB_FOLLOWUP_REASON)
    if (origin.get("binding_version") != 1 or origin.get("backend") != backend or
            origin.get("status") != "completed" or origin.get("exit_code") != 0 or
            not origin.get("account_binding") or not _verified_result(origin, project_dir)):
        raise ConvNotFound("缺少可验证的同账号、同项目完成记录及原始结果；请重新派发")
    tid = str(origin["task_id"])
    if backend == "native" and cid != "app-" + tid:
        raise ConvNotFound("原生会话与已记录任务不一致")
    if backend == "web" and (cid.startswith("app-") or
            (cid.startswith("local-") and cid != "local-" + tid) or
            origin.get("profile_binding") != _profile_binding()):
        raise ConvNotFound("网页会话与原浏览器配置或本地任务不一致")
    return origin


def _profile_binding():
    # Browser profile identity is additional scoping, never a substitute for account identity.
    p = os.path.normcase(str(PROFILE_DIR.resolve()))
    return hashlib.sha256((BASE_URL + "\0" + p).encode("utf-8")).hexdigest()


def check_result_done(result_path: Path) -> tuple[bool, str]:
    if not result_path.exists() or not result_path.is_file():
        return False, "result.md 尚未生成"
    try:
        text = result_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return False, f"读取 result.md 失败：{exc}"
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False, "result.md 已创建但内容为空"
    last = lines[-1]
    if last.strip("`*_ \t\r") == "DONE":
        return True, "DONE"
    return False, f"result.md 已生成但尚未写完（当前末行：{last[:60]}）"


@contextlib.contextmanager
def _legacy_slot(owner: str, timeout_sec: float, log=eprint):
    """基于 O_EXCL 的跨进程派发锁：同一时刻只允许一个任务占用浏览器。"""
    ensure_state_dirs()
    start = time.monotonic()
    notified = False
    while True:
        try:
            fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            info: dict = {}
            try:
                info = json.loads(LOCK_FILE.read_text(encoding="utf-8") or "{}")
            except Exception:
                info = {}
            holder_pid = int(info.get("pid") or 0)
            stale = False
            if holder_pid and not pid_alive(holder_pid):
                stale = True
            elif not holder_pid:
                try:
                    stale = (time.time() - LOCK_FILE.stat().st_mtime) > 30
                except OSError:
                    stale = False
            if stale:
                with contextlib.suppress(OSError):
                    LOCK_FILE.unlink()
                continue
            if time.monotonic() - start > timeout_sec:
                raise TimeoutError(f"等待派发锁超时（当前占用者：{info.get('owner') or info.get('task_id') or '未知'}）")
            if not notified:
                log(f"浏览器正被另一任务占用（{info.get('task_id') or '未知任务'}），排队等待…")
                notified = True
            time.sleep(0.5)
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"pid": os.getpid(), "owner": owner, "task_id": owner, "since": time.time()}, fh)
        break
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            LOCK_FILE.unlink()


@contextlib.contextmanager
def dispatch_lock(owner: str, timeout_sec: float, log=eprint):
    """OS-owned lock released on crash; serialize potential stale legacy-file reclamation."""
    ensure_state_dirs()
    # This stable inode must never be unlinked while a contender may still hold it.
    with (STATE_DIR / "dispatch.v2.lock").open("a+b") as f:
        f.seek(0, os.SEEK_END)
        if not f.tell():
            f.write(b"0")
            f.flush()
        deadline = time.monotonic() + timeout_sec
        while True:
            f.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (BlockingIOError, PermissionError):
                if time.monotonic() >= deadline:
                    raise TimeoutError("等待派发锁超时，未发送")
                time.sleep(0.1)
        try:
            with _legacy_slot(owner, max(0, deadline - time.monotonic()), log=log):
                yield
        finally:
            f.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_UN)


# --------------------------------------------------------------------------- #
# 提示词构造（Gemini 网页版无法直接读写本地磁盘，所有材料内联进对话）
# --------------------------------------------------------------------------- #


def build_dispatch_prompt(project_dir: Path, task_id: str, brief_text: str, attach: list[str]) -> str:
    attach_note = ""
    if attach:
        names = "、".join(Path(p).name for p in attach)
        attach_note = f"随本次消息一起上传的附件：{names}。请结合附件内容完成任务。\n"
    return (
        "你是宿主程序派发的后台子代理，需要独立完成下面这项位于本机项目目录中的任务。\n"
        "你无法访问该磁盘目录：完成任务所需的全部背景与本任务书都在下面给出，"
        "成果请直接、完整地写在这条回复里，由宿主程序落盘保存为项目的 result.md。\n\n"
        f"项目目录：{project_dir}\n"
        f"任务 ID：{task_id}\n"
        f"{attach_note}\n"
        "========== 任务书 brief.md 开始 ==========\n"
        f"{brief_text.rstrip()}\n"
        "========== 任务书 brief.md 结束 ==========\n\n"
        "执行要求：\n"
        "1. 这是独立的新任务，请忽略任何此前对话的历史内容；只在当前明确授权范围内执行；需要权限、确认或缺少必要输入时请停止并等待用户。\n"
        "2. 直接在回复中输出完整、可直接使用的最终成果（Markdown）。代码要完整可运行，不要用省略号代替。\n"
        "3. 不要输出寒暄、思考过程或过程说明，回复正文即成果本身。\n"
    )


def build_followup_prompt(project_dir: Path, task_id: str, conv_id: str, followup_text: str, attach: list[str]) -> str:
    attach_note = ""
    if attach:
        names = "、".join(Path(p).name for p in attach)
        attach_note = f"随本次消息一起上传的附件：{names}。\n"
    return (
        "【追问 · 同一任务继续】沿用本对话此前的上下文，完成下面的新要求。\n"
        f"项目目录：{project_dir}\n"
        f"任务 ID：{task_id}\n"
        f"{attach_note}\n"
        "========== 追问内容开始 ==========\n"
        f"{followup_text.rstrip()}\n"
        "========== 追问内容结束 ==========\n\n"
        "执行要求：\n"
        "1. 直接在回复中输出本次追问对应的完整最终成果（Markdown），宿主程序会把这条回复保存为新的 result.md。\n"
        "2. 需要权限、确认或缺少必要输入时请停止并等待用户；不必寒暄，代码要完整可运行。\n"
    )


# --------------------------------------------------------------------------- #
# 浏览器会话
# --------------------------------------------------------------------------- #


def build_task_prompt(project_dir: Path, mount_dir: str, task_id: str) -> str:
    """任务模式 + 已连接文件夹的开场指令（沿用原版 macOS 版措辞：让 Gemini 自己读 brief.md、写 result.md）。"""
    proj_canon = os.path.realpath(str(project_dir))
    mount_canon = os.path.realpath(mount_dir) if mount_dir else proj_canon
    if os.path.normcase(mount_canon) == os.path.normcase(proj_canon):
        return (
            f"读 .gemini-task/{task_id}/brief.md 照做（工作目录 {proj_canon}），"
            f"分批写同目录 result.md，每做完一项追加，全部做完最后一行写 DONE；"
            f"回合要结束前先写当前进度（未全部完成不要写 DONE）。"
            f"（独立新任务：忽略本对话此前所有历史消息，仅按本次 brief.md 执行）"
        )
    rel_dir = os.path.relpath(proj_canon, mount_canon).replace("\\", "/")
    rel_task = f"{rel_dir}/.gemini-task/{task_id}"
    return (
        f"项目工作目录是 {rel_dir}（绝对路径 {proj_canon}），仅在该目录内读写。"
        f"读 {rel_task}/brief.md 照做，分批写同目录 {rel_task}/result.md，"
        f"每做完一项追加，全部做完最后一行写 DONE；回合要结束前先写当前进度（未全部完成不要写 DONE）。"
        f"（独立新任务：忽略本对话此前所有历史消息，仅按本次 brief.md 执行）"
    )


def build_task_followup_prompt(project_dir: Path, mount_dir: str, task_id: str, origin_task_id: str = "") -> str:
    """任务模式追问：旧任务会话在完成后已被应用断开文件夹连接，因此新开任务对话，
    并让提示词指向上一次任务目录的 result.md 作为上下文（文件在盘上，上下文不断）。"""
    proj_canon = os.path.realpath(str(project_dir))
    mount_canon = os.path.realpath(mount_dir) if mount_dir else proj_canon
    same = os.path.normcase(mount_canon) == os.path.normcase(proj_canon)
    rel_dir = "" if same else os.path.relpath(proj_canon, mount_canon).replace("\\", "/")
    if origin_task_id:
        prev = f"{rel_dir}/.gemini-task/{origin_task_id}/result.md" if rel_dir else f".gemini-task/{origin_task_id}/result.md"
        head = f"【追问·新一轮任务】这是对上一轮任务（任务 ID：{origin_task_id}）的追问，上一轮结果在 {prev}，需要时请自行读取它了解上下文。\n"
    else:
        head = "【追问·新一轮任务】\n"
    if same:
        return (
            f"{head}请以新一轮任务执行：读 .gemini-task/{task_id}/brief.md 照做（工作目录 {proj_canon}），"
            f"分批写同目录 .gemini-task/{task_id}/result.md，每做完一项追加，全部做完最后一行写 DONE；"
            f"回合要结束前先写当前进度（未全部完成不要写 DONE）。"
            f"（独立新任务：忽略本对话此前所有历史消息，仅按本次 brief 与上一轮结果文件执行）"
        )
    rel_task = f"{rel_dir}/.gemini-task/{task_id}"
    return (
        f"{head}请以新一轮任务执行：项目工作目录是 {rel_dir}（绝对路径 {proj_canon}），仅在该目录内读写。"
        f"读 {rel_task}/brief.md 照做，分批写同目录 {rel_task}/result.md，"
        f"每做完一项追加，全部做完最后一行写 DONE；回合要结束前先写当前进度（未全部完成不要写 DONE）。"
        f"（独立新任务：忽略本对话此前所有历史消息，仅按本次 brief 与上一轮结果文件执行）"
    )


def open_web(page_url_prefix: str):
    """确保浏览器在运行并把调试会话挂到 Gemini 页面。返回 (cdp, web, launched)。"""
    import gd_cdp
    from gd_web import GeminiWeb

    browser, launched = gd_cdp.ensure_browser(DEBUG_PORT, PROFILE_DIR, headless=HEADLESS, start_url="about:blank")
    last_err: Exception | None = None
    for _ in range(3):
        try:
            cdp = gd_cdp.attach_page(DEBUG_PORT, page_url_prefix, create_url=page_url_prefix)
            web = GeminiWeb(cdp, port=DEBUG_PORT, prefix=page_url_prefix)
            return cdp, web, launched
        except Exception as exc:  # 目标可能刚被关掉，重试
            last_err = exc
            time.sleep(0.6)
    raise RuntimeError(f"无法附着到浏览器页面：{last_err}")


def split_attachments(raw: list[str] | None) -> list[str]:
    out: list[str] = []
    for item in raw or []:
        # Preserve legitimate filenames containing a semicolon, with legacy list syntax otherwise.
        raw_path = str(item).strip().strip('"')
        parts = [raw_path] if Path(raw_path).expanduser().is_file() else str(item).split(";")
        for part in parts:
            p = part.strip().strip('"')
            if not p:
                continue
            pp = Path(p).expanduser()
            out.append(str(pp.resolve()))
    return out


# --------------------------------------------------------------------------- #
# 子命令实现
# --------------------------------------------------------------------------- #


_BACKEND_ALIASES = {
    "web": "web", "chrome": "web", "browser": "web",
    "native": "native", "app": "native", "exe": "native", "desktop": "native", "gemini": "native",
}


def requested_backend(raw) -> str:
    val = (raw or os.environ.get("GEMINIDOCK_BACKEND") or "auto").strip().lower()
    if val in ("", "auto"):
        return "auto"
    if val in _BACKEND_ALIASES:
        return _BACKEND_ALIASES[val]
    raise ValueError("未知后端；请明确指定 auto、native 或 web")


def requested_native_mode(raw) -> str:
    """Resolve both sources before choosing a backend. 'auto' cannot cancel a native-only constraint."""
    env = (os.environ.get("GEMINIDOCK_NATIVE_MODE") or "auto").strip().lower() or "auto"
    flag = (raw or "auto").strip().lower()
    if env not in {"auto", "task", "chat"} or flag not in {"auto", "task", "chat"}:
        raise ValueError("未知 native-mode；未发送")
    if flag != "auto" and env not in {"auto", flag}:
        raise ValueError("命令行与 GEMINIDOCK_NATIVE_MODE 的原生模式冲突；请先更正配置，未发送")
    return env if flag == "auto" else flag


def resolve_backend(raw) -> str:
    """auto：装了 Gemini Windows 应用就优先走原生应用（Gemini.exe / UIA），否则走网页版。"""
    req = requested_backend(raw)
    if req != "auto":
        return req
    try:
        from gd_native import native_installed

        if native_installed() and os.environ.get("GEMINIDOCK_NATIVE_DISABLE") != "1":
            return "native"
    except Exception:
        pass
    return "web"


def _run_web(task_id, prompt, attach, conv_id, timeout_sec, args, update, log_line, *, origin=None) -> dict:
    from gd_web import ConvNotFound, WebError

    if conv_id and not origin:
        raise ConvNotFound("追问缺少已验证的原任务记录")
    log_line(f"[{task_id}] 连接 Gemini 网页（{'无头' if HEADLESS else '有头'}模式，端口 {DEBUG_PORT}）…")
    try:
        cdp, web, _ = open_web(f"{BASE_URL}/")
    except Exception as exc:
        raise WebError(f"浏览器不可用：{exc}") from exc
    try:
        # Never navigate to (or upload into) the previous conversation under another identity.
        if origin:
            current = web.account_binding()
            if not isinstance(current, str) or not current.strip() or current != origin.get("account_binding"):
                raise ConvNotFound("无法验证网页当前账号与原任务相同，未打开原会话或发送内容")
        if conv_id and conv_id.startswith("local-"):
            origin_tid = conv_id[len("local-"):]
            log_line(f"[{task_id}] 沿用当前标签页上的对话（本机会话 {conv_id}），校验身份…")
            web.open_existing_conversation(f"任务 ID：{origin_tid}", timeout=min(30.0, timeout_sec))
        elif conv_id:
            log_line(f"[{task_id}] 打开已有对话 {conv_id} 并等待历史加载…")
            web.open_conversation(BASE_URL, conv_id, timeout=min(45.0, timeout_sec))
        else:
            log_line(f"[{task_id}] 新建对话…")
            web.open_new_chat(BASE_URL, timeout=min(45.0, timeout_sec))
        account_binding = web.account_binding()
        if not isinstance(account_binding, str) or (account_binding and not account_binding.strip()):
            raise ConvNotFound("网页账号标识无效，未发送")
        def verify_target():
            if (web.account_binding() != account_binding or
                    (origin and (not account_binding or origin.get("account_binding") != account_binding))):
                raise ConvNotFound("无法验证网页当前账号与原任务相同，未继续")
        verify_target()
        update(status="running", running_at=time.time(), account_binding=account_binding,
               followup_supported=bool(account_binding), followup_reason="" if account_binding else WEB_FOLLOWUP_REASON)

        def on_sent(st: dict) -> None:
            cid = st.get("convId") or st.get("conv_id") or ""
            update(send_observed=True, **({"conv_id": cid} if cid else {}))
            log_line(f"[{task_id}] 提示词已送达" + (f"（conv_id={cid}）" if cid else ""))

        try:
            probe = web.state()
            if probe.get("guest"):
                log_line(f"[{task_id}] 提示：当前 Gemini 为访客模式（未登录）；对话只保留在这个标签页，重启或新建对话后无法找回。")
        except Exception:
            pass
        response = web.ask(
            prompt,
            before_send=verify_target,
            attach=attach,
            model=(args.model or "").strip(),
            timeout_sec=timeout_sec,
            stable_sec=1.6,
            poll_sec=float(args.poll or DEFAULT_POLL_SEC),
            on_sent=on_sent,
            log=lambda m: log_line(f"[{task_id}] {m}"),
        )
        verify_target()
        returned_cid = response.get("conv_id") or ""
        if returned_cid and not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", returned_cid):
            raise WebError("网页返回不可用会话标识，不将其用于续聊")
        return response
    finally:
        with contextlib.suppress(Exception):
            web.cdp.close()


def _native_target(project_dir, want_mode, *, origin=None):
    from gd_native import active_account_key, resolve_mount
    from gd_web import ConvNotFound

    key = active_account_key()
    # Account identity is required even for a new explicit native chat.
    # A missing or ambiguous account must never select another account.
    if not key:
        from gd_account import rejection
        code = rejection()
        detail = {
            "CANDIDATE_ONLY": "已找到配置候选，但没有可信的窗口与记录映射；指定别名不能授权。",
            "BINDING_CHANGED": "本次派发期间账号配置版本或绑定已变化。",
            "CONSTRAINT_MISMATCH": "指定别名与当前配置不符。",
            "CONSTRAINT_CONFLICT": "两个账号别名限制互相冲突。",
            "CHANGED": "读取期间账号配置或记录发生变化。",
            "NO_MATCH": "当前账号没有对应记录。",
            "MULTIPLE_MATCHES": "当前账号对应多条记录。",
        }.get(code, "不能唯一核实当前账号。")
        raise ConvNotFound(f"[{code}] {detail}已停止后续操作。")
    if origin and key != origin.get("account_binding"):
        raise ConvNotFound("当前账号与原任务不同，未发送")
    info = resolve_mount(str(project_dir), expected_binding=key) if want_mode != "chat" else {}
    if info.get("ok") is False:
        raise ConvNotFound("授权记录不可验证，未降级为普通对话")
    mount = info.get("mount_dir") or ""
    mode = "task" if want_mode == "auto" else want_mode
    if mode == "task" and not mount:
        raise ConvNotFound("本账号未授权该项目目录；不能降级为普通对话")
    if mode == "task":
        project, root = _canonical(project_dir), _canonical(mount)
        try:
            inside = os.path.commonpath([project, root]) == root
        except ValueError:  # different Windows drives
            inside = False
        if not inside:
            raise ConvNotFound("已解析的挂载不是本项目或其授权父目录；未发送")
    if origin and (origin.get("native_mode") != mode or
            (mode == "task" and _canonical(mount) != origin.get("mount_binding"))):
        raise ConvNotFound("会话模式或授权目录已变更，未发送")
    return key, mode, _canonical(mount) if mode == "task" else ""


def _run_native(task_id, prompt, attach, conv_id, timeout_sec, args, update, log_line, *, result_path=None, native_task=False, native_mount="", account_binding=None, origin=None) -> dict:
    from gd_native import NativeGemini
    from gd_web import ConvNotFound, PageNotReady, SessionSetupError, WebError

    if attach:
        raise WebError("原生后端不支持 --attach；未发送消息")
    if conv_id and not origin:
        raise ConvNotFound("追问缺少已验证的原任务记录")

    def verify_target():
        target = _native_target(Path(args.dir), "task" if native_task else "chat", origin=origin)
        if target != (account_binding, "task" if native_task else "chat", native_mount):
            raise ConvNotFound("账号、模式或挂载在派发期间变化，未继续")

    verify_target()
    want_model = (
        (args.model or "").strip()
        or (os.environ.get("GEMINIDOCK_MODEL") or "").strip()
        or (os.environ.get("GEMINI_APP_DEFAULT_MODEL") or "").strip()
    )

    log_line(f"[{task_id}] 连接 Gemini 桌面应用（Gemini.exe / UI Automation）…")
    gem = NativeGemini(log=lambda m: log_line(f"[{task_id}] {m}"))
    try:
        gem.connect(launch=True, timeout=45.0)
        verify_target()
    except WebError:
        raise
    except Exception as exc:
        raise WebError(f"Gemini 桌面应用不可用：{exc}") from exc

    def on_sent(st: dict) -> None:
        cid = f"app-{task_id}"
        update(conv_id=cid, send_observed=True)
        log_line(f"[{task_id}] 提示词已送达（conv_id={cid}）")

    try:
        if conv_id and conv_id.startswith("app-"):
            origin_tid = conv_id[len("app-"):]
            if native_task:
                # 任务对话完成后应用会断开该会话的文件夹连接（连接器 SessionComplete → Conversation removed），
                # 原地追问调不动工具；因此新开任务对话，用上一轮 task 目录的 result.md 作为上下文
                log_line(f"[{task_id}] 任务模式追问：新开任务对话，以上一轮任务 {origin_tid} 的 result.md 作为上下文…")
                gem.new_chat(timeout=min(30.0, timeout_sec))
                log_line(f"[{task_id}] 切换到任务模式并附加已连接文件夹 {native_mount} …")
                gem.setup_task_chat(native_mount, expected_binding=account_binding)
            else:
                log_line(f"[{task_id}] 沿用 Gemini 应用内当前对话（{conv_id}），校验身份…")
                gem.verify_fingerprint(f"任务 ID：{origin_tid}", timeout=min(20.0, timeout_sec))
        elif conv_id:
            raise ConvNotFound(
                f"会话 {conv_id} 是网页后端（chrome）产生的句柄，不是原生应用后端的 app-<task_id>；"
                "续聊请加 --backend web，或重新 dispatch 一个 native 任务。"
            )
        else:
            log_line(f"[{task_id}] 在 Gemini 应用中新建对话…")
            gem.new_chat(timeout=min(30.0, timeout_sec))
            if native_task:
                log_line(f"[{task_id}] 切换到任务模式并附加已连接文件夹 {native_mount} …")
                gem.setup_task_chat(native_mount, expected_binding=account_binding)
            else:
                gem.enter_chat_mode()
    except PageNotReady as exc:
        # 新建对话 / 切换任务模式 / 附加文件夹失败 → 对齐原版退出码 12（会话或任务模式异常）
        raise SessionSetupError(str(exc)) from exc

    verify_target()
    model_label = ""
    if want_model:
        log_line(f"[{task_id}] 切换模型 → {want_model} …")
        model_label = gem.set_model(want_model, log=lambda m: log_line(f"[{task_id}] {m}"))
        update(model_label=model_label)
        verify_target()

    update(status="running", running_at=time.time(), ui="native-task" if native_task else "native")
    poll = max(0.3, float(args.poll or DEFAULT_POLL_SEC))
    steer_file = (getattr(args, "steer_file", None) or "").strip()
    if native_task:
        res = gem.ask_task(
            prompt,
            result_path,
            marker=f"任务 ID：{task_id}",
            before_send=verify_target,
            timeout_sec=timeout_sec,
            poll_sec=max(0.5, poll),
            on_sent=on_sent,
            log=lambda m: log_line(f"[{task_id}] {m}"),
            steer_file=steer_file,
        )
    else:
        res = gem.ask(
            prompt,
            before_send=verify_target,
            timeout_sec=timeout_sec,
            stable_sec=2.0,
            poll_sec=poll,
            on_sent=on_sent,
            log=lambda m: log_line(f"[{task_id}] {m}"),
            marker=f"任务 ID：{task_id}",
            steer_file=steer_file,
        )
    verify_target()
    res["conv_id"] = f"app-{task_id}"
    if model_label:
        res["model_label"] = model_label
    conv_title = (getattr(args, "conv_title", None) or "").strip()[:28]
    if conv_title:
        try:
            actual = gem.rename_conversation(conv_title)
            res["conv_title"] = actual
            log_line(f"[{task_id}] 会话已重命名为「{actual}」")
        except Exception as exc:  # noqa: BLE001
            log_line(f"[{task_id}] [警告] 会话重命名失败（不影响任务结果）：{exc}")
    return res


def cmd_models(args) -> int:
    target = requested_backend(getattr(args, "backend", None))
    resolved = resolve_backend(getattr(args, "backend", None))
    if resolved != "native":
        print("models 子命令读取的是 Gemini 桌面应用的模型列表，需要 native 后端（当前解析为 web）。")
        print("可用 --backend native 强制；web 后端的 --model 为实验性最佳努力，不提供列表。")
        return 0
    try:
        from gd_native import NativeGemini
    except Exception as exc:  # noqa: BLE001
        eprint(f"原生后端模块不可用：{exc}")
        return 11
    gem = NativeGemini(log=lambda m: print("  " + m))
    try:
        gem.connect(launch=True, timeout=45.0)
    except Exception as exc:  # noqa: BLE001
        eprint(f"Gemini 桌面应用不可用：{exc}")
        return 11
    try:
        info = gem.list_models()
    except Exception as exc:  # noqa: BLE001
        eprint(f"读取模型列表失败：{exc}")
        return 11
    models = info.get("models") or []
    print(f"当前模型 : {info.get('current') or '-'}")
    if models:
        print("可选模型 : " + " / ".join(models))
    else:
        print("可选模型 : （未能展开模式选择器：请确认 Gemini 应用已打开、桌面已解锁且窗口未被最小化遮挡，然后重试）")
    print("别名     : auto/自动/默认 · helium/日常 · neon/深入 · carbon/代码   （派发时用 --model 指定，如 --model Neon）")
    _ = target
    return 0


def cmd_run(args) -> int:
    try:
        mode = requested_native_mode(getattr(args, "native_mode", None))
        backend = resolve_backend(getattr(args, "backend", None))
        if mode in {"task", "chat"} and backend != "native":
            raise ValueError("明确指定的 native-mode（命令行或环境变量）不能降级到 web 后端；未发送")
        if backend == "web" and any(os.environ.get(k, "").strip() for k in
                                    ("GEMINIDOCK_USER_ALIAS", "GEMINI_APP_RUN_USER_ALIAS")):
            raise ValueError("指定的桌面账号别名无法在网页后端核实，未发送")
    except ValueError as exc:
        eprint(f"错误：{exc}")
        return 2

    scope = contextlib.nullcontext()
    if backend == "native":
        try:
            from gd_account import dispatch_scope
        except ImportError:
            eprint("错误：[ACCOUNT_MODULE_MISSING] 缺少账号核验组件，已停止。")
            return 13
        scope = dispatch_scope()
    with scope:
        return _cmd_run(args, mode, backend)


def _cmd_run(args, mode, backend) -> int:
    from gd_web import ConvNotFound, MaybeSent, NotLoggedIn, PageNotReady, ReplyTimeout, SendFailed, WebError

    project_dir = Path(args.dir).expanduser()
    if not project_dir.is_dir():
        eprint(f"错误：项目目录不存在：{project_dir}")
        return 2
    project_dir = project_dir.resolve()

    brief_path = Path(args.brief).expanduser()
    if not brief_path.is_file():
        eprint(f"错误：任务书文件不存在：{brief_path}")
        return 2
    brief_text = brief_path.read_text(encoding="utf-8-sig", errors="replace").strip()
    if not brief_text:
        eprint(f"错误：任务书为空：{brief_path}")
        return 2

    timeout_min = float(args.timeout) if args.timeout is not None else DEFAULT_TIMEOUT_MIN
    if not math.isfinite(timeout_min) or timeout_min <= 0 or not math.isfinite(args.poll) or args.poll <= 0:
        eprint("错误：--timeout 和 --poll 必须为正有限数值")
        return 2
    timeout_sec = timeout_min * 60.0
    attach = split_attachments(args.attach)
    if args.attach and (not attach or any(not value.strip().strip('"; ') for value in args.attach)):
        eprint("错误：必要附件路径为空，未发送")
        return 2
    for p in attach:
        try:
            if not os.path.isfile(p):
                raise ValueError("不是普通文件")
            with open(p, "rb") as fh:
                fh.read(1)
        except (ValueError, OSError) as exc:
            eprint(f"错误：必要附件无法读取：{p}（{exc}）；未发送")
            return 2
    conv_id = (args.conv_id or "").strip()
    kind = "followup" if conv_id else "dispatch"
    native_task, native_mount, account_binding, native_mode, origin = False, "", "", "", None
    try:
        if backend == "native" and attach:
            raise ValueError("原生后端不支持 --attach；未发送或上传：" + "、".join(Path(p).name for p in attach))
        if conv_id:
            origin = _followup_origin(conv_id, project_dir, backend)
        if backend == "native":
            if origin and mode == "auto":
                mode = origin["native_mode"]
            account_binding, native_mode, native_mount = _native_target(project_dir, mode, origin=origin)
            native_task = native_mode == "task"
        if backend == "web" and not conv_id:
            eprint("提示：当前内置" + WEB_FOLLOWUP_REASON)
        task_id, task_dir = create_task_dir(project_dir)
    except ConvNotFound as exc:
        eprint(f"错误：{exc}")
        return 13
    except (ValueError, OSError, ImportError, AttributeError) as exc:
        eprint(f"错误：{exc}")
        return 2

    (task_dir / "brief.md").write_text(brief_text + "\n", encoding="utf-8")
    if backend == "native" and native_task:
        # 任务模式 + 已连接文件夹：Gemini 自己读 .gemini-task/<id>/brief.md 并写 result.md（与 macOS 原版一致）
        if kind == "followup":
            origin_tid = conv_id[len("app-"):] if conv_id.startswith("app-") else ""
            prompt = build_task_followup_prompt(project_dir, native_mount, task_id, origin_tid) + f"（任务 ID：{task_id}）"
        else:
            prompt = build_task_prompt(project_dir, native_mount, task_id) + f"（任务 ID：{task_id}）"
    else:
        prompt = (
            build_followup_prompt(project_dir, task_id, conv_id, brief_text, attach)
            if kind == "followup"
            else build_dispatch_prompt(project_dir, task_id, brief_text, attach)
        )
    (task_dir / "prompt.md").write_text(prompt, encoding="utf-8")
    result_path = task_dir / "result.md"
    meta_path = TASKS_DIR / f"{task_id}.json"

    started = time.time()
    meta = {
        "task_id": task_id,
        "kind": kind,
        "dir": str(project_dir),
        "task_dir": str(task_dir),
        "brief_path": str(task_dir / "brief.md"),
        "result_path": str(result_path),
        "conv_id": "",
        "parent_conv_id": conv_id,
        "request_id": os.environ.get("GEMINIDOCK_REQUEST_ID", ""),
        "binding_version": 1,
        "backend": backend,
        "native_mode": native_mode,
        "account_binding": account_binding,
        "followup_supported": bool(account_binding),
        "followup_reason": WEB_FOLLOWUP_REASON if backend == "web" else "",
        "mount_binding": native_mount,
        "profile_binding": _profile_binding() if backend == "web" else "",
        "conv_title": (getattr(args, "conv_title", None) or "").strip(),
        "line": (getattr(args, "line", None) or "").strip(),
        "app_tag": (getattr(args, "app_tag", None) or "").strip(),
        "model": (args.model or "").strip(),
        "pid": os.getpid(),
        "status": "queued",
        "queued_at": started,
        "started_ts": started,
        "timeout_min": timeout_min,
        "exit_code": None,
        "error": "",
    }
    save_json(meta_path, meta)

    def update(**kw) -> None:
        # A first terminal snapshot is also the one a synchronous MCP caller can see.
        if kw.get("status") in {"failed", "timeout", "interrupted"} and meta.get("send_observed") is True:
            kw["maybe_sent"] = True
        meta.update(kw)
        save_json(meta_path, meta)

    mode_label = ""
    if backend == "native":
        mode_label = " · 任务模式+文件夹" if native_task else " · 对话模式"
    log_line(f"[{task_id}] {kind} 开始 · 目录 {project_dir} · 后端 {backend}{mode_label}" + (f" · 续聊 {conv_id}" if conv_id else ""))
    rc = 0
    try:
        with dispatch_lock(task_id, timeout_sec + 120, log=log_line):
            update(status="dispatching", dispatched_at=time.time(), backend=backend)
            if origin:
                current = _followup_origin(conv_id, project_dir, backend)
                if current["task_id"] != origin["task_id"]:
                    raise ConvNotFound("排队期间会话关联已变更；未发送")
            if backend == "native":
                res = _run_native(
                    task_id, prompt, attach, conv_id, timeout_sec, args, update, log_line,
                    result_path=result_path, native_task=native_task, native_mount=native_mount,
                    account_binding=account_binding, origin=origin,
                )
            else:
                res = _run_web(task_id, prompt, attach, conv_id, timeout_sec, args, update, log_line, origin=origin)
            reply = (res.get("text") or "").strip()
            if not reply:
                raise SendFailed("Gemini 返回了空回答")
            # 落盘：正文 + 末行 DONE（与原版 result.md 契约一致）。
            # native 任务模式下 result.md 由 Gemini 自己写出（含 DONE），不再重写。
            if not res.get("already_written"):
                _save_host_result(result_path, reply + "\n\nDONE\n")
            elapsed = time.time() - started
            final_conv = (res.get("conv_id") or "").strip()
            if not final_conv:
                # Receipt only: an ID is neither evidence of account identity nor permission to follow up.
                final_conv = f"local-{task_id}" if backend == "web" else f"app-{task_id}"
            update(
                status="completed",
                result_sha256=_result_digest(result_path),
                conv_id=final_conv,
                ui=res.get("ui") or "",
                elapsed_sec=round(elapsed, 1),
                exit_code=0,
                finished_ts=time.time(),
            )
            if res.get("model_note"):
                update(model_note=res["model_note"])
            if res.get("model_label"):
                update(model_label=res["model_label"])
            if res.get("conv_title"):
                update(conv_title=res["conv_title"])
            log_line(f"[{task_id}] 完成，用时 {fmt_duration(elapsed)}，结果 {len(reply)} 字符 → {result_path}")
            print(str(result_path.resolve()))
            return 0
    except ReplyTimeout as exc:
        # ReplyTimeout means submission was attempted; a missing callback is not proof of no send.
        partial = (exc.partial or "").strip()
        if partial:
            with contextlib.suppress(OSError, ValueError):
                _save_host_result(result_path, partial + "\n")
        update(
            status="timeout", maybe_sent=True,
            conv_id=meta.get("conv_id") or "",
            elapsed_sec=round(time.time() - started, 1),
            exit_code=124,
            error=f"等待回答超时（{timeout_min:g} 分钟）" + ("，已保存部分输出" if partial else ""),
            finished_ts=time.time(),
        )
        log_line(f"[{task_id}] {exc}" + (f"；部分结果：{result_path}" if partial else ""))
        eprint("提示：本轮未确认完成，不支持自动重试；请先在应用中检查是否已经发送。")
        return 124
    except ConvNotFound as exc:
        rc = 13
        update(status="failed", elapsed_sec=round(time.time() - started, 1), exit_code=rc, error=str(exc), finished_ts=time.time())
        log_line(f"[{task_id}] 失败：{exc}")
    except NotLoggedIn as exc:
        rc = 11
        update(status="failed", elapsed_sec=round(time.time() - started, 1), exit_code=rc, error=str(exc), finished_ts=time.time())
        log_line(f"[{task_id}] 失败：{exc}")
    except (SendFailed, PageNotReady, WebError) as exc:
        rc = int(getattr(exc, "exit_code", 14) or 14)
        uncertain = isinstance(exc, MaybeSent) or "MAYBE_SENT" in str(exc)
        update(status="failed", elapsed_sec=round(time.time() - started, 1), exit_code=rc,
               error=str(exc), finished_ts=time.time(), **({"maybe_sent": True} if uncertain else {}))
        log_line(f"[{task_id}] 失败：{exc}")
    except TimeoutError as exc:
        rc = 124
        update(status="failed", elapsed_sec=round(time.time() - started, 1), exit_code=rc, error=str(exc), finished_ts=time.time())
        log_line(f"[{task_id}] {exc}")
    except KeyboardInterrupt:
        rc = 130
        update(status="interrupted", elapsed_sec=round(time.time() - started, 1), exit_code=rc, error="用户中断", finished_ts=time.time())
        log_line(f"[{task_id}] 被中断")
    except Exception as exc:  # noqa: BLE001
        rc = 14
        update(status="failed", elapsed_sec=round(time.time() - started, 1), exit_code=rc, error=f"未预期异常：{exc}", finished_ts=time.time())
        log_line(f"[{task_id}] 未预期异常：{exc!r}")
    return rc


def _task_records() -> list[dict]:
    records = []
    if not TASKS_DIR.is_dir():
        return records
    for path in TASKS_DIR.glob("*.json"):
        st = read_json(path)
        if st and st.get("task_id", path.stem) == path.stem:
            st.setdefault("task_id", path.stem)
            try:
                st["_mtime"] = path.stat().st_mtime
            except FileNotFoundError:
                continue
            records.append(st)
    records.sort(key=lambda s: s.get("_mtime", 0), reverse=True)
    return records


def cmd_status(args) -> int:
    records = _task_records()
    running: list[dict] = []
    recent: list[dict] = []
    now = time.time()
    pending = {"queued", "dispatching", "running"}
    for st in records:
        if st.get("status") in pending:
            pid = int(st.get("pid") or 0)
            if not pid_alive(pid):
                # Worker may have atomically written its terminal state between the first
                # read and the liveness check. Only the worker may write its record.
                tid = st["task_id"]
                fresh = read_json(TASKS_DIR / f"{tid}.json")
                if not fresh or fresh.get("task_id", tid) != tid:
                    continue  # removed/replaced record; never resurrect the stale copy
                st = {"task_id": tid, **fresh}
                if st.get("status") in pending:
                    fresh_pid = int(st.get("pid") or 0)
                    if fresh_pid == pid or not pid_alive(fresh_pid):
                        st = dict(st, status="exited", error=st.get("error") or "进程已退出，未记录最终结果")
        (running if st.get("status") in pending else recent).append(st)

    if getattr(args, "json", False):
        out = {
            "running": [{k: v for k, v in s.items() if k != "_mtime"} for s in running],
            "recent": [{k: v for k, v in s.items() if k != "_mtime"} for s in (recent if args.all else recent[:10])],
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if running:
        print(f"正在运行的任务（{len(running)} 个）：")
        for st in running:
            elapsed = fmt_duration(now - float(st.get("dispatched_at") or st.get("started_ts") or now))
            done_flag, detail = check_result_done(Path(st.get("result_path") or "")) if st.get("result_path") else (False, "")
            print(f"  - [{st.get('task_id')}] PID={st.get('pid')} 状态={st.get('status')} 已跑={elapsed} 超时={st.get('timeout_min')}分钟")
            print(f"    目录: {st.get('dir')}  会话: {st.get('conv_id') or '-'}")
            print(f"    结果: {st.get('result_path')} ({'已完成' if done_flag else detail})")
    else:
        print("当前没有正在运行的任务。")

    shown = recent if args.all else recent[:5]
    if shown:
        print(f"\n最近任务记录（显示 {len(shown)} / {len(recent)} 条）：")
        for st in shown:
            dur = fmt_duration(st["elapsed_sec"]) if st.get("elapsed_sec") is not None else "-"
            extra = f" 原因={st['error']}" if st.get("error") else ""
            cid = f" 会话={st['conv_id']}" if st.get("conv_id") else ""
            print(f"  - [{st.get('task_id')}] 状态={st.get('status')} 耗时={dur} 目录={st.get('dir')}{cid}{extra}")
    return 0


_PROBE_WINDOW_STATES = frozenset({
    "ready", "not_running", "no_match", "hidden_only", "minimized", "ambiguous",
    "identity_unverified", "visibility_unknown", "enumeration_failed", "unsupported",
})
# Schema v1: these optional fields are additive. Unknowns must stay null.
_PROBE_MIRROR_FIELDS = (
    "decorated_placeholder_candidate", "editor_text_equals_value",
    "send_controls_clear", "mirrored_placeholder_confirmed",
)
_PROBE_BLANK_FIELDS = (
    "value_readable", "ql_blank", "value_empty", "exact_placeholder",
    "normalized_placeholder", "editor_text_empty", "blank_confirmed", *_PROBE_MIRROR_FIELDS,
)


def _native_ui_probe(*, allow_launch: bool = False) -> dict:
    """Strictly typed shareable metadata. No model, browser, profile, snapshot, or transcript."""
    # All unknown data are null, not false. No generic exception, path, HWND, PID, name,
    # title, alias, COM/pattern value or native error may cross this boundary.
    r = dict(schema_version=1, version=VERSION, scope="native-ui-preflight", ok=False,
             status="uia_query_failed", app_version=None, window_status=None,
             matched_windows=None, visible_windows=None, hidden_windows=None, minimized_windows=None,
             verified_window=None, warmup_requested=False, launch_attempted=False,
             edit_count=None, composer_matched=None, document_count=None, root_webarea_count=None,
             doc_scoped=None, doc_text_readable=None, account_authorization="not_checked", folder_authorization="not_checked",
             task_activity="not_checked", model_call="not_tested")
    r.update(dict.fromkeys(_PROBE_BLANK_FIELDS))
    try:
        import gd_native as n
        if n._user32 is None:
            r.update(status="unsupported", window_status="unsupported")
            return r

        def windows():
            w, h = n.native_window_probe()
            status = w["status"]
            r["window_status"] = status if status in _PROBE_WINDOW_STATES else "enumeration_failed"
            for k in ("matched", "visible", "hidden", "minimized"):
                v = w.get(k)
                r[k + "_windows"] = v if type(v) is int and v >= 0 else None
            return h if r["window_status"] == "ready" else None

        hwnd = windows()
        if r["window_status"] == "unsupported":
            r["status"] = "unsupported"
            return r
        exe = n.app_exe()
        v = n.app_version() if exe else ""
        r["app_version"] = v if isinstance(v, str) and re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,5}){3}", v) else None
        if r["window_status"] == "not_running" and not exe:
            r["status"] = "not_installed"
            return r
        if allow_launch and r["window_status"] == "not_running" and exe:
            # Existing explicit 'check --backend native' launch semantics. Never used by
            # native-probe. connect() enforces PID/PE/visibility/ambiguity itself.
            r["launch_attempted"] = True
            try:
                n.NativeGemini().connect(launch=True, timeout=10)
            except Exception:
                pass  # Reobserve; a still-cold running UI is useful evidence.
            hwnd = windows()
            if r["window_status"] == "not_running":
                r["status"] = "launch_failed"
                return r
        if not hwnd:
            r["status"] = r["window_status"] if r["window_status"] != "ready" else "identity_unverified"
            return r
        if not exe:
            r["status"] = "identity_unverified"
            return r

        a = n.NativeGemini()
        a.uia, a.UIA = n._load_uia()
        a.hwnd = int(hwnd)
        try:
            a.win, a.pid = n._verified_uia_window(a.uia, hwnd, exe)
            a._verified_exe = exe
        except Exception:
            r.update(status="identity_unverified", verified_window=False)
            return r
        r["verified_window"] = True
        edit = a._edit()
        if edit is None:
            # Scope the read-only activation request to this verified window. Never
            # send shortcuts, toggle Narrator, open a page, or inspect another window.
            r["warmup_requested"] = bool(n._warm_scoped_uia(a.uia, a.UIA, a.win))
            for _ in range(3):
                time.sleep(0.2)
                edit = a._edit()
                if edit is not None:
                    break
        r["composer_matched"] = edit is not None
        r["edit_count"] = len(a._find_all(50004))
        docs = a._find_all(50030)
        r["document_count"] = len(docs)
        r["root_webarea_count"] = sum((d.CurrentAutomationId or "") == "RootWebArea" for d in docs)
        if edit is None:
            r["status"] = "composer_unavailable"
            return r
        doc = a._doc()
        r["doc_scoped"] = doc is not None
        if doc is None:
            r["status"] = "document_unbound"
            return r  # Never query a value from an editor outside an identified scope.
        def blank_sample(element):
            raw, flags = a._inspect_blank(element)
            bits = {key: flags[key] if type(flags.get(key)) is bool else None
                    for key in _PROBE_BLANK_FIELDS}
            # Only compare the bounded eligible mirror locally between observations.
            # Never serialize text, even as a digest, prefix, or character count.
            witness = (raw if bits["mirrored_placeholder_confirmed"] is True and
                       type(raw) is str and len(raw) == 10 else None)
            return bits, witness

        first_blank, first_witness = blank_sample(edit)
        r.update(first_blank)

        if windows() != hwnd:
            r.update(status="window_changed", verified_window=False)
            return r
        try:
            same_win, _pid = n._verified_uia_window(a.uia, hwnd, exe, expected_pid=a.pid)
            if not a.uia.CompareElements(a.win, same_win):
                r.update(status="window_changed", verified_window=False)
                return r
        except Exception:
            r.update(status="identity_unverified", verified_window=False)
            return r
        current_edit, current_doc = a._edit(), a._doc()
        if (current_edit is None or current_doc is None or
                not a.uia.CompareElements(edit, current_edit) or not a.uia.CompareElements(doc, current_doc)):
            r.update(status="scope_changed", doc_scoped=False)
            return r
        # Test the same bounded TextPattern capability required before native
        # sends. Discard the single-character result inside the scoped helper;
        # no title, full document or text value appears in this report.
        r["doc_text_readable"] = a._doc_text_readable(current_doc, max_chars=1) is True
        if not r["doc_text_readable"]:
            r["status"] = "document_unreadable"
            return r
        # An unchanged UIA element can hold a NEW draft. Anchor the final
        # blank proof on the resampled editor, not just its element identity.
        last_blank, last_witness = blank_sample(current_edit)
        r.update(last_blank)
        if first_blank != last_blank or first_witness != last_witness:
            r.update(status="blank_changed", blank_confirmed=False)
            return r
        # Don't translate a mismatched producer's "confirmed" bit into a PASS.
        # The original empty TextPattern proof does not require a send-button scan;
        # the narrow nonempty editor mirror does, including the positive control.
        strict = (r["mirrored_placeholder_confirmed"] is not True and
                  r["editor_text_empty"] is True and
                  (r["value_empty"] is True or r["normalized_placeholder"] is True))
        mirrored = (r["editor_text_empty"] is False and r["value_empty"] is False
                    and r["exact_placeholder"] is False and r["normalized_placeholder"] is True
                    and r["app_version"] == "1.29.3.0" and last_witness is not None
                    and all(r[key] is True for key in _PROBE_MIRROR_FIELDS))
        if not (r["blank_confirmed"] is True and r["ql_blank"] is True
                and r["value_readable"] is True and (strict or mirrored)):
            r.update(status="blank_unconfirmed", blank_confirmed=False)
            return r
        r.update(status="ui_preflight_pass", ok=True)
    except Exception:
        r.update(status="uia_query_failed", ok=False)
    return r


def _print_native_probe(report: dict, *, as_json=False) -> int:
    if as_json:
        print(json.dumps(report, ensure_ascii=True, sort_keys=True))
    else:
        fields = (("窗口状态", "window_status"), ("已核实窗口身份", "verified_window"),
                  ("匹配输入框", "composer_matched"), ("RootWebArea 数量", "root_webarea_count"),
                  ("已定位输入框所属文档", "doc_scoped"), ("已验证文档有限查询", "doc_text_readable"),
                  ("已核验无可用发送/停止控件", "send_controls_clear"),
                  ("已确认镜像占位提示", "mirrored_placeholder_confirmed"),
                  ("已证实输入框为空", "blank_confirmed"))
        print(f"GeminiDock-Windows {VERSION} · 原生 UI 预检: {report['status']}")
        for label, key in fields:
            value = report[key]
            if value is None:
                value = "未核实"
            elif isinstance(value, bool):
                value = "是" if value else "否"
            print(f"  {label}: {value}")
        if report['status'] == 'blank_unconfirmed':
            print("  无法证实为空（可能有草稿或控件不支持可核验读取）；不清空、不派发。")
        if report['status'] == 'composer_unavailable':
            print("  请手动打开一个空白新对话后复测；无障碍树冷启动或控件不唯一。")
        if report['status'] == 'document_unbound':
            print("  不能唯一绑定输入框和对话文档；不选取第一个文档。")
        if report['status'] == 'document_unreadable':
            print("  已定位文档，但无法验证有限 TextPattern 查询；不派发。")
        print("  仅观察 UI；账号/文件夹授权、宿主、模型和真实任务均未验证。")
    return 0 if report["ok"] is True else 11


def _check_web(_args) -> int:
    from gd_web import NotLoggedIn
    import gd_cdp

    print(f"  浏览器配置   : {PROFILE_DIR}")
    print(f"  调试端口     : {DEBUG_PORT}（{'存活' if gd_cdp.browser_version(DEBUG_PORT) else '未启动'}）")
    browser = gd_cdp.find_browser()
    if not browser:
        print("  [X] 未找到 Chrome / Edge，请安装 Chrome 或设置 GEMINIDOCK_BROWSER")
        return 11
    print(f"  浏览器       : {browser}")
    print(f"  站点         : {BASE_URL}（{'无头' if HEADLESS else '有头'}模式）")
    try:
        cdp, web, launched = open_web(f"{BASE_URL}/")
    except Exception as exc:
        print(f"  [X] 无法连接浏览器：{exc}")
        return 11
    try:
        web.navigate(f"{BASE_URL}/app")
        try:
            st = web._wait_document(30.0, ("ok",), "检查登录态")
        except NotLoggedIn as exc:
            print(f"  [X] {exc}")
            return 11
        except Exception as exc:
            print(f"  [X] 页面状态异常：{exc}")
            return 11
        ui = st.get("ui") or "unknown"
        if st.get("guest"):
            print(f"  [√] Gemini 网页可用：访客模式（未登录），输入框正常（页面前端：{ui}）")
            print("      访客模式适合临时自检；登录后会话更完整（geminidock login --backend web）。")
        else:
            print(f"  [√] 已登录，Gemini 输入框可用（页面前端：{ui}）")
            print("  网页后端就绪。" + ("（本次新启动了后台浏览器）" if launched else ""))
        return 0
    finally:
        with contextlib.suppress(Exception):
            cdp.close()


def cmd_check(args) -> int:
    target = requested_backend(getattr(args, "backend", None))
    try:
        constraint = requested_native_mode(getattr(args, "native_mode", None))
    except ValueError as exc:
        eprint(str(exc))
        return 2
    if target == "web" and constraint != "auto":
        eprint("原生模式与网页后端冲突；未启动或连接。")
        return 2
    resolved = "native" if constraint != "auto" else resolve_backend(getattr(args, "backend", None))
    if args.close:
        if resolved != "web":
            eprint("--close 仅适用于明确的网页后端")
            return 2
        import gd_cdp
        ok = gd_cdp.close_browser(DEBUG_PORT, profile_dir=PROFILE_DIR)
        print("  已关闭后台浏览器" if ok else "  关闭失败（可手动结束 chrome 进程）")
        return 0 if ok else 11
    if resolved == "native":
        # Do not try Web after a native failure. Explicit native check allows an app
        # launch, while auto-selected native and native-probe only observe.
        return _print_native_probe(_native_ui_probe(allow_launch=(target == "native")), as_json=args.json)
    if args.json:
        eprint("--json 仅支持原生 UI 预检；未启动网页。")
        return 2
    return _check_web(args)


def cmd_login(args) -> int:
    from gd_web import NotLoggedIn
    import gd_cdp

    target = requested_backend(getattr(args, "backend", None))
    if target in ("native", "auto"):
        try:
            from gd_native import NativeGemini, app_exe
        except Exception as exc:  # noqa: BLE001
            eprint(f"原生后端模块不可用：{exc}")
            return 11
        if app_exe():
            print("原生后端：登录就在 Gemini 桌面应用窗口里完成（与浏览器无关）。")
            gem = NativeGemini(log=lambda m: print("  " + m))
            try:
                gem.connect(launch=True, timeout=45.0)
                print("已检测到 Gemini 应用已登录且输入框可用，无需额外操作。")
                return 0
            except NotLoggedIn as exc:
                print(str(exc))
            except Exception as exc:  # noqa: BLE001
                print(f"当前状态：{exc}")
            print("请在弹出的 Gemini 应用窗口里完成 Google 账号登录，检测到输入框后会自动继续（Ctrl+C 取消）…")
            deadline = time.monotonic() + (600 if sys.stdin and sys.stdin.isatty() else 120)
            try:
                while time.monotonic() < deadline:
                    time.sleep(2.0)
                    try:
                        g2 = NativeGemini()
                        g2.connect(launch=False, timeout=3.0)
                        print("登录成功！Gemini 应用输入框已可用，后续派发会直接复用。")
                        return 0
                    except Exception:
                        continue
            except KeyboardInterrupt:
                eprint("已取消")
                return 130
            eprint("未检测到已登录的 Gemini 应用。可重跑 geminidock login --backend native。")
            return 11
        if target == "native":
            eprint("未安装 Gemini 桌面应用，无法进行 native 登录。")
            return 11
        # auto 且未安装应用 → 走网页后端登录

    if not gd_cdp.find_browser():
        eprint("未找到 Chrome / Edge，请先安装 Chrome 或设置 GEMINIDOCK_BROWSER")
        return 11
    # Never close a possibly active session merely because a login was requested.
    if gd_cdp.browser_version(DEBUG_PORT):
        eprint("专用调试端口上已有浏览器。请先确认任务已结束，手动关闭专用实例后再登录。")
        return 11
    try:
        gd_cdp.ensure_browser(DEBUG_PORT, PROFILE_DIR, headless=False, start_url=f"{BASE_URL}/app")
    except Exception as exc:
        eprint(f"启动浏览器失败：{exc}")
        return 11
    print("已打开独立的 Gemini 浏览器窗口（配置目录与日常 Chrome 隔离）。")
    print("请在该窗口里用你的 Google 账号登录 Gemini，登录成功并能看到输入框即可。")
    try:
        cdp = gd_cdp.attach_page(DEBUG_PORT, f"{BASE_URL}/", create_url=f"{BASE_URL}/app")
        from gd_web import GeminiWeb

        web = GeminiWeb(cdp)
        web.navigate(f"{BASE_URL}/app")
    except Exception as exc:
        eprint(f"无法附着登录页面：{exc}")
        return 11

    ok = False
    try:
        if sys.stdin and sys.stdin.isatty():
            try:
                input("登录完成后按回车继续（Ctrl+C 放弃）…")
            except (EOFError, OSError):
                pass
            with contextlib.suppress(Exception):
                web.navigate(f"{BASE_URL}/app")
        # 无论是否等了回车，都给最多 90 秒等待登录态生效（账号头像出现、"登录"按钮消失）
        verify_deadline = time.monotonic() + 90
        while time.monotonic() < verify_deadline:
            st = web.state()
            if st.get("account") == "ok" and not st.get("guest"):
                ok = True
                break
            time.sleep(1.0)
        if not ok and sys.stdin and sys.stdin.isatty():
            eprint("未检测到已登录状态（页面仍显示“登录”入口）。确认登录完成后再按回车重试，或直接重跑 geminidock login。")
    except KeyboardInterrupt:
        eprint("已取消")
        return 130
    finally:
        with contextlib.suppress(Exception):
            cdp.close()

    if ok:
        print("登录成功！凭证已保存在独立配置目录，后续派发会在后台复用。")
        return 0
    eprint("登录未完成。可重新运行 geminidock login 再试。")
    return 11


def _find_task_by_conv(conv_id: str) -> dict:
    """按 conv_id（app-<tid>、local-<tid>、task_id 或裸 tid）查找任务元数据。"""
    cid = (conv_id or "").strip()
    if not cid:
        return {}
    for meta in _task_records():
        tid = str(meta.get("task_id") or "")
        known = {str(meta.get("conv_id") or ""), tid}
        if cid in known:
            return meta
    return {}


def cmd_resolve_mount(args) -> int:
    if not args.dir:
        eprint("错误：resolve-mount 必须指定 --dir <项目文件夹>")
        return 2
    try:
        from gd_native import resolve_mount

        data = resolve_mount(args.dir)
    except Exception as exc:  # noqa: BLE001
        eprint(f"解析失败：{exc}")
        return 11
    if getattr(args, "json", False):
        print(json.dumps(data, ensure_ascii=False))
        return 0 if data.get("ok") else 13
    if not data.get("ok"):
        eprint("不能唯一核实当前账号；未查询其他账号目录")
        return 13
    active = data.get("active_user_alias")
    if active:
        print(f"当前账号: {active}")
    print(f"目标目录: {data.get('target_dir')}")
    print(f"匹配方式: {data.get('folder_mode')}")
    print(f"挂载目录: {data.get('mount_dir') or '（无，需先在 Gemini 应用任务模式里连接父目录）'}")
    return 0


def cmd_setup_roots(args) -> int:
    try:
        from gd_native import connected_mounts, resolve_mount
    except Exception as exc:  # noqa: BLE001
        eprint(f"原生挂载模块不可用：{exc}")
        return 11
    roots = list(getattr(args, "roots", None) or [])
    if not roots:
        mounts = connected_mounts()
        if not mounts:
            eprint("[geminidock] 当前账号没有已连接文件夹；请在 Gemini 应用任务模式里连接父目录。")
            return 13
        for m in mounts:
            print(f"[geminidock] 已连接父目录：{m}")
        print("说明：Windows 版不会自动弹出系统文件夹选择框；新增目录请在 Gemini 应用 → 任务模式 → 文件夹 → 添加新文件夹 中完成。")
        return 0
    failed = 0
    for raw in roots:
        target = Path(raw).expanduser()
        if not target.exists() or not target.is_dir():
            eprint(f"[geminidock] 目录不存在：{target}")
            failed += 1
            continue
        data = resolve_mount(str(target))
        mode = data.get("folder_mode")
        if mode in ("exact", "parent"):
            print(f"[geminidock] 父目录就绪：{target} (mode={mode}, mount={data.get('mount_dir')})")
        else:
            eprint(f"[geminidock] 目录未连接：{target}（请在 Gemini 应用任务模式里连接该目录或其父目录）")
            failed += 1
    return 0 if failed == 0 else 13


def cmd_connect_folder(args) -> int:
    if not args.dir:
        eprint("错误：connect-folder 必须指定 --dir <父目录>")
        return 2
    target = Path(args.dir).expanduser()
    if not target.exists() or not target.is_dir():
        eprint(f"错误：目录不存在或不是文件夹：{target}")
        return 2
    try:
        from gd_native import resolve_mount

        data = resolve_mount(str(target))
    except Exception as exc:  # noqa: BLE001
        eprint(f"解析失败：{exc}")
        return 11
    mode = data.get("folder_mode")
    if mode == "exact":
        print(f"[geminidock] 目录已连接：{target} (mode=exact, mount={data.get('mount_dir')})")
        return 0
    if mode == "parent":
        print(f"[geminidock] 目标已被已连接父目录覆盖：{target} (mode=parent, mount={data.get('mount_dir')})")
        return 0
    eprint("[geminidock] 该目录尚未连接。Windows 版无法自动操作系统文件夹选择框，请手动完成一次授权：")
    eprint("  1) 打开 Gemini 桌面应用 → 任务模式 → 点击输入区「文件夹」→「添加新文件夹」")
    eprint(f"  2) 选择目录：{target.resolve()}")
    eprint("  3) 重新运行：geminidock check 或 geminidock resolve-mount --dir <目录>")
    return 13


def cmd_read_model(args) -> int:
    resolved = resolve_backend(getattr(args, "backend", None))
    if resolved != "native":
        info = {"model_readable": False, "model_tier": "", "message": "web 后端不支持读取模型档位（仅 native 桌面应用支持）"}
        print(json.dumps(info, ensure_ascii=False))
        return 1
    try:
        from gd_native import NativeGemini
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"model_readable": False, "model_tier": "", "message": f"原生后端不可用：{exc}"}, ensure_ascii=False))
        return 1
    gem = NativeGemini(log=lambda m: None)
    try:
        gem.connect(launch=True, timeout=45.0)
        tier = gem.current_model()
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"model_readable": False, "model_tier": "", "message": f"读取当前模型失败：{exc}"}, ensure_ascii=False))
        return 1
    if tier:
        print(json.dumps({"model_readable": True, "model_tier": tier, "message": ""}, ensure_ascii=False))
        return 0
    print(json.dumps({"model_readable": False, "model_tier": "", "message": "未能从界面读到当前模型"}, ensure_ascii=False))
    return 1


def cmd_dump(args) -> int:
    payload: dict = {
        "version": VERSION,
        "state_dir": str(STATE_DIR),
        "backend": resolve_backend(getattr(args, "backend", None)),
        "tasks_dir": str(TASKS_DIR),
        "recent_tasks": [],
        "running_tasks": [],
    }
    for meta in _task_records()[:10]:
        row = {k: meta.get(k) for k in ("task_id", "kind", "status", "conv_id", "dir", "result_path", "exit_code", "elapsed_sec", "error")}
        payload["recent_tasks"].append(row)
        if meta.get("status") in ("queued", "dispatching", "running"):
            payload["running_tasks"].append(meta.get("task_id"))
    try:
        from gd_native import (
            account_alias,
            app_exe,
            app_version,
            connected_mounts,
            find_main_window,
            native_installed,
        )

        payload["native"] = {
            "installed": native_installed(),
            "exe": str(app_exe()) if app_exe() else "",
            "version": app_version(),
            "window_found": find_main_window() is not None,
            "account_alias": account_alias(),
            "connected_mounts": connected_mounts(),
        }
    except Exception as exc:  # noqa: BLE001
        payload["native"] = {"error": str(exc)}
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def cmd_dismiss_backup_prompt(args) -> int:
    _ = args
    print(json.dumps({"ok": True, "backup_skipped": False, "message": "Windows 版 Gemini 应用无备份上限提示卡片，无需处理"}, ensure_ascii=False))
    return 0


def cmd_conv_health(args) -> int:
    cid = (getattr(args, "conv_id", None) or "").strip()
    if not cid:
        eprint("错误：conv-health 需要 --conv-id <会话ID>")
        return 2
    meta = _find_task_by_conv(cid)
    if not meta:
        data = {"ok": False, "code": 18, "conv_id": cid, "message": "未找到对应会话/任务记录，无法追问，请改用新派", "status": {}}
        healthy, code = False, 18
    else:
        st = str(meta.get("status") or "")
        if st == "completed":
            try:
                origin = _followup_origin(cid, Path(meta["dir"]), meta.get("backend"))
                if origin["backend"] == "native":
                    _native_target(Path(meta["dir"]), origin["native_mode"], origin=origin)
                # This is only a local precheck; UI/session identity is checked again before delivery.
                healthy, code, msg = True, 0, "本地记录有效；发送前仍须核实当前会话身份"
            except Exception:
                healthy, code, msg = False, 18, "无可验证的原任务、结果或账号绑定，请重新派发"
        elif st in ("queued", "dispatching", "running"):
            healthy, code, msg = False, 18, "原会话仍在运行中，无法追问，请改用新派"
        else:
            healthy, code, msg = False, 18, f"原会话不健康（上次状态：{st or 'unknown'}），建议改用新派"
        status = {k: meta.get(k) for k in ("task_id", "kind", "status", "conv_id", "dir", "result_path", "elapsed_sec", "exit_code", "error", "model_label") if k in meta}
        data = {"ok": healthy, "code": code, "conv_id": cid, "message": msg, "status": status}
    if getattr(args, "json", False):
        print(json.dumps(data, ensure_ascii=False))
    elif not healthy:
        eprint(f"错误：{data['message']}")
    else:
        print("ok")
    return 0 if healthy else code


def cmd_conv_activity(args) -> int:
    cid = (getattr(args, "conv_id", None) or "").strip()
    if not cid:
        eprint("错误：conv-activity 需要 --conv-id <会话ID>")
        return 2
    meta = _find_task_by_conv(cid)
    if not meta:
        print(json.dumps({"ok": False, "conv_found": False, "conv_id": cid, "message": "未找到对应会话/任务记录"}, ensure_ascii=False))
        return 1
    st = str(meta.get("status") or "")
    elapsed = meta.get("elapsed_sec")
    if elapsed is None and meta.get("started_ts"):
        elapsed = round(time.time() - float(meta["started_ts"]), 1)
    data = {
        "ok": True,
        "conv_found": True,
        "conv_id": cid,
        "task_id": meta.get("task_id"),
        "status": st,
        "in_progress": st in ("queued", "dispatching", "running"),
        "needs_attention": False,
        "elapsed_sec": elapsed,
        "result_path": meta.get("result_path") or "",
        "exit_code": meta.get("exit_code"),
        "error": meta.get("error") or "",
    }
    print(json.dumps(data, ensure_ascii=False))
    return 0


def cmd_rename_conv(args) -> int:
    cid = (getattr(args, "conv_id", None) or "").strip()
    title = ((getattr(args, "title", None) or getattr(args, "conv_title", None) or "")).strip()[:28]
    if not cid or not title:
        eprint("错误：rename-conv 需要 --conv-id 和 --title")
        return 2
    meta = _find_task_by_conv(cid)
    if not meta:
        print(json.dumps({"ok": False, "error": f"未找到会话 {cid} 对应的任务记录"}, ensure_ascii=False))
        return 14
    old_title = str(meta.get("conv_title") or "").strip()
    try:
        from gd_native import NativeGemini
        project = Path(meta["dir"])
        origin = _followup_origin(cid, project, "native")
        if not old_title:
            raise ValueError("缺少可核实的原标题，不按侧栏顺序重命名")
        with dispatch_lock("rename", 15):
            _native_target(project, origin["native_mode"], origin=origin)
            gem = NativeGemini(log=lambda m: None)
            gem.connect(launch=False, timeout=15.0)
            gem.verify_fingerprint(f"任务 ID：{origin['task_id']}", timeout=4)
            _native_target(project, origin["native_mode"], origin=origin)
            actual = gem.rename_conversation(title, old_title=old_title)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc), "conv_id": cid}, ensure_ascii=False))
        return 14
    meta_path = TASKS_DIR / f"{meta.get('task_id')}.json"
    with contextlib.suppress(OSError):
        fresh = read_json(meta_path) or {}
        fresh["conv_title"] = actual
        save_json(meta_path, fresh)
    print(json.dumps({"ok": True, "conv_id": cid, "title": actual, "conv_title": actual}, ensure_ascii=False))
    return 0


def cmd_pool_status(args) -> int:
    _ = args
    print("当前没有会话复用池记录（Windows 版为单窗口模型：任务模式每次派发/追问自动新建对话并附加文件夹，不维护持久复用槽位）。")
    return 0


def cmd_pool_free(args) -> int:
    if not args.dir:
        eprint("错误：pool-free 必须指定 --dir <项目文件夹>")
        return 2
    try:
        from gd_native import resolve_mount

        data = resolve_mount(args.dir)
    except Exception as exc:  # noqa: BLE001
        eprint(f"解析失败：{exc}")
        return 11
    mounted = data.get("folder_mode") in ("exact", "parent") and bool(data.get("mount_dir"))
    running = [
        m for m in _task_records()
        if m.get("status") in ("queued", "dispatching", "running") and pid_alive(int(m.get("pid") or 0))
    ]
    if not mounted:
        payload = {
            "ok": False, "free_count": 0, "busy_count": 0, "total_for_mount": 0,
            "folder_mode": data.get("folder_mode", "unconnected"), "mount_dir": "",
            "target_dir": data.get("target_dir", ""), "free_conv_ids": [],
        }
        print(json.dumps(payload, ensure_ascii=False) if getattr(args, "json", False) else f"idle=0 total=0 mount=(未连接) target={payload['target_dir']}")
        return 1
    busy = 1 if running else 0
    free = 0 if running else 1
    payload = {
        "ok": bool(free), "free_count": free, "busy_count": busy, "total_for_mount": 1,
        "folder_mode": data.get("folder_mode"), "mount_dir": data.get("mount_dir", ""),
        "target_dir": data.get("target_dir", ""), "free_conv_ids": ["single-slot"] if free else [],
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(f"idle={free} busy={busy} total=1 mount={payload['mount_dir']}")
    return 0 if free else 1


def cmd_prepare_pool(args) -> int:
    if not args.dir:
        eprint("错误：prepare-pool 必须指定 --dir <父目录>")
        return 2
    target = Path(args.dir).expanduser()
    if not target.exists() or not target.is_dir():
        eprint(f"错误：目录不存在或不是文件夹：{target}")
        return 2
    try:
        from gd_native import resolve_mount

        data = resolve_mount(str(target))
    except Exception as exc:  # noqa: BLE001
        eprint(f"解析失败：{exc}")
        return 11
    mode = data.get("folder_mode")
    if mode in ("exact", "parent"):
        print(
            f"[geminidock] 目录已连接（mount={data.get('mount_dir')}, mode={mode}）。"
            "Windows 版任务模式每次派发/追问会自动新建对话并附加文件夹，无需预建复用槽位（--count 忽略）。"
        )
        return 0
    eprint(f"[geminidock] 目录未连接：{target}；请先在 Gemini 应用任务模式里连接该目录或其父目录。")
    return 13


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="geminidock",
        description="GeminiDock-Windows 通过 UI Automation 驱动本机 Gemini 桌面应用（或 Chrome 驱动网页版），把 Gemini 变成后台子代理（CLI + MCP）",
    )
    p.add_argument("command", nargs="?", help=(
        "子命令：login / check / native-probe / doctor / status / close / version / config / backup / restore / repair / logs / uninstall / models / resolve-mount / setup-roots / "
        "connect-folder / read-model / dump / conv-health / conv-activity / pool-status / pool-free / "
        "prepare-pool / dismiss-backup-prompt（省略则为派发任务）"
    ))
    p.add_argument("roots", nargs="*", help="配合 setup-roots 使用：要检查/准备的父目录列表（省略则检查已连接目录）")
    p.add_argument("--dir", help="项目文件夹路径（派发/追问的目标目录）")
    p.add_argument("--brief", help="任务书文件路径（追问时即追问内容文件）")
    p.add_argument("--conv-id", help="在可验证账号的原生任务中追问；当前网页端无法验证账号，不支持追问")
    p.add_argument("--backend", help="后端：native（Gemini.exe 桌面应用 + UI Automation）或 web（Chrome 驱动 gemini.google.com）；默认 auto（优先 native；指定 task/chat 时不会转 web）")
    p.add_argument("--native-mode", choices=["auto", "task", "chat"], help="native 后端模式：task=任务模式+已连接文件夹（Gemini 自己读写项目文件）；chat=普通对话；auto=新建原生任务需已授权目录；无挂载则停止，不转聊天。task/chat 与相反的环境设置冲突时停止")
    p.add_argument("--model", help="指定模型：native 支持 自动/Helium/Neon/Carbon（或其别名 auto/helium/neon/carbon，如 --model Neon）；web 需可验证的匹配；也可用 models 子命令查看可选列表")
    p.add_argument("--attach", action="append", help="随消息上传的附件路径，可重复或用分号分隔")
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_MIN, help="等待回答的总超时（分钟，默认 15）")
    p.add_argument("--poll", type=float, default=DEFAULT_POLL_SEC, help="轮询间隔秒数（默认 1）")
    p.add_argument("--conv-title", help="派发/追问完成后把侧栏对话重命名为该标题（≤28 字；同时写入任务元数据）")
    p.add_argument("--title", help="配合 rename-conv 使用：新的侧栏对话标题（≤28 字）")
    p.add_argument("--steer-file", help="中途插话信号文件路径：运行期间写入非空文本即可停止当前生成并发送新指令（消费后删除该文件）")
    p.add_argument("--line", help="记录到任务元数据的线名")
    p.add_argument("--app-tag", help="记录到任务元数据的 4 位短编号")
    p.add_argument("--count", type=int, default=1, help="配合 prepare-pool 使用（Windows 版忽略：无需预建复用槽位）")
    p.add_argument("--allow-folder-menu", action="store_true", help="兼容原版参数（Windows 版忽略）")
    p.add_argument("--allow-open-panel", action="store_true", help="兼容原版参数（Windows 版忽略）")
    p.add_argument("--all", action="store_true", help="配合 status：显示全部历史记录")
    p.add_argument("--json", action="store_true", help="配合 status/resolve-mount/conv-health/pool-free 等：输出 JSON")
    p.add_argument("--close", action="store_true", help="配合 check：检查完关闭后台浏览器")
    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "native-probe":
        # Dedicated grammar: reject dispatch/action flags, and bypass optional
        # debug file writes and unrelated provider configuration completely.
        _reconfigure_stdio()
        p = argparse.ArgumentParser(prog="geminidock native-probe", description="只读 UI 预检；不启动、不发送、不输出对话文本。退出码 0 仅表示 UI 预检通过，11 表示未能确认。")
        p.add_argument("--json", action="store_true")
        probe_args = p.parse_args(argv[1:])
        return _print_native_probe(_native_ui_probe(), as_json=probe_args.json)
    if "check" not in argv and os.environ.get("GEMINIDOCK_DEBUG_STACK"):
        # 排查用：设为 1 打到 stderr，设为文件路径则追加到该文件；每 8 秒 dump 全部线程栈
        import faulthandler

        target = os.environ["GEMINIDOCK_DEBUG_STACK"]
        stream = sys.stderr
        if target not in ("1", "true", "yes"):
            try:
                stream = open(target, "a", encoding="utf-8")
            except OSError:
                stream = sys.stderr
        faulthandler.dump_traceback_later(8, repeat=True, file=stream)
    _reconfigure_stdio()
    parser = build_parser()
    if argv and argv[0] in {"doctor", "config", "backup", "restore", "repair", "logs", "uninstall"}:
        from gd_manage import dispatch
        return dispatch(argv)
    args = parser.parse_args(argv)
    try:
        requested_backend(getattr(args, "backend", None))
    except ValueError as exc:
        eprint(f"错误：{exc}")
        return 2
    configured_origin = os.environ.get("GEMINIDOCK_BASE_URL", BASE_URL).strip().rstrip("/")
    if configured_origin != BASE_URL:
        eprint("错误：仅允许官方 Gemini 来源；未启动浏览器或发送内容")
        return 2

    cmd = (args.command or "").lower()
    if cmd in ("version", "-v", "--version"):
        print(f"geminidock {VERSION}")
        return 0
    if cmd in ("login", "auth"):
        return cmd_login(args)
    if cmd in ("check", "doctor"):
        return cmd_check(args)
    if cmd in ("status", "ps"):
        return cmd_status(args)
    if cmd in ("models", "model"):
        return cmd_models(args)
    if cmd in ("read-model",):
        return cmd_read_model(args)
    if cmd in ("resolve-mount",):
        return cmd_resolve_mount(args)
    if cmd in ("setup-roots",):
        return cmd_setup_roots(args)
    if cmd in ("connect-folder",):
        return cmd_connect_folder(args)
    if cmd in ("dump",):
        return cmd_dump(args)
    if cmd in ("dismiss-backup-prompt",):
        return cmd_dismiss_backup_prompt(args)
    if cmd in ("conv-health",):
        return cmd_conv_health(args)
    if cmd in ("conv-activity",):
        return cmd_conv_activity(args)
    if cmd in ("rename-conv",):
        return cmd_rename_conv(args)
    if cmd == "pool-status":
        return cmd_pool_status(args)
    if cmd == "pool-free":
        return cmd_pool_free(args)
    if cmd in ("prepare-pool",):
        return cmd_prepare_pool(args)
    if cmd in ("close", "quit", "stop"):
        import gd_cdp

        ok = gd_cdp.close_browser(DEBUG_PORT, profile_dir=PROFILE_DIR)
        print("已关闭后台浏览器" if ok else "后台浏览器未运行或关闭失败")
        return 0 if ok else 11
    if cmd and cmd not in ("run", "dispatch", "followup"):
        eprint(f"未知子命令：{args.command}")
        parser.print_help(sys.stderr)
        return 2

    if cmd == "followup" and not (args.conv_id or "").strip():
        eprint("错误：followup 必须带 --conv-id")
        return 2
    if not args.dir or not args.brief:
        eprint("错误：派发任务必须同时指定 --dir <项目文件夹> 与 --brief <任务书文件>；子命令见 geminidock --help（check / login / status / resolve-mount / ...）。")
        parser.print_help(sys.stderr)
        return 2
    return cmd_run(args)


if __name__ == "__main__":
    sys.exit(main())
