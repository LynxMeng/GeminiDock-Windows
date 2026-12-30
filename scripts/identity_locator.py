"""Locate a single corner Button with one address in its accessible Name.

Only return private values to the in-process caller. The caller supplies the
deadline and rechecks the unique client, version and local state around reads.
This is not proof that the displayed account owns the selected local record.
"""
import ctypes
from ctypes import wintypes as wt

import gd_native as native
from scripts.identity_uia import _corner


REASONS = frozenset({
    "WINDOW_CHANGED", "UNTRUSTED_REGION", "POPUP_OR_OVERLAY", "NO_ACCOUNT_CONTROL",
    "NO_ACCOUNT_ADDRESS", "MULTIPLE_CANDIDATES", "CONTROL_LIMIT", "PROVIDER_ERROR",
    "UI_UNSTABLE",
})
_BUTTON = 50000
# Exclude edits, lists/history, menus, text, tooltips, trees and data views.
_EXCLUDED = {50004, 50007, 50008, 50009, 50010, 50011, 50020, 50022,
             50023, 50024, 50028, 50029, 50032}


def _scale(hwnd):
    fn = ctypes.WinDLL("user32", use_last_error=True).GetDpiForWindow
    fn.argtypes = [wt.HWND]
    fn.restype = wt.UINT
    dpi = fn(hwnd)
    if not 96 <= dpi <= 768:
        raise ValueError("UNTRUSTED_REGION")
    return dpi / 96


def _center(node, bounds, scale):
    r = node.CurrentBoundingRectangle
    if not (0 < r.right - r.left <= 320 * scale and 0 < r.bottom - r.top <= 104 * scale):
        return None
    x, y = (r.left + r.right) // 2, (r.top + r.bottom) // 2
    if _corner(bounds, x, y, scale):
        return x, y
    return None


def _scoped(uia, win, node, pid):
    # Compare UIA identities up to the verified root, without ever getting
    # accessible strings from a parent, child, menu item or document.
    walker = uia.RawViewWalker
    for depth in range(64):
        if not node or node.CurrentProcessId != pid:
            raise ValueError("UNTRUSTED_REGION")
        if uia.CompareElements(node, win):
            return depth > 0
        kind = node.CurrentControlType
        if kind in _EXCLUDED or node.CurrentIsPassword or (depth and kind == _BUTTON):
            return False
        node = walker.GetParentElement(node)
    raise ValueError("UNTRUSTED_REGION")


def _value(value):
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > 1024:
        raise ValueError("PROVIDER_ERROR")
    return value.strip()


def _collect(hwnd, pid):
    from scripts.identity_probe import MAIL

    uia, mod = native._load_uia()
    exe = native.app_exe()
    win, _ = native._verified_uia_window(uia, hwnd, exe, expected_pid=pid)
    scale = _scale(hwnd)
    bounds = win.CurrentBoundingRectangle
    cond = uia.CreatePropertyCondition(mod.UIA_ControlTypePropertyId, _BUTTON)
    buttons = win.FindAll(mod.TreeScope_Descendants, cond)
    count = buttons.Length
    if not 0 <= count <= 512:
        raise ValueError("CONTROL_LIMIT")
    matches = None
    inspected = 0
    for index in range(count):
        node = buttons.GetElement(index)
        if node.CurrentControlType != _BUTTON or node.CurrentProcessId != pid:
            raise ValueError("UNTRUSTED_REGION")
        if node.CurrentIsOffscreen or not node.CurrentIsEnabled:
            continue
        center = _center(node, bounds, scale)
        if not center or not _scoped(uia, win, node, pid):
            continue
        inspected += 1
        if inspected > 32:
            raise ValueError("CONTROL_LIMIT")
        name = _value(node.CurrentName)
        if name.count("@") > 1:
            raise ValueError("MULTIPLE_CANDIDATES")
        if name.count("@") != 1 or len(MAIL.findall(name)) != 1:
            continue
        if matches is not None:  # Even the same address on two buttons is ambiguous.
            raise ValueError("MULTIPLE_CANDIDATES")
        matches = node, center, name
    if not matches:
        raise ValueError("NO_ACCOUNT_ADDRESS" if inspected else "NO_ACCOUNT_CONTROL")
    node, center, name = matches
    # UIA bounds and ElementFromPoint use physical pixels. Do not move the
    # cursor or fall back to the nearest ancestor of an obscuring element.
    hit = uia.ElementFromPoint(mod.tagPOINT(*center))
    if not hit or hit.CurrentProcessId != pid or not uia.CompareElements(hit, node):
        raise ValueError("POPUP_OR_OVERLAY")
    if (hit.CurrentControlType != _BUTTON or hit.CurrentIsOffscreen or not hit.CurrentIsEnabled
            or _center(hit, win.CurrentBoundingRectangle, scale) != center
            or not _scoped(uia, win, hit, pid) or _value(hit.CurrentName) != name):
        raise ValueError("UI_UNSTABLE")
    props = {"name": name}
    automation = _value(hit.CurrentAutomationId)
    if automation:
        props["automation"] = automation
    again, _ = native._verified_uia_window(uia, hwnd, exe, expected_pid=pid)
    if not uia.CompareElements(again, win):
        raise ValueError("WINDOW_CHANGED")
    return dict(kind=_BUTTON, depth=0, props=props)


def collect(hwnd: int, pid: int) -> dict:
    reason = "PROVIDER_ERROR"
    try:
        return _collect(hwnd, pid)
    except native.PageNotReady:
        reason = "WINDOW_CHANGED"
    except ValueError as exc:
        if len(exc.args) == 1 and type(exc.args[0]) is str and exc.args[0] in REASONS:
            reason = exc.args[0]
    except Exception:
        pass
    raise ValueError(reason)
