"""stormrider-mcp tree — compact UI Automation dump (visible elements, stable ids).

Uses the ``uiautomation`` package (comtypes based). Returns a small JSON-ready
tree for the given window:

    {"ok": true, "window": {"title": "...", "hwnd": 123},
     "count": 42, "elapsed_ms": 85, "truncated": false,
     "nodes": [{"id": "e3", "role": "Button", "name": "Senden", "value": "",
                "bbox": [x, y, w, h], "enabled": true, "focused": false}, ...],
     "password_rects": [[x, y, w, h], ...]}

The hub keeps the COM control objects behind the ids so reflex_act(id=...)
can use UIA patterns (Invoke / Value.SetValue / Toggle / SelectionItem)
before falling back to synthetic clicks at the bbox centre.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

_SKIP_IF_NAMELESS = {"Pane", "Group", "Custom", "Unknown", "Image", "Thumb"}

# --- 专用 UIA 线程 -----------------------------------------------------------
#
# comtypes 只在线程**首次导入**时自动 CoInitialize；插件在 AstrBot 主线程里先
# import 过 uiautomation（on_astrbot_loaded 的自检），之后 asyncio.to_thread 的
# 工作线程就不会再自动初始化 COM，UIA 会以「尚未调用 CoInitialize」(OSError 22)
# 失败。另外 uiautomation 不允许跨线程复用 Control/Pattern：observe 产出的控件对象
# 必须由同一个线程使用。所以这里固定用单线程跑全部 UIA 调用，一劳永逸。

_uia_executor: Optional[ThreadPoolExecutor] = None
_uia_executor_lock = threading.Lock()
_com_ready = threading.local()


def _init_com_in_thread() -> None:
    if getattr(_com_ready, "done", False):
        return
    try:
        import comtypes

        comtypes.CoInitializeEx()
    except Exception:
        pass
    _com_ready.done = True


def uia_run(fn, *args, **kwargs):
    """在专用单线程里执行 UIA 调用并阻塞等待结果；不要在 UIA 线程内递归调用。"""
    global _uia_executor
    if _uia_executor is None:
        with _uia_executor_lock:
            if _uia_executor is None:
                _uia_executor = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="skydive-uia"
                )

    def _runner():
        _init_com_in_thread()
        return fn(*args, **kwargs)

    return _uia_executor.submit(_runner).result()


def available() -> bool:
    try:
        import uiautomation  # noqa: F401
        return True
    except Exception:
        return False


def _set_thread_dpi_aware() -> None:
    """Make this thread DPI-aware so bboxes use physical virtual-desktop pixels."""
    try:
        import ctypes
        from ctypes import wintypes

        fn = ctypes.windll.user32.SetThreadDpiAwarenessContext
        fn.argtypes = [wintypes.HANDLE]
        fn.restype = wintypes.HANDLE
        fn(wintypes.HANDLE(-4))  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
    except Exception:
        pass


def _role(ctrl) -> str:
    try:
        r = ctrl.ControlTypeName or ""
        if r.endswith("Control"):
            r = r[: -len("Control")]
        return r or "Unknown"
    except Exception:
        return "Unknown"


def _bbox(ctrl):
    try:
        r = ctrl.BoundingRectangle
        x, y = int(r.left), int(r.top)
        w, h = int(r.right) - x, int(r.bottom) - y
        if w <= 0 or h <= 0:
            return None
        return [x, y, w, h]
    except Exception:
        return None


def _resolve_window(window: Any):
    """Return (root_control, hwnd, title) for 'foreground' or an hwnd."""
    import ctypes

    import uiautomation as auto

    if window in (None, "foreground"):
        try:
            hwnd = int(ctypes.windll.user32.GetForegroundWindow())
        except Exception:
            hwnd = 0
        if not hwnd:
            return None, None, ""
        root = auto.ControlFromHandle(hwnd)
        if root is None:
            return None, hwnd, ""
        try:
            title = (root.Name or "").strip()
        except Exception:
            title = ""
        return root, hwnd, title

    try:
        hwnd = int(str(window), 0)
    except Exception:
        hwnd = None
    if hwnd is None:
        # title substring, e.g. "Paint" / "*Paint*" -> first visible top-level window whose name contains it
        needle = str(window).strip().strip("*").lower()
        try:
            import ctypes
            from ctypes import wintypes

            found = []
            u32 = ctypes.windll.user32

            @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
            def _cb(h, _lp):
                if not u32.IsWindowVisible(h) or u32.IsIconic(h):
                    return True
                cloaked = ctypes.c_int(0)  # hidden UWP / other-desktop windows report visible but are cloaked
                ctypes.windll.dwmapi.DwmGetWindowAttribute(h, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
                if cloaked.value:
                    return True
                buf = ctypes.create_unicode_buffer(512)
                u32.GetWindowTextW(h, buf, 512)
                t = buf.value.lower()
                if needle and needle in t:
                    # rank: exact title > title ends with " - needle" (app suffix) > other; z-order breaks ties
                    rank = 0 if t == needle else 1 if t.endswith("- " + needle) else 2
                    found.append((rank, len(found), int(h), buf.value))
                return True

            u32.EnumWindows(_cb, 0)  # top-most first, so len(found) keeps z-order
            if found:
                hwnd = min(found)[2]
            else:
                return None, None, ""
        except Exception:
            return None, None, ""
    root = auto.ControlFromHandle(hwnd)
    if root is None:
        return None, hwnd, ""
    try:
        title = (root.Name or "").strip()
    except Exception:
        title = ""
    return root, hwnd, title


def dump(window: Any = "foreground", max_depth: int = 6, max_nodes: int = 200,
         include_values: bool = True, id_start: int = 1,
         display_rect: Optional[List[int]] = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """在专用 UIA 线程里执行 dump（见 uia_run 的说明）。"""
    return uia_run(
        _dump_impl, window, max_depth, max_nodes, include_values, id_start, display_rect
    )


def _dump_impl(window: Any = "foreground", max_depth: int = 6, max_nodes: int = 200,
               include_values: bool = True, id_start: int = 1,
               display_rect: Optional[List[int]] = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Return (public_result, records) where records maps id -> {"ctrl", "node"}. Ids are e<id_start>, e<id_start+1>,
    ...: the hub numbers dumps on, so an id from an older dump never silently names a different element.
    display_rect=[x,y,w,h] keeps only controls whose bbox centre falls on that display."""
    t0 = time.perf_counter()
    if not available():
        return {"ok": False, "error": "uiautomation not installed", "nodes": [], "password_rects": []}, {}
    import uiautomation as auto

    _set_thread_dpi_aware()
    try:
        root, hwnd, title = _resolve_window(window)
    except Exception as exc:
        return {"ok": False, "error": f"window resolve failed: {exc!r}", "nodes": [], "password_rects": []}, {}
    if root is None:
        return {"ok": False, "error": "no window found", "nodes": [], "password_rects": []}, {}

    max_depth = max(1, min(int(max_depth), 20))
    max_nodes = max(10, min(int(max_nodes), 1000))

    nodes: List[Dict[str, Any]] = []
    records: Dict[str, Any] = {}
    password_rects: List[List[int]] = []
    truncated = False
    queue: deque = deque([(root, 0)])
    seen_handles = set()

    while queue:
        ctrl, depth = queue.popleft()
        if depth > 0 and len(nodes) >= max_nodes:
            truncated = True
            break
        if depth > 0:
            try:
                offscreen = bool(ctrl.IsOffscreen)
            except Exception:
                offscreen = False
            if not offscreen:
                role = _role(ctrl)
                name = ""
                try:
                    name = (ctrl.Name or "").strip()
                except Exception:
                    pass
                name = name[:120]
                bbox = _bbox(ctrl)
                add = bool(bbox) and not (role in _SKIP_IF_NAMELESS and not name)
                if add and display_rect:
                    try:
                        dx, dy, dw, dh = (int(v) for v in display_rect[:4])
                        cx = bbox[0] + bbox[2] / 2.0
                        cy = bbox[1] + bbox[3] / 2.0
                        add = dx <= cx < dx + dw and dy <= cy < dy + dh
                    except Exception:
                        pass
                if add:
                    is_pwd = False
                    if role in ("Edit", "Document"):
                        try:
                            is_pwd = bool(ctrl.IsPassword())
                        except Exception:
                            is_pwd = False
                    value = ""
                    if include_values and role in ("Edit", "Document", "ComboBox", "Spinner", "Slider"):
                        try:
                            v = ctrl.GetValuePattern().Value
                            if v:
                                value = "••••••" if is_pwd else str(v).strip()[:160]
                        except Exception:
                            pass
                    enabled = True
                    focused = False
                    try:
                        enabled = bool(ctrl.IsEnabled)
                    except Exception:
                        pass
                    try:
                        focused = bool(ctrl.HasKeyboardFocus())
                    except Exception:
                        pass
                    nid = f"e{id_start + len(nodes)}"
                    node: Dict[str, Any] = {
                        "id": nid, "role": role, "name": name, "bbox": bbox,
                        "enabled": enabled, "focused": focused,
                    }
                    if value:
                        node["value"] = value
                    nodes.append(node)
                    records[nid] = {"ctrl": ctrl, "node": node, "is_password": is_pwd}
                    if is_pwd and bbox:
                        password_rects.append(bbox)
        if depth < max_depth:
            try:
                kids = ctrl.GetChildren()
            except Exception:
                kids = []
            for k in kids:
                queue.append((k, depth + 1))

    elapsed = round((time.perf_counter() - t0) * 1000.0, 1)
    result = {
        "ok": True,
        "window": {"title": title[:120], "hwnd": hwnd},
        "count": len(nodes),
        "truncated": truncated,
        "elapsed_ms": elapsed,
        "nodes": nodes,
        "password_rects": password_rects,
    }
    return result, records


def check_current(rec: Dict[str, Any]) -> Tuple[Optional[str], Optional[List[int]]]:
    """在专用 UIA 线程里复检元素（见 uia_run 的说明）。"""
    return uia_run(_check_current_impl, rec)


def _check_current_impl(rec: Dict[str, Any]) -> Tuple[Optional[str], Optional[List[int]]]:
    """Re-read an element right before acting on it. Returns (problem, bbox_now): problem is None when it is still
    the same element (same role and name, on screen); bbox_now is where it is now (it may have moved/scrolled)."""
    ctrl, node = rec.get("ctrl"), rec.get("node") or {}
    if ctrl is None:
        return "no element", None
    try:
        exists = bool(ctrl.Exists(0, 0))
    except Exception:
        exists = False
    if not exists:
        return "the element is gone (the window changed)", None
    try:
        name = (ctrl.Name or "").strip()[:120]
    except Exception:
        return "the element is gone (the window changed)", None
    role = _role(ctrl)
    if role != node.get("role") or name != node.get("name", ""):
        return f"the element changed: was {node.get('role')} {node.get('name')!r}, now {role} {name!r}", None
    try:
        if bool(ctrl.IsOffscreen):
            return "the element is no longer visible", None
    except Exception:
        pass
    bbox = _bbox(ctrl)
    if bbox is None:
        return "the element is no longer visible", None
    return None, bbox
