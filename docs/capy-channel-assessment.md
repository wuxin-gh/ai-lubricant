# Capy 渠道（已移植为 spec，2026-12-13）

> **状态：spec 已落地，离线测试全绿（66 项），平台渠道已创建且已下发「一处粘贴」登录，真机未验证。** 上游 https://github.com/baiz329/magpie-capy-server v0.3.2
> 是 magpie 的 provider 插件——职责等同我方渠道 spec（登录 + 模型目录 + OpenAI 兼容聊天网关），
> 不是「另一种东西」。本仓库的移植件：`specs/channels/capy_code_channel.py`（1717 行）+
> `specs/test_capy_code_channel_spec.py`（66 项，全绿）；能力体检 5/5 无缺项。
>
> **平台落地（2026-12-13）**：生产代码渠道 `capy`（remark `Capy`，website https://capy.ai）已创建，
> 源码 runtime sha 与本地一致（`d83ed6f7269baab3`），`auto_update_models=false`；映射写入
> `specs/channels/.deploy-map.json`，`sync_specs.py --status` 记为「一致」。模型目录为空——
> 建账号后手动/自动拉一次 `/api/v1/models`。
>
> **登录简化（2026-12-13 晚）**：账号表单从「两框 Cookie（clerk 的 `__client` + capy 的 `__session`）」
> 改成一个框「Capy 登录串」，用户 F12 → Network → 右键 → Copy all as cURL 整段粘贴即可；
> 也能吃单条 Copy as cURL、Cookie 头行、HAR、cookies.txt、Cookie-Editor JSON。「导入认证」上传文件
> 走同一个 `_parse_login_blob`。授权走**步骤认证**：新增账号时只出现一个「粘贴 Capy 登录 Cookie」的 textarea，
> 粘完点「验证并读取账号」→ 渠道换票打 `/me`，把邮箱回填成账号名，再进表单核对保存。
> 字段 key 统一用 `password`（框架可见框绑的就是它，`schemaPasswordField` 认 `password`/`api_key`），
> 不再有第二个 `__session` 框；`add_methods` 去掉了 `import`（不再出「上传凭据文件」入口），
> `parse_credential_file` 钩子保留，供其它入口复用同一套解析。
>
> **会话自动发现（2026-12-14）**：`__session` 只有 60 秒寿命、`clerk_active_context` 不总随 cURL 带上，
> 所以缺会话时不再报错，改调 `GET clerk.capy.ai/v1/client` 取 `last_active_session_id`（`_resolve_session_id`）。
> 只贴 `__client` 也能登录；响应里没有活跃会话时明确要求重新登录。
> >`_mint_jwt` 缺会话同样先走 `_resolve_session_id`；`init_auth`（含 is_check=True，即「重新认证账号」按钮）
> 在派生字段缺失时先从登录串补派生再验——步骤认证保存的账号只有 password，修复了点认证按钮
> 报「缺 __client 或 session」的问题（2026-12-14）。

## 0. 落地结果（2026-12-13）

| 项 | 结果 |
|---|---|
| 登录 | **一处粘贴**（cURL / Cookie 头 / HAR / cookies.txt / Cookie-Editor JSON 自动识别）→ 拆出 `__client` + 会话 → Clerk 换票（校验 `azp=https://capy.ai`）→ 组织 → 自动签发 `capy_` API Key，落库；另有「导入认证」上传文件，同一套解析 |
| 设备 | 设备码 start → approve（同一 JWT 自批）→ poll → `capyd_` 令牌；WSS 隧道 hello/ready/ping-pong，服务端标记 connected 后才建会话 |
| 模型目录 | `GET /api/v1/models` + 2 个 App 内 ADS 免费模型（`zai/glm-5.3-flash-ads`、`deepseek/deepseek-v4.1-flash-ads`），免费模型排最前，**失败只写 `_last_fetch_models_error`、不静态兜底** |
| 聊天 | `createJam`（16 字段线上顺序，必带 device）→ `getJam` 查阻塞（credits→402 / desktop→503）→ `GET /threads/{id}/stream` 原生 SSE（assistant 前缀快照、transcript 校正、turn dropped 清空、run end / done 才算完成）→ 异常路径 `interruptJam` 收尾 |
| 附件 | **未移植**：图片降级成 `[图片: name]` 占位文本（上游走 files 分片 + 预签名 PUT） |
| machine tools | **固定关闭**：任何 machine RPC 回 `MachineServer.Unavailable`，服务器不执行 Capy agent 下发的 bash/文件操作 |
| 签到 | 上游没有签到接口 → 不声明 checkin（不臆造） |

## 1. 关键判断：依赖不用加

`requirements.txt` 已钉 `aiohttp==3.11.10`，`aiohttp.ClientSession.ws_connect` 就是 WebSocket 客户端，
设备隧道不需要新增任何包。此前「要加 websockets」的判断是错的（依据是系统 python3.9 的 pip list，
那不是部署环境）。

## 2. 三个非典型点（后续维护要知道）

1. **spec 里跑长连接**：设备隧道是模块级单例（`_TUNNELS` 按账号键），首次聊天时建连、之后复用；
   断了下次自动重连，令牌被拒（4001/4003/4401/4403）自动重新配对一次。这是 spec 框架里
   少见的「进程内常驻」用法，不是每请求起停。
2. **每轮新建会话**：上游没有往同一线程追加消息的契约，历史整段拼成一条 prompt；
   单条 user 且无 system 时原样发，其余用 `<<<CAPY:{nonce}:...>>>` 标签分隔（含注入转义）。
3. **SSE 走 `p.send_sse_request`**：不自己开 aiohttp 会话——代理路由、请求留痕、停滞看门狗都在框架里。

## 2.1 授权方式：为什么只做「一处粘贴」

上游插件有**三种**登录来源（`src/ports/login.ts` 的 `LoginSourcePort`）：

| 来源 | 机制 | 我方能不能用 |
|---|---|---|
| `local` | 只读 Windows `%APPDATA%\Capy` 的 `session-credential.json` + Local State，用 DPAPI / AES-GCM 解密（`src/adapters/capy/local-login.ts`） | **不能**：硬判 `process.platform !== "win32"` 直接抛 `invalid_request`；而且只读的是**本机**磁盘，我方渠道跑在无头 Linux 服务器上，压根没有 Capy 桌面端 |
| `browser` | CDP 连本机 Chrome/Edge，自动填登录页、等登录完成取 Cookie（`src/adapters/capy/browser-login.ts`） | **不划算**：同样需要本机浏览器与窗口，服务器侧无头；拿这个思路做等价物等于要托管浏览器，收益远低于风险 |
| `cookie` | 用户从浏览器复制 Cookie（上游就是「两框」：`__client` + `__session`） | **能**，且是唯一可行路径 → 已实现 |

所以「客户端授权」这条路在**无头服务器**上不存在等价物：上游的本地授权本质是读本机桌面端落盘的凭据，
我方跑的地方没有那个文件。可行的只有「用户把浏览器里的登录状态复制出来交给我们」，
于是把这条路径做到**一次复制**：`Copy all as cURL` 整段粘贴（也吃单条 cURL / Cookie 头行 / HAR /
cookies.txt / Cookie-Editor JSON），`_parse_login_blob` 自己拆 `__client` 与会话，
缺什么就明确告诉缺哪一个，不用用户自己分两个框、自己判断哪个域该填哪里。
`parse_credential_file` 复用同一解析，所以「粘贴」和「上传文件」不会各说各话。

> 真机验证点：粘贴一段真实 `Copy all as cURL`（多行、带 `-H 'cookie: …'` 和 `-b` 两种写法）后，
> `is_init` → `init_auth` → `check_auth` 全绿、`capy_api_key` 落库、`fetch_models` 出目录。

## 2.2 真机验证记录（2026-12-14）

用真实账号跑通了登录链路的前三段（**只读**，未建 key、未配对设备）：

| 步骤 | 结果 |
|---|---|
| 解析 | 用户先只贴了 `capy.ai` 域（有 `__session` / `clerk_active_context`，无 `__client`）→ 被明确拒绝并提示去 `clerk.capy.ai` 取；补上 `__client` 后解析通过 |
| Clerk 换票 | `POST https://clerk.capy.ai/v1/client/sessions/{sid}/tokens` + `cookie: __client=…` → **200**，JWT `azp=https://capy.ai`（校验通过） |
| `GET /app/me` | **200**，返回 `id=user_…`、邮箱、`preferences.preferredOrgId`、`model.modelId=deepseek/deepseek-v4.1-flash-ads` |
| `GET /app/organizations` | **200**，1 个组织 `yun's workspace` |

三个实测结论（维护须知）：

1. **`__session` 不能当 Bearer 用**：它是 60 秒 JWT，直接打 `/app/me` 返回 401 `capy/Unauthorized`；必须先换票。也正因为 60 秒，复制出来的 `__session` 往往到手就过期——**能复用的是 `__client`**。
2. **`__client` 只挂在 `clerk.capy.ai` 域**（HttpOnly），Application → Cookies → `capy.ai` 里看不到；这就是「只贴一个域」必然失败的原因。提示已按此改准（区分两个域 + 给 Copy all as cURL 路径）。
3. 换票失败时用 urllib 会看到 Cloudflare `403 error code: 1010`（UA 被判），换 aiohttp + 桌面 UA 就是干净的 401/200——说明渠道侧请求头形状是对的；本地校验脚本要用 aiohttp，不能用 urllib。

仍未真机验证：签发 `capy_` key、设备配对与隧道 ready、`fetch_models` 目录、`createJam` 与 SSE。
## 2.3 生产「授权状态已过期或不存在」排查（2026-12-14）

现象：生产管理端新增 Capy 账号，点「验证并读取账号」回 404「授权状态已过期或不存在，请重新发起授权」。

取证（生产侧实测，非推测）：

- 生产 openapi 里 `/admin/providers/{name}/accounts/auth/start|step|status` 全部在，且 `auth/start` 描述就是 steps 统一入口 —— **服务端支持步骤认证**；
- 生产错误文案是「授权状态已过期或不存在，请重新发起授权」**原文**。这句在本仓 HEAD 已改为三段分因文案（`_account_auth_state_gone_detail`，commit dc3c2081）；d74b3d52 及更早版本才是这句原文 —— **生产服务端版本落后于本仓 HEAD**；
- 生产平台接口面只有 `GET /platform/v1/channels/{name}/accounts`（没有 POST/PUT/DELETE），同样印证服务端没到 dc3c2081（账号写接口今天才加）。

404 的四种成因（HEAD 的诊断文案对应 missing / provider_mismatch / expired；旧版只有一句）：

| 成因 | 触发 | 处置 |
|---|---|---|
| 会话过期 | 步骤型 TTL 内没提交。旧版步骤默认 `expires_in=900s`（15 分钟）；本 spec 曾显式给 600s（10 分钟）——翻 DevTools 复制 Cookie 很容易超 | spec 已把 `expires_in` 提到 1800s；点「重新开始」重开即可 |
| 会话被删 | `auth/start` 失败会删行；或手动点了取消 | 重新发起 |
| provider 不匹配 | 授权面板开在别的渠道上，或渠道重建过（name 变了） | 确认面板标题是 Capy |
| 前端拿到旧 state | 弹框复用导致 step state 还挂着旧会话 | 关掉弹框重开（startCreate 会重置） |

> 结论：spec 侧已尽；生产服务端升级到 HEAD（或至少晚于 d74b3d52）后，同样操作会给出分因文案，
> 且新密钥拿到 accounts:write 后即可全程代建。在那之前按上表处置。
## 2.4 倍率与价格（2026-12-15 核实）

**Capy 目录没有 multiplier 字段**——`GET /app/models` 每条只给 `pricing{input,output,cacheRead}`，
没有 usageMultiple / rateOf 这类上游倍率（与本平台其它渠道不同）。官网定价页写明：
「0% markup · Models at list price · Model usage pays for tokens at each provider's list price, with nothing
added on top.」即 Capy 就是按各家官方 list price 计费，**不存在加价倍率**。

实测锚点（capy 标价 vs 各家官方价，完全一致）：claude-haiku-4-5 = $1/$5、sonnet-4-6 = $3/$15、
opus-4-7 = $5/$25、gpt-5.5 = $5/$30、grok-4.5 = $2/$6。72 条里 68 条有价，4 条 `pricing: null`
（claude-mythos-5-1/5-2、gpt-6-cyber、gpt-5.6-cyber）。

所以本 spec 落两类数据：

| 键 | 含义 | 来源 |
|---|---|---|
| `_price_in` / `_price_out` / `_price_cache_read` | 官方价 USD / 百万 token | 上游 `pricing` 原值，原样展示 |
| `_cost_multiplier` | 相对官方价的倍数（基准 GPT-5.4 档 = $2.5/$15 = ×1.0）：`(input/2.5 + output/15) / 2` | 由上面两项推导 |

> 倍率是**推导值**，不是上游给的：Capy 0% markup，相对「官方价」本身恒为 1.0，没有信息量；
> 相对公认中档基准才有可比性（×0.02 的 nemotron-flash 到 ×12 的 gpt-5.5-pro）。想换基准只改
> `_PRICE_BASE_IN / _PRICE_BASE_OUT`；不想要推导值就不写 `_cost_multiplier`（价格列仍在）。

免费/ADS 三个模型（particle-1、glm-5.3-flash-ads、deepseek-v4.1-flash-ads）pricing 给 0 → 倍率 ×0。
目录优先走 App 侧 `/app/models`（带 pricing），失败才退公共 `/api/v1/models`（无价），两者都是上游真目录。
## 2.5 设备隧道与流式正文修复（2026-12-15）

三个线上报错的根因与修法（都已在离线回归里钉住）：

| 现象 | 根因 | 修法 |
|---|---|---|
| `[502] 连接 Capy 设备隧道失败：AttributeError: 'NoneType' object has no attribute 'connect'` | 隧道曾把 `p._make_session()` 交出的 ProxyManager facade 当 aiohttp session 用；facade 是 HTTP 门面，没有 `ws_connect`，且共享会话会被别的协程关掉 | 每代连接**独占**一个裸 `aiohttp.ClientSession`，由 tunnel 自己建、自己关；`session_factory` 只留给测试注入 |
| `[502] 连接 Capy 设备隧道失败：ClientConnectionError: Connector is closed.` | 并发聊天各自 `_connect`，后一个的 `_close` 关掉了前一个正在用的 ws/session | `_ensure` single-flight（并发只建一次连）+ 账号级 `asyncio.Lock` 串行「配对 → 建连 → 等服务端 connected」 |
| `upstream response usage reports zero completion tokens` | 框架 `send_sse_request` 只按 `LF+LF` 分帧；上游回 `CRLF+CRLF` 时整段被当成一个 block，Capy 解析器里 `done` 覆盖了 `assistant`，正文全丢 → 空流被判零 completion | 框架分帧同时识别 `LF+LF` / `CRLF+CRLF`（取最早边界）；Capy `_sse_events` 也改成支持一个 block 内多个事件，`done` 不再覆盖正文 |
| `[400] 提示词超过 1000000 字符上限` | 1,000,000 是**字符数**（参考实现的本地保护），不是 token 窗口；原实现只在 `stream_chat` 里拒，客户端要等换票/配对之后才拿到 400 | 抽出 `_render_prompt` 让选路统计与出站渲染同源；`check_message` 在选路阶段按字符数跳过 Capy 候选（`context_window_exceeded`），本地保护提前到任何网络调用之前 |

其它一并修掉的细节：

- **不再臆造 token 窗口**：Capy 目录不返回 `max_context_tokens`，就不写这个字段（此前按字符阈值反推 128756 是错的，会误拒正常请求）。
- **ready 前被关闭不再算成功**：`_on_closed` 唤醒等待后还要检查 `_connected`，否则断连会被当成建连成功。
- **服务端 connected 超时不再返回假隧道**：进程内 ready ≠ 服务端登记，超时抛 `UpstreamTransient`（与上游 `waitConnected` 同口径）。
- **代际身份守卫**：旧 reader / 旧超时 / 旧关闭回调只作用于自己那一代（`_generation`），不会清掉新连接的 ready。
- **建连任务指针不被建连自己清掉**：`_connect` 开头会先 `_close()` 上一代，若 `_close()` 无条件下掉 `_connect_task`，并发 waiter 会以「没有 pending」为由再建一条连；现在建连任务内部的 `_close()` 不动共享指针，外部 `close()` 仍会取消并等待它退出。
- **非流式不再逐块 `strip`**：`non_stream_chat` 原样拼接 `content`，正文首尾空格不再被吃掉；spec 不伪造 usage（上游不报 token，交框架按内容估算）。
- **代理**：WS 出口按账号绑定的 `proxy_config_id` 解析，只支持 `network` / `direct`；`url_prefix` / `node` / `browser` 明确报错而不是悄悄直连。

回归覆盖：`specs/test_capy_code_channel_spec.py` 91 项（含隧道 single-flight、waiter 取消不连带取消共享建连、生命周期 close 取消建连并释放 session、reader EOF 清状态、关闭释放自有 session、令牌拒绝、ready 前关闭、旧 reader 身份守卫、代理解析、选路字符闸、SSE 多事件、非流式空格与不伪造 usage）；框架侧 `tests/test_sse_crlf_framing.py` 20 项（LF/CRLF/混用、任意分块位置、UTF-8、EOF 尾巴）。

下发状态：`script/deploy_spec.py --spec specs/channels/capy_code_channel.py --provider capy` 已下发并回读一致，当前线上 sha256 = `87476fadb48892f0`（2026-12-16 二次下发，含本轮空流上抛与留痕透传；此前 `83c12d16e2309de2` 为 2026-12-15 版本）。**框架侧 `providers/base.py` 的 SSE 分帧修复不在 spec 内**，需平台整包重发才生效；在重发前，「零 completion」这条只算离线修复，线上仍未验证。

## 2.6 启用后第一轮真机测试的三个症状（2026-12-16）

渠道启用后管理端点了一次测试请求，返回 `✓[openai] {… 'content': '' …} · 6547ms`，同时日志里出现两种报错。三条现象各自的含义与处置：

| 现象 | 实际含义 | 根因 / 处置 |
|---|---|---|
| `upstream response usage reports zero completion tokens` | **不是**用量统计错误，是框架的「空响应」闸门：一条流正常结束、但整条流没有任何正文/思考/工具调用（`llm/gateway/endpoints.py::_validate_stream_completion`）。文案里的 usage 只是这个闸门的名字。 | 上游这一轮真的没产出正文（或隧道/机器 RPC 让 agent 起手就失败）；spec 现在会在「完成但零正文」时回头查 jam 状态与 `/events` 把真实错误抛出来，不再让它变成这条泛化文案。 |
| `[502] Capy 新建会话：Capy 不可达（TimeoutError: ）` | `POST /app/orgs/{org}/jams` 在 30s 内没返回（`TIMEOUT_S`）；旧代码把任何网络异常都写成 `f"{type(exc).__name__}: {exc}"`，而 `asyncio.TimeoutError` 的字符串是空的，于是冒号后面什么都没有，看起来像「Capy 挂了」。 | 新建会话要等 Capy 给无头设备排期，30s 偏紧；已单独放宽到 `JAM_TIMEOUT_S=60`，超时文案改为可读的「超时（60s）」。真正的不可达（DNS/连接失败）仍会显示异常类型与信息。 |
| 测试请求 200、`content: ''`、约 6.5s | 请求「成功」但正文是空的：管理端零 completion 校验只在**上游给了 usage 且 completion=0** 时触发；本 spec 不伪造 usage（上游不报 token），所以空正文一路穿到 200。 | 现在 spec 自己在流完成却零 delta 时抛 `UpstreamTransient`（先查 jam `status=failed` + error 事件映射成 401/402/403/429/400/502），管理端会显示真实原因而不是一个空 200。 |

同轮修掉的另外两处（都与「空正文/看不到返回」直接相关）：

- **请求日志看不到上游返回**：`_stream_thread` 调 `p.send_sse_request` 时没转发框架的 5 个留痕回调（`router_response_body_callback` 等），非流式 `_request` 也完全不记。现在 SSE 与 App API 请求都会把请求头/请求体/path/响应头/响应体写进 route_info，请求日志里能直接看到上游原始 SSE。
- **机器 RPC 的 `open` 回得太早**：旧实现对 `open` 立即回失败，不等二进制请求体与 `close` 帧，属于协议违规（上游是读完请求体才响应）；agent 的工具调用可能因此被判异常，整轮被丢弃。现在按上游契约实现 `open → 二进制(streamId 4B 大端 + body) → close` 再回包，`/v1/invocations` 一律回 `MachineServer.Unavailable`（off 档，不执行任何文件/命令），`/v1/git/capture` 回空仓库列表；`open` 后 60s 收不到完整请求体按 `MachineServer.Timeout` 失败并释放流。

回归覆盖更新为 99 项（新增：空流上抛 jam 错误、jam 非 failed 时仍报「没有返回任何正文」、`_sse_kwargs` 只透传 5 个回调、`_stream_thread` 透传留痕、超时文案带秒数、机器 RPC 收齐请求体后回 Unavailable、`/v1/git/capture` 回空仓库、流空闲超时）。

**线上验证（2026-12-16，用户给了测试权限，经 `POST /platform/v1/channels/capy/accounts/test` 实测）**：

| 模型 | 结果 | 说明 |
|---|---|---|
| `particle-1` | **3 个账号全部成功**，正文完整返回 | 非地区锁模型，隧道 / createJam / 机器 RPC / 公共 SSE 全链路跑通，7.2–9.5s 出正文 |
| `deepseek-v4.1-flash` / `glm-5.3-flash` | 403「free version … only in US/CA/UK/AU/NZ/IE」 | 这两个是 ADS 免费模型，按出口 IP 判地区；本机出口不在名单内，属上游策略而非本 spec 缺陷。**之前测到「200 空正文」正是这两个模型**：当时空流被当成功返回，现在空流会回查 jam 事件，把 403 原因直接抛给客户端 |
| 其中一个账号偶发 | `Capy 新建会话：Capy 不可达（ClientConnectorError: Cannot connect to host api.capy.ai:443）` | 出站连接失败，一次性网络抖动；61s 才回来说明是连接建立阶段卡住，不是超时阈值问题 |

> **模型名对应关系（易踩）**：渠道里叫 `deepseek-v4.1-flash` 的模型，上游 id 是
> `deepseek/deepseek-v4.1-flash-ads`——就是那个**ADS 免费版**，所以测试必报地区 403。上游目录里
> 没有「付费版但同名」的 `deepseek/deepseek-v4.1-flash`；付费替代是
> `deepseek/deepseek-v4.1-flash-1017`（$0.3/$1.2）、`deepseek/deepseek-v4-pro`（$1.74/$3.48）、
> `deepseek/deepseek-v4-flash-0731`（$0.14/$0.28）。`glm-5.3-flash` 同理（ADS 版），付费版是
> `zai/glm-5.3-flash`（$0.15/$0.5）与 `zai/glm-5.3`（$1.4/$4.4）。要用付费版得在管理端把这几个
> 模型加进渠道的 `models`（平台密钥的窄写白名单没有 `models`，改不了）。

诊断里 `router_response` 已带上游 SSE 原文（`status`/`transcript`/`done` 等帧），请求日志的留痕透传生效。

**顺带发现并修掉的凭据泄漏**：`GET /platform/v1/channels/{name}/accounts` 的 `refresh_info` 里漏出了
`client_jwt`（Clerk 客户端令牌）与明文邮箱（`account_id` 就是邮箱、`device_name` 形如
`ai-lubricant-<邮箱>`）。原因有二：凭据键名模式没覆盖 `jwt`；身份脱敏只看键名，不看值里内嵌的账号名。
已在 `server/platform_api.py` 补 `jwt` 到 `_ACCOUNT_SECRET_KEY_PATTERN`，并在受限视图里对
`refresh_info` 再按值跑一遍 `_scrub_identity`；回归 `tests/test_platform_api_keys.py` 84 passed。
**这是服务端代码，需平台整包重发才生效**，在那之前平台接口仍会返回这两个字段。

> 渠道配置里 `auto_update_models=false` 且 `models` 只填了 3 个，所以平台侧只看到 3 个模型；上游实际目录有 74 个（`GET /channels/capy/upstream-models` 已核对）。要用付费模型得走管理端把模型加进渠道的 `models`，测试面板才会认得。


## 3. 未验证清单（必须真机过一遍才算完成）

- Cookie → Clerk 换票、`/app/me`、`/organizations`、`/orgs/{id}/api-keys` 的真实返回形态；
- 设备码 start/approve/poll 的字段名与 20s 内 connected 的时序；
- 隧道 `session-config` 帧是否带 `orgId`（带且不一致时本 spec 主动拒绝）；
- 公共 SSE 帧序与文本快照语义（前缀回退 / callId 切换 / turn dropped）；
- ADS 模型的地区判定（US/CA/UK/AU/NZ/IE，服务端按出口 IP 判，插件绕不过）；
- `/usage/balance` 的真实字段名（本 spec 按 `remainingDollars` / `remaining` / `unlimited` 宽松取值，取不到就显示「未知」）。

## 4. 风险（上游 README 自述，非推测）

- **封号**：上游作者主账号已被封；防封对齐（桌面端 16 字段、UA 版本保鲜、`capy://app` origin）只降概率。
  建议只用小号。
- **并发**：上游宿主限 `maxConcurrency=2`，本平台由选路/限流层决定，需另行配置。
- **用量**：上游不返回 token，本 spec 不自己估算（交框架），不能当计费依据。

## 5. 上游仓库本身

- 仓库：`baiz329/magpie-capy-server`（fork 自 `baijiu666/magpie-Capy`），v0.3.2，MIT。
- 形态：magpie **provider 插件**（TS + Bun，构建成单文件 `dist/index.mjs`，provider id = `capy`）。
- 规模：`src/` 5272 行，其中 `device-tunnel.ts` 单文件 1199 行。
- 上游能力：3 种登录 / 64 个模型（62 目录 + 2 个 ADS）/ 原生 SSE / 图片与 PDF 附件 / 启发式用量估算。

---

# 附录：原始核查与方案推演（2026-12-12，移植前）

### A.1 原始核查记录（2026-12-12）

| 检查项 | 命令/位置 | 结果 |
|---|---|---|
| 渠道 spec | `ls specs/channels | grep -i capy` | 无（共 123 个 spec，0 个 capy） |
| 文档 | `grep -ri capy docs/` | 0 命中 |
| 巡检状态 | `.magpie-watch/state.json`、`last-run.log` | 无 capy 记录 |
| 官方 registry | `magpie-community/plugins/registry.json` | 203 个插件，**无 capy** |
| npm | 上游 README | 上游自己声明**未发布到 npm**（npm 上的 `magpie-capy` 是无关包） |

**由此得出一条结构性结论**：`script/magpie_upstream_watch.py` 自 §4.27（2026-12-09）起已扩到「官方 registry + npm（含第三方独立发布包）」两层，但 capy **既不在 registry 也不在 npm**——是三不管的 GitHub-only 插件，两层都扫不到。巡检看不到它，不是漏报，是口径仍然覆盖不到「只有 GitHub 仓库、连 npm 都不发」的插件。要不要再扩第三层（GitHub 搜索）属于另一个决策。

### A.2 上游是什么

- 仓库：`baiz329/magpie-capy-server`，fork 自 `baijiu666/magpie-Capy`，新增**两框 Cookie 登录**（`__client` + `__session`），专为无头 Linux 服务器设计。
- 形态：magpie **插件**（TS + Bun，`dist/index.mjs` 单文件，provider id = `capy`），不是 HTTP 网关，也不是 spec。
- 规模：`src/` 5272 行，其中 `device-tunnel.ts` 单文件 1199 行。
- 能力：3 种登录 / 64 个模型（62 目录 + 2 个 ADS，动态目录 + 静态兜底）/ 原生 SSE 流式与非流式 / 图片与 PDF 附件（files 通道，单文件 250 MB）/ 用量按启发式估算。

### A.3 它在我方是什么（口径更正，2026-12-13）

用户指出得对：它看似「插件」，实际就是我方「渠道 spec」的等价物。magpie 插件对外注册的是
**provider**（`provider.id = capy`），钩子是 `login`（多来源凭据 → auth 记录）、`models`，
并在路由层挂 OpenAI 兼容 `GET /models` 与 `POST /chat/completions`——对应我方 spec 的
`init_auth / refresh_auth / fetch_models / stream_chat / non_stream_chat`。两边差别只在
**搬运形式**（magpie 插件跑在用户机器上，我方 spec 跑在网关进程里），不在职责。

所以移植判据不是「它是不是插件」，而是「它的聊天实现里有没有我方运行时拿不到的东西」——
答案是有且只有一个：**设备隧道**（见 §4）。其余（Clerk 换票、模型目录、SSE、附件、用量）都是纯 HTTP，可以直接写成 spec。

### A.4 能力对照（移植前：我方全空）

| 能力 | 上游 v0.3.2 | 我方现状 |
|---|---|---|
| 登录 | 本机客户端导入 / 浏览器登录 / 双框 Cookie | 无 |
| 模型目录 | 动态 + 静态兜底，64 个 | 无 |
| 聊天 | createJam + Public API 的 `/threads/{id}/stream`（原生 SSE） | 无 |
| 附件 | 图片/PDF 走 Capy files 通道（分片上传 + 预签名 PUT） | 无 |
| 用量 | 估算上报（CJK 1 token/字，其余 1 token/4 字符） | 框架本就有估算兜底，接上即得 |
| tools | 只有 `PromptToolBridge` 提示词约定，无原生 function calling | 框架有文本围栏解析，可复用 |
| 设备层 | 常驻 WSS 设备隧道 + machine RPC（bash/files/worktree） | **无对应物** |

### A.5 为什么不能「只写 fetch_models + stream_chat」

上游聊天主链路（`src/application/chat.ts`）是四段，不是一次 HTTP：

1. `device.ensure()` —— 每账号 single-flight，确保设备已配对且 **WSS 隧道 ready**（`device-tunnel.ts` 的 `connect()` 要等到 `ready` 帧）。
2. `createJam`（App API，Clerk JWT）—— **必须带 `device: {deviceId, workspace}`**；`CONTRACTS.md` §3.5 写明 projectless 线程不带 device 直接 400，且响应里 `primaryMachine.kind` 必须是 `device`（返回 cloud 机器时插件主动报错）。
3. `getJam` 检查阻塞态：`ask.kind=credits` → 402，`desktop` → 503，其它 → 502。
4. Public API `GET /threads/{jamId}/stream?until=run` 收 SSE（这一步才是标准 HTTP）。

Public API（`capy_` key）只能拉目录、传附件、收流、查用量，**不能建会话**——没有纯 HTTP 的建会话入口。所以「只写 `fetch_models` + `stream_chat`」这条路不通。

### A.6 三个方案（当时列的三选一）

| 方案 | 内容 | 代价 | 结论 |
|---|---|---|---|
| A 不接 | 只在文档登记「已识别，不移植」 | 0 | 最稳；缺一个渠道 |
| B 只读半边 | 只做 Cookie 登录 + 模型目录 + 用量查询（Public API 部分），不提供聊天 | 中（登录换票 + 目录） | 价值低：目录能看不能用 |
| C 全链路 | 常驻 WSS 客户端（设备配对 + hello/ready/ping-pong + machine RPC）+ 单文件 spec | 中高：**不用加依赖**——`requirements.txt` 已钉 `aiohttp==3.11.10`，用它自带的 `ws_connect` 做客户端即可；剩下是进程内长连接生命周期、每账号一条隧道、`interruptJam`/断流收尾 | 可行，属 spec 内自管长连接（非典型用法） |

C 的技术现实：

- spec 是单文件 Python 类、按请求 exec 进 FastAPI 进程；**可以做进程级长连接**（模块级单例 + 首次调用时 `asyncio.create_task`，用 `SCHEDULED_TASKS` 保活），但这是非典型用法，要自己管重连、idle 心跳（15s）、账号级 single-flight。
- **依赖不是问题**（2026-12-13 更正）：`requirements.txt` 里 `aiohttp==3.11.10` 是既有依赖，`aiohttp.ClientSession.ws_connect` 就是 WebSocket 客户端，设备隧道不需要新增包。（此前误判为「需新增 websockets」，依据是系统 python3.9 的 pip list——那不是部署环境。）
- 隧道那头的 machine RPC 意味着 **Capy 的 agent 能读写我们服务器的工作区**（`files` 档默认开）。`bash` 档上游默认就是关的（`MAGPIE_CAPY_MACHINE_TOOLS=files`），我们这边应固定 `off`，只聊天不给工具。

### A.7 风险（上游 README 自述）

- **封号**：作者主账号已被封；插件做的防封对齐（桌面端 16 字段顺序、UA 版本保鲜、`capy://app` origin）只能降低概率。建议只用小号。
- **地区锁**：两个 ADS 免费模型（`zai/glm-5.3-flash-ads`、`deepseek/deepseek-v4.1-flash-ads`）按**出口 IP** 判定，只放 US/CA/UK/AU/NZ/IE，其它地区 `region_unsupported`，请求头绕不过。
- **并发**：上游宿主限制 `maxConcurrency=2`；我们这边由选路/限流层决定，需要另配。
- **用量**：上游不返回 token，所有 usage 都是估算值，不能当计费依据。
- **每轮新会话**：上游没有追加消息的契约，每次请求新建一个 jam；prompt 上限 100 万字符。

### A.8 当时的待定项（2026-12-13 已定）

1. 要不要接 → **接了**（方案 C 全链路）。
2. 长连接形态 → **spec 进程内**（模块级单例 + `aiohttp.ws_connect`），不起独立进程。
3. machine 能力 → **固定只聊天**：任何 machine RPC 回 `MachineServer.Unavailable`，不暴露服务器文件面。

### A.9 参考

- 上游 README / `spec/CONTRACTS.md`（端点、Clerk 换票 azp 规则、jam 16 字段、ADS 地区判定）
- 上游 `spec/adr/010-gateway-owns-failover.md`（多账号轮换归网关，插件只透传 429/401）
- 本仓库：`specs/SPEC_GUIDE.md`、`docs/providers/code-channel.md`、`script/magpie_upstream_watch.py`
