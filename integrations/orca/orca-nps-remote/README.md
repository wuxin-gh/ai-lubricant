# Orca 远程控制中心（Orca 插件 `orca-nps-remote`）

用已有的 **npc** 客户端（配置文件模式）管理**单进程多条 TCP 隧道**，把本机端口暴露到自己的
NPS 服务端；并可**一键暴露本机 Orca**（`127.0.0.1:6768`）、生成远程配对链接，以及通过
**Orca 原生 runtime pairing / Web 客户端**从手机或电脑浏览器连接这台远程 Orca。
Orca 原生 `trusted-worker` + `components` 右侧栏面板（无 DOM/iframe、不注册 HTTP 路由）。
设计与能力映射见 [`DESIGN.md`](./DESIGN.md)。

> 移植自主人现有 DSH `nps-manager` 的隧道管理思路（`src/npc-tunnel.js` / `server.js` / `mapping.js`），
> 但**不重写、不改动 DSH 插件，也不自动复用它的配置或凭据**：vkey 与隧道只能由主人点击
> 「从 DSH 配置导入」一次性导入（见下文），之后只用本插件这一个 npc。
>
> 第一阶段明确不做：DSH 双 HTTP 控制台（7711/7712）兼容 / 旧 App HTTP API 代理、渠道管理子插件、
> Android/macOS 原生 App 壳与安装包分发（旧 DSH App 不兼容 Orca pairing），以及动态二维码图片。
> 原因与第二阶段安全门槛见 `DESIGN.md`。

## 安装 / 加载

```sh
orca plugin validate .      # 校验 manifest
orca plugin test .          # 离线单测（假 npc / 假 orca pair / 假端口探测）
orca plugin check .         # 渲染 3 个场景的面板
npx tsc --noEmit -p tsconfig.json   # 类型检查（需要 @types/node / TypeScript，当前环境未安装则跳过）

# 开发加载（需要主人亲自批准指纹）：
orca plugin dev load .                    # 打印需要 --approve 的指纹
orca plugin dev load . --approve <指纹>
```

## 凭据与安全口径

- **vkey 只存 `orca.secrets`**（插件私有加密文件）。快照/返回结构只给 `hasVkey` 布尔值，**不回显**；
  不进普通 `storage`、不进日志、不进 argv。
- **npc 配置文件**（`-config=<file>`）不可避免含 vkey：写到私有目录（`mkdtemp` 0700 + 文件 0600，
  非共享 `/tmp` 固定文件名），**停止/异常退出时删除**；配置目录路径与 pid 记入 `storage`
  （不含 vkey），worker 重启时据 `ps` 命令行校验 `confDir` 后清理遗留的本插件 npc 孤儿进程
  （避免 pid 复用误杀无关进程），并删掉残留配置目录。
- **配对链接**（`orca pair --address … --json` 输出）含控制远程 Orca 的能力凭据：**只在主人点击**
  「生成配对链接」或「手机 / 网页连接」→ 二次确认后才调用；返回值只在面板当前视图按需显示/复制，
  **不落 storage、不写日志、不进快照**；离开视图即清除内存中的 offer。
- **配对 fail-closed**：要求 `orca-self` 隧道存在、npc 在线；调用 CLI 统一加 `--environment local`
  （并剔除 `ORCA_ENVIRONMENT` / `ORCA_PAIRING_CODE`），只操作本机 Orca。CLI 返回的 endpoint
  主机+端口、`webClientUrl` 的 origin/路径/`#pairing=` 片段必须与实际隧道地址完全一致，
  缺失或不一致时直接失败、不返回任何链接，也**不自行拼造网页链接**。CLI 非零退出只报退出码，
  **不透传 stdout/stderr**（可能含凭据或本机路径）。
- **手机 / 网页连接复用 Orca 原生能力**：`orcaConnectPreview` 明确标为 runtime scope；手机/电脑
  浏览器打开 `webClientUrl` 进入 Orca 原生 Web 客户端。**不复制 DSH 会话协议、不启动插件自己的
  HTTP 服务、不把 runtime offer 冒充原生 Orca Mobile App offer、不擅自启 relay/rotate**；原生
  Orca Mobile App 的配对/二维码走 Orca 自己的配对界面（或终端 `orca pair --mobile`）。当前
  `components` 的 `Image.src` 只接受插件静态文件，不能动态生成安全二维码，也不把配对凭据发到
  外部二维码网站。
- **已配对设备只读**：按需调用 `orca pair devices --json`（`--environment local`），只在当前视图
  展示 deviceId/name/scope/时间，不落 storage/快照/日志；不提供一键撤销按钮，只提示
  `orca pair revoke <设备ID>`，避免误触；关闭隧道 ≠ 撤销设备。
- **快捷入口只保存普通 http(s) 链接**：拒绝 userinfo、`#` fragment、疑似 token/secret/pairing
  参数与 `orca://pair` 链接；快照只显示 origin，完整 URL 仅在用户手势点击「打开入口」时按需取回，
  由宿主 `shell.openExternal` 征得同意后打开（桌面端、需点击手势）。
- **一键暴露 / 生成配对 / 手机连接都是两步确认**：第一下只展开确认框，主人再点「确认…」才真正触公网或调 CLI。
- **同一 vkey 只留一个 npc**：检测到 DSH 遗留 npc 时，快照提示并阻止启动本插件第二个 npc，需主人
  先点「停止遗留 npc」（再次确认）后再启动。
- **不碰现有 DSH npc / 其他进程（除主人明确点「停止遗留 npc」）**：平时只管理本插件自己
  spawn 的 npc；`deactivate` 时优雅关闭（SIGTERM → 超时 SIGKILL → 删配置）。worker 重启后
  **不自动连公网**（未经确认不主动连 NPS）。
- **旧 DSH 配置只在点击导入时读取**：不自动读/自动导入 vkey；不修改 DSH 目录下任何文件；
  导入的 vkey 走现有 `saveVkey` 写加密 secrets，返回值/摘要/日志/普通 storage 都不含 vkey。
- **停止遗留 npc 只认严格匹配的 pid**：重新扫描 `ps`，命令行可执行文件必须是 `npc` 且含
  `nps-manager/bin/npc` 或 `dsh-control-npc.conf`，并排除本插件自身与其私有 `orca-nps-` 配置的
  npc；只对这些 pid 发 SIGTERM，超时再 SIGKILL。

## 配置（Orca「设置 → 插件 → Orca 远程控制中心」）

| 设置 | 默认 | 说明 |
|---|---|---|
| `npsDomain` | `xxx.21497624.xyz` | NPS 服务端域名/IP（不带端口，端口写在 bridge 端口）。可改。 |
| `bridgePort` | `8024` | npc 连服务端的 bridge 端口（`nps.conf` bridge 段）。 |
| `npcPath` | `/Users/wuxin/Documents/deepseek-harness/default-workspace/nps-manager/bin/npc` | 已有 npc 二进制（v0.26.41），可改。 |
| `orcaLocalPort` | `6768` | 本机 Orca runtime 端口（一键暴露的隧道目标）。插件不改 Orca 任何配置。 |
| `orcaBinary` | `""` | 生成配对链接 / 查看已配对设备用的 `orca` 可执行文件；留空依次用环境变量 `ORCA_CLI_COMMAND`、PATH 里的 `orca`。CLI 调用统一带 `--environment local`。 |
| `legacyConfigPath` | `/Users/wuxin/Documents/deepseek-harness/default-workspace/nps-manager/config.json` | 旧 DSH `nps-manager/config.json` 路径，只在点击「从 DSH 配置导入」时读取。 |

## 用法

1. 面板里填 **vkey**（NPS 服务端该客户端条目的「验证密钥」）→ 保存（只存 secrets，不回显）。
2. **新建隧道**：本地地址/端口 → 公网端口（服务端端口）。多条隧道可共存，**服务端端口全网唯一**
   （冲突会被拦截）。隧道可编辑、启停、删除；配置变化时若 npc 在跑会自动按新配置重启。
3. **启动 / 停止 npc**：状态完全依据 npc 日志（在线 / 重连中 / 失败），面板显示最近日志（已脱敏）
   与中文错误原因（域名解析失败 / 连接被拒 / 超时 / 鉴权失败等）。
4. **一键暴露本机 Orca**：填公网端口（必须与之后 `--address` 的端口一致）→ 确认 → 自动建/更新
   `orca-self` 隧道（`127.0.0.1:6768 → 公网端口`）、启动 npc、确认上线、探测本地 6768 可达。
5. **生成配对链接 / 手机·网页连接**：两步确认后调
   `orca pair --environment local --address <域名>:<serverPort> --json`，返回配对链接
   `orca://pair?...` 与网页链接 `.../web-index.html#pairing=...`，默认遮住，可显示/复制/在浏览器打开；
   离开视图清除。网页链接指向 Orca 原生 Web 客户端，范围是 runtime；原生 Mobile App 请用 Orca 自己的配对界面。
   同一页面可点「查看已配对设备」按需只读列出本机 `orca pair devices --json` 的结果与 `orca pair revoke <id>` 提示。
6. **快捷入口**：在首页「快捷入口」添加普通 http(s) 链接（名称/链接/可选说明）；支持启用/停用、
   上下移排序、编辑、删除；列表只显示域名，点「打开入口」才按需取完整 URL 经宿主打开。拒绝带凭据/
   fragment/token 的参数链接，也不保存 `orca://pair`。
7. **从 DSH 配置导入（迁移用，两步确认）**：读 `legacyConfigPath` 指向的旧 DSH
   `nps-manager/config.json` → 校验结构 → vkey 经 `saveVkey` 写加密 secrets（不回显）→ 把
   `tunnels` 里每条以 `enabled:false` 导入（跳过已存在的 serverPort / id；`orca-self` 永不覆盖；
   字段非法的条目跳过并计数）→ 返回摘要（导入/跳过条数、vkey 是否已保存、DSH 的 npsServer/bridgePort
   与当前设置是否一致），**不含 vkey**。重复导入幂等。DSH 配置缺失 / 坏 JSON / vkey 缺失都会给出
   人话错误且不写入任何东西。
8. **检测并停止 DSH 遗留 npc**：快照里的 `legacyNpc: { present, pids, hint }` 来自按需 `ps` 扫描
   （不依赖固定 pid）；检测到就在面板顶部警告「同一 vkey 两个 npc 会互相顶下线」，并保守阻止启动
   本插件 npc；点「停止遗留 npc」（两步确认）→ worker 重新扫描后只对匹配 pid 发 SIGTERM（超时再 SIGKILL）。

> 关闭隧道 ≠ 撤销已有配对设备。用 `orca pair devices` 查看已配对设备，`orca pair revoke <id>` 撤销。

## 服务端前提

npc 配置文件模式要求 NPS 服务端该客户端条目开启 **`config_conn_allow`**，否则服务端拒绝按配置建隧道
（日志里会提示鉴权失败 / 无法创建隧道）。

## 开发

```sh
orca plugin test .     # config / pair / legacy / service / worker / panel 全离线测试（88 项）
orca plugin check .    # 3 个渲染场景（stopped / online / reconnecting）
npx tsc --noEmit -p .  # 类型（需要 @types/node / TypeScript）
```

模块：

| 文件 | 职责 |
|---|---|
| `orca-plugin.json` | manifest：panel / commands / settings / capabilities（storage:own、secrets:own、settings:own） |
| `src/protocol.ts` | 面板 ↔ worker 契约（声明合并 `PluginRequests` / `PluginPanelEvents`；含配对、手机连接预览、设备、快捷入口、导入/停止遗留、快照 `legacyNpc` / `shortcuts` / `capabilities`） |
| `src/config.ts` | 域名/端口/vkey 校验、npc ini 生成（防注入）、vkey 脱敏（纯函数） |
| `src/npc.ts` | `NpcManager`：单进程多隧道、日志状态机、中文错误转换、优雅关闭、私有配置生命周期 |
| `src/pair.ts` | `orca pair --json` 解析（兼容 `{ok,result}` 封装）、endpoint host/port 与 `webClientUrl` 严格校验（fail-closed）、`orca pair devices --json` 解析 |
| `src/shortcuts.ts` | 快捷入口 URL 安全校验（仅 http/https、拒绝 userinfo/fragment/token/pairing 凭据）与 origin 提取 |
| `src/legacy.ts` | 旧 DSH `config.json` 解析校验、`ps` 输出解析、遗留 npc 命令行匹配与 SIGTERM→SIGKILL 停止（纯函数/注入依赖） |
| `src/service.ts` | 业务核心：隧道 CRUD、npc 启停、一键暴露、生成配对/连接预览、设备只读、快捷入口 CRUD/排序、DSH 配置导入、遗留 npc 检测/停止/阻止并发、诊断（副作用全注入，可离线测） |
| `src/worker.ts` | worker 入口：`orca` 宿主 API → `NpsService` 注入点；orca CLI 解析与 `--environment local`；孤儿清理；快照推送 |
| `src/panel.tsx` | 右侧栏面板：能力边界概览 / 手机·网页连接 / 快捷入口 / 遗留 npc 警告 / vkey / npc / 隧道 / 一键暴露 / 配对 / 设备 / DSH 导入 / 设置摘要 |
