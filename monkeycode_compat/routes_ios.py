"""iOS WDA job 路由（Stage 3）：签名配置/产物管理 + WDA job 调度。

用户上传签名配置（asc p8 / p12+mobileprovision）和 WDA artifact，服务端托管；
job 路由发起 prepare/renew/reinstall，轮询 job 进度，取消 job。
"""
from __future__ import annotations

import base64
import hashlib
import os
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from pydantic import BaseModel

from .deps import get_current_user
from .models import User

router = APIRouter(prefix="/api/v1/users/ios", tags=["ios-management"])


class CreateSigningProfileReq(BaseModel):
    name: str
    kind: str  # "asc" or "p12"
    # For asc: p8_key, key_id, issuer_id, team_id
    # For p12: p12_base64, p12_password, mobileprovision_base64
    secret_data: dict[str, Any]


class CreateWdaArtifactReq(BaseModel):
    name: str
    version: str = ""


class WdaJobRequest(BaseModel):
    device_id: str
    action: str  # "prepare", "renew", "reinstall"
    signing_profile_id: int | None = None
    artifact_id: int | None = None
    wda_bundle_id: str = "com.facebook.WebDriverAgentRunner.xctrunner"
    xctest_config_name: str = ""


async def _persist_wda_binding(resource_id: int, ios_info: dict, *, signing_profile_id: int | None, artifact_id: int | None) -> None:
    """把本次 prepare 用的签名配置/产物 id 落进 device.data.ios。

    自动续签（ios_auto_renew）靠这两个字段知道「用哪套签名配置给哪台设备的
    WDA 续期」；不落库就只能每次要用户手选。artifact_id 只是记录便于排查，
    renew 本身复用设备上已装的产物（artifact=None）。
    best-effort：落库失败不阻塞 job（job 已派发，回滚无意义），只记日志。
    """
    import builtin_tool_store as store

    payload = dict(ios_info or {})
    if signing_profile_id is not None:
        payload["signing_profile_id"] = int(signing_profile_id)
    if artifact_id is not None:
        payload["artifact_id"] = int(artifact_id)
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
    """上传签名配置（asc p8 或 p12+mobileprovision）。"""
    from server import ios_store

    if not body.name.strip():
        raise HTTPException(status_code=400, detail="签名配置名称必填")
    if body.kind not in ("asc", "p12"):
        raise HTTPException(status_code=400, detail="kind 必须是 asc 或 p12")

    # Validate required fields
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


# ── WDA 产物管理 ──────────────────────────────────────────────────────────────

@router.post("/wda-artifacts")
async def upload_wda_artifact(
    file: UploadFile = File(...),
    name: str = "",
    version: str = "",
    user: User = Depends(get_current_user),
) -> dict:
    """上传 WDA artifact（.ipa 文件），计算 sha256，存储并去重。"""
    from server import ios_store

    if not file.filename or not file.filename.endswith(".ipa"):
        raise HTTPException(status_code=400, detail="仅支持 .ipa 文件")

    # Read and hash the file
    content = await file.read()
    sha256 = hashlib.sha256(content).hexdigest()

    # Check if artifact with this sha256 already exists
    existing = await ios_store.get_wda_artifact_by_sha256(sha256)
    if existing:
        return existing

    # Store the file
    storage_dir = os.environ.get("IOS_ARTIFACT_STORAGE_DIR", "/tmp/ios-artifacts")
    os.makedirs(storage_dir, exist_ok=True)
    storage_path = os.path.join(storage_dir, f"{sha256}.ipa")
    with open(storage_path, "wb") as f:
        f.write(content)

    artifact_name = name.strip() or file.filename
    artifact = await ios_store.create_wda_artifact(
        str(user.id), artifact_name, version, sha256, len(content), storage_path
    )
    return artifact


@router.get("/wda-artifacts")
async def list_wda_artifacts(user: User = Depends(get_current_user)) -> dict:
    """列出当前用户可见的所有 WDA artifacts（包括全局共享的）。"""
    from server import ios_store

    artifacts = await ios_store.list_wda_artifacts(str(user.id))
    return {"artifacts": artifacts}


@router.delete("/wda-artifacts/{artifact_id}")
async def delete_wda_artifact(artifact_id: int, user: User = Depends(get_current_user)) -> dict:
    """删除 WDA artifact（仅自己上传的）。"""
    from server import ios_store

    deleted = await ios_store.delete_wda_artifact(artifact_id, str(user.id))
    if not deleted:
        raise HTTPException(status_code=404, detail="产物不存在或无权删除")
    return {"deleted": True}


@router.get("/wda-artifacts/{artifact_id}/download")
async def download_wda_artifact(artifact_id: int, user: User = Depends(get_current_user)):
    """下载 WDA artifact .ipa 文件（节点调用）。"""
    from fastapi.responses import FileResponse
    from server import ios_store

    artifact = await ios_store.get_wda_artifact(artifact_id)
    if not artifact:
        raise HTTPException(status_code=404, detail="产物不存在")

    # Check visibility: user's own or global (owner_user_id NULL)
    owner_id = artifact.get("owner_user_id")
    if owner_id and owner_id != str(user.id):
        raise HTTPException(status_code=403, detail="无权访问此产物")

    storage_path = artifact.get("storage_path")
    if not storage_path or not os.path.exists(storage_path):
        raise HTTPException(status_code=404, detail="产物文件不存在")

    return FileResponse(
        storage_path,
        media_type="application/octet-stream",
        filename=f"{artifact.get('name', 'wda')}.ipa",
    )


# ── WDA Job 调度 ──────────────────────────────────────────────────────────────

@router.post("/devices/{resource_id}/wda/prepare")
async def prepare_wda(resource_id: int, body: WdaJobRequest, user: User = Depends(get_current_user)) -> dict:
    """发起 WDA 准备 job：下载产物 → 签名 → 安装 → 启动。"""
    import uuid
    from .node_client import get_node_client
    from server import ios_store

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
        profile = await ios_store.get_signing_profile_secret(body.signing_profile_id, str(user.id))
        if not profile:
            raise HTTPException(status_code=404, detail="签名配置不存在")
        signing_profile = {
            "kind": profile.get("kind"),
            "secret_data": profile.get("secret_data"),
        }

    # Fetch artifact metadata
    artifact = None
    if body.artifact_id:
        art = await ios_store.get_wda_artifact(body.artifact_id)
        if not art:
            raise HTTPException(status_code=404, detail="WDA 产物不存在")
        # Construct download URL (node will fetch from server)
        from mcp.api import _runtime_public_base
        base = _runtime_public_base()
        download_url = f"{base}/api/v1/users/ios/wda-artifacts/{art['id']}/download"
        artifact = {
            "id": art["id"],
            "sha256": art["sha256"],
            "download_url": download_url,
            "size_bytes": art["size_bytes"],
        }

    # Generate job_id
    job_id = f"wda-{resource_id}-{uuid.uuid4().hex[:8]}"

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
            wda_bundle_id=body.wda_bundle_id,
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

    # 落库签名配置/产物绑定：自动续签据此决定用哪套配置（A1）。
    await _persist_wda_binding(
        resource_id,
        ios_info,
        signing_profile_id=body.signing_profile_id,
        artifact_id=body.artifact_id,
    )

    return {
        "job_id": job_id,
        "device_id": device_id,
        "action": "prepare",
        "status": "accepted",
    }


@router.post("/devices/{resource_id}/wda/renew")
async def renew_wda(resource_id: int, body: WdaJobRequest, user: User = Depends(get_current_user)) -> dict:
    """发起 WDA 续期 job：复用证书 ID 只重建 profile → 重签 → 重装 → 验证。"""
    import uuid
    from .node_client import get_node_client
    from server import ios_store

    device = await _owned_device(resource_id, user)
    data = device.get("data") or {}
    ios_info = data.get("ios") or {}
    node_id = ios_info.get("node_id")
    udid = ios_info.get("udid")
    device_id = data.get("device_id")

    if not node_id or not udid or not device_id:
        raise HTTPException(status_code=400, detail="设备缺少节点绑定信息")

    # 续期时若未显式传 signing_profile_id，回退到 prepare 时落库的绑定（自动续签依赖此路径）。
    effective_profile_id = body.signing_profile_id
    if effective_profile_id is None:
        effective_profile_id = ios_info.get("signing_profile_id")

    # Fetch signing profile if provided
    signing_profile = None
    if effective_profile_id:
        profile = await ios_store.get_signing_profile_secret(int(effective_profile_id), str(user.id))
        if not profile:
            raise HTTPException(status_code=404, detail="签名配置不存在")
        signing_profile = {
            "kind": profile.get("kind"),
            "secret_data": profile.get("secret_data"),
        }

    job_id = f"wda-{resource_id}-{uuid.uuid4().hex[:8]}"

    client = get_node_client()
    try:
        result = await client.ios_start_wda_job(
            node_id,
            job_id,
            udid,
            device_id,
            action="renew",
            artifact=None,  # renew reuses existing artifact
            signing_profile=signing_profile,
            wda_bundle_id=body.wda_bundle_id,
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
    """发起 WDA 重装 job：使用现有签名材料重新安装。"""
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

    job_id = f"wda-{resource_id}-{uuid.uuid4().hex[:8]}"

    client = get_node_client()
    try:
        result = await client.ios_start_wda_job(
            node_id,
            job_id,
            udid,
            device_id,
            action="reinstall",
            artifact=None,
            signing_profile=None,  # reinstall reuses cached credentials
            wda_bundle_id=body.wda_bundle_id,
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

