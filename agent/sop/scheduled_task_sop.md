# Scheduled Task SOP

## Purpose

Use scheduled tasks to persist recurring GenericAgent prompts in PostgreSQL and let an external loop or future runner execute due work.

## Current implementation

Scheduling persistence lives in `agent/scheduler.py` as `AgentScheduler`.

Supported methods:

- `add_cron(name, cron_expression, task_prompt, skill_id, enabled)`, stores a job.
- `list_jobs(enabled)`, lists saved jobs.
- `cancel(job_id)`, disables a job.
- `due_jobs(now, limit)`, returns enabled jobs whose `next_run_at` is due.
- `mark_result(job_id, result, next_run_at)`, records the latest result and caller supplied next run time.

## Create a task

1. Give every task a clear `name`.
2. Keep `task_prompt` self contained. Include inputs, expected output and limits.
3. Attach `skill_id` only when the referenced skill exists and is relevant.
4. Set `enabled=false` for drafts.
5. Precompute or provide `next_run_at` outside `AgentScheduler` until cron parsing exists.

## Run due work

1. Call `due_jobs()` from the scheduler loop.
2. For each row, submit `task_prompt` to the Agent task runner.
3. Store a short outcome with `mark_result()`.
4. Pass the next planned run time into `mark_result()`.
5. If a task fails repeatedly, disable it with `cancel()` and post a BBS blocker.

## Result format

```text
status: completed | failed | skipped
summary: one short paragraph
next_action: what should happen before the next run
```

## Limitations

- `AgentScheduler` persists schedule metadata only. It doesn't parse cron expressions.
- It doesn't run a background loop by itself.
- `next_run_at` must be set by migrations, API code or a future scheduler runner.
- There is no retry policy, jitter or concurrency guard in `AgentScheduler` yet.
- When the database pool is missing, writes return safe sentinel values and reads return empty lists.
