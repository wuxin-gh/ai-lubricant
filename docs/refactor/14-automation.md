# D14 自动化 Autopilot

> 域：定时/事件触发器并入工作流。
> 依赖：D3（工作流 LangGraph）。

## 1. 现状坐标

- `scheduled-task-gate-and-singleton`（per-agent 闸门，不执行=单例未 start 静默 pending）+ scheduled tasks。
- 工作流已有触发器（`workflow/defs.py` triggers）。

## 2. 目标

Autopilot = 工作流的定时/事件触发器；两种模式 run-only（不建 issue）/ create-issue（走正常流）。

## 3. 改动清单

1. **触发器并入工作流**：cron / event / once（复用 `SCHEDULE_KINDS`）。
2. **Autopilot 两模式**：
   - **run-only**：不建 issue，定时跑 standup/审计/报告（**不自动重试**，避免与下次重叠）。
   - **create-issue**：建任务走正常流（走工作流重试规则）。
3. **前端** `/automations`：定时任务 + 图工作流**统一入口**；添加时**画布式配置**（类似工作流）。
4. 闸门语义：per-agent 闸门 → per-workflow 闸门。

## 4. 风险

| 风险 | 级 | 对策 |
|---|---|---|
| 定时闸门与工作流触发器的语义合并 | 中 | per-workflow 单例闸门 |
| run-only 重叠 | 中 | run-only 不自动重试 + 单例闸门 |

## 5. 验收

- 建定时工作流（cron 5min）→ 触发 → 跑 run-only → **不建 issue** → 下次到点前未完成不重叠。
- create-issue 模式：定时触发 → 建任务 → 走工作流。

## 6. 分期与工作量

触发器并入（1-2d）→ Autopilot 两模式（2-3d）→ 前端 /automations（2-3d）≈ **5-8 人天**。