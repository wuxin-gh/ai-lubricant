"""iOS WDA job 路由（Stage 3）：签名配置管理 + WDA job 调度。

用户上传签名配置（asc p8 / p12+mobileprovision），服务端托管；WDA 产物不再单独
入库——prepare 时从市场 device-control iOS 发行版解析（GitHub Release 直链 +
sha256），宿主节点经自身出口代理下载后重签安装。job 路由发起
prepare/renew/reinstall，轮询 job 进度，取消 job。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .deps import get_current_user
from .models import User

router = APIRouter(prefix="/api/v1/users/ios", tags=["ios-management"])

# WDA runner 的官方默认 bundle id。付费（ASC / 他人 P12）可直接用；免费 personal-team
# 的描述文件只覆盖使用者自己在 Xcode 创建的 App ID——prepare 时必须传使用者自己的
# bundle id（节点重签会把 app id 改写成它，profile 不匹配则安装失败）。
DEFAULT_WDA_BUNDLE_ID = "com.facebook.WebDriverAgentRunner.xctrunner"


class CreateSigningProfileReq(BaseModel):
    name: str
    kind: str  # "asc" | "p12" | "presigned"
    # For asc: p8_key, key_id, issuer_id, team_id
    # For p12: p12_base64, p12_password, mobileprovision_base64
    # For presigned: no secret_data required (the host skips signing entirely)
    secret_data: dict[str, Any]


class WdaJobRequest(BaseModel):
    device_id: str
    action: str  # "prepare", "renew", "reinstall"
    signing_profile_id: int | None = None
    # 留空 = 回退 prepare 落库的绑定值（renew / 自动续签不传）；再没有才用
    # WDA 官方默认。免费签名（自备 P12）在 prepare 时必须传使用者自己的 App ID。
    wda_bundle_id: str = ""
    xctest_config_name: str = ""


async def _resolve_market_wda_asset() -> dict:
    """从市场 device-control iOS 发行版解析 WDA 产物（GitHub Release 直链 + sha256）。

    prepare / renew / reinstall 都走这条：节点收到 artifact 后才下载校验
    （artifact=None 会在节点侧 artifact_missing 即停）。市场产物由宿主节点
    经自身出口代理下载。

    raises HTTPException(412) when the market has no iOS asset / no url+digest.
    """
    from server import device_control_release_catalog as dcrc

    snapshot = await dcrc.get_latest_release()
    asset = dcrc.select_asset(snapshot, "ios")
    if asset is None:
        raise HTTPException(
            status_code=412,
            detail="市场尚未发布 WDA iOS 产物（需运营方先在 device-control-versions 上传 iOS 包）",
        )
    digest = str(asset.get("digest") or "")
    # 市场侧 digest 形如 "sha256:<hex>"，剥前缀给节点 Fetch 比对
    sha256 = digest[7:] if digest.lower().startswith("sha256:") else digest
    if not sha256 or not asset.get("download_url"):
        raise HTTPException(status_code=412, detail="市场 iOS 产物缺少下载地址或校验值")
    return {
        "sha256": sha256,
        "download_url": asset.get("download_url"),
        "size_bytes": asset.get("size_bytes"),
        "version": str(asset.get("version") or snapshot.get("version") or ""),
    }


async def _resolve_signing_profile(
    profile_id: int | None, owner_user_id: str, *, fallback_binding_id=None
) -> dict | None:
    """取签名配置（含 secret_data），renew/reinstall 未显式传时回退到 binding。"""
    from server import ios_store

    effective_id = profile_id
    if effective_id is None and fallback_binding_id is not None:
        effective_id = fallback_binding_id
    if not effective_id:
        return None
    profile = await ios_store.get_signing_profile_secret(int(effective_id), owner_user_id)
    if not profile:
        raise HTTPException(status_code=404, detail="签名配置不存在")
    return {
        "kind": profile.get("kind"),
        "secret_data": profile.get("secret_data"),
    }


def _resolve_wda_bundle_id(body_value: str | None, ios_info: dict) -> str:
    """bundle id 解析优先级：本次显式传入 > prepare 落库绑定 > WDA 官方默认。

    renew / 自动续签不带 bundle id（WdaJobRequest 默认空串），必须回退绑定值——
    免费签名的设备装的是使用者自己的 bundle id，回落官方默认会重签+启动失败。
    """
    explicit = (body_value or "").strip()
    if explicit:
        return explicit
    bound = str((ios_info or {}).get("wda_bundle_id") or "").strip()
    return bound or DEFAULT_WDA_BUNDLE_ID


async def _persist_wda_binding(
    resource_id: int,
    ios_info: dict,
    *,
    signing_profile_id: int | None,
    wda_version: str | None = None,
    wda_bundle_id: str | None = None,
) -> None:
    """把本次 prepare 用的签名配置/WDA 市场版本/bundle id 落进 device.data.ios。

    自动续签（ios_auto_renew）靠 signing_profile_id 知道「用哪套签名配置续期」，
    靠 wda_bundle_id 知道「签成哪个 app id」（免费签名是使用者自己的 id，renew
    不带值必须从这里回退，不能回落官方默认）。wda_version 只是记录便于排查
    （prepare 用的市场 device-control iOS 版本）。
    best-effort：落库失败不阻塞 job（job 已派发，回滚无意义），只记日志。
    """
    import builtin_tool_store as store

    payload = dict(ios_info or {})
    if signing_profile_id is not None:
        payload["signing_profile_id"] = int(signing_profile_id)
    if wda_version:
        payload["wda_version"] = str(wda_version)
    if wda_bundle_id:
        payload["wda_bundle_id"] = str(wda_bundle_id)
    try:
        await store.update_resource(resource_id, {"ios": payload})
    except Exception:  # noqa: BLE001
        import logging

        logging.getLogger(__name__).warning(
            "[ios-wda] persist signing binding failed (resource=%s)", resource_id, exc_info=True
        )


async def _owned_device(resource_id: int, user: User) -> dict:
    import builtin_tool_store as store

    resource = await store.get_resource(resource_id, owner_user_id=str(user.id))
    if resource is None or resource.get("resource_type") != "device":
        raise HTTPException(status_code=404, detail="设备不存在")
    return resource


# ── 签名配置管理 ──────────────────────────────────────────────────────────────

@router.post("/signing-profiles")
async def create_signing_profile(body: CreateSigningProfileReq, user: User = Depends(get_current_user)) -> dict:
    """上传签名配置（asc p8 / p12+mobileprovision / presigned 已签名直装）。"""
    from server import ios_store

    if not body.name.strip():
        raise HTTPException(status_code=400, detail="签名配置名称必填")
    if body.kind not in ("asc", "p12", "presigned"):
        raise HTTPException(status_code=400, detail="kind 必须是 asc / p12 / presigned")

    # Validate required fields (presigned carries no credential).
    if body.kind == "asc":
        required = {"p8_key", "key_id", "issuer_id", "team_id"}
        missing = required - set(body.secret_data.keys())
        if missing:
            raise HTTPException(status_code=400, detail=f"ASC 配置缺少字段: {', '.join(missing)}")
    elif body.kind == "p12":
        required = {"p12_base64", "p12_password", "mobileprovision_base64"}
        missing = required - set(body.secret_data.keys())
        if missing:
            raise HTTPException(status_code=400, detail=f"P12 配置缺少字段: {', '.join(missing)}")

    try:
        profile = await ios_store.create_signing_profile(
            str(user.id), body.name.strip(), body.kind, body.secret_data
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return profile


@router.get("/signing-profiles")
async def list_signing_profiles(user: User = Depends(get_current_user)) -> dict:
    """列出当前用户的所有签名配置（不含 secret_data）。"""
    from server import ios_store

    profiles = await ios_store.list_signing_profiles(str(user.id))
    return {"profiles": profiles}


@router.delete("/signing-profiles/{profile_id}")
async def delete_signing_profile(profile_id: int, user: User = Depends(get_current_user)) -> dict:
    """删除签名配置。"""
    from server import ios_store

    deleted = await ios_store.delete_signing_profile(profile_id, str(user.id))
    if not deleted:
        raise HTTPException(status_code=404, detail="签名配置不存在")
    return {"deleted": True}


# ── WDA Job 调度 ──────────────────────────────────────────────────────────────

@router.post("/devices/{resource_id}/wda/prepare")
async def prepare_wda(resource_id: int, body: WdaJobRequest, user: User = Depends(get_current_user)) -> dict:
    """发起 WDA 准备 job：从市场解析 ipa → 下载 → 签名 → 安装 → 启动。

    产物不再单独入库：直接从市场 device-control iOS 发行版解析 GitHub Release
    直链 + sha256，节点经自身出口代理下载。
    """
    import uuid
    from .node_client import get_node_client

    device = await _owned_device(resource_id, user)
    data = device.get("data") or {}
    ios_info = data.get("ios") or {}
    node_id = ios_info.get("node_id")
    udid = ios_info.get("udid")
    device_id = data.get("device_id")

    if not node_id or not udid or not device_id:
        raise HTTPException(status_code=400, detail="设备缺少 iOS 节点绑定信息")

    # Fetch signing profile secret (one-time dispatch)
    signing_profile = None
    if body.signing_profile_id:
        signing_profile = await _resolve_signing_profile(
            body.signing_profile_id, str(user.id)
        )

    # 产物从市场 device-control iOS 发行版解析（GitHub Release 直链 + sha256），
    # 宿主节点经自身出口代理下载——没有单独的产物库。presigned 一样走这条：
    # 节点跳过签名直接安装（市场 iOS 包须为已签名版本，见 IosSigningProfileDialog 提示）。
    artifact = await _resolve_market_wda_asset()

    # Generate job_id
    job_id = f"wda-{resource_id}-{uuid.uuid4().hex[:8]}"

    # bundle id：prepare 显式传入（免费签名须为使用者自己的 App ID），解析完落库，
    # renew / 自动续签不带值时从绑定回退。
    wda_bundle_id = _resolve_wda_bundle_id(body.wda_bundle_id, ios_info)

    # Dispatch job to node
    client = get_node_client()
    try:
        result = await client.ios_start_wda_job(
            node_id,
            job_id,
            udid,
            device_id,
            action="prepare",
            artifact=artifact,
            signing_profile=signing_profile,
            wda_bundle_id=wda_bundle_id,
            xctest_config_name=body.xctest_config_name,
        )
    except client.NodeServerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except client.RPCError as exc:
        if exc.code == "not_found":
            raise HTTPException(status_code=404, detail=exc.message) from exc
        if exc.code == "permission_denied":
            raise HTTPException(status_code=403, detail=exc.message) from exc
        if exc.code == "failed_precondition":
            raise HTTPException(status_code=412, detail=exc.message) from exc
        if exc.code == "deadline_exceeded":
            raise HTTPException(status_code=504, detail=exc.message) from exc
        raise HTTPException(status_code=500, detail=exc.message) from exc

    # 落库签名配置绑定：自动续签据此决定用哪套配置（A1）+ 续期沿用同一 bundle id。
    await _persist_wda_binding(
        resource_id,
        ios_info,
        signing_profile_id=body.signing_profile_id,
        wda_version=artifact.get("version"),
        wda_bundle_id=wda_bundle_id,
    )

    return {
        "job_id": job_id,
        "device_id": device_id,
        "action": "prepare",
        "status": "accepted",
    }


@router.post("/devices/{resource_id}/wda/renew")
async def renew_wda(resource_id: int, body: WdaJobRequest, user: User = Depends(get_current_user)) -> dict:
    """发起 WDA 续期 job：重新下载市场产物 → 用签名配置重签 → 重装 → 验证。

    renew 与 prepare 走同一条产物解析路径（节点不留存上次产物，artifact=None
    会在节点侧 artifact_missing 即停）。签名配置未显式传时回退到 prepare 时
    落库的绑定（自动续签依赖此路径）。
    """
    import uuid
    from .node_client import get_node_client

    device = await _owned_device(resource_id, user)
    data = device.get("data") or {}
    ios_info = data.get("ios") or {}
    node_id = ios_info.get("node_id")
    udid = ios_info.get("udid")
    device_id = data.get("device_id")

    if not node_id or not udid or not device_id:
        raise HTTPException(status_code=400, detail="设备缺少节点绑定信息")

    # 续期时若未显式传 signing_profile_id，回退到 prepare 时落库的绑定（自动续签依赖此路径）。
    signing_profile = await _resolve_signing_profile(
        body.signing_profile_id,
        str(user.id),
        fallback_binding_id=ios_info.get("signing_profile_id"),
    )
    # renew 复用市场同一产物（re-sign with a fresh profile, same artifact）。
    artifact = await _resolve_market_wda_asset()

    job_id = f"wda-{resource_id}-{uuid.uuid4().hex[:8]}"

    # bundle id 从绑定回退：renew 不带值（自动续签也不带），落到 prepare 时存的使用者 id。
    wda_bundle_id = _resolve_wda_bundle_id(body.wda_bundle_id, ios_info)

    client = get_node_client()
    try:
        result = await client.ios_start_wda_job(
            node_id,
            job_id,
            udid,
            device_id,
            action="renew",
            artifact=artifact,
            signing_profile=signing_profile,
            wda_bundle_id=wda_bundle_id,
            xctest_config_name=body.xctest_config_name,
        )
    except client.NodeServerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except client.RPCError as exc:
        if exc.code == "failed_precondition":
            raise HTTPException(status_code=412, detail=exc.message) from exc
        if exc.code == "deadline_exceeded":
            raise HTTPException(status_code=504, detail=exc.message) from exc
        raise HTTPException(status_code=500, detail=exc.message) from exc

    return {
        "job_id": job_id,
        "device_id": device_id,
        "action": "renew",
        "status": "accepted",
    }


@router.post("/devices/{resource_id}/wda/reinstall")
async def reinstall_wda(resource_id: int, body: WdaJobRequest, user: User = Depends(get_current_user)) -> dict:
    """发起 WDA 重装 job：重新下载市场产物 → 用绑定签名配置重签 → 重装 → 验证。

    reinstall 同样需要产物 + 签名（节点不留存上次签名材料，每次 job 由服务端
    下发）。签名配置回退到 prepare 时落库的绑定。
    """
    import uuid
    from .node_client import get_node_client

    device = await _owned_device(resource_id, user)
    data = device.get("data") or {}
    ios_info = data.get("ios") or {}
    node_id = ios_info.get("node_id")
    udid = ios_info.get("udid")
    device_id = data.get("device_id")

    if not node_id or not udid or not device_id:
        raise HTTPException(status_code=400, detail="设备缺少节点绑定信息")

    signing_profile = await _resolve_signing_profile(
        body.signing_profile_id,
        str(user.id),
        fallback_binding_id=ios_info.get("signing_profile_id"),
    )
    artifact = await _resolve_market_wda_asset()

    job_id = f"wda-{resource_id}-{uuid.uuid4().hex[:8]}"

    wda_bundle_id = _resolve_wda_bundle_id(body.wda_bundle_id, ios_info)

    client = get_node_client()
    try:
        result = await client.ios_start_wda_job(
            node_id,
            job_id,
            udid,
            device_id,
            action="reinstall",
            artifact=artifact,
            signing_profile=signing_profile,
            wda_bundle_id=wda_bundle_id,
            xctest_config_name=body.xctest_config_name,
        )
    except client.NodeServerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except client.RPCError as exc:
        if exc.code == "failed_precondition":
            raise HTTPException(status_code=412, detail=exc.message) from exc
        if exc.code == "deadline_exceeded":
            raise HTTPException(status_code=504, detail=exc.message) from exc
        raise HTTPException(status_code=500, detail=exc.message) from exc

    return {
        "job_id": job_id,
        "device_id": device_id,
        "action": "reinstall",
        "status": "accepted",
    }


@router.get("/devices/{resource_id}/wda/jobs/{job_id}")
async def get_wda_job_status(resource_id: int, job_id: str, user: User = Depends(get_current_user)) -> dict:
    """查询 WDA job 状态（轮询端点）。"""
    from .node_client import get_node_client

    device = await _owned_device(resource_id, user)
    data = device.get("data") or {}
    ios_info = data.get("ios") or {}
    node_id = ios_info.get("node_id")

    if not node_id:
        raise HTTPException(status_code=400, detail="设备缺少节点绑定信息")

    client = get_node_client()
    try:
        snapshot = await client.get_ios_wda_job_status(node_id, job_id)
        return snapshot
    except client.NodeServerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except client.RPCError as exc:
        if exc.code == "not_found":
            raise HTTPException(status_code=404, detail=exc.message) from exc
        if exc.code == "failed_precondition":
            raise HTTPException(status_code=412, detail=exc.message) from exc
        raise HTTPException(status_code=500, detail=exc.message) from exc


@router.post("/devices/{resource_id}/wda/jobs/{job_id}/cancel")
async def cancel_wda_job(resource_id: int, job_id: str, user: User = Depends(get_current_user)) -> dict:
    """取消运行中的 WDA job。"""
    from .node_client import get_node_client

    device = await _owned_device(resource_id, user)
    data = device.get("data") or {}
    ios_info = data.get("ios") or {}
    node_id = ios_info.get("node_id")

    if not node_id:
        raise HTTPException(status_code=400, detail="设备缺少节点绑定信息")

    client = get_node_client()
    try:
        result = await client.ios_cancel_wda_job(node_id, job_id)
        return result
    except client.NodeServerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except client.RPCError as exc:
        if exc.code == "failed_precondition":
            raise HTTPException(status_code=412, detail=exc.message) from exc
        raise HTTPException(status_code=500, detail=exc.message) from exc

