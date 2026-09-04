"""项目页「构建」tab 路由（Stage 4 最小落地）：WDA recipe 端到端。

设计保持通用形状（recipe_kind + 服务端渲染 steps + 一次性上传 token），本轮
只实现 WDA 一个 recipe。构建只编译/打包、绝不签名——签名一律走 go-ios ASC
路径（任意 OS 可签），由勾选「构建后签名」串到现有 prepare_wda 流程。

产物落**现有** ``ios_wda_artifacts`` 表（用户明确要求：不新建产物库），所以构建
上传完立刻能测签名/安装。

安全：上传端点 public+token（与 system-env 上传同款），token 绑 build_id、
TTL 10min、HMAC 签名；构建节点是受信主机（已能跑 host_exec），token 经 TLS
NodeConnect 一次性下发到节点，明文不进日志。
"""
from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from .deps import get_current_user
from .models import User
from .system_env_upload import base_url, issue_upload_token, verify_upload_token

# 项目维度：构建发起 + 状态轮询 + 取消
router = APIRouter(prefix="/api/v1/users/projects", tags=["project-build"])
# 公开上传端点：节点构建完把产物 POST 回来（token 鉴权，无 user session）
upload_router = APIRouter(prefix="/api/v1/public/nodes/build-artifacts", tags=["project-build"])


# ── WDA recipe（服务端预渲染，节点不感知 WDA 语义） ──────────────────────────
#
# Appium WebDriverAgent 固定源 + 固定 tag。tag 是「latest-tested」占位常量——
# 首次真机构建若 xcodebuild 产物路径/scheme 名有出入，改这里的 STEPS / GLOB
# 即可，不动架构。签名一律走 go-ios ASC 路径，所以这里 CODE_SIGN_* 全关。
#
# build-for-testing 出 .xctestrun + .app；打 .ipa 只是 Payload 目录 zip。
# glob 写宽一点兜底不同 Xcode 版本的 Debug/Release 子目录。
WDA_RECIPE = {
    "source_url": "https://github.com/appium/WebDriverAgent.git",
    "source_ref": "v2.5.5",  # latest-tested；首次真机构建后按实际可用 tag 固化
    "artifact_name": "wda-unsigned",
    "artifact_version": "2.5.5",
    "steps": [
        # 只编译不签名：CODE_SIGN_* 全关，签名一律走 go-ios ASC 路径（任意 OS 可签）。
        "xcodebuild build-for-testing "
        "-project WebDriverAgent.xcodeproj "
        "-scheme WebDriverAgentRunner "
        "-destination 'generic/platform=iOS Simulator' "
        "CODE_SIGN_IDENTITY='' CODE_SIGNING_REQUIRED=NO CODE_SIGNING_ALLOWED=NO",
        "mkdir -p Payload && cp -r build/Build/Products/*/*-iphonesimulator/WebDriverAgentRunner-Runner.app Payload/",
        "zip -qry unsigned.ipa Payload",
    ],
    # zip 在 srcDir 产出 unsigned.ipa；写宽一点兜底产物路径差异。
    "artifact_glob": "unsigned.ipa",
    "timeout_seconds": 1800,  # 30 min：xcodebuild 首次编译较慢
}

# recipe_kind -> recipe。本轮只 WDA；后续 recipe 只加一条。
_RECIPES: dict[str, dict[str, Any]] = {
    "xcode_wda": WDA_RECIPE,
}


class StartBuildReq(BaseModel):
    recipe_kind: str
    node_id: str
    sign_after: dict[str, Any] | None = None  # {device_resource_id, signing_profile_id}


# 模块级 build_id -> 签名联动配置 + owner。与 registry snapshot 同生命周期
# （都在内存，node_server 重启都丢）；GET 观察到构建完成时据此串 prepare。
_BUILD_SIGN_AFTER: dict[str, dict[str, Any]] = {}


async def _project_or_404(project_id: str, user: User) -> dict:
    from .project_service import project_service

    project = await project_service.get_project(str(user.id), project_id, role=user.role)
    if project is None:
        raise HTTPException(status_code=404, detail="项目不存在或无权访问")
    return project


@router.post("/{project_id}/builds")
async def start_project_build(
    project_id: str, body: StartBuildReq, user: User = Depends(get_current_user)
) -> dict:
    """发起一次项目构建。勾选 sign_after 时，构建成功后自动串 prepare_wda。"""
    await _project_or_404(project_id, user)
    from .nodes_service import user_can_use_node

    node_id = (body.node_id or "").strip()
    if not node_id:
        raise HTTPException(status_code=400, detail="node_id 必填")
    if not await user_can_use_node(user.id, node_id):
        raise HTTPException(status_code=403, detail="您无权使用此节点")

    recipe = _RECIPES.get((body.recipe_kind or "").strip())
    if recipe is None:
        raise HTTPException(status_code=400, detail=f"未知 recipe: {body.recipe_kind}")

    # 校验节点具备 xcodebuild 能力（按 capability 标签，非 macOS 自然缺席）
    from .nodes_service import list_my_nodes

    my_nodes = (await list_my_nodes(user.id)).get("nodes") or []
    node = next((n for n in my_nodes if n.get("node_id") == node_id), None)
    if node is None:
        raise HTTPException(status_code=404, detail="节点不存在或无权使用")
    caps = node.get("capabilities") or {}
    if not caps.get("xcodebuild_version"):
        raise HTTPException(
            status_code=412,
            detail="该节点不具备 Xcode 构建能力（需 macOS + Xcode）",
        )

    # 一次性上传 token：绑 build_id / module=wda_build / TTL 10min
    build_id = f"build-{uuid.uuid4().hex[:12]}"
    token = issue_upload_token(build_id, "wda_build", ttl_seconds=600)
    upload_url = f"{base_url()}/api/v1/public/nodes/build-artifacts/upload"

    # 记录签名联动配置（owner 也存这里，公开上传端点据此落产物归属）
    sign_after = body.sign_after
    _BUILD_SIGN_AFTER[build_id] = {
        "owner_user_id": str(user.id),
        "node_id": node_id,
        "project_id": project_id,
        "sign_after": sign_after,
        "artifact_name": recipe["artifact_name"],
        "artifact_version": recipe["artifact_version"],
        "wda_job_id": None,  # 构建完成后填
        "sign_dispatched": False,
    }

    from .node_client import get_node_client

    client = get_node_client()
    try:
        result = await client.start_node_build(
            node_id,
            build_id,
            recipe_kind=body.recipe_kind,
            source_url=recipe["source_url"],
            source_ref=recipe["source_ref"],
            steps=recipe["steps"],
            artifact_glob=recipe["artifact_glob"],
            upload_url=upload_url,
            upload_token=token,
            timeout_seconds=int(recipe["timeout_seconds"]),
            artifact_name=recipe["artifact_name"],
            artifact_version=recipe["artifact_version"],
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
        "build_id": build_id,
        "node_id": node_id,
        "recipe_kind": body.recipe_kind,
        "sign_after_requested": sign_after is not None,
        "status": "accepted",
    }


@router.get("/builds/{build_id}")
async def get_project_build(build_id: str, user: User = Depends(get_current_user)) -> dict:
    """轮询构建进度。构建成功且勾选了签名时，自动串 prepare_wda 并返回 wda_job_id。"""
    cfg = _BUILD_SIGN_AFTER.get(build_id)
    if cfg is None or cfg.get("owner_user_id") != str(user.id):
        raise HTTPException(status_code=404, detail="构建不存在或无权访问")

    from .node_client import get_node_client

    client = get_node_client()
    node_id = cfg["node_id"]
    try:
        snapshot = await client.get_node_build_status(node_id, build_id)
    except client.NodeServerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except client.RPCError as exc:
        if exc.code == "not_found":
            raise HTTPException(status_code=404, detail=exc.message) from exc
        if exc.code == "failed_precondition":
            raise HTTPException(status_code=412, detail=exc.message) from exc
        raise HTTPException(status_code=500, detail=exc.message) from exc

    # 构建成功 + 勾了签名 + 尚未串 prepare → 自动串（lazy dispatch on poll）
    sign_after = cfg.get("sign_after")
    if (
        snapshot.get("status") == "completed"
        and snapshot.get("artifact_sha256")
        and sign_after
        and not cfg.get("sign_dispatched")
    ):
        cfg["sign_dispatched"] = True
        try:
            wda_job_id = await _chain_prepare_wda(build_id, cfg, sign_after, user)
            cfg["wda_job_id"] = wda_job_id
            snapshot["wda_job_id"] = wda_job_id
        except HTTPException as exc:
            # 签名串接失败不抹掉构建成功——让前端看到构建已成功但签名失败
            snapshot["sign_after_error"] = exc.detail
            cfg["sign_dispatched"] = False  # 允许下次轮询重试
    elif cfg.get("wda_job_id"):
        snapshot["wda_job_id"] = cfg["wda_job_id"]

    return snapshot


@router.post("/builds/{build_id}/cancel")
async def cancel_project_build(build_id: str, user: User = Depends(get_current_user)) -> dict:
    """取消运行中的构建。"""
    cfg = _BUILD_SIGN_AFTER.get(build_id)
    if cfg is None or cfg.get("owner_user_id") != str(user.id):
        raise HTTPException(status_code=404, detail="构建不存在或无权访问")

    from .node_client import get_node_client

    client = get_node_client()
    try:
        result = await client.cancel_node_build(cfg["node_id"], build_id)
    except client.NodeServerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except client.RPCError as exc:
        if exc.code == "failed_precondition":
            raise HTTPException(status_code=412, detail=exc.message) from exc
        raise HTTPException(status_code=500, detail=exc.message) from exc
    return result


async def _chain_prepare_wda(
    build_id: str, cfg: dict, sign_after: dict, user: User
) -> str:
    """构建成功后串到现有 prepare_wda 流程：产物已由上传端点入库，直接派发。

    复用 routes_ios.prepare_wda（它做签名配置拉取 + artifact 下载 URL 构造 +
    dispatch + _persist_wda_binding），传 artifact_id=新产物、signing_profile_id
    来自勾选表单。
    """
    from server import ios_store
    from .routes_ios import WdaJobRequest, prepare_wda

    # 产物由公开上传端点入库（sha256 去重）；按 sha256 取回 artifact_id
    sha = cfg.get("artifact_sha256") or ""
    artifact = None
    if sha:
        artifact = await ios_store.get_wda_artifact_by_sha256(sha)
    if artifact is None:
        raise HTTPException(status_code=500, detail="构建产物未入库，无法签名")

    resource_id = int(sign_after.get("device_resource_id") or 0)
    signing_profile_id = int(sign_after.get("signing_profile_id") or 0)
    if not resource_id or not signing_profile_id:
        raise HTTPException(status_code=400, detail="签名联动缺少设备或签名配置")

    body = WdaJobRequest(
        device_id="",  # prepare_wda 从 resource 读 device_id
        action="prepare",
        signing_profile_id=signing_profile_id,
        artifact_id=artifact["id"],
    )
    result = await prepare_wda(resource_id, body, user=user)
    return str(result.get("job_id") or "")


# ── 公开上传端点（节点 POST 产物回来） ─────────────────────────────────────


@upload_router.post("/upload")
async def upload_build_artifact(request: Request):
    """接收节点构建的 .ipa，校验 token 后入库 ios_wda_artifacts。

    token 绑 build_id、module=wda_build、TTL 10min、HMAC 签名。鉴权无 user
    session——节点只有 token。产物归属从 _BUILD_SIGN_AFTER[build_id] 取 owner；
    若拿不到（无 sign_after 或 node_server 重启丢内存），owner=NULL（全局共享），
    与 list_wda_artifacts 的可见性一致。
    """
    from urllib.parse import parse_qs

    authorization = request.headers.get("authorization") or ""
    bearer = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
    query = parse_qs(request.url.query)
    token = bearer or (query.get("token", [""])[0] or "").strip()
    try:
        payload = verify_upload_token(token)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    if payload.get("module") != "wda_build":
        raise HTTPException(status_code=400, detail="上传凭据类型不匹配")
    build_id = payload.get("market_id") or ""

    data = await request.body()
    if not data:
        raise HTTPException(status_code=400, detail="上传内容为空")
    # 512MB 上限（对齐 wdajob Fetch 下载上限，WDA .ipa 远小于此）
    if len(data) > 512 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="产物超过大小上限（512 MiB）")
    # .ipa = zip（PK 头）；非 zip 拒收
    if data[:2] != b"PK":
        raise HTTPException(status_code=400, detail="产物必须是 .ipa（zip）")

    import hashlib
    import os

    from server import ios_store

    sha256 = hashlib.sha256(data).hexdigest()
    # 去重：同 sha256 已存在直接返回（与 routes_ios upload_wda_artifact 一致）
    existing = await ios_store.get_wda_artifact_by_sha256(sha256)
    if existing:
        return existing

    storage_dir = os.environ.get("IOS_ARTIFACT_STORAGE_DIR", "/tmp/ios-artifacts")
    os.makedirs(storage_dir, exist_ok=True)
    storage_path = os.path.join(storage_dir, f"{sha256}.ipa")
    with open(storage_path, "wb") as f:
        f.write(data)

    cfg = _BUILD_SIGN_AFTER.get(build_id) or {}
    owner_user_id = cfg.get("owner_user_id") or ""
    name = cfg.get("artifact_name") or f"build-{build_id[:8]}"
    version = cfg.get("artifact_version") or ""

    artifact = await ios_store.create_wda_artifact(
        owner_user_id, name, version, sha256, len(data), storage_path
    )
    # 记 sha256 回 cfg，供 GET 串 prepare 时取 artifact_id
    if cfg:
        cfg["artifact_sha256"] = sha256
    return artifact
