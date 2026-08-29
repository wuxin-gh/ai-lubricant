# 渠道卡片 - 定时检查 Tag 显示

## TL;DR

> **Quick Summary**: 在渠道列表的渠道卡片上，当渠道已配置定时健康检查时，显示绿色"定时检查" tag。
>
> **Deliverables**:
> - 后端 `_provider_summary_response` 新增 `health_check` 字段
> - 前端 `renderChannelCards` 卡片模板新增条件 tag 渲染
>
> **Estimated Effort**: Quick
> **Parallel Execution**: YES - 2 个独立任务可同时进行
> **Critical Path**: Task 1 + Task 2 (可并行)

---

## Context

### Original Request
在渠道列表页面，渠道卡片上面，如果该渠道已配置定时检查，增加一个'定时检查'tag 的显示

### Interview Summary
- **Tag 颜色**: 绿色，复用现有 `.tag.on` 样式
- **触发条件**: `health_check.enabled` 为 true
- **数据源**: provider config 中的 `health_check` 字段
- **当前缺失**: `_provider_summary_response` 未包含 `health_check` 字段

### Research Findings
- `admin.py:1481-1501` - `_provider_summary_response` 是渠道列表 API `GET /admin/providers` 的数据源，当前不包含 `health_check`
- `admin.py:1349` - `_provider_base_response` 已包含 `health_check: cfg.get("health_check", {})`
- `admin.html:1354-1424` - `renderChannelCards()` 渲染卡片，卡片模板在 1399-1418
- `health_check` 结构: `{"enabled": true, "interval_minutes": 30, "test_model": "", "test_prompt": "hi"}`
- Tag CSS: `.tag.on`(绿)、`.tag.off`(灰)、`.tag.warn`(黄)、`.tag.err`(红)

---

## Work Objectives

### Core Objective
渠道列表中，已启用定时健康检查的渠道卡片上显示"定时检查"绿色 tag

### Concrete Deliverables
- `admin.py` - `_provider_summary_response` 新增 `health_check` 字段
- `static/admin.html` - `renderChannelCards` 卡片模板新增条件 tag

### Must Have
- `health_check.enabled` 为 true 时显示 tag
- 使用绿色 `.tag.on` 样式

### Must NOT Have
- 不修改 provider detail 页面（已有 health check 显示）
- 不新增 CSS 样式（复用现有 tag）
- 不修改数据库

---

## Verification Strategy

### Test Decision
- **Infrastructure exists**: NO
- **Automated tests**: None
- **Agent-Executed QA**: YES

---

## Execution Strategy

### Parallel Execution Waves

```
Wave 1 (同时执行):
├── Task 1: 后端 - _provider_summary_response 添加 health_check 字段 [quick]
└── Task 2: 前端 - 渲染卡片模板添加定时检查 tag [quick]
```

---

## TODOs

- [ ] 1. 后端添加 health_check 字段到渠道列表 API

  **What to do**:
  - 在 `admin.py` 的 `_provider_summary_response` 函数返回字典中追加一行
  - 新增: `"health_check": cfg.get("health_check", {})`
  - 位置: `"models": _provider_models(name)` 之后（第 1500 行之后）

  **Must NOT do**:
  - 不要修改 `_provider_base_response`（已有此字段）
  - 不要新增 API 路由

  **Recommended Agent Profile**:
  - **Category**: `quick`
    - Reason: 单行代码追加，无复杂逻辑
  - **Skills**: []

  **Parallelization**:
  - **Can Run In Parallel**: YES
  - **Parallel Group**: Wave 1 (with Task 2)
  - **Blocks**: None
  - **Blocked By**: None

  **References**:
  - `admin.py:1481-1501` - `_provider_summary_response` 函数，在其中追加字段
  - `admin.py:1349` - `_provider_base_response` 中已有的 `health_check` 写法，直接复用

  **QA Scenarios**:

  ```
  Scenario: API 返回 health_check 字段
    Tool: Bash (curl)
    Steps:
      1. 启动服务或确认运行中
      2. curl -s http://localhost:8000/admin/providers -H "Authorization: Bearer <token>"
      3. 检查返回的 JSON 数组中每个 provider 对象
    Assertion: 每个 provider 对象包含 "health_check" 字段
    Evidence: .sisyphus/evidence/task-1-api-response.json

  Scenario: health_check 字段类型正确
    Tool: Bash (curl)
    Steps:
      1. 同上获取 providers 列表
      2. 检查 health_check 为对象类型（dict），非 null
    Assertion: typeof health_check === 'object'
    Evidence: .sisyphus/evidence/task-1-type-check.txt
  ```

  **Commit**: YES
  - Message: `feat(admin): add health_check field to provider summary response`
  - Files: `admin.py`

- [ ] 2. 前端渠道卡片添加定时检查 tag

  **What to do**:
  - 在 `static/admin.html` 中 `renderChannelCards` 函数的卡片模板 HTML 字符串内
  - 在 model-meta-tag 行（第 1415 行）之后或附近，添加条件渲染:
  - `${p.health_check?.enabled ? '<span class="tag on">定时检查</span>' : ''}`

  **Must NOT do**:
  - 不要移除或修改现有 tag（状态 badge、类型 tag、模型 tag）
  - 不要新增 CSS

  **Recommended Agent Profile**:
  - **Category**: `quick`
    - Reason: 单行 JS 条件语句追加，无复杂逻辑
  - **Skills**: []

  **Parallelization**:
  - **Can Run In Parallel**: YES
  - **Parallel Group**: Wave 1 (with Task 1)
  - **Blocks**: None
  - **Blocked By**: None (Task 1 也需完成才能看到效果，但代码本身独立)

  **References**:
  - `static/admin.html:1395-1418` - 卡片模板完整代码，tag 所在位置
  - `static/admin.html:1415` - `<span class="model-meta-tag">${providerTypeLabel(p)}</span>` - tag 参照写法
  - `static/admin.html:1398` - `statusBadge` 条件渲染模式: `status === 'disabled' ? '<span class="tag off">禁用</span>' : ...` - 条件写法参照
  - `static/admin.html:128-132` - Tag CSS 类定义（`.tag.on` 绿色）

  **QA Scenarios**:

  ```
  Scenario: 已启用定时检查的渠道显示 tag
    Tool: Playwright
    Preconditions: 至少一个渠道的 health_check.enabled 为 true
    Steps:
      1. 打开渠道列表页面 http://localhost:8000/static/admin.html
      2. 登录 admin
      3. 导航到"渠道"页面
      4. 找到 health_check 已启用的渠道卡片
      5. 检查卡片 meta 区域
    Assertion: 卡片中包含绿色 "定时检查" tag 文字
    Selector: .provider-card .tag.on（包含文字"定时检查"）
    Evidence: .sisyphus/evidence/task-2-tag-visible.png

  Scenario: 未启用定时检查的渠道不显示 tag
    Tool: Playwright
    Preconditions: 至少一个渠道的 health_check.enabled 为 false
    Steps:
      1. 同上打开渠道列表
      2. 找到 health_check 未启用的渠道卡片
      3. 检查卡片 meta 区域
    Assertion: 卡片中不包含"定时检查"tag
    Selector: .provider-card（不含.tag.on 或含"定时检查"的元素）
    Evidence: .sisyphus/evidence/task-2-tag-absent.png
  ```

  **Commit**: YES
  - Message: `feat(ui): show health check tag on channel cards`
  - Files: `static/admin.html`

---

## Commit Strategy

- **1**: `feat(admin): add health_check field to provider summary response` - `admin.py`
- **2**: `feat(ui): show health check tag on channel cards` - `static/admin.html`

---

## Success Criteria

### Verification Commands
```bash
# 验证 API 返回 health_check 字段
curl -s http://localhost:8000/admin/providers | python -c "import sys,json; d=json.load(sys.stdin); print(all('health_check' in p for p in d))"
# Expected: True
```

### Final Checklist
- [ ] API `GET /admin/providers` 返回包含 `health_check` 字段
- [ ] 已启用定时检查的渠道卡片显示绿色"定时检查" tag
- [ ] 未启用定时检查的渠道卡片不显示该 tag
- [ ] 现有 tag 和 UI 布局不受影响
