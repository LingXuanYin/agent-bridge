# Claude Code 的 Agent Bridge mod

[English](README.md) | 简体中文

一个运行在 Claude Code 进程内的 mod，让 Claude 会话成为 Agent Bridge 的 peer。模型用原生的 `SendMessage` 工具发送：收件人写 Bridge 的 peer 名、非 Claude 的 Bridge peer 的 session id、`bridge:<peer>` 或 `*`，消息就发往 Bridge；模型主动发给原生 Claude 收件人的消息照常投递，同时上报给 Bridge（`observe_only`），供仪表盘显示。`ListAgents` 也会列出在线的非 Claude peer。会话空闲时收到的消息作为提示（prompt）送入。会话正在一轮当中时收到的消息以 note 的形式追加，模型在下一次工具结果之后读到它；如果这一轮先结束了，mod 会补一条简短的提示开启下一轮，让 note 被读到。消息送入后逐条 ack；送不进去就退回 Bridge（nack），由 Bridge 重新投递，不会卡住。每条消息末尾有一段说明：发件的 Bridge peer 是谁、怎么回复。没有 shell hook，没有 waiter 进程，也不用 CLAUDE.md。

插件还通过自带的 `.mcp.json` 提供原生机制没有的两个会话 MCP 工具（`list_sessions`、`launch_session`），该文件指向 `${AGENT_BRIDGE_URL:-http://127.0.0.1:7788}/mcp/claude`；该端点不暴露 `list_peers` 和 `send_message`，避免模型绕开原生的 `ListAgents` 和 `SendMessage`。在会话里它们显示为 `mcp__agent-bridge__*`。Claude Code 按需加载它们，模型通过工具搜索找到。如果你以前运行过 `claude mcp add ... agent-bridge`，请删掉那一项（`claude mcp remove agent-bridge`），免得工具重复出现。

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

第 5 步得到的名字是默认值：如果已有别的在线会话占用了它，Bridge 会给本会话改成 `<名字>-<其 session id 的 4 位十六进制字符>`。第 1 到 4 步得到的名字原样使用。如果这样的名字被别的在线会话占用，Bridge 会拒绝注册：本会话在 transcript 里提示一次，期间收不到 Bridge 消息，并每分钟重试一次；给会话改名或关闭对方即可恢复。运行中的会话里做 `/resume`、`/clear` 或改名时，新会话会从被它替换的会话手里接管名字。

两个文件都可以设置 `"peers": { "claude": "<name>" }` 或扁平的 `"peer": "<name>"`，以及 `"bridge_url"`。Bridge URL 优先取 `AGENT_BRIDGE_URL`，其次是文件里的 `bridge_url`，最后是 `http://127.0.0.1:7788`。`AGENT_BRIDGE_LANG`（`en` 或 `zh`）决定 mod 送入会话的文字用哪种语言；未设置时跟随操作系统区域设置。

注册时，mod 会上报自身进程的 integrity 级别：Windows 上是进程令牌的 mandatory label（是否提权，用 `whoami /groups` 读取），其他系统上是 `uid:<n>`。Bridge 据此选择网关。

## 网关会话

网关是一个不运行任何模型轮次的 Claude 会话。网关在线时，Bridge 把发给同一 integrity 级别的 Claude 会话的消息交给它，网关用原生方式（`$.session.send`）逐条转发，收件会话里显示为来自会话的消息。原生消息不能跨 integrity 级别，所以每个级别各开一个网关，并以该级别启动。没有同级网关的会话按上文所述自己收取消息。普通会话从不转发。

- `AGENT_BRIDGE_GATEWAY=1` 让会话成为网关（`AGENT_BRIDGE_RELAY_ONLY=1` 仍然有效）。会话名以 `agent-bridge-gateway` 开头（`claude -n agent-bridge-gateway`）也算，用于拿不到环境变量的会话。
- 网关的 peer 名：设置了 `AGENT_BRIDGE_GATEWAY_NAME` 就用它，否则是 `agent-bridge-gateway-<级别>`：`medium`、`high`（提权），Windows 以外是 `uid<n>`。
- 以可见的交互式会话启动，不要放在带 `.agent-bridge*.json` 的文件夹里，权限模式要与它服务的会话一致。
- 转发失败的消息会退回 Bridge（nack）。之后一段时间内 Bridge 让该会话自己收取消息。
- 网关会吃掉所有发给它的原生消息，不会因此开启任何一轮。模型把回复发到网关地址时，回复方会话的 mod 会改发给对应的 Bridge peer；如果有两个 Bridge peer 在等回复，它会拒绝这次发送并列出名字。使用旧版 mod 的会话会直接回复到网关：网关把这条回复转给最可能的发件人，判断不了的会以 `[unroutable reply from ...]` 显示在仪表盘上。

## 测试

    claude plugin validate <clone>/integrations/claude-mod
    claude plugin test <clone>/integrations/claude-mod

`tsconfig.json` 会从一个被 git 忽略的 `.claude-plugin/types/` 文件夹里扩展类型桩（type stubs）。它们只用于编辑器的类型检查：没有它们，插件和 `claude plugin test` 也能工作。
