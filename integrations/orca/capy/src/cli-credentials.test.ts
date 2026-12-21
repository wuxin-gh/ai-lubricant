// Tests for the CLI-credentials bridge: the plugin writes ~/.capy-agent/credentials.json
// so Orca's launched capy-agent (ACP) has a login and can read Capy's model catalog.
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { assert, test } from 'orca/testing'
import { writeCliCredentials, type CliCredentials } from './cli-credentials.ts'

function creds(overrides: Partial<CliCredentials> = {}): CliCredentials {
  return {
    clientJwt: 'cj',
    sessionId: 'sid',
    orgId: 'org_1',
    capyApiKey: 'capy_key',
    accountId: 'acct',
    deviceId: 'device_1',
    deviceToken: 'capyd_tok',
    deviceName: 'n',
    ...overrides,
  }
}

test('writeCliCredentials creates the credentials file with the login fields', () => {
  const prevHome = process.env.HOME
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'capy-clicred-'))
  process.env.HOME = tmp
  try {
    writeCliCredentials(creds())
    const file = path.join(tmp, '.capy-agent', 'credentials.json')
    assert.equal(fs.existsSync(file), true)
    const parsed = JSON.parse(fs.readFileSync(file, 'utf8')) as CliCredentials
    assert.equal(parsed.clientJwt, 'cj')
    assert.equal(parsed.capyApiKey, 'capy_key')
    assert.equal(parsed.deviceToken, 'capyd_tok')
    // Mode 0600.
    const stat = fs.statSync(file)
    assert.equal((stat.mode & 0o777) === 0o600, true)
  } finally {
    process.env.HOME = prevHome
    fs.rmSync(tmp, { recursive: true, force: true })
  }
})

test('writeCliCredentials never throws even if the directory is a file (best-effort)', () => {
  const prevHome = process.env.HOME
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'capy-clicred-'))
  process.env.HOME = tmp
  try {
    // Block the directory path with a regular file so mkdir/write must fail.
    fs.writeFileSync(path.join(tmp, '.capy-agent'), 'blocked')
    let threw = false
    try { writeCliCredentials(creds()) } catch { threw = true }
    assert.equal(threw, false)
  } finally {
    process.env.HOME = prevHome
    fs.rmSync(tmp, { recursive: true, force: true })
  }
})
