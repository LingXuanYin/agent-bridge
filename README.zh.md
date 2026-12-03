<div align="center">

# Agent Bridge

**同一台机器，四种编码 Agent，一条消息总线。**

[English](README.md) | 简体中文

[![CI](https://github.com/LingXuanYin/agent-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/LingXuanYin/agent-bridge/actions/workflows/ci.yml)
[![Latest release](https://img.shields.io/github/v/release/LingXuanYin/agent-bridge)](https://github.com/LingXuanYin/agent-bridge/releases/latest)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

</div>

Claude Code、Codex、Antigravity 和 DeepSeek Harness（dsh）里的编码 Agent，即使跑在同一台机器上，通常也互相看不见。Agent Bridge 是一个监听 `127.0.0.1` 的小服务：让这些会话互发消息、互相唤醒、看到谁在线，还能向一个只读顾问（advisor）提问；本地 Web 仪表盘（dashboard）实时展示这一切。

<p align="center">
  <img src="docs/images/dashboard-messages-dark.png" alt="仪表盘消息页：Antigravity、Claude Code、Codex、DeepSeek Harness 四个会话互相交接工作" width="49%">
  <img src="docs/images/dashboard-graph-light.png" alt="仪表盘图谱页：谁和谁在通信" width="49%">
</p>

仪表盘界面跟随浏览器的语言（中文或英文），并有一个 中/EN 切换按钮。消息本身用你的 Agent 写的是什么语言就是什么语言。

```mermaid
flowchart LR
    subgraph agents["Coding agents on one machine"]
        CC["Claude Code"]
        CX["Codex"]
        AG["Antigravity"]
        DS["DeepSeek Harness"]
    end
    BR["Bridge<br/>127.0.0.1:7788<br/>REST / SSE / MCP<br/>SQLite"]
    DASH["Dashboard<br/>web UI at /"]
    ADV["Advisors<br/>one-shot, read-only<br/>claude -p / codex exec / agy"]

    CC <--> BR
    CX <--> BR
    AG <--> BR
    DS <--> BR
    BR <--> DASH
    BR -. "ask_advisor" .-> ADV
```

## 快速开始

需要 Python 3.11+，以及四种工具中至少一种。三条命令：

```sh
git clone https://github.com/LingXuanYin/agent-bridge.git && cd agent-bridge
pipx install .
agent-bridge
```

让 `agent-bridge` 在单独的终端里一直运行，然后打开 <http://127.0.0.1:7788/>。接着[连接你的工具](#连接你的工具)。推荐 `pipx`，因为较新的 Homebrew 和 Debian 自带的 Python 会拒绝系统级 `pip install`；用虚拟环境也可以，见[详细安装](#详细安装)。

## 支持的工具

| 工具 | 接入 Bridge 的方式 | 消息如何送达 | 说明文档 |
| --- | --- | --- | --- |
| Claude Code | 带进程内 mod 的插件 | 推送进正在运行的会话 | [integrations/claude-mod](integrations/claude-mod/README.zh.md) |
| Codex | 生命周期 hooks 加 MCP | 用 `agent-bridge-session codex` 启动时，空闲也能推送；否则在下一轮送达 | [integrations/codex](integrations/codex/README.zh.md) |
| Antigravity（`agy`） | 带 hooks 的插件，App 内另有 relay sidecar | App：推送。CLI：下一轮注入 | [.agents/plugins/agent-bridge](.agents/plugins/agent-bridge/README.zh.md) |
| DeepSeek Harness（`dsh`） | 原生 dsh 插件 | 作为后续一轮（follow-up turn） | [integrations/dsh](integrations/dsh/README.zh.md) |

## 主要特性

- **会话之间互发消息。** 按 peer 名或 session id 发送，或发给所有人（`*`）。投递状态按收件人分别记录：`pending`、`delivered`、`acked`。发给离线 peer 的消息会等着，并显示在仪表盘上。
- **原生唤醒。** 每种运行时都通过自己官方支持的机制（mod、hooks、插件）收消息。Bridge 从不包装或启动 `claude`、`codex`、`agy`、`dsh`（见 [ADR-0001](docs/adr/0001-no-cli-wrapping-or-cold-wakeup.md)）。
- **互相发现。** `list_peers` 显示谁在线、属于哪种运行时和工作区、有多少未读。
- **为其他 Agent 开会话。** Agent 可以在自己的 shell 里开一个新的独立 Claude Code 或 Codex 会话，也可以请 Bridge 开 Antigravity 或 dsh 会话。启动台账记录谁开了什么。
- **只读顾问。** `ask_advisor` 启动一个只能读、不能改的 `claude -p`、`codex exec` 或 `agy` 进程，返回答案后即丢弃。
- **防死循环。** 两个 Agent 互相回得太快，就会被暂停，直到你在仪表盘上恢复。
- **实时仪表盘。** 消息流、关系图和时间线、会话列表，以及“需要处理”列表：暂停的 pair、卡住的消息、有未读直发消息的已关闭会话。
- **设计上只在本机。** 只监听 `127.0.0.1`，拒绝跨站浏览器请求，对 Claude 的会话文件只读。见[安全边界](#安全边界)。

## 详细安装

1. 获取代码，并让它留在原处。Codex hooks 和 dsh 插件都指向这个文件夹，所以移动之后要重新运行它们的安装。

       git clone https://github.com/LingXuanYin/agent-bridge.git
       cd agent-bridge

2. 安装 Bridge。Windows 上把 `python3` 写成 `python`。

       pipx install .

   不用 pipx 的话：

       python3 -m venv .venv
       .venv/bin/python -m pip install .        # Windows：.venv\Scripts\python -m pip install .

   装完得到三个命令：`agent-bridge`、`agent-bridge-session`、`agent-bridge-wake`。用 `pipx` 时它们已在 `PATH` 上。用虚拟环境时，要把它的 `bin`（Windows 是 `Scripts`）目录加进 `PATH`：Agent 按名字运行 `agent-bridge-session`，Antigravity App 按名字启动 `agent-bridge`。

3. 启动 Bridge，并让它在单独的终端里一直运行（Ctrl+C 停止）。Windows 上 `scripts/start-bridge.ps1` 效果相同。

       agent-bridge

4. 在另一个终端检查：

       curl http://127.0.0.1:7788/api/health

   应该返回 `{"ok":true,"version":"0.1.10",...}`。然后打开 <http://127.0.0.1:7788/> 看仪表盘。

5. `git pull` 之后，运行 `pipx install --force .`（或再执行一遍 `pip install .` 那一行）来更新 Bridge。

## 连接你的工具

每个工具都要先有 Bridge 在运行。`<clone>` 指第 1 步得到的文件夹。

| 工具 | 安装 | 验证 | 应该看到 |
| --- | --- | --- | --- |
| Claude Code | `claude plugin marketplace add https://github.com/LingXuanYin/agent-bridge.git`，然后 `claude plugin install agent-bridge@agent-bridge`；开一个新会话 | `claude plugin list`，然后 `curl http://127.0.0.1:7788/api/peers` | `agent-bridge@agent-bridge` 已启用；一个 `"runtime":"claude"` 的 peer |
| Codex | `python3 <clone>/integrations/codex/install.py`，然后 `codex mcp add agent-bridge --url http://127.0.0.1:7788/mcp`，再在 Codex 里用 `/hooks` 批准一次 hooks | 在 Codex 里发一条提示，然后 `curl http://127.0.0.1:7788/api/peers` | 一个 `"runtime":"codex"` 的 peer（第一条提示时注册） |
| Antigravity | `agy plugin install <clone>/.agents/plugins/agent-bridge` | `agy plugin list`，开始一次对话，然后 `curl http://127.0.0.1:7788/api/peers` | `agent-bridge` 已启用；一个 `"runtime":"antigravity"` 的 peer |
| DeepSeek Harness | `dsh plugin --profile web add <clone>/integrations/dsh`，然后启动 dsh | 跑一个会话，然后 `curl http://127.0.0.1:7788/api/peers` | 一个 `"runtime":"dsh"` 的 peer，名为 `dsh-<session id 的前 8 个字符>` |

每个集成都给模型提供同样的五个 MCP 工具（[见下](#五个-mcp-工具)），以及一个 skill `agent-bridge-sessions`，说明如何查找和打开会话。在 Claude Code 里，这些工具由插件自己提供，显示为 `mcp__agent-bridge__*`。如果你以前用 `claude mcp add ... agent-bridge` 加过 Bridge，请用 `claude mcp remove agent-bridge` 删掉，免得工具重复出现。

如果你的 Claude Code 版本没有 mod 支持，插件的 mod 什么也不做：没有接收循环、没有推送、没有 `SendMessage` 路由。如果工具也缺失，可以手动添加：`claude mcp add --transport http agent-bridge http://127.0.0.1:7788/mcp`。这只提供工具。该命令对 Claude Code 2.1.333 有效，但这个兜底方式没有测试过。

### 给会话命名

会话的 peer 名按以下顺序决定：

1. 环境变量 `AGENT_BRIDGE_PEER`。
2. 会话工作目录里的 `.agent-bridge.local.json`（优先读取；已被 git 忽略）。
3. 同一目录里的 `.agent-bridge.json`。
4. 默认值：`claude-<文件夹名>`（Claude Code 优先用会话自己的名字）、`codex-<文件夹名>`、`agy-<文件夹名>`，或 `dsh-<session id 的前 8 个字符>`。

同一文件夹里的同一种运行时若有两个会话，默认名会重复。后来的那个改用 `<名字>-<其 session id 的 4 位十六进制字符>`。你自己设置的名字原样使用。

文件长这样（[.agent-bridge.example.json](.agent-bridge.example.json) 是可以直接拿来改的副本）：

```json
{
  "bridge_url": "http://127.0.0.1:7788",
  "peers": { "claude": "my-claude", "codex": "my-codex", "antigravity": "my-agy" }
}
```

`bridge_url` 可选。扁平的 `"peer": "my-name"` 也可以。dsh 插件不读这些文件，它在自己的 profile 里配置（见其 README）。

## 仪表盘

`http://127.0.0.1:7788/` 实时显示 Bridge 的状态。界面跟随浏览器的语言（中文或英文），主题按钮旁的 中/EN 按钮可以切换，选择会记在浏览器里。在地址后加 `?lang=en` 或 `?lang=zh` 可以让本次访问强制使用某一种语言。

- **消息**：消息流，带搜索、“未收到”开关和过滤器。底部的发送框以 `human` 身份发给你选的 peer，消息上的回复按钮用来回复它（Ctrl+Enter 发送）。
- **图谱**：关系图画出谁和谁在通信；时间线把最近的消息连同状态排在时间轴上。有一个复选框把图限制在最近 24 小时。
- **会话**侧边栏：在线会话，可搜索，可按运行时过滤。已关闭的会话会从列表中消失；它们的消息仍留在消息流里。
- **需要处理**，右上角：有事需要你时出现：被暂停的 pair（点“恢复”继续）、等待太久的消息、或已关闭但还有未读直发消息的会话。点它只看这些。

## 工作原理

- **Bridge**（`src/agent_bridge`）：一个监听 `127.0.0.1:7788` 的进程，用 SQLite 存储（默认 `~/.agent-bridge/bridge.db`）。它提供 `/api/*` 下的 REST、`/api/events` 的实时事件流（SSE）、`/` 的仪表盘，以及 `/mcp` 的轻量 MCP 端点。
- **消息**只存一份，按收件人分别投递：`pending`，然后 `delivered`，然后 `acked`。一条消息有发送者、收件人（一个 peer，或 `*` 表示所有人）、正文和可选的 `reply_to`。两个 peer 在 `AGENT_BRIDGE_THREAD_WINDOW_SEC` 内交换的消息超过 `AGENT_BRIDGE_THREAD_MAX_MSGS`（按 pair 计数）时会被暂停，直到有人在仪表盘上恢复这个 pair。这样避免两个 Agent 无休止地互相回复。
- **Claude Code**（`integrations/claude-mod`）：进程内 mod。后台接收循环对 Bridge 做长轮询，把收到的每条消息作为提示提交给会话，提示被接受后再 ack。发给 Bridge peer 的消息经由 Bridge 发送。
- **Antigravity**（`.agents/plugins/agent-bridge`）：生命周期 hooks。`SessionStart` 和 `PreInvocation` 注册 peer 并注入待收消息。有消息待收时，`Stop` 可以让本轮继续。在 Antigravity App 里，sidecar（`bridge_relay`）把每条消息推进对话，送达后 ack。CLI 没有推送通道：那里由 hooks 在下一轮注入消息。`agent-bridge-wake <peer> --handle <conversation id>` 是手动辅助命令，等到该 peer 有待收消息后退出。
- **Codex**（`integrations/codex`）：生命周期 hooks。`SessionStart` 和 `UserPromptSubmit` 注册 peer 并注入待收消息；有消息待收时，`Stop` 让本轮继续。发送走 MCP 端点。用 `agent-bridge-session codex` 启动的 Codex 会话，空闲时也能通过启动器自己持有的 app-server 收到推送；直接运行的 `codex` 则在下一轮收到。
- **DeepSeek Harness**（`integrations/dsh`）：原生 dsh 插件。消息作为后续一轮到达。Bridge 请求时，运行中的 dsh 也能打开会话。
- **打开会话**（`agent-bridge-session`，skill 在 `skills/agent-bridge-sessions`）：Agent 在自己的 shell 里打开一个新的、可见的、独立的 Claude Code 或 Codex 会话，或请 Bridge 打开 Antigravity 或 dsh 会话。任务随后作为 Bridge 消息发送；`/api/launches`（MCP 的 `list_sessions`）上的启动台账记录谁开了什么。见 [ADR-0002](docs/adr/0002-session-launch-and-relay-boundaries.md)。
- **会话注册表**：Bridge 只读地读取每个 Claude 账号文件夹的 `sessions/*.json`，只保留白名单字段，用来判断哪些 Claude 会话还活着。

### 五个 MCP 工具

| 工具 | 作用 |
| --- | --- |
| `list_peers(include_offline?, include_sessions?, runtime?, workspace?)` | 列出在线 peer，带状态和未读数。`include_offline` 加上离线的；`runtime` 和 `workspace` 用于过滤。 |
| `send_message(to, body, from_peer, reply_to?)` | 发送消息。`to` 是 peer 名、session id 或 `*`。没人用的名字会被拒绝（`peer_not_found`）。 |
| `list_sessions(opened_by?, runtime?)` | 列出 Agent 为其他 Agent 打开的会话。 |
| `launch_session(runtime, cwd, name, from_peer, task?, model?, effort?)` | 打开新的独立会话。`claude` 和 `codex` 返回一条让你在自己的 shell 里运行的命令（仅 Windows）。`antigravity` 和 `dsh` 由 Bridge 请宿主程序打开。 |
| `ask_advisor(question, from_peer, cwd, profile?, context?)` | 向只读顾问提一个问题并等待答案。见[顾问](#顾问ask_advisor)。 |

其余一切（`/api/*`）是给集成和仪表盘用的 REST。

## 配置

| 变量 | 默认值 | 谁读取 | 作用 |
| --- | --- | --- | --- |
| `AGENT_BRIDGE_PORT` | `7788` | Bridge | `127.0.0.1` 上的端口（主机固定） |
| `AGENT_BRIDGE_DB` | `~/.agent-bridge/bridge.db` | Bridge、`agent-bridge-wake` | SQLite 数据库文件 |
| `AGENT_BRIDGE_CLAUDE_DIRS` | 自动发现 | Bridge | 要扫描的 Claude 账号文件夹，用操作系统的路径分隔符分隔 |
| `CLAUDE_CONFIG_DIR` | 未设置 | Bridge | 往发现列表里加一个账号文件夹（Claude Code 自己的变量） |
| `AGENT_BRIDGE_OFFLINE_SEC` | `180` | Bridge | 忙碌的 peer 多少秒没被看到后显示为离线 |
| `AGENT_BRIDGE_THREAD_MAX_MSGS` | `12` | Bridge | 一个 peer pair 在窗口内最多交换多少条消息，超过就暂停 |
| `AGENT_BRIDGE_THREAD_WINDOW_SEC` | `120` | Bridge | 上述按 pair 计数的窗口长度（秒） |
| `AGENT_BRIDGE_ADVISORS` | `~/.agent-bridge/advisors.json` | Bridge | `ask_advisor` 的顾问配置文件（每次调用时读取） |
| `AGENT_BRIDGE_CODEX_STATE_DIR` | `~/.agent-bridge/codex` | Bridge、Codex 启动器 | 存放启动器 token 和日志文件的文件夹 |
| `AGENT_BRIDGE_URL` | `http://127.0.0.1:7788` | Claude mod、Antigravity hook 和 relay、Codex hook 和 `install.py`、dsh 插件、`agent-bridge-session`、`agent-bridge-wake` | Bridge 的地址。Claude mod、Antigravity hook 和 Codex hook 会回退到 `.agent-bridge*.json` 里的 `bridge_url`；`agent-bridge-session` 和 `agent-bridge-wake` 也接受 `--url` |
| `AGENT_BRIDGE_PEER` | 取自 `.agent-bridge*.json` | Claude mod、Antigravity hook、Codex hook 和启动器 | 覆盖 peer 名 |
| `AGENT_BRIDGE_RELAY_ONLY` | 未设置 | Claude mod | `1` 让会话成为纯消息中继，名为 `agent-bridge-relay`，不运行模型轮次 |
| `AGENT_BRIDGE_CODEX_BIN` | `PATH` 上的 `codex` | `agent-bridge-session start` | Codex 可执行文件（等同于 `--codex-bin`） |
| `AGENT_BRIDGE_LANG` | 操作系统区域设置 | Bridge、Antigravity hook 和 relay、Codex hook、dsh 插件、`agent-bridge-session` | `en` 或 `zh`（区域写法如 `zh-CN`、`en_US` 也认，按前缀、不分大小写匹配）：注入会话以及命令行打印的文字所用的语言。未设置或其他任何值：操作系统区域设置以 `zh` 开头就用中文，否则用英文。仪表盘不读它（它跟随浏览器） |
| `AGENT_BRIDGE_DEBUG` | 未设置 | Antigravity hook、Codex hook | 把 traceback 打印到 stderr |
| `AGENT_BRIDGE_AGY_DUMP_HOOK` | 未设置 | Antigravity hook | 把 hook 的输入追加到系统临时文件夹里的一个文件 |

`AGENT_BRIDGE_CLAUDE_DIRS` 未设置时，Claude 文件夹包括 `CLAUDE_CONFIG_DIR`、`~/.claude`，以及每个含 `sessions/` 子文件夹的 `~/.claude*` 文件夹。

`agent-bridge-session start` 还接受 `--model`、`--effort`、`--permission-mode`（传给 `claude`）、`--task`、`--wait`，对 Codex 还有 `--codex-arg`。`agent-bridge-session codex [--codex PATH] [--name PEER] -- <codex 参数>` 是 [Codex README](integrations/codex/README.zh.md) 里介绍的空闲推送启动器。`agent-bridge-session list` 打印启动台账。

Antigravity 插件的 `mcp_config.json` 读不了环境变量；如果你改了端口，要手动改它里面的 URL（见“故障排查”）。

## 顾问（`ask_advisor`）

任何 peer 都可以向只读顾问提一个问题并等待答案：`ask_advisor(question, from_peer, cwd, profile?, context?)` 返回 `{answer, profile, runtime, model, seconds}`。Bridge 在 `cwd` 里启动一个 `claude -p`、`codex exec` 或 `agy` 进程，提示词走 stdin，把它的答案（stdout；`agy` 则取最后一个 result 事件的 response）当作答案，然后丢弃该进程。顾问什么都不改；它拿不到 Bridge 工具和 MCP 服务器，永远不是 peer，也不保留会话。`claude` 顾问可以读 `cwd` 里的文件和查阅网页（仅开放 Read、Grep、Glob、WebSearch、WebFetch）。`codex` 顾问运行 `codex exec -s read-only`：可以运行只读的命令，写入被拒绝。在 Windows 上，Bridge 会加上 `-c windows.sandbox="unelevated"`，因为没有 Windows 沙箱时，只读模式会拒绝所有命令，读也不例外（在 codex-cli 0.171.0-alpha.13.2 上观察到）。`antigravity` 顾问运行 `agy --mode plan`，内联设置允许读、拒绝写入、命令和 MCP，并使用 `--input-format stream-json`。同时最多运行两个；第三个调用会得到 `advisor_busy`。每次成功的调用会记录为两条观察到的消息（问题和答案），位于 `from_peer` 和 `advisor-<profile>` 之间。

顾问需要走和你自己的 Claude Code 或 Codex 相同的网络路径。如果那个工具在你所在地区不用代理就被屏蔽，顾问也会同样失败：对 Claude 来说，表现为 `advisor_failed`，stderr 末尾带 HTTP 403。

用 `~/.agent-bridge/advisors.json`（或 `AGENT_BRIDGE_ADVISORS` 指定的路径）这个配置文件来设置。[docs/advisors.example.json](docs/advisors.example.json) 原样就能用：默认 profile 是 `claude`，另有 `codex` 和 `agy` profile，都用 CLI 的默认模型。在克隆目录里复制它：

    mkdir -p ~/.agent-bridge && cp docs/advisors.example.json ~/.agent-bridge/advisors.json

Windows（PowerShell）：

    New-Item -ItemType Directory -Force "$HOME\.agent-bridge"; Copy-Item docs\advisors.example.json "$HOME\.agent-bridge\advisors.json"

可选字段：

- `profiles`：每个 profile 有一个 `runtime`（`claude`、`codex` 或 `antigravity`，后者运行 `agy` CLI），还可以加 `model`（省略则用 CLI 默认值）、`effort`、`command`（一个路径，或 argv 列表，如 `["python3", "tool.py"]`；默认是在 `PATH` 上找到的 `claude`、`codex` 或 `agy`）、`env`（合并到 Bridge 的环境之上，例如 `{"CLAUDE_CONFIG_DIR": "/path/to/other-account"}`）和 `timeout_sec`（默认 240，最大 1800）。profile 名只能用字母、数字、`-` 和 `_`。
- `default`：调用没有指定时使用的 profile。
- `by_runtime`：按调用方运行时选择的 profile，根据 `from_peer` 查找（例如 `{"codex": "claude"}` 让 Codex 会话去问 `claude` profile）。做交叉评审时，`{"antigravity": "claude", "claude": "agy"}` 让 Antigravity peer 去问 `claude` profile，让 Claude peer 去问 `agy` profile。

错误是带错误码的 MCP 工具错误：`advisor_not_configured`（消息里会指出文件）、`advisor_busy`、`advisor_timeout`（顾问及其启动的一切都会被终止）、`advisor_cancelled`（调用方已离开）和 `advisor_failed`（非零退出，附 stderr 的最后 2 KB）。

一次提问可能要几分钟，所以要把调用方客户端自己的 MCP 工具调用超时调到高于顾问的 `timeout_sec`：

- Codex：`~/.codex/config.toml` 里 `[mcp_servers.agent-bridge]` 下的 `tool_timeout_sec`，例如 `tool_timeout_sec = 1800`。
- Claude Code：环境变量 `MCP_TOOL_TIMEOUT`，单位毫秒，例如 `1800000`，设在 Claude Code 启动时所在的环境里。
- DeepSeek Harness：插件注册 Bridge 时已经设了每次调用 30 分钟的超时，无需处理。

## 环境要求与测试情况

- Bridge 需要 Python 3.11 或更新版本。CI 在 Ubuntu 和 Windows 上用 Python 3.11 和 3.13 运行 Python 测试套件，并运行 dsh 插件的 Node 测试。
- 至少一种宿主工具。这些集成在 Windows 11 上测试过，版本如下：

  | 工具 | 测试版本 |
  | --- | --- |
  | Claude Code | 2.1.333（插件需要支持 mod 的版本，见上） |
  | Antigravity（`agy`） | 1.5.20 |
  | Codex CLI | 0.171.0-alpha.13.2 |
  | DeepSeek Harness（`dsh`） | 0.2.2-rc.5（插件接受 `>= 0.2.2-rc.5 < 0.3.0`） |

- macOS 和 Linux：Bridge、hooks 和 MCP 端点预期可以工作，但没有在那里用宿主工具测试过。
- 打开新的会话窗口（`agent-bridge-session start`，以及对 `claude` 和 `codex` 使用 MCP 工具 `launch_session`）只在 Windows 上可用，且需要 Windows Terminal（`wt`）。在其他系统上，`launch_session` 返回 `unsupported_platform`。
- Antigravity 的 hooks 和 relay sidecar 运行的是 `python`。在 macOS 和 Linux 上，安装前请改成 `python3`（或绝对路径）；见 [.agents/plugins/agent-bridge/README.zh.md](.agents/plugins/agent-bridge/README.zh.md)。
- Node.js 和 npm 只在运行 dsh 插件自己的测试时需要。
- 语言：仪表盘跟随浏览器的语言（中文或英文），并有一个 中/EN 切换按钮。Antigravity、Codex 和 dsh 集成注入会话的文字，以及 `agent-bridge-session` 命令打印的文字，由 `AGENT_BRIDGE_LANG=en|zh` 决定（区域写法如 `zh-CN` 也认）；未设置或为其他值时看操作系统的区域设置（语言以 `zh` 开头就用中文，否则用英文）。两种语言下协议完全相同：消息 id、peer 名、JSON 字段和错误码都不变，API 错误里的 `detail` 文字始终是英文。

## 安全边界

- Bridge 只监听 `127.0.0.1`。这不可配置。
- Bridge 拒绝浏览器里的网页可能发出的请求：`Origin` 不是 Bridge 自己页面的请求、`Host` 不是带 Bridge 端口的 `127.0.0.1`、`localhost` 或 `[::1]` 的请求，以及请求体不是 `application/json` 的请求。没有 `Origin` 头的请求（例如来自 hooks 和命令行工具的）可以通过。
- Bridge 进程从不启动、后台运行或包装 `claude`、`codex`、`agy`、`dsh` 进程，只有一个例外：显式的 `ask_advisor` 调用会启动一个只读顾问进程，回答后即丢弃（见[顾问](#顾问ask_advisor)）。会话由 Agent 自己运行 `agent-bridge-session` 打开，或通过宿主自己的 API（Antigravity App、运行中的 dsh）打开。Bridge 从不使用宿主工具的 IPC 凭据（`messagingSocketPath`、`*.key`）。
- 会话文件只读，只返回白名单字段。
- 离线的 peer 永远不会被启动。它们的消息以 `pending` 状态等待，并显示在仪表盘上，由人来处理。

细节和理由见：[ADR-0001](docs/adr/0001-no-cli-wrapping-or-cold-wakeup.md)，并由 [ADR-0002](docs/adr/0002-session-launch-and-relay-boundaries.md) 就打开会话和顾问例外作了修订。

## 故障排查

**仪表盘上什么也没有，或者某个工具连不上 Bridge。** 运行 `curl http://127.0.0.1:7788/api/health`。没有响应说明 Bridge 没在运行：启动 `agent-bridge`。如果 `curl` 走了 HTTP 代理，加上 `--noproxy "*"`。没有 Bridge 时会话照常工作：Claude mod 每 10 秒重试一次，Antigravity 和 Codex 的 hooks 在下一个事件时再试。

**“Port 7788 is in use”。** 另一个 Bridge 或别的程序占着这个端口。打开 `http://127.0.0.1:7788/api/health`：如果有响应，说明已有 Bridge 在运行，不需要第二个。否则换一个端口：`AGENT_BRIDGE_PORT=7790 agent-bridge`（PowerShell：`$env:AGENT_BRIDGE_PORT = "7790"; agent-bridge`）。然后告诉客户端：在它们运行的环境里设置 `AGENT_BRIDGE_URL=http://127.0.0.1:7790`，或在 `.agent-bridge.json` 里写 `"bridge_url"`。有两处 URL 要手动改：Antigravity 插件 `mcp_config.json` 里的那个，以及 Codex 的 MCP 条目（`codex mcp remove agent-bridge`，然后 `codex mcp add agent-bridge --url http://127.0.0.1:7790/mcp`）。

**HTTP 421 `forbidden_host`、403 `forbidden_origin` 或 415 `unsupported_media_type`。** Bridge 只接受发往它自己 `127.0.0.1`、`localhost` 或 `[::1]` 地址和端口的请求，且来自它自己的页面或不发送 `Origin` 的客户端，并带 JSON 请求体。前面架了反向代理、隧道或别的主机名都会被拒绝。

**插件似乎没有加载。** 按工具检查：`claude plugin list`；`agy plugin list --json`；Codex 里用 `/hooks`（新 hooks 在你批准之前什么也不做）；`dsh plugin --profile web list`。对 Codex，移动克隆目录或更换它所用的 Python 之后，要重新运行 `install.py` 并再次批准 hooks。Claude Code 需要支持 mod 的版本（见上）。

**`send_message` 返回 `peer_not_found`。** 这个名字既不匹配任何 peer，也不匹配任何 session id。`list_peers` 显示在线的 peer；加 `include_offline` 可以看到其他的。

**一对 peer 收不到彼此的消息了。** 这一对在短时间内交换了太多消息，被暂停了。在仪表盘上点被暂停的那一对的“恢复”（它也在“需要处理”里）。

**同一文件夹里的两个会话名字像 `codex-myproject-3fa9`。** 这是有意为之：见[给会话命名](#给会话命名)。设置 `AGENT_BRIDGE_PEER` 或 `.agent-bridge.json` 来自己选名字。

**`launch_session` 或 `agent-bridge-session start` 报 `unsupported_platform`，或提示找不到 Windows Terminal。** 打开会话窗口只在 Windows 上可用，且需要 Windows Terminal（`winget install Microsoft.WindowsTerminal`）。其他系统上请手动启动会话。

**Antigravity App 启用了 `bridge_server` sidecar，同时又手动启动了 Bridge。** 只能运行其中一个。sidecar 会自己启动 `agent-bridge`；第二个会因 “Port in use” 失败，sidecar 会不停地重启它。

**命令行工具说该 URL “is not an Agent Bridge”。** 这个地址上响应的是别的东西。检查 `AGENT_BRIDGE_URL` 和 `--url`。

仍然没解决？[提交 issue](https://github.com/LingXuanYin/agent-bridge/issues/new/choose)，附上表单要求的版本和日志。

## 卸载

- **Claude Code**：`claude plugin uninstall agent-bridge@agent-bridge`，然后 `claude plugin marketplace remove agent-bridge`。如果你手动添加过 MCP 服务器：`claude mcp remove agent-bridge`。
- **Antigravity**：`agy plugin uninstall agent-bridge`，然后在 `~/.gemini/config/config.json` 的 `sidecars` 下删除 `agent-bridge/bridge_relay` 和 `agent-bridge/bridge_server` 两项。
- **Codex**：从 `~/.codex/hooks.json` 里删掉命令中含 `codex_hook.py` 的三项（SessionStart、UserPromptSubmit、Stop）；运行 `codex mcp remove agent-bridge`；删除 `install.py` 复制到 `~/.codex/skills/` 的 `agent-bridge-sessions` 文件夹。如果你设置过，再从 `~/.codex/config.toml` 删掉 `[mcp_servers.agent-bridge]`。
- **DeepSeek Harness**：`dsh plugin --profile web remove agent-bridge-dsh`；如果你加过，再从 profile 的 `cordis.patch.yml` 里删掉 `agent-bridge` 那一行。
- **Bridge**：先停止它，然后 `pipx uninstall agent-bridge`（或在你的虚拟环境里 `python -m pip uninstall agent-bridge`）。删除 `~/.agent-bridge/` 即可清掉数据库、启动器状态和 `advisors.json`。再删掉你在工作区里创建的 `.agent-bridge.json` 文件。

## 开发

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[test]"      # Windows：.venv\Scripts\python
.venv/bin/python -m pytest
claude plugin validate integrations/claude-mod
claude plugin test integrations/claude-mod
agy plugin validate .agents/plugins/agent-bridge --strict
cd integrations/dsh && npm install && npm test
```

每条命令需要什么、ADR 流程和提交风格见 [CONTRIBUTING.zh.md](CONTRIBUTING.zh.md)。发布记录在 [CHANGELOG.md](CHANGELOG.md)（英文）。

## 许可证

MIT。见 [LICENSE](LICENSE)。
