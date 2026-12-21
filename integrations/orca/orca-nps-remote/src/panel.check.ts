// `orca plugin check` 的渲染场景：每个场景用 worker 会推送的快照喂面板，检查不同状态下都能画出来。
// 全离线：场景只喂静态快照，不触公网、不 spawn npc。
import { defineCheck } from 'orca/testing'
import type { Snapshot } from './protocol'

const settings: Snapshot['settings'] = {
  npsDomain: 'xxx.21497624.xyz',
  bridgePort: 8024,
  npcPath: '/Users/wuxin/Documents/deepseek-harness/default-workspace/nps-manager/bin/npc',
  orcaLocalPort: 6768,
  orcaBinary: '',
  legacyConfigPath: '/fake/dsh/config.json'
}

const stopped: Snapshot = {
  hasVkey: true,
  tunnels: [
    {
      id: 't1',
      name: '网页',
      localHost: '127.0.0.1',
      localPort: 3444,
      serverPort: 18001,
      enabled: true,
      active: false,
      localReachable: true,
      remoteAddress: 'xxx.21497624.xyz:18001',
      createdAt: 1,
      updatedAt: 1
    }
  ],
  npc: {
    state: 'stopped',
    stateLabel: '已停止',
    pid: null,
    startedAt: null,
    onlineAt: null,
    lastError: '',
    retries: 0,
    activeTunnelIds: [],
    logs: []
  },
  settings,
  orcaRemoteAddress: '',
  orcaLocalReachable: true,
  legacyNpc: { present: false, pids: [], hint: '' },
  shortcuts: [
    {
      id: 'link-1',
      title: 'DSH 控制台',
      description: '旧的 DSH 网页入口',
      enabled: true,
      order: 0,
      origin: 'https://dsh.example.com'
    }
  ],
  capabilities: { httpApiHost: false, dynamicQrImage: false, externalOpen: true },
  error: '',
  fetchedAt: 1
}

const online: Snapshot = {
  hasVkey: true,
  tunnels: [
    {
      id: 'orca-self',
      name: '本机 Orca',
      localHost: '127.0.0.1',
      localPort: 6768,
      serverPort: 17678,
      enabled: true,
      active: true,
      localReachable: true,
      remoteAddress: 'xxx.21497624.xyz:17678',
      createdAt: 1,
      updatedAt: 1
    }
  ],
  npc: {
    state: 'online',
    stateLabel: '在线',
    pid: 4242,
    startedAt: 1,
    onlineAt: 1,
    lastError: '',
    retries: 0,
    activeTunnelIds: ['orca-self'],
    logs: ['[npc] Successful connection with server']
  },
  settings,
  orcaRemoteAddress: 'xxx.21497624.xyz:17678',
  orcaLocalReachable: true,
  legacyNpc: { present: false, pids: [], hint: '' },
  shortcuts: [],
  capabilities: { httpApiHost: false, dynamicQrImage: false, externalOpen: true },
  error: '',
  fetchedAt: 1
}

const reconnecting: Snapshot = {
  hasVkey: true,
  tunnels: [],
  npc: {
    state: 'reconnecting',
    stateLabel: '重连中',
    pid: 4343,
    startedAt: 1,
    onlineAt: null,
    lastError: '连接被拒绝：该端口上没有服务在监听，bridge 端口可能填错。',
    retries: 2,
    activeTunnelIds: ['orca-self'],
    logs: ['[npc] dial tcp: connect: connection refused', '[npc] Reconnecting...']
  },
  settings,
  orcaRemoteAddress: '',
  orcaLocalReachable: true,
  legacyNpc: { present: false, pids: [], hint: '' },
  shortcuts: [],
  capabilities: { httpApiHost: false, dynamicQrImage: false, externalOpen: true },
  error: '',
  fetchedAt: 1
}

export default defineCheck({
  /** npc 停止、有一条已配置隧道：面板给出列表与操作按钮，不该空白。 */
  stopped: {
    requests: { 'nps.snapshot': () => stopped }
  },
  /** 一键暴露成功后：orca-self 隧道在线、本地可达，日志面板可见。 */
  online: {
    requests: { 'nps.snapshot': () => online }
  },
  /** 连接失败、重连中：显示中文错误原因，不空白。 */
  reconnecting: {
    requests: { 'nps.snapshot': () => reconnecting }
  }
})
