# Multica 节点（daemon / runtime）架构调研

> 目的：搞清 Multica 的「节点」是怎么实现、怎么和主服务配合的，用来判断我们能否把 `node_server` 并入 `main.py`。
> 调研方式：浏览器直读 multica.ai/docs（daemon-runtimes / how-multica-works / tasks / concepts）+ github.com/multica-ai/multica 结构与 README 架构图。只读，未改任何代码。

## 0. 一句话结论

Multica 的 daemon 是**独立于主服务的另一个进程、且跑在用户自己的机器上**（不是服务端）。它和主服务是「中心协调 / 边缘执行」的两进程模型，靠 **持久 WebSocket** 连接。这跟我们把 `node_server`（h2c 控制面）和 `main.py`（HTTP/1.1 数据面）都放在**服务端**的形态**根本不同**——所以「能否并入 main.py」不能照抄 Multica 的进程划分，得看我们自己的约束。

---

## 1. Multica 的进程与对象模型

三层对象，别混：

| 对象 | 是什么 | 进程归属 |
|---|---|---|
| **Server**（Go backend） | 记录 issue/run/agent 配置，协调派发 | 服务端，单进程（Chi + WebSocket + PostgreSQL 17） |
| **Daemon** | 跑在一台电脑上的后台进程：连 server、发现本地工具、领 run、回报结果 | **用户机器**（Desktop 内置起，或 `multica daemon start`），一个机器一个 |
| **Runtime** | 「一台电脑 × 一个 AI 编码工具」的执行环境记录（server 侧的账目对象） | 只是**数据**，本身不是进程 |

要点：
- **daemon ≠ runtime**。daemon 是进程；runtime 是「这台机器上的 claude」「这台机器上的 codex」这种「机器+工具」组合的登记记录。一台机器装了 Claude Code + Codex、连了 2 个 workspace → 注册 2×2=4 个 runtime。重启 daemon 更新既有记录，不重复创建。
- daemon 启动时在 `PATH` 上探测受支持的 CLI（Claude/Codex/Cursor/OpenCode/Kimi…26 种），**至少探测到一个才肯启动**。

## 2. 启动方式

- **Desktop**：自动拉起 daemon，无需命令。
- **CLI**：`multica daemon start`（默认后台，`--foreground` 调试）；`status / logs -f / restart（重探测工具）/ stop`。
- **开机自启**：`multica daemon autostart enable` → Windows 注册表 Run 值 / macOS LaunchAgent / Linux systemd user unit（或无 systemd 用户会话时 XDG autostart）。注册的命令就是 `multica daemon start --foreground`。
- run 工作区根目录可换盘：`multica config set workspaces_root <path>` 或 `--workspaces-root`。

## 3. 与主服务的通信协议（关键）

- **持久连接**：runtime 注册后保持一条长连；新 run 入队时 server 主动通知对应 daemon，**daemon 同时也会周期性 poll**（掉线不丢通知）。
- **心跳**：daemon **每 15 秒**发一次心跳。server 用心跳 + 连接状态判定在线；daemon 意外退出后**最迟约 3 分钟**标 offline（失联前 5 分钟显示 "Recently lost"）。
- **重连宽限**：进行中的 run 不会立刻失败；要等心跳缺失超过 `MULTICA_RUNTIME_RECONNECT_GRACE`（默认 3 小时）才判 `runtime_offline`。排队中的 run 也只在「runtime 停止心跳超过宽限 **且** 该 run 排队也超过那么久」时才失败。
- **daemon 重启即恢复**：重新注册 runtime，并回收上次没干净结束的 run（`runtime_recovery`）。
- README 架构图：`Go backend ──runs over WebSocket──▶ Agent daemon ──spawns──▶ claude/codex/…`。即 **server↔daemon = WebSocket**，daemon↔CLI = 本地 spawn 子进程。

## 4. 派发 → 执行 → 收口（一帧一帧）

1. **issue 提供上下文**（描述、讨论、assignee）+ agent 配置（instructions/model/skills/runtime）。
2. **server 建 run**，入队；无在线 runtime 就在队列里等。
3. **在线且有余量的 runtime 领 run**（`dispatched`）。run 状态机：`deferred → queued → dispatched → (waiting_local_directory) → running → completed/failed/cancelled`。`dispatched` 卡超过 5 分钟当失败。
4. **本地执行**：daemon 为该 run 在 `~/multica_workspaces` 下开目录（从 bare-repo 缓存 `git worktree` 出来，同 issue 后续 run 复用），spawn agent 配置的那个 CLI，读工作目录、跑命令。
5. **结果写回 issue**：progress/comment/result 进时间线和执行日志；执行日志含每次 run 的 token/耗时/成本。

**并发闸**：一个 daemon 默认最多同时 20 个 run，单个 agent 默认 6，取小者；超了继续排队（`MULTICA_DAEMON_MAX_CONCURRENT_TASKS` 调机器上限）。

**取消**：`dispatched/queued/waiting_local_directory/running` 都能 stop；改 assignee/status 不杀已启动的 run，只有显式 stop 或删 issue 才取消。

## 5. 数据与执行边界（安全模型核心）

| Multica server 存 | 连的电脑（daemon）留 |
|---|---|
| workspace/issue/comment/status | AI 编码工具本身 + 其登录凭据 |
| agent 配置和 skills | 代码目录与本地文件 |
| run 状态/记录/结果 | 实际文件改动与命令执行 |

- server **不代本地工具执行命令，也不自动上传整个工作目录**。
- 例外：agent 的 `custom_env` 存在 server，执行时才下发给 runtime（敏感值有展示限制）；MCP 配置也在 server 侧存、运行时生成专属文件下发。**本地工具的 user-level MCP 配置**由 daemon 在本地读后与 agent 的合并（命令/URL/header/env 永不上传），合并优先级：Multica 管理/工作区库指派 > 工具 user 级配置 > Claude 插件自带。
- runtime 默认**私有**：只有 owner 能在上面建 agent；owner 可显式设 public 或分享给指定成员。收回访问会取消相关 queued/dispatched/running run（`runtime_access_revoked`）并暂停 autopilot。

## 6. 清理/保留（顺带，反映「进程无状态、数据靠 server」）

- daemon 启动 ~30 秒后首次清理，之后每 2 小时一次；正在跑的 run 目录不清。
- run 目录按来源回收：issue 进 done/closed 且 24h 无更新删整个；chat 归档后 24h；autopilot-run-only/快建 run 结束即清。
- open 期间只清可再生内容（node_modules/.next/.turbo + Codex 缓存）。

## 7. 对照我们现状

我们服务端实际有**两个 Python 进程**（都在服务端，不是用户机器）：

| 我们 | 角色 | 协议/栈 | 进程 |
|---|---|---|---|
| `main.py`（uvicorn，:8001） | 数据面：业务 API、SSE、WebSocket、SPA fallback | HTTP/1.1 + WS + SSE，**无 h2c** | 进程 A |
| `node_server`（Hypercorn + h2c） | 控制面：`NodeConnect` 双向流、tunnel、terminal、proxy、token-gated unary | **h2c（cleartext HTTP/2）上的 Connect bidi 流** | 进程 B |
| `nodes/`（Go）+ TS runtime | **真·用户机器侧**：连 node_server、spawn claude/codex | Go dial 用 h2c transport（`nodes/common/agent/client.go`）| 用户机器 |

- **真正的「Multica daemon 等价物」是我们的 Go `nodes/` + TS runtime**（跑在用户机器、连服务、spawn CLI），不是 `node_server`。
- `node_server` 是**服务端的节点接入控制面**，对应 Multica 里 *Go backend 内部*负责接 daemon 的那部分——Multica 把它和协调面放进了**同一个 server 进程**（Chi + WS 一起），我们却拆成了 `main.py` + `node_server` 两个进程。

### 为什么当初拆成两个 Python 进程（不是没道理）
1. **协议不同**：`NodeConnect` 是 Connect 协议跑在 **h2c 双向流** 上，uvicorn（HTTP/1.1）**承载不了** HTTP/2 cleartext，只有 Hypercorn 打了 `hypercorn_h2_patch` 能。`main.py` 注释写得很直白：数据面只讲 HTTP/1.1+WS+SSE，h2c 归控制面。
2. **故障域隔离**：节点流生命周期长、要 reaper（`start_reaper` 心跳清扫）、ClickHouse 会话落库、原生 SQL 够 `mc_tasks`，崩了不该拖垮主业务 API。
3. 两个进程共享同一个 PostgreSQL（`shared_store`），node_server 用原生 SQL 读写的正是数据面的域行——**已经是「一个 DB、两个服务面」**。

## 8. 「node_server 并入 main.py」可行性判断

**结论：可以并，但不是「无脑合进程」——真正的拦路石是 h2c，不是逻辑。**

把两个 `FastAPI` 合成一个进程的前提是解决「uvicorn 不能讲 h2c」。三条路：

- **路线 A（换 server）**：合并后的进程整体改用 **Hypercorn + h2c patch**，main 的数据面也能在它下面跑 HTTP/1.1+WS+SSE（Hypercorn 兼容）。改动面 = 启动层（`main.py` 的 `__main__` uvicorn 块换掉）+ 端口/双栈 socket 那套 Windows localhost 处理要在 Hypercorn 侧重做。**最干净，但要回归测试 main 的 SSE/大文件/SPA fallback**。
- **路线 B（同进程双监听）**：一个进程里既起 uvicorn(:8001) 又起 Hypercorn(:另一端口) 只挂 NodeConnect。省了运维一个进程，但**没真正合并监听**、端口还是两个——收益有限。
- **路线 C（换协议）**：把 `NodeConnect` 从 Connect-over-h2c 改成 WebSocket 双向流（像 Multica 那样 server↔daemon 就是 WS），于是整个数据面可以留在 uvicorn，控制面也回 main.py。**改动最大**（Go 侧 `client.go` 的 h2c transport、`connect_stream.py` raw ASGI、proto 帧都要动），但**方向最贴 Multica**（Multica 主服务对外就只有 HTTP+WS，没有第二协议栈）。

### 照抄 Multica 的启示
Multica 把「接 daemon 的控制面」和「业务协调面」**合在同一个 Go server 进程**，对外**只有 HTTP/1.1 + WebSocket** 一套栈——daemon（我们的 Go `nodes/`）用 WS 长连 + 心跳，根本不需要 h2c。我们之所以被迫分两进程，是因为控制面选了 **Connect/h2c** 这套协议。

所以：
- 若目标是**减少进程、简化部署**（单容器/创空间那套）→ **路线 A**（换 Hypercorn）最直接，风险在 main 回归。
- 若目标是**架构对齐 Multica** → **路线 C**（NodeConnect 改 WS）才是根治，之后 main.py 一个 uvicorn 进程就够，node_server 独立进程没有存在理由。
- **路线 B 不推荐**：合了进程没合协议，端口翻倍，最差的折中。

## 9. 待确认（做合并决策前）
1. `NodeConnect` 为什么选 Connect-over-h2c 而非 WS？是照搬上游 `pkg/agentcompose/api/node.go` 的既有契约（`connect_stream.py` 注释「mirror of node.go」）——**改 WS 要同步改 Go `nodes/` 客户端**，影响所有已部署节点，这是路线 C 的真正成本。
2. 单容器部署（`Dockerfile.codespace`）现在怎么起这两个进程？合并能省掉几个 supervisor 项。
3. Hypercorn 跑 main 的 SSE + 大文件上传 + SPA fallback 的兼容性有无历史结论。

---
*产出：本文件 `docs/multica-node-research.md`。只读调研，未改代码、未提交。*
