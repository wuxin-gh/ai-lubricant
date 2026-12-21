# capy-agent — Orca 里的 Capy 客户端 / agent

让 **Orca 控制 capy**：Orca 把 capy 当一个编码 agent 用——启动它、下 prompt、看它工作、看输出、后续继续问；capy 云端自带模型，本机通过设备隧道执行云端下发的 bash / 文件指令。

它**是 capy 客户端**：直接说 capy 原生协议（登录串 → Clerk 换票 → 设备码配对 → WSS 隧道 → `createJam` → 原生 SSE 收流），不经 OpenAI、不加网关、不借别的 agent。

## 它怎么被 Orca 无损接进去（借 `devin`，说 ACP 协议，原生 chat 面板 + 模型选择器）

Orca 的 agent 是**内置白名单**，靠「PATH 上有没有它的 `detectCmd`」判定是否安装。其中 chat 型 agent（claude/codex/gemini/**devin**…）的新会话要**选模型**。取证 + 装真 devin 实测后发现：**Orca 启动 devin 的命令是 `devin acp --process-model in-process`**，走 **ACP**（Agent Client Protocol），stdio 上跑 newline 分隔的 JSON-RPC；模型目录来自 ACP **`session/new` 响应的 `configOptions`**（`category:"model"` 的 select 项）。真 devin 未登录时该项 `options:[]`，Orca 就显示「模型尚未加载」。

所以我们的 capy CLI 增加一个 **ACP 服务端**（`acp.ts`），复用已有 capy 对话内核：

- `initialize` / `session/new`：应答握手，并把 capy 云端 `fetchModels()` 的结果填进 `configOptions` 的 model 项 → **Orca 原生模型选择器显示 capy 云端模型**，不再「尚未加载」。
- `session/prompt`：跑一次 capy 对话（createJam → 原生 SSE），把流式增量转成 `agent_message_chunk` 通知 → **Orca 原生 chat 面板渲染回复**。
- `session/set_config_option` / `session/set_model` / `session/cancel` / `authenticate` 一并实现。

```sh
sh integrations/orca/capy-agent/install.sh          # 软链 /usr/local/bin/devin -> capy-agent.mjs
orca agent installed --json                          # 列表出现 "devin"，无需改任何设置
```

之后 Orca 里 `+` 菜单选 **Devin** → 启动 `devin acp --process-model in-process` = `capy-agent`（ACP 模式），模型选择器显示 capy 模型，prompt 走原生 chat 面板。

> 借 `devin` 因为它是 chat 型、契约最简（ACP + `--permission-mode bypass --respect-workspace-trust false`），且本机未装。换别的 chat 型 id 需对齐其 ACP/启动参数，终端型 id（trae 等）则不触发模型选择（但也没有 chat 面板）。`sh install.sh <id>` 可换。

## 两种运行模式

| 子命令 | 模式 | Orca 里何时用 |
|---|---|---|
| （默认） | 终端模式：argv prompt + stdin 追问 | 终端型 agent（trae 等），无模型选择器 |
| `acp` | ACP 模式：stdio JSON-RPC | chat 型 agent（devin），带模型选择器 + 原生 chat 面板 |

launcher（`capy-agent.mjs`）看到 `acp` 子命令自动路由到 `acp.ts`，其余走 `cli.ts`。

## 首次使用（配一次 capy 账号）

capy 客户端需要一份登录凭据。任选其一：

- **环境变量**：`CAPY_LOGIN='<Copy all as cURL 整段>' capy-agent -- <prompt>`
- **配置文件**：写 `~/.capy-agent/config.json`：
  ```json
  { "login": "<Copy all as cURL 整段>", "model": "particle/particle-1", "capability": "files", "worktreeBase": "~/.capy/worktrees", "deviceName": "" }
  ```

首次运行会自动：换票 → 选组织 → 签发 `capy_` key → 设备码配对 → 建隧道，把凭据存到 `~/.capy-agent/credentials.json`（0600），后续直接复用；令牌被拒时自动重新配对。未配置时 ACP 仍会应答握手（与真 devin 未登录行为一致），模型列表为空，prompt 会回一段配置指引。

## 能力档（`capability` / `CAPY_CAPABILITY`）

| 档 | 行为 |
|---|---|
| `off` | 只建隧道、收对话，**拒绝一切**机器指令 |
| `files`（默认） | 只允许工作区内文件读写、worktree，**不执行 bash** |
| `full` | 额外允许云端 bash，以本机用户权限执行（等同 Capy 桌面端，注意风险） |

工作区根 `worktreeBase`（默认 `~/.capy/worktrees`）是所有文件指令的约束边界：相对路径解析在根内、软链不得逃逸、写软链目标拒绝（与上游一致）。

## 模型

模型来自 **capy 云端**。ACP 模式下 `session/new` 的 model 选项用 `fetchModels()` 填充（Capy App `/models` 带价优先，退公共 `/api/v1/models`，ADS 免费模型优先）；在 Orca 里选模型会经 `session/set_config_option` / `session/set_model` 写回，该轮用所选模型。命令行模式不指定时取第一个免费模型。

## 与设备插件的关系

`../capy/` 里的 Orca 插件（`Capy Devices`）是**配对/管理**界面（可视化配对多台设备、看隧道状态、看执行记录）。本 `capy-agent` 复用同一份协议代码（`../capy/src/login.ts`、`device.ts`、`chat.ts`、`machine-handlers.ts`、`machine-path.ts`），是**被 Orca 当 agent 启动、执行对话与指令**的那一端。两者可共用一台已配对设备。

## 开发 / 测试

```sh
node test-acp.ts        # ACP 协议层测试（握手、模型目录、流式、配置写回、取消）
node test-chat.ts       # chat 运行时对 mock Capy App API + 原生 SSE 的端到端测试
node cli.ts --help      # CLI 自检
```

### 调试日志

ACP 模式会把每一件事写进 `~/.capy-agent/acp.log`（4MB 自动轮转）：

- `[launcher]`：Orca 启动我们的**精确 argv**、cwd、HOME
- `=== startAcp ===` + `models loaded`：模型目录拉取结果（个数/id）
- `<-` / `->`：Orca 经 stdio 发来的每条 JSON-RPC 请求、我们回的每条响应/通知
- `runPrompt start` / `threadId` / `runPrompt done`：对话与 Capy jam 线程
- `[capy] ...`：stderr 日志的副本（配对/隧道/模型失败原因）

排查 Orca「模型尚未加载」时：重启 Orca → 新建一次 Devin 会话 → `tail -100 ~/.capy-agent/acp.log`，即可看到 Orca 是否真的启动了我们、发了什么、我们回了什么、模型列表是不是空。

## 文件

| 文件 | 作用 |
|---|---|
| `acp.ts` | ACP 服务端（stdio JSON-RPC；`session/new` 报模型、`session/prompt` 流式对话） |
| `acp-log.ts` | ACP 调试日志（写 `~/.capy-agent/acp.log`） |
| `cli.ts` | 终端模式入口：参数解析、配对、隧道、多轮对话、输出 |
| `shared.ts` | 两种模式共用的配置 / 凭据 / 配对 / 隧道连接 |
| `check-device.ts` | 诊断脚本：用登录串查云端 `/orgs/{org}/devices` 列出设备在线状态 |
| `capy-agent.mjs` | 可移植 launcher（按 `acp` 子命令路由到 acp.ts / cli.ts） |
| `install.sh` | 把 launcher 软链到 PATH（默认 `devin`） |
| `test-acp.ts` | ACP 协议层测试 |
| `test-chat.ts` | chat 运行时 mock 端到端测试 |

协议实现（登录/隧道/执行/聊天）都在 `../capy/src/`。
