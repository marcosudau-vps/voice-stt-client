"""Minimal Win32 helpers via ctypes (no hooks, no global input handling).

Used only for (a) restoring the previously active foreground window after an
explicitly started interaction ended, and (b) diagnostics/tests (extended
window styles). On other platforms every function is a harmless no-op.
"""

from __future__ import annotations

import sys

__all__ = ["IS_WINDOWS", "WS_EX", "ex_style_flags", "foreground_window", "is_window",
           "restore_foreground", "window_from_point_root"]

IS_WINDOWS = sys.platform == "win32"

WS_EX = {
    "TRANSPARENT": 0x00000020,
    "LAYERED": 0x00080000,
    "NOACTIVATE": 0x08000000,
    "TOOLWINDOW": 0x00000080,
    "TOPMOST": 0x00000008,
    "APPWINDOW": 0x00040000,
}

if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    _u = ctypes.WinDLL("user32", use_last_error=True)
    _u.GetForegroundWindow.restype = wintypes.HWND
    _u.SetForegroundWindow.argtypes = [wintypes.HWND]
    _u.SetForegroundWindow.restype = wintypes.BOOL
    _u.IsWindow.argtypes = [wintypes.HWND]
    _u.IsWindow.restype = wintypes.BOOL
    _u.IsWindowVisible.argtypes = [wintypes.HWND]
    _u.IsWindowVisible.restype = wintypes.BOOL
    _u.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    _u.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    _u.WindowFromPoint.argtypes = [wintypes.POINT]
    _u.WindowFromPoint.restype = wintypes.HWND
    _u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    _u.GetAncestor.restype = wintypes.HWND


def foreground_window() -> int:
    if not IS_WINDOWS:
        return 0
    return int(_u.GetForegroundWindow() or 0)


def is_window(hwnd: int) -> bool:
    return bool(IS_WINDOWS and hwnd and _u.IsWindow(hwnd))


def restore_foreground(previous: int, own: set[int]) -> bool:
    """Give the foreground back to ``previous`` if *we* currently own it.

    Only acts when one of our own windows is the foreground window (i.e. the
    user explicitly clicked into the interactive panel); never activates an
    arbitrary foreign window.
    """
    if not IS_WINDOWS or not previous or previous in own:
        return False
    if foreground_window() not in own:
        return False
    if not (_u.IsWindow(previous) and _u.IsWindowVisible(previous)):
        return False
    return bool(_u.SetForegroundWindow(previous))


def ex_style_flags(hwnd: int) -> set[str]:
    if not IS_WINDOWS or not hwnd:
        return set()
    v = _u.GetWindowLongPtrW(hwnd, -20)
    return {name for name, bit in WS_EX.items() if v & bit}


def window_from_point_root(x_phys: int, y_phys: int) -> int:
    """Top-level window that receives a click at the physical screen point."""
    if not IS_WINDOWS:
        return 0
    h = _u.WindowFromPoint(wintypes.POINT(int(x_phys), int(y_phys)))
    return int(_u.GetAncestor(h, 2) or 0) if h else 0
