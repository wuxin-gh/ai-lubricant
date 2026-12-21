// 配对链接解析的单测（全离线）：验证 --address 端口与 endpoint 一致性、JSON/人类可读两种形态、
// 以及不落盘/不写日志的口径（解析本身不含持久化）。
import { assert, test } from 'orca/testing'
import {
  endpointFromPairing,
  endpointHost,
  endpointMismatch,
  endpointPort,
  parsePairDevicesOutput,
  parsePairOutput,
  validateWebClientUrl
} from './pair'

test('解析真实 `orca pair --json`：字段包在 { ok, result } 里', () => {
  const raw = JSON.stringify({
    id: '3af4e385',
    ok: true,
    result: {
      available: true,
      scope: 'runtime',
      pairingUrl: 'orca://pair?code=eyJ2IjoyfQ',
      endpoint: 'ws://demo.example.com:17678',
      deviceId: 'eb67b720',
      webClientUrl: 'http://demo.example.com:17678/web-index.html#pairing=orca%3A%2F%2Fpair%3Fcode%3DeyJ2IjoyfQ',
      connectionMode: null,
      qr: null
    },
    _meta: { runtimeId: '9d0b2f8c' }
  })
  const parsed = parsePairOutput(raw)
  assert.equal(parsed.ok, true)
  assert.equal(parsed.pairingUrl, 'orca://pair?code=eyJ2IjoyfQ')
  assert.equal(parsed.endpoint, 'ws://demo.example.com:17678')
  assert.match(parsed.webClientUrl, /web-index\.html#pairing=/)
  assert.equal(endpointPort(parsed.endpoint), 17678)
})

test('解析 `orca pair --json`：pairingUrl / endpoint / webClientUrl', () => {
  const raw = JSON.stringify({
    pairingUrl: 'orca://pair?endpoint=ws://demo.example.com:17678&deviceId=abc',
    endpoint: 'ws://demo.example.com:17678',
    webClientUrl: 'http://demo.example.com:17678/web-index.html#pairing=orca%3A%2F%2Fpair%3F%2Fdevice%3Dabc',
    deviceId: 'abc'
  })
  const parsed = parsePairOutput(raw)
  assert.equal(parsed.ok, true)
  assert.match(parsed.pairingUrl, /^orca:\/\/pair\?/)
  assert.equal(parsed.endpoint, 'ws://demo.example.com:17678')
  assert.match(parsed.webClientUrl, /\/web-index\.html#pairing=/)
})

test('解析配对输出：JSON 数据嵌在 pairing 子对象里', () => {
  const raw = JSON.stringify({
    available: true,
    pairing: {
      pairingUrl: 'orca://pair?endpoint=ws://demo.example.com:17678',
      endpoint: 'ws://demo.example.com:17678',
      webClientUrl: null
    }
  })
  const parsed = parsePairOutput(raw)
  assert.equal(parsed.ok, true)
  assert.equal(parsed.endpoint, 'ws://demo.example.com:17678')
  // webClientUrl 缺失时保持为空（不自行拼造）；由 service 失败关闭
  assert.equal(parsed.webClientUrl, '')
})

test('解析人类可读输出：Pairing URL / Web client URL 兜底', () => {
  const raw = [
    'CLI 2026-01-01',
    'Web client URL: http://demo.example.com:17678/web-index.html#pairing=orca%3A%2F%2Fpair%3Fx',
    'Pairing URL: orca://pair?endpoint=ws://demo.example.com:17678'
  ].join('\n')
  const parsed = parsePairOutput(raw)
  assert.equal(parsed.ok, true)
  assert.equal(parsed.endpoint, 'ws://demo.example.com:17678')
  assert.match(parsed.webClientUrl, /web-index\.html/)
})

test('endpoint 端口校验（防 --address 与实际暴露端口不一致）', () => {
  assert.equal(endpointPort('ws://demo.example.com:17678'), 17678)
  assert.equal(endpointPort('wss://demo.example.com:17678'), 17678)
  assert.equal(endpointPort('ws://demo.example.com:80'), 80)
  assert.equal(endpointPort('garbage'), null)
})

test('endpoint 解析', () => {
  const pairing = 'orca://pair?endpoint=ws://demo.example.com:17678'
  assert.equal(endpointFromPairing(pairing), 'ws://demo.example.com:17678')
  assert.equal(endpointFromPairing('orca://pair'), '')
})

test('endpoint / webClientUrl 必须与隧道 host:port 一致（fail-closed）', () => {
  assert.equal(endpointHost('ws://demo.example.com:17678'), 'demo.example.com')
  assert.equal(endpointMismatch('ws://demo.example.com:17678', 'demo.example.com', 17678), '')
  assert.match(endpointMismatch('ws://demo.example.com:19999', 'demo.example.com', 17678), /端口/)
  assert.match(endpointMismatch('ws://other.example.com:17678', 'demo.example.com', 17678), /主机/)
  assert.match(endpointMismatch('garbage', 'demo.example.com', 17678), /端口/)

  const okWeb = 'http://demo.example.com:17678/web-index.html#pairing=orca%3A%2F%2Fpair%3Fcode%3Dabc'
  assert.equal(validateWebClientUrl(okWeb, 'demo.example.com', 17678), '')
  assert.match(validateWebClientUrl('', 'demo.example.com', 17678), /缺少网页链接/)
  assert.match(validateWebClientUrl('http://demo.example.com:19999/web-index.html#pairing=orca%3A%2F%2Fpair%3Fcode%3Dabc', 'demo.example.com', 17678), /端口/)
  assert.match(validateWebClientUrl('http://other.example.com:17678/web-index.html#pairing=orca%3A%2F%2Fpair%3Fcode%3Dabc', 'demo.example.com', 17678), /主机/)
  assert.match(validateWebClientUrl('http://demo.example.com:17678/other.html#pairing=orca%3A%2F%2Fpair%3Fcode%3Dabc', 'demo.example.com', 17678), /路径/)
  assert.match(validateWebClientUrl('http://demo.example.com:17678/web-index.html', 'demo.example.com', 17678), /pairing/)
  assert.match(validateWebClientUrl('http://demo.example.com:17678/web-index.html#pairing=not-a-pair-url', 'demo.example.com', 17678), /配对链接/)
})

test('解析 orca pair devices --json：只取元数据，ok:false 视为失败', () => {
  const raw = JSON.stringify({
    ok: true,
    result: {
      devices: [
        { deviceId: 'dev-1', name: 'Runtime 1', scope: 'runtime', pairedAt: 100, lastSeenAt: 200 },
        { deviceId: 'dev-2', name: '', scope: 'mobile', pairedAt: null, lastSeenAt: null }
      ]
    }
  })
  const parsed = parsePairDevicesOutput(raw)
  assert.equal(parsed.ok, true)
  assert.equal(parsed.devices.length, 2)
  assert.equal(parsed.devices[0].deviceId, 'dev-1')
  assert.equal(parsed.devices[0].scope, 'runtime')
  assert.equal(parsed.devices[1].name, '未命名设备')
  assert.equal(parsed.devices[1].pairedAt, null)

  const failed = parsePairDevicesOutput(JSON.stringify({ ok: false, result: { devices: [{ deviceId: 'x' }] } }))
  assert.equal(failed.ok, false)
  assert.equal(parsePairDevicesOutput('not json').ok, false)
})

test('没有配对链接时解析失败（明确告知，不伪造）', () => {
  assert.equal(parsePairOutput('some unrelated output').ok, false)
  assert.equal(parsePairOutput('{}').ok, false)
})
