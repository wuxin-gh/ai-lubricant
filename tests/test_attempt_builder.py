"""attempt_builder 离线单测：body 隔离 + 模型名解析 + 默认参数注入顺序。"""

import attempt_builder as ab


# ── build_attempt_body：深拷贝隔离 ──────────────────────────────

def test_build_attempt_body_deep_copies_nested():
    original = {
        "model": "m",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"type": "function", "function": {"name": "f"}}],
        "metadata": {"k": "v"},
    }
    a = ab.build_attempt_body(original)
    # 修改 attempt body 的嵌套结构，不能污染原始 body
    a["messages"][0]["content"] = "changed"
    a["tools"][0]["function"]["name"] = "g"
    a["metadata"]["k"] = "x"
    a["new_key"] = 1
    assert original["messages"][0]["content"] == "hi"
    assert original["tools"][0]["function"]["name"] == "f"
    assert original["metadata"]["k"] == "v"
    assert "new_key" not in original


def test_two_attempts_are_independent():
    original = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    a1 = ab.build_attempt_body(original)
    a2 = ab.build_attempt_body(original)
    a1["messages"][0]["content"] = "from-a1"
    assert a2["messages"][0]["content"] == "hi"


# ── resolve_model_identity：四种模型名 ──────────────────────────

def test_identity_direct_model_uses_routed_as_response():
    ident = ab.resolve_model_identity(
        requested_model="gpt",
        route_info={"routed_model": "gpt", "upstream_model_id": "provider-gpt"},
        resolved_upstream_id=None,
        stable_response_model=None,
    )
    assert ident.requested_model == "gpt"
    assert ident.routed_model == "gpt"
    assert ident.upstream_model == "provider-gpt"
    assert ident.response_model == "gpt"


def test_identity_group_uses_stable_response_model():
    ident = ab.resolve_model_identity(
        requested_model="my-group",
        route_info={"routed_model": "claude-main"},
        resolved_upstream_id="up-claude",
        stable_response_model="my-group",
    )
    # 上游用真实 routed/upstream，回客户端用稳定组名
    assert ident.routed_model == "claude-main"
    assert ident.upstream_model == "up-claude"
    assert ident.response_model == "my-group"


def test_identity_upstream_fallback_chain():
    # route_info 无 upstream_model_id 且无 resolved → 回退到 routed
    ident = ab.resolve_model_identity(
        requested_model="m",
        route_info={"routed_model": "r"},
        resolved_upstream_id=None,
        stable_response_model=None,
    )
    assert ident.upstream_model == "r"


def test_identity_missing_routed_falls_back_to_requested():
    ident = ab.resolve_model_identity(
        requested_model="req",
        route_info={},
        resolved_upstream_id=None,
        stable_response_model=None,
    )
    assert ident.routed_model == "req"
    assert ident.upstream_model == "req"
    assert ident.response_model == "req"


# ── apply_model_defaults：只填 None，客户端值优先 ───────────────

def test_apply_defaults_only_fills_missing():
    kwargs = {"temperature": 0.2, "top_p": None}
    ab.apply_model_defaults(kwargs, {"temperature": 0.9, "top_p": 0.8, "max_tokens": 100})
    # 客户端显式 temperature 不被覆盖
    assert kwargs["temperature"] == 0.2
    # None 值被默认填充
    assert kwargs["top_p"] == 0.8
    assert kwargs["max_tokens"] == 100


def test_apply_defaults_skips_none_and_underscore():
    kwargs = {}
    ab.apply_model_defaults(kwargs, {"a": None, "_internal": 5, "b": 1})
    assert "a" not in kwargs
    assert "_internal" not in kwargs
    assert kwargs["b"] == 1


def test_apply_defaults_empty_is_noop():
    kwargs = {"x": 1}
    assert ab.apply_model_defaults(kwargs, None) == {"x": 1}
    assert ab.apply_model_defaults(kwargs, {}) == {"x": 1}


# ── effective_max_tokens ────────────────────────────────────────

def test_max_tokens_route_override_wins():
    assert ab.effective_max_tokens({"max_tokens": 512}, 100, 4096) == 512


def test_max_tokens_client_explicit_returns_zero():
    # 客户端显式带了 → 返回 0（不改写）
    assert ab.effective_max_tokens({}, 100, 4096) == 0


def test_max_tokens_falls_back_to_default():
    assert ab.effective_max_tokens({}, 0, 4096) == 4096
    assert ab.effective_max_tokens({}, None, 4096) == 4096
