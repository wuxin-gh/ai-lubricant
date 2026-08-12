import {
  Bot,
  Brain,
  Braces,
  Cloud,
  Code2,
  Cpu,
  Database,
  Flame,
  Globe2,
  Layers,
  MessageSquare,
  Rocket,
  Server,
  Sparkles,
  Terminal,
  Wand2,
} from "lucide-react"

const ICONS: Record<string, typeof Bot> = {
  bot: Bot,
  brain: Brain,
  cloud: Cloud,
  code: Code2,
  cpu: Cpu,
  database: Database,
  flame: Flame,
  globe: Globe2,
  layers: Layers,
  message: MessageSquare,
  rocket: Rocket,
  server: Server,
  sparkles: Sparkles,
  terminal: Terminal,
  wand: Wand2,
  json: Braces,
}

const PROTOCOL_ICONS: Record<string, string> = {
  openai: "bot",
  anthropic: "brain",
  gemini: "sparkles",
  responses: "json",
}

const BUILTIN_ICONS: Record<string, string> = {
  "kimi-ai": "message",
  cloudflare: "cloud",
  "mimocode-free": "cpu",
  copilot: "code",
  codex: "terminal",
  qwen: "message",
  xiaomi: "sparkles",
  eaichat: "message",
  jiekou: "layers",
  puter: "cloud",
  gemini: "sparkles",
  tabbit: "wand",
  codebuddy: "code",
}


export function channelIconKey(input: {
  icon?: string | null
  builtin_type?: string | null
  id?: string | null
  category?: string | null
  protocols?: string[]
}): string {
  if (input.icon && ICONS[input.icon]) return input.icon
  const builtin = (input.builtin_type || "").trim().toLowerCase()
  if (builtin && BUILTIN_ICONS[builtin]) return BUILTIN_ICONS[builtin]
  const id = (input.id || "").trim().toLowerCase()
  if (id && BUILTIN_ICONS[id]) return BUILTIN_ICONS[id]
  const protocol = (input.protocols?.[0] || "").trim().toLowerCase()
  if (protocol && PROTOCOL_ICONS[protocol]) return PROTOCOL_ICONS[protocol]
  const category = (input.category || "").trim().toLowerCase()
  if (category.includes("image")) return "wand"
  if (category.includes("video")) return "rocket"
  if (category.includes("语音")) return "message"
  return "server"
}

export function ChannelIcon(props: { name?: string | null; className?: string }) {
  const Icon = ICONS[props.name || ""] || Server
  return <Icon className={props.className} />
}
