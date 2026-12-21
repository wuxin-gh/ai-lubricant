// Tests for the session-binding reader (parses ~/.capy-agent/sessions/*.json).
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { assert, test } from 'orca/testing'

// The reader resolves the directory from os.homedir() at call time, so point HOME at a
// temp dir (os.homedir() honors $HOME on POSIX) and write fixture files there.
function withTempHome(fn: (dir: string) => void): void {
  const prev = process.env.HOME
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'capy-sess-'))
  process.env.HOME = tmp
  try {
    fn(tmp)
  } finally {
    process.env.HOME = prev
    fs.rmSync(tmp, { recursive: true, force: true })
  }
}

test('readSessionBindings parses session files, newest first', async () => {
  const { readSessionBindings } = await import('./sessions-reader.ts')
  withTempHome((home) => {
    const dir = path.join(home, '.capy-agent', 'sessions')
    fs.mkdirSync(dir, { recursive: true })
    fs.writeFileSync(path.join(dir, 'a.json'), JSON.stringify({
      id: 'capy-1', cwd: '/work/a', model: 'm1', mode: 'code',
      history: [{ role: 'user', content: 'x' }], threadId: 'jam_a',
    }))
    // Older file (set mtime in the past).
    const bFile = path.join(dir, 'b.json')
    fs.writeFileSync(bFile, JSON.stringify({
      id: 'capy-2', cwd: '/work/b', model: 'm2', mode: 'code', history: [], threadId: null,
    }))
    const past = new Date(Date.now() - 60_000)
    fs.utimesSync(bFile, past, past)

    const rows = readSessionBindings()
    assert.equal(rows.length, 2)
    assert.equal(rows[0].sessionId, 'capy-1', 'newest first')
    assert.equal(rows[0].threadId, 'jam_a')
    assert.equal(rows[0].cwd, '/work/a')
    assert.equal(rows[0].historyLength, 1)
    assert.equal(rows[1].threadId, null, 'unbound session has null threadId')
  })
})

test('readSessionBindings returns [] when the directory is missing', async () => {
  const { readSessionBindings } = await import('./sessions-reader.ts')
  withTempHome(() => {
    assert.deepEqual(readSessionBindings(), [])
  })
})

test('clearPausedSessions removes stale sessions and bindings', async () => {
  const { clearPausedSessions, STALE_MS } = await import('./sessions-reader.ts')
  withTempHome((home) => {
    const dir = path.join(home, '.capy-agent', 'sessions')
    fs.mkdirSync(dir, { recursive: true })
    // Fresh session (kept) and stale session (removed).
    fs.writeFileSync(path.join(dir, 'fresh.json'), JSON.stringify({ id: 'fresh', threadId: 'jam_f', history: [] }))
    const staleFile = path.join(dir, 'stale.json')
    fs.writeFileSync(staleFile, JSON.stringify({ id: 'stale', threadId: 'jam_s', history: [] }))
    const old = new Date(Date.now() - (STALE_MS + 60_000))
    fs.utimesSync(staleFile, old, old)
    // A cwd binding file with fresh + stale entries.
    const bf = path.join(home, '.capy-agent', 'cwd-bindings.json')
    const now = Date.now()
    fs.writeFileSync(bf, JSON.stringify({
      '/fresh': { threadId: 'j1', at: now },
      '/stale': { threadId: 'j2', at: now - (STALE_MS + 60_000) },
    }))
    const result = clearPausedSessions(false)
    assert.equal(result.removedSessions, 1, 'one stale session removed')
    assert.equal(result.removedBindings, 1, 'one stale binding removed')
    assert.equal(fs.existsSync(path.join(dir, 'fresh.json')), true, 'fresh session kept')
  })
})

test('clearPausedSessions(all) removes everything', async () => {
  const { clearPausedSessions } = await import('./sessions-reader.ts')
  withTempHome((home) => {
    const dir = path.join(home, '.capy-agent', 'sessions')
    fs.mkdirSync(dir, { recursive: true })
    fs.writeFileSync(path.join(dir, 'a.json'), JSON.stringify({ id: 'a' }))
    const bf = path.join(home, '.capy-agent', 'cwd-bindings.json')
    fs.writeFileSync(bf, JSON.stringify({ '/x': { threadId: 'j', at: Date.now() } }))
    const result = clearPausedSessions(true)
    assert.equal(result.removedSessions, 1)
    assert.equal(result.removedBindings, 1)
  })
})
