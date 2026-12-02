import type { On } from 'claude-code'
import type { Engine } from 'claude-code/testing'
import { expect, mock, test } from 'claude-code/testing'

// Tests for the Agent Bridge mod: `claude plugin test` runs them. The Bridge is a fake behind `http.fetch`,
// so no port is opened. The receive loop is a background task: each test calls `clock.settle()`, which runs it
// until it is done (or waits on the clock). A wait with no scripted answer left says `superseded`, which ends the loop.

const NOW = 1_762_500_120_000
const CWD = '/workspace/app'
const ME = '5e5e5e5e-0000-4000-8000-000000000001'
const SELF = 'claude-app'
const START = { cwd: CWD, surface: 'terminal', isInteractive: true } as const
const FILE = (name: string) => `${CWD}/${name}`

const AGY = { peer: 'agy-lead', runtime: 'antigravity', status: 'idle' }
const AGY_OFFLINE = { peer: 'agy-old', runtime: 'antigravity', status: 'offline' }
const CLAUDE_B = { peer: 'claude-b', runtime: 'claude', status: 'idle' }
const MSG = { id: 'msg_req', from: 'agy-lead', body: 'please check the schema', refs: ['docs/a.md', 'docs/b.md'] }
const NOTE = { id: 'msg_note', from: 'agy-lead', body: 'fyi', refs: [] }

type Req = { method: string; url: string; body?: any }
type Opts = {
  env?: Record<string, string>
  files?: Record<string, string>
  peers?: object[]
  peersStatus?: number
  waits?: (object | 'conflict')[]
  onWait?: (url: string) => void
  submit?: 'ok' | 'drop'
  finalName?: string // the name a derived registration is answered with (the Bridge suffixes a taken default)
}

function fake(on: On, opts: Opts = {}) {
  const o: Opts = { peersStatus: 200, submit: 'ok', ...opts }
  const waits = [...(o.waits ?? [])]
  // The engine hands fs calls over as native paths (on Windows: a drive letter and backslashes), so the fake
  // compares bare forward-slash paths.
  const norm = (p: string) => p.replace(/\\/g, '/').replace(/^[A-Za-z]:/, '')
  const files = Object.fromEntries(Object.entries(o.files ?? {}).map(([k, v]) => [norm(k), v]))
  const reqs: Req[] = []
  const log: string[] = [] // register, wait, submit, ack:<id>, in the order they happened
  const submitted: string[] = []
  const transcript: string[] = []
  const sent: string[] = [] // recipients that reached the native session.send
  const sentTexts: string[] = []
  let n = 0
  let sessionId = ME
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, o.env ?? {})
  on('fs.exists', (_, e) => ({ value: norm(e.path) in files }))
  on('fs.read', (_, e) => ({ value: files[norm(e.path)] ?? '' }))
  // Lists only the fake files under the directory, so no real folder is read. `listed` records the directories asked for.
  const listed: string[] = []
  on('fs.list', (_, e) => {
    const dir = norm(e.path)
    listed.push(dir)
    const prefix = `${dir}/`
    const value = Object.keys(files)
      .filter(p => p.startsWith(prefix) && !p.slice(prefix.length).includes('/'))
      .map(p => ({ name: p.slice(prefix.length), kind: 'file' as const, size: 0, mtimeMs: 0, isLink: false }))
    return { value }
  })
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('session.end', (_, e) => ({ sessionId: e.sessionId }))
  on('classic.SessionStart', () => ({}))
  on('session.id', () => ({ value: sessionId }))
  on('ui.log', (_, e) => {
    if (e.to === 'transcript') transcript.push(e.text)
    return { value: undefined }
  })
  on('prompt.submit', (_, e) => {
    log.push('submit')
    if (o.submit === 'drop') return { drop: 'refused by the test' }
    submitted.push(e.text)
    return { text: e.text }
  })
  on('session.send', (_, e) => {
    sent.push(e.to)
    sentTexts.push(e.text)
    return { isDelivered: true }
  })
  on('tool.call', () => ({ result: { listing: 'ORIGINAL' }, text: 'ORIGINAL' }))
  on('http.fetch', (_, e) => {
    const method = e.init?.method ?? 'GET'
    const body = e.init?.body === undefined ? undefined : JSON.parse(e.init.body as string)
    reqs.push({ method, url: e.url, body })
    return { value: answer(method, new URL(e.url), body) }
  })

  function answer(method: string, url: URL, body: any) {
    const reply = (status: number, value: unknown) => ({
      status, ok: status < 300, headers: {}, text: typeof value === 'string' ? value : JSON.stringify(value),
    })
    const path = url.pathname
    if (method === 'POST' && path === '/api/peers/register') {
      log.push('register')
      return reply(200, { peer: body.derived && o.finalName ? o.finalName : body.peer })
    }
    if (method === 'GET' && path === '/api/peers') {
      return o.peersStatus === 200 ? reply(200, { peers: o.peers ?? [], claude_sessions: [] }) : reply(o.peersStatus!, 'down')
    }
    if (method === 'GET' && path.endsWith('/wait')) {
      log.push('wait')
      o.onWait?.(url.toString())
      const next = waits.shift() ?? { status: 'superseded', messages: [] }
      return next === 'conflict' ? reply(409, { error: 'peer_not_registered' }) : reply(200, next)
    }
    if (method === 'POST' && /^\/api\/messages\/[^/]+\/ack$/.test(path)) {
      const id = path.split('/')[3]!
      log.push(`ack:${id}`)
      return reply(200, { id })
    }
    if (method === 'POST' && path === '/api/messages') return reply(201, { id: `msg_out_${++n}` })
    return reply(404, 'not found')
  }

  return {
    o, reqs, log, submitted, transcript, sent, sentTexts, clock, listed,
    setSession(id: string) { sessionId = id },
    setFile(path: string, content: string) { files[norm(path)] = content },
    pushWait(...items: (object | 'conflict')[]) { waits.push(...items) },
  }
}

const posts = (reqs: Req[], path: string) => reqs.filter(r => r.method === 'POST' && new URL(r.url).pathname === path)
const messagesPosted = (reqs: Req[]) => posts(reqs, '/api/messages').map(r => r.body)

test('peer name: AGENT_BRIDGE_PEER beats the config files, and the session registry is not read', async ($: Engine, on) => {
  const { reqs, listed, clock } = fake(on, {
    env: { AGENT_BRIDGE_PEER: 'env-peer' },
    files: { [FILE('.agent-bridge.local.json')]: JSON.stringify({ peers: { claude: 'local-peer' } }) },
  })
  await $.session.start(START)
  await clock.settle()
  expect(posts(reqs, '/api/peers/register')[0]!.body.peer).toBe('env-peer')
  expect(listed).toEqual([])
})

test('peer name: .agent-bridge.local.json beats .agent-bridge.json, and bridge_url comes from the config', async ($: Engine, on) => {
  const { reqs, listed, clock } = fake(on, {
    files: {
      [FILE('.agent-bridge.local.json')]: JSON.stringify({ peers: { claude: 'local-peer' }, bridge_url: 'http://127.0.0.1:9999' }),
      [FILE('.agent-bridge.json')]: JSON.stringify({ peer: 'flat-peer', bridge_url: 'http://127.0.0.1:7788' }),
    },
  })
  await $.session.start(START)
  await clock.settle()
  const reg = posts(reqs, '/api/peers/register')[0]!
  expect(reg.url).toBe('http://127.0.0.1:9999/api/peers/register')
  expect(reg.body.peer).toBe('local-peer')
  expect(listed).toEqual([])
})

test('bridge URL: AGENT_BRIDGE_URL beats bridge_url in the config, and a trailing slash is dropped', async ($: Engine, on) => {
  const { reqs, clock } = fake(on, {
    env: { AGENT_BRIDGE_URL: 'http://127.0.0.1:7790/' },
    files: { [FILE('.agent-bridge.json')]: JSON.stringify({ peer: 'flat-peer', bridge_url: 'http://127.0.0.1:9999/' }) },
  })
  await $.session.start(START)
  await clock.settle()
  expect(posts(reqs, '/api/peers/register')[0]!.url).toBe('http://127.0.0.1:7790/api/peers/register')
})

test('bridge URL: the config bridge_url is used without AGENT_BRIDGE_URL, with its trailing slash dropped', async ($: Engine, on) => {
  const { reqs, clock } = fake(on, {
    files: { [FILE('.agent-bridge.json')]: JSON.stringify({ peer: 'flat-peer', bridge_url: 'http://127.0.0.1:9999/' }) },
  })
  await $.session.start(START)
  await clock.settle()
  expect(posts(reqs, '/api/peers/register')[0]!.url).toBe('http://127.0.0.1:9999/api/peers/register')
})

test('peer name: with no config and no registry record for this session it is claude-<workspace basename> on the default URL', async ($: Engine, on) => {
  const { reqs, clock } = fake(on)
  await $.session.start(START)
  await clock.settle()
  const reg = posts(reqs, '/api/peers/register')[0]!
  expect(reg.url).toBe('http://127.0.0.1:7788/api/peers/register')
  expect(reg.body).toEqual({ peer: SELF, runtime: 'claude', handle: ME, workspace: CWD, derived: true })
})

test('peer name: with no config, this session\'s name in its registry record is the peer name', async ($: Engine, on) => {
  const { reqs, listed, clock } = fake(on, {
    env: { CLAUDE_CONFIG_DIR: '/cfg' },
    files: {
      '/cfg/sessions/101.json': JSON.stringify({ sessionId: 'another-session', name: 'other-name', pid: 101 }),
      '/cfg/sessions/102.json': JSON.stringify({ sessionId: ME, name: 'app-lead', pid: 102 }),
      '/cfg/sessions/notes.txt': 'not a record',
    },
  })
  await $.session.start(START)
  await clock.settle()
  expect(listed).toEqual(['/cfg/sessions'])
  expect(posts(reqs, '/api/peers/register')[0]!.body).toEqual({ peer: 'app-lead', runtime: 'claude', handle: ME, workspace: CWD })
})

test('peer name: a session whose record has no name is claude-<workspace basename>', async ($: Engine, on) => {
  const { reqs, clock } = fake(on, {
    env: { CLAUDE_CONFIG_DIR: '/cfg' },
    files: { '/cfg/sessions/102.json': JSON.stringify({ sessionId: ME, name: null, pid: 102 }) },
  })
  await $.session.start(START)
  await clock.settle()
  expect(posts(reqs, '/api/peers/register')[0]!.body.peer).toBe(SELF)
})

test('peer name: a name the Bridge refuses (a Windows device name) is not used', async ($: Engine, on) => {
  const { reqs, clock } = fake(on, {
    env: { CLAUDE_CONFIG_DIR: '/cfg' },
    files: { '/cfg/sessions/102.json': JSON.stringify({ sessionId: ME, name: 'CON.txt', pid: 102 }) },
  })
  await $.session.start(START)
  await clock.settle()
  expect(posts(reqs, '/api/peers/register')[0]!.body.peer).toBe(SELF)
})

test('a send to a Bridge peer goes to the Bridge; it replies to the last message received from that peer, once', async ($: Engine, on) => {
  const { reqs, sent, clock } = fake(on, { peers: [AGY], waits: [{ status: 'messages', messages: [MSG, NOTE] }] })
  await $.session.start(START)
  await clock.settle()
  const first = await $.session.send({ to: 'agy-lead', text: 'answer', origin: { kind: 'model' } })
  const second = await $.session.send({ to: 'agy-lead', text: 'follow-up', origin: { kind: 'model' } })
  await clock.settle()
  expect(first).toEqual({ isDelivered: true })
  expect(second).toEqual({ isDelivered: true })
  expect(messagesPosted(reqs)).toEqual([
    { from: SELF, to: 'agy-lead', body: 'answer', reply_to: 'msg_note' },
    { from: SELF, to: 'agy-lead', body: 'follow-up' },
  ])
  expect(sent).toEqual([])
})

test('a native Claude-to-Claude send passes through and is reported as observe_only; a plugin send is not reported', async ($: Engine, on) => {
  const { reqs, sent, clock } = fake(on, { peers: [CLAUDE_B] })
  await $.session.start(START)
  await clock.settle()
  const model = await $.session.send({ to: 'claude-b', text: 'hi', origin: { kind: 'model' } })
  const plugin = await $.session.send({ to: 'claude-b', text: 'from a plugin', origin: { kind: 'plugin', name: 'other-mod' } })
  const subagent = await $.session.send({ to: 'a3cce2d60998b4b56', text: 'internal subagent task', origin: { kind: 'model' } })
  await clock.settle()
  expect(model).toEqual({ isDelivered: true })
  expect(plugin).toEqual({ isDelivered: true })
  expect(subagent).toEqual({ isDelivered: true })
  expect(sent).toEqual(['claude-b', 'claude-b', 'a3cce2d60998b4b56'])
  expect(messagesPosted(reqs)).toEqual([{ from: SELF, to: 'claude-b', body: 'hi', observe_only: true }])
})

test('ListAgents adds online non-Claude Bridge peers; with the Bridge down the listing is left as it was', async ($: Engine, on) => {
  const { o, clock } = fake(on, { peers: [AGY, AGY_OFFLINE, CLAUDE_B] })
  await $.session.start(START)
  await clock.settle()
  const up = (await $.tool.call({ tool: 'ListAgents' })) as { result: { listing: string } }
  expect(up.result.listing).toBe(['ORIGINAL', '', '  Agent Bridge peers:', '  agy-lead [bridge]  ·  antigravity  ·  idle  ·  via Agent Bridge'].join('\n'))
  o.peersStatus = 500
  await clock.advance(6_000) // the peer list is cached for 5 s
  const down = (await $.tool.call({ tool: 'ListAgents' })) as { result: { listing: string } }
  expect(down.result.listing).toBe('ORIGINAL')
})

test('receive: a batch goes into one prompt, then each message is acked', async ($: Engine, on) => {
  const { reqs, log, submitted, clock } = fake(on, { waits: [{ status: 'messages', messages: [MSG, NOTE] }] })
  await $.session.start(START)
  await clock.settle()
  expect(submitted).toEqual([
    '[agent-bridge] agy-lead · msg_req\nplease check the schema\nrefs: docs/a.md, docs/b.md\n\n[agent-bridge] agy-lead · msg_note\nfyi',
  ])
  expect(log).toEqual(['register', 'wait', 'submit', 'ack:msg_req', 'ack:msg_note', 'wait'])
  expect(reqs.filter(r => r.url.endsWith('/ack')).map(r => r.body)).toEqual([{ peer: SELF }, { peer: SELF }])
  expect(reqs.find(r => r.url.includes('/wait?'))!.url).toContain('timeout=25') // $.http.fetch gives up after 30 s
})

test('receive: a refused prompt acks nothing and says so in the transcript', async ($: Engine, on) => {
  const { log, transcript, clock } = fake(on, { submit: 'drop', waits: [{ status: 'messages', messages: [MSG] }] })
  await $.session.start(START)
  await clock.settle()
  expect(log.filter(x => x.startsWith('ack:'))).toEqual([])
  expect(transcript.join('\n')).toContain('msg_req')
})

test('receive: superseded stops polling, and the scripted message after it is never taken', async ($: Engine, on) => {
  const { log, submitted, clock } = fake(on, {
    waits: [{ status: 'superseded', messages: [] }, { status: 'messages', messages: [MSG] }],
  })
  await $.session.start(START)
  await clock.settle()
  await clock.advance(120_000)
  expect(log.filter(x => x === 'wait').length).toBe(1)
  expect(submitted).toEqual([])
})

test('receive: a 409 registers again and polling goes on', async ($: Engine, on) => {
  const { log, submitted, clock } = fake(on, { waits: ['conflict', { status: 'messages', messages: [MSG] }] })
  await $.session.start(START)
  await clock.settle()
  expect(log.filter(x => x === 'register').length).toBe(2)
  expect(submitted.length).toBe(1)
})

test('ui.render: Bridge deliveries draw as peer mail (compact & expanded); user prompts pass through', async ($: Engine, on) => {
  fake(on, { env: { AGENT_BRIDGE_LANG: 'zh' } }) // pinned: the expand hint is Chinese here, whatever the machine's locale
  const text = '[agent-bridge] agy-lead · msg_1\nfirst line\nsecond line'
  const userRow = await $.ui.render({
    surface: 'terminal',
    component: 'UserMessage',
    requestId: 'r1',
    props: { text: 'hello from user', origin: { kind: 'composer' }, isExpanded: false },
  })
  expect(userRow).toMatchObject({ type: 'engine' })

  const compact = await $.ui.render({
    surface: 'terminal',
    component: 'UserMessage',
    requestId: 'r2',
    props: { text, origin: { kind: 'plugin', name: 'agent-bridge@agent-bridge' }, isExpanded: false },
  })
  expect(JSON.stringify(compact)).toContain('Message from agy-lead')
  expect(JSON.stringify(compact)).toContain('first line')
  expect(JSON.stringify(compact)).toContain('Ctrl+O')
  expect(JSON.stringify(compact)).toContain('展开')

  const expanded = await $.ui.render({
    surface: 'terminal',
    component: 'UserMessage',
    requestId: 'r3',
    props: { text, origin: { kind: 'plugin', name: 'agent-bridge' }, isExpanded: true },
  })
  expect(JSON.stringify(expanded)).toContain('Message from agy-lead')
  expect(JSON.stringify(expanded)).toContain('msg_1')
  expect(JSON.stringify(expanded)).toContain('second line')
})

test('ui.render: the expand hint is English when AGENT_BRIDGE_LANG=en', async ($: Engine, on) => {
  fake(on, { env: { AGENT_BRIDGE_LANG: 'en' } })
  const row = await $.ui.render({
    surface: 'terminal',
    component: 'UserMessage',
    requestId: 'r4',
    props: { text: '[agent-bridge] agy-lead · msg_1\nfirst line\nsecond line', origin: { kind: 'plugin', name: 'agent-bridge@agent-bridge' }, isExpanded: false },
  })
  const json = JSON.stringify(row)
  expect(json).toContain('Message from agy-lead')
  expect(json).toContain('(Ctrl+O to expand)')
  expect(json).not.toContain('展开')
})

test('resume: session.end(resume) + classic.SessionStart(resume) rebinds peer & handle and delivers messages', async ($: Engine, on) => {
  const RESUMED = '5e5e5e5e-0000-4000-8000-000000000002'
  const { reqs, submitted, clock, setSession, setFile, pushWait } = fake(on, {
    env: { CLAUDE_CONFIG_DIR: '/cfg' },
    files: { '/cfg/sessions/102.json': JSON.stringify({ sessionId: ME, name: 'temp-01', pid: 102 }) },
  })
  await $.session.start(START)
  await clock.settle()
  expect(posts(reqs, '/api/peers/register')[0]!.body).toMatchObject({ peer: 'temp-01', handle: ME })

  await $.session.end({ reason: 'resume', sessionId: ME, resume: { id: ME } })
  setSession(RESUMED)
  setFile('/cfg/sessions/102.json', JSON.stringify({ sessionId: RESUMED, name: 'app-lead', pid: 102 }))
  pushWait({ status: 'messages', messages: [MSG] })
  await $.classic.SessionStart({ source: 'resume', cwd: CWD, session_id: RESUMED, transcript_path: '/t.jsonl' })
  await clock.settle()

  const regs = posts(reqs, '/api/peers/register')
  expect(regs.length).toBe(2)
  expect(regs[1]!.body).toMatchObject({ peer: 'app-lead', handle: RESUMED })
  expect(reqs.some(r => r.method === 'GET' && r.url.includes(`/api/peers/app-lead/wait?handle=${RESUMED}`))).toBe(true)
  expect(submitted.length).toBe(1)
})

test('rename / delayed registry write: receive detects updated nativeName after a timeout and rebinds', async ($: Engine, on) => {
  const f = fake(on, {
    env: { CLAUDE_CONFIG_DIR: '/cfg' },
    files: { '/cfg/sessions/102.json': JSON.stringify({ sessionId: ME, name: 'temp-01', pid: 102 }) },
    waits: [{ status: 'timeout', messages: [] }, { status: 'messages', messages: [MSG] }],
    onWait(url) {
      if (url.includes('/api/peers/temp-01/wait')) {
        f.setFile('/cfg/sessions/102.json', JSON.stringify({ sessionId: ME, name: 'renamed-leader', pid: 102 }))
      }
    },
  })
  await $.session.start(START)
  await f.clock.settle()
  const regs = posts(f.reqs, '/api/peers/register').map(r => r.body.peer)
  expect(regs).toEqual(['temp-01', 'renamed-leader'])
  expect(f.submitted.length).toBe(1)
})

test('relay: a message the Bridge hands over for another Claude session is sent natively, then acked as that peer', async ($: Engine, on) => {
  const { reqs, log, sent, sentTexts: texts, submitted, clock } = fake(on, {
    waits: [{ status: 'messages', messages: [], relay: [{ peer: 'claude-b', handle: 'sess-b', message: MSG }] }],
  })
  await $.session.start(START)
  await clock.settle()
  expect(reqs.find(r => r.url.includes('/wait?'))!.url).toContain('relay=1')
  expect(sent.length).toBe(1)
  expect(texts).toEqual(['[agent-bridge] agy-lead · msg_req\nplease check the schema\nrefs: docs/a.md, docs/b.md\n[reply to Bridge peer agy-lead, not the relaying session]'])
  expect(submitted).toEqual([]) // not this session's message
  expect(log).toContain('ack:msg_req')
  expect(reqs.filter(r => r.url.endsWith('/ack')).map(r => r.body)).toEqual([{ peer: 'claude-b' }])
  expect(messagesPosted(reqs)).toEqual([]) // the relay's own send is not observed as traffic
})

test('relay: a forwarded message received from a session is remembered, so a SendMessage answer carries reply_to', async ($: Engine, on) => {
  const { reqs, clock } = fake(on, { peers: [AGY] })
  on('session.receive', (_, e) => ({ text: e.text }))
  await $.session.start(START)
  await clock.settle()
  await $.session.receive({ origin: { kind: 'peer', plugin: 'agent-bridge' }, text: '[agent-bridge] agy-lead · msg_fwd\nplease look' })
  await $.session.send({ to: 'agy-lead', text: 'looked', origin: { kind: 'model' } })
  await clock.settle()
  expect(messagesPosted(reqs)).toEqual([{ from: SELF, to: 'agy-lead', body: 'looked', reply_to: 'msg_fwd' }])
})

test('ui.render: an envelope with the retired kind word still parses', async ($: Engine, on) => {
  fake(on)
  const row = await $.ui.render({
    surface: 'terminal', component: 'UserMessage', requestId: 'r6',
    props: { text: '[agent-bridge] agy-lead · request · msg_old\nold form', origin: { kind: 'peer' }, isExpanded: true },
  })
  expect(JSON.stringify(row)).toContain('Message from agy-lead')
  expect(JSON.stringify(row)).toContain('msg_old')
})

test('ui.render: a forwarded Bridge message (origin peer) draws as a message from the Bridge sender', async ($: Engine, on) => {
  fake(on)
  const row = await $.ui.render({
    surface: 'terminal', component: 'UserMessage', requestId: 'r4',
    props: { text: '[agent-bridge] agy-lead · msg_2\nhello', origin: { kind: 'peer' }, isExpanded: false },
  })
  expect(JSON.stringify(row)).toContain('Message from agy-lead')
  const plain = await $.ui.render({
    surface: 'terminal', component: 'UserMessage', requestId: 'r5',
    props: { text: 'just a session message', origin: { kind: 'peer' }, isExpanded: false },
  })
  expect(plain).toMatchObject({ type: 'engine' })
})

test('relay session: registers as the relay, waits relay=only, forwards, never prompts itself and takes no inbound', async ($: Engine, on) => {
  const { reqs, submitted, sent, clock } = fake(on, {
    env: { AGENT_BRIDGE_RELAY_ONLY: '1' },
    waits: [{ status: 'messages', messages: [NOTE], relay: [{ peer: 'claude-b', handle: 'sess-b', message: MSG }] }],
  })
  on('session.receive', (_, e) => ({ text: e.text }))
  await $.session.start(START)
  await clock.settle()
  expect(posts(reqs, '/api/peers/register')[0]!.body).toMatchObject({ peer: 'agent-bridge-relay', meta: { role: 'relay' } })
  expect(reqs.find(r => r.url.includes('/wait?'))!.url).toContain('relay=only')
  expect(submitted).toEqual([])
  expect(sent.length).toBe(1)
  expect(await $.session.receive({ origin: { kind: 'peer' }, text: 'hello relay' })).toMatchObject({ consumed: expect.any(String) })
})

test('a send to a Bridge peer named by its handle (session id) goes to the Bridge with that handle as to', async ($: Engine, on) => {
  const { reqs, sent, clock } = fake(on, { peers: [{ peer: 'codex-app', runtime: 'codex', status: 'idle', handle: 'thread-9' }] })
  await $.session.start(START)
  await clock.settle()
  const result = await $.session.send({ to: 'thread-9', text: 'by handle', origin: { kind: 'model' } })
  await clock.settle()
  expect(result).toEqual({ isDelivered: true })
  expect(messagesPosted(reqs)).toEqual([{ from: SELF, to: 'thread-9', body: 'by handle' }])
  expect(sent).toEqual([])
})

test('a handle of a native Claude session is not a Bridge target: the native send goes through', async ($: Engine, on) => {
  const { reqs, sent, clock } = fake(on, { peers: [{ peer: 'claude-b', runtime: 'claude', status: 'idle', handle: 'sess-b' }] })
  await $.session.start(START)
  await clock.settle()
  await $.session.send({ to: 'sess-b', text: 'native', origin: { kind: 'plugin', name: 'other-mod' } })
  await clock.settle()
  expect(sent).toEqual(['sess-b'])
  expect(messagesPosted(reqs)).toEqual([])
})

test('a derived name the Bridge suffixes: the receive loop waits, and the sends go, under the final name', async ($: Engine, on) => {
  const { reqs, clock } = fake(on, { finalName: 'claude-app-5e5e', waits: [{ status: 'superseded', messages: [] }] })
  await $.session.start(START)
  await clock.settle()
  expect(posts(reqs, '/api/peers/register')[0]!.body).toEqual({ peer: SELF, runtime: 'claude', handle: ME, workspace: CWD, derived: true })
  const wait = reqs.find(r => r.method === 'GET' && r.url.includes('/wait'))!
  expect(new URL(wait.url).pathname).toBe('/api/peers/claude-app-5e5e/wait')
})
