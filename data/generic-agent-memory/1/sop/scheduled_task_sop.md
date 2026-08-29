# Scheduled Task SOP

## Purpose

定时任务系统允许 GenericAgent 持久化周期性任务到 PostgreSQL，由后台调度器自动轮询到期任务并通过 Agent 执行。

## Architecture

```
┌─────────────────┐     ┌──────────────────────────────┐     ┌─────────────────┐
│   Agent Tools   │────▶│       AgentScheduler          │◀────│  AgentTaskRunner │
│ (AI 管理任务)    │     │ (APScheduler + PostgreSQL)    │     │  (生命周期管理)   │
└─────────────────┘     └──────────────────────────────┘     └─────────────────┘
```

- **AgentScheduler** (`agent/scheduler.py`) — 封装 APScheduler，负责 cron 解析、到期检测、任务执行调度；PostgreSQL 表 `agent_scheduled_tasks` 存储任务元数据和执行结果
- **AgentTaskRunner** (`agent/runner.py`) — 后台 asyncio 循环，轮询到期任务并通过 GenericAgent 执行
- **Agent Tools** (`agent/tools.py`) — 4 个工具让 AI 可以创建/查看/取消/立即执行定时任务

## Agent Tools

### scheduler_create

创建定时任务。自动验证 cron 表达式并计算 `next_run_at`。

参数：
- `name` (string, 必需) — 任务名称
- `cron_expression` (string, 必需) — 标准 5 位 cron 表达式
- `task_prompt` (string, 必需) — 发送给 Agent 的提示词
- `skill_id` (integer, 可选) — 关联的 skill ID
- `enabled` (boolean, 可选, 默认 true) — 是否立即启用

### scheduler_list

列出定时任务。可选 `enabled` 参数过滤。

### scheduler_cancel

禁用定时任务（软删除，不删除记录）。

参数：`job_id` (integer, 必需)

### scheduler_run_now

立即触发执行定时任务，不等待计划时间。

参数：`job_id` (integer, 必需)

## AgentScheduler API

核心方法（`agent/scheduler.py`）：

- `add_cron(name, cron_expression, task_prompt, skill_id, enabled)` — 持久化任务，自动计算 next_run_at
- `list_jobs(enabled)` — 列出任务
- `cancel(job_id)` — 禁用任务
- `due_jobs(now, limit)` — 返回到期任务（next_run_at <= now）
- `mark_result(job_id, result, next_run_at)` — 记录执行结果和下次运行时间
- `set_next_run(job_id, next_run_at)` — 仅更新下次运行时间

## AgentTaskRunner

生命周期管理模块（`agent/runner.py`），负责在 main.py lifespan 中启停 AgentScheduler：

- 启动时检查 `scheduler_enabled` 配置开关
- 调用 `AgentScheduler.start()` 启动 APScheduler 并从 DB 加载已有任务
- 关闭时调用 `AgentScheduler.shutdown()` 停止 APScheduler

## Create a task

1. 给任务一个清晰的 `name`
2. `task_prompt` 要自包含，包含输入、预期输出和限制
3. `cron_expression` 使用标准 5 位格式（分 时 日 月 周）
4. `next_run_at` 由系统自动计算，无需手动设置
5. 设 `enabled=false` 创建草稿任务

## Run due work

调度器自动处理：

1. `AgentTaskRunner.loop()` 每 30 秒调用 `due_jobs()`
2. 对每个到期任务，创建 GenericAgent 执行 `task_prompt`
3. 执行结果通过 `mark_result()` 记录
4. 自动计算并写入下次运行时间
5. 连续失败的任务可通过 `scheduler_cancel()` 禁用

## Result format

```text
status: completed | failed | skipped
summary: one short paragraph
next_action: what should happen before the next run
```

## Configuration

在主配置的 `agent` 字段中设置：

```json
{
  "agent": {
    "scheduler_enabled": true
  }
}
```

`scheduler_enabled` 默认为 `false`，需要手动启用。

## Limitations

- 无重试策略：任务失败后不会自动重试，直接记录错误结果
- 无 jitter：cron 时间精确到秒，没有随机偏移
- 定时任务默认 max_turns=40
- 结果截断为 2000 字符存入 last_result
- 当数据库连接池不可用时，写入返回安全哨兵值，读取返回空列表
