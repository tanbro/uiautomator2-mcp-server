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

`pyproject.toml`: `[project.optional-dependencies] vision = ["av", "numpy"]`（PyAV 15 不再自带 numpy，而 `frame.to_ndarray` 运行时需要）。依赖缺失时工具返回 `ToolError`（不含安装指引，保持报错精简）。

CI 与打包：static-check job 以 `uv sync --dev --extra vision` 安装可选依赖供静态分析；release 的 PyInstaller 构建同样先装 `vision` extra 并 fetch jar，spec 中将 `av`/`numpy` 声明为 `hiddenimports`（函数内 / `TYPE_CHECKING` 导入静态扫描不可见）。

## 新增模块（src/u2mcp/）

### assets/scrcpy-server

内置 scrcpy-server v3.1 单文件 jar。**jar 是二进制资产，不进 git**：运行 `python scripts/fetch_scrcpy_server.py`（含 sha256 校验）下载到 `src/u2mcp/assets/`。该路径已 gitignore；存在时作为 package data 打进 sdist/wheel（`[tool.setuptools.package-data]`），PyInstaller spec 按存在与否条件加入 `datas`。运行时 `adb push` 到 `/data/local/tmp`，版本在握手后校验。

### core/scrcpy_session.py — ScrcpySession

> 决策依据见 ADR-0001（`docs/adr/0001-scrcpy-video-channel-owns-a-dedicated-blocking-thread.md`）；本节是其落地细节。

单设备双通道管理，每 serial 至多一个实例（按 serial 注册表 + 每 serial 一把 `anyio.Lock`，registry 用 threading.Lock 只护字典、绝不横跨建连）。公共 API 为 async（AnyIO）。**按通道分界，不按线程分界**：

- **video 通道整体进一个专用 native thread**（见下 `_VideoWorker`），它是持续批量流，收流速率由解码速率经 TCP 反压自然调节；
- **control 通道留在事件循环**，async 直写：收发以最细粒度包装为 `recv_exact` / `sendall` 原语（基于 `anyio.wait_readable` / `wait_writable`，socket 为非阻塞模式，传输失败统一抛 `ScrcpyError`）。

adbutils 传输操作（push/spawn/建连）无异步对应物，走 `to_thread.run_sync`；PyAV 解码是 CPU 密集 C 调用（FFmpeg `nogil` 段），随 video 线程执行。建连阶段可在 `connect_timeout` 内重试；**握手为终态**——server 已按对配对通道并消费 dummy 字节，握手失败/超时一律杀掉 server 进程并抛错，绝不重试（避免 wire 失步）。

**`_VideoWorker`（纯 stdlib，内部缝，不进 `__all__`）**：自维护 native thread，不 import anyio（硬性纪律）。线程内完成 video socket 全生命周期：dummy/64B 设备名/12B codec 元的握手 → 阻塞 `recv` 循环（frame meta → payload → PyAV 解码）→ `threading.Lock` 下写 `_latest_bgr` 与单调递增 `_frame_seq`（仅在解码成功时推进）。对外只暴露同步的内部控制交互面：`snapshot()`（锁内拷贝 `(frame_seq, ndarray|None)`）、`error` / `dead_reason` / `is_running`、经 `queue.Queue` 的 start/stop 互控。不用 `os.pipe`——stop 的解除阻塞靠 socket `shutdown()`，命令投递 `Queue` 天然线程安全。

**纪律清单**：

1. Windows 下跨线程 `close()` 阻塞中的 `recv` 是未定义行为：`stop()` 只 `shutdown()` + 置标志，video fd 由线程自己 close；
2. `CodecContext` 只在线程内触碰，绝不跨线程共享；
3. worker 不 import anyio（review 硬性检查点）；
4. async 门面禁止触碰 video socket，一切 video 交互经 worker 同步接口或队列；
5. tap/key 直写 control socket，**不经队列**——队列只承载对 worker 的编排指令，不为假想的对称性把数据路径塞进去（队列唤醒受 GIL 调度尾延迟影响，直写是几十 µs）。
6. **worker 所有权从 socket 移交开始**：移交之前的一切（ensure jar / spawn / 两条通道建立）是供给（provisioning），归属 `start()` 经 to_thread 调 adbutils——它们是一次性有界操作，不具 worker 服务的"持续流"特征；video socket 在 `_open_channels` 返回之前不存在，纪律 4 不受限于此。

- 建连流程：取 `AdbDevice` → **stat-then-push** server jar：`_ensure_server_jar(adb)` 先 `adb.sync.exists(REMOTE_JAR_PATH)`（设备端 STAT，~一次 RTT），存在即跳过 push——路径内嵌版本号（升级即换路径）+ jar 内容由 fetch 脚本 sha256 钉死 + `u2mcp/` 子目录与桌面版 scrcpy 隔离，三者共同保证"存在即正确"，故可信任存在性；**禁止用进程内"已推过"内存缓存替代**（设备重启/换机/手动清理场景会拿着 flag 失败，stat 无状态自校验）→ 经 adb transport 直连 `localabstract:scrcpy`（**不用 `adb forward`**，无需端口清理）→ 打开 video / control 两条 socket（`tunnel_forward` + 每条 socket 消费 1 字节 dummy）→ 读 64B device meta + 12B codec meta。
- **scid 隔离**：每 session 生成随机 u32 `scid`，spawn 参数携带，通道连接目标为唯一抽象名 `socket_name(scid)` = `scrcpy_{scid:08x}`——消除固定抽象名 `scrcpy` 下的两类问题：(a) 上轮 session 残留 server 的退出窗口竞态；(b) 多 MCP 进程（stdio + HTTP 并存）或桌面 scrcpy 同时用同一设备时，新 server bind 撞名退出、通道误连**他人 server** 造成 wire 混沌。scid 后物理隔离，多实例天然成立，不再依赖 connect 重试兜底。
- **异步桥**：`wait_for_frame(after_seq, timeout)`，async 侧 ~5ms 轮询 `snapshot()` 的 seq（5ms 精度对 33ms 帧间隔可接受，CPU 为零，不引入 `MemoryObjectStream` 等跨调度器原语）。
- control socket：按 scrcpy-server v3.1 协议封包 `inject_touch` / `inject_keycode` / `set_screen_power`；封包函数为纯函数，逐字节单元测试（含字节序、action code、pointer id、u16 定点压力 `f*2^16` 截断、i64 帧头符号位标志）。
- **竞态规避契约（PR 2 实现处）**：`tap` / `press_key` / `set_screen_power` 返回发包前采样的 `_frame_seq` 作为 baseline——时序约束（先读后发）由接口自身消解，调用方不可能用错。sampler 用 baseline 之后的首帧作窗口起点。
- **测试面**：worker 的视频路径全部同步可测——测试线程喂 `socketpair` 字节、经队列发命令、断言 `snapshot()` / `error`；无 event loop、无协程时序。握手失败、流禁用（`codec_id < 0`）、EOF、坏帧头均为对 `worker.error` 的同步断言。
- 断连恢复：video 读异常（worker 线程退出并记录 `dead_reason`）或 control 发送失败均使 session 失效，下次 `get_scrcpy_session()` 调用重建。
- 生命周期：scrcpy 编码端只在屏幕内容变化时产帧，静止画面零解码零唤醒，idle 成本仅是一条休眠连接 + 解码器内存。**PR 3 接入工具时**再实现引用计数与空闲超时自动关闭；当前由 registry 显式 `close_*` 管理。
- server 版本校验：当前版本由命令行参数单向钉死（jar 资产与 `SCRCPY_SERVER_VERSION` 同源）；握手后的双向版本校验作为 PR 2 增强项。
- 性能基准（PR 2 验收，`slow` 标记）：合成 1080p H.264 码流（或真机 payload 回放）实测 `_decode_payload` 每帧耗时与 GIL 占空比，把"30 fps 跟得上"（估算单核利用率 10–25%、GIL 占空比 <1%）变成仓库里的数字。若将来 4K/60fps 不足，解法是 FFmpeg 多线程解码参数（PyAV `thread_count`），不是跨进程。

### core/vision_sampler.py — VisionSampler

- **PySceneDetect 做变化检测**：`scenedetect.ContentDetector`（可插拔阈值参数），输入来自 `session.wait_for_frame(baseline, timeout)` 逐帧拉取（经 ~5ms 轮询桥），按 `_frame_seq` 连续性感知跳帧；静止画面不重复喂帧，避免阈值失真。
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
| #2 | `VisionSampler`：PySceneDetect 场景检测、黑屏熔断、WebP 落盘、LRU；video reader 重构为 `_VideoWorker` 专用线程（见纪律清单）+ `wait_for_frame` 桥 + 动作方法返回 baseline + jar stat-then-push（`_ensure_server_jar`）；`vision` optional extra | 长时间运行无内存/磁盘泄漏（`slow` 标记测试）；解码基准（`slow`） |
| #3 | `tools/vision_tools.py` 宏工具 + tag 注册 + 单测 + `skills/android-ui-test/SKILL.md` 增补回合制窗口策略章节 | 宏工具在真机闭环（`device` 标记集成测试） |
| #4（可选） | u2 懒加载改造（`devmgr.py` 顶层 import 移入 `try_connect`），减小不装 u2 场景的启动开销 | 全量单测通过 |

## 明确不做（本版）

- 不修改/删除任何现有工具；`tools/scrcpy.py` 保持原样
- 不做 hybrid controller、不做输入法/文本输入宏
- 不做图像拼图/宫格、多设备九宫格
- 不写死性能指标，以可复现端到端耗时验证
- 不实现 /ui 面板与 websocket 流（另立 spec）
