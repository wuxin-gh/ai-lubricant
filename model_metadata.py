"""模型基础信息配置。

数据库 (PostgreSQL) 作为真相源，Redis 缓存跨进程失效，进程内常驻 dict 给同步调用兜底。

`apply_model_metadata` 是高频同步调用，因此走内存缓存；管理接口写库之后会通知 Redis，
其它进程下次访问时拉取最新缓存。
"""
import asyncio
import json
import threading
import time
from pathlib import Path

from loguru import logger

from db import PostgresClient

CONFIG_PATH = Path(__file__).with_name("model_metadata.json")
_WRITE_LOCK = threading.Lock()

FALLBACK_DEFAULT_MODEL_METADATA = {
    "max_tokens": 4096,
    "max_context_tokens": 4096,
    "input_modalities": ["text"],
    "output_modalities": ["text"],
    "function_calling": False,
    "auto_search": False,
    "auto_thinking": False,
    "capabilities": {},
}

_REDIS_KEY = "model-api:model_metadata"
_REDIS_TTL = 300  # 5 分钟

# 进程内缓存
_cache: dict = {"default": dict(FALLBACK_DEFAULT_MODEL_METADATA), "models_by_id": {}}
_cache_loaded_at: float = 0.0
_CACHE_TTL = 60  # 1 分钟兜底刷新


def _redis():
    try:
        from rd import JdbcClient
        return JdbcClient.redis
    except Exception:
        return None


def _index_models(models: list[dict]) -> dict:
    by_id: dict = {}
    for m in models or []:
        mid = m.get("model_id") or m.get("id")
        if not mid:
            continue
        by_id[mid] = m
    return by_id


def _build_groups_index(by_id: dict, default: dict) -> dict:
    """把每个启用的模型组合成一条"特殊模型"元数据，与正常模型(models_by_id)分开存放。

    取值规则：组内 max_tokens 最小、且本身已配置显式元数据的成员，用它的整条记录作为模型组元数据。
    没有任何已配置元数据的成员时，模型组没有元数据（视为不存在）。
    """
    try:
        import config
        group_names = list(config.Config.get_enabled_model_groups().keys())
    except Exception:
        return {}
    try:
        default_max = int(default.get("max_tokens") or 0)
    except (TypeError, ValueError):
        default_max = 0
    groups_by_id: dict = {}
    for name in group_names:
        best_record = None
        best_max = None
        for member in config.Config.get_model_group_models(name):
            record = by_id.get(member)
            if not record:
                continue
            try:
                eff = int(record.get("max_tokens") or default_max or 0)
            except (TypeError, ValueError):
                eff = default_max
            if best_record is None or eff < best_max:
                best_record = record
                best_max = eff
        if best_record is not None:
            groups_by_id[name] = {k: v for k, v in best_record.items() if k != "model_id"}
    return groups_by_id


def _apply_payload_to_cache(payload: dict) -> None:
    global _cache, _cache_loaded_at
    default = {**FALLBACK_DEFAULT_MODEL_METADATA, **(payload.get("default") or {})}
    models = payload.get("models") or []
    by_id = _index_models(models)
    groups_by_id = _build_groups_index(by_id, default)
    _cache = {"default": default, "models_by_id": by_id, "groups_by_id": groups_by_id}
    _cache_loaded_at = time.time()


def rebuild_group_metadata_cache() -> None:
    """模型组配置变更后，仅重建特殊模型元数据缓存。"""
    _ensure_cache_sync()
    _cache["groups_by_id"] = _build_groups_index(_cache.get("models_by_id") or {}, _cache.get("default") or {})


async def _load_from_db() -> dict:
    default = await PostgresClient.get_model_metadata_default()
    models = await PostgresClient.list_model_metadata()
    return {"default": default or {}, "models": models}


async def _refresh_cache_async() -> dict:
    payload: dict | None = None
    redis = _redis()
    if redis is not None:
        try:
            raw = await redis.get(_REDIS_KEY)
            if raw:
                payload = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
        except Exception:
            payload = None
    if payload is None:
        payload = await _load_from_db()
        if redis is not None:
            try:
                await redis.set(_REDIS_KEY, json.dumps(payload, ensure_ascii=False), ex=_REDIS_TTL)
            except Exception:
                pass
    _apply_payload_to_cache(payload)
    return payload


async def init_cache() -> None:
    """应用启动时调用：迁移 JSON → DB（仅当 DB 空），然后刷新缓存。"""
    try:
        count = await PostgresClient.count_model_metadata()
    except Exception as e:
        logger.warning(f"model_metadata 计数失败，跳过迁移: {e}")
        count = -1
    if count == 0 and CONFIG_PATH.exists():
        await _migrate_from_json()
    await _refresh_cache_async()


async def _migrate_from_json() -> None:
    """把 model_metadata.json 灌进数据库（仅在 DB 空时由 init_cache 调用）。"""
    try:
        with CONFIG_PATH.open("r", encoding="utf-8") as f:
            file_cfg = json.load(f)
    except Exception as e:
        logger.warning(f"读取 model_metadata.json 失败: {e}")
        return
    default = file_cfg.get("default") or {}
    models_obj = file_cfg.get("models") or {}
    if default:
        await PostgresClient.set_model_metadata_default(default)
    items = []
    for key, value in models_obj.items():
        if not isinstance(value, dict):
            continue
        item = dict(value)
        item["model_id"] = key
        items.append(item)
    if items:
        n = await PostgresClient.bulk_upsert_model_metadata(items)
        logger.info(f"已从 model_metadata.json 迁移 {n} 个模型元数据到数据库")


async def invalidate_cache() -> None:
    """清掉 Redis 缓存并立即刷新进程内缓存。管理接口写库后调用。"""
    redis = _redis()
    if redis is not None:
        try:
            await redis.delete(_REDIS_KEY)
        except Exception:
            pass
    await _refresh_cache_async()


def _ensure_cache_sync() -> None:
    """同步调用入口（如 apply_model_metadata），尝试拉一次缓存。"""
    global _cache_loaded_at
    if _cache_loaded_at and (time.time() - _cache_loaded_at) < _CACHE_TTL:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop and loop.is_running():
        # 同步调用在异步事件循环里：跳过刷新，继续用旧缓存。
        return
    try:
        asyncio.run(_refresh_cache_async())
    except Exception as e:
        logger.debug(f"同步刷新 model_metadata 缓存失败: {e}")


# ==================== 对外接口 ====================

def get_default_metadata() -> dict:
    _ensure_cache_sync()
    return dict(_cache.get("default") or FALLBACK_DEFAULT_MODEL_METADATA)


def get_model_metadata(model_id: str) -> tuple[dict, bool]:
    """返回 (metadata, is_default_only)。按 model_id 命中；模型组命中合成的特殊记录。"""
    _ensure_cache_sync()
    metadata = dict(FALLBACK_DEFAULT_MODEL_METADATA)
    metadata.update(_cache.get("default") or {})
    by_id = _cache.get("models_by_id") or {}
    record = by_id.get(model_id) or (_cache.get("groups_by_id") or {}).get(model_id)
    if not record:
        return metadata, True
    record_copy = {k: v for k, v in record.items() if k not in ("model_id",)}
    metadata.update(record_copy)
    return metadata, False


def has_explicit_metadata(model_id: str) -> bool:
    _ensure_cache_sync()
    if not model_id:
        return False
    return model_id in (_cache.get("models_by_id") or {}) or model_id in (_cache.get("groups_by_id") or {})


def get_explicit_metadata(model_id: str) -> dict | None:
    _ensure_cache_sync()
    record = (_cache.get("models_by_id") or {}).get(model_id) or (_cache.get("groups_by_id") or {}).get(model_id)
    if not record:
        return None
    return dict(record)


def apply_model_metadata(provider: str, model: dict) -> dict:
    metadata, is_default_model = get_model_metadata(model["id"])
    for key, value in metadata.items():
        if model.get(key) is None:
            model[key] = value

    if is_default_model and model.get('max_tokens') == 4096:
        logger.warning(f"模型：{model['id']} 使用默认模型，max_tokens 为 4096，请进行配置")

    if "multimodal" not in model and "input_modalities" in model:
        model["multimodal"] = model["input_modalities"]

    return model


def reapply_to_models(models: list[dict]) -> int:
    """把当前缓存的元数据重新打到一组已缓存的 model dict 上（in-place）。

    用户编辑/删除元数据后调用，避免重新拉取上游 provider 的模型列表。
    - 有显式 record：强制覆盖（用户显式配置永远赢）。
    - 无显式 record：只补全缺失字段（避免擦除 provider 返回的真实值）。
    """
    _ensure_cache_sync()
    default = dict(_cache.get("default") or {})
    by_id = _cache.get("models_by_id") or {}
    touched = 0
    for m in models or []:
        mid = m.get("id")
        if not mid:
            continue
        record = by_id.get(mid)
        if record:
            for key, value in record.items():
                if key == "model_id":
                    continue
                m[key] = value
        else:
            for key, value in default.items():
                if m.get(key) is None:
                    m[key] = value
        if "multimodal" not in m and "input_modalities" in m:
            m["multimodal"] = m["input_modalities"]
        touched += 1
    return touched


# ==================== 管理接口（异步） ====================

async def list_metadata_from_db_async() -> dict:
    return await _load_from_db()


async def list_metadata_async() -> dict:
    payload = await _refresh_cache_async()
    return payload


async def upsert_metadata_async(model_id: str, data: dict) -> dict:
    model_id = (model_id or "").strip()
    if not model_id:
        raise ValueError("model_id 必填")
    data = dict(data or {})
    data["model_id"] = model_id
    await PostgresClient.upsert_model_metadata(model_id, data)
    await invalidate_cache()
    return data


async def delete_metadata_async(model_id: str) -> bool:
    ok = await PostgresClient.delete_model_metadata(model_id)
    await invalidate_cache()
    return ok


async def update_default_async(default: dict) -> dict:
    cleaned = {**FALLBACK_DEFAULT_MODEL_METADATA, **(default or {})}
    await PostgresClient.set_model_metadata_default(cleaned)
    await invalidate_cache()
    return cleaned


async def bulk_import_async(items: list[dict]) -> int:
    n = await PostgresClient.bulk_upsert_model_metadata(items)
    await invalidate_cache()
    return n


# ==================== OpenRouter ====================

_OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"


async def fetch_openrouter_models(timeout: float = 30.0) -> list[dict]:
    import aiohttp

    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=False)) as session:
        async with session.get(_OPENROUTER_MODELS_URL, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise RuntimeError(f"OpenRouter HTTP {resp.status}: {text[:200]}")
            data = await resp.json()
    return list(data.get("data") or [])


def normalize_openrouter_model(item: dict) -> dict:
    """OpenRouter 单条 → 本系统 metadata（不含 model_id）。"""
    arch = item.get("architecture") or {}
    top = item.get("top_provider") or {}
    inputs = list(arch.get("input_modalities") or []) or ["text"]
    outputs = list(arch.get("output_modalities") or []) or ["text"]
    supported = set(item.get("supported_parameters") or [])
    function_calling = bool({"tools", "tool_choice"} & supported)
    context_length = item.get("context_length") or top.get("context_length") or 0
    max_completion = top.get("max_completion_tokens") or context_length or 0
    created = item.get("created")
    owner = (item.get("id") or "").split("/", 1)[0] if "/" in (item.get("id") or "") else ""
    return {
        "id": item.get("id"),
        "name": item.get("name") or item.get("id"),
        "owned_by": owner,
        "object": "model",
        "created": int(created) if isinstance(created, (int, float)) else None,
        "max_context_tokens": int(context_length or 0) or None,
        "max_tokens": int(max_completion or 0) or None,
        "input_modalities": inputs,
        "output_modalities": outputs,
        "multimodal": inputs,
        "function_calling": function_calling,
        "auto_search": False,
        "auto_thinking": "reasoning" in supported or "include_reasoning" in supported,
        "capabilities": {},
    }


# ==================== models.dev ====================

_MODELSDEV_URL = "https://models.dev/api.json"


async def fetch_modelsdev(timeout: float = 30.0) -> dict:
    """拉取 models.dev 全量 catalog，原样返回 {provider: {models: {id: item}, ...}}。"""
    import aiohttp

    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=False)) as session:
        async with session.get(_MODELSDEV_URL, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise RuntimeError(f"models.dev HTTP {resp.status}: {text[:200]}")
            data = await resp.json()
    if not isinstance(data, dict):
        raise RuntimeError("models.dev 返回不是对象")
    return data


def flatten_modelsdev(catalog: dict) -> list[dict]:
    """{provider: {models: {id: item}}} → [{provider, id, item}]"""
    flat: list[dict] = []
    for provider_key, provider_data in (catalog or {}).items():
        if not isinstance(provider_data, dict):
            continue
        models = provider_data.get("models") or {}
        if not isinstance(models, dict):
            continue
        for model_id, item in models.items():
            if not isinstance(item, dict):
                continue
            flat.append({"provider": provider_key, "id": item.get("id") or model_id, "item": item})
    return flat


def normalize_modelsdev_model(provider_key: str, item: dict) -> dict:
    """models.dev 单条 → 本系统 metadata（不含 model_id）。"""
    modalities = item.get("modalities") or {}
    inputs = list(modalities.get("input") or []) or ["text"]
    outputs = list(modalities.get("output") or []) or ["text"]
    limit = item.get("limit") or {}
    context_length = int(limit.get("context") or 0) or None
    max_output = int(limit.get("output") or 0) or None
    return {
        "name": item.get("name") or item.get("id"),
        "owned_by": provider_key or item.get("family") or "",
        "object": "model",
        "max_context_tokens": context_length,
        "max_tokens": max_output,
        "input_modalities": inputs,
        "output_modalities": outputs,
        "multimodal": inputs,
        "function_calling": bool(item.get("tool_call")),
        "auto_search": False,
        "auto_thinking": bool(item.get("reasoning")),
        "capabilities": {},
    }
