"""Read-only hover sample. The caller checks version, uniqueness and timeout.

The result contains private, process-local strings. Never serialize or log it.
A hit is only a candidate, never an authenticated account.
"""
import ctypes
from ctypes import wintypes as wt

import gd_native as native


REASONS = frozenset({
    "WINDOW_CHANGED", "UNTRUSTED_REGION", "POPUP_OR_OVERLAY", "NO_ACCOUNT_CONTROL",
    "MULTIPLE_CONTROLS", "MISSING_ATTRIBUTES", "PROVIDER_ERROR", "POINTER_MOVED",
})
# Button, Hyperlink, Image, MenuItem and SplitButton.
KINDS = frozenset({50000, 50005, 50006, 50011, 50031})


def _pointer(hwnd, pid):
    # Both UIA and these Win32 calls use physical screen coordinates, including
    # negative positions on monitors left of the primary display.
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.GetPhysicalCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
    user.WindowFromPhysicalPoint.argtypes = [wt.POINT]
    user.WindowFromPhysicalPoint.restype = wt.HWND
    user.GetAncestor.argtypes = [wt.HWND, wt.UINT]
    user.GetAncestor.restype = wt.HWND
    user.GetDpiForWindow.argtypes = [wt.HWND]
    user.GetDpiForWindow.restype = wt.UINT
    pt = wt.POINT()
    if not user.GetPhysicalCursorPos(ctypes.byref(pt)):
        raise ValueError("UNTRUSTED_REGION")
    child = user.WindowFromPhysicalPoint(pt)
    # GA_ROOT, deliberately *not* GA_ROOTOWNER. Never chase separate popups,
    # including a tooltip from the same process obscuring the original target.
    if not child or user.GetAncestor(child, 2) != hwnd or native._window_pid(child) != pid:
        raise ValueError("POPUP_OR_OVERLAY")
    dpi = user.GetDpiForWindow(hwnd)
    if not 96 <= dpi <= 768:
        raise ValueError("UNTRUSTED_REGION")
    return pt.x, pt.y, dpi / 96


def _corner(rect, x, y, scale):
    w, h = rect.right - rect.left, rect.bottom - rect.top
    dx, dy = x - rect.left, y - rect.top
    if not (0 <= dx < w and 0 <= dy < h):
        return False
    top = dy < min(h / 4, 144 * scale) and min(dx, w - dx) < min(w / 4, 208 * scale)
    bottom_left = h - dy <= min(h / 5, 112 * scale) and dx < min(w / 4, 264 * scale)
    return top or bottom_left


def _candidate(uia, win, pid, hit, pointer):
    # Validate ancestry using only structural properties before reading any
    # accessible strings. Consider just the hit and its four nearest parents.
    node = hit
    candidates = []
    walker = uia.RawViewWalker
    for depth in range(64):
        if not node or node.CurrentProcessId != pid:
            raise ValueError("UNTRUSTED_REGION")
        if uia.CompareElements(node, win):
            break
        kind = node.CurrentControlType
        if kind in (50004, 50007, 50024, 50029) or node.CurrentIsPassword:
            # Never inspect edits, list items, trees of private data or data items.
            raise ValueError("UNTRUSTED_REGION")
        if kind == 50022:  # ToolTip
            raise ValueError("POPUP_OR_OVERLAY")
        if depth <= 4 and kind in KINDS:
            candidates.append((kind, depth, node))
        node = walker.GetParentElement(node)
    else:
        raise ValueError("UNTRUSTED_REGION")
    if not candidates:
        raise ValueError("NO_ACCOUNT_CONTROL")
    # An image inside a single actionable control is a common avatar shape.
    # Prefer its enclosing action. Never choose between nested actions.
    if len(candidates) == 2 and candidates[0][0] == 50006 and candidates[1][0] != 50006:
        candidates.pop(0)
    if len(candidates) != 1:
        raise ValueError("MULTIPLE_CONTROLS")
    kind, depth, node = candidates[0]
    r = node.CurrentBoundingRectangle
    x, y, scale = pointer
    if (node.CurrentIsOffscreen or not node.CurrentIsEnabled
            or not (r.left <= x < r.right and r.top <= y < r.bottom)
            or r.right - r.left > 320 * scale or r.bottom - r.top > 104 * scale
            or not _corner(win.CurrentBoundingRectangle, (r.left + r.right) // 2,
                           (r.top + r.bottom) // 2, scale)):
        raise ValueError("UNTRUSTED_REGION")
    return kind, depth, node


def _properties(node):
    props = {}
    for key, getter in (
        ("name", lambda: node.CurrentName),
        ("help", lambda: node.CurrentHelpText),
        ("description", lambda: node.GetCurrentPropertyValue(30159)),  # FullDescription
        ("automation", lambda: node.CurrentAutomationId),
    ):
        try:
            value = getter()
        except Exception:
            continue  # Optional properties vary by UIA provider.
        if isinstance(value, str) and value.strip():
            if len(value) > 1024:
                raise ValueError("PROVIDER_ERROR")
            props[key] = value.strip()
    if not props:
        raise ValueError("MISSING_ATTRIBUTES")
    return props


def _collect(hwnd, pid):
    uia, mod = native._load_uia()
    exe = native.app_exe()
    win, _ = native._verified_uia_window(uia, hwnd, exe, expected_pid=pid)
    pointer = _pointer(hwnd, pid)
    if not _corner(win.CurrentBoundingRectangle, *pointer):
        raise ValueError("UNTRUSTED_REGION")
    pt = mod.tagPOINT(*pointer[:2])
    hit = uia.ElementFromPoint(pt)
    kind, depth, node = _candidate(uia, win, pid, hit, pointer)
    props = _properties(node)
    again, _ = native._verified_uia_window(uia, hwnd, exe, expected_pid=pid)
    if not uia.CompareElements(again, win):
        raise ValueError("WINDOW_CHANGED")
    if _pointer(hwnd, pid) != pointer or not uia.CompareElements(hit, uia.ElementFromPoint(pt)):
        raise ValueError("POINTER_MOVED")
    return dict(kind=kind, depth=depth, props=props)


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
