"""Read-only account observations. A wire candidate is NEVER a dispatch identity."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
import re
import stat
from dataclasses import dataclass, field, replace
from pathlib import Path

CONFIG_LIMIT = 64 * 1024
REGISTRY_LIMIT = 2 * 1024 * 1024
FIELD_LIMIT = 64
PAYLOAD_LIMIT = 4096
REASONS = frozenset("""
CANDIDATE_ONLY LEGACY NO_LOCALAPPDATA CONFIG_IO CONFIG_LIMIT EMPTY_CONFIG
INVALID_WIRE WIRE_LIMIT UNKNOWN_SCHEMA DUPLICATE_FIELD4 INVALID_ALIAS REGISTRY_IO
REGISTRY_LIMIT INVALID_REGISTRY DUPLICATE_JSON_KEY NO_MATCH MULTIPLE_MATCHES
CHANGED CONSTRAINT_MISMATCH CONSTRAINT_CONFLICT
""".split())


@dataclass(frozen=True)
class Observation:
    """Internal values. Never export this object with asdict(), even in diagnostics."""
    reason: str = "UNKNOWN_SCHEMA"
    alias: str = field(default="", repr=False)
    key: str = field(default="", repr=False)
    matches: int = 0
    constraint: str = "unknown"
    fields: tuple = ()
    siblings: tuple = field(default=(), repr=False)
    format: str = "unknown"
    revision: tuple = field(default=(), repr=False)


class _Invalid(ValueError):
    """Only static reason codes, never source bytes or OS error details."""


def _checked(path: Path):
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise OSError()
    return info


def local_root() -> Path:
    root = Path(os.environ.get("LOCALAPPDATA", ""))
    if not root.is_absolute() or ".." in root.parts:
        raise ValueError()
    if os.name == "nt":
        import ctypes
        if not re.fullmatch(r"[a-zA-Z]:", root.drive):
            raise ValueError()
        drive_type = ctypes.WinDLL("kernel32.dll", winmode=0x800).GetDriveTypeW
        drive_type.argtypes = [ctypes.c_wchar_p]
        drive_type.restype = ctypes.c_uint
        if drive_type(root.anchor) != 3:  # DRIVE_FIXED
            raise ValueError()
    try:
        if not stat.S_ISDIR(_checked(root).st_mode):
            raise ValueError()
    except OSError:
        raise ValueError() from None
    return root


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _read(root, name):
    config = name == "CONFIG"
    path = root / ("Google/Gemini/Config/account_config" if config else "Gemini/connected_folders.json")
    limit = CONFIG_LIMIT if config else REGISTRY_LIMIT
    try:
        info = _checked(path)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError()
        if info.st_size > limit:
            raise _Invalid(name + "_LIMIT")
        with path.open("rb") as f:
            if _identity(os.fstat(f.fileno())) != _identity(info):
                raise _Invalid("CHANGED")
            data = f.read(limit + 1)
            if (len(data) != info.st_size or _identity(os.fstat(f.fileno())) != _identity(info)
                    or _identity(_checked(path)) != _identity(info)):
                raise _Invalid("CHANGED")
        return data
    except OSError:
        raise _Invalid(name + "_IO") from None


def _uint32(data, pos):
    """Minimal unsigned varints for tags and lengths only."""
    value = 0
    for shift in range(0, 35, 7):
        if pos >= len(data):
            break
        b = data[pos]
        pos += 1
        if shift == 28 and b > 15:
            break
        value |= (b & 127) << shift
        if b < 128:
            if shift and not b:
                break
            return value, pos
    raise _Invalid("INVALID_WIRE")


def parse_config(data: bytes) -> Observation:
    if not data:
        return Observation("EMPTY_CONFIG")
    if len(data) > CONFIG_LIMIT:
        return Observation("CONFIG_LIMIT")
    # Match the complete historical fixture, never strip arbitrary wire tags or
    # reinterpret a malformed length-delimited message as a text token.
    legacy = re.fullmatch(rb'([A-Za-z][A-Za-z0-9_.-]{0,63})(?:\x10\x02)?(?:\r?\n)?', data)
    if legacy:
        return Observation("LEGACY", alias=legacy[1].decode("ascii"), format="legacy")

    fields, fourth, sixth = [], [], []
    pos = 0
    try:
        while pos < len(data):
            if len(fields) >= FIELD_LIMIT:
                raise _Invalid("WIRE_LIMIT")
            tag, pos = _uint32(data, pos)
            number, wire = tag >> 3, tag & 7
            if not number or 19000 <= number <= 19999:
                raise _Invalid("INVALID_WIRE")
            if wire != 2:
                raise _Invalid("UNKNOWN_SCHEMA")
            size, pos = _uint32(data, pos)
            if size > PAYLOAD_LIMIT:
                raise _Invalid("WIRE_LIMIT")
            if pos + size > len(data):
                raise _Invalid("INVALID_WIRE")
            fields.append((number, wire, size))
            if number == 4:
                fourth.append(data[pos:pos+size])
            elif number == 6:
                # Opaque equality only. No recursive decoding or token scanning.
                sixth.append(data[pos:pos+size])
            pos += size
    except _Invalid as e:
        return Observation(e.args[0], fields=tuple(fields))
    meta = Observation(fields=tuple(fields), format="wire")
    if len(fourth) > 1:
        return replace(meta, reason="DUPLICATE_FIELD4")
    if not fourth or not sixth or not all(sixth) or len(fields) != 1 + len(sixth):
        return meta
    if not re.fullmatch(rb"user[0-9]{1,9}", fourth[0]):
        return replace(meta, reason="INVALID_ALIAS")
    return replace(meta, reason="CANDIDATE_ONLY", alias=fourth[0].decode("ascii"),
                   siblings=tuple(sixth))


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise _Invalid("DUPLICATE_JSON_KEY")
        result[key] = value
    return result


def _invalid_number(_):
    raise _Invalid("INVALID_REGISTRY")


def _records(data):
    try:
        obj = json.loads(data.decode("utf-8"), object_pairs_hook=_unique,
                         parse_constant=_invalid_number)
        accounts = obj.get("accounts") if isinstance(obj, dict) else None
        if not isinstance(accounts, dict) or len(accounts) > 1024:
            raise _Invalid("INVALID_REGISTRY")
        for key, row in accounts.items():
            if (not key.strip() or len(key) > 1024 or any(ord(c) < 32 for c in key)
                    or not isinstance(row, dict) or not isinstance(row.get("userAlias"), str)
                    or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,63}", row["userAlias"])):
                raise _Invalid("INVALID_REGISTRY")
            key.encode("utf-8")
        return accounts
    except _Invalid:
        raise
    except (ValueError, RecursionError, OverflowError):
        raise _Invalid("INVALID_REGISTRY") from None


def constraint(alias):
    values = {os.environ.get(k, "").strip() for k in
              ("GEMINI_APP_RUN_USER_ALIAS", "GEMINIDOCK_USER_ALIAS")} - {""}
    if not values:
        return "unset"
    if len(values) != 1:
        return "conflict"
    if not alias:
        return "unknown"
    return "match" if alias in values else "mismatch"


@dataclass(repr=False)
class _Dispatch:
    pinned: tuple = ()
    denial: str = ""


_current = ContextVar("geminidock_account_dispatch", default=None)


@contextmanager
def dispatch_scope():
    """Pin only for one synchronous CLI invocation. Never store this in a task."""
    token = _current.set(_Dispatch())
    try:
        yield
    finally:
        _current.reset(token)


def rejection():
    scope = _current.get()
    code = scope.denial if scope else ""
    return code if code in REASONS or code == "BINDING_CHANGED" else "UNVERIFIED"


def _revision(root):
    try:
        return (root, *_identity(_checked(root / "Google/Gemini/Config/account_config")))
    except OSError:
        raise _Invalid("CONFIG_IO") from None


def _snapshot(*, dispatch=False):
    """Double-read both sources. Do not retain raw data outside this call."""
    obs = Observation()
    try:
        root = local_root()
        revision = _revision(root)
        data = _read(root, "CONFIG")
        obs = parse_config(data)
        obs = replace(obs, constraint=constraint(obs.alias))
        if not obs.alias:
            return obs, {}
        # Reject unsupported configurations before opening any folder grants.
        # Diagnostic observe() still performs the separate two-source check.
        if dispatch and (obs.format != "legacy" or obs.constraint not in {"unset", "match"}):
            if (root != local_root() or data != _read(root, "CONFIG")
                    or obs.constraint != constraint(obs.alias) or revision != _revision(root)):
                return Observation("CHANGED"), {}
            if obs.constraint in {"mismatch", "conflict"}:
                obs = replace(obs, reason="CONSTRAINT_" + obs.constraint.upper())
            return obs, {}
        raw = _read(root, "REGISTRY")
        accounts = _records(raw)
        hits = [k for k, row in accounts.items() if row["userAlias"] == obs.alias]
        if (root != local_root() or raw != _read(root, "REGISTRY")
                or data != _read(root, "CONFIG") or obs.constraint != constraint(obs.alias)
                or revision != _revision(root)):
            return Observation("CHANGED"), {}
        key = hits[0] if len(hits) == 1 else ""
        reason = obs.reason
        if not key:
            reason = "MULTIPLE_MATCHES" if hits else "NO_MATCH"
        elif obs.constraint in ("mismatch", "conflict"):
            reason = "CONSTRAINT_" + obs.constraint.upper()
        return replace(obs, reason=reason, key=key, matches=len(hits), revision=revision), accounts.get(key, {})
    except _Invalid as e:
        return replace(obs, reason=e.args[0], key=""), {}
    except (OSError, ValueError):
        return Observation("NO_LOCALAPPDATA"), {}


def observe():
    """For the anonymous probe only. This value cannot authorize dispatch."""
    return _snapshot()[0]


def legacy_alias():
    try:
        parsed = parse_config(_read(local_root(), "CONFIG"))
        return parsed.alias if parsed.format == "legacy" else ""
    except (OSError, ValueError):
        return ""


def legacy_record():
    scope = _current.get()
    if scope and scope.denial:
        return "", "", {}
    obs, rec = _snapshot(dispatch=True)
    if (obs.format == "legacy" and obs.reason == "LEGACY" and obs.matches == 1
            and obs.key and obs.revision and obs.constraint in {"unset", "match"}):
        if scope:
            stamp = (obs.revision, obs.key, obs.alias, obs.constraint)
            if scope.pinned and scope.pinned != stamp:
                scope.denial = "BINDING_CHANGED"
                return "", "", {}
            scope.pinned = stamp
        return obs.alias, obs.key, rec
    if scope:
        scope.denial = obs.reason if obs.reason in REASONS and obs.reason != "LEGACY" else "UNVERIFIED"
    return "", "", {}


def known_aliases():
    try:
        records = _records(_read(local_root(), "REGISTRY"))
        return sorted({r["userAlias"] for r in records.values()
                       if re.fullmatch(r"user[0-9]{1,9}", r["userAlias"])})
    except (OSError, ValueError):
        return []
