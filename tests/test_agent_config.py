import sys, os

# Ensure the worktree root is on sys.path so that
# ``from agent_service_v2.config import AgentConfig`` resolves
_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from agent_service_v2.config import AgentConfig


def _assert_default_config(cfg: AgentConfig) -> None:
    assert cfg.enabled is False
    # 大脑：网关 Key + 模型 + 映射 + 思考档位（旧 api_key/model 列已退役）。
    assert cfg.main_api_key_id is None
    assert cfg.main_model == ""
    assert cfg.model_mapping == {}
    assert cfg.thinking == ""
    assert cfg.subagent_model == ""
    assert cfg.max_turns == 200
    assert cfg.max_concurrent_tasks == 5
    assert cfg.browser_enabled is False
    assert cfg.subagent_enabled is True
    assert cfg.cdp_bridge_mode == "stdio"
    assert cfg.cdp_bridge_token == ""
    assert cfg.workspace_root == "agent/workspace"
    assert cfg.allowed_roots == ["agent/workspace"]
    assert cfg.denied_patterns == [
        r"^/etc/",
        r"^/var/",
        r"config\.json$",
        r"db\.py$",
        r"\.env$",
        r"\.git/",
        r"node_modules/",
    ]


def test_agent_config_defaults() -> None:
    cfg = AgentConfig()

    assert cfg.enabled is False
    assert cfg.max_turns == 200
    assert cfg.main_model == ""
    assert cfg.subagent_model == ""
    assert cfg.cdp_bridge_mode == "stdio"
    assert cfg.browser_enabled is False
    _assert_default_config(cfg)


def test_from_dict_sets_known_fields_and_leaves_others_default() -> None:
    cfg = AgentConfig.from_dict({"main_api_key_id": 7, "main_model": "m1", "enabled": True})

    assert cfg.enabled is True
    assert cfg.main_api_key_id == 7
    assert cfg.main_model == "m1"
    assert cfg.max_turns == 200
    assert cfg.subagent_model == ""
    assert cfg.cdp_bridge_mode == "stdio"
    assert cfg.browser_enabled is False


def test_from_dict_ignores_unknown_keys_without_raising() -> None:
    cfg = AgentConfig.from_dict({"bogus_field": 123, "main_model": "m"})

    assert cfg.main_model == "m"
    assert not hasattr(cfg, "bogus_field")

    # All other fields remain at default
    assert cfg.enabled is False
    assert cfg.main_api_key_id is None
    assert cfg.subagent_model == ""
    assert cfg.max_turns == 200
    assert cfg.browser_enabled is False
    assert cfg.cdp_bridge_mode == "stdio"
    assert cfg.workspace_root == "agent/workspace"


def test_from_dict_empty_none_and_string_return_default_config() -> None:
    assert AgentConfig.from_dict({}) == AgentConfig()
    assert AgentConfig.from_dict(None) == AgentConfig()
    assert AgentConfig.from_dict("notadict") == AgentConfig()


def test_from_dict_drops_removed_scheduler_enabled() -> None:
    """历史主配置里残留的 agent.scheduler_enabled 按未知字段忽略，不报错不保留。"""
    cfg = AgentConfig.from_dict({"scheduler_enabled": True, "main_model": "m"})

    assert not hasattr(cfg, "scheduler_enabled")
    assert cfg.main_model == "m"
    assert "scheduler_enabled" not in cfg.to_dict()


def test_from_dict_drops_removed_legacy_fields() -> None:
    """D6 收敛后移除的旧字段（api_key/model/memory_enabled/guardian_*…）一律忽略。"""
    cfg = AgentConfig.from_dict({
        "api_key": "k", "model": "m", "memory_enabled": True, "skill_auto_learn": True,
        "guardian_enabled": True, "autonomous_enabled": True, "thinking_enabled": True,
        "reasoning_effort": "high", "scheduled_api_key_id": 3,
    })
    for legacy in (
        "api_key", "model", "memory_enabled", "skill_auto_learn",
        "guardian_enabled", "autonomous_enabled", "thinking_enabled",
        "reasoning_effort", "scheduled_api_key_id", "scheduled_model",
    ):
        assert not hasattr(cfg, legacy), legacy


def test_round_trip_from_to_dict_reproduces_non_default_config() -> None:
    cfg = AgentConfig(
        enabled=True,
        main_api_key_id=11,
        main_model="m",
        model_mapping={"main": "opus", "slots": {"explore": "haiku"}},
        thinking="high",
        subagent_model="sm",
        subagent_model_map={"roles": {"verify": "strong"}, "categories": {"quick": "fast"}},
        max_turns=123,
        max_concurrent_tasks=7,
        browser_enabled=True,
        subagent_enabled=False,
        cdp_bridge_mode="http",
        cdp_bridge_token="token",
        workspace_root="custom/workspace",
        allowed_roots=["custom/root"],
        denied_patterns=[r"secret\.txt$"],
        metadata={"auto_compact": False},
    )

    reloaded = AgentConfig.from_dict(cfg.to_dict())

    assert reloaded == cfg


def test_subagent_model_map_defaults_to_empty_dict() -> None:
    """新字段默认空 dict；to_dict 必须带上它（否则 round-trip 丢字段）。"""
    cfg = AgentConfig()
    assert cfg.subagent_model_map == {}
    assert cfg.to_dict()["subagent_model_map"] == {}


def test_allowed_roots_and_denied_patterns_are_non_empty_independent_lists() -> None:
    first = AgentConfig()
    second = AgentConfig()

    assert first.allowed_roots
    assert first.denied_patterns
    assert second.allowed_roots
    assert second.denied_patterns
    assert first.allowed_roots is not second.allowed_roots
    assert first.denied_patterns is not second.denied_patterns

    first.allowed_roots.append("mutated")
    first.denied_patterns.append(r"mutated$")

    assert "mutated" not in second.allowed_roots
    assert r"mutated$" not in second.denied_patterns
