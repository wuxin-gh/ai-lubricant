"""节点载体路由。

挂在管理端 ``/api/v1/admin`` 下，与节点控制面/创空间同前缀（前端「节点列表 →
部署」弹框的所有调用都在一个资源路径下）。权限与节点入驻一致：``_require_admin``
——载体部署会把节点的入驻凭据交给第三方环境（ModelScope / AutoClaw 沙箱），
属管理员级操作。

与创空间的面板差异：创空间的部署是「推送 + 用户点上线」，请求内能返回；载体的
部署要等节点真拨回来（分钟级），所以 **deploy 只受理、不阻塞**——立刻返回并在
后台跑，进度写 ``NodeCarrierBinding.progress``，前端轮询 ``GET …/carrier``。
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import carrier_service
from .carrier_loader import CarrierSpecError, invalidate_cache, load_carrier_class
from .deps import get_current_user
from .models import User

admin_router = APIRouter(prefix="/api/v1/admin", tags=["user-platform-carrier"])


async def _require_admin(user: User = Depends(get_current_user)) -> User:
    """Gate carrier endpoints to platform administrators（口径同 routes_studio）。"""
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


class CarrierDeployReq(BaseModel):
    carrier: str
    config: dict | None = None
    server_url: str = ""
    role: str = "execution"
    keepalive_policy: str = "on_demand"
    keepalive_interval_minutes: int = 8


class CarrierPolicyReq(BaseModel):
    keepalive_policy: str
    keepalive_interval_minutes: int | None = None
    on_demand_cooldown_seconds: int | None = None


class CarrierSpecReq(BaseModel):
    source: str
    label: str = ""
    enabled: bool = True


def _guard(exc: Exception) -> HTTPException:
    if isinstance(exc, (carrier_service.CarrierError, CarrierSpecError)):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}")


# ── 载体目录（前端动态渲染 Tab）────────────────────────────────────────────────

@admin_router.get("/node-carriers")
async def list_node_carriers(_: object = Depends(_require_admin)) -> dict:
    """可用载体列表（MANIFEST + 已实现钩子）。前端据此渲染「安装方式」Tab。"""
    try:
        return {"carriers": await carrier_service.list_carriers()}
    except Exception as exc:  # noqa: BLE001
        raise _guard(exc)


@admin_router.get("/node-carriers/specs")
async def list_carrier_specs(_: object = Depends(_require_admin)) -> dict:
    """载体 spec 源码台账（管理端编辑页用）。"""
    from .models_carrier import NodeCarrierSpec

    rows = await NodeCarrierSpec.all().order_by("name")
    return {"specs": [{
        "name": r.name, "label": r.label, "enabled": r.enabled, "builtin": r.builtin,
        "sha1": r.sha1[:12], "load_error": r.load_error or "",
        "source_len": len(r.source or ""),
        "updated_at": r.updated_at.isoformat() if r.updated_at else "",
    } for r in rows]}


@admin_router.get("/node-carriers/specs/{name}")
async def get_carrier_spec(name: str, _: object = Depends(_require_admin)) -> dict:
    from .models_carrier import NodeCarrierSpec

    row = await NodeCarrierSpec.get_or_none(name=name)
    if row is None:
        raise HTTPException(status_code=404, detail=f"载体 {name} 不存在")
    return {"name": row.name, "label": row.label, "enabled": row.enabled,
            "builtin": row.builtin, "sha1": row.sha1[:12],
            "load_error": row.load_error or "", "source": row.source}


@admin_router.put("/node-carriers/specs/{name}")
async def put_carrier_spec(
    name: str, body: CarrierSpecReq, _: object = Depends(_require_admin),
) -> dict:
    """新增/覆盖载体源码。**先校验能加载**再落库（否则会把坏源码写进生产）。"""
    from .models_carrier import NodeCarrierSpec

    try:
        cls = load_carrier_class(name, body.source)
    except CarrierSpecError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    manifest = dict(getattr(cls, "MANIFEST", {}) or {})
    label = body.label.strip() or str(manifest.get("label") or name)
    import hashlib

    sha1 = hashlib.sha1(body.source.encode("utf-8")).hexdigest()
    row = await NodeCarrierSpec.get_or_none(name=name)
    if row is None:
        await NodeCarrierSpec.create(
            name=name, label=label, source=body.source,
            enabled=body.enabled, sha1=sha1, builtin=False,
        )
    else:
        row.label, row.source = label, body.source
        row.enabled, row.sha1, row.load_error = body.enabled, sha1, ""
        await row.save()
    invalidate_cache(name)
    return {"name": name, "label": label, "sha1": sha1[:12], "ok": True}


# ── 部署 / 进度 / 唤醒 / 策略 / 解绑 ───────────────────────────────────────────

@admin_router.post("/nodes/{node_id}/carrier/deploy")
async def deploy_carrier(
    node_id: str, body: CarrierDeployReq, _: object = Depends(_require_admin),
) -> dict:
    """受理部署：立刻返回，后台跑 provision→bootstrap→等拨回。

    不阻塞的原因：等节点拨回可到 600s，HTTP 请求不该挂那么久；进度写 binding，
    前端轮询 ``GET /nodes/{id}/carrier``。
    """
    if body.keepalive_policy not in ("off", "on_demand", "timed"):
        raise HTTPException(status_code=400, detail="keepalive_policy 取值非法")

    # 先确认载体存在且能加载（早失败，别等后台任务里才炸）
    try:
        await carrier_service.load_spec(body.carrier)
    except Exception as exc:  # noqa: BLE001
        raise _guard(exc)

    async def _run():
        try:
            result = await carrier_service.deploy_carrier_node(
                node_id, body.carrier,
                config=body.config or {},
                server_url=body.server_url,
                role=body.role,
                keepalive_policy=body.keepalive_policy,
                keepalive_interval_minutes=body.keepalive_interval_minutes,
            )
            if not result.get("ok"):
                from loguru import logger

                logger.warning("[carrier] deploy {} failed at {}: {}",
                               node_id, result.get("stage"), result.get("error"))
        except Exception:  # noqa: BLE001 - 后台任务异常只落日志（进度行已记 failed）
            from loguru import logger

            logger.exception("[carrier] deploy {} crashed", node_id)

    asyncio.create_task(_run(), name=f"carrier-deploy-{node_id}")
    return {"node_id": node_id, "carrier": body.carrier, "started": True,
            "note": "已受理，轮询 GET /nodes/{id}/carrier 看进度"}


@admin_router.get("/nodes/{node_id}/carrier")
async def get_carrier(node_id: str, _: object = Depends(_require_admin)) -> dict:
    """部署进度 + 宿主状态 + 保活策略（面板主轮询口）。"""
    try:
        return await carrier_service.get_carrier_status(node_id)
    except Exception as exc:  # noqa: BLE001
        raise _guard(exc)


@admin_router.post("/nodes/{node_id}/carrier/keepalive")
async def keepalive_carrier(node_id: str, _: object = Depends(_require_admin)) -> dict:
    """手动「立即唤醒」（不论策略，随时可点）。"""
    try:
        return await carrier_service.keepalive_now(node_id)
    except Exception as exc:  # noqa: BLE001
        raise _guard(exc)


@admin_router.post("/nodes/{node_id}/carrier/policy")
async def set_carrier_policy(
    node_id: str, body: CarrierPolicyReq, _: object = Depends(_require_admin),
) -> dict:
    """改保活策略（定时 / 按需 / 关闭）+ 间隔。"""
    from .models_carrier import NodeCarrierBinding

    if body.keepalive_policy not in ("off", "on_demand", "timed"):
        raise HTTPException(status_code=400, detail="keepalive_policy 取值非法")
    binding = await NodeCarrierBinding.get_or_none(node_id=node_id)
    if binding is None:
        raise HTTPException(status_code=404, detail="该节点没有载体绑定")
    binding.keepalive_policy = body.keepalive_policy
    if body.keepalive_interval_minutes is not None:
        # 下限 1 分钟；上限 1440（一天）——比这更长的间隔没有保活意义
        binding.keepalive_interval_minutes = max(1, min(int(body.keepalive_interval_minutes), 1440))
    if body.on_demand_cooldown_seconds is not None:
        binding.on_demand_cooldown_seconds = max(60, int(body.on_demand_cooldown_seconds))
    await binding.save()
    return {"node_id": node_id, "ok": True,
            "keepalive_policy": binding.keepalive_policy,
            "keepalive_interval_minutes": binding.keepalive_interval_minutes,
            "on_demand_cooldown_seconds": binding.on_demand_cooldown_seconds}


@admin_router.post("/nodes/{node_id}/carrier/teardown")
async def teardown_carrier(node_id: str, _: object = Depends(_require_admin)) -> dict:
    """解绑载体（不清理远端资产）。"""
    try:
        return await carrier_service.teardown_carrier(node_id)
    except Exception as exc:  # noqa: BLE001
        raise _guard(exc)


# ════════════════════════════════════════════════════════════════════════════
# 自定义管理节点（type=custom）：把载体代码挂在**管理节点**上
# ════════════════════════════════════════════════════════════════════════════

class CustomManagerReq(BaseModel):
    """新建/更新自定义管理节点的载体代码与参数。

    ``source`` 是贴的载体 spec（普通类 + MANIFEST + 异步钩子）；``config`` 是参数
    （provider / model / server_address 等，按 MANIFEST.fields 填）。服务端**先校验
    代码能加载**再落库，避免把坏代码写进生产。
    """
    source: str
    config: dict | None = None
    keepalive_policy: str = "on_demand"
    keepalive_interval_minutes: int = 8


class CustomManagerCodeReq(BaseModel):
    """详情弹框「代码」Tab 的保存体（只改代码/参数，不动策略）。"""
    source: str
    config: dict | None = None
    keepalive_policy: str | None = None
    keepalive_interval_minutes: int | None = None


class ChildNodeReq(BaseModel):
    """在自定义管理节点下加一个执行节点。"""
    node_name: str = ""
    server_url: str = ""
    config: dict | None = None
    manager_node_id: str = ""


@admin_router.post("/node-carriers/preview")
async def preview_carrier_source(
    body: CustomManagerCodeReq, _: object = Depends(_require_admin),
) -> dict:
    """贴一段载体代码 → 校验 + 返回 MANIFEST（前端据此渲染参数表单）。

    不落库、不影响任何节点：管理端建/改自定义管理节点时先 preview，拿到 MANIFEST.fields
    渲染参数输入框，再提交保存。
    """
    try:
        cls = load_carrier_class("preview", body.source)
    except CarrierSpecError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    manifest = dict(cls.MANIFEST)
    from .carrier_loader import hook_names

    manifest["hooks"] = list(hook_names(cls))
    manifest["default_keepalive"] = manifest.get("default_keepalive") or {
        "policy": "on_demand", "interval_minutes": 8,
    }
    return {"ok": True, "manifest": manifest}


@admin_router.post("/nodes/{node_id}/carrier/custom")
async def create_custom_carrier_manager(
    node_id: str, body: CustomManagerReq, _: object = Depends(_require_admin),
) -> dict:
    """把载体代码挂到这个管理节点上（type=custom）。

    管理节点本身没有宿主、不拨号（passive_management）：它的职责是通过这段代码
    去外部（AutoClaw 沙箱 / 创空间 / …）创建并保活它名下的执行节点。
    """
    try:
        return await carrier_service.create_custom_manager(
            node_id,
            source=body.source,
            config=body.config or {},
            keepalive_policy=body.keepalive_policy,
            keepalive_interval_minutes=body.keepalive_interval_minutes,
        )
    except Exception as exc:  # noqa: BLE001
        raise _guard(exc)


@admin_router.get("/nodes/{node_id}/carrier/source")
async def get_custom_carrier_source(
    node_id: str, _: object = Depends(_require_admin),
) -> dict:
    """读自定义管理节点的载体代码（详情弹框「代码」Tab）。"""
    try:
        return await carrier_service.get_custom_manager_source(node_id)
    except Exception as exc:  # noqa: BLE001
        raise _guard(exc)


@admin_router.put("/nodes/{node_id}/carrier/source")
async def put_custom_carrier_source(
    node_id: str, body: CustomManagerCodeReq, _: object = Depends(_require_admin),
) -> dict:
    """保存载体代码（改完即热更新：sha1 缓存键带 node_id）。"""
    try:
        return await carrier_service.put_custom_manager_source(
            node_id,
            source=body.source,
            config=body.config,
            keepalive_policy=body.keepalive_policy,
            keepalive_interval_minutes=body.keepalive_interval_minutes,
        )
    except Exception as exc:  # noqa: BLE001
        raise _guard(exc)


@admin_router.post("/nodes/{manager_node_id}/carrier/children")
async def create_carrier_child_node(
    manager_node_id: str, body: ChildNodeReq, _: object = Depends(_require_admin),
) -> dict:
    """在自定义管理节点下加一个执行节点：入驻 → 用管理节点的代码 provisioning → 等拨回。

    立刻返回（后台跑，可到分钟级）；进度看 ``GET /nodes/{child_id}/carrier``。
    """
    from loguru import logger

    from .node_client.client import get_local_node_client
    from .nodes_service import save_node_bootstrap

    try:
        client = get_local_node_client()
        onboarded = await client.onboard_node(
            role="execution",
            startup_method="standalone",
            node_name=(body.node_name or "").strip() or None,
            manager_node_id=manager_node_id,
        )
        node_id = str(onboarded.get("node_id") or "")
        secret = str(onboarded.get("secret") or "")
        if not node_id or not secret:
            raise HTTPException(status_code=502, detail=f"入驻未返回 node_id/secret：{list(onboarded)}")
        # 拨回地址：请求显式 > 管理节点 config.server_address
        from .models_carrier import NodeCarrierBinding

        mgr = await NodeCarrierBinding.get_or_none(node_id=manager_node_id)
        server_url = (body.server_url or "").strip() or str((mgr.config or {}).get("server_address") or "") \
            if mgr else (body.server_url or "").strip()
        if server_url:
            try:
                await save_node_bootstrap(
                    node_id, secret=secret, server_url=server_url,
                    role="execution", startup_method="standalone",
                )
            except Exception:  # noqa: BLE001 - Redis 不可用时载体走台账兜底
                logger.debug("[carrier] child bootstrap record skipped (redis unavailable)")
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _guard(exc)

    async def _run():
        try:
            result = await carrier_service.deploy_child_node(
                node_id, manager_node_id,
                config=body.config or {}, server_url=server_url, role="execution",
            )
            if not result.get("ok"):
                logger.warning("[carrier] child {} deploy failed at {}: {}",
                               node_id, result.get("stage"), result.get("error"))
        except Exception:  # noqa: BLE001 - 后台任务异常只落日志（进度行已记 failed）
            logger.exception("[carrier] child {} deploy crashed", node_id)

    asyncio.create_task(_run(), name=f"carrier-child-{node_id}")
    return {"node_id": node_id, "manager_node_id": manager_node_id, "started": True,
            "note": "已受理；轮询 GET /nodes/{child_id}/carrier 看进度"}
