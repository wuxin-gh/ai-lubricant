"""CodeBuddy 403 code=11140「request illegal」= 风控封禁 → TemporaryFreeze，不是凭证失效。

上游语义（magpie #1849 · packages/workbuddy RESTRICTED_*）：
  HTTP 403 {"code":11140,"msg":"request illegal","requestId":"…",
            "displayMsg":"Your account has been restricted due to unusual activity"}
重新授权 / 重登 / 换模型都无效，只能去 WorkBuddy 提交反馈申诉；magpie 让账号「歇」小时级，
且**不清登录态**。

历史问题（2026-12-08）：spec 的错误分诊只按状态码分流，403 一律 → CredentialInvalid，而它是
**无到期条件态**（只由重新授权/探测成功清）——被风控的号于是永久显示「凭证失效」，用户
怎么重新授权都没用（「这个号为什么一直不能用」）。

锁四件事：
1. 11140（业务码或那段文案，简繁中文都认）→ TemporaryFreeze：账号级、有到期
   （RESTRICTED_FOR=6h），状态码保持上游 403；
2. **绝不**再判 CredentialInvalid（否则账号卡死在「凭证失效」）；
3. detail 带「重新授权无效、去 WorkBuddy 提交反馈申诉」的说明（管理端原因列/通知读它）；
4. 邻接不回归：401、不带封禁标记的 403 仍 → CredentialInvalid；111400 是别的错；
   400 code=11-128（缺会话头三件套）→ None（请求形态问题，不落账号状态）。

原始 spec 类走独立 exec（鸭子类型，不依赖 PG/Redis）；specs/ 在 .gitignore 内、
由使用者自持，文件不存在时整模块跳过。
"""
from __future__ import annotations

import json
import types
from pathlib import Path

import pytest
from fastapi import HTTPException

from providers.base import CredentialInvalid, QuotaExhausted, TemporaryFreeze

_SPEC_PATH = (Path(__file__).resolve().parent.parent
              / "specs" / "channels" / "codebuddy_code_channel.py")
if not _SPEC_PATH.exists():
    pytest.skip(f"{_SPEC_PATH.name} 不存在（使用者自持）", allow_module_level=True)


@pytest.fixture(scope="module")
def mod():
    module = types.ModuleType("codebuddy_restricted_freeze_module")
    module.__file__ = str(_SPEC_PATH)
    exec(compile(_SPEC_PATH.read_text(encoding="utf-8"), "<codebuddy-restricted>", "exec"),
         module.__dict__)
    return module


def _exc(status: int, detail):
    return HTTPException(status, detail)


# 上游现网样本（magpie #1849 转述的 body；msg 是 "request illegal"）。
_RESTRICTED_BODY = {'code': 11140, 'msg': 'request illegal',
                   'requestId': '4c301364-a118-4f28-86b0-9823ecb72256',
                   'displayMsg': 'Your account has been restricted due to unusual activity'}


def test_restricted_said_reads_code_and_text(mod):
    """业务码（顶层/error 层/data 层）与中英文案都认；相近码不认。"""
    assert mod._restricted_said(json.dumps(_RESTRICTED_BODY, ensure_ascii=False)) is True
    assert mod._restricted_said({"error": {"code": "11140", "message": "request illegal"}}) is True
    # 码藏在 data 层（_envelope_code 看不到）→ 靠 JSON 文本里的 "code":11140 认出来。
    assert mod._restricted_said({"data": {"code": 11140}}) is True
    # 只有文案、没有码（上游改码/换信封）也要认。
    assert mod._restricted_said("Your account has been restricted due to unusual activity") is True
    assert mod._restricted_said("账号存在异常行为，已被限制") is True
    assert mod._restricted_said("帳號存在異常行為，已被限制") is True
    # 111400 / 11166 / 普通 403 文案都不是封禁。
    assert mod._restricted_said(json.dumps({"code": 111400, "msg": "nope"})) is False
    assert mod._restricted_said(json.dumps({"code": 11166, "msg": "model [x] is offline"})) is False
    assert mod._restricted_said("request illegal") is False
    assert mod._restricted_said("") is False
    assert mod._restricted_said(None) is False


def test_11140_becomes_temporary_freeze_not_credential_invalid(mod):
    """403 code=11140 → TemporaryFreeze（账号级、6h、状态码 403），绝不是 CredentialInvalid。"""
    err = mod.CodeBuddyIntlChannel._classify_chat_error(
        _exc(403, json.dumps(_RESTRICTED_BODY, ensure_ascii=False)), model_id="glm-5.3", site="intl")
    assert isinstance(err, TemporaryFreeze)
    assert not isinstance(err, CredentialInvalid)          # 关键：不进无到期条件态
    assert err.status_code == 403                          # 状态码保持上游原值
    assert err.freeze == {"seconds": mod.RESTRICTED_FOR}   # 账号级、有到期
    assert mod.RESTRICTED_FOR == 6 * 3600
    # detail 必须说清「重新授权无效、只能申诉」（管理端冻结原因/通知读这段）。
    text = str(err.detail)
    assert "11140" in text and "申诉" in text and "重新授权" in text


def test_restricted_text_without_code_also_freezes(mod):
    """上游只回文案（没有 11140 码）时同样按封禁处理。"""
    err = mod.CodeBuddyIntlChannel._classify_chat_error(
        _exc(403, "Your account has been restricted due to unusual activity"),
        model_id="m", site="intl")
    assert isinstance(err, TemporaryFreeze) and not isinstance(err, CredentialInvalid)


def test_neighbouring_classification_unchanged(mod):
    """邻接不回归：401 / 无封禁标记的 403 仍判凭证失效；11-128 与 111400 不动。"""
    classify = mod.CodeBuddyIntlChannel._classify_chat_error
    # 401：token 真被拒 → 仍是凭证失效（等重新授权）。
    assert isinstance(classify(_exc(401, "unauthorized"), model_id="m", site="intl"),
                      CredentialInvalid)
    # 403 但没有任何封禁标记（例如 WAF/网关拦）→ 行为不变，仍交凭证失效。
    assert isinstance(classify(_exc(403, "forbidden"), model_id="m", site="intl"),
                      CredentialInvalid)
    # 111400 是另一个错（码按整码比），不当封禁。
    assert isinstance(classify(_exc(403, json.dumps({"code": 111400, "msg": "x"})),
                               model_id="m", site="intl"), CredentialInvalid)
    # 400 code=11-128「缺会话头」是请求形态问题 → 不落账号状态。
    assert classify(_exc(400, json.dumps({"code": "11-128", "msg": "request illegal"})),
                    model_id="m", site="intl") is None
    # 429 积分耗尽照旧。
    assert isinstance(classify(_exc(429, json.dumps({"code": 14018, "msg": "Credits exhausted"})),
                               model_id="m", site="intl"), QuotaExhausted)


def test_restricted_freeze_is_account_level_and_expires(mod):
    """账号级冻结（不带 model_id）且 6 小时后自动放出来——不是永久条件态。"""
    err = mod.CodeBuddyIntlChannel._classify_chat_error(
        _exc(403, json.dumps(_RESTRICTED_BODY)), model_id="glm-5.3", site="intl")
    assert "model_id" not in err.freeze
    assert err.freeze["seconds"] == mod.RESTRICTED_FOR

# ==================== 落到账号状态（框架收口，端到端） ====================

def _client(username: str = "cb-acct") -> "object":
    from rate_limiter import AccountClient
    from types import SimpleNamespace
    provider = SimpleNamespace(PROVIDER_NAME="codebuddy-test", username=username, quotas=None)
    provider.is_init = lambda: True
    return AccountClient(provider, rpm_limit=0)


def _pool_with(clients):
    from rate_limiter import ProviderPool
    pool = ProviderPool.__new__(ProviderPool)
    pool.provider_name = "codebuddy-test"
    pool.clients = list(clients)
    pool.channel = None
    return pool


def test_11140_lands_as_temporary_freeze_not_credential_state(mod):
    """端到端：403/11140 经框架收口后账号是「临时冻结」，不是「凭证失效」。"""
    from rate_limiter import ROUTABLE_STATES, AccountState
    c = _client()
    c.auth_ok = True
    pool = _pool_with([c])
    err = mod.CodeBuddyIntlChannel._classify_chat_error(
        _exc(403, json.dumps(_RESTRICTED_BODY, ensure_ascii=False)), model_id="glm-5.3", site="intl")
    assert pool.apply_channel_error(c.username, err, model_id="glm-5.3") == "freeze"
    # 有到期的时间冻结，而不是无到期条件态——这是「重新授权也救不回来」的根因修复。
    assert c.condition_kind == ""
    assert c.freeze_category == "temporary"
    assert c.state() is AccountState.FROZEN
    assert c.state() is not AccountState.CREDENTIAL_INVALID
    assert 6 * 3600 - 10 <= c.cooldown_remaining() <= 6 * 3600
    assert c.state() not in ROUTABLE_STATES


def test_11140_freeze_heals_itself_on_next_success(mod):
    """到点/成功即恢复：不像凭证失效那样要人工重新授权才能清。"""
    from rate_limiter import AccountState
    c = _client()
    c.auth_ok = True
    pool = _pool_with([c])
    err = mod.CodeBuddyIntlChannel._classify_chat_error(
        _exc(403, json.dumps(_RESTRICTED_BODY)), model_id="m", site="intl")
    pool.apply_channel_error(c.username, err, model_id="m")
    assert c.state() is AccountState.FROZEN
    # 成功路径（请求成功/签到 ok/探测成功）直接清掉，账号回到可选。
    assert pool.clear_runtime_freeze_on_success(c.username) is True
    assert c.state() is AccountState.AVAILABLE


def test_freeze_reason_survives_framework_truncation(mod):
    """框架只留 200 字摘要：申诉说明必须在截断后仍在（否则账号卡片又是一句「凭证失效」）。"""
    from rate_limiter import summarize_freeze_reason
    err = mod.CodeBuddyIntlChannel._classify_chat_error(
        _exc(403, json.dumps(_RESTRICTED_BODY, ensure_ascii=False)), model_id="m", site="intl")
    summary = summarize_freeze_reason(str(err.detail))
    assert len(summary) <= 201
    assert "申诉" in summary and "重新授权" in summary
