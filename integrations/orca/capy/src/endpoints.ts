// Capy endpoints and constants, mirrored from the channel spec
// (specs/channels/capy_code_channel.py) and the upstream headless device
// (baiz329/magpie-capy-server src/adapters/capy/endpoints.ts).
//
// Base URLs can be overridden through env vars for tests and self-hosted deployments;
// defaults are the public Capy endpoints.
const env = process.env
export const CAPY_ORIGIN = env.CAPY_ORIGIN ?? 'https://capy.ai'
export const CAPY_FAPI = env.CAPY_FAPI ?? 'https://clerk.capy.ai'
export const CAPY_APP = env.CAPY_APP ?? 'https://api.capy.ai/app'
export const CAPY_PUBLIC = env.CAPY_PUBLIC ?? 'https://api.capy.ai/api/v1'
export const CAPY_APP_ORIGIN = env.CAPY_APP_ORIGIN ?? 'capy://app'
export const DEVICE_TUNNEL = env.CAPY_DEVICE_TUNNEL ?? 'wss://device-tunnel-production.cloud.capy.ai/tunnel'
export const CONTRACT_VERSION = 2
export const CAPY_DOWNLOAD_URL = env.CAPY_DOWNLOAD_URL ?? 'https://capy.ai/download'
export const FALLBACK_DESKTOP_VERSION = '0.9.2'
export const DESKTOP_CHROME_VERSION = '156.0.8078.80'
export const DESKTOP_ELECTRON_VERSION = '45.2.3'
export const CLIENT_FEATURES_BASE = 'message-edit,visual'

/**
 * Ads-supported free models. Capy's App `/models` no longer lists them, but they are real
 * chat models (`<model>-ads`) and the account's own preference can point at one. They are
 * free because they are ad-supported (ads === true). Kept alongside the "multiplier == 0"
 * free models so the picker shows every free choice the account can use.
 */
export const ADS_MODEL_IDS = new Set<string>(['zai/glm-5.3-flash-ads', 'deepseek/deepseek-v4.1-flash-ads'])
export const FREE_MODEL_IDS = new Set<string>([
  'particle/particle-1',
  'zai/glm-5.3-flash-ads',
  'deepseek/deepseek-v4.1-flash-ads',
])
export const EXTRA_FREE_MODELS = [
  {
    id: 'zai/glm-5.3-flash-ads',
    name: 'GLM-5.3-Flash (Free with ads)',
    reasoningModes: ['low', 'high', 'max'],
    pricing: { input: 0, output: 0, cacheRead: 0 },
    ads: true,
  },
  {
    id: 'deepseek/deepseek-v4.1-flash-ads',
    name: 'DeepSeek V4.1 Flash (Free with ads)',
    reasoningModes: ['none', 'low', 'high', 'max'],
    pricing: { input: 0, output: 0, cacheRead: 0 },
    ads: true,
  },
] as const

export const REASONING_MODES = ['none', 'instant', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'] as const

/** Capy's own single-message guard (the message is folded into one prompt). */
export const PROMPT_CHAR_LIMIT = 1_000_000
export const JAM_TIMEOUT_S = 60


/** Headers that name which jam a machine RPC belongs to. */
export const WORKTREE_ROOT_HEADERS = ['x-capy-jam-id', 'x-capy-thread-id'] as const

export const HEADLESS_NAME = 'orca-headless'
export const READY_TIMEOUT_MS = 15_000
export const CONNECT_ATTEMPTS = 3
export const CONNECT_BACKOFF_MS = 800
export const STREAM_IDLE_TIMEOUT_MS = 60_000
export const MAX_STREAM_BYTES = 32 * 1024 * 1024
export const MAX_CONCURRENT_STREAMS = 16
export const MAX_READ_BYTES = 8 * 1024 * 1024
export const BASH_OUTPUT_LIMIT = 4 * 1024 * 1024
export const AUDIT_COMMAND_LIMIT = 200
export const JAM_ROOT_TTL_MS = 30 * 60_000
export const JAM_ROOT_CAPACITY = 64

/** Close codes that mean the device token is no longer accepted. */
export const REJECT_CLOSE_CODES = [4001, 4003, 4401, 4403]
export const REJECT_REASON_RE = /auth|token|unauthor|forbidden/iu
