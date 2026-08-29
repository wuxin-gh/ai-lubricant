# 文档体系梳理与维护层级规则落地

> 状态：`pending` → `in_progress` → `done`
> Whitepaper: `docs/project-system/whitepapers/protocol-passthrough.md`（同协议直通，与本次"分层文档边界"原则一致）
> Master plan item: `docs/project-system/master-plan.md` 的 P2 主题 "文档体系迁移" + "P1 同协议直通" 的衍生
> Created: 2026-06-02
> Updated: 2026-06-02

## TL;DR

- 现状：项目已有 `docs/project-system/` 四层结构（master-plan / whitepapers / plans / code-map），与用户给出的"维护层级规则"在职责上 1:1 对应，但**没有写明这套对应关系**。`docs/architecture.md` 过期、`docs/providers/README.md` 是上游 Gemini 库的 README、`docs/issues.md` 与 `docs/improvements.md` 内容重叠、缺 kimi-ai 文档、缺维护层级规则元文档。
- 目标：沿用现有 `project-system/` 命名，不新增 PLAN.md / WHITEPAPER.md；新建 `docs/audit/` 放诊断报告与维护层级规则；生成 1 个 `docs/{feature}.md` 示例；替换 `docs/providers/README.md`；修补 `docs/architecture.md` 缺失项。
- 不动代码；不改 `docs/project-system/` 内现有四层文件结构；不直接执行修复。

---

## Context

### 用户给出的"维护层级"规则

| 变更类型 | 必须检查/维护的文档 |
|----------|--------------------|
| 产品定位、核心功能、路线图、设计取舍 | PLAN.md |
| 架构、模块职责、数据流、协议、数据库、运行模式 | WHITEPAPER.md |
| 单个功能开发、功能修复、阶段性开发进度 | docs/{feature-name}.md |
| 具体实现、注释、测试、脚本 | 对应源码文件 |

执行规则：
1. Agent 在提交前必须先判断本次变更影响哪个层级。
2. 若影响 PLAN.md，只更新战略层内容，不写实现细节。
3. 若影响 WHITEPAPER.md，只更新技术规范、架构、数据流、协议、数据库等内容。
4. 若是功能开发或修复，必须维护对应 docs/{feature-name}.md，包括开发进度。**该目录为隐私，禁止提交、推送或共享；仅在本地维护。**
5. 若只是代码实现细节变化，优先更新代码注释或测试，不强行更新上层文档。
6. 文档无须更新时，Agent 必须在提交前说明："本次变更不影响文档层级，无需更新文档。"

### 项目已有结构（已通过 read 全面确认）

```
D:\code\model-api
├── main.py / admin.py / db.py / config.py / config_store.py / rd.py
├── rate_limiter.py / message_utils.py / tool_utils.py / model_metadata.py
├── limit_policy_store.py / balance_checker.py / usage_utils.py
├── providers/             # 12 个 Provider + quota.py
│   ├── base.py / custom.py / modelscope.py / kimi_ai.py
│   ├── qwen.py / xiaomi.py / eaichat.py / jiekou.py
│   ├── zenmux.py / puter.py / gemini.py / tabbit.py
│   └── quota.py
├── limits/                # 新限流策略子系统
│   ├── backend.py / manager.py / rules.py / provider_state.py
├── web/admin-react/       # 新 React + TS 管理端（Vite + AntD）
├── docs/
│   ├── README.md
│   ├── architecture.md    # 过期（缺 kimi-ai/limits/web/v1.responses）
│   ├── improvements.md    # 高/中/低优先级待办
│   ├── issues.md          # 模块/渠道问题清单
│   ├── platform.md / codex-prompt.md
│   ├── guides/  modules/  providers/
│   ├── project-system/    # ⭐ 四层结构
│   │   ├── README.md / master-plan.md / code-map.md
│   │   ├── whitepapers/  (4 篇: request-logging / token-accounting / model-routing / protocol-passthrough)
│   │   ├── plans/        (1 篇: 2026-06-01-project-documentation-system)
│   │   └── archive/
│   └── superpowers/
│       ├── plans/  (12 篇，最大 2026-06-02-react-admin-rewrite 4369 行)
│       └── specs/  (7 篇)
├── plans/                 # 根目录旧计划入口
│   ├── README.md
│   ├── 2026-05-22-documentation-foundation.md  (done)
│   ├── 2026-05-22-channel-and-module-docs.md   (done)
│   └── 2026-05-22-provider-limit-unification.md (进行中)
├── .sisyphus/             # 工作记忆
├── .claude/worktrees/     # 110 个 agent-* 残留子目录
├── CHANGELOG.md
└── README.md
```

### 维护层级与现有结构的映射（用户已确认"结合之前的文档"）

| 用户规则 | 项目已有实现 | 是否需要新增 |
|---------|------------|------------|
| PLAN.md | `docs/project-system/master-plan.md` | **否**（沿用） |
| WHITEPAPER.md | `docs/project-system/whitepapers/*.md` | **否**（沿用） |
| docs/{feature}.md | `docs/project-system/plans/*.md` + `docs/superpowers/plans/*.md` | 部分：缺独立 `docs/features/` 示例 |
| 源码注释 | 各 .py 文件 | **否**（保持原状） |

**关键判断**：用户规则中的"PLAN.md / WHITEPAPER.md"是**逻辑层级名**，不是**具体文件名**。现有 `project-system/` 已用 `master-plan.md` / `whitepapers/` 实现，无需新增顶层 `PLAN.md` / `WHITEPAPER.md`。本次工作要做的是：
- 把"维护层级规则"作为元文档写进现有四层
- 不破坏现有结构
- 用 `docs/audit/` 放诊断报告（独立，不污染 docs/）

---

## Work Objectives

### Core Objective
梳理项目文档与代码现状，按用户给出的"维护层级规则"对齐到现有 `docs/project-system/` 四层结构，输出一份诊断报告，生成 1 个 `docs/{feature}.md` 示例，并修补关键过期/错误文档。**不修复代码问题。**

### Concrete Deliverables

| # | 文件 | 类型 | 状态 |
|---|------|------|------|
| 1 | `.sisyphus/plans/docs-audit.md` | 本计划文件 | 生成 |
| 2 | `docs/audit/README.md` | 审计目录说明 | 生成 |
| 3 | `docs/audit/2026-06-02-doc-system-state-and-gaps.md` | 诊断报告正文 | 生成 |
| 4 | `docs/audit/maintenance-rules.md` | 维护层级规则元文档 | 生成 |
| 5 | `docs/audit/maintenance-levels-mapping.md` | 现有结构与规则映射表 | 生成 |
| 6 | `docs/features/README.md` | features 目录说明 | 生成 |
| 7 | `docs/features/kimi-ai.md` | kimi-ai 渠道功能文档（示例） | 生成 |
| 8 | `docs/providers/README.md` | **替换**上游 Gemini README | 修改 |
| 9 | `docs/project-system/code-map.md` | 补充 limits/ / web/admin-react/ / quota.py | 修改 |
| 10 | `docs/architecture.md` | 追加"维护层级规则"章节 + 修补 kimi-ai / limits / web / v1.responses 描述 | 修改 |
| 11 | `.sisyphus/drafts/docs-audit.md` | 工作草稿（执行后由 Sisyphus 删除） | 删除 |

### Definition of Done

- [ ] 上述 11 项文件全部生成或修改
- [ ] `docs/providers/README.md` 顶部明确标注"项目自有渠道索引"，不再出现上游 Gemini 库 Banner
- [ ] `docs/audit/` 内 README 链接全部 200（用 read 验证）
- [ ] `docs/features/kimi-ai.md` 包含"功能定位/接口/进度/测试/风险"五段
- [ ] 维护层级规则元文档与现有 project-system/ 四层结构 1:1 对应
- [ ] 不修改任何 .py 源码
- [ ] 不修改 `docs/project-system/master-plan.md` / `whitepapers/*.md` 内容
- [ ] 不动 .claude/worktrees/ 残留（仅在报告内指出）
- [ ] 不动 .sisyphus/run-continuation/ 状态 JSON
- [ ] 不提交任何文档（按用户规则，docs/{feature}.md 是隐私，但本次生成的 docs/features/kimi-ai.md 应按 .gitignore 处理）

### Must Have

- 诊断报告必须列出**至少 10 类**文档与代码不一致点
- 维护层级规则元文档必须包含用户原文表格和 6 条执行规则
- `docs/features/kimi-ai.md` 必须引用 `providers/kimi_ai.py` 中真实存在的类、属性、方法
- 报告必须独立 `docs/audit/`，不污染 `docs/architecture.md` 或 `docs/improvements.md`

### Must NOT Have（Guardrails）

- ❌ 不修改 `docs/project-system/master-plan.md` 内容
- ❌ 不修改 `docs/project-system/whitepapers/*.md` 内容
- ❌ 不修改任何 .py 源码
- ❌ 不删除 `.claude/worktrees/` 残留（仅记录）
- ❌ 不删除 `.sisyphus/run-continuation/` 状态（仅记录）
- ❌ 不生成新增的"代码修复"任务
- ❌ 不在 docs/{feature}.md 中包含真实账号/Token/Cookie
- ❌ 不修改 `docs/issues.md` / `docs/improvements.md` 内容（仅在 audit 报告中链接）
- ❌ 不把 `docs/audit/` 与 `docs/project-system/` 合并
- ❌ 不把 docs/{feature}.md 提交到 Git（应加入 .gitignore 或在 README 注明）

---

## Verification Strategy

### QA 决策
- **测试基础设施**：未启用（本次不写代码）
- **Agent 自动化验证**：每项文件交付前用 `read` 工具验证可读、用 `grep` 验证关键引用真实存在
- **人类验收**：报告交付后由用户确认是否进入 `/start-work` 执行

### 验证清单

| 任务 | 验证方式 | 通过条件 |
|------|----------|----------|
| 1.1-1.11 文件生成 | `glob docs/audit/*.md docs/features/*.md` | 11 个文件全部存在 |
| 1.8 替换 README | `read docs/providers/README.md` 头部 | 不再含 `<p align="center">` |
| 1.9 code-map 补充 | `grep "limits" docs/project-system/code-map.md` | 命中 `limits/` 段 |
| 1.10 architecture 修补 | `grep -c "KimiAiProvider\|limits/\|admin-react\|v1/responses" docs/architecture.md` | 每项 ≥ 1 |
| 1.7 features 示例 | `grep "class KimiAiProvider\|fetch_upstream_model_list" docs/features/kimi-ai.md` | 命中 |
| 隐私合规 | `grep -E "(token|password|cookie).*=.*['\"]" docs/features/kimi-ai.md` | 无命中（不含真实凭据） |
| 现有结构未破坏 | `read docs/project-system/master-plan.md` | 内容哈希不变（用 line count 对比） |
| 命名一致性 | `grep -l "PLAN.md" docs/audit/*.md` | 命中且明确说明"沿用 master-plan.md" |

---

## Execution Strategy

### 工作流（顺序执行，单人即可，不并行）

本次工作是文档写作，**不涉及多模块并行**。采用以下串行 + 内部检查点：

```
Step 1: 创建 .sisyphus/plans/docs-audit.md（本文件）
  ↓
Step 2: 创建 docs/audit/ 三份核心文件
  ├── docs/audit/README.md
  ├── docs/audit/maintenance-rules.md（用户规则原文）
  └── docs/audit/maintenance-levels-mapping.md（现有结构映射表）
  ↓
Step 3: 创建 docs/features/ 示例
  ├── docs/features/README.md
  └── docs/features/kimi-ai.md（核对 providers/kimi_ai.py 真实内容）
  ↓
Step 4: 替换 docs/providers/README.md（项目自有渠道索引）
  ↓
Step 5: 补充 docs/project-system/code-map.md（limits/ / web/admin-react/ / quota.py）
  ↓
Step 6: 修补 docs/architecture.md（追加"维护层级"章节 + 修补 4 个缺失项）
  ↓
Step 7: 创建 docs/audit/2026-06-02-doc-system-state-and-gaps.md（诊断报告正文）
  ↓
Step 8: 验证全部文件
  ↓
Step 9: 清理 .sisyphus/drafts/docs-audit.md
  ↓
Done
```

### 不使用并行 Wave 的原因
- 文件数量少（11 个）
- 文件之间有引用关系（如 features/kimi-ai.md 需引用 providers/kimi_ai.py 的真实内容，必须先核对再写）
- 串行可避免后期回填

### 单个任务 = 单个文件
- 每个 Write/Edit 只动一个文件
- 每完成一个文件立即 read 验证
- 总耗时 < 1 小时

---

## TODOs

### Task 1: 生成 docs/audit/README.md

**What to do**:
- 创建 `docs/audit/` 目录
- 写 README 包含：审计目录定位、与 docs/project-system/ 的边界、文件索引、维护说明

**Must NOT do**:
- 不要把 audit 目录归入 project-system/ 子目录
- 不要在 audit 中放"白皮书"（白皮书属于 project-system/whitepapers/）

**References**:
- 现有 docs/project-system/README.md 了解四层结构
- docs/project-system/archive/README.md 了解"归档"的写法

**Acceptance Criteria**:
- 文件存在，可读
- 包含 4-5 段：定位/边界/索引/使用方式/维护规则

---

### Task 2: 生成 docs/audit/maintenance-rules.md

**What to do**:
- 把用户原文的"维护层级"表格 + 6 条执行规则原样搬入
- 不做修改、补充或删减
- 顶部加 1 段"来源"注明"由用户 2026-06-02 提出"

**Must NOT do**:
- 不要把表格翻译或简化
- 不要加"为什么"等解读

**References**: 用户最新消息原文

**Acceptance Criteria**:
- 表格 5 列齐全：变更类型 / 必须检查/维护的文档
- 6 条执行规则完整

---

### Task 3: 生成 docs/audit/maintenance-levels-mapping.md

**What to do**:
- 写 4 行映射表：用户规则 → 现有文件 → 状态（已有/待补/缺失）
- 写"判断流程"：Agent 提交前按"4 个 if 分支"判断文档层级
- 写"feature 文档模板"：docs/{feature}.md 应包含哪几节

**Must NOT do**:
- 不要把现有 project-system/ 文件改名
- 不要新增 PLAN.md / WHITEPAPER.md

**References**:
- docs/project-system/README.md
- docs/project-system/master-plan.md
- docs/project-system/whitepapers/ 目录
- docs/project-system/plans/2026-06-01-project-documentation-system.md
- docs/superpowers/plans/2026-05-28-channel-admin-routing-optimization.md（feature 文档样例）

**Acceptance Criteria**:
- 映射表 4 行齐全
- 包含 docs/{feature}.md 模板 5 节：定位 / 当前进度 / 接口 / 测试 / 风险与待办

---

### Task 4: 生成 docs/features/README.md

**What to do**:
- 创建 `docs/features/` 目录
- 写 README 包含：用途、与 docs/superpowers/plans/ 的边界（spec 类放 superpowers，feature 类放 features）、隐私合规（必须加入 .gitignore 或 README 顶部红字警告）

**Must NOT do**:
- 不要把现有 superpowers/plans/ 内容搬过来
- 不要在 features/ 内放"白皮书"或"总计划"

**References**:
- docs/guides/new-chat-handoff.md 的写法

**Acceptance Criteria**:
- 顶部有红字或粗体警告：本目录内容为隐私，禁止提交/推送
- 包含 3-4 段说明

---

### Task 5: 生成 docs/features/kimi-ai.md（示例）

**What to do**:
- 先用 read 读 `providers/kimi_ai.py` 取真实内容（`class KimiAiProvider` / `fetch_upstream_model_list` / `_do_stream_chat` / `KNOWN_MODELS` / `UPSTREAM_URL` / `CHAT_PAGE_URL`）
- 按 5 段模板写：定位 / 接口 / 当前进度 / 测试 / 风险与待办
- 进度状态写明"渠道已实现但无渠道文档，本次首次建档"

**Must NOT do**:
- 不要在文档中写任何真实 Token / Cookie / API Key
- 不要写尚未实现的功能

**References**:
- `providers/kimi_ai.py` 全文
- `docs/providers/custom.md`（kimi-ai 继承 CustomProvider）
- `docs/providers/zenmux.md`（作为同结构文档样例）
- 模板来自 Task 3

**Acceptance Criteria**:
- 包含 5 段且每段 ≥ 2 行
- 至少引用 1 个 `providers/kimi_ai.py` 中的真实类/方法/常量
- 不含 `token=` `password=` `cookie=` 等隐私字符串
- 标注"待补：单元测试、文档与代码同步维护"

---

### Task 6: 替换 docs/providers/README.md

**What to do**:
- 备份：把当前上游 Gemini 库 README 移到 `docs/providers/_archive/upstream-gemini-readme.md`（保留可追溯）
- 重写 `docs/providers/README.md` 为本项目渠道索引：
  - 基础层：base.md
  - 内置渠道：qwen / xiaomi / eaichat / jiekou / zenmux / puter / gemini / tabbit / kimi-ai
  - 可配置渠道：custom / modelscope
  - 配额抽象：quota.py → 引用 providers/README.md 后续补 quota.md

**Must NOT do**:
- 不要删除原文件（要归档）
- 不要把 kimi-ai.md 写进 README（kimi-ai.md 还不存在，等 docs/features/kimi-ai.md 与 providers/kimi-ai.md 同步）

**References**:
- `providers/__init__.py` 的 `__all__` 列表（11 个 Provider）
- 当前 docs/providers/README.md（要被替换的）

**Acceptance Criteria**:
- 顶部不再含 `<p align="center">` 或上游 Banner
- 11 个渠道 + 1 个 quota 抽象全部列入
- 每个渠道一个 markdown 链接

---

### Task 7: 补充 docs/project-system/code-map.md

**What to do**:
- 在现有 7 个模块段落下追加 3 段：
  - "Provider 配额抽象"：`providers/quota.py`（QuotaDimension / QuotaTracker / WindowQuota / CountQuota）
  - "限流策略子系统"：`limits/` 目录（manager.py / backend.py / rules.py / provider_state.py）
  - "新管理端前端"：`web/admin-react/`（Vite + React + TS 重写）

**Must NOT do**:
- 不要修改现有 7 段
- 不要把 code-map.md 改写为"实施步骤"

**References**:
- 当前 docs/project-system/code-map.md
- `limits/manager.py` 入口
- `web/admin-react/package.json` 入口

**Acceptance Criteria**:
- 追加 3 段且每段含"关键文件 / 模块说明 / 相关白皮书（无则注明 N/A） / 活跃计划"
- 现有 7 段 byte-identical

---

### Task 8: 修补 docs/architecture.md

**What to do**:
- 顶部"最后更新"日期改为 2026-06-02
- Section 6 内置渠道表追加 `kimi-ai` 行
- Section 3 公共 API 表追加 `POST /v1/responses`、`POST /responses` 行
- 末尾追加"## 14. 文档维护层级"小节，引用 docs/audit/maintenance-rules.md

**Must NOT do**:
- 不要重写整个文档
- 不要删除现有 Section 1-13

**References**:
- 当前 docs/architecture.md
- docs/audit/maintenance-rules.md（本计划 Task 2）

**Acceptance Criteria**:
- 4 处修订全部命中
- "## 14. 文档维护层级"小节含 1-2 段

---

### Task 9: 生成 docs/audit/2026-06-02-doc-system-state-and-gaps.md（诊断报告）

**What to do**:
- 写报告正文，包含 5 部分：
  1. **执行摘要**（1 段）
  2. **现状概览**（项目结构图 + 文档统计）
  3. **代码与文档不匹配清单**（≥ 10 类，每类有"现象 / 影响 / 建议"三段）
  4. **维护层级合规检查**（4 个规则逐条核对）
  5. **附录**：缺失的渠道文档、新增的文件清单、`.gitignore` 建议
- 报告本身**不修复**任何问题，只列问题

**Must NOT do**:
- 不要把代码修复任务写进报告
- 不要把"待办"放进 docs/issues.md

**References**:
- 草稿 `.sisyphus/drafts/docs-audit.md` 中"探索结果"章节
- 现有 docs/issues.md / docs/improvements.md 内容

**Acceptance Criteria**:
- 5 部分齐全
- 至少 10 类不匹配
- 每类不匹配有"现象 / 影响 / 建议"

---

### Task 10: 验证全部文件

**What to do**:
- 用 `glob` 验证 11 个文件全部存在
- 用 `read` 抽样读 docs/providers/README.md、docs/features/kimi-ai.md、docs/audit/maintenance-rules.md 头部
- 用 `grep` 验证：
  - `docs/project-system/master-plan.md` 内容未被改（用 line count 对比基准 34 行）
  - `docs/project-system/whitepapers/*.md` 4 个文件未被改
- 用 `grep -E "(token|password|cookie).*=.*['\"]" docs/features/kimi-ai.md` 验证无凭据

**Acceptance Criteria**:
- 所有检查通过

---

### Task 11: 清理草稿

**What to do**:
- 删除 `.sisyphus/drafts/docs-audit.md`
- 注意：`.sisyphus/plans/docs-audit.md`（本文件）保留

**Acceptance Criteria**:
- 草稿文件不存在，plans/docs-audit.md 存在

---

## Commit Strategy

- 本次工作不涉及 Git 提交
- 用户规则中 docs/{feature}.md 是隐私，不应提交
- 建议在 README 提示用户手动把 `docs/features/` 加入 `.gitignore`
- 本计划文件 `.sisyphus/plans/docs-audit.md` 不提交（按 .sisyphus 约定）

---

## Success Criteria

### 验证命令
```powershell
# 1. 文件清单
Get-ChildItem docs/audit, docs/features -Filter *.md -Recurse -ErrorAction SilentlyContinue
# 期望：7 个 .md 文件

# 2. providers/README.md 不再是上游 Gemini 库
Select-String -Path docs/providers/README.md -Pattern "Gemini-API|gemini-webapi" -SimpleMatch
# 期望：无输出

# 3. architecture.md 已修补
Select-String -Path docs/architecture.md -Pattern "KimiAiProvider|kimi-ai|admin-react|web/admin-react|v1/responses|limits/"
# 期望：至少 3 处命中

# 4. features/kimi-ai.md 引用真实代码
Select-String -Path docs/features/kimi-ai.md -Pattern "KimiAiProvider|fetch_upstream_model_list|KNOWN_MODELS"
# 期望：≥ 2 处命中

# 5. 隐私合规
Select-String -Path docs/features/kimi-ai.md -Pattern "token\s*=\s*['""]|password\s*=\s*['""]|cookie\s*=\s*['""]"
# 期望：无输出

# 6. project-system 内容未破坏
Get-Content docs/project-system/master-plan.md | Measure-Object -Line
# 期望：仍是 34 行
```

### 最终交付清单
- [ ] Task 1-9 全部文件生成
- [ ] Task 10 验证通过
- [ ] Task 11 草稿已清理
- [ ] 用户确认进入 `/start-work` 执行

---

## Follow-ups（不在本次范围）

- 110 个 `.claude/worktrees/agent-*/` 残留清理（建议加 .gitignore + 手动 rm）
- `script/1.py / 2.py / 111.py` 等临时文件清理
- `config.json` / `config1/` 凭据轮换
- `docs/issues.md` 与 `docs/improvements.md` 合并方案（待用户决策）
- `docs/features/` 加入 .gitignore
- `docs/project-system/plans/2026-06-01-*.md` 复盘条目补完（第 70-74 行空 checkbox）
- 给 `docs/providers/quota.md` 单独建档（当前未存在）
- 给 `docs/audit/` 配套 CI 检查脚本
