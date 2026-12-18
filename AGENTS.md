# astrbot_plugin_skydive

Windows 宿主 GUI 操作插件。两种模式，同一套引擎：

- **agent（GUI 代理）**：插件自己配视觉模型，bot 下达一句命令，插件内部跑「看屏 → 决策 → 动作」循环，跑完回报。支持前台同步 / 后台异步；`window` 参数指定非 `foreground` 窗口时进入后台窗口模式。
- **tools（工具集）**：把看屏、动作、等待合并成 3 个 `llm_tool`，bot 自己编排。

`mode` 配置项控制开放哪一套：`both`（默认）/ `agent` / `tools`。

## 文件布局

```
main.py             Star 子类：配置读取、模式门禁、llm_tool 注册、命令、后台任务回报与取消
skydive_capture.py  GDI 截屏（纯 ctypes，无第三方依赖）—— 枚举显示屏、按单块选中显示屏等比缩放到 1280x720（留黑边）+ PrintWindow 单窗口抓图
skydive_tree.py     UIA 控件树 dump，元素编号 e1..eN，带 bbox / 角色 / 名称 / 密码框矩形；线程 DPI 感知；可按选中显示屏矩形过滤
skydive_motor.py    SendInput 鼠标控制，120Hz + 最小急动轨迹 + 用户接管检测（纯 ctypes）
skydive_safety.py   SafetyHub 状态机 + TaskSupervisor 任务期轮询监管（无全局钩子）
skydive_act.py      动作分发：UIA 模式优先（Invoke/Toggle/Select/SetValue/Expand/Scroll），合成输入兜底；Unicode 键盘输入
skydive_loop.py     代理循环：完整对话上下文（不摘要）→ 控件树 + 截图 data URL → 模型 → JSON 校验/重试 → 批量执行 → 变化门控
logo.png            插件图标（512×512 RGBA，深色圆角底板 + 浅蓝渐变六瓣花 + 黑实心白描边光标 + 底栏三色圆点；绘制脚本在开发机 skibuild/redraw_logo.py）；AstrBot 只读这个文件名
```

`skydive_capture/tree/motor` 三个文件 vendor 自 **stormrider-mcp**（MIT，commit `b5f8444b699cc6e7590d8e1f6eeb9ee6b386eea6`）；`skydive_safety.py` 已重写（不再用其低层钩子），`skydive_act.py` 与 `skydive_loop.py` 是本项目新写。

## 过程数据目录

`Skydive._plugin_data_dir()` = `StarTools.get_data_dir(PLUGIN_NAME)` = `data/plugin_data/astrbot_plugin_skydive/`；过程截图写在它下面的 `artifacts/<YYYYmmdd-HHMMSS>/<uuid6>/`（`frame.png`、`step-NN.png`）。**必须走 StarTools 拿这个目录**，不要写插件安装目录 `_PLUGIN_DIR`——写安装目录会让用户数据迁移与审计漏掉这些文件（自动审核会拦）。

## 依赖

`requirements.txt` 只有一条：`uiautomation`（会带出 `comtypes`）。AstrBot 加载插件时会自动 pip 安装。
截屏 / 鼠标 / 键盘 / 轮询全是纯 ctypes，不额外依赖。

**不要**在插件里 import `pyautogui` / `mss` / `pywin32` —— 一是没装，二是会破坏「后台模式不抢鼠标」的语义。

## Hook Map

| 钩子 | 用途 |
|------|------|
| `@filter.on_astrbot_loaded()` | 打印引擎自检结果（uiautomation / GDI 是否可用）；不再安装全局输入钩子 |
| `@filter.command("skydive")` | `/skydive [status]` 查状态；`/skydive displays` 列显示屏；`/skydive display N` 切换默认显示屏；`/skydive stop` 停止并取消后台任务；`/skydive resume` 恢复暂停或解除急停 |

`llm_tool` 在类定义时注册，无法条件注册；模式门禁在函数体第一行用 `self._mode_enabled()` 做，未开放时返回提示字符串。

## 工具面（8 → 3）

2026-12-17 按 dsh-skydive 的「合并工具面」思路收敛，减少 bot 的往返次数：

| 工具 | 合并了原来的 | 作用 |
|------|-------------|------|
| `skydive_observe` | `skydive_screen` + `skydive_windows` + `skydive_describe` | 控件树（文本）+ 可选截图 + 可选 GUI 代理模型解读，一次拿全；`display` 可切换单块显示屏并按该屏过滤控件树 |
| `skydive_act` | `skydive_click` + `skydive_type` + `skydive_press` + `skydive_scroll` | 一批动作（上限读 `batch_actions`，0 = 不限，含 `display` 切换）连续执行，返回逐项结果；最近 observe 非 foreground 时按后台窗口模式（UIA-only） |
| `skydive_watch` | 新增 | 等界面稳定（前台抓选中的单块显示屏，后台抓目标窗口），返回实际等待时间和变化情况 |
| `skydive_task` | — | agent 模式入口，不在 tools 门禁内；`window` 参数切后台窗口模式，`display` 参数选屏 |

## 完整上下文、图片裁剪与输出重试

- `SkydiveLoop._messages` 是完整的 OpenAI 格式对话历史（不摘要）：每轮 user 观察消息含 `# 屏幕观察...` 文本 + 选中显示屏的截图 data URL；模型原始回复作为 assistant 消息；动作执行结果写入下一条观察消息的 `# 上一步执行结果`；`_history` 只剩结构记录，不再喂模型。
- 图片全部以 `data:image/png;base64,...` 存入 `image_url` 内容块（跨 provider 最稳：Anthropic 历史里非 data URL 会被丢弃）。`max_image_messages`（默认 12）限制图片总数，超出的最旧图片块替换成 `{"type":"text","text":"[较早截图已省略]"}`，文字保留。
- 每次调用前 deepcopy 上下文，`text_chat_stream(contexts=..., system_prompt=...)` 累加全文；抛 `NotImplementedError` 或流式结果全空时回退 `text_chat(contexts=..., system_prompt=...)`。`_StreamActionParser` 仍按花括号配平切闭合对象 + `flush()` 检查残留；必须所有完整对象都是合法 JSON dict 且带 `action`，否则整体算非法（不允许静默跳过坏对象）。
- 非法输出：把坏原文当作 assistant 消息留在历史，再追加一条 user 警告（⚠️ 含错误信息 + 坏原文）重试；总共最多 3 次，第 3 次仍非法抛 `ModelOutputError`，由 `_loop` 记为失败。
- 上下文超窗：`_call_model` 捕获包含 `CONTEXT_OVERFLOW_MARKERS`（maximum context length / context_length_exceeded / prompt is too long 等）的异常，`_drop_oldest_observation()` 删除到第二个 `# 屏幕观察` 消息之前（保留最新观察及之后的消息）后重试；丢不动则原样抛出。这类重试不计入 JSON 3 次。
- `SYSTEM_PROMPT` 每个任务会追加 `# 本次任务`；后台模式追加 `BACKGROUND_SYSTEM_SUFFIX`（UIA-only、禁 display）。

## 显示屏切换

- `skydive_capture.list_displays()` 用 `EnumDisplayMonitors` + `GetMonitorInfoW`（线程 DPI 感知）枚举，按 `(x,y,device)` 排序并给 1-based `index`；`resolve_display(0)` 返回主屏，`1..N` 返回对应项，越界抛 `ValueError`。编号仅本次枚举有效，重启/插拔后重查。
- `GdiCapturer(display)` 只抓选中屏：`grab_small_rgb` letterbox 到 1280x720，`grab_full_rgb` 1:1；`select_display(n)` 更新 bounds 并必要时释放缓存。`grab_window_rgb` 仍用于后台窗口模式。
- 前台 `tree.dump(..., display_rect=[x,y,w,h])` 只保留 bbox 中心在选中屏内的控件；bbox 仍是全局虚拟桌面物理坐标。
- 切换入口：`skydive_task`/`skydive_observe`/`skydive_watch` 的 `display` 参数、`/skydive displays`、`/skydive display N`、agent 动作 `{"action":"display","display":N}`。agent 切换后本批剩余动作作废、下一轮重看屏；后台窗口模式不允许切换（直接失败）。配置 `default_display`（0=主屏）作默认值。

## 后台任务回报（子代理式）

- `skydive_task(background=true)` 创建 task 后调用 `active_event_registry.register_background_task(event, task)`（失败只 warning），立即返回 task_id + 「完成后以系统通知送回，由主模型决定如何告知」提示。
- `_run_background` 完成后不再直接 `send_message` 汇报，而是 `_deliver_background_result`：构造带 `[ASTRBOT_BACKGROUND_TASK]` 首尾标记、`System notice, NOT a user message...`、`Task:`、`task_id:`、`tool:`、`Result:`、`Decide whether the user needs to hear this result...` 的消息；有活跃 runner 时调 `runner.follow_up(message_text=..., notice_template=ToolLoopAgentRunner.BACKGROUND_RESULT_NOTICE_TEMPLATE)` 等 `ticket.resolved`，`consumed` 则结束，否则最多等 60s 待旧 runner 释放；再投递 synthetic `CronMessageEvent`（`MessageSession.from_str(umo)`、extras `synthetic=background_task`、`background_task_result`、`_background_stop_signal`）到 `self.context.get_event_queue()`。`stop_signal` 置位则不投递。
- `/skydive stop` 取消后台 task（CancelledError 只记日志后 raise，不发固定消息），但若 `active_event_registry` 的 stop_signal 被置位，结果投递会被跳过。

## 接管与后台窗口模式

- `SafetyHub` 状态：`idle / running / paused / stopping / stopped`。任务开始时 `begin_task`，结束时 `end_task`；有任务或急停（`_hold`）时拒绝新任务。
- `TaskSupervisor` 只在任务运行期间存在，30ms 轮询 `GetCursorPos` / `GetForegroundWindow` / `GetAsyncKeyState(VK_ESCAPE)`：
  - 前台模式：光标偏离基线 >12px 或前台窗口变化 → `hub.pause`；
  - 后台模式：目标窗口从后台被切到前台，或在该窗口内动鼠标 → `hub.pause`；用户在别的窗口活动不打断；
  - 0.5s 内连按两次 Esc → `hub.estop`；
  - 插件自己的动作执行期间 `begin_action/end_action` 置静默并重新取基线，避免误判；
  - `end_action()` 若发现目标窗口是被这次动作激活到前台的，会记 `_self_activated=True` 并开
    `POST_ACTION_QUIET_S=1.5s` 静默期：这期间后台分支整段跳过前台/光标规则，否则用户正常动鼠标
    会被误判成接管、循环无限等 `/skydive resume`（详见 [已知坑] 第 16 条）。
- `SkydiveLoop._checkpoint`：`paused` 时 `motor.release()` 并每 0.15s 等待；`stopping/stopped` 抛 `TaskAborted`，`run` 返回 `status="aborted"`。`resume_generation` 在恢复时 +1，loop 借它丢弃接管前的旧看屏/旧决策：决策期间恢复会 `_discard_from(observation_msg)` 删除本轮观察消息，动作期间恢复会作废剩余批。
- 后台窗口模式（`window not in (None,"","foreground")`）：`tree.dump(window)` 解析句柄，`grab_window_rgb` 用 `PrintWindow(PW_RENDERFULLCONTENT)`（失败回退 `GetWindowDC+BitBlt`），动作层禁用坐标、`press`、无 target 的 `type`/`scroll`、一切鼠标/键盘回退；`scroll` 用 UIA `ScrollPattern`（每格一次 `SmallIncrement/SmallDecrement`，单轴最多 20 次）。
- 多显示器：捕获只抓选中屏、不 stitch；`tree.dump` 与捕获线程都做 DPI 感知；`Motor` 按虚拟桌面坐标映射；工具与命令都可切屏；编号不稳定，见 [显示屏切换]。

## GUI 代理模型

插件配置 `agent_provider_id`，在 WebUI 里用 `_special: "select_provider"` 渲染成 Provider 下拉列表（需要能读图的模型）。

**不复用** AstrBot 全局 `provider_settings.default_image_caption_provider_id`：caption provider 的提示词是「描述图片」，而 GUI 决策要的是「选哪个控件」，混用会拉低 grounding 质量。留空则 agent 模式不可用并明确报错，不会偷偷回退。

## 动作语义

```
click  target=e3              # 优先 UIA Invoke/Toggle/Select/Expand，全都不行才点 bbox 中心（后台模式不回退鼠标）
type   target=e5  text=...    # 优先 UIA ValuePattern.SetValue；不行则 click + 键盘输入（后台模式不回退键盘）
press  keys="enter"/"ctrl+c"  # 仅前台模式
scroll target=e7 amount=-3    # 优先 UIA ScrollPattern（每格 SmallIncrement/SmallDecrement）；前台无控件时退回滚轮 ×120
scroll amount=-3              # 仅前台模式，滚轮 ×120
wait   seconds=2
display display=2             # 仅前台：切到 2 号显示屏，本批剩余动作作废并重新看屏
done / fail                   # 结束循环
```

坐标只在控件树为空时使用，且仅前台模式可用，采用全局虚拟桌面物理坐标（不是缩放截图后的像素坐标）。能走 UIA 模式就不动鼠标 —— 这是后台窗口模式的前提。

## 已知坑

1. **PIL 的 `BGRX` 不能当 mode 用**。GDI 回来的是 BGRA 原始字节，必须写
   `Image.frombuffer("RGB", size, raw, "raw", "BGRX")`。写成 `frombuffer("BGRX", ...)` 会抛
   `ValueError: unrecognized image mode`（已踩，见 `skydive_loop.py` 的 `_observe` 注释）。
2. **控制台输出中文会乱码**（cp936），排查时把结果写 UTF-8 文件再看，别以为是代码 bug。
3. **`uiautomation` 必须单独装**，bundled Python 默认没有（连 `comtypes` 也没有）。
4. 多显示器下 bbox 是全局物理坐标，可能是负值或超过主屏尺寸（本机 2×2560×1600，横向到 5120）。前台观察按选中屏矩形过滤节点；不要按主屏裁剪，也不要把缩放截图像素当成动作坐标。显示屏编号仅本次枚举有效，重启/插拔后要重新 `/skydive displays`；持久标识应看设备路径/EDID，不要存 `DISPLAY1/2` 或枚举序号。
5. `Motor` 必须在 `guard` 返回 None 时才发输入；`guard` 返回字符串会抛 `Refused`，上层要接住。
6. **Windows 文件系统大小写不敏感**：`Move-Item` 改大小写会被当成同名，必须「改成临时名 → 再改成目标名」两步。
7. **插件名必须是合法 Python 标识符且与目录名一致**：AstrBot 用 `data.plugins.<目录名>.main` 导入，
   目录名带大写/连字符会导致 `importlib` 找不到模块（`_validate_importable_name` 会拦）。
8. **UIA 模式要从 PatternId 取，不要 `getattr(ctrl, "ValuePattern")`**：Control 基类没有这些属性，只有
   `GetPattern(patternId)`；pattern 方法（Invoke/SetValue/…）返回 bool，`False` 必须算失败。PatternId：
   Invoke=10000、Value=10002、Scroll=10004、ExpandCollapse=10005、SelectionItem=10010、Toggle=10015。
   ScrollPattern 的 `Scroll(h, v, waitTime)` 轴参数用 ScrollAmount（SmallDecrement=1, LargeDecrement=0, NoAmount=2, LargeIncrement=3, SmallIncrement=4）。
9. **UI 线程/线程池做 UIA 或抓图前要 DPI 感知**：`skydive_capture.set_thread_dpi_aware()` 与
   `skydive_tree._set_thread_dpi_aware()` 都要设 per-monitor v2，否则多屏和缩放屏的 bbox / 抓图会错位。
10. **`SafetyHub` 的状态会挡住 Motor**：`guard` 只在 `running` 返回 None，其他状态抛 `Refused`；暂停期间
    检查点负责 `motor.release()` 并等待恢复，别在动作层吞掉这个异常。
11. **后台窗口模式不要用全局键鼠**：`PrintWindow` 最小化窗口可能黑屏；`press`、坐标点击、无控件滚轮一律拒绝，
    不要偷偷回退。
12. **完整上下文不要摘要**：用户明确要求传完整对话；旧图只替换为占位符（`[较早截图已省略]`），文字与动作结果保留。超窗兜底只从最旧观察轮次开始丢，不能把当前任务/最新观察丢掉。
13. **非法 JSON 不静默跳过**：`_parse_response` 只要发现任一对象不合法就整体判非法；把坏原文作为 assistant 历史 + user 警告重试，最多 3 次后抛 `ModelOutputError`。`_call_model` 的上下文超窗丢旧消息是独立重试，不占这 3 次。
14. **后台结果不能直接 `_send_text`**：必须走子代理式通知（`follow_up` 或 synthetic `CronMessageEvent`），否则主模型不知道结果、会话上下文连贯性差；`active_event_registry` 的 stop_signal 置位时不要投递。插件 `Context` 可直接 `get_event_queue()`，允许导入 `astrbot.core.*`。
15. **UIA 必须跑在专用单线程 + 显式 COM 初始化**：`comtypes` 只在「线程首次 import comtypes」时自动 `CoInitializeEx`，所以 `asyncio.to_thread` 的工作线程里调 UIA 会报 `OSError(22, '尚未调用 CoInitialize。')`（生产里 `@filter.on_astrbot_loaded` 的自检在主线程 import 过 uiautomation，就再也不会给工作线程初始化）。`skydive_tree.uia_run()` 用模块级单例 `ThreadPoolExecutor(max_workers=1)` + 每线程一次 `CoInitializeEx` 解决；uiautomation 不允许跨线程复用 Control/Pattern，动作层（`skydive_act.py`）的 UIA 调用必须走 `uia_run`，不要在默认 executor 线程里直接操作 records 里的 ctrl。
16. **后台窗口模式会被自己的动作「接管」暂停（2026-12-17 已修）**：点标题栏按钮（最大化/还原/最小化）这类 UIA Invoke 会让目标窗口被 Windows 激活到前台；旧逻辑一旦发现 `foreground == target` 且基线不是 target，就判「用户接管」→ `hub.pause`，而 `SkydiveLoop._checkpoint` 在 `paused` 分支里无限等 `/skydive resume`，`step_timeout` 只包 `_decide` 救不了，整个 agent 循环挂死（tools 模式的 `skydive_act` 不受影响：后台模式 motor=None，guard 不会被查）。修法（`skydive_safety.py`）：`end_action()` 用动作前后的前台窗口判断这次激活是不是自己造成的，是则置 `_self_activated=True` 并开 `POST_ACTION_QUIET_S=1.5s` 静默期；`_run()` 的后台分支在 `_self_activated` 期间整段跳过前台/光标规则。代价：目标窗口被自己动作激活后，该前台期间的鼠标移动不再算接管——所以「我在用它」的接管主要靠「用户主动切到目标窗口」（基线仍是别的窗口）与 Esc 双击 / `/skydive stop`。回归测试：`test_safety_takeover.py`（monkeypatch 假光标/前台，3 例：自身激活后移动不暂停、用户切窗仍暂停、目标在前台时移动仍暂停；见 [自测]）。
17. **持久化数据必须写 `StarTools.get_data_dir(PLUGIN_NAME)`（`data/plugin_data/<name>/`），不要写插件安装目录**。写 `_PLUGIN_DIR` 下的 `artifacts/` 会让备份/迁移/审计漏文件（AstrBot 备份只收 `data/plugin_data`），自动审核会拦。见 [过程数据目录]。
18. **图标文件必须叫 `logo.png`**：`star_manager.logo_fname = "logo.png"`，仪表盘只找 `<插件目录>/logo.png`（`star_manager.py:1263/1389/1594`），不存在就 `metadata.logo_path=None`、前端不显示图标。叫 `icon.png` 不会被读到（2026-12-18 清理时删掉重复的 `logo.png` 导致图标消失，遂把 `icon.png` 改名而非再留一份副本）。
19. **本版 AstrBot 的 `Star.__init__` 不赋 `self.config`，必须在插件 `__init__` 里自己 `self.config = config`（2026-12-18 已修）**：
    `astrbot/core/star/base.py:27-51` 只赋 `self.context` 和 logger；漏赋时 `_cfg()` 里 `self.config.get(...)` 每次抛
    `AttributeError`，被宽泛 `except` 吞掉 → **所有配置项永远返回默认值**且零日志——症状就是「WebUI 里配了
    `agent_provider_id`，agent 模式永远报没有配置的 GUI 代理模型」。全库对照：48 个插件的 `__init__` 都自赋值
    （如 `astrbot_plugin_dsh/main.py:307` `self.config = config or {}`），唯独 skydive 漏了。防御：`_cfg` 的
    except 已收窄为 `AttributeError`，但真根因是自赋值那行，新增插件模板务必带上。

## 自测

测试脚本**不随插件发布**，由开发机维护。跑法（Windows PowerShell）：把 `uiautomation` 所在的隔离依赖目录和 AstrBot 的 `backend/app` 加进 `PYTHONPATH`，再用不依赖 AstrBot 运行时的 Python 直接执行：

```powershell
$env:PYTHONPATH = "<隔离依赖目录>;<AstrBot backend\app 路径>"
& "<python.exe>" <脚本路径>
```

隔离依赖目录用 `pip install --target` 生成，避免污染生产 Python。用例分工：

| 脚本 | 覆盖 |
| --- | --- |
| `selftest.py` | 引擎基础自检（不需要 AstrBot 运行时） |
| `test_stream.py` | 流式输出的增量切分 / flush |
| `test_decide.py` | 完整上下文 + 非法输出重试 + 上下文超窗裁剪 |
| `test_core.py` | 安全状态机 / 动作分发 / 观察 / 图片裁剪 |
| `test_capture.py` | 显示屏枚举 / 单屏抓图 |
| `test_safety_takeover.py` | 接管判定回归（已知坑第 16 条）：monkeypatch 假光标与假前台，纯逻辑、不需要真 GUI |
| `out/probe_selfactivate.py` | 真实 GUI 探针：动作激活目标窗口后不再误判接管 |