"""Synthetic current-session join. No file, UI, network or dispatch provider."""
import json
import sys
from dataclasses import dataclass, replace
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gd_account import parse_config


@dataclass(frozen=True, repr=False)
class Session:
    # Hypothetical typed output from the client for THIS window, never from
    # a flag cache, a report, free text, a user's constraint or a folder grant.
    window: tuple
    address: str
    alias: str
    subject: str
    generation: int
    expires: int


@dataclass(frozen=True, repr=False)
class Sample:
    window: tuple
    address: str
    config: bytes
    revision: int
    sessions: tuple
    identities: tuple  # synthetic (alias, subject) only
    constraint: str = ""


def check(samples):
    if len(samples) != 3:
        return "INCOMPLETE"
    for now, item in enumerate(samples):
        parsed = parse_config(item.config)
        if parsed.reason != "CANDIDATE_ONLY" or not item.revision:
            return "CONFIG"
        if item.constraint and parsed.alias != item.constraint:
            return "CONSTRAINT"
        if len(item.sessions) != 1 or type(item.sessions[0]) is not Session:
            return "NO_UNIQUE_SESSION"
        session = item.sessions[0]
        if session.generation <= 0 or now >= session.expires:
            return "STALE"
        if (len(item.window) != 3 or not all(item.window) or item.window != session.window
                or not item.address or item.address != session.address):
            return "WINDOW_MISMATCH"
        if not session.subject or session.alias != parsed.alias:
            return "CONFIG_MISMATCH"
        # Both directions must be unique. No inference from row ordering.
        related = [(a, k) for a, k in item.identities if a == parsed.alias or k == session.subject]
        if related != [(parsed.alias, session.subject)]:
            return "RECORD_MISMATCH"
        if item != samples[0]:
            return "CHANGED"
    return "SYNTHETIC_MATCH"


def run():
    wire = b'\x22\x05user1\x32\x09\x0a\x05user1\x10\x01\x32\x09\x0a\x05user2\x10\x02'
    s = Session((1, 2, 3), "a@example.invalid", "user1", "one", 1, 3)
    a = Sample(s.window, s.address, wire, 1, (s,), (("user1","one"), ("user2","two")))
    absent = replace(a, sessions=())
    cases = [
        ((a,)*3, "SYNTHETIC_MATCH"),
        ((a,)*2, "INCOMPLETE"),
        ((absent,)*3, "NO_UNIQUE_SESSION"),
        ((replace(absent, constraint="user1"),)*3, "NO_UNIQUE_SESSION"),
        ((replace(a, sessions=(s,s)),)*3, "NO_UNIQUE_SESSION"),
        ((replace(a, sessions=({"authorized":True},)),)*3, "NO_UNIQUE_SESSION"),
        ((replace(a, constraint="user2"),)*3, "CONSTRAINT"),
        ((replace(a, address="b@example.invalid"),)*3, "WINDOW_MISMATCH"),
        ((replace(a, window=(1,2,4)),)*3, "WINDOW_MISMATCH"),
        ((replace(a, config=wire[:7]+wire),)*3, "CONFIG"),
        ((replace(a, config=wire.replace(b"user1", b"user2", 1)),)*3, "CONFIG_MISMATCH"),
        ((replace(a, identities=(("user1","two"), ("user2","one"))),)*3, "RECORD_MISMATCH"),
        ((replace(a, identities=a.identities+(("user1","two"),)),)*3, "RECORD_MISMATCH"),
        ((replace(a, identities=a.identities+(("user3","one"),)),)*3, "RECORD_MISMATCH"),
        ((replace(a, sessions=(replace(s,expires=2),)),)*3, "STALE"),
        ((a, replace(a,revision=3), a), "CHANGED"),
        ((a, a, replace(a,sessions=(replace(s,generation=3),))), "CHANGED"),
    ]
    passed = sum(check(samples) == expected for samples, expected in cases)
    return dict(status="PASS" if passed == len(cases) else "FAIL", synthetic=True,
                checks=len(cases), passed=passed, authorized=False)


if __name__ == "__main__":
    result = run()
    print(json.dumps(result, separators=(",", ":")))
    raise SystemExit(0 if result["status"] == "PASS" else 1)
