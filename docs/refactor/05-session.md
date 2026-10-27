# D5 会话层 Run 合并（agent 会话 + 编程会话）

> 域：会话合并成一张表。
> 依赖：D4（issue_id 关联）；Q1（存量处置）。

## 1. 现状坐标

- **agent 会话**：`/agent-mode/chat` + `AgentChatPage` + `agent/conversation_*` 体系（11 态 run_status）∥ **编程会话**：`/coding/task/:id` + `TaskDetailPage` + `mc_tasks` 管线。两套页面、两套状态机。
- `mc_tasks` 已是"会话单元"（`user_platform/models_task.py`：status/workspace_state/runtime_stage + `mc_task_events.delivery_status` 四状态机）。
- `mc_tasks` docstring 明写 "A coding-agent task = the 'conversation' unit"。

## 2. 目标

`mc_tasks` 是唯一会话表（Run）；`/chats` 一张混合列表；agent 会话与编程会话差别**只 provider 字段**。

## 3. 改动清单

1. **列表合并**：`/chats` 一张表，列=标题/provider(claude/codex/lubricant/…)/status 投影/版本/时间；过滤按 provider/项目。
2. **详情统一**：transcript（item 帧渲染）+ 终端 + 文件树组件复用；agent 型与编程型只差 provider。
3. **存量只读**：原 `agent/conversation_*` 保留可查（Q1 拍板：只读保留），新会话一律走 mc_tasks。
4. **agent/api.py 会话接口**：lubricant 转正后冻结；依赖方（自主任务/guardian/CDP 面板）迁移独立排期。
5. **任务执行日志**：任务详情反查 `mc_tasks.issue_id`。

## 4. 风险

| # | 风险 | 级 | 对策 |
|---|---|---|---|
| R8 | 原 agent 功能回退（CDP 面板/自主任务/guardian 走 agent/api.py） | 高 | 合入前过原功能不回归门禁 |
| — | 双状态机共存（conversation 11态 vs mc_tasks 4状态机） | 中 | 存量只读、新会话单走 mc_tasks |

## 5. 验收

- `/chats` 看到所有会话（claude/codex/lubricant 混排），按 provider 过滤生效。
- 任一会话详情 transcript/终端/文件树正常渲染。
- **回归门禁**：CDP 面板、自主任务、guardian 仍可用。

## 6. 分期与工作量

列表合并（2-3d）→ 详情统一（3-4d）→ 依赖方迁移（独立项）≈ **5-7 人天 + 迁移**。

## 7. 合入闸门

原 agent 功能不回归（CDP/自主任务/guardian）**必须通过**才可合入。