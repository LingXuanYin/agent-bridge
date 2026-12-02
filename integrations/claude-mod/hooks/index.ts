import type { EngineInterface, Register, RenderElement } from 'claude-code'

// Agent Bridge as an in-process Claude Code mod. REST calls: see src/agent_bridge/api.py. Nothing blocks the session: the receive
// loop runs in the background and each network call is one `$.http.fetch`.

const DEFAULT_URL = 'http://127.0.0.1:7788'
const WAIT_SECONDS = 25 // long-poll length; $.http.fetch gives up after 30 s, so the Bridge must answer first
const RETRY_MS = 10_000
const PEERS_TTL_MS = 5_000
const BODY_MAX = 20_000 // characters of one body that go into the prompt
const RELAY_NAME = 'agent-bridge-relay' // the dedicated relay session's name and peer name

// `derived`: the name is the folder-based default (claude-<dir>); the Bridge may give it a suffix at register.
type Identity = { peer: string; url: string; workspace: string; explicitPeer: boolean; relayOnly: boolean; derived: boolean }
type Msg = { id: string; from: string; body: string; refs?: string[] }
type Relay = { peer: string; handle: string; message: Msg }
type Peer = { peer: string; runtime: string; status: string; handle: string }
type SendResult = { isDelivered: true } | { isDelivered: false; reason: string }

// Per-registration state, built in `register`. `gen` is bumped by every session.start and by
// a session.end that ends the session; a receive loop whose generation is stale stops.
type Ctx = {
  me?: Identity
  handle: string
  gen: number
  pending: Map<string, string> // sender -> id of the last message received from it; the next send to it replies to that
  peers?: { at: number; list: Peer[] }
}

const enc = encodeURIComponent
const str = (v: unknown): string | undefined => (typeof v === 'string' && v.trim() !== '' ? v.trim() : undefined)

// Runtime text in English or Chinese. AGENT_BRIDGE_LANG (starts with zh or en, regional forms like zh-CN accepted;
// any other value falls through) is read through the engine's env; otherwise the locale Intl reports decides
// (zh when it starts with zh).
const TEXT = {
  en: { expand: '  (Ctrl+O to expand)' },
  zh: { expand: '  (Ctrl+O 展开)' },
} as const
async function langOf($: EngineInterface): Promise<'zh' | 'en'> {
  const value = (str(await $.env.get('AGENT_BRIDGE_LANG')) ?? '').toLowerCase()
  if (value.startsWith('zh')) return 'zh'
  if (value.startsWith('en')) return 'en'
  let locale = ''
  try { locale = Intl.DateTimeFormat().resolvedOptions().locale || '' } catch { locale = '' }
  return locale.toLowerCase().startsWith('zh') ? 'zh' : 'en'
}

async function readJson($: EngineInterface, path: string): Promise<any> {
  try {
    if (!(await $.fs.exists(path))) return undefined
    const text = await $.fs.read(path)
    return typeof text === 'string' ? JSON.parse(text.replace(/^﻿/, '')) : undefined
  } catch (err) {
    $.ui.log(`[agent-bridge] ${path} ignored: ${String(err)}`, { to: 'debug' })
    return undefined
  }
}

// Peer names: the Bridge's rule (service.py _peer_name) and the characters it does not take.
const UNSAFE = /[\\/:*?"<>|\u0000-\u001f]/g
const DEVICE = /^(con|prn|aux|nul|com[1-9]|lpt[1-9])$/i

// A name usable as a peer name, or undefined: unsafe characters become '-'; '', '.', '..' and Windows device names are refused.
function usable(raw: string): string | undefined {
  const name = raw.replace(UNSAFE, '-').trim()
  if (name === '' || name === '.' || name === '..' || DEVICE.test(name.split('.')[0]!.trim())) return undefined
  return name
}

// The config directory: CLAUDE_CONFIG_DIR, else ~/.claude (the folder claude agents reads sessions/ from).
async function configDir($: EngineInterface): Promise<string> {
  return (await $.env.get('CLAUDE_CONFIG_DIR')) || `${(await $.env.get('USERPROFILE')) ?? (await $.env.get('HOME')) ?? ''}/.claude`
}

// The session's own name, as ListAgents and SendMessage spell it: the `name` of its record in <config dir>/sessions/
// (one <pid>.json per running Claude process), matched by sessionId. Undefined when no usable name is there.
async function nativeName($: EngineInterface, sessionId: string): Promise<string | undefined> {
  const dir = `${await configDir($)}/sessions`
  for (const entry of await $.fs.list(dir).catch(() => [])) {
    if (!/^\d+\.json$/.test(entry.name)) continue
    const text = await $.fs.read(`${dir}/${entry.name}`).catch(() => undefined)
    if (text === undefined) continue
    try {
      const record = JSON.parse(text) as { sessionId?: unknown; name?: unknown } | null
      if (record && record.sessionId === sessionId) return usable(str(record.name) ?? '')
    } catch {
      // a record half written: skipped
    }
  }
  return undefined
}

// Peer naming (the session's own name comes before the folder name): AGENT_BRIDGE_PEER, .agent-bridge.local.json,
// .agent-bridge.json (peers.claude or a flat peer; bridge_url), the session's name, then claude-<workspace basename>.
// The registry is read only when the three before it are empty.
async function identity($: EngineInterface, cwd: string, sessionId: string): Promise<Identity> {
  const files = [await readJson($, `${cwd}/.agent-bridge.local.json`), await readJson($, `${cwd}/.agent-bridge.json`)]
  const base = cwd.split(/[\\/]+/).filter(Boolean).pop() ?? 'workspace'
  const fallback = `claude-${base.replace(UNSAFE, '-').trim() || 'workspace'}`
  const explicit = str(await $.env.get('AGENT_BRIDGE_PEER'))
    ?? files.map(c => str(c?.peers?.claude) ?? str(c?.peer)).find(Boolean)
  const url = (str(await $.env.get('AGENT_BRIDGE_URL')) ?? files.map(c => str(c?.bridge_url)).find(Boolean) ?? DEFAULT_URL)
    .replace(/\/+$/, '') // the paths below start with '/': a trailing slash would make '//api/...'
  // The dedicated relay: AGENT_BRIDGE_RELAY_ONLY=1, or a session named agent-bridge-relay (a --bg session may not
  // carry the launcher's environment). It forwards Bridge messages to other sessions and never starts a turn.
  // The registry is read only when no explicit name is set, so start the relay outside a configured workspace.
  const native = explicit === undefined ? await nativeName($, sessionId) : undefined
  if ((await $.env.get('AGENT_BRIDGE_RELAY_ONLY')) === '1' || native === RELAY_NAME) {
    return { peer: RELAY_NAME, url, workspace: cwd, explicitPeer: true, relayOnly: true, derived: false }
  }
  const peer = explicit ?? native ?? fallback
  return { peer, url, workspace: cwd, explicitPeer: explicit !== undefined, relayOnly: false, derived: explicit === undefined && native === undefined }
}

async function http($: EngineInterface, base: string, method: string, path: string, body?: unknown): Promise<{ status: number; text: string }> {
  const init = body === undefined ? { method } : { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }
  const r = await $.http.fetch(base + path, init)
  return { status: r.status, text: r.text }
}

async function registerPeer($: EngineInterface, ctx: Ctx, me: Identity): Promise<number> {
  const r = await http($, me.url, 'POST', '/api/peers/register', {
    peer: me.peer, runtime: 'claude', handle: ctx.handle, workspace: me.workspace, ...(me.relayOnly ? { meta: { role: 'relay' } } : {}),
    ...(me.derived ? { derived: true } : {}),
  })
  if (r.status !== 200) $.ui.log(`[agent-bridge] register ${me.peer}: HTTP ${r.status}`, { to: 'debug' })
  else {
    // The Bridge answers with the final name; the receive loop, sends and acks all use `me.peer` from here on.
    const final = (() => { try { return str(JSON.parse(r.text)?.peer) } catch { return undefined } })()
    if (final !== undefined) me.peer = final
  }
  return r.status
}

// Cached for a few seconds: GET /api/peers on every send would be wasteful. Bridge unreachable = no peers.
async function peers($: EngineInterface, ctx: Ctx, me: Identity): Promise<Peer[]> {
  const now = await $.clock.now()
  if (ctx.peers && now - ctx.peers.at < PEERS_TTL_MS) return ctx.peers.list
  let list: Peer[] = []
  try {
    const r = await http($, me.url, 'GET', '/api/peers')
    if (r.status === 200) list = JSON.parse(r.text).peers ?? []
  } catch {
    // unreachable: no peers this time
  }
  ctx.peers = { at: now, list }
  return list
}

// The Bridge target of a SendMessage recipient, or undefined for a native Claude recipient.
async function bridgeTarget($: EngineInterface, ctx: Ctx, me: Identity, to: string): Promise<string | undefined> {
  if (to === '*') return '*'
  if (to.startsWith('bridge:')) return to.slice('bridge:'.length).trim() || undefined
  const list = await peers($, ctx, me)
  const p = list.find(x => x.peer === to)
  if (p) return p.runtime !== 'claude' ? to : undefined
  // A Bridge peer named by its handle (its session id): the Bridge resolves the handle to the peer name.
  const byHandle = list.find(x => x.handle === to && x.runtime !== 'claude')
  return byHandle ? to : undefined
}

function detail(text: string): string {
  try {
    const j = JSON.parse(text)
    return String(j.detail ?? j.error ?? text)
  } catch {
    return text.slice(0, 200)
  }
}

async function sendBridge($: EngineInterface, ctx: Ctx, me: Identity, target: string, text: string): Promise<SendResult> {
  const replyTo = target === '*' ? undefined : ctx.pending.get(target)
  try {
    const r = await http($, me.url, 'POST', '/api/messages', {
      from: me.peer, to: target, body: text, ...(replyTo ? { reply_to: replyTo } : {}),
    })
    // A reply answers the message once; a 5xx keeps it, so a retry still carries reply_to.
    if (replyTo && r.status < 500 && ctx.pending.get(target) === replyTo) ctx.pending.delete(target)
    if (r.status === 200 || r.status === 201) return { isDelivered: true }
    return { isDelivered: false, reason: `Agent Bridge refused the message (HTTP ${r.status}): ${detail(r.text)}` }
  } catch (err) {
    return { isDelivered: false, reason: `Agent Bridge is unreachable: ${String(err)}` }
  }
}

// Native Claude-to-Claude traffic, reported for the dashboard. Fire and forget: the native send never waits.
// Skip Claude Code's internal ephemeral subagent IDs (17-char `a` + 16 hex digits) so they do not clutter the stream.
const INTERNAL_SUBAGENT_ID = /^a[0-9a-f]{16}$/
function observe($: EngineInterface, me: Identity, to: string, text: string): void {
  if (INTERNAL_SUBAGENT_ID.test(to)) return
  http($, me.url, 'POST', '/api/messages', { from: me.peer, to, body: text, observe_only: true }).catch(() => undefined)
}

async function listing($: EngineInterface, ctx: Ctx, me: Identity): Promise<string[]> {
  return (await peers($, ctx, me))
    .filter(p => p.runtime !== 'claude' && p.status !== 'offline')
    .map(p => `  ${p.peer} [bridge]  ·  ${p.runtime}  ·  ${p.status}  ·  via Agent Bridge`)
}

function format(m: Msg): string {
  const body = String(m.body ?? '')
  const shown = body.length > BODY_MAX ? `${body.slice(0, BODY_MAX)}\n[truncated: ${body.length - BODY_MAX} more characters]` : body
  const refs = m.refs?.length ? [`refs: ${m.refs.join(', ')}`] : []
  return [`[agent-bridge] ${m.from} · ${m.id}`, shown, ...refs].join('\n')
}

type DeliveredItem = { from: string; id: string; body: string }
// The envelope is `from · id`; the retired `from · kind · id` form is still parsed (a transcript may hold it).
const BRIDGE_HEADER = /^\[agent-bridge\] ([^\n]+?) · (?:(?:request|reply|notice) · )?(\S+)$/

// Parse formatted `[agent-bridge]` message block(s) back into structured items for transcript rendering.
function parseDelivered(text: string): DeliveredItem[] {
  const lines = text.replace(/\r\n?/g, '\n').split('\n')
  const items: DeliveredItem[] = []
  let cur: { from: string; id: string; bodyLines: string[] } | undefined
  for (const line of lines) {
    const m = BRIDGE_HEADER.exec(line)
    if (m) {
      if (cur) items.push({ from: cur.from, id: cur.id, body: cur.bodyLines.join('\n').trim() })
      cur = { from: m[1]!, id: m[2]!, bodyLines: [] }
    } else if (cur) {
      cur.bodyLines.push(line)
    }
  }
  if (cur) items.push({ from: cur.from, id: cur.id, body: cur.bodyLines.join('\n').trim() })
  return items
}

function previewLine(body: string, max = 96): { text: string; truncated: boolean } {
  const nonEmpty = body.split('\n').map(l => l.trim()).filter(Boolean)
  const first = nonEmpty[0] ?? ''
  if (first.length > max) return { text: `${first.slice(0, max - 1)}…`, truncated: true }
  return { text: first, truncated: nonEmpty.length > 1 }
}

// Submit first, ack only after the prompt went in. A refused prompt ({ drop }) counts as a failure.
// On failure nothing is acked: wait never returns a delivered message again, so it stays unacked on the Bridge.
async function deliver($: EngineInterface, ctx: Ctx, me: Identity, msgs: Msg[]): Promise<void> {
  try {
    const sent = await $.prompt.submit({ text: msgs.map(format).join('\n\n') })
    if (typeof sent.drop === 'string') throw new Error(`refused: ${sent.drop}`)
  } catch (err) {
    $.ui.log(`[agent-bridge] not delivered to the session, left unacked: ${msgs.map(m => m.id).join(', ')} (${String(err)})`, { to: 'transcript' })
    return
  }
  for (const m of msgs) {
    ctx.pending.set(m.from, m.id)
    try {
      const r = await http($, me.url, 'POST', `/api/messages/${enc(m.id)}/ack`, { peer: me.peer })
      if (r.status !== 200) $.ui.log(`[agent-bridge] ack ${m.id}: HTTP ${r.status}`, { to: 'debug' })
    } catch (err) {
      $.ui.log(`[agent-bridge] ack ${m.id}: ${String(err)}`, { to: 'debug' })
    }
  }
}

// Messages for another online Claude session, handed to this one by the Bridge: sent natively, so that session
// shows them as a message from a session (its own ui.render draws the Bridge sender), then acked as that peer.
async function forward($: EngineInterface, me: Identity, relays: Relay[]): Promise<void> {
  for (const { peer, handle, message } of relays) {
    try {
      const note = `\n[reply to Bridge peer ${message.from}, not the relaying session]`
      const sent = await $.session.send({ to: { sessionId: handle }, text: format(message) + note })
      if (!sent.isDelivered) {
        $.ui.log(`[agent-bridge] relay ${message.id} to ${peer} not delivered, left unacked: ${sent.reason}`, { to: 'debug' })
        continue
      }
      const r = await http($, me.url, 'POST', `/api/messages/${enc(message.id)}/ack`, { peer })
      if (r.status !== 200) $.ui.log(`[agent-bridge] ack ${message.id} for ${peer}: HTTP ${r.status}`, { to: 'debug' })
    } catch (err) {
      $.ui.log(`[agent-bridge] relay ${message.id} to ${peer}: ${String(err)}`, { to: 'debug' })
    }
  }
}

async function bind($: EngineInterface, ctx: Ctx, cwd: string): Promise<void> {
  const handle = await $.session.id()
  const me = await identity($, cwd, handle)
  if (handle !== ctx.handle) ctx.pending.clear()
  ctx.me = me
  ctx.handle = handle
  try {
    await registerPeer($, ctx, me) // one attempt; the loop registers again on 409
  } catch (err) {
    $.ui.log(`[agent-bridge] register: ${String(err)}`, { to: 'debug' })
  }
  void receive($, ctx, me, ++ctx.gen)
}

async function receive($: EngineInterface, ctx: Ctx, me: Identity, gen: number): Promise<void> {
  while (ctx.gen === gen) {
    try {
      const liveHandle = await $.session.id()
      if (liveHandle && liveHandle !== ctx.handle) {
        // Session switched (e.g. /resume or /clear) before bind ran: rebind to the new session id and peer name.
        await bind($, ctx, me.workspace)
        return
      }
      const r = await http($, me.url, 'GET', `/api/peers/${enc(me.peer)}/wait?handle=${enc(ctx.handle)}&timeout=${WAIT_SECONDS}&relay=${me.relayOnly ? 'only' : '1'}`)
      if (ctx.gen !== gen) return
      if (r.status === 409) {
        // Not registered (the Bridge restarted, or the peer was dropped): register again, then wait.
        if ((await registerPeer($, ctx, me)) !== 200) await $.clock.sleep(RETRY_MS)
        continue
      }
      const res = r.status === 200 ? JSON.parse(r.text) : undefined
      if (res?.status === 'superseded') {
        const afterHandle = await $.session.id()
        if (afterHandle && afterHandle !== ctx.handle) {
          await bind($, ctx, me.workspace)
          return
        }
        $.ui.log(`[agent-bridge] ${me.peer}: superseded (another waiter or registration took the peer), receive loop stops`, { to: 'debug' })
        return
      }
      if (res?.status === 'timeout') {
        // Catch /rename or delayed sessions/<pid>.json flush after /resume without adding I/O to active turns.
        if (!me.explicitPeer) {
          const renamed = await nativeName($, ctx.handle)
          if (renamed && renamed !== me.peer) {
            await bind($, ctx, me.workspace)
            return
          }
        }
        continue
      }
      if (res?.status !== 'messages') throw new Error(`wait answered HTTP ${r.status}`)
      // The Bridge already marked these delivered: deliver them even if this loop has gone stale.
      if (res.messages.length > 0 && !me.relayOnly) await deliver($, ctx, me, res.messages) // the relay never prompts itself
      if (Array.isArray(res.relay) && res.relay.length > 0) await forward($, me, res.relay)
    } catch (err) {
      $.ui.log(`[agent-bridge] receive: ${String(err)}; retrying in ${RETRY_MS / 1000} s`, { to: 'debug' })
      await $.clock.sleep(RETRY_MS)
    }
  }
}

export const register: Register = (on) => {
  const ctx: Ctx = { handle: '', gen: 0, pending: new Map() }

  on('session.start', async ($, e, next) => {
    await bind($, ctx, e.cwd)
    return next(e)
  })

  // /resume and /clear replace the session inside the same process without firing session.start again;
  // classic.SessionStart fires once the new session is active, so rebind right away.
  on('classic.SessionStart', async ($, e, next) => {
    const r = await next(e)
    if (e.source === 'resume' || e.source === 'clear') await bind($, ctx, e.cwd)
    return r
  })

  on('session.end', ($, e, next) => {
    // /clear and /resume keep the process going under a new session id; only stop on actual exit.
    if (e.reason !== 'clear' && e.reason !== 'resume') ctx.gen++
    return next(e)
  })

  on('tool.call', { tool: 'ListAgents' }, async ($, e, next) => {
    const r: any = await next(e)
    if (!ctx.me || typeof r.result?.listing !== 'string') return r
    try {
      const rows = await listing($, ctx, ctx.me)
      if (rows.length === 0) return r
      return { ...r, result: { ...r.result, listing: [r.result.listing, '', '  Agent Bridge peers:', ...rows].join('\n') } }
    } catch (err) {
      $.ui.log(`[agent-bridge] ListAgents: ${String(err)}`, { to: 'debug' })
      return r
    }
  })

  // One unmatched registration for session.send (validate allows only one).
  on('session.send', async ($, e, next) => {
    if (!ctx.me) return next(e)
    const target = await bridgeTarget($, ctx, ctx.me, e.to)
    if (target === undefined) {
      if (e.origin.kind === 'model') observe($, ctx.me, e.to, e.text)
      return next(e)
    }
    return sendBridge($, ctx, ctx.me, target, e.text)
  }).catch(($, e, next) => {
    // An explicit Bridge target never falls through to a native send; anything else is the native path.
    if (e.to === '*' || e.to.startsWith('bridge:')) return { isDelivered: false, reason: 'Agent Bridge hook failed' } satisfies SendResult
    return next(e)
  })

  // A Bridge message another session forwarded here (see forward): remember its sender, so a SendMessage
  // answer to that sender carries reply_to.
  on('session.receive', (_, e, next) => {
    if (ctx.me?.relayOnly) return { consumed: 'the Agent Bridge relay session takes no messages' } // no turn, no tokens
    if (e.agentId === undefined && (e.origin.kind === 'peer' || e.origin.kind === 'peer-send-message')) {
      for (const item of parseDelivered(e.text)) ctx.pending.set(item.from, item.id)
    }
    return next(e)
  })

  // Render Bridge deliveries as `Message from <Bridge sender>`. A forwarded one (origin peer) is drawn whole, its
  // label included; a prompt.submit fallback (origin plugin) keeps the engine's plugin label above this row.
  on('ui.render', { component: 'UserMessage' }, async ($, e, next) => {
    const origin = e.props.origin
    const ours = origin.kind === 'plugin'
      ? origin.name === 'agent-bridge' || origin.name.startsWith('agent-bridge@')
      : origin.kind === 'peer' || origin.kind === 'peer-send-message'
    if (!ours) return next(e)
    const items = parseDelivered(e.props.text)
    if (items.length === 0) return next(e)
    const { Box, Text } = $.ui.resolve(e)
    const tx = TEXT[await langOf($)]
    if (!e.props.isExpanded) {
      return h(
        Box,
        { flexDirection: 'column' },
        ...items.map(item => {
          const p = previewLine(item.body)
          const suffix = p.truncated ? tx.expand : ''
          return h(
            Box,
            { flexDirection: 'row' },
            h(Text, { color: 'cyan', bold: true }, `Message from ${item.from}`),
            p.text ? h(Text, { dimColor: true }, `  ${p.text}${suffix}`) : h(Text, { dimColor: true }, ''),
          )
        }),
      ) as RenderElement
    }
    return h(
      Box,
      { flexDirection: 'column' },
      ...items.map((item, idx) =>
        h(
          Box,
          { flexDirection: 'column', marginTop: idx === 0 ? 0 : 1 },
          h(
            Box,
            { flexDirection: 'row' },
            h(Text, { color: 'cyan', bold: true }, `Message from ${item.from}`),
            h(Text, { dimColor: true }, ` · ${item.id}`),
          ),
          h(Box, { paddingLeft: 2 }, h(Text, {}, item.body)),
        ),
      ),
    ) as RenderElement
  })
}
