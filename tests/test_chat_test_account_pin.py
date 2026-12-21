"""回归：账号测试的 account_whitelist 必须穿透到选路层（2026-11-12 双 pop 事故）。

``_chat_with_retry_for_model`` 曾把 ``account_whitelist`` pop 了两次：第二次 pop 时 key
已被第一次取走，返回值是 None，把白名单整个覆盖掉。结果对话类账号测试 / 定时检测传下的
「锁定账号 a」在下发时变成 None，``_collect_candidates`` 的账号白名单过滤失效，选路按评分
挑到该渠道内任意账号 b（2026-11-12 实测：测 ``user_19273417155_5530``，实际派发
``user_18668178362_5727``，请求日志也记在 b 名下）。

本用例锁定契约：白名单/渠道白名单/is_test 原样到达
``ModelClientPool.acquire_client_with_provider``，不因任何一次 pop 丢值。
"""
import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config
import main
from llm.gateway import endpoints as _gw
from rate_limiter import ModelClientPool, NoAvailableAccountError


def test_chat_test_passes_account_whitelist_to_routing(monkeypatch):
    captured: dict = {}

    async def _no_key_error(api_key, is_test=False):
        return None

    async def _fake_acquire(*args, **kwargs):
        captured.update(kwargs)
        captured["model_id"] = args[1] if args else kwargs.get("model_id")
        raise NoAvailableAccountError("no candidate")

    async def _not_group(cls, model, snapshot=None):
        return False

    monkeypatch.setattr(_gw, "_recheck_api_key_state", _no_key_error)
    monkeypatch.setattr(config.Config, "get_global_retry_count", classmethod(lambda cls: 0))
    monkeypatch.setattr(config.Config, "is_model_group", classmethod(_not_group))
    monkeypatch.setattr(ModelClientPool, "get_model_providers", classmethod(lambda cls, model: []))
    monkeypatch.setattr(
        ModelClientPool, "acquire_client_with_provider", classmethod(_fake_acquire),
    )

    async def _run():
        agen = main._chat_with_retry_for_model(
            "m1",
            [{"role": "user", "content": "hi"}],
            False,
            api_key="admin-test",
            account_whitelist={"acct-a"},
            provider_whitelist={"ch-1"},
            provider_blacklist=set(),
            is_test=True,
        )
        with pytest.raises(NoAvailableAccountError):
            async for _ in agen:
                pass

    asyncio.run(_run())

    assert captured.get("model_id") == "m1"
    # 核心断言：白名单必须还在（双 pop 事故下这里是 None）。
    assert captured.get("account_whitelist") == {"acct-a"}
    assert captured.get("provider_whitelist") == {"ch-1"}
    assert captured.get("provider_blacklist") == set()
    assert captured.get("is_test") is True
