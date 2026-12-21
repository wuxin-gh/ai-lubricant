"""QoderWork spec 本地契约与协议 smoke tests。

specs/ 是可复制的本地源料目录，在干净部署中可能不存在；这种情况下跳过，
避免源料未粘贴时影响其它项目测试。
"""

import asyncio
import base64
import importlib.util
import inspect
import json
import os
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest


SPEC_PATH = Path(__file__).resolve().parents[1] / "specs" / "channels" / "qoderwork.py"
if not SPEC_PATH.exists():
    pytest.skip("local QoderWork spec source is not present", allow_module_level=True)

_spec = importlib.util.spec_from_file_location("qoderwork_spec_under_test", SPEC_PATH)
assert _spec and _spec.loader
qoderwork = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(qoderwork)


def test_spec_loads_through_code_loader():
    """加载器硬约束（SPEC_GUIDE §1）：全文件只有一个带公开可调用成员的类。
    新增模块级 helper（_QUOTA_CODES/_nested_error_message 等）后也要能真加载。"""
    from providers.code_loader import load_code_provider_class, invalidate_cache

    cls = load_code_provider_class("qoderwork-test", SPEC_PATH.read_text(encoding="utf-8"))
    try:
        assert {"stream_chat", "fetch_models", "account_schema",
                "begin_step_auth", "submit_step_auth"}.issubset(cls._spec_hooks)
    finally:
        invalidate_cache("qoderwork-test")


def test_qoder_encoding_round_trips_upstream_vectors():
    cases = [
        b"",
        b"a",
        b"hi",
        b"hello world",
        b'{"model":"qmodel_preview","stream":true}',
        bytes(range(16)),
        "中文 UTF-8 内容 ✓".encode(),
    ]
    for raw in cases:
        encoded = qoderwork._qoder_encode(raw)
        assert qoderwork._qoder_decode(encoded) == raw
        assert "=" not in encoded
        assert all(char in qoderwork.QODER_B64_ALPHABET or char == "$" for char in encoded)


def test_qoder_encoding_known_vectors():
    assert qoderwork._qoder_encode(b"hi") == "$HzP"
    assert qoderwork._qoder_encode(bytes(range(16))) == "R_wlRf$$d&NBopnG__To_fpg"


def test_begin_device_flow_builds_qoder_pkce_url_without_network():
    result = asyncio.run(qoderwork.QoderWorkChannel.begin_device_flow(SimpleNamespace()))
    assert result["task_type"] == "device_code"
    assert result["interval"] >= 1
    assert result["poll_params"]["nonce"]
    assert len(result["poll_params"]["verifier"]) == 64

    query = parse_qs(urlsplit(result["auth_url"]).query)
    assert query["challenge_method"] == ["S256"]
    assert query["client_id"] == [qoderwork.QODER_CLIENT_ID]
    assert query["redirect_uri"] == [qoderwork.QODER_REDIRECT_URI]
    assert len(query["challenge"][0]) == 43
    assert query["nonce"] == [result["poll_params"]["nonce"]]


def test_realm_detected_from_channel_address():
    """realm 由渠道地址判定：.com.cn → 国内（带 redirect_uri/带横线 nonce），
    qoder.sh → 国际（不带 redirect_uri/32 位 hex nonce）。"""
    cn = qoderwork.QoderWorkChannel.begin_device_flow
    # 国内：base_url 含 qoder.com.cn
    r_cn = asyncio.run(cn(SimpleNamespace(base_url="https://gateway.qoder.com.cn")))
    q_cn = parse_qs(urlsplit(r_cn["auth_url"]).query)
    assert q_cn["redirect_uri"] == [qoderwork.QODER_REDIRECT_URI]
    assert q_cn["client_id"] == [qoderwork.QODER_CLIENT_ID]
    assert "-" in r_cn["poll_params"]["nonce"]          # 带横线 uuid
    assert r_cn["poll_params"]["realm"] == "cn"

    # 国际：base_url 含 qoder.sh
    r_intl = asyncio.run(cn(SimpleNamespace(base_url="https://api1.qoder.sh")))
    q_intl = parse_qs(urlsplit(r_intl["auth_url"]).query)
    assert "redirect_uri" not in q_intl                    # 国际版不带 redirect_uri
    assert q_intl["client_id"] == [qoderwork.QODER_REALMS["intl"]["client_id"]]
    assert "-" not in r_intl["poll_params"]["nonce"]       # 32 位 hex
    assert r_intl["poll_params"]["realm"] == "intl"
    # openapi 基址随 realm 切
    assert qoderwork._openapi_base(SimpleNamespace(base_url="https://api1.qoder.sh")) \
        == qoderwork.QODER_REALMS["intl"]["openapi"]
    assert qoderwork._openapi_base(SimpleNamespace(base_url="https://gateway.qoder.com.cn")) \
        == qoderwork.QODER_OPENAPI


class _CosyProvider:
    access_token = "dt-test"
    refresh_token = "drt-test"
    password = "drt-test"
    uid = "uid-test"
    nickname = "Qoder Tester"
    machine_id = "machine-test"
    machine_token = "machine-token-test"
    machine_type = "machine-type-test"


def test_cosy_headers_have_expected_signature_shape_and_fields():
    provider = _CosyProvider()
    url = "https://gateway.qoder.com.cn/algo/api/v2/model/list?Encode=1"
    headers = qoderwork._cosy_headers(provider, body="", url=url, sse=False)

    assert headers["authorization"].startswith("Bearer COSY.")
    payload_b64, signature = headers["authorization"][len("Bearer COSY."):].rsplit(".", 1)
    payload = json.loads(base64.b64decode(payload_b64))
    assert payload["cosyVersion"] == qoderwork.COSY_VERSION
    assert len(signature) == 32
    assert headers["cosy-user"] == provider.uid
    assert headers["accept-encoding"] == "identity"
    assert "cache-control" not in headers

    chat_headers = qoderwork._cosy_headers(
        provider,
        body="encoded-body",
        url="https://gateway.qoder.com.cn/algo/chat",
        sse=True,
        model_key="qmodel_preview",
    )
    assert chat_headers["cache-control"] == "no-cache"
    assert chat_headers["x-model-key"] == "qmodel_preview"
    assert chat_headers["x-model-source"] == "system"


def test_agent_body_preserves_messages_tools_and_latest_prompt():
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "最后一条问题"},
    ]
    tools = [{"type": "function", "function": {"name": "lookup"}}]
    body = qoderwork._build_agent_body("qmodel_preview", messages, tools)
    assert body["messages"] == messages
    assert body["tools"] == tools
    assert body["chat_context"]["text"]["text"] == "最后一条问题"
    # 没要思考 → 关思考（平台约定：关闭 = 省略 reasoning_effort）
    assert body["model_config"] == {"key": "qmodel_preview", "is_reasoning": False}
    assert "source" not in body["model_config"]
    assert "parameters" not in body
    assert body["business"]["begin_at"] > 0


def test_agent_body_reasoning_effort_opens_thinking():
    messages = [{"role": "user", "content": "hi"}]

    # 要了档位 → is_reasoning=true + source=system + parameters
    body = qoderwork._build_agent_body(
        "qmodel_preview", messages, None, reasoning_effort="Medium"
    )
    assert body["model_config"] == {
        "key": "qmodel_preview", "is_reasoning": True, "source": "system",
    }
    assert body["chat_context"]["extra"]["modelConfig"] == body["model_config"]
    assert body["parameters"] == {"enable_thinking": True, "reasoning_effort": "medium"}

    # 框架值域的 high / max 上游不认，压到 xhigh（降档会静默变成 medium）
    for effort in ("high", "max", "MAX"):
        body = qoderwork._build_agent_body(
            "qmodel_preview", messages, None, reasoning_effort=effort
        )
        assert body["parameters"]["reasoning_effort"] == "xhigh", effort
        assert body["model_config"]["is_reasoning"] is True


def test_agent_body_disabled_or_invalid_effort_keeps_thinking_off():
    messages = [{"role": "user", "content": "hi"}]

    # none / minimal / 未给 / 空串 → 关思考，不注入 parameters
    for effort in (None, "", "none", "minimal", "bogus"):
        body = qoderwork._build_agent_body(
            "qmodel_preview", messages, None, reasoning_effort=effort
        )
        assert body["model_config"] == {"key": "qmodel_preview", "is_reasoning": False}, effort
        assert "parameters" not in body, effort

    # model_key 为空时即使要了档位也不开（上游没有 key 无从谈起）
    body = qoderwork._build_agent_body("", messages, None, reasoning_effort="low")
    assert body["model_config"] == {"key": "", "is_reasoning": False}
    assert "parameters" not in body


def test_nested_sse_emits_reasoning_tools_usage_finish_and_done():
    inner = {
        "choices": [{
            "delta": {
                "content": "hello",
                "reasoning_content": "thinking",
                "tool_calls": [{"index": 0, "id": "call-1", "type": "function"}],
            },
            "finish_reason": "tool_calls",
        }],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2},
    }
    event = "data:" + json.dumps({"body": json.dumps(inner)}) + "\n\n"
    frames = qoderwork._iter_nested_chunk_frames(event)
    assert {"content": "hello", "thinking": "thinking", "tool_calls": inner["choices"][0]["delta"]["tool_calls"]} in frames
    assert {"usage": inner["usage"]} in frames
    assert {"finish_reason": "tool_calls"} in frames

    done = 'data:' + json.dumps({"body": "[DONE]"}) + "\n\n"
    assert {"done": True} in qoderwork._iter_nested_chunk_frames(done)


def test_nested_sse_drops_empty_content_keys():
    """上游 delta 同时带 content/reasoning_content，空串键不得进帧（防块类型误判）。"""
    # 纯思考帧：content 是空串，只该出 thinking
    inner = {"choices": [{"delta": {"content": "", "reasoning_content": "想"}}]}
    event = "data:" + json.dumps({"body": json.dumps(inner)}) + "\n\n"
    frames = qoderwork._iter_nested_chunk_frames(event)
    assert frames == [{"thinking": "想"}]

    # 纯正文帧：reasoning_content 是空串，只该出 content
    inner = {"choices": [{"delta": {"content": "答", "reasoning_content": ""}}]}
    event = "data:" + json.dumps({"body": json.dumps(inner)}) + "\n\n"
    frames = qoderwork._iter_nested_chunk_frames(event)
    assert frames == [{"content": "答"}]

    # 两个键都空 → 不产帧
    inner = {"choices": [{"delta": {"content": "", "reasoning_content": ""}}]}
    event = "data:" + json.dumps({"body": json.dumps(inner)}) + "\n\n"
    assert qoderwork._iter_nested_chunk_frames(event) == []


def test_model_name_normalization_and_static_mapping():
    assert qoderwork._normalize_model_name(" Qwen3.8_Max--Preview ") == "qwen3.8-max-preview"
    assert qoderwork._resolve_model_key("qwen4-max") == "qmodel_latest"
    assert qoderwork._resolve_model_key("qwen3.7-max") == "qmodel_latest"
    qoderwork._DYNAMIC_MODEL_MAP["custom-model"] = "upstream-custom"
    assert qoderwork._resolve_model_key("CUSTOM-MODEL") == "upstream-custom"


def test_qoder_channel_declares_login_refresh_and_readonly_status():
    channel = qoderwork.QoderWorkChannel
    schema = channel.account_schema()
    assert channel.SUPPORTS_TOKEN_AUTO_REFRESH is True
    assert channel.SCHEDULED_REFRESH is True
    # 拆分：refresh_token = 纯换票钩子（admin 按钮走它）；refresh_auth = 复合兜底
    assert hasattr(channel, "refresh_token") and hasattr(channel, "refresh_auth")
    assert channel.APPLY_CLIENT_PRESET is False
    assert schema["auth_start"] == {
        "enabled": True,
        "label": "网页登录授权",
        "mode": "device_code",
        "description": "打开 Qoder 授权页完成登录，服务端自动轮询并回填 dt-/drt-。",
    }
    fields = {field["key"]: field for field in schema["fields"]}
    assert fields["quota_remaining"]["readonly"] is True
    assert fields["last_checkin"]["readonly"] is True
    assert "machine_token" in channel.ACCOUNT_FIELDS


class _FakeQoder:
    """_daily_checkin / _sync_quota 需要读写的账号字段最小载体。"""

    access_token = "dt-test"
    proxy = None
    last_checkin_date = ""
    last_checkin = ""
    machine_id = "m"
    machine_token = "mt"
    machine_type = "mty"
    plan_name = ""
    pro_trial_status = ""
    quota_total = 0
    quota_used = 0
    quota_remaining = 0
    quota_exceeded = False
    quota_text = ""
    credit_total = 0
    checkin_reward_credits = 0
    checkin_streak_days = 0
    checkin_total_days = 0


@pytest.fixture(autouse=True)
def _isolate_plan_cache():
    """套餐结论缓存是模块级的，逐用例清空，免得上一条用例的「免费版」串到下一条。"""
    qoderwork._PLAN_FREE_CACHE.clear()
    yield
    qoderwork._PLAN_FREE_CACHE.clear()


def _patch_openapi(monkeypatch, responses):
    """用一组 (status, dict, text) 依次应答 _openapi_response 的每次调用。"""
    calls = iter(responses)

    async def _fake(p, method, path, *, token="", json_body=None, params=None):
        del p, method, path, token, json_body, params
        return next(calls)

    monkeypatch.setattr(qoderwork, "_openapi_response", _fake)


def _patch_desktop(monkeypatch, responses):
    """用一组 (status, dict, text) 依次应答 _desktop_openapi_response（活动平台）。"""
    calls = iter(responses)

    async def _fake(p, method, path, *, token="", json_body=None):
        del p, method, path, token, json_body
        return next(calls)

    monkeypatch.setattr(qoderwork, "_desktop_openapi_response", _fake)


def _campaign(cid="cid-1", status="CLAIMABLE", amount=100, action="CLAIM_BENEFIT", kind="CREDITS",
              start_at=None, end_at=None):
    """一条活动平台活动；start_at/end_at 是毫秒时间戳（0.2.90 的「还没开始」判定用）。"""
    item = {"campaignId": cid, "campaignKey": "act-test", "actionType": action,
            "claimStatus": status, "benefit": {"kind": kind, "amount": amount}}
    if start_at is not None:
        item["startAt"] = start_at
    if end_at is not None:
        item["endAt"] = end_at
    return item


def test_checkin_claims_daily_campaign_credits(monkeypatch):
    """活动平台 CLAIMABLE：POST claim 成功后写「今日已签到 +100 Credits」。"""
    p = _FakeQoder()
    _patch_desktop(monkeypatch, [
        (200, {"showCampaign": True, "claimable": True,
               "campaigns": [_campaign()]}, "{}"),
        (200, {"status": "CLAIMED", "replayed": False, "grantId": "g1",
               "benefit": {"kind": "CREDITS", "amount": 100}}, "{}"),
    ])
    asyncio.run(qoderwork._daily_checkin(p))
    assert p.last_checkin == "今日已签到 +100 Credits"
    assert p.last_checkin_date == qoderwork._today_str()
    assert p.checkin_reward_credits == 100
    assert p.credit_total == 100               # 累计积分随新领累加
    assert p.checkin_streak_days == 1          # 首签 → 连续 1 天
    assert p.checkin_total_days == 1


def test_checkin_reward_and_cumulative_tracked_across_days(monkeypatch):
    """次日再领：今日奖励恒为当日额度，累计与连续天数正确累加。"""
    p = _FakeQoder()
    p.credit_total = 100
    p.checkin_streak_days = 1
    p.checkin_total_days = 1
    p.last_checkin_date = qoderwork._yesterday_str()
    _patch_desktop(monkeypatch, [
        (200, {"showCampaign": True, "claimable": True,
               "campaigns": [_campaign()]}, "{}"),
        (200, {"status": "CLAIMED", "replayed": False,
               "benefit": {"kind": "CREDITS", "amount": 100}}, "{}"),
    ])
    asyncio.run(qoderwork._daily_checkin(p))
    assert p.checkin_reward_credits == 100
    assert p.credit_total == 200
    assert p.checkin_streak_days == 2
    assert p.checkin_total_days == 2


def test_checkin_backfills_cumulative_when_history_missing(monkeypatch):
    """历史运行只写了 last_checkin_date 没写累计/连续 → 首次重跑按今日奖励自愈补记。"""
    p = _FakeQoder()
    p.credit_total = 0
    p.checkin_streak_days = 0
    p.last_checkin_date = qoderwork._today_str()   # 今天已签过，但累计还是 0
    _patch_desktop(monkeypatch, [
        (200, {"showCampaign": True, "claimable": True,
               "campaigns": [_campaign(status="CLAIMED")]}, "{}"),
    ])
    asyncio.run(qoderwork._daily_checkin(p))
    assert p.credit_total == 100                # 累计至少覆盖今日额度
    assert p.checkin_reward_credits == 100
    assert p.checkin_streak_days == 1           # streak 未记 → 补 1（明天才能正确 +1）
    assert p.checkin_total_days == 0            # 历史天数不可考，不自造


def test_checkin_rerun_same_day_does_not_double_count(monkeypatch):
    """同一天重跑：累计/连续/总天数都不重复累加。"""
    p = _FakeQoder()
    p.credit_total = 200
    p.checkin_streak_days = 2
    p.checkin_total_days = 2
    p.last_checkin_date = qoderwork._today_str()
    _patch_desktop(monkeypatch, [
        (200, {"showCampaign": True, "claimable": True,
               "campaigns": [_campaign(status="CLAIMED")]}, "{}"),
    ])
    asyncio.run(qoderwork._daily_checkin(p))
    assert p.credit_total == 200
    assert p.checkin_reward_credits == 100
    assert p.checkin_streak_days == 2
    assert p.checkin_total_days == 2


def test_checkin_already_claimed_campaign(monkeypatch):
    """活动平台 CLAIMED：如实记「今日已签（+100 Credits…）」，不重复 POST。"""
    p = _FakeQoder()
    _patch_desktop(monkeypatch, [
        (200, {"showCampaign": True, "claimable": True,
               "campaigns": [_campaign(status="CLAIMED")]}, "{}"),
    ])
    asyncio.run(qoderwork._daily_checkin(p))
    assert p.last_checkin == "今日已签（+100 Credits，明日 10:00 后再来）"
    assert p.last_checkin_date == qoderwork._today_str()


def test_derived_machine_identity_is_stable_per_uid_and_no_exe():
    """机器身份纯代码派生：同 uid 稳定、跨 uid 不同；字段非空且定长（无需 runtime-info）。"""
    a1 = qoderwork._derived_machine_identity("uid-a")
    a2 = qoderwork._derived_machine_identity("uid-a")
    b = qoderwork._derived_machine_identity("uid-b")
    assert a1 == a2, "同 uid 必须派生出同一份身份（稳定性）"
    assert a1 != b, "不同 uid 必须派生出不同身份"
    assert a1["machineToken"] and a1["machineType"] and a1["machineCode"], "三个头必须非空"
    assert len(a1["machineToken"]) == 88 and len(a1["machineType"]) == 18 and len(a1["machineCode"]) == 18
    # 纯代码，绝不 spawn 外部 exe
    assert not hasattr(qoderwork, "_find_runtime_info"), "不得再依赖官方客户端的 runtime-info 组件"
    assert "subprocess" not in Path(qoderwork.__file__).read_text(encoding="utf-8")


def test_campaign_headers_include_derived_identity():
    """活动平台出站头带 cosy-clienttype + 派生的 machinetoken/type/code。"""
    p = _FakeQoder()
    p.uid = "uid-xyz"
    ident = qoderwork._campaign_identity(p)
    headers = qoderwork._desktop_headers("dt-test", ident)
    assert headers["cosy-clienttype"] == "10"
    assert headers["cosy-machinetoken"] == ident["machineToken"]
    assert headers["cosy-machinetype"] == ident["machineType"]
    assert headers["cosy-machinecode"] == ident["machineCode"]
    assert "cosy-machineid" not in headers  # 派生身份不发 machineid（发错不如不发）
    # QODER_UMID=0 时退回「不带机器头」（国内站够用）
    os.environ["QODER_UMID"] = "0"
    try:
        assert qoderwork._campaign_identity(p) == {}
    finally:
        os.environ.pop("QODER_UMID", None)


def test_checkin_same_person_blocked_not_marked_signed(monkeypatch):
    """服务端按人去重：同机器其他账号本轮已领 -> BLOCKED，不盖「今日已签」。"""
    p = _FakeQoder()
    _patch_desktop(monkeypatch, [
        (200, {"showCampaign": True, "claimable": True,
               "campaigns": [_campaign()]}, "{}"),
        (200, {"status": "BLOCKED",
               "failureCode": "SAME_PERSON_ALREADY_CLAIMED",
               "benefit": {"kind": "CREDITS", "amount": 100}}, "{}"),
    ])
    asyncio.run(qoderwork._daily_checkin(p))
    assert "同人已领" in p.last_checkin
    assert p.last_checkin_date == ""          # 不误标「今日已签」，明日仍会重试


def test_checkin_empty_campaign_list_not_marked_signed(monkeypatch):
    """活动平台返回空列表（缺 cosy-clienttype 或不在定向内）：不误标「今日已签」。"""
    p = _FakeQoder()
    _patch_desktop(monkeypatch, [
        (200, {"showCampaign": False, "claimable": False, "campaigns": []}, "{}"),
    ])
    # usage 说这是付费/试用号：保持原「未下发活动」文案
    _patch_openapi(monkeypatch, [
        (200, {"user_type": "personal_professional_trial"}, "{}"),
    ])
    asyncio.run(qoderwork._daily_checkin(p))
    assert "未下发活动" in p.last_checkin
    assert p.last_checkin_date == ""


def test_checkin_view_details_campaign_not_treated_as_claim(monkeypatch):
    """VIEW_DETAILS 类活动没有奖励可领，不算签到（列表非空但无可领项）。"""
    p = _FakeQoder()
    _patch_desktop(monkeypatch, [
        (200, {"showCampaign": True, "claimable": False,
               "campaigns": [_campaign(action="VIEW_DETAILS")]}, "{}"),
    ])
    _patch_openapi(monkeypatch, [
        (200, {"user_type": "personal_professional_trial"}, "{}"),
    ])
    asyncio.run(qoderwork._daily_checkin(p))
    assert "暂无可领取活动" in p.last_checkin
    assert p.last_checkin_date == ""


def test_checkin_falls_back_to_legacy_when_campaigns_unavailable(monkeypatch):
    """活动平台 404（本区域无该接口）时先按「未认领」问一次套餐（0.2.90），
    付费号再回退旧 sash 签到：DISABLED 如实记录。"""
    p = _FakeQoder()
    _patch_desktop(monkeypatch, [
        (404, {}, '{"errorCode":"NotFound"}'),
    ])
    _patch_openapi(monkeypatch, [
        (200, {"user_type": "personal_professional_trial"}, "{}"),
        (200, {"campaignKey": "cn_daily_check_in_legacy", "status": "DISABLED",
               "rewardCredits": 100, "currentStreakDays": 0,
               "totalClaimDays": 0, "totalRewardCredits": 0}, "{}"),
    ])
    asyncio.run(qoderwork._daily_checkin(p))
    assert p.last_checkin == "签到未开放（DISABLED）"
    assert p.last_checkin_date == ""
    assert p.checkin_state == "DISABLED"
    assert p.checkin_streak_days == 0         # streak 保持 0，不塌成 None


def test_legacy_checkin_claimable_claims_then_marks(monkeypatch):
    """旧接口兜底路径：CLAIMABLE 时发起 claim，成功后写「今日已签到 +N 积分」。"""
    p = _FakeQoder()
    _patch_openapi(monkeypatch, [
        (200, {"status": "CLAIMABLE", "currentStreakDays": 1}, "{}"),
        (200, {"data": {"result": "CLAIMED", "rewardCredits": 50}}, "{}"),
    ])
    asyncio.run(qoderwork._legacy_daily_checkin(p))
    assert p.last_checkin == "今日已签到 +50 积分"
    assert p.last_checkin_date == qoderwork._today_str()


def test_legacy_checkin_stale_question_mark_reprobed_today(monkeypatch):
    """旧版本留下的「今日已签（连续 ? 天）」即使带着当日日期也必须重查改写。"""
    p = _FakeQoder()
    p.last_checkin_date = qoderwork._today_str()
    p.last_checkin = "今日已签（连续 ? 天）"
    _patch_desktop(monkeypatch, [
        (200, {"showCampaign": True, "campaigns": [_campaign(status="CLAIMED")]}, "{}"),
    ])
    asyncio.run(qoderwork._daily_checkin(p))
    assert "今日已签" in p.last_checkin
    assert p.last_checkin_date == qoderwork._today_str()

def test_sync_plan_maps_personal_standard_to_free(monkeypatch):
    """免费版套餐名落成 Free（magpie 0.2.89 #1913）。"""
    p = _FakeQoder()
    _patch_openapi(monkeypatch, [
        (200, {"user_type": "personal_standard"}, "{}"),
    ])
    asyncio.run(qoderwork._sync_plan(p))
    assert p.plan_name == "Free"


def test_sync_plan_keeps_paid_plan_name(monkeypatch):
    p = _FakeQoder()
    _patch_openapi(monkeypatch, [
        (200, {"plan_tier_name": "Pro"}, "{}"),
    ])
    asyncio.run(qoderwork._sync_plan(p))
    assert p.plan_name == "Pro"


def test_checkin_free_plan_empty_campaigns_says_free(monkeypatch):
    """免费版号签到找不到可领：当日结论是「免费版不再发每日积分」（#1926），
    不再说设备/安装客户端的原因；套餐名同时落成 Free。"""
    p = _FakeQoder()
    _patch_desktop(monkeypatch, [
        (200, {"showCampaign": False, "claimable": False, "campaigns": []}, "{}"),
    ])
    _patch_openapi(monkeypatch, [
        (200, {"userType": "personal_standard"}, "{}"),
    ])
    asyncio.run(qoderwork._daily_checkin(p))
    assert "免费版" in p.last_checkin
    assert "2026-11-19" in p.last_checkin
    assert "docs.qoder.cn/events/100credits" in p.last_checkin
    assert p.checkin_state == "INELIGIBLE"
    assert p.last_checkin_date == ""          # 没领到，不盖当日已签
    assert p.plan_name == "Free"


def test_checkin_free_plan_campaigns_unavailable_says_free_without_legacy(monkeypatch):
    """活动平台读不出（404）+ 免费版：一次套餐判定就落免费结论，不再回退旧 sash
    接口——旧接口对免费号同样只回 DISABLED，装客户端也换不来积分（0.2.90 的
    unread → unclaimed：先按「未认领」判，免费版优先）。"""
    p = _FakeQoder()
    _patch_desktop(monkeypatch, [(404, {}, '{"errorCode":"NotFound"}')])
    _patch_openapi(monkeypatch, [
        (200, {"user_type": "personal_standard"}, "{}"),
    ])

    async def _no_legacy(p):
        raise AssertionError("免费版读失败时不该再打旧 sash 签到接口")

    monkeypatch.setattr(qoderwork, "_legacy_daily_checkin", _no_legacy)
    asyncio.run(qoderwork._daily_checkin(p))
    assert "免费版" in p.last_checkin
    assert p.checkin_state == "INELIGIBLE"
    assert "DISABLED" not in p.last_checkin


def test_checkin_campaigns_unreadable_free_goes_unclaimed_not_failed(monkeypatch):
    """活动列表读不出（非 200 / 网络型 unread，不是 RuntimeMissing）：按「未认领」
    处理而不是直接记失败——先问一次套餐，免费版就说免费版（0.2.90，#1926）。"""
    p = _FakeQoder()
    _patch_desktop(monkeypatch, [(500, {}, "boom")])
    _patch_openapi(monkeypatch, [
        (200, {"user_type": "personal_standard"}, "{}"),   # 只问一次套餐
    ])

    async def _no_legacy(p):
        raise AssertionError("免费版读失败时不该再打旧 sash 签到接口")

    monkeypatch.setattr(qoderwork, "_legacy_daily_checkin", _no_legacy)
    asyncio.run(qoderwork._daily_checkin(p))
    assert p.checkin_state == "INELIGIBLE"
    assert "免费版" in p.last_checkin
    assert "2026-11-19" in p.last_checkin
    assert "HTTP 500" not in p.last_checkin    # 不再把「读不出」原样当失败文案


def test_checkin_free_plan_all_campaigns_started_says_free(monkeypatch):
    """免费号 + 活动列表里的都开始过/都过期：结论是「免费版无积分」，不再整天按
    「还没开放」失败重试（0.2.90，#1926：免费号拿到活动展示却从没被发放）。"""
    p = _FakeQoder()
    started = int(time.time() * 1000) - 3 * 3600 * 1000
    _patch_desktop(monkeypatch, [
        (200, {"showCampaign": True, "claimable": False,
               "campaigns": [_campaign(status="NOT_STARTED", start_at=started)]}, "{}"),
    ])
    _patch_openapi(monkeypatch, [
        (200, {"userType": "personal_standard"}, "{}"),
    ])
    asyncio.run(qoderwork._daily_checkin(p))
    assert p.checkin_state == "INELIGIBLE"
    assert "免费版" in p.last_checkin
    assert "docs.qoder.cn/events/100credits" in p.last_checkin
    assert "未开放" not in p.last_checkin      # 不再按「还没开放」记失败
    assert p.last_checkin_date == ""
    assert p.plan_name == "Free"


def test_checkin_campaign_not_started_waits_for_opening_regardless_of_plan(monkeypatch):
    """活动还没开始（startAt 在未来）：仍记「还没开放」失败并带上开放时间，**套餐
    不影响**——本地已知免费版也照等（CN 会员卡可能被读成 Free），不去问 usage。"""
    p = _FakeQoder()
    p.plan_name = "Free"                      # 已知免费版也不该改成 ineligible
    opens = int(time.time() * 1000) + 3 * 24 * 3600 * 1000
    _patch_desktop(monkeypatch, [
        (200, {"showCampaign": True, "claimable": False,
               "campaigns": [_campaign(status="NOT_STARTED", start_at=opens)]}, "{}"),
    ])

    async def _boom(p):
        raise AssertionError("有还没开始的活动时不该为判断套餐去打 usage")

    monkeypatch.setattr(qoderwork, "_fetch_usage", _boom)
    asyncio.run(qoderwork._daily_checkin(p))
    expected = datetime.fromtimestamp(opens / 1000).strftime("%m-%d %H:%M")
    assert p.last_checkin.startswith("暂无可领取活动")
    assert "未开放" in p.last_checkin
    assert expected in p.last_checkin          # 带重试时间
    assert "免费版" not in p.last_checkin
    assert p.checkin_state == ""               # failed，不是 INELIGIBLE
    assert p.last_checkin_date == ""           # 不盖当日已签 → 下一轮继续重试


def test_checkin_free_plan_still_claims_claimable(monkeypatch):
    """套餐从不挡领取：列表里有 CLAIMABLE（会员卡）照领，不去读 usage。"""
    p = _FakeQoder()
    _patch_desktop(monkeypatch, [
        (200, {"showCampaign": True, "claimable": True,
               "campaigns": [_campaign()]}, "{}"),
        (200, {"status": "CLAIMED", "replayed": False,
               "benefit": {"kind": "CREDITS", "amount": 100}}, "{}"),
    ])
    asyncio.run(qoderwork._daily_checkin(p))
    assert p.last_checkin == "今日已签到 +100 Credits"
    assert p.last_checkin_date == qoderwork._today_str()


def test_checkin_usage_unreadable_keeps_old_reason(monkeypatch):
    """usage 读不出（500）时不下「免费版」结论，保持原话（magpie 同口径）。"""
    p = _FakeQoder()
    _patch_desktop(monkeypatch, [
        (200, {"showCampaign": True, "claimable": False, "campaigns": []}, "{}"),
    ])
    _patch_openapi(monkeypatch, [(500, {}, "boom")])
    asyncio.run(qoderwork._daily_checkin(p))
    assert "暂无可领取活动" in p.last_checkin
    assert p.checkin_state == ""


def test_free_plan_message_uses_international_page(monkeypatch):
    p = _FakeQoder()
    p._channel = {"qoder_realm": "intl"}
    _patch_desktop(monkeypatch, [
        (200, {"showCampaign": True, "claimable": False, "campaigns": []}, "{}"),
    ])
    _patch_openapi(monkeypatch, [
        (200, {"qoderUsage": {"userType": "personal_standard"}}, "{}"),
    ])
    asyncio.run(qoderwork._daily_checkin(p))
    assert "docs.qoder.com/events/100credits" in p.last_checkin
    assert "Qoder's free plan" in p.last_checkin


def test_opt_int_keeps_none_for_unknown_but_coerces_zero():
    assert qoderwork._opt_int("") is None
    assert qoderwork._opt_int(None) is None
    assert qoderwork._opt_int(0) == 0           # 0 是有效值，不能塌成 None
    assert qoderwork._opt_int(3.0) == 3
    assert qoderwork._opt_int("x") is None


def test_refresh_auth_keeps_going_when_only_learning_expiry(monkeypatch):
    """学过期时间的刷新失败（drt 抖动/已失效）不该中断签到+积分同步。"""
    calls = []

    async def _boom(p, *, force=False, persist=True, learn_expiry=False, account=None):  # noqa: ARG001
        calls.append(learn_expiry)
        raise qoderwork.HTTPException(status_code=401, detail="drt 失效")

    async def _fake_sync(p):
        p.quota_text = "剩余 100 / 总 100（已用 0）"
        p.quota_remaining = 100
        p.quota_total = 100
        p.quota_used = 0
        p.quota_exceeded = False

    async def _noop(*_args, **_kwargs):
        return {}

    for name in ("_claim_pro_trial", "_daily_checkin", "_sync_plan"):
        monkeypatch.setattr(qoderwork, name, _noop)
    monkeypatch.setattr(qoderwork, "_sync_quota", _fake_sync)
    monkeypatch.setattr(qoderwork, "_fetch_userinfo", _noop)
    monkeypatch.setattr(qoderwork, "_ensure_dt", _boom)
    monkeypatch.setattr(qoderwork, "_ensure_machine_fields", lambda _p: False)

    p = _FakeQoder()
    p.access_token = "dt-old"          # 已知 dt，但过期时间未知
    p.access_token_expires_at_ms = 0
    p.uid = "uid"
    p.nickname = "n"

    snapshot = asyncio.run(qoderwork.QoderWorkChannel.refresh_auth(p, {"quota_remaining": 50}))
    assert calls == [True]                       # 确实带 learn_expiry 请求
    assert snapshot["quota_text"] == "剩余 100 / 总 100（已用 0）"  # 同步未被中断


def test_format_quota_text_covers_zero_and_partial():
    assert qoderwork._format_quota_text(0, 0, 0, True) == "无可用积分（Free 套餐不含积分）"
    assert qoderwork._format_quota_text(0, 0, 0, False) == "无可用积分"
    assert qoderwork._format_quota_text(300, 150, 150, False) == "剩余 150 / 总 300（已用 150）"
    assert qoderwork._format_quota_text(300, 300, 0, True) == "积分已用尽（总 300）"


# ==================== 专属积分包（magpie 0.2.91 / plugins#2058）====================

def test_package_title_prefers_english_then_any_language_then_name():
    """上游 packageTitle：title 维度的 valueI18n，en-us → en* → 第一条；都没有 → 空串。"""
    both = {"displayLabels": [
        {"dimension": "value", "value": "sota model series"},
        {"dimension": " title ", "valueI18n": {"zh-CN": "SOTA 专属积分",
                                               "en-US": "SOTA Exclusive Credits"}},
    ]}
    assert qoderwork._package_title(both) == "SOTA Exclusive Credits"

    en_any = {"display_labels": [{"dimension": "title",
                                  "value_i18n": {"ja": "SOTA", "en-GB": "SOTA Credits"}}]}
    assert qoderwork._package_title(en_any) == "SOTA Credits"

    only_other = {"displayLabels": [{"dimension": "title",
                                     "valueI18n": {"zh-CN": "QBot 专属积分"}}]}
    assert qoderwork._package_title(only_other) == "QBot 专属积分"

    # value（不带 I18n）是客户端自己查表的键，不能当标题展示
    assert qoderwork._package_title(
        {"displayLabels": [{"dimension": "title", "value": "sota model series"}]}) == ""
    assert qoderwork._package_title({"displayLabels": "nope"}) == ""
    assert qoderwork._package_title({}) == ""


def test_dedicated_packages_validation_and_naming():
    data = {"dedicatedResourcePackages": [
        # 有英文标题 → 用标题；剩余 = total - used
        {"total": 3100, "used": 800, "unit": "credits",
         "displayLabels": [{"dimension": "title", "valueI18n": {"en-US": "SOTA Exclusive Credits"}}],
         "expiresAt": "2027-01-02T03:04:05Z"},
        # 没标题 → 退回 name（内部 id）；used 缺时按 total - remaining 推
        {"cap": 2000, "remaining": 500, "name": "act-20261203-307"},
        # 同名两个包不合并，第二个加「 2」后缀
        {"total": 100, "used": 100,
         "displayLabels": [{"dimension": "title", "valueI18n": {"en-US": "QBot Exclusive Credits"}}]},
        {"total": 50, "used": 10,
         "displayLabels": [{"dimension": "title", "valueI18n": {"en-US": "QBot Exclusive Credits"}}]},
        # 非法项全部丢弃
        "not-a-dict",
        {"total": 0, "used": 0},
        {"total": 100, "used": -1},
        {"total": "100", "used": 1},
        {"total": 100},
    ]}
    rows = qoderwork._dedicated_packages(data)
    assert [row["name"] for row in rows] == [
        "SOTA Exclusive Credits", "act-20261203-307",
        "QBot Exclusive Credits", "QBot Exclusive Credits 2",
    ]
    assert rows[0]["remaining"] == 2300 and rows[0]["total"] == 3100
    assert rows[0]["expires_at_ms"] == qoderwork._when_ms("2027-01-02T03:04:05Z")
    assert rows[1]["remaining"] == 500 and rows[1]["expires_at_ms"] is None
    assert rows[2]["remaining"] == 0          # 用完的包 remaining 钳到 0
    # 无 displayLabels 也无 name → 上游默认段名
    assert qoderwork._dedicated_packages(
        {"dedicated_resource_packages": [{"total": 10, "used": 1}]})[0]["name"] == "Dedicated credits"


def test_dedicated_packages_reads_nested_qoder_usage_envelope():
    """上游从 env.qoderUsage 取；本 spec 顶层与嵌套都认（CN 与 INTL 报文层级不同）。"""
    nested = {"qoderUsage": {"dedicatedResourcePackages": [{"total": 5, "used": 1, "name": "p"}]}}
    assert qoderwork._dedicated_packages(nested)[0]["name"] == "p"
    assert qoderwork._dedicated_packages({"dedicatedResourcePackages": []}) == []
    assert qoderwork._dedicated_packages({}) == []
    assert qoderwork._dedicated_packages("nope") == []


def test_when_ms_accepts_rfc3339_seconds_and_millis():
    expected = 1798859045000            # 2027-01-02T03:04:05Z
    assert qoderwork._when_ms("2027-01-02T03:04:05Z") == expected
    assert qoderwork._when_ms(1798859045) == expected          # 秒
    assert qoderwork._when_ms(1798859045000) == expected       # 毫秒
    assert qoderwork._when_ms("1798859045") == expected        # 数字文本
    for bad in (None, "", "not-a-date", 0, -1, "0"):
        assert qoderwork._when_ms(bad) is None
    assert qoderwork._format_day(expected) == "2027-01-02"


def test_format_quota_text_appends_dedicated_packages_aside():
    """专属包「另计」：写明不计入上列总额，剩下的带到期日，用完的只写已用尽。"""
    dedicated = [
        {"name": "SOTA Exclusive Credits", "total": 3100, "remaining": 2300,
         "expires_at_ms": qoderwork._when_ms("2027-01-02T03:04:05Z")},
        {"name": "QBot Exclusive Credits", "total": 100, "remaining": 0,
         "expires_at_ms": None},
    ]
    text = qoderwork._format_quota_text(300, 150, 150, False, dedicated)
    assert text == ("剩余 150 / 总 300（已用 150）；专属积分包（另计，不计入上列总额）："
                    "SOTA Exclusive Credits 剩余 2300 / 3100（2027-01-02 到期），"
                    "QBot Exclusive Credits 已用尽")
    # 免费号 0 额度：专属包不改变「套餐侧没有额度」的结论，只追加另计分段
    zero = qoderwork._format_quota_text(0, 0, 0, True, dedicated[:1])
    assert zero.startswith("无可用积分（Free 套餐不含积分）；专属积分包")


def test_sync_quota_keeps_dedicated_packages_out_of_totals(monkeypatch):
    """0.2.91 语义要点：一个专属包用完不代表账号用完——合计只算 *Quota 段。"""
    envelope = {
        "userType": "personal_professional",
        "userQuota": {"total": 800, "used": 800, "remaining": 0},
        "addOnQuota": {"total": 200, "used": 0, "remaining": 200},
        "dedicatedResourcePackages": [
            {"total": 3100, "used": 3100, "name": "act-20261203-307",
             "expiresAt": "2027-01-02T03:04:05Z"},
        ],
        "totalUsagePercentage": 100,
    }

    async def _fake_usage(_p):
        return dict(envelope)

    monkeypatch.setattr(qoderwork, "_fetch_usage", _fake_usage)
    p = _FakeQoder()
    asyncio.run(qoderwork._sync_quota(p))
    assert (p.quota_total, p.quota_used, p.quota_remaining) == (1000, 800, 200)
    assert p.quota_exceeded is False
    assert "剩余 200 / 总 1000（已用 800）" in p.quota_text
    assert "专属积分包（另计，不计入上列总额）：act-20261203-307 已用尽" in p.quota_text


def test_sync_quota_free_plan_only_dedicated_package_still_reads_no_credits(monkeypatch):
    """0.2.91 顺序修正：只有专属包的免费号仍要看出套餐侧 0 额度（先判 0 再加专属包）。"""
    async def _fake_usage(_p):
        return {
            "userType": "personal_standard",
            "userQuota": {"total": 0, "used": 0, "remaining": 0},
            "dedicatedResourcePackages": [{"total": 500, "used": 100,
                                           "displayLabels": [{"dimension": "title",
                                                              "valueI18n": {"en-US": "SOTA Exclusive Credits"}}]}],
        }

    monkeypatch.setattr(qoderwork, "_fetch_usage", _fake_usage)
    p = _FakeQoder()
    asyncio.run(qoderwork._sync_quota(p))
    assert p.quota_total == 0
    assert p.quota_text.startswith("无可用积分")
    assert "SOTA Exclusive Credits 剩余 400 / 500" in p.quota_text


def test_ensure_dt_learns_expiry_when_requested(monkeypatch):
    """learn_expiry=True（管理端动作）：dt 过期时间未知（毫秒=0）时刷新一次把
    expires_in 拉回来；默认（聊天/模型热路径）不因「未知」去打 refresh 端点。"""
    import time as _time

    def _mk_provider():
        return SimpleNamespace(
            username="u", access_token="dt-old", refresh_token="drt-old",
            access_token_expires_at_ms=0, password="drt-old", proxy=None,
        )

    async def _fake_refresh_dt(p, refresh_token):  # noqa: ARG001
        p.access_token = "dt-new"
        p.access_token_expires_at_ms = int(_time.time() * 1000) + 86400_000
        return True

    monkeypatch.setattr(qoderwork, "_refresh_dt", _fake_refresh_dt)
    monkeypatch.setattr(qoderwork, "_ensure_machine_fields", lambda _p: False)

    # 热路径（默认）：未知过期时间不触发刷新。
    hot = _mk_provider()
    assert asyncio.run(qoderwork._ensure_dt(hot, persist=False)) is False

    # 管理端动作：学到真实过期时间，第二次不再刷新。
    p = _mk_provider()
    assert asyncio.run(qoderwork._ensure_dt(p, persist=False, learn_expiry=True)) is True
    assert p.access_token == "dt-new"
    assert asyncio.run(qoderwork._ensure_dt(p, persist=False, learn_expiry=True)) is False


def test_envelope_error_403_with_business_code_raises_instead_of_swallowing():
    """回归：上游把权益错误塞进 HTTP 200 的 SSE 信封（statusCodeValue=403 +
    body {"code":"112",...}）。旧实现只读 error/body，把它当普通帧丢掉 → 干等
    60s 后被对端掐断 → 报成传输层 ClientPayloadError/502 → 冻结整个渠道，
    真实原因（要付费）全丢。这里必须产帧抛错，且状态码取信封的 HTTP 状态 403
    （不是业务码 112，否则 400~600 之外会被框架退化成 502）。"""
    # 与现网 ClickHouse router_response_body 抓到的字节形态一致。
    envelope = {
        "headers": {"Content-Type": ["application/json"]},
        "body": json.dumps({
            "code": "112",
            "message": json.dumps({"pricingUrl": "https://qoder.com.cn/pricing?client=qoder"}),
        }),
        "statusCodeValue": 403,
        "statusCode": "FORBIDDEN",
    }
    event = "data:" + json.dumps(envelope, ensure_ascii=False) + "\n\n"
    frames = qoderwork._iter_nested_chunk_frames(event)

    assert len(frames) == 1, "错误帧必须产出（旧实现产出空列表 = 静默吞掉）"
    err = frames[0]["_upstream_error"]
    assert err["code"] == 403, f"状态码应取信封 HTTP 状态，而非业务码 112：{err}"
    assert "code=112" in err["message"]
    assert "qoder.com.cn/pricing" in err["message"]

    # 走框架抛出路径：status 403 是明确的 4xx，detail 保留真实原因。
    from providers.custom import CustomProvider

    with pytest.raises(Exception) as excinfo:
        CustomProvider._raise_upstream_error(err)
    assert getattr(excinfo.value, "status_code", None) == 403
    assert "code=112" in str(getattr(excinfo.value, "detail", ""))


def test_envelope_success_frames_still_parse_normally():
    """statusCodeValue=200（或缺省）不改动原有解析行为；非 200 必须报错。"""
    inner = {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}
    for status_value in (200, "200", None):
        envelope = {"body": json.dumps(inner), "statusCodeValue": status_value}
        event = "data:" + json.dumps(envelope) + "\n\n"
        frames = qoderwork._iter_nested_chunk_frames(event)
        assert {"content": "ok"} in frames, f"status={status_value} 不该破坏正常帧"

    envelope = {"body": json.dumps(inner), "statusCodeValue": 403}
    event = "data:" + json.dumps(envelope) + "\n\n"
    frames = qoderwork._iter_nested_chunk_frames(event)
    assert any("_upstream_error" in frame for frame in frames), "403 必须报错"
    assert not any("content" in frame for frame in frames), "错误帧不该再吐正文"


def test_agent_body_business_carries_model_key():
    """官方 qodercli 1.1.82 在 business 记录里报所选模型 key，服务端按它计费
    （magpie #692/#638）。缺了会被记成 Auto —— 与 model_config.name 无关。"""
    messages = [{"role": "user", "content": "hi"}]
    for key in ("dfmodel", "kmodel_latest"):
        body = qoderwork._build_agent_body(key, messages, None)
        assert body["business"]["model_key"] == key
        # 与真正发给上游的 model_config.key 是同一个值
        assert body["business"]["model_key"] == body["model_config"]["key"]
    # 同一对话里不同模型各自报自己的 key
    a = qoderwork._build_agent_body("dfmodel", messages, None)
    b = qoderwork._build_agent_body("kmodel_latest", messages, None)
    assert [a["business"]["model_key"], b["business"]["model_key"]] == \
        ["dfmodel", "kmodel_latest"]


def test_envelope_error_429_without_quota_shows_upstream_status_and_reply():
    """magpie #638（0.2.60）：429 且响应里没有额度信息（业务码不在 QUOTA_CODES）时，
    透出 Qoder 的状态码、业务码与自有回复。"All models failed"（QwenWork flash
    经 dsh）是上游侧失败，不能只留一句账号限额。嵌套 details.error.message 也是
    Qoder 的回复，必须提取。"""
    body = json.dumps({
        "code": "9001",
        "message": "All models failed",
        "details": json.dumps({"error": {"message": "flash: rate limited"}}),
    })
    envelope = {"body": body, "statusCodeValue": 429}
    event = "data:" + json.dumps(envelope, ensure_ascii=False) + "\n\n"
    frames = qoderwork._iter_nested_chunk_frames(event)
    err = frames[0]["_upstream_error"]
    assert err["code"] == 429
    assert "All models failed" in err["message"]
    assert "code=9001" in err["message"]
    assert "flash: rate limited" in err["message"]        # details 里的回复不能丢
    assert "Qoder replied HTTP 429" in err["message"]     # 状态码跟着透出
    assert "code 9001" in err["message"]
    # 原始回复也带上（摘要说的不比原文多时至少不丢信息）
    assert '"code": "9001"' in err["message"] or '"code":"9001"' in err["message"]

    # 空 429 也标出状态码
    empty = qoderwork._envelope_error({"body": "", "statusCodeValue": 429})
    assert empty["code"] == 429 and "Qoder replied HTTP 429" in empty["message"]


def test_envelope_error_429_quota_code_keeps_short_words():
    """额度业务码（QUOTA_CODES）的 429 文案本身已说清额度状况，不贴原文。"""
    body = json.dumps({"code": "112", "message": "credits used up"})
    err = qoderwork._envelope_error({"body": body, "statusCodeValue": 429})
    assert err["code"] == 429
    assert err["message"] == "code=112 credits used up"


def test_envelope_error_extracts_nested_details_without_429_suffix():
    """非 429 的嵌套 details.error.message 也提取（不是只有 429 才丢原因）；
    details 是对象本体时同样认。"""
    for details in (json.dumps({"error": {"message": "entitlement expired"}}),
                    {"error": {"message": "entitlement expired"}}):
        body = json.dumps({"code": "403", "message": "forbidden", "details": details})
        err = qoderwork._envelope_error({"body": body, "statusCodeValue": 403})
        assert err["code"] == 403
        assert "entitlement expired" in err["message"]
        assert "Qoder replied HTTP" not in err["message"]   # 非 429 不加后缀


def test_static_model_map_covers_routed_names_and_stays_cnr_catalog_aligned():
    """静态表是动态映射为空时（进程重启后 fetch_models 未跑）的唯一屏障，
    缺项 = 上游 key 原样透传 = 静默不出帧。"""
    # 现网实际路由过的名字
    assert qoderwork._resolve_model_key("qwen3.8-flash") == "qfmodel"
    assert qoderwork._resolve_model_key("qwen3.8-max") == "qmodel_38max"
    # 官方 CN 目录（qoder2api-hub qoder_catalog_cn.json）里的每个上游 key
    # 都必须有静态名字能解析到，否则该模型在动态映射为空时必然透传失败。
    official_keys = {
        "auto", "qmodel_38max", "qfmodel", "qmodel_latest", "qmodel", "q37fmodel",
        "dmodel", "dfmodel", "gmodel", "gfmodel", "gm51model",
        "kmodel_latest", "kmodel", "mmodel",
    }
    covered = set(qoderwork._STATIC_MODEL_MAP.values())
    missing = official_keys - covered
    assert not missing, f"官方 CN 目录这些 key 无静态兜底：{sorted(missing)}"


def test_model_display_fields_uses_real_cosy_fields():
    """COSY model/list 无 description 字段，「其他信息」列只能用响应里真实存在的字段拼：
    倍率 = price_factor（此前只在 metadata 里，行顶层没有 → 前端读不到）、
    说明 = context_config 最大档 + is_reasoning/is_vl + is_free/is_new 标记。"""
    item = {
        "key": "ultimate", "display_name": "Ultimate", "enable": True,
        "is_vl": True, "is_reasoning": True, "is_free": False, "is_new": False,
        "context_config": {"1M": {"token_count": 1000000},
                           "200K": {"token_count": 200000, "is_default": True},
                           "400K": {"token_count": 400000}},
        "max_input_tokens": 1000000, "price_factor": 2.0,
    }
    max_ctx, _default = qoderwork._context_metadata(item)
    out = qoderwork._model_display_fields(item, item["display_name"], max_ctx)
    assert out["cost_multiplier"] == 2.0
    assert out["_model_name"] == "Ultimate"
    # 上下文取最大档（不是默认档），能力位思考+视觉都在
    assert out["_model_desc"] == "上下文 1M 思考·视觉"

    # 无思考、非免费新品：标记不硬塞；倍率 0.3 照实
    plain = {"key": "efficient", "display_name": "Efficient", "is_vl": True,
             "is_reasoning": False, "max_input_tokens": 200000, "price_factor": 0.3}
    max_ctx2, _ = qoderwork._context_metadata(plain)
    out2 = qoderwork._model_display_fields(plain, "Efficient", max_ctx2)
    assert out2["_model_desc"] == "上下文 200K 视觉"
    assert out2["cost_multiplier"] == 0.3

    # 免费 + 新品标记（实测 Cantus/Sonus 带 is_free/is_new）
    free_new = {"key": "cmodel", "display_name": "Cantus", "is_free": True, "is_new": True,
                "max_input_tokens": 200000, "price_factor": 0.0}
    mc3, _ = qoderwork._context_metadata(free_new)
    out3 = qoderwork._model_display_fields(free_new, "Cantus", mc3)
    assert "免费" in out3["_model_desc"] and "新品" in out3["_model_desc"]
    # 0 是合法倍率（免费档），不能当 falsy 丢掉
    assert out3["cost_multiplier"] == 0.0

    # price_factor 缺失 → 不塞倍率键（列留空，不臆造 1.0）
    bare = qoderwork._model_display_fields({"display_name": "X"}, "X", 0)
    assert "cost_multiplier" not in bare




def test_model_rate_reads_camel_case_and_promotions():
    """倍率回归（2026-12-04 用户报「qoder work 没有倍率了」）：照上游 rateOf 口径——
    驼峰 priceFactor 也认（旧实现只读蛇形 → 整列空）；活动价 0 按 before×discount 还原；
    original_price_factor 只作「原价」说明，不新增列。"""
    # 1) 只给驼峰：必须出倍率
    camel = {"display_name": "Ultimate", "priceFactor": 1.5, "max_input_tokens": 200000}
    mc, _ = qoderwork._context_metadata(camel)
    out = qoderwork._model_display_fields(camel, "Ultimate", mc)
    assert out["cost_multiplier"] == 1.5
    # 两个键都给：老服务端只认下划线展示键
    assert out["_cost_multiplier"] == 1.5
    assert "原价" not in out["_model_desc"]

    # 2) 活动价 0 + before 1.0 + 五折 → 0.5×（不是免费），说明带划线价
    promo = {"display_name": "Max", "price_factor": 0,
             "promotion": {"active": True, "before_promotion_price_factor": 1.0,
                           "discount_factor": 0.5},
             "max_input_tokens": 200000}
    mc2, _ = qoderwork._context_metadata(promo)
    out2 = qoderwork._model_display_fields(promo, "Max", mc2)
    assert out2["cost_multiplier"] == 0.5
    assert "原价 1×" in out2["_model_desc"]

    # 3) 限时免费：0× 且 original 0.1× → 倍率 0，说明里带原价
    free = {"display_name": "Qwen3.8-Flash", "price_factor": 0.0,
            "original_price_factor": 0.1, "max_input_tokens": 200000}
    mc3, _ = qoderwork._context_metadata(free)
    out3 = qoderwork._model_display_fields(free, "Qwen3.8-Flash", mc3)
    assert out3["cost_multiplier"] == 0.0
    assert "原价 0.1×" in out3["_model_desc"]

    # 4) 驼峰活动字段同样认
    camel_promo = {"display_name": "Kimi", "priceFactor": 0.2,
                   "promotion": {"active": True, "beforePromotionPriceFactor": 1.0},
                   "max_input_tokens": 200000}
    mc4, _ = qoderwork._context_metadata(camel_promo)
    out4 = qoderwork._model_display_fields(camel_promo, "Kimi", mc4)
    assert out4["cost_multiplier"] == 0.2
    assert "原价 1×" in out4["_model_desc"]


def test_qoderwork_declares_model_info_columns():
    """account_schema 必须声明 名称+说明+倍率 三列，管理端模型 tab 才渲染「其他信息」。"""
    schema = qoderwork.QoderWorkChannel.account_schema()
    cols = {c["key"]: c for c in schema.get("model_info_columns", [])}
    assert {"_model_name", "_model_desc", "cost_multiplier"} <= set(cols)
    assert cols["cost_multiplier"]["format"] == "multiplier"


# ==================== 单飞刷新（run_singleflight，2026-11-02 定版）====================


@pytest.fixture(autouse=True)
def _isolate_singleflight():
    """单飞在飞表按用例隔离（providers.singleflight 模块级存活，同账号用例会串）。"""
    from providers import singleflight as _sf
    _sf._INFLIGHT.clear()
    yield
    _sf._INFLIGHT.clear()


def _sf_provider(**over):
    """带持久化桩的 provider：记录 persist 调用，便于断言「谁落了库」。"""
    p = SimpleNamespace(
        PROVIDER_NAME="qoderwork-test", username="acct-sf",
        access_token="dt-old", refresh_token="drt-old", password="drt-old",
        access_token_expires_at_ms=0, pat="",
        uid="uid-sf", nickname="n",
        machine_id="m", machine_token="mt", machine_type="mty",
        proxy=None, persisted=[],
    )
    p.__dict__.update(over)

    async def _persist(fields):
        p.persisted.append(dict(fields))
        return True

    p.persist_account_fields = _persist
    return p


def test_concurrent_refresh_mints_once_and_shares_rotated_token(monkeypatch):
    """同账号两实例并发刷新 → 上游只打一次，两边拿到同一把轮换后的 dt/drt。"""
    import time as _time
    mints = {"n": 0}

    async def _fake_refresh_dt(p, refresh_token):
        mints["n"] += 1
        n = mints["n"]
        await asyncio.sleep(0)          # 真挂起点：不 sleep 两路协程不会交错
        await asyncio.sleep(0)
        p.access_token = f"dt-new-{n}"
        p.refresh_token = f"drt-new-{n}"
        p.access_token_expires_at_ms = int(_time.time() * 1000) + 86400_000
        return True

    monkeypatch.setattr(qoderwork, "_refresh_dt", _fake_refresh_dt)
    monkeypatch.setattr(qoderwork, "_ensure_machine_fields", lambda _p: False)

    # 两实例同账号：PROVIDER_NAME 缺省时 group 回落 "qoderwork"、ident 取 username，
    # 两边必须落在同一个单飞 key 上（username 一致）。
    p1 = _sf_provider()
    p2 = _sf_provider()

    async def both():
        return await asyncio.gather(
            qoderwork._ensure_dt(p1, persist=False, learn_expiry=True),
            qoderwork._ensure_dt(p2, persist=False, learn_expiry=True),
        )

    asyncio.run(both())
    assert mints["n"] == 1, f"并发刷新打了 {mints['n']} 次上游（drt rotating，第二次必作废）"
    assert p1.access_token == p2.access_token == "dt-new-1"
    assert p1.refresh_token == p2.refresh_token == "drt-new-1"


def test_stale_account_snapshot_never_overwrites_live_credentials(monkeypatch):
    """admin 快照是动作前旧值：work 必须实例优先，不能拿快照里的旧 drt 打上游。

    旧实现先 _apply_account_fields(p, account) 再刷 —— 快照里的 drt-old 会把内存里
    已轮换的 drt-live 覆盖掉，下一次刷新就烧作废票（审计残留口）。
    """
    import time as _time
    used: list = []

    async def _fake_refresh_dt(p, refresh_token):
        used.append(refresh_token)
        p.access_token = "dt-after"
        p.refresh_token = "drt-rotated"
        p.access_token_expires_at_ms = int(_time.time() * 1000) + 86400_000
        return True

    monkeypatch.setattr(qoderwork, "_refresh_dt", _fake_refresh_dt)
    monkeypatch.setattr(qoderwork, "_ensure_machine_fields", lambda _p: False)

    p = _sf_provider(access_token="dt-old", refresh_token="drt-live", password="drt-live")
    stale = {"access_token": "dt-stale", "refresh_token": "drt-stale", "uid": "uid-sf"}
    asyncio.run(qoderwork.QoderWorkChannel.refresh_token(p, stale))
    assert used == ["drt-live"], "必须用实例上的活凭据，不能用 admin 旧快照"
    assert p.refresh_token == "drt-rotated"


def test_runtime_refresh_persists_rotated_token(monkeypatch):
    """运行时自愈（_ensure_dt persist=True）必须自己落库：drt 每次轮换，
    轮换结果丢了下次就作废（账号失联）。"""
    import time as _time

    async def _fake_refresh_dt(p, refresh_token):
        p.access_token = "dt-persist"
        p.refresh_token = "drt-persist"
        p.access_token_expires_at_ms = int(_time.time() * 1000) + 86400_000
        return True

    monkeypatch.setattr(qoderwork, "_refresh_dt", _fake_refresh_dt)
    monkeypatch.setattr(qoderwork, "_ensure_machine_fields", lambda _p: False)

    p = _sf_provider()
    asyncio.run(qoderwork._ensure_dt(p, persist=True, learn_expiry=True))
    assert p.persisted and p.persisted[-1]["refresh_token"] == "drt-persist"
    assert p.persisted[-1]["password"] == "drt-persist"


def test_refresh_token_hook_persists_nothing(monkeypatch):
    """refresh_token 钩子 = admin 路径：persist=False（落库由 admin 窄写返回值）。"""
    import time as _time

    async def _fake_refresh_dt(p, refresh_token):
        p.access_token = "dt-hook"
        p.refresh_token = "drt-hook"
        p.access_token_expires_at_ms = int(_time.time() * 1000) + 86400_000
        return True

    monkeypatch.setattr(qoderwork, "_refresh_dt", _fake_refresh_dt)
    monkeypatch.setattr(qoderwork, "_ensure_machine_fields", lambda _p: False)

    p = _sf_provider()
    out = asyncio.run(qoderwork.QoderWorkChannel.refresh_token(p, {}))
    assert out["access_token"] == "dt-hook" and out["refresh_token"] == "drt-hook"
    assert p.persisted == []


def test_pat_mode_two_level_refresh_stays_inside_work(monkeypatch):
    """PAT 模式两级续期保留在 work 内：job refresh 成功即止；死透才 re-exchange PAT。"""
    import time as _time
    calls = {"job": 0, "exchange": 0}

    async def _job_ok(p, refresh_token):
        calls["job"] += 1
        p.access_token = "jt-new"
        p.refresh_token = "jrt-new"
        p.access_token_expires_at_ms = int(_time.time() * 1000) + 86400_000
        return True

    async def _job_dead(p, refresh_token):
        calls["job"] += 1
        return False

    async def _exchange(p, pat):
        calls["exchange"] += 1
        p.access_token = "jt-from-pat"
        p.refresh_token = "jrt-from-pat"
        p.access_token_expires_at_ms = int(_time.time() * 1000) + 86400_000
        return True

    monkeypatch.setattr(qoderwork, "_ensure_machine_fields", lambda _p: False)

    p = _sf_provider(pat="pt-abc", access_token="jt-old", refresh_token="jrt-old")
    monkeypatch.setattr(qoderwork, "_refresh_job_token", _job_ok)
    monkeypatch.setattr(qoderwork, "_exchange_pat", _exchange)
    asyncio.run(qoderwork._ensure_dt(p, persist=False, force=True))
    assert calls == {"job": 1, "exchange": 0}
    assert p.access_token == "jt-new"

    calls.update(job=0, exchange=0)
    p2 = _sf_provider(pat="pt-abc", access_token="jt-old", refresh_token="jrt-dead")
    monkeypatch.setattr(qoderwork, "_refresh_job_token", _job_dead)
    asyncio.run(qoderwork._ensure_dt(p2, persist=False, force=True))
    assert calls == {"job": 1, "exchange": 1}      # job refresh 死透 → re-exchange PAT
    assert p2.access_token == "jt-from-pat"


# ==================== magpie 0.2.63 对齐（2026-11-08）====================

def test_output_cap_priority_learned_listing_hardcoded():
    """上限来源优先级：learned（上游亲口说的）> 目录条目 max_output_tokens > 硬表。"""
    qoderwork._LEARNED_CAPS.clear()
    assert qoderwork._output_cap("lmodel") == 131072                  # 硬表
    assert qoderwork._output_cap("nmodel") == 0                       # 未知 = 不设限
    assert qoderwork._output_cap("nmodel", {"max_output_tokens": 65536}) == 65536
    qoderwork._LEARNED_CAPS["nmodel"] = 32768
    assert qoderwork._output_cap("nmodel", {"max_output_tokens": 65536}) == 32768  # learned 优先
    qoderwork._LEARNED_CAPS.clear()


def test_hold_max_tokens_never_raises():
    """客户端要得低就按要的发（绝不抬高）；没给/非法 = 不发 max_tokens。"""
    assert qoderwork._hold_max_tokens("lmodel", 384000, 131072) == 131072
    assert qoderwork._hold_max_tokens("lmodel", 8000, 131072) == 8000
    assert qoderwork._hold_max_tokens("lmodel", 131072, 131072) == 131072
    assert qoderwork._hold_max_tokens("lmodel", None, 131072) is None
    assert qoderwork._hold_max_tokens("x", "abc", 0) is None
    assert qoderwork._hold_max_tokens("x", 5000, 0) == 5000           # 无上限按要的发


def test_agent_body_max_tokens_clamped_and_omitted():
    """0.2.63 #822：客户端给了 max_tokens 才发 parameters.max_tokens，且永不超上限。"""
    messages = [{"role": "user", "content": "hi"}]
    # lmodel：DeepSeek 尺寸的 384K 压到 131072
    body = qoderwork._build_agent_body("lmodel", messages, None, max_tokens=384000)
    assert body["parameters"]["max_tokens"] == 131072
    # 要得低按要的发
    body = qoderwork._build_agent_body("lmodel", messages, None, max_tokens=8000)
    assert body["parameters"]["max_tokens"] == 8000
    # 没给 max_tokens 且不开思考 → 不发 parameters
    body = qoderwork._build_agent_body("lmodel", messages, None)
    assert "parameters" not in body
    # 开思考 + max_tokens 共存
    body = qoderwork._build_agent_body("lmodel", messages, None,
                                       reasoning_effort="high", max_tokens=999999)
    assert body["parameters"]["enable_thinking"] is True
    assert body["parameters"]["reasoning_effort"] == "xhigh"
    assert body["parameters"]["max_tokens"] == 131072


def test_maybe_learn_cap_reads_qoder_range_words():
    """"Range of max_tokens should be [1, N]" → 学上限 N（进程内记忆，下次直接发 N）。"""
    qoderwork._LEARNED_CAPS.clear()
    hi = qoderwork._maybe_learn_cap(
        "nmodel", 'Error in upstream response: Range of max_tokens should be [1, 131072]')
    assert hi == 131072
    assert qoderwork._LEARNED_CAPS["nmodel"] == 131072
    # 别的文案不学
    assert qoderwork._maybe_learn_cap("nmodel", "Error in upstream response") == 0
    qoderwork._LEARNED_CAPS.clear()


def test_maybe_learn_cap_shape_in_http_and_stream():
    """该拒绝可能出现在 HTTP body 或 SSE 信封 body 里——两种形态都认得。"""
    RANGE = "Range of max_tokens should be [1, 65536]"
    http_text = json.dumps({"message": "Error in upstream response",
                            "details": json.dumps({"error": {"message": RANGE}})})
    assert qoderwork._maybe_learn_cap("xmodel", http_text) == 65536
    envelope = {"body": json.dumps({"message": "Error in upstream response",
                                    "details": {"error": {"message": RANGE}}}),
                "statusCodeValue": 400}
    err = qoderwork._envelope_error(envelope)
    assert qoderwork._maybe_learn_cap("xmodel", err["message"]) == 65536


# ==================== 排队等待（magpie #807，10605）====================

def test_queue_state_digs_nested_shapes():
    """10605 的 body/状态回复各形态都能读出排队状态（对象/JSON 串/嵌套一层）。"""
    state = {"isQueued": True, "modelKey": "dfmodel", "queueType": "p3",
             "retryAfterSeconds": 30, "serviceAvailable": True, "queueCount": 3,
             "subCode": "RESOURCE_LIMIT"}
    assert qoderwork._queue_state(state) == state
    assert qoderwork._queue_state(json.dumps(state)) == state
    assert qoderwork._queue_state({"data": json.dumps(state)}) == state
    assert qoderwork._queue_state({"result": {"body": json.dumps(state)}}) == state
    assert qoderwork._queue_state("not json") is None
    assert qoderwork._queue_state({"hello": 1}) is None
    # "true"/"false" 字符串也认
    assert qoderwork._queue_state({"isQueued": "true"})["isQueued"] is True
    # subCode 明细分型（0.2.71 #1220）：字符串原样收、缺失给 None
    assert qoderwork._queue_state({"isQueued": True, "subCode": "RESOURCE_LIMIT"})["subCode"] == "RESOURCE_LIMIT"
    assert qoderwork._queue_state({"isQueued": True})["subCode"] is None


def test_is_queue_refusal_http_shapes():
    """HTTP 403/401 + 10605 → 状态对象；外层 HTTP/message 包装也解；真实鉴权/额度码不误判。"""
    q = {"isQueued": True, "retryAfterSeconds": 30}
    body = json.dumps({"code": "10605", "message": json.dumps(q)})
    st = qoderwork._is_queue_refusal(403, body)
    assert st and st["isQueued"] is True and st["retryAfterSeconds"] == 30
    # #167 外层包装
    wrapped = json.dumps({"code": "403", "message": body})
    assert qoderwork._is_queue_refusal(403, wrapped)["isQueued"] is True
    # 顶层直接 10605（message 非排队态）
    top = json.dumps({"code": "10605", "message": "Qoder is busy"})
    assert qoderwork._is_queue_refusal(403, top) == {} or qoderwork._is_queue_refusal(403, top) is not None
    # 真实额度码绝不误判为排队
    assert qoderwork._is_queue_refusal(403, json.dumps({"code": "112", "message": "credits"})) is None
    assert qoderwork._is_queue_refusal(500, body) is None            # 状态不在三态内


def test_envelope_error_flags_queue_for_stream_layer():
    """200-SSE 信封里的 10605：_envelope_error 打 ``_queue`` 标记（不进错误面），
    交给流式层等队列重发。"""
    q = {"isQueued": True, "modelKey": "dfmodel", "retryAfterSeconds": 30}
    envelope = {"body": json.dumps({"code": "10605", "message": json.dumps(q)}),
                "statusCodeValue": 403}
    err = qoderwork._envelope_error(envelope)
    assert "_queue" in err
    assert err["_queue"]["isQueued"] is True and err["_queue"]["modelKey"] == "dfmodel"
    frames = qoderwork._iter_nested_chunk_frames(
        "data:" + json.dumps(envelope) + "\n\n")
    assert len(frames) == 1 and "_upstream_error" in frames[0]
    assert "_queue" in frames[0]["_upstream_error"]
    # 非排队码不带标记
    plain = qoderwork._envelope_error({"body": json.dumps({"code": "112", "message": "x"}),
                                       "statusCodeValue": 403})
    assert "_queue" not in plain


def test_queue_pause_seconds_clamped():
    """retryAfterSeconds 夹在 0.5..30s；没说 30s。"""
    assert qoderwork._queue_pause_seconds({"retryAfterSeconds": 0.2}) == 0.5
    assert qoderwork._queue_pause_seconds({"retryAfterSeconds": 90}) == 30.0
    assert qoderwork._queue_pause_seconds({"retryAfterSeconds": 5}) == 5.0
    assert qoderwork._queue_pause_seconds({}) == 30.0
    assert qoderwork._queue_pause_seconds(None) == 30.0


def test_agent_body_request_set_id_reused_for_queue_retry():
    """排队重发 = 同一 request_set_id、新 request_id/chat_record_id（官方重发形态）。"""
    messages = [{"role": "user", "content": "hi"}]
    body = qoderwork._build_agent_body("dfmodel", messages, None, request_set_id="set-1")
    assert body["request_set_id"] == "set-1"
    # 模拟 _queue_hold_stream 的重装（直接复用其内部逻辑形态）
    old_req = body["request_id"]
    body["request_id"] = "new-req"
    body["chat_record_id"] = "new-req"
    assert body["request_set_id"] == "set-1" and body["request_id"] != old_req

def _stream_provider(monkeypatch, *, sse_buckets, status_gets):
    """stream_chat 全链路桩：send_sse_request 按「第几次 POST」回不同 SSE/HTTP；
    queue/status 的 GET 按「第几次」回状态。"""
    p = SimpleNamespace(
        access_token="dt-t", refresh_token="drt-t", password="drt-t", uid="u1",
        nickname="n", machine_id="m", machine_token="mt", machine_type="mtp",
        base_url="https://gateway.qoder.com.cn", proxy=None,
        redis_prefix="q:test",
        tools_for_payload=lambda tools: tools or [],
        _make_session=lambda *a, **k: None,
    )
    posts = []
    gets = []

    async def fake_sse(method, url, headers, **kw):
        posts.append(url)
        bucket = sse_buckets[min(len(posts) - 1, len(sse_buckets) - 1)]
        if isinstance(bucket, Exception):
            raise bucket
        for line in bucket:
            yield line

    async def fake_ensure_dt(pp, **kw):
        return True

    monkeypatch.setattr(qoderwork, "_ensure_dt", fake_ensure_dt)
    monkeypatch.setattr(qoderwork, "_fetch_userinfo", _noop_async)
    monkeypatch.setattr(qoderwork, "_ensure_machine_fields", lambda _p: False)
    monkeypatch.setattr(p, "send_sse_request", fake_sse, raising=False)

    async def fake_status(pp, model_key, request_set_id, request_id, session_id, state):
        gets.append(request_set_id)
        if not status_gets:
            return {"isQueued": False, "retryAfterSeconds": 0}
        item = status_gets[min(len(gets) - 1, len(status_gets) - 1)]
        return item

    monkeypatch.setattr(qoderwork, "_queue_status_once", fake_status)
    return p, posts, gets


async def _noop_async(*a, **k):
    return None


def _sse_line(inner, status_value=200):
    body = inner if isinstance(inner, str) else json.dumps(inner)
    return "data:" + json.dumps({"body": body, "statusCodeValue": status_value}) + "\n\n"


def _fast_sleep(monkeypatch):
    real_sleep = asyncio.sleep

    async def fast_sleep(seconds, *a, **k):
        await real_sleep(0)
    monkeypatch.setattr(qoderwork.asyncio, "sleep", fast_sleep)


def test_stream_chat_queue_waits_then_resends(monkeypatch):
    """10605 排队（HTTP 403 面）：等状态说放行 → 重发 → 200 出正文；等待期发过
    SSE 注释（客户端保活），账号不被冻。"""
    q = {"isQueued": True, "modelKey": "dfmodel", "retryAfterSeconds": 30}
    from fastapi import HTTPException as _HE
    refused = _HE(status_code=403, detail=json.dumps({"code": "10605", "message": json.dumps(q)}))
    ok_stream = [
        _sse_line({"choices": [{"delta": {"content": "hello"}}]}),
        _sse_line({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
        _sse_line("[DONE]"),
    ]
    p, posts, gets = _stream_provider(
        monkeypatch,
        sse_buckets=[refused, ok_stream],
        status_gets=[{"isQueued": True, "retryAfterSeconds": 30},
                     {"isQueued": False, "retryAfterSeconds": 0}])
    _fast_sleep(monkeypatch)

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "hi"}],
            client_session_id="s1")]

    frames = asyncio.run(collect())
    # 两次 POST（首次被拒 + 重发）
    assert len(posts) == 2
    # 等待期发过 ": queued" 注释（保活）
    comments = [f for f in frames if isinstance(f, str) and f.startswith(":")]
    assert comments, f"等待期应发 SSE 注释保活客户端，frames={frames[:6]}"
    # 有正文帧
    assert any(isinstance(f, dict) and f.get("content") == "hello" for f in frames)
    # 状态接口问过两次
    assert len(gets) == 2


def test_stream_chat_queue_resend_carries_same_request_set_id(monkeypatch):
    """重发的 body 沿用同一 request_set_id、新 request_id/chat_record_id（官方重发形态）。"""
    q = {"isQueued": True, "retryAfterSeconds": 30}
    from fastapi import HTTPException as _HE
    refused = _HE(status_code=403, detail=json.dumps({"code": "10605", "message": json.dumps(q)}))
    ok_stream = [
        _sse_line({"choices": [{"delta": {"content": "ok"}}]}),
        _sse_line("[DONE]"),
    ]
    p, posts, gets = _stream_provider(
        monkeypatch,
        sse_buckets=[refused, ok_stream],
        status_gets=[{"isQueued": False, "retryAfterSeconds": 0}])
    sent_bodies = []
    orig_sse = p.send_sse_request

    async def sse_capture(method, url, headers, **kw):
        sent_bodies.append(qoderwork._qoder_decode(kw["data"].decode()).decode("utf-8"))
        async for line in orig_sse(method, url, headers, **kw):
            yield line
    monkeypatch.setattr(p, "send_sse_request", sse_capture, raising=False)
    _fast_sleep(monkeypatch)

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "hi"}])]

    frames = asyncio.run(collect())
    assert len(sent_bodies) == 2
    first = json.loads(sent_bodies[0])
    second = json.loads(sent_bodies[1])
    assert second["request_set_id"] == first["request_set_id"]     # 同一 task
    assert second["request_id"] != first["request_id"]             # 新 request
    assert second["chat_record_id"] != first["chat_record_id"]
    assert any(isinstance(f, dict) and f.get("content") == "ok" for f in frames)


def test_stream_chat_max_tokens_clamped_and_learned_retry(monkeypatch):
    """0.2.63：lmodel 的 384K 预算首发即压 131072（不浪费一次拒绝）；未知模型
    xmodel 被 Qoder 亲口拒绝时（Range of max_tokens should be [1, N]）学下 N、
    压到 N 重发一次；learned 生效后该模型后续请求首发即 N。"""
    from fastapi import HTTPException as _HE
    qoderwork._LEARNED_CAPS.clear()
    ok_stream = [
        _sse_line({"choices": [{"delta": {"content": "done"}}]}),
        _sse_line("[DONE]"),
    ]
    sent_bodies = []

    def _make_provider(cap):
        """cap = 该桩模型接受的最大 max_tokens；超了按 Qoder 原话 400 拒绝。"""
        p = SimpleNamespace(
            access_token="dt-t", refresh_token="drt-t", password="drt-t", uid="u1",
            nickname="n", machine_id="m", machine_token="mt", machine_type="mtp",
            base_url="https://gateway.qoder.com.cn", proxy=None,
            redis_prefix="q:test",
            tools_for_payload=lambda tools: tools or [],
            _make_session=lambda *a, **k: None,
        )
        monkeypatch.setattr(qoderwork, "_ensure_dt", _noop_async)
        monkeypatch.setattr(qoderwork, "_fetch_userinfo", _noop_async)
        monkeypatch.setattr(qoderwork, "_ensure_machine_fields", lambda _p: False)

        async def sse(method, url, headers, **kw):
            body = json.loads(qoderwork._qoder_decode(kw["data"].decode()).decode("utf-8"))
            sent_bodies.append(json.dumps(body, ensure_ascii=False))
            if body.get("parameters", {}).get("max_tokens", 0) > cap:
                raise _HE(status_code=400,
                          detail="Error in upstream response: "
                                 f"Range of max_tokens should be [1, {cap}]")
            for line in ok_stream:
                yield line
        monkeypatch.setattr(p, "send_sse_request", sse, raising=False)
        return p

    async def collect(pp, model):
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            pp, model, [{"role": "user", "content": "hi"}], max_tokens=384000)]

    # lmodel 硬表：首发即 131072，桩（cap=131072）直接接受 → 1 次 POST
    p = _make_provider(131072)
    frames = asyncio.run(collect(p, "lmodel"))
    assert len(sent_bodies) == 1, sent_bodies
    assert json.loads(sent_bodies[0])["parameters"]["max_tokens"] == 131072
    assert any(isinstance(f, dict) and f.get("content") == "done" for f in frames)

    # 未知 key xmodel：首发 384000 被拒（cap=65536）→ 从拒绝原话学 65536 → 重发 → 接受
    sent_bodies.clear()
    p2 = _make_provider(65536)

    async def collect_x(pp):
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            pp, "xmodel", [{"role": "user", "content": "hi"}], max_tokens=384000)]

    frames = asyncio.run(collect_x(p2))
    assert len(sent_bodies) == 2, sent_bodies
    assert json.loads(sent_bodies[0])["parameters"]["max_tokens"] == 384000
    assert json.loads(sent_bodies[1])["parameters"]["max_tokens"] == 65536
    assert qoderwork._LEARNED_CAPS["xmodel"] == 65536
    # learned 生效：下次请求首发即 65536
    sent_bodies.clear()
    frames = asyncio.run(collect_x(p2))
    assert len(sent_bodies) == 1
    assert json.loads(sent_bodies[0])["parameters"]["max_tokens"] == 65536
    qoderwork._LEARNED_CAPS.clear()


def test_stream_chat_queue_in_envelope_resends(monkeypatch):
    """200-SSE 信封里的 10605（statusCodeValue=403 + body 10605）：等队列放行 →
    在同一连接废弃后重发 → 出正文。等待期发过保活注释。"""
    q = {"isQueued": True, "modelKey": "dfmodel", "retryAfterSeconds": 30}
    refused_stream = [
        "data:" + json.dumps({"body": json.dumps({"code": "10605", "message": json.dumps(q)}),
                              "statusCodeValue": 403}) + "\n\n",
        # Qoder 对 10605 会保持流开着（magpie：refused call's stream is closed by us）
        ": keepalive\n\n",
    ]
    ok_stream = [
        _sse_line({"choices": [{"delta": {"content": "ok"}}]}),
        _sse_line("[DONE]"),
    ]
    p = SimpleNamespace(
        access_token="dt-t", refresh_token="drt-t", password="drt-t", uid="u1",
        nickname="n", machine_id="m", machine_token="mt", machine_type="mtp",
        base_url="https://gateway.qoder.com.cn", proxy=None,
        redis_prefix="q:test",
        tools_for_payload=lambda tools: tools or [],
        _make_session=lambda *a, **k: None,
    )
    monkeypatch.setattr(qoderwork, "_ensure_dt", _noop_async)
    monkeypatch.setattr(qoderwork, "_fetch_userinfo", _noop_async)
    monkeypatch.setattr(qoderwork, "_ensure_machine_fields", lambda _p: False)
    posts = []

    async def sse(method, url, headers, **kw):
        posts.append(url)
        bucket = refused_stream if len(posts) == 1 else ok_stream
        for line in bucket:
            yield line
    monkeypatch.setattr(p, "send_sse_request", sse, raising=False)

    status_calls = []

    async def fake_status(pp, model_key, request_set_id, request_id, session_id, state):
        status_calls.append(request_set_id)
        if len(status_calls) == 1:
            return {"isQueued": True, "retryAfterSeconds": 30}
        return {"isQueued": False, "retryAfterSeconds": 0}
    monkeypatch.setattr(qoderwork, "_queue_status_once", fake_status)
    _fast_sleep(monkeypatch)

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "hi"}])]

    frames = asyncio.run(collect())
    assert len(posts) == 2
    assert len(status_calls) == 2
    assert any(isinstance(f, str) and f.startswith(":") for f in frames)
    assert any(isinstance(f, dict) and f.get("content") == "ok" for f in frames)


# ==================== 裸 {"tool_calls": [...]} 文本恢复（magpie plugins#1113）====================

def test_json_calls_full_tool_calls_array_becomes_calls():
    """裸 tool_calls 完整转 calls：行首 + 严格 {"tool_calls" 开头、arguments 字符串
    能再 parse → 全部转成重编好的调用（index 从 0 递增、id 补 call_ 前缀）。"""
    text = ('{"tool_calls": ['
            '{"id": "up-1", "type": "function", '
            '"function": {"name": " Bash ", "arguments": "{\\"command\\": \\"ls\\"}"}}, '
            '{"function": {"name": "Read", "arguments": {"path": "a.py"}}}]}')
    out = qoderwork._recover_qoder_json_calls(text)
    assert isinstance(out, tuple)
    _prefix, calls, _suffix = out
    assert len(calls) == 2
    assert calls[0]["index"] == 0 and calls[1]["index"] == 1
    assert calls[0]["id"].startswith("call_") and calls[1]["id"].startswith("call_")
    assert calls[0]["id"] != calls[1]["id"]
    assert calls[0]["function"]["name"] == "Bash"          # name trim
    assert json.loads(calls[0]["function"]["arguments"]) == {"command": "ls"}
    assert calls[1]["function"]["name"] == "Read"
    # 上游包装层形态（e.function ?? e）：顶层 name/arguments 的条目也认
    flat = '{"tool_calls": [{"name": "Bash", "arguments": {"command": "x"}}]}'
    out2 = qoderwork._recover_qoder_json_calls(flat)
    assert isinstance(out2, tuple) and out2[1][0]["function"]["name"] == "Bash"


def test_json_calls_empty_array_falls_back_to_text():
    """空数组 → None 哨兵（回退正文），上游 jsonCalls 的 null 语义；缺键/非 dict 同。"""
    assert qoderwork._recover_qoder_json_calls('{"tool_calls": []}') is None
    assert qoderwork._recover_qoder_json_calls('{"other": 1}') is None


def test_json_calls_unreadable_raises_not_sent_as_content():
    """语法错 / 截断 / 无 name / arguments 坏 → "unreadable" 哨兵（stream_chat 抛 502），
    绝不当正文发出去。"""
    # JSON 语法错（缺右括号）
    assert qoderwork._recover_qoder_json_calls(
        '{"tool_calls": [{"function": {"name": "Bash", "arguments": {"command": "ls"}}}]'
    ) == "unreadable"
    # 流尽截断：对象没配平闭合
    assert qoderwork._recover_qoder_json_calls(
        '{"tool_calls": [{"function": {"name": "Bash", "arg'
    ) == "unreadable"
    # arguments 字符串无法再 parse
    assert qoderwork._recover_qoder_json_calls(
        '{"tool_calls": [{"function": {"name": "Bash", "arguments": "{not json}"}}]}'
    ) == "unreadable"
    # name trim 后为空
    assert qoderwork._recover_qoder_json_calls(
        '{"tool_calls": [{"function": {"name": "  ", "arguments": {}}}]}'
    ) == "unreadable"
    # arguments 非对象（数组也算坏，与上游同口径）
    assert qoderwork._recover_qoder_json_calls(
        '{"tool_calls": [{"function": {"name": "Bash", "arguments": [1]}}]}'
    ) == "unreadable"


def test_json_calls_prose_or_fenced_stays_text():
    """散文里提到 / 围栏里的 {"tool_calls" 不是调用（quoted 判据）：
    非行首开头、或在代码围栏内 → None 回退正文。"""
    # 不在行首（前面有文字）
    assert qoderwork._recover_qoder_json_calls(
        'Example: {"tool_calls": [{"name": "Bash", "arguments": {}}]}'
    ) is None
    # 代码围栏里（``` 奇数）
    fenced = "```json\n" + '{"tool_calls": [{"name": "Bash", "arguments": {}}]}' + "\n```"
    assert qoderwork._recover_qoder_json_calls(fenced) is None
    # 纯散文不含 key
    assert qoderwork._recover_qoder_json_calls("just answer the question") is None
    # 空串
    assert qoderwork._recover_qoder_json_calls("") is None


def test_json_calls_prefix_and_suffix_carried():
    """块前/块后正文随恢复结果带回（上游 feed：块前先发、块后回灌）。"""
    text = "先说话。\n" + '{"tool_calls": [{"name": "Bash", "arguments": {}}]}' + "\n后记"
    out = qoderwork._recover_qoder_json_calls(text)
    assert isinstance(out, tuple)
    prefix, calls, suffix = out
    assert prefix.strip() == "先说话。"
    assert len(calls) == 1
    assert suffix.strip() == "后记"


def test_json_end_at_survives_escaped_braces_and_quotes():
    """配平器字符串感知（对齐上游 jsonEnd）：转义的 ``}{[``、``\\"`` 不破深度计数
    （回归：for 循环下标跳不过转义字符，曾把字符串内 ``"`` 当闭合）。"""
    assert qoderwork._json_end_at('{"a": "b}c"}') == 12
    assert qoderwork._json_end_at('{"a": "esc\\"quoted"}') == 20
    tricky = '{"tool_calls": [{"name":"Bash","arguments":{"s":"}{["}}]}'
    assert qoderwork._json_end_at(tricky) == len(tricky)
    out = qoderwork._recover_qoder_json_calls(tricky)
    assert isinstance(out, tuple)
    assert out[1][0]["function"]["arguments"] == '{"s": "}{["}'


def test_stream_chat_recovers_bare_json_tool_calls(monkeypatch):
    """端到端：tools 请求收尾撞上裸 {"tool_calls":[...]} → 转真调用帧 + finish_reason
    tool_calls，正文不出（不该把调用当散文发）。"""
    ok_stream = [
        _sse_line({"choices": [{"delta": {"content": '{"tool_calls": [{"na'}}]}),
        _sse_line({"choices": [{"delta": {"content":
            'me": "Bash", "arguments": {"command": "ls"}}]}}'}}]}),
        _sse_line({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
        _sse_line("[DONE]"),
    ]
    p, posts, _gets = _stream_provider(monkeypatch, sse_buckets=[ok_stream], status_gets=[])
    tools = [{"type": "function", "function": {"name": "Bash", "parameters": {
        "type": "object", "properties": {"command": {"type": "string"}}}}}]

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "hi"}], tools=tools)]

    frames = asyncio.run(collect())
    call_frames = [f for f in frames if isinstance(f, dict) and f.get("tool_calls")]
    assert len(call_frames) == 1, frames
    call = call_frames[0]["tool_calls"][0]
    assert call["function"]["name"] == "Bash"
    assert json.loads(call["function"]["arguments"]) == {"command": "ls"}
    assert call["id"].startswith("call_")
    finish = [f for f in frames if isinstance(f, dict) and "finish_reason" in f]
    assert any(f["finish_reason"] == "tool_calls" for f in finish)
    # 正文帧不能有调用 JSON 残留
    contents = "".join(f.get("content", "") for f in frames if isinstance(f, dict))
    assert '"tool_calls"' not in contents


def test_stream_chat_unreadable_json_call_raises_502(monkeypatch):
    """端到端：截断的裸 tool_calls（JSON 没配平）→ UpstreamTransient 502，
    正文一帧不发。"""
    from providers.base import UpstreamTransient as _UT
    ok_stream = [
        _sse_line({"choices": [{"delta": {"content": '{"tool_calls": [{"name": "Bash"'}}]}),
        _sse_line({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
        _sse_line("[DONE]"),
    ]
    p, _posts, _gets = _stream_provider(monkeypatch, sse_buckets=[ok_stream], status_gets=[])
    tools = [{"type": "function", "function": {"name": "Bash", "parameters": {
        "type": "object", "properties": {"command": {"type": "string"}}}}}]

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "hi"}], tools=tools)]

    with pytest.raises(_UT) as excinfo:
        asyncio.run(collect())
    assert excinfo.value.status_code == 502


def test_stream_chat_same_index_dual_ids_renumbered(monkeypatch):
    """同 index 双 id 重编（plugins#930）：upstream index 0 上先后出现两个不同 id →
    第二个调用重编为递增 index 1；后续无 id 分片跟最新 call（index 1）。"""
    ok_stream = [
        # 第一个调用：index 0, id A, name+首段 arguments
        _sse_line({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "id-a", "type": "function",
             "function": {"name": "Bash", "arguments": "{\"a\":"}}]}}]}),
        # 同 index 0 的新 id B：新调用，必须重编为 index 1
        _sse_line({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "id-b", "type": "function",
             "function": {"name": "Read", "arguments": "{\"path\":"}}]}}]}),
        # 无 id 分片：跟最新 call（index 1 的 Read）
        _sse_line({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "type": "function",
             "function": {"arguments": "\"a.py\"}"}}]}}]}),
        _sse_line({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}),
        _sse_line("[DONE]"),
    ]
    p, _posts, _gets = _stream_provider(monkeypatch, sse_buckets=[ok_stream], status_gets=[])
    tools = [{"type": "function", "function": {"name": n, "parameters": {}}}
             for n in ("Bash", "Read")]

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "hi"}], tools=tools)]

    frames = asyncio.run(collect())
    emitted = []
    for f in frames:
        if isinstance(f, dict) and f.get("tool_calls"):
            emitted.extend(f["tool_calls"])
    assert len(emitted) == 3, frames
    assert emitted[0]["index"] == 0 and emitted[0]["id"] == "id-a"
    assert emitted[1]["index"] == 1 and emitted[1]["id"] == "id-b"   # 重编递增
    assert emitted[2]["index"] == 1 and "id" not in emitted[2]       # 无 id 分片跟最新
    assert emitted[1]["function"]["name"] == "Read"


def test_stream_chat_same_id_at_same_index_keeps_open_call(monkeypatch):
    """同 index 同 id 的后续分片 = 正在进行的调用，沿用已编序号（不重编）。"""
    ok_stream = [
        _sse_line({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "id-a", "type": "function",
             "function": {"name": "Bash", "arguments": "{\"a\":"}}]}}]}),
        _sse_line({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "id-a", "type": "function",
             "function": {"arguments": "1}"}}]}}]}),
        _sse_line({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}),
        _sse_line("[DONE]"),
    ]
    p, _posts, _gets = _stream_provider(monkeypatch, sse_buckets=[ok_stream], status_gets=[])
    tools = [{"type": "function", "function": {"name": "Bash", "parameters": {}}}]

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "hi"}], tools=tools)]

    frames = asyncio.run(collect())
    emitted = [tc for f in frames if isinstance(f, dict) and f.get("tool_calls")
               for tc in f["tool_calls"]]
    assert len(emitted) == 2
    assert emitted[0]["index"] == 0 and emitted[1]["index"] == 0   # 同一调用继续
    assert emitted[1]["id"] == "id-a"


def test_stream_chat_native_tools_without_tools_kwarg_untouched(monkeypatch):
    """没带 tools 的请求：原生 tool_calls 帧原样透传（恢复器不跑）。"""
    tc = {"index": 0, "id": "up-x", "type": "function",
          "function": {"name": "Anything", "arguments": "{}"}}
    ok_stream = [
        _sse_line({"choices": [{"delta": {"tool_calls": [tc]}}]}),
        _sse_line({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}),
        _sse_line("[DONE]"),
    ]
    p, _posts, _gets = _stream_provider(monkeypatch, sse_buckets=[ok_stream], status_gets=[])

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "hi"}])]

    frames = asyncio.run(collect())
    emitted = [c for f in frames if isinstance(f, dict) and f.get("tool_calls")
               for c in f["tool_calls"]]
    assert emitted == [tc]     # 原样，index/id 没被改


# ==================== off 模型 429（magpie plugins#880，:3716-3735）====================

def test_fetch_models_collects_off_keys(monkeypatch):
    """fetch_models：有 key 但 enable 非 true → 进 off 集合（模块级），enable 模型照常出。"""
    qoderwork._MODEL_OFF_KEYS.clear()
    qoderwork._DYNAMIC_MODEL_MAP.clear()
    p = _sf_provider()
    p.base_url = "https://gateway.qoder.com.cn"
    listing = {
        "chat": [
            {"key": "dfmodel", "display_name": "DeepSeek V4 Flash", "enable": True},
            {"key": "lmodel", "display_name": "Ultimate", "enable": False},   # off
            {"key": "qfmodel", "display_name": "Qwen3.8 Flash", "enable": True},
            {"key": "nomodel", "display_name": "Off By Flag", "enable": False},
        ],
    }

    class _Resp:
        status = 200
        async def text(self):
            return json.dumps(listing)
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False

    class _Session:
        def __init__(self, *a, **k):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        def get(self, *a, **k):
            return _Resp()

    def fake_session(*a, **k):
        return _Session()

    monkeypatch.setattr(qoderwork, "_ensure_dt", _noop_async)
    monkeypatch.setattr(qoderwork, "_ensure_machine_fields", lambda _p: False)
    monkeypatch.setattr(qoderwork, "_cosy_headers",
                        lambda pp, *, body, url, sse, model_key="": {})
    monkeypatch.setattr(p, "_make_session", fake_session, raising=False)

    models = asyncio.run(qoderwork.QoderWorkChannel.fetch_models(p))
    ids = {m["id"] for m in models}
    assert "deepseek-v4-flash" in ids and "qwen3.8-flash" in ids
    assert "ultimate" not in ids
    assert qoderwork._MODEL_OFF_KEYS == {"lmodel", "nomodel"}
    qoderwork._MODEL_OFF_KEYS.clear()
    qoderwork._DYNAMIC_MODEL_MAP.clear()


def test_stream_chat_off_model_with_exhausted_quota_raises_429(monkeypatch):
    """off 且额度耗尽（quota_exceeded）→ QuotaExhausted 429，文案带 quota_text；
    不发任何出站请求（POST 次数为 0）。"""
    from providers.base import QuotaExhausted as _QE
    qoderwork._MODEL_OFF_KEYS.clear()
    qoderwork._MODEL_OFF_KEYS.add("dfmodel")
    p, posts, _gets = _stream_provider(monkeypatch, sse_buckets=[], status_gets=[])

    async def fake_quota(pp):
        pp.quota_exceeded = True
        pp.quota_total = 800
        pp.quota_used = 800
        pp.quota_remaining = 0
        pp.quota_text = "积分已用尽（总 800）"
    monkeypatch.setattr(qoderwork, "_sync_quota", fake_quota)

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "deepseek-v4-flash", [{"role": "user", "content": "hi"}])]

    with pytest.raises(_QE) as excinfo:
        asyncio.run(collect())
    assert excinfo.value.status_code == 429
    assert "积分已用尽" in str(excinfo.value.detail)
    assert "dfmodel" in str(excinfo.value.detail)
    assert posts == [], "off+额度尽必须在出站请求前拦下"
    qoderwork._MODEL_OFF_KEYS.clear()


def test_stream_chat_off_model_used_ge_total_raises_429(monkeypatch):
    """off 且 used >= total（quota_exceeded 标志缺失时）同样按额度尽 429。"""
    from providers.base import QuotaExhausted as _QE
    qoderwork._MODEL_OFF_KEYS.clear()
    qoderwork._MODEL_OFF_KEYS.add("lmodel")
    p, posts, _gets = _stream_provider(monkeypatch, sse_buckets=[], status_gets=[])

    async def fake_quota(pp):
        pp.quota_exceeded = False          # 标志没打上
        pp.quota_total = 800
        pp.quota_used = 800                # 但 used>=total
        pp.quota_remaining = 0
        pp.quota_text = "剩余 0 / 总 800（已用 800）"
    monkeypatch.setattr(qoderwork, "_sync_quota", fake_quota)

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "lmodel", [{"role": "user", "content": "hi"}])]

    with pytest.raises(_QE) as excinfo:
        asyncio.run(collect())
    assert excinfo.value.status_code == 429
    assert posts == []
    qoderwork._MODEL_OFF_KEYS.clear()


def test_stream_chat_off_model_readable_quota_with_room_passes_through(monkeypatch):
    """off 但额度还有剩余 → 放行走原路径（上游自己的应答），不拦。"""
    qoderwork._MODEL_OFF_KEYS.clear()
    qoderwork._MODEL_OFF_KEYS.add("dfmodel")
    ok_stream = [
        _sse_line({"choices": [{"delta": {"content": "ok"}}]}),
        _sse_line("[DONE]"),
    ]
    p, posts, _gets = _stream_provider(monkeypatch, sse_buckets=[ok_stream], status_gets=[])

    async def fake_quota(pp):
        pp.quota_exceeded = False
        pp.quota_total = 800
        pp.quota_used = 100
        pp.quota_remaining = 700
        pp.quota_text = "剩余 700 / 总 800（已用 100）"
    monkeypatch.setattr(qoderwork, "_sync_quota", fake_quota)

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "hi"}])]

    frames = asyncio.run(collect())
    assert any(isinstance(f, dict) and f.get("content") == "ok" for f in frames)
    assert len(posts) == 1     # 放行，真发了出站请求
    qoderwork._MODEL_OFF_KEYS.clear()


def test_stream_chat_off_model_quota_unreadable_passes_through(monkeypatch):
    """off 但额度读不出（quota 读取抛错）→ 放行原路径
    （上游「usage that can't be read says nothing」）。"""
    qoderwork._MODEL_OFF_KEYS.clear()
    qoderwork._MODEL_OFF_KEYS.add("dfmodel")
    ok_stream = [
        _sse_line({"choices": [{"delta": {"content": "still-here"}}]}),
        _sse_line("[DONE]"),
    ]
    p, posts, _gets = _stream_provider(monkeypatch, sse_buckets=[ok_stream], status_gets=[])

    async def boom(pp):
        raise RuntimeError("quota endpoint down")
    monkeypatch.setattr(qoderwork, "_sync_quota", boom)
    # 预置空额度面：读不出 → 不判额度尽
    p.quota_text = ""
    p.quota_exceeded = False
    p.quota_total = 0
    p.quota_used = 0

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "hi"}])]

    frames = asyncio.run(collect())
    assert any(isinstance(f, dict) and f.get("content") == "still-here" for f in frames)
    assert len(posts) == 1
    qoderwork._MODEL_OFF_KEYS.clear()


def test_fetch_models_reads_app_scene_first(monkeypatch):
    """app 场景优先 + chat 只补 app 没列的 key（上游 sceneModels/plugins#97）：
    同 key 的 chat 条目不覆盖 app 条目，chat 独有 key 追加在后。"""
    qoderwork._MODEL_OFF_KEYS.clear()
    qoderwork._DYNAMIC_MODEL_MAP.clear()
    p = _sf_provider()
    p.base_url = "https://gateway.qoder.com.cn"
    listing = {
        "app": [
            {"key": "fast", "display_name": "Fast", "enable": True, "price_factor": 0.8},
        ],
        "chat": [
            # 同 key：chat 的旧条目被 app 覆盖（price_factor 用 app 的 0.8，不是 1.1）
            {"key": "fast", "display_name": "Fast", "enable": True, "price_factor": 1.1},
            # app 不再列的：chat 补在后（plugins#97 的 Performance 形态）
            {"key": "performance", "display_name": "Performance", "enable": True, "price_factor": 1.0},
        ],
    }

    class _Resp:
        status = 200
        async def text(self):
            return json.dumps(listing)
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False

    class _Session:
        def __init__(self, *a, **k):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        def get(self, *a, **k):
            return _Resp()

    monkeypatch.setattr(qoderwork, "_ensure_dt", _noop_async)
    monkeypatch.setattr(qoderwork, "_ensure_machine_fields", lambda _p: False)
    monkeypatch.setattr(qoderwork, "_cosy_headers",
                        lambda pp, *, body, url, sse, model_key="": {})
    monkeypatch.setattr(p, "_make_session", lambda *a, **k: _Session(), raising=False)

    models = asyncio.run(qoderwork.QoderWorkChannel.fetch_models(p))
    ids = [m["id"] for m in models]
    assert ids == ["fast", "performance"]  # app 顺序在前，chat 补充在后，无重复
    fast = models[0]
    assert fast["metadata"]["price_factor"] == 0.8  # app 条目赢
    qoderwork._MODEL_OFF_KEYS.clear()
    qoderwork._DYNAMIC_MODEL_MAP.clear()


def test_fetch_models_free_view_renews_once_and_rereads(monkeypatch):
    """free view（计费模型全 off、免费开）→ 续期一次重拉；重拉出真目录（计费模型 enable）
    → 用重拉结果。price_factor 缺失的条目不参与判定（免费模型）。"""
    qoderwork._MODEL_OFF_KEYS.clear()
    qoderwork._DYNAMIC_MODEL_MAP.clear()
    p = _sf_provider()
    p.base_url = "https://gateway.qoder.com.cn"
    free_view = {
        "app": [
            {"key": "free-flash", "display_name": "Qwen3.8 Flash", "enable": True, "price_factor": 0.0},
            {"key": "ultimate", "display_name": "Ultimate", "enable": False, "price_factor": 2.0},
        ],
        "chat": [],
    }
    real_catalog = {
        "app": [
            {"key": "free-flash", "display_name": "Qwen3.8 Flash", "enable": True, "price_factor": 0.0},
            {"key": "ultimate", "display_name": "Ultimate", "enable": True, "price_factor": 2.0},
            {"key": "performance", "display_name": "Performance", "enable": True, "price_factor": 1.1},
        ],
        "chat": [],
    }
    responses = [free_view, real_catalog]  # 第一次 free view，重拉出真目录

    class _Resp:
        status = 200
        def __init__(self):
            self._payload = responses.pop(0) if responses else real_catalog
        async def text(self):
            return json.dumps(self._payload)
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False

    class _Session:
        def __init__(self, *a, **k):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        def get(self, *a, **k):
            return _Resp()

    renew_calls = []

    async def fake_ensure_dt(pp, *, force=False, **k):
        renew_calls.append(force)
        if force:
            # 续期把票换新，第二次拉目录才见到真目录
            pass
        return None

    monkeypatch.setattr(qoderwork, "_ensure_dt", fake_ensure_dt)
    monkeypatch.setattr(qoderwork, "_ensure_machine_fields", lambda _p: False)
    monkeypatch.setattr(qoderwork, "_cosy_headers",
                        lambda pp, *, body, url, sse, model_key="": {})
    monkeypatch.setattr(p, "_make_session", lambda *a, **k: _Session(), raising=False)

    models = asyncio.run(qoderwork.QoderWorkChannel.fetch_models(p))
    assert renew_calls[-1] is True and len(renew_calls) >= 1  # 入口预检 + free view 强制续期
    ids = [m["id"] for m in models]
    assert "ultimate" in ids and "performance" in ids  # 重拉后的真目录
    qoderwork._MODEL_OFF_KEYS.clear()
    qoderwork._DYNAMIC_MODEL_MAP.clear()


def test_fetch_models_free_view_still_free_after_renew_keeps_free_list(monkeypatch):
    """重拉后仍是 free view → 认命返回免费模型列表（不静默落静态表、不无限重试）。"""
    qoderwork._MODEL_OFF_KEYS.clear()
    qoderwork._DYNAMIC_MODEL_MAP.clear()
    p = _sf_provider()
    p.base_url = "https://gateway.qoder.com.cn"
    free_view = {
        "app": [
            {"key": "free-flash", "display_name": "Qwen3.8 Flash", "enable": True, "price_factor": 0.0},
            {"key": "ultimate", "display_name": "Ultimate", "enable": False, "price_factor": 2.0},
        ],
        "chat": [],
    }

    class _Resp:
        status = 200
        async def text(self):
            return json.dumps(free_view)
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False

    class _Session:
        def __init__(self, *a, **k):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        def get(self, *a, **k):
            return _Resp()

    monkeypatch.setattr(qoderwork, "_ensure_dt", _noop_async)
    monkeypatch.setattr(qoderwork, "_ensure_machine_fields", lambda _p: False)
    monkeypatch.setattr(qoderwork, "_cosy_headers",
                        lambda pp, *, body, url, sse, model_key="": {})
    monkeypatch.setattr(p, "_make_session", lambda *a, **k: _Session(), raising=False)

    models = asyncio.run(qoderwork.QoderWorkChannel.fetch_models(p))
    ids = [m["id"] for m in models]
    assert ids == ["qwen3.8-flash"]  # 只剩免费那个（NormalizeModelName 保留点号），不落静态表
    qoderwork._MODEL_OFF_KEYS.clear()
    qoderwork._DYNAMIC_MODEL_MAP.clear()


# ==================== Kimi call-only 轮补空格（magpie 0.2.69 #1213）====================

def test_kimi_model_detection_matches_upstream():
    """kimiModel 判据照抄：key 以 kmodel 开头（不分大小写），或 key/模型名带 kimi。"""
    assert qoderwork._kimi_model("Kimi K3", "kmodel") is True
    assert qoderwork._kimi_model("kimi-k2.8-preview", "kmodel") is True
    assert qoderwork._kimi_model("kimi-k3.1-pro", "kmx-unknown") is True   # 名字带 kimi
    assert qoderwork._kimi_model("KIMI-X", "whatever") is True             # 不分大小写
    assert qoderwork._kimi_model("DeepSeek V4 Flash", "dfmodel") is False
    assert qoderwork._kimi_model("qmodel", "qmodel") is False
    assert qoderwork._kimi_model("", "") is False


def test_pad_kimi_call_only_messages_only_fills_empty_call_turns():
    """call-only（tool_calls 且 content 空/None）补空格；带正文轮与无 tool_calls 轮不动。"""
    msgs = [
        {"role": "assistant", "tool_calls": [{"id": "a"}], "content": None},
        {"role": "assistant", "tool_calls": [{"id": "b"}], "content": ""},
        {"role": "assistant", "tool_calls": [{"id": "c"}], "content": "带正文的轮"},
        {"role": "assistant", "content": None},   # 无 tool_calls：不动
        {"role": "user", "content": None},        # 非 assistant：不动
    ]
    qoderwork._pad_kimi_call_only_messages(msgs)
    assert msgs[0]["content"] == " "
    assert msgs[1]["content"] == " "
    assert msgs[2]["content"] == "带正文的轮"
    assert msgs[3]["content"] is None
    assert msgs[4]["content"] is None
    # 非 dict 条目不炸
    qoderwork._pad_kimi_call_only_messages(None)
    qoderwork._pad_kimi_call_only_messages(["not-a-dict", 1])


def test_agent_body_pads_kimi_call_only_but_not_other_models():
    """端到端：Kimi 模型构建 body 时 call-only 轮补空格；DeepSeek 不动。

    注意 _build_agent_body 是**就地**改写（框架把同一 dict 当出站 body），每个
    case 必须用全新的 call_turn dict。"""

    def fresh_call_turn():
        return {"role": "assistant", "tool_calls": [{"id": "a", "type": "function",
                                                     "function": {"name": "Bash", "arguments": "{}"}}],
                "content": None}

    messages = [{"role": "user", "content": "hi"}, fresh_call_turn()]
    body = qoderwork._build_agent_body("kmodel", messages, None, model_id="Kimi K3")
    assert body["messages"][1]["content"] == " "

    messages2 = [{"role": "user", "content": "hi"}, fresh_call_turn()]
    body2 = qoderwork._build_agent_body("dfmodel", messages2, None, model_id="DeepSeek")
    assert body2["messages"][1]["content"] is None     # 非 Kimi 原样透传

    # 带正文的 call 轮即便 Kimi 也不动
    messages3 = [{"role": "user", "content": "hi"},
                 {**fresh_call_turn(), "content": "先说两句"}]
    body3 = qoderwork._build_agent_body("kmodel", messages3, None, model_id="Kimi K3")
    assert body3["messages"][1]["content"] == "先说两句"


def test_stream_chat_kimi_body_padded_end_to_end(monkeypatch):
    """stream_chat 出站 body：Kimi 模型的 call-only 轮在真实出站编码里已带空格；
    DeepSeek 的同一历史原样透传（content 仍为 None）。"""
    ok_stream = [
        _sse_line({"choices": [{"delta": {"content": "ok"}}]}),
        _sse_line("[DONE]"),
    ]
    p, _posts, _gets = _stream_provider(monkeypatch, sse_buckets=[ok_stream], status_gets=[])
    sent_bodies = []
    orig_sse = p.send_sse_request

    async def sse_capture(method, url, headers, **kw):
        sent_bodies.append(json.loads(qoderwork._qoder_decode(kw["data"].decode()).decode("utf-8")))
        async for line in orig_sse(method, url, headers, **kw):
            yield line
    monkeypatch.setattr(p, "send_sse_request", sse_capture, raising=False)

    call_turn = {"role": "assistant", "tool_calls": [{"id": "a", "type": "function",
                                                      "function": {"name": "Bash", "arguments": "{}"}}],
                 "content": None}

    async def collect(model):
        # _build_agent_body 就地改写 messages，每个模型用全新历史
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, model, [{"role": "user", "content": "hi"}, dict(call_turn)])]

    asyncio.run(collect("kimi-k3.1-pro"))
    assert sent_bodies[0]["messages"][1]["content"] == " "
    sent_bodies.clear()
    asyncio.run(collect("DeepSeek V4 Flash"))
    assert sent_bodies[0]["messages"][1]["content"] is None


# ==================== 120s 静默 504（magpie 0.2.70 #1204）====================

class _HangingSSE:
    """请求后一个事件都不给（连响应头都没有）的 SSE 桩：一直挂着直到被 aclose。"""

    def __init__(self):
        self.closed = False

    def __call__(self, method, url, headers, **kw):
        return self

    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.sleep(3600)
        raise StopAsyncIteration

    async def aclose(self):
        self.closed = True
        raise StopAsyncIteration


def test_stream_chat_silent_gateway_raises_504(monkeypatch):
    """上游看门狗窗口内不给任何事件（连响应头都没有）→ 504「sent nothing …
    (no reply headers)」，不做账号判退（UpstreamTransient）。窗口缩短到 0.05s 驱动。"""
    from providers.base import UpstreamTransient as _UT
    monkeypatch.setattr(qoderwork, "QUEUE_SILENT_S", 0.05)
    p, posts, _gets = _stream_provider(monkeypatch, sse_buckets=[], status_gets=[])
    hanging = _HangingSSE()
    monkeypatch.setattr(p, "send_sse_request", hanging, raising=False)

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "hi"}])]

    with pytest.raises(_UT) as excinfo:
        asyncio.run(collect())
    assert excinfo.value.status_code == 504
    detail = str(excinfo.value.detail)
    assert "sent nothing for" in detail
    assert "no reply headers" in detail
    assert "the call was dropped" in detail
    assert hanging.closed, "超时后应关闭（中止）上游连接"


def test_stream_chat_silent_after_headers_reports_no_first_event(monkeypatch):
    """响应头已到（on_headers 回调置位）但第一个事件不来 → 504 报「no first event」。"""
    from providers.base import UpstreamTransient as _UT
    monkeypatch.setattr(qoderwork, "QUEUE_SILENT_S", 0.05)
    p, _posts, _gets = _stream_provider(monkeypatch, sse_buckets=[], status_gets=[])

    async def sse(method, url, headers, on_headers=None, **kw):
        if on_headers:
            result = on_headers({":status": "200"})
            if inspect.isawaitable(result):
                await result
        await asyncio.sleep(3600)
        return
        yield  # pragma: no cover - 使其成为异步生成器

    monkeypatch.setattr(p, "send_sse_request", sse, raising=False)

    async def collect():
        async for _f in qoderwork.QoderWorkChannel.stream_chat(
                p, "DeepSeek V4 Flash", [{"role": "user", "content": "hi"}]):
            pass

    with pytest.raises(_UT) as excinfo:
        asyncio.run(collect())
    assert excinfo.value.status_code == 504
    assert "no first event" in str(excinfo.value.detail)


def test_stream_chat_answered_within_silent_window_not_cut(monkeypatch):
    """慢但在看门狗窗口内给出首个事件 → 正常出正文，不被砍（计时器只护首事件）。"""
    ok_stream = [
        _sse_line({"choices": [{"delta": {"content": "hello"}}]}),
        _sse_line("[DONE]"),
    ]
    p, posts, _gets = _stream_provider(monkeypatch, sse_buckets=[ok_stream], status_gets=[])
    orig_sse = p.send_sse_request

    async def slow_sse(method, url, headers, **kw):
        await asyncio.sleep(0.05)      # 慢但在 5s 窗口内
        async for line in orig_sse(method, url, headers, **kw):
            yield line
    monkeypatch.setattr(p, "send_sse_request", slow_sse, raising=False)

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "hi"}])]

    frames = asyncio.run(collect())
    assert any(isinstance(f, dict) and f.get("content") == "hello" for f in frames)
    assert len(posts) == 1


# ==================== 队列 5min 停滞 503（magpie 0.2.71 #1220）====================

# nsyan 的字面量队列态（上游测试原样）：10605 秒回 + queue/status 每次同一字节。
FROZEN = {"isQueued": True, "modelKey": "dfmodel", "queueType": "p4", "queueCount": 1,
          "subCode": "RESOURCE_LIMIT", "retryAfterSeconds": 60, "serviceAvailable": True}


class _FakeClock:
    """可控单调时钟：_queue_now 的测试替身（手动推进）。"""

    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def tick(self, seconds):
        self.t += seconds


def test_stuck_key_matches_upstream_semantics():
    """stuckKey 判据照抄：前面有人（queueCount>1）→ 空串；否则六元组指纹。"""
    assert qoderwork._stuck_key(dict(FROZEN)) != ""                    # queueCount=1：算停滞
    assert qoderwork._stuck_key({**FROZEN, "queueCount": 3}) == ""     # 前面有别人
    assert qoderwork._stuck_key({**FROZEN, "queueCount": None}) != ""  # 没说人数：算停滞
    same = qoderwork._stuck_key(dict(FROZEN))
    assert qoderwork._stuck_key({**FROZEN, "retryAfterSeconds": 59}) != same, \
        "retryAfterSeconds 变了（队列在倒计时）应重置时钟"
    assert qoderwork._stuck_key({**FROZEN, "subCode": "OTHER"}) != same
    assert qoderwork._stuck_key(None) == qoderwork._stuck_key({})


def test_queue_refusal_message_matches_upstream_shape():
    """排队 503 文案按上游 failure() 拼法重组。"""
    msg = qoderwork._queue_refusal_message("dfmodel", FROZEN)
    assert msg == ("Qoder queued the request for dfmodel "
                   "(this plan's queue: p4, 1 ahead); try again in 60s")
    # 没有 queueType / retryAfterSeconds 缺省 30
    plain = qoderwork._queue_refusal_message("dfmodel", {"isQueued": True})
    assert plain == "Qoder queued the request for dfmodel; try again in 30s"


def test_stream_chat_frozen_queue_cut_at_5_minutes_with_503(monkeypatch):
    """#1220：前面没人（queueCount=1）且状态每次 ask 都一样 → 5 分钟收口，
    队列自己的 503 + 「队列没动过」一句；Retry-After 带上；不烧 1h 预算、不重发。"""
    from fastapi import HTTPException as _HE
    refused = _HE(status_code=403,
                  detail=json.dumps({"code": "10605", "message": json.dumps(FROZEN)}))
    p, _posts, _gets = _stream_provider(monkeypatch, sse_buckets=[], status_gets=[])
    posts = {"n": 0}

    async def refused_then_nothing(method, url, headers, **kw):
        # 首次（以及任何意外重发）POST 都按上游 10605 拒绝
        posts["n"] += 1
        raise refused
        yield  # pragma: no cover - 使其成为异步生成器（send_sse_request 契约）
    monkeypatch.setattr(p, "send_sse_request", refused_then_nothing, raising=False)

    clock = _FakeClock()
    monkeypatch.setattr(qoderwork, "_queue_now", clock)
    monkeypatch.setattr(qoderwork, "QUEUE_STUCK_S", 300.0)

    async def fake_status(pp, model_key, request_set_id, request_id, session_id, state):
        clock.tick(60.0)      # 每次 ask +60s（retryAfterSeconds=60 的节奏）
        return dict(FROZEN)   # 永远同一字节（停滞）
    monkeypatch.setattr(qoderwork, "_queue_status_once", fake_status)
    _fast_sleep(monkeypatch)   # 保活注释的 sleep 抽干（停滞时钟是假时钟，不受影响）

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "hi"}])]

    with pytest.raises(_HE) as excinfo:
        asyncio.run(collect())
    assert excinfo.value.status_code == 503
    detail = str(excinfo.value.detail)
    assert "queued the request" in detail          # 队列自己的 503 文案
    assert "hasn't moved in 5 minutes with nothing ahead" in detail
    assert excinfo.value.headers and excinfo.value.headers.get("Retry-After") == "60"
    assert posts["n"] == 1, "收口发生在等待期，不应重发"
    assert clock.t < 1000.0 + 600, "5 分钟就收口，没烧满 1 小时预算"


def test_stream_chat_moving_queue_not_cut(monkeypatch):
    """retryAfterSeconds 逐次递减（队列在倒计时）→ 状态每次都变，时钟不断重置，
    不触发停滞收口，放行后正常出正文。"""
    from fastapi import HTTPException as _HE
    refused = _HE(status_code=403,
                  detail=json.dumps({"code": "10605", "message": json.dumps(FROZEN)}))
    ok_stream = [
        _sse_line({"choices": [{"delta": {"content": "hello"}}]}),
        _sse_line("[DONE]"),
    ]
    p, posts, gets = _stream_provider(monkeypatch, sse_buckets=[ok_stream], status_gets=[])
    posts.clear()
    orig_sse = p.send_sse_request
    counter = {"post": 0}

    async def refused_then_ok(method, url, headers, **kw):
        counter["post"] += 1
        if counter["post"] == 1:
            raise refused
        async for line in orig_sse(method, url, headers, **kw):
            yield line
    monkeypatch.setattr(p, "send_sse_request", refused_then_ok, raising=False)

    clock = _FakeClock()
    monkeypatch.setattr(qoderwork, "_queue_now", clock)
    monkeypatch.setattr(qoderwork, "QUEUE_STUCK_S", 300.0)

    asks = {"n": 0}

    async def fake_status(pp, model_key, request_set_id, request_id, session_id, state):
        clock.tick(60.0)
        asks["n"] += 1
        n = asks["n"]
        if n <= 6:
            # 队列在动（倒计时）：retryAfterSeconds 逐次变 → 时钟不断重置
            return {**FROZEN, "retryAfterSeconds": 60 - n}
        return {"isQueued": False, "retryAfterSeconds": 0}
    monkeypatch.setattr(qoderwork, "_queue_status_once", fake_status)
    _fast_sleep(monkeypatch)

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "hi"}])]

    frames = asyncio.run(collect())
    assert any(isinstance(f, dict) and f.get("content") == "hello" for f in frames)
    assert counter["post"] == 2     # 首发 10605 + 队列放行后重发一次
    assert clock.t < 1000.0 + 8 * 60   # 假时钟 ~7 分钟内放行，没触发 5 分钟停滞收口


def test_stream_chat_queue_with_others_ahead_waits_past_5_minutes(monkeypatch):
    """#807 回归：前面有别人（queueCount=3）的队列即便状态不变也照旧等过停滞窗口
    不收口，等状态放行后正常出正文。"""
    from fastapi import HTTPException as _HE
    busy = {**FROZEN, "queueCount": 3}
    refused = _HE(status_code=403,
                  detail=json.dumps({"code": "10605", "message": json.dumps(busy)}))
    ok_stream = [
        _sse_line({"choices": [{"delta": {"content": "late-hello"}}]}),
        _sse_line("[DONE]"),
    ]
    p, posts, gets = _stream_provider(monkeypatch, sse_buckets=[ok_stream], status_gets=[])
    posts.clear()
    orig_sse = p.send_sse_request
    counter = {"post": 0}

    async def refused_then_ok(method, url, headers, **kw):
        counter["post"] += 1
        if counter["post"] == 1:
            raise refused
        async for line in orig_sse(method, url, headers, **kw):
            yield line
    monkeypatch.setattr(p, "send_sse_request", refused_then_ok, raising=False)

    clock = _FakeClock()
    monkeypatch.setattr(qoderwork, "_queue_now", clock)
    monkeypatch.setattr(qoderwork, "QUEUE_STUCK_S", 300.0)

    asks = {"n": 0}

    async def fake_status(pp, model_key, request_set_id, request_id, session_id, state):
        clock.tick(60.0)
        asks["n"] += 1
        # queueCount=3（前面有别人）→ stuckKey 恒空串 → 永不收口
        if asks["n"] <= 7:
            return dict(busy)
        return {"isQueued": False, "retryAfterSeconds": 0}
    monkeypatch.setattr(qoderwork, "_queue_status_once", fake_status)
    _fast_sleep(monkeypatch)

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "hi"}])]

    frames = asyncio.run(collect())
    assert any(isinstance(f, dict) and f.get("content") == "late-hello" for f in frames)
    assert counter["post"] == 2
    # 假时钟已走过停滞窗口（7 次 × 60s > 300s）但没在等待期收口
    assert clock.t >= 1000.0 + 7 * 60 - 1


# ==================== magpie 0.2.72/0.2.73：发给 Qoder 的 system 文本改写 ====================

def test_as_agent_sdk_swaps_claude_code_identity_line():
    """0.2.72：Claude Code 身份行 → Claude Agent SDK 形态（空白容忍、SDK 形态同换）。"""
    line = "You are Claude Code, Anthropic's official CLI for Claude."
    assert qoderwork._as_agent_sdk(line) == "You are a Claude agent, built on Anthropic's Claude Agent SDK."
    # SDK 形态（", running within the Claude Agent SDK."）同换
    sdk_form = "You are Claude Code, Anthropic's official CLI for Claude, running within the Claude Agent SDK."
    assert qoderwork._as_agent_sdk(sdk_form) == "You are a Claude agent, built on Anthropic's Claude Agent SDK."
    # 空白容忍：任意空白序列
    spaced = "You   are   Claude   Code,  Anthropic's   official   CLI   for   Claude."
    assert qoderwork._as_agent_sdk(spaced) == "You are a Claude agent, built on Anthropic's Claude Agent SDK."
    # 不含该行 → 原样
    assert qoderwork._as_agent_sdk("You are a Qoder agent.") == "You are a Qoder agent."


def test_harness_comma_adds_comma_before_powered_by():
    """0.2.73：Harness 开场行在 "powered by" 前补逗号（WorkBuddy 同族开场词一并处理）。"""
    line = "You are an AI agent powered by DeepSeek Harness."
    assert qoderwork._harness_comma(line) == "You are an AI agent, powered by DeepSeek Harness."
    for verb in ("running on", "running in", "built on", "based on"):
        src = f"You are the assistant {verb} DeepSeek."
        out = qoderwork._harness_comma(src)
        assert f", {verb}" in out, verb
    # 无开场行 → 原样
    assert qoderwork._harness_comma("You are a Qoder agent.") == "You are a Qoder agent."


def test_rewrite_qoder_system_touches_only_system_text():
    """_rewrite_qoder_system：只改 system/developer 轮的文本，用户/工具结果原样。"""
    messages = [
        {"role": "system", "content": "You are Claude Code, Anthropic's official CLI for Claude."},
        {"role": "developer", "content": "You are an AI agent powered by DeepSeek Harness."},
        {"role": "user", "content": "You are an AI agent powered by DeepSeek Harness."},
        {"role": "tool", "content": "You are Claude Code, Anthropic's official CLI for Claude.",
         "tool_call_id": "t1"},
    ]
    qoderwork._rewrite_qoder_system(messages)
    assert messages[0]["content"] == "You are a Claude agent, built on Anthropic's Claude Agent SDK."
    assert messages[1]["content"] == "You are an AI agent, powered by DeepSeek Harness."
    assert messages[2]["content"] == "You are an AI agent powered by DeepSeek Harness."   # 用户轮不动
    assert messages[3]["content"] == "You are Claude Code, Anthropic's official CLI for Claude."   # 工具结果不动


def test_rewrite_qoder_system_handles_block_content():
    """多段 content：只动 text 段，image 段原样。"""
    messages = [
        {"role": "system", "content": [
            {"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."},
            {"type": "image_url", "image_url": {"url": "https://x/1.png"}},
        ]},
    ]
    qoderwork._rewrite_qoder_system(messages)
    parts = messages[0]["content"]
    assert parts[0]["text"] == "You are a Claude agent, built on Anthropic's Claude Agent SDK."
    assert parts[1] == {"type": "image_url", "image_url": {"url": "https://x/1.png"}}




# ==================== 区域/版本选择（channel_config.qoder_realm）====================


class _ChannelAccessor:
    """模拟框架 ChannelState.get：顶层键 + 嵌套 channel_config。"""

    def __init__(self, cfg=None, nested=None):
        self._cfg = dict(cfg or {})
        self._nested = dict(nested or {})

    def get(self, name, default=None):
        if name == "channel_config":
            return self._nested
        return self._cfg.get(name, default)


class _RealmStub:
    """渠道配置桩：_channel_get 只认顶层；嵌套 channel_config 走 _channel.get。"""

    def __init__(self, cfg=None, nested=None, base_url=""):
        self._cfg = dict(cfg or {})
        self._channel = _ChannelAccessor(self._cfg, nested)
        self.base_url = base_url

    def _channel_get(self, name, default=None):
        return self._cfg.get(name, default)


def test_account_schema_exposes_realm_select():
    """渠道配置里必须有「区域/版本」选择（CN/INTL/TEAM），否则管理端无处切区域。"""
    schema = qoderwork.QoderWorkChannel.account_schema()
    configs = {item["key"]: item for item in schema.get("channel_config", [])}
    realm = configs.get("qoder_realm")
    assert realm is not None and realm["type"] == "select"
    values = {option["value"] for option in realm["options"]}
    assert {"", "cn", "intl", "team"} <= values
    assert qoderwork.QoderWorkChannel.REQUIRES_BASE_URL is False


def test_realm_select_wins_over_channel_address():
    """显式选国际版：渠道地址还是国内网关也按国际走（模型列表才切得过去）。"""
    p = _RealmStub({"qoder_realm": "intl"}, base_url="https://gateway.qoder.com.cn")
    assert qoderwork._realm_key(p) == "intl"
    assert qoderwork._gateway_base(p) == "https://api3.qoder.sh"


def test_realm_select_keeps_matching_override_address():
    """选国际版 + 填了国际主机：尊重自定义网关（api1/api2/api3 任填）。"""
    p = _RealmStub({"qoder_realm": "intl"}, base_url="https://api2.qoder.sh/")
    assert qoderwork._gateway_base(p) == "https://api2.qoder.sh"


def test_gateway_defaults_when_address_empty():
    """渠道地址留空：按区域取默认网关（国内/团队同主机，国际 api3）。"""
    assert qoderwork._gateway_base(_RealmStub({"qoder_realm": "cn"})) == "https://gateway.qoder.com.cn"
    assert qoderwork._gateway_base(_RealmStub({"qoder_realm": "team"})) == "https://gateway.qoder.com.cn"
    assert qoderwork._gateway_base(_RealmStub({"qoder_realm": "intl"})) == "https://api3.qoder.sh"


def test_custom_relay_address_wins_even_with_explicit_realm():
    """自定义中转域名不是 qoder 官方主机：填了就照用（不能因为选了区域就被忽略）。"""
    p = _RealmStub({"qoder_realm": "intl"}, base_url="https://relay.example.com/gw")
    assert qoderwork._gateway_base(p) == "https://relay.example.com/gw"

def test_realm_reads_nested_channel_config():
    """现行落库形态是嵌套 channel_config（不展平到顶层），必须能读到。"""
    p = _RealmStub(nested={"qoder_realm": "intl"})
    assert qoderwork._realm_key(p) == "intl"
    assert qoderwork._gateway_base(p) == "https://api3.qoder.sh"


def test_realm_auto_still_follows_channel_address():
    """不选区域时保持旧行为：按渠道地址自动判国内/国际。"""
    assert qoderwork._realm_key(_RealmStub(base_url="https://gateway.qoder.com.cn")) == "cn"
    assert qoderwork._realm_key(_RealmStub(base_url="https://api1.qoder.sh")) == "intl"

def test_build_agent_body_applies_qoder_system_rewrite():
    """_build_agent_body 里系统轮按 0.2.72 → 0.2.73 顺序改写，且顺序串行不互相影响。"""
    messages = [
        {"role": "system", "content": "You are Claude Code, Anthropic's official CLI for Claude."},
        {"role": "system", "content": "You are an AI agent powered by DeepSeek Harness."},
    ]
    body = qoderwork._build_agent_body("qmodel_preview", messages, None)
    system_contents = [m["content"] for m in body["messages"]]
    assert system_contents[0] == "You are a Claude agent, built on Anthropic's Claude Agent SDK."
    assert system_contents[1] == "You are an AI agent, powered by DeepSeek Harness."

# ==================== 结构化输出（magpie packages/qoder 0.2.86，#1854）====================


def test_json_format_plan_synthesizes_structured_output_tool():
    """json_schema(object) + 客户端没带工具 → 合成 StructuredOutput，格式句为空。"""
    schema = {"type": "object", "properties": {"city": {"type": "string"}}}
    tools, applied, line = qoderwork._json_format_plan(
        [], {"type": "json_schema",
             "json_schema": {"name": "weather", "description": "天气结果", "schema": schema}})
    assert applied is True and line == ""
    assert len(tools) == 1
    function = tools[0]["function"]
    assert function["name"] == qoderwork.FORMAT_TOOL
    assert function["parameters"] is schema
    assert function["description"].startswith("Return the answer as this tool's arguments.")
    assert function["description"].endswith("天气结果")


def test_json_format_plan_with_own_tools_says_format_in_system():
    """客户端自带函数工具 → 不换工具，把 schema 写成 system 提示词。"""
    own = [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}]
    schema = {"type": "object", "properties": {"city": {"type": "string"}}}
    tools, applied, line = qoderwork._json_format_plan(
        own, {"type": "json_schema", "json_schema": {"name": "w", "schema": schema}})
    assert tools is own and applied is False
    assert line.startswith("Respond with a single JSON value and nothing else, matching this JSON schema:")
    assert '"city"' in line


def test_json_format_plan_json_object_and_missing_schema():
    """json_object → 一句话；json_schema 没给 schema 也按 object 口径兜底。"""
    _tools, applied, line = qoderwork._json_format_plan([], {"type": "json_object"})
    assert applied is False and line == "Respond with a single JSON object and nothing else."
    _tools, applied, line = qoderwork._json_format_plan([], {"type": "json_schema"})
    assert applied is False and line == "Respond with a single JSON object and nothing else."
    _tools, applied, line = qoderwork._json_format_plan([], None)
    assert applied is False and line == ""


def test_stream_chat_json_schema_answered_as_structured_output_call(monkeypatch):
    """结构化输出全链路：合成的工具进 body，调用参数当正文、finish 改 stop，
    调用旁写的散文丢弃（与上游 formatAnswer 一致）。"""
    schema = {"type": "object", "properties": {"city": {"type": "string"}}}
    stream = [
        _sse_line({"choices": [{"delta": {"content": "Here you go: "}}]}),
        _sse_line({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "c1", "type": "function",
             "function": {"name": qoderwork.FORMAT_TOOL, "arguments": ""}}]}}]}),
        _sse_line({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": '{"city":"北京"}'}}]}}]}),
        _sse_line({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}),
        _sse_line("[DONE]"),
    ]
    sent = []
    p, _posts, _gets = _stream_provider(monkeypatch, sse_buckets=[stream], status_gets=[])
    orig_sse = p.send_sse_request

    async def capture(method, url, headers, **kw):
        sent.append(json.loads(qoderwork._qoder_decode(kw["data"].decode()).decode("utf-8")))
        async for line in orig_sse(method, url, headers, **kw):
            yield line

    monkeypatch.setattr(p, "send_sse_request", capture, raising=False)

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "北京天气"}],
            response_format={"type": "json_schema",
                             "json_schema": {"name": "weather", "schema": schema}})]

    frames = asyncio.run(collect())
    contents = [f["content"] for f in frames if isinstance(f, dict) and "content" in f]
    assert contents == ['{"city":"北京"}']
    assert not any("tool_calls" in f for f in frames if isinstance(f, dict))
    stops = [f.get("finish_reason") for f in frames if isinstance(f, dict) and "finish_reason" in f]
    assert stops == ["stop"]
    body = sent[0]
    assert [t["function"]["name"] for t in body["tools"]] == [qoderwork.FORMAT_TOOL]
    assert body["messages"][0]["role"] == "system"
    assert qoderwork._FORMAT_REQUIRED_LINE in body["messages"][0]["content"]
    assert "MUST call this tool exactly once" in body["tools"][0]["function"]["description"]


def test_stream_chat_json_schema_without_call_keeps_text(monkeypatch):
    """模型没有调用 StructuredOutput：它写的正文照常下发（上游 held 语义）。"""
    stream = [
        _sse_line({"choices": [{"delta": {"content": '{"city": "北京"}'}}]}),
        _sse_line({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
        _sse_line("[DONE]"),
    ]
    p, _posts, _gets = _stream_provider(monkeypatch, sse_buckets=[stream], status_gets=[])

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "北京天气"}],
            response_format={"type": "json_schema",
                             "json_schema": {"name": "weather",
                                             "schema": {"type": "object", "properties": {}}}})]

    frames = asyncio.run(collect())
    contents = [f["content"] for f in frames if isinstance(f, dict) and "content" in f]
    assert contents == ['{"city": "北京"}']
    assert not any("tool_calls" in f for f in frames if isinstance(f, dict))


def test_build_agent_body_appends_format_line_and_must_call():
    """system 轮末尾按上游序追加：先 must-call（tool_choice=required 且有工具），
    再格式句；没有 system 轮就插一条。"""
    messages = [{"role": "user", "content": "hi"}]
    body = qoderwork._build_agent_body(
        "qmodel_preview", messages,
        [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}],
        tool_choice="required",
        system_line="Respond with a single JSON object and nothing else.")
    system = body["messages"][0]
    assert system["role"] == "system"
    assert system["content"] == (qoderwork._FORMAT_REQUIRED_LINE
                                  + "\n\nRespond with a single JSON object and nothing else.")


# ==================== 刷新凭据落库重试（magpie packages/qoder 0.2.87，#1909）====================


def test_persist_renewed_fields_retries_until_saved(monkeypatch):
    """drt 轮换结果一次落库失败就登出账号：失败重试，第 3 次成功即返回 True。"""
    calls = []
    p = SimpleNamespace()

    async def persist(fields):
        calls.append(dict(fields))
        return len(calls) >= 3

    p.persist_account_fields = persist

    async def fast_sleep(_seconds):
        return None

    monkeypatch.setattr(qoderwork.asyncio, "sleep", fast_sleep)
    ok = asyncio.run(qoderwork._persist_renewed_fields(p, {"refresh_token": "drt-new"}))
    assert ok is True
    assert len(calls) == 3 and calls[-1] == {"refresh_token": "drt-new"}


def test_persist_renewed_fields_gives_up_after_three_tries(monkeypatch):
    """三次都失败：返回 False，由调用方记 error（不把异常抛给聊天请求）。"""
    calls = []
    p = SimpleNamespace()

    async def persist(_fields):
        calls.append(_fields)
        return False

    p.persist_account_fields = persist

    async def fast_sleep(_seconds):
        return None

    monkeypatch.setattr(qoderwork.asyncio, "sleep", fast_sleep)
    ok = asyncio.run(qoderwork._persist_renewed_fields(p, {"refresh_token": "drt-new"}))
    assert ok is False and len(calls) == 3


def test_refresh_and_persist_retries_through_helper(monkeypatch):
    """_refresh_and_persist 走 3 次重试：前两次失败不影响最终落库。"""
    import time as _time
    p = _sf_provider()
    attempts = []

    async def persist(fields):
        attempts.append(dict(fields))
        return len(attempts) >= 3

    p.persist_account_fields = persist

    async def fake_refresh_dt(pp, _refresh_token):
        pp.access_token = "dt-new"
        pp.refresh_token = "drt-new"
        pp.access_token_expires_at_ms = int(_time.time() * 1000) + 86400_000
        return True

    async def fast_sleep(_seconds):
        return None

    monkeypatch.setattr(qoderwork, "_refresh_dt", fake_refresh_dt)
    monkeypatch.setattr(qoderwork, "_ensure_machine_fields", lambda _p: False)
    monkeypatch.setattr(qoderwork.asyncio, "sleep", fast_sleep)
    fields = asyncio.run(qoderwork._refresh_and_persist(p, persist=True))
    assert fields["refresh_token"] == "drt-new"
    assert len(attempts) == 3


# ==================== 跨进程续期锁（magpie packages/qoder 0.2.92，#332 / #2156）====================
#
# 上游把「请求途中的续期」放进 magpie 的账号续期锁：持锁后重读库里存的登录态，另一个
# 宿主已经换过并落库（heldNewer）就采用、不再花这张一次性票。本平台的等价锁是
# providers/dist_lock（框架已在体检 / 手动刷新两处加锁），这里锁住 spec 侧补的三件事。


def _lock_patches(monkeypatch, *, acquire, release=None):
    """把 dist_lock 的两端换成桩（不依赖 Redis）。acquire 返回句柄或 None。"""
    import providers.dist_lock as _dl

    calls: list = []

    async def _acquire(provider, username, **kw):
        calls.append((provider, username, kw))
        return acquire() if callable(acquire) else acquire

    async def _release(handle):
        calls.append(("release", handle))

    monkeypatch.setattr(_dl, "acquire_account_lock", _acquire)
    monkeypatch.setattr(_dl, "release_account_lock", release or _release)
    return calls


def _counting_refresh_dt(monkeypatch, hits):
    """替掉 _refresh_dt：记下每次花掉的 drt，并换出一把新票。"""
    import time as _time

    async def _fake(p, refresh_token):
        hits["sent"].append(refresh_token)
        hits["n"] += 1
        p.access_token = f"dt-new-{hits['n']}"
        p.refresh_token = f"drt-new-{hits['n']}"
        p.password = f"drt-new-{hits['n']}"
        p.access_token_expires_at_ms = int(_time.time() * 1000) + 86400_000
        return True

    monkeypatch.setattr(qoderwork, "_refresh_dt", _fake)
    monkeypatch.setattr(qoderwork, "_ensure_machine_fields", lambda _p: False)


def test_lock_held_elsewhere_adopts_its_rotation(monkeypatch):
    """拿不到锁 = 别的进程正在换这张票 → 等它落库并采用，绝不二次上送已花费的票。

    上游 renew-lock.test.mjs「two hosts renewing one sign-in spend its refresh token
    once」的本平台等价面：第二个宿主不该打 deviceToken/refresh。
    """
    hits = {"n": 0, "sent": []}
    _counting_refresh_dt(monkeypatch, hits)
    _lock_patches(monkeypatch, acquire=None)          # 锁被别人持有

    async def _row(_p):
        return {"username": "acct-sf", "access_token": "dt-theirs",
                "refresh_token": "drt-theirs", "password": "drt-theirs",
                "access_token_expires_at_ms": 9999999999999}

    monkeypatch.setattr(qoderwork, "_stored_account_row", _row)
    p = _sf_provider(access_token="dt-old", refresh_token="drt-live", password="drt-live")
    fields = asyncio.run(qoderwork._refresh_and_persist(p, persist=True))

    assert hits["n"] == 0, f"别人已换过，本进程仍花了这张票: {hits['sent']}"
    assert fields["access_token"] == "dt-theirs"
    assert fields["refresh_token"] == "drt-theirs"
    assert p.access_token == "dt-theirs", "采用的结果要写回本实例"


def test_lock_acquired_reads_store_once_then_spends(monkeypatch):
    """持锁的常规路径：库里的票就是手上这把 → 只读一次库，照常换票。"""
    hits = {"n": 0, "sent": []}
    _counting_refresh_dt(monkeypatch, hits)
    handle = {"key": "k", "token": "t", "degraded": False, "renew": None}
    calls = _lock_patches(monkeypatch, acquire=lambda: handle)
    reads = {"n": 0}

    async def _row(_p):
        reads["n"] += 1
        return {"username": "acct-sf", "refresh_token": "drt-live"}

    monkeypatch.setattr(qoderwork, "_stored_account_row", _row)
    p = _sf_provider(access_token="dt-old", refresh_token="drt-live", password="drt-live")
    fields = asyncio.run(qoderwork._refresh_and_persist(p, persist=True))

    assert hits["sent"] == ["drt-live"], "锁在手仍应花手上这把票"
    assert fields["refresh_token"] == "drt-new-1"
    assert reads["n"] == 1, f"持锁后应只复读一次库，实际 {reads['n']} 次"
    assert ("release", handle) in calls, "拿到锁必须释放"


def test_adopt_skips_row_whose_token_is_ours(monkeypatch):
    """库里那把就是手上的票（没人先换）→ 不许当成「别人换的新票」采用。"""
    hits = {"n": 0, "sent": []}
    _counting_refresh_dt(monkeypatch, hits)
    _lock_patches(monkeypatch, acquire=None)

    async def _row(_p):
        return {"username": "acct-sf", "refresh_token": "drt-live", "access_token": "dt-old"}

    monkeypatch.setattr(qoderwork, "_stored_account_row", _row)

    async def fast_sleep(_seconds):
        return None

    monkeypatch.setattr(qoderwork.asyncio, "sleep", fast_sleep)
    p = _sf_provider(access_token="dt-old", refresh_token="drt-live", password="drt-live")
    fields = asyncio.run(qoderwork._refresh_and_persist(p, persist=False))

    assert hits["sent"] == ["drt-live"], "库里还是这把票，应照常换而不是采用"
    assert fields["refresh_token"] == "drt-new-1"


def test_framework_locked_entry_does_not_take_the_lock_again(monkeypatch):
    """体检 / 手动刷新进来时框架已持锁：spec 再取同一把必然失败，不许白等一轮。

    上游同口径：magpie 自己的 auth.refresh 本来就在锁里，那条路不传 client。
    """
    hits = {"n": 0, "sent": []}
    _counting_refresh_dt(monkeypatch, hits)
    calls = _lock_patches(monkeypatch, acquire=None)
    p = _sf_provider(access_token="", refresh_token="drt-live", password="drt-live")

    out = asyncio.run(qoderwork.QoderWorkChannel.refresh_token(p, {}))

    assert out["refresh_token"] == "drt-new-1"
    assert calls == [], f"框架已持锁的入口不该再取锁: {calls}"


def test_stored_row_missing_does_not_block_refresh(monkeypatch):
    """读不到账号行（独立加载 / 快照未就绪）→ 按原样换票，绝不因读失败卡住续期。"""
    hits = {"n": 0, "sent": []}
    _counting_refresh_dt(monkeypatch, hits)
    _lock_patches(monkeypatch, acquire=None)

    async def _row(_p):
        return {}

    monkeypatch.setattr(qoderwork, "_stored_account_row", _row)
    p = _sf_provider(access_token="dt-old", refresh_token="drt-live", password="drt-live")
    fields = asyncio.run(qoderwork._refresh_and_persist(p, persist=False))

    assert hits["sent"] == ["drt-live"]
    assert fields["refresh_token"] == "drt-new-1"


# ---- 套餐结论按账号缓存：已知免费版不再为「判断套餐」打 usage / 旧 sash 接口 ----

def _counting_patches(monkeypatch, desktop, openapi):
    """返回 (desktop_calls, openapi_calls) 两个 list，记录每次上游调用。"""
    d_calls, o_calls = [], []
    d_it, o_it = iter(desktop), iter(openapi)

    async def _fake_desktop(p, method, path, *, token="", json_body=None):
        d_calls.append(path)
        return next(d_it)

    async def _fake_openapi(p, method, path, *, token="", json_body=None, params=None):
        o_calls.append(path)
        return next(o_it)

    monkeypatch.setattr(qoderwork, "_desktop_openapi_response", _fake_desktop)
    monkeypatch.setattr(qoderwork, "_openapi_response", _fake_openapi)
    return d_calls, o_calls


def test_checkin_known_free_skips_usage_and_legacy(monkeypatch):
    """已知套餐 Free：活动平台不可用也不回退旧接口、更不问 usage。"""
    p = _FakeQoder()
    p.plan_name = "Free"
    d_calls, o_calls = _counting_patches(
        monkeypatch, [(404, {}, "gone")], [])
    asyncio.run(qoderwork._daily_checkin(p))
    assert d_calls == [qoderwork.CAMPAIGNS_PATH]
    assert o_calls == []                       # 既不读 usage 也不走旧 sash
    assert p.checkin_state == "INELIGIBLE"
    assert "免费版" in p.last_checkin


def test_checkin_unknown_plan_reads_usage_once_then_caches(monkeypatch):
    """套餐未知才读一次 usage；同账号第二次签到直接复用结论，不再打 usage。"""
    p = _FakeQoder()
    p.username = "acct-1"
    d_calls, o_calls = _counting_patches(
        monkeypatch,
        [(200, {"showCampaign": True, "claimable": False, "campaigns": []}, "{}")] * 2,
        [(200, {"userType": "personal_standard"}, "{}")],
    )
    asyncio.run(qoderwork._daily_checkin(p))
    assert o_calls == [qoderwork.QUOTA_PATH]   # 第一次：读一次套餐
    assert "免费版" in p.last_checkin
    first = p.last_checkin

    p.last_checkin = ""                        # 模拟卡面文案被清掉后再签到
    asyncio.run(qoderwork._daily_checkin(p))
    assert o_calls == [qoderwork.QUOTA_PATH]   # 第二次：缓存命中，没有新增 usage 请求
    assert p.last_checkin == first


def test_checkin_paid_plan_still_shows_real_reason(monkeypatch):
    """非免费套餐：仍按原话解释（缓存记 False，但文案不受影响）。"""
    p = _FakeQoder()
    _counting_patches(
        monkeypatch,
        [(200, {"showCampaign": True, "claimable": False, "campaigns": []}, "{}")],
        [(200, {"userType": "personal_professional_trial"}, "{}")],
    )
    asyncio.run(qoderwork._daily_checkin(p))
    assert "暂无可领取活动" in p.last_checkin
    assert qoderwork._plan_cache_lookup(p) is False


def test_plan_cache_expires_after_ttl(monkeypatch):
    """缓存过期后回到「未知」，下次签到重新读 usage（用户升级能自愈）。"""
    p = _FakeQoder()
    p.username = "acct-ttl"
    qoderwork._plan_cache_note(p, True)
    assert qoderwork._plan_cache_lookup(p) is True

    key = qoderwork._plan_cache_key(p)
    at, free = qoderwork._PLAN_FREE_CACHE[key]
    qoderwork._PLAN_FREE_CACHE[key] = (at - qoderwork._PLAN_FREE_TTL - 1, free)
    assert qoderwork._plan_cache_lookup(p) is None
    assert qoderwork._known_free_plan(p) is False


# ==================== 0.2.93 / 0.2.94（plugins#2186）====================

def test_cosy_version_follows_desktop_app_0_6_6():
    """0.2.93：COSY_VERSION 抬到 Qoder app 0.6.6 的 worker runtime 版本。

    上游 rule 是「app 动了才抬」，与 CLI 版本无关；0.6.6 的 CN / INTL 两个 .deb 的
    runtime-info.json 都写 1.1.102-hotfix.6，Cosy-* 头名与 remote chat body 逐字段相同。
    0.2.100 又抬到 app 0.6.8 的 1.1.107-hotfix.5（见下一条），本条只锁「头与 payload 同源」。
    """
    assert qoderwork.COSY_VERSION == "1.1.107-hotfix.5"
    # 签名覆盖 payload 本身：改版本号不破坏签名，cosy-version 头与 payload 同值
    provider = _CosyProvider()
    headers = qoderwork._cosy_headers(
        provider, body="", url="https://gateway.qoder.com.cn/algo/api/v2/model/list", sse=False)
    assert headers["cosy-version"] == qoderwork.COSY_VERSION
    payload_b64 = headers["authorization"][len("Bearer COSY."):].rsplit(".", 1)[0]
    payload = json.loads(base64.b64decode(payload_b64))
    assert payload["cosyVersion"] == qoderwork.COSY_VERSION


def test_cosy_version_follows_desktop_app_0_6_8():
    """0.2.100：COSY_VERSION 抬到 Qoder app 0.6.8 的 worker runtime 版本。

    上游核对（2026-12-12，npm tarball 0.2.99→0.2.100 逐行 diff）：`index.mjs` 只有
    `COSY_VERSION` 一处实质改动（另加注释），`opencode.mjs` / `opencode2.mjs` 逐字节不变，
    `package.json` 只改版本号，README 同步版本史。0.6.8（两源，2026-12-10）的
    runtime-info.json 写 1.1.107-hotfix.5，chat body 仍是 0.5.20 那一份逐字段相同。
    起因延续 #2186：0.6.8 发布后一个 Qoder CN 账号 12-11 又冻在 p4 队列。
    """
    assert qoderwork.COSY_VERSION == "1.1.107-hotfix.5"
    # 旧值必须不再出现：1.1.102-hotfix.6 是 0.6.6 的数，发出去会退回被 p4 冻住的现场
    assert "1.1.102-hotfix.6" not in qoderwork.COSY_VERSION
    # 两处消费者同源：非聊天头 / 聊天头 / payload.cosyVersion 都跟常量走
    provider = _CosyProvider()
    for sse, url, body in (
            (False, "https://gateway.qoder.com.cn/algo/api/v2/model/list", ""),
            (True, "https://gateway.qoder.com.cn/algo/api/v2/chat", "encoded-body"),
    ):
        headers = qoderwork._cosy_headers(provider, body=body, url=url, sse=sse,
                                          model_key="k" if sse else "")
        assert headers["cosy-version"] == "1.1.107-hotfix.5"
        payload_b64 = headers["authorization"][len("Bearer COSY."):].rsplit(".", 1)[0]
        payload = json.loads(base64.b64decode(payload_b64))
        assert payload["cosyVersion"] == "1.1.107-hotfix.5"


def test_chat_headers_carry_cosy_machinecode():
    """0.2.94：聊天头带上账号指纹里的 machine_code（app 的 umid helper 三项一起发）。"""
    provider = _CosyProvider()
    provider.machine_code = "machine-code-test"
    chat = qoderwork._cosy_headers(
        provider, body="encoded-body",
        url="https://gateway.qoder.com.cn/algo/api/v2/chat", sse=True, model_key="k")
    assert chat["cosy-machinecode"] == "machine-code-test"
    # token / type 照旧（三件套一起发）
    assert chat["cosy-machinetoken"] == provider.machine_token
    assert chat["cosy-machinetype"] == provider.machine_type


def test_chat_headers_omit_machinecode_when_missing():
    """缺 machine_code 只少这一个头，绝不因此让已有身份失败（上游同判据）。"""
    provider = _CosyProvider()
    provider.machine_code = ""
    chat = qoderwork._cosy_headers(
        provider, body="x", url="https://gateway.qoder.com.cn/algo/api/v2/chat", sse=True)
    assert "cosy-machinecode" not in chat
    assert chat["cosy-machinetoken"] == provider.machine_token


def test_non_chat_headers_do_not_carry_machinecode():
    """非聊天（模型列表 / 队列状态）沿用原头集：machinecode 只加在 sse 聊天头上。"""
    provider = _CosyProvider()
    provider.machine_code = "machine-code-test"
    plain = qoderwork._cosy_headers(
        provider, body="", url="https://gateway.qoder.com.cn/algo/api/v2/model/list", sse=False)
    assert "cosy-machinecode" not in plain


def test_ensure_machine_fields_backfills_code_without_rotating_identity():
    """旧账号只补 machine_code，不重建已落库并参与签名的 id/token/type。"""
    provider = SimpleNamespace(machine_id="id-1", machine_token="tok-1",
                               machine_type="type-1", machine_code="")
    changed = qoderwork._ensure_machine_fields(provider)
    assert changed is True
    assert provider.machine_id == "id-1"
    assert provider.machine_token == "tok-1"
    assert provider.machine_type == "type-1"
    assert provider.machine_code and len(provider.machine_code) == 18
    # 再跑一次不再改（幂等）
    assert qoderwork._ensure_machine_fields(provider) is False


def test_ensure_machine_fields_rebuilds_whole_set_when_partial():
    """id/token/type 有任一缺失 → 整组重建（含 code），避免半套指纹。"""
    provider = SimpleNamespace(machine_id="", machine_token="tok",
                               machine_type="type", machine_code="")
    assert qoderwork._ensure_machine_fields(provider) is True
    assert provider.machine_id and provider.machine_token and provider.machine_type
    assert provider.machine_code and len(provider.machine_code) == 18


def test_machine_code_is_a_persisted_account_field():
    """machine_code 要进 ACCOUNT_FIELDS 与窄写面，否则每次刷新都会丢。"""
    from providers.code_loader import load_code_provider_class, invalidate_cache
    cls = load_code_provider_class("qoderwork-test", SPEC_PATH.read_text(encoding="utf-8"))
    try:
        assert "machine_code" in cls.ACCOUNT_FIELDS
        provider = _FakeQoder()
        provider.machine_code = "code-1"
        provider.access_token_expires_at_ms = 0
        provider.uid = "uid-1"
        provider.nickname = "n"
        assert qoderwork._credential_fields(provider)["machine_code"] == "code-1"
        assert qoderwork._account_snapshot(provider)["machine_code"] == "code-1"
    finally:
        invalidate_cache("qoderwork-test")


def test_chat_headers_omit_machinecode_when_not_header_safe():
    """非 header-safe（非打印 ASCII / 超 4096）时只少这一个头，不因此失败（上游同判据）。"""
    provider = _CosyProvider()
    provider.machine_code = "code-with\nnewline"
    chat = qoderwork._cosy_headers(
        provider, body="x", url="https://gateway.qoder.com.cn/algo/api/v2/chat", sse=True)
    assert "cosy-machinecode" not in chat
    assert chat["cosy-machinetoken"] == provider.machine_token

    provider.machine_code = "a" * 5000
    chat2 = qoderwork._cosy_headers(
        provider, body="x", url="https://gateway.qoder.com.cn/algo/api/v2/chat", sse=True)
    assert "cosy-machinecode" not in chat2


def test_cosy_headers_machine_identity_triplet_matches_upstream():
    """非聊天请求：ClientIp / MachineId / MachineToken 三处都是 machineId。

    magpie 0.2.94 的 cosyHeaders 就是这么发的（桌面客户端口径）；本 spec 早期移植自
    qoderwork2api(Go)，三处填了三个不同值，与客户端不一致。
    """
    provider = _CosyProvider()
    h = qoderwork._cosy_headers(
        provider, body="",
        url="https://gateway.qoder.com.cn/algo/api/v2/model/list?Encode=1", sse=False)
    assert h["cosy-clientip"] == provider.machine_id
    assert h["cosy-machineid"] == provider.machine_id
    assert h["cosy-machinetoken"] == provider.machine_id
    assert h["cosy-machinetype"] == "5"
    assert h["cosy-clienttype"] == "10"
    assert h["cosy-data-policy"] == "disagree"
    assert h["accept"] == "application/json"
    assert h["cosy-scene"] == "app"
    assert h["cosy-business-product"] == "app"
    assert h["cosy-business-type"] == "agent"
    assert h["cosy-machineos"]


def test_chat_headers_drop_clientip_and_use_device_identity():
    """聊天头是另一套：没有 ClientIp，token/type 用设备身份，Accept 是 SSE。"""
    provider = _CosyProvider()
    h = qoderwork._cosy_headers(
        provider, body="x", url="https://gateway.qoder.com.cn/algo/api/v2/chat", sse=True)
    assert "cosy-clientip" not in h
    assert h["cosy-machinetoken"] == provider.machine_token
    assert h["cosy-machinetype"] == provider.machine_type
    assert h["accept"] == "text/event-stream"
    assert h["cache-control"] == "no-cache"
    # 非聊天独有的几个头在聊天里照样保留（上游 chatHeaders 只是删三件套）
    assert h["cosy-scene"] == "app"


# ---------------- 0.2.95：401/403 + 额度措辞 = 429 额度，不是登录失效（plugins#2332）----------------

def test_envelope_error_403_daily_allowance_is_a_quota_not_a_lapse():
    """国际站实报：403 + 「Daily allowance exhausted…」→ 429，保留原文。"""
    body = json.dumps({
        "message": "Daily allowance exhausted. Confirm to continue at 0.8 times the "
                   "normal model price using credits."})
    err = qoderwork._envelope_error({"body": body, "statusCodeValue": 403})
    assert err["code"] == 429
    assert "Daily allowance exhausted" in err["message"]
    assert "never confirms paying with credits" in err["message"]


def test_envelope_error_401_usage_limit_words_are_a_quota():
    """qodercli 自己认的两句（todayUsageLimitExceeded / usageLimitExceeded）同口径。"""
    for words in ("Billing daily count exceeded", "User quota exhausted"):
        err = qoderwork._envelope_error(
            {"body": json.dumps({"message": words}), "statusCodeValue": 401})
        assert err["code"] == 429, words


def test_envelope_error_403_with_code_105_stays_a_lapse():
    """码 105 = 登录过期，即使文案里碰巧有额度字样也不改成 429。"""
    body = json.dumps({"code": "105", "message": "Login expired"})
    err = qoderwork._envelope_error({"body": body, "statusCodeValue": 403})
    assert err["code"] == 403
    assert "Login expired" in err["message"]


def test_envelope_error_403_plain_lapse_stays_403():
    """没有额度措辞的 403 仍是登录失效，行为不变。"""
    err = qoderwork._envelope_error(
        {"body": json.dumps({"message": "token invalid"}), "statusCodeValue": 403})
    assert err["code"] == 403


def test_envelope_error_429_is_untouched_by_the_allowance_rule():
    """本来就 429 的信封不受影响（这条规则只管 401/403）。"""
    body = json.dumps({"message": "Daily allowance exhausted"})
    err = qoderwork._envelope_error({"body": body, "statusCodeValue": 429})
    assert err["code"] == 429
    assert "never confirms paying with credits" not in err["message"]


# ---------------- 0.2.96：145/146「花 Credits 继续」（plugins#2332）----------------

def _paid_provider(realm: str, switch=None):
    """stream_chat 桩：带渠道配置变量的账号载体（switch 走 channel_config 那层）。"""
    channel_cfg = {"qoder_realm": realm}
    if switch is not None:
        channel_cfg["continue_with_credits"] = switch
    p = SimpleNamespace(
        access_token="dt-t", refresh_token="drt-t", password="drt-t", uid="u1",
        nickname="n", machine_id="m", machine_token="mt", machine_type="mtp",
        base_url="", proxy=None, redis_prefix="q:paid",
        tools_for_payload=lambda tools: tools or [],
        _make_session=lambda *a, **k: None,
        _channel={"channel_config": channel_cfg},
    )
    return p


def test_paid_confirm_codes_are_only_145_and_146():
    """147（专属加油包将尽）不算额度用尽，上游明确排除。"""
    assert qoderwork.PAID_CONFIRM_CODES == {"145", "146"}
    assert qoderwork._paid_confirm_code("145") == "145"
    assert qoderwork._paid_confirm_code(146) == "146"
    assert qoderwork._paid_confirm_code("147") == ""
    assert qoderwork._paid_confirm_code(None) == ""


def test_paid_switch_defaults_off_and_only_on_cn_and_intl():
    """开关默认关；只有 Qoder CN / Global 两个站提供（团队版与 QwenWork 没有）。"""
    assert qoderwork._paid_continue_on(_paid_provider("cn")) is False
    assert qoderwork._paid_continue_on(_paid_provider("cn", False)) is False
    # 渠道配置变量按声明 type=bool 落库（真 bool）与字符串两种形态都认
    assert qoderwork._paid_continue_on(_paid_provider("cn", True)) is True
    assert qoderwork._paid_continue_on(_paid_provider("intl", "true")) is True
    # 团队版没有这个开关：就算渠道配置里写了 true 也不认
    assert qoderwork._paid_continue_on(_paid_provider("team", True)) is False


def test_account_schema_declares_paid_switch_as_bool_default_off():
    schema = qoderwork.QoderWorkChannel.account_schema()
    var = next(v for v in schema["channel_config"]
               if v["key"] == qoderwork.PAID_CHANNEL_KEY)
    assert var["type"] == "bool"
    assert var["default"] is False
    assert "Credits" in var["help"]["zh"]


def test_envelope_error_145_and_146_are_quota_with_paid_confirm():
    """145/146 → 429 额度 + Qoder 原话；带标记交重发层（不是登录失效、不是参数错）。"""
    for code in ("145", "146"):
        body = json.dumps({"code": code,
                           "message": "Free usage limit reached for this model"})
        err = qoderwork._envelope_error({"body": body, "statusCodeValue": 403})
        assert err["code"] == 429, code
        assert err["_paid_confirm"] == code
        assert "usage limit reached" in err["message"]
        assert "Free usage limit reached for this model" in err["message"]


def test_paid_confirm_refusal_reads_http_body_and_wrapper():
    """HTTP 面（send_sse_request 非 200）同样认 145/146；外层 HTTP/message 信封也下钻。"""
    code, said = qoderwork._paid_confirm_refusal(
        403, json.dumps({"code": "146", "message": "Daily free usage limit reached"}))
    assert code == "146" and "Daily free usage limit reached" in said
    wrapped = json.dumps({"code": "403",
                          "message": json.dumps({"code": "145", "message": "x"})})
    assert qoderwork._paid_confirm_refusal(403, wrapped)[0] == "145"
    # 别的码不碰（105 = 登录过期，147 = 加油包将尽）
    for other in ("105", "147"):
        assert qoderwork._paid_confirm_refusal(
            403, json.dumps({"code": other, "message": "x"}))[0] == ""
    assert qoderwork._paid_confirm_refusal(200, "{}")[0] == ""


def test_paid_confirm_message_names_the_channel_switch():
    off = qoderwork._paid_confirm_message("145", "Free usage limit reached", retried=False)
    assert "usage limit reached" in off and "Free usage limit reached" in off
    assert qoderwork.PAID_CHANNEL_KEY in off
    on = qoderwork._paid_confirm_message("145", "Free usage limit reached", retried=True)
    assert qoderwork.PAID_HEADER in on            # 重发过一次又被拒：说清试过了
    assert qoderwork.PAID_CHANNEL_KEY not in on


def test_stream_chat_paid_switch_on_resends_once_with_header(monkeypatch):
    """开关开着：145 之后带 Cosy-Paid-Confirmed 重发一次，第二次正常出正文。"""
    refused = qoderwork.HTTPException(
        status_code=403,
        detail=json.dumps({"code": "145", "message": "Free usage limit reached for this model"}))
    ok_stream = [
        _sse_line({"choices": [{"delta": {"content": "ok"}}]}),
        _sse_line({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
        _sse_line("[DONE]"),
    ]
    p, posts, _gets = _stream_provider(monkeypatch, sse_buckets=[refused, ok_stream], status_gets=[])
    _fast_sleep(monkeypatch)
    p._channel = {"channel_config": {"qoder_realm": "cn", "continue_with_credits": True}}
    seen_headers = []
    orig_sse = p.send_sse_request

    async def capture(method, url, headers, **kw):
        seen_headers.append(dict(headers))
        async for item in orig_sse(method, url, headers, **kw):
            yield item

    monkeypatch.setattr(p, "send_sse_request", capture, raising=False)

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "hi"}],
            client_session_id="s1")]

    frames = asyncio.run(collect())
    assert len(posts) == 2
    assert qoderwork.PAID_HEADER not in seen_headers[0]           # 第一次不带
    assert seen_headers[1][qoderwork.PAID_HEADER] == "true"      # 重发带
    assert any(isinstance(f, dict) and f.get("content") == "ok" for f in frames)


def test_stream_chat_paid_switch_off_raises_429_and_says_where(monkeypatch):
    """开关关着：**不重发**，直接 429 额度，文案说清开关在哪（绝不替用户确认花钱）。"""
    from fastapi import HTTPException as _HE
    refused = _HE(status_code=403,
                  detail=json.dumps({"code": "146",
                                     "message": "Daily free usage limit reached"}))
    p, posts, _gets = _stream_provider(monkeypatch, sse_buckets=[refused], status_gets=[])
    _fast_sleep(monkeypatch)
    p._channel = {"channel_config": {"qoder_realm": "cn"}}

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "hi"}],
            client_session_id="s1")]

    import pytest as _pytest
    with _pytest.raises(Exception) as ei:
        asyncio.run(collect())
    exc = ei.value
    assert getattr(exc, "kind", "") == "quota_exhausted"
    assert getattr(exc, "status_code", 0) == 429
    detail = str(getattr(exc, "detail", "") or exc)
    assert "usage limit reached" in detail
    assert qoderwork.PAID_CHANNEL_KEY in detail
    assert len(posts) == 1                                        # 没有重发


def test_stream_chat_paid_second_refusal_is_429(monkeypatch):
    """重发一次又被拒：不再重发，429 说清「带确认试过了仍被拒」。"""
    from fastapi import HTTPException as _HE
    refused = _HE(status_code=403,
                  detail=json.dumps({"code": "145",
                                     "message": "Free usage limit reached for this model"}))
    p, posts, _gets = _stream_provider(monkeypatch, sse_buckets=[refused, refused], status_gets=[])
    _fast_sleep(monkeypatch)
    p._channel = {"channel_config": {"qoder_realm": "cn", "continue_with_credits": True}}

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "hi"}],
            client_session_id="s1")]

    import pytest as _pytest
    with _pytest.raises(Exception) as ei:
        asyncio.run(collect())
    exc = ei.value
    assert getattr(exc, "status_code", 0) == 429
    detail = str(getattr(exc, "detail", "") or exc)
    assert qoderwork.PAID_HEADER in detail
    assert len(posts) == 2


def test_stream_chat_paid_envelope_145_resends_with_header(monkeypatch):
    """200-SSE 信封里的 145 与 HTTP 面同判：开关开着带确认重发一次。"""
    bad = _sse_line({"code": "145", "message": "Free usage limit reached"}, status_value=403)
    ok_stream = [
        _sse_line({"choices": [{"delta": {"content": "ok"}}]}),
        _sse_line("[DONE]"),
    ]
    p, posts, _gets = _stream_provider(monkeypatch, sse_buckets=[[bad], ok_stream], status_gets=[])
    _fast_sleep(monkeypatch)
    p._channel = {"channel_config": {"qoder_realm": "intl", "continue_with_credits": True}}
    seen_headers = []
    orig_sse = p.send_sse_request

    async def capture(method, url, headers, **kw):
        seen_headers.append(dict(headers))
        async for item in orig_sse(method, url, headers, **kw):
            yield item

    monkeypatch.setattr(p, "send_sse_request", capture, raising=False)

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "hi"}],
            client_session_id="s1")]

    frames = asyncio.run(collect())
    assert len(posts) == 2
    assert seen_headers[1][qoderwork.PAID_HEADER] == "true"
    assert any(isinstance(f, dict) and f.get("content") == "ok" for f in frames)


def test_stream_chat_paid_resend_keeps_request_set_id(monkeypatch):
    """重发只换 request_id / chat_record_id，request_set_id 不变（官方「继续」形态）。"""
    refused = qoderwork.HTTPException(
        status_code=403, detail=json.dumps({"code": "145", "message": "x"}))
    ok_stream = [_sse_line({"choices": [{"delta": {"content": "ok"}}]}), _sse_line("[DONE]")]
    p, posts, _gets = _stream_provider(monkeypatch, sse_buckets=[refused, ok_stream], status_gets=[])
    _fast_sleep(monkeypatch)
    p._channel = {"channel_config": {"qoder_realm": "cn", "continue_with_credits": True}}
    bodies = []
    orig_sse = p.send_sse_request

    async def capture(method, url, headers, **kw):
        raw = kw.get("data")
        if isinstance(raw, (bytes, bytearray)):
            bodies.append(json.loads(qoderwork._qoder_decode(raw.decode("utf-8"))))
        async for item in orig_sse(method, url, headers, **kw):
            yield item

    monkeypatch.setattr(p, "send_sse_request", capture, raising=False)

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "hi"}],
            client_session_id="s1")]

    asyncio.run(collect())
    assert len(bodies) == 2
    assert bodies[0]["request_set_id"] == bodies[1]["request_set_id"]
    assert bodies[0]["request_id"] != bodies[1]["request_id"]
    assert bodies[0]["chat_record_id"] != bodies[1]["chat_record_id"]


def test_stream_chat_paid_after_content_delivered_does_not_resend(monkeypatch):
    """内容已经交付给客户端后再撞见 145：**不重发**（重发会把半截回答发两遍），按 429 报。"""
    content = _sse_line({"choices": [{"delta": {"content": "half"}}]})
    refused = _sse_line({"code": "145", "message": "Free usage limit reached"}, status_value=403)
    p, posts, _gets = _stream_provider(monkeypatch, sse_buckets=[[content, refused]],
                                       status_gets=[])
    _fast_sleep(monkeypatch)
    p._channel = {"channel_config": {"qoder_realm": "cn", "continue_with_credits": True}}

    async def collect():
        return [f async for f in qoderwork.QoderWorkChannel.stream_chat(
            p, "DeepSeek V4 Flash", [{"role": "user", "content": "hi"}],
            client_session_id="s1")]

    import pytest as _pytest
    with _pytest.raises(Exception) as ei:
        asyncio.run(collect())
    exc = ei.value
    assert getattr(exc, "status_code", 0) == 429
    assert getattr(exc, "kind", "") == "quota_exhausted"
    assert len(posts) == 1                                    # 没有第二次 POST
