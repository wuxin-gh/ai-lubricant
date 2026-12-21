// 旧 DSH 配置解析 + 遗留 npc 进程匹配/停止的纯函数单测（全离线）。
import { assert, test } from 'orca/testing'
import { normalizeDomain, parsePort, validateVkey } from './config'
import {
  findLegacyNpcPids,
  isLegacyNpcCommand,
  parseLegacyConfigText,
  parsePsOutput,
  stopLegacyProcesses
} from './legacy'

const validators = { validateVkey, normalizeDomain, parsePort }
const VKEY = 'SUPERSECRET-VKEY-12345'

test('解析 DSH 配置：正常结构、隧道字段归一，vkey 合法返回', () => {
  const text = JSON.stringify({
    npsServer: 'demo.example.com',
    bridgePort: '8024',
    vkey: VKEY,
    tunnels: [
      { id: 'dsh', name: 'DSH 网页', localPort: 7788, serverPort: 10086 },
      { name: '无 id 的隧道', localHost: '0.0.0.0', localPort: '7712', serverPort: '10087' },
      { id: 'bad', name: '非法', localPort: 0, serverPort: 10088 }
    ]
  })
  const parsed = parseLegacyConfigText(text, validators)
  assert.equal(parsed.ok, true)
  if (!parsed.ok) return
  assert.equal(parsed.vkey, VKEY)
  assert.equal(parsed.npsServer, 'demo.example.com')
  assert.equal(parsed.bridgePort, 8024)
  assert.equal(parsed.tunnels.length, 2)
  assert.deepEqual(parsed.tunnels[0], { id: 'dsh', name: 'DSH 网页', localHost: '127.0.0.1', localPort: 7788, serverPort: 10086 })
  assert.equal(parsed.tunnels[1].id, 'legacy-10087')
  assert.equal(parsed.tunnels[1].localHost, '0.0.0.0')
  assert.equal(parsed.skippedInvalid, 1)
})

test('解析 DSH 配置：缺失 / 坏 JSON / 非对象 / 缺 vkey / 非法 vkey 都拒绝且错误不含 vkey', () => {
  assert.equal(parseLegacyConfigText('', validators).ok, false)
  const broken = parseLegacyConfigText(`{"vkey":"${VKEY}",`, validators)
  assert.equal(broken.ok, false)
  if (!broken.ok) assert.equal(broken.message.includes(VKEY), false)
  assert.equal(parseLegacyConfigText('[]', validators).ok, false)
  assert.equal(parseLegacyConfigText('{"vkey":""}', validators).ok, false)
  assert.equal(parseLegacyConfigText(`{"vkey":"bad;vkey","npsServer":"demo.example.com","bridgePort":8024,"tunnels":[]}`, validators).ok, false)
  assert.equal(parseLegacyConfigText(`{"vkey":"${VKEY}","npsServer":"demo.example.com","bridgePort":8024,"tunnels":{}}`, validators).ok, false)
  assert.equal(parseLegacyConfigText(`{"vkey":"${VKEY}","npsServer":"evil]\\n","bridgePort":8024,"tunnels":[]}`, validators).ok, false)
})

test('parsePsOutput 解析 `ps -axo pid=,command=` 输出', () => {
  const list = parsePsOutput(
    '  1 /usr/bin/init\n51789 /Users/x/nps-manager/bin/npc -config=/tmp/dsh-control-npc.conf\nnot a pid\n'
  )
  assert.equal(list.length, 2)
  assert.deepEqual(list[0], { pid: 1, command: '/usr/bin/init' })
  assert.deepEqual(list[1], { pid: 51789, command: '/Users/x/nps-manager/bin/npc -config=/tmp/dsh-control-npc.conf' })
})

test('isLegacyNpcCommand 只认 DSH npc，排除本插件 npc 与 grep 等无关命令', () => {
  assert.equal(isLegacyNpcCommand('/Users/x/nps-manager/bin/npc -config=/var/folders/dsh-control-npc.conf -log=stdout'), true)
  assert.equal(isLegacyNpcCommand('/opt/npc -config=/tmp/dsh-control-npc.conf'), true)
  assert.equal(isLegacyNpcCommand('/Users/x/nps-manager/bin/npc -config=/tmp/other.conf'), true)
  assert.equal(isLegacyNpcCommand('/var/folders/.../orca-nps-abc/npc -config=/var/folders/.../orca-nps-abc/npc.conf'), false)
  assert.equal(isLegacyNpcCommand('grep nps-manager/bin/npc'), false)
  assert.equal(isLegacyNpcCommand('/bin/sh -c echo nps-manager/bin/npc'), false)
  assert.equal(isLegacyNpcCommand('/usr/bin/npc -config=/tmp/orca-nps-x/npc.conf'), false)
  assert.equal(isLegacyNpcCommand(''), false)
})

test('findLegacyNpcPids 匹配、去重并排除指定 pid', () => {
  const processes = [
    { pid: 1, command: '/usr/bin/init' },
    { pid: 42, command: '/x/nps-manager/bin/npc -config=/tmp/dsh-control-npc.conf' },
    { pid: 43, command: '/x/nps-manager/bin/npc -config=/tmp/dsh-control-npc.conf' },
    { pid: 99, command: '/tmp/orca-nps-zz/npc' }
  ]
  assert.deepEqual(findLegacyNpcPids(processes, [43]), [42])
  assert.deepEqual(findLegacyNpcPids(processes, []), [42, 43])
})

test('stopLegacyProcesses：SIGTERM 成功退出时不发 SIGKILL；顽固进程升级 SIGKILL', async () => {
  const alive = new Set([10, 20])
  const signals: Array<{ pid: number; signal: string }> = []
  const result = await stopLegacyProcesses([10, 20], {
    signalProcess: (pid, signal) => {
      signals.push({ pid, signal: String(signal) })
      if (pid === 10 || signal === 'SIGKILL') alive.delete(pid)
    },
    isProcessAlive: (pid) => alive.has(pid),
    sleep: async () => {},
    timeoutMs: 0,
    pollMs: 1
  })
  assert.deepEqual(result.stopped, [10, 20])
  assert.deepEqual(result.remaining, [])
  assert.deepEqual(signals, [
    { pid: 10, signal: 'SIGTERM' },
    { pid: 20, signal: 'SIGTERM' },
    { pid: 20, signal: 'SIGKILL' }
  ])
})

test('stopLegacyProcesses：已不存在 / 无权限未退出的进程如实上报 remaining', async () => {
  const signals: string[] = []
  const result = await stopLegacyProcesses([30, 40], {
    signalProcess: (pid, signal) => {
      signals.push(`${pid}:${signal}`)
      if (pid === 30) throw new Error('ESRCH')
    },
    isProcessAlive: (pid) => pid === 40,
    sleep: async () => {},
    timeoutMs: 0,
    pollMs: 1
  })
  assert.deepEqual(result.stopped, [40])
  assert.deepEqual(result.remaining, [40])
  assert.deepEqual(signals, ['30:SIGTERM', '40:SIGTERM', '40:SIGKILL'])
})
