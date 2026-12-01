# Contributing to Agent Bridge

English | [简体中文](CONTRIBUTING.zh.md)

Thanks for helping. Bug reports and feature requests go through the [issue templates](https://github.com/LingXuanYin/agent-bridge/issues/new/choose). For a code change, open an issue first if it is more than a small fix, so we can agree on the direction before you spend time on it.

## Development setup

You need Python 3.11 or newer. The Bridge itself has no non-Python build step.

```sh
git clone https://github.com/LingXuanYin/agent-bridge.git
cd agent-bridge
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[test]"      # Windows: .venv\Scripts\python
```

`-e` installs the Bridge in editable mode, so the `agent-bridge`, `agent-bridge-session` and `agent-bridge-wake` commands run your working copy. Start the Bridge with `agent-bridge` (default `http://127.0.0.1:7788/`); to try changes without touching your normal data, use another port and database: `AGENT_BRIDGE_PORT=7790 AGENT_BRIDGE_DB=/tmp/test-bridge.db agent-bridge`.

## Running the tests

There are four test commands. Only the first needs nothing but the virtual environment above.

| Command | What it covers | Needs |
| --- | --- | --- |
| `.venv/bin/python -m pytest` | The Bridge, the REST/SSE/MCP API, the Codex and Antigravity hooks, the session CLI, the advisor, the dashboard, security checks | The `[test]` extra only. Tests that need `node` or a dsh executable skip themselves when it is missing; a few Windows-only or POSIX-only tests skip on the other system. |
| `node --test integrations/dsh/test/*.test.js` | The dsh plugin against fake dsh services | Node.js and `cd integrations/dsh && npm install` first (installs `@deepseek-ai/dsh-llm`). `npm test` in that folder does the same. |
| `claude plugin test integrations/claude-mod` | The Claude Code mod (`hooks/bridge.test.ts`) | The Claude Code CLI (`claude`), a build that supports plugin tests. Tested with 2.1.333. |
| `claude plugin validate integrations/claude-mod` and `agy plugin validate .agents/plugins/agent-bridge --strict` | Plugin manifests | The Claude Code CLI (`claude`) and the Antigravity CLI (`agy`) respectively. |

Notes:

- CI (`.github/workflows/ci.yml`) runs `pytest` on Ubuntu and Windows with Python 3.11 and 3.13, and the dsh plugin's Node tests. It does not run the `claude` and `agy` commands, so run those yourself when you change `integrations/claude-mod` or `.agents/plugins/agent-bridge`.
- The end-to-end dsh test (`tests/test_dsh_integration.py`) runs only when a real dsh executable is available: `DSH_BIN=/path/to/dsh python -m pytest -q tests/test_dsh_integration.py -s`.
- If your shell sends HTTP traffic through a proxy, set `NO_PROXY='*'` when running `pytest`: the tests talk to a Bridge on `127.0.0.1`.
- A change that touches a runtime integration should say which host CLI version you tried it on. Not everyone has all four tools; say what you could not test.

## Architecture decisions (ADRs)

Decisions that shape the Bridge's boundaries live in [`docs/adr/`](docs/adr/), one numbered Markdown file each: `NNNN-short-slug.md`. Read the existing ones before changing delivery, session launching, or what the Bridge may start or read:

- [0001](docs/adr/0001-no-cli-wrapping-or-cold-wakeup.md): the Bridge never wraps host CLIs or wakes offline sessions.
- [0002](docs/adr/0002-session-launch-and-relay-boundaries.md): how sessions are opened, and the relay and advisor boundaries.
- [0003](docs/adr/0003-messages-without-kind-or-thread.md): a message has no kind and no thread.

Write a new ADR when a change is hard to reverse, would surprise a reader of the code, or is a real trade-off between options. Do not write one for a bug fix or a routine feature. Follow the existing files:

```markdown
# 0004: Short Title

Status: accepted
Amends: [0001](0001-no-cli-wrapping-or-cold-wakeup.md)   <!-- only if it changes an earlier ADR -->

What is decided, in a paragraph, in plain words. Then the reasons and the
trade-off you accept, as a short list.

## Consequences

- What this means for users, integrations or later changes.
```

Use the next free number. To change an old ADR's meaning, add a new one with `Amends:` and put a short "Amended" note on the old one, as ADR-0001 does. Use the terms in [GLOSSARY.md](GLOSSARY.md) (Bridge, Peer, Message, Pair, ...).

## The `agent-bridge-sessions` skill: keep five copies identical

The skill text exists once as the source, `skills/agent-bridge-sessions/SKILL.md`, and four copies that each plugin ships:

- `integrations/claude-mod/skills/agent-bridge-sessions/SKILL.md`
- `.agents/plugins/agent-bridge/skills/agent-bridge-sessions/SKILL.md`
- `integrations/codex/skills/agent-bridge-sessions/SKILL.md`
- `integrations/dsh/skills/agent-bridge-sessions/SKILL.md`

Edit the source, then copy it over the other four so they stay byte-identical. The test `test_skill_copies_are_byte_identical_to_source` in `tests/test_session_cli.py` fails when they differ. Keep LF line endings (no CRLF conversion), or the byte comparison fails on Windows.

## Commit style

Commits follow Conventional Commits with a scope, in the imperative, in English:

```
feat(advisor,codex,ui,relay): add ask_advisor MCP, Codex idle push launcher, live-only sessions
fix(codex): use Windows 8.3 short path in install.py to avoid cmd quote failures
refactor(protocol,ui,plugins): remove kind and thread, keep optional reply_to, pair breaker
chore: add GitHub CI and public repository metadata
```

- Types seen in the history: `feat`, `fix`, `refactor`, `chore`.
- Scope is the area touched (`claude-mod`, `agy`, `codex`, `dsh`, `dashboard`, `mcp`, `protocol`, `bridge`, `ui`), comma-separated when a change spans several.
- Release commits end with the version in parentheses, for example `(0.1.8)`. Update [CHANGELOG.md](CHANGELOG.md) in the same change, and bump the version everywhere it appears: `pyproject.toml`, `src/agent_bridge/__init__.py`, `integrations/claude-mod/.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json`, `integrations/dsh/package.json` (and its lock file), and `.agents/plugins/agent-bridge/plugin.json`. `tests/test_api.py` and `tests/test_agy_plugin.py` assert the version too.

## Pull requests

- Keep a PR to one change. Add or update tests; the Python suite should stay green on both Ubuntu and Windows.
- Update the README, the integration README and the CHANGELOG when behavior, commands or environment variables change. Keep `README.md` and `README.zh.md` in step, and every other English / Chinese pair (`*.zh.md`) too.
- The Bridge's boundaries (loopback only, no wrapping or launching host CLIs except the documented `ask_advisor` exception, no use of host IPC credentials) are deliberate. A change that moves them needs an ADR.
