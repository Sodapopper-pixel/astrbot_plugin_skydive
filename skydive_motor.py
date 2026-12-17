"""stormrider-mcp motor — app-agnostic mouse control at 60-240 Hz, no model in the loop.

    m = Motor(hz=120)
    m.move_to(x, y)                 # smooth minimum-jerk path, ~150-400 ms depending on distance
    m.click(x, y)                   # move + click
    m.drag((x0, y0), (x1, y1))      # press, smooth path, release
    m.path([(x, y), ...])           # follow a polyline with the button held (drawing, sliders, lasso)
    m.track(get_target, duration)   # follow a moving target: get_target() -> (x, y) or None, called every tick

Safety on every tick: if the real cursor is more than `takeover_px` away from where we put it (the user
grabbed the mouse) or Esc is held, the button is released and `Takeover` is raised. `guard` (optional
callable) is checked before any input; return a string to refuse (e.g. "target window not in front").

Screen coordinates are physical pixels (process is made per-monitor DPI aware on import).
"""

from __future__ import annotations

import ctypes
import math
import threading
import time
from ctypes import wintypes
from typing import Callable, Iterable, List, Optional, Sequence, Tuple

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    pass

user32 = ctypes.windll.user32
winmm = ctypes.windll.winmm

MOVE, LDOWN, LUP, RDOWN, RUP, ABSOLUTE, VIRTUALDESK = 0x0001, 0x0002, 0x0004, 0x0008, 0x0010, 0x8000, 0x4000


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("pad", ctypes.c_byte * 32)]
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


class Takeover(Exception):
    """The user moved the mouse / pressed Esc - all input stopped, button released."""


class Refused(Exception):
    """The guard refused to send input."""


Point = Tuple[float, float]


def cursor() -> Point:
    p = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(p))
    return float(p.x), float(p.y)


def min_jerk(t: float) -> float:
    return t * t * t * (10 - 15 * t + 6 * t * t)


class Motor:
    def __init__(self, hz: float = 120.0, takeover_px: float = 12.0, guard: Optional[Callable[[], Optional[str]]] = None):
        self.hz = hz
        self.dt = 1.0 / hz
        self.takeover_px = takeover_px
        self.guard = guard
        self.stats = {"ticks": 0, "late": 0, "max_gap_ms": 0.0}
        self._last: Optional[Point] = None
        self._down = 0
        self._next = 0.0
        self._prev_tick = None
        self._vx, self._vy = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
        self._vw, self._vh = user32.GetSystemMetrics(78), user32.GetSystemMetrics(79)

    # ---------------------------------------------------------------- low level
    def __enter__(self):
        winmm.timeBeginPeriod(1)
        return self

    def __exit__(self, *exc):
        self.release()
        winmm.timeEndPeriod(1)

    def _send(self, x: float, y: float, flags: int = 0) -> None:
        nx = int(round((x - self._vx) * 65535 / (self._vw - 1)))
        ny = int(round((y - self._vy) * 65535 / (self._vh - 1)))
        inp = INPUT(type=0)
        inp.mi = MOUSEINPUT(nx, ny, 0, MOVE | ABSOLUTE | VIRTUALDESK | flags, 0, 0)
        user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
        self._last = (x, y)

    def _check(self) -> None:
        if user32.GetAsyncKeyState(0x1B) & 0x8000:
            self.release()
            raise Takeover("Esc pressed")
        if self._last is not None:
            cx, cy = cursor()
            if math.hypot(cx - self._last[0], cy - self._last[1]) > self.takeover_px:
                self.release()
                raise Takeover(f"user moved the mouse ({cx:.0f},{cy:.0f} vs {self._last[0]:.0f},{self._last[1]:.0f})")

    def _guard(self) -> None:
        if self.guard:
            why = self.guard()
            if why:
                self.release()
                raise Refused(why)

    def _tick(self) -> None:
        """Wait for the next tick on a fixed clock (coarse sleep, fine spin)."""
        now = time.perf_counter()
        if self._next == 0.0 or now - self._next > 0.25:
            self._next = now
        while True:
            rem = self._next - time.perf_counter()
            if rem <= 0:
                break
            if rem > 0.002:
                time.sleep(rem - 0.0015)
        now = time.perf_counter()
        if now - self._next > self.dt * 0.5:
            self.stats["late"] += 1
        if self._prev_tick is not None:
            self.stats["max_gap_ms"] = max(self.stats["max_gap_ms"], (now - self._prev_tick) * 1000)
        self._prev_tick = now
        self._next = max(self._next + self.dt, now - self.dt)
        self.stats["ticks"] += 1

    def _begin(self) -> None:
        """New motion: restart the tick clock so pauses between motions don't count as jitter."""
        self._next = 0.0
        self._prev_tick = None

    def release(self) -> None:
        if self._down and self._last:
            self._send(*self._last, LUP if self._down == 1 else RUP)
        self._down = 0

    # ---------------------------------------------------------------- moves
    def move_to(self, x: float, y: float, duration: Optional[float] = None) -> None:
        self._guard()
        self._begin()
        start = cursor() if self._last is None else self._last
        if self._last is None:
            self._last = start
        dist = math.hypot(x - start[0], y - start[1])
        if duration is None:  # Fitts-like: 120 ms + distance term, capped
            duration = min(0.45, 0.12 + 0.00018 * dist)
        n = max(1, int(round(duration * self.hz)))
        for i in range(1, n + 1):
            self._tick()
            self._check()
            s = min_jerk(i / n)
            self._send(start[0] + (x - start[0]) * s, start[1] + (y - start[1]) * s)

    def click(self, x: float, y: float, button: str = "left", double: bool = False) -> None:
        self.move_to(x, y)
        self._check()
        self._guard()
        down, up = (LDOWN, LUP) if button == "left" else (RDOWN, RUP)
        for _ in range(2 if double else 1):
            self._send(x, y, down)
            time.sleep(0.02)
            self._send(x, y, up)
            time.sleep(0.04)

    def path(self, pts: Sequence[Point], speed: float = 1200.0, hold: bool = True) -> None:
        """Follow a polyline at `speed` px/s (button held if hold)."""
        if not pts:
            return
        self.move_to(*pts[0])
        if hold:
            self._send(*pts[0], LDOWN)
            self._down = 1
            time.sleep(0.03)
        step = speed / self.hz
        self._begin()
        try:
            for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
                n = max(1, int(math.hypot(x1 - x0, y1 - y0) / step))
                for i in range(1, n + 1):
                    self._tick()
                    self._check()
                    self._send(x0 + (x1 - x0) * i / n, y0 + (y1 - y0) * i / n)
        finally:
            if hold:
                time.sleep(0.03)
                self.release()

    def drag(self, a: Point, b: Point, speed: float = 900.0) -> None:
        self.path([a, b], speed=speed, hold=True)

    def track(self, get_target: Callable[[], Optional[Point]], duration: float, gain: float = 0.35) -> List[float]:
        """Follow a moving target for `duration` s. Returns per-tick distance to the target (px)."""
        self._guard()
        if self._last is None:
            self._last = cursor()
        errs = []
        self._begin()
        t_end = time.perf_counter() + duration
        while time.perf_counter() < t_end:
            self._tick()
            self._check()
            tgt = get_target()
            if tgt is None:
                continue
            x, y = self._last
            errs.append(math.hypot(tgt[0] - x, tgt[1] - y))
            self._send(x + (tgt[0] - x) * gain, y + (tgt[1] - y) * gain)
        return errs


# ---------------------------------------------------------------- motor in its own process
# Measured (bench/motor_jitter.py): in-process, a screen-grab thread holds the GIL for 30-90 ms and the
# 120 Hz clock stalls (24 % late ticks, gaps up to 99 ms; thread priority doesn't help). In its own process
# the motor keeps 8.33 ms ticks (max 8.35 ms) with the same grab load. So the hub should drive this.

def _boost() -> None:
    k32 = ctypes.windll.kernel32
    k32.SetPriorityClass(k32.GetCurrentProcess(), 0x00008000)  # ABOVE_NORMAL_PRIORITY_CLASS
    k32.SetThreadPriority(k32.GetCurrentThread(), 15)          # THREAD_PRIORITY_TIME_CRITICAL


def _worker(conn, target, hz, takeover_px, fg_hwnd) -> None:
    _boost()

    def guard():
        if fg_hwnd.value and user32.GetForegroundWindow() != fg_hwnd.value:
            return "target window not in front"
        return None

    def get_target():
        with target.get_lock():
            return (target[0], target[1]) if target[2] > 0 else None

    with Motor(hz=hz, takeover_px=takeover_px, guard=guard) as m:
        while True:
            msg = conn.recv()
            if msg is None:
                break
            op, args, kw = msg
            try:
                if op == "track":
                    out = m.track(get_target, *args, **kw)
                elif op == "stats":
                    out = dict(m.stats)
                else:
                    out = getattr(m, op)(*args, **kw)
                conn.send(("ok", out))
            except (Takeover, Refused) as e:
                m._last = None  # next command starts from the real cursor
                conn.send((type(e).__name__, str(e)))
            except Exception as e:  # pragma: no cover
                conn.send(("error", repr(e)))


class MotorProcess:
    """Same API as Motor (move_to/click/drag/path/track/stats), running in a boosted child process.

    guard: only `hwnd` (input allowed only while that window is in front) - set via .require_foreground(hwnd).
    track(): feed the moving target with .set_target(x, y) / .set_target(None) from any thread.
    """

    def __init__(self, hz: float = 120.0, takeover_px: float = 12.0):
        import multiprocessing as mp
        ctx = mp.get_context("spawn")
        self._target = ctx.Array("d", [0.0, 0.0, 0.0])
        self._fg = ctx.Value("q", 0)
        self._conn, child = ctx.Pipe()
        self._p = ctx.Process(target=_worker, args=(child, self._target, hz, takeover_px, self._fg), daemon=True)
        self._p.start()
        self._lock = threading.Lock()

    def require_foreground(self, hwnd: Optional[int]) -> None:
        self._fg.value = int(hwnd or 0)

    def set_target(self, p: Optional[Point]) -> None:
        with self._target.get_lock():
            if p is None:
                self._target[2] = 0.0
            else:
                self._target[0], self._target[1], self._target[2] = p[0], p[1], 1.0

    def _call(self, op, *args, **kw):
        with self._lock:
            self._conn.send((op, args, kw))
            status, out = self._conn.recv()
        if status == "Takeover":
            raise Takeover(out)
        if status == "Refused":
            raise Refused(out)
        if status != "ok":
            raise RuntimeError(out)
        return out

    def __getattr__(self, op):
        if op in ("move_to", "click", "drag", "path", "track", "stats", "release"):
            return lambda *a, **k: self._call(op, *a, **k)
        raise AttributeError(op)

    def close(self) -> None:
        try:
            self._conn.send(None)
            self._p.join(timeout=2)
        finally:
            if self._p.is_alive():
                self._p.kill()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
