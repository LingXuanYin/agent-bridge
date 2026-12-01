---
name: agent-bridge-sessions
description: Find other agent sessions (Claude Code, Codex, Antigravity) on the Agent Bridge and open a new independent session for one of them. Use when work should go to a session of its own, not to a subagent inside this one.
---

# Agent Bridge sessions

A **session** opened here is a new, independent, visible session of Claude Code, Codex or Antigravity. It registers on the Agent Bridge as a Peer of its own, keeps its own context, and talks to you only through Bridge messages. It is not a subagent: it does not run inside your turn and does not report back by itself.

## Find sessions

- `list_peers` (MCP) lists every Peer: name, runtime, status (`busy`, `idle`, `offline`), workspace. Filter with `runtime` and `workspace`.
- `list_sessions` (MCP), or `agent-bridge-session list`, lists the sessions opened through this skill: who opened them, runtime, peer, handle, pid, cwd, and whether they are alive.

Message a live Peer with `send_message` instead of opening a new session for the same work.

## Open a session

1. Pick a peer name nobody uses (`list_peers`). A name already online is refused: message that Peer instead.
2. Run in your own shell (Bash, `run_command`, Codex's shell):

   ```
   agent-bridge-session start --runtime claude|codex --cwd <dir> --name <peer name> --from <your peer name>
   ```

   Optional: `--model`, `--effort`, and `--task "<text>"` from a POSIX shell. The MCP tool `launch_session` returns this command for Claude and Codex; run it yourself, so the new window has your own permissions and environment. It leaves the task out, because free text does not survive every shell's quoting: once the command prints `"registered": true`, send the task with `send_message`.
3. The script opens the window and waits until the session registers. It prints JSON with `peer`, `handle`, `pid` (Claude only) and `registered`.

For Antigravity, `launch_session` with runtime `antigravity` does everything itself: the Bridge, running inside the Antigravity App, opens the conversation, registers it under your name for it, and sends the task. It answers with the launch at once.

Why the task goes as a Bridge message and not as the session's first prompt: a first prompt reads as typed by the human, and the new session would take you for its human. A Codex session needs a first prompt to start at all; the script gives it one fixed opening line that names you, and the task still arrives as your Bridge message.

## After opening

- The new session replies to you with `send_message` (kind `reply`). Wait for that reply; do not poll its screen.
- Write each follow-up as a Bridge message to its peer name.
- Close it when its work is done: end the process by the `pid` in the output, or ask the human to close the window.

## Limits

- A session opened from an elevated (administrator) terminal is elevated; one opened from a normal terminal is not. Claude sessions at different levels cannot message each other natively.
- An idle Codex session receives Bridge messages at its next turn, not before, and after a few idle minutes it shows as `offline` while its window is still open. Check `list_sessions` before reusing its name: opening a new session under that name takes the name over.
- The Bridge opens a session only when asked to (Antigravity), never spawns a CLI process, and never wakes an offline session.
