# Marvis 三方实现对比（2026-12-12）

对照三个 GitHub 公开实现与本仓库 `specs/channels/marvis_code_channel.py` 的协议差异。
只写「能从源码/注释读到、有据可查」的差异；标「未验证」的是两方口径冲突、需要真机复核的点。

## 一、三个仓库是什么

| 仓库 | 形态 | 版本 | 关系/来源 |
|---|---|---|---|
| `try2223/magpie-marvis-2api` | magpie 插件（npm ESM，跑 Bun） | 0.2.74（HEAD 2026-12-12） | MYCF711/magpie-marvis 0.2.x 线的社区续作，协议注释最细 |
| `facron2004/magpie-marvis-fix` | magpie 插件（npm ESM） | 0.2.58 | 自述「从已暂停维护的 MYCF711/magpie-marvis(0.2.57) 继续」，补 beacon DLL 桥 |
| `yy158358/Marvis-proxy-public` | Python 独立反代（OpenAI/Anthropic/Responses + 生图 + 控制台 + SQLite） | 0.3.8 | 完整反向代理，Windows/Linux/Android/Docker 多平台 |

我们的 spec 是单文件 Python 渠道 spec，对齐的是 magpie-marvis **0.3.2/0.3.3** 口径（比前两个 0.2.x 新），出站靠「节点执行器 marvis-exec + 客户端运行时」，不是网关本地出票。

## 二、关键差异矩阵

### 1. 架构 / 出站形态

| 维度 | 我们 spec | 2api(0.2.74) | fix(0.2.58) | proxy-public(0.3.8) |
|---|---|---|---|---|
| 运行载体 | 平台渠道 spec，exec 进 FastAPI | magpie 插件 | magpie 插件 | 独立 Python 服务 |
| 聊天出站 | 节点(agent/exec)本机签票直连 → 回落本机 node/python worker | 插件内 fetch，本机 uskey-service 出票 | 插件内 fetch，本机 beacon DLL 出票 | 本服务 urllib + 连接池出票 |
| 设备指纹绑定 | 一机一号（exec 绑定账号） | 无 | 无 | 账号级 qimei36 / guid 存 SQLite |
| 依赖 | 客户端 Beacon SDK（node napi / Windows python SDK） | 可选 native/ 或本地 uskey-service | beacon_wrapper.dll + shim | 6 条出票通道（见 §3） |

### 2. 登录 / 鉴权

最大的分岔。我们**砍掉了网页扫码**（结论：网页票过了 token 层、在风控层被标死，聊天必 403/4100404），强制「节点手动登录」；三个仓库**都保留网页 OAuth**。

- 三仓库共用的事实：`marvis_oauth?login_type=QC|WX` 换 code，成功是 **302 + Set-Cookie**（不是 JSON）；必须带 `Ual-Access-Guid`（缺 → -109，带但 code 假/过期 → -107）；`redirect: manual`，跟着 302 会丢 Cookie。
- **proxy-public 的关键修法**（`cap/login.py` 注释）：兑换 code 时就带上**完整设备上下文**（`Ual-Access-MarvisExt` + `X-Device-GUID` + `Ual-Access-Login-Type=6`），并明确写「早先只发 Ual-Access-Guid → 之后所有带票对话 403/4100404」。这是「网页票是不是真死」的另一种解释：死的是**只在聊天时补设备头**的网页票，不是网页票本身。
- ⚠ **未验证**：我们 11-28 / 12-06 两次实测「网页票 + 真 uskey + 真 qimei 仍 403」，与两 magpie 插件「网页 OAuth 能聊天」的口径冲突。建议按「兑换时带全设备头」重测一次；若成立，可把网页扫码登录捡回来（部署门槛大降）。

### 3. uskey 出票通道

| 通道 | 2api | fix | proxy-public | 我们 |
|---|---|---|---|---|
| 本地 uskey-service（bus_info 现签） | ✅ | ❌ | ❌ | ❌ |
| Windows beacon_wrapper.dll（ctypes/WinDLL） | ❌ | ✅(shim) | ✅ | ❌（用 node napi） |
| node beacon_napi.node | ✅（可选 native/） | ✅（可选 native/） | ✅ | ✅ |
| 纯 Python 实现(pure) | ❌ | ❌ | ✅（公开版是骨架） | ❌ |
| Android 本机 .so + bionic shim | ❌ | ❌ | ✅ | ❌ |
| qemu-user（x86_64 Linux 跑 aarch64） | ❌ | ❌ | ✅ | ❌ |
| 随机串兜底 | ✅（必 403） | ✅（必 403） | ✅（必 403） | ✅（必 403） |

共同点：随机 uskey 现在必 4100404；uskey 必须按**本次请求 bus_info** 现签，且 bus_info.model 与请求体 model 一字不差。proxy-public 是唯一覆盖 Android/qemu 的纯 Python 反代。

### 4. 请求头 / MarvisExt

- 共识（我们一致）：`RAuthorization: Bearer placeholder`（实际写作 Authorization: Bearer placeholder）、`Ual-Access-Openid/Access-Token/Guid`、MarvisExt 紧凑 JSON 无空格、`Marvis-Protocol-Version: 1000`。
- **UA**：我们与 2api 严格要求 `AsyncOpenAI/Python 2.32.0`（换别的 → 4100404）；proxy-public 说「UA 任意」（默认 `python-urllib/3`）——口径冲突，未验证。
- **Login-Type**：我们和 2api 是 QC=1 / WX=2；proxy-public 对话链路默认 `marvis_login_type=6`（注释：PC 客户端维度，与加号时的 QC/WX 不是一个维度）——⚠ 未验证，但它是唯一说「6」的实现，而我们 spec 注释明确写「早期口径 6 已失效」。
- **MarvisExt 字段**：我们与 fix 都是十一项（含 `clientPlatform` / `clientPlatformVersion`，qimei36 缺真值则整条不发）；2api **少了 clientPlatform 两项**（0.2.74 的 osVersion 还写死 `Windows-10-10.0.26200`）。proxy-public 分 `profile=client`（含 clientPlatform）与 `legacy`（不含），另有可选 `subScene`。
- 2api 独有的 `/v3/*` 业务接口签名：`md5(query + ts(ms) + accessKey + nonce)`，accessKey 与我们相同（`fpzkeTlcGLVP37qiOWd29MyaOqaJYxMi`）；我们只用这套签名续票，2api 还用它打钱包。

### 5. 模型目录

| 维度 | 我们 | 2api(0.2.74) | proxy-public(0.3.8) |
|---|---|---|---|
| 列表来源 | 人工维护，3 条实测过 200 的 | config_defaults.yaml 25 槽位里挑 8 条 | models.json + 模板增量合并 |
| 槽位名 | `hy4` / `deepseek-v4.1-flash-official` / `main-auto` | `deepseek-v4.1-flash-external` / `deepseek-v4-pro-external` / `hy3-preview-agent`(+real) / claude-sonnet·opus / gpt-5.4 / hunyuan-turbos-vision | `main-auto` → deepseek-v4-1-flash-261017、`deepseek-v4-pro-external` 防降级、`deepseek-v4-flash-external` 等 |
| 别名归一 | 无（裸名必 400） | MODEL_ALIASES + LEGACY_DISPLAY_ALIASES + 槽位↔显示名双向映射 | alts 别名 + `X-Marvis-Resolved-From` |
| 不可用名单 | 无 | UNAVAILABLE_MODEL_IDS 本地 404 拦 | 无 |
| reasoning 档位 | `_MARVIS_EFFORT_FOLD` 折三挡 | variants（low/high/max）声明给 Codex/DSH | reasoning_budget |

槽位体系 0.2.x 与 0.3.x 不同：2api 主槽位是 `deepseek-v4.1-flash-external`（显示名点号 v4.1），我们实测可用的主槽位是 `main-auto`（路由到 deepseek-v4-1-flash-261017）。名字不可直接互通。

### 6. 续期（refresh_token）

三方一致：`POST /marvis_client_login/marvis_refresh_token`（GET `/v3/marvis_refresh_token` 是死路，恒 -109）。

- **body 形状分岔**：2api 与 proxy-public 发 `{"userInfo":{"openId","refreshToken","accessToken","loginType":"Marvis"}}`（loginType 恒字符串 `"Marvis"`，带 refreshToken，不带 guid）；**我们**发 `{"userInfo":{"openId","accessToken","guid","loginType":QC|WX}}`（**没有 refreshToken、多了 guid、loginType 是 QC/WX**），另有 legacy 路径兜底。
- ⚠ **未验证/高风险**：我们续票能过（11-04 实测 + 每小时调度），但 body 形状与另外两家不同——上游若收紧，我们缺 refreshToken 的写法可能先挂。建议拿真号再验一次是否仍 `code:0`。
- 三方共识：refresh_token 成对轮换，续期必须**串行**（并发两次后拿到的打掉先拿的）；FATAL 码只认 -107/-101，-109 是参数错不是账号错。

### 7. 额度 / 钱包

- proxy-public 有 `POST /v3/marvis_get_wallet`（返回 total_tokens/used/frozen/avail，签名头同 §4）做额度展示；我们**不查钱包**，只在 chat 回 402/403 + `code 3000001` 时 TemporaryFreeze 到次日。
- fix README 给计费口径：日 1000 万**计费** token，`缓存读取×0 +（输入+输出）×0.5`。我们没有这个口径沉淀，值得核对后写进注释。

### 8. 图片

- **视觉输入**：2api 有完整归一（http→data URI、裸 base64 补头、Anthropic image→image_url，20 MiB / 私网 SSRF 拦截）；我们 spec **完全没有 image 处理**（grep `image` 零命中）。
- **文生图**：proxy-public 独有（`POST /v1/images/generations`，走上游 `/marvis-vedas-image/rpc` 的 JSON-RPC，MarvisExt 可省略，60–110s）。我们与两 magpie 插件都不支持。
- 固定事实：Marvis 只接受 OpenAI `image_url` + `data:image/...;base64` 形态。

### 9. 工具 schema / 内容过滤

- **工具 schema**：三方都修「function.parameters 缺顶层 `type:"object"` → 400/3000101 invalid parameter」。我们额外删上游不认的 `\p{…}` pattern 并补 additionalProperties；2api 只补 type；proxy-public 把空 parameters 补成 `{type:object,properties:{}}` 并剥 null description。方向一致、细节互补。
- **内容过滤**（上游 403 + 非法请求，我们记 4100406）：
  - 2api：把 system 首行换成用户自定义兜底句重试一次（plugin option「提示词首行替换」）；
  - proxy-public：护栏等级（0 规则 / 1 注入零宽字符 U+2060 / 2 加前缀 / 3 system 降级）；
  - 我们：system/developer 挪到顶层 `system_prompt`（messages 里的 system 一律 403 4100406）+ 客户端提示词指纹交给框架剥除。
  - 实测口径：2api 与本仓库（12-09）都确认 Marvis **接受** system 开头的客户端身份句，但 messages 里带 system 角色会 403 → 三类实现都把它拆到顶层 system_prompt。

### 10. 错误语义

| 现象 | 我们 | 2api | proxy-public |
|---|---|---|---|
| 额度耗尽(code 3000001) | 402/403 → TemporaryFreeze 到次日 | 透传（未显式冻结） | 透传 code |
| 登录过期(4100403/401) | CredentialInvalid | sign_in_expired + `X-Magpie-Sign-In` | code 透传 |
| 上下文超限(3000100) | main-auto → deepseek-v4-pro-external 重发一次 | **502** 让宿主换下一家 | 透传 |
| 实际路由模型 | 读 `Marvis-Actual-Model` 落 last_actual_model | 流式里把 `"default"` 回显成展示名 | probe_slot 读 `Marvis-Actual-Model` |

「3000100 超限」我们与 2api 做法相反：我们换大上下文槽位重发，2api 直接转 5xx 甩给宿主。这是值得留意的取舍差异。

## 三、可直接借鉴 / 要对我们 spec 补的

1. **视觉输入归一**（高价值）：2api 的 image_url / data URI / Anthropic 三态归一 + 私网与大小拦截，可移植成 spec 内的消息归一钩子。
2. **模型别名归一**（高价值）：2api 的 MODEL_ALIASES（数字下标）+ LEGACY 显示名双向映射，防「升级即打断在用的旧路由」；我们目前没有别名层，旧 id 直接 400。
3. **续期 body 形状复核**（高风险）：拿真号验证我们 `{guid,loginType:QC|WX}` 与两家 `{refreshToken,loginType:"Marvis"}` 是否等价可用。
4. **网页扫码登录复核**（高价值+高风险）：proxy-public 的「兑换时带全设备头」结论若成立，可把砍掉的 QR 登录捡回来。
5. **额度/钱包**：`/v3/marvis_get_wallet` 可作账号额度展示（签名头已有 `_refresh_signed_headers`，改 query 即可复用）。
6. **计费口径沉淀**：fix README 的「缓存×0 + 输入输出×0.5」补进 spec 注释/文档。
7. **Login-Type=6 之谜**：proxy-public 对话链路用 6、我们注释说 6 已失效——需真机定一个。

## 四、验证状态

以上差异均由源码/注释直接读出（三方仓库均为 2026-12-12 拉取当日 HEAD）。标「未验证」的三项——网页票可用性、Login-Type/UA、续期 body 形状——需要真机各跑一次后回填本节；不要仅凭本文改写 spec。

---
参考源码位置（本次临时克隆，不随仓库提交）：`/tmp/mv/try2223_magpie-marvis-2api`、`/tmp/mv/facron2004_magpie-marvis-fix`、`/tmp/mv/third`。
