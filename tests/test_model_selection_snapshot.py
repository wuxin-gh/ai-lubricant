from __future__ import annotations

import asyncio
from types import MappingProxyType, SimpleNamespace

import main
import model_catalog
from rate_limiter import ModelClientPool, NoAvailableAccountError


def _snapshot(generation: int, groups: dict | None = None, metadata: dict | None = None):
    groups = groups or {}
    frozen_groups = MappingProxyType({name: MappingProxyType(dict(group)) for name, group in groups.items()})
    index = {}
    for name, group in frozen_groups.items():
        index[group.get("name") or name] = group
        for alias in group.get("aliases", ()):
            index.setdefault(alias, group)
    return model_catalog.ModelCatalogSnapshot(
        generation=generation,
        fingerprint=str(generation),
        groups=frozen_groups,
        group_index=MappingProxyType(index),
        metadata=MappingProxyType(metadata or {}),
        default=MappingProxyType({}),
        group_metadata=MappingProxyType({}),
    )


def test_outer_retry_captures_one_snapshot_per_attempt(monkeypatch):
    snapshots = [_snapshot(10), _snapshot(11), _snapshot(12)]
    current_calls = 0
    acquired = []

    def current_snapshot():
        nonlocal current_calls
        value = snapshots[min(current_calls, 2)]
        current_calls += 1
        return value

    class Client:
        username = "acct"

        async def chat(self, *args, **kwargs):
            if len(acquired) == 1:
                raise RuntimeError("retry")
            yield {"choices": [{"message": {"content": "ok"}}]}

    account = SimpleNamespace(last_route_info={}, release=lambda: asyncio.sleep(0))

    async def acquire(*args, snapshot=None, **kwargs):
        acquired.append(snapshot.generation)
        account.last_route_info = {"provider": "p", "account": "acct", "routed_model": "m", "catalog_generation": snapshot.generation}
        return Client(), "p", account

    monkeypatch.setattr(main.model_catalog, "current_snapshot", current_snapshot)
    monkeypatch.setattr(ModelClientPool, "get_model_providers", lambda model: ["p"])
    monkeypatch.setattr(ModelClientPool, "acquire_client_with_provider", acquire)
    monkeypatch.setattr(main.config.Config, "get_provider_retry_count", lambda provider: 1)
    monkeypatch.setattr(main.config.Config, "is_model_group", classmethod(lambda cls, model, snapshot=None: asyncio.sleep(0, result=False)))
    monkeypatch.setattr(ModelClientPool, "record_channel_failure", lambda *a, **k: None)
    monkeypatch.setattr(ModelClientPool, "record_account_failure", lambda *a, **k: None)
    monkeypatch.setattr(ModelClientPool, "record_account_success", lambda *a, **k: None)
    monkeypatch.setattr(ModelClientPool, "resolve_upstream_id", lambda provider, model: model)
    monkeypatch.setattr(ModelClientPool, "get_provider_pool", lambda provider: None)

    async def collect():
        return [item async for item in main._chat_with_retry_for_model("m", [], False)]

    try:
        asyncio.run(collect())
    except Exception:
        pass
    assert acquired == [11, 12]


def test_snapshot_type_error_is_not_retried_without_snapshot():
    calls = []

    async def broken(*, snapshot=None):
        calls.append(snapshot)
        raise TypeError("invalid snapshot record")

    async def invoke():
        await main._catalog_call(broken, snapshot=_snapshot(40))

    try:
        asyncio.run(invoke())
    except TypeError as exc:
        assert str(exc) == "invalid snapshot record"
    else:
        raise AssertionError("expected TypeError")
    assert len(calls) == 1


def test_nested_response_rewrite_keeps_original_group_identity(monkeypatch):
    snapshot = _snapshot(41)
    rewritten = []

    class Client:
        username = "acct"

        async def chat(self, *args, **kwargs):
            yield {"message": {"model": "upstream", "content": []}}

    account = SimpleNamespace(
        last_route_info={"provider": "p", "account": "acct", "routed_model": "m"},
        release=lambda: asyncio.sleep(0),
    )

    async def acquire(*args, snapshot=None, **kwargs):
        return Client(), "p", account

    def rewrite(chunk, model, rewrite_nested=False):
        rewritten.append((model, rewrite_nested))
        return chunk

    monkeypatch.setattr(main.model_catalog, "current_snapshot", lambda: snapshot)
    monkeypatch.setattr(ModelClientPool, "get_model_providers", lambda model: ["p"])
    monkeypatch.setattr(ModelClientPool, "acquire_client_with_provider", acquire)
    monkeypatch.setattr(main.config.Config, "get_provider_retry_count", lambda provider: 0)
    monkeypatch.setattr(main.config.Config, "stream_incomplete_error_enabled", lambda: False)
    monkeypatch.setattr(main.config.Config, "is_model_group", classmethod(lambda cls, model, snapshot=None: asyncio.sleep(0, result=False)))
    monkeypatch.setattr(ModelClientPool, "record_account_success", lambda *a, **k: None)
    monkeypatch.setattr(ModelClientPool, "resolve_upstream_id", lambda provider, model: model)
    monkeypatch.setattr(main, "_stream_chunk_with_public_model", rewrite)

    async def collect():
        return [item async for item in main._chat_with_retry_for_model(
            "g", [], False,
            _stable_response_model="stable-public",
            _group_request_identity=True,
        )]

    try:
        asyncio.run(collect())
    except Exception:
        pass
    assert rewritten == [("stable-public", True)]


def test_internal_selection_reuses_snapshot_on_reserve_retry(monkeypatch):
    snapshot = _snapshot(21)
    seen = []
    calls = 0

    async def candidate_models(cls, model_id, route=None, *, is_group=None, snapshot=None):
        seen.append(snapshot.generation)
        return [model_id]

    async def collect(cls, *args, snapshot=None, **kwargs):
        nonlocal calls
        seen.append(snapshot.generation)
        calls += 1
        account = SimpleNamespace(username=f"a{calls}", priority=0, weight=1)
        return ([{"provider_name": "p", "account_client": account, "routed_model": "m", "route_info": {"score": 1}}], [], {})

    async def reserve(cls, candidates, *args, **kwargs):
        return "client", "p", candidates[0]["account_client"]

    monkeypatch.setattr(ModelClientPool, "_candidate_models", classmethod(candidate_models))
    monkeypatch.setattr(ModelClientPool, "_collect_candidates", classmethod(collect))
    monkeypatch.setattr(ModelClientPool, "_select_and_reserve_candidates", classmethod(reserve))
    monkeypatch.setattr(ModelClientPool, "_model_tpm_available", classmethod(lambda cls, model: asyncio.sleep(0, result=True)))
    monkeypatch.setattr(main.config.Config, "is_model_group", classmethod(lambda cls, model, snapshot=None: asyncio.sleep(0, result=False)))
    monkeypatch.setattr(main.config.Config, "get_api_key_strategy", classmethod(lambda cls, key: asyncio.sleep(0, result="sequential")))

    # The real implementation now exhausts reserve candidates in one collected set;
    # assert every snapshot-aware stage receives the exact same object.
    result = asyncio.run(ModelClientPool._get_available_client_with_provider("m", snapshot=snapshot))
    assert result[1] == "p"
    assert seen and set(seen) == {21}


def test_models_response_build_uses_memory_snapshot_only(monkeypatch):
    snapshot = _snapshot(31, metadata={"m": MappingProxyType({"model_id": "m", "max_tokens": 10})})
    monkeypatch.setattr(model_catalog, "current_snapshot", lambda: snapshot)
    monkeypatch.setattr(ModelClientPool, "all_model_ids", classmethod(lambda cls: {"m"}))
    monkeypatch.setattr(ModelClientPool, "has_model_route", classmethod(lambda cls, model: True))
    ModelClientPool._models = []
    ModelClientPool._models_dirty = True
    ModelClientPool._models_requested_generation = 31
    ModelClientPool._models_built_generation = -1

    result = asyncio.run(ModelClientPool.get_models_response())
    assert result["data"][0]["id"] == "m"
    assert ModelClientPool._models_built_generation == 31


def test_public_models_response_hides_scheme_fallback_nodes_but_keeps_internal_cache(monkeypatch):
    derived_id = f"public-group{model_catalog.SCHEME_GROUP_SEP}1"
    groups = {
        "public-group": {
            "name": "public-group",
            "models": ("m",),
            "aliases": ("public-alias",),
            "enabled": True,
        },
        derived_id: {
            "name": derived_id,
            "models": ("m",),
            "aliases": (),
            "enabled": True,
        },
    }
    snapshot = _snapshot(
        32,
        groups=groups,
        metadata={"m": MappingProxyType({"model_id": "m", "max_tokens": 10})},
    )
    monkeypatch.setattr(model_catalog, "current_snapshot", lambda: snapshot)
    monkeypatch.setattr(ModelClientPool, "all_model_ids", classmethod(lambda cls: {"m"}))
    monkeypatch.setattr(ModelClientPool, "has_model_route", classmethod(lambda cls, model: model == "m"))
    ModelClientPool._models = []
    ModelClientPool._models_by_id = {}
    ModelClientPool._models_dirty = True
    ModelClientPool._models_requested_generation = 32
    ModelClientPool._models_built_generation = -1

    result = asyncio.run(ModelClientPool.get_models_response())
    public_ids = {item["id"] for item in result["data"]}

    assert {"m", "public-group", "public-alias"} <= public_ids
    assert derived_id not in public_ids
    assert derived_id in ModelClientPool._models_by_id

    result["data"][0]["id"] = "mutated"
    second = asyncio.run(ModelClientPool.get_models_response())
    assert "mutated" not in {item["id"] for item in second["data"]}
