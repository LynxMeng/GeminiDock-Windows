"""0.8.0 preview: local feature-flag pointer evidence, never an authority.

No registry of connected folders, directory enumeration, cookies, logs, remote
identity requests, recursive string searches, or changes to the user profile.
"""
import ctypes
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import stat
import sys
import time
import warnings

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    logging.disable(logging.CRITICAL)
    warnings.simplefilter("ignore")

try:
    import gd_account as account
    from scripts import identity_locator as locator, identity_probe as probe, identity_uia as hover
except Exception:
    if __name__ != "__main__":
        raise
    print('{"status":"BLOCKED","reason":"MODULE_ERROR","authorized":false}')
    raise SystemExit(13) from None


class Stop(Exception):
    pass


ALIAS = re.compile(r"user[0-9]{1,9}")
AGE_LIMIT = 300  # experimental freshness screen in seconds, not a trust guarantee


@dataclass(frozen=True, repr=False)
class Evidence:
    config: tuple
    pointer: tuple
    cache: tuple
    address: str


def flags_dir():
    base = Path(os.environ.get("APPDATA", ""))
    if not base.is_absolute() or ".." in base.parts:
        raise Stop("UNSAFE_ROOT")
    if os.name == "nt":
        if not re.fullmatch(r"[A-Za-z]:", base.drive):
            raise Stop("UNSAFE_ROOT")
        drive = ctypes.WinDLL("kernel32.dll", winmode=0x800).GetDriveTypeW
        drive.argtypes = [ctypes.c_wchar_p]
        drive.restype = ctypes.c_uint
        if drive(base.anchor) != 3:
            raise Stop("UNSAFE_ROOT")
    directory = base / "Gemini" / "flags"
    try:
        if not stat.S_ISDIR(account._checked(directory).st_mode):
            raise Stop("UNSAFE_ROOT")
    except FileNotFoundError:
        raise Stop("FLAGS_ABSENT") from None
    except OSError:
        raise Stop("UNSAFE_ROOT") from None
    return directory


def read_file(path, limit, label):
    try:
        info = account._checked(path)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Stop("UNSAFE_FILE")
        if not 0 < info.st_size <= limit:
            raise Stop(label + "_SIZE")
        stamp = account._identity(info)
        with path.open("rb") as stream:
            if account._identity(os.fstat(stream.fileno())) != stamp:
                raise Stop("CHANGED")
            data = stream.read(limit + 1)
            if (len(data) != info.st_size or account._identity(os.fstat(stream.fileno())) != stamp
                    or account._identity(account._checked(path)) != stamp):
                raise Stop("CHANGED")
        return data, (path, stamp)
    except FileNotFoundError:
        raise Stop(label + "_ABSENT") from None
    except OSError:
        raise Stop(label + "_IO") from None


def obj(text, label):
    try:
        result = json.loads(text, object_pairs_hook=account._unique, parse_constant=account._invalid_number)
        if not isinstance(result, dict):
            raise ValueError()
        return result
    except (ValueError, RecursionError, OverflowError):
        raise Stop(label + "_INVALID") from None


def local(report):
    root = account.local_root()
    raw, version = read_file(root / "Google/Gemini/Config/account_config", account.CONFIG_LIMIT, "CONFIG")
    obs = account.parse_config(raw)
    if obs.reason != "CANDIDATE_ONLY" or not ALIAS.fullmatch(obs.alias):
        raise Stop("CONFIG_UNVERIFIED")
    restriction = account.constraint(obs.alias)
    if restriction not in ("unset", "match"):
        raise Stop("CONSTRAINT_" + restriction.upper())
    cfg = version, obs, restriction
    directory = flags_dir()
    raw, pver = read_file(directory / "active_account.json", 8192, "POINTER")
    active = obj(raw.decode("utf-8-sig"), "POINTER").get("activeAccountId")
    if not isinstance(active, str) or not active or len(active) > 320 or active != active.strip():
        raise Stop("POINTER_INVALID")
    # Do not construct any path from an opaque ID, an address or a default.
    if active == "default":
        report["pointer"] = "default"
        return Evidence(cfg, (pver, active), (), "")
    if probe.MAIL.fullmatch(active):
        report["pointer"] = "address"
        return Evidence(cfg, (pver, active), (), active)
    if not ALIAS.fullmatch(active):
        report["pointer"] = "opaque"
        return Evidence(cfg, (pver, active), (), "")
    report["pointer"] = "alias"
    report["alias_match"] = active == obs.alias
    if active != obs.alias:
        raise Stop("POINTER_CONFIG_MISMATCH")
    # Only the already validated config alias may select a single cache file.
    raw, cver = read_file(directory / (obs.alias + ".json"), 2 * 1024 * 1024, "CACHE")
    cache = obj(raw.decode("utf-8-sig"), "CACHE")
    stamp = cache.get("updatedAtMs")
    now = time.time_ns() // 1_000_000
    fresh = type(stamp) is int and 0 <= now - stamp <= AGE_LIMIT * 1000
    report["fresh"] = fresh
    payload = cache.get("rawWizPayload")
    report["payload_present"] = isinstance(payload, str) and bool(payload)
    # A web WIZ identity field is only a hypothesis for this cache. Do not
    # search raw strings, nested arrays, flags, URLs, or other cache entries.
    address = ""
    if report["payload_present"]:
        value = obj(payload, "PAYLOAD").get("oPEP7c")
        if value is not None:
            if not isinstance(value, str) or len(value) > 320 or not probe.MAIL.fullmatch(value):
                raise Stop("ADDRESS_INVALID")
            address = value
    report["cache_address"] = bool(address)
    return Evidence(cfg, (pver, active), (cver, stamp, fresh), address)


def window(ctx, mode):
    try:
        hit = (hover if mode == "hover" else locator).collect(*ctx[:2])
    except ValueError as exc:
        code = exc.args[0] if exc.args else None
        raise Stop(code if type(code) is str and code in locator.REASONS | hover.REASONS
                   else "PROVIDER_ERROR") from None
    props = hit["props"]
    name = props.get("name", "")
    addresses = probe.MAIL.findall(name)
    if (hit["kind"] != 50000 or hit["depth"] != 0 or len(addresses) != 1
            or name.count("@") != 1 or not probe.ACCOUNT.search(name.replace(addresses[0], ""))):
        raise Stop("WINDOW_SIGNAL_UNVERIFIED")
    return addresses[0], name


def inspect(report):
    ctx = probe.context(None)
    first = local(report)
    mode = "automatic"
    signal = None

    def guard():
        probe.context(ctx)
        if local({}) != first:
            raise Stop("LOCAL_CHANGED")

    for i in range(3):
        if i:
            time.sleep(.55)
        guard()
        if first.address:
            try:
                current = window(ctx, mode)
            except Stop as exc:
                if i or exc.args[0] not in {"NO_ACCOUNT_CONTROL", "NO_ACCOUNT_ADDRESS"}:
                    raise
                print("请在 6 秒内悬停到当前账号头像，不点击，不切号，等结果。", file=sys.stderr, flush=True)
                time.sleep(6)
                guard()
                mode = "hover"
                current = window(ctx, mode)
            if signal is not None and current != signal:
                raise Stop("WINDOW_SIGNAL_CHANGED")
            signal = current
            report["window"] = mode
        guard()
        report["reads"] += 1
    report["stable"] = True
    if not first.address:
        return {"opaque":"OPAQUE_POINTER", "default":"DEFAULT_POINTER",
                "alias":"ALIAS_ONLY"}[report["pointer"]]
    report["window_match"] = signal[0] == first.address
    if not report["window_match"]:
        return "WINDOW_ADDRESS_MISMATCH"
    if not first.cache:
        return "WINDOW_ONLY"
    if not report["fresh"]:
        return "CACHE_NOT_FRESH"
    return "ALIAS_CACHE_WINDOW_CORRELATED"


def main():
    report = dict(reads=0, stable=False, window="not_sampled")
    try:
        reason = probe.bounded(lambda: inspect(report), seconds=35)
    except (Stop, probe.Stop) as exc:
        reason = exc.args[0]
    except UnicodeError:
        reason = "INVALID_ENCODING"
    except KeyboardInterrupt:
        reason = "CANCELLED"
    except Exception:
        reason = "PROBE_ERROR"
    ok = reason == "ALIAS_CACHE_WINDOW_CORRELATED"
    print(json.dumps(dict(status="PASS" if ok else "BLOCKED", reason=reason,
                          authorized=False, **report), separators=(",", ":")), flush=True)
    return 0 if ok else 13


if __name__ == "__main__":
    raise SystemExit(main())
