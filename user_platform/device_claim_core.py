"""设备认领核心：HTTP 路由与自动认领循环共用的无 HTTP 依赖实现。

为什么要有这一层：
- 手动认领（HTTP 路由）与自动认领（30s 循环）必须走**完全相同**的认领逻辑，
  否则两条路径的冲突检查、失败原因、幂等语义迟早漂移。
- 核心不依赖 FastAPI，路由只做「鉴权 → 锁 → 调核心 → 异常翻译成 HTTP 状态」。

生命周期里用到的 Redis 原语（认领锁 / 冷却）也在这里：锁让手动与自动互斥
（SET NX + token 校验删除）；冷却压制失败重试风暴。
"""
from __future__ import annotations

import asyncio
import secrets
import time
from typing import Any

import mcp_builtin.device_control.store as dc_store

from .node_client import NodeServerUnavailable, RPCError

# ── 时序常量 ──────────────────────────────────────────────────────────────────

#: iOS 认领等 inventory 落地的封顶。≈ 节点侧两个兑换候选 10s×2 + 上报延迟。
IOS_CLAIM_POLL_TIMEOUT = 22.0
IOS_CLAIM_POLL_INTERVAL = 0.5

#: 模拟器认领的轮询封顶：节点侧不写凭据（同步完成），只需一个短窗口让节点把
#: 拒绝/报错写进 last_error 上报，不必等满真机那 22s。

#: 认领锁 TTL：覆盖一次认领的最坏耗时（iOS 22s + 余量）。
CLAIM_LOCK_TTL_SECONDS = 120

#: 自动认领冷却。
CLAIM_COOLDOWN_SUCCESS_SECONDS = 60
CLAIM_COOLDOWN_FAILURE_SECONDS = 300


# ── 异常 ──────────────────────────────────────────────────────────────────────


class ClaimConflictError(Exception):
    """该设备已被（或正被）本平台认领。路由映射 409。"""


# ── Redis 原语（锁 / 冷却）───────────────────────────────────────────────────
#
# RedisJdbc 的前缀不对称：set/get/delete 是覆写方法（传**裸 key**，自动加前缀），
# eval/getdel 是原生方法（传**完整 key**）。下面两种 key 都按此口径处理。


def _bare(kind: str, key: str) -> str:
    return f"device_autoclaim:{kind}:{key}"


async def acquire_claim_lock(key: str, ttl: int = CLAIM_LOCK_TTL_SECONDS) -> str | None:
    """抢认领锁。返回锁 token（释放时校验）；``None`` = 被占（调用方跳过本轮）。

    Redis 不可用时返回 ``""``（放行）——认领本身紧接着要 mint 配对码，那里会
    显式失败并给出「Redis 不可用」，所以这里不必再挡一道。
    """
    redis = dc_store.get_redis()
    if redis is None:
        return ""
    token = secrets.token_hex(8)
    try:
        created = await redis.set(_bare("lock", key), token, nx=True, ex=ttl)
    except Exception:  # noqa: BLE001 — 锁故障不阻断认领（放宽，不放大）
        return ""
    return token if created else None


async def release_claim_lock(key: str, token: str) -> None:
    """按 token 校验后释放（防止误删别人续期的锁）。best-effort。"""
    if not token:
        return
    redis = dc_store.get_redis()
    if redis is None:
        return
    try:
        full = redis.get_key(_bare("lock", key))
        await redis.eval(
            "if redis.call('GET', KEYS[1]) == ARGV[1] then "
            "return redis.call('DEL', KEYS[1]) end return 0",
            keys=[full], args=[token],
        )
    except Exception:  # noqa: BLE001
        pass


async def set_cooldown(key: str, seconds: int) -> None:
    redis = dc_store.get_redis()
    if redis is None:
        return
    try:
        await redis.set(_bare("cool", key), "1", ex=max(1, int(seconds)))
    except Exception:  # noqa: BLE001
        pass


async def cooldown_active(key: str) -> bool:
    redis = dc_store.get_redis()
    if redis is None:
        return False
    try:
        return bool(await redis.get(_bare("cool", key)))
    except Exception:  # noqa: BLE001
        return False


# ── 节点归属 ─────────────────────────────────────────────────────────────────


async def resolve_node_owner_user_id(node_id: str) -> str | None:
    """节点的归属用户 id（自动认领的设备归他）。无归属返回 None。"""
    from .nodes_service import nodes_service

    return await nodes_service.node_owner_user_id(node_id)


async def resolve_owner_map(nodes: list[dict]) -> dict[str, str]:
    """批量解析节点归属：node_id → 用户 id（自动认领循环每轮一次）。

    NodeOwner 全表读一次；管理节点名下直拉的执行子机跟随 manager owner
    （与 user_can_use_node 的归属链同口径）。无归属节点不进结果。
    """
    from .models_team_admin import NodeOwner

    owners: dict[str, str] = {}
    try:
        for owner in await NodeOwner.all():
            owners[str(owner.node_id)] = str(owner.user_id)
    except Exception:  # noqa: BLE001 — 读不到归属就整轮跳过，绝不瞎猜
        return {}
    out: dict[str, str] = {}
    for node in nodes or []:
        nid = str(node.get("node_id") or "")
        if not nid:
            continue
        if nid in owners:
            out[nid] = owners[nid]
            continue
        if str(node.get("role") or "") != "execution":
            continue
        manager_id = str(node.get("manager_node_id") or "").strip()
        if manager_id and manager_id in owners:
            out[nid] = owners[manager_id]
    return out


# ── 共用小件 ─────────────────────────────────────────────────────────────────


async def _resync_builtin(name: str) -> None:
    from mcp_runtime.configuration import resync_builtin_service

    try:
        await resync_builtin_service(name)
    except Exception:  # noqa: BLE001
        from loguru import logger

        logger.warning("[device-claim] resync '{}' failed (data is persisted)", name)


def device_control_server_address() -> str:
    """节点给 App 传的服务地址；留空时 App 仍可手动输——不阻断。"""
    try:
        from user_platform.marketplace import config as mp_cfg

        return str(getattr(mp_cfg.settings, "public_base_url", "") or "")
    except Exception:  # noqa: BLE001
        return ""


async def ios_row_is_stale(res: dict, udid: str) -> bool:
    """该 iOS 资源行是否「节点侧已无认领」（可删行让本次认领继续）。

    **保守**：节点不可达 / 读清单失败 → False（宁可拦，不在拿不到真相时误删）。

    模拟器行恒不陈旧：节点侧认领模拟器不写凭据，``claimed`` 语义不适用（节点
    可能恒报 false）。按「已认领」处理，让重复认领走 409 而不是删行重建。
    """
    from .ios_device_reconcile import ios_block_is_simulator
    from .node_client import get_node_client

    ios_info = res.get("ios") if isinstance(res.get("ios"), dict) else {}
    if ios_block_is_simulator(ios_info):
        return False
    node_id = str(ios_info.get("node_id") or "").strip()
    if not node_id or not udid:
        return False
    try:
        inv = await get_node_client().get_ios_devices(node_id)
    except (NodeServerUnavailable, RPCError):
        return False
    for dev in (inv.get("devices") or []) if isinstance(inv, dict) else []:
        if str(dev.get("udid") or "").strip() == udid:
            return not bool(dev.get("claimed"))
    # 节点可达但清单里没有这台设备：行是陈旧的。
    return True


async def release_ios_claim(node_id: str, device_id: str, udid: str) -> tuple[bool, str | None]:
    """让宿主节点丢掉对这台 iPhone 的认领（删凭据 + devices.json 条目）。

    best-effort，**绝不抛**：返回 ``(released, error_message)``。
    """
    from .node_client import get_node_client

    if not node_id or not udid:
        return False, "设备缺少节点绑定信息"
    try:
        await get_node_client().ios_release_device(node_id, device_id, udid, delete_credential=True)
        return True, None
    except NodeServerUnavailable as exc:
        return False, str(exc) or "节点离线"
    except RPCError as exc:
        return False, getattr(exc, "message", None) or str(exc)


async def adopt_claimed_ios_resource(
    *, node_id: str, udid: str, owner_user_id: str, label: str
) -> int | None:
    """把节点刚认领的 iPhone 对应的资源行标记成 iOS，返回 resource_id。

    节点的 device_id（配对端点签发）与资源行的 device_id 同源，用它接上两边；
    补写 ``ios`` 块（udid/node_id/wda_state=missing）与 ``platform``。
    best-effort：认领本身已成功，补写失败只记日志。
    """
    import builtin_tool_store
    from loguru import logger

    from .node_client import get_node_client

    try:
        inv = await get_node_client().get_ios_devices(node_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[ios-claim] read inventory for adopt failed: {}", exc)
        return None

    target = next(
        (d for d in (inv.get("devices") or []) if str(d.get("udid") or "") == udid),
        None,
    )
    if target is None or not target.get("device_id"):
        logger.warning("[ios-claim] no inventory entry for udid {} on {}", udid, node_id)
        return None

    device_id = str(target["device_id"])
    rows = await builtin_tool_store.list_resources(
        owner_user_id=owner_user_id, resource_type="device"
    )
    row = next((r for r in rows if str(r.get("device_id") or "") == device_id), None)
    if row is None:
        logger.warning("[ios-claim] no resource row for device_id {}", device_id)
        return None

    ios_payload = dict(row.get("ios") or {})
    ios_payload.update({
        "udid": udid,
        "node_id": node_id,
        # missing = 已认领但还没初始化 WDA，设备卡片显示「待初始化」。
        "wda_state": ios_payload.get("wda_state") or "missing",
    })
    await builtin_tool_store.update_resource(
        int(row["id"]),
        {"ios": ios_payload, "platform": "ios", "name": label or row.get("name") or udid},
    )
    return int(row["id"])


# ── iOS 认领 ─────────────────────────────────────────────────────────────────


async def claim_android_device_core(
    client,
    node_id: str,
    serial: str,
    owner_user_id: str,
    label: str,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """认领一台 Android 设备。返回 ``{node_id, serial, device_id, resource_id,
    claim_pending, last_error}``。

    流程（与 iOS legacy 近似但有本质差异）：节点侧已完成「发现即装」（APK +
    tcpip 自主），这里只**发兑换码**：
      1. 铸一次性配对码，bind 随码携带 ``{node_id, serial}``；
      2. claim 帧下发 → 节点 ``am start --es code`` 拉起 App；
      3. App 兑换 → sse_gateway 的 bind 块**原子**落 adb 行；
      4. 轮询节点清单等 claimed/device_id 落地。
    """
    import builtin_tool_store

    from loguru import logger

    serial = (serial or "").strip()
    label = (label or "").strip()
    if not serial:
        raise ValueError("serial is required")

    if force:
        try:
            await client.android_release_device(node_id, "", serial, uninstall_apk=False)
        except (NodeServerUnavailable, RPCError):
            pass

    # 冲突检查：同 serial 的服务端行已存在 → 409（Android 没有节点侧凭据可查，
    # 行存在即视为已认领）。
    existing = await builtin_tool_store.list_resources(
        owner_user_id=None, resource_type="device"
    )
    for res in existing:
        adb_info = res.get("adb") or {}
        if str(adb_info.get("serial") or "") != serial:
            continue
        raise ClaimConflictError(f"设备 {serial} 已被认领")

    from mcp_builtin.device_control import store as dc_store

    minted_code, _ttl = await dc_store.mint_pairing_code_for_owner(
        str(owner_user_id), label, bind={"node_id": node_id, "serial": serial}
    )

    # 基线快照版本：等 claimed 落地（节点清单 revision 前进 + claimed=true）。
    try:
        pre = await client.get_android_devices(node_id)
        baseline_rev = int(pre.get("snapshot_revision") or 0)
    except (NodeServerUnavailable, RPCError):
        baseline_rev = None

    try:
        await client.android_claim_device(node_id, serial, label, minted_code)
    except (NodeServerUnavailable, RPCError):
        raise

    loop = asyncio.get_running_loop()
    deadline = loop.time() + IOS_CLAIM_POLL_TIMEOUT
    device_id = ""
    last_error = ""
    while True:
        try:
            inv = await client.get_android_devices(node_id)
        except (NodeServerUnavailable, RPCError) as exc:
            last_error = str(getattr(exc, "message", "") or exc)
            break
        dev = next(
            (d for d in (inv.get("devices") or []) if str(d.get("serial") or "") == serial),
            None,
        )
        if dev and dev.get("claimed") and dev.get("device_id"):
            device_id = str(dev["device_id"])
            break
        if dev and not dev.get("claimed") and str(dev.get("last_error") or "").strip():
            # 节点侧 am start / App 兑换失败：错误经清单回传。
            if (inv.get("snapshot_revision") or 0) > (baseline_rev or 0):
                last_error = str(dev.get("last_error") or "").strip()
                break
        if loop.time() >= deadline:
            break
        await asyncio.sleep(IOS_CLAIM_POLL_INTERVAL)

    resource_id = None
    if device_id:
        # 行由兑换端（sse_gateway bind）建成——这里按 adb.serial 找回来拿行 id。
        rows = await builtin_tool_store.list_resources(
            owner_user_id=None, resource_type="device"
        )
        for res in rows:
            adb_info = res.get("adb") or {}
            if str(adb_info.get("node_id") or "") == node_id and \
                    str(adb_info.get("serial") or "") == serial:
                resource_id = res.get("id")
                break
        if resource_id is not None:
            # 补身份块：兑换端已原子落 adb 块（node/serial/present/tcpip），
            # 这里只把 owner 可见的 platform 与 label 对齐。
            try:
                patch_adb = dict(next(
                    (r.get("adb") or {}) for r in rows if r.get("id") == resource_id
                ))
                patch_adb.setdefault("present", True)
                await builtin_tool_store.update_resource(
                    int(resource_id), {"platform": "android", "adb": patch_adb}
                )
            except Exception:  # noqa: BLE001 — 补写失败不影响认领结果
                logger.debug("[android-claim] post-claim patch skipped", exc_info=True)

    return {
        "node_id": node_id,
        "serial": serial,
        "device_id": device_id,
        "resource_id": resource_id,
        "claim_pending": not bool(device_id),
        "last_error": last_error,
    }


async def _node_supports_inline_ios_claim(client, node_id: str) -> bool:
    """节点是否支持 inline 认领凭据（广告 ``ios_claim_inline`` 能力标签）。

    只看这一份能力标签：不支持/查询失败一律走 legacy 配对码链路，旧节点行为
    完全不变。inline 与 legacy 绝不能混用——inline 先建行，legacy 的兑换端点
    也建行，同一 UDID 两条链路各建一行会出双行。
    """
    from loguru import logger

    try:
        for n in await client.list_nodes():
            if str(n.get("node_id") or "") != node_id:
                continue
            caps = n.get("capabilities") or {}
            return str(caps.get("ios_claim_inline") or "") == "true"
    except Exception as exc:  # noqa: BLE001 — 探测失败按不支持处理
        logger.warning("[ios-claim] inline-capability probe failed: {}", exc)
    return False


async def claim_ios_device_core(
    client,
    node_id: str,
    udid: str,
    owner_user_id: str,
    label: str,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """认领一台 iPhone。返回 ``{node_id, request_id, device_id, resource_id,
    claim_pending, last_error}``。

    抛：``ClaimConflictError``（409）/ ``ValueError``（400）/ ``RPCError`` /
    ``NodeServerUnavailable`` / ``dc_store.RedisUnavailableError``（503）。
    """
    import builtin_tool_store

    from loguru import logger

    udid = (udid or "").strip()
    label = (label or "").strip()
    if not udid:
        raise ValueError("udid is required")

    if force:
        # 孤儿修复：节点可能仍持认领（dev.claimed=true）。先 force-release 打回
        # 未认领；忽略失败——后面的认领会给出真正的错误。
        try:
            await client.ios_release_device(node_id, "", udid, delete_credential=True)
        except (NodeServerUnavailable, RPCError):
            pass

    # 冲突检查 + 自愈：同 UDID 的行若节点已无认领（脏状态），删行让本次继续。
    existing = await builtin_tool_store.list_resources(
        owner_user_id=None, resource_type="device"
    )
    for res in existing:
        ios_info = res.get("ios") or {}
        if ios_info.get("udid") != udid:
            continue
        if await ios_row_is_stale(res, udid):
            await release_ios_claim(
                str(ios_info.get("node_id") or "").strip(),
                str(res.get("device_id") or "").strip(),
                udid,
            )
            try:
                await builtin_tool_store.delete_resource(int(res["id"]))
                await _resync_builtin("device-control")
                logger.info(
                    "[ios-claim] deleted stale row id=%s udid=%s (node holds no claim)",
                    res.get("id"), udid,
                )
            except Exception as exc:  # noqa: BLE001 — 删失败保守 409
                raise ClaimConflictError(f"UDID {udid} 已被认领") from exc
            break
        raise ClaimConflictError(f"UDID {udid} 已被认领")

    # 基线（派发前）：快照版本与该 UDID 的既有错误态。「版本前进 + 有错误」才
    # 判定为本次兑换新落地的失败，避免旧 last_error 误报。
    #
    # 提前到凭据决策之前：模拟器判定（connection_type=SIMULATOR）与基线快照共用
    # 这一次 inventory 读，不额外发 RPC。
    try:
        pre = await client.get_ios_devices(node_id)
        baseline_rev = pre.get("snapshot_revision") or 0
        had_error_at_start = any(
            bool(d.get("last_error")) and str(d.get("udid") or "") == udid
            for d in (pre.get("devices") or [])
        )
    except (NodeServerUnavailable, RPCError):
        pre = None
        baseline_rev = None
        had_error_at_start = False

    pre_dev = next(
        (d for d in ((pre or {}).get("devices") or []) if str(d.get("udid") or "") == udid),
        None,
    )
    # 模拟器（CoreSimulator 实例）：节点侧认领时不写 device-control 凭据，服务端
    # 同样跳过凭据 mint——但仍要建资源行（resource_type=device，ios 元数据带
    # connection_type=simulator），否则设备无处可看、命令无处可发。
    simulator = pre_dev is not None and "SIMULATOR" in str(
        pre_dev.get("connection_type") or ""
    ).upper()

    # 凭据传输两选一：
    #   inline —— 服务端自己建 device 行 + token，经控制流下行帧直接下发。节点
    #     不兑换任何配对码、不发任何 HTTP、也不需要知道任何服务端地址（它只认
    #     自己配置的 server）。需要节点广告 ios_claim_inline 能力。
    #   legacy —— 铸一次性配对码，节点照 Android App 的协议 HTTP 兑换（旧节点）。
    # 模拟器不走任何特判分支：与真机同一条 inline 路径（mint token、建行、
    # 下发帧），唯一的差异是 iOS 元数据带 connection_type=simulator——节点侧
    # 据 Transport=simulator 把驱动路由到 simctl。服务端对它的全部认知就是
    # 「一台 WS 在线的 iOS 设备」。
    inline_claim = await _node_supports_inline_ios_claim(client, node_id)
    minted_code = ""
    inline_resource: dict[str, Any] | None = None
    inline_device_id = ""
    inline_token = ""
    if inline_claim:
        inline_resource, inline_device_id, inline_token = await builtin_tool_store.create_device(
            str(owner_user_id), label
        )
        # 建行即写 iOS 身份块：旧链路是兑换落地后由 adopt 补写，inline 没有那个
        # 窗口——不写的话行会落进 Android 桶（无 ios 块）。
        ios_payload = dict(inline_resource.get("ios") or {})
        ios_payload.update({"udid": udid, "node_id": node_id, "wda_state": "missing"})
        if simulator:
            # 双形态写入：小写裸名供前端直接比 "SIMULATOR"；对账合并时会被节点
            # inventory 的枚举名覆盖，两态都判得出模拟器。
            ios_payload["connection_type"] = "simulator"
        await builtin_tool_store.update_resource(
            int(inline_resource["id"]), {"platform": "ios", "ios": ios_payload}
        )
        # 让活着的 device-control driver 立刻接受新 token，否则节点连 WS 要被 403
        # 到下次配置重载（配对端点是靠 apply_config 做到的，这里等价）。
        await _resync_builtin("device-control")
        logger.info(
            "[ios-claim] inline credential minted row={} device_id={} udid={} simulator={}",
            inline_resource.get("id"), inline_device_id, udid, simulator,
        )
    else:
        minted_code, _ttl = await dc_store.mint_pairing_code_for_owner(str(owner_user_id), label)

    try:
        result = await client.ios_claim_device(
            node_id, udid, label, minted_code,
            device_id=inline_device_id, device_token=inline_token,
        )
    except (NodeServerUnavailable, RPCError):
        # 派发失败 = 帧根本没到节点：inline / simulator 预建的行立即回滚（模拟器
        # 节点侧同样没有任何东西需要释放）；legacy 没有预建行，无需处理。
        if inline_resource is not None:
            try:
                await builtin_tool_store.delete_resource(int(inline_resource["id"]))
                await _resync_builtin("device-control")
                logger.warning(
                    "[ios-claim] rolled back inline row id={} (dispatch failed)",
                    inline_resource.get("id"),
                )
            except Exception as exc:  # noqa: BLE001 — 留给 stale 自愈兜底
                logger.warning("[ios-claim] inline rollback delete failed: {}", exc)
        raise

    # 节点对 claim 帧立即 ack「受理」；兑换结果经 inventory 上报，这里轮询
    # registry 缓存等它落地（成功 claimed+device_id，失败 last_error）。
    loop = asyncio.get_running_loop()
    deadline = loop.time() + IOS_CLAIM_POLL_TIMEOUT
    # 模拟器与真机同一条认领路径（inline 凭据 + 节点起 WS），同一个轮询窗口。
    sim_deadline = None
    device_id = ""
    last_error = ""
    offline = False
    while True:
        try:
            inv = await client.get_ios_devices(node_id)
        except (NodeServerUnavailable, RPCError) as exc:
            offline = True
            last_error = str(getattr(exc, "message", "") or exc)
            break
        dev = next(
            (d for d in (inv.get("devices") or []) if str(d.get("udid") or "") == udid),
            None,
        )
        if dev and dev.get("claimed") and dev.get("device_id"):
            device_id = str(dev.get("device_id") or "")
            break
        if dev is None:
            # 清单里没有这台设备：认领必然失败（节点会报 not in inventory）。
            last_error = "设备不在宿主清单中（可能已被拔出，请重新扫描）"
            break
        if baseline_rev is None:
            baseline_rev = inv.get("snapshot_revision") or 0
            had_error_at_start = bool((dev or {}).get("last_error"))
        error_now = str((dev or {}).get("last_error") or "")
        revision_advanced = (inv.get("snapshot_revision") or 0) > baseline_rev
        if dev and not dev.get("claimed") and error_now and (
            not had_error_at_start or revision_advanced
        ):
            last_error = error_now
            break
        if loop.time() >= deadline:
            break
        await asyncio.sleep(IOS_CLAIM_POLL_INTERVAL)

    failed_detail = ""
    if offline:
        failed_detail = last_error or "节点在认领过程中离线"
    elif not device_id and last_error:
        failed_detail = last_error

    resource_id = None
    if device_id:
        resource_id = await adopt_claimed_ios_resource(
            node_id=node_id, udid=udid, owner_user_id=str(owner_user_id), label=label
        )

    if inline_resource is not None and not offline and failed_detail and not device_id:
        # inline 预建了行但节点明确报失败（非失联）：节点侧必然没有认领，先
        # 释放（保险）再删行回滚。失联的情况保留行——节点可能已经领了凭据，
        # 删行会造「节点已认领、服务端无行」的孤儿；stale 自愈循环会兜底。
        try:
            await release_ios_claim(node_id, inline_device_id, udid)
        except Exception as exc:  # noqa: BLE001 — 释放失败不阻断回滚
            logger.warning("[ios-claim] inline rollback release failed: {}", exc)
        try:
            await builtin_tool_store.delete_resource(int(inline_resource["id"]))
            await _resync_builtin("device-control")
            logger.warning(
                "[ios-claim] rolled back inline row id=%s udid=%s (claim failed: %s)",
                inline_resource.get("id"), udid, failed_detail,
            )
        except Exception as exc:  # noqa: BLE001 — 删行失败留给 stale 自愈
            logger.warning("[ios-claim] inline rollback delete failed: {}", exc)

    return {
        "node_id": node_id,
        "request_id": str(result.get("request_id") or ""),
        "device_id": device_id,
        "resource_id": resource_id,
        # pending = 节点仍在兑换中（还可能成功）；失败时前端展示 last_error。
        # 模拟器行已预建，resource_id 非空即落地（节点侧没有 device_id 可回）。
        "claim_pending": device_id == "" and failed_detail == "" and not (
            simulator and resource_id is not None
        ),
        "last_error": failed_detail,
    }
