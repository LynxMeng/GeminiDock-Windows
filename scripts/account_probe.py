"""Read-only, single-process account correlation. No dispatch or persistent identity."""
from __future__ import annotations

import json
import sys
import threading
import time
from collections import Counter
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import gd_account
    import gd_native
except Exception:
    if __name__ != "__main__":
        raise
    print('{"status":"BLOCKED","reason":"MODULE_ERROR","authorized":false,"stages":[]}')
    raise SystemExit(13) from None

_TARGET = "1.29.3.0"
_TIMEOUT = 8.0
_WINDOW_STATES = {
    "unsupported", "not_running", "enumeration_failed", "visibility_unknown",
    "ambiguous", "hidden_only", "no_match", "minimized", "identity_unverified", "ready",
}
_CONSTRAINTS = {"unset", "match", "mismatch", "conflict", "unknown"}


def window_context():
    """Keep handles and process IDs in memory only. Never attach UIA or open the app."""
    try:
        # Avoid walking redirected client directories for a file-version lookup.
        gd_account._checked(gd_account.local_root() / "Google" / "Gemini")
        row, hwnd = gd_native.native_window_probe()
        status = row["status"]
        if status != "ready":
            return status, 0, 0, ""
        pid = gd_native._window_pid(hwnd)
        exe = gd_native.app_exe()
        if pid and gd_native._verified_process(exe, pid):
            version = gd_native._file_version(exe)
            if version and gd_native._window_pid(hwnd) == pid:
                return "ready", pid, hwnd, ".".join(map(str, version))
    except Exception:
        pass
    return "identity_unverified", 0, 0, ""


def _sample():
    # The budget includes file I/O and process enumeration. A hung read must not
    # stall the command indefinitely. End the entire probe on timeout.
    samples = []

    def collect():
        try:
            before = window_context()
            observations = [gd_account.observe()]
            for _ in range(2):
                time.sleep(0.7)
                observations.append(gd_account.observe())
            samples.append((before, observations, window_context()))
        except Exception:
            # Do not let a thread exception expose any parser arguments or paths.
            pass

    worker = threading.Thread(target=collect, daemon=True)
    worker.start()
    worker.join(_TIMEOUT)
    if worker.is_alive():
        raise TimeoutError
    if not samples:
        raise RuntimeError
    return samples[0]


def _group(mapping, value):
    return mapping.setdefault(value, len(mapping) + 1) if value else None


def _comparison(previous, current):
    if previous is None:
        return "initial"
    if previous == current:
        return "same"
    return "reordered" if Counter(previous) == Counter(current) else "changed"


def _summary(samples):
    # Explicit allowlist, never serialize the observation or its __dict__.
    aliases, records, stages = {}, {}, []
    previous = None
    first = samples[0][0]
    for phase, (before, readings, after) in zip(("A", "B", "A2"), samples):
        obs = readings[-1]
        window, pid, hwnd, version = before
        if before != after and after[0] != "ready":
            window = after[0]
        if window not in _WINDOW_STATES:
            window = "identity_unverified"
        fields = list(obs.fields)
        if not all(type(x) is int and x >= 0 for triplet in fields for x in triplet):
            raise ValueError
        if type(obs.matches) is not int or obs.matches < 0:
            raise ValueError
        stages.append({
            "phase": phase,
            "stable": all(item == obs for item in readings) and obs.reason != "CHANGED",
            "window": window,
            "same_window": bool(pid and hwnd and before == after == first),
            "target_version": version == _TARGET,
            "format": obs.format if obs.format in ("legacy", "wire") else "unknown",
            "reason": obs.reason if obs.reason in gd_account.REASONS else "UNKNOWN",
            "fields": fields,
            "alias_shaped": bool(obs.alias),
            "alias_group": _group(aliases, obs.alias),
            "record_group": _group(records, obs.key if obs.matches == 1 else ""),
            "same_record": (obs.key == previous.key if previous and obs.key and previous.key else None),
            "matches": obs.matches,
            "constraint": obs.constraint if obs.constraint in _CONSTRAINTS else "unknown",
            "list_change": _comparison(previous.siblings if previous else None, obs.siblings),
        })
        previous = obs
    return stages


def _conclusion(stages):
    if len(stages) != 3:
        return "SINGLE_ONLY"
    if any(not s["stable"] for s in stages):
        return "UNSTABLE"
    if any(s["window"] != "ready" for s in stages):
        return "WINDOW_UNVERIFIED"
    if any(not s["same_window"] for s in stages):
        return "WINDOW_CHANGED"
    if any(not s["target_version"] for s in stages):
        return "VERSION_UNVERIFIED"
    if any(s["constraint"] not in ("unset", "match") for s in stages):
        return "CONSTRAINT_UNVERIFIED"
    if any(s["format"] != "wire" or s["reason"] != "CANDIDATE_ONLY" or
           s["matches"] != 1 or not s["record_group"] or not s["alias_group"] for s in stages):
        return "CANDIDATE_UNVERIFIED"
    if any(s["list_change"] == "changed" for s in stages):
        return "LIST_CHANGED"
    if [s["alias_group"] for s in stages] != [1, 2, 1]:
        return "NO_SWITCH_OR_STALE" if stages[0]["alias_group"] == stages[1]["alias_group"] else "RETURN_MISMATCH"
    if [s["record_group"] for s in stages] != [1, 2, 1]:
        return "RECORD_MISMATCH"
    return "ABA_CORRELATED"


def _report(reason, stages):
    passed = reason == "ABA_CORRELATED"
    print(json.dumps({"status": "PASS" if passed else "BLOCKED", "reason": reason,
                      "authorized": False, "stages": stages}, separators=(",", ":")))
    return 0 if passed else 13


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args not in (["--single"], ["--interactive"]):
        print("account_probe.py --interactive | --single", file=sys.stderr)
        return 0 if args in (["-h"], ["--help"]) else 2
    samples = []
    try:
        if args == ["--single"]:
            samples.append(_sample())
        else:
            print("只读账号诊断。保持同一 Gemini 主窗口可见，不要重启。"
                  "不要输入任何账号信息。仅复制最后一行 JSON。", file=sys.stderr)
            prompts = (
                "A：确认当前账号后按回车。只有一个账号请按 S 再回车。",
                "B：请手动切到另一个账号，确认界面加载完成后按回车。",
                "A′：请手动切回最初账号，确认界面加载完成后按回车。",
            )
            for phase, prompt in enumerate(prompts):
                print(prompt, file=sys.stderr, flush=True)
                answer = input().strip().lower()
                single = phase == 0 and answer == "s"
                if answer and not single:
                    return _report("CANCELLED", [])
                print("正在复读，请保持界面不变…", file=sys.stderr, flush=True)
                samples.append(_sample())
                if single:
                    break
            print("PASS 只表示观察到切换相关性，不授予发送权限。请仅回传下方一行。",
                  file=sys.stderr, flush=True)
        stages = _summary(samples)
        return _report(_conclusion(stages), stages)
    except (EOFError, KeyboardInterrupt):
        return _report("CANCELLED", [])
    except TimeoutError:
        return _report("TIMEOUT", [])
    except Exception:
        return _report("PROBE_ERROR", [])


if __name__ == "__main__":
    raise SystemExit(main())
