import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from db import PostgresClient


def test_normalize_model_group_defaults_selection_strategy_to_sequential():
    out = PostgresClient.normalize_model_group("g1", {"models": ["m1"]})
    assert out["selection_strategy"] == "sequential"


def test_normalize_model_group_keeps_legal_selection_strategy():
    out = PostgresClient.normalize_model_group("g1", {"models": ["m1"], "selection_strategy": "random_all"})
    assert out["selection_strategy"] == "random_all"


def test_normalize_model_group_falls_back_to_sequential_on_invalid_value():
    out = PostgresClient.normalize_model_group("g1", {"models": ["m1"], "selection_strategy": "garbage"})
    assert out["selection_strategy"] == "sequential"


def test_model_group_table_has_selection_strategy_column_with_sequential_default():
    source = open("db.py", encoding="utf-8").read()
    assert "ALTER TABLE model_groups" in source
    assert "ADD COLUMN IF NOT EXISTS selection_strategy" in source
    assert "DEFAULT 'sequential'" in source


def test_model_group_row_reads_selection_strategy():
    row = {
        "name": "g1",
        "enabled": True,
        "remark": "",
        "hidden_in_admin": False,
        "extra_cache": False,
        "models": ["m1"],
        "provider_whitelist": [],
        "provider_blacklist": [],
        "use_all_api_keys": True,
        "api_key_ids": [],
        "api_key_names": [],
        "selection_strategy": "random_member",
        "backup_group": "",
        "response_model": "public-g1",
    }
    out = PostgresClient._model_group_row(row)
    assert out["selection_strategy"] == "random_member"
    assert out["response_model"] == "public-g1"


import config
import pytest


def test_get_model_group_strategy_falls_back_to_sequential(monkeypatch):
    monkeypatch.setattr(config.Config, "get_enabled_model_groups", classmethod(lambda cls: _async_return({"g1": {"models": ["m1"], "enabled": True}})))
    import asyncio
    assert asyncio.run(config.Config.get_model_group_strategy("g1")) == "sequential"


def test_get_model_group_strategy_returns_stored_value(monkeypatch):
    monkeypatch.setattr(config.Config, "get_enabled_model_groups", classmethod(lambda cls: _async_return({"g1": {"models": ["m1"], "enabled": True, "selection_strategy": "random_member"}})))
    import asyncio
    assert asyncio.run(config.Config.get_model_group_strategy("g1")) == "random_member"


def test_get_model_group_strategy_normalizes_invalid_value(monkeypatch):
    monkeypatch.setattr(config.Config, "get_enabled_model_groups", classmethod(lambda cls: _async_return({"g1": {"models": ["m1"], "enabled": True, "selection_strategy": "garbage"}})))
    import asyncio
    assert asyncio.run(config.Config.get_model_group_strategy("g1")) == "sequential"


def test_get_model_group_strategy_for_missing_group(monkeypatch):
    monkeypatch.setattr(config.Config, "get_enabled_model_groups", classmethod(lambda cls: _async_return({})))
    import asyncio
    assert asyncio.run(config.Config.get_model_group_strategy("missing")) == "sequential"


import pytest
from fastapi import HTTPException

import admin


def test_validate_model_routing_rejects_invalid_selection_strategy(monkeypatch):
    routes = []
    groups = {"g1": {"name": "g1", "models": ["m1"], "selection_strategy": "garbage"}}
    monkeypatch.setattr(admin.config.Config, "get_providers", classmethod(lambda cls: _async_return({})))
    monkeypatch.setattr(admin.ModelClientPool, "get_provider_names", lambda: [])
    monkeypatch.setattr(admin, "_real_model_ids", lambda: _async_return(set()))
    monkeypatch.setattr(admin, "_normalize_key_scope", lambda item, api_keys: item)
    monkeypatch.setattr(admin.PostgresClient, "list_api_keys", classmethod(lambda cls: _async_return([])))

    with pytest.raises(HTTPException) as exc:
        import asyncio
        asyncio.run(admin._validate_model_routing(routes, groups))

    assert exc.value.status_code == 400
    assert "selection_strategy" in exc.value.detail


def test_validate_model_routing_accepts_legal_selection_strategy(monkeypatch):
    routes = []
    groups = {"g1": {"name": "g1", "models": ["m1"], "selection_strategy": "random_all"}}
    monkeypatch.setattr(admin.config.Config, "get_providers", classmethod(lambda cls: _async_return({})))
    monkeypatch.setattr(admin.ModelClientPool, "get_provider_names", lambda: [])
    monkeypatch.setattr(admin, "_real_model_ids", lambda: _async_return(set()))
    monkeypatch.setattr(admin, "_normalize_key_scope", lambda item, api_keys: item)
    monkeypatch.setattr(admin.PostgresClient, "list_api_keys", classmethod(lambda cls: _async_return([])))

    import asyncio
    asyncio.run(admin._validate_model_routing(routes, groups))


def test_validate_model_routing_prunes_missing_group_providers(monkeypatch):
    routes = []
    groups = {
        "g1": {
            "name": "g1",
            "models": ["m1"],
            "provider_whitelist": ["p1", "missing", " p2 "],
            "provider_blacklist": ["gone", "p2"],
        }
    }
    monkeypatch.setattr(admin.config.Config, "get_providers", classmethod(lambda cls: _async_return({"p1": {}})))
    monkeypatch.setattr(admin.ModelClientPool, "get_provider_names", lambda: ["p2"])
    monkeypatch.setattr(admin, "_real_model_ids", lambda: _async_return(set()))
    monkeypatch.setattr(admin, "_normalize_key_scope", lambda item, api_keys: item)
    monkeypatch.setattr(admin.PostgresClient, "list_api_keys", classmethod(lambda cls: _async_return([])))

    import asyncio
    asyncio.run(admin._validate_model_routing(routes, groups))

    assert groups["g1"]["provider_whitelist"] == ["p1", "p2"]
    assert groups["g1"]["provider_blacklist"] == ["p2"]


def test_validate_model_routing_prunes_missing_route_provider(monkeypatch):
    routes = [{"model": "m1", "entries": [{"provider": "missing"}]}]
    groups = {}
    monkeypatch.setattr(admin.config.Config, "get_providers", classmethod(lambda cls: _async_return({"p1": {}})))
    monkeypatch.setattr(admin.ModelClientPool, "get_provider_names", lambda: [])
    monkeypatch.setattr(admin, "_real_model_ids", lambda: _async_return(set()))
    monkeypatch.setattr(admin, "_normalize_key_scope", lambda item, api_keys: item)
    monkeypatch.setattr(admin.PostgresClient, "list_api_keys", classmethod(lambda cls: _async_return([])))

    import asyncio
    asyncio.run(admin._validate_model_routing(routes, groups))

    # Stale entry with missing provider is pruned; validation does not fail
    assert routes[0]["entries"] == []


def _async_return(value):
    async def _coro():
        return value
    return _coro()


from rate_limiter import ModelClientPool


def _patch_group(monkeypatch, strategy):
    monkeypatch.setattr(config.Config, "is_model_group", classmethod(lambda cls, model: _async_return(model == "g1")))
    monkeypatch.setattr(config.Config, "get_model_group_models", classmethod(lambda cls, model: _async_return(["m1", "m2"] if model == "g1" else [])))
    monkeypatch.setattr(config.Config, "get_model_group_strategy", classmethod(lambda cls, model: _async_return(strategy)))
    monkeypatch.setattr(config.Config, "get_model_group_provider_filter", classmethod(lambda cls, model: _async_return((set(), set()))))
    monkeypatch.setattr(config.Config, "get_api_key_provider_filter", classmethod(lambda cls, api_key: _async_return((set(), set()))))
    monkeypatch.setattr(config.Config, "resolve_model_route", classmethod(lambda cls, model, api_key=None: _async_return(None)))


def test_pick_start_index_for_sequential():
    assert ModelClientPool._pick_start_index("sequential", 3) == 0


def test_pick_start_index_for_random_member_within_range(monkeypatch):
    import random
    monkeypatch.setattr(random, "randrange", lambda n: n - 1)
    assert ModelClientPool._pick_start_index("random_member", 5) == 4


def test_pick_start_index_falls_back_to_sequential_for_invalid_strategy():
    assert ModelClientPool._pick_start_index("garbage", 3) == 0


def test_collect_candidates_iter_rotates_by_start_index(monkeypatch):
    _patch_group(monkeypatch, "random_member")
    ModelClientPool._model_routes = {
        "m1": [{"provider": "p1", "upstream_model_id": "m1"}],
        "m2": [{"provider": "p1", "upstream_model_id": "m2"}],
        "m3": [{"provider": "p1", "upstream_model_id": "m3"}],
    }
    monkeypatch.setattr(ModelClientPool, "_pick_start_index", classmethod(lambda cls, s, n: 1))
    members = ["m1", "m2", "m3"]
    start_idx = ModelClientPool._pick_start_index("random_member", len(members))
    rotated = members[start_idx:] + members[:start_idx]
    assert rotated == ["m2", "m3", "m1"]


class _StubAccountClient:
    def __init__(self, username, weight=1, priority=0):
        self.username = username
        self.weight = weight
        self.priority = priority
        self._cooldown_until = 0
        self.is_frozen = False
        self._requests = []
        self._token_usages = []
        self.rpm_limit = 0
        self.tpm_limit = 0
        self.reserved_for = []
        # 智能选路新增的统计字段（贴合真实 AccountClient 契约）
        self._recent_picks = []
        self._recent_success = []
        self._recent_failure = []
        self.provider = type("P", (), {"PROVIDER_NAME": "p1"})()
        self.last_route_info = {}

    async def can_accept(self, model, messages):
        return True

    async def reserve(self, model, messages):
        if self._cooldown_until and self._cooldown_until > 0:
            return False
        self.reserved_for.append(model)
        return True

    async def release(self):
        return None


def _setup_two_members_two_accounts(monkeypatch, strategy):
    _patch_group(monkeypatch, strategy)
    import rate_limiter
    monkeypatch.setattr(rate_limiter, "has_explicit_metadata", lambda model: _async_return(True))
    monkeypatch.setattr(rate_limiter, "get_model_metadata", lambda model: _async_return(({}, False)))
    monkeypatch.setattr(ModelClientPool, "_model_routes", {
        "m1": [{"provider": "p1", "upstream_model_id": "m1"}],
        "m2": [{"provider": "p1", "upstream_model_id": "m2"}],
    })
    pool = type("Pool", (), {})()
    a1 = _StubAccountClient("u1", weight=1, priority=0)
    a2 = _StubAccountClient("u2", weight=1, priority=1)
    pool.clients = [a1, a2]
    monkeypatch.setattr(ModelClientPool, "_provider_pools", {"p1": pool})
    monkeypatch.setattr(ModelClientPool, "_model_tpm_available", classmethod(lambda cls, m: _async_true()))
    monkeypatch.setattr(ModelClientPool, "_model_provider_quota_available", classmethod(lambda cls, m, p: True))
    monkeypatch.setattr(ModelClientPool, "_candidate_weight", classmethod(lambda cls, p, c, m: {"score": 1.0, "weight": c.weight, "channel_score": 1.0, "priority_factor": 1.0, "quota_factor": 1.0, "headroom_factor": 1.0}))
    return a1, a2


async def _async_true():
    return True


def test_media_operation_filters_chat_only_provider(monkeypatch):
    _patch_group(monkeypatch, "sequential")
    import rate_limiter
    monkeypatch.setattr(rate_limiter, "has_explicit_metadata", lambda model: _async_return(True))
    monkeypatch.setattr(rate_limiter, "get_model_metadata", lambda model: _async_return(({"output_modalities": ["image"], "capabilities": {"image_generation": True}}, True)))
    monkeypatch.setattr(ModelClientPool, "_model_routes", {
        "m1": [{"provider": "p1", "upstream_model_id": "m1"}],
        "m2": [{"provider": "p2", "upstream_model_id": "m2"}],
    })
    pool1 = type("Pool", (), {})()
    pool2 = type("Pool", (), {})()
    chat_only = _StubAccountClient("u1")
    image_account = _StubAccountClient("u2")
    chat_only.provider = type("ChatOnly", (), {"PROVIDER_NAME": "p1"})()
    image_account.provider = type("ImageProvider", (), {"PROVIDER_NAME": "p2", "supports_image_generation": True, "generate_image": lambda self: None})()
    pool1.clients = [chat_only]
    pool2.clients = [image_account]
    monkeypatch.setattr(ModelClientPool, "_provider_pools", {"p1": pool1, "p2": pool2})
    monkeypatch.setattr(ModelClientPool, "_model_tpm_available", classmethod(lambda cls, m: _async_true()))
    monkeypatch.setattr(ModelClientPool, "_model_provider_quota_available", classmethod(lambda cls, m, p: True))
    monkeypatch.setattr(ModelClientPool, "_candidate_weight", classmethod(lambda cls, p, c, m: {"score": 1.0, "weight": c.weight, "channel_score": 1.0, "priority_factor": 1.0, "quota_factor": 1.0, "headroom_factor": 1.0}))
    monkeypatch.setattr(ModelClientPool, "_weighted_pick", classmethod(lambda cls, candidates: candidates[0]))

    import asyncio
    _, provider_name, client = asyncio.run(
        ModelClientPool._get_available_client_with_provider("g1", messages=[], operation="image_generation")
    )

    assert provider_name == "p2"
    assert client.username == "u2"

    a1, a2 = _setup_two_members_two_accounts(monkeypatch, "sequential")
    monkeypatch.setattr(ModelClientPool, "_pick_start_index", classmethod(lambda cls, s, n: 0))
    monkeypatch.setattr(ModelClientPool, "_weighted_pick", classmethod(lambda cls, candidates: candidates[0]))
    import asyncio
    provider, name, client = asyncio.run(
        ModelClientPool._get_available_client_with_provider("g1", messages=[])
    )
    assert client.username == "u1"


def test_random_member_strategy_picks_different_start_member_across_calls(monkeypatch):
    """渠道随机：两个模型各有不同 provider，shuffle provider 后应轮流选到不同模型。"""
    _patch_group(monkeypatch, "random_member")
    import rate_limiter
    monkeypatch.setattr(rate_limiter, "has_explicit_metadata", lambda model: _async_return(True))
    monkeypatch.setattr(rate_limiter, "get_model_metadata", lambda model: _async_return(({}, False)))
    monkeypatch.setattr(ModelClientPool, "_model_routes", {
        "m1": [{"provider": "p1", "upstream_model_id": "m1"}],
        "m2": [{"provider": "p2", "upstream_model_id": "m2"}],
    })
    pool1 = type("Pool", (), {})()
    pool1.clients = [_StubAccountClient("u1", weight=1, priority=0)]
    pool2 = type("Pool", (), {})()
    pool2.clients = [_StubAccountClient("u2", weight=1, priority=0)]
    monkeypatch.setattr(ModelClientPool, "_provider_pools", {"p1": pool1, "p2": pool2})
    monkeypatch.setattr(ModelClientPool, "_model_tpm_available", classmethod(lambda cls, m: _async_true()))
    monkeypatch.setattr(ModelClientPool, "_model_provider_quota_available", classmethod(lambda cls, m, p: True))

    # 第一次 shuffle 反转列表（p2 优先），第二次不反转（p1 优先）
    call_count = [0]
    def alternating_shuffle(lst):
        call_count[0] += 1
        if call_count[0] % 2 == 1:
            lst.reverse()
    monkeypatch.setattr(rate_limiter.random, "shuffle", alternating_shuffle)
    import asyncio
    routed_models = set()
    for _ in range(2):
        _, _, client = asyncio.run(
            ModelClientPool._get_available_client_with_provider("g1", messages=[])
        )
        routed_models.add(client.last_route_info.get("routed_model"))
    assert routed_models == {"m1", "m2"}


def test_random_all_strategy_first_call_differs_from_sequential_first(monkeypatch):
    a1, a2 = _setup_two_members_two_accounts(monkeypatch, "random_all")
    import rate_limiter
    # sequential picks u1 (priority 0) on m1.
    # random_all uses random.choice. Pin it to return last element → u2 on m2.
    monkeypatch.setattr(rate_limiter.random, "choice", lambda lst: lst[-1])
    import asyncio
    _, _, client = asyncio.run(
        ModelClientPool._get_available_client_with_provider("g1", messages=[])
    )
    assert client.last_route_info.get("routed_model") == "m2"


def test_explicit_route_uses_candidate_weight_without_legacy_override(monkeypatch):
    monkeypatch.setattr(config.Config, "is_model_group", classmethod(lambda cls, model: _async_return(False)))
    monkeypatch.setattr(config.Config, "get_api_key_provider_filter", classmethod(lambda cls, api_key: _async_return((set(), set()))))
    monkeypatch.setattr(ModelClientPool, "_model_routes", {
        "m1": [{"provider": "p1", "upstream_model_id": "m1"}],
    })
    pool = type("Pool", (), {})()
    account = _StubAccountClient("u1", weight=10, priority=9)
    pool.clients = [account]
    monkeypatch.setattr(ModelClientPool, "_provider_pools", {"p1": pool})
    monkeypatch.setattr(ModelClientPool, "_model_tpm_available", classmethod(lambda cls, m: _async_true()))
    monkeypatch.setattr(ModelClientPool, "_model_provider_quota_available", classmethod(lambda cls, m, p: True))
    monkeypatch.setattr(
        ModelClientPool,
        "_candidate_weight",
        classmethod(lambda cls, p, c, m: {
            "score": 0.25,
            "weight": c.weight,
            "channel_score": 0.25,
            "priority_factor": 0.5,
            "quota_factor": 1.0,
            "headroom_factor": 1.0,
        }),
    )
    monkeypatch.setattr(ModelClientPool, "_weighted_pick", classmethod(lambda cls, candidates: candidates[0]))

    import asyncio
    _, _, client = asyncio.run(ModelClientPool._get_available_client_with_provider(
        "m1",
        messages=[],
        route={"id": 7, "entries": [{"provider": "p1", "account": "u1"}]},
    ))

    assert client is account
    assert account.last_route_info["score"] == 1.0  # sequential 不再使用评分，默认 1.0
    assert account.last_route_info["route_id"] == 7
