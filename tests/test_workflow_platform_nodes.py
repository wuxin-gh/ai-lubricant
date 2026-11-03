"""平台级工作流节点（D-工作流补齐）——schema 校验 + 执行器接线。

G2 补了 8 个 platform-kind（assign_agent / publish_wiki / search_kb / notify /
create_subtask / transition_task / wait_condition / wait_review），这里覆盖「进图
编译 + _EXECUTOR_METHODS 映射完整 + 参数必填校验 + 执行器可被解析」，不 mock 平台
service 的真实副作用（那属于任务内核 / kb 各域自己的测试）。

**不 import 平台的 service 实现**：这些测试只校验工作流引擎这一层（kind 认得、
映射齐、validate_def 的参数规则生效），避免把 kb/task_service 的 DB 依赖拉进来。
"""
import pytest

from agent_service_v2.workflow_schema import NODE_KINDS, _KIND_MIN_PARAMS, validate_def
from agent_service_v2.graph_workflow import _EXECUTOR_METHODS

PLATFORM_KINDS = (
    "assign_agent",
    "publish_wiki",
    "search_kb",
    "notify",
    "create_subtask",
    "transition_task",
    "wait_condition",
    "wait_review",
)


def test_platform_kinds_registered():
    """8 个平台 kind 都在 NODE_KINDS 且 _EXECUTOR_METHODS 有映射。"""
    for kind in PLATFORM_KINDS:
        assert kind in NODE_KINDS, f"{kind} 未进 NODE_KINDS"
        assert kind in _EXECUTOR_METHODS, f"{kind} 未进 _EXECUTOR_METHODS"


def test_platform_kinds_have_required_params():
    """每个平台 kind 在 _KIND_MIN_PARAMS 里，必填参数非空。"""
    for kind in PLATFORM_KINDS:
        req = _KIND_MIN_PARAMS.get(kind)
        assert req is not None, f"{kind} 缺 _KIND_MIN_PARAMS 必填参数"
        assert isinstance(req, tuple) and len(req) > 0, f"{kind} 必填参数为空"


def test_platform_kind_methods_resolve_to_callables():
    """映射到的方法名存在于 WorkflowExecutors（能 getattr 到）。"""
    from agent_service_v2 import workflow_exec

    # 找到执行器类（NodeExecutors Protocol 的实现者）
    import inspect

    mod = workflow_exec
    obj = getattr(mod, "WorkflowExecutors", None) or getattr(mod, "NodeExecutors", None)
    # 如果 module 顶层暴露的是 class，取其方法；否则退化为函数存在性检查
    for kind in PLATFORM_KINDS:
        method = _EXECUTOR_METHODS[kind]
        if obj is not None:
            assert hasattr(obj, method), f"{method} 未定义在 WorkflowExecutors"
        else:
            assert hasattr(mod, method), f"{method} 未定义在 workflow_exec"


def test_validate_def_platform_node_min_params():
    """缺必填参数的平台节点，validate_def 必须报错（不是静默放过）。"""
    base_def = {
        "id": "wf-test",
        "name": "平台节点参数校验",
        "user_id": "00000000-0000-0000-0000-000000000000",
        "inputs": {},
        "nodes": [],
        "edges": [],
        "triggers": [],
    }
    for kind in PLATFORM_KINDS:
        required = _KIND_MIN_PARAMS[kind]
        # 少第一个必填参数
        missing_first = {k: "x" for k in list(required)[1:]} if len(required) > 1 else {}
        node = {"id": f"n-{kind}", "kind": kind, "params": missing_first}
        d = {**base_def, "nodes": [node]}
        with pytest.raises(Exception):
            validate_def(d)