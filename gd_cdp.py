"""gd_cdp.py — 零第三方依赖的最小 Chrome DevTools Protocol 客户端（纯标准库）。

职责：
  1. 定位本机 Chrome / Edge；
  2. 以固定调试端口 + 独立用户数据目录启动（或复用）无头/有头浏览器；
  3. 提供极简 WebSocket 客户端与同步 CDP 会话（call / eval / 等待加载）。

仅供 GeminiDock-Win 内部使用，不保证对外 API 稳定。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- #
# 浏览器定位与启动
# --------------------------------------------------------------------------- #

_WIN_BROWSER_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]
_POSIX_BROWSER_CANDIDATES = [
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]


def find_browser() -> str | None:
    """按 环境变量 → 常见安装路径 → PATH 的顺序定位 Chromium 系浏览器。"""
    env = os.environ.get("GEMINIDOCK_BROWSER", "").strip().strip('"')
    if env:
        if os.path.isfile(env):
            return env
        found = shutil.which(env)
        if found:
            return found
    candidates = _WIN_BROWSER_CANDIDATES if os.name == "nt" else _POSIX_BROWSER_CANDIDATES
    for cand in candidates:
        if os.path.isfile(cand):
            return cand
    for name in ("google-chrome", "chrome", "chromium", "msedge", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    return None


def default_ua_version(browser_path: str) -> str:
    """从安装目录推断 Chrome 主版本号，用于拼接正常 UA（避免 HeadlessChrome 标识）。"""
    try:
        app_dir = Path(browser_path).resolve().parent
        # <Application>/<version>/chrome.exe  → 取 Application 目录下形如 x.y.z.w 的子目录
        for base in (app_dir.parent, app_dir):
            versions = []
            for child in base.iterdir():
                if child.is_dir():
                    parts = child.name.split(".")
                    if len(parts) >= 3 and all(p.isdigit() for p in parts[:3]):
                        versions.append((tuple(int(p) for p in parts[:3]), child.name))
            if versions:
                versions.sort(reverse=True)
                return versions[0][1]
    except OSError:
        pass
    return "131.0.0.0"


def _normal_ua(browser_path: str) -> str:
    ver = default_ua_version(browser_path)
    if sys.platform == "win32":
        plat = "Windows NT 10.0; Win64; x64"
    elif sys.platform == "darwin":
        plat = "Macintosh; Intel Mac OS X 10_15_7"
    else:
        plat = "X11; Linux x86_64"
    return f"Mozilla/5.0 ({plat}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{ver} Safari/537.36"


# --------------------------------------------------------------------------- #
# HTTP 探测
# --------------------------------------------------------------------------- #


def http_json(port: int, path: str, method: str = "GET", timeout: float = 3.0) -> Any:
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
    # Local CDP must not use a configured proxy or follow a redirect elsewhere.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError("Oversized CDP response")
    raw = raw.decode("utf-8")
    return json.loads(raw) if raw.strip() else {}


def browser_version(port: int, timeout: float = 1.5) -> dict | None:
    """调试端口存活则返回 /json/version 内容，否则 None。"""
    try:
        return http_json(port, "/json/version", timeout=timeout)
    except Exception:
        return None


def list_pages(port: int, timeout: float = 3.0) -> list[dict]:
    try:
        data = http_json(port, "/json/list", timeout=timeout)
        return [t for t in data if isinstance(t, dict) and t.get("type") == "page"]
    except Exception:
        return []


# --------------------------------------------------------------------------- #
# 启动 / 复用 / 关闭
# --------------------------------------------------------------------------- #


_ACTIVE = {}
_OWNER_MARKER = ".geminidock-browser-owner-v1"


def _marker(profile: Path, create: bool = False) -> str:
    path = profile / _OWNER_MARKER
    if path.is_symlink():
        raise BrowserStartFailed("浏览器所有权标记不能为链接")
    if not path.exists() and create:
        profile.mkdir(parents=True, exist_ok=True)
        # Never claim an existing user or legacy profile. Give a fresh, empty
        # directory explicitly; do not inspect, migrate or copy browser storage.
        if next(profile.iterdir(), None) is not None:
            raise BrowserStartFailed("浏览器目录非空且无本工具标记；请指定新的空专用目录，不会接管原配置")
        try:
            with path.open("x", encoding="ascii") as out:
                out.write(secrets.token_hex(24))
        except FileExistsError:
            pass
    try:
        with path.open(encoding="ascii") as inp:
            value = inp.read(50)
    except (OSError, UnicodeError):
        value = ""
    if not re.fullmatch("[0-9a-f]{48}", value):
        raise BrowserStartFailed("无法证明专用浏览器配置归属")
    return value


def _owner_ws(port: int, profile: Path, timeout: float = 3.0) -> str:
    marker = _marker(profile)
    info = browser_version(port, timeout=timeout) or {}
    ws = str(info.get("webSocketDebuggerUrl") or "")
    u = urllib.parse.urlsplit(ws)
    if u.port != port or not u.path.startswith("/devtools/browser/"):
        raise BrowserStartFailed("无法确认本工具的浏览器调试端点")
    cdp = CDPSession(ws, timeout=timeout)
    try:
        # Local metadata check only; never inspect cookies, login storage or passwords.
        argv = cdp.call("Browser.getBrowserCommandLine", timeout=timeout).get("arguments", [])
        dirs = [os.path.normcase(os.path.realpath(a.split("=", 1)[1])) for a in argv
                if isinstance(a, str) and a.startswith("--user-data-dir=")]
        if ("--geminidock-owner=" + marker not in argv or
                dirs != [os.path.normcase(os.path.realpath(profile))]):
            raise BrowserStartFailed("调试端口不是经验证的专用浏览器；未使用该端口")
    finally:
        cdp.close()
    return ws


def ensure_browser(
    port: int,
    profile_dir: Path,
    headless: bool = True,
    start_url: str = "about:blank",
    timeout: float = 30.0,
) -> tuple[str, bool]:
    """确保调试端口可用。返回 (浏览器可执行文件路径, 是否本次新启动)。

    浏览器以分离进程启动，CLI 退出后仍常驻（保留登录态、加快下次派发）。
    """
    browser = find_browser()
    if not browser:
        raise BrowserNotFound("未找到 Chrome / Edge，请安装 Chrome 或设置 GEMINIDOCK_BROWSER 指向 chrome.exe")

    profile_dir = profile_dir.resolve()
    if browser_version(port) is not None:
        _owner_ws(port, profile_dir)
        _ACTIVE[port] = profile_dir
        return browser, False
    marker = _marker(profile_dir, create=True)
    if start_url != "about:blank" and not origin_matches(start_url, OFFICIAL_ORIGIN):
        raise BrowserStartFailed("拒绝打开未经验证的起始网址")

    profile_dir.mkdir(parents=True, exist_ok=True)
    args: list[str] = [
        browser,
        f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--enable-automation",
        "--geminidock-owner=" + marker,
        "--no-default-browser-check",
        "--disable-popup-blocking",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-features=Translate,TranslateUI,OptimizationHints,MediaRouter,msEdgeTranslate",
        "--disable-sync",
        "--hide-crash-restore-bubble",
        "--window-size=1280,960",
        f"--user-agent={_normal_ua(browser)}",  # 无头模式默认 UA 带 HeadlessChrome，会触发站点兼容提示
    ]
    if headless:
        args.append("--headless=new")
    args.append(start_url)

    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        # 脱离控制台 + 独立进程组：不弹黑框，父进程退出后浏览器常驻
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(args, **kwargs)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if browser_version(port) is not None:
            _owner_ws(port, profile_dir)
            _ACTIVE[port] = profile_dir
            return browser, True
        time.sleep(0.25)
    raise BrowserStartFailed(f"浏览器调试端口 {port} 在 {timeout:.0f}s 内未就绪（可设置 GEMINIDOCK_HEADFUL=1 排查，或检查 {profile_dir} 是否被其它 Chrome 实例占用）")


def close_browser(port: int, timeout: float = 5.0, *, profile_dir: Path | None = None) -> bool:
    """请求浏览器自己退出（Browser.close），失败则返回 False。"""
    ver = browser_version(port)
    if not ver:
        return True
    profile = profile_dir or _ACTIVE.get(port)
    if not profile:
        return False
    try:
        ws_url = _owner_ws(port, profile.resolve(), timeout)
        ws = WebSocket.connect(ws_url, timeout=timeout)
        try:
            ws.send_text(json.dumps({"id": 1, "method": "Browser.close"}))
            time.sleep(0.3)
        finally:
            ws.close()
    except Exception:
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if browser_version(port, timeout=0.5) is None:
            return True
        time.sleep(0.2)
    return False


class BrowserNotFound(RuntimeError):
    pass


class BrowserStartFailed(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# WebSocket (RFC 6455 客户端最小实现)
# --------------------------------------------------------------------------- #


class WebSocketError(RuntimeError):
    pass


class WebSocket:
    def __init__(self, host: str, port: int, path: str, timeout: float = 30.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        self._buf = bytearray()
        self._closed = False
        self._handshake(host, port, path)

    @classmethod
    def connect(cls, ws_url: str, timeout: float = 30.0) -> "WebSocket":
        u = urllib.parse.urlsplit(ws_url)
        if (u.scheme != "ws" or u.hostname not in {"127.0.0.1", "localhost", "::1"}
                or u.username is not None or u.password is not None or not u.port
                or not u.path.startswith("/devtools/") or u.query or u.fragment):
            raise WebSocketError("拒绝非本机或异常的调试通道")
        # Connect to a numeric loopback address, even for localhost.
        return cls("::1" if u.hostname == "::1" else "127.0.0.1", u.port, u.path, timeout=timeout)

    def _handshake(self, host: str, port: int, path: str) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise WebSocketError("WebSocket 握手期间连接被关闭")
            data += chunk
            if len(data) > 65536:
                raise WebSocketError("WebSocket 握手响应过长")
        head, _, rest = data.partition(b"\r\n\r\n")
        first = head.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
        if " 101 " not in first + " ":
            raise WebSocketError(f"WebSocket 握手失败：{first}")
        if rest:
            self._buf.extend(rest)
        expected = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()).decode("ascii")
        if expected.encode("ascii") not in head:
            # 部分实现不返回或不标准，不阻断，仅忽略
            pass

    # -- 发送 -------------------------------------------------------------- #

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray()
        header.append(0x80 | opcode)
        length = len(payload)
        # 客户端帧必须掩码
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass

    # -- 接收 -------------------------------------------------------------- #

    def _read_exact(self, n: int, deadline: float) -> bytes:
        while len(self._buf) < n:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("等待 CDP 消息超时")
            self.sock.settimeout(remaining)
            try:
                chunk = self.sock.recv(max(4096, min(n - len(self._buf), 262144)))
            except socket.timeout:
                raise TimeoutError("等待 CDP 消息超时")
            if not chunk:
                raise WebSocketError("WebSocket 连接被对端关闭")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def recv_text(self, deadline: float) -> str:
        """读取一条完整文本消息（自动处理分片、ping/pong、close）。"""
        fragments: list[bytes] = []
        while True:
            b0, b1 = self._read_exact(2, deadline)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2, deadline))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8, deadline))[0]
            mask = self._read_exact(4, deadline) if masked else b""
            payload = self._read_exact(length, deadline) if length else b""
            if masked:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            if opcode == 0x9:  # ping
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:  # close
                self._closed = True
                raise WebSocketError("浏览器关闭了调试连接")
            if opcode in (0x1, 0x2, 0x0):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")


# --------------------------------------------------------------------------- #
# 同步 CDP 会话
# --------------------------------------------------------------------------- #


class CDPError(RuntimeError):
    def __init__(self, message: str, code: int = -1):
        super().__init__(message)
        self.code = code


class CDPSession:
    """单页同步 CDP 会话；仅返回当前请求的响应，不记录无关浏览器事件。"""

    def __init__(self, ws_url: str, timeout: float = 30.0):
        self.ws = WebSocket.connect(ws_url, timeout=timeout)
        self._next_id = 0
        self.default_timeout = timeout

    def close(self) -> None:
        self.ws.close()

    def call(self, method: str, params: dict | None = None, timeout: float | None = None) -> dict:
        self._next_id += 1
        msg_id = self._next_id
        payload: dict[str, Any] = {"id": msg_id, "method": method}
        if params:
            payload["params"] = params
        self.ws.send_text(json.dumps(payload, ensure_ascii=False))
        deadline = time.monotonic() + (timeout if timeout is not None else self.default_timeout)
        while True:
            raw = self.ws.recv_text(deadline)
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if msg.get("id") == msg_id:
                if "error" in msg:
                    err = msg["error"]
                    raise CDPError(str(err.get("message") or err), int(err.get("code", -1)))
                return msg.get("result") or {}
            # Unsolicited events may contain private UI/console data. No consumer
            # needs them: do not retain or act on dialogs, downloads, or account pages.

    def eval(self, expression: str, *, await_promise: bool = True, timeout: float | None = None, return_by_value: bool = True) -> Any:
        res = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "awaitPromise": await_promise,
                "returnByValue": return_by_value,
                "userGesture": True,
            },
            timeout=timeout,
        )
        if res.get("exceptionDetails"):
            det = res["exceptionDetails"]
            desc = (det.get("exception") or {}).get("description") or det.get("text") or "JS exception"
            raise CDPError(f"页面脚本异常：{desc}")
        if return_by_value:
            return (res.get("result") or {}).get("value")
        return (res.get("result") or {}).get("objectId")


OFFICIAL_ORIGIN = "https://gemini.google.com"


def trusted_origin(test_origin: str | None = None) -> str:
    """No config/env override. Only explicit test callers can opt into numeric loopback HTTP."""
    if test_origin is None:
        return OFFICIAL_ORIGIN
    u = urllib.parse.urlsplit(test_origin)
    if (u.scheme != "http" or u.hostname != "127.0.0.1" or not u.port
            or test_origin != f"http://127.0.0.1:{u.port}"):
        raise ValueError("test_origin requires an exact loopback HTTP origin with a port")
    return test_origin


def origin_matches(url: str, origin: str) -> bool:
    try:
        if not isinstance(url, str) or any(ord(c) <= 32 or c == chr(92) for c in url):
            return False
        u, allowed = urllib.parse.urlsplit(url), urllib.parse.urlsplit(origin)
        return (u.scheme == allowed.scheme and u.hostname == allowed.hostname
                and u.username is None and u.password is None
                and (u.port if u.port is not None else 443 if u.scheme == "https" else 80)
                == (allowed.port or (443 if allowed.scheme == "https" else 80)))
    except (TypeError, ValueError):
        return False


def attach_page(port: int, url_prefix: str, create_url: str | None = None, *,
                test_origin: str | None = None) -> CDPSession:
    origin = trusted_origin(test_origin)
    if not origin_matches(url_prefix, origin) or (create_url and not origin_matches(create_url, origin)):
        raise CDPError("拒绝未经授权的网页来源")
    profile = _ACTIVE.get(port)
    if not profile:
        raise CDPError("没有已验证的专用浏览器会话")
    _owner_ws(port, profile)
    # A fresh work tab cannot overwrite a user's draft in another same-origin tab.
    # Reopening a persistent conversation happens by explicit, validated route.
    target = create_url or url_prefix
    chosen = http_json(port, "/json/new?" + urllib.parse.quote(target, safe=""), method="PUT")
    if not isinstance(chosen, dict) or not origin_matches(chosen.get("url"), origin):
        raise CDPError("不能确认目标标签页来源")
    ws_url = chosen.get("webSocketDebuggerUrl") or ""
    ws = urllib.parse.urlsplit(ws_url)
    if ws.port != port or not ws.path.startswith("/devtools/page/"):
        raise CDPError("拒绝不匹配的页面调试端点")
    return CDPSession(ws_url)
