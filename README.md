# Skydive 桌面 GUI（AstrBot 插件）

让 AstrBot 直接操作 Windows 桌面：看屏、点控件、输入文本、按键、滚动，把一句自然语言指令变成桌面上的实际动作。

**灵感来源与致谢**

- **OpenAI Skydive**：只参考了它的**形式**——「只下达一句自然语言指令，由代理自己看屏、操作、回报」这件事的交互形态。项目的代码、思路和实现细节都不来自它。
- **Stormrider（stormrider-mcp，MIT）**：本插件**借鉴并 vendored** 了它的引擎——GDI 截屏、UIA 控件树、SendInput 鼠标三个模块直接来自 stormrider-mcp（commit `b5f8444b699cc6e7590d8e1f6eeb9ee6b386eea6`），并在其之上加了动作分发、完整上下文代理循环、任务期接管监管和 AstrBot 集成；接管/急停模块 `skydive_safety.py` 已重写（不再使用其低层键盘/鼠标钩子）。

## 两种模式

配置项 `mode` 控制开放哪一套，默认 `both`：

- **agent（GUI 代理）**：插件自己配一个 GUI 代理模型，bot 只下达一句命令，插件内部跑「看屏 → 决策 → 动作 → 再看」循环直到 `done` / `fail`。模型对话传**完整上下文（不做摘要）**，超上下文窗口时丢弃最旧观察兜底；截图数量超过 `max_image_messages`（默认 12）后最旧图片变占位符；模型输出非法 JSON 时带坏原文加警示重试，第 3 次仍非法则报错。支持前台同步（等结果）和后台异步（以 AstrBot 子代理式系统通知回报）；`window` 参数可指定目标窗口进入「后台窗口模式」。
- **tools（工具集）**：把看屏、动作、等待合并成 3 个 `llm_tool`，由 bot 自己编排，适合主模型本身能力够强、不想多套一层代理的场景。

两套模式共用同一套引擎（截屏 / 控件树 / 动作分发 / 接管监管）。

## 命令

| 命令 | 说明 |
|------|------|
| `/skydive` 或 `/skydive status` | 查看引擎状态：当前模式、uiautomation 与 GDI 是否可用、默认显示屏、GUI 代理模型、任务状态、后台任务数、上下文配置 |
| `/skydive displays` | 列出当前枚举到的显示屏（编号、设备名、主/副屏、矩形坐标） |
| `/skydive display N` | 切换当前默认显示屏（0 = 主屏，1..N 见 `/skydive displays`） |
| `/skydive stop` | 停止当前任务并取消后台任务；前台/工具任务在下一个检查点中止 |
| `/skydive resume` | 恢复被用户接管而暂停的任务，或解除 Esc 双击急停 |

## 接管与后台窗口

- **不装全局键鼠低层钩子**。任务运行期间插件用 30ms 轮询监管：前台模式下光标偏离 >12px 或前台窗口切换 → 暂停；后台窗口模式下目标窗口被切到前台、或在目标窗口里动鼠标 → 暂停；用户在别的窗口活动不打断后台任务。动作把目标窗口激活到前台（例如点标题栏的最大化/还原）时，这轮前台期间不再判接管，否则一次点击后用户正常动鼠标就会误判并卡在 `/skydive resume`。
- 连按两次 Esc（0.5s 内）→ 急停，动作立即中止并拒绝新任务，直到 `/skydive resume`。
- 暂停或急停后，恢复时会丢弃接管前的旧看屏/旧决策，重新看屏再继续。
- **后台窗口模式**（`window` 传窗口标题关键字或句柄，而不是 `foreground`）：用 `PrintWindow` 单独抓目标窗口，只用 UIA 动作（`click` / `type` / `scroll` 且必须带控件 id），不回退鼠标/键盘，不切目标窗口到前台。窗口最小化时截图可能偏黑。
- **按单块显示屏抓图与切换**：前台模式每次只抓选中的一块显示屏（不合并虚拟桌面），等比缩放到 1280×720；可通过 `skydive_task`/`skydive_observe`/`skydive_watch` 的 `display` 参数、`/skydive display N` 命令、或 agent 的 `{"action":"display","display":N}` 动作切换。编号按本次枚举顺序 1..N 临时有效，重启或显示器插拔后需重新查看。控件树 bbox 仍是全局物理屏幕坐标；控件树只保留选中显示屏上的节点。
- **后台任务回报**：`background=true` 的任务立即返回 task_id；完成后按 AstrBot 异步子代理回报模式生成带 `[ASTRBOT_BACKGROUND_TASK]` 标记的系统通知，走 `follow_up` 或 synthetic 事件送回当前会话，由主模型决定怎么告知用户（不是插件直接往会话发一条固定文本）。
- **完整上下文与重试**：agent 模式保留所有历史观察、助手输出和动作结果（控件树只留在各自观察消息中）；每步截图以 data URL 内嵌；超过 `max_image_messages` 的最旧图片替换为 `[较早截图已省略]`；模型上下文超窗错误会从最旧观察轮次开始丢弃后重试；非法 JSON 带坏原文加警示最多尝试 3 次，第 3 次仍非法抛出错误并记为任务失败。

## 工具

### 代理模式

| 工具 | 说明 |
|------|------|
| `skydive_task(instruction, background=false, window="foreground", display=0)` | 让 GUI 代理完成一个端到端任务。`background=true` 时立刻返回任务 ID，完成后以系统通知回报（由主模型决定怎么告诉用户）；`false` 时等待结果。`window="foreground"` 为前台模式；传窗口标题关键字或句柄则进入后台窗口模式。`display` 指定 1..N 切换单块显示屏（0 = 当前/默认） |

### 工具集模式（3 个工具，对应原版的 8 个）

| 工具 | 说明 |
|------|------|
| `skydive_observe(window="foreground", screenshot=false, question="", display=0)` | 「看屏」。返回当前窗口的 UIA 控件树（每行 `id role "name" [x,y,w,h]`），`screenshot=true` 时附带一张 1280×720 截图，`question` 非空时把截图交给 GUI 代理模型回答。`display` 可切换单块显示屏（只抓该屏、控件树按该屏过滤） |
| `skydive_act(actions=[...])` | 连续执行一批动作（点击 / 输入 / 按键 / 滚动 / 等待 / 切换显示屏），返回逐项结果；某个动作失败即停止 |
| `skydive_watch(seconds=5, display=0)` | 等界面稳定（加载、弹窗、动画结束），返回实际等待时间和是否有变化；`display` 0=沿用最近观察的显示屏 |

`skydive_act` 的动作格式（每个动作一个对象，按顺序执行）：

```json
{"action": "click",  "target": "e3"}
{"action": "click",  "x": 100, "y": 200}
{"action": "type",   "target": "e5", "text": "hello"}
{"action": "type",   "text": "hello"}
{"action": "press",  "keys": "enter"}
{"action": "press",  "keys": "enter", "times": 2}
{"action": "scroll", "target": "e7", "amount": -3}
{"action": "scroll", "amount": -3}
{"action": "wait",   "seconds": 2}
{"action": "display", "display": 2}
```

- `target` 是 `skydive_observe` 返回的控件 id（如 `e3`），**优先走 UIA**（Invoke / Toggle / Select / SetValue / Expand / Scroll），尽量不动鼠标、不抢焦点；
- 数量上限由 `batch_actions` 配置控制（0 = 不限），与 agent 模式共用同一个配置；
- `skydive_act` 沿用最近一次 `skydive_observe` 的窗口模式与显示屏：`observe` 指定了非 `foreground` 窗口时，动作按后台窗口模式执行（只用 UIA，禁用坐标/按键/键盘）；前台模式下 `display` 切换后后续动作沿用新屏；
- 控件树读不到时（自绘窗口、Electron、游戏画面）才用 `x` / `y` 坐标或截图 + `question`（仅前台模式）；坐标是全局虚拟桌面物理坐标，不是缩放截图里的像素坐标；
- 控件 id 每次 `observe` 都会重新编号，不要跨步复用。

## 配置

| 配置项 | 类型 | 默认 | 说明 |
|--------|------|------|------|
| `mode` | string | `both` | `both` / `agent` / `tools` |
| `agent_provider_id` | string（下拉选择 Provider） | 空 | **GUI 代理模型**：agent 模式用它看屏决策，需要能读图。留空则 agent 模式不可用（不复用全局图片转述模型） |
| `max_steps` | int | `0` | 单个任务最大步数。**0 = 不限**（默认）；设成具体数字可在任务跑飞时止损 |
| `batch_actions` | int | `0` | 每步最多连续执行的动作数。**0 = 不限**（默认，模型一次给几个就执行几个）；同时限制工具 `skydive_act` 的批量上限；设成 1 退回「一步一动作」 |
| `step_timeout` | float | `90` | 单步模型调用超时（秒） |
| `max_image_messages` | int | `12` | agent 模式完整上下文中最多保留的截图消息数；超过后最旧图片替换为文本占位符 `[较早截图已省略]`，最小 1 |
| `default_display` | int | `0` | 默认显示屏：0 = 主屏，1..N = 指定显示屏（编号见 `/skydive displays`，仅本次枚举有效） |

## 安全与限制

- 默认**不动真实鼠标、不抢焦点**：能走 UIA 就绝不发合成输入，这是后台窗口模式的前提。
- 任务运行中鼠标偏移/前台窗口切换/目标窗口被切到前台会暂停并交还控制权；`/skydive resume` 恢复；`/skydive stop` 停止；Esc 双击急停。
- 后台窗口模式（`window` 指定窗口）只用 UIA，无鼠标/键盘回退，不切目标窗到前台。
- agent 模式传完整对话上下文（不摘要）；图片超过 `max_image_messages` 后旧图变占位符；上下文窗口超限时从最旧观察轮次丢弃；非法 JSON 最多尝试 3 次，坏原文会作为历史消息和警告重发。
- 多显示器只抓选中的单块屏，不合并虚拟桌面；切换后本批剩余动作作废并重新看屏；后台窗口模式不支持切换显示屏。
- 依赖仅 `uiautomation`（会带出 `comtypes`），截屏 / 鼠标 / 轮询 / 键盘是纯 ctypes，不需要 `pyautogui` / `mss` / `pywin32`。
- 过程截图存在 AstrBot 插件数据目录 `data/plugin_data/astrbot_plugin_skydive/artifacts/<时间戳>/<随机>/`，不写插件安装目录。
- 目前只支持 Windows 宿主桌面。

## 目录结构

```
main.py             Star 子类：配置、模式门禁、llm_tool 注册、命令、显示屏切换、后台任务回报与取消
skydive_capture.py  GDI 截屏（纯 ctypes）：枚举显示屏、单屏抓图（1280×720 等比 letterbox）、PrintWindow 单窗口抓图
skydive_tree.py     UIA 控件树 dump（线程 DPI 感知、按选中显示屏过滤、全局物理坐标 bbox）
skydive_motor.py    SendInput 鼠标控制（虚拟桌面坐标映射）
skydive_safety.py   SafetyHub 状态机 + TaskSupervisor 任务期轮询监管（接管/暂停/急停）
skydive_act.py      动作分发：UIA 模式优先（含 ScrollPattern），合成输入兜底
skydive_loop.py     代理循环：完整对话上下文 → 截图 data URL → 控件树 → 模型 → JSON 校验重试 → 批量执行 → 变化门控
logo.png            插件图标（AstrBot 仪表盘/插件市场读这个文件名）
```
