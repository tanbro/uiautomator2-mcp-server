# Spec: 基于 scrcpy 双通道的视觉宏工具（vision 工具组）

> 来源：issue #34（面向通用 Agent 的极速视觉与流式控制内核重构）。
> 本文档是实施规划；全部 PR 合入后可删除本文件。

## 定位与边界

- 面向回合制通用 Agent 的"动作 → 观察窗口 → 多场景截图路径"闭环，不做端到端实时双工。
- **新增独立的 `vision` 工具组**，不修改任何现有工具。现有 `tools/scrcpy.py`（启动本机 scrcpy GUI 客户端）与本 spec 无关，保持不动。
- **不做 hybrid controller**。scrcpy 控制通道（tap/key）与 uiautomator2 各自独立工作；vision 工具组的触控/按键走 scrcpy control，不回落 u2。文本输入等本版不提供（后续如需，另行考虑）。
- ADB 传输复用：`ScrcpySession` 优先从 `devmgr` 已有连接取 `device.adb_device`（`u2.Device.adb_device` 即 adbutils `AdbDevice`，已有 `shell2` 使用先例，见 `tools/device.py:98`）；无 u2 连接时直接 `adbutils.adb.device(serial)` 建立独立连接。这样既共享连接又不必强依赖 u2 初始化。
- **不提供图像拼图/宫格**，只返回按场景切分的单帧截图路径列表。

## 依赖

新增 optional dependency group `vision`（保持 uvx/单文件打包默认体积）：

- `scenedetect`（自带 `opencv-python-headless`、`numpy` 依赖）—— 画面变化检测
- `av`（PyAV）—— H.264 软解码

`pyproject.toml`: `[project.optional-dependencies] vision = [...]`。vision 工具在导入时检测依赖缺失，返回 `ToolError` 提示 `uv tool install ... --extra vision` 或 `uv sync --extra vision`。

`u2mcp.spec`（PyInstaller）暂不打包含 av/cv2（单文件可执行不带 vision extra）；scrcpy-server jar 加入 `datas`。

## 新增模块（src/u2mcp/）

### assets/scrcpy-server

内置 scrcpy-server v3.1 单文件 jar。**jar 是二进制资产，不进 git**：运行 `python scripts/fetch_scrcpy_server.py`（含 sha256 校验）下载到 `src/u2mcp/assets/`。该路径已 gitignore；存在时作为 package data 打进 sdist/wheel（`[tool.setuptools.package-data]`），PyInstaller spec 按存在与否条件加入 `datas`。运行时 `adb push` 到 `/data/local/tmp`，版本在握手后校验。

### core/scrcpy_session.py — ScrcpySession

单设备双通道管理，每 serial 至多一个实例（复用 `devmgr` 风格的按 serial 注册表 + anyio Lock）。

- 建连流程：取 `AdbDevice` → `adb push` server jar → `adb forward` 本地端口 → 打开 video / control 两条 socket → 发送握手（scrcpy protocol）→ 校验 device meta 与 server 版本。
- 守护线程：video socket 拆包 → PyAV 解码为 BGR ndarray → 维护 `_latest_bgr` 与单调递增 `_frame_seq`。仅在解码成功时推进 `_frame_seq`。
- control socket：按 scrcpy-server v3.1 协议封包 `inject_touch` / `inject_keycode` / `set_screen_power`；封包函数为纯函数，逐字节单元测试（含字节序、action code、pointer id）。
- 竞态规避契约：发包前记录当前 `_frame_seq` 为 baseline，返回给上层（sampler 用 baseline 之后的首帧作窗口起点）。
- 断连恢复：socket 读异常时置 session 为 dead，下次工具调用重建；清理 forward 端口。
- 生命周期：引用计数（参照 `devmgr.DeviceEntry.counter`），无人使用且空闲超时后自动关闭；`background.py` 全局任务组内托管。

### core/vision_sampler.py — VisionSampler

- **PySceneDetect 做变化检测**：`scenedetect.ContentDetector`（可插拔阈值参数），输入为 session 推送的新帧（仅帧更新时推进检测器，静止画面不重复喂帧，避免阈值失真）。
- 观察窗口语义：`observe(window, baseline_seq)` → 在 window 秒内收集场景事件；返回 `SceneEvent` 列表（时间偏移、帧、标签 baseline/changed/settled）。
- 连续黑屏熔断：连续全黑帧超过时间阈值且非主动熄屏 → 返回 `blocked_secure_screen` 状态（而非逐帧返回黑图）。
- 落盘：统一缩放后 Pillow 存 WebP；文件名 `{serial}_{session}_{step}_{frame_seq}_{w}x{h}_{tag}_{ts}.webp`；单设备目录 LRU 淘汰。
- stdio 本地模式返回绝对路径；HTTP 跨机模式本版仅文档说明限制，不实现图片路由。

### tools/vision_tools.py — vision 工具组

Tag 体系遵循项目双 tag 规则：类别 `vision`，子类 `vision:session` / `vision:action` / `vision:observe`。

| 工具 | 说明 |
|---|---|
| `tap_and_observe(norm_x, norm_y, window=1.5, serial="")` | 归一化坐标点击（control 通道），记录 baseline → 开观察窗 → 返回场景列表 |
| `swipe_and_observe(x1, y1, x2, y2, duration_ms=300, window=1.5, serial="")` | 归一化坐标滑动（ADB `input swipe`，走 `adb_device`，不占 control 通道） |
| `press_key_and_observe(key, window=1.5, serial="")` | control 通道按键 |
| `observe_changes(window=2.0, serial="")` | 纯观察，无动作 |
| `screen_power(on: bool, serial="")` | control 通道熄屏/亮屏 |
| `vision_session_close(serial="")` | 显式关闭 session（可选） |

输出契约（紧凑文本，禁 Base64）：

```
status: settled | changed: true | res: 540x1200 | coord: 0-1000
* [scene 1 | +0ms | baseline] C:\...\u2mcp\PDKM00_s001_f01_540x1200_baseline_1734764400100.webp
* [scene 2 | +420ms | changed] C:\...\u2mcp\PDKM00_s001_f02_540x1200_changed_1734764400520.webp
```

返回类型遵循 AGENTS.md 工具设计原则：简单标量参数、`Literal` 别名放 `typing.py`、Google docstring、无示例。

## Web 旁观面板（/ui）

**后置，不在本 spec 首版范围。** 实现时需把 `__main__.py` 从 `mcp.run(transport="http")` 改为 uvicorn + `mcp.http_app()` mount 自定义路由，涉及 token 鉴权与 `server.py`，单独开 spec。

## PR 划分（每个 PR 独立可合、可回滚）

| PR | 内容 | 验收 |
|---|---|---|
| #1 | `ScrcpySession`：双通道建连、守护线程解码、`_frame_seq`、control 封包纯函数 + 逐字节单测、断连恢复；server jar 资产 + spec/MANIFEST | 断网/拔线后可重建；封包单测全绿 |
| #2 | `VisionSampler`：PySceneDetect 场景检测、黑屏熔断、WebP 落盘、LRU；`vision` optional extra | 长时间运行无内存/磁盘泄漏（`slow` 标记测试） |
| #3 | `tools/vision_tools.py` 宏工具 + tag 注册 + 单测 + `skills/android-ui-test/SKILL.md` 增补回合制窗口策略章节 | 宏工具在真机闭环（`device` 标记集成测试） |
| #4（可选） | u2 懒加载改造（`devmgr.py` 顶层 import 移入 `try_connect`），减小不装 u2 场景的启动开销 | 全量单测通过 |

## 明确不做（本版）

- 不修改/删除任何现有工具；`tools/scrcpy.py` 保持原样
- 不做 hybrid controller、不做输入法/文本输入宏
- 不做图像拼图/宫格、多设备九宫格
- 不写死性能指标，以可复现端到端耗时验证
- 不实现 /ui 面板与 websocket 流（另立 spec）
