"""Offline Beta design test. No provider, CLI adapter, user input or I/O."""
import json
import sys
from dataclasses import dataclass, replace
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import gd_account as account


@dataclass(frozen=True, repr=False)
class Frame:
    # Hypothetical independent client-side ownership table, never inferred
    # from login labels, a diagnostic JSON, user constraints or directory sets.
    owners: tuple
    address: str
    wire: bytes
    registry: bytes
    window: tuple = (10, 20, 30)
    epoch: int = 1
    expires: int = 60
    constraint: str = ""
    window_count: int = 1


class Denied(Exception):
    pass


def resolve(frame, now):
    if frame.window_count != 1 or len(frame.window) != 3 or not all(frame.window):
        raise Denied("WINDOW")
    if now >= frame.expires or frame.epoch <= 0:
        raise Denied("STALE")
    obs = account.parse_config(frame.wire)
    if obs.reason != "CANDIDATE_ONLY" or not obs.alias:
        raise Denied("CONFIG")
    if frame.constraint and frame.constraint != obs.alias:
        raise Denied("CONSTRAINT")
    try:
        rows = account._records(frame.registry)
    except ValueError:
        raise Denied("REGISTRY") from None
    selected = [key for key, row in rows.items() if row["userAlias"] == obs.alias]
    if len(selected) != 1:
        raise Denied("RECORD")
    if not frame.owners or not frame.address:
        raise Denied("NO_INDEPENDENT_MAP")
    addresses, keys = set(), set()
    for address, key in frame.owners:
        if not address or not key or address in addresses or key in keys or key not in rows:
            raise Denied("AMBIGUOUS")
        addresses.add(address)
        keys.add(key)
    if (frame.address, selected[0]) not in frame.owners:
        raise Denied("WRONG_ACCOUNT")
    return frame.window, frame.epoch, frame.address, selected[0], obs.alias


def simulate(queued, locked, submit, receipt, *, origin=None):
    """Only count a hypothetical submission. No callable transport exists."""
    attempts = 0
    try:
        pinned = resolve(queued, 0)
        if origin is not None and pinned[2:] != origin:
            raise Denied("CROSS_ACCOUNT")
        for now, current in enumerate((locked, submit, receipt), 1):
            if now >= queued.expires or resolve(current, now) != pinned:
                raise Denied("CHANGED")
            if now == 2:
                attempts += 1
        return "SIMULATED_OK", attempts
    except Denied as error:
        return ("MAYBE_SENT" if attempts else error.args[0]), attempts


def run():
    a, b = "a@example.invalid", "b@example.invalid"
    owners = ((a, "first"), (b, "second"))
    wire = b'\x22\x05user1\x32\x09\x0a\x05user1\x10\x01\x32\x09\x0a\x05user2\x10\x02'
    registry = b'{"accounts":{"first":{"userAlias":"user1"},"second":{"userAlias":"user2"}}}'
    first = Frame(owners, a, wire, registry)
    second = replace(first, address=b, wire=wire.replace(b"user1", b"user2", 1))
    cases = [
        (first, first, first, first, None, ("SIMULATED_OK", 1)),
        (second, second, second, second, None, ("SIMULATED_OK", 1)),
        (first, first, first, first, (a,"first","user1"), ("SIMULATED_OK", 1)),
        (second, second, second, second, (a,"first","user1"), ("CROSS_ACCOUNT", 0)),
        (first, second, first, first, None, ("CHANGED", 0)),
        (first, first, second, first, None, ("CHANGED", 0)),
        (first, first, first, second, None, ("MAYBE_SENT", 1)),
        (first, replace(first, epoch=3), first, first, None, ("CHANGED", 0)),
        (first, replace(first, window=(10,20,31)), first, first, None, ("CHANGED", 0)),
        (replace(first, expires=2), first, first, first, None, ("CHANGED", 0)),
    ]
    for changes, expected in [
        (dict(owners=()), "NO_INDEPENDENT_MAP"),
        (dict(owners=(), constraint="user1"), "NO_INDEPENDENT_MAP"),
        (dict(owners=((b,"first"),(a,"second"))), "WRONG_ACCOUNT"),
        (dict(owners=owners+((a,"second"),)), "AMBIGUOUS"),
        (dict(owners=((a,"first"),(b,"first"))), "AMBIGUOUS"),
        (dict(address=b), "WRONG_ACCOUNT"),
        (dict(window_count=2), "WINDOW"),
        (dict(expires=0), "STALE"),
        (dict(constraint="user2"), "CONSTRAINT"),
        (dict(wire=wire[:7]+wire), "CONFIG"),
        (dict(registry=registry.replace(b"user2",b"user1")), "RECORD"),
        (dict(registry=b'{"accounts":{},"accounts":{}}'), "REGISTRY"),
    ]:
        cases.append((replace(first, **changes), first, first, first, None, (expected, 0)))
    passed = sum(simulate(q, l, s, r, origin=o) == expected for q,l,s,r,o,expected in cases)
    return dict(status="PASS" if passed == len(cases) else "FAIL", synthetic=True,
                checks=len(cases), passed=passed, authorized=False)


if __name__ == "__main__":
    result = run()
    print(json.dumps(result, separators=(",", ":")))
    raise SystemExit(0 if result["status"] == "PASS" else 1)
