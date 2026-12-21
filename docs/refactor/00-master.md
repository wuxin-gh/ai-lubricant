# 平台重构总设计（master）

> 全新建。取代 `docs/platform-master-plan.md`、`docs/platform-refactor-plan.md`、`docs/node-python-migration-plan.md`（三份全部作废待删）。
> 这是一份**可执行**的方案，不是大纲。每个改动域含：现状坐标 / 目标 / 改动清单 / 风险 / 验收 / 分期。
> 决策点（Q1-Q7）与风险（R1-R14）在会话窗口另行打印，由用户拍板。

---

## 0. 架构总图与术语

### 0.1 目标态（一图说清）

```
Workspace（团队空间）
└─ Project（仓库/资源绑定）
   └─ Version（发布切片=容器）  ← 收 agent会话 / 开发 / 测试 三类活动
      ├─ WorkTask（任务：四类七态 + 父子 + stage）  ← assignee: member|agent|squad
      │   └─ Run（会话=mc_tasks，唯一会话表）      ← provider: claude|codex|lubricant|...
      │       └─ Editor（编辑器）× Environment（能力勾选）× Runtime（节点）
      ├─ WikiPage（草稿→发布→产物，知识库只吃已发布）
      └─ TestAsset（需求/用例/场景/缺陷，挂 version_id）

编排层：Workflow（LangGraph）—— 节点能操作 WorkTask；定时=cron触发器
协作层：Squad（owner/指引/介绍/leader 路由）、Inbox、Comments、Deliverables
运行层：Runtime（节点，扁平直连）—— 节点协议=持久WS+15s心跳，对齐 Multica
```

### 0.2 术语对照（旧→新，避免混淆）

| 旧称 | 新称 | 说明 |
|---|---|---|
| 编程会话 / agent 会话 | **会话 Run**（mc_tasks） | 合并成一张表，差别只 provider |
| 任务（mc_tasks 旧义） | **会话 Run** | 旧义下"任务=会话"的错误认知废除 |
| 任务（新义） | **WorkTask**（mc_work_task） | 有状态机的工作单元，可分派子任务 |
| 节点 | **Runtime** | 跑编辑器的机器 |
| 环境 | **Environment** | 编辑器×节点×能力勾选 = Multica 的 agent |
| SOP / 节点 skill | **Skill** | 统一词，按 provider 物化形态不同 |
| 控制面（node_server） | （退役） | 协议切 WS 后并入 main.py |
| 管理节点 | （退役） | launch 能力拆成"增加节点"入口 |
| 工作流模式 | **Workflow**（LangGraph） | 吞掉定时任务 |
| 模式（六模式 IA） | （废除） | 改三区域二级菜单 |

### 0.3 分期总览

| 期 | 内容 | 依赖 |
|---|---|---|
| P0 | node_server 子进程化（**已完成**，待重启） | 无 |
| P1 | 节点协议 h2c→WS + 管理节点退役 + 并入 main | P0 + Q2/Q3 拍板 |
| P2 | 工作流 LangGraph 收尾 + 任务层 + 会话合并 | Q1/Q7 拍板 |
| P3 | 智能体环境化 + 小队 + 版本容器 + 知识库双态 | P2 收口 |
| P4 | 页面三区域 IA + 权限 + 通知 + 产物 + 测试整合 | 前面定型 |

---

## 1. 服务进程与协议（D1）

### 现状坐标
- `main.py`（uvicorn :8001，HTTP/1.1+WS+SSE，业务 API）+ `node_server/`（Hypercorn+h2c :8003，NodeConnect 双向流）两进程。
- 协议根因：NodeConnect = Connect-over-h2c，uvicorn 承载不了 HTTP/2 cleartext。
- P0 已做：`node_server_supervisor.py` 拉起子进程 + 四形态去独立启动。

### 目标
单 uvicorn 进程对外只有 HTTP/1.1+WS+SSE；node_server 退役；h2c→持久 WS。

### 改动清单
1. 服务端：`node_server/connect_stream.py` raw ASGI → FastAPI WebSocket endpoint（挂进 main app）；`envelope.py` 帧编解码不动；`hypercorn_h2_patch` 整删；`node_server/{app,wiring,__main__}.py` 生命周期并进 main lifespan（`init_database`/`shared_store`/`start_reaper` 作为 main startup 项）。
2. Go 节点：`nodes/common/agent/client.go` h2c dial → gorilla/websocket；端点 `host:8003` → `ws(s)://host:8001/ws/node`。
3. main↔node 回环：`user_platform/node_client/*` 进程内直调，删回环客户端。
4. P0 子进程监管拆除（`node_server_supervisor.py` 退役）。
5. 四形态部署：8003 全线消失，单端口 8001；compose/systemd/codespace/DEPLOY.md/ENV_VARS.md 改。
6. 旧节点不兼容（已拍板），前端对旧版本节点显示"需升级"。

### 风险
R1 存量节点全灭（已豁免）/ R2 故障域扩大 / R3 上游分叉 / R4 部署全变 / R13 CPU 密集段卡 loop。

### 验收
- WS 假 daemon（python client）全帧回归：注册/心跳/领run/推帧/取消/收口逐帧对照旧 h2c。
- `python main.py` 单进程起，:8003 无监听，`/health` 在 :8001 聚合返回 `connected_nodes`。
- 真 Go 节点连上 → provider=claude 任务 → 消息流到前端 → kill daemon → 3min 标 offline、queued run 不丢 → 重启 runtime_recovery。

### 分期
P1：服务端 WS handler（3-4d）→ Go client 切 ws（3-5d）→ 假 daemon 回归（2-3d）→ 真机验证 + 部署改（1-2d）= 9-13 人天。

---

## 2. 管理节点退役（D2）

### 现状坐标
- `nodes/management/{main,handler,launch}.go`：management 拨 server，持 NodeConnect 长流；server 推 CreateExecutionNode/DeleteExecutionNode，它在 host 上 docker/standalone 拉 execution 节点。`handler.go:64-68` ActiveSessionIDs/ActiveToolRuns 返 nil → 自己不跑会话、不在数据路径。
- 关键约束：**node_server 不在目标 host 上，无法直接接管 launch**。
- 已有种子：`NODE_ROLE_PASSIVE_MANAGEMENT`（`node_server/service.py:467`）+ 自助安装命令生成（`service.py:475 _install_command`）。
- 拆除前置：`nodes_service.py:2404 create_group_execution_node` 现要求 group 必须绑 manager，要解耦。

### 目标
扁平化——所有节点直连节点服务，不再归入管理节点下；「运行时」页加"增加节点"入口。

### 改动清单
1. 路径 A 自助安装：页面贴 `bash <(curl install.sh)` 命令（复用现有 install.sh，对齐 Multica "Add a computer"）。
2. 路径 B2 云节点 driver：把 `launch.go` 抽成 node_server 内 driver，按需拉容器（对齐 Multica cloud runtime）。
3. 解耦 `nodes_service.py:2404` 的 manager 强绑。
4. management role **不切 WS、直接退役**（`nodes/management` Go 包随协议切换删）。
5. 「运行时」页前端：增加节点向导（两种形态选择）。

### 风险
launch 能力丢失过渡期无人补位（自助安装覆盖本地，云 driver 覆盖远程，两者并存可对冲）。

### 验收
- 自助安装：页面上点"增加节点"→ 复制命令 → 目标机粘贴 → 节点出现在运行时列表 → 连接成功。
- 云 driver：选 docker 能力的在线节点 → 下发 launch → 容器拉起 → 注册 → 直连。

### 分期
P0 自助安装+去 manager 前置（3-4d）→ P1 云节点 driver（3-4d）→ P2 peer-launch（后置）→ P3 management Go 包删（1-2d）= 8-13 人天。

---

## 3. 工作流 LangGraph（D3）

### 现状坐标
- `agent/graph_workflow.py`（28KB，compile_definition / AsyncPostgresSaver / resume_run / _run_graph_engine）**已存在**。
- `agent/workflow_service.py` 已 import 并调用 graph_workflow。
- 旧 `agent/workflow.py` 已删（git D）。
- spike-design 文档定义过 5 陷阱处置（OR-join/foreach/循环$ref/审批载体/双状态）。

### 目标
LangGraph 底座正式化收尾；工作流能操作 WorkTask；定时并入工作流触发器。

### 改动清单
1. 旧数据保留验证：存量 `workflow_runs`/定义 JSON 在新底座行为等价回归（spike 的 3-5 张等价验收正式化，进 CI）。
2. 依赖入 `requirements.txt`：`langgraph==1.2.17` + `langgraph-checkpoint-postgres==3.2.0`。
3. 前端 flow-editor 加"允许环"开关 + 环布局（spike-design §4）。
4. 新节点类型 `task`：建任务模板 → 派会话 → 等任务到状态 → 人工门。
5. 触发器并入定时（cron/event/once，复用 `SCHEDULE_KINDS`）。
6. checkpoint 表与 `workflow_runs` 双写读路径翻译层（读侧以 run.nodes 为准）。

### 风险
R5 等价性未正式回归 / foreach 收集降级对存量流程是否够。

### 验收
- 存量 3-5 张工作流 JSON 在新旧底座各跑一遍，逐节点状态/output/终态/失败传播/通知全一致。
- 带循环工作流（检索→判断→改写）跑通 + 断点续跑（kill 重启从 checkpoint 继续）。

### 分期
P2：等价回归 CI（2d）→ task 节点类型（2-3d）→ 定时并入（1-2d）→ 前端环（2-3d）= 7-10 人天。

---

## 4. 任务层 WorkTask（D4）

### 现状坐标
- `user_platform/models_work_task.py`（四类七态、TASK_TRANSITIONS、can_transition、父子 parent_task_id、stage、assignee_type、session_ids）已建骨架 + 挂启动建表。
- `service_work_task.py`/`routes_work_task.py` 骨架，业务抛 NotImplementedError。
- 前端 work-task 页已挂路由，但 service 空报 Not Found。

### 目标
任务成为"工作单元"，4类7态、父子、stage 分批、assignee 三态触发；board 页对齐 Multica。

### 改动清单
1. service 实现：create/list/get/transition/dispatch_subtask/advance_stage（`decide_dispatch`/`evaluate_stage_advance` 纯函数已有，补 DB 落库）。
2. 派发：assignee=agent → 建 mc_tasks 会话（provider=环境编辑器）；=squad → 唤醒 leader；=member → 进收件箱。
3. stage 唤醒：最早未完成 stage 全 done/cancelled → 通知父任务；父 assignee 是 agent → 起 leader 会话决定下一批。
4. 人工门 = `in_review`；打回 = `in_review→in_progress`（带批注）。
5. 前端 board：列=状态四类分组，卡片=标题+assignee+优先级+子任务进度，**拖拽换列=调 transition**；list 同期；Create with agent（一句话→agent 转结构化任务）+ 手动表单双模式。
6. 详情：左活动流（评论/状态变更/会话记录）+ 右栏（属性/子任务/执行日志/产物）。

### 风险
派发与 mc_tasks 会话的耦合边界（assignee=agent 时怎么建会话、provider 怎么从环境解析）。

### 验收
- 建任务 → 拖到 in_progress → assignee=agent 自动起会话 → 会话终态回写任务 → 拖到 in_review → 人打回带批注 → 再 in_progress。
- 子任务 stage 分批：stage1 全 done → 父任务唤醒。

### 分期
P2：service 落库（2-3d）→ 派发+stage（2-3d）→ board 页（3-4d）→ Create with agent（2d）= 9-12 人天。

---

## 5. 会话层 Run 合并（D5）

### 现状坐标
- agent 会话（`/agent-mode/chat` + AgentChatPage + `agent/conversation_*` 体系）∥ 编程会话（`/coding/task/:id` + TaskDetailPage + `mc_tasks` 管线）两套页面两套状态机。
- mc_tasks 已是"会话单元"（四状态机：status/workspace_state/runtime_stage/delivery）。

### 目标
mc_tasks 是唯一会话表；`/chats` 一张混合列表；agent+编程差别只 provider 字段。

### 改动清单
1. 列表合并：列=标题/provider/status投影/版本/时间；过滤按 provider/项目。
2. 详情统一：transcript（item 帧渲染）+ 终端 + 文件树组件复用。
3. 原 `agent/conversation_*` 存量只读保留（历史可查），新会话一律走 mc_tasks。
4. `agent/api.py` 会话接口在 lubricant 转正后冻结；依赖方（自主任务/guardian/CDP 面板）迁移独立排期。
5. 任务详情执行日志反查 `mc_tasks.issue_id`。

### 风险
R8 原 agent 功能回退（CDP 面板/自主任务走 agent/api.py）—— 合入前过原功能不回归门禁。

### 验收
- /chats 一张表看到所有会话（claude/codex/lubricant 混排），按 provider 过滤生效。
- 任一会话详情 transcript/终端/文件树正常渲染。
- CDP 面板、自主任务、guardian 仍可用（回归门禁）。

### 分期
P2（依赖 D4 issue_id）：列表合并（2-3d）→ 详情统一（3-4d）→ 依赖方迁移（独立项）= 5-7 人天 + 迁移。

---

## 6. 智能体/环境抽象（D6）

### 现状坐标
- `agents` 表：name/display_name/description/api_key/model/system_prompt/max_turns/memory_enabled/skill_auto_learn/guardian_*/autonomous_*/thinking/reasoning_effort/mcp_user_id/workspace_root/allowed_roots。
- `agent_service_v2/`（副本）+ `nodes/runtime/javascript/src/runners/lubricant.ts` + 五处注册已建（方案 B）。
- 环境模型：`mc_task_environments` + `mc_task_environment_resources`（skill/mcp/plugin）。

### 目标
agent = 环境（编辑器×节点×能力勾选）；内置 agent = provider `lubricant`；能力上移环境；instructions 与 description 分离。

### 改动清单
1. **agents 表退化边界**（Q4 待拍板）：身份级（name/system_prompt/model/max_turns/memory/autonomous/guardian/access/concurrency）留 agents 表；能力级（mcp_user_id/skill/workspace_root）迁环境资源集。
2. 能力物化：lubricant 的 skill(SOP)/mcp/知识库/记忆开关从 agents 表写死 → 环境资源集物化进会话 stateRoot/HOME。
3. instructions 字段：对齐 Multica 三件套——`description`（团队看，不进 prompt）/ `instructions`（系统提示词，运行时注入编辑器）/ Agent Builder（"Let AI write it"，后置）。节点编辑器（codex/claude）和 lubricant 走同一 instructions 通道（RunnerOptions.systemContext 现成）。
4. 三步创建向导（前端）：选运行时（在线机器+编辑器列表）→ 配置（name/description/instructions/skills/model/Access）→ 完成。
5. skill 统一命名：SOP = skill 在 lubricant 下的物化形态。
6. v2 帧映射：以 claude.ts item 规范逐型核对（agent_message/reasoning/tool_call+logical_event_id/phase/usage）；threadId 节点 stateRoot 单源。

### 风险
R6 边界错两边对不上 / R7 帧映射不全+双状态。

### 验收
- 建 provider=lubricant 环境（勾 2 skill + kb.search）→ 派任务 → transcript 出消息/工具帧/usage → 打回续 thread → 关掉勾选后对应工具不可用。
- 三步向导走通，instructions 注入编辑器（节点侧 systemContext 可见）。

### 分期
P3：agents 表退化（2-3d）→ 能力物化器（3-4d）→ instructions+三步向导（3-4d）→ v2 帧映射核验（2-3d）= 10-14 人天。

---

## 7. 小队 Squad（D7）

### 现状坐标
- `user_platform/models_squad.py`（mc_squad：leader_agent_id/members JSONB）+ service/routes 骨架 + 前端空壳页。

### 目标
对齐 Multica：owner/指引/介绍/leader 路由完整落地。

### 改动清单
1. 字段补齐：`mc_squad` 加 `description`（介绍）/ `instructions`（指引，leader 路由时注入）/ `owner`；硬校验 leader 必在 members 内。
2. 业务：assign 给 squad → 起 leader 会话（instructions + 任务上下文 + 成员清单）→ leader 用能力面方法 `squad.assign_member(task_id, member)` 决定派谁 → 落子任务/会话。
3. 页面对齐 Multica：列表页（卡片：名称/头像组/leader/owner）+ 详情页（成员 CRUD、leader 更换、指引编辑、承接任务列表）。
4. 收件箱联动：leader 路由结果通知进成员收件箱。

### 风险
leader 路由的死循环/无解（leader 自己也派不出去）—— 设超时回退到人。

### 验收
- 建 squad（owner=A，leader=agent X，members=[X, member B]）→ assign 任务 → X 醒来决定派 B → B 收件箱收到 → B 完成回写。

### 分期
P3：字段+业务（2-3d）→ 详情页（2-3d）→ 路由实现（2-3d）= 6-9 人天。

---

## 8. 版本与项目（D8）

### 现状坐标
- 概念已定（D2 拍板：版本=容器），结构未动。
- 测试平台有 version 概念（19号文 version_log，9态）。
- coding 项目、testing 项目、kb 三处独立。

### 目标
版本=发布切片，收 agent/开发/测试 三类活动。

### 改动清单
1. 层级：Workspace→Project（仓库/资源）→Version（切片）→WorkTask→Run。
2. version_id 关联：`mc_tasks` 加 version_id；`mc_work_task` 扩 version_id；kb docs 按版本切片归档。
3. 测试平台收编：测试 version 体系作为版本的一种资产视图接入，不搬数据；需求/用例/场景/缺陷挂 version_id。
4. 页面 `/versions` 列表 + `/versions/:id` 详情 = 需求/任务/会话/测试活动 四 tab 只读投影聚合（关联视图，数据归属不动）。

### 风险
R9 版本口径（发布切片 vs 测试迭代）冲突 / R10 测试平台补 version_id 迁移面。

### 验收
- 一个版本下看到该切片的 agent 会话、编程会话、测试活动、需求文档四类资产聚合。
- 新建任务/会话时必挂 version_id。

### 分期
P3：层级+version_id 关联（2-3d）→ 版本详情聚合页（3-4d）→ 测试平台收编（独立项）= 5-7 人天 + 测试整合。

---

## 9. 知识库/Wiki 草稿→发布（D9）

### 现状坐标
- kb 四表（mc_kb/mc_kb_source/mc_kb_doc/mc_kb_chunk）+ hybrid 检索已建。
- `mc_kb_doc` 有 content(JSONB Tiptap)/text/version，但只粘贴纯文本摄入，无草稿/发布双态。
- wiki-design.md 设计过 `mc_kb_doc_version` 快照表。

### 目标
草稿→发布→产物；知识库只吃已发布；下游读当前已发布版本。

### 改动清单
1. `mc_kb_doc` 加 `status(draft/published)` + `current_version_id`。
2. 发布 = 快照进 `mc_kb_doc_version`（表已设计）+ chunk 直进 `confirmed`（发布即人审，不再过 candidate 闸）。
3. 失效传播：当前版本推进 → 溯源旧版的下游产物标"待复核"。
4. 前端：草稿/发布按钮 + 草稿态徽标；打回意见 = 页面批注（agent 迭代读批注）。

### 风险
草稿污染知识库（硬约束：草稿绝不进 confirmed）。

### 验收
- 写草稿页 → 检索不召回 → 发布 → 检索召回 → 改页面发新版 → 下游标待复核。

### 分期
P3：双态字段+快照表（2-3d）→ 发布动作+chunk 直进（2d）→ 失效传播（2-3d）→ 前端按钮（1-2d）= 7-10 人天。

---

## 10. 页面重构三区域 IA（D10）

### 现状坐标
- 现六模式 IA（`src/config/modes.ts` + ModeSwitcher + ConsoleNav + 8 个按模式 gating 的 nav 组件）。
- 设计文档 `docs/page-redesign-multica.md` 已定稿（本文档不引用，独立写）。

### 目标
废模式 → 三区域二级菜单 + 右下角统计/设置。

### 改动清单
1. 废 modes.ts/ModeSwitcher/模式面包屑。
2. 三区域：我相关（/my/tasks、/chats、/inbox）｜工作（/tasks、/versions→版本需求收纳测试/知识库/编程、/automations=定时+图工作流）｜AI团队（/agents、/squads、/resources、/devices、/runtimes）。
3. 右下角：/stats（项目+消费两 tab）、/settings（网络代理/运维/平台配置三组）。
4. agent 会话与编程会话合并 `/chats`（D5 承接）。
5. 五视图（list/board/table/gantt/swimlane）+ Side preview（J/K/H/L）+ 详情右侧栏（执行日志+Deliverables+Relations）+ Create with agent + Agent 三步向导。
6. 旧路径全量 Navigate 重定向；8 nav 组件换"当前上下文 provider"。
7. 临时入口 work-task-squad-nav 随 IA 重构删。

### 风险
R11 nav 组件重构面大 / R14 页面与后端并行互等（静态壳先行）。

### 验收
- 侧栏三区域 + 右下角统计/设置；旧路径 /agent-mode/*、/coding/task/:id 等均重定向到新路径不 404。
- 任务 board 拖拽改状态；Side preview J/K 切条。

### 分期
P4：侧栏结构+chats 合并+任务 list/board（4-6d）→ Side preview+详情右栏+三步向导（5-7d）→ table/swimlane/Deliverables/Relations/Create-with-agent（5-7d）→ Gantt/Agent Builder/移动端（后置）= 14-20 人天。

---

## 11. 权限与成员模型（D11）

### 现状坐标
- 现有角色体系（admin/member 等）。

### 目标
对齐 Multica 三档 Access（Only me / Entire workspace / Specific people）+ runtime 私有默认。

### 改动清单
1. Access 三档：agent/runtime 创建默认 Only me；可设 Workspace/Specific people。
2. agent owner 制：只有 owner 改 Access，admin 不能用角色越权跑 agent。
3. runtime 私有：只有 owner 在上面建 agent；显式 public 或分享给指定成员；收回访问取消相关 queued/dispatched/running run。
4. 角色映射：现有 admin/member 映射到 Workspace 档。

### 风险
现有权限语义冲突（admin 越权历史行为）。

### 验收
- 建 agent 默认 Only me → 别人看不到 → 设 Workspace → 全员可用 → 收回 runtime → 相关 run 取消。

### 分期
P4：Access 三档+owner 制（2-3d）→ runtime 私有（1-2d）= 3-5 人天。

---

## 12. 通知与收件箱（D12）

### 现状坐标
- `user_platform/notify_*` 已有（钉钉/飞书/企微/webhook/Expo 推送四+一通道）。

### 目标
Inbox：成员通知中心（订阅 issue 活动、@mention、assignee）。

### 改动清单
1. 订阅模型：成员订阅 issue → 活动（评论/状态变更/会话/assignee 变更）进收件箱。
2. @mention：评论里 @agent 触发 run；@member 进收件箱。
3. 收件箱页 `/inbox`：按订阅/mention/assignee 分组；未读标记。
4. agent 不用收件箱（无 inbox）。
5. 通知通道复用现有 notify_dispatch/notify_push。

### 风险
订阅爆炸（高活跃 issue 刷屏）—— 分级 + 摘要。

### 验收
- 订阅 issue → 状态变更/评论 → 收件箱出现未读 → 标已读 → 通道推送（按配置）。

### 分期
P4：订阅模型+收件箱页（3-4d）→ @mention（1-2d）= 4-6 人天。

---

## 13. 产物/评论/关系（D13）

### 现状坐标
- 评论/附件散落在各域。

### 目标
Deliverables（版本化产物）+ Comments（含行内）+ Relations（重复标记等）。

### 改动清单
1. Deliverables：评论上传文件收集在任务侧栏；重传同名 = 新版本（v2/v3）；详情按版本切换。
2. Comments：任务/issue 评论流；@mention 触发；后置行内评论（Tiptap decoration）。
3. Relations：重复标记（Mark as duplicate，cancelled+记 original）；父子关系（D4 已有）；阻塞关系。
4. 任务详情侧栏：Deliverables + Relations 区。

### 风险
行内评论锚点定位成本高（P2 后置）。

### 验收
- 评论上传文件 → 侧栏 Deliverables 出现 → 重传 → v2 → 切版本 → @agent 触发 run → 标重复 → 原 issue 侧栏出现 Duplicates。

### 分期
P4：Deliverables 版本化（2-3d）→ Comments+@mention（2d）→ Relations（1-2d）= 5-7 人天；行内评论后置。

---

## 14. 自动化 Autopilot（D14）

### 现状坐标
- `scheduled-task-gate-and-singleton`（per-agent 闸门）+ scheduled tasks。

### 目标
Autopilot = 工作流的定时/事件触发器；run-only 模式不重试避免重叠。

### 改动清单
1. 触发器并入工作流（cron/event/once，D3 承接）。
2. Autopilot 两种模式：run-only（不建 issue，定时跑 standup/审计/报告）+ create-issue（建任务走正常流）。
3. run-only 不自动重试（避免与下次重叠）；create-issue 走工作流重试规则。
4. 前端 `/automations`：定时任务 + 图工作流统一入口；添加时画布式配置（类似工作流）。

### 风险
定时闸门与工作流触发器的语义合并（per-agent 闸门 → per-workflow 闸门）。

### 验收
- 建定时工作流（cron 5min）→ 触发 → 跑 run-only → 不建 issue → 下次到点前未完成不重叠。

### 分期
P2（依赖 D3）：触发器并入（1-2d）→ Autopilot 两模式（2-3d）→ 前端 `/automations`（2-3d）= 5-8 人天。

---

## 15. 测试平台整合（D15）

### 现状坐标
- `testing_platform/` 完整：assets（需求/用例/场景/测试点）、generation（生成链 13态）、engine（执行）、defects（7态）、taskflow（任务层 26号文）、knowledge。
- 现有任务层 `mc_test_task_run`（五段：create/plan/confirm/execute/apply）与新建 `mc_work_task` 是两层（已厘清：mc_test_task_run 是测试域环节层，mc_work_task 是平台任务层）。

### 目标
测试平台收进版本容器；测试任务作为 WorkTask 的一种 type；生成链对接任务层。

### 改动清单
1. version_id 关联：需求/用例/场景/缺陷挂 version_id（D8 承接）。
2. 测试任务 type：WorkTask.type 扩 `test_execution`，refs 指向 mc_test_task_run（两层连接点已有 refs.gen_run_id 模式）。
3. 生成链对接：需求分析 WorkTask → 触发 generation 链 → 产出用例草稿 → 人确认发布 → 测试执行 WorkTask。
4. 缺陷流：测试执行发现问题 → 建 defect + bugfix WorkTask（D4 已有 assignee 派发）。
5. 测试平台页面收进 `/versions/:id` 的测试 tab（只读投影，数据归属不动）。

### 风险
R10 version_id 补齐迁移面 / 两层任务语义混淆（mc_test_task_run 环节层 vs mc_work_task 平台层，已厘清不冲突）。

### 验收
- 需求 WorkTask → 生成链出用例草稿 → 发布 → 测试执行 WorkTask → 发现缺陷 → bugfix WorkTask → 修复 → 重测。
- 版本详情测试 tab 看到该切片全部测试资产。

### 分期
P3（依赖 D4/D8）：version_id 关联（2-3d）→ WorkTask.type 扩展+生成链对接（3-4d）→ 缺陷流闭环（2-3d）→ 页面收编（2-3d）= 9-13 人天。

---

## 附录 A：决策点（Q1-Q7，会话窗口已打印）

| Q | 主题 | 推荐 | 状态 |
|---|---|---|---|
| Q1 | 存量数据处置 | 只读保留 | 待拍板 |
| Q2 | 服务并轨时机 | 两步走（P0 再 P1） | 待拍板 |
| Q3 | 管理节点退役路径 | 自助安装优先 | 待拍板 |
| Q4 | agents 表退化边界 | 身份留表/能力迁环境 | 待拍板 |
| Q5 | 版本容器粒度 | 版本=发布切片 | 待拍板 |
| Q6 | 权限模型 | 照搬 Multica 三档 | 待拍板 |
| Q7 | 执行顺序 | 受影响小并行/大串行 | 待拍板 |

## 附录 B：风险总表（R1-R14，会话窗口已打印）

见 §各域风险 + 上文汇总。

## 附录 C：执行编排

**Step 0（阻塞一切）**：全量 commit + push 双远端（主仓 + user-frontend 子模块；清 `.tmp_*`/`.rs` 临时文件）。

**并行组 A（互不影响）**：D3 工作流收尾 / D4 任务层 / D7 小队 / D9 知识库双态 / D14 Autopilot / D15 测试整合。

**并行组 B（依赖 A 或彼此隔离）**：D1 协议重构 / D2 管理节点退役 / D5 会话合并（依赖 D4）/ D6 智能体环境化 / D8 版本容器（依赖 D4/D9）/ D10 页面 IA（最后合流）/ D11-D13 权限/通知/产物。

**串行闸门**：D1 合入前过 WS 假 daemon 全帧回归；D5 合入前过原 agent 功能不回归。

---

*本文档为唯一事实源。`docs/platform-master-plan.md`、`docs/platform-refactor-plan.md`、`docs/node-python-migration-plan.md` 作废待删。*
