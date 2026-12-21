"""存储源管理 API（统一源模型）：源 CRUD + 模块→源矩阵 + 连通性测试。

全部接口管理员鉴权（复用 :func:`.routes._require_admin`，与市场管理同口径）。

模型（定稿）：**源**是实体——``official``（官方市场仓）内置恒在、坐标在 .env
（DB 只存分支等管理面字段），自定义源本地目录/WebDAV/S3/网盘由管理员添加；
**模块→源矩阵**决定每个市场模块（MCP/插件/Skill/渠道模板/项目提示词/节点/
移动端/设备控制/服务端）读写用哪个源——**读写共用一份配置**，读严格不回落。

配置读写只经 :mod:`.storage_config` 的源模型 API（凭据对外脱敏、upsert 凭据
留空保留旧值、official 保护、模块写入换算 zones 都在那一层），本模块只做
HTTP 形态与错误映射：

- StorageError → 400（配置非法 / 未知 id / 拒删等业务拒绝）
- 连通性探针失败 → 200 + ``{"ok": false}``（测试端点不 500，结果即响应）
- 未配置源测试 → 404

对源配置的任何写操作都顺手失效 relay 的直链缓存（public_base / 直链优先改了，
旧缓存里的 302 地址可能已过期失效）。
"""
from __future__ import annotations

import asyncio
import datetime
import secrets
import time
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException

from ..models import User
from . import storage_config
from .routes import _require_admin
from .storage import StorageError

router = APIRouter(prefix="/api/v1/marketplace/storage", tags=["marketplace-storage-admin"])

# 连通性测试整体超时（write/read/delete 三个 RTT 都含在内，网盘型后端首次
# 还要拿 token，给足余量；管理页轮询场景不会高频触发）。
_PROBE_TIMEOUT_SECONDS = 30
_PROBE_DIR = "storage-probe"


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _invalidate_direct_cache() -> None:
    """relay 直链缓存失效（尽力而为：relay 未挂载/循环 import 风险时静默跳过）。"""
    try:
        from .storage_relay import invalidate_direct_cache

        invalidate_direct_cache()
    except Exception:  # noqa: BLE001 - 缓存失效失败无害，下一 TTL 自然过期
        pass


@router.get("/config")
async def get_config(_: User = Depends(_require_admin)) -> dict:
    """全量存储配置：源列表（官方 + 自定义脱敏）+ 模块→源矩阵 + 字典。"""
    return await storage_config.public_view()


@router.put("/config/modules/{module}")
async def set_module_source(
    module: str, body: dict[str, Any] = Body(...), _: User = Depends(_require_admin)
) -> dict:
    """设置模块 → 源绑定（读写共用）。body.source_id 空串 = 回落官方源。"""
    try:
        config = await storage_config.set_module_source(
            module, str(body.get("source_id") or "")
        )
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    _invalidate_direct_cache()
    return {"ok": True, "config": config}


@router.put("/config/settings")
async def update_settings(
    body: dict[str, Any] = Body(...), _: User = Depends(_require_admin)
) -> dict:
    """热配置官方源坐标覆盖与平台对外地址（保存即生效，无需重启）。

    body 子集合并：official.repo_url / official.github_branch / official.github_token
    （token 留空保留旧值）与 public_base（空串 = 自动推导）。
    """
    official = body.get("official") if isinstance(body.get("official"), dict) else None
    public_base = body.get("public_base")
    if official is None and public_base is None:
        raise HTTPException(status_code=400, detail="official 与 public_base 至少给一个")
    try:
        return await storage_config.update_storage_settings(
            official=official, public_base=public_base
        )
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.post("/sources")
async def upsert_source(
    entry: dict[str, Any] = Body(...), _: User = Depends(_require_admin)
) -> dict:
    """新增/更新一条自定义源（同 id 覆盖）。返回脱敏后的单条形态。"""
    try:
        public = await storage_config.upsert_source(entry)
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    _invalidate_direct_cache()
    return {"ok": True, "source": public}


@router.delete("/sources/{source_id}")
async def remove_source(source_id: str, _: User = Depends(_require_admin)) -> dict:
    """删除一条自定义源；official 不可删，仍被模块绑定（zone 绑定）时 400。"""
    try:
        config = await storage_config.remove_source(source_id)
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    _invalidate_direct_cache()
    return {"ok": True, "config": config}


@router.post("/sources/{source_id}/test")
async def test_source(source_id: str, _: User = Depends(_require_admin)) -> dict:
    """连通性测试：写探针 JSON → 读回验证 → 清理，全过才算 ok。

    结果恒 200（测试端点不该 500）；整体 30s 超时保护（网盘型后端首次
    取 token + 三次 RTT）。官方源走 GitHubContentsStorage 探针（token 在 .env，
    探针会真实读写官方市场仓——token 未配置时探针报错即 ok:false）。
    """
    started = time.monotonic()

    from . import storage as mp_storage

    try:
        if source_id == storage_config._OFFICIAL_ID:  # noqa: SLF001 - 同包契约常量
            # 官方源：被 UI 热配置覆盖过 → 按 DB 条目实例化（GitHubRepoStorage）；
            # 未覆盖 → env 内置 GitHubContentsStorage。两者探针口径一致。
            entry = mp_storage._builtin_entry(source_id)  # noqa: SLF001 - 同包协作
            storage_instance = (
                mp_storage._new_storage_for(entry)  # noqa: SLF001 - 同包协作
                if entry is not None else mp_storage.GitHubContentsStorage()
            )
        else:
            entry = mp_storage._resolve_backend(source_id)  # noqa: SLF001 - 同包协作（同步版）
            if entry is None:
                raise StorageError("internal: github handled above")
            storage_instance = mp_storage._new_storage_for(entry)  # noqa: SLF001 - 同包协作
    except StorageError:
        raise HTTPException(status_code=404, detail="storage source not found") from None

    async def _probe() -> None:
        token = secrets.token_hex(8)
        path = f"{_PROBE_DIR}/{token}.json"
        payload = {"ts": datetime.datetime.now(datetime.timezone.utc).isoformat()}
        await storage_instance.write_json(path, payload, "storage-admin: probe write")
        got = await storage_instance.read_json_or_none(path)
        if not got or got[0] != payload:
            raise StorageError("探针读回不一致")
        if not await storage_instance.delete_file(path, "storage-admin: probe cleanup"):
            raise StorageError("探针清理失败")

    try:
        await asyncio.wait_for(_probe(), timeout=_PROBE_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        return {"ok": False, "error": "timeout", "latency_ms": _ms(started)}
    except StorageError as exc:
        return {"ok": False, "error": str(exc), "latency_ms": _ms(started)}
    except Exception as exc:  # noqa: BLE001 - 后端实现兜底契约是 StorageError，这里防御非预期异常
        return {"ok": False, "error": str(exc) or exc.__class__.__name__, "latency_ms": _ms(started)}
    return {"ok": True, "latency_ms": _ms(started)}
