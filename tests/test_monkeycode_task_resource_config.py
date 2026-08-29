"""Task resource config resolution + redaction + merge (Phase A1).

Pure-logic tests for the canonical Task resource path: the DTO never leaks
secret-bearing wire-spec keys (tokens, headers, env), the MCP base merges with
the per-task overlay so issue-workflow survives a hot-update, ``resource_id``
refs are folded from ``extra.skill_ids``/``extra.plugin_ids`` and unauthorized
ids are rejected (→ 403) before persistence, and audit bodies carry only
per-kind counts. No DB needed — the service helpers operate on plain dicts.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from monkeycode_compat import routes_task
from monkeycode_compat import task_service as task_service_module
from monkeycode_compat.task_service import (
    TaskService,
    _merge_mcp_config,
    _redact_resource_config,
)


# ---- redaction: secrets and URL token never leave the service -------------

def test_redact_strips_secret_keys_and_url_token():
    redacted = _redact_resource_config([
        {
            "name": "issue-workflow",
            "type": "sse",
            "url": "https://host/mcp/issue-workflow/sse?token=secret-abc&keep=1",
            "token": "secret-abc",
            "headers": {"Authorization": "Bearer x"},
            "env": {"KEY": "v"},
        },
        {"name": "plain", "url": "https://host/no-token"},
    ])
    first = redacted[0]
    assert "token" not in first
    assert "headers" not in first
    assert "env" not in first
    assert "token=" not in first["url"]
    assert "keep=1" in first["url"]  # non-token query params preserved
    assert redacted[1]["url"] == "https://host/no-token"


def test_redact_handles_non_list_and_non_dict_entries():
    assert _redact_resource_config(None) == []
    assert _redact_resource_config([None, "x", 5, {"name": "ok"}]) == [{"name": "ok"}]


# ---- merge: overlay wins, issue-workflow survives base update -------------

def test_merge_overlay_wins_over_base_by_name():
    merged = _merge_mcp_config(
        [{"name": "shared", "url": "https://old"}, {"name": "issue-workflow", "url": "https://base"}],
        [{"name": "issue-workflow", "url": "https://overlay-token"}],
    )
    by_name = {item["name"]: item for item in merged}
    assert by_name["shared"]["url"] == "https://old"
    assert by_name["issue-workflow"]["url"] == "https://overlay-token"


def test_merge_keeps_unnamed_entries_prepended():
    merged = _merge_mcp_config([{"url": "https://unnamed"}], [{"name": "x"}])
    assert merged[0]["url"] == "https://unnamed"
    assert merged[1]["name"] == "x"


# ---- resolver: skill_ids/plugin_ids folded + unauthorized rejected --------

def _user():
    return SimpleNamespace(id="user-1", role="user")


def _request():
    # request.base_url is a property on Starlette Request; the helper reads
    # ``str(request.base_url).rstrip("/")``.
    return SimpleNamespace(base_url="https://api.test/")


async def _fake_team_id(_uid: str) -> str:
    return "team-1"


@pytest.mark.asyncio
async def test_resolve_folds_skill_ids_into_config(monkeypatch):
    async def fake_resolve(user_id, team_id, resource_type, bindings, *, request_base_url=""):
        assert resource_type == "skill"
        assert bindings == [{"resource_id": "sk-1"}, {"resource_id": "sk-2"}]
        return [{"name": "sk-1", "source": "archive", "url": "https://x"}, {"name": "sk-2", "source": "archive", "url": "https://y"}]

    monkeypatch.setattr(routes_task, "resolve_reference_specs", fake_resolve)
    monkeypatch.setattr(routes_task, "resolve_team_id", _fake_team_id)

    req = {"extra": {"skill_ids": ["sk-1", "sk-2"]}}
    patch = await routes_task._resolve_task_resource_configs(_user(), req, _request())
    assert [s["name"] for s in patch["skill_config"]] == ["sk-1", "sk-2"]


@pytest.mark.asyncio
async def test_resolve_merges_explicit_config_with_ids(monkeypatch):
    async def fake_resolve(user_id, team_id, resource_type, bindings, *, request_base_url=""):
        # Mirror the real resolver: resource_id refs become resolved specs,
        # plain dicts (no resource_id) pass through verbatim.
        out = []
        for b in bindings:
            rid = b.get("resource_id")
            out.append({"name": rid, "source": "archive"} if rid else dict(b))
        return out

    monkeypatch.setattr(routes_task, "resolve_reference_specs", fake_resolve)
    monkeypatch.setattr(routes_task, "resolve_team_id", _fake_team_id)

    req = {
        "extra": {"plugin_ids": ["p-1"]},
        "plugin_config": [{"name": "explicit", "url": "https://x"}],
    }
    patch = await routes_task._resolve_task_resource_configs(_user(), req, _request())
    names = [p["name"] for p in patch["plugin_config"]]
    assert "p-1" in names and "explicit" in names


@pytest.mark.asyncio
async def test_resolve_rejects_unauthorized_resource_id(monkeypatch):
    async def fake_resolve(user_id, team_id, resource_type, bindings, *, request_base_url=""):
        raise ValueError("resource_not_granted:nope")

    monkeypatch.setattr(routes_task, "resolve_reference_specs", fake_resolve)
    monkeypatch.setattr(routes_task, "resolve_team_id", _fake_team_id)

    req = {"extra": {"skill_ids": ["nope"]}}
    with pytest.raises(HTTPException) as exc:
        await routes_task._resolve_task_resource_configs(_user(), req, _request())
    assert exc.value.status_code == 403
    assert "资源未授权" in exc.value.detail


@pytest.mark.asyncio
async def test_resolve_dedups_by_name(monkeypatch):
    async def fake_resolve(user_id, team_id, resource_type, bindings, *, request_base_url=""):
        # Resolver returns two entries with the same name (e.g. id + explicit).
        return [{"name": "dup", "url": "https://a"}, {"name": "dup", "url": "https://b"}]

    monkeypatch.setattr(routes_task, "resolve_reference_specs", fake_resolve)
    monkeypatch.setattr(routes_task, "resolve_team_id", _fake_team_id)

    req = {"mcp_config": [{"name": "dup"}]}
    patch = await routes_task._resolve_task_resource_configs(_user(), req, _request())
    assert len(patch["mcp_config"]) == 1
    assert patch["mcp_config"][0]["url"] == "https://a"  # first wins


# ---- audit: only counts, never full wire specs ---------------------------

def test_audit_replaces_config_lists_with_counts():
    audited = routes_task._audit_resource_counts({
        "content": "hi",
        "mcp_config": [{"name": "a"}, {"name": "b"}],
        "skill_config": [{"name": "s"}],
        "plugin_config": [],
        "title": "t",
    })
    assert audited["mcp_config"] == 2
    assert audited["skill_config"] == 1
    assert audited["plugin_config"] == 0
    assert audited["content"] == "hi"
    assert audited["title"] == "t"


@pytest.mark.asyncio
@pytest.mark.parametrize(("load_session", "fresh"), [(True, False), (False, True)])
async def test_restart_task_runtime_maps_load_session_to_fresh(monkeypatch, load_session, fresh):
    task = SimpleNamespace(id="task-1", user_id="user-1", mcp_user_id=None)
    calls = []

    async def owned(*_args, **_kwargs):
        return task

    async def live(bound_task):
        assert bound_task is task
        return "session-1"

    class Client:
        async def restart_node_session_runtime(self, session_id, *, fresh=False):
            calls.append((session_id, fresh))
            return {"ok": True}

    # restart re-enables the task principal before resuming; stub it so the
    # minimal fixture does not need a live DB / mcp_plugin_store.
    async def enable(self, bound_task):
        return None

    service = TaskService()
    monkeypatch.setattr(service, "_owned_task_or_raise", owned)
    monkeypatch.setattr(service, "_live_node_session_id", live)
    monkeypatch.setattr(TaskService, "_enable_task_mcp_principal", enable)
    monkeypatch.setattr(task_service_module, "get_local_node_client", lambda: Client())

    result = await service.restart_task_runtime(
        "user-1", "task-1", load_session=load_session
    )

    assert calls == [("session-1", fresh)]
    assert result["load_session"] is load_session
    assert result["detail"] == {"ok": True}
