"""0.7.9. Establish an explicit read-only point before testing automatic location."""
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
    from scripts import identity_point as point, identity_center as center
    from scripts import identity_probe as probe, identity_recheck as check
    from scripts import identity_locator as auto, identity_uia as hover
except Exception:
    if __name__ != "__main__":
        raise
    print('{"status":"BLOCKED","reason":"MODULE_ERROR","authorized":false}')
    raise SystemExit(13) from None


def guard(ctx, state):
    probe.context(ctx)
    if check.snapshot() != state:
        raise check.Block("CONFIG_CHANGED")


def center_status(ctx, target):
    uia, mod = native._load_uia()
    code = center.classify(uia, mod, *ctx[:2], target)
    if type(code) is not str or code not in center.REASONS:
        raise check.Block("PROVIDER_ERROR")
    return code


def anchor(ctx, state, report):
    # Neither enumeration nor the geometric center is a prerequisite for
    # comparing the independently verified hover signal with local records.
    print("请在 6 秒内将鼠标移到 Gemini 当前账号头像中心，停住，不点击。等下一条提示。",
          file=sys.stderr, flush=True)
    time.sleep(6)
    first = None
    for step in range(3):
        if step:
            time.sleep(.45)
        guard(ctx, state)
        hit = hover.collect(*ctx[:2])
        guard(ctx, state)
        point.properties(hit)
        if first is not None and hit != first:
            raise check.Block("WINDOW_SIGNAL_CHANGED")
        first = hit
        report["reads"] += 1
    report["stable"] = True
    report["comparison"] = check.compare(first, state[0], state[1], report)
    return first


def locate(ctx, hit, report):
    hwnd, pid = ctx[:2]
    uia, mod = native._load_uia()
    win, _ = native._verified_uia_window(uia, hwnd, native.app_exe(), expected_pid=pid)
    pointer = hover._pointer(hwnd, pid)
    if not hover._corner(win.CurrentBoundingRectangle, *pointer):
        raise check.Block("UNTRUSTED_REGION")
    pt = mod.tagPOINT(*pointer[:2])
    node = uia.ElementFromPoint(pt)
    kind, depth, target = hover._candidate(uia, win, pid, node, pointer)
    if kind != 50000 or depth or hover._properties(target) != hit["props"]:
        raise check.Block("WINDOW_SIGNAL_CHANGED")
    if hover._pointer(hwnd, pid) != pointer:
        raise check.Block("POINTER_MOVED")
    report["center_hover"] = center_status(ctx, target)
    report["passes_scope"] = bool(auto._scoped(uia, win, target, pid))
    cond = uia.CreatePropertyCondition(mod.UIA_ControlTypePropertyId, 50000)
    buttons = win.FindAll(mod.TreeScope_Descendants, cond)
    count = buttons.Length
    if not 0 <= count <= 512:
        raise check.Block("CONTROL_LIMIT")
    # Identity comparison only. No unrelated element strings are requested.
    report["enumerated"] = sum(bool(uia.CompareElements(target, buttons.GetElement(i)))
                               for i in range(count))
    if report["enumerated"] > 1:
        raise check.Block("MULTIPLE_CANDIDATES")
    return target, pt


def inspect(report):
    ctx = probe.context(None)
    state = check.snapshot()
    hit = anchor(ctx, state, report)
    guard(ctx, state)
    ref = locate(ctx, hit, report)
    guard(ctx, state)
    print("现在请在 5 秒内将鼠标移回 PowerShell 内，不要点击。等待最后一行 JSON。",
          file=sys.stderr, flush=True)
    time.sleep(5)
    guard(ctx, state)
    report["away"] = point.away(ctx, ref, hit)
    guard(ctx, state)
    report["center_away"] = center_status(ctx, ref[0])
    guard(ctx, state)
    # Keep failures in the automatic path distinct from the hover comparison.
    # An obstructed or ambiguous center can never produce a PASS.
    matched = point.automatic(ctx, report, "automatic")
    guard(ctx, state)
    if matched and point.properties(matched) != point.properties(hit):
        raise check.Block("LOCATOR_CONFLICT")
    if report["center_hover"] != "DIRECT" or report["center_away"] != "DIRECT":
        raise check.Block("CENTER_NOT_DIRECT")
    if report["away"] != "SAME_NAME":
        raise check.Block("POINT_NOT_REPRODUCED")
    if report["enumerated"] != 1 or not report["passes_scope"] or not matched:
        raise check.Block("AUTO_NOT_REPRODUCED")
    return report["comparison"]


def main():
    report = dict(reads=0, stable=False)
    try:
        reason = probe.bounded(lambda: inspect(report), seconds=50)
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
