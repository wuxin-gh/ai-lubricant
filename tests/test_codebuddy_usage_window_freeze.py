"""CodeBuddy 429 code=6004 用量频控 → TemporaryFreeze（冻结到上游重置时刻）契约。

现网样本（2026-11-03）：
  ✗[429] [openai] {"code":6004,"msg":"usage exceeds frequency limit, but don't worry,
  your usage will reset at 2026-11-03 22:34:07 UTC+8, alternatively, you can switch
  to the other models to continue using it.","requestId":"4c301364-a118-4f28-86b0-..."}

锁四件事：
1. 6004 / "usage exceeds frequency limit" 的 429 必须分类成 TemporaryFreeze（429 原码
   透传），秒数按 msg 里「will reset at <时刻>」精算（+缓冲），不再裸 429 撞框架老规则表；
2. 时刻缺时区后缀按 UTC+8（与签到日历 _CST 同源）、带 UTC/GMT 偏移按偏移算；
3. 时刻缺失/已过/解析不出 → 60s 兜底冷却（小步自愈，不当裸 429 交回框架瞎猜）；
4. 邻接分类不回归：14018 → QuotaExhausted、401/403 → CredentialInvalid、认不出的
   429 → None；6004 判定在 14018 之前（requestId 偶含 "14018" 子串不得带偏）。

原始 spec 类走独立 exec（鸭子类型，不依赖 PG/Redis）；specs/ 在 .gitignore 内、
由使用者自持，文件不存在时整模块跳过。
"""
from __future__ import annotations

import json
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import HTTPException

from providers.base import CredentialInvalid, QuotaExhausted, TemporaryFreeze

_SPEC_PATH = Path(__file__).resolve().parent.parent / "specs" / "channels" / "codebuddy_code_channel.py"
if not _SPEC_PATH.exists():
    pytest.skip(f"{_SPEC_PATH.name} 不存在（使用者自持）", allow_module_level=True)

_CST = timezone(timedelta(hours=8))
_GRACE = 5  # 与 spec 的 _USAGE_RESET_GRACE_SECONDS 对齐（行为由用例本身验证）


@pytest.fixture(scope="module")
def mod():
    module = types.ModuleType("codebuddy_usage_window_freeze_module")
    module.__file__ = str(_SPEC_PATH)
    exec(compile(_SPEC_PATH.read_text(encoding="utf-8"), "<codebuddy-usage-freeze>", "exec"),
         module.__dict__)
    return module


def _reset_msg(seconds_ahead: float, *, suffix: str = " UTC+8") -> str:
    """造一条「usage will reset at <now+seconds> UTC+8」的 6004 文案。"""
    target = (datetime.now(_CST) + timedelta(seconds=seconds_ahead)).replace(microsecond=0)
    return (f"usage exceeds frequency limit, but don't worry, your usage will reset at "
            f"{target.strftime('%Y-%m-%d %H:%M:%S')}{suffix}, alternatively, you can "
            f"switch to the other models to continue using it.")


def _envelope(msg: str, code: int = 6004, request_id: str = "4c301364-a118-4f28-86b0-9823ecb72256") -> str:
    return json.dumps({"code": code, "msg": msg, "requestId": request_id},
                      ensure_ascii=False)


def test_6004_envelope_freezes_until_reset_time(mod):
    """429 code=6004 → TemporaryFreeze，秒数 ≈ 上游重置时刻-now(+缓冲)，429/detail 原样透传。"""
    detail = _envelope(_reset_msg(3600))
    exc = mod.CodeBuddyIntlChannel._classify_chat_error(HTTPException(429, detail))
    assert isinstance(exc, TemporaryFreeze)
    assert exc.status_code == 429                    # 上游状态码逐条保持（铁律）
    assert exc.detail == detail                      # 客户端协议零变化：原文透传
    seconds = (exc.freeze or {}).get("seconds")
    assert isinstance(seconds, int) and 3600 - 2 <= seconds <= 3600 + _GRACE + 2


def test_6004_marker_phrase_without_envelope_code_also_freezes(mod):
    """detail 不是纯 JSON（文本带业务文案）时按固定文案锚定，同样冻结到重置时刻。"""
    detail = f"HTTP 429 upstream: {_reset_msg(600)}"
    exc = mod.CodeBuddyIntlChannel._classify_chat_error(HTTPException(429, detail))
    assert isinstance(exc, TemporaryFreeze)
    assert 600 - 2 <= exc.freeze["seconds"] <= 600 + _GRACE + 2


def test_reset_time_without_tz_suffix_defaults_to_utc8(mod):
    """时刻缺时区后缀按 UTC+8 解析（否则会差 8 小时）。"""
    msg = _reset_msg(3600, suffix="")
    exc = mod.CodeBuddyIntlChannel._classify_chat_error(
        HTTPException(429, _envelope(msg, request_id="plain-text-req")))
    assert isinstance(exc, TemporaryFreeze)
    assert 3600 - 2 <= exc.freeze["seconds"] <= 3600 + _GRACE + 2


def test_reset_time_gmt_offset_variant(mod):
    """「GMT+08:00」形态同样可解析。"""
    msg = _reset_msg(1800, suffix=" GMT+08:00")
    exc = mod.CodeBuddyIntlChannel._classify_chat_error(HTTPException(429, _envelope(msg)))
    assert isinstance(exc, TemporaryFreeze)
    assert 1800 - 2 <= exc.freeze["seconds"] <= 1800 + _GRACE + 2


def test_dict_detail_normalized_error_envelope(mod):
    """detail 已被框架归一成 ``{"error": {...}}`` dict 信封时同样命中（error.code + message）。"""
    detail = {"error": {"code": "6004", "message": _reset_msg(1200), "type": "upstream_error"}}
    exc = mod.CodeBuddyIntlChannel._classify_chat_error(HTTPException(429, detail))
    assert isinstance(exc, TemporaryFreeze)
    assert 1200 - 2 <= exc.freeze["seconds"] <= 1200 + _GRACE + 2


def test_unparseable_reset_time_falls_back_to_60s(mod):
    """6004 但 msg 里没有可解析的重置时刻 → 60s 兜底冷却（不裸 429 交回框架）。"""
    detail = _envelope("usage exceeds frequency limit, please retry later.")
    exc = mod.CodeBuddyIntlChannel._classify_chat_error(HTTPException(429, detail))
    assert isinstance(exc, TemporaryFreeze)
    assert exc.freeze["seconds"] == 60


def test_past_reset_time_falls_back_to_60s(mod):
    """重置时刻已过（时钟偏差/陈旧文案）→ 同样 60s 兜底，不产生 0/负秒冻结。"""
    detail = _envelope(_reset_msg(-3600))
    exc = mod.CodeBuddyIntlChannel._classify_chat_error(HTTPException(429, detail))
    assert isinstance(exc, TemporaryFreeze)
    assert exc.freeze["seconds"] == 60


def test_6004_takes_precedence_over_14018_substring_in_request_id(mod):
    """6004 判定在前：requestId 偶含 "14018" 子串不得把 6004 带偏成 QuotaExhausted。"""
    detail = _envelope(_reset_msg(900), code=6004, request_id="req-14018-not-credits")
    exc = mod.CodeBuddyIntlChannel._classify_chat_error(HTTPException(429, detail))
    assert isinstance(exc, TemporaryFreeze)
    assert not isinstance(exc, QuotaExhausted)


def test_14018_credits_exhausted_still_quota(mod):
    """邻接不回归：429 code=14018「Credits exhausted」→ QuotaExhausted（签到恢复）。"""
    detail = _envelope("Credits exhausted", code=14018)
    exc = mod.CodeBuddyIntlChannel._classify_chat_error(HTTPException(429, detail))
    assert isinstance(exc, QuotaExhausted)
    assert exc.status_code == 429


def test_401_still_credential_invalid(mod):
    """邻接不回归：401 → CredentialInvalid。"""
    exc = mod.CodeBuddyIntlChannel._classify_chat_error(HTTPException(401, "unauthorized"))
    assert isinstance(exc, CredentialInvalid)
    assert exc.status_code == 401


def test_unrecognized_429_still_returns_none(mod):
    """认不出的 429（如 11101 非流式错）返回 None，交框架统一归一（行为不变）。"""
    assert mod.CodeBuddyIntlChannel._classify_chat_error(
        HTTPException(429, _envelope("Non-stream chat request is currently not supported", code=11101))) is None
    assert mod.CodeBuddyIntlChannel._classify_chat_error(
        HTTPException(500, "backend timeout")) is None
