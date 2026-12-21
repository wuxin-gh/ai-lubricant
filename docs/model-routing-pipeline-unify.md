# 模型选路：阶段划分、各入口差异、收敛改法

> 目标：让「真实请求 / 模型组 / 压缩 / 媒体 / 手动测试 / 定时探测 / 选路评分矩阵」走同一条 S0–S7 流水线，
> 差异只保留成**显式的 profile 开关 + 传入上下文**，而不是散落的 `if is_test`。
> 状态：设计稿（未改代码）。2026-12-08。

## 0. 结论（三句话）

1. **主链本来就是一体的**：所有请求（含渠道测试）都从 `dispatch_entry` 进来，走同一条 S0–S7。
2. **差异只有两类**：① 某些阶段里"哪几道门生效"由 `is_test/is_probe` 两个布尔散着控制；② 测试/矩阵**拿不到真实请求的两个上下文**（Key 的选择策略、Key 的渠道与模型黑白名单）——这两个才是"明明能用却没被选路"最常见的直接原因。
3. **唯一真正不在链上的是选路评分矩阵**（`preview_scoring_matrix` 自己裸遍历），把它接进来即可；顺带媒体/TTS 的重试循环是 chat 的副本，属于"代码重复"而非"流程分叉"。

## 1. 影响选路的维度（没有第五条链路）

请求链路只有一条 S0–S7。改变选路结果的维度只有四组，其余都是同一套：

| 维度 | 取值 | 作用在哪一段 |
|---|---|---|
| A 请求来源 | 正常 / 手动测试 `is_test` / 定时检测 `is_probe` | S0（Key）、S4b、S4c、S4e、S6 |
| B 模型形态 | 直连真实模型 / 自定义模型（组）/ 压缩请求 | S2（跳数）、S4a（候选模型）、S4b（策略来源） |
| C 操作类型 | chat / 媒体（image、video、tts）/ embedding | S1（modality）、S4c（operation 门）、S3（独立副本） |
 | D 附带约束 | Key 黑白名单、账号白名单、已试账号排除、协议亲和、会话钉号、会话线路记忆、窗口估算、选择策略 | S0、S4c、S4d |

已废弃、不再构成分支的：**专用线路 `route`** —— `model_routes` 表启动即 DROP（[db.py:861](server/db.py#L861)），两个重试入口都把 `route` 写死成 `None`（[4099](llm/gateway/endpoints.py#L4099)、[5401](llm/gateway/endpoints.py#L5401)），S4 的 `if route:` 分支是死代码。

### 1.1 A：是否测试 / 是否检测

- 相同：同一个 `dispatch_entry`、同一个 `_collect_candidates`、同一个 provider 出站、同一套日志骨架；`_run_provider_test` 手动与定时**是同一个函数**，只差 `is_probe`。
- 不同：
  - 策略门：两者都**整块跳过**（标签白/黑名单 + 方案链）。
  - 状态门：`is_test` 跳过模型行停用 / 渠道停用 / 账号 disabled / 冻结 / 模型级冻结；`is_probe` 跳过冻结与冷却，但**尊重**账号 disabled 与渠道 enabled。
  - 重试：都是 `total_attempts = 1`。
  - 账本：都占并发槽、不写 RPM/TPM。
  - 收口：`is_test` 失败不冻结、不记健康度（例外：spec 抛的 `ChannelError` 语义确凿异常仍按 kind 落账号条件态，见 §S6）；`is_probe` 失败照常冻结。成功都解冻。
  - Key：都是假串（`admin-test` / `admin-check`）→ **Key 的选择策略、Key 的渠道/模型黑白名单都不生效**（策略回落默认 `intelligent`）。
  - 候选：`provider_whitelist={渠道名}` + `account_whitelist={账号}` 锁到单个账号。

### 1.2 B：自定义模型 vs 原模型（真正的结构差异）

- 候选模型：组 → 成员模型列表，且**只保留"有渠道能跑"的成员**（[6745-6749](server/rate_limiter.py#L6745)）；原模型 → 恒为自身。
- 策略来源：组行 / `kind='real'` 行，二者都是"渠道标签白黑名单"，口径一致。
- **方案降级位置不同**（最关键）：
  - 组：catalog 把非激活且 `is_backup` 的方案派生成 `组名#scheme:N` 条目并串进 `backup_group`（[model_catalog.py:113](server/model_catalog.py#L113)），由 S2 的组回退循环**逐跳换模型**，每跳重新完整选路一次。
  - 原模型：`_real_model_filter_nodes`（[7751](server/rate_limiter.py#L7751)）在**同一次请求内**把"激活方案 + is_backup 方案"串成过滤节点链，不换模型、不新增跳数。
- 对外身份：组有 `response_model`（降级后仍报组名）；原模型没有这一层。
- 其他门（停用/冻结/窗口/预占/收口）：**完全一致**。

### 1.3 C：压缩请求

- 触发：识别为上下文压缩 **且** 该模型配了 `compress_models`。
- 改动（[7880-7891](server/rate_limiter.py#L7880)）：候选模型换成压缩列表、**供应商策略被清空**、本地窗口门关闭（让上游裁决）、选择改成"窗口从大到小"。
- 其余门一致。

### 1.4 D：附带约束

- `account_whitelist`：测试/探测专用，只留指定账号。
- `exclude_accounts`：外层换候选时排除已试过的账号。
- `request_protocol`：只影响"先试谁"（协议亲和两段式），不影响"能不能"。
- `session_pin`（渠道级配置）：开了的渠道只准走已钉住的账号（[7256](server/rate_limiter.py#L7256)）。
- 会话线路记忆：本会话复用记忆线路（渠道+账号+模型）。硬钉（100%）只由该渠道 spec 的
  `allow_session_sticky_route(p, body)` 返回 True 决定；否则只软升权。记忆存 Redis，跨 worker 一致。
  详见 [docs/session-sticky-route.md](docs/session-sticky-route.md)。
- `input_token_estimate`：窗口门（`context_window_exceeded`）。
- `strategy`：排序规则（sequential / random_* / intelligent / fast_intelligent）。

## 1. 阶段划分

| 阶段 | 干什么 | 位置 |
|---|---|---|
| S0 接入 | 鉴权、Key 级限流、Key 黑白名单、计费 | 各 `@router` + [config.py:564](server/config.py#L564) |
| S1 统一入口 | 校验 model/modality、组装 kwargs、写 Key 血缘 | [dispatch_entry:3313](llm/gateway/endpoints.py#L3313) |
| S2 组编排 | 组/别名 → 方案派生 → backup 链、固定对外身份 | [_run_group_fallback_pipeline:3981](llm/gateway/endpoints.py#L3981) |
| S3 单模型重试 | 两层重试、token 预估、压缩识别、日志骨架 | [_chat_with_retry_for_model:4092](llm/gateway/endpoints.py#L4092) |
| S4a 模型解析 | is_group、候选模型、**选择策略** | [7830-7850](server/rate_limiter.py#L7830) |
| S4b 渠道策略 | 真实模型方案链 / 组白黑名单 | [7751](server/rate_limiter.py#L7751)、[7846](server/rate_limiter.py#L7846) |
| S4c 候选收集 | 15 道门 | [_collect_candidates:6953](server/rate_limiter.py#L6953) |
| S4d 选择 | 协议亲和、session 钉号、策略排序 | [_prepare_and_reserve:7678](server/rate_limiter.py#L7678) |
| S4e 预占 | RPM/TPM/并发/额度账本 | [_try_reserve:7546](server/rate_limiter.py#L7546) |
| S5 发送 | 出站协议/模板/代理 | provider 方法 |
| S6 收口 | 冻结/解冻/健康度、换候选/组降级、429 业务码 | [250](server/rate_limiter.py#L250)、[6903](server/rate_limiter.py#L6903) |
| S7 观测 | route_info、routing timing、请求日志 | [144](server/rate_limiter.py#L144) |

## 2. 逐阶段：四个入口各自的行为（人话）

四个入口：**真实请求**（HTTP/Agent）、**手动测试**（`/accounts/test`）、**定时探测**、**选路评分矩阵**。

### S0 接入
- 真实请求：API Key 鉴权 → Key 级限流 → Key 的渠道标签/模型黑白名单 → 计费。
- 手动测试：进程内直接调 `dispatch_entry`，**跳过鉴权/限流/计费**，`api_key` 是假串 `"admin-test"`（[admin.py:10465](server/admin.py#L10465)）。
- 定时探测：同上，假串 `"admin-check"`；成功失败是否写日志受 `retain_failed_logs` 控制（[10473](server/admin.py#L10473)）。
- 矩阵：只读的管理端接口，没有 Key 上下文。

### S1 统一入口
- 四者都过（矩阵除外），校验 model/modality 一致。
- 测试额外带 `provider_whitelist={渠道名}` + `account_whitelist={账号}`（[10467-10469](server/admin.py#L10467)），把候选锁死到"这一个渠道的一个账号"。

### S2 组编排
- 真实请求：组名/别名 → catalog 解析 → 方案派生条目 → `backup_group` 链逐跳降级。
- 真实模型直连：单跳，不进组回退。
- 手动测试/定时探测：传进去的是**该渠道模型表里的具体模型名**（[10357-10358](server/admin.py#L10357)）→ 永远不进组回退，所以「组/方案降级」这条路径**测试根本覆盖不到**。
- 矩阵：不进 S2，只按 `model_id` 过滤。

### S3 单模型重试
- 真实请求：`total_attempts = max_retries + 1`（[4150](llm/gateway/endpoints.py#L4150)）+ 渠道内层 `retry_count`；上下文压缩在这里识别（[4169-4176](llm/gateway/endpoints.py#L4169)）。
- 手动测试/定时探测：`total_attempts = 1`，**不重试**，失败即返回。
- 矩阵：没有这一层。
- 注：媒体/TTS 各有一份同构循环（[5381](llm/gateway/endpoints.py#L5381)、[5664](llm/gateway/endpoints.py#L5664)），是副本不是分叉。

### S4a 模型解析 + 选择策略（**最容易踩的差异**）
- 真实请求：`strategy = 该 API Key 的 selection_strategy`（[7835](server/rate_limiter.py#L7835) → [config.py:564](server/config.py#L564)）。
- 手动测试/定时探测：假 Key 查不到配置 → **一律回落到默认 `intelligent`**，不是你这把 Key 配的策略。
- 矩阵：用前端下拉的 `intelligent / fast_intelligent`（[admin.py:4782](server/admin.py#L4782)），**完全不读 Key**。

> 后果：Key 配的是 `sequential`，矩阵却按 `intelligent` 算分并给出概率 → 分高的渠道在真实请求里永远赢不了，看起来就是"明明可以用却没被选路"。

### S4b 渠道策略（标签 / 方案）
- 真实请求：真实模型走「激活方案 + 显式 `is_backup` 方案」链（[7751](server/rate_limiter.py#L7751)）；模型组走组的白/黑名单。
- 手动测试/定时探测：**整块跳过**（[7093](server/rate_limiter.py#L7093)，方案链也直接返回 None，[7761](server/rate_limiter.py#L7761)）。
- 矩阵：不套。

### S4c 候选收集（15 道门）
- 真实请求：全开（[7048-7182](server/rate_limiter.py#L7048)）。
- 手动测试：只留「能力门」（模型在不在该渠道、operation 协议行、provider 方法存在）；**状态门全跳**——模型行停用（`include_disabled=True`，[7022](server/rate_limiter.py#L7022)）、渠道停用（[7122](server/rate_limiter.py#L7122)）、账号状态与模型级冻结（[7165](server/rate_limiter.py#L7165)）。
- 定时探测：跳过冻结/冷却，但**尊重**账号 `disabled`（[7179](server/rate_limiter.py#L7179)）与渠道 `enabled`。
- 矩阵：**0 道门**——连 `enabled=False` 的模型行、`disabled` 的账号都进表（[6577-6601](server/rate_limiter.py#L6577)）。

### S4d 选择
- 真实请求：协议亲和收缩（两段式，先偏好子集再回退）+ session 钉号 + 策略排序。
- 手动测试/定时探测：候选已被白名单锁到一个账号，策略排序实际无效。
- 矩阵：全量打分 + 归一化概率，不裁剪不剔除（[6655](server/rate_limiter.py#L6655)）。

### S4e 预占
- 真实请求：真扣 RPM/TPM/并发/额度，失败换下一个候选。
- 手动测试/定时探测：占并发槽，**不写 RPM/TPM 账本**（[3657](server/rate_limiter.py#L3657)）。
- 矩阵：不占。

### S5 发送
- 真实请求：正常出站。
- 手动测试/探测：额外 `_test_timeout_seconds`（[10453](server/admin.py#L10453)），协议行由测试选择决定。
- 矩阵：不发请求。

### S6 收口
- 真实请求：错误分类 → 冻结/健康度 → 换候选/组降级 → 429 业务码。
- 手动测试：成功解冻（[10484](server/admin.py#L10484)），**失败不冻结**；但 spec 抛的 `CredentialInvalid` / `QuotaExhausted` 这类**语义确凿异常**在测试里命中时当场落账号条件态（`_run_provider_test` 失败分支调 `apply_channel_error`，2026-12-17 定）——测试已经把「凭证/额度是否可用」复验清楚了，不落状态等于让死号继续留在候选里被反复选中撞上游。网络/5xx 等非语义异常仍只返回错误、不改状态。
- 定时探测：失败按正常语义冻结。
- 矩阵：无收口。

### S7 观测
- 真实请求/手动测试：写请求日志 + `route_info` + timing。
- 定时探测：按 `retain_failed_logs`。
- 矩阵：不写。

## 3. 收敛设计：profile 只决定"门开不开 + 要不要动账本"

### 3.1 四个 profile（清单式，不用看矩阵）

- **real**（真实请求 / Agent）：所有门生效；真预占；写账本；失败冻结；两层重试。
- **test**（手动测试）：只留能力门；占并发不写账本；成功解冻、失败不冻结（语义确凿异常例外，见 §S6）；不重试。
- **probe**（定时探测）：跳过冻结/冷却，尊重 disabled/enabled；占并发不写账本；失败照常冻结；不重试。
- **preview**（矩阵/预演）：所有门生效（和 real 一致）；**只算不占**；只读账本给"会不会被配额挡"；无副作用。

外加两个**必须一路传下去**的上下文（不是门，是入参）：
1. **发起方 Key**（决定 selection_strategy + 渠道/模型黑白名单）；
2. **operation / request_protocol / input_token_estimate**（real 已有，preview 也要给，否则窗口门算不出来）。

### 3.2 两个共享单元

1. **`gate()` 纯谓词**（可选重构，不必须）：把 [7048-7182](server/rate_limiter.py#L7048) 的判定搬成 `gate(...) -> reason|None`，计数留在调用方 → 主因码不变。
2. **`dry_run`**：`_prepare_and_reserve(..., dry_run=True)` 跑选择但不 `_try_reserve`。

> 一期**可以先不抽 gate**：矩阵直接逐模型调现成的 `_collect_candidates`（只读）+ `dry_run` 选择即可，风险最低。

### 3.3 preview 的诚实承诺

- 能：候选集与 real 一致、选择顺序一致、会选中谁（不含并发抢占）。
- 不能：并发抢占结果、上游瞬时失败后的换候选、跨进程状态延迟（gateway 才是冻结/额度权威）。
- 禁止：任何 `reserve`/`freeze`/`clear_*` 写入。

## 4. 改法（按阶段指名）

| 阶段 | 改什么 | 一期/二期 |
|---|---|---|
| S1 | `dispatch_entry` 增 `profile` 参数；`is_test/is_probe` 留作兼容映射 | 二期 |
| S4a | 策略来源统一：**测试/矩阵支持传"以某把 Key 身份运行"**（`api_key` 入参），矩阵 UI 加 Key 选择器；缺省才用默认策略 | **一期（关键）** |
| S4b/S4c | 测试/探测的门开关改读 profile；矩阵改为逐模型调 `_collect_candidates` | 一期（矩阵），二期（门收敛） |
| S4d/S4e | `_prepare_and_reserve(dry_run=True)` 供 preview 用 | 一期 |
| 矩阵 | `preview_scoring_matrix` 改为「候选来自 `_collect_candidates` → 对存活候选打分 → dry_run 选出谁会赢」；行上带 `skip_reason`、`would_be_selected`；`probability` 分母只含存活行 | **一期（解决现象）** |
| 测试结果 | 加只读旁注：同模型同账号按 `real` + dry 反查，被哪道门挡 | 二期 |
| 媒体/TTS | 抽公共 retry loop | 二期（可选） |
| 死测试 | `tests/test_routing_preview.py` 引用的 `preview_routing` 不存在：补成 preview 入口，或删 | 二期 |

## 5. 验收标准

1. 矩阵（一期）：给定模型/Key/策略时，**矩阵行集 == 真实请求候选集**；被挡行带 reason；概率分母只含存活行。
2. 测试旁注（二期）：对同一账号，「测试通过但真实会被 X 挡」与真实请求 429 detail 一致。
3. 门收敛（二期）：同组候选下 reason 计数与 `_dominant_reason_code` 主因码**逐字不变**（现有 4 个测试文件 + 新增对照测试）。
4. 回归：`test_real_model_provider_filter`、`test_model_group_schemes`、`test_routing_scoring_matrix`、`test_scheme_fallback_pipeline` 全绿。

## 6. 风险与边界

- **不能统一**：测试/探测的状态门（测冻结账号、探测自愈是它们存在的理由）。
- **不能真预占**：preview 一旦 reserve 就扣真实配额。
- **Key 维度不改就永远对不齐**：矩阵没有 Key，就无法复现 Key 级黑白名单与策略。
- **跨进程延迟**：预览读本进程池 + 快照，gateway 才是冻结/额度权威，秒级偏差无法消除，只能标注。
- **热路径重构风险**：抽 gate 会动 reason 计数 → 影响 429 业务码，二期做，用对照测试锁。

## 7. 待拍板

1. 矩阵是否加 `api_key` 维度（不加就永远差一截）。
2. 被挡候选：不显示 / 标灰 + 原因（建议后者）。
3. 媒体/TTS loop 合并是否进这一轮。
4. 死测试 `test_routing_preview.py`：补成入口还是删。
