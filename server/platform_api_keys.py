"""平台接口密钥：面向外部系统的受限访问凭据与鉴权依赖。

与 api_keys（/v1 模型代理的 sk- 密钥）无关。这枚密钥用于调用本平台的对外
管理接口（/platform/v1/*）；每把密钥带一组权限作用域（scopes），当前支持：

* channels:read  — 查看渠道配置（渠道列表 / 基础配置 / 模型目录 / 代码渠道源码），
                   不含账号凭据
* channels:write — 更新渠道配置（基础配置窄写；可替换**已存在**代码渠道的源码，
                   不含渠道账号）
* providers:create — 添加供应商（新建渠道；创建代码渠道需同时具备 channels:write，
                   不含渠道账号凭据）
* models:upstream   — 获取渠道上游模型列表（只读）
* accounts:read  — 查看渠道账号信息（状态 / 限额 / 账号名 / 刷新账号信息 / 签到 / 额度），
                   账号名脱敏，不含任何凭据
* accounts:test  — 发送测试（向渠道账号发一次测试请求；会打上游、消耗额度）
* accounts:actions — 执行单账号动作（签到 / 刷新账号信息 / 同步额度等；会打上游并改变账号状态）
* accounts:write — 账号信息维护：修改账号 + 新增账号；开启后账号视图返回**全量内容**
                   （含凭据与明文账号名），这是唯一会吐凭据的 scope
* channels:delete — 删除渠道（不可恢复；删除前照旧落整份备份）

只存 token 的 SHA-256，明文仅在创建响应里返回一次。
"""
from __future__ import annotations

import hashlib
import secrets
import time

from fastapi import Depends, Header, HTTPException, Request
from loguru import logger

from db import PostgresClient

TOKEN_PREFIX = "plt_"

# 权限作用域目录（顺序即管理页展示顺序）。
SCOPE_CATALOG = (
    {
        "id": "channels:read",
        "label": "查看渠道配置",
        "description": "读取渠道列表、渠道基础配置、模型目录与代码渠道源码；不含渠道账号与任何上游凭据。",
    },
    {
        "id": "channels:write",
        "label": "更新渠道配置",
        "description": "修改渠道基础配置（地址 / 协议 / 限流 / 标注等），并可替换已存在的代码渠道源码"
                       "（先过编译校验，不能新建代码渠道）；不含渠道账号。",
    },
    {
        "id": "providers:create",
        "label": "添加供应商",
        "description": "新增供应商（内置模板或自定义渠道）。不含渠道账号凭据；"
                       "创建代码渠道需同时具备「更新渠道配置」。",
    },
    {
        "id": "models:upstream",
        "label": "获取上游模型",
        "description": "拉取渠道上游的全量模型列表（只读，会打上游）；响应里的账号名脱敏。",
    },
    {
        "id": "accounts:read",
        "label": "查看账号信息",
        "description": "查看渠道账号的状态、限额、账号名（脱敏）、刷新账号信息、签到与额度；"
                       "不含账号详情与任何上游凭据。",
    },
    {
        "id": "accounts:test",
        "label": "发送测试",
        "description": "向渠道账号发送一次测试请求（验证账号是否可用）。会打上游、消耗额度，"
                       "成功会解除该账号的运行时冻结；响应里的账号名脱敏。",
    },
    {
        "id": "accounts:actions",
        "label": "签到 / 刷新账号信息",
        "description": "手动执行单个账号的账号动作：签到、刷新账号信息（换票）、同步额度等。"
                       "会打上游并改变账号状态（领额度、换凭证、清条件态）；响应里的账号名脱敏。",
    },
    {
        "id": "accounts:write",
        "label": "账号信息维护（全量）",
        "description": "修改渠道账号与新增账号；开启后账号视图返回**全量内容**（含凭据与明文账号名），"
                       "这是唯一会吐凭据的 scope，请按渠道凭据的保管级别持有。",
    },
    {
        "id": "channels:delete",
        "label": "删除渠道",
        "description": "删除整条渠道（不可恢复）。删除前照旧落整份备份（deleted_backups/），"
                       "并清理路由 / API Key 过滤引用、释放运行池。",
    },
)
_SCOPE_IDS = frozenset(item["id"] for item in SCOPE_CATALOG)

# last_used_at 节流写：同一接口高并发时不逐请求落库。
_last_touch: dict[int, float] = {}
_TOUCH_INTERVAL = 60.0


def scope_catalog() -> list[dict]:
    """权限作用域目录（管理页与 /platform/v1/scopes 共用，返回副本防外部篡改）。"""
    return [dict(item) for item in SCOPE_CATALOG]


def normalize_scopes(value) -> list[str]:
    """白名单归一化：只收目录里声明的 scope，去重保序；未知项抛 400。"""
    if value is None:
        return []
    if not isinstance(value, (list, tuple, set)):
        raise HTTPException(status_code=400, detail="scopes 必须是字符串数组")
    out: list[str] = []
    for item in value:
        scope = str(item or "").strip()
        if not scope:
            continue
        if scope not in _SCOPE_IDS:
            raise HTTPException(status_code=400, detail=f"未知权限作用域：{scope}")
        if scope not in out:
            out.append(scope)
    return out


def generate_token() -> str:
    """铸造一枚平台接口密钥明文。"""
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """token 的存储形态：SHA-256（不落明文）。"""
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def make_token_prefix(token: str) -> str:
    """展示用脱敏前缀。"""
    t = (token or "").strip()
    if not t:
        return ""
    if len(t) <= 16:
        return t
    return t[:12] + "…" + t[-4:]


def _extract_token(authorization: str | None, x_api_key: str | None) -> str | None:
    """同时认 Authorization: Bearer plt_… 与 X-API-Key: plt_…。

    只认本类密钥的前缀；admin 的 Bearer token / sk- 模型密钥不会被误判成平台密钥。
    """
    if authorization and authorization.startswith("Bearer "):
        tok = authorization[7:].strip()
        if tok.startswith(TOKEN_PREFIX):
            return tok
    if x_api_key:
        tok = x_api_key.strip()
        if tok.startswith(TOKEN_PREFIX):
            return tok
    return None


async def authenticate_platform_token(token: str | None) -> dict:
    """校验平台接口密钥并返回密钥行（含 scopes）；失败抛 401。"""
    if not token:
        raise HTTPException(
            status_code=401,
            detail="缺少平台接口密钥（Authorization: Bearer plt_… 或 X-API-Key）",
        )
    row = await PostgresClient.get_platform_api_key_by_hash(hash_token(token))
    if row is None:
        raise HTTPException(status_code=401, detail="平台接口密钥无效")
    if row.get("disabled"):
        raise HTTPException(status_code=401, detail="平台接口密钥已停用")
    expires = row.get("expires_at")
    if expires is not None:
        try:
            if expires and time.time() > float(expires):
                raise HTTPException(status_code=401, detail="平台接口密钥已过期")
        except (TypeError, ValueError):
            pass  # 异常时间戳按不处理
    # last_used_at / usage_count 节流更新，统计失败不阻断业务。
    key_id = row.get("id")
    if key_id is not None:
        now = time.time()
        if now - _last_touch.get(key_id, 0.0) >= _TOUCH_INTERVAL:
            _last_touch[key_id] = now
            try:
                await PostgresClient.touch_platform_api_key(key_id)
            except Exception:  # noqa: BLE001
                logger.debug("[platform-api-key] touch failed id={}", key_id)
    return row


def require_platform_key():
    """依赖：仅要求「密钥有效」，不查具体作用域（供 scopes 目录这类元接口）。"""

    async def _dep(
        request: Request,
        authorization: str | None = Header(None),
        x_api_key: str | None = Header(None, alias="X-API-Key"),
    ) -> dict:
        row = await authenticate_platform_token(_extract_token(authorization, x_api_key))
        request.state.platform_key_row = row
        return row

    return _dep


def require_scope(*scopes: str):
    """依赖工厂：要求密钥有效且具备指定作用域之一（OR 语义），缺权限抛 403。

    传多个 scope 表示「具备其中任意一个即可」（如 accounts 视图 read/write 都能列）；
    403 文案列出全部候选，便于对接方对照 /platform/v1/scopes 补权限。
    """
    wanted = tuple(dict.fromkeys(s.strip() for s in scopes if s and s.strip()))

    async def _dep(key_row: dict = Depends(require_platform_key())) -> dict:
        held = key_row.get("scopes", [])
        if not any(s in held for s in wanted):
            raise HTTPException(status_code=403, detail=f"密钥缺少权限：{' / '.join(wanted)}")
        return key_row

    return _dep
