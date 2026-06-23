"""Agent tool registry and sandboxed file/code tools.

Design: all tool methods can be sync or async. The execute() method
auto-detects and handles both transparently — AI tools don't need to
know the underlying implementation.

Sync tools (code_run, file_*): work with blocking I/O directly.
Async tools (memory_*, bbs_*, scheduler_*): await DB/IO operations.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from agent.bbs import AgentBBS
from agent.config import AgentConfig
from agent.memory import MemorySystem
from agent.scheduler import AgentScheduler

logger = logging.getLogger(__name__)


class WorkspaceSecurity:
    """Resolve and validate file paths against the configured workspace boundary."""

    def __init__(self, config: AgentConfig) -> None:
        self.config = config
        self._workspace_root = Path(config.workspace_root).resolve()
        self._allowed_roots = [Path(r).resolve() for r in config.allowed_roots]
        self._denied_patterns = [re.compile(p) for p in config.config.denied_patterns] if hasattr(config, 'config') else [re.compile(p) for p in config.denied_patterns]

    def resolve_path(self, rel_or_abs: str) -> Path:
        p = Path(rel_or_abs)
        if not p.is_absolute():
            p = self._workspace_root / p
        resolved = p.resolve()

        path_str = str(resolved).replace("\\", "/")
        for pattern in self._denied_patterns:
            if pattern.search(path_str):
                raise PermissionError(
                    f"Path '{rel_or_abs}' matches denied pattern '{pattern.pattern}'"
                )

        if not any(resolved.is_relative_to(root) for root in self._allowed_roots):
            raise PermissionError(
                f"Path '{rel_or_abs}' is outside allowed roots"
            )

        return resolved


ToolResult = dict[str, Any]


class ToolContext:
    """Runtime context shared by all tools."""

    def __init__(self, config: AgentConfig) -> None:
        self.config = config
        self.security = WorkspaceSecurity(config)

    def temp_dir(self) -> Path:
        roots = self.config.allowed_roots
        candidate = Path(roots[1]) if len(roots) > 1 else Path("agent/temp")
        directory = candidate.resolve()
        directory.mkdir(parents=True, exist_ok=True)
        return directory


class ToolRegistry:
    """Register, describe and execute sandboxed agent tools.

    Supports both sync and async tool methods transparently.
    """

    def __init__(self, context: ToolContext) -> None:
        self.context = context
        self.tools: dict[str, Callable] = {}
        self._schemas: dict[str, dict] = {}
        self._register_phase1()

    def register(
        self,
        name: str,
        func: Callable,
        schema: dict,
    ) -> None:
        self.tools[name] = func
        self._schemas[name] = schema

    async def execute(self, name: str, args: dict | None = None) -> ToolResult:
        """Run a tool by name. Auto-detects sync/async and handles both.

        - coroutine → await
        - async generator → collect all chunks
        - sync value → return directly
        """
        if name not in self.tools:
            return {"status": "error", "msg": f"Unknown tool: {name}"}
        try:
            result = self.tools[name](args or {})
            if inspect.iscoroutine(result) or inspect.isawaitable(result):
                return await result
            elif inspect.isasyncgen(result):
                chunks = []
                async for chunk in result:
                    chunks.append(chunk)
                return chunks
            else:
                return result
        except PermissionError as exc:
            return {"status": "error", "msg": str(exc)}
        except Exception as exc:
            logger.exception(f"Tool {name!r} raised {type(exc).__name__}")
            return {"status": "error", "msg": f"{type(exc).__name__}: {exc}"}

    def get_schema(self) -> list[dict]:
        return [self._schemas[name] for name in self.tools]

    def _register_phase1(self) -> None:
        self.register("code_run", self._code_run, _CODE_RUN_SCHEMA)
        self.register("file_read", self._file_read, _FILE_READ_SCHEMA)
        self.register("file_write", self._file_write, _FILE_WRITE_SCHEMA)
        self.register("file_patch", self._file_patch, _FILE_PATCH_SCHEMA)
        self._register_phase2()

    def _register_phase2(self) -> None:
        # BBS tools (all async)
        self.register("bbs_post", self._bbs_post, _BBS_POST_SCHEMA)
        self.register("bbs_read", self._bbs_read, _BBS_READ_SCHEMA)
        self.register("bbs_reply", self._bbs_reply, _BBS_REPLY_SCHEMA)
        self.register("bbs_claim_task", self._bbs_claim_task, _BBS_CLAIM_TASK_SCHEMA)
        self.register("bbs_get_unread", self._bbs_get_unread, _BBS_GET_UNREAD_SCHEMA)
        # Memory tools (all async)
        self.register("memory_update", self._memory_update, _MEMORY_UPDATE_SCHEMA)
        self.register("memory_query", self._memory_query, _MEMORY_QUERY_SCHEMA)
        # Scheduler tools (all async)
        self.register("scheduler_create", self._scheduler_create, _SCHEDULER_CREATE_SCHEMA)
        self.register("scheduler_list", self._scheduler_list, _SCHEDULER_LIST_SCHEMA)
        self.register("scheduler_cancel", self._scheduler_cancel, _SCHEDULER_CANCEL_SCHEMA)
        self.register("scheduler_run_now", self._scheduler_run_now, _SCHEDULER_RUN_NOW_SCHEMA)
        # Working memory tool
        self.register("update_working_checkpoint", self._update_working_checkpoint, _UPDATE_WORKING_CHECKPOINT_SCHEMA)
        # Ask user tool
        self.register("ask_user", self._ask_user, _ASK_USER_SCHEMA)

    # ------------------------------------------------------------------
    # Tool implementations
    # ------------------------------------------------------------------

    def _code_run(self, args: dict) -> ToolResult:
        """Execute Python or PowerShell code in a subprocess (sync)."""
        code: str = args["code"]
        code_type: str = args.get("type", "python")
        timeout: int = args.get("timeout", 60)
        max_output: int = args.get("max_output_chars", 10000)

        temp_dir = self.context.temp_dir()
        started = time.monotonic()

        if code_type == "python":
            suffix = ".py"

            def build_cmd(filepath: Path) -> list[str]:
                return [sys.executable, "-X", "utf8", "-u", str(filepath)]

        elif code_type == "powershell":
            suffix = ".ps1"

            def build_cmd(filepath: Path) -> list[str]:
                import shutil
                pwsh = shutil.which("pwsh") or "powershell"
                return [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", code]
        else:
            return {"status": "error", "msg": f"Unsupported code type: {code_type}"}

        fd, tmp_path_str = tempfile.mkstemp(suffix=suffix, dir=str(temp_dir))
        os.close(fd)
        tmp_path = Path(tmp_path_str)

        try:
            if code_type == "python":
                tmp_path.write_text(code, encoding="utf-8")
                cmd = build_cmd(tmp_path)
            else:
                cmd = build_cmd(tmp_path)

            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    cwd=str(temp_dir),
                )
                duration_ms = int((time.monotonic() - started) * 1000)
                stdout = (proc.stdout or "")[:max_output]
                stderr = (proc.stderr or "")[:max_output]
                return {
                    "status": "ok",
                    "stdout": stdout,
                    "stderr": stderr,
                    "exit_code": proc.returncode,
                    "duration_ms": duration_ms,
                }
            except subprocess.TimeoutExpired:
                duration_ms = int((time.monotonic() - started) * 1000)
                return {
                    "status": "timeout",
                    "stdout": "",
                    "stderr": f"Process timed out after {timeout}s",
                    "exit_code": None,
                    "duration_ms": duration_ms,
                }
        finally:
            try:
                tmp_path.unlink()
            except OSError:
                pass

    def _file_read(self, args: dict) -> ToolResult:
        path = self.context.security.resolve_path(args["path"])
        start: int = args.get("start", 1)
        count: int = args.get("count", 200)

        if not path.exists():
            return {"status": "error", "msg": f"File not found: {path}"}

        text = path.read_text(encoding="utf-8")
        lines = text.splitlines(keepends=True)
        total = len(lines)
        begin = max(0, start - 1)
        end = begin + count
        selected = lines[begin:end]
        return {
            "status": "ok",
            "content": "".join(selected),
            "lines": len(selected),
            "total_lines": total,
            "truncated": end < total,
        }

    def _file_write(self, args: dict) -> ToolResult:
        path = self.context.security.resolve_path(args["path"])
        content: str = args["content"]
        mode: str = args.get("mode", "overwrite")

        path.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8")
        if mode == "append":
            with path.open("ab") as handle:
                handle.write(data)
        elif mode == "overwrite":
            path.write_bytes(data)
        else:
            return {"status": "error", "msg": f"Invalid write mode: {mode}"}
        return {"status": "ok", "bytes_written": len(data)}

    def _file_patch(self, args: dict) -> ToolResult:
        path = self.context.security.resolve_path(args["path"])
        old_content: str = args["old_content"]
        new_content: str = args["new_content"]

        if not path.exists():
            return {"status": "error", "msg": f"File not found: {path}", "replacements": 0}

        text = path.read_text(encoding="utf-8")
        count = text.count(old_content)
        if count != 1:
            return {
                "status": "error",
                "msg": f"old_content is not unique (found {count} occurrences)",
                "replacements": count,
            }

        path.write_text(text.replace(old_content, new_content), encoding="utf-8")
        return {"status": "ok", "replacements": 1}

    # ------------------------------------------------------------------
    # BBS tools (async)
    # ------------------------------------------------------------------

    async def _bbs_post(self, args: dict) -> ToolResult:
        bbs = AgentBBS()
        post_id = await bbs.post(
            author=args["author"],
            title=args["title"],
            content=args["content"],
            tags=args.get("tags"),
        )
        return {"status": "ok", "post_id": post_id}

    async def _bbs_read(self, args: dict) -> ToolResult:
        bbs = AgentBBS()
        posts = await bbs.get_posts(
            since_id=args.get("since_id", 0),
            limit=args.get("limit", 10),
            tags=args.get("tags"),
        )
        return {"status": "ok", "posts": posts}

    async def _bbs_reply(self, args: dict) -> ToolResult:
        """Reply to an existing BBS post."""
        bbs = AgentBBS()
        reply_id = await bbs.reply(
            parent_id=int(args["parent_id"]),
            author=args["author"],
            content=args["content"],
        )
        return {"status": "ok", "reply_id": reply_id}

    async def _bbs_claim_task(self, args: dict) -> ToolResult:
        """Atomically claim an unclaimed task post."""
        bbs = AgentBBS()
        success = await bbs.claim_task(
            post_id=int(args["post_id"]),
            worker=args["worker"],
        )
        if success:
            return {"status": "ok", "msg": f"Task {args['post_id']} claimed successfully"}
        return {"status": "error", "msg": f"Task {args['post_id']} already claimed or not found"}

    async def _bbs_get_unread(self, args: dict) -> ToolResult:
        """Get unread posts since a given ID, excluding own posts."""
        bbs = AgentBBS()
        posts = await bbs.get_unread(
            worker=args["worker"],
            last_seen_id=int(args.get("last_seen_id", 0)),
        )
        return {"status": "ok", "posts": posts, "count": len(posts)}

    # ------------------------------------------------------------------
    # Memory tools (async)
    # ------------------------------------------------------------------

    async def _memory_update(self, args: dict) -> ToolResult:
        level = args.get("level")
        memory = MemorySystem()

        if level == "l1":
            await memory.upsert_l1_insight(
                key=args["key"],
                value=args["value"],
                category=args.get("category", "general"),
                priority=args.get("priority", 0),
                expires_at=args.get("expires_at"),
            )
            return {"status": "ok"}

        if level == "l2":
            await memory.upsert_l2_fact(
                fact_key=args["fact_key"],
                fact_value=args["fact_value"],
                source=args.get("source", "agent"),
                confidence=args.get("confidence", 1.0),
                verified=args.get("verified", False),
            )
            return {"status": "ok"}

        if level == "skill":
            await memory.learn_skill(
                name=args["name"],
                content=args["content"],
                trigger_patterns=args.get("trigger_patterns"),
                description=args.get("description", ""),
                category=args.get("category", "general"),
                metadata=args.get("metadata"),
            )
            return {"status": "ok"}

        if level == "archive":
            await memory.archive_session(
                session_id=args["session_id"],
                task_description=args.get("task_description", ""),
                summary=args.get("summary", ""),
                key_insights=args.get("key_insights"),
                skills_used=args.get("skills_used"),
                total_turns=args.get("total_turns", 0),
                total_duration_ms=args.get("total_duration_ms", 0),
                success=args.get("success"),
                request_log_id=args.get("request_log_id"),
                metadata=args.get("metadata"),
            )
            return {"status": "ok"}

        return {"status": "error", "msg": f"Unknown memory level: {level}"}

    async def _memory_query(self, args: dict) -> ToolResult:
        level = args.get("level")
        memory = MemorySystem()

        if level == "l1":
            items = await memory.get_l1_insights(
                category=args.get("category"),
                limit=args.get("limit", 50),
            )
            return {"status": "ok", "items": items}

        if level == "l2":
            items = await memory.get_l2_facts(
                source=args.get("source"),
                limit=args.get("limit", 100),
            )
            return {"status": "ok", "items": items}

        if level == "skills":
            items = await memory.list_skills(
                category=args.get("category"),
                limit=args.get("limit", 100),
            )
            return {"status": "ok", "items": items}

        if level == "archive":
            items = await memory.get_l4_archive(limit=args.get("limit", 10))
            return {"status": "ok", "items": items}

        return {"status": "error", "msg": f"Unknown memory level: {level}"}

    # ------------------------------------------------------------------
    # Scheduler tools (async)
    # ------------------------------------------------------------------

    async def _scheduler_create(self, args: dict) -> ToolResult:
        scheduler = AgentScheduler()
        cron_expr: str = args["cron_expression"]
        try:
            from apscheduler.triggers.cron import CronTrigger
            CronTrigger.from_crontab(cron_expr)
        except Exception:
            return {"status": "error", "msg": f"Invalid cron expression: {cron_expr}"}
        job_id = await scheduler.add_job(
            name=args["name"],
            cron_expression=cron_expr,
            task_prompt=args["task_prompt"],
            skill_id=args.get("skill_id"),
            enabled=args.get("enabled", True),
        )
        return {"status": "ok", "job_id": job_id}

    async def _scheduler_list(self, args: dict) -> ToolResult:
        scheduler = AgentScheduler()
        enabled = args.get("enabled")
        if enabled is not None:
            enabled = bool(enabled)
        jobs = await scheduler.get_jobs(enabled=enabled)
        return {"status": "ok", "jobs": jobs}

    async def _scheduler_cancel(self, args: dict) -> ToolResult:
        scheduler = AgentScheduler()
        ok = await scheduler.cancel_job(int(args["job_id"]))
        if ok:
            return {"status": "ok", "msg": "Task disabled"}
        return {"status": "error", "msg": f"Task {args['job_id']} not found or already disabled"}

    async def _scheduler_run_now(self, args: dict) -> ToolResult:
        scheduler = AgentScheduler()
        ok = await scheduler.run_now(int(args["job_id"]))
        if ok:
            return {"status": "ok", "msg": f"Task {args['job_id']} triggered for immediate execution"}
        return {"status": "error", "msg": f"Enabled task {args['job_id']} not found"}

    # ------------------------------------------------------------------
    # Working checkpoint tool
    # ------------------------------------------------------------------

    def _update_working_checkpoint(self, args: dict) -> ToolResult:
        """Update the agent's working memory checkpoint.

        Stores key_info and related_sop for cross-turn context.
        The agent_loop will inject this into anchor prompts.
        """
        return {
            "status": "ok",
            "key_info": args.get("key_info", ""),
            "related_sop": args.get("related_sop", ""),
            "msg": "Working checkpoint updated. It will be injected into subsequent turns.",
        }

    def _ask_user(self, args: dict) -> "StepOutcome":
        """Interrupt execution to ask the user a question.

        Returns a StepOutcome with should_exit=True so the agent loop
        pauses and presents the question via SSE.
        """
        from agent.agent_loop import StepOutcome
        return StepOutcome(
            data={
                "status": "question",
                "question": args["question"],
                "candidates": args.get("candidates"),
            },
            should_exit=True,
        )


# ---------------------------------------------------------------------------
# OpenAI function-calling schemas
# ---------------------------------------------------------------------------

_CODE_RUN_SCHEMA = {
    "type": "function",
    "function": {
        "name": "code_run",
        "description": "Execute Python or PowerShell code in a subprocess.",
        "parameters": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Code to execute"},
                "type": {"type": "string", "enum": ["python", "powershell"], "default": "python"},
                "timeout": {"type": "integer", "default": 60},
            },
            "required": ["code"],
        },
    },
}

_FILE_READ_SCHEMA = {
    "type": "function",
    "function": {
        "name": "file_read",
        "description": "Read file content with line numbers.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "start": {"type": "integer", "default": 1},
                "count": {"type": "integer", "default": 200},
            },
            "required": ["path"],
        },
    },
}

_FILE_WRITE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "file_write",
        "description": "Write or append to a file.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
                "mode": {"type": "string", "enum": ["overwrite", "append"], "default": "overwrite"},
            },
            "required": ["path", "content"],
        },
    },
}

_FILE_PATCH_SCHEMA = {
    "type": "function",
    "function": {
        "name": "file_patch",
        "description": "Replace a unique old_content block with new_content.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old_content": {"type": "string"},
                "new_content": {"type": "string"},
            },
            "required": ["path", "old_content", "new_content"],
        },
    },
}

_BBS_POST_SCHEMA = {
    "type": "function",
    "function": {
        "name": "bbs_post",
        "description": "Create a top-level post on the agent bulletin board.",
        "parameters": {
            "type": "object",
            "properties": {
                "author": {"type": "string"},
                "title": {"type": "string"},
                "content": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["author", "title", "content"],
        },
    },
}

_BBS_READ_SCHEMA = {
    "type": "function",
    "function": {
        "name": "bbs_read",
        "description": "Read recent posts from the agent bulletin board.",
        "parameters": {
            "type": "object",
            "properties": {
                "since_id": {"type": "integer", "default": 0},
                "limit": {"type": "integer", "default": 10},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": [],
        },
    },
}

_BBS_REPLY_SCHEMA = {
    "type": "function",
    "function": {
        "name": "bbs_reply",
        "description": "Reply to an existing BBS post.",
        "parameters": {
            "type": "object",
            "properties": {
                "parent_id": {"type": "integer", "description": "ID of the post to reply to"},
                "author": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["parent_id", "author", "content"],
        },
    },
}

_BBS_CLAIM_TASK_SCHEMA = {
    "type": "function",
    "function": {
        "name": "bbs_claim_task",
        "description": "Atomically claim an unclaimed task post. Only one worker can claim each task.",
        "parameters": {
            "type": "object",
            "properties": {
                "post_id": {"type": "integer", "description": "ID of the task post to claim"},
                "worker": {"type": "string", "description": "Worker name/ID claiming the task"},
            },
            "required": ["post_id", "worker"],
        },
    },
}

_BBS_GET_UNREAD_SCHEMA = {
    "type": "function",
    "function": {
        "name": "bbs_get_unread",
        "description": "Get unread posts since a given ID, excluding your own posts.",
        "parameters": {
            "type": "object",
            "properties": {
                "worker": {"type": "string", "description": "Your worker name/ID (to exclude your own posts)"},
                "last_seen_id": {"type": "integer", "default": 0, "description": "Last seen post ID"},
            },
            "required": ["worker"],
        },
    },
}

_MEMORY_UPDATE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "memory_update",
        "description": "Persist an insight, fact, skill, or session archive into the memory system.",
        "parameters": {
            "type": "object",
            "properties": {
                "level": {"type": "string", "enum": ["l1", "l2", "skill", "archive"]},
                "key": {"type": "string"},
                "value": {"type": "string"},
                "category": {"type": "string"},
                "priority": {"type": "integer"},
                "expires_at": {},
                "fact_key": {"type": "string"},
                "fact_value": {},
                "source": {"type": "string"},
                "confidence": {"type": "number"},
                "verified": {"type": "boolean"},
                "name": {"type": "string"},
                "content": {"type": "string"},
                "trigger_patterns": {"type": "array", "items": {"type": "string"}},
                "description": {"type": "string"},
                "metadata": {"type": "object"},
                "session_id": {"type": "string"},
                "task_description": {"type": "string"},
                "summary": {"type": "string"},
                "key_insights": {"type": "array", "items": {"type": "string"}},
                "skills_used": {"type": "array", "items": {"type": "integer"}},
                "total_turns": {"type": "integer"},
                "total_duration_ms": {"type": "integer"},
                "success": {"type": "boolean"},
                "request_log_id": {"type": "integer"},
            },
            "required": ["level"],
        },
    },
}

_MEMORY_QUERY_SCHEMA = {
    "type": "function",
    "function": {
        "name": "memory_query",
        "description": "Query the memory system for insights, facts, skills, or session archives.",
        "parameters": {
            "type": "object",
            "properties": {
                "level": {"type": "string", "enum": ["l1", "l2", "skills", "archive"]},
                "limit": {"type": "integer"},
                "category": {"type": "string"},
                "source": {"type": "string"},
            },
            "required": ["level"],
        },
    },
}

_SCHEDULER_CREATE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "scheduler_create",
        "description": "Create a scheduled task with a cron expression.",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Task name"},
                "cron_expression": {"type": "string", "description": "5-field cron: min hour day month weekday"},
                "task_prompt": {"type": "string", "description": "Prompt to send to agent"},
                "skill_id": {"type": "integer"},
                "enabled": {"type": "boolean", "default": True},
            },
            "required": ["name", "cron_expression", "task_prompt"],
        },
    },
}

_SCHEDULER_LIST_SCHEMA = {
    "type": "function",
    "function": {
        "name": "scheduler_list",
        "description": "List scheduled tasks, optionally filtered by enabled status.",
        "parameters": {
            "type": "object",
            "properties": {
                "enabled": {"type": "boolean"},
            },
            "required": [],
        },
    },
}

_SCHEDULER_CANCEL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "scheduler_cancel",
        "description": "Disable a scheduled task (soft delete).",
        "parameters": {
            "type": "object",
            "properties": {
                "job_id": {"type": "integer"},
            },
            "required": ["job_id"],
        },
    },
}

_SCHEDULER_RUN_NOW_SCHEMA = {
    "type": "function",
    "function": {
        "name": "scheduler_run_now",
        "description": "Trigger immediate execution of a scheduled task.",
        "parameters": {
            "type": "object",
            "properties": {
                "job_id": {"type": "integer"},
            },
            "required": ["job_id"],
        },
    },
}

_UPDATE_WORKING_CHECKPOINT_SCHEMA = {
    "type": "function",
    "function": {
        "name": "update_working_checkpoint",
        "description": "Update your working memory checkpoint. Stores key_info (important facts for current task) and related_sop (path to relevant SOP file). This persists across turns.",
        "parameters": {
            "type": "object",
            "properties": {
                "key_info": {
                    "type": "string",
                    "description": "Key information to remember for this task (facts, progress, constraints)",
                },
                "related_sop": {
                    "type": "string",
                    "description": "Path to a relevant SOP file for this task",
                },
            },
            "required": [],
        },
    },
}

_ASK_USER_SCHEMA = {
    "type": "function",
    "function": {
        "name": "ask_user",
        "description": "Interrupt execution to ask the user a question. Use when you need clarification, a decision between options, or user input to proceed.",
        "parameters": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "The question to ask the user",
                },
                "candidates": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of suggested answers/options for the user to choose from",
                },
            },
            "required": ["question"],
        },
    },
}
