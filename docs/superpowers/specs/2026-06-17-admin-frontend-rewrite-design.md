# Admin Frontend Rewrite Design

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将现有单文件 `static/admin.html` (7947行) 重构为 React + Vite + TypeScript 的现代前端工程，采用渐进式迁移策略

**Architecture:** 
- 前端独立开发服务器（Vite），开发时通过 proxy 调后端 API
- 生产打包为静态文件，输出到 `static/dist/`，后端通过 `StaticFiles` 挂载
- React 18 + TypeScript + React Router + Zustand 状态管理
- 首阶段实现：管理后台外壳（登录、布局、路由、主题、API client），后续按页面渐进迁移

**Tech Stack:**
- React 18 + TypeScript 5
- Vite 5
- React Router v6
- Zustand (轻量状态管理)
- CSS Modules (样式隔离)
- Axios (API client)

---

## 项目结构

```
web/admin-frontend/
├── src/
│   ├── app/                      # 应用入口
│   │   ├── App.tsx              # 根组件
│   │   ├── App.module.css       # 全局样式
│   │   └── router.tsx           # 路由配置
│   ├── pages/                   # 页面组件
│   │   ├── Login/
│   │   │   ├── Login.tsx
│   │   │   └── Login.module.css
│   │   ├── Dashboard/
│   │   │   ├── Dashboard.tsx
│   │   │   └── Dashboard.module.css
│   │   └── ... (其他页面)
│   ├── components/              # 通用组件
│   │   ├── Layout/
│   │   │   ├── Layout.tsx
│   │   │   ├── Layout.module.css
│   │   │   ├── Sidebar.tsx
│   │   │   ├── Sidebar.module.css
│   │   │   ├── Topbar.tsx
│   │   │   └── Topbar.module.css
│   │   ├── ui/                  # 基础 UI 组件
│   │   │   ├── Button.tsx
│   │   │   ├── Card.tsx
│   │   │   ├── Tag.tsx
│   │   │   ├── Toggle.tsx
│   │   │   └── ...
│   │   └── UserMenu/
│   │       ├── UserMenu.tsx
│   │       └── UserMenu.module.css
│   ├── api/                     # API 调用层
│   │   ├── client.ts            # Axios 实例
│   │   ├── auth.ts              # 登录/登出 API
│   │   ├── providers.ts         # 渠道 API
│   │   └── ...
│   ├── store/                   # Zustand 状态管理
│   │   ├── authStore.ts         # 认证状态
│   │   ├── themeStore.ts        # 主题状态
│   │   └── providersStore.ts    # 渠道数据状态
│   ├── hooks/                   # 自定义 hooks
│   │   ├── useAuth.ts
│   │   └── useProviders.ts
│   ├── styles/                  # 全局样式
│   │   ├── variables.css        # CSS 变量（主题）
│   │   └── global.css           # 全局样式
│   ├── types/                   # TypeScript 类型定义
│   │   ├── api.ts               # API 响应类型
│   │   ├── models.ts            # 数据模型类型
│   │   └── index.ts
│   ├── utils/                   # 工具函数
│   │   ├── format.ts            # formatCount、formatTokenLimit 等
│   │   ├── escape.ts            # HTML escape
│   │   └── toast.ts             # Toast 通知
│   ├── main.tsx                 # 应用入口
│   └── vite-env.d.ts            # Vite 类型声明
├── public/                      # 静态资源
│   └── favicon.ico
├── index.html                   # HTML 模板
├── package.json
├── tsconfig.json
├── tsconfig.node.json
├── vite.config.ts               # Vite 配置（proxy、build output）
└── README.md
```

---

## 设计决策

### 1. 状态管理：Zustand vs Redux

**选择 Zustand**，理由：
- 管理后台状态简单（认证、主题、当前页数据）
- Zustand 轻量（~1KB），无 boilerplate
- 学习曲线低，迁移成本小

### 2. 样式方案：CSS Modules vs Tailwind

**选择 CSS Modules**，理由：
- 现有 `admin.html` 使用大量自定义 CSS 变量和精细样式
- CSS Modules 提供作用域隔离，迁移时可逐步复用现有样式
- 避免 Tailwind 带来的 class 膨胀和重写成本

### 3. 路由：React Router vs 其他

**选择 React Router v6**，理由：
- 事实标准，生态成熟
- 支持嵌套路由和懒加载
- 迁移现有 `navTo()` 逻辑直观

### 4. API 层：Axios vs Fetch

**选择 Axios**，理由：
- 拦截器方便统一处理认证、错误
- 自动 JSON 转换
- 取消请求支持

### 5. 渐进迁移策略

**阶段 1（本计划）：搭建外壳**
- 初始化 Vite + React + TypeScript 工程
- 实现登录页
- 实现主布局（Sidebar + Topbar）
- 实现主题系统
- 实现 API client 基础设施
- 实现路由结构

**阶段 2（后续）：逐页迁移**
- 一次迁移一个功能页面
- 保留旧 `admin.html` 作为参考
- 每个页面迁移后验证功能完整性

---

## 主题系统设计

复用现有 CSS 变量体系，支持 4 种主题：
- `midnight`（深夜黑）
- `slate`（蓝灰深色，默认）
- `emerald`（墨绿控制台）
- `light`（明亮浅色）

实现方式：
- 在 `<body>` 上切换 `theme-midnight`、`theme-slate` 等 class
- CSS 变量定义在 `src/styles/variables.css`
- 主题状态存储在 `themeStore.ts`，持久化到 `localStorage`

---

## API 层设计

### 认证流程
1. 用户输入密码 → `POST /admin/login` → 返回 token（或设置 cookie）
2. Axios 拦截器在每个请求头添加认证信息
3. 401 响应时自动跳转登录页

### API 模块拆分
- `api/auth.ts`：登录、登出
- `api/providers.ts`：渠道管理
- `api/models.ts`：模型管理
- `api/logs.ts`：日志查询
- 其他按功能模块拆分

---

## 开发与生产流程

### 开发模式
```bash
cd web/admin-frontend
npm run dev  # 启动 Vite dev server，默认 http://localhost:5173
```

Vite 配置 proxy：
```typescript
export default defineConfig({
  server: {
    proxy: {
      '/admin': 'http://localhost:8000',
      '/v1': 'http://localhost:8000',
    }
  }
})
```

### 生产构建
```bash
cd web/admin-frontend
npm run build  # 输出到 dist/
```

后端集成（修改 `main.py`）：
```python
# 挂载新前端静态文件
app.mount("/admin-static", StaticFiles(directory=BASE_DIR / "web" / "admin-frontend" / "dist"), name="admin-static")

# 修改 admin 路由，返回新前端入口
@app.get("/admin")
async def admin_page_new():
    return FileResponse(BASE_DIR / "web" / "admin-frontend" / "dist" / "index.html")
```

---

## 首阶段实现范围

### ✅ 完成项
- [x] 初始化 Vite + React + TypeScript 工程
- [x] 配置 Vite proxy
- [x] 实现 CSS 变量主题系统
- [x] 实现登录页（UI + 认证逻辑）
- [x] 实现主布局（Sidebar + Topbar + UserMenu）
- [x] 实现侧边栏导航（12 个页面菜单项）
- [x] 实现主题切换
- [x] 实现 API client（Axios 实例 + 拦截器）
- [x] 实现认证状态管理（authStore）
- [x] 实现路由配置（React Router）
- [x] 实现仪表盘占位页面（证明路由生效）

### ❌ 不在首阶段
- 具体功能页面实现（dashboard、channels、model-routing 等）
- 数据表格、表单、图表组件
- 复杂业务逻辑迁移

---

## 迁移风险与缓解

### 风险 1：功能遗漏
**缓解**：
- 保留旧 `admin.html` 作为参考
- 每个页面迁移前，列出功能清单
- 迁移后人工对照测试

### 风险 2：样式不一致
**缓解**：
- 复用现有 CSS 变量
- 组件级 CSS Modules 保证隔离
- 视觉回归测试（对比截图）

### 风险 3：API 兼容性
**缓解**：
- 不修改后端 API
- 前端适配现有响应格式
- TypeScript 类型约束 API 契约

---

## 后续迁移路线图

1. **阶段 1**（本计划）：外壳搭建 ✅
2. **阶段 2**：迁移 Dashboard 页面（仪表盘，数据卡片）
3. **阶段 3**：迁移 Channels 页面（渠道管理，表格 + 表单）
4. **阶段 4**：迁移 Model Routing 页面（模型路由，复杂交互）
5. **阶段 5**：迁移 Request Logs 页面（日志查询，分页 + 筛选）
6. **阶段 6**：迁移剩余页面
7. **阶段 7**：移除旧 `admin.html`，清理后端路由

---

## 验收标准

### 功能验收
- [ ] 登录页面：输入密码，点击登录，成功后跳转主页
- [ ] 主页布局：左侧边栏 + 顶部栏 + 内容区
- [ ] 侧边栏：显示 12 个菜单项，点击切换路由
- [ ] 主题切换：通过 UserMenu 切换 4 种主题，页面样式正确变化
- [ ] 用户菜单：点击头像展开菜单，包含主题切换、修改密码、退出登录
- [ ] 退出登录：点击退出，清除认证状态，跳转登录页
- [ ] 路由导航：URL 变化时，侧边栏高亮对应菜单项
- [ ] 开发模式：`npm run dev` 启动，热重载生效
- [ ] 生产构建：`npm run build` 成功，生成静态文件可访问

### 代码质量验收
- [ ] TypeScript：无 `any` 类型（除必要情况）
- [ ] ESLint：无警告和错误
- [ ] 组件拆分：单个组件文件 < 300 行
- [ ] API 层：统一错误处理，拦截器正确配置
- [ ] 样式隔离：使用 CSS Modules，无全局样式污染

### 性能验收
- [ ] 首屏加载时间 < 2s（本地开发环境）
- [ ] 构建产物大小 < 500KB（gzip 后）
- [ ] 路由懒加载生效（除首页外的页面按需加载）

---

## 参考资料

- 现有前端：`D:\code\model-api\static\admin.html`
- 后端 API：`D:\code\model-api\admin.py`
- 主入口：`D:\code\model-api\main.py`
- 项目文档：`D:\code\model-api\docs\`
