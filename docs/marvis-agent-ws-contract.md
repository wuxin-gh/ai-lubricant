# Marvis Agent ↔ LLM 服务 WS 契约

状态：**设计定稿**（2026-11-23；2026-12-06 修订：登录改「节点手动登录」，二维码动作下线）。
本文是 marvis-agent 与 llm 服务之间**唯一的接口约定**，双方各自实现，不依赖对方内部细节。

## 0. 结论摘要

```
角色划分
  llm 服务   = agent 的注册中心 + 任务派发器 + 流式回传中转
  marvis-agent = 本机 Marvis 客户端的唯一控制方（起停/导入登录态/出票/出站）
  节点        = 只负责 marvis-agent 的安装与进程守护（见另一份契约）

唯一耦合面 = 本文的 WS 消息格式。变更走版本号，不做隐式兼容。
```

三条原则：

1. **llm 服务永不接触 Marvis 凭据语义**：它只转发请求体，不知道 uskey/token/guid 是什么。
2. **agent 永不知道渠道/路由/计费**：它只收「发这个 body 到 upstream」和「做这些本机动作」。
3. **一个 agent 绑定一个 Marvis 账号**（设备指纹规则，见 §7）。

---

## 1. 连接

### 1.1 端点

```
wss://<llm-host>/marvis-agents/ws
```

**独立端点**，不复用节点 WS（`/ws`）。流式聊天与节点终端/文件协议不同，混用会让路由复杂化。

### 1.2 认证

两步制，避免在 WS 帧里反复传凭证：

| 步骤 | 动作 |
|---|---|
| 1. 注册（一次性） | 管理台生成**注册码**（`marvis-agent` 安装时输入，或安装脚本参数）。agent 首次连接用注册码认证 |
| 2. 换票 | 认证通过后平台下发**长期 token**（agent 落盘），后续所有连接直接用 token |
| 3. 重连 | `?token=<长期token>&agent_id=<id>`，握手成功即在线 |

- 注册码单次有效、10 分钟过期、绑定首次注册的机器摘要
- 长期 token 可被管理台吊销（agent 随即被拒并断开）

### 1.3 握手

```jsonc
// agent → server（连接建立后立即）
{"type":"hello","agent_id":"...","version":"1.1.0","platform":"windows",   // windows | macos
 "machine":{"hostname":"...","os":"Windows-11-26200","client_version":"1.60.3500.48",
            "client_installed":true,"client_running":false},
 "capabilities":{"actions":["status","login_state","launch_for_login","extract","stop_client","chat"],
                 "manual_login":true,
                 "node_runtime":false,     // macOS：有没有 node（出票通道）
                 "beacon_native":false}}   // 客户端里有没有 beacon_napi.node / dll

// server → agent
{"type":"hello_ok","server_time":1795..., "heartbeat_interval_s":30,
 "max_concurrent_tasks":4}
```

握手失败（token 无效/被吊销）→ server 发 `{"type":"error","code":"AUTH_FAILED"}` 后关闭；agent 不重试，进入「待重新注册」状态。

---

## 2. 心跳

```jsonc
// agent → server，每 heartbeat_interval_s
{"type":"ping","ts":1795...}

// server → agent
{"type":"pong","ts":1795...,"pending_tasks":2}
```

- server 侧 **90s 未收到 ping** → 标记离线、断开、清理该 agent 的在途任务（见 §5.3）
- agent 侧 **45s 未收到 pong** → 主动断开重连

---

## 3. 任务模型

### 3.1 两类任务

| 类别 | 请求-响应 | 流式 | 用途 |
|---|---|---|---|
| **RPC 动作** | 单次请求 / 单次响应 | ❌ | `status` `login_state` `launch_for_login` `extract` `stop_client` |
| **聊天** | 单次请求 / **多段响应** | ✅ | `chat` |

两类都带 `task_id`（server 生成 UUID）。一条 WS 上**并发多任务**，用 `task_id` 区分。

### 3.2 信封

```jsonc
// 下行（server → agent）
{"type":"task","task_id":"<uuid>","action":"<action>","payload":{...},"timeout_s":120}

// 上行（agent → server）
{"type":"result","task_id":"<uuid>","ok":true,"data":{...}}          // RPC 类
{"type":"result","task_id":"<uuid>","ok":false,"code":"...","message":"..."}  // 失败
{"type":"chunk","task_id":"<uuid>","seq":0,"data":"<SSE 原文>"}       // 聊天类，可多帧
{"type":"done","task_id":"<uuid>","usage":{...},"finish_reason":"stop"}
```

约束：

- `seq` 单调递增，从 0 开始；server 侧乱序/缺号即判流损坏
- 同一 `task_id` 的 `chunk` 之后必须有且仅有一个 `done`/`error`
- `data` 是**上游 SSE 原文**（agent 不解析、不改写），server 侧再做 SSE 解析

---

## 4. 动作定义

### 4.1 `status`

```jsonc
payload: {}
→ {"ok":true,"data":{"installed":true,"version":"1.60.3500.48",
    "running":false,"logged_in":true,"openid":"E64124F0...",
    "platform":"windows"}}
```

语义：幂等、无副作用。`logged_in` 只读当前客户端状态（读 cookie/账号目录），不扫内存。

### 4.2 `launch_for_login`

```jsonc
payload: {"force_restart": false}
→ {"ok":true,"data":{"running":true}}
```

- `force_restart=true`：先杀客户端再起（登录页强制刷新用）
- 不阻塞到登录完成；登录状态靠 `login_state`/`extract` 轮询

### 4.3 `login_state`

```jsonc
payload: {}
→ {"ok":true,"data":{"logged_in":true,"openid":"75E99F47B5E1535FAED657301AA5D18D",
                     "running":true,"installed":true,"platform":"macos",
                     "manual_login_required":true}}
```

- **登录在节点上手动完成**：人在装了客户端的机器上打开客户端自己登录（QQ / 微信）。
  平台不代登录、不出二维码——网页票会被上游风控层标死，聊天必 403/4100404。
- 本动作只探活、无副作用：只读 `MarvisData/User/` 目录名（macOS）或账号目录（Windows），
  不碰钥匙串、不扫内存，供步骤轮询高频调用。
- 旧动作 `qr` 已下线：调用会得到 `{"ok":false,"code":"MANUAL_LOGIN_REQUIRED"}`。

### 4.4 `extract`

```jsonc
payload: {}
→ {"ok":true,"data":{
    "openid":"E64124F0B6A1D5BE1CF8AE653E12104F",
    "access_token":"mv_...",
    "device_guid":"2a33c1ca7ffcd65a83a76ef8fb361217",
    "qimei36":"5638f070fd0ddb72927573d5300010418219",
    "os_version":"Windows-10-10.0.26300",
    "client_version":"1.60.3500.48",
    "login_type":"WX"}}
→ 未登录：{"ok":false,"code":"NOT_LOGGED_IN","message":"等待在节点上手动登录"}
```

**agent 侧执行**：

- Windows：扫 `MarvisSvr.exe` 内存取 `mv_` token（需提权，agent 以管理员/SYSTEM 运行）+ 读 beacon 库取 guid/qimei36 + 读账号目录取 openid
- macOS：**不需要 root**——解 Electron 的 Chromium v10 cookie（钥匙串「Marvis Safe Storage」
  取密钥）拿 openid/accesstoken/refreshtoken/logintype，guid 取客户端 beacon 日志里的
  **36 位 qimei36 全值**（取 32 位会稳定 401/4100403）。首次会弹一次钥匙串授权框。

多条候选 token 时，agent 内部按"服务端验活"选一张（等价于现有 probe 的 `_pick_live_token`）。

### 4.5 `stop_client`

```jsonc
payload: {}
→ {"ok":true,"data":{"running":false}}
```

提取后可选关闭客户端，释放机器资源。**关闭不影响后续出站**（出站只依赖客户端文件与 beacon DLL）。

### 4.6 `chat`（核心）

```jsonc
// 下行
{"type":"task","task_id":"t-123","action":"chat","timeout_s":300,
 "payload":{"body":{"model":"main-auto","messages":[...],"stream":true,
                    "temperature":1,"max_tokens":32000,"thinking_enabled":true},
            "upstream_url":"https://yybadaccess.3g.qq.com/v1/chat/completions",
            "creds":{"openid":"...","access_token":"mv_...","device_guid":"...",
                     "qimei36":"...","os_version":"..."}}}

// 上行（流式）
{"type":"chunk","task_id":"t-123","seq":0,"data":"data: {...}\n\n"}
{"type":"chunk","task_id":"t-123","seq":1,"data":"data: {...}\n\n"}
{"type":"done","task_id":"t-123","usage":{"prompt_tokens":26780,"completion_tokens":29},
 "finish_reason":"stop"}

// 或失败
{"type":"result","task_id":"t-123","ok":false,
 "code":"UPSTREAM_403","message":"{\"code\":4100404,\"msg\":\"风控\"}","http_status":403}
```

**凭据以平台下发为准。** `payload.creds` 由平台侧账号行填入——平台每小时用
`marvis_refresh_token` 续票养着 `access_token`（纯 HTTP，不依赖设备），因此下发的一定比
agent 本机缓存新鲜。agent 拿到 `creds` 后：

1. 用下发的 `openid / access_token / device_guid / qimei36 / os_version` 组请求（缺省回落本机 state）
2. 用**本机 beacon SDK** 按**本次请求的 bus_info** 现签 uskey：
   `marvisAgentTag=main&marvisConversationID=conv_…&marvisResponseID=resp_…&marvisScene=agent_chat&model=…&nonce=…&originOpenID=…`
   - macOS：客户端自带 `beacon_napi.node`（复制 .node + `BeaconAPI_Base.framework` 到同目录，
     靠 LC_RPATH `@loader_path` 解析，不需要 `DYLD_*`）+ node 的 fetch 出站
   - Windows：客户端自带 `python311` + `ai_agent.utils.marvis_sdk` + aiohttp
   复用上一张票或随机串必 4100404（见「一台设备一个账号」）
3. 组装 `Ual-Access-*` 头组 + `MarvisExt`（十一字段：qimei36/guid/uskey/nonce/reqScene/
   taskType/clientVersion/clientPlatform/clientPlatformVersion/isIoa/osVersion），另加
   `Marvis-Model-Level: 1`；`Ual-Access-Login-Type` 用 QC=1 / WX=2
4. POST 上游，**逐块把 SSE 原文转发**（`seq` 递增）
5. 结束发 `done`

`creds` 缺省时 agent 退用本机 state 缓存；缓存 401 时清掉，让平台重推新票（platform 每小时续票）。
macOS 的登录态导入走 cookie + 钥匙串（无 root）；Windows 走 `ReadProcessMemory`（需管理员）。

**错误码规范**（agent → server）：

| code | 含义 | server 动作 |
|---|---|---|
| `UPSTREAM_403` / `UPSTREAM_401` / `UPSTREAM_402` / `UPSTREAM_5XX` | 上游原样状态码 | 把 `http_status` + `message`（上游原文）交回 spec 做语义收口 |
| `USKEY_FAILED` | beacon SDK 生成失败 | 502 类，不冻结账号，允许重试 |
| `CLIENT_FILES_MISSING` | 客户端未安装/文件被删 | 502，账号标「需要重装」 |
| `NOT_LOGGED_IN` | 本地无凭据 | 401 类 → 凭证失效 |
| `TIMEOUT` | 上游超时 | 504 类 |
| `INTERNAL` | agent 内部异常 | 502 类 |

---

## 5. 并发、超时、断线

### 5.1 并发

- server 在 `hello_ok` 里下发 `max_concurrent_tasks`（agent 按能力上报，server 可下调）
- server 侧每个 agent 维护在途任务计数，超限的任务**排队**（不是拒绝），队列上限 32，超限即 `AGENT_BUSY`
- agent 侧必须能并发处理多个 `chat`（每个 task 独立协程/线程池），不得串行阻塞

### 5.2 超时

- `timeout_s` 由 server 下发；agent 必须在超时点前结束任务并发 `done`/`error`
- server 侧另有 1.5× 兜底：超时未收终帧 → 判 `TASK_TIMEOUT`，丢弃后续该 `task_id` 的帧

### 5.3 断线

| 事件 | 处理 |
|---|---|
| agent 断线 | server 立即对所有在途 `task_id` 回 `AGENT_DISCONNECTED`；该 agent 的所有账号标记「离线」，选路跳过 |
| agent 重连 | 握手后 server 询问 `pending_tasks`（agent 上报当前仍在跑的任务）；**不续传**，未完成任务由 server 让客户端快速失败 |
| server 重启 | agent 收到关闭 → 退避重连（1s,2s,4s,…上限 30s + jitter） |

**不做任务续传**：SSE 流无法安全重放，续传代价远大于让客户端重试。

---

## 6. 版本兼容

```jsonc
hello 里带 "version":"1.0.0"
```

- **版本闸已实现（2026-12-06）**：server 收到 hello 后先用
  [`user_platform/marvis_agent_version.py`](../user_platform/marvis_agent_version.py) 比版本，
  低于底线（默认 **1.1.0**，可用环境变量 `MARVIS_AGENT_MIN_VERSION` 覆盖）就回
  `{"type":"error","code":"UPGRADE_REQUIRED","message":...}` + 关闭 4400，
  并把 agent 行标 `upgrade_required`。**1.0.0 不再显示「在线」**（它收得了任务但发不出消息）。
  agent 收到 `UPGRADE_REQUIRED` 直接退出、不再重连，等人重新部署。
- 消息格式变更**必须升主版本**，server 按版本分发不同处理

---

## 7. 一 agent 一账号（设备指纹规则）

> 硬约束，来自上游：`guid ↔ uskey ↔ 会话` 三元配对；同一账号换设备登录会踢掉旧票。

因此：

- 一个 agent 机器**同一时刻只绑定一个 Marvis 账号**
- 账号行里的 `agent_id` 唯一（平台侧唯一索引）
- server 选路时若账号绑定 agent 离线 → 跳过（不自动换用别的 agent，因为换 agent 等于换设备必 401）
- 想多号 → 多台机器装 agent（见节点 install 契约）

---

## 8. 安全

| 项 | 要求 |
|---|---|
| 传输 | 强制 wss |
| 长期 token | 落盘加密（DPAPI/Keychain），不进日志 |
| 凭据回传 | `extract` 的 token 只在 WS 帧里传输一次，server 落库加密；agent 侧 state 加密 |
| 日志脱敏 | 双方日志里 token/uskey/guid 一律打码 |
| 权限 | Win: agent 以管理员（扫内存需要）；Mac: 普通用户即可（cookie+钥匙串，首次点一次授权） |
| 注册码 | 单次、短时、绑机器摘要 |

---

## 9. 附：完整时序（加账号 → 出站）

```
管理台                server                    agent                  上游
  │──开始授权──────────▶│                          │                     │
  │                     │──task status────────────▶│                     │
  │                     │◀─result(installed)───────│                     │
  │                     │  (未装则转节点 install，见节点契约)             │
  │                     │──task launch_for_login──▶│                     │
  │                     │──task login_state(轮询)─▶│                     │
  │  用户在该节点手动登录（平台不代登录、不出码）                          │
  │                     │──task extract────────────▶│                     │
  │                     │──task extract (轮询)─────▶│                     │
  │                     │◀─result(四元组)──────────│                     │
  │                     │  续票锁窗口 → 落库        │                     │
  │◀─授权完成───────────│                          │                     │
  │                                                                      │
  │──聊天请求───────────▶│──task chat──────────────▶│──POST 上游──────────▶│
  │◀─SSE 流─────────────│◀─chunk × N───────────────│◀─SSE───────────────│
  │                     │◀─done────────────────────│                     │
```