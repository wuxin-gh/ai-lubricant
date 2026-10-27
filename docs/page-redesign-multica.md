# 页面重新编排设计：对齐 Multica（page-redesign-multica.md）

> 目标：把现有 user-frontend 的页面结构，按我们调研过的 Multica 交互形态重新编排。
> **只出方案 + 实施计划，不含代码改动。** 现有功能域只重排、不删除。
> 调研时间：2026-10-27（官网 multica.ai + github.com/multica-ai/multica）。

---

## 0. Multica 交互形态要点（对照基准）

| 维度 | Multica 的做法 |
|---|---|
| 任务（Issue）视图 | **五视图**：list / board / table / gantt / swimlane；同一批数据，Display 菜单切换；可保存视图（visibility 三级：仅自己/工作区可见/…） |
| 打开任务 | **Side preview**：右侧滑出面板，页头工具条仍可用；`J/K` 上下条、`H/L` 切列、`Esc` 关；`Shift+Click` 反向（全页↔侧栏） |
| Issue 详情布局 | 主体=标题+描述+活动流（讨论与执行历史同条时间线）；**右侧 sidebar** = Execution log（active run 钉顶 + 最近 3 条 + Open timeline；行内 View transcript / Stop / Retry）+ **Deliverables**（评论文件，重传=新版本 v2/v3）+ Relations（父子/重复/项目） |
| 实时感知 | Issue 头部 **live chip**「Engineer is working」，悬停=当前 active runs；执行日志走实时连接，不刷新 |
| 创建任务 | **Create with agent**：一句人话 + 选 Created by（agent/squad），agent 后台转成结构化 issue（忠实转述，不加验收标准）；手动/智能两态可切换且内容互带 |
| 状态 | **四类七态**：unstarted(backlog/todo) / started(in_progress,in_review,blocked) / done / closed(cancelled)；自定义状态归入四类、不自动继承内置行为；内置锁死 |
| 指派 | assignee = member（不产生 run）/ agent（产生 run，backlog 除外）/ squad（leader 路由） |
| 子任务 | 父子状态互不影响；子任务带 **stage** 分批，最早未完成批全到终态 → 父任务收通知，父 assignee 是 agent 则**唤醒**决定下一批 |
| Agent | 三步向导：选 runtime → 配置（name/description/instructions/skills/model/Access + **Let AI write it**）→ 完成页（直达派活/mention/进 squad） |
| Workflow | **项目级状态交接链**（不是节点图）：列=状态序列，每列配 hand to agent/member + when-done-move-to + if-rejected-send-back；拖卡=换列=交接 |
| Inbox | 成员通知中心：订阅活动/@mention/指派；agent 不用 inbox |
| Squad | agent+成员分组，leader 路由 |

---

## 1. 现有页面盘点

### 1.1 顶层信息架构（现状 → 本次废除）

`src/config/modes.ts` = 十模式壳（llm/devices/networking/coding/agent/workflow/testing/kb/resources/ops），`src/App.tsx` 一张路由表挂在 `ConsoleAppShell`（侧栏 UserSidebar + 模式面包屑）下。旧路径 `/console/*`、`/manager/*` 全量 `<Navigate>` 兼容。

侧栏组织：`ModeSwitcher`（模式切换）→ `ConsoleNav`（模式内导航项）→ 模式专属动态树（coding=`CodingProjectNav`+`ProjectTaskNav`，agent=`AgentTaskNav`，workflow=`WorkflowNav`，kb=`KbDocsNav`，testing=项目/版本切换器）。

> **本节描述的"模式"结构是本次要废除的对象**（见 §2.1）：ModeSwitcher / modes.ts / ConsoleNav 的模式驱动导航 / 面包屑第一段=模式名，全部换成固定分区的二级菜单。

### 1.2 与 Multica 对应的现有资产（先认清已有物）

| Multica 对象 | 我们现有 | 位置 | 状态 |
|---|---|---|---|
| Issue（任务层） | **`mc_work_task`**（四类七态+父子+stage+assignee 三态，逐条对齐 Multica 裁决） | `user_platform/models_work_task.py`、`routes_work_task.py`、`service_work_task.py`；前端 `api/workTaskClient.ts`、`pages/console/user/work-task/work-task-list-page.tsx` | **已建骨架，未挂路由** |
| ProjectIssue（旧需求/bug） | `mc_project_issues`（自己的 unassigned/designing/…/closed 流程） | `models_project.py:45`；前端 `/coding/project/:id/issues` + `components/console/project/issue-*.tsx` | 已上线，与任务层**并存不同物** |
| Run（执行记录=会话） | `mc_tasks`（status/workspace_state/runtime_stage/delivery_status 四状态机）+ `mc_task_events` + ClickHouse task_messages | `user_platform/models_task.py`；前端 `/coding/task/:taskId`（`task-detail.tsx` 874 行，含 transcript/终端/文件树/子代理） | 已上线且成熟 |
| Runtime（节点） | `nodes` + node_server + 节点 runner（claude/codex/dsh/…） | `/devices/nodes`、`pages/manager/platform/nodes/` | 已上线 |
| Skill | SOP（`agent/sop_service.py`、`memory/sop/*.md`）+ 节点 skill（`ENV_RESOURCE_SKILL`） | 资源 `?tab=skills` | 已上线 |
| Agent | `agents` 表 + `agent-manager.tsx`（左列表右配置工作区，弹框/整页双形态） | `/agent-mode/manage`、`agent-manager-dialog.tsx` | 已上线，配置=写死开关 |
| Workflow | JSON 节点图工作流（`workflow/defs.py` + flow-editor） | `/workflow`、`agent-workflows-page.tsx` | 已上线，与状态交接链是两种东西 |
| Inbox | 用户通知中心（三 tab：列表/渠道/订阅；未读计数） | `/ops/notifications`、`pages/console/notifications.tsx` | 已上线，菜单已下线仅头像入口 |
| Squad | `routes_squad.py`（骨架）+ `pages/console/user/squad/{squads-page,squad-detail-page}.tsx`（占位 UI） | 同上 | **已建骨架，未挂路由** |

### 1.3 盘点表（保留 / 合并 / 改造 / 废弃 / 新建）

图例：**保**＝原样保留；**改**＝保留功能但重做交互/布局；**并**＝并入别的页面；**废**＝建议下线（留重定向）；**新**＝新建。

| 现有页面/路由 | 处置 | 去向与理由 |
|---|---|---|
| `/home` 首页（快捷导航） | **并/废** | 取消独立首页：「我相关」区直接进 `/my/tasks`（首页的快捷导航不再需要，四条内容是重复信息）；`/home` 重定向到 `/my/tasks` |
| `/llm/*` 供应商模式（chat/dashboard/channels/models/routing/keys/request-logs/security） | **并** | 不再独立成"模式"：`/llm/chat` 试跑对话并入「聊天」区（作会话的一种来源）；`dashboard` → `/stats?tab=usage`；`channels/models/routing/keys/security/request-logs` → `/settings?group=platform` |
| `/llm/chat` 试跑对话 | **并** | 并入「我相关 → 聊天」，作为会话的来源之一（provider 试跑） |
| `/devices/*`（浏览器/邮箱/Android/iOS/nodes） | **改** | 设备控制缩成「AI 团队 → 设备」二级菜单（`/devices`）；执行节点拆出为「AI 团队 → 运行时」`/runtimes`。节点详情里**新增**「该节点上的 agents/runs」tab（见 §3.4） |
| `/networking/*` | **并** | 基础设施，收进「设置 → 网络与代理」（`/settings?group=network`） |
| `/coding`（模式入口分流）+ `coding-projects.tsx`（项目选择/管理） | **改** | 项目改为工作区上下文容器（绑仓库/文档为上下文），入口挂「版本 → 版本需求」与顶部项目切换器；分发/管理页保留并入版本视角 |
| `/coding/projects/manage` | **并** | 并入项目页头部「管理」弹框，少一个独立路由 |
| `/coding/project/:id/{description,info,environments,notes,tunnels,build}` | **并** | 收进「版本 → 版本需求」下的项目关联区（Project resources，仓库/目录/环境上下文）；穿透 → `/settings?group=network` |
| `/coding/project/:id/issues`（需求/bug，mc_project_issues） | **并（分期）** | 「版本 → 版本需求」的主体。P1 与任务中心合流：mc_project_issues 与 mc_work_task 两套状态机并行是最大混乱源。方案：ProjectIssue 数据**映射迁移**到 work_task（requirement→unstarted/todo、developing→in_progress、*_pending_confirmation→in_review、completed/fixed→done、closed→closed），保留 `source=project_issue` 溯源；`issues-tab` 页面保留一个版本做只读跳转 |
| `/coding/project/:id/tasks`（会话列表） | **改** | 改为**该项目下任务（work_task）列表**；会话(Run)退到任务详情的执行日志里。现状「tasks」直接列 mc_tasks=把 Run 当任务，与 Multica 分层冲突 |
| `/coding/task/:taskId`（task-detail.tsx，会话执行页） | **改（会话详情统一页）** | 与 Agent 会话合并为 `/chats/:sessionId`：能力（transcript 流/终端/文件树/模型映射/子代理/停止重试）全部保留；页头加「所属任务」链接。`task-status.ts` 的四态合成展示逻辑保留（它本来就是 Run 层状态） |
| `/coding/editor/:editorId[/session/:sessionId]`（编辑器/会话） | **并** | 编辑器视角（按 CLI 聚合）并入「聊天/会话」区，作为会话列表的过滤维度 |
| `/agent-mode/chat`、`/agent-mode/conversations` | **并** | 与编程会话合并成「我相关 → 聊天」`/chats`（两者都是 Run，差别只在 provider）；会话列表统一 |
| `/agent-mode/manage`（Agent 管理，左列表右配置） | **改** | 升为「AI 团队 → 智能体」`/agents`；改三步创建向导（§3.4）；管理列表页保留 |
| `/workflow`（JSON 节点图） | **改** | 收进「工作 → 自动化」`/automations/flows`（图工作流 = 自动化的一种，也是定时任务的画布形态）；**新增**「任务流（状态交接链）」= Multica workflow（§3.3），挂项目/版本需求配置 |
| `/resources?tab={mcp,skills,plugins,prompts,market}` | **改** | 缩为「AI 团队 → 资源」`/resources` 二级菜单（MCP/Skill/插件/项目提示词/市场），skill/mcp/plugin = Agent 能力来源，保留 |
| `/testing/*`（测试模式 20+ 页） | **并** | 收进「工作 → 版本 → 版本需求」内：测试资产/用例/场景/执行/缺陷/报告 作为版本需求下的关联视图；测试域模型不并表，视图归一。过渡期旧 `/testing/*` 路径重定向到 `/versions/:id/...` |
| `/kb`、`/kb/manage`、`/kb/docs` | **并** | 收进「工作 → 版本 → 版本需求」内的知识库入口；Wiki 页保留；文档页加**草稿/发布两态**（发布=审批动作、知识库只吃已发布）；任务详情 Deliverables 区可「存为 wiki 页」 |
| `/ops/notifications`（通知中心） | **改** | 升为「我相关 → 收件箱」`/inbox`（§3.5）：未读徽标进侧栏+顶栏，条目类型 = 订阅活动/@mention/指派/子任务完成唤醒/审批请求；深链直达任务 |
| `/ops/{projects,conversations,overview,members,logs, browser-proxy}` | **改** | 项目统计 → `/stats?tab=project`；消费统计（原 /llm/dashboard）→ `/stats?tab=usage`；对话记录/系统日志/成员/浏览器代理 → `/settings?group=ops|network` |
| `manager/platform/*`（渠道/密钥/路由/日志/节点/市场/隧道…） | **并** | 平台后台，收进「设置 → 平台配置」（`/settings?group=platform`）；隧道/DDNS → 网络与代理组 |
| 文件管理/终端/笔记（`file-manager.tsx`、`terminal.tsx`、`notes-panel`） | **保** | 会话工具面板（并入 `/chats` 详情） |
| （无）我的任务 | **新** | `/my/tasks`（任务中心的个人预设视图） |
| （无）任务中心 | **新** | `/tasks`，见 §3.1 |
| （无）版本 / 版本需求 | **新（聚合页）** | `/versions`、`/versions/:id`——聚合测试/知识库/编程三类资产 |
| （无）收件箱 | **改** | `/inbox`（升级现通知中心） |
| （无）统计 | **新（聚合页）** | `/stats`（项目统计 + 消费统计两 tab） |
| （无）Side preview 机制 | **新** | 全局 shell 层右侧面板槽位 |
| （无）live chip / active runs 指示 | **新** | 任务详情 + 列表卡片 + 我的任务三处 |
| （无）Squad 页面挂载 | **新（骨架已有）** | `/squads` |
| （无）Create with agent | **新** | 任务创建弹框第二态 |

---

## 2. 信息架构：取消"模式"，改二级菜单

### 2.1 三条结构原则

- **彻底去掉"模式（mode）"概念**。`config/modes.ts` 的 ModeSwitcher（顶层模式切换器）、`resolveModeFromPath`、`ConsoleNav` 按模式出导航项的整套机制**废弃**；`app-shell.tsx` 的面包屑「第一段=模式名」逻辑随之改。侧栏换成**固定分区的二级菜单**（分区标题 → 一级项 → 二级项），形态对齐 Multica workspace 左栏。
- **agent 与编程合并**。`/agent-mode/chat`（Agent 会话）与 `/coding/task/:taskId`（编程会话）合成**一个「聊天」区**——两者都是 Run 的载体，差别只在编辑器 provider。会话列表统一、详情面板统一（transcript / 终端 / 文件树 / 模型映射 / 子代理 / 停止重试共用一套）。
- **任务与会话分层不混**。任务（Issue，`/tasks`）= 工作单元，有状态机、父子、指派；会话（Run，`/chats`）= 一次执行记录。任务详情看得到它的会话，会话详情看得到所属任务。**一个任务多次会话**。

### 2.2 侧栏结构（逐字按用户口径）

```
┌ 顶部：工作区 / 项目切换（沿用 ProjectSwitcher 语义，去掉「模式」外壳）
│
│ ── 区域1 · 我相关 ────────────────────────────────
│   我的任务   /my/tasks     指派给我 + 我创建的（/tasks 的个人预设视图，不另建数据域）
│   聊天       /chats        会话区 = Agent 会话与编程会话合并后的统一列表 + 会话详情
│   收件箱     /inbox        订阅活动 / @mention / 指派 / 子任务批次唤醒 / 待审批
│
│ ── 区域2 · 工作 ──────────────────────────────────
│   任务       /tasks        任务中心（五视图 + Side preview + 批量 + 保存视图）
│   版本       /versions     版本列表
│     └ 版本需求  /versions/:versionId/requirements
│                 ← 「测试」「知识库」「编程」三类资产全部收进版本需求内
│                   （按需求条目关联：测试资产/用例、wiki 文档、代码仓库与分支）
│   自动化     /automations  定时任务；新增/编辑走「类似工作流」的画布式配置
│     ├ 定时任务  /automations/scheduled
│     └ 工作流    /automations/flows      ← 原顶级 /workflow 图工作流收进来
│
│ ── 区域3 · AI 团队 ───────────────────────────────
│   智能体     /agents       Agent 列表 + 三步创建向导（/agents/new）
│   小队       /squads       Squad 列表 + 详情（/squads/:squadId）
│   资源       /resources    原资源页缩成二级：MCP / Skill / 插件 / 项目提示词 / 市场
│   设备       /devices      原设备控制缩成二级：浏览器 / 邮箱 / Android / iOS
│   运行时     /runtimes     原「执行节点」（管理员全量管理 / 普通用户只读树的角色分流照旧）
│
└ 右下角
    统计       /stats        两个 tab：项目统计 ｜ 消费统计
                             （原 /ops/overview 项目侧 + 原 /llm/dashboard 用量额度侧合并）
    设置       /settings     旧菜单收进来，按分组呈现：
                             · 网络与代理：代理池 / 内网穿透 / DDNS / 浏览器代理
                             · 运维：对话记录 / 系统日志 / 用户与成员 / 旧项目记录
                             · 平台配置：供应商 / 模型元数据 / 模型策略 / 密钥 / 安全 / 市场管理
```

**分区=视觉分组，不是权限层**；一级项可带二级（展开或落地页 Tab 二选一，实现上统一用二级菜单），二级项就是旧页面的实际路由。`/settings` 内各项仅 admin/应急管理员可见（沿用现 `AdminOnlyRoute` 与 role 过滤，不从"模式"推导）。

### 2.3 层级模型（对齐 Multica，落到"版本"口径）

```
Workspace（团队/租户——现有 team/user 体系直接映射，不新建表）
  ├─ Project（mc_projects：绑仓库 + 环境 + 文档，作为工作区上下文容器）
  ├─ Version（版本；沿用测试平台已有版本模型 19 号文）
  │     └─ 版本需求（需求条目）——测试资产 / 知识库文档 / 编程仓库 都挂在这一层之下关联
  ├─ WorkTask（mc_work_task；可关联 Project / 版本需求，也可全局不属）
  │     ├─ 子任务（parent_task_id + stage 分批）
  │     └─ Run（会话 mc_tasks；session.issue_id 反挂）
  └─ 跨版本复用实体（workspace 级）：Agent / Squad / Skill / MCP / Runtime / Inbox
```

要点：**版本是"发布切片"，任务是"工作单元"**，两者正交——一个任务可服务于某版本需求，也可以不属于任何版本（运维/探索类）。任务中心默认视图跨版本，筛选器可选版本。

### 2.4 路由表（新增/改动清单）

```
/                     → 登录分流后落 /my/tasks
/my/tasks             我的任务（预设视图）
/chats                会话列表（Agent + 编程合并）
/chats/:sessionId     会话详情（原 task-detail 的统一形态）
/inbox                收件箱
/tasks                任务中心
/tasks/:taskId        任务详情（主体=活动流；右侧栏=执行日志 + Deliverables + Relations）
/versions             版本列表
/versions/:versionId  版本详情（含「版本需求」子页，测试/知识库/编程入口在此）
/automations          自动化落地页 → 重定向 /automations/scheduled
/automations/scheduled    定时任务
/automations/flows        工作流列表（原 /workflow）
/agents               智能体列表
/agents/new           三步创建向导（query ?step=runtime|configure|done）
/agents/:agentId      智能体详情（配置工作区）
/squads               小队列表
/squads/:squadId      小队详情
/resources            资源（?tab=mcp|skills|plugins|prompts|market）
/devices              设备（?kind=cdp|mail|android|ios）
/runtimes             运行时（原 /devices/nodes、/devices/nodes-admin）
/stats                统计（?tab=project|usage）
/settings             设置（?group=network|ops|platform）
```

**旧路径全部保留 `<Navigate>` 重定向**（书签不 404）：`/agent-mode/*→/chats*`、`/coding/task/:id→/chats/:id`、`/coding/project/:id/*→/versions|/settings* 对应项`、`/workflow→/automations/flows`、`/ops/notifications→/inbox`、`/devices/nodes*→/runtimes*`、`/networking/*→/settings?group=network`、`/llm/dashboard→/stats?tab=usage`、`/llm/{channels,models,routing,keys,security,request-logs,dashboard}→/settings?group=platform`、`/testing/*→/versions/:id/*`（过渡期先落 `/versions`）、`/kb/*→/versions/:id/requirements` 下的知识库入口、`/console/*` 与 `/manager/*` 旧链维持既有重定向并指向新路径。

### 2.5 Side preview 的壳层设计（新机制）

`ConsoleAppShell` 右侧新增**预览槽位**（与 SidebarInset 平级的 flex 兄弟，max-w ≈ 视口 42%，可全屏展开）：

- 触发：任务列表/看板卡片、收件箱条目、执行日志行内任务链接 —— 默认开预览；`Shift+Click` 直开全页（对齐 Multica）。
- 键盘：列表焦点模型 `J/K`（前后条，跨视图统一）；board/swimlane 下 `H/L` 切相邻列（同列内仍 J/K）；`Esc` 关；`Enter` 升为全页。焦点跟随预览而非隐藏 DOM，复用现有会话详情组件（chat-panel/task-timeline 等）做「紧凑模式」渲染。
- 预览状态入 URL（`?preview=<taskId>`），刷新/分享不丢（对齐我们「进度挂任务上刷新不丢」的既有纪律）。
- 设置项：默认打开方式（全页↔侧栏）存个人偏好。

---

## 3. 各块调整方案 + 前后端契约

### 3.1 任务中心（Issue 五视图 + Side preview + 批量 + 存视图）

**前端**
- `work-task-list-page.tsx`（已有骨架，list 态）扩 Display 菜单五视图：
  - **list**：分组折叠（按 category/项目），即现状。
  - **board**：按 status 列（项目绑定任务流时按流程序），卡=标题+状态点+assignee 头像+优先级；拖卡=换列=状态迁移。
  - **table**：列可配（复用测试平台 cases-page 的表格习惯）。
  - **gantt**：`due_date/started/finished` 时间轴（P2；依赖先加日期字段）。
  - **swimlane**：泳道维度=父任务/项目/assignee 三选一。
- 筛选：status/assignee/project/type/priority + 「分配给我」（服务端过滤，沿用 issues-tab 已验证的做法）。
- 保存视图：名称+visibility（仅自己/工作区）；侧栏 Pin；右键改删。
- 批量：多选工具条改 status/priority/assignee/删除；跨项目选择时状态菜单只给并集可用状态（Multica 的裁决直接抄）。
- 创建弹框双态：**Create manually** / **Create with agent**（一句描述+选 Created by；失败通知带「转手动表单」回填）。

**后端契约**
- 已有且够用：`GET /api/v1/users/work-tasks`（list，需补 `group_by`、`views` 参数）、`POST`、`GET/POST :id/transition`、`:id/subtasks`、`:id/advance-stage`、`:id/duplicate`、`GET meta`（状态目录）。
- 新增：
  - `PUT /api/v1/users/work-tasks/:id`（标题/描述/属性编辑）
  - `GET /api/v1/users/work-task-views` + POST/PATCH/DELETE（存视图）
  - `POST /api/v1/users/work-tasks/from-intent`（Create with agent：入参 `{description, created_by_agent_id|squad_id, project_id?}`，后台建会话生成 issue，回执进收件箱）
  - `POST /api/v1/users/work-tasks/batch`（批量迁移/改派/删除，返回逐项结果）
  - list 响应补 `total_by_status`（board 列头计数不拉全量）。

### 3.2 任务详情（主体活动流 + 右侧栏三区）

**布局**
```
┌ 页头：编号·标题 ｜ live chip「X 正在工作」(悬停=active runs) ｜ 状态·优先级·assignee 快捷改
├ 主体：描述（acceptance criteria 区）→ 活动流（评论/状态变更/run 结果同一条时间线，虚拟列表复用 task-message-virtual-list）
│        Composer：评论 + @mention agent + 附件上传（=Deliverables 来源）
├ 右侧栏（可折叠，窄屏默认收起）：
│   Execution log：active 钉顶 + 最近 3 + Open timeline 弹框；行=触发源/执行 agent/状态/耗时/成本条
│        操作：View transcript（内嵌 Run 紧凑视图或跳 /chats/:sessionId）、Stop、Retry（重跑该 run 的原 agent）
│   Deliverables：最新 3 图 + 4 文件 + View all（按来源评论分组，筛选类型）；同名重传=v2/v3 版本切换、Show in comments 跳评论
│   Relations：父/子任务（stage 分组显示+推进按钮）、重复标记（Duplicate of banner）、项目、标签、日期、自定义属性、属性表
└ 子任务区：主体内嵌或右侧栏可切；stage 批次条 + 「推进下一批」（父 assignee 是 agent 时按钮文案=唤醒 leader）
```

**会话页（`/chats/:sessionId`，原 `/coding/task/:taskId` 与 Agent 会话合并）同步改**：页头补「所属任务」链接；四态合成徽标保留。

**后端契约**
- 活动流：`GET /api/v1/users/work-tasks/:id/timeline?cursor=`（合并评论+状态史+run 帧引用；Run 内容继续走 ClickHouse task_messages 现链路，**不复制存储**）。
- 评论：`POST :id/comments`（带附件）、`GET :id/comments?cursor=`（已有 mc_project_issue_comments 形态可参照，落 work_task 同构表或复用带 `target_type` 的评论表）。
- Deliverables：`GET :id/deliverables`、附件复用 `attachment_store`/`uploadProgress` 现通道；版本语义=同 `(task, name, type)` 聚合，`version` 自增。
- Execution log：`GET :id/runs?active_first=true&limit=…`（`mc_tasks` 按 `issue_id` 反查 + `task_status_history` 汇总）；`POST /api/v1/users/work-tasks/:id/runs/:runId/{stop,retry}`；retry 抄 Multica 裁决：**沿用原 run 的 agent**、原目录还在续会话、目录没了新开。
- live 感知：复用 task 现有 SSE 通道，任务级聚合端点 `GET :id/active-runs` + WS 推送（`conversation_hub`/realtime gateway 已有地基）。
- `mc_tasks` 加 `issue_id` 列（幂等加列，另一 fork 的任务层实施已含；本设计只做页面依赖声明）。

### 3.3 Workflow 两种形态的分工与入口

- **图工作流 `/automations/flows`**：现状保留。定位=自动化编排（含定时，autopilot 并入触发器——后端已有 `workflow_scheduler`）；「自动化」新建任务时用同一画布形态（用户口径：定时任务添加"类似工作流"）。
- **任务流（状态交接链）**：版本需求/项目配置页新增「任务流」tab（`/versions/:id/flows`）：
  - 设计器=列排序（拖拽）+ 每列交接配置：`no handoff` / `hand to member` / `hand to agent(+brief 指令)` + `when done → 列` + `if rejected → 列`；预览 agent brief；模板（Delivery/Content/Community → 我们出「研发交付流」对齐本项目设计）。
  - 消费点：任务详情的状态选择器=该流步骤序列+每步接手人提示；版本 board 的列=流程序；创建弹框显示「将交给谁」。
  - 切换流：冲突状态给迁移选择；不自动交接不派 agent（抄 Multica 裁决防误触发）。
- 后端契约（新）：`mc_work_task_flows`（项目/版本作用域）+ `GET/PUT /api/v1/users/projects/:id/work-flow`、`GET /api/v1/users/work-task-statuses`（状态库：内置锁死+自定义 CRUD+归档 409 引用检查）；transition 请求体带 `flow_step` 时服务端按配置执行交接（改派+起 run）。

### 3.4 Agent 三步创建向导

**前端** `/agents/new`：
1. **选 runtime**：机器列表（在线才可继续）× 该机器可用 harness（节点上报，含 `lubricant` 内置编辑器上线后的探测项——若 agent→CLI 改造在途，本步先列现有 provider）。
2. **配置**：name（workspace 内唯一）/description/instructions（职责边界，给占位模板）/**skills 勾选**（=SOP/节点 skill 按 provider 过滤）/model+thinking/Access（仅我/全工作区/指定人）；**「Let AI write it」**=对话式 Agent Builder 生成配置（复用通用会话通道，旁路草稿可编辑）。
3. **完成页**：runtime 信息 + 直达「派第一个任务 / @mention / 加入小队」。
- 详情页补充：并发上限、环境变量、自定义参数、MCP 三组（agent 自有/工作区库/继承 runtime，含覆盖标记）。

**后端契约**
- 现有 `/api/v1/users/agents` CRUD 扩字段：`access`、`instructions` 校验、`skill_ids`、`runtime{provider}`；
- 新：`GET /api/v1/users/runtimes/{node_id}/harnesses`（在线+探测结果合并，节点侧已有上报地基）；`POST /api/v1/users/agents/build`（Agent Builder 会话，可复用现有 agent chat 通道 + 结构化产出）。
- agents 表能力收缩为「身份级」，能力勾选落环境资源（`mc_task_environment_resources`）——与 provider 化改造共享同一契约，本设计只消费。

### 3.5 Inbox

- 入口：侧栏「我相关 → 收件箱」+ 顶栏铃铛徽标（unread-count 轮询已存在于 nav-user，改为 SSE/WS 推送优先）。
- 内容分组：指派给我的 / @我的 / 订阅活动 / **子任务批次完成唤醒** / 审批与失败。深链 `/tasks/:id?preview=…` 直达。
- 订阅规则：任务 watcher（被 @/被指派/评论者自动订阅）+ 显式订阅；agent 不订阅（抄 Multica）。
- 后端契约：现有 notifications 扩事件类型（assign/mention/subissue_completed/approval_required/run_failed）；`POST :id/read|read-all` 已有；新增订阅关系 `GET/POST :id/subscriptions`。

### 3.6 Squad（骨架已有，补交互）

- 列表/详情 = 成员（agent+人）+ leader 选择 + 各成员 Access 提示；派单入口直连任务创建。
- 契约：`/api/v1/users/squads` CRUD + members + leader；assign=squad 时 run 路由给 leader（任务层 transition 已留取值）。

### 3.7 版本 / 版本需求（聚合页，本设计新增定位）

- `/versions`：版本列表（沿用测试平台已有版本模型，19 号文）；`/versions/:id`：版本详情。
- **版本需求** = 版本下的需求条目列表；每条需求挂三类关联入口：**测试**（用例/场景/执行/缺陷/报告，读现有 testing 域数据）、**知识库**（wiki 文档，读 kb 域）、**编程**（仓库/分支/会话，读 project+chats 域）。三个入口是**关联视图**，不是数据搬迁——各域模型不动，只是聚合展示。
- 后端契约：`GET /api/v1/users/versions`（已有测试域版本接口可扩 owner 维度）、`GET /versions/:id/requirements`、`GET /versions/:id/assets?kind=testing|kb|coding`（各域按需求条目聚合的只读投影）。

### 3.8 KB 与 Deliverables 的闭环

- 任务评论上传的文档可「存为 wiki 页」；wiki 页（已发布版）可「挂为任务上下文」。
- wiki 文档页按另一设计补草稿/发布两态后，Deliverables 区显示版本徽标与发布态（未发布=草稿标记，检索不可见）。

---

## 4. 分期实施清单

### 4.1 P0（骨架合流：任务层可见可用）
1. **实现侧栏结构**：三条区域 + 右下角统计/设置；旧路径全量重定向（`/agent-mode/*→/chats*`、`/coding/task/*→/chats*`、`/ops/notifications→/inbox` 等）。
2. **合并会话区**：`/chats` 列表（Agent + 编程会话合并）+ 详情页（`/chats/:sessionId`）；复用现有 transcript/终端/文件树 组件，加「所属任务」链接。
3. **任务中心骨架**：`/tasks` list/board 视图 + 筛选 + 手动创建；侧栏 WorkTaskNav 分组平铺（未开始/进行中/待我处理）。
4. **任务详情页**：主体活动流（评论+状态史）+ 右侧栏 **Execution log**（最近 3 条 + 跳 Run 页 + stop/retry）。
5. **live chip**：任务头 active-runs 指示（先轮询后推流）。
6. **Agent 三步向导**：`/agents/new`（runtime 列表 → 配置 → 完成页）。
7. **Squad 接线**：`/squads` 列表 + 详情页接真接口。
8. **收件箱升级**：`/inbox` 作为 `/my/tasks` 的并列项，事件分组 + 深链直达任务。

**P0 验收（行为证据）**：建任务→派 agent→任务详情看到 run 进入执行日志→跳 chat 页停掉→重试成功→改状态→收件箱出现待审条目→拖卡回原状态。全程在新侧栏结构内操作。

### 4.2 P1（对齐 Multica 交互密度）
1. **Side preview** 壳槽位 + J/K/H/L + Shift+Click + ?preview= 入 URL。
2. **table/swimlane 视图** + 保存视图 + 批量操作。
3. **Deliverables 区**（上传/版本 v2/v3/View all/Show in comments）。
4. **Relations**（父子/stage/重复 banner）+ 自定义属性（标签+日期+负责人）。
5. **Create with agent**（from-intent）+ 失败回填转手动。
6. **任务流（状态交接链）**：状态库 CRUD + 项目/版本流配置器 + 交接自动改派/起 run。
7. **ProjectIssue → WorkTask 迁移**（映射表+导入脚本+旧页只读重定向）。
8. **Execution log 内嵌紧凑 transcript**（不跳页）。

### 4.3 P2（完善）
1. **Gantt 视图**（依赖任务日期字段）。
2. **成本与用量**：执行日志成本条 + Runs dialog 图表（接现有 usage 体系）。
3. **Agent 向导 Let AI write it**（Agent Builder）+ MCP 三组面板。
4. **Inbox 订阅精细化** + Quick Actions。
5. **@-mention 触发 run** + 评论引用任务/文件。
6. **Autopilot 收编**：并入工作流触发器（定时/事件）。
7. **移动端适配**：list + preview 全屏。
8. **版本需求聚合页**：`/versions/:id` 整合测试/知识库/编程资产。

---

## 5. 风险与开放问题

1. **两套 Issue 并存的窗口期**（ProjectIssue vs WorkTask）：迁移前所有「需求/bug」入口保持旧路径，任务中心显式提示「旧列表」链接；迁移映射表需产品确认（design_pending_confirmation→in_review 是我方推定）。
2. **运行中任务不随指派/状态变更而停止**（Multica 裁决）要在 transition 服务层强制执行，页面只提供显式「停旧起新」确认（创建弹框交接时的 stop/cancel 勾选）。
3. Side preview 复用会话详情重组件的成本：需要把会话页组件（task-chat-section/chat-panel 等，已有分层）抽出「紧凑模式」props，避免复制第二套聊天渲染（风险中等）。
4. **废除"模式"的迁移面**：`modes.ts`/`ModeSwitcher`/`ConsoleNav`/`resolveModeFromPath`/`use-active-mode` 被多处引用（约 8 个 nav 组件、app-shell 面包屑、testing-shell 等），拆除时须确保这些组件改为「固定分区 + 上下文」而非「按模式 gating」，否则侧栏动态树（CodingProjectNav/AgentTaskNav/KbDocsNav）会失去挂载条件。建议保留一个「当前上下文（project / version / agent）」provider 替代模式的 gating 职责。
5. **"版本"作为新顶层聚合的现实基础**：测试域已有版本模型（19 号文），但知识库与编程域当前无"版本"归属；版本需求聚合页依赖三者都补上 `version_id` 关联（测试已有、kb 需加、project/branch 需映射）。P2 前须先定这三类的关联契约。
4. board 拖卡换列的**并发写**：状态迁移必须走服务端 transition 校验（已有 `can_transition`），拖拽乐观更新失败回弹——抄测试平台「限制策略对账清零」的并发教训，迁移接口带 `from_status` 前置条件。
5. 视图保存的可见性模型依赖 workspace 语义：我们以 team/user 双轨模拟 workspace，`visible_to_team` 需 team 归属稳定（当前 `is_team_shared` 机制可复用）。
6. Agent 向导第一步强依赖「runtime 在线+harness 探测」的准确数据：节点侧 `NodeSystemEnvEntry`/runtime 上报已有地基，但 harness 版本探测的实时性需验证（先做到达列表即可，不保证可派）。
7. `lubricant` 内置编辑器 provider 化（另一工作流）落地节奏影响向导第 1 步与 Squad leader 的执行形态——设计上不阻塞：向导按 provider 泛化列，内置 agent 上线即多一个选项。

## 6. 不做什么

- 不新建第三套会话/Run 状态机（mc_tasks 四态原样）。
- 不把图工作流改造成状态链（两种各司其职）。
- 不动测试平台域内模型（taskflow 五段任务与 mc_work_task 并存，仅在 P2 做统一视图接入的评估）。
- 不引入 Multica 的 Go/daemon 栈；仅移植概念与交互。
