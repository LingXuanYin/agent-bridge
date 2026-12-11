// node:test suite for the dsh plugin. Run from the repository root:
//   node --test integrations/dsh/test
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { afterEach, beforeEach, describe, it } from 'node:test'
import { createFakeCtx, startFakeBridge, tempDirectory, waitFor } from './fakes.js'
import {
  apply,
  defaultPeerName,
  launchAgentOptions,
  formatBridgeMessage,
  identityText,
  lang,
  name,
  resolveOptions,
} from '../index.js'

// Most assertions in this file are Chinese, so the language is pinned for the whole file; the English cases below
// set it themselves. The result does not depend on the machine's locale.
process.env.AGENT_BRIDGE_LANG = 'zh'

// Runs fn with AGENT_BRIDGE_LANG set to value (undefined: unset), then restores it.
function withLang(value, fn) {
  const saved = process.env.AGENT_BRIDGE_LANG
  if (value === undefined) delete process.env.AGENT_BRIDGE_LANG
  else process.env.AGENT_BRIDGE_LANG = value
  try { return fn() } finally {
    if (saved === undefined) delete process.env.AGENT_BRIDGE_LANG
    else process.env.AGENT_BRIDGE_LANG = saved
  }
}

const SESSION_A = 'session-abcdef12-3456-7890-abcd-ef1234567890'
const SESSION_B = 'session-99887766-0000-4000-8000-000000000001'
const PEER_A = 'dsh-abcdef12'

let bridge
let ctx
let disposers = []
let directories = []

async function setup({ launcher = true, bridgeLauncher = true, services } = {}) {
  bridge = await startFakeBridge({ launcher: bridgeLauncher })
  ctx = createFakeCtx({ services })
  apply(ctx, { bridgeUrl: bridge.url, peerPrefix: 'dsh', launcher })
  return { bridge, ctx }
}

beforeEach(() => {
  bridge = undefined
  ctx = undefined
  disposers = []
  directories = []
})

afterEach(async () => {
  for (const dispose of disposers) dispose()
  ctx?.emit('dispose', {})
  for (const dir of directories) fs.rmSync(dir, { recursive: true, force: true })
  if (bridge) await bridge.close()
  bridge = undefined
  ctx = undefined
})

describe('pure helpers', () => {
  it('derives the default peer name from the session id', () => {
    assert.equal(defaultPeerName(SESSION_A, 'dsh'), PEER_A)
    assert.equal(defaultPeerName('abc', 'dsh'), 'dsh-abc')
  })

  it('formats a message with a reply hint that names the peer, sender and message', () => {
    const text = formatBridgeMessage({ id: 'msg_1', from: 'agy-lead', body: 'please check' }, PEER_A)
    assert.match(text, /^\[agent-bridge\] agy-lead · msg_1\nplease check\n\n/)
    assert.match(text, /from_peer="dsh-abcdef12"/)
    assert.match(text, /to="agy-lead"/)
    assert.match(text, /reply_to="msg_1"/)
    assert.match(text, /mcp__agent-bridge__send_message/)
    assert.doesNotMatch(text, /kind|thread/)
  })

  it('gives every message the same hint, which allows staying silent', () => {
    const notice = formatBridgeMessage({ id: 'msg_3', from: 'bridge', body: 'peer went offline' }, PEER_A)
    assert.match(notice, /^\[agent-bridge\] bridge · msg_3\npeer went offline\n\n/)
    assert.match(notice, /不需要接话就不要回「收到」/)
  })

  it('names the Bridge MCP tools in the identity text', () => {
    const text = identityText('dsh-abcdef12')
    assert.match(text, /Peer 名是 dsh-abcdef12/)
    assert.match(text, /mcp__agent-bridge__send_message/)
    assert.match(text, /mcp__agent-bridge__list_peers/)
  })

  it('resolves defaults and rejects invalid options', () => {
    assert.equal(name, 'agent-bridge-dsh')
    assert.deepEqual(resolveOptions({}), { bridgeUrl: 'http://127.0.0.1:7788', peerPrefix: 'dsh', launcher: true })
    assert.deepEqual(resolveOptions({ bridgeUrl: 'http://x:1/', peerPrefix: 'd', launcher: false }), { bridgeUrl: 'http://x:1', peerPrefix: 'd', launcher: false })
    assert.throws(() => resolveOptions({ bridgeUrl: 'ftp://x' }), /http/)
    assert.throws(() => resolveOptions({ launcher: 'yes' }), /boolean/)
  })
})

describe('plugin', () => {
  it('registers the Bridge MCP server once, at the configured URL, with a 30 min tool-call timeout', async () => {
    await setup()
    assert.equal(ctx.mcpRegistered.length, 1)
    assert.equal(ctx.mcpRegistered[0].name, 'agent-bridge')
    assert.deepEqual(ctx.mcpRegistered[0].entry, {
      transport: 'streamable-http', url: `${bridge.url}/mcp`, toolCallTimeoutMs: 30 * 60 * 1000,
    })
  })

  it('skips subagents (origin subagent), but treats a fork (parentSession only) as a top-level session', async () => {
    await setup()
    const sub = ctx.addAgent({ id: 'session-sub00001-0000', origin: 'subagent', parentSession: SESSION_A, status: 'running' })
    ctx.setStatus(sub, 'idle')
    const fork = ctx.addAgent({ id: 'session-fork0001-0000', cwd: '/tmp', parentSession: SESSION_A, status: 'running' })
    ctx.setStatus(fork, 'running')
    await new Promise((resolve) => setTimeout(resolve, 150))
    assert.equal(sub.sections.length, 0)
    assert.equal(fork.sections.length, 1)
    assert.deepEqual(bridge.log.registers.map((r) => r.peer), ['dsh-fork0001'])
  })

  it('gives each top-level agent its identity section, and registers it only at its first running', async () => {
    await setup()
    const draft = ctx.addAgent({ id: SESSION_A, cwd: '/tmp', status: 'idle' })
    assert.equal(draft.sections.length, 1)
    assert.equal(draft.sections[0].name, 'agent-bridge-identity')
    assert.equal(draft.sections[0].order, 900)
    assert.match(draft.sections[0].text, /Peer 名是 dsh-abcdef12/)
    await new Promise((resolve) => setTimeout(resolve, 150))
    assert.equal(bridge.log.registers.length, 0, 'a draft must not register')

    ctx.setStatus(draft, 'running')
    await waitFor(() => bridge.log.registers.length === 1, { message: 'no registration after running' })
    const body = bridge.log.registers[0]
    assert.deepEqual(body, {
      peer: PEER_A,
      runtime: 'dsh',
      handle: SESSION_A,
      status: 'busy',
      meta: { surface: 'web' },
      workspace: '/tmp',
      derived: true,
    })
  })

  it('uses the name the Bridge gave a derived peer for its identity, status, waits and deliveries', async () => {
    await setup()
    const suffixed = `${PEER_A}-9988`
    bridge.finalName(PEER_A, suffixed) // another online session holds the default name
    const agent = ctx.addAgent({ id: SESSION_A, cwd: '/tmp', status: 'running' })
    await waitFor(() => bridge.log.registers.length === 1, { message: 'not registered' })
    assert.match(agent.sections.at(-1).text, new RegExp(`Peer 名是 ${suffixed}`))
    ctx.setStatus(agent, 'idle')
    await waitFor(() => bridge.log.statuses.length === 1, { message: 'no status post' })
    assert.equal(bridge.log.statuses[0].peer, suffixed)
    await waitFor(() => bridge.log.requests.some((r) => r.wait && r.path === `/api/peers/${suffixed}/wait`), { message: 'not waiting under the final name' })
    bridge.send({ id: 'msg_7', from: 'agy-lead', to: suffixed, body: 'hello' })
    await waitFor(() => agent.followups.length === 1, { message: 'message not delivered' })
    assert.match(agent.followups[0].content[0].text, new RegExp(`from_peer="${suffixed}"`))
    await waitFor(() => bridge.log.acks.length === 1, { message: 'not acked' })
    assert.deepEqual(bridge.log.acks[0], { id: 'msg_7', peer: suffixed })
  })

  it('mirrors status changes to the Bridge after registration', async () => {
    await setup()
    const agent = ctx.addAgent({ id: SESSION_A, cwd: '/tmp', status: 'idle' })
    ctx.setStatus(agent, 'running')
    await waitFor(() => bridge.log.registers.length === 1)
    ctx.setStatus(agent, 'idle')
    ctx.setStatus(agent, 'running')
    await waitFor(() => bridge.log.statuses.length === 2, { message: 'status posts missing' })
    assert.deepEqual(bridge.log.statuses.map((s) => s.status), ['idle', 'busy'])
    assert.equal(bridge.log.statuses[0].peer, PEER_A)
  })

  it('delivers a Bridge message as a follow-up with its source, then acks it', async () => {
    await setup()
    const agent = ctx.addAgent({ id: SESSION_A, cwd: '/tmp', status: 'running' })
    await waitFor(() => bridge.log.registers.length === 1)
    bridge.send({ id: 'msg_42', from: 'agy-lead', to: PEER_A, body: 'run the checks' })
    await waitFor(() => agent.followups.length === 1, { message: 'message not delivered' })
    const message = agent.followups[0]
    assert.equal(message.role, 'user')
    assert.equal(message.content[0].type, 'text')
    assert.match(message.content[0].text, /^\[agent-bridge\] agy-lead · msg_42\nrun the checks/)
    assert.match(message.content[0].text, /from_peer="dsh-abcdef12"/)
    assert.deepEqual(message.source, { kind: 'agent-bridge', form: 'relay', from: 'agy-lead', messageId: 'msg_42' })
    await waitFor(() => bridge.log.acks.length === 1, { message: 'message not acked' })
    assert.deepEqual(bridge.log.acks[0], { id: 'msg_42', peer: PEER_A })
  })

  it('does not stop for good when the Bridge reports the handle superseded: it backs off, registers again and keeps delivering', async () => {
    await setup()
    const agent = ctx.addAgent({ id: SESSION_A, cwd: '/tmp', status: 'running' })
    await waitFor(() => bridge.log.requests.some((r) => r.wait))
    bridge.force(PEER_A, 'superseded')
    await waitFor(() => bridge.log.registers.length === 2, { timeoutMs: 4000, message: 'no re-registration after superseded' })
    assert.equal(bridge.log.registers[1].derived, true, 'a default name is registered derived again')
    bridge.send({ id: 'msg_late', from: 'x', to: PEER_A, body: 'still delivered after the takeover' })
    await waitFor(() => agent.followups.length === 1, { timeoutMs: 4000, message: 'no delivery after superseded' })
    await waitFor(() => bridge.log.acks.length === 1)
  })

  it('does not take a launched name back after it was superseded: the re-registration asks for a derived name', async () => {
    const cwd = tempDirectory()
    directories.push(cwd)
    await setup()
    bridge.queueLaunch({ request_id: 'req_s', opened_by: 'agy-lead', peer: 'agy-web', cwd, model: null })
    await waitFor(() => bridge.log.launchResults.length === 1, { timeoutMs: 5000, message: 'no launch result' })
    await waitFor(() => bridge.log.requests.some((r) => r.path === '/api/peers/agy-web/wait'))
    bridge.finalName('agy-web', 'agy-web-9988')
    bridge.force('agy-web', 'superseded')
    await waitFor(() => bridge.log.registers.length === 2, { timeoutMs: 4000, message: 'no re-registration' })
    assert.equal(bridge.log.registers[0].derived, undefined)
    assert.equal(bridge.log.registers[1].peer, 'agy-web')
    assert.equal(bridge.log.registers[1].derived, true)
    await waitFor(() => bridge.log.requests.some((r) => r.path === '/api/peers/agy-web-9988/wait'), { message: 'not waiting under the final name' })
  })

  it('answers a refused explicit name (409 peer_name_taken) with a warning and a suffixed re-registration', async () => {
    const cwd = tempDirectory()
    directories.push(cwd)
    await setup()
    bridge.queueLaunch({ request_id: 'req_t', opened_by: 'agy-lead', peer: 'agy-web', cwd, model: null })
    await waitFor(() => bridge.log.launchResults.length === 1, { timeoutMs: 5000, message: 'no launch result' })
    await waitFor(() => bridge.log.requests.some((r) => r.path === '/api/peers/agy-web/wait'))
    bridge.takeName('agy-web') // someone else holds it now
    bridge.finalName('agy-web', 'agy-web-9988')
    bridge.force('agy-web', 'peer_not_registered') // the Bridge forgot the peer: an explicit registration follows
    await waitFor(() => bridge.log.registers.length === 3, { timeoutMs: 4000, message: 'no derived re-registration after 409' })
    assert.deepEqual(bridge.log.registers.slice(1).map((r) => [r.peer, r.derived]), [['agy-web', undefined], ['agy-web', true]])
    assert.ok(ctx.logs.some((l) => l.level === 'warn' && /agy-web/.test(l.message) && /suffix/.test(l.message)), 'no warning logged')
    await waitFor(() => bridge.log.requests.some((r) => r.path === '/api/peers/agy-web-9988/wait'), { message: 'not waiting under the final name' })
  })

  it('fails a launch whose requested name is taken, instead of silently opening a session under another name', async () => {
    const cwd = tempDirectory()
    directories.push(cwd)
    await setup()
    bridge.takeName('agy-web')
    bridge.queueLaunch({ request_id: 'req_x', opened_by: 'agy-lead', peer: 'agy-web', cwd, model: null })
    await waitFor(() => bridge.log.launchResults.length === 1, { timeoutMs: 5000, message: 'no launch result' })
    assert.equal(bridge.log.launchResults[0].ok, false)
    assert.deepEqual(bridge.log.registers.map((r) => r.derived), [undefined])
  })

  it('nacks a message whose follow-up throws, and does not ack it', async () => {
    await setup()
    const agent = ctx.addAgent({ id: SESSION_A, cwd: '/tmp', status: 'running' })
    agent.followup = () => { throw new Error('agent is shutting down') }
    await waitFor(() => bridge.log.registers.length === 1)
    bridge.send({ id: 'msg_bad', from: 'agy-lead', to: PEER_A, body: 'cannot be injected', attempts: 3 })
    await waitFor(() => bridge.log.nacks.length === 1, { message: 'not nacked' })
    assert.equal(bridge.log.nacks[0].id, 'msg_bad')
    assert.equal(bridge.log.nacks[0].peer, PEER_A)
    // The nack names the claim it gives back (review item 7). Red when `attempt` is left out of the body.
    assert.equal(bridge.log.nacks[0].attempt, 3)
    assert.match(bridge.log.nacks[0].reason, /agent is shutting down/)
    assert.equal(bridge.log.acks.length, 0)
  })

  it('goes on with the rest of the batch after one follow-up failed', async () => {
    await setup()
    const agent = ctx.addAgent({ id: SESSION_A, cwd: '/tmp', status: 'running' })
    let calls = 0
    agent.followup = (message) => {
      calls += 1
      if (calls === 1) throw new Error('first one fails')
      agent.followups.push(message)
    }
    await waitFor(() => bridge.log.registers.length === 1)
    bridge.sendBatch([
      { id: 'msg_1', from: 'x', to: PEER_A, body: 'one' },
      { id: 'msg_2', from: 'x', to: PEER_A, body: 'two' },
    ])
    await waitFor(() => bridge.log.acks.length === 1 && bridge.log.nacks.length === 1, { message: 'batch not settled' })
    assert.deepEqual(bridge.log.nacks.map((n) => n.id), ['msg_1'])
    assert.deepEqual(bridge.log.acks.map((a) => a.id), ['msg_2'])
  })

  it('acks a message the Bridge hands out a second time without putting it into the session again', async () => {
    // Delivery is at least once (a lost ack, a lease that ran out). Removing the id memory shows the message twice.
    await setup()
    const agent = ctx.addAgent({ id: SESSION_A, cwd: '/tmp', status: 'running' })
    await waitFor(() => bridge.log.registers.length === 1)
    bridge.send({ id: 'msg_1', from: 'x', to: PEER_A, body: 'one' })
    await waitFor(() => bridge.log.acks.length === 1, { message: 'first delivery not acked' })
    bridge.sendBatch([
      { id: 'msg_1', from: 'x', to: PEER_A, body: 'one' },
      { id: 'msg_2', from: 'x', to: PEER_A, body: 'two' },
    ])
    await waitFor(() => bridge.log.acks.length === 3, { message: 'redelivery not settled' })
    assert.deepEqual(bridge.log.acks.map((a) => a.id), ['msg_1', 'msg_1', 'msg_2'])
    assert.deepEqual(agent.followups.map((m) => m.source.messageId), ['msg_1', 'msg_2'])
    assert.equal(bridge.log.nacks.length, 0)
  })

  it('puts a message into the session again when its first follow-up failed and was nacked', async () => {
    await setup()
    const agent = ctx.addAgent({ id: SESSION_A, cwd: '/tmp', status: 'running' })
    let calls = 0
    agent.followup = (message) => {
      calls += 1
      if (calls === 1) throw new Error('first one fails')
      agent.followups.push(message)
    }
    await waitFor(() => bridge.log.registers.length === 1)
    bridge.send({ id: 'msg_1', from: 'x', to: PEER_A, body: 'one' })
    await waitFor(() => bridge.log.nacks.length === 1, { message: 'not nacked' })
    bridge.send({ id: 'msg_1', from: 'x', to: PEER_A, body: 'one' }) // the Bridge hands it out again after its backoff
    await waitFor(() => bridge.log.acks.length === 1, { message: 'redelivery not acked' })
    assert.equal(agent.followups.length, 1)
  })

  it('nacks the rest of a batch when the session disappears in the middle of it', async () => {
    await setup()
    const agent = ctx.addAgent({ id: SESSION_A, cwd: '/tmp', status: 'running' })
    const followup = agent.followup
    agent.followup = (message) => {
      followup(message)
      ctx.removeAgent(agent) // the first message lands, then the session is gone
    }
    await waitFor(() => bridge.log.registers.length === 1)
    bridge.sendBatch([
      { id: 'msg_1', from: 'x', to: PEER_A, body: 'one' },
      { id: 'msg_2', from: 'x', to: PEER_A, body: 'two' },
      { id: 'msg_3', from: 'x', to: PEER_A, body: 'three' },
    ])
    await waitFor(() => bridge.log.nacks.length === 2, { message: 'the rest of the batch was not nacked' })
    assert.deepEqual(bridge.log.acks.map((a) => a.id), ['msg_1'])
    assert.deepEqual(bridge.log.nacks.map((n) => n.id), ['msg_2', 'msg_3'])
    assert.match(bridge.log.nacks[0].reason, /gone/)
  })

  it('re-registers after the Bridge forgets the peer (409 peer_not_registered)', async () => {
    await setup()
    ctx.addAgent({ id: SESSION_A, cwd: '/tmp', status: 'running' })
    await waitFor(() => bridge.log.registers.length === 1)
    bridge.force(PEER_A, 'peer_not_registered')
    await waitFor(() => bridge.log.registers.length === 2, { message: 'no re-registration after 409' })
  })

  it('aborts the wait loop on agent/disposed: no requests after', async () => {
    await setup()
    const agent = ctx.addAgent({ id: SESSION_A, cwd: '/tmp', status: 'running' })
    await waitFor(() => bridge.log.requests.some((r) => r.wait))
    ctx.emit('agent/disposed', { agent })
    await new Promise((resolve) => setTimeout(resolve, 100))
    // Only this peer's wait loop is counted: the launcher polls on its own schedule.
    const count = bridge.log.requests.filter((r) => r.wait).length
    await new Promise((resolve) => setTimeout(resolve, 500))
    assert.equal(bridge.log.requests.filter((r) => r.wait).length, count, 'wait loop continued after agent/disposed')
  })

  it('aborts every loop on plugin dispose: no requests after', async () => {
    await setup()
    ctx.addAgent({ id: SESSION_A, cwd: '/tmp', status: 'running' })
    ctx.addAgent({ id: SESSION_B, cwd: '/tmp', status: 'running' })
    await waitFor(() => bridge.log.requests.filter((r) => r.wait).length >= 2)
    ctx.emit('dispose', {})
    await new Promise((resolve) => setTimeout(resolve, 100))
    const count = bridge.log.requests.length
    await new Promise((resolve) => setTimeout(resolve, 500))
    assert.equal(bridge.log.requests.length, count, 'requests continued after dispose')
  })

  it('registers a session that has no cwd, with an empty workspace', async () => {
    await setup()
    const agent = ctx.addAgent({ id: 'session-nocwd001-0000', status: 'idle' })
    ctx.setStatus(agent, 'running')
    await waitFor(() => bridge.log.registers.length === 1, { timeoutMs: 3000, message: 'not registered' })
    assert.equal(bridge.log.registers[0].workspace, '')
  })

  it('closes a launched session when the Bridge no longer accepts the answer (its launch timed out)', async () => {
    const cwd = tempDirectory()
    directories.push(cwd)
    await setup()
    bridge.acceptResults = false
    bridge.queueLaunch({ request_id: 'req_late', opened_by: 'agy-lead', peer: 'agy-late', cwd, model: null })
    await waitFor(() => bridge.log.launchResults.length === 1, { timeoutMs: 5000, message: 'no launch result' })
    const { agent } = ctx.created[0]
    await waitFor(() => ctx.agents.get(agent.id) === undefined, { timeoutMs: 3000, message: 'session not closed' })
    await new Promise((resolve) => setTimeout(resolve, 400))
    const waits = bridge.log.requests.filter((r) => r.path === '/api/peers/agy-late/wait')
    assert.equal(waits.length, 0)
  })

  it('launches a session for a peer the Bridge asked for: create, register, attach, title, result', async () => {
    const cwd = tempDirectory()
    directories.push(cwd)
    const workspaceCalls = { created: [], attached: [] }
    const titleCalls = []
    const services = {
      agentDefaultModel: { currentSelection: () => ({ provider: 'deepseek', model: 'deepseek-chat' }) },
      workspaceRegistry: {
        async create(directory) {
          workspaceCalls.created.push(directory)
          return {
            async attachSession(id) { workspaceCalls.attached.push(id) },
          }
        },
      },
      sessionTitle: {
        rename(session, title) { titleCalls.push({ session, title }) },
      },
    }
    await setup({ services })
    bridge.queueLaunch({ request_id: 'req_1', opened_by: 'agy-lead', peer: 'agy-web', cwd, model: null })
    await waitFor(() => bridge.log.launchResults.length === 1, { timeoutMs: 5000, message: 'no launch result' })
    const result = bridge.log.launchResults[0]
    assert.equal(result.ok, true)
    assert.equal(result.request_id, 'req_1')
    assert.match(result.host, /^dsh-host-[0-9a-f]{8}$/)
    assert.match(result.session_id, /^session-/)

    assert.equal(ctx.created.length, 1)
    const { options, agent } = ctx.created[0]
    assert.equal(options.sessionId, result.session_id)
    assert.equal(options.meta.cwd, cwd)
    // The session gets a live route, as dsh's own session creation gives it.
    assert.equal(options.agentOptions.provider, 'deepseek')
    assert.equal(options.agentOptions.model, 'deepseek-chat')

    const registration = bridge.log.registers.find((r) => r.peer === 'agy-web')
    assert.ok(registration, 'the requested peer name was not registered')
    assert.equal(registration.handle, result.session_id)
    assert.equal(registration.status, 'idle')
    assert.equal(registration.workspace, cwd)
    assert.equal(registration.runtime, 'dsh')
    assert.equal(bridge.log.registers.some((r) => r.peer === defaultPeerName(result.session_id, 'dsh')), false, 'uuid name must not be used')

    assert.match(agent.sections[0].text, /Peer 名是 agy-web/)
    assert.deepEqual(workspaceCalls.created, [cwd])
    assert.deepEqual(workspaceCalls.attached, [result.session_id])
    assert.equal(titleCalls.length, 1)
    assert.equal(titleCalls[0].title, 'agy-web')
    assert.equal(titleCalls[0].session, agent.session)
  })

  it('passes the requested model to the session, with the default provider', async () => {
    const cwd = tempDirectory()
    directories.push(cwd)
    await setup({ services: { agentDefaultModel: { currentSelection: () => ({ provider: 'deepseek', model: 'deepseek-chat' }) } } })
    bridge.queueLaunch({ request_id: 'req_m', opened_by: 'agy-lead', peer: 'agy-m', cwd, model: 'deepseek-v4-pro' })
    await waitFor(() => bridge.log.launchResults.length === 1, { timeoutMs: 5000 })
    const options = ctx.created[0].options.agentOptions
    assert.equal(options.provider, 'deepseek')
    assert.equal(options.model, 'deepseek-v4-pro')
  })

  it('gives no route option when the dsh has no default model and the Bridge asks for none', () => {
    const logger = { warn() {} }
    assert.equal(launchAgentOptions({ get: () => undefined }, undefined, logger), undefined)
    assert.equal(launchAgentOptions({ get: () => undefined }, 'some-model', logger), undefined)
  })

  it('answers ok:false when the directory does not exist, and creates no session', async () => {
    await setup()
    const missing = path.join(tempDirectory(), 'nope')
    bridge.queueLaunch({ request_id: 'req_bad', opened_by: 'agy-lead', peer: 'agy-bad', cwd: missing })
    await waitFor(() => bridge.log.launchResults.length === 1, { timeoutMs: 5000 })
    assert.equal(bridge.log.launchResults[0].ok, false)
    assert.ok(bridge.log.launchResults[0].error)
    assert.equal(ctx.created.length, 0)
    directories.push(path.dirname(missing))
  })

  it('stops the launcher quietly when the Bridge has no dsh launcher routes', async () => {
    await setup({ bridgeLauncher: false })
    await waitFor(() => bridge.log.requests.some((r) => r.path === '/api/dsh/launcher/wait'), { message: 'launcher never polled' })
    await new Promise((resolve) => setTimeout(resolve, 400))
    const launcherRequests = bridge.log.requests.filter((r) => r.path === '/api/dsh/launcher/wait').length
    assert.equal(launcherRequests, 1, 'launcher kept polling a Bridge without the routes')
  })

  it('serves no launcher when the launcher option is off', async () => {
    await setup({ launcher: false })
    await new Promise((resolve) => setTimeout(resolve, 150))
    assert.equal(bridge.log.requests.filter((r) => r.path === '/api/dsh/launcher/wait').length, 0)
  })
})

describe('language', () => {
  it('writes the reply hint and the identity in English when AGENT_BRIDGE_LANG=en', () => {
    withLang('en', () => {
      const text = formatBridgeMessage({ id: 'msg_1', from: 'agy-lead', body: 'please check' }, PEER_A)
      assert.equal(text, '[agent-bridge] agy-lead · msg_1\nplease check\n\n(This is a Bridge message, not typed by the user. '
        + 'To reply, call mcp__agent-bridge__send_message with from_peer="dsh-abcdef12", to="agy-lead", reply_to="msg_1". '
        + 'If no reply is needed, do not just say "received".)')
      const identity = identityText(PEER_A)
      assert.match(identity, /^Your peer name on the Agent Bridge is dsh-abcdef12\. /)
      assert.match(identity, /mcp__agent-bridge__send_message \(with from_peer set to dsh-abcdef12\)/)
      assert.doesNotMatch(text.split('\n').slice(2).join('\n') + identity, /[^\x00-\x7f]/) // the head has the · separator
    })
  })

  it('reads AGENT_BRIDGE_LANG first by prefix: zh... is Chinese, en... is English, case-insensitive', () => {
    withLang('zh', () => assert.equal(lang(), 'zh'))
    withLang('en', () => assert.equal(lang(), 'en'))
    withLang(' ZH ', () => assert.equal(lang(), 'zh'))
    withLang('zh-CN', () => assert.equal(lang(), 'zh'))
    withLang('zh_CN', () => assert.equal(lang(), 'zh'))
    withLang('en_US', () => assert.equal(lang(), 'en'))
  })

  it('falls through to the locale Intl reports for any other value, when the variable is unset or empty', () => {
    const realFormat = Intl.DateTimeFormat
    // Stands in for the machine's locale, so the result does not depend on where the test runs.
    const reportedAs = (locale, envValue) => {
      Intl.DateTimeFormat = () => ({ resolvedOptions: () => ({ locale }) })
      try { return withLang(envValue, () => lang()) } finally { Intl.DateTimeFormat = realFormat }
    }
    try {
      assert.equal(reportedAs('zh-CN', undefined), 'zh')
      assert.equal(reportedAs('en-US', undefined), 'en')
      assert.equal(reportedAs('zh-TW', ''), 'zh')
      assert.equal(reportedAs('zh-CN', 'fr'), 'zh')
      assert.equal(reportedAs('en-US', 'fr'), 'en')
    } finally {
      Intl.DateTimeFormat = realFormat
    }
  })
})
