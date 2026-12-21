"""iOS WDA job 路由（Stage 3）：签名配置管理 + WDA job 调度。

用户上传签名配置（asc p8 / p12+mobileprovision），服务端托管；WDA 产物不再单独
入库——prepare 时从市场 device-control iOS 发行版解析（GitHub Release 直链 +
sha256），宿主节点经自身出口代理下载后重签安装。job 路由发起
prepare/renew/reinstall，轮询 job 进度，取消 job。

第三种签名方式 ``apple_id``（免费 Apple ID 全自动，2026-09 移植 iPASide 引擎到
服务端）：两步登录端点（login → verify-2fa，密码绝不落库）+ 派发前物化——
apple_id 配置现算成 p12 形状 secret_data 走既有派发链，节点零改动。
"""
from __future__ import annotations

import asyncio
import secrets as _secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from loguru import logger

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .deps import get_current_user
from .models import User

router = APIRouter(prefix="/api/v1/users/ios", tags=["ios-management"])

# WDA runner 的官方默认 bundle id。付费（ASC / 他人 P12）可直接用；免费 personal-team
# 的描述文件只覆盖使用者自己在 Xcode 创建的 App ID——prepare 时必须传使用者自己的
# bundle id（节点重签会把 app id 改写成它，profile 不匹配则安装失败）。
# DeviceKit 是 go-ios 1.3.2 的默认 UI runner；历史字段/路径仍称 wda，
# 以保持 API/数据库兼容。
DEFAULT_WDA_BUNDLE_ID = "com.deviceboxhq.goios.devicekit.runner"


class CreateSigningProfileReq(BaseModel):
    name: str
    kind: str  # "asc" | "p12"
    # For asc: p8_key, key_id, issuer_id, team_id
    # For p12: p12_base64, p12_password, mobileprovision_base64
    secret_data: dict[str, Any]


class UpdateSigningProfileReq(BaseModel):
    name: str
    # 提供 = 整包替换材料（p12 需两个文件都传 + 密码）；省略 = 只改名、保留现有材料。
    # p12 材料过期后原地换（id 不变），设备绑定 signing_profile_id 链不断。
    secret_data: dict[str, Any] | None = None


class WdaJobRequest(BaseModel):
    device_id: str
    action: str  # "prepare", "renew", "reinstall"
    signing_profile_id: int | None = None
    # 留空 = 回退 prepare 落库的绑定值（renew / 自动续签不传）；再没有才用
    # WDA 官方默认。免费签名（自备 P12）在 prepare 时必须传使用者自己的 App ID。
    # apple_id 配置免传：服务端按团队域作用域自动派生，前端隐藏此输入。
    wda_bundle_id: str = ""
    xctest_config_name: str = ""


class AppleIdLoginReq(BaseModel):
    name: str = ""
    email: str
    # 明文只在请求体内走一遭（2FA 完成需重发，引擎设计如此），绝不落库/落日志。
    # 留空 = 沿用该配置已保存的 password_enc（重新登录且不改密码）；新建必填。
    password: str = ""
    # 原地更新已有配置（重新登录）：id 不变，设备绑定的 signing_profile_id 链不断。
    profile_id: int | None = None
    # 远程 anisette 服务器 URL（如 ani.sidestore.io）。本地 anisette 库生成虚拟
    # 设备指纹，Apple 会 503 拒收；远程服务器用真实 provisioning 数据生成头。
    # 空 = 用本地 anisette 库。
    anisette_server: str = ""


class AppleIdVerify2faReq(BaseModel):
    login_token: str
    email: str
    # 留空 = login 时已用保存密码登录（服务端 pending 里带着密文，解密后重认证）。
    password: str = ""
    code: str
    profile_id: int | None = None
    # SMS 2FA：选中的受信电话号码 id（前端从 login 返回的 phone_numbers 里选）。
    # trusted-device 路径忽略此字段。
    phone_id: int | None = None
    # 与 login 同口径：远程 anisette 服务器（2FA 完成那步也用它取真实指纹）。
    anisette_server: str = ""


class AppleIdSmsReq(BaseModel):
    """触发短信 2FA 发送（method=="sms" 时前端选号后调用）。

    与 verify-2fa 分离：选号 + 发码是一个语义阶段，验码是另一个。
    login_token / email / phone_id 定位 pending；anisette 同口径。
    """
    login_token: str
    email: str
    phone_id: int
    anisette_server: str = ""


# ── Apple ID 登录中间态（进程内 TTL dict，仿 _BUILD_META 模式）────────────────
# login 成功但需 2FA 时，把 pending（adsid/idms——不含密码）暂存 10 分钟，
# login_token 是随机 token。多 worker 部署下 2FA 必须打回同一 worker——单进程
# 部署（本项目现状）无此问题。
_APPLE_2FA_TTL_SECONDS = 10 * 60
_APPLE_2FA_PENDING: dict[str, dict[str, Any]] = {}

# ── anisette 来源作用域 ──────────────────────────────────────────────────────
# anisette 远程服务是「按账号」选的（登录时写进 secret.anisette_server）。但
# apple_signing.anisette 的 remote_server 是进程级全局，所以物化/自动重登时必须
# 临时切到该账号的选择、用完恢复；跨 profile 的这把锁把这层全局串行化，避免两个
# 账号并发物化时互相覆盖来源（Apple 请求低频，串行无感）。
_APPLE_ANISETTE_SCOPE = asyncio.Lock()


@asynccontextmanager
async def _apple_anisette_scope(server: str):
    """在账号范围内临时切换 anisette 来源，退出恢复原值。"""
    from .apple_signing import anisette as _anisette_mod

    async with _APPLE_ANISETTE_SCOPE:
        previous = _anisette_mod.get_remote_server()
        _anisette_mod.set_remote_server(server or "")
        try:
            yield
        finally:
            _anisette_mod.set_remote_server(previous)


def _prune_apple_2fa_pending(now: datetime) -> None:
    expired = [
        token
        for token, entry in _APPLE_2FA_PENDING.items()
        if (entry.get("expires_at") or now) < now
    ]
    for token in expired:
        _APPLE_2FA_PENDING.pop(token, None)


def _load_apple_engine() -> Any:
    """惰性加载 Apple ID 签名引擎（apple_signing 包）。

    依赖（Anisette / srp）缺失时 503 降级——不影响 asc / p12 既有路径。
    返回 SimpleNamespace(gsa, developer, provision)；测试 monkeypatch 本函数
    注入假引擎。
    """
    try:
        from .apple_signing import developer as apple_developer
        from .apple_signing import gsa as apple_gsa
        from .apple_signing import provision as apple_provision
    except ImportError as exc:
        raise HTTPException(
            status_code=503, detail=f"Apple ID 签名引擎不可用（依赖未安装）：{exc}"
        ) from exc
    return SimpleNamespace(gsa=apple_gsa, developer=apple_developer, provision=apple_provision)


# go-ios 内置的 DeviceKit runner 产物（cmd_device_ui_install.go:19
# defaultDeviceKitArtifactURL）。`ios ui install devicekit` 就是从这里下的——
# 市场没有发布 iOS 产物时回退到它，运维不必自己编译/上传 WDA ipa。
#
# 节点侧默认 bundle/xctest 与这份产物对齐（common/ioshost/wdapipeline.go 的
# defaultDeviceKitBundleID / defaultDeviceKitXctest = com.deviceboxhq.goios.
# devicekit.runner / devicekit-iosUITests.xctest），拿到即可签、可装。
#
# sha256 是钉死的：节点 Fetch 把 digest 当作「批准的产物」与「被替换的产物」之间
# 唯一那道闸（wdapipeline.go: "Refuse rather than trust"），缺 digest 会直接拒装。
# 值取自该 URL 的实际下载内容（2026-09-16 核验，8920427 字节），与运维本机用
# `ios ui install devicekit` 下到的那份逐字节一致。
_BUILTIN_DEVICEKIT_RUNNER_URL = "https://deviceboxhq.com/devicekit-ios-runner-0.0.18.ipa"
_BUILTIN_DEVICEKIT_RUNNER_SHA256 = "45457d3f11de2b5370b14ba45e6c8502328e28825ee8222e8517245898a4c57f"
_BUILTIN_DEVICEKIT_RUNNER_SIZE = 8920427
_BUILTIN_DEVICEKIT_RUNNER_VERSION = "0.0.18"

# 模拟器版 WDA runner（Appium 官方预编译，免构建免签名——simulator 不校验签名）。
# 来源 appium/appium-ios release appium-webdriveragent@17.0.12，SDK iphonesimulator18.4、
# MinOS 13.0（覆盖全部现役模拟器 runtime），bundle com.facebook.WebDriverAgentRunner.xctrunner。
# zip 内是 WebDriverAgentRunner-Runner.app（simctl install 直接吃 zip 解包后的 .app；
# 节点侧 Fetch 拿 zip → 解包取 .app）。x86_64 mac 换 -x86_64 包（按节点 arch 选择）。
_WDA_SIMULATOR_ARM64_URL = "https://github.com/appium/appium-ios/releases/download/appium-webdriveragent%4017.0.12/WebDriverAgentRunner-Build-Sim-arm64.zip"
_WDA_SIMULATOR_X8664_URL = "https://github.com/appium/appium-ios/releases/download/appium-webdriveragent%4017.0.12/WebDriverAgentRunner-Build-Sim-x86_64.zip"
_WDA_SIMULATOR_SHA256 = "3e14d36b112e5a838b8c6d5bb2de7d75f43928487ff8f75aac7dc76caa2af846"
_WDA_SIMULATOR_SIZE = 5682965
_WDA_SIMULATOR_VERSION = "17.0.12"
_WDA_SIMULATOR_BUNDLE = "com.facebook.WebDriverAgentRunner.xctrunner"


async def _resolve_market_wda_asset() -> dict:
    """解析 WDA runner 产物（download_url + sha256）。

    prepare / renew / reinstall 都走这条：节点收到 artifact 后才下载校验
    （artifact=None 会在节点侧 artifact_missing 即停）。产物由宿主节点经自身
    出口代理下载。

    优先级：
    1. **市场** device-control iOS 发行版——运营方上传了自己的签名产物/新版 runner
       时用它（可覆盖 bundle、可自带 digest）。
    2. **go-ios 内置的 DeviceKit runner**——市场为空时回退。这正是
       `ios ui install devicekit` 用的那份，运维无需编译或上传任何东西。

    市场为空不再 412：过去这会硬卡住「初始化」，而节点本来就具备从官方地址拉取、
    自行签名安装的能力。
    """
    # 顶层模块名（不是 from server import）：发布链路与启动加载都在顶层实例上，
    # `server.` 前缀会造出第二个模块实例、快照恒空（2026-11-19 修）。
    import device_control_release_catalog as dcrc

    try:
        snapshot = await dcrc.get_latest_release()
    except Exception as exc:  # noqa: BLE001 — 市场不可用不该阻断内置回退
        logger.warning("[ios-wda] market catalog unavailable, using builtin runner: {}", exc)
        snapshot = {}

    asset = dcrc.select_asset(snapshot or {}, "ios")
    if asset is not None:
        digest = str(asset.get("digest") or "")
        # 市场侧 digest 形如 "sha256:<hex>"，剥前缀给节点 Fetch 比对
        sha256 = digest[7:] if digest.lower().startswith("sha256:") else digest
        if sha256 and asset.get("download_url"):
            return {
                "sha256": sha256,
                "download_url": asset.get("download_url"),
                "size_bytes": asset.get("size_bytes"),
                "version": str(asset.get("version") or (snapshot or {}).get("version") or ""),
                "source": "market",
            }
        # 市场有 iOS 条目但缺地址/校验值：同样退内置，而不是让初始化硬失败。
        logger.warning("[ios-wda] market iOS asset incomplete (url/digest), using builtin runner")

    return {
        "sha256": _BUILTIN_DEVICEKIT_RUNNER_SHA256,
        "download_url": _BUILTIN_DEVICEKIT_RUNNER_URL,
        "size_bytes": _BUILTIN_DEVICEKIT_RUNNER_SIZE,
        "version": _BUILTIN_DEVICEKIT_RUNNER_VERSION,
        "source": "builtin-goios",
    }


async def _resolve_signing_profile(
    profile_id: int | None, owner_user_id: str, *, fallback_binding_id=None
) -> dict | None:
    """取签名配置（含 secret_data + id），renew/reinstall 未显式传时回退到 binding。

    返回的 dict 里带 id：apple_id 物化层要按 id 加锁串行 + 回写刷新的材料。
    （p12/asc 原样派发，多出的 id 键节点侧忽略。）
    """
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
        "id": profile.get("id"),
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


async def ios_developer_mode_enabled(node_id: str, udid: str) -> bool | None:
    """这台手机此刻开发者模式是否已开启；``None`` = 不可知（**不要当 False 拦人**）。

    **现网节点（≤2026-11-13 构建）从不填 inventory 的 ``developer_mode_enabled``
    这个 proto 字段**（nodes/common/ioshost/manager.go 的 deviceProto 没赋值），
    服务端拿到的恒是默认值 ``false``——直接信它会把每台手机都误判成未开开发者
    模式，初始化永远进等待态。所以只有节点广告了 ``ios_dev_mode_report`` 能力
    标签（随节点发版引入）才信任该字段；没有标签一律返回 None，按「不可知」放行。
    """
    from .node_client import get_node_client, NodeServerUnavailable, RPCError

    node_id = (node_id or "").strip()
    udid = (udid or "").strip()
    if not node_id or not udid:
        return None
    client = get_node_client()
    try:
        advertises = False
        for n in await client.list_nodes():
            if str(n.get("node_id") or "") != node_id:
                continue
            caps = n.get("capabilities") or {}
            advertises = str(caps.get("ios_dev_mode_report") or "") == "true"
            break
        if not advertises:
            return None
        inv = await client.get_ios_devices(node_id)
    except (NodeServerUnavailable, RPCError):
        return None
    for d in (inv.get("devices") or []) if isinstance(inv, dict) else []:
        if str(d.get("udid") or "").strip() == udid:
            value = d.get("developer_mode_enabled")
            return bool(value) if value is not None else None
    return None


async def _set_wda_waiting(resource_id: int, ios_info: dict, value: str | None) -> None:
    """维护 ``device.data.ios.wda_waiting``：等待用户完成的前置动作（如开发者模式）。

    对账循环每 30s 读这个字段做自动续跑（见 ios_device_reconcile）；落库而不是
    前端内存态——关弹框/刷新/换台机器打开都能看到「等待中」，且后台轮询不依赖
    页面存活。
    """
    import builtin_tool_store as store

    payload = dict(ios_info or {})
    if value:
        payload["wda_waiting"] = str(value)
    else:
        payload.pop("wda_waiting", None)
        payload.pop("wda_waiting_next_try", None)
    try:
        await store.update_resource(resource_id, {"ios": payload})
    except Exception:  # noqa: BLE001 — 标记失败不影响主流程（下次 gate 再写）
        logger.warning("[ios-wda] persist wda_waiting failed (resource={})", resource_id)


async def _dispatch_prepare(
    *,
    resource_id: int,
    user_id: str,
    ios_info: dict,
    device_id: str = "",
    signing_profile_id: int | None = None,
    wda_bundle_id: str = "",
    xctest_config_name: str = "",
) -> dict:
    """prepare 的派发核心：HTTP 路由与「等待用户完成后自动续跑」共用。

    前置门禁（设备绑定/在线/开发者模式）由调用方负责——这里只做解析材料 →
    apple_id 物化 → 派发节点 → 落签名绑定。返回 ``{"job_id", ...}``。
    """
    import uuid
    from .node_client import get_node_client, NodeServerUnavailable, RPCError

    node_id = str((ios_info or {}).get("node_id") or "").strip()
    udid = str((ios_info or {}).get("udid") or "").strip()
    device_id = str(device_id or "").strip()
    if not node_id or not udid or not device_id:
        raise HTTPException(status_code=400, detail="设备缺少 iOS 节点绑定信息")

    signing_profile = None
    if signing_profile_id:
        signing_profile = await _resolve_signing_profile(signing_profile_id, user_id)

    artifact = await _resolve_market_wda_asset()
    job_id = f"wda-{resource_id}-{uuid.uuid4().hex[:8]}"
    final_bundle_id = _resolve_wda_bundle_id(wda_bundle_id, ios_info)
    signing_profile, final_bundle_id = await _materialize_apple_id(
        signing_profile, owner_user_id=user_id, udid=udid, wda_bundle_id=final_bundle_id
    )

    client = get_node_client()
    try:
        await client.ios_start_wda_job(
            node_id,
            job_id,
            udid,
            device_id,
            action="prepare",
            artifact=artifact,
            signing_profile=signing_profile,
            wda_bundle_id=final_bundle_id,
            xctest_config_name=xctest_config_name,
        )
    except NodeServerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RPCError as exc:
        if exc.code == "not_found":
            raise HTTPException(status_code=404, detail=exc.message) from exc
        if exc.code == "permission_denied":
            raise HTTPException(status_code=403, detail=exc.message) from exc
        if exc.code == "failed_precondition":
            raise HTTPException(status_code=412, detail=exc.message) from exc
        if exc.code == "deadline_exceeded":
            raise HTTPException(status_code=504, detail=exc.message) from exc
        raise HTTPException(status_code=500, detail=exc.message) from exc

    await _persist_wda_binding(
        resource_id,
        ios_info,
        signing_profile_id=signing_profile_id,
        wda_version=artifact.get("version"),
        wda_bundle_id=final_bundle_id,
    )
    await _persist_running_job(resource_id, job_id, "prepare")
    return {"job_id": job_id, "device_id": device_id, "action": "prepare", "status": "accepted"}


async def resume_waiting_prepare(resource_row: dict, ios_info: dict) -> bool:
    """对账循环的自动续跑：用户完成前置动作（开发者模式已开）→ 自动派发 prepare。

    返回 True 表示已派发（调用方随即清 ``wda_waiting``）。任何失败都不清标记——
    下一轮（30s）再试；持续失败靠 ``wda_waiting_next_try`` 冷却 5 分钟，避免
    对账循环对着一个必败的派发每 30s 打一次。
    """
    import builtin_tool_store as store
    from datetime import datetime, timedelta, timezone

    resource_id = int(resource_row.get("id") or 0)
    user_id = str(resource_row.get("owner_user_id") or "")
    if not resource_id or not user_id:
        return False

    # 冷却：上次自动续跑失败后 5 分钟内不再重试（派发异常多半是持续性原因）。
    next_try = str((ios_info or {}).get("wda_waiting_next_try") or "").strip()
    if next_try:
        try:
            if datetime.now(timezone.utc) < datetime.fromisoformat(next_try):
                return False
        except ValueError:
            pass

    node_id = str((ios_info or {}).get("node_id") or "").strip()
    udid = str((ios_info or {}).get("udid") or "").strip()
    # 双保险：派发前用**实时**清单再确认开发者模式真的开了（30s 前的快照可能旧）。
    if await ios_developer_mode_enabled(node_id, udid) is False:
        return False

    signing_profile_id = (ios_info or {}).get("signing_profile_id")
    if not signing_profile_id:
        # 没有落库的签名绑定（用户还没配过）——自动续跑无从谈起，清标记，
        # 让用户回界面正常走「初始化 Runner」。
        await _set_wda_waiting(resource_id, ios_info, None)
        return False

    try:
        await _dispatch_prepare(
            resource_id=resource_id,
            user_id=user_id,
            ios_info=ios_info,
            device_id=str(resource_row.get("device_id") or ""),
            signing_profile_id=int(signing_profile_id),
            wda_bundle_id="",
            xctest_config_name=str((ios_info or {}).get("xctest_config_name") or ""),
        )
    except Exception as exc:  # noqa: BLE001 — 派发失败保留等待标记，冷却后重试
        logger.warning(
            "[ios-wda] auto-resume prepare failed (resource={}, retry in 5min): {}",
            resource_id, exc,
        )
        payload = dict(ios_info or {})
        payload["wda_waiting_next_try"] = (
            datetime.now(timezone.utc) + timedelta(minutes=5)
        ).isoformat()
        try:
            await store.update_resource(resource_id, {"ios": payload})
        except Exception:  # noqa: BLE001
            pass
        return False

    # 成功：清等待标记（deploying 状态由节点 inventory 自然接管）。
    payload = dict(ios_info or {})
    payload.pop("wda_waiting", None)
    payload.pop("wda_waiting_next_try", None)
    try:
        await store.update_resource(resource_id, {"ios": payload})
    except Exception:  # noqa: BLE001 — 清标记失败无碍：job 已在跑，wda_waiting 残留
        pass  # 会被下次成功路径清掉
    logger.info("[ios-wda] auto-resumed prepare (resource={}) after user prereq done", resource_id)
    return True


# ── 签名配置管理 ──────────────────────────────────────────────────────────────


def _enrich_profile(row: dict, *, now: datetime | None = None) -> dict:
    """剥掉 secret_data 并计算签名配置的展示元数据（status/expiry/team_id）。

    p12 现解析 secret_data 里的 mobileprovision：ExpirationDate 决定 status
    （已过期 / ≤3天即将过期 / 可用；存量脏数据解析失败回退 unknown）；asc 的 p8
    无自然过期，恒 valid。服务端统一算，前端只渲染不重复日期逻辑。
    """
    from server import ios_store

    kind = str(row.get("kind") or "")
    out: dict[str, Any] = {
        "id": row.get("id"),
        "owner_user_id": row.get("owner_user_id"),
        "name": row.get("name"),
        "kind": kind,
        "created_at": row.get("created_at"),
        "expires_at": None,
        "team_id": None,
        "profile_name": None,
        "status": "valid",
    }
    secret = row.get("secret_data") or {}
    if kind == "asc":
        out["team_id"] = str(secret.get("team_id") or "") or None
        return out
    if kind == "apple_id":
        # 会话过期标记（物化失败时置 true）驱动「需重新登录」徽章；登录有效时
        # expires_at 展示缓存描述文件的到期（自动续签会刷新它，无 expiring 态）。
        out["team_id"] = str(secret.get("team_id") or "") or None
        # 邮箱回显：重新登录表单的账号预填（非敏感；密码绝不算在此列，明文从未
        # 落库，只有自动重登用的加密密文 password_enc）。
        out["email"] = str(secret.get("email") or "") or None
        # anisette 来源（登录时选的，随账号持久化）：前端编辑时回填、列表可展示。
        # 非敏感（是公共/自部署 URL，不是凭据），随富化响应回显。
        out["anisette_server"] = str(secret.get("anisette_server") or "") or None
        # 是否存有可用密码（只回布尔，密文/明文绝不回显）：前端据此允许「密码留空
        # = 沿用已保存密码，仅重新登录」。
        out["has_password"] = bool(secret.get("password_enc"))
        profile = secret.get("profile") or {}
        out["expires_at"] = str(profile.get("expires_at") or "") or None
        if secret.get("session_expired"):
            out["status"] = "expired"
        return out
    if kind != "p12":
        return out
    meta = ios_store.parse_mobileprovision_metadata(
        str(secret.get("mobileprovision_base64") or "")
    )
    if meta is None:
        out["status"] = "unknown"
        return out
    out["expires_at"] = meta["expires_at"]
    out["team_id"] = meta["team_id"] or None
    out["profile_name"] = meta["profile_name"] or None
    exp = datetime.fromisoformat(meta["expires_at"])
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    if now > exp:
        out["status"] = "expired"
    elif now + timedelta(days=3) >= exp:
        out["status"] = "expiring"
    return out


@router.post("/signing-profiles")
async def create_signing_profile(body: CreateSigningProfileReq, user: User = Depends(get_current_user)) -> dict:
    """上传签名配置（asc p8 / p12+mobileprovision），返回富化展示元数据。"""
    from server import ios_store

    if not body.name.strip():
        raise HTTPException(status_code=400, detail="签名配置名称必填")
    if body.kind not in ("asc", "p12"):
        raise HTTPException(status_code=400, detail="kind 必须是 asc / p12")

    # Validate required fields.
    if body.kind == "asc":
        required = {"p8_key", "key_id", "issuer_id", "team_id"}
        missing = required - set(body.secret_data.keys())
        if missing:
            raise HTTPException(status_code=400, detail=f"ASC 配置缺少字段: {', '.join(missing)}")
    else:  # p12
        required = {"p12_base64", "p12_password", "mobileprovision_base64"}
        missing = required - set(body.secret_data.keys())
        if missing:
            raise HTTPException(status_code=400, detail=f"P12 配置缺少字段: {', '.join(missing)}")
        # 入门口拦脏数据：mobileprovision 必须可解析（之后列表 status 恒可算；
        # 存量脏数据行由 _enrich_profile 回退 unknown，不再兜底入库）。
        if (
            ios_store.parse_mobileprovision_metadata(
                str(body.secret_data.get("mobileprovision_base64") or "")
            )
            is None
        ):
            raise HTTPException(
                status_code=400,
                detail="mobileprovision 无法解析，可能不是有效的描述文件",
            )

    try:
        profile = await ios_store.create_signing_profile(
            str(user.id), body.name.strip(), body.kind, body.secret_data
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # store 返回行不含 secret_data——把本次材料塞回内存供富化（不落响应）。
    profile["secret_data"] = body.secret_data
    return _enrich_profile(profile)


@router.get("/signing-profiles")
async def list_signing_profiles(user: User = Depends(get_current_user)) -> dict:
    """列出当前用户的所有签名配置（含 status/expiry，绝不含 secret_data）。"""
    from server import ios_store

    rows = await ios_store.list_signing_profiles(str(user.id), include_secret=True)
    return {"profiles": [_enrich_profile(r) for r in rows]}


@router.put("/signing-profiles/{profile_id}")
async def update_signing_profile(
    profile_id: int, body: UpdateSigningProfileReq, user: User = Depends(get_current_user)
) -> dict:
    """更新签名配置：只改名，或原地整包替换材料（id 不变）。

    p12 材料过期后只能原地换——删了重建会换 id，设备绑定的 signing_profile_id
    会立即失效（自动续签报 signing_profile_missing）。asc 同理（key 被吊销换新）。
    apple_id 只能改名或走重新登录端点（材料是 Apple 侧签发的，手改必坏）。
    """
    from server import ios_store

    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="签名配置名称必填")

    existing = await ios_store.get_signing_profile(profile_id, str(user.id))
    if not existing:
        raise HTTPException(status_code=404, detail="签名配置不存在")

    secret_data = body.secret_data
    if secret_data is not None:
        kind = str(existing.get("kind") or "")
        if kind == "apple_id":
            raise HTTPException(
                status_code=400,
                detail="Apple ID 配置只能通过重新登录更新（材料由 Apple 侧签发）",
            )
        if kind == "asc":
            required = {"p8_key", "key_id", "issuer_id", "team_id"}
        else:
            required = {"p12_base64", "p12_password", "mobileprovision_base64"}
        missing = required - set(secret_data.keys())
        if missing:
            raise HTTPException(status_code=400, detail=f"配置缺少字段: {', '.join(missing)}")
        if kind == "p12" and (
            ios_store.parse_mobileprovision_metadata(
                str(secret_data.get("mobileprovision_base64") or "")
            )
            is None
        ):
            raise HTTPException(
                status_code=400,
                detail="mobileprovision 无法解析，可能不是有效的描述文件",
            )

    updated = await ios_store.update_signing_profile(profile_id, str(user.id), name, secret_data)
    if not updated:
        raise HTTPException(status_code=404, detail="签名配置不存在")
    return _enrich_profile(updated)


@router.delete("/signing-profiles/{profile_id}")
async def delete_signing_profile(profile_id: int, user: User = Depends(get_current_user)) -> dict:
    """删除签名配置。"""
    from server import ios_store

    deleted = await ios_store.delete_signing_profile(profile_id, str(user.id))
    if not deleted:
        raise HTTPException(status_code=404, detail="签名配置不存在")
    return {"deleted": True}


# ── Apple ID 登录（两步：login → verify-2fa）──────────────────────────────────


def _apple_secret_from_session(
    session: dict[str, Any], *, password_enc: str = "", anisette_server: str = ""
) -> dict[str, Any]:
    """gsa 会话产物 → apple_id secret_data 骨架（密码密文可选带入）。

    ``password_enc``：登录成功时把密码加密落下来（AES-256-GCM，见
    apple_signing/password_crypto.py），token 失效后自动重登用。明文绝不入
    secret_data，也不回显（GET 只返 id/name/kind）。

    ``anisette_server``：登录时用户选的 anisette 来源（空=本地库）。**必须随
    账号持久化**——否则物化/自动重登发生在几小时后或进程重启后，进程级全局
    早已回到默认本地库，Apple 403（本次故障：登录时选了远程，初始化时却用
    本地虚拟指纹被拒）。
    """
    secret = {
        "email": session.get("email"),
        "adsid": session.get("adsid"),
        "idms_token": session.get("GsIdmsToken"),
        "auth_token": session.get("auth_token"),
        "auth_token_expiry": session.get("auth_token_expiry"),
        "session_expired": False,
        # cert / app_id / profile 由物化时 ensure_signing_assets 写入
    }
    if password_enc:
        secret["password_enc"] = password_enc
    if anisette_server:
        secret["anisette_server"] = str(anisette_server).strip()
    return secret


async def _apple_persist_secret(
    engine: Any, secret: dict[str, Any], session: dict[str, Any], *, user: User,
    name: str, profile_id: int | None
) -> dict:
    """登录/2FA 成功后的落库路径：捕团队信息（首次）→ 新建或原地更新配置。

    team_id 在登录时尽力捕获（失败不阻塞——物化时 ensure 会兜底 listTeams）；
    重新登录（profile_id 给到）保留既有 cert/profile 缓存（旧会话签发的材料
    在新会话下仍可用，团队一致时无需重签发），只换 session token。
    """
    from server import ios_store

    if not secret.get("team_id"):
        try:
            teams = await asyncio.to_thread(
                engine.developer.list_teams,
                {"adsid": secret["adsid"], "auth_token": secret["auth_token"]},
            )
            if teams:
                secret["team_id"] = str(teams[0].get("teamId") or "")
                secret["team_name"] = str(teams[0].get("name") or "")
        except Exception:  # noqa: BLE001 — 团队信息只是锦上添花，物化时兜底
            pass

    if profile_id:
        existing = await ios_store.get_signing_profile_secret(profile_id, str(user.id))
        if not existing:
            raise HTTPException(status_code=404, detail="签名配置不存在")
        if str(existing.get("kind") or "") != "apple_id":
            raise HTTPException(status_code=400, detail="该配置不是 Apple ID 类型")
        old_secret = existing.get("secret_data") or {}
        # 保留旧 cert/app_id/profile 缓存（团队相同时材料仍有效）；password_enc
        # 也带上：加密落库依赖密钥，密钥缺失时本次没存成，不能把上一次存的抹掉
        # （否则一次「无密钥」登录会让自动重登永久失效）。anisette_server 同理：
        # 本次没选就沿用账号原来的来源，别把它清回本地库。
        for carry_key in ("cert", "app_id", "profile", "team_id", "team_name", "password_enc", "anisette_server"):
            if old_secret.get(carry_key) and not secret.get(carry_key):
                secret[carry_key] = old_secret[carry_key]
        updated = await ios_store.update_signing_profile(
            profile_id, str(user.id), name or str(existing.get("name") or ""), secret
        )
        row = {**updated, "secret_data": secret}
    else:
        try:
            row = await ios_store.create_signing_profile(
                str(user.id), name or (secret.get("email") or "Apple ID"), "apple_id", secret
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        row["secret_data"] = secret
    return _enrich_profile(row)


async def _apple_stored_password(
    profile_id: int | None, user: User, *, required_msg: str
) -> tuple[str, str]:
    """重新登录且前端没输密码 → 解密落库密文，直接用于登录（不改密码）。

    返回 ``(明文, 原密文)``：明文只在该次请求的内存里短暂存在（引擎用完即弃），
    密文原样带回——「没输密码」语义就是「不修改密码」，落库时不重加密（换
    nonce 虽等价，但保持 blob 不变，避免看不出是否真改过）。

    密文缺失/解密失败（账号从未存过密码、密钥轮换、坏 blob）→ 400 让用户显式
    输入，绝不拿空密码去打 Apple。
    """
    from server import ios_store

    existing = (
        await ios_store.get_signing_profile_secret(int(profile_id), str(user.id))
        if profile_id
        else None
    )
    blob = str(((existing or {}).get("secret_data") or {}).get("password_enc") or "")
    if not blob:
        raise HTTPException(status_code=400, detail=required_msg)
    try:
        from .apple_signing.password_crypto import decrypt_apple_password

        return decrypt_apple_password(blob), blob
    except Exception as exc:  # noqa: BLE001 — 密钥缺失/轮换：只能人工重输
        logger.warning("[apple-signing] 保存密码解密失败，需人工输入密码: {}", exc)
        raise HTTPException(status_code=400, detail=required_msg) from exc


async def _apple_finalize_login(
    engine: Any, result: dict[str, Any], *, user: User, name: str, profile_id: int | None,
    password: str = "", anisette_server: str = "", password_enc_hint: str = "",
) -> dict:
    """begin_login/complete_2fa 成功结果 → 持久化 + 富化响应。

    登录成功即把密码加密落库（自动重登用）。加密失败不阻断登录——顶多退回
    「token 过期需人工重登」的老行为，不能因为存密码失败把能用的登录打掉。
    anisette_server 随账号落库：后续物化/自动重登按账号恢复来源（见
    ``_apple_secret_from_session``）。

    ``password_enc_hint``：本次登录用的是已保存密码（用户没输）时传原密文，
    原样落库、不重加密——没输入 = 不修改密码。
    """
    password_enc = password_enc_hint
    if password and not password_enc:
        try:
            from .apple_signing.password_crypto import encrypt_apple_password

            password_enc = encrypt_apple_password(password)
        except Exception:  # noqa: BLE001 — 密钥缺失/加密异常：照常登录
            logger.exception("[apple-signing] 密码加密落库失败（登录照常，自动重登不可用）")
    secret = _apple_secret_from_session(
        result["session"], password_enc=password_enc, anisette_server=anisette_server
    )
    profile = await _apple_persist_secret(
        engine, secret, result["session"], user=user, name=name, profile_id=profile_id
    )
    return {"status": "authenticated", "profile": profile}


def _apple_engine_error_to_http(exc: Exception) -> HTTPException:
    """引擎错误 → HTTP 状态（GsaError 用户可纠正 400；其余依赖/网络 503）。"""
    from .apple_signing.errors import AnisetteError, EngineError, GsaError, GsaTransientError

    # 必须先于 GsaError 判：瞬断是「现在打不通，稍后再试」，不是凭证问题——
    # 若映射成 400，前端会把 Apple 临时拦截当成账号/密码错误。
    if isinstance(exc, GsaTransientError):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, GsaError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, AnisetteError):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, EngineError):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=502, detail=f"Apple 服务请求失败: {exc}")


@router.post("/signing-profiles/apple-id/login")
async def apple_id_login(body: AppleIdLoginReq, user: User = Depends(get_current_user)) -> dict:
    """Apple ID 登录第一步：SRP 认证；无 2FA 直接建配置，有 2FA 返回 login_token。

    密码只在请求体内走一遭（引擎用完即弃）。**重新登录（带 profile_id）时密码
    可留空**：服务端解密已保存的 password_enc 直接登录，语义是「不改密码、只登录」。
    有 2FA 时前端要么再发一遍密码，要么留空——pending 里带着密文，服务端解密完成
    重认证（引擎 complete_2fa 内部必须重新 SRP，绝不缓存密码明文）。
    """
    engine = _load_apple_engine()
    email = body.email.strip()
    if not email:
        raise HTTPException(status_code=400, detail="Apple ID 邮箱必填")

    if body.profile_id:
        from server import ios_store

        existing = await ios_store.get_signing_profile(body.profile_id, str(user.id))
        if not existing:
            raise HTTPException(status_code=404, detail="签名配置不存在")
        if str(existing.get("kind") or "") != "apple_id":
            raise HTTPException(status_code=400, detail="该配置不是 Apple ID 类型")

    # 密码留空 = 重新登录且不改密码：拿落库密文解密后登录（只在内存短暂存在）。
    password, password_enc_hint = body.password, ""
    if not password:
        if not body.profile_id:
            raise HTTPException(status_code=400, detail="Apple ID 密码必填")
        password, password_enc_hint = await _apple_stored_password(
            body.profile_id, user, required_msg="该账号没有可用的保存密码，请重新输入 Apple ID 密码"
        )

    # 远程 anisette 服务器（真实设备指纹，避开本地虚拟指纹被 Apple 503）。
    try:
        from .apple_signing import anisette as _anisette_mod
        _anisette_mod.set_remote_server(body.anisette_server or "")
    except Exception:  # noqa: BLE001
        pass

    try:
        result = await asyncio.to_thread(engine.gsa.begin_login, email, password)
    except Exception as exc:  # noqa: BLE001 — 引擎错误统一映射 HTTP
        raise _apple_engine_error_to_http(exc) from exc

    if result.get("status") == "2fa_required":
        now = datetime.now(timezone.utc)
        _prune_apple_2fa_pending(now)
        token = _secrets.token_urlsafe(24)
        entry: dict[str, Any] = {
            **result["pending"],
            "owner_user_id": str(user.id),
            "expires_at": now + timedelta(seconds=_APPLE_2FA_TTL_SECONDS),
        }
        if password_enc_hint:
            # 用了保存密码：密文随 pending 暂存，verify-2fa 时前端无需重发密码。
            entry["password_enc"] = password_enc_hint
        _APPLE_2FA_PENDING[token] = entry
        return {
            "status": "2fa_required",
            "method": result.get("method"),
            "login_token": token,
            # SMS 路径带受信电话号码列表（trusted-device 为 None）。前端据此决定
            # 渲染选号 UI 还是受信设备弹码 UI。
            "phone_numbers": result.get("phone_numbers"),
            # true = 本次用保存密码登录，2FA 那步前端可不再要密码。
            "password_reused": bool(password_enc_hint),
        }
    return await _apple_finalize_login(
        engine, result, user=user, name=body.name.strip(), profile_id=body.profile_id,
        password=password, anisette_server=body.anisette_server,
        password_enc_hint=password_enc_hint,
    )


@router.post("/signing-profiles/apple-id/verify-2fa")
async def apple_id_verify_2fa(body: AppleIdVerify2faReq, user: User = Depends(get_current_user)) -> dict:
    """Apple ID 登录第二步：提交 2FA 验证码（密码可随请求重发；login 用保存
    密码时留空即可——服务端用 pending 里的密文完成重新认证，见 login 端点）。

    两条路径：
    * trusted-device：受信设备弹码，验码走 GsService2/validateCode。
    * SMS：手机短信码，验码走 gsa.apple.com/auth/verify/phone/securitycode，需
      body.phone_id（前端从 login 返回的 phone_numbers 里选）。

    pending 的生命周期：**只有成功才删**。码错（-21669）保留 pending 让用户重输
    （同 login_token 重发验证码即可），其它不可重试错误才清理。
    """
    engine = _load_apple_engine()
    # 先取不删：码错要保留 pending 让用户重试，不能一提交就丢。
    entry = _APPLE_2FA_PENDING.get(body.login_token)
    if not entry or datetime.now(timezone.utc) >= entry["expires_at"]:
        _APPLE_2FA_PENDING.pop(body.login_token, None)
        _prune_apple_2fa_pending(datetime.now(timezone.utc))
        raise HTTPException(status_code=400, detail="登录会话已过期，请重新登录")
    if entry.get("owner_user_id") != str(user.id):
        raise HTTPException(status_code=403, detail="验证码不属于当前用户")
    if str(entry.get("email") or "") != body.email.strip():
        raise HTTPException(status_code=400, detail="邮箱与登录时不一致")

    method = entry.get("method")
    if method == "sms" and not body.phone_id:
        raise HTTPException(status_code=400, detail="SMS 2FA 需要选择受信电话号码（phone_id）")

    # 远程 anisette 服务器（与 login 同口径）。
    try:
        from .apple_signing import anisette as _anisette_mod
        _anisette_mod.set_remote_server(body.anisette_server or "")
    except Exception:  # noqa: BLE001
        pass

    # 密码：前端重发就用它；没重发而 pending 带密文（login 用了保存密码）→
    # 服务端解密。两样都没有才要用户回去重输。
    password, password_enc_hint = body.password, ""
    if not password:
        password_enc_hint = str(entry.get("password_enc") or "")
        if not password_enc_hint:
            raise HTTPException(
                status_code=400, detail="请重新输入 Apple ID 密码（完成验证需要）"
            )
        try:
            from .apple_signing.password_crypto import decrypt_apple_password

            password = decrypt_apple_password(password_enc_hint)
        except Exception as exc:  # noqa: BLE001 — 密钥轮换/坏 blob：只能人工重输
            _APPLE_2FA_PENDING.pop(body.login_token, None)
            raise HTTPException(
                status_code=400, detail="保存密码不可用，请返回重新登录并输入密码"
            ) from exc

    pending = {
        "email": entry.get("email"),
        "adsid": entry.get("adsid"),
        "idms": entry.get("idms"),
        "method": method,
        "phone_id": body.phone_id,
    }
    try:
        result = await asyncio.to_thread(
            engine.gsa.complete_2fa, body.email.strip(), password, body.code.strip(), pending
        )
    except Exception as exc:  # noqa: BLE001
        # 码错（GsaError 含 -21669）保留 pending：用户可同 login_token 重发码重试，
        # 不必整登录重来。其它不可重试错误（如 -28248）才清 pending。
        msg = str(exc)
        if "-21669" in msg:
            raise HTTPException(
                status_code=400, detail="验证码错误，请重新输入受信设备上弹出的 6 位码"
            ) from exc
        # 未知/不可重试错误：清 pending，用户必须重新登录（Apple 侧推送码也只一次）。
        _APPLE_2FA_PENDING.pop(body.login_token, None)
        raise _apple_engine_error_to_http(exc) from exc

    # 成功：先持久化配置，落库成功后再清 pending；持久化异常时保留 token 便于
    # 服务端重试（Apple 侧 session 已完成，但密码不会落库）。
    result = await _apple_finalize_login(
        engine, result, user=user, name="", profile_id=body.profile_id,
        password=password, anisette_server=body.anisette_server,
        password_enc_hint=password_enc_hint,
    )
    _APPLE_2FA_PENDING.pop(body.login_token, None)
    return result


@router.post("/signing-profiles/apple-id/2fa/sms")
async def apple_id_send_sms(body: AppleIdSmsReq, user: User = Depends(get_current_user)) -> dict:
    """SMS 2FA：前端选好受信号码后触发发送（isideload PUT /auth/verify/phone）。

    仅在 method=="sms" 时调用（login 返回 phone_numbers 时）。Apple 拒发新短信
    但旧码仍有效（-22979/-22981）也判成功——前端继续进输码态。pending 不动。
    """
    engine = _load_apple_engine()
    entry = _APPLE_2FA_PENDING.get(body.login_token)
    if not entry or datetime.now(timezone.utc) >= entry["expires_at"]:
        raise HTTPException(status_code=400, detail="登录会话已过期，请重新登录")
    if entry.get("owner_user_id") != str(user.id):
        raise HTTPException(status_code=403, detail="验证码不属于当前用户")
    if str(entry.get("email") or "") != body.email.strip():
        raise HTTPException(status_code=400, detail="邮箱与登录时不一致")
    if entry.get("method") != "sms":
        raise HTTPException(status_code=400, detail="当前登录不要求 SMS 2FA")

    try:
        from .apple_signing import anisette as _anisette_mod
        _anisette_mod.set_remote_server(body.anisette_server or "")
    except Exception:  # noqa: BLE001
        pass

    try:
        await asyncio.to_thread(
            engine.gsa.send_sms_code,
            entry["adsid"], entry["idms"], int(body.phone_id),
            engine.gsa.anisette.get_headers(),
        )
    except Exception as exc:  # noqa: BLE001
        raise _apple_engine_error_to_http(exc) from exc
    return {"login_token": body.login_token, "phone_id": int(body.phone_id), "sms_sent": True}


# ── apple_id 物化（派发前现算成 p12 形状，节点零改动）──────────────────────────

# 每 profile 一把锁：并发派发同一 apple_id 配置时串行物化，防止双跑 Apple
# 请求（配额敏感）+ secret 回写互踩。锁本身泄漏无妨（dict 有界：每配置一把）。
_APPLE_MATERIALIZERS: dict[int, asyncio.Lock] = {}


#: 自动重登遇 Apple 边缘瞬断（WAF HTML 503/403、连接超时）时的退避重试：
#: 首次之外再重试 5 次、每次间隔 30s。Apple 的 IP 级限流/封锁是分钟级窗口
#: （2026-11-23 事故：11-16 成功、11-21/23 被 503 拒），贴身秒级重试只会把
#: 封锁拖长——30s 起步才叫「过一会儿再试」。凭证类失败（密码错/2FA）不重试。
_TRANSIENT_RETRY_TIMES = 5
_TRANSIENT_RETRY_INTERVAL_SECONDS = 30.0


async def _materialize_apple_id(
    signing_profile: dict | None,
    *,
    owner_user_id: str,
    udid: str,
    wda_bundle_id: str,
) -> tuple[dict | None, str]:
    """apple_id 配置 → (p12 形状派发材料, team-scoped bundle id)。

    缓存命中（描述文件未到期+24h 缓冲、覆盖当前 UDID）时零 Apple 请求——
    p12 从缓存证书本地组装（毫秒级）。缓存失效才 ensure_signing_assets（证书/
    设备/App ID/描述文件全兜底）并回写 secret。非 apple_id 配置原样穿透。

    会话失效（GsaError/DeveloperServicesError）→ 先试密码密文静默重登；重登也
    不可行才 secret.session_expired=true 回写 + 用户通知 + HTTP 412（重新登录
    后自动恢复；否则自动续签静默失败）。Apple 边缘 WAF/网络瞬断（
    GsaTransientError）≠ 凭证失效：不标过期、不通知，直接 503 让下一轮重试。
    """
    if not signing_profile or str(signing_profile.get("kind") or "") != "apple_id":
        return signing_profile, wda_bundle_id

    from server import ios_store

    engine = _load_apple_engine()
    profile_id = int(signing_profile.get("id") or 0)
    secret = dict(signing_profile.get("secret_data") or {})
    lock = _APPLE_MATERIALIZERS.setdefault(profile_id, asyncio.Lock())

    def _sync_materialize(secret: dict) -> tuple[dict, str]:
        """同步块（asyncio.to_thread 里跑）：缓存命中直接组装，否则全量 ensure。"""
        from .apple_signing.provision import (
            build_dispatch_material,
            cached_profile_usable,
            ensure_signing_assets,
            team_scoped_bundle_id,
        )

        team_id = str(secret.get("team_id") or "")
        final_id = team_scoped_bundle_id(wda_bundle_id, team_id) if team_id else wda_bundle_id
        if team_id and cached_profile_usable(secret, udid):
            return build_dispatch_material(secret), final_id
        session = {"adsid": secret.get("adsid"), "auth_token": secret.get("auth_token")}
        ensure_signing_assets(
            session, secret, udid=udid, bundle_id=final_id, team_id=team_id or None
        )
        return build_dispatch_material(secret), final_id

    async def _auto_relogin() -> tuple[str, Exception | None]:
        """用落库的密码密文静默重登，成功则把 fresh session 写回 secret。

        返回 ``(state, transient_exc)``，调用方据此决定 HTTP 状态与是否标「会话过期」：
        - ``("ok", None)``：重登成功，可以重试物化；
        - ``("transient", exc)``：Apple 边缘瞬断（WAF HTML / 网络），已按 5×30s 退避
          重试仍失败——**不代表凭证死亡**，不标 session_expired、不提示用户
          重登（否则用户手动重登也撞同一堵墙），交给下一轮自动重试；
        - ``("failed", None)``：缺密码/解密失败/密码错/又要 2FA——人工重登不可避免。
        """
        from .apple_signing.errors import AnisetteError, GsaTransientError

        blob = str(secret.get("password_enc") or "")
        email = str(secret.get("email") or "")
        if not blob or not email:
            return "failed", None
        try:
            from .apple_signing.password_crypto import decrypt_apple_password

            plaintext = decrypt_apple_password(blob)
        except Exception:  # noqa: BLE001 — 密钥轮换/坏 blob：不能自动重登
            logger.warning(
                "[apple-signing] profile {} 密码解密失败，需人工重登", profile_id
            )
            return "failed", None
        last_transient: Exception | None = None
        for attempt in range(_TRANSIENT_RETRY_TIMES + 1):
            if attempt:
                await asyncio.sleep(_TRANSIENT_RETRY_INTERVAL_SECONDS)
            try:
                fresh = await asyncio.to_thread(engine.gsa.begin_login, email, plaintext)
            except (GsaTransientError, AnisetteError) as login_exc:
                # anisette 供应失败同属瞬断（远程服务器抖动/超时），不是凭证死亡。
                last_transient = login_exc
                logger.warning(
                    "[apple-signing] profile {} 自动重登第 {}/{} 次遇 Apple 边缘瞬断: {}",
                    profile_id, attempt + 1, _TRANSIENT_RETRY_TIMES + 1, login_exc,
                )
                continue
            except Exception as login_exc:  # noqa: BLE001 — 密码改过等硬失败：重试无意义
                logger.warning(
                    "[apple-signing] profile {} 自动重登失败: {}", profile_id, login_exc
                )
                return "failed", None
            if fresh.get("status") != "authenticated":
                # 又要 2FA：说明信任失效了，人工重登不可避免。
                return "failed", None
            secret.update(_apple_secret_from_session(fresh["session"], password_enc=blob))
            try:
                await ios_store.update_signing_profile_secret(profile_id, secret)
            except Exception:  # noqa: BLE001 — 落库失败：内存里的 session 仍可用于本次
                logger.warning("[apple-signing] profile {} 重登 session 回写失败", profile_id)
            logger.info("[apple-signing] profile {} 自动重登成功，续签继续", profile_id)
            return "ok", None
        logger.warning(
            "[apple-signing] profile {} 自动重登重试 {} 次仍被 Apple 边缘拒绝，本轮放弃稍后自动重试: {}",
            profile_id, _TRANSIENT_RETRY_TIMES, last_transient,
        )
        return "transient", last_transient

    # Scope 先进后出：先切到本账号的 anisette 来源（跨 profile 串行），再拿该
    # profile 的物化锁；退出时逆序恢复来源。
    async with _apple_anisette_scope(str(secret.get("anisette_server") or "")), lock:
        try:
            material, final_id = await asyncio.to_thread(_sync_materialize, secret)
        except Exception as exc:  # noqa: BLE001 — 分类：会话失效 vs 网络抖动
            from .apple_signing.errors import AnisetteError, GsaError, GsaTransientError
            from .apple_signing.developer import DeveloperServicesError

            if isinstance(exc, GsaTransientError):
                # Apple 边缘瞬断（WAF/网络）：不是凭证问题——自动重登重试完仍被拒
                # 也只是「现在打不通」。不标 session_expired、不发「请重新登录」，
                # 返回 503 让 6h 扫描器/插线重试自然接上。
                raise HTTPException(
                    status_code=503,
                    detail=f"Apple 服务暂时不可达，稍后会自动重试（{exc}）",
                ) from exc
            if isinstance(exc, (GsaError, DeveloperServicesError)):
                # 会话失效先试自动重登（密码已加密落库 + 受信设备不弹 2FA 时可行），
                # 重登成功就重试物化——用户完全无感，并落到下面统一成功路径回写 secret。
                # 重登不可行才标记 + 通知 + 412。
                retried_ok = False
                relogin_state, relogin_exc = await _auto_relogin()
                if relogin_state == "transient":
                    # 重登全程被 Apple 边缘拦：同样按瞬断处理，不冤枉凭证。
                    raise HTTPException(
                        status_code=503,
                        detail=f"Apple 登录服务暂时不可达，稍后会自动重试（{relogin_exc}）",
                    ) from exc
                if relogin_state == "ok":
                    try:
                        material, final_id = await asyncio.to_thread(
                            _sync_materialize, secret
                        )
                        retried_ok = True
                        logger.info(
                            "[apple-signing] profile %s 自动重登后物化成功", profile_id
                        )
                    except Exception as retry_exc:  # noqa: BLE001 — 重登后仍失败
                        logger.warning(
                            "[apple-signing] profile %s 重登后物化仍失败: %s",
                            profile_id, retry_exc,
                        )
                        exc = retry_exc
                if not retried_ok:
                    if isinstance(exc, GsaTransientError):
                        # 重登成功、但随后物化又在 Apple 侧撞瞬断：同样不标过期。
                        raise HTTPException(
                            status_code=503,
                            detail=f"Apple 服务暂时不可达，稍后会自动重试（{exc}）",
                        ) from exc
                    # 会话/权限失效（网络类 AnisetteError 原样 503，自动续签下一轮
                    # 自然重试，不打扰用户）。
                    secret["session_expired"] = True
                    try:
                        await ios_store.update_signing_profile_secret(profile_id, secret)
                    except Exception:  # noqa: BLE001 — 标记失败不影响本次报错
                        pass
                    try:
                        from .notify_core import emit_notification

                        await emit_notification(
                            "ios.wda.apple_session_expired",
                            params={"profile_id": profile_id, "udid": udid},
                            owner_type="user",
                            owner_id=owner_user_id or None,
                            severity="error",
                            kind="ios",
                            source="ios-wda-materialize",
                            title="Apple ID 会话已过期",
                            message=(
                                "Apple ID 签名配置的登录会话已过期，自动续签已暂停。"
                                "请到「资源 → 签名配置」重新登录该 Apple ID。"
                            ),
                            detail=str(exc),
                            dedupe_key=f"ios-wda-apple-session-expired:{profile_id}",
                            dedupe_window_seconds=12 * 3600,
                        )
                    except Exception:  # noqa: BLE001 — 通知失败不影响报错
                        pass
                    raise HTTPException(
                        status_code=412,
                        detail=f"Apple ID 会话已过期，请重新登录后重试（{exc}）",
                    ) from exc
            elif isinstance(exc, AnisetteError):
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            else:
                raise HTTPException(
                    status_code=502, detail=f"Apple 签名材料准备失败: {exc}"
                ) from exc

        # 成功：回写刷新后的 secret（新 profile 缓存/首次 cert/team 信息）。
        # 比较旧值避免每次 prepare 都写库（缓存命中路径 secret 未变）。
        if secret != (signing_profile.get("secret_data") or {}):
            try:
                await ios_store.update_signing_profile_secret(profile_id, secret)
            except Exception:  # noqa: BLE001 — 回写失败不阻塞本次派发
                import logging

                logging.getLogger(__name__).warning(
                    "[ios-wda] apple_id secret write-back failed (profile=%s)",
                    profile_id,
                    exc_info=True,
                )

    return {"kind": "p12", "secret_data": material}, final_id


# ── WDA Job 调度 ──────────────────────────────────────────────────────────────

# job 终态错误历史的上限（与对账侧 ios.error_history 共用一个列表）。
_WDA_ERROR_HISTORY_MAX = 20

# 内存快照（node_server 进程内）丢失后，落库的 running 记录再等多久没有真实
# 终态就判 ``job_tracking_lost`` 失败收尾。真实 WDA job 分钟级完成，1h 足够宽。
_JOB_LOST_AFTER_SECONDS = 3600


async def _record_terminal_job_snapshot(resource_id: int, snapshot: dict) -> None:
    """把 job 快照的**终态**（尤其失败）落进设备行，让错误持久可查。

    背景：job 快照只活在 node_server 内存（重启即 404），前端轮询拿到失败
    一闪而过；设备轴对 installed=true 的启动失败又故意不落 failed。两次叠加
    = 用户看不到任何错误记录。这里在轮询端点拿到终态时按 job_id 幂等落库：

    - 失败 → 追加进 ``ios.error_history``（带 job_id/action/error_code/message）；
    - 完成 → 只更新 ``ios.last_job``（成功不进错误历史）；
    - running/未知状态 → 不碰库（轮询每 3s 一次，正常路径零开销）。
    """
    if not isinstance(snapshot, dict):
        return
    status = str(snapshot.get("status") or "")
    if status not in ("completed", "failed"):
        return
    import builtin_tool_store as store

    job_id = str(snapshot.get("job_id") or "")
    error_code = str(snapshot.get("error_code") or "")
    message = str(snapshot.get("message") or "")[:2000]
    completed_at = str(snapshot.get("completed_at") or snapshot.get("updated_at") or "")
    action = str(snapshot.get("action") or "")
    try:
        row = await store.get_resource(int(resource_id), owner_user_id=None)
    except Exception:  # noqa: BLE001 — 记录失败不影响轮询本身
        return
    if not row:
        return
    ios_block = dict(row.get("ios") or {})
    last_job = ios_block.get("last_job") if isinstance(ios_block.get("last_job"), dict) else {}
    history = ios_block.get("error_history") if isinstance(ios_block.get("error_history"), list) else []
    if status == "failed":
        # 幂等：同一个 job 的失败只记一条（前端/对账都会轮询，别重复）。只看
        # error_history：last_job 会被**更新的** job 覆盖，拿它判重会把旧 job 的
        # 失败重新插一遍。
        already = any(isinstance(e, dict) and e.get("job_id") == job_id for e in history)
        if not already:
            history.insert(0, {
                "time": completed_at or "",
                "error": (message or error_code)[:500],
                "error_code": error_code,
                "action": action,
                "job_id": job_id,
                "source": "job",
            })
            history = history[:_WDA_ERROR_HISTORY_MAX]
        # 「未信任开发者证书」拒绝启动：进「等待信任」态（与对账侧同一判定）。
        # 节点 device-control 循环每 ≤30s 自行重试拉起，用户信任后自然成功；
        # 对账看到非信任错误/READY 会自动清 wda_waiting。
        from .ios_device_reconcile import is_trust_required_error

        if is_trust_required_error(message or error_code):
            ios_block["wda_waiting"] = "trust_cert"
            ios_block.pop("wda_waiting_next_try", None)
    elif last_job.get("job_id") == job_id and last_job.get("status") == status:
        return  # 已记录过这个完成态，别每 3s 重写
    if status == "completed" and ios_block.get("wda_waiting") == "trust_cert":
        # 信任后启动成功：自动清等待标记。
        ios_block.pop("wda_waiting", None)
        ios_block.pop("wda_waiting_next_try", None)
    ios_block["last_job"] = {
        "job_id": job_id,
        "action": action,
        "status": status,
        "error_code": error_code,
        "message": message,
        "stage_reached": str(snapshot.get("stage_reached") or snapshot.get("stage") or ""),
        # 快照丢失后的兜底轮询（_persisted_job_snapshot）要能重建 profile 到期
        # 时间，_sync_completed_result 也能靠它跨重启回写。
        "profile_expires_at": str(snapshot.get("profile_expires_at") or ""),
        "at": completed_at,
    }
    ios_block["error_history"] = history
    try:
        await store.update_resource(int(resource_id), {"ios": ios_block})
    except Exception:  # noqa: BLE001 — 落库失败不影响轮询（快照还在，下次再试）
        logger.warning("[ios-wda] persist terminal job snapshot failed (resource={})", resource_id)


async def _persist_running_job(resource_id: int, job_id: str, action: str) -> None:
    """派发成功即落一条 running 的 ``ios.last_job``（best-effort）。

    这是快照丢失兜底的**地基**：node_server 重启/节点重连后内存快照没了，
    轮询端点靠这条落库记录识别 job（谁派发、什么动作、派发多久了），而不是
    干巴巴 404。派发到落库之间若有间隙，兜底会把间隙内的轮询当成 404——
    前端本来就把 404 当「job 已终结」处理，安全。
    """
    import builtin_tool_store as store

    try:
        row = await store.get_resource(int(resource_id), owner_user_id=None)
    except Exception:  # noqa: BLE001
        return
    if not row:
        return
    ios_block = dict(row.get("ios") or {})
    existing = ios_block.get("last_job") if isinstance(ios_block.get("last_job"), dict) else {}
    if existing.get("job_id") == job_id and existing.get("status") in ("completed", "failed"):
        return  # 极端竞速：终态轮询先落库了，别用运行态盖掉
    ios_block["last_job"] = {
        "job_id": job_id,
        "action": action,
        "status": "running",
        "error_code": "",
        "message": "",
        "stage_reached": "",
        "profile_expires_at": "",
        "at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        await store.update_resource(int(resource_id), {"ios": ios_block})
    except Exception:  # noqa: BLE001 — 落库失败不阻塞派发主流程
        logger.warning("[ios-wda] persist running job failed (resource={})", resource_id)


def _persisted_job_snapshot(last_job: dict, ios_info: dict) -> dict | None:
    """从落库的 ``ios.last_job`` 重建一个轮询端点形状的快照。

    node_server 内存快照丢了（重启/节点重连），真实状态拿不到——按可信度递减
    重建：

    1. ``last_job.status`` 已是终态（丢快照前有轮询见过真实终态并落库）→ 原样
       重建，这是最权威的；
    2. running 记录 + ``wda_state`` READY（设备轴真相源：node 侧 job 执行不随
       node_server 重启死，做成了 inventory 就会变 READY）→ 判完成；
    3. running 记录超 ``_JOB_LOST_AFTER_SECONDS`` 还没有真实终态 → 判
       ``job_tracking_lost`` 失败收尾，不让前端无限轮询；
    4. 其余（还在宽限期内）→ 按 running 返回，等真实状态跟上。

    返回 None 表示库里没有可信信息（调用方如实 404）。
    """
    job_id = str(last_job.get("job_id") or "")
    action = str(last_job.get("action") or "")
    dispatched_at = str(last_job.get("at") or "")
    status = str(last_job.get("status") or "")

    def _snap(**overrides) -> dict:
        base = {
            "job_id": job_id,
            "action": action,
            "status": "running",
            "stage": "unknown",
            "percent": 0,
            "message": "job 进度快照暂不可用（服务端或节点重启过）",
            "stage_reached": str(last_job.get("stage_reached") or ""),
            "retryable": False,
            "error_code": "",
            "profile_expires_at": str(last_job.get("profile_expires_at")
                                      or ios_info.get("wda_profile_expires_at") or ""),
            "created_at": dispatched_at,
            "updated_at": "",
            "completed_at": "",
            "events": [],
            "snapshot_lost": True,
        }
        base.update(overrides)
        return base

    # 1) 丢失前已见过的真实终态：最权威，直接重建
    if status in ("completed", "failed"):
        return _snap(
            status=status,
            stage="",
            percent=100 if status == "completed" else 0,
            message=str(last_job.get("message") or ""),
            retryable=False,
            error_code=str(last_job.get("error_code") or ""),
        )

    # 2~4) running 记录（派发时落的），靠设备轴 + 派发时长判定
    wda_state = str(ios_info.get("wda_state") or "").strip().upper()
    if wda_state.startswith("IOS_WDA_STATE_"):
        wda_state = wda_state[len("IOS_WDA_STATE_"):]
    if wda_state == "READY":
        # node 侧 job 执行不随 node_server 重启死：做成了 inventory 就会 READY
        return _snap(
            status="completed",
            stage="",
            percent=100,
            message="job 快照已丢失，按设备当前状态（WDA 就绪）判定为完成",
        )
    age_seconds = 0.0
    try:
        dispatched = datetime.fromisoformat(dispatched_at.replace("Z", "+00:00"))
        if dispatched.tzinfo is None:
            dispatched = dispatched.replace(tzinfo=timezone.utc)
        age_seconds = (datetime.now(timezone.utc) - dispatched).total_seconds()
    except ValueError:
        # 派发时刻解析不了——按「早就过期」处理，别把丢失的 job 当 running
        age_seconds = _JOB_LOST_AFTER_SECONDS + 1
    if age_seconds > _JOB_LOST_AFTER_SECONDS:
        return _snap(
            status="failed",
            stage="",
            message="job 追踪记录已丢失（服务端或节点重启过），无法确认结果；设备未就绪请重新初始化",
            retryable=True,
            error_code="job_tracking_lost",
        )
    return _snap()  # 宽限期内：按 running 返回

@router.post("/devices/{resource_id}/wda/prepare")
async def prepare_wda(resource_id: int, body: WdaJobRequest, user: User = Depends(get_current_user)) -> dict:
    """发起 WDA 准备 job：从市场解析 ipa → 下载 → 签名 → 安装 → 启动。

    前置检查按「用户能自己解决的动作」分层拦截：
    - 设备绑定/在线 → 400/409（必须现场处理）；
    - **开发者模式未开** → 不派发必然失败的 job，落 ``ios.wda_waiting=
      "developer_mode"`` 并返回 ``status="waiting_for_developer_mode"``。前端
      进入「等待用户完成」界面，对账循环 30s 轮询，用户开好后自动续跑
      （见 ``resume_waiting_prepare``）。
    """
    device = await _owned_device(resource_id, user)
    # get_resource 返回的是 _resource_value **扁平化**后的 DTO：data JSONB 的键
    # 直接铺在顶层，没有 "data" 这一层。此前读 device["data"] 恒为 {}，导致
    # ios_info/node_id/udid/device_id 全 None → 每个 WDA 端点都 400
    # 「设备缺少 iOS 节点绑定信息」。
    data = device
    ios_info = data.get("ios") or {}
    node_id = ios_info.get("node_id")
    udid = ios_info.get("udid")
    device_id = data.get("device_id")

    if not node_id or not udid or not device_id:
        raise HTTPException(status_code=400, detail="设备缺少 iOS 节点绑定信息")

    # 在线门禁：设备离线就不派发。初始化需要手机插着且被 usbmuxd 识别，离线时
    # 派发只会让 job 在流水线深处以 device_not_present 失败——在入口拦住并说清楚。
    from .routes_builtin_tools import _ensure_ios_device_online

    await _ensure_ios_device_online(ios_info, action="初始化")

    # 开发者模式门禁：iOS 16+ 上开发签名 app 可以**安装**但启动即被系统杀掉，
    # 表现为 runner health 端口 reset、90s 超时（wda_unreachable），用户完全
    # 看不出该做什么。检测到未开启就不派发，进入等待用户完成的态。
    #
    # 实时探测（3s 预算）在手机锁屏/重启中会超时返回「未知」，光信它会放行
    # 必然失败的 job（线上 05:58 的 launch_refused 正是这条缝漏出去的）。
    # 实时未知时用落库的 inventory 值兜底（设备自报、持久；False 是实测过
    # 的真值，不是缺省）。
    dev_mode = await ios_developer_mode_enabled(str(node_id), str(udid))
    if dev_mode is None and ios_info.get("developer_mode_enabled") is False:
        dev_mode = False
    if dev_mode is False:
        await _set_wda_waiting(resource_id, ios_info, "developer_mode")
        return {
            "status": "waiting_for_developer_mode",
            "job_id": None,
            "detail": "手机未开启开发者模式：设置 → 隐私与安全性 → 开发者模式，开启并重启手机后会自动继续初始化。",
        }
    # 已开启（或旧节点不可知）：清掉残留的等待标记再派发。
    if (ios_info or {}).get("wda_waiting"):
        await _set_wda_waiting(resource_id, ios_info, None)
        ios_info = {k: v for k, v in ios_info.items() if not str(k).startswith("wda_waiting")}

    result = await _dispatch_prepare(
        resource_id=resource_id,
        user_id=str(user.id),
        ios_info=ios_info,
        device_id=str(device_id or ""),
        signing_profile_id=body.signing_profile_id,
        wda_bundle_id=body.wda_bundle_id,
        xctest_config_name=body.xctest_config_name,
    )
    return {**result, "status": "accepted"}


@router.post("/devices/{resource_id}/wda/renew")
async def renew_wda(resource_id: int, body: WdaJobRequest, user: User = Depends(get_current_user)) -> dict:
    """发起 WDA 续期 job：重新下载市场产物 → 用签名配置重签 → 重装 → 验证。

    renew 与 prepare 走同一条产物解析路径（节点不留存上次产物，artifact=None
    会在节点侧 artifact_missing 即停）。签名配置未显式传时回退到 prepare 时
    落库的绑定（自动续签依赖此路径）。
    """
    import uuid
    from .node_client import get_node_client, NodeServerUnavailable, RPCError

    device = await _owned_device(resource_id, user)
    # get_resource 返回的是 _resource_value **扁平化**后的 DTO：data JSONB 的键
    # 直接铺在顶层，没有 "data" 这一层。此前读 device["data"] 恒为 {}，导致
    # ios_info/node_id/udid/device_id 全 None → 每个 WDA 端点都 400
    # 「设备缺少 iOS 节点绑定信息」。
    data = device
    ios_info = data.get("ios") or {}
    node_id = ios_info.get("node_id")
    udid = ios_info.get("udid")
    device_id = data.get("device_id")

    if not node_id or not udid or not device_id:
        raise HTTPException(status_code=400, detail="设备缺少节点绑定信息")

    # 在线门禁：离线设备不派发（同 prepare）。
    from .routes_builtin_tools import _ensure_ios_device_online

    await _ensure_ios_device_online(ios_info, action="续期")

    # 开发者模式门禁（同 prepare 的理由）：renew 也要启动 runner 做健康验证。
    # 手动动作不做「等待用户完成」流——412 说清楚，用户开好再点即可。
    if await ios_developer_mode_enabled(str(node_id), str(udid)) is False:
        raise HTTPException(
            status_code=412,
            detail="手机未开启开发者模式（设置 → 隐私与安全性 → 开发者模式），开启并重启手机后再试。",
        )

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

    signing_profile, wda_bundle_id = await _materialize_apple_id(
        signing_profile,
        owner_user_id=str(user.id),
        udid=udid,
        wda_bundle_id=wda_bundle_id,
    )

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
    except NodeServerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RPCError as exc:
        if exc.code == "failed_precondition":
            raise HTTPException(status_code=412, detail=exc.message) from exc
        if exc.code == "deadline_exceeded":
            raise HTTPException(status_code=504, detail=exc.message) from exc
        raise HTTPException(status_code=500, detail=exc.message) from exc

    await _persist_running_job(resource_id, job_id, "renew")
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
    from .node_client import get_node_client, NodeServerUnavailable, RPCError

    device = await _owned_device(resource_id, user)
    # get_resource 返回的是 _resource_value **扁平化**后的 DTO：data JSONB 的键
    # 直接铺在顶层，没有 "data" 这一层。此前读 device["data"] 恒为 {}，导致
    # ios_info/node_id/udid/device_id 全 None → 每个 WDA 端点都 400
    # 「设备缺少 iOS 节点绑定信息」。
    data = device
    ios_info = data.get("ios") or {}
    node_id = ios_info.get("node_id")
    udid = ios_info.get("udid")
    device_id = data.get("device_id")

    if not node_id or not udid or not device_id:
        raise HTTPException(status_code=400, detail="设备缺少节点绑定信息")

    # 在线门禁：离线设备不派发（同 prepare）。
    from .routes_builtin_tools import _ensure_ios_device_online

    await _ensure_ios_device_online(ios_info, action="重装")

    # 开发者模式门禁（同 renew）。
    if await ios_developer_mode_enabled(str(node_id), str(udid)) is False:
        raise HTTPException(
            status_code=412,
            detail="手机未开启开发者模式（设置 → 隐私与安全性 → 开发者模式），开启并重启手机后再试。",
        )

    signing_profile = await _resolve_signing_profile(
        body.signing_profile_id,
        str(user.id),
        fallback_binding_id=ios_info.get("signing_profile_id"),
    )
    artifact = await _resolve_market_wda_asset()

    job_id = f"wda-{resource_id}-{uuid.uuid4().hex[:8]}"

    wda_bundle_id = _resolve_wda_bundle_id(body.wda_bundle_id, ios_info)

    signing_profile, wda_bundle_id = await _materialize_apple_id(
        signing_profile,
        owner_user_id=str(user.id),
        udid=udid,
        wda_bundle_id=wda_bundle_id,
    )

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
    except NodeServerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RPCError as exc:
        if exc.code == "failed_precondition":
            raise HTTPException(status_code=412, detail=exc.message) from exc
        if exc.code == "deadline_exceeded":
            raise HTTPException(status_code=504, detail=exc.message) from exc
        raise HTTPException(status_code=500, detail=exc.message) from exc

    await _persist_running_job(resource_id, job_id, "reinstall")
    return {
        "job_id": job_id,
        "device_id": device_id,
        "action": "reinstall",
        "status": "accepted",
    }


@router.get("/devices/{resource_id}/wda/jobs/{job_id}")
async def get_wda_job_status(resource_id: int, job_id: str, user: User = Depends(get_current_user)) -> dict:
    """查询 WDA job 状态（轮询端点）。"""
    from .node_client import get_node_client, NodeServerUnavailable, RPCError

    device = await _owned_device(resource_id, user)
    # get_resource 返回的是 _resource_value **扁平化**后的 DTO：data JSONB 的键
    # 直接铺在顶层，没有 "data" 这一层。此前读 device["data"] 恒为 {}，导致
    # ios_info/node_id/udid/device_id 全 None → 每个 WDA 端点都 400
    # 「设备缺少 iOS 节点绑定信息」。
    data = device
    ios_info = data.get("ios") or {}
    node_id = ios_info.get("node_id")

    if not node_id:
        raise HTTPException(status_code=400, detail="设备缺少节点绑定信息")

    client = get_node_client()
    try:
        snapshot = await client.get_ios_wda_job_status(node_id, job_id)
        # 终态（completed/failed）幂等落库：错误历史只有这里能拿到 job 级的
        # error_code/message（对账侧只有设备轴 last_error），且不依赖页面存活。
        await _record_terminal_job_snapshot(resource_id, snapshot)
        return snapshot
    except NodeServerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RPCError as exc:
        # 内存快照丢了（node_server 重启/节点断线重连）≠ job 不存在。派发时
        # 已把 job 落进 ios.last_job，这里兜底重建：终态直接返回；running 靠
        # 设备轴/派发时长判定——不兜底的话，自动续签轮询（last_renew_job_id
        # 永久落库）会每 5s 一条 404 无限刷。没有落库记录才如实 404。
        if exc.code in ("not_found", "failed_precondition"):
            last_job = ios_info.get("last_job") if isinstance(ios_info.get("last_job"), dict) else {}
            if str(last_job.get("job_id") or "") == str(job_id):
                fallback = _persisted_job_snapshot(last_job, ios_info)
                if fallback is not None:
                    await _record_terminal_job_snapshot(resource_id, fallback)
                    return fallback
        if exc.code == "not_found":
            raise HTTPException(status_code=404, detail=exc.message) from exc
        if exc.code == "failed_precondition":
            raise HTTPException(status_code=412, detail=exc.message) from exc
        raise HTTPException(status_code=500, detail=exc.message) from exc


@router.post("/devices/{resource_id}/wda/jobs/{job_id}/cancel")
async def cancel_wda_job(resource_id: int, job_id: str, user: User = Depends(get_current_user)) -> dict:
    """取消运行中的 WDA job。"""
    from .node_client import get_node_client, NodeServerUnavailable, RPCError

    device = await _owned_device(resource_id, user)
    # get_resource 返回的是 _resource_value **扁平化**后的 DTO：data JSONB 的键
    # 直接铺在顶层，没有 "data" 这一层。此前读 device["data"] 恒为 {}，导致
    # ios_info/node_id/udid/device_id 全 None → 每个 WDA 端点都 400
    # 「设备缺少 iOS 节点绑定信息」。
    data = device
    ios_info = data.get("ios") or {}
    node_id = ios_info.get("node_id")

    if not node_id:
        raise HTTPException(status_code=400, detail="设备缺少节点绑定信息")

    client = get_node_client()
    try:
        result = await client.ios_cancel_wda_job(node_id, job_id)
        return result
    except NodeServerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RPCError as exc:
        if exc.code == "failed_precondition":
            raise HTTPException(status_code=412, detail=exc.message) from exc
        raise HTTPException(status_code=500, detail=exc.message) from exc

