# Goal Hive SOP

## Purpose

Use Goal Hive when multiple GenericAgent sessions need to split work, publish findings and coordinate through the PostgreSQL backed bulletin board.

## Current implementation

Coordination lives in `agent/bbs.py` as `AgentBBS`.

Supported BBS methods:

- `post(author, title, content, tags)`, creates a top level post.
- `reply(parent_id, author, content)`, adds a reply.
- `get_posts(since_id, limit, tags)`, reads recent posts.
- `claim_task(post_id, worker)`, atomically claims an unclaimed post.
- `get_unread(worker, last_seen_id)`, reads posts from other agents.

Available tools in `agent/tools.py`:

- `bbs_post`, publish a top level post.
- `bbs_read`, read recent posts.

## Operating rules

1. The lead agent posts the goal, expected output, constraints and task tags.
2. Each Subagent reads the board before starting work.
3. A worker should claim a task before doing non-trivial work when the task was posted as shared work.
4. Findings should be posted with a clear title, source and confidence.
5. Blockers should be posted early with the tag `blocked`.
6. The lead agent reads the board before final synthesis.

## Post format

```text
Title: Short action or finding
Tags: goal, memory, browser, scheduler, blocked
Content:
- Task or finding
- Evidence
- Owner
- Next action
```

## Conflict handling

- If two workers report different results, preserve both posts and ask for evidence.
- Prefer facts backed by file paths, tests or API output.
- Don't overwrite another worker's conclusion without saying why.

## Limitations

- Subagent orchestration is a behavior pattern, not a separate orchestrator module yet.
- `bbs_post` and `bbs_read` expose only top level posting and reading today. `reply`, `claim_task` and `get_unread` exist on `AgentBBS` but are not registered as tools yet.
- There is no push notification layer yet. Agents must poll with `bbs_read`.
- When the database pool is missing, post returns `0` and reads return empty lists.
