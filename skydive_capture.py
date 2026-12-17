"""Fast Windows GDI screen capture (StretchBlt / BitBlt into a DIB section).

Pure ctypes, no third-party dependencies. Returns raw BGRA bytes; the caller
turns them into a PIL image (``Image.frombuffer(..., "BGRX")``) which is a
C-speed copy, or uses them directly.

Displays are enumerated individually (``list_displays`` / ``resolve_display``);
capture never stitches monitors together.  ``GdiCapturer(display=N)`` (or
``select_display``) picks one monitor — ``0`` means the primary display, ``1..N``
are the 1-based enumeration indexes shown by ``/skydive displays``.

Grabs:
    grab_small_rgb(w, h)  capture the selected display into a w×h DIB with
                          letterboxing (cheap analysis frame — GDI does the
                          downscale)
    grab_full_rgb()       BitBlt the selected display 1:1 (keyframe on demand)
    grab_window_rgb(hwnd, w, h)
                          capture one window off-screen with PrintWindow (falling back
                          to GetWindowDC + BitBlt), letterboxed to w×h — background
                          window mode works while other windows cover it.

DPI: capture/enumeration threads call ``set_thread_dpi_aware()`` so monitor
rects, GetSystemMetrics / GDI and UIA bboxes share physical virtual-desktop
coordinates.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from typing import Optional, Tuple

IS_WINDOWS = sys.platform == "win32"

SRCCOPY = 0x00CC0020
BLACKNESS = 0x00000042
PW_RENDERFULLCONTENT = 2
COLORONCOLOR = 3
SM_CXSCREEN = 0
SM_CYSCREEN = 1
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
SM_CMONITORS = 80
MONITORINFOF_PRIMARY = 1

_MONITORENUMPROC = None
_user32 = _gdi32 = None
if IS_WINDOWS:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    _user32.GetDC.restype = wintypes.HDC
    _user32.GetDC.argtypes = [wintypes.HWND]
    _user32.ReleaseDC.restype = ctypes.c_int
    _user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    _user32.GetSystemMetrics.restype = ctypes.c_int
    _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.GetWindowDC.restype = wintypes.HDC
    _user32.GetWindowDC.argtypes = [wintypes.HWND]
    _user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, ctypes.c_uint]
    _user32.PrintWindow.restype = wintypes.BOOL
    _user32.EnumDisplayMonitors.argtypes = [
        wintypes.HDC, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    _user32.EnumDisplayMonitors.restype = wintypes.BOOL
    _user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _user32.GetMonitorInfoW.restype = wintypes.BOOL
    _MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL, ctypes.c_void_p, wintypes.HDC, ctypes.c_void_p, ctypes.c_void_p
    )

    _gdi32.CreateCompatibleDC.restype = wintypes.HDC
    _gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    _gdi32.DeleteDC.restype = wintypes.BOOL
    _gdi32.DeleteDC.argtypes = [wintypes.HDC]
    _gdi32.SelectObject.restype = wintypes.HGDIOBJ
    _gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    _gdi32.DeleteObject.restype = wintypes.BOOL
    _gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    _gdi32.SetStretchBltMode.restype = ctypes.c_int
    _gdi32.SetStretchBltMode.argtypes = [wintypes.HDC, ctypes.c_int]
    _gdi32.StretchBlt.restype = wintypes.BOOL
    _gdi32.StretchBlt.argtypes = [
        wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.DWORD,
    ]
    _gdi32.BitBlt.restype = wintypes.BOOL
    _gdi32.BitBlt.argtypes = [
        wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD,
    ]
    _gdi32.PatBlt.restype = wintypes.BOOL
    _gdi32.PatBlt.argtypes = [
        wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.DWORD,
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


if IS_WINDOWS:
    _gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    _gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC,
        ctypes.POINTER(_BITMAPINFO),
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.HANDLE,
        wintypes.DWORD,
    ]


class _Dib:
    """A DIB section selected into its own memory DC."""

    __slots__ = ("hdc", "hbmp", "bits", "width", "height")

    def __init__(self, width: int, height: int, ref_hdc) -> None:
        self.width = int(width)
        self.height = int(height)
        self.hdc = _gdi32.CreateCompatibleDC(ref_hdc)
        if not self.hdc:
            raise ctypes.WinError(ctypes.get_last_error())
        bmi = _BITMAPINFO()
        h = bmi.bmiHeader
        h.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        h.biWidth = self.width
        h.biHeight = -self.height  # top-down
        h.biPlanes = 1
        h.biBitCount = 32
        h.biCompression = 0  # BI_RGB
        bits = ctypes.c_void_p()
        hbmp = _gdi32.CreateDIBSection(self.hdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        if not hbmp or not bits.value:
            err = ctypes.get_last_error()
            _gdi32.DeleteDC(self.hdc)
            raise ctypes.WinError(err)
        self.hbmp = hbmp
        self.bits = bits.value
        _gdi32.SelectObject(self.hdc, hbmp)

    def close(self) -> None:
        try:
            if getattr(self, "hdc", None):
                if getattr(self, "hbmp", None):
                    _gdi32.SelectObject(self.hdc, None)
                    _gdi32.DeleteObject(self.hbmp)
                _gdi32.DeleteDC(self.hdc)
        except Exception:
            pass
        self.hdc = self.hbmp = self.bits = None  # type: ignore[assignment]


def set_thread_dpi_aware() -> bool:
    """Make the calling thread DPI-aware (per-monitor v2) so GDI sees physical pixels."""
    if not IS_WINDOWS:
        return False
    try:
        fn = _user32.SetThreadDpiAwarenessContext
        fn.restype = wintypes.HANDLE
        fn.argtypes = [wintypes.HANDLE]
        fn(wintypes.HANDLE(-4))  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
        return True
    except Exception:
        return False


def _primary_fallback() -> dict:
    width = int(_user32.GetSystemMetrics(SM_CXSCREEN)) if IS_WINDOWS else 0
    height = int(_user32.GetSystemMetrics(SM_CYSCREEN)) if IS_WINDOWS else 0
    if width <= 0 or height <= 0:
        width, height = 1280, 720
    return {
        "index": 1,
        "device": "PRIMARY",
        "x": 0,
        "y": 0,
        "width": width,
        "height": height,
        "primary": True,
    }


def list_displays() -> list[dict]:
    """Enumerate physical monitors; returns 1-based indexes sorted by position.

    The index is only valid for the current enumeration (hot-plug / GPU changes
    can reorder it); the device name is reported alongside for diagnostics.
    """
    if not IS_WINDOWS:
        return []
    set_thread_dpi_aware()
    found: list[dict] = []

    @_MONITORENUMPROC
    def _cb(hmon, _hdc, _lprect, _lparam):
        info = _MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
        if _user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            rect = info.rcMonitor
            work = info.rcWork
            width = int(rect.right - rect.left)
            height = int(rect.bottom - rect.top)
            if width > 0 and height > 0:
                found.append({
                    "device": str(info.szDevice or ""),
                    "x": int(rect.left),
                    "y": int(rect.top),
                    "width": width,
                    "height": height,
                    "primary": bool(int(info.dwFlags) & MONITORINFOF_PRIMARY),
                    "work": [
                        int(work.left), int(work.top),
                        int(work.right - work.left), int(work.bottom - work.top),
                    ],
                })
        return True

    try:
        _user32.EnumDisplayMonitors(None, None, _cb, None)
    except Exception:
        found = []
    if not found:
        return [_primary_fallback()]
    found.sort(key=lambda item: (item["x"], item["y"], item["device"]))
    for index, item in enumerate(found, 1):
        item["index"] = index
    return found


def resolve_display(selection: int = 0) -> dict:
    """Resolve ``0`` (primary) or a 1-based index to a display descriptor."""
    displays = list_displays()
    try:
        number = int(selection or 0)
    except Exception:
        number = 0
    if not displays:
        if number <= 0 or number == 1:
            return _primary_fallback()
        raise ValueError(f"显示屏 {number} 不存在")
    if number <= 0:
        for item in displays:
            if item.get("primary"):
                return item
        return displays[0]
    if 1 <= number <= len(displays):
        return displays[number - 1]
    raise ValueError(f"显示屏 {number} 不存在（可用 1..{len(displays)}）")


class GdiCapturer:
    """Single-display GDI capture. Not thread-safe; use from one thread."""

    def __init__(self, display: int = 0) -> None:
        if not IS_WINDOWS:
            raise RuntimeError("GDI capture is Windows-only")
        self._hdc_screen = _user32.GetDC(None)
        if not self._hdc_screen:
            raise ctypes.WinError(ctypes.get_last_error())
        self.displays = list_displays()
        info = resolve_display(display)
        self._current = dict(info)
        self.display = int(info["index"])
        self.x = int(info["x"])
        self.y = int(info["y"])
        self.width = int(info["width"])
        self.height = int(info["height"])
        self.monitors = len(self.displays) or 1
        if self.width <= 0 or self.height <= 0:
            _user32.ReleaseDC(None, self._hdc_screen)
            raise RuntimeError("GDI reported an empty display")
        self._small: Optional[_Dib] = None
        self._small_size: Tuple[int, int] = (0, 0)
        self._full: Optional[_Dib] = None
        self._full_size: Tuple[int, int] = (0, 0)
        self._win_src: Optional[_Dib] = None
        self._win_src_size: Tuple[int, int] = (0, 0)
        self._win_out: Optional[_Dib] = None
        self._win_out_size: Tuple[int, int] = (0, 0)

    def current_display(self) -> dict:
        return dict(self._current)

    def select_display(self, display: int = 0) -> dict:
        """Switch the capture target to primary (0) or a 1-based display index."""
        info = resolve_display(display)
        self._current = dict(info)
        self.display = int(info["index"])
        new_size = (int(info["width"]), int(info["height"]))
        if (self.x, self.y, self.width, self.height) != (
            int(info["x"]), int(info["y"]), new_size[0], new_size[1]
        ):
            self.x, self.y = int(info["x"]), int(info["y"])
            self.width, self.height = new_size
            if self._full is not None and self._full_size != new_size:
                self._full.close()
                self._full = None
                self._full_size = (0, 0)
        return dict(info)

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _fit(src_w: int, src_h: int, dst_w: int, dst_h: int) -> Tuple[int, int, int, int]:
        """Letterbox rect (dx, dy, dw, dh) for src inside dst, preserving aspect."""
        scale = min(dst_w / src_w, dst_h / src_h)
        dw = max(1, int(round(src_w * scale)))
        dh = max(1, int(round(src_h * scale)))
        return (dst_w - dw) // 2, (dst_h - dh) // 2, dw, dh

    # -- grabs -------------------------------------------------------------

    def grab_small_rgb(self, w: int, h: int) -> bytes:
        """Letterbox the selected display into a w×h DIB; returns BGRA bytes (w*h*4)."""
        if self._small is None or self._small_size != (w, h):
            if self._small is not None:
                self._small.close()
            self._small = _Dib(w, h, self._hdc_screen)
            self._small_size = (w, h)
            _gdi32.SetStretchBltMode(self._small.hdc, COLORONCOLOR)
        dib = self._small
        dx, dy, dw, dh = self._fit(self.width, self.height, w, h)
        _gdi32.PatBlt(dib.hdc, 0, 0, w, h, BLACKNESS)
        ok = _gdi32.StretchBlt(
            dib.hdc, dx, dy, dw, dh,
            self._hdc_screen, self.x, self.y, self.width, self.height,
            SRCCOPY,
        )
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        return ctypes.string_at(dib.bits, w * h * 4)

    def grab_full_rgb(self) -> bytes:
        """BitBlt the selected display 1:1; returns BGRA bytes (width*height*4)."""
        if self._full is None or self._full_size != (self.width, self.height):
            if self._full is not None:
                self._full.close()
            self._full = _Dib(self.width, self.height, self._hdc_screen)
            self._full_size = (self.width, self.height)
        dib = self._full
        ok = _gdi32.BitBlt(
            dib.hdc, 0, 0, self.width, self.height,
            self._hdc_screen, self.x, self.y, SRCCOPY,
        )
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        return ctypes.string_at(dib.bits, self.width * self.height * 4)

    def grab_window_rgb(self, hwnd: int, w: int, h: int) -> bytes:
        """Capture one window off-screen and letterbox it into w×h; returns BGRA bytes.

        PrintWindow(PW_RENDERFULLCONTENT) first, falling back to BitBlt from
        GetWindowDC. A minimized window may still come back black.
        """
        hwnd = int(hwnd)
        if not hwnd:
            raise ValueError("empty window handle")
        rect = wintypes.RECT()
        if not _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            raise ctypes.WinError(ctypes.get_last_error())
        ww, wh = rect.right - rect.left, rect.bottom - rect.top
        if ww <= 0 or wh <= 0:
            raise RuntimeError("window has an empty size")
        if self._win_src is None or self._win_src_size != (ww, wh):
            if self._win_src is not None:
                self._win_src.close()
            self._win_src = _Dib(ww, wh, self._hdc_screen)
            self._win_src_size = (ww, wh)
        src = self._win_src
        ok = _user32.PrintWindow(hwnd, src.hdc, PW_RENDERFULLCONTENT)
        if not ok:
            hdc_win = _user32.GetWindowDC(hwnd)
            if not hdc_win:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                ok = _gdi32.BitBlt(src.hdc, 0, 0, ww, wh, hdc_win, 0, 0, SRCCOPY)
            finally:
                _user32.ReleaseDC(hwnd, hdc_win)
            if not ok:
                raise ctypes.WinError(ctypes.get_last_error())
        if self._win_out is None or self._win_out_size != (w, h):
            if self._win_out is not None:
                self._win_out.close()
            self._win_out = _Dib(w, h, self._hdc_screen)
            self._win_out_size = (w, h)
            _gdi32.SetStretchBltMode(self._win_out.hdc, COLORONCOLOR)
        out = self._win_out
        dx, dy, dw, dh = self._fit(ww, wh, w, h)
        _gdi32.PatBlt(out.hdc, 0, 0, w, h, BLACKNESS)
        ok = _gdi32.StretchBlt(out.hdc, dx, dy, dw, dh, src.hdc, 0, 0, ww, wh, SRCCOPY)
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        return ctypes.string_at(out.bits, w * h * 4)

    # -- lifecycle ---------------------------------------------------------

    def close(self) -> None:
        for attr in ("_small", "_full", "_win_src", "_win_out"):
            dib = getattr(self, attr, None)
            if dib is not None:
                dib.close()
                setattr(self, attr, None)
        self._small_size = self._full_size = self._win_src_size = self._win_out_size = (0, 0)
        hdc = getattr(self, "_hdc_screen", None)
        if hdc:
            try:
                _user32.ReleaseDC(None, hdc)
            except Exception:
                pass
            self._hdc_screen = None


def available() -> bool:
    return IS_WINDOWS
