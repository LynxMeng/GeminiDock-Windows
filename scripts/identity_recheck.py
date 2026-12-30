"""Offline 0.7.7 check. No trust in prior results, no production binding."""
import json
import logging
import re
import sys
import time
import warnings
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    logging.disable(logging.CRITICAL)
    warnings.simplefilter("ignore")

try:
    import gd_account as account
    from scripts import identity_probe as probe, identity_locator as locator
except Exception:
    if __name__ != "__main__":
        raise
    print('{"status":"BLOCKED","reason":"MODULE_ERROR","authorized":false}')
    raise SystemExit(13) from None


class Block(Exception):
    pass


def index():
    # Only these account-level identifiers may leave this function. Never search
    # arbitrary strings, folder paths, chat mappings or opaque wire payloads.
    root = account.local_root()
    rows = account._records(account._read(root, "REGISTRY"))
    entries = {}
    for key, row in rows.items():
        addresses = {v for v in (key, row.get("email"), row.get("emailAddress"), row.get("userEmail"))
                     if isinstance(v, str) and probe.MAIL.fullmatch(v)}
        entries[key] = row["userAlias"], frozenset(addresses)
    return root, entries


def snapshot():
    obs, row = probe.record()
    root, entries = index()
    if (root != account.local_root() or (obs, row) != probe.record()
            or obs.key not in entries or entries[obs.key][0] != obs.alias
            or sum(a == obs.alias for a, _ in entries.values()) != 1):
        raise Block("CONFIG_CHANGED")
    return obs, entries, root


def compare(hit, obs, entries, result):
    if hit["kind"] != 50000 or hit["depth"] != 0:
        raise Block("UNTRUSTED_REGION")
    props = hit["props"]
    name = props["name"]
    matches = list(probe.MAIL.finditer(name))
    if len(matches) != 1 or name.count("@") != 1:
        raise Block("ADDRESS_UNVERIFIED")
    match = matches[0]
    address = match.group()
    # Mask the entire mailbox before looking for independent identifiers. For
    # example user1@example.invalid contains no independent alias evidence.
    remainder = name[:match.start()] + " " + name[match.end():]
    tokens = set(re.split(r"[\s:：,，;；|()（）<>\[\]]+", remainder)) - {""}
    automation = props.get("automation", "")
    if automation:
        tokens.add(automation)
    aliases = {v for v in tokens if probe.ALIAS.fullmatch(v)}
    keys = {k for k in entries if k in tokens and len(k) >= 12 and not probe.MAIL.fullmatch(k)}
    owners = {k for k, (_, addresses) in entries.items() if address in addresses}
    # A delimited fragment in an opaque key has unknown semantics. Report
    # evidence only; never equate it to a literal address field.
    fragments = {k for k in entries if k != address and address in re.split(r"[|:;/,\s]", k)}
    active = entries[obs.key][1]
    result.update(local_addresses=len(active), address_owners=len(owners),
                  alias_hits=len(aliases), key_hits=len(keys), key_address_hits=len(fragments), automation_present=bool(automation),
                  account_marker=bool(probe.ACCOUNT.search(remainder)))
    if len(owners | fragments) > 1 or len(active) > 1 or len(keys) > 1 or len(aliases) > 1:
        raise Block("AMBIGUOUS_IDENTITY")
    if ((owners | fragments) - {obs.key} or keys - {obs.key} or aliases - {obs.alias}
            or (active and address not in active)):
        raise Block("ACCOUNT_MISMATCH")
    if owners:
        return "UNIQUE_ADDRESS_MATCH"
    if keys or aliases or fragments:
        # Display names and provider identifiers do not define schema semantics.
        return "TOKEN_ONLY"
    return "NO_SHARED_IDENTIFIER"


def inspect(result):
    first = expected = None
    for step in range(3):
        if step:
            time.sleep(.65)
        ctx = probe.context(expected)
        expected = ctx
        before = snapshot()
        try:
            hit = locator.collect(*ctx[:2])
        except ValueError as exc:
            code = exc.args[0] if exc.args else None
            raise Block(code if type(code) is str and code in locator.REASONS else "PROVIDER_ERROR") from None
        if snapshot() != before:
            raise Block("CONFIG_CHANGED")
        probe.context(ctx)
        if first is not None:
            if before != first[0]:
                raise Block("CONFIG_CHANGED")
            if hit != first[1]:
                raise Block("WINDOW_SIGNAL_CHANGED")
        first = before, hit
        result["reads"] += 1
    result.update(stable=True, unique_record=True, automatic_location=True)
    return compare(hit, before[0], before[1], result)


def main():
    result = dict(reads=0, stable=False)
    try:
        reason = probe.bounded(lambda: inspect(result), seconds=24)
    except (Block, probe.Stop) as exc:
        reason = exc.args[0]
    except KeyboardInterrupt:
        reason = "CANCELLED"
    except Exception:
        reason = "PROBE_ERROR"
    passed = reason == "UNIQUE_ADDRESS_MATCH"
    print(json.dumps(dict(status="PASS" if passed else "BLOCKED", reason=reason,
                          authorized=False, **result), separators=(",", ":")), flush=True)
    return 0 if passed else 13


if __name__ == "__main__":
    raise SystemExit(main())
