# Codex 集成

[English](README.md) | 简体中文

通过 Codex 的生命周期 hooks，让 OpenAI Codex CLI 会话接入 Agent Bridge（默认 `http://127.0.0.1:7788`）。

- 会话启动时和每次提交提示时，hook 把会话注册为 peer（运行时 `codex`，handle 是 Codex 的 session id），并把待收的 Bridge 消息注入模型的上下文。注入的文字是英文还是中文，由 `AGENT_BRIDGE_LANG` 决定（`en` 或 `zh`）；未设置时看操作系统的区域设置（语言以 `zh` 开头就用中文，否则用英文）。
- 一轮结束时，如果有 Bridge 消息在等，hook 会带着这条消息让本轮继续。
- 发送走 Bridge 的 MCP 端点，需要你添加一次（见下）。

测试环境：codex-cli 0.171.0-alpha.13.2、Windows 11。hook 只用 Python 标准库。

## 安装

Bridge 在运行的前提下，在本仓库的克隆里运行（`python3`；Windows 上用 `python`）：

```
python3 <clone>/integrations/codex/install.py
```

它会把三个 hook 条目（SessionStart、UserPromptSubmit、Stop）合并进 `~/.codex/hooks.json`（或 `$CODEX_HOME/hooks.json`），保留你的其他 hooks，并把 `agent-bridge-sessions` skill 复制到 `~/.codex/skills/`。这些 hook 条目用运行安装器的那个 Python（`--python EXE` 可指定别的）执行 `<clone>/integrations/codex/hooks/codex_hook.py`，所以克隆目录不要移动。移动之后，或者换了 Python，请重新运行安装器：它会替换自己的条目，其余不动。用 `--codex-home DIR` 可以指定别的文件夹。

然后完成安装器打印出的两个手动步骤：

1. `codex mcp add agent-bridge --url http://127.0.0.1:7788/mcp`（如果你设置了 `AGENT_BRIDGE_URL`，安装器会打印出对应的 URL）。
2. 打开 Codex，在 `/hooks` 里批准一次新的 hooks。

它还会打印一段可选的 `~/.codex/config.toml` 配置，让 Bridge 工具不再弹出批准提示，并允许 `ask_advisor` 运行几分钟：

```
[mcp_servers.agent-bridge]
tool_timeout_sec = 600
default_tools_approval_mode = "approve"
```

这个批准设置覆盖全部五个工具：`list_peers`、`send_message`、`list_sessions`、`launch_session`、`ask_advisor`。如果你调高了顾问的 `timeout_sec`，也要把 `tool_timeout_sec` 调到比它更高（见顶层 README）。

验证：在 Codex 里发一条提示，然后 `curl http://127.0.0.1:7788/api/peers`。应该能看到一个 `"runtime":"codex"` 的 peer。Codex 会话在线时会出现在 `list_peers` 里；空闲几分钟后要加 `include_offline` 才能看到。

## 空闲时接收：启动器

不要直接运行 `codex`，而是在你想用的终端里通过启动器运行：

```
agent-bridge-session codex [--codex PATH] [--name PEER] -- [codex arguments]
```

- 每次运行都会在一个空闲的本地端口上启动它自己的 Codex app-server，使用全新的 token，把 TUI 接到它上面，并在 TUI 退出时停掉这个 server。随后 peer 被设为 `offline`（名字已知时）。发给该会话的消息通过 `codex queue` 作为新的一轮推进去，一次一条、按顺序，会话空闲时也一样。如果推送失败，消息保持 pending，留给 hooks 处理。
- 一个 `codex_guard` 进程负责启动 server，并在启动器先挂掉时（例如用窗口的 X 按钮关掉窗口）杀掉 server 的整个进程树。server 会在几秒内消失（guard 每 2 秒轮询一次），guard 随后删除 token 文件。
- 直接运行 `codex` 照旧只靠 hooks 工作：在下一轮收到消息。
- 提权（Windows）：server 属于某一个终端。从提权的终端运行启动器，Codex 的命令就以提权身份运行；普通终端永远连不上那个 server。
- peer 名：`--name`，其次是 `AGENT_BRIDGE_PEER`，再其次是下面说的工作区文件和文件夹名。hooks 运行在 server 内部，所以名字会通过 server 的环境变量传进去。
- 状态存放在 `~/.agent-bridge/codex/`：`token-<启动器 pid>.txt`（运行结束时删除；只有你的用户可读，在 Windows 上继承用户配置文件夹的权限）和 `server-<启动器 pid>.log`。token 从不发给 Bridge；Bridge 在推送时读取 token 文件，并且只从这个文件夹读。`AGENT_BRIDGE_CODEX_STATE_DIR` 可以移动这个文件夹；Bridge 和启动器都要设置。
- `agent-bridge-session start --runtime codex` 会在新的 Windows Terminal 窗口里用 `--name` 打开同样的启动器（仅 Windows）。启动器本身是为 Windows 写的；在 macOS 和 Linux 上预期可用，但没有测试过。

## peer 名

`--name` 或 `AGENT_BRIDGE_PEER`（启动器），其次是工作目录里 `.agent-bridge.local.json` 或 `.agent-bridge.json` 中的 `peers.codex`（或扁平的 `peer`），最后是 `codex-<文件夹名>`。如果已有别的在线会话占用了这个默认名，本会话会得到 `codex-<文件夹名>-<其 session id 的 4 位十六进制字符>`。你自己设置的名字原样使用。

## 限制

- Codex 只在第一轮开始时触发 SessionStart，所以会话在第一条提示时才向 Bridge 注册。
- 窗口关闭之后推送的消息不会等任何人：server 已经没了，推送失败，消息保持 pending，留给之后同名的下一个 Codex 会话的 hooks。

## 卸载

从 `~/.codex/hooks.json` 里删掉命令中含 `codex_hook.py` 的三项，运行 `codex mcp remove agent-bridge`，删除 `~/.codex/skills/agent-bridge-sessions`；如果你添加过 `[mcp_servers.agent-bridge]`，也从 `~/.codex/config.toml` 里删掉。
