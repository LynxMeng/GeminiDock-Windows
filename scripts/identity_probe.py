"""GeminiDock-Windows 0.7.6 Alpha. Ephemeral, read-only correlation, never a binding."""
from __future__ import annotations

import ctypes
from ctypes import wintypes as wt
import json
import logging
import os
from pathlib import Path
import re
import sys
import threading
import time
import warnings
from collections import Counter

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    logging.disable(logging.CRITICAL)
    warnings.simplefilter("ignore")

try:
    import gd_account
    from scripts import account_probe, identity_uia
except Exception:
    if __name__ != "__main__":
        raise
    print('{"status":"BLOCKED","reason":"MODULE_ERROR","authorized":false,"stages":[]}')
    raise SystemExit(13) from None

PASS = "WINDOW_RECORD_CORRELATED"
MAIL = re.compile(r"(?<![\w.+@%-])[a-zA-Z0-9_.+%-]+@[a-zA-Z0-9.-]+\.[A-Za-z]{2,}(?![\w@-])")
ACCOUNT = re.compile(r"帐[号户]|账[号户]|个人资料|头像|\b(?:account|profile|avatar)\b", re.I)
GENERIC = re.compile(r"google|gemini|切换|管理|打开|您的?|当前|菜单|设置|图片|照片|"
                     r"\b(?:your|current|manage|switch|open|menu|picture|photo|settings)\b|[\W_]", re.I)
ALIAS = re.compile(r"(?<![\w.-])user[0-9]{1,9}(?![\w.-])")
PROPS = ("name", "help", "description")
PHASES = ("A", "B", "A2")


class Stop(Exception):
    """Only static codes may cross the report boundary."""


def process_start(pid):
    # A restarted process may reuse both the PID and a window handle.
    k = ctypes.WinDLL("kernel32.dll", winmode=0x800)
    k.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    k.OpenProcess.restype = wt.HANDLE
    k.CloseHandle.argtypes = [wt.HANDLE]
    k.GetProcessTimes.argtypes = [wt.HANDLE] + [ctypes.POINTER(wt.FILETIME)] * 4
    handle = k.OpenProcess(0x1000, False, pid)
    if not handle:
        raise Stop("PROCESS_UNVERIFIED")
    try:
        times = [wt.FILETIME() for _ in range(4)]
        if not k.GetProcessTimes(handle, *(ctypes.byref(x) for x in times)):
            raise Stop("PROCESS_UNVERIFIED")
        return times[0].dwHighDateTime, times[0].dwLowDateTime
    finally:
        k.CloseHandle(handle)


def context(expected):
    status, pid, hwnd, version = account_probe.window_context()
    if status == "ambiguous":
        raise Stop("MULTIPLE_WINDOWS")
    if status != "ready" or not pid or not hwnd:
        raise Stop("WINDOW_CHANGED" if expected else "WINDOW_UNVERIFIED")
    if version != "1.29.3.0":
        raise Stop("VERSION_UNVERIFIED")
    ctx = hwnd, pid, process_start(pid)
    if expected and ctx != expected:
        raise Stop("WINDOW_CHANGED")
    return ctx


def record():
    obs, row = gd_account._snapshot()
    if obs.reason != "CANDIDATE_ONLY":
        raise Stop(obs.reason if obs.reason in gd_account.REASONS else "RECORD_UNVERIFIED")
    if (obs.format != "wire" or not obs.key or not obs.alias or obs.matches != 1
            or obs.constraint not in ("unset", "match") or row.get("userAlias") != obs.alias):
        raise Stop("RECORD_UNVERIFIED")
    return obs, row


def signal(hit, obs, row, stage):
    if (type(hit["kind"]) is not int or hit["kind"] not in identity_uia.KINDS
            or type(hit["depth"]) is not int or not 0 <= hit["depth"] <= 4):
        raise Stop("UNTRUSTED_REGION")
    props = hit["props"]
    values = {p: props[p].strip() for p in PROPS if props.get(p, "").strip()}
    stage.update(control=hit["kind"], depth=hit["depth"], attributes=len(values),
                 available=[p for p in PROPS if p in values])
    if not values:
        raise Stop("MISSING_ATTRIBUTES")
    local = {v for v in (obs.key, row.get("email"), row.get("emailAddress"), row.get("userEmail"))
             if isinstance(v, str) and MAIL.fullmatch(v)}
    mails = {m for v in values.values() for m in MAIL.findall(v)}
    aliases = {a for v in values.values() if "@" not in v for a in ALIAS.findall(v)}
    stage.update(local_addresses=len(local), window_addresses=len(mails))
    if len(local) > 1:
        raise Stop("LOCAL_CONFLICT")
    if len(mails) > 1 or len(aliases) > 1 or any(v.count("@") > 1 for v in values.values()):
        raise Stop("MULTIPLE_CANDIDATES")
    if (local and mails and local != mails) or (aliases and obs.alias not in aliases):
        raise Stop("ACCOUNT_MISMATCH")
    if mails:
        value = next(iter(mails))
        key = next(p for p, v in values.items() if value in v)
        return ("address_match" if local else "address"), key, value
    if aliases:
        return "alias_match", next(p for p, v in values.items() if ALIAS.search(v)), obs.alias
    for p, v in values.items():
        if v == obs.key:
            return "record_match", p, v
    # A descriptive label is weak evidence, even if it follows both switches.
    if not any(ACCOUNT.search(v) for v in values.values()):
        raise Stop("NO_ACCOUNT_MARKER")
    for p, v in values.items():
        if ACCOUNT.search(v) and GENERIC.sub("", ACCOUNT.sub("", v)):
            return "label_only", p, v
    # Some providers put a generic account hint in HelpText and a name
    # in the action label. Never use an AutomationId as a personal signal.
    name = values.get("name", "")
    if not ACCOUNT.search(name) and GENERIC.sub("", name):
        return "label_only", "name", name
    raise Stop("STATIC_LABEL")


def sample(expected, stage):
    first = None
    for i in range(3):
        if i:
            time.sleep(0.45)
        ctx = context(expected)
        expected = ctx
        obs, row = record()
        try:
            hit = identity_uia.collect(*ctx[:2])
        except ValueError as exc:
            code = exc.args[0] if exc.args else None
            raise Stop(code if code in identity_uia.REASONS else "PROVIDER_ERROR") from None
        context(ctx)
        if record() != (obs, row):
            raise Stop("CONFIG_CHANGED")
        current = obs, row, hit
        if first is not None and first != current:
            raise Stop("CONFIG_CHANGED" if first[:2] != current[:2] else "UI_UNSTABLE")
        first = current
    stage.update(stable=True, unique_record=True, constraint=obs.constraint)
    category, source, value = signal(hit, obs, row, stage)
    stage.update(signal=category, source=source)
    return ctx, obs, value


def bounded(fn, seconds=18):
    # Keep COM in the main apartment. Even a blocked provider must end the probe.
    finished = threading.Event()
    def expire():
        if not finished.wait(seconds):
            report("TIMEOUT", [])
            os._exit(13)
    guard = threading.Thread(target=expire, daemon=True)
    guard.start()
    try:
        return fn()
    finally:
        finished.set()
        guard.join()


def diagnose(stages):
    groups = [{}, {}, {}]
    ctx = initial = None
    for phase, prompt in zip(PHASES, (
            "A 请保持当前账号。",
            "B 请手动切换到另一账号并等界面稳定。",
            "A2 请手动切回初始账号并等界面稳定。")):
        print(prompt + " 关闭菜单，在 PowerShell 内按回车，随后在 4 秒内将鼠标移到头像中心。"
              "不要点击，保持不动直到下一条提示。输入 Q 回车可停止。", file=sys.stderr, flush=True)
        if input().strip():
            raise Stop("CANCELLED")
        print("现在移到头像上并保持不动…", file=sys.stderr, flush=True)
        time.sleep(4)
        stage = dict(phase=phase, stable=False)
        stages.append(stage)
        ctx, obs, value = bounded(lambda: sample(ctx, stage))
        for name, mapping, item in zip(("alias_group", "record_group", "window_group"),
                                       groups, (obs.alias, obs.key, value)):
            stage[name] = mapping.setdefault(item, len(mapping) + 1)
        if initial is None:
            initial = obs
            if obs.constraint == "match":
                raise Stop("SWITCH_CONSTRAINED")
            continue
        if Counter(obs.siblings) != Counter(initial.siblings):
            raise Stop("LIST_CHANGED")
        if any(stage[k] != stages[0][k] for k in ("control", "signal", "source")):
            raise Stop("SOURCE_CHANGED")
        want = 2 if phase == "B" else 1
        if stage["alias_group"] != want:
            raise Stop("CONFIG_NOT_REFRESHED" if phase == "B" else "RETURN_MISMATCH")
        if stage["record_group"] != want:
            raise Stop("RECORD_MISMATCH")
        if stage["window_group"] != want:
            raise Stop("STATIC_LABEL" if phase == "B" else "WINDOW_RETURN_MISMATCH")
    return PASS


def report(reason, stages):
    passed = reason == PASS
    print(json.dumps(dict(status="PASS" if passed else "BLOCKED", reason=reason,
                          authorized=False, stages=stages), separators=(",", ":")), flush=True)
    return 0 if passed else 13


def main():
    stages = []
    try:
        print("仅观察头像与账号配置，不发送。请勿输入账号信息，只回传最后一行 JSON。", file=sys.stderr)
        reason = diagnose(stages)
    except Stop as exc:
        reason = exc.args[0]
    except (EOFError, KeyboardInterrupt):
        reason = "CANCELLED"
    except Exception:
        reason = "PROBE_ERROR"
    return report(reason, stages)


if __name__ == "__main__":
    raise SystemExit(main())
