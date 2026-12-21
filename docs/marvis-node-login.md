# Marvis 登录改造：节点手动登录（替代网页扫码）

状态：**方案 + 已落地部分**（2026-12-06）。本文是 marvis 渠道「怎么拿到可用凭据、谁负责出站」的
设计与待办清单；协议细节见 [marvis-agent-ws-contract.md](./marvis-agent-ws-contract.md)。

## 1. 为什么砍掉网页扫码

| 事实 | 证据 |
|---|---|
| 网页票（微信/QQ OAuth）能过 token 层，但**在风控层被标死** | 2026-11-28 `probe_single_cooldown.py`：网页票 + 真 uskey（客户端 dylib 现签）+ 真 qimei36，冷却 90s **单发**仍 403 `4100404` |
| 只有**客户端原生会话**的票能聊天 | 2026-12-06 用客户端 cookie 里的票 + 客户端 `beacon_napi.node` 现签 uskey → **HTTP 200**（同机实测） |
| uskey 必须按**本次请求的 bus_info** 现签 | 上游 0.3.2 源码 + 12-05 实测：bus_info 为空/复用旧票 → 403 `4100404` |

**结论**：登录必须发生在装了客户端的机器上、由人手动完成。平台只做三件事：把凭据导入进来、
每小时续票、把聊天请求派给该机器出站。

## 2. 角色与职责

| 角色 | 负责 | 不负责 |
|---|---|---|
| **节点（装了 Marvis 客户端的机器）** | 人手动登录客户端；跑 marvis-agent；本机导入凭据；本机现签 uskey 并出站 | 不感知渠道/路由/计费 |
| **marvis-agent** | `status` / `login_state` / `launch_for_login` / `extract` / `stop_client` / `chat` | 不代登录、不出二维码 |
| **平台（llm 服务）** | 步骤引导、凭据落库 + 每小时续票、按账号绑定把请求派给节点 | 不接触 uskey 语义、不发网页 OAuth 请求 |

## 3. 端到端流程（加账号）

```
管理台                server                          agent（节点）            上游
  │──开始授权──────────▶│                                │                     │
  │                     │──task status──────────────────▶│                     │
  │                     │◀─result{installed,logged_in}───│                     │
  │  ┌─ 未装客户端 → 指引按节点安装契约装好（人工）                            │
  │  ┌─ 已装但未登录 → 展示「在该机器上手动登录」步骤                            │
  │                     │──task launch_for_login────────▶│ 打开 Marvis 客户端  │
  │  人在那台机器上扫码/确认登录（这一步永远由人完成）                          │
  │                     │──task login_state(轮询)───────▶│ 只读目录探活        │
  │                     │──task extract─────────────────▶│ 导入四元组          │
  │                     │◀─result{openid,token,guid,q36}─│                     │
  │                     │ 逐票 marvis_refresh_token 验活 → 落库（含 refresh）   │
  │◀─授权完成───────────│                                │                     │
  │                                                                          │
  │──聊天───────────────▶│──task chat(creds+body)────────▶│ 现签 uskey → POST ──▶│
  │◀─SSE 流─────────────│◀─chunk × N─────────────────────│◀─SSE───────────────│
```

要点：

1. **平台不代登录**：不再调用 `marvis_oauth`，不再生成二维码；`qr` 动作下线（调用返回
   `MANUAL_LOGIN_REQUIRED`）。
2. **导入即续票**：`extract` 拿到的票先过一遍 `marvis_refresh_token`，验活成功才落库，
   顺带把 `refresh_token` / `expires_in` 存进账号行（平台每小时靠它续票）。
3. **一机一号**：上游按 `guid ↔ uskey ↔ 会话` 三元配对，同一账号换设备登录会踢掉旧票。
   所以一个 agent 只能绑一个账号；要多号就多台机器。

## 4. 凭据导入口径

### 4.1 Windows

- `access_token`：扫 `MarvisSvr.exe` 进程内存（`mv_` 开头，可能多张并存 → 全部回传，平台逐票验活）
- `device_guid`：`db/bc_*.db` → `beacon_events` A3 字段
- `qimei36`：同表 A153 字段（**与 guid 是两个不同的值**）
- `openid`：`User/` 下的账号目录名（新版是 32 位 hex user_id，服务端接受）
- 权限：agent 需以管理员/SYSTEM 运行

### 4.2 macOS（**不需要 root**，2026-12-06 落地）

```
~/Library/Application Support/com.tencent.mac.marvis/Cookies（Chromium sqlite）
  → security find-generic-password -s "Marvis Safe Storage" -w
  → PBKDF2-HMAC-SHA1(password,"saltysalt",1003,16) = AES-128 key
  → 解 v10（AES-128-CBC，IV=16 空格，明文前 32 字节是 domain hash）
  → openid / accesstoken / refreshtoken / logintype / access_token_expire_time
guid = qimei36 = ~/Library/Logs/com.tencent.mac.marvis/*beacon*.log 里的 36 位全值
```

- **guid 必须 36 位**：取 32 位会稳定 `401 4100403`（看着像票过期，其实是设备标识不匹配）
- 首次会弹一次钥匙串授权框，用户点「始终允许」后长期免弹；**agent 不代点、不循环重试**
- `status`/`login_state` 不碰钥匙串：只读 `MarvisData/User/<32hex>` 目录名，零副作用

## 5. 出票与出站

| 平台 | 出票 | 出站 |
|---|---|---|
| macOS | 客户端自带 `beacon_napi.node`（N-API：init/getQimei/getUskey）；把 `.node` + `BeaconAPI_Base.framework` 复制到同目录，靠 LC_RPATH `loader_path` 解析 | node 的 `fetch`（客户端认可的栈） |
| Windows | 客户端自带 `python311` + `ai_agent.utils.marvis_sdk`（`init_sdk`/`get_uskey`，busiid=7800255） | 同进程 aiohttp |
| 都没有 | — | 框架透传（随机 uskey，必 403 `4100404`，但不炸） |

每次请求现签，bus_info 七段：

```
marvisAgentTag=main&marvisConversationID=conv_<hex>&marvisResponseID=resp_<hex>
&marvisScene=agent_chat&model=<model>&nonce=<uuid>&originOpenID=<openid>
```

请求头口径（2026-12-06，对齐上游 0.3.2）：`Marvis-Model-Level: 1`、
`Ual-Access-Login-Type` = QC→1 / WX→2、`MarvisExt` 十一字段
（qimei36/guid/uskey/nonce/reqScene/taskType/clientVersion/clientPlatform/
clientPlatformVersion/isIoa/osVersion，**没有** clientQimei36 / originOpenID）。

## 6. 换号与恢复

| 场景 | 做法 |
|---|---|
| 换号（Windows，网关同机） | 账号动作 `switch_local_account`：摘本机登录态（**不点客户端「退出登录」**，那会调服务端 logout 杀会话）→ 人在客户端登新号 → 重新授权导入 |
| 换号（macOS / 节点） | 人在客户端手动退出并登录新号 → 平台重新授权导入（旧账号行保留，续票失败转「凭证失效」） |
| `401 4100403` | 票过期（微信票 2h）或 guid 位数错：先验 guid 长度，再走「重新授权导入」 |
| `403 4100404` | 风控：设备/出口级，不是封号。**别连发**——停几分钟；换账号没用，换出口/等冷却才有用 |
| 续票 `-107 RC_NO_AUTH_ERR` | 票已被服务端作废（登出/重登/别处登录洗掉）→ 重新授权；不要反复重试 |
| 额度耗尽 | 业务码 `3000001`（402 **或 403**）→ 冻结到当日结束（次日 0 点 + 30 分钟缓冲） |

## 7. 待办

**P0（让新流程在本仓库完整可用）**

- [x] spec：头部/ext/models/login_type/refresh 路径/额度判定对齐上游 0.3.2
- [x] spec：步骤授权改为 `pick_agent → agent_login`（手动登录）/ `local_login`
- [x] spec：macOS 本机导入（cookie + 钥匙串，无 root）
- [x] agent：`login_state` 动作；`qr` 下线；`extract` 支持 macOS；`worker` 增加 node 通道
- [x] agent v1.1.0：版本号上抬 + hello 上报 `capabilities`（actions / manual_login / node_runtime / beacon_native）
- [x] 节点部署器支持 macOS：放开 Windows-only 限制、客户端路径探测（`/Applications/Marvis.app`）、
      部署前前置检查（node 18+ / Cookies / beacon_napi.node / framework / 钥匙串 / 图形会话），
      并把 `node` 绝对路径注入 `MARVIS_NODE`；native dll 子集只在 Windows 传
- [ ] 管理端文案/引导：把「网页扫码登录」入口撤掉（`auth_start.label` 已改成「节点手动登录」）

**P1（稳定性）**

- [ ] agent 侧在 `extract` 成功后缓存一份加密码（Keychain/DPAPI），避免每小时都弹授权
- [ ] 续票串行化（同账号同一时刻只允许一次 refresh：refresh_token 成对轮换，并发会互相打掉）
- [ ] 节点健康上报：`status` 里带 `uskey_ok`（出票自检）与 `cooling_down_until`

**P2（多节点运维）**

- [ ] 管理台「执行器」页：显示节点登录态/账号绑定/最近一次 4100404 时间
- [ ] 自动换号：一机一号的前提下，按账号池轮换绑定（需要人工登出/登录，暂不自动化）

## 8. 回滚

`specs/` 不进镜像、随部署分发。若新口径出问题，回滚方式是恢复上一版
`specs/channels/marvis_code_channel.py`；agent 侧 `qr` 动作保留为「报错但可读」，
老平台仍能拿到明确错误而不是 500。
