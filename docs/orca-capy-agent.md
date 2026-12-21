# Orca 接入 Capy：agent 客户端（无损扩展）

> 目标：让 Orca **控制** capy——把 capy 当一个编码 agent 用（启动、下 prompt、看状态/输出、继续追问），capy 云端自带模型，本机通过设备隧道执行云端下发的 bash/文件指令。
> 状态：capy agent CLI 已实现并离线验证（47+ 项测试 + mock 端到端），Orca 识别/启动/注入/状态已实测走通，真机对话未验证（需真实 capy 账号）。

## 1. 关键结论：Orca 认 agent 的机制（2026-12-16 内部取证）

1. Orca 的 agent 是**内置白名单**（`TUI_AGENT_CONFIG_SOURCE`，47 个 id），识别条件 = id 在内置清单 + 运行时 PATH 上存在它的 `detectCmd` 可执行文件。
2. **没有「注册新 agent id」的公开扩展点**：插件 `contributes.agentHarnesses` 预留且强制为空；`customTuiAgents`、ACP（Agent Client Protocol）、`ORCA_CUSTOM_AGENT_ADAPTERS` 都在 Orca 官方**未合并**的 PR/Issue 里（见 §3）。
3. 当前版本（1.4.312）**唯一无损机制 = `agentCmdOverrides`**：`GlobalSettings` 里的 `{ "<内置agentId>": "<命令>" }`，启动该 agent 时用自定义命令替换内置命令，**完整保留**其状态钩子 / prompt 注入 / 会话恢复。它存在**用户数据** `profile-state.db`（非应用包），**升级不丢、可删可逆**，不碰 Orca 核心。设置入口：`Settings → Agents → 某 agent → Command`（AgentsPane 的 `case 'command'` reducer 落 `agentCmdOverrides[agent]`）。

## 2. 落地（无损接法：借 chat 型 `devin`，实现 ACP 协议）

- **capy agent CLI**：`integrations/orca/capy-agent/`，说 capy 原生协议（登录串 → Clerk 换票 → 设备码配对 → WSS 隧道 → `createJam` → 原生 SSE），复用 `../capy/src/` 协议代码，不经 OpenAI、不加网关。
- **Orca 对 devin 的真实调用（2026-12-17 取证 + 装真 devin 实测）**：启动命令是 `devin acp --process-model in-process`，走 **ACP（Agent Client Protocol）**——stdio 上 newline 分隔的 JSON-RPC 2.0（非 Content-Length 帧）。握手：`initialize` → `session/new`（返回 `sessionId` / `modes` / `configOptions`）→ `session/prompt`（发 `session/update` 通知：`agent_message_chunk` / `tool_call` / `plan` / `config_option_update` …）。
- **「模型尚未加载」的根因**：devin 的 spec 是 `modelDiscovery:{kind:'session', listingNamesConfiguredModel:false}`——模型目录来自 `session/new` 响应 `configOptions` 里 `category:"model"`（或 `id:"model"`）的 `select` 项（Orca 取模型用 `Ba(configOptions,'model')`）。真 devin **未登录**时该项 `options:[]`，Orca 就显示 `agentPicker.catalogNotLoaded`；登录后 devin 才会在 `configOptions.model.options` 里列出模型。
- **落地 = capy CLI 实现 ACP 服务端**（`acp.ts`）：
  - `session/new` 用 `fetchModels()` 把 **capy 云端模型**填进 `configOptions.model.options` → Orca 原生模型选择器显示 capy 模型（不再「尚未加载」）。
  - `session/prompt` 跑 capy 对话（createJam → 原生 SSE），把流式增量转成 `agent_message_chunk` 通知 → Orca 原生 chat 面板渲染回复。
  - 另实现 `session/set_config_option` / `session/set_model` / `session/cancel` / `authenticate`。
- **接入 = 让安装检测认出**：`install.sh` 把 launcher 软链成 `devin`（其 `detectCmd`）到 `/usr/local/bin`。Orca 扫 PATH 见到 `devin` → 判定已安装，`+` 菜单出现 **Devin**，选中即启动 `devin acp ...` = 我们的 ACP 服务端。**不改设置、不拖升级、可逆**。launcher 按 `acp` 子命令路由到 `acp.ts`（终端模式仍走 `cli.ts`，兼容终端型 agent）。
- **实测（未登录态）**：`orca agent installed` 出现 `devin`；用 Orca 同款命令 `/usr/local/bin/devin acp --process-model in-process` 启动，`initialize` 返回 `protocolVersion:1`，`session/new` 返回 `modes{currentModeId,availableModes:[{id,name}]}` + `configOptions`（含 model select）；未配账号时握手照常应答（与真 devin 未登录行为一致），prompt 回配置指引。协议层单测 `test-acp.ts` ALL PASS。**真机对话需真实 capy 登录串**。
- **「模型尚未加载」的真正卡点（2026-12-17 日志实锤）：两套凭据存储没打通**。Orca 日志 `~/.capy-agent/acp.log` 显示 Orca 确实启动了我们的 ACP（`[launcher] argv=["acp",...]`，回了 `initialize`），但 `hasLogin:false`。因为：插件在 Orca 里配对 → 存进 Orca 加密 secret store（只存 `orgId/deviceId/name/token`）；而 Orca 启动的 ACP CLI 只读 `~/.capy-agent/credentials.json`（那时不存在）→ 无登录 → 拉不到模型 → `configOptions.model.options:[]` → Orca 显示未加载。
  - **修复**：插件配对（登录串路径）时，除了存 Orca secret，也把 CLI 需要的完整凭据（`clientJwt/sessionId/orgId/capyApiKey/accountId/deviceId/deviceToken/deviceName`）写到 `~/.capy-agent/credentials.json`（0600）——见 `src/cli-credentials.ts` + `worker.ts` 的 `pair()`，`pairDevice` 现在一并返回 `clientJwt/sessionId/capyApiKey/accountId`。
  - **注意**：`capyApiKey` 只能从登录串派生，设备 token（import 模式）换不出来 → **已用 import 模式配过的，需用登录串重新配对一次**（或手写 `~/.capy-agent/credentials.json`），ACP 才能拿到登录。
- **调试日志**：ACP 模式把启动 argv、模型加载、收发报文、报错、prompt 线程全写进 `~/.capy-agent/acp.log`（4MB 轮转）。排查时重启 Orca → 新建一次 Devin 会话 → `tail -100 ~/.capy-agent/acp.log`。
- **性能（已修）**：`desktopUserAgent()` 的**负缓存曾失效**——探测失败时只设了时间戳但 `desktopVersion` 仍为 null，导致 `appHeaders` 在**每个** `appRequest`（mintJwt/`/me`/`/models`）都重新去抓下载页（每次最多 1.5s），模型列表与聊天因此很慢。现改为成功缓存 24h、失败缓存 5min（`desktopProbed` 标志），一次探测后不再重复。
- **真 devin 对照（装真 devin v3000.17.20 实测）**：真 devin 的 `session/new` 结构与我们的实现一致（`modes` + `configOptions` 里 `category:"model"` 的 select，未登录时 `options:[]`）；它**强制要求 `mcpServers` 字段**（缺则 `-32602`），未知方法 `-32601`，未知 session prompt 报 `-32016 Session not found`。→ 「模型尚未加载」在真 devin 未登录时同样发生，根因就是模型选项为空，与协议无关。
- **最后一个坑（Orca 模型发现要求 `sessionCapabilities.delete`）**：Orca 的 session 型模型发现（`Kgt`）在 `initialize` 后有一道硬检查——`agentCapabilities.sessionCapabilities.delete` 必须存在（否则抛 `cannot delete a session, so it lists its models only in chats`，**根本不会发 `session/new`** → 模型永远空）。真 devin 的 `initialize` 确实带了 `sessionCapabilities:{delete:{}, list:{}, close:{}}`。我们在 `initialize` 补上了 `sessionCapabilities:{delete:{}}` 并实现了 `session/delete`。修复后实测：`initialize`→有 delete，`session/new`→74 个 capy 云端模型（免费优先）。
- **模型列表稳定性（2026-12-17 再修）**：早先 `session/new` 把 74 个模型（含付费/地区锁）全列出来，并硬编码两个 `*-ads` 免费模型。Capy 会轮换/地区锁 ads 模型 → 模型列表随时间变、选中后 `HTTP 400`。现在 `fetchModels` **只保留免费模型**：`ads === true`（`*-ads` 广告支持）或**倍率为 0**（`pricing 0/0`，按 spec 公式）的模型，剔除 `unavailable`/`byok`。按 id 排序稳定，失效的旧选择会被 `set_config_option` 忽略并回退默认。当前账号实测免费列表：`zai/glm-5.3-flash-ads`、`deepseek/deepseek-v4.1-flash-ads`、`particle/particle-1`。
- **会话绑定与限流（2026-12-18 修正）**：绑定键是 **Orca sessionId**（一个 Orca 会话 = 一个 Capy jam；一个工作区可有多个会话，各自独立 jam）。同一 sid 的多次 `session/prompt` 复用同一 jam（第 2 轮起 `POST /jams/{id}/message` 追加），不重复建会话。**注意**：曾错误地按 cwd 绑定（把一个工作区的多个会话混成一个 jam），已回退。`session/threadId` 会持久化到 `~/.capy-agent/sessions/<sid>.json`，进程重启 `session/load` 可续。建会话被限流（HTTP 400 空体）时内部指数退避重试（≈2 分钟封顶），耗尽给中文提示、不暴露 429。插件侧每小时定时清理过期会话 + 面板「清空暂停的会话」按钮。
- **限流重试不暴露 429**：`withRateLimitRetry` 内部消化 400-空体/429（指数退避 1.5s×6），耗尽后抛 `upstream_transient`（无 429 状态码，避免 Orca 对 429 自动重试）；ACP 侧只回 `end_turn` + 可读文本。
- **配账号**：`CAPY_LOGIN` 或 `~/.capy-agent/config.json`；能力档 `off/files/full`，工作区 `~/.capy/worktrees`。
- **与设备插件（关键分工）**：`integrations/orca/capy/`（插件 `Capy Devices`）**持有设备隧道**、执行云端下发的 bash/文件机器 RPC、维持设备在线；`capy-agent`（ACP）是**纯聊天客户端**（mintJwt + 拉模型目录 + createJam + SSE），**不自己连隧道**。原因：同一设备 token 只允许**一条**隧道连接，两个进程都连会互相`4002 displaced`（表现为「Capy 设备隧道连接失败」+ 无限重连）。jam 请求体带 `deviceId`，Capy 会把会话路由到插件持有的那条隧道，由插件执行指令。
  - 因此 `capability` 设置（`off/files/full`）在**插件**里控制，ACP 不需要重复设。
- **备选（终端型）**：若不用 ACP，可借终端型内置 agent `trae`（`install.sh traecli`），无模型选择器、argv 注入，但**没有 chat 面板**——不如 ACP 完整。

## 3. 上游进展（GitHub stablyai/orca，均未合并）

| 编号 | 内容 |
|---|---|
| PR #47662 | custom agents backed by an installed agent（`customTuiAgents`，Settings→Agents 命名条目） |
| PR #49643 / #59604 | custom ACP agents / Custom ACP agent（跑 ACP 协议的 agent 直接进 native chat） |
| Issue #37842 | host-configured ACP adapters（`ORCA_CUSTOM_AGENT_ADAPTERS`） |
| Issue #40889 / #59547 | plugin `contributes.agentHarnesses`（插件无法给 agent 加 chat 面） |
| Issue #36718 / #70673 | Support for Custom Agents / User-definable custom agents（总需求） |

结论：原生 chat 面板 + 全新 agent id 要等上述 PR 合并（ACP 是官方方向）。在那之前，`agentCmdOverrides` 是唯一的无损路径，代价是 capy 显示为所挂靠的内置 id（如 devin）。未来 ACP 线合后，同样的 capy 客户端若实现 ACP 即可原生升级。