# Agent Bridge 的 DeepSeek Harness 插件

[English](README.md) | 简体中文

本目录是 [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)（`dsh`）的插件（包名 `agent-bridge-dsh`），把它的会话接入 [Agent Bridge](../..)。装好以后：

- 每个 dsh 会话都是一个 Bridge peer。发给它的 Bridge 消息会作为后续一轮对话进入会话，会话用 Bridge 的 MCP 工具回复（`mcp__agent-bridge__send_message`、`mcp__agent-bridge__list_peers` 等）。
- 正在运行的 dsh 可以按 Bridge 的请求开新会话。会话通过 dsh 公开的 agent API 创建，挂到它所在目录的工作区下，标题设为它的 peer 名。

插件只用 dsh 公开的插件 API 和 Bridge 的 HTTP API，没有运行时依赖。它加进会话的提示文字是英文还是中文，由 `AGENT_BRIDGE_LANG` 决定（`en` 或 `zh`）；未设置时看操作系统的区域设置（语言以 `zh` 开头就用中文，否则用英文）。

## 环境要求

- DeepSeek Harness `>= 0.2.2-rc.5 < 0.3.0`（插件在 `engines.dsh` 里声明；版本不符时安装会被拒绝）。
- dsh 进程能访问的 Agent Bridge。默认地址是 `http://127.0.0.1:7788`。

## 安装

从本仓库的克隆装进 `web` profile（克隆目录不要移动）：

    dsh plugin --profile web add <克隆目录>/integrations/dsh

然后照常启动 dsh，例如 `dsh web`。插件在启动时加载。验证：跑一个会话，再执行 `curl http://127.0.0.1:7788/api/peers`，会看到一个 `"runtime":"dsh"` 的 peer，名字是 `dsh-<会话 id 的前 8 个字符>`。

`dsh plugin` 会把参数原样交给 profile 目录里的 `pnpm`，所以 `dsh plugin --profile web list` 可以看已装的插件。不要按名字从 npm 安装：npm 上的 `agent-bridge-dsh` 是另一个无关的包。本插件计划以带 scope 的名字发布到 npm。

测试环境：Windows 11、dsh 0.2.2-rc.5。

卸载：`dsh plugin --profile web remove agent-bridge-dsh`，如果加过 `cordis.patch.yml` 里的一行，也一并删掉。

## 配置

Bridge 在本机时默认配置即可。要修改，在 profile 的 `cordis.patch.yml` 里加一行，`id` 用插件的 id。一行的 `config` 会整体替换，所以要把用到的键都写上：

```yaml
- id: agent-bridge
  name: agent-bridge-dsh
  config:
    bridgeUrl: http://127.0.0.1:7788
    peerPrefix: dsh
    launcher: true
```

| 键 | 默认值 | 含义 |
| --- | --- | --- |
| `bridgeUrl` | `AGENT_BRIDGE_URL` 或 `http://127.0.0.1:7788` | Bridge 的基础地址。 |
| `peerPrefix` | `dsh` | 用户自己开的会话的 peer 名前缀，名字是 `<前缀>-<会话 id 的前 8 个字符>`。 |
| `launcher` | `true` | 接受 Bridge 发来的开会话请求。设为 `false` 则不接受。 |

## 会话如何接入 Bridge

会话在第一次运行时才成为 peer，页面打开时不会。它的 peer 名写在系统提示里，模型因此知道自己在 Bridge 上叫什么。Bridge 发来的消息作为普通的后续一轮进入会话，并附上发送者和应该用的回复工具调用。每条消息交给会话之后，插件在 Bridge 上确认（ack）。会话运行和空闲的状态会同步到 Bridge。

会话的子 agent 从不注册。

## Bridge 发起的开会话

Bridge 请求开会话时，运行着本插件的 dsh 会在指定目录创建会话，用请求里的名字注册 peer，然后回应 Bridge。之后 Bridge 再把任务作为消息发过去。Bridge 不会自己启动 dsh：没有运行中的、装了本插件的 dsh 时，开会话直接失败，错误码是 `dsh_unavailable`。

## 测试

在本目录先安装一次开发依赖，然后跑单元测试：

    npm install
    npm test

单元测试用假的 dsh 上下文和一个通过 HTTP 提供服务的假 Bridge，不需要运行中的 dsh。

端到端测试会启动真正的 dsh、本仓库的 Bridge 和假的模型服务。它从仓库根目录运行，没有 dsh 可执行文件时会跳过：

    DSH_BIN=/path/to/dsh python -m pytest -q tests/test_dsh_integration.py -s

## 限制

- Bridge 发起的会话只在本次 dsh 进程运行期间保留请求里的 peer 名。dsh 重启后，它会回到默认的 `<前缀>-<id>` 名字，而 Bridge 的开会话记录里仍是请求的名字。
- Bridge 发起的会话，如果它的目录无法挂到工作区，仍然可用；它会出现在未分组的会话里。
