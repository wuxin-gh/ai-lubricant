# 交付小队矩阵 —— 怎么用

> 这套东西是按 [multica-best-practices](https://github.com/it235/multica-best-practices)
> 的方法论改写成的**我们平台版本**：分层、写法、门禁精神都沿用它的；
> 平台接入、产物落点、自动化链路全部换成我们系统里已经跑通的东西。

---

## 它在我们平台对应什么

| multica 概念 | 我们平台 | 本目录文件 |
| --- | --- | --- |
| Squad Instructions | `mc_squad.instructions`（队长会话的系统提示词） | `squads/*.md` |
| Agent Instructions | `agents.instructions` | `agents/*.md` |
| Skill（内容/评审层） | 技能库 `mc_skills` + 能力面板绑定 | `skills/**/SKILL.md` |
| Skill（平台层） | **不需要**——wiki/接口/测试平台是平台内建服务，agent 直接调方法 | 无 |
| Skill（编排层） | 用 MCP 方法落地并回传 id | 融进各 SKILL 的 Platform/Handoff 段 |
| Issue | `mc_work_task` | `project/issue-template.md` |
| Project Instructions | 项目指令 | `project/project-instructions.md` |
| CI / 人工审批 | `wait_review` 节点 + 任务状态 | 各 squad 的门禁段 |

**关键点**：multica 用 5 个 `platform-*` 占位壳接 Confluence/Jira/Jenkins/Figma/Apifox；
我们平台的 wiki、接口域、测试平台是内建服务，所以这一层整体删掉了——这是最大的差异，
不是遗漏。

---

## 目录

```
delivery-squads/
├── README.md                      ← 本文件
├── squads/                        5 份队长指令（贴进 mc_squad.instructions；实现队前后端各用一份同构）
│   ├── requirement-squad.md       需求队
│   ├── design-squad.md            设计队
│   ├── ui-squad.md                UI队（设计稿落 Figma）
│   ├── mobile-squad.md            移动队（Android/iOS 双端并行）
│   ├── exploration-squad.md       探索队（独立小队：需求考古+三端探索，不进流水线）
│   ├── implementation-squad.md    实现队（前端/后端各建一支，本文件写明"本队负责哪一侧"）
│   ├── testing-squad.md           测试队
│   └── release-squad.md           发布队
├── agents/                        成员智能体提示词（贴进 agents.instructions）
│   ├── squad-leader.md            队长通用提示词（5 个队长智能体共用）
│   ├── requirement-analyst.md / code-archaeologist.md
│   ├── product-reviewer.md / feasibility-reviewer.md / testability-reviewer.md
│   ├── api-contract-designer.md
│   ├── architect.md / tech-reviewer.md / ui-designer.md / ui-reviewer.md
│   ├── android-developer.md / ios-developer.md / mobile-reviewer.md
│   ├── frontend-developer.md / backend-developer.md / code-reviewer.md
│   ├── test-analyst.md / case-designer.md / automation-coder.md
│   ├── executor.md / explorer-web.md / explorer-android.md / explorer-ios.md /
│   │                              defect-triager.md / test-reviewer.md
│   └── release-operator.md / env-verifier.md
├── skills/                        方法论技能（导入技能库后绑到对应智能体）
│   ├── requirement/               requirement-structuring, api-contract-authoring, product-review-checklist,
│   │                              feasibility-review-checklist, testability-review-checklist,
│   │                              code-requirement-reconciliation
│   ├── design/                    tech-design-authoring, design-review-checklist,
│   │                              ui-design-authoring, ui-review-checklist
│   ├── impl/                      implementation-discipline, unit-test-evidence, code-review-checklist
│   ├── test/                      testpoint-derivation, pytest-script-authoring, wave-execution-ops,
│   │                              bug-triage-playbook, coverage-review-checklist,
│   │                              exploratory-web-session, exploratory-android-session,
│   │                              exploratory-ios-session
│   │                              （scenario-authoring 已废弃：DSL 退役，改用 pytest-script-authoring）
│   ├── release/                   release-readiness
│   ├── platform/                  lark-cli（飞书官方 CLI：读/建文档、画板、思维导图）
│   └── shared/                    gate-evidence-pack, verification-gate, question-handling
└── project/
    ├── project-instructions.md    项目指令模板（填一次，全队共用）
    └── issue-template.md          任务模板
```

---

## 怎么配（按顺序）

### 第 1 步：配「项目提示词」（平台已支持，不用改仓库）
我们平台已有完整机制，等价于 multica 的「项目背景」：

1. 管理端或编辑器弹框里建一条提示词（内容照 `project/project-instructions.md`
   模板填：单测命令、分支约定、测试环境怎么起、地址怎么暴露、迁移工具）。
2. 项目详情 → 编辑器设置 → 选这条提示词（`prompt_id` 绑定）。
3. 平台自动把内容写进工作目录的 `CLAUDE.md` / `AGENTS.md`（按编辑器 provider，
   managed block 合并不覆盖手写内容），智能体在仓库里跑时 CLI 自动读。

改提示词条目 = 改一次、所有绑它的智能体生效，不需要提交任何代码。

### 第 2 步：建技能
把 `skills/**/SKILL.md` 逐个导进技能库（支持 markdown 导入），激活版本。
共 26 个，名字就是 `name:` 行。

### 第 3 步：建智能体
每个小队成员建一个智能体，Instructions 贴 `agents/` 下对应文件正文。
每个智能体还要：
- 绑 runtime（节点）；
- 代码类（frontend/backend developer）绑项目仓库环境；其余可不绑；
- 在能力面板绑定它的技能（对照下面"智能体 ↔ 技能"表）；
- 在 MCP 授权里开它的工具（对照下面"工具授权"表）。

### 第 4 步：建小队
每队建一个 `mc_squad`：
- `name`：需求队 / 设计队 / UI队 / 移动队 / 前端队 / 后端队 / 测试队 / 发布队 /
  **探索队**（独立小队，人类直接派活）
- `instructions`：贴 `squads/` 下对应文件正文（**这是覆盖语义，写全，不要指望
  队长智能体的人设兜底**）
- `leader_agent_id`：队长智能体（它本身也用 `agents/squad-leader.md`）
- `members`：本队成员智能体
- 队长本人必须在 members 里（服务端硬校验）

> 实现队建两支：前端队、后端队，其余成员相同；各自的队长提示词把
> "your squad name tells you which side" 落到实际那一侧。

### 第 5 步：建任务
用 `project/issue-template.md` 建任务，`assignee_type=squad`，
`assignee_id=需求队`，`status=todo`。派发后需求队长被唤醒，按自己的指令
读任务、查队列表、拆子任务给本队成员 → 需求确认交人工 → 人确认 → 派给设计/实现/测试队。

---

## 智能体 ↔ 技能绑定表

| 智能体 | 绑定技能 |
| --- | --- |
| 9 个队长（含 UI/移动/探索队） | `gate-evidence-pack`, `verification-gate`, `question-handling`（读文档角色另挂 `lark-cli`） |
| 全部成员（含 UI 队） | `question-handling` |
| requirement-analyst | `requirement-structuring` |
| product-reviewer | `product-review-checklist` |
| feasibility-reviewer | `feasibility-review-checklist` |
| testability-reviewer | `testability-review-checklist` |
| api-contract-designer | `api-contract-authoring` |
| 需求/设计/评审角色（按需） | `lark-cli`（飞书官方 CLI `@larksuite/cli` v1.0.100，内置 skill 体系现读现用：`lark-cli skills read lark-doc`；文档读写/画板走 CLI，OAuth 用户授权在人工侧完成，非平台凭据） |
| code-archaeologist | `code-requirement-reconciliation` |
| api-contract-designer※ | `api-contract-authoring` |
| product-reviewer | `product-review-checklist` |
| architect | `tech-design-authoring` |
| tech-reviewer | `design-review-checklist` |
| ui-designer | `ui-design-authoring` |
| ui-reviewer | `ui-review-checklist` |
| frontend/backend developer | `implementation-discipline`, `unit-test-evidence` |
| code-reviewer | `code-review-checklist` |
| test-analyst | `testpoint-derivation` |
| case-designer | `testpoint-derivation`（复核） |
| automation-coder | `pytest-script-authoring` |
| executor | `wave-execution-ops` |
| defect-triager | `bug-triage-playbook` |
| test-reviewer | `coverage-review-checklist` |
| explorer-web | `exploratory-web-session`, `bug-triage-playbook` |
| explorer-android | `exploratory-android-session`, `bug-triage-playbook` |
| explorer-ios | `exploratory-ios-session`, `bug-triage-playbook` |
| mobile-leader | `gate-evidence-pack`, `verification-gate`, `question-handling` |
| exploration-leader | `gate-evidence-pack`, `question-handling` |
| android-developer / ios-developer | `implementation-discipline`, `unit-test-evidence` |
| mobile-reviewer | `code-review-checklist` |
| release-operator | `release-readiness` |
| env-verifier | `verification-gate` |

需求评审 = **三人评审组**（产品视角 / 技术可行性视角 / 可测性视角）独立评审、
队长汇合——需求是生态最重要的一环，单人评审不够。`api-contract-designer`
也是需求队正式成员（不再是 analyst 兼）。

---

## 工具授权表（mcp_grants）

只列我们现有白名单里确认可用的方法（`mcp_runtime/builtin_plugins/*.py`）。
`service` 行给服务，`tool` / `tool_kind` 行给写/执行权。

| 智能体 | 服务 | 写/执行权限 |
| --- | --- | --- |
| **全部智能体（含队长）** | `collab` | collab.comment.add（汇报/派活主通道） |

| 全部队长（含 UI 队 / 移动队 / 探索队） | `worktask`, `squad`, `kb` | worktask 全写；squad 只读 |
| requirement-analyst / 需求队长 | `kb` | kb.doc.create/update（发布=人过门禁时操作） |
| api-contract-designer | `testing` | api.create/update |
| architect / tech-reviewer / ui-designer / ui-reviewer | `kb`（+ `testing` 只读 api） | kb.doc.create/update；Figma 走 `figma-mcp-express`（MCP 本地 server + Figma Desktop 插件，免费无官方配额；文件由操作员打开，凭据不进 agent） |
| frontend/backend developer | `worktask` 只读 | 代码能力来自环境，不靠 MCP |
| code-archaeologist | `kb`（写草稿）、`worktask` 只读 | 读码走环境 file_read/code_run；只写 wiki 草稿与评论 |
| explorer | `defect`（写）、`testing`（提案+触发）、`cdp-bridge`/`device-control` | 真实点击走浏览器/设备实例授权（param grant） |
| code-reviewer / mobile-reviewer | `worktask` 只读 | mobile-reviewer 按平台分别评审 |
| 测试队全员 | `testing`, `worktask` 只读 | 见下 |
| ├ test-analyst | testing | case.generate, testpoint.get/list, question.raise, requirement.get |
| ├ case-designer | testing | case.generate, proposal.list |
| ├ automation-coder | testing | pytest.save, pytest.validate, pytest.collect, run.execute_pytest, pytest.verify |
| ├ executor | testing | run.execute_waves, run.get/list/scenarios/steps |
| ├ defect-triager | `defect` | bug.triage, bug.root_cause, bug.update/transition, bug.available_actions/history |
| └ test-reviewer | testing | coverage.summary/report, bug.list |
| release-operator / env-verifier | `worktask` 只读 | 发布动作走节点/环境能力 |

**三个门禁方法不授给任何 agent，只给人**：`testpoint.confirm`、`case.verdict`、
`case.import`。这是"AI 不裁判"落到授权层的硬约束。

**白名单已落代码（2026-11-05）**：`testing_plugin.py` 补 13 个交付小队动词
（case.generate/enumerate、scenario.generate、testpoint.get/list、proposal.list、
question.raise/list、coverage.summary/report、run.execute_waves、requirement.get/list，
现 62 个）；`defect_plugin.py` 补 bug.triage/root_cause/available_actions/history；
**新增第八个内置域 `collab`**（`collab_plugin.py` + `user_platform/collab_methods.py`：
collab.comment.add/list，评论正文里的 `@agent:<id>` 会触发对应智能体）。

---

## 与原仓库的对照：改了什么、没改什么

| 项 | multica | 本方案 |
| --- | --- | --- |
| 角色拆分 | 1 支大队 15 角色 | 6 支岗位队 |
| 队长路由 | @mention + Roster 注入 | @mention（`collab.comment.add`）+ `squad.list` 查队 + Roster 唤醒时实时注入 |
| 产物落点 | Confluence/Jira/Apifox/Jenkins/Figma | wiki/接口域/测试平台/节点 |
| 平台凭据 | `platform-*/.env` | 环境配置（不落提示词） |
| 自动化 | Playwright/Apifox CLI | 测试平台生成链 + 波次执行 |
| 覆盖率 | 手写覆盖率文档 | 覆盖矩阵（派生） |
| 缺陷 | 评论里提 | 缺陷域状态机 |
| 门禁 | 提示词自律 | `wait_review` 停车 + 授权硬拦 |
| 事实源 | PRD md + Issue | 需求页 + 任务树 |
| 编号 | G-/FR-/BR-/AC-/OP-/RISK- | 沿用（这套编号本身是好的） |
| 提示词语言 | 中文 | **英文**（按我们平台纪律） |

---

## 落地顺序建议

1. 先只建 **需求队 + 实现队**，跑一条真需求，验证"派给队→队长醒→拆子任务→
   成员产出→队长判门→转下一队"整条链。
2. 链路通了再补 **测试队**（白名单已补齐，直接用）。
3. 最后补 **设计队 + 发布队**。
4. 跑 3 条真需求后按实际卡点裁队——哪两队总是互相等，就合并。

## 流程属性（当前环节）

**UI 轨（2026-11-16 更新）**：UI 队（UI 设计师 + UI 评审员）与技术设计**并行**——
设计稿落 **Figma**（agent 经 `figma-mcp-express` 自己建帧/状态矩阵/设计系统
tokens——前置：操作员在 Figma Desktop 打开目标文件并运行 express 插件；免费、
无官方配额），wiki 设计页只存帧链接与状态矩阵；评审过 **UI 设计评审**后前端队
从设计页的 Figma 链接实现。
`phase` 枚举里 UI 轨不单列——它与技术设计共享「技术设计/设计评审」段落，UI 评审
结果并进设计评审的汇合条件。

「整条需求走到哪了」不靠任务状态推断，靠**项目自定义属性**：

| 层 | 存哪 | 谁维护 |
| --- | --- | --- |
| 属性定义 | 项目 → 设置 → 自定义属性（`custom_attrs`） | 人配置，一次定义全项目共用 |
| 属性取值 | 任务 `attrs`（建任务时选、详情页可改） | 人 + 队长 |
| 展示 | 看板卡 / 我的任务徽标 / 任务详情属性栏 | 自动 |
| 智能体感知 | 队长用 worktask 工具读任务时取 `attrs`（唤醒消息不再带属性快照） | 队长主动读 |

**两个专职探索角色（2026-11-07 增补）**：
- **code-archaeologist**（需求队）：扫代码补齐需求——假设/保证/依赖三问 + 每条论断带 `file:line` 引用校验 + REQ→AC 可追溯编号；产物是需求页草稿与 OP-，不直接改正式 AC。
- **explorer-web / explorer-android / explorer-ios**（独立智能体，按端拆分）：完整探索测试——charter（按风险排序）× persona × 现场带标签笔记 × debrief；web 走 cdp-bridge，Android 走 device-control（返回手势/OEM 杀后台/运行时权限/通知/深链），iOS 走 device-control+WDA（侧滑返回/场景恢复/权限/Universal Links/VoiceOver）；跨端差异由各端报告对照，缺陷走 bug.create、可回归流程走用例提案进人门。

示例已配在目标项目上（属性）：**当前环节**（需求分析 → 需求确认 → 技术设计 →
设计评审 → 接口契约/测试用例 → 前端/移动/后端实现 → 环境部署 → 环境就绪 →
自动化执行 → 测试评审 → 已完成）、**涉及端**、**部署分支**。具体值以项目
自定义属性配置为准。

推进纪律（写进各队指引与 `gate-evidence-pack`）：**智能体不背全局流程表**——
每支小队的指引只写「自己负责哪几个环节值、每个环节做什么、不能做什么、怎么交付
推进」；队长根据任务当前的环节值判断自己该做什么，不该做的环节交接给对应小队。
环节值只在自己交付点推进、且只动根任务；驳回不动；成员对环节只读，与派给它的活
不一致时汇报而不是自作主张。

## 疑问怎么处理（三层）

1. **先自查**：任务树、需求页、接口目录、知识库、记忆里能查到的，不去问人。
2. **口径类疑问 → 集中到交付点**：需求/设计的疑问进需求页的 **OP- 清单**；测试的疑问走
   `question.raise`（带 `blocking_refs`，未解决硬阻塞下游）。到需求确认/设计评审/
   用例确认一次性拍板。
3. **缺输入干不下去 → 任务转 `blocked`**：评论点名缺什么、谁提供；图停车等人，人补完状态图自动续跑。

> `ask_user` 工具在现役服务里**是注册的**（编辑器/聊天会话正常用）。但后台任务会话
> 没人盯着、问题卡在任务页也看不到，所以流程里的疑问不能靠"会话内提问"——任务会话里
> `ask_user` 会被**自动转成一条任务评论**（问题+选项），一律走任务等回复。

## 流程链路：parent 与 last

- `parent_task_id` = **谁派的活**（队长建子任务驱动成员）。
- `last_task_id` = **上一棒是谁**（跨队交接时指向上游任务）。不传时默认接在父任务后，
  所以整条链会自动串起来。
- 硬规则：流程内**禁止建顶层任务**；任何一步都带 `parent_task_id`，跨队交接带
  `last_task_id`。整棵树 + 链就是这张流程图的数据源。

## 已知前置（不解决就跑不起来）

- ~~队长唤醒路径断~~ **已修复（2026-11-05）**：`assign_to_squad` 与 @mention 派发
  都改为走正常任务派发（`user_platform/agent_dispatch.py`）——智能体用自己的环境/
  网关 Key/模型跑，不再手搓会话 HTTP；同时修了 `dispatch_existing` 按用户最近环境
  猜的 bug（现在用被指派智能体自己的环境 + instructions + main_api_key）。
- 队长简报（Squad Operating Protocol + 成员能力 Roster + squad.instructions）
  由平台在唤醒时实时拼装注入 system_prompt，成员能力**不落库、每次现读**；
  名册里队长单列一行、成员行带 `mention: @agent:<id>` 字面示例。
- **唤醒消息收敛（2026-11-13）**：队长唤醒与 @mention 派发消息对齐 multica
  口径——只给任务 id +「先用 worktask 工具读任务（标题/描述/评论/自定义属性）」
  一句，不再拼 Brief 段、属性快照段；`assign` 接口的 `task_brief` 字段已删。
  协议第 8 条删掉硬编码环节枚举，改为通用表述；新增第 9 条客队边界（被 @ 进
  非本队任务时禁止改该任务状态）。新增能力面方法 `squad.activity`（队长每轮
  评估记录，落系统动态 `[squad-activity] outcome=… reason=…`）。
- 子任务收口会自动唤醒承接父任务的小队队长（再评估/派下一步）；成员 @mention
  队长同样触发。
- `squad.assign_member` 保留但已非派活主路径（主路径 = 评论 @mention，其次
  `worktask.create` 建子任务）。
- **任务本体对齐 multica（2026-11-13）**：任务补 `acceptance_criteria`（验收
  标准数组，≤50 条/单项 ≤2000 字，create 校验、update 增量语义）与 `due_date`
  （截止日期，ISO 传入、空串清空）；编号改项目内自增 `TASK-001`（无项目任务
  回退旧 WT- 口径）；前端新建/编辑弹框、详情页均已接通。
- **派发去重（2026-11-13）**：同任务同智能体已有在途会话（pending/processing
  且未过 3h 僵死窗口）时不再重复入队——连续 @ 提及/重复唤醒不并跑，命中返回
  `action=deduped` 指向既有会话（`agent_dispatch._find_active_issue_session`）。
- **系统工作流页面化（2026-11-13）**：「系统：任务生命周期」def 进入工作流页
  列表（带「系统」徽章、不可删除、不可手动 run，批量操作剔除）；普通用户只读，
  管理员可改（PATCH 后打 `customized` 标记，启动注入不再用代码内置定义覆盖）。

## 本轮已落地的代码改动（2026-11-04）

- `mc_work_task` 新增 `last_task_id` 列 + 索引（`models_work_task.py`），启动时幂等补列
  （`ensure_work_task_columns`）；`create/list/get` 与 `worktask.create/list` 全部支持。
  拆子任务不传时自动接在父任务后。
- 小队不强制成员：队长在无人可派且不归别的队时，把子任务指派给任务 owner（人），
  由 owner 在任务列表/收件箱接手。
- 流转图（甲）：`GET /api/v1/users/work-tasks/{id}/flow` 沿 parent + last 取整个连通
  分量（从中段打开也含前后全部节点）；前端 `/tasks/:taskId/flow` 页用 @xyflow 渲染，
  节点点击跳对应任务，详情页标题栏有「流转图」入口。