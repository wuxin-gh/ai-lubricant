// Protocol-level tests for the ported headless device: path confinement,
// machine handlers, and the tunnel frame codec. No network, no real WebSocket.
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { assert, test } from 'orca/testing'
import { confine, JamRootRegistry, jamIdOf, resolveMachineRoot } from './machine-path.ts'
import { machineResult, refusalFor, sha256OfText, writeFileSafely } from './machine-handlers.ts'
import type { MachineCapability } from './machine-handlers.ts'

function tempRoot(): string {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'capy-wt-'))
}

test('confine keeps paths inside the root and refuses escapes', () => {
  const root = tempRoot()
  const ok = confine(root, 'src/app.ts')
  assert.equal(ok.ok, true)
  if (ok.ok) assert.equal(ok.real, path.join(fs.realpathSync(root), 'src/app.ts'))

  const dash = confine(root, '..')
  assert.equal(dash.ok, false)
  if (!dash.ok) assert.match(dash.reason, /outside worktree root/)

  const abs = confine(root, '/etc/passwd')
  assert.equal(abs.ok, false)

  const nul = confine(root, 'a\0b')
  assert.equal(nul.ok, false)

  const missing = confine(root, 'nope.txt', { mustExist: true })
  assert.equal(missing.ok, false)
  if (!missing.ok) assert.equal(missing.reason, 'not found')

  const empty = confine(root, '')
  assert.equal(empty.ok, false)
})

test('confine refuses a symlink that escapes the root, allows one that stays inside', () => {
  const root = tempRoot()
  const outside = tempRoot()
  fs.writeFileSync(path.join(outside, 'secret.txt'), 'x')
  fs.symlinkSync(path.join(outside, 'secret.txt'), path.join(root, 'escape.txt'))
  const escaped = confine(root, 'escape.txt')
  assert.equal(escaped.ok, false)
  if (!escaped.ok) assert.match(escaped.reason, /symlink escapes/)

  fs.mkdirSync(path.join(root, 'real'))
  fs.writeFileSync(path.join(root, 'real', 'ok.txt'), 'y')
  fs.symlinkSync(path.join(root, 'real', 'ok.txt'), path.join(root, 'inside.txt'))
  const inside = confine(root, 'inside.txt')
  assert.equal(inside.ok, true)

  // Write targets that are symlinks are refused even when they point inside.
  const writeRefused = confine(root, 'inside.txt', { denySymlinkTarget: true })
  assert.equal(writeRefused.ok, false)
  if (!writeRefused.ok) assert.match(writeRefused.reason, /refusing to write through symlink/)
})

test('writeFileSafely writes atomically and refuses symlink targets', () => {
  const root = tempRoot()
  const file = path.join(root, 'a.txt')
  writeFileSafely(file, 'hello')
  assert.equal(fs.readFileSync(file, 'utf8'), 'hello')
  assert.equal(fs.readdirSync(root).filter((name) => name.includes('.capy-tmp-')).length, 0)

  const target = path.join(root, 'target.txt')
  fs.writeFileSync(target, 'old')
  fs.symlinkSync(target, path.join(root, 'link.txt'))
  assert.throws(() => writeFileSafely(path.join(root, 'link.txt'), 'new'), /symlink/)
})

test('worktree_ensure creates a directory inside base and records it per jam', async () => {
  const base = tempRoot()
  const registry = new JamRootRegistry()
  const outcome = await machineResult('worktree_ensure', { root: 'jam_1' }, { base, root: base, capability: 'files' })
  assert.equal(outcome.status, 'succeeded')
  if (outcome.status === 'succeeded') {
    const result = outcome.result as { root: string; created: boolean }
    assert.equal(result.created, true)
    assert.equal(result.root, path.join(fs.realpathSync(base), 'jam_1'))
    registry.set(jamIdOf({ 'x-capy-jam-id': 'j1' }), result.root)
  }

  const refused = await machineResult('worktree_ensure', { root: '../escape' }, { base, root: base, capability: 'files' })
  assert.equal(refused.status, 'failed')

  const resolved = resolveMachineRoot({ 'x-capy-jam-id': 'j1' }, base, registry)
  assert.match(resolved, /jam_1$/)
  assert.equal(resolveMachineRoot({ 'x-capy-jam-id': 'unknown' }, base, registry), base)
})

test('worktree_list lists only top-level directories', async () => {
  const base = tempRoot()
  fs.mkdirSync(path.join(base, 'b'))
  fs.mkdirSync(path.join(base, 'a'))
  fs.writeFileSync(path.join(base, 'file.txt'), 'x')
  const outcome = await machineResult('worktree_list', {}, { base, root: base, capability: 'files' })
  assert.equal(outcome.status, 'succeeded')
  if (outcome.status === 'succeeded') {
    const entries = (outcome.result as { entries: { name: string }[] }).entries.map((entry) => entry.name)
    assert.deepEqual(entries, ['a', 'b'])
  }
})

test('worktree_list on a not-yet-created base returns an empty list, not an error', async () => {
  const base = path.join(tempRoot(), 'does-not-exist-yet')
  const outcome = await machineResult('worktree_list', {}, { base, root: base, capability: 'files' })
  assert.equal(outcome.status, 'succeeded')
  if (outcome.status === 'succeeded') {
    assert.deepEqual((outcome.result as { entries: unknown[] }).entries, [])
  }
})

test('write / read / edit / file_read / file_write round-trip inside root', async () => {
  const root = tempRoot()
  const ctx = { base: root, root, capability: 'files' as MachineCapability }

  const written = await machineResult('write', { path: 'notes/a.txt', content: 'line1\nline2\n' }, ctx)
  assert.equal(written.status, 'succeeded')

  const read = await machineResult('read', { path: 'notes/a.txt' }, ctx)
  assert.equal(read.status, 'succeeded')
  if (read.status === 'succeeded') {
    const result = read.result as { content: string; totalLines: number; isError: boolean }
    assert.equal(result.content, 'line1\nline2\n')
    assert.equal(result.isError, false)
  }

  const edited = await machineResult('edit', { path: 'notes/a.txt', oldString: 'line2', newString: 'LINE2' }, ctx)
  assert.equal(edited.status, 'succeeded')
  assert.equal(fs.readFileSync(path.join(root, 'notes/a.txt'), 'utf8'), 'line1\nLINE2\n')

  // Two occurrences without replaceAll: refused with a helpful message.
  fs.writeFileSync(path.join(root, 'notes/dup.txt'), 'x x x')
  const ambiguous = await machineResult('edit', { path: 'notes/dup.txt', oldString: 'x', newString: 'y' }, ctx)
  assert.equal(ambiguous.status, 'failed')
  if (ambiguous.status === 'failed') assert.match(ambiguous.error.message, /occurrences/)
  const replaceAll = await machineResult('edit', { path: 'notes/dup.txt', oldString: 'x', newString: 'y', replaceAll: true }, ctx)
  assert.equal(replaceAll.status, 'succeeded')
  assert.equal(fs.readFileSync(path.join(root, 'notes/dup.txt'), 'utf8'), 'y y y')

  // file_read returns text + sha; file_write with a matching baseSha succeeds, a stale one conflicts.
  const fileRead = await machineResult('file_read', { path: 'notes/a.txt' }, ctx)
  assert.equal(fileRead.status, 'succeeded')
  let sha = ''
  if (fileRead.status === 'succeeded') {
    const result = fileRead.result as { content: { text: string }; sha: string }
    assert.equal(result.content.text, 'line1\nLINE2\n')
    sha = result.sha
  }
  status(await machineResult('file_write', { path: 'notes/a.txt', content: 'v2', baseSha: sha }, ctx), 'succeeded')
  const conflict = await machineResult('file_write', { path: 'notes/a.txt', content: 'v3', baseSha: sha }, ctx)
  assert.equal(conflict.status, 'succeeded')
  if (conflict.status === 'succeeded') assert.equal((conflict.result as { kind: string }).kind, 'conflict')

  const missing = await machineResult('file_read', { path: 'nope.txt' }, ctx)
  assert.equal(missing.status, 'succeeded')
  if (missing.status === 'succeeded') assert.equal((missing.result as { kind: string }).kind, 'missing')
})

test('project handlers refuse paths outside the root and the refusals are classified', async () => {
  const root = tempRoot()
  const ctx = { base: root, root, capability: 'files' as MachineCapability }
  const outside = await machineResult('write', { path: '/tmp/capy-escape.txt', content: 'x' }, ctx)
  assert.equal(outside.status, 'failed')
  if (outside.status === 'failed') assert.equal(outside.error.code, 'MachineServer.Refused')

  const missing = await machineResult('edit', { path: 'nope.txt', oldString: 'a', newString: 'b' }, ctx)
  assert.equal(missing.status, 'failed')
  if (missing.status === 'failed') assert.equal(missing.error.code, 'MachineServer.FileError')
})

test('capability off refuses every handler; files allows files but not bash; full allows bash', async () => {
  const root = tempRoot()
  const off = refusalFor('bash', 'off')
  assert.ok(off && off.includes('禁用'))
  assert.ok(refusalFor('read', 'off'))

  assert.equal(refusalFor('read', 'files'), null)
  assert.equal(refusalFor('worktree_ensure', 'files'), null)
  assert.ok(refusalFor('bash', 'files'))
  assert.equal(refusalFor('bash', 'full'), null)
  assert.ok(refusalFor('volume_probe', 'full'))

  const offWrite = await machineResult('write', { path: 'a.txt', content: 'x' }, { base: root, root, capability: 'off' })
  assert.equal(offWrite.status, 'failed')
  if (offWrite.status === 'failed') assert.equal(offWrite.error.code, 'MachineServer.Unavailable')

  const bash = await machineResult('bash', { command: 'echo hi' }, { base: root, root, capability: 'full', env: { PATH: process.env.PATH } })
  assert.equal(bash.status, 'succeeded')
  if (bash.status === 'succeeded') {
    const result = bash.result as { stdout: string; exitCode: number; isError: boolean }
    assert.equal(result.stdout.trim(), 'hi')
    assert.equal(result.exitCode, 0)
    assert.equal(result.isError, false)
  }

  const failed = await machineResult('bash', { command: 'exit 3' }, { base: root, root, capability: 'full', env: { PATH: process.env.PATH } })
  assert.equal(failed.status, 'succeeded')
  if (failed.status === 'succeeded') {
    const result = failed.result as { exitCode: number; isError: boolean }
    assert.equal(result.exitCode, 3)
    assert.equal(result.isError, true)
  }
})

test('bash runs inside the jam root and a timed-out command is killed and flagged', async () => {
  const base = tempRoot()
  const jamRoot = path.join(base, 'jam')
  fs.mkdirSync(jamRoot)
  const pwd = await machineResult('bash', { command: 'pwd' }, {
    base, root: jamRoot, capability: 'full', env: { PATH: process.env.PATH },
  })
  assert.equal(pwd.status, 'succeeded')
  if (pwd.status === 'succeeded') {
    assert.equal((pwd.result as { stdout: string }).stdout.trim(), fs.realpathSync(jamRoot))
  }

  const slow = await machineResult('bash', { command: 'sleep 5', timeoutSeconds: 1 }, {
    base, root: jamRoot, capability: 'full', env: { PATH: process.env.PATH },
  })
  assert.equal(slow.status, 'succeeded')
  if (slow.status === 'succeeded') {
    const result = slow.result as { timedOut: boolean; isError: boolean }
    assert.equal(result.timedOut, true)
    assert.equal(result.isError, true)
  }
})

test('bash env whitelist never forwards *_KEY/*_TOKEN variables', async () => {
  const root = tempRoot()
  const outcome = await machineResult('bash', { command: 'echo "${CAPY_API_KEY:-none}-${PATH:-none}"' }, {
    base: root,
    root,
    capability: 'full',
    env: { PATH: '/usr/bin:/bin', CAPY_API_KEY: 'secret-123', HOME: root },
  })
  assert.equal(outcome.status, 'succeeded')
  if (outcome.status === 'succeeded') {
    const stdout = (outcome.result as { stdout: string }).stdout.trim()
    assert.ok(stdout.startsWith('none-'))
    assert.ok(!stdout.includes('secret-123'))
  }
})

test('JamRootRegistry expires entries and caps size', () => {
  let now = 0
  const registry = new JamRootRegistry({ ttlMs: 1000, capacity: 2, now: () => now })
  registry.set('a', '/a')
  registry.set('b', '/b')
  registry.set('c', '/c')
  assert.equal(registry.size, 2)
  assert.equal(registry.get('a'), undefined)
  assert.equal(registry.get('c'), '/c')
  now = 10_000
  assert.equal(registry.get('b'), undefined)
  assert.equal(registry.get('c'), undefined)
})

test('sha256OfText matches the sha256 of the encoded text', () => {
  assert.equal(sha256OfText('hello'), '2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824')
})

function status(outcome: { status: string }, expected: string): void {
  assert.equal(outcome.status, expected)
}
