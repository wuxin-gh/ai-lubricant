// 工件渲染单测：占位符全部替换、模板差异、shell 语法可解析、仓库里零密钥。
import { assert, test } from 'orca/testing'

const ok: (value: unknown, message?: string) => asserts value = (value, message) => assert.ok(value, message ?? 'assertion failed')


import { spawnSync } from 'node:child_process'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import {
  DEFAULT_ORCA_RUNTIME_URL,
  DEFAULT_TTYD_URL,
  TEMPLATES,
  TTYD_PASSWORD_ENV,
  TOKEN_ENV,
  newRepoName,
  newToken,
  plainVariables,
  renderArtifacts
} from './templates'

const SECRET_ENV_NAMES = [TOKEN_ENV, TTYD_PASSWORD_ENV]

test('两种模板都渲染出完整文件，且没有残留占位符', () => {
  for (const template of TEMPLATES) {
    const files = renderArtifacts(template.id)
    assert.deepEqual(Object.keys(files).sort(), ['Dockerfile', 'README.md', 'entrypoint.sh', 'gateway.js', 'orcad-launch.sh'])
    for (const [path, content] of Object.entries(files)) {
      ok(!content.includes('@@'), `${template.id}/${path} has unresolved placeholder`)
      ok(content.length > 50, `${template.id}/${path} looks empty`)
    }
    ok(files.Dockerfile.includes(`ENV ORCA_STUDIO_TEMPLATE=${template.id}`))
    ok(files.Dockerfile.includes('EXPOSE 7860'))
    ok(files.Dockerfile.includes('CMD ["/opt/orca-studio/entrypoint.sh"]'))
    ok(files['entrypoint.sh'].includes('0.0.0.0:7860') || files['entrypoint.sh'].includes('gateway.js'))
    ok(files['gateway.js'].includes('ORCA_GATEWAY_TOKEN'))
  }
})

test('Dockerfile 带默认发行包地址；设置可覆盖', () => {
  const files = renderArtifacts('orca')
  ok(files.Dockerfile.includes(DEFAULT_ORCA_RUNTIME_URL))
  ok(files.Dockerfile.includes(DEFAULT_TTYD_URL))
  ok(files.Dockerfile.includes('sha256sum -c -'))

  const custom = renderArtifacts('orca', {
    orcaRuntimeUrl: 'https://mirror.example.com/orca-server.tar.gz',
    orcaRuntimeSha256: 'deadbeef',
    ttydUrl: 'https://mirror.example.com/ttyd'
  })
  ok(custom.Dockerfile.includes('https://mirror.example.com/orca-server.tar.gz'))
  ok(custom.Dockerfile.includes('deadbeef'))
  ok(custom.Dockerfile.includes('https://mirror.example.com/ttyd'))
})

test('网关源码是同一份：渲染结果 = src/gateway.js', async () => {
  const { readFileSync } = await import('node:fs')
  const { fileURLToPath } = await import('node:url')
  const source = readFileSync(fileURLToPath(new URL('./gateway.js', import.meta.url)), 'utf8')
  assert.equal(renderArtifacts('orca')['gateway.js'], source)
})

test('仓库文件里没有硬编码密钥；密钥名只以环境变量形式出现', () => {
  for (const template of TEMPLATES) {
    const files = renderArtifacts(template.id)
    const all = Object.values(files).join('\n')
    for (const name of SECRET_ENV_NAMES) {
      ok(all.includes(name), `${name} should be referenced`)
    }
    // 令牌值的形态：64 位十六进制字面量、或明显口令。渲染结果里不该有。
    ok(!/[0-9a-f]{64}/.test(all), 'rendered artifacts must not contain a literal token')
    ok(!/token=[0-9a-f]{16,}/.test(all))
  }
})

test('shell 脚本通过 bash -n 语法检查', () => {
  const dir = mkdtempSync(join(tmpdir(), 'orca-template-test-'))
  try {
    for (const template of TEMPLATES) {
      const files = renderArtifacts(template.id)
      for (const name of ['entrypoint.sh', 'orcad-launch.sh']) {
        const path = join(dir, `${template.id}-${name}`)
        writeFileSync(path, files[name])
        const result = spawnSync('bash', ['-n', path], { encoding: 'utf8' })
        assert.equal(result.status, 0, `${template.id}/${name}: ${result.stderr}`)
      }
    }
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test('orcad 启动脚本：只绑 127.0.0.1、数据目录在持久卷、显式放行公网来源（门在网关）', () => {
  const script = renderArtifacts('orca')['orcad-launch.sh']
  // 只看命令（去掉注释行）：注释里会解释为什么不用 --allow-public。
  const commands = script
    .split('\n')
    .filter((line) => !line.trim().startsWith('#'))
    .join('\n')
  ok(commands.includes('--bind 127.0.0.1'))
  // 持久卷路径由 Dockerfile 的 ORCA_USER_DATA_PATH 默认值给出，脚本兜底读环境变量。
  ok(renderArtifacts('orca').Dockerfile.includes('ORCA_USER_DATA_PATH=/mnt/workspace/orca-data'))
  ok(script.includes('ORCA_USER_DATA_PATH'))
  ok(commands.includes('--pairing-address'))
  // 只绑 127.0.0.1：即使给了 --allow-public，外部也无法直连 orcad（唯一入口是 7860 网关）。
  ok(commands.includes('--allow-public'))
  ok(!script.includes('0.0.0.0'), 'orcad must never listen on all interfaces')
})

test('orcad 启动脚本：不传 serve 子命令、用自带的 Node 运行时、数据目录 0700', () => {
  const script = renderArtifacts('orca')['orcad-launch.sh']
  const commands = script
    .split('\n')
    .filter((line) => !line.trim().startsWith('#'))
    .join('\n')
  // 真机踩过：orcad-server.js 不接受 serve 子命令（serve 属于 orca CLI），必须直接以 orcad-server.js 为入口。
  ok(commands.includes('orcad-server.js'))
  ok(!/\bset --\s+serve\b/.test(commands), 'orcad-server.js must not be given a serve subcommand')
  // orcad-server.js 拒绝系统 node，必须用它自带的 runtimes/node-<sha>/bin/node。
  ok(script.includes('.runtime-node'), 'launch script must resolve the bundled node via .runtime-node')
  ok(script.includes('/runtimes/node-'), 'launch script must exec the bundled node runtime')
  ok(!/exec node "\$ORCA_ROOT/.test(script), 'must not exec system node')
  // 数据根目录要 0700，否则 orcad 拒绝启动（他人可访问）。
  ok(script.includes('chmod 700'))
})

test('entrypoint：按模板起不同上游，7860 只给网关', () => {
  const script = renderArtifacts('orca')['entrypoint.sh']
  ok(script.includes('127.0.0.1:6768'))
  ok(script.includes('127.0.0.1:7681'))
  ok(script.includes('ttyd'))
  ok(script.includes('orcad-launch.sh'))
  ok(script.includes('ORCA_GATEWAY_TOKEN'))
  ok(script.includes('/mnt/workspace'))
})

test('both：entrypoint 同时起 ttyd 与 orcad，orcad 配对地址带 /orca 子路径', () => {
  const entrypoint = renderArtifacts('both')['entrypoint.sh']
  // both 分支要同时拉起两个上游，且给 orcad 设带子路径的配对地址。
  ok(entrypoint.includes('start_orca') && entrypoint.includes('start_ttyd'))
  ok(entrypoint.includes('ORCA_PAIRING_ADDRESS="https://${PAIRING_HOST}/orca"'))
  // ORCA_PUBLIC_HOST 实际由 API 返回带 https://，不可拼成 https://https://。
  ok(entrypoint.includes('PAIRING_HOST="${ORCA_PUBLIC_HOST#https://}"'))
  ok(entrypoint.includes('ORCA_GATEWAY_TTYD_UPSTREAM'))
  ok(entrypoint.includes('ORCA_GATEWAY_ORCA_UPSTREAM'))
  // 两个上游分别写各自的心跳文件。
  ok(entrypoint.includes('orca-gateway-orca.alive'))
  ok(entrypoint.includes('orca-gateway-ttyd.alive'))

  const launch = renderArtifacts('both')['orcad-launch.sh']
  // 优先读 ORCA_PAIRING_ADDRESS，回退 ORCA_PUBLIC_HOST；orcad 只绑 127.0.0.1。
  ok(launch.includes('ORCA_PAIRING_ADDRESS'))
  ok(launch.includes('--pairing-address'))

  // both 的 Dockerfile 也要下载 orca 发行包与 ttyd 二进制（两个 ADD/RUN 都在）。
  const dockerfile = renderArtifacts('both').Dockerfile
  ok(dockerfile.includes('ENV ORCA_STUDIO_TEMPLATE=both'))
  ok(dockerfile.includes('orca-server-linux') || dockerfile.includes('ORCA_RUNTIME_URL'))
  ok(dockerfile.includes('TTYD_URL'))
})

test('三种模板都渲染；both 出现在模板表里且排成推荐', () => {
  assert.equal(TEMPLATES.length, 3)
  assert.deepEqual(TEMPLATES.map((t) => t.id), ['orca', 'ttyd', 'both'])
  ok(TEMPLATES.find((t) => t.id === 'both')?.name.includes('推荐'))
})

test('newToken 足够长且每次不同；newRepoName 合规', () => {
  const a = newToken(32)
  const b = newToken(32)
  assert.equal(a.length, 64)
  assert.match(a, /^[0-9a-f]{64}$/)
  assert.notEqual(a, b)
  assert.equal(newRepoName('orca', 'AbC123'), 'orca-orca-abc123')
  assert.equal(newRepoName('ttyd', '!!'), 'orca-ttyd-test')
  assert.match(newRepoName('orca', 'zz'), /^[a-z0-9-]+$/)
})

test('plainVariables 不含秘密', () => {
  const vars = plainVariables('1.4.312')
  assert.equal(vars.ORCA_SERVER_VERSION, '1.4.312')
  for (const name of SECRET_ENV_NAMES) ok(!(name in vars))
})
