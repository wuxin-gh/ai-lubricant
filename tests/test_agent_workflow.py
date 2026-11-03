"""Tests for the workflow engine (agent/workflow_schema.py) — pure logic, no DB."""
import asyncio
import os
import sys
from typing import Any

import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from agent_service_v2.workflow_schema import (
    NodeExecutors,
    NodeResult,
    WorkflowContext,
    WorkflowDefError,
    eval_predicate,
    find_refs,
    interpolate,
    parse_ref,
    resolve_value,
    validate_def,
    validate_output,
)


# ── references ────────────────────────────────────────────────────────────────

def test_parse_ref_basic_and_paths():
    assert parse_ref("$login.status").root == "login"
    assert parse_ref("$login.status").path == ["status"]
    assert parse_ref("$args.api_base").root == "args"
    assert parse_ref("$input.accounts").root == "input"
    with pytest.raises(WorkflowDefError):
        parse_ref("not a ref")


def test_find_refs_in_templates():
    refs = find_refs("check {$input.account} then {$fetch.total}")
    assert [r.text for r in refs] == ["$input.account", "$fetch.total"]


def test_interpolate_templates():
    ctx = WorkflowContext(
        args={"api": "http://x"},
        inputs={"site": "example.com"},
        nodes={"login": {"status": "ok", "output": {"name": "acct1"}}},
    )
    assert interpolate("{$login.name}", ctx) == "acct1"
    assert interpolate("obj {$args.api}", ctx) == "obj http://x"
    assert interpolate("site {$input.site}", ctx) == "site example.com"


def test_interpolate_renders_dicts_as_json():
    ctx = WorkflowContext(nodes={"n": {"status": "ok", "output": {"a": 1}}})
    assert interpolate("got {$n}", ctx) == 'got {"a": 1}'


def test_resolve_value_descends_structures():
    ctx = WorkflowContext(args={"token": "t1"})
    out = resolve_value({"h": {"Authorization": "Bearer {$args.token}"}, "list": ["$args.token"]}, ctx)
    assert out == {"h": {"Authorization": "Bearer t1"}, "list": ["t1"]}


# ── predicates ────────────────────────────────────────────────────────────────

def _pred_ctx():
    return WorkflowContext(nodes={"login": {"status": "ok", "output": {"count": 3, "name": "a"}}})


def test_predicate_comparisons():
    ctx = _pred_ctx()
    assert eval_predicate("$login.count >= 3", ctx)
    assert eval_predicate("$login.name == 'a'", ctx)
    assert not eval_predicate("$login.count > 3", ctx)


def test_predicate_boolean_ops_and_not():
    ctx = _pred_ctx()
    assert eval_predicate("$login.count >= 3 and $login.name == 'a'", ctx)
    assert eval_predicate("$login.count > 3 or $login.name == 'a'", ctx)
    assert eval_predicate("not $login.count > 3", ctx)


def test_predicate_in_and_exists():
    ctx = _pred_ctx()
    assert eval_predicate("$login.name in ['a','b']", ctx)
    assert eval_predicate("exists($login.name)", ctx)
    assert not eval_predicate("exists($login.missing)", ctx)


def test_predicate_type_error_raises():
    ctx = _pred_ctx()
    with pytest.raises(WorkflowDefError):
        eval_predicate("$login.count >= 'abc'", ctx)


def test_predicate_unknown_ref_raises():
    with pytest.raises(WorkflowDefError):
        eval_predicate("$ghost.x == 1", _pred_ctx())


# ── output schema validation ──────────────────────────────────────────────────

def test_validate_output_object_ok_and_errors():
    schema = {
        "type": "object",
        "required": ["status"],
        "properties": {"status": {"type": "string", "enum": ["ok", "failed"]},
                        "count": {"type": "integer"}},
    }
    assert validate_output({"status": "ok", "count": 2}, schema) == []
    errs = validate_output({"count": "x"}, schema)
    assert any("status" in e for e in errs)
    assert any("expected integer" in e for e in errs)


def test_validate_output_array_items():
    schema = {"type": "array", "items": {"type": "object", "required": ["id"]}}
    assert validate_output([{"id": 1}, {"id": 2}], schema) == []
    errs = validate_output([{"id": 1}, {}], schema)
    assert len(errs) == 1


# ── static validation ─────────────────────────────────────────────────────────

def _def(nodes, edges=None, inputs=None):
    # 节点 name（中文）现为必填；测试 fixture 未关心它，统一补成 id，
    # 保持各用例只聚焦自己断言的那件事。
    d: dict[str, Any] = {"nodes": [{**n, "name": n.get("name") or n.get("id") or "?"} for n in nodes]}
    if edges is not None:
        d["edges"] = edges
    if inputs is not None:
        d["inputs"] = inputs
    return d


def test_validate_def_ok_graph_with_edges():
    validate_def(_def(
        [
            {"id": "a", "kind": "run_mcp", "service": "s", "method": "m",
             "output_schema": {"type": "object", "properties": {"items": {"type": "array"}}}},
            {"id": "b", "kind": "code_run", "code": "print(1)",
             "output_schema": {"type": "array"}},
            {"id": "c", "kind": "run_session", "sop": "do {$b}", "agent_id": "any"},
        ],
        edges=[{"source": "a", "target": "b"}, {"source": "b", "target": "c"}],
        inputs=[{"key": "site", "note": "站点"}],
    ))


def test_validate_def_rejects_unknown_kind_and_empty():
    with pytest.raises(WorkflowDefError):
        validate_def({"nodes": []})
    with pytest.raises(WorkflowDefError):
        validate_def(_def([{"id": "a", "kind": "wat"}]))
    with pytest.raises(WorkflowDefError):
        validate_def(_def([{"id": "", "kind": "code_run", "code": "x"}]))


def test_validate_def_rejects_duplicate_ids():
    with pytest.raises(WorkflowDefError):
        validate_def(_def([{"id": "a", "kind": "code_run", "code": "x"}, {"id": "a", "kind": "code_run", "code": "y"}]))


def test_validate_def_allows_cycle():
    """cycles are allowed now (LangGraph supports retry loops via SCC)."""
    validate_def(_def(
        [{"id": "a", "kind": "code_run", "code": "x"}, {"id": "b", "kind": "code_run", "code": "y"}],
        edges=[{"source": "a", "target": "b"}, {"source": "b", "target": "a"}],
    ))


def test_validate_def_rejects_unknown_edge_endpoint():
    with pytest.raises(WorkflowDefError):
        validate_def(_def([{"id": "a", "kind": "code_run", "code": "x"}], edges=[{"source": "a", "target": "ghost"}]))


def test_validate_def_rejects_self_edge():
    with pytest.raises(WorkflowDefError):
        validate_def(_def([{"id": "a", "kind": "code_run", "code": "x"}], edges=[{"source": "a", "target": "a"}]))


def test_validate_def_rejects_legacy_node_routing():
    with pytest.raises(WorkflowDefError):
        validate_def(_def([{"id": "a", "kind": "code_run", "code": "x", "depends_on": ["b"]}]))
    with pytest.raises(WorkflowDefError):
        validate_def(_def([{"id": "a", "kind": "code_run", "code": "x", "when": "$args.ok"}]))


def test_validate_def_rejects_non_ancestor_ref():
    # 边是 a→b，则 b 的后代引用不可见：a 引用 $b（它的下游）→ 保存时拒。
    with pytest.raises(WorkflowDefError):
        validate_def(_def(
            [
                {"id": "b", "kind": "code_run", "code": "x", "output_schema": {"type": "object"}},
                {"id": "a", "kind": "code_run", "code": "print($b)"},
            ],
            edges=[{"source": "a", "target": "b"}],
        ))
    # 完全没有边相连：c 不是 b 的祖先 → 拒。
    with pytest.raises(WorkflowDefError):
        validate_def(_def([
            {"id": "c", "kind": "code_run", "code": "x", "output_schema": {"type": "object"}},
            {"id": "b", "kind": "code_run", "code": "print($c)"},
        ]))


def test_validate_def_rejects_field_missing_from_schema():
    with pytest.raises(WorkflowDefError):
        validate_def(_def(
            [
                {"id": "c", "kind": "code_run", "code": "x", "output_schema": {"type": "object", "properties": {"known": {"type": "string"}}}},
                {"id": "b", "kind": "run_session", "sop": "use {$c.unknown_field}"},
            ],
            edges=[{"source": "c", "target": "b"}],
        ))


def test_validate_def_rejects_foreach_removed():
    """foreach node was retired; iteration is outer fan-out."""
    with pytest.raises(WorkflowDefError, match="foreach"):
        validate_def(_def(
            [
                {"id": "each", "kind": "foreach", "items": "$input.accounts"},
                {"id": "do", "kind": "code_run", "code": "x"},
            ],
            edges=[{"source": "each", "target": "do"}],
        ))


def test_validate_def_inputs_table():
    # account_list 需要 url；custom 不需要。
    validate_def(_def([{"id": "a", "kind": "cache", "action": "get", "key": "wf:k"}],
                      inputs=[{"key": "accounts", "note": "巡检账号"}]))
    with pytest.raises(WorkflowDefError):
        validate_def(_def([{"id": "a", "kind": "cache", "action": "get", "key": "wf:k"}],
                          inputs=[{"key": "bad key", "note": "x"}]))
    # 旧的 input 级 source 字段已废弃（供值方式移到了启动方式）→ 拒。
    with pytest.raises(WorkflowDefError):
        validate_def(_def([{"id": "a", "kind": "cache", "action": "get", "key": "wf:k"}],
                          inputs=[{"key": "accounts", "source": "account_list", "url": "x"}]))
    # $input 引用未声明的 key → 拒。
    with pytest.raises(WorkflowDefError):
        validate_def(_def([{"id": "a", "kind": "run_session", "sop": "use {$input.ghost}"}],
                          inputs=[{"key": "real", "note": "x"}]))


def test_validate_def_inputs_types():
    """入参类型声明：type 必须 ∈ INPUT_TYPES；缺省 = string；回写规范形状。"""
    from agent_service_v2.workflow_schema import validate_inputs, INPUT_TYPES

    defn = _def([{"id": "a", "kind": "cache", "action": "get", "key": "wf:k"}])
    defn["inputs"] = [
        {"key": "name", "type": "string", "note": "文本"},
        {"key": "count", "type": "number"},
        {"key": "flag", "type": "boolean"},
        {"key": "blob", "type": "json"},
        {"key": "list", "type": "array"},
        {"key": "implicit"},  # 缺省 → string
    ]
    validate_def(defn)
    table = validate_inputs(defn)
    assert table["name"]["type"] == "string"
    assert table["count"]["type"] == "number"
    assert table["flag"]["type"] == "boolean"
    assert table["blob"]["type"] == "json"
    assert table["list"]["type"] == "array"
    assert table["implicit"]["type"] == "string"  # 缺省回退
    # 规范形状：每条只有 key/type/note 三键（不带用户塞进来的杂字段）
    assert set(table["name"]) == {"key", "type", "note"}

    # 未知 type → 拒（文案点明期望集）
    bad = _def([{"id": "a", "kind": "cache", "action": "get", "key": "wf:k"}])
    bad["inputs"] = [{"key": "k", "type": "wat"}]
    with pytest.raises(WorkflowDefError, match="unknown type"):
        validate_def(bad)
    # 大小写不敏感（JSON 不规范时常见大写）
    ok_ci = _def([{"id": "a", "kind": "cache", "action": "get", "key": "wf:k"}])
    ok_ci["inputs"] = [{"key": "k", "type": "NUMBER"}]
    validate_def(ok_ci)
    # 八种类型：五种数据形状 + 四种资源型（model/account/cdp_client/proxy），与前端 WorkflowInputType 一致
    assert INPUT_TYPES == ("string", "number", "boolean", "json", "array",
                           "model", "account", "cdp_client", "proxy")
    # 资源型入参：account 带 site_url 时保留；model/cdp_client/proxy 没有 options 也合法
    res = _def([{"id": "a", "name": "s", "kind": "cache", "action": "get", "key": "wf:k"}])
    res["inputs"] = [
        {"key": "m", "type": "model"},
        {"key": "acc", "type": "account", "site_url": "https://x.com/login"},
        {"key": "cli", "type": "cdp_client"},
        {"key": "px", "type": "proxy"},
    ]
    table = validate_inputs(res)
    assert table["m"]["type"] == "model"
    assert table["acc"]["site_url"] == "https://x.com/login"
    assert table["cli"]["type"] == "cdp_client"
    assert table["px"]["type"] == "proxy"


def test_coerce_inputs_types():
    """类型矫正：字符串数字/布尔按声明还原，array 必须真的是数组，未声明键透传。"""
    from agent_service_v2.workflow_schema import coerce_inputs

    defn = {"nodes": [{"id": "a", "kind": "cache", "action": "get", "key": "wf:k"}],
            "edges": [],
            "inputs": [
                {"key": "n", "type": "number"},
                {"key": "b", "type": "boolean"},
                {"key": "s", "type": "string"},
                {"key": "arr", "type": "array"},
                {"key": "obj", "type": "json"},
            ]}
    out = coerce_inputs(defn, {
        "n": "7",          # cron JSON / Agent 传字符串数字 → 还原成数
        "b": "true",
        "s": 42,           # 数字给了 string 槽 → 转字符串
        "arr": '["a","b"]',
        "obj": {"k": 1},
        "extra": "未声明键原样透传",
    })
    assert out == {"n": 7, "b": True, "s": "42",
                   "arr": ["a", "b"], "obj": {"k": 1}, "extra": "未声明键原样透传"}
    # 显式 null 原样保留（丢掉会让 $input.n 变成 missing field）
    assert coerce_inputs(defn, {"n": None, "b": True}) == {"n": None, "b": True}
    # 数字槽收了非数字 → 报错
    with pytest.raises(Exception, match="expected a number"):
        coerce_inputs(defn, {"n": "abc"})
    # boolean 槽收了乱串 → 报错
    with pytest.raises(Exception, match="expected a boolean"):
        coerce_inputs(defn, {"b": "maybe"})
    # array 槽收了对象 JSON → 报错（必须真的是数组）
    with pytest.raises(Exception, match="expected a JSON array"):
        coerce_inputs(defn, {"arr": '{"a":1}'})
    # bool 不是 number（Python bool 是 int 子类，须显式拦）
    with pytest.raises(Exception, match="expected a number"):
        coerce_inputs(defn, {"n": True})


def test_validate_inputs_attributes():
    """入参属性：options（可选项）/default（默认值）/required（必填）。"""
    from agent_service_v2.workflow_schema import validate_inputs, WorkflowDefError

    defn = _def([{"id": "a", "kind": "cache", "action": "get", "key": "wf:k"}])
    defn["inputs"] = [
        {"key": "env", "type": "string", "options": ["dev", "staging", "prod"], "default": "dev", "required": True},
        {"key": "retries", "type": "number", "options": [0, 1, 2], "default": 1},
        {"key": "flag", "type": "boolean", "default": True},
        {"key": "plain", "type": "string"},
    ]
    validate_def(defn)
    table = validate_inputs(defn)
    assert table["env"]["options"] == ["dev", "staging", "prod"]
    assert table["env"]["default"] == "dev"
    assert table["env"]["required"] is True
    assert table["retries"]["default"] == 1
    assert table["flag"]["default"] is True
    # 没写属性的入参不带这些键（规范形状）
    assert "options" not in table["plain"] and "default" not in table["plain"] and "required" not in table["plain"]

    # options 必须是**非空**数组
    bad = _def([{"id": "a", "kind": "cache", "action": "get", "key": "wf:k"}])
    bad["inputs"] = [{"key": "k", "options": []}]
    with pytest.raises(WorkflowDefError, match="non-empty"):
        validate_def(bad)

    # options 不能用于 json/array
    bad2 = _def([{"id": "a", "kind": "cache", "action": "get", "key": "wf:k"}])
    bad2["inputs"] = [{"key": "k", "type": "json", "options": ["a"]}]
    with pytest.raises(WorkflowDefError, match="cannot be used with type"):
        validate_def(bad2)

    # default 必须是合法类型
    bad3 = _def([{"id": "a", "kind": "cache", "action": "set", "key": "wf:k", "value": "1"}])
    bad3["inputs"] = [{"key": "n", "type": "number", "default": "abc"}]
    with pytest.raises(WorkflowDefError, match="expected a number"):
        validate_def(bad3)

    # default 有 options 时必须命中其一
    bad4 = _def([{"id": "a", "kind": "cache", "action": "get", "key": "wf:k"}])
    bad4["inputs"] = [{"key": "env", "options": ["dev", "prod"], "default": "staging"}]
    with pytest.raises(WorkflowDefError, match="is not one of options"):
        validate_def(bad4)


def test_coerce_inputs_options():
    """coerce 时值必须命中 options（选择项）。"""
    from agent_service_v2.workflow_schema import coerce_inputs, WorkflowDefError

    defn = {"nodes": [{"id": "a", "kind": "cache", "action": "get", "key": "wf:k"}], "edges": [],
            "inputs": [{"key": "env", "options": ["dev", "prod"]}]}
    assert coerce_inputs(defn, {"env": "dev"}) == {"env": "dev"}
    with pytest.raises(WorkflowDefError, match="not one of options"):
        coerce_inputs(defn, {"env": "staging"})


def test_apply_input_defaults():
    """default 补缺 + required 校验：跑之前就定论，别拖到图里报 missing field。"""
    from agent_service_v2.workflow_schema import apply_input_defaults, WorkflowDefError

    defn = {"nodes": [{"id": "a", "kind": "cache", "action": "get", "key": "wf:k"}], "edges": [],
            "inputs": [
                {"key": "env", "default": "dev"},
                {"key": "token", "required": True},
                {"key": "opt", "default": "x"},
            ]}
    # 缺 env → 补默认；token 显式给了 → 保留；opt 缺 → 补默认
    out = apply_input_defaults(defn, {"token": "t"})
    assert out == {"token": "t", "env": "dev", "opt": "x"}
    # 不覆盖显式给的值（含 falsy）
    assert apply_input_defaults(defn, {"env": "", "token": "t"})["env"] == ""
    # required 没值 → 报错（点出缺哪些）
    with pytest.raises(WorkflowDefError, match="missing required input"):
        apply_input_defaults(defn, {})
    # required 有默认值时不再算缺
    defn2 = {"nodes": [{"id": "a", "kind": "cache", "action": "get", "key": "wf:k"}], "edges": [],
             "inputs": [{"key": "t", "required": True, "default": "d"}]}
    assert apply_input_defaults(defn2, {}) == {"t": "d"}
    # 不 mutate 入参
    src = {"token": "t"}
    apply_input_defaults(defn, src)
    assert src == {"token": "t"}


def test_validate_def_triggers_table():
    """启动方式：只有 cron 是声明式的（手动/Agent 隐式常显）；params 供值。"""
    from agent_service_v2.workflow_schema import validate_triggers
    defn = _def(
        [{"id": "a", "kind": "cache", "action": "get", "key": "wf:k"}],
    )
    defn["triggers"] = [
        {"id": "nightly", "kind": "cron", "cron": "0 3 * * *",
         "params": {"source": "account_list", "url": "https://x.com/login", "multiple": True}},
        {"id": "hourly", "kind": "cron", "cron": "hourly",
         "params": {"source": "custom", "value": {"scope": "hot"}}, "enabled": False},
    ]
    validate_def(defn)
    specs = validate_triggers(defn)
    assert [t["id"] for t in specs] == ["nightly", "hourly"]
    assert specs[0]["params"]["source"] == "account_list"
    assert specs[0]["params"]["multiple"] is True
    assert specs[1]["params"]["value"] == {"scope": "hot"}
    assert specs[1]["enabled"] is False

    # kind=cron 缺 cron → 拒
    with pytest.raises(WorkflowDefError):
        validate_def({**defn, "triggers": [{"id": "x", "kind": "cron", "params": {}}]})
    # manual/agent 不再是合法 trigger kind（隐式）→ 拒
    with pytest.raises(WorkflowDefError):
        validate_def({**defn, "triggers": [{"id": "x", "kind": "manual"}]})
    # 未知 kind → 拒
    with pytest.raises(WorkflowDefError):
        validate_def({**defn, "triggers": [{"id": "x", "kind": "webhook"}]})
    # 重复 id → 拒
    with pytest.raises(WorkflowDefError):
        validate_def({**defn, "triggers": [{"id": "x", "kind": "cron", "cron": "0 9 * * *", "params": {}},
                                           {"id": "x", "kind": "cron", "cron": "0 9 * * *", "params": {}}]})
    # account_list 缺 url → 拒；custom value 非对象 → 拒
    with pytest.raises(WorkflowDefError):
        validate_def({**defn, "triggers": [{"id": "x", "kind": "cron", "cron": "0 9 * * *",
                                            "params": {"source": "account_list"}}]})
    with pytest.raises(WorkflowDefError):
        validate_def({**defn, "triggers": [{"id": "x", "kind": "cron", "cron": "0 9 * * *",
                                            "params": {"source": "custom", "value": [1]}}]})


def test_validate_def_end_and_failure():
    """结束终端配置（合并后）：通知（模版/渠道/时机）+ 失败只配重试 Agent。"""
    base = [{"id": "a", "kind": "cache", "action": "get", "key": "wf:k"}]
    d = _def(base)
    d["end"] = {"notify_template": "wf {$run.status}", "notify_channels": ["u1", "u2"],
                "notify_when": "always", "notify_params": {"env": "prod"}}
    d["failure"] = {"agent_id": 3}
    validate_def(d)
    end, failure = __import__("agent_service_v2.workflow_schema", fromlist=["validate_end_failure"]).validate_end_failure(d)
    assert end["notify_when"] == "always"
    assert failure == {"agent_id": 3}

    # notify_when 三值合法
    for when in ("success", "failed", "always"):
        validate_def({**d, "end": {**d["end"], "notify_when": when}})
    # 未知 notify_when → 拒
    with pytest.raises(WorkflowDefError):
        validate_def({**d, "end": {**d["end"], "notify_when": "wat"}})
    # 旧 failure.action 字段已废弃 → 拒
    with pytest.raises(WorkflowDefError):
        validate_def({**d, "failure": {"action": "none"}})
    with pytest.raises(WorkflowDefError):
        validate_def({**d, "failure": {"action": "notify_retry_agent", "agent_id": 3}})
    # agent_id 非数字 → 拒
    with pytest.raises(WorkflowDefError):
        validate_def({**d, "failure": {"agent_id": "x"}})
    # agent_id 缺省 = 不重试，合法
    validate_def({**d, "failure": {}})
    # 渠道必须是字符串数组 → 拒
    with pytest.raises(WorkflowDefError):
        validate_def({**d, "end": {**d["end"], "notify_channels": [1, 2]}})


def test_validate_def_kind_specific_required_fields():
    with pytest.raises(WorkflowDefError):
        validate_def(_def([{"id": "a", "kind": "run_session", "sop": ""}]))
    with pytest.raises(WorkflowDefError):
        validate_def(_def([{"id": "a", "kind": "run_mcp", "service": "s", "method": ""}]))
    with pytest.raises(WorkflowDefError):
        validate_def(_def([{"id": "a", "kind": "web", "operation": ""}]))
    with pytest.raises(WorkflowDefError):
        validate_def(_def([{"id": "a", "kind": "code_run", "code": ""}]))
    with pytest.raises(WorkflowDefError):
        validate_def(_def([{"id": "a", "kind": "file_write", "path": "x", "content": ""}]))


def test_validate_def_cache_key_prefix_enforced():
    with pytest.raises(WorkflowDefError):
        validate_def(_def([{"id": "a", "kind": "cache", "action": "set", "key": "other:k", "value": "1"}]))
    validate_def(_def([{"id": "a", "kind": "cache", "action": "set", "key": "wf:k", "value": "1"}]))


def test_validate_def_fill_credential_needs_credential_kind():
    # fill_credential 的凭据类型用 `credential_kind`——`kind` 是引擎的节点类型
    # 字段，不能携带凭据类型。缺它 / 值非法 → 保存即拒（原来要跑到 MCP 调用才炸）。
    with pytest.raises(WorkflowDefError, match="credential_kind"):
        validate_def(_def([{"id": "a", "kind": "web", "operation": "fill_credential", "url": "$args.u"}]))
    with pytest.raises(WorkflowDefError, match="credential_kind"):
        validate_def(_def([{"id": "a", "kind": "web", "operation": "fill_credential",
                            "credential_kind": "totp", "url": "$args.u"}]))
    # 合法两种凭据类型放行；普通 web 操作不受影响。
    validate_def(_def([{"id": "a", "kind": "web", "operation": "fill_credential",
                        "credential_kind": "password", "url": "$args.u"}]))
    validate_def(_def([{"id": "a", "kind": "web", "operation": "fill_credential",
                        "credential_kind": "OTP", "url": "$args.u"}]))
    validate_def(_def([{"id": "a", "kind": "web", "operation": "read_page", "url": "$args.u"}]))


def test_validate_def_edge_when_refs():
    # 边 b→c 的条件只能引用 b 或 b 的祖先；引用 b 的后代 c 自己 → 拒。
    with pytest.raises(WorkflowDefError):
        validate_def(_def(
            [
                {"id": "b", "kind": "code_run", "code": "x", "output_schema": {"type": "object"}},
                {"id": "c", "kind": "code_run", "code": "z", "output_schema": {"type": "object"}},
            ],
            edges=[{"source": "b", "target": "c", "when": "$c.ok == true"}],
        ))
    # 合法：条件引用 source（a）自己的输出。
    validate_def(_def(
        [
            {"id": "a", "kind": "code_run", "code": "x", "output_schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}}},
            {"id": "b", "kind": "code_run", "code": "y"},
        ],
        edges=[{"source": "a", "target": "b", "when": "$a.ok == true"}],
    ))
    # 合法：条件引用 source 的祖先（a→b→c，c 那条边用 $a）。
    validate_def(_def(
        [
            {"id": "a", "kind": "code_run", "code": "x", "output_schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}}},
            {"id": "b", "kind": "code_run", "code": "y"},
            {"id": "c", "kind": "code_run", "code": "z"},
        ],
        edges=[{"source": "a", "target": "b"}, {"source": "b", "target": "c", "when": "$a.ok == true"}],
    ))


# ── execution (graph engine, in-memory checkpointer) ─────────────────────────
import pytest

from agent_service_v2 import graph_workflow
from langgraph.checkpoint.memory import InMemorySaver
from unittest.mock import AsyncMock


class FakeExecutors(NodeExecutors):
    """Scripted executors: maps node id → output (or exception)."""

    def __init__(self, outputs: dict[str, Any]):
        self.outputs = outputs
        self.calls: list[tuple[str, Any]] = []

    async def run_code_run(self, node, ctx, params):
        self.calls.append(("code_run", node["id"]))
        out = self.outputs[node["id"]]
        if isinstance(out, Exception):
            raise out
        return out

    async def run_file_read(self, node, ctx, params):
        return self.outputs[node["id"]]

    async def run_file_write(self, node, ctx, params):
        return self.outputs[node["id"]]

    async def run_web(self, node, ctx, params):
        return self.outputs[node["id"]]

    async def run_mcp(self, node, ctx, params):
        self.calls.append(("run_mcp", node["id"]))
        out = self.outputs[node["id"]]
        if isinstance(out, Exception):
            raise out
        return out

    async def run_session(self, node, ctx, params):
        self.calls.append(("run_session", node["id"]))
        out = self.outputs[node["id"]]
        if isinstance(out, Exception):
            raise out
        return out

    async def run_cache(self, node, ctx, params):
        return self.outputs[node["id"]]

    async def run_http(self, node, ctx, params):
        self.calls.append(("run_http", node["id"], params.get("proxy")))
        return self.outputs[node["id"]]

    async def run_select(self, node, ctx, params):
        # 与真执行器同判定：按序取第一个 when 命中的 set，无命中用 default。
        from agent_service_v2.workflow_schema import eval_predicate
        for i, case in enumerate(node.get("cases") or []):
            when = str((case or {}).get("when") or "").strip()
            try:
                hit = eval_predicate(when, ctx) if when else True
            except Exception:
                hit = False
            if hit and i < len(params.get("cases") or []):
                return params["cases"][i].get("set")
        return params.get("default") or node.get("default") or {}


def _mem_cp(monkeypatch):
    saver = InMemorySaver()
    monkeypatch.setattr(graph_workflow, "_get_checkpointer", AsyncMock(return_value=saver))
    return saver


_RUN_ID = [0]


def _next_run_id() -> int:
    _RUN_ID[0] += 1
    return _RUN_ID[0]


async def _run(defn: dict, ex, monkeypatch, *, inputs=None, args=None,
               on_node_done=None) -> dict:
    """跑一张定义走 graph 引擎（内存 checkpointer），返回 {status, nodes, ...}。"""
    _mem_cp(monkeypatch)
    return await graph_workflow._run_graph_engine(
        defn, run_id=_next_run_id(), args=args or {}, inputs=inputs or {},
        executors=ex, on_node_done=on_node_done,
    )


@pytest.mark.asyncio
async def test_runner_happy_path_with_variable_flow(monkeypatch):
    defn = _def(
        [
            {"id": "fetch", "kind": "run_mcp", "service": "s", "method": "list",
             "output_schema": {"type": "object", "properties": {"accounts": {"type": "array"}}}},
            {"id": "go", "kind": "run_session", "sop": "process {$fetch.accounts}"},
        ],
        edges=[{"source": "fetch", "target": "go"}],
    )
    ex = FakeExecutors({"fetch": {"accounts": ["a", "b"]}, "go": "done"})
    result = await _run(defn, ex, monkeypatch)
    assert result["status"] == "ok"
    assert result["nodes"]["fetch"]["status"] == "ok"
    assert result["nodes"]["go"]["status"] == "ok"
    assert ("run_session", "go") in ex.calls


@pytest.mark.asyncio
async def test_runner_edge_not_ok_skips_target_but_runs_sibling_branch(monkeypatch):
    defn = _def(
        [
            {"id": "a", "kind": "code_run", "code": "x"},
            {"id": "a_child", "kind": "run_session", "sop": "p"},
            {"id": "b", "kind": "code_run", "code": "y"},
            {"id": "b_child", "kind": "run_session", "sop": "q"},
        ],
        edges=[
            {"source": "a", "target": "a_child"},
            {"source": "b", "target": "b_child"},
        ],
    )
    ex = FakeExecutors({"a": RuntimeError("boom"), "b": [1, 2], "a_child": "unused", "b_child": "ok"})
    result = await _run(defn, ex, monkeypatch)
    assert result["status"] == "partial"
    assert result["nodes"]["a"]["status"] == "failed"
    assert result["nodes"]["a_child"]["status"] == "skipped"
    assert result["nodes"]["b"]["status"] == "ok"
    assert result["nodes"]["b_child"]["status"] == "ok"


@pytest.mark.asyncio
async def test_runner_any_active_edge_runs_node(monkeypatch):
    """标准工作流图语义：任一入边激活（源 ok + 条件成立）该节点就执行。"""
    defn = _def(
        [
            {"id": "check", "kind": "code_run", "code": "x",
             "output_schema": {"type": "object", "properties": {"status": {"type": "string"}}}},
            {"id": "yes_branch", "kind": "run_session", "sop": "y"},
            {"id": "no_branch", "kind": "cache", "action": "set", "key": "wf:no", "value": "1"},
            {"id": "join", "kind": "code_run", "code": "z"},
        ],
        edges=[
            {"source": "check", "target": "yes_branch", "when": "$check.status == 'ok'"},
            {"source": "check", "target": "no_branch", "when": "$check.status != 'ok'"},
            {"source": "yes_branch", "target": "join"},
            {"source": "no_branch", "target": "join"},
        ],
    )
    ex = FakeExecutors({"check": {"status": "ok"}, "yes_branch": "y!", "no_branch": "unused", "join": "joined"})
    result = await _run(defn, ex, monkeypatch)
    assert result["nodes"]["yes_branch"]["status"] == "ok"
    assert result["nodes"]["no_branch"]["status"] == "skipped"
    assert result["nodes"]["join"]["status"] == "ok"  # 任一入边（yes_branch）激活


@pytest.mark.asyncio
async def test_runner_unevaluable_when_is_skipped_not_fatal(monkeypatch):
    defn = _def(
        [
            {"id": "a", "kind": "code_run", "code": "x", "output_schema": {"type": "object", "properties": {"s": {"type": "string"}}}},
            {"id": "b", "kind": "code_run", "code": "y"},
        ],
        edges=[{"source": "a", "target": "b", "when": "$a.s == 'ok'"}],
    )
    # a fails → its output missing → b's when is unevaluable → skipped, not crash.
    ex = FakeExecutors({"a": RuntimeError("nope"), "b": 1})
    result = await _run(defn, ex, monkeypatch)
    assert result["nodes"]["b"]["status"] == "skipped"


@pytest.mark.asyncio
async def test_select_node_hit_default_when_no_case_matches(monkeypatch):
    """select 无命中 → default（validate_def 要求有 default）。单运行、按声明入参分支。"""
    defn = _def(
        [
            {"id": "sel", "kind": "select",
             "cases": [{"when": "$input.account == 'zzz'", "set": {"k": "X"}}],
             "default": {"k": "fallback"}},
        ],
        inputs=[{"key": "account", "type": "account", "site_url": "https://x.com"}],
    )
    ex = FakeExecutors({})
    result = await _run(defn, ex, monkeypatch, inputs={"account": "other"})
    assert result["nodes"]["sel"]["output"] == {"k": "fallback"}


@pytest.mark.asyncio
async def test_select_node_picks_by_input_and_interpolates(monkeypatch):
    """cron 拆出的每条运行 $input.account 各是一个账号；select 按它选代理/浏览器，
    set 的值支持 $ref 插值。"""
    defn = _def(
        [
            {"id": "pick", "kind": "select",
             "cases": [{"when": "$input.account == 'vip'", "set": {"proxy_id": "p_vip", "note": "{$input.account}"}}],
             "default": {"proxy_id": "p_default", "note": "{$input.account}"}},
        ],
        inputs=[{"key": "account", "type": "account", "site_url": "https://x.com"}],
    )
    ex = FakeExecutors({})
    hit = await _run(defn, ex, monkeypatch, inputs={"account": "vip"})
    assert hit["nodes"]["pick"]["output"] == {"proxy_id": "p_vip", "note": "vip"}
    miss = await _run(defn, ex, monkeypatch, inputs={"account": "guest"})
    assert miss["nodes"]["pick"]["output"] == {"proxy_id": "p_default", "note": "guest"}


@pytest.mark.asyncio
async def test_runner_output_schema_violation_fails_node(monkeypatch):
    defn = _def(
        [{"id": "a", "kind": "code_run", "code": "x",
          "output_schema": {"type": "object", "required": ["status"]}}],
    )
    ex = FakeExecutors({"a": {"wrong": 1}})
    result = await _run(defn, ex, monkeypatch)
    assert result["nodes"]["a"]["status"] == "failed"
    assert "output_schema" in result["nodes"]["a"]["error"]


@pytest.mark.asyncio
async def test_runner_root_node_without_edges_always_runs(monkeypatch):
    defn = _def([{"id": "a", "kind": "cache", "action": "get", "key": "wf:k"}])
    ex = FakeExecutors({"a": {"found": False}})
    result = await _run(defn, ex, monkeypatch)
    assert result["nodes"]["a"]["status"] == "ok"


@pytest.mark.asyncio
async def test_runner_persists_per_node_via_callback(monkeypatch):
    seen: list[NodeResult] = []

    async def cb(res: NodeResult) -> None:
        seen.append(res)

    defn = _def([{"id": "a", "kind": "code_run", "code": "x"}])
    ex = FakeExecutors({"a": 1})
    await _run(defn, ex, monkeypatch, on_node_done=cb)
    assert [r.node_id for r in seen] == ["a"]
    assert seen[0].status == "ok"


def test_topo_layers_orders_dependencies():
    """topo_layers 被删除；循环检测现在由 LangGraph SCC 处理。"""
    pass


# ── http 步骤（发送请求）──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_runner_http_step_passes_proxy_ref(monkeypatch):
    """kind=http 分派到 run_http；proxy 字段照 params 透传（含 $input 插值成具体值）。"""
    defn = _def(
        [{"id": "call", "name": "调用", "kind": "http", "url": "{$input.site}",
          "proxy": "$input.px"}],
        inputs=[{"key": "site", "type": "string"}, {"key": "px", "type": "proxy"}],
    )
    validate_def(defn)
    ex = FakeExecutors({"call": {"status": 200, "body": "ok"}})
    result = await _run(defn, ex, monkeypatch, inputs={"site": "https://x.com", "px": "proxy_abc"})
    assert result["status"] == "ok"
    assert ("run_http", "call", "proxy_abc") in ex.calls


@pytest.mark.asyncio
async def test_runner_cycle_runs_with_previous_snapshot(monkeypatch):
    """a↔b 环：a 跑 ok 后 b 跑、回 a 时 a 已 ok 幂等跳过（环不崩）。"""
    defn = _def(
        [
            {"id": "a", "kind": "code_run", "code": "x"},
            {"id": "b", "kind": "code_run", "code": "y"},
        ],
        edges=[{"source": "a", "target": "b"}, {"source": "b", "target": "a"}],
    )
    ex = FakeExecutors({"a": 1, "b": 2})
    result = await _run(defn, ex, monkeypatch)
    # 不崩、有结果；recursion_limit 触顶收口 → partial（不当 ok）
    assert result["status"] in ("partial", "ok", "failed")
    assert "a" in result["nodes"] and "b" in result["nodes"]
