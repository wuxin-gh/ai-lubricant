"""设备自动认领：节点上插着的 iOS / Android 设备被自动接入（30s 一轮）。

用户口径：「插上就进来」——设备发现即走认领流程（与手动认领**同一份实现**，
锁互斥）。

- iOS：节点持 inline 凭据认领（``claim_ios_device_core``）。
- Android：节点侧已「发现即装」（APK 安装 + tcpip 由节点自主完成），服务端
  认领只补**兑换码**——``claim_android_device_core`` 铸码 → 节点 ``am start``
  塞给 App → App 兑换时 sse_gateway bind 原子落 adb 行（2026-11 恢复 adb 链路）。

防护设计（详见 device_claim_core 的常量）：
- 候选 = 节点清单里 present 且未认领、服务端无对应行、无冷却/锁；
- 归属 = 节点的创建者（NodeOwner；管理节点子机跟随 manager owner）；
- iOS 不用 ``ios_mgmt`` 标签做门禁——标签是启动探测、负值粘性（同一理由见
  ``_require_online_ios_host``）；``GetIosDevices`` 是 registry 内存读，代价可忽略。
- 每轮限量（iOS/Android 各自全局），失败冷却。
"""
from __future__ import annotations

import asyncio
import logging

from . import device_claim_core as core

logger = logging.getLogger(__name__)

IOS_SCAN_INTERVAL_SECONDS = 30
IOS_MAX_CLAIMS_PER_ROUND = 5
ANDROID_SCAN_INTERVAL_SECONDS = 30
ANDROID_MAX_CLAIMS_PER_ROUND = 5

#: 「已认领但 App 失联」的重认领冷却。节点侧 `claimed` 只在 am start 成功时置位、
#: App 兑换失效/被清后永不复位，`android_candidates` 又要求 claimed=false 才发码，
#: 于是会让一台 App 已 4003/被清的设备永久卡死。这里对 claimed 但服务端看不到
#: App WS 的设备重发兑换码自愈（App 有同源有效凭据会忽略、无凭据则重新兑换，
#: create_device 按 serial 复用行只换 token，不会产生重复行）。600s 冷却把
#: 「把 App 拉到前台」的开销摊薄，也避免网络抖动时反复打扰。
ANDROID_RECLAIM_COOLDOWN_SECONDS = 600

#: 刚兑换/建行的行不参与重认领判定：凭据落地 → App WS 上线之间有秒级窗口，
#: 别把「正在连」误判成「失联」。
ANDROID_RECLAIM_GRACE_SECONDS = 120

#: 只对这些角色选宿主（management/passive 节点不接设备）。
_EXECUTION_ROLE = "execution"


def auto_claim_enabled() -> bool:
    try:
        from .config import settings

        return bool(getattr(settings, "device_auto_claim_enabled", True))
    except Exception:  # noqa: BLE001 — 配置不可读时保守关闭
        return False


def candidate_nodes(nodes: list[dict]) -> list[dict]:
    """纯函数：从全量节点行里挑可做自动认领宿主的节点。

    在线 + 执行角色。归属解析在下一步做（``resolve_owner_map`` 过滤）。
    """
    out: list[dict] = []
    for node in nodes or []:
        if not node.get("online"):
            continue
        if str(node.get("role") or "") != _EXECUTION_ROLE:
            continue
        if node.get("display_only"):
            continue
        out.append(node)
    return out


def ios_candidates(
    inventory: dict | None, known_udids: set[str], excluded: set[str]
) -> list[dict]:
    """纯函数：从一台节点的 iOS inventory 里挑可自动认领的设备。

    ``present && !claimed`` 且服务端无行、不在冷却集合。
    ``claimed`` 但无行的孤儿**跳过**——走手动「重新配对」。
    """
    out: list[dict] = []
    for dev in (inventory or {}).get("devices") or []:
        udid = str(dev.get("udid") or "").strip()
        if not udid:
            continue
        if not dev.get("present") or dev.get("claimed"):
            continue
        if udid in known_udids or udid in excluded:
            continue
        out.append(dev)
    return out


# ── 服务端已知资源索引 ────────────────────────────────────────────────────────


async def _known_ios_udids() -> set[str]:
    import builtin_tool_store

    rows = await builtin_tool_store.list_resources(
        owner_user_id=None, resource_type="device"
    )
    out: set[str] = set()
    for row in rows:
        ios = row.get("ios") if isinstance(row.get("ios"), dict) else {}
        udid = str(ios.get("udid") or "").strip()
        if udid:
            out.add(udid)
    return out


async def _known_android_serials() -> set[str]:
    import builtin_tool_store

    rows = await builtin_tool_store.list_resources(
        owner_user_id=None, resource_type="device"
    )
    out: set[str] = set()
    for row in rows:
        adb = row.get("adb") if isinstance(row.get("adb"), dict) else {}
        serial = str(adb.get("serial") or "").strip()
        if serial:
            out.add(serial)
    return out


async def _eligible(keys: list[str]) -> set[str]:
    """返回仍处于冷却期的 key 子集。"""
    blocked: set[str] = set()
    for key in keys:
        if await core.cooldown_active(key):
            blocked.add(key)
    return blocked


# ── iOS 循环 ─────────────────────────────────────────────────────────────────


async def ios_once() -> dict:
    """一轮 iOS 自动认领。返回统计（测试与日志用）。"""
    from .node_client import RPCError, NodeServerUnavailable, get_node_client

    client = get_node_client()
    try:
        nodes = await client.list_nodes()
    except (NodeServerUnavailable, RPCError) as exc:
        logger.debug("[auto-claim] node listing unavailable: %s", exc)
        return {"skipped": "control-plane"}

    owner_map = await core.resolve_owner_map(nodes)
    hosts = [n for n in candidate_nodes(nodes) if n.get("node_id") in owner_map]
    if not hosts:
        return {"claimed": 0, "hosts": 0}

    known = await _known_ios_udids()
    stats = {"claimed": 0, "failed": 0, "hosts": len(hosts)}
    for node in hosts:
        if stats["claimed"] >= IOS_MAX_CLAIMS_PER_ROUND:
            break
        node_id = str(node.get("node_id") or "")
        try:
            inventory = await client.get_ios_devices(node_id)
        except (NodeServerUnavailable, RPCError):
            continue
        candidates = ios_candidates(inventory, known, set())
        if not candidates:
            continue
        blocked = await _eligible([f"ios:{d['udid']}" for d in candidates])
        for dev in candidates:
            if stats["claimed"] + stats["failed"] >= IOS_MAX_CLAIMS_PER_ROUND:
                break
            udid = str(dev["udid"])
            key = f"ios:{udid}"
            if key in blocked:
                continue
            lock_token = await core.acquire_claim_lock(key)
            if lock_token is None:
                # 手动认领或另一轮正在处理这台设备。
                continue
            try:
                result = await core.claim_ios_device_core(
                    client,
                    node_id,
                    udid,
                    owner_map[node_id],
                    str(dev.get("name") or dev.get("model") or "iPhone"),
                )
                ok = bool(result.get("resource_id"))
                if ok:
                    stats["claimed"] += 1
                    await core.set_cooldown(key, core.CLAIM_COOLDOWN_SUCCESS_SECONDS)
                else:
                    stats["failed"] += 1
                    logger.info(
                        "[auto-claim] ios %s on %s pending/failed: %s",
                        udid, node_id, result.get("last_error") or "pending",
                    )
                    await core.set_cooldown(key, core.CLAIM_COOLDOWN_FAILURE_SECONDS)
                known.add(udid)
            except core.ClaimConflictError:
                # 已被（手动）认领——索引补上，不再反复尝试。
                known.add(udid)
                await core.set_cooldown(key, core.CLAIM_COOLDOWN_SUCCESS_SECONDS)
            except Exception as exc:  # noqa: BLE001 — 单台失败不中断整轮
                stats["failed"] += 1
                logger.warning("[auto-claim] ios %s on %s failed: %s", udid, node_id, exc)
                await core.set_cooldown(key, core.CLAIM_COOLDOWN_FAILURE_SECONDS)
            finally:
                await core.release_claim_lock(key, lock_token)
    if stats["claimed"] or stats["failed"]:
        logger.info(
            "[auto-claim] ios round: claimed=%(claimed)s failed=%(failed)s", stats
        )
    return stats


# ── 循环外壳（main.py 启动；仿 ios_device_reconcile 的循环形态）──────────────


async def ios_sync_loop() -> None:
    """每 30s 一轮 iOS 自动认领；异常不外抛，配置关闭时空转。"""
    while True:
        try:
            if auto_claim_enabled():
                await ios_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — 循环永不死
            logger.warning("[auto-claim] ios loop error: %s", exc)
        await asyncio.sleep(IOS_SCAN_INTERVAL_SECONDS)


# ── Android 循环 ─────────────────────────────────────────────────────────────


def android_candidates(
    inventory: dict | None, known_serials: set[str], excluded: set[str]
) -> list[dict]:
    """纯函数：从一台节点的 Android inventory 里挑可自动认领的设备。

    与 iOS 差异点：候选要求 **apk_installed**（初始化已完成，等兑换码）——
    还在装 APK 的设备轮到它装完自然进入下一轮候选。
    """
    out: list[dict] = []
    for dev in (inventory or {}).get("devices") or []:
        serial = str(dev.get("serial") or "").strip()
        if not serial:
            continue
        if not dev.get("present") or dev.get("claimed"):
            continue
        if not dev.get("apk_installed"):
            continue
        if serial in known_serials or serial in excluded:
            continue
        out.append(dev)
    return out


def android_reclaim_candidates(
    inventory: dict | None,
    row_device_ids: dict[str, str],
    online_map: dict[str, bool] | None,
    excluded: set[str],
) -> list[dict]:
    """纯函数：挑「节点仍报已认领、但服务端看不到 App WS」的设备用于重认领。

    正常路径（``android_candidates``）只认 ``claimed=false``；可一旦 App 的 token
    失效（4003，App 会自清凭据）或 App 被 pm clear，节点的 ``claimed`` 不会回到
    false，这台设备就永远进不了候选、永久离线。这里补上自愈：App 已装、present、
    claimed，但服务端 device-control 在线集里没有它的 device_id → 需要重新发码。

    ``row_device_ids`` 是 serial → 资源行 device_id（兑换时写入的协议标识）——
    节点 inventory 的 device_id 对 Android 恒为空，不能用作判定键。
    ``online_map`` 为 None 表示 driver 状态不可得（与「确实全离线」的 {} 区分），
    此时保守跳过，不盲目重发。
    """
    out: list[dict] = []
    for dev in (inventory or {}).get("devices") or []:
        serial = str(dev.get("serial") or "").strip()
        if not serial:
            continue
        if not dev.get("present") or not dev.get("claimed") or not dev.get("apk_installed"):
            continue
        if serial in excluded:
            continue
        device_id = row_device_ids.get(serial, "")
        if not device_id:
            continue  # 行里没有协议 device_id，无法判定在线与否，不动
        # 只有「明确在线」才跳过；online_map=None（状态拿不到）退化为候选，
        # 由 android_reclaim_once 的 600s 冷却限频。
        if online_map is not None and device_id in online_map:
            continue
        out.append(dev)
    return out


async def android_once() -> dict:
    """一轮 Android 自动认领：发兑换码（初始化由节点自主完成）。"""
    from .node_client import RPCError, NodeServerUnavailable, get_node_client

    client = get_node_client()
    try:
        nodes = await client.list_nodes()
    except (NodeServerUnavailable, RPCError) as exc:
        logger.debug("[auto-claim] node listing unavailable: %s", exc)
        return {"skipped": "control-plane"}

    owner_map = await core.resolve_owner_map(nodes)
    hosts = [n for n in candidate_nodes(nodes) if n.get("node_id") in owner_map]
    if not hosts:
        return {"claimed": 0, "hosts": 0}

    known = await _known_android_serials()
    stats = {"claimed": 0, "failed": 0, "hosts": len(hosts)}
    for node in hosts:
        if stats["claimed"] + stats["failed"] >= ANDROID_MAX_CLAIMS_PER_ROUND:
            break
        node_id = str(node.get("node_id") or "")
        try:
            inventory = await client.get_android_devices(node_id)
        except (NodeServerUnavailable, RPCError):
            continue
        candidates = android_candidates(inventory, known, set())
        if not candidates:
            continue
        blocked = await _eligible([f"adb:{d['serial']}" for d in candidates])
        for dev in candidates:
            if stats["claimed"] + stats["failed"] >= ANDROID_MAX_CLAIMS_PER_ROUND:
                break
            serial = str(dev["serial"])
            key = f"adb:{serial}"
            if key in blocked:
                continue
            lock_token = await core.acquire_claim_lock(key)
            if lock_token is None:
                continue
            try:
                result = await core.claim_android_device_core(
                    client,
                    node_id,
                    serial,
                    owner_map[node_id],
                    str(dev.get("name") or dev.get("model") or "Android"),
                )
                ok = bool(result.get("device_id"))
                if ok:
                    stats["claimed"] += 1
                    await core.set_cooldown(key, core.CLAIM_COOLDOWN_SUCCESS_SECONDS)
                else:
                    stats["failed"] += 1
                    logger.info(
                        "[auto-claim] android %s on %s pending/failed: %s",
                        serial, node_id, result.get("last_error") or "pending",
                    )
                    await core.set_cooldown(key, core.CLAIM_COOLDOWN_FAILURE_SECONDS)
                known.add(serial)
            except core.ClaimConflictError:
                known.add(serial)
                await core.set_cooldown(key, core.CLAIM_COOLDOWN_SUCCESS_SECONDS)
            except Exception as exc:  # noqa: BLE001 — 单台失败不中断整轮
                stats["failed"] += 1
                logger.warning("[auto-claim] android %s on %s failed: %s", serial, node_id, exc)
                await core.set_cooldown(key, core.CLAIM_COOLDOWN_FAILURE_SECONDS)
            finally:
                await core.release_claim_lock(key, lock_token)

    # ── 失联自愈：claimed 但 App WS 离线 → 重发兑换码让 App 重新配对 ──
    # App token 失效（收到 4003 会自清凭据）或被 pm clear 后，节点侧 claimed 停在
    # true、首配路径（要求 claimed=false）不再发码，设备会永久离线。重发一次兑换
    # 码即可自愈：App 无凭据则重新兑换（create_device 按 serial 复用行、只换
    # token，无重复行）；持有同源有效凭据的 App 会忽略新码，无害。
    try:
        heal = await android_reclaim_once(client, hosts, owner_map)
        stats["reclaimed"] = heal["reclaimed"]
        stats["reclaim_failed"] = heal["failed"]
    except Exception as exc:  # noqa: BLE001 — 自愈失败不影响首配轮
        logger.warning("[auto-claim] android reclaim round error: %s", exc)
    if stats["claimed"] or stats["failed"] or stats.get("reclaimed"):
        logger.info(
            "[auto-claim] android round: claimed=%(claimed)s failed=%(failed)s "
            "reclaimed=%(reclaimed)s", stats,
        )
    return stats


async def android_reclaim_once(client, hosts: list[dict], owner_map: dict) -> dict:
    """对「节点 claimed=true 但服务端看不到 App WS」的设备重发一次兑换码。

    只处理服务端已有资源行、且行有 protocol device_id 的设备；用 600s 冷却避免
    频繁把 App 拉到前台。

    在线快照拿不到（``online_map is None``，拆分部署下 device-sync 跨进程拉
    MCP runtime 失败是常态）时**不整轮跳过，而是退化为「按 600s 冷却一律重发」**：
    唯一代价是给一台其实已连上的设备多发一次码，而 App 持同源有效凭据会忽略它、
    码过期作废，无害；反过来若按 None 跳过，凭据丢失的设备就永远救不活（2026-11-28）。
    """
    import builtin_tool_store

    from .android_device_reconcile import _device_control_online_map

    online_map = await _device_control_online_map()
    # online_map 为 None 时，android_reclaim_candidates 会把任何「claimed 但无
    # 可判定在线」的设备都当作候选（见其 online_map=None 分支），由冷却限频。

    import time as _time

    rows = await builtin_tool_store.list_resources(
        owner_user_id=None, resource_type="device"
    )
    by_node: dict[str, list[dict]] = {}
    age_by_serial: dict[str, float] = {}
    now = _time.time()
    for row in rows:
        adb = row.get("adb") if isinstance(row.get("adb"), dict) else None
        if not adb:
            continue
        node_id = str(adb.get("node_id") or "").strip()
        serial = str(adb.get("serial") or "").strip()
        if not node_id or not serial:
            continue
        by_node.setdefault(node_id, []).append(row)
        checked = adb.get("last_checked")
        try:
            age_by_serial[serial] = now - float(checked) if checked else 0.0
        except (TypeError, ValueError):
            age_by_serial[serial] = 0.0

    stats = {"reclaimed": 0, "failed": 0}
    for node in hosts:
        if stats["reclaimed"] + stats["failed"] >= ANDROID_MAX_CLAIMS_PER_ROUND:
            break
        node_id = str(node.get("node_id") or "")
        node_rows = by_node.get(node_id) or []
        if not node_rows:
            continue
        try:
            inventory = await client.get_android_devices(node_id)
        except Exception:  # noqa: BLE001
            continue
        row_ids = {
            str((r.get("adb") or {}).get("serial") or ""): str(r.get("device_id") or "")
            for r in node_rows
        }
        # 只在最近检查过的行（last_checked 新鲜）上判定，避开刚兑换的窗口。
        excluded = {
            s for s, age in age_by_serial.items()
            if age < ANDROID_RECLAIM_GRACE_SECONDS
        }
        candidates = android_reclaim_candidates(inventory, row_ids, online_map, excluded)
        if not candidates:
            continue
        for dev in candidates:
            if stats["reclaimed"] + stats["failed"] >= ANDROID_MAX_CLAIMS_PER_ROUND:
                break
            serial = str(dev.get("serial") or "")
            owner = str(owner_map.get(node_id) or "").strip()
            if not owner:
                continue
            key = f"adb-reclaim:{serial}"
            if await core.cooldown_active(key):
                continue
            lock_token = await core.acquire_claim_lock(f"adb:{serial}")
            if lock_token is None:
                continue
            try:
                # 只铸码 + 派发：节点 am start 拉起 App，App 兑换 → sse_gateway
                # 的 create_device 按 serial 复用已有行、只换 token（不产生重复
                # 行）。这里不走 claim_android_device_core（它对已存在的行会
                # 抛 ClaimConflictError，正是我们要修的这种状态）。
                from mcp_builtin.device_control import store as dc_store

                label = str(dev.get("name") or dev.get("model") or "Android")
                minted_code, _ttl = await dc_store.mint_pairing_code_for_owner(
                    owner, label, bind={"node_id": node_id, "serial": serial},
                )
                await client.android_claim_device(node_id, serial, label, minted_code)
                stats["reclaimed"] += 1
                logger.info(
                    "[auto-claim] android reclaim %s on %s dispatched (app was offline)",
                    serial, node_id,
                )
            except Exception as exc:  # noqa: BLE001
                stats["failed"] += 1
                logger.warning("[auto-claim] android reclaim %s failed: %s", serial, exc)
            finally:
                await core.set_cooldown(key, ANDROID_RECLAIM_COOLDOWN_SECONDS)
                await core.release_claim_lock(f"adb:{serial}", lock_token)
    return stats


async def android_sync_loop() -> None:
    """每 30s 一轮 Android 自动认领；异常不外抛，配置关闭时空转。"""
    while True:
        try:
            if auto_claim_enabled():
                await android_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — 循环永不死
            logger.warning("[auto-claim] android loop error: %s", exc)
        await asyncio.sleep(ANDROID_SCAN_INTERVAL_SECONDS)
