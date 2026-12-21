# 提示词纪律与 multica 差异研究（2026-11-23）

三路并行取证：①multica 状态纪律 ②multica 场景纪律 ③我方提示词面全量盘点。
本文先落 ①，②③回来后合并，并给出「最该补」排序与定案。

## 一、multica 状态语义（权威定义，file:line 见文末索引）

7 内置键：backlog / todo / in_progress / in_review / done / blocked / cancelled。
4 分类：unstarted(backlog,todo) / started(in_progress,in_review,blocked) / done(done) / closed(cancelled)。
铁律：「Done is not an intermediate step toward Closed. A status's label does not grant behavior.」

**multica 没有 deferred / ended 这两个 issue 状态**：
- `ended` 只是 wakeup 条件里的别名（= done 或 cancelled）
- `deferred` 是 dispatch/mention 入队结果（backlog 停车 / suppress_run / claim race）

## 二、状态 × 纪律矩阵（multica）

| 状态 | 谁能设 | 该不该设 | 设了触发什么 | 禁止什么 |
|---|---|---|---|---|
| backlog | 人/agent | 预先分配但不启动（唯一"停车"键，custom unstarted 不继承） | 分配进 backlog = dispatch deferred；离开（→非 done/cancelled）才入队唤醒 agent assignee / squad leader | backlog/done/cancelled 永不交接；parent 停 backlog 不醒 |
| todo | 人/agent | 默认起始状态 | **分配即触发**（assignment IS the trigger）；全设 todo 会整链一次入队 | 不可再 @mention 同一 agent（会双跑） |
| in_progress | **agent 自管，不限 assignee** | 产出属于「本 issue 的 ask」时才设（研究/设计/评审都不决定，只看产出是否属于本 issue）；值变化才写 | 方法：中途随时可写，防并发 flapping | 问题/讨论/致谢永不触状态 |
| in_review | agent | 交付了 issue 要的东西、等人验收 | **进入不触发 run**；可作 wakeup 条件 | done 归人；CI 非验收标准；不 @ 他人验收 |
| blocked | agent 设 + 评论 | 缺外部东西才能设 | 设后**仍可评论/改状态，不停止在飞任务** | 解阻塞归人/外部依赖 |
| done | **人类 / PR 自动化** | 成功终态 | PR 全 merge 才自动（目标状态可配）；child done 唤醒 parent assignee | 「done stays human」全局铁律，连 workflow 末步都重申 |
| cancelled | 用户 | 终态决策 | **不停止在飞任务**；duplicate 打标；移到非 cancelled 移除标 | 终态清场 wakeup 且重开不恢复 |

## 三、最有价值的「我们可能缺」清单（状态侧）

1. **no-op 同状态**：multica **静默接受、不触发**（statusChanged=false，写成功不被拒）。我方当前 `can_transition` 同状态**直接报错**——方向相反，待用户定。
2. **done stays human 铁律**、**cancelled 不停止在飞任务**：我方 cancelled 时会 retire lifecycle，语义相反。
3. **in_progress「产出是否属于本 issue 的 ask」判断** + **值变化才写**（防 flapping）：我方无。
4. **分配即触发 / 双跑禁令**：我方仅队长 SOP 有一条，成员/普通 agent 侧无。
5. **失败回滚只认固定 in_progress**（in_review/blocked/custom started 归人/外部依赖，不自动回滚）：我方无此排除。
6. **workflow step 三命令**（Step done / Needs changes / Can't proceed）、step moved 409 不重试、observer 只读边界：我方 issue-workflow 插件无此纪律。
7. **`--no-start` / suppress_run**（改状态不启动 run，与 backlog 停车独立）：我方无。
8. **parent 停 backlog 挂起 + 离开补醒**、child done 唤醒 parent assignee（agent/squad/member 三分）：我方 `subtasks_finished` 只按终态触发，语义较粗。
9. **PR 自动完成**（可配目标状态、仅 PR 事件评估、按 issue 可关）：我方无此概念（仅「永不 done」）。

## 四、给用户的分歧点（需拍板）

**A. no-op 同状态流转**：照 multica「静默接受不做事」还是保持我方「直接拒绝报错」？
- 静默：对 agent 友好（重复设状态不会拿 400），但动态流/日志里会静默无痕迹；
- 拒绝：显式暴露错误，agent 会看到异常；multica 选择静默。

**B. cancelled 时不 retire lifecycle**：multica 明确不停止在飞任务。我方现在是 retire。要不要跟？

## 索引（D:/code/multica）
- 目录/分类：server/internal/issuestatus/issuestatus.go:26-56,134-166,183-218,374-476
- agent brief 状态规则：server/internal/daemon/execenv/runtime_config_sections.go:671-729
- platform skill 状态副作用：server/internal/service/builtin_skills/multica-platform/references/issues.md:268-339
- 子问题/阶段：…/references/sub-issues.md:39-104
- workflow 契约：…/references/projects.md:190-232；issueworkflow/issueworkflow.go:54-97,640-704,872-893
- squad 状态协议：handler/squad_briefing.go:114-223
- 唯一触发谓词：service/issue_trigger.go:90-237
- 失败回滚：service/task.go:6555-6645
- 子问题唤醒：service/issue_wakeup_system.go:23-32,456-490
- PR 自动完成：handler/pr_auto_complete.go:27-70
- dispatch 状态：handler/admission.go:9-45