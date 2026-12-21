// ModelScope 客户端单测：用假 HttpFn 验证端点/信封/错误文案/密文 upsert，不打真实网络。
import { assert, test } from 'orca/testing'

const ok: (value: unknown, message?: string) => asserts value = (value, message) => assert.ok(value, message ?? 'assertion failed')


import {
  ModelScopeError,
  call,
  createStudio,
  deploy,
  describeHardware,
  getLogs,
  listSecretKeys,
  listStudios,
  normalizeStudio,
  publicUrl,
  setSecret,
  statusLabel,
  whoami,
  type HttpFn,
  type HttpRequest,
  type HttpResponse
} from './modelscope'

/** 记录请求、按 (method path) 回放预置响应的假 HTTP。 */
function fakeHttp(routes: Record<string, HttpResponse | ((request: HttpRequest) => HttpResponse)>): { http: HttpFn; calls: HttpRequest[] } {
  const calls: HttpRequest[] = []
  const http: HttpFn = async (request) => {
    calls.push(request)
    const key = `${request.method} ${request.path}`
    const route = routes[key]
    if (!route) return { status: 404, body: { success: false, code: 'NotFound', message: `no route ${key}` } }
    return typeof route === 'function' ? route(request) : route
  }
  return { http, calls }
}

const replied = (data: unknown): HttpResponse => ({ status: 200, body: { success: true, data, request_id: 'r1' } })

test('whoami 解出 owner；缺 username 报错而不是猜', async () => {
  const { http, calls } = fakeHttp({ 'GET /users/me': replied({ username: 'alice', nickname: 'Alice' }) })
  const me = await whoami(http, 'tok')
  assert.equal(me.username, 'alice')
  assert.equal(calls[0].path, '/users/me')
  assert.equal(calls[0].token, 'tok')

  const empty = fakeHttp({ 'GET /users/me': replied({}) })
  await assert.rejects(whoami(empty.http, 'tok'), /无法从访问令牌解析出用户名/)
})

test('401 / InvalidAuthentication 给出可读文案，且消息里不含令牌', async () => {
  const { http } = fakeHttp({
    'GET /studios': { status: 401, body: { success: false, code: 'InvalidAuthentication', message: 'invalid token abcSECRET123' } }
  })
  try {
    await call(http, { method: 'GET', path: '/studios', token: 'abcSECRET123' })
    assert.fail("should throw")
  } catch (caught) {
    const error = caught as ModelScopeError
    ok(error instanceof ModelScopeError)
    assert.equal(error.status, 401)
    assert.match(error.message, /拒绝了这个访问令牌/)
    ok(!error.message.includes('abcSECRET123'), 'token must be redacted')
  }
})

test('非 JSON 响应转成明确错误', async () => {
  const { http } = fakeHttp({ 'GET /studios': { status: 502, body: '<html>bad gateway</html>' } })
  await assert.rejects(call(http, { method: 'GET', path: '/studios', token: 't' }) as Promise<unknown>, /非 JSON 响应/)
})

test('listStudios 按 owner 过滤并归一 runtime 字段', async () => {
  const { http, calls } = fakeHttp({
    'GET /studios': replied({
      studios: [
        { id: 'alice/a', owner: 'alice', repo_name: 'a', display_name: 'A', visibility: 'protected', sdk_type: 'docker', host: 'a.modelscope.site' },
        { id: 'alice/b', owner: 'alice', repo_name: 'b' }
      ],
      total_count: 2
    })
  })
  const rows = await listStudios(http, 'tok', 'alice')
  assert.equal(rows.length, 2)
  assert.equal(rows[0].host, 'a.modelscope.site')
  assert.equal(calls[0].query?.owner, 'alice')

  const detail = normalizeStudio({ owner: 'a', repo_name: 'r', runtime: { status: 'Sleeping', error_message: '' } })
  assert.equal(detail.status, 'Sleeping')
  assert.equal(statusLabel(detail.status), '休眠中')
})

test('createStudio 固定 sdk_type=docker，并带上 visibility', async () => {
  const { http, calls } = fakeHttp({ 'POST /studios': replied({ id: 'x' }) })
  await createStudio(http, 'tok', { owner: 'alice', repoName: 'orca-test', visibility: 'protected', hardware: 'platform/2v-cpu-8g-mem' })
  const body = calls[0].body as Record<string, unknown>
  assert.equal(body.sdk_type, 'docker')
  assert.equal(body.visibility, 'protected')
  assert.equal(body.hardware, 'platform/2v-cpu-8g-mem')
  assert.equal(body.owner, 'alice')
})

test('setSecret：不存在走 POST，存在走 PUT（spec 没有 upsert）', async () => {
  const list = (keys: string[]) => replied({ secrets: keys.map((key) => ({ key })) })
  const first = fakeHttp({ 'GET /studios/a/r/secrets': list([]), 'POST /studios/a/r/secrets': replied({}) })
  await setSecret(first.http, 'tok', 'a', 'r', 'ORCA_GATEWAY_TOKEN', 'v')
  assert.deepEqual(first.calls.map((c) => c.method), ['GET', 'POST'])

  const second = fakeHttp({ 'GET /studios/a/r/secrets': list(['ORCA_GATEWAY_TOKEN']), 'PUT /studios/a/r/secrets': replied({}) })
  await setSecret(second.http, 'tok', 'a', 'r', 'ORCA_GATEWAY_TOKEN', 'v2')
  assert.deepEqual(second.calls.map((c) => c.method), ['GET', 'PUT'])
  assert.deepEqual(second.calls[1].body, { key: 'ORCA_GATEWAY_TOKEN', value: 'v2' })
})

test('listSecretKeys 只读 key；deploy/getLogs 走对路径', async () => {
  const { http, calls } = fakeHttp({
    'GET /studios/a/r/secrets': replied({ secrets: [{ key: 'K1' }, { key: 'K2', description: 'd' }] }),
    'POST /studios/a/r/deploy': replied({ status: 'Deploying' }),
    'GET /studios/a/r/logs/run': replied({ logs: ['line1', 2] })
  })
  assert.deepEqual(await listSecretKeys(http, 'tok', 'a', 'r'), ['K1', 'K2'])
  await deploy(http, 'tok', 'a', 'r')
  assert.deepEqual(await getLogs(http, 'tok', 'a', 'r', 'run'), ['line1', '2'])
  assert.equal(calls.some((c) => c.path === '/studios/a/r/deploy'), true)
})

test('describeHardware：免费档从名字解析规格，解析不了不瞎猜', () => {
  const free = describeHardware({ name: 'platform/2v-cpu-8g-mem', resource_type: 'free', supported_sdk_types: ['docker', 'gradio'] })
  assert.equal(free.cpu, 2)
  assert.equal(free.memory, 8)
  assert.equal(free.gpu, 0)
  assert.equal(free.specLabel, '2 vCPU · 8 GB 内存')
  assert.equal(free.supported, true)

  const gpu = describeHardware({ name: 'xgpu-a10-24g', resource_type: 'paid' })
  assert.equal(gpu.free, false)
  assert.equal(gpu.gpu, 1)

  const unknown = describeHardware({ name: 'weird' })
  assert.equal(unknown.specLabel, 'weird')
  assert.equal(unknown.supported, true)
})

test('publicUrl 补 scheme，不重复补', () => {
  assert.equal(publicUrl('a.modelscope.site'), 'https://a.modelscope.site')
  assert.equal(publicUrl('https://a.modelscope.site/'), 'https://a.modelscope.site')
  assert.equal(publicUrl(''), '')
})
