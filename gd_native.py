"""gd_native.py — 驱动官方 Windows 版 Gemini 桌面应用（Electron，Gemini.exe）的 UIA 后端。

原理：Windows UI Automation（UIA，对应 macOS 的 AXUIElement）。
  · 读取：Document 的 TextPattern 取整页文本；枚举 Button/Hyperlink 识别“发送 / 停止回答 / 发起新对话”。
  · 输入：实测 Chromium 对 contenteditable 的 UIA ValuePattern.SetValue 异步且不可靠，
    因此采用「窗口短暂前置 → 聚焦输入框 → SendInput Unicode 键入 → Enter 发送 → 恢复原前台窗口/最小化状态」。
  · 应用原因：Gemini.exe 启动时主动拒绝 remote-debugging-port / inspect / no-sandbox 等调试开关
    （见 app.asar src/main.js 的开关黑名单），所以 Electron 的 CDP 不可用，UIA 是唯一正路。

依赖：comtypes（纯 Python 包）。由操作者在同一 Python 环境显式安装；运行时不联网安装。
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes as wt
import hashlib
import importlib
import json
import ntpath
import os
import re
import subprocess
import sys
import tempfile
import types
import time
from pathlib import Path

from gd_web import ConvNotFound, MaybeSent, NotLoggedIn, PageNotReady, ReplyTimeout, SendFailed, WebError

if os.name == "nt":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wt.DWORD
else:  # 仅 Windows 可用
    _user32 = None

ULONG_PTR = ctypes.c_size_t

KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_RETURN = 0x0D
VK_CONTROL = 0x11
VK_SHIFT = 0x10
VK_MENU = 0x12
VK_A = 0x41
VK_DELETE = 0x2E
SW_RESTORE = 9
SW_MINIMIZE = 6


# --------------------------------------------------------------------------- #
# Win32 SendInput 封装
# --------------------------------------------------------------------------- #


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("mi", _MOUSEINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", _INPUTUNION)]


def _key(vk: int = 0, scan: int = 0, flags: int = 0) -> _INPUT:
    return _INPUT(type=1, u=_INPUTUNION(ki=_KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0)))


def _send_inputs(inputs: list[_INPUT]) -> int:
    if not inputs:
        return 0
    arr = (_INPUT * len(inputs))(*inputs)
    return int(_user32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT)))


def _tap(vk: int, scan: int = 0) -> None:
    _send_inputs([_key(vk, scan), _key(vk, scan, KEYEVENTF_KEYUP)])


def _input_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")


def _type_text(text: str, guard=None) -> bool:
    """Guard each SendInput batch and verify its count. Windows takes UTF-16 units."""
    text = _input_text(text)
    try:
        text.encode("utf-16-le")  # reject an unpaired surrogate before sending anything
    except UnicodeError:
        return False
    if "\0" in text:
        return False
    batch: list[_INPUT] = []

    def flush():
        if not batch:
            return True
        if guard is not None and not guard():
            return False
        ok = _send_inputs(batch) == len(batch)
        batch.clear()
        return ok

    for ch in text:
        if ch == "\n":
            if not flush():
                return False
            batch.extend([_key(VK_SHIFT), _key(VK_RETURN, 0x1C), _key(VK_RETURN, 0x1C, KEYEVENTF_KEYUP), _key(VK_SHIFT, 0, KEYEVENTF_KEYUP)])
            if not flush():
                return False
        else:
            encoded = ch.encode("utf-16-le")
            for i in range(0, len(encoded), 2):
                unit = int.from_bytes(encoded[i:i+2], "little")
                batch.extend([_key(0, unit, KEYEVENTF_UNICODE), _key(0, unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)])
            if len(batch) >= 96 and not flush():
                return False
    return flush()


def desktop_locked() -> bool:
    """当前交互桌面是否处于锁屏（锁屏时无法前台输入/鼠标点击，渲染也可能被节流）。"""
    try:
        fg = _user32.GetForegroundWindow()
        if not fg:
            return False
        cls = ctypes.create_unicode_buffer(64)
        _user32.GetClassNameW(fg, cls, 64)
        title = ctypes.create_unicode_buffer(128)
        _user32.GetWindowTextW(fg, title, 128)
        return cls.value == "Windows.UI.Core.CoreWindow" or ("锁屏" in title.value) or ("Lock Screen" in title.value)
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# comtypes / UIA 加载（缺失时中止，不自动下载）
# --------------------------------------------------------------------------- #


def _state_dir() -> Path:
    raw = os.environ.get("GEMINIDOCK_STATE_DIR") or os.environ.get("GEMINI_APP_RUN_STATE_DIR")
    if raw and raw.strip():
        return Path(raw.strip())
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")) / "GeminiDock-Win"
    return Path.home() / ".local" / "share" / "geminidock-win"


_UIA_CACHE: dict = {}


def _memory_com_client():
    """Use the locked wheel's in-memory generator, isolating its *import-time* path too."""
    if "memory_client" in _UIA_CACHE:
        return _UIA_CACHE["memory_client"]
    # The packaged launcher already uses -B. Suppress third-party package bytecode
    # even if an explicitly-invoked source Python did not supply -B.
    sys.dont_write_bytecode = True
    com = importlib.import_module("comtypes")
    if getattr(com, "__version__", "") != "1.5.1":
        raise PageNotReady("原生 UIA 仅验证了 comtypes 1.5.1 的内存生成机制。")
    if "comtypes.gen" in sys.modules or "comtypes.client" in sys.modules:
        raise PageNotReady("已有来源不明的 comtypes 生成模块；请使用隔离的运行进程。")
    temp_root = Path(tempfile.gettempdir()).resolve(strict=True)
    install = Path(__file__).resolve().parent
    if temp_root.is_relative_to(install) or temp_root.is_relative_to(Path(com.__file__).resolve().parent):
        raise PageNotReady("临时目录位于安装树内；不加载 UIA。")
    folder = tempfile.TemporaryDirectory(dir=temp_root, prefix="geminidock-uia-")
    # 1.5.1 calls _find_gen_dir() at import time. Predeclare an empty package
    # before importing the client. _create_module needs __path__[0] even in
    # memory mode; never point it at a shared generated-code or app directory.
    gen = types.ModuleType("comtypes.gen")
    gen.__path__ = [folder.name]
    gen.__package__ = gen.__name__
    com.gen = sys.modules["comtypes.gen"] = gen
    try:
        client = importlib.import_module("comtypes.client")
        if Path(client.gen_dir).resolve() != Path(folder.name) or gen.__path__ != [folder.name]:
            raise PageNotReady("comtypes 初始化缓存位置与私有路径不符。")
        client.gen_dir = None  # must be set before the first GetModule()
    except Exception:
        folder.cleanup()
        raise
    _UIA_CACHE["generation_temp"] = folder  # held only for this process lifetime
    _UIA_CACHE["memory_client"] = client
    return client


def _uia_typelib():
    # A bare DLL name would make GetModule search next to the caller and in cwd.
    lib = ctypes.WinDLL("kernel32", use_last_error=True)
    lib.GetSystemDirectoryW.argtypes = [wt.LPWSTR, wt.UINT]
    lib.GetSystemDirectoryW.restype = wt.UINT
    buf = ctypes.create_unicode_buffer(32768)
    size = lib.GetSystemDirectoryW(buf, len(buf))
    if not 0 < size < len(buf):
        raise PageNotReady("无法验证 Windows 系统库目录。")
    return str((Path(buf.value) / "UIAutomationCore.dll").resolve(strict=True))


def _load_uia(log=None):
    """返回 (uia_object, UIA_module)。首次调用会加载comtypes 并创建 IUIAutomation。"""
    if _UIA_CACHE.get("uia") is not None:
        return _UIA_CACHE["uia"], _UIA_CACHE["mod"]
    if os.name != "nt":
        raise PageNotReady("原生 Gemini 应用后端仅支持 Windows")
    try:
        client = _memory_com_client()
    except ImportError as exc:
        raise PageNotReady("原生 UIA 需要 comtypes。请按安装指南在运行 GeminiDock 的同一 Python 环境中显式安装已核验版本；运行时不会下载依赖。") from exc

    UIA = client.GetModule(_uia_typelib())
    uia = client.CreateObject("{ff48dba4-60ef-4201-aa87-54103eef594e}", interface=UIA.IUIAutomation)
    _UIA_CACHE["uia"] = uia
    _UIA_CACHE["mod"] = UIA
    return uia, UIA


# --------------------------------------------------------------------------- #
# 应用定位 / 启动 / 配置读取
# --------------------------------------------------------------------------- #


def app_root() -> Path | None:
    base = os.environ.get("LOCALAPPDATA") or ""
    if not base:
        return None
    root = Path(base) / "Google" / "Gemini"
    return root if root.is_dir() else None


def _version_key(value: str):
    if not re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,5}){0,3}", value):
        return None
    parts = tuple(map(int, value.split(".")))
    if any(part > 65535 for part in parts):
        return None
    return parts + (0,) * (4 - len(parts))


def app_exe() -> Path | None:
    root = app_root()
    if not root:
        return None
    candidates = []
    try:
        for folder in root.iterdir():
            key = _version_key(folder.name[4:]) if folder.name.startswith("app-") else None
            exe = folder / "Gemini.exe"
            if key is not None and exe.is_file() and exe.resolve(strict=True) == root.resolve(strict=True) / folder.name / "Gemini.exe":
                candidates.append((key, exe))
    except OSError:
        return None
    if not candidates:
        return None
    highest = max(k for k, _ in candidates)
    matches = [exe for k, exe in candidates if k == highest]
    return matches[0] if len(matches) == 1 else None


def _process_image(pid: int) -> str:
    if os.name != "nt" or pid <= 0:
        return ""
    lib = ctypes.WinDLL("kernel32", use_last_error=True)
    lib.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    lib.OpenProcess.restype = wt.HANDLE
    lib.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
    lib.CloseHandle.argtypes = [wt.HANDLE]
    handle = lib.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(32768)
        size = wt.DWORD(len(buf))
        return buf.value if lib.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)) else ""
    finally:
        lib.CloseHandle(handle)


def _file_version(exe: Path):
    """Read VS_FIXEDFILEINFO.dwFileVersionMS/LS; no execution or version inference."""
    if os.name != "nt":
        return None
    lib = ctypes.WinDLL("version", use_last_error=True)
    lib.GetFileVersionInfoSizeW.argtypes = [wt.LPCWSTR, ctypes.POINTER(wt.DWORD)]
    lib.GetFileVersionInfoSizeW.restype = wt.DWORD
    lib.GetFileVersionInfoW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p]
    lib.VerQueryValueW.argtypes = [ctypes.c_void_p, wt.LPCWSTR, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.UINT)]
    n = lib.GetFileVersionInfoSizeW(str(exe), None)
    if not 0 < n <= 8 * 1024 * 1024:
        return None
    blob = ctypes.create_string_buffer(n)
    result, length = ctypes.c_void_p(), wt.UINT()
    if not lib.GetFileVersionInfoW(str(exe), 0, n, blob):
        return None
    if not lib.VerQueryValueW(blob, "\\", ctypes.byref(result), ctypes.byref(length)) or not result.value or length.value < 52:
        return None
    values = ctypes.cast(result, ctypes.POINTER(wt.DWORD))
    if values[0] != 0xFEEF04BD:
        return None
    ms, ls = values[2], values[3]
    return ms >> 16, ms & 0xffff, ls >> 16, ls & 0xffff


def app_version() -> str:
    """Report the selected file's version, never a version inferred solely from its folder."""
    exe = app_exe()
    version = _file_version(exe) if exe else None
    return ".".join(map(str, version)) if version else ""


def _window_pid(hwnd):
    if _user32 is None or not hwnd:
        return 0
    pid = wt.DWORD()
    if not _user32.GetWindowThreadProcessId(wt.HWND(hwnd), ctypes.byref(pid)):
        return 0
    return pid.value


def _verified_process(exe, pid) -> bool:
    try:
        image = _process_image(pid)
        if not image or not exe or Path(image).resolve(strict=True) != exe.resolve(strict=True):
            return False
        key = _version_key(exe.parent.name.removeprefix("app-"))
        return key is not None and _file_version(exe) == key
    except (OSError, ValueError, AttributeError):
        return False


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ULONG_PTR), ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", wt.LONG), ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * 260),
    ]


def _app_pids() -> set[int]:
    """Count only Gemini image names in a local process snapshot. Never resolve tasklist via PATH."""
    if os.name != "nt":
        return set()
    k = ctypes.WinDLL("kernel32.dll", winmode=0x800, use_last_error=True)
    k.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    k.CreateToolhelp32Snapshot.restype = wt.HANDLE
    k.CloseHandle.argtypes = [wt.HANDLE]
    for fn in (k.Process32FirstW, k.Process32NextW):
        fn.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        fn.restype = wt.BOOL
    snap = k.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == ctypes.c_void_p(-1).value:
        raise PageNotReady("无法枚举 Windows 进程；未启动应用。")
    try:
        item = _PROCESSENTRY32W()
        item.dwSize = ctypes.sizeof(item)
        ok = k.Process32FirstW(snap, ctypes.byref(item))
        if not ok:
            # Our own process must be present in a valid system process snapshot.
            raise PageNotReady("无法读取 Windows 进程快照；未启动应用。")
        pids = set()
        while ok:
            if item.szExeFile.casefold() == "gemini.exe":
                pids.add(item.th32ProcessID)
            ok = k.Process32NextW(snap, ctypes.byref(item))
        if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES is the only normal termination
            raise PageNotReady("Windows 进程快照不完整；未启动应用。")
        return pids
    finally:
        k.CloseHandle(snap)


_WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM) if _user32 is not None else None


def _window_visibility(hwnd):
    """A visible style alone is insufficient: virtual desktops/other shell surfaces may be cloaked."""
    try:
        h = wt.HWND(hwnd)
        if not _user32.IsWindow(h):
            return "unknown"
        if not _user32.IsWindowVisible(h):
            return "hidden"
        lib = ctypes.WinDLL("dwmapi.dll", winmode=0x800, use_last_error=True)
        cloaked = wt.DWORD()
        fn = lib.DwmGetWindowAttribute
        fn.argtypes = [wt.HWND, wt.DWORD, ctypes.POINTER(wt.DWORD), wt.DWORD]
        fn.restype = ctypes.c_int32  # HRESULT
        if fn(h, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) != 0:  # DWMWA_CLOAKED
            return "unknown"
        if cloaked.value:
            return "hidden"
        return "minimized" if _user32.IsIconic(h) else "visible"
    except (OSError, TypeError, ValueError, AttributeError):
        return "unknown"


def native_window_probe():
    """Aggregate metadata only. Never choose first/foreground or launch on uncertain evidence."""
    row = dict(status="unsupported", matched=0, visible=0, hidden=0, minimized=0)
    def result(status, handle=None):
        row["status"] = status
        return row, handle
    if _user32 is None:
        return result("unsupported")
    try:
        pids = _app_pids()
    except Exception:
        return result("enumeration_failed")
    if not pids:
        return result("not_running")

    eligible = []
    unknown = []
    incompletely_observed = []
    def cb(hwnd, _lp):
        try:
            owner = _window_pid(hwnd)
            if not owner:
                # A vanished HWND or failed owner lookup must not turn a partial
                # observation into a positive uniqueness claim.
                incompletely_observed.append(True)
            elif owner in pids:
                h = wt.HWND(hwnd)
                cls = ctypes.create_unicode_buffer(64)
                if not _user32.GetClassNameW(h, cls, len(cls)):
                    incompletely_observed.append(True)
                elif cls.value == "Chrome_WidgetWin_1":
                    title = ctypes.create_unicode_buffer(128)
                    if os.name == "nt":
                        ctypes.set_last_error(0)
                    length = _user32.GetWindowTextW(h, title, len(title))
                    if not length and os.name == "nt" and ctypes.get_last_error():
                        incompletely_observed.append(True)
                    elif title.value == "Gemini":
                        row["matched"] += 1
                        state = _window_visibility(hwnd)
                        if state == "hidden":
                            row["hidden"] += 1
                        elif state in ("visible", "minimized"):
                            row["visible"] += 1
                            row["minimized"] += int(state == "minimized")
                            eligible.append((hwnd, owner))
                        else:
                            unknown.append(True)
        except Exception:
            incompletely_observed.append(True)
        return True
    try:
        ok = _user32.EnumWindows(_WNDENUMPROC(cb), wt.LPARAM(0))
    except Exception:
        ok = False
    if not ok or incompletely_observed:
        return result("enumeration_failed")
    if unknown:
        return result("visibility_unknown")
    if len(eligible) > 1:
        return result("ambiguous")
    if not eligible:
        return result("hidden_only" if row["matched"] else "no_match")
    if row["minimized"]:
        return result("minimized")
    hwnd, pid = eligible[0]
    if _window_pid(hwnd) != pid or not _verified_process(app_exe(), pid):
        return result("identity_unverified")
    return result("ready", hwnd)


_WINDOW_PROBLEMS = {
    "unsupported": "仅支持 Windows。",
    "no_match": "已有 Gemini 进程，但没有匹配的主窗口；请手动打开其主界面，不另启实例。",
    "hidden_only": "仅有隐藏的 Gemini 主窗口；请手动显示目标窗口，不另启实例。",
    "minimized": "Gemini 主窗口已最小化；请手动还原后重试。",
    "ambiguous": "多个可见 Gemini 主窗口，无法唯一识别目标；请手动只保留一个目标窗口。",
    "identity_unverified": "无法核实 Gemini 主窗口进程的路径和 PE 文件版本，不附着。",
    "visibility_unknown": "无法核实 Gemini 窗口是否隐藏或被系统遮蔽，不附着。",
    "enumeration_failed": "无法完整枚举 Gemini 窗口，不附着、不另启实例。",
}


def find_main_window() -> int | None:
    row, hwnd = native_window_probe()
    if row["status"] == "ready":
        return hwnd
    if row["status"] in ("not_running", "unsupported"):
        return None
    raise PageNotReady(_WINDOW_PROBLEMS[row["status"]])


def _verified_uia_window(uia, hwnd, exe, expected_pid=None):
    """Verify both Win32 and provider identity before any traversal, including reconnects."""
    pid = _window_pid(hwnd)
    if not pid or (expected_pid is not None and pid != expected_pid) or not _verified_process(exe, pid):
        raise PageNotReady("Gemini 窗口进程身份不符或已改变，不附着。")
    try:
        win = uia.ElementFromHandle(hwnd)
        provider_hwnd = win.CurrentNativeWindowHandle
        if isinstance(provider_hwnd, ctypes.c_void_p):
            provider_hwnd = provider_hwnd.value
        if int(win.CurrentProcessId) != pid or provider_hwnd != hwnd or _window_pid(hwnd) != pid:
            raise ValueError
    except Exception:
        raise PageNotReady("无法核对 UIA 窗口句柄及进程，不附着。") from None
    return win, pid


def _warm_scoped_uia(uia, UIA, win):
    """One read-only control-type lookup, analogous to Chromium's
    RequestingTopLevelElementEnablesWebAccessibility test. Ignore the returned object:
    never get its text/name, send input, enable a screen reader, or change app flags.
    This requests provider materialization; it cannot guarantee Electron will do so.
    """
    try:
        condition = uia.CreatePropertyCondition(UIA.UIA_ControlTypePropertyId, 50020)  # Text, not its content
        win.FindFirst(UIA.TreeScope_Subtree, condition)
        return True
    except Exception:
        return False


def native_installed() -> bool:
    return app_exe() is not None


def native_available() -> bool:
    """auto 模式下是否优先走原生应用：已安装应用且 comtypes 可导入（或缺省包可装）。"""
    if not native_installed():
        return False
    if os.environ.get("GEMINIDOCK_NATIVE_DISABLE") == "1":
        return False
    return True


def account_alias() -> str:
    """Only the historical format is eligible. Never use probe candidates."""
    from gd_account import legacy_alias
    return legacy_alias()


def user_alias() -> str:
    from gd_account import constraint
    alias = account_alias()
    return alias if constraint(alias) in {"unset", "match"} else ""


def available_account_aliases() -> list[str]:
    """Explicit diagnostic only. The anonymous account probe does not call this."""
    from gd_account import known_aliases
    return known_aliases()


def _active_record():
    from gd_account import legacy_record
    alias, key, rec = legacy_record()
    if not key:
        return "", "", {}
    binding = hashlib.sha256(("geminidock/native-account/v1\0" + key + "\0" + alias).encode()).hexdigest()
    return alias, binding, rec


def active_account_key() -> str:
    return _active_record()[1]


def connected_folders_info() -> dict:
    """Expose only the unique, observed active account; never enumerate foreign mounts."""
    alias, _, rec = _active_record()
    mounts = rec.get("mounted")
    by_chat = rec.get("byChat")
    return {"active_alias": alias, "accounts": [
        {"alias": alias, "mounted": [m for m in mounts if isinstance(m, str)] if isinstance(mounts, list) else [],
         "chats": list(by_chat) if isinstance(by_chat, dict) else []}
    ] if alias else []}


def _windows_path(value: str) -> str:
    """Absolute drive/UNC paths only. Do not interpret shell syntax or UI prose."""
    if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value):
        return ""
    raw = value.replace("/", "\\")
    drive, tail = ntpath.splitdrive(raw)
    if raw.startswith(("\\\\?\\", "\\\\.\\")) or not drive or not tail.startswith("\\"):
        return ""
    if not (re.fullmatch(r"[A-Za-z]:", drive) or (drive.startswith("\\\\") and len(drive[2:].split("\\")) == 2)):
        return ""
    if any(c in tail for c in ':*?"<>|') or any(part in ("..", ".") or part.endswith((" ", ".")) for part in tail.split("\\")):
        return ""
    return ntpath.normcase(ntpath.normpath(raw))


def _norm_path(p: str) -> str:
    normalized = _windows_path(p)
    if normalized:
        return normalized
    # Enables the offline synthetic fixtures on POSIX. Never accept these as Windows UI paths.
    if os.name != "nt" and isinstance(p, str) and p.startswith("/") and not p.startswith("//"):
        return os.path.realpath(p)
    return ""


def _is_root_like(p: str) -> bool:
    n = _norm_path(p)
    if not n or n in (os.sep, _norm_path(os.path.expanduser("~"))):
        return True
    drive, tail = ntpath.splitdrive(n)
    return bool(drive and not tail.strip("\\/"))


def _record_mounts(record):
    paths = record.get("mounted")
    if not isinstance(paths, list):
        return []
    seen = {}
    for path in paths:
        if isinstance(path, str) and not _is_root_like(path):
            seen.setdefault(_norm_path(path), path)
    return list(seen.values())


def connected_mounts(*, expected_binding=None) -> list[str]:
    _, key, record = _active_record()
    if not key or (expected_binding is not None and key != expected_binding):
        return []
    return _record_mounts(record)


def resolve_mount(project_dir: str, *, expected_binding=None) -> dict:
    target = str(project_dir)
    if os.name == "nt" or not _windows_path(target):
        target = os.path.realpath(os.path.abspath(os.path.expanduser(target)))
    # One snapshot supplies both the binding and its paths, even across A/B/A.
    alias, key, record = _active_record()
    if expected_binding is not None and expected_binding != key:
        alias, key, record = "", "", {}
    mounts = _record_mounts(record) if key else []
    pn = _norm_path(target)
    best = ""
    for m in mounts:
        mn = _norm_path(m)
        sep = "\\" if _windows_path(m) else os.sep
        if pn and (pn == mn or pn.startswith(mn.rstrip("\\/") + sep)) and len(mn) > len(_norm_path(best)):
            best = m
    _, final_key, final_record = _active_record()
    if not key or key != final_key or mounts != _record_mounts(final_record):
        alias, mounts, best = "", [], ""
    mode = ("exact" if _norm_path(best) == pn else "parent") if best else "unconnected"
    return {"ok": bool(alias), "reason": "" if alias else "account_unverified",
            "target_dir": target, "folder_mode": mode, "mount_dir": best,
            "active_user_alias": alias, "connected_folders": mounts}


def _element_paths(element) -> set[str]:
    """Accept only a complete accessibility metadata field/line, never a basename."""
    paths = set()
    for attr in ("CurrentName", "CurrentHelpText", "CurrentFullDescription"):
        try:
            lines = (getattr(element, attr) or "").splitlines()
        except (AttributeError, OSError, TypeError):
            continue
        except Exception:  # UIA provider may not implement newer properties
            continue
        paths.update(p for line in lines if (p := _windows_path(line)))
    return paths


def _unique_folder_item(items, want):
    hits = [e for e in items if want in _element_paths(e)]
    if not want or len(hits) != 1 or _element_paths(hits[0]) != {want}:
        raise PageNotReady("文件夹菜单没有唯一、可核验的完整路径；不会按末级目录名选取。")
    return hits[0]


def backup_draft(text: str) -> str:
    """把未发送草稿落盘备份到状态目录（尽量设 0600），返回备份文件路径。"""
    base = _state_dir() / "draft-backups"
    base.mkdir(parents=True, exist_ok=True)
    name = f"draft-backup-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.txt"
    path = base / name
    path.write_text(text, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return str(path)


# --------------------------------------------------------------------------- #
# 回复文本提取
# --------------------------------------------------------------------------- #

_NOISE_MARKERS = [
    "\n\ufffc\n",
    "\nGood response\n",
    "\nBad response\n",
    "\n答得好\n",
    "\n答得不好\n",
    "\n重做\n",
    "\n复制\n",
    "\n显示更多选项",
    "\n上传和工具\n",
    "\n共享屏幕\n",
    "\n语音输入",
    "\n打开模式选择器",
    "\n问问 Gemini\n",
    "\n你想研究什么？\n",
    "\n需要我为你做些什么",
    "\n开启临时对话",
    "\nGemini 是一款 AI 工具",
]


_REPLY_HEADING = re.compile(r"^(?:Gemini 说|Gemini said)[:：]?[ \t]*$", re.M)
_USER_HEADING = re.compile(r"^(?:你说|You said)(?:[:：]|[ \t]|$)", re.M)
_STOPPED = re.compile(r"^(?:已停止生成|已停止回答|回答已停止|Response stopped|Generation stopped|You stopped this response)[:。.！!]?$", re.M | re.I)


def _marker_match(text, marker):
    return bool(marker) and bool(re.search(r"(?<![A-Za-z0-9_-])" + re.escape(marker) + r"(?![A-Za-z0-9_-])", text))


def extract_last_answer(doc_text: str) -> str:
    """从整页 UIA 文本里截出最后一条「Gemini 说」之后的回答正文。"""
    # Text-only diagnostic helper. Live answers must come from scoped UIA nodes.
    matches = list(_REPLY_HEADING.finditer(_input_text(doc_text)))
    if not matches:
        return ""
    rest = _input_text(doc_text)[matches[-1].end():].lstrip("\n")
    cut = len(rest)
    for mk in _NOISE_MARKERS:
        j = rest.find(mk)
        if 0 <= j < cut:
            cut = j
    ans = rest[:cut].strip()
    # 去掉嵌入对象占位符（引用角标/图片等）
    ans = ans.replace("\ufffc", "").strip()
    return _strip_code_toolbar_noise(ans)


_LANG_LABEL_RE = None


def _strip_code_toolbar_noise(ans: str) -> str:
    """去掉代码块工具栏在 UIA 文本里留下的行：'Python' / '下载代码' / '复制代码'。"""
    import re

    lines = ans.splitlines()
    out: list[str] = []
    for ln in lines:
        t = ln.strip()
        if t in ("下载代码", "复制代码", "展开代码", "收起代码", "折叠代码"):
            # 仅在「下载代码」前一行是语言标签（如 Python / JSON）时一并去掉，避免误删正文里的单词行
            if t == "下载代码" and out and re.fullmatch(r"[A-Za-z][A-Za-z0-9+#.\-]{0,19}", out[-1].strip()):
                out.pop()
            continue
        out.append(ln)
    return "\n".join(out).strip()


def _reply_after_marker(doc: str, marker: str) -> tuple[bool, str]:
    """Offline review/probe only. A flattened document cannot attest authorship."""
    doc = _input_text(doc)
    if not marker or doc.count(marker) != 1 or not _marker_match(doc, marker):
        return False, ""
    before, after = doc.split(marker)
    if (_USER_HEADING.search(after) or _STOPPED.search(after) or
            len(list(_REPLY_HEADING.finditer(after))) != 1):
        return False, ""
    # Reject markers quoted inside an answer.
    speakers = sorted([(m.start(), "user") for m in _USER_HEADING.finditer(before)]
                      + [(m.start(), "model") for m in _REPLY_HEADING.finditer(before)])
    if speakers and speakers[-1][1] != "user":
        return False, ""
    ans = extract_last_answer(after)
    return bool(ans), ans


# --------------------------------------------------------------------------- #
# 模型（模式选择器）解析
# --------------------------------------------------------------------------- #

_MODEL_ALIASES = {
    "auto": "自动", "自动": "自动", "默认": "自动", "default": "自动",
    "helium": "Helium", "日常": "Helium", "日常帮助": "Helium",
    "neon": "Neon", "深入": "Neon", "更深": "Neon", "更深入的分析": "Neon",
    "carbon": "Carbon", "代码": "Carbon", "代码和复杂工作": "Carbon",
}


def normalize_model(name: str) -> str:
    raw = (name or "").strip()
    low = raw.lower()
    if low in _MODEL_ALIASES:
        return _MODEL_ALIASES[low]
    if raw in _MODEL_ALIASES:
        return _MODEL_ALIASES[raw]
    return raw


def _parse_model_from_radio(raw: str) -> str:
    """把单选名字（如 '已选中 日常帮助 Helium' / '自动 根据需求调整回答'）规整成模型名。"""
    s = re.sub(r"^(?:已选中|已选择|selected\b)[ ,:：]*", "", (raw or "").strip(), flags=re.I)
    if not s:
        return ""
    if s.startswith("自动") or re.match(r"^auto\b", s, re.I):
        return "自动"
    known = {"helium": "Helium", "neon": "Neon", "carbon": "Carbon", "fast": "Fast",
             "thinking": "Thinking", "pro": "Pro"}
    matches = [known[k] for k in known if re.search(r"(?<![\w-])" + k + r"(?![\w-])", s, re.I)]
    if len(matches) == 1:
        return matches[0]
    return ""  # Do not guess the first English word of a descriptive radio label.


_SEGMENTS = {"任务": "任务", "Task": "任务", "对话": "对话", "Chat": "对话"}
# Candidate accessible names; the exact live localized UIA surface remains unverified.
_SELECTOR = re.compile(r'(?:(?:打开模式选择器)(?:[，,]\s*当前模式为[“"]([^”"]+)[”"])?|Open mode (?:picker|selector)(?:, current mode is [“"]?([^”"]+?)[”"]?)?)', re.I)




class NativeGemini:
    def __init__(self, log=None):
        self.log = log or (lambda *_: None)
        if os.name != "nt":
            raise PageNotReady("原生 Gemini 应用后端仅支持 Windows")
        self.uia = None
        self.UIA = None
        self.win = None
        self.hwnd: int = 0
        self.pid: int = 0

    # ---------------------------- 连接 / 启动 ---------------------------- #

    def connect(self, launch: bool = True, timeout: float = 45.0) -> "NativeGemini":
        self.uia, self.UIA = _load_uia(log=self.log)
        exe = app_exe()
        if exe is None:
            raise PageNotReady("未找到唯一、可核验版本目录下的 Gemini.exe。")
        hwnd = find_main_window()
        launched = False
        if not hwnd:
            if not launch:
                raise PageNotReady("Gemini 桌面应用未运行")
            if _file_version(exe) != _version_key(exe.parent.name[4:]):
                raise PageNotReady("Gemini.exe 文件版本与安装目录不一致或不可读；未启动。")
            self.log("启动已核验路径和版本的 Gemini 桌面应用。")
            kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "close_fds": True}
            if os.name == "nt":
                kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            subprocess.Popen([str(exe)], **kwargs)
            launched = True
            deadline = time.monotonic() + min(max(0.0, timeout), 45.0)
            while time.monotonic() < deadline:
                row, hwnd = native_window_probe()
                if row["status"] == "ready":
                    break
                # Startup can temporarily have no visible window. Never spawn a second instance.
                if row["status"] not in ("not_running", "no_match", "hidden_only"):
                    raise PageNotReady(_WINDOW_PROBLEMS.get(row["status"], "Gemini 窗口状态不明。"))
                time.sleep(0.5)
            if not hwnd:
                raise PageNotReady("等待可见的 Gemini 主窗口超时；请手动显示窗口。")

        self.hwnd = int(hwnd)
        self.win, self.pid = _verified_uia_window(self.uia, hwnd, exe)
        self._verified_exe = exe
        # No page text, flags, global UIA scanning, keyboard focus or synthesized events.
        # Request the renderer's accessibility tree only after process & HWND verification.
        budget = min(max(0.0, timeout), 25.0 if launched else 10.0)
        deadline = time.monotonic() + budget
        attempted_warmup = False
        has_editor = False
        for _ in range(51):  # second bound if wall times/clock are unusual
            if time.monotonic() >= deadline:
                break
            self.win, _ = _verified_uia_window(self.uia, hwnd, exe, expected_pid=self.pid)
            has_editor = self._edit() is not None
            if has_editor and self._doc() is not None:
                if find_main_window() != hwnd:
                    raise PageNotReady("Gemini 窗口在检查期间改变，请重试。")
                latest, _ = _verified_uia_window(self.uia, hwnd, exe, expected_pid=self.pid)
                try:
                    same = self.uia.CompareElements(self.win, latest)
                except Exception:
                    same = False
                if not same:
                    raise PageNotReady("Gemini 的 UIA 根窗口在检查期间改变，请重试。")
                return self
            if not attempted_warmup:
                _warm_scoped_uia(self.uia, self.UIA, self.win)
                attempted_warmup = True
            time.sleep(0.5)
        if has_editor:
            raise PageNotReady("已找到输入框，但无法确认所属对话文档；不派发、不读取回复。")
        raise PageNotReady("未找到唯一输入框。UIA 可能尚未暴露页面；请手动打开空白对话并确认输入框可见，"
                           "可用系统讲述人作对照。未自动改设置、切换后端或发送。")

    # ---------------------------- 低层查询 ---------------------------- #

    def _descendants(self, root, type_id, limit=4096):
        cond = self.uia.CreatePropertyCondition(self.UIA.UIA_ControlTypePropertyId, type_id)
        arr = root.FindAll(self.UIA.TreeScope_Descendants, cond)
        count = arr.Length
        if not 0 <= count <= limit:
            raise PageNotReady("UIA 控件超过验证上限。")
        return [arr.GetElement(i) for i in range(count)]

    def _find_all(self, type_id: int):
        # Only enumerate potential roots/editors in the verified window. Operational
        # controls (send, stop, folder, model, etc.) must not come from a sibling pane.
        if type_id in (50004, 50030):
            return self._descendants(self.win, type_id, 256)
        return self._conversation_controls(type_id)

    def _conversation_controls(self, type_id):
        doc = self._doc()
        if doc is None:
            return []
        els = self._descendants(doc, type_id)
        if any(el.CurrentProcessId != self.pid for el in els) or not self._current_doc_is(doc):
            return []
        return els

    def _edit(self):
        try:
            els = self._find_all(50004)  # Edit
            matches = [e for e in els if "ql-editor" in (e.CurrentClassName or "").split()
                       or (e.CurrentName or "") in ("为 Gemini 输入提示", "Enter a prompt for Gemini")]
            return matches[0] if len(matches) == 1 else None
        except Exception:
            return None

    def _buttons(self) -> list[tuple[str, object]]:
        out = []
        try:
            for e in self._find_all(50000):  # Button
                out.append(((e.CurrentName or "").strip(), e))
        except Exception:
            pass
        return out

    def _links(self) -> list[tuple[str, object]]:
        out = []
        try:
            for e in self._find_all(50005):  # Hyperlink
                out.append(((e.CurrentName or "").strip(), e))
        except Exception:
            pass
        return out

    def _doc(self):
        try:
            if (not self.hwnd or not self.pid or self.win.CurrentProcessId != self.pid
                    or _window_pid(self.hwnd) != self.pid
                    or not self.uia.CompareElements(self.uia.ElementFromHandle(self.hwnd), self.win)):
                return None
            editor = self._edit()
            if editor is None or editor.CurrentIsOffscreen or not editor.CurrentIsEnabled:
                return None
            docs = self._find_all(50030)
            # Keep the nearest *document*, not just the nearest matching name. Never
            # escape an unknown inner document to get at a larger enclosing page.
            def nearest_leaf(node):
                leaf = None
                for _ in range(64):
                    if not node or node.CurrentProcessId != self.pid:
                        return None
                    if self.uia.CompareElements(node, self.win):
                        return leaf
                    if leaf is None and node.CurrentControlType == 50030:
                        if (node.CurrentAutomationId != "RootWebArea" or node.CurrentIsOffscreen
                                or not node.CurrentIsEnabled):
                            return None
                        leaf = node
                    node = self.uia.RawViewWalker.GetParentElement(node)
                return None

            leaf = nearest_leaf(editor)
            if leaf is None or sum(bool(self.uia.CompareElements(d, leaf)) for d in docs) != 1:
                return None
            # Descendant frame text could be included in DocumentRange.GetText.
            # An outer scope containing a second document is never a safe fallback.
            if self._descendants(leaf, 50030, 256):
                return None
            again = self._edit()
            if (again is None or again.CurrentIsOffscreen or not again.CurrentIsEnabled
                    or not self.uia.CompareElements(editor, again)):
                return None
            leaf_now = nearest_leaf(again)
            if (leaf_now is None or not self.uia.CompareElements(leaf, leaf_now)
                    or self._descendants(leaf_now, 50030, 256)
                    or _window_pid(self.hwnd) != self.pid):
                return None
            return leaf_now
        except Exception:
            pass
        return None

    def _current_doc_is(self, expected):
        try:
            current = self._doc()
            return bool(expected is not None and current is not None
                        and self.uia.CompareElements(expected, current))
        except Exception:
            return False

    def _action_in_doc(self, el, doc):
        """Revalidate a state-changing control; never follow it out of its leaf."""
        try:
            if (el is None or doc is None or el.CurrentIsOffscreen or not el.CurrentIsEnabled
                    or not self._current_doc_is(doc)):
                return False
            node = el
            for _ in range(64):
                if not node or node.CurrentProcessId != self.pid:
                    return False
                if self.uia.CompareElements(node, doc):
                    return self._current_doc_is(doc)
                if node.CurrentControlType == 50030:
                    return False
                node = self.uia.RawViewWalker.GetParentElement(node)
        except Exception:
            pass
        return False

    def _unique_window_here(self):
        try:
            return bool(self.hwnd and find_main_window() == self.hwnd)
        except Exception:
            return False

    def _doc_text_readable(self, doc, *, max_chars=1):
        """Bounded, scope-checked TextPattern probe: return a boolean, never text."""
        try:
            if max_chars not in (0, 1) or not self._current_doc_is(doc):
                return False
            pattern = doc.GetCurrentPattern(10014).QueryInterface(self.UIA.IUIAutomationTextPattern)
            sample = pattern.DocumentRange.GetText(max_chars)
            return (isinstance(sample, str) and len(sample) <= max_chars
                    and self._current_doc_is(doc))
        except Exception:
            return False

    def _doc_text(self) -> tuple[str, str]:
        d = self._doc()
        if d is None:
            return "", ""
        try:
            tp = d.GetCurrentPattern(10014).QueryInterface(self.UIA.IUIAutomationTextPattern)
            title, text = (d.CurrentName or ""), (tp.DocumentRange.GetText(-1) or "")
            return (title, text) if self._current_doc_is(d) else ("", "")
        except Exception:
            return "", ""

    # Presentation keys only. Never normalize content used for typing, prompt
    # readback, reply association, or output. The live user's exact UIA bytes
    # were not collected. Unknown presentations must remain a refusal.
    _PLACEHOLDERS = frozenset((
        "问问 Gemini", "你想研究什么？", "描述任务", "接着提问", "输入提示", "Ask Gemini",
    ))

    @classmethod
    def _placeholder_key(cls, raw: str) -> str:
        if not raw or len(raw) > 96:
            return ""
        # Narrow display-only folding: NBSP/narrow NBSP and ASCII horizontal
        # runs (plus edge line endings); common ZWSP/BOM layout sentinels.
        # Do not drop all Cf, fold case, apply NFKC, or discard other controls.
        fmt = raw.replace("\u200b", "").replace("\ufeff", "")
        key = re.sub(r"[ \t\u00a0\u202f]+", " ", fmt).strip(" \r\n")
        return key if key in cls._PLACEHOLDERS else ""

    @staticmethod
    def _r74_state(control):
        enabled, off = control.CurrentIsEnabled, control.CurrentIsOffscreen
        if any(type(x) not in (bool, int) or x not in (-1, 0, 1) for x in (enabled, off)):
            raise ValueError  # None and missing/unsupported flags are not evidence
        return bool(enabled), bool(off)

    def _r74_buttons(self, doc):
        """Complete bounded button scan of the editor's leaf, or raise. No partial list."""
        rows = []
        anchors = 0
        blocked = False
        for button in self._descendants(doc, 50000, 128):
            if button.CurrentControlType != 50000:
                raise ValueError
            # Don't trust a detached/foreign result from a stale FindAll array.
            node = button
            for _ in range(64):
                if node is None or node.CurrentProcessId != self.pid:
                    raise ValueError
                if self.uia.CompareElements(node, doc):
                    break
                if node.CurrentControlType == 50030:
                    raise ValueError
                node = self.uia.RawViewWalker.GetParentElement(node)
            else:
                raise ValueError
            name = button.CurrentName
            enabled, off = self._r74_state(button)
            if not isinstance(name, str) or not name.strip() or len(name) > 256:
                raise ValueError
            label = name.strip()
            if enabled and not off:
                if label.startswith(("发送", "停止")) or label.lower().startswith(("send", "stop")):
                    blocked = True
                m = _SELECTOR.fullmatch(label)
                if m and normalize_model(m.group(1) or m.group(2)) in ("Helium", "Neon", "Carbon", "自动"):
                    anchors += 1
            rows.append((button, label, enabled, off))
        if not self._current_doc_is(doc) or anchors != 1:
            raise ValueError  # empty/partial tree is not evidence of zero send controls
        return rows, not blocked

    def _r74_mirror_blank(self, edit, raw, flags):
        """1.29.3.0 zh-only compatibility. Never use doc text or normalize the returned Value."""
        exe = self._verified_exe
        if _file_version(exe) != (1, 29, 3, 0):
            return False
        doc = self._doc()
        if doc is None:
            return False
        def bound():
            if not self._unique_window_here():
                return False
            win, _ = _verified_uia_window(self.uia, self.hwnd, exe, expected_pid=self.pid)
            now = self._edit()
            return (self.uia.CompareElements(self.win, win) and now is not None
                    and self.uia.CompareElements(edit, now) and self._current_doc_is(doc)
                    and now.CurrentControlType == 50004 and now.CurrentProcessId == self.pid
                    and all(self._r74_state(ctrl) == (True, False) for ctrl in (win, doc, now))
                    and "ql-blank" in (now.CurrentClassName or "").split())

        def read_editor():
            if not bound():
                return False
            v = edit.GetCurrentPattern(10002).QueryInterface(self.UIA.IUIAutomationValuePattern)
            tp = edit.GetCurrentPattern(10014).QueryInterface(self.UIA.IUIAutomationTextPattern)
            value = v.CurrentValue
            # The spare character distinguishes an exact mirror from a typed longer prefix.
            t = tp.DocumentRange.GetText(len(raw)+1)
            flags["editor_text_equals_value"] = isinstance(t, str) and isinstance(value, str) and t == value
            return flags["editor_text_equals_value"] and value == raw

        previous = None
        for _ in range(2):
            flags["send_controls_clear"] = None
            if not read_editor():
                return False
            buttons, clear = self._r74_buttons(doc)
            if not clear:
                flags["send_controls_clear"] = False
                return False
            if previous is not None and (len(previous) != len(buttons) or any(
                    not self.uia.CompareElements(a[0], b[0]) or a[1:] != b[1:]
                    for a, b in zip(previous, buttons))):
                return False
            previous = buttons
        if not read_editor() or not bound() or _file_version(exe) != (1, 29, 3, 0):
            return False
        flags["send_controls_clear"] = True
        return True

    def _inspect_blank(self, edit):
        """Return unchanged Value and noncontent flags. Unsafe/unknown => not blank.

        Call only with a unique editor from _edit(). A recognized, nonempty
        Value may be Chromium's placeholder, but also a user's literal draft.
        Require the CSS blank marker plus an empty TextPattern range on that
        editor, or the narrow, structurally verified 1.29.3.0 mirror. No deletion.
        """
        flags = dict(value_readable=False, ql_blank=False, value_empty=False,
                     exact_placeholder=False, normalized_placeholder=False,
                     editor_text_empty=None, blank_confirmed=False,
                     decorated_placeholder_candidate=False, editor_text_equals_value=None,
                     send_controls_clear=None, mirrored_placeholder_confirmed=False)
        raw = ""
        if edit is None:
            return raw, flags
        try:
            marked = lambda node: "ql-blank" in (node.CurrentClassName or "").split()
            flags["ql_blank"] = marked(edit)
            vp = edit.GetCurrentPattern(10002).QueryInterface(self.UIA.IUIAutomationValuePattern)
            value = vp.CurrentValue
            if not isinstance(value, str):
                return raw, flags
            raw = value
            flags["value_readable"] = True
            flags["value_empty"] = raw == ""
            flags["exact_placeholder"] = len(raw) <= 96 and raw in self._PLACEHOLDERS
            key = self._placeholder_key(raw)
            flags["normalized_placeholder"] = bool(key)
            flags["decorated_placeholder_candidate"] = (
                key == "问问 Gemini" and len(raw) == 10 and raw.startswith("问") and raw != key)
            if not flags["ql_blank"] or (raw and not flags["normalized_placeholder"]):
                return raw, flags
            # Even a normalized whitelist match with ql-blank is not enough.
            # The normal route requires an empty *editor* range. Only the narrow
            # mirrored-placeholder case below may corroborate a nonempty range.
            tp = edit.GetCurrentPattern(10014).QueryInterface(self.UIA.IUIAutomationTextPattern)
            char = tp.DocumentRange.GetText(1)
            if not isinstance(char, str):
                return raw, flags
            flags["editor_text_empty"] = char == ""
            if not flags["editor_text_empty"]:
                if flags["decorated_placeholder_candidate"] and char == raw[0]:
                    allowed = self._r74_mirror_blank(edit, raw, flags)
                    flags["blank_confirmed"] = flags["mirrored_placeholder_confirmed"] = allowed
                return raw, flags
            # Recheck target and independently reacquire/reread each changing
            # property and empty text range before returning a positive.
            # Old Value/CSS may linger while the TextPattern changes. No
            # first-match fallback after a UI transition. The send path
            # additionally checks focus and context; UIA is not atomic.
            again = self._edit()
            if again is None or not self.uia.CompareElements(edit, again) or not marked(again):
                return raw, flags
            vp_now = again.GetCurrentPattern(10002).QueryInterface(self.UIA.IUIAutomationValuePattern)
            now = vp_now.CurrentValue
            if not isinstance(now, str) or now != raw:
                return raw, flags
            flags["editor_text_empty"] = None
            tp_now = again.GetCurrentPattern(10014).QueryInterface(self.UIA.IUIAutomationTextPattern)
            char_now = tp_now.DocumentRange.GetText(1)
            if isinstance(char_now, str):
                flags["editor_text_empty"] = char_now == ""
                flags["blank_confirmed"] = char_now == ""
        except Exception:
            pass  # Fail closed on stale references and unsupported UIA patterns.
        return raw, flags

    def _value(self) -> tuple[str, bool]:
        """Raw editor value and verified blank flag (unknown is never blank)."""
        raw, flags = self._inspect_blank(self._edit())
        return raw, flags["blank_confirmed"]

    def _is_iconic(self) -> bool:
        return bool(_user32.IsIconic(self.hwnd))

    # ---------------------------- 状态快照 ---------------------------- #

    def snapshot(self) -> dict:
        title, txt = self._doc_text()
        val, blank = self._value()
        btns = [n for n, _ in self._buttons()]
        stop = [n for n in btns if n.startswith(("停止", "Stop"))]
        send = [n for n in btns if n.startswith("发送") or n.lower().startswith("send")]
        return {
            "title": title,
            "doc_len": len(txt),
            "doc": txt,
            "blank": blank,
            "composer": val,
            "stop": bool(stop),
            "send_btn": bool(send),
            "has_reply": bool(_REPLY_HEADING.search(_input_text(txt))),
        }

    def _invoke(self, element) -> bool:
        try:
            element.GetCurrentPattern(10000).QueryInterface(self.UIA.IUIAutomationInvokePattern).Invoke()
            return True
        except Exception:
            return False

    def _find_new_chat_element(self):
        hits = [e for name, e in self._links() if name in ("发起新对话", "New chat")]
        hits.extend(e for name, e in self._buttons() if name in ("发起新对话", "新对话", "开启新对话", "New chat"))
        return hits[0] if len(hits) == 1 else None

    # ---------------------------- 会话操作 ---------------------------- #

    def wait_idle(self, timeout: float = 30.0) -> None:
        """若应用正在生成别的回答，最多等 timeout 秒。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.snapshot()["stop"]:
                return
            time.sleep(0.8)
        raise PageNotReady("Gemini 应用正在生成其他回答，请稍后再派发（未打断现有生成）")

    def new_chat(self, timeout: float = 30.0) -> None:
        original = self._doc()
        if original is None or not self._unique_window_here():
            raise PageNotReady("无法证实输入框所属的唯一对话文档；未切换或键入。")
        with self._temporarily_visible():
            self.wait_idle(timeout=timeout)
            _val, blank = self._value()
            if not blank:
                raise PageNotReady("输入框有未发送草稿或无法确认其为空；保持原样，不复制、不清除。")
            el = self._find_new_chat_element()
            if not self._action_in_doc(el, original):
                raise PageNotReady("未找到当前对话唯一的新对话入口；不操作。")
            if not self._value()[1] or not self._unique_window_here() or not self._action_in_doc(el, original) or not self._invoke(el):
                raise PageNotReady("无法确认新对话切换；未发送、不重复点击。")
            deadline = time.monotonic() + min(timeout, 30.0)
            while time.monotonic() < deadline:
                candidate = self._doc()
                if candidate is not None:
                    st = self.snapshot()
                    if (not st["stop"] and st["blank"]
                            and st["title"].strip() in ("Google Gemini", "Google Gemini - Google Gemini")
                            and self._current_doc_is(candidate)):
                        self._bound_doc = candidate
                        self._bound_marker = ""
                        self._bound_mount = ""
                        return
                time.sleep(0.5)
            raise PageNotReady("切换到可验证的新对话超时；未再次点击。")


    def verify_fingerprint(self, fingerprint: str, timeout: float = 15.0) -> None:
        """校验应用当前展示的对话是否包含该指纹（用于 app-<task_id> 续聊）。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            doc = self._doc()
            if doc is not None and (doc.CurrentName or "").strip() not in ("", "Google Gemini"):
                try:
                    _node, reply = self._adjacent_answer(doc, fingerprint)
                except ConvNotFound:
                    reply = ""
                state = self.snapshot()
                if (reply and self._has_terminal_controls(_node) and not state["stop"]
                        and _reply_after_marker(state["doc"], fingerprint) == (True, reply)):
                    self._bound_doc = doc
                    self._bound_marker = fingerprint
                    self._bound_mount = ""
                    if self._same_context(fingerprint):
                        return
                    raise ConvNotFound("读回复期间对话或运行进程变化；不续聊。")
            time.sleep(0.6)
        raise ConvNotFound(f"Gemini 应用当前对话里找不到标记「{fingerprint}」及其后的回答，可能已切到别的对话或停在未发言的新对话；请重新 dispatch 派发。")


    # ---------------------------- 输入与发送 ---------------------------- #

    def _focus_window(self) -> bool:
        """把应用窗口提到前台（必要时从最小化恢复）。成功返回 True。

        不向未知前台发送按键。无法确认目标时中止。
        """
        try:
            # 必须先恢复最小化窗口：窗口最小化时 GetForegroundWindow() 仍可能返回它的句柄，
            # 若先判“已在前台”就会跳过恢复，导致键入的字符全送到最小化窗口而丢失。
            if _user32.IsIconic(self.hwnd):
                _user32.ShowWindow(self.hwnd, SW_RESTORE)
                time.sleep(0.3)
            if _user32.GetForegroundWindow() == self.hwnd and not _user32.IsIconic(self.hwnd):
                return True
            cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
            for _attempt in range(3):
                fg = _user32.GetForegroundWindow()
                fg_tid = _user32.GetWindowThreadProcessId(fg, None) if fg else 0
                if fg_tid:
                    _user32.AttachThreadInput(cur_tid, fg_tid, True)
                try:
                    _user32.BringWindowToTop(self.hwnd)
                    _user32.SetForegroundWindow(self.hwnd)
                finally:
                    if fg_tid:
                        _user32.AttachThreadInput(cur_tid, fg_tid, False)
                time.sleep(0.12)
                if _user32.GetForegroundWindow() == self.hwnd:
                    time.sleep(0.1)
                    return True
            return _user32.GetForegroundWindow() == self.hwnd
        except Exception:
            return False

    def _restore_focus(self, prev_fg: int, was_iconic: bool) -> None:
        try:
            if was_iconic:
                _user32.ShowWindow(self.hwnd, SW_MINIMIZE)
            if prev_fg and prev_fg != self.hwnd:
                _user32.SetForegroundWindow(prev_fg)
        except Exception:
            pass

    def _foreground_is_self(self) -> bool:
        """前台窗口是否真是本应用（且未最小化）。"""
        try:
            return _user32.GetForegroundWindow() == self.hwnd and not _user32.IsIconic(self.hwnd)
        except Exception:
            return False

    @contextlib.contextmanager
    def _temporarily_visible(self, settle: float = 0.6):
        """若窗口当前最小化则临时恢复（UIA 读取/无模式控件在其最小化时会冻结），退出时还原。"""
        prev_fg = int(_user32.GetForegroundWindow())
        was_iconic = self._is_iconic()
        try:
            if was_iconic:
                _user32.ShowWindow(self.hwnd, SW_RESTORE)
                time.sleep(settle)
            yield
        finally:
            self._restore_focus(prev_fg, was_iconic)

    @staticmethod
    def _node_role(e):
        classes = set((e.CurrentClassName or "").split())
        roles = [r for r, names in (
            ("user", {"user-query", "query-text", "user-query-text"}),
            ("model", {"model-response", "message-content"}),
        ) if classes & names]
        if len(roles) > 1:
            raise ConvNotFound("UIA 消息角色冲突。")
        return roles[0] if roles else ""

    def _node_text(self, e):
        try:
            value = e.GetCurrentPattern(10014).QueryInterface(self.UIA.IUIAutomationTextPattern).DocumentRange.GetText(-1)
        except Exception:
            value = e.CurrentName
        if not isinstance(value, str):
            raise ConvNotFound("无法读取独立的消息节点。")
        return _input_text(value).strip()

    def _turn_nodes(self, doc):
        # Distinct semantic roots in UIA tree order. Collapse only recognised, same-role
        # projections (user-query > query-text, model-response > message-content).
        # Any other overlapping semantic nodes are ambiguous rather than two turns.
        arr = doc.FindAll(self.UIA.TreeScope_Descendants, self.uia.CreateTrueCondition())
        if arr.Length > 12000:
            raise ConvNotFound("UIA 节点超过验证上限。")
        turns = []
        for i in range(arr.Length):
            el = arr.GetElement(i)
            role = self._node_role(el)
            if not role:
                continue
            parent = self.uia.RawViewWalker.GetParentElement(el)
            if not parent:
                raise ConvNotFound("消息节点不在可核验的树内。")
            if turns:
                prev_role, root, content = turns[-1]
                # Real UIA contains known projection classes nested directly. Only
                # collapse one child; do not merge distinct or conflicting messages.
                if self.uia.CompareElements(parent, root):
                    allowed = {"user": ("user-query", {"query-text", "user-query-text"}),
                               "model": ("model-response", {"message-content"})}
                    outer, inner = allowed[role]
                    if (role != prev_role or content is not root or
                            outer not in (root.CurrentClassName or "").split() or
                            not inner.intersection((el.CurrentClassName or "").split())):
                        raise ConvNotFound("重叠或嵌套的消息节点无法判定归属。")
                    turns[-1] = prev_role, root, el
                    continue
            turns.append((role, el, el))
        return turns

    def _has_user_marker(self, marker: str) -> bool:
        # Also used for file tasks before a reply is available. Require exactly
        # one matching marker and it must belong to the final user turn.
        if not marker:
            return False
        try:
            doc = self._doc()
            bound = getattr(self, "_bound_doc", None)
            if doc is None or (bound is not None and not self.uia.CompareElements(bound, doc)):
                return False
            nodes = doc.FindAll(self.UIA.TreeScope_Descendants, self.uia.CreateTrueCondition())
            if nodes.Length > 12000:
                return False
            users = []
            for i in range(nodes.Length):
                el = nodes.GetElement(i)
                if self._node_role(el) == "user":
                    users.append(el)
            hits = [_marker_match(self._node_text(el), marker) for el in users]
            if hits.count(True) == 1:
                return hits[-1] and self._current_doc_is(doc)
            # Nested projection can contain the same text twice. Never ignore
            # two independent user roots with the same marker.
            if not hits or not hits[-1] or hits.count(True) != 2:
                return False
            roles = self._turn_nodes(doc)
            users = [self._node_text(body) for role, _, body in roles if role == "user"]
            hits = [_marker_match(t, marker) for t in users]
            return bool(hits) and hits[-1] and hits.count(True) == 1 and self._current_doc_is(doc)
        except Exception:
            return False

    def _adjacent_answer(self, doc, marker, prompt=None):
        """Return a scoped reply, never full document text. No cross-parent inference."""
        try:
            if not marker or not self._current_doc_is(doc):
                raise ConvNotFound("无可验证的当前对话或标记。")
            turns = self._turn_nodes(doc)
            users = [(i, self._node_text(body)) for i, (role, _, body) in enumerate(turns) if role == "user"]
            ids = [i for i, text in users if _marker_match(text, marker)]
            if len(ids) != 1 or not users or ids[0] != users[-1][0]:
                raise ConvNotFound("额外用户轮次、重复标记或不同会话；不返回正文。")
            if prompt is not None and users[-1][1] != _input_text(prompt).strip():
                raise ConvNotFound("最后用户消息与实际发出的完整提示不匹配；不返回正文。")
            i = ids[0]
            if i == len(turns) - 1:
                return None, ""
            if i + 2 != len(turns) or turns[i+1][0] != "model":
                raise ConvNotFound("标记之后的回复不唯一。")
            walk = self.uia.RawViewWalker
            user, reply, body = turns[i][1], turns[i+1][1], turns[i+1][2]
            parent, other = walk.GetParentElement(user), walk.GetParentElement(reply)
            if not parent or not other or not self.uia.CompareElements(parent, other):
                raise ConvNotFound("用户节点和回复没有同一可验证父节点。")
            # Reject even an *unknown* intervening node: it could be a new user
            # turn in a changed client. Do not rely only on class-filtered order.
            sibling = walk.GetNextSiblingElement(user)
            if not sibling or not self.uia.CompareElements(sibling, reply):
                raise ConvNotFound("回复不是紧邻用户消息的同级节点。")
            # A pair nested inside another message is not a new conversation.
            ancestor = parent
            for _ in range(64):
                if self.uia.CompareElements(ancestor, doc):
                    break
                if self._node_role(ancestor):
                    raise ConvNotFound("候选回复嵌在另一条历史消息中。")
                ancestor = walk.GetParentElement(ancestor)
                if not ancestor:
                    raise ConvNotFound("无法追溯消息所属的文档。")
            else:
                raise ConvNotFound("消息层级超过验证上限。")
            text = self._node_text(body)
            # Remove only a heading at the beginning. Do not use another
            # match later in the body (e.g. a quoted transcript).
            head = _REPLY_HEADING.match(text)
            if head:
                text = text[head.end():].lstrip("\n")
            if _STOPPED.search(text) or _USER_HEADING.search(text) or _REPLY_HEADING.search(text):
                raise ConvNotFound("回复包含停止或不明确的消息边界。")
            if not self._current_doc_is(doc):
                raise ConvNotFound("读取回复期间文档或输入框归属已变化；不返回正文。")
            return reply, _strip_code_toolbar_noise(text.replace("\ufffc", "").strip())
        except ConvNotFound:
            raise
        except Exception as exc:
            raise ConvNotFound("UIA 无法证明回答归属；不返回正文。") from exc

    def _has_terminal_controls(self, reply):
        """Require a completed-response UI affordance in this reply, not the whole chat."""
        try:
            buttons = reply.FindAll(self.UIA.TreeScope_Descendants,
                                   self.uia.CreatePropertyCondition(self.UIA.UIA_ControlTypePropertyId, 50000))
            labels = [buttons.GetElement(i).CurrentName for i in range(buttons.Length)]
            return any(labels.count(good) == labels.count(bad) == 1 for good, bad in
                       (("答得好", "答得不好"), ("Good response", "Bad response")))
        except Exception:
            return False

    def _same_context(self, marker=None) -> bool:
        """A changed document, task marker, attached directory or fresh-chat state blocks input."""
        try:
            exe = getattr(self, "_verified_exe", None)
            if (exe is None or _window_pid(self.hwnd) != self.pid or self.win.CurrentProcessId != self.pid
                    or not _verified_process(exe, self.pid) or not self._unique_window_here()):
                return False
            previous = getattr(self, "_bound_doc", None)
            doc = self._doc()
            if previous is None or doc is None or not self.uia.CompareElements(previous, doc):
                return False
            # Scope metadata alone does not prove we can read delivery/answer
            # receipts. Check the actual TextPattern without logging page text.
            if not self._doc_text_readable(doc):
                return False
            mount = getattr(self, "_bound_mount", "")
            if mount and not self.folder_attached(mount):
                return False
            marker = getattr(self, "_bound_marker", None) if marker is None else marker
            if marker is None:
                return False
            if marker:
                return self._has_user_marker(marker) and self._current_doc_is(previous)
            return ((doc.CurrentName or "").strip() in ("Google Gemini", "Google Gemini - Google Gemini")
                    and self._current_doc_is(previous))
        except Exception:
            return False

    def _composer_focused(self, edit) -> bool:
        try:
            return bool(self._foreground_is_self() and self.uia.CompareElements(edit, self.uia.GetFocusedElement())
                        and self.uia.CompareElements(edit, self._edit()))
        except Exception:
            return False

    def _type_prompt(self, prompt: str, guard) -> bool:
        """Never select/delete a draft. Confirm the same composer and exact text before Enter."""
        edit = self._edit()
        if edit is None or not self._value()[1] or not guard():
            return False
        try:
            edit.SetFocus()
        except Exception:
            return False
        if not self._composer_focused(edit) or not self._value()[1]:
            return False
        if not _type_text(prompt, guard=lambda: self._composer_focused(edit) and guard()):
            return False
        expected = _input_text(prompt)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if not self._composer_focused(edit):
                return False
            val, blank = self._value()
            if not blank and _input_text(val) == expected:
                return True
            time.sleep(0.15)
        return False

    def _submit(self, prompt: str, say, *, keep_visible: bool = False, before_send=None, context_marker=None, receipt_marker="") -> dict:
        def guard():
            if before_send is not None and before_send() is False:
                return False
            return self._same_context(context_marker)

        st = self.snapshot()
        if st["stop"] or not st["blank"] or not guard():
            raise PageNotReady("当前任务、输入框为空或空闲状态无法核验；保留现状，未键入。")
        prev_fg = int(_user32.GetForegroundWindow())
        was_iconic = self._is_iconic()
        self._wait_state = None
        attempted = confirmed = False
        try:
            if not self._focus_window():
                raise SendFailed("无法确认 Gemini 窗口焦点；未发送。")
            say(f"键入提示词（{len(prompt)} 字符）…")
            if not self._type_prompt(prompt, guard):
                raise SendFailed("输入目标、焦点或文本核验失败；不按回车，不清除草稿，不自动重试。")
            edit = self._edit()
            pre = self.snapshot()
            if (not pre["send_btn"] or pre["stop"] or pre["blank"] or _input_text(pre["composer"]) != _input_text(prompt)
                    or not guard() or not self._composer_focused(edit)):
                raise SendFailed("发送前焦点、文本或会话已变化；不按回车。")
            keys = [_key(VK_RETURN, 0x1C), _key(VK_RETURN, 0x1C, KEYEVENTF_KEYUP)]
            attempted = True
            sent = _send_inputs(keys)
            if sent != 2:
                raise MaybeSent("MAYBE_SENT：回车事件未完整确认，不重试。")
            deadline = time.monotonic() + 25.0
            while time.monotonic() < deadline:
                self._verify_after_submit(before_send)
                cur = self.snapshot()
                same_turn = not receipt_marker or self._has_user_marker(receipt_marker)
                self._verify_after_submit(before_send)
                if cur["blank"] and cur["doc_len"] != pre["doc_len"] and same_turn:
                    confirmed = True
                    return cur
                time.sleep(0.25)
            raise MaybeSent("MAYBE_SENT：已按回车，未确认送达；不会自动重派。")
        except MaybeSent:
            raise
        except Exception:
            if not attempted:
                raise
            raise MaybeSent("MAYBE_SENT：提交时无法核实回执，不重试。") from None
        finally:
            if keep_visible and confirmed:
                self._wait_state = (prev_fg, was_iconic)
            else:
                self._restore_focus(prev_fg, was_iconic)

    @staticmethod
    def _verify_after_submit(before_send):
        # Enter was attempted. An account change can invalidate the receipt,
        # but cannot establish non-delivery. Never forward provider errors.
        try:
            if before_send is None or before_send() is not False:
                return
        except Exception:
            pass
        raise MaybeSent("MAYBE_SENT：提交后无法核实账号或授权目录，已停止，不重试。")

    @staticmethod
    def _notify_sent(on_sent, receipt):
        # Reuse the confirmed snapshot. A second UIA read may fail or observe a different turn.
        if on_sent is not None:
            try:
                on_sent(receipt)
            except Exception:
                raise MaybeSent("MAYBE_SENT：已确认送达，但记录回执失败，不重试。") from None

    def _finish_wait(self) -> None:
        """等待结束后恢复发送前保存的最小化/前台状态（与 keep_visible=True 配对）。"""
        state = getattr(self, "_wait_state", None)
        self._wait_state = None
        if state:
            self._restore_focus(state[0], state[1])

    # ---------------------------- 模型切换（模式选择器） ---------------------------- #

    def current_model(self) -> str:
        """从「打开模式选择器，当前模式为“X”」按钮读出当前模型名。"""
        name, _ = self._mode_selector_button()
        match = _SELECTOR.fullmatch(name or "")
        if match:
            return normalize_model(match.group(1) or match.group(2) or "")
        return ""

    def _mode_selector_button(self):
        matches = [(n, e) for n, e in self._buttons() if _SELECTOR.fullmatch(n or "")]
        return matches[0] if len(matches) == 1 else (None, None)

    def _selected_model(self):
        values = []
        for e, raw in self._model_radios():
            try:
                state = e.GetCurrentPattern(10010).QueryInterface(self.UIA.IUIAutomationSelectionItemPattern).CurrentIsSelected
                selected = state in (1, -1, True)
            except Exception:
                selected = bool(re.match(r"^(?:已选中|已选择|selected\b)", raw, re.I))
            if selected:
                values.append(_parse_model_from_radio(raw))
        return values[0] if len(values) == 1 else ""

    def _model_radios(self) -> list[tuple[object, str]]:
        """当前弹出菜单里的模型单选（元素, 原始名字）。"""
        out = []
        try:
            for e in self._find_all(50013):  # RadioButton
                raw = (e.CurrentName or "").strip()
                if raw:
                    out.append((e, raw))
        except Exception:
            pass
        return out

    def _model_menu_expanded(self) -> bool:
        btn = self._mode_selector_button()[1]
        if btn is None:
            return False
        try:
            ec = btn.GetCurrentPattern(10005).QueryInterface(self.UIA.IUIAutomationExpandCollapsePattern)
            return int(ec.CurrentExpandCollapseState) != 0
        except Exception:
            return False

    def _open_model_menu(self, allow_mouse: bool = False) -> list[str]:
        """展开模式选择器，返回可选模型名列表。

        优先 ExpandCollapsePattern.Expand()（纯后台，不抢焦点、不动鼠标）；
        allow_mouse=True 且 Expand 没出菜单时，退回「窗口前置 + 真实点击」。
        """
        btn = self._mode_selector_button()[1]
        if btn is None:
            raise PageNotReady("当前界面找不到「模式选择器」按钮（模型选择入口）")
        if not self._model_radios():
            try:
                ec = btn.GetCurrentPattern(10005).QueryInterface(self.UIA.IUIAutomationExpandCollapsePattern)
                if int(ec.CurrentExpandCollapseState) == 0:
                    ec.Expand()
            except Exception:
                pass
        for _ in range(8):
            radios = self._model_radios()
            if radios:
                return [_parse_model_from_radio(r) for _e, r in radios]
            time.sleep(0.2)
        # 最小化/被遮挡时 Chromium 会节流渲染，菜单 DOM 可能不更新：临时恢复窗口再试
        if self._is_iconic():
            try:
                _user32.ShowWindow(self.hwnd, SW_RESTORE)
                time.sleep(0.5)
                btn2 = self._mode_selector_button()[1]
                if btn2 is not None:
                    ec2 = btn2.GetCurrentPattern(10005).QueryInterface(self.UIA.IUIAutomationExpandCollapsePattern)
                    if int(ec2.CurrentExpandCollapseState) != 0:
                        ec2.Collapse()
                        time.sleep(0.2)
                    ec2.Expand()
                for _ in range(15):
                    radios = self._model_radios()
                    if radios:
                        return [_parse_model_from_radio(r) for _e, r in radios]
                    time.sleep(0.2)
            except Exception:
                pass
        if allow_mouse:
            self._focus_window()
            time.sleep(0.2)
            nm, b2 = self._mode_selector_button()
            if b2 is not None:
                self._mouse_click_element(b2)
                for _ in range(15):
                    radios = self._model_radios()
                    if radios:
                        return [_parse_model_from_radio(r) for _e, r in radios]
                    time.sleep(0.2)
        return []

    def _close_model_menu(self) -> None:
        """收起模型菜单：先用 Collapse()，若仍展开且应用在前台才按 ESC（绝不把 ESC 发到别的窗口）。"""
        try:
            btn = self._mode_selector_button()[1]
            if btn is not None:
                ec = btn.GetCurrentPattern(10005).QueryInterface(self.UIA.IUIAutomationExpandCollapsePattern)
                if int(ec.CurrentExpandCollapseState) != 0:
                    ec.Collapse()
        except Exception:
            pass
        time.sleep(0.15)
        if self._model_radios() and _user32.GetForegroundWindow() == self.hwnd:
            _tap(0x1B)
            time.sleep(0.1)

    def _read_selected_from_menu(self) -> str:
        """打开菜单读“已选中”的模型，然后收起（按钮文案可能滞后时的兜底）。"""
        try:
            options = self._open_model_menu(allow_mouse=False)
            if not options:
                return ""
            return self._selected_model()
        finally:
            self._close_model_menu()

    def list_models(self) -> dict:
        """读取可选模型列表与当前模型（只读：展开读完即收起，不改选择）。"""
        prev_fg = int(_user32.GetForegroundWindow())
        was_iconic = self._is_iconic()
        cur = self.current_model()
        options: list[str] = []
        try:
            options = self._open_model_menu(allow_mouse=False)
            cur = self._selected_model() or cur
        finally:
            self._close_model_menu()
            if was_iconic:
                self._restore_focus(prev_fg, was_iconic)
        return {"current": cur, "models": options}

    def set_model(self, name: str, log=None) -> str:
        """切换当前对话的模型（模式选择器 → 单选）。返回切换后的模型名；失败抛 PageNotReady。"""
        say = log or self.log
        target = normalize_model(name)
        if not target:
            return self.current_model()
        cur = self.current_model()
        if cur and cur.lower() == target.lower():
            return cur
        prev_fg = int(_user32.GetForegroundWindow())
        was_iconic = self._is_iconic()
        chosen = ""
        try:
            self._close_model_menu()
            options = self._open_model_menu(allow_mouse=True)
            if not options:
                if desktop_locked():
                    raise PageNotReady("桌面处于锁屏状态，Gemini 应用界面被挂起，无法读取模型列表；请先解锁屏幕后重试。")
                raise PageNotReady("打开模式选择器后没有读到可选的模型列表（Gemini 应用界面可能未刷新，请解锁屏幕/点开应用窗口后重试）")
            radios = self._model_radios()
            hit = None
            for el, raw in radios:
                label = _parse_model_from_radio(raw)
                if label.lower() == target.lower():
                    hit, chosen = el, label
                    break
            if hit is None:
                avail = " / ".join(options)
                raise PageNotReady(f"模式选择器里没有模型「{name}」。可选：{avail}")

            def _is_active() -> bool:
                now = self.current_model()
                return bool(now) and now.lower() == chosen.lower()

            # 方式一：SelectionItem.Select()（后台可用，最先尝试）
            try:
                hit.GetCurrentPattern(10010).QueryInterface(self.UIA.IUIAutomationSelectionItemPattern).Select()
            except Exception:
                pass
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and not _is_active():
                time.sleep(0.3)
            if not _is_active():
                # 方式二：真实鼠标点击该单选项（需要前台）
                if self._focus_window():
                    time.sleep(0.2)
                    radios2 = self._model_radios()
                    hit2 = None
                    for el, raw in radios2:
                        if _parse_model_from_radio(raw).lower() == chosen.lower():
                            hit2 = el
                            break
                    if hit2 is None:
                        # 菜单可能被收起，重新展开
                        self._open_model_menu(allow_mouse=True)
                        for el, raw in self._model_radios():
                            if _parse_model_from_radio(raw).lower() == chosen.lower():
                                hit2 = el
                                break
                    if hit2 is not None:
                        self._mouse_click_element(hit2)
                    deadline = time.monotonic() + 4.0
                    while time.monotonic() < deadline and not _is_active():
                        time.sleep(0.3)
            if not _is_active():
                # 按钮文案可能滞后：重新展开读“已选中”兜底
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline:
                    sel = self._read_selected_from_menu()
                    if sel and sel.lower() == chosen.lower():
                        return chosen
                    time.sleep(0.5)
                extra = "当前桌面处于锁屏状态，界面被系统挂起；" if desktop_locked() else ""
                raise PageNotReady(
                    f"模型切换未生效：目标「{chosen}」，但模式选择器仍显示「{self.current_model() or '未知'}」。"
                    f"{extra}请解锁桌面并保持 Gemini 应用窗口可见后重试。"
                )
        finally:
            self._close_model_menu()
            self._restore_focus(prev_fg, was_iconic)
        say(f"已切换模型 → {chosen}")
        return chosen

    # ---------------------------- 任务模式 + 已连接文件夹 ---------------------------- #

    def toggle_states(self) -> dict:
        """返回 {'对话': bool, '任务': bool} 的 ToggleState（读不到的不在字典里）。"""
        out: dict = {}
        for nm, e in self._buttons():
            label = _SEGMENTS.get(nm)
            if not label:
                continue
            if label in out:
                return {}
            try:
                tp = e.GetCurrentPattern(10015).QueryInterface(self.UIA.IUIAutomationTogglePattern)
                state = int(tp.CurrentToggleState)
                if state not in (0, 1):
                    return {}
                out[label] = bool(state)
            except Exception:
                return {}
        return out

    def is_task_mode(self) -> bool:
        states = self.toggle_states()
        if states == {"任务": True, "对话": False}:
            return True
        if states == {"任务": False, "对话": True}:
            return False
        raise PageNotReady("无法从唯一的 Chat/Task 控件确认当前模式；不推断为普通聊天。")

    def _toggle_segment(self, label: str, timeout: float = 10.0) -> None:
        matches = [e for nm, e in self._buttons() if _SEGMENTS.get(nm) == label]
        btn = matches[0] if len(matches) == 1 else None
        if btn is None:
            raise PageNotReady(f"当前界面找不到「{label}」模式切换按钮")
        try:
            btn.GetCurrentPattern(10015).QueryInterface(self.UIA.IUIAutomationTogglePattern).Toggle()
        except Exception as exc:
            raise PageNotReady(f"切换「{label}」模式失败：{exc}") from exc
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ts = self.toggle_states()
            if label == "任务" and ts == {"任务": True, "对话": False}:
                return
            if label == "对话" and ts == {"任务": False, "对话": True}:
                return
            time.sleep(0.3)
        raise PageNotReady(f"点击「{label}」后界面没有切到{label}模式")

    def enter_task_mode(self, timeout: float = 10.0) -> None:
        """把新对话切到「任务」模式（TogglePattern.Toggle，后台可完成）。"""
        if self.is_task_mode():
            return
        self._toggle_segment("任务", timeout=timeout)

    def enter_chat_mode(self, timeout: float = 10.0) -> None:
        """确保新对话处于「对话」模式（应用会记住上次切到的模式，可能默认开成任务模式）。"""
        if not self.is_task_mode():
            return
        self._toggle_segment("对话", timeout=timeout)

    def _mouse_click_element(self, element) -> bool:
        """Click only if both the foreground HWND and the UIA hit-tested element still match."""
        def hits(x, y):
            if not self._foreground_is_self():
                return False
            # comtypes' generated UIAutomationClient expects its exact tagPOINT struct.
            point = self.UIA.tagPOINT(x, y)
            hit = self.uia.ElementFromPoint(point)
            return bool(hit and self.uia.CompareElements(hit, element))

        try:
            r = element.CurrentBoundingRectangle
            cx, cy = (r.left + r.right) // 2, (r.top + r.bottom) // 2
            if cx <= 0 and cy <= 0:
                return False
            pt = wt.POINT()
            _user32.GetCursorPos(ctypes.byref(pt))
            if not hits(cx, cy):
                return False
            _user32.SetCursorPos(int(cx), int(cy))
            time.sleep(0.08)
            if not hits(cx, cy):
                _user32.SetCursorPos(pt.x, pt.y)
                return False
            _user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
            time.sleep(0.05)
            _user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
            time.sleep(0.05)
            _user32.SetCursorPos(pt.x, pt.y)
            return True
        except Exception:
            return False

    def _find_folder_chip(self):
        chips = [(nm, e) for nm, e in self._buttons() if "folder-chip" in (e.CurrentClassName or "").split()]
        return chips[0] if len(chips) == 1 else (None, None)

    def _has_remove_folder_button(self):
        names = {"移除附加的文件夹", "Remove attached folder"}
        return any(n in names for n, _ in self._buttons())

    def folder_attached(self, mount_path: str) -> bool:
        _, chip = self._find_folder_chip()
        want = _windows_path(mount_path)
        return bool(want and chip is not None and self._has_remove_folder_button() and _element_paths(chip) == {want})

    def attach_folder(self, mount_path: str, timeout: float = 15.0, *, expected_binding=None) -> None:
        """Authorize an exact registry root, choose one exact UI path, then verify the chip."""
        want = _windows_path(mount_path)
        key = active_account_key()
        if expected_binding is not None and key != expected_binding:
            raise ConvNotFound("账号已变化，未附加目录。")

        def authorized():
            return bool(key and want and key == active_account_key() and want in {_windows_path(m) for m in connected_mounts(expected_binding=key)})

        if not authorized():
            raise PageNotReady("当前账号或目标文件夹未获唯一确认；不附加。")
        if self.folder_attached(mount_path):
            return
        if self._has_remove_folder_button():
            raise PageNotReady("已有附件的完整路径或归属不符；不会替换。")
        prev_fg = int(_user32.GetForegroundWindow())
        was_iconic = self._is_iconic()
        ok = False
        try:
            if not self._focus_window():
                raise PageNotReady("无法把 Gemini 应用窗口切到前台以点击「文件夹」按钮")
            # 刚切到任务模式时 folder-chip 可能还没渲染进 UIA 树：轮询等待最多 10 秒
            chip = None
            chip_name = ""
            chip_deadline = time.monotonic() + 10.0
            while time.monotonic() < chip_deadline:
                chip_name, chip = self._find_folder_chip()
                if chip is not None:
                    break
                time.sleep(0.3)
            if chip is None:
                raise PageNotReady("任务模式下找不到「文件夹」按钮（folder-chip）")
            if not authorized() or not self._foreground_is_self() or not self._mouse_click_element(chip):
                raise PageNotReady("未能确认目标并打开文件夹选择器。")
            # 等弹出文件夹选择菜单
            popup_deadline = time.monotonic() + 5.0
            items: list = []
            while time.monotonic() < popup_deadline:
                items = []
                for e in self._find_all(50007):  # ListItem
                    try:
                        if "folder-menu-item" in (e.CurrentClassName or "").split():
                            items.append(e)
                    except Exception:
                        pass
                if items:
                    break
                time.sleep(0.25)
            if not items:
                raise PageNotReady("点击「文件夹」后没有弹出文件夹选择菜单")
            target = _unique_folder_item(items, want)
            if not authorized() or not self._foreground_is_self():
                raise PageNotReady("选择前账号、文件夹授权或前台窗口已变化。")
            try:
                target.GetCurrentPattern(10010).QueryInterface(self.UIA.IUIAutomationSelectionItemPattern).Select()
            except Exception:
                if not self._invoke(target):
                    raise PageNotReady("无法在已核验的唯一文件夹项上执行 UIA 选择。")
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if authorized() and self.folder_attached(mount_path):
                    ok = True
                    break
                time.sleep(0.4)
        finally:
            self._restore_focus(prev_fg, was_iconic)
        if not ok:
            raise PageNotReady("已选择菜单项，但无法从附件控件确认同一完整路径；禁止发送任务。")

    # ---------------------------- 会话重命名 / 中途插话 ---------------------------- #

    @staticmethod
    def _sidebar_title(label):
        match = re.fullmatch(r'(?:“([^”]+)”的更多选项|More options for [“"]([^”"]+)[”"])', label)
        return (match.group(1) or match.group(2)) if match else ""

    def _sidebar_conv_menu_buttons(self):
        out = []
        for nm, e in self._buttons():
            if not self._sidebar_title(nm):
                continue
            try:
                r = e.CurrentBoundingRectangle
            except Exception:
                continue
            if r.right <= 0 or r.left > 340 or r.right > 340:
                continue
            out.append((r.top, nm, e, r))
        out.sort(key=lambda x: x[0])
        return out

    def sidebar_conversations(self) -> list[str]:
        """返回侧栏会话标题列表（按界面从上到下顺序，通常顶部为最近/当前的对话）。"""
        return [self._sidebar_title(nm) for _top, nm, _e, _r in self._sidebar_conv_menu_buttons()]

    def rename_conversation(self, new_title: str, *, old_title: str = "", timeout: float = 15.0) -> str:
        """重命名侧栏对话。old_title 指定则定位同名项，否则取最顶部（最近/当前）对话。成功返回新标题。"""
        title = (new_title or "").strip()[:28]
        if not title:
            raise PageNotReady("重命名标题为空")
        with self._temporarily_visible():
            if not self._focus_window():
                raise PageNotReady("无法把 Gemini 应用窗口切到前台以重命名对话")
            convs = self._sidebar_conv_menu_buttons()
            if not convs:
                raise PageNotReady("侧栏里找不到可重命名的对话")
            if not getattr(self, "_bound_marker", "") or not self._same_context():
                raise PageNotReady("无法核验当前任务身份，不重命名对话。")
            suffix = " - Google Gemini"
            doc_title = self._doc_text()[0].strip()
            current = doc_title[:-len(suffix)] if doc_title.endswith(suffix) else ""
            want = old_title.strip() or current
            targets = [e for _top, nm, e, _r in convs if self._sidebar_title(nm) == want]
            if not current or current != want or len(targets) != 1 or not self._foreground_is_self():
                raise PageNotReady("当前对话标题不可核验、不同或重名；不使用侧栏第一项。")
            target = targets[0]
            if not self._mouse_click_element(target):
                raise PageNotReady("无法点击会话的「更多选项」")
            rename_el = None
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and rename_el is None:
                time.sleep(0.2)
                with contextlib.suppress(Exception):
                    choices = [e for e in self._find_all(50011) if (e.CurrentName or "").strip() in ("重命名", "Rename")]
                    rename_el = choices[0] if len(choices) == 1 else None
            if rename_el is None:
                if self._foreground_is_self():
                    _tap(0x1B)
                raise PageNotReady("会话菜单里找不到「重命名」项")
            try:
                rename_el.GetCurrentPattern(10000).QueryInterface(self.UIA.IUIAutomationInvokePattern).Invoke()
            except Exception:
                self._mouse_click_element(rename_el)
            edit = None
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and edit is None:
                time.sleep(0.2)
                with contextlib.suppress(Exception):
                    choices = [e for e in self._conversation_controls(50004) if (e.CurrentName or "").strip()
                               in ("重命名此对话", "Rename this chat", "Rename this conversation")]
                    edit = choices[0] if len(choices) == 1 else None
            if edit is None:
                if self._foreground_is_self():
                    _tap(0x1B)
                raise PageNotReady("重命名对话框未出现输入框")
            try:
                edit.GetCurrentPattern(10002).QueryInterface(self.UIA.IUIAutomationValuePattern).SetValue(title)
            except Exception as exc:
                if self._foreground_is_self():
                    _tap(0x1B)
                raise PageNotReady(f"写入新标题失败：{exc}") from exc
            time.sleep(0.25)
            confirm = None
            with contextlib.suppress(Exception):
                choices = [e for e in self._find_all(50000) if (e.CurrentName or "").strip() in ("重命名", "Rename")]
                confirm = choices[0] if len(choices) == 1 else None
            if confirm is None:
                if self._foreground_is_self():
                    _tap(0x1B)
                raise PageNotReady("重命名对话框缺少「重命名」确认按钮")
            try:
                confirm.GetCurrentPattern(10000).QueryInterface(self.UIA.IUIAutomationInvokePattern).Invoke()
            except Exception:
                self._mouse_click_element(confirm)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                time.sleep(0.3)
                if title in self.sidebar_conversations():
                    return title
            raise PageNotReady(f"已提交重命名，但侧栏未出现标题「{title}」")

    def _stop_generation(self, guard, timeout: float = 20.0) -> bool:
        names = {"停止回答", "停止生成", "Stop response", "Stop generating"}
        buttons = [e for n, e in self._buttons() if n in names]
        if len(buttons) != 1 or not guard() or not self._invoke(buttons[0]):
            return False
        deadline = time.monotonic() + timeout
        confirmed = False
        while time.monotonic() < deadline:
            if not guard():
                return False
            if not self.snapshot().get("stop"):
                return True
            matches = [e for n, e in self._buttons() if n in ("是，取消", "确认停止", "Yes, cancel")]
            if matches and not confirmed:
                if len(matches) != 1 or not guard() or not self._invoke(matches[0]):
                    return False
                confirmed = True
            time.sleep(0.3)
        return False

    def interject(self, prompt: str, say=None, *, marker="", before_send=None) -> None:
        log = say or self.log
        if not prompt.strip() or not marker:
            raise PageNotReady("没有可验证的当前任务标记或插话指令。")

        def safe_to_stop():
            if before_send is not None and before_send() is False:
                return False
            return self._foreground_is_self() and self._same_context(marker) and self._value()[1]

        with self._temporarily_visible():
            if not self._same_context(marker) or not self._focus_window() or not safe_to_stop():
                raise PageNotReady("当前任务、焦点或空草稿未确认；不停止、不键入。")
            if self.snapshot().get("stop") and not self._stop_generation(safe_to_stop):
                raise SendFailed("未确认同一会话停止；不键入。")
            if not safe_to_stop() or self.snapshot().get("stop"):
                raise PageNotReady("停止后对话或输入框状态改变；保持草稿，不发送。")
            # Preserve the outer ask()'s minimization/focus restoration state.
            saved = getattr(self, "_wait_state", None)
            try:
                # A new steer is a new user turn: the old marker cannot prove receipt.
                import uuid
                receipt = "GeminiDock-steer:" + uuid.uuid4().hex
                self._submit(prompt + "\n" + receipt, log, before_send=before_send,
                             context_marker=marker, receipt_marker=receipt)
                self._bound_marker = receipt
            finally:
                self._wait_state = saved

    @staticmethod
    def _consume_steer_file(path: str) -> str:
        if not path:
            return ""
        p = Path(path)
        if not p.is_file():
            return ""
        try:
            txt = p.read_text(encoding="utf-8-sig", errors="replace").strip()
        except OSError:
            return ""
        if not txt:
            return ""
        with contextlib.suppress(OSError):
            p.unlink()
        return txt

    def setup_task_chat(self, mount_path: str, *, expected_binding=None) -> None:
        """新对话 → 任务模式 → 附加已连接文件夹（期间临时恢复可见，避免最小化冻结 UIA 状态）。"""
        with self._temporarily_visible():
            self.enter_task_mode()
            self.attach_folder(mount_path, expected_binding=expected_binding)
            self._bound_mount = mount_path

    def ask_task(self, prompt: str, result_path, *, timeout_sec: float = 900.0, poll_sec: float = 1.0, on_sent=None, log=None, steer_file: str = "", marker: str = "", before_send=None) -> dict:
        """任务模式：发送提示词后等待 Gemini 自己把成果写进 result.md（末行 DONE）。"""
        from pathlib import Path

        say = log or self.log
        say(f"任务模式发送任务书指令（{len(prompt)} 字符）…")
        receipt = self._submit(prompt, say, before_send=before_send, receipt_marker=marker)
        self._bound_marker = marker
        self._notify_sent(on_sent, receipt)
        del receipt
        say("指令已送达，等待 Gemini 在已连接文件夹里写出 result.md…")

        rp = Path(result_path)
        sent_at = time.monotonic()
        deadline = sent_at + timeout_sec
        last_report = 0.0
        max_bytes = 0
        while time.monotonic() < deadline:
            self._verify_after_submit(before_send)
            steer = self._consume_steer_file(steer_file)
            if steer:
                say("检测到中途插话文件，停止当前生成并发送新指令…")
                self.interject(steer, say, marker=self._bound_marker, before_send=before_send)
                say("中途指令已发出，继续等待 result.md…")
                last_report = 0.0
            # 文件为准（与原版契约一致）
            if rp.is_file():
                self._verify_after_submit(before_send)
                if not self._same_context(self._bound_marker):
                    raise ConvNotFound("读取文件前对话、目录或标记无法核实；不读结果。")
                try:
                    raw = rp.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    raw = ""
                size = len(raw.encode("utf-8", errors="replace"))
                if size > max_bytes:
                    max_bytes = size
                lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
                if lines and lines[-1].strip("`*_ \t\r") == "DONE":
                    title = self.snapshot()["title"]
                    self._verify_after_submit(before_send)
                    if not self._same_context(self._bound_marker):
                        raise ConvNotFound("文件完成时对话、目录或标记无法核实；不返回结果。")
                    say(f"result.md 已完成（{len(lines)} 行，{size} 字节）")
                    return {"text": raw.strip() + "\n", "conv_id": "", "title": title, "ui": "native-task", "already_written": True}
            now = time.monotonic()
            if now - last_report >= 10.0:
                last_report = now
                say(f"  任务进行中… 已跑 {fmt_elapsed(now - sent_at)} · result.md {max_bytes} 字节")
            time.sleep(poll_sec)

        # 超时：保留 Gemini 已写的部分 result.md（不覆盖）
        raise ReplyTimeout(f"等待 Gemini 任务写出 result.md 超时（{timeout_sec:.0f}s，已写 {max_bytes} 字节）", partial="")

    def ask(self, prompt: str, *, timeout_sec: float = 900.0, stable_sec: float = 2.0, poll_sec: float = 0.8, on_sent=None, log=None, marker: str = "", steer_file: str = "", before_send=None) -> dict:
        say = log or self.log
        if not _marker_match(prompt, marker) or prompt.count(marker) != 1:
            raise PageNotReady("缺少当前任务的唯一消息标记；不发送。")
        doc = self._doc()
        if doc is None or not self.uia.CompareElements(doc, getattr(self, "_bound_doc", None)):
            raise ConvNotFound("发送前无法确认已绑定文档。")
        try:
            if any(_marker_match(self._node_text(body), marker)
                   for role, _, body in self._turn_nodes(doc) if role == "user"):
                raise ConvNotFound("当前任务标记在发送前已存在；不重发。")
        except ConvNotFound:
            raise
        except Exception as exc:
            raise ConvNotFound("无法排除已有相同任务；不发送。") from exc
        receipt = self._submit(prompt, say, keep_visible=True, before_send=before_send, receipt_marker=marker)
        self._bound_marker = marker
        try:
            self._notify_sent(on_sent, receipt)
            del receipt
            say("已发送，等待回答生成…")

            deadline = time.monotonic() + timeout_sec
            last_reply = None
            last_text = ""
            stable_since = None
            while time.monotonic() < deadline:
                if steer_file and Path(steer_file).is_file():
                    raise ConvNotFound("普通聊天收到插话请求，原回复不再可归属；保留插话文件，不停止或发送。")
                if (before_send is not None and before_send() is False) or not self._same_context(marker):
                    raise ConvNotFound("当前视图、任务或用户轮次已经变化；不返回内容。")
                state = self.snapshot()
                doc = self._doc()
                if doc is None or not self.uia.CompareElements(doc, self._bound_doc):
                    raise ConvNotFound("聊天文档已经变化；不返回内容。")
                reply, text = self._adjacent_answer(doc, marker, prompt)
                # Independent *negative* cross-check only. A flat page never supplies
                # the answer. Reject extra/unknown turns and stopped-output notices.
                if text and not state["stop"] and _reply_after_marker(state["doc"], marker) != (True, text):
                    raise ConvNotFound("页面与来源消息的边界或正文不同，或已停止；不返回内容。")
                if last_reply is not None and (reply is None or not self.uia.CompareElements(reply, last_reply)):
                    raise ConvNotFound("正在等待的回复节点已被替换；不返回内容。")
                last_reply = reply
                if state["stop"] or not text or not self._has_terminal_controls(reply):
                    stable_since = None
                elif stable_since is None or last_text != text:
                    stable_since = time.monotonic()
                elif time.monotonic() - stable_since >= max(0.1, stable_sec):
                    final = self.snapshot()
                    if (final["stop"] or _reply_after_marker(final["doc"], marker) != (True, text)
                            or not self._same_context(marker)):
                        raise ConvNotFound("返回前任务或生成状态变化；不返回内容。")
                    node2, text2 = self._adjacent_answer(self._bound_doc, marker, prompt)
                    if (node2 is None or not self.uia.CompareElements(node2, reply) or text != text2
                            or not self._has_terminal_controls(node2)
                            or (before_send is not None and before_send() is False)):
                        raise ConvNotFound("返回前消息节点或正文变化。")
                    return {"text": text + "\n", "conv_id": "", "title": state["title"], "ui": "native"}
                last_text = text
                time.sleep(poll_sec)
            raise ReplyTimeout(f"等待可归属的 Gemini 回答超时（{timeout_sec:.0f}s）；不返回部分正文。", partial="")
        finally:
            self._finish_wait()


def fmt_elapsed(sec: float) -> str:
    sec = max(0.0, float(sec))
    if sec < 60:
        return f"{sec:.0f}秒"
    return f"{sec // 60:.0f}分{sec % 60:.0f}秒"
