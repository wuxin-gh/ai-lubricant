// `orca plugin check` 的渲染场景：每个场景用 worker 推送的快照喂面板，检查不同状态下都能画出来。
import { defineCheck } from 'orca/testing'
import type { Snapshot } from './protocol'

const settings: Snapshot['settings'] = {
  refreshIntervalSec: 600,
  autoWake: true,
  wakeCooldownSec: 600,
  allowPublic: false,
  defaultTemplate: 'orca',
  defaultVisibility: 'protected',
  orcaRuntimeUrl: '',
  orcaRuntimeVersion: '',
  orcaRuntimeSha256: '',
  ttydUrl: ''
}

const templates: Snapshot['templates'] = [
  { id: 'orca', name: 'Orca 远端服务器', summary: '容器内跑 orcad', details: ['数据目录在 /mnt/workspace/orca-data'] },
  { id: 'ttyd', name: '网页终端', summary: '容器内跑 ttyd', details: ['两层门'] },
  { id: 'both', name: '两者都要（推荐）', summary: '容器内同时跑 ttyd 与 orcad', details: ['/orca → orcad，其余 → ttyd'] }
]

export default defineCheck({
  /** 没连令牌：面板应该给出令牌输入，而不是空白。 */
  disconnected: {
    storage: {},
    requests: {
      'studio.snapshot': () => ({
        account: { hasToken: false, owner: '', nickname: '', error: '' },
        studios: [],
        settings,
        templates,
        error: '',
        fetchedAt: 1
      })
    }
  },
  /** 已连令牌、有一个运行中的托管创空间（模板 A）。 */
  running: {
    storage: {},
    requests: {
      'studio.snapshot': () => ({
        account: { hasToken: true, owner: 'alice', nickname: 'Alice', error: '' },
        studios: [
          {
            owner: 'alice',
            name: 'orca-orca-demo',
            displayName: '测试远端',
            status: 'Running',
            statusLabel: '运行中',
            category: 'running',
            hardware: 'platform/2v-cpu-8g-mem',
            host: 'demo.modelscope.site',
            visibility: 'protected',
            sdkType: 'docker',
            lastModified: '',
            errorMessage: '',
            managed: true,
            template: 'orca',
            hasGatewayToken: true,
            pairingCode: '',
            job: null,
            note: ''
          }
        ],
        settings,
        templates,
        error: '',
        fetchedAt: 1
      })
    }
  },
  /** 构建中 + 休眠中：检查任务进度与状态徽标都能渲染。 */
  inFlight: {
    storage: {},
    requests: {
      'studio.snapshot': () => ({
        account: { hasToken: true, owner: 'alice', nickname: 'Alice', error: '' },
        studios: [
          {
            owner: 'alice',
            name: 'orca-ttyd-demo',
            displayName: '网页终端',
            status: 'Deploying',
            statusLabel: '部署中',
            category: 'in_flight',
            hardware: '',
            host: 'ttyd.modelscope.site',
            visibility: 'protected',
            sdkType: 'docker',
            lastModified: '',
            errorMessage: '',
            managed: true,
            template: 'ttyd',
            hasGatewayToken: true,
            pairingCode: '',
            job: { owner: 'alice', repoName: 'orca-ttyd-demo', kind: 'deploy', startedAt: 1, step: '等待容器就绪（部署中）' },
            note: '已触发部署 / 唤醒'
          }
        ],
        settings,
        templates,
        error: '',
        fetchedAt: 1
      })
    }
  },
  /** 网页终端（模板 B）：访问信息里给出 ttyd 用户名与密码。 */
  ttydAccess: {
    storage: {},
    requests: {
      'studio.snapshot': () => ({
        account: { hasToken: true, owner: 'alice', nickname: 'Alice', error: '' },
        studios: [
          {
            owner: 'alice',
            name: 'orca-ttyd-demo',
            displayName: '网页终端',
            status: 'Running',
            statusLabel: '运行中',
            category: 'running',
            hardware: '',
            host: 'ttyd.modelscope.site',
            visibility: 'protected',
            sdkType: 'docker',
            lastModified: '',
            errorMessage: '',
            managed: true,
            template: 'ttyd',
            hasGatewayToken: true,
            pairingCode: '',
            job: null,
            note: ''
          }
        ],
        settings,
        templates,
        error: '',
        fetchedAt: 1
      }),
      'studio.access': () => ({
        ok: true,
        message: '',
        owner: 'alice',
        name: 'orca-ttyd-demo',
        url: 'https://ttyd.modelscope.site/?token=deadbeefdeadbeef',
        baseUrl: 'https://ttyd.modelscope.site',
        orcaUrl: 'https://ttyd.modelscope.site',
        token: 'deadbeefdeadbeef',
        template: 'ttyd',
        pairingCode: null,
        pairingHint: '',
        tokenSource: '插件本地账本',
        ttydPassword: 'p'.repeat(24)
      })
    }
  },
  /** 接口报错：面板要显示错误而不是空白。 */
  error: {
    storage: {},
    requests: {
      'studio.snapshot': () => ({
        account: { hasToken: true, owner: '', nickname: '', error: 'ModelScope 拒绝了这个访问令牌。' },
        studios: [],
        settings,
        templates,
        error: 'ModelScope 拒绝了这个访问令牌。',
        fetchedAt: 1
      })
    }
  }
})
