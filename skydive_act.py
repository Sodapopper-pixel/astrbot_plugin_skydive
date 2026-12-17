"""Skydive 动作执行层：UIA 模式优先，合成输入兜底。

设计原则（沿用 stormrider-mcp 的结论）：
1. 能走 UIA 模式（Invoke / Toggle / Select / SetValue / Expand / Scroll）就不动鼠标——
   后台可用、不抢焦点、不受遮挡影响。
2. 只有 UIA 模式不可用时才退回 SendInput 合成点击。
3. 键盘输入统一走 KEYEVENTF_UNICODE，绕开 IME 状态，中文/特殊字符都能打。
4. 暂停/急停由上层 safety hub 监管；本层只负责执行动作并返回逐项结果。

代码来源：stormrider-mcp（MIT）@ b5f8444b699cc6e7590d8e1f6eeb9ee6b386eea6，
按 AstrBot 插件形态做了适配。
"""

from __future__ import annotations

import ctypes
import time
from typing import Any, Dict, Optional, Tuple

import skydive_tree as tree

# --- SendInput 常量 ---------------------------------------------------------
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
MOUSEEVENTF_WHEEL = 0x0800

user32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None

# 虚拟键码
VK: Dict[str, int] = {
    "enter": 0x0D, "return": 0x0D,
    "tab": 0x09,
    "esc": 0x1B, "escape": 0x1B,
    "backspace": 0x08,
    "delete": 0x2E,
    "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pagedown": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "space": 0x20,
    "ctrl": 0x11, "control": 0x11,
    "shift": 0x10,
    "alt": 0x12,
    "win": 0x5B,
}


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class _INPUT_KB(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("ki", _KEYBDINPUT), ("pad", ctypes.c_byte * 32)]

    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.c_uint32), ("u", _U)]


def available() -> bool:
    return user32 is not None


def _send_kb(vk: int, scan: int, flags: int) -> None:
    inp = _INPUT_KB()
    inp.type = INPUT_KEYBOARD
    inp.ki = _KEYBDINPUT(vk, scan, flags, 0, 0)
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT_KB))


def type_text(text: str, delay: float = 0.004) -> int:
    """用 SendInput 逐字符输入 Unicode 文本，返回输入的字符数。

    走 KEYEVENTF_UNICODE 而不是按键码，所以不受当前 IME 状态影响，
    中文、emoji、全角符号都能直接打进去。
    """
    if not text:
        return 0
    for ch in text:
        code = ord(ch)
        if code > 0xFFFF:
            # BMP 之外的字符（罕见）拆成代理对
            code -= 0x10000
            for unit in (0xD800 + (code >> 10), 0xDC00 + (code & 0x3FF)):
                _send_kb(0, unit, KEYEVENTF_UNICODE)
                if delay:
                    time.sleep(delay)
                _send_kb(0, unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)
                if delay:
                    time.sleep(delay)
            continue
        _send_kb(0, code, KEYEVENTF_UNICODE)
        if delay:
            time.sleep(delay)
        _send_kb(0, code, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)
        if delay:
            time.sleep(delay)
    return len(text)


def press_key(name: str, times: int = 1) -> bool:
    """按下单个键（enter / tab / esc / backspace / up …），支持重复次数。"""
    vk = VK.get(str(name).strip().lower())
    if vk is None:
        return False
    for _ in range(max(1, int(times))):
        _send_kb(vk, 0, 0)
        time.sleep(0.02)
        _send_kb(vk, 0, KEYEVENTF_KEYUP)
        time.sleep(0.03)
    return True


def press_combo(spec: str) -> bool:
    """组合键，写法 "ctrl+c" / "ctrl+shift+esc"。修饰键先按下、主键最后。"""
    parts = [p.strip().lower() for p in str(spec).split("+") if p.strip()]
    if not parts:
        return False
    main = parts[-1]
    if main not in VK:
        return False
    mods = [VK[p] for p in parts[:-1] if p in VK]
    for vk in mods:
        _send_kb(vk, 0, 0)
        time.sleep(0.01)
    _send_kb(VK[main], 0, 0)
    time.sleep(0.02)
    _send_kb(VK[main], 0, KEYEVENTF_KEYUP)
    for vk in reversed(mods):
        _send_kb(vk, 0, KEYEVENTF_KEYUP)
    return True


def scroll(dy: int, dx: int = 0) -> None:
    """滚轮滚动。dy 正数向上，负数向下（Windows 单位：120 = 一格）。"""
    user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, int(dy), 0)
    if dx:
        user32.mouse_event(0x0840, 0, 0, int(dx), 0)  # MOUSEEVENTF_HWHEEL


# --- UIA 模式 ---------------------------------------------------------------

# IUIAutomationElement pattern ids (uiautomation.PatternId)
_PATTERN_IDS: Dict[str, int] = {
    "InvokePattern": 10000,
    "ValuePattern": 10002,
    "ScrollPattern": 10004,
    "ExpandCollapsePattern": 10005,
    "SelectionItemPattern": 10010,
    "TogglePattern": 10015,
}
# ScrollAmount: LargeDecrement / SmallDecrement / NoAmount / LargeIncrement / SmallIncrement
_SCROLL_LARGE_DECREMENT = 0
_SCROLL_SMALL_DECREMENT = 1
_SCROLL_NO_AMOUNT = 2
_SCROLL_LARGE_INCREMENT = 3
_SCROLL_SMALL_INCREMENT = 4


def _pattern_object(ctrl: Any, pattern: str) -> Optional[Any]:
    """Return the UIA pattern object, or None when the control lacks it."""
    pid = _PATTERN_IDS.get(pattern)
    if pid is not None:
        getter = getattr(ctrl, "GetPattern", None)
        if getter is not None:
            try:
                pat = getter(pid)
                if pat is not None:
                    return pat
            except Exception:
                pass
    # Some control subclasses expose a typed getter (GetValuePattern, …);
    # base Control only has GetPattern, so this is a best-effort fallback.
    getter = getattr(ctrl, "Get" + pattern, None)
    if getter is None:
        return None
    try:
        return getter()
    except Exception:
        return None


def _try_pattern(ctrl: Any, pattern: str, method: str, *args) -> bool:
    """尝试调用 UIA 模式；控件不支持该模式或调用报告失败时返回 False。"""
    pat = _pattern_object(ctrl, pattern)
    if pat is None:
        return False
    try:
        result = getattr(pat, method)(*args)
    except Exception:
        return False
    if result is None:
        return True
    return bool(result)


def set_value(rec: Dict[str, Any], text: str) -> Tuple[bool, str]:
    """优先用 ValuePattern.SetValue 写文本，失败返回 False 让上层走键盘输入。"""
    return tree.uia_run(_set_value_impl, rec, text)


def _set_value_impl(rec: Dict[str, Any], text: str) -> Tuple[bool, str]:
    ctrl = rec.get("ctrl")
    if ctrl is None:
        return False, "no element"
    problem, _ = tree._check_current_impl(rec)
    if problem:
        return False, problem
    if _try_pattern(ctrl, "ValuePattern", "SetValue", text):
        return True, "uia:setvalue"
    return False, "value pattern unavailable"


def _uia_click_impl(rec: Dict[str, Any]) -> Tuple[bool, str]:
    """只用 UIA 模式点击；不做鼠标回退（回退留在调用线程）。"""
    ctrl = rec.get("ctrl")
    if ctrl is None:
        return False, "no element"
    problem, _ = tree._check_current_impl(rec)
    if problem:
        return False, problem
    for pattern, method in (
        ("InvokePattern", "Invoke"),
        ("TogglePattern", "Toggle"),
        ("SelectionItemPattern", "Select"),
        ("ExpandCollapsePattern", "Expand"),
    ):
        if _try_pattern(ctrl, pattern, method):
            return True, f"uia:{method.lower()}"
    return False, "no uia pattern"


def click_element(rec: Dict[str, Any], motor: Optional[Any] = None) -> Tuple[bool, str]:
    """点击元素：UIA 模式优先（在专用 UIA 线程），都不行才用鼠标点 bbox 中心。"""
    ok, detail = tree.uia_run(_uia_click_impl, rec)
    if ok:
        return True, detail

    problem, bbox = tree.uia_run(tree._check_current_impl, rec)
    if problem:
        return False, problem
    if motor is None or bbox is None:
        return False, "no uia pattern and no motor fallback"

    x = bbox[0] + bbox[2] // 2
    y = bbox[1] + bbox[3] // 2
    motor.click(x, y)
    return True, f"mouse@{x},{y}"


def scroll_element(rec: Dict[str, Any], amount: int, horizontal: int = 0) -> Tuple[bool, str]:
    """在元素上用 UIA ScrollPattern 滚动（专用 UIA 线程）。amount 以「格」为单位。"""
    return tree.uia_run(_scroll_element_impl, rec, amount, horizontal)


def _scroll_element_impl(rec: Dict[str, Any], amount: int, horizontal: int = 0) -> Tuple[bool, str]:
    ctrl = rec.get("ctrl")
    if ctrl is None:
        return False, "no element"
    problem, _ = tree._check_current_impl(rec)
    if problem:
        return False, problem
    pat = _pattern_object(ctrl, "ScrollPattern")
    if pat is None:
        return False, "scroll pattern unavailable"
    dy = int(amount or 0)
    dx = int(horizontal or 0)
    if not dy and not dx:
        return True, "uia:scroll"
    v_amt = _SCROLL_SMALL_INCREMENT if dy > 0 else _SCROLL_SMALL_DECREMENT
    h_amt = _SCROLL_SMALL_INCREMENT if dx > 0 else _SCROLL_SMALL_DECREMENT
    # One call per unit ("格"), capped so a bad model value cannot spin forever.
    calls = [(_SCROLL_NO_AMOUNT, v_amt)] * min(abs(dy), 20)
    calls += [(h_amt, _SCROLL_NO_AMOUNT)] * min(abs(dx), 20)
    for h, v in calls:
        try:
            ok = pat.Scroll(h, v, 0.05)
        except Exception as exc:
            return False, f"scroll failed: {exc!r}"
        if not ok:
            return False, "uia scroll reported failure"
    return True, "uia:scroll"


def click_point(motor: Any, x: int, y: int, double: bool = False) -> Tuple[bool, str]:
    motor.click(int(x), int(y), double=double)
    return True, f"mouse@{int(x)},{int(y)}"


def focus_element(rec: Dict[str, Any]) -> Tuple[bool, str]:
    """把焦点设到元素上（UIA SetFocus，专用 UIA 线程），键盘输入前常用。"""
    return tree.uia_run(_focus_element_impl, rec)


def _focus_element_impl(rec: Dict[str, Any]) -> Tuple[bool, str]:
    ctrl = rec.get("ctrl")
    if ctrl is None:
        return False, "no element"
    try:
        ctrl.SetFocus()
        return True, "uia:setfocus"
    except Exception:
        return False, "setfocus failed"