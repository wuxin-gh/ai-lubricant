# uvicorn 单进程承载力调研：node_server 并入 main.py 之后

> 目的：节点协议从 h2c Connect 双向流改成持久 WebSocket（对齐 Multica）后，控制面并入 `main.py` 的 uvicorn，`node_server` 独立进程退役。回答「单 uvicorn 能不能扛」。
> 方式：读现有代码量化负载形状（`node_server/registry.py`、`service.py`、`connect_stream.py`、`terminal_bridge.py`、`git_proxy.py`、`main.py`、`requirements.txt`）。只读，未改代码。

## 0. 一句话结论

**能不能单 uvicorn 扛：能——但取决于是「合并 loop」还是「加 worker」。**

- 节点数 **≲ 数千**：单 uvicorn 直接扛，无问题。
- 节点数 **万级（1万~2万）**：单 uvicorn + uvloop（仅 Linux）+ 对少数重度帧限流，仍可扛。
- **多 worker 被硬否决**：控制面的连接态是**纯进程内内存态**（见 §3），多 worker 会让节点连到 worker A、业务请求落到 worker B 时找不到连接。这不是 sticky 能解的，是架构不兼容。

并 **不是**「两进程合成一个会不会变慢」——现状 `node_server` 自己就是**单 asyncio 进程**（Hypercorn），并入只是把两个 asyncio loop 合成一个，**吞吐上限不变**，反而少了 main↔node_server 的 HTTP 回环跳数。真正的代价是**故障/阻塞耦合**（§4）。

---

## 1. 负载画像（基于代码，非猜测）

### 1.1 每节点一条长连，两个 task

`connect_stream.py:289-290`：每个 `NodeConnect` 流起 `downstream_pump` + `upstream_loop` 两个 task，`gather` 至流结束。每节点 = 2 个常驻 task。

### 1.2 每节点一个 `Connection` 对象（内存态）

`registry.py`：`Connection` 持有多组 `asyncio.Queue` / `Future`：
`_downstream`（`Queue(maxsize=64)`）、`_terminals`、`_tool_runs`、`_tunnels`、`_ios_jobs`、`_builds`、`_acks`、`_host_execs`、`_file_uploads` 等 ——**全部进程内内存，无 DB 落盘**。

### 1.3 心跳

`service.py:57` `NODE_HEARTBEAT_TIMEOUT = 60s`。心跳帧 = 小 `NodeUpstreamFrame`。

### 1.4 帧大小上限（有界，利好）

- 文件上传：`MAX_UPLOAD_CHUNK_BYTES = 1MB`、`MAX_UPLOAD_TOTAL_BYTES = 10MB`（`service.py:69-70`），**逐块 await**（非一次性大流）。
- 下行背压：`DOWNSTREAM_BUFFER = 64`（`registry.py:41`）—— 消费慢时队列满即压上游。
- 终端输出：`iter_output` 逐 chunk 出队（`terminal_bridge.py:158`），人类交互速率。

### 1.5 事件循环里的 CPU 操作（少量、集中）

- protobuf `ParseFromString`/`SerializeToString`（**每帧**，热路径）。
- AES-256-GCM（`crypto.py`）：仅握手 / 凭据封解，非每帧。
- sha256（`binaries.py`）：二进制/运行时包下载校验。
- HMAC-SHA1（TOTP）：认证。
- git 代理：`git_proxy.py` 用 aiohttp **流式**回传 smart-HTTP body（IO-bound）。

---

## 2. 承载力估算

### 2.1 长连 WS（瓶颈不是长连）

单 asyncio loop 持空闲长连的内存：每节点 ≈ Connection(几 KB，含 ~9 个空 Queue≈数百字节) + 2 个 task(每个 ~1–2KB) ≈ **5–15 KB/节点**。

| 节点数 | 常驻内存(估) | 常驻 task | 心跳 CPU(60s 超时口径) | 单 loop 可行性 |
|---|---|---|---|---|
| 1,000 | ~10 MB | 2,000 | 忽略 | ✅ 轻松 |
| 5,000 | ~50 MB | 10,000 | ~1% 单核 | ✅ |
| 10,000 | ~100 MB | 20,000 | ~2% 单核 | ✅（配 uvloop 更稳）|
| 20,000 | ~200 MB | 40,000 | ~4% 单核 | ⚠️ 可行，但 loop 调度开销显现 |
| 50,000+ | ~750 MB+ | 100,000+ | ~10% 单核 | ❌ 需重新设计（见 §3） |

**结论**：万级长连单 uvicorn 可扛。**长连本身不是瓶颈**——asyncio(epoll)+uvloop 的 C10K 能力早已验证。

### 2.2 帧吞吐（真正要盯的）

- **心跳**：1 万节点 / 15s = 667 帧/s，每帧解析 ≈ 10–50µs → **< 5% 单核**。忽略。
- **文件上传**：10MB 总 / 1MB 块 ≈ 10 次往返/次上传。每次 1MB protobuf 解析 ≈ **1–3ms CPU**。**若 100 节点同时上传集中在 1s 内** → 1,000 块 × 2ms ≈ **2s CPU 堆积**，足以让 loop 卡 1–2s。→ **需限并发大传输**（§4 缓解）。
- **终端**：人类速率，但恶意/失控命令（如 `yes`）单会话可打满队列——已有 `DOWNSTREAM_BUFFER=64` 背压兜底。
- **git 代理**：大仓库 clone（100MB+）流式，IO-bound，asyncio 友好；**高并发 clone** 是唯一可能的吞吐累积点。

### 2.3 业务 API 争用

`main.py` 同 loop 已跑：SSE、业务 WS（`agent_realtime_router`）、token 估算、channel 目录 sync、模型元数据等。合流后这些与节点帧**共享一个 loop**——CPU 密集的业务调用（估算、同步）会与节点帧互相头阻塞。

---

## 3. 多 worker：硬否决

`--workers N` 会 fork N 个进程，每个**独立内存**。但控制面连接态是纯内存：

```
节点 → 连到 worker-A → Connection 存 worker-A 内存
业务请求（如「给节点 X 派会话」）→ 落到 worker-B → registry 里没有 X → 失败
```

- **sticky 也救不了**：节点长连可以 sticky，但**服务端主动发起**（派会话、查终端、git proxy 回调）的请求是从业务侧进入的，worker 未知。
- 要支持多 worker，必须先把 registry 改成**跨进程共享态**（Redis/PG/独立服务）——那等于把 node_server 换个实现，不在本期。
- **因此：合并后仍是单进程单 loop。多 worker 不是本次可选项。**

---

## 4. 与 Multica / Go 对照

| 维度 | Multica（Go 单进程 Chi+WS） | Python asyncio 单 loop |
|---|---|---|
| 长连模型 | goroutine（M:N 调度，内核级 epoll） | task（协作式，单 loop epoll） |
| 海量长连 | 天然，几十万级轻松 | 万级轻松，十万级需谨慎 |
| CPU 并行 | 多核并行（GOMAXPROCS） | **单核使用**（其他核靠 uvloop 有限利用） |
| 帧编解码 | Go 原生 protobuf | Python protobuf（有 upb C 实现，仍慢于 Go） |
| 阻塞敏感度 | 单 goroutine 阻塞无碍 | **任何同步阻塞卡全 loop** |

**差距来源**：① 单 loop 是无共享并发的 Tunable，但**一个 CPU 密集操作阻塞全体**；② Go 每 goroutine 用满多核，Python 单 loop 只吃一核。**同量级（万级长连）两者都扛得住**，差距在 CPU 密集段（大帧、编解码）的抗压性——这正是 §2.2 要限流的原因。

---

## 5. 风险表

| # | 风险 | 级 | 触发条件 | 缓解 |
|---|---|---|---|---|
| 1 | 大帧 protobuf 解析阻塞 loop | 中 | 并发大文件上传/git 大 body 集中 | 限并发大传输（semaphore）；单帧大小已有 1MB 上限，保守维持 |
| 2 | CPU 密集业务调用与节点帧互相头阻塞 | 中 | 业务侧估算/同步高峰 | 业务内部已有的 `asyncio.create_task` 化保持；重度同步计算下沉 `to_thread`（仅真正 CPU-bound 项） |
| 3 | 无 uvloop（Windows 开发环境） | 低 | 开发机 Windows | 生产 Linux 装 `uvicorn[standard]` 自动带 uvloop；Windows 开发可接受 |
| 4 | 多 worker 误用导致连接态分裂 | 高 | 有人给部署加 `--workers` | 部署写死单 worker；文档/启动参数禁用 workers |
| 5 | loop 内一个节点流异常炸 app | 中 | 畸形帧/未捕获异常 | WS handler 单流异常只断该流（对齐现有 `never-fatal` 包装）；限帧大小 |
| 6 | git proxy 高并发 clone 吞吐累积 | 低-中 | 大量并发 clone | aiohttp 流式已具备；必要时对并发 clone 计数限流 |
| 7 | 合并后控制面崩拖垮业务 | 中 | 控制面未捕获异常 | 生命周期 task 化 + `never-fatal`；与 mcp_runtime 并主先例一致 |

---

## 6. 推荐形态

### 本期（并入 main.py）
**单 uvicorn 单进程**，四点保障：
1. **禁用多 worker**（内存态 registry 决定，部署层写死）。
2. **Linux 生产启用 uvloop**（`uvicorn[standard]`，requirements 已是）。
3. **大传输限并发**：给文件上传/git proxy 加并发信号量（如同时 ≤ N 路大流），防大帧解析堆积。
4. **WS handler never-fatal**：单流异常只断流，不炸 app。

### 分期
| 期 | 内容 | 触发门槛 |
|---|---|---|
| P0 | 并入单 uvicorn + 上述四点 | 当前节点量（远低于千级）→ 直接够 |
| P1 | 监控 loop 阻塞（latency probe，main.py 已有 `loop_lag_probe` 之类可复用）+ 大传输并发限流调参 | 节点/流量增长到千级 |
| P2 | 若逼近 2 万长连或 CPU 密集段出现头阻塞：**把 registry 改跨进程共享**（独立控制进程 + RPC，或共享存）→ 这才能上多 worker | 万级+ 且实测阻塞 |

### 与「保留独立进程 vs 并入 main」取舍
- **保留独立进程**（现状 + 子进程监管）：隔离最好，但运维面大、多一跳回环。
- **并入 main（本期）**：少进程、少一跳、对齐 Multica 单栈；代价是故障/阻塞耦合，用 §6 四点控制。
- **判断**：当前节点量下单 uvicorn 余量充足 → **并入值得做**；把「跨进程 registry」列为 P2 触发式演进，不必现在做。

---
*产出：docs/uvicorn-capacity-plan.md。只读调研，未改代码、未提交。*