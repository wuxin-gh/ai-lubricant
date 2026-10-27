"""账号测试 embedding 类型（向量）单测。

覆盖：
1. config.get_test_types() 含 embedding 项且字段补全。
2. _clean_test_types 接受 operation="embedding"（此前应 400，现在过）。
3. _build_test_dispatch_input 构造 embedding 的 dispatch 入参：operation="embedding", body={"model":..., "input":[...]}.
4. _run_provider_test 的 embedding 分支：monkeypatch main.dispatch_entry 返回 OpenAI 风格 embedding 响应，断言 result/preview 形状（dim+usage，不泄漏整个向量数组）。
5. 结果 preview 只包含维度 + usage tokens，不把 2048 个浮点数塞进 preview。
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import MagicMock, patch

import pytest

import admin
import config


# ==================== Fixture: 配置回退到 DEFAULT_TEST_TYPES ====================

@pytest.fixture(autouse=True)
def _stub_get_test_types(monkeypatch):
    """get_test_types 回退到 DEFAULT_TEST_TYPES（不含 PG，避免脏读实际配置）。"""
    monkeypatch.setattr(config.Config, "get_test_types", classmethod(lambda cls: [dict(t) for t in config.DEFAULT_TEST_TYPES]))


# ==================== 辅助函数 ====================

def _mock_pool_with_client(username="u1", auth_ok=True):
    """构建最小 AccountClient 替身池。"""
    from rate_limiter import AccountState

    class FakeClient:
        def __init__(self, username, auth_ok):
            self.username = username
            self.provider = type("FakeProvider", (), {"is_init": lambda force: True})()
            self.auth_ok = auth_ok
            self.auth_checked_at = None
            self.auth_error = ""

        def state(self):
            return AccountState("available")

    pool = MagicMock()
    pool.clients = [FakeClient(username, auth_ok)]
    pool.clear_runtime_freeze_on_success = MagicMock()
    return pool


def _openai_style_embedding_response():
    """OpenAI /v1/embeddings 标准响应形状。"""
    # 假设 dim=1536（常见模型），prompt_tokens=8
    vec = [0.0] * 1536
    return {
        "object": "list",
        "data": [{"index": 0, "object": "embedding", "embedding": vec}],
        "model": "m1",
        "usage": {"prompt_tokens": 8, "total_tokens": 8},
    }


async def _fake_dispatch_entry(*_args, **kwargs):
    """模拟 dispatch_entry 返回 embedding 结果。"""
    assert kwargs.get("operation") in ("embedding", "embeddings"), f"expected operation='embedding', got {kwargs.get('operation')}"
    assert "model" in kwargs.get("body", {}), "body must have model"
    assert "input" in kwargs.get("body", {}), "body must have input"
    return {
        "kind": "embedding",
        "result": _openai_style_embedding_response(),
        "model": kwargs["body"]["model"],
        "start_time": 0.0,
    }


# ==================== 测试用例 ====================

def test_config_get_test_types_contains_embedding():
    """config.get_test_types() 含 embedding 项且字段补全。"""
    types = config.Config.get_test_types()
    keys = [t.get("key") for t in types]
    assert "embedding" in keys, f"get_test_types() should contain 'embedding', got keys={keys}"
    embedding_item = next((t for t in types if t.get("key") == "embedding"), None)
    assert embedding_item is not None
    assert embedding_item["label"] == "向量"
    assert embedding_item["operation"] == "embedding"
    assert isinstance(embedding_item["messages"], list) and len(embedding_item["messages"]) == 0
    assert "input" in embedding_item["body"]
    assert embedding_item["body"]["input"] == ["Hello, this is an embedding test."]


def test_clean_test_types_accepts_embedding_operation():
    """_clean_test_types 接受 operation="embedding"（此前应 400，现在过）。"""
    raw = [
        {"key": "custom_emb", "label": "自定义向量", "operation": "embedding", "messages": [], "body": {"input": ["test"]}},
    ]
    cleaned = admin._clean_test_types(raw)
    assert len(cleaned) == 1
    assert cleaned[0]["key"] == "custom_emb"
    assert cleaned[0]["operation"] == "embedding"


def test_build_test_dispatch_input_embedding_media_branch():
    """_build_test_dispatch_input 构造 embedding 的 dispatch 入参：operation="embedding", body={"model":..., "input":[...]}."""
    built = admin._build_test_dispatch_input(
        test_type="embedding",
        client_type="none",
        protocol=None,
        channel_protocol="openai",
        model="m1",
        username="u1",
        provider_name="p1",
        data={},
        selected_endpoint_config=None,
        account_client=None,
    )
    assert built["operation"] == "embedding"
    assert built["stream"] is False
    assert built["chat_method"] == "chat"
    assert built["request_protocol"] == "openai"
    assert built["provider_whitelist"] == {"p1"}
    assert built["account_whitelist"] == {"u1"}
    assert built["extra_kwargs"] == {}
    assert built["headers"] == {}
    assert built["body"]["model"] == "m1"
    assert "input" in built["body"]
    assert built["body"]["input"] == ["Hello, this is an embedding test."]


def test_build_test_dispatch_input_embedding_customized():
    """自定义 embedding 模板：用配置 body（渲染变量后）。"""
    # 先设置自定义类型
    with patch.object(admin.config.Config, "get_test_types", classmethod(lambda cls: [
        {"key": "myemb", "label": "我的向量", "operation": "embedding", "messages": [], "body": {"input": ["{{username}}"]} },
    ])):
        built = admin._build_test_dispatch_input(
            test_type="myemb",
            client_type="none",
            protocol=None,
            channel_protocol="openai",
            model="m1",
            username="alice",
            provider_name="p1",
            data={},
            selected_endpoint_config=None,
            account_client=None,
        )
    assert built["operation"] == "embedding"
    assert built["body"]["input"] == ["alice"], "template variable {{username}} should be rendered"


def test_run_provider_test_embedding_result_preview_shape():
    """_run_provider_test 的 embedding 分支：monkeypatch main.dispatch_entry 返回 OpenAI 风格 embedding 响应，断言 result/preview 形状（dim+usage，不泄漏整个向量数组）。"""
    from main import dispatch_entry as real_dispatch_entry

    async def _run(name, pool, data):
        return await admin._run_provider_test(name, pool, data)

    name = "demo"
    pool = _mock_pool_with_client("u1", auth_ok=True)

    # monkeypatch _provider_models, _read_provider_config, main.dispatch_entry
    with patch.object(admin, "_provider_models", return_value=["m1"]), \
         patch.object(admin, "_read_provider_config", return_value={"protocol": "openai"}), \
         patch("main.dispatch_entry", side_effect=_fake_dispatch_entry):
        result = asyncio.run(_run(name, pool, {"model": "m1", "test_type": "embedding"}))

    assert result["ok"] is True
    results = result.get("results", [])
    assert len(results) == 1
    r = results[0]
    assert r["username"] == "u1"
    assert r["ok"] is True
    assert r["test_type"] == "embedding"
    # preview 应为摘要：dim=1536, prompt_tokens=8；绝不应包含整个向量数组
    preview = r["preview"]
    assert isinstance(preview, str)
    assert "dim=1536" in preview
    assert "prompt_tokens=8" in preview
    # 确保没有把 1536 个浮点数组塞进 preview
    assert "[" not in preview or preview.count("[") < 2, f"preview should not leak full embedding array: {preview[:200]}"
    # 验证 usage 字段存在
    usage = r.get("usage", {})
    assert isinstance(usage, dict)
    assert usage.get("prompt_tokens") == 8
    assert usage.get("total_tokens") == 8


def test_run_provider_test_embedding_preview_does_not_leak_full_vector():
    """预览绝不泄漏完整向量数组（即使上游返回非标准体）。"""
    # 模拟一个超大向量（如 8192 维）——若直接截断字符串可能暴露部分向量数据，所以必须显式提取维度。
    def _big_vec_response():
        return {
            "object": "list",
            "data": [{"index": 0, "object": "embedding", "embedding": [float(i) for i in range(8192)]}],
            "model": "m1",
            "usage": {"prompt_tokens": 100, "total_tokens": 100},
        }

    async def _big_dispatch_entry(*_args, **kwargs):
        return {"kind": "embedding", "result": _big_vec_response(), "model": "m1", "start_time": 0.0}

    from main import dispatch_entry as real_dispatch_entry

    async def _run(name, pool, data):
        return await admin._run_provider_test(name, pool, data)

    name = "demo"
    pool = _mock_pool_with_client("u1", auth_ok=True)

    with patch.object(admin, "_provider_models", return_value=["m1"]), \
         patch.object(admin, "_read_provider_config", return_value={"protocol": "openai"}), \
         patch("main.dispatch_entry", side_effect=_big_dispatch_entry):
        result = asyncio.run(_run(name, pool, {"model": "m1", "test_type": "embedding"}))

    r = result["results"][0]
    preview = r["preview"]
    # 必须是摘要形式，不包含任何浮点数值序列
    assert "dim=8192" in preview
    assert "prompt_tokens=100" in preview
    # 不应有类似 "[0.0, 0.0001, ..." 这样的向量片段
    assert preview.count("[") <= 1, f"preview should not leak vector content: {preview[:300]}"


def test_run_provider_test_embedding_fallback_to_media_preview_on_bad_format():
    """当 embedding 响应格式异常时，退化到通用媒体预览。"""
    def _bad_response():
        return {"error": "upstream malformed"}  # 非标准体

    async def _bad_dispatch_entry(*_args, **kwargs):
        return {"kind": "embedding", "result": _bad_response(), "model": "m1", "start_time": 0.0}

    async def _run(name, pool, data):
        return await admin._run_provider_test(name, pool, data)

    name = "demo"
    pool = _mock_pool_with_client("u1", auth_ok=True)

    with patch.object(admin, "_provider_models", return_value=["m1"]), \
         patch.object(admin, "_read_provider_config", return_value={"protocol": "openai"}), \
         patch("main.dispatch_entry", side_effect=_bad_dispatch_entry):
        result = asyncio.run(_run(name, pool, {"model": "m1", "test_type": "embedding"}))

    r = result["results"][0]
    assert r["ok"] is True
    preview = r["preview"]
    # 异常情况下，退化为 JSON 字符串预览
    assert isinstance(preview, str)
    assert '"error"' in preview


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
