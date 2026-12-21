> **2026-11-25 更新**：内嵌判定改为每服务一对开关（`*_ENABLED` 本机子进程 /
> `*_REMOTE` 在别处），留空 = 内嵌 main（默认，单体）。见 server/service_flags.py。
> 本文中提到的旧 `*_EMBEDDED` / `EMBED_SERVICES` 等变量已移除，下列内容仅作拆分
> 过程的历史记录，实际判定以 service_flags 为准。

# HANDOFF — LLM 定时任务域拆分（scheduler 独立进程）

本文件记录把「LLM 定时任务域」从 main.py 单体拆成 `python -m llm.scheduler` 独立进程时，
主服务需要做的改动与跨进程风险。**本目录（llm/scheduler/）已落地**：`__init__.py`、
`loops.py`（startup / start_loops / shutdown）、`__main__.py`（常驻入口 + 信号关闭）。

## 0. 拆分形态

- `llm.gateway`：/v1 请求面（另一工作流在做，进程入口 uvicorn）。
- `llm.scheduler`：定时面（本目录，`python -m llm.scheduler`）。
- 主进程（main.py）：默认仍内嵌全部定时循环（`LLM_SCHEDULER_EMBEDDED=true`，行为不变）；
  置 false 后主进程跳过这些循环，由本进程承接。

启动顺序 = `loops.startup()`（共享服务/心跳/runtime_sync/缓存/词表/provider 引导+账号加载）
→ `loops.start_loops()`（5+2+2 循环与调度器）→ 常驻等待 SIGINT/SIGTERM → `loops.shutdown()`。

## 1. env 约定

- `LLM_SCHEDULER_EMBEDDED`：默认 `true`。`false` 时 main.py 不再启动下列循环，改由
  `python -m llm.scheduler` 提供。
- 读取口径已实现于 `llm/scheduler/loops.py::scheduler_embedded()`（`or "true"` 缺省为 true）。

## 2. main.py 需要改的精确位置（按行号）

> 行号基准：main.py 当前工作区版本（网关请求面已抽出到 llm/gateway/ 后，约 1863 行）。
> llm/gateway 拆分仍在进行中，**动手前先按锚点文本重新 grep 行号**，别盲信本表。

### 2.1 保留不动（每实例必备件，主进程仍必须有）

| 行号 | 内容 | 说明 |
|---|---|---|
| 197 | `await init_shared_services()` | 主进程继续承担请求面 DB/redis/config_store |
| 236 | `await LimitManager.start_heartbeat()` | 心跳按进程 boot_id，主/调度/网关各进程都要 |
| 238-239 | `request_log_writer.set_on_finalized(...)` / `.start()` | 请求日志在请求面进程写 |
| 436-437 | `runtime_handlers.register_all()` / `await runtime_sync.start()` | 订阅+对账每实例都做 |
| 439-458 | `model_metadata.init_cache()` / `reload_from_db` / 模版缓存 / `Config.reload_from_db()` / `refresh_api_keys_cache()` | 内存快照每实例都灌 |
| 627-628 | `usage_utils.migrate_local_vocabs_to_pg()` / `load_hf_tokenizers_from_pg()` | 词表预载 |
| 632-731 | provider 注册/加账号 | 主进程请求面路由仍依赖 `ModelClientPool` 内存路由表 |

### 2.2 包进 `if LLM_SCHEDULER_EMBEDDED` 闸门的循环

建议在 lifespan 里先算一次：

```python
_llm_scheduler_embedded = (os.environ.get("LLM_SCHEDULER_EMBEDDED") or "true").strip().lower() in ("1", "true", "yes")
```

**改动点 1 — model_metadata_auto_import（581-584）**

原文（581-584）：
```python
    import model_metadata_auto_import
    model_metadata_auto_import_task = asyncio.create_task(
        model_metadata_auto_import.sync_loop(), name="model-metadata-auto-import"
    )
```
改成：
```python
    model_metadata_auto_import_task = None
    if _llm_scheduler_embedded:
        import model_metadata_auto_import
        model_metadata_auto_import_task = asyncio.create_task(
            model_metadata_auto_import.sync_loop(), name="model-metadata-auto-import"
        )
```

**改动点 2 — tokenizer_vocab_check（617-620）**

原文（617-620）：
```python
    import tokenizer_vocab_check
    tokenizer_vocab_task = asyncio.create_task(
        tokenizer_vocab_check.check_loop(), name="tokenizer-vocab-check"
    )
```
改成：
```python
    tokenizer_vocab_task = None
    if _llm_scheduler_embedded:
        import tokenizer_vocab_check
        tokenizer_vocab_task = asyncio.create_task(
            tokenizer_vocab_check.check_loop(), name="tokenizer-vocab-check"
        )
```

**改动点 3 — ModelClientPool.initialize（734）**

原文（734）：
```python
    await ModelClientPool.initialize()
```
改成（依赖 2.3 的 rate_limiter 改动）：
```python
    await ModelClientPool.initialize(start_loops=_llm_scheduler_embedded)
```
（账号加载 `_initialize_builtin_pools` 两侧都保留——账号态在请求面路由与调度面体检/定时检测都要用；
重复一次的启动体检是可接受代价，后可按需再拆 load/start。）

**改动点 4 — admin 两个调度器（821-825）**

原文（821-825）：
```python
    from admin import start_auth_scanner, stop_auth_scanner, start_account_action_scheduler, stop_account_action_scheduler
    await start_auth_scanner()
    # 启动账号动作调度器（签到 / 同步额度 / refresh_auth 定时刷新；
    # 频率由渠道「账号动作」面板配置，daily/minutes/hours 三档）
    await start_account_action_scheduler()
```
改成：
```python
    if _llm_scheduler_embedded:
        from admin import start_auth_scanner, start_account_action_scheduler
        await start_auth_scanner()
        await start_account_action_scheduler()
```
（`stop_*` 的 import 保留在 shutdown 里，见 2.4。）

**改动点 5 — 孤儿预占回收循环（952-967）**

原文（952-967）整段 `orphan_reservation_reaper = None` + `_reap_orphan_reservations_loop()` +
`asyncio.create_task(...)` 包进 `if _llm_scheduler_embedded:`，并保留 `orphan_reservation_reaper = None`
的初始化在闸门外（shutdown 已按 None 判空）。

### 2.3 server/rate_limiter.py 建议最小改动（**只写建议、未改文件**）

`ModelClientPool.initialize()`（3041-3078）加参数 `start_loops: bool = True`，把 5 个循环
create_task 包进去，账号加载与模型快照刷新始终执行：

```python
    @classmethod
    async def initialize(cls, start_loops: bool = True):
        ...
        await cls.refresh_models(sync_upstream=False)          # 始终执行
        cls._account_init_done.clear()
        cls._account_init_task = asyncio.create_task(          # 始终执行（账号态）
            cls._initialize_builtin_pools(builtin_pools)
        )
        if start_loops:
            cls._refresh_task = asyncio.create_task(cls.refresh_models_loop())
            cls._clean_response_task = asyncio.create_task(cls.clean_response_loop())
            cls._check_task = asyncio.create_task(cls.check_account_loop())
            cls._scheduled_test_task = asyncio.create_task(cls.scheduled_test_loop())
            cls._hourly_stats_task = asyncio.create_task(cls._hourly_stats_loop())
```

要点：
- `refresh_models` 与 `_initialize_builtin_pools` 必须无条件跑（账号态/路由表）。
- `_account_init_done` 由 `_initialize_builtin_pools` 的 finally 置位，闸门语义不受影响。
- `stop()`（3740）对 `None` task 已判空，无需改。

### 2.4 shutdown 段（1032 之后）

当前 shutdown 锚点（main.py 工作区版）：

- `yield` at 1032；`if orphan_reservation_reaper:` 取消 at 1048；
  `if model_metadata_auto_import_task:` at 1150；`if tokenizer_vocab_task:` at 1174。
  这些都是 `if x:` 判空，闸门外置 `None` 后无需改。
- `_shutdown_step("runtime_sync", ...)` at 1203；`auth_scanner` at 1204；
  `account_action_scheduler` at 1205 —— 三个仍无条件执行即可（内部对 None task 判空）。
  若要对称，可对 1204/1205 包进 `if _llm_scheduler_embedded`。
- `ModelClientPool.stop()` at 1226、`request_log_writer.stop()` at 1227 无条件执行。

## 3. 跨进程问题：管理端「立即检测」「立即执行」队列生产者/消费者分居两进程

**核心矛盾**：账号动作队列与定时检测队列都是 `asyncio.Queue` 的**进程内**对象，创建在调度循环
所在进程；而触发按钮落在 HTTP 主进程。拆分后 HTTP 进程内队列为 None，触发会静默/显式失败。

### 3.1 账号动作（「立即执行」）

- 队列对象：`server/admin.py:455-456`（`_account_action_queue` / `_account_action_pending`）。
- 查询/入队（HTTP 进程，生产者）：
  - `run_provider_account_actions_all` —— admin.py:7374，503 判空 at 7389-7391，
    `put_nowait` at 7409-7415。
  - `run_provider_task_now` —— admin.py:7420，account 动作 at 7447 转发到 run-all，
    channel 任务 at 7459 `asyncio.create_task(_run_channel_task(...))`（HTTP 进程直执行）。
- 消费/调度（scheduler 进程，消费者）：`_account_action_worker` admin.py:1405；
  `_account_action_loop` admin.py:1423；start/stop admin.py:1567 / 1583。
- 拆分后果：HTTP 进程队列 None → 每次点「立即执行」回 503「账号动作调度器未启动」；
  反之调度进程的 `_account_action_queue` 无人手动投递。
- 后续处理建议（**不要现在实现**）：
  1. 复用 `runtime_sync` 现有 pubsub 基建，新增 `EVENT_ACCOUNT_ACTION_RUN`；
  2. HTTP 端点把 `(name, action_id, accounts)` publish（保留 `_log_operation` 与幂等 key），
     响应从「入队数」改为乐观「已受理」；
  3. scheduler 进程注册 handler，收到后本地 `put_nowait`，dedup 用调度进程侧
     `_account_action_pending`；
  4. `_action_last_result`（admin.py:458）的「最近执行结果」只在 scheduler 进程，管理端
     读取接口需改为从调度进程/共享存储读（或接受跨进程延迟）。

### 3.2 定时检测（「立即检测」）

- 队列对象：`server/rate_limiter.py:3384-3385`（`_scheduled_test_queue` / `_scheduled_test_pending`），
  **在 `scheduled_test_loop`（3361）内部**创建——loop 不在哪启动，哪就没这队列。
- 生产者（HTTP 进程）：`trigger_scheduled_test_now` 端点 admin.py:8474 →
  `ModelClientPool.trigger_scheduled_test_now`（rate_limiter.py:3123-3157），
  队列未就绪返回 `(-1, None)`（rate_limiter.py:3128-3131）。
- 拆分后果：HTTP 进程队列永远 None → 端点永远回「检测队列尚未就绪，请稍后重试」，
  且比账号动作更隐蔽（不是 503，而是常驻「稍后重试」）。
- 后续处理建议：同样走 pubsub 事件（HTTP publish → scheduler handler 调本进程的
  `ModelClientPool.trigger_scheduled_test_now(name, overrides)`；overrides 走 payload 透传）。
  注意 `_scheduled_test_pending` 去重必须落在 scheduler 进程。

### 3.3 渠道 spec 任务并发去重跨进程失效

`_channel_task_running`（admin.py:465）与 `_action_next_run_at`（admin.py:462）都是进程内
内存态。拆分后：
- `run-now` 的 channel 任务在 HTTP 进程执行（admin.py:7459）、调度循环里的 channel 任务在
  scheduler 进程执行，「同一渠道同一任务不并发跑」的去重（admin.py:1474-1477 检查/登记）
  会失效——两个进程可能同时跑同一个分钟级浏览器任务。
- 建议后续把 channel 任务的执行也收编到 scheduler 进程事件里，或在 Redis/DB 加跨进程锁。

## 4. 其它提醒

- **可读状态快照分进程**：`_last_health_check_at` / `_last_scheduled_test_triggered_at`
  （rate_limiter.py:2736/2739，任务注册表 last_run_at 展示用）拆分后只在 scheduler 进程更新，
  HTTP 进程读这些展示接口会拿到空/旧值——需随事件流同步或改为读 DB。
- **账号状态在两侧加载**：`initialize(start_loops=False)` 仍会 `refresh_models` +
  `_initialize_builtin_pools`（init_all 做认证体检），主进程与 scheduler 进程各做一次体检，
  属已知可接受重复；若在意启动窗口 PG 压力可将「加账号→体检」与「起循环」进一步拆成
  `load_accounts()` / `start_loops()` 两个方法（不在本次范围）。
- **一次性 DB 迁移只归主服务**：旧渠道 chat_protocols 写回（main.py 640-663）、
  下架内置渠道改代码渠道（main.py 132-157 定义、669 调用）两条迁移留在 main.py，
  `loops._bootstrap_providers` 只做内存规范化、不写库。
- **启动口径**：生产部署顺序上建议先起主服务（跑迁移）再起 scheduler，避免 scheduler
  抢跑时读到迁移前配置（本实现已容忍，只会 fallback CustomProvider + warning）。

## 5. 运行方式

```bash
# 独立进程
python -m llm.scheduler          # 仓库根下；.venv/Scripts/python.exe -m llm.scheduler
# 主进程关闭内嵌
LLM_SCHEDULER_EMBEDDED=false python main.py
```