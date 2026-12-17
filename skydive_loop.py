"""Skydive 代理循环：看屏 → GUI 代理模型决策 → 执行 → 再看，直到完成或超步。

这是「GUI 代理模式」的内核：插件自己配 GUI 代理模型，bot 只下达一句命令，
剩下的循环、截图、控件树、动作执行、结果汇报都在插件内部完成。

对外只暴露一个入口：
    await SkydiveLoop(...).run("打开计算器算 3*4")

设计要点：
- 每次截图只抓选中的一块显示屏（不合并虚拟桌面），缩放到 1280x720 再给模型。
- 模型对话使用完整上下文（不做摘要）：所有历史观察、助手原始输出、执行结果
  都保留；超过上下文窗口时从最旧的观察轮次开始丢弃作为兜底。
- 截图消息数量有上限（max_image_messages，默认 12），超过上限的最旧图片会被
  替换成文本占位符。
- 模型输出非法 JSON 时，把坏原文作为助手消息、再追加带坏原文的警告让模型重试，
  最多 3 次；第 3 次仍非法则抛 ModelOutputError。
- 控件树（UIA）当文本喂给模型，模型优先用 e<id> 而不是坐标。
- 每步之间做「变化门控」：连续两帧无变化才继续，避免 UI 还没画完就行动作。
- 任务期间由 TaskSupervisor 轮询监管：用户动鼠标/切窗口 → 暂停；连按 Esc → 急停。
- 后台窗口模式只走 UIA 动作（click/type/scroll），用 PrintWindow 抓目标窗口，不碰全局键鼠。
- 所有 Win32 调用都在线程池里跑，不阻塞 AstrBot 的事件循环。
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import os
import time
from typing import Any, Callable, Dict, Optional

import skydive_act as act
import skydive_capture as capture
import skydive_safety as safety
import skydive_tree as tree

try:
    from PIL import Image
except Exception:  # pragma: no cover
    Image = None

FRAME_W, FRAME_H = 1280, 720
MAX_IMAGE_MESSAGES_DEFAULT = 12
OBS_PREFIX = "# 屏幕观察"
IMAGE_PLACEHOLDER = "[较早截图已省略]"
CONTEXT_OVERFLOW_MARKERS = (
    "maximum context length",
    "context length",
    "context_length_exceeded",
    "context window",
    "context_window",
    "prompt is too long",
    "input is too long",
    "request too large",
    "too many tokens",
    "tokens exceed",
    "reduce the length of the messages",
)

SYSTEM_PROMPT = """你是 Windows 桌面 GUI 操作代理。你会看到当前屏幕截图和（如果可用）UIA 控件树。

控件树每行格式：id  role  "name"  [x,y,w,h]
- id 形如 e3，可直接用于 click / type
- 优先用 id 操作；控件树为空或 id 找不到时才用坐标
- 同一 id 在每一步都会重新编号，不要跨步复用
- 截图只包含当前选中的一块显示屏；坐标 x/y 使用全局虚拟桌面物理坐标（控件树 bbox 就是该坐标），不要直接把缩放后截图里的像素当坐标

每一步可以连续输出多个动作（通常 1 到 3 个），每行一个 JSON 对象。不要 markdown 代码块，不要用数组包裹，不要多余解释。
这批动作我会连续执行，执行完再重新看屏；所以只写「不需要看新屏幕就能接着做」的动作。

{"thought": "简短中文推理", "action": "click", "target": "e3"}
{"thought": "...", "action": "type", "target": "e5", "text": "要输入的内容"}
{"thought": "...", "action": "press", "keys": "enter"}
{"thought": "...", "action": "scroll", "target": "e7", "amount": -3}
{"thought": "...", "action": "wait", "seconds": 2}
{"thought": "...", "action": "display", "display": 2}
{"thought": "任务已完成，说明做了什么", "action": "done"}
{"thought": "无法完成，说明原因", "action": "fail"}

action 取值：
- click   target=控件 id（优先）或 x/y 坐标
- type    target=控件 id 或 x/y 坐标，text=要输入的文本
- press   keys=enter / tab / esc / ctrl+c / up …
- scroll  target=可滚动控件 id，amount 正数向上、负数向下，单位「格」
- wait    等 UI 变化，seconds 秒
- display 切换选中的显示屏（1..N，0=主屏）；切换后本批剩余动作作废，下一轮重新看屏
- done    任务完成
- fail    任务无法完成

规则：
1. 动作按行连续输出，执行完这一批后我会重新看屏。
2. 需要输入文本时，先 click 输入框再 type，或直接 type 到目标控件。
3. 不确定时用 wait，不要乱点。
4. 连续两步动作完全相同时，说明卡住了，换策略或直接 fail。
5. 完整对话历史里有之前的动作和执行结果，参考它们保持连贯：不要重复已经成功过的同一步骤，也不要反复尝试已经失败的动作。
"""

BACKGROUND_SYSTEM_SUFFIX = """

# 后台窗口模式
你正在操作一个不切到前台的窗口，截屏从该窗口单独抓取。
- 只能使用控件树里的 e<id>：click 用 target；type 用 target + text（需要 UIA ValuePattern）；scroll 用 target + amount（需要 UIA ScrollPattern）。
- 禁止 x/y 坐标点击、禁止 press、禁止不带 target 的 type 或 scroll、禁止 display 切换；控件不支持所需模式时换个控件，或直接 fail。
- 动作失败不会回退到鼠标或键盘输入。
"""


class ModelOutputError(Exception):
    """模型连续 3 次输出非法 JSON 后抛出。"""


class _StreamActionParser:
    """从流式增量文本里增量切出完整的 JSON 对象。

    模型被要求「每行一个 JSON 对象」，但流式分片不保证按行到达，所以按花括号配平
    来切，而不是按换行。字符串内部的 { } 不算，转义引号也不算 —— 否则含文本的
    type 动作会被切坏。

    产出是「这一段新闭合的对象」，已经吐过的不会重复吐。
    """

    def __init__(self) -> None:
        self._buf = ""

    def feed(self, chunk: str) -> list[str]:
        self._buf += chunk
        out: list[str] = []
        rest = self._buf
        while True:
            start = rest.find("{")
            if start < 0:
                rest = ""
                break
            depth = 0
            in_str = False
            esc = False
            closed = -1
            for i in range(start, len(rest)):
                ch = rest[i]
                if in_str:
                    if esc:
                        esc = False
                    elif ch == "\\":
                        esc = True
                    elif ch == '"':
                        in_str = False
                    continue
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        closed = i
                        break
            if closed < 0:
                rest = rest[start:]
                break
            out.append(rest[start : closed + 1])
            rest = rest[closed + 1 :]
        self._buf = rest
        return out

    def flush(self) -> str:
        """Return and clear any unclosed trailing buffer."""
        rest = self._buf
        self._buf = ""
        return rest


class SkydiveLoop:
    """一次任务一份实例；run() 跑完即结束。"""

    def __init__(
        self,
        provider: Any,
        artifacts_dir: str,
        *,
        max_steps: int = 0,
        step_timeout: float = 90.0,
        max_batch: int = 0,
        max_image_messages: int = MAX_IMAGE_MESSAGES_DEFAULT,
        window: Any = "foreground",
        display: int = 0,
        motor: Optional[Any] = None,
        safety_hub: Optional[safety.SafetyHub] = None,
        confirm: Optional[Callable[[str], Any]] = None,
        on_step: Optional[Callable[[int, Dict[str, Any]], Any]] = None,
    ) -> None:
        self.provider = provider
        self.artifacts_dir = artifacts_dir
        steps = int(max_steps or 0)
        self.max_steps: Optional[int] = steps if steps > 0 else None  # None = 不限步数
        self.step_timeout = float(step_timeout or 90.0)
        self.max_batch = int(max_batch or 0)  # 0 = 不限批量
        self.max_image_messages = max(
            1, int(max_image_messages or MAX_IMAGE_MESSAGES_DEFAULT)
        )
        self.window = window
        self.background = str(window or "").strip().lower() not in ("", "foreground")
        self.display = int(display or 0)
        self.motor = motor
        self.confirm = confirm
        self.on_step = on_step
        self._hub = safety_hub if safety_hub is not None else safety.SafetyHub()
        self._supervisor: Optional[safety.TaskSupervisor] = None

        self._cap: Optional[capture.GdiCapturer] = None
        self._step = 0
        self._target_hwnd = 0
        self._records: Dict[str, Any] = {}
        self._history: list[Dict[str, Any]] = []  # 步骤记录（只用于结果 JSON，不再喂模型）
        self._messages: list[Dict[str, Any]] = []  # 完整模型对话上下文

    # -- 生命周期 ---------------------------------------------------------

    async def run(self, instruction: str) -> Dict[str, Any]:
        os.makedirs(self.artifacts_dir, exist_ok=True)
        await asyncio.to_thread(self._init_capture)
        supervisor: Optional[safety.TaskSupervisor] = None
        begun = False
        try:
            refusal = self._hub.begin_task(self.artifacts_dir)
            if refusal:
                return self._result("fail", refusal)
            begun = True
            supervisor = safety.TaskSupervisor(
                self._hub,
                self.motor,
                background=self.background,
            )
            self._supervisor = supervisor
            await asyncio.to_thread(supervisor.start)
            try:
                return await self._loop(instruction)
            except safety.TaskAborted as exc:
                return self._result("aborted", str(exc))
        finally:
            if supervisor is not None:
                await asyncio.to_thread(supervisor.stop)
                self._supervisor = None
            if begun:
                self._hub.end_task()
            await asyncio.to_thread(self._close_capture)

    def _init_capture(self) -> None:
        capture.set_thread_dpi_aware()
        self._cap = capture.GdiCapturer(self.display)
        self.display = self._cap.display

    def _close_capture(self) -> None:
        if self._cap is not None:
            try:
                self._cap.close()
            finally:
                self._cap = None

    # -- 接管检查 ---------------------------------------------------------

    async def _checkpoint(self) -> None:
        """暂停/急停检查点：paused 时等恢复，stopping/stopped 时抛 TaskAborted。"""
        hub = self._hub
        while True:
            state, reason = hub.snapshot()
            if state == "paused":
                if self.motor is not None:
                    try:
                        await asyncio.to_thread(self.motor.release)
                    except Exception:  # noqa: BLE001
                        pass
                await asyncio.sleep(0.15)
                continue
            if state in ("stopping", "stopped"):
                raise safety.TaskAborted(reason or "任务已停止")
            return

    def _generation(self) -> int:
        return self._hub.resume_generation

    # -- 主循环 -----------------------------------------------------------

    def _discard_from(self, message: Dict[str, Any]) -> None:
        """Drop messages from ``message`` (identity) onward, e.g. after takeover."""
        for index, item in enumerate(self._messages):
            if item is message:
                del self._messages[index:]
                return

    async def _loop(self, instruction: str) -> Dict[str, Any]:
        step = 0
        pending_lines: list[str] = []
        while self.max_steps is None or step < self.max_steps:
            await self._checkpoint()
            generation = self._generation()
            next_step = step + 1
            self._step = next_step
            frame_path, tree_text, image_data = await asyncio.to_thread(self._observe)
            await self._checkpoint()
            if self._generation() != generation:
                self._step = step
                continue  # 看屏期间被接管后恢复：重新看屏
            if not frame_path:
                return self._result("fail", "目标窗口不可用：找不到句柄或窗口已关闭（检查 window 参数）")

            observation = self._observation_text(
                tree_text, next_step, pending_lines
            )
            observation_msg = self._append_observation(observation, image_data)

            try:
                actions = await asyncio.wait_for(
                    self._decide(instruction),
                    timeout=self.step_timeout,
                )
            except asyncio.TimeoutError:
                return self._result("fail", f"第 {next_step} 步模型超时（{self.step_timeout}s）")
            except ModelOutputError as exc:
                return self._result("fail", f"第 {next_step} 步{exc}")
            except Exception as exc:  # noqa: BLE001
                return self._result("fail", f"第 {next_step} 步模型调用失败：{exc!r}")
            await self._checkpoint()
            if self._generation() != generation:
                self._discard_from(observation_msg)
                self._step = step
                continue  # 决策期间被接管后恢复：丢弃这批对话，重新看屏

            if not actions:
                return self._result("fail", f"第 {next_step} 步模型输出无法解析为动作")

            step = next_step
            record: Dict[str, Any] = {"step": step, "actions": actions, "results": []}
            self._history.append(record)
            if self.on_step:
                try:
                    await self.on_step(step, record)
                except Exception:  # noqa: BLE001
                    pass

            batch = actions if self.max_batch <= 0 else actions[: self.max_batch]
            stale = False
            switched = False
            for action in batch:
                await self._checkpoint()
                if self._generation() != generation:
                    stale = True
                    break
                name = str(action.get("action", "")).strip().lower()
                if name == "done":
                    record["results"].append({"action": "done", "ok": True, "detail": "done"})
                    return self._result("done", str(action.get("thought", "完成")))
                if name == "fail":
                    record["results"].append({"action": "fail", "ok": False, "detail": "fail"})
                    return self._result("fail", str(action.get("thought", "模型判定无法完成")))

                verdict = await self._execute(action)
                record["results"].append({
                    "action": name,
                    "ok": bool(verdict.get("ok")),
                    "detail": str(verdict.get("detail", "")),
                })
                if self._generation() != generation:
                    stale = True  # 动作执行期间被接管后恢复：剩余动作作废
                    break
                if not verdict["ok"]:
                    return self._result("fail", f"第 {step} 步动作失败：{verdict['detail']}")
                if name == "display":
                    switched = True
                    break

            pending_lines = self._results_lines(record)
            if stale:
                pending_lines.append("- 用户接管后恢复：本批剩余动作已作废，下面是重新看屏的结果。")
            elif switched and len(record["results"]) < len(record["actions"]):
                pending_lines.append("- 已切换显示屏：本批剩余动作未执行，下一轮基于新屏幕重新决策。")

            if stale or switched:
                continue
            await asyncio.to_thread(self._settle)

        return self._result("fail", f"达到最大步数 {self.max_steps}，任务未完成")

    # -- 决策 -------------------------------------------------------------

    def _system_prompt(self, instruction: str = "") -> str:
        prompt = SYSTEM_PROMPT
        if self.background:
            prompt += BACKGROUND_SYSTEM_SUFFIX
        if instruction:
            prompt += f"\n\n# 本次任务\n{instruction}\n"
        return prompt

    async def _decide(self, instruction: str = "") -> list[Dict[str, Any]]:
        """用完整对话上下文调用模型；非法 JSON 时带坏原文警告重试，最多 3 次。"""
        system_prompt = self._system_prompt(instruction)
        last_raw = ""
        last_error = ""
        for attempt in range(1, 4):
            raw = await self._call_model(system_prompt)
            self._messages.append({"role": "assistant", "content": raw})
            actions, error = self._parse_response(raw)
            if error is None:
                return actions
            last_raw, last_error = raw, error
            if attempt >= 3:
                break
            self._messages.append({
                "role": "user",
                "content": self._retry_warning(attempt, raw, error),
            })
        raise ModelOutputError(
            f"模型输出非法 JSON，已重试 3 次；最后错误：{last_error}\n坏原文：\n{last_raw}"
        )

    @staticmethod
    def _retry_warning(attempt: int, raw: str, error: str) -> str:
        return (
            f"⚠️ 警告（第 {attempt} 次输出无效）：你上一条回复无法解析为合法动作 JSON。\n"
            f"错误：{error}\n"
            f"坏原文：\n{raw}\n\n"
            '请只输出每行一个合法的 JSON 对象（每行一个 {"action": ...}），'
            "不要 Markdown 代码块或额外解释，修正后重试。"
        )

    def _context_snapshot(self) -> list[Dict[str, Any]]:
        return copy.deepcopy(self._messages)

    async def _call_model(self, system_prompt: str) -> str:
        """Call the model; on context-window overflow drop the oldest observation and retry."""
        while True:
            try:
                return await self._call_model_once(system_prompt)
            except Exception as exc:  # noqa: BLE001
                if not self._is_context_overflow(exc):
                    raise
                if not self._drop_oldest_observation():
                    raise

    async def _call_model_once(self, system_prompt: str) -> str:
        stream_fn = getattr(self.provider, "text_chat_stream", None)
        if stream_fn is not None:
            chunks: list[str] = []
            try:
                async for chunk in stream_fn(
                    contexts=self._context_snapshot(),
                    system_prompt=system_prompt,
                ):
                    text = getattr(chunk, "completion_text", "") or ""
                    if text:
                        chunks.append(text)
                raw = "".join(chunks)
                if raw.strip():
                    return raw
            except NotImplementedError:
                pass  # 这个 provider 没实现流式，走下面的兜底

        resp = await self.provider.text_chat(
            contexts=self._context_snapshot(),
            system_prompt=system_prompt,
        )
        return getattr(resp, "completion_text", "") or ""

    @staticmethod
    def _is_context_overflow(exc: Exception) -> bool:
        text = f"{exc!s}\n{exc!r}".lower()
        return any(marker in text for marker in CONTEXT_OVERFLOW_MARKERS)

    def _drop_oldest_observation(self) -> bool:
        obs_indices = [
            index for index, msg in enumerate(self._messages)
            if self._is_observation(msg)
        ]
        if len(obs_indices) < 2:
            return False
        second = obs_indices[1]
        del self._messages[:second]
        return True

    @staticmethod
    def _message_text(msg: Dict[str, Any]) -> str:
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    return str(part.get("text", ""))
        return ""

    @classmethod
    def _is_observation(cls, msg: Dict[str, Any]) -> bool:
        return msg.get("role") == "user" and cls._message_text(msg).startswith(OBS_PREFIX)

    def _parse_response(self, raw: str) -> tuple[list[Dict[str, Any]], Optional[str]]:
        if not raw or not raw.strip():
            return [], "响应为空"
        parser = _StreamActionParser()
        objects = parser.feed(raw)
        leftover = parser.flush().strip()
        if not objects:
            return [], "响应中没有完整的 JSON 对象"
        if "{" in leftover or "}" in leftover:
            return [], "响应末尾存在未闭合的 JSON 对象"
        actions: list[Dict[str, Any]] = []
        for index, obj_text in enumerate(objects, 1):
            try:
                data = json.loads(obj_text)
            except Exception as exc:  # noqa: BLE001
                return [], f"第 {index} 个对象不是合法 JSON：{exc}"
            if not isinstance(data, dict):
                return [], f"第 {index} 个对象不是 JSON 对象"
            if not str(data.get("action", "")).strip():
                return [], f"第 {index} 个对象缺少 action 字段"
            actions.append(data)
        return actions, None

    # -- 感知 -------------------------------------------------------------

    def _observe(self) -> tuple[str, str, str]:
        """抓一帧缩放图 + dump 控件树。返回 (png 路径, 控件树文本, data URL)。"""
        assert self._cap is not None
        display_rect = None
        if not self.background:
            display_rect = [self._cap.x, self._cap.y, self._cap.width, self._cap.height]
        dump, records = tree.dump(
            self.window, max_depth=8, max_nodes=120, display_rect=display_rect
        )
        self._records = records
        hwnd = int(dump.get("window", {}).get("hwnd") or 0) if dump.get("ok") else 0
        if self.background and hwnd:
            self._target_hwnd = hwnd
            if self._supervisor is not None:
                self._supervisor.set_target(hwnd)
        if self.background:
            if not dump.get("ok") or not hwnd:
                return "", self._tree_text(dump), ""
            raw = self._cap.grab_window_rgb(hwnd, FRAME_W, FRAME_H)
        else:
            raw = self._cap.grab_small_rgb(FRAME_W, FRAME_H)

        path = os.path.join(self.artifacts_dir, f"step-{self._step:02d}.png")
        if Image is not None:
            # GDI 回来的是 BGRA 原始字节，PIL 的 "BGRX" 只能作为 raw 解码器参数，不能当 mode
            img = Image.frombuffer("RGB", (FRAME_W, FRAME_H), raw, "raw", "BGRX")
            img.save(path)
        else:  # 没有 PIL 时退回写原始字节，保证路径存在
            with open(path, "wb") as fh:
                fh.write(raw)
        return path, self._tree_text(dump), self._image_data_url(path)

    @staticmethod
    def _image_data_url(path: str) -> str:
        try:
            with open(path, "rb") as fh:
                data = fh.read()
            return "data:image/png;base64," + base64.b64encode(data).decode("ascii")
        except Exception:  # noqa: BLE001
            return ""

    @staticmethod
    def _tree_text(dump: Dict[str, Any]) -> str:
        if not dump.get("ok"):
            return f"（控件树不可用：{dump.get('error', 'unknown')}）"
        lines = [f"窗口：{dump.get('window', {}).get('title', '')}"]
        for node in dump.get("nodes", []):
            bbox = node.get("bbox") or [0, 0, 0, 0]
            value = f" = {node['value']!r}" if node.get("value") else ""
            lines.append(
                f"{node['id']}  {node['role']}  {node['name']!r}{value}  "
                f"[{bbox[0]},{bbox[1]},{bbox[2]},{bbox[3]}]"
            )
        return "\n".join(lines)

    def _display_line(self) -> str:
        if self.background:
            return (
                f"后台窗口模式（hwnd={self._target_hwnd}）：只用控件 id 的 UIA 动作，"
                "禁用坐标/按键/键鼠回退/display 切换"
            )
        cap = self._cap
        if cap is None:
            return "前台模式（截图未初始化）"
        info = cap.current_display()
        total = len(cap.displays) or 1
        primary = "主屏" if info.get("primary") else "副屏"
        return (
            f"前台模式，选中显示屏 {info.get('index')}/{total}（{info.get('device', '')}，{primary}）；"
            f"显示屏矩形 x={info.get('x')}, y={info.get('y')}, "
            f"宽={info.get('width')}, 高={info.get('height')}（全局物理坐标）。"
            "截图只包含该显示屏并等比缩放到 1280x720；坐标动作请用全局物理坐标，"
            "优先使用控件 id。"
        )

    def _observation_text(
        self, tree_text: str, step: int, pending_lines: list[str]
    ) -> str:
        limit = "不限，请尽快收敛" if self.max_steps is None else f"最多 {self.max_steps} 步"
        parts = [
            f"{OBS_PREFIX}（第 {step} 步 / {limit}）",
            "",
            f"运行模式：{self._display_line()}",
            "",
        ]
        if pending_lines:
            parts.extend(["# 上一步执行结果", *pending_lines, ""])
        parts.extend(["# 控件树", tree_text, "", "现在请决定下一步动作。只返回每行一个 JSON 对象。"])
        return "\n".join(parts)

    def _append_observation(self, text: str, image_data_url: str) -> Dict[str, Any]:
        content: list[Dict[str, Any]] = [{"type": "text", "text": text}]
        if image_data_url:
            content.append({
                "type": "image_url",
                "image_url": {"url": image_data_url},
            })
        msg = {"role": "user", "content": content}
        self._messages.append(msg)
        self._trim_images()
        return msg

    def _trim_images(self) -> None:
        """Replace the oldest screenshot blocks beyond max_image_messages with text placeholders."""
        count = 0
        for msg in self._messages:
            content = msg.get("content")
            if isinstance(content, list):
                count += sum(
                    1 for part in content
                    if isinstance(part, dict) and part.get("type") == "image_url"
                )
        excess = count - self.max_image_messages
        if excess <= 0:
            return
        for msg in self._messages:
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            new_content: list[Any] = []
            changed = False
            for part in content:
                if (
                    excess > 0
                    and isinstance(part, dict)
                    and part.get("type") == "image_url"
                ):
                    new_content.append({"type": "text", "text": IMAGE_PLACEHOLDER})
                    excess -= 1
                    changed = True
                else:
                    new_content.append(part)
            if changed:
                msg["content"] = new_content
            if excess <= 0:
                break

    @staticmethod
    def _results_lines(record: Dict[str, Any]) -> list[str]:
        lines: list[str] = []
        results = record.get("results") or []
        for index, action in enumerate(record.get("actions", [])):
            summary = json.dumps(action, ensure_ascii=False)
            verdict = results[index] if index < len(results) else None
            if verdict is None:
                lines.append(f"- {summary} → 未执行")
            else:
                status = "成功" if verdict.get("ok") else "失败"
                detail = str(verdict.get("detail", ""))
                lines.append(f"- {summary} → {status} {detail}".rstrip())
        return lines

    def _grab_settle(self) -> bytes:
        assert self._cap is not None
        if self.background:
            if not self._target_hwnd:
                raise RuntimeError("no target window for settle")
            return self._cap.grab_window_rgb(self._target_hwnd, 160, 90)
        return self._cap.grab_small_rgb(160, 90)

    def _settle(self, timeout: float = 2.0, interval: float = 0.15) -> bool:
        """变化门控：连续两帧完全一致才认为 UI 稳定。"""
        assert self._cap is not None
        prev = self._grab_settle()
        stable = 0
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(interval)
            cur = self._grab_settle()
            if cur == prev:
                stable += 1
                if stable >= 2:
                    return True
            else:
                stable = 0
            prev = cur
        return False

    # -- 执行 -------------------------------------------------------------

    async def _perform(self, fn: Callable[..., Any], *args: Any) -> Any:
        """在线程里执行一个动作；期间让 TaskSupervisor 静默，避免把自己的动作当用户接管。"""
        supervisor = self._supervisor
        if supervisor is not None:
            await asyncio.to_thread(supervisor.begin_action)
        try:
            return await asyncio.to_thread(fn, *args)
        finally:
            if supervisor is not None:
                await asyncio.to_thread(supervisor.end_action)

    async def _wait(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while True:
            await self._checkpoint()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            await asyncio.sleep(min(remaining, 0.15))

    def _switch_display(self, number: int) -> Dict[str, Any]:
        assert self._cap is not None
        info = self._cap.select_display(number)
        self.display = self._cap.display
        return info

    async def _execute(self, action: Dict[str, Any]) -> Dict[str, Any]:
        name = str(action.get("action", "")).strip().lower()
        target = str(action.get("target", "")).strip()
        rec = self._records.get(target) if target else None

        if name == "display":
            if self.background:
                return {"ok": False, "detail": "后台窗口模式按窗口抓取，不支持切换显示屏"}
            if self._cap is None:
                return {"ok": False, "detail": "截图未初始化，无法切换显示屏"}
            try:
                number = int(action.get("display", 0) or 0)
                info = await self._perform(self._switch_display, number)
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "detail": f"切换显示屏失败：{exc}"}
            return {
                "ok": True,
                "detail": (
                    f"已切换到显示屏 {info['index']}（{info.get('device', '')}，"
                    f"{info.get('width')}x{info.get('height')}，"
                    f"x={info.get('x')}, y={info.get('y')}）"
                ),
            }

        if name == "click":
            if rec is not None:
                ok, detail = await self._perform(
                    act.click_element, rec, None if self.background else self.motor
                )
                return {"ok": ok, "detail": detail}
            if self.background:
                return {"ok": False, "detail": f"后台窗口模式只能按控件 id 点击：{action}"}
            x, y = action.get("x"), action.get("y")
            if x is None or y is None:
                return {"ok": False, "detail": f"click 缺少 target 或 x/y：{action}"}
            if self.motor is None:
                return {"ok": False, "detail": "没有 motor，无法用坐标点击"}
            ok, detail = await self._perform(act.click_point, self.motor, x, y)
            return {"ok": ok, "detail": detail}

        if name == "type":
            text = str(action.get("text", ""))
            if rec is not None:
                ok, detail = await self._perform(act.set_value, rec, text)
                if ok:
                    return {"ok": True, "detail": detail}
                if self.background:
                    return {
                        "ok": False,
                        "detail": f"后台窗口模式下 {target} 不支持 UIA SetValue，无法输入（不回退键盘）",
                    }
                await self._perform(act.click_element, rec, self.motor)
                await self._checkpoint()
                await self._perform(act.type_text, text)
                return {"ok": True, "detail": f"keyboard@{len(text)} chars"}
            if self.background:
                return {
                    "ok": False,
                    "detail": "后台窗口模式 type 必须指定控件 id，且控件需支持 UIA ValuePattern",
                }
            if self.motor is not None and action.get("x") is not None:
                await self._perform(act.click_point, self.motor, action["x"], action["y"])
                await self._checkpoint()
            await self._perform(act.type_text, text)
            return {"ok": True, "detail": f"keyboard@{len(text)} chars"}

        if name == "press":
            if self.background:
                return {"ok": False, "detail": "后台窗口模式不支持 press（会走全局键盘输入）"}
            keys = str(action.get("keys", ""))
            if "+" in keys:
                ok = await self._perform(act.press_combo, keys)
            else:
                ok = await self._perform(act.press_key, keys)
            return {"ok": ok, "detail": f"press {keys}" if ok else f"未知按键：{keys}"}

        if name == "scroll":
            amount = int(action.get("amount", -3) or 0)
            if rec is not None:
                ok, detail = await self._perform(act.scroll_element, rec, amount)
                if ok:
                    return {"ok": True, "detail": detail}
                if self.background:
                    return {
                        "ok": False,
                        "detail": f"后台窗口模式下 {target} 不支持 UIA 滚动：{detail}",
                    }
            if self.background:
                return {
                    "ok": False,
                    "detail": "后台窗口模式 scroll 必须指定支持 UIA ScrollPattern 的控件 id",
                }
            await self._perform(act.scroll, amount * 120)
            return {"ok": True, "detail": f"scroll {amount}"}

        if name == "wait":
            seconds = float(action.get("seconds", 2) or 2)
            await self._wait(min(max(seconds, 0.2), 15.0))
            return {"ok": True, "detail": f"wait {seconds}s"}

        return {"ok": False, "detail": f"未知 action：{name!r}"}

    def _result(self, status: str, message: str) -> Dict[str, Any]:
        return {
            "status": status,
            "message": message,
            "steps": self._step,
            "display": self.display,
            "artifacts": self.artifacts_dir,
            "history": self._history,
        }
