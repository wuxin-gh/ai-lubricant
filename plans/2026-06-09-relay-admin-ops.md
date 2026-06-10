# 中转站管理操作实现计划

## 背景与目标

在管理后台增加“中转站”管理能力，按用户确认的范围：

- 优先做**通用可配置适配器**，内置 NewAPI、sub2api 等主流框架预设。
- 中转站鉴权优先使用**账号密码登录**，由服务端登录后保存/复用会话或 token。
- 支持：定时签到、手动签到、定时查看余额、查看分组列表、创建 API Key、自动创建或关联本系统渠道。

## 已确认现状

- 后端是 FastAPI，管理 API 集中在 `admin.py`，管理端是单文件 `static/admin.html`。
- 渠道配置由 `CONFIG_STORE` / `PostgresClient` 保存，现有自定义渠道创建接口为 `/admin/custom-providers`，运行时热加载通过 `_load_provider_runtime()`。
- API Key 表、模型组表、余额方式、渠道表均已存在，且已有 admin 操作接口。
- 定时账号检查当前在 `rate_limiter.ModelClientPool.check_account_loop()` 中按渠道健康检查间隔执行；余额检查已有 `BalanceService`，但“中转站自身余额/签到”需要独立于普通模型渠道账号。

## 数据结构设计

在 `db.py` 增加两张表：

1. `relay_sites`
   - `id BIGSERIAL PRIMARY KEY`
   - `name TEXT NOT NULL UNIQUE`
   - `framework TEXT NOT NULL`：`newapi` / `sub2api` / `generic`
   - `base_url TEXT NOT NULL`
   - `enabled BOOLEAN NOT NULL DEFAULT true`
   - `username TEXT NOT NULL DEFAULT ''`
   - `password TEXT NOT NULL DEFAULT ''`（沿用当前项目明文配置风格，前端展示时遮罩）
   - `config JSONB NOT NULL DEFAULT '{}'`：适配器覆盖项、API 路径、默认额度、渠道命名模板等
   - `session JSONB NOT NULL DEFAULT '{}'`：登录 token/cookie、过期时间、最后登录结果
   - `last_checkin JSONB NOT NULL DEFAULT '{}'`
   - `last_balance JSONB NOT NULL DEFAULT '{}'`
   - `created_at / updated_at`

2. `relay_site_tasks`
   - `id BIGSERIAL PRIMARY KEY`
   - `relay_site_id BIGINT REFERENCES relay_sites(id) ON DELETE CASCADE`
   - `task_type TEXT NOT NULL`：`checkin` / `balance`
   - `enabled BOOLEAN NOT NULL DEFAULT true`
   - `interval_minutes INTEGER NOT NULL DEFAULT 1440`
   - `last_run_at TIMESTAMPTZ`
   - `last_result JSONB NOT NULL DEFAULT '{}'`
   - `updated_at`
   - `UNIQUE(relay_site_id, task_type)`

## 后端实现计划

### 1. 新增中转站服务模块

新增 `relay_admin.py`（或 `relay_ops.py`），包含：

- `RelaySiteClient` 基类：
  - `login()`：账号密码登录，保存 cookie/token。
  - `checkin()`：签到。
  - `get_balance()`：查询中转站用户余额/额度。
  - `list_groups()`：查询分组。
  - `create_api_key()`：创建上游 key。
  - `normalize_models_base_url()`：生成可用于本系统自定义渠道的 base_url / api_key。
- `NewApiRelayClient` 预设：
  - 尝试兼容常见 NewAPI 路径（例如 `/api/user/login`、`/api/token/`、`/api/user/self`、`/api/group/` 等），失败时返回清晰错误。
- `Sub2ApiRelayClient` 预设：
  - 先提供可配置路径模板，内置常见路径候选；由于不同 sub2api 分支差异较大，用配置覆盖保证可落地。
- `GenericRelayClient`：
  - 从站点 `config` 读取登录/签到/余额/分组/key 的 method/path/body/header/parser，可作为兜底。

说明：不假装所有 NewAPI/sub2api 分支路径完全一致；实现会把内置预设做成“可覆盖”，前端允许查看/编辑路径配置。

### 2. 数据库访问方法

在 `PostgresClient.create_tables()` 增加建表和索引，并新增方法：

- `list_relay_sites()`
- `get_relay_site(site_id)`
- `upsert_relay_site(data)`
- `delete_relay_site(site_id)`
- `update_relay_site_session(site_id, session)`
- `update_relay_task_result(site_id, task_type, result)`
- `list_due_relay_tasks(now)`

### 3. 管理 API

在 `admin.py` 增加接口：

- `GET /admin/relay-sites`：列表，密码遮罩，返回任务状态和最近结果。
- `POST /admin/relay-sites`：创建站点。
- `PUT /admin/relay-sites/{site_id}`：更新站点。
- `DELETE /admin/relay-sites/{site_id}`：删除站点。
- `POST /admin/relay-sites/{site_id}/login-test`：手动登录测试。
- `POST /admin/relay-sites/{site_id}/checkin`：手动签到。
- `POST /admin/relay-sites/{site_id}/check-balance`：手动查余额。
- `GET /admin/relay-sites/{site_id}/groups`：查看分组列表。
- `POST /admin/relay-sites/{site_id}/api-keys`：在中转站创建 API Key。
- `POST /admin/relay-sites/{site_id}/link-channel`：自动创建或关联本系统渠道。

`link-channel` 行为：

- 如果指定 `provider_name` 已存在：更新该渠道账号 token / base_url / remark，可选不覆盖已有模型。
- 如果不存在：创建 `custom` provider，协议默认 `openai`，`base_url` 指向中转站兼容接口，账号用新创建/选择的 API Key。
- 支持选择中转站分组后将分组信息写入渠道备注/config，后续可用于路由筛选。

### 4. 定时任务

新增 `RelayTaskScheduler`，在 `main.py` lifespan 初始化后启动：

- 每 60 秒扫描 `relay_site_tasks` 中到期任务。
- `checkin`：执行签到，记录成功/失败、原始摘要、时间。
- `balance`：执行余额查询，记录余额/额度/原始摘要。
- 应用关闭时取消任务，避免泄漏。

不把中转站定时任务混入 `ModelClientPool.check_account_loop()`，因为这是“站点级运营动作”，不是普通模型渠道账号健康检查。

## 前端实现计划

在 `static/admin.html` 增加“中转站”页面：

1. 侧边栏新增 `中转站`，页面 key：`relay-sites`。
2. 页面包含：
   - 站点卡片列表：名称、框架、base_url、启用、最近签到、最近余额、自动关联渠道。
   - 新建/编辑弹窗：框架预设、base_url、用户名、密码、签到/余额定时开关与间隔、路径配置高级折叠区。
   - 操作按钮：登录测试、手动签到、查余额、查看分组、创建 API Key、创建/关联渠道。
3. 分组列表弹窗：展示 group id/name/倍率/可用模型等适配器能解析出的字段。
4. 创建 API Key 弹窗：名称、额度/过期/分组（按适配器支持动态显示）。
5. 关联渠道弹窗：选择“新建渠道”或“关联已有渠道”，填写渠道名、备注、模型路径、是否立即刷新模型。

## 测试计划

1. 后端单元测试：
   - Generic 路径渲染和 parser。
   - NewAPI 响应解析：登录、余额、分组、创建 key 的典型响应。
   - `link-channel` 新建与关联已有渠道。
2. API 测试：
   - CRUD relay site。
   - 手动签到/余额失败时返回可读错误且记录结果。
3. 前端静态测试：
   - 导航存在。
   - 页面渲染函数存在。
   - 关键按钮调用正确 API。
4. 如环境可用，运行 `pytest`；若没有 PostgreSQL/Redis，则至少运行前端/纯函数测试。

## 风险与处理

- NewAPI/sub2api 分支差异大：用预设 + 可覆盖路径模板，不硬编码单一版本。
- 账号密码登录可能涉及验证码/二次验证：接口返回明确错误；允许后续补 token/cookie 手动录入，但本次按用户要求优先账号密码。
- 密码明文：项目现有 provider account 也是类似配置风格；本次仅前端遮罩，不引入新的加密体系，避免扩大范围。
- 自动创建渠道会改变现有服务端配置：操作前端明确提示，后端写 operation log。
