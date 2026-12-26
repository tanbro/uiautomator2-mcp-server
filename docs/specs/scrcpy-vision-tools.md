---
spec: scrcpy-vision-tools
status: active
created: 2026-12-24
updated: 2026-12-26
issues: [34]
adrs: [1]
superseded-by: null
---

# Spec: 基于 scrcpy 双通道的视觉宏工具（vision 工具组）

## 定位与边界

- 面向回合制通用 Agent 的"动作 → 观察窗口 → 多场景截图路径"闭环，不做端到端实时双工。
- **新增独立的 `vision` 工具组**，不修改任何现有工具。现有 `tools/scrcpy.py`（启动本机 scrcpy GUI 客户端）与本 spec 无关，保持不动。
- **不做 hybrid controller**。scrcpy 控制通道（tap/key）与 uiautomator2 各自独立工作；vision 工具组的触控/按键走 scrcpy control，不回落 u2。文本输入等本版不提供（后续如需，另行考虑）。
- ADB 传输复用：`ScrcpyConnection` 优先从 `devmgr` 已有连接取 `device.adb_device`（`u2.Device.adb_device` 即 adbutils `AdbDevice`，已有 `shell2` 使用先例，见 `tools/device.py:98`）；无 u2 连接时直接 `adbutils.adb.device(serial)` 建立独立连接。这样既共享连接又不必强依赖 u2 初始化。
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

### core/scrcpy_connection.py — ScrcpyConnection

> 运行模型的决策依据见 ADR-0001（`docs/adr/0001-scrcpy-connection-runtime-model.md`）。本节与它不一致处以 ADR 为准，待本 spec 瘦身时对齐。

单设备双通道管理，每 serial 至多一个实例（按 serial 注册表 + 每 serial 一把 `anyio.Lock`，registry 用 threading.Lock 只护字典、绝不横跨建连）。公共 API 为 async（AnyIO）。**按通道分界，不按线程分界**：

- **video 通道整体进一个专用 native thread**（见下 `_VideoChannel`），它是持续批量流，收流速率由解码速率经 TCP 反压自然调节；
- **control 通道收敛到一个线程安全的 `_ControlSender`**（有限阻塞模式 socket + 一把 `threading.Lock`）：async 门面的发送经 `to_thread` 落到同一 sender，task 的 `run(ctx)` 同步调用同一 sender——两条路径在同一把锁下 wire 级串行，消息绝不交错。握手残余的 async 读只有 control dummy 的 1 字节 `recv_exact`（非阻塞 + `wait_readable`）；此后 control socket 转为有限阻塞（超时即报错，不为假想的并发把 control 写复杂化）。

adbutils 传输操作（push/spawn/建连）无异步对应物，走 `to_thread.run_sync`；PyAV 解码是 CPU 密集 C 调用（FFmpeg `nogil` 段），随 video 线程执行。建连阶段可在 `connect_timeout` 内重试；**握手为终态**——server 已按对配对通道并消费 dummy 字节，握手失败/超时一律杀掉 server 进程并抛错，绝不重试（避免 wire 失步）。

**`_VideoChannel`（纯 stdlib，内部缝，不进 `__all__`）**：Connection 是**通道管理器**——video 通道即 `_VideoChannel`，control 通道即 `_ControlSender`，二者平行。`_VideoChannel` 自维护 native thread，不 import anyio（硬性纪律）。线程内完成 video socket 全生命周期：dummy/64B 设备名/12B codec 元的握手 → 阻塞 `recv` 循环（frame meta → payload → PyAV 解码）→ `threading.Lock` 下写 `_latest_bgr` 与单调递增 `_frame_seq`（仅在解码成功时推进）。对外只暴露同步的内部控制交互面：`snapshot()`（锁内拷贝 `(frame_seq, ndarray|None)`）、`error` / `dead_reason` / `is_running`、经 `queue.Queue` 的 start/stop 互控。不用 `os.pipe`——stop 的解除阻塞靠 socket `shutdown()`，命令投递 `Queue` 天然线程安全。

**通道模板（未来通道照抄，今天不实现）**：每条批量流通道 = socket 拥有型阻塞线程（握手终态、自 pace 反压、向 task 的对应钩子逐包派发、Windows close/shutdown 纪律全部适用）。audio 通道到来时即 `_AudioChannel` 与 `_VideoChannel` 平行（OPUS/AAC 解码、`audio_source` 选项、向 `on_audio` 派发），到第二个通道实现真实出现时再评估是否抽公共基类——**今天不抽**（video 静止屏幕零发包、audio 恒定码流，idle 模型与帧格式均不同，提前抽象多半抽错）。供给侧已参数化：spawn 选项 `audio` 由构造参数传入（默认 `false`，行为不变）。

**纪律清单**：

1. Windows 下跨线程 `close()` 阻塞中的 `recv` 是未定义行为：`stop()` 只 `shutdown()` + 置标志，video fd 由线程自己 close；
2. `CodecContext` 只在线程内触碰，绝不跨线程共享；
3. worker 不 import anyio（review 硬性检查点）；
4. async 门面禁止触碰 video socket，一切 video 交互经 worker 同步接口或队列；
5. tap/key 经 `_ControlSender` 直写 control socket，**不经队列**——队列只承载对 worker 的编排指令，不为假想的对称性把数据路径塞进去（队列唤醒受 GIL 调度尾延迟影响，直写是几十 µs；sender 的锁串行化 async 门面与 task 两条路径）。
6. **worker 所有权从 socket 移交开始**：移交之前的一切（ensure jar / spawn / 两条通道建立）是供给（provisioning），归属 `start()` 经 to_thread 调 adbutils——它们是一次性有界操作，不具 worker 服务的"持续流"特征；video socket 在 `_open_channels` 返回之前不存在，纪律 4 不受限于此。

- 建连流程：取 `AdbDevice` → **stat-then-push** server jar：`_ensure_server_jar(adb)` 先 `adb.sync.exists(REMOTE_JAR_PATH)`（设备端 STAT，~一次 RTT），存在即跳过 push——路径内嵌版本号（升级即换路径）+ jar 内容由 fetch 脚本 sha256 钉死 + `u2mcp/` 子目录与桌面版 scrcpy 隔离，三者共同保证"存在即正确"，故可信任存在性；**禁止用进程内"已推过"内存缓存替代**（设备重启/换机/手动清理场景会拿着 flag 失败，stat 无状态自校验）→ 经 adb transport 直连 `localabstract:scrcpy`（**不用 `adb forward`**，无需端口清理）→ 打开 video / control 两条 socket（`tunnel_forward` + 每条 socket 消费 1 字节 dummy）→ 读 64B device meta + 12B codec meta。
- **scid 隔离**：每 session 生成随机 u32 `scid`，spawn 参数携带，通道连接目标为唯一抽象名 `socket_name(scid)` = `scrcpy_{scid:08x}`——消除固定抽象名 `scrcpy` 下的两类问题：(a) 上轮 session 残留 server 的退出窗口竞态；(b) 多 MCP 进程（stdio + HTTP 并存）或桌面 scrcpy 同时用同一设备时，新 server bind 撞名退出、通道误连**他人 server** 造成 wire 混沌。scid 后物理隔离，多实例天然成立，不再依赖 connect 重试兜底。
- **异步桥**：`wait_for_frame(after_seq, timeout) -> (seq, frame)`，async 侧 ~5ms 轮询 worker 的无拷贝 `seq()`、命中才拷帧（5ms 精度对 33ms 帧间隔可接受，CPU 为零，不引入 `MemoryObjectStream` 等跨调度器原语）。PR 2 引入 Task 层后降级为门面内部细节（见"Connection / Task 分层"节）。
- control socket：按 scrcpy-server v3.1 协议封包 `inject_touch` / `inject_keycode` / `set_screen_power`；封包函数为纯函数，逐字节单元测试（含字节序、action code、pointer id、u16 定点压力 `f*2^16` 截断、i64 帧头符号位标志）。
- **竞态规避契约（PR 2 实现处）**：`tap` / `press_key` / `set_screen_power` 返回发包前采样的 `_frame_seq` 作为 baseline——时序约束（先读后发）由接口自身消解，调用方不可能用错。sampler 用 baseline 之后的首帧作窗口起点。
- **测试面**：worker 的视频路径全部同步可测——测试线程喂 `socketpair` 字节、经队列发命令、断言 `snapshot()` / `error`；无 event loop、无协程时序。握手失败、流禁用（`codec_id < 0`）、EOF、坏帧头均为对 `worker.error` 的同步断言。
- 断连恢复：video 读异常（worker 线程退出并记录 `dead_reason`）或 control 发送失败均使 connection 失效，下次 `get_scrcpy_connection()` 调用重建。
- 生命周期：scrcpy 编码端只在屏幕内容变化时产帧，静止画面零解码零唤醒，idle 成本仅是一条休眠连接 + 解码器内存。**注意：audio 通道一旦开启此推论失效**——音频是恒定码流，解码线程持续运转，开 audio 的连接必须有引用计数/空闲超时兜底（PR 3 输入）。**PR 3 接入工具时**再实现引用计数与空闲超时自动关闭；当前由 registry 显式 `close_*` 管理。
- server 版本校验：当前版本由命令行参数单向钉死（jar 资产与 `SCRCPY_SERVER_VERSION` 同源）；握手后的双向版本校验作为 PR 2 增强项。
- 性能基准（PR 2 验收，`slow` 标记）：合成 1080p H.264 码流（或真机 payload 回放）实测 `_decode_payload` 每帧耗时与 GIL 占空比，把"30 fps 跟得上"（估算单核利用率 10–25%、GIL 占空比 <1%）变成仓库里的数字。若将来 4K/60fps 不足，解法是 FFmpeg 多线程解码参数（PyAV `thread_count`），不是跨进程。

### Connection / Task 分层（PR 2 实施设计）

PR 1 落地了 Connection 内核（`_VideoChannel` 线程 + 门面）。PR 2 在其上引入**抽象 Task 层**：Connection 固化不变，每个具体 MCP 能力实现为处理解码后视频流的 Task 子类——**新功能 = 扩 Task 类型，Connection 一行不动**。

#### 分层与归属

物理事实决定归属：H.264 解码是有状态的连续过程（参考帧队列不可暂停、不可按任务切段、不可跨线程移交），码流到达也不由任务决定——这两者**必然常驻**；帧分发之后的一切都是**语义可变**的，归 Task。

```mermaid
flowchart TB
    subgraph tools["MCP 工具（PR 3）"]
        T["tap_and_observe / observe_changes / …"]
    end
    subgraph facade["ScrcpyConnection 门面（async）"]
        F1["run_task(task, timeout)：run(ctx) → 按截止轮询 result"]
        F2["per-serial async lock —— 任务级串行化"]
        F3["供给编排 / registry / 生命周期卫生"]
        F4["control: tap / press_key / set_screen_power（经 _ControlSender，返回 baseline）"]
    end
    subgraph conn["Connection —— _VideoChannel 线程（固化，长活 = 与 server 的连接期）"]
        C1["常驻循环：recv 码流 → H.264 解码 → 帧分发"]
        C2["命令队列：start / stop / submit_task（词表随需求扩展）"]
        C3["snapshot：最新帧 + frame_seq（无任务时的最小原语）"]
    end
    subgraph task["ScrcpyTask（抽象 → 扩展点，PR 2）"]
        K0["run(ctx)：控制相——tap 等动作；Control-only 任务在此完成"]
        K1["ObserveTask：ContentDetector + 变化帧 WebP + SceneEvent 列表"]
        K2["ScreenshotTask：baseline 后首帧 → 编码 → 路径"]
        K3["SettleProbeTask：连续 N 帧无变化 → settled"]
    end
    T --> F1
    F2 --> C2
    F4 -. control socket 直写，不经队列 .-> C2
    C1 -->|"活跃 task 存在时逐帧派发（零拷贝）"| K1
    C1 -.->|"无任务：仅更新 snapshot"| C3
```

#### ScrcpyTask 抽象契约

Task 是**一次 agent 动作**的抽象（action in → `TaskResult` out），**不假设视频**：scrcpy 能力面是 video / audio / control 任意组合——截图 = 纯 V，tap-then-observe = Control + V，注入文本 + 读剪贴板 = 纯 Control（根本不碰码流）。

```python
class ScrcpyTask(ABC):
    def run(self, ctx: TaskContext) -> None: ...  # 控制相，提交时调一次：ctx.send() 发 control、
                                                  #   ctx.baseline()/video_size() 读流状态；
                                                  #   Control-only 任务在此完成并 _finish
    def on_frame(self, seq, frame) -> None: ...   # video 通道入站钩子，解码循环直供逐帧；默认 no-op
    def on_audio(self, seq, packet) -> None: ...  # audio 通道入站钩子（_AudioChannel 到来时派发）；默认 no-op
    def on_message(self, message) -> None: ...    # control 通道入站钩子（剪贴板变更等设备消息）；默认 no-op
    def expired(self, now: float) -> bool: ...    # 窗口截止（时间驱动）
    def finished(self) -> bool: ...               # 任务自判完成（如截图命中）
    def result(self) -> TaskResult: ...           # 事件 / WebP 路径 / 状态
```

- **单活跃 task**：Connection 一次只向一个 task 派发；并发由门面 per-serial lock 串行化——回合制使用天然够用，也避免一帧多份 6MB 拷贝。
- **控制相对 task 开放**：`run(ctx)` 经共享 `_ControlSender` 发 control 消息，与门面 `tap` 同锁同 wire；`run` 保持简短（编码好的 control 发送），等帧逻辑属于 `on_frame`。
- **task 不碰 av**：task 只见解码后的 `ndarray + seq`；PyAV 状态留在 Connection。"task 处理 av stream" 的精确含义是处理**解码后的流**。
- **task 纯逻辑、同步可测**：不 import anyio，不做网络动作；喂 `TaskContext` stub + 合成帧序列即可完整断言一个 task 的检测/编码/事件行为（继承 worker 的同步测试面）。
- **窗口内的帧连续性由分发机制保证**：task 活跃期间看到的是解码循环直供的每一帧，一帧不漏——`ContentDetector` 不再有轮询抽稀失真；窗与窗之间不做检测（检测是窗口内的语义，不是流的语义）。

#### 一次 tap_and_observe 的时序

```mermaid
sequenceDiagram
    participant Tool as MCP 工具
    participant Facade as ScrcpyConnection（async）
    participant Conn as Connection 线程
    participant Task as ObserveTask

    Tool->>Facade: tap(x, y)
    Facade->>Facade: 采样 baseline（发包前）
    Facade->>Conn: control socket 直写 tap（DOWN+UP 单次 64B）
    Facade-->>Tool: baseline
    Tool->>Facade: run_task(ObserveTask(baseline, window, threshold), timeout)
    Facade->>Conn: submit_task 命令
    loop 解码循环（每帧）
        Conn->>Conn: recv → H.264 decode
        Conn->>Task: on_frame(seq, frame)（零拷贝派发）
        Task->>Task: ContentDetector 判定 → 变化帧 Pillow 存 WebP → 记录 SceneEvent
    end
    Task->>Conn: expired/finished → 摘除任务
    Facade->>Conn: 轮询 task.result()
    Facade-->>Tool: SceneEvent 列表（路径 + 标签 + 偏移）
```

#### 语义保留（原 VisionSampler 规划中不变的部分）

- 变化检测：`scenedetect.ContentDetector`，阈值参数由工具经 Task 构造参数传入；静止画面不重复产出事件。
- 黑屏熔断：Task 内连续全黑帧超过时间阈值且非主动熄屏 → 结果标记 `blocked_secure_screen`（而非逐帧返回黑图）。
- 落盘：Pillow 存 WebP；文件名 `{serial}_{session}_{step}_{frame_seq}_{w}x{h}_{tag}_{ts}.webp`；单设备目录 LRU 淘汰（淘汰决策在任务收尾/门面，删除动作 worker 或 to_thread 执行）；落盘为临时文件 + 原子 rename，停机不产半张图。
- stdio 本地模式返回绝对路径；HTTP 跨机模式本版仅文档说明限制，不实现图片路由。
- `wait_for_frame` 降级为门面内部细节（截图类 Task 的实现原语），不再是工具/sampler 的公共接口。

#### 模块落点

不新增 `core/vision_sampler.py`，Task 层拆两个文件：`core/scrcpy_tasks.py`（ScrcpyTask ABC、TaskContext、TaskResult/SceneEvent、ControlSender Protocol——通道无关，纯 stdlib）与 `core/video_tasks.py`（视觉任务：FrameStore、SceneDetector/ContentDetectorAdapter、Observe/Screenshot/SettleProbe——numpy/scenedetect/Pillow 惰性导入）；门面为 `core/scrcpy_connection.py`（`ScrcpyConnection` + `run_task()`）。原 PR 2 的 worker 重构已提前落地（见 `feat/scrcpy-worker`）。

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

| PR | 内容 | 验收 | 状态 |
|---|---|---|---|
| #1 | `ScrcpyConnection`：双通道建连、守护线程解码、`_frame_seq`、control 封包纯函数 + 逐字节单测、断连恢复；server jar 资产 + spec/MANIFEST | 断网/拔线后可重建；封包单测全绿 | in progress（随 PR #36） |
| #2 | Connection/Task 层（见"Connection / Task 分层"节）：`ScrcpyTask` 抽象（含 run(ctx) 控制相与 TaskContext）+ `ObserveTask`/`ScreenshotTask` 视觉任务（PySceneDetect 场景检测、黑屏熔断、WebP 落盘、LRU）+ 门面 `run_task()`；`vision` optional extra（+scenedetect） | 长时间运行无内存/磁盘泄漏（`slow` 标记测试）；解码基准（`slow`）；task 同步测试面全绿 | in progress（随 PR #36） |
| #3 | `tools/vision_tools.py` 宏工具 + tag 注册 + 单测 + `skills/android-ui-test/SKILL.md` 增补回合制窗口策略章节 | 宏工具在真机闭环（`device` 标记集成测试） | open |
| #4（可选） | u2 懒加载改造（`devmgr.py` 顶层 import 移入 `try_connect`），减小不装 u2 场景的启动开销 | 全量单测通过 | open |

## 明确不做（本版）

- 不修改/删除任何现有工具；`tools/scrcpy.py` 保持原样
- 不做 hybrid controller、不做输入法/文本输入宏
- 不做图像拼图/宫格、多设备九宫格
- 不写死性能指标，以可复现端到端耗时验证
- 不实现 /ui 面板与 websocket 流（另立 spec）

## 变更记录

- 2026-12-24：创建本 spec，按 PR 1–4 划分交付。
- 2026-12-26：原 PR #35（PR 1）与 #36（PR 2）合并为单一 PR #36，分支 `feat/scrcpy-worker` rebase 到 `main`；PR 1、PR 2 的内容随 #36 一起交付。
- 2026-12-26：ADR-0001 与 ADR-0002 合并为一份运行模型 ADR（`docs/adr/0001-scrcpy-connection-runtime-model.md`），按在模拟器上核实的协议事实重写；原 ADR-0002 的修复改为随 #36 实现。
