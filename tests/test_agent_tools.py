import asyncio
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from agent.config import AgentConfig
from agent.tools import ToolContext, ToolRegistry, WorkspaceSecurity


@pytest.fixture()
def tool_config(tmp_path: Path) -> AgentConfig:
    workspace = tmp_path / "workspace"
    temp = tmp_path / "temp"
    workspace.mkdir()
    temp.mkdir()
    return AgentConfig(
        workspace_root=str(workspace),
        allowed_roots=[str(workspace), str(temp)],
        denied_patterns=[r"config\.json$", r"\.env$"],
    )


@pytest.fixture()
def registry(tool_config: AgentConfig) -> ToolRegistry:
    return ToolRegistry(ToolContext(config=tool_config))


def test_tool_registry_has_phase1_tools(registry: ToolRegistry) -> None:
    assert {"code_run", "file_read", "file_write", "file_patch"}.issubset(registry.tools)

    schemas = registry.get_schema()
    names = {schema["function"]["name"] for schema in schemas}
    assert {"code_run", "file_read", "file_write", "file_patch"}.issubset(names)
    for schema in schemas:
        assert schema["type"] == "function"
        assert schema["function"]["description"]
        assert schema["function"]["parameters"]["type"] == "object"
        assert isinstance(schema["function"]["parameters"].get("required", []), list)


def test_workspace_security_allows_workspace_path(tool_config: AgentConfig) -> None:
    security = WorkspaceSecurity(tool_config)

    resolved = security.resolve_path("notes/example.txt")

    assert resolved == (Path(tool_config.workspace_root) / "notes" / "example.txt").resolve()


def test_workspace_security_rejects_denied_pattern(tool_config: AgentConfig) -> None:
    security = WorkspaceSecurity(tool_config)

    with pytest.raises(PermissionError, match="denied pattern"):
        security.resolve_path("config.json")
    with pytest.raises(PermissionError, match="denied pattern"):
        security.resolve_path("secrets/.env")


def test_file_write_and_read_round_trip(registry: ToolRegistry) -> None:
    write_result = registry.execute(
        "file_write",
        {"path": "docs/hello.txt", "content": "one\ntwo\nthree\n"},
    )

    assert write_result["status"] == "ok"
    assert write_result["bytes_written"] == len("one\ntwo\nthree\n".encode("utf-8"))

    read_result = registry.execute("file_read", {"path": "docs/hello.txt", "start": 2, "count": 1})

    assert read_result["status"] == "ok"
    assert read_result["content"] == "two\n"
    assert read_result["lines"] == 1
    assert read_result["truncated"] is True


def test_file_patch_replaces_unique_content(registry: ToolRegistry) -> None:
    registry.execute("file_write", {"path": "patch.txt", "content": "alpha\nbeta\ngamma\n"})

    patch_result = registry.execute(
        "file_patch",
        {"path": "patch.txt", "old_content": "beta", "new_content": "BETA"},
    )
    read_result = registry.execute("file_read", {"path": "patch.txt"})

    assert patch_result == {"status": "ok", "replacements": 1}
    assert read_result["content"] == "alpha\nBETA\ngamma\n"


def test_file_patch_rejects_non_unique_content(registry: ToolRegistry) -> None:
    registry.execute("file_write", {"path": "dupe.txt", "content": "same\nsame\n"})

    patch_result = registry.execute(
        "file_patch",
        {"path": "dupe.txt", "old_content": "same", "new_content": "different"},
    )

    assert patch_result["status"] == "error"
    assert "unique" in patch_result["msg"]
    assert patch_result["replacements"] == 2


def test_code_run_executes_python(registry: ToolRegistry) -> None:
    result = registry.execute("code_run", {"code": "print('hello')", "type": "python"})

    assert result["status"] == "ok"
    assert "hello" in result["stdout"]
    assert result["exit_code"] == 0
    assert result["duration_ms"] >= 0


def test_code_run_respects_timeout(registry: ToolRegistry) -> None:
    result = registry.execute("code_run", {"code": "while True:\n    pass", "timeout": 1})

    assert result["status"] == "timeout"
    assert result["exit_code"] is None
    assert result["duration_ms"] >= 0


def test_security_rejects_path_outside_allowed_roots(tool_config: AgentConfig) -> None:
    security = WorkspaceSecurity(tool_config)

    with pytest.raises(PermissionError, match="outside allowed roots"):
        security.resolve_path("../../../etc/passwd")


# ---------------------------------------------------------------------------
# Phase-2 BBS and memory tools
# ---------------------------------------------------------------------------


def test_registry_includes_phase2_tools(registry: ToolRegistry) -> None:
    assert {"bbs_post", "bbs_read", "memory_update", "memory_query"}.issubset(registry.tools)

    names = {schema["function"]["name"] for schema in registry.get_schema()}
    assert {"bbs_post", "bbs_read", "memory_update", "memory_query"}.issubset(names)


def test_bbs_post_calls_agent_bbs_and_returns_post_id(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    post_mock = AsyncMock(return_value=42)
    monkeypatch.setattr("agent.tools.AgentBBS.post", post_mock)

    result = registry.execute(
        "bbs_post",
        {"author": "alice", "title": "hello", "content": "world", "tags": ["qa"]},
    )

    assert result == {"status": "ok", "post_id": 42}
    post_mock.assert_awaited_once_with(
        author="alice", title="hello", content="world", tags=["qa"]
    )


def test_bbs_post_without_tags_defaults_to_none(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    post_mock = AsyncMock(return_value=7)
    monkeypatch.setattr("agent.tools.AgentBBS.post", post_mock)

    result = registry.execute(
        "bbs_post", {"author": "bob", "title": "t", "content": "c"}
    )

    assert result == {"status": "ok", "post_id": 7}
    post_mock.assert_awaited_once_with(author="bob", title="t", content="c", tags=None)


def test_bbs_read_calls_get_posts_and_returns_posts(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    posts = [{"id": 2, "title": "b"}, {"id": 1, "title": "a"}]
    get_posts_mock = AsyncMock(return_value=posts)
    monkeypatch.setattr("agent.tools.AgentBBS.get_posts", get_posts_mock)

    result = registry.execute(
        "bbs_read", {"since_id": 5, "limit": 3, "tags": ["qa"]}
    )

    assert result == {"status": "ok", "posts": posts}
    get_posts_mock.assert_awaited_once_with(since_id=5, limit=3, tags=["qa"])


def test_bbs_read_uses_defaults_when_args_missing(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    get_posts_mock = AsyncMock(return_value=[])
    monkeypatch.setattr("agent.tools.AgentBBS.get_posts", get_posts_mock)

    result = registry.execute("bbs_read", {})

    assert result == {"status": "ok", "posts": []}
    get_posts_mock.assert_awaited_once_with(since_id=0, limit=10, tags=None)


def test_memory_update_l1_dispatches_to_upsert_insight(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = AsyncMock(return_value=None)
    monkeypatch.setattr("agent.tools.MemorySystem.upsert_l1_insight", mock)

    result = registry.execute(
        "memory_update",
        {
            "level": "l1",
            "key": "k1",
            "value": "v1",
            "category": "ops",
            "priority": 5,
        },
    )

    assert result == {"status": "ok"}
    mock.assert_awaited_once_with(
        key="k1", value="v1", category="ops", priority=5, expires_at=None
    )


def test_memory_update_l2_dispatches_to_upsert_fact(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = AsyncMock(return_value=None)
    monkeypatch.setattr("agent.tools.MemorySystem.upsert_l2_fact", mock)

    result = registry.execute(
        "memory_update",
        {
            "level": "l2",
            "fact_key": "prefs",
            "fact_value": {"theme": "dark"},
            "source": "agent",
            "confidence": 0.7,
            "verified": True,
        },
    )

    assert result == {"status": "ok"}
    mock.assert_awaited_once_with(
        fact_key="prefs",
        fact_value={"theme": "dark"},
        source="agent",
        confidence=0.7,
        verified=True,
    )


def test_memory_update_skill_dispatches_to_learn_skill(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = AsyncMock(return_value=None)
    monkeypatch.setattr("agent.tools.MemorySystem.learn_skill", mock)

    result = registry.execute(
        "memory_update",
        {
            "level": "skill",
            "name": "triage",
            "content": "steps",
            "trigger_patterns": ["error"],
            "description": "debug",
            "category": "ops",
            "metadata": {"src": "manual"},
        },
    )

    assert result == {"status": "ok"}
    mock.assert_awaited_once_with(
        name="triage",
        content="steps",
        trigger_patterns=["error"],
        description="debug",
        category="ops",
        metadata={"src": "manual"},
    )


def test_memory_update_archive_dispatches_to_archive_session(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = AsyncMock(return_value=None)
    monkeypatch.setattr("agent.tools.MemorySystem.archive_session", mock)

    result = registry.execute(
        "memory_update",
        {"level": "archive", "session_id": "s1", "summary": "done"},
    )

    assert result == {"status": "ok"}
    mock.assert_awaited_once()
    assert mock.await_args.kwargs["session_id"] == "s1"
    assert mock.await_args.kwargs["summary"] == "done"


def test_memory_update_rejects_unknown_level(registry: ToolRegistry) -> None:
    result = registry.execute("memory_update", {"level": "l9"})

    assert result["status"] == "error"
    assert "level" in result["msg"]


def test_memory_query_l1_dispatches_to_get_insights(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [{"key": "k1", "value": "v1"}]
    mock = AsyncMock(return_value=rows)
    monkeypatch.setattr("agent.tools.MemorySystem.get_l1_insights", mock)

    result = registry.execute(
        "memory_query", {"level": "l1", "category": "ops", "limit": 4}
    )

    assert result == {"status": "ok", "items": rows}
    mock.assert_awaited_once_with(category="ops", limit=4)


def test_memory_query_l2_dispatches_to_get_facts(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [{"fact_key": "f"}]
    mock = AsyncMock(return_value=rows)
    monkeypatch.setattr("agent.tools.MemorySystem.get_l2_facts", mock)

    result = registry.execute(
        "memory_query", {"level": "l2", "source": "system", "limit": 5}
    )

    assert result == {"status": "ok", "items": rows}
    mock.assert_awaited_once_with(source="system", limit=5)


def test_memory_query_skills_dispatches_to_list_skills(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [{"name": "skill"}]
    mock = AsyncMock(return_value=rows)
    monkeypatch.setattr("agent.tools.MemorySystem.list_skills", mock)

    result = registry.execute(
        "memory_query", {"level": "skills", "category": "ops", "limit": 6}
    )

    assert result == {"status": "ok", "items": rows}
    mock.assert_awaited_once_with(category="ops", limit=6)


def test_memory_query_archive_dispatches_to_get_archive(
    registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [{"session_id": "s1"}]
    mock = AsyncMock(return_value=rows)
    monkeypatch.setattr("agent.tools.MemorySystem.get_l4_archive", mock)

    result = registry.execute("memory_query", {"level": "archive", "limit": 2})

    assert result == {"status": "ok", "items": rows}
    mock.assert_awaited_once_with(limit=2)


def test_memory_query_rejects_unknown_level(registry: ToolRegistry) -> None:
    result = registry.execute("memory_query", {"level": "bogus"})

    assert result["status"] == "error"
    assert "level" in result["msg"]


def test_async_tool_errors_when_running_loop_exists(registry: ToolRegistry) -> None:
    async def call_in_loop() -> dict:
        return registry.execute("bbs_read", {})

    result = asyncio.run(call_in_loop())

    assert result["status"] == "error"
    assert "loop" in result["msg"].lower()
