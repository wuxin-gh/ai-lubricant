# D1 服务进程与节点协议重构

> 域：服务并轨 + h2c→WebSocket + 控制面并入 main。
> 依赖：D0 总纲 §0.3；Q2（并轨时机）拍板。

## 1. 现状坐标

| 组件 | 起法 | ASGI | 协议 | 端口 |
|---|---|---|---|---|
| `main.py` | `python main.py` | uvicorn | HTTP/1.1 + WS + SSE | 8001 |
| `node_server/` | `python -m node_server` | Hypercorn + `hypercorn_h2_patch` | h2c（Connect bidi 流） | 8003 |

- 分两进程的唯一根因：`NodeConnect` 是 Connect 协议跑在 h2c 双向流上（`connect_stream.py` 注释「mirror of node.go」），uvicorn 承载不了 HTTP/2 cleartext。
- 节点侧：Go `nodes/common/agent/client.go` 用 h2c transport 拨 `:8003`。
- P0 已做（`node_server_supervisor.py`）：main.py lifespan 拉起 `python -m node_server` 子进程 + 指数退避重启。**这一步是 P1 前的安全垫，P1 完成后拆除。**

## 2. 目标

单 uvicorn 进程，对外只有 HTTP/1.1 + WS + SSE；`node_server` 进程退役；节点协议改为**持久 WebSocket + 15s 心跳**（对齐 Multica）。

## 3. 改动清单

### 服务端
1. `node_server/connect_stream.py`：raw ASGI h2c handler → FastAPI `WebSocket` endpoint（挂进 main app，路径 `/ws/node`）。双向 pump 逻辑保留。
2. `node_server/envelope.py`：帧编解码**不动**（还是 protobuf bytes），只加 WS 帧分帧/控制码映射（ping/pong ↔ 业务心跳）。
3. `node_server/{app,wiring}.py` + `__main__.py`：生命周期并进 main lifespan（`init_database` / `shared_store` / `start_reaper` 作为 main startup 项）。`hypercorn_h2_patch` 整删。
4. `node_server/{task_stage,task_finalize,task_message_status,task_event_log,terminal_bridge,git_proxy,node_proxy_gateway}.py`：**不动**（对传输层无感）。
5. `user_platform/node_client/*`：main 调控制面的回环 HTTP（`AGENT_COMPOSE_BASE_URL`:8003）→ 进程内直调。
6. `node_server_supervisor.py` 退役。

### Go 节点
7. `nodes/common/agent/client.go`：h2c dial → `gorilla/websocket`；重连/退避重写。
8. `nodes/{execution,management}/` 拨号端点：`host:8003` → `ws(s)://host:8001/ws/node`。
9. `nodes/pack-release.sh`：新节点包（**旧包不可用，已拍板不做过渡**）。

### 部署
10. 8003 全线消失，单端口 8001；`compose/systemd/codespace/DEPLOY.md/ENV_VARS.md` 改。

## 4. 风险

| # | 风险 | 级 | 对策 |
|---|---|---|---|
| R1 | 存量节点全灭（无过渡） | 高→已豁免 | 用户拍板接受；前端节点页对旧版本显示"需升级" |
| R2 | 控制面并入后故障域扩大 | 中 | reaper/流全 task 化 + never-fatal 包装；WS 单流异常只断该流 |
| R3 | 与上游 agent-compose 协议分叉 | 中 | 接受（对齐 Multica 优先于同步上游） |
| R4 | WS 断线语义 vs h2c 流（半开/代理超时） | 中 | 15s 心跳 + 服务端 ping timeout 断净；反代配 WS upgrade + 长 read timeout |
| R13 | 大消息（文件/终端）过 WS 分帧 | 中 | 沿用 envelope 分片；无则加 chunk 头（序号+EOF），单帧上限 256KB |
| R14 | 1MB protobuf 解析集中并发卡 loop | 中 | 大传输信号量限并发 |

## 5. 验收（行为证据，非 build 绿）

1. **假 daemon 全帧回归**：python WS client 连新 main → 注册/心跳/领run/推帧/取消/收口逐帧对照旧 h2c（改造 `scripts/test_h2c.py` 为 WS 版）。
2. **真机**：Go 节点包 → 一台机器连上 → provider=claude 任务 → 消息流到前端 → kill daemon → 3min 内标 offline、queued run 不丢 → daemon 重启 → `runtime_recovery` 回收。
3. **部署**：`python main.py` 单进程起，`:8003` 无监听，`/health` 在 `:8001` 聚合返回 `connected_nodes`。

## 6. 分期与工作量

服务端 WS handler（3-4d）→ Go client 切 ws（3-5d）→ 假 daemon 全帧回归（2-3d）→ 真机验证 + 部署改（1-2d）≈ **9-13 人天**。

## 7. 合入闸门

WS 假 daemon 全帧回归**必须通过**才可合入；真机一节点跑通才发节点包。