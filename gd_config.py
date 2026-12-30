"""Opt-in configuration, ownership ledger and local undo journal; no network or host calls."""
from __future__ import annotations

import base64
import codecs
import contextlib
import copy
import hashlib
import json
import ntpath
import os
import re
import stat
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
AGENTS = ("codex", "cursor", "claude", "antigravity")
DEFAULT = "geminidock-win"
REG = "HKCU:Environment/Path"
MAX = 32 * 1024 * 1024


class Conflict(ValueError):
    """A safe refusal; messages must not include the contents of config files."""


def digest(data):
    return None if data is None else hashlib.sha256(data).hexdigest()


def encoded(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf8")


def state_root():
    if os.name == "nt":
        return Path(os.environ["LOCALAPPDATA"]) / "GeminiDock-Win" / "Installer"
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "GeminiDock-Win" / "Installer"


def target(agent):
    home = Path.home()
    if agent == "codex":
        return Path(os.environ.get("CODEX_HOME", home / ".codex")) / "config.toml"
    if agent == "claude":
        custom = os.environ.get("CLAUDE_CONFIG_DIR")
        if custom:
            raise Conflict("检测到自定义 Claude 配置目录；未核实此模式，请手动注册。")
        return home / ".claude.json"
    return {"cursor": home / ".cursor/mcp.json", "antigravity": home / ".gemini/config/mcp_config.json"}[agent]


def guarded(path):
    p = Path(path)
    if not p.is_absolute() or ".." in p.parts:
        raise Conflict("请使用绝对路径；不接受相对路径。")
    for q in (p, *p.parents):
        try:
            s = q.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(s.st_mode) or getattr(s, "st_file_attributes", 0) & 0x400:
            raise Conflict("遇到符号链接或重解析点，已停止。")
    return p


def filebytes(path, limit=MAX):
    p = guarded(path)
    try:
        s = p.lstat()
        if not stat.S_ISREG(s.st_mode):
            raise Conflict("目标不是普通文件。")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(p, flags), "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise Conflict("目标不是普通文件。")
            data = f.read(limit + 1)
    except FileNotFoundError:
        return None
    if len(data) > limit:
        raise Conflict("文件太大，拒绝修改。")
    return data


def current(key):
    if key != REG:
        return filebytes(key)
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as h:
        try:
            val, kind = winreg.QueryValueEx(h, "Path")
        except FileNotFoundError:
            return None
        if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or not isinstance(val, str):
            raise Conflict("不支持的用户 PATH 类型。")
        return encoded([kind, val])


def replace_file(path, data, expected, limit=MAX):
    """Same-directory atomic replacement. Preserve NTFS DACL for existing files."""
    p = guarded(path)
    if filebytes(p, limit) != expected:
        raise Conflict("文件在检查后已改变；请关闭宿主，稍后重试。")
    if expected == data:
        return
    if data is None:
        p.unlink()
        return
    p.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".geminidock-", dir=p.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            if expected is not None and os.name != "nt":
                os.fchmod(f.fileno(), stat.S_IMODE(p.stat().st_mode) & 0o777)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if filebytes(p, limit) != expected:
            raise Conflict("文件已被其他程序修改，拒绝覆盖。")
        if expected is None:
            # Exclusive publication. Never replace a newly created user file.
            if os.name == "nt":
                os.rename(name, p)
            else:
                os.link(name, p)
        elif os.name == "nt":
            import ctypes
            # ReplaceFileW (flags=0) preserves existing file's DACL; no ignore-ACL-errors flag.
            if not ctypes.windll.kernel32.ReplaceFileW(str(p), name, None, 0, None, None):
                raise ctypes.WinError()
        else:
            os.replace(name, p)
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def write_target(key, data, expected):
    if key != REG:
        replace_file(key, data, expected)
        return
    import winreg
    if current(REG) != expected:
        raise Conflict("用户 PATH 已改变。")
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as h:
        if data is None:
            winreg.DeleteValue(h, "Path")
        else:
            kind, val = json.loads(data)
            winreg.SetValueEx(h, "Path", 0, kind, val)


def dpapi(data, decrypt=False):
    if os.name != "nt":
        return data  # 0700 directory and 0600 file; no plaintext backup on Windows.
    import ctypes as C
    from ctypes import wintypes as W
    class Blob(C.Structure):
        _fields_ = [("size", W.DWORD), ("ptr", C.POINTER(C.c_ubyte))]
    raw = (C.c_ubyte * len(data)).from_buffer_copy(data)
    src, dst = Blob(len(data), raw), Blob()
    fn = C.windll.crypt32.CryptUnprotectData if decrypt else C.windll.crypt32.CryptProtectData
    if not fn(C.byref(src), None, None, None, None, 1, C.byref(dst)):  # UI_FORBIDDEN, CurrentUser
        raise Conflict("Windows 当前用户 DPAPI 不可用，配置未写入。")
    try:
        return C.string_at(dst.ptr, dst.size)
    finally:
        C.windll.kernel32.LocalFree(C.cast(dst.ptr, C.c_void_p))


def b64(data):
    return None if data is None else base64.b64encode(data).decode("ascii")


def un64(text):
    return None if text is None else base64.b64decode(text, validate=True)


def strict_obj(pairs):
    d = {}
    for k, v in pairs:
        if k in d:
            raise Conflict("JSON 含重复键，拒绝编辑。")
        d[k] = v
    return d


def load_doc(raw, toml):
    text = (raw or b"").decode("utf-8-sig")
    if toml:
        try:
            import tomllib
        except ImportError:
            raise Conflict("Codex 配置需要 Python 3.11+ 的 tomllib（便携版自带）。")
        return tomllib.loads(text), text
    if raw is None:
        return {}, "{}"
    return json.loads(text, object_pairs_hook=strict_obj, parse_constant=lambda _: (_ for _ in ()).throw(Conflict("无效 JSON 数字。"))), text


def json_members(s, i):
    """Map decoded JSON keys to (member start, value start, value end); validate first."""
    def ws(j):
        while j < len(s) and s[j] in " \r\n\t":
            j += 1
        return j
    i = ws(i)
    if s[i] != "{":
        raise Conflict("MCP 配置不是 JSON 对象。")
    refs, dec, i = {}, json.JSONDecoder(), ws(i + 1)
    while s[i] != "}":
        start = i
        key, i = dec.raw_decode(s, i)
        i = ws(ws(i) + 1)
        v0 = i
        _, i = dec.raw_decode(s, i)
        refs[key] = start, v0, i
        i = ws(i)
        if s[i] == ",":
            i = ws(i + 1)
    return refs, i


def json_edit(s, pos, key, value):
    refs, end = json_members(s, pos)
    if key not in refs:
        add = ("," if refs else "") + json.dumps(key, ensure_ascii=False) + ":" + encoded(value).decode()
        at = list(refs.values())[-1][2] if refs else end
        return s[:at] + add + s[at:]
    start, vs, ve = refs[key]
    if value is not None:
        return s[:vs] + encoded(value).decode() + s[ve:]
    names = list(refs)
    idx = names.index(key)
    if idx + 1 < len(names):
        return s[:start] + s[refs[names[idx + 1]][0]:]
    if idx:
        start = refs[names[idx - 1]][2]
    return s[:start] + s[ve:]


def entry(python, server, toml):
    obj = {"command": str(python), "args": ["-B", str(server)], "env": {"PYTHONIOENCODING": "utf-8"}}
    if toml:
        obj["tool_timeout_sec"] = 3600
    return obj


def registration_statuses(records, agents=None):
    """Read only this installation's selected registrations. Never execute a ledger command.

    The recorded path is a comparison value, not an authority to open an arbitrary file.
    Results contain only allowlisted host identifiers and fixed status codes.
    """
    selected = set(AGENTS if agents is None else agents) & set(AGENTS)
    result = []
    for label, rec in sorted(records.items()):
        parts = label.split(":", 2)
        if len(parts) != 3 or parts[0] != "host" or parts[1] not in selected:
            continue
        agent, name = parts[1:]
        if not isinstance(rec, dict):
            result.append((agent, "UNVERIFIED"))
            continue
        if rec.get("owner") != str(ROOT):
            continue  # Not ours: do not inspect this host's file.
        try:
            status = _registration_status(agent, name, rec)
        except (ValueError, OSError, TypeError, KeyError, IndexError, RecursionError):
            status = "UNVERIFIED"  # Never forward a parser/OS message or file contents.
        result.append((agent, status))
    return result


def _registration_status(agent, name, rec):
    path = guarded(target(agent))
    if str(path) != rec.get("path"):
        return "MISMATCH"
    raw = filebytes(path)
    if raw is None:
        return "MISSING"
    toml = agent == "codex"
    model, txt = load_doc(raw, toml)
    key = "mcp_servers" if toml else "mcpServers"
    if not isinstance(model, dict) or not isinstance(model.get(key, {}), dict):
        return "UNVERIFIED"
    if name not in model.get(key, {}):
        return "MISSING"
    actual = model[key][name]
    if (not isinstance(actual, dict) or not isinstance(actual.get("command"), str)
            or not actual["command"] or actual.get("args") != ["-B", str(ROOT / "mcp_server.py")]
            or digest(encoded(actual)) != rec.get("entry")):
        return "MISMATCH"
    if toml:
        segment = rec.get("segment")
        if not segment or txt.count(segment) != 1:
            return "MISMATCH"
    else:
        outer, _ = json_members(txt, 0)
        inner, _ = json_members(txt, outer[key][1])
        _, lo, hi = inner[name]
        if digest(txt[lo:hi].encode("utf8")) != rec.get("fragment"):
            return "MISMATCH"
    return "PASS"


def toml_block(name, obj, nl):
    j = lambda x: json.dumps(x, ensure_ascii=False)
    return nl.join(("# >>> GeminiDock managed", f"[mcp_servers.{j(name)}]",
                    "command = " + j(obj["command"]), "args = " + j(obj["args"]),
                    'env = { PYTHONIOENCODING = "utf-8" }', "tool_timeout_sec = 3600",
                    "# <<< GeminiDock managed", ""))


def edit(raw, agent, name, obj, record):
    """Byte-preserving except for our insertion/replacement; fail closed on uncertainty."""
    if not name or len(name) > 128 or any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise Conflict("服务名无效。")
    toml = agent == "codex"
    key = "mcp_servers" if toml else "mcpServers"
    model, txt = load_doc(raw, toml)
    if not isinstance(model, dict) or not isinstance(model.get(key, {}), dict):
        raise Conflict("MCP 配置表不是对象，拒绝覆盖。")
    servers = model.get(key, {})
    present = name in servers
    prior = servers.get(name)
    if not record and present:
        if obj == prior and obj is not None:
            return raw, None  # pre-existing equivalent: explicitly do not adopt
        raise Conflict("同名条目不属本安装，未覆盖。请手动核对。")
    if record and (not present or digest(encoded(prior)) != record["entry"]):
        raise Conflict("用户修改或移除了托管条目；保留现状。")
    if not record and obj is None:
        return raw, None
    before = copy.deepcopy(model)
    old_container = record["container"] if record else (key in model)
    existed = record["existed"] if record else (raw is not None)
    new_rec = None if obj is None else {"entry": digest(encoded(obj)), "container": old_container, "existed": existed}
    if toml:
        nl = "\r\n" if "\r\n" in txt else "\n"
        lead = "" if not txt or txt.endswith("\n") else nl
        new = toml_block(name, obj, nl) if obj is not None else ""
        if record:
            token = record["segment"]
            if txt.count(token) != 1:
                raise Conflict("托管 TOML 段落已被编辑或重复；保留现状。")
            lead = record["lead"]
            replacement = lead + new if new else (lead if not txt.endswith(token) else "")
            txt = txt.replace(token, replacement, 1)
        else:
            txt += lead + new
        if new_rec is not None:
            new_rec.update(segment=lead + new, lead=lead)
    else:
        refs, _ = json_members(txt, 0)
        if record:
            refs2, _ = json_members(txt, refs[key][1])
            _, lo, hi = refs2[name]
            if digest(txt[lo:hi].encode("utf8")) != record["fragment"]:
                raise Conflict("托管 JSON 段已被手动编辑；保留现状。")
        if key not in refs:
            txt = json_edit(txt, 0, key, {name: obj})
        elif obj is None and len(servers) == 1 and not old_container:
            txt = json_edit(txt, 0, key, None)
        else:
            txt = json_edit(txt, refs[key][1], name, obj)
        if new_rec is not None:
            outer, _ = json_members(txt, 0)
            inner, _ = json_members(txt, outer[key][1])
            _, lo, hi = inner[name]
            new_rec["fragment"] = digest(txt[lo:hi].encode("utf8"))
    expected = before.setdefault(key, {})
    if obj is None:
        del expected[name]
        if not expected and not old_container:
            before.pop(key)
    else:
        expected[name] = obj
    out = (codecs.BOM_UTF8 if raw and raw.startswith(codecs.BOM_UTF8) else b"") + txt.encode("utf8")
    if load_doc(out, toml)[0] != before:
        raise Conflict("写入前验证失败：会改变不相关配置。")
    if obj is None and not existed and not before and txt in ("", "{}"):
        out = None
    return out, new_rec


def path_edit(raw, target_path, rec, remove=False):
    """Pure user-PATH planner. Preserve empty components, order, type and user additions."""
    if remove and rec is None:
        return raw, None
    if ";" in target_path or "%" in target_path or '"' in target_path:
        raise Conflict("PATH 含分隔符或变量语法；可不勾选 PATH，直接使用启动器。")
    kind, val = json.loads(raw) if raw else (2, "")
    parts = val.split(";") if val else []
    normalize = lambda s: ntpath.normcase(ntpath.normpath(ntpath.expandvars(s.strip('"'))))
    matches = [i for i, x in enumerate(parts) if x and normalize(x) == normalize(target_path)]
    if remove:
        if len(matches) != 1 or parts[matches[0]] != rec["literal"]:
            raise Conflict("用户编辑了 PATH 项；不自动删除。")
        parts.pop(matches[0])
        return (encoded([kind, ";".join(parts)]) if parts or rec["was_set"] else None), None
    if matches:
        return raw, rec
    if rec:
        raise Conflict("已记录的 PATH 项由用户移除；不重复添加。")
    parts.append(target_path)
    return encoded([kind, ";".join(parts)]), {"literal": target_path, "was_set": raw is not None, "owner": str(ROOT)}


class Store:
    def __init__(self, root=None):
        self.root = guarded(root or state_root())
        self.ledger = self.root / "owned-v1.json"

    @contextlib.contextmanager
    def lock(self):
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        if os.name != "nt":
            st = self.root.stat()
            if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
                raise Conflict("备份目录不是本用户私有目录（需要 0700）。")
        with guarded(self.root / "operation.lock").open("a+b") as f:
            if os.name == "nt":
                import msvcrt
                if os.fstat(f.fileno()).st_size == 0:
                    f.write(b"\0"); f.flush()
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def read(self):
        raw = filebytes(self.ledger)
        if raw is None:
            return {}
        val = json.loads(raw, object_pairs_hook=strict_obj)
        if not isinstance(val, dict) or val.get("schema") != 1 or not isinstance(val.get("entries"), dict):
            raise Conflict("安装清单格式未知，拒绝修改。")
        return val["entries"]

    @property
    def pending(self):
        return self.root / "pending"

    def save(self, label, delta, before, after, manual=None):
        ident = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ-") + uuid.uuid4().hex[:12]
        body = {"owner": str(ROOT), "label": label, "changes": {k: [b64(v[0]), digest(v[1])] for k, v in delta.items()},
                "before": before, "after": after, "manual": manual}
        snapshot = dpapi(encoded(body))
        limit = 160 * 1024 * 1024
        if len(snapshot) > limit:
            raise Conflict("备份超过容量上限。")
        replace_file(self.root / (ident + ".snapshot"), snapshot, None, limit)
        return ident

    def load(self, ident):
        if not re.fullmatch(r"\d{8}T\d{12}Z-[0-9a-f]{12}", ident):
            raise Conflict("无效的备份 ID。")
        data = filebytes(self.root / (ident + ".snapshot"), 160 * 1024 * 1024)
        if data is None:
            raise Conflict("指定备份不存在。")
        body = json.loads(dpapi(data, True))
        if body.get("owner") != str(ROOT):
            raise Conflict("此备份属于其他安装路径；请使用原安装程序。")
        return body

    def recover(self):
        pending = filebytes(self.pending)
        if pending is None:
            return
        snap = self.load(pending.decode())
        entries = self.read()
        if entries not in (snap["before"], snap["after"]):
            raise Conflict("安装清单有后续修改，无法自动回滚。")
        todo = []
        for k, (prev, post) in snap["changes"].items():
            actual, prev = current(k), un64(prev)
            if actual == prev:
                continue
            if digest(actual) != post:
                raise Conflict("未完成操作遇到外部修改；保留文件和备份，请人工核对。")
            todo.append((k, prev, actual))
        for k, prev, actual in reversed(todo):
            write_target(k, prev, actual)
        if entries != snap["before"]:
            replace_file(self.ledger, encoded({"schema": 1, "entries": snap["before"]}), filebytes(self.ledger))
        replace_file(self.pending, None, pending)


class Plan:
    def __init__(self, store):
        self.store, self.before = store, store.read()
        self.after, self.changes = copy.deepcopy(self.before), {}

    def add(self, key, old, new):
        if key in self.changes:
            raise Conflict("一次操作不能重复写入相同目标。")
        if old != new:
            self.changes[key] = (old, new)

    def host(self, agent, python, name=DEFAULT, remove=False):
        path = guarded(target(agent))
        ident = f"host:{agent}:{name}"
        rec = self.after.get(ident)
        if remove and rec is None:
            return
        if rec and rec.get("owner") != str(ROOT):
            raise Conflict("同名服务属于另一个安装路径；不接管。")
        if rec and rec["path"] != str(path):
            raise Conflict("宿主配置路径已变化，拒绝操作旧授权。")
        old = current(str(path))
        new, mark = edit(old, agent, name, None if remove else entry(python, ROOT / "mcp_server.py", agent == "codex"), rec)
        self.add(str(path), old, new)
        if mark:
            self.after[ident] = {**mark, "path": str(path), "owner": str(ROOT)}
        else:
            self.after.pop(ident, None)

    def wrapper(self, p, new):
        p = str(guarded(p))
        label = "wrapper:" + p
        rec = self.after.get(label)
        if not rec and new is None:
            return
        old = current(p)
        if rec and rec.get("owner") != str(ROOT):
            raise Conflict("启动器属于另一安装；不接管。")
        if rec and digest(old) != rec["sha"]:
            raise Conflict("已安装的启动器被修改；没有覆盖或删除。")
        if not rec and old is not None:
            if old == new:
                return
            raise Conflict("安装目录含不属于本程序的同名文件。")
        self.add(p, old, new)
        if new is None:
            self.after.pop(label, None)
        else:
            self.after[label] = {"sha": digest(new), "owner": str(ROOT)}

    def path(self, prefix, remove=False):
        if os.name != "nt":
            if remove:
                return
            raise Conflict("用户 PATH 注册表仅支持 Windows。")
        target_path = str(guarded(prefix))
        label = "path:" + os.path.normcase(target_path)
        rec = self.after.get(label)
        if remove and not rec:
            return
        if rec and rec.get("owner") != str(ROOT):
            raise Conflict("此 PATH 项属于另一安装；不接管。")
        old = current(REG)
        new, mark = path_edit(old, target_path, rec, remove)
        if mark is not None:
            self.after[label] = mark
        elif label in self.after:
            del self.after[label]
        self.add(REG, old, new)

    def execute(self, label, dry=False):
        if not self.changes and self.before == self.after:
            return None
        if dry:
            return "dry-run"
        for key, (old, _) in self.changes.items():
            if current(key) != old:
                raise Conflict("目标已发生变化，请关闭宿主后重试。")
        ident = self.store.save(label, self.changes, self.before, self.after)
        marker = ident.encode()
        replace_file(self.store.pending, marker, None)
        try:
            for k, (prev, new) in self.changes.items():
                write_target(k, new, prev)
                if current(k) != new:
                    raise Conflict("写后字节核验失败。")
            if self.before != self.after:
                replace_file(self.store.ledger, encoded({"schema": 1, "entries": self.after}), filebytes(self.store.ledger))
            replace_file(self.store.pending, None, marker)
        except BaseException:
            self.store.recover()
            raise
        return ident

    def manual_backup(self, agents, name):
        files, manual = {}, []
        for agent in agents:
            k = str(guarded(target(agent)))
            data = current(k)
            model, _ = load_doc(data, agent == "codex")
            known = self.before.get(f"host:{agent}:{name}")
            if known and known.get("owner") == str(ROOT):
                if known["path"] != k:
                    raise Conflict("备份目标与托管记录不匹配。")
                actual = model.get("mcp_servers" if agent == "codex" else "mcpServers", {}).get(name)
                if actual is None or edit(data, agent, name, actual, known)[0] != data:
                    raise Conflict("托管条目已改变；不将其作为可还原的托管配置。")
            files[k] = (data, data)
            manual.append([agent, name, k])
        return self.store.save("manual", files, self.before, self.after, manual)

    def restore(self, ident):
        snap = self.store.load(ident)
        if snap.get("manual"):
            # Restore only the managed entry. Never overwrite unrelated edits even if an
            # entire selected config was backed up. A pre-existing third-party entry
            # remains private and is never adopted, replaced, or re-created.
            for agent, name, k in snap["manual"]:
                if str(guarded(target(agent))) != k:
                    raise Conflict("备份与当前宿主配置目录不匹配。")
                key = "mcp_servers" if agent == "codex" else "mcpServers"
                ident_key = f"host:{agent}:{name}"
                rec = self.after.get(ident_key)
                if rec and rec.get("owner") != str(ROOT):
                    raise Conflict("另一个安装在使用此服务名；不覆盖。")
                then = un64(snap["changes"][k][0])
                desired = load_doc(then, agent == "codex")[0].get(key, {}).get(name)
                now = current(k)
                actual = load_doc(now, agent == "codex")[0].get(key, {}).get(name)
                if desired is not None and (snap["before"].get(ident_key) or {}).get("owner") != str(ROOT):
                    if actual != desired:
                        raise Conflict("备份中的条目不属本安装，不覆盖现有配置。")
                    continue
                new, meta = edit(now, agent, name, desired, rec)
                self.add(k, now, new)
                if meta:
                    self.after[ident_key] = {**meta, "path": k, "owner": str(ROOT)}
                else:
                    self.after.pop(ident_key, None)
            return
        for k in set(snap["before"]) | set(snap["after"]):
            before, after = snap["before"].get(k), snap["after"].get(k)
            if before != after:
                if self.after.get(k) != after:
                    raise Conflict("托管条目在备份后已有修改，拒绝覆盖。")
                if before is None:
                    self.after.pop(k, None)
                else:
                    self.after[k] = before
        for key, (payload, post) in snap["changes"].items():
            now, prev = current(key), un64(payload)
            if now == prev:
                continue
            if digest(now) != post:
                raise Conflict("备份后的文件已被修改；不会覆盖用户新内容。")
            self.add(key, now, prev)


@contextlib.contextmanager
def transaction(dry=False):
    store = Store()
    with contextlib.nullcontext() if dry else store.lock():
        if dry and filebytes(store.pending):
            raise Conflict("上次操作未完成；请先运行 --recover。")
        if not dry:
            store.recover()
        yield Plan(store)


def cli_error(exc):
    # Parser/OS exceptions can include customer data, command lines or credentials.
    detail = str(exc) if isinstance(exc, Conflict) else type(exc).__name__
    print("[未执行/未完成] " + detail, file=sys.stderr)
    return 1
