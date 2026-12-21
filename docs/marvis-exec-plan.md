# Marvis 出票/执行层 v2（独立于现有节点体系）

状态：**方案（2026-12-06）**。前提来自两条实测/调研：

1. 本机 macOS 用客户端 `beacon_napi.node` 现签 uskey → `/v1/chat/completions` **200**（2026-12-06，已复现）。
2. 第三方 `yy158358/Marvis-proxy-public` 的注释与 CI 联调表明：**网页扫码票 + 真 qimei36 + 与设备一致的 guid + 本机出票 = 200**（其 `uskey_local.py` 记 2026-11-18；本仓库 2026-11-28 的 403 用的是随机 guid，变量未分离）。

结论先行：**出站不再需要「节点」**。真正稀缺的只有「uskey 出票能力」，它要么并入网关，要么收在一个**独立、极小**的出票执行器里——与现有 node 体系（node_server / execution / management 角色）**零共享**。

---

## 1. 三个拓扑，选一个起步

| 拓扑 | 形态 | 需要节点吗 | 适用 | 成本 |
|---|---|---|---|---|
| **A 纯网关出票**（推荐起步） | 网关进程内按平台选出票后端：Linux aarch64 原生 .so / x86_64 qemu / macOS beacon_napi / Windows dll | 不需要 | 单机多号、服务器自用 | 低（无新进程/无新协议） |
| **B 轻执行器 marvis-exec** | 独立常驻进程，只做「出票」与「可选登录导入」，HTTP 小接口给网关调 | 需要（但换了种东西） | 多出口 / 多 qimei36 / 号池分散在几台机器 | 中 |
| **C 手机出票后端** | Android 手机跑 Termux + shim，暴露同一套出票接口 | 不需要旧节点 | 想要「一个号一台设备」的天然隔离 | 中（多一类资产） |

推荐：**先 A，后按需加 B/C**。理由是 A 已经把「服务器不在客户端机器上」这个核心问题解决掉；B/C 只是把出票挪到别处，不改变协议。

---

## 2. 与现有节点体系的隔离（硬要求）

新东西即使长得像节点，也**不碰** `node_server`、`nodes/*`、`HostExec`、`capabilities`、`work_root`、`services/` 这些既有面。对齐关系只有「运维手感」，不是代码复用。

| 维度 | 现有 node 体系 | 新 marvis-exec |
|---|---|---|
| 进程/服务名 | `agent-compose` / execution 二进制 | `marvis-exec`（独立 systemd unit / launchd plist / Windows 服务） |
| 安装目录 | `<work_root>/services/`（节点统一） | `~/.marvis-exec/`（macOS/Linux）、`%ProgramData%\marvis-exec\`（Windows） |
| 配置文件 | `capabilities.json` / `node_secret` | `config.json`（自己的字段，互不识别） |
| 注册与鉴权 | node secret + node_server 帧协议 | 自己的 `exec_token`（一次性注册码 → 长期 token），自己的表 `marvis_exec_*` |
| 传输 | node WS（`/node/ws`，帧协议） | REST（HTTP/1.1 + JSON），不复用帧 |
| 端口 | node_server 端口 | 默认 `127.0.0.1:8791`（可配），只给网关调 |
| 升级 | 节点 `agent.upgrade`（zip + sha256） | 自己的 `/v1/version` + 网关下发升级（或包管理器），不走节点升级通道 |
| 权限 | 需高权限（终端/文件/执行） | 最小权限：只读自己的 .so 与配置，不 exec 任意命令 |
| 监控 | 节点页 | 新增「Marvis 出票」页（或复用账号页状态位），不混进节点列表 |

**一句话**：启动方式可以像节点（装一次 → 起常驻 → 注册 → 心跳 → 网关派活），但目录、端口、协议、鉴权、数据表、升级通道全部独立；删掉任何一方都不影响另一方。

---

## 3. 新执行器协议（WebSocket，独立实现）

为什么 WS 而不是 REST：聊天天然是流式（chunk × N），而且节点要接平台下发的一串动作
（登录/导入/模型/健康），长连接比 REST 更直接。但**不复用旧 node / 旧 agent 的实现**——
独立端点、独立帧、独立 token、独立注册表。

```
wss://<platform>/marvis-exec/ws?token=<exec_token>&exec_id=<id>
  首次注册：?register_code=<一次性注册码>
```

| 方向 | 帧 |
|---|---|
| ↑ hello | `{type:"hello",exec_id,name,version,platform,capabilities:{actions,streaming,backends}}` |
| ↓ hello_ok | `{type:"hello_ok",exec_id?,token?,heartbeat_interval_s}` |
| ↔ ping/pong | `{type:"ping",ts}` / `{type:"pong",ts}` |
| ↓ task | `{type:"task",task_id,action,payload,timeout_s}` |
| ↑ result | `{type:"result",task_id,ok:true,data}` / `{...,ok:false,code,message,http_status?}` |
| ↑ 流式 | `{type:"chunk",task_id,data}` × N → `{type:"done",task_id}` |

动作表（节点侧实现，平台按账号绑定的 exec 派发）：

| action | payload | 返回 |
|---|---|---|
| `status` | `{}` | installed / running / logged_in / openid / platform / version / backends / actions |
| `import` | `{}` | openid / access_token / device_guid / qimei36 / login_type / os_version（节点本地读客户端） |
| `models` | `{}` | `models[]`（节点侧的槽位表）+ `default` |
| `chat` | `creds` / `body` / `timeout` | chunk × N（上游 SSE 原文）→ done |
| `mint` | `bus_info` / `guid` / `qimei36` | uskey / backend / took_ms（健康检查与兜底用） |

与旧节点的差异（这也是「不能跟之前节点一样」的落点）：

| 维度 | 旧 marvis-agent | 新 marvis-exec |
|---|---|---|
| 端点 | `/marvis-agents/ws` | `/marvis-exec/ws` |
| 帧实现 | 旧 agent 的 client/hub | `marvis_exec/ws.py`（纯标准库自己写的 WS 客户端） |
| 注册表 | `marvis_agent` 表 | `marvis_exec` 自己的表（待建） |
| 动作 | status/launch/qr/extract/stop/chat | status/import/models/chat/mint |
| 进程 | `python -m marvis_agent` | `python -m marvis_exec --server ...` |
| 目录/服务 | `<work_root>/services/marvis-agent` | `~/.marvis-exec`（launchd/systemd --user） |

本机 HTTP（`/v1/health`、`/v1/mint`、`/v1/import`）保留，但只用于自测与运维排查，不是主链路。

---

### 3.2 怎么跑（exec_id + secret 双串授权，已实现）

```
# 1) 平台：创建执行器，拿 exec_id(32 位 hex) + secret(mxs_ 前缀，明文只回这一次)
#    同一段逻辑有两个入口，共用 user_platform.routes_marvis_exec.create_exec_row：
#      a. 管理页「供应商 → Marvis 执行器 → 添加执行器」
#      b. 渠道授权步骤里点「创建新密钥」（spec 的 create_exec action）
curl -X POST https://<platform>/api/v1/admin/marvis-execs \
     -H 'Authorization: Bearer <admin>' -H 'Content-Type: application/json' \
     -d '{"name":"mac-mini","platform":"macos"}'
→ {"exec_id":"9f3c...","secret":"mxs_...","name":"mac-mini"}

# 2) 目标机器：解压 marvis-exec.zip → 写配置（一次）→ 装成服务（开机自启）
./marvis-exec config --server wss://<platform> --id 9f3c... --secret mxs_...
./marvis-exec install
./marvis-exec status | start | stop | restart | logs | uninstall

# 3) 网页：授权步骤选执行器 → 那台机器手动登录客户端 → 点「我已登录完成」
# 4) 聊天：exec 收到 chat 任务 → 现签 uskey → 直连上游 → chunk… → done
```

鉴权口径：`marvis_exec.secret_hash` 只存 sha256，连接时 id+secret 必须同时对上，吊销后两者一起失效。

明文暴露面（别写成「不落库」，实际不是）：

| 位置 | 留存 | 说明 |
|---|---|---|
| 创建接口响应 | 一次 | 明文只在这里生成 |
| `account_auth_states.data` | ≤900s | 授权步骤走 `create_exec` action 时，框架把整块 step 写进这张表；该表本来就存账号 access_token 等明文，同口径 |
| 界面 | 到下一次刷新/推进 | 新 step 覆盖旧的，之后拿不回来 |

丢了只能 `POST /api/v1/admin/marvis-execs/{exec_id}/regenerate-secret`（会作废旧 secret）或重新创建。

账号与节点状态联动：账号绑定的 exec 离线时，spec 直接 `TemporaryFreeze(60s)`，
选路会跳过该账号，直到节点重新上线；`fetch_models` 也会优先用节点上报的槽位表。
---


### 3.3 运维与联调

```
# 节点自管理（装成服务后）
python -m marvis_exec status | start | stop | restart | logs | uninstall

# 一条命令跑完整链路（注册→连接→status→models→import；加 --chat 再发一条真聊天）
python3 script/marvis_exec_smoke.py --server wss://<platform> --id <exec_id>
python3 script/marvis_exec_smoke.py --local        # 只验本机出票
```

平台侧「供应商 → Marvis 执行器」页：添加执行器（拿 exec_id + 一键复制的启动命令）、
看在线状态/版本/绑定账号、吊销；15s 自动刷新。

---

### 3.4 Windows 节点（任务计划，开机自启）

```
# 登录时启动（默认，普通权限）
python -m marvis_exec install --server wss://<platform> --id <exec_id>

# 开机启动（SYSTEM 身份，管理员 PowerShell；适合无人值守/重启后没人登录的机器）
python -m marvis_exec install --server wss://<platform> --id <exec_id> --boot

python -m marvis_exec status | start | stop | restart | logs | uninstall
```

| 项 | 值 |
|---|---|
| 任务名 | MarvisExec（任务计划程序） |
| 触发器 | 登录时启动；`--boot` = 开机启动（SYSTEM） |
| 保活 | 失败每分钟重试、无执行时限、隐藏窗口 |
| runner | `~/.marvis-exec/run.bat`（`chcp 65001` + `pythonw.exe`，无黑框） |
| 日志 | `~/.marvis-exec/out.log` |

为什么不用注册表 Run / 真服务：Run 没有重启保活；真服务要 pywin32/NSSM 多一层依赖。
任务计划自带重试与隐藏窗口，`--boot` 还能覆盖「还没登录就重启」的场景。

---

### 3.5 安装包由平台托管下载，入口由 spec 声明

安装包**不再内联进 spec**（2026-12-08 移除 base64 块，spec 只留声明）。二进制在
`marvis-exec/dist/`（五平台，随仓库入库，服务端不构建），由平台打成 zip 下发：

```
GET /api/v1/admin/marvis-exec/download   # 管理员鉴权，同源相对路径
```

首次请求按 dist 内容指纹打 zip 并缓存到 `~/.marvis-exec-cache`，二进制重建后指纹变化自动失效。
文件列表为空时返回 503（先跑 `script/build_marvis_exec_binaries.sh`）。

前端入口**全部由 spec 声明**，不需要改页面：

| 入口 | 位置 |
|---|---|
| 授权步骤「选择执行器」（首要入口） | `step.links`，`{download: True, filename: "marvis-exec.zip"}` → 渲染成 `<a download>`，点一下即下载 |

同一屏还有四个 action 按钮（`step.actions`，前端渲染成步骤内的次级按钮）：

| 按钮 | action id | 行为 |
|---|---|---|
| 刷新列表 | `refresh` | 重读在线执行器，**必须回 `status: next`** |
| 执行初始化 | `init` | 先选系统/架构 → 生成一条 `curl … install.sh \| sh -s --`（Windows 为 PowerShell）命令，装完即上线 |
| 创建新密钥 | `create_exec` | 现造一台，把 exec_id/secret/命令直接显示在步骤里（手动安装用） |
| 清除密钥 | `cleanup` | 列出「从未使用」的密钥，二次确认后删除 |

#### 一键安装的公开入口（`/api/v1/public/marvis-exec/*`）

零状态机器没有管理员会话，所以这三个端点**必须免会话鉴权**，否则 `curl | sh` 在
目标机上第一步就是 401。做法对齐 `routes_node_bootstrap.py`（节点的一键安装）：

| 端点 | 鉴权 | 说明 |
|---|---|---|
| `GET /install.sh` | 无 | macOS / Linux 安装脚本，参数 （`--server/--id/--secret`）从命令行来，所有人共用同一份 |
| `GET /install.ps1` | 无 | Windows PowerShell 版本，装成开机启动任务 |
| `GET /bundle?platform=` | `X-Exec-Id` + `X-Exec-Secret` 请求头 | 只含该平台二进制的 zip，成员名统一成 `marvis-exec`（Windows 为 `.exe`） |

#### 异步步骤必须三件套齐全（2026-12-08 事故）

「在节点上手动登录」这一步会**自动检测**登录态，不再要求用户手点。要让它真的跑起来，
三样缺一不可；缺任何一样的表现都是「前端一直显示授权进行中，机器上明明登录了」：

| 要件 | 位置 | 缺了会怎样 |
|---|---|---|
| `step.poll = {"interval": 5}` | 步骤描述 | 前端不开始轮询 |
| `step_state["poll_params"]` | 步骤提交的返回 | 服务端 `_apply_async_step_polling` 要求 step.poll **与** poll_params 同时存在，否则把轮询字段清掉——前端照转（它只看 step.poll），后端从不推进 |
| `poll_device_flow(p, poll_params, auth_context)` | spec 钩子 | 扫描器只认这个钩子（`inst.poll_device_flow`），没实现就永远不调过来 |

2026-12-08 三条全踩：exec_login 只有 `poll`，没有 `poll_params`、也没实现 `poll_device_flow`。
所以用户在机器上登录好了，界面一直「授权进行中，请在弹出窗口完成授权」。

另外一条硬约束：`submit_step_auth` 的返回状态只允许 `next / pending / authorized / error`
（`_invoke_submit_step_auth` 会校验）。想表达「还在等」就回 **pending**；回 `polling` 会被判成
未知 status 直接 500 —— 这也是当时点「我已登录完成」就报错的原因。

轮询里的文案（`message`）会被写进 state，`/auth/status` 的 pending 分支把它回给前端
（`Channels.tsx` 轮询回调里 `setAuthStartInfo(status.message)`），所以用户看到的是
「等待执行器登录态：该执行器当前不在线」这种能动手的信息，而不是干转的转圈。

#### 装成系统命令（2026-12-08）

一键安装把二进制放到**系统命令目录**，装完直接敲 `marvis-exec status` / `logs` / `restart`，
不用记家目录长路径；服务单元的 `ExecStart` 也指向这个稳定路径，重装换版本不会留下
指向旧路径的孤儿服务。

| 平台 | 二进制位置 | 说明 |
|---|---|---|
| macOS / Linux（有 root） | `/usr/local/bin/marvis-exec` | 原子替换（先写 `.new` 再 `mv`），正在运行的旧进程不受影响 |
| macOS / Linux（无权限） | `~/.local/bin/marvis-exec` | 提示把该目录加进 `PATH` |
| Windows（管理员） | `%ProgramFiles%\marvis-exec\marvis-exec.exe` | 写**机器**级 PATH |
| Windows（非管理员） | `%LOCALAPPDATA%\marvis-exec\marvis-exec.exe` | 写**用户**级 PATH，新终端生效 |

状态目录不变：配置与日志仍在 `~/.marvis-exec/`（`config.json` 0600）。执行器以用户身份跑，
必须能读本机 Marvis 客户端的登录态，所以**配置不能跟着二进制进系统目录**。

调试/自定前缀：`MARVIS_EXEC_BIN_DIR=/some/dir` 覆盖安装位置（测试就用它，避免往真的
`/usr/local/bin` 里写东西）。

#### 权限与 sudo（2026-12-08 定）

生成的命令**带 sudo**（`curl … | sudo sh -s -- …`），但脚本把真实用户认回来，
文件与服务仍然装到**那个用户**的名下：

* 三个平台的服务文件本来就在用户家目录：macOS `~/Library/LaunchAgents/dev.marvis.exec.plist`
  （`launchctl load`）、Linux `~/.config/systemd/user/marvis-exec.service`（`systemctl --user`）、
  Windows `schtasks` 任务。**都不需要 root。**
* 但脚本若整体以 root 跑，`os.UserHomeDir()` = `/root`，服务会装成 root 的进程——
  而执行器要读本机 Marvis 客户端的登录态，读不到就等于白装。所以 `sudo` 分支里：
  认 `SUDO_USER` → 取他的家目录 → 下载解压仍以 root 做（要权限的地方在这）→
  `chown` 回真实用户 → `config` / `install` 用 `sudo -u <user> -H env HOME=<他的家>` 跑。
* 写不进去时（比如旧版本被 root 装过、目录 root 所有）给一条可复制的提权命令，
  而不是甩一句 Permission denied；提权跑一次会顺手 `chown` 修回来。
* Windows：`--boot`（开机自启）要管理员；非管理员时自动降级成「登录后自启」并提示，
  不硬失败。
* 已经是 root、或机器上根本没有 sudo 的：去掉命令里的 `sudo` 直接跑，行为一致。

回归测试：`tests/test_marvis_exec_public_install.py` 里既真跑一遍脚本（PATH 塞
`uname`/`curl`/`unzip` 桩），也模拟 sudo 环境断言文件落在真实用户家、`$HOME` 那个
假 root 目录里什么都没写。

**secret 只走请求头，绝不进 URL**（URL 会落 nginx / 访问日志）——这条有测试守着
（`tests/test_marvis_exec_public_install.py::test_secret_never_in_url` 与脚本侧的
`curl -H`）。代价是 secret 会出现在用户自己的 shell 历史里，这是「零状态机器一条
命令装好」的必要代价；`/bundle` 的鉴权判据与 WS 连接完全一致（id 存在、未吊销、
sha256(secret) 命中），所以「能装」等价于「装机凭据确实有效」，不需要额外票据。

`清除密钥` 只删三类条件全中的：`bound_account_id IS NULL` + `last_heartbeat = 0`
（从没连上过）+ 创建超过 5 分钟（`_CLEANUP_PROTECT_SECONDS`，防止把用户刚生成、
正准备粘到机器上跑的那一把删掉）。删除前有二次确认屏，列出将被删的 id。

两个都必须是 `next`：服务端只在 `next` 分支写回 `state_data["step"]`（admin.py
auth/step 收尾），前端也只在 `next`/`polling` 时替换步骤（Channels.tsx 提交回执）——
返回 `pending` 只会换一行提示文案，用户看到的是「点了没反应」。

### 3.6 spec 只能依赖生产上**已存在**的模块

spec 是单独下发的一条渠道 code（`script/deploy_spec.py` 只 `PUT /channels/{name} {"code":…}`），
服务器不重启。所以 spec 里 `import` 的东西必须在新 spec 下发之前就已经在该进程里——
**不能顺手用主仓刚加的函数**，否则 import 直接失败。

2026-12-08 就是这么踩的：`create_exec` action 里写了
`from user_platform.routes_marvis_exec import create_exec_row`（主仓新抽的 helper），
生产服务器没重启 → `ImportError` → 被兜底 `except` 糊成一句
「当前环境不支持创建执行器（缺少执行器模块）」，完全看不出真因。

现在的口径：

* 创建执行器由 spec 自己用 `user_platform.models_marvis_exec` 里的
  `MarvisExec` / `new_exec_id` / `new_secret` / `hash_secret` 完成——这些在生产早已存在；
* 失败时把**真实异常类型与原文**塞进 detail，不再兜底成一句结论；
* `test_create_exec_action_does_not_import_server_only_modules` 用 AST 静态禁掉
  `create_exec_row` 这类服务端新符号的 import，防再次复发。

注意两条渲染路径的差别（`user-frontend/src/pages/manager/platform/Channels.tsx`）：

* `step.links`（步骤面板，:4227-4255）：支持 `download: True` + 平台内相对路径 + `filename`，
  渲染成 `<a href download>`，**不新开窗口**。
* `account_schema.guide_links`（添加方式块，:4464-4475）：用 `window.open` 开新窗口，
  且**只在没有授权入口的渠道显示**。marvis 是 `auth_start.enabled=True` 的 steps 渠道，
  这个块不渲染——所以下载项放 `guide_links` 等于不显示，必须放 `step.links`。

zip 内含五平台二进制 + `README.txt`（配置命令 + 安装/开机自启说明）。

---

## 4. 账号与风控（比协议更容易翻车）



| 规则 | 落地 |
|---|---|
| 一个 qimei36 只给一台机器/一个出口 | 账号行记 `qimei36`，绑执行器（若有）；冲突直接拒加 |
| 刚登录的号不能马上高频 | 加号后 10 分钟冷却内只允许低频单发 |
| 4100404 = 设备/出口风控 | 账号级冷却（默认 10 分钟起，倍增），**不换号重试** |
| 4100403 = 票过期/guid 位数错 | 先验 guid 长度必须 36，再走重新授权 |
| 续票 | refresh_token 成对轮换，**同账号串行**；失败退避 |
| 并发 | 单账号并发默认 1，全局并发按出口 IP 限流 |
| 额度 3000001 | 402/403 都判，冻结到次日 |

---

## 4.5 多账号 / 多设备模型（多号挤一台机器会不会翻车）

**会——但翻的不是「号数」，是「设备指纹 + 出口 IP 上的并发与节奏」。** 上游把
设备(qimei36/guid) + 登录态 + 出口 IP 关联判断，风控是设备级的：一个号撞
4100404，通常连坐同一台机器上的所有号。所以账号池不能按「账号」建模，必须按「设备」建模。

### 两个一等公民

```
Device  = { qimei36, egress_ip, backend, cooldown_until, max_accounts }
Account = { openid, guid, access_token, refresh_token, login_type, device_id }
路由    = 选 Account → 取它的 Device → 该 Device 的 backend 出票（uskey 用该号 guid + device.qimei36）
```

- **guid 是账号级的**：每个号登录时分配独立 guid（相当于一台「虚拟设备」），之后所有请求都用它。同一个 guid 只能挂一个号。
- **qimei36 是设备级的**：同一台机器共享一个真指纹。不要把同一个 qimei36 拷到两台机器上。
- **登录取票必须带设备头**：登录与聊天必须使用同一套设备头（MarvisExt / X-Device-GUID / Login-Type）。

### 一台机器能放几个号

| 约束 | 默认值 | 依据 |
|---|---:|---|
| 单设备账号数 | **≤ 3**（保守 1–2） | 第三方实测短时间连加超过两个号会触发风控 |
| 加号间隔 | ≥ 10 分钟 | 新号登录后先观察成功率 |
| 单账号并发 | 1 | 新号/共享出口下并发是异常信号 |
| 单设备并发 | 2 | 避免突发请求 |
| 单出口 IP 设备数 | ≤ 3 | 机房/共享 IP 是已知触发点 |
| 4100404 冷却 | 设备级，10 分钟起、失败倍增、上限 6 小时 | 命中后继续打会延长限制 |

### 两种指纹策略

1. **共享真指纹（推荐起步）**：一台机器一个真 qimei36，最多挂 3 个号，各号独立 guid，等价于一台电脑切号。
2. **账号级虚拟指纹（灰度）**：每个号独立 qimei36；风险是伪造指纹是否被识别未知，且出口 IP 仍共享。

### 扩号优先级

| 手段 | 说明 |
|---|---|
| 加设备（aarch64 小机 / 旧笔记本） | 一台机器一个真 qimei36 + 一个出口 |
| **手机（Termux）** | 天然一机一指纹一出口，扩容单元最干净 |
| 加出口 IP | 只解决 IP 维度，不解决指纹维度 |
| 同机多虚拟指纹 | 只做灰度，不做主力 |

### 风控状态机

```
4100404 风控      → Device.cooldown(10m → ×2 → 上限 6h)，该设备全部账号暂停
4100403 票过期    → 检查 guid 是否 36 位 → 续票/重新授权
3000001 额度耗尽  → Account 冻结到次日 0 点 + 30 分钟（402/403 都判）
5xx / 网络        → 指数退避，不动账号状态
```

上线前告警：单设备 4100404 次数、加号耗时、每号成功率、出口 IP 分布。

---

## 4.6 登录放在哪：不进容器（2026-12-06 定）

**结论：容器只做出站 + 续票；登录在容器外完成。**

理由（按重要性）：

1. **出口 IP**：机房 / 共享 IP 是上游最明确的触发点之一（第三方 README 的风控五条里两条与它相关）。
   「刚登录的号 + 机房 IP + 立刻聊天」= 我们 2026-11-28 的 403 现场，换设备头之前一定复现。
2. **无头浏览器那套不可行**：老的 `user_platform/marvis_qq_login.py` 用 CDP + headless Chrome 拦回调；
   容器里要装 Chrome、吃内存、容易被 OOM/回收，而 OAuth code 只有约 5 分钟一次性——不适合常驻服务。
3. **多副本 / 滚动**：登录是有状态会话（uuid/state/guid 存在进程内），容器扩副本或滚动会直接丢。

（纯 HTTP 的微信扫码技术上能在容器里跑——我们的 spec 就是纯 HTTP；但前两条风险不解决，
跑通也等于把号往枪口上送，所以**列为主路径之外**。）

### 三种可接受的登录位置

| 位置 | 做法 | 风险 |
|---|---|---|
| 用户自己的浏览器 / 手机 | 扫码完成后把 `openid:accesstoken:guid` 粘进平台（或把回调 code 短链回传） | 低（真实出口） |
| 节点机器的客户端 | 人在客户端手动登录，agent 导入（现有方案） | 低 |
| 手机（Termux / 出票后端） | 手机上完成登录 + 出票，天然一机一指纹一出口 | 最低 |

### 容器内允许 / 禁止

| 允许 | 禁止 |
|---|---|
| 出站聊天（无客户端出票，P1） | 发起 OAuth 登录（网页扫码 / CDP） |
| 续票 refresh（成对轮换、同账号串行） | 跑无头浏览器 |
| 额度查询、账号池状态 | 长期持有登录会话状态 |

---

## 5. 分期



| 阶段 | 内容 | 验收 |
|---|---|---|
| **P0** | 验证「网页票 + guid=qimei36 + 真 uskey = 200」（1 条请求，不重试） | 200 → A 路线成立，登录可回到网页扫码；403 → 维持客户端导入 |
| **P0.5** | 设备/账号模型落地：user_platform/marvis_device_policy.py（单设备 ≤3 号、加号间隔、设备级冷却倍增、并发准入），已带单测 | 账号池按设备建模，风控不再按号乱冻 |
| **P1** | 网关内建出票后端（Linux aarch64 原生 .so；x86_64 走随包 qemu），自动探测 + 失败降级 | 网关在没有客户端、没有节点的机器上能发消息 |
| **P1.5** | 可选独立 `marvis-exec`（§3 协议），网关优先本机后端、其次 exec | 两台机器：网关 + exec，出票走 exec 也能 200 |
| **P2** | 手机出票后端（Termux + shim），出票搬到手机上 | 手机在 WiFi 下出票 200，网关不装任何腾讯组件 |
| **P3** | macOS/Windows 客户端后端保留为「有客户端时自动优先」 | 回归测试：三条后端都不误判 |
| **收尾** | 旧 `marvis-agent` 置闲（保留代码，不删；账号表沿用） | 关掉 agent 不影响聊天 |

---

## 6. 与现有代码的关系

- **保留**：`specs/channels/marvis_code_channel.py` 的头部口径、bus_info、登录步骤、风控口径全部不变；只把「uskey 从哪来」抽成后端选择。
- **保留**：账号表字段（openid / access_token / refresh_token / device_guid / qimei36 / login_type / agent_id）——`agent_id` 语义改成「出票执行器 id」或留空=本机后端。
- **置闲**：`marvis_agent/`（节点执行器）与 `_agent_chat_chunks` 的节点派发路径保留但默认不启用。
- **新增**：`backend/marvis_mint` 抽象（本机 / exec / phone），一个 `mint(bus_info, ...)` 接口 + 三个实现。

---

## 7. 风险

### 7.0 钥匙串授权弹框：轮询路径绝不碰凭据源（2026-12-09 事故）

**现象**：用户被 macOS 钥匙串授权框弹了几十次。

**根因**（三层叠加，每一层都该被拦住）：

1. **sqlite3 CLI 被当数据库 API 用**：`import.js` 里 `sqlite3 -json <db> "select ... in (?,?,?)" accesstoken openid ...`，
   `?` 是驱动占位符，CLI 不认，多出来的参数被当成又一条 SQL，直接 `Parse error` + exit 7。
   修法：按字面量内联（`NAMES.map(lit)`），单引号按 SQL 规则转义。
2. **状态查询有副作用**：执行器 `statusPayload()` 里调 `importCreds()`。读凭据要过 macOS 钥匙串
   （「Marvis Safe Storage」），系统弹授权框。平台每 5 秒轮询一次 status → **每 5 秒弹一次框**。
   修法：`status` 只做文件系统探测（客户端装没装、Cookies 文件在不在），**绝不读内容、不解密**。
3. **轮询无差别触发动作**：spec 的 `poll_device_flow` 每 5 秒直接发 `import`。
   修法：先问 `status`，确认 `logged_in` 才发 `import`；没登录时只回 pending，不发读取命令。

**铁律**：查询/轮询路径必须**零副作用**。只有真正的显式动作（导入、提交）才碰凭据源。
任何「问状态」的接口都不许隐式读凭据——否则轮询会把这个动作放大成每轮一次。

**缓存**：`importCreds` 按 Cookie 文件的 `mtime+size` 做指纹缓存（TTL 10 分钟），
指纹没变且未过期就直接返回缓存，**一次都不碰钥匙串**。换号或用户要求重新导入时走
`importCredsFresh()` 清缓存重读。

**安装时自动授权**：这条已经并入安装流程，**用户不用自己敲**。安装脚本在 macOS 上会执行
`marvis-exec keychain-trust`，给该条目加 apple-tool 分区，之后就**永远不弹框**。

- 执行器有独立的 `keychain-trust` 子命令，可重复运行（幂等：已授权就直接说无需再授权）；
- 安装脚本走 `as_user`（真实用户身份）执行——**必须如此**：钥匙串是每用户独立的，
  用 root/sudo 授权等于给 root 的钥匙串授权，对用户毫无意义；
- 命令内部带 6 秒超时探测，避免在非交互环境里 `security` 挂住等密码；
- 授权本身仍需用户输一次登录密码（macOS 强制，无法自动化）。

**手动补跑**（装的时候网络抖动没跑到，或以后想重做）：

```bash
marvis-exec keychain-trust
```

等价的原生命令：

```bash
security set-generic-password-partition-list -S apple-tool:,apple: -s "Marvis Safe Storage"
```

`security` 是 Apple 签名的固定程序，ACL 授权后与执行器二进制签名无关，重编也不会失效。
注意：客户端还没登录过、钥匙串里还没有该条目时，`keychain-trust` 会提示「等登录后再执行」，
而不是报错退出。

**验证**：`tests/test_marvis_exec_public_install.py` 断言安装脚本必须调用 `keychain-trust`；
`tests/test_marvis_exec_keychain_safety.py`（status 不含 `importCreds`、缓存按指纹命中、
先查缓存再跑 node）；`specs/test_marvis_code_channel_spec.py` 里「未登录时绝不发 import」三条。

### 7.1 模型列表禁止静态兜底（2026-12-09 用户定）

`fetch_models` **只从绑定的在线执行器取真实槽位表，拿不到就报错，不做静态兜底**。

原先的实现兜底一份 `_MODELS` 静态表：账号没绑执行器、执行器离线、执行器返回空表
这几种情况都会给一份「看起来能用」的假模型列表。用户选完模型发请求才炸
（模型不存在 / 路由失败），排查成本远高于一开始就报错。该常量已删除，源码里
**不允许再出现静态模型表**。

失败时的具体报错（都是 503，信息可定位）：

```text
该账号还没绑定执行器，无法获取模型列表：请在授权时绑定一台在线的 Marvis 执行器
绑定的执行器不在线，无法获取模型列表（检查那台机器的服务是否在跑）
向执行器请求模型列表失败：<异常类型>: <异常信息>
执行器返回的模型列表为空 / 无效（缺少 id）
```

**验证**：`specs/test_marvis_code_channel_spec.py` 四条——无执行器报错、离线报错、
空表报错、在线返回真实行，外加「源码里不许再有 `_MODELS = [`」的守卫。

### 7.2 beacon_napi.node 加载失败：缺 DYLD_FRAMEWORK_PATH（2026-12-09）

**现象**：发请求报 502，`exit status 3: require: dlopen(.../beacon_napi.node...)`，
后面列了一长串 `no such file` 的路径。

**根因**：`beacon_napi.node` 用 `@rpath/BeaconAPI_Base.framework/...` 引用动态库，
它的 rpath 是 `@loader_path` / `@executable_path/../Frameworks`。但 node 是从系统 PATH
启动的，`@executable_path` 指向 node 自己，不是 `Marvis.app`，所以 rpath 解析不到。
而 framework 实际在 `Marvis.app/Contents/Frameworks/BeaconAPI_Base.framework`。

**修法**：`marvis-exec/runner.go` 的 `runNodeScript` 在启动 node 时注入
`DYLD_FRAMEWORK_PATH=<Marvis.app>/Contents/Frameworks`（保留用户已有值、追加不覆盖）。
**只影响 macOS**，其他平台返回 nil。

**验证**：用新二进制向假平台发 `mint` 任务，`uskey` 正常返回（长度 332），
不再出现 dlopen 报错。

**顺带修复**：`stream_chat` 里 `int(code.rsplit("_",1)[-1])` 处理 `UPSTREAM_ERROR`，
会抛 `invalid literal for int() with base 10: 'ERROR'`，本该回 502 的请求变成未捕获 500。
现解析失败/越界一律按 502。



1. **第三方资产**：`libqimei_patched.so`、bionic 垫片、qemu 静态二进制都要引入并随包分发——licensing/来源/完整性得先过一遍（sha256 固定 + 版本锁）。
2. **跨平台 ELF 执行**：容器/沙箱常禁异构 ELF，qemu 后端可能直接不可用（要 fallback 到 aarch64 机器或手机）。
3. **风控**：一 IP 多号、刚登录、并发都是触发点；出票能过不代表不会被限。
4. **上游漂移**：uskey 校验规则随客户端版本变（2026-11-17 那次就是），要留「票格式校验 + 版本探测」。
5. **P0 未验证前，不要把登录切回网页扫码**（否则等于回到 11-28 的 403）。
