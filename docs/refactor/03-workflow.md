# D3 工作流 LangGraph

> 域：LangGraph 底座收尾 + 任务操作节点 + 定时并入。
> 依赖：D4（任务层，for task 节点）。

## 1. 现状坐标（重要纠正）

- `agent/graph_workflow.py`（28KB）**已存在**：`compile_definition`（JSON 定义→StateGraph）/ `_find_cyclic_nodes`（循环检测）/ `_make_router`（OR-join 聚合）/ `_get_checkpointer`（AsyncPostgresSaver）/ `resume_run`（断点续跑）。
- `agent/workflow_service.py`？ 已 `import agent.graph_workflow` 并调用 `_run_graph_engine` / `resume_run` / `_graph_status`。
- 旧 `agent/workflow.py` **已删除**（git D 状态）。
- **结论：LangGraph 底座实际已换完**，本域是收尾，不是重写。

## 2. 目标

LangGraph 正式化；工作流能操作 WorkTask；定时并入工作流触发器。

## 3. 改动清单

1. **存量等价回归正式化**：spike 的 3-5 张等价验收（逐节点状态/output/终态/失败传播/通知）进 CI。
2. **依赖入册**：`requirements.txt` 加 `langgraph==1.2.17` + `langgraph-checkpoint-postgres==3.2.0`。
3. **前端允许环**：flow-editor 加"允许循环"开关（关掉 `wouldCycle` 检查）+ 环布局（layerMap 失效换 force/环布局）。
4. **新节点类型 `task`**（关键连接点）：参数 = 建任务模板（type/assignee=环境/输入产物）→ 派会话 → 等任务到某状态 → 人工门（=等发布确认）。
5. **定时并入**：触发器并入 cron/event/once（复用 `SCHEDULE_KINDS`）。
6. **双写读路径翻译层**：checkpoint 表与 `workflow_runs` 双写，读侧以 `run.nodes` 为准。

## 4. 风险

| # | 风险 | 级 | 对策 |
|---|---|---|---|
| R5 | 存量等价性未正式回归 | 中 | 等价验收进 CI，作合入门禁 |
| — | foreach 收集降级对存量流程是否够 | 中 | 取存量含 foreach/select 的工作流实测 |
| — | 双写漂移（checkpoint vs run.nodes） | 中 | 读侧单一真相（run.nodes）+ 翻译层 |

## 5. 验收

- 存量 3-5 张工作流 JSON 在**新旧两底座**各跑一遍：节点状态逐节点一致、输出一致、output_schema 校验一致、终态一致、失败传播一致、通知触发一致。
- 带循环工作流（检索→判断→改写→再检索）跑通 + **断点续跑**（跑到一半 kill → 重启从 checkpoint 继续）。
- task 节点：工作流里建任务 → 派会话 → 等任务到 in_review → 人工发布 → 推进下一节点。

## 6. 分期与工作量

等价回归 CI（2d）→ task 节点类型（2-3d）→ 定时并入（1-2d）→ 前端允许环（2-3d）≈ **7-10 人天**。