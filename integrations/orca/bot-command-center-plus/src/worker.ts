// Trusted worker for Bot Command Center Plus.
// Merges the "Bot 指挥台" roster/status/host pipeline with the "对话审查看板" three-state
// review store (src/state.ts, copied verbatim from the review-board plugin) into one snapshot.
// Everything is local: `orca bot list`, `orca bot chats`, `orca worktree ps`, `orca orchestration *`,
// `orca agent *`, plus `workspace.*` / `statusBar.*` host calls. No outbound network at all.
import { execFile } from 'node:child_process'
import { access, readdir, readFile } from 'node:fs/promises'
import { homedir } from 'node:os'
import { extname, isAbsolute, join } from 'node:path'
import { isDeepStrictEqual, promisify } from 'node:util'
import type { Disposable, JsonValue, OrcaWorkerApi } from 'orca/worker'
import { isCliUnavailable, resolveOrcaCli } from './cli'
import './protocol'
import type {
  ActionResult,
  BotChatItem,
  BotItem,
  BotsSnapshot,
  CommandCenterSnapshot,
  JumpInput,
  ListChatsInput,
  ListChatsOutput,
  OpenChatInput,
  OpenChatOutput,
  OpenGroupChatInput,
  OpenGroupChatOutput
} from './protocol'
import {
  buildProjectGroups,
  buildOwnerStats,
  buildSessionsByOwner,
  computeOwnerMaps,
  countReviewCards
} from './aggregate'
import {
  buildBotsSnapshot,
  countStatuses,
  findBotHomeFolderWorkspaceId,
  formatStatusBarSummary,
  inferBotStatus,
  isGroupMemberProxySessionId,
  normalizeCustomGroups,
  normalizeFolderWorkspaceSelector,
  parseBotChatsJson,
  parseBotRosterJson,
  parseBotRosterText,
  parseDbBotGroups,
  parseMascotId,
  parseWorktreePageJson,
  type DbBotGroupRow,
  type DbBotGroupSidebarRow,
  type LiveAgentSignal,
  type LocalBotMeta,
  type ParsedDbGroup,
  type RawBotEntry,
  type WorktreeRecord
} from './data'
import { createOrcaCliAdapter, type OrcaCliAdapter, type RawPsWorktree } from './orcaCli'
import {
  buildCards,
  isWorkspaceHidden,
  markCardDone,
  markCardRead,
  markCardWorking,
  unreadCardToReview,
  normalizeStore,
  parseHiddenWorkspaces,
  reconcileSessions,
  reopenCardToReview,
  type PersistedReviewStore
} from './state'

const execFileAsync = promisify(execFile)

const STORAGE_REVIEW = 'review-store-v1'
const STORAGE_CUSTOM_GROUPS = 'customGroups'
const STATUS_BAR_ID = 'bot-status-summary'
const DEFAULT_REFRESH_SEC = 30
const SNAPSHOT_REUSE_MS = 10_000
const CLI_TIMEOUT_MS = 8000
const MAX_CUSTOM_AVATAR_BYTES = 128 * 1024
const MAX_PANEL_POST_BYTES = 220 * 1024
const CLI_UNAVAILABLE = '未找到可用的 Orca CLI，请确认 Orca 安装完整后刷新。'
const READ_FAILED = '读取 Bot 列表失败，请稍后刷新。若问题持续，请重启 Orca。'

// ─────────────────────────────────────────────────────────────────────────────
// CLI + local meta readers (kept from the Bot 指挥台 worker)
// ─────────────────────────────────────────────────────────────────────────────

async function defaultRunOrcaCli(args: string[], timeoutMs = CLI_TIMEOUT_MS): Promise<string> {
  const executable = await resolveOrcaCli()
  const { stdout } = await execFileAsync(executable, args, {
    timeout: timeoutMs,
    maxBuffer: 4 * 1024 * 1024,
    env: process.env
  })
  return stdout
}

function guessImageMime(filePath: string): string | null {
  const ext = extname(filePath).toLowerCase()
  if (ext === '.png') return 'image/png'
  if (ext === '.webp') return 'image/webp'
  if (ext === '.jpg' || ext === '.jpeg') return 'image/jpeg'
  if (ext === '.svg') return 'image/svg+xml'
  if (ext === '.gif') return 'image/gif'
  return null
}

async function readImageAsDataUrl(filePath: string): Promise<string | null> {
  const mime = guessImageMime(filePath)
  if (!mime) return null
  try {
    const buf = await readFile(filePath)
    if (buf.byteLength === 0 || buf.byteLength > MAX_CUSTOM_AVATAR_BYTES) return null
    return `data:${mime};base64,${buf.toString('base64')}`
  } catch {
    return null
  }
}

async function findCustomBotAvatarDataUrl(botDir: string, avatarSpec?: string): Promise<string | null> {
  if (avatarSpec && avatarSpec.startsWith('data:image/')) return avatarSpec
  const candidates: string[] = []
  if (avatarSpec && !avatarSpec.startsWith('mascot:')) {
    if (isAbsolute(avatarSpec)) candidates.push(avatarSpec)
    else if (avatarSpec.startsWith('upload:')) {
      const rel = avatarSpec.slice('upload:'.length).trim()
      if (rel && !rel.includes('..')) candidates.push(join(botDir, rel))
    } else if (!avatarSpec.includes('..')) {
      candidates.push(join(botDir, avatarSpec))
    }
  }
  candidates.push(
    join(botDir, 'avatar.png'),
    join(botDir, 'avatar.webp'),
    join(botDir, 'avatar.jpg'),
    join(botDir, 'avatar.jpeg'),
    join(botDir, 'avatar.svg')
  )
  for (const filePath of candidates) {
    const url = await readImageAsDataUrl(filePath)
    if (url) return url
  }
  return null
}

export async function readLocalIdentities(botsDir = join(homedir(), '.orca', 'bots')) {
  const entries = await readdir(botsDir, { withFileTypes: true })
  const identities: Array<{ id: string; name: string }> = []
  await Promise.all(
    entries
      .filter((entry) => entry.isDirectory())
      .map(async (entry) => {
        try {
          const bot = JSON.parse(await readFile(join(botsDir, entry.name, 'bot.json'), 'utf8'))
          if (typeof bot?.id === 'string' && bot.id.trim() && typeof bot?.name === 'string' && bot.name.trim()) {
            identities.push({ id: bot.id.trim(), name: bot.name.trim() })
          }
        } catch {
          // An unreadable or deleted identity can never authorize a jump.
        }
      })
  )
  return identities
}

async function defaultReadLocalBotMeta(): Promise<{
  byId: Map<string, LocalBotMeta>
  byName: Map<string, LocalBotMeta>
}> {
  const byId = new Map<string, LocalBotMeta>()
  const byName = new Map<string, LocalBotMeta>()
  const botsDir = join(homedir(), '.orca', 'bots')
  let entries: string[]
  try {
    entries = await readdir(botsDir)
  } catch {
    return { byId, byName }
  }
  await Promise.all(
    entries.map(async (dirName) => {
      const botDir = join(botsDir, dirName)
      try {
        const raw = await readFile(join(botDir, 'bot.json'), 'utf8')
        const parsed = JSON.parse(raw) as Record<string, unknown>
        const avatar = typeof parsed.avatar === 'string' ? parsed.avatar.trim() : undefined
        const avatarColor = typeof parsed.avatarColor === 'string' ? parsed.avatarColor.trim() : undefined
        const id = typeof parsed.id === 'string' ? parsed.id.trim() : undefined
        const isMascot = Boolean(parseMascotId(avatar))
        const avatarDataUrl = !isMascot ? await findCustomBotAvatarDataUrl(botDir, avatar) : null
        const meta: LocalBotMeta = {
          id,
          name: typeof parsed.name === 'string' ? parsed.name.trim() : undefined,
          agent: typeof parsed.agent === 'string' ? parsed.agent.trim() : undefined,
          avatar,
          avatarColor,
          avatarDataUrl: avatarDataUrl ?? undefined,
          avatarKey: avatarDataUrl && id ? `custom:${id}` : undefined
        }
        if (meta.id) byId.set(meta.id, meta)
        if (meta.name) byName.set(meta.name, meta)
      } catch {
        // Ignore non-bot directories or unreadable bot.json files.
      }
    })
  )
  return { byId, byName }
}

let cachedMascotAssetsDir: string | null | undefined = undefined
let cachedMascotDirFiles: string[] | null = null
const mascotDataUrlCache = new Map<string, string>()

function getCandidateMascotAssetDirs(): string[] {
  const home = homedir()
  const dirs: string[] = []
  const resourcesPath = (process as NodeJS.Process & { resourcesPath?: string }).resourcesPath
  if (resourcesPath) dirs.push(join(resourcesPath, 'app.asar.unpacked', 'out', 'renderer', 'assets'))
  if (process.platform === 'darwin') {
    dirs.push(
      '/Applications/Orca.app/Contents/Resources/app.asar.unpacked/out/renderer/assets',
      join(home, 'Applications', 'Orca.app', 'Contents', 'Resources', 'app.asar.unpacked', 'out', 'renderer', 'assets')
    )
  }
  return dirs
}

async function resolveMascotAssetsDir(): Promise<{ dir: string; files: string[] } | null> {
  if (cachedMascotAssetsDir !== undefined) {
    return cachedMascotAssetsDir && cachedMascotDirFiles ? { dir: cachedMascotAssetsDir, files: cachedMascotDirFiles } : null
  }
  for (const dir of getCandidateMascotAssetDirs()) {
    try {
      const files = await readdir(dir)
      if (files.length > 0) {
        cachedMascotAssetsDir = dir
        cachedMascotDirFiles = files
        return { dir, files }
      }
    } catch {
      // Try next candidate.
    }
  }
  cachedMascotAssetsDir = null
  cachedMascotDirFiles = null
  return null
}

export type MascotAssetMap = Map<string, string>

async function defaultReadMascotAssets(mascotIds: readonly string[]): Promise<MascotAssetMap> {
  const result = new Map<string, string>()
  const uniqueIds = Array.from(new Set(mascotIds.filter(Boolean)))
  if (uniqueIds.length === 0) return result
  const missing: string[] = []
  for (const id of uniqueIds) {
    const key = `mascot:${id}`
    const cached = mascotDataUrlCache.get(key)
    if (cached) result.set(key, cached)
    else missing.push(id)
  }
  if (missing.length === 0) return result
  const resolved = await resolveMascotAssetsDir()
  if (!resolved) return result
  await Promise.all(
    missing.map(async (id) => {
      const escaped = id.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
      const webpRe = new RegExp(`^${escaped}-(?!(?:rim|cut)-)[^/]+\\.webp$`, 'i')
      const svgRe = new RegExp(`^${escaped}-[^/]+\\.svg$`, 'i')
      const matched = resolved.files.find((f) => webpRe.test(f)) ?? resolved.files.find((f) => svgRe.test(f))
      if (!matched) return
      const dataUrl = await readImageAsDataUrl(join(resolved.dir, matched))
      if (dataUrl) {
        const key = `mascot:${id}`
        mascotDataUrlCache.set(key, dataUrl)
        result.set(key, dataUrl)
      }
    })
  )
  return result
}

function getCandidateOrchestrationDbPaths(): string[] {
  const home = homedir()
  const paths: string[] = []
  if (process.platform === 'darwin') paths.push(join(home, 'Library', 'Application Support', 'orca', 'orchestration.db'))
  else if (process.platform === 'win32' && process.env.APPDATA) paths.push(join(process.env.APPDATA, 'orca', 'orchestration.db'))
  else paths.push(join(process.env.XDG_CONFIG_HOME || join(home, '.config'), 'orca', 'orchestration.db'))
  paths.push(join(home, '.orca', 'orchestration.db'))
  return Array.from(new Set(paths))
}

async function defaultReadDbBotGroups(): Promise<ParsedDbGroup[]> {
  const merged: ParsedDbGroup[] = []
  const seenIds = new Set<string>()
  for (const dbPath of getCandidateOrchestrationDbPaths()) {
    try {
      await access(dbPath)
    } catch {
      continue
    }
    try {
      const { stdout } = await execFileAsync(
        'sqlite3',
        ['-readonly', '-json', dbPath, 'SELECT id, record FROM bot_groups;'],
        { timeout: 3000, maxBuffer: 2 * 1024 * 1024 }
      )
      const trimmed = stdout.trim()
      if (!trimmed) continue
      const rows = JSON.parse(trimmed) as DbBotGroupRow[]
      if (!Array.isArray(rows)) continue
      let sidebarRows: DbBotGroupSidebarRow[] = []
      try {
        const sidebarRes = await execFileAsync(
          'sqlite3',
          ['-readonly', '-json', dbPath, 'SELECT group_id, latest FROM bot_group_sidebar;'],
          { timeout: 3000, maxBuffer: 2 * 1024 * 1024 }
        )
        const sidebarTrimmed = sidebarRes.stdout.trim()
        if (sidebarTrimmed) {
          const parsedSidebar = JSON.parse(sidebarTrimmed) as DbBotGroupSidebarRow[]
          if (Array.isArray(parsedSidebar)) sidebarRows = parsedSidebar
        }
      } catch {
        // bot_group_sidebar is optional.
      }
      for (const group of parseDbBotGroups(rows, sidebarRows)) {
        if (!seenIds.has(group.id)) {
          seenIds.add(group.id)
          merged.push(group)
        }
      }
    } catch {
      // Gracefully degrade when sqlite3 is unavailable or bot_groups schema/table is absent.
    }
  }
  return merged
}

// ─────────────────────────────────────────────────────────────────────────────
// Worker deps (injectable for tests / `plugin check`)
// ─────────────────────────────────────────────────────────────────────────────

export interface WorkerDeps {
  runOrcaCli: (args: string[], timeoutMs?: number) => Promise<string>
  readLocalIdentities: () => Promise<Array<{ id: string; name: string }>>
  readLocalBotMeta: () => Promise<{ byId: Map<string, LocalBotMeta>; byName: Map<string, LocalBotMeta> }>
  readMascotAssets: (mascotIds: readonly string[]) => Promise<MascotAssetMap>
  readDbBotGroups: () => Promise<ParsedDbGroup[]>
  now: () => number
  enablePolling?: boolean
  /** The review-board adapter is separate so tests can inject fake live sessions + replies. */
  cli?: OrcaCliAdapter
}

const DEFAULT_DEPS: WorkerDeps = {
  runOrcaCli: defaultRunOrcaCli,
  readLocalIdentities,
  readLocalBotMeta: defaultReadLocalBotMeta,
  readMascotAssets: defaultReadMascotAssets,
  readDbBotGroups: defaultReadDbBotGroups,
  now: () => Date.now(),
  enablePolling: true
}

let activeCleanup: (() => void) | null = null

export function activateWithDeps(orca: OrcaWorkerApi, overrides?: Partial<WorkerDeps>): void {
  if (activeCleanup) {
    activeCleanup()
    activeCleanup = null
  }

  const enablePolling = overrides?.enablePolling ?? DEFAULT_DEPS.enablePolling
  const deps: WorkerDeps = { ...DEFAULT_DEPS, ...injectedDeps, ...overrides }
  const cli = deps.cli ?? createOrcaCliAdapter()
  const disposables: Disposable[] = []
  const liveSignals = new Map<string, LiveAgentSignal>()

  let cachedBots: BotsSnapshot | null = null
  let cachedSnapshot: CommandCenterSnapshot | null = null
  let inFlight: Promise<CommandCenterSnapshot> | null = null
  let activeWorkspaceId: string | null = null
  let lastWorktrees: WorktreeRecord[] = []
  let lastWorktreesRaw: RawPsWorktree[] = []
  let lastRawWorktrees: RawPsWorktree[] = []
  let liveSessions: Awaited<ReturnType<OrcaCliAdapter['loadSessions']>>['sessions'] = []
  let lastError: string | null = null
  let debounceTimer: ReturnType<typeof setTimeout> | null = null
  let pollTimer: ReturnType<typeof setInterval> | null = null
  let disposed = false
  let refreshedAt = 0
  let focusedWorkspace: string | null = null
  // Serialize all storage read-modify-write (review store) so polls + replies never race.
  let queue: Promise<unknown> = Promise.resolve()
  function serial<T>(fn: () => Promise<T>): Promise<T> {
    const run = queue.then(fn, fn)
    queue = run.catch(() => undefined)
    return run
  }

  async function readReviewSettings(): Promise<{
    showLastReply: boolean
    hiddenWorkspaces: string[]
  }> {
    try {
      const all = await orca.settings.get()
      return {
        showLastReply: all.showLastReply !== false,
        hiddenWorkspaces: parseHiddenWorkspaces(all.hiddenWorkspaces)
      }
    } catch {
      return { showLastReply: true, hiddenWorkspaces: [] }
    }
  }

  async function loadStore(): Promise<PersistedReviewStore> {
    return normalizeStore(await orca.storage.get(STORAGE_REVIEW))
  }

  async function readFocusedWorkspace(): Promise<string | null> {
    try {
      const ctx = await orca.host.call('workspace.readContext')
      return ctx?.displayName || null
    } catch {
      return null
    }
  }

  async function fetchRawBots(): Promise<{ bots: RawBotEntry[]; unreachableHosts: string[] }> {
    let jsonOut: string | undefined
    try {
      jsonOut = await deps.runOrcaCli(['bot', 'list', '--json'])
    } catch (err) {
      const failure = err as { killed?: boolean; code?: string; stdout?: string }
      if (isCliUnavailable(err) || failure?.killed || failure?.code === 'ETIMEDOUT' || failure?.stdout) throw err
    }
    if (jsonOut) {
      const roster = parseBotRosterJson(jsonOut)
      if (roster) return roster
      if (jsonOut.trimStart().startsWith('{')) throw new Error(READ_FAILED)
    }
    const roster = parseBotRosterText(await deps.runOrcaCli(['bot', 'list']))
    if (!roster) throw new Error(READ_FAILED)
    return roster
  }

  async function fetchWorktrees(warnings: string[]): Promise<{ records: WorktreeRecord[]; raw: RawPsWorktree[] }> {
    try {
      const args = ['worktree', 'ps', '--json', '--limit', '200']
      const page = parseWorktreePageJson(await deps.runOrcaCli(args), 'local')
      if (!page || page.truncated) throw new Error('不完整的工作区列表')
      return { records: page.worktrees, raw: page.worktrees as unknown as RawPsWorktree[] }
    } catch {
      warnings.push('无法读取实时工作区状态，请稍后刷新。')
      return { records: [], raw: [] }
    }
  }

  async function fetchHostAgents(): Promise<LiveAgentSignal[]> {
    try {
      const res = await orca.host.call('agents.list')
      const list = Array.isArray(res?.agents) ? res.agents : []
      return list.map((a) => ({ title: a.title ?? undefined, state: a.state, receivedAt: a.stateStartedAt }))
    } catch {
      return []
    }
  }

  function readWarning(snapshot: BotsSnapshot) {
    if (snapshot.rosterError) {
      const text = snapshot.rosterError.code === 'cli_unavailable' ? '未找到 Orca CLI' : 'Bot 读取失败'
      return { text, tooltip: snapshot.rosterError.message, tone: 'warning' as const }
    }
    if (snapshot.counts.all === 0 && snapshot.unreachableHosts?.length) {
      return { text: '有节点离线', tooltip: '有节点离线或不可达，请检查连接后刷新。', tone: 'warning' as const }
    }
    return null
  }

  async function syncStatusBar(snapshot: CommandCenterSnapshot): Promise<void> {
    const counts = snapshot.counts
    let text = formatStatusBarSummary(snapshot.bots.counts).text
    let tone: 'neutral' | 'accent' | 'success' | 'warning' | 'danger' = 'neutral'
    let tooltip = `Bot 指挥台+：待审查 ${counts.review}，进行中 ${counts.working}`
    if (counts.review > 0) {
      text = `待审查 ${counts.review}` + (counts.working > 0 ? ` / 进行中 ${counts.working}` : '')
      tone = 'warning'
      tooltip = `有 ${counts.review} 条对话等待你审查，点击打开 Bot 指挥台+`
    } else if (counts.working > 0) {
      text = `进行中 ${counts.working}`
      tone = 'accent'
    }
    try {
      await orca.host.call('statusBar.update', {
        id: STATUS_BAR_ID,
        text,
        icon: 'bot',
        tone,
        tooltip,
        visible: true
      })
    } catch {
      // Status bar may be unavailable in headless or non-desktop environments.
    }
  }

  // Build the bot snapshot from CLI + local meta (kept from Bot 指挥台).
  async function computeBots(warnings: string[]): Promise<BotsSnapshot> {
    let roster: { bots: RawBotEntry[]; unreachableHosts: string[] }
    let rosterError: BotsSnapshot['rosterError'] | undefined
    try {
      roster = await fetchRawBots()
    } catch (err) {
      rosterError = isCliUnavailable(err)
        ? { code: 'cli_unavailable', message: CLI_UNAVAILABLE }
        : { code: 'read_failed', message: READ_FAILED }
      warnings.push(rosterError.message)
      roster = { bots: [], unreachableHosts: [] }
    }

    const [localMeta, dbGroups, storedCustom, hostAgents] = await Promise.all([
      deps.readLocalBotMeta(),
      deps.readDbBotGroups(),
      orca.storage.get(STORAGE_CUSTOM_GROUPS).catch(() => null),
      fetchHostAgents()
    ])
    const customGroups = normalizeCustomGroups(storedCustom)
    const combinedSignals: LiveAgentSignal[] = [...hostAgents, ...liveSignals.values()]

    const mascotIds: string[] = []
    for (const raw of roster.bots) {
      if (raw.host !== 'local') continue
      const meta = localMeta.byId.get(raw.id) ?? localMeta.byName.get(raw.name)
      const mascotId = parseMascotId(meta?.avatar)
      if (mascotId) mascotIds.push(mascotId)
    }
    const avatarAssets = await deps.readMascotAssets(mascotIds)

    const snapshot = buildBotsSnapshot({
      rawBots: roster.bots,
      localMetaById: localMeta.byId,
      localMetaByName: localMeta.byName,
      avatarAssets,
      worktrees: lastWorktrees,
      unreachableHosts: roster.unreachableHosts,
      liveSignals: combinedSignals,
      dbGroups,
      customGroups,
      warnings,
      now: deps.now()
    })
    if (rosterError) snapshot.rosterError = rosterError
    if (activeWorkspaceId) snapshot.activeWorkspaceId = activeWorkspaceId
    return snapshot
  }

  // Reconcile sessions into the three-state review store and build the merged snapshot.
  // Serialized parts (store read-modify-write + shared state assignment) run inside `serial`;
  // the slow CLI reads run concurrently outside the queue so a click never waits behind a poll.
  async function computeSnapshot(force = false): Promise<CommandCenterSnapshot> {
    if (!force && cachedSnapshot && deps.now() - refreshedAt < SNAPSHOT_REUSE_MS) return cachedSnapshot
    if (inFlight) return inFlight

    inFlight = (async () => {
      const warnings: string[] = []
      const now = deps.now()

      // 1) Bots roster + worktrees (for both bot home detection and project cards).
      const wt = await fetchWorktrees(warnings)
      const worktreeRecords = wt.records
      const worktreeRaw = wt.raw
      lastWorktrees = worktreeRecords
      lastWorktreesRaw = worktreeRaw
      const bots = await computeBots(warnings)

      // 2) Review-board live sessions + hierarchy.
      let fetchFailed = false
      let loadedSessions = liveSessions
      let loadedRaw = worktreeRaw
      try {
        const loaded = await cli.loadSessions()
        loadedSessions = loaded.sessions
        loadedRaw = loaded.worktrees.length ? loaded.worktrees : worktreeRaw
        lastError = null
      } catch (err) {
        fetchFailed = true
        lastError = (err as Error).message || '读取 Orca 会话列表失败'
        orca.log(`loadSessions failed: ${lastError}`)
      }
      focusedWorkspace = await readFocusedWorkspace()
      const reviewSettings = await readReviewSettings()

      // 3+4) Serialize the store reconcile + snapshot assembly against concurrent card mutations.
      const snapshot = await serial(async () => {
        liveSessions = loadedSessions
        lastRawWorktrees = loadedRaw
        const prevStore = await loadStore()
        let store = prevStore
        if (!fetchFailed) {
          const { store: nextStore } = reconcileSessions(prevStore, liveSessions, {
            now,
            seedExistingDoneOnFirstRun: true
          })
          store = nextStore
          await orca.storage.set(STORAGE_REVIEW, nextStore as unknown as JsonValue)
        }
        const { cards: reviewCards, counts } = buildCards(store, liveSessions, reviewSettings.hiddenWorkspaces)
        const projectGroups = buildProjectGroups(lastRawWorktrees)
        const maps = computeOwnerMaps(liveSessions, projectGroups)
        const ownerStats = buildOwnerStats(liveSessions, reviewCards, maps)
        const sessionsByOwner = buildSessionsByOwner(reviewCards, maps)
        const next: CommandCenterSnapshot = {
          bots,
          projectGroups,
          reviewCards,
          botStats: extractScoped(ownerStats, 'bot:'),
          projectStats: extractScoped(ownerStats, 'project:'),
          sessionsByOwner,
          ownerBySessionId: maps.ownerBySessionId,
          ownerByWorktreeId: maps.ownerByWorktreeId,
          allReviewCount: countReviewCards(reviewCards),
          focusedWorkspace,
          counts,
          refreshedAt: now,
          error: lastError
        }
        cachedBots = bots
        cachedSnapshot = next
        refreshedAt = now
        return next
      })
      await syncStatusBar(snapshot)
      return snapshot
    })()

    try {
      return await inFlight
    } finally {
      inFlight = null
    }
  }

  function broadcast(snapshot: CommandCenterSnapshot): void {
    if (disposed) return
    let payload = snapshot
    if (Buffer.byteLength(JSON.stringify(snapshot), 'utf8') > MAX_PANEL_POST_BYTES) {
      payload = { ...snapshot, bots: { ...snapshot.bots, avatarAssets: {} } }
    }
    // The copied HTML panel listens to `plus.updated` (it carries the `bots` half too).
    orca.panels.post('plus.updated', payload)
    orca.panels.post('bots.updated', payload.bots)
  }

  function scheduleRefresh(): void {
    if (disposed) return
    if (debounceTimer) clearTimeout(debounceTimer)
    debounceTimer = setTimeout(() => {
      debounceTimer = null
      void computeSnapshot(true).then(broadcast)
    }, 150)
    if (typeof debounceTimer.unref === 'function') debounceTimer.unref()
  }

  // ── RPCs ──────────────────────────────────────────────────────────────────

  async function listBotChats(input: ListChatsInput): Promise<ListChatsOutput> {
    const botName = typeof input?.botName === 'string' ? input.botName.trim() : ''
    if (!botName) return { ok: false, chats: [], message: '缺少 Bot 名称。' }
    const args = ['bot', 'chats', '--bot', botName, '--json']
    if (input.includeAll) args.push('--all')
    if (input.host && input.host !== 'local') args.push('--environment', input.host)
    try {
      const out = await deps.runOrcaCli(args)
      const chats: BotChatItem[] = parseBotChatsJson(out)
      return { ok: true, chats }
    } catch (err) {
      return { ok: false, chats: [], message: isCliUnavailable(err) ? CLI_UNAVAILABLE : '读取会话列表失败，请检查节点连接后刷新。' }
    }
  }

  function snapshotBots(snapshot: BotsSnapshot | null): BotItem[] {
    return snapshot ? [...new Set([...snapshot.soloBots, ...snapshot.groups.flatMap((g) => g.bots)])] : []
  }

  function missingIdentity(host: string, name: string, targetType: 'bot' | 'chat'): OpenChatOutput {
    return {
      ok: false,
      targetType,
      code: 'missing_bot',
      message: `无法在${host === 'local' ? '本机' : `节点 ${host}`}唯一确认「${name}」的身份，请刷新 Bot 列表后重试。`
    }
  }

  function staleWorkspace(targetType: 'bot' | 'chat'): OpenChatOutput {
    return {
      ok: false,
      targetType,
      code: 'workspace_mismatch',
      message: '节点或工作区 ID 与当前 Bot 记录不符，请刷新后重试。'
    }
  }

  async function openWorkspace(workspaceId: string): Promise<boolean> {
    try {
      return (await orca.host.call('workspace.open', { workspaceId }))?.opened === true
    } catch {
      return false
    }
  }

  // Simplified jump: focus an exact bot chat, or open a Bot's home / a Project's workspace.
  async function jump(input: JumpInput): Promise<ActionResult> {
    if (!input || !input.id) return { ok: false, message: '缺少跳转目标。' }
    if (input.kind === 'project') {
      // A project card jumps to the project workspace (or the requested worktree workspace).
      const target = (input.workspaceId || input.id || '').trim()
      if (!target) return { ok: false, message: '未找到该项目工作区。' }
      const opened = await openWorkspace(target)
      if (!opened) {
        return { ok: false, message: `无法打开项目「${input.id}」的工作区，请确认该项目已在本机桌面端列出。` }
      }
      return { ok: true, message: '已打开项目工作区' }
    }
    // kind === 'bot'
    const snapshot = cachedBots ?? (await computeSnapshot(false)).bots
    const bots = snapshotBots(snapshot)
    const matches = bots.filter((b) => b.name === input.id)
    if (matches.length !== 1) {
      return { ok: false, message: `无法唯一定位「${input.id}」的 Bot，请刷新后重试。` }
    }
    const bot = matches[0]
    const focusRes = await cli.focusBotChat(bot.name, await homeChatIdForBot(bot))
    if (focusRes.ok) return { ok: true, message: '已定位到 Bot 会话' }
    const home = normalizeFolderWorkspaceSelector(bot.folderWorkspaceId)
    if (home && (await openWorkspace(home))) return { ok: true, message: '已打开 Bot 主工作区' }
    return { ok: false, message: `未能跳转到「${bot.name}」：${focusRes.error || '请从左侧边栏打开。'}` }
  }

  async function homeChatIdForBot(bot: BotItem): Promise<string> {
    // `focusBotChat` opens a specific chat id. For a「跳转」we want the Bot's Home chat when we can
    // read it; otherwise pass the bot name so the CLI resolves the bot itself.
    try {
      const list = await listBotChats({ botName: bot.name, host: bot.host })
      if (list.ok) {
        const home = list.chats.find((c) => c.home) ?? list.chats.find((c) => !c.closed)
        if (home) return home.id
      }
    } catch {
      // fall through
    }
    return ''
  }

  async function openBotChat(input: OpenChatInput): Promise<OpenChatOutput> {
    const botName = typeof input?.botName === 'string' ? input.botName.trim() : ''
    if (!botName) return { ok: false, code: 'missing_bot', message: '缺少 Bot 名称。' }
    const chatId = typeof input.chatId === 'string' ? input.chatId.trim() : ''
    if (chatId && isGroupMemberProxySessionId(chatId)) {
      return { ok: false, code: 'group_proxy_session_blocked', message: '已拦截打开成员 Bot 的内部群组代理会话，请从左侧边栏进入群聊。' }
    }
    const targetType: 'bot' | 'chat' = input.targetType ?? (chatId ? 'chat' : 'bot')
    const snapshot = cachedBots
    const matches = snapshotBots(snapshot).filter((b) => b.name === botName && (!input.host || b.host === input.host))
    if (snapshot && !snapshot.rosterError && matches.length > 1) return missingIdentity(input.host || 'local', botName, targetType)
    const bot = matches[0]
    if (bot && input.botId !== undefined && bot.id !== input.botId) return missingIdentity(input.host || 'local', botName, targetType)
    if (bot?.hostUnreachable) return { ok: false, targetType, code: 'remote_host_unreachable', message: '远端节点离线或不可达' }

    if (targetType === 'bot') {
      const home = normalizeFolderWorkspaceSelector(bot?.folderWorkspaceId)
      if (home && (await openWorkspace(home))) return { ok: true, targetType, workspaceId: home }
      const res = await cli.focusBotChat(botName, await homeChatIdForBot(bot as BotItem))
      if (res.ok) return { ok: true, targetType }
      return { ok: false, targetType, code: 'no_active_chat', message: res.error || `「${botName}」暂无可打开的活动会话。` }
    }
    // targetType === 'chat': focus the exact chat id.
    if (!chatId) return { ok: false, targetType, code: 'no_active_chat', message: '缺少目标会话 ID。' }
    const res = await cli.focusBotChat(botName, chatId)
    if (res.ok) return { ok: true, targetType, chatId }
    return { ok: false, targetType, chatId, code: 'focus_failed', message: res.error || `未能定位「${botName}」的会话。` }
  }

  async function openGroupChat(input: OpenGroupChatInput): Promise<OpenGroupChatOutput> {
    const groupId = typeof input?.groupId === 'string' ? input.groupId.trim() : ''
    if (!groupId) return { ok: false, targetType: 'group', code: 'missing_group_id', message: '缺少群组 ID。' }
    const snapshot = cachedBots ?? (await computeSnapshot(false)).bots
    let groups = snapshot.groups.filter((g) => g.id === groupId)
    if (!groups.length) groups = snapshot.groups.filter((g) => g.groupId === groupId)
    const group = groups.length === 1 ? groups[0] : undefined
    if (group && group.source === 'custom') {
      return { ok: false, targetType: 'group', code: 'custom_group_not_chat', message: `「${group.name}」是自定义分组，没有对应的共享群聊。` }
    }
    const workspaceSelector = normalizeFolderWorkspaceSelector(group?.folderWorkspaceId)
    if (!group || group.source !== 'db' || !workspaceSelector) {
      return {
        ok: false,
        targetType: 'group',
        code: 'missing_workspace_id',
        message: `无法打开「${group?.name || groupId}」群聊：缺少关联的群聊工作区 ID，请从左侧边栏打开。`
      }
    }
    try {
      const result = await orca.host.call('workspace.open', { workspaceId: workspaceSelector })
      if (result?.opened !== true) throw new Error('桌面端未确认打开群聊工作区')
      return { ok: true, targetType: 'group', groupId: group.groupId || groupId, workspaceId: workspaceSelector }
    } catch (err) {
      return {
        ok: false,
        targetType: 'group',
        workspaceId: workspaceSelector,
        code: 'workspace_open_failed',
        message: `无法打开「${group.name}」群聊：${err instanceof Error ? err.message : String(err)}`
      }
    }
  }

  // ── Review RPCs (reused from the review-board worker), exposed as `plus.*` ──

  async function requireSession(id: string) {
    if (refreshedAt === 0) await computeSnapshot(false)
    return liveSessions.find((s) => s.id === id)
  }

  async function completeCard(id: string): Promise<ActionResult> {
    if (refreshedAt === 0) await computeSnapshot(false)
    const outcome = await serial(async (): Promise<ActionResult> => {
      const session = liveSessions.find((s) => s.id === id)
      if (!session) return { ok: false, message: '该对话已关闭或不存在' }
      if (session.rawState === 'blocked' || session.rawState === 'waiting') {
        return { ok: false, message: '该对话正在等你拍板处理，请先点「查看」回复或放行' }
      }
      const nextStore = markCardDone(await loadStore(), session, Date.now())
      await orca.storage.set(STORAGE_REVIEW, nextStore as unknown as JsonValue)
      return { ok: true, message: '已确认完成' }
    })
    if (!outcome.ok) return outcome
    const snapshot = await computeSnapshot(true)
    broadcast(snapshot)
    return { ...outcome, snapshot }
  }

  async function reopenCard(id: string): Promise<ActionResult> {
    if (refreshedAt === 0) await computeSnapshot(false)
    const outcome = await serial(async (): Promise<ActionResult> => {
      const session = liveSessions.find((s) => s.id === id)
      if (!session) return { ok: false, message: '该对话已关闭或不存在' }
      const nextStore = reopenCardToReview(await loadStore(), session, Date.now())
      await orca.storage.set(STORAGE_REVIEW, nextStore as unknown as JsonValue)
      return { ok: true, message: '已移回待我审查' }
    })
    if (!outcome.ok) return outcome
    const snapshot = await computeSnapshot(true)
    broadcast(snapshot)
    return { ...outcome, snapshot }
  }

  async function markCardReadById(id: string): Promise<ActionResult> {
    if (refreshedAt === 0) await computeSnapshot(false)
    const outcome = await serial(async (): Promise<ActionResult> => {
      const session = liveSessions.find((s) => s.id === id)
      if (!session) return { ok: false, message: '该对话已关闭或不存在' }
      const nextStore = markCardRead(await loadStore(), session, Date.now())
      await orca.storage.set(STORAGE_REVIEW, nextStore as unknown as JsonValue)
      return { ok: true, message: '已标记为已阅' }
    })
    if (!outcome.ok) return outcome
    const snapshot = await computeSnapshot(true)
    broadcast(snapshot)
    return { ...outcome, snapshot }
  }

  async function unreadCardById(id: string): Promise<ActionResult> {
    if (refreshedAt === 0) await computeSnapshot(false)
    const outcome = await serial(async (): Promise<ActionResult> => {
      const session = liveSessions.find((s) => s.id === id)
      if (!session) return { ok: false, message: '该对话已关闭或不存在' }
      const nextStore = unreadCardToReview(await loadStore(), session, Date.now())
      await orca.storage.set(STORAGE_REVIEW, nextStore as unknown as JsonValue)
      return { ok: true, message: '已移回待审查' }
    })
    if (!outcome.ok) return outcome
    const snapshot = await computeSnapshot(true)
    broadcast(snapshot)
    return { ...outcome, snapshot }
  }

  async function openCardSession(id: string): Promise<ActionResult> {
    const session = await requireSession(id)
    if (!session) return { ok: false, message: '该对话已关闭或不存在' }
    const focused = await cli.focusSession(session)
    if (focused.ok) return { ok: true, message: focused.message }
    return { ok: false, message: focused.message || '未能打开该会话' }
  }

  async function replyCard(id: string, text: string): Promise<ActionResult> {
    if (refreshedAt === 0) await computeSnapshot(false)
    const original = liveSessions.find((s) => s.id === id)
    if (!original) return { ok: false, message: '该对话已关闭或不存在' }
    const sent = await cli.sendReply(original, text)
    if (!sent.ok) return { ok: false, message: sent.message }
    const now = Date.now()
    await serial(async () => {
      const nextStore = markCardWorking(await loadStore(), original, now)
      liveSessions = liveSessions.map((s) =>
        s.id === id
          ? {
              ...s,
              rawState: 'working',
              updatedAt: now,
              stateStartedAt: now,
              prompt: text.trim(),
              promptMailType: undefined,
              isAgentLaunchedDelegation: undefined,
              delegatedLaunchTargetSessionId: undefined,
              delegatedReviewerName: undefined
            }
          : s
      )
      await orca.storage.set(STORAGE_REVIEW, nextStore as unknown as JsonValue)
    })
    const snapshot = await computeSnapshot(true)
    broadcast(snapshot)
    return { ok: true, message: sent.message, snapshot }
  }

  async function jumpAndSnapshot(input: JumpInput): Promise<ActionResult> {
    const result = await jump(input)
    if (result.snapshot === undefined && cachedSnapshot) result.snapshot = cachedSnapshot
    return result
  }

  // ── `plus.*`: the new HTML panel features ─────────────────────────────────
  disposables.push(orca.panels.handle('plus.snapshot', async (input) => computeSnapshot(Boolean(input?.force))))
  disposables.push(orca.panels.handle('plus.jump', async (input) => jumpAndSnapshot(input)))
  disposables.push(orca.panels.handle('plus.card.complete', async ({ id }) => completeCard(id)))
  disposables.push(orca.panels.handle('plus.card.markRead', async ({ id }) => markCardReadById(id)))
  disposables.push(orca.panels.handle('plus.card.unread', async ({ id }) => unreadCardById(id)))
  disposables.push(orca.panels.handle('plus.card.detail', async ({ id }) => cli.readLatestReply(id)))
  disposables.push(orca.panels.handle('plus.card.reply', async ({ id, text }) => replyCard(id, text)))
  disposables.push(orca.panels.handle('plus.card.open', async ({ id }) => openCardSession(id)))

  // ── `bots.*`: the ORIGINAL「Bot 指挥台」surface, unchanged so the copied panel keeps working ──
  disposables.push(orca.panels.handle('bots.snapshot', async (input) => (await computeSnapshot(Boolean(input?.force))).bots))
  disposables.push(orca.panels.handle('bots.listChats', async (input) => listBotChats(input)))
  disposables.push(orca.panels.handle('bots.openChat', async (input) => openBotChat(input)))
  disposables.push(orca.panels.handle('bots.openGroupChat', async (input) => openGroupChat(input)))
  disposables.push(
    orca.panels.handle('bots.saveCustomGroups', async (input) => {
      const normalized = normalizeCustomGroups(input?.groups)
      await orca.storage.set(STORAGE_CUSTOM_GROUPS, normalized as unknown as JsonValue)
      if (inFlight) await inFlight.catch(() => undefined)
      const snapshot = (await computeSnapshot(true)).bots
      broadcast(cachedSnapshot as CommandCenterSnapshot)
      // Confirm the save only from a fresh read of our own storage.
      const stored = await orca.storage.get(STORAGE_CUSTOM_GROUPS).catch(() => null)
      return { ok: isDeepStrictEqual(stored, normalized), snapshot }
    })
  )
  disposables.push(orca.panels.handle('bots.floatWindowStatus', async () => ({ connected: false })))
  disposables.push(
    orca.panels.handle('bots.openFloatWindow', async () => ({
      ok: false,
      message: 'Bot 指挥台+ 暂未内置 macOS 小窗，请在右侧边栏使用面板。'
    }))
  )

  // ── Commands / events / polling ───────────────────────────────────────────

  disposables.push(
    orca.commands.register('bot-command-center-plus.refresh', async () => {
      const snapshot = await computeSnapshot(true)
      broadcast(snapshot)
      return `待审查 ${snapshot.counts.review}，进行中 ${snapshot.counts.working}`
    })
  )

  disposables.push(
    orca.events.on('agent.status.changed', (payload) => {
      liveSignals.set(payload.paneKey, {
        workspaceId: payload.workspaceId ?? undefined,
        title: payload.title ?? undefined,
        state: payload.state,
        receivedAt: payload.receivedAt
      })
      scheduleRefresh()
    })
  )

  disposables.push(
    orca.events.on('workspace.changed', (ev) => {
      const next = ev.context?.workspaceId ?? null
      if (next === activeWorkspaceId) return
      activeWorkspaceId = next
      focusedWorkspace = ev.context?.displayName || null
      scheduleRefresh()
    })
  )

  disposables.push(
    orca.settings.onDidChange(() => {
      scheduleRefresh()
    })
  )

  disposables.push(
    orca.storage.onDidChange(({ key }) => {
      if (key === STORAGE_CUSTOM_GROUPS) scheduleRefresh()
    })
  )

  async function restartPolling(): Promise<void> {
    if (pollTimer) {
      clearInterval(pollTimer)
      pollTimer = null
    }
    if (!enablePolling || disposed) return
    let intervalSec = DEFAULT_REFRESH_SEC
    try {
      const val = await orca.settings.get('refreshIntervalSec')
      if (typeof val === 'number' && Number.isFinite(val) && val >= 5 && val <= 300) intervalSec = Math.round(val)
    } catch {
      // Use default interval.
    }
    pollTimer = setInterval(() => {
      void computeSnapshot(true).then(broadcast)
    }, intervalSec * 1000)
    if (typeof pollTimer.unref === 'function') pollTimer.unref()
  }

  activeCleanup = () => {
    disposed = true
    if (debounceTimer) {
      clearTimeout(debounceTimer)
      debounceTimer = null
    }
    if (pollTimer) {
      clearInterval(pollTimer)
      pollTimer = null
    }
    for (const d of disposables) {
      try {
        d.dispose()
      } catch {
        // Ignore cleanup errors.
      }
    }
  }

  if (enablePolling) {
    void computeSnapshot(true).then(broadcast)
    void restartPolling()
  }
}

function extractScoped(stats: Record<string, { reviewCount: number; sessionCount: number }>, prefix: string) {
  const out: Record<string, { reviewCount: number; sessionCount: number }> = {}
  for (const [key, value] of Object.entries(stats)) {
    if (key.startsWith(prefix)) out[key.slice(prefix.length)] = value
  }
  return out
}

export default function activate(orca: OrcaWorkerApi): void {
  activateWithDeps(orca)
}

export async function deactivate(): Promise<void> {
  if (activeCleanup) {
    const cleanup = activeCleanup
    activeCleanup = null
    cleanup()
  }
}

// Test hook: inject an adapter so unit tests / `plugin check` never spawn a real CLI.
export function __setCliAdapterForTests(adapter: OrcaCliAdapter | null): void {
  injectedDeps = { ...injectedDeps, ...(adapter ? { cli: adapter } : {}) }
  if (!adapter) {
    const { cli: _drop, ...rest } = injectedDeps
    void _drop
    injectedDeps = rest
  }
}

let injectedDeps: Partial<WorkerDeps> = {}

/** Test hook: override worker dependencies (CLI readers, `now`, adapter) so tests are deterministic. */
export function __setDepsForTests(deps: Partial<WorkerDeps> | null): void {
  injectedDeps = deps ?? {}
}

// Re-export for tests that want to construct a snapshot without activate().
export {
  countStatuses,
  inferBotStatus,
  findBotHomeFolderWorkspaceId,
  isWorkspaceHidden
}
