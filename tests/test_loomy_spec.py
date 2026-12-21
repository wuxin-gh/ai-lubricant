"""Loomy spec 本地 smoke tests（积分展示、积分接口域名、多模态透传）。

specs/ 是可复制的本地源料目录，在干净部署中可能不存在；缺省时跳过。
"""

import importlib.util
from pathlib import Path

import pytest

SPEC_PATH = Path(__file__).resolve().parents[1] / "specs" / "channels" / "loomy_code_channel.py"
if not SPEC_PATH.exists():
    pytest.skip("local Loomy spec source is not present", allow_module_level=True)

_spec = importlib.util.spec_from_file_location("loomy_spec_under_test", SPEC_PATH)
assert _spec and _spec.loader
loomy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(loomy)


def test_points_base_is_production_chat_host():
    """积分接口必须走生产 chat 域（loomyad.xunfei.cn），不是 ossptest 测试环境。

    2026-09-30 实测：ossptest.voicecloud.cn 对生产 session 永远回 100002「登录已失效」，
    导致五账号 quota_text 全空、额度列不显示——session 其实有效。
    """
    assert loomy.POINTS_BASE == "https://loomyad.xunfei.cn"
    assert loomy.POINTS_RECORDS_PATH == "/api/v1/points/records"
    assert "ossptest" not in loomy.POINTS_BASE


def test_format_points_leads_with_available_balance():
    """availableBalance 优先：上游每日积分不累计进 balance（实测常年为 0），
    只看 balance 会把有额度的号显示成 0。"""
    assert loomy._format_points({"available_balance": 1655, "balance": 0, "daily_balance": 1655}) == "积分 1,655（今日 1,655）"
    # 老版式无 available_balance 时回退到 balance
    assert loomy._format_points({"balance": 12345, "daily_balance": None}) == "积分 12,345"
    assert loomy._format_points({}) == "积分未知"


def test_format_points_preserves_zero_as_valid():
    """0 是有意义的值（真没额度），不能塌成「积分未知」。"""
    assert loomy._format_points({"available_balance": 0, "balance": 0, "daily_balance": 0}) == "积分 0（今日 0）"


def test_name_multiplier_only_matches_parenthesized_marker():
    """倍率只认括号内的 (xN.N)：Loomy 把倍率拼在显示名里，但模型名里也有版本号
    （"Spark X2.5（限时免费）"），不能把 X2.5 误当倍率。"""
    assert loomy._name_multiplier("DeepSeek V4.1 Flash(x2.0)") == 2.0
    assert loomy._name_multiplier("MiniMax M3 （x4.0）") == 4.0
    assert loomy._name_multiplier("qwen 3.8 flash（x0.8）") == 0.8
    assert loomy._name_multiplier("Qwen 3.8 Max (x12.0)") == 12.0
    # 模型名里的版本号（不在括号内）不算倍率；限时免费无 xN。
    assert loomy._name_multiplier("Spark X2.5（限时免费）") is None
    assert loomy._name_multiplier("DeepSeek V4 Flash 0731") is None
    assert loomy._name_multiplier("") is None
    assert loomy._name_multiplier(None) is None


def test_model_entry_extracts_multiplier_from_upstream_name():
    """在线 /models 的倍率在 raw.name 里，_model_entry 要把它提成行顶层 cost_multiplier
    （管理端「其他信息」列渲染）；静态快照显示名无 xN 时不塞该键。"""
    class _P:
        PROVIDER_NAME = "loomy"

    entry = loomy._model_entry(_P(), "MiniMax-M3", {"id": "MiniMax-M3", "name": "MiniMax M3 （x4.0）"})
    assert entry["cost_multiplier"] == 4.0
    # 上游名无倍率、静态名也无 → 不塞键（列留空，不臆造 1.0）
    plain = loomy._model_entry(_P(), "plain", {"id": "plain", "name": "Plain Model"})
    assert "cost_multiplier" not in plain


def test_model_entry_composes_description_from_real_fields():
    """Loomy 上游无 description 字段：_model_entry 用真实字段（上下文/输出/能力）拼一句
    「情况文字」进 _model_desc；显示名单独进 _model_name（原样含 xN/限时免费后缀，不剥），
    两者不重复，否则同一行出现两遍名字。"""
    class _P:
        PROVIDER_NAME = "loomy"

    raw = {"id": "MiniMax-M3", "name": "MiniMax M3 （x4.0）", "context_length": 1048576,
           "max_output_tokens": 512000,
           "capabilities": {"reasoning": True, "vision": True, "function_calling": True,
                            "input_modalities": ["text", "image", "video"]}}
    entry = loomy._model_entry(_P(), "MiniMax-M3", raw)
    # 名称 = 上游原样（含 （x4.0） 后缀，不剥）
    assert entry["_model_name"] == "MiniMax M3 （x4.0）"
    desc = entry["_model_desc"]
    # 说明只放上下文/输出/能力（数字紧凑写法），名字不再进说明（另有「名称」条目）
    assert "上下文 1M" in desc and "输出 512K" in desc
    assert "思考" in desc and "视觉" in desc and "视频输入" in desc
    assert "MiniMax M3" not in desc
    assert "x4.0" not in desc
    assert entry["cost_multiplier"] == 4.0

    # 限时免费：标记随名称原样保留（名称条目），说明里没有名字、无 xN 则不塞倍率
    free = loomy._model_entry(_P(), "spark-x",
                              {"id": "spark-x", "name": "Spark X2.5（限时免费）",
                               "context_length": 262144, "max_output_tokens": 65536,
                               "capabilities": {"reasoning": True, "function_calling": True,
                                                "input_modalities": ["text"]}})
    assert free["_model_name"] == "Spark X2.5（限时免费）"
    assert "限时免费" not in free["_model_desc"]
    assert "cost_multiplier" not in free


def test_model_entry_static_snapshot_still_describes():
    """静态兜底路径（raw=None）：名称取快照显示名，上下文/输出/工具调用来自 MODEL_SNAPSHOT
    元组合成 raw 补给说明；图像类无上下文/输出/工具调用时说明为空（不显示「说明 —」），
    但名称仍在。"""
    class _P:
        PROVIDER_NAME = "loomy"

    entry = loomy._model_entry(_P(), "GLM-5.3-Flash", None, name="GLM 5.3 Flash",
                               context=1048576, output=131072, tool_call=True)
    assert entry["_model_name"] == "GLM 5.3 Flash"
    assert "上下文 1M" in entry["_model_desc"] and "工具调用" in entry["_model_desc"]
    assert "GLM 5.3 Flash" not in entry["_model_desc"]
    img = loomy._model_entry(_P(), "qwen-image-3.0-pro", None, name="Qwen Image 3.0 Pro",
                             context=0, output=0, tool_call=False)
    # 无上下文/输出/能力可拼 → 说明留空，前端不渲染该条目；名称照常
    assert not img.get("_model_desc")
    assert img["_model_name"] == "Qwen Image 3.0 Pro"


def test_loomy_declares_model_info_columns():
    """account_schema 必须声明 名称 + 说明 + 倍率 三列，且名称排最前，
    管理端模型 tab 才渲染「其他信息」。"""
    schema = loomy.LoomyCodeChannel.account_schema()
    cols = schema.get("model_info_columns", [])
    keys = [c["key"] for c in cols]
    assert keys[0] == "_model_name"
    assert "_model_desc" in keys and "cost_multiplier" in keys


# ==================== 多模态：图片纯透传（上游 0.1.4，#811）====================

def test_loomy_loads_through_code_loader():
    """spec 能被代码渠道加载器真加载（单公开类 + 至少一个可识别钩子，§1 硬约束）。"""
    from providers.code_loader import load_code_provider_class, invalidate_cache
    source = SPEC_PATH.read_text(encoding="utf-8")
    try:
        cls = load_code_provider_class("loomy-sync-test", source)
        hooks = cls._spec_hooks
        assert {"base_url", "build_url", "account_schema", "fetch_models",
                "refresh_auth", "perform_action", "check_message",
                "stream_chat", "non_stream_chat"} <= set(hooks)
    finally:
        invalidate_cache("loomy-sync-test")


def test_loomy_spec_hooks_contract():
    """spec 层的消息塑形收口在唯一 payload 钩子里（思考档折叠 + 旧 DeepSeek 图片标记，
    对齐 magpie）。stream_chat/non_stream_chat 存在但**只做错误出口语义化**（积分不足 →
    QuotaExhausted），不碰消息内容；parse_chunk/headers 仍不得有。

    历史沿革：2026-11-13 前本 spec 无 payload 钩子；cb760f1 起思考档折叠与图片标记
    收进 payload；2026-11-18 加 stream_chat/non_stream_chat 薄包装（仅错误分类出口）。"""
    # stream_chat/non_stream_chat 是积分不足语义化的薄包装（不解析/不改消息）
    assert hasattr(loomy.LoomyCodeChannel, "stream_chat")
    assert hasattr(loomy.LoomyCodeChannel, "non_stream_chat")
    assert hasattr(loomy.LoomyCodeChannel, "payload"), "思考档折叠 + 旧线图片标记收口在 payload"
    for hook in ("parse_chunk", "headers"):
        assert not hasattr(loomy.LoomyCodeChannel, hook), hook
    # 无整段标记转换：magpie 的转换函数名（toTagText/rewriteImagesToTags）的代码级
    # 引用都不得出现；prefersTagFormat 是唯一允许的精确匹配入口（docstring 协议说明不算）
    import ast

    tree = ast.parse(SPEC_PATH.read_text(encoding="utf-8"))
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    names |= {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert not names & {"toTagText", "rewriteImagesToTags"}


def test_loomy_deepseek_v41_flash_keeps_image_url_parts():
    """协议事实（magpie #811 实测）：DeepSeek-V4.1-Flash 收 OpenAI image_url parts
    （prompt 244 tokens 正常答对）；<image_base64> 标记被它当纯文本（10k tokens 空回复）。
    锁定：框架 OpenAI 出站链（reasoning 剥离 + tool 配对修复）对含图消息零改动。"""
    from server.message_utils import (
        cleanup_orphan_tool_calls,
        repack_tool_result_blocks,
        strip_assistant_reasoning_content,
    )

    parts = [
        {"type": "text", "text": "图里写的数字是多少"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}},
    ]
    messages = [{"role": "user", "content": parts}]
    out = cleanup_orphan_tool_calls(repack_tool_result_blocks(messages))
    assert out == messages
    assert out[0]["content"] == parts            # image_url part 原样
    assert "<image_base64>" not in __import__("json").dumps(out)

    # 带 reasoning_content 的 assistant 轮次也只剥 reasoning，不动 user 的图片 parts
    with_reasoning = messages + [{"role": "assistant", "content": "答",
                                  "reasoning_content": "想"}]
    stripped = strip_assistant_reasoning_content(with_reasoning)
    assert stripped[0]["content"] == parts
    assert "reasoning_content" not in stripped[1]


# ==================== 积分额度语义（2026-11-18）：<=0 置额度耗尽 + 选路过滤 ====================

def _fake_p(**attrs):
    class _P:
        PROVIDER_NAME = "loomy"
        username = "13800000000"

    p = _P()
    for k, v in attrs.items():
        setattr(p, k, v)
    return p


def test_classify_chat_error_maps_insufficient_quota():
    """上游 402 insufficient_quota → QuotaExhausted；瞬态/其它原样。"""
    from fastapi import HTTPException
    from providers.base import QuotaExhausted

    exc = HTTPException(status_code=402, detail=(
        '{"error":{"message":"积分余额不足，请获取积分后再试",'
        '"type":"insufficient_quota","param":null,"code":402,'
        '"metadata":{"provider_name":"loomy"}}}'))
    out = loomy.LoomyCodeChannel._classify_chat_error(_fake_p(), exc)
    assert isinstance(out, QuotaExhausted)
    assert out.status_code == 402

    # 文案命中（状态码不是 402 也认）
    out2 = loomy.LoomyCodeChannel._classify_chat_error(
        _fake_p(), HTTPException(status_code=400, detail="积分余额不足，请获取积分后再试"))
    assert isinstance(out2, QuotaExhausted)

    # 网络/5xx 不碰状态（原样返回）
    transient = HTTPException(status_code=500, detail="boom")
    assert loomy.LoomyCodeChannel._classify_chat_error(_fake_p(), transient) is transient
    err = RuntimeError("connect timeout")
    assert loomy.LoomyCodeChannel._classify_chat_error(_fake_p(), err) is err


def test_check_message_filters_fresh_zero_points():
    """读数新鲜且 <= 0 → 拒绝选路；未知/陈旧/正额度一律放行。"""
    import time

    now = int(time.time())
    ch = loomy.LoomyCodeChannel
    # 0 分（新鲜）→ 过滤
    assert ch.check_message(_fake_p(quota_points=0, quota_synced_at=now), "m", []) == (
        False, "provider_message_quota_exceeded")
    assert ch.check_message(_fake_p(quota_points=-5, quota_synced_at=now), "m", []) == (
        False, "provider_message_quota_exceeded")
    # 正额度 → 放行
    assert ch.check_message(_fake_p(quota_points=5000, quota_synced_at=now), "m", []) is True
    # 未知读数（null / 空串）→ 放行
    assert ch.check_message(_fake_p(quota_points=None, quota_synced_at=now), "m", []) is True
    assert ch.check_message(_fake_p(quota_points="", quota_synced_at=now), "m", []) is True
    # 陈旧读数 → 放行（不能拿超窗读数饿死好号）
    stale = now - loomy.QUOTA_STALE_SECONDS - 10
    assert ch.check_message(_fake_p(quota_points=0, quota_synced_at=stale), "m", []) is True
    # 没同步过（无时刻）→ 放行
    assert ch.check_message(_fake_p(quota_points=0), "m", []) is True


def test_sync_quota_zero_points_sets_quota_exhausted(monkeypatch):
    """可用积分 <= 0 → _account_state=quota_exhausted + quota_text 写「积分 0」。"""
    import asyncio

    async def _summary(p):
        return {"balance": 0, "daily_balance": 0, "available_balance": 0}

    monkeypatch.setattr(loomy, "_fetch_points_summary", _summary)
    fields = asyncio.run(loomy.LoomyCodeChannel.perform_action(
        _fake_p(), "sync_quota", {"username": "u"}))
    assert fields["_account_state"] == "quota_exhausted"
    assert fields["quota_text"] == "积分 0"
    assert fields["quota_points"] == 0
    assert isinstance(fields["quota_synced_at"], int)


def test_sync_quota_positive_points_no_state_and_stores_reading(monkeypatch):
    """可用积分 > 0 → 不置条件态，写数值读数（供选路过滤与恢复）。"""
    import asyncio

    async def _summary(p):
        return {"balance": 0, "daily_balance": 1655, "available_balance": 1655}

    monkeypatch.setattr(loomy, "_fetch_points_summary", _summary)
    fields = asyncio.run(loomy.LoomyCodeChannel.perform_action(
        _fake_p(), "sync_quota", {"username": "u"}))
    assert "_account_state" not in fields
    assert fields["quota_points"] == 1655
    assert fields["quota_text"] == "积分 1,655（今日 1,655）"


def test_sync_quota_unknown_reading_leaves_state_alone(monkeypatch):
    """读数未知（接口没给可用数）→ 只写 quota_text，不置也不清条件态。"""
    import asyncio

    async def _summary(p):
        return {"balance": None, "daily_balance": None, "available_balance": None}

    monkeypatch.setattr(loomy, "_fetch_points_summary", _summary)
    fields = asyncio.run(loomy.LoomyCodeChannel.perform_action(
        _fake_p(), "sync_quota", {"username": "u"}))
    assert "_account_state" not in fields
    assert "quota_points" not in fields
    assert fields["quota_text"] == "积分未知"


def test_account_fields_and_schema_declare_quota_reading():
    assert {"quota_points", "quota_synced_at"} <= set(loomy.LoomyCodeChannel.ACCOUNT_FIELDS)
    schema = loomy.LoomyCodeChannel.account_schema()
    keys = {f["key"] for f in schema["fields"]}
    assert {"quota_points", "quota_synced_at"} <= keys
