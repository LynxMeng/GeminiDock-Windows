"""Offline-only pointer interoperability check. Never used by the CLI or MCP."""
import hashlib
import json
import logging
import re
import sys
import time
import warnings
from dataclasses import dataclass
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    logging.disable(logging.CRITICAL)
    warnings.simplefilter("ignore")

try:
    from scripts import identity_flags as flags
    from scripts.identity_flags import Stop, probe, account
except Exception:
    if __name__ != "__main__":
        raise
    print('{"status":"BLOCKED","reason":"MODULE_ERROR","authorized":false}')
    raise SystemExit(13) from None


SAFE = re.compile(r"[A-Za-z0-9_-]{1,64}")
RESERVED = re.compile(r"(?i:con|aux|nul|prn|com[0-9]|lpt[0-9]|active_account|default)")
NUMERIC = re.compile(r"[0-9]{5,32}")


def cache_name(value):
    # Interoperability with the published flag_cache_name convention. One
    # exact input, no key search or case/alias variants. Never print the key.
    if SAFE.fullmatch(value):
        return value
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


@dataclass(frozen=True, repr=False)
class Cache:
    version: tuple = ()
    stamp: int = 0
    fresh: bool = False
    address: str = ""
    subject: str = ""
    payload: bool = False


def cache_for(pointer, directory):
    if (not pointer or RESERVED.fullmatch(pointer) or
            any(ord(ch) < 32 or ch in '/\\:*?"<>|' for ch in pointer)):
        raise Stop("UNSAFE_POINTER")
    name = cache_name(pointer)
    if not SAFE.fullmatch(name) or RESERVED.fullmatch(name):
        raise Stop("UNSAFE_POINTER")
    try:
        data, version = flags.read_file(directory / (name + ".json"), 2*1024*1024, "CACHE")
    except Stop as error:
        if error.args != ("CACHE_ABSENT",):
            raise
        return Cache()
    row = flags.obj(data.decode("utf-8-sig"), "CACHE")
    stamp = row.get("updatedAtMs")
    if type(stamp) is not int or stamp < 0:
        stamp = 0
    fresh = 0 <= time.time_ns() // 1_000_000 - stamp <= flags.AGE_LIMIT * 1000
    raw = row.get("rawWizPayload")
    if raw is None or raw == "":
        return Cache(version, stamp, fresh)
    if not isinstance(raw, str):
        raise Stop("PAYLOAD_INVALID")
    fields = flags.obj(raw, "PAYLOAD")
    address = fields.get("oPEP7c", "")
    subject = fields.get("S06Grb", "")
    if not isinstance(address, str) or (address and (len(address)>320 or not probe.MAIL.fullmatch(address))):
        raise Stop("ADDRESS_INVALID")
    if not isinstance(subject, str) or (subject and not NUMERIC.fullmatch(subject)):
        raise Stop("SUBJECT_INVALID")
    return Cache(version, stamp, fresh, address, subject, True)


def local():
    evidence = flags.local({})
    active = evidence.pointer[1]
    if flags.ALIAS.fullmatch(active) or probe.MAIL.fullmatch(active) or active == "default":
        raise Stop("POINTER_NOT_OPAQUE")
    return evidence, cache_for(active, evidence.pointer[0][0].parent)


def compare(evidence, cache, address, out):
    pointer = evidence.pointer[1]
    direct = cache_name(address) == pointer
    out.update(pointer_window_key=direct, cache_present=bool(cache.version),
               payload_present=cache.payload, cache_fresh=cache.fresh,
               cache_address=bool(cache.address), cache_subject=bool(cache.subject),
               cache_window_match=bool(cache.address and cache.address == address),
               pointer_subject_match=bool(cache.subject and pointer == cache.subject))
    if cache.address and cache.address != address:
        raise Stop("CACHE_WINDOW_MISMATCH")
    if cache.subject and NUMERIC.fullmatch(pointer) and pointer != cache.subject:
        raise Stop("POINTER_SUBJECT_MISMATCH")
    if cache.address and not cache.fresh:
        raise Stop("CACHE_NOT_FRESH")
    if direct:
        return "WINDOW_KEY_MATCH"
    if cache.address and cache.subject and pointer == cache.subject:
        return "WINDOW_SUBJECT_MATCH"
    if cache.address:
        return "CACHE_ADDRESS_ONLY"
    return "NO_WINDOW_LINK"


def inspect(out):
    ctx = probe.context(None)
    initial = local()
    signal = None
    mode = "automatic"

    def guard():
        probe.context(ctx)
        if local() != initial:
            raise Stop("LOCAL_CHANGED")

    for i in range(3):
        if i:
            time.sleep(.55)
        guard()
        try:
            current = flags.window(ctx, mode)
        except Stop as exc:
            if i or exc.args[0] not in {"NO_ACCOUNT_CONTROL", "NO_ACCOUNT_ADDRESS"}:
                raise
            print("请在 6 秒内将鼠标移到头像中心，保持不动。不要点击或切号。", file=sys.stderr, flush=True)
            time.sleep(6)
            guard()
            mode = "hover"
            current = flags.window(ctx, mode)
        if signal is not None and signal != current:
            raise Stop("WINDOW_SIGNAL_CHANGED")
        signal = current
        guard()
        out.update(reads=i+1, window=mode)
    out["stable"] = True
    return compare(*initial, signal[0], out)


def main():
    out = dict(reads=0, stable=False, window="not_sampled")
    try:
        reason = probe.bounded(lambda: inspect(out), seconds=35)
    except (Stop, probe.Stop) as exc:
        reason = exc.args[0]
    except KeyboardInterrupt:
        reason = "CANCELLED"
    except Exception:
        reason = "PROBE_ERROR"
    print(json.dumps(dict(status="BLOCKED", reason=reason, authorized=False, **out),
                     separators=(",", ":")), flush=True)
    return 13


if __name__ == "__main__":
    raise SystemExit(main())
