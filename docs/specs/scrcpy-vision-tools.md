---
spec: scrcpy-vision-tools
status: active
created: 2026-12-24
updated: 2026-12-26
issues: [34]
adrs: [1]
superseded-by: null
---

# Spec: 基于 scrcpy 的视觉工具组（vision）

本 spec 只写**范围、工具契约和交付计划**。连接与任务的运行模型（通道、线程、生命周期、窗口、回放、线协议）全部由 ADR-0001 决定：[`docs/adr/0001-scrcpy-connection-runtime-model.md`](../adr/0001-scrcpy-connection-runtime-model.md)。两者不一致时以 ADR 为准。

## 定位与边界

- 面向回合制通用 Agent 的 "动作 → 观察窗口 → 变化帧" 闭环，不做端到端实时双工。
- **新增独立的 `vision` 工具组**，不修改任何现有工具。现有 `tools/scrcpy.py`（启动本机 scrcpy GUI 客户端）与本 spec 无关。
- **能力划分**：scrcpy 连接只承担点击、按键、亮灭屏、截图、观察窗口、等稳定。滑动、文本输入、复杂手势继续走 uiautomator2；u2 动作之后的观察同样走本 spec 的工具。
- **剪贴板**：连接具备读写能力（双向 control 通道），但工具层面沿用现有 `read_clipboard` / `write_clipboard`，本 spec 不新增。
- **不提供图像拼图/宫格**，只返回按场景切分的单帧截图路径列表。

## 依赖

optional dependency group `vision`：`av`（H.264 解码）、`numpy`、`scenedetect`（变化检测）。依赖缺失时工具返回 `ToolError`。

内置 scrcpy-server v3.1：`python scripts/fetch_scrcpy_server.py` 下载到 `src/u2mcp/assets/`（gitignore，随包分发）。server 每次启动都会自删 jar，所以每次建连都重新推送（见 ADR 的协议事实）。

## 模块（src/u2mcp/）

| 模块 | 内容 |
|---|---|
| `core/scrcpy_connection.py` | `ScrcpyConnection`：video / control 两个通道线程、`run_task()` 唯一入口、按 serial 的注册表 |
| `core/scrcpy_tasks.py` | `ScrcpyTask` 基类（只管生命周期）、`TaskContext`、`TaskResult`、剪贴板任务 |
| `core/video_tasks.py` | `ScreenshotTask`、`ObserveTask`、`SettleProbeTask`、`FrameStore` |
| `tools/vision_tools.py` | 待实现：vision 工具组 |

## 工具契约（待实现）

Tag 遵循项目双 tag 规则：类别 `vision`，子类 `vision:action` / `vision:observe` / `vision:session`。

| 工具 | 说明 |
|---|---|
| `tap_and_observe(x, y, window=1.5, serial="")` | 像素坐标点击（control 通道）+ 观察窗口 |
| `press_key_and_observe(key, window=1.5, serial="")` | control 通道按键 + 观察窗口 |
| `observe_changes(window=1.5, serial="")` | 纯观察。供 Agent 在任意 u2 动作（`click`、`swipe`、`send_text` …）之后调用 |
| `screenshot`（vision 版） | 当前画面，零等待；返回 WebP 路径 |
| `wait_settled(window=5, quiet_ms=500, serial="")` | 等画面稳定 |
| `screen_power(on, serial="")` | control 通道熄屏 / 亮屏 |
| `vision_session_close(serial="")` | 显式关闭连接（可选） |

输出契约（紧凑文本，禁 Base64）：

```
status: completed | outcome: changed | res: 1080x2400 | changes: 2
* [scene 1 | +0ms | baseline] C:\...\u2mcp\vision\<serial>\<serial>_00_000012_461x1024_baseline_<ts>.webp
* [scene 2 | +420ms | changed] C:\...\u2mcp\vision\<serial>\...
```

- 图像：WebP，最长边默认 1024（工具参数可覆盖），质量 80；每设备目录 200 张 LRU。
- `status` 取值 `completed` / `cancelled` / `failed`；`outcome` 取值 `changed` / `no_change` / `settled` / `blocked_secure_screen` / `captured`。
- 连接在任务中途断开 → `ToolError`，说明动作已发送、结果未知；不自动重试。
- stdio 本地模式返回绝对路径；HTTP 跨机模式本版仅文档说明限制。

## PR 划分

| PR | 内容 | 验收 | 状态 |
|---|---|---|---|
| #36 | 运行模型（ADR-0001）：`ScrcpyConnection`、两个通道线程、任务基类与三个视觉任务、剪贴板任务、回放缓冲；`device` 标记的集成测试 | 单测全绿；`pytest tests/integration -m device` 在模拟器上通过（建连、收帧、按键后观察到变化、外部动作回放、剪贴板往返、存活超过建连截止时间） | merged |
| 下一个 | `tools/vision_tools.py` + tag 注册 + 单测 + `skills/uiautomator2-mcp` 增补 + 两个 README + CHANGELOG | 宏工具在模拟器/真机闭环 | open |
| 可选 | u2 懒加载改造（`devmgr.py` 顶层 import 移入 `try_connect`） | 全量单测通过 | open |

## 明确不做（本版）

- 不修改/删除任何现有工具；`tools/scrcpy.py` 保持原样
- 不做 hybrid controller，不在 scrcpy 上实现滑动 / 文本输入
- 不做音频、录屏、给人看的连续视频流、/ui 面板（另立 spec）
- 不写死性能指标，以可复现的端到端耗时验证

## 变更记录

- 2026-12-24：创建本 spec，按 PR 1–4 划分交付。
- 2026-12-26：原 PR #35（PR 1）与 #36（PR 2）合并为单一 PR #36，分支 `feat/scrcpy-worker` rebase 到 `main`；PR 1、PR 2 的内容随 #36 一起交付。
- 2026-12-26：ADR-0001 与 ADR-0002 合并为一份运行模型 ADR，按在模拟器上核实的协议事实重写。本 spec 随之瘦身：设计内容移交 ADR，只保留范围、工具契约和交付计划。范围调整：复杂手势与文本输入不做，剪贴板沿用现有工具；窗口改为时间驱动，新增回放缓冲与 `device` 集成测试。
- 2026-12-26：#36 以 squash 合入 `main`。合入前按代码评审修正：回放截断的边界、剪贴板回复可能先于任务挂载而被丢弃（新增 `on_attached` 钩子）、动作阶段断连改为抛错；`close_all_connections` 接入 server 关闭流程随工具层 PR 一起交付。`device` 测试只在 Android 16 模拟器上验证过。
