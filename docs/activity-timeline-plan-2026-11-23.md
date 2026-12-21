# 动态流根治方案 v3（2026-11-23，5 路核对 + 覆盖矩阵交叉核对合并稿）

> **实施状态：已落地（2026-11-23）**。后端 P0-1~P0-6 全部完成 + 前端 P0-5 完成；
> 82 个相关 pytest 通过、tsc 0 错误。未 commit，服务未重启（需重启生效）。
> 下文为定稿方案原文，实施细节以代码为准（方案 → 代码对照见文末「落地记录」）。

> v2 经「状态覆盖矩阵」交叉核对（触发者×路径×任务形态×评论链路逐格）+ 后端可实施性核对，
> 发现 15 处遗漏、3 条必须开工前钉死。v3 全部并入。实施前不再有未决项。

## 根因总表（全部 file:line 实证）

| # | 现象 | 根因 |
|---|---|---|
| 1 | 动态重复 | ① blocked 流转三层各写一条：reviews(service_work_task.py:1044) + blocked 自动评论(:1209-1225) + agent 自己评论；② 同类状态自由流转(models_work_task.py:206) 放行 blocked→blocked |
| 2 | 时间 8h 偏差 | Tortoise use_tz=False(database.py:137) → 读回 naive UTC，评论序列化 `isoformat()` 无后缀(service_collab.py:1051) → 前端按本地解析；且 naive/aware 混排导致动态流排序错乱 |
| 3 | 折叠显示「超级管理员」 | agent 会话 token 是 **principal 票**（mcp_users.token），resolve_token 先命中 mcp_users → kind=principal(builtin_tool_store.py:423-447)；_resolve_author 只认 identity+agent(collab_methods.py:34-80) → 回落 member，author_id 被 platform_service_plugin 覆盖为 principal.owner_user_id=管理员 |
| 4 | 动态开头缺「创建/派发/开始」 | 无 activity 数据源；created/assignee_changed 从未记录 |
| 5 | 确认连环 + 验收找 owner | 提示词缺 multica 的 no_action 静默退出(squad_briefing.go:85-95)、一轮一评(:207-208)、确认类评论禁令；in_review 被当成要找人验收 |
| 6 | 跳转轨不居中/截断 | sticky top-0 self-start + overflow-hidden(task-collab-panel.tsx:694-723) |

## 改造项

### P0-1 身份解析收口（修 #3；A1 核对后定稿）—— **范围扩大到 P0 批次**
主修：`_resolve_author`（collab_methods.py:34）对 `kind=="principal"` 做 **principal→agent 反查**——
新 helper `get_agent_by_principal_id(principal_id)`（`agents WHERE mcp_user_id=$1 AND enabled
ORDER BY id LIMIT 1`，复用 mcp_plugin_store.py:2445 JOIN 写法），命中 → `("agent", agents.id)`；
未命中（真 external principal）→ member。**禁止**把任意 principal 当 agent。
兜底：`source_session_id` → `mc_tasks.config_snapshot->>'agent_id'`（task_service.py:1442 写入、
agent_dispatch.py:178 同口径）——**必须校验该 session 归属**。
不采纳：改派发 token 回 identity 现签/rotate（退回 2026-11-21 已废除的轮换互踩老路）。

**（交叉核对修正）该 helper 必须同批用于以下 P0 写点，否则 activity 流会复刻「超级管理员署名」：**
1. worktask.create（worktask_methods.py:88）与 worktask.update 改派（:221）的 activity actor
   —— 现在只从 token 解出 owner（platform_service_plugin.py:51）；
2. **squad.activity（service_squad.py:1372-1392 → `_resolve_caller_identity`:1122-1173，只认
   kind==identity）在 principal 票下恒 forbidden** —— 若不同批修，P0-3 的 `squad_evaluated` 根本写不进去；
3. transition 的 activity actor（service_work_task.py:1023-1024 归一属主之后的真实 agent）。

**P1 单列（同 helper，另批验证）**：issue_workflow_plugin.py:46 / marketplace_plugin.py:35 /
review_result_plugin.py:18 / git_methods.py:39 / memory_methods.py:42 / service_work_task.py:377。

### P0-2 状态机 no-op 闸（修 #1 的一半）
`can_transition`：`current == to → False`。

### P0-3 activity 表（修 #1、#4；A2 全量枚举定稿）
新表 `mc_work_task_activity(id uuid pk, task_id uuid, actor_type, actor_id, action, details jsonb,
created_at timestamptz)`；建表照 TaskComment 范式（models_collab.py:111-175 DDL + :178 模型 +
database.py:35 MODEL_MODULES + :324-334 boot 重放 + 新 `_migrate_work_task_activity` 回填函数挂 :189 附近）。

**写入点（全量 S1-S6 + A1）**：
| 位置 | action | actor |
|---|---|---|
| service_work_task.py:611-634 create | created（details 带初始 status/assignee） | created_by |
| service_work_task.py:1028-1050 transition | status_changed{from,to,reason}（**有无 reason 都写**） | 人/agent/system |
| service_work_task.py:1365-1373 mark_duplicate（绕过 transition） | status_changed{to:cancelled,reason:duplicate_of} | 人 |
| service_work_task.py:1505-1511 派发自动开工 | status_changed{todo→in_progress} | system |
| service_squad.py:1011-1022 squad 受理 | status_changed{todo→in_progress} | system |
| **issue_workflow_plugin.py:166-176 `_WorkTaskIssue.save`**（最大遗漏：完全绕过 transition，无 version/updated_at bump） | status_changed | agent（+补 version/updated_at） |
| service_work_task.py:867-878→935 update assignee（唯一改派路径） | assignee_changed{from/to} | 人/agent/leader |
| service_work_task.delete :951-970 | 同步删 activity 行（裸 UUID 无 FK） | — |

**排除项 / 等价事件补录（交叉核对新增）**：
- task_runtime_worker.py:436 看门狗只写 custom_props —— **但动态流不能没痕迹**：新增 action
  `run_failed{reason}`（actor=system），在 :436 同处补写（不是 status_changed）。
- **deliverable 上传（add_deliverable:756-804）动态流不可见** → 补 action
  `deliverable_added{name,kind,version}`。
- **派发失败**（system_workflows.dispatch_task_for_issue:407-441 / task_service._writeback_issue_dispatch_error:2868-2912）
  → 补 action `dispatch_failed{reason}`（actor=system）。
- **父批次推进**（advance_stage:1295）父任务动态流无痕迹 → 补 action `stage_advanced{stage,progress}`
  到**父任务**（actor=system）。
- **mark_duplicate 缺口**：:1365-1372 不调 can_transition，可对已 done/cancelled 照写 cancelled；
  且不 retire lifecycle、不推进父 stage、不通知、details 无 from。→ 加 is_terminal 拒绝、details 带 from、
  补 lifecycle retire（对齐 :1176-1177）+ 父任务 `duplicate_marked{original_id}` activity。
- **issue-workflow in_review 无 reason/无通知**（_update_status:254-275 绕过 :996 强制与 :1189 通知）
  → 同批补通知 fallback（复用 activity_notify）。
- **add_issue_note（issue_workflow_plugin.py:282-290）写 ProjectIssueComment 另一张表**，动态流永不显示
  → 改走 collab.comment.add 或文档化「issue 域笔记不进任务动态」。
- **agent 读历史空洞**：改造后队长复盘无 activity 可读 → 补 MCP 读方法 `collab.activity.list`
  （或在 worktask.get 返回里带最近 N 条 activity）。

**评论写入点 7 处去留**：
- C1 service_collab.py:589 —— 保留（人话）
- C2 service_squad.py:1401 `[squad-activity] outcome=..` —— 改 activity `squad_evaluated{outcome,reason}`
  （注意 service_work_task_progress.py:368 recent_activity 读评论 → 改查 activity）
- C3 service_work_task.py:1213 blocked 自动评论 —— **删除**
- C4 task_runtime_worker.py:558 / C6 task_service.py:3557 / C7 nodes_service.py:2577 ——
  **三处 task_id 用会话 id（mc_tasks.id），任务动态流永远查不到（死行）** → 删除或修 key→task.issue_id
- C5 task_service.py:2985 运行期失败评论 —— 保留（唯一带完整原因+下一步）

**迁移回填**（幂等 SQL，A2 模板 + 交叉核对修正）：
- 每任务补 created（`NOT EXISTS (action='created')` 幂等）；
- **⚠️ reviews 双写互斥必须钉死（三选一，本方案选 (a)+(c)）**：transition(:1042-1047)、
  派发开工(:1494-1502)、squad 受理(service_squad.py:1002-1010) 三处仍在 append reviews，
  而 boot 迁移（database.py:324-334 家族惯例）会重放 →
  **(a) 三处停止 append reviews**（活动只进 activity 表）；
  **(c) 迁移加唯一去重键** `UNIQUE(task_id, action, details->>'from', details->>'to', created_at)`
  或迁移前 `NOT EXISTS` 同 (from,to,created_at) 近似行。二者同做，双保险。
- **⚠️ reviews.at 时区**：新写入是 aware(+00:00)，但**存量旧值可能 naive** → `::timestamptz` 会按 +8 偏；
  迁移用 `(CASE WHEN r->>'at' ~ '[+-][0-9]{2}:[0-9]{2}$' THEN (r->>'at')::timestamptz
  ELSE ((r->>'at')::timestamp AT TIME ZONE 'UTC') END)`。
- **⚠️ 存量 C3 清洗**：迁移顺带 `DELETE FROM mc_work_task_comment WHERE author_id='task-transition'
  AND body LIKE '%已置为「已阻塞」%'`（否则与迁移出的 status_changed 重复展示）。
- 回填 `created` 行的 actor：`created_by` 非空且能在 agents.mcp_user_id 反查到 → agent，否则 member。
**API**：`GET /api/v1/users/collab/tasks/{task_id}/activities`，响应水合 `actor_name` 与
`details.to_name`（multica 同口径，前端缺名字退化截断 id）。
**actor 解析**：transition 里 agent 会话 actor 被归一属主（:1023-1024）——activity 要另从 token 解真实
agent_id（复用 P0-1 helper）。

### P0-3b 读侧全量修正（交叉核对新增）
- **progress 页**（service_work_task_progress.py:366-415）：现只读 TaskComment → 必须**合并 comments+activity**
  两源（recent_activity 与 last_activity_at:376-381 都两源合一），否则人话评论消失 / squad 动态挪走后空白。
- **worktask.get**（agent 读历史）目前只透传 custom_props.reviews → 补 activities。
- **inbox-page.tsx:364** 走 TaskCommentList，组件自拉 activities 后自动获得（前提：组件内部拉取，不是 prop）。
- **测试必须同步改**：
  - test_work_task_service_fixes.py:822（断言 C3 blocked 评论文本 —— 删除必挂）
  - test_work_task_progress_endpoint.py:279-300（recent_activity 读 squad-activity 评论 —— 必挂）
  - test_inbox_multica_alignment.py:153-167（reviews 恰一次断言 —— 必挂）
  - 新增：test_collab_service.py 表集合断言、迁移幂等测试、no-op 流转拒绝测试

### P0-4 create 路径补充（交叉核对新增）
activity 插入同样要**显式 created_at=datetime.now(timezone.utc)**（同评论 create 陷阱，遗漏 11）。
- 统一 helper `iso_utc(dt)`（naive→replace(tzinfo=UTC).isoformat()）+ 替换全部 naive `.isoformat()` 点：
  service_collab.py:943/1051/1066/1076、service_squad.py:258-259、service_work_task_progress.py:222-223/237/271-273/396/413、
  models_work_task_wakeup.py:178/181/182、task_service.py:5698、service_version.py:322-323、note_service.py:22-23、notify_service.py:125-191。
- **create 路径陷阱**：create() 后实例内存 created_at 是 naive **本地**(+8)（asyncpg INSERT RETURNING 不回该列），
  不能只套 helper（会反偏 +8）→ add_comment/add_deliverable/add_relation 显式传 `created_at=datetime.now(timezone.utc)`
  （auto_now_add 不覆盖显式非 None 值）或返回前重查。
- 同源隐患顺带修：task_service._utcnow()（:455-457）是 naive UTC，写 timestamptz 经 asyncpg 按 +8 编码 →
  mc_tasks.updated_at 落库提前 8h；统一改 aware。
- 新 activity 表列 TIMESTAMPTZ，序列化同样走 helper。
- 前端：**零改动**（带后缀即正确）；附带修好动态流 naive/aware 混排的排序错乱。

### P0-5 跳转轨重做（修 #6；A4/A5 定稿）
- 结构：`sticky top-1/2 -translate-y-1/2 self-start` + 内层 `flex max-h-full flex-col justify-center
  overflow-hidden` + 刻度 `basis-3 min-h-1 shrink`（三处调用方都在 overflow-auto 容器内，不重构页面）。
- **每个动态一个点（含 activity）——用户明确要求，偏离 multica（它 activity 不生成 tick）**。
- hover：radix Tooltip（@/components/ui/tooltip 已存在），局部 `TooltipProvider delayDuration={150}`、
  `side="left"`，删 title attr，aria-label 放真实摘要。
- 点击：scrollIntoView 保留，但**修既有缺陷**——目标在折叠块内先展开再滚。
- 视觉分级：member/系统=前景/muted 点、agent=主色点。
- （交叉核对低优先级项）squad_evaluated 的 no_action 默认折叠或不生成 tick（multica no_action 零痕迹）；
  前端 LOCAL_TRANSITIONS（work-task-detail-page.tsx:1399-1402）缺 blocked→done 边，顺手补。

### P0-6 提示词（修 #5；引 multica 原文语义）
`_TASK_COLLAB_PROTOCOL` 增：
- `in_review` = 等人验收，**验收是人做的**：绝不 @ 其他智能体/owner 来验收你的工作
- 不发确认/收到类评论；无事可做静默退出（multica：exiting silently = posting NO comment at all）
- 一个里程碑一条评论；禁止近重复评论
- blocked 即停：后续触发不复测同一障碍、不重复评论/流转
- 禁止 no-op 流转（目标=当前状态）
`_SQUAD_PROTOCOL` 增：
- squad activity IS the record；no_action = 完全不发评论
- 一轮一评；只在需要对方做事时才 @

### 明确不做
- 评论 @ 唤醒的语义去重代码闸（multica 亦无，靠协议 + 现有 wakeup loop guard）
- mention 语法改版（@agent:<id> + 前端徽章已闭环；multica 的 mention:// 链接转纯文本徽章，我们已有等价物）
- Tortoise use_tz=True 全局切换（6 个 naive 列会 DataError + naive/aware 比较 TypeError）

## 实施顺序
1. 后端：P0-1（collab）→ P0-2 → P0-3（表+写入+迁移+API）→ P0-4 → P0-6
2. 前端：P0-5 + 动态流接 activities（A5 清单：collabClient.ts / task-collab-panel.tsx /
   work-task-detail-page.tsx，约 150 行；收件箱页顺带获得）
3. **部署顺序必须后端先行**（前端删 reviews prop 后后端未上线则状态轨迹消失）
4. P1（同 helper 收口其余 principal 读点）单独一批验证

## 验收清单
1. 新任务全流程（创建→派发→in_progress→blocked→恢复→in_review）：动态流每个事实恰好一条，
   开头有 created/assignee_changed，且 agent 的 in_progress→in_review（issue-workflow 路径）也有记录
2. agent 评论显示智能体名 + Bot 徽章；「超级管理员」不再出现在 agent 评论上
3. 所有动态时间无 8h 偏差，混排排序正确
4. blocked→blocked / 任意 same-status 流转被拒
5. 确认类连环评论不再发生（提示词生效）
6. 跳转轨右缘垂直居中、不截断、hover 有摘要、折叠区可跳
7. tsc 0 错误 + 相关 pytest 全绿（含 test_collab_service 新表断言、迁移幂等）
---

## 落地记录（2026-11-23 实施）

### 新增文件
- `user_platform/agent_identity.py` — principal/identity 票 → agent id 收口
  （`agent_id_for_principal` / `current_agent_id` / `agent_id_for_session`）。
- `user_platform/service_task_activity.py` — activity 表读写 + `iso_utc` helper
  （`record_activity` best-effort / `list_activities` / `activity_dict`）。
- `user-frontend/src/utils/attachments.ts`（上一轮）— 图片上传共用。

### 后端改动（file → 做了什么）
- `models_collab.py`：DDL 加 `mc_work_task_activity`（+2 索引）；新增 `TaskActivity` 模型；`__all__` 导出。
- `database.py`：`_migrate_work_task_activity()`（created 回填 / reviews→status_changed 去重回填 /
  清理存量 task-transition 死评论），挂在 `_migrate_task_bootstrap` 之后。
- `service_work_task.py`：transition 落 `status_changed`（有无 reason 都写；actor 优先真实 agent）；
  删除 blocked 自动评论；create 落 `created`；update 改派落 `assignee_changed`；
  mark_duplicate 加终态拒绝 + `status_changed`+双向 `duplicate_marked`+lifecycle retire；
  `_mark_dispatch_started_in_progress` 改落 activity；delete 连 activity 一并删。
- `service_squad.py`：`_mark_accepted_in_progress` 改落 activity；`squad.activity` 从系统评论改
  `squad_evaluated` activity；`_resolve_caller_identity` principal 票反查 agent（不再恒 forbidden）。
- `mcp_runtime/builtin_plugins/issue_workflow_plugin.py`：`_WorkTaskIssue.save` 补 version/updated_at
  + 落 `status_changed`（此前 agent 交付完全无痕迹）。
- `collab_methods.py`：`_resolve_author` principal 票反查 agent + `source_session_id` 兜底。
- `service_collab.py`：评论/产物/关系序列化走 `iso_utc`（修 8h）；create 显式 aware created_at；
  新增 `list_activities`（+`_hydrate_activity_names` 批量水合名）；产物落 `deliverable_added`；新路由。
- `routes_collab.py`：`GET /tasks/{id}/activities`。
- `task_runtime_worker.py` / `task_service.py` / `nodes_service.py`：node-wait/recovered 从「会话 id
  当 task_id 的死评论」改为 activity（key=issue_id）。
- `service_work_task_progress.py`：recent_activity / last_activity_at 两源合并（comments+activity）；
  `_iso` 补时区；activity→人话摘要。
- `models_work_task.py`：`can_transition` 加 `current == to → False`（no-op 拒绝）。

### 提示词
- `agent_dispatch._TASK_COLLAB_PROTOCOL`：补「不发确认类评论/静默退出/一轮一评/blocked 即停/
  in_review 是人验收、绝不 @ 他人验收/禁止 no-op 流转」。
- `service_squad._SQUAD_PROTOCOL`：补 15/16/17 条（no_action=零评论 / 一轮一评 + 只在需要对方做事才 @ /
  in_review 是人验收 + no-op 拒绝）。

### 前端
- `api/collabClient.ts`：`TaskActivity` 类型 + `listActivities`。
- `components/collab/task-collab-panel.tsx`：删 reviews prop/TaskReviewEntry；自拉 activities 独立
  effect（404 静默）；`renderActivity`（activity→图标+文案，未知 action 不丢行）；时间线合并
  comment+activity；跳转轨重做（`sticky top-1/2 -translate-y-1/2` + 内层 justify-center + 刻度可收缩
  不截断 + Tooltip 摘要 + 折叠区先展开再滚）。
- `pages/.../work-task-detail-page.tsx`：删 ReviewEntry/extractReviews/两处 reviews 传参；
  LOCAL_TRANSITIONS 补 blocked→done。

### 测试
- 改 `test_work_task_service_fixes.py::test_blocked_transition_writes_system_comment`（断言 activity）；
  `test_inbox_multica_alignment.py`（fixture 加 models_collab；受理流转断言改 activity；协议文案断言对齐）。
- 82 passed（collab/worktask/wakeup/inbox/progress）。基线与本次无关的存量失败：
  test_task_runtime_dispatch 3 个、test_squad_member_roles/project_access 6 个（HEAD 同样失败）。
- `tsc --noEmit` 0 错误。
