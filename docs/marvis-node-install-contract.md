# 节点 Marvis 安装能力契约

状态：**设计定稿**（2026-11-23）。本文定义节点在 Marvis 方案中的**唯一职责**：安装与守护 marvis-agent 及其依赖的 Marvis 客户端。

## 0. 结论摘要

```
节点只管"装软件 + 保进程活着"，不认识 Marvis 业务。

不做的事（划清界限）：
  ✗ 不扫内存取 token     ✗ 不算 uskey
  ✗ 不截二维码           ✗ 不发起聊天出站
  ✗ 不存 Marvis 凭据
以上全部由 marvis-agent 经 llm WS 完成（见 marvis-agent-ws-contract.md）。
```

节点新增 **4 个能力**，都是通用的「安装/进程」语义，不含 Marvis 字样以外的业务逻辑。

---

## 1. 能力清单

| 能力 | 输入 | 输出 | 幂等 |
|---|---|---|---|
| `agent.install` | `{platform, package_url, sha256, install_args?}` | `{ok, version, install_path}` | ✅ 已装同版本跳过 |
| `agent.upgrade` | `{package_url, sha256, target_version}` | `{ok, version}` | ✅ 已达标跳过 |
| `agent.ensure_running` | `{restart_if_stopped?: bool}` | `{ok, running, pid?}` | ✅ |
| `agent.uninstall` | `{purge_state?: bool}` | `{ok}` | ✅ |

> 命名用 `agent.*` 而非 `marvis.*` —— 这组能力对任何"需要节点托管的常驻小进程"都适用，未来其它渠道可复用同一机制。Marvis 仅是第一个使用者。

---

## 2. 安装语义

### 2.1 `agent.install`

```jsonc
// 请求
{"platform":"windows",                                  // windows | macos
 "package_url":"https://.../marvis-agent-1.0.0-win-x64.zip",
 "sha256":"<校验和，必填>",
 "install_args":{"register_code":"ABC123",              // 透传给 agent 安装脚本
                 "server_url":"wss://llm.example.com"}}

// 响应
{"ok":true,"version":"1.0.0",
 "install_path":"C:\\ProgramData\\Lubricant\\marvis-agent"}
```

节点执行步骤：

1. 下载 `package_url` → 校验 `sha256`（不匹配即失败，不执行）
2. 解包到版本目录 `<install_root>/<version>/`
3. 写 `config.toml`（`server_url`、`register_code`）
4. 注册为系统服务/守护进程（Win: Windows Service；Mac: launchd plist）
5. 启动；若 agent 自报注册失败 → 返回 `{ok:false, code:"REGISTER_FAILED", message}`

**安全闸**：`package_url` 必须命中平台白名单域名（防节点被当作任意下载器）。白名单在节点配置里维护。

### 2.2 `agent.upgrade`

与 install 同流程，区别：

- 先停旧进程 → 装新版本目录 → 切软链/指针 → 起新进程 → 失败则回滚旧版本
- 保留上一版本目录以便回滚（保留最近 2 个版本）
- `target_version` 低于当前且不是强制回滚 → 拒绝（防降级攻击）

### 2.3 `agent.ensure_running`

```jsonc
{"restart_if_stopped": true}
→ {"ok":true,"running":true,"pid":12345}
```

- 由节点**进程守护**周期性调用（推荐 60s tick，与现有守护机制一致）
- `restart_if_stopped=false` 时只探测不拉起
- 冷却：短时间连续拉起失败 N 次 → 退避（参考现有节点 supervisor 的 2min 冷却）

### 2.4 `agent.uninstall`

```jsonc
{"purge_state": false}     // true 时连本地 state（含凭据缓存）一并删除
→ {"ok":true}
```

`purge_state=false` 保留 agent 本地状态，重装后可直接续上（账号不必重新扫码）。

---

## 3. Marvis 客户端安装（agent 自己负责，但需节点协助提权）

Marvis 客户端本体**不由节点装**，由 agent 在收到 llm WS 指令时自行下载安装。原因：

- 客户端的下载源/版本由 agent 自己决定（版本发现逻辑已在 agent 内）
- 客户端安装需要交互（UAC/Gatekeeper），agent 更清楚当前机器状态

但 agent 可能需要节点提供的**提权执行**能力：

| 场景 | 节点能力 | 说明 |
|---|---|---|
| Windows 静默安装客户端 | `host_exec`（现有） | agent 请求节点以 SYSTEM 执行安装器命令行 |
| macOS 安装（.pkg） | `host_exec`（现有） | 需 `sudo installer -pkg`；节点需已获授权 |
| 读取受保护进程内存 | 不需要节点 | agent 自身以管理员/root 运行即可 |

**节点只提供"以高权限跑一条命令"的原语**（`host_exec` 已有），不理解命令内容。

macOS 特殊：首次安装 `.dmg/.pkg` 与首次运行需人工授权（Gatekeeper/TCC），节点无法绕过。安装步骤需在管理台展示"需要去那台 Mac 上点一次授权"的引导。授权完成后，后续由 agent 全自动。

**2026-12-06 起 macOS 节点已可部署**（agent v1.1.0）：部署器会先做前置检查，不满足就明确报错而不是装完等 403，检查项见 §3.1。
客户端路径探测：Windows 读注册表 / 常见安装路径；macOS 认 `/Applications/Marvis.app`（以及 `~/Applications`）。native dll 子集**只 Windows 传**；macOS 不需要（客户端自带 `beacon_napi.node` + framework）。

### 3.1 macOS 节点的额外前提（2026-12-06 起）

登录改为「**节点手动登录**」（网页扫码已废，见 [marvis-node-login.md](./marvis-node-login.md)），
所以节点侧多两个硬前提：

| 前提 | 为什么 | 验收 |
|---|---|---|
| 安装 **Node.js ≥ 18** | 出票走客户端自带 `beacon_napi.node`（N-API），出站用 node 的 `fetch`；没有 node 就只能回落到必 403 的透传 | `node -v` 有输出；agent `status` 能拿到 `uskey_ok`（P1 待加） |
| **人工登录一次 + 钥匙串授权一次** | 只有客户端原生会话的票能聊天；macOS 的票在 Chromium cookie 里、用钥匙串「Marvis Safe Storage」加密 | 人点「始终允许」后，agent `extract` 能返回四元组 |

- 钥匙串授权**必须由人点**：agent 不代点、不循环重试，失败只回可读原因（`NOT_LOGGED_IN`）。
- 授权是**每台机器一次**；之后 agent 每次 `extract` 免弹（除非用户在钥匙串里改回「每次询问」）。
- 节点的 `ensure_running` 守护照旧；登录态失效不重启 agent（重启也救不了票），
  由平台侧把账号标「凭证失效」并提示重新授权。

**部署时会挡下来的情况**（`marvis_agent_deploy._ensure_macos_prereqs`，一次性检查、报可读原因）：

| 检查 | 不满足时的提示 |
|---|---|
| `node -v` ≥ 18 | 装 Node（Homebrew: `brew install node`） |
| 客户端 Cookies 存在 | 这台 Mac 还没装/没登录客户端 |
| `beacon_napi.node` 存在 | 客户端版本太旧或安装不完整，升级客户端 |
| `BeaconAPI_Base.framework` 存在 | 先启动一次客户端让它生成 `services/` |
| 钥匙串有「Marvis Safe Storage」 | 先在客户端登录一次 |
| `launchctl print gui/$(id -u)` 可用 | 当前没有图形会话，钥匙串弹窗没人能点 → 换一台已登录桌面的机器 |

检查通过后，部署器会把探测到的 `node` 绝对路径写进启动命令的 `MARVIS_NODE`（nohup 环境的
PATH 里通常没有 Homebrew），客户端根目录写进 `MARVIS_CLIENT_ROOT`。

---

## 4. 与 llm WS 的关系

```
节点不参与 llm WS。
节点装完 agent → agent 自己连 llm WS → 节点从此只做 ensure_running 守护。

两条链路完全独立：
  节点 ↔ 平台（现有节点 WS）：install/upgrade/ensure_running
  agent ↔ 平台（llm WS，新）：status/launch/qr/extract/chat
```

节点若离线 → 只是无法升级/重装 agent；**已运行的 agent 与 llm WS 不受影响**（这是解耦的关键收益）。

---

## 5. 平台侧清单

| 项 | 内容 |
|---|---|
| 管理台「Marvis 执行器」页 | agent 列表（在线/版本/平台/绑定账号/最后心跳）、注册码生成、安装命令复制、卸载/升级按钮 |
| `marvis_agents` 表 | `agent_id` `token_hash` `node_id` `platform` `version` `status` `bound_account_id` `last_heartbeat` `machine` |
| 节点调用 | 通过现有节点 RPC 通道调 `agent.install` 等 |
| 版本目录 | agent 安装包发布（参考现有节点 pack release：zip + 校验和 + 版本清单） |

---

## 6. 安全与边界

| 项 | 要求 |
|---|---|
| 下载源白名单 | 节点只从平台白名单域名下载安装包，防 SSRF/任意下载 |
| 包完整性 | `sha256` 必填，校验失败拒绝安装 |
| 注册码 | 单次、10 分钟有效、绑机器摘要；用后作废 |
| 提权执行 | `host_exec` 沿用现有 shell 审批策略；marvis 相关命令加入白名单（`installer*.exe /S`、`installer -pkg`） |
| 卸载保护 | `agent.uninstall` 需管理员确认；`purge_state=true` 二次确认 |

---

## 7. 验收（P0，不含实际测试执行）

1. 节点收到 `agent.install` → 下载、校验、装、起、agent 成功连上 llm WS（管理台显示在线）
2. kill agent 进程 → 60s 内 `ensure_running` 拉起
3. `agent.upgrade` 到新版本 → 旧版本目录保留、agent 版本上报变化
4. 断开节点 WS → 已运行的 agent 与 llm WS 不受影响（解耦验证）