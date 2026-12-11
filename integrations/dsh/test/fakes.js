// Test doubles: a fake dsh plugin context and a fake Agent Bridge HTTP server.
import fs from 'node:fs'
import http from 'node:http'
import os from 'node:os'
import path from 'node:path'

/** A live-agent stand-in with the surface the plugin uses. */
export function makeAgent({ id, cwd, origin, parentSession, status = 'idle' }) {
  const sections = []
  const followups = []
  const header = { id, isSeeded: false }
  if (cwd !== undefined) header.cwd = cwd
  if (origin !== undefined) header.origin = origin
  if (parentSession !== undefined) header.parentSession = parentSession
  return {
    id,
    status,
    session: { header, rename: null },
    ctx: {
      systemPrompt: {
        section(section) {
          // Same name replaces the section: the plugin rewrites its identity when the Bridge gives a suffixed name.
          const at = sections.findIndex((item) => item.name === section.name)
          if (at >= 0) sections[at] = section
          else sections.push(section)
        },
      },
    },
    followup(message) { followups.push(message) },
    sections,
    followups,
  }
}

/**
 * A fake Cordis context: an agent registry, event emitter, MCP manager, optional
 * services, and a logger that records what it was told.
 */
export function createFakeCtx({ services = {} } = {}) {
  const listeners = new Map()
  const live = new Map()
  const logs = []
  const created = []
  const mcpRegistered = []
  const ctx = {
    logger: {
      info: (message) => logs.push({ level: 'info', message }),
      warn: (message) => logs.push({ level: 'warn', message }),
    },
    logs,
    created,
    mcpRegistered,
    on(event, fn) {
      if (!listeners.has(event)) listeners.set(event, [])
      listeners.get(event).push(fn)
      return () => {
        const list = listeners.get(event) ?? []
        const index = list.indexOf(fn)
        if (index >= 0) list.splice(index, 1)
      }
    },
    emit(event, payload) {
      for (const fn of [...(listeners.get(event) ?? [])]) fn(payload)
    },
    get(service) {
      return services[service]
    },
    mcpManager: {
      register(name, entry) {
        mcpRegistered.push({ name, entry })
        return () => {}
      },
    },
    agents: {
      list: () => [...live.values()],
      get: (id) => live.get(id),
      async create(options) {
        const id = options.sessionId
        const agent = makeAgent({ id, cwd: options.meta?.cwd, status: 'idle' })
        created.push({ options, agent })
        live.set(id, agent)
        ctx.emit('agent/created', { agent, source: 'startup' })
        return {
          agent,
          dispose: async () => {
            live.delete(id)
            ctx.emit('agent/disposed', { agent })
          },
        }
      },
    },
  }
  /** Add an agent that exists before the plugin starts or comes up on its own (a draft, a subagent). */
  ctx.addAgent = (fields, { announce = true } = {}) => {
    const agent = makeAgent(fields)
    live.set(agent.id, agent)
    if (announce) ctx.emit('agent/created', { agent, source: 'startup' })
    return agent
  }
  /** The agent leaves the registry without its `agent/disposed` event having reached the plugin yet. */
  ctx.removeAgent = (agent) => { live.delete(agent.id) }
  ctx.setStatus = (agent, status) => {
    agent.status = status
    ctx.emit('agent/status', { agent, status })
  }
  return ctx
}

/** A fake Bridge over real HTTP, implementing the routes the plugin calls. */
export async function startFakeBridge({ launcher = true, waitHoldMs = 300 } = {}) {
  const peers = new Map() // name -> { handle, status, workspace, runtime, meta }
  const queues = new Map() // peer -> pending messages
  const holders = new Map() // peer -> { resolve } for the active long-poll
  const launches = [] // queued launch requests
  const launchHolders = []
  const log = { requests: [], registers: [], statuses: [], acks: [], nacks: [], launchResults: [], launcherWaits: [] }
  const taken = new Set() // names an explicit (non-derived) registration is refused for: 409 peer_name_taken
  const forced = new Map() // peer -> status to answer on the next wait ('superseded' | 'peer_not_registered')
  const finalNames = new Map() // derived name asked -> the name answered (the real Bridge suffixes a taken default)

  function deliverWaiting(peer) {
    const holder = holders.get(peer)
    if (holder) holder.resolve()
  }

  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url, 'http://bridge')
    const body = await readBody(req)
    log.requests.push({ method: req.method, path: url.pathname, at: Date.now() })
    const send = (status, value) => {
      res.writeHead(status, { 'content-type': 'application/json' })
      res.end(JSON.stringify(value))
    }
    try {
      if (req.method === 'POST' && url.pathname === '/api/peers/register') {
        const asked = body.peer
        log.registers.push({ ...body })
        if (!body.derived && taken.has(asked)) {
          return send(409, { error: 'peer_name_taken', detail: JSON.stringify({ holder_handle: 'other', status: 'busy' }) })
        }
        const peer = (body.derived && finalNames.get(asked)) || asked
        peers.set(peer, { handle: body.handle, status: body.status, workspace: body.workspace, runtime: body.runtime, meta: body.meta })
        if (!queues.has(peer)) queues.set(peer, [])
        return send(200, { ...body, peer })
      }
      const statusMatch = /^\/api\/peers\/([^/]+)\/status$/.exec(url.pathname)
      if (req.method === 'POST' && statusMatch) {
        log.statuses.push({ peer: decodeURIComponent(statusMatch[1]), status: body.status })
        return send(200, {})
      }
      const waitMatch = /^\/api\/peers\/([^/]+)\/wait$/.exec(url.pathname)
      if (req.method === 'GET' && waitMatch) {
        const peer = decodeURIComponent(waitMatch[1])
        log.requests.at(-1).wait = true
        if (!peers.has(peer)) return send(409, { error: 'peer_not_registered', detail: `peer ${peer} is not registered` })
        const handle = url.searchParams.get('handle')
        if (forced.has(peer)) {
          const answer = forced.get(peer)
          forced.delete(peer)
          if (answer === 'peer_not_registered') {
            peers.delete(peer)
            return send(409, { error: 'peer_not_registered', detail: `peer ${peer} is not registered` })
          }
          return send(200, { status: 'superseded', messages: [] })
        }
        if (handle !== peers.get(peer).handle) return send(200, { status: 'superseded', messages: [] })
        const previous = holders.get(peer)
        if (previous) previous.resolve('superseded')
        const pending = queues.get(peer) ?? []
        if (pending.length > 0) {
          const messages = pending.splice(0)
          return send(200, { status: 'messages', messages })
        }
        const cap = Math.min(Number(url.searchParams.get('timeout') ?? 60) * 1000, waitHoldMs)
        const holder = {}
        const outcome = await new Promise((resolve) => {
          const finish = (value) => { clearTimeout(timer); resolve(value ?? 'wake') }
          const timer = setTimeout(() => finish('timeout'), cap)
          holder.resolve = finish
          holders.set(peer, holder)
          res.on('close', () => finish('closed'))
        })
        if (holders.get(peer) === holder) holders.delete(peer)
        if (outcome === 'closed') return undefined
        if (outcome === 'superseded') return send(200, { status: 'superseded', messages: [] })
        if (outcome === 'wake') {
          const messages = (queues.get(peer) ?? []).splice(0)
          if (messages.length > 0) return send(200, { status: 'messages', messages })
        }
        return send(200, { status: 'timeout', messages: [] })
      }
      const ackMatch = /^\/api\/messages\/([^/]+)\/ack$/.exec(url.pathname)
      if (req.method === 'POST' && ackMatch) {
        log.acks.push({ id: decodeURIComponent(ackMatch[1]), peer: body.peer })
        return send(200, { ok: true })
      }
      const nackMatch = /^\/api\/messages\/([^/]+)\/nack$/.exec(url.pathname)
      if (req.method === 'POST' && nackMatch) {
        log.nacks.push({ id: decodeURIComponent(nackMatch[1]), peer: body.peer, reason: body.reason, attempt: body.attempt })
        return send(200, { ok: true })
      }
      if (req.method === 'GET' && url.pathname === '/api/dsh/launcher/wait') {
        if (!launcher) return send(404, { detail: 'Not Found' })
        log.launcherWaits.push({ host: url.searchParams.get('host') })
        if (launches.length > 0) return send(200, { request: launches.shift() })
        const holder = {}
        const outcome = await new Promise((resolve) => {
          const finish = (value) => { clearTimeout(timer); resolve(value) }
          const timer = setTimeout(() => finish(null), 200)
          holder.wake = () => finish(launches.shift() ?? null)
          launchHolders.push(holder)
          res.on('close', () => finish('closed'))
        })
        const index = launchHolders.indexOf(holder)
        if (index >= 0) launchHolders.splice(index, 1)
        if (outcome === 'closed') return undefined
        return send(200, { request: outcome })
      }
      if (req.method === 'POST' && url.pathname === '/api/dsh/launcher/result') {
        log.launchResults.push(body)
        return send(200, { accepted: api.acceptResults }) // the real Bridge answers {accepted: false} once a launch gave up
      }
      return send(404, { detail: 'Not Found' })
    } catch (error) {
      return send(500, { error: 'internal', detail: String(error) })
    }
  })
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  const { port } = server.address()

  const api = {
    url: `http://127.0.0.1:${port}`,
    log,
    peers,
    /** What /api/dsh/launcher/result answers in `accepted`. */
    acceptResults: true,
    /** Queue a Bridge message for a peer and wake its long-poll. */
    send(message) {
      const queue = queues.get(message.to) ?? []
      queues.set(message.to, queue)
      queue.push({ reply_to: null, ...message })
      deliverWaiting(message.to)
    },
    /** Refuse explicit (non-derived) registrations of `name` with 409 peer_name_taken, as the Bridge does for an online holder. */
    takeName(name) {
      taken.add(name)
    },
    /** Queue several Bridge messages for a peer at once (they arrive in one wait answer). */
    sendBatch(messages) {
      for (const message of messages) {
        const queue = queues.get(message.to) ?? []
        queues.set(message.to, queue)
        queue.push({ reply_to: null, ...message })
      }
      deliverWaiting(messages[0].to)
    },
    /** Answer a derived registration of `asked` with `final` (as the Bridge does when the default name is taken). */
    finalName(asked, final) {
      finalNames.set(asked, final)
    },
    /** Queue a launch request for the next launcher long-poll. */
    queueLaunch(request) {
      launches.push(request)
      const waiting = launchHolders[0]
      if (waiting) waiting.wake()
    },
    /** Make the peer's next wait answer `superseded` or `peer_not_registered`. */
    force(peer, answer) {
      forced.set(peer, answer)
      deliverWaiting(peer)
    },
    async close() {
      server.closeAllConnections()
      await new Promise((resolve) => server.close(resolve))
    },
  }
  return api
}

/** Read a JSON request body (empty object when none). */
function readBody(req) {
  return new Promise((resolve) => {
    let data = ''
    req.on('data', (chunk) => { data += chunk })
    req.on('end', () => {
      try { resolve(data ? JSON.parse(data) : {}) } catch { resolve({}) }
    })
  })
}

/** A real directory for launch tests (realpath so it matches what the plugin canonicalizes to). */
export function tempDirectory(prefix = 'dsh-test-') {
  return fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), prefix)))
}

/** Poll `check` until it returns a truthy value, or fail after `timeoutMs`. */
export async function waitFor(check, { timeoutMs = 3000, message = 'condition not met' } = {}) {
  const deadline = Date.now() + timeoutMs
  for (;;) {
    const value = await check()
    if (value) return value
    if (Date.now() > deadline) throw new Error(message)
    await new Promise((resolve) => setTimeout(resolve, 10))
  }
}
