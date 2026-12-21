"""网关请求管线共用的辅助函数（模型目录/请求默认参数/代理装配）。

从 main.py 抽出的 6 个函数，main.py 反向 import 保持旧调用点不变：

- ``_catalog_call`` / ``_unsupported_snapshot_keyword``：快照感知的目录 API 调用
  （兼容旧测试对 snapshot 参数的 monkeypatch）
- ``_merge_default_request_params`` / ``_request_defaults_from_metadata`` /
  ``_apply_request_defaults`` / ``_apply_global_request_defaults``：请求默认参数

``server/rate_limiter.py`` 里另有一份同名的 ``_catalog_call`` /
``_unsupported_snapshot_keyword``（它不能 import main，当年为解耦而复制的），
两处行为必须保持一致。
"""
from __future__ import annotations

import hashlib

import model_metadata
from loguru import logger



def _unsupported_snapshot_keyword(exc: TypeError) -> bool:
    message = str(exc)
    return "unexpected keyword argument" in message and "snapshot" in message


async def _catalog_call(callable_, *args, snapshot):
    """Call a snapshot-aware catalog API, tolerating legacy test monkeypatches only."""
    try:
        return await callable_(*args, snapshot=snapshot)
    except TypeError as exc:
        if not _unsupported_snapshot_keyword(exc):
            raise
        return await callable_(*args)


def _merge_default_request_params(*sources: dict | None) -> dict:
    merged: dict = {}
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key, value in source.items():
            if value is None:
                continue
            canonical_key = "max_tokens" if key in ("max_token", "max_completion_tokens", "max_output_tokens") else key
            merged[canonical_key] = value
    return merged


async def _request_defaults_from_metadata(model: str, *, snapshot=None) -> dict:
    metadata, _ = await model_metadata.get_model_metadata(model, snapshot=snapshot)
    defaults = metadata.get("default_parameters") or metadata.get("parameters") or {}
    defaults = _merge_default_request_params(defaults if isinstance(defaults, dict) else {})
    try:
        max_tokens = int(metadata.get("max_tokens") or 0)
    except (TypeError, ValueError):
        max_tokens = 0
    if max_tokens > 0 and defaults.get("max_tokens") is None:
        defaults = {**defaults, "max_tokens": max_tokens}
    return dict(defaults)


def _apply_request_defaults(kwargs: dict, defaults: dict | None) -> dict:
    if not isinstance(defaults, dict) or not defaults:
        return kwargs
    for key, value in defaults.items():
        if value is None or str(key).startswith("_"):
            continue
        if kwargs.get(key) is None:
            kwargs[key] = value
    return kwargs


async def _apply_global_request_defaults(model: str, kwargs: dict, *, snapshot=None) -> dict:
    return _apply_request_defaults(
        kwargs,
        await _request_defaults_from_metadata(model, snapshot=snapshot),
    )


def _build_channel_session_context(session_id, api_key_id, api_key) -> dict:
    """渠道内部会话上下文（透传给 provider 的 ``_channel_session_context``）。

    ``client_session_id`` 在网关重试入口会被 pop 掉做选路/日志，渠道拿不到；
    这里用内部下划线字段补回「会话身份 + 调用方隔离标识」：

    - ``session_id``：入站会话 id（原样，去空白），空串表示未命名会话；
    - ``caller_id``：稳定调用方身份，优先 ``api_key_id``；没有 id 时退化为
      ``sha256(api_key)`` 的十六进制摘要，**不含原始密钥**；两者都没有时为空串。

    调用方隔离用于渠道按会话复用上游上下文时防止不同 Key 串话。
    该字段只走 kwargs，框架协议请求体的参数白名单不包含它。
    """
    sid = str(session_id or "").strip()
    key_id = str(api_key_id or "").strip()
    if key_id:
        caller_id = f"api_key_id:{key_id}"
    elif api_key:
        digest = hashlib.sha256(str(api_key).encode("utf-8")).hexdigest()
        caller_id = f"api_key_sha256:{digest}"
    else:
        caller_id = ""
    return {"session_id": sid, "caller_id": caller_id}


__all__ = [
    "_apply_global_request_defaults",
    "_apply_request_defaults",
    "_build_channel_session_context",
    "_catalog_call",
    "_merge_default_request_params",
    "_request_defaults_from_metadata",
    "_unsupported_snapshot_keyword",
]
