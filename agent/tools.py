"""Agent tool registry and sandboxed file/code tools (phase 1)."""
from __future__ import annotations

import asyncio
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


def _run_sync(coro: Any) -> Any:
    """Run an async coroutine in a synchronous context.

    Uses ``asyncio.run`` when no event loop is running. Raises a clear
    ``RuntimeError`` if a loop is already active, avoiding nested loops.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    if hasattr(coro, "close"):
        coro.close()
    raise RuntimeError(
        "async tool cannot execute inside a running event loop; "
        "call from a synchronous context or use the async API directly"
    )


class WorkspaceSecurity:
    """Resolve and validate file paths against the configured workspace boundary."""

    def __init__(self, config: AgentConfig) -> None:
        self.config = config
        self._workspace_root = Path(config.workspace_root).resolve()
        self._allowed_roots = [Path(r).resolve() for r in config.allowed_roots]
        self._denied_patterns = [re.compile(p) for p in config.denied_patterns]

    def resolve_path(self, rel_or_abs: str) -> Path:
        """Resolve a path relative to workspace_root, then enforce allowed/denied rules.

        Raises:
            PermissionError: If the path matches a denied pattern or is outside
                all allowed roots.
        """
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
        """Return a scratch directory for temporary code files.

        Uses the second allowed root (typically ``agent/temp``) when present,
        falling back to ``agent/temp`` under the current working directory.
        """
        roots = self.config.allowed_roots
        candidate = Path(roots[1]) if len(roots) > 1 else Path("agent/temp")
        directory = candidate.resolve()
        directory.mkdir(parents=True, exist_ok=True)
        return directory


class ToolRegistry:
    """Register, describe and execute sandboxed agent tools."""

    def __init__(self, context: ToolContext) -> None:
        self.context = context
        self.tools: dict[str, Callable[[dict], ToolResult]] = {}
        self._schemas: dict[str, dict] = {}
        self._register_phase1()

    def register(
        self,
        name: str,
        func: Callable[[dict], ToolResult],
        schema: dict,
    ) -> None:
        self.tools[name] = func
        self._schemas[name] = schema

    def execute(self, name: str, args: dict | None = None) -> ToolResult:
        """Run a tool by name, catching security and runtime errors."""
        if name not in self.tools:
            return {"status": "error", "msg": f"Unknown tool: {name}"}
        try:
            return self.tools[name](args or {})
        except PermissionError as exc:
            return {"status": "error", "msg": str(exc)}
        except Exception as exc:
            return {"status": "error", "msg": f"{type(exc).__name__}: {exc}"}

    def get_schema(self) -> list[dict]:
        """Return OpenAI function-calling schemas for all registered tools."""
        return [self._schemas[name] for name in self.tools]

    def _register_phase1(self) -> None:
        self.register("code_run", self._code_run, _CODE_RUN_SCHEMA)
        self.register("file_read", self._file_read, _FILE_READ_SCHEMA)
        self.register("file_write", self._file_write, _FILE_WRITE_SCHEMA)
        self.register("file_patch", self._file_patch, _FILE_PATCH_SCHEMA)
        self._register_phase2()

    def _register_phase2(self) -> None:
        self.register("bbs_post", self._bbs_post, _BBS_POST_SCHEMA)
        self.register("bbs_read", self._bbs_read, _BBS_READ_SCHEMA)
        self.register("memory_update", self._memory_update, _MEMORY_UPDATE_SCHEMA)
        self.register("memory_query", self._memory_query, _MEMORY_QUERY_SCHEMA)

    # ------------------------------------------------------------------
    # Tool implementations
    # ------------------------------------------------------------------

    def _code_run(self, args: dict) -> ToolResult:
        code: str = args["code"]
        code_type: str = args.get("type", "python")
        timeout: int = args.get("timeout", 60)
        max_output: int = args.get("max_output_chars", 10000)
        allow_network: bool = args.get("allow_network", False)

        temp_dir = self.context.temp_dir()
        started = time.monotonic()

        if code_type == "python":
            suffix = ".py"

            def build_cmd(filepath: Path) -> list[str]:
                return [sys.executable, str(filepath)]
        elif code_type == "powershell":
            suffix = ".ps1"

            def build_cmd(filepath: Path) -> list[str]:
                return [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy", "Bypass",
                    "-Command",
                    code,
                ]
        else:
            return {
                "status": "error",
                "msg": f"Unsupported code type: {code_type}",
            }

        # ``allow_network`` is intentionally a phase-1 placeholder.
        _ = allow_network

        fd, tmp_path_str = tempfile.mkstemp(suffix=suffix, dir=str(temp_dir))
        os.close(fd)
        tmp_path = Path(tmp_path_str)

        try:
            if code_type == "python":
                tmp_path.write_text(code, encoding="utf-8")
                cmd = build_cmd(tmp_path)
            else:
                # PowerShell already receives the raw code in -Command; no file needed.
                cmd = build_cmd(tmp_path)

            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )
                duration_ms = int((time.monotonic() - started) * 1000)
                return {
                    "status": "ok",
                    "stdout": (proc.stdout or "")[:max_output],
                    "stderr": (proc.stderr or "")[:max_output],
                    "exit_code": proc.returncode,
                    "duration_ms": duration_ms,
                }
            except subprocess.TimeoutExpired:
                duration_ms = int((time.monotonic() - started) * 1000)
                return {
                    "status": "timeout",
                    "stdout": "",
                    "stderr": "",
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
            return {
                "status": "error",
                "msg": f"File not found: {path}",
                "replacements": 0,
            }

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

    def _bbs_post(self, args: dict) -> ToolResult:
        bbs = AgentBBS()
        post_id = _run_sync(
            bbs.post(
                author=args["author"],
                title=args["title"],
                content=args["content"],
                tags=args.get("tags"),
            )
        )
        return {"status": "ok", "post_id": post_id}

    def _bbs_read(self, args: dict) -> ToolResult:
        bbs = AgentBBS()
        posts = _run_sync(
            bbs.get_posts(
                since_id=args.get("since_id", 0),
                limit=args.get("limit", 10),
                tags=args.get("tags"),
            )
        )
        return {"status": "ok", "posts": posts}

    def _memory_update(self, args: dict) -> ToolResult:
        level = args.get("level")
        memory = MemorySystem()

        if level == "l1":
            _run_sync(
                memory.upsert_l1_insight(
                    key=args["key"],
                    value=args["value"],
                    category=args.get("category", "general"),
                    priority=args.get("priority", 0),
                    expires_at=args.get("expires_at"),
                )
            )
            return {"status": "ok"}

        if level == "l2":
            _run_sync(
                memory.upsert_l2_fact(
                    fact_key=args["fact_key"],
                    fact_value=args["fact_value"],
                    source=args.get("source", "agent"),
                    confidence=args.get("confidence", 1.0),
                    verified=args.get("verified", False),
                )
            )
            return {"status": "ok"}

        if level == "skill":
            _run_sync(
                memory.learn_skill(
                    name=args["name"],
                    content=args["content"],
                    trigger_patterns=args.get("trigger_patterns"),
                    description=args.get("description", ""),
                    category=args.get("category", "general"),
                    metadata=args.get("metadata"),
                )
            )
            return {"status": "ok"}

        if level == "archive":
            _run_sync(
                memory.archive_session(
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
            )
            return {"status": "ok"}

        return {"status": "error", "msg": f"Unknown memory level: {level}"}

    def _memory_query(self, args: dict) -> ToolResult:
        level = args.get("level")
        memory = MemorySystem()

        if level == "l1":
            items = _run_sync(
                memory.get_l1_insights(
                    category=args.get("category"),
                    limit=args.get("limit", 50),
                )
            )
            return {"status": "ok", "items": items}

        if level == "l2":
            items = _run_sync(
                memory.get_l2_facts(
                    source=args.get("source"),
                    limit=args.get("limit", 100),
                )
            )
            return {"status": "ok", "items": items}

        if level == "skills":
            items = _run_sync(
                memory.list_skills(
                    category=args.get("category"),
                    limit=args.get("limit", 100),
                )
            )
            return {"status": "ok", "items": items}

        if level == "archive":
            items = _run_sync(memory.get_l4_archive(limit=args.get("limit", 10)))
            return {"status": "ok", "items": items}

        return {"status": "error", "msg": f"Unknown memory level: {level}"}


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
                "code": {
                    "type": "string",
                    "description": "Code to execute",
                },
                "type": {
                    "type": "string",
                    "enum": ["python", "powershell"],
                    "default": "python",
                },
                "timeout": {
                    "type": "integer",
                    "default": 60,
                },
            },
            "required": ["code"],
        },
    },
}

_FILE_READ_SCHEMA = {
    "type": "function",
    "function": {
        "name": "file_read",
        "description": "Read file content.",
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
                "mode": {
                    "type": "string",
                    "enum": ["overwrite", "append"],
                    "default": "overwrite",
                },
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
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional tags for filtering posts.",
                },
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
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional tags to filter posts.",
                },
            },
            "required": [],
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
                "level": {
                    "type": "string",
                    "enum": ["l1", "l2", "skill", "archive"],
                    "description": "Memory level to update.",
                },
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
                "trigger_patterns": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "description": {"type": "string"},
                "metadata": {"type": "object"},
                "session_id": {"type": "string"},
                "task_description": {"type": "string"},
                "summary": {"type": "string"},
                "key_insights": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "skills_used": {
                    "type": "array",
                    "items": {"type": "integer"},
                },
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
                "level": {
                    "type": "string",
                    "enum": ["l1", "l2", "skills", "archive"],
                    "description": "Memory level to query.",
                },
                "limit": {"type": "integer"},
                "category": {"type": "string"},
                "source": {"type": "string"},
            },
            "required": ["level"],
        },
    },
}
