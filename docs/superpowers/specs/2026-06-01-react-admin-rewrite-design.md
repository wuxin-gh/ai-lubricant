# React 管理端重写设计

日期：2026-06-01
状态：草案，待评审

## 目标

用 React + TypeScript 1:1 重写现有 `static/admin.html`（6057 行）管理端，覆盖所有 Tab 行为、保留全部交互细节，输出到 `/admin/v2`。**后端代码零改动**。新页面与旧 `admin.html` 并存，由用户后续按计划切换。

## 范围与边界

- 范围内：所有 Tab 与子页（仪表盘、渠道卡片、渠道详情/账号、模型路由、API Key、账号页、请求日志、兑换、服务配置、代理、余额方式、模型元数据、项目文档）。
- 范围内：登录态、`Authorization: Bearer` 透传、`localStorage` 持久化、跨标签页 token 同步、4 套主题（midnight/slate/emerald/light）、toast、modal、search-select、模型下拉补全。
- 范围外：后端 API、数据库结构、Python 单元测试。
- 不在范围：把请求路径/字段口径改掉——按你之前确认过的"前网页怎么请求，新页面就怎么请求"原样调用。

## 测试策略

- TDD 红绿重构：只覆盖纯函数层与无 UI 副作用的 hooks。
  - `utils/format.ts`（token 数、时长、百分比格式化）
  - `utils/requestPath.ts`（重试路径解析，跟现有 `S.requestPath` 行为一致）
  - `utils/debounce.ts`
  - `api/client.ts` 拦截器逻辑（401 清 token、错误字段优先级）
  - `auth/token.ts` 跨 tab BroadcastChannel 同步
  - `features/*/selectors.ts`（过滤/排序/分页纯函数）
- 不写 Antd 组件的 UI 测试，避免给组件库套 mock。UI 走手工验收。

## 技术栈

- Vite + React 18 + TypeScript
- React Router v6（hash router，避免后端要处理 fallback）
- Ant Design 5（与现有 admin.html 视觉接近，表格/表单/选择器/Modal 全部现成）
- axios（拦截器集中处理 401/响应错误）
- dayjs（与现有 litepicker/flatpickr 时间范围选择体验保持一致）
- 目录风格：feature-based，每个 Tab 一个目录

## 目录结构

```
web/admin-react/
├── package.json
├── vite.config.ts
├── index.html
└── src/
    ├── main.tsx
    ├── App.tsx
    ├── router.tsx
    ├── api/
    │   ├── client.ts        # axios 实例，拦截器注入 token、统一错误
    │   ├── auth.ts          # login/logout/check-auth
    │   ├── dashboard.ts
    │   ├── providers.ts
    │   ├── accounts.ts
    │   ├── models.ts        # 模型路由、模型组、模型元数据
    │   ├── keys.ts
    │   ├── logs.ts
    │   ├── redemption.ts
    │   ├── config.ts        # main/api-keys/proxies
    │   ├── balance.ts       # balance-methods
    │   └── docs.ts
    ├── auth/
    │   ├── token.ts         # localStorage 读写，跨 tab BroadcastChannel
    │   └── AuthGate.tsx     # 未登录跳 LoginPage
    ├── layout/
    │   ├── AppShell.tsx     # 左侧导航 + 顶部 + Outlet
    │   ├── Sidebar.tsx
    │   └── TopBar.tsx       # 主题切换
    ├── theme/
    │   ├── ThemeProvider.tsx
    │   └── themes.ts        # 4 套主题 token
    ├── components/
    │   ├── DataTable.tsx    # 复刻 table-modern 风格
    │   ├── Modal.tsx        # 包装 Antd Modal，对齐 .modal-* 视觉
    │   ├── Toast.tsx        # 全局 message + 自定义 toast 容器
    │   ├── SearchSelect.tsx # 复刻现有 search-select（输入即过滤 + tag 模式）
    │   ├── KeyValueEditor.tsx
    │   ├── JsonEditor.tsx
    │   ├── TimeRangePicker.tsx
    │   └── StatusBadge.tsx
    ├── features/
    │   ├── login/
    │   ├── dashboard/
    │   ├── channels/        # 渠道卡片 + 渠道详情
    │   ├── accounts/        # 账号列表 + 详情
    │   ├── models/          # 路由 / 模型组 / 元数据
    │   ├── api-keys/
    │   ├── request-logs/
    │   ├── redemption/
    │   ├── config/          # 服务配置
    │   ├── proxies/
    │   ├── balance-methods/
    │   └── docs/            # 项目文档
    └── utils/
        ├── format.ts        # token 数、时长、百分比
        ├── requestPath.ts   # 重试路径解析（与现有 S.requestPath 一致）
        └── debounce.ts
```

## API 封装

- 所有接口走 `/admin/...` 和 `/v1/...` 现有端点，**不引入新后端代码**。
- 形态：每个 api 文件导出 `xxx(params) => Promise<T>`；参数序列化与原 admin.html 保持一致（GET 用 query、PUT/POST 用 body；URL 里有路径参数的就拼到 URL）。
- 关键端点（仅列出全量重写时需要对齐的形态，调用方式按现有 admin.html 实现）：
  - `GET/POST /admin/login`、`POST /admin/logout`、`GET /admin/check-auth`
  - `GET/PUT /admin/config/main`、`GET /admin/config/main/{tokenizer-rules|server|logging|...}`
  - `GET /admin/config/api-keys`、`PUT /admin/config/api-keys/{enabled|add|{id}|disable}`
  - `GET /admin/model-routing`、`POST/PUT/DELETE /admin/model-routes[/{id}]`
  - `GET/POST/PUT/DELETE /admin/model-groups[/{name}]`
  - `GET/DELETE /admin/providers[/{name}]`、`PUT /admin/providers/{name}/{enabled|clear-conversation|custom|accounts/...}`
  - `GET/POST/DELETE /admin/balance-methods[/{id}]`、`POST /admin/balance-methods/{id}/test`
  - `GET /admin/providers/{name}/models`、`PUT/POST/DELETE /admin/providers/{name}/models[/{upstream}]`
  - `GET /admin/recent-logs`、`GET /admin/request-logs[/{id}]`
  - `GET /admin/dashboard-stats`、`GET /admin/stats`
  - `GET /admin/model-metadata`、`PUT /admin/model-metadata/{model_id|default}`
  - `GET /admin/custom-providers`、`POST /admin/custom-providers`
  - `GET /admin/config/proxies`
- 401：拦截器清 token + 跳 `/login`。
- 业务错误（status 4xx 非 401、5xx）：toast 显示 `detail` 或 `message` 字段，原始响应也带在 `error` 对象上方便页面细处理。
- 请求头：`Authorization: Bearer <token>` 来自 `localStorage.admin_token`，不存 cookie。

## 页面状态/数据流

- 每个 feature 内：`useApi` 自定义 hook（loading/error/data/refetch），避免每个页面手写 `useEffect`。
- 表单统一 `react-hook-form` + `zod` schema，按现有 admin.html 的字段约束复刻（必填、enum、pattern）。
- 列表筛选条件同步到 URL search params（刷新可恢复），与现有"筛选后 URL 可分享"的体验对齐。
- 详情/编辑页用 `/admin/v2/channels/:name` 这类嵌套路由，刷新不丢上下文。

## 错误处理

- 网络层：axios 拦截器统一 toast。
- 业务层：表单校验失败用 Antd Form 自带提示。
- 致命错误（503/500 持续）：用全局 `ErrorBoundary` 兜底，避免白屏。
- 重试：跟原 admin.html 一致——只在前端按钮触发，不做自动重试，避免双扣。

## 主题

- 4 套主题：midnight / slate / emerald / light，写到 `theme/themes.ts` 用 Antd ConfigProvider 切换。
- 主题选择存 `localStorage.admin_theme`，跨 tab 同步（用 `storage` 事件，跟 token 同一套机制）。
- 不破坏原 admin.html 的主题——它读自己的 localStorage，新页面读自己的，互不干扰。

## 路由

- `/#/login`
- `/#/` 仪表盘
- `/#/channels`、`/#/channels/:name`
- `/#/accounts`
- `/#/models`（包含路由 + 模型组 + 元数据）
- `/#/api-keys`
- `/#/request-logs`、`/#/request-logs/:id`
- `/#/redemption`
- `/#/config`、`/#/proxies`
- `/#/balance-methods`
- `/#/docs`

## 验证/交付

- 手工验收：
  - `pnpm dev` 起 Vite，开 `/admin/v2` 走一遍每个 Tab 主流程。
  - 对照 admin.html 截图核对交互差异。
  - 切换 4 套主题，刷新页面，确认主题持久化。
  - 多 tab 登录/登出，确认 token 同步。
  - 一键跑通所有写操作（保存、删除、刷新模型）。
- 交付标准：
  - 现有 admin.html 任何路径、任何按钮行为，新页面都有对应实现。
  - 后端代码只改 1 个文件（`admin.py` 加 1 个路由），共 1 处函数体。
  - `pnpm build` 产物输出到 `static/admin-react/`，不污染现有 `static/admin.html`。
  - 旧 `/admin` 入口依然可用。

## 后端改动清单（最小）

仅 1 个文件：

1. `admin.py` 增加一个路由：
   ```python
   @router.get("/v2", include_in_schema=False)
   @router.get("/v2/{path:path}", include_in_schema=False)
   async def admin_v2(path: str = ""):
       return FileResponse(_ADMIN_PAGE_FILE.parent / "admin-react" / "index.html")
   ```
2. `static/admin-react/` 目录放 Vite 构建产物（`index.html` + `assets/`）。
3. 不动 `static/admin.html`、不动 `main.py`、不动任何业务接口。

## 风险与对策

- **范围大**（10+ 个 Tab，细节多）：分阶段交付——每完成一个 Tab，先单独 review 再继续下一个。
- **视觉对齐**（现有 admin.html 自定义样式多）：先做 1-2 个 Tab 复刻定调，主题 token 通过后再批量。
- **API 路径差异**（部分用 `body`，部分用 `query`）：按 admin.html 当前形态 1:1 复刻，封装层做注释。
- **跨 tab token 同步**（现有通过 BroadcastChannel `__admin_token_sync__`）：新页面沿用同一频道名，复用同一 localStorage key `admin_token`。
