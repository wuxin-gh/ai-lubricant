# CPU 优化方案（2026-12-04）

> 背景：生产服务器整体 CPU 偏高，`llm-scheduler` / `mcp-runtime` / ClickHouse 三处占用明显，
> CPU 在高位与 20–30% 之间反复跳动。要求：先把 CPU 压下来，暂不做线上实测。
> 本文只给方案、预期与回滚方式，未改任何代码。

## 0. 一句话结论

三处的高占用不是「业务量大」，是三处结构性浪费叠加：

| 区域 | 主因 | 性质 | 优先级 |
| --- | --- | --- | --- |
| ClickHouse（请求体双写） | 每条请求写两行全量 body；配置里的 256KB 上限**从未生效**；ZSTD(9) 压缩；50ms/100 行小批 → part 多、merge 常驻 | 代码 bug + 参数不当 | P0/P1 |
| 请求日志 writer（PG） | 每 50ms 把在途状态全量扫两遍找待写行；100 行一批 | 算法浪费 | P1 |
| llm-scheduler | 30 分钟全量刷新模型（历史记录曾把 scheduler 打到 17–22% CPU）；整点聚合 24h 窗口 `DELETE+INSERT`；2:00 清理与 CH mutation 撞车；多条循环同相位启动 | 周期尖峰 | P1/P2 |
| mcp-runtime | 闲时应接近 0；工具输出**没有任何尺寸上限**，单次大输出会同时抬高本进程与调用方的 CPU/内存 | 缺少约束 | 待确认（§2.4） |

预期总收益（估算，不是实测）：ClickHouse 写入字节 **-70%～90%**、压缩 CPU **-50%～70%**；
scheduler 周期尖峰**降低一个档位**；PG writer 常驻 CPU 小幅下降。实际数字等 §4 的 before/after。

---

## 1. 现状证据（代码级）

1. **payload 上限失效**：`server/clickhouse_config.py:21` 定义了 `max_payload_bytes`，
   `server/bootstrap_config.py:155` 从 `CLICKHOUSE_MAX_PAYLOAD_BYTES` 读入，全仓库再无第二个使用点
   → 生产 `.env.product:60` 配的 `262144` 是死配置。
2. **每请求两行、每行全量 body**：`server/request_log_writer.py:145` 对 started / finalized 两种事件
   都调 `_fanout_payload`；`llm/gateway/endpoints.py:1371` 的 finalized 记录里又带一份 `request_body`。
   一次请求的完整对话历史至少落两遍，长上下文 agent 请求单次可达数 MB。
3. **压缩与建表**：`integrations/clickhouse.py:251` 用 `CODEC(ZSTD(9))`；`:259-266` 每次进程启动都执行
   `ALTER ... MODIFY COLUMN ... CODEC(ZSTD(9))`，老表会触发重压缩 mutation（CPU + IO 尖峰）。
4. **写入节奏**：`server/request_payload_writer.py:50` 默认 `flush_size=100`、`flush_interval=0.05`，
   高峰每秒最多 20 次 insert → 小 part 多 → 后台 merge 常驻吃核。
5. **序列化在事件循环里**：`request_payload_writer.py:162-186` 的 sanitize / coerce / `json.dumps` 全在协程内；
   本地实测 220KB payload 约 0.5ms/事件（线性增长），数 MB 时会直接卡住 gateway 的 loop。
6. **PG writer 全表扫描**：`request_log_writer.py:282-303` 每 50ms 遍历 `_states` 两遍（starts、finals 各一遍），
   O(并发数)；`:299-309` 收尾阶段还要重复遍历。
7. **定时任务热点**：`server/rate_limiter.py:3684` 模型刷新循环（默认间隔见 `config.py:1159`，30 分钟，全量扫所有渠道）；
   `:3868-3918` 整点聚合对 24h 窗口 `DELETE + INSERT`；`:3845-3861` 每日 2:00 清理主表 + CH 分区；
   `server/admin.py:385-419` 授权扫描器每秒查一次待轮询任务（main 进程）；
   `llm/scheduler/loops.py:188-250` 共 5+2+2 条循环，启动后同相位运行。

---

## 2. 方案

### 2.1 ClickHouse 请求体双写（收益最大）

**A1. 让 256KB 上限真正生效（P1，必做）**

- 位置：`request_payload_writer._flush_batch`（写库前）。
- 规则（推荐口径）——按字段做结构化截断，而不是丢整个 body：
  1. 单字段序列化后 > 阈值时，先保留**最近的消息**（`messages[-N:]` 从尾部往前凑到预算），
     超长字符串叶子截到 4KB 并附 `...\[truncated N bytes\]`；
  2. 总预算仍超 `CLICKHOUSE_MAX_PAYLOAD_BYTES` 时，从最大的字段开始整体替换为
     `{"__truncated__": true, "bytes": <原字节>}`；
  3. metadata 增加 `payload_truncated: true`，管理端请求详情可显示「已截断」。
- 预期：写入字节 -70%～90%，CH 压缩/merge CPU 同比下降。
- 风险：详情页看到的是截断后的内容，超长上下文排查受影响。
- 回滚：`CLICKHOUSE_MAX_PAYLOAD_BYTES=0` 表示不限制，恢复旧行为。

**A2. 压缩级别 ZSTD(9) → ZSTD(3)（P1，建议）**

- 位置：`integrations/clickhouse.py:251`，新增配置 `CLICKHOUSE_PAYLOAD_CODEC`（默认 `ZSTD(3)`）。
- 理由：写入路径的压缩是 CH 侧 CPU 主要来源之一；JSON 文本用 ZSTD(3) 压缩率损失有限
  （历史注释记录：默认 LZ4 只有 2.41x，ZSTD 大窗口 51x；ZSTD(3) 通常仍有十几倍）。
- **注意**：`ALTER MODIFY COLUMN CODEC` 会重写历史 part。上线只改新建表 DDL，
  老表用 `ALTER TABLE ... MODIFY COLUMN ... CODEC(ZSTD(3))` 挑低峰执行，或等 TTL 自然淘汰。
- 回滚：配置改回 `ZSTD(9)`，同样会触发一次重写，选低峰。

**A3. 批量节奏（P1，低风险）**

- `flush_size` 100 → 500，`flush_interval` 50ms → 300ms（都做成环境变量）。
- 预期：insert 次数下降一个量级，part 数与 merge 压力同比下降；写入延迟仍在秒级内。

**A4. 序列化移出事件循环（P1，改善卡顿）**

- `_flush_batch` 的 sanitize/coerce/dumps 放到 `asyncio.to_thread`。
- GIL 决定它不会降低总 CPU，但能避免几 MB 的 `json.dumps` 卡住 gateway loop
  （表现为 P99 抖动、SSE 断流）——属稳定性收益，不是降 CPU 主力。

**A5. 可选的更激进策略（P2，需要拍板）**

- 「只存失败请求 body」：成功请求只留 metadata（PG 已有），CH 只写失败/异常 attempt，
  预计再降 95% 以上写入与存储，代价是成功请求详情页看不到原文。
- 「只写 finalized，不写 started」：同一 attempt 两行合一，行数直接减半，
  代价是进程崩溃时丢失进行中请求的 body。

### 2.2 请求日志 writer（PG，P1）

- `_flush` 改成维护两个待写队列（`pending_insert` / `pending_finalize`），入队登记、写成功移除，
  不再每 50ms 全量扫 `_states`。
- `flush_interval` 50ms → 100ms（可配）。预期：writer 常驻 CPU 小幅下降，PG 压力不变。

### 2.3 llm-scheduler（P1/P2）

- **错峰**：所有循环首轮加 `random.uniform(0, 60)` 抖动；整点聚合与每日清理错开 ≥30 分钟。
- **模型刷新自适应**：渠道数 > 50 时默认 30 → 60 分钟；单渠道事件继续走 `only_provider`
  （`rate_limiter.py:4602` 已有约定，别退回全量）。
- **聚合分批**：`HOURLY_AGGREGATE_BATCH_HOURS` 24 → 6，失败即停语义不变。
- **定时检测**：确认 `scheduled_test.concurrency`（默认 3）与 `skip_if_requested_within` 已开启。
- **授权扫描器**（main 进程）每秒一次 DB 查询：改为「有待轮询任务 1s、空闲 15s」的自适应 tick。

### 2.4 mcp-runtime 输出侧（待确认口径，暂缓动手）

现状（已核对）：`_handle_rpc` → `_jsonrpc_result` → `_sse` 逐层 `json.dumps`，**没有任何结果尺寸上限**；
大结果（截图 base64、整段设备日志、大 JSON）会完整进内存 → 序列化 → SSE 推送，
同时抬高 mcp-runtime 与调用方的 CPU/内存。`tools/list` 每次重建 schema 列表（`sse_gateway.py:423-440`），量小，暂不动。

可选改动（需要确认「输出」指哪一个）：

| 口径 | 改动 | 收益 | 风险 |
| --- | --- | --- | --- |
| 工具结果体积 | 加 `MCP_MAX_RESULT_BYTES`（默认 256KB），text 结果超限截断并附标记；结构化 image/base64 不截断，改为返回 `result_too_large` 提示 | 单次调用 CPU/内存可控 | 截断可能影响依赖完整输出的工具 |
| SSE 推送 | 大结果改分片写（多次 `yield`）而非一次性 `send`；keepalive 不动 | 降低瞬时内存峰值 | 需要客户端支持分片 |
| 日志输出 | debug 级 payload 打印降级/采样 | 轻微 | 排查变难 |

**暂缓原因**：无法从「输出的这个」确定是上表哪一项；改错方向会动到 agent 依赖的工具契约。

### 2.5 部署层（P2）

- `docker-compose.product.yml` 目前**没有任何 `cpus` / `mem_limit`**，单个容器可吃满整机。
  建议按职责设上限（示例）：main 4 核/4G、llm-gateway 2 核/2G、llm-scheduler 1.5 核/2G、
  mcp-runtime 2 核/2G、market-sync / device-sync 各 1 核/1G。
- ClickHouse（外部 `model-api-clickhouse`）：`max_threads`、`background_pool_size` 按核数收敛，
  避免压缩/merge 与业务进程抢核。

---

## 3. 改动清单（按文件）

| 文件 | 改动 | 风险 |
| --- | --- | --- |
| `server/request_payload_writer.py` | 实现 256KB 截断；批量参数可配；序列化 `to_thread` | 中（数据内容变化） |
| `server/clickhouse_config.py` / `server/bootstrap_config.py` | 新增 codec、batch 配置项 | 低 |
| `integrations/clickhouse.py` | codec 可配；DDL/ALTER 只在值变化时执行 | 中（ALTER 重写） |
| `server/request_log_writer.py` | 待写队列替代每 50ms 全表扫描 | 中（核心写入路径） |
| `server/rate_limiter.py` | 抖动、聚合分批、模型刷新间隔自适应 | 低 |
| `llm/scheduler/loops.py` | 首轮抖动、循环登记 | 低 |
| `server/admin.py` | 授权扫描器自适应 tick | 低 |
| `docker-compose.product.yml` | 资源上限 | 低（可回滚） |
| `mcp_runtime/sse_gateway.py` | 结果尺寸上限（待确认） | 中 |

---

## 4. 验证与观测（上线前后各采一次）

```bash
# 容器级 CPU / 内存
docker stats --no-stream --format 'table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}'

# Python 进程热点（决定性证据）
docker exec ai-lubricant-llm-scheduler sh -c 'pip install -q py-spy && py-spy dump --pid 1'
docker exec ai-lubricant-mcp-runtime   sh -c 'pip install -q py-spy && py-spy dump --pid 1'

# ClickHouse
docker exec model-api-clickhouse clickhouse-client -q "
SELECT table, sum(rows) rows, formatReadableSize(sum(bytes_on_disk)) disk, count() parts
FROM system.parts WHERE active GROUP BY table ORDER BY disk DESC LIMIT 10"
```

验收口径：

- ClickHouse 容器 CPU 峰值下降 ≥40%，payload 表体积增速下降 ≥60%；
- gateway P99 不再因日志序列化抖动（对比同一时段）；
- scheduler 5 分钟 CPU 峰值下降，且不再与整点聚合重合；
- PG `pg_stat_statements` 里日志写入相关语句 total_exec_time 不上升。

---

## 5. 不做的事

- 不改选路/重试/计费逻辑，不改请求面协议。
- 不引入新依赖。
- 没有 py-spy 数据前，不动 scheduler 的业务参数（账号体检间隔、检测并发）。

---

## 6. 排期建议

1. **第 1 步（当天，可回滚）**：compose 资源上限；把 CH 双写临时关掉做 A/B（若业务允许）。
2. **第 2 步（1 个迭代内）**：A1 + A2 + A3（互相独立，可分两次上）。
3. **第 3 步**：2.2 + 2.3。
4. **第 4 步**：2.4（确认口径后）+ 2.5。

---

## 7. 已落地改动（2026-12-04，定时任务 + MCP 鉴权链路）

> 这一节是实际改过的代码，和上面的方案有出入的地方以本节为准。

### 7.1 定时任务（server/rate_limiter.py、server/admin.py）

根源不是「无界并发」，而是**成本与渠道数成正比、又没有错峰**：每个循环每轮都遍历全部渠道，
模型刷新一轮没跑完下一轮的时间就到了，效果等同「持续满载」。已改：

| 位置 | 改动 | 效果 |
| --- | --- | --- |
| `check_account_loop` | 每个渠道随机相位播种；每 tick 最多处理 `ACCOUNT_CHECK_PROVIDERS_PER_TICK`（默认 4）个到点渠道 | 渠道多时不再同一分钟集体体检，尖峰摊平 |
| `scheduled_test_loop` | 渠道首次出现时给 0–5 分钟随机偏移 | 定时检测不再同一 tick 全部开测 |
| `refresh_models_loop` | 首轮随机等待 0–30s；按渠道数自适应拉长间隔（>50 翻倍、>120 三倍，封顶 `MODEL_REFRESH_MAX_MINUTES`，默认 240） | 全量刷新不再首尾相接 |
| `admin._account_action_loop` | 用本轮已取的渠道内存快照，不再逐渠道回源 config store | 100+ 渠道时每分钟少上百次 Redis/PG 读 |

可调环境变量：`ACCOUNT_CHECK_PROVIDERS_PER_TICK`、`MODEL_REFRESH_MAX_MINUTES`。
语义不变：每个渠道仍按自己的 interval 体检/检测，只是相位被打散。

### 7.2 MCP（mcp_runtime/sse_gateway.py）

MCP 进程**没有业务定时循环**；本次只压单次调用的固定开销，不代表它能解释「占满一核」——那是另一回事（见 §7.4）。

| 位置 | 改动 | 效果 |
| --- | --- | --- |
| `_check_service_auth` | 成功时返回已解析的 token | `_handle_rpc` 不再为判权重解析一次 |
| `_resolve_grant_principal_id` | 接受调用方传入的 `resolved`，缺省才回源 | 每次 RPC 少一次 token DB 查询 |
| `tools/call` | read 类工具不再查 `mcp_grants`（谓词对 read 恒放行） | 占多数的读调用少一次 DB 查询 |

改动前一次工具调用最多 5 次 DB 往返（resolve_token ×2 + 服务/授权/grants），
改后 read 调用 2 次、write 调用 3 次。

### 7.3 MCP 为什么也会占 CPU（结论）

1. 它自己没有任何定时循环；闲时 CPU 应接近 0，剩下的是 SSE keepalive（20s/连接）与 TOTP 推送（30s）。
2. 调用多时，开销来自：每次 tools/call 的鉴权（DB）+ 插件执行（浏览器/设备/邮件）+ 结果序列化（`_sse` 整包 `json.dumps`）+ SSE 写出。但**调用量本身解释不了占满一核**，见 §7.4。
3. 大结果（截图 base64、设备帧、大 JSON）会整块进内存再序列化；设备 WS 每帧还会做一次 `raw.encode("utf-8")` 计算字节数。
4. 独立容器本身是固定内存开销（整套依赖 + 已启用插件常驻），不是 CPU。

确认方法：`docker exec ai-lubricant-mcp-runtime sh -c 'pip install -q py-spy && py-spy dump --pid 1'`，
看栈落在 `_check_service_auth`/`registry.call_tool`/插件驱动 还是 `sse` 写出。


### 7.4 判断口径：什么时候能占满一核

一次请求、一条消息，在 asyncio 里 99% 的时间在等网络，CPU 接近 0。**能占满一核的只有三种机制**：

1. 协程里的同步大计算：几 MB 的 `json.dumps`、哈希、正则、大列表遍历，期间不让出循环；
2. 不 yield 的循环：忙等、`sleep(0)` 自旋、重连/重试没有退避；
3. 按「数据量 × 事件数」放大的扇出：一次变更触发 N 次全量重载，单次重载 O(模型数)。

本仓库里第 3 类的具体位置（可量化验证）：

- `runtime_handlers._on_metadata_event / _on_group_event` → `model_catalog.reload_from_db()`
  **每个事件**都重读全表 `model_groups` 并重建快照；接收端是每个进程一份。
  一次导入 M 个模型 → M 条事件 × N 个进程 × 全量目录重建。
- `runtime_sync` 60s 对账在**每个进程**里跑 14 个 reconciler，其中 catalog / providers /
  api_keys 都是全量重载：渠道数 × 账号数 × 进程数。

第 1、2 类在 MCP 代码里用 AST 扫过全部 `while True`（结果：5 处同步有限循环，均在请求/
工具路径，不在运行时后台），MCP 后台只有 SSE keepalive、TOTP、proxy 对账三件轻活，
uvicorn 单 worker。所以**如果 MCP 容器稳定占满一核而调用量很低，按代码它解释不了**，
必须以 py-spy 抓到的栈为准，不要按「消息量」推断。
