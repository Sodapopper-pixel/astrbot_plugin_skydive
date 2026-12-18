"""Skydive — Windows 宿主 GUI 操作插件（AstrBot）。

两种使用模式（见 _conf_schema.json 的 mode）：

- **agent（GUI 代理）**：插件自己配一个 GUI 代理模型，bot 只下达一句命令，
  剩下的「看屏 → 决策 → 动作 → 再看」循环在插件内部跑完。
  支持前台（同步等结果）和后台（异步，跑完主动回消息）。
- **tools（工具集）**：把截屏、控件树、点击、输入、按键拆成独立 llm_tool，
  bot 自己编排。适合主模型本身能力够强、不想多套一层代理的场景。

两种模式可以同时开（mode=both，默认）。

引擎来自 stormrider-mcp（MIT，commit b5f8444b699cc6e7590d8e1f6eeb9ee6b386eea6），
核心设计：UIA 控件树当文本 + GDI 按需截图 + UIA 模式优先于合成鼠标。
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
import uuid
from typing import Any, Dict, Optional

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

# AstrBot 重载插件时只清理 data.plugins.<name> 包下的模块；这些顶层名字若留在
# sys.modules 里，会继续指向上一次加载的旧代码。重载前先丢掉，保证热重载生效。
for _mod_name in (
    "skydive_act",
    "skydive_capture",
    "skydive_loop",
    "skydive_motor",
    "skydive_safety",
    "skydive_tree",
):
    sys.modules.pop(_mod_name, None)
del _mod_name

from astrbot.api import AstrBotConfig, logger, llm_tool
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star, register

try:
    from astrbot.core.star.star_tools import StarTools
except ImportError:  # 老版本 core
    try:
        from astrbot.api.star import StarTools
    except ImportError:
        StarTools = None  # type: ignore[assignment]

import skydive_act as act
import skydive_capture as capture
import skydive_loop as loop_mod
import skydive_safety as safety
import skydive_tree as tree

PLUGIN_NAME = "astrbot_plugin_skydive"
PLUGIN_VERSION = "0.4.0"
BACKGROUND_TASK_MESSAGE_MARKER = "[ASTRBOT_BACKGROUND_TASK]"


class _ToolsStopped(Exception):
    """tools 动作批次在等待期间被 /skydive stop 或 Esc 急停打断。"""


@register(PLUGIN_NAME, "Skydive", "Windows 宿主 GUI 操作（GUI 代理 / 工具集双模式）", PLUGIN_VERSION)
class Skydive(Star):
    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context, config)
        self.config = config  # LOCAL: Star.__init__ 只赋 self.context，config 必须自赋值，否则 _cfg 永远拿到默认值
        self._hub = safety.SafetyHub()
        self._tasks: Dict[str, asyncio.Task] = {}
        self._last_dump: Dict[str, Any] = {}
        self._last_records: Dict[str, Any] = {}
        self._last_observe_window: Any = "foreground"
        self._last_observe_display: Optional[int] = None
        self._display_override: Optional[int] = None
        self._artifacts_root = os.path.join(self._plugin_data_dir(), "artifacts")

    # ------------------------------------------------------------------ 配置

    def _cfg(self, key: str, default: Any = None) -> Any:
        # 收窄为 AttributeError：self.config 已在 __init__ 赋值，宽泛 except 曾把
        # 「漏赋 self.config」掩埋成“所有配置永远返回默认值”（已知坑 19）。
        try:
            return self.config.get(key, default)
        except AttributeError:
            return default

    def _mode(self) -> str:
        return str(self._cfg("mode", "both") or "both").strip().lower()

    def _mode_enabled(self, name: str) -> bool:
        return self._mode() in ("both", name)

    @staticmethod
    def _is_background_window(window: Any) -> bool:
        return str(window or "").strip().lower() not in ("", "foreground")

    def _resolve_display(self, requested: Any = 0, *, persist: bool = False) -> dict:
        """Resolve a display request; 0 uses the current/default display, 1..N selects one."""
        try:
            number = int(requested or 0)
        except Exception:
            number = 0
        if number <= 0:
            if self._display_override is not None:
                number = self._display_override
            else:
                number = int(self._cfg("default_display", 0) or 0)
        info = capture.resolve_display(number)
        if persist and int(requested or 0) > 0:
            self._display_override = int(info["index"])
        return info

    def _display_summary(self) -> str:
        displays = capture.list_displays()
        if not displays:
            return "显示屏：无法枚举（非 Windows 或 capture 不可用）"
        try:
            selected = self._resolve_display(0)
            selected_index = int(selected["index"])
        except Exception:  # noqa: BLE001
            selected_index = 0
        return f"显示屏：共 {len(displays)} 块，当前默认 {selected_index} 号（/skydive displays 查看）"

    def _display_list_text(self) -> str:
        displays = capture.list_displays()
        if not displays:
            return "当前环境无法枚举显示屏（非 Windows 或 capture 不可用）。"
        try:
            selected = int(self._resolve_display(0)["index"])
        except Exception:  # noqa: BLE001
            selected = 0
        lines = [f"显示屏（共 {len(displays)} 块，默认 {selected} 号）："]
        for item in displays:
            mark = "主屏" if item.get("primary") else "副屏"
            current = " ← 当前" if int(item.get("index", 0)) == selected else ""
            lines.append(
                f"  {item.get('index')}: {item.get('device', '')} {mark} "
                f"{item.get('width')}x{item.get('height')} "
                f"@({item.get('x')},{item.get('y')}){current}"
            )
        return "\n".join(lines)

    def _gui_provider(self) -> Optional[Any]:
        """GUI 代理模型：一律由插件配置的 agent_provider_id 指定，不复用全局图片转述模型。"""
        pid = str(self._cfg("agent_provider_id", "") or "").strip()
        if not pid:
            return None
        return self.context.get_provider_by_id(pid)

    def _make_motor(self) -> Any:
        import skydive_motor as motor_mod

        return motor_mod.Motor(hz=120.0, takeover_px=12.0, guard=self._hub.guard)

    def _plugin_data_dir(self) -> str:
        """插件数据目录 data/plugin_data/<插件名>。

        过程截图等持久化数据写在这里，不写插件安装目录（避免影响用户数据迁移与审计）。
        """
        if StarTools is not None:
            try:
                return str(StarTools.get_data_dir(PLUGIN_NAME))
            except Exception as exc:  # noqa: BLE001 - 独立测试环境没有 AstrBot 上下文
                logger.warning("[Skydive] StarTools.get_data_dir 不可用（%s），改为直接按数据根计算", exc)
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        path = os.path.join(get_astrbot_data_path(), "plugin_data", PLUGIN_NAME)
        os.makedirs(path, exist_ok=True)
        return path

    def _task_dir(self) -> str:
        path = os.path.join(self._artifacts_root, time.strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:6])
        os.makedirs(path, exist_ok=True)
        return path

    # ------------------------------------------------------------------ 生命周期

    @filter.on_astrbot_loaded()
    async def _on_loaded(self) -> None:
        logger.info(
            "[Skydive] v%s 已加载，mode=%s，uiautomation=%s，GDI=%s；接管监管为任务期轮询（无全局钩子）",
            PLUGIN_VERSION,
            self._mode(),
            tree.available(),
            capture.available(),
        )

    # ------------------------------------------------------------------ 工具：代理模式

    @llm_tool(name="skydive_task")
    async def skydive_task(
        self,
        event: AstrMessageEvent,
        instruction: str,
        background: bool = False,
        window: str = "foreground",
        display: int = 0,
    ) -> str:
        """让 Skydive 代理在 Windows 桌面上完成一个 GUI 任务。

        插件内部会自己截图、看控件树、调用 GUI 代理模型决策、执行动作，直到完成。
        适合「打开计算器算 3*4」「在记事本里写一段话并保存」这类端到端任务。

        Args:
            instruction(string): 用自然语言描述要完成的任务，例如「打开计算器，计算 128*45，把结果告诉我」。
            background(boolean): 是否后台执行。true 时立刻返回，任务完成后以系统背景任务通知送回结果；false 时等待结果。
            window(string): "foreground"（默认，前台模式）或目标窗口标题关键字/句柄（后台窗口模式：不切前台，只走 UIA，动作必须带控件 id）。
            display(number): 0=使用当前/默认显示屏，1..N=切换到指定显示屏（不合并虚拟桌面）。
        """
        if not self._mode_enabled("agent"):
            return "当前 mode 未启用 agent 模式（见插件配置 mode）。"

        provider = self._gui_provider()
        if provider is None:
            return "没有可用的 GUI 代理模型。请在插件配置里选择「GUI 代理模型」（agent_provider_id）。"

        refusal = self._hub.start_refusal()
        if refusal:
            return refusal

        try:
            display_info = self._resolve_display(display, persist=True)
        except ValueError as exc:
            return f"显示屏选择无效：{exc}"
        display_no = int(display_info["index"])
        self._last_observe_display = display_no

        if background:
            task_id = uuid.uuid4().hex[:8]
            task = asyncio.create_task(
                self._run_background(
                    task_id, event, instruction, provider, window, display_no
                )
            )
            self._tasks[task_id] = task
            try:
                from astrbot.core.utils.active_event_registry import (
                    active_event_registry,
                )

                active_event_registry.register_background_task(event, task)
            except Exception:  # noqa: BLE001
                logger.warning("[Skydive] 注册后台任务到 active_event_registry 失败", exc_info=True)
            return (
                f"Skydive 后台任务已提交，task_id={task_id}。任务完成后会以"
                "「后台任务结果」系统通知送回当前会话，由主模型决定如何告知用户；"
                "在收到通知前不要声称任务已经完成。"
            )

        result = await self._run_once(instruction, provider, window, display_no)
        return self._format_result(result)

    async def _run_once(
        self,
        instruction: str,
        provider: Any,
        window: Any = "foreground",
        display: int = 0,
    ) -> Dict[str, Any]:
        motor = await asyncio.to_thread(self._make_motor)
        try:
            loop = loop_mod.SkydiveLoop(
                provider,
                self._task_dir(),
                max_steps=int(self._cfg("max_steps", 0) or 0),
                step_timeout=float(self._cfg("step_timeout", 90) or 90),
                max_batch=int(self._cfg("batch_actions", 0) or 0),
                max_image_messages=int(self._cfg("max_image_messages", 12) or 12),
                window=window,
                display=display,
                motor=motor,
                safety_hub=self._hub,
            )
            return await loop.run(instruction)
        finally:
            try:
                motor.release()
            except Exception:  # noqa: BLE001
                pass

    async def _run_background(
        self,
        task_id: str,
        event: AstrMessageEvent,
        instruction: str,
        provider: Any,
        window: Any = "foreground",
        display: int = 0,
    ) -> None:
        try:
            try:
                result = await self._run_once(instruction, provider, window, display)
                text = self._format_result(result)
            except asyncio.CancelledError:
                logger.info("[Skydive] 后台任务 %s 已取消", task_id)
                raise
            except Exception as exc:  # noqa: BLE001
                logger.exception("[Skydive] 后台任务 %s 异常", task_id)
                text = f"❌ Skydive 任务失败（{task_id}）：{exc!r}"
            try:
                await self._deliver_background_result(
                    event,
                    task_id=task_id,
                    instruction=instruction,
                    result_text=text,
                )
            except Exception:  # noqa: BLE001
                logger.exception("[Skydive] 后台任务 %s 结果投递失败", task_id)
        finally:
            self._tasks.pop(task_id, None)

    @staticmethod
    def _format_background_result_message(
        *, note: str, task_id: str, tool_name: str, result_text: str
    ) -> str:
        result = str(result_text or "").strip() or "(no content)"
        lines = [
            BACKGROUND_TASK_MESSAGE_MARKER,
            "System notice, NOT a user message: a background task you started "
            "has finished.",
            "",
            f"Task: {note}",
            f"task_id: {task_id}",
            f"tool: {tool_name}",
            "",
            "Result:",
            result,
            "",
            "Decide whether the user needs to hear this result. If yes, reply "
            "to the user in your own voice; your reply is delivered to the "
            "user automatically. Do not call send_message_to_user. If the "
            "result contradicts something you already told the user, correct "
            "it explicitly.",
            BACKGROUND_TASK_MESSAGE_MARKER,
        ]
        return "\n".join(lines)

    async def _deliver_background_result(
        self,
        event: AstrMessageEvent,
        *,
        task_id: str,
        instruction: str,
        result_text: str,
    ) -> None:
        """Deliver a background result like AstrBot's async subagent handoff."""
        from astrbot.core.agent.runners.tool_loop_agent_runner import (
            ToolLoopAgentRunner,
        )
        from astrbot.core.pipeline.process_stage.follow_up import (
            try_get_active_runner,
        )
        from astrbot.core.utils.active_event_registry import active_event_registry

        stop_signal = active_event_registry.get_background_stop_signal(event)
        if stop_signal.is_set():
            return
        task_result = {
            "task_id": task_id,
            "tool_name": "skydive_task",
            "result": result_text or "",
            "tool_args": {"instruction": instruction},
        }
        message = self._format_background_result_message(
            note=f"Skydive GUI 任务：{instruction}",
            task_id=task_id,
            tool_name="skydive_task",
            result_text=result_text,
        )
        umo = event.unified_msg_origin

        runner = try_get_active_runner(umo)
        follow_up = getattr(runner, "follow_up", None)
        if callable(follow_up):
            ticket = follow_up(
                message_text=message,
                notice_template=ToolLoopAgentRunner.BACKGROUND_RESULT_NOTICE_TEMPLATE,
            )
            if ticket is not None:
                await ticket.resolved.wait()
                if ticket.consumed:
                    return
                for _ in range(1200):
                    if try_get_active_runner(umo) is not runner:
                        break
                    await asyncio.sleep(0.05)
                else:
                    logger.warning(
                        "[Skydive] 后台结果 %s：主代理运行在 60 秒后仍注册，改用事件队列投递",
                        task_id,
                    )

        if stop_signal.is_set():
            return
        from astrbot.core.cron.events import CronMessageEvent
        from astrbot.core.platform.message_session import MessageSession

        session = MessageSession.from_str(umo)
        cron_event = CronMessageEvent(
            context=self.context,
            session=session,
            message=message,
            extras={
                "synthetic": "background_task",
                "background_task_result": task_result,
                "_background_stop_signal": stop_signal,
            },
            message_type=session.message_type,
        )
        cron_event.role = event.role
        await self.context.get_event_queue().put(cron_event)
        logger.info(
            "[Skydive] 后台结果 %s 已作为 synthetic 事件投递。",
            task_id,
        )

    async def _send_text(self, event: AstrMessageEvent, text: str) -> None:
        try:
            chain = MessageChain()
            chain.chain = [Plain(text=text)]
            await self.context.send_message(event.unified_msg_origin, chain)
        except Exception:  # noqa: BLE001
            logger.exception("[Skydive] 消息回报失败")

    @staticmethod
    def _format_result(result: Dict[str, Any]) -> str:
        status = result.get("status", "fail")
        if status == "done":
            icon, label = "✅", "完成"
        elif status == "aborted":
            icon, label = "⏹", "已中止"
        else:
            icon, label = "❌", "未完成"
        return (
            f"{icon} Skydive 任务{label}\n"
            f"结论：{result.get('message', '')}\n"
            f"步数：{result.get('steps', 0)}\n"
            f"过程截图：{result.get('artifacts', '')}"
        )

    # ------------------------------------------------------------------ 工具：工具集模式

    @llm_tool(name="skydive_observe")
    async def skydive_observe(
        self,
        event: AstrMessageEvent,
        window: str = "foreground",
        screenshot: bool = False,
        question: str = "",
        display: int = 0,
    ) -> str:
        """「看屏」：返回当前窗口的控件树（文本），可选附带截图和模型解读。

        控件树每行一个控件：id role "name" [x,y,w,h]。id 可直接用于 skydive_act 的 target。
        比截图省 token，且不受遮挡、最小化影响，所以默认不开截图。

        Args:
            window(string): 窗口标题关键字、窗口句柄，或 "foreground"（默认前台窗口）。
            screenshot(boolean): 是否同时截一张图（自绘窗口、Electron 应用、游戏画面才需要）。
            question(string): 非空时，把截图交给 GUI 代理模型回答这个问题（控件树读不到界面时用）。
            display(number): 0=使用当前/默认显示屏，1..N=切换到指定显示屏（只抓该屏，不合并）。后续 skydive_act/skydive_watch 沿用这次选中的显示屏。
        """
        if not self._mode_enabled("tools"):
            return "当前 mode 未启用 tools 模式（见插件配置 mode）。"
        if not tree.available():
            return "uiautomation 未安装，无法读取控件树。请安装插件依赖后重试。"
        try:
            display_info = self._resolve_display(display, persist=True)
        except ValueError as exc:
            return f"显示屏选择无效：{exc}"
        display_no = int(display_info["index"])
        background = self._is_background_window(window)
        display_rect = (
            None
            if background
            else [
                int(display_info["x"]),
                int(display_info["y"]),
                int(display_info["width"]),
                int(display_info["height"]),
            ]
        )
        dump, records = await asyncio.to_thread(
            tree.dump, window, 8, 120, True, 1, display_rect
        )
        if not dump.get("ok"):
            return f"读取控件树失败：{dump.get('error', 'unknown')}"
        self._last_dump = dump
        self._last_records = records
        self._last_observe_window = window
        self._last_observe_display = display_no
        mode_label = "后台窗口模式" if background else f"前台模式，选中显示屏 {display_no}"
        lines = [
            f"窗口：{dump['window']['title']}（hwnd={dump['window']['hwnd']}）",
            f"显示屏：{mode_label}（{display_info.get('device', '')}，"
            f"{display_info.get('width')}x{display_info.get('height')}，"
            f"x={display_info.get('x')}, y={display_info.get('y')}）",
        ]
        for node in dump["nodes"]:
            b = node["bbox"]
            value = f" = {node['value']!r}" if node.get("value") else ""
            lines.append(f"{node['id']}  {node['role']}  {node['name']!r}{value}  [{b[0]},{b[1]},{b[2]},{b[3]}]")

        need_image = screenshot or bool(question.strip())
        frame_path = ""
        if need_image:
            hwnd = int(dump["window"].get("hwnd") or 0)
            frame_path = await asyncio.to_thread(
                self._grab_frame, window, hwnd, display_no
            )
            lines.append(f"截图：{frame_path}" if frame_path else "截图失败")

        if question.strip():
            provider = self._gui_provider()
            if provider is None:
                lines.append("（没有可用的 GUI 代理模型，无法解读截图。请在插件配置里选择「GUI 代理模型」。）")
            elif not frame_path:
                lines.append("（截图失败，未调用模型解读。）")
            else:
                try:
                    resp = await provider.text_chat(prompt=question, image_urls=[frame_path])
                    lines.append("模型解读：" + (getattr(resp, "completion_text", "") or "（无返回）"))
                except Exception as exc:  # noqa: BLE001
                    lines.append(f"模型调用失败：{exc!r}")
        return "\n".join(lines)

    async def _await_runnable(self, motor: Any) -> Optional[str]:
        """tools 动作间隔的接管检查点；paused 时等待，stopping/stopped 时返回中止原因。"""
        while True:
            state, reason = self._hub.snapshot()
            if state == "paused":
                try:
                    await asyncio.to_thread(motor.release)
                except Exception:  # noqa: BLE001
                    pass
                await asyncio.sleep(0.15)
                continue
            if state in ("stopping", "stopped"):
                return reason or "任务已停止"
            return None

    async def _tools_sleep(self, seconds: float, motor: Any) -> Optional[str]:
        deadline = time.monotonic() + seconds
        while True:
            stop = await self._await_runnable(motor)
            if stop:
                return stop
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            await asyncio.sleep(min(remaining, 0.15))

    @llm_tool(name="skydive_act")
    async def skydive_act(self, event: AstrMessageEvent, actions: list) -> str:
        """连续执行一组桌面动作，数量上限由插件配置 batch_actions 控制（0 = 不限），返回每个动作的结果。

        合并了点击、输入、按键、滚动与显示屏切换，省掉 bot 多次往返。动作按顺序执行，
        某个动作失败就停下并返回已完成的部分。最近一次 skydive_observe 指定的
        窗口若不是 foreground，则按后台窗口模式执行（只用 UIA 动作，不用鼠标/键盘）。

        Args:
            actions(array): 动作对象列表，每项支持：
                {"action":"click","target":"e3"}           点击控件（优先 UIA，不动鼠标）
                {"action":"click","x":100,"y":200}         坐标点击（仅前台模式，全局物理坐标）
                {"action":"type","target":"e5","text":"x"}  写入文本（优先 UIA SetValue）
                {"action":"type","text":"x"}               输入到当前焦点（仅前台模式）
                {"action":"press","keys":"enter"}          按键，组合键写 "ctrl+s"（仅前台模式）
                {"action":"press","keys":"enter","times":2}
                {"action":"scroll","target":"e7","amount":-3} 滚动控件（UIA），正数向上负数向下，单位「格」
                {"action":"scroll","amount":-3}            滚轮滚动（仅前台模式）
                {"action":"wait","seconds":2}              等待
                {"action":"display","display":2}          前台切换到 2 号显示屏；本批剩余动作作废，需重新 observe
        """
        if not self._mode_enabled("tools"):
            return "当前 mode 未启用 tools 模式（见插件配置 mode）。"
        if not isinstance(actions, list) or not actions:
            return "actions 必须是非空数组。"
        limit = int(self._cfg("batch_actions", 0) or 0)
        if limit > 0 and len(actions) > limit:
            return f"一次最多 {limit} 个动作（插件配置 batch_actions），请拆开调用。"

        refusal = self._hub.start_refusal()
        if refusal:
            return refusal
        background = self._is_background_window(self._last_observe_window)
        hwnd = (
            int(self._last_dump.get("window", {}).get("hwnd") or 0)
            if self._last_dump.get("ok")
            else 0
        )
        if background and not hwnd:
            return "后台窗口模式需要先用 skydive_observe 读取目标窗口，拿到窗口句柄后再执行动作。"
        begun = self._hub.begin_task("tools")
        if begun:
            return begun

        motor: Optional[Any] = None
        supervisor: Optional[safety.TaskSupervisor] = None
        results: list[str] = []
        try:
            motor = await asyncio.to_thread(self._make_motor)
            supervisor = safety.TaskSupervisor(
                self._hub, motor, background=background, target_hwnd=hwnd
            )
            await asyncio.to_thread(supervisor.start)
            for idx, item in enumerate(actions, 1):
                stop = await self._await_runnable(motor)
                if stop:
                    results.append(f"已中止：{stop}")
                    break
                if not isinstance(item, dict):
                    results.append(f"{idx}. 跳过：不是动作对象")
                    continue
                name = str(item.get("action", "")).strip().lower()
                target = str(item.get("target", "")).strip()
                rec = self._last_records.get(target) if target else None
                is_input = name in ("click", "type", "press", "scroll")
                if is_input:
                    supervisor.begin_action()
                try:
                    if name == "click":
                        if rec is not None:
                            ok, detail = await asyncio.to_thread(
                                act.click_element, rec, None if background else motor
                            )
                        elif background:
                            results.append(f"{idx}. click 失败：后台窗口模式必须用控件 id（target）")
                            break
                        elif item.get("x") is not None and item.get("y") is not None:
                            ok, detail = await asyncio.to_thread(
                                act.click_point, motor, item["x"], item["y"]
                            )
                        else:
                            results.append(f"{idx}. click 失败：既没有有效 target 也没有 x/y")
                            break
                        results.append(f"{idx}. click {'成功' if ok else '失败'}：{detail}")
                        if not ok:
                            break

                    elif name == "type":
                        text = str(item.get("text", ""))
                        typed = False
                        if rec is not None:
                            ok, detail = await asyncio.to_thread(act.set_value, rec, text)
                            if ok:
                                results.append(f"{idx}. type 成功（UIA）：{detail}")
                                typed = True
                            elif background:
                                results.append(f"{idx}. type 失败：后台窗口模式不回退键盘（{detail}）")
                                break
                            else:
                                await asyncio.to_thread(act.click_element, rec, motor)
                        elif background:
                            results.append(f"{idx}. type 失败：后台窗口模式 type 必须指定控件 id")
                            break
                        elif item.get("x") is not None and item.get("y") is not None:
                            await asyncio.to_thread(
                                act.click_point, motor, item["x"], item["y"]
                            )
                        if not typed:
                            await asyncio.to_thread(act.type_text, text)
                            results.append(f"{idx}. type 成功（键盘）：{len(text)} 字符")

                    elif name == "press":
                        if background:
                            results.append(f"{idx}. press 失败：后台窗口模式不支持全局键盘输入")
                            break
                        keys = str(item.get("keys", ""))
                        times = int(item.get("times", 1) or 1)
                        if "+" in keys:
                            ok = await asyncio.to_thread(act.press_combo, keys)
                        else:
                            ok = await asyncio.to_thread(act.press_key, keys, times)
                        results.append(f"{idx}. press {'成功' if ok else '未知按键'}：{keys}")
                        if not ok:
                            break

                    elif name == "scroll":
                        amount = int(item.get("amount", -3) or 0)
                        scrolled = False
                        if rec is not None:
                            ok, detail = await asyncio.to_thread(
                                act.scroll_element, rec, amount
                            )
                            if ok:
                                results.append(f"{idx}. scroll 成功（UIA）：{detail}")
                                scrolled = True
                            elif background:
                                results.append(
                                    f"{idx}. scroll 失败：后台窗口模式不回退滚轮（{detail}）"
                                )
                                break
                        elif background:
                            results.append(
                                f"{idx}. scroll 失败：后台窗口模式需要指定支持 UIA ScrollPattern 的控件 id"
                            )
                            break
                        if not scrolled:
                            await asyncio.to_thread(act.scroll, amount * 120)
                            results.append(f"{idx}. scroll {amount} 格")

                    elif name == "wait":
                        seconds = float(item.get("seconds", 2) or 2)
                        stop = await self._tools_sleep(
                            min(max(seconds, 0.2), 15.0), motor
                        )
                        if stop:
                            results.append(f"{idx}. wait 中止：{stop}")
                            raise _ToolsStopped(stop)
                        results.append(f"{idx}. wait {seconds}s")

                    elif name == "display":
                        if background:
                            results.append(
                                f"{idx}. display 失败：后台窗口模式按窗口抓取，不支持切换显示屏"
                            )
                            break
                        try:
                            number = int(item.get("display", 0) or 0)
                            if number <= 0:
                                info = capture.resolve_display(0)
                                self._display_override = int(info["index"])
                            else:
                                info = self._resolve_display(number, persist=True)
                        except Exception as exc:  # noqa: BLE001
                            results.append(f"{idx}. display 失败：{exc}")
                            break
                        display_no = int(info["index"])
                        self._last_observe_display = display_no
                        self._last_records = {}
                        self._last_dump = {}
                        results.append(
                            f"{idx}. display 成功：已切换到显示屏 {display_no}"
                            f"（{info.get('device', '')}，"
                            f"{info.get('width')}x{info.get('height')}）；"
                            "请重新 skydive_observe 获取新屏上的控件 id"
                        )
                        break  # 旧控件 id 属于旧屏，本批剩余动作作废

                    else:
                        results.append(f"{idx}. 未知 action：{name!r}")
                        break
                finally:
                    if is_input:
                        await asyncio.to_thread(supervisor.end_action)
        except _ToolsStopped:
            pass
        except Exception as exc:  # noqa: BLE001
            results.append(f"异常中断：{exc!r}")
        finally:
            if supervisor is not None:
                await asyncio.to_thread(supervisor.stop)
            self._hub.end_task()
            if motor is not None:
                try:
                    motor.release()
                except Exception:  # noqa: BLE001
                    pass
        return "\n".join(results)

    def _grab_frame(
        self, window: Any = "foreground", hwnd: int = 0, display: int = 0
    ) -> str:
        """抓一张 1280x720 的图存盘，返回路径。前台只抓选中显示屏，后台窗口模式用 PrintWindow。"""
        capture.set_thread_dpi_aware()
        cap = capture.GdiCapturer(display)
        try:
            if self._is_background_window(window):
                if not hwnd:
                    return ""
                raw = cap.grab_window_rgb(hwnd, 1280, 720)
            else:
                raw = cap.grab_small_rgb(1280, 720)
            path = os.path.join(self._task_dir(), "frame.png")
            try:
                from PIL import Image

                Image.frombuffer("RGB", (1280, 720), raw, "raw", "BGRX").save(path)
            except Exception:  # noqa: BLE001
                with open(path, "wb") as fh:
                    fh.write(raw)
            return path
        finally:
            cap.close()

    @llm_tool(name="skydive_watch")
    async def skydive_watch(
        self, event: AstrMessageEvent, seconds: int = 5, display: int = 0
    ) -> str:
        """等界面稳定下来（加载、弹窗、动画结束），返回实际等待时间和变化情况。

        在 skydive_act 之后调用，避免 UI 还没画完就做下一步。

        Args:
            seconds(number): 最长等待秒数，1-30，默认 5。
            display(number): 0=沿用最近一次 skydive_observe/skydive_task 的显示屏，1..N=切换到指定显示屏。
        """
        if not self._mode_enabled("tools"):
            return "当前 mode 未启用 tools 模式（见插件配置 mode）。"
        budget = min(max(int(seconds), 1), 30)
        background = self._is_background_window(self._last_observe_window)
        hwnd = (
            int(self._last_dump.get("window", {}).get("hwnd") or 0)
            if self._last_dump.get("ok")
            else 0
        )
        if background and not hwnd:
            return "后台窗口模式需要先用 skydive_observe 读取目标窗口，再等待界面稳定。"
        try:
            if int(display or 0) > 0:
                display_no = int(self._resolve_display(display, persist=True)["index"])
            elif self._last_observe_display:
                display_no = int(self._last_observe_display)
            else:
                display_no = int(self._resolve_display(0)["index"])
        except ValueError as exc:
            return f"显示屏选择无效：{exc}"
        self._last_observe_display = display_no

        def _grab(cap: capture.GdiCapturer) -> bytes:
            if background:
                return cap.grab_window_rgb(hwnd, 200, 120)
            return cap.grab_small_rgb(200, 120)

        def _wait_stable() -> tuple[bool, float, bool]:
            capture.set_thread_dpi_aware()
            cap = capture.GdiCapturer(display_no)
            try:
                prev = _grab(cap)
                start = time.time()
                stable = 0
                changed = False
                while True:
                    time.sleep(0.15)
                    cur = _grab(cap)
                    if cur == prev:
                        stable += 1
                        if stable >= 3:
                            return changed, time.time() - start, True
                    else:
                        changed = True
                        stable = 0
                    prev = cur
                    if time.time() - start >= budget:
                        return changed, budget, False
            finally:
                cap.close()

        changed, waited, stable = await asyncio.to_thread(_wait_stable)
        state = "已稳定" if stable else "仍在变化（已达等待上限）"
        return f"等待 {waited:.1f}s，{state}；期间界面{'有' if changed else '无'}变化。"

    # ------------------------------------------------------------------ 命令

    @filter.command("skydive")
    async def skydive_status(self, event: AstrMessageEvent) -> None:
        """查看 Skydive 引擎状态；/skydive displays 列显示屏；/skydive display N 切换显示屏；/skydive stop 停止任务；/skydive resume 恢复。"""
        text = (getattr(event, "message_str", "") or "").strip()
        parts = [part.lower() for part in text.split()]
        tokens: list[str] = []
        found = False
        for part in parts:
            if found:
                tokens.append(part)
            elif part in ("/skydive", "skydive"):
                found = True
        action = tokens[0] if tokens else ""
        arg = tokens[1] if len(tokens) > 1 else ""
        if action == "stop":
            self._hub.stop()
            cancelled = 0
            for task in list(self._tasks.values()):
                if not task.done():
                    task.cancel()
                    cancelled += 1
            await self._send_text(
                event,
                "已请求停止 Skydive 任务"
                f"（取消 {cancelled} 个后台任务）；运行中的前台/工具任务会在下一个检查点中止。",
            )
            return
        if action == "resume":
            await self._send_text(event, self._hub.resume())
            return
        if action == "displays":
            await self._send_text(event, self._display_list_text())
            return
        if action == "display":
            if not arg:
                await self._send_text(event, "用法：/skydive display <编号>（0=主屏，1..N 见 /skydive displays）")
                return
            try:
                number = int(arg)
                if number <= 0:
                    info = capture.resolve_display(0)
                else:
                    info = self._resolve_display(number)
            except Exception as exc:  # noqa: BLE001
                await self._send_text(event, f"切换显示屏失败：{exc}")
                return
            self._display_override = int(info["index"])
            await self._send_text(
                event,
                f"已切换默认显示屏到 {info['index']} 号（{info.get('device', '')}，"
                f"{info.get('width')}x{info.get('height')}）。",
            )
            return
        if action not in ("", "status"):
            await self._send_text(event, "用法：/skydive status | displays | display N | stop | resume")
            return
        provider = self._gui_provider()
        state, reason = self._hub.snapshot()
        state_line = state + (f"（{reason}）" if reason else "")
        lines = [
            f"Skydive v{PLUGIN_VERSION}",
            f"模式：{self._mode()}",
            f"控件树（uiautomation）：{'可用' if tree.available() else '不可用'}",
            f"截屏（GDI）：{'可用' if capture.available() else '不可用'}",
            self._display_summary(),
            f"GUI 代理模型：{provider.meta().id if provider and hasattr(provider, 'meta') else '未配置'}",
            "接管/急停：任务期轮询鼠标、前台窗口与 Esc 双击（不装全局钩子）",
            f"当前任务状态：{state_line}",
            f"后台任务：{len(self._tasks)} 个运行中",
            "上下文：完整对话（不摘要），超窗丢最旧观察；图片上限 "
            f"{self._cfg('max_image_messages', 12)} 张；非法 JSON 最多重试 3 次",
            "后台回报：AstrBot 子代理式系统通知（由主模型决定如何告知用户）",
            "命令：/skydive status | displays | display N | stop | resume",
        ]
        await self._send_text(event, "\n".join(lines))