"""OfficeAce spec 的 reasoning_effort 逐模型收口（请求日志 #767055 那一族）。

背景：华为 MaaS 网关**逐模型**校验 reasoning_effort 的合法档位，给一个该模型不收的档位
会把整条请求顶成 ``400 ModelArts.81001 "API 调用参数有误"``。实测 ch-35 租户上
glm-5.3-flash 160/160 全 400、同请求 deepseek 全通（唯一变量就是模型名 + 档位）。

锁四条行为：
1. 档位在该模型名单里 → 原样透传；
2. 档位不在名单里 → 删字段再发（不整条 400）；
3. 模型不在表里 → 不动（保留老透传行为，别把没实测的模型改坏）；
4. 兜底：上游仍回 81001 → 去掉 reasoning_effort 重发一次，且**绝不注入 thinking**
   （glm-5.3 系列不收 thinking，注入了就是把「档位 400」换成「字段 400」）。

specs/ 在 .gitignore 内、由使用者自持，文件不存在时整个模块跳过。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from providers.code_loader import invalidate_cache, load_code_provider_class

_SPEC_PATH = Path(__file__).resolve().parent.parent / "specs" / "channels" / "officeace_code_channel.py"

if not _SPEC_PATH.exists():
    pytest.skip("specs/channels/officeace_code_channel.py 不存在（使用者自持）", allow_module_level=True)

_SOURCE = _SPEC_PATH.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def channel_cls():
    cls = load_code_provider_class("officeace-effort-test", _SOURCE)
    yield cls
    invalidate_cache("officeace-effort-test")


class _FakeSSE:
    """假 send_sse_request：记录每次出站 body，按序回放预设的「每轮帧或异常」。"""

    def __init__(self, rounds):
        # rounds: list[ list[str] | Exception ] —— 每次调用消费一轮
        self.rounds = list(rounds)
        self.calls: list[dict] = []

    def __call__(self, method, url, headers, **kwargs):
        raw = kwargs.get("data")
        try:
            body = json.loads(raw) if isinstance(raw, (bytes, bytearray)) else raw
        except Exception:  # noqa: BLE001 - 测试辅助，解析失败就原样记
            body = raw
        self.calls.append({"method": method, "url": url, "headers": headers, "body": body})
        outcome = self.rounds[min(len(self.calls) - 1, len(self.rounds) - 1)]

        async def _gen():
            if isinstance(outcome, Exception):
                raise outcome
            for frame in outcome:
                yield frame

        return _gen()


def _sse_chunk(content: str = "", finish: str | None = None) -> str:
    delta = {"content": content} if content else {}
    choice = {"index": 0, "delta": delta}
    if finish:
        choice["finish_reason"] = finish
    payload = {"id": "chatcmpl-1", "object": "chat.completion.chunk",
               "created": 1, "model": "auto", "choices": [choice]}
    return f"data: {json.dumps(payload)}\n\n"


def _make_provider(channel_cls):
    """最小可转发实例：网关基址 + 一对网关凭据（is_init 的充分条件）。"""
    p = channel_cls(username="acct-effort", password="")
    p.gateway_base_url = "https://modelgw-test.example.com/v2"
    p.model_app_key = "k" * 32
    p.model_app_secret = "s" * 32
    return p


def _run_stream(channel_cls, p, model_id, fake, **kwargs):
    p.send_sse_request = fake
    hook = channel_cls._spec_hooks["stream_chat"]
    messages = [{"role": "user", "content": "hi"}]

    async def _collect():
        return [frame async for frame in hook(p, model_id, messages, **kwargs)]

    return asyncio.run(_collect())


# ---- 1. 合法档位原样透传 ---------------------------------------------------

def test_allowed_level_is_passed_through(channel_cls):
    """glm-5.3-flash 收 high → 原样发出（不删、不注入 thinking）。"""
    p = _make_provider(channel_cls)
    fake = _FakeSSE([[_sse_chunk("ok", finish="stop")]])

    _run_stream(channel_cls, p, "glm-5.3-flash", fake, reasoning_effort="high")

    assert len(fake.calls) == 1
    body = fake.calls[0]["body"]
    assert body["reasoning_effort"] == "high"
    assert "thinking" not in body


# ---- 2. 不合法档位删字段 ---------------------------------------------------

def test_disallowed_level_is_pruned(channel_cls):
    """glm-5.3-flash 不收 medium → 删掉 reasoning_effort 再发，且**不注入 thinking**。

    glm-5.3 系列本身不收 thinking（spec 坑 2），注入会把「档位 400」换成「字段 400」。
    """
    p = _make_provider(channel_cls)
    fake = _FakeSSE([[_sse_chunk("ok", finish="stop")]])

    _run_stream(channel_cls, p, "glm-5.3-flash", fake, reasoning_effort="medium")

    assert len(fake.calls) == 1
    body = fake.calls[0]["body"]
    assert "reasoning_effort" not in body
    assert "thinking" not in body


def test_disallowed_level_xhigh_pruned(channel_cls):
    """xhigh 同样不在 glm-5.3-flash 名单（只有 none/low/high/max）→ 删。"""
    p = _make_provider(channel_cls)
    fake = _FakeSSE([[_sse_chunk("ok", finish="stop")]])

    _run_stream(channel_cls, p, "glm-5.3-flash", fake, reasoning_effort="xhigh")

    assert "reasoning_effort" not in fake.calls[0]["body"]


def test_deepseek_keeps_medium(channel_cls):
    """deepseek-v4.1-flash 收 medium → 保留（证明表是逐模型、不是一刀切）。"""
    p = _make_provider(channel_cls)
    fake = _FakeSSE([[_sse_chunk("ok", finish="stop")]])

    _run_stream(channel_cls, p, "deepseek-v4.1-flash", fake, reasoning_effort="medium")

    assert fake.calls[0]["body"]["reasoning_effort"] == "medium"


# ---- 3. 表外模型不动 -------------------------------------------------------

def test_unlisted_model_keeps_effort(channel_cls):
    """表里没有的模型（未实测的新上架）→ 不动，沿用透传老行为。"""
    p = _make_provider(channel_cls)
    fake = _FakeSSE([[_sse_chunk("ok", finish="stop")]])

    _run_stream(channel_cls, p, "some-brand-new-model", fake, reasoning_effort="medium")

    assert fake.calls[0]["body"]["reasoning_effort"] == "medium"


# ---- 4. 81001 兜底重发 -----------------------------------------------------

def _http_exc(status: int, detail: str):
    from fastapi import HTTPException
    return HTTPException(status_code=status, detail=detail)


def test_81001_retries_without_effort(channel_cls):
    """表里没有的模型仍回 81001 → 去掉 reasoning_effort 重发一次，第二次成功。"""
    p = _make_provider(channel_cls)
    err = _http_exc(400, json.dumps(
        {"error": {"code": "ModelArts.81001", "message": "API 调用参数有误，请检查文档。"}}))
    fake = _FakeSSE([err, [_sse_chunk("recovered", finish="stop")]])

    frames = _run_stream(channel_cls, p, "some-brand-new-model", fake,
                         reasoning_effort="high")

    assert len(fake.calls) == 2
    assert fake.calls[0]["body"]["reasoning_effort"] == "high"     # 第一发带档位
    assert "reasoning_effort" not in fake.calls[1]["body"]          # 重发去掉
    assert "thinking" not in fake.calls[1]["body"]                  # 绝不注入 thinking
    assert any(f.get("content") == "recovered" for f in frames)


def test_81001_retries_only_once(channel_cls):
    """第二次仍 81001 → 不再重发（只重试一次），异常上抛。"""
    p = _make_provider(channel_cls)
    err = _http_exc(400, json.dumps(
        {"error": {"code": "ModelArts.81001", "message": "API 调用参数有误"}}))
    fake = _FakeSSE([err, err, [_sse_chunk("never", finish="stop")]])

    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        _run_stream(channel_cls, p, "some-brand-new-model", fake, reasoning_effort="high")

    assert len(fake.calls) == 2


def test_81001_without_effort_does_not_retry(channel_cls):
    """请求本来就没带 reasoning_effort → 81001 不触发重发（无字段可去），直接上抛。"""
    p = _make_provider(channel_cls)
    err = _http_exc(400, json.dumps(
        {"error": {"code": "ModelArts.81001", "message": "API 调用参数有误"}}))
    fake = _FakeSSE([err, [_sse_chunk("never", finish="stop")]])

    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        _run_stream(channel_cls, p, "glm-5.3-flash", fake)

    assert len(fake.calls) == 1


def test_too_large_400_does_not_retry(channel_cls):
    """体积超限（81113）虽然是 400，但不是参数形态拒绝 → 不重发（换号才有意义）。"""
    p = _make_provider(channel_cls)
    err = _http_exc(400, "messages max size is: 5000 (81113)")
    fake = _FakeSSE([err, [_sse_chunk("never", finish="stop")]])

    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        _run_stream(channel_cls, p, "some-brand-new-model", fake, reasoning_effort="high")

    assert len(fake.calls) == 1


# ---- 5. 帧已吐出后不重发 ---------------------------------------------------

def test_no_retry_after_frames_emitted(channel_cls):
    """已吐出过帧再遇 81001 不重发（会把回复接反），直接上抛。

    用「先吐一帧、随后抛错」的假流模拟中途失败。
    """
    p = _make_provider(channel_cls)
    err = _http_exc(400, json.dumps({"error": {"code": "ModelArts.81001"}}))

    class _MidFailSSE(_FakeSSE):
        def __call__(self, method, url, headers, **kwargs):
            self.calls.append({"body": json.loads(kwargs["data"])})

            async def _gen():
                yield _sse_chunk("partial")
                raise err

            return _gen()

    fake = _MidFailSSE([])
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        _run_stream(channel_cls, p, "some-brand-new-model", fake, reasoning_effort="high")

    assert len(fake.calls) == 1
