"""capability_call 三件治盲猜的机制单测：方法目录 / 参数别名 / 缺参自动补。

背景（TASK-004）：任务会话里模型看不见方法签名，一轮会话 5 处瞎猜——
``kb/list`` 猜方法名（unknown tool）、``squad.list``/``kb.search`` 漏必填
``project_id``、``collab.comment.add`` 传不存在的 ``created_by``/
``requester_id``，每猜错一次烧一轮。目录注入/别名改写/自动补全分别在
system prompt、缺参校验前兜住这三类错。

纯函数（目录生成、别名改写）直接测；执行链路用 AsyncMock 的 MCP runtime
照 ``tests/test_agent_tools.py`` 的既有模式打桩。
"""
import asyncio
import os
import sys
import uuid as _uuid
from unittest.mock import AsyncMock

import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from agent_service_v2.config import AgentConfig
from agent_service_v2.tools import (
    ToolContext,
    ToolRegistry,
    apply_capability_param_aliases,
    capability_method_catalog,
)


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def tool_config(tmp_path) -> AgentConfig:
    workspace = tmp_path / "workspace"
    temp = tmp_path / "temp"
    workspace.mkdir()
    temp.mkdir()
    return AgentConfig(
        workspace_root=str(workspace),
        allowed_roots=[str(workspace), str(temp)],
    )


def _make_registry(tool_config, *, owner_user_id=None, agent_id=None) -> ToolRegistry:
    return ToolRegistry(ToolContext(config=tool_config), agent_id=agent_id, owner_user_id=owner_user_id)


async def _noop_seed(*_args, **_kwargs) -> None:
    """SOP 落盘依赖 file_memory 的 agent 目录结构，测试里让它整体短路。"""
    return None


# 真实注册表的两行样本（照 squad_methods / kb/methods 的 params_schema 抄）。
_SQUAD_INDEX = [
    {
        "service": "squad",
        "method_names": ["list", "create"],
        "methods": [
            {
                "name": "list",
                "description": "列出项目下的协作小队",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string"},
                        "enabled_only": {"type": "boolean"},
                    },
                    "required": ["project_id"],
                },
            },
            {
                "name": "create",
                "description": "新建小队",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string"},
                        "name": {"type": "string"},
                        "created_by": {"type": "string"},  # 真实存在的 created_by，不是别名场景
                    },
                    "required": ["project_id", "name"],
                },
            },
        ],
    }
]

_KB_INDEX = [
    {
        "service": "kb",
        "method_names": ["search"],
        "methods": [
            {
                "name": "search",
                "description": "项目 wiki 检索",
                "input_schema": {
                    "type": "object",
                    "properties": {"project_id": {"type": "string"}, "q": {"type": "string"}},
                    "required": ["project_id", "q"],
                },
            }
        ],
    }
]


# ---------------------------------------------------------------------------
# 目录生成（纯函数）
# ---------------------------------------------------------------------------


def test_catalog_lists_required_params_and_skips_browser() -> None:
    index = [
        *_KB_INDEX,
        *_SQUAD_INDEX,
        {
            # browser 类走聚合 web 工具，绝不进目录（避免教出第二种拼法）。
            "service": "cdp-bridge",
            "browser": True,
            "method_names": ["browser_execute_js"],
            "methods": [{"name": "browser_execute_js", "input_schema": {
                "type": "object", "properties": {"script": {"type": "string"}},
                "required": ["script"],
            }}],
        },
        # 无方法的服务不占行。
        {"service": "empty", "method_names": [], "methods": []},
    ]
    text = capability_method_catalog(index)
    assert text.startswith("[Available Capability Methods]")
    assert "kb.search(project_id, q)" in text
    assert "squad.list(project_id)" in text
    assert "squad.create(project_id, name)" in text
    # 无必填的方法也要给出空括号形态（拼法一眼可见）。
    assert "cdp-bridge" not in text
    assert "empty" not in text
    # 必填之外的可选参数不进目录（控制长度）。
    assert "enabled_only" not in text


def test_catalog_first_class_toggle() -> None:
    index = [
        {
            "service": "squad",
            "first_class": True,
            "methods": [
                {"name": "list", "input_schema": {
                    "type": "object", "properties": {"project_id": {"type": "string"}},
                    "required": ["project_id"],
                }}
            ],
        },
        *_KB_INDEX,
    ]
    # server 侧已把平台域升为一级工具 → 目录只列 capability_call 路由的域。
    text = capability_method_catalog(index, include_first_class=False)
    assert "squad" not in text
    assert "kb.search(project_id, q)" in text
    # 节点侧没有升级逻辑 → 全列。
    text_all = capability_method_catalog(index, include_first_class=True)
    assert "squad.list(project_id)" in text_all


def test_catalog_skips_required_ghost_keys() -> None:
    """required 里有但 properties 没声明的键（投影漂移）不能进目录。"""
    text = capability_method_catalog([{
        "service": "x",
        "methods": [{"name": "m", "input_schema": {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "required": ["a", "ghost"],
        }}],
    }])
    assert "x.m(a)" in text
    assert "ghost" not in text


def test_catalog_empty_index_returns_empty_string() -> None:
    assert capability_method_catalog([]) == ""
    assert capability_method_catalog(None) == ""
    assert capability_method_catalog([{"service": "kb", "browser": True, "methods": [
        {"name": "search", "input_schema": {}}
    ]}]) == ""


def test_catalog_samples_domains_when_over_budget() -> None:
    """超上限：按域抽样 + 总数提示，整体行数有界。"""
    methods = [
        {"name": f"m{i}", "input_schema": {
            "type": "object",
            "properties": {"project_id": {"type": "string"}},
            "required": ["project_id"],
        }}
        for i in range(120)
    ]
    index = [
        {"service": f"svc{i}", "methods": methods, "method_names": [m["name"] for m in methods]}
        for i in range(3)
    ]
    text = capability_method_catalog(index, max_lines=150)
    lines = text.splitlines()
    # 头两行 + 每域（组名 + K 个方法 + 溢出提示）+ 段尾提示，恒有界。
    assert len(lines) <= 150 + 3 * 3 + 5
    assert "more methods in svc0" in text
    assert "按域抽样" in text
    assert "svc1.m0(project_id)" in text  # 每域都保住开头几个
    assert "svc2.m119" not in text  # 抽样截断生效


# ---------------------------------------------------------------------------
# 参数别名改写（纯函数）
# ---------------------------------------------------------------------------


_COMMENT_ADD_SCHEMA = {
    "type": "object",
    "properties": {
        "user_id": {"type": "string"},
        "task_id": {"type": "string"},
        "body": {"type": "string"},
        "author_type": {"type": "string"},
        "author_id": {"type": "string"},
    },
    "required": ["user_id", "task_id", "body"],
}


def test_alias_maps_created_by_to_user_id() -> None:
    """TASK-004 复现：collab.comment.add 传 created_by/requester_id 都不存在。

    created_by 先落到必填 user_id；requester_id 再落到第二目标 author_id——
    两个错误名都消化掉，不会带着未知参数打到服务端 400。
    """
    out, applied = apply_capability_param_aliases(
        _COMMENT_ADD_SCHEMA,
        {"task_id": "t1", "body": "hi", "created_by": "u9", "requester_id": "u9"},
    )
    assert out == {"task_id": "t1", "body": "hi", "user_id": "u9", "author_id": "u9"}
    assert ("created_by", "user_id") in applied
    assert ("requester_id", "author_id") in applied


def test_alias_falls_to_second_target_when_first_filled() -> None:
    out, applied = apply_capability_param_aliases(
        _COMMENT_ADD_SCHEMA,
        {"user_id": "owner", "created_by": "u9", "task_id": "t1", "body": "hi"},
    )
    # 目标 user_id 已被显式填 → 落到第二目标 author_id（可选身份键）。
    assert out["author_id"] == "u9"
    assert out["user_id"] == "owner"  # 显式值绝不覆盖
    assert ("created_by", "author_id") in applied


def test_alias_skips_when_alias_name_is_real_property() -> None:
    """squad.create 自己声明了 created_by —— 合法属性绝不改名。"""
    schema = _SQUAD_INDEX[0]["methods"][1]["input_schema"]
    out, applied = apply_capability_param_aliases(
        schema, {"project_id": "p", "name": "n", "created_by": "u1"},
    )
    assert out["created_by"] == "u1"
    assert applied == []


def test_alias_skips_when_target_absent_from_schema() -> None:
    """目标参数不在 schema 里（如方法没有 author_id）→ 不动，交给服务端报错。"""
    schema = {"type": "object", "properties": {"q": {"type": "string"}}}
    out, applied = apply_capability_param_aliases(schema, {"created_by": "u1", "q": "x"})
    assert out == {"created_by": "u1", "q": "x"}
    assert applied == []


def test_alias_issue_id_to_task_id_and_noop_without_schema() -> None:
    out, applied = apply_capability_param_aliases(
        _COMMENT_ADD_SCHEMA, {"issue_id": "i1", "task_id": "t1", "body": "b", "user_id": "u"},
    )
    # task_id 已显式填 → issue_id 无处可落，保持原样。
    assert out["issue_id"] == "i1"
    assert applied == []
    out2, applied2 = apply_capability_param_aliases(
        _COMMENT_ADD_SCHEMA, {"issue_id": "i1", "body": "b", "user_id": "u"},
    )
    assert out2["task_id"] == "i1"
    assert ("issue_id", "task_id") in applied2
    # schema 缺失 → 纯透传。
    out3, applied3 = apply_capability_param_aliases(None, {"created_by": "u1"})
    assert out3 == {"created_by": "u1"} and applied3 == []


# ---------------------------------------------------------------------------
# 缺参自动补（执行层）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_autofill_fills_project_id_from_session_issue(tool_config) -> None:
    """squad.list({}) 漏 project_id：会话绑定的 issue 反查补上（TASK-004 主症状）。"""
    registry = _make_registry(tool_config)
    registry._maybe_seed_mcp_sop = _noop_seed  # type: ignore[method-assign]
    runtime = AsyncMock()
    runtime.call_tool = AsyncMock(return_value={"status": "ok"})
    registry.set_mcp_runtime(runtime, capability_index=_SQUAD_INDEX)
    registry.set_capability_autofill_context(
        session_issue={"id": str(_uuid.uuid4()), "project_id": "proj-1", "user_id": "owner-1"},
        session_task_id="task-9",
    )

    ok = await registry.execute("capability_call", {"name": "squad.list", "args": {}})
    assert ok["status"] == "ok"
    runtime.call_tool.assert_awaited_once_with("squad__list", {"project_id": "proj-1"})


@pytest.mark.asyncio
async def test_autofill_never_overrides_explicit_values(tool_config) -> None:
    registry = _make_registry(tool_config)
    registry._maybe_seed_mcp_sop = _noop_seed  # type: ignore[method-assign]
    runtime = AsyncMock()
    runtime.call_tool = AsyncMock(return_value={"status": "ok"})
    registry.set_mcp_runtime(runtime, capability_index=_SQUAD_INDEX)
    registry.set_capability_autofill_context(
        session_issue={"id": "i1", "project_id": "proj-1"},
        session_task_id="task-9",
    )

    await registry.execute(
        "capability_call",
        {"name": "squad.create", "args": {"name": "n1", "project_id": "explicit"}},
    )
    # 显式 project_id 保留；未显式传的必填不被自动补（自动补只管身份类三键）。
    runtime.call_tool.assert_awaited_once_with(
        "squad__create", {"name": "n1", "project_id": "explicit"},
    )


@pytest.mark.asyncio
async def test_autofill_requires_declared_params_only(tool_config) -> None:
    """schema 没声明的身份键不补（服务端会拒绝未声明字段，补了反而 400）。"""
    registry = _make_registry(tool_config)
    registry._maybe_seed_mcp_sop = _noop_seed  # type: ignore[method-assign]
    runtime = AsyncMock()
    runtime.call_tool = AsyncMock(return_value={"status": "ok"})
    registry.set_mcp_runtime(
        runtime,
        capability_index=[{
            "service": "cdp-bridge",
            "methods": [{"name": "browser_execute_js", "input_schema": {
                "type": "object",
                "properties": {"script": {"type": "string"}},
                "required": ["script"],
            }}],
        }],
    )
    registry.set_capability_autofill_context(
        session_issue={"id": "i1", "project_id": "proj-1"}, session_task_id="t",
    )

    result = await registry.execute(
        "capability_call", {"name": "cdp-bridge.browser_execute_js", "args": {}},
    )
    assert result["status"] == "error"
    assert result["code"] == "missing_required_params"
    runtime.call_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_autofill_user_id_falls_back_to_owner(tool_config) -> None:
    """user_id 兜底链：owner_user_id（发起者）优先于 issue owner。"""
    registry = _make_registry(tool_config, owner_user_id="caller-1")
    registry._maybe_seed_mcp_sop = _noop_seed  # type: ignore[method-assign]
    runtime = AsyncMock()
    runtime.call_tool = AsyncMock(return_value={"status": "ok"})
    registry.set_mcp_runtime(runtime, capability_index=[{
        "service": "collab",
        "methods": [{
            "name": "comment.add",
            "input_schema": {
                "type": "object",
                "properties": {"user_id": {"type": "string"}, "task_id": {"type": "string"}, "body": {"type": "string"}},
                "required": ["user_id", "task_id", "body"],
            },
        }],
        "method_names": ["comment.add"],
    }])
    registry.set_capability_autofill_context(
        session_issue={"id": "issue-1", "project_id": "p", "user_id": "issue-owner"},
        session_task_id="",
    )

    await registry.execute(
        "capability_call",
        {"name": "collab.comment.add", "args": {"body": "hi"}},
    )
    # user_id ← 发起者；task_id ← 会话绑定的 issue id。
    runtime.call_tool.assert_awaited_once_with(
        "collab__comment.add", {"body": "hi", "user_id": "caller-1", "task_id": "issue-1"},
    )


@pytest.mark.asyncio
async def test_autofill_without_context_keeps_original_error(tool_config) -> None:
    """没有任何上下文（无注入、会话反查无池）：照原样报缺参，不制造幻参数。"""
    registry = _make_registry(tool_config)
    registry._maybe_seed_mcp_sop = _noop_seed  # type: ignore[method-assign]
    registry.context.conversation_id = ""  # 反查入口关闭
    runtime = AsyncMock()
    runtime.call_tool = AsyncMock(return_value={"status": "ok"})
    registry.set_mcp_runtime(runtime, capability_index=_KB_INDEX)

    result = await registry.execute(
        "capability_call", {"name": "kb.search", "args": {"q": "x"}},
    )
    assert result["status"] == "error"
    assert result["code"] == "missing_required_params"
    assert "project_id" in result["msg"]
    runtime.call_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_alias_resolves_before_missing_check(tool_config) -> None:
    """别名改写先于缺参校验：TASK-004 的 created_by 一轮过，不再烧一轮。"""
    registry = _make_registry(tool_config, owner_user_id="caller-1")
    registry._maybe_seed_mcp_sop = _noop_seed  # type: ignore[method-assign]
    runtime = AsyncMock()
    runtime.call_tool = AsyncMock(return_value={"status": "ok"})
    registry.set_mcp_runtime(runtime, capability_index=[{
        "service": "collab",
        "methods": [{
            "name": "comment.add",
            "input_schema": {
                "type": "object",
                "properties": {"user_id": {"type": "string"}, "task_id": {"type": "string"}, "body": {"type": "string"}},
                "required": ["user_id", "task_id", "body"],
            },
        }],
        "method_names": ["comment.add"],
    }])

    await registry.execute(
        "capability_call",
        {"name": "collab.comment.add", "args": {"task_id": "t1", "body": "hi", "created_by": "u9"}},
    )
    # created_by → user_id；task_id 已显式给 → 自动补不再碰它。
    runtime.call_tool.assert_awaited_once_with(
        "collab__comment.add", {"task_id": "t1", "body": "hi", "user_id": "u9"},
    )


# ---------------------------------------------------------------------------
# 会话 issue 反查（server 进程内路径）
# ---------------------------------------------------------------------------


class _FakeConn:
    def __init__(self, issue_id, task_row):
        self._issue_id = issue_id
        self._task_row = task_row

    async def fetchrow(self, sql, *args):
        if "FROM mc_tasks" in sql:
            if not self._issue_id:
                return None
            return {"issue_id": self._issue_id}
        return self._task_row


class _FakePool:
    def __init__(self, issue_id, task_row):
        self._conn = _FakeConn(issue_id, task_row)

    def acquire(self):
        return self

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *exc):
        return False


@pytest.mark.asyncio
async def test_resolve_session_issue_reverse_chain(tool_config, monkeypatch) -> None:
    """conversation_id → mc_tasks.issue_id → mc_work_task（project/owner）。"""
    import db as db_mod

    registry = _make_registry(tool_config)
    registry.context.conversation_id = str(_uuid.uuid4())
    monkeypatch.setattr(
        db_mod.PostgresClient, "pool",
        _FakePool(str(_uuid.uuid4()), {
            "id": "issue-uuid-1", "project_id": "proj-uuid-9", "user_id": "owner-uuid-3",
        }),
    )

    issue = await registry._resolve_session_issue(registry.context.conversation_id)
    assert issue == {
        "id": "issue-uuid-1", "project_id": "proj-uuid-9", "user_id": "owner-uuid-3",
    }
    # 二次调用走缓存（不再触池）。
    issue2 = await registry._resolve_session_issue(registry.context.conversation_id)
    assert issue2 is issue


@pytest.mark.asyncio
async def test_resolve_session_issue_no_pool_or_bad_uuid(tool_config) -> None:
    """无池（节点侧/单测）或 conversation_id 不是 UUID → None，绝不抛。"""
    registry = _make_registry(tool_config)
    registry.context.conversation_id = "not-a-uuid"
    issue = await registry._resolve_session_issue("not-a-uuid")
    assert issue is None
    issue2 = await registry._resolve_session_issue("")
    assert issue2 is None


@pytest.mark.asyncio
async def test_capability_call_autofill_via_reverse_chain(tool_config, monkeypatch) -> None:
    """server 进程内路径全链：未注入上下文时按 conversation_id 反查后补参。"""
    import db as db_mod

    registry = _make_registry(tool_config)
    registry._maybe_seed_mcp_sop = _noop_seed  # type: ignore[method-assign]
    registry.context.conversation_id = str(_uuid.uuid4())
    monkeypatch.setattr(
        db_mod.PostgresClient, "pool",
        _FakePool(str(_uuid.uuid4()), {
            "id": "issue-uuid-2", "project_id": "proj-from-db", "user_id": "owner-db",
        }),
    )
    runtime = AsyncMock()
    runtime.call_tool = AsyncMock(return_value={"status": "ok"})
    registry.set_mcp_runtime(runtime, capability_index=_SQUAD_INDEX)

    ok = await registry.execute("capability_call", {"name": "squad.list", "args": {}})
    assert ok["status"] == "ok"
    runtime.call_tool.assert_awaited_once_with("squad__list", {"project_id": "proj-from-db"})
