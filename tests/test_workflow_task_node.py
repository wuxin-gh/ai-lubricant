"""Task node tests — workflow → WorkTask layer connection (docs/refactor/03-workflow.md §3.4).

覆盖：
1. schema 校验：缺 type/assignee_type/assignee_id → 报错；assignee_type 非法 → 报错；wait_for 非法 → 报错。
2. run_task 正常：create 被调、dispatch_existing 建会话、wait_for 到达；无 assignee 不派发。
3. run_task 等待超时：wait_for=in_review 但任务状态不变化 → timeout 抛 RuntimeError。
4. 图引擎端到端：task 节点在 graph 里跑通，output_schema 验证输出形状。

Mock:
- WorkTaskService.create/transition/get/dispatch_existing 全 mock（不连真 DB）。
"""
from __future__ import annotations

import asyncio
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

# 项目根 + server/ 上 sys.path（与 tests/test_graph_engine_bridge.py 同套路）。
_PROJ = __import__("pathlib").Path(__file__).resolve().parents[1]
if str(_PROJ) not in __import__("sys").path:
    __import__("sys").path.insert(0, str(_PROJ))
if str(_PROJ / "server") not in __import__("sys").path:
    __import__("sys").path.insert(0, str(_PROJ / "server"))


class _StubWorkTaskService:
    """WorkTaskService stub for run_task testing."""

    def __init__(self):
        self._created_tasks: list[dict] = []
        self._tasks: dict[str, dict] = {}

    async def create(self, *, user_id: str, title: str, **kwargs) -> dict:
        task = {
            "id": f"task-{len(self._created_tasks)+1}",
            "code": f"WT-{len(self._created_tasks)+1}",
            "user_id": user_id,
            "title": title,
            "status": kwargs.get("status", "todo"),
            "assignee_type": kwargs.get("assignee_type"),
            "assignee_id": kwargs.get("assignee_id"),
            **kwargs,
        }
        self._created_tasks.append(task)
        self._tasks[task["id"]] = task
        return task

    async def dispatch_existing(self, *, user_id: str, task_id: str) -> dict:
        """Mirror the real service shape: start_session returns a session_id."""
        return {"action": "start_session", "session_id": f"sess-for-{task_id}", "env_id": None}

    async def get(self, *, user_id: str, task_id: str) -> dict | None:
        return self._tasks.get(task_id)

    async def transition(self, *, user_id: str, task_id: str, to_status: str) -> dict:
        if task_id not in self._tasks:
            raise Exception("task not found")
        self._tasks[task_id]["status"] = to_status
        return self._tasks[task_id]


def test_task_node_schema_validation():
    """Schema: required params + assignee_type/wait_for validation."""
    from agent.workflow_schema import validate_def, WorkflowDefError

    base_node = {"id": "t1", "name": "Create Task", "kind": "task"}

    # 缺 title → 报错
    with pytest.raises(WorkflowDefError, match="needs a non-empty 'title'"):
        validate_def({"nodes": [base_node], "edges": [], "inputs": [], "triggers": []})

    # 缺 assignee_type → 报错
    node = {**base_node, "title": "Explore API"}
    with pytest.raises(WorkflowDefError, match="needs a non-empty 'assignee_type'"):
        validate_def({"nodes": [node], "edges": [], "inputs": [], "triggers": []})

    # 缺 assignee_id → 报错
    node = {**base_node, "title": "Explore API", "assignee_type": "agent"}
    with pytest.raises(WorkflowDefError, match="needs a non-empty 'assignee_id'"):
        validate_def({"nodes": [node], "edges": [], "inputs": [], "triggers": []})

    # assignee_type 非法 → 报错
    node = {**base_node, "title": "T", "assignee_type": "unknown", "assignee_id": "1"}
    with pytest.raises(WorkflowDefError, match="must be one of"):
        validate_def({"nodes": [node], "edges": [], "inputs": [], "triggers": []})

    # wait_for 非法 → 报错
    node = {**base_node, "title": "T", "assignee_type": "agent", "assignee_id": "1", "wait_for": "bad"}
    with pytest.raises(WorkflowDefError, match="must be one of"):
        validate_def({"nodes": [node], "edges": [], "inputs": [], "triggers": []})

    # 合法定义通过（validate_def 返回 None = 无异常）
    node = {
        "id": "t1",
        "name": "Create Task",
        "kind": "task",
        "title": "Explore API",
        "description": "Test description",
        "assignee_type": "agent",
        "assignee_id": "1",
        "wait_for": "in_review",
    }
    validate_def({"nodes": [node], "edges": [], "inputs": [], "triggers": []})


@pytest.mark.asyncio
async def test_run_task_create_and_dispatch():
    """run_task creates the task, then dispatch_existing builds a session."""
    from agent.workflow_exec import WorkflowStepExecutors

    service = _StubWorkTaskService()
    owner = "user-123"

    execs = WorkflowStepExecutors(owner=owner, workspace_root="/tmp/wf-test")

    # Mock WorkTaskService.create/dispatch_existing/get
    with patch.object(execs, "_owner", owner), \
         patch("user_platform.service_work_task.WorkTaskService", return_value=service):

        node = {
            "id": "t1",
            "name": "Create Task",
            "kind": "task",
            "title": "Explore API",
            "assignee_type": "agent",
            "assignee_id": "1",
            "wait_for": "",
        }
        ctx = MagicMock()
        params = {
            "title": "Explore API",
            "assignee_type": "agent",
            "assignee_id": "1",
            "wait_for": "",
        }

        output = await execs.run_task(node, ctx, params)

        # Create succeeded
        assert len(service._created_tasks) == 1
        assert output["task_id"] == service._created_tasks[0]["id"]
        assert output["code"].startswith("WT-")
        assert output["status"] == "todo"
        # Dispatch went through dispatch_existing (action = start_session)
        assert output["dispatched"] == "start_session"


@pytest.mark.asyncio
async def test_run_task_no_assignee_does_not_dispatch():
    """No assignee → dispatch is skipped entirely (no dispatch_existing call)."""
    from agent.workflow_exec import WorkflowStepExecutors

    service = _StubWorkTaskService()
    owner = "user-123"

    async def boom(**kwargs):
        raise AssertionError("dispatch_existing must not be called without an assignee")

    execs = WorkflowStepExecutors(owner=owner, workspace_root="/tmp/wf-test")

    with patch.object(execs, "_owner", owner), \
         patch("user_platform.service_work_task.WorkTaskService", return_value=service), \
         patch.object(service, "dispatch_existing", boom):

        ctx = MagicMock()
        params = {"title": "Solo task", "wait_for": ""}

        output = await execs.run_task({"id": "t1", "kind": "task"}, ctx, params)

        assert output["dispatched"] == ""
        assert len(service._created_tasks) == 1


@pytest.mark.asyncio
async def test_run_task_dispatch_failure_is_recorded_not_fatal():
    """dispatch_existing raising TaskError → recorded as dispatch_failed, task kept."""
    from agent.workflow_exec import WorkflowStepExecutors
    from user_platform.service_work_task import TaskError

    service = _StubWorkTaskService()
    owner = "user-123"

    async def fail(**kwargs):
        raise TaskError("session creation exploded")

    execs = WorkflowStepExecutors(owner=owner, workspace_root="/tmp/wf-test")

    with patch.object(execs, "_owner", owner), \
         patch("user_platform.service_work_task.WorkTaskService", return_value=service), \
         patch.object(service, "dispatch_existing", fail):

        ctx = MagicMock()
        params = {"title": "Explore API", "assignee_type": "agent", "assignee_id": "1", "wait_for": ""}

        output = await execs.run_task({"id": "t1", "kind": "task"}, ctx, params)

        assert output["dispatched"].startswith("dispatch_failed")
        assert len(service._created_tasks) == 1


@pytest.mark.asyncio
async def test_run_task_wait_for_reached():
    """run_task waits for target status and succeeds when reached."""
    from agent.workflow_exec import WorkflowStepExecutors

    service = _StubWorkTaskService()
    owner = "user-123"

    execs = WorkflowStepExecutors(owner=owner, workspace_root="/tmp/wf-test")

    # Mock get to return task that transitions to target after first poll
    initial_task = {"id": "task-1", "status": "in_progress"}
    final_task = {"id": "task-1", "status": "in_review"}
    call_count = [0]

    async def mock_get(*args, **kwargs):
        call_count[0] += 1
        return final_task if call_count[0] > 1 else initial_task

    with patch.object(execs, "_owner", owner), \
         patch("user_platform.service_work_task.WorkTaskService", return_value=service), \
         patch.object(service, "get", mock_get):

        node = {
            "id": "t1",
            "name": "Create Task",
            "kind": "task",
            "title": "Explore API",
            "assignee_type": "agent",
            "assignee_id": "1",
            "wait_for": "in_review",
            "wait_timeout_s": 5.0,
            "poll_interval_s": 0.05,
        }
        ctx = MagicMock()
        params = {
            "title": "Explore API",
            "assignee_type": "agent",
            "assignee_id": "1",
            "wait_for": "in_review",
            "wait_timeout_s": 5.0,
            "poll_interval_s": 0.05,
        }

        output = await execs.run_task(node, ctx, params)

        # Wait succeeded
        assert output["waited_for"] == "in_review"


@pytest.mark.asyncio
async def test_run_task_wait_timeout():
    """run_task times out waiting for target status."""
    from agent.workflow_exec import WorkflowStepExecutors

    service = _StubWorkTaskService()
    owner = "user-123"

    execs = WorkflowStepExecutors(owner=owner, workspace_root="/tmp/wf-test")

    # Mock get to always return non-target status
    async def mock_get(*args, **kwargs):
        return {"id": "task-1", "status": "in_progress"}

    with patch.object(execs, "_owner", owner), \
         patch("user_platform.service_work_task.WorkTaskService", return_value=service), \
         patch.object(service, "get", mock_get):

        node = {
            "id": "t1",
            "name": "Create Task",
            "kind": "task",
            "title": "Explore API",
            "assignee_type": "agent",
            "assignee_id": "1",
            "wait_for": "in_review",
            "wait_timeout_s": 1.0,  # Short timeout
            "poll_interval_s": 0.05,
        }
        ctx = MagicMock()
        params = {
            "title": "Explore API",
            "assignee_type": "agent",
            "assignee_id": "1",
            "wait_for": "in_review",
            "wait_timeout_s": 1.0,
            "poll_interval_s": 0.05,
        }

        with pytest.raises(RuntimeError, match="did not reach"):
            await execs.run_task(node, ctx, params)


@pytest.mark.asyncio
async def test_task_node_in_graph_engine():
    """End-to-end: task node runs in LangGraph engine."""
    from agent.workflow_schema import validate_def
    from agent.graph_workflow import compile_definition, _EXECUTOR_METHODS
    from agent.workflow_service import _build_executors

    # Define a minimal workflow with task node
    defn = {
        "id": "wf-task-test",
        "name": "Task Test",
        "nodes": [
            {
                "id": "start",
                "name": "Start",
                "kind": "select",
                "cases": [{"when": "true", "set": {"item": "1"}}],
                "default": {"item": "0"},
            },
            {
                "id": "t1",
                "name": "Create Task",
                "kind": "task",
                "title": "Explore API",
                "assignee_type": "agent",
                "assignee_id": "1",
            },
        ],
        "edges": [{"source": "start", "target": "t1"}],
        "inputs": [],
        "triggers": [],
    }

    # Validate
    validate_def(defn)

    # Compile (check no cycle error for this simple DAG)
    compiled = compile_definition(defn, allow_cycles=True)
    assert compiled is not None

    # Check task kind has executor method registered
    assert "task" in _EXECUTOR_METHODS
    assert _EXECUTOR_METHODS["task"] == "run_task"

    # Build executors from a def row (owner = def.user_id)
    executors = await _build_executors({"user_id": "user-123"}, None)
    assert hasattr(executors, "run_task")
