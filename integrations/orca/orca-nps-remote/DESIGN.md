# Orca 远程控制中心：DSH 控制台移植审查与分期

## 结论与边界

目标是完整服务控制面板，而非仅 NPS；第一阶段已交付原生控制中心与手机/网页入口（0.2.0，88 项离线测试），后续逐项补齐，不宣称 DSH HTTP API 已兼容。设备列表为只读按需调用；未执行真实公网配对、rotate/revoke 或任何 DSH 目录改动。

已只读审查 DSH `src/server.js`、`store.js`、`config.js`、`public/app.js`、`public/index.html`、`app/DSHControl.swift` 及当前插件。根目录 `PLAN.md`、`WHITEPAPER.md`、`docs/RISK_REGISTER.local.md`、`docs/MISTAKES.local.md` 不存在；原 README 引用的 `docs/orca-nps-remote-plugin.md` 也不存在。仓库 `docs/tunnel-panel.md` 讨论平台隧道，与 Orca 宿主边界不同，未覆盖本问题。

### 当前实现审查

- 初始实现是 trusted-worker + components，具备 secrets vkey、私有 npc 配置、单进程多隧道、状态/日志、DSH 主动导入与遗留 npc 二次确认停止；本次补齐后 validate/test/check 通过，88 tests、3 render scenes。
- 原配对解析支持 `{ok,result}`，但 endpoint 端口错时仍返回成功，且缺失网页地址时自行拼链接；这不符合“不能生成未确认对外链接”，本期已改为 fail-closed：`src/pair.ts` 校验 endpoint 的 ws/wss、host 与 serverPort，校验 `webClientUrl` 为 http(s)、host/port 一致、pathname 为 `/web-index.html`、hash 为 `#pairing=` 且解码后是 `orca://pair?`；缺任何一项即拒绝返回链接，不做未确认推导。
- 原 worker 从 PATH 找 `orca`，可能选错可执行文件/远程环境；本期优先显式设置、`ORCA_CLI_COMMAND`、再 PATH 的 `orca`，CLI 统一指定 `--environment local` 并剔除 `ORCA_ENVIRONMENT` / `ORCA_PAIRING_CODE`；CLI 错误只报退出码，不透传 stdout/stderr（可能含凭据）。
- 遗留 npc 仅能按命令行识别，不能由进程存在证明其 vkey 相同。已实现保守阻止：检测到遗留 npc 时 `startNpc()` 返回失败并提示先在面板停止；用户明确停止/自行核对后再启动。不读取进程配置来比较密钥。
- 原 UI 偏 NPS，缺少统一首页/快捷方式与服务边界说明；本期已补齐能力边界提示、快捷入口管理/排序/按需打开、手机/网页连接与设备只读视图。

### 实际宿主能力

查阅当前 `.orca/types/orca{,-host,-worker,-services,-frame}/index.d.ts`：

- 可用：worker `panels.handle/post`、私有 `storage/secrets/settings`；组件 `Card/Input/Row/Code/Tabs/Collapsible`；用户手势中的 `shell.openExternal`（desktop only、宿主按域名征求同意）、`files.saveAs`。
- Host 有 `agents.list` / `agent.listSessions` 等受 capability 约束的 API，但不存在插件 HTTP 路由注册、配对管理 API、移动客户端 UI 注入 API。Node trusted-worker 能运行进程不等于已经获准暴露新的 HTTP 服务。
- `components` 不渲染 DOM/iframe；`Image.src` **只接受插件内静态文件，不接受 URL/data URL**。不能伪装一个动态二维码、调用公网二维码服务泄漏配对凭据，或把动态敏感图片写进插件安装目录。本期明确提示复制/打开网页链接；原生 Orca Mobile 二维码仍由 Orca 自己的配对界面负责，动态 QR 组件/安全临时资源 API 后续需要宿主支持。
- `orca pair --help` 确认非 `--mobile` 为 runtime/web offer；`--mobile` 是 Orca Mobile 独立 offer，LAN-only，relay 需登录。**不能将 runtime offer 冒充原生 Mobile App offer**；本期生成已支持的 runtime `webClientUrl`，手机浏览器进入 Orca 原生 UI；App 二维码走 Orca 自己的配对界面，不偷偷启 relay/rotate。
- 只读 `orca pair devices --json` 确认 `{ok,result:{devices:[{deviceId,name,scope,pairedAt,lastSeenAt}]}}`；不执行真实 `orca pair`、rotate/revoke，不生成任何对外 offer。

## DSH 能力映射

| DSH App 服务/API | Orca 方案 / 阶段 |
|---|---|
| 双 HTTP 7711/7712、access-token + cookie、静态控制台 | 原生 components + panel RPC，复用 Orca runtime 鉴权；不另建服务/口令，不存在可重置的插件公网口令 |
| state、server-config、settings、npc/op、tunnels/op | 已覆盖快照/诊断、Orca settings、secrets、隧道卡与 npc 生命周期 |
| launch-token、dsh-connect-url、手机连接 | 改为 Orca 原生 runtime pairing + CLI 返回的 webClientUrl；仅用户两步确认，链接仅内存 |
| entry、shortcuts、shortcuts/order、entries/order | 本期原生快捷入口 CRUD/显隐/排序；Orca runtime 固定入口、NPS 隧道独立卡片，不给任意 TCP 隧道臆造 HTTP 链接 |
| tunnels/meta | 本期沿用隧道名称编辑；图标/描述/跨类型混排后续扩展，不为纯展示改动重启 npc |
| proxy（computer/HTTP/SOCKS/custom） | 第二阶段独立安全设计：URL/端口 allowlist、DNS 重绑定/SSRF、上游认证 secrets、响应限制；第一阶段仅 direct，不删除安全响应头、不转发任意 URL |
| session/list、通知 | 复用 Orca 原生 Web/Mobile 的会话/控制/通知，不复制 DSH 协议，不承诺 web 已具备所有原生手机推送能力；后续可经合法 host API 做只读摘要 |
| sync-dsh、open-dsh | 不探测/修改 DSH；可由主人保存无凭据 DSH 快捷链接，Orca 目标端口从 settings 明确配置 |
| version、macOS WKWebView 壳、APK 下载/重签名 | 第二阶段外置客户端适配/下载，不在插件构建分发 APK、SDK、JDK、300MB 工具链/安装包；旧 DSH App 并不兼容 Orca pairing |
| dsh-custom-plugins 渠道管理 | 第二阶段单独插件/API 适配，不能复制 DSH 私有 token/session 协议 |

## 第一阶段实现与安全不变量

1. 插件更名为“Orca 远程控制中心”（id `orca-nps-remote` 不变，保留旧配置/secret key），原生首页显示服务/鉴权/手机路径与能力边界（`Snapshot.capabilities = { httpApiHost: false, dynamicQrImage: false, externalOpen: true }`）。
2. 私有 storage（`nps.shortcuts`）管理无凭据 HTTP(S) 快捷入口：CRUD、显隐、上下移排序；`src/shortcuts.ts` 拒绝 URL userinfo、明显 token/secret/pairing 参数与 fragment、`orca://pair`；快照只给 origin，完整 URL 仅 `getShortcutUrl` 按需取回，打开需用户手势经宿主 `shell.openExternal` 同意。
3. 配对/连接预览要求 orca-self 存在且已启用、npc online、当前运行配置含 `orca-self`、本机 Orca 端口可达；CLI endpoint host+port、Web origin/path/hash 与实际地址核对，不一致/无法确认则返回失败且不回显链接。`orcaConnectPreview` 复用同一流程并返回 `scope: 'runtime'` 与 `appHint`。
4. 设备列表只按需调用 `orca pair devices --json`，解析 `{ok,result:{devices}}`，不存储、不放快照；显示设备 ID 与 `orca pair revoke <id>` 提示，不提供误触撤销按钮。关闭视图即清除内存中的 offer。
5. 保留主动导入与遗留停止（并阻止并发启动）；不改 DSH 文件/配置/进程、不自动导入/启动公网。所有测试 fake/mock；未 approve、未 commit/push。

## 第二阶段与验收门槛

- 如需 HTTP 兼容服务，先确认官方路由宿主/capability；若只能外置 companion，则显式启用、loopback-only 默认、独立强鉴权/CSRF/Origin/TLS、token rotation/revocation、不把 loopback 来路当授权、body/rate/timeout 限制，单独安全审查后实施。
- 原生 Android/macOS App 外置维护，适配 Orca 官方客户端或受支持兼容 API；不得将旧包宣称为支持 Orca。
- QR 等待合法组件/资源 API；不外传凭据到二维码网站、不落安装目录。入口代理、渠道管理、会话摘要另立任务，避免第一阶段侵入 DSH。

## 验证

每次运行 `orca plugin validate .`、`orca plugin test .`、`orca plugin check .`；本次结果：validate 通过、test 88/88 通过、check 3 场景渲染通过。配对、设备命令与 npc 均使用注入假实现 / mock host（设备测试在无 vkey、无隧道、坏 CLI 路径下验证失败分支，不触发真实 CLI 或公网）。当前环境未安装本地 TypeScript / `@types/node`，`npx tsc` 因 npm 缓存权限未执行，类型检查未单独运行。离线测试不能证明真实手机跨网可达、NPS 服务端授权、TLS/浏览器策略或宿主移动端面板支持，需主人后续明确确认公网测试，不可替主人 approve。
