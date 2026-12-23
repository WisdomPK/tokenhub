# -*- coding: utf-8 -*-
"""Win32 window discovery / tracking / hotzone geometry for TokenHub v3.

Lane B (window_tracker): frozen contract per spec appendix A.

Design notes:
- Every ctypes call declares explicit restype/argtypes so 64-bit handles are
  not truncated.
- Public entry points never raise: on any Win32 failure they return None/False
  (or a safe fallback value documented per method).
- DPI: coordinates are physical pixels once the process is PerMonitorV2 aware;
  call `set_dpi_awareness()` once at startup (main.py) before first use.
- Pure geometry (in_hotzone / bar_geometry with an injected work_area) is
  unit-testable without real windows.
"""
from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from dataclasses import dataclass

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

#: Executable names (case-insensitive) of the desktop opencode window to track.
#: opencode 1.x–2.4 used "OpenCode.exe"; opencode 2.6+ (Rune desktop) uses
#: "opencode-desktop.exe". Both are matched so the hotzone follows the window.
#: Reassign this tuple (or PROCESS_NAME) before use to add custom names.
PROCESS_NAMES = ("OpenCode.exe", "opencode-desktop.exe")

#: Legacy single-name constant kept for backward compatibility (and tests).
#: Reassigning it adds a custom tracked executable name.
PROCESS_NAME = "OpenCode.exe"


def _process_name_matches(image_name: str) -> bool:
    """True when `image_name` (e.g. 'opencode-desktop.exe') is a tracked opencode executable."""
    if not image_name:
        return False
    targets = {n.lower() for n in PROCESS_NAMES if n}
    if PROCESS_NAME:
        targets.add(PROCESS_NAME.lower())
    return os.path.basename(image_name).lower() in targets

# ---------------------------------------------------------------------------
# Win32 plumbing
# ---------------------------------------------------------------------------

# DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 == (HANDLE)(ULONG_PTR)-4
_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_MONITOR_DEFAULTTONEAREST = 2
_TH32CS_SNAPPROCESS = 0x00000002
_GA_ROOT = 2

_user32 = ctypes.windll.user32
_kernel32 = ctypes.windll.kernel32

_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


class _PROCESSENTRY32W(ctypes.Structure):
    """PROCESSENTRY32W（进程枚举；th32DefaultHeapID 为 ULONG_PTR，用 c_size_t 防截断）。"""

    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


# SetProcessDpiAwarenessContext exists on Windows 10 1703+; guard so the
# module still imports (and set_dpi_awareness stays a silent no-op) elsewhere.
_set_dpi_awareness_context_fn = getattr(_user32, "SetProcessDpiAwarenessContext", None)
if _set_dpi_awareness_context_fn is not None:
    _set_dpi_awareness_context_fn.restype = wintypes.BOOL
    _set_dpi_awareness_context_fn.argtypes = [ctypes.c_void_p]

_user32.EnumWindows.restype = wintypes.BOOL
_user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]

_user32.IsWindow.restype = wintypes.BOOL
_user32.IsWindow.argtypes = [wintypes.HWND]

_user32.IsWindowVisible.restype = wintypes.BOOL
_user32.IsWindowVisible.argtypes = [wintypes.HWND]

_user32.IsIconic.restype = wintypes.BOOL
_user32.IsIconic.argtypes = [wintypes.HWND]

_user32.GetWindowThreadProcessId.restype = wintypes.DWORD
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]

_user32.GetWindowRect.restype = wintypes.BOOL
_user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]

_user32.GetCursorPos.restype = wintypes.BOOL
_user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]

_user32.MonitorFromRect.restype = wintypes.HMONITOR
_user32.MonitorFromRect.argtypes = [ctypes.POINTER(wintypes.RECT), wintypes.DWORD]

_user32.MonitorFromPoint.restype = wintypes.HMONITOR
_user32.MonitorFromPoint.argtypes = [ctypes.POINTER(wintypes.POINT), wintypes.DWORD]

_user32.GetMonitorInfoW.restype = wintypes.BOOL
_user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]

_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]

_kernel32.CloseHandle.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

_kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
_kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]

# 热区"鼠标下方必须是 opencode 窗口"校验（HWND=c_void_p，防 64 位截断）
_user32.WindowFromPoint.restype = wintypes.HWND
_user32.WindowFromPoint.argtypes = [wintypes.POINT]

_user32.GetAncestor.restype = wintypes.HWND
_user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]

# 进程枚举（CreateToolhelp32Snapshot；argtypes 在 _PROCESSENTRY32W 定义后补齐见下）
_kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
_kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]

_kernel32.Process32FirstW.restype = wintypes.BOOL
_kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]

_kernel32.Process32NextW.restype = wintypes.BOOL
_kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]

_INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value


def set_dpi_awareness() -> None:
    """Set PerMonitorV2 DPI awareness for this process.

    Called once at startup; any failure (unsupported API, already set,
    service session, ...) is silently ignored.
    """
    try:
        if _set_dpi_awareness_context_fn is None:
            return
        _set_dpi_awareness_context_fn(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Rect:
    """Axis-aligned rectangle in physical screen pixels (left < right, top < bottom)."""

    left: int
    top: int
    right: int
    bottom: int

    def width(self) -> int:
        return self.right - self.left

    def height(self) -> int:
        return self.bottom - self.top

    def center_x(self) -> int:
        return (self.left + self.right) // 2


def _clamp(v: int, lo: int, hi: int) -> int:
    """Clamp v into [lo, hi]; an empty range (hi < lo) resolves to lo."""
    if hi < lo:
        return lo
    if v < lo:
        return lo
    if v > hi:
        return hi
    return v


# ---------------------------------------------------------------------------
# Window tracker
# ---------------------------------------------------------------------------


class WindowTracker:
    """Finds and tracks the desktop opencode window via the Win32 API.

    All methods are safe: failures return None/False instead of raising.
    """

    # -- discovery ----------------------------------------------------------

    def find_opencode_window(self) -> int | None:
        """Return the hwnd of the largest visible, non-minimized window owned by a tracked process.

        Enumerates top-level windows, keeps those that are visible, NOT
        minimized (IsIconic; a minimized window must not be tracked — its
        rect is off-screen and its hotzone must not respond), and whose
        process image name matches PROCESS_NAMES (case-insensitive; covers
        both "OpenCode.exe" and "opencode-desktop.exe"), and
        returns the one with the largest area (multi-window processes, e.g.
        hidden splash + main window, resolve to the main window).
        Returns None when nothing matches or on API failure.
        """
        best_hwnd: int | None = None
        best_area = -1

        def _cb(hwnd, _lparam):
            nonlocal best_hwnd, best_area
            try:
                if not _user32.IsWindowVisible(hwnd):
                    return True
                if _user32.IsIconic(hwnd):
                    return True  # 最小化窗口不匹配（热区必须失效）
                pid = self._pid_of(hwnd)
                if pid is None or not self._pid_matches_name(pid):
                    return True
                rect = self.get_rect(hwnd)
                if rect is None:
                    return True
                area = rect.width() * rect.height()
                if area > best_area:
                    best_area = area
                    best_hwnd = int(hwnd)
            except Exception:
                pass
            return True  # keep enumerating

        try:
            if not _user32.EnumWindows(_WNDENUMPROC(_cb), 0):
                return None
        except Exception:
            return None
        return best_hwnd

    # -- state ---------------------------------------------------------------

    def is_valid(self, hwnd: int) -> bool:
        """True if hwnd is an alive, visible, non-minimized top-level window."""
        try:
            h = ctypes.c_void_p(hwnd)
            return bool(
                _user32.IsWindow(h)
                and _user32.IsWindowVisible(h)
                and not _user32.IsIconic(h)
            )
        except Exception:
            return False

    def is_opencode_running(self) -> bool:
        """True if a tracked PROCESS_NAMES process (case-insensitive) currently exists.

        用 CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS) 枚举进程名判断——
        最小化/隐藏窗口不影响该判定（用于"进程在运行就不落屏幕顶边回退"）。
        Never raises; returns False on any failure.
        """
        snapshot = None
        try:
            snapshot = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
            if (not snapshot or snapshot == _INVALID_HANDLE_VALUE
                    or snapshot == -1):
                return False
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = _kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
            while ok:
                if _process_name_matches(entry.szExeFile):
                    return True
                ok = _kernel32.Process32NextW(snapshot, ctypes.byref(entry))
            return False
        except Exception:
            return False
        finally:
            try:
                if snapshot:
                    _kernel32.CloseHandle(snapshot)
            except Exception:
                pass

    def is_point_over_window(self, hwnd: int, x: int, y: int) -> bool:
        """True when the top-level window under point (x, y) is `hwnd`.

        WindowFromPoint 会跳过不可见/透明窗口（热区只在鼠标下方确实是
        opencode 窗口时有效）；GetAncestor(GA_ROOT) 把子窗口归一到顶层
        窗口后比较。HWND 走 wintypes.HWND（c_void_p），防 64 位截断。
        Never raises; returns False on failure.
        """
        try:
            under = _user32.WindowFromPoint(wintypes.POINT(int(x), int(y)))
            if not under:
                return False
            root = _user32.GetAncestor(under, _GA_ROOT)
            if not root:
                return False
            return int(root) == int(hwnd)
        except Exception:
            return False

    # -- geometry -------------------------------------------------------------

    def get_rect(self, hwnd: int) -> Rect | None:
        """Screen rect of hwnd in physical pixels; None on failure."""
        try:
            r = wintypes.RECT()
            if not _user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(r)):
                return None
            return Rect(r.left, r.top, r.right, r.bottom)
        except Exception:
            return None

    def get_cursor_pos(self) -> tuple[int, int] | None:
        """Cursor position in physical screen pixels; None on failure."""
        try:
            p = wintypes.POINT()
            if not _user32.GetCursorPos(ctypes.byref(p)):
                return None
            return (p.x, p.y)
        except Exception:
            return None

    # -- hotzone ---------------------------------------------------------------

    def in_hotzone(
        self, rect: Rect, h: int, width_ratio: float, x: int, y: int, offset: int = 0
    ) -> bool:
        """True when (x, y) is inside the hotzone strip of `rect`.

        `offset` shifts the strip down from the window's top edge (by default 0,
        the strip starts at the very top edge). This lets the hotzone sit below
        the opencode session-tab row instead of overlapping it.

        Boundary contract (kept identical to the unit tests):
          x in [center_x - rect.width()*width_ratio/2, center_x + rect.width()*width_ratio/2]
              -> INCLUSIVE on both edges (exact float comparison).
          y in [rect.top + offset, rect.top + offset + h)
              -> INCLUSIVE at the top, EXCLUSIVE at the top + h.
        A non-positive h yields an empty zone (always False).
        """
        half = rect.width() * width_ratio / 2.0
        cx = rect.center_x()
        return (cx - half <= x <= cx + half) and (
            rect.top + offset <= y < rect.top + offset + h
        )

    def bar_geometry(
        self,
        rect: Rect,
        bar_w: int,
        bar_h: int,
        visible: bool,
        offset: int = 0,
        work_area: Rect | None = None,
    ) -> tuple[int, int]:
        """Position (x, y) for a bar of size bar_w x bar_h attached to `rect`.

        x: starts centered on the window (center_x - bar_w//2), is clamped
           into [rect.left, rect.right - bar_w] (an empty range resolves to
           rect.left), then clamped into the monitor work area of the display
           under the window ([work_area.left, work_area.right - bar_w]; an
           empty range resolves to work_area.left).
        y: rect.top + offset when visible (the bar expands below the top edge,
           e.g. below the session-tab row). When hidden the bar must be FULLY
           OFF-SCREEN, so y = work_area.top - bar_h (above the top edge of the
           work area of the monitor under the window) -- NOT rect.top - bar_h,
           which would leave the bar visibly "hanging" above a window that is
           not at the top of the screen. If the work area cannot be resolved
           (monitor query failed and none was injected), falls back to
           rect.top - bar_h so the bar never ends up lower than the old
           behavior.

        `work_area` is injectable for pure-geometry tests; when None the real
        monitor containing `rect` is queried (MonitorFromRect +
        GetMonitorInfoW). Never raises; falls back to the window-only clamp
        when the monitor query fails.
        """
        x = _clamp(rect.center_x() - bar_w // 2, rect.left, rect.right - bar_w)
        if work_area is None:
            work_area = self._monitor_work_area(rect)
        if work_area is not None:
            x = _clamp(x, work_area.left, work_area.right - bar_w)
        if visible:
            y = rect.top + offset
        elif work_area is not None:
            y = work_area.top - bar_h
        else:
            y = rect.top - bar_h
        return (x, y)

    # -- internals --------------------------------------------------------------

    @staticmethod
    def _pid_of(hwnd) -> int | None:
        try:
            pid = wintypes.DWORD()
            if not _user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid)):
                return None
            return pid.value if pid.value else None
        except Exception:
            return None

    @staticmethod
    def _pid_matches_name(pid: int) -> bool:
        try:
            h = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                return False
            try:
                buf = ctypes.create_unicode_buffer(32768)
                size = wintypes.DWORD(32768)
                if not _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                    return False
                return _process_name_matches(buf.value)
            finally:
                _kernel32.CloseHandle(h)
        except Exception:
            return False

    @staticmethod
    def _monitor_work_area(rect: Rect) -> Rect | None:
        """Work area (excludes taskbar) of the monitor under `rect`; None on failure."""
        try:
            mr = wintypes.RECT(rect.left, rect.top, rect.right, rect.bottom)
            hm = _user32.MonitorFromRect(ctypes.byref(mr), _MONITOR_DEFAULTTONEAREST)
        except Exception:
            return None
        return _work_area_of(hm)


def _work_area_of(hm) -> Rect | None:
    """Work area (excludes taskbar) of an HMONITOR; None on failure."""
    try:
        if not hm:
            return None
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        if not _user32.GetMonitorInfoW(hm, ctypes.byref(mi)):
            return None
        w = mi.rcWork
        return Rect(w.left, w.top, w.right, w.bottom)
    except Exception:
        return None


def get_work_area(x: int, y: int) -> Rect | None:
    """Work area (excludes taskbar) of the monitor containing point (x, y).

    Public helper for positioning child windows (dialogs) on the same display
    as their anchor — mixed-DPI multi-monitor setups must never fall back to
    the primary-screen-centered math. Physical pixels; None on failure.
    """
    try:
        p = wintypes.POINT(x, y)
        hm = _user32.MonitorFromPoint(ctypes.byref(p), _MONITOR_DEFAULTTONEAREST)
    except Exception:
        return None
    return _work_area_of(hm)