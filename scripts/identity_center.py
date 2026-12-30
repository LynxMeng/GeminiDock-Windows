"""Classify the physical center of an already verified account button.

No text reads, UI interactions, or searches beyond the point and two parents.
The caller verifies the target's root and client before and after sampling.
"""
import ctypes
from ctypes import wintypes as wt

import gd_native as native


REASONS = frozenset({
    "DIRECT", "CHILD", "EMPTY", "FOREIGN_PROCESS", "UNRELATED", "POPUP",
    "INTERACTIVE", "INVALID_TARGET", "PROVIDER_ERROR",
})
# Is{ExpandCollapse,Invoke,SelectionItem,Toggle,Value}PatternAvailable.
_ACTIONS = (30028, 30031, 30036, 30041, 30043)


def _owner(hwnd, pid, x, y):
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.WindowFromPhysicalPoint.argtypes = [wt.POINT]
    user.WindowFromPhysicalPoint.restype = wt.HWND
    user.GetAncestor.argtypes = [wt.HWND, wt.UINT]
    user.GetAncestor.restype = wt.HWND
    child = user.WindowFromPhysicalPoint(wt.POINT(x, y))
    if not child:
        return "EMPTY"
    if native._window_pid(child) != pid:
        return "FOREIGN_PROCESS"
    # GA_ROOT rejects even an owned popup in the same process.
    if user.GetAncestor(child, 2) != hwnd:
        return "POPUP"
    if native._window_pid(hwnd) != pid:
        return "INVALID_TARGET"
    return None


def _classify(uia, mod, hwnd, pid, target):
    if (not hwnd or not pid or not target or target.CurrentProcessId != pid
            or target.CurrentControlType != 50000 or target.CurrentIsOffscreen
            or target.CurrentIsPassword or not target.CurrentIsEnabled):
        return "INVALID_TARGET"
    r = target.CurrentBoundingRectangle
    if r.left >= r.right or r.top >= r.bottom:
        return "INVALID_TARGET"
    x, y = (r.left + r.right) // 2, (r.top + r.bottom) // 2
    issue = _owner(hwnd, pid, x, y)
    if issue:
        return issue
    node = uia.ElementFromPoint(mod.tagPOINT(x, y))
    if not node:
        return "EMPTY"
    for depth in range(3):
        if not node:
            return "UNRELATED"
        if node.CurrentProcessId != pid:
            return "FOREIGN_PROCESS"
        kind = node.CurrentControlType
        if kind in (50009, 50011, 50022, 50032):
            return "POPUP"
        rect = node.CurrentBoundingRectangle
        if (node.CurrentIsOffscreen or node.CurrentIsPassword or
                not (rect.left <= x < rect.right and rect.top <= y < rect.bottom)):
            return "UNRELATED"
        if uia.CompareElements(node, target):
            if kind != 50000 or not node.CurrentIsEnabled:
                return "INVALID_TARGET"
            return "CHILD" if depth else "DIRECT"
        if depth == 2 or kind not in (50006, 50020):  # Image or Text only
            return "UNRELATED"
        if node.CurrentIsKeyboardFocusable:
            return "INTERACTIVE"
        for prop in _ACTIONS:
            # UIA returns VARIANT_BOOL. Unknown provider values fail closed.
            if node.GetCurrentPropertyValue(prop) is not False:
                return "INTERACTIVE"
        node = uia.RawViewWalker.GetParentElement(node)
    return "UNRELATED"


def classify(uia, mod, hwnd, pid, target):
    try:
        return _classify(uia, mod, hwnd, pid, target)
    except Exception:
        return "PROVIDER_ERROR"
