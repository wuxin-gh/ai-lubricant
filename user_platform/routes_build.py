"""项目页「构建」tab 路由（Stage 4 最小落地）：WDA recipe 端到端。

设计保持通用形状（recipe_kind + 服务端渲染 steps + 一次性上传 token），本轮
只实现 WDA 一个 recipe。构建只编译/打包、绝不签名——签名一律走 go-ios ASC
路径（任意 OS 可签），在设备「准备 WDA」时按签名配置重签安装。

产物**不入库**：构建出的 .ipa 只暂存服务端供运营方下载，再由运营方手动拖进
市场管理页 device-control-versions 上传弹框发布（iOS 资产 = WDA runner ipa）。
使用者的 prepare_wda 从市场 catalog 解析产物，节点经出口代理下载——没有单独
的 WDA 产物库。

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
# Appium WebDriverAgent 固定源 + 固定 tag。v9.15.3 已验证存在（2026-09-08
# git ls-remote）且含 WebDriverAgent.xcodeproj + 共享 scheme
# WebDriverAgentRunner.xcscheme；产物为 WebDriverAgentRunner-Runner.app。
# Mac 的 Xcode 过老带不动新 tag 时，换老 tag 只改 source_ref/artifact_version。
#
# build-for-testing 出 .xctestrun + .app；打 .ipa 只是 Payload 目录 zip。
# 真机构建三要素：
#   - destination generic/platform=iOS（模拟器构建产 *-iphonesimulator，真机装不上）；
#   - -derivedDataPath build 把产物收敛进工作区（默认 DerivedData 步骤 2 拷不到）；
#   - 设备产物在 <Config>-iphoneos/ 下。
# 有出入时改这里的 STEPS / GLOB 即可，不动架构。签名一律走 go-ios ASC 路径，
# 所以这里 CODE_SIGN_* 全关。
WDA_RECIPE = {
    "source_url": "https://github.com/appium/WebDriverAgent.git",
    "source_ref": "v9.15.3",
    "artifact_name": "wda-unsigned",
    "artifact_version": "9.15.3",
    "steps": [
        # 只编译不签名：CODE_SIGN_* 全关，签名一律走 go-ios ASC 路径（任意 OS 可签）。
        "xcodebuild build-for-testing "
        "-project WebDriverAgent.xcodeproj "
        "-scheme WebDriverAgentRunner "
        "-destination 'generic/platform=iOS' "
        "-derivedDataPath build "
        "CODE_SIGN_IDENTITY='' CODE_SIGNING_REQUIRED=NO CODE_SIGNING_ALLOWED=NO",
        # 设备构建产物在 <Config>-iphoneos/（模拟器构建才是 iphonesimulator）。
        "mkdir -p Payload && cp -R build/Build/Products/*-iphoneos/WebDriverAgentRunner-Runner.app Payload/",
        "zip -qry unsigned.ipa Payload",
    ],
    # zip 在 srcDir 产出 unsigned.ipa。
    "artifact_glob": "unsigned.ipa",
    "timeout_seconds": 1800,  # 30 min：xcodebuild 首次编译较慢
}

# recipe_kind -> recipe。WDA（git clone）+ 设备代理验证 app（archive 下载）。
#
# 设备代理验证 app（ios-device-proxy/）的源码随主仓走，不单独建仓：recipe 用
# archive 源直接从 GitHub codeload 拉主仓 tarball，source_subdir 指到子目录。
# 签名仍走 go-ios/ASC 路径（与本 recipe 无关），这里只编译打包出 unsigned.ipa。
# source_url 可被请求体覆盖（start_project_build 的 source_url/source_subdir），
# 所以换分支/换仓/换镜像不必改代码。
DEVICE_PROXY_RECIPE = {
    "source_kind": "archive",
    # 默认指 GitHub codeload（公开仓镜像）。内网部署改 recipe 的 source_url，或在
    # 请求体用 source_url 覆盖——内网源（如 gitea 地址）务必同时开 source_no_proxy，
    # 否则 url_prefix 型出口代理会把内网地址拼成畸形 URL（ghfast.top/http://10.31...）。
    "source_url": "https://codeload.github.com/wuxin-gh/ai-lubricant/tar.gz/refs/heads/main",
    "source_ref": "",
    "source_subdir": "ios-device-proxy",
    # 内网源不走节点出口代理；GitHub 源被镜像代理改写是正路，故默认关。
    "source_no_proxy": False,
    "artifact_name": "device-proxy-unsigned",
    "artifact_version": "0.1.0",
    "steps": [
        # 只编译不签名：与 WDA recipe 同口径，CODE_SIGN_* 全关。
        "xcodebuild -project DeviceProxy.xcodeproj -scheme DeviceProxy "
        "-destination 'generic/platform=iOS' "
        "-derivedDataPath build "
        "CODE_SIGN_IDENTITY='' CODE_SIGNING_REQUIRED=NO CODE_SIGNING_ALLOWED=NO",
        "mkdir -p Payload && cp -R build/Build/Products/*-iphoneos/DeviceProxy.app Payload/",
        "zip -qry unsigned.ipa Payload",
    ],
    "artifact_glob": "unsigned.ipa",
    "timeout_seconds": 1800,
}

# 模拟器版 WDA：同一份源码、同一 scheme，destination 换成模拟器（免签名免 ASC，
# 产物 .app 直接 simctl install——模拟器不校验签名）。产物是 zip 包着的
# WebDriverAgentRunner-Runner.app（<Config>-iphonesimulator/ 下），与真机 ipa
# 是两个产物线，互不影响。
WDA_SIMULATOR_RECIPE = {
    "source_url": "https://github.com/appium/WebDriverAgent.git",
    "source_ref": "v9.15.3",
    "artifact_name": "wda-simulator",
    "artifact_version": "9.15.3",
    "steps": [
        "xcodebuild build-for-testing "
        "-project WebDriverAgent.xcodeproj "
        "-scheme WebDriverAgentRunner "
        "-destination 'generic/platform=iOS Simulator' "
        "-derivedDataPath build "
        "CODE_SIGN_IDENTITY='' CODE_SIGNING_REQUIRED=NO CODE_SIGNING_ALLOWED=NO",
        "mkdir -p simapp && cp -R build/Build/Products/*-iphonesimulator/WebDriverAgentRunner-Runner.app simapp/ && "
        "cd simapp && zip -qry ../wda-simulator.app.zip WebDriverAgentRunner-Runner.app && cd ..",
    ],
    "artifact_glob": "wda-simulator.app.zip",
    "timeout_seconds": 1800,
}

_RECIPES: dict[str, dict[str, Any]] = {
    "xcode_wda": WDA_RECIPE,
    "wda_simulator": WDA_SIMULATOR_RECIPE,
    "device_proxy": DEVICE_PROXY_RECIPE,
}


class StartBuildReq(BaseModel):
    recipe_kind: str
    node_id: str
    # 可选覆盖（archive recipe 换源）：不填走 recipe 默认。source_kind 支持
    # "git"/"archive"；source_subdir 仅 archive 有意义（归档内子目录）。
    # source_no_proxy=True = 内网源不走节点出口代理（镜像代理会改写坏内网地址）。
    source_url: str | None = None
    source_ref: str | None = None
    source_subdir: str | None = None
    source_no_proxy: bool | None = None


# 模块级 build_id -> owner + 产物元数据（上传端点回填 sha/路径）。与 registry
# snapshot 同生命周期（都在内存，服务重启都丢；ipa 文件仍在磁盘，重建需重跑构建）。
_BUILD_META: dict[str, dict[str, Any]] = {}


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
    """发起一次项目构建。产物不入库，构建成功后在构建 tab 下载 ipa 手动发布市场。"""
    await _project_or_404(project_id, user)
    from .nodes_service import nodes_service

    node_id = (body.node_id or "").strip()
    if not node_id:
        raise HTTPException(status_code=400, detail="node_id 必填")
    if not await nodes_service.user_can_use_node(user.id, node_id):
        raise HTTPException(status_code=403, detail="您无权使用此节点")

    recipe = _RECIPES.get((body.recipe_kind or "").strip())
    if recipe is None:
        raise HTTPException(status_code=400, detail=f"未知 recipe: {body.recipe_kind}")

    # 校验节点具备 iOS 构建环境（按 capability 标签，非 macOS 自然缺席）：
    # Xcode 本体（xcodebuild_version）+ iOS 平台组件（xcode_ios_sdk）。两者是
    # 独立组件——Xcode 15+ 装好后 iOS 平台可缺失（构建 destination 解析直接
    # 失败，修复命令 xcodebuild -downloadPlatform iOS），所以分开报缺哪个。
    my_nodes = (await nodes_service.list_my_nodes(user.id)).get("nodes") or []
    node = next((n for n in my_nodes if n.get("node_id") == node_id), None)
    if node is None:
        raise HTTPException(status_code=404, detail="节点不存在或无权使用")
    caps = node.get("capabilities") or {}
    missing: list[str] = []
    if not caps.get("xcodebuild_version"):
        missing.append("Xcode（macOS 安装 Xcode 后重新注册节点）")
    if not caps.get("xcode_ios_sdk"):
        missing.append(
            "iOS 平台组件（在该 Mac 节点执行 xcodebuild -downloadPlatform iOS 安装，"
            "完成后在节点详情「刷新标签」）"
        )
    if missing:
        raise HTTPException(
            status_code=412,
            detail="该节点缺少 iOS 构建环境：" + "；".join(missing),
        )

    # 一次性上传 token：绑 build_id / module=wda_build / TTL 10min
    build_id = f"build-{uuid.uuid4().hex[:12]}"
    token = issue_upload_token(build_id, "wda_build", ttl_seconds=600)
    upload_url = f"{base_url()}/api/v1/public/nodes/build-artifacts/upload"

    # 记录 owner + 产物元数据（公开上传端点据此回填 sha/路径、下载端点据此鉴权）
    _BUILD_META[build_id] = {
        "owner_user_id": str(user.id),
        "node_id": node_id,
        "project_id": project_id,
        "recipe_kind": body.recipe_kind,
        "artifact_name": recipe["artifact_name"],
        "artifact_version": recipe["artifact_version"],
        "artifact_sha256": None,  # 构建完成后由上传端点回填
        "storage_path": None,
    }

    # 可选覆盖：请求体给了就优先（archive recipe 换源/换镜像用）。空串=不覆盖。
    source_url = (body.source_url or "").strip() or recipe["source_url"]
    source_ref = (body.source_ref or "").strip() or recipe.get("source_ref", "")
    source_subdir = (body.source_subdir or "").strip() or recipe.get("source_subdir", "")
    source_kind = recipe.get("source_kind", "git")
    # source_no_proxy：请求体显式给了就用它（None=没传，走 recipe 默认）。
    source_no_proxy = (
        recipe.get("source_no_proxy", False) if body.source_no_proxy is None else body.source_no_proxy
    )

    from .node_client import get_node_client, NodeServerUnavailable, RPCError

    client = get_node_client()
    try:
        result = await client.start_node_build(
            node_id,
            build_id,
            recipe_kind=body.recipe_kind,
            source_url=source_url,
            source_ref=source_ref,
            steps=recipe["steps"],
            artifact_glob=recipe["artifact_glob"],
            upload_url=upload_url,
            upload_token=token,
            timeout_seconds=int(recipe["timeout_seconds"]),
            artifact_name=recipe["artifact_name"],
            artifact_version=recipe["artifact_version"],
            source_kind=source_kind,
            source_subdir=source_subdir,
            source_no_proxy=source_no_proxy,
        )
    except NodeServerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RPCError as exc:
        if exc.code == "failed_precondition":
            raise HTTPException(status_code=412, detail=exc.message) from exc
        if exc.code == "deadline_exceeded":
            raise HTTPException(status_code=504, detail=exc.message) from exc
        raise HTTPException(status_code=500, detail=exc.message) from exc

    return {
        "build_id": build_id,
        "node_id": node_id,
        "recipe_kind": body.recipe_kind,
        "status": "accepted",
    }


@router.get("/builds/{build_id}")
async def get_project_build(build_id: str, user: User = Depends(get_current_user)) -> dict:
    """轮询构建进度。"""
    cfg = _BUILD_META.get(build_id)
    if cfg is None or cfg.get("owner_user_id") != str(user.id):
        raise HTTPException(status_code=404, detail="构建不存在或无权访问")

    from .node_client import get_node_client, NodeServerUnavailable, RPCError

    client = get_node_client()
    node_id = cfg["node_id"]
    try:
        snapshot = await client.get_node_build_status(node_id, build_id)
    except NodeServerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RPCError as exc:
        if exc.code == "not_found":
            raise HTTPException(status_code=404, detail=exc.message) from exc
        if exc.code == "failed_precondition":
            raise HTTPException(status_code=412, detail=exc.message) from exc
        raise HTTPException(status_code=500, detail=exc.message) from exc

    return snapshot


@router.post("/builds/{build_id}/cancel")
async def cancel_project_build(build_id: str, user: User = Depends(get_current_user)) -> dict:
    """取消运行中的构建。"""
    cfg = _BUILD_META.get(build_id)
    if cfg is None or cfg.get("owner_user_id") != str(user.id):
        raise HTTPException(status_code=404, detail="构建不存在或无权访问")

    from .node_client import get_node_client, NodeServerUnavailable, RPCError

    client = get_node_client()
    try:
        result = await client.cancel_node_build(cfg["node_id"], build_id)
    except NodeServerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RPCError as exc:
        if exc.code == "failed_precondition":
            raise HTTPException(status_code=412, detail=exc.message) from exc
        raise HTTPException(status_code=500, detail=exc.message) from exc
    return result


# ── 公开上传端点（节点 POST 产物回来） ─────────────────────────────────────


@upload_router.post("/upload")
async def upload_build_artifact(request: Request):
    """接收节点构建的 .ipa，校验 token 后暂存服务端（不入产物库）。

    token 绑 build_id、module=wda_build、TTL 10min、HMAC 签名。鉴权无 user
    session——节点只有 token。sha/存储路径回填 _BUILD_META[build_id]，运营方
    从 GET /builds/{build_id}/artifact 下载后手动上传市场发布。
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

    sha256 = hashlib.sha256(data).hexdigest()
    storage_dir = os.environ.get("IOS_ARTIFACT_STORAGE_DIR", "/tmp/ios-artifacts")
    os.makedirs(storage_dir, exist_ok=True)
    storage_path = os.path.join(storage_dir, f"{sha256}.ipa")
    with open(storage_path, "wb") as f:
        f.write(data)

    cfg = _BUILD_META.get(build_id)
    if cfg is not None:
        cfg["artifact_sha256"] = sha256
        cfg["storage_path"] = storage_path
    name = (cfg or {}).get("artifact_name") or f"build-{build_id[:8]}"
    version = (cfg or {}).get("artifact_version") or ""
    return {
        "build_id": build_id,
        "name": name,
        "version": version,
        "sha256": sha256,
        "size_bytes": len(data),
    }


@router.get("/builds/{build_id}/artifact")
async def download_project_build_artifact(build_id: str, user: User = Depends(get_current_user)):
    """下载构建产物 .ipa（运营方据此拖进市场 device-control-versions 上传弹框）。"""
    import os

    from fastapi.responses import FileResponse

    cfg = _BUILD_META.get(build_id)
    if cfg is None or cfg.get("owner_user_id") != str(user.id):
        raise HTTPException(status_code=404, detail="构建不存在或无权访问")
    storage_path = cfg.get("storage_path") or ""
    if not storage_path or not os.path.exists(storage_path):
        raise HTTPException(status_code=404, detail="产物文件不存在（构建可能尚未完成）")

    version = cfg.get("artifact_version") or ""
    # 市场契约名：device-control-<version>-ios.ipa（运营方下载后可直接拖入上传弹框）。
    # 设备代理验证 app 走同一下载端点，用独立前缀避免与 WDA runner 混淆。
    if cfg.get("recipe_kind") == "device_proxy":
        filename = f"device-proxy-{version or '0.1.0'}-ios.ipa"
    elif version:
        filename = f"device-control-{version}-ios.ipa"
    else:
        filename = "wda-unsigned.ipa"
    return FileResponse(storage_path, media_type="application/octet-stream", filename=filename)
