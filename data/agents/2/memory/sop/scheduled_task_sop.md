# Scheduled Task SOP

## Purpose

GenericAgent can persist recurring tasks to PostgreSQL; a background scheduler polls due tasks and runs them through the Agent. The scheduler is not a first-class tool — it is reachable through `capability_call`.

## Architecture

```
┌─────────────────┐     ┌──────────────────────────────┐     ┌─────────────────┐
│  capability_call │────▶│       AgentScheduler          │◀────│  AgentTaskRunner │
│ (AI 管理任务)    │     │ (APScheduler + PostgreSQL)    │     │  (生命周期管理)   │
└─────────────────┘     └──────────────────────────────┘     └─────────────────┘
```

- **AgentScheduler** (`agent/scheduler.py`) — wraps APScheduler: cron parsing, due detection, scheduling. PostgreSQL table `agent_scheduled_tasks` stores task metadata and last result.
- **AgentTaskRunner** (`agent/runner.py`) — background asyncio loop polling due tasks and executing them via GenericAgent.

## capability_call scheduler actions

All scheduler calls go through `capability_call(name="scheduler.<action>", args={...})`.

### scheduler.create

Create a recurring task. Validates the cron expression and computes `next_run_at`.

`args`: `name` (required), `cron_expression` (required, 5-field cron), `task_prompt` (required), `skill_id` (optional), `enabled` (optional, default true).

### scheduler.list

List tasks. `args`: optional `enabled` boolean filter.

### scheduler.cancel

Disable a task (soft delete). `args`: `job_id` (required).

### scheduler.run_now

Trigger immediate execution of a task. `args`: `job_id` (required).

## Create a task

1. Give the task a clear `name`.
2. `task_prompt` must be self-contained: include inputs, expected output and constraints.
3. `cron_expression` uses the standard 5-field format (min hour day month weekday).
4. `next_run_at` is computed automatically — do not set it manually.
5. Set `enabled=false` to create a draft task.

## Run due work

The scheduler handles this automatically:

1. `AgentTaskRunner.loop()` polls `due_jobs()` every 30 seconds.
2. For each due task it creates a GenericAgent and runs `task_prompt`.
3. The result is recorded via `mark_result()`.
4. The next run time is recomputed and written.
5. A task that fails repeatedly can be disabled via `capability_call(name="scheduler.cancel", args={"job_id": ...})`.

## Result format

```text
status: completed | failed | skipped
summary: one short paragraph
next_action: what should happen before the next run
```

## Configuration

In the main config's `agent` field:

```json
{
  "agent": {
    "scheduler_enabled": true
  }
}
```

`scheduler_enabled` defaults to `false` and must be enabled manually.

## Limitations

- No retry policy: a failed task is not retried automatically; the error result is recorded.
- No jitter: cron times are second-precise with no random offset.
- Scheduled tasks default to `max_turns=40`.
- Results are truncated to 2000 characters before being stored in `last_result`.
- When the DB pool is unavailable, writes return a safe sentinel and reads return an empty list.
