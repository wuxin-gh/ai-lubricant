"""管理端账号测试（POST /providers/{name}/accounts/test）的失败收口语义。

2026-12-17 用户实测：DevEco 账号测试撞 ``errorCode 4016 invalid accessToken``，
管理端只显示「✗[openai] 测试失败（未返回具体原因）」，账号状态纹丝不动。
两条收口约定（本文件锁住）：

1. **原因可读**：`_format_admin_error` 必须能从上游业务信封（``errorCode``/``errorMsg``，
   没有 ``message``/``detail`` 键）与「detail 是 JSON 原文的 HTTPException」里抽出原因；
   空错误体也要给出可读文案，绝不返回空串（前端只能显示「未返回具体原因」）。
2. **语义确凿异常要落账号态**：spec 抛的 ``CredentialInvalid`` / ``QuotaExhausted``
   在手动测试里命中时，账号必须当场进对应条件态（凭证失效 / 额度耗尽）——
   不落的话死号继续留在候选里被反复选中撞上游。
   网络/5xx 等**非语义**异常仍只返回错误、不改账号状态。
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

import admin
from providers.base import CredentialInvalid, QuotaExhausted

_ENVELOPE = json.dumps({"errorCode": 4016, "errorMsg": "invalid accessToken.",
                        "session": {}, "id": "0f0558d9634543619e2563eb390af5c7"})


def _fake_client(username="u1", auth_ok=None):
    """最小 AccountClient：只暴露 _run_provider_test 用到的字段。"""
    if auth_ok is None:
        auth_ok = True
    client = SimpleNamespace()
    client.username = username
    client.auth_ok = auth_ok
    client.auth_checked_at = 0
    client.auth_error = ""
    client.provider = SimpleNamespace(is_init=lambda: True)
    return client


def _fake_pool(client):
    pool = MagicMock()
    pool.clients = [client]
    pool.apply_channel_error = MagicMock(return_value="freeze")
    pool.clear_runtime_freeze_on_success = MagicMock(return_value=False)
    return pool


def _run(name, pool, data):
    return asyncio.run(admin._run_provider_test(name, pool, data))


# ==================== 原因可读性 ====================


def test_format_admin_error_reads_business_envelope():
    envelope = {"errorCode": 4016, "errorMsg": "invalid accessToken.", "session": {}, "id": "x"}
    assert admin._format_admin_error(envelope) == "invalid accessToken."
    assert admin._format_admin_error(json.dumps(envelope)) == "invalid accessToken."


def test_format_admin_error_never_empty():
    assert admin._format_admin_error({}) == "上游返回了错误但未提供原因"
    assert admin._format_admin_error("") == "上游返回了错误但未提供原因"


def test_format_admin_error_keeps_legacy_error_message_shape():
    assert admin._format_admin_error({"error": {"message": "boom"}}) == "boom"
    assert admin._format_admin_error({"message": "boom"}) == "boom"
    assert admin._format_admin_error({"msg": "boom"}) == "boom"


# ==================== 手动测试的失败收口 ====================


@pytest.mark.parametrize("exc,kind", [
    (CredentialInvalid("DevEco 长期票已失效，请重新授权", status_code=401), "credential_invalid"),
    (QuotaExhausted("额度已用尽", status_code=403), "quota_exhausted"),
])
def test_manual_test_semantic_error_settles_account_state(exc, kind):
    """手动测试撞语义确凿异常 → 账号当场落条件态（不靠真实请求的失败收口）。"""
    name = "demo"
    client = _fake_client("u1")
    pool = _fake_pool(client)

    async def _boom(*_args, **_kwargs):
        raise exc

    with patch.object(admin, "_provider_models", return_value=["m1"]), \
         patch.object(admin, "_read_provider_config", return_value={"protocol": "openai"}), \
         patch("main.dispatch_entry", side_effect=_boom):
        result = _run(name, pool, {"model": "m1", "test_type": "chat"})

    item = result["results"][0]
    assert item["ok"] is False
    assert item["account_state"] == kind
    pool.apply_channel_error.assert_called_once_with("u1", exc, model_id="m1")
    # 回传的错误原因仍然可读
    assert item["error"]


def test_manual_test_non_semantic_error_does_not_settle_account_state():
    """非语义异常（网络/5xx）只返回错误，不改账号状态。"""
    name = "demo"
    client = _fake_client("u1")
    pool = _fake_pool(client)

    async def _boom(*_args, **_kwargs):
        raise HTTPException(status_code=502, detail="upstream down")

    with patch.object(admin, "_provider_models", return_value=["m1"]), \
         patch.object(admin, "_read_provider_config", return_value={"protocol": "openai"}), \
         patch("main.dispatch_entry", side_effect=_boom):
        result = _run(name, pool, {"model": "m1", "test_type": "chat"})

    item = result["results"][0]
    assert item["ok"] is False
    assert item["error"] == "upstream down"
    assert item.get("status_code") == 502
    assert "account_state" not in item
    pool.apply_channel_error.assert_not_called()


def test_manual_test_settlement_failure_does_not_break_result():
    """收口本身抛异常时只记日志，测试结果照常返回。"""
    name = "demo"
    client = _fake_client("u1")
    pool = _fake_pool(client)
    pool.apply_channel_error = MagicMock(side_effect=RuntimeError("redis down"))

    exc = CredentialInvalid("DevEco 长期票已失效，请重新授权", status_code=401)

    async def _boom(*_args, **_kwargs):
        raise exc

    with patch.object(admin, "_provider_models", return_value=["m1"]), \
         patch.object(admin, "_read_provider_config", return_value={"protocol": "openai"}), \
         patch("main.dispatch_entry", side_effect=_boom):
        result = _run(name, pool, {"model": "m1", "test_type": "chat"})

    item = result["results"][0]
    assert item["ok"] is False
    assert item["account_state"] == "credential_invalid"
    assert item["error"]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
