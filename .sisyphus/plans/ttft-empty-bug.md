# 修复请求日志「首字用时」全为空

## TL;DR

> **Quick Summary**: 后端在写入 `request_logs.first_token_ms` 时被 `if stream` 门控截断，导致所有非流式请求的 TTFT 永远为 NULL；前端 JS 又用 truthy 判断，遇到 `0` 也会被误判为空。两条一行代码级别的修复即可让"首字用时"列正常显示。
>
> **Deliverables**:
> - `main.py` 移除流式门控，TTFT 同时覆盖流式和非流式
> - `static/admin.html` 三处 truthy 判断改为 null 判断
> - curl + 浏览器两端回归验证
>
> **Estimated Effort**: Short
> **Parallel Execution**: YES - 2 个独立波次
> **Critical Path**: Task 1 → Task 2 → 验证

---

## Context

### Original Request
请求日志页面（`/admin` → 请求日志）所有行的「首字用时 / TTFT」列显示为空。期望看到每条请求的首 token 耗时（毫秒/秒）。

### Interview Summary
- 用户目标：定位 + 修复「首字用时」全为空的根因。
- 用户偏好：边查边修，一次到位。
- 用户已确认字段语义为 **TTFT（首 token 时延）**。

### Research Findings
- `static/admin.html:3145` 读取 `r.first_token_ms`（同名 DB 列），NULL 时渲染 `'-'`。
- `db.py:982` 查询 SQL 已 SELECT `first_token_ms`，JSON 序列化正确。
- `main.py:1291` 是问题点：
  ```python
  if stream and not ttft_recorded and _has_first_token_content(chunk):
      ttft_ms = _duration_ms(attempt_start)
      ...
      route_info["ttft_ms"] = ttft_ms
  ```
  `if stream` 门控让**非流式**请求永远走不到 TTFT 写入，DB 列保持 NULL。
- `static/admin.html` 的 `r.first_token_ms ? ... : '-'` 写法：若 `first_token_ms === 0` 也会判为假，渲染 `'-'`（次要）。

### Metis Review
- 已识别 4 个根因，分级为 2 P0 + 2 P1。
- 已确认 `_chat_with_retry` 内部 INSERT/UPDATE 顺序正确（先 INSERT 占位，流结束 UPDATE 覆盖）。
- 修复 `/v1/chat/completions` 同样能惠及 `/v1/responses`、`/v1/messages`（共用同一 `_chat_with_retry`）。
- 前端列表混合了 parent（用户面向）行和 child（渠道重试）行；当前数据模型不打算改。

---

## Work Objectives

### Core Objective
让 `/admin/request-logs` 列表页中每条日志的「首字用时」列正确显示毫秒级数值，覆盖流式和非流式两种调用模式。

### Concrete Deliverables
- 修复 `main.py` 中 TTFT 捕获的流式门控 bug
- 修复 `static/admin.html` 中三处 truthy 判断
- curl 验证两条不同模式请求在 DB 中 `first_token_ms > 0`

### Definition of Done
- [ ] curl 非流式请求 → DB `request_logs.first_token_ms IS NOT NULL` 且 > 0
- [ ] curl 流式请求 → DB `request_logs.first_token_ms IS NOT NULL` 且 < duration_ms
- [ ] 浏览器请求日志页 → 「首字用时」列显示如 `0.45s`，无 `-`

### Must Have
- 流式 / 非流式两种请求模式的 TTFT 都能被记录
- 前端 `0` 不会被误判为 `-`

### Must NOT Have (Guardrails)
- 不改动 DB Schema / 接口路径 / 接口响应字段
- 不重写 `request_logs` 表数据模型（parent/child 双行结构保留）
- 不新增依赖
- 不动 `providers/` 下的渠道实现

---

## Verification Strategy (MANDATORY)

> **ZERO HUMAN INTERVENTION** - 全部由 agent 执行 curl + 浏览器/JS 单元验证。

### Test Decision
- **Infrastructure exists**: N/A（本次不写自动化单测，只写 curl 集成验证 + 浏览器手工 JS 验证）
- **Automated tests**: None（一次性 bug 修复，靠 curl 端到端断言）
- **Framework**: 无
- **QA Policy**: 每个 task 必须附 1 个 happy-path + 1 个 edge-case curl 场景，证据存到 `.sisyphus/evidence/task-{N}-*.{log,json}`。

---

## Execution Strategy

### Parallel Execution Waves

```
Wave 1 (1 个独立任务 - 后端最小补丁):
└── Task 1: main.py 移除流式门控

Wave 2 (1 个独立任务 - 前端最小补丁):
└── Task 2: admin.html 改 truthy 判断为 null 判断

Wave 3 (1 个独立任务 - 端到端验证):
└── Task 3: curl + 浏览器两层验证

Critical Path: Task 1 → Task 3
Parallel: Task 1 与 Task 2 文件不重叠，可并行
```

---

## TODOs

- [ ] 1. **修复 `main.py` TTFT 捕获门控**

  **What to do**:
  - 打开 `D:\code\model-api\main.py` 第 1291 行
  - 将：
    ```python
    if stream and not ttft_recorded and _has_first_token_content(chunk):
    ```
    改为：
    ```python
    if not ttft_recorded and _has_first_token_content(chunk):
    ```
  - 移除门控后，`_chat_with_retry` 在流式和非流式模式下都会在第一次出现内容时设置 `route_info["ttft_ms"]`。
  - 不需要新增 import / 函数 / 变量；`ttft_recorded` 在第 1231 行已经定义，作用域覆盖本次使用。

  **Must NOT do**:
  - 不要改 `_has_first_token_content` 的实现（`main.py:556-597`）
  - 不要改 `_duration_ms`、`_last_route_first_token_ms`、`_finalize_channel_attempt_log`、`_build_channel_attempt_log`
  - 不要把门控条件换成 `if not stream` 或其它反向条件
  - 不要碰 `db.py` 的 INSERT/UPDATE SQL

  **Recommended Agent Profile**:
  > 一行代码级修补，1 个文件，0 风险。
  - **Category**: `quick`
    - Reason: 5 秒级定位 + 1 行删除 + 视觉 diff
  - **Skills**: `[]`
    - 无需特殊技能，纯文本编辑
  - **Skills Evaluated but Omitted**:
    - `playwright`: 不需要（本次不验证 UI）
    - `git-master`: 单行直接提交，不需要 atomic commit skill

  **Parallelization**:
  - **Can Run In Parallel**: YES
  - **Parallel Group**: Wave 1（与 Task 2 并行）
  - **Blocks**: Task 3（验证依赖本补丁落地）
  - **Blocked By**: None

  **References**:

  **Pattern References**:
  - `D:\code\model-api\main.py:1230-1231` — `attempt_start = time.time()` 与 `ttft_recorded = False` 紧邻，确认二者已存在于循环作用域
  - `D:\code\model-api\main.py:1296` — `yield chunk` 在条件分支之后，确认 capture → yield 的顺序与 SSE 客户端收到的时序一致

  **API/Type References**:
  - `D:\code\model-api\main.py:556-597` — `_has_first_token_content` 接受 str（SSE）与 dict（OpenAI chunk）两种 chunk；非流式模式 provider 通常 yield 一个 dict，`choices[0].message.content` 路径会命中

  **External References**: 无

  **Acceptance Criteria**:

  > Agent-Executable Verification Only

  - [ ] `grep -n "if stream and not ttft_recorded" D:\code\model-api\main.py` → 0 行命中
  - [ ] `grep -n "if not ttft_recorded" D:\code\model-api\main.py` → 命中 1 行（line 1291 附近）
  - [ ] `python -c "import ast; ast.parse(open(r'D:\code\model-api\main.py', encoding='utf-8').read())"` → exit code 0

  **QA Scenarios (MANDATORY)**:

  ```
  Scenario: 流式请求 TTFT 被记录
    Tool: Bash (curl)
    Preconditions: 服务在 localhost:8000 运行，admin token、API key 已知
    Steps:
      1. POST /v1/chat/completions, body={"model":"...","messages":[{"role":"user","content":"hi"}],"stream":true}, Authorization=Bearer $KEY
      2. 读取完整 SSE 流直至 [DONE]
      3. GET /admin/request-logs?limit=5&start_time=...&end_time=..., Authorization=Bearer $ADMIN
      4. 在返回 JSON rows 中找到对应 request_id 的行
    Expected Result: 该行 first_token_ms 为正整数，> 0 且 < duration_ms
    Failure Indicators: first_token_ms === null 或 === 0 或 === undefined
    Evidence: .sisyphus/evidence/task-1-streaming-ttft.json

  Scenario: 非流式请求 TTFT 被记录
    Tool: Bash (curl)
    Preconditions: 同上
    Steps:
      1. POST /v1/chat/completions, body={"model":"...","messages":[{"role":"user","content":"hi"}]}（无 stream 字段）, Authorization=Bearer $KEY
      2. 收到完整 JSON 响应
      3. GET /admin/request-logs?limit=5&start_time=...&end_time=..., Authorization=Bearer $ADMIN
      4. 在返回 JSON rows 中找到对应 request_id 的行
    Expected Result: 该行 first_token_ms 为正整数，> 0 且 <= duration_ms
    Failure Indicators: first_token_ms === null
    Evidence: .sisyphus/evidence/task-1-nonstream-ttft.json
  ```

  **Evidence to Capture**:
  - [ ] `.sisyphus/evidence/task-1-streaming-ttft.json`（curl 流式响应 + DB 行片段）
  - [ ] `.sisyphus/evidence/task-1-nonstream-ttft.json`（curl 非流式响应 + DB 行片段）

  **Commit**: YES
  - Message: `fix(logs): measure TTFT for non-stream requests`
  - Files: `main.py`
  - Pre-commit: `python -c "import ast; ast.parse(open('main.py', encoding='utf-8').read())"`

---

- [ ] 2. **修复 `static/admin.html` 的 truthy 判断**

  **What to do**:
  - 打开 `D:\code\model-api\static\admin.html`
  - 第 3145 行：
    - 旧：`const ttft = r.first_token_ms ? fmtSec(r.first_token_ms) : '-';`
    - 新：`const ttft = r.first_token_ms != null ? fmtSec(r.first_token_ms) : '-';`
  - 第 3402 行：
    - 旧：`const ttft = item.first_token_ms ? \`${(item.first_token_ms / 1000).toFixed(2)}s\` : '-';`
    - 新：`const ttft = item.first_token_ms != null ? \`${(item.first_token_ms / 1000).toFixed(2)}s\` : '-';`
  - 第 3635 行：
    - 旧：`const ttft = r.first_token_ms ? ((r.first_token_ms)/1000).toFixed(2) : '-';`
    - 新：`const ttft = r.first_token_ms != null ? ((r.first_token_ms)/1000).toFixed(2) : '-';`
  - 保持其余代码不变。

  **Must NOT do**:
  - 不要把 `!=` 改成 `!==`（DB 后端对 NULL Python 端为 None，JS 端为 null，`!= null` 同时覆盖 undefined 与 null）
  - 不要顺手重构 `mkTimeCell`、`renderAttemptsPath`、`showRequestLogDetail` 的其它逻辑
  - 不要改 HTML 结构 / CSS / 其它变量

  **Recommended Agent Profile**:
  > 3 处独立单行替换，1 个文件，0 风险。
  - **Category**: `quick`
    - Reason: 文本查找替换，3 处独立操作
  - **Skills**: `[]`
  - **Skills Evaluated but Omitted**:
    - `playwright`: 由 Task 3 统一验证，不在单测里

  **Parallelization**:
  - **Can Run In Parallel**: YES
  - **Parallel Group**: Wave 2（与 Task 1 并行；与 Task 1 文件不冲突）
  - **Blocks**: Task 3
  - **Blocked By**: None

  **References**:

  **Pattern References**:
  - `D:\code\model-api\static\admin.html:3142-3148` — `mkTimeCell` 全函数体
  - `D:\code\model-api\static\admin.html:3400-3420` — `renderAttemptsPath` 中第 3402 行上下文
  - `D:\code\model-api\static\admin.html:3633-3640` — `showRequestLogDetail` 中第 3635 行上下文

  **API/Type References**: 无（前端只读 JSON 字段，不涉及接口契约变化）

  **External References**: 无

  **Acceptance Criteria**:
  - [ ] `grep -n "r.first_token_ms ?" D:\code\model-api\static\admin.html` → 0 行命中
  - [ ] `grep -n "item.first_token_ms ?" D:\code\model-api\static\admin.html` → 0 行命中
  - [ ] `grep -n "first_token_ms != null" D:\code\model-api\static\admin.html` → 命中 3 行

  **QA Scenarios (MANDATORY)**:

  ```
  Scenario: JS 渲染逻辑单元验证（r.first_token_ms = 0）
    Tool: Bash (node -e)
    Preconditions: Node.js 可用
    Steps:
      1. node -e "const v = 0; const out = v != null ? '0.00s' : '-'; console.log(out)"
      2. 期望输出 0.00s
      3. node -e "const v = null; const out = v != null ? '0.00s' : '-'; console.log(out)"
      4. 期望输出 -
    Expected Result: 两种 case 分别输出 '0.00s' 和 '-'
    Failure Indicators: 0 被输出为 '-'
    Evidence: .sisyphus/evidence/task-2-null-check.log

  Scenario: 浏览器实际渲染 - 首字用时列不为空
    Tool: Bash (curl) + 浏览器手工或 Playwright
    Preconditions: 服务运行，admin 已登录，请求日志页有数据
    Steps:
      1. 打开 /admin → 请求日志
      2. 任选一行
      3. 检查「耗时 / TTFT」单元格内是否出现形如 0.4X s 的文本
    Expected Result: 至少 1 行的 TTFT 子项显示为秒数，不是 '-'
    Failure Indicators: 所有行都显示 '-'
    Evidence: .sisyphus/evidence/task-2-render.png 或 手工截图
  ```

  **Evidence to Capture**:
  - [ ] `.sisyphus/evidence/task-2-null-check.log`（node -e 输出）
  - [ ] `.sisyphus/evidence/task-2-render.png`（浏览器截图，由 orchestrator 通过 Playwright 拍摄）

  **Commit**: YES
  - Message: `fix(admin): render TTFT cell with explicit null check`
  - Files: `static/admin.html`
  - Pre-commit: `grep -c "first_token_ms != null" static/admin.html`（期望 ≥ 3）

---

- [ ] 3. **端到端回归验证**

  **What to do**:
  - 启动 `python main.py`（或确认已在运行）
  - 用 admin token 调 `GET /admin/request-logs?limit=20&start_time={today_start}&end_time={now}`，dump JSON
  - 至少发起 1 次流式 + 1 次非流式请求，间隔 5 秒，再查一次
  - 校验：两次新增的行 `first_token_ms` 均为正整数；非流式行的 `first_token_ms <= duration_ms`
  - 用 Playwright 打开 `/admin` 页面，登录，截屏请求日志列表，目视确认首字用时列不再全空

  **Must NOT do**:
  - 不要修改 `main.py` 或 `admin.html`（验证只读）
  - 不要在生产库上跑；用现有测试环境

  **Recommended Agent Profile**:
  - **Category**: `unspecified-low`
    - Reason: 串 curl + Playwright，3-5 个步骤
  - **Skills**: `["playwright"]`
    - `playwright`: 浏览器登录 + 截屏
  - **Skills Evaluated but Omitted**:
    - `git-master`: 验证阶段不提交

  **Parallelization**:
  - **Can Run In Parallel**: NO
  - **Parallel Group**: Wave 3（最终串行验证）
  - **Blocks**: 无
  - **Blocked By**: Task 1, Task 2

  **References**:

  **Pattern References**:
  - `D:\code\model-api\admin.py:2303-2328` — `GET /admin/request-logs` 接口签名，确认 query 字段 `limit/offset/start_time/end_time/provider_name/model/success`
  - `D:\code\model-api\db.py:949-997` — `query_request_logs` 返回 `{total, rows: [...]}`

  **API/Type References**: 无新接口

  **External References**:
  - 官方: `https://playwright.dev/python/docs/screenshots` — Playwright 截屏 API

  **Acceptance Criteria**:
  - [ ] curl 流式验证 → 1 行新日志 first_token_ms > 0
  - [ ] curl 非流式验证 → 1 行新日志 first_token_ms > 0
  - [ ] Playwright 截屏 → 「首字用时」列至少 1 行显示秒数

  **QA Scenarios (MANDATORY)**:

  ```
  Scenario: 流式 + 非流式混合的 DB 行验证
    Tool: Bash (curl)
    Preconditions: 服务运行、admin token + api key 可用
    Steps:
      1. 记录当前 epoch 秒 T0
      2. POST /v1/chat/completions stream=true, body={简单 prompt} → 收到 SSE 流
      3. POST /v1/chat/completions（默认非流）, body={简单 prompt} → 收到 JSON
      4. 记录 T1
      5. GET /admin/request-logs?limit=10&start_time=T0&end_time=T1
      6. 解析返回 JSON，断言每行 first_token_ms 是 number 且 > 0
    Expected Result: 新增 2 行日志，first_token_ms 均为正整数
    Failure Indicators: 任一行为 null
    Evidence: .sisyphus/evidence/task-3-mixed-ttft.json

  Scenario: Playwright 浏览器视觉验证
    Tool: Playwright (chromium, headless)
    Preconditions: 服务运行、admin 账号可用
    Steps:
      1. 打开 /admin 登录页
      2. 输入 admin 密码登录
      3. 导航到「请求日志」
      4. 等待表格渲染
      5. 截屏整页 → 路径 .sisyphus/evidence/task-3-page.png
      6. 在浏览器内执行 JS：`document.querySelectorAll('table td').length`；并 grep 任意单元格 innerText 是否包含 `s`（秒单位）且不全是 `-`
    Expected Result: 截屏中可肉眼看到「首字用时」列出现 `X.XXs` 文本
    Failure Indicators: 截屏中 TTFT 列全部为 `-`
    Evidence: .sisyphus/evidence/task-3-page.png + .sisyphus/evidence/task-3-dom.json
  ```

  **Evidence to Capture**:
  - [ ] `.sisyphus/evidence/task-3-mixed-ttft.json`
  - [ ] `.sisyphus/evidence/task-3-page.png`
  - [ ] `.sisyphus/evidence/task-3-dom.json`

  **Commit**: NO（验证任务，不提交代码）

---

## Final Verification Wave (MANDATORY — after ALL implementation tasks)

> 4 review agents run in PARALLEL. ALL must APPROVE. Present consolidated results to user and get explicit "okay" before completing.

- [ ] F1. **Plan Compliance Audit** — `oracle`
  Read the plan end-to-end. For each "Must Have": verify implementation exists (read file, curl endpoint, run command). For each "Must NOT Have": search codebase for forbidden patterns — reject with file:line if found. Check evidence files exist in `.sisyphus/evidence/`. Compare deliverables against plan.
  Output: `Must Have [N/N] | Must NOT Have [N/N] | Tasks [N/N] | VERDICT: APPROVE/REJECT`

- [ ] F2. **Code Quality Review** — `unspecified-high`
  Run `python -c "import ast; ast.parse(open('main.py', encoding='utf-8').read())"` and same for `admin.html` (note: html ast not applicable; do `python -m html.parser` 或只用 grep 校验)。Review all changed files for: `as any`/`@ts-ignore`, empty catches, console.log in prod, commented-out code, unused imports. Check AI slop: excessive comments, over-abstraction, generic names.
  Output: `Syntax [PASS/FAIL] | Diff [N lines] | Files [N clean/N issues] | VERDICT`

- [ ] F3. **Real Manual QA** — `unspecified-high` (+ `playwright` skill if UI)
  Start from clean state. Execute EVERY QA scenario from EVERY task — follow exact steps, capture evidence. Test cross-task integration. Test edge cases: empty state, invalid input, rapid actions. Save to `.sisyphus/evidence/final-qa/`.
  Output: `Scenarios [N/N pass] | Integration [N/N] | Edge Cases [N tested] | VERDICT`

- [ ] F4. **Scope Fidelity Check** — `deep`
  For each task: read "What to do", read actual diff (git log/diff). Verify 1:1 — everything in spec was built (no missing), nothing beyond spec was built (no creep). Check "Must NOT do" compliance. Detect cross-task contamination.
  Output: `Tasks [N/N compliant] | Contamination [CLEAN/N issues] | Unaccounted [CLEAN/N files] | VERDICT`

---

## Commit Strategy

- **Task 1**: `fix(logs): measure TTFT for non-stream requests` - main.py
- **Task 2**: `fix(admin): render TTFT cell with explicit null check` - static/admin.html

---

## Success Criteria

### Verification Commands
```bash
# 语法
python -c "import ast; ast.parse(open(r'D:\code\model-api\main.py', encoding='utf-8').read())"  # Expected: exit 0

# 关键 diff 检查
grep -n "if stream and not ttft_recorded" D:\code\model-api\main.py  # Expected: no match
grep -n "if not ttft_recorded" D:\code\model-api\main.py             # Expected: 1 match
grep -n "first_token_ms != null" D:\code\model-api\static\admin.html  # Expected: ≥ 3 matches

# 端到端
curl -s -X POST http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"model":"...","messages":[{"role":"user","content":"hi"}]}' > resp1.json
curl -s -X POST http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"model":"...","messages":[{"role":"user","content":"hi"}],"stream":true}' > resp2.sse
curl -s "http://localhost:8000/admin/request-logs?limit=5" \
  -H "Authorization: Bearer $ADMIN" | jq '.rows[].first_token_ms'  # Expected: numbers, no null
```

### Final Checklist
- [ ] main.py 1291 行门控已移除
- [ ] admin.html 三处 truthy 改 null
- [ ] 流式 + 非流式 curl 各 1 次，DB 都有 TTFT
- [ ] Playwright 截屏显示「首字用时」列非空
