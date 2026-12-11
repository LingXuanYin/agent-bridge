// Driver of tests/test_delivery_e2e.py: the dsh plugin (integrations/dsh/index.js) in a fake dsh context, against
// the Bridge whose URL is argv[2]. One session; its first follow-up throws (argv[3] = how many throw), the later
// ones land. It runs until stdin closes, then prints what the session got as one JSON line.
//
// Not a node:test file and not under integrations/dsh/test, so `npm test` there does not pick it up.
import { apply } from '../integrations/dsh/index.js'
import { createFakeCtx } from '../integrations/dsh/test/fakes.js'

const [bridgeUrl, failFirst = '0'] = process.argv.slice(2)
const ctx = createFakeCtx()
apply(ctx, { bridgeUrl, peerPrefix: 'dsh', launcher: false })
const agent = ctx.addAgent({ id: 'session-abcdef12-3456-7890-abcd-ef1234567890', cwd: process.cwd(), status: 'running' }) // a session links once it runs

let left = Number(failFirst)
const thrown = []
const landed = []
agent.followup = (message) => {
  if (left > 0) {
    left -= 1
    thrown.push(message.source.messageId)
    throw new Error('the session refused the follow-up')
  }
  landed.push(message.source.messageId)
}

process.stdin.resume()
process.stdin.on('end', () => {
  ctx.emit('dispose', {})
  process.stdout.write(`${JSON.stringify({ thrown, landed, logs: ctx.logs.map((entry) => entry.message) })}\n`)
  process.exit(0)
})
