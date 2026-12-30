"""0.7.8 diagnostic. Compare FindAll with a verified point in one process."""
import ctypes
from ctypes import wintypes as wt
import json
import logging
from pathlib import Path
import sys
import time
import warnings

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    logging.disable(logging.CRITICAL)
    warnings.simplefilter("ignore")

try:
    import gd_native as native
    from scripts import identity_uia as hover, identity_locator as auto
    from scripts import identity_probe as probe, identity_recheck as check
except Exception:
    if __name__ != "__main__":
        raise
    print('{"status":"BLOCKED","reason":"MODULE_ERROR","authorized":false}')
    raise SystemExit(13) from None


ABSENT = {"NO_ACCOUNT_ADDRESS", "NO_ACCOUNT_CONTROL"}


def automatic(ctx, report, label):
    try:
        hit = auto.collect(*ctx[:2])
    except ValueError as exc:
        code = exc.args[0] if exc.args else None
        if type(code) is not str or code not in auto.REASONS:
            raise check.Block("PROVIDER_ERROR") from None
        report[label] = code
        if code not in ABSENT:
            raise check.Block(code) from None
        return None
    report[label] = "FOUND"
    return hit


def properties(hit):
    if hit["kind"] != 50000 or hit["depth"] != 0:
        raise check.Block("UNTRUSTED_REGION")
    props = hit["props"]
    name = props.get("name", "")
    if name.count("@") != 1 or len(probe.MAIL.findall(name)) != 1:
        raise check.Block("ADDRESS_UNVERIFIED")
    return name, props.get("automation", "")


def point_info(ctx, hit, report):
    # Keep the actual provider object and physical coordinates in RAM only.
    hwnd, pid = ctx[:2]
    uia, mod = native._load_uia()
    win, _ = native._verified_uia_window(uia, hwnd, native.app_exe(), expected_pid=pid)
    pointer = hover._pointer(hwnd, pid)
    pt = mod.tagPOINT(*pointer[:2])
    node = uia.ElementFromPoint(pt)
    kind, depth, target = hover._candidate(uia, win, pid, node, pointer)
    if (kind != 50000 or depth or auto._value(target.CurrentName) != properties(hit)[0]
            or hover._pointer(hwnd, pid) != pointer):
        raise check.Block("POINTER_MOVED")
    cond = uia.CreatePropertyCondition(mod.UIA_ControlTypePropertyId, 50000)
    buttons = win.FindAll(mod.TreeScope_Descendants, cond)
    count = buttons.Length
    if not 0 <= count <= 512:
        raise check.Block("CONTROL_LIMIT")
    # Compare identities only. Do not read names from enumeration here.
    occurrences = sum(bool(uia.CompareElements(target, buttons.GetElement(i))) for i in range(count))
    report["enumerated"] = occurrences
    if occurrences > 1:
        raise check.Block("MULTIPLE_CANDIDATES")
    report["passes_scope"] = bool(auto._scoped(uia, win, target, pid))
    center = auto._center(target, win.CurrentBoundingRectangle, pointer[2])
    report["center_same"] = bool(center and uia.CompareElements(
        target, uia.ElementFromPoint(mod.tagPOINT(*center))))
    return target, pt


def away(ctx, reference, hit):
    # A new object at the old coordinates is never a source of accessible text.
    hwnd, pid = ctx[:2]
    target, pt = reference
    uia, _ = native._load_uia()
    win, _ = native._verified_uia_window(uia, hwnd, native.app_exe(), expected_pid=pid)
    node = uia.ElementFromPoint(pt)
    if not node or node.CurrentProcessId != pid or not uia.CompareElements(node, target):
        return "OTHER_ELEMENT"
    kind, depth, node = hover._candidate(uia, win, pid, node, (pt.x, pt.y, auto._scale(hwnd)))
    if kind != 50000 or depth:
        return "OTHER_ELEMENT"
    rect = node.CurrentBoundingRectangle
    cursor = wt.POINT()
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.GetPhysicalCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
    if not user.GetPhysicalCursorPos(ctypes.byref(cursor)):
        return "UNKNOWN_POINTER"
    if rect.left <= cursor.x < rect.right and rect.top <= cursor.y < rect.bottom:
        return "STILL_HOVERED"
    name = auto._value(node.CurrentName)
    if name == properties(hit)[0]:
        return "SAME_NAME"
    if "@" in name:
        raise check.Block("WINDOW_SIGNAL_CHANGED")
    return "ADDRESS_ABSENT"


def inspect(report):
    ctx = probe.context(None)
    state = check.snapshot()

    def guard():
        probe.context(ctx)
        if check.snapshot() != state:
            raise check.Block("CONFIG_CHANGED")

    initial = automatic(ctx, report, "initial")
    guard()
    if not initial:
        time.sleep(.6)
        initial = automatic(ctx, report, "settled")
        guard()
    guided = initial is None
    report["mode"] = "point" if guided else "automatic"
    if guided:
        print("现在请在 6 秒内将鼠标移到 Gemini 账号头像中心。不要点击，保持不动，等下一条提示。",
              file=sys.stderr, flush=True)
        time.sleep(6)
    first = initial
    for i in range(3):
        if i:
            time.sleep(.45)
        guard()
        hit = hover.collect(*ctx[:2]) if guided else automatic(ctx, report, "repeat")
        guard()
        if not hit or (first and hit != first):
            raise check.Block("WINDOW_SIGNAL_CHANGED")
        properties(hit)
        first = hit
        report["reads"] += 1
    report["stable"] = True
    result = check.compare(first, state[0], state[1], report)
    report["comparison"] = result
    if guided:
        guard()
        ref = point_info(ctx, first, report)
        guard()
        during = automatic(ctx, report, "during")
        if during and properties(during) != properties(first):
            raise check.Block("LOCATOR_CONFLICT")
        guard()
        print("请在 5 秒内将鼠标移回 PowerShell 窗口内，不要点击或切号。等待最后一行 JSON。",
              file=sys.stderr, flush=True)
        time.sleep(5)
        guard()
        report["away"] = away(ctx, ref, first)
        guard()
        after = automatic(ctx, report, "after")
        if after and properties(after) != properties(first):
            raise check.Block("LOCATOR_CONFLICT")
        guard()
        if report["away"] != "SAME_NAME":
            raise check.Block("POINT_NOT_REPRODUCED")
    return result


def main():
    report = dict(reads=0, stable=False)
    try:
        print("只读检查中。请先将鼠标留在 PowerShell 内，等待提示，无需按键。", file=sys.stderr, flush=True)
        reason = probe.bounded(lambda: inspect(report), seconds=55)
    except (probe.Stop, check.Block) as exc:
        reason = exc.args[0]
    except ValueError as exc:
        code = exc.args[0] if exc.args else None
        reason = code if type(code) is str and code in hover.REASONS | auto.REASONS else "PROVIDER_ERROR"
    except KeyboardInterrupt:
        reason = "CANCELLED"
    except Exception:
        reason = "PROBE_ERROR"
    passed = reason == "UNIQUE_ADDRESS_MATCH"
    print(json.dumps(dict(status="PASS" if passed else "BLOCKED", reason=reason,
                          authorized=False, **report), separators=(",", ":")), flush=True)
    return 0 if passed else 13


if __name__ == "__main__":
    raise SystemExit(main())
