// Agent Bridge plugin for DeepSeek Harness (dsh).
//
// Each dsh session becomes a Bridge peer: Bridge messages are pushed into the
// session as follow-up turns, and replies go out through the Bridge's MCP tools.
// When the Bridge asks, a running dsh opens a new session for a peer (the
// launcher). The plugin uses only dsh's public plugin API and the Bridge's HTTP API.

import { randomBytes, randomUUID } from 'node:crypto'
import fs from 'node:fs'
import { createUserMessage } from '@deepseek-ai/dsh-llm'

/**
 * @typedef {object} PluginConfig
 * @property {string} [bridgeUrl] Bridge base URL. Default: `AGENT_BRIDGE_URL` or `http://127.0.0.1:7788`.
 * @property {string} [peerPrefix] Prefix of the peer name given to sessions the user opens. Default `dsh`.
 * @property {boolean} [launcher] Serve the Bridge's launch requests. Default `true`.
 */

export const name = 'agent-bridge-dsh'
export const inject = ['agents', 'mcpManager']

const DEFAULT_BRIDGE_URL = 'http://127.0.0.1:7788'
const LOG_PREFIX = '[agent-bridge]'
const SESSION_PREFIX = 'session-'
const IDENTITY_SECTION = 'agent-bridge-identity'
const WAIT_TIMEOUT_SEC = 50
const LAUNCHER_TIMEOUT_SEC = 20
const BACKOFF_MIN_MS = 1000
const BACKOFF_MAX_MS = 15000
const DELIVERED_MAX = 500 // message ids remembered per session, so one handed out twice is not shown twice

/** Error answered by the Bridge (non-2xx). */
export class BridgeError extends Error {
  /**
   * @param {number} status HTTP status.
   * @param {string | undefined} code Bridge error code (`error` field), when given.
   * @param {string} detail Human-readable detail.
   */
  constructor(status, code, detail) {
    super(`bridge ${status}${code ? ` ${code}` : ''}: ${detail}`)
    this.status = status
    this.code = code
  }
}

/**
 * Resolve plugin options from the (possibly absent) Cordis config.
 * @param {PluginConfig | undefined} config
 * @returns {{ bridgeUrl: string, peerPrefix: string, launcher: boolean }}
 */
export function resolveOptions(config = {}) {
  const env = typeof process !== 'undefined' ? process.env.AGENT_BRIDGE_URL : undefined
  const bridgeUrl = String(config.bridgeUrl ?? env ?? DEFAULT_BRIDGE_URL).replace(/\/+$/, '')
  const peerPrefix = String(config.peerPrefix ?? 'dsh')
  const launcher = config.launcher ?? true
  if (!/^https?:\/\//.test(bridgeUrl)) throw new Error(`${LOG_PREFIX} bridgeUrl must be an http(s) URL: ${bridgeUrl}`)
  if (!peerPrefix) throw new Error(`${LOG_PREFIX} peerPrefix must not be empty`)
  if (typeof launcher !== 'boolean') throw new Error(`${LOG_PREFIX} launcher must be a boolean`)
  return { bridgeUrl, peerPrefix, launcher }
}

/**
 * Peer name for a session the user opened (not one the Bridge asked for).
 * @param {string} sessionId
 * @param {string} prefix
 * @returns {string}
 */
export function defaultPeerName(sessionId, prefix) {
  const rest = sessionId.startsWith(SESSION_PREFIX) ? sessionId.slice(SESSION_PREFIX.length) : sessionId
  return `${prefix}-${rest.slice(0, 8)}`
}

// Runtime text in English or Chinese (see lang()). The envelope and the ids never change.
const TEXT = {
  en: {
    hint: (peer, from, id) => `(This is a Bridge message, not typed by the user. To reply, call mcp__agent-bridge__send_message with `
      + `from_peer="${peer}", to="${from}", reply_to="${id}". If no reply is needed, do not just say "received".)`,
    identity: (peer) => `Your peer name on the Agent Bridge is ${peer}. The Agent Bridge is the channel for AI sessions on this machine `
      + `(Claude Code, Codex, Antigravity, DeepSeek Harness) to message each other. `
      + `To send or reply to a Bridge message, always use mcp__agent-bridge__send_message (with from_peer set to ${peer}). `
      + `To see other sessions, use mcp__agent-bridge__list_peers. The send_message and list_agents tools that come with dsh are only for your own sub-agents; they cannot reach the Bridge.`,
  },
  zh: {
    hint: (peer, from, id) => `（这是 Bridge 消息，不是用户本人输入。回复请调用 mcp__agent-bridge__send_message，`
      + `from_peer="${peer}"，to="${from}"，reply_to="${id}"；不需要接话就不要回「收到」。）`,
    identity: (peer) => `你在 Agent Bridge 上的 Peer 名是 ${peer}。Bridge 是本机多个 AI 会话（Claude Code、Codex、Antigravity、DeepSeek Harness）互发消息的通道。`
      + `发 Bridge 消息、回复 Bridge 消息一律用 mcp__agent-bridge__send_message（from_peer 填 ${peer}），`
      + `查看其他会话用 mcp__agent-bridge__list_peers；dsh 自带的 send_message、list_agents 只用于你自己的子 agent，不能发到 Bridge。`,
  },
}

/**
 * "zh" or "en": AGENT_BRIDGE_LANG when it starts with zh or en (regional forms like zh-CN accepted; any other
 * value falls through), else the locale Intl reports (zh when it starts with zh). Never throws.
 * @returns {'zh' | 'en'}
 */
export function lang() {
  const env = typeof process !== 'undefined' ? process.env.AGENT_BRIDGE_LANG : undefined
  const value = String(env ?? '').trim().toLowerCase()
  if (value.startsWith('zh')) return 'zh'
  if (value.startsWith('en')) return 'en'
  let locale = ''
  try { locale = Intl.DateTimeFormat().resolvedOptions().locale || '' } catch { locale = '' }
  return locale.toLowerCase().startsWith('zh') ? 'zh' : 'en'
}

/**
 * The text a Bridge message becomes in the session. The model sees only this text,
 * so it has to say who sent the message and how to reply.
 * @param {{ id: string, from: string, body: string }} message
 * @param {string} peer The peer name this session has on the Bridge.
 * @returns {string}
 */
export function formatBridgeMessage(message, peer) {
  const head = `[agent-bridge] ${message.from} · ${message.id}`
  const body = String(message.body ?? '')
  const hint = TEXT[lang()].hint(peer, message.from, message.id)
  return `${head}\n${body}\n\n${hint}`
}

/**
 * The per-session system prompt section that gives the session its peer name.
 * @param {string} peer
 * @returns {string}
 */
export function identityText(peer) {
  return TEXT[lang()].identity(peer)
}

const enc = (value) => encodeURIComponent(value)

/** Sleep for `ms`, or until `signal` aborts (then resolve early). */
function sleep(ms, signal) {
  return new Promise((resolve) => {
    if (signal?.aborted) return resolve()
    const onAbort = () => { clearTimeout(timer); resolve() }
    const timer = setTimeout(() => { signal?.removeEventListener('abort', onAbort); resolve() }, ms)
    signal?.addEventListener('abort', onAbort, { once: true })
  })
}

/** Exponential backoff for the Nth consecutive failure (1-based), capped. */
function backoffMs(failures) {
  return Math.min(BACKOFF_MIN_MS * 2 ** Math.max(0, failures - 1), BACKOFF_MAX_MS)
}

/**
 * Minimal JSON client for the Bridge HTTP API.
 * @param {string} bridgeUrl
 */
function createBridgeClient(bridgeUrl) {
  return async function request(method, path, { body, signal } = {}) {
    const init = { method, signal }
    if (body !== undefined) {
      init.headers = { 'content-type': 'application/json' }
      init.body = JSON.stringify(body)
    }
    const response = await fetch(bridgeUrl + path, init)
    const text = await response.text()
    let data = null
    try { data = text ? JSON.parse(text) : null } catch { data = null }
    if (!response.ok) throw new BridgeError(response.status, data?.error, data?.detail ?? text)
    return data
  }
}

/**
 * Cordis plugin entry point.
 * @param {any} ctx Cordis context (agents, mcpManager, on, get, logger).
 * @param {PluginConfig} [config]
 */
export function apply(ctx, config) {
  const options = resolveOptions(config)
  const request = createBridgeClient(options.bridgeUrl)
  const logger = makeLogger(ctx)
  const lifetime = new AbortController()
  const links = new Map() // session id -> live peer link (one wait loop each)
  const launched = new Map() // session id -> peer name the Bridge asked for
  const derivedNames = new Map() // session id -> final name the Bridge gave a default (folder-free) peer name
  const identified = new WeakSet() // agents that already carry the identity section
  const deliveredTo = new WeakMap() // agent -> ids of the messages put into its session (outlives a restarted link)
  const hostId = `dsh-host-${randomBytes(4).toString('hex')}`

  try {
    // Allow long-running Bridge MCP calls (such as launch_session waiting for a new session to register).
    ctx.mcpManager.register('agent-bridge', {
      transport: 'streamable-http',
      url: `${options.bridgeUrl}/mcp`,
      toolCallTimeoutMs: 30 * 60 * 1000,
    })
  } catch (error) {
    logger.warn(`MCP server not registered: ${errorText(error)}`)
  }

  const peerOf = (agent) => launched.get(agent.id) ?? derivedNames.get(agent.id) ?? defaultPeerName(agent.id, options.peerPrefix)
  const isSubagent = (agent) => {
    const header = agent.session?.header
    return header?.origin === 'subagent' // parentSession alone is fork lineage: a fork is a top-level session
  }
  const isLive = (agent) => ctx.agents.get(agent.id) === agent

  function setIdentity(agent, peer) {
    try {
      agent.ctx.systemPrompt.section({ name: IDENTITY_SECTION, order: 900, interpolate: false, text: identityText(peer) })
    } catch (error) {
      logger.warn(`identity section not added for ${agent.id}: ${errorText(error)}`)
    }
  }

  function addIdentity(agent, peer) {
    if (identified.has(agent)) return
    identified.add(agent)
    setIdentity(agent, peer)
  }

  /** The Bridge gave a derived name another name (a suffix): the link, the identity text and later calls use it. */
  function adoptName(link, name) {
    if (typeof name !== 'string' || name === '' || name === link.peer) return
    link.peer = name
    if (!launched.has(link.agent.id)) derivedNames.set(link.agent.id, name)
    setIdentity(link.agent, name)
  }

  /** A top-level agent appeared (or existed at startup): give it its identity, and link it once it runs. */
  function onAgentSeen(agent) {
    if (isSubagent(agent)) return
    addIdentity(agent, peerOf(agent))
    if (agent.status === 'running') startLink(agent, peerOf(agent))
  }

  function onStatus(agent, status) {
    if (isSubagent(agent)) return
    const link = links.get(agent.id)
    if (link) link.pushStatus(status)
    else if (status === 'running') startLink(agent, peerOf(agent))
  }

  function makeLink(agent, peer) {
    const controller = new AbortController()
    const link = {
      agent,
      peer,
      registered: false,
      yielded: false, // another session took the name: this link registers derived from then on, and never takes it back
      delivered: deliveredTo.get(agent) ?? deliveredTo.set(agent, new Set()).get(agent), // see rememberDelivered
      signal: controller.signal,
      statusChain: Promise.resolve(),
      /** Mirror an `agent/status` transition to the Bridge, in order. */
      pushStatus(status) {
        if (!link.registered) return
        link.statusChain = link.statusChain
          .then(() => request('POST', `/api/peers/${enc(link.peer)}/status`, { body: { status: bridgeStatus(status) }, signal: controller.signal }))
          .catch((error) => { if (!controller.signal.aborted) logger.warn(`status update for ${link.peer} failed: ${errorText(error)}`) })
      },
      stop() {
        controller.abort()
        if (links.get(agent.id) === link) links.delete(agent.id)
      },
    }
    return link
  }

  /** Link a running agent to the Bridge (first `running` only; a live link is never doubled). */
  function startLink(agent, peer) {
    if (links.has(agent.id)) return
    const link = makeLink(agent, peer)
    links.set(agent.id, link)
    void runLink(link)
  }

  /**
   * Register the peer; idempotent on the Bridge side. An explicit name the Bridge refuses (409 peer_name_taken: an
   * online session holds it) is registered again as derived, so the Bridge gives it a suffix and this session is not
   * left without a name; `strict` (a launch asked for exactly this name) rethrows instead.
   */
  async function register(link, { strict = false } = {}) {
    const header = link.agent.session?.header
    const body = {
      peer: link.peer,
      runtime: 'dsh',
      handle: link.agent.id,
      status: bridgeStatus(link.agent.status),
      meta: { surface: 'web' },
      workspace: header?.cwd ?? '',
    }
    // A name the user did not ask for (not one the Bridge launched): the Bridge may give it a suffix.
    if (!launched.has(link.agent.id) || link.yielded) body.derived = true
    let view
    try {
      view = await request('POST', '/api/peers/register', { body, signal: link.signal })
    } catch (error) {
      if (strict || body.derived || !(error instanceof BridgeError && error.code === 'peer_name_taken')) throw error
      logger.warn(`peer name ${link.peer} is held by another online session; registering with a suffix instead`)
      body.derived = true
      view = await request('POST', '/api/peers/register', { body, signal: link.signal })
    }
    adoptName(link, view?.peer)
    link.registered = true
    // A status flip while the register call was in flight was dropped by pushStatus: send the current one.
    if (bridgeStatus(link.agent.status) !== body.status) link.pushStatus(link.agent.status)
  }

  /** Long-poll the Bridge for this peer's messages and deliver them, until stopped (a superseded link registers again). */
  async function runLink(link) {
    let failures = 0
    while (!link.signal.aborted) {
      try {
        if (!link.registered) await register(link)
        if (link.signal.aborted) break
        const result = await request(
          'GET',
          `/api/peers/${enc(link.peer)}/wait?handle=${enc(link.agent.id)}&timeout=${WAIT_TIMEOUT_SEC}`,
          { signal: link.signal },
        )
        if (result?.status === 'superseded') {
          // Another session registered this name (or this handle's registration was replaced). Not the end of the
          // session's mailbox: register again after a backoff, as a derived name so the name is not taken back.
          failures += 1
          const delay = backoffMs(failures)
          logger.warn(`peer ${link.peer} superseded; registering again in ${delay} ms`)
          link.registered = false
          link.yielded = true
          await sleep(delay, link.signal)
          continue
        }
        failures = 0
        if (result?.status === 'messages' && !(await deliverAll(link, result.messages ?? []))) {
          link.stop()
          break
        }
      } catch (error) {
        if (link.signal.aborted) break
        if (error instanceof BridgeError && error.code === 'peer_not_registered') {
          link.registered = false
          continue
        }
        failures += 1
        logger.warn(`peer ${link.peer} wait failed (${errorText(error)}); retrying`)
        await sleep(backoffMs(failures), link.signal)
      }
    }
  }

  /**
   * Tell the Bridge a message was not delivered, so it is pending again after its backoff. Best effort: the lease is the
   * backstop. The nack names the claim it gives back (`attempts` of the message as the Bridge handed it out): one that
   * comes after the lease ran out and the message was claimed again is ignored by the Bridge.
   */
  async function nackMessage(link, message, reason) {
    const attempt = Number.isInteger(message.attempts) ? { attempt: message.attempts } : {}
    try {
      await request('POST', `/api/messages/${enc(message.id)}/nack`, { body: { peer: link.peer, reason, ...attempt }, signal: lifetime.signal })
    } catch (error) {
      if (!lifetime.signal.aborted) logger.warn(`nack for ${message.id} failed: ${errorText(error)}`)
    }
  }

  async function ackMessage(link, message, signal) {
    try {
      await request('POST', `/api/messages/${enc(message.id)}/ack`, { body: { peer: link.peer }, signal })
    } catch (error) {
      if (!signal.aborted) logger.warn(`ack for ${message.id} failed: ${errorText(error)}`)
    }
  }

  /**
   * Push each message into the session, then ack it. A message that cannot be pushed (the follow-up throws) is nacked
   * and the rest go on. Returns false when the session is gone or the link stopped: the messages not yet handled are
   * nacked first, so the caller ends the loop without leaving them taken-but-unacked.
   */
  async function deliverAll(link, messages) {
    for (let index = 0; index < messages.length; index += 1) {
      const message = messages[index]
      if (link.signal.aborted || !isLive(link.agent)) {
        await nackRest(link, messages.slice(index), link.signal.aborted ? 'dsh link stopped' : 'dsh session is gone')
        return false
      }
      if (link.delivered.has(message.id)) {
        // Handed out again (its ack was lost, or its lease ran out): it is in the session already, so only the ack.
        await ackMessage(link, message, link.signal)
        continue
      }
      try {
        link.agent.followup(createUserMessage({
          content: [{ type: 'text', text: formatBridgeMessage(message, link.peer) }],
          source: { kind: 'agent-bridge', form: 'relay', from: message.from, messageId: message.id },
        }))
      } catch (error) {
        logger.warn(`message ${message.id} not delivered: ${errorText(error)}`)
        await nackMessage(link, message, `followup failed: ${errorText(error)}`)
        continue
      }
      rememberDelivered(link, message.id)
      if (link.signal.aborted) {
        // The follow-up is in the session already: ack it (the link's own signal is spent), then give the rest back.
        await ackMessage(link, message, lifetime.signal)
        await nackRest(link, messages.slice(index + 1), 'dsh link stopped')
        return false
      }
      await ackMessage(link, message, link.signal)
    }
    return true
  }

  /** Delivery is at least once, so a link remembers the ids it put into its session (the latest DELIVERED_MAX). */
  function rememberDelivered(link, id) {
    link.delivered.delete(id)
    link.delivered.add(id)
    if (link.delivered.size > DELIVERED_MAX) link.delivered.delete(link.delivered.values().next().value)
  }

  async function nackRest(link, messages, reason) {
    for (const message of messages) await nackMessage(link, message, reason)
  }

  /** Serve the Bridge's launch requests for this host, until the Bridge lacks the routes or the plugin is disposed. */
  async function runLauncher() {
    let failures = 0
    while (!lifetime.signal.aborted) {
      try {
        const result = await request(
          'GET',
          `/api/dsh/launcher/wait?host=${enc(hostId)}&timeout=${LAUNCHER_TIMEOUT_SEC}`,
          { signal: lifetime.signal },
        )
        failures = 0
        if (result?.request) await handleLaunch(result.request)
      } catch (error) {
        if (lifetime.signal.aborted) return
        if (error instanceof BridgeError && error.status === 404) {
          logger.info('the Bridge has no dsh launcher routes; launcher stopped')
          return
        }
        failures += 1
        logger.warn(`launcher wait failed (${errorText(error)}); retrying`)
        await sleep(backoffMs(failures), lifetime.signal)
      }
    }
  }

  /** Open the requested session, register its peer, and answer the Bridge. */
  async function handleLaunch(launch) {
    const { request_id: requestId, peer, cwd, model } = launch
    let handle
    let sessionId
    let link
    try {
      const directory = fs.realpathSync(cwd)
      sessionId = `${SESSION_PREFIX}${randomUUID()}`
      launched.set(sessionId, peer) // set before create: agent/created fires inside it
      const agentOptions = launchAgentOptions(ctx, model, logger)
      handle = await ctx.agents.create({
        sessionId,
        meta: { cwd: directory },
        ...(agentOptions ? { agentOptions } : {}),
      })
      const agent = handle.agent
      addIdentity(agent, peer)
      link = makeLink(agent, peer)
      links.set(agent.id, link) // recorded before the first await, so no second loop can start
      await register(link, { strict: true }) // the launch asked for exactly this name: a refusal fails the launch
      if (!(await postResult({ ok: true, session_id: agent.id }))) {
        // The Bridge gave up on this launch (timeout): its opener got dsh_launch_failed, so drop the session.
        link.stop()
        await handle.dispose().catch(() => {})
        launched.delete(sessionId)
        logger.warn(`launch ${requestId} for ${peer} was not accepted by the Bridge; session closed`)
        return
      }
      await attachWorkspace(ctx, directory, agent, logger)
      renameSession(ctx, agent, peer, logger)
      void runLink(link)
    } catch (error) {
      link?.stop()
      if (handle) await handle.dispose().catch(() => {})
      if (sessionId) launched.delete(sessionId)
      logger.warn(`launch ${requestId} for ${peer} failed: ${errorText(error)}`)
      // The Bridge rejects ok:false with an empty error (400), and the launch would then wait out its 30 s.
      await postResult({ ok: false, error: errorText(error) || 'dsh launch failed' })
    }

    /** Answer the Bridge; true when it accepted the answer. */
    async function postResult(fields) {
      try {
        const answer = await request('POST', '/api/dsh/launcher/result', {
          body: { host: hostId, request_id: requestId, ...fields },
          signal: lifetime.signal,
        })
        return answer?.accepted !== false
      } catch (error) {
        if (!lifetime.signal.aborted) logger.warn(`launch result for ${requestId} not delivered: ${errorText(error)}`)
        return false
      }
    }
  }

  ctx.on('agent/created', ({ agent }) => safely(logger, () => onAgentSeen(agent)))
  ctx.on('agent/status', ({ agent, status }) => safely(logger, () => onStatus(agent, status)))
  ctx.on('agent/disposed', (payload) => safely(logger, () => {
    const agent = payload?.agent ?? payload
    const link = agent && links.get(agent.id)
    link?.stop()
    if (agent) launched.delete(agent.id)
  }))
  ctx.on('dispose', () => {
    lifetime.abort()
    for (const link of [...links.values()]) link.stop()
  })

  for (const agent of ctx.agents.list()) safely(logger, () => onAgentSeen(agent))
  if (options.launcher) void runLauncher()
}

/** Bridge peer status for a dsh agent status. */
function bridgeStatus(status) {
  return status === 'running' ? 'busy' : 'idle'
}

/**
 * Route options for a launched session. An agent without a provider and model cannot start a turn,
 * so the session gets the same live route dsh's own session creation uses (the default model
 * selection), with the requested model, if any, replacing the default model id.
 * @param {any} ctx
 * @param {string | undefined} model Model id the Bridge asked for.
 * @param {{ warn: (m: string) => void }} logger
 * @returns {object | undefined}
 */
export function launchAgentOptions(ctx, model, logger) {
  const defaults = ctx.get?.('agentDefaultModel')
  if (!defaults) {
    if (!model) return undefined
    logger.warn('no default model selection in this dsh; the requested model is ignored')
    return undefined
  }
  const current = () => defaults.currentSelection()
  return {
    get provider() { return current().provider },
    get model() { return model || current().model },
  }
}

/**
 * Attach the session to the workspace of its directory (created if new).
 * @param {any} ctx
 * @param {string} directory Canonical directory.
 * @param {any} agent
 * @param {{ warn: (m: string) => void }} logger
 */
async function attachWorkspace(ctx, directory, agent, logger) {
  const registry = ctx.get?.('workspaceRegistry')
  if (!registry) return
  try {
    const workspace = await registry.create(directory)
    await workspace.attachSession(agent.id)
  } catch (error) {
    logger.warn(`session ${agent.id} not attached to a workspace: ${errorText(error)}`)
  }
}

/**
 * Set the session title to the peer name (pins it against automatic titles).
 * @param {any} ctx
 * @param {any} agent
 * @param {string} peer
 * @param {{ warn: (m: string) => void }} logger
 */
function renameSession(ctx, agent, peer, logger) {
  const titles = ctx.get?.('sessionTitle')
  if (!titles) return
  try {
    titles.rename(agent.session, peer)
  } catch (error) {
    logger.warn(`session ${agent.id} not renamed: ${errorText(error)}`)
  }
}

function makeLogger(ctx) {
  const emit = (level, message) => {
    const text = `${LOG_PREFIX} ${message}`
    const target = ctx.logger
    if (target && typeof target[level] === 'function') target[level](text)
    else if (level === 'info') console.log(text)
    else console.warn(text)
  }
  return {
    info: (message) => emit('info', message),
    warn: (message) => emit('warn', message),
  }
}

function safely(logger, fn) {
  try {
    fn()
  } catch (error) {
    logger.warn(`listener failed: ${errorText(error)}`)
  }
}

function errorText(error) {
  return error instanceof Error ? error.message : String(error)
}
