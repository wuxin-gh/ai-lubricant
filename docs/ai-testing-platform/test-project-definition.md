# 测试项目与知识引擎 · 定案（2026-10-03）

> 本文是**根设计**，纠正之前三处理解偏差。后续所有数据模型/接口/页面以此为准。

## 一、"测试项目"的定义（关键纠正）

**测试项目 ≠ 被测系统，也 ≠ coding 项目。**

| | 被测系统 | coding 项目 | **测试项目** |
|---|---|---|---|
| 是什么 | 庞大的被测对象世界（你们整个平台） | 只站**开发维度**（代码/issue） | **整个项目维度**（开发+产品+测试+管理） |
| 能否被概括 | ❌ 不能 | 能 | 能——它是**测试工作的项目容器** |
| 关系 | — | 两个东西，**不混** | 独立实体，**全新表，与 coding 零重合** |

**测试项目 = 围绕测试组织起来的项目实体**，它承载全维度信息，不同角色（开发/产品/测试/管理）从不同角度切入——**身份是其次，项目是主体**。

**初期完全独立**（不复用 coding 任何表）；将来可让 coding 作为子集接入。

## 二、测试项目**不拥有代码，只配 git**

- 测试项目**不存代码**，只存 **git 配置**（1-N 个仓库：URL/branch/凭据引用）
- 需要代码时**去拉快照**（服务端 clone）→ 跑 Graphify → 图谱
- 代码、需求、用例、管理 —— **全是测试项目自己的新表**

## 三、版本是横切维度（关键补充）

同一测试项目，**不同版本知识不同**：
- 代码图谱：不同 commit/tag
- 需求：不同 PRD 版本
- 用例：随版本演进

**每条知识带 `version` 标签**，支持**版本间 diff** → 决定"哪些用例要重测"（增量测试根基）。之前的 `stale` 只是单点失效，不够。

## 四、四层缺口的定论（用户点破）

之前只做了内部 adapter，**对外四层全缺**：

| 层 | 缺什么 |
|---|---|
| **数据层** | 测试项目表、源配置表、版本表、测试知识表（bug_pattern/用例关联/profile） |
| **接口层** | 初始化图谱/更新图谱/扫描用例/读取PRD 的全套方法 |
| **AI 接入层** | PRD 读取、bug 归纳、锚定（用 dsh） |
| **页面显示层** | 项目配置、图谱查看、导入、可靠性仪表 |

## 五、数据源是"适配器"问题（用户关注的外在形式）

外面千姿百态，内部归一：

**用例源**：XMind 思维导图 / 禅道 / 自家平台 / 数据库 / Excel / 通用 JSON 兜底
**PRD 源**：飞书 / 钉钉 / Word / 内部文档 / 通用文本兜底
**代码源**：1-N 个 git 仓库

**统一原则**：每种外部形式 = 一个**源适配器**，只做"拉取+解析成中间格式"，**抽取（规则/锚定）走统一流水线**。

## 六、同步触发（用户问的"定时还是 git 更新"）

每种源配自己的触发，不一刀切：
- **手动**（所有源，页面点）
- **定时**（PRD/用例，cron，复用平台 scheduler）
- **git push webhook**（代码源，仿 `webhook_review_worker`）
- **按需**（导入文件后立即触发）

代码图谱更新：push → 拉 diff → Graphify 增量重抽 → 锚点 hash 变 → 沿边标 stale。

## 七、可靠性对外呈现（用户问的"图谱是否可靠"）

**门禁的对外呈现**，不隐藏：
- **来源徽章**：`deterministic`（Graphify，可信）vs `ai`（dsh，需确认）
- **置信度**：`EXTRACTED(1.0)` / `INFERRED(0.55-0.95)` / `candidate`
- **锚定状态**：锚到代码=confirmed，锚不到=candidate
- **stale**：代码变了没更新 → 标红"可能过期"

页面每条知识带这些标记，一眼看出哪条可靠。

## 八、已确认的架构决策（2026-10-03）

用户确认：

1. **数据源双轨**：
   - **A 轨（内置适配器）**：确定性格式纯代码解析——excel / csv / json / markdown / word(.docx) / xmind / git
   - **B 轨（Agent 通道）**：平台**不写解析器**，只提供**取内容**的通道（接口 / MCP / Skill 三种任选）——飞书 / 钉钉 / 禅道 / Web URL / 内部 API / 任意 DB
   - **B 轨即 analyst 工作流**：`source.fetch → AI 解析 → knowledge.ingest（过锚点闸+可测闸）`——"读 PRD"和"读飞书里的 PRD"是同一条路
2. **版本 = 人工版本号 + 可选 git tag**：`mc_test_project_release` 是**版本指针快照**（记录"v1.2 时各源分别是什么版本"），支持 release 间 diff → 增量测试根基
3. **图谱 = 力导向图**：选 **react-force-graph-2d**（2D Canvas 高性能 + 节点/边交互 + Graphify graph.json 格式直接兼容）
   - 节点**颜色**=类型（代码锚点/规则/用例/bug）
   - 节点**透明度**=可靠性（confirmed 实色 / candidate 半透明 / stale 红边）
   - 点击节点 → 详情面板（置信度/来源徽章/锚定状态/版本）

## 九、实施阶段

| 阶段 | 内容 | 产出 |
|---|---|---|
| **1** | 测试项目 CRUD + git 配置 + 代码源 init/sync + 图谱 query | 能看到真代码图谱 |
| 2 | 双轨数据源（内置 Excel/JSON + `source.fetch` 通道）+ 用例扫描 | 能导入数据并锚定 |
| 3 | PRD agent 摄取（analyst 工作流）+ 锚定 + 可靠性 | 三源齐 |
| 4 | 版本 release + diff | 增量测试能做 |
| 5 | 力导向图前端 + 可靠性仪表 | 可视化 |

## 十、阶段 1 数据模型（4 张新表）

**`mc_test_project`**（测试项目）
`id, code(TP-xxxx), name, description, status(active|archived), version, created_by, created_at, updated_at`

**`mc_test_project_git`**（git 配置，1-N）
`id, project_id(FK), name(仓库名如 backend), repo_url, ref_type(branch|tag|commit), ref_value, credential_ref(JSONB 凭据引用不存明文), status, created_at`

**`mc_test_project_source`**（源配置）
`id, project_id(FK), kind(prd|case|code), adapter(builtin|agent) ←A/B轨, adapter_type(excel|word|json|xmind|feishu|dingtalk|zentao|custom), name, config(JSONB), sync_policy(manual|scheduled|webhook), schedule(JSONB), last_synced_at, status, created_at`

**`mc_test_project_release`**（版本指针快照）
`id, project_id(FK), version_code(人工填 v1.2), git_tags(JSONB [{git_id,tag}]), prd_versions(JSONB), case_versions(JSONB), note, created_by, created_at`

**与 coding 项目零重合**，全新表；将来 coding 才作子集接入。

