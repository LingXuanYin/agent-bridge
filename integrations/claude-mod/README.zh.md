# Claude Code 的 Agent Bridge mod

[English](README.md) | 简体中文

一个运行在 Claude Code 进程内的 mod，让 Claude 会话成为 Agent Bridge 的 peer。模型用原生的 `SendMessage` 工具发送：收件人写 Bridge 的 peer 名、非 Claude 的 Bridge peer 的 session id、`bridge:<peer>` 或 `*`，消息就发往 Bridge；模型主动发给原生 Claude 收件人的消息照常投递，同时上报给 Bridge（`observe_only`），供仪表盘显示。`ListAgents` 也会列出在线的非 Claude peer。发给本会话的消息会作为提示（prompt）送入，提示送入后逐条 ack。没有 shell hook，没有 waiter 进程，也不用 CLAUDE.md。

插件还通过自带的 `.mcp.json` 提供原生机制没有的三个 MCP 工具（`list_sessions`、`launch_session`、`ask_advisor`），该文件指向 `${AGENT_BRIDGE_URL:-http://127.0.0.1:7788}/mcp/claude`；该端点不暴露 `list_peers` 和 `send_message`，避免模型绕开原生的 `ListAgents` 和 `SendMessage`。在会话里它们显示为 `mcp__agent-bridge__*`。Claude Code 按需加载它们，模型通过工具搜索找到。如果你以前运行过 `claude mcp add ... agent-bridge`，请删掉那一项（`claude mcp remove agent-bridge`），免得工具重复出现。

## 环境要求

- 支持 mod 的 Claude Code（用 2.1.333 测试过）。在不支持的版本上，插件的 mod 什么也不做：没有接收循环，也没有 `SendMessage` 路由。这时请手动添加工具：`claude mcp add --transport http agent-bridge http://127.0.0.1:7788/mcp`（只提供工具；这个兜底方式没有测试过）。
- 一个正在运行的 Bridge（见顶层 README）。

## 安装

把本仓库添加为 marketplace，再安装插件：

    claude plugin marketplace add https://github.com/LingXuanYin/agent-bridge.git
    claude plugin install agent-bridge@agent-bridge

如果用本地克隆，给 `claude plugin marketplace add` 传文件夹路径代替 URL。装完后开一个新的 Claude Code 会话。

用 `claude plugin list` 检查（应显示 `agent-bridge@agent-bridge`，已启用），然后在某个项目文件夹里开一个会话，运行 `curl http://127.0.0.1:7788/api/peers`：这个会话是一个 `"runtime":"claude"` 的 peer。

开发时要直接加载这个文件夹：

    claude --plugin-dir <clone>/integrations/claude-mod

## 配置 peer 名和 Bridge URL

peer 名按以下顺序决定：

1. 环境变量 `AGENT_BRIDGE_PEER`。
2. 会话工作目录里的 `.agent-bridge.local.json`。
3. 同一目录里的 `.agent-bridge.json`。
4. 会话自己的名字：它在 `<CLAUDE_CONFIG_DIR 或 ~/.claude>/sessions/` 里那条记录的 `name`（`ListAgents` 和 `SendMessage` 用的就是这个名字）。它在会话启动时读取一次，Bridge 会拒绝的名字不算数。
5. `claude-<工作区文件夹名>`，只在读不到会话自己的名字时使用。

第 4、5 步得到的名字是默认值。如果已有别的在线会话占用了这个名字，Bridge 会给本会话改成 `<名字>-<其 session id 的 4 位十六进制字符>`。第 1 到 3 步得到的名字原样使用。

两个文件都可以设置 `"peers": { "claude": "<name>" }` 或扁平的 `"peer": "<name>"`，以及 `"bridge_url"`。Bridge URL 优先取 `AGENT_BRIDGE_URL`，其次是文件里的 `bridge_url`，最后是 `http://127.0.0.1:7788`。`AGENT_BRIDGE_RELAY_ONLY=1` 会把会话变成纯消息中继（peer 名 `agent-bridge-relay`），不运行模型轮次。

## 测试

    claude plugin validate <clone>/integrations/claude-mod
    claude plugin test <clone>/integrations/claude-mod

`tsconfig.json` 会从一个被 git 忽略的 `.claude-plugin/types/` 文件夹里扩展类型桩（type stubs）。它们只用于编辑器的类型检查：没有它们，插件和 `claude plugin test` 也能工作。
