# 跨进程同步子系统设计（Sync Registry）

> 状态：设计稿，未动代码。日期 2026-12-14。
> 起因：网关进程 CPU/内存异常排查中发现跨进程一致性靠「手写对账 + 无版本门控」维持；
> 12 个对账每 60s 无条件全量重载、32 个 publish 无一处传 version、角色不分进程。
> 本文把这个机制收口成一个子系统，替换现有 14 个 reconciler + 16 个 handler 的散装写法。

## 0. 一句话结论

现有机制**方向是对的**（pubsub 增量 + 对账兜底），但三个关键点没有落地成框架行为：
角色订阅、变更检测、版本来源。结果是「机制在、接线没人」，只能靠每 60s 全量重灌保正确性。
本方案把它改造成：**声明式实体注册表 + DB 触发器保证版本可信 + 探针式分级对账 + 角色订阅 + 漂移自检**。

---

## 1. 现状盘点（代码级证据）

### 1.1 三份互相不通气的机制

| 机制 | 位置 | 现状问题 |
| --- | --- | --- |
| 事件推送 | `server/runtime_sync.py` publish / `_dispatch` | `version` 参数 32 个调用点**无一处传值**，全用 `time.time()`；跨进程时钟偏斜会误丢消息，故 `config.py:265` 的 API Key 快照事件刻意不带 name 绕开去重 |
| 对账兜底 | `server/runtime_handlers.py:842` 注册 14 个 | 只有 2 个做变更检测（catalog 比指纹、tokenizer 比 updated_at），其余 12 个无条件全量重载 |
| 角色划分 | `runtime_handlers.register_all()` | 一份无差别注册表，main / gateway / scheduler 三进程订同一批；网关被迫对账它零引用的市场/节点目录 |

### 1.2 各实体的版本来源现状

| 实体 | 数据源 | 版本来源 | 可用性 |
| --- | --- | --- | --- |
| 渠道配置 | `provider_configs` | `updated_at` | 有（列存在，写路径已 now()） |
| 渠道账号 | `provider_configs.config.accounts` | 同渠道 `updated_at` | 有（与渠道同源） |
| 模型组/元数据 | `model_groups` | `updated_at` | 有 |
| 主配置 | `app_config['main']` | `updated_at` | 有 |
| Header 模板 | `app_config['header_templates']` | `app_config.updated_at` | 有 |
| 模型规则模版 | `app_config['model_rule_templates']` | 同上 | 有 |
| 限流策略 | `provider_limit_policies` | `updated_at` | 有 |
| 词表 | `tokenizer_vocabs` | `updated_at` | 有（已按它判断） |
| 模型行 | `provider_models` | **无** | 缺：表无 updated_at |
| API Key | `api_keys` | **无**（只有轮换时 +1 的 version、created_at） | 缺：表无 updated_at |
| 冻结态 | Redis `limit:cooldown:*` | TTL 本身 | 无行版本，只能 SCAN + TTL 比对 |
| 代理池 | `app_config['main'].proxies` | 同主配置 | 有 |
| 节点/移动端/设备版本、渠道目录 | `app_config` 各 snapshot key | `app_config.updated_at` | 有，但**网关不需要** |

### 1.3 角色归属（按 `docs/architecture.md` §14.1 既有判据）

| 实体 | main | llm-gateway | llm-scheduler | 依据 |
| --- | --- | --- | --- | --- |
| 渠道配置 / 账号 | 是 | 是 | 是 | 三进程都有池 |
| 模型组/元数据 | 是 | 是 | 是 | /v1/models 与选路 |
| 模型行 | 是 | 是 | 是 | 选路 |
| API Key | 是 | 是 | 是 | 鉴权 / 计费 |
| 冻结态 | 是 | 是 | 是 | 选路 |
| 限流策略 | 是 | 是 | 是 | 选路 |
| 主配置 / 代理池 | 是 | 是 | 是 | 出站 |
| Header 模板 | 是 | 是 | 是 | 请求头拼装（`rate_limiter.py:4392`） |
| 模型规则模版 | 是 | 是 | 是 | 渠道模型名改写 |
| 词表 | 是 | 是 | 是 | token 估算 |
| **节点/移动端/设备版本、渠道目录** | 是 | 否 | 否 | 市场/节点域，网关零引用（grep 已验证） |

---

## 2. 方案总览：五个件

```
  ┌──────────────────────────────────────────────────────────┐
  │ 件1 实体注册表 SyncEntity（声明式，替代 14 reconciler + 16 handler）│
  └───────────────┬──────────────────────────────────────────┘
                  │
   ┌──────────────┼───────────────┬─────────────────┬──────────────┐
   ▼              ▼               ▼                 ▼              ▼
 件2 版本源      件3 分级对账     件4 角色订阅      件5 漂移自检
 (PG 触发器)     (探针→变更才载入)  (进程声明集合)     (抽样比对+告警)
```

### 件 1 — 实体注册表（SyncEntity）

每个同步实体一条声明，框架统一生成 handler 与 reconciler：

```python
@dataclass(frozen=True)
class SyncEntity:
    name: str                    # 实体标识，如 provider_config
    event_type: str              # 对应 runtime_sync.EVENT_*
    version_probe: VersionProbe  # 怎么查版本（见件2）
    load: LoadFn                 # 怎么把权威值载入内存（支持单项/全量）
    subscribers: frozenset[str]  # 哪些角色需要：main / gateway / scheduler
    reconcile_seconds: int       # 兜底对账间隔
    full_reload_seconds: int     # 全量兜底间隔（0=不做）
    scope: str                   # item（按 name 单项）或 global（整表）
```

注册表就是一张 `tuple[SyncEntity, ...]`，是**唯一真相源**：新增实体只需加一行，
不再出现「写了 handler 忘了 reconciler」或「忘了加进 register_all」。

### 件 2 — 版本源：PG 触发器（回应「怕有人不按规范做」）

**不靠应用代码手动 bump**——32 个写路径总会漏。改为数据库层保证：

```sql
-- 给缺列的表补 updated_at
ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT now();
ALTER TABLE provider_models ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT now();

-- 统一触发器函数（幂等创建）
CREATE OR REPLACE FUNCTION sync_touch_updated_at() RETURNS trigger AS $$
BEGIN
  NEW.updated_at := now();
  RETURN NEW;
END; $$ LANGUAGE plpgsql;

-- 逐表挂触发器（BEFORE UPDATE；INSERT 走列 DEFAULT）
CREATE TRIGGER trg_touch_updated_at BEFORE UPDATE ON api_keys
  FOR EACH ROW EXECUTE FUNCTION sync_touch_updated_at();
-- 同理 provider_models / provider_configs / model_groups / provider_limit_policies / tokenizer_vocabs / app_config
```

**效果**：无论哪个应用代码写库、哪怕有人直接进 psql 改值，`updated_at` 都会变。
「谁没按规范做」这个风险类别**在机制上消失**——因为规范不再靠人守。

> 注意：触发器只覆盖 UPDATE/INSERT，**不覆盖 DELETE**。删除由探针的「行消失」感知，
> 因此 item 级探针必须返回「现存行的版本列表」，而非只查「大于上次版本的行」——
> 否则删除永远发现不了。这是实现时的硬约束，写进代码注释。

### 件 3 — 分级对账：探针 → 变了才载入

框架统一跑一个对账循环，每个实体走三步：

1. **探针**（每轮必跑，极轻）：
   - `scope=global`：`SELECT max(updated_at) FROM <table>`，一次索引扫描
   - `scope=item`：`SELECT name, updated_at FROM <table>`（只取两列，不搬 JSONB），与内存已见版本 diff
2. **比对**：无变化直接跳过，日志记 skip 计数。
3. **载入**：有变化才调 load；item 级走单项载入（只重灌变化的那一个渠道/Key），
   全量只留给启动与低频兜底。

**分级节奏**（建议值，均可配）：

| 实体类 | 事件路径 | 探针间隔 | 全量兜底 | 理由 |
| --- | --- | --- | --- | --- |
| API Key | 毫秒 | 60s | 15min | 鉴权错判代价高（401 / 越权） |
| 渠道/账号/模型行/冻结态/限流策略 | 毫秒 | 60s | 15min | 选路正确性 |
| 模型组/主配置/模板 | 毫秒 | 180s | 15min | 变更低频 |
| 词表 | 毫秒 | 600s | 无 | 极低频 |
| 市场/节点目录 | 毫秒 | 600s | 无 | 仅 main 订阅 |

**关键收益**：探针与载入分离后，无变化的一轮成本从「全表读 + 重建内存对象」降到
「一条 max() 或两列列表查询」。这正是当前 12 个 reconciler 的浪费所在。

### 件 4 — 角色订阅

进程启动时声明角色，框架按 `subscribers` 过滤：

```python
# llm/gateway/runtime.py
runtime_handlers.register_for_role("gateway")
# main.py / llm/scheduler/loops.py
runtime_handlers.register_for_role("main")   # 或 scheduler
```

网关的集合自然不含市场/节点四件套——**在声明表里就归 main**，不是在 register_all 里删特例。

### 件 5 — 漂移自检

对账放宽后必须能回答「我的内存到底新不新」。每 10 分钟抽样：

- 取 N 个实体的内存版本 vs 探针版本，不一致则 warning + 立即强制重载该实体；
- 暴露 `/admin/sync/status`：每实体 last_reconcile_at / last_change_at / skip_count / drift_count。

价值：把「同步可能失效」从玄学变成可观测告警。将来任何新实体没接好，一眼能看到。

---

## 3. 迁移映射表（P1 的依据）

| 现 reconciler | 实体名 | scope | 现行为 | 迁移后 |
| --- | --- | --- | --- | --- |
| `_reconcile_catalog` | model_catalog | global | 比指纹（已有变更检测） | 保留指纹，改走统一探针 |
| `_reconcile_providers` | provider_config | item | 全量重载 + 逐渠道回写 Redis | 探针变化才载入；**去掉回写** |
| `_reconcile_cooldowns` | cooldown | global | 每 5 轮 SCAN Redis | 保留 SCAN，间隔统一由注册表管 |
| `_reconcile_provider_models` | provider_models | item | 每 5 轮全表读 | 探针 updated_at 变化才读 |
| `_reconcile_api_keys` | api_keys | global | 全表重灌 | 探针 max(updated_at) |
| `_reconcile_main_config` | main_config | global | 重读 app_config | 探针 |
| `_reconcile_header_templates` | header_templates | global | 重读 | 探针 |
| `_reconcile_model_rule_templates` | model_rule_templates | global | 重读 | 探针 |
| `_reconcile_limit_policies` | limit_policy | item | 每 5 轮逐渠道回源 | 探针变化才回源 |
| `_reconcile_channel_catalog` | channel_catalog | global | 全量重读 | **仅 main 订阅** |
| `_reconcile_node_release` | node_release | global | 全量重读 | **仅 main 订阅** |
| `_reconcile_mobile_release` | mobile_release | global | 全量重读 | **仅 main 订阅** |
| `_reconcile_device_control_release` | device_control_release | global | 全量重读 | **仅 main 订阅** |
| `_reconcile_tokenizer_vocabs` | tokenizer_vocab | global | 已比 updated_at | 保留 |
| `proxy_runtime.refresh` | proxy_pool | global | 重读主配置 | 并入 main_config 探针 |

事件 handler 全部保留，但改由注册表驱动注册（不再手写两份列表）。

> 附：`EVENT_SERVER_RELEASE` 目前**无任何 handler 注册**（`server_release_catalog.py:99/230` 只发不收），
> 属于已死的广播。迁移时要么补订阅，要么删掉——不要让它继续存在却无人消费。

---

## 4. 分阶段落地

| 阶段 | 内容 | 验证 | 回滚 |
| --- | --- | --- | --- |
| P0 | 补 updated_at 列 + 建触发器 + 挂全部表 | 直接 psql UPDATE 后 updated_at 变化 | 删触发器即可，无应用代码依赖 |
| P1 | 建 SyncEntity 注册表，14 个 reconciler 迁移进去，**语义保持不变**（仍全量） | 行为与迁移前一致；现有测试全绿 | 保留旧 register_all 作为开关回退 |
| P2 | 角色订阅：register_for_role()，网关剔除市场/节点四件套 | 网关注册集只剩请求链路实体 | 角色参数默认 main，回退无感 |
| P3 | 探针化：对账改「探针 → 变化才载入」，单项优先 | 对账 DB 查询量从全表降到单条索引读 | 每实体 probe_enabled 开关 |
| P4 | 漂移自检 + /admin/sync/status | 制造一次不一致，10 分钟内告警 | 只读功能，删掉即可 |

### 为什么 P1 先做「语义不变」的重构

把 14 个散装 reconciler 收进注册表，本身就是一次高风险重构。如果同时改行为（加探针），
出问题时无法区分是「框架迁移错」还是「探针逻辑错」。所以 P1 只搬家不改行为，
P3 才动语义——两个阶段各自可独立验证、独立回滚。

---

## 5. 风险与对策

| 风险 | 对策 |
| --- | --- |
| 触发器影响写库性能 | BEFORE UPDATE 只改一个字段；先在单表验证再加表 |
| 探针漏判（某写路径绕过表） | 保留低频全量兜底（P3 里每实体仍有 full_reload_seconds，默认 15 分钟） |
| 角色划分错误（某进程实际需要但被剔除） | P2 上线前逐个 grep 消费点；漂移自检兜底 |
| app_config 多 key 共用一行，探针粒度粗 | 接受：这些配置变更低频，粗粒度只影响「一次多改」，无正确性问题 |
| 冻结态在 Redis 无行版本 | 保持现有 SCAN + TTL 比对，不强行套版本模型 |
| 删除不可见（触发器只覆盖写） | item 级探针返回现存行全集做 diff，不依赖 updated_at > last_seen |

---

## 6. 不在本方案范围

- 不改选路 / 重试 / 计费语义。
- 不改 pubsub 传输层（频道、消息格式不变）。
- 不动请求热路径的缓存读取方式（仍读内存快照）。
- 网关会话记忆表清理（`_session_affinity`）是独立问题，另案处理。

---

## 7. 观测指标（上线前后对比）

| 指标 | 现状 | 目标 |
| --- | --- | --- |
| 网关每 60s 对账的 DB 读量 | 全表读 x 12 实体 x 3 worker | 探针查询 x 12 x 3（量级降 2 个数量级） |
| 网关对账涉及的 Redis 写 | 每渠道一次 SET x 3 worker | 0（去掉回写） |
| 网关注册的对账数量 | 14 | 10（剔除四件套） |
| publish 传 version 的比例 | 0/32 | 全部（写路径带 updated_at） |

---

## 8. 待确认的两个决策点

1. **接受 PG 触发器**？这是「版本可信」的机制保证。不接受则退回「约定 + 骨架」，
   重新回到「有人不按规范」的风险。
2. **全量兜底的最低频率**？建议探针 60s + 全量 15 分钟双档。
   这决定「直接改库、不经管理端」的变更最长多久可见。

---

## 9. 落地记录（2026-12-14，P0–P4 已完成）

### 9.1 实际改动

| 阶段 | 文件 | 内容 |
| --- | --- | --- |
| P0 | `server/db.py` | 新增 `ensure_sync_version_sources()`：给 `api_keys` / `provider_models` 补 `updated_at` 列；建 `sync_touch_updated_at()` 触发器函数，挂到 7 张同步表（`provider_configs` / `model_groups` / `provider_limit_policies` / `tokenizer_vocabs` / `app_config` / `api_keys` / `provider_models`）。幂等：列用 `IF NOT EXISTS`，触发器查 `pg_trigger` 后建 |
| P1 | `server/sync_registry.py`（新） | `SyncEntity` 声明结构 + `register_entities()` + `entities_for_role()` |
| P1 | `server/runtime_handlers.py` | 新增 `SYNC_ENTITIES`（16 个实体，声明式唯一真相源）；`register_all()` 改为委托注册表（等价 `ROLE_ALL`）；新增 `register_for_role()` |
| P2 | `llm/gateway/runtime.py`、`llm/scheduler/loops.py`、`main.py` | 三处 `register_all()` → `register_for_role(ROLE_GATEWAY/ROLE_SCHEDULER/ROLE_MAIN)` |
| P3 | `server/sync_probes.py`（新） | 探针：`table_stamp()` 返回 `(count, max(updated_at))`，`config_key_stamp()` 查 app_config 单键 |
| P3 | `server/sync_registry.py` | `reconcile_due()`：间隔门控 + 探针比对 + 低频全量兜底；探针异常退化全量 |
| P3 | `server/runtime_sync.py` | `_reconcile_loop` 在调用每个 reconciler 前询问 `reconcile_due()` |
| 附 | `server/config_store.py`、`server/config.py` | `list_providers_async(write_cache=False)`：对账路径不再逐渠道回写 Redis |
| 附 | `server/runtime_handlers.py` | `_reconcile_providers` 改调 `reload_from_db(write_cache=False)` |
| P4 | `server/sync_registry.py` | `sync_status()` + `drift_report()`（never_run / stale / probe_errors 三类漂移） |
| P4 | `server/admin.py` | `GET /admin/sync/status`：返回角色、各实体状态、漂移清单 |
| 测试 | `tests/test_sync_registry.py`（新） | 6 条：无探针恒跑、探针变了才跑、探针失败退化、未变化持续跳过、间隔门控、未登记恒跑 |

### 9.2 落地时发现并修正的两个坑

**坑 1：双节流叠加。** `_reconcile_provider_models`、`_reconcile_cooldowns`、`_reconcile_limit_policies` 三个函数内部自带「每 5 轮才真正干活」的计数器（`_PROVIDER_MODELS_RECONCILE_EVERY` 等）。若给它们的实体声明 `reconcile_seconds=300`，实际生效就是 300s × 5 轮 = 25 分钟才回灌一次——比重构前（60s × 5 = 5 分钟）慢 5 倍，属于**静默劣化**。
已修正：这三个实体门控取基础 tick 60，并去掉其中两个的探针（它们本来靠内部节流控制查库频率，再叠探针会让「跳过」和「节流」互相掩盖）。代码里留了注释说明为什么不能填大值。

**坑 2：`drift_report()` 会写脏 `_runtime`。** 初版用 `_runtime_for(name)`（会 `setdefault` 建条目），导致「从未跑过」的实体在自检时被创建为空条目，永远报 `never_run`。已改为 `_runtime.get()` 只读。

### 9.3 语义等价性验证

- 重构前 14 个 reconciler，`register_all()` 注册顺序被 `tests/test_model_catalog_runtime_sync.py::test_register_all_is_idempotent` 逐项断言；`SYNC_ENTITIES` 的声明顺序按该顺序排列，`ROLE_ALL` 下注册结果完全一致。
- 相关测试 62 条全绿（含 `test_account_reconcile_removal` 的 6 条反向对账用例、`test_runtime_state_restore`、`test_gateway_runtime_lifecycle`）。
- 全量测试跑出 57 条失败，已用「备份改动 → `git checkout` 回滚 → 重跑」确认**全部为既有失败**（如 `preview_routing` 方法不存在、`static/admin.html` 缺失、spec 测试），与本次改动无关。

### 9.4 效果（预期，待线上实测）

| 指标 | 改前 | 改后 |
| --- | --- | --- |
| 网关注册的对账数 | 14 | **10**（剔除市场/节点四件套） |
| 网关每 60s 的配置对账 | 全表读 + 逐渠道 json.dumps+Redis SET | 探针 `SELECT count(*), max(updated_at)`，无变化即跳过 |
| 对账涉及的 Redis 写 | 每渠道一次 SET × 每 worker | **0** |
| 全量重载触发条件 | 每 60s 无条件 | 版本变化 或 15 分钟兜底 |

### 9.5 未做（下一批）

- `publish()` 的 32 个调用点仍未传真实 `updated_at`（目前靠本机时钟）。事件去重仍可能因时钟偏斜误丢，但已有探针对账兜底，优先级下降。
- `_reconcile_cooldowns` / `_reconcile_provider_models` / `_reconcile_limit_policies` 的内部「每 5 轮」节流尚未移除（与门控职责重叠）。建议后续把它们改成「探针驱动」，删掉内部计数器。
- `EVENT_SERVER_RELEASE` 仍是无 handler 的死广播，未处理。
- 漂移自检只暴露在 HTTP 端点，未接入通知中心。

