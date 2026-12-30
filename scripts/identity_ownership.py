"""Pure offline evidence checks. No file, UI or account discovery, no authorization."""
from __future__ import annotations

import re
from dataclasses import dataclass


class Inconclusive(ValueError):
    """Static codes only."""


def paths(values):
    # Lexical comparison only. Do not access a drive or resolve a junction.
    # Preserve case for positive equality, reject case-only ambiguity.
    if type(values) not in (tuple, list) or len(values) > 128:
        raise Inconclusive("INVALID_LIST")
    seen = set()
    result = set()
    for value in values:
        if type(value) is not str or len(value) > 1024:
            raise Inconclusive("INVALID_PATH")
        path = value.replace("/", "\\")
        if not re.fullmatch(r'[a-zA-Z]:\\[^:<>|?*"\x00-\x1f]+', path):
            raise Inconclusive("INVALID_PATH")
        for part in path[3:].split("\\"):
            if (not part or part.endswith((".", " ")) or "~" in part
                    or re.fullmatch(r"(?i:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", part)):
                raise Inconclusive("INVALID_PATH")
        if path.casefold() in seen:
            raise Inconclusive("DUPLICATE_PATH")
        seen.add(path.casefold())
        result.add(path)
    return frozenset(result)


@dataclass(frozen=True, repr=False)
class Sample:
    window: tuple
    address: str
    alias: str
    key: str
    records: tuple
    visible: frozenset


def sample(window, address, alias, key, rows, visible):
    if (not window or not address or not alias or not key or not isinstance(rows, dict)
            or not 1 <= len(rows) <= 1024):
        raise Inconclusive("MISSING_CONTEXT")
    records = []
    for owner, row in rows.items():
        if not owner or not isinstance(row, dict) or not row.get("userAlias"):
            raise Inconclusive("INVALID_RECORD")
        records.append((owner, row["userAlias"], paths(row.get("mounted", []))))
    if [k for k, a, _ in records if a == alias] != [key]:
        raise Inconclusive("RECORD_NOT_UNIQUE")
    return Sample(window, address, alias, key, tuple(sorted(records)), paths(visible))


def consistent(samples):
    if len(samples) != 3:
        raise Inconclusive("READ_COUNT")
    first = samples[0]
    for current in samples[1:]:
        if current.window != first.window:
            raise Inconclusive("WINDOW_CHANGED")
        if current.address != first.address:
            raise Inconclusive("WINDOW_ACCOUNT_CHANGED")
        if current != first:
            raise Inconclusive("OBSERVATION_CHANGED")
    return first


def compare(samples):
    """A visible list can support correlation, never prove an account identity."""
    s = consistent(samples)
    if not s.visible:
        raise Inconclusive("NO_VISIBLE_GRANTS")
    owners = [k for k, _, grants in s.records if grants == s.visible]
    if not owners:
        raise Inconclusive("NO_EXACT_SET")
    if len(owners) != 1:
        raise Inconclusive("MULTIPLE_OWNERS")
    if owners[0] != s.key:
        raise Inconclusive("OTHER_OWNER")
    others = {p.casefold() for k, _, grants in s.records if k != s.key for p in grants}
    if not any(p.casefold() not in others for p in s.visible):
        raise Inconclusive("NO_DISTINCT_GRANT")
    return "UNIQUE_SET_CORRELATION"


def report(samples):
    try:
        reason = compare(samples)
    except Inconclusive as exc:
        reason = exc.args[0]
    except Exception:
        reason = "INVALID_SAMPLE"
    return {"status": "BLOCKED", "reason": reason, "authorized": False}


def transition(before, during, after, marker):
    """Model a synthetic add/remove sequence. No mutation or filesystem access."""
    start, middle, end = [consistent(phase) for phase in (before, during, after)]
    tag, = paths([marker])
    for item in (middle, end):
        if item.window != start.window:
            raise Inconclusive("WINDOW_CHANGED")
        if (item.address, item.alias, item.key) != (start.address, start.alias, start.key):
            raise Inconclusive("IDENTITY_CHANGED")
    if end != start:
        raise Inconclusive("NOT_RESTORED")
    if any(tag.casefold() == p.casefold() for _, _, mounts in start.records for p in mounts):
        raise Inconclusive("MARKER_ALREADY_PRESENT")
    original = next(m for k, _, m in start.records if k == start.key)
    if start.visible != original:
        raise Inconclusive("BASELINE_MISMATCH")
    expected = tuple((k, alias, mounts | {tag} if k == start.key else mounts)
                     for k, alias, mounts in start.records)
    if middle.records != expected:
        raise Inconclusive("UNEXPECTED_RECORD_DELTA")
    if middle.visible != start.visible | {tag}:
        raise Inconclusive("UNEXPECTED_WINDOW_DELTA")
    compare(during)
    return "REVERSIBLE_CORRELATION_ONLY"


def synthetic_check():
    """Fixed fixtures only. Never inspect the host's Gemini installation."""
    from dataclasses import replace
    marker = "Q:/Synthetic/Marker"
    rows = {"A": {"userAlias": "user1", "mounted": []},
            "B": {"userAlias": "user2", "mounted": []}}
    def stage(owner=None, visible=True):
        data = {k: dict(v, mounted=[marker] if k == owner else []) for k, v in rows.items()}
        frame = sample((1, 2, 3), "a@example.invalid", "user1", "A", data,
                       [marker] if owner and visible else [])
        return [frame] * 3

    base, active = stage(), stage("A")
    changed = replace(active[0], address="other@example.invalid")
    cases = [
        (base, active, base, "REVERSIBLE_CORRELATION_ONLY"),
        (base, stage("B"), base, "UNEXPECTED_RECORD_DELTA"),
        (base, stage("A", False), base, "UNEXPECTED_WINDOW_DELTA"),
        (base, active, active, "NOT_RESTORED"),
        (active, active, active, "MARKER_ALREADY_PRESENT"),
        (base, [changed]*3, base, "IDENTITY_CHANGED"),
        (base, [active[0], changed, active[0]], base, "WINDOW_ACCOUNT_CHANGED"),
    ]
    passed = 0
    for begin, mid, end, expected in cases:
        try:
            actual = transition(begin, mid, end, marker)
        except Inconclusive as exc:
            actual = exc.args[0]
        passed += int(actual == expected)
    return dict(status="PASS" if passed == len(cases) else "FAIL", synthetic=True,
                checks=len(cases), passed=passed, authorized=False)


if __name__ == "__main__":
    import json
    outcome = synthetic_check()
    print(json.dumps(outcome, separators=(",", ":")))
    raise SystemExit(0 if outcome["status"] == "PASS" else 1)
