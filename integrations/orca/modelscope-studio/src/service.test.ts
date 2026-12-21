// 业务流单测（全离线）：假 ModelScope + 假 git + 内存账本，跑通
// 「保存令牌 → 新建并部署（create → push → 写密文 → deploy → 轮询 Running → 访问信息）」，
// 以及轮换令牌、自动唤醒只碰托管创空间等关键口径。
import { assert, test } from 'orca/testing'

const ok: (value: unknown, message?: string) => asserts value = (value, message) => assert.ok(value, message ?? 'assertion failed')


import type { HttpFn, HttpRequest, HttpResponse } from './modelscope'
import { statusCategory } from './modelscope'
import type { GitRunner } from './gitpush'
import {
  MS_TOKEN_SECRET,
  StudioService,
  accessUrl,
  findPairingCode,
  pairingHint,
  studioKey,
  type AccountRecord,
  type LogBook,
  type SecretStore,
  type StudioBook,
  type StudioDeps
} from './service'
import { TOKEN_ENV, TTYD_PASSWORD_ENV } from './templates'

const MS_TOKEN = 'ms-access-token-123'

/** 假 ModelScope：按路径维护状态（status 序列控制轮询），记录每次调用。 */
function fakeModelScope(options: { statuses?: string[]; host?: string; runLogs?: string[] } = {}) {
  const calls: HttpRequest[] = []
  const secrets = new Map<string, string>()
  const variables = new Map<string, string>()
  const statuses = [...(options.statuses ?? ['Running'])]
  let status = 'Initialized'
  const studios = new Map<string, Record<string, unknown>>()
  const http: HttpFn = async (request): Promise<HttpResponse> => {
    calls.push(request)
    const ok = (data: unknown): HttpResponse => ({ status: 200, body: { success: true, data, request_id: 'r' } })
    const { method, path } = request
    if (path === '/users/me') return ok({ username: 'alice', nickname: 'Alice' })
    if (path === '/studios' && method === 'GET') {
      return ok({ studios: [...studios.values()], total_count: studios.size })
    }
    if (path === '/studios' && method === 'POST') {
      const body = request.body as Record<string, string>
      const key = `${body.owner}/${body.repo_name}`
      studios.set(key, {
        id: key,
        owner: body.owner,
        repo_name: body.repo_name,
        display_name: body.display_name,
        visibility: body.visibility,
        sdk_type: body.sdk_type,
        host: options.host ?? 'orca-test.modelscope.site'
      })
      return ok({ id: key })
    }
    const match = /^\/studios\/alice\/([^/]+)(\/.*)?$/.exec(path)
    if (match) {
      const [, repo, rest = ''] = match
      const key = `alice/${repo}`
      const studio = studios.get(key)
      if (!studio) return { status: 404, body: { success: false, code: 'NotFound', message: 'StudioNotFound' } }
      if (rest === '' && method === 'GET') {
        // 轮询推进：每次读详情取下一个状态，没排队的保持当前值。
        if (statuses.length) status = statuses.shift() ?? status
        return ok({ ...studio, runtime: { status } })
      }
      if (rest === '/deploy') {
        status = statuses.length ? statuses.shift() ?? 'Running' : 'Running'
        return ok({ status })
      }
      if (rest === '/secrets') {
        if (method === 'GET') return ok({ secrets: [...secrets.keys()].map((k) => ({ key: k })) })
        const body = request.body as Record<string, string>
        if (method === 'POST' && secrets.has(body.key)) {
          return { status: 400, body: { success: false, code: 'Conflict', message: 'exists' } }
        }
        if (method === 'PUT' && !secrets.has(body.key)) {
          return { status: 404, body: { success: false, code: 'NotFound', message: 'missing' } }
        }
        secrets.set(body.key, body.value)
        return ok({})
      }
      if (rest === '/variables') {
        if (method === 'GET') return ok({ variables: [...variables.entries()].map(([key, value]) => ({ key, value })) })
        const body = request.body as Record<string, string>
        variables.set(body.key, body.value)
        return ok({})
      }
      if (/^\/logs\/(build|run)$/.test(rest)) {
        const logType = /\/logs\/(build|run)$/.exec(rest)?.[1]
        if (logType === 'run' && options.runLogs) return ok({ logs: options.runLogs })
        return ok({ logs: ['[gateway] listening on 0.0.0.0:7860'] })
      }
    }
    return { status: 404, body: { success: false, code: 'NotFound', message: path } }
  }
  const setStatus = (next: string) => {
    status = next
  }
  return { http, calls, secrets, variables, studios, setStatus }
}

function memoryDeps(modelScope: ReturnType<typeof fakeModelScope>, overrides: Partial<StudioDeps> = {}) {
  let msToken = ''
  const store = new Map<string, string>()
  const pluginSecrets: SecretStore = {
    get: async (key) => store.get(key) ?? null,
    set: async (key, value) => void store.set(key, value),
    delete: async (key) => void store.delete(key)
  }
  let account: AccountRecord | null = null
  let book: StudioBook = {}
  let logs: LogBook = {}
  const pushed: Array<{ owner: string; repo: string; files: Record<string, string> }> = []
  const push: GitRunner = async (args) => {
    const remote = args.find((arg, index) => args[index - 1] === 'origin' && arg.startsWith('https://'))
    if (remote) {
      const [, owner, repo] = /studios\/([^/]+)\/([^/]+)\.git$/.exec(remote) ?? []
      void owner
      void repo
    }
    return { code: args.includes('--cached') ? 1 : 0, stdout: '', stderr: '' }
  }
  let clock = 1_700_000_000_000
  const deps: StudioDeps = {
    http: modelScope.http,
    getMsToken: async () => msToken,
    setMsToken: async (token) => {
      msToken = token
    },
    secrets: {
      get: async (key) => {
        assert.equal(key, MS_TOKEN_SECRET)
        return store.get(key) ?? null
      },
      set: async (key, value) => void store.set(key, value),
      delete: async (key) => void store.delete(key)
    },
    readAccount: async () => account,
    writeAccount: async (record) => {
      account = record
    },
    readBook: async () => book,
    writeBook: async (next) => {
      book = next
    },
    readLogs: async () => logs,
    writeLogs: async (next) => {
      logs = next
    },
    getSettings: async () => ({
      refreshIntervalSec: 60,
      autoWake: true,
      wakeCooldownSec: 600,
      allowPublic: false,
      defaultTemplate: 'orca',
      defaultVisibility: 'protected',
      orcaRuntimeUrl: '',
      orcaRuntimeVersion: '',
      orcaRuntimeSha256: '',
      ttydUrl: ''
    }),
    renderOptions: async () => ({}),
    allowPublic: async () => false,
    push,
    now: () => (clock += 1000),
    randomSuffix: () => 'abcd1234',
    pollIntervalMs: 1,
    pollTimeoutMs: 5000,
    ...overrides
  }
  void pluginSecrets
  return { deps, pushed, getBook: () => book, getMsToken: () => msToken }
}

test('新建并一键部署：create → push → 密文 → deploy → 轮询到 Running → 访问信息', async () => {
  const modelScope = fakeModelScope({ statuses: ['Deploying', 'Building', 'Running'] })
  const env = memoryDeps(modelScope)
  const service = new StudioService(env.deps)

  const saved = await service.saveToken(MS_TOKEN)
  assert.equal(saved.ok, true)
  assert.equal(saved.owner, 'alice')

  const created = await service.createAndDeploy({ template: 'orca' })
  assert.equal(created.ok, true, created.message)
  assert.equal(created.owner, 'alice')
  assert.equal(created.name, 'orca-orca-abcd1234')

  // 顺序：create → 密文先写 → deploy；git push 夹在中间（由 pushFiles 内部执行）。
  // 每读一次详情，假 ModelScope 就按 statuses 推进一格（更贴近真实轮询）。
  const writes = modelScope.calls.filter((c) => c.path === '/studios' && c.method === 'POST')
  assert.equal(writes.length, 1)
  assert.equal((writes[0].body as Record<string, string>).visibility, 'protected')
  assert.equal((writes[0].body as Record<string, string>).sdk_type, 'docker')

  // 网关令牌只进密文，不进明文变量；且插件账本留了底（密文不能回读）。
  const token = modelScope.secrets.get(TOKEN_ENV)
  ok(token && token.length >= 32)
  ok(![...modelScope.variables.values()].includes(token!))
  assert.equal(modelScope.variables.get('ORCA_PUBLIC_HOST'), 'orca-test.modelscope.site')
  assert.equal(env.getBook()[studioKey('alice', 'orca-orca-abcd1234')].gatewayToken, token)

  // 触发部署后立刻返回；「等 Running」在后台走（waitForDeployed），期间会多次读详情。
  const settled = await service.waitForDeployed('alice', 'orca-orca-abcd1234', MS_TOKEN)
  assert.equal(settled.status, 'Running')
  const detailCalls = modelScope.calls.filter((c) => c.path === '/studios/alice/orca-orca-abcd1234' && c.method === 'GET')
  ok(detailCalls.length >= 2, `expected polling, got ${detailCalls.length}`)

  const access = await service.access({ owner: 'alice', name: 'orca-orca-abcd1234' })
  assert.equal(access.ok, true)
  assert.equal(access.token, token)
  assert.equal(access.url, `https://orca-test.modelscope.site/?token=${encodeURIComponent(token!)}`)
  assert.equal(access.baseUrl, 'https://orca-test.modelscope.site')
  assert.equal(access.template, 'orca')
  assert.match(access.pairingHint, /运行日志/)
  assert.match(access.pairingHint, /orca:\/\/pair/)
})

test('ttyd 模板：额外写 ttyd 密码密文，访问信息带模板标记', async () => {
  const modelScope = fakeModelScope({ statuses: ['Running'] })
  const env = memoryDeps(modelScope)
  const service = new StudioService(env.deps)
  await service.saveToken(MS_TOKEN)
  const created = await service.createAndDeploy({ template: 'ttyd', repoName: 'orca-ttyd-demo' })
  assert.equal(created.ok, true, created.message)
  ok(modelScope.secrets.get(TOKEN_ENV))
  const ttydPassword = modelScope.secrets.get(TTYD_PASSWORD_ENV)
  ok(ttydPassword && ttydPassword.length >= 24)
  assert.equal(env.getBook()[studioKey('alice', 'orca-ttyd-demo')].ttydPassword, ttydPassword)
  const access = await service.access({ owner: 'alice', name: 'orca-ttyd-demo' })
  assert.equal(access.template, 'ttyd')
  assert.equal(access.pairingCode, null)
  assert.equal(access.ttydPassword, ttydPassword)
})

test('构建失败：后台等待如实返回 BuildFailed，账本记下原因', async () => {
  const modelScope = fakeModelScope({ statuses: ['Building', 'BuildFailed'] })
  const env = memoryDeps(modelScope)
  const service = new StudioService(env.deps)
  await service.saveToken(MS_TOKEN)
  const created = await service.createAndDeploy({ template: 'orca', repoName: 'orca-orca-bad' })
  ok(created.ok, created.message)
  const settled = await service.waitForDeployed('alice', 'orca-orca-bad', MS_TOKEN)
  assert.equal(settled.status, 'BuildFailed')
  assert.match(env.getBook()[studioKey('alice', 'orca-orca-bad')].note, /构建失败/)
})

test('轮换令牌：生成新值、PUT 覆盖、重新 deploy', async () => {
  const modelScope = fakeModelScope({ statuses: ['Running'] })
  const env = memoryDeps(modelScope)
  const service = new StudioService(env.deps)
  await service.saveToken(MS_TOKEN)
  await service.createAndDeploy({ template: 'orca', repoName: 'orca-orca-rot' })
  const before = modelScope.secrets.get(TOKEN_ENV)!
  const rotated = await service.rotateToken({ owner: 'alice', name: 'orca-orca-rot' })
  assert.equal(rotated.ok, true, rotated.message)
  const after = modelScope.secrets.get(TOKEN_ENV)!
  assert.notEqual(after, before)
  assert.equal(rotated.token, after)
  const putSecrets = modelScope.calls.filter((c) => c.path === '/studios/alice/orca-orca-rot/secrets' && c.method === 'PUT')
  ok(putSecrets.length >= 1)
  const deploys = modelScope.calls.filter((c) => c.path === '/studios/alice/orca-orca-rot/deploy')
  assert.equal(deploys.length, 2)
})

test('自动唤醒：只碰托管创空间，有冷却，不叠加正在进行的动作', async () => {
  const modelScope = fakeModelScope()
  // 预置：托管 + 休眠 / 托管 + 部署中 / 非托管 + 休眠
  ;(modelScope.studios as Map<string, Record<string, unknown>>).set('alice/orca-orca-sleep', { owner: 'alice', repo_name: 'orca-orca-sleep', host: 'h' })
  ;(modelScope.studios as Map<string, Record<string, unknown>>).set('alice/orca-orca-busy', { owner: 'alice', repo_name: 'orca-orca-busy', host: 'h' })
  ;(modelScope.studios as Map<string, Record<string, unknown>>).set('alice/other-thing', { owner: 'alice', repo_name: 'other-thing', host: 'h' })
  const env = memoryDeps(modelScope)
  env.getBook()[studioKey('alice', 'orca-orca-sleep')] = { ...emptyBookRecord(), template: 'orca', updatedAt: 1 }
  env.getBook()[studioKey('alice', 'orca-orca-busy')] = { ...emptyBookRecord(), template: 'orca', updatedAt: 1 }
  // 其它创空间有一条空壳记录也不该被当成「插件建的」。
  env.getBook()[studioKey('alice', 'other-thing')] = { ...emptyBookRecord() }
  const service = new StudioService(env.deps)
  await service.saveToken(MS_TOKEN)

  const tokens = modelScope as unknown as { setStatus?: (s: string) => void }
  void tokens
  // 每个创空间的状态不同：用假 http 的 status 是全局的，这里直接调 keepAlive。
  const studios = [
    { id: 'alice/orca-orca-sleep', owner: 'alice', repoName: 'orca-orca-sleep', displayName: '', description: '', visibility: 'protected', sdkType: 'docker', host: 'h', lastModified: '', hardware: '', status: 'Sleeping', errorMessage: '' },
    { id: 'alice/orca-orca-busy', owner: 'alice', repoName: 'orca-orca-busy', displayName: '', description: '', visibility: 'protected', sdkType: 'docker', host: 'h', lastModified: '', hardware: '', status: 'Building', errorMessage: '' },
    { id: 'alice/other-thing', owner: 'alice', repoName: 'other-thing', displayName: '', description: '', visibility: 'protected', sdkType: 'docker', host: 'h', lastModified: '', hardware: '', status: 'Sleeping', errorMessage: '' }
  ]
  const woken = await service.keepAlive(studios, MS_TOKEN)
  assert.deepEqual(woken, ['alice/orca-orca-sleep'])
  const deploys = modelScope.calls.filter((c) => c.path.endsWith('/deploy'))
  assert.deepEqual(deploys.map((c) => c.path), ['/studios/alice/orca-orca-sleep/deploy'])

  // 冷却内再调一次：不再 deploy。
  studios[0].status = 'Sleeping'
  await service.keepAlive(studios, MS_TOKEN)
  assert.equal(modelScope.calls.filter((c) => c.path.endsWith('/deploy')).length, 1)
})

test('设置里关掉 autoWake：keepAlive 什么都不做', async () => {
  const modelScope = fakeModelScope()
  const env = memoryDeps(modelScope)
  env.deps.getSettings = async () => ({ ...(await Promise.resolve({
    refreshIntervalSec: 60, autoWake: false, wakeCooldownSec: 600, allowPublic: false,
    defaultTemplate: 'orca' as const, defaultVisibility: 'protected' as const,
    orcaRuntimeUrl: '', orcaRuntimeVersion: '', orcaRuntimeSha256: '', ttydUrl: ''
  })) })
  env.getBook()[studioKey('alice', 'orca-orca-sleep')] = { ...emptyBookRecord(), template: 'orca', updatedAt: 1 }
  const service = new StudioService(env.deps)
  await service.saveToken(MS_TOKEN)
  const studios = [{ id: 'alice/orca-orca-sleep', owner: 'alice', repoName: 'orca-orca-sleep', displayName: '', description: '', visibility: 'protected', sdkType: 'docker', host: 'h', lastModified: '', hardware: '', status: 'Sleeping', errorMessage: '' }]
  assert.deepEqual(await service.keepAlive(studios, MS_TOKEN), [])
  assert.equal(modelScope.calls.filter((c) => c.path.endsWith('/deploy')).length, 0)
})

test('public 需要设置里显式允许；未保存令牌时给出可读原因', async () => {
  const modelScope = fakeModelScope()
  const service = new StudioService(memoryDeps(modelScope).deps)
  const noToken = await service.createAndDeploy({ template: 'orca' })
  assert.equal(noToken.ok, false)
  assert.match(noToken.message, /还没有保存 ModelScope 访问令牌/)

  await service.saveToken(MS_TOKEN)
  const publicDenied = await service.createAndDeploy({ template: 'orca', visibility: 'public' })
  assert.equal(publicDenied.ok, false)
  assert.match(publicDenied.message, /允许公开代码/)
})

test('快照：未连接时只回账号状态；连接后列出并标记托管', async () => {
  const modelScope = fakeModelScope()
  const env = memoryDeps(modelScope)
  const service = new StudioService(env.deps)
  const empty = await service.snapshot()
  assert.equal(empty.account.hasToken, false)
  assert.equal(empty.studios.length, 0)

  await service.saveToken(MS_TOKEN)
  modelScope.setStatus('Running')
  await service.createAndDeploy({ template: 'ttyd', repoName: 'orca-ttyd-x' })
  const snap = await service.snapshot({ refresh: true })
  assert.equal(snap.account.owner, 'alice')
  assert.equal(snap.studios.length, 1)
  assert.equal(snap.studios[0].managed, true)
  assert.equal(snap.studios[0].template, 'ttyd')
  assert.equal(snap.studios[0].hasGatewayToken, true)
})

test('日志：增量写账本、带分段标题', async () => {
  const modelScope = fakeModelScope()
  ;(modelScope.studios as Map<string, Record<string, unknown>>).set('alice/x', { owner: 'alice', repo_name: 'x', host: 'h' })
  const env = memoryDeps(modelScope)
  const service = new StudioService(env.deps)
  await service.saveToken(MS_TOKEN)
  modelScope.setStatus('Running')
  const first = await service.logs({ owner: 'alice', name: 'x', kind: 'all' })
  assert.equal(first.ok, true)
  ok(first.entries.some((entry) => entry.text.includes('构建日志')))
  ok(first.entries.some((entry) => entry.text.includes('运行日志')))
  const second = await service.logs({ owner: 'alice', name: 'x', kind: 'run' })
  ok(second.entries.length > first.entries.length)
})

test('访问信息：账本丢失但密文仍在时明确告知无法回读', async () => {
  const modelScope = fakeModelScope()
  modelScope.secrets.set(TOKEN_ENV, 'secret-that-cannot-be-read-back')
  ;(modelScope.studios as Map<string, Record<string, unknown>>).set('alice/orca-orca-lost', { owner: 'alice', repo_name: 'orca-orca-lost', host: 'h' })
  const service = new StudioService(memoryDeps(modelScope).deps)
  await service.saveToken(MS_TOKEN)
  const access = await service.access({ owner: 'alice', name: 'orca-orca-lost' })
  assert.equal(access.ok, false)
  assert.match(access.message, /轮换令牌/)
  assert.equal(access.baseUrl, 'https://h')
})

test('纯函数：访问地址、配对链接、配对提示', () => {
  assert.equal(accessUrl('h.example', 'tok'), 'https://h.example/?token=tok')
  assert.equal(accessUrl('', 'tok'), '')
  assert.equal(findPairingCode('xxx orca://pair?code=abc&host=1 yyy'), 'orca://pair?code=abc&host=1')
  assert.equal(findPairingCode('no link here'), null)
  assert.match(pairingHint(true, 'Running'), /运行日志/)
  assert.match(pairingHint(true, 'Running'), /orca:\/\/pair/)
  assert.match(pairingHint(false, 'Sleeping'), /唤醒/)
})

test('both 模板：写 ttyd 密码密文、访问信息带 /orca 地址与配对提示、ttyd 密码轮换', async () => {
  const modelScope = fakeModelScope({ statuses: ['Running'] })
  const env = memoryDeps(modelScope)
  const service = new StudioService(env.deps)
  await service.saveToken(MS_TOKEN)
  const created = await service.createAndDeploy({ template: 'both', repoName: 'orca-both-demo' })
  assert.equal(created.ok, true, created.message)
  ok(modelScope.secrets.get(TOKEN_ENV))
  const ttydPassword = modelScope.secrets.get(TTYD_PASSWORD_ENV)
  ok(ttydPassword && ttydPassword.length >= 24)
  const record = env.getBook()[studioKey('alice', 'orca-both-demo')]
  assert.equal(record.template, 'both')
  assert.equal(record.ttydPassword, ttydPassword)

  const access = await service.access({ owner: 'alice', name: 'orca-both-demo' })
  assert.equal(access.template, 'both')
  assert.equal(access.orcaUrl, 'https://orca-test.modelscope.site/orca')
  assert.equal(access.ttydPassword, ttydPassword)
  assert.match(access.pairingHint, /orca:\/\/pair/)

  // 快照里 both 模板的卡片能识别出模板（category 由 statusCategory 派生，单独测）。
  const snap = await service.snapshot({ refresh: false })
  const row = snap.studios.find((s) => s.name === 'orca-both-demo')
  ok(row)
  assert.equal(row.template, 'both')
  assert.equal(statusCategory('Running'), 'running')
  assert.equal(statusCategory('Deploying'), 'in_flight')
  assert.equal(statusCategory('Sleeping'), 'sleeping')
  assert.equal(statusCategory('BuildFailed'), 'failed')

  // 轮换：both 模板也重新生成 ttyd 密码。
  const rotated = await service.rotateToken({ owner: 'alice', name: 'orca-both-demo' })
  assert.equal(rotated.ok, true, rotated.message)
  assert.notEqual(modelScope.secrets.get(TTYD_PASSWORD_ENV), ttydPassword)
  assert.notEqual(rotated.ttydPassword, ttydPassword)
})

test('deploy 文案按状态区分：休眠叫唤醒、运行中叫重新部署', async () => {
  const modelScope = fakeModelScope({ statuses: ['Running'] })
  const env = memoryDeps(modelScope)
  const service = new StudioService(env.deps)
  await service.saveToken(MS_TOKEN)
  await service.createAndDeploy({ template: 'both', repoName: 'orca-both-verb' })
  const woke = await service.deployNow({ owner: 'alice', name: 'orca-both-verb', status: 'Sleeping' })
  assert.equal(woke.ok, true, woke.message)
  assert.match(woke.message, /唤醒/)
  const redeployed = await service.deployNow({ owner: 'alice', name: 'orca-both-verb', status: 'Running' })
  assert.equal(redeployed.ok, true, redeployed.message)
  assert.match(redeployed.message, /重新部署/)
  ok(!redeployed.message.includes('唤醒'), 'running redeploy message must not say 唤醒')
})

function emptyBookRecord() {
  return {
    template: null as null,
    gatewayToken: '',
    ttydPassword: '',
    pairingCode: '',
    pairingUpdatedAt: 0,
    note: '',
    lastWakeAt: 0,
    updatedAt: 0
  }
}

test('远端 Orca 的配对链接从运行日志抓取并显示（access 与列表卡片）', async () => {
  // 平台日志顺序真机观察到「最旧在前」：两条配对链接应选时间戳最新的那条。
  const oldCode = 'orca://pair?code=OLDOLDOLD&endpoint=wss%3A%2F%2Fold.example%2Forca'
  const newCode = 'orca://pair?code=NEWNEWNEW&endpoint=wss%3A%2F%2Fnew.example%2Forca'
  const modelScope = fakeModelScope({
    statuses: ['Running'],
    runLogs: [
      '[2026-12-18 16:00:00] Pairing URL: ' + oldCode,
      '[2026-12-18 17:00:00] Pairing URL: ' + newCode
    ]
  })
  const env = memoryDeps(modelScope)
  const service = new StudioService(env.deps)
  await service.saveToken(MS_TOKEN)
  await service.createAndDeploy({ template: 'orca', repoName: 'orca-orca-pair' })

  const access = await service.access({ owner: 'alice', name: 'orca-orca-pair' })
  assert.equal(access.pairingCode, newCode)
  assert.match(access.pairingHint, /已从运行日志取到配对链接/)

  // 列表快照里（refresh 会顺手抓配对码）卡片也带上了配对链接。
  const snap = await service.snapshot({ refresh: true })
  const row = snap.studios.find((s) => s.name === 'orca-orca-pair')
  ok(row)
  assert.equal(row.pairingCode, newCode)
})

test('运行中远端 Orca 但日志里还没有配对码：access 给明确提示、pairingCode 为空', async () => {
  const modelScope = fakeModelScope({ statuses: ['Running'], runLogs: ['[2026-12-18 17:00:00] [orcad] starting...'] })
  const env = memoryDeps(modelScope)
  const service = new StudioService(env.deps)
  await service.saveToken(MS_TOKEN)
  await service.createAndDeploy({ template: 'both', repoName: 'orca-both-nopair' })
  const access = await service.access({ owner: 'alice', name: 'orca-both-nopair' })
  assert.equal(access.pairingCode, null)
  assert.match(access.pairingHint, /还没在运行日志里找到/)
})
