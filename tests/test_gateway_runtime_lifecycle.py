"""网关请求面进程的生命周期回归：payload 双写写入器必须被启动并优雅停止。

回归背景：llm-gateway 拆成独立进程后，runtime.startup() 只启动了 request_log_writer，
漏掉 request_payload_writer。payload_writer 未 start 时 _accepting=False，每个
enqueue 都被静默丢弃，于是 request_logs 有元数据、ClickHouse 永远没有请求体/headers，
管理端请求详情的大字段恒为空——即使 CLICKHOUSE_REQUEST_PAYLOAD_ENABLED=true。

本文件只验证 runtime 的编排顺序，重依赖（DB/Redis/渠道）全部注入桩模块，不拉起真实服务。
"""
import asyncio
import sys
import types


async def _record(calls, label):
    calls.append(label)


def _stub_module(name, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


def _install_gateway_stubs(monkeypatch, calls, *, ch_enabled=True):
    """把 startup/shutdown 的重依赖替换成记录调用的桩，只保留被验证的编排逻辑。"""
    from request_payload_writer import payload_writer
    from request_log_writer import request_log_writer

    monkeypatch.setattr(request_log_writer, "start", lambda: calls.append("log_writer.start"))
    monkeypatch.setattr(request_log_writer, "set_on_finalized", lambda cb: calls.append("log_writer.hook"))
    monkeypatch.setattr(
        type(request_log_writer), "stop", lambda self, *a, **k: _record(calls, "log_writer.stop")
    )
    monkeypatch.setattr(payload_writer, "start", lambda: calls.append("payload_writer.start"))
    monkeypatch.setattr(
        type(payload_writer), "stop", lambda self, *a, **k: _record(calls, "payload_writer.stop")
    )

    import clickhouse_config

    class _Settings:
        enabled = ch_enabled
        addr = "clickhouse:8123"
        database = "db"
        username = "u"
        password = "p"
        ttl_days = 30
        max_payload_bytes = 1024

    monkeypatch.setattr(clickhouse_config, "get_settings", lambda: _Settings())

    async def _noop(*args, **kwargs):
        return None

    class _PostgresClient:
        @classmethod
        async def init(cls, *args, **kwargs):
            return None

        @classmethod
        async def get_model_rule_templates(cls, *args, **kwargs):
            return []

        @classmethod
        async def close(cls, *args, **kwargs):
            return None

    class _JdbcClient:
        @classmethod
        async def ping(cls, *args, **kwargs):
            return None

        @classmethod
        async def close(cls, *args, **kwargs):
            return None

    class _LimitManager:
        @classmethod
        async def start_heartbeat(cls, *args, **kwargs):
            return None

    class _ModelClientPool:
        @classmethod
        async def stop(cls, *args, **kwargs):
            return None

    class _ConfigStore:
        @classmethod
        async def init(cls, *args, **kwargs):
            return None

    class _Config:
        @staticmethod
        async def reload_from_db():
            return None

        @staticmethod
        async def refresh_api_keys_cache():
            return None

    monkeypatch.setitem(sys.modules, "db", _stub_module("db", PostgresClient=_PostgresClient))
    monkeypatch.setitem(sys.modules, "rd", _stub_module("rd", JdbcClient=_JdbcClient))
    monkeypatch.setitem(
        sys.modules,
        "limits.manager",
        _stub_module("limits.manager", LimitManager=_LimitManager),
    )
    monkeypatch.setitem(
        sys.modules,
        "runtime_sync",
        _stub_module("runtime_sync", start=_noop, stop=_noop),
    )
    monkeypatch.setitem(
        sys.modules,
        "config",
        _stub_module("config", CONFIG_STORE=_ConfigStore(), Config=_Config),
    )
    monkeypatch.setitem(
        sys.modules,
        "model_catalog",
        _stub_module("model_catalog", reload_from_db=_noop),
    )
    monkeypatch.setitem(
        sys.modules,
        "model_metadata",
        _stub_module("model_metadata", init_cache=_noop),
    )
    monkeypatch.setitem(
        sys.modules,
        "runtime_handlers",
        _stub_module(
            "runtime_handlers",
            register_all=lambda: None,
            register_for_role=lambda role: {"entities": 0, "handlers": 0, "reconcilers": 0},
            ROLE_GATEWAY="gateway",
        ),
    )
    class _RateLimiter:
        @staticmethod
        async def record_usage(*args, **kwargs):
            return None

    monkeypatch.setitem(
        sys.modules,
        "rate_limiter",
        _stub_module(
            "rate_limiter",
            ModelClientPool=_ModelClientPool,
            RateLimiter=_RateLimiter,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "llm.gateway.providers_boot",
        _stub_module("llm.gateway.providers_boot", bootstrap_providers=_noop),
    )
    monkeypatch.setitem(
        sys.modules,
        "llm.gateway.recent_log",
        _stub_module("llm.gateway.recent_log", update_token_stats=lambda *a, **k: None),
    )
    monkeypatch.setitem(
        sys.modules,
        "channel",
        _stub_module("channel", set_model_rule_template_cache=lambda *a, **k: None),
    )
    monkeypatch.setitem(
        sys.modules,
        "usage_utils",
        _stub_module("usage_utils", load_hf_tokenizers_from_pg=_noop),
    )


def test_gateway_startup_starts_payload_writer(monkeypatch):
    """开关开启时，请求面进程必须启动 ClickHouse payload 写入器。"""
    from llm.gateway import runtime

    calls = []
    _install_gateway_stubs(monkeypatch, calls, ch_enabled=True)

    asyncio.run(runtime.startup())

    assert "payload_writer.start" in calls
    # 顺序：请求日志队列先就绪，payload 双写随后。
    assert calls.index("log_writer.start") < calls.index("payload_writer.start")


def test_gateway_startup_skips_payload_writer_when_disabled(monkeypatch):
    """开关关闭时不启动写入器，不为未启用的数据源占资源。"""
    from llm.gateway import runtime

    calls = []
    _install_gateway_stubs(monkeypatch, calls, ch_enabled=False)

    asyncio.run(runtime.startup())

    assert "payload_writer.start" not in calls
    assert "log_writer.start" in calls


def test_gateway_shutdown_stops_payload_writer_after_log_writer(monkeypatch):
    """停机必须先停请求日志队列、再停 payload 写入器，否则尾部事件随队列一起丢。"""
    from llm.gateway import runtime

    calls = []
    _install_gateway_stubs(monkeypatch, calls, ch_enabled=True)

    asyncio.run(runtime.shutdown())

    assert "payload_writer.stop" in calls
    assert calls.index("log_writer.stop") < calls.index("payload_writer.stop")
