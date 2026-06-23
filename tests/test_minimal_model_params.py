"""
测试 minimal_model_params 配置项功能
当渠道配置 minimal_model_params=true 时，移除非必要请求参数
"""
import asyncio
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

import config
import main
from main import _chat_with_retry
from rate_limiter import ModelClientPool


# ==================== Config 层测试 ====================

@pytest.mark.asyncio
async def test_get_provider_minimal_model_params_returns_true_when_enabled():
    """当 provider 配置 minimal_model_params: True 时，返回 True"""
    with patch.object(config.Config, 'get_providers', new_callable=AsyncMock) as mock_get_providers:
        mock_get_providers.return_value = {
            "custom_provider": {
                "minimal_model_params": True
            }
        }
        
        result = await config.Config.get_provider_minimal_model_params("custom_provider")
        
        assert result is True


@pytest.mark.asyncio
async def test_get_provider_minimal_model_params_returns_false_when_not_set():
    """当 provider 配置不包含 minimal_model_params 时，返回 False"""
    with patch.object(config.Config, 'get_providers', new_callable=AsyncMock) as mock_get_providers:
        mock_get_providers.return_value = {
            "custom_provider": {
                "base_url": "https://example.com"
            }
        }
        
        result = await config.Config.get_provider_minimal_model_params("custom_provider")
        
        assert result is False


@pytest.mark.asyncio
async def test_get_provider_minimal_model_params_returns_false_when_false():
    """当 provider 配置 minimal_model_params: False 时，返回 False"""
    with patch.object(config.Config, 'get_providers', new_callable=AsyncMock) as mock_get_providers:
        mock_get_providers.return_value = {
            "custom_provider": {
                "minimal_model_params": False
            }
        }
        
        result = await config.Config.get_provider_minimal_model_params("custom_provider")
        
        assert result is False


@pytest.mark.asyncio
async def test_get_provider_minimal_model_params_returns_false_for_missing_provider():
    """当 provider 不存在时，返回 False"""
    with patch.object(config.Config, 'get_providers', new_callable=AsyncMock) as mock_get_providers:
        mock_get_providers.return_value = {
            "other_provider": {}
        }
        
        result = await config.Config.get_provider_minimal_model_params("nonexistent")
        
        assert result is False


@pytest.mark.asyncio
async def test_get_provider_minimal_model_params_returns_false_for_non_bool_truthy():
    """当配置值为非布尔真值（如字符串 "yes"）时，返回 False，只接受 True"""
    with patch.object(config.Config, 'get_providers', new_callable=AsyncMock) as mock_get_providers:
        mock_get_providers.return_value = {
            "custom_provider": {
                "minimal_model_params": "yes"
            }
        }
        
        result = await config.Config.get_provider_minimal_model_params("custom_provider")
        
        assert result is False


def _completed_log_future(*args, **kwargs):
    fut = asyncio.Future()
    fut.set_result("log_id_123")
    return fut


def test_minimal_model_params_strip_fields_constant():
    """验证 MINIMAL_MODEL_PARAMS_STRIP_FIELDS 常量包含 5 个预期字段"""
    expected_fields = {"tool_choice", "auto_search", "auto_thinking", "stream_options", "metadata"}
    
    assert hasattr(config, 'MINIMAL_MODEL_PARAMS_STRIP_FIELDS')
    assert isinstance(config.MINIMAL_MODEL_PARAMS_STRIP_FIELDS, frozenset)
    assert config.MINIMAL_MODEL_PARAMS_STRIP_FIELDS == expected_fields


# ==================== _chat_with_retry 集成测试 ====================

class _CapturingClient:
    """捕获调用参数的模拟 client"""
    def __init__(self):
        self.captured_kwargs = None
        self.username = "test_user"
    
    def chat(self, model, messages, stream, **kwargs):
        self.captured_kwargs = kwargs
        async def gen():
            yield {"id": "test", "choices": [{"delta": {"content": "ok"}, "finish_reason": None}]}
        return gen()


@pytest.mark.asyncio
async def test_chat_with_retry_strips_non_essential_when_minimal_enabled():
    """当 minimal_model_params=True 时，移除 tool_choice 和 stream_options，保留 temperature"""
    capturing_client = _CapturingClient()
    mock_account_client = MagicMock()
    mock_account_client.release = AsyncMock()
    mock_account_client.last_route_info = {}
    
    with patch.object(config.Config, 'resolve_model_route', new_callable=AsyncMock) as mock_route, \
         patch.object(ModelClientPool, 'acquire_client_with_provider', new_callable=AsyncMock) as mock_acquire, \
         patch.object(config.Config, 'get_provider_minimal_model_params', new_callable=AsyncMock) as mock_minimal, \
         patch.object(config.Config, 'stream_incomplete_error_enabled', return_value=False), \
         patch.object(ModelClientPool, 'resolve_upstream_id', return_value="upstream-model"), \
         patch.object(ModelClientPool, 'get_model_providers', return_value=["test_provider"]), \
         patch.object(config.Config, 'get_provider_retry_count', return_value=0), \
         patch('main._validate_upstream_usage_payload', new_callable=AsyncMock), \
         patch('main._extract_response_model', return_value="model"), \
         patch('main._stream_chunk_with_public_model') as mock_stream_chunk, \
         patch('main._schedule_log_request', side_effect=_completed_log_future), \
         patch('main._finalize_channel_attempt_log', new_callable=AsyncMock), \
         patch.object(ModelClientPool, 'get_provider_pool', return_value=None):
        
        mock_route.return_value = {"provider": "test_provider", "entries": [{"provider": "test_provider"}]}
        mock_acquire.return_value = (capturing_client, "test_provider", mock_account_client)
        mock_minimal.return_value = True
        
        # mock _stream_chunk_with_public_model 返回原始 chunk
        mock_stream_chunk.side_effect = lambda chunk, *args, **kwargs: chunk
        
        messages = [{"role": "user", "content": "test"}]
        
        result = []
        async for chunk in _chat_with_retry(
            "test-model",
            messages,
            stream=True,
            temperature=0.7,
            tool_choice="auto",
            stream_options={"include_usage": True},
            auto_search=True,
            auto_thinking=True,
            metadata={"user_id": "u-1"},
            request_id="req123"
        ):
            result.append(chunk)

        # 验证非必要字段被移除
        assert capturing_client.captured_kwargs is not None
        assert "tool_choice" not in capturing_client.captured_kwargs
        assert "stream_options" not in capturing_client.captured_kwargs
        assert "auto_search" not in capturing_client.captured_kwargs
        assert "auto_thinking" not in capturing_client.captured_kwargs
        assert "metadata" not in capturing_client.captured_kwargs

        # 验证必要字段保留
        assert capturing_client.captured_kwargs.get("temperature") == 0.7


@pytest.mark.asyncio
async def test_chat_with_retry_strips_raw_bodies_when_minimal_enabled():
    """当 minimal_model_params=True 时，移除 _raw_responses_body 和 _raw_anthropic_body 中的字段"""
    capturing_client = _CapturingClient()
    mock_account_client = MagicMock()
    mock_account_client.release = AsyncMock()
    mock_account_client.last_route_info = {}
    
    with patch.object(config.Config, 'resolve_model_route', new_callable=AsyncMock) as mock_route, \
         patch.object(ModelClientPool, 'acquire_client_with_provider', new_callable=AsyncMock) as mock_acquire, \
         patch.object(config.Config, 'get_provider_minimal_model_params', new_callable=AsyncMock) as mock_minimal, \
         patch.object(config.Config, 'stream_incomplete_error_enabled', return_value=False), \
         patch.object(ModelClientPool, 'resolve_upstream_id', return_value="upstream-model"), \
         patch.object(ModelClientPool, 'get_model_providers', return_value=["test_provider"]), \
         patch.object(config.Config, 'get_provider_retry_count', return_value=0), \
         patch('main._validate_upstream_usage_payload', new_callable=AsyncMock), \
         patch('main._extract_response_model', return_value="model"), \
         patch('main._stream_chunk_with_public_model') as mock_stream_chunk, \
         patch('main._schedule_log_request', side_effect=_completed_log_future), \
         patch('main._finalize_channel_attempt_log', new_callable=AsyncMock), \
         patch.object(ModelClientPool, 'get_provider_pool', return_value=None):
        
        mock_route.return_value = {"provider": "test_provider", "entries": [{"provider": "test_provider"}]}
        mock_acquire.return_value = (capturing_client, "test_provider", mock_account_client)
        mock_minimal.return_value = True
        
        mock_stream_chunk.side_effect = lambda chunk, *args, **kwargs: chunk
        
        messages = [{"role": "user", "content": "test"}]
        
        result = []
        async for chunk in _chat_with_retry(
            "test-model",
            messages,
            stream=True,
            _raw_responses_body={"model": "m", "tool_choice": "auto", "stream_options": {"include_usage": True}},
            _raw_anthropic_body={"model": "m", "auto_thinking": True, "auto_search": True},
            request_id="req123"
        ):
            result.append(chunk)
        
        # 验证 _raw_responses_body 中的非必要字段被移除
        raw_responses = capturing_client.captured_kwargs.get("_raw_responses_body")
        assert raw_responses is not None
        assert "tool_choice" not in raw_responses
        assert "stream_options" not in raw_responses
        assert raw_responses.get("model") == "m"
        
        # 验证 _raw_anthropic_body 中的非必要字段被移除
        raw_anthropic = capturing_client.captured_kwargs.get("_raw_anthropic_body")
        assert raw_anthropic is not None
        assert "auto_thinking" not in raw_anthropic
        assert "auto_search" not in raw_anthropic
        assert raw_anthropic.get("model") == "m"


@pytest.mark.asyncio
async def test_chat_with_retry_preserves_all_when_minimal_disabled():
    """当 minimal_model_params=False 或未配置时，所有参数保留"""
    capturing_client = _CapturingClient()
    mock_account_client = MagicMock()
    mock_account_client.release = AsyncMock()
    mock_account_client.last_route_info = {}
    
    with patch.object(config.Config, 'resolve_model_route', new_callable=AsyncMock) as mock_route, \
         patch.object(ModelClientPool, 'acquire_client_with_provider', new_callable=AsyncMock) as mock_acquire, \
         patch.object(config.Config, 'get_provider_minimal_model_params', new_callable=AsyncMock) as mock_minimal, \
         patch.object(config.Config, 'stream_incomplete_error_enabled', return_value=False), \
         patch.object(ModelClientPool, 'resolve_upstream_id', return_value="upstream-model"), \
         patch.object(ModelClientPool, 'get_model_providers', return_value=["test_provider"]), \
         patch.object(config.Config, 'get_provider_retry_count', return_value=0), \
         patch('main._validate_upstream_usage_payload', new_callable=AsyncMock), \
         patch('main._extract_response_model', return_value="model"), \
         patch('main._stream_chunk_with_public_model') as mock_stream_chunk, \
         patch('main._schedule_log_request', side_effect=_completed_log_future), \
         patch('main._finalize_channel_attempt_log', new_callable=AsyncMock), \
         patch.object(ModelClientPool, 'get_provider_pool', return_value=None):
        
        mock_route.return_value = {"provider": "test_provider", "entries": [{"provider": "test_provider"}]}
        mock_acquire.return_value = (capturing_client, "test_provider", mock_account_client)
        mock_minimal.return_value = False
        
        mock_stream_chunk.side_effect = lambda chunk, *args, **kwargs: chunk
        
        messages = [{"role": "user", "content": "test"}]
        
        result = []
        async for chunk in _chat_with_retry(
            "test-model",
            messages,
            stream=True,
            temperature=0.7,
            tool_choice="auto",
            stream_options={"include_usage": True},
            auto_search=True,
            auto_thinking=True,
            metadata={"user_id": "u-1"},
            request_id="req123"
        ):
            result.append(chunk)

        # 验证所有字段都保留
        assert capturing_client.captured_kwargs is not None
        assert capturing_client.captured_kwargs.get("tool_choice") == "auto"
        assert capturing_client.captured_kwargs.get("stream_options") == {"include_usage": True}
        assert capturing_client.captured_kwargs.get("auto_search") is True
        assert capturing_client.captured_kwargs.get("auto_thinking") is True
        assert capturing_client.captured_kwargs.get("temperature") == 0.7
        assert capturing_client.captured_kwargs.get("metadata") == {"user_id": "u-1"}


# ==================== Admin 层测试 ====================

def test_admin_whitelist_includes_minimal_model_params():
    """验证 update_custom_provider_config 白名单包含 minimal_model_params"""
    import admin
    import inspect
    
    # 读取 update_custom_provider_config 函数源码
    source = inspect.getsource(admin.update_custom_provider_config)
    
    # 验证白名单元组中包含 minimal_model_params
    assert '"minimal_model_params"' in source or "'minimal_model_params'" in source


def test_admin_hot_attrs_maps_minimal_model_params():
    """验证 _PROVIDER_HOT_ATTRS 包含 minimal_model_params 映射"""
    import admin
    
    assert hasattr(admin, '_PROVIDER_HOT_ATTRS')
    assert isinstance(admin._PROVIDER_HOT_ATTRS, dict)
    assert "minimal_model_params" in admin._PROVIDER_HOT_ATTRS
    assert admin._PROVIDER_HOT_ATTRS["minimal_model_params"] == "minimal_model_params"
