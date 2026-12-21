# 签到接入「人工人际验证」：调查结论与落地方案

状态：**调查完成，方案待拍板**（2026-12-20）。上一版同日早些时候的推测已被下面的一手证据替换。

## 1. CDP 调试后的真实链路（一手取证）

### 1.1 网页 bundle（官方前端）

从 `https://www.xiaohuanxiong.com/work` 的 Next.js chunk 读出领取的状态机（`main-app-*.js` 模块 48294、`6150-*.js` 模块 94931/99349）：

| 步骤 | 接口 / 动作 | 要点 |
|---|---|---|
| ① 资质 | `GET /api/web/office/v3/setting_info` → `data.daily_point_claim = {enabled, status, points, business_date_timestamp}` | 只读，只回答「今天这笔能不能领」 |
| ② 准备 | `POST /api/web/points/v2/daily-claim/prepare` | 返回 `{claim_token, points}`，两者无效前端即报 invalid |
| ③ 人机验证 | Aliyun Captcha 2.0，`SceneId = 1pkmy0x3`、`prefix = 1pkmy0x3`、`mode=popup`、`language=cn` | 回执 `captchaVerifyParam` 只在浏览器里由 SDK 生成 |
| ④ 领取 | `POST /api/web/points/v2/daily-claim`，body `{claim_token, captcha_param}` | 成功条件：`status == claimed` 且 `granted_points`/`available_points` 是数字，否则抛「未确认」 |
| ⑤ 收尾 | 重新拉 setting_info + 账单 | 前端 5s 后自动刷新 |

错误码：`1000204` = 资质/准备失效（重拉 setting_info）；`1000206` = 验证码失败（**保留 claim_token，原地重试**）；其它 = 失败。

### 1.2 验证码 Scene 可用性（无头 Chrome + Playwright，未碰你的浏览器）

用 `playwright-core`（`channel: chrome`，headless，临时 profile）加载官方 `AliyunCaptcha.js`，显式初始化 `1pkmy0x3`：

```
POST https://1pkmy0x3.captcha-open.aliyuncs.com/
  -> {"Code":"IllegalUserTag","Message":"Bad request. The userTag is invalid."}
  -> onError {code:"INIT_FAIL"}
```

结论：**Scene 只能由已登录的小浣熊页面持有 userTag 后初始化**，第三方页面直接初始化会被服务端拒。所以「在我们自己的面板里挂一个阿里滑块，再拿回执去上游领」这条路走不通，必须落回**真实的小浣熊页面**。

### 1.3 上游插件把这个需求解成了什么（`magpie-raccoon-auth` 0.9.3，npm 实拉）

> 插件**永不**调 `prepare` / `daily-claim`：`captcha_param` 只有真实浏览器会话能给出。需要自动领取时，由浏览器自动化在真实页面里点（作者本机脚本 `~/.raccoon-claim/claim.mjs`，每天定时跑）。

即：上游走的正是「真实浏览器页面里点 + 人机验证」，只是那层人工交互留给了作者自己。另外它明确在 setting_info 上**刻意不带**桌面端 client 头，因为带头反而是风控信号。

## 2. 现网现状（2026-12-20 从生产 API 读 ch-48）

| 账号 | 今日签到状态 | 说明 |
|---|---|---|
| 18\*\*\* | `2026-12-20|retry` | `claimable`，旧文案让用户自己去官网点 |
| 19\*\*\* | `2026-12-20|retry` | 同上 |
| 其余 4 个 | `error`（HTTP 401） | 凭证问题，与本次需求无关 |

## 3. 方案

### A. 最小闭环：深链 + 状态回流（纯 spec 改动，兜底）

`claimable` 时返回可点击的领取深链（`https://www.xiaohuanxiong.com/work`，落到「资源用量 › 积分明细」），文案点明「点完回来再点一次「每日签到」」；现有复查逻辑（setting_info + 账单）已经能把「领完 → 下次签到转 ok」跑通。

- 改动：`specs/channels/xiaohuanxiong_code_channel.py` 文案（可选加 `checkin_status` 动作）。
- 代价：用户在两个界面之间来回；验证码仍在官方页面完成（合规）。

### B. 推荐：真实页面里的「签到」动作（复用登录侧的 CDP 门）

登录侧已有的能力是 `p.open_tab` / `p.find_tab` / `p.run_js`（zcode 的浏览器池求解、agnes/astudio 的网页登录都是这一套）。落成后：

1. **点「每日签到」** → spec 先打 `setting_info`：`claimed` 直接 ok；`claimable` 走第 2 步。
2. **开真实页面**：用该账号「CDP 浏览器」字段里绑定的浏览器打开 `https://www.xiaohuanxiong.com/work`，有 tab 就复用，不新开窗口。
3. **人点头 + 人机验证**：`run_js` 注入一段观察脚本，等领取入口出现后**由人点击**，阿里滑块在页面里由 SDK 正常拉起（拿到真 userTag）。我们**不自动点击、不代答验证码**。
4. **结算**：轮询 `setting_info`（页面领完会刷新），`claimed` 即回 ok；超时（如 5 分钟）回 skipped + 入口文案。

需要框架补一个口子（当前没有）：**账号动作没有承载人机交互的出口**。`type=captcha` 字段目前只存在于「账号授权步骤」（`auth/start?mode=steps` → `auth/step`）；账号动作 `perform_action` 只能回 `_checkin_status` / `_checkin_detail` / `_next_run_at`，回不了步骤。

| 做法 | 工作量 | 评价 |
|---|---|---|
| B1 `_checkin_status` 增加可点链接（spec 回 URL，前端渲染按钮） | 小：admin `_run_account_action_once` + 前端徽标 2 处 | 最省，但仍是跳出去 |
| B2 给 `perform_action` 加 `step` 出口，复用步骤面板渲染器 | 中：admin + 前端共用渲染 | 交互最顺，但与授权步骤的状态机有耦合 |
| B3 spec 自己开浏览器页并在动作里同步等待 | 中（纯 spec 内） | 依赖 CDP 浏览器在线且已登录 |

## 4. 仍待验证（需要你的授权/环境）

- [ ] 本机能否拿到 `http://nas.21497624.xyz:8001` 的 admin 登录态（平台 key 只够 `/platform/v1`）。拿到后才能在某条真账号上抓一次 `prepare → captcha → daily-claim` 的完整报文，锁定错误码分支与领取按钮的 DOM。
- [ ] 小浣熊的 CDP 扩展（`tmwd_cdp_bridge`）在你机器上是否在线；不在线则 B 要先把扩展连上（与登录侧同一前提）。
- [ ] 网页版对「非官方客户端浏览器」的设备风控：领取链路是否校验 client 头——上游插件在 setting_info 上刻意不带，说明带头反而是风险信号。

## 5. 建议

先上 A（今天就能让两个 `retry` 账号的文案和入口变准），同时开 B 的框架口子（先做 B1）。B 落地后在真实页面里完成「点头 + 滑块」，与上游插件的取舍一致，也不碰「代答验证码」的红线。

## 6. 更正（2026-12-20 晚，用户追问后重测）

上一轮 1.2 节的结论**错了**，错因是我把 prefix 抄错了：网页 bundle 里 `1pkmy0x3` 是 **SceneId**，配套的 **prefix 是 `hk1r5l`**（模块 99349：`let a="1pkmy0x3", i="hk1r5l"`，`q3()=>a`、`$j()=>i`），我却拿 SceneId 当 prefix 用，于是拿到 `IllegalUserTag` / `signature 不匹配`。

用正确 prefix 重测（无头 Chrome，空白页 + 官网页都试过）：

```
AliyunCaptchaConfig = {region:'cn', prefix:'hk1r5l'}
initAliyunCaptcha({SceneId:'1pkmy0x3', mode:'popup', ...})  →  onError: null
POST hk1r5l.captcha-open.aliyuncs.com  →  {"Code":"Success","CaptchaType":"TRACELESS"}
对照：不设 AliyunCaptchaConfig 时同一 SceneId → {"Code":"IllegalUserTag"}
```

结论更正为：**Scene 不绑登录态、不绑域名，只认 prefix。** 这也解释了「为什么登录那块能做」——登录页与积分领取页用的是**同一个 Aliyun 账号下的两个 Scene**（登录 `hk1r5l` 前缀下的登录 scene，领取 `1pkmy0x3` scene + `hk1r5l` 前缀），前端内联滑块组件（`InlineAliyunCaptcha`）本来就支持任意 `{region, prefix, scene_id}`。

### 6.1 两个场景到底差在哪（现在的答案）

| | 登录（官网 `/login`） | 每日积分领取 |
|---|---|---|
| 验证码实现 | 内联参数 `{captcha_param, nation_code, phone}` → 发短信接口；**全程在官网页面内** | `prepare` 拿 `claim_token` → 滑块拿 `captchaVerifyParam` → `daily-claim` |
| 我们的做法 | 官网页面里用户自己登录；或「网页登录」步骤内支持滑块字段 | 现网只给一行文案，让人自己去官网点 |
| **能不能做成内联步骤** | 已经能做 | **能**：`captcha_scene = {enabled, region:'cn', prefix:'hk1r5l', scene_id:'1pkmy0x3'}`，与 duanyan/autoclaw 的声明同形 |

所以真正的差别**不在验证码**，而在：

1. **claim_token**：`prepare` 是账号态接口，token 是一次性的、与账号/日期绑定。要么我们用自己的 access_token 直接调 `prepare` 拿 token、再把人拖出来的 `captchaVerifyParam` 一起提交 `daily-claim`（一条链，clobber 不到别人的账号）；要么在**浏览器里**用页面自己的 session 走（前端 bundle 就是这么做的，`Authorization` 来自网页登录态）。
2. **承载口子**：滑块字段（`type=captcha`）目前只在「账号授权步骤」里渲染，**账号动作没有这一步的出口**——这才是上一轮说的那个缺口，也是唯一真正要动框架的地方。

### 6.2 修订后的落地方案

| 方案 | 做法 | 阻塞项 |
|---|---|---|
| **C. spec 直调 + 内联滑块（推荐）** | 签到动作 → `setting_info` 判 `claimable` → `prepare` 拿 `claim_token`（用账号 access_token）→ 返回一个 captcha 步骤 → 人拖滑块 → spec 提交 `daily-claim {claim_token, captcha_param}` → 复核 `claimed` | 框架要支持「账号动作返回步骤」；`prepare` 是否只认网页会话 Authorization 需要一条真账号验证 |
| D. 真实页面里点（上一轮的 B） | 账号绑定的 CDP 浏览器开 `xiaohuanxiong.com/work`，人点领取 | CDP 扩展在线 + 已登录；交互在浏览器窗口里，不在管理面板 |
| A. 深链 + 状态回流 | 只给链接和文案 | 无 |

C 与我们登录侧的能力是同一套：`InlineAliyunCaptcha` 只需 `{region, prefix, scene_id}`，回执是单个 `captchaVerifyParam` 字符串，正好是 `daily-claim` 的 `captcha_param`。

### 6.3 还缺的一步验证

拿一条真账号 token 调一次 `POST /api/web/points/v2/daily-claim/prepare`，看它是否接受 **API access_token**（而不是只用网页 cookie 会话）。接受 → C 立刻可做；不接受 → 退回 D（页面内完成）。这一步不改任何数据（`prepare` 只发 token 不扣分），但需要你给一条可用于测试的账号 token 或授权我在生产上跑。

## 7. 落地记录（2026-12-20，方案 C 已实现）

用户拍板方案 C（spec 直调 + 内联滑块），已按三层落地。

### 7.1 数据流

```
点「每日签到」（手动）
  → spec._do_checkin：setting_info → daily_point_claim = claimable
  → 返回 _step{step: {type=captcha, scene {cn, hk1r5l, 1pkmy0x3}}, step_state, expires_in}
  → admin 建 action_step 会话（account_auth_states, task_type='action_step'）
  → 前端账号行内联渲染滑块（复用 InlineAliyunCaptcha）
  → 人拖滑块 → captchaVerifyParam（阿里 SDK 在浏览器里生成）
  → POST /admin/providers/{name}/accounts/{u}/actions/checkin/steps/step
  → spec.submit_action_step：prepare(claim_token) → daily-claim{claim_token, captcha_param}
  → status==claimed 且 granted/available 是数字 → ok +N（走与普通动作同一套落库/解冻）
```

### 7.2 关键判断

| 问题 | 结论 |
|---|---|
| 验证码 Scene 能不能在我们页面用 | **能**。`Origin` 回显 + `allow-credentials: true`；Scene 只认 prefix（`hk1r5l`），不绑登录态/域名 |
| 为什么登录能做、签到之前没做 | 不是验证码的差别，是**承载口子**：`type=captcha` 只存在于账号授权步骤，账号动作回不了步骤 |
| 定时调度怎么办 | 没人能拖滑块 → 只在**手动**触发时交步骤；调度路径照旧记 `skipped|retry`，不建会话（否则每 30 分钟攒一条过期行） |
| claim_token 谁来签 | spec 用账号 access_token 调 `prepare` 现签（**仍待真账号验证**是否接受 API token 而非仅网页会话） |

### 7.3 改动清单

- `specs/channels/xiaohuanxiong_code_channel.py`：`_prepare_daily_claim` / `_submit_daily_claim` / `_claim_captcha_step` / `_claim_with_captcha` / `submit_action_step`；claimable 分支附 `_step`。
- `providers/code_spec.py`：新钩子 `begin_action_step` / `submit_action_step`（可选声明，未声明的渠道零影响）。
- `server/admin.py`：`_apply_action_updates`（落库/解冻抽成共用）、`_step` → `action_step` 会话、`POST .../actions/{id}/steps/step`、`interactive` 开关。
- `user-frontend`：`ProviderAccountsActionResponse.pending_step`、`submitProviderAccountActionStep`、账号行内联步骤面板。
- 测试：spec 侧 +7（107 绿）、admin 侧 +2（223 绿）。

### 7.4 上线前仍需验证（真账号）

- [ ] `prepare` 是否接受 API access_token（不是网页 cookie 会话）——决定 C 是否成立；
- [ ] 一次完整领取：`prepare → 拖滑块 → daily-claim` 是否真的 `claimed`；
- [ ] 领取后 `setting_info.daily_point_claim.status` 多久转 `claimed`。
