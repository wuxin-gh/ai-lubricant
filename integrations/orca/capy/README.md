# Orca Capy Device 客户端

一个 Orca 插件，把本机接进 **Capy 的设备隧道**：Capy 云端的 agent（自带模型）通过
`wss://device-tunnel-production.cloud.capy.ai/tunnel` 把 bash 命令和文件读写请求下发到这台
机器，由本机执行——和 Capy 桌面端的角色一样，但跑在 Orca 里、无头常驻。

- 角色：**客户端/执行端**。模型在 Capy 云端，本机只负责执行，不需要配置任何模型。
- 通道：与渠道 spec `specs/channels/capy_code_channel.py` 是同一协议的两个侧面——
  spec 是平台侧（建 jam、收流），本插件是设备侧（接隧道、执行机器 RPC）。
- 多设备：**可以配对多台**（多个 Capy 账号/多台机器身份）。每台设备一条独立隧道、
  独立工作区目录、独立状态与活动记录，面板里列表管理、点选查看。
- 协议：忠实移植上游 `baiz329/magpie-capy-server` 的无头设备实现
  （`src/adapters/capy/device-tunnel.ts`、`machine-path.ts`、`machine-capability.ts`），
  与 `spec/CONTRACTS.md` §4–§5 一致。

## 安装

```bash
# 1. 开发加载（需要批准：会以你的用户权限在本机跑插件代码）
orca plugin dev load /Users/wuxin/ai-lubricant/integrations/orca/capy --approve ap1-…

# 或从仓库安装
orca plugin install <仓库地址>@<ref> --approve ap1-…
```

批准后 Orca 侧边栏出现 **Capy Devices** 面板，状态栏出现 `Capy device: n/m` 连接计数。
worker 随插件启用常驻，各设备隧道保持连接并自动重连（令牌被拒时停止并提示重新配对）。

## 使用

面板是**账号卡片列表**：每个已配对账号一张卡片，卡片上直接显示连接状态，点「编辑」就地改标签 / 设备名 / **每账号代理**；列表末尾是「**添加账号**」卡片。

1. 打开 **Capy Devices** 面板。
2. **添加账号**（末尾卡片，两种方式，每台一次；可重复配多台）：
   - **粘贴登录串**：在 capy.ai 已登录页面 F12 → Network → 右键任意请求 → Copy →
     Copy all as cURL，整段粘进面板。客户端自己拆 `clerk.capy.ai` 的 `__client`，
     走 Clerk 换票（校验 `azp=https://capy.ai`）→ 选组织 → 设备码 start/approve/poll →
     拿到 `capyd_` 令牌，存进插件加密 secrets，然后建隧道。
   - **导入已有令牌**：渠道 spec 已配过设备的话，直接填 `deviceId` / `orgId` /
     `capyd_` 令牌，免走登录串。
   - 填一个**显示标签**（如「工作机」「小号 A」），用于面板与状态栏区分。
3. 配对成功即连接。状态栏计数变绿、面板卡片显示「已连接」。
4. 每张账号卡片「编辑」里可改：**显示标签**、**设备名**、**网络出口**（直连 / 代理 + 地址）。
   保存后如代理变化会自动重连该账号的隧道。
5. 之后 Capy 云端的 agent 下发的机器 RPC（`bash` / `read` / `write` / `edit` /
   `file_read` / `file_write` / `worktree_ensure` / `worktree_list` /
   `/v1/git/capture`）在本机执行，展开账号卡片能看到每条结果与耗时。

### 每账号网络代理

- 每个账号单独设置（直连 / 代理），互不影响。
- `代理` 模式下填代理地址（`http://127.0.0.1:7890`、`socks5://host:1080` 等）。
- **隧道 WSS 与该账号的聊天 SSE/HTTP 都走这个代理**（undici `ProxyAgent` 作为 `dispatcher`）。
- undici 不在插件依赖里，运行时从 Orca 自带 `node_modules/undici` 解析；解析不到时代理退化为直连（不会因缺代理助手而挂隧道/聊天）。

### 会话绑定（Orca 会话 ↔ Capy 会话）

- **一个 Orca 会话 = 一个 Capy 会话（jam）**：绑定键是 **Orca 的 sessionId**。同一个 Orca 会话里连续发消息（同一 sessionId 的多次 `session/prompt`）→ 复用同一个 jam，第 2 轮起用 `POST /jams/{id}/message` 追加消息，**不重复建会话**（避免 Capy 建会话限流）。
- **一个工作区可以有多个会话**，各会话各自独立的 jam，互不影响上下文。
- 会话文件 `~/.capy-agent/sessions/<sessionId>.json` 记录每个会话的 jam、cwd、模型与历史。进程重启后 `session/load` 能续上。
- **工作区校验**：同一 sessionId 若换了 cwd，旧 jam 绑定会被清空并新建（避免把别的项目上下文带过来）。
- jam 若已被删除/归档（404/410/403），追加失败会自动新建一个，不会把对话卡死。
- **建会话限流**：Capy 对频繁新建 jam 返回 HTTP 400（空体）。客户端内部按指数退避自动重试（约 2 分钟封顶），耗尽后给一句中文提示，**不对 Orca 暴露 429**（否则 Orca 会自动重试雪崩）。

面板底部「**会话绑定**」显示对应关系，并提供：
- **清空暂停的会话**：删除超过 2 小时未活动的会话文件；
- **清空全部**：全部清掉（下次对话新建 Capy 会话）；
- **定时任务**：worker 加载后 10 秒首跑、之后每小时自动清理过期会话。

## 设置（Orca Settings → 插件设置）

| 设置 | 默认 | 说明 |
|---|---|---|
| `Worktree base` | `~/.capy/worktrees` | 工作区根。**每台设备**的工作区是 `<根>/<设备标签>`（标签转成文件系统安全的 ASCII 名），文件读写都限制在各自工作区内（路径约束 + 软链防逃逸） |
| `Device name` | 主机名 | 配对与 hello 用的设备名，须与 Capy 设备页一致 |
| `Remote capability` | `files` | `off` 只连隧道不执行任何命令；`files` 允许工作区内文件操作；`full` 额外允许 bash（以本机用户权限执行，等同 Capy 桌面端，**注意风险**） |
| `Connect on start` | 开启 | 启动时自动重连所有已存令牌的设备 |

## 安全边界（与上游一致）

- **路径约束**：所有文件 handler 走 `confine()`——相对路径解析在工作区根内，符号链接
  不得逃逸，写目标为软链时拒绝，Windows UNC/设备路径拒绝。
- **bash 环境白名单**：只透传 `PATH/HOME/LANG` 等定位类变量，`*_KEY/*_TOKEN/*_SECRET/
  代理/api` 类一律不传（防凭据泄漏给远端命令）。
- **审计**：bash 执行只记录命令摘要 + 耗时 + 退出码，不记 stdout/stderr。
- **令牌**：`capyd_` 令牌存 Orca 插件加密 secrets（OS keyring），不落明文文件、不进日志。
- **未实现**：`bash_output`、`volume_landed`、`volume_probe`、浏览器/computer 工具，
  一律回 `MachineServer.Unavailable`，不假成功。

## 开发与验证

```bash
orca plugin validate .          # 清单校验
orca plugin test .              # 53 项离线测试（隧道帧、路径约束、handler、面板、多设备配对、代理、凭据桥接、更新）
orca plugin check .             # 真实渲染面板（empty / multiple 两个场景）
orca plugin dev load . --approve ap1-…   # 载入 Orca 实测
```

测试用假 WebSocket 模拟云端，覆盖：hello/session-config/ping-pong、org 不一致拒绝、
open→二进制→close→response 帧序、off 档拒绝、worktree_ensure 绑定 jam 根后 bash 在该根执行、
路径越界/软链逃逸拒绝、能力分级、bash 超时杀进程组、环境变量白名单、
多设备各自工作区、同设备重复配对去重、0.1.0 单设备凭据迁移、面板多设备选择与活动记录。

## 文件

| 文件 | 作用 |
|---|---|
| `orca-plugin.json` | 清单：面板、状态栏项、4 个设置、3 个能力 |
| `src/endpoints.ts` | Capy 端点与协议常量（与 spec 对齐） |
| `src/login.ts` | 登录串解析、Clerk 换票、设备码配对（从 spec 移植） |
| `src/device.ts` | WSS 隧道客户端 + 机器 RPC 帧处理（从上游移植） |
| `src/machine-handlers.ts` | bash / 文件 / 工作区 handler 与能力分级（从上游移植） |
| `src/machine-path.ts` | 工作区路径约束与 jam 根注册表（从上游移植） |
| `src/worker.ts` | worker 装配：多设备密钥存取、状态发布、面板请求、设备工厂（测试注入）、`capy.update` 编辑 |
| `src/panel.tsx` | 侧边栏面板：账号卡片列表、就地编辑、末尾「添加账号」、活动记录 |
| `src/proxy.ts` | 每账号代理：undici `ProxyAgent` 解析（从 Orca 自带 undici），隧道 WSS + SSE 共用 |
| `src/cli-credentials.ts` | 把配对凭据写到 `~/.capy-agent/credentials.json` 给 ACP 聊天端用（含代理） |
| `src/sessions-reader.ts` | 读 `~/.capy-agent/sessions/*.json`，面板展示「Orca 会话 ↔ Capy jam ↔ 工作区」绑定 |
| `src/*.test.ts(x)` | 离线测试 |
