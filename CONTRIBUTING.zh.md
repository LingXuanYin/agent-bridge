# 参与贡献 Agent Bridge

[English](CONTRIBUTING.md) | 简体中文

感谢你的帮助。Bug 报告和功能请求请通过 [issue 模板](https://github.com/LingXuanYin/agent-bridge/issues/new/choose)提交。代码改动如果不只是小修小补，请先开一个 issue，这样在你花时间之前，我们可以先对齐方向。

## 开发环境

需要 Python 3.11 或更新版本。Bridge 本身除了 Python 没有别的构建步骤。

```sh
git clone https://github.com/LingXuanYin/agent-bridge.git
cd agent-bridge
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[test]"      # Windows：.venv\Scripts\python
```

`-e` 以可编辑模式安装 Bridge，所以 `agent-bridge`、`agent-bridge-session` 和 `agent-bridge-wake` 这几个命令运行的就是你的工作副本。用 `agent-bridge` 启动 Bridge（默认 `http://127.0.0.1:7788/`）；想试改动又不碰你平时的数据，就换一个端口和数据库：`AGENT_BRIDGE_PORT=7790 AGENT_BRIDGE_DB=/tmp/test-bridge.db agent-bridge`。

## 运行测试

有四条测试命令。只有第一条除了上面的虚拟环境之外什么都不需要。

| 命令 | 覆盖范围 | 需要 |
| --- | --- | --- |
| `.venv/bin/python -m pytest` | Bridge、REST/SSE/MCP API、Codex 和 Antigravity 的 hooks、会话 CLI、顾问、仪表盘、安全检查 | 只需 `[test]` 额外依赖。需要 `node` 或 dsh 可执行文件的测试在缺少它们时会自动跳过；少数只适用于 Windows 或只适用于 POSIX 的测试，在另一种系统上会跳过。 |
| `node --test integrations/dsh/test/*.test.js` | 对着假的 dsh 服务测试 dsh 插件 | Node.js，并且要先 `cd integrations/dsh && npm install`（会装 `@deepseek-ai/dsh-llm`）。在那个文件夹里运行 `npm test` 效果相同。 |
| `claude plugin test integrations/claude-mod` | Claude Code mod（`hooks/bridge.test.ts`） | Claude Code CLI（`claude`），要支持插件测试的版本。用 2.1.333 测试过。 |
| `claude plugin validate integrations/claude-mod` 和 `agy plugin validate .agents/plugins/agent-bridge --strict` | 插件清单 | 分别需要 Claude Code CLI（`claude`）和 Antigravity CLI（`agy`）。 |

说明：

- CI（`.github/workflows/ci.yml`）在 Ubuntu 和 Windows 上用 Python 3.11 和 3.13 运行 `pytest`，并运行 dsh 插件的 Node 测试。它不运行 `claude` 和 `agy` 命令，所以改了 `integrations/claude-mod` 或 `.agents/plugins/agent-bridge` 时请自己运行它们。
- 端到端的 dsh 测试（`tests/test_dsh_integration.py`）只在有真实的 dsh 可执行文件时运行：`DSH_BIN=/path/to/dsh python -m pytest -q tests/test_dsh_integration.py -s`。
- 如果你的 shell 让 HTTP 流量走代理，运行 `pytest` 时设置 `NO_PROXY='*'`：测试连的是 `127.0.0.1` 上的 Bridge。
- 涉及某个运行时集成的改动，请说明你在哪个宿主 CLI 版本上试过。不是每个人都有全部四种工具；请说明你没能测试的部分。

## 架构决策（ADR）

塑造 Bridge 边界的决策放在 [`docs/adr/`](docs/adr/) 里，每条一个编号的 Markdown 文件：`NNNN-short-slug.md`。在改动消息投递、会话启动，或 Bridge 可以启动或读取什么之前，请先读现有的这些（这些 ADR 只有英文）：

- [0001](docs/adr/0001-no-cli-wrapping-or-cold-wakeup.md)：Bridge 从不包装宿主 CLI，也不唤醒离线会话。
- [0002](docs/adr/0002-session-launch-and-relay-boundaries.md)：会话如何打开，以及 relay 和顾问的边界。
- [0003](docs/adr/0003-messages-without-kind-or-thread.md)：消息没有 kind，也没有 thread。

当一个改动难以回退、会让读代码的人意外，或者是在几个方案之间真正的权衡时，写一条新的 ADR。Bug 修复或常规功能不用写。照着现有文件的格式：

```markdown
# 0004: Short Title

Status: accepted
Amends: [0001](0001-no-cli-wrapping-or-cold-wakeup.md)   <!-- only if it changes an earlier ADR -->

What is decided, in a paragraph, in plain words. Then the reasons and the
trade-off you accept, as a short list.

## Consequences

- What this means for users, integrations or later changes.
```

用下一个空闲的编号。要改变旧 ADR 的含义，就新写一条带 `Amends:` 的，并在旧的那条上加一句简短的 “Amended” 说明，就像 ADR-0001 那样。使用 [GLOSSARY.md](GLOSSARY.md) 里的术语（Bridge、Peer、Message、Pair 等）。

## `agent-bridge-sessions` skill：保持五份完全一致

这个 skill 的文本有一份源文件 `skills/agent-bridge-sessions/SKILL.md`，以及每个插件各带的四份副本：

- `integrations/claude-mod/skills/agent-bridge-sessions/SKILL.md`
- `.agents/plugins/agent-bridge/skills/agent-bridge-sessions/SKILL.md`
- `integrations/codex/skills/agent-bridge-sessions/SKILL.md`
- `integrations/dsh/skills/agent-bridge-sessions/SKILL.md`

改源文件，然后把它复制到另外四处，让它们保持逐字节相同。`tests/test_session_cli.py` 里的测试 `test_skill_copies_are_byte_identical_to_source` 在它们不一致时会失败。保持 LF 换行（不要转成 CRLF），否则字节比较在 Windows 上会失败。

## 提交风格

提交遵循带 scope 的 Conventional Commits，用祈使句，用英文：

```
feat(advisor,codex,ui,relay): add ask_advisor MCP, Codex idle push launcher, live-only sessions
fix(codex): use Windows 8.3 short path in install.py to avoid cmd quote failures
refactor(protocol,ui,plugins): remove kind and thread, keep optional reply_to, pair breaker
chore: add GitHub CI and public repository metadata
```

- 历史中出现过的类型：`feat`、`fix`、`refactor`、`chore`。
- scope 是改动涉及的区域（`claude-mod`、`agy`、`codex`、`dsh`、`dashboard`、`mcp`、`protocol`、`bridge`、`ui`），一个改动跨多个区域时用逗号分隔。
- 发布提交以括号里的版本号结尾，例如 `(0.1.8)`。在同一次改动里更新 [CHANGELOG.md](CHANGELOG.md)，并把版本号在它出现的所有地方一起改：`pyproject.toml`、`src/agent_bridge/__init__.py`、`integrations/claude-mod/.claude-plugin/plugin.json`、`.claude-plugin/marketplace.json`、`integrations/dsh/package.json`（以及它的 lock 文件）和 `.agents/plugins/agent-bridge/plugin.json`。`tests/test_api.py` 和 `tests/test_agy_plugin.py` 也会断言版本号。

## Pull request

- 一个 PR 只做一件事。添加或更新测试；Python 测试套件在 Ubuntu 和 Windows 上都应保持通过。
- 当行为、命令或环境变量变化时，更新 README、对应的集成 README 和 CHANGELOG。让 `README.md` 和 `README.zh.md` 保持同步，其他每一对中英文文档（`*.zh.md`）也一样。
- Bridge 的边界（只监听本机回环、不包装或启动宿主 CLI——有记录在案的 `ask_advisor` 例外除外、不使用宿主的 IPC 凭据）是刻意的。要动这些边界的改动需要一条 ADR。
