"""Terminal hook（结束/失败合并面板）行为回归：notify_when 时机门控 + Agent 重试。"""
import asyncio
import os
import sys

import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)
for _p in (os.path.join(_proj, "server"),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from dotenv_loader import load_project_env  # noqa: E402

load_project_env()

import agent.workflow_service as svc  # noqa: E402

DEFROW = {"id": 1, "name": "wf"}


@pytest.mark.asyncio
async def test_fire_terminal_gating(monkeypatch):
    """notify_when 决定通知时机；cancelled/interrupted 不报；agent_id 触发重试。"""
    calls: list[tuple] = []

    async def fake_dispatch(owner, channels, text, run_id, status, fn, fe, extra_params=None):
        calls.append(("notify", status, tuple(channels)))

    async def fake_retry(agent_id, def_row, run_id, fn, fe):
        calls.append(("retry", agent_id))

    monkeypatch.setattr(svc, "_dispatch_notify", fake_dispatch)
    monkeypatch.setattr(svc, "_retry_with_agent", fake_retry)

    defn = {
        "nodes": [{"id": "a", "name": "A", "kind": "cache", "action": "get", "key": "wf:k"}],
        "end": {"notify_template": "wf {$run.status}", "notify_channels": ["ch"],
                "notify_when": "success"},
        "failure": {"agent_id": 7},
    }

    async def run(status: str) -> list[tuple]:
        calls.clear()
        await svc._fire_terminal(DEFROW, defn, 9, {"status": status, "nodes": {}}, "owner")
        return list(calls)

    # when=success：成功发、失败不发（但重试仍触发）、cancelled 什么都不发
    r = await run("ok")
    assert ("notify", "ok", ("ch",)) in r
    r = await run("failed")
    assert not any(c[0] == "notify" for c in r) and ("retry", 7) in r
    r = await run("cancelled")
    assert r == []

    # when=failed：只有失败发
    defn["end"]["notify_when"] = "failed"
    r = await run("failed")
    assert ("notify", "failed", ("ch",)) in r and ("retry", 7) in r
    r = await run("ok")
    assert not any(c[0] == "notify" for c in r)

    # when=always：成功失败都发
    defn["end"]["notify_when"] = "always"
    r = await run("ok")
    assert ("notify", "ok", ("ch",)) in r
    r = await run("failed")
    assert ("notify", "failed", ("ch",)) in r and ("retry", 7) in r

    # 未配重试 Agent → 失败也不重试
    defn["failure"] = {}
    r = await run("failed")
    assert ("notify", "failed", ("ch",)) in r and not any(c[0] == "retry" for c in r)


@pytest.mark.asyncio
async def test_resolve_inputs_manual_and_typed(monkeypatch):
    """手跑（不选启动方式）时声明入参由 args 填进 $input；类型按声明矫正。"""
    defn = {
        "inputs": [{"key": "site", "type": "string"}, {"key": "pages", "type": "number"}],
        "triggers": [
            {"id": "t_custom", "kind": "cron", "cron": "0 3 * * *",
             "params": {"source": "custom", "value": {"site": "fallback.com", "pages": 1}}},
            {"id": "t_acct", "kind": "cron", "cron": "0 4 * * *",
             "params": {"source": "account_list", "url": "https://x.com/login", "multiple": False}},
            {"id": "t_acct_multi", "kind": "cron", "cron": "0 5 * * *",
             "params": {"source": "account_list", "url": "https://x.com/login", "multiple": True}},
        ],
        "nodes": [{"id": "a", "kind": "run_session", "sop": "go {$input.site} {$input.pages}"}],
        "edges": [],
    }

    async def fake_accounts(owner, url):
        return [{"account": "u1"}]

    monkeypatch.setattr(svc, "_resolve_accounts", fake_accounts)

    # 手动/隐式启动：args 直接按声明键填进 $input（原来这里返回空，表单值只停在 $args）
    out = await svc._resolve_inputs(defn, None, "owner", None, {"site": "a.com", "pages": "3"})
    assert out == {"site": "a.com", "pages": 3}

    # custom 启动方式：value 打底 + 声明键的显式 args 覆盖 + 类型矫正
    out = await svc._resolve_inputs(defn, {"id": "t_custom"}, "owner", None, {"pages": "9"})
    assert out == {"site": "fallback.com", "pages": 9}

    # account_list（不扇出）：$input.accounts = 解析出的账号列表
    out = await svc._resolve_inputs(defn, {"id": "t_acct"}, "owner", None, {})
    assert out["accounts"] == [{"account": "u1"}]

    # account_list 扇出单跑：只放当前账号。即便 accounts 声明成 array 也不矫正——
    # 值是引擎给的（扇出时是单个账号对象），形状本就对。
    out = await svc._resolve_inputs(defn, {"id": "t_acct_multi"}, "owner", None, {},
                                    single_account={"account": "u2"})
    assert out == {"accounts": {"account": "u2"}}

    defn["inputs"].append({"key": "accounts", "type": "array", "note": "账号列表"})
    out = await svc._resolve_inputs(defn, {"id": "t_acct_multi"}, "owner", None, {},
                                    single_account={"account": "u2"})
    assert out == {"accounts": {"account": "u2"}}
