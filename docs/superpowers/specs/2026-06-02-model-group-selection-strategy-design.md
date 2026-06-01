# 模型组选择策略设计

## 目标

为模型组提供"成员怎么选"的可配置策略。当前模型组调用固定走"按 members 列表顺序逐个试调用 + 成员内账号加权/限流"。

新增三个互斥策略：

- `sequential`：顺序（按 members 列表逐个尝试，成员内走现有账号逻辑）。与现状一致。
- `random_member`：渠道随机。随机抽一个成员作为起点；同成员内仍走现有账号逻辑。
- `random_all`：全部随机。从所有 `(member, provider, account)` 候选里随机抽一个。

策略不改变成员内账号权重/限流的行为；它只决定"下一个起点是哪个"。

## 范围

- 在 `model_groups` 表新增 `selection_strategy` 列，默认 `'sequential'`。
- 选路层根据策略重排或打乱候选。
- 管理端模型组详情弹层增加下拉单选。
- 复制模型组、GET model-routing、PUT model-routing 都把字段串起来。

不在范围：

- 不改账号权重 / RPM / TPM / 限流逻辑。
- 不改"成员不可用"和"429"的现有语义。
- 不动管理端模型元数据页面、provider 刷新、渠道配置。
- 不加顺序/随机之外的策略（不做 sticky session / 优先级 / 健康感知轮询）。

## 数据模型

`db.py` 的 `model_groups` 表新增列：

```sql
ALTER TABLE model_groups
    ADD COLUMN IF NOT EXISTS selection_strategy TEXT NOT NULL DEFAULT 'sequential';
```

`PostgresClient.normalize_model_group` 把新字段落进 dict；缺省 / 非法值都按 `'sequential'` 存。`_model_group_row` 把它读出。`list_model_groups` / `get_model_group` / `upsert_model_group` 的 SELECT/INSERT 列表同步加 `selection_strategy`。

合法值集合：

```python
SELECTION_STRATEGIES = ("sequential", "random_member", "random_all")
```

## 校验与默认值

`admin.py` 的 `_validate_model_routing` 对每个 group 校验 `selection_strategy`：

- 不存在 → 视为 `'sequential'`。
- 值不在枚举里 → `HTTP 400 "selection_strategy 必须是 sequential / random_member / random_all"`。

`config.py` 新增工具方法：

```python
@classmethod
def get_model_group_strategy(cls, name: str) -> str:
    group = cls.get_enabled_model_groups().get(name) or {}
    raw = (group.get("selection_strategy") or "sequential").strip()
    return raw if raw in ("sequential", "random_member", "random_all") else "sequential"
```

`rate_limiter.py` 在拉取"组内成员 + 渠道 + 账号"候选前调用它。

## 选路代码改动

只动 `rate_limiter.py` 的 `ModelClientPool`：

1. `ModelClientPool._get_available_client_with_provider()` 在生成 `candidate_models` 后读取策略：

   ```python
   strategy = config.Config.get_model_group_strategy(model_id)
   ```

2. 把"决定起点"独立成小函数 `_pick_start_index(strategy, member_count) -> int`：

   - `sequential` → `0`。
   - `random_member` → `random.randrange(member_count)`。
   - `random_all` → 不在这里用，后续在候选层处理。

3. `collect_candidates()` 现在按 `_candidate_models` 顺序遍历。把循环改成"从 `start_index` 起按 `(member, provider, account)` 三元组收集候选项"，再补"从 0 到 `start_index`"的剩余部分；过滤规则保持不变（group 白/黑名单、key 白/黑名单、TPM、quota、`can_accept`）。

4. `reserve_from_candidates()` 保持现状：从候选里抽一项 reserve，失败则把该项剔除并继续。若策略是 `random_all`，则在每次新进入 `_get_available_client_with_provider`（包括它因 429 触发 `return await cls._get_available_client_with_provider(model_id, exclude_accounts, messages, route, api_key)` 递归的入口）对候选执行一次 `random.shuffle(candidates)`。同一次调用内的失败剔除后不再重复 shuffle。

5. `random_member` 不再 shuffle 候选；它只是把"先试谁"换成随机起点。重试时不再次随机（避免每次都换起点、丢失顺序试调语义）。

不动的部分：

- `collect_candidates` 内部对每个 member 的 (provider, account) 排序、过滤、TPM/quota/can_accept 检查。
- `_weighted_pick` 仍被 `collect_candidates` 不使用到时由 `reserve_from_candidates` 调用；它继续处理"成员内账号 + 权重"问题。
- `route` 专用线路入口（`_route_entries`）保持原行为，不应用策略；专用线路本身已有显式顺序。
- 错误路径：`NoAvailableAccountError(429)` 文案不变。

`get_client` / `get_client_with_provider` / `acquire_client_with_provider` 不改签名。

## API 契约

`/admin/model-routing` GET 返回的每个 group 增加 `selection_strategy` 字段（默认 `'sequential'`）。

`/admin/model-routing` PUT 接受带 `selection_strategy` 的 group；`/admin/model-groups` POST 和 `/admin/model-groups/{name}` PUT 同样接受。缺省时由 `normalize_model_group` 写 `'sequential'`。

`/v1/models` 不暴露 `selection_strategy`；它属于管理端可见、运行时仅影响调度行为。

## 前端

`static/admin.html` 的 `openGroupDetail` 弹层 HTML 中，在「启用 / 可使用 API Key」同一 `<div class="form-row">` 里加：

```html
<div class="form-group">
  <label>选择策略</label>
  <select id="gdSelectionStrategy">
    <option value="sequential">顺序（按成员列表逐个尝试）</option>
    <option value="random_member">渠道随机（随机抽成员，成员内按现状）</option>
    <option value="random_all">全部随机（随机抽成员 + 渠道 + 账号）</option>
  </select>
</div>
```

`openGroupDetail` 顶部的默认 group 字典加 `selection_strategy: 'sequential'`；select 预填用 `group.selection_strategy || 'sequential'`。

`saveModelGroupDetail` 的回调把 `selection_strategy: document.getElementById('gdSelectionStrategy').value` 写进 `nextGroup`。`saveModelRouting` 走整体 PUT 提交，DB 字段会自然保留。

`copyModelGroup` 的深拷贝保留 `selection_strategy` 字段。

## 测试

新增 `tests/test_model_group_selection_strategy.py`，覆盖：

- 策略字段合法值（三个枚举值）写入 / 读出。
- 非法值在 `_validate_model_routing` 抛 400。
- 默认值：未提供时是 `'sequential'`。
- `rate_limiter` 行为：
  - `sequential` 与现状一致（用 `random.seed` 验稳定）。
  - `random_member`：相同候选下重复 N 次，至少抽到 2 个不同 member。
  - `random_all`：候选顺序被 shuffle，断言首项在 N 次抽样中不全相同；失败重试时再次 shuffle。
- DB 迁移：`ADD COLUMN IF NOT EXISTS` 后老行读出为 `'sequential'`，`upsert_model_group` 写入新值后能读回。

`tests/test_admin_model_routing_ui.py` 补：

- `openGroupDetail` 渲染里出现 `id="gdSelectionStrategy"` 和三个 `<option>`。
- `saveModelGroupDetail` 提交 body 包含 `selection_strategy`。
- `copyModelGroup` 深拷贝保留 `selection_strategy`。

`tests/test_model_routing_db.py` 补：

- `normalize_model_group` 缺省为 `'sequential'`，非法值回落到 `'sequential'`，合法值落库。

## 错误处理

- 非法策略：API 400。DB 默认值兜底。
- 运行时策略字面量非法：`_pick_start_index` 视为 sequential，shuffle 不发生。
- 不为策略引入新错误码；429 仍由 `NoAvailableAccountError` 抛出，文案不变。
- 不在日志里打印"抽中了哪个账号"——避免随机调用的日志雪崩。

## 风险与权衡

- 顺序 → 随机的语义变化对运维不透明。保留默认值 `'sequential'`、UI 显式展示选项，降低误操作风险。
- `random_all` 在 retry 时每次都重新 shuffle，可能让客户端感知到"重试又抽到了同样的账号"。现状是 `exclude_accounts` 列表会过滤掉已失败账号，因此重试抽到新账号的概率高，但仍可能撞上相同的（账号列表很大时）。
- `random_member` 不在重试时再次随机：避免"每次失败都换起点"造成语义不稳定。失败重试在同 member 内仍可换账号。
- 顺序的"现状"等价于"按 members[0..N] 顺序试"——管理员若依赖隐式顺序，UI 切换到 `random_*` 后请求日志里"选中的 member"会出现跨成员随机分布，需要从日志页 `routed_model` 列看。
