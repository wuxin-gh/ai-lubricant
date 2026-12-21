# D4 任务层 WorkTask

> 域：任务=工作单元（净新建）。
> 依赖：无（骨架已建）。

## 1. 现状坐标

- `user_platform/models_work_task.py`：`mc_work_task` 表（四类七态 / `TASK_TRANSITIONS` / `can_transition` / 父子 `parent_task_id` / `stage` / `assignee_type` member|agent|squad / `session_ids`）+ DDL + 已挂启动建表。
- `service_work_task.py`：`decide_dispatch`（assignee+状态→派发决定）/ `evaluate_stage_advance`（stage 推进判定）**纯函数已实现**，DB 落库为骨架抛 NotImplementedError。
- `routes_work_task.py`：路由骨架，前缀 `/api/v1/users/work-tasks`，已挂 main。
- 前端 `work-task-list-page.tsx` / `work-task-detail-page.tsx` 已挂路由 `/work-tasks`，service 空 → 页面报 Not Found。

## 2. 设计要点（必须守住）

- **任务 ≠ 会话**：`mc_work_task`（平台任务）= 工作单元；`mc_tasks`（会会话）= Run。一个任务多次会话。
- **状态机四类七态**：`unstarted(backlog,todo) / started(in_progress,in_review,blocked) / done(done) / closed(cancelled)`。category 决定流程段，行为挂具体状态。内置锁死，自定义归四类。
- **父子子任务**：`parent_task_id` + `stage`（1/2/3 分批）。最早未完成 stage 全 done/cancelled → 父任务收通知；父 assignee 是 agent → 起 leader 会话决定下一批。**父子状态互不影响**。
- **assignee 三态**：member（不产生会话）/ agent（产生 Run）/ squad（leader 路由）。

## 3. 改动清单

1. service DB 落库：create/list/get/transition/dispatch_subtask/advance_stage。
2. **派发**：assignee=agent → 建 `mc_tasks` 会话（provider=该环境编辑器）；assignee=squad → 唤醒 leader；assignee=member → 进收件箱。
3. **stage 唤醒**：最早未完成 stage 全 done/cancelled → 通知父任务；父 assignee 是 agent → 起 leader 会话决定下一批。
4. **人工门** = 状态 `in_review`；打回 = `in_review→in_progress`（带批注）。
5. 前端 **board 先行**：列=状态（四类分组），卡片=标题+assignee+优先级+子任务进度，**拖拽换列=调 transition**；list 同期；table/gantt/swimlane 后置。
6. **Create with agent**：一句话→agent 后台转结构化任务（标题+描述，不擅自加验收标准）+ 手动表单双模式。
7. 详情：左活动流（评论/状态变更/会话记录）+ 右栏（属性/子任务/执行日志/产物）。

## 4. 风险

| 风险 | 级 | 对策 |
|---|---|---|
| 派发与 mc_tasks 会话的耦合边界 | 中 | provider 从环境解析；会话终态回写任务状态 |
| stage 唤醒的死锁（父任务永远等不到） | 中 | 超时回退人手动推进 |
| 与 testing_platform 的 `mc_test_task_run`（环节层）混淆 | 低 | 两层语义已厘清（本表=平台任务层，那表=测试环节层） |

## 5. 验收

- 建任务 → 拖到 in_progress → assignee=agent 自动起会话 → 会话终态回写 → 拖到 in_review → 人打回带批注 → 再 in_progress。
- 子任务 stage 分批：stage1 全 done → 父任务唤醒（父 assignee=agent 则起会话）。
- Create with agent：一句话 → 出结构化任务。

## 6. 分期与工作量

service 落库（2-3d）→ 派发+stage（2-3d）→ board 页（3-4d）→ Create with agent（2d）≈ **9-12 人天**。