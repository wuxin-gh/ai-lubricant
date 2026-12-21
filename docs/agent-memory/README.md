# 智能体：能力与记忆 · 统一方案（v2，2026-10-28）

> 本版采用会话/小队/项目三层组织作用域，替代 v1 的平台/智能体/项目/历史分层。
> 能力勾选（控制面）与记忆分层（数据面）合成一套设计。

---

## 0. 两条主轴

```
能力（控制面）= 预声明能用什么 → 提前框定，不靠运行时管理工具调用与沉淀
记忆（数据面）= L0 会话 / L1 小队 / L2 项目，按组织作用域，由当前任务决定
```

能力是开关，记忆是开关后面被照亮的那部分世界。不勾的能力，对应工具不注册、
对应 SOP 不物化、对应记忆内容不进视野——三面同步收敛。

---

## 1. 能力勾选方案

### 1.1 数据（很薄）

```python
# 代码常量：能力目录（平台预置，创建者只勾不造）
CAPABILITY_GROUPS = [
  ("执行",        ["code_run", "file_read", "file_write"]),
  ("设备与网页",   ["browser", "device"]),
  ("协作与自动化", ["subagent", "automation", "tasks"]),
  ("知识与记忆",   ["memory", "kb", "history_search", "skills", "mcp"]),  # 必选组
]
# 每项：{ id, title, description, tools[], services[], sops[], requires[], default_on }

CAPABILITY_PRESETS = {  # 平台预选（平台用=选最小）
  "问答":   ["dialogue"],            # dialogue 常开，其余全关
  "分析":   ["file_read", "code_run", "memory", "kb"],
  "自动化": ["code_run", "file_read", "file_write", "browser", "automation", "memory"],
  "研发":   ["code_run", "file_read", "file_write", "browser", "subagent",
             "memory", "kb", "skills", "mcp"],
}

# 存储：agents 表一列
agents.capabilities TEXT[]   -- NULL/空 = 全量（存量兼容）；新建必选
```

**能力目录（13 项 + 常开）**

| 组 | 能力 | 编译到 |
|---|---|---|
| 常开 | `dialogue` | `ask_user`、`update_working_checkpoint`（对话管道，不可关） |
| 执行 | `code_run` | `code_run` |
| 执行 | `file_read` | `file_read` |
| 执行 | `file_write` | `file_write`、`file_patch` |
| 设备网页 | `browser` | `web` + cdp-bridge + browser/web_setup SOP |
| 设备网页 | `device` | device-control MCP + SOP |
| 协作自动化 | `subagent` | `spawn_subagent` + subagent/supervisor SOP |
| 协作自动化 | `automation` | `capability_call(workflow.*)` + workflow/scheduled_task SOP |
| 协作自动化 | `tasks` | **新建** `capability_call(scheduler.*)` 分支 |
| 知识记忆 | `memory` | `start_long_term_update` + memory 系列 SOP |
| 知识记忆 | `kb` | 项目记忆检索（L2 常驻索引 + kb.search） |
| 知识记忆 | `history_search` | L0 归档按项目检索 |
| 知识记忆 | `skills` | skill_slash 聚合 |
| 知识记忆 | `mcp` | `capability_call(<service>.*)` + 能力索引 |

> `tasks` 能力依赖新建 scheduler dispatch 分支（当前 `agent/tools.py:1485` 只有 workflow+MCP，schema 却承诺了 `scheduler.create`——P6 假承诺）。v1 若不做就把描述里的 `scheduler.create` 例子删掉，不能留假承诺。

### 1.2 交互

- **创建向导**：第 1 步选预设（一键起底）→ 第 2 步分组卡片微调。
- **详情页「能力」tab**：四组卡片 + 开关；常开项置灰标「常驻」；行为开关（autonomous/guardian）独立「行为」区，不混进能力。
- **平台 agent / 场景**：同一目录同一套勾选；`scene.capabilities` 直接引用能力键（P9 归一）。
- **知识与记忆组必选**：`memory`/`kb` 默认开；关 `kb` 的 agent 无项目记忆检索，创建时明示后果。

### 1.3 编译（单一函数，三面同步产出）

```
compile_agent_world(capabilities) →
   ├─ tools        : _register_phase1 过滤 + spawn_subagent 条件注册
   ├─ prompt       : L0 平台基底 SOP（按能力）+ L2 项目索引段（按能力）+ 能力索引
   └─ sops         : sync 按能力过滤（agent/sop_service.py:250 当前全量同步——P3）
```

三个面必须由同一个函数产出。当前 P1（工具写死）/P3（SOP 全量）/P4（L0 写死工具清单）并存，
根因就是没有这个统一编译点。

---

## 2. 记忆三层（组织作用域）

**定义（采用用户 2026-10-28 拍板）**：

| 层 | 作用域 | 内容 | 当前载体 | 状态 |
|---|---|---|---|---|
| **L0 会话** | 当前一次任务 | 目标、进度、临时信息 | `agent_loop.py` checkpoint（goal/completed/state/next_steps/key_info）+ ClickHouse 归档 | ✅ 在用（in-process） |
| **L1 小队** | 某个小队 | 流程、分工、约定、经验 | `Squad.instructions`（单 TextField，灌 leader brief） | ⚠️ 只有指引文本，无结构化记忆 |
| **L2 项目** | 整个项目 | 背景、架构、跨小队决策、统一规范 | KB 项目域（`mc_kb_*`） | ❌ 待建（KB 已定案，缺 project_id） |

### 2.1 三层都由当前任务决定

```
当前 WorkTask
  ├─ project_id            → L2 = 该项目的记忆
  ├─ assignee_type=squad   → L1 = 该小队的记忆（assignee_type=agent/无 squad → 无 L1）
  └─ 本次 run              → L0 = 本次会话
```

agent 身份被吸收进小队。solo agent（不在小队）只有 L0+L2，无 L1——合理非对称。

### 2.2 平台基底（在三层之外）

22 个内置 SOP（`agent/sop/*.md`）是**通用方法论**（plan/review/reflect/browser/…），
不属于任何组织作用域，归「平台基底」：按能力过滤后，所有 agent 都有。当前 `sop_service.py:250`
无条件全量同步是 P3 噪音源，编译面修掉。

### 2.3 L0 会话归档（在 L0 之内）

ClickHouse `agent_conversations` 是 L0 的持久尾巴，不是独立一层。补 `project_id` 列后，
`history_search` 能力可按项目检索历史——这是 L0 的检索面，不是 L3。

### 2.4 能力对记忆的门控规则

| 内容性质 | 门控 |
|---|---|
| 工具/流程类（browser SOP、部署流程） | **按能力**：未勾能力 → 该类 SOP/记忆不进视野 |
| 组织事实类（小队分工、项目架构、跨小队决策） | **不按能力**：在作用域内全员可见 |

即：能力门控「能做什么」，组织作用域门控「该知道什么」——两个正交轴。

---

## 3. Skill 与 SOP：同一内容的两面

```
Skill 包（mc_agent_skills，zip：SKILL.md + experience/*.md）   ← 发行格式（市场可发、版本、digest）
        │ 物化器（唯一新增环节）
        ▼
AgentSop（mc_agent_sops，file_ref → Markdown 正文）            ← 运行形态（agent file_read / /slug 触发）
        │ 绑定（AgentSopBinding，按 scope）
        ▼
memory/sop/*.md / 节点编辑器工作区文件
```

- **不维护两份内容**：Skill 包是唯一源，SOP 行由物化器生成，禁手改派生行。
- **两个消费端共用一份**：节点编辑器（Claude Code 类）走 Skill 包原样；GenericAgent 走物化 SOP。
- **`AgentSop.scope_type` 重定义为组织作用域**：`global`（平台基底）/ `squad`（L1）/ `project`（L2）。原 `user` 个人作用域在会话/小队/项目分层下无位置，迁移到 squad 或 project 后废弃。
- **补 `AgentSopBinding` 路由**（P13）：资源页「安装到某 agent/小队」交互。

---

## 4. L2 项目记忆 = KB 项目域

### 4.1 归并

L2 项目记忆和 KB 不再两套。KB 项目域是 L2 的权威存储：`mc_kb_doc`（条目/wiki 页）+ `mc_kb_chunk`（检索投影）+ `status` 闸门 + 版本快照 + 溯源。一条环境事实 = 一个单段短文档；一段流程 = 带步骤文档；一页知识 = wiki 页。不另建「记忆条目表」。

> `mc_kb` 需补 `project_id`（spike 定版字段里没有），或定 1:1「一项目一 KB」。倾向前者：项目可有多个 KB（「项目记忆」+ 若干「领域文档」）。

### 4.2 准入：换一个没参与过本对话的 agent，在本项目干活，这条对它有用吗？

- 有用 → 入库
- 只对「我」有用 → 不进（agent 私有已无层；方法论升 L1 小队约定或平台基底）
- 只是「发生过」→ L0 归档，不进

第二刀（形态）：「世界是什么样」（事实）vs「该怎么做」（流程）——后者闸门更严。

### 4.3 四类内容 × 三标签

四类内容（class）：A 环境事实 / B 项目流程 / C 领域知识 / D 源料。
三标签正交：`provenance`（agent/human/import）× `class` × `exposure`（candidate→confirmed→stale）。
审核只动 exposure，不改 class。

### 4.4 曝光三级（降噪落地点）

| 级 | 内容 | 进哪 |
|---|---|---|
| 常驻 | confirmed+fresh 的 **A 类事实**标题/触发词（B/C/D 不常驻） | 项目索引段，共享预算截断 |
| 检索池 | 全部 confirmed | 勾 `kb` 能力才可查 |
| 不可见 | candidate | 仅作者 agent + 审核队列 |

### 4.5 A 类自动晋升

环境事实量大、每条一行、错了影响有限：agent 写→candidate（只自己可见）；同项目第二个 agent 独立复现同一事实→自动升 confirmed；人只在冲突和 B 类流程出场。阈值与衰减周期待定（倾向 2 次复现 / 90 天）。

### 4.6 拒收清单

会话流水 / 未验证猜测 / 密钥凭据 / 需求设计文档本体（那是 `ProjectIssue.requirement_document`，是工作产物，库里只收提炼出的 durable 结论 C 类 + 链接回去）。

---

## 5. L1 小队记忆（新建）

当前 `Squad.instructions` 是单 TextField。L1 需要承载：流程（小队 SOP）、分工（成员职责矩阵）、约定（code style/分支规范）、经验（小队踩坑）。

落法（复用 AgentSop 体系，不新建表）：
- `AgentSop.scope_type=squad`，`scope_id=squad_id` —— 小队 SOP
- `Squad.instructions` 保留（短指引，进 leader brief）
- 小队经验：小队成员 agent 蒸馏的 `start_long_term_update(scope=squad)` → 小队 candidate → 队长审
- 分工/约定：结构化字段或一篇「小队公约」wiki 页（L2 项目库里的 C 类，scope 标 squad 可见性）

L1 闸门：小队流程过队长审（会指挥队员）；小队经验自动晋升同 L2 规则。

---

## 6. 现状 vs 要建

| 件 | 现状 | 要做 |
|---|---|---|
| 能力目录 + 编译函数 | 无 | 新建 `agent/capabilities.py`（单一编译入口） |
| `agents.capabilities` 列 | 无 | `server/db.py` 加列 |
| 工具按能力过滤 | 写死 9+1 | 改 `_register_phase1` + `spawn_subagent` |
| L0 平台基底动态渲染 | 硬编码常量 + 写死工具清单 | `meta_memory.py` 改模板渲染 |
| 内置 SOP 按能力同步 | 全量同步 | 改 `sop_service.py:250` |
| Skill→SOP 物化器 | 无 | 新建 `user_platform/sop_materializer.py` |
| `AgentSop.scope_type` | global/user | 加 squad/project，弃 user |
| `AgentSopBinding` 路由 | helper 无路由 | 补路由（P13） |
| L1 小队记忆 | `Squad.instructions` 单文本 | scope=squad 的 SOP + 小队公约页 |
| L2 项目记忆 | KB 已定案无 project_id | `mc_kb.project_id` + 项目索引段渲染 |
| `start_long_term_update` scope 轴 | 只路由形态 | 加 scope=project/squad 分流 |
| L0 归档按项目检索 | 无 project_id | `agent_conversations.project_id` 列 |
| 详情页路由 | 前端调后端无（P21） | 补 `PATCH /agents/{id}/capabilities` 等 |
| scheduler dispatch | 假承诺（P6） | 补分支或删描述 |

---

## 7. 实施顺序

```
0 契约   能力目录 + compile_agent_world + agents.capabilities 列
         ↓（钩子，所有过滤靠它）
1 闸门   工具按能力过滤；spawn_subagent 条件注册
2 L0    平台基底动态渲染；内置 SOP 按能力同步
3 物化   Skill→SOP；scope_type 加 squad/project；补绑定路由
4 L2    mc_kb.project_id；项目索引段；start_long_term_update 加 scope 轴
5 L1    小队 SOP + 小队公约；小队经验闸门
6 归档   agent_conversations.project_id；history_search 能力
7 UI    能力勾选页（替「一级工具」展示）；项目记忆 tab；小队记忆 tab；补 P21 路由
```

0→1→2 必须先行（钩子）。3 与 4 可并行。v1 建议做到 5+7 的最小面；
`scheduler.*`/`tasks` 能力要么 v1 补分支要么删描述，不留假承诺。

---

## 8. 已定 / 未决

**已定（不再问）**：
- L0/L1/L2 = 会话/小队/项目，由当前任务决定；agent 无私有层。
- 平台基底（内置 SOP）在三层之外，按能力过滤。
- KB 项目域 = L2 权威存储。
- Skill=发行格式，SOP=运行形态，物化器连接。
- 编辑器消费 v1 走物化文件，kb MCP 后置。
- L2 流程过人审，A 类事实自动晋升。
- agent 恒绑项目，L2 恒在。

**未决（需拍）**：
1. A 类自动晋升阈值：2 次复现？（倾向 2）
2. 衰减周期：90 天？（倾向 90，掉出索引不丢数据）
3. 通用方法类 SOP（plan/review/reflect…）归平台基底默认开，还是单独勾选？（倾向默认开）
4. `mc_kb` 与项目关系：一项目一 KB，还是一项目多 KB？（倾向多 KB）
