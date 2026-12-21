// Protocol-level tests for the ACP server (no network): handshake, model catalog in
// session/new configOptions, prompt streaming, config option writes, and cancel.
// Run with: node test-acp.ts
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

// Isolate session persistence to a temp home so tests never touch ~/.capy-agent.
// NB: static `import` is hoisted before assignments, so acp.ts (whose shared.ts reads
// os.homedir() at module load) must be loaded dynamically AFTER setting HOME.
const TMP_HOME = fs.mkdtempSync(path.join(os.tmpdir(), 'acp-test-'))
process.env.HOME = TMP_HOME

const { AcpProtocol } = await import('./acp.ts') as typeof import('./acp.ts')
import type { AcpRuntime, SessionState } from './acp.ts'

function assert(cond: boolean, message: string): void {
  if (!cond) {
    console.error(`FAIL: ${message}`)
    process.exit(1)
  }
  console.log(`ok: ${message}`)
}

interface Envelope {
  jsonrpc: '2.0'
  id?: number | string | null
  method?: string
  result?: any
  error?: { code: number; message: string }
  params?: any
}

/** A fake writer + runtime that records outbound envelopes. */
function harness() {
  const out: Envelope[] = []
  const prompts: Array<{ id: string; text: string }> = []
  const cancelled: string[] = []
  const runtime: AcpRuntime = {
    models: () => [
      { id: 'particle/particle-1', name: 'Particle-1', ownedBy: 'particle' },
      { id: 'zai/glm-5.3-flash-ads', name: 'GLM 5.3 Flash (free)', ownedBy: 'zai' },
      { id: 'deepseek/deepseek-v4.1-flash-ads', name: 'DeepSeek 4.1 Flash (free)', ownedBy: 'deepseek' },
      { id: 'anthropic/claude-opus', name: 'Claude Opus', ownedBy: 'anthropic' },
    ],
    runPrompt: async (session: SessionState, text: string, notify: (delta: string) => void) => {
      prompts.push({ id: session.id, text })
      notify('Hello')
      notify(', world')
      return 'end_turn'
    },
    cancel: (session: SessionState) => {
      cancelled.push(session.id)
    },
  }
  const protocol = new AcpProtocol(runtime, (value) => out.push(value as Envelope))
  const request = (id: number, method: string, params?: unknown): void => {
    protocol.onLine(JSON.stringify({ jsonrpc: '2.0', id, method, params }))
  }
  const last = (id: number): Envelope | undefined => [...out].reverse().find((e) => e.id === id)
  const waitFor = async (id: number): Promise<Envelope> => {
    for (let i = 0; i < 200; i += 1) {
      const found = last(id)
      if (found) return found
      await new Promise((resolve) => setTimeout(resolve, 5))
    }
    throw new Error(`no response for id ${id}`)
  }
  return { protocol, out, prompts, cancelled, request, last, waitFor }
}

// 1. initialize -> protocolVersion 1 + agent info
{
  const h = harness()
  h.request(1, 'initialize', { protocolVersion: 1, clientCapabilities: { fs: {}, terminal: false } })
  const res = await h.waitFor(1)
  assert(res.result?.protocolVersion === 1, 'initialize returns protocolVersion 1')
  assert(res.result?.agentInfo?.name === 'capy-agent', 'initialize advertises agentInfo.name')
  assert(res.result?.agentCapabilities?.loadSession === true, 'initialize advertises loadSession')
  // Orca's model discovery (session listing) requires sessionCapabilities.delete.
  assert(res.result?.agentCapabilities?.sessionCapabilities?.delete !== undefined, 'initialize advertises sessionCapabilities.delete')
}

// 2. session/new exposes Capy's models in configOptions (category 'model')
{
  const h = harness()
  h.request(1, 'initialize', { protocolVersion: 1 })
  h.request(2, 'session/new', { cwd: '/tmp', mcpServers: [] })
  const res = await h.waitFor(2)
  const options: any[] = res.result?.configOptions ?? []
  const model = options.find((o) => o.category === 'model' || o.id === 'model')
  assert(!!model, 'session/new includes a model config option')
  assert(model.type === 'select', 'model option is a select')
  assert(model.options.length === 4, 'model option lists all Capy cloud models')
  assert(model.options[0].value === 'particle/particle-1', 'particle listed first')
  assert(model.currentValue === 'particle/particle-1', 'default model is particle-1 (not region-locked ads)')
  assert(typeof res.result?.sessionId === 'string' && res.result.sessionId.length > 0, 'session/new returns a sessionId')
  assert(res.result?.modes?.currentModeId === 'code', 'modes.currentModeId is set')
  assert(Array.isArray(res.result?.modes?.availableModes) && res.result.modes.availableModes[0].id === 'ask', 'modes.availableModes uses id/name entries')
}

// 3. session/prompt streams agent_message_chunk notifications then end_turn
{
  const h = harness()
  h.request(1, 'initialize', {})
  h.request(2, 'session/new', { cwd: '/tmp' })
  const newRes = await h.waitFor(2)
  const sessionId = newRes.result.sessionId
  h.request(3, 'session/prompt', { sessionId, prompt: [{ type: 'text', text: 'hi there' }] })
  const res = await h.waitFor(3)
  assert(res.result?.stopReason === 'end_turn', 'prompt returns end_turn')
  const chunks = h.out
    .filter((e) => e.method === 'session/update')
    .map((e) => e.params?.update)
    .filter((u) => u?.sessionUpdate === 'agent_message_chunk')
  assert(chunks.length === 2, 'two deltas streamed as agent_message_chunk')
  assert(chunks.map((c) => c.content.text).join('') === 'Hello, world', 'streamed text assembles')
  assert(h.prompts[0]?.text === 'hi there', 'prompt text delivered to runtime')
}

// 4. session/set_config_option writes the model back into the session
{
  const h = harness()
  h.request(1, 'initialize', {})
  h.request(2, 'session/new', { cwd: '/tmp' })
  const sessionId = (await h.waitFor(2)).result.sessionId
  h.request(3, 'session/set_config_option', { sessionId, configId: 'model', value: 'anthropic/claude-opus' })
  const res = await h.waitFor(3)
  const model = (res.result?.configOptions ?? []).find((o: any) => o.id === 'model')
  assert(model?.currentValue === 'anthropic/claude-opus', 'set_config_option updates the model')
  assert(h.protocol.sessionOf(sessionId)?.model === 'anthropic/claude-opus', 'session state keeps the chosen model')
}

// 5. session/cancel marks the session and calls runtime.cancel
{
  const h = harness()
  h.request(1, 'initialize', {})
  h.request(2, 'session/new', { cwd: '/tmp' })
  const sessionId = (await h.waitFor(2)).result.sessionId
  h.request(3, 'session/cancel', { sessionId })
  await h.waitFor(3)
  assert(h.protocol.sessionOf(sessionId)?.cancelled === true, 'cancel marks the session cancelled')
  assert(h.cancelled.includes(sessionId), 'cancel calls runtime.cancel')
}

// 6. unknown method -> -32601, malformed line ignored
{
  const h = harness()
  h.request(1, 'nope/nope', {})
  const res = await h.waitFor(1)
  assert(res.error?.code === -32601, 'unknown method returns -32601')
  h.protocol.onLine('not json')
  h.protocol.onLine('')
  const before = h.out.length
  h.protocol.onLine('{"broken"')
  assert(h.out.length === before, 'malformed lines emit nothing')
}

// 7. prompt to a session not in memory revives it (same id) and runs (Orca may respawn)
{
  const h = harness()
  h.request(1, 'initialize', {})
  h.request(2, 'session/prompt', { sessionId: 'revived-id', prompt: [{ type: 'text', text: 'x' }] })
  const res = await h.waitFor(2)
  assert(res.result?.stopReason === 'end_turn', 'prompt to an unknown session revives and runs (end_turn)')
  assert(h.protocol.sessionOf('revived-id') !== undefined, 'revived session keeps the requested id')
  assert(h.prompts[0]?.text === 'x', 'revived session received the prompt text')
}

// 8. empty model catalog -> a placeholder option (so Orca never shows "not loaded")
{
  const out: Envelope[] = []
  const emptyRuntime: AcpRuntime = {
    models: () => [],
    runPrompt: async () => 'end_turn',
    cancel: () => {},
  }
  const protocol = new AcpProtocol(emptyRuntime, (value) => out.push(value as Envelope))
  protocol.onLine(JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'initialize', params: {} }))
  protocol.onLine(JSON.stringify({ jsonrpc: '2.0', id: 2, method: 'session/new', params: { cwd: '/tmp' } }))
  let res: Envelope | undefined
  for (let i = 0; i < 200; i += 1) {
    res = out.find((e) => e.id === 2)
    if (res) break
    await new Promise((resolve) => setTimeout(resolve, 5))
  }
  const model = (res?.result?.configOptions ?? []).find((o: any) => o.id === 'model')
  assert(Array.isArray(model?.options) && model.options.length === 1, 'empty catalog yields a placeholder model option')
  assert(model.options[0].value === '__unconfigured__', 'placeholder model value is __unconfigured__')
  assert((res?.result?.configOptions ?? []).find((o: any) => o.id === 'model')?.currentValue === '__unconfigured__', 'session defaults to the placeholder model')
}

// 9. Orca model-discovery flow: initialize (need sessionCapabilities.delete) -> session/new ->
// read model options -> session/delete. Mirrors Kgt in Orca's backend.
{
  const h = harness()
  h.request(1, 'initialize', { protocolVersion: 1 })
  const initRes = await h.waitFor(1)
  const canDelete = initRes.result?.agentCapabilities?.sessionCapabilities?.delete !== undefined
  assert(canDelete, 'Orca can run session-based model discovery (sessionCapabilities.delete present)')
  h.request(2, 'session/new', { cwd: '/tmp', mcpServers: [] })
  const sn = await h.waitFor(2)
  const model = (sn.result?.configOptions ?? []).find((o: any) => o.category === 'model')
  assert(model?.options?.length === 4, 'model options read from session/new configOptions')
  h.request(3, 'session/delete', { sessionId: sn.result.sessionId })
  const del = await h.waitFor(3)
  assert(del.error === undefined, 'session/delete succeeds')
  assert(h.protocol.sessionOf(sn.result.sessionId) === undefined, 'session/delete removes the session')
}

// 10. session/load must keep the requested session id (Orca keeps using it afterwards)
{
  const h = harness()
  h.request(1, 'initialize', {})
  h.request(2, 'session/load', { sessionId: 'keep-me', cwd: '/tmp', mcpServers: [] })
  const res = await h.waitFor(2)
  assert(res.result?.sessionId === 'keep-me', 'session/load preserves the requested sessionId')
  // set_config_option for that id must find the session (not return empty)
  h.request(3, 'session/set_config_option', { sessionId: 'keep-me', configId: 'model', value: 'anthropic/claude-opus' })
  const opt = await h.waitFor(3)
  const model = (opt.result?.configOptions ?? []).find((o: any) => o.id === 'model')
  assert(model?.currentValue === 'anthropic/claude-opus', 'set_config_option after load finds the session')
}

// 11. session/load with a DIFFERENT cwd than the saved session must not reuse the jam
{
  const out: Envelope[] = []
  const tmpHome = process.env.HOME!
  // Seed a persisted session record with a bound jam + cwd.
  const fsx = await import('node:fs')
  const pth = await import('node:path')
  const dir = pth.join(tmpHome, '.capy-agent', 'sessions')
  fsx.mkdirSync(dir, { recursive: true })
  fsx.writeFileSync(pth.join(dir, 'sess-cwd.json'), JSON.stringify({
    id: 'sess-cwd', cwd: '/work/a', model: 'particle/particle-1', mode: 'code',
    history: [{ role: 'user', content: 'hi' }, { role: 'assistant', content: 'yo' }],
    threadId: 'jam_bound',
  }))
  const runtime = { models: () => [{ id: 'particle/particle-1', name: 'P', ownedBy: 'p' }], runPrompt: async () => 'end_turn' as const, cancel: () => {} }
  const protocol = new AcpProtocol(runtime as any, (v) => out.push(v as Envelope))
  const send = (id: number, method: string, params?: unknown) => protocol.onLine(JSON.stringify({ jsonrpc: '2.0', id, method, params }))
  const wait = async (id: number) => { for (let i=0;i<200;i++){ const f=out.find(e=>e.id===id); if(f) return f; await new Promise(r=>setTimeout(r,5)) } throw new Error('no '+id) }
  send(1, 'initialize', {})
  // Same cwd -> jam reused
  send(2, 'session/load', { sessionId: 'sess-cwd', cwd: '/work/a', mcpServers: [] })
  await wait(2)
  assert(protocol.sessionOf('sess-cwd')?.threadId === 'jam_bound', 'load with matching cwd reuses the bound jam')
  // Different cwd -> jam dropped
  send(3, 'session/load', { sessionId: 'sess-cwd', cwd: '/work/b', mcpServers: [] })
  await wait(3)
  assert(protocol.sessionOf('sess-cwd')?.threadId === null, 'load with different cwd clears the bound jam (no cross-workspace reuse)')
}


// 13. same Orca sessionId across turns must reuse the same jam (threadId persists)
{
  const out: Envelope[] = []
  const runtime = {
    models: () => [{ id: 'particle/particle-1', name: 'P', ownedBy: 'p' }],
    runPrompt: (async () => 'end_turn' as const) as never,
    cancel: () => {},
  }
  const { AcpProtocol } = await import('./acp.ts')
  const protocol = new AcpProtocol(runtime as any, (v) => out.push(v as Envelope))
  const send = (id: number, method: string, params?: unknown) => protocol.onLine(JSON.stringify({ jsonrpc: '2.0', id, method, params }))
  const wait = async (id: number) => { for (let i = 0; i < 300; i++) { const f = out.find((e) => e.id === id); if (f) return f; await new Promise((r) => setTimeout(r, 5)) } throw new Error('no ' + id) }
  send(1, 'initialize', {})
  send(2, 'session/new', { cwd: '/test/same-sid', mcpServers: [] })
  const sid = (await wait(2)).result.sessionId
  send(3, 'session/prompt', { sessionId: sid, prompt: [{ type: 'text', text: 'a' }] })
  await wait(3)
  // Emulate runTurn having created a jam and reported it via onThread.
  protocol.sessionOf(sid)!.threadId = 'jam_same_1'
  send(4, 'session/prompt', { sessionId: sid, prompt: [{ type: 'text', text: 'b' }] })
  await wait(4)
  assert(protocol.sessionOf(sid)?.threadId === 'jam_same_1', 'turn 2 on the same sid keeps the same jam')
}

console.log('ACP ALL PASS')
