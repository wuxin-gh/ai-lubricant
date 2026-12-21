# 任务域×multica 细节级差距评估 — 2026-11-21

对比基准：multica 真源码 `D:/code/multica`（github.com/multica-ai/multica，Go 后端 server/internal/ + Next.js 前端 packages/views + apps/web）。
我方：D:/code/ai-lubricant。五个维度并行深挖，每条结论双侧 file:line 取证。问题清单见 `worktask-gap-issues-2026-11-21.md`。

## 一、评论 / @mention / 线程

**multica 事实**
- 评论 `CommentResponse`（server/internal/handler/comment.go:28-98）：有 `parent_id`（存被回复那条，深度不设限，递归 CTE 读 :337-345）；`trigger_outcomes`（:89）、`source_task_id`（服务端中间件盖章不可伪造 :1749-1828）、`quick_action_id`、reactions、attachments、墓碑删除（:44-48）。
- mention 以 markdown 链接 `[@Label](mention://type/id)` 内联存储，无独立字段（util/mention.go:20-30）；goldmark AST 解析，**代码块/行内 code 内不触发**（:50-91）、按 type:id 去重（:82-86）、label 必须有可见文本（:150-167）；type ∈ member|agent|squad|issue|all。
- 触发（computeCommentAgentTriggers comment.go:2693-2787）：每 mention 一个 trigger 逐个 enqueue；同执行 agent 合并 run 但每 mention 独立 outcome（:3152-3161, 2267-2293）；member 互 @ 静默（:2730-2732）；`/note` 前缀永不触发（:1985-1998）。
- **agent 接话机制**：任务表 `TriggerCommentID`——评论触发的 run 产出的 agent 评论被**服务端强制 parent_id=触发评论**（taskCoversReplyParent :1643-1657 + 409 校验 :1786-1813，错误信息告诉 agent 该设什么 parent）。
- 去重：`(issue_id, agent_id)` pending 唯一槽 + 重复评论合并进 pending run（mergeCommentIntoPendingTask :2434-2508，bounded retry :2147-2258）。
- 发送前预览 `PreviewCommentTriggers`（:1542-1630）；响应带逐目标 trigger_outcomes（queued/coalesced/deferred/blocked+reason，:105-110）。
- steer：评论可注入运行中 turn（:1444-1454）而非起新 run。

**我方现状**
- `mc_work_task_comment` 无 parent_id/线程（models_collab.py:163-179），平铺（service_collab.py:562-568）。
- 双通道 mention：正文正则 + 前端 mentions 数组存 JSONB（models_collab.py:112; service_collab.py:415-423）；裸正则**代码块内 @token 也会触发**；无 squad/issue/all 类型。
- _dispatch_mentions（service_collab.py:342-382）循环逐个起独立会话；无 pending 去重、无预览、无逐目标回执（只回聚合计数）。
- agent 回复与触发评论无关联；`_dispatch_agent_mention`（:284-339）起独立简报会话不产评论。

**补齐最小清单**
1. 评论表加 `parent_id`（+可选 root_id 冗余）；list_comments 支持 thread/roots_only 读模式。
2. 加 `source_task_id`（agent 评论盖章）+ 触发评论强制 parent_id（服务端校验）。
3. mention 解析跳过代码块；type 加 squad（映射 leader 路由）。
4. add_comment 响应改 per-target `{type,id,status,reason}`；同 (task,agent) 有在途会话时记 coalesced 不再起会话。
5. 派发加 (task_id, agent_id) pending 去重合并。
6. `POST .../comments/preview-triggers` 预览端点。
7. `/note` 前缀跳过派发。
8. mentions 数组一致性校验（id 必须存在）。
9. （可选）thread resolve/折叠。

## 二、派发 / 会话延续 / 执行记录(run)

**multica 事实**
- run = `agent_task_queue` 行（001_init.up.sql:127-141），status 8 值枚举；列：session_id/work_dir（020 迁移，跨 run --resume）、attempt/max_attempts(默认2)/parent_task_id/failure_reason（055）、retry_of_task_id≠rerun_of_task_id 血统分离（184 迁移 + models.go:172-174）、trigger_summary（061）、head_sha 去重（TEN-356）。
- 执行记录接口 `GET /issues/{id}/tasks` 全历史新在前（ListTasksByIssue agent.sql:2760-2763）+ active 过滤 + subtree + usage 批量 hydrate（daemon.go:6440-6653, 6632-6638）。
- retry：永远新建 child 行（同事务预计算 CreateRetryTask，task.go:5319-5390; agent.sql:532-608），attempt+1/继承 session+workdir（毒化集合 resumeUnsafeFailureReason task.go:5789-5858 判定）；自动 retry（白名单原因+预算+退避 fire_at）与手动 rerun（rerun_of_task_id + 只清 queued/dispatched）分离。
- 并跑防：DB 部分唯一索引 + ON CONFLICT DO NOTHING（452 迁移; agent.sql:601-604）+ 应用层 hasPendingRun 预检（issue_trigger.go:242-253，head_sha 同值才算重复）+ 撞索引 coalesce 兄弟 run（task.go:1539-1544）+ owner-fence 锁。
- 每条触发路径（assign/status/comment/mention/wakeup/rerun）都过同一 pending 判定或唯一索引。
- wakeup：FindPendingWakeupTask 合并证据不新建（issue_wakeup_system.go:611-635）+ 每小时 12 次限流自动 pause（issue_wakeup.go:1317-1328）。

**我方现状**
- 去重仅 `start_agent_brief` 的 `_find_active_issue_session`（agent_dispatch.py:141-203）：状态 (pending,processing) + 3h **时间**窗 + 两段查询（同任务精确段+同 agent 全局放宽段）；互斥=进程内 asyncio 锁（:41-62，多进程失效，advisory lock 未做）。
- **blocked 唤醒 / dispatch_existing 裸奔**：decide_dispatch 只看 assignee/status（service_work_task.py:1636-1666），不查在途会话；改派回同 agent 造双会话（token 互踩）。
- **session_ids 交叉污染写入点**（=TASK-011 混入 leader 会话根因）：`start_agent_brief` 返回 deduped（命中**别任务**的在途会话）时，调用方 service_collab.py:316-330 / service_work_task_wakeup.py:1005-1011 / service_squad.py:895-902 不分 action 无条件 attach 到当前任务。
- 双口径：mc_tasks.status（processing 不回退）与 runtime_stage（idle）前端合成 processing_idle（work-task-detail-page.tsx:1421-1425）。
- session_ids 无脑追加只增不减（attach_session service_work_task.py:1334-1369），详情页不排序不按 issue 过滤（:907）；与 mc_tasks.issue_id 双写双读（models_task.py:118-121 注释自认漂移源）。
- member_failed 绕过全部防环守卫（`_ = triggered_by` wakeup.py:900），父任务行级无防抖。

**补齐最小清单（按风险排序）**
1. 执行记录读侧按 mc_tasks.issue_id 过滤（纯读修复）。
2. deduped 不 attach：调用方仅 action=="start_session" 且为本任务新建才 attach。
3. dispatch_existing 接入 _find_active_issue_session（decide_dispatch 后、create_task 前）。
4. 3h 时间窗改状态驱动（processing+runtime_stage=running 不设窗；窗口只用于 pending 无心跳放行）。
5. 跨进程互斥：pg_advisory_xact_lock(hashtext('agent_dispatch:'||agent_id))。
6. member_failed 记账（冷却/当日上限/pending_fire）。
7. （中期）run 行化：attempt/parent_session_id/trigger_kind/failure_reason 列 + 聚合执行记录端点，删前端 N+1 与 processing_idle 合成。
8. （中期）session_ids 改由 issue_id 反查派生，降级为缓存。

## 三、唤醒 / blocked / 审批 / 收件箱

**multica 事实**
- 状态机无边表，三层校验：目标可解析 + workflow 成员校验（issueworkflow.go:698-703）+ agent 竞态守卫（:663-684）。blocked 属 started，是 workflow 固定尾列（:59-62），**可 handoff**（:89-97），NextStatus 推进时跳过 blocked 列。
- **blocked→done 在 multica 合法**（workflow 成员模型）——我方显式边表缺这条边（models_work_task.py:145-163），审批人被卡死必须绕行。
- blocked 通知 = handoff 判定（started 且≠in_progress 即 handoff）→ status_changed 必达订阅者（notification_listeners.go:77-113, 265-272）。服务端**不强制** reason/评论（handler/issue.go:3760-3818 无 reason 字段）；「blocked 后 comment why」是 agent brief 指令（issueworkflow.go:884-890）+ 前端 handoff 确认弹窗（run-confirm-gate.ts:47-100）。
- **run 失败自动落 system 评论**（task.go:6595, 8087-8130）；delegated 失败穷尽落专门评论（:7014-7031）。
- 通知类型注册表（inbox/registry.go:35-64）：task_failed（agent_activity 组，可静音但穷尽通知 IgnorePreferences 绕过 task.go:7056-7073）、app_action_requested（恒投递，"agent 停下等人"）、children_done 恒投递、mentioned 独立于 comments（静音评论不静音点名）。
- 防环：receipt 幂等合并（wakeup.sql:146-149）+ 链回溯同规则≥2 判环 pause（issue_wakeup_activity.go:137-191）+ 小时限 12 + 人的动作重置链 + 平台暂停列表接口（handler/issue_wakeup.go:476-500）。
- 分组：服务端偏好组（registry）+ 前端七组 mention/comment/assign/review/change/run/system（filters.ts:26-59）+ 按 issue 合并行（group.ts）+ severity=action_required。
- 审批：无专属权限（workflow 校验即可）；done 由人设是 brief 约定（issueworkflow.go:874）；**父 issue 页子任务行内嵌 StatusPicker 可直接改 child 状态**（issue-detail.tsx:935-1022）；收件箱 mark-done 按钮（:3860-3876）；app 请求卡 approve/reject+reason（app-requests.tsx:229-257）。

**我方现状**
- transition 全程不调 activity_notify；blocked 通知完全依赖 lifecycle run 存活（wake_lifecycle→notify_blocked 节点 system_workflows.py:123-130,154）——run 死/超时收口后 blocked **静默**。
- reviews 仅显式传 reason 才记（service_work_task.py:1032-1037），无强制；无失败自动评论对应物。
- 顶层任务失败不进 collab inbox（task_service.py:3221-3240 只走外发）；member_failed 误用 collab.status_changed 进 status 组（wakeup.py:1043-1052）。
- `_inbox_group`（service_collab.py:833-845）只有 5 组+other，无 run/review 组、无 severity、无按 issue 合并。
- confirmed_by 有字段无语义；agent 可经 MCP worktask.transition 直设 done 无守卫（can_transition 不看身份）。
- 防环：链指纹第 3 次/日限 20/冷却 300s（wakeup.py:91-93,18-58），无小时限、无暂停列表查询面。

**补齐最小清单**
1. TASK_TRANSITIONS 补 `("blocked","done")`（1 行）。
2. transition 内对 to∈(in_review,blocked) 直调 activity_notify（与 lifecycle notify 节点共用 dedupe_key 防双发）。
3. 新增 task_failed 通知类型（action_required）；member_failed 改用该类型+正确标题。
4. 失败/收口路径自动落 system 评论（复用 add_comment author_type="system"）。
5. _inbox_group 加 run/review 组 + severity 筛选；前端 GROUP_META 同步。
6. 审批最小语义：agent 直设 done 加守卫（from=in_review 且 actor 为人）；前端 in_review 时渲染「通过/打回」两键；confirmed_by/confirmed_at 展示。
7. （可选）暂停规则查询面 GET /work-tasks/{id}/wakeups?scope=paused。

## 四、队长决策机制

**multica 事实**
- leader 系统简报硬编码 squadOperatingProtocolHeader（handler/squad_briefing.go:34-95），每次 claim 注入（:280-297）。
- **每轮强制裁决记录**：`squad activity <issue> <outcome> --reason`，outcome ∈ action|no_action|failed（:63-77），"mandatory on every turn"；调用失败降级为留评论（:73-77）。
- **输出合同校验**：受管会话 leader 必须以 `OUTCOME: action|no_action|failed` + REASON 收尾；"报 action 却无派发评论"判 failed（qoderruntime/leader.go:34-42, 86-88）。
- 派发被拒逐 target 回传 reason_code（如 target_unavailable/runtime_offline），并警告"别对同一对象重复派发"（leader.go:131-146; dispatch/reason.go:17-101）。
- 失败分类学 30+ canonical reason（pkg/taskfailure/failure.go:59-296）；agent_blocked 定义为"agent 有意等人，非系统错误"（:109-112）。
- 自动重试：白名单原因（runtime_offline/timeout/provider_network/... task.go:5724-5730）+ max_attempts 默认 2 + 重试**续会话**；重试耗尽=failed+精确 reason 进收件箱，**系统不自动 @人**——升级由 brief 职责（escalate to human reporter :85-89）承担。
- 中途纠偏 `--steer <run-id>`（squad_briefing.go:228-236），仅限 can_supplement 的 run。
- 状态所有权：owner-leader 拥有父任务状态（in_review 可设，done 留给人，:114-123）；workflow 进入状态可自动 handoff 给 project_lead/creator（issueworkflow.go:37-44）。
- **没有** leader 对子产物的显式 approve/reject API——靠每轮 activity + 状态机 done 只人能设 + reason_code 三硬点。

**我方现状**
- _SQUAD_PROTOCOL（service_squad.py:160-204）只有 9 条派活纪律+1 条"缺输入→blocked"；无每轮裁决记录、无输出校验、无 reason 分类、无重试预算、无 steer。
- member_failed 唤醒消息文案"请检查并决定重派/降级/终止"（wakeup.py:890-893）——纯提示词，裁决全靠 leader 自由发挥。

**补齐最小清单**
1. _SQUAD_PROTOCOL 追加：每轮必落 squad.activity（outcome 三值枚举，失败降级为评论）；member_failed 三选一（瞬态→重派≤N 次/能力缺口→换人/永久→升级给人引用 reason 原文）；派发被拒在评论里报 reason_code 不静默重试。
2. 失败原因结构化：子任务 failure_reason 枚举（timeout/session_dead/agent_error.*/runtime_offline/blocked）；wakeup 消息带结构化 reason_code 字段。
3. attempt/max_attempts 列（默认 2，1=禁用）+ retry_fire_at + retry_session_id（续跑）。
4. squad.activity 落表（task_id/outcome/reason/turn_id）+ 回合结束校验"有活动记录或至少一条评论"。

## 五、任务页 UI

**multica 事实**
- 详情页 ResizablePanelGroup 双栏（issue-detail.tsx:4706-4731）；左栏 Breadcrumb（agent-working chip :3852）→标题→父行→描述→子任务区（:4230-4350）→Activity 时间线→sticky 评论框；右栏 section 化属性+execution_log。
- 子任务行 = AppLink **整页跳转**（:1045-1048）+ 行内 StatusPicker/AssigneePicker/DueDatePicker（:1029,1126,1106）+ 孙任务进度环（:1092-1103）+ 字段显示开关 popover（:1169-1239）+ stage 分组（:4319-4341）；弹框 peek 仅用于列表层。
- **时间线合流**：useIssueTimeline（use-issue-timeline.ts:93-528）评论+activity+run 同一虚拟化时间线；run 锚定触发评论（comment-runs.ts:51-208）、有回复的 run 替换评论槽位（:242-264）；activity 2 分钟窗合并成块（issue-detail.tsx:2004-2048）、尾部块默认展开截断 8 条；已解决线程折叠 bar。
- run 行（inline-comment-run.tsx:67-200+）：头像+状态 icon+单行活动摘要+步数+Stop+全量 transcript dialog。
- 头像 ActorAvatar（views/common/actor-avatar.tsx:87-180）：avatarUrl→emoji→图标→姓名首字母 fallback 链（ui/actor-avatar.tsx:42-97），hover profile 卡（:166-178）+ presence 点；目录实体 avatar_url 字段（core/workspace/hooks.ts:143-148）；已离开目录显示快照（:140-141）。
- 时间统一相对+Tooltip 绝对（comment-card.tsx:1451-1462）；我方三种口径混用。
- 深链 `#comment-<id>`/`#app-request-<id>` hash + 落点高亮 2.4s（inbox-display.ts:109-116; issue-detail-route.tsx:60-75）。

**我方现状**
- 子任务行点击=弹 SubtaskPeekDialog（work-task-detail-page.tsx:581），行内只读；无 identifier/进度环/行内编辑。
- 状态轨迹(extractReviews :1548-1565)/评论(TaskCommentList 30s 轮询)/执行记录(session_ids 逐个 getUserTask N+1 :1374-1445) 三处分离。
- lucide 裸图标硬切 Bot/UserRound/Users（:599-606），无 avatar_url 消费（MemberInstance 有字段未用）、无 initials/hover/presence。
- 收件箱无深链锚点。
- **我方更好的一点**：状态 picker 对非法流转"灰置不藏"（:1185-1199），multica 无此项。

**补齐最小清单**
A. 子任务行：加 code 列、孙任务进度环、行内 StatusPicker 直改（复用现有）。
B. 动态区合流：reviews 并入评论流成"动作行"，formatActivity 中文句，相对时间+Tooltip 绝对统一三处。
C. 执行记录行：补步数+最后活动摘要一行，失败行显示 reason；列表**去掉创建时间列**（用户要求）。
D. 新建 ActorAvatar 组件（avatar_url→图标→initials），先替换子任务执行人/评论作者/执行记录三处。
E. 评论折叠头头像+相对时间；（可选）resolve 折叠。
F. 深链锚点 #comment-<id> + 高亮。
G. （可选）标题行"进行中"chip。

## 六、综合优先级建议

**Wave 1（低风险 bug 级修复，直接对应 TASK-010 复盘）**
1. 执行记录读侧按 issue 过滤 + deduped 不 attach（修 session_ids 交叉污染）
2. dispatch_existing 接入会话去重（修"执行记录不是一条新的"）
3. TASK_TRANSITIONS 补 blocked→done
4. transition 对 in_review/blocked 直调 activity_notify（修 blocked 静默）
5. member_failed 记账+改 task_failed 类型（修失败进错分组）

**Wave 2（blocked 决策闭环 + 评论线程）**
6. 失败自动落 system 评论 + 新增 task_failed 收件箱类型 + 收件箱分组补 run/review
7. 评论表 parent_id + 触发评论强制 parent（agent 接话）+ mention 解析跳代码块 + per-target 回执
8. _SQUAD_PROTOCOL 追加裁决合同三条 + failure_reason 枚举 + attempt/max_attempts
9. 时间窗改状态驱动 + advisory lock

**Wave 3（UI 对齐）**
10. ActorAvatar 组件 + 三处替换；执行记录行去时间列+真头像
11. 子任务行 code/进度环/行内 StatusPicker；reviews 合流入时间线；深链锚点
12. （中期）run 行化 + session_ids 派生化 + 聚合执行记录端点

**暂不做**（评估后维持）：steer 注入、发送前触发预览端点、WS 实时化、ResizablePanel、批量工具条、thread resolve（依赖 parent_id 先落）。
