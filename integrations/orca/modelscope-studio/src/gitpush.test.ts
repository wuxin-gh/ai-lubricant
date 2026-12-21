// 推送逻辑单测：用假 git 记录调用序列，验证「不 clone / 空仓库容忍 / 无变化不 commit /
// 令牌不进 argv 进 0600 临时配置 / 失败输出脱敏」。
import { assert, test } from 'orca/testing'

const ok: (value: unknown, message?: string) => asserts value = (value, message) => assert.ok(value, message ?? 'assertion failed')


import { readFileSync, statSync } from 'node:fs'
import { pushFiles, redact, StudioPushError, type GitRunner } from './gitpush'

const TOKEN = 'ms-TOKEN-abcdefghijklmnop'

/** 假 git：behaviour 收到去掉 `-c …` 前缀后的逻辑参数。 */
function recordingGit(behaviour: (args: string[]) => number = () => 0): { run: GitRunner; calls: string[][]; envs: Array<NodeJS.ProcessEnv> } {
  const plain = (args: string[]): string[] => (args[0] === '-c' ? args.slice(2) : args)
  const calls: string[][] = []
  const envs: Array<NodeJS.ProcessEnv> = []
  const run: GitRunner = async (args, { env }) => {
    calls.push(args)
    envs.push(env)
    const code = behaviour(plain(args))
    return { code, stdout: '', stderr: code === 0 ? '' : `fatal: ${TOKEN} rejected` }
  }
  return { run, calls, envs }
}

test('完整推送序列：init → remote → fetch → 写文件 → add → commit → push', async () => {
  const configSnapshots: string[] = []
  const modes: number[] = []
  const calls: string[][] = []
  const run: GitRunner = async (args, { env }) => {
    calls.push(args)
    // 临时 git 配置在 pushFiles 的 finally 里删掉——运行中读出来看内容与权限。
    const configPath = String(env.GIT_CONFIG_GLOBAL)
    assert.equal(statSync(configPath).mode & 0o777, 0o600)
    configSnapshots.push(readFileSync(configPath, 'utf8'))
    for (const value of Object.values(env)) ok(!String(value).includes(TOKEN), 'token leaked into env value')
    const mode = args.includes('--cached') ? 1 : 0
    return { code: mode, stdout: '', stderr: '' }
  }
  void modes
  const result = await pushFiles({
    owner: 'alice',
    repo: 'orca-orca-x',
    token: TOKEN,
    files: { Dockerfile: 'FROM node:22\n', 'entrypoint.sh': '#!/bin/bash\n' },
    runGit: run
  })
  assert.equal(result.pushed, true)
  assert.equal(result.repoUrl, 'https://www.modelscope.cn/studios/alice/orca-orca-x.git')
  const logical = calls.map((args) => args.filter((a) => a !== '-c' && a !== 'core.autocrlf=false').join(' '))
  assert.equal(logical[0], 'init -q')
  assert.equal(logical[1], 'remote add origin https://www.modelscope.cn/studios/alice/orca-orca-x.git')
  assert.equal(logical[2], 'fetch -q --depth=1 origin master')
  ok(logical.includes('add -A'))
  ok(logical.includes('update-index --chmod=+x -- entrypoint.sh'))
  ok(logical.some((line) => line.startsWith('commit -q -m')))
  assert.equal(logical[logical.length - 1], 'push -q origin HEAD:master')

  // 令牌只在临时 git 配置里：argv 与 env 的值里都不出现。
  for (const args of calls) ok(!args.join(' ').includes(TOKEN), 'token leaked into argv')
  ok(configSnapshots.length > 0)
  ok(configSnapshots[0].includes(Buffer.from(`oauth2:${TOKEN}`).toString('base64')))
  ok(configSnapshots[0].includes('clean = cat'))
})

test('空仓库（fetch 失败）照常推送；内容无变化时不 commit、不 push', async () => {
  const empty = recordingGit((args) => (args[0] === 'fetch' ? 128 : args.includes('--cached') ? 1 : 0))
  const result = await pushFiles({ owner: 'a', repo: 'r', token: TOKEN, files: { Dockerfile: 'x' }, runGit: empty.run })
  assert.equal(result.pushed, true)
  ok(!empty.calls.some((args) => args.includes('reset')))

  const unchanged = recordingGit((args) => (args.includes('--cached') ? 0 : 0))
  const same = await pushFiles({ owner: 'a', repo: 'r', token: TOKEN, files: { Dockerfile: 'x' }, runGit: unchanged.run })
  assert.equal(same.pushed, false)
  ok(!unchanged.calls.some((args) => args[0] === 'commit' || args[0] === 'push'))
})

test('git 失败时抛错且输出里的令牌被抹掉', async () => {
  const failing = recordingGit((args) => (args[0] === 'push' ? 1 : args.includes('--cached') ? 1 : 0))
  try {
    await pushFiles({ owner: 'a', repo: 'r', token: TOKEN, files: { Dockerfile: 'x' }, runGit: failing.run })
    assert.fail('should throw')
  } catch (error) {
    ok(error instanceof StudioPushError)
    ok(!(error as Error).message.includes(TOKEN))
    assert.match((error as Error).message, /\*\*\*/)
  }
})

test('参数校验：空 owner / 空令牌 / 空文件', async () => {
  const { run } = recordingGit()
  await assert.rejects(pushFiles({ owner: '', repo: 'r', token: TOKEN, files: { a: 'x' }, runGit: run }), /owner/)
  await assert.rejects(pushFiles({ owner: 'a', repo: 'r', token: '', files: { a: 'x' }, runGit: run }), /令牌/)
  await assert.rejects(pushFiles({ owner: 'a', repo: 'r', token: TOKEN, files: {}, runGit: run }), /没有可推送的文件/)
})

test('redact 抹掉明文与 base64 两种形态', () => {
  const basic = Buffer.from(`oauth2:${TOKEN}`).toString('base64')
  const text = `x ${TOKEN} y ${basic}`
  const out = redact(text, TOKEN)
  ok(!out.includes(TOKEN))
  ok(!out.includes(basic))
})
