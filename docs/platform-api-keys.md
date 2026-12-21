# 平台接口密钥（platform_api_keys）

## 定位

面向**外部系统**的受限访问凭据，用来调用平台对外接口 `/platform/v1/*`。与
「模型密钥」（`api_keys` 表、`sk-` 前缀、走 `/v1` 模型代理）**完全是两套东西**：
平台接口密钥不参与路由、限流、计费，只做接口授权。

权限按作用域（scope）授予，当前支持九类（`server/platform_api_keys.py` 的
`SCOPE_CATALOG`；管理页勾选项由服务端目录下发，新增 scope 无需改前端）：

| scope | 能力 | 边界 |
|---|---|---|
| `channels:read` | 渠道列表 / 渠道配置详情（含代码渠道源码）/ 模型目录 | 不含渠道账号 |
| `channels:write` | 更新渠道基础配置；**可替换已存在的代码渠道源码** | 不含渠道账号；不能新建代码渠道；源码必须先过编译校验 |
| `providers:create` | 新增供应商（内置模板 / 自定义渠道） | 不含渠道账号凭据（`accounts` 一律剔除）；创建代码渠道需**同时**具备 `channels:write` |
| `models:upstream` | 拉取渠道上游全量模型列表（会打上游） | 只读；响应里的账号名脱敏 |
| `accounts:read` | 查看账号受限信息（只读） | 只含状态 / 限额 / 脱敏账号名 / 刷新信息 / 签到 / 额度；**不含账号详情与任何凭据** |
| `accounts:test` | 发送测试：向渠道账号发一次真实请求 | 会打上游、消耗额度；成功会解除该账号的运行时冻结（不改 switch / enabled）；响应里的账号名脱敏 |
| `accounts:actions` | 执行单账号动作：签到 / 刷新账号信息 / 同步额度 | 会打上游并改变账号状态（领额度、换凭证、清条件态）；响应里的账号名脱敏 |
| `accounts:write` | 账号信息维护：修改账号 / 新增账号 | 开启后账号视图返回**全量内容**（含凭据与明文账号名），这是唯一会吐凭据的 scope；审计只记字段名不记值 |
| `channels:delete` | 删除渠道（不可恢复） | 删除前照旧落整份备份（`deleted_backups/`），并清理路由 / API Key 过滤引用、释放运行池 |

> 2026-12-08 变更：`channels:write` 现在允许写 `code`（原先一律 403）。放开的原因是
> 外部巡检/对齐流程需要直接下发 spec；护栏见「安全设计」一节的四条。**持有 `channels:write`
> 的密钥等价于能在这台服务器的指定渠道里执行 Python**，请按服务器登录凭据的级别保管。

## 对外接口（`/platform/v1`，密钥鉴权）

* `GET /platform/v1/scopes` — 权限目录（需有效密钥）。
* `GET /platform/v1/channels` — 渠道列表（配置摘要，无账号数据）。
* `POST /platform/v1/channels` — 新增供应商（需 `providers:create`）。payload 与 admin
  建渠道同构（`remark` / `builtin_type` / `base_url` / `chat_protocols` / `models` 等）；
  `accounts` 会被剔除并在响应里回 `accounts_dropped: true`。带 `code` 时必须
  `builtin_type=code` **且**密钥同时具备 `channels:write`：源码先过`load_code_provider_class`
  编译校验（失败 400、不落库）与 4 MiB 上限（413）；创建走 admin 同一个
  `_create_provider_from_config`，审计操作人记为 `platform-key:{id}:{name}`。
* `GET /platform/v1/channels/{name}` — 渠道配置详情（白名单字段裁剪）。
* `GET /platform/v1/channels/{name}/models` — 模型目录。
* `PUT /platform/v1/channels/{name}` — 更新渠道基础配置（窄写，热更新，复用 admin 的
  归一化与校验）。body 带 `code` 时：仅限已存在的代码渠道（`builtin_type=code`），
  非空、≤4 MiB，且必须通过 `providers.code_loader.load_code_provider_class` 编译校验，
  否则 400/413 且不落库；通过后走 admin 同一条热更新链路（换 Provider 类 + `EVENT_CHANNEL`
  广播 + 60s 对账）。审计操作人记为 `platform-key:{id}:{name}`。
* `GET /platform/v1/channels/{name}/upstream-models` — 拉取上游全量模型（需
  `models:upstream`）；可选 `account` 复用上次账号；响应里的
  `account` / `account_display` 脱敏。
* `GET /platform/v1/channels/{name}/accounts` — 渠道账号受限视图（需 `accounts:read`）。
  每个账号返回：状态（state / auth / cooldown / condition）、限额（rpm/tpm/concurrent/rpd）、
  脱敏账号名、不透明 `ref`（`acct_<sha256>` 截断，测试 / 动作接口的寻址键）、
  签到（`checkin_runs` / `last_checkin` / `last_checkin_status`）、
  额度（`quota` 键族）以及 `refresh_info`（去掉凭据后的账号信息，不是账号详情）。
  响应顶层的 `actions` 列出该渠道可执行的账号动作（`id` / `label` / `manual`），
  对应管理端的「签到」「刷新账号信息」等按钮。该 scope 本身**只读**：不触发任何上游请求，
  也不改变账号状态——测试与动作走下面两个独立 scope。
* `POST /platform/v1/channels/{name}/accounts/test` — 发送测试（需 `accounts:test`）。
  body 与 admin 的 `POST /admin/providers/{name}/accounts/test` 同构：`username`
  （`ref` / 明文 / 数组 / 留空=全部）、`model`、`test_type`、`client_type`、`protocol`。
  会打上游、消耗额度；成功解除该账号的运行时冻结（不改 `switch` / `enabled`）。
  响应 `results[]` 的 `username` 换成 `ref` + 脱敏 `name`，其余字段（`ok` / `preview` /
  `content` / `usage` / `duration_ms` / `error` …）保留。
* `POST /platform/v1/channels/{name}/accounts/{account}/actions/{action_id}` — 执行单账号
  动作（需 `accounts:actions`）。`account` 用视图里的 `ref` 或调用方自持的明文 username；
  `action_id` 必须在该渠道动作清单里（刷新槽位 `refresh_token` 与旧 `refresh_auth` 同义）。
  返回 `{ok, action_id, account, checkin_run}`：`account` 是动作后的受限视图，`checkin_run`
  是本次签到/领取的结构化结果（status / detail / at，非签到动作可能为空）。
  动作失败按上游/框架语义回 4xx/5xx；**401/403 统一归一成 502**，避免调用方把「账号凭证
  失效」误判成「自己的平台密钥被吊销」。
* `POST /platform/v1/channels/{name}/accounts/{account}/refresh-auth` — 「刷新账号信息」按钮
  （需 `accounts:actions`），等价于执行 `refresh_token`（纯换票，不再复合签到/同步额度）。
* `GET /platform/v1/channels/{name}/accounts` 的视图形态由权限决定：持 `accounts:read`
  得受限视图（脱敏 / 剔凭据）；持 `accounts:write` 得**全量视图**（`full=true`，凭据保留、
  账号名明文）。两个 scope 都能列账号（`require_scope` 支持多 scope 任一满足）。
* `PUT /platform/v1/channels/{name}/accounts/{account}`（需 `accounts:write`）— 修改账号，
  走 admin 的 `apply_account_update` 窄写合并；凭据字段留空 = 保留旧值；不允许改 username。
  响应返回修改后的全量账号。
* `POST /platform/v1/channels/{name}/accounts`（需 `accounts:write`）— 新增账号，走 admin
  的 `add_account` 落库 + 热加载链路；重名 409；缺 username 400。
* `DELETE /platform/v1/channels/{name}`（需 `channels:delete`）— 删除渠道，复用 admin 的
  `delete_provider`（整份备份 + 路由/API Key 引用清理 + 运行池释放）。

账号测试 / 签到 / 刷新账号信息的调用顺序（先读视图拿 `ref`，再对 ref 执行动作）：

```bash
BASE=http://nas.21497624.xyz:8001
KEY=plt_…            # 需要 accounts:read + accounts:test + accounts:actions（按需授予）

# 1) 账号视图：拿 ref 与动作清单 actions[]
curl -s -H "X-API-Key: $KEY" "$BASE/platform/v1/channels/AutoClaw/accounts" | jq

# 2) 发送测试（会打上游、消耗额度）
curl -s -X POST -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"username":"acct_…","model":"…","test_type":"chat"}' \
  "$BASE/platform/v1/channels/AutoClaw/accounts/test" | jq

# 3) 签到（action_id 取 actions[] 里的 id）
curl -s -X POST -H "X-API-Key: $KEY" \
  "$BASE/platform/v1/channels/AutoClaw/accounts/acct_…/actions/checkin" | jq

# 4) 刷新账号信息（等价于 actions/refresh_token）
curl -s -X POST -H "X-API-Key: $KEY" \
  "$BASE/platform/v1/channels/AutoClaw/accounts/acct_…/refresh-auth" | jq
```

鉴权方式：`Authorization: Bearer plt_…` 或 `X-API-Key: plt_…`（只认 `plt_` 前缀，
不会误吞 admin token / sk- 密钥）。无密钥 401；密钥无效/停用/过期 401；缺 scope 403。

## 管理接口（`/admin/platform-api-keys`，admin 会话鉴权）

* `GET /admin/platform-api-keys` — 列表（脱敏前缀 + scope 目录）。
* `POST /admin/platform-api-keys` — 新建；**明文 token 只在响应出现一次**。
* `PUT /admin/platform-api-keys/{id}` — 改名称 / 权限 / 停用 / 到期（`expires_at` 为
  Unix 秒时间戳，null=永不过期）。
* `DELETE /admin/platform-api-keys/{id}` — 删除，立即失效。

管理端入口：设置 → 模型配置 → 平台接口密钥（`/llm/platform-keys`，仅管理员；
设置页同入口位于模型配置组）。

## 安全设计

* 存储：只存 SHA-256（`token_hash`），明文不落库、不写日志；`token_prefix` 仅供
  列表辨认。
* 作用域白名单：未知 scope 创建/更新时 400；scope 目录是唯一合法来源。
* 渠道账号隔离：账号面只暴露 `GET /accounts`（受限视图）、`POST /accounts/test`、
  `POST /accounts/{account}/actions/{action_id}` 与 `POST /accounts/{account}/refresh-auth`；
  **没有** admin 的账号全量/详情/增删改/批量导入/授权回环端点。受限视图按白名单投影，
  凭据类键（password / token / cookie / api_key / key / credential / authorization 等）
  整键剔除，不做「打码后保留」。
* `accounts:read` 是纯读：不触发上游请求，不改变账号状态。测试与动作**各自独立 scope**
  （`accounts:test` / `accounts:actions`），不随只读权限自动获得——最小授权的密钥
  仍然只能看，不能打上游。
* `accounts:write` 是**唯一会吐凭据**的 scope：开启后账号视图切到全量（凭据保留、账号名
  明文），并开放修改/新增账号。它不隐含 `accounts:test` / `accounts:actions`（打上游的
  动作仍要单独授予）；审计只记字段名、不记值。持有它的密钥按「渠道凭据保管级别」处理。
* `channels:delete` 是独立 scope，不并入 `channels:write`：现有下发/巡检密钥（只带
  `channels:write`）不会因为这次扩展突然获得删渠道能力。删除前照旧落整份备份。
* 账号寻址：对外只给不透明 `ref`（provider + username 的 SHA-256 截断，稳定不可逆），
  同时接受调用方自持的明文 username；响应里的账号名一律脱敏，动作/测试的错误文案里
  出现的明文账号名也会替换成 `al***` 形态，避免换一条路径把账号名漏出去。
* 账号动作的副作用：测试成功解冻；签到成功领额度并解冻；刷新成功换票并清「凭证失效」态。
  这些都会真实改变账号状态，调用方需要幂等/节流，不要拿它当健康检查高频轮询。
* `providers:create` 的边界：`accounts` 一律剔除（平台密钥不写账号凭据）；代码渠道
  要求密钥**同时**具备 `channels:write`，源码先过编译校验与体积上限——与「可替换已有
  代码渠道源码」同一道门，不会因为新增了一个 scope 就多出一条无校验的执行入口。
* 审计：创建/更新走 `_log_operation_by_actor`，`platform-key:` 前缀记密钥身份，其余沿用
  admin 口径（operator=admin）；创建时快照经过 `_scrub_relay_secret`。
* 账号名脱敏：`mask_username` 最多保留前 2 位、其余整体替换为 `***`（长度 ≤4
  整体 `***`）；`display_name` 同样处理。身份类字段（username / display_name /
  price_remark / remark / email / phone / login / account / nickname，含嵌套）
  的值一律走同一规则脱敏。上游模型接口响应里的账号名也脱敏。
* 详情响应按白名单字段裁剪，`model_rows`、`scheduled_tasks`、账号计数不外吐。
  代码渠道的 `code` **可回读**（下发前后核对 sha256 用）。
* 源码写入的四条护栏（2026-12-08）：
  1. **只许替换已有代码渠道**——`builtin_type != "code"` 一律 400，平台接口不能借此新建渠道；
  2. **编译校验前置**——`load_code_provider_class` 抛 `CodeChannelError` → 400，坏代码进不了运行池；
  3. **长度上限** 4 MiB，超限 413；
  4. **可回滚**——写入照旧落 `provider_code_revisions`（旧源码留一版），并记审计日志
     `platform-key:{id}:{name}`。
* 残余风险：通过校验 ≠ 行为正确。拿到 `channels:write` 就能让服务端执行任意 Python
  （编译期检查只挡语法/加载期错误），这把密钥要按「能登录服务器」的级别保管。
* last_used_at / usage_count 每分钟最多落一次（防高频调用打库）。

## 数据表

`platform_api_keys`（`server/db.py` 建表，幂等）：`id`、`name`、`token_prefix`、
`token_hash`（UNIQUE）、`scopes`（JSONB）、`disabled`、`expires_at`、`created_by`、
`created_at`、`last_used_at`、`usage_count`。

## 测试

`tests/test_platform_api_keys.py`：token 形态/哈希/脱敏、scope 归一化、
401/403 门禁、路由注册、敏感字段不外吐、写接口对 `code` 的处置
（非代码渠道 400 / 编译失败 400 / 空源码 400 / 代码渠道放行且 `allow_code=True`）、
管理接口审计与明文只返一次；另覆盖 `models:upstream` 门禁与账号名脱敏、
`accounts:read` 受限视图（凭据剔除 / 状态限额签到额度齐全 / 账号名 `***` / `ref` 稳定 /
动作清单）、`accounts:test`（403 门禁 / ref 解析 / 响应脱敏 / 审计 actor）、
`accounts:actions`（403 门禁 / 未知动作与未知账号 404 / 执行结果投影 / 刷新别名 /
失败文案脱敏 / 401 归一 502）、`accounts:write`（全量投影凭据保留 / 受限对照 / 视图 403 /
修改与新增委托 admin / 重名 409）、`channels:delete`（403 门禁 / 委托 delete_provider /
未知渠道 404）、
`providers:create` 建供应商（accounts 剔除 / 代码渠道需叠加 `channels:write` / 编译失败 400 / 超限 413 / 审计 actor）。

## 下发给调用方：`script/deploy_spec.py`

配套工具，用平台接口密钥把本地 spec 源码下发到生产渠道（不需要 admin 会话）：

```bash
# 凭据：一行 plt_… 写进 600 文件，脚本只从文件读
mkdir -p ~/.dsh/secrets && chmod 700 ~/.dsh/secrets
printf '%s' 'plt_…' > ~/.dsh/secrets/ai-lubricant-platform-key
chmod 600 ~/.dsh/secrets/ai-lubricant-platform-key
printf '%s' 'http://nas.21497624.xyz:8001' > ~/.dsh/secrets/ai-lubricant-platform-url
chmod 600 ~/.dsh/secrets/ai-lubricant-platform-url

python3 script/deploy_spec.py --list                    # 生产渠道一览
python3 script/deploy_spec.py --check autoclaw          # 本地 vs 生产差异（不下发）
python3 script/deploy_spec.py --provider autoclaw --dry-run
python3 script/deploy_spec.py --provider autoclaw       # 下发 + 回读 sha256 校验
```

脚本自己的护栏：本地先过 `load_code_provider_class` 编译、非代码渠道拒发、
sha256 相同则跳过、下发后回读比对（不一致退出码 4）。
退出码：0 成功/无需变更、2 本地校验失败、3 接口失败、4 回读不一致。

注意渠道名 ≠ spec 文件名：生产上代码渠道多数是 `ch-15` 这类自动名（`remark` 才是
渠道身份），下发用 `--provider <生产渠道名> --spec specs/channels/<文件>.py`。

## 批量对账：`script/sync_specs.py`

生产代码渠道多数叫 `ch-15` / `ch-23`，不是 spec 文件名；同一份 spec 还可能挂在多个
渠道上（多实例）。`sync_specs.py` 负责「spec ↔ 渠道」的映射与批量下发：

```bash
python3 script/sync_specs.py --discover     # 重建映射表（只读生产，不写）
python3 script/sync_specs.py --status       # 对账：一致 / 落后 / 读不到
python3 script/sync_specs.py --apply --dry-run
python3 script/sync_specs.py --apply --only Loomy,CodeBuddy
```

**输出和 `--only` 都用渠道展示名（`remark`），不是 `ch-34` 这类内部 id**——同一份 spec
挂在两个渠道上时（`WorkBuddy国际站` / `CodeBuddy`），靠名字才看得出是哪一台。
`--only` 同时认 id 与展示名（大小写不敏感），两者混写也行。

映射判定顺序（结果落 `specs/channels/.deploy-map.json`）：

1. **源码哈希相同** —— 最硬：本地就是生产那一版；
2. **spec 类名唯一** —— 生产那版旧了导致哈希不同，但类名可认（类名重复则不猜，报歧义）；
3. **手工条目** —— map 里 `{"spec": "...", "manual": true}` 的条目不被自动覆盖。

`--apply` 会跳过已经一致的渠道，只下发 `behind` 的；每个渠道下发前本地过编译校验，
下发后回读 sha256 比对，失败退出码非 0。没有映射或映射歧义的渠道不会被动到。
