"""Skydive 接管与急停。

不安装全局键盘/鼠标低层钩子。任务运行期间，TaskSupervisor 线程以 30ms 间隔轮询：

- 前台模式：光标偏离预期位置、前台窗口切换 → 任务暂停并交还控制权；
- 后台窗口模式：目标窗口被切到前台、或在目标窗口里移动鼠标 → 任务暂停；
  用户在别的窗口活动不会打断后台任务；
- 连按两次 Esc → 立即中止当前任务并拒绝新任务，直到 /skydive resume；
- /skydive stop 中止当前任务；/skydive resume 恢复被暂停的任务或解除急停。

状态：
  idle      没有任务
  running   任务运行中
  paused    被用户接管而暂停，等待 /skydive resume
  stopping  正在中止（/skydive stop 或 Esc 急停）
  stopped   已急停（保留，拒绝新任务直到 /skydive resume）
"""

from __future__ import annotations

import ctypes
import math
import sys
import threading
import time
from ctypes import wintypes
from typing import Any, Optional, Tuple

IS_WINDOWS = sys.platform == "win32"
VK_ESCAPE = 0x1B
DOUBLE_ESC_WINDOW_S = 0.5
# 动作结束后的静默期：这期间目标窗口被激活 / 光标基线变化都算插件自己造成的，不判接管。
POST_ACTION_QUIET_S = 1.5

if IS_WINDOWS:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    _user32.GetCursorPos.restype = wintypes.BOOL
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    _user32.GetAsyncKeyState.restype = ctypes.c_short


def _cursor() -> Optional[Tuple[float, float]]:
    if not IS_WINDOWS:
        return None
    try:
        p = wintypes.POINT()
        if not _user32.GetCursorPos(ctypes.byref(p)):
            return None
        return float(p.x), float(p.y)
    except Exception:
        return None


def _foreground() -> Optional[int]:
    if not IS_WINDOWS:
        return None
    try:
        return int(_user32.GetForegroundWindow())
    except Exception:
        return None


class TaskAborted(Exception):
    """当前任务被停止或急停。"""


class SafetyHub:
    """串行化任务并保存接管/暂停/急停状态，线程安全。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._state = "idle"
        self._reason = ""
        self._hold = False
        self._task_id = ""
        self._resume_gen = 0

    # -- 查询 ---------------------------------------------------------------

    def snapshot(self) -> Tuple[str, str]:
        with self._lock:
            return self._state, self._reason

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._state in ("running", "paused", "stopping")

    @property
    def resume_generation(self) -> int:
        with self._lock:
            return self._resume_gen

    # -- 任务生命周期 -------------------------------------------------------

    def _refusal_locked(self) -> Optional[str]:
        if self._hold:
            return f"Skydive 已急停（{self._reason}），发送 /skydive resume 解除后才能启动新任务。"
        if self._state != "idle":
            return "已有一个 Skydive 任务在运行或暂停中，请等它结束或发送 /skydive stop。"
        return None

    def start_refusal(self) -> Optional[str]:
        with self._lock:
            return self._refusal_locked()

    def begin_task(self, task_id: str = "") -> Optional[str]:
        with self._lock:
            refusal = self._refusal_locked()
            if refusal:
                return refusal
            self._state = "running"
            self._reason = ""
            self._task_id = task_id
            return None

    def end_task(self) -> None:
        with self._lock:
            self._task_id = ""
            if self._hold:
                self._state = "stopped"
            else:
                self._state = "idle"
                self._reason = ""

    # -- 状态迁移 -----------------------------------------------------------

    def pause(self, reason: str) -> bool:
        with self._lock:
            if self._state != "running":
                return False
            self._state = "paused"
            self._reason = reason
            return True

    def stop(self, reason: str = "用户发送 /skydive stop") -> None:
        with self._lock:
            if self._state in ("running", "paused"):
                self._state = "stopping"
                self._reason = reason
            elif self._state == "idle":
                self._reason = ""

    def estop(self, reason: str = "连按两次 Esc 触发急停") -> None:
        with self._lock:
            self._hold = True
            self._reason = reason
            if self._state in ("running", "paused"):
                self._state = "stopping"
            else:
                self._state = "stopped"

    def resume(self) -> str:
        with self._lock:
            was_hold = self._hold
            self._hold = False
            if self._state == "paused" and self._task_id:
                self._state = "running"
                self._reason = ""
                self._resume_gen += 1
                return "已恢复运行，任务继续。"
            if self._state == "stopping":
                return "已解除急停；当前任务正在中止，请稍后重新下达。"
            if self._state == "stopped":
                self._state = "idle"
                self._reason = ""
                return "已解除急停，当前空闲，可以重新下达任务。"
            if self._state == "running":
                return "任务正在运行，无需恢复。"
            self._reason = ""
            return "已解除急停，当前空闲。" if was_hold else "当前没有暂停或急停的任务。"

    def guard(self) -> Optional[str]:
        """Motor 每次发输入前调用；返回非空字符串即拒绝。"""
        with self._lock:
            if self._state == "running":
                return None
            if self._state == "paused":
                return self._reason or "已暂停，等待用户恢复"
            if self._state == "stopping":
                return self._reason or "任务正在停止"
            if self._state == "stopped":
                return self._reason or "已急停"
            return None


class TaskSupervisor:
    """任务期间的轮询监管线程。只在任务运行期间存在，不常驻。"""

    def __init__(
        self,
        hub: SafetyHub,
        motor: Any = None,
        *,
        background: bool = False,
        target_hwnd: int = 0,
        poll_interval: float = 0.03,
        takeover_px: float = 12.0,
    ) -> None:
        self.hub = hub
        self.motor = motor
        self.background = background
        self.poll_interval = poll_interval
        self.takeover_px = float(takeover_px)
        self._target_hwnd = int(target_hwnd or 0)
        self._lock = threading.Lock()
        self._quiet = False
        self._expected: Optional[Tuple[float, float]] = None
        self._fg: Optional[int] = None
        # 目标窗口在前台是不是插件自己的动作造成的（点标题栏按钮会让 Windows 激活窗口）。
        # 是的话，本次前台期间不再用「前台/光标」规则判接管，否则用户正常动鼠标就会误判。
        self._self_activated = False
        self._quiet_until = 0.0
        self._prev_state = "idle"
        self._esc_down = False
        self._last_esc = 0.0
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if not IS_WINDOWS:
            return
        self.sync()
        self._thread = threading.Thread(target=self._run, name="skydive-takeover", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        self._thread = None

    def set_target(self, hwnd: int) -> None:
        with self._lock:
            self._target_hwnd = int(hwnd or 0)

    def sync(self) -> None:
        """把当前光标位置和前台窗口记为基线（任务开始、恢复后、动作结束后调用）。"""
        cursor = _cursor()
        foreground = _foreground()
        with self._lock:
            self._expected = cursor
            self._fg = foreground
            self._self_activated = False
            self._quiet_until = 0.0

    def begin_action(self) -> None:
        """动作执行期间暂停轮询判定，避免把插件自己的移动/切窗当成用户接管。"""
        with self._lock:
            self._quiet = True

    def end_action(self) -> None:
        cursor = _cursor()
        foreground = _foreground()
        with self._lock:
            previous_fg = self._fg
            target = self._target_hwnd
            # 动作把目标窗口带到了前台：记下来，本轮前台期间不再判接管。
            self._self_activated = bool(target) and foreground == target and previous_fg != target
            self._quiet_until = time.monotonic() + POST_ACTION_QUIET_S
            self._quiet = False
            self._expected = cursor
            self._fg = foreground

    # -- 轮询线程 -----------------------------------------------------------

    def _poll_esc(self) -> None:
        down = bool(_user32.GetAsyncKeyState(VK_ESCAPE) & 0x8000)
        if down and not self._esc_down:
            now = time.monotonic()
            if now - self._last_esc <= DOUBLE_ESC_WINDOW_S:
                self._last_esc = 0.0
                self.hub.estop("连按两次 Esc 触发急停")
            else:
                self._last_esc = now
        self._esc_down = down

    def _run(self) -> None:
        while not self._stop_evt.wait(self.poll_interval):
            state, _ = self.hub.snapshot()
            self._poll_esc()
            if state == "running" and self._prev_state != "running":
                # 从暂停恢复后重新取基线，避免立即再次误判
                self.sync()
            self._prev_state = state
            if state != "running":
                continue

            with self._lock:
                if self._quiet:
                    continue
                background = self.background
                target = self._target_hwnd
                expected = self._expected
                baseline_fg = self._fg
                self_activated = self._self_activated
                quiet_until = self._quiet_until

            foreground = _foreground()
            if background:
                if not target:
                    continue
                if foreground != target:
                    # 目标窗口不在前台：用户切走了，之前「自己激活」的记录作废
                    with self._lock:
                        self._self_activated = False
                    continue
                # 目标窗口在前台。分清是插件自己的动作把它激活的，还是用户切过来的。
                if time.monotonic() < quiet_until:
                    if baseline_fg is not None and baseline_fg != target:
                        with self._lock:
                            self._self_activated = True
                    continue
                if self_activated:
                    # 前台是上一轮动作造成的：这期间用户的鼠标移动不算接管，
                    # 否则后台模式会在点了一次标题栏按钮后无限暂停等 /skydive resume。
                    continue
                if baseline_fg is not None and baseline_fg != target:
                    self.hub.pause("目标窗口被切到前台，已暂停（用户接管）")
                    continue
                cursor = _cursor()
                if expected is not None and cursor is not None:
                    dist = math.hypot(cursor[0] - expected[0], cursor[1] - expected[1])
                    if dist > self.takeover_px:
                        self.hub.pause("检测到你在目标窗口中移动鼠标，已暂停（用户接管）")
                continue

            if baseline_fg is not None and foreground is not None and foreground != baseline_fg:
                self.hub.pause("检测到前台窗口切换，已暂停（用户接管）")
                continue
            cursor = _cursor()
            if expected is not None and cursor is not None:
                dist = math.hypot(cursor[0] - expected[0], cursor[1] - expected[1])
                if dist > self.takeover_px:
                    self.hub.pause("检测到鼠标被移动，已暂停（用户接管）")
