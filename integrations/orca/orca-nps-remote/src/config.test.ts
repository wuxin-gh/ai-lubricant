// 配置校验 / ini 生成 / 脱敏 的单测（全离线）。
import { assert, test } from 'orca/testing'
import {
  buildNpcConfig,
  bridgeAddress,
  isHostname,
  isIPv4,
  isIPv6,
  normalizeDomain,
  parsePort,
  redact,
  remoteAddress,
  sanitizeSectionName,
  validateVkey
} from './config'

test('域名归一：去 scheme/路径/端口，接受域名与 IP', () => {
  assert.deepEqual(normalizeDomain('demo.example.com'), { ok: true, host: 'demo.example.com' })
  assert.deepEqual(normalizeDomain('  https://demo.example.com/path  '), { ok: true, host: 'demo.example.com' })
  assert.deepEqual(normalizeDomain('demo.example.com:8024'), { ok: true, host: 'demo.example.com' })
  assert.deepEqual(normalizeDomain('127.0.0.1'), { ok: true, host: '127.0.0.1' })
  assert.deepEqual(normalizeDomain('[::1]:8024'), { ok: true, host: '[::1]' })
  assert.deepEqual(normalizeDomain('localhost'), { ok: true, host: 'localhost' })
})

test('域名拒绝 ini 注入 / 非法字符', () => {
  for (const bad of ['', '   ', 'evil]\n[vkey=x', 'a b.com', 'demo.com;rm -rf', 'demo.com=1', '[not-ipv6]']) {
    const result = normalizeDomain(bad)
    assert.equal(result.ok, false, `should reject: ${JSON.stringify(bad)}`)
  }
})

test('host / ipv6 判别', () => {
  assert.ok(isIPv4('192.168.1.1'))
  assert.equal(isIPv4('999.1.1.1'), false)
  assert.ok(isHostname('a-b.example.com'))
  assert.ok(isHostname('localhost'))
  assert.equal(isHostname('-bad.example.com'), false)
  assert.ok(isIPv6('::1'))
  assert.ok(isIPv6('[2001:db8::1]'))
  assert.equal(isIPv6('not:an:ip:address:::zz'), false)
})

test('端口只接受 1..65535 整数', () => {
  assert.equal(parsePort(8024), 8024)
  assert.equal(parsePort('17678'), 17678)
  for (const bad of [0, -1, 65536, 1.5, '12a', '', null, undefined]) {
    assert.equal(parsePort(bad), null, `should reject: ${String(bad)}`)
  }
})

test('vkey 拒绝空白/换行/ini 注入字符', () => {
  assert.equal(validateVkey('abc123').ok, true)
  for (const bad of ['', '   ', 'a b', 'a\nb', 'a\rb', 'a;b', 'a]b', 'a=b', 'a"b', 'a\\b']) {
    assert.equal(validateVkey(bad).ok, false, `should reject: ${JSON.stringify(bad)}`)
  }
})

test('section 名白名单化且不重复', () => {
  assert.equal(sanitizeSectionName('my tunnel!!', 10001), 'mytunnel')
  assert.equal(sanitizeSectionName('nice-id_1', 10001), 'nice-id_1')
  assert.equal(sanitizeSectionName('', 10001), 'tunnel_10001')
  assert.equal(sanitizeSectionName('[]', 10001), 'tunnel_10001')
})

test('生成 npc 配置：单 common + 多条 TCP 隧道，vkey 在文件里', () => {
  const result = buildNpcConfig({
    domain: 'demo.example.com',
    bridgePort: 8024,
    vkey: 'SECRETVKEY',
    tunnels: [
      { id: 'a', localHost: '127.0.0.1', localPort: 6768, serverPort: 17678 },
      { id: 'b', localHost: '127.0.0.1', localPort: 3444, serverPort: 18001 }
    ]
  })
  assert.equal(result.ok, true)
  assert.match(result.content, /\[common\]/)
  assert.match(result.content, /server_addr=demo\.example\.com:8024/)
  assert.match(result.content, /vkey=SECRETVKEY/)
  assert.match(result.content, /auto_reconnection=true/)
  assert.match(result.content, /\[a\]\nmode=tcp\ntarget_addr=127\.0\.0\.1:6768\nserver_port=17678/)
  assert.match(result.content, /\[b\]\nmode=tcp\ntarget_addr=127\.0\.0\.1:3444\nserver_port=18001/)
  // 单进程多条隧道：section 数 = 隧道数 + common
  assert.equal((result.content.match(/^\[/gm) ?? []).length, 3)
})

test('生成 npc 配置：服务端端口冲突被拦截', () => {
  const result = buildNpcConfig({
    domain: 'demo.example.com',
    bridgePort: 8024,
    vkey: 'SECRETVKEY',
    tunnels: [
      { id: 'a', localHost: '127.0.0.1', localPort: 6768, serverPort: 17678 },
      { id: 'b', localHost: '127.0.0.1', localPort: 3444, serverPort: 17678 }
    ]
  })
  assert.equal(result.ok, false)
  assert.match(result.message, /冲突/)
  assert.equal(result.content, '')
})

test('生成 npc 配置：任何非法字段都直接拒绝（不产出半截 ini）', () => {
  const base = { domain: 'demo.example.com', bridgePort: 8024, vkey: 'SECRETVKEY' }
  const tunnel = { id: 'a', localHost: '127.0.0.1', localPort: 6768, serverPort: 17678 }
  assert.equal(buildNpcConfig({ ...base, tunnels: [] }).ok, false)
  assert.equal(buildNpcConfig({ ...base, vkey: 'x\ny', tunnels: [tunnel] }).ok, false)
  assert.equal(buildNpcConfig({ ...base, domain: 'a]\n[b', tunnels: [tunnel] }).ok, false)
  assert.equal(buildNpcConfig({ ...base, tunnels: [{ ...tunnel, localPort: 0 }] }).ok, false)
  assert.equal(buildNpcConfig({ ...base, tunnels: [{ ...tunnel, serverPort: 70000 }] }).ok, false)
  assert.equal(buildNpcConfig({ ...base, tunnels: [{ ...tunnel, localHost: 'bad host' }] }).ok, false)
})

test('公网地址在 IPv6 上加方括号', () => {
  assert.equal(remoteAddress('demo.example.com', 17678), 'demo.example.com:17678')
  assert.equal(remoteAddress('2001:db8::1', 17678), '[2001:db8::1]:17678')
  assert.equal(bridgeAddress('demo.example.com', 8024), 'demo.example.com:8024')
})

test('redact 抹掉 vkey（含 JSON 转义形态）', () => {
  const vkey = 'SUPERSECRET'
  assert.equal(redact(`vkey=${vkey} 连接失败`, vkey), 'vkey=*** 连接失败')
  assert.equal(redact(`"${vkey}"`, vkey), '"***"')
  assert.equal(redact('nothing here', vkey), 'nothing here')
  assert.equal(redact(`a${vkey}b`, ''), `a${vkey}b`)
})
