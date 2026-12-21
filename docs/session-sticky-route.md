# 会话线路记忆（session sticky route）

> 目标：同一会话的请求尽量复用同一条线路（渠道+账号+模型），拿上游 prompt cache 命中收益；
> 固定的触发条件只由该渠道 spec 的 `allow_session_sticky_route(p, body)` 判断；
> 报错/不可用就退出该线路。记忆存 Redis，跨 worker 一致。2026-12-16 改为统一「策略分组」模型。

## 1. 和现有机制的关系

| 机制 | 钉什么 | 粘性 | 不可用/失败时 | 开关 |
|---|---|---|---|---|
| `session_pin` | 渠道+账号 | 硬过滤，**不换号** | 报 `session_pinned_account_unavailable` | 渠道级 `session_pin` / `PIN_SESSION_ACCOUNT` |
| 会话线路记忆 | 渠道+账号+模型 | 固定时 **100%**；走过一次时**软升权** | **删缓存，切到原策略分组** | spec 方法 `allow_session_sticky_route(p, body)` |
| `_session_affinity` | 渠道+账号 | 软升权 ×1.3，10 分钟 | 照常换 | 无（默认开启） |

会话线路记忆与 `session_pin` 是互补关系：会话线路先作为**策略分组**插入（见 §3），`session_pin`
在分组内部的 `_prepare_and_reserve` 里硬过滤。两者同时命中时，`session_pin` 是更强约束（不换号）。

## 2. 存储（Redis，跨 worker 共享）

| 键 | 内容 | TTL |
|---|---|---|
| `session:route:{session_id}:{model}` | JSON `{provider_name, username, routed_model, upstream_model_id, ts}` | 24h（每次成功续期） |
| `session:route:index:{session_id}` | 集合，成员 `{provider}\\x1f{username}\\x1f{model}` | 随成员维护 |

- 读写走 `RedisLimitBackend`（`limits/backend.py`）：`remember_session_route` / `get_session_route` /
  `get_session_routes` / `release_session_route` / `clear_session_routes`。
- **路由 = 渠道 + 账号 + 模型**：`routed_model` 是请求实际发给上游的成员模型（组请求时是展开后的成员），
  `upstream_model_id` 是渠道行声明的上游模型名（可选）。旧缓存没有这两个字段时按请求模型退化。
- 选路侧一次请求只读一次 Redis：`_get_available_client_with_provider` 开头 `_load_session_routes_into_scope`
  把该会话的全部模型线路读进 `routing_redis_state()["cache"]`，分组判定与评分都读这份请求作用域缓存。
- 写（成功记账/解钉）是异步任务（`_schedule_session_route_write` / `_schedule_session_route_delete`），
  不阻塞请求；失败只记日志。
- 不存进程内存：同一会话的请求落到任意 worker 都读同一份 Redis 记忆。

## 3. 策略分组模型（唯一接入点）

选路按「策略分组」进行：每次候选收集就是一个分组，按序尝试，前一个分组预占失败才进下一个。
会话线路记忆只在**分组层**处理一次，不改变各分支的收集/评分/预占逻辑：

1. **固定（spec `allow_session_sticky_route(p, body)` 返回 `True`）**：把记忆路由单独作为**第 1 个分组**，
   只含该路由（`_session_route_candidates_for` 用 `restrict_to_entries` 收单条候选），其余策略分组顺延。
   - 第 1 分组不可用（无候选或预占失败）→ **退出条件**：删缓存，本次继续走原策略分组。
2. **走过一次（spec 未要求固定，只是记过路线）**：把记忆路由**注入第 1 分组**的候选列表参与竞争
   （`_inject_session_route_candidates`，去重），并按 `SESSION_ROUTE_FACTOR=2.0` 软升权（保留 ×2 概率）。
3. **无记忆**：不插入任何分组，行为与改造前完全一致。

四个选路分支（专用线路 entries / 模型随机成员 / 模型组合并候选 / 真实模型方案链）都复用
`route_kind` 与 `boost_candidates`：固定分组在分支之前处理，走过一次则注入各自第 1 分组。

### 触发条件（固定，必须同时满足）

1. 请求带 `session_id` 与 `model`，且 Redis 里有该会话该模型的记忆线路。
2. **spec 允许**：记忆线路所在渠道的 spec 定义了 `allow_session_sticky_route(p, body)` 方法，
   框架把本次请求的完整 `body` 传进去，返回 `True` 才固定；未定义该方法或返回 `False` 都走「走过一次」。

是否新会话等业务条件完全交给 SPEC 判断，框架不记录首见时间、不按会话年龄增加固定门槛。
线路缓存的 24h TTL 只负责清理过期记忆，不用于判定会话新旧。

分组收集不受模型策略的渠道白/黑名单约束（用户口径：`_session_route_candidates_for` 传空白/黑名单），
但仍走完整可用性门：冻结/禁用/额度/窗口/账号白名单、API Key 渠道白/黑名单、TPM 等。
**显式专用线路（`route` 参数）是调用方硬约束**：记忆路由不在它放行的 entry 里（`_entry_admits_session_route`）
时本次不参与会话分组（也不删缓存，别的请求仍可能用它）。
压缩请求（`compression` 策略）与测试/探测（`is_test`/`is_probe`）不走会话线路分组，避免用记忆路由覆盖压缩模型列表。

选路顺序：会话线路固定分组（如有）→ 策略分组链（session_pin → 协议亲和 → 上游模型亲和 → 策略排序）。
`_avoid_last_provider` 遇到会话已记住的渠道不避让，否则「相邻两轮交叉」会直接踢掉粘性。

### 记忆键与成功记账

记忆键统一用**客户端原始请求模型**：备份组/方案降级时选路的 `model_id` 会变成备份组名或
`组名#scheme:N`，选路（`session_route_model` 参数）、成功记账（`record_account_success(..., session_route_model=..., routed_model=...)`）
与失败解钉（`_handle_attempt_failure(..., session_route_model=...)`）三处都按原始请求模型取键。
聊天、媒体、TTS、embedding 四条成功链路都把 `route_info["routed_model"]` 传给 `routed_model`，
保证缓存存的是实际走的那条完整路由。

### SPEC 侧写法

```python
class MyChannel:
    @staticmethod
    def allow_session_sticky_route(p, body):
        # body = 本次请求的完整请求体（含 model/messages/stream 等）
        # 返回 True 才允许该渠道进入会话线路固定分组。
        messages = (body or {}).get("messages")
        if not isinstance(messages, list) or not messages:
            return False
        return len(messages) > 1   # 示例：已有历史（续聊）才固定
```

- 只要定义了这个方法，框架就认为该渠道「可能允许固定」，分组判定时调用它并把 body 传进去。
- 不再使用任何类级旗标（没有 `STICK_SESSION_ROUTE`、没有渠道配置 `session_sticky_route`）。
- 适配器只在 spec 声明该钩子时才注入 `allow_session_sticky_route` 方法，未声明的渠道不存在该方法。

### 已采用该模式的渠道

| 渠道 | 判定 |
|---|---|
| `capy`（`specs/channels/capy_code_channel.py`） | 请求里已有历史（`len(messages) > 1`）才固定；单条用户消息的新对话不固定 |
| `free-pi`（`specs/channels/free_pi_code_channel.py`） | 同上；已删除旧的 `PIN_SESSION_ACCOUNT` 类旗标，改由本方法声明 |

### 未声明该方法的渠道

不固定（不插入独立分组），但**仍会提高同会话命中同一线路的概率**：

| 策略 | 行为 |
|---|---|
| `intelligent` / `fast_intelligent` | 记忆线路的候选评分乘 `SESSION_ROUTE_FACTOR=2.0`，按权重抽取——偏向但不保证；`fast_intelligent` 还有 20% 探索轮会忽略权重 |
| `sequential` / `random_member` / `random_all` / `model_random` | 记忆路由注入第 1 分组参与竞争，不读评分因子；`_avoid_last_provider` 在「会话已记住该渠道」时取消避让 |
| 模型组普通策略 | 记忆路由注入合并后的第 1 分组参与竞争 |
| 压缩选路（`_select_largest_context`） | 不走会话线路分组，按窗口从大到小 |

软升权按 **provider+username+routed_model** 匹配：路由是三元组，模型不同则不升权；
固定分组才按 `session:route:{session_id}:{model}` 精确取记忆。Redis 不可用或没有选路作用域时整条链路退化为无粘性。

## 4. 命中之后

- 固定分组命中：只走记忆路由，成功后 `record_session_success` 续期 TTL。
- 走过一次命中：评分提升但不保证选中；选中后成功续期，选中别的则成功覆盖记忆为新线路。
- 分组的候选 `route_info` 打 `session_route="sticky"` / `"boost"` 标记便于排查。

## 5. 退出（删缓存）逻辑

| 触发 | 动作 | 原因 |
|---|---|---|
| 固定分组无候选（路由被冻结/禁用/额度/窗口挡下） | 删缓存，本次继续走原策略分组 | 用户口径：线路不可用就清缓存 |
| 固定分组预占失败（并发满等） | 删缓存，本次继续走原策略分组 | 用户口径：报错就清缓存 |
| 走过一次但记忆路由不可用 | 删缓存，本次走原分组 | 不用不可用线路 |
| 请求失败（非内层重试） | 解钉该线路（`release_session_route`，按 渠道+账号+模型 精确匹配） | 用户口径：报错就清缓存 |
| 账号 401（凭据死） | 解钉（同一处失败收口） | 不会自愈 |
| 请求成功但走的是别的线路 | 覆盖记忆为新线路 | 自然迁移 |
| 本次重试排除（并发满/429 等瞬态，`excluded_accounts`） | **不解钉**，本次走别的，下次还先试原线路 | 抖动不该导致漂移 |
| TTL 到期 | Redis 自动过期 | 兜底 |
| 显式会话退出 | `clear_session_route_cache(session_id)` | 客户端/上层可调用 |

说明：网关层目前没有「会话结束」信号（客户端只带 session_id 头，无 end/close 事件），
所以「退出」由以上条件驱动；`clear_session_route_cache` 是留给上层/未来的显式入口。

## 6. 边界

- 无 session_id（客户端不带任何会话头）时不记、不固定，行为与现状一致。
 - 模型组/模型策略请求：记忆键是**客户端原始请求模型**（组名或真实模型名），备份组与方案降级不会换键；
   固定分组按 渠道+账号+模型 匹配，压缩请求走各自候选，不与固定分组冲突。
- Redis 不可用：读降级为空（不粘线路），写失败只记日志。
- `allow_session_sticky_route` 抛异常按「不允许固定」处理，不影响正常选路。
- body 传递：聊天主链路走 `request_ctx["body"]`（= `client_request_body`），媒体/TTS/embedding 链路通过
  `acquire_client_with_provider(..., request_body=body)` 传入；两者都汇到分组判定时的 `_pin_body`。

## 7. 代码位置

| 内容 | 位置 |
|---|---|
| SPEC 钩子注册 | `providers/code_spec.py` `allow_session_sticky_route`（HOOK_ALIASES + 适配器 + presence 注入） |
| Redis 读写 | `limits/backend.py` `remember_session_route` / `get_session_route` / `get_session_routes` / `release_session_route` / `clear_session_routes` |
| 常量与状态 | `rate_limiter.py` `SESSION_ROUTE_TTL` / `SESSION_ROUTE_FACTOR` |
| 请求作用域缓存 | `_session_routes_cached` / `_load_session_routes_into_scope` |
| 分组类型判定 | `_session_route_group_kind`（`sticky` / `boost` / `None`） |
| 完整路由解析 | `_session_route_sticky_route` |
| 记忆路由候选收集 | `_session_route_candidates_for`（忽略模型策略白/黑名单，走可用性门） |
| boost 注入 | `_inject_session_route_candidates`、`_select_first` |
| SPEC 判定调用 | `_provider_allows_session_sticky_route` |
| 记账与释放 | `_remember_session_route` / `release_session_route` / `clear_session_route_cache` |
| 软升权 | `_session_route_factor`（被两个评分函数调用，按 渠道+账号+模型 匹配） |
| 分组接入点 | `_get_available_client_with_provider`（分支前处理固定分组，各分支注入 boost） |
| 失败解钉 | `llm/gateway/endpoints.py` `_handle_attempt_failure` |
| 测试 | `tests/test_session_sticky_route.py`、`tests/test_real_model_provider_filter.py` |
