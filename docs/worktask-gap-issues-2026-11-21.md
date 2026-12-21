# 任务域(WorkTask)问题记录 — 2026-11-21

**状态更新（2026-11-21 Wave 1 已落地）**：
- ✅ B1（执行记录不是新的）：`dispatch_existing` 接入 `_find_active_issue_session` 去重（命中投递内容返回 deduped，投递失败放行新建）；回归测试 test_dispatch_existing_dedupes_to_active_session / _deliver_failure_falls_through。
- ✅ A3/会话串号（session_ids 交叉污染）：三处调用方（service_collab @mention、service_work_task_wakeup _route_fire、service_squad _dispatch_to_leader）deduped 不再 attach/回写 system_dispatch；`tests/test_agent_dispatch_delivery.py` 的存量 mock 也顺手对齐元组签名（3 个存量失败修好）。
- ✅ B3（blocked→done 卡死）：TASK_TRANSITIONS 补 `("blocked","done")` 边。
- ✅ B3（blocked 不通知）：transition 内对 to∈(in_review,blocked) 直调 activity_notify（与 lifecycle notify_blocked 节点共用 dedupe_key 防双发）；回归测试 test_blocked_transition_notifies_subscribers / test_blocked_to_done_transition_allowed。
- ✅ C6 部分（member_failed 记账+类型）：_route_fire 加 `failed` 开关——member_failed 走 `collab.task_failed`（run 组 + action_required），正常收口保持 status_changed；收件箱 `_inbox_group` 加 run 组；activity_notify/_notify_subscribers severity 全链打通。
- ⏳ 未动（Wave 2/3）：~~blocked 强制评论~~✅、~~失败自动落任务评论~~✅、~~SOP 裁决合同~~✅、~~评论 parent_id 接话~~✅、~~时间窗改状态驱动~~✅、~~advisory lock~~✅、~~UI 三件~~✅（见下）。

**Wave 2/3 追加落地（同日第二批）**：
- ✅ **评论线程**：`mc_work_task_comment` 加 `parent_id`/`root_id`/`source_session_id` 三列（DDL 幂等补列 + database.py boot 接线）；add_comment 支持 parent_id（校验存在+同任务）、回复继承 root；**agent 回复服务端兜底接话**（source 会话的 trigger_comment_id → 最近一条用户评论，对齐 multica TriggerCommentID）；@mention 派发时把触发评论 id 盖进新建会话 config_snapshot；REST/MCP/前端 client 三层打通；前端 TaskCommentList 按 root 分组渲染楼中楼。
- ✅ **/note 纯记录**：首 token /note 不进订阅者流、不派发、不触发规则（短路兜底块，防 fallback 重新追加 assignee）。
- ✅ **mention 解析跳代码块**：parse_mentions 先抠掉 ``` 围栏与行内 code 再扫。
- ✅ **逐目标触发回执**：add_comment 返回 trigger_receipts [{type,id,status,reason}]。
- ✅ **失败自动落任务评论**：_block_work_task_on_runtime_failure 置 blocked 后补 system 评论（原因+下一步建议，author=task-runtime）。
- ✅ **SOP 裁决合同**：_SQUAD_PROTOCOL 追加 12/13/14 条——member_failed 三选一决策（transient 重派≤1 次/能力缺口换人/永久转 blocked+评论 @人）、派发被拒不静默重试、mention 必须用 @agent:<id> token（禁"@智能体"泛称）。
- ✅ **时间窗改状态驱动**：_find_active_issue_session 两段查询加 `(processing AND runtime_stage='running') OR updated_at > now()-窗口`——真在跑的会话不再被 3h 窗误放行新建（token 互踩复活）。
- ✅ **跨进程互斥**：start_agent_brief 持锁段升级 PG advisory lock（hashtext('agent_dispatch:{agent_id}')），进程内 asyncio 锁保留为第一层；锁内逻辑拆 _dispatch_inner。
- ✅ **UI（执行记录+头像）**：AgentAvatar 组件（图片 URL/lucide 预设/首字母三级回退，预设表与 agent-detail 同款）；执行记录行与子任务行执行人替换写死 Bot 图标；执行记录行时间改相对+Tooltip 绝对（列表保留相对时间不显示创建时间——用户要求"不显示创建时间在列表"）；useSessionSummaries 带 agentIcon。
- ✅ **评论线程 UI**：TaskCommentList 按 root_id 分组，回复缩进平铺渲染在顶楼下（智能体接话可见）。

**新增回归测试**：评论线程继承/非法 parent、/note 跳派发、代码块 mention 跳过、agent 兜底接话、blocked→done、blocked 必达通知、dispatch_existing 去重命中/投递失败放行；存量 stale_window 测试对齐元组返回+状态驱动断言。**193 passed**（4 个失败全部为存量基线，stash 验证）。前端 tsc 0 错。

**Wave 2/3 仍未做**（记录备查）：发送前触发预览端点、thread resolve/折叠、steer、WS 实时化、子任务行内 StatusPicker/孙任务进度环、时间线合流（reviews 并入评论流）、深链锚点、审批"通过/打回"按钮（现有 StatusPicker 可用但无审批语义）、run 行化（attempt/血统列）、session_ids 派生化。
- 存量基线失败（非本次引入，stash 验证）：test_task_turn_watchdog::test_reap_closes_out_stale_in_flight_turns、test_inbox_multica_alignment 2 条（squad protocol 文案断言/fake_load 缺 internal 参数）、test_squad_dispatch_session_writeback 1 条（同 fake_load internal）。

## A. TASK-010 实跑暴露的问题

1. **TASK-013 环境 provision 失败 → 派发终态拒绝**：环境 `code-archaeologist`(worktree) 节点侧 clone ICard.git 失败，`provision_state=failed`，任务 blocked；`provision_error` 被截断（只剩 "faile"），无 waitable 自动重试，只能人工去环境页重试。
2. **TASK-011 blocked 无失败记录**：子任务 `status=blocked` 但 `custom_props.system_dispatch` 无 `last_error`，谁置的、为什么，无据可查；`mc_task_events` 里 4 个任务**零事件**，审计链路空。
3. **子任务 session_ids 混入 leader 会话**：TASK-011 的 `session_ids` 里出现父任务 leader 的会话 29c9ce96，会话归属串了。
4. **leader 会话状态双口径矛盾**：会话 `status=processing` 但 `runtime_stage=idle`（"轮次已结束，等待下一条消息"），页面永远"处理中"。
5. **TASK-012 in_review 无人验收**：leader 已收轮（idle），子任务自己流转到 in_review 后悬着，confirmed_by/confirmed_at 空。
6. **任务结构太薄**：无 acceptance_criteria、无 due_date、描述一句话，探索类任务无验收标准。

## B. 用户提出的六个问题（第一轮）

1. 子任务 blocked 应唤醒智能体时，执行记录不是一条新的（新建会话而非延续，定位困难）。
2. 子任务列表点击交互：左侧点击应跳到子任务需求；右侧执行者 hover/点击应显示对应智能体、点击打开智能体详情弹框。现状：点击=SubtaskPeekDialog 弹框，行内智能体只是静态图标+tooltip。
3. 子任务 blocked 后管理员不做审批不做处理就直接 block 了，且 blocked **不增加评论**（谁都不知情）。
4. 子任务的审批不在主任务页面显示，要打开对应子任务才能看到。
5. 评论 @智能体问题：agent 输出"@智能体"这种中文泛称文字（不是 `@agent:<id>` token），渲染不成徽章也不触发派发；"批量关联"与"新评审"两类动作没区分——应参考 multica：需要 @ 谁就走 @ 人，需要关联批量就在对应评论下接话。
6. 管理者（主任务/队长）不应只会派活：子任务异常时必须做决策——方向问题引导换思路重派；需要用户确认时建评论等人。现在是出问题就卡住。

## C. 第二轮细化（四点）

1. 管理者决策：multica 队长是评审裁决者（approve/approve-na/reject/blocked 四值，基于证据），异常三选一（引导换思路/换人/升级给人）；每轮唤醒强制输出裁决并落 squad.activity 动态。我们 SOP 无裁决职责。
2. 执行记录要让用户看懂"从头到尾怎么做的"：唤醒应延续会话（少而清晰）+ 时间线视图（评论/状态变更/评估动态/run 结果同一条时间线）。
3. 执行记录列表**不显示创建时间**；智能体 icon 应跟随智能体自己的头像，不是写死的通用 Bot 图标（work-task-detail-page.tsx:599-607）。
4. 用户评论下智能体应"接话"（关联），不能新起一条：`mc_work_task_comment` 表无 parent/root 关联字段，结构上就做不到楼中楼。

## D. 已确认的代码事实（第一轮审计）

- blocked 三条写入路径：状态机 transition（service_work_task.py:974）/ 运行期失败回写（task_service.py:2915）/ leader SOP 指令；**均不通知管理员、不强制评论**。
- blocked 非终态，不触发子任务终态唤醒；唤醒新建会话（dispatch_existing→create_task→attach_session），去重只覆盖 @mention 路径（_find_active_issue_session）。
- 主任务详情页无子任务审批聚合；reviews 纯轨迹（custom_props.reviews）无动作按钮。
- 评论解析只认 `@agent:<id>`/`@member:<uuid>` token（task-collab-panel.tsx:196；service_collab.py:415）；评论表无 actions 字段、无 parent/root 字段。
- leader SOP = service_squad.py `_SQUAD_PROTOCOL`（160-204 行），仅"缺输入→blocked+评论"一条异常约定；member_failed 看门狗唤醒消息里藏了"重派/降级/终止"决策文案（service_work_task_wakeup.py:887-893），SOP 文本无对应。

## E. multica/MonkeyCode 对比资料

- 本地研究文档：docs/multica-node-research.md、docs/page-redesign-multica.md、docs/refactor/13-artifacts-comments.md、docs/refactor/07-squad.md、docs/delivery-squads/README.md
- **源码：D:/code/multica（github.com/multica-ai/multica 已 shallow clone：Go 后端 server/internal/，Next.js 前端 apps/web/src/features）** —— 细节级差距评估以此为权威，不以二手文档为准。注意：multica ≠ MonkeyCode，别再跑偏。

## F. 待办的细节级评估（每点要源码级结论，不要上层泛泛）

评估维度清单：评论线程与 mention 解析/去重；派发去重与会话延续窗口；blocked 传播/通知/评论强制；唤醒规则引擎（kind/冷却/链指纹）；状态机与审批动作/收件箱分组；执行记录(run)与时间线聚合；任务详情/子任务列表/图标等 UI 细节；队长 SOP 与 multica skill 文本逐条对照。
