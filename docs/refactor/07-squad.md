# D7 小队 Squad

> 域：Squad 完整落地（owner/指引/介绍/leader 路由）。
> 依赖：无（骨架已建）。

## 1. 现状坐标

- `user_platform/models_squad.py`：`mc_squad`（`leader_agent_id` / `members JSONB[{type:member|agent,id}]` / `enabled`）。
- `service_squad.py` / `routes_squad.py`：骨架。
- 前端 `squad/squads-page.tsx` / `squad-detail-page.tsx`：空壳占位。
- 已挂路由 `/api/v1/users/squads` + 前端 `/squads`。

## 2. 目标（对齐 Multica Squad）

owner / 指引（instructions）/ 介绍（description）/ leader（agent 领头路由）。

## 3. 改动清单

1. **字段补齐**：`mc_squad` 加 `description`（介绍）/ `instructions`（指引，leader 路由时注入）/ `owner`；**硬校验 leader 必在 members 内**（存 service 层，`assign_to_squad` 前置不变量）。
2. **路由业务**：assign 给 squad → 起 leader 会话（instructions + 任务上下文 + 成员清单）→ leader 用能力面方法 `squad.assign_member(task_id, member)` 决定派谁 → 落子任务/会话。
3. **页面**（对齐 Multica，替换空壳）：
   - 列表页：卡片（名称/头像组/leader 标记/owner）。
   - 详情页：成员管理 CRUD、leader 更换、指引编辑、该 squad 承接的任务列表。
4. **收件箱联动**：leader 路由结果通知进成员收件箱（D12 承接）。

## 4. 风险

| 风险 | 级 | 对策 |
|---|---|---|
| leader 路由死循环/无解（leader 自己也派不出去） | 中 | 超时回退到人（owner） |
| leader 不在 members 内 | 低 | service 层硬校验 |

## 5. 验收

- 建 squad（owner=A，leader=agent X，members=[X, member B]）→ assign 任务 → X 醒来决定派 B → B 收件箱收到 → B 完成回写任务状态。
- leader 派不出（无人可派）→ 超时回退 A。

## 6. 分期与工作量

字段+业务（2-3d）→ 详情页（2-3d）→ 路由实现（2-3d）≈ **6-9 人天**。