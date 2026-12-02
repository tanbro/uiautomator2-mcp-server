# Connecting MCP Clients / 连接 MCP 客户端

English | [中文](#中文)

---

Every MCP client connects to this server in one of the same two ways — either you give it a **command to launch**, or you give it a **URL to connect to**. This page explains those two methods; below is a list of popular clients with a pointer to where each one asks for it.

## Method 1: stdio — give the client a command

The client launches the server as a local subprocess. Paste this command wherever your client asks for the server command:

```bash
uvx uiautomator2-mcp-server stdio
```

If you installed the package (`uv tool install` / `pipx install`), the command is simply:

```bash
u2mcp stdio
```

**Prerequisites** (both commands):

- [`uv`](https://docs.astral.sh/uv/) installed (for `uvx`)
- `adb` in PATH — see the [README](../README.md#prerequisites)
- Android device connected with USB debugging enabled

> **Windows tip:** some desktop clients launch processes without your shell's PATH and fail with "uvx not found". If that happens, use the full path, e.g. `%USERPROFILE%\.local\bin\uvx.exe` (install location may vary).

## Method 2: HTTP — give the client a URL

Start the server yourself:

```bash
uvx uiautomator2-mcp-server http -H 0.0.0.0 -p 8000
```

Then point your client at:

```text
http://localhost:8000/mcp
```

Use HTTP mode when:

- the agent runs on a different machine than the phone (e.g. a home server running OpenClaw/Hermes, phone attached elsewhere)
- multiple clients should share one server instance
- the client only supports remote MCP servers (e.g. ChatGPT connectors)

**Authentication:** auth is on by default — the server verifies the `Authorization: Bearer <token>` HTTP header on every request. At startup a random token is generated and printed; set a fixed one with `--token YOUR_SECRET`, or disable verification with `--no-auth` (only on trusted networks). In your client, put the token in its token/auth-token field, or add the header `Authorization: Bearer <token>`.

## Optional: install the companion agent skill

Agents that support skills (OpenClaw, Hermes, WorkBuddy, Claude Code, …) work noticeably better with the companion skill [`skills/uiautomator2-mcp/SKILL.md`](../skills/uiautomator2-mcp/SKILL.md) from this repository: it teaches the connect → look → act → verify loop, element location via XPath instead of raw coordinates, and device troubleshooting. Copy the `skills/uiautomator2-mcp/` directory into your agent's skills folder after connecting the server.

## Where each client asks for it

| Client | Where to configure | Notes |
|---|---|---|
| Codex (CLI & IDE extension) | `codex mcp add` or `~/.codex/config.toml` `[mcp_servers.<name>]` — [docs](https://developers.openai.com/codex/mcp) | stdio (`command`) or streamable HTTP (`url`); bearer token via `bearer_token_env_var` or `http_headers` |
| OpenClaw | Control UI: Settings → MCP → Add server, or `openclaw mcp add` — [docs](https://docs.openclaw.ai/tools/mcp) | Stdio, Streamable HTTP, or SSE; config key `mcp.servers`; verify with `openclaw mcp doctor <name> --probe` |
| Hermes Agent | `mcp_servers` in `~/.hermes/config.yaml` — [docs](https://hermes-agent.nousresearch.com/docs/user-guide/features/mcp) | stdio (`command`/`args`) or HTTP (`url`/`headers`); reload with `/reload mcp` |
| Claude Desktop | `claude_desktop_config.json` — [quickstart](https://modelcontextprotocol.io/quickstart/user) | macOS: `~/Library/Application Support/Claude/`, Windows: `%APPDATA%\Claude\` |
| Antigravity | Settings → Customizations → Installed MCP Servers → Add MCP — [docs](https://antigravity.google/docs/mcp) | `mcp_config.json` (`mcpServers` map): stdio (`command`) or remote (`serverUrl` + `headers`) |
| Trae | Settings → MCP → Add → 手动添加 (paste JSON) — [docs](https://docs.trae.cn/ide/add-mcp-servers) | stdio (`command`/`args`/`env`) or HTTP (`url`/`headers`); project-level `.trae/mcp.json`; docs recommend NPX/UVX |
| WorkBuddy | 左侧边栏「专家·技能·连接器」→ 右上角「自定义连接器」 — [官方文档](https://www.workbuddy.cn/docs/workbuddy/From-Beginner-to-Expert-Guide/Function-Description/Connector) | 通过自定义连接器安装 MCP 服务 |
| DeepSeek Harness | [Official MCP docs](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/mcp/mcp-client/README.zh.md) | No GUI; add one official `@deepseek-ai/dsh-mcp-client` config entry per server: stdio via `command`/`args`, HTTP via `url` |
| Other clients | Your client's MCP documentation | Anything that speaks MCP works |

## CLI coding agents (one-liner)

If you use a terminal agent, no tutorial needed:

```bash
claude mcp add android -- uvx uiautomator2-mcp-server stdio
codex mcp add android -- uvx uiautomator2-mcp-server stdio
gemini mcp add android -- uvx uiautomator2-mcp-server stdio
```

---

# 中文

[English](#connecting-mcp-clients--连接-mcp-客户端) | 中文

---

所有 MCP 客户端接入本服务器的方式都一样，只有两种：给它一个**启动命令**，或者给它一个 **URL**。本页先讲这两种方法，末尾列出常见客户端在哪里填写。

## 方式一：stdio — 填启动命令

客户端会把服务器作为本地子进程启动。在客户端要求填写服务器命令的地方，填：

```bash
uvx uiautomator2-mcp-server stdio
```

如果已安装本包（`uv tool install` / `pipx install`），直接填：

```bash
u2mcp stdio
```

**前提条件**（两种方式通用）：

- 已安装 [`uv`](https://docs.astral.sh/uv/)（使用 `uvx`）
- `adb` 在 PATH 中 — 见 [README](../README.zh-CN.md#前提条件)
- Android 设备已连接且开启 USB 调试

> **Windows 提示：** 部分桌面客户端启动子进程时不继承 shell 的 PATH，可能报"找不到 uvx"。此时请填完整路径，例如 `%USERPROFILE%\.local\bin\uvx.exe`（安装位置可能不同）。

## 方式二：HTTP — 填 URL

先自行启动服务器：

```bash
uvx uiautomator2-mcp-server http -H 0.0.0.0 -p 8000
```

然后在客户端填：

```text
http://localhost:8000/mcp
```

适合用 HTTP 模式的场景：

- agent 和手机不在同一台机器上（例如 OpenClaw/Hermes 跑在家里服务器上，手机接在别处）
- 多个客户端共享同一个服务器实例
- 客户端只支持远程 MCP 服务器（例如 ChatGPT 的 connector）

**认证：** 默认开启认证——服务器对每个请求校验 `Authorization: Bearer <token>` 请求头。启动时会生成随机 token 并打印；可用 `--token YOUR_SECRET` 指定固定 token，或用 `--no-auth` 关闭验证（仅限可信网络）。在客户端把 token 填到其 token/auth-token 字段，或添加请求头 `Authorization: Bearer <token>`。

## 可选：安装配套 agent skill

支持 skills 的 agent（OpenClaw、Hermes、WorkBuddy、Claude Code 等）配合本仓库自带的 [`skills/uiautomator2-mcp/SKILL.md`](../skills/uiautomator2-mcp/SKILL.md) 效果会好很多：它教会 agent "连接 → 查看 → 操作 → 验证" 的循环、用 XPath 而不是裸坐标定位元素，以及设备故障排查。接上服务器后，把 `skills/uiautomator2-mcp/` 目录复制到你 agent 的 skills 文件夹即可。

## 各客户端在哪里填

| 客户端 | 配置入口 | 说明 |
|---|---|---|
| Codex（CLI 和 IDE 扩展） | `codex mcp add` 或 `~/.codex/config.toml` 的 `[mcp_servers.<name>]` — [官方文档](https://developers.openai.com/codex/mcp) | stdio（`command`）或 streamable HTTP（`url`）；bearer token 用 `bearer_token_env_var` 或 `http_headers` |
| DeepSeek Harness | [官方 MCP 文档](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/mcp/mcp-client/README.zh.md) | 无图形界面；在配置文件中为每个服务器添加一条官方 `@deepseek-ai/dsh-mcp-client` 配置项：stdio 填 `command`/`args`，HTTP 填 `url` |
| WorkBuddy | 左侧边栏「专家·技能·连接器」→ 右上角「自定义连接器」 — [官方文档](https://www.workbuddy.cn/docs/workbuddy/From-Beginner-to-Expert-Guide/Function-Description/Connector) | 通过自定义连接器安装 MCP 服务（配置方式与 MCP 配置类似） |
| OpenClaw | Control UI：Settings → MCP → Add server，或 `openclaw mcp add` — [文档](https://docs.openclaw.ai/tools/mcp) | Stdio、Streamable HTTP 或 SSE；配置键 `mcp.servers`；用 `openclaw mcp doctor <name> --probe` 验证 |
| Hermes Agent | `~/.hermes/config.yaml` 的 `mcp_servers` — [文档](https://hermes-agent.nousresearch.com/docs/user-guide/features/mcp) | stdio（`command`/`args`）或 HTTP（`url`/`headers`）；改完 `/reload mcp` |
| Claude Desktop | `claude_desktop_config.json` — [快速开始](https://modelcontextprotocol.io/quickstart/user) | macOS：`~/Library/Application Support/Claude/`；Windows：`%APPDATA%\Claude\` |
| Antigravity | Settings → Customizations → Installed MCP Servers → Add MCP — [文档](https://antigravity.google/docs/mcp) | `mcp_config.json`（`mcpServers` 映射）：stdio（`command`）或远程（`serverUrl` + `headers`） |
| Trae | 设置 → MCP → 添加 → 手动添加（粘贴 JSON） — [官方文档](https://docs.trae.cn/ide/add-mcp-servers) | stdio（`command`/`args`/`env`）或 HTTP（`url`/`headers`）；项目级 `.trae/mcp.json`；官方提示优先使用 NPX/UVX |
| 其他客户端 | 该客户端的 MCP 文档 | 任何支持 MCP 的客户端都可以 |

## 命令行编程 agent（一行命令）

使用终端类 agent 的用户不需要教程：

```bash
claude mcp add android -- uvx uiautomator2-mcp-server stdio
codex mcp add android -- uvx uiautomator2-mcp-server stdio
gemini mcp add android -- uvx uiautomator2-mcp-server stdio
```
