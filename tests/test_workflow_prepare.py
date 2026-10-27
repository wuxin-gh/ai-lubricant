"""数据准备（prepare）段测试 —— validate_prepare + fanout 扇出 + iterate 遍历。

全程离线：假执行器（不连真 PG / 网络），checkpointer 用 InMemorySaver
（monkeypatch ``graph_workflow._get_checkpointer``）。覆盖：

1. validate_prepare：非法 mode / source.kind / as 标识符 → WorkflowDefError；
   合法 prepare 段通过；无 prepare 段 = 存量定义零影响（回归）。
2. fanout：prepare 返回 3 元素 → 3 条独立 run（run_id 各异）；每 run 的
   ``$item``（graph state 的 vars 通道）与 ``$input.<as>`` 都绑到对应元素。
3. fanout 上限：超 MAX_PREPARE_FANOUT_ROWS → 明确 ValueError。
4. iterate：一次 run 内下游对 N 元素各跑一遍，体内节点输出收成**列表**。
5. 无 prepare 段：存量定义行为不变（回归）。

运行：``.venv/Scripts/python.exe -m pytest tests/test_workflow_prepare.py -q``
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

_PROJ = Path(__file__).resolve().parents[1]
if str(_PROJ) not in sys.path:
    sys.path.insert(0, str(_PROJ))
if str(_PROJ / "server") not in sys.path:
    sys.path.insert(0, str(_PROJ / "server"))

from agent.workflow_schema import (
    WorkflowContext,
    WorkflowDefError,
    resolve_value,
    validate_prepare,
    validate_def,
)
from agent import workflow_service, graph_workflow, workflow_store


# ---------------------------------------------------------------------------
# 公共桩
# ---------------------------------------------------------------------------
class _StubExecutors:
    """假执行器：run_<kind> 回 {"ran": node_id, "item": <当遍元素>}，记调用顺序。

    ``run_code_run`` 特殊：prepare.source code_run 要产出数组——这里回
    ``self.code_result``（测试注入），模拟 ``result = [...]``。
    """

    def __init__(self, code_result=None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.code_result = code_result
        # 记录每个节点被跑到时看到的 vars 全量（键名随 prepare.as 变化）。
        self.vars_by_node: dict[str, list] = {}

    def __getattr__(self, name: str):
        if name.startswith("run_"):
            kind = name[len("run_"):]

            async def _run(node, ctx, params):
                nid = str(node.get("id"))
                self.calls.append((nid, kind))
                if kind == "code_run" and nid == "__prepare__":
                    return self.code_result if self.code_result is not None else []
                self.vars_by_node.setdefault(nid, []).append(dict(ctx.vars))
                return {"ran": nid, "vars": dict(ctx.vars)}

            return _run
        raise AttributeError(name)


def _mem_checkpointer(monkeypatch):
    from langgraph.checkpoint.memory import InMemorySaver
    saver = InMemorySaver()
    monkeypatch.setattr(graph_workflow, "_get_checkpointer",
                        _AsyncReturn(saver))
    return saver


class _AsyncReturn:
    """把同步值包成 async 可调用：``await f(*a, **k)`` → 固定值。

    用于替换 ``_build_executors`` / ``get_def`` / ``start_run`` / ``_get_checkpointer``
    这些 async 函数（``unittest.mock.AsyncMock`` 的 side_effect 语义在这里更绕，
    显式包一层更好读）。
    """

    def __init__(self, value):
        self._value = value

    def __call__(self, *a, **k):
        v = self._value

        async def _coro():
            return v
        return _coro()


def _select_node(nid: str, *, output_schema=None) -> dict:
    node = {"id": nid, "name": nid, "kind": "select"}
    if output_schema:
        node["output_schema"] = output_schema
    return node


# ---------------------------------------------------------------------------
# 1. validate_prepare
# ---------------------------------------------------------------------------
def test_validate_prepare_absent_is_noop():
    """无 prepare 段：validate_prepare 直接返回，不报错。"""
    validate_prepare({"nodes": []})  # 不抛
    validate_prepare({})            # 不抛


def test_validate_prepare_valid_fanout():
    prepare = {"mode": "fanout", "source": {"kind": "code_run", "code": "result = [1,2]"}}
    validate_prepare({"nodes": [], "prepare": prepare})
    # 归一化：as 补 item、kind/mode 小写。
    assert prepare["as"] == "item"
    assert prepare["mode"] == "fanout"
    assert prepare["source"]["kind"] == "code_run"


def test_validate_prepare_valid_iterate_account_list():
    prepare = {"mode": "ITERATE", "source": {"kind": "ACCOUNT_LIST", "url": "https://ex.com"}, "as": "row"}
    validate_prepare({"nodes": [], "prepare": prepare})
    assert prepare["mode"] == "iterate"
    assert prepare["source"]["kind"] == "account_list"
    assert prepare["as"] == "row"


def test_validate_prepare_bad_mode():
    with pytest.raises(WorkflowDefError, match="prepare.mode"):
        validate_prepare({"nodes": [], "prepare": {"mode": "loop", "source": {"kind": "code_run", "code": "x"}}})


def test_validate_prepare_bad_source_kind():
    with pytest.raises(WorkflowDefError, match="source.kind"):
        validate_prepare({"nodes": [], "prepare": {"mode": "fanout", "source": {"kind": "web"}}})


def test_validate_prepare_bad_as_identifier():
    with pytest.raises(WorkflowDefError, match="prepare.as"):
        validate_prepare({"nodes": [], "prepare": {
            "mode": "fanout", "source": {"kind": "code_run", "code": "x"}, "as": "1bad"}})


def test_validate_prepare_as_collides_with_node():
    with pytest.raises(WorkflowDefError, match="collides with node id"):
        validate_prepare({"nodes": [{"id": "item", "name": "i", "kind": "select"}],
                          "prepare": {"mode": "fanout", "source": {"kind": "code_run", "code": "x"}}})


def test_validate_def_allows_item_ref_with_prepare():
    """有 prepare 段时，$item.x 是合法引用（item_root 放行）。"""
    defn = {
        "prepare": {"mode": "fanout", "source": {"kind": "code_run", "code": "result = [1]"}},
        "nodes": [{"id": "a", "name": "A", "kind": "code_run",
                   "code": "result = 1", "input_mapping": {"u": "$item.username"}}],
        "edges": [],
    }
    validate_def(defn)  # 不抛


def test_validate_def_rejects_item_ref_without_prepare():
    """无 prepare 段时，$item 仍是未知节点 → 报错（回归：$item 不复活）。"""
    defn = {
        "nodes": [{"id": "a", "name": "A", "kind": "code_run",
                   "code": "result = 1", "input_mapping": {"u": "$item.username"}}],
        "edges": [],
    }
    with pytest.raises(WorkflowDefError, match="item"):
        validate_def(defn)


def test_validate_def_no_prepare_unchanged():
    """存量定义（无 prepare）validate_def 照常通过（回归）。"""
    validate_def({"nodes": [_select_node("a"), _select_node("b")],
                  "edges": [{"source": "a", "target": "b"}]})


# ---------------------------------------------------------------------------
# 2 & 3. fanout —— _run_prepare + 每元素独立 run
# ---------------------------------------------------------------------------
def _stub_execute_deps(monkeypatch, *, executors=None):
    monkeypatch.setattr(workflow_service, "_build_executors",
                        _AsyncReturn(executors or _StubExecutors()))
    monkeypatch.setattr(workflow_store, "record_node", _AsyncReturn(None))
    monkeypatch.setattr(workflow_store, "finish_run", _AsyncReturn(None))
    monkeypatch.setattr(workflow_store, "start_run", _AsyncReturn(0))


@pytest.mark.asyncio
async def test_fanout_three_items_three_runs(monkeypatch):
    """prepare 返回 3 元素 → 3 条独立 run；每 run 的 $item/$input.<as> = 对应元素。"""
    _mem_checkpointer(monkeypatch)
    executors = _StubExecutors(code_result=[{"username": "a"}, {"username": "b"}, {"username": "c"}])
    _stub_execute_deps(monkeypatch, executors=executors)

    seen_run_ids: list[int] = []
    inputs_by_run: dict[int, dict] = {}

    async def _spy_run_definition(defn, *, run_id, args=None, inputs=None, vars=None, **kw):
        seen_run_ids.append(run_id)
        inputs_by_run[run_id] = {"inputs": inputs, "vars": vars}
        return {"nodes": {"a": {"status": "ok"}}}

    monkeypatch.setattr(graph_workflow, "run_definition", _spy_run_definition)
    monkeypatch.setattr(workflow_store, "start_run",
                        _AsyncSeq([101, 102, 103]))
    monkeypatch.setattr(workflow_store, "get_def", _AsyncReturn({
        "id": 55, "version": 1, "user_id": "u1", "retry_on_reboot": False,
        "definition": {
            "prepare": {"mode": "fanout", "source": {"kind": "code_run", "code": "result = [...]"},
                        "as": "acct"},
            "nodes": [_select_node("a")], "edges": [],
        },
    }))

    run_ids = await workflow_service.start_and_run_multi(
        55, args={}, trigger="manual", caller="u1",
    )
    assert run_ids == [101, 102, 103]
    await asyncio.gather(*list(workflow_service._TASKS.values()), return_exceptions=True)
    assert sorted(seen_run_ids) == [101, 102, 103]
    # 每 run 的 vars['acct'] = 对应元素；inputs['acct'] 也注入（$input.acct 路径）。
    got = [inputs_by_run[rid]["vars"].get("acct") for rid in (101, 102, 103)]
    assert got == [{"username": "a"}, {"username": "b"}, {"username": "c"}]
    got_in = [inputs_by_run[rid]["inputs"].get("acct") for rid in (101, 102, 103)]
    assert got_in == [{"username": "a"}, {"username": "b"}, {"username": "c"}]


@pytest.mark.asyncio
async def test_fanout_row_cap(monkeypatch):
    """超 MAX_PREPARE_FANOUT_ROWS → 明确报错（不静默拉起上千 run）。"""
    _mem_checkpointer(monkeypatch)
    big = [{"i": i} for i in range(workflow_service.MAX_PREPARE_FANOUT_ROWS + 5)]
    executors = _StubExecutors(code_result=big)
    _stub_execute_deps(monkeypatch, executors=executors)
    monkeypatch.setattr(workflow_store, "get_def", _AsyncReturn({
        "id": 56, "version": 1, "user_id": "u1", "retry_on_reboot": False,
        "definition": {
            "prepare": {"mode": "fanout", "source": {"kind": "code_run", "code": "result = [...]"}},
            "nodes": [_select_node("a")], "edges": [],
        },
    }))
    with pytest.raises(WorkflowDefError, match="超出上限"):
        await workflow_service.start_and_run_multi(56, args={}, trigger="manual", caller="u1")


@pytest.mark.asyncio
async def test_run_prepare_normalizes_scalar_and_rejects_empty(monkeypatch):
    """标量 → 单元素数组；空数组 → 报错。"""
    def_row = {"id": 1, "user_id": None}
    defn = {"prepare": {"mode": "fanout", "source": {"kind": "code_run", "code": "x"}}, "nodes": []}

    ex_scalar = _StubExecutors(code_result="only")
    got = await workflow_service._run_prepare(def_row, defn, None, None, {}, executors=ex_scalar, inputs={})
    assert got == ["only"]

    ex_empty = _StubExecutors(code_result=[])
    with pytest.raises(WorkflowDefError, match="空数组"):
        await workflow_service._run_prepare(def_row, defn, None, None, {}, executors=ex_empty, inputs={})


@pytest.mark.asyncio
async def test_run_prepare_account_list(monkeypatch):
    """kind=account_list 复用账号解析（元数据），产出即账号列表。"""
    monkeypatch.setattr(workflow_service, "_resolve_accounts", _AsyncReturn([
        {"id": 1, "username": "alice"}, {"id": 2, "username": "bob"},
    ]))
    defn = {"prepare": {"mode": "fanout", "source": {"kind": "account_list", "url": "https://ex.com"}}, "nodes": []}
    got = await workflow_service._run_prepare({"id": 1, "user_id": "u1"}, defn, "u1", "u1", {})
    assert [a["username"] for a in got] == ["alice", "bob"]


@pytest.mark.asyncio
async def test_run_prepare_account_list_empty_raises(monkeypatch):
    monkeypatch.setattr(workflow_service, "_resolve_accounts", _AsyncReturn([]))
    defn = {"prepare": {"mode": "fanout", "source": {"kind": "account_list", "url": "https://none"}}, "nodes": []}
    with pytest.raises(WorkflowDefError, match="未解析到任何账号"):
        await workflow_service._run_prepare({"id": 1, "user_id": "u1"}, defn, "u1", "u1", {})


# ---------------------------------------------------------------------------
# 4. iterate —— 一次 run 内遍历，体内节点输出 = 列表
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_iterate_collects_body_outputs_as_list(monkeypatch):
    """iterate：一次 run 内下游对 3 元素各跑一遍；节点输出收成数组。

    只起 **一条** run（run_ids == [200]），但 body 节点被执行 3 次、每遍 ``$n``
    绑当前元素；落库的节点输出 = 各遍输出的**列表**（旧 foreach 的 $bodynode
    → 数组语义）。
    """
    _mem_checkpointer(monkeypatch)
    executors = _StubExecutors(code_result=[10, 20, 30])
    _stub_execute_deps(monkeypatch, executors=executors)
    monkeypatch.setattr(workflow_store, "start_run", _AsyncReturn(200))

    defn = {
        "prepare": {"mode": "iterate", "source": {"kind": "code_run", "code": "result = [...]"},
                    "as": "n"},
        "nodes": [{"id": "body", "name": "B", "kind": "code_run",
                   "code": "result = 1", "input_mapping": {"v": "$n"}}],
        "edges": [],
    }
    monkeypatch.setattr(workflow_store, "get_def", _AsyncReturn({
        "id": 77, "version": 1, "user_id": "u1", "retry_on_reboot": False, "definition": defn,
    }))

    recorded: dict[str, dict] = {}

    async def _rec(run_id, node_id, payload):
        recorded[node_id] = payload

    monkeypatch.setattr(workflow_store, "record_node", _rec)

    run_ids = await workflow_service.start_and_run_multi(77, args={}, trigger="manual", caller="u1")
    assert run_ids == [200]
    await asyncio.gather(*list(workflow_service._TASKS.values()), return_exceptions=True)

    # body 节点被跑 3 遍（每个元素一遍），每遍 vars['n'] = 对应元素。
    assert executors.calls.count(("body", "code_run")) == 3
    assert executors.vars_by_node.get("body") == [{"n": 10}, {"n": 20}, {"n": 30}]

    # 终态落库：body 的 output = 各遍输出的列表；status 全 ok → ok。
    assert recorded["body"]["status"] == "ok"
    assert [o["vars"]["n"] for o in recorded["body"]["output"]] == [10, 20, 30]
    assert "iterate" in recorded["body"]["decision"]


@pytest.mark.asyncio
async def test_iterate_downstream_of_failing_element_is_partial(monkeypatch):
    """某一遍 body 失败 → 聚合节点 status = partial（不是 ok，也不是整跑崩）。"""
    _mem_checkpointer(monkeypatch)

    class _Flaky:
        def __init__(self):
            self.n = 0

        async def run_code_run(self, node, ctx, params):
            if str(node.get("id")) == "__prepare__":
                return [1, 2]
            self.n += 1
            if self.n == 2:
                raise RuntimeError("boom on second element")
            return {"ok": self.n}

    _stub_execute_deps(monkeypatch, executors=_Flaky())
    monkeypatch.setattr(workflow_store, "start_run", _AsyncReturn(201))
    defn = {
        "prepare": {"mode": "iterate", "source": {"kind": "code_run", "code": "result = [...]"}},
        "nodes": [{"id": "body", "name": "B", "kind": "code_run", "code": "result = 1"}],
        "edges": [],
    }
    monkeypatch.setattr(workflow_store, "get_def", _AsyncReturn({
        "id": 78, "version": 1, "user_id": "u1", "retry_on_reboot": False, "definition": defn,
    }))
    recorded: dict[str, dict] = {}

    async def _rec(run_id, node_id, payload):
        recorded[node_id] = payload
    monkeypatch.setattr(workflow_store, "record_node", _rec)
    finish_args: list = []

    async def _fin(run_id, status, error=""):
        finish_args.append((run_id, status, error))
    monkeypatch.setattr(workflow_store, "finish_run", _fin)

    await workflow_service.start_and_run_multi(78, args={}, trigger="manual", caller="u1")
    await asyncio.gather(*list(workflow_service._TASKS.values()), return_exceptions=True)
    assert recorded["body"]["status"] == "partial"
    assert finish_args and finish_args[0][1] == "partial"


# ---------------------------------------------------------------------------
# 5. 无 prepare 段：存量定义行为不变（回归）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_no_prepare_single_run_unchanged(monkeypatch):
    """无 prepare 定义：单条 run，graph 走普通 run_definition（非 iterate）。"""
    _mem_checkpointer(monkeypatch)
    ex = _StubExecutors()
    _stub_execute_deps(monkeypatch, executors=ex)
    monkeypatch.setattr(workflow_store, "start_run", _AsyncReturn(300))
    monkeypatch.setattr(workflow_store, "get_def", _AsyncReturn({
        "id": 88, "version": 1, "user_id": "u1", "retry_on_reboot": False,
        "definition": {"nodes": [_select_node("a")], "edges": []},
    }))
    called: dict = {}

    async def _spy(defn, *, run_id, args=None, inputs=None, vars=None, prepare_items=None, **kw):
        called["prepare_items"] = prepare_items
        return {"nodes": {"a": {"status": "ok"}}}

    monkeypatch.setattr(graph_workflow, "run_definition", _spy)
    run_ids = await workflow_service.start_and_run_multi(88, args={}, trigger="manual", caller="u1")
    await asyncio.gather(*list(workflow_service._TASKS.values()), return_exceptions=True)
    assert run_ids == [300]
    assert called["prepare_items"] is None  # 非 iterate


# ---------------------------------------------------------------------------
# resolve_value：$item.x 经 vars 通道解析
# ---------------------------------------------------------------------------
def test_resolve_value_item_root_via_vars():
    ctx = WorkflowContext(inputs={}, args={}, nodes={}, vars={"item": {"username": "alice", "id": 7}})
    assert resolve_value("$item.username", ctx) == "alice"
    assert resolve_value({"u": "$item.username", "i": "$item.id"}, ctx) == {"u": "alice", "i": 7}


def test_resolve_value_item_missing_field_raises():
    ctx = WorkflowContext(vars={"item": {"username": "alice"}})
    with pytest.raises(WorkflowDefError, match="missing field"):
        resolve_value("$item.nope", ctx)


# ---------------------------------------------------------------------------
# 辅助：awaitable 序列（start_run 逐次返回不同 run_id）
# ---------------------------------------------------------------------------
class _AsyncSeq:
    def __init__(self, values):
        self._values = list(values)
        self._i = 0

    def __call__(self, *a, **k):
        v = self._values[self._i]
        self._i += 1

        async def _coro():
            return v
        return _coro()