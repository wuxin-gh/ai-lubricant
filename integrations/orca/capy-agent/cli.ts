// capy-agent — the Capy agent CLI that Orca launches as a coding agent.
//
// It IS the Capy client: it speaks Capy's own protocol (login -> Clerk JWT -> device
// tunnel -> createJam -> native SSE) and executes the machine RPCs the Capy cloud agent
// sends down the tunnel (bash / file / worktree, via the shared machine-handlers).
//
// Two entry modes, both served by this file / acp.ts:
//   * terminal mode (default): reads an argv prompt (after `--`), then follows up on
//     stdin lines — what Orca's terminal-type agents (e.g. trae) drive.
//   * ACP mode (`acp` subcommand): speaks the Agent Client Protocol over stdio — what
//     Orca's chat-type agents (devin: `devin acp --process-model in-process`) drive.
//     That gives Orca the native chat panel + model picker (models come from Capy).
//
// Config (first match wins):
//   ~/.capy-agent/config.json      { login, model, capability, worktreeBase, deviceName }
//   env CAPY_LOGIN / CAPY_MODEL / CAPY_CAPABILITY / CAPY_WORKTREE_BASE / CAPY_DEVICE_NAME
// Paired credentials are cached at ~/.capy-agent/credentials.json (0600).
import readline from 'node:readline'
import { mintJwt, fetchModels, CapyError } from '../capy/src/login.ts'
import { runTurn, type ChatMessage } from '../capy/src/chat.ts'
import {
  loadConfig,
  applyFlags,
  ensureCredentials,
  connectWithRetry,
  log,
  type Config,
} from './shared.ts'

/** Split argv into a prompt and flag overrides, for whatever agent contract Orca drives us with. */
function parseArgs(argv: string[]): { prompt: string; showHelp: boolean; flags: Record<string, string> } {
  const flags: Record<string, string> = {}
  const rest: string[] = []
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i]
    const isFlag = /^--([a-z-]+)$/u.exec(arg)
    if (isFlag && ['login', 'model', 'capability', 'worktree-base', 'device-name'].includes(isFlag[1])) {
      flags[isFlag[1]] = argv[i + 1] ?? ''
      i += 1
      continue
    }
    rest.push(arg)
  }
  const separator = rest.indexOf('--')
  const prompt = separator !== -1
    ? rest.slice(separator + 1).join(' ').trim()
    : rest.filter((a) => !a.startsWith('-') && !a.startsWith('acp')).join(' ').trim()
  return { prompt, showHelp: argv.includes('--help') || argv.includes('-h'), flags }
}

async function main(): Promise<number> {
  const parsed = parseArgs(process.argv.slice(2))
  const { prompt, showHelp } = parsed
  if (showHelp) {
    process.stdout.write([
      'capy-agent — Capy agent CLI for Orca',
      '',
      'Usage: node cli.ts [--login <blob>] [--model <id>] [--capability off|files|full]',
      '                  [--worktree-base <dir>] [--device-name <name>] [-- <prompt>]',
      '       node cli.ts acp            # ACP mode (Orca chat agents, e.g. devin)',
      '',
      'Config: ~/.capy-agent/config.json { login, model, capability, worktreeBase, deviceName }',
      'Env:    CAPY_LOGIN, CAPY_MODEL, CAPY_CAPABILITY, CAPY_WORKTREE_BASE, CAPY_DEVICE_NAME',
      'Creds:  ~/.capy-agent/credentials.json (paired device, created on first run)',
      '',
    ].join('\n'))
    return 0
  }

  const config: Config = applyFlags(loadConfig(), parsed.flags)
  let credentials = await ensureCredentials(config)
  const connected = await connectWithRetry(config, credentials)
  let device = connected.device
  credentials = connected.credentials

  const history: ChatMessage[] = []
  let model = config.model
  if (!model) {
    const rows = await fetchModels((await mintJwt(credentials.clientJwt, credentials.sessionId)), credentials.capyApiKey)
    const free = rows.find((row) => row.id === 'particle/particle-1')
      ?? rows.find((row) => !row.id.endsWith('-ads'))
      ?? rows[0]
    if (!free) throw new CapyError('upstream_error', 'Capy 模型目录为空')
    model = free.id
    log(`未指定模型，使用 ${model}`)
  }
  log(`模型：${model} · 能力档：${config.capability} · 工作区：${config.worktreeBase}`)

  const turn = async (text: string): Promise<void> => {
    const trimmed = text.trim()
    if (!trimmed) return
    history.push({ role: 'user', content: trimmed })
    const jwt = await mintJwt(credentials.clientJwt, credentials.sessionId)
    let wrote = false
    const result = await runTurn(
      {
        jwt,
        orgId: credentials.orgId,
        deviceId: credentials.deviceId,
        capyApiKey: credentials.capyApiKey,
        model,
      },
      history,
      (delta) => {
        wrote = true
        process.stdout.write(delta)
      },
    )
    if (!wrote && result.text) process.stdout.write(result.text)
    process.stdout.write('\n')
    history.push({ role: 'assistant', content: result.text })
  }

  const shutdown = (): void => {
    device.close()
    process.exit(0)
  }
  process.on('SIGINT', shutdown)
  process.on('SIGTERM', shutdown)

  try {
    if (prompt) await turn(prompt)
  } catch (error) {
    log(`失败：${error instanceof Error ? error.message : String(error)}`)
    device.close()
    return 1
  }

  // Follow-up prompts: `orca agent send` types a line into this terminal.
  const rl = readline.createInterface({ input: process.stdin, output: process.stdout, terminal: false })
  for await (const line of rl) {
    try {
      await turn(line)
    } catch (error) {
      log(`失败：${error instanceof Error ? error.message : String(error)}`)
    }
  }
  device.close()
  return 0
}

main().then((code) => process.exit(code)).catch((error) => {
  log(`启动失败：${error instanceof Error ? error.message : String(error)}`)
  process.exit(1)
})
