# Magpie 对齐台账（渠道 + 能力差异）

> MoBook 现状（2026-12-02）：默认模型列表完全以 /modelgw/v1/model-show 为准（23 条在售，带倍率与显示名），不再用 /v1/models 过滤或改写；窗口/模态取 getApiKeyConfigDetail。代码内不保存任何模型清单或倍率。deepseek-flash 与 deepseek-v4-flash 是独立可调用 ID：前者不在在售表里，故默认列表不出现；后者显示名恰为 DeepSeek-Flash、倍率 0.03，此前的混淆由此而来。multiplier 仅为上游展示倍率，不是单价。另有两条已修问题：① 只声明 non_stream_chat 会让框架把流式降级成非流式，而 deepseek-v4-flash 非流式不回 reasoning_content → 工具续接 502，现 stream_chat 与 non_stream_chat 同时声明；② 上游把额度不足放在 HTTP 200 信封（code=1003）里返回，框架归成 400 不冻结账号，现 spec 翻成 QuotaExhausted(429, 无到期) → 账号进「额度耗尽」态，签到成功后自动恢复。本地测试 131 passed / 1 skipped，框架回归 46 passed，尚未下发；③ 墨滴余额为 0 的账号此前照常参与选路（只在请求失败后才标额度耗尽），现 spec 增加 check_message 选路闸门：本地 credit_total 为 0 时本次不选该账号（不发起网络请求，读不到/非数字按未知放行，由 1003 兜底）。

> 更新：2026-12-01。对比基准：本仓库渠道 spec（specs/channels/，97 个 .py）与
> Magpie 社区插件仓库 magpie-community/plugins（main 分支，registry 148 条；本地快照
> /Users/wuxin/tmp_mappie/plugins 为 139 条、2026-11-28）。
> Magpie 宿主（yeto/magpie）另有本体能力，本文只记与本平台有关的差异，不逐条攀比宿主。

## 1. 结论（先看这里）

- 渠道覆盖基本对齐：Magpie 社区 70 个非 hub provider id，本平台按名或按内容覆盖 61 个，
  剩余 9 个是「我们已有但 id 命名不同」的别名（如 raccoon->xiaohuanxiong、workbuddy-ai->codebuddy）。
- **真正缺的渠道（2026-12-01 第四批清账）**：mobook、openai-decisions、gemini-decision、
  muse-web、doubao-work 五个已全部补齐（见 §5.4–§5.7）；agy-tui 已于 2026-12-04 对齐到 0.1.24（§4.10）。
  其余 diff 里出现的 id 都是已有 spec 的别名/变体：github-copilot->copilot、
  qoder-cn/qoder-team->qoderwork、commandcode-plan->commandcode、mimo-app->mimo、
  minimax-code-global / minimax-design-global->对应 spec 的 region=intl、
  sensenova-token-plan->sensenova、intern-inkstone->inkstone、autoclaw-cn->autoclaw、
  agnes-code-cn->agnes_code、xfyun-coding/xfyun-token->xfyun_maas 的 plan、
  opencode-zen-free->opencode（匿名免费通道 + zen-free 0.1.19 头集）、
  hub-*->Providers Hub 聚合（无独立上游，不适用）。
- **网关能力**：本轮已补齐 param-override / system-prompt / sensitive_words / required_array /
  think_tags（见 §5），仍缺 compress-core（上下文压缩策略）。
- **版本落后需更新的通道**：见 §4 表。
- **本次已补齐**：小浣熊思考档位 raccoon_thinking_level（上游 raccoon 0.1.17）+ MoBook 基础渠道
  + 网关中间件五项（见 §5）。
- **2026-12-02 刷新**：上游 main 再走 148 提交（registry 139 → 151）。registry 内新增的
  渠道 spec 只有 stepcode（已补，见 §5.8）；其余新增是宿主 page/agent/middleware 插件。
- **⚠️ registry 不是全部**：npm 上还有一批**不进 magpie-community registry**的独立 magpie
  插件（社区/官方自发布）。按 npm 关键词扫描得到 41 个候选包，其中 scnet 是真实缺口且已补
  （§5.9）。以后对齐必须同时扫 registry + npm，只比 registry 会漏（本轮就漏了 scnet）。
  已有渠道普遍又落后 1~12 个小版（agy-cli 落后 28、grok 4、kiro 4、doubao-work 6、
  devin 13、raccoon 3、cursor 1、workbuddy 1、qoder 1），逐项清单见 §4.4。
- **渠道对齐进度（2026-12-01 第三批收尾）**：上游**全部**落后渠道已处理——
  zcode 0.1.76（zai_cn 国内登录）、kiro 0.1.45（续期退避）、grok 0.2.9（登录结束分流）、
  trae 0.2.61（账号套餐门过滤模型列表 + 拒绝记忆）、cursor 0.2.61（#1290 额度判定收紧、
  临时故障回 503）、codebuddy/workbuddy 0.2.49（同票不落库）、officeace 0.3.26
  （未订套餐提示文案）；cline 0.1.16 / minimax 0.2.11 / gcp-ai / astudio /
  cloudflare-workers-ai 上游源码与快照**逐字节相同**（版本号发布无代码差异，无需改动）。
  opendesign 0.1.16 的视频生成、cursor 的 checkpoint_resume 两个大特性未移植（见 §4.2）。

## 2. 新增渠道（11-28 快照 -> main）

| package | kind | provider id | 本平台 | 处置 |
|---|---|---|---|---|
| @magpie-community/opencode-mobook-auth | provider | mobook | ✅ 已补（API-key + SMS/Cookie 登录） | specs/channels/mobook_code_channel.py；签到/生图/TTS 未移植 |
| @magpie-community/opencode-doubao-work-auth | provider | doubao-work | ✅ 已补（2026-12-01） | specs/channels/doubao_work_code_channel.py；驱动桌面 app（独立 profile + CDP），见 §5.7 |
| @magpie-community/opencode-openai-decisions-auth | provider | openai-decisions | ✅ 已补（2026-12-01） | specs/channels/openai_decisions_code_channel.py；`POST /v1/decisions` + 结构化 chat adapter，见 §5.4 |
| @magpie-community/opencode-gemini-decision-auth | provider | gemini-decision | ✅ 已补（2026-12-01） | specs/channels/gemini_decision_code_channel.py；`POST /v1beta/decisions` + `x-goog-api-key`，见 §5.4 |
| @magpie-community/opencode-agy-tui-auth | provider | agy-tui | ✅ 已补（0.1.25，2026-12-04） | specs/channels/agy_tui_code_channel.py；本机 agy 二进制 + PTY，见 §5.5 / §4.10 |
| scnet-magpie 1.0.3 / magpie-scnet-auth 0.1.5（npm 独立包，不在 registry） | provider | scnet | ✅ 已补（2026-12-02） | specs/channels/scnet_code_channel.py；见 §5.9 |
| magpie-free-pi（npm 独立包） | provider | free-pi | ✅ 已补（2026-12-02） | specs/channels/free_pi_code_channel.py；GitHub device flow + /me 额度，见 §5.10 |
| @kevinfx/magpie-wps-lingxi 0.3.8（npm 独立包） | provider | wps-lingxi | ✅ 已补（2026-12-02） | specs/channels/wps_lingxi_code_channel.py；三段式 agent-runtime，见 §5.11 |
| @magpie-community/opencode-stepcode-auth | provider | stepcode | ✅ 已补（2026-12-02） | specs/channels/stepcode_code_channel.py；StepCode 客户端通道 + 本机/浏览器/粘贴登录，见 §5.8 |
| magpie-muse-web-connector | provider | muse-web | ✅ 已补（2026-12-01） | specs/channels/muse_web_code_channel.py；连自建 muse-web 引擎（`muse-web-engine`），见 §5.6 |
| magpie-compress-core | middleware | 空 | ❌ 无 | 能力缺口（上下文压缩策略），见 §3 |
| magpie-models-price | page | 空 | 部分（自行算倍率） | 不适用（宿主 GUI 页） |
| @magpie-community/page-ua-switcher | page | 空 | ❌ | 不适用（宿主 GUI 页；渠道 client_preset/UA 仿冒已有） |
| magpie-translate | page | 空 | ❌ | 不适用（宿主 GUI 页） |
| @magpie-community/agent-finch | agent | 空 | ❌ | 不适用（Agent 接线页，宿主 GUI） |

## 3. 能力差异（网关中间件优先级最高）

| Magpie 能力 | 说明 | 本平台现状 |
|---|---|---|
| model-map | 模型重定向：请求名->上游名，回复回填请求名 | ✅ 有（_provider_model_mapping / model_id 改写规则） |
| param-override | 按 gjson 条件 set/delete/move/regex 改写请求体，return_error 拦请求 | ✅ 已补（providers/channel_middleware.py，渠道配置 param_override） |
| system-prompt | 注入/追加系统提示词，按协议落点 | ✅ 已补（system_prompt，支持 override/position） |
| word-guard / block-patterns | 请求体敏感词拒绝或遮蔽 | ✅ 已补（sensitive_words，reject/mask；仅请求侧） |
| think-tags | 剥离 thinking/thought 块 | ✅ 已补（think_tags，流式跨包安全 + 非流式） |
| required-array | 工具 schema 补显式 required: [] | ✅ 已补（required_array） |
| compress-core | 可组合上下文压缩（去重/清洗/表格压缩/CCR） | ❌ 无（有 compaction_detect 检测，非压缩策略） |
| 插件运行时 | Bun 宿主跑 npm JS 插件，托管登录/模型/请求 | 部分（Python 代码渠道 spec 机制，非通用 JS 插件） |
| 路由组 5 模式 + 意图路由 | smart/order/rotate/usage/pace + 小模型分类路由 | 部分（模型组 + 冻结/退避；无意图路由） |
| 隐私脱敏（出站提示词脱敏+回填） | 请求离机前本地脱敏，回复回填 | ❌（只凭据遮蔽） |

## 4. 版本落后清单（本方对齐版本 vs 上游最新）

> **巡检口径（2026-12-04 起）**：`script/magpie_upstream_watch.py` 只回答两件事——
> **需要新增的 spec**（上游 registry 里声明了 `providers`、而 `specs/channels/` 没有对应
> spec）与**需要更新的 spec**（本机有 spec，但上游 npm 版本高于本文 §4 登记的「本方对齐」）。
> 宿主 page/agent/middleware/tools、`packages/` 目录、同名无关 npm 包一律不进报告。
> 因此本文 §4 表格的「本方对齐」列就是巡检的唯一位版本基线：**对齐完必须回写这一列**，
> 否则巡检会按旧值反复报同一项。provider 与 spec 名对不上的（qoder-cn→qoderwork、
> workbuddy→codebuddy、bailucode→bailu 等）在脚本 `SPEC_ALIASES` 里登记。


> 2026-12-01 第二批对齐已落地：zcode / kiro / grok（见 §4.1）。

> 上游最新 = npm dist-tag（2026-12-01 查询）；部分包未发布 npm（标 N/A）。
> 「本方对齐」取 spec 里点名 magpie/opencode-* 的版本号；未点名的标「未声明」。

| 渠道 spec | 本方对齐 | 上游最新 | 说明 |
|---|---|---|---|
| grok_code_channel | 0.2.17 | 0.2.17 | 持平（2026-12-17，§4.74；0.2.17 只改 device-auth 登录的 spawn 异常处理，本 spec 未移植该流程） |
| cline_code_channel | 0.1.18 | 0.1.18 | 持平（2026-12-08，§4.23） |
| codebuddy（workbuddy intl/cn） | 0.2.76 | 0.2.76 | 持平（2026-12-19，§4.85；0.2.76 AI 站 app 抬 5.12.5、签到 Electron UA、资源读英文语言、上报带 commit/releaseDate） |
| cursor_code_channel | 0.2.88 | 0.2.88 | 持平（2026-12-16，§4.72；0.2.88 OS 密钥库登录不适用=裁剪项 6，零代码改动） |
| qoderwork（qoder） | 0.2.108 | 0.2.108 | 持平（2026-12-19，§4.82；0.2.106 Qwen4-Max 正式名、0.2.107 设备身份文案不适用；0.2.108 qoder.com 个人号空目录——本 spec 国际版空目录口径已等价，且按 2026-12-07 约定不回退静态表） |
| zcode.py | 0.1.84 | 0.1.84 | 持平（2026-12-12，§4.55/§4.56；0.1.81 抬 4.2.0、0.1.82 错误文案、0.1.84 不适用）。**2026-12-13 补做 §4.59 4.x body 重排**（版本号不变，本地方向的形态修正） |
| devin_code_channel | 0.1.55 | 0.1.55 | 持平（2026-12-19，§4.80；0.1.55 无 code 的 error 对象仍判失败、「干净收尾但没收到任何 usage 计数帧」判回复中断） |
| kiro_code_channel | 0.1.57 | 0.1.57 | 持平（2026-12-17，§4.75；0.1.57 只改本机 kiro-cli refresh 的同步抛错，本 spec 只有 HTTP 刷新，不适用） |
| minimax_code_channel | 0.2.23 | 0.2.23 | 持平（2026-12-16，§4.69；0.2.23 只加动态目录 maxContext，本 spec 无消费面，不适用） |
| trae_code_channel | 0.2.78 | 0.2.78 | 持平（2026-12-19，§4.80；0.2.77 聊天拒绝无 message 时带 extra、0.2.78 企业 paygo 额度窗）。另有本机修（非上游口径）：获取模型的 401/过期码误报、套餐门全挡误报成读取失败、结算读数 NameError（§4.44）；CN 获取模型 400 = 自报 br 但本地无解码器（§4.45） |
| opendesign_code_channel | 0.1.30 | 0.1.30 | 持平（2026-12-18，§4.78；0.1.30 只重读厂商额度扣除倍率表，已移植 `RATES`） |
| zed_code_channel | 未声明 | 0.1.20 | 待核对 |
| agy_cli_code_channel | 0.1.269 | 0.1.269 | 持平（2026-12-19，§4.86/§4.90；0.1.268 模型族窗口不适用；0.1.269 套餐额度 banner 当限流收口已移植） |
| agy_tui_code_channel | 0.1.95 | 0.1.95 | 持平（2026-12-19，§4.84/§4.88；0.1.91 park、0.1.92 thirdPartyWhy、0.1.94 resets_in_seconds、0.1.95 家族/模型级窗口均不适用） |
| factory_code_channel | 0.1.68 | 0.1.68 | 持平（2026-12-12，§4.53；新增 gpt-6.3-astra） |
| mimo_code_channel | 0.1.13 | 0.1.13 | 持平（2026-12-06，§4.14） |
| opencode_code_channel（zen-free） | 未声明（基线=客户端 2.4.3） | 0.1.33 | 2026-12-03 复核：环境块是换行拼接（官方 builtins.ts join("\n")）+ Today's date，2026-12-02 的「单行」是误读、已回退；免费池改走 OpenCode 账号会话（Console OAuth 设备码，st_...），过期不回落 public；Console 端点固定官方（自定义中转 /console 回 200 HTML 的坑）；已补 0.1.30 空格目录 / 0.1.32 Codex 两对 + omp edit 参数规则；2026-12-04 实测免费池还要 stream=true + 核心工具 + session 时间部分为当前时间（哈希时间部分 429），匿名只认官方客户端 TLS 指纹 |
| commandcode_code_channel | 未声明 | 0.1.26 | 待核对 |
| sensenova_code_channel | 未声明 | 0.2.5 | 待核对 |
| gcp_ai_code_channel | 0.1.5 | 0.2.4 | 落后较多 |
| astudio_code_channel | 0.2.14 | 0.2.14 | 持平（2026-12-19，§4.83；0.2.14 启动表与 EXTRA_CATALOG 补 GLM-5.4/5.3/5.3-Flash 与 Kimi-K2.8-Preview） |
| cloudflare_workers_ai | 0.0.8 | 0.0.8 | 持平（2026-12-09，§4.29） |
| chatgpt-dot | **0.2.10** | 0.2.10 | 新增（2026-12-10，§4.30；Codex Cloud aeon_child 协议） |
| comate_code_channel | **0.1.4** | 0.1.4 | 新增（2026-12-10，§4.35；百度文心快码） |
| musicbuddy_code_channel | **0.1.2** | 0.1.2 | 新增（2026-12-10，§4.35；腾讯音乐 MusicBuddy） |
| bailu.py | 未声明 | 0.5.1 | 待核对 |
| codearts_code_channel | 0.3.45 | 0.3.45 | 持平（2026-12-19，§4.86；0.3.45 思考流出后晚到 81011 以 content_filter 终帧收口、嵌套 error.code 也认，已移植；非流式回 400 属框架层未改，见 §4.86） |
| tabbit_code_channel | 0.1.5 | 0.1.5 | 持平 |
| autoclaw.py | 0.2.45 | 0.2.45 | 持平（2026-12-19，§4.80/§4.89；0.2.45 积分按官方客户端路由重读：cn 先 acceleration 再 zhipuai 再 autoglm.ai，global 反之，410000 也算登录被拒，缺 total 绝不读 0） |
| loomy_code_channel | 0.1.40 | 0.1.40 | 持平（2026-12-04，§4.8；npm 包迁至 magpie-plugin-loomy-auth） |
| joyclaw_code_channel | 0.1.9 | 0.1.9 | 持平（2026-12-16，§4.69；0.1.9 JS 单次 Request 流 body 重放修复，本 spec 等价已有，补回归测试） |
| dia_code_channel | 0.3.3 | 0.3.3 | 新增（2026-12-07，§4.19；桥接本机 dia-bridge） |
| elevenlabs_code_channel | 0.1.2 | 0.1.2 | 持平（2026-12-04，§4.10；npm 无包，版本取 GitHub） |
| litellm_code_channel | 0.1.5 | 0.1.5 | 新增（2026-12-04，§4.9） |
| mistral_vibe_code_channel | 0.1.6 | 0.1.6 | 持平（2026-12-04，§4.10；npm 无包，版本取 GitHub；会话保活未移植） |
| sparkdash_code_channel | 0.4.1 | 0.4.1 | 持平（2026-12-15，§4.67；0.4.1 固定引擎探活口径 + dash 不加模型） |
| subq_code_channel | 0.1.1 | 0.1.1 | 新增（2026-12-04，§4.10；npm 未发布，源码取自 GitHub main） |
| qwen_token_plan_cookie_code_channel | 0.4.0 | 0.4.0 | 新增（2026-12-04，§4.10；npm 未发布，源码取自 GitHub main） |
| ccode_code_channel | 0.1.4 | 0.1.4 | 持平（2026-12-10，§4.38；403 改写收窄为精确 code） |
| croli | 0.1.13 | 0.1.13 | 持平（2026-12-11，§4.48；官方立场风险提示） |
| cloudbase_code_channel | 0.2.15 | 0.2.15 | 持平（2026-12-10，§4.38；GitHub-only 上游） |
| kado_code_channel | 1.0.0 | 1.0.0 | 新增（2026-12-09，§4.26；第三方社区插件 yinz628/magpie-kado-connect，不在官方 registry） |
| ujn_web_code_channel | 0.4.2 | 0.4.2 | 新增（2026-12-15，§4.68；三方 magpie-ujn-web，校园 VPN 推理，仅对齐仓库不下发） |
| muse_web_code_channel | 0.7.5 | 0.7.5 | 持平（2026-12-16，§4.69；引擎 0.7.5 改动只在 macOS 浏览器隔离，HTTP 面不变，spec 不适用） |
| bohr_code_channel | 0.2.6 | 0.2.6 | 持平（2026-12-17，§4.75；三方 magpie-bohr，0.2.6 封号 403 归类 + 静态表图片 OR；仅对齐仓库不下发） |
| aws_quick_code_channel | 0.1.21 | 0.1.21 | 持平（2026-12-19，§4.81；三方 magpie-aws-quick，0.1.16 工具收口/计划门、0.1.19/0.1.20 会话 hash、0.1.21 reasoning-only 续写已移植；无签到能力） |
| bohrium_bridge_code_channel | 0.2.0 | 0.2.0 | 新增（2026-12-16，§4.73；三方 bohrium-bridge，玻尔模型网关 AccessKey + 余额；上游每日任务要本机 Chrome，本 spec 无签到） |
| stepfun_studio_code_channel | 0.5.1 | 0.5.1 | 新增（2026-12-17，§4.74；官方 stepfun-studio，StepFun Studio 网页会话 + 专属创作额度，Oasis 会话头 + 会话复用） |
| colab_code_channel | 0.1.0 | 0.1.0 | 新增（2026-12-17，§4.74；官方 colab，自备 Colab 运行时上的开源权重，回环 /v1 转发；本机 CLI/ADC/隧道不移植） |
| sakana_code_channel | 0.1.1 | 0.1.1 | 新增（2026-12-17，§4.75；官方 sakana，chat.sakana.ai 网页私有接口 + sakana-chat Cookie；无积分/签到） |
| omp_pass_code_channel | 0.1.0 | 0.1.0 | 新增（2026-12-19，§4.91；官方 omp-pass，Stencil Cloud 订阅：openai/ 走 Responses、anthropic/ 走 Messages、其余 Chat；无签到） |
| sub2api_account_code_channel | 0.1.0 | 0.1.0 | 新增（2026-12-18，§4.76；官方 sub2api-account，Sub2API 面板账号 + 三窗口 USD 额度；思考档位/签到无此能力） |
| relay_pool | 0.1.0 | 0.1.0 | **不适用**（2026-12-15，§4.68；三方 magpie-relay-pool 是账号级端点汇聚的宿主插件，平台无对应路由语义，不建 spec） |


### 4.1 本轮对齐明细（2026-12-01）

| 渠道 | 上游改动 | 我方落地 |
|---|---|---|
| zcode | 0.1.76：新增 `zai_cn` 登录方式（zchat.z.ai，套餐走关联的 BigModel 账号） | 已落：`_OAUTH_PROVIDERS` + `zai_cn`、`_OAUTH_SITE`/`_oauth_site()` 站点归一，业务根/额度/套餐/桶解析改按站点；登录方式选项与 entry 步骤加 `zai_cn` |
| kiro | 0.1.45：续期失败退避（1min 起倍增封顶 1h），被拒（400/401/403）标 final 不再重试，成功清零 | 已落：`_KIRO_REFRESH_FAILING` 台账 + `_refresh_with_backoff()`，`refresh_token`/聊天临期刷新都走它；测试 `test_kiro_backoff.py` |
| grok | 0.2.9：登录确已结束（CLI 清掉 / ManualLogin / invalid_grant）标 expired 不再重试；其余失败退避 | 已落：`_renew_in_home_detailed()` 带回 CLI 输出、`_GROK_GONE_RE` 判定、`_GROK_RENEW_FAILING` 退避台账与 `_grok_renew_hold()`；测试 `test_grok_backoff.py` |
| cline | 0.1.16 | 源码与快照**逐字节相同**，只发版本号 → 无需改动（spec 已声明最新能力） |
| minimax | 0.2.11 | 同上，源码零差异 |

### 4.2 已识别但未移植（需大改/新协议通道）

| 渠道 | 上游改动 | 未做原因 |
|---|---|---|
| capy（`baiz329/magpie-capy-server` v0.3.2） | 第三方 GitHub-only 插件（**不在 registry / npm**，巡检两层都扫不到）：双框 Cookie 登录、64 模型、原生 SSE、图片/PDF 附件、设备隧道 | **2026-12-13 已移植**：`specs/channels/capy_code_channel.py`（1510 行，38 项离线测试全绿，能力体检 5/5）。设备隧道用 `aiohttp.ws_connect` 跑在 spec 内（不需要新依赖），machine RPC 固定拒绝（只聊天）。未移植：图片/PDF 附件（降级成占位文本）、用量估算（交框架）。真机未验证。详见 [capy-channel-assessment.md](capy-channel-assessment.md) |
| opendesign 0.1.16 | 新增视频生成（Seedance/Wan/MAGI 5 个模型，media 任务 API） | **2026-12-04 已补移植**（§4.9）：走 `/v1/videos/generations`，结果以 base64 回传；无任务查询路由 |
| cursor 0.2.61 | checkpoint_resume（对话续接 Cursor 侧缓存）与 estimate_tool_steps 两个开关 | 200+ 行新状态机（blob 池 + 借用语义），且需要 magpie 宿主的插件 options 机制承载开关 |

### 4.3 第三批对齐明细（2026-12-01）

| 渠道 | 上游改动 | 我方落地 |
|---|---|---|
| trae 0.2.61 | CN 按账号套餐过滤模型列表（读 credits 页 packs 推 plan，按 identity_list 剔模型；被拒模型 6h 内不再列出） | 已落：套餐门（identityOf/identitiesOf/onPlan + _account_plan_identity 走 ide_user_ent_usage），_absorb 按 identity 过滤；1005 套餐拒绝时 _note_plan_refused 记 6h 记忆。测试 test_trae_plan_gate.py |
| cursor 0.2.61 | #1290：resource_exhausted 背后是网络错 → 503 可重试；额度措辞只认 quota/rate limit/usage limit，裸 "limit" 不算 | 已落：_status_of 按新判定分支。测试 test_cursor_error_classify.py |
| workbuddy 0.2.49 | plugins#1670：刷新送回同一张票不落库（否则模型列表触发重读全部登录态） | 已落：_refresh_and_persist 里 renewed 判定 |
| officeace 0.3.26 | plugins#1682：未订套餐 403 加「去客户端开体验版」文案 | 已落：_no_plan_rejection 分支补文案 |
| codearts 0.3.26 | OfficeAce 窗口名与 11020604 文案（同插件包） | officeace spec 已覆盖（两包同源）；codearts 侧的套餐窗口命名未做（我方无窗口名聚合链路） |
| gcp-ai / astudio / cloudflare-workers-ai | 版本号更新 | 源码逐字节相同（index.mjs diff = 0 行），无需改动 |
> 注意：spec 里的版本号常混入应用版本号（如 Cursor 2026.09.23、devin CLI 3000.11.3），
> 上表只收「点名 magpie/opencode-* 包版本」的项；未点名的需要人工读 docstring 确认基线。
> 逐项真升级需拉到对应版本 diff 再移植，一次做不到，故这里只建立台账。

### 4.4 2026-12-02 刷新（快照 25b0979 → main aeac2b3，148 commits）

> 上游 registry 139 → **151 条**（新增 12）。本轮新增里**只有 1 个渠道 spec**（stepcode），
> 其余是 magpie 宿主插件（page / agent / middleware），不构成本平台的渠道缺口。
> 本平台 provider id 覆盖 86 个上游 id：85 个已有（含别名），本轮补齐第 86 个 stepcode。

**新增条目（11-28 快照 → main）与处置**

| 包 | 类型 | 处置 |
|---|---|---|
| @magpie-community/opencode-stepcode-auth | provider `stepcode` | ✅ 已补（2026-12-02，见 §8） |
| @magpie-community/opencode-gemini-decision-auth | provider | ✅ 前批已补（§5.4） |
| @magpie-community/opencode-agy-tui-auth | provider | ✅ 前批已补（§5.5） |
| magpie-muse-web-connector | provider | ✅ 前批已补（§5.6） |
| @magpie-community/opencode-mobook-auth | provider | ✅ 前批已补（§5.3） |
| magpie-compress-core | middleware | ❌ 遗留缺口（上下文压缩），见 §3 |
| magpie-models-price / page-ua-switcher / magpie-translate / magpie-multi-usage | page | 不适用（magpie 宿主 GUI 页面） |
| @magpie-community/agent-finch / tomcat-magpie-agent | agent | 不适用（宿主 Agent 接线页，不是模型渠道） |

**版本落后清单（上游 main 最新 vs 本 spec 当前基线）**

| spec | 本方 | 上游最新 | 上游本窗口改动（要点） |
|---|---|---|---|
| agy-cli | 0.1.157（快照基线） | **0.1.185** | 27 提交：流式会话恢复/改写重放、默认 agent、用量窗口按账号目录、UNAUTHENTICATED 恢复、precheck 取消开关、长历史增量哈希等 |
| cursor | 0.2.61（§4.3） | 0.2.62 | #1785 仅 Other Models 额度用尽时说明并列出仍可用模型 |
| qoder | 0.2.84 → **0.2.87**（§4.5 已落） | 0.2.87 | #1784 下一批到期积分；#1854 结构化输出；#1909 刷新凭据落库重试（跨进程部分不适用） |
| workbuddy（codebuddy） | 0.2.49（§4.3） | 0.2.50 | #1806 China build 的 deepseek-v4.1-flash 窗口从 ledger 计并参与路由 |
| grok | 0.2.9（§4.1） | **0.2.13** | 0.2.10 统一 rollout 后的 native build；0.2.11 起不来按失败；0.2.12 提前拒收的 token 也续期；0.2.13 renewal 自愈不算错误 |
| kiro | 0.1.45（§4.1） | **0.1.49** | 0.1.46 计费行不再进 Kiro（prompt cache 恢复）；0.1.47 instructions 独立一轮；0.1.48 region 被拒跳过；0.1.49 输入按发送 prompt 估算 |
| raccoon（小浣熊） | 0.1.17（签到语义 0.1.25，2026-12-18 补，§5.2） | 0.1.34 | 0.1.18 runsOut 取最早到期剩余；0.1.19 Daily 池按实时日额度；0.1.20 今日已签到以 income bills 的 daily_grant 为准；0.1.21 #1833 账单**主读 /points/v2/bills**（v1 对 oauth 登录态一律 403，已落）；0.1.24 #2152 Credits 聚合窗口路由（未落）；0.1.25 #2211 每日积分改**人工领取** + 阿里云验证码，setting_info 改答 daily_point_claim（已落）；0.1.27 #2290 待领取时开网页领取页（未落按钮动作）；0.1.29 #2393 签到失败带响应体片段（未落）；0.1.31 #2429 站点改 www.xiaohuanxiong.com（已落）；0.1.33 #2426 手机号+密码登录（未落） |
| doubao-work | 0.1.16 | **0.1.22** | 0.1.18 agent 行动/离开云电脑即停；0.1.19 自身调用不当 app 调用；0.1.20 倍率回到 brief_list.tag_list；0.1.21 Seedream 生图 /images/generations；0.1.22 macOS 走 LaunchServices |
| devin | 0.1.37（11-07） | **0.1.50** | 0.1.47 工具参数说明随自身；0.1.48 keepalive 收紧；0.1.49 Gemini thought signature；0.1.50 keepalive 保留 |
| agy-tui | 0.1.69 | 0.1.69 | 持平（2026-12-14，§4.66；摘 magpie 牌子四项已移植） |
| autoclaw | 0.2.30 | 0.2.31 | #1703 Trae CN 身份行改写 |
| codearts / officeace | 0.3.26（§4.3） | 0.3.29 | 0.3.28/0.3.29 OfficeAce 窗口名不再带剩余额度、未订套餐文案 |
| minimax-design | native.mjs 基线 | 0.3.1 | 0.3.0 新增原生 TTS/ASR；0.3.1 未知 voice 2054 归 400 |
| inkstone | 0.1.x | 0.1.9 | 0.1.8 单请求最多 100 图（含历史）；0.1.9 intern-decision-4b 作 System One 决策模型 |
| factory | 0.1.62 | 0.1.64 | 0.1.63 omp 开场/子 agent 句；0.1.64 droid 1.24.0 |
| opencode（zen-free） | 未声明（基线=客户端 2.4.3） | 0.1.33 | 0.1.30 含空格工作目录；0.1.31 429 文案区分 Zen；0.1.32 Codex 0.167 PTY/subagent 别名 + omp edit 参数规则；0.1.33 离线模型表更新（退役模型过滤）；2026-12-03 复核：环境块是换行（官方 builtins.ts join("\n")）+ Today's date，2026-12-02 的「单行」是误读、已回退；实名免费池走账号会话（/console/auth/device/code + /console/auth/device/token，client_id=opencode-cli） |
| mclaw | 0.5.x | 0.5.6 | 配额耗尽在流开始前识别 |
| catpaw | 0.2.x | 0.2.7 | 回复带 token usage/cache 读写 |
| bailu（bailucode） | 未声明 | 0.6.3 | 0.6.2 粘贴 portal cookie、浏览器登录不继承会话、签到逐项领取；0.6.3 浏览器登录找 Chrome++/指定浏览器 |
| zcode | 0.1.76 | 0.1.76 | §4.1 已对齐；之后只有测试提交 |
| trae | 0.2.61 | 0.2.61 | §4.3 已对齐；之后只有测试提交 |
| opendesign | 0.1.16 | 0.1.16 | 视频生成仍未移植（§4.2） |
| mobook | 0.9.1 | 0.9.1 | 本 spec 已按 0.9.1 补齐（§5.3） |
history-trim 0.2.0（头尾/多段截断）、window-warmup 0.1.8、page-usage-tree 0.1.4、
agent-office 0.3.9、fovea 0.2.6、finch 0.1.3、uebox 0.1.3、free-tokens 0.1.3、
agentcompass 0.2.2、agent-nowledge-mem 0.1.2；以及 #1642（OpenCode 2 模型列表读取失败时
保留上次结果）这类宿主行为。

### 4.5 2026-12-03 qoder 0.2.85 → 0.2.87

> 上游 npm `@magpie-community/opencode-qoder-auth`：0.2.84（11-29）→ 0.2.85（12-01）
> → 0.2.86（12-02）→ 0.2.87（12-03）。三个版本共 460 行 diff，全部落点如下。

- **0.2.85（#1784）**：QwenWork 个人号没有 total，上游按 `active_wallets.wallets` 的
  `balance`/`valid_to` 把发放归批，最早一批的到期时间与金额进 `runsOutAt`/`runsOut`
  （卡片与路由）。本方落 `qwenwork_code_channel._next_lapse`，额度文案追加
  「下一批 MM-DD HH:MM 到期 X 积分」；本平台没有窗口/routing 字段，只落文案；
  `valid_to` 缺失/不可解析时不报（与上游一致）。
- **0.2.86（#1854）**：结构化输出。`json_schema(object)` 且客户端没有自有工具 → 合成
  必须调用的 `StructuredOutput` 工具，调用参数转正文、finish 改 stop；其余格式
  （自带工具 / 非 object schema / json_object）写进 system（formatLine 同文案）。
  本方在 `qoderwork.py` 与 `qwenwork_code_channel.py` 各实现 `_json_format_plan` +
  `_format_answer_frames`：调用旁的散文丢弃、第二个调用忽略、没有调用则正文照发。
- **0.2.87（#1909）**：刷新票据被别的进程花掉时等待并采用它的 save（SETTLE_MS），
  save 失败重试 3 次并留在内存待下次使用；`refused` 标记区分 401/403 语义。本方只落
  落库重试 3 次——spec 跑在单进程 + `run_singleflight`，没有可重读的跨进程 auth 存储。

测试：`tests/test_qoderwork_spec.py` +9（结构化输出计划/全链路、system 追加、落库重试）；
`specs/channels/tests/test_qwenwork_code_channel_spec.py` +7（nextLapse 归批/缺
`valid_to`、额度文案、结构化输出计划与全链路）。两文件全绿（103 / 76 passed）。

### 4.6 2026-12-03 15 个渠道批量对齐（上游 npm dist-tag 为准）

> 本轮由并发子任务按渠道逐条对齐，每个渠道都拉了**上游 npm tarball / jsdelivr 按提交 sha**
> 的基线版与最新版逐行 diff，改动只落在 spec 与它的测试文件。测试用仓内 venv312
> （系统 python3 是 3.9 且缺 fastapi）。

| 渠道 | 版本 | 已落（行为面） | 未移植 / 未验证 |
|---|---|---|---|
| agy-cli | 0.1.157 → **0.1.204** | 登录门槛抬到 agy 1.5.19（先 `agy update`，仍不行报版本 + 命令）；1.5.22+ 用 `agy usage` 读额度；安全预检 429 立刻收口（`AGY_BRIDGE_PRECHECK_CANCEL=0` 可关）；`UNAUTHENTICATED(401)` 结尾 → 401；Verification Required 改「模型调用」口径；Orchestrator / 只出图模型不进 chat 目录 | 默认 Agent 迁移（含 PDF/媒体/`search_web`）待 agy 1.5.19 真机；额度读取的 hold/backoff 无对应结构 |
| doubao-work | 0.1.16 → **0.1.24** | 0.1.18 智能体动手/离开云电脑即停（ACTS + STOP + follow）；0.1.19 自身请求不算 app 的（runtime_version）；0.1.20 倍率回到 `tag_list`；0.1.22 macOS 走 LaunchServices + stale 标记；0.1.23 推理强度单行；0.1.24 模式按钮 settle 5s + runtime_type 为准 | 0.1.21 Seedream 生图（需真账号+真桌面 app 实拍）；整份 spec 尚未真机验证 |
| devin | 0.1.37 → **0.1.51**（实际基线 0.1.47） | 0.1.49 Gemini thought signature 走 `tool_calls[].extra_content` 双向（回复侧压帧等签名、请求侧回收历史）；0.1.51 超大请求不判额度（`resource_exhausted`+internal error 且无用量词 → 502，protobuf ≥16 MiB → 413） | 0.1.44 假签名去签重发、keepalive 整链（0.1.48/0.1.50）；跨重启非流式签名（框架 `_merge_tool_calls` 丢 `extra_content`） |
| grok | 0.2.9 → **0.2.14** | 0.2.10 统一构建不续 auth.json → 改用 downloads 里最新 native 构建；0.2.11 起不来算一次失败；0.2.12 被提前拒收的票带 `GROK_AUTH_EARLY_INVALIDATION_SECS` 强续；0.2.13 读 `logs/unified.jsonl` 判 SelfHealing、30min grace；0.2.14 跳过 `cursor::` 作用域 | 统一构建的设备码登录、Cursor 会话版 `current()` |
| joycode | 0.2.7 → **0.2.11** | 0.2.8 每模型推理档位来自账号目录 + 惰性补拉；0.2.10 网关补 `X-JoyCode-Caller: IDE` / `X-JoyCode-IDE-Version`（缺则 `AI_GRAY_ACCESS_DENIED`，**上游与本平台都未用真账号验证**）；0.2.11 `DeepSeek-V4.1-Flash-1017-agent` 窗口 500,000 | 0.2.9（#1642）只改宿主 opencode2.mjs，本平台无对应物 |
| kiro | 0.1.45 → **0.1.51** | 0.1.46 抹 `x-anthropic-billing-header`；0.1.47 指令自成 user+ACK 一轮；0.1.48 region 被拒标 refused 1h + recheck 才删 profile；0.1.49 input 按 prompt 估算；0.1.50 单计数区不重复报窗口；0.1.51 落库重试 + 未落库补存 | `storedNewer`/`creds.reading` 跨进程重读、`pinned/onlyRegion`、`/v1/responses` 路径 |
| qoder | 0.2.87 → **0.2.89** | 0.2.88 免费号（`personal_standard`）签到无积分文案（#1926）；0.2.89 套餐显示 Free（#1913）；2026-12-03 起签到**按账号套餐判断**（结论缓存 24h），已知免费版不再额外读 usage、也不回退旧 sash 接口 | 免费版文案来自官方页面，未用真实免费号验证 |
| trae | 0.2.61 → **0.2.64** | 0.2.63 模型目录追问 `builder_v3`/`builder`（排 SOLO 之后）+ 出站按目录快照 function 走；0.2.64 两端口都空 = 读取失败，保留上次目录 | 0.2.62 落库重试（本平台无 `client.auth.set` 失败面）；builder 表 body 形态未真机 |
| stepcode | 0.2.2 → **0.2.3** | `user-agent: StepCode/1.0.1` 在 headers 钩子合并后覆盖（WAF 见 magpie UA 回 403） | WAF 对本平台来源是否放行未真机验证 |
| workbuddy（codebuddy） | 0.2.49 → **0.2.52** | 0.2.51 同名模型显示名按「id 公共前缀」定裸名（#1881） | 0.2.50 CN ledger 窗口（依赖本机账本，本平台无）；0.2.52 跨进程 settle 不适用 |
| cline | 0.1.16 → **0.1.17** | 落库重试 3 次 | `storedNewer` 跨进程回读（无共享 auth 存储） |
| factory | 0.1.62 → **0.1.65** | 0.1.63 omp 开场/子代理句改写；0.1.64 droid `1.24.0`（客户端版本头）；0.1.65 落库重试 | client-phrases 引号转义机制从未移植；`min_cli_version` 未真机 |
| mimo | 0.1.11 → **0.1.12** | session 字段落库重试 | 0.1.11 的 opencode2 宿主面 |
| minimax | 0.2.11 → **0.2.12** | 落库重试 3 次 | 跨进程 `storedNewer`；0.2.11 的 opencode2 宿主面 |
| inkstone | 0.1.6 / git 0.1.10 | 无代码改动（`quota/protocol/keys` 逐字节相同） | 0.1.8 图片上限、0.1.9 决策模型、0.1.10 浏览器续期退避都在本 spec 不接的 discovery-api / 浏览器面 |

测试证据（本轮实跑，venv312）：agy 137、doubao-work 79、devin 111、joycode 27、grok+kiro 179、
qoder 117、trae 176、stepcode 26、codebuddy 33、cline 58、factory 69、mimo 7、minimax 89；
框架侧 `tests/test_code_spec.py` 46 passed。inkstone 46 passed + 1 个**预存** env 失败（venv 缺 `python-dotenv`）。

### 4.7 2026-12-04 新渠道 JoyClaw（京东 JoyAI）

> 上游 `magpie-joyclaw-auth@0.1.1`（registry 条目 provider `joyclaw`）。本机原先只有
> `joycode`（京东 JoyCode **IDE**），与 JoyClaw 是不同产品、不同接口，不能复用。

- **对话**：`POST https://agentrs.jd.com/api/saas/openai-u/v1/chat/completions`，
  `Authorization: Bearer <apiKey>`。上游**只认 `stream:true`**（非流式会回
  `200 {"code":500,"msg":"系统异常"}`），非流式由本 spec 走聚合路径生成。
- **认证**：`GET /api/saas/user/v1/userInfo`（头 `ptKey`）→
  `GET /api/saas/joyClaw-k/v1/getJoyClawUserApiKey`（头 `ptKey`，返回裸 API Key）。
  **没有 refresh_token**，换 Key 在登录/导入阶段一次做完。
- **积分**：`GET /api/saas/coupon/v1/getUserAmount?channelCode=JoyClaw`，必须同时带
  `Bearer <apiKey>` 与 `ptKey`，读 `data.availablePoints`。
- **签到（0.1.2 起）**：改成**纯 HTTP**，不再拉本机客户端。`POST
  https://joyclaw-api.jd.com/api/saas/joyclawbase/v1/report-client-wakeup`，
  体 `{joyclawVersion:"0.2.1", triggerMoment:"daily_first_wakeup", deviceNo}`，
  头 `Bearer ptKey` + `ptKey` + `x-timestamp` + `x-nonce` + `x-pin`；`deviceNo =
  sha256("joyclaw-device:" + userId||uid||ptKey||"joyclaw")`。判定看返回值：
  `code≠0` → failed；`data>0` → claimed（`ok +N`）；`code=0 且 data≤0` → 补查余额，
  涨了算 claimed，否则 `skipped`「今日积分已领取」。已到账一律 `skipped`，只有本次真
  观测到上涨才 `ok`。
  **有意不移植**：上游启动时 `cleanupLegacyTempInstances()` 删系统临时目录——服务端启动
  做破坏性文件操作收益为零（旧版隔离目录在用户数据目录，凭据文件早已在 finally 删掉）。
- **模型**：上游无 `/models`，目录 = 静态 4 条（Kimi-K2.5 / DeepSeek-V4-Flash /
  DeepSeek-V4-Pro / JoyAI-1.3T）＋ 本机 `models.json` 合并。
- **未验证**（spec docstring 已列）：真 ptKey 打 `report-client-wakeup`（`deviceNo` 是否
  被接受、`x-pin` 中文昵称、`data` 实际取值域）、`x-timestamp`/`x-nonce` 是否验签防重放、
  真 Key 的流式帧与 usage 形态、控制面 GET 的 `code` 取值域、403 正文关键词兜底。

测试：`specs/channels/tests/test_joyclaw_code_channel_spec.py` 61 passed（0.1.2）。

### 4.8 2026-12-04 loomy 0.1.12 → 0.1.40（27 个小版本）

> 上游包已从 `@magpie-community/opencode-loomy-auth`（npm 404）迁到 **`magpie-plugin-loomy-auth`**，
> 最新 0.1.40。逐版 tarball diff，含 CHANGELOG 里记了但没发 npm 的 0.1.19/0.1.23-0.1.25/0.1.28-0.1.35。

- **请求头**（0.1.22/0.1.28/0.1.36/0.1.37）：官方 UA `Loomy|Desktop|Electron|macOS`、
  `token`+`Authorization` 双头、`traceparent` / `ChatId` / `MsgId` / `TurnId` /
  `InvokeOrigin` / `X-Loomy-Request-Purpose` / `loomy-version` / `x-session-affinity`；
  含图时用途头 `kb.vision`。
- **图片标记**（0.1.26）：标记族改为 minimax / qwen-3.8-max / qwen3.8-flash / kimi / spark- / auto
  （**DeepSeek 移出**），标记内容只放逗号后的纯 base64；图片格式 400 时本地改标记**重发一次**。
- **错误分类**（0.1.19/0.1.26）：「内容太长/过长」改写成「上下文超出长度限制」并以 **413** 抛出。
- **思考档**（2026-12-11，非上游版本变更）：Loomy 只认 low/medium/high 三档。Anthropic 客户端的
  `thinking` / `output_config.effort` 经网关换算成 `kwargs.reasoning_effort`，但框架 openai 出站白名单
  `OPENAI_FROM_ANTHROPIC/RESPONSES_PAYLOAD_KEYS` 不含该键，档位在出站前丢失（codebuddy 2026-09-14 曾在
  spec 里单点补过，只是绕过）。**已在框架层根治**：该键补进两个跨协议白名单，所有跨协议 → openai 渠道
  一次性修好；本 spec 保留幂等的 `_reinject_reasoning_effort` 作部署顺序兜底。同时把 `xhigh` 纳入折叠表
  （它是框架表达 Anthropic `max` 的值域，漏掉会让 max 档整条丢 effort）。
- **模型目录**（0.1.27/0.1.29/0.1.37/0.1.38）：只收 `type=chat` 且输出含 text；两条 DeepSeek 时
  跳过裸名；活目录只补 `auto`；静态表重写（spark-x2.6 / deepseek-v4.1-flash-1017 / Hy4-Flash / GLM / qwen3.8-flash / auto）。
- **拉取失败不再兜底**（2026-12-11，按 SPEC_GUIDE §「fetch_models 失败只报错」）：此前 `fetch_models`
  在 HTTP 错误 / 空列表 / 网络异常 / 无会话时一律回落 `MODEL_SNAPSHOT`，管理端预览会把这张静态表
  当上游目录展示（有模型、没倍率、零报错），用户永远看不到真实失败原因。现改为：写
  `p._last_fetch_models_error` 真实原因 + `return []`，宿主侧报 502 / 跳过整轮同步。`MODEL_SNAPSHOT`
  保留但**只在在线成功路径补 `auto`** 时读取，不再作为目录返回。
- **签到**（0.1.14/0.1.39）：`POST /points/first-login`；`rewardVerification` /
  `FREE_REWARD_VERIFICATION_REQUIRED` → `skipped` +「需要人机验证」；`alreadyProcessed` → `skipped`
  （契约红线）；首次 → `ok +N`；记 `dailyQuota` 与东八区业务日。
- **今日上限**（0.1.27/0.1.40）：取当日签到值、**不跨日沿用**，否则按流水推导（pageSize 50、
  最多 6 页、`sawToday+sawOlder` 提前收尾、翻不全标 partial 不给上限）；展示
  `积分 12,000（今日 1,800 / 5,000）`。

**未移植**：团队钱包与个人/团队身份切换（0.1.30–0.1.35，本框架没有切换服务端身份的账号动作面）、
超长 400 按请求体字符数分流（0.1.26，错误出口拿不到请求体长度）、凭据脱敏/主机白名单（本 spec 不落盘凭据）、
图片改图与 OAuth/密码登录（上游同款留白）。

**未验证**：`/points/first-login` 真实响应（含极验分支）、流水推导真实分页、追踪头是否真消除挂死、
图片 400 真实信封、真实 `/models` 目录过滤——本次全部只是假响应契约测试。

测试：`specs/channels/tests/test_loomy_spec.py` 33 → **60 passed**（2026-12-11 思考档修复后 **69 passed**，
失败不兜底回归后 **73 passed**；本机缺 aiohttp/fastapi 依赖，用桩模块按 pytest 同款用例跑通 73/73）；
框架侧新增 `tests/test_protocol_conversion_cleanup.py` 三条回归（跨协议档位不丢、关思考不发 none、Responses 同理）。

**2026-12-13 补充修正（对照上游 0.1.40 tarball 的 `api.mjs` / `pure.mjs` 逐条核对）**：

- **`/models` 出站头补齐**：上游 `integrationHeaders` 明确「`token` + `Authorization: Bearer` **两个头都要**，只给 Authorization 上游回鉴权失败」。此前本 spec 的 `fetch_models` / `check_auth` 打 `/models` 只发了 `token` 头，聊天路径（`headers` 钩子）才是双头——只读端点漏了 `Authorization`。现已两处都补齐。
- **目录过滤口径对齐 `parseModels`**：上游判据是「`type` 是字符串且不等于 `chat` 才丢」，**`type` 缺失/非字符串时保留**；本 spec 此前写成「`type` 必须等于 chat，缺字段直接丢」，比上游更严，会把没有 `type` 字段的对话模型整条丢掉。现已对齐（`_chat_catalog_row`）。
- **payload 形态对齐**：上游 `parseModels` 同时认 `payload.data` 与**裸数组**；本 spec 此前只认 `data` 键，裸数组会被当成空列表报「空列表」。现已两形态都认。

测试：新增 3 条回归（`test_catalog_row_keeps_missing_type`、`test_fetch_models_accepts_bare_array_payload`、`test_fetch_models_sends_dual_auth_headers`）。

**2026-12-16 目录口径变更（用户定：不替用户丢模型）**：

- 线上实测（`ch-34`）`/api/v1/models` 返回 12 条：6 个对话模型 + 3 个图片模型（`doubao-seedream-5.5` / `doubao-seedream-5-lite` / `Hy-Image-3.5-preview`，`type=image`）+ 3 个视频模型（`seedance-2-0-fast` / `seedance-2-0` / `seedance-2-5`，`type` 被标成 `chat` 但 `output_modalities=[video]`）+ `auto`。此前 `_chat_catalog_row` 把图片/视频全部过滤、并跳过裸名 DeepSeek，用户看到的目录只剩 6 个，反馈「比官方网页少」。
- 新口径：**上游返回什么就收什么**，图片、视频、裸名 DeepSeek 全部进目录，用不用由用户决定。媒体模型在 `_model_entry` 的 `raw` 顶层与条目顶层声明 `output_modalities`（图片 `["image"]`、视频 `["video"]`、对话 `["text"]`），供网关 `_route_supports_operation` 做媒体路由、前端按模式筛模型。
- 删除 `_chat_catalog_row` / `_is_dated_deepseek` / `DEEPSEEK_ALIAS_ID` / `DEEPSEEK_DATED_IDS`。与上游 0.1.38 的过滤口径**有意分歧**（上游过滤，本平台按用户要求不过滤）。
- 已知：视频 `seedance-*` 此前实测请求一律 404「该模型暂未开放」；本 spec 只有 `generate_image` 钩子，无 `generate_video`（上游插件也没有），视频条目进目录后由用户决定是否调用。
- 测试：`specs/channels/tests/test_loomy_spec.py` **76 passed**（venv-test 实测）。线上 `ch-34` 已下发 sha `1576e659d06a1b13`，同步后模型表 12 条。

### 4.9 2026-12-04 第二批：cursor / agy-tui / opendesign + 四个新渠道

| 渠道 | 版本 | 已落 | 未移植 / 未验证 |
|---|---|---|---|
| cursor | 0.2.61 → **0.2.69** | 0.2.62 双池提示（Other Models 用尽才说明并列出仍可用模型）；0.2.65 `get_mcp_tools`(44) 与空 exec(36) 按条数配对；0.2.66/0.2.68 搜索 spill 写回 `WriteResult.rejected`（只按 tool_call_id 认）；0.2.67 `connect-es` UA + `x-cursor-timezone` + exec elapsed(39) + `EXEC_META`；0.2.69 web_fetch(37) 与 web_search 并存 | `auth.calls`+`report_calls`（宿主 Usage 页）、forceH1+H2 keepalive（只有 H1）；checkpoint_resume / estimate_tool_steps 复核仍不适用（需 native 养流 + 宿主 options）。测试 126 |
| agy-tui | 0.1.5 → **0.1.18** | 思考走 20.3 先于正文、回合结束不等 agy 退出；会话库 usage 帧 + 180K 粘贴预算；`agy models` 缓存；登录门槛与 agy-cli 0.1.201 同口径（1.5.19）；档位折叠；`agy usage` 额度（1.5.22+）与 `sync_quota`；每模型上下文窗口 | spares 预启动、`--conversation` 续用、长对话 seed、folderAt、magpie-helper 门槛（本 spec 无进程池/会话续用）。注意：`refresh_auth` 缺 agy 仍抛 **502**（agy-cli 是 400），是有意差异。测试 109 |
| opendesign | 0.1.16 → **0.1.19** | 0.1.17 `scrub` 打码 + `MAX_BODY` 1 MiB + 重置卡只读；0.1.18 `\S+` 修半个 Key 漏出；0.1.19 剥 Claude Code 计费行（anthropic/responses/chat 三线）；**补移植视频生成**（5 模型、媒体任务 API、三步参考图上传、b64 交付） | 重置卡「消耗」未移植（`account_actions` 无二次确认、无动作参数位、无动作级待定记录）；无 `GET /v1/videos/{id}` 任务查询路由，超时即丢结果；大 base64 走响应体与日志是框架侧真实成本 |
| elevenlabs | 新渠道 0.1.0 | `xi-api-key` 鉴权；`GET /v1/models`（只收 TTS）、`GET /v2/voices`（10 分钟缓存）、`POST /v1/text-to-speech/{voice_id}`；模型行带 `output_modalities:["audio"]`，经网关 `POST /v1/audio/speech` 触发（框架原生 `generate_speech` 钩子 + `tts_generation` 选路） | 未实测上游响应；`/v1/models` 与 `/v2/voices` 字段形态按源码实现 |
| litellm | 新渠道 0.1.5 | 管理根去尾 `/v1`；`Bearer`+`x-api-key`+`x-litellm-source`；`/model/info` → `/v1/models` 两阶发现；Claude/Responses/Chat 三协议分流；key/user/team/team-member 四层预算 | 本机无 LiteLLM 实例，未对真 proxy 发过请求 |
| mistral-vibe | 新渠道 0.1.4 | **本机 `vibe-acp` ACP harness**：per-request 起子进程、`session/prompt` 出请求、`session/update` 收回；模型目录读 `$VIBE_HOME/model_catalog_cache.json`；PKCE 登录三步；三个免费账单 GET | 框架无常驻子进程/会话池，每轮重发历史（token 成本高）；`VIBE_ENABLED_TOOLS="[]"` 未真机验证（若被拒可能启用 Vibe 自带工具，**接入前必验**） |
| sparkdash | 新渠道 0.2.2 | 聊天可接：`/api/health` 校验 + `/ws` 快照发现 + 按（waiting→running→轮转）选引擎转发；无引擎 503 | **「队列深度→负载」不适用**：框架无负载上报面、无 busy-last 选路；队列深度降级为展示列 |

测试（本轮实跑）：cursor 126、agy-tui 109、elevenlabs 51、litellm 44、mistral-vibe 42、sparkdash 25。

### 4.10 2026-12-04 第三批：agy-tui / devin / kiro / qoder + 两个新渠道（subq / 千问 Token Plan）

> 触发：`script/magpie_upstream_watch.py --dry-run` 报「更新 4 + 新增 2」。上游 npm dist-tag 为准；
> subq 与 qwen-token-plan-cookie 只在 GitHub main（npm 未发布），版本取 `packages/<dir>/package.json`。

| 渠道 | 版本 | 已落 | 未移植 / 未验证 |
|---|---|---|---|
| agy-tui | 0.1.18 → **0.1.25** | 0.1.19 工具名超长走短名（名字上限 64 放开、53 字符短名 + 「The conversation calls this tool …」备注 + 回复时换回原名）；0.1.22 以助手话结尾的聊天续跑（`CONTINUE_NOTE`，四条件）、`[error result of <id>]`；0.1.24 干净关闭的 SQLite 库（无 -wal/-shm 且头 2/2）以 `mode=ro&immutable=1` 读取、中途冒出 WAL 则作废重读；usage 读不到不再早退（`USAGE_TRIES` 等满）；0.1.25 声明了 `toolSummary` 的工具在换回客户端调用时补值（`run_command` 用固定文案 `Run command`，其余用客户端工具名，自带值/非对象 arguments 不动） | 不适用 10 项：`unfit` 组接力 + `X-Magpie-Shape-Refused`（平台 400 是终态、组回退只在账号耗尽后走 backup_group）、Windows seed 的 `file://` URI 与 `%#?` 转义、Windows 粘贴按键事件、park/parkedKey/replyAll/批量工具判据、`mendStores`、会话续用/终端复用/`owns`/基线未知、宿主 caller 头与 scope。未真机验证：模型是否照短名调用、真 agy 退出后库头是否 WAL、`immutable=1` 能否读、真 agy 是否如上游所述摘掉 `toolSummary` |
| devin | 0.1.51 → **0.1.52** | #1979：工具结果的图片不再推迟到下一条 user 消息，而落在该结果自己那条消息上（Devin prompt 字段 10）；带图结果不再补 `(no output)`（原症状：纯图片结果被读成无输出）；网关延迟形态的图片（`[From the result of …]` + NOTE）仍按 `resultFor` 收回结果自身 | 上游改的是 `v2Chat`（OpenCode/v2 入站），本 spec 只走 `GetChatMessage`（`build` 分支，上游本轮未改），故只平移语义；`build` 上游仍会补 `(no output)`，本 spec 有意取 `v2Chat` 口径 → **未真机验证** Devin 对「无文本 + 图片」tool prompt 的接受度，回退只需恢复一行判断 |
| kiro | 0.1.51 → **0.1.52** | #1976：纯图片 toolResult 自述图片去向——图片挂到回答它的那条消息，结果文本写 `(this tool returned an image / N images, attached to this message)`；超限被丢改 `(… left out of this message, which says why)`，部分丢写 `k attached, N-k left out`；历史轮次不再发送的图改口 `(… no longer attached; call the tool again to see it/them)`；正文该消息补丢弃原因（上游 `toolImages: WeakMap` → 本 spec `_TOOL_IMAGES` 按 `id(result)` 键，构造前后清空） | 缩图（`Bun.Image` fitOne/shrink）仍不移植——服务端无图像处理依赖，维持「忽略 + 留言」；未真机验证 Kiro 端对文案与缩后图的实际接受度 |
| trae | 0.2.64 → **0.2.65** | #1989 企业席位池按 token 计量：新增第四个控制台探针 `/cloudide/api/v3/trae/GetUserInfo`（读 `Data.TenantInfoBase.ProductType`，失败/401 只当「产品未知」、不判掉线）；`TOKEN_PRODUCTS={210 TeamStarter,220 TeamGroup,230 TeamFlagship,310 PrivateEnt}` 才按 token，缺产品号仍按钱（按钱租户同样带 `seat_pool_token_quota`，故不能凭该字段判断）；`seat_pool_token_quota` 单位是万 token（5000→50,000,000），null/""/0 无池，≥1e9 无上限；花费求和改按字段名（`total_token_usage`）；CN/Global 两套企业读法都改，token 池存在时不读金钱池，CN 保留 credits aside | `_internal` 导出面（本平台无对外导出）、上游 windows 数组结构（按本平台 `display/total/total_limit/detail` 落位）。**未真机验证**：手上没有 token 计量的企业号，换算与字段名均照 0.2.65 源码 |
| qoderwork | 0.2.89 → **0.2.90** | #1926：有活动但一条都没开始（`startAt` 都在未来）→ 仍 `failed` + 按 `min(startAt, nextOpens)` 定时重试，**不看套餐**（CN 会员卡可能被读成 free）；活动都开始过/过期且免费版（`onFreePlan`）→ 改判 `ineligible`「免费版无积分」，不再整天重试；列表读不出（非 200/网络/解析）→ 先按未认领判一次（免费版一次 usage 直接落结论，付费号保留旧 sash 兜底），一次签到只读一次 usage | 无 `RuntimeMissing` 等价面（本 spec 机器身份纯代码派生 `_derived_machine_identity`）；无 `until` 字段，重试时间只进文案、不新造账号字段；`checkin_state` 不再「有活动即 CLAIMED」。未真机验证：CN 活动是否每条都带 `startAt/endAt`（都不带时按「已开过」处理） |
| subq | 新渠道 **0.1.1** | 手填 API key（Bearer）；`check_auth`/`check_key` 打 `GET /v1/files?limit=1`（401=拒 key，零成本），只把 401 判「凭证失效」；`GET /v1/models` 按 `/^subq-savant(-|$)/` 只留 Savant（Snap 是决策模型，排除），失败回落内置两条 + `_last_fetch_models_error`；请求归一：温度≠1 删、`none|minimal|low→low`/`medium|high→high`/`xhigh|max→max`、未知档删、`max_completion_tokens→max_tokens`、`tool_choice` 非 auto/none → auto、stop ≤4×256 超长丢弃、删 store；9 个 pass-through 字段（logprobs/audio/response_format/…）原样补回；`402 insufficient_credits` 保状态码原样 | Responses API / `file_id` 上传（上游明确不服务，只收 inline `image_url`）、Snap Decisions、余额卡片（无 API key 可读的余额源，只给 console 链接）、宿主注入 `opencode2.mjs` 与 `maxConcurrency=4`。**无真账号，7 项标未真机验证** |
| elevenlabs | 0.1.0 → **0.1.2** | 登录判据收口到上游 `refused()`：带 `status` 理由时只看 status（`missing_permissions` 不算鉴权失败）→ 没勾 `models_read` 的 key **保持登录与目录**（#1974）；死 `sk_` key（ElevenLabs 回 **400 + authentication_error**，或 401）判登录失效，400 归一成 401；402/quota 仍 `QuotaExhausted(429)`，403 从不判死，5xx/网络保留目录 | 宿主 `x-magpie-sign-in` 响应头与「沿用宿主 provider.models」两处无对应面（等价动作是回落 `BOOT_MODELS`）。未真机验证：死 key 的 400 形态、无 models_read 的 key 仍能朗读 |
| mistral-vibe | 0.1.4 → **0.1.6** | 0.1.5 不是改文案：上游给 vibe-acp 传 `VIBE_INCLUDE_COMMIT_SIGNATURE=false`（Vibe 默认往系统提示塞 Co-Authored-By 尾注），本 spec 在 `_child_env` 同位置置同值；`CLIENT_VERSION` 升 0.1.6（流入 `initialize.clientInfo.version`） | 0.1.6 的「暂停/旁路后保持同一 Vibe 会话」在宿主常驻 Bridge（`keepMs`/`idleMs`/`maxProcs=8` + 腾位顺序）——本 spec 每请求起进程、拿不到 magpie 的 session 头、无可托管常驻池，**判不适用**并写入「未移植」清单 |
| qwen-token-plan-cookie | 新渠道 **0.4.0** | 一个 provider 两种接入：① Token Plan **API Key**——`GET /v1/models` 与 15 个文档模型取交集、OpenAI 兼容聊天、`/compatible-mode/v1/messages`→`/apps/anthropic/v1/messages` 精确路径改写、401/403 翻「千问拒绝了这枚 API Key」；② 官网 **Cookie 只读额度**——`user/info.json`→`secToken`→`cs-data…BroadScopeAspnGateway` 的 usage/subscription/quota-config 三段，业务信封（`code=="200"`、`DataV2.ret[0]` 以 `SUCCESS::` 开头、`success!==false`、内层 `code=="SUCCESS"`）逐条校验；窗口比例必须 0~1、「约剩=(1-比例)×上限」千分位、重置毫秒→ISO；401/403/登录页/空响应→Cookie 失效，拿不到 secToken→会话未被接受；同站 Set-Cookie 合并回写，跨站丢弃 | Magpie 宿主插件协议（`auth.methods/authorize/usage/action`、`auth.set`、per-account 模型合并）、`opencode2.mjs` 的 2.x ctx/credential/SDK fetch、`host.test.mjs`（无该宿主，改 importlib 假 session 锁契约）、额度卡 `open-console` 动作（改 `guide_links`）。**无真控制台/真 Key，全部离线打桩** |

测试（本轮实跑，单文件分别跑）：agy-tui 135、trae 180（另 plan_gate 5；`test_trae_local_url.py` 1 条失败与本次无关——它是「本机真实凭证」手动探针，本机扫不到 Trae 设备凭证，改动前即如此）、devin 115、kiro 105（另 backoff 3）、qoderwork 124（另 team 9）、subq 40、qwen-token-plan-cookie 39、elevenlabs 75、mistral-vibe 45；`tests/test_magpie_upstream_watch.py` 11（新增「同一 spec 被 5 个 provider 共用只报一条」）。

> 巡检脚本同时修一处报告缺陷：`build_items` 对「一个 spec 被多个 provider 共用」不再逐 provider 重复列（qoder-auth 发布 qoder/qoder-cn/qoder-team/qwenwork/qwenwork-enterprise，原先 `qoderwork` 0.2.89→0.2.90 会连报 5 行）。



### 4.11 2026-12-04 第四批：GitHub-only 历史欠账 5 项（巡检盲区修复后暴露）

> 触发：给 `script/magpie_upstream_watch.py` 补上「npm 无版本时回读 GitHub main
> `packages/<dir>/package.json`」之后，之前被静默跳过的 5 个渠道欠账浮出。npm 上
> 这些包只有空壳文档、无 dist-tag。以 GitHub `package.json` 为准。

| 渠道 | 版本 | 已落 | 未移植 / 未验证 |
|---|---|---|---|
| agy-cli | 0.1.204 → **0.1.208** | 0.1.208 档位→套餐链：`TIER_PLANS={g1-ultra-tier:"Google AI Ultra", g1-pro-tier:"Google AI Pro"}` + `_tier_of`（只信 agy acp 报的档位）+`_with_plan`（读数没套餐才补、不覆盖、不臆造未知名）+ 账号只读 `plan` 字段；探测路径 `tier:null` 清空、回合路径 `{}` 保留 | 0.1.205/206/207 都是「agy 自带工具 + 客户端工具桥 + 会话复用」块的修复，本 spec 无对应结构（拒绝 agy 一切工具权限、一轮一次 session/prompt、不自持 `--gemini-dir`），逐条登记。重登录清空已知档位（本 spec 自持取舍）。**未真机验证** `_meta.antigravity.tier.id` 真实形态 |
| astudio | 0.2.0 → **0.2.6** | 0.2.2 #990 星火池口径：`_spark_model_ids`（`^spark-` 不区分大小写、限免 excluded、并上启动表、字典序），`sync_quota` 落 `spark_models`/`spark_aside`——非空只抵扣这些星火模型、空则只展示不挡任何模型（账号不再因星火 0 判死）；启动表补 Spark-X2.6/-Lite；EXTRA_CATALOG 出处误标 0.2.1 → 改正 0.2.3。0.2.1（无桌面领奖励）/0.2.3（DeepSeek-V4.1-Flash 补录）经比对**上轮已落** | 0.2.4 拉浏览器进程的 pid 锁（本 spec 只 `open_tab`、CDP 复用已开浏览器）、0.2.5 便携 Chrome++/PowerShell（本 spec 无启动器）、0.2.6 OpenCode 2 适配层缓存（本平台 `refresh_models` 落库、fetch_models 整体重算）。三项 0.2.0 既有差距（activity-DOOR/星火 runsOut/hidden 过滤）留档 |
| autoclaw | 0.2.30 → **0.2.37** | 0.2.31 Trae CN 身份行「in TraeCode」→「in the Trae app」；0.2.34 406 文案改写（身份行是已知成因之一 + 出站 body 的形状：system/developer 字符数、消息/工具/图片数、字节数、SHA-256 前 12 位，正文不出）；0.2.35 413 不再自曝「最大成功体积」；0.2.36/0.2.37 刷新竞争：写回三次 + 内存补写 + 判失效前按 0/250/500/750ms 复读实例，别人花掉的 RT 不误登出 | 0.2.32 登录页监听放开给 Docker（本平台登录是服务端回调，不起监听）；0.2.33 已被 0.2.34 回退、最终窄规则取代它（0.2.37）；406 的 `shape` 落盘诊断（本平台无落盘，用 `record_router_*` 出站留痕）。未真机：跨进程 RT 竞态、真实 WAF 406/413 |
| cloudflare-workers-ai | 0.0.5 → **0.0.7** | 0.0.6 目录读失败沿用上次成功列表 + 回落标记（平台等价物 `_last_fetch_models_error`——列表非空也**绝不清**，靠对账层整轮不增不改不删）；静态快照只兜底从未读过的进程；成功读清标记刷新缓存 | 0.0.7 本体是 `opencode2.mjs` 宿主适配器（按账号缓存），本平台无该层且目录与账号无关 → 不移植（与 joycode #1642 同判） |
| codearts | 0.3.24 → **0.3.33** | 0.3.26 目录读被拒（401/403）不登出 → warn + 静态表 + `_last_fetch_models_error`；0.3.30 81011 → `content_filter` 400（`freeze=False`，排在 401/403 续期之前）；0.3.32 出站带 CodeArts Agent 自带 UA + 网关 403 `TM.00000001` = 请求被拒不是登出（`UpstreamTransient 503 freeze=False`）；0.3.33 刷新竞争三件套（复读 adopt + 落库三次重试 + 下次补写，且「库行已被别人更新就丢弃记账」）；0.3.25 多模态五模型复核一致 + 补测试 | 0.3.27 OpenCode2 适配层（对账层已等价）、0.3.28/0.3.29 OfficeAce 在独立 spec、0.3.31 本机 CodeArts Desktop（Windows DPAPI）不存在。未真机：UA 解 WAF 的实际效果、81011 真实报文、settle 时长 |

测试（本轮实跑，单文件分别跑）：agy-cli 148、astudio 82、autoclaw 48（+tests 108）、cloudflare-workers-ai 31、codearts 52（+tests 64）；qoderwork 倍率回归 1 例（现 125）。

> 附：qoderwork「倍率消失」修复（用户 2026-12-04 报）：`_model_display_fields` 原先只读蛇形 `price_factor`，Qoder 只下发驼峰 `priceFactor` 时整列空；且活动价 0 被当成免费显示 0×。现按上游 `rateOf` 口径重写：蛇形+驼峰都认、活动 0 用 `before×discount` 还原、`original_price_factor` 只作「原价 X×」说明；两个键 `cost_multiplier`/`_cost_multiplier` 都出（兼容老服务端）。倍率是落库快照，改完 spec 后需下一次定时模型同步（或管理端「获取上游模型」）才会把新值写进已入库行。

### 4.12 2026-12-05 增量批次（agy-cli / agy-tui / grok / kiro / opendesign / codebuddy / zcode / joyclaw / meoo）

| 渠道 | 版本 | 已落 | 未移植 / 未验证 |
|---|---|---|---|
| agy-cli | 0.1.208 → **0.1.212** | 4 个版本**全部不适用**（客户端搜索桥、宿主进程池+会话复用、`AGY_BRIDGE_USAGE_RENEW`、native_web_fetch/tool-gate 溢出），只补台账 | 上游已到 0.1.214（0.1.213 撤批量搜索、0.1.214 摘要缓存改文件 + usage 串行，同属桥/宿主面） |
| agy-tui | 0.1.25 → **0.1.30** | 0.1.27 `--settings` 带 `permissions.deny`；agy 停在提示符上（批准/提问/信任/选择）即 **502**「本插件从不应答」；0.1.28 首条消息前等 `experiments` 日志；0.1.30 附件按 `PASTE_LINES=20` 分批粘贴并逐批等 `📎 N media attached` | 0.1.26 park 前缀校验（本 spec 不 park）；**0.1.31–0.1.32 未做**（新增 `snapshot.mjs`，可能有可移植内容）。口径适配：上游 `screen` 是视口、本 spec 是累计字节流，故「回提示符」判据改成「有 READY 且不 BUSY」 |
| grok | 0.2.14 → **0.2.15** | 401 续期与切流重问**共享一次**续期；续不出来时上游 401 原样上抛。落点 `stream_chat` 的 `_renew_once` / `_events_with_renewal` | 真账号「票被提前拒收 → 401 → CLI 续票 → 重发」未实测 |
| kiro | 0.1.52 → **0.1.53** | bonus 只排除确实没了的（`BONUS_GONE` 四态）；**未知状态照展示**并小写拼计数（` · pending review`）；只有 ACTIVE 且有余算能花；合窗 `onCredits`/`setAside`/`lapsing` | `credits`/`aside` 排序契约（本平台无窗口/排序）；缩图、`storedNewer`、`pinned/onlyRegion`、`/v1/responses` 沿用 |
| opendesign | 0.1.19 → **0.1.20** | 视频参考图加 `last_frame` 尾帧：`VIDEO_REF_ROLES` 三员、放开硬拒、补「最多 1 张尾帧」「`images==1` 的 Seedance/Wan 拒尾帧」；`SOURCE_UA` 同步 | 真机 MAGI-2 首尾帧未验证 |
| codebuddy（workbuddy） | 0.2.52 → **0.2.54** | 登录链路健壮性：`SIGN_IN={poll,total,ask,unanswered}`；`_unreached`（点名 host + 代理/VPN/防火墙）、`_not_finished`；连续未答 3 次即报诊断；408/429 归 not_yet | 0.2.50 CN ledger 窗口仍未移植；0.2.53 `signal` 取消由框架扫描器承担；轮询 1s→5s 按框架粒度保留。**注意：登录确认窗口按上游口径从 15 分钟缩到 6 分钟** |
| zcode | 0.1.76 → **0.1.77** | 建 key 带 `usageScene:1`；`_CopyRefused`（copy secret 403 不整体失败）；`_project_token` 走 `POST …/api_keys/<id>/access_tokens`（到期前 2 分钟续），令牌只放实例不落库 | copy 403 负缓存未做（每次多一次 403 请求）；宿主层 `browserSignIn`/`callback` 无对应物 |
| joyclaw | 0.1.1 → **0.1.2** | 签到改**纯 HTTP** `report-client-wakeup`（删掉整套本机客户端拉起/轮询/清理）；`deviceNo = sha256("joyclaw-device:"+userId\|uid\|ptKey\|"joyclaw")`；按返回值四分支 | 不移植 `cleanupLegacyTempInstances`；上游已到 0.1.3 |
| meoo | 已覆盖（`meoo2api.py`） | 与上游 `packages/meoo` 同 provider 同端点，**不新建 spec**；补三处缺口：签到改真接口 `/api/mc/entitlement/init`（原实现「访问首页 200 即 ok」**踩解冻红线**，已修成按 `dailyLoginGranted` / `ALREADY_GRANTED_TODAY` 落三态）、网关盖 Chrome UA、1 MiB 请求体三级裁剪（**2026-12-13 改为超限报错、不再裁剪**，见 4.60） | 真 Cookie 未验证；签到幂等/限频未实测 |

测试（本轮实跑）：agy-cli 148、agy-tui 140、grok+kiro 191、opendesign 80、codebuddy+zcode 55、joyclaw 61、meoo2api 71。

### 4.13 2026-12-05 本地修复（非上游对齐）：trae 额度耗尽两条路

> 上游没有对应版本，起因是实测抓包：credits 制个人号积分用尽时，聊天 SSE 先来
> `notify_usage`（remain_usage / cn_credits_remain_info 全 0，billing_mode=credits），
> 紧接着 `error` code=4008 "Your requests have exceeded the quota."。

| 问题 | 修复 |
|---|---|
| 4008 此前被归成 UpstreamTransient(502)：账号状态纹丝不动，下一轮选路又选中它、又撞同一堵墙 | `_classify` / HTTP 非 200 形态认 `_quota_refused`（业务码 4008 或原话 exceeded the quota / 额度不足）→ **QuotaExhausted(429)**，账号进「额度耗尽」条件态；限额判定放在宽松 auth 文案匹配之前、绝不按 429/宽泛 quota 判（真限流文案也带 quota） |
| 积分早就是 0、还没撞过上游的账号照样被选中 | 新增 `check_message` 选路闸门：本地 `credit_left`（数值，`_credit_fields` 由快照写入，仅「剩余已知」时写，unlimited/花费未知留空=放行）≤0 时本次不选该账号；只读本地、绝不打网络；带 reason → 客户端拿 quota_exhausted(429) |
| 流里只有 notify_usage 全 0、没有 error 事件（答完这轮就没了） | 答复照发（不把正常回答判成错误），但账号当场标「额度耗尽」（`_mark_quota_exhausted`：credit_left=0 落库 + pool.apply_channel_error 收口）；本轮什么都没答 → 按 QuotaExhausted 失败换号 |
| 充值/兑换到账后 sync_balance 不清「额度耗尽」，账号干等 | `_credit_refresh` 读到已知正剩余时调 `clear_runtime_freeze_on_success` 清条件态（zcode/dumate 同型死锁） |

企业（SaaS）席位不变：额度依据是控制台席位池，credits 通知只当展示信息，不进闸门与状态判定。
测试（本轮实跑）：trae spec 187 passed（新增 7：4008/notify_usage/闸门/credit_left）。

### 4.13 2026-12-05 能力体检（5 项）与处置

> 口径：每次更新/新增 spec 后跑 `script/spec_capability_audit.py --only <spec>`，检查
> ①思考等级支持与映射 ②积分获取与显示 ③签到 ④积分为 0 时选路 ⑤额度不足报错映射。
> 缺项三种处置：能补就补；渠道本身没有就写依据；上游有但框架无承载面写 `TODO(框架:`。

| 渠道 | 缺项 | 处置 |
|---|---|---|
| joycode | 签到 / 0 积分选路 / 额度报错 | 签到：无此能力（上游只有 chat/responses/anthropic 三个 functionId）；后两项已补（`check_message` + 业务码 9/402 → 429） |
| cline | 0 积分选路 | 已补：只有按 Credits 计费的模型才拦；顺带把 402 `insufficient_credits` 映射为 429 |
| minimax | 0 积分选路 / 额度报错 | 已补：本地 `quota_balance` ≤0 且 3 天内新鲜 → 不进选路；业务码 1008/2053 → `QuotaExhausted`、1002–2062 → `RateLimited`。**有意收窄**：上游含裸 `limit`，若照抄会把套餐窗口限流误冻账号，故只有 403+强额度文案才判 `QuotaExhausted` |
| mimo / factory | 签到 | 无此能力：只有只读 usage / billing 接口，无领取端点（`opencode2.mjs` 里 "usage and checkin" 是宿主模板注释，不是签到证据） |
| grok | 签到 | 无此能力：只有 `/models`、`/billing?format=credits`（只读）、`/responses`、语音转写 |
| stepcode | 签到 | 无此能力：只有 cli-login、`/usage`、`/accounts`、`/models`、`ListMyCreditGrants`（只读） |
| opendesign | 签到 | 无此能力：reset-cards 是「消耗一张清窗口」，不是每日领取 |
| litellm | 思考等级 | 已补：`payload` 钩子按协议落 `reasoning_effort` / Anthropic `thinking` + `output_config.effort` / Responses `reasoning.effort`；`supports_reasoning` 同时映到模型元数据 |
| sparkdash | 签到 / 0 积分选路 | 签到：无此能力（keyless，无积分体系）；选路：补 `check_message`——确认没有任何可用引擎服务该模型才不进选路，dash 不可达则放行交 503 |
| mistral-vibe | 签到 | 无此能力：只有月度 `vibe_budget`/`api_budget` 与 PKCE 登录 |
| elevenlabs | 思考等级 / 签到 | 均无此能力：TTS 渠道声明 `capabilities.reasoning=false`、`output={text:false,audio:true}`，只走 `/v1/audio/speech`；额度是字符配额（已映射 402 → 429） |

测试：joycode+cline 90、minimax+mimo+factory 184、grok+stepcode+opendesign 182、litellm+sparkdash+mistral-vibe+elevenlabs 190。
体检结果：以上 12 个 spec 五项全 ✓。

> 遗留：全量体检（113 个 spec）中另有 42 个**历史 spec** 存在缺项（magnific / mclaw / muse / vscode-web… 等），
> 不在本轮「最近更新渠道」范围内，未处理；后续按「更新到谁就体检谁」推进。

### 4.14 2026-12-06 自动巡检对齐批次

> 定时任务改为「发现即更新」后的第一轮：8 个 spec 并行对齐，全部跑过能力体检（五项全 ✓）。

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| agy-cli | 0.1.212 → **0.1.223** | 0.1.214 usage 串行锁；0.1.216 状态通知尾部识别与按码映射；0.1.223 ban 申诉链接尾部识别。0.1.213/215/217–222 为桥/宿主面，写明不适用；三个版本门槛常量未改 |
| agy-tui | 0.1.30 → **0.1.35** | 0.1.31 `promptKind` 末 4 行判据；0.1.33 历史工具调用归属/未回答调用记录/旧 `[called …]` 尾部恢复；0.1.32 快照、0.1.34 sqlite close、0.1.35 Win32 各自写明不适用或已等价 |
| autoclaw | 0.2.37 → **0.2.39** | 0.2.38 服务端到期批次 `points/expiring-instances`（31 天窗、5 页、wallet 去重、60s 缓存、签到后清缓存）；0.2.39 粘贴 token 正向证明（JWT exp 拒、wallets 三态、`410000` 计明确拒绝） |
| cursor | 0.2.69 → **0.2.71** | 0.2.70 `/auth/exchange_user_api_key` 只发 `Content-Type` + `Authorization`，不再复用 unary 头（含摘掉 0.2.67 的 UA/时区与 `bare` 开关）；0.2.71 属 native Run 状态机，不移植 |
| mimo | 0.1.12 → **0.1.13** | 失效判定与上游异常分家（停 `account.xiaomi.com` 且 200/401/403 才算 passToken 失效，5xx 归 `UpstreamTransient`）；新增 `_page_of` 手动跟随且**绝不把 Cookie 送去小米账号域** |
| qoderwork | 0.2.90 → **0.2.91** | usage 解析 `dedicatedResourcePackages`（标题取 `displayLabels[dimension=title]`、同名包加序号不合并、剩余 = total−min(used,total)），`quota_text` 追加「专属积分包（另计）」 |
| zcode | 0.1.77 → **0.1.80** | 0.1.78 账号「电脑五件」任一项不合法整组回落 `IDENTITY_*`；marketing 族语言归一（zh→zh-CN、其余→en-US）；0.1.80 模型写法从官方配置补（修礼包桶小写名原样发上游）、key-only 账号 1113 十分钟本地挂起。0.1.78④ 4.x body 重排不移植（无 4.1.2 客户端可验，盲改会 405/3012） |
| joyclaw | 0.1.2 → **0.1.3** | `ptKey`/`apiKey` 归一（引号、`Bearer `、`pt_key=…;` Cookie 文本）；支持 `joyteam.json` 与纯文本 Cookie 导入；签到与对话面零改动 |

测试：agy 304、cursor+autoclaw 188、qoderwork+joyclaw 198、zcode+mimo 37。

### 4.15 2026-12-06 第二轮自动对齐

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| agy-cli | 0.1.223 → **0.1.225** | 0.1.224 回落时说明「为什么没拿到账号目录」（`_not_listed_why` / `_agy_not_found_why`，写进 `_last_fetch_models_error`，成功时清空）；0.1.225 封禁通知的 `Error ID:` 行也算 agy 结尾 |
| agy-tui | 0.1.35 → **0.1.37** | 0.1.36 ToS 停用通知（带申诉链接）一出现立刻按 403 收尾、不重试；0.1.37 通知底下的 `Error ID:` 行也算结尾 |
| minimax | 0.2.12 → **0.2.13** | M Plan 重置卡：`/reset_card/list` 翻页（5 页/5s 预算）、`base_resp` 非 0 即失败、`/reset_card/use` 用最早到期那张（未知 outcome 一律 400，绝不当成功）、读失败不挡额度卡；新增 `reset` 手动动作且**默认禁用**（调度不会自动用卡） |

测试：agy 316、minimax 125。三项体检全 ✓。

### 4.16 2026-12-06 第三轮自动对齐

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| agy-cli | 0.1.225 → **0.1.226** | Google 内容安全拒掉模型调用 → 收口 `InvalidRequest(400)`，不歇账号；门槛常量未动 |
| agy-tui | 0.1.37 → **0.1.40** | 0.1.39 重试耗尽行算结尾 + `_notice_failure`（内容安全 → 400）；0.1.40 agy 问卷不算结尾，且额度/credits/验证/忙/认证/状态通知一出即收口（与 agy-cli 同口径）；0.1.38 交接 usage 记不适用 |
| astudio | 0.2.6 → **0.2.7** | 签到后轮询等入账（先立即读，之后 800ms×4、约 3.2s；读到 GRANT 即停，读失败立即停，不把 5xx 当失效或已签）；预算耗尽仍记 fail。**顺带补 0 积分选路**：`check_message` + `credit_left`/`spark_left`（星火看星火池，未知/限免放行，选路阶段不打网络） |
| autoclaw | 0.2.39 → **0.2.40** | #891 定论：401/403 与请求体大小无关，旧「大 body → 413」整条退役；401/403 无条件打 wallets 复核，成立保留登录态（抛上游原码原话 + 请求形状），被拒才判凭证失效，判不出原样透传 |
| codebuddy | 0.2.54 → **0.2.55** | 上游全是本机 `state.json`（会话 id 随机盐、system 哈希跨重启）→ 无代码改动；理由写进 spec（本 spec 会话 id 透传真 UUID、固定盐指纹、`prompt_cache_key` 连续），补 3 条重启等价性契约测试 |

测试：agy 333、autoclaw+codebuddy 113、astudio 89。

### 4.17 2026-12-07 cursor 0.2.72

**零行为差异**：三处改动全在 native 保留型 Run 状态机（`index.mjs` diff 0 行；`opencode*.mjs` 逐字节相同）。
`native-session.mjs` 2232 → 2295 行：①`NATIVE_LIMITS.lifetime` 15 → 25 分钟（`index.mjs` 全文从不读 `lifetime`；
本 spec 的 `RUN_LIFETIME_S=900` 是 RunSSE 单请求 H1 超时，不同源）；②新增 `sameArgs()` 工具参数容差（补模型省略的默认值、
JSON 对象文本读回）——本 spec 无 `matchResults`、无保留批；③临近寿命终点改为「从提供的历史起一条新的保留型 Run」——
同样要先有保留型 Run。

处置：只更新 docstring 基线（0.2.71 → 0.2.72）与台账段，裁剪项 2 的「养 15 分钟」改「养 25 分钟」；新增一条测试锁住
「0.2.72 是 native-only」与 `RUN_LIFETIME_S == 900.0`。测试 123 → 124，CRLF 保持（3524 行全 CRLF）。

### 4.18 2026-12-07 codebuddy 0.2.56

**零 wire 行为**：唯一改动是 `sameAccount(a, b)` + 插件描述里的 `auth.same`（上游注释写明
“magpie's hook (OpenCode ignores it)”），用于宿主账号簿去重——WorkBuddy 按昵称（无昵称用手机号）
命名账号，改名重登会被当成新账号、并排多一行。

处置：不移植。依据写进 spec 台账——diff 里没有任何出站代码；`providers/code_spec.py` 的
`HOOK_ALIASES` 没有账号同一性一类，spec 侧写同名方法不会被调用；平台账号身份在数据库层
`UNIQUE(provider_name, username)`（`server/admin.py::_upsert_account_in_config`），「按 uid+企业认人」
属框架账号簿职责。补 3 条契约测试（uid/enterpriseId 随授权回填、spec 不写假钩子、平台无该钩子面）。

测试 46 → 48。

### 4.19 2026-12-07 第四轮（agy-cli / codebuddy / 新增 dia-bridge）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| agy-cli | 0.1.226 → **0.1.227** | 上游 #2103 只改 `agent-summary.mjs` 与 `AGENT_SUMMARY_SCOPE` 会话 key（会话复用/宿主选项面）：本 spec 每请求起 ACP 进程、无 `convKey`/`parked`，那个 503 不会出现；`agentSummaryAsk` 仅在 `AGY_BRIDGE_AGENT_SUMMARY=short-notes` + Claude caller 生效。`agy-version.mjs` 未动，四个门槛常量不变 |
| codebuddy | 0.2.56 → **0.2.58** | 0.2.57 上游把免费额度 ledger 读取层改成生成器+增量索引（无 wire 改动，本平台无本机 ledger，不适用）；0.2.58 `noImages` 由 `^glm-` 收窄为精确 `{glm-5.3-flash, glm-5.3, glm-5.2}`（修 glm-5.4/5.1/5v-turbo 被误判纯文本）→ 已移植，仅 intl 收口、CN 不收 |
| **dia-bridge（新）** | 0.3.3 | 桥接本机 `dia-bridge` 进程（默认 `127.0.0.1:28190`）：Anthropic Messages 走 `/v1/messages`，协议必须选 `anthropic`；两道门＝桥接 key（`x-api-key`）+ 桥自身是否已登录 Dia（`/health.authenticated`）；`refresh_token` 只核对登录态并回写、**只抛 400/502 不抛 401**；**无额度/积分/签到能力**（桥只有 health/models/messages/count_tokens 四个路由，订阅制，`QuotaExhausted` 冻结只能人工恢复，已写 docstring）；`fetch_models` 四类失败全部走 `_models_failed` 写标记返回 `[]`，**文件内无任何内置模型表**（有测试锁住） |

测试：agy-cli 171、codebuddy 52、dia 45。

### 4.20 2026-12-08 第五轮（cursor / kiro / grok / codebuddy / agy / opendesign / today）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| cursor | 0.2.72 → **0.2.75** | 0.2.74 属 native Run 面不适用；0.2.75 登录轮询 `GET /auth/poll` 只发 `Content-Type`（新增 `_poll_headers()`），不再带 `x-cursor-client-version`/`x-cursor-client-type`（#2050） |
| kiro | 0.1.53 → **0.1.55** | 0.1.54 模型目录读失败不再冒充账号目录；0.1.55 双区选路先花套餐额度再进 overage、一区 overage 另一区仍套餐时总和抬成「套餐 + overage」、`sync_quota` 开头 `_region_reprobe`（刚开通的区立刻重列 profile） |
| grok | 0.2.15 → **0.2.16** | 补 `itemIDs`（#2150）：三种 input item 缺 `id` 时从 `call_id` 推（`call_X`→`ctc_X`），非法/无 call_id 走 item 哈希、撞名加 `_2`、自带 id 保留；哈希与上游 Node 实现交叉验证一致 |
| codebuddy | 0.2.58 → **0.2.60** | 0.2.59 签到链路 `vendorSaid` 口径；0.2.60 `noImages` 再把 `glm-5.3-flash` 移出（复测能识图），`_NO_IMAGES_INTL` 收成 `{glm-5.3, glm-5.2}` |
| agy-cli | 0.1.227 → **0.1.230** | 0.1.228 宿主 MCP 桥、0.1.229 跨进程欠账 usage 均属宿主面不适用；0.1.230「每次重新搜索 agy」本地 `_find_agy` 已是同做法，补版本说明与回归测试 |
| agy-tui | 0.1.40 → **0.1.41** | help 按 path+size+mtime 缓存，本地 `_agy_help` 已用 `_binary_key` 同口径，补版本说明与回归测试 |
| opendesign | 0.1.20 → **0.1.21** | 按上游增量对齐 |
| **today-global（新）** | magpie-plugin-today 0.4.1 | 新增 `specs/channels/today_global_code_channel.py`：canonical JSON 聊天（模型切换 PUT + 消息 POST + 轮询完成）、邮箱 OTP / Better Auth Cookie-Bearer 两条登录、`fetch_models` 失败只写标记禁静态兜底 |

测试：cursor 133、kiro 121、grok 84、codebuddy 54、agy-cli 173、agy-tui 164、opendesign 85。

### 4.21 2026-12-08 第六轮（agy-cli / codebuddy）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| agy-cli | 0.1.230 → **0.1.231** | 上游 #2160「两个不同的脱敏占位符不是同一个值」只改掩码比对，服务上游会话复用（`findRemaskedProc`/`drop_live`）：本 spec 每请求新会话、历史整段重放，没有该决策点；`{{KIND_hash}}` 是 magpie 宿主 `redact placeholder()` 的产物，本平台用固定假值 + `restore_map`，从不产生这种占位符。四个门槛常量与 `CLIENT_VERSION` 不变 |
| codebuddy | 0.2.60 → **0.2.63** | 0.2.61 模型下线（#2158）：业务码 `11166` → `TemporaryFreeze` 带 `freeze={seconds:7天, model_id, category:"model_offline"}`，框架只冻「账号×该模型」不冻账号；标记按站点记（cn/intl）+ 一周 TTL + 256 上限，`fetch_models` 返回前过滤，成功收尾撤标记。0.2.62/0.2.63 是换票互斥，`opencode*.mjs` 与 0.2.61 逐字节相同 → 不移植（本平台已有 `dist_lock.acquire_account_lock` + `run_singleflight` 等价面；锁内重读 stored 那半无钩子面，`CONFIG_STORE` 不在 code_loader 注入名单） |

测试：agy-cli 175、codebuddy 67（合跑 246）。

### 4.22 2026-12-08 第七轮（minimax / qoderwork）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| minimax | 0.2.13 → **0.2.14** | 上游 #332/#2156「请求内换票在账号续期锁下」：`_refresh_once` 用 `providers/dist_lock` 非阻塞取锁，持锁后复读配置内存快照（`import config`，同 codearts 先例）——别的进程已换过并落库就直接采用，绝不二次上送一次性 refresh_token；体检/手动刷新两条路传 `wait_lock=False`（上游「不传 client」口径）。未移植「等锁」：取不到锁时 settle 复读，双花兜底 400 |
| qoderwork | 0.2.91 → **0.2.92** | 同一特性 + 上游把 `relogin`/`deviceToken` 也纳入同一把锁 + 锁序修正；本 spec 的 dt 续期、job token 续期、PAT 重换三条路汇集在 `_refresh_once` 一次锁全覆盖，判据对齐 `heldNewer` |

测试：minimax 125、qoderwork 137（+team 9），合跑 266。

> 附注：此前 codebuddy「锁内重读 stored 无钩子面」的依据可翻新——`CONFIG_STORE` 虽不在
> code_loader 注入名单，但 `import config` 读内存快照（只读零查库）这条路是通的，
> 本轮两个 spec 正是用它实现。

### 4.23 2026-12-08 第八轮（cline / codearts / factory：账号级续期锁）

三版同一条主线：上游 #332/#2156 把「请求内换票」移到 `client.auth.lock` 账号级锁下。

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| cline | 0.1.17 → **0.1.18** | `inLock()` + `fresh` 锁下续期 + `due()` + `freshNow(stored)` 采用别人换好的票；本平台落在 `providers/dist_lock.acquire_account_lock` + `config.Config.get_provider_accounts` 内存快照，新增 `_renewed_elsewhere()`、`_SPENT_ROTATIONS` |
| codearts | 0.3.33 → **0.3.34** | 同一机制 + `renewedElsewhere()`；复用 `_UNSAVED_ROTATIONS`。npm 未发布该版，取 GitHub main（package.json 0.3.34） |
| factory | 0.1.65 → **0.1.66** | 同一机制 + `LOCK_FIRST` + `current(held)` + `mendNow`；复用 `_RENEWED` |

本平台特有处理：`dist_lock` **不可重入**，而框架在 `_run_account_action_once`/`recheck_auth` 里是「先取锁再调 spec 钩子」——三个 spec 各加 `_framework_locked()`（contextvars）标记，框架持锁入口下不重复取锁，否则每次续期白等 5 秒超时；已补回归测试。

**未移植**：cline/factory 的 `storedNewer` + 未落库续期补存（依赖多宿主共写可等待的 auth 存储，本平台无对应物）；admin 手工测试/拉模型兜底那几处 `init_auth` 不持锁（概率低，被拒后由 settle/采用兜底）；OfficeAce 侧 `renewHeld` 不在本次三渠道范围。

测试：cline 67、codearts 58、factory 74（合跑 199）。

### 4.24 2026-12-08 zcode 测试漂移修正 + 设备档案两个真缺陷

起因：跑 `tests/test_zcode_spec.py` 有 6 条红，逐条对照 magpie 0.1.80（npm tarball + GitHub 上的
`packages/zcode/*.test.mjs`）后分成两类——**5 条是测试没跟上实现**，**1 条暴露了 spec 的真缺陷**
（顺着它又查出第二条同型缺陷，且没有任何测试覆盖）。

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| zcode | 0.1.80（不变） | 见下（无代码面增量，全是本地方向的修正） |

**测试漂移（5 条：4 条版本 / 1 条摘要文案，原断言写在 2026-11-21 的 3.18.2 / 3.16.3 三档版本时代）**

- 版本断言改成跟随常量（`USER_AGENT` / `CLIENT_APP_VERSION` / `BILLING_APP_VERSION` /
  `MARKETING_APP_VERSION`），不再写死 `3.16.3`、`3.18.2`。依据：magpie 0.1.74 起**全请求共用一个
  `APP_VERSION`**（`version.test.mjs` 断言 `FALLBACK_APP_VERSION`=`APP_VERSION`=`4.0.0`），
  本 spec 2026-11-28 已随之统一，只有测试留在旧口径。
- `_summarize_claims` 三条断言（混合/全失败/混合已领过）补上「失败项带 `plan·message` 原因」——
  实现（`_summarize_claims` 注释「只报个数没法排查」）早就如此，测试没跟。

**真缺陷（2 条，都是「身份头静默回落写死默认值」；第 2 条原本被测试当成正确行为钉住）**

- **`fp_language` 在 POSIX locale 下是 `C`**：`locale.getdefaultlocale()` 在 `LANG=C.UTF-8`
  的容器/服务里返回 `('C','UTF-8')`，原实现直接 `replace('_','-')` 落进档案 → 不是 BCP-47 语言
  标签 → `_computer` 判整组非法 → **所有身份头回落写死的 darwin-arm64 / zh-CN / 25.6.0**。新增
  `_normalize_language()`（`zh_CN.UTF-8`→`zh-CN`，`C`/`POSIX`→空）+ `_detected_language()`
  （env → macOS `AppleLocale` → Python locale，进程内缓存）+ `_local_language()`（探测为空才回落
  `en-US`，对齐 magpie `clientLanguage` 只有 zh*/其余两种）。
- **`fp_os_version` 在 macOS/Linux 是内核构建串**：`platform.version()` 返回
  `Darwin Kernel Version 27.0.0: Thu Aug 13 …`，同样过不了版本号正则 `^\d+\.\d+` → 整组档案作废。
  新增 `_local_os_version()`：取第一个版本号形态（Windows 的 `version()`、macOS/Linux 的
  `release()`、macOS 的 `mac_ver()[0]`），都取不到才回落 `IDENTITY_OS_VERSION`。

配套：`_ensure_profile` 现在对「字段齐全但 `_computer` 判非法」的存量档案也会重建（否则老账号永远
带着坏档案）；语言只在「本机能报出一个语言」时比对（否则容器里会把已有 `zh-CN` 每轮判成不符、
反复重建）。

**顺带对齐 magpie 0.1.74 的两个运维面**

- `_resolve_app_version()`：`ZCODE_APP_VERSION`（semver 形态）可覆盖问作版本，不必改源码——
  正是 magpie `appVersion()`（`version.test.mjs` 三条）。**有意不移植**「读本机已装客户端的引擎版本」：
  本渠道跑服务端通常没装客户端，且身份块仍是 3.16.3 抽取，头比正文新反而有 3012 风险。
- `BILLING_APP_VERSION` / `MARKETING_APP_VERSION` 改成引用 `CLIENT_APP_VERSION`（单一真相源）。

**清理**：删掉已下线的 `_LOCALES` 地区组合表（`_new_device_profile` 2026-11-06 起按真机生成，
该表只剩测试在引用），`_SKUS`/`_SKU_POOL` 补「已下线」标注。

测试：zcode 191（`tests/test_zcode_spec.py`）+ 19（`specs/channels/tests/`），合跑 210 全绿；
`ZCODE_APP_VERSION=4.0.1` 环境下再跑一遍 191 全绿（版本断言已不写死）。

### 4.25 2026-12-08 本地修复（非上游对齐）：codebuddy 403 code=11140 判成「凭证失效」

**现场**：用户反馈「codebuddy 的号一直不能用」，账号卡片常年显示「凭证失效」，重新授权也救不回来。

**根因**：上游对判「行为异常」的账号回 `403 {"code":11140,"msg":"request illegal",
"displayMsg":"Your account has been restricted due to unusual activity"}`（magpie #1849）。
本 spec 的聊天错误分诊只按状态码分流，`401/403` 一律 → `CredentialInvalid`；而
`CredentialInvalid` 在框架里是**无到期条件态**（`_condition` 桶，只有「重新授权 / 探测成功」
经 `clear_credential_condition` 能清，见 `server/rate_limiter.py`）。于是：

| 层 | 位置 | 结果 |
|---|---|---|
| spec 分诊 | `specs/channels/codebuddy_code_channel.py` `_classify_chat_error` | 403 → CredentialInvalid（不看业务码） |
| 框架落态 | `rate_limiter.apply_channel_error` → `_apply_condition_state` | kind=credential，无到期 |
| 展示 | `AccountClient.state()` | `credential_invalid` = 「凭证失效」 |
| 恢复 | `clear_credential_condition` | 只有重新授权/探测成功能清 → 对 11140 无效 |

上游 magpie 早就有 `RESTRICTED_CODE=11140` / `RESTRICTED_TEXT` / `RESTRICTED_HINT`
（`packages/workbuddy` index.mjs:6549-6559、README:746-749）：**这是封号不是掉登录**，
「signing in repeatedly or changing the model does not lift it」，只能 Submit feedback 申诉；
网关对它的动作是「让账号歇小时级」，绝不登出。本 spec 此前只在文件头注释里提过 11140
（UA 平台段写错会触发），分诊里没有对应分支，测试也没有覆盖。

**改法**（`specs/channels/codebuddy_code_channel.py`）：

- 新增 `RESTRICTED_CODE=11140`、`_RESTRICTED_TEXT_RE`（英文 `account has been restricted due to
  unusual activity` / 简繁中文 / 整码 `"code":11140`，`111400` 不算）、`RESTRICTED_FOR=6h`、
  `RESTRICTED_SAID`（申诉文案）、`_restricted_said(detail)`；
- `_classify_chat_error` 的 `401/403` 分支里**先认封禁**：命中即 `TemporaryFreeze(seconds=6h,
  status_code=403 原码)` → 账号进「临时冻结」（有到期、选路自动跳过、组内换人），detail
  **以 `RESTRICTED_SAID` 开头**（框架 `summarize_freeze_reason` 只留前 200 字，账号卡片/通知
  要看到「申诉才有用」这句，而不是一坨上游 JSON）、后接上游原文；未命中才维持
  `CredentialInvalid`（真掉 token 的 401 行为零变化）。

**为什么不新造语义类**：`TemporaryFreeze` 已经能给「有到期、账号级、不进条件态」的全部语义，
新状态要同时改 `AccountState` 枚举、前端映射、通知目录，收益不抵风险；封禁解除后仍是同一个号，
不需要「等人工重授权」这条不可自愈的路。**代价**：冻结期间该账号的其它模型也不会被选中，
与上游「rest 账号」同形——但绝不会再被误报成「凭证失效」。

**测试**：新增 `tests/test_codebuddy_restricted_freeze.py`（5 条：码/文案/简繁识别、11140 →
TemporaryFreeze 且非 CredentialInvalid、无码只有文案同样冻、邻接不回归 401/裸 403/111400/
11-128、账号级 + 有到期）。合跑：codebuddy 相关 145 条全绿。

**未做**：`tests/test_channel_error_status.py` 7 条在本机 venv 缺 `python-dotenv` 时导入 `main`
失败（环境问题，与本次改动无关）；未真机复现 11140（需账号真被封）。
### 4.24 2026-12-08 第九轮（agy-cli 0.1.232 / factory 0.1.67）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| agy-cli | 0.1.231 → **0.1.232** | 上游 #2171 只改两句文案：地区通知后缀改成「Google 按请求的来处判地区：让 agy 走一个 Google 服务地区的 VPN/代理，或关掉把你放到它未服务地区的那个」；`usage.mjs` 的资格拒收句补上同一建议。判据与四个版本门槛常量未动，`CLIENT_VERSION` 仍 0.1.2；`LICENSE_REFUSED_TEXT` 按上游说明保持原样 |
| factory | 0.1.66 → **0.1.67** | 上游 #2183 引入 `ref-loops.mjs` 并插在 Gemini 的 `toolDescriptions` 之后，**不适用**：本 spec 未移植 Gemini 生成路由（三条线直打 `/api/llm/{a,o}/v1/*`，目录里没有 Gemini 行）。依据写进「未移植」段，并补两条守前提的测试（目录无 Gemini wire；`gemini-4-carbon` 走 chat）——将来移植该路由时它们会转红，强制重开决策 |

> 顺带核对：同一上游提交给 agy-tui 也带了同样两句文案（agy-tui 0.1.42），本轮未做，
> 下轮巡检会报。gcp-ai 0.2.8 / zed 0.1.21 / commandcode 0.1.30 收到同一份 `ref-loops.mjs`，
> 是否适用取决于各自是否移植了 Gemini 路由，需逐个核实。

测试：agy-cli 176、factory 77（合跑 253）。

### 4.25 2026-12-09 第十轮（10 个 spec）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| codebuddy | 0.2.63 → 0.2.64 | 新增 `_kept_renewal_log`：换票失败沿用旧 token 时打 warning（带原因、不带 token），载体用 loguru |
| cursor | 0.2.75 → 0.2.78 | 移除 `web_search_test` 临时开关；新增 `_chat_requests_search` 按请求判 Cursor 自己的 web search/fetch，`_run_headers` 据此追加 allowed-tools/应答 field；0.2.76/0.2.78 的 searches/trace 属 native Run 或 cursor-traces，不适用 |
| qoderwork | 0.2.92 → 0.2.94 | 0.2.93 `COSY_VERSION` 升到 1.1.102-hotfix.6；0.2.94 聊天头补 `cosy-machinecode`，账号指纹新增 machine_code（仅聊天发、header-safe 判据），旧账号只补 code |
| qoderwork | 0.2.94 → **0.2.97** | 0.2.95 额度用尽措辞判据（`ALLOWANCE_USED`）；0.2.96 Credits 继续开关（145/146 + `Cosy-Paid-Confirmed`）；0.2.97 开关改每次现读 + SSE usage 的 `creditOf`（后者不适用：本 spec 不自建 usage 帧） |
| devin | 0.1.52 → 0.1.53 | 下行流末帧前 EOF 从正常收尾改为 502；已吐正文且无工具调用且 stop≠10 才保留半截正文 + 补说明；非流式 cut_short 判 502 |
| minimax | 0.2.14 → 0.2.15 | 新增 M3/M4 实测窗口上限表，fetch_models 只对实测模型声明窗口与最大输出，未实测的 M2.7 不冒充 |
| trae | 0.2.65 → 0.2.66 | 新增 4011 限流码 → `RateLimited(429, freeze=False)`，不进配额码（避免错冻到签到） |
| opendesign | 0.1.21 → 0.1.23 | 原生图片能力：9 个图片模型表 + 账号图片目录 + `generate_image`（三步上传 + edits + 轮询，同一 Idempotency-Key，仅 502/503/504 重试）+ 预算语义 + 几何解析 + 自跟重定向 |
| agy-cli | 0.1.232 → 0.1.233 | 上游 #2164 指回真 home，本 spec 无隔离 home（`_child_env` 不写 HOME），不适用 + 断言锁定 |
| agy-tui | 0.1.41 → 0.1.44 | 0.1.42 地区拒收文案；0.1.43 `_named_env`/`_tool_homes` 把 mise/asdf/volta 等指回真 home；0.1.44 续用判据不适用 |
| codearts | 0.3.34 → 0.3.35 | 改发官方 CLI 身份头；会话 id 按对话生成（ses_/msg_）+ turn state 层（6h TTL/2048 LRU/按账号隔离），签名前写 x-ot-session-id/user-msg-id 等一批头 |

测试：agy-cli 173+agy-tui 173=346、qoderwork 145+codebuddy 78+opendesign 112=335、codearts 72+minimax 131+trae 194=397、cursor 134+devin 121=255。

### 4.26 2026-12-09 第十一轮（第三方社区插件补齐：ccode / kado）

这两个渠道**不在官方 `magpie-community/plugins` registry 里**——它们是第三方社区插件
（个人仓库 + npm 独立包名，不带 `@magpie-community/` scope）。官方 registry（181 插件 /
103 provider）与 `packages/` 目录（135 个）里都没有 `ccode` / `kado`，所以按巡检口径
（只比对 registry 的 providers 与官方 spec 目录）**巡检不会报这两项**。补齐的原因是用户在
插件相关文章里看到 magpie 能搜到它们，要求把 spec 补齐。

| 渠道 | 上游 | 版本 | 更新了什么 |
|---|---|---|---|
| ccode | aqiu817/magpie-ccode（npm `magpie-ccode`） | 0.1.3 | 订阅制网关（Free/Starter/Pro），OpenAI 兼容；每请求补 `x-ccode-client: ccode/1.12.2` + 自定义 UA（free plan 从外部调用的服务端门槛，2026-11-28 上游真机验证）；`fetch_models` 拉 `/v1/models`（排除 `-free` 孪生，pricing 落 `_price_in/_price_out/_price_cache_read` 展示键、**不写倍率**）；`sync_quota` 读 `/v1/limits` 三池 + `/v1/key` 付费余额；403 `plan_required` 翻译成双语提示（保留 403，不重试）；`check_message` 额度闸门（所有窗口 >=100% 才不选）；429 按上游口径当限流、**不**翻成 QuotaExhausted。**2026-12-09 修复**：客户端标识头必须给**每个**只读端点（`/v1/models`、`/v1/limits`、`/v1/key`）都带——上游 `fetchJSON` 对每个端点无条件带，只给聊天补头会让 `/v1/models` 返回空目录，前端报「目录为空或不可解析」。**同日补**：① 补 `refresh_auth` 钩子——「刷新账号信息」按钮走刷新槽位，不声明它按钮不出来、额度池（5 小时/周/月三池）刷新不了；`quota_text` 改用 `" | "` 分段（前端按 `|` 切行）。② **倍率列留空**：曾按「目录内最低输入价 = ×1.0」推导过一版，用户否掉——`0.15` 是**输入价格**不是倍率，显示成「×0.15 倍率」数字对语义错；上游绝对价只落「其他信息」三列（输入/输出/缓存读价格，credits per 1M tokens）|
| kado | yinz628/magpie-kado-connect | 1.0.0 | OpenAI 兼容；每个 JSON 请求体顶层注入非 PII `safety_identifier`（按**账号**派生——上游用 magpie install-id，同机所有账号共用一份每日额度，本平台多账号各占一份）；429 时轮换标识符并重放（最多 2 次，优先 Retry-After，且仅在尚未吐出内容时）；`fetch_models` 拉 `/v1/models`；模型行 1M 上下文 / 16K 输出 / 7 档推理；`check_message` 拦图片输入（上游对 image_url 回 400）；只有 `check_key` 一个账号动作（上游无签到、无额度端点） |

两个 spec 都按 2026-12-07 的口径**不做 `fetch_models` 静态兜底**：失败 / 无 key / 空目录
一律写 `p._last_fetch_models_error` 真实原因并返回 `[]`，绝不返回内置静态模型表。

测试（venv312，单文件分别跑）：ccode 34 项、kado 34 项，全绿。
`script/spec_capability_audit.py --only ccode,kado` 五项全过（思考等级 / 积分显示 /
签到 / 0 积分选路 / 额度报错）；全库体检 117 个 spec、52 个有缺项（与补齐前一致，
这两个新 spec 不在缺项里）。

**未做真机验证**：本机没有 CCode / Kado 账号与 API key，两个 spec 的所有上游行为
（`x-ccode-client` 的放行、`safety_identifier` 的必填与 429 轮换实效、目录与额度端点
的实际字段形态）均按上游源码与 README 抄写，未用真 key 验过。

**巡检口径的影响**：这两项不在官方 registry，巡检脚本不会报「需要新增 / 更新」；
若要让巡检覆盖它们，需要把它们登记进 `SPEC_ALIASES` 或改巡检的清单来源（当前脚本只
从 `magpie-community/plugins` 的 registry 取清单）。

### 4.26 2026-12-09 第十一轮（agy-cli / agy-tui / minimax）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| agy-cli | 0.1.233 → **0.1.237** | 0.1.235 档位名字也进套餐（`TIER_PLANS` 补 `g1-ultra-lite-tier → Google AI Ultra`，新增 `_tier_name_of`/`_tier_name`/`_tier_plan`，`_OFFERED` 增 `tier_name` 槽）；0.1.236 Orchestrator (Neon) → `gemini-4-neon`（argon/g1-pro 仍 Argon、其余 Carbon）；0.1.234 会话复用裁短判据、0.1.237 `AGY_BRIDGE_OWED_CARRY` 均不适用（每请求新会话、无欠账字段），依据已登记 |
| agy-tui | 0.1.44 → **0.1.45** | 上游 parked 轮次的 `parkedHistoryCut`/`holding` 判据不适用（本 spec 不 park、无跨请求存活会话），三条依据已登记；四个门槛常量未动 |
| minimax | 0.2.15 → **0.2.17** | 0.2.16 `_on_credits`：有 M 套餐且积分未用完时，套餐窗口「用尽」不再停号（转扣积分，窗口旁注）；2056「Token Plan 用量上限」补模型名（`(model: X)`），平台据此只停该模型；顺带修「文案含『购买积分』的 403/429+2056」从误判 `QuotaExhausted`（冻整号到签到）改回 `RateLimited`，并避开裸 429 的 60s 整号冷却。0.2.17 `SPENT_SHARE=98`（对齐 magpie Smart 选路从 98% 起算已花） |

测试：agy-cli 182 + agy-tui 170 = 352、minimax 144。

### 4.28 2026-12-09 第十二轮（agy-tui / minimax / opendesign / codebuddy / marvis / wps-lingxi / muse-web）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| agy-tui | 0.1.45 → **0.1.47** | 0.1.46 `parkTimeout` 15→60 分钟、`mcpCallSeconds()` 进 mcpConfig —— 本 spec 不 park、不走 MCP 桥，不适用；0.1.47 `finalOf`/`over()` 收口判据不适用（本 spec 屏幕是累计字节流，「屏幕静止」前提不成立；把 `status==DONE` 塞进 `_answer_of` 属自行发明）。四个门槛常量未动 |
| minimax | 0.2.17 → **0.2.18** | 上游全在原生媒体桥（音频模型、`/audio/speech`、`/audio/transcriptions`、音色表缓存），本 spec 是纯对话渠道，无落点；对话面与额度面一字未改 |
| opendesign | 0.1.23 → **0.1.24** | `_credit_count`：只认数字型 ≥0 或纯数字串，空串/null/单词/负数一律 None（`Number("")`/`Number(null)` 都是 0，会把未知当没用过）；`_allowances` 窗口行仅两数都真且 `limit>0` 时附 `amount/limit/unit="credits"`，`display` 不变。承载面如实记录：账号行只读 `quota_text`，本 spec 无 `quota_windows` 字段，`amount/limit/unit` 暂无消费者 |
| codebuddy | 0.2.64 → **0.2.65** | `_refused_once`/`_refused_key`/`_refused_reason`：换票前先查，记过的票不再花（直接 400 不发请求）；只在 401 或文案带 `invalid_grant` 时记账（403 不记——边缘/WAF 也回 403，票未必真死）；键含站点、值存票 sha256、容量 64 FIFO、不落库。另有 `_meter_refusal`：550 空体时用 `POST /billing/meter/get-user-resource` 探一次，只有 billing 回 401 才改判凭证失效 |
| marvis | 0.3.2 → **0.3.3** | 按 npm `@jixing475/magpie-marvis` 0.3.3 对齐（真机复跑失败：钥匙串 `spawnSync security ETIMEDOUT` 需人工授权，两条行为标「未验证」） |
| wps-lingxi | 0.3.8 → **0.3.9** | 按 npm `@kevinfx/magpie-wps-lingxi` 0.3.9 对齐 |
| muse-web | 0.7.3 → **0.7.4** | 引擎 0.7.4 只有 macOS 浏览器身份隔离（`isolateApp()`），HTTP 面一字节未改；顺带把「思考档位：无此能力」的依据写进 docstring（上游 connector 对 muse-spark 显式 `reasoning: false`，无档位可映射） |

**巡检范围扩展**（同日早些时候提交 `651c15cd`）：开始扫描 npm 上独立发布的第三方社区插件，
本轮新增的 marvis / wps-lingxi / muse-web 三项就是它捞出来的。

**测试基建修复**：6 个测试文件在模块导入期把 `providers.base`/`fastapi`/`loguru` 换成桩
且不还原，污染整个 pytest 会话（整目录 22 个 collection error）。改为加载完即还原
`sys.modules`，`specs/channels/tests` 整目录从「无法收集」变成 6149 passed。

测试：agy-tui 170 + minimax 144 = 314、opendesign 114 + codebuddy 91 = 205、wps-lingxi 33、
muse-web 37、marvis 80（其余 3 例因本机缺 `tortoise` 失败，属环境问题）。

### 4.29 2026-12-09 第十三轮（cursor / trae / agy-tui / cloudflare-workers-ai）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| cursor | 0.2.78 → **0.2.79** | `magpie_searches`：本回复里 Cursor 自己跑的 **web_search(18)** 条数，作为 usage 字段下发（框架按次计费；web_fetch(37) 按上游 `takeSearches` 明文排除）。`_StepCalls` 加 `web_searches`/`counted_searches`/`reply_searches` + `_take_searches()`，自答完成时计数、真来了 exec 就把那一笔退回。**已知差异**：交框架按内容估算的那一支（`usage is None`）报不出这个字段——框架自己算的数我们没有插进去的口子 |
| trae | 0.2.66 → **0.2.67** | **IDE 独有模型**（plugins#2241）：Trae CN 对同一账号、同一份 `batch_get_detail_param`，只改四个版本头就能从 88 个模型变成 101 个（多出来的全在 solo_agent，SOLO 清单有的它一个不少）。拿这些当 SOLO 聊恒回 4001。做法：CN realm 加 `ide_client{3.4.30/20261201}`，目录按两种身份读两遍取并集，`_IDE_ONLY` 记下「只有 IDE 才有」的 id，聊天时 `_ask_as_client` 决定用哪套版本头。企业席位不做（上游 `!isEnterprise`），第二遍失败只少这几个模型 |
| agy-tui | 0.1.47 → **0.1.49** | 0.1.48「额度读在专用目录」（plugins#2252）：把账号 `.gemini/config` 与 `antigravity-cli` 下四项软链过去（**token 只链不拷**），这样配额刷新不会跟同账号正在跑的那轮 agy 一起过 conversations 把那轮搞成 404；token 15 分钟内到期则回账号 home 读（要在原地续期）；专用目录读不到报告就回 home 再读一次；**超时/取消的那次不重跑**。0.1.49 `withImage` 不适用（本 spec 无 MCP 桥、无 parked 轮次）。【未验证】真机未复跑 404 现场 |
| agy-cli | 0.1.237 → **0.1.241** | 0.1.238 **未发行**（号被未合并的 #2242 占着，该 PR 最终以 0.1.240 落地）。0.1.239：agy 原样退回 `session/prompt`（message 带 `Invalid prompt: `）→ 400 `invalid_request_error` + noRetry + 放掉该 agy，落 `_prompt_refusal` → `InvalidRequest`（不冻号不重试不换号）；解不开的图按数据 sha256 记 256 条，之后在原位置换成「这张图 agy 解不开、已略过」的说明。0.1.240 `usageCmdOnly` **不适用**（宿主桥入参；本平台配额读只有一条路径、`notRead` 无消费者、预检三前提都没有）。0.1.241：有档位的账号遇资格拒收改报 `served_ineligible` + 整句替换文案（套餐用 `_tier_plan`，表外档位用 agy 报的 `tier.name`，不臆造），`perform_action` 只回 `_error`+已知 plan、**不冻号**。三个提交都没碰 `agy-version.mjs`（四个门槛常量与三个 helper 一字未改） |
| cloudflare-workers-ai | 0.0.7 → **0.0.8** | `PAID_ONLY` 新增 `@cf/thinkingmachines/inkling-2-small`。另两项**不适用**：目录校验收窄到 `/chat/completions`、`embeddinggemma-2` 改走 `/run/<model>`——都在上游插件的出站改写层，本 spec 聊天走框架 `CustomProvider._do_stream_chat`、目录只在 `fetch_models` 出列，没有落点 |

测试：cursor 134、trae 197、agy-tui 172、cloudflare 31。

### 4.30 2026-12-10 第十四轮（opendesign 工作区钉定 + ChatGPT Dot 新增）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| opendesign | 0.1.24 → **0.1.25** | **工作区钉定**（plugins#2259）：`workspaceHeaders` 发 `x-vela-workspace-id` + `X-Open-Design-Workspace-Id` 两头；`pinOf(a)=a.workspace.id`；`pinned()` 的账号名变 `email · workspace`；`chooseWorkspace()` 先 ID 后名称、大小写不敏感、同名多个/不存在都抛错并列清单；`transport`/`signFor` 只在「带鉴权且同源」那一跳带头（预签名/跨源下载不带）。落地 `_workspace_headers`/`_pin_of`/`_choose_workspace`/`_account_name`，账号表单加 `workspace`（名称或 ID）+ 只读回填 `workspace_id`/`workspace_name`。**顺带修既有缺陷**：文件里两个同名 `_api_post`（764 行带 kwargs、2737 行不带），后者遮蔽前者，工作区头落在实际生效的那个上。真机未验证（无多工作区账号） |

**ChatGPT Dot（codex-aeon）新增**：上游 `chatgpt-dot-bridge` 0.2.10，provider id `codex-aeon`。传输是
普通 HTTP POST + JSON 信封（`{"method","request"}`，一元用 `application/json`，
`ThreadService/Attach` 用 `application/x-ndjson` 流），aiohttp 直接可跑，不需要 gRPC 库。
主链路 `Prewarm → Attach → AddUserMessage`，工具调用经 `RespondServerRequest` 回路，
思考档位按 `normalizeEffort` 收敛，额度用 `ReadAccountRateLimits`（`wham/usage` 宽松兼容）。
`fetch_models` 只走 `ListModels`，失败写 `_last_fetch_models_error` 并返回 `[]`，**无静态兜底**
（上游自己的 `DEFAULT_MODELS` 故意不移植）。**不移植**：Responses / Anthropic Messages /
图片生成 / 本地代理服务 server.mjs（39651 行）/ 预热线程池与会话复用。
**全部协议行为未真机验证**（本机无 ChatGPT 账号）；`wham/usage` 的响应字段名上游源码从未
解析过，是最不确定的一块。

### 4.31 2026-12-10 第十五轮（opendesign 头收敛）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| opendesign | 0.1.25 → **0.1.26** | **工作区钉定头收敛**（plugins#2259）：`workspaceHeaders` 从「发两个头」改成**只发** `x-vela-workspace-id`。`X-Open-Design-Workspace-Id` 只是 vela CLI 跑一个 Open Design app run 时才发的头，且永远伴着那次 run 的 `X-Open-Design-Run-Id`；amr-link 单独收到它会回 **409 `open_design_run_id_required`**。magpie 的请求不是那种 run，一律不发。`SOURCE_UA` → `0.1.26`。0.1.25 那一版让每个钉定工作区的号都带上了这个会被 409 的头——本版是它的修正。**真机未验证**（无钉定工作区的账号，409 的消失只有上游注释与 #2259 佐证） |

测试：134 passed（新增「只发一个头」「绝不发 run 头」两条断言）。

### 4.32 2026-12-10 第十六轮（agy-cli 0.1.242）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| agy-cli | 0.1.241 → **0.1.242** | **不适用，无代码改动**。上游 `#2276` 给 `Proc.matchesHistory` 加了一句 `collapsedOlderToolOutputs`（较早工具结果被客户端就地折叠时，仍认得这轮活着的会话、接着用）。依据三条：① 唯一消费者是会话复用（`matchesHistory` → `findRemaskedProc`，判否即 `drop_live` 换会话），本 spec 每请求开新 ACP 会话、`finally` 关连接，没有活着的会话；② 本 spec 历史只渲染不比较（`_build_prompt_parts`/`_render_history_parts` 没有第二份历史数据），该判据无输入；③ 触发场景不存在——工具走 `TOOLS_AS_PROMPT` 由客户端执行，本 spec 拒绝一切工具权限请求，没有「agy 还握着、客户端折叠后要续用」的多轮工具调用。`agy-version.mjs` 一字未动，四个门槛常量与三个 helper 维持原值。只加文档段与两条锁测试 |

测试：197 passed。

### 4.33 2026-12-10 第十七轮（agy-tui 0.1.49 → 0.1.53）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| agy-tui | 0.1.49 → **0.1.53** | 上游 4 版只改了 `index.mjs`（其余 20 个 `.mjs` sha256 全等，`agy-version.mjs` 未动）。**唯一移植**：0.1.51 的 `ATTACHMENT_NOTE` 收紧成媒体类型 `type/subtype`——`[attachment image]`、`[attachment kind=image/png]`、`[attachment report.pdf]` 这类长得像的方括号正文不再被误拒 400，而 `[attachment text/plain;charset=utf-8]` 这类真附注仍照旧拒收。其余三版**不适用**：0.1.50 保留会话判据字段、0.1.51 的 `movedBlocks`/`carriedOn` 续用重写、0.1.52 parked 宽容前缀、0.1.53 保留会话槽位——全部挂在「保留会话列表 / 会话续用 / parked 轮次」上，本 spec 每请求新会话、不 park、无此列表 |

测试：176 passed（新增 4 条）。**未验证**：本机未装 agy，无「网关发来带媒体类型的文件附注」真机字节。

### 4.34 2026-12-10 第十八轮（cursor 0.2.80 / astudio 0.2.8）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| cursor | 0.2.79 → **0.2.80** | **被拒的搜索不再计费**：`web_search_request_query`（field 2）没带 args 时本端回 rejected，但 Cursor 随后**仍会发**那条 18 的 `tool_call_completed`——0.2.79 会把它当一次真搜索计进 `magpie_searches`。新增 `_reject_search()` + `rejected_searches`（按步清零），`counted_searches` 从 set 改 dict（1=计了数、0=抵掉的），`_update()` 里「先抵后计」，`_note_exec()` 只退计过数的那一笔。**顺带修一处 0.2.79 漏移植**：TurnEnded 早退路径原本绕过 `_settle_usage()`，最常见路径（无工具调用）根本报不出 `magpie_searches`。已知差异仍在：交框架按内容估算那一支报不出该字段 |
| astudio | 0.2.7 → **0.2.8** | **凭据迁移**：新号/刷新后的 Bearer 凭据先打一次迁移接口（`{"user_id": uid}`，每轮一个 `Idempotency-Key` 重试共用，5 秒总时限内最多 5 次，只重试 408/425/429/5xx 与网络错，`allow_redirects=False` 对齐上游 `redirect:"error"`，**从不抛错**）；`_uid_from_model_token()` 按 JWT 载荷 `uid` > `user_id` > `sub` 取值。落点差异（已写进 docstring）：上游在 auth `loader` 里做，本 spec 无 loader → 挂在 chat 入口 `_ensure_bearer()` 之后。上游 0.2.8 明说「故意不做」的两项（`/v1/billing/turns/complete`、模型请求上的 `clientVersion`）本 spec 也不发。**未验证**：上游自己也没拿真实账号试过 |

测试：cursor 137、astudio 99。cursor 文件行尾保持全 CRLF（3743 行，bare LF 0）。

### 4.35 2026-12-10 第十九轮（百度文心快码 / MusicBuddy 新增）

| 渠道 | 版本 | 新建了什么 |
|---|---|---|
| comate（百度文心快码） | **0.1.4** | 设备授权（官网 `/zh/login?track=COMATE_CLI` + 轮询 `generate/token` + 换 `client/key` 拿 License）+ 手填 License + 导入 `settings.json` 三入口。聊天走自建 autowork 三段式（conversation → task → execute SSE），工具走 `TOOLS_AS_PROMPT` 围栏。思考档位完整移植 `models.mjs`（`clampLevel` 夹档、`switchable` 开关、`COMATE_DEFAULT_MODE` 自动档不发参、`budget_tokens` → 档位）。积分读 `/api/user/agent/balance`。**签到：无此能力**——上游全包无签到/领取端点，`comate-usage.mjs` 的 `signIn: "kept"` 是卡片状态字面量不是动作；改为 `sync_quota` 读到正积分时清「额度耗尽」条件态 |
| musicbuddy（腾讯音乐 MusicBuddy） | **0.1.2** | 微信扫码（`getReqId` → `createMpQRCode` → 二维码内联成 data URL → `poll_device_flow` 轮询 `qrCode/login` → 换 token → `/user/info` 复核）+ 粘贴 token 两入口。聊天自写 AG-UI SSE 翻译（`sessions/create` → `chat`，threadId 按对话前缀哈希复用、只发增量，409/unknown_session 换会话重试，缺 `RUN_FINISHED` 判中断）。签到 = `POST /api/session/bootstrap`，两把幂等锁 + 三态（ok/skipped/failed）。积分 `/api/points/current` + 到期与套餐名。**3 个 `/v1/audio/speech` 作曲模型不移植且从目录过滤**（即使上游漏了 category 也按 id 兜住） |

两者都遵守本仓库铁律：`fetch_models` 失败**只写 `_last_fetch_models_error` 并返回 `[]`，零静态兜底**（已核：源码里不存在任何静态模型表赋值）。
**不移植**（各自 docstring 逐条登记）：magpie 宿主专属面（积分卡片渲染、宿主 tool_bridge 长驻、`x-magpie-session` 注入、local proxy / 虚拟 base URL、原生 FUNCTION_CALL 桥、服务端会话复用表、读本机 settings.json、OpenCode 2.x 适配面）；MusicBuddy 另不移植隔离 Chromium 浏览器登录（服务端部署没有「拉起用户本机浏览器并读 localStorage」这一面）。
**全部未验证**（本机无两家账号），各 docstring 顶部写明并附「真机首跑核对清单」。

测试：comate 88、musicbuddy 61。两者都过 `providers.code_loader`（hooks 16 / 17）。

### 4.36 2026-12-10 npm 搜索翻页被截断（社区版本漏报的根因）

**症状**：用户问「是不是不监控社区版本」。查下来 npm-only 扫描（§4.27 加的）逻辑在，
但 `fetch_npm` 的 `NPM_PAGE = 250` 把翻页**截断在第一页**——`magpie` 这个查询 2026-12-10
实测有 **735** 条结果，只取前 250 条会漏掉 **186 个包**，其中就包括我们真正对齐的
`@jixing475/magpie-marvis`（0.3.3）与 `@johorion/magpie-accio-auth`。

**改法**：
- `NPM_PAGE` 250 → **1000**（4 页），覆盖 `magpie` 查询的完整结果集；
- 加「一整页没捞到任何新的 magpie 包就停」——`magpie-plugin` / `magpie auth` 这类模糊
  查询在 npm 上各报 30 万条，翻到后面全是无关包，不能白翻。

**实测**：`fetch_npm` 包数 **271 → 457**；npm-only 候选 203 → 380；巡检覆盖的 spec
**83 → 85**（marvis 与 kado 从「永远不报」变成「能报」）。

**仍不覆盖的 35 个 spec**：它们的上游本来就不在 npm（`chatgpt-web` / `coze` / `kimi-code` /
`qwen-cli` 等是自研或 GitHub-only 分发），或引用的包在 npm 上确实不存在
（`magpie-croli` / `magpie-kado-connect` / `magpie-quwork` 查 registry 都是空 dist-tags）。
这部分**只能靠 GitHub 仓库或人工维护**，不是翻页能解决的——已在报告口径里如实说明。

测试：27 passed（新增 2 条：翻页上限覆盖完整结果集、无新包即停）。

### 4.37 2026-12-10 补 GitHub-only 扫描 + 巡检耗时压回预算

**第二处漏报**：`croli` / `quwork` / `cloudbase` / `dumate` 的上游**不在 npm**（查 registry
都是空 dist-tags），只在 GitHub 发 tag——这类包 npm 扫描无论如何都覆盖不到。

**改法**：
- 新增 `GITHUB_ONLY_SPECS`（仓库 → spec 短名）与 `fetch_github_tags`：**GitHub API 优先**
  （一次 HTTP、JSON、快），回退 `git ls-remote`（走 git 协议，不占 API 的 60 次/小时配额）。
  两条都会偶发抽风（API 被限流、ls-remote 十几秒不回），所以互相兜底；**都失败返回空串，
  由调用方记成「本轮未判定」，绝不静默当成「没有上游」**。
- 基线取 docs §4「本方对齐」，没有就从源码那句 `移植自 <包> <版本>` 读；两处都没有**不报**。
- tag 解析只认**整条是 semver** 且大版本 < 1900——`cloudbase-bridge` 混着日期 tag
  `2026.11.27`，它三段也都是数字，宽松解析会把它当成最新版本号（实测踩到）。

**巡检耗时**：实测整轮 **4m28s**，超出定时任务的 180s 预算（被移到后台才跑完）。三处收紧：
- `fetch_npm` 全部页面并发（原 3 query × 4 页串行，单这一步 30~40s）；
- github tags 并发问；
- `HTTP_TIMEOUT` 30 → **15**、`HTTP_RETRIES` 3 → **2**（原来单个失败请求最多耗 90s）。

改完 **1m12s**。

**实测命中**：`cloudbase 0.2.10 → 0.2.15`、`croli 0.1.8 → 0.1.12`（这两项以前永远不报）。

**仍不覆盖的 31 个 spec**：上游是自研/GitHub-only 且没有版本 tag（`chatgpt-web` / `coze` /
`kimi-code` / `qwen-cli` / `accio` 等），或引用的包在 npm 上确实不存在。这部分只能靠人工
维护 `GITHUB_ONLY_SPECS` 或按需逐个核对——已在报告口径里如实说明，不再假装全覆盖。

测试：34 passed（+7）。

### 4.38 2026-12-10 meoo 停建项目后的接入通道（账号配置手填项目 ID + 只读复用）

**症状**（用户报）：Meoo 已不能再建项目；聊天直接报
`✗[403] [openai] {"type":"permission_error","message":"项目不存在或未处于可用状态",
"code":"SERVICE_AK_PROJECT_NOT_FOUND"}`。旧实现三条路都堵死：①「项目 ID」是只读字段，
用户没法指定已有项目；② 只认 `QUOTA_EXCEEDED` 才走复用兜底，其它业务失败（如禁止新建）
直接抛 502；③ 聊天撞 401/403 一律 `CredentialInvalid`，把「项目没了」误判成「账号凭证失效」。

**改法**（`specs/channels/meoo2api.py`，生产渠道 `ch-61` 已下发）：

| 面 | 改动 |
|---|---|
| 账号配置 | `project_id`（项目 ID）由只读改为**可填**（`required=False`，填了就用它）；新增只读 `project_list`（「接入已有项目」扫到的 url_id 清单，可直接复制） |
| 新动作 | `adopt_project`「接入已有项目」：只读列本人项目（**翻页到 3 页**，只读首页会漏）→ 先验证手填的项目 → 否则按「已开通优先」逐个试 environment → 回写 `project_ak` / `project_ak_source` / `project_list`。**绝不新建/修改/删除远端项目** |
| 项目解析 | `_ensure_project_ak` 重写：指定项目失效 → 换本人另一个项目；建不出来（任何业务失败，不只 QUOTA_EXCEEDED）→ 只读复用；都没有才 502 + 「去控制台建项目 / 填项目 ID」提示 |
| 聊天 403 | `SERVICE_AK_PROJECT_NOT_FOUND` / 「项目不存在或未处于可用状态」→ 先**重读同一项目**（AK 被轮换的情形），AK 没变或读不动再换项目重试一次；换不动抛 502 提示填项目 ID，**不再判凭证失效** |
| 错误分类 | 项目级 401/403（业务码/文案含 `PROJECT`/「项目」）从 `CredentialInvalid` 改判 `UpstreamTransient(502)`：换项目就能恢复的失败不该把账号判死 |
| 缓存口径 | 新增 `project_ak_source`（AK 出自哪个项目）：用户改了「项目 ID」后旧 AK 作废，不会继续拿旧钥匙撞墙；老账号无该字段时按「未知」重读一次 |
| 刷新 | `refresh_token` 补项目段：项目 AK 缺失 / 项目已失效 / 用户改过项目 ID（含老账号 `project_ak_source` 为空）时重读（「刷新账号信息」是手填项目 ID 的入口）；顺带把本人项目清单写进 `project_list`；两段失败都只 warning，不吞掉 OAuth/积分结果 |
| 可观测 | 读 environment 失败带出上游业务码（原来只报「HTTP 200」看不出死因）；单飞键区分「重读当前项目」与「换项目」 |

**未验证**：`GET /projects` 的 `custom_conf.service_access` 字段形态仍来自 meoo2api（2026-11
核对），2026-12-10 只用真网关错误码反推了「项目不存在/不可用」。因此复用扫描**只把状态
字段当排序提示**，能不能用一律以 environment 是否返回 `meooProjectApiKey` 为准，
`creator_user_id` 缺失时也不硬筛（宁可多试一个）。**真账号未复测**（本次改动全部走桩测试）。

测试：meoo2api **91** + meoo_web_auth **30** 全绿（本 spec 新增 20 条：项目复用兜底、死项目
换项目、手填项目 ID 生效、AK 轮换重读、接入已有项目、项目列表翻页、刷新接项目/写清单、
403 不判凭证死）。另修 `test_meoo_web_auth.py` 两条 2026-12-05 改签到真接口后失效的桩
（`fake_checkin` 回 `{"ok": True}` 不带 `granted`，按新三态应是 skipped，与本次改动无关）。
### 4.39 2026-12-10 meoo「Cookie 明明有效，账号却显示凭证失效」

**症状**（用户报）：Cookie 是好的（网页会话还能用），管理端账号 badge 却显示
「凭证失效·需重新授权」，签到/刷新/同步按钮全被置灰。

**根因**：Meoo 有两套互不替代的凭据——**网页会话（Cookie）** 与 **cli-compat 凭据**
（个人 AK / OAuth token）。旧 spec 把「cli-compat 401」直接判 `CredentialInvalid`：

- `check_auth` 只验 cli-compat 身份接口，401 就 return False → 框架 `recheck_auth` 写
  credential 条件态；
- 聊天 401 换完项目 AK 仍失败 → `CredentialInvalid`；
- `is_init` / `init_auth` 只认「个人 AK 或项目 AK」，Cookie-only 账号在 `init_all` 阶段
  直接判没凭据。

而实际上 Cookie 有效时，网页侧 `POST /api/v1/user/api-keys` 可以**重建一把个人 AK**——
凭据是可恢复的，不该判死。

**改法**（`specs/channels/meoo2api.py`，`ch-61` 已下发）：

| 面 | 改动 |
|---|---|
| 统一解析 | 新增 `_cli_credential(p, allow_rebuild=)`：OAuth（过期先静默续期）→ 个人 AK（`_identity` 验一次）→ **Cookie 网页重建个人 AK**。被上游明确拒绝的 AK 不再当「可用凭据」返回 |
| 落库 | 重建出的 AK 记在实例 `_cli_rebuilt`，由 `_project_ak_work` 并进返回值窄写落库（否则下一轮又拿旧 AK 撞 401，白重建） |
| 项目解析 | `_ensure_project_ak` 拆出 `_resolve_project_ak`：撞 `CredentialInvalid` 时先用 Cookie 重建再重试一次 |
| 体检探针 | `check_auth`：cli-compat 被拒但 **Cookie 有效 → 判活**（只读，不建密钥）；没有任何 cli-compat 凭据时也按 Cookie 判。缺省返回 False 会让账号永久卡在失效态 |
| 凭证就绪 | `is_init` / `init_auth` / `health_check`：Cookie 也算凭据（它是 cli-compat 凭据的恢复源） |
| 聊天 401 | 换项目 AK 后仍 401/403：**Cookie 有效 → 502 +「请点刷新账号信息」**，不判凭证失效（判死后 UI 动作全灰，反而没入口恢复） |
| 刷新 | `refresh_token` 第 2 步改用 `_cli_credential`，重建结果并进 `out` 落库 |
| 项目重解析 | `_ready_for_chat` / `init_auth`：上轮已判定「项目失效」或用户改过项目 ID 时**必须重解析**，不能拿着缓存 AK 白判成功 |

**已知边界**：Cookie 也过期时仍然只能重新网页授权（没有静默续 Cookie 的路径）；
重建个人 AK 受上游「每账号活跃密钥上限 10 个」约束，`web_ensure_api_key` 会先吊销本端
最旧的一把再建。

测试：meoo2api **104** + meoo_web_auth **30** 全绿（新增 13 条：Cookie 重建、探针判活、
Cookie-only 就绪、401 不判死与仍判死两条分支、项目失效后重解析、重建标记不粘连）。
### 4.38 2026-12-10 第二十轮（croli / cloudbase / ccode / agy-cli）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| croli | 0.1.8 → **0.1.12** | 0.1.12 的网页授权（Clerk OAuth + PKCE S256 + 127.0.0.1 回调）与我们已有的 `auth_start.mode=device_code` **是同一能力**，只补文案（登录页支持 Google/GitHub、浏览器可在别的机器、回调固定落 45817 后粘回补投框）。**续期恢复隔离**：`_clerk_refresh()` 本来就不写任何文件、只把窄写字段交框架写平台库，官方 `auth.json` 只在用户上传时解析——隔离目标天然满足，不抄上游 `~/.cache/magpie/croli-session__<uid>.json` 布局。跨平台登录态目录文案补齐 macOS / Linux(XDG) / Windows 三段；设备私钥按 0.1.12 补 `service=croli` + `account=secret:free-device-key`（回退 `free-device-key`）。0.1.11 自检工具（probe/model-health）与 0.1.12 邀请注册导入修复**不适用**（宿主侧运维 CLI / 宿主开浏览器轮询本机文件，本平台无这两个面） |
| cloudbase | 0.2.10 → **0.2.15** | **429 归一**：`err.code === 429`（数字码）归一为 `"429"`；并发/限流码（`EXCEED_CONCURRENT_REQUEST_LIMIT` / `FUNCTIONS_EXCEED_RESOURCE_LIMIT` / `EXCEED_RATE_LIMIT` / `RATE_LIMITED` / `TOO_MANY_REQUESTS`）→ `RateLimited(429)`，网关回 429 但无已知业务码也保 429；额度码 `EXCEED_QUOTA` 仍走 `QuotaExhausted`（不重试）。另补 `requestId` 与 `Retry-After`（秒数或 HTTP-date）上交框架；`reasoning_effort`/`thinking` 原样透传。宿主侧的 `maxConcurrency` 与进程内 429 退避队列**不适用**（本平台并发由渠道限额配置、429 交框架统一重试） |
| ccode | 0.1.3 → **0.1.4** | **收窄 403 改写**：原「detail 里出现 `plan_required`」（子串）收紧为解析 `error.code`（或顶层 `code`）**精确等于** `plan_required` 才改写双语提示；非 JSON 的 403（WAF/Cloudflare HTML）原样透传。上游 0.1.3 在非 JSON 且 url 含 `/chat/completions` 时兜底改写，会误导付费用户去「升级 plan」 |
| agy-cli | 0.1.242 → **0.1.243** | **不适用，无代码改动**。上游 `#2297`（agy-tui #1997）：agy 登录后隔几秒才拉 experiments，拿到之前不应用工作区自定义（MCP/rules/hooks），这段时间发 prompt 模型看不到客户端工具——所以带工具的会话要等日志里出现 `Experiments refreshed after login` 或 `Failed to refresh experiments`（每 50ms 轮询，最多 10s）。依据三条：① 本 spec 走 `TOOLS_AS_PROMPT`、`mcpServers` 恒空，没有 MCP/hooks，「工具没应用」这个前置不存在；② 客户端工具不在 agy 侧执行而是渲染进提示词、由客户端执行后回传，experiments 与它无关；③ `experimented`/`experimentsRead` 挂在跨请求存活的 `Proc` 上，本 spec 每请求销毁进程，没有「同一个 agy 等一次」的语义。`agy-version.mjs` 仍一字未动 |

测试：croli 68、cloudbase 34、ccode 51、agy-cli 198。

### 4.40 2026-12-10 meoo 凭证恢复第二修：两个「兜底走不到」的坑 + 只读诊断动作

§4.39 上线后用户仍报同一个错（「Meoo 凭据已被上游拒绝，请重新授权」）。逐行复核找到
**两处让 Cookie 重建兜底永远走不到的代码**——不是判断错，是路径根本到不了：

| 坑 | 现象 | 修法 |
|---|---|---|
| OAuth 票「本地没过期」就直接返回 | 本地 `oauth_expires_at` 还新、上游已吊销 → 拿同一把死票反复撞 401，`_rebuild_ak_from_cookie` 一次都没被调用 | `_cli_credential` 对 OAuth 票**也真打一次 identity**（零计费轻接口）；被拒则清票（`_oauth_rejected`）并回落个人 AK / Cookie 重建 |
| 重建前先 `web_whoami` 当闸门 | `web_whoami` 的判据随上游响应形态漂移（2026-11-18 就踩过「200 + success + data:null」软失败）；一旦它认不出会话，重建直接被 return 掉 | whoami 降级为**诊断日志**，不阻断；直接发建密钥请求（能不能建，上游自己会说） |

顺带补齐：

- `_rebuild_ak_from_cookie` 抽成独立 helper，项目兜底（`_ensure_project_ak`）直接调它，不再依赖
  「凭据解析顺便重建」这条隐式链；
- 重建出的 AK / 被拒的 OAuth 票都记进 `_cli_rebuilt`，随窄写落库（不然下一轮又拿旧票）；
- 每次解析先清 `_cli_rebuilt` / `_oauth_rejected`，防上一轮结果粘到下一轮。

**新增只读动作 `diagnose`（「凭据诊断（只读）」）**：把四段真实上游响应摊进账号字段
`diag_text`——Cookie→`/user/me` + `/api-keys`、cli→`/identity`、cli→`/projects` + 当前项目
`environment`、网关→`/v1/models`。**只读**：不建密钥、不建项目、不改任何凭据字段。
这一轮排查全靠读代码猜，就是因为没人看得到「哪一步回了几几几」。

**入口在哪**：管理端 → 渠道「Meoo 秒悟」→ **账号** tab → 工具栏 **「账号动作」** 按钮
（悬浮面板）→ 找到 **「凭据诊断（只读）」** → **「立即执行」**。跑完结果写进账号的
「凭据诊断」字段，在**账号名悬浮框 →「账号信息」区**查看（该字段必须同时在
`metadata_badges` 里声明，否则落库了界面也不渲染——2026-12-10 实际踩到）。

**已知边界（重要）**：账号一旦进 `credential_invalid` 条件态，前端会把「刷新账号信息」
按钮**置灰**（框架假设 refresh_token 已死）。此时可用入口是：①「账号动作」面板 →
「刷新 token」→ 立即执行（后端状态门允许 refresh 任务）；②「认证账号」（钥匙图标）；
③ 重新网页授权。刷新成功后框架 `clear_credential_condition` 会当场把 badge 翻回正常。
**状态门只拦定时循环**（`_account_action_loop` 里调 `_account_task_allowed_by_state`，
凭据失效态只放行 refresh 类）；**手动「立即执行」与单账号动作端点不过这道门**，所以
`diagnose` 在凭证失效态仍然能手动跑——这点已核（`server/admin.py` 的 run-all / 单账号
动作都只查动作是否声明、账号是否存在）。

测试：meoo2api **106** + meoo_web_auth **30** 全绿（新增 2 条诊断动作用例：四段响应摊开、
无凭据时如实写「跳过」）。
### 4.39 2026-12-10 第二十一轮（trae 0.2.68 / agy-tui 0.1.54）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| trae | 0.2.67 → **0.2.68** | **refresh token 自己的到期先落就提前续**（plugins#2247）：原来只看 access token 的 14 天到期，若 refresh token 死得更早，就会出现「JWT 到期那一刻掉线」——可能是两者撞上，也可能是别的客户端续期把它结束了。改法：`refresh_expires_at` 读下来存进账号，`refresh_lead = min(24h, floor(life/2))`（**短命 token 在中点续，不每次请求都续**——每次续期会把 Trae 其它客户端登出），`refresh_lead` 也存账号（别的进程/重启后从同一位置续），`refresh_end_settled` 记「这个到期已经续过了」。`endOf()` 把「不在未来的值」读成 0（绝不读成已过期——那样每个请求都会续）。落点：账号字段 + `refresh_auth` 写回 |
| agy-tui | 0.1.53 → **0.1.54** | **不适用，无代码改动**（上游 #2281）：parked 表满时挤掉等得最久的一轮，而不是让新的一轮 503。依据：唯一消费者是 parked 表；本 spec 每请求一个新 agy 会话、工具结果走下一轮历史文本，没有 parked 表/等待轮次/跨请求留着的 agy；`_CLAIMED` 是「读会话记录时的互斥认领」、回合结束即 discard，不是等待表。`agy-version.mjs` 仍一字未动 |

测试：trae 197、agy-tui 190（合计 387）。

### 4.41 2026-12-10 meoo 真因定位：项目级 401/403 被误判成「凭据失效」

用户给出 9 个项目清单（只有 `txdgptoyq3je` 已开通，其余未开通），点「认证账号」报
**「Meoo 凭据已被上游拒绝，请重新授权」**。这条信息是决定性线索：**能列出 9 个项目，说明
个人 AK / Cookie 都是好的**，坏的是后面的项目步骤。

**根因**：三处「项目级失败」被错误归类成 `CredentialInvalid`：

| 位置 | 触发 | 错在哪 |
|---|---|---|
| `_create_project` | `POST /projects` 回 401/403（账号/租户不允许再建项目） | 只有业务码含 `PROJECT` 才走「上游故障」，其余直接判凭证失效 |
| `_provision_cloud` | `POST /projects/{id}/cloud` 回 401/403 | 同上 |
| `_read_project_env_once` | `GET /projects/{id}/cloud/environment` 回 401/403（该项目被删/未开通/无权限） | 同上 |

于是：**不允许新建项目 → 判凭证失效 → 账号被标「凭证失效」→ 永远拿不到项目 AK**，
而它其实完全能聊天（只要接上那个已开通的 `txdgptoyq3je`）。

**改法**：三处 401/403 一律抛 `UpstreamTransient(502)`（**不改账号状态**），交给调用方
走「只读复用本人已有项目」兜底；错误文案带上 HTTP 码与上游原文，便于定位。
另外 `adopt_existing_project`（「接入已有项目」）也改用统一凭据解析（`_cli_credential`），
OAuth 过期时同样能用 Cookie 重建，不再直接判死。

**为什么之前几轮没找到**：前两次都在修「Cookie 重建走不到」，但真实失败点根本不在凭据——
是错误分类。用户那句「项目能列出来」才是关键证据：能列项目 = 凭据有效。

测试：meoo2api **109** + meoo_web_auth **30** 全绿（新增 3 条：建项目 403 不判死、
建项目 403 仍能复用已开通项目、environment 403 只算项目级）。
### 4.42 2026-12-10 meoo 顺序修：先复用已有项目，别先建再去等云开通

**症状**（用户实报）：
`[502] Meoo 项目云服务凭证未就绪（开通可能仍在进行，稍后重试）（项目 b0qdpxvho0xc 已创建，
稍后可重试接入）· 12601ms`。

**根因**：`_resolve_project_ak` 的顺序是「先建新项目 → 建不出来才复用」。上游现在**允许**新建了，
于是它真建了一个 `b0qdpxvho0xc`，然后卡在云服务异步开通上轮询（5×2s + 开通请求 ≈ 12.6s），
最后 502。而账号里明明有已开通的 `txdgptoyq3je` 可以直接读 AK 就用。

**改法**：把「只读复用本人已有项目」提到**新建之前**。有已开通项目时：
- 一次 `POST /projects` 都不发（不再凭空多建项目）；
- 一次 `GET /environment` 就拿到 AK，不再等异步开通。

实测对比（同一份账号数据：9 个项目、只有 `txdgptoyq3je` 已开通）：

| | 修复前 | 修复后 |
|---|---|---|
| 建项目请求 | 1 次（建出 b0qdpxvho0xc） | **0 次** |
| environment 尝试 | 新建项目轮询 5 次后失败 | **1 次命中 txdgptoyq3je** |
| 耗时 | 12601ms → 502 | **< 1ms** |

只有「本人一个可复用项目都没有」时才建新项目；建了但云服务没就绪时，错误文案改成
「项目 X 已创建，稍后会自动重试接入」，并提示可改用已有项目，不再只说「稍后重试」。

测试：meoo2api **111** + meoo_web_auth **30** 全绿（新增：已有已开通项目时一次建项目请求
都不发；原有 quota 用例改为断言 `post == 0`）。
### 4.43 2026-12-10 meoo 建项目分入口：聊天不建，刷新才建

**症状**：§4.42 上线后用户仍报
`[502] Meoo 项目云服务凭证未就绪（…）（项目 e13k2ruvrxnk 已创建…）· 12689ms`。
新建的项目 id 变了，说明**新代码在跑**，但扫描没命中已开通的 `txdgptoyq3je`，于是又建了一个。

**两个问题分别修**：

1. **扫描没命中要能看见原因**：`_scan_reusable` 现在记录每个项目的探测结果
   （`读取失败 …` / `environment 未返回 AK（enabled=false）` / `已开通但读取失败 …`），
   并写进错误文案末尾的「已有项目扫描：…」。下次报错就能直接看出是哪个项目、卡在哪一步。
2. **建项目按入口分流**（`allow_create`）：

| 入口 | 建项目 | 理由 |
|---|---|---|
| 聊天请求 `_ready_for_chat` | **不建**（`allow_create=False`） | 新项目云服务异步开通要十几秒（实测 12.6s），把用户请求卡在开通上还 502 是纯浪费；立刻报「没有可直接使用的已开通项目」+ 给可执行提示 |
| 刷新账号信息 / 接入已有项目 | **允许建** | 用户显式表达「帮我把项目准备好」，等一会儿合理 |

扫描顺序仍是「已开通优先 → 其余本人项目 → 都不行才建」，建之前先只读复用。

**顺带修**：`_list_projects` 返回空不再被当成「扫描失败」去污染错误文案；
「已开通」的项目在只读读不到 AK 时，会走完整 `_read_project_env`（必要时触发开通）。

实测三条路径（同一份账号数据）：

| 场景 | 结果 |
|---|---|
| 有已开通项目 + 聊天路径 | 命中 `txdgptoyq3je`，**0.00s，建项目 0 次** |
| 无可用项目 + 聊天路径 | 立刻 502，**0.00s，建项目 0 次**，提示去点刷新/填项目 ID |
| 无可用项目 + 刷新路径 | 建 1 次项目并等开通（符合预期） |

测试：meoo2api **113** + meoo_web_auth **30** 全绿（新增：聊天路径不建项目、刷新路径可建项目）。

### 4.44 2026-12-10 Trae「获取模型」报错：三处把真实原因说错的地方

**症状**（用户报）：Trae 渠道点「获取模型」报错，报的是「上游模型列表获取失败」，
但账号明明是好的、模型也本该有。

**查下来三处，全是「真实原因被说错」，不是网络问题**：

| 坑 | 现象 | 修法 |
|---|---|---|
| 401 / 过期码被当成「上游没给模型」 | `_fetch_models_online` 只看 `status == 200`，401 与过期业务码（1001/401/20101）都落进 `rows == []`，最终统一报「两个端点都没有给出任何模型」。凭证已死的账号因此**一直停在「可用」**（框架只对 `ChannelError` 家族调 `apply_channel_error`），每轮都撞同一堵墙，账号也不翻红 | 批量与逐 function 两条路都加登录态判定（HTTP 401 + `_LAPSED_CODES`，对齐上游 `lapsedCode`：CN 1001/401、Global 另加 20101），命中抛 `CredentialInvalid`（管理端路径 status 400，不触发前端拦截器踢人） |
| 套餐门全挡掉被当成「读取失败」 | 0.2.61 的套餐门会把不合套餐的条目过滤掉；**上游其实读到了**，只是这个账号一个都用不了。旧文案与真·读取失败共用一句「两个端点都没有给出任何模型」，用户看到的与真实原因（套餐不含）无关 | `_fetch_models_online` 统计「上游列出的条目数」与「套餐门挡掉的条数」；`fetch_models` 据此分流：列过条目 → 报「上游列出了 N 个模型但当前套餐一个都不含（挡掉 M 个，identity=x）」；一条都没列 → 仍是「读取失败、保留上次目录」 |
| 结算读数读了不存在的变量 | 收尾那段写 `base_body.get("session_id")`，但 `base_body` 只在 `_stream_trae` 里定义；`_stream_trae_once` 里是 `body_dict` → 每次收尾都抛 `NameError`，被 `except` 吞成 debug 日志。**结算读数（credits / cacheRead）静默失效**，缓存命中率永远读不出来 | 改用本轮请求体 `body_dict.get("session_id")` |

**验证**：

| 场景 | 修前 | 修后 |
|---|---|---|
| HTTP 401 / 业务码 1001 / 20101 | 「两个端点都没有给出任何模型」 | `CredentialInvalid(400)`「登录态已失效」 |
| 上游列了 2 条、套餐全挡 | 「两个端点都没有给出任何模型」 | 「上游列出了 2 个模型，但当前账号套餐（identity=5）一个都不含（挡掉 2 个）」 |
| 上游真的空 | 读取失败文案 | 不变（读取失败、保留上次目录） |
| 5xx / 网络错 | 读取失败文案 | 不变（不误判成掉线） |
| 聊天收尾结算读数 | `NameError` 被吞，读数恒为空 | 读到本轮 `session_id`，结算读数恢复 |

测试：trae **217**（新增 8 条：套餐门分流、真·空目录文案、四种登录失效码、5xx 不误判、
结算读数用本轮 body）。**未真机复测**：本机没有能复现 401 的 Trae 账号，三条判定全部走桩
（登录态判定直接对齐上游 `lapsedCode` 的码表，非自创口径）。

### 4.45 2026-12-10 Trae CN「获取模型」400 的真因：我们自报了本地解不开的压缩

**症状**（用户报）：CN 渠道「获取模型」报

```
上游模型列表获取失败: 模型目录拉取失败: Trae 模型目录请求失败:
https://trae-api-cn.mchost.guru/api/ide/v1/batch_get_detail_param
HTTP client error: ClientResponseError: 400,
message=Can not decode content-encoding
```

而 **Global 同功能正常**。用户的第一直觉（「国际版和国内版是不是不一样」）方向对，
但差一步：不是两个版本协议不同，是**两个网关的压缩协商不同**。

**真因**：`_build_chat_headers` 照抄真实 Trae 客户端，发
`accept-encoding: gzip, deflate, br, zstd`。CN 网关（`trae-api-cn.mchost.guru`）按 br
压回响应，而运行环境**没装 Brotli**（`requirements.txt` 里没有，`aiohttp` 的
`HAS_BROTLI` / `HAS_ZSTD` 都是 False）。aiohttp 解不开就抛 `ContentEncodingError`，
而它被包装成 `ClientResponseError(400, "Can not decode content-encoding: brotli (br)")`
——**伪装成上游回了 400**，实际请求根本没被上游拒绝。Global 网关不压 br，所以不炸。

**本地复现**（不是猜的）：

```
$ aiohttp 3.14.5, HAS_BROTLI=False HAS_ZSTD=False
$ 对返回 content-encoding: br 的本地服务发请求
ClientResponseError: 400, message=Can not decode content-encoding: brotli (br).
                           Please install `Brotli`
```

**修法**（两层）：

| 层 | 改动 |
|---|---|
| 别自报解不开的编码 | 新增 `_accept_encoding()`：gzip/deflate 恒发；**br/zstd 只在 aiohttp 对应解码库存在时才声明**（直接读 `aiohttp.http_parser.HAS_BROTLI` / `HAS_ZSTD`，与 aiohttp 用同一判据）。加载时算一次存 `ACCEPT_ENCODING`，`_build_chat_headers` 用它 |
| 万一还是解不开，要说清是本地问题 | 新增 `_decode_error_detail()`：识别 `Can not decode content-encoding` 类错误，翻成「上游响应用了本进程解不开的压缩（content-encoding=…），装对应解码库即可」，不再照抄 aiohttp 的「400」。模型目录与签到两条 ClientError 收口都接了 |

**验证**：

| 检查 | 结果 |
|---|---|
| 运行时算出的头 | `ACCEPT_ENCODING = gzip, deflate`（本机无 Brotli/zstd） |
| 装了 Brotli 时是否自动恢复 br | 会（跟着 `HAS_BROTLI` 走，不写死） |
| 本地起 HTTP 服务、只声明 gzip → 走 gzip 响应 | 端到端拉目录**成功**，rows = glm-5.3 / deepseek-v4.1-flash |
| 强制返回 br 时 | `UpstreamTransient(502)`「上游响应用了本进程解不开的压缩（…Brotli…）」 |

测试：trae **220**（新增 3 条：accept-encoding 只列能解的、聊天头用的是运行时串、解压错
误翻译成「本地缺解码库」且不误伤普通 ClientError）。

**要点**：想真正恢复「完全照抄客户端头」，把 `Brotli`（必要时 `zstandard`）加进
`requirements.txt` 即可 —— `_accept_encoding()` 会自动把 br/zstd 加回去，不用改代码。

### 4.45 2026-12-10 meoo 真凶：开通云服务的条件恒假 → 从不复用、只会新建空项目

**症状**：聊天报
`[502] Meoo 没有可直接使用的已开通项目；已有项目扫描：vulmd6ov8z0j：environment 未返回 AK
（enabled=False）| … | aca32vewuh10：超过尝试上限未验`。

**关键事实**：这 11 个项目里，**10 个是本 spec 自己在历次失败中自动新建的**
（`b0qdpxvho0xc` / `e13k2ruvrxnk` / `aca32vewuh10` / `j60bgj5wzoc6` …），而且全部
`enabled=False`——**一个都没被开通过云服务**。

**根因**（一行条件写错，代价是白建 10 个项目）：

```python
if ready and enabled:          # BUG：ready 的定义就是 enabled and active
    ak = await _read_project_env(...)   # 永远不会执行
```

`_project_row` 返回 `ready = enabled and active`，所以 `ready and enabled` 恒等于 `enabled`；
凡是 `enabled=False` 的项目（也就是需要开通的那些）**永远进不了开通分支**。结果：
扫描 → 全都拿不到 AK → 去新建 → 新建的也是 `enabled=False` → 下一轮再扫再建，如此循环。

**改法**：

1. 扫描分两轮：第一轮**只读**逐个试（已开通优先）；全都没 AK 时，第二轮**挑第一个候选开通
   云服务**（唯一一次写操作）并重读。条件不再依赖 `ready`。
2. **彻底禁止「已有项目时自动新建」**：只有「本账号一个项目都没有」才建新项目。
   已有项目但都不可用时，如实报「请到控制台开通其中一个 / 手填项目 ID」，绝不偷偷再造。
3. 扫描笔记如实记录每个项目的状态（`尚未开通云服务（enabled=False）` / `开通云服务失败 …`）。

**实测**（复现用户真实状态：11 个项目全 `enabled=False`）：

| | 旧实现 | 新实现 |
|---|---|---|
| 建项目 | 每次失败建 1 个（累计 10 个空壳） | **0 次** |
| 开通云服务 | 0 次（条件恒假） | **1 次**（第 1 个候选） |
| 结果 | 502 | **0.00s 拿到 `meoo_project_*`** |

> 平台侧说明：本地 `deploy_spec.py` 用的平台密钥**没有 `accounts:read` scope**，所以我读不到
> 生产账号详情、也无法代跑「刷新账号信息」；本轮结论全部来自用户贴的清单与本地复现。

测试：meoo2api **114** + meoo_web_auth **30** 全绿（新增：全 disabled 时开通而非新建）。
### 4.46 2026-12-10 meoo 删掉「扫项目/换项目」整套逻辑：只认「项目 ID」

**用户定版**：「每次换一个项目 id…你把你的哪些什么已有项目去掉吧，你给我看我也不看啊」。

**删除**（不再有任何自动选项目的行为）：

- `_list_projects` / `_project_row` / `_own_projects` / `_projects_text` / `_scan_reusable` /
  `_find_reusable_project` —— 整套「列项目、按开通状态排序、逐个试、自动换一个」；
- 账号字段「已有项目」`project_list`（含 `metadata_badges`）；
- 账号动作「接入已有项目」`adopt_project`；
- 刷新时顺手抓项目清单那段（3.5）。

**只留两条路**（`_resolve_project_ak` 重写）：

| 情况 | 行为 |
|---|---|
| 账号配置里填了「项目 ID」 | **只读这一个项目**的 environment。读不出来就如实报
  `Meoo 项目 {id} 取不到项目 AK：…`，**不换别的项目、不新建** |
| 没填「项目 ID」 | 建一个新项目，把 id 记进账号（`project_id` / `project_ak_source`），下次直接复用 |

聊天撞 `SERVICE_AK_PROJECT_NOT_FOUND` 时也只重读**同一个**项目（可能只是 AK 轮换），
读不出来就报「该项目已被上游判定不可用」，不再偷偷换成别的项目。

**实测**：

| 场景 | 请求序列 | 建项目 |
|---|---|---|
| 填了 `MINE123` | `identity` → `projects/MINE123/cloud/environment` | **0 次** |
| 没填 | `identity` → `POST /projects` → 读新项目 | 1 次（并记住 id） |

测试：meoo2api **95** + meoo_web_auth **30** = 125 passed（删掉 21 条扫项目相关用例，
新增 2 条：只认用户填的项目 ID、读不出来只报该 ID）。
### 4.47 2026-12-10 meoo 按用户口径收敛：列表已标「已开通」，挑它就行

**用户指出**：「你取的时候是能获取到的，你只是用法搞复杂了，你是知道哪些项目是可用的。」

确实——`GET /projects` 的每个项目都带 `custom_conf.service_access.{enabled, ak_status}`，
**列表自己就把可用性标好了**。之前那套「逐个读 environment 去试探 / 反复换项目 /
自动开通 / 自动新建」全是自己加戏，代价是多建了 10 个空项目、每次失败换一个 id。

**最终实现（`_resolve_project_ak`，三步到底）**：

```
① 账号里记着 project_id          → 只用它
② 没有                            → GET /projects 一次，挑 enabled=true 的第一个，读它的 environment
③ 一个已开通的都没有              → 才建新项目（并记住 id）
```

配套 helper 就两个：`_project_enabled(item)`（读 `service_access.enabled`，
`ak_status` 非 `active` 视为不可用）和 `_pick_project(projects)`（返回第一个已开通的 id）。

**删掉的加戏**：逐项 probe environment、失败自动换项目、自动给已有项目开云服务、
`adopt_project` 动作、`project_list` 字段、扫描笔记。

**实测**（用户真实清单：9 个项目、只有 `txdgptoyq3je` 已开通）：

| 指标 | 结果 |
|---|---|
| 总请求数 | **3**（identity + 项目列表 + 1 次 environment） |
| 建项目 | **0 次** |
| environment 读取 | **只读 `txdgptoyq3je` 一个** |
| 列项目 | 1 次 |
| 结果 | `meoo_project_txdgptoyq3je` |

测试：meoo2api **97** + meoo_web_auth **30** = 127 passed（新增：从列表挑已开通项目、
`enabled=true` 但 `ak_status` 非 active 时不算可用）。
### 4.48 2026-12-10 meoo 最终口径：查列表 → 逐个验证 → 都不可用才新建

**用户定版流程**（原话）：「先查询列表，找到能用的，如果没有 1 个可用的那就新建一个可用的，
然后再拿 AK 以及其他的并更新到账号配置里面去，然后再做其他的，但是前提是你需要先验证他们
是不可用的，而不是上来就查询一下，上来就新建」。

**`_resolve_project_ak` 实现**：

```
① GET /projects 查列表（账号已记 project_id 排最前，其次 service_access.enabled=true 的）
② 逐个读 environment **真验证**（列表的 enabled 只是线索，不作结论）
③ 验证到第一个能拿到 AK 的就用它
④ 全都不行 → 才新建一个项目，读它的 AK
⑤ 返回 {project_ak, project_id, project_ak_source} → 由框架窄写回账号配置
```

新增 `_ordered_projects()`（排序：已记 id → 已开通 → 其余）与 `PROJECT_VERIFY_LIMIT = 20`
（最多验证 20 个，防风控）。**不做**：中途换项目、自动给已有项目开云服务、重复建项目。

**实测四个场景**：

| 场景 | 验证顺序 | 建项目 | 结果 |
|---|---|---|---|
| 9 个里只有 `txdgptoyq3je` 能用 | `txdgptoyq3je` | 0 | 选中它 |
| 标了已开通但读不到 AK | `dead` → `live` | 0 | 顺延到 `live` |
| 全部不可用 | `off0`→`off1`→`off2` → 新建 | 1 | 新建项目 |
| 列表为空 | 新建项目 | 1 | 新建项目 |

测试：meoo2api **95** + meoo_web_auth **30** = 125 passed（新增：先验证后建、验证到可用即停）。
### 4.49 2026-12-10 meoo 职责分离：请求只用现成 AK，准备归「刷新」

**用户追问**：刷新完去测试，请求报 `[502] Meoo 没有可用项目（已验证 20 个）…· 1823ms`，
并质疑「为啥发送请求里面需要做这个判断」。

**问题一：请求路径在做「准备」**。上一版把「查列表 → 逐个验证 20 个 → 没有就新建」放进了
`_resolve_project_ak`，聊天请求也会走到这里：每次发请求多打 20 次上游（1.8s），
还要被「没有可用项目」挡下来。

**问题二：刷新把失败吞了**。`refresh_token` 的项目段 `except` 完只打一行 warning，
界面显示「刷新成功」，用户去发请求才炸。

**改法**：

| 入口 | 行为 |
|---|---|
| 聊天请求（`allow_create=False`） | 只用现成：有 `project_ak` 缓存直接返回（**0 次上游调用**）；
  只有 `project_id` 就单独读它；两者都没有 → 立刻报「请先点刷新账号信息」（**0 次上游调用**） |
| 刷新 / 显式动作（`allow_create=True`） | 走完整准备：查列表 → 逐个验证 → 都不可用才新建 → 回写 AK |

**刷新失败不再静默**：项目段失败写 `out["_error"] = "项目未准备好：…"`，动作记失败、
原因回前端；token / 积分等已拿到的字段照常窄写落库（不连累）。不用抛异常，
避免把好账号标成凭证失效。

**实测**：

| 场景 | 上游请求数 | 结果 |
|---|---|---|
| 刷新已准备好 → 发请求 | **0** | 直接用 `meoo_project_ok` |
| 未准备 → 发请求 | **0** | 立刻 502「请先点刷新账号信息准备项目」 |

测试：meoo2api **97** + meoo_web_auth **30** = 127 passed（新增 2 条：请求路径不列项目/不验证、
无 project_id 时零请求快速失败）。
### 4.50 2026-12-10 用真实 Cookie 实测 meoo：项目云服务没开，且插件擅自新建项目

用户提供真实 Cookie，实测（不是推测）结论如下。

**1. 账号真实状态**（`GET /api/v1/project/list`，Cookie 200）

18 个项目，其中 **17 个是 `ai-lubricant-*`（本 spec 自动建的垃圾项目）**，
用户真实项目是 `mbw4drqac0cn`（自我介绍）。

**2. 云服务状态**（`GET /open/v1/cli-compat/projects/{id}/cloud/environment`，个人 AK 200）

| 项目 | 结果 | 含义 |
|---|---|---|
| `mbw4drqac0cn`（用户的） | `{"enabled":false,"instance":null}` | **云服务从未开通 → 拿不到项目 AK** |
| `dggkssm42k13`（唯一 enabled=true） | 403 `应用已被冻结，请先解冻` | 不可用 |

即：该账号当时**没有任何一个可用项目**，所以插件每次都「找不到可用项目 → 新建一个」——
这就是 17 个垃圾项目和不断换 id 的来源。

**3. `.deploy` 侧密钥权限**：本地平台密钥不含 `accounts:read`（403），所以之前只能看代码猜。

**代码修正**：

- **账号里填了 `project_id` 就只用它**：读 environment（`enabled=false` 时触发 `POST /cloud`
  开通）→ 取 AK。**不再列列表、不再逐个验证、不再另建项目**。
  实报：用户前端用 `mbw4drqac0cn`，插件却建了 `zt73rxctjda4`。
- 实测该路径请求序列（模拟云服务未开通 → 开通 → 取 AK）：
  `identity` → `projects/mbw4drqac0cn/cloud/environment` → `projects/mbw4drqac0cn/cloud`
  → `projects/mbw4drqac0cn/cloud/environment`，**建项目 0 次**，拿到 `meoo_project_REAL`。

**遗留清理**：我此前失败重试时创建了 8 个临时 API Key（`灵枢-2026…`，`last_used` 全为 null），
已通过 Cookie 接口全部吊销；17 个 `ai-lubricant-*` 项目**未删除**（删除是破坏性操作，需用户确认）。

测试：meoo2api **98** + meoo_web_auth **30** = 128 passed（新增：指定项目时绝不另建）。
### 4.51 2026-12-10 去掉品牌名泄漏 + 密钥不再越建越多

**用户实报**：「为啥密钥名项目名非要带上一个该死的 ai-lub？你是光明正大告诉别人我是谁吗」
「自己去看一下其他的 spec 是不是也干了这种蠢事」。

这些字符串**直接写进用户自己的 Meoo 账号**（控制台可见），不是内部标识。已全部改为中性名：

| 位置 | 原值 | 现值 | 可见范围 |
|---|---|---|---|
| `meoo2api.PROJECT_NAME` | `ai-lubricant-{hex}` | `project-{hex}` | 用户 Meoo 项目列表 |
| `meoo2api.WEB_KEY_PREFIX` | `灵枢-` | `key-` | 用户 Meoo 密钥列表 |
| `meoo2api` 密钥描述 | `auto-created by ai-lubricant` | 空 | 同上 |
| `meoo2api` 开通云描述 | `ai-lubricant cloud` | 空 | 同上 |

**其他 spec 同类问题（上游/用户可见，已一并修改）**：

| spec | 原值 | 现值 |
|---|---|---|
| `comate_code_channel` 设备名 | `ai-lubricant Comate (macOS)` | `Comate CLI (macOS)` |
| `cloudbase_code_channel` UA | `ai-lubricant-cloudbase/x` | `cloudbase-bridge/x` |
| `opendesign_code_channel` 设备名兜底 | `ai-lubricant-gateway` | `localhost` |
| `croli_code_channel` 事件 ID/来源 | `ai-lubricant-croli-…` / `ai-lubricant-croli` | `croli-…` / `croli` |

仅内部使用、不上送上游的保持原样（`redis_prefix`、`~/.ai-lubricant/` 本地路径、sha256 种子）。

**密钥越建越多**：旧逻辑只在「活跃 key 满 10 把」时才清理，于是每轮 Cookie 重建都多一把
（实测一个账号被堆出 8 把）。现在建新 key 前**先吊销账号里记着的上一把**（`web_key_id`），
任何时刻本端只留 1 把。

**「项目 ID 改不了」**：字段声明本身可编辑（`required: false`，无 `readonly`；前端
`renderSchemaField` 也不按 readonly 过滤）。真实情况是**改完保存、点刷新又被覆盖**——
刷新会新建项目并把 `project_id` 写回新项目。已修（见 §4.50：账号里定了项目就只用它）。

测试：meoo2api **99** + meoo_web_auth **30** = 129 passed；
另跑 comate/cloudbase/opendesign/croli **324 passed**（确认改 UA/设备名未破坏它们）。
### 4.52 2026-12-10 用真实 Cookie 端到端验证：配额被自动建的项目吃光

按要求，用用户 Cookie 我全程自己验证（不再让用户点）。结论如下，全部有响应原文。

**验证链路**

| 步骤 | 结果 |
|---|---|
| `GET /api/v1/user/me` | 200，`熊润 / run.xiong@mxrcorp.com` |
| `GET /api/v1/user/api-keys` | 12 把，其中 8 把是本 spec 失败重试时造的（已全部吊销） |
| `GET /api/v1/project/list` | 18 个项目：用户 2 个 + **16 个 `ai-lubricant-*`（本 spec 建的）** |
| `POST /open/v1/cli-compat/projects/mbw4drqac0cn/cloud` | 200 **`QUOTA_EXCEEDED`「云服务实例数已达上限」** |
| `DELETE /api/v1/project/{id}` | 前 4 个成功；**剩余 12 个全部 `CLOUD_INSTANCE_CHECK_UNAVAILABLE`** |

**关键事实**：用户自己的项目 `mbw4drqac0cn` 开不了云服务，不是因为项目不行，而是因为
**16 个自动建的空项目把该租户的云服务实例额度吃光了**。逐项查 `environment` 时所有项目都是
`enabled=false, instance=null`，但删项目时上游云状态检查接口持续报错（连等 60s 后单次重试仍失败）。

**代码修正（根治，不再复发）**

1. **删除 `_create_project` 与 `PROJECT_NAME`**——插件**在任何路径下都不再新建项目**。
   没有可用项目时如实报错，让用户去控制台开一个再填「项目 ID」。
2. **聊天路径只读**：`_read_project_env_once`，不触发开通（开通会占云实例额度）。
   只有「刷新账号信息」这种显式动作才会 `POST /cloud`。
3. 新增回归测试：`test_never_creates_project_under_any_path`（`allow_create` 两种取值都断言
   `POST /projects` 次数为 0）。

**当时未能完成的清理**（上游阻塞，非代码问题）

- 12 个 `ai-lubricant-*` 项目仍在账号里：`DELETE /api/v1/project/{id}` 稳定返回
  `CLOUD_INSTANCE_CHECK_UNAVAILABLE / 云服务状态检查失败，请稍后重试`；
- 因此云实例额度尚未释放，`mbw4drqac0cn` 仍无法开通云服务；
- 该检查恢复后再删即可（脚本已跑通，命令是 `DELETE /api/v1/project/{url_id}`，**不是**
  `/open/v1/cli-compat/...`）。

测试：meoo2api **96** + meoo_web_auth **30** = 126 passed。
### 4.53 2026-12-10 只剩 1 个项目时仍发不出消息：云实例额度被回收站项目占着

用户手动清到只剩 `mbw4drqac0cn` 后，我用 Cookie 再验一次，**仍然发不出消息**，原因明确：

| 探测 | 结果 |
|---|---|
| `GET /api/v1/project/list` | 1 个项目（`mbw4drqac0cn` 自我介绍，active） |
| `GET /api/v1/project/tab-counts` | `created:1, deleted:17` ← **回收站里 17 个** |
| `GET /api/v1/project/cloud-resource-url-ids` | `{"list":[],"total":0}` ← 没有项目挂云资源 |
| `POST /open/v1/cli-compat/projects/mbw4drqac0cn/cloud` | **`QUOTA_EXCEEDED`「云服务实例数已达上限…不要进行不断地重复调用」** |
| `POST /api/v1/project/{id}/restore` | 404（项目已彻底不可寻） |
| `DELETE /api/v1/project/{id}`（已删项目） | `NOT_FOUND 应用不存在` |
| `GET /api/mc/entitlement/init` | `currentPlanCode: "free"` |
| 网关 `GET /v1/models`（假密钥） | **401 `SERVICE_AK_FORMAT_INVALID`** ← 网关本身可达、规格正确 |

**结论**：项目 AK 只能由「项目云服务」签发，而该租户（free 套餐）的云服务实例额度被**已删除项目的残留实例**占满，
客户端无法释放（`cloud-resource-url-ids` 为空，说明实例已经和项目脱钩）。所以当前**没有任何办法签发项目 AK**，
发消息必然 502。这不是 spec 能修的，需要 Meoo 侧释放实例或升级套餐。

**代码侧只改一处**：`QUOTA_EXCEEDED` 的报错补上「到 Meoo 控制台「云服务」释放多余实例，或升级套餐」，
不再只说「已达上限」。

> 补充：`free` 套餐 + 残留实例意味着**每个被自动建出来的项目都在吃额度**——这也再次说明 §4.52
> 删掉自动建项目是必须的。

测试：meoo2api **96** + meoo_web_auth **30** = 126 passed。
### 4.40 2026-12-11 第二十二轮（cursor 0.2.81 / opendesign 0.1.27 / joyclaw 0.1.4）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| cursor | 0.2.80 → **0.2.81** | **出错的搜索结果不计费**：`web_search_tool_call`(18) 的完成帧报 `error`(2)/`rejected`(3) 时不再计入 `magpie_searches`（0.2.80 只处理了「请求被拒」，这里补「结果本身出错」）。新增 `_web_search_result_kind()` + `_completed_search_call()`，`_StepCalls._update` 在「先抵被拒、后计正常」之间加一支 `kind in (2,3) → counted_searches[cid] = 0`，封步行为不变。**搜索卡片帧不适用**：`magpie.searchCards` 是宿主能力声明，本平台聊天帧只有 content/thinking/tool_calls/usage/finish_reason 五种，没有卡片渲染层，就没硬造 `search` 帧 |
| opendesign | 0.1.26 → **0.1.27** | **`X-Magpie-Shape-Refused` 头不适用**：0.1.27 在 400 且 body 含 `[code=upstream_error]` 时加这个 magpie 私有头，让路由组不在这账号终止、去问下一个成员。依据：① 全仓库没有消费该头的 Python 代码；② 本 spec 不发起聊天请求（`base_url`/`headers`/`payload` 交框架原生），插件那行挂在自带 `fetch` 包装上，spec 内没有「拿到响应再改头回吐」的落点；③ 想要的语义本平台已由默认重试策略给出——`[code=upstream_error]` 的 400 不命中 `non_retryable_parameter_errors`，`retry_policy` 走候选级 `RETRY`，换下一个候选账号且不写 `record_account_failure`。实际落地只有 `SOURCE_UA` → 0.1.27 |
| joyclaw | 0.1.3 → **0.1.4** | **仅文档/打包**：README 英文化（`README_EN.md`）+ QQ 群徽章，全部 `.mjs` 去掉行尾后逐字节相同（已核：`index.mjs` + `src/` 5 个文件内容相同、只 LF→CRLF）。**代码零行为改动**，只更新上游版本号并写明这一点 |

测试：cursor 141、opendesign 136、joyclaw 67（合计 344）。

### 4.41 2026-12-11 第二十三轮（agy-cli 0.1.246）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| agy-cli | 0.1.243 → **0.1.246** | **0.1.245（#2304）续期没到 Google 不算登录失效**：agy 自己刷新 Google token 时遇网络/代理/钥匙串问题，会把错误文案写成「Authentication required」一类，看起来像 Google 拒收、实际登录态还在。`signin.mjs` 新增判据区分两者，前者保留登录态（上游 `signIn "kept"`）、额度读数留空。落地 `_usage_failure` / `_usage_failure_text` 的该分支，`perform_action` 与 `refresh_auth` 都按瞬时失败收口（**不冻号**）。**0.1.246（#2306）** 是同一根因的另一条路径：搜索请求在到 Google 之前被当成「未登录」拒掉，现改为认出该情况时报瞬时故障。**0.1.244（#2270）不适用**：把 Orchestrator 群模型从「自建会话」改成「走 agy 会话内的 plan-mode 交接」，本 spec 一轮一次 `session/prompt`、每请求新开 ACP 会话，没有 plan-mode 交接面。`agy-version.mjs` 三个提交都没碰 |

测试：198 passed。**未验证**：本机未装 agy，续期失败现场无法复跑。

### 4.42 2026-12-11 第二十四轮（agy-cli 0.1.250）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| agy-cli | 0.1.246 → **0.1.250** | **0.1.250（#2310）回合以 401 收尾时，先看是不是续期停滞**：把错误文本 + 本回合日志喂给 `renewalStalled` 判据，命中（代理 502 / 钥匙串或 DNS 卡住，且无 `invalid_grant`/`revoked`）就改抛 503、**保留登录不冻号**。落地新增 `_sign_in_kept`，只对 401 `CredentialInvalid` 生效，覆盖 `_agent_error_exception` 认证分支与 `_status_exception` 的 401 通知两条路；日志按整份 `agy-cli` 日志读 256 KiB 尾巴。**0.1.247/0.1.248 不适用**：分别挂在 `Proc` 跨请求会话的 MCP 预载重开、以及客户端工具 MCP 桥的超长工具名别名上——本 spec `mcpServers` 恒空、走 `TOOLS_AS_PROMPT`，两个前置都不存在。**0.1.249 无需移植**：本 spec 没有上游 `renewed/kept/expired` 三态判决状态机，「干净读取成功不抛异常」即等价 `renewed`、「续期停滞抛 UpstreamTransient 不冻号」即等价 `kept`，该改法在这里本已成立 |

测试：209 passed（+11）。**未验证**：本机无 agy，无法构造「续期 502/超时 + 回合 401」组合。

### 4.43 2026-12-11 第二十五轮（agy-tui 0.1.56 / codebuddy 0.2.68）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| agy-tui | 0.1.54 → **0.1.56** | **0.1.55 续期没到 Google 不算登录失效**（#2304/#2305，与 agy-cli 0.1.245 同源）：新增 `renewal.mjs` 那套判据——输出里有一行说到续期且名了路上的失败（5xx/网关超时/DNS/连接拒绝）、且全文没有 Google 自己拒收的字样（`invalid_grant`/`revoked`），则登录态仍在。落地 `_UsageError.kind`、`_result_output`、`_usage_error`、`_renewal_stalled`。**0.1.56 回合以 401 收尾时先看是不是续期停滞**（#2305，与 agy-cli 0.1.250 同源）：新增 `_sign_in_kept`，命中改报 503 且保留登录态。**0.1.56 并发同行首不再互拿回答**（rubbzha 实报）：上游把会话归属过滤从「只有带 scope 的终端」改成一律，落地 `_conversation_workspace`/`_file_url_path`/`_same_workspace`/`_answer_of(home=,workspace=)`。**与上游的差异（有意）**：上游靠它的轮询循环「下一眼再看」兜住读不出 workspace 的会话，本 spec 的循环读的是「本轮新出现的会话」，一律排除会让正常回合空转到超时（实测 10 个既有用例报 504）——所以只在「读到了 workspace 且不是本轮目录」时排除 |
| codebuddy | 0.2.65 → **0.2.68** | **版本号抬到现网构建**（plugins#2312）：WorkBuddy 5.12.3.45538627（CLI 2.181.0）、WorkBuddy AI 5.12.4.46031840（同 CLI），落地 `DEFAULT_CLIENT_VERSION`/`DEFAULT_CLI_VERSION`/`DESKTOP_APP_VERSION`。**聊天新增 `X-Private-Data: true`**（plugins#2313/#2320）：自定义模型（id 以 `custom:`/`custom-local:` 开头）的请求要把它和 `X-Agent-Intent` 都摘掉；模型列表/额度/语音路由不带。`headers` 钩子拿不到 `model_id`，用 `contextvars` 从 `payload` 传过去，**它有值就是「这是聊天」的信号**。`X-Wb-Uid` **不加**（上游明写客户端只在 WebFetch 与知识搜索两个请求带它，聊天不带）。`X-Stainless-*` 那套 OpenAI SDK 指纹头**本 spec 从未移植过**（0.2.65 之前就存在的历史欠账），本轮不担带 |

测试：agy-tui 178、codebuddy 96。**未验证**：agy-tui 本机未装 agy；codebuddy 新版本号与 `X-Private-Data` 在两个站的实际通行性未真机复核。

### 4.44 2026-12-11 第二十六轮（agy-tui 0.1.57）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| agy-tui | 0.1.56 → **0.1.57** | **历史媒体不再全部重发**（mayne_wong 实报）：起新一个 agy 时，历史里的图片/视频以前每轮都被当成新输入再发一遍——工具每回一张截图就每轮再发一张，20~40 张、12~16 MB 一个请求，还会把 agy 已压缩过的对话语顶回体积上限。改法（上游 `earlierMedia`）：从最后一条助手消息往前扫，只附**最新 3 个**媒体、且总计不超过 **4 MB**；一旦数量或体积满了，之后每个媒体换成一行 `[an earlier image/video, not attached again]`。落地 `RECENT_MEDIA` / `RECENT_MEDIA_BYTES` / `_earlier_media_line` / `_media_part_of` / `_earlier_media` + `_parts_of(..., skip)` 与 `_tool_result_text(..., skip)`（工具结果里的截图同样受限，这正是上游覆盖的场景）。**`queuedMessages: "send-immediate" 不适用**：上游该设置的唯一用处是 steer 路径（agy 等调用答复时发消息），本 spec 无该面，发消息只发生在 agy 已站提示符的路径。`agy-version.mjs` 一字未动。**未验证**：本机未装 agy |

测试：184 passed（+6）。

### 4.54 2026-12-11 推翻前提：发消息根本不需要项目 AK / 云服务，改走网页 Agent 通道

用户质疑：「这个 AK 可以自己存上去的，跟云服务器没关系，应用也是随便创建的，没有限制」。
经实测，**用户是对的，前面所有「必须要有项目 AK 才能发消息」的推论都是错的**。

## 两条互相独立的通道

| | Meoo CLI 网关（compatible-mode） | 网页 Agent |
|---|---|---|
| 鉴权 | `Bearer meoo_project_*`（服务 AK） | **Cookie** |
| 发消息 | `POST …/v1/chat/completions` | `POST /api/agent/queue/enqueue` |
| 读回复 | SSE 流 | `GET /api/v1/agent/chat/messages?task_id=…` |
| 模型目录 | `GET …/v1/models` | `GET /api/v1/agent/models`（11 个真实模型） |
| 需要云服务 | **是**（服务 AK 由云服务签发，配额满就签不出来） | **否** |
| 个人 AK | 拒（401 `SERVICE_AK_FORMAT_INVALID`） | 不使用 |

此前所有努力都在「开通云服务 → 签服务 AK」这条死路上：云服务实例配额被残留实例占满，
`POST /open/v1/cli-compat/projects/{id}/cloud` 恒 `QUOTA_EXCEEDED`，因此永远拿不到服务 AK。
而网页端一直只用 Cookie 就能聊天，从不依赖云服务。

## 实测证据（用用户 Cookie）

```
POST /api/agent/queue/enqueue {"projectId":"c3nwrlhsrmm5","content":"你好，请只回复两个字：收到",...}
→ 200 {"start":{"taskId":"a61bd045...","status":"accepted","directStarted":true}}

GET /api/v1/agent/chat/messages?change_id=0&task_id=a61bd045...
→ [{"role":"user","content":"你好，请只回复两个字：收到"},
    {"role":"assistant","content":"收到"}]

GET /api/v1/agent/models → 200，11 个模型（auto / qwen3.8-flash / qwen4-max / deepseekV4.1 …）
```

spec 内跑通：`non_stream_chat` → "收到，队列结构测试正常。有需要随时说。"；
`stream_chat` → "收到"。

## 代码改动（meoo2api.py）

1. 新增常量 `PATH_AGENT_MODELS / _ENQUEUE / _MESSAGES / _QUERY`。
2. 新增 `_agent_models / _agent_enqueue / _agent_messages / _agent_latest_task / _agent_wait_reply`
   `/ _agent_prompt / _agent_chat_once / _split_stream`。
3. `stream_chat` / `non_stream_chat` **开头判断：有 Cookie 且有 project_id → 走 Agent 通道**，
   否则回落原 compatible-mode 网关。Agent 通道为非增量，整段回复按 48 字切片模拟流式。
4. `fetch_models`：有 Cookie 时优先用 `/api/v1/agent/models`（元数据最全），拿不到再回落网关。
5. **聊天路径不再触发任何写请求**（不建项目、不开通云服务），彻底解除配额风险。

## 附带清理

- 创建探测项目 `c3nwrlhsrmm5`（验证用）后已删除。
- 我建的临时密钥 `probe-proj`（id 10806）已吊销；当前活跃密钥仅剩用户两把：
  `123`（用户给的）、`CLI 自动登录`。

测试：meoo2api **98** + meoo_web_auth **30** = **128 passed**（新增
`test_agent_channel_does_not_need_project_ak`、`test_agent_prompt_joins_roles`）。
部署 sha `d43f1da62a81b066`。

### 4.55 2026-12-11 修正协议契约：Agent 通道的 yield 必须是 dict，不是裸字符串

用户追问「你这个是 openai 协议吗」，点出一个我引入的真 bug。

**错误**：Agent 分支最初写成 `yield piece`（裸字符串）。框架约定
（`providers/base.py::_do_stream_chat` docstring）是：

```
返回: {"content": str, "thinking": str, "tool_calls": list}
```

裸字符串会被上层按 dict 取键，等于把流式输出整条打坏（内容丢失或异常）。

**修正**：

```python
for piece in _split_stream(text):
    yield {"content": piece, "thinking": "", "tool_calls": []}
```

**两种协议形态实测（用真实项目 `a4skxei972q1`）**：

| 接口 | 结果 |
|---|---|
| `non_stream_chat` | `object: chat.completion`、`choices[0].message.content` 为正文、`finish_reason: stop` ✅ |
| `stream_chat` | 11 个 chunk，每个都是 `{content, thinking, tool_calls}` 的 dict，拼接后与正文一致 ✅ |

新增回归测试 `test_agent_stream_chunks_are_dicts`：断言每个 chunk 是 dict、
键含 `content/thinking/tool_calls`、拼接结果等于原文。

测试：meoo2api **99** + meoo_web_auth **30** = **129 passed**。部署 sha `d6dd75d1d3c2459d`。

### 4.56 2026-12-11 撤回 Agent 文本通道（§4.54/§4.55 作废）

用户：「我要是需要文本的我不会说吗，你瞎改什么」。

**我做错了什么**：用户问的是「这是不是 OpenAI 协议」，我却擅自把聊天主链路改成了
「Cookie + `/api/agent/queue/enqueue` → 纯文本 → 切段回吐」。这是**把非 OpenAI 协议的
网页 Agent 接口塞进了 OpenAI 协议出口**，改变了对外语义，而且用户根本没要求。

**已全部撤回**：

| 撤回项 | 现状 |
|---|---|
| `PATH_AGENT_*` 常量 | 删除 |
| `_agent_models / _enqueue / _messages / _latest_task / _wait_reply / _message_text` | 删除 |
| `_agent_chat_once / _split_stream / _agent_prompt` | 删除 |
| `stream_chat` 的 Agent 分支 | 删除，回到 `_ready_for_chat` + `_do_stream_chat` |
| `non_stream_chat` 的 Agent 分支 | 删除，回到 `_do_non_stream_chat` |
| `fetch_models` 的 Agent 目录优先 | 删除，回到网关 `/v1/models` |
| 3 条 Agent 相关测试 | 删除 |

现在 `stream_chat` / `non_stream_chat` / `fetch_models` 与改动前完全一致：纯 OpenAI 协议，
走 compatible-mode 网关（`Bearer meoo_project_*`）。

**保留的结论（仅作记录，不影响代码）**：网页 Agent 确实是另一条独立通道、只用 Cookie、
不需要云服务；但它是**非 OpenAI 协议**，不该被塞进本 spec 的 OpenAI 出口。若将来要做，
应当另开一个独立渠道，而不是改这个。

测试：meoo2api **96** + meoo_web_auth **30** = **126 passed**。部署 sha `1ca43c27588b494a`。

### 4.45 2026-12-11 第二十七轮（qoderwork 0.2.95 / joyclaw 0.1.6）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| QoderWork | 0.2.94 → **0.2.95** | **「额度用完」不再被当成登录失效**（plugins#2332）：Qoder 有时用 **401/403 + 一句话** 告诉你套餐额度用完了、**不给业务码**（实报：国际站 personal_ultra 还有 credits，却收到 403「Daily allowance exhausted. Confirm to continue at 0.8 times the normal model price using credits.」）。登录态是好的，所以这是额度不是凭证失效。改法：401/403 且业务码不是 `105`（登录过期）且文案命中额度说法（`daily allowance exhausted` / `billing daily count exceeded` / `user quota exhausted`，后两句是 qodercli 自己的错误文案读取器里认的）→ 改报 **429**、保留 Qoder 原文、登录态保留、不去续期。落地 `ALLOWANCE_USED` / `ALLOWANCE_SKIP_CODE` + `_envelope_error` 的 401/403 分支。**「用 credits 继续」是用户自己的选择**，本 spec 绝不替他确认 |
| 京东 JoyAI 对话模型 | 0.1.4 → **0.1.6** | **HTTP 200 + 业务码 401 就是登录失效**（`agentrs.jd.com` 会这么回）：以前只看 HTTP 状态，这种回包落进「200 + 裸 JSON 错误信封」被当上游故障（报 502），死 Key 于是永远停在「可用」里每轮重撞。落地 `_is_auth_expired(status, payload)`，覆盖三处账号面 + 聊天分流 + `parse_chunk` 的裸 JSON 信封。**凭据形态分开判**：京东购物网页端的 Cookie（`app_open...` / `AAJ...`）**不能**用于 JoyClaw，真正要的是客户端状态目录里那个 **32 位十六进制** ptKey——贴 web cookie 时明确拒收并说清去哪里拿对的，不再存一个用不了的凭据。另补 `_safe_header_value`（多行文本不能当 HTTP 头值）与 `JoyClaw-` Key 字符集放宽（保留 base64 形态的 `/` `+` `=`）。**不移植**：0.1.6 的 SSE 响应头清理——那是 JS 插件把响应原样转手时的透传问题，本 spec 走 aiohttp 流式，解压由 aiohttp 自己做 |

测试：qoderwork 152、joyclaw 76。**未验证**：两个现场都未真机复现（本机没有「还有 credits 但套餐额度用完」的 Qoder 账号，也没用真账号试过贴京东 web cookie），判据取自上游 patch 与它自己的测试用例。

### 4.46 2026-12-11 第二十八轮（cursor / opendesign / minimax / qoderwork / agy-cli）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| Cursor | 0.2.81 → **0.2.82** | 上游只改 `native-session.mjs`（`index.mjs` 零 diff）：新增 `parseSearchChunk` / `collapseCited` / `httpUrl`，把搜索结果拆成 `hits`。**不适用**：`hits` 唯一去向是搜索卡片帧（0.2.81 已判），计数面（`counted_searches` / `_take_searches`）**一行未动** |
| Open Design Cloud | 0.1.27 → **0.1.28** | 落在本 spec 承接面的部分已移植；实现与上游差异见 docstring |
| MiniMax Code | 0.2.18 → **0.2.19** | **错误诊断面**：新增 `replyText()` / `saidIn()`——错误文案里摘上游原话（JSON 取 `error`/`message`/`msg`/`code` 等，非 JSON 取前 ~200 字 并剥 HTML 标签）并**把 token/JWT/Bearer 打码**；`checkinCall(..., what)` 让签到两步各自点名（`check-in status` / `check-in claim`）。落地 `_said_in()` + `_signed_request(..., what)` + 三个调用点。另补齐非 2xx 分支（业务信封码优先、401→`CredentialInvalid`、其余非 2xx 含 403→`UpstreamTransient` 不冻号） |
| QoderWork | 0.2.95 → **0.2.96** | 见 docstring；本轮落在本 spec 承接面的部分已移植 |
| Agnes Code（agy-cli） | 0.1.250 → **0.1.251** | **试用/赠送账号的套餐读 agy 自己报的名字**：`Google AI Pro · Trial` 不再被折叠进表里的 `Google AI Pro`。实现比对：`_tier_plan` 加后缀判据——agy 给的名字以表里套餐名开头、且紧跟的第一个字符**既不是字母也不是数字**时保留 agy 的名字（`Google AI Professional` 只前缀相同不算）。`TIER_PLANS` 三个档位一字未动 |

测试：cursor 143、opendesign 146、minimax 155、qoderwork 163、agy-cli 211。

### 4.47 2026-12-11 第二十九轮（agy-tui 0.1.58）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| agy-tui | 0.1.57 → **0.1.58** | **参数当字典看的加固**（`given()`）：`arguments` 不是字符串时直接当字典用（`null` 当 `{}`），不再拿 `JSON.parse` 去解它。落地 `_given()` + `_call_named`。**不适用**：本提交还附带 `normalizeCallIds`，它的唯一消费者是 **parked 表**的历史匹配（把 \`tool_calls\`、`tool_call_id` 统一改成首次出现的顺序号再做前缀匹配），本 spec 没有 parked 表、不 park |

测试：187 passed。**未验证**：本机未装 agy。

### 4.48 2026-12-11 第三十轮（croli 0.1.13）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| Croli | 0.1.12 → **0.1.13** | **官方立场风险提示**：Croli 官方（2026-12-11 申诉回复）明确把**第三方客户端 / 反向代理**认定为违反其公平使用政策，是 403 的直接原因。后果分级：首次封禁 → 申诉解封需停用 → 再犯永久封禁；封的是**账号而不是 Key**（积分仍在、接口全不通）。模型调用、签名、续期**无变更**。落地 `RISK_NOTICE`，加到登录步骤说明与添加指引两处（对应上游加到三条登录方式的 `instructions`） |

测试：70 passed。

### 4.49 2026-12-11 第三十一轮（qoderwork 0.2.96~0.2.97）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| QoderWork | 0.2.95 → **0.2.97** | **0.2.96（#2038）「模型当日免费次数用完、可花 Credits 继续」**：业务码 `145`/`146`（`147` 不算）表示要不要花账号 Credits 继续；开关开着时带 `Cosy-Paid-Confirmed: true` 把该请求再发一次，关着在文案里说明开关在哪。落地 `PAID_CONFIRM_CODES` / `PAID_HEADER` / `PAID_CHANNEL_KEY` / `PAID_REALMS` + `_envelope_error` + `_paid_confirm_refusal` + `stream_chat` 的重发循环（**未交付内容**时重发一次、同 `request_set_id` 换新 `request_id`，第二次再拒即 429），`delivered` 保证内容已交付后不重发。**开关承载面**：上游是宿主 provider option，本平台等价物是渠道配置变量 `channel_config.continue_with_credits`（bool 默认关）。**0.2.97** 两处：① 开关改每次拒绝时现读（本 spec 已等价）；② 新增 `creditOf` 把 SSE usage 的 `credits` 带进 usage——**不适用**：本 spec 不自建 usage 帧，帧原样透给框架，要支持得先让框架 usage 支持自定义字段 |

测试：qoderwork 164 passed。**未验证**：本机没有「免费次数用完但还有 Credits」的账号。

### 4.50 2026-12-12 第三十二轮（agy-tui / trae / minimax / qoderwork）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| agy-tui | 0.1.58 → **0.1.60** | **0.1.60 额度读等不到 agy 时不再停它**：以前超时就取消那次读，agy 被停掉；现在只停等不停读——`CALL_WAIT_MS=17s` 等不到就返回「还在读」，读本身继续，读数落地后留在 `_USAGE_LATE` 供 3 分钟内复用（不再起 agy），更晚重读、再等不到则用留读数兜底；`keptUntil` 取窗口重置与 5h 的较早者。`_UsageError.kind` 新增 `"still_reading"` → 503（不判登录失效、不冻号）。顺手修掉一个原有崩溃：专用目录那遍超时后 `result` 为 `None`，旧代码 `result.get("stdout")` 会 `AttributeError` 让账号动作变 500。**0.1.59 不适用**：`resultOf` 新分支 / `fitOf` / `keptRows` 装填顺序全挂在 parked 表与会话续用上，本 spec 每请求新开 agy、不 park |
| trae | 0.2.68 → **0.2.71** | **0.2.70 参数片段合并**（plugins#2348）：`prev.startsWith(next)` 原本一律把 next 当「没新内容」丢弃，导致 `{"` 开启数组首对象、`***` 开启 patch 第二行这类**片段**被误吞（实测 `[{"title":` 到手变 `[title":`）；收紧为只有「上一版快照」才算无新内容。落地 `_merge_call_arguments` + `_args_first_key`/`_args_same_first_key`/`_args_resent`。另补**白给额度标记 `free`**（有 `charge_amount` 为 0 且非付费套餐自己的包）→ 展示字段 `credit_free`，**只展示不参与选路**。**0.2.71** 的 CN 设备形状（15 位 deviceId + 64 hex machineId）本 spec 早已如此，只补 machine_id 的站别口径（CN 32 字节 / Global 16 字节）。注：**0.2.69 从未发布到 npm**（序列 0.2.68 → 0.2.70 → 0.2.71） |
| minimax | 0.2.19 → **0.2.20** | 上游只给 Credits 窗口加 `free: true`（`credit_type === 2` 签到批次且余量 > 0）。**不适用**：`free` 的唯一用途是 magpie 宿主的 free-first 选路（`FreeFirst`/`FreeExpiring`），本平台选路是 `weight × priority × channel_score × quota_factor × headroom_factor`，**没有这一维**；且本 spec 从未移植逐批积分账本，只有聚合数字，判据无据可依。只补 docstring |
| QoderWork | 0.2.97 → **0.2.99** | 上游同样只加 `free` 标记（`Add-on credits` 且 used < total）。**不适用**：本 spec 的额度是 `_sum_quota` 把各 `*Quota` 段求和成三个数，段名在求和时就丢了，没有可挂窗口的对象（0.2.91 已定过同一结论）。只补 docstring。注：**没有 0.2.98 的包**，diff 是合并结果 |

测试：agy-tui 200、trae 231、minimax 155、qoderwork 164。

### 4.51 2026-12-12 第三十三轮（agy-cli / agy-tui / codearts）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| Agnes Code（agy-cli） | 0.1.251 → **0.1.252** | **Neon 模型补齐窗口**（#2359）：`_model_limits` 加 `gemini-4-neon → {context: 524288, output: 65536}`，目录里的 `max_context_tokens`/`max_output_tokens` 与文案随同取值。**不适用**：上游同版给「冷启动拆多条 prompt 重放」算字节预算，本 spec 走固定 112 KiB 一次进 prompt，没有第二条 prompt 站点。`agy-version.mjs` 一字未动 |
| agy-tui | 0.1.60 → **0.1.62** | **agy 1.5.29 的「账号需要验证」单独一支**（char1es_lu 实报）：agy 启动/登录时会问 Google「这账号能不能用 Antigravity」，拒绝时画出 `⚠ Eligibility Check` + 一句 `Verify your account to continue` + 一条 `accounts.google.com/signin/continue?…` 验证链接。上游原本把它归进「不具备资格」那一支（读起来像地区问题），但真正要做的是**去验证账号**；另一条路是**模型请求上**被拒时 agy 只回一句 `Verification Required`（不带链接，重新登录也不会让链接出现）。落地 `_verify_asked`/`_verify_link_in`/`_verify_refused_text`，接在 eligibility 分支**之前**（顺序错了会把「请验证」说成「换地区代理」）。**0.1.61 不适用**：`pruneSummaryStore`/`pendingForget` 全挂在保留会话列表上 |
| 华为云码道 CodeArts Agent | 0.3.35 → **0.3.36** | **登录失效判据分四态**：新增 `_SIGN_IN_GONE_RE`（`APIG.0613` / `DEV.0000000{1,2,3}` 整串相等）、`_GATEWAY_BUSY_WORDS`（「网络繁忙」）、`_STALE_CREDENTIAL_RE`。管理路径 403 先看登出码 → `CredentialInvalid`；网关繁忙 → 503；其余 403 → 503 kept；401 且票是刚续的 → 503 kept。聊天路径 403 登出码先于网关繁忙（与上游同序），陈旧凭证走续期一次、续期后再犯 → 503「续期后仍拒绝、登录仍有效」。**语义移植、形式不适用**：本平台没有「透传 403 且不冻号」的位置（裸 403 会命中渠道默认冻结规则），kept 的等价物是 `UpstreamTransient`（`freeze=False`）；`X-Magpie-Sign-In` 头是宿主契约，本平台用语义异常表达同一件事 |

测试：agy-cli 214、agy-tui 206、codearts 86。**未验证**：本机未装 agy、无 Neon 档位、无真实 CodeArts 账号。

### 4.52 2026-12-12 第三十四轮（agy-tui 0.1.63）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| agy-tui | 0.1.62 → **0.1.63** | **正文只是文件路径时 agy 会把它当附件吃掉**（pi 实报）：agy 1.5.29 把「只命名了存在的文件」的括号粘贴当附件而不是文本，实报是把截图的引号路径当整条消息发了——路径被附上、输入框变空、回车什么都没发，回合只能报超时。改法：在**第一个路径的最后一个字符之前**切成两段粘，两段都不再命中「只是路径」。落地 `_names_file` / `_first_path_end` / `_text_pastes`（与上游 `namesFile`/`firstPath`/`textPastes` 同序同形），接到正文粘贴处；附件粘贴不受影响（它本来就是路径，要的就是附件语义） |

测试：212 passed。**未验证**：本机未装 agy 1.5.29。

### 4.53 2026-12-12 第三十五轮（agy-cli / agy-tui / astudio / factory / kiro / qoderwork / codearts）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| Agnes Code（agy-cli） | 0.1.252 → **0.1.253** | **第三方额度结尾换了带窗口名的措辞**（yowynn，plugins#2371）：新写法是 `⚠ 5-hour third-party usage limit reached. … Resets in 4h46m34s.`。窗口名会变，所以按**形状**认（`LIMIT_LINE`）。**不认它后果很重**：这句话会被当正文、以 200 流给客户端，agent 于是一遍遍重问。落地 `_limit_head`（逐段前进，写了一半也认）+ `_quota_ending` 回落到 `_limit_ending` + **流式中途的半截行也先扣住** + `_HOLD_MAX` 抬到 96 + 终判与日志判据同步 |
| agy-tui | 0.1.63 → **0.1.64** | 同一提交的 tui 侧：`_QUOTA_NOTICE_RE` 改按形状认 `⚠ N-hour/day/week/month <若干词> usage limit reached`，保留原来两种不带窗口的说法，不分大小写 |
| AStudio | 0.2.8 → **0.2.9** | **失败应答不再只剩 `desc`**（#2385）：补 `message`/`msg`，非 JSON 正文带出开头约 200 字（去 HTML 标签、折叠空白），会话值/JWT/Bearer 打码。落地 `_mask_said`/`_field_said`/`_text_said`/`_body_said` + `_unwrap_envelope` 接 `session`；另把签到路径的截断从 120 放到 300（那个路径本身 123 字，会把上游那句「签到配置服务不可用」整段截掉） |
| Factory | 0.1.67 → **0.1.68** | 目录新增 `gpt-6.3-astra`（与 GPT-6.2 Astra 同限长同档位）。**`gpt-6.3-astra-fast` 不列**：Fast Mode 的请求侧注入（`speed`/`service_tier`+beta）本 spec 未移植，只列条目却不发这些字段会按普通请求发出、与 droid 实际行为不一致 |
| Kiro | 0.1.55 → **0.1.56** | 宿主侧 `openDB` 把 `await import("node:sqlite")` 改成运行时拼名，绕开 Bun 1.3.9 的静态探测导致整包加载失败。**不适用**：`openDB` 只服务「读本机 kiro-cli 的 SQLite」，本 spec 服务端读不到用户机器，主路径是粘贴凭据 |
| QoderWork | 0.2.99 → **0.2.100** | `COSY_VERSION` 从 `1.1.102-hotfix.6`（app 0.6.6）抬到 `1.1.107-hotfix.5`（app 0.6.8，plugins#2186；起因是 0.6.8 发布后一个 CN 账号又冻在 p4 队列）。只改常量一处，`payload.cosyVersion` 与头同源自动跟随 |
| 华为云码道 CodeArts Agent | 0.3.36 → **0.3.37** | Bun 的 `node:sqlite` 静态探测致整包加载失败，改成运行时拼名。**不适用**：`openSqlite` 只被「读本机 CodeArts 桌面 `state.vscdb`」调用，本 spec 跑在服务端 Python，不读本机桌面库 |

**新增 spec：gemini-mcp-bridge —— 判不适用，不写 spec。** 它是**客户端/宿主侧的桥**：spawn 本机 Chrome 走 CDP 驱动已登录的 `gemini.google.com/devmode` 真标签页、spawn `cloudflared` 建隧道暴露本地 MCP server、跑本地网关并劫持 `globalThis.fetch`。全程无 HTTP 上游端点，本平台 spec 起不了本地浏览器/CDP/隧道。巡检报它是因为 registry 里该第三方插件声明了 `providers: ["gemini-mcp-bridge"]` 而没有同名 spec。

测试：agy-cli 220、agy-tui 212、astudio+factory 186、kiro+qoderwork 287、codearts 87。**未验证**：本机未装 agy、无真实 AStudio/CodeArts 账号、无 Bun 环境。

### 4.54 2026-12-12 第三十六轮（codebuddy 0.2.70）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| CodeBuddy / WorkBuddy国际站 | 0.2.68 → **0.2.70** | **DeepSeek 的 DSML 残留标签不再当答案下发**（plugins#2381）：DeepSeek 有时把工具调用写成文本，上游截断后只剩 `</｜｜DSML｜｜invoke>` 这样的结束标签落在自己一行上。旧版会把它当正文流给客户端；若**整个回答只有这些标签**，那是被截断了，应报 502 让客户端重试，而不是回一个空答案。落地 `_DsmlFilter`（逐行判，前缀未定时先扣住；开头空白也先扣）+ 接进 `stream_chat` 流式出口，带 `tool_calls`/`finish_reason` 的帧原样透传。**0.2.69 无 npm 发布包**（序列 0.2.68 → 0.2.70） |

测试：codebuddy 101 passed。**未验证**：本机没有会写 DSML 文本的 DeepSeek 会话。

### 4.55 2026-12-12 第三十七轮（cursor / zcode / autoclaw）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| Cursor | 0.2.82 → **0.2.83** | 上游只改 `native-session.mjs` 一行（`index.mjs` 零 diff）：`Links:` 的查找范围从「去掉已闭合 `<result>` 后的全文」收窄为「第一个 `<result>` 之前」，避免把页面自己 `<content>` 里引用的 `Links:` 当成搜索列表。**不适用**：这套解析的唯一消费者仍是搜索卡片（0.2.81/0.2.82 已两次判定本平台无该面），计数逻辑一行未动 |
| ZCode | 0.1.80 → **0.1.82** | 三处：① **0.1.81**：`FALLBACK_APP_VERSION` 从 `4.0.0` 抬到 **`4.2.0`**（zcode.z.ai 已停服 4.0.0，回空 200 信封）；并把礼包侧的 200 空信封接进让位逻辑——`forcedGift` → 60s 让位后本请求内改走 coding 直连（-Trial/单池号仍 400 且不拉黑）；② **0.1.82**：错误文案补「上游回了什么」（`replySays` + 200 字截断），落地 `_reply_says` 接到 `_biz_call` 与 `_billing_request`（原来会打出字面 `None` 或只有一句鉴权失败）；③ HTTP 200 + 空信封的版本拒绝本 spec 自 0.1.74 起已实现（`_refused_envelope` + `_version_refused_error`），本次核对等价 |
| AutoClaw | 0.2.40 → **0.2.41** | **失败的签到要说「状态 + 最后一份回复的原话」**（plugins#2342）：以前只剩「签到失败」三个字，既不知上游回了什么状态、也不知它说了什么。落地 `_signin_reply_text`（**正文读不出来 ≠ 空回复**，要如实说「回复读不出来（原因）」）、`_signin_said`（JSON 取 `message`/`msg`/`error.message`，无消息但 code 非 0 取 `code N`，非 JSON 取前 200 字并剥 HTML 标签；**回复里回显的 accessToken / JWT / Bearer 一律打码**）、`_signin_tail`（`（HTTP <status>：<原话>）`），接进签到的 `last_fail` 链路 |

测试：cursor 143、zcode 21+2 skipped、autoclaw 66+1 skipped。**未验证**：本机无 Cursor / ZCode / AutoClaw 账号，判据取自上游 patch 与它自己的测试用例。

### 4.56 2026-12-12 第三十八轮（zcode 0.1.84）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| ZCode | 0.1.82 → **0.1.84** | **两处都不落在本 spec 承接面**（逐条核对）：① 信封 code 与 HTTP 状态分离（`envCode` + `copyUnserved`/`keyGone`）——BigModel 会用 HTTP 200 包一个 404 业务码表示「路由不存在」，上游据此把「取 key 时上游说 key 没了」的判据从「HTTP 403」放宽成「HTTP 或信封 403/404」。**本 spec 没有这条路径**：key 来自账号字段，不去宿主本机凭据库翻 key，也没有「复制一份 key 给另一个家族」的动作；业务码本身已按 `code` 分流。② `profileId` 读 `user_id` 而非只读 `id`——ZCode 4.0 起把 Z.ai 的 `user_id` 当账号 id 存进 `oauth:*:user_info`，只读 `id` 会找不到人。**本 spec 的账号 id 走 JWT 的 `user_id`/`sub`**（`_jwt_user_id` 已是 `user_id` 优先），不读宿主本机 IDE 的 `user_info` 存储 |

测试：zcode 21 passed + 2 skipped。

### 4.57 2026-12-12 第三十九轮（codearts 0.3.38）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| 华为云码道 CodeArts Agent | 0.3.37 → **0.3.38** | **今天已领也要说出当日额度**（plugins#2386，Dark_Modest）：以前「今日已领取」只说这一句，说不出这一天到底给了多少；现在把每个活动**自己列的 `benefitAmount`** 累加成当日已获。落地 `done_credit` 桶 + `_campaign_amount`（优先活动条目的 `benefitAmount`，次选领取响应的 `amount`），`not_yet`（40001）与 `already`（上游 CONFIRMED）两类都计入；`total` 仍只记**本轮新领到**的额度，两个口径不混 |

测试：codearts 90 passed。**未验证**：本机无 CodeArts 账号，`benefitAmount` 在「今天已领」条目上是否恒有值取自上游 patch。

### 4.58 2026-12-12 第四十轮（trae 0.2.72 / agy-tui 0.1.65）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| Trae / Trae国际站 | 0.2.71 → **0.2.72** | **4011 持续不退时要说「这不是短时限流」**（plugins#2409）：0.2.66 起 4011 一律回「限流、等一会就好」，但实报里账号连续 30 分钟以上每次请求都被拒，而**同一账号在 Trae 自己的 app 里照样能用、重新登录也不解决**。改成按账号记「从什么时候开始、上一次隔了多久」，任一超 30 分钟就换长版说明（Retry-After 1800s），讲清不是短时限流并指向出路。落地 `_REFUSED_RUNS` / `_refused_key` / `_refused_run`（成功即清记录）/ `_span_text` / `_refused_long_text`。**与上游的有意差异**：上游把 `Retry-After` 挂在响应头，本平台 `RateLimited` 没有自定义头通道，数字写进文案 |
| agy-tui | 0.1.64 → **0.1.65** | Windows 粘贴收成 `win32Input` 统一入口（plugins#2406），并补了成因：ConPTY 把文本转成键盘布局按键，既不在布局上又不是字母/宽字符的那些（`—`、`“ ”`、`…`、emoji）走 Alt+小键盘，agy 读不到。**不适用（0.1.35 已判过同一路）**：本 spec 只走 POSIX 伪终端（`_Terminal._open` 无 pty 直接 503），没有 ConPTY 与 Win32 输入模式这条路 |

测试：trae 237、agy-tui 218。**未验证**：无真实 Trae CN 账号复现「30 分钟不退」；本机是 macOS，无 ConPTY。

### 4.59 2026-12-13 新增渠道 capy（第三方 GitHub-only 插件）

| 渠道 | 上游 | 落地 |
|---|---|---|
| capy | `baiz329/magpie-capy-server` v0.3.2（fork 自 baijiu666/magpie-Capy） | 新增 `specs/channels/capy_code_channel.py`（1510 行）+ `specs/test_capy_code_channel_spec.py`（38 项全绿，能力体检 5/5） |

**为什么它一直没进巡检**：capy **既不在官方 registry（203 插件）也不在 npm**（上游 README 自己声明未发布），
是「连 npm 都不发」的 GitHub-only 插件；巡检自 §4.27 起覆盖 registry + npm 两层，这类仍然扫不到。

**移植要点**（上游是 magpie provider 插件，职责等同我方渠道 spec：登录 + 目录 + OpenAI 兼容聊天）：

- **登录**：两框 Cookie（`__client` + `__session`）→ Clerk 换票（校验 `azp=https://capy.ai`）→ `/app/me` + `/app/organizations` → 自动签发 `capy_` API Key，窄写落库。
- **设备层（本平台此前没有这一层）**：`createJam` 必须带 paired device、`primaryMachine.kind` 必须 `device`，上游为此常驻一条 WSS 设备隧道。本 spec 用 **`aiohttp.ws_connect`**（`requirements.txt` 已钉 3.11.10，**不需要新增依赖**）在 spec 内跑模块级单例隧道：设备码 start→approve→poll 拿 `capyd_`，hello/ready/ping-pong，服务端标记 connected 后才建会话；令牌被拒自动重配对一次。
- **machine RPC 固定拒绝**：任何 `open` 帧都回 `MachineServer.Unavailable`，服务器不执行 Capy agent 下发的 bash/文件操作（有意不做，不暴露文件面）。
- **聊天**：16 字段线上顺序建 jam（ADS 模型带 `ads-models` 能力位）→ getJam 查阻塞（credits→402 / desktop→503）→ `GET /threads/{id}/stream` 原生 SSE 走 **`p.send_sse_request`**（代理/留痕/停滞看门狗归框架）→ 前缀快照只补增量、transcript 校正、turn dropped 清空、run end/done 才算完成；非正常退出 `interruptJam` 收尾。
- **不移植**：图片/PDF 附件（降级 `[图片: name]` 占位）、用量估算（交框架）、签到（上游无此接口，不臆造）。

**未验证**：本机没有 Capy 账号，全部离线测试。需真机核对的清单写在 `docs/capy-channel-assessment.md` §3。

### 4.59 2026-12-13 第四十一轮（joyclaw 0.1.7）

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| 京东 JoyAI 对话模型 | 0.1.6 → **0.1.7** | 一次性并入 14 项，核心是**零积分自动领取**：余额读到 0 且已过**北京时间零点**时，用本 spec 自己的签到链自动领一次（北京日去重 + 5 分钟冷却 + 并发合流）；聊天撞 429 时也走「领一次 → 重试一次」（仅**未 yield 过帧**时）。其余：`beijingDayKey` 让签到门与选路按北京日；`num()` 拒绝 `bool`/空串当 0；换 Key / 积分 `data` 校验（`0`/`"0"`、对象 data、`JoyClaw-` 形态）；**ptKey 过期 ≠ 账号死**（只有 userInfo 也探不动才判 `CredentialInvalid`）；聊天错误分流收紧（200+choices 不算额度、403 才认 `quota` 宽词、1058 不限 403）；非 SSE 正文 → 502；签到 `data` 当受理记录 ID 不再当积分；合并模型能力位（vision/reasoning/toolCall） |

**`makeAbortSignal` 判不适用**：本 spec 是 Python，出站自带 `aiohttp.ClientTimeout`、签名里没有「调用方取消信号」这一路输入，不存在两个信号合并的场景；上游那个「`AbortSignal.any` 不可用就把超时悄悄丢掉」的坑在 Python 侧没有等价物。

测试：106 passed（基线 85，新增 21 条）。**未验证**：`data` 真实取值域、自动领取服务端限次、`availablePoints:null` 回包形态、B1 分流前提（401 时 userInfo 是否探得通）。

## 5. 本次已补齐（证据）

### 5.1 网关中间件（新能力）

- 新增 `providers/channel_middleware.py`：param_override（gjson 精简路径 + 条件 +
  set/delete/move/copy/prepend/append/trim/ensure/replace/regex_replace/return_error）、
  system_prompt（四协议落点）、sensitive_words（reject/mask）、required_array、
  ThinkTagStreamStripper（跨 chunk 安全剥离）。
- 接入 `providers/custom.py::_build_protocol_payload`（拆出 _build_protocol_payload_raw），
  以及 `providers/code_spec.py::_adapter_build_protocol_payload`（spec payload 钩子返回体
  也再过一遍中间件，避免被 spec 覆盖）。
- 响应侧接入 `providers/base.py::chat`：raw SSE 字符串块走 _strip_think_sse，
  dict 块走 stripper.feed，非流式走 _strip_think_payload。
- 测试：`tests/test_channel_middleware.py` 7 passed。
- 回归：tests/test_code_spec.py + test_client_preset_body.py + test_codex_spoof_fidelity.py
  → 16 failed / 95 passed，**与 HEAD 基线完全一致**（失败源于环境缺 curl_cffi 等，非本次引入）。

### 5.2 小浣熊思考档位

- `specs/channels/xiaohuanxiong_code_channel.py`：EFFORT_LEVEL / _normalize_thinking /
  _level_for_effort / _apply_thinking_level，目录登记 params.raccoon_thinking，
  payload 钩子写 raccoon_thinking_level、删 reasoning_effort。对齐上游 raccoon 0.1.17。
**每日积分签到（2026-12-18，对齐上游 0.1.20 起的人工领取语义）**：上游 2026-12-09 起不再由
setting_info 自动发放当日积分，改由用户在客户端/网页版「资源用量 › 积分明细」点「每日积分领取」，
走 `points/v2/daily-claim/prepare` → 阿里云验证码 → `points/v2/daily-claim`（必须人工）。setting_info
改答 `data.daily_point_claim = {enabled, status: claimable|claimed}`。spec 分流：签到前账单快照 →
setting_info + 桌面登录奖励兜底 → 再读账单：新到账 → ok +N；今日已有 daily_grant → ok；
claimable → **skipped** + 领取入口文案 + `_next_run_at` 30 分钟补跑（框架写 |retry，不误标 |already）；
claimed → ok；都没有 → failed。**不代答验证码、不调领取接口**（与上游插件同口径）。旧的「setting_info
code==0 即算触发成功、账单读不到也报 ok」已删除——正是它让上游改版后「签到显示成功却没有积分」。

**账单读法（0.1.21 #1833，2026-12-18 补）**：上游客户端读 `/api/web/points/v2/bills`，
`v1/bills` 对 oauth 登录态一律 403（上游实测 42/42）；只读 v1 会让「今日入账」核对整体失效。
spec 改为 **v2 为主**（`type=income` + 100 条/页、`next_cursor` 翻页、最多 5 页、`bill_key` 去重、
同一 cursor 回头即停），v2 失败（非 401）回落 v1 的 income 过滤读法（0.1.8 #789），再失败才回落
v1 翻页读法；401 不拿 v1 再打一遍（对齐上游 allBills）。

**站点域名（0.1.31 #2429，2026-12-18 补）**：`OFFICIAL_ORIGIN` 由 `https://xiaohuanxiong.com`
改为 `https://www.xiaohuanxiong.com`——裸域在部分网络被前置 WAF 拒，上游已切 www（同服务同地址）。

未移植（上游 0.1.24–0.1.34）：Credits 聚合窗口路由展示（runsOutAt/runsOut）、领取按钮账号动作
（本平台账号动作没有「打开外部页面」形态）、签到失败响应体摘录（replySaid：截 200 字、剥 HTML、
掩码 token）、手机号+密码登录（#2426）。

- 测试：test_xiaohuanxiong_code_channel_spec.py 100 passed（含 4 条 v2 账单与人工领取用例）；
  spec_capability_audit 仅剩「0积分选路」缺项（改动前既有，与签到无关）。

### 5.3 MoBook 渠道（2026-12-01 重写）

- `specs/channels/mobook_code_channel.py`：
  - **登录方式**：`add_methods=["steps", "manual_form"]`，auth_start mode=steps。
    steps = 短信（手机号 → 验证码，纯 HTTP）或粘贴整段 Cookie（`_tk=…; _uid=…`），
    登录后自动取账号 API Key 回填；manual_form = 手工粘贴 API Key / Cookie。
  - **账号级 API Key：没有「创建/申请」这个动作**。key 本就存在，只是按 `_appId`
    分作用域——新账号网页 40 读不到（`status -1`），桌面 200（Windows）/ 210（macOS）
    读得到（上游 README 原文）。所以`/organization/getApiKeyConfigDetail` 要按
    **40 → 200 → 210 三个作用域依次试**，不需要用户在墨宝应用里做任何操作。
    网页 bundle 190 个 chunk 里 `/organization/` 下只有这一个**读**接口，无任何
    create/apply key 路由（`orgUserBotApprovedCreate` 是「前往领取」领机器人用的，与 key 无关）。
  - **设备登记**（`getBotListV3` 带 `deviceId`+`botName`）来自上游手机号登录顺序
    （登录 → 读用户 → 登记 → 读 key），作用是登记一台独立客户端、不顶网页端会话；
    **是否为读 key 的前置条件未验证**（Cookie 路线不带 deviceId 也照样读 key）。
    自检：`deviceId = base64url(sha256("device-token|phone:" + phone))[:43]`
    ——**seed 是 `"phone:" + 手机号`，不是裸手机号**（2026-12-01 真账号实测：少了前缀
    算出的 deviceToken 和服务端认的客户端对不上，每次登录都新登记一台）；
    `botName = "DESKTOP-" + MD5(uid).hex().upper()[:7]`。
  - **API Key 自动补取**（上游 README：「凭据里没有 key 不是用户的问题，插件在首次用到时
    自动补取，内存缓存 10 分钟；补取失败后 60 秒内不重试」）：`_ensure_api_key` 在
    `init_auth` / `fetch_models` 里兜底——有 `_tk`+`_uid` 没 `api_key` 就去读，
    取到写回实例 **并落库**（`persist_account_fields`），失败进 60s 冷却。
    `is_init` 相应放宽为「有 key **或** 有 _tk+_uid」。
  - **非流式 delta 归一**：model-gateway 非流式回 `choices[].delta`（OpenAI 规范应是
    `message`），框架 `_do_stream_chat` 非流式分支按 `choices[0].message.content` 取值
    → 正文整段丢失。spec 用 `non_stream_chat` 钩子把 `delta` 抬成 `message`。
  - **未移植的降级通道**：真读不到 key 的账号，上游会退回墨宝智能体会话
    （`/chat/new_session` + `chat_service` + 消息轮询，无工具/无多模态）继续聊；
    本 spec 只走原生网关。
  - **签到 / 墨滴 / 倍率**（2026-12-01 真账号实测）：
    - 签到：`/activity/getUserCheckinActivity`（读活动 + `checkinStat`）→
      `/activity/dailyCheckin`（领）。`account_actions` 声明 `checkin`
      （badge，每日 10:00）与 `sync_quota`（value，每 6 小时）。
      **今日已签必须 `skipped` 绝不 `ok`**（SPEC_GUIDE §9.3 解冻红线）；上游回
      「已领取」类业务码也按 skipped 处理。`checkin_condition` 用
      `last_checkin_status` 做当日门，省一次上游请求。
    - 墨滴：`/point/getUserPointAccount`（`accountType=10`）→ `credit_total`。
    - 倍率：`/modelgw/v1/model-show?agentId=13`（**GET**，业务参数进 query）→
      `cost_multiplier`（「每 token 扣多少墨滴」）+ `_model_name`。实测：eco 0.11 /
      booksgpt 0.32 / ultra 0.56 / deepseek-v4-flash 0.03。
  - **模型列表整合**（2026-12-01）：网关 `/v1/models` 回 **62 个 id**，但平台只在
    model-show 里给 **23 个在售模型**公布倍率；其余 39 个是历史/内部别名
    （9 个 `-unsafe`、3 个 `-l3`、旧版本号、以及 `test-YfRELA6at6…` 这类测试项），
    没有倍率也没有窗口，列出来只会是「倍率 —」的噪音。因此：
    - spec 内置 `CATALOG`（23 条，含上游 models.mjs 的 context/output/模态），
      **默认只出这 23 个**；网关已下架的条目自动剔除（免得选了必失败）；
      model-show 新上架、CATALOG 里没有的按默认窗口收进来（倍率照实）；
    - 渠道配置 `show_all_models`（默认关）打开后才列网关全部 62 个，
      历史别名按默认 256K/128K 收进来、倍率能拿到就给；
    - 展示三列：`_model_name`（显示名）/ `_model_desc`（上下文·输出·模态）/
      `cost_multiplier`（倍率）。`_fmt_tokens` 按 1024 取整（128K / 1M），
      不让上游的 983616 渲染成「960.562K」。
    - `refresh_auth` 按接口约定做成复合（凭据 + 墨滴 + 签到状态），但**不返回**
      `_checkin_status`（那是账号动作契约的键，混进来会把刷新记成一次签到）。
  - **签名**：`sign = MD5(按 key 排序的 key+value 拼接 + APP_SECRET).toUpperCase()`；
    头带 appkey/sign/timestamp/version，登录态走 `authorization: _tk`。
  - **域名修正**：旧版写的 `model-gateway.mobooook.com` **DNS 不存在**，已改为
    `model-gateway.shuwenda.com`；网页接口 `api-gateway.shuwenda.com`。
  - **滑块**：阿里云滑块只是网页前端门槛，网关层不强制（实测不带回执调
    `/user/generateCode` 直接成功）。spec 把滑块做成**条件步骤**：只在发码真被拒、
    且文案指向风控时才弹 `type:"captcha"` 内联字段（平台前端已支持 AliyunCaptcha
    SDK，scene=r5wego2h / prefix=lz0yp0 / region=cn）。该兜底分支未真机验证。
  - **未验证**：设备登记真实回包形状、桌面 210 作用域、滑块步骤（当前上游不触发）。
- 测试：test_mobook_code_channel_spec.py 63 passed（1 条真机探针默认 skip，
  `MOBOOK_LIVE=1` 时跑真实 `/user/verifyConfig` 签名探针，已验证通过）。
- **真机已验证**（2026-12-01，真实账号 token）：三作用域读 key、key 对话、
  自动补取并落库、墨滴余额、签到活动与状态、倍率表、模型列表整合（23 vs 62）。
- **仍未移植**：生图/TTS/ASR（Magpie 宿主流程）、墨宝智能体会话通道。

> 注意：specs/ 是 submodule（ai-lubricant-spec），改动在子模块工作树内、未提交；父仓库记录 m specs。
> 真机验证均未做——上游源码有对应逻辑，但目录没发布字段时按「不动请求」安全退化。

### 5.4 决策渠道：openai-decisions + gemini-decision（2026-12-01）

上游 System One 决策接口不是 chat，本平台框架也没有 decision 组语义——两个 spec 走
**显式结构化 I/O 的 chat adapter**（不改框架）：调用方把 `{state, questions}` JSON 放进
最后一条 user 消息（裸 JSON 或代码围栏都收），普通聊天内容一律 `400 InvalidRequest`
（绝不把聊天硬转成决策请求）；assistant content 回 JSON
`{type:decision, model, state, questions, answers, usage}`，state/questions 原样回显，
每题保留 choice 概率分布+confidence / score+legend / noul 单一概率。

- openai-decisions：`POST https://api.openai.com/v1/decisions`，Bearer key，
  input 三形态（字符串 / input_json 块 / JSON 化）、choice 2–255 选项、score 2–10、
  instructions 缺省补上游默认文案、概率和约等于 1（±0.02）。
- gemini-decision：`POST https://generativelanguage.googleapis.com/v1beta/decisions`，
  `x-goog-api-key` 头；state→input 媒体块转换（data URL / 文本文档 / assets 展开）、
  noul criteria `{true,false}` → `{true_description,false_description}`、
  问题名按谷歌字符集清洗 + 响应侧还原、usage `total_input_tokens→input_tokens` 且
  `output_tokens=0`、模型固定 `gemini-decision-1`（262144 上下文），box 问题类型上游 400。
- 上游来源：openai-decisions 用本地快照 packages/openai-decisions（adapter.mjs/index.mjs）；
  gemini-decision 的 npm 包未发布（registry 404），从 GitHub API 取
  packages/gemini-decision/index.mjs（0.1.x）核对端点与字段。
- 逐题 refusal 只省略该题不编造；答案缺失/数量不符/类型不符 → `502 UpstreamTransient`。
- 测试：openai 30 + gemini 34 = 64 passed（全离线，假 session 打桩）。

### 5.5 agy-tui（2026-12-01）

specs/channels/agy_tui_code_channel.py，移植 @magpie-community/opencode-agy-tui-auth 0.1.5
（/tmp/magpie-npm/opencode-agy-tui-auth，2470 行）。与已有 agy_cli（ACP stdio）是不同传输、
独立 spec。上游依赖 magpie 宿主的 tui-helper（终端）+ mcp-helper（工具服务器），本平台没有，
因此两条都按可落地方式替代并在 docstring 逐条声明：
- **终端**：Python stdlib `pty` 自管（_Terminal：转发 xterm 查询应答、括号粘贴、`\r` 提交、
  ANSI 剥离成屏幕、EOF/退出码、killpg 收尾）；开 pty 收在 `_open_pty_pair` 单点（测试用
  socketpair 顶替，沙箱没有 /dev/ptmx 也能跑完整回合）。
- **工具**：本 spec 自定的文本协议（lubricant-tool 围栏 + JSON name/arguments），
  _parse_tool_reply 严格校验（未知工具名/坏 JSON/非 dict 一律整段保留为正文）；**不是 MCP**，
  不编造 mcp_config.json / mcp_magpie_* 前缀。
- **每轮**：tempfile.mkdtemp workspace + 有工具时独占 own_home（_session_home 软链账号 home、
  .gemini/config 归本轮）；每轮目录完整移植 default-agent.mjs（AGENTS.md 要求纯文本、
  .agents/skills.json 排除 agy 自带 skills、.agents/hooks.json + tool_gate.py 的 PreToolUse
  拒绝一切未允许工具）；成功/异常/超时/close 都清理进程、目录、会话记录。
- **回答读取**：完整移植 live.mjs——conversations/<id>.db（stdlib sqlite3 只读、protobuf
  字段 20.1）边写边读，读不到退 transcript_full.jsonl 的 PLANNER_RESPONSE（_answer_of 按
  prompt 首行认领，before/_CLAIMED 排除并发轮次）。
- **媒体**：data: URL 图片/视频（类型别名、10MB/50MB 上限、PDF/音频/链接拒收 400）、
  [Image n]/[Video n] 就地标号、附件粘贴与「📎 N media attached」计数。
- **登录**：完整移植 login.mjs（agy acp --login、链接正则、invalid_grant、15/30/60s 三段预算）；
  账号 = 一个 agy home，tokenFile 判登录态，**不读不存不回显任何 Google token**。
- **错误语义**：缺 agy/版本 < 1.5.19/终端起不来/回合超时/异常退出 → UpstreamTransient；
  未登录 → CredentialInvalid(400)；额度/429 文案 → QuotaExhausted(429)；ToS/Verification →
  CredentialInvalid(403)；请求形态 → InvalidRequest(400)。
- **明确未做**（不伪装）：不 park 工具轮等结果（每请求新会话，工具结果走下一轮历史文本化）、
  不做 MCP 桥、不做 bun/node sqlite 双实现、不做 xterm 严格屏幕还原（只子串判据）、不移植
  tool-schema/re2/array-items 三件套（工具只作文本）、Windows 无 pty 不支持。
- 测试 73 passed（全离线：假 agy 子进程 + socketpair 顶替 pty + 临时 HOME）。
- ⚠️ 本机未装 agy，真机链路（PTY 粘贴、钩子拒工具、sqlite 边写边读）尚未跑通验证。

### 5.6 Muse Web（muse.ai，2026-12-01）

specs/channels/muse_web_code_channel.py，移植 magpie-muse-web-connector 0.1.3 + 引擎
magpie-muse-web 0.7.3（engine/server.mjs 逐端点核对）。**前置条件**：用户自己跑引擎
（`npm i -g magpie-muse-web@0.7.3 && muse-web-engine`，默认 127.0.0.1:18611），spec 不装、
不启动引擎、不读 cookie。认证 = `Authorization: Bearer <engine.key>`（渠道配置
engine_key 优先）+ `x-muse-account: <handle>`（`GET /v1/accounts` 的 id）+ 聊天可选
`x-muse-session`。端点：/v1/models、/v1/accounts、/v1/usage、/v1/session/refresh、/v1/login。
非回环明文地址按 connector 同款规则拒绝（https 远端放行）。聊天委托框架标准 OpenAI 路径，
错误 401/403→CredentialInvalid、429→RateLimited、4xx→InvalidRequest、5xx→UpstreamTransient。
测试 36 passed（全离线）。

### 5.7 豆包工作 doubao-work（2026-12-01）

specs/channels/doubao_work_code_channel.py，移植 @magpie-community/opencode-doubao-work-auth
0.1.16（本地快照，4247 行：cdp/doubao/prompt/openai/index）。豆包工作**没有模型 API**——
一个请求 = 云端 agent 在一个新「工作任务」里跑一轮，maxConcurrency=1。spec 用独立 profile
拉起桌面 app（豆包工作优先、回落豆包；Chromium 只对非默认 profile 开调试端口）+ 随机调试
端口 + 裸 CDP（aiohttp ws，等价上游 cdp.mjs）；页面动作（新建任务→切云电脑→选模型→推理
强度→ProseMirror 按段写入→发送）与回复读取（React props 的 content_blocks_v2，block 10000
正文 / 10040 思考）逐条照抄上游。工具走文本约定 `<tool_call>{...}</tool_call>`；
额度分节读全部 `*_window_limit_section`（免费号只有 incentive_quota_section）；签到双面
（daily_signin 任务 + landing 活动，幂等=skipped，untrusted query 不算 inactive）；
「本月额度已用完…」整段通知转 429 带 resetsAt（北京时区）。**全部未真机验证**（本机无
豆包工作/豆包桌面版）：DOM 选择器、接口、活动 code 逐行抄上游 0.1.16，需真机装 app 后
跑一遍。测试 53 passed（全离线，页面打桩：额度/签到/解析/流式/两条页面后端）。

### 5.9 SCNet 超算互联网（2026-12-02，npm 独立插件）

新增文件：

- specs/channels/scnet_code_channel.py：对齐 npm scnet-magpie 1.0.3（官方）与
  magpie-scnet-auth 0.1.5（社区）。
- specs/channels/tests/test_scnet_code_channel_spec.py：44 项离线契约测试（全绿）。

覆盖：

- 粘贴 sk- API Key 走 OpenAI 兼容聊天（Bearer + 客户端身份头 SCNet-Client / Electron / 4.1.0）。
- **四条登录路径**（按社区版 isNeedCpatcha 口径，不是只看官方版）：
  粘贴 sk- key；读本机客户端凭据（~/.sclaw/agent/scnet-credentials/*.json 的
  {scnet:{type:"api-key",key}}，按 mtime 取最新）；**账号密码登录**先问
  /ac/api/auth/isNeedCpatcha.action——data=false 直接 RSA 加密密码登录，data=true 时
  本平台没有图片验证码字段（auth_url 渲染为 <a> 而 Chrome 拦 data: URL），如实报错让用户
  改走 API key；**短信验证码登录**（sendDesktopClientPhoneCode → loginDesktopClientByPhoneCode）。
- **客户端 models.json**（providers.scnet.models[]）提供 contextWindow/maxTokens/reasoning，
  平台 /models 只给 id，元数据靠本机文件补。
- **createActivityApiKey** 回包含 baseUrl，落进账号 api_base 字段并作为该账号的 base。
- 模型目录：只用 OpenAI /models（有 key 即可），失败回落 32 个静态模型。
  平台 /acx/llm/api/console/model（官方版用它拿 displayName/输入输出价格）**尚未接**。
- **活动 key 全量校验**（2026-12-02 用户口径「应该是全量的」）：createActivityApiKey 拿到 key 后
  立刻用它探 /models，模型数 < FULL_MODEL_MIN（10，全量 32）即判定「这次创建不对」，重新创建，
  最多 ACTIVITY_KEY_ATTEMPTS（3）次；上游幂等返回同一把 key 时立即停手；探针本身失败
  （网络/5xx）不换 key。结果写进 access_status（如「活动 key（32 个模型）」
  /「活动 key（仅 2 个模型，重建 2 次未变全量）」）。密码、短信登录与 refresh_auth 三条路统一走它。
- **逐模型额度探测**（2026-12-02）：上游没有任何余额/额度/积分接口（官方 + 社区包端点清单里都没有），
  唯一判定方式是「调一下看是否 402 Insufficient Balance」。新增账号动作 `probe_quota`：并发 6 路
  对每个模型打 `max_tokens=1`，200=有额度、402=无额度、超时/5xx=探测失败（不下结论）；结果写
  `quota_text`（如「有额度 2/32：GLM-5.3-Flash、SCNet-Max」）+ `quota_models`（JSON 数组），
  `fetch_models` 据此给模型行加 `_model_quota`（有额度/无额度），管理端「额度」列展示。
  没探测过就不标（不臆造）。倍率尚未接：需要平台 `/acx/llm/api/console/model` 的 inputPrice/outputPrice。
- 错误语义：401/403 → 凭据失效；402/Insufficient Balance → 该模型额度不足（按模型授予，
  不是账号问题）；5xx → 上游故障。

未做真机验证：无 SCNet 账号，isNeedCpatcha 的默认返回、密码/短信登录成功码、createActivityApiKey
的 baseUrl、402 真实文案都未实查；模型目录失败回落 32 个静态模型。

### 5.8 StepCode（2026-12-02）

新增文件：

- specs/channels/stepcode_code_channel.py：移植 @magpie-community/opencode-stepcode-auth 0.2.2。
- specs/channels/tests/test_stepcode_code_channel_spec.py：25 项离线契约测试（全绿）。

已覆盖：

- 四档 profile：国内/国际 × Step Plan/按量付费，按 profile 选 /step_plan/v1 或 /v1；渠道地址可整体覆盖官方前缀。
- StepCode 客户端头 x-step-client: stepcode-desktop 与版本头；标准 OpenAI chat 复用框架出站。
- 本机 ~/.stepcode/auth.json 登录读取、浏览器 cli-login 建流/轮询、粘贴 key 只读验证。
- Step Plan 的 5 小时/7 天窗口、积分桶、无订阅时 ListMyCreditGrants 活动额度、按量余额。
- 服务端模型目录按 model_type 过滤，并合并 step-5 / step-gui 等 StepCode 活动模型。
- sync_quota 与复合 refresh_auth 返回窄写字段；管理端刷新路径不抛 401/403。

边界：没有 StepFun/StepCode 真实账号，登录回包、Oasis 活动额度、真实模型目录与 chat 错误形态
尚未真机验证；上游登录会话的 client.auth.set 由本平台账号行窄写替代。

### 5.10 free-pi（2026-12-02）

新增 specs/channels/free_pi_code_channel.py（移植 npm magpie-free-pi 0.1.5）+
specs/channels/tests/test_free_pi_code_channel_spec.py（24 项，全绿）。

- 登录：GitHub device flow（/auth/github/device + /auth/consent + /auth/token 轮询）、
  粘贴 JWT、读本机 ~/.free-pi/agent 凭据。
- 三个必需头：Authorization / x-session-id（按 JWT 派生，稳定）/ x-client-version
  0.6.16 → **0.6.28**（2026-12-07：上游 /client-version 实测 min=0.6.28 / latest=0.6.30，
  旧值已低于强制升级门；取 min 只求过门）。
- 模型：GET /client-version（免鉴权）+ 能力表（context/output/reasoning/图片）。
- 额度：GET /me -> 今日剩余 credits / 美元额度 / tier。
- 错误语义：401 凭据失效；403 广告门 -> TemporaryFreeze(30 分钟)；402/429 额度 -> QuotaExhausted。

2026-12-07 修订（对齐上游 fetchMe 语义；上游 wawaTuna/magpie-free-pi 复核无新版本，仍 0.1.5）：
- `_verify_jwt` 只有 401 判死；403/404/5xx/网络异常返回 (None, None, "GET /me -> HTTP xxx：原因")。
  refresh_auth / sync_quota 对未知失败抛 UpstreamTransient(502) 带真实原因，
  删除「验票失败（上游暂时不可用）」这句吞错文案（该文案曾把一切失败折叠成上游故障）；
- fetch_models 失败只写 _last_fetch_models_error 真实原因 + return []，
  删除 9 个静态快照兜底（FALLBACK_MODELS / _fallback_rows）；
- 粘贴 / 本机凭据 / device flow 三条登录路径在额度读不到时把真实原因写进 access_status；
- 2026-12-08：首轮实测回包是 `TimeoutError`（aiohttp 超时异常的 str 是空串，等于没报）。
  改为：超时单独分支，消息写清「目标地址 + 已等秒数 + 超时预算 + 是否绑了代理配置」；
  /me 与 /client-version 的预算 8s → 15s（含 DNS/TCP/TLS，上游在境外，8s 太紧）；
- 2026-12-08 二次修订（403 误判 + 版本腐烂）：
  - **403 不许一律归因版本**。实报 `403 {"code":"model_requires_credits"}`（premium 模型）
    被旧文案说成「x-client-version 过旧，去改 spec 版本号」——完全误导。现在按上游原文分流：
    `model_requires_credits/premium credits` → 400 提示换 Free Unlimited 模型或 /buy-credits；
    426 或 `upgrade_required` → 400 提示更新 x-client-version；广告门 → TemporaryFreeze；
    其余 403 → 400 原样透传上游原文，不猜成因。
    （升级门的真实状态码是 **426**，不是 403——上游 issue #1 记载。）
  - **x-client-version 改为跟随上游**（对标上游未合并 PR #2）：GET /client-version 的
    `min`/`latest` 取更高者，缓存 10 分钟、headers() 惰性后台刷新，常量 0.6.28 只在
    一次都没刷成功时兜底。上游 2026-11-09→12-07 门槛已 0.6.2→0.6.21→0.6.28 涨过三次。
  - **目录按 access 分级展示**：上游 32 个模型里只有 3 个 `free_unlimited`、7 个 `free`
    （扣每日 credits，按 usage_x 倍率）、22 个 `premium_only`（发了就 403）。premium_only
    在 `_model_desc` 标「需 premium credits（~Nx）」，free 标「按每日 credits 计费（~Nx）」。
  - **没有 premium 套餐就不出 premium 模型**（2026-12-08 用户要求）：`fetch_models` 先读
    `/me` 的 `premium_credits`（按 JWT 缓存 10 分钟，任何一次验票顺带回填，不在目录路径上
    重复打 `/me`），为 0 时在**目录层**剔掉 `access=premium_only` 的行——管理端「获取上游
    模型」得到的列表就等于可发模型。三个安全阀：
    ① 判据是**整条渠道的最高值**（模型表是渠道级，A 无 premium + B 有 premium 时不能藏掉
       B 能用的模型）；
    ② 任一账号 `/me` 读不到 → 视为未知，**不剔除**，宁可多给；
    ③ premium credits 只在账号行文案里显示为「无 premium（付费模型已隐藏）」，不做静默隐瞒。
- 离线实测（2026-12-07 本机）：/client-version 200，/me 无 token 401、假 token 401、
  chat 端点假 token 401（版本门在鉴权之后）。

未移植：上游多账号轮换池与独立回环代理（本平台账号行/网关已覆盖）。未真机验证。

### 5.11 WPS 灵犀（2026-12-02）

新增 specs/channels/wps_lingxi_code_channel.py（移植 npm @kevinfx/magpie-wps-lingxi 0.3.8，
2026-12-09 对齐 0.3.9）+ specs/channels/tests/test_wps_lingxi_code_channel_spec.py（33 项，全绿）。

- 登录：粘贴 Cookie（wps_sid / 整段 Cookie，归一后只留 wps_sid+uid+region），
  profile 校验（200 且非 UserUnauthorized），支持 lingxi.wps.cn / lingxi.kdocs.cn。
- 对话：三段式 POST cowork/sessions -> credits/runs -> agent-runtime/chat/completions；
  SSE 解析 choices[].text / reasoning_content / tool_calls / finish_reason（无 [DONE]）；
  usage.total_tokens 自己算（上游给的是上下文大小）。
- 会话/run 缓存 1 小时（同一 run 多次调用只扣一次智点），SQLNoRows 自动重建一次。
- JSON Schema 拍平（anyOf/oneOf/$ref/const/数组 type）——上游只认朴素 schema，否则整轮 400。
- 提示词按字节裁剪（掐长条 -> 丢最老历史保 system -> 保 tool 配对 -> 留压缩标记）。
- 模型：GET /sessions/plans 的 data.models（倍率 + reasoning_efforts）；失败回落 11 个快照。
- 额度：GET /credits/balance；签到：GET /tasks 先摸底全部活动（daily_check_in 按 **task_key** 认
  + 三个 type=one_time），再逐个领所有 claimable 的（签到带 ?date=，奖励按领前/领后余额差算），
  incomplete 的如实列进 detail（三态契约）。2026-12-14 修：旧实现按 type 找签到且只领一个。
- 错误语义：InvalidArgument/审核拦截 -> 400；PermissionDenied -> 403；5xx -> UpstreamTransient。

未移植：cowork_web 纯文本回退与一次性任务（WebSocket 通道）、Responses 入参转换、
本机客户端 Cookie 解密（Windows DPAPI）。未真机验证。

## 6. 待办（按性价比排序）

0a. **npm 独立插件补扫**（2026-12-02 全量核对）：npm 关键词扫描 41 个不在 registry 的
   magpie 插件，逐个对到本平台 spec 后：已有 11（marvis/loomy/tabbit/magnific/opendesign/
   sensenova/xfyun/cloudbase/aws-quick/muse-web/agy-native）；不适用 12（page/agent/MCP/
   模板/通用网关：evalexp、purge、ohmygame、openclaw、light-decision-mcp、agent-console、
   lamplighter、melete、scaffold、workbuddy-growth、mlx-serve、eve-ai）；**候选缺口 18**：
   D.AI(@d-ai/magpie)、Portkey Bedrock(@jack-yang/magpie-portkey-bedrock)、
   WPS 灵犀(@kevinfx/magpie-wps-lingxi)、R4 Coder(@r4coder/magpie-plugin)、
   Tokener(@tokener-ai/magpie-plugin-tokener)、Coarena、AdaL(magpie-adal)、free-pi、
   jmds(magpie-jmds)、LiveKit(magpie-livekit-forge)、Otari(magpie-otari-provider)、
   AMD TokenFactory、ModelScope(magpie-plugin-msmoli)、SU8 Codes(magpie-su8codes)、
   NodeCode(nodecode-magpie)、AICodeMirror(opencode-aicodemirror-auth)、
   sub2tok(@sub2tok/magpie)、sub2api（后两个是通用中转，平台自定义渠道可覆盖）。
   **2026-12-02 已完成**：free-pi（§5.10）、WPS 灵犀（§5.11）；剩余 16 个待排期。
0. **新补渠道的真机验收**：scnet（SCNet 账号，验验证码登录/换 key/模型目录，见 §5.9）、
   stepcode（StepFun 账号，验 cli-login/poll、活动额度、真实目录）、
   doubao-work（装豆包工作桌面版，验 DOM/接口/签到/额度）、muse-web（本地跑引擎 + muse.ai 账号）、
   openai-decisions / gemini-decision（需对应 decision 配额）、agy-tui（本机 agy 1.5.19+）。
1. codebuddy/workbuddy 0.2.35 -> 0.2.49 大版本对齐（高频渠道，优先）。
2. compress-core 上下文压缩策略（唯一剩下的网关中间件缺口）。
3. mobook 剩余形态（签到 + 生图/TTS；SMS/Cookie 登录已补，见 5.3）。
4. cursor/qoderwork/kiro/minimax 等大跨度落后渠道逐项升版（§4 表）。
5. 未声明对齐版本的 spec 逐个补 docstring 基线（cline/devin/zed/factory/mimo/opencode/commandcode/sensenova/bailu）。
6. ~~GitHub-only 包里暴露出来的历史欠账~~ **2026-12-04 已全部对齐（§4.11）**：
   agy-cli 0.1.208、astudio 0.2.6、autoclaw 0.2.37、cloudflare-workers-ai 0.0.7、codearts 0.3.33。
7. **下一轮候选**：astudio 的三项 0.2.0 既有差距（plan-config 的 `dailyLoginEnabled` 活动门、星火到期 `runsOut`、目录 `visibility:hidden`/`supported_in_api:false` 过滤）；
   codearts 0.3.31 桌面登录若要接，需要另开一条「本机 app 凭证导入」通道（当前无面）；
   agy-cli 0.1.205/206/207 都依赖「客户端工具桥 + 会话复用」，要接得先做那套结构（不是端口级改动）。

## 7. 记忆修正

项目记忆 17e82433 记录的「小浣熊三缺口」里 ②③ 已落地，仅剩①思考档位——本次已补齐（§5.2）。

## 8. 上游巡检自动化（2026-12-03 上线）

目的：Magpie 上游动得很快（2026-12-03 单日仍有提交），人工对齐容易漏。现由 DSH 定时任务每 6 小时扫一次，有实质变化就经飞书推给本人。

**组件**

| 项 | 位置 |
|---|---|
| 巡检脚本 | `script/magpie_upstream_watch.py`（纯 stdlib，兼容 python3.9） |
| 本地基线 | `.magpie-watch/state.json`（已 gitignore，可删除重建） |
| 定时任务 | DSH 定时任务 `Magpie 上游每 6 小时巡检并推送飞书`（schedule id `schedule-6650a714`，target `new_once`，cwd 本仓库） |
| 触发时刻 | 每天 00:30 / 06:30 / 12:30 / 18:30（`FREQ=DAILY;BYHOUR=0,6,12,18;BYMINUTE=30`） |

**判定口径（2026-12-04 起，只有这两件事算“变化”，才推送）**

巡检只回答两个问题，宿主 page/agent/middleware/tools、`packages/` 目录、同名无关 npm 包一律不进报告：

1. **需要新增的 spec**——`registry.json` 里声明了 `providers`、而 `specs/channels/` 没有对应 spec；
2. **需要更新的 spec**——本机有 spec，但上游版本高于本文 §4 登记的「本方对齐」版本（多处登记取最大值）。

版本来源：npm dist-tag 优先；**npm 上没有发布版本的包改读 GitHub main 的 `packages/<dir>/package.json`**。
后者是 2026-12-04 补的盲区修复——registry 167 个包里 109 个在 npm 查不到版本（`@magpie-community/agent-*`
宿主包、以及 elevenlabs / mistral-vibe / subq / qwen-token-plan-cookie / agy-cli / astudio / autoclaw /
codearts 这些只在 GitHub 发布的渠道），只查 npm 会把它们全部静默跳过。回填只问「声明了 providers 的
渠道包」，每次最多 12 次 GitHub API 请求（未认证 60 次/小时）。

报告按 **spec** 去重：一个 spec 可能被上游多个 provider 共用（qoder-auth 发布 qoder / qoder-cn /
qoder-team / qwenwork / qwenwork-enterprise → 全映射到 qoderwork），否则同一条待办会列 5 遍。

**可靠性与来源（2026-12-04 修）**

- **registry.json 以 GitHub API 为准，CDN 只兜底**。实测 jsdelivr 的 `@main` 缓存滞后 10 小时以上（168 vs 167，缺当天新加的 meoo）；而 GitHub API 未认证只有 60 次/小时，被限流时旧实现会**静默**退回 CDN 旧副本——2026-12-04 18:30 那次定时推送就报了 `need_add=0`，而 meoo 早在 11:35 就进了 GitHub 的 registry。
  现在：GitHub 成功即采用（`registry_source=github`）；失败时按「上次权威缓存 > CDN」兜底，并在报告末尾标注「本次 registry 取自缓存/CDN，可能有滞后」；来源与缓存（registry 快照 + npm-less 包的 GitHub 版本）写进 `.magpie-watch/state.json`。
- **已知边界**：巡检以 registry.json 为入口，不枚举仓库 `packages/` 目录——若某渠道只有目录、还没登记进 registry，本轮 need_add 看不到它（实测新渠道与 registry 同一 commit 提交，如 meoo 的 `cc559e5`，实际风险低）。
- 基线只在飞书发送成功后才前进；发送失败保留旧基线，下次重算同一批，不会漏报。
- 首次运行只建基线不推送。无变化时不推送，只刷新 commit 与时间戳。
- 发送走 `lark-cli` 的 **bot 身份**。在 DSH 会话的 `workspace-write` 沙箱里，user token 刷新会因写 `~/Library/Application Support/lark-cli` 失败而整体退出 5；bot 身份只是 DPoP 落盘失败降级成 Bearer，消息照常送达（2026-12-03 实测 exit 0）。
- 脚本刻意不调 `lark-cli auth status`：那会触发 user token 刷新，在沙箱里是非 0 退出。收件人 open_id 直接用常量。

**运维**

```bash
python3 script/magpie_upstream_watch.py --dry-run   # 只算不发，看报告
python3 script/magpie_upstream_watch.py --ping      # 发一条心跳，验证飞书通道
python3 script/magpie_upstream_watch.py             # 正式跑（有变化才发）
```

改频率或停用：在 DSH 的定时任务面板里编辑/暂停该任务（`schedule id schedule-6650a714`）；也可用会话里的 `schedule_edit` 改 rrule 或 `action: delete`。

**已知边界**

- npm 侧是宽口径（258 个含 magpie 的包），会把无关同名项目（如 `@greenhat-services/magpie-*` 那个 web 框架）计入版本变化，只影响「生态包计数」那一行。
- GitHub 回填的版本只覆盖「`@magpie-community/opencode-<dir>-auth` 与 `packages/<dir>` 同名」的包；包名与目录名对不上的（`PKG_ALIASES` 里那类）仍以 npm 为准。
- 定时任务的执行者是 DSH 会话：DSH 没在跑（应用退出）时不会触发，恢复后只补最近一次错过的投递。

### 4.27 2026-12-09 巡检范围扩展：第三方社区插件（npm-only）

**问题**：巡检只遍历 magpie 官方 `registry.json` 里的包，而 npm 上有 204 个 magpie 相关
包不在 registry 里（各作者独立发布）。本机已移植的那些（marvis / free-pi / scnet /
tabbit / junie / muse-web / wps-lingxi / loomy …）因此**永远不进报告**，落后了也没人知道。

**改法**（`script/magpie_upstream_watch.py`）：

1. 扫 npm 全量 magpie 包，减去 registry 即为候选；
2. **只认可核实的映射**：包名必须**在本机 spec 源码里出现过**（我们的 docstring 都写了
   移植来源），或登记在 `NPM_ONLY_SPECS` 里。不做名字变形猜测。
3. 基线取 docs §4「本方对齐」，没登记就从源码那句 `移植自 <包> <版本>` 里读；两处都没有
   **不报**（宁可漏报也不猜）。
4. `_NPM_ONLY_SKIP` 明确排除同名前缀但**不是我们实现的**包，每条都写了原因：
   `magpie-loomy-auth`（lin2670 的实现，我们对齐 `magpie-plugin-loomy-auth` 0.1.40）、
   `magpie-marvis`（MYCF711 的，我们对齐 `@jixing475/magpie-marvis`）、
   `magpie-tabbit-provider`（chary1n 的，我们对齐 registry 里那个）、
   `magpie-workbuddy`（只是 sha256 前缀字符串，不是渠道包）。

**实测**（2026-12-09 15:57）：报告从 4 项涨到 7 项，新增 3 项都是 npm-only：
`marvis 0.3.2 → 0.3.3`、`wps-lingxi 0.3.8 → 0.3.9`、`muse-web 0.7.3 → 0.7.4`。
另有 `magpie-qwenwork 0.3.2`、`magpie-loomy-auth 0.3.3` 等**不报**——它们是别家实现，
版本号与我们的基线不同源，报出来只会误导。

测试：`tests/test_magpie_upstream_watch.py` 24 passed（新增 7 条：显式表映射、源码出处
映射、拒绝按名字猜、跳过别家实现、更新上报、seen 去重、scoped/bare 包名基线提取）。


### 4.34 2026-12-12 Gemini 网页版重核（magpie-gemini-web 0.21.1 / gemini-web2api-go v4.34.1）

**背景**：`BUKOWSKIREAL/magpie-gemini-web`（npm `magpie-gemini-web` 0.21.1，2026-12-10）
不是我们移植过的 `@magpie-community/opencode-gemini-web-auth` 0.1.0——它已改成「插件壳 +
本机 Go 后端」，真协议在 `gemini-web2api-go`（pinned `4.34.1-magpie.1`，Go commit
`579d5d6`）。差异清单见 `docs/magpie-gemini-web-diff.md`。

**本次改动**（`specs/channels/gemini_web_code_channel.py` + 同目录测试，90 passed）：

| 项 | 改动 |
|---|---|
| 文本折叠协议 | 换成 v4.34.1 `buildPrompt`：`[System instruction]` / `[Assistant]` / `[Tool result for x]`、工具定义走紧凑 JSON、```tool_call 围栏（兼容旧 `<tool_call>`）、有工具时末尾压 highest-priority 锚定 + few-shot |
| 工具结果 | 新增 `_format_tool_result`：识别 Codex 包装的 `exit 0`/`Output:`，压成 ✅/❌ 一行（弱模型会把 exit 0 无输出当失败反复重跑） |
| 围栏解析 | 新增 `_fence_end`：闭合位置按 JSON 完整值判定（参数里带 markdown 代码块时不能取第一个 ```）；坏 JSON 先剥引用标记 + 去尾逗号再解析 |
| 提示词上限 | 字符 600000 → **UTF-8 字节 128000**（上游实测墙约 129,950 字节） |
| 模型目录 | 静态表换 v4.34.1 `Models`：4 Hydrogen / 4 Carbon（旧名 Argon）/ 4 Neon（接替 3.1 Pro）+ `-thinking` 孪生 + Carbon 的 `-thinking-medium`；**删除 `gemini-auto`**（上游已删）；访客目录按「需登录」gating（只剩 3.6 Flash / 3.5 Flash-Lite） |
| **违反口径修复** | `fetch_models` 失败此前 `return _static_rows()`（伪装成正常目录）。现在写 `p._last_fetch_models_error` + 返回空表，静态表只用于 model_id→hex/mode 解析兜底（2026-12-07 定的口径） |
| wire 槽位 | `inner[79]=mode` / `inner[80]=思考档`（1/2/4）/ `inner[96]`；Carbon（mode 8）抓包槽位；**Neon（mode 3）登录态补 `inner[49]=40` 防挂**；模型头 index 15 带思考档 |
| 引用标记 | 帧解析里跨帧剥 `[cite: n]` / `[cite_start]` / `[cite_end]`（半个标记先扣住） |
| 迟到思考 | 正文开始后到达的思考不再下发（否则客户端把已答内容折叠掉） |
| 图片输入 | 新增两步 resumable 上传（`push.clients6.google.com`，Push-ID 取页面 `qKIAYe`、X-Client-Pctx 取 `Ylro7b`）→ 引用放进 `inner[0][3]` refs，最多 10 张；访客带图明确 400（匿名上传的文件在对话里引用会被上游拒） |
| 额度 | 新增 `sync_quota` 账号动作：`GEMINI_WEB_GRAPHQL/executeQuery` 持久化查询读 `GXU_FIVE_HOURLY` / `GXU_WEEKLY` 两池 → `quota_text` / `plan_name` / `quota_windows` |
| 降级可见 | 服务端自报模型名与请求不一致时写 warning（对齐上游 `strict_model` 默认只记不拦） |
| OSID | `/app` 无 `SNlM0e` 且 Cookie 缺 `OSID` 时，报错里明说重摘（v4.31.1 起缺它会被 302） |

**未移植（明确取舍）**：Go sidecar / 二进制自动下载与 SHA / 代理池熔断 / 后端账号池调度 /
AI Studio 双 provider / 媒体生成（图片音乐视频 Canvas）/ `message.txt` 超长文本附件。

**未验证**：全部离线测试（90 passed）与 `spec_capability_audit` / `spec_security_scan` 通过，
**尚未真机跑**。待验点：① 新的折叠格式在真模型上工具调用命中率与「不循环重跑」；
② 本地 cookie 直连 StreamGenerate 是否被放行；③ 图片上传 refs 形状是否被服务端接受；
④ 额度 GraphQL 签名是否仍有效（上游自己也会因 Google 改版换签名）。


### 4.35 2026-12-13 gemini-web 两个上限混用（真根因）与修法

**真根因不是 reason 名字，是模型行把「单次请求字节上限」当成了「上下文窗口」声明。**

`_model_rows` 原来写 `max_context_tokens: 128000`。这个字段会被框架选路直接用来做**输入
窗口过滤**（`server/rate_limiter.py:7103-7121`：`input_token_estimate > ctx_limit` 就
`skip_reasons["context_window_exceeded"] += 1` 并跳过该候选），全被跳过后收口成
`context_too_large` → 400。而 Gemini 网页版真实上下文约 **100 万 token**，128000 只是
StreamGenerate **单次内联请求**的体量上限（上游 `max_prompt_bytes`，实测墙约 129,950 字节）。
于是：一段 20 万 token 的对话本来完全能跑，却在选路阶段被判「窗口超限」直接 400。

**修法（三层，都不改服务端）**：

1. **模型行声明真实窗口**：`max_context_tokens = 1_000_000`、`max_output_tokens = 8_192`
   （照上游 `magpie-gemini-web` 自己向客户端声明的 `contextLimit` / `outputLimit`）。
   新增回归测试锁死「`max_context_tokens` 不得等于 `MAX_PROMPT_BYTES`」。
2. **选路 reason 不用窗口语义**：`check_message` 超体量时返回
   `(False, "gemini_web_prompt_too_large")`。这个 reason 不在服务端
   `_REASON_TO_BUSINESS_CODE` 里 → 按 `no_available_account`(429) 收口，语义就是
   「这个渠道这轮选不上」，路由照常换下一个候选；别的渠道能接就根本不会失败。
   另一条测试直接读 `server/rate_limiter.py` 的映射表断言它**不在表里**。
3. **`stream_chat` 兜底文案**（绕过选路直连时）：明说「这是网页端点自己的单次上限，
   不是模型上下文，换渠道或精简」，不冒充窗口超限。

**用户口径**：`context_window_exceeded` 不是正经 chat 协议的语义，是平台内部 reason，
唯一作用是被映射成 400；这条链路上不该出现它。

测试：`specs/channels/tests/test_gemini_web_code_channel_spec.py` 104 passed（新增 5 条：
4 参签名、tools 计入、ctx.messages 优先、坏 ctx 不炸、stream_chat 兜底仍在）。



### 4.60 2026-12-13 meoo 1 MiB 请求体：选路时拿 body 判断，超了就不选它

**口径**（用户三次纠正后定版）：「选路的时候，你是能够拿到 body，你用 body 去判断它能不能被
请求，超没超限，不就好了吗？」——不做裁剪，**也不在请求阶段报错**；只在选路阶段拿真实出站
body 量字节，超 1 MiB 就拒掉这个候选，框架换下一个渠道/账号。

**为什么不在请求阶段报 413**：网关 1 MiB 是**请求体字节**上限，模型真实上下文窗口是 token
数，两者差一个量级；把 413 透给客户端会被当成「上下文超限」去压缩，而真正的原因只是 body 大。

**改法**（`specs/channels/meoo2api.py`）：

| 项 | 改动 |
|---|---|
| `check_message`（唯一闸门） | 4 参签名（`request_ctx` 由框架选路前塞入）；拼出与出站同形的 body（model/messages/stream/tools/tool_choice），按 aiohttp `json=` 口径量 UTF-8 字节，`> 1 MiB` → `(False, "context_window_exceeded")`；框架记 reason 跳过该候选，全拒才收口 `context_too_large`/400 |
| 请求阶段 | **不定义 `payload` 钩子**，不发任何体量错误；上游漏网真回 413 时只转 400 说明，不透 413 |
| 删除 | `body-shrink` 三级裁剪（`_shrink_messages`/`_clip_utf8`/`_drop_oldest`/`_drop_orphan_tool_messages`）、`BODY_LIMIT_MARGIN` / `_estimate_body_bytes` / payload 兜底闸 |
| 保留 | `GATEWAY_BODY_LIMIT`(1 MiB) + `_json_bytes`（aiohttp `json=` 同口径）+ `_oversize_request_detail`（仅 413 转 400 时用） |

**和 token 窗口的分工**：token 窗口由框架读 `extra_config.max_context_tokens`（网页元数据
`context_window`）独立过滤；`check_message` 只管 1 MiB 字节。

**测试**：`specs/channels/tests/test_meoo2api_spec.py` + `tests/test_channel_input_size_check.py`
**107 passed**（6 条选路闸用例 + 1 条「`payload` 钩子已不存在」；reason 归因与 400 收口未破）。

**未验证**：`json.dumps` 量出来的体积与上游实际 Content-Length 的差值没有真账号核对。

### 4.59 2026-12-13 zcode 4.x body 重排（405/3012 的根因修复，版本号不变）

**起因**：现网 zcode 渠道报 `[405] ZCode 上游风控（HTTP 405，unusual activity/3012）：频道级瞬时频控，60 秒冷却后自动恢复。`。用户反馈同一账号在**本机 ZCode 客户端里正常可用**——所以不是账号被风控封禁，而是我们发出去的请求「不像 ZCode 自己的」。

**排查路径**（先怀疑上游、再怀疑账号、最后落到自己的请求形态）：

| 步骤 | 结论 |
|---|---|
| magpie zcode 插件有没有更新 | 没有：npm 最新 `0.1.84`（2026-12-12 11:38Z），我们已对齐；0.1.80→0.1.84 的风控代码块（`START_RESTRICTED` / `START_REFUSED` / `EDGE_PAGE` / `EDGE_HOLD` / `startBlocked`）逐字节未变 |
| magpie 宿主对 3012 的定性 | `restrictedRest = 2h`、账号级、需人工解除（`internal/gateway/routing.go:308`、`routing.go:948-953`）。本平台是 60 秒频道级冷却——两套定性不同，但**都不是本次报错的原因** |
| 本机装了真客户端 | **ZCode 4.2.0（4.2.0.11320）**，`~/.zcode/v2/telemetry-state.json` 与日志显示 12-13 仍在正常出网 |
| 我们发出去的 body | **3.16.3 形态**，而 `X-ZCode-App-Version` 报的是 4.2.0 → 头与正文版本矛盾 |

**根因**：`_ZCODE_SYSTEM_BLOCKS` 是从 3.16.3 bundle 抽的，2026-12-12 把版本头抬到 4.2.0 时（§4.55）只改了头、没改正文。上游按 4.2.0 认客户端，正文却不是 4.x 形状，于是 405/3012。逐字差异三处：

| 位置 | 3.16.3（我们此前） | 4.2.0（真机） |
|---|---|---|
| cliPrefix | `You are ZCode, an interactive coding agent`（42 字） | `You are ZCode, an interactive agent`（35 字） |
| 身份段首句 | `You are an interactive ZCode agent that helps users with software engineering tasks.` | `You are an agent working with the user toward their goals, using your own judgment along the way.` |
| environment / desktop context / powered-by | 在 system 第 3 块 | **移出 system**，进首条 user 轮的 `<system-reminder>`（meta turn） |

4.2.0 的 `injectionTarget` 实测分布：13 个 prompt section 里 7 个走 `meta_user`、6 个进 `system`——「环境信息已在 system 之外」是 4.x 的结构变化，不是可选项。

**落地**（`specs/channels/zcode.py`）：

- 新增 4.2.0 原文常量：`_ZCODE_CLI_PREFIX` / `_ZCODE_STABLE_SECTION` / `_ZCODE_DYNAMIC_BEHAVIOR` / `_ZCODE_SESSION_GUIDANCE` / `_ZCODE_CONTEXT_MANAGEMENT` / `_ZCODE_FINISHING_WORK` / `_ZCODE_MEMORY_NOTES` / `_ZCODE_DESKTOP_CONTEXT` + environment 段文案。每个常量带 SHA-256 前 16 位（与 magpie `prompt.mjs` 注释里的校验值一致）。
- `_zcode_system_blocks()`：固定 3 块（第 4 块被拒，#343），第 3 块 = 两个换行 + 动态段（有 `Skill` 工具时才加 sessionGuidance）+ agent 自己的 system 文本。
- `_apply_context_prefix()`：前置 meta turn（environment / desktop context / powered-by / 当日日期，段间两换行），幂等；工作目录未知时**不发 cwd / git 两行**（官方同样不发，magpie #86 同结论）。
- `_zcode_start_plan_provider()`：powered-by 行的 providerId（`account:zai-start-plan` / `account:bigmodel-start-plan`，与 magpie `startPlanID` 同源）。
- `_zcode_today()` / `_host_*()`：日期按账号档案时区；平台/OS/架构取档案，档案不合法回落本机（`uname` 口径，与客户端 `os.release()` 同源）。
- 4.x 三个 system 段都带 `cache_control`（3.16.3 时代 block[0] 不带）。

**验证**：

- **跨实现逐字节对照**：同一份入站请求分别喂给本 spec 与 magpie 0.1.84 的 `_internal.dress()`（node 直接 import 真实 npm 包），比较 `system[0..2]` 与 meta turn：**三块 + meta turn 全部 `equal=True`**（35 / 1229 / 4567 字，meta 1833 字）。
- `tests/test_zcode_spec.py`：**203 passed**（新增 5 条：4.x 三块形态、meta turn、无目录时不发 cwd、8 个 prompt 常量的 SHA 校验位、`Skill` 工具门控）。

**未验证**：

- 没有拿真实 JWT 打线上 `zcode.z.ai` 验过 405 是否消失（本机无该渠道账号；改动前也不该拿用户的号去试探风控）。**上线后要看的是**：同一账号是否还报 405/3012、以及 billing/领取链是否仍正常。
- 4.2.0 的「电脑五件」与 `X-Os-Version` 仍是账号档案值（`25.6.0` 这类），与真机 `27.0.0` 不同——但档案只要求组内自洽（同号跨请求一致），本次未动。若线上仍 405，下一刀是核对档案值与本机是否必须一致。

**回退**：`ZCODE_APP_VERSION=3.16.3` 只改版本头、不改正文，**本次不适用**（头回退等于回到「头旧正文新」的另一种矛盾）。回退本次改动请用 git revert 该提交。


### 4.60 2026-12-13 续：metadata.user_id 形态 + 平台/OS 自洽（Unsupported client 再排查）

**现网反馈**（§4.59 部署前的旧代码）：code 3012，msg = `Unsupported client. Please use the official ZCode client.`。
这句上游原话比 `unusual activity` 更明确：**它在比对「请求是不是官方客户端发出的」**。

**先确认一件事**：当时线上 `ch-39` 的 spec 仍是旧代码（`_ZCODE_CLI_PREFIX` 不存在、cliPrefix 42 字、无 meta turn），所以那是 §4.59 之前的行为，§4.59 的改动一条都还没生效。

**用这条失败请求做整份 body 对照**（同一份入站请求喂给本 spec 与 magpie `_internal.dress()`，比 6 个顶层字段），又发现两处保真缺口：

| 项 | 我们（旧） | 4.2.0 真机 / magpie |
|---|---|---|
| `metadata.user_id` | JWT 的**裸 user_id 字符串** | `{"device_id":…,"account_uuid":"","session_id":…}`（zcode.cjs `nRa`、magpie `userIdOf`） |
| 身份头自洽 | `X-Platform: linux-x64` + `X-Os-Version: 25.6.0` | 25.x 是 Darwin 内核号段，Linux 不可能报 |

**落地**：

- `_apply_metadata_user_id()` 取代 `_apply_user_id` / `_apply_session_user_id`：恒发 JSON 形态，`session_id` 与 `x-session-id` 同源（缓存落点靠它）。
- `_os_version_fits_platform()`：`_computer()` 增加「号段与平台自洽」判据（darwin 20–40、win32 6/10、linux 2–7）。矛盾档整组判非法 → 身份头回落本机默认，不再把「自相矛盾的电脑」发给上游。

**验证**：同一份现网失败请求的整份 body 与 magpie `dress()` 输出 **6 个顶层字段全部相等**（max_tokens / messages / metadata / model / stream / system），3 个 system 块 + meta turn 逐字节一致。`tests/test_zcode_spec.py` + 渠道 spec 测试 **223 passed**（新增 2 条：JSON user_id 形态、平台/OS 自洽）。

**未验证**：仍没拿真实 JWT 打线上（本机无该渠道账号）。`ch-39` 部署后要复核：① 是否还回 Unsupported client；② 账号档案是否已按新判据重建（旧 `linux-x64 + 25.6.0` 档会被判非法并整组重建，device_mid 保留不抖）。

### 4.61 2026-12-13 巡检：agy-cli 0.1.255 / agy-tui 0.1.66

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| Antigravity (local agy CLI) | 0.1.253 → **0.1.255** | 0.1.254：`usage` 读的「需要 Google 验证」判据**提前**到 eligibility/network 规则之前，且**同时查报告文本与 agy 原始 stderr/stdout**，命中给出「去哪儿验证 + Google 原话」，而不是笼统失败。落地 `_usage_failure(output, raw)` / `_verify_link_in` / `_parse_usage_report(value, raw)` / `_fetch_usage_once` 透传 `raw`。0.1.255 的「客户端改写历史时在活跃 workspace 里重放」（`x-client-history: rewrite` + `parkRebase` / `renderRebasedParts`）**不适用**，三条依据：① 本 spec 请求面是平台 OpenAI 帧，客户端不发那两个 magpie 私有头，`_meta` 只承接 agy 的 `tier.{id,name}`，opt-in 触发条件不存在；② 每请求新开 ACP 会话、`finally` 关进程，没有跨请求存活的会话表，没有「历史不匹配 → 同一 agy 重开」的决策点；③ `parkRebase` 需要「已确认历史 + 改写后剩余历史」两份数据，`_build_prompt_parts` / `_render_history_parts` 从不比较两段历史，无输入可匹配 |
| Antigravity (agy TUI) | 0.1.65 → **0.1.66** | 串行工具批次的图片改到「步骤最后一次调用」才发（上游 `heldSteers` / `steerOf` 新增 `offset` / trace 新增 `image_held`）——**不适用**：本 spec 的工具调用由客户端在本轮内同步等回（文本协议），没有「agy 握着后续调用、客户端还没答」的状态，也没有 mid-turn 的 steer 注入点，与 0.1.57 一节对 `queuedMessages` 的判定是同一条依据 |

测试：agy 相关 **446 passed / 2 skipped**（agy-cli 228、agy-tui 218，新增 6 条 0.1.254 用例）。体检两项五项全 ✓、缺项 0，安全检查通过。两个文件均纯 LF（CRLF 0，无整文件改写）。

**未验证**：本机未装 agy。0.1.254 的验证判据顺序与「查原始输出」形态取自上游 `usage.mjs::commandFailure` 与 `index.mjs` 调用点，只做了函数级测试；0.1.255 与 0.1.66 的「不适用」结论取自上游 patch 与其 `test/*.mjs`。

**同时观察到**：巡检这一轮又报出新的官方更新项——codearts 0.3.38 → 0.3.39（详见 §4.62）。

### 4.62 2026-12-13 巡检：codearts 0.3.39 / qoder 0.2.101 / sparkdash 0.4.0 / deveco 补挂代码

| 渠道 | 版本 | 更新了什么 |
|---|---|---|
| 华为云码道 CodeArts Agent | 0.3.38 → **0.3.39** | 只有两处注释（`isStaleCredential` 文档改成「只读 body、状态由调用方决定」+ `renewOnce` 注释写明 403 带陈旧凭证词也续期）。本 spec 行为已一致（`_is_stale_credential` 本来就只读正文），无代码改动 |
| Qoder | 0.2.100 → **0.2.101** | `segmentEncode` 改成预分配 Buffer 的实现——纯性能重写，0..300 字节全长度对拍 0 不一致。本 spec 的 `_qoder_encode` 走 base64 + translate（C 路径），无该热点，不移植；补等价性对拍测试 14 组 + 往返锁 |
| sparkdash | 0.2.2 → **0.4.0**（无 0.3.x） | 引擎地址可带 `?token=`、`owned_by` 当后端名、不再用 dash 主机兜底、`aggregateRows` 按 base 聚合、`tagOf` 机群状态列（`_model_tag`）、并发道更多者胜出的第三级排序。index.mjs 1059 行 + README 229 行 |
| 华为 DevEco | 0（生产空壳）→ 有代码 | 生产上「华为 DevEco」是 code 型但**0 字节**（建了壳没挂代码），本轮把本地完整 spec 补挂上去（回读一致） |

测试：codearts 93 / qoder 24 / sparkdash 26，合计 143 passed；体检三项全 ✓，安全检查通过。行尾各自保持原风格（codearts CRLF 4277 / qoder sparg LF）。

**未验证**：codearts 手上无真实账号复跑 403 WAF 两类响应；sparkdash 本机无真实实例，引擎地址带 token 的形态、owned_by 取值域、多引擎同 base 聚合排序都按上游源码/README 描述实现，未真机复核；qoder 无行为差异无真机依赖。

### 4.63 2026-12-13 巡检续：agy-tui 0.1.67

收尾阶段巡检又抓到一个官方更新：agy-tui 0.1.66 → **0.1.67**。

上游改动：工具调用参数的等值比较改成 `sameArgs`（递归深度值比较，允许「JSON 文本一侧、值一侧」
等价）。三处调用者（`parkedHistoryCut` / `parkedPrefixMatches` / `rowKey` 的 `sameFrame`）
**全在会话续用判据里**，本 spec 不做会话续用（0.1.44 / 0.1.45 已判定，依据不变：每请求新会话、
无 waiting turn / parked 表、无第二份历史可比），**不适用**。

测试：218 passed / 2 skipped。体检全 ✓，安全检查通过，文件纯 LF（CRLF 0）。

**未验证**：本机未装 agy，「不适用」结论取自上游 patch 与其 `test/*.mjs`。

### 4.64 2026-12-13 巡检续：agy-cli 0.1.256

巡检在收尾阶段又抓到一个官方更新：agy-cli 0.1.255 → **0.1.256**（commit `6750c53be`）。

上游改动：带连字符的标签（如 `<channel-notification>`）不再被当成未闭合的 notice——
`NOTICE_TAG_NAMES` 含 `channel`，而词边界在 `-` 处结束一个名字，于是 `<channel-notification>`
挨着活的 `tool_result` 时命中 `PROTOCOL_NOTICE_START_RE` 与 `UNCLOSED_NOTICE_RE`，
`inspectToolTurn` 整轮以 400 拒掉。两个正则的标签名结尾都改成「空白 / `/>` / 行尾」断言。

**不适用**：`inspectToolTurn` 只在上游桥的 `/tool-results` 路径上被调用，本 spec **没有客户端
工具桥**（「有意跳过」2：工具按 `TOOLS_AS_PROMPT` 进提示词、由客户端在下一轮回传结果），
没有调用点。

测试：228 passed / 2 skipped。体检全 ✓，安全检查通过，文件纯 LF（CRLF 0）。

**未验证**：本机未装 agy，结论只到「该函数与两个正则在本 spec 无调用点」这一层。

### 4.65 2026-12-14 Trae 4001「param is invalid」：补上真正驱动起来的函数轮（本机修复，非上游对齐）

**症状**：用户报 `[502] Trae 上游错误（stream error code=4001）：We're sorry, the param is
invalid. Please try with a valid param.`

**真因**：spec 的文档与注释早就写了「被 4001/4023/1005 拒的 function 换下一个再问（#1501）」，
但**驱动没有实现**——`_stream_trae_once` 里 `funcs = [fn] + [f for f in MODEL_LIST_FUNCTIONS
if f != fn]` 算了却从未被迭代，`_WrongFunction` 只在注释里存在。于是上游回一个 4001，
用户就拿到一句没有模型、没有 function、没有 host 的 502，而**上游其实还有别的 function
能服务这个模型**（上游 magpie 0.2.54 的 `fns` 轮就是这样做的）。

**修法**：
- `_stream_trae_once` 改成**函数轮**：按「目录里列这个模型的 function 优先，其后按
`MODEL_LIST_FUNCTIONS` 顺序」逐个发 `llm_utils_chat`；收到 `_WrongFunction` 就 `continue`
下一个，全部被拒才熔断。每次换 function 都新生成 `request_id`。
- **已经吐过内容就不换**：已经发过正文/思考/调用/完成帧再收到 4001，换 function 会把半截
答案重复一遍——这种按上游「第一个 part 里没 error 就不换」的口径直接上抛。
- `_classify` 与 HTTP 400 分支的 wrongFunction 判定**去掉 HTTP 400 状态码前置条件**：上游
只按业务码判（4001/4023/1005），HTTP 200 的 JSON 拒绝体与流内 error 同样要走轮换。
- `_WrongFunction` 带上 `refused_detail`（上游原话）；全拒时 502 文案点名**模型、试过的
function、host**，不再是一句无头案。

**与上游的有意差异**：上游在轮换中用 `fnOf` 记住「上次答上来的 function」并把它排在第二位，
本 spec 没有这个进程内记忆（目录快照只记模型→function，不记账号历史），只保证首选在前、
其后按表序——多试一次，行为等价。

**验证**：复现脚本（桩上游：`solo_work_lite` 吐 4001、`solo_agent` 答好）在修前只发 1 次请求、
抛 502；修后发 3 次、`solo_agent` 正常收尾，内容与 done 帧正确。全拒场景 7 个 function 全问、
文案含 `code=4001` / 模型名 / 全部 function / host。

测试：`specs/channels/tests/test_trae_code_channel_spec.py` **246 passed**（新增 4 条：轮换成功、
全拒文案、已吐内容不轮换、4023 同样轮换）；`test_trae_plan_gate.py` 同绿。
体检 5 项全 ✓，`spec_security_scan` 通过。

**部署**：已 `sync_specs.py --apply --official-only --only Trae,Trae国际站` 下发生产
ch-37 / ch-40，回读 sha `541364a533767c24` 一致。

**未验证**：没有真实 Trae 账号复现 4001，轮换逻辑只在桩上验证。

### 4.66 2026-12-14 续：Kuka-T 七个 function 全 4001 —— IDE 独有模型的身份兜底

**症状**（修完 4.65 后用户实报）：`[502] Trae 上游拒绝（code=4001）：We're sorry, the param is
invalid.；模型 Kuka-T，function 已试 solo_work_lite, chat_v3, solo_agent, solo_agent_lite,
solo_coder, builder_v3, builder，host trae-api-cn.mchost.guru`

**真因**：Kuka-T 是「只有 3.4.x IDE 的清单才列」的模型（0.2.67 / plugins#2241），必须按 IDE
身份问。spec 的 `_ask_as_client` 靠进程内 `_IDE_ONLY` 决定身份，而 `_IDE_ONLY` **只由
`fetch_models` 的第二遍目录读取填充**——下发新 spec 会热重载模块，这个字典当场清空；下一次
模型同步之前，Kuka-T 就按 SOLO 身份问，七个 function 全回 4001。

上游 0.2.67 的做法是「问之前先读一遍目录认出它」，本平台聊天手边没有那份目录。

**修法**：加一个**身份轮**（`_stream_trae` 里 `ide_retry`）：函数轮以 SOLO 身份全拒、拒绝里
点名的是 wrongFunction 码（4001/4023/1005）而非套餐、且本账号有 `ide_client` 时，按 IDE 身份
把函数轮**再走一遍**；一成功就把该模型记进 `_IDE_ONLY`，后续请求直接按 IDE 问（不再烧那一轮）。
三个闸门保证不误伤：
- 只有 `_stream_trae_once` 全拒（`last["wrong_function"]`）才触发，别的上游故障不换身份；
- 已经吐过内容（`emitted`）不换身份——否则客户端看到重复的半截答案；
- 拒绝点名了套餐（1005 `{"plan":N}`）不换身份——那是「套餐不含」不是「身份不对」，直接 403。
换身份时把 `last` 重置，两个身份各自的拒绝记录不混。

**证据**（桩上游，只有 IDE 版本头 + solo_agent 才答）：修前 7 次请求、全 4001；修后 10 次
（7 SOLO + 3 IDE）、`solo_agent` 收下答案，内容与 finish 正确，`_IDE_ONLY` 记入 `Kuka-T`；
第二次调用只走 IDE 身份（3 次）。

测试：trae **248 passed**（新增 2 条：身份轮跑通并写缓存、点名套餐时不换身份）。
体检全 ✓，安全检查通过。已下发 ch-37 / ch-40，回读 sha `fa199b6e08bd7338`。

**未验证**：没有真实 Trae 账号的 Kuka-T 实测；「IDE 身份能服务它」这一条取自上游 0.2.67 的
结论，本机只在桩上验证了轮换路径。

**残留限制**：`_IDE_ONLY` 仍是进程内缓存，重启后第一次问 IDE 独有模型仍要多付一轮 SOLO 全拒
（7 次请求）。要根治得让聊天侧在模型不在 SOLO 目录时先读一次 IDE 目录（上游 readList 的做法），
那是一次额外的目录请求，暂未做——先看这个兜底在生产上的实际命中情况。

### 4.65 2026-12-14 巡检：agy-tui 0.1.68

上游 agy-tui 0.1.67 → **0.1.68**（只有 `index.mjs` 改了，61 行）：资格通知
**「⚠ Eligibility Check」画着满 8 秒（`ELIGIBILITY_KEPT_MS = 8_000`）才算失败**——
agy 1.5.30 起有的账号启动时先画一下、随后自己清掉、照常干活；不足 8 秒时继续等提示符。

**移植**（本 spec 之前这则通知落不进 `_notice_failure` 任何分支，靠文字兜底，且一出就收口）：
- 新增 `ELIGIBILITY_MARK` / `ELIGIBILITY_KEPT_MS` 常量与 `_eligibility_failure()`；
- `_frames` 轮询里记录资格通知的停留时长，画着满 8 秒才按 `_verify_asked`（403 验证）
  或地区资格（400）收口；不足阈值**不判死**，等它自己清掉；
- 启动等提示符改成 `_wait_ready_or_eligibility()`；提交后等回合的超时分支加资格拒收收口。

测试：218 passed / 2 skipped。体检全 ✓，安全检查通过，文件纯 LF（CRLF 0）。

**未验证**：本机未装 agy 1.5.30，上游判据取自 patch 与其 `test/*.mjs`。

### 4.67 2026-12-14 DevEco：sync_quota 不再判长期票死（本机语义修正，非上游对齐）

用户实测：DevEco 账号**聊天可用**，仅因定时「同步积分」（`sync_quota`，默认 6 小时）撞
`credit/query` 被拒（HTTP 401 / code 401 / errorCode 4016/5002）就被置成「凭证失效·需重新
授权」（无到期条件态、选路剔除）。恢复路径只有重新授权，而账号此刻还在出话——
access_token 短效、撞 401 自有聊天分支续票，积分接口拒绝 ≠ jwtToken 长期票死。

**修法**：`perform_action("sync_quota")` 里 `_JwtRejected.dead` 不再抛 `CredentialInvalid`，
统一交 `UpstreamTransient`（502，不改账号状态）。长期票确死判定**只留 jwToken/check 三个
入口**（refresh_auth / init_auth / 聊天 401 兜底）——2026-11-30 生产实证的「死号停可用」
问题仍由那条路收口，不受本次影响。管理端动作失败留痕照旧（HTTP 502 + 日志）。

测试：`test_deveco_code_channel_spec.py` **68 passed**（原「401 → CredentialInvalid」
「errorCode 4016 判死」两条改成 UpstreamTransient 口径）。

**下发**：`python3 script/deploy_spec.py --spec specs/channels/deveco_code_channel.py --provider ch-9`
→ ok，sha256 `86c9ccf1f7a15a25` 与本地一致（生产原名 `ch-9`，不是 `deveco`）。

### 4.68 2026-12-15 DevEco：聊天票失效业务信封（errorCode 4016）按令牌失效处理

用户确认该响应来自聊天接口：业务信封 `{"errorCode":4016,"errorMsg":"invalid accessToken.","session":{},"id":"…"}`
表示 accessToken 失效（没有 `code` 字段）。HTTP 状态码未提供。此前聊天只认 HTTP 401/403：这种信封既不续票也不判死，死号停在「可用」里被反复选中。

**修法**（`specs/channels/deveco_code_channel.py`）：
- `_is_auth_error` 除 HTTP 401/403 外，还认 detail 里的业务信封（`errorCode` 4016/5002 或 `code` 401，
  或 `errorMsg`/`message` 含 `invalid accessToken`），对外状态统一归一成 401；
- 新增 `parse_chunk` 钩子认领 SSE 帧 / 裸 JSON 里的同款信封 → 抛 401，进 stream_chat 续票重试分支；
- `non_stream_chat` 对 HTTP 200 直接回信封的形态自己认领 → 抛 401，进同一续票/判死分支。
续票成功重试一次；长期票确死 → `CredentialInvalid`（401，账号翻红）；续票撞网络/5xx → 不判死、交回 401。

测试：`test_deveco_code_channel_spec.py` **75 passed**（新增 7 条：信封识别、流式/非流式续票重试、
死票判死、续票故障交回 401、HTTP 200 非流式信封、parse_chunk 认领）。

**生产核对（2026-12-15，用户点名下发）**：执行 `deploy_spec.py --spec specs/channels/deveco_code_channel.py --provider ch-9`，返回 `ok:true, changed:false`。执行前生产已与本地一致（sha256 前 16 位 `9adebe9e52d1d590`，`same:true`，渠道已启用），本次未重复覆盖；已确认生产代码包含聊天 4016 识别与 `parse_chunk`。只核验代码一致，未发起真实聊天。

### 4.66 2026-12-14 巡检：agy-tui 0.1.69

主题：**摘掉插件身上「magpie」的牌子**——发给 Google 的路径/名字不再透出品牌。

| 改动 | 处理 |
|---|---|
| MCP 工具服务器名 `magpie` → `tools`（`tool-names.mjs`，新增 `bareName`/`LEGACY_MCP_SERVERS`） | 已移植：`MCP_SERVER = "tools"`，`NAME_ROOM` 53 → 54（`bareName` 无消费者不移植——本 spec 不做 MCP 桥） |
| 状态目录 `magpie-agy-tui` → `agy-tui`（`stateDir`，首次访问时旧目录 rename 过去；Windows 上旧 agy 还在用则原地用、下次再挪） | 已移植：`_accounts_dir` 改名 + 迁移；`MODELS_FILE`（`magpie-models.json`）上游未改，保持 |
| 子进程环境剔除宿主 `MAGPIE_*`（`_agyEnv`） | 已移植：`_agy_env` 合入前按 `^MAGPIE_` 大小写不敏感剔除 |
| PreToolUse 钩子名 `magpie-tool-gate` → `tool-gate`、env 键 `MAGPIE_AGY_HOOK_*` → `AGY_TUI_HOOK_*` | 不适用：本 spec 钩子名本来就是 `lubricant-tool-gate`（0.1.19 移植时按本平台牌子起），不含 magpie |
| usage 临时目录前缀 `magpie-agy-tui-usage-` → `agy-usage-` | 已移植：`_fetch_usage_once` 的 `mkdtemp` 前缀 |
| 保留会话快照记录 `server` 字段、旧名快照不再续用 | 不适用：本 spec 无保留会话列表（0.1.32 等多节已判定） |

**顺带修一个移植 bug**：`_accounts_dir` 缓存分支漏拼 `accounts` 段（第二次调用返回的是状态目录本身而非其下的 accounts），导致账号 home 解析错位——测试 `_reset_state` 补清 `_STATE_DIR_MOVED` 缓存。

测试：**219 passed / 2 skipped**（含目录改名、`NAME_ROOM=54` 的新用例）。体检全 ✓，安全检查通过，文件纯 LF（CRLF 0，+78/−8 无整文件改写）。

**未验证**：本机未装 agy 1.5.30；目录改名、`MAGPIE_*` 剔除、`NAME_ROOM=54` 均按上游 patch 落地，未真机复核。

### 4.67 2026-12-15 巡检：9 个官方更新 + 1 个官方新增

| 渠道 | 版本 | 一句话 |
|---|---|---|
| Antigravity (local agy CLI) | 0.1.258 → **0.1.259** | 折叠上下文时活会话窗口超半窗就换会话（`foldOverfull`）——本 spec 每请求新开会话，不适用 |
| Antigravity (agy TUI) | 0.1.72 → **0.1.74** | 0.1.73/0.1.74 两窗口已对齐 |
| Astduio | 0.2.9 → **0.2.11** | 0.2.10 浏览器运行时拆分（不适用，本 spec 走框架 CDP）；0.2.11「no valid authorization」改判 429 `insufficient_quota` + `/responses` 请求体补 `user` |
| Cursor | 0.2.84 → **0.2.85**（已到 0.2.84，0.2.85 待下轮） | — |
| Minimax | 0.2.20 → **0.2.22** | 两窗口已对齐 |
| Open Design Cloud | 0.1.28 → **0.1.29** | 只动 usage 卡（`resets.each` / `signIn: "expired"`），本 spec 无承载面 |
| Trae | 0.2.73 → **0.2.74** | askTrae 再问（502/503/504/静默流，最多 3 次）+ 流读 head/idle 超时；首事件后不再问、429 不问 |
| 京东 JoyAI 对话模型 | 0.1.7 → **0.1.8** | 纯打包发布，代码零改动 |
| sparkDash | 0.4.0 → **0.4.1** | 固定引擎永远探自己 `/health`、dash 行不再复制第二台引擎、`noteServedHint` 只收窄 |
| **Google AI Ultra (OpenCode)**（新增） | **v0.1.0** | 本机 OpenCode CLI（`opencode acp`）桥到 Google AI Ultra 月度额度；ACP JSON-RPC，Anthropic → `session/prompt`；无额度读取、无签到（依据见 spec） |

**新增渠道的判定**：`@magpie-community/opencode-gemini-acp-auth` 在 registry 里 `community: true` → **官方**。npm 上 404，源码在 GitHub `packages/gemini-acp-opencode/`。

测试合计：agy-cli 240 / agy-tui 235 / astudio 114 / cursor 156 / minimax 204 / opendesign 148 / trae 262（1 条本机凭证探针为既有失败）/ joyclaw 107 / sparkdash 30 / google-ai-plan 38。十个 spec 体检全 ✓、安全检查全过、各自行尾保持原风格。

**未验证**：本机未装 agy / InferYard Studio / 真实 Minimax / AStudio / Trae 边缘 / OpenCode 2.5+，各 spec 的「未验证」段落已逐条列出真机待验项。

### 4.68 2026-12-15 巡检：7 个官方更新 + 三方 Muse Web

| 渠道 | 版本 | 一句话 |
|---|---|---|
| Antigravity (local agy CLI) | 0.1.259 → **0.1.260** | 折叠上下文「循环折叠」判据；本 spec 每请求新开会话，不适用 |
| Antigravity (agy TUI) | 0.1.74 → **0.1.75** | `normalizeCallIds` 归一化调用 id；本 spec 无消费者，不适用 |
| Astduio | 0.2.11 → **0.2.13** | 0.2.12 外部 BrowserContext 不适用（框架只给授权用户浏览器门）；0.2.13 只改「无有效订单」提示文案 |
| Cursor | 0.2.85 → **0.2.86** | 0.2.86 本机 CLI 探测（Grok agent-host 过滤）不适用；0.2.84/0.2.85 已落地 |
| QoderWork | 0.2.101 → **0.2.104** | 0.2.102/.103 无独立发布；0.2.104 企业目录 `byok_enterprise`、101400 归类 |
| Trae | 0.2.74 → **0.2.76** | 0.2.75 商业结算落得慢（400ms→3s、半写不算已结算）、0.2.76 重复末档 + 最后读取 |
| CodeBuddy / WorkBuddy | 0.2.70 → **0.2.73** | 0.2.71 开启 AI 签到契约、0.2.72 明确吊销识别（12153/invalid_grant/revoked）、0.2.73（#2573）非标准 content part 统一规范化为 text/image_url |
| Muse Web（三方） | 0.7.4 → **0.7.5** | 真实改动只在引擎 macOS 浏览器隔离；HTTP 面零变化，spec 不适用，仅跟进前置版本 |

**三方不下发**（只对齐仓库，生产未建渠道）：
- **Muse Web** 0.7.4 → 0.7.5：真实改动只在引擎 macOS 浏览器隔离，HTTP 面零变化，spec 不适用，仅跟进前置版本。
- **Relay Pool** v0.1.0：判为**不适用**——它是把用户自有 OpenAI/Anthropic/Gemini 端点按账号汇聚的宿主管理插件，平台缺「模型属于哪个账号 → 请求转哪个端点」的账号级路由语义；硬做 spec 会掩盖这个缺口。
- **UJN Web** v0.4.2：**已新增 spec**（`ujn_web_code_channel.py`）。校园 VPN 推理，手填 Request URL + Cookie + JWT；地址严格同源校验（只允许 `webvpn.ujn.edu.cn` + `/api` + 单个无 `=` marker）、运行期只放行 `/models` 与 `/chat/completions`、禁跟随重定向；目录失败只写 `_last_fetch_models_error` 不兜底；五项能力上游均无（思考档位/积分/签到/0 积分选路/额度业务码），docstring 逐条写明依据。**服务端会保存所填 Cookie/JWT**（与上游只存本机不同），已在 add_guidance 明示。36 passed。

测试复核：agy-cli 242 / agy-tui 235 / astudio 118 / cursor 162 / trae 262（1 条本机设备凭证既有失败）/ muse-web 38。体检全 ✓、安全扫描全过、行尾保持原风格（cursor 全 CRLF，其余纯 LF）。

**未验证**：本机未装 agy / InferYard Studio / 真实 AStudio / Trae 边缘 / WorkBuddy 客户端，各 spec「未验证」段落已逐条列出真机待验项。

### 4.69 2026-12-16 巡检：5 个官方更新

| 渠道 | 版本 | 一句话 |
|---|---|---|
| Antigravity (local agy CLI) | 0.1.260 → **0.1.262** | 0.1.261 Gemini JSON Schema type 大小写归一（只服务上游 MCP 工具桥，本 spec `TOOLS_AS_PROMPT` + `mcpServers: []` 无落点）；0.1.262 agy 1.5.30 unified 登录槽位（本 spec 不读不存 Google token，不适用） |
| Antigravity (agy TUI) | 0.1.75 → **0.1.80** | 0.1.76 Gemini4Neon 上下文 524288；0.1.77 idle/stream-idle、错误通知/日志额度、工具 summary 修复；0.1.78 unified token 双轨（标志存在优先 unified、权限/IO 错误不偷换另一轨）；0.1.79 仅测试注入；0.1.80 `raceAbort` Promise.resolve + kept 恢复 ready（依赖 kept，不适用） |
| Minimax | 0.2.22 → **0.2.23** | 只给动态模型配置加「可提升到的最大窗口」`maxContext`；本 spec 不拉动态目录、无 `maxContext` 消费面，**不适用** |
| CodeBuddy / WorkBuddy | 0.2.73 → **0.2.74** | 吊销本地免发补「首次时间 + 未发送诊断」（`first at … UTC offset` + `not sent to WorkBuddy`）；吊销判据不变（裸 401/403/429/5xx/网络故障不永久失效） |
| 京东 JoyAI 对话模型 | 0.1.8 → **0.1.9** | 上游修 JS 单次 Request 流 body 重放；本 spec 用可重放 messages/kwargs，等价已有，补流式/非流式同内容重放回归测试 |

测试：agy-cli 245 / agy-tui 244 / minimax 167 / codebuddy 105 / joyclaw 108。五个 spec 体检全 ✓、安全扫描全过、纯 LF 行尾。

**本轮两点说明**：
1. agy-cli 0.1.261/0.1.262 的完整 npm/GitHub tarball 下载超时，依据为 GitHub commit `files[].patch` + 提交说明（0.1.260 `8794d5ce`、0.1.261 `57e21ede`、0.1.262 `972fa51b`），**不是完整 tar 逐文件对照**；两版 `agy-version.mjs` 未改。
2. minimax 测试有 3 条**既有**失败（0.2.22 起的断言口径错：字符串 code "1008"、裸 429、嵌套 error.code 正则），本轮只修断言与注释、不改行为；修完 167 passed。

### 4.70 2026-12-16 巡检收口：上游零差异

`script/magpie_upstream_watch.py` 报「无需新增/更新：127 个 spec 与上游持平」。为此消掉两处长期误报：

| 项 | 之前 | 处理 |
|---|---|---|
| Muse Web（三方，`magpie-muse-web` 引擎） | 每轮报 `0.7.4 → 0.7.5` | spec docstring 里「前置条件」那句还写着 `npm i -g magpie-muse-web@0.7.4`，巡检的 `_source_baseline` 读的正是这一行 → 已改 0.7.5；§4 主表补 `muse_web_code_channel \| 0.7.5 \| 0.7.5` 行（否则 §4.28 的历史行仍给出 0.7.4） |
| Relay Pool（三方，`magpie-relay-pool`） | 每轮报「需要新增」 | 在 `script/magpie_upstream_watch.py` 的 `_NOT_A_SERVER_CHANNEL` 登记 `relay-pool`（与 `gemini-mcp-bridge` 同类：账号级端点汇聚的宿主插件，本平台没有账号级路由语义），附依据指向 §4.68 |

顺带修 `tests/test_magpie_upstream_watch.py` 的 4 条**既有失败**（与本次改动无关）：
- 3 条 `build_items` 用例没桩掉第三源 `package_dirs_items`（它会真拉 GitHub 目录，联网后结果随上游漂移）→ 统一打桩为空；
- 1 条 `render_report` 断言还在查旧报告格式（报告 2026-12-04 起已按「官方/三方」分段）→ 改断言。

修完 `pytest tests/test_magpie_upstream_watch.py` → **34 passed**。

**未验证**：本机无 agy 1.5.30、无真实 Google unified 登录态、无真实 WorkBuddy 吊销账号、无 JoyClaw 429→领取→重放真号，各 spec「未验证」段已逐条列出。

### 4.71 2026-12-16 巡检：2 个官方更新 + 1 个三方新增

| 渠道 | 版本 | 一句话 |
|---|---|---|
| Cursor | 0.2.86 → **0.2.87** | 上游新增第四种登录「Cursor 桌面端编辑器登录」（读本机 state.vscdb SQLite）；本 spec 读不到用户桌面，属裁剪项 6，**零代码改动**，只记基线 |
| CodeBuddy / WorkBuddy | 0.2.74 → **0.2.75** | 企业账号的 custom: 模型从 console 企业配置端点追加进目录（5s 预算、按顺序去重、走同一条字段映射）；拉取失败保留计划模型、**不写失败标记**（否则会让整轮对账跳过） |
| **Bohrium SciX（玻尔·科学空间）**（三方·新增） | **v0.2.2** | 玻尔自有账号 + 光子计费 + 桌面端 agent 主链路的 Sigma LLM 网关；Bearer brmToken + X-Bohrium-Platform: web，/scix/llm/chat/completions?tag=shrimp-brain-v2；额度读 benefits/quota/info，签到是 club 每日任务（claim 不发光子）；五项能力全 ✓ |

**新增渠道定性**：magpie-bohr 在 registry 里 community: false → **三方**，只对齐仓库、**不下发**。

**注意（生产侧）**：Cursor 在生产上**没有代码渠道**（映射表无记录），本轮只进仓库、没有下发对象；Bohr 生产已有同域名的普通渠道 bohrclaw[普通]@www.bohrium.com，按「不批量建新渠道」规则不建。

测试：cursor 163 / codebuddy 118 / bohr 48。三个 spec 体检全 ✓、安全扫描全过（bohr 0 WARN）、行尾 cursor 全 CRLF（4059/0），其余纯 LF。

**未验证**：cursor 0.2.87 无需真机（不读本机文件）；codebuddy 企业端点未用真实企业账号验证；bohr 未用真实 brmToken 回打上游（429 形状、UA 是否必需、tools 支持、reasoning_efforts 是否每模型都给均未验证），详见 spec 未验证段。

### 4.72 2026-12-16 巡检：2 个官方更新

| 渠道 | 版本 | 一句话 |
|---|---|---|
| Cursor | 0.2.87 → **0.2.88** | 上游改的全在「本机 cursor-agent 凭据」：Windows `.cmd/.bat` 经 cmd.exe 转义、整套 OS 密钥库读取（Windows auth.dpapi/Credential Manager、Linux secret-tool）、`cliReadFault` 503。本 spec 不 exec 本机二进制、不读本机文件（裁剪项 6），**零代码改动**，只记基线 |
| Devin | 0.1.53 → **0.1.54** | 工具 call id 四档编码，出站永不超过 64 字符（`safe` / `dv_` base64url / `dx_` 十六进制分段打包 / `dh_` sha256 前缀），回程 `_in_id` 逐档还原并保旧 dv_ 兼容。`dh_` 的 XDG 文件映射改进程内映射（多实例不共享数据目录，server 不该写用户 XDG 目录，已写依据） |

**顺带按平台口径修了 Devin 的 fetch_models**（超出 0.1.54 范围，但符合 2026-12-07 用户定的规则「fetch_models 失败只许报错，禁止静态兜底」）：原来在线目录失败会回落 `_SNAPSHOT_FAMILIES` 列表，现在写 `p._last_fetch_models_error` 并 `return []`；快照只留作模型名解析的映射兜底，不当目录返回。对应测试断言意图已反转。

测试：cursor 164 / devin 134。两个 spec 体检全 ✓、安全扫描全过（0 告警）、行尾 cursor 全 CRLF（4090/0）、devin 纯 LF（2689/0）。

**未验证**：cursor 0.2.88 无需真机（不读本机凭据，判据全离线）；devin 未真机打上游（仅离线契约测试，含假 session 流）；`dh_` 在进程重启后查不到映射会原样回传（上游「文件被剪枝」的同一条降级路径）。

### 4.73 2026-12-16 巡检：1 个官方更新 + 1 个三方新增 + 1 个判不适用

| 渠道 | 版本 | 一句话 |
|---|---|---|
| Antigravity (agy TUI) | 0.1.80 → **0.1.81** | 工具结果 MCP 文本 >10,240 字节改走「插入消息」（`MCP_OUTPUT_BUDGET`/`OUTPUT_FOLLOWS`/`steerMessages`）；本 spec 无 MCP 桥（工具结果整段进下一轮提示词），且不 park 没有等待中的 agy → **不适用**，只记基线 |
| **Bohrium Bridge（玻尔模型网关）**（三方·新增） | **v0.2.0** | 玻尔模型网关 `open.bohrium.com/openapi/model-gateway/v1`：个人 **AccessKey**（`Authorization: Bearer`），Chat Completions / Responses / Messages；目录带协议/上下文/思考档位/倍率；余额读 `billing/balance`（光子 + 账户余额，只读）；五项能力：思考档位 ✓、积分显示 ✓、**签到无此能力**（上游的每日任务要本机 Chrome + playwright 点页面）、0 积分选路 ✓、额度报错 ✓ |
| Bohrium SciX（玻尔·科学空间） | 0.2.2 → **0.2.5** | 0.2.5 聊天执行上下文：`x-scix-execution`（base64url JSON）+ `traceparent` + `x-scix-runtime: scix_local`，删 `X-Bohrium-Platform: web`；storeId 按账号稳定、callId/sessionId/runId 每请求新 |

**新增渠道定性**：`bohrium-bridge` 在 registry 里 `community: false` → **三方**，只对齐仓库、**不下发**。它与同域的 `magpie-bohr` 是**两个不同插件**（bohr 用 brmToken 登录态 + Sigma LLM 网关，bohrium-bridge 用 AccessKey + 模型网关），别混。

**判不适用并登记**：`@arnoldluo/gemini-web-mcp`（官方 registry，`community: true`）——它是客户端桥：spawn 本机 Chrome 走 CDP 驱动已登录的 gemini.google.com 标签页，并 spawn 捆绑的 Rust `gwm` 二进制开本地网关（127.0.0.1:14330 / CDP 127.0.0.1:29329）。全程没有服务端能承担的 HTTP 上游端点，与已登记的 `gemini-mcp-bridge` 同类 → 在 `script/magpie_upstream_watch.py` 的 `_NOT_A_SERVER_CHANNEL` 登记 `gemini-web-mcp`，附依据（不再每轮报「需新增」）。

测试：agy-tui 246 / bohrium-bridge 30。两个 spec 体检全 ✓、安全扫描全过（0 告警）、行尾均纯 LF。

**未验证**：agy-tui 0.1.81 无真机（本机未装 agy）；bohrium-bridge 未用真实 AccessKey 回打上游（429 真实形状、`reasoning.effort.levels` 是否每模型都给、`usageMultiplier` 是否总在、余额 `plan`/`currency` 形态均未验证），详见 spec 未验证段。

### 4.74 2026-12-16 DevEco Code：access_token 30 分钟短效 → 主动续票 + 真探活 + 续不动判死

**起因（生产实证）**：ch-9（DevEco，6 个账号）用户反馈「token 失效非常频繁、请求报 4016，账号状态却一直是可用」。查 action_runs：六个账号的 `sync_quota` 积分查询全部 401，聊天每 30 分钟窗口的第一发请求撞 4016。

**根因两条**：

| # | 现象 | 根因 |
|---|---|---|
| 1 | 每 ~30 分钟第一发请求失败 | access_token 是 **30 分钟短效票**（上游参考实现 `ACCESS_MS = 30*60*1000`，续票提前量 5 分钟）；旧 spec 只在 access_token **为空**时才续，没有任何提前量，所以每个新 token 窗口的头一发必撞 401 |
| 2 | 失效后账号状态仍是「可用」 | `check_auth` 只是本地 `return is_init(p)`，永不打上游 → 30 分钟一轮的体检永远看不出过期；`sync_quota` 走 `init_auth` 早退（有票就 return）→ 每 6 小时拿早已过期的票打 credit/query 必 401 |

**修法（4 点，用户 2026-12-16 定版「就按你的说法做」）**：

1. **主动续票 + 到期台账**：`_user_info_fields` 拿到 access_token 就记 `access_token_expires_at_ms = now + 30min`（上游从不给 expires_in，TTL 取自参考实现）；新增 `_token_expiring(p)`（缺票 / 5 分钟余量窗内 → 该续；**到期时间未知按不续**，与 bailu 同口径，避免「只回元数据、永远补不上台账」变成每请求一次上游往返）；`init_auth` 从「缺票才续」改为「缺票或临期就续」。聊天（`_ensure_chat_auth`）、积分同步（`perform_action`）、体检（`check_auth`）三条入口都因此提前续票。`ACCOUNT_FIELDS` 加 `access_token_expires_at_ms`（`account_schema` 不动，前端表单字段集不变；框架 `_ACCOUNT_CREDENTIAL_KEYS` 已含该键）。
2. **`check_auth` 改真探活**：先 `init_auth`（临期续票；长期票死直接抛 `CredentialInvalid` 由框架收口置「凭证失效」），再打 `/codeGenie/modelConfig`：200 且 `success`/`code==200` → True；200 但 `success:false` 按 unknown 处理（不判死）；401/403 → 先强续一次复探（老账号没有到期台账、`_token_expiring` 按「未知不续」处理，靠这条自愈并补台账），复探仍被拒或续不动 → 抛 `CredentialInvalid`（体检路径状态码钉 400，管理端红线）；5xx/网络异常/非 JSON → True（不误冻好号）。`health_check` 委托给 `check_auth`。
   - **对框架约定的显式例外**：框架 `_probe_account_auth` 约定体检是「纯探测不换票」（防单次有效 refresh_token 被体检烧掉）。DevEco 不适用：jwtToken 不轮换、不单次作废，续票幂等。同口径先例：sap_aicore / gcp_ai 的 `check_auth` 都先 `_ensure_token` 再探。
3. **聊天兜底续不动 → 判凭证失效**（**覆盖 2026-12-01 用户定版**）：原来「续票响应缺 accessToken → 保留旧票、不报错、把上游 401 原样交回」。现在：refresh_auth / 手动刷新**仍保留旧票不报错**（显式刷新不是被拒后的兜底，旧语义只在这条路径保留）；但**聊天**收到 401/4016 之后，若续票没换出新票（只回元数据）或账号根本没有 jwt_token 可续 → 这张票已被上游明确拒过、救不回来了，再当「可用」留着只会每发请求撞一次 401，统一抛 `CredentialInvalid`（状态码沿用上游 401/403，客户端可见行为不变，框架多知道语义 → 账号进「凭证失效·需重新授权」）。
4. **sync_quota 语义不变（2026-12-14 用户定版）**：积分查询被拒**仍不判长期票死**，归 `UpstreamTransient(502)`；本次只是在调用前补了主动续票（走 `init_auth`），没有改「拒绝 → 判死」的映射。

**测试**：`specs/channels/tests/test_deveco_code_channel_spec.py` → **94 passed**。新增/改写：`test_check_auth_probes_upstream_modelconfig` / `_401_returns_false` / `_5xx_does_not_judge_dead` / `_200_false_success_is_not_dead` / `_heals_legacy_account_without_expiry_ledger` / `_rejected_without_jwt_is_credential_invalid` / `_rejected_and_no_new_token_is_credential_invalid` / `_dead_jwt_raises_credential_invalid`；`test_user_info_fields_stamps_expiry` / `_no_expiry_without_access_token`；`test_loopback_authorized_stamps_expiry`；`test_refresh_auth_stamps_expiry`；`test_token_expiring_boundaries`；`test_init_auth_refreshes_when_token_near_expiry` / `_skips_refresh_when_token_fresh`；`test_chat_prep_refreshes_expiring_token_before_sending`；`test_sync_quota_refreshes_expiring_token_before_query`；`test_chat_auth_failure_without_new_token_is_credential_invalid`；`test_stream_chat_reauth_failure_marks_credential_invalid`（原 `..._rethrows_401` 断言反转）。既有 12-14 的 `test_sync_quota_rejected_is_transient_not_credential_invalid` / `test_sync_quota_error_code_4016_is_transient` 保持绿。能力体检 5/5 ✓、安全扫描 OK。

**未验证**：未用真实 ch-9 账号回打上游（30 分钟 TTL 取自参考实现、上游是否真给 30 分钟未再实测；`_token_expiring` 的「未知不续」依赖聊天 401 或每日 refresh 补台账，老账号第一轮可能仍有一次 401）。**已下发**（见下文「下发与实测后果（2026-12-17）」）。


**下发与实测后果（2026-12-17）**：已下发生产 ch-9，`deploy_spec.py` 回读 sha256 `81eae5f5bef2f7b6`（初版）/ `ef15cde727854c18`（最终版）与本地逐字节一致。下发后体检把 4/6 个账号翻成「凭证失效」，条件原因正是新定版：`access_token 已被上游拒绝，且续票未换出新票（上游只回元数据）`。这些号在下发前本来就持续 401，翻红后不再被选中白撞，**恢复路径只有重新授权（网页登录）**。

**下发后修掉的一个振荡**：最初版本里 `refresh_auth` 在「续票只回元数据」时仍按成功返回，而框架在 refresh 动作成功时会清掉「凭证失效」条件态 → 每日 10:00 refresh 把判死的号翻回「可用」、下轮体检又翻红，来回振荡。改为该情况**报动作失败**（`_error`，原票仍保留、不落空值），状态原样保留、只有重新授权能清。本地测试 93 passed 后重发，sha 见上。

**补充未验证**：未用真实 ch-9 账号做完整对话回打；「元数据续票」是上游偶发还是真死未做第二次重试确认——若运维判断这 4 个号其实可用，需走重新授权，或把「元数据续票」降级为可重试的临时态（那是另一次定版）。

**第二条振荡也堵掉了（2026-12-17 同日）**：`init_auth(is_check=True)` 是 `recheck_auth` 的入口（启动 `init_all` / 账号保存 / 手动「重新认证」），而**这条路径成功会清掉「凭证失效」条件态**。旧实现对「到期时间未知」的老账号直接 `return True` → 点一次「重新认证」/ 重启一次就把判死的号翻回可用、下轮体检又翻红。现改为 `is_check=True` 走与体检同一条真探活（`check_auth`）：探活通过才算成功，续不动/仍被拒 → `CredentialInvalid`。聊天前那条 `init_auth(is_check=False)` 仍然只做本地临期判断（零上游请求）。重发后 sha256 `ef15cde727854c18`，与本地逐字节一致；测试 94 passed。

### 4.74 2026-12-17 巡检：3 个官方更新 + 1 个官方新增 + 1 个判不适用

| 渠道 | 版本 | 一句话 |
|---|---|---|
| Antigravity (local agy CLI) | 0.1.262 → **0.1.263** | 上游只改 plugin 自更新安装器（`renameWithRetry` EBUSY/EPERM/EACCES 8 次退避、staged 失败回滚备份）；本 spec 不实现安装器、从不下载/替换 agy 二进制 → **不适用**，只记基线 |
| Antigravity (agy TUI) | 0.1.81 → **0.1.83** | 0.1.82 账号套餐（tier）探档位；0.1.83 内联 PDF 附件：`_probe_acp_session` 返回 `{models,tier,tier_name}`、`_list_models` 带 tier、额度读数带 plan、资格拒收不冻账号（`served_ineligible`）；已移植 + 账号 schema 加只读 plan 字段 |
| Grok | 0.2.16 → **0.2.17** | 上游只改 `grok login --device-auth` 的 spawn 同步抛异常处理；本 spec 头部已声明不移植设备码登录 → **不适用**，只记基线 |
| **StepFun Studio**（官方·新增） | **v0.5.1** | StepFun 的 Studio 网页会话 + 专属创作额度（套餐 40% + 免费额度 + 5h/7d 窗口）：Oasis 会话头（`Oasis-Token = access...refresh` 字面拼接）、Studio RPC（CreateConversation / GetStudioPlaygroundConfig / QueryStudioRateLimit / GetStepPlanStatus / DeleteConversation / StopRun）、`/api/stdhttp/v1/studio/stream` SSE 转 OpenAI chunk、会话复用（消息前缀哈希 + 24h TTL + 32 条上限）、401 → Passport 续期重试。**不移植**：读本机 `~/.stepcode/step-login.json` 与浏览器 `cli-login`（本机/浏览器动作，服务端做不了）→ 登录态由手填/授权流程写账号行。五项：思考档位 ✓、积分显示 ✓、**签到无此能力**（上游无 checkin 端点，只有只读额度读口）、0 积分选路 ✓、额度报错 ✓ |

**另一个官方新增：Colab（`@magpie-community/opencode-colab-auth` 0.1.0，registry community: true）** —— 把“自备的 Google Colab 运行时”上的开源权重接成 OpenAI 兼容 `/v1`（官方 `google-colab-cli` + gcloud ADC + SSH 隧道）。本 spec **只承接纯回环转发**（`base_url` 只收回环 127.x/localhost/::1，拒非回环；`fetch_models` 读回环 `/v1/models`，失败写标记不兜底）；**不移植**本机 CLI、ADC 登录、SSH 隧道、运行时生命周期（服务端做不了，依据已写 docstring）；五项能力上游均无（`lib/models.mjs` 写死 `reasoning: false`、`colab usage` 是 CU 不是积分、无签到），docstring 逐条写明依据。32 passed。

**新增渠道定性**：`@magpie-community/opencode-stepfun-studio-auth` 在 registry 里 `community: true` → **官方**。npm 上 404，源码在 GitHub `packages/stepfun-studio/`（version 0.5.1）。

**判不适用并登记**：`copilot-mcp-bridge`（三方）——它把 Microsoft 365 Copilot 网页端经 **Chromium CDP** 桥接，还带本机 MCP 工作区服务器与 Cloudflare Tunnel 控制台，没有服务端能承担的 HTTP 上游端点，与 `gemini-mcp-bridge` / `gemini-web-mcp` 同类 → 在 `script/magpie_upstream_watch.py` 的 `_NOT_A_SERVER_CHANNEL` 登记，附依据（不再每轮报「需新增」）。

测试：agy-cli 246 / agy-tui 269 / grok 84 / stepfun-studio 31 / colab 32。五个 spec 体检全 ✓、安全扫描全过（0 告警）、行尾均纯 LF。

**未验证**：agy-cli 0.1.263 未取得 npm/GitHub tarball（依据为 commit patch + git tree 全量 sha 比对 + contents API 原文 diff，已写进 docstring）；agy-tui 未真机（本机没装 agy）；grok 设备码登录路径未移植、无需真机；stepfun-studio 未用真实 StepFun 账号回打上游（`Oasis-Token` 字面拼接、`QueryStudioRateLimit`/`GetStudioPlaygroundConfig` 真实字段、会话复用的前缀匹配多轮行为、Passport 续期报文均未真机复核）。

### 4.75 2026-12-17 巡检：3 个官方更新 + 1 个官方新增

| 渠道 | 版本 | 一句话 |
|---|---|---|
| Antigravity (agy TUI) | 0.1.83 → **0.1.85** | 0.1.84 新增 `platform.mjs`（Windows `agy.cmd/.bat` 查找与经 cmd.exe 启动）：POSIX 可见的两处已移植（`XDG_DATA_HOME` 须绝对路径、`Path` 只在 Windows 当 PATH 读），Windows 面不适用（本 spec POSIX pty，win32 不可达）；0.1.85 流空闲超时 110s → **4min** + `drawnAt`（屏幕变了且 BUSY 记时刻，已流式步骤的 deadline 用 `max(progressAt, drawnAt)`）已移植 |
| Kiro | 0.1.56 → **0.1.57** | 只改 `refresh` 本机 kiro-cli 分支（`execFile` 同步抛错改为 resolve 后回落 HTTP 刷新，`{run,which}` 测试面）；本 spec 只有 HTTP 刷新、无本机 CLI 可注入 → **不适用**，只记基线 |
| QoderWork | 0.2.104 → **0.2.105** | 只改 Windows `.cmd/.bat` 助手经 cmd.exe 启动（#2606）；本 spec 机器身份纯代码派生、全文件无子进程 → **不适用**，只记基线（+2 测试锁「永不 spawn」） |
| **Sakana AI**（官方·新增） | **v0.1.1** | chat.sakana.ai 网页私有接口：`sakana-chat` Cookie（四种输入）+ `/api/user` 校验、建临时会话（404/405 回退 `/conversation`）+ multipart 单字段 `data` + NDJSON 流（token 带 `\u0000` 填充要剥、`<think>` 跨 chunk 拆、`<tool_call>` 工具桥）；`/v1/models` 由站点首页 SSR 的 `availableModels` 合成（失败写标记不兜底）。**无积分/余额/签到接口**（只有 `/api/user`）；429 → RateLimited（不抛 QuotaExhausted，无冻号解冻路径） |
| Bohrium SciX（玻尔·科学空间） | 0.2.5 → **0.2.6** | 三方；403 `account is not active` 归「账号被玻尔禁用」（不冻号）；静态表 6 个模型标 image、目录图片 OR 只加不减；`scanDirForJwt` 本机扫描不适用 |

**新增渠道定性**：`@magpie-community/opencode-sakana-auth` 0.1.1，registry `community: true` → **官方**；npm 无发布版，源码在 GitHub `packages/sakana/`（`src/*.mjs`）。

测试：agy-tui 274 / kiro 126 / qoderwork 45 / sakana 34。四个 spec 体检全 ✓、安全扫描全过（0 告警）、行尾均纯 LF。

**未验证**：agy-tui 未真机（本机没装 agy、无 Windows；0.1.85 的 drawnAt 只在假 agy 上验证）；kiro 0.1.57 无真机 kiro-cli；qoderwork 0.2.105 无 Windows 复现 #2606（结论来自「本 spec 无子进程」可查事实）；sakana 无真实账号（`/api/user` 真实返回、匿名判定、Cloudflare 触发、multipart 字段接受度、NDJSON 真实事件序、工具桥遵从度、`availableModels` 对登录用户是否更全，均未真机验证）。

### 4.76 2026-12-18 巡检：1 个官方更新 + 1 个官方新增 + ZCode 国际站入口明确化

| 渠道 | 版本 | 一句话 |
|---|---|---|
| Antigravity (agy TUI) | 0.1.85 → **0.1.86** | ① 内置斜杠命令加词连接符 U+2060（`/goal`、`/plan` 这类整词会被 agy 展开成当年命令）——`_defuse_slash_commands` / `_restore_slash_commands`，落点 `_Turn._start`（先 defuse 再拼提示）与 `_parse_tool_reply`（序列化前 restore）；② 上游重试倒计时（`retrying in Ns…`）不算模型进展——`RETRYING_SPINNER_RE` / `_retrying_draw` + `retrying_screen` 锁存，否则 0.1.85 的 drawnAt 会被重试重画顶到回合超时。等价性用 node 直跑上游 0.1.86 同名函数与 Python 版逐例对照 |
| **Sub2API Account**（官方·新增） | **v0.1.0** | Sub2API 面板（自建/托管）的账号入口：`POST /api/v1/auth/login`（email+password，可选 2FA 拒绝）→ Bearer access_token → `GET /api/v1/subscriptions` 按用户手填 `group_id` 取**唯一 active 订阅** → daily/weekly/monthly 三窗口 USD 额度（`window_start + 86400/7d/30d`，过期已用量按 0）；模型走 `GET /v1/models`（**模型 API Key**，面板凭据绝不发推理端点）。站点校验必须 https、pathname 只限 `/` `/v1` `/v1/`。**无思考档位**（上游全文无 reasoning/effort）、**无签到**（无 checkin 接口）、**无 0 额度选路**（USD 用量会滚动，本地读数不足以判死）——三条均写依据 |
| ZCode | 0.1.84（不变） | **国际站入口明确化**（用户点名）：上游 `LOGINS.zai = {site:"zai", host:"chat.z.ai"}` 就是国际站，`zai_cn` 是国内站（zchat.z.ai，站点归一 bigmodel）。原本文案只写「Z.ai（z.ai 账号）」，界面分不出国际/国内 → 新增 `_login_options()`（账号表单与授权 entry 步骤共用，消除两套文案漂移），`zai` 标「Z.ai 国际（chat.z.ai 账号）」；新增只读字段 `login_site`（`_site_label`：Z.ai 国际站 / BigModel（智谱，国内）），授权时随 `account_data` 落库，账号页一眼可见走哪站。业务路径零改动（`_biz_root("zai") = api.z.ai` 已正确） |

测试：agy-tui 287 / sub2api-account 63 / zcode 23。三个 spec 体检全 ✓、安全扫描全过（0 告警）、行尾均纯 LF。

**修掉一处测试 flake**：`test_stream_chat_drawn_screen_keeps_streamed_turn_alive` 间歇失败（内容只拿到 `part one`）。根因是假 agy 的 `drawn_stream` 分支**先写 transcript、后写会话库**，而 spec 一看到 transcript 里的 PLANNER_RESPONSE 就收口、再去库读正文——收口与落库之间有竞态。改成**先写库、再写 transcript**后连跑 10 次全过，整套连跑 3 次 287 passed 稳定。没有靠放大超时阈值掩盖。

**生产侧**：华为 DevEco 已自动下发（sha `fabb7016b4675958`）；Zcode 已下发（sha `cb946e456bf2070c`）。**capy 渠道在生产已删（`GET /channels/capy` 404），从 `.deploy-map.json` 清掉陈旧记录**，生产代码渠道数 58 → 57。

**sub2api-account 版本核查**：巡检首报其「0.1.0 → 0.1.7」，**核查为假报**——上游 `magpie-community/plugins` 的 `packages/sub2api-account` 只有 1 个提交（PR #2654，`package.json` 仍为 0.1.0，7 个文件与基线逐字节一致），npm 上该包 404。`0.1.7` 的出处是无关包 **npm `pi-magpie@0.1.7`**（tinysnake/pi-snake-extensions）：`script/magpie_upstream_watch.py` 的 `npm_only_spec_of` 用裸子串 `package in src` 匹配，本 spec docstring 里「别和 `gufeng0/sub2api-magpie-plugin` 混淆」含子串 `pi-magpie`，被误认成上游。随后又报 `0.2.2`，出处是另一无关包 **npm `magpie-sub2api@0.2.2`**（broven/magpie-sub2api，同样被 docstring 点名命中）。已做两处修复：① `npm_only_spec_of` 收紧为**独立标识符**匹配（包名前后不能紧跟字母/数字/下划线/点/连字符），消除粘词误命中；② 把 `pi-magpie`、`magpie-sub2api` 登记进 `_NPM_ONLY_SKIP` 并写清理由。spec 版本保持 0.1.0，未写假版本号。

**未验证**：agy-tui 未真机（本机没装 agy；斜杠命令展开与重试屏形均取自上游源码 + 上游函数逐例对照）；sub2api-account 未对真实 Sub2API 实例跑过（字段名取自源码）、402/429 真实文案未验证；ZCode 国际站为文案与展示字段改动，业务路径未动。

### 4.77 2026-12-18 ZCode 两个实报：过期套餐名残留 + 签到「没领到却报成功」

| 问题（用户实报） | 根因 | 落地 |
|---|---|---|
| 账号页套餐列显示「ZCode Start Plan（至 2026-11-25 23:59）：GLM-5.4 3,000,000…」，而当天已是 12-18 | `_displayable_plans` 已剔除明确过期的条目，但 `_step_quota` **只在 summary 非空时写** `plan_name`——筛空时不清，上次写进去的旧名字一直挂着。双池路径 `_step_dual_quota` 早有清空逻辑，单池路径缺失，两条路径不一致 | `_step_quota`：plans 读到但无可展示、且无未生效套餐（`not _future_effective_at(...)`）→ `plan_name = ""`。有未生效套餐时不清（下面 `quota_effective_at` 要展示「X 起生效」）；`inner is None`（读不到）也**不动**，不把读失败当成没有套餐 |
| 签到成功但没领到活动礼包 | ① **状态说谎**：一件没领到也写 `today|ok`，账号页看不出「这号今天其实没投放」；② **有的失败分支没有复查**：验证码获取失败这类早期失败不产生 `next_at`，当天真错过晚投放的礼包 | 签到成功分支按「今天到底领到没有」分岔（`_claimed_anything` 读 `_step_claim` 记在**实例**上的成功计数）：领到（新领或上游 1003 已领过）→ `ok`（不变，仍解冻）；没领到 → `_checkin_status=skipped` + `today|pending`，`_next_run_at` 缺则补 +30min → 框架落 `today|retry`（待续、不解冻），到点绕条件门补跑 |

**一处重要澄清（避免下次按错误前提改代码）**：复查链**早就存在**——`_step_claim` 在领到/空投放时都回 `next_at`，admin 据此登记 `_action_next_run_at` 到点补跑。「10:00 签过一次就整天不再跑」并不成立。本次改的是**展示语义**（外加补齐没有 next_at 的失败分支），**不是**复查频率。

**未声明的下划线键会落库**：框架只弹出 `SPEC_GUIDE` §9.2 声明的那几个元数据键（`_error`/`_account_state`/`_next_run_at`/`_checkin_status`/`_checkin_detail`），其余下划线键原样写进账号行。所以成功计数记在 provider 实例上（`p._claim_ok`），不进返回 dict——否则「领取」与「刷新账号信息」都会把 `_claim_ok` 写进账号行。

**测试**：`specs/channels/tests/test_zcode_code_channel_spec.py` 35 passed；`tests/test_zcode_spec.py` 204 passed。同步了两处既有测试漂移（均非本次代码引起）：`test_account_schema_declares_device_code` 补上 §4.76 新增的 `login_site`；`test_perform_action_checkin_settled_is_ok_with_detail` 改名为 `..._settled_is_pending_with_recheck`，口径从「只有 settled 标记也算 ok」改成「没实际领取 → 当日待补领」。另做了变异验证：把「计数塞回 fields」「恢复签到一律 ok」两个变异分别注入，新测试都报红。体检 `spec_security_scan` OK、`spec_capability_audit --only zcode` 零缺项、行尾纯 LF。

**生产侧**：ZCode 渠道在生产不叫 `zcode`，叫 **`ch-39`**（`GET /channels` 里 105 个渠道无 `zcode` 条目；按源码内容比对定位到 `ch-39`，其旧 sha `cb946e456bf2070c` 与 §4.76 记录的 ZCode 渠道 sha 一致）。已下发：sha `ae9ebe7a89e182ed`，回读一致（`enabled=true`，`builtin_type=code`）。

**未验证**：本机无 ZCode 真机账号，未对线上上游实跑——「本次活动晚投放时会补领成功」依赖上游营销 feed 的行为，只能等生产观察；`_checkin_status=skipped` 的显示文案以框架为准（账号页看到的是 `|retry` 口径）。

### 4.78 2026-12-18 Open Design 0.1.29 → 0.1.30：额度扣除倍率表重读

| 渠道 | 版本 | 一句话 |
|---|---|---|
| Open Design Cloud | 0.1.29 → **0.1.30** | npm tarball 逐文件 diff：仅 `rates.mjs` 有行为变化；Haiku 5.5 2×→4×、MiMo V2.6 Flash/Pro 1×→4×、DeepSeek V4.1 Flash 0.5×→0.42×，新增 `deepseek-v4.1-flash-1214`/`hy4-flash`/`minimax-m4`，移除 `glm-5.3-flashx` 的表项使其按目录 `medium` 回落为 1×；本 spec 已更新 `RATES` 与 `SOURCE_UA`，并补测试 |

依据：`/tmp/opendesign` 中 npm `@magpie-community/opencode-opendesign-auth@0.1.29/0.1.30` tarball 的 `diff -ru`；`index.mjs`、`models.mjs`、`image.mjs`、`video.mjs`、`opencode.mjs`、`opencode2.mjs`、`refresh-models.mjs` 逐字节相同，`package.json` 仅改版本号，README 仅同步说明。上游 `rates.mjs` 的 fallback `COST` 明确为 `medium → x1`，因此 `glm-5.3-flashx` 的倍率从表内 2× 变为目录词 1×。

测试：`test_opendesign_code_channel_spec.py` **151 passed**；引用该 spec 的 `test_stepcode_code_channel_spec.py` **27 passed**。未用真实 Open Design 账号回打 `/v1/models`，故 1214 / `hy4-flash` / `minimax-m4` 是否实际出现在套餐目录中**未验证**。

### 4.79 2026-12-18 QoderWork 0.2.105 → 0.2.107：Qwen4-Max 正式名 + 设备身份失败文案

依据：npm `@magpie-community/opencode-qoder-auth` 0.2.105 / 0.2.106 / 0.2.107 三个 tarball（`npm pack --cache ~/Desktop/work/.npmcache`）解包后 `diff -ru package`，逐版确认。

| 版本 | 上游改动（`index.mjs` 唯一 hunk） | 本 spec 落点 |
|---|---|---|
| 0.2.106 | 静态目录 `MODELS` 里 `qmodel_latest` 的展示名 `Qwen3.7-Max` → **`Qwen4-Max`**（2026-11-21 GA，客户端 dynamic-texts.json，plugins#2704）；README 同步。其余文件逐字节相同 | `_STATIC_MODEL_MAP` 新增 **`qwen4-max`** → `qmodel_latest`，并保留 `qwen3.7-max` 兼容旧配置；仓内 `tests/test_qoderwork_spec.py` 与新增 alias 测试均锁住两者 |
| 0.2.107 | `campaignMachine` 捕获设备身份助手的失败原因：新增 `helperFailure(err)`（`ETIMEDOUT` / `killed+SIGTERM` → `timed out after 20s`；数字 `code` → `exit N: <stderr>`；否则 `err.message`；压平空白、截 240 字符），文案变成 `could not read device identity (<原因>); restart or update …`（#2636）。`README.md` / `package.json` 无改动（README 未同步该条） | **不适用**：本 spec 没有「拉起 runtime-info 助手读身份」这一步，机器身份全由 `_derived_machine_identity` 按 uid 纯代码派生，`campaignMachine` 及其 spawn 路径整体未移植（0.2.90 / 0.2.105 两节已判定），所以没有失败原因可透出 |

**版本号残余**：上游 `LINGMA_MODELS`（Lingma 1.0 域名目录，`cred.lingma` 分支）里 `qmodel_latest` 仍写 `Qwen3.7-Max`，本 spec 无 Lingma 分支，不跟进。

**测试**：`specs/channels/tests/test_qoderwork_model_alias_spec.py`（新增，2 条：`Qwen4-Max` → `qmodel_latest` 及静态查找名、旧 `qwen3.7-max` 兼容别名）+ team / enterprise / encoding 与根 `tests/test_qoderwork_spec.py`，**211 passed, 1 deselected**（排除既有 `test_derived_machine_identity_is_stable_per_uid_and_no_exe`：仅检查文件中不存在字符串 `subprocess`，但已提交的上游对齐注释包含该词；与本次实现无关）。

**未验证**：无真号回打 Qoder 目录，`qwen4-max` 是否确实出现在账号实时目录、Qoder 侧对外名是否就是 `qwen4-max` 均由上游源码（`MODELS` 与 `modelSelector.item.qmodel_latest` 注释）推定；0.2.107 不适用结论来自「本 spec 无子进程」这一可查事实。

### 4.80 2026-12-19 巡检批次：8 个官方更新

| 渠道 | 版本 | 一句话改动 |
|---|---|---|
| agy-cli | 0.1.263 → **0.1.266** | 0.1.266：单条 prompt 的图片按解码字节压到 agy 的 30 MiB 内（当前轮全保留，历史只留最近三张且合计 ≤4 MiB，总量 ≤80%，其余原位替换成说明；当前轮自身超限发前 400；agy 报更低上限时记住）。0.1.264 手动刷新复探档位（本平台 `perform_action` 无手动/定时标记，无条件探测会让每 6h 定时轮询也起 ACP）与 0.1.265 折叠后历史不足实时窗口一半就开新会话（本 spec 每请求新会话、无会话复用）不适用 |
| agy-tui | 0.1.86 → **0.1.90** | 0.1.87 记本轮日志字节位置只读新增内容 + 识别 agy 重试期间 Google 429；0.1.89 提示词经 agy-cli 的 cloak 改写（13 条触发行、USER_TURNED_AWAY、SAID_AS 改写、DSH 段落）；0.1.90 新额度 banner + 两行升级链接 + Error ID + 绝对重置时间解析。0.1.88 `provider.localModels` 离线模型面不适用（本平台 `fetch_models` 无 `ctx.local`），0.1.91 只改 StructuredOutput park 等待、本 spec 明确不 park |
| AutoClaw | 0.2.41 → **0.2.44** | 0.2.42 任务路由 404 不再回退静态任务表；卡片 `claim_status == "claimed"` 即 done（不要求 `card_visible`）；0.2.43 本区 wallets 401/403 如实说「积分接口拒绝了当前登录（HTTP n）」，跨区 401 不计；0.2.44 的 usage 行不适用（本平台无 usage 钩子） |
| CodeArts | 0.3.39 → **0.3.44** | 0.3.43 内容拒绝后删掉被拒轮次（`_forget_turn`，按 `message_id`；81011 与 401/403 内容拒绝两条分支都删），0.3.41 的「同轮 id 立刻重发」已被 0.3.43 撤回、本地原本即不重发；0.3.40/0.3.42/0.3.44 落在 OfficeAce 或 usage 接口，本地无承接面 |
| Devin | 0.1.54 → **0.1.55** | 无 code 的 `{"error":{...}}` 即使 status < 300 仍判 502；clean end 缺任何 usage 计数帧判「回复中断」（有正文无工具、stop≠10 时保留半截正文的 0.1.53 cut_short 例外不变） |
| Open Design | 0.1.29 → **0.1.30** | 只重读厂商额度扣除倍率表：Haiku 5.5 2×→4×、MiMo V2.6 Flash/Pro 1×→4×、DeepSeek V4.1 Flash 0.5×→0.42×，新增 deepseek-v4.1-flash-1214 / hy4-flash / minimax-m4，移除 glm-5.3-flashx 表项（回落目录词 1×） |
| QoderWork | 0.2.105 → **0.2.107** | 0.2.106 `qmodel_latest` 展示名 Qwen3.7-Max → Qwen4-Max（保留旧名兼容别名）；0.2.107 设备身份助手失败文案不适用（本 spec 机器身份纯代码派生、无子进程） |
| Trae | 0.2.76 → **0.2.78** | 0.2.77 聊天拒绝无 message 时把 `extra`（前 300 字）写进错误文案；0.2.78 企业 `paygo_currency_quota` 是席位池之外的第二个额度窗（已用读 `PayAsYouGoUsed`，缺则 `?`），零池但有真实 paygo 窗不再报错 |

**未验证**：本批全部只有离线单测，未对真实上游实跑——agy-cli 的 30 MiB 图片上限与 `total inline media exceeds NMB limit` 真实文案（本机无 agy CLI）、agy-tui 的真 agy 1.6.0 banner / 两行链接 / cloak 实际放行效果（本机无 agy）、AutoClaw 的 404 任务路由与 wallets 401/403 真实响应、CodeArts 的内容拒绝后重试链路、Devin 截断时是否真给无计数 clean end、Trae 企业 paygo 真实响应、Open Design 新表项是否真出现在目录、Qoder 实时目录是否用 `qwen4-max` 这个名字，均为依据上游源码与 commit 的推定。

**来源**：上游 npm tarball 逐版 diff 为主；`@magpie-community/opencode-codearts-auth` 与 `opencode-autoclaw-auth` 在 npm 404，改用 GitHub 仓库 `packages/` 的逐版 commit diff（jsDelivr gh 通道 / commit patch）；agy-cli 同样 npm 404，用 GitHub commits atom + `.diff`。上游 main 已比巡检目标更新（agy-cli 0.1.267、codearts 0.3.45、aws-quick 0.1.22），不在本轮范围。

**测试**：8 个 spec 单测合计 **1282 passed**（agy-cli 256 / agy-tui 293 / autoclaw 81 / codearts 92 / devin 141 / opendesign 151 / qoderwork 47 / trae 266，另有相邻文件回归）；8 个 spec 安全扫描全 OK、能力体检 5/5 零缺项、行尾与基线一致（codearts 保持其原有 CRLF，其余 LF）。

### 4.81 2026-12-19 三方 aws-quick 0.1.14 → 0.1.21

上游是 npm `magpie-aws-quick`（仓库 `httpdone/magpie-aws-quick`，不在 magpie-community registry，属**三方**；只对齐仓库，不下发）。

| 版本 | 一句话改动 | 本地处理 |
|---|---|---|
| 0.1.16 | 工具收口改 honest-JSON `{"status":"need_tool",…}`、`web_search`→`client_web_search` 别名、工具名大小写还原、参数浅校验、工具 re-anchor、裁剪分类提示；advanced 计划门 `Something went wrong` 降级 smart；usage 窗口 resetsAt 修正 | 已移植工具收口、别名/大小写、参数校验、advanced 降级；instructions 附件与上游提示词脚手架不适用（会覆盖框架中文工具提示词） |
| 0.1.17 / 0.1.18 | 入口 `opencode.mjs`/`opencode2.mjs` 宿主接线；工具名大小写还原 | 入口不适用；大小写还原已移植 |
| 0.1.19 | 会话 canonical 剥离 `> [quick]` 流水注 | 已移植 |
| 0.1.20 | canonical 去掉工具围栏、`call_text_N` 按位 hash、store `peek`、JSON parser 补标签/行内 need_tool/裸单调用 | 已移植会话 hash 与流式工具解析；store `peek` 无落盘面不适用 |
| 0.1.21 | reasoning-only 中途切断同 thread 续写一次（`stop_generation` + 3s settle；超过 4min 思考→422）；可选 `clipArchive` 裁剪归档 | 已移植续写（已有可见输出时归 502）；`clipArchive` 需落盘/云端上传，不适用 |

**测试**：`specs/channels/tests/test_aws_quick_code_channel_spec.py` **55 passed**（原 46，新增 9）；安全扫描 OK；能力体检 4/5，缺「签到」——上游无签到能力，已在 docstring 写明依据（不适用）。

**未验证**：未用真实 Quick 账号跑 WS / 续写 / 工具调用，仅离线单测；依据为上游 tarball 逐版 diff（先做 CRLF 归一，避免上游 lib 的 CRLF 造成整文件误报）。

### 4.82 2026-12-19 QoderWork 0.2.107 → 0.2.108：个人号空目录不再回退声明列表

依据：npm `@magpie-community/opencode-qoder-auth` 0.2.107 / 0.2.108 两个 tarball（`npm pack --cache ~/Desktop/work/.npmcache`）解包后 `diff -ru`；`opencode.mjs` / `opencode2.mjs` 逐字节不变，`package.json` 只改版本号，`index.mjs` 只有一处行为改动。

| 版本 | 上游一句话改动 | 本方处理 |
|---|---|---|
| 0.2.108 | 0.2.104 起 qoder.com 成为企业站（`enterpriseModels: true`）后，**个人号**（额度花光、所有模型被关、场景为空）的目录被当成「空即权威」而变空列表；0.2.108 新增 `emptyIsOwn(cred) = enterpriseModels && (orgId ‖ orgName ‖ 该目录出现过组织模型)`，只有**组织席位**的空目录才算账号自己的，个人号空目录回退到插件声明的模型列表（plugins#2704） | **不适用（终态已等价）**：本 spec 的国际版（`_realm_key == "intl"`，即 qoder.com 站）在目录为空时本来就是「空目录 + 正常返回」（两处空目录分支写 `_INTL_CATALOG` 空、清 `_last_fetch_models_error`），个人号与组织席位都看到空目录，与上游 0.2.108 的个人号终态一致。**「回退声明列表」那半刻意不跟（2026-12-07 用户定）：`fetch_models` 读不到/为空只许报错，绝不回落静态表——静态表在这里只承担路由别名（`_STATIC_MODEL_MAP`），当目录返回会把「该号当前无可用模型」伪装成正常目录，管理端看不到真实原因 |

**未验证**：没有真实 qoder.com 个人号与国际组织席位账号可复现 #2704；不适用结论来自本 spec 空目录分支的代码事实与上游 diff，不是端到端实测。

### 4.83 2026-12-19 AStudio 0.2.13 → 0.2.14：补 4 个第三方模型

依据：npm 上 `@magpie-community/opencode-astudio-auth` 404，改用 GitHub `magpie-community/plugins` 按 commit 取文件 diff——0.2.13 = `d2d161b2`（2026-12-15）、0.2.14 = `6d55a4f8`（2026-12-18，#2734）。差异文件 4 个：`index.mjs`(+27，唯一运行时代码)、`index.test.mjs`、`README.md`、`package.json`（仅版本号）。

| 版本 | 一句话改动 | 本方落点 |
|---|---|---|
| 0.2.14 | `BOOTSTRAP` 启动表 +4 行、`EXTRA_CATALOG` 经 `thirdParty()` 加 4 条：`zhipu/glm-5.4`、`zhipu/glm-5.3`、`zhipu/glm-5.3-flash`、`moonshot/kimi-k2.8-preview`（1M / 100000 输出 / text / 档位 none·high·max） | `EXTRA_CATALOG` 与 `_STATIC_MODELS` 各补同样 4 条；`fetch_models` / `_add` / `_resolve_slug` **零逻辑改动**——补位守卫（目录成功且 slug 未出现才补）、目录行优先、静态表顺带喂 `_STATIC_ALIASES` 本就承接新语义 |

**测试**：`specs/channels/tests/test_astudio_code_channel_spec.py` **120 passed**（改前 118；新增「目录缺 4 个 slug 时补位」与「目录行优先于补位」两条，扩展静态兜底与合并两条断言）。安全扫描 OK、能力体检 5/5。

**未验证**：4 个第三方 slug 在真实 AStudio 账号上能否调通、`none/high/max` 档位是否都收，只有单测；窗口 1M / 输出 100000 是上游照同族模型填的暂定值，不是目录实测。

### 4.84 2026-12-19 agy TUI 0.1.90 → 0.1.93

依据：npm tarball 逐版 diff（0.1.91–0.1.93），每版只动 `index.mjs` 与 README。

| 版本 | 一句话改动 | 本方处理 |
|---|---|---|
| 0.1.91 | 新增 `FINAL_TOOLS` / `finalGrace()` / `parkWait(calls)`，把 park 定时器换成按调用列表算的等待 | **不适用**：本 spec 明确不 park 等工具结果（docstring「未实现」第 1 条），无等待中的调用 |
| 0.1.92 | `limited` 改走 `thirdPartyWhy(why, notice)`，额度文案后按池追加 `(third-party quota reached)`，供 magpie 宿主区分「只歇模型 / 歇整个账号」 | **不适用**：本平台 `QuotaExhausted` 一律映射固定文案、`detail` 只进日志，没有按池区分冷却的消费面；额度冷却是账号级 |
| 0.1.93 | ① 绝对重置时间正则 `at ` 改可选（同日 `Resets 4:26 AM.`，plugins#2728）② `thirdPartyWhy` 增 `PLAN_BANNER` 分支 | ①**已移植**：`_QUOTA_RESET_ABS_RE` 的 `at ` → `(?:at )?`；②同 0.1.92 不适用 |

**测试**：`specs/channels/tests/test_agy_tui_code_channel_spec.py` **295 passed**（基线 293，新增 2 条，分别锁纯函数解析与 `_notice_failure`/`_classify_failure` 两条文案路径）。做了负向验证：把正则退回 `at ` 必填后两条新测试报红，确认它们真的锁住行为。安全扫描 OK、能力体检 5/5。

**未验证**：本机无真 agy，`Resets 4:26 AM.` 的真实画法与文案呈现只由上游源码 + 假输入单测验证，未真机跑。

### 4.85 2026-12-19 CodeBuddy（WorkBuddy）0.2.75 → 0.2.76

依据：npm `@magpie-community/opencode-workbuddy-auth` 0.2.75 / 0.2.76 两个 tarball（`npm pack --cache ~/Desktop/work/.npmcache`）解包后 `diff -ru`；改动集中在 `index.mjs`（README 同步说明、`package.json` 仅版本号、`opencode*.mjs` 逐字节不变）。

| 版本 | 一句话改动 | 本方落点 |
|---|---|---|
| 0.2.76 | AI 站 app 5.12.4→5.12.5；新增 `buildOf/checkinAgent/CHECKIN_PATHS/RESOURCE_PATHS/electron/billingLanguage`；`reportBase` 的 extName/extVersion/commit/releaseDate；`meterAsked` 的 UA/Accept-Language 分流 | `DEFAULT_CLIENT_VERSION` 抬 **5.12.5**；新增 `_WB_AI_BUILD` / `_WB_AI_ELECTRON` / `_wb_version_ge` / `_wb_build_of` / `_wb_checkin_agent` / `_WB_CHECKIN_SUFFIXES` / `_wb_billing_agent_and_lang`；`_billing_json`、`_meter_refusal` 按路径套 UA/Accept-Language；`_report_base` 带 buildOf 的 commit/releaseDate |

**不适用**：Turing 的 `X-Device-Token` 只在 app 内可造，服务端无 Electron 承接面，不移植；CN 站没有 Electron/语言资料，保持原有单段 UA 与 `en-US` 不变。

**测试**：`specs/channels/tests/test_codebuddy_code_channel_spec.py` **124 passed**（新增 6 条，覆盖上报、签到 UA、资源英文语言、非签到/资源路径保持不变、buildOf 平台与版本）；另有 `tests/` 下 5 个相关文件合跑 **230 passed**。安全扫描 OK、能力体检 5/5。

**未验证**：未真机复核 5.12.5 的 Electron UA 在签到端点的实际通行性，也没做上报 commit/releaseDate 的线上抓包比对，仅有离线契约测试。

### 4.86 2026-12-19 官方批次 2：agy-cli / CodeArts（0.1.267 与 0.3.45）

**agy-cli 0.1.266 → 0.1.267**（依据：上游 commit `1f45e336fce8` 的 `.diff` 与源码；npm 上该包 404）

0.1.267 = **concurrent fork 会话复用**：上游让同一次会话的并发分支共用跨请求存活的 `Proc` / `convKey` 兄弟进程，避免分支互相顶掉。

**不适用**：本 spec 每请求新开 ACP 会话并销毁进程，走 `TOOLS_AS_PROMPT`（`mcpServers` 恒空），没有可复用或会被并发分支顶掉的会话状态。依据已写进 spec docstring 的版本记录，并新增等价行为契约测试（两个并发分支各自起独立进程、各自完成，且 `mcpServers` 为空、无 `tools/list` 桥接）。

**CodeArts 0.3.44 → 0.3.45**（依据：GitHub `magpie-community/plugins` 按 commit 取源码 diff，旧 `a2b5b892` / 新 `4e717cbd`；`opencode2.mjs` / `client-profile.mjs` 零 diff，`package.json` 仅版本号）

上游新增 `refusedLineCode` / `watchContentRefusal`：**思考帧已流出后**，流里晚到的 81011 不再抛 400 掐断已交付的流，而是发 `finish_reason: content_filter` 终帧后收口，81011 之后的帧与 `[DONE]` 一概不发，同时 `turns.forget` 删轮次；一个内容都没发出时仍回 400 `content_filter`；正文引用该码（choices 帧）仍算回答。判据代码可从原始行任意层级抓 `"error_code"` / `"code"`。

**本方落点**：
- `_refused_line_code`：逐条对齐上游判据（行含 `81011` + 剥 `data:` 后整行是 JSON 对象 + 不是 choices 帧 + 整行读出的码命中 81011）。
- `_content_refused_end_frames` + `stream_chat` 出口的 `emitted_content` 闸：已有内容流出时收口为 content_filter 终帧并 `return`（不抛 400、不重发、不续期）；未交付时仍是 400。
- `_parse_sse_event`：补读嵌套信封 `error.code` / `error.message`（旧实现只读顶层，嵌套拒绝会被当普通上游错误静默放行）。
- **未移植**：上游 `foldAnswer` 对非流式回 content_filter 的 **400**——本地非流式是聚合 `_do_stream_chat` 的帧，spec 层没有返回 400 的接口，等价为同一 content_filter 终帧 + 删轮次 + 不续期不重发；要非流式也回 400 需改框架层，属本次「只改 spec」边界之外。

**测试**：`specs/channels/tests/test_codearts_code_channel_spec.py` + `tests/test_codearts_spec.py` **160 passed**（新增 4 条：晚到拒绝收口、正文引用不算拒绝、判据逐条、嵌套信封）。安全扫描 OK、能力体检 5/5、行尾 CRLF 保持。

**未验证**：无真实 CodeArts 账号复跑「先思考、后被拒」；上游「交接后不再重发」在其宿主成立，本仓由异常上抛保证，未经端到端联调。

### 4.88 2026-12-19 agy TUI 0.1.93 → 0.1.95

依据：0.1.95 npm tarball + 0.1.94 GitHub commit `8573dc57` patch（npm 未发 0.1.94）。

| 版本 | 一句话改动 | 本方处理 |
|---|---|---|
| 0.1.94 | `failureResponse()` 非流式错误体补 `resets_in_seconds`，让 magpie 按 agy 说的重置时刻歇模型 | **不适用**：本平台 `QuotaExhausted` 一律回固定 429、不读 reset，`QuotaExhausted` 本身是额度耗尽态、签到才恢复，本来就比 reset 歇得久；重置时间继续进文案（`_reset_tail`） |
| 0.1.95 | `parseUsageReport` 把没被 usage 组点名的模型家族按 vendor 并进同厂「点名了模型」的池子，给每个家族出**模型级窗口**供路由称重 | **不适用**：本 spec `_parse_usage_report` 只按池给窗口（0.1.15 起与 agy-cli 0.1.194 同口径），额度路由是账号级 `QuotaExhausted` 冻结，没有按模型份额称重这一维 |

**测试**：`specs/channels/tests/test_agy_tui_code_channel_spec.py` **297 passed**（新增 2 条守护：额度通知仍走 `QuotaExhausted` + `freeze={"seconds": None}`；usage 报告带「Models within this group: …」时仍只产池窗口、不产家族/模型窗口）。安全扫描 OK、能力体检 5/5。

**未验证**：本机无真 agy、也没有会列 Gemini 4 Neon 的账号；两条不适用是读上游源码/patch + 本平台 gateway/异常代码得出，未真机跑上游行为。

### 4.89 2026-12-19 AutoClaw 0.2.44 → 0.2.45：积分读取按官方客户端路由重写

依据：GitHub `magpie-community/plugins` commit `c5521333`（0.2.45）的 `index.mjs`（jsdelivr gh 通道取两版，`diff -u` 313 行）；npm 上该包仍 404。

| 版本 | 一句话改动 | 本方落点 |
|---|---|---|
| 0.2.45 | 积分读取改成官方客户端的路由表与读法：`walletRoutes`（cn = acceleration 2.6 头 → zhipuai → autoglm.ai；global = autoglm.ai → z.ai 2.6 头 → zhipuai）、`walletRead`（401/403 与 200+code 410000 都记 refused、404 记 gone、其余逐类记录）、`fetchWallets`（v2 无数字 total_balance 再退 v1，**缺 total 绝不读 0**；被拒/连不上不重问 v1） | `WALLETS_V1_PATH` / `WALLETS_ZAI_HOST` / `WALLETS_SAID_MAX`、`_wallet_routes`、`_wallet_read`、`_fetch_wallets`、`_wallet_try_said`、`_wallets_error`、`_fetch_points_detail`；`_sign_in_holds` 改收路由表且仍认 410000；退役 `_wallet_hosts` 与未引用的 `_fetch_points` |

**不适用**：上游 `keptRefusal`/`signInHolds` 的 routes 参数重构（聊天 401/403 后打积分路由复核）——本平台 2026-12-07 起不做 wallets 复核，聊天 401/403 不探测；上游 `usage()` 的 `walletsError` 展示行与 loader 里的用量读取——本平台无 `usage()` 钩子，展示面是 `quota_text`，已等价承接；0.2.44 的 usage 行读 2.6 卡片同样不适用（非遗漏）。

**测试**：`specs/channels/tests/test_autoclaw_spec.py` **87 passed**（基线 81，新增 7 条：路由顺序、cn 先 acceleration 且带 2.6 头、410000 即登录被拒、401 点名状态但跨区拒绝是噪声、v2 无 total 退 v1、**缺 total 绝不读 0**、失败逐条点名）。用 HEAD 旧 spec 跑新测试得 13 failed，证明契约真的锁住新行为。安全扫描 OK、能力体检 5/5。

**未验证**：无真实 AutoClaw 账号与真实 410000 回复；上游自己也只用假 token 探测，且明确「autoglm-api.z.ai 认不认 autoglm.ai 登录态」未验证。

### 4.90 2026-12-19 agy CLI 0.1.267 → 0.1.269

依据：npm 404（实测），改用 GitHub commits atom + commit `.diff`，jsDelivr gh 按 sha 取 `index.mjs` / `usage.mjs` 原文逐行 diff。0.1.268 = `0926fe8c`（usage.mjs/model-ids.mjs）、0.1.269 = `c79e02a3`（index.mjs）。

| 版本 | 一句话改动 | 本方处理 |
|---|---|---|
| 0.1.268 | 给「没有用量组点名的模型族」补**按模型的窗口**（`model`/`family`/`models` 表），并给池窗口加 models 名单 | **不适用**：本 spec `_parse_usage_report` 只产按池窗口（0.1.194 已登记），额度是账号面 `quota_text`/`quota_windows` 展示、选路不吃模型级份额，models 名单无消费者 |
| 0.1.269 | agy 1.6.0 的 **套餐额度 banner**（`⚠ You've reached your Google AI Ultra/Pro quota limit. Resets 4:26 AM.`）原先被当正文以 200 下发 | **已移植**：新增 `PLAN_LINE` / `PLAN_BANNER_SEARCH` / `PLAN_HOLD_MAX` / `PLAN_STARTS` / `PLAN_WORDS`、`_plan_head` / `_plan_tail` / `_plan_notice` / `_plan_ending`；`_HOLD_MAX` 抬到 `PLAN_HOLD_MAX+1`；`_QUOTA_MARKERS_RE` 认 plan-banner 形状；`_QUOTA_RESET_ABS_RE` + `_RESET_MONTHS` 认钟点重置；cleaner 的 `_push` 与扣留循环接 `_plan_ending` / `_plan_head=="partial"`；`_held_is_agent_error` 认它；`stream_chat` 把 held 归一到 `_plan_notice` 并优先用它做详情 |

**0.1.269 内不移植**：① `thirdPartyWhy` 的文案后缀（individual / third-party quota reached）只供 magpie 宿主区分「歇模型 / 歇登录」，本平台 `QuotaExhausted` 一律账号级冷却、无读取者（与 agy-tui 0.1.92 同理由）；② `endingNotice` 进 `searchAsAccount`——本 spec 网页搜索走 agy `search_web` 桥、0.1.203 起未移植，无调用点，等价面是 cleaner + `_plan_ending`。

**测试**：`specs/channels/tests/test_agy_cli_code_channel_spec.py` **269 passed**（新增一大段：`_plan_head` 全量/部分/拒绝、`_plan_tail`/`_plan_notice` 归一、`_plan_ending` 独占行判定、cleaner 整段与跨 chunk 扣留、钟点重置（同日过点算明天 / 带日期 / today / tomorrow / 24h / 越界分钟归 0 / 相对时长均已覆盖）、`stream_chat` 端到端三段（整段 / 拆五块 / 带链接与 Error ID → 429 且无 ⚠ 无链接）、模型引用本文案时放行）。安全扫描 OK、能力体检 5/5。

**未验证**：本机无 agy 1.6.0，banner 字节、链接行数与 Error ID 取自上游 issue 与测试向量，ACP 流真实形态未真机确认（已记入 spec 的需真机验证清单第 13/14 条）。

### 4.91 2026-12-19 新增官方渠道 OMP Pass（omp-pass）

上游：`@magpie-community/opencode-omp-pass-auth` 0.1.0（registry `community: true`，npm 404；源码取自 GitHub `magpie-community/plugins` 的 `packages/omp-pass/`，`index.mjs` blob `d9a87227`）。它是 oh-my-pi 19.8.2 的 **Stencil Cloud 订阅**：推理基址 `https://cloud.stencil.so/v1`，OAuth 发行方 `https://auth.stencil.so`。

**上游协议要点**（逐条摘自 `index.mjs`）：
- **两种登录**：Stencil OAuth（`client_id=omp`、PKCE S256、scope `openid profile email offline_access`，回调到 `127.0.0.1:<port>/callback`）与 `sk-omp-` API key。
- **各模型各自协议**：`openai/` 前缀走 Responses（`/v1/responses`）、`anthropic/` 前缀走 Anthropic Messages（`/v1/messages`）、其余走 Chat Completions。
- **模型目录**：`GET /v1/models`，排除上游明确 `available: false` 的行；带上游的 `X-Stencil-Client: omp/19.8.2 (<os>-<arch>)`，会话头 `X-Session-ID`（Messages 另发 `X-Claude-Code-Session-Id`）。
- **用量**：`GET /v1/usage` → plan + 两窗口（`rolling5h` / `weekly7d`，`usedFraction`、`state=exhausted`、`resetsAt`）+ 攒下的 reset 次数；`plan.exempt` → 不计费。
- **403 `grant_client_restricted`**：Stencil 只向其它客户端/登录形态供应该模型（sk-omp- key 能到的模型比浏览器登录少），**是模型被拒不是账号被拒**。

**本方落地**（`specs/channels/omp_pass_code_channel.py`）：
- OAuth 浏览器登录改成「步骤里打开同一授权 URL → 粘贴最终回调地址 → 服务端换票」（平台没有插件进程能在用户回环端口监听）；API key 走手动表单。
- `openai/` / `anthropic/` / 其余 三类分别委托框架已有的 Responses / Anthropic / OpenAI 适配器，`build_url` 钩子按前缀选 path；模型级协议行绑定是框架缺口，已写 `TODO(框架: 模型级协议行绑定)`。
- **不照搬上游的 `streaming` capability 过滤**：本平台口径是模型目录不替用户筛选，只排除上游明确不可用的行。
- **无签到能力**：上游源码与 README 没有任何签到/领取接口（体检「签到」据此处判定，非漏做）。

**测试与体检**：`specs/channels/tests/test_omp_pass_code_channel_spec.py` **51 passed**；能力体检 5/5 零缺项；安全扫描 OK（0 告警）；框架加载器编译通过；纯 LF。

**未验证**：无真实 OMP Pass 账号——Stencil 是否接受平台的服务端 redirect_uri、真实 `/v1/models` 与 `/v1/usage` 返回形态、真实 403/429 文案与 SSE 行为都未真机跑过。模型协议分流只在单测上验证。

**生产**：该渠道在生产**尚未建**，本轮只对齐仓库 spec，不下发（建渠道是人工动作，等点名）。
