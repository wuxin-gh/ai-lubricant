"""配置管理 API - 热更新 + 认证 + 账号状态"""
import asyncio
import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path
from functools import wraps
from typing import Optional

from fastapi import APIRouter, HTTPException, Header, Request
from fastapi.responses import FileResponse, JSONResponse

from config_store import FileConfigStore, PostgresConfigStore

import config
from providers import CustomProvider, ModelScopeProvider
from rate_limiter import ModelClientPool, AccountClient, ProviderPool
from db import PostgresClient
from rd import JdbcClient

CONFIG_FILE = Path(__file__).parent / "config.json"
CONFIG_DIR = Path(__file__).parent / "config"
CONFIG_STORE = config.CONFIG_STORE

router = APIRouter(prefix="/admin")

# admin 登录 session 使用 Redis 缓存，key: admin:session:{token}
ADMIN_SESSION_PREFIX = "admin:session"
ADMIN_SESSION_TTL = 86400 * 7  # 7 天
_admin_sessions_mem: dict[str, dict] = {}


def _get_redis():
    return JdbcClient.redis


async def _set_admin_session(token: str, expires_at: float):
    """保存 admin session 到 Redis"""
    _admin_sessions_mem[token] = {"expires_at": expires_at}
    redis = _get_redis()
    if redis is not None:
        key = f"{ADMIN_SESSION_PREFIX}:{token}"
        # 使用 RedisJdbc.set，确保走 get_key() 前缀逻辑；setex 未被 RedisJdbc 包装。
        await redis.set(key, str(int(expires_at)), ex=ADMIN_SESSION_TTL)


async def _get_admin_session(token: str) -> dict | None:
    """从 Redis 读取 admin session"""
    redis = _get_redis()
    if redis is not None:
        key = f"{ADMIN_SESSION_PREFIX}:{token}"
        val = await redis.get(key)
        if val:
            expires_at = int(val.decode() if isinstance(val, bytes) else val)
            if time.time() < expires_at:
                return {"expires_at": expires_at}
    session = _admin_sessions_mem.get(token)
    if session and time.time() < session["expires_at"]:
        return session
    _admin_sessions_mem.pop(token, None)
    return None


async def _del_admin_session(token: str):
    """从 Redis 删除 admin session"""
    _admin_sessions_mem.pop(token, None)
    redis = _get_redis()
    if redis is not None:
        key = f"{ADMIN_SESSION_PREFIX}:{token}"
        await redis.delete(key)


def _read_json(path: Path) -> dict:
    if path == CONFIG_FILE:
        return CONFIG_STORE.read_main()
    if path.parent == CONFIG_DIR:
        return CONFIG_STORE.read_provider(path.stem)
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


async def _read_json_async(path: Path) -> dict:
    if path == CONFIG_FILE and hasattr(CONFIG_STORE, "read_main_async"):
        return await CONFIG_STORE.read_main_async()
    if path.parent == CONFIG_DIR and hasattr(CONFIG_STORE, "read_provider_async"):
        return await CONFIG_STORE.read_provider_async(path.stem)
    return _read_json(path)


def _write_json(path: Path, data: dict):
    if path == CONFIG_FILE:
        CONFIG_STORE.write_main(data)
    elif path.parent == CONFIG_DIR:
        CONFIG_STORE.write_provider(path.stem, data)
    else:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    config.Config.reload()


async def _log_operation(token: str, action: str, target_type: str = None, target_name: str = None, old_data: dict = None, new_data: dict = None):
    try:
        operator = (token or "")[:16]
        await PostgresClient.insert_operation_log(operator, action, target_type, target_name, old_data, new_data)
    except Exception:
        pass


async def _write_json_async(path: Path, data: dict):
    if path == CONFIG_FILE and hasattr(CONFIG_STORE, "write_main_async"):
        await CONFIG_STORE.write_main_async(data)
    elif path.parent == CONFIG_DIR and hasattr(CONFIG_STORE, "write_provider_async"):
        await CONFIG_STORE.write_provider_async(path.stem, data)
    else:
        _write_json(path, data)
        return
    await config.Config.reload_async()


def _hash_password(password: str, salt: str = "") -> tuple[str, str]:
    """返回 (hash, salt)"""
    if not salt:
        salt = secrets.token_hex(16)
    h = hashlib.sha256(f"{salt}:{password}".encode()).hexdigest()
    return h, salt


def _get_admin_config() -> dict:
    return _read_json(CONFIG_FILE).get("admin", {})


def _save_admin_config(admin_cfg: dict):
    cfg = _read_json(CONFIG_FILE)
    cfg["admin"] = admin_cfg
    _write_json(CONFIG_FILE, cfg)


async def _require_admin(authorization: Optional[str] = Header(None)):
    """admin 接口鉴权依赖（异步，支持 Redis）"""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="需要登录")
    token = authorization[7:]
    session = await _get_admin_session(token)
    if not session or time.time() > session["expires_at"]:
        await _del_admin_session(token)
        raise HTTPException(status_code=401, detail="会话已过期，请重新登录")
    return token


async def _init_pool_and_refresh_models(pool):
    await pool.init_all()
    await ModelClientPool.refresh_models()


async def _refresh_models_after_account_init(provider, client):
    now = time.time()
    try:
        await provider.init_auth(True)
        client.auth_ok = True
        client.auth_checked_at = now
        client.auth_error = ""
        await ModelClientPool.refresh_models()
    except Exception as e:
        client.auth_ok = False
        client.auth_checked_at = now
        client.auth_error = f"初始化失败: {e}"


def _is_custom_provider_config(cfg: dict) -> bool:
    return cfg.get("type") == "custom" or bool(cfg.get("custom_channel"))


def _validate_provider_name(name: str):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{2,50}", name or ""):
        raise HTTPException(status_code=400, detail="渠道名只能包含字母、数字、下划线、中划线，长度 2-50")


async def _load_provider_runtime(name: str, cfg: dict):
    if not ModelClientPool.get_provider_pool(name):
        provider_class = _get_provider_class(name)
        ModelClientPool.register_provider(name, provider_class)
    pool = ModelClientPool.get_provider_pool(name)
    pool.clients.clear()
    if cfg.get("enabled", True):
        rpm = cfg.get("rate_limit", {}).get("rpm_per_account", cfg.get("rate_limit", {}).get("requests_per_minute_per_account", 0))
        provider_extra = {k: v for k, v in cfg.items() if k not in ("accounts", "enabled", "rate_limit")}
        provider_extra["provider_name"] = name
        pool.add_accounts(cfg.get("accounts", []), rpm, provider_extra)
        asyncio.create_task(_init_pool_and_refresh_models(pool))
    else:
        await ModelClientPool.refresh_models()


def _get_provider_class(name: str):
    """根据渠道名称获取对应的 Provider 类"""
    mapping = {
        "modelscope": ModelScopeProvider,
    }
    return mapping.get(name, CustomProvider)


# ==================== 热更新辅助 ====================

def _reload_account_into_pool(provider_name: str, acc: dict, rpm: int, extra: dict):
    """将单个账号热加载到运行中的 ProviderPool"""
    pool = ModelClientPool.get_provider_pool(provider_name)
    if not pool:
        return

    username = acc.get("username", "")
    # 移除旧账号
    pool.clients = [c for c in pool.clients if c.username != username]

    if acc.get("switch") is False:
        return

    extra_copy = dict(extra)
    extra_copy.setdefault("provider_name", provider_name)
    extra_copy.update({k: v for k, v in acc.items() if k not in ("username", "password", "proxy", "switch")})

    provider = pool.client_class(
        username=acc["username"],
        password=acc.get("password", ""),
        proxy=acc.get("proxy"),
        **extra_copy
    )
    client = AccountClient(
        provider,
        rpm,
        int(extra.get("account_priority", 0)),
        int(extra.get("account_weight", 0)),
        int(acc.get("tpm_limit", acc.get("tpm_per_account", extra.get("rate_limit", {}).get("tpm_per_account", 0))) or 0),
    )
    pool.clients.append(client)

    asyncio.create_task(_refresh_models_after_account_init(provider, client))


def _remove_account_from_pool(provider_name: str, username: str):
    """从运行中的 pool 移除账号"""
    pool = ModelClientPool.get_provider_pool(provider_name)
    if pool:
        pool.clients = [c for c in pool.clients if c.username != username]
    asyncio.create_task(ModelClientPool.refresh_models())


def _update_pool_rpm(provider_name: str, rpm: int):
    """热更新 pool 中所有账号的 RPM"""
    pool = ModelClientPool.get_provider_pool(provider_name)
    if pool:
        for c in pool.clients:
            c.rpm_limit = rpm


def _update_pool_extra(provider_name: str, model_aliases: dict, model_whitelist: list):
    """热更新 pool 中所有 provider 的别名和白名单"""
    pool = ModelClientPool.get_provider_pool(provider_name)
    if pool:
        for c in pool.clients:
            c.provider.model_aliases = model_aliases
            c.provider.model_whitelist = model_whitelist


# ==================== 认证 ====================

@router.post("/login")
async def admin_login(data: dict):
    """管理员登录"""
    password = data.get("password", "")
    admin_cfg = _get_admin_config()

    if not admin_cfg.get("password_hash"):
        # 首次使用：设置初始密码
        h, s = _hash_password(password)
        admin_cfg["password_hash"] = h
        admin_cfg["password_salt"] = s
        _save_admin_config(admin_cfg)
    else:
        h, _ = _hash_password(password, admin_cfg.get("password_salt", ""))
        if h != admin_cfg["password_hash"]:
            raise HTTPException(status_code=401, detail="密码错误")

    token = secrets.token_hex(32)
    duration = admin_cfg.get("session_duration_hours", 24) * 3600
    await _set_admin_session(token, time.time() + duration)
    return {"token": token, "expires_in": int(duration)}


@router.post("/change-password")
async def change_admin_password(data: dict, authorization: Optional[str] = Header(None)):
    """修改管理员密码"""
    await _require_admin(authorization)
    old_pw = data.get("old_password", "")
    new_pw = data.get("new_password", "")
    if not new_pw or len(new_pw) < 4:
        raise HTTPException(status_code=400, detail="新密码至少4位")

    admin_cfg = _get_admin_config()
    h, _ = _hash_password(old_pw, admin_cfg.get("password_salt", ""))
    if h != admin_cfg.get("password_hash", ""):
        raise HTTPException(status_code=401, detail="旧密码错误")

    new_h, new_s = _hash_password(new_pw)
    admin_cfg["password_hash"] = new_h
    admin_cfg["password_salt"] = new_s
    _save_admin_config(admin_cfg)
    return {"ok": True}


@router.get("/config/admin")
async def get_admin_config(authorization: Optional[str] = Header(None)):
    """获取管理员配置（不含密码哈希）"""
    await _require_admin(authorization)
    cfg = _get_admin_config()
    return {
        "session_duration_hours": cfg.get("session_duration_hours", 24),
    }


@router.put("/config/admin/session")
async def update_admin_session(duration_hours: int = 24, authorization: Optional[str] = Header(None)):
    """修改 session 有效时长"""
    await _require_admin(authorization)
    if duration_hours < 1 or duration_hours > 720:
        raise HTTPException(status_code=400, detail="时长范围: 1-720 小时")
    admin_cfg = _get_admin_config()
    admin_cfg["session_duration_hours"] = duration_hours
    _save_admin_config(admin_cfg)
    return {"ok": True}


@router.post("/logout")
async def admin_logout(authorization: Optional[str] = Header(None)):
    """退出登录"""
    if authorization and authorization.startswith("Bearer "):
        await _del_admin_session(authorization[7:])
    return {"ok": True}


@router.get("/check-auth")
async def check_auth(token: str = Header(None, alias="Authorization")):
    """检查登录状态"""
    try:
        await _require_admin(token)
        return {"ok": True}
    except HTTPException:
        return JSONResponse({"ok": False}, status_code=401)


# ==================== 页面 ====================

@router.get("")
async def admin_page():
    return FileResponse(Path(__file__).parent / "static" / "admin.html")


# ==================== 主配置 ====================

@router.get("/config/main")
async def get_main_config(token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    return _read_json(CONFIG_FILE)


@router.put("/config/main")
async def update_main_config(data: dict, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    try:
        _write_json(CONFIG_FILE, data)
        return {"ok": True}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.put("/config/main/server")
async def update_server_config(host: str = "0.0.0.0", port: int = 8001, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    cfg = _read_json(CONFIG_FILE)
    cfg.setdefault("server", {})["host"] = host
    cfg["server"]["port"] = port
    _write_json(CONFIG_FILE, cfg)
    return {"ok": True}


@router.put("/config/main/logging")
async def update_logging_config(level: str = "DEBUG", token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    cfg = _read_json(CONFIG_FILE)
    cfg.setdefault("logging", {})["level"] = level.upper()
    _write_json(CONFIG_FILE, cfg)
    return {"ok": True}


@router.put("/config/main/model-refresh")
async def update_model_refresh(enabled: bool, interval_minutes: int = 30, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    cfg = _read_json(CONFIG_FILE)
    cfg.setdefault("model_refresh", {})["enabled"] = enabled
    cfg["model_refresh"]["interval_minutes"] = interval_minutes
    _write_json(CONFIG_FILE, cfg)
    return {"ok": True}


@router.put("/config/main/message-delete")
async def update_message_delete(enabled: bool, interval_minutes: int = 30, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    cfg = _read_json(CONFIG_FILE)
    cfg.setdefault("message_delete", {})["enabled"] = enabled
    cfg["message_delete"]["interval_minutes"] = interval_minutes
    _write_json(CONFIG_FILE, cfg)
    return {"ok": True}


@router.put("/config/main/postgres")
async def update_postgres_config(host: str = "", port: int = 5432, user: str = "", password: str = "", database: str = "", token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    cfg = _read_json(CONFIG_FILE)
    cfg["postgres"] = {"host": host, "port": port, "user": user, "password": password, "database": database}
    _write_json(CONFIG_FILE, cfg)
    return {"ok": True}


@router.put("/config/main/log-retention")
async def update_log_retention(max_entries: int = 200, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    if max_entries < 10 or max_entries > 10000:
        raise HTTPException(status_code=400, detail="范围: 10-10000")
    cfg = _read_json(CONFIG_FILE)
    cfg.setdefault("log_retention", {})["max_entries"] = max_entries
    _write_json(CONFIG_FILE, cfg)
    # 同步到运行时
    from main import _recent_logs
    import main as _main
    _main._MAX_LOG_ENTRIES = max_entries
    while len(_recent_logs) > max_entries:
        _recent_logs.popleft()
    return {"ok": True, "max_entries": max_entries}


@router.put("/config/main/redis")
async def update_redis_config(data: dict, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    cfg = _read_json(CONFIG_FILE)
    cfg["redis"] = data
    _write_json(CONFIG_FILE, cfg)
    return {"ok": True}


@router.put("/config/main/retry")
async def update_retry_config(max_retries: int = 3, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    if max_retries < 0 or max_retries > 10:
        raise HTTPException(status_code=400, detail="范围: 0-10")
    cfg = _read_json(CONFIG_FILE)
    cfg.setdefault("retry", {})["max_retries"] = max_retries
    _write_json(CONFIG_FILE, cfg)
    return {"ok": True, "max_retries": max_retries}


# ==================== API Keys ====================

@router.get("/config/api-keys")
async def get_api_keys(token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    keys = await PostgresClient.list_api_keys()
    for k in keys:
        k["rate_limit"] = json.loads(k["rate_limit"]) if isinstance(k["rate_limit"], str) else (k["rate_limit"] or {})
    return {"enabled": config.Config.api_keys_enabled(), "keys": keys}


@router.put("/config/api-keys/enabled")
async def toggle_api_keys(enabled: bool, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    cfg = _read_json(CONFIG_FILE)
    cfg.setdefault("api_keys", {})["enabled"] = enabled
    _write_json(CONFIG_FILE, cfg)
    return {"ok": True}


@router.put("/config/api-keys/add")
async def add_api_key(data: dict, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    row = await PostgresClient.add_api_key(data)
    await config.Config.refresh_api_keys_cache()
    row["rate_limit"] = json.loads(row["rate_limit"]) if isinstance(row["rate_limit"], str) else (row["rate_limit"] or {})
    return {"ok": True, "key": row}


@router.put("/config/api-keys/{key_id}")
async def update_api_key(key_id: int, data: dict, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    row = await PostgresClient.update_api_key(key_id, data)
    if not row:
        raise HTTPException(status_code=404, detail="key 不存在")
    await config.Config.refresh_api_keys_cache()
    row["rate_limit"] = json.loads(row["rate_limit"]) if isinstance(row["rate_limit"], str) else (row["rate_limit"] or {})
    return {"ok": True, "key": row}


@router.delete("/config/api-keys/{key_id}")
async def delete_api_key(key_id: int, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    ok = await PostgresClient.delete_api_key(key_id)
    if not ok:
        raise HTTPException(status_code=404, detail="key 不存在")
    await config.Config.refresh_api_keys_cache()
    return {"ok": True}


# ==================== API Key 速率使用 ====================

@router.get("/config/api-keys/usage")
async def get_api_keys_usage(token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    from rate_limiter import RateLimiter
    keys = await PostgresClient.list_api_keys()
    result = []
    for k in keys:
        usage = RateLimiter.get_usage(k.get("key", ""))
        k["rate_limit"] = json.loads(k["rate_limit"]) if isinstance(k["rate_limit"], str) else (k["rate_limit"] or {})
        result.append({**k, "usage": usage})
    return result


@router.put("/config/api-keys/{key_id}/disable")
async def disable_api_key(key_id: int, disabled: bool = True, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    row = await PostgresClient.toggle_api_key_disabled(key_id, disabled)
    if not row:
        raise HTTPException(status_code=404, detail="key 不存在")
    await config.Config.refresh_api_keys_cache()
    return {"ok": True}


# ==================== Provider 列表 + 状态 ====================

@router.get("/providers")
async def list_providers_with_status(token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    result = []
    provider_configs = config.Config.get_providers()

    for name in sorted(ModelClientPool.get_provider_names()):
        pool = ModelClientPool.get_provider_pool(name)
        cfg = provider_configs.get(name, {})
        enabled = cfg.get("enabled", True)
        accounts = []

        for client in (pool.clients if pool else []):
            now = time.time()
            rpm_used = len([t for t in client._requests if now - t < 60])
            in_cooldown = now < client._cooldown_until

            accounts.append({
                "username": client.username,
                "switch": True,
                "auth": client.auth_ok,
                "auth_checked_at": client.auth_checked_at,
                "auth_error": client.auth_error,
                "rpm_limit": client.rpm_limit,
                "tpm_limit": client.tpm_limit,
                "rpm_used": rpm_used,
                "rpm_available": max(0, client.rpm_limit - rpm_used),
                "disabled": client.disabled,
                "disable_reason": client.disable_reason,
                "balance_disabled": client.balance_disabled,
                "last_balance": client.last_balance,
                "balance_checked_at": client.balance_checked_at,
                "priority": client.priority,
                "weight": client.weight,
                "cooldown": in_cooldown,
                "cooldown_remaining": int(client._cooldown_until - now) if in_cooldown else 0,
                "daily_requests_remaining": client.daily_requests_remaining,
                "daily_requests_limit": client.daily_requests_limit,
                "model_daily_remaining": client.model_daily_remaining,
            })

        pool_usernames = {a["username"] for a in accounts}
        for acc in cfg.get("accounts", []):
            if acc["username"] not in pool_usernames:
                accounts.append({
                    "username": acc["username"],
                    "switch": False,
                    "auth": False,
                    "rpm_limit": cfg.get("rate_limit", {}).get("rpm_per_account", cfg.get("rate_limit", {}).get("requests_per_minute_per_account", 0)),
                    "tpm_limit": cfg.get("rate_limit", {}).get("tpm_per_account", 0),
                    "rpm_used": 0,
                    "rpm_available": 0,
                    "disabled": True,
                    "disable_reason": "账号开关已关闭",
                    "balance_disabled": False,
                    "last_balance": None,
                    "balance_checked_at": 0,
                    "priority": acc.get("priority", cfg.get("account_priority", 0)),
                    "weight": acc.get("weight", cfg.get("account_weight", 0)),
                    "cooldown": False,
                    "cooldown_remaining": 0,
                })

        # 收集该渠道支持的模型
        models = []
        for m in ModelClientPool._models:
            providers = ModelClientPool._model_providers.get(m.get("id"), [])
            if name in providers:
                models.append(m)

        result.append({
            "name": name,
            "enabled": enabled,
            "rate_limit": cfg.get("rate_limit", {}),
            "clear_conversation": cfg.get("clear_conversation", {}),
            "retry_count": cfg.get("retry_count", config.Config._load().get("retry", {}).get("max_retries", 3)),
            "model_aliases": cfg.get("model_aliases") or cfg.get("model_redirects") or {},
            "model_whitelist": cfg.get("model_whitelist", []),
            "remark": cfg.get("remark", ""),
            "type": cfg.get("type", "custom" if _is_custom_provider_config(cfg) else "builtin"),
            "custom_channel": _is_custom_provider_config(cfg),
            "protocol": cfg.get("protocol"),
            "base_url": cfg.get("base_url"),
            "model_source": cfg.get("model_source"),
            "account_priority": cfg.get("account_priority", 0),
            "account_weight": cfg.get("account_weight", 0),
            "supports_stream": cfg.get("supports_stream", True),
            "auto_update_models": cfg.get("auto_update_models", True),
            "health_check": cfg.get("health_check", {}),
            "balance": cfg.get("balance", {}),
            "accounts": accounts,
            "models": models,
        })

    return result


# ==================== Provider 配置 (供弹窗编辑用) ====================

async def _provider_config_exists(name: str) -> bool:
    try:
        await _read_json_async(CONFIG_DIR / f"{name}.json")
        return True
    except Exception:
        return False


@router.get("/config/providers/{name}")
async def get_provider_raw_config(name: str, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    if not await _provider_config_exists(name):
        raise HTTPException(status_code=404, detail=f"provider '{name}' 不存在")
    return await _read_json_async(CONFIG_DIR / f"{name}.json")


@router.post("/custom-providers")
async def create_custom_provider(data: dict, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    name = data.get("name", "").strip()
    _validate_provider_name(name)
    path = CONFIG_DIR / f"{name}.json"
    if await _provider_config_exists(name) or ModelClientPool.get_provider_pool(name):
        raise HTTPException(status_code=400, detail=f"渠道 '{name}' 已存在")

    if not data.get("accounts"):
        raise HTTPException(status_code=400, detail="自定义渠道必须至少添加一个账号")

    cfg = {
        "enabled": data.get("enabled", True),
        "type": "custom",
        "custom_channel": True,
        "remark": data.get("remark", ""),
        "protocol": data.get("protocol", "openai"),
        "base_url": data.get("base_url", ""),
        "chat_path": data.get("chat_path", ""),
        "models_path": data.get("models_path", "/v1/models"),
        "model_source": data.get("model_source", "api"),
        "custom_models": data.get("custom_models", []),
        "retry_count": data.get("retry_count", config.Config._load().get("retry", {}).get("max_retries", 3)),
        "supports_stream": data.get("supports_stream", True),
        "auto_update_models": data.get("auto_update_models", True),
        "model_redirects": data.get("model_redirects", data.get("model_aliases", {})),
        "model_aliases": data.get("model_aliases", {}),
        "model_whitelist": data.get("model_whitelist", []),
        "account_priority": data.get("account_priority", 0),
        "account_weight": data.get("account_weight", 0),
        "health_check": data.get("health_check", {"enabled": True, "interval_minutes": 30, "test_model": ""}),
        "balance": data.get("balance", {"enabled": False, "url": "", "method": "GET", "response_path": "balance", "min_balance": 0, "check_interval_minutes": 30}),
        "advanced_headers": data.get("advanced_headers", {}),
        "rate_limit": data.get("rate_limit", {"rpm_per_account": 0, "tpm_per_account": 0, "tpm_per_model": 0}),
        "accounts": data.get("accounts", []),
    }
    await _write_json_async(path, cfg)
    await config.Config.reload_async()
    await _load_provider_runtime(name, cfg)
    await _log_operation(token, "create_provider", "provider", name, None, cfg)
    return {"ok": True, "name": name}


@router.get("/custom-providers")
async def list_custom_providers(token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    return [
        {"name": name, **cfg}
        for name, cfg in config.Config.get_providers().items()
        if _is_custom_provider_config(cfg)
    ]


# ==================== Provider 操作 (热更新) ====================

@router.put("/providers/{name}/enabled")
async def toggle_provider(name: str, enabled: bool, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    path = CONFIG_DIR / f"{name}.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"provider '{name}' 不存在")
    cfg = _read_json(path)
    cfg["enabled"] = enabled
    _write_json(path, cfg)
    # 热更新：禁用时清空池，启用时重新加载并初始化
    pool = ModelClientPool.get_provider_pool(name)
    if pool:
        if not enabled:
            pool.clients.clear()
            await ModelClientPool.refresh_models()
        else:
            rpm = config.Config.get_provider_rpm_limit(name)
            aliases = config.Config.get_provider_model_aliases(name)
            whitelist = config.Config.get_provider_model_whitelist(name)
            cfg = config.Config.get_providers().get(name, {})
            provider_extra = {k: v for k, v in cfg.items() if k not in ("accounts", "enabled", "rate_limit")}
            provider_extra.update({"model_aliases": aliases, "model_whitelist": whitelist, "provider_name": name})
            pool.add_accounts(cfg.get("accounts", []), rpm, provider_extra)
            asyncio.create_task(_init_pool_and_refresh_models(pool))
    return {"ok": True}


@router.put("/providers/{name}/retry-count")
async def update_provider_retry_count(name: str, count: int = 3, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    path = CONFIG_DIR / f"{name}.json"
    cfg = await _read_json_async(path)
    cfg["retry_count"] = max(1, count)
    await _write_json_async(path, cfg)
    return {"ok": True, "retry_count": cfg["retry_count"]}


@router.put("/providers/{name}/clear-conversation")
async def update_clear_conversation(name: str, enabled: bool, max_age_hours: int = 2, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    path = CONFIG_DIR / f"{name}.json"
    if not path.exists():
        raise HTTPException(status_code=404)
    cfg = _read_json(path)
    cfg["clear_conversation"] = {"enabled": enabled, "max_age_hours": max_age_hours}
    _write_json(path, cfg)
    return {"ok": True}


@router.put("/providers/{name}/model-aliases")
async def update_model_aliases(name: str, aliases: dict, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    path = CONFIG_DIR / f"{name}.json"
    if not path.exists():
        raise HTTPException(status_code=404)
    cfg = _read_json(path)
    cfg["model_aliases"] = aliases
    _write_json(path, cfg)
    whitelist = cfg.get("model_whitelist", [])
    _update_pool_extra(name, aliases, whitelist)
    asyncio.create_task(ModelClientPool.refresh_models())
    return {"ok": True}


@router.put("/providers/{name}/model-whitelist")
async def update_model_whitelist(name: str, whitelist: list[str], token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    path = CONFIG_DIR / f"{name}.json"
    if not path.exists():
        raise HTTPException(status_code=404)
    cfg = _read_json(path)
    cfg["model_whitelist"] = whitelist
    _write_json(path, cfg)
    aliases = cfg.get("model_aliases", {})
    _update_pool_extra(name, aliases, whitelist)
    asyncio.create_task(ModelClientPool.refresh_models())
    return {"ok": True}


@router.post("/providers/{name}/refresh-models")
async def refresh_provider_models(name: str, authorization: Optional[str] = Header(None)):
    """手动刷新模型列表"""
    await _require_admin(authorization)
    if not ModelClientPool.get_provider_pool(name):
        raise HTTPException(status_code=404, detail=f"渠道 '{name}' 不存在")
    await ModelClientPool.refresh_models()
    return {"ok": True, "models": ModelClientPool.get_models_response().get("data", [])}


@router.post("/providers/{name}/health-check")
async def health_check_provider(name: str, authorization: Optional[str] = Header(None)):
    """手动检测渠道可用性"""
    await _require_admin(authorization)
    pool = ModelClientPool.get_provider_pool(name)
    if not pool:
        raise HTTPException(status_code=404, detail=f"渠道 '{name}' 不存在")
    results = []
    for c in pool.clients:
        ok = await c.provider.check_auth()
        c.auth_ok = ok
        c.auth_checked_at = time.time()
        c.auth_error = "" if ok else "检测失败"
        results.append({"username": c.username, "ok": ok, "error": c.auth_error})
    return {"ok": True, "accounts": results}


@router.post("/fetch-models")
async def fetch_models_endpoint(data: dict, token: str = Header(None, alias="Authorization")):
    """从上游 API 获取模型列表"""
    await _require_admin(token)
    base_url = (data.get("base_url") or "").rstrip("/")
    models_path = data.get("models_path", "/v1/models")
    api_key = data.get("api_key", "")
    if not base_url:
        raise HTTPException(status_code=400, detail="base_url 必填")
    import aiohttp
    try:
        async with aiohttp.ClientSession() as session:
            headers = {}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            async with session.get(base_url + models_path, headers=headers, timeout=aiohttp.ClientTimeout(total=30)) as response:
                if response.status != 200:
                    text = await response.text()
                    raise HTTPException(status_code=502, detail=f"上游返回 HTTP {response.status}: {text[:200]}")
                result = await response.json()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"请求失败: {e}")
    raw_models = result.get("data") if isinstance(result, dict) else result
    models = []
    for item in (raw_models or []):
        if isinstance(item, str):
            models.append({"id": item, "name": item})
        elif isinstance(item, dict):
            mid = item.get("id") or item.get("name") or item.get("model")
            if mid:
                models.append({"id": mid, "name": item.get("name", mid)})
    return {"ok": True, "models": models}


@router.put("/providers/{name}/custom")
async def update_custom_provider_config(name: str, data: dict, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    path = CONFIG_DIR / f"{name}.json"
    if not path.exists():
        raise HTTPException(status_code=404)
    cfg = _read_json(path)
    for key in (
        "remark", "protocol", "base_url", "chat_path", "models_path", "model_source",
        "custom_models", "model_aliases", "model_whitelist", "account_priority",
        "account_weight", "health_check", "balance", "advanced_headers", "rate_limit"
    ):
        if key in data:
            cfg[key] = data[key]
    _write_json(path, cfg)
    await _load_provider_runtime(name, cfg)
    return {"ok": True}


# ==================== 账号操作 (热更新) ====================

def _get_provider_path(name: str) -> Path:
    path = CONFIG_DIR / f"{name}.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"provider '{name}' 不存在")
    return path


@router.put("/providers/{name}/accounts/add")
async def add_account(name: str, data: dict, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    path = _get_provider_path(name)
    cfg = _read_json(path)
    data.setdefault("switch", True)
    cfg.setdefault("accounts", []).append(data)
    _write_json(path, cfg)

    rpm = cfg.get("rate_limit", {}).get("rpm_per_account", cfg.get("rate_limit", {}).get("requests_per_minute_per_account", 0))
    aliases = cfg.get("model_aliases", {})
    whitelist = cfg.get("model_whitelist", [])
    provider_extra = {k: v for k, v in cfg.items() if k not in ("accounts", "enabled", "rate_limit")}
    provider_extra.update({"model_aliases": aliases, "model_whitelist": whitelist, "provider_name": name})
    _reload_account_into_pool(name, data, rpm, provider_extra)
    await _log_operation(token, "add_account", "account", data.get("username"), None, {"provider": name, "account": data})
    return {"ok": True, "username": data.get("username")}


@router.put("/providers/{name}/accounts/{username}")
async def update_account(name: str, username: str, data: dict, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    path = _get_provider_path(name)
    cfg = _read_json(path)
    for i, acc in enumerate(cfg.get("accounts", [])):
        if acc.get("username") == username:
            cfg["accounts"][i] = data
            _write_json(path, cfg)

            rpm = cfg.get("rate_limit", {}).get("rpm_per_account", cfg.get("rate_limit", {}).get("requests_per_minute_per_account", 0))
            aliases = cfg.get("model_aliases", {})
            whitelist = cfg.get("model_whitelist", [])
            provider_extra = {k: v for k, v in cfg.items() if k not in ("accounts", "enabled", "rate_limit")}
            provider_extra.update({"model_aliases": aliases, "model_whitelist": whitelist, "provider_name": name})
            # 如果用户名变了，先移除旧账号
            if data.get("username") != username:
                _remove_account_from_pool(name, username)
            _reload_account_into_pool(name, data, rpm, provider_extra)
            return {"ok": True}
    raise HTTPException(status_code=404, detail=f"账号 '{username}' 不存在")


@router.delete("/providers/{name}/accounts/{username}")
async def delete_account(name: str, username: str, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    path = _get_provider_path(name)
    cfg = _read_json(path)
    accounts = cfg.get("accounts", [])
    cfg["accounts"] = [a for a in accounts if a.get("username") != username]
    if len(cfg["accounts"]) == len(accounts):
        raise HTTPException(status_code=404, detail=f"账号 '{username}' 不存在")
    _write_json(path, cfg)
    _remove_account_from_pool(name, username)
    await _log_operation(token, "delete_account", "account", username, {"provider": name, "account": accounts}, None)
    return {"ok": True}


@router.put("/providers/{name}/accounts/{username}/switch")
async def toggle_account_switch(name: str, username: str, switch: bool, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    path = _get_provider_path(name)
    cfg = _read_json(path)
    found = None
    for acc in cfg.get("accounts", []):
        if acc.get("username") == username:
            acc["switch"] = switch
            found = dict(acc)
            break
    if found is None:
        raise HTTPException(status_code=404, detail=f"账号 '{username}' 不存在")
    _write_json(path, cfg)

    rpm = cfg.get("rate_limit", {}).get("rpm_per_account", cfg.get("rate_limit", {}).get("requests_per_minute_per_account", 0))
    aliases = cfg.get("model_aliases", {})
    whitelist = cfg.get("model_whitelist", [])
    provider_extra = {k: v for k, v in cfg.items() if k not in ("accounts", "enabled", "rate_limit")}
    provider_extra.update({"model_aliases": aliases, "model_whitelist": whitelist, "provider_name": name})
    if switch:
        _reload_account_into_pool(name, found, rpm, provider_extra)
    else:
        _remove_account_from_pool(name, username)
    return {"ok": True}


@router.post("/providers/{name}/check-accounts")
async def check_provider_accounts(name: str, authorization: Optional[str] = Header(None)):
    """手动触发渠道所有账号状态检查"""
    await _require_admin(authorization)
    pool = ModelClientPool.get_provider_pool(name)
    if not pool:
        raise HTTPException(status_code=404, detail=f"渠道 '{name}' 不存在")
    asyncio.create_task(pool.check_account())
    return {"ok": True, "message": "账号状态检查已触发，请稍后刷新查看结果"}


@router.post("/providers/{name}/accounts/test")
async def test_provider_accounts(name: str, data: dict, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    pool = ModelClientPool.get_provider_pool(name)
    if not pool:
        raise HTTPException(status_code=404, detail=f"渠道 '{name}' 不存在")
    usernames = [data.get("username")] if data.get("username") else [c.username for c in pool.clients]
    model = data.get("model") or (ModelClientPool._models[0].get("id") if ModelClientPool._models else "")
    test_type = data.get("test_type", "health")
    results = []
    for c in pool.clients:
        if c.username not in usernames:
            continue
        try:
            if test_type == "balance" and hasattr(c.provider, "check_balance"):
                ok, balance, error = await c.provider.check_balance()
                results.append({"username": c.username, "ok": ok, "balance": balance, "error": error})
            elif test_type == "health":
                ok = await c.provider.check_auth()
                results.append({"username": c.username, "ok": ok, "error": "" if ok else "检测失败"})
            else:
                chunks = []
                stream = test_type == "stream"
                async for chunk in c.provider.chat(model, [{"role": "user", "content": "hi"}], stream=stream, max_tokens=8):
                    chunks.append(str(chunk)[:500])
                    if len(chunks) >= 3:
                        break
                results.append({"username": c.username, "ok": True, "preview": "\n".join(chunks)[:1000]})
        except Exception as e:
            error_info = {"username": c.username, "ok": False}
            if hasattr(e, 'status_code'):
                error_info["status_code"] = e.status_code
                error_info["error"] = getattr(e, 'detail', str(e)) or str(e)
            elif hasattr(e, 'status'):
                error_info["status_code"] = e.status
                error_info["error"] = getattr(e, 'message', str(e)) or str(e)
            else:
                error_info["error"] = str(e)
            results.append(error_info)
    return {"ok": True, "results": results}


@router.get("/accounts/{username}/daily-usage")
async def get_account_daily_usage(username: str, token: str = Header(None, alias="Authorization")):
    """获取指定账号今日在各渠道的使用次数"""
    await _require_admin(token)
    usage = ModelClientPool.get_account_daily_usage(username)
    daily_remaining = 2000
    daily_limit = 2000
    # 优先从 Provider.quotas 获取（ModelScope 的 CountQuota）
    for pool in ModelClientPool._provider_pools.values():
        for client in pool.clients:
            if client.username == username:
                if client.provider and client.provider.quotas:
                    # 查找 CountQuota 类型的 tracker
                    for t in client.provider.quotas.trackers:
                        from providers.quota import CountQuota
                        if isinstance(t, CountQuota):
                            daily_remaining = t.daily_remaining
                            daily_limit = t.daily_limit
                            break
                else:
                    daily_remaining = client.daily_requests_remaining
                    daily_limit = client.daily_requests_limit
                break
    return {"ok": True, "usage": usage, "daily_remaining": daily_remaining, "daily_limit": daily_limit}


@router.post("/providers/{name}/accounts/{username}/init")
async def init_account(name: str, username: str, authorization: Optional[str] = Header(None)):
    """手动初始化/重新认证单个账号"""
    await _require_admin(authorization)
    pool = ModelClientPool.get_provider_pool(name)
    if not pool:
        raise HTTPException(status_code=404, detail=f"渠道 '{name}' 不存在")
    for c in pool.clients:
        if c.username == username:
            now = time.time()
            try:
                ok = await c.provider.init_auth(True)
                c.auth_ok = ok
                c.auth_checked_at = now
                c.auth_error = "" if ok else "初始化返回失败"
                return {"ok": ok, "username": username}
            except Exception as e:
                c.auth_ok = False
                c.auth_checked_at = now
                c.auth_error = f"初始化异常: {e}"
                raise HTTPException(status_code=500, detail=f"初始化失败: {e}")
    raise HTTPException(status_code=404, detail=f"账号 '{username}' 未在运行池中")


# ==================== 代理池管理 ====================

@router.get("/config/proxies")
async def get_proxies(token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    return _read_json(CONFIG_FILE).get("proxies", [])


@router.put("/config/proxies")
async def update_proxies(data: list[dict], token: str = Header(None, alias="Authorization")):
    """全量更新代理池 [{name, url}]"""
    await _require_admin(token)
    cfg = _read_json(CONFIG_FILE)
    # 基本校验
    for item in data:
        if not item.get("name") or not item.get("url"):
            raise HTTPException(status_code=400, detail="代理配置必须包含 name 和 url")
    cfg["proxies"] = data
    _write_json(CONFIG_FILE, cfg)
    return {"ok": True, "count": len(data)}


# ==================== 最近请求日志 ====================

@router.get("/recent-logs")
async def get_recent_logs(limit: int = 50, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    from main import _recent_logs
    logs = list(_recent_logs)[-limit:]
    logs.reverse()
    return [dict(l) for l in logs]


@router.get("/request-logs")
async def query_request_logs(
    provider_name: str = "",
    account_username: str = "",
    api_key_name: str = "",
    model: str = "",
    success: Optional[bool] = None,
    stream: Optional[bool] = None,
    start_time: Optional[float] = None,
    end_time: Optional[float] = None,
    limit: int = 100,
    offset: int = 0,
    token: str = Header(None, alias="Authorization"),
):
    await _require_admin(token)
    filters = {
        "provider_name": provider_name,
        "account_username": account_username,
        "api_key_name": api_key_name,
        "model": model,
        "success": success,
        "stream": stream,
        "start_time": start_time,
        "end_time": end_time,
    }
    return await PostgresClient.query_request_logs(filters, min(limit, 500), offset)


@router.get("/request-logs/{log_id}")
async def get_request_log_detail(log_id: int, token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    row = await PostgresClient.get_request_log_detail(log_id)
    if not row:
        raise HTTPException(status_code=404, detail="日志不存在")
    return row


@router.get("/dashboard-stats")
async def get_dashboard_stats(
    provider_name: str = "",
    account_username: str = "",
    api_key_name: str = "",
    model: str = "",
    start_time: Optional[float] = None,
    end_time: Optional[float] = None,
    token: str = Header(None, alias="Authorization"),
):
    await _require_admin(token)
    return await PostgresClient.dashboard_stats({
        "provider_name": provider_name,
        "account_username": account_username,
        "api_key_name": api_key_name,
        "model": model,
        "start_time": start_time,
        "end_time": end_time,
    })


# ==================== 统计 ====================

@router.get("/stats")
async def get_stats(token: str = Header(None, alias="Authorization")):
    await _require_admin(token)
    from main import _token_stats
    from rate_limiter import RateLimiter
    now = time.time()
    provider_list = []
    for name in ModelClientPool.get_provider_names():
        pool = ModelClientPool.get_provider_pool(name)
        if pool:
            total = len(pool.clients)
            auth_count = sum(1 for c in pool.clients if c.provider.is_init())
            cooldown_count = sum(1 for c in pool.clients if now < c._cooldown_until)
            provider_list.append({
                "name": name,
                "total_accounts": total,
                "auth_ok": auth_count,
                "cooldown": cooldown_count,
            })

    return {
        "providers": provider_list,
        "models_count": len(ModelClientPool._models),
        "token_stats": {k: dict(v) for k, v in _token_stats.items()},
    }
