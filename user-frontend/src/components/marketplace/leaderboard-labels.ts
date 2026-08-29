/**
 * 外部榜单的共享标签与选项常量。
 *
 * 容器/草稿视图/已发布视图/详情抽屉四处都要渲染同一套中文标签，抽出来避免各写一份
 * 之后漂移（比如详情里显示「MCP」而卡片显示「mcp」）。
 */

/** 我们市场的四种安装形态。board 是「主题」，这里是「安装形态」，两者不等价。 */
export const MODULE_LABELS: Record<string, string> = {
  mcp: "MCP",
  skill: "Skill",
  prompt: "提示词",
  plugin: "插件",
}

/** 运营标签。用于管理端识别条目性质 + 用户侧发现视图展示，不参与安装逻辑。
 *
 * 三个预置值各自的实际用处：
 * - ``directory_list``：这条是 awesome 清单/目录，不是可装物（同步时自动打，并置仅浏览）
 * - ``needs_credentials``：装了还得自己配 API key 之类的凭据，用户侧提前提醒
 * - ``needs_launch_spec``：MCP 条目上游没给启动命令/地址，待补（补完翻成 filled 徽标）
 */
export const LABEL_TEXT: Record<string, string> = {
  directory_list: "目录列表",
  needs_credentials: "需配凭据",
  needs_launch_spec: "待补启动方式",
}

/** 运营标签的用途说明，编辑弹窗里以问号 tooltip 显示。 */
export const LABEL_HINTS: Record<string, string> = {
  directory_list: "这条是 awesome 清单/目录，不是可安装物",
  needs_credentials: "装完还需用户自备 API key 等凭据",
  needs_launch_spec: "MCP 启动命令/地址上游未给，待补",
}

/** 详情里可勾选的运营标签（与后端 marketplace_leaderboard_store 的常量对齐）。 */
export const CURATED_LABELS = ["directory_list", "needs_credentials", "needs_launch_spec"] as const

/** 上游榜单。与后端 leaderboard_sync.BOARD_FILES 的键一一对应。 */
export const BOARD_LABELS: Record<string, string> = {
  skills: "Skills 榜",
  mcp: "MCP 榜",
  prompts: "提示词榜",
  frameworks: "开发框架榜",
  research: "研究程序榜",
}

/** 配置里可多选的榜单，顺序即展示顺序。 */
export const ALL_BOARDS = ["skills", "mcp", "prompts", "frameworks", "research"] as const

/** 同步间隔档位（小时）。后端上下限 1–720，这里只给常用档，避免手输越界。 */
export const INTERVAL_OPTIONS = [
  { value: 1, label: "每小时" },
  { value: 6, label: "每 6 小时" },
  { value: 12, label: "每 12 小时" },
  { value: 24, label: "每天" },
  { value: 48, label: "每 2 天" },
  { value: 168, label: "每周" },
] as const

/** MCP 远程启动方式的合法 transport（与后端 _ALLOWED_TRANSPORTS 对齐）。 */
export const LAUNCH_TRANSPORTS = ["sse", "streamable-http"] as const
