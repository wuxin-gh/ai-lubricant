"""Android 设备自动扫描对账（服务端定时任务，30s 一轮）。

镜像 ``ios_device_reconcile.py`` 的对账语义，Android 版差异：

- 身份是 serial（adb 稳定身份），节点清单条目键 ``serial``；
- 「发现即装」在节点侧完成（apkjob 的 PROBE→INSTALL→LAUNCH→TCPIP 管线），
  本模块不派发任何安装 job——只把节点上报的 adb 状态归一落库；
- ``init_state:"tcpip_ready"`` 是旧兑换端落库词汇（sse_gateway bind），读入时
  映射为 INSTALLED（不改 sse_gateway——那是旧链路唯一活代码）；
- ``READY = INSTALLED ∧ app_online``：app_online 由本模块按设备 WS 实际在线
  情况记（device-control driver 的实时快照），app_adb_ready 来自 App 心跳。

## 铁律（与 iOS 相同）

- 节点清单里没有该 serial（拔线/扫不到）→ 保留行、标 ``present=false``，**绝不删行**；
- 节点清单里有该 serial 且 ``claimed=false`` → 删行（脏状态）。
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

#: 与 iOS 相同的建行窗口保护（兑换端建出的行 claimed 上报可能还在路上）。
RECENT_ROW_GRACE_SECONDS = 120

#: 对账周期。节点自报 15s 一轮，服务端 30s 读一次缓存即可。
RECONCILE_INTERVAL_SECONDS = 30

# Android 设备状态字段：以节点 inventory 为准（持久且随重连重放）。
ANDROID_INVENTORY_FIELDS = (
    "adb_state",
    "init_progress",
    "init_stage",
    "last_error",
    "present",
    "usb_present",
    "tcpip_enabled",
    "adb_connected",
    "tcpip_port",
    "wifi_ip",
    "apk_installed",
    "apk_version",
    "app_adb_ready",
    "model",
    "android_version",
    "name",
    # 模拟器关联：emulator=true 的设备是 AVD 实例；avd_name 是实例名（与
    # 模拟器管理面的 instance_id 同源），前端据此在设备卡上标「模拟器」。
    "emulator",
    "avd_name",
)

# proto adb_state（枚举 NAME）→ phase。deploying 覆盖 PREPARING /
# TCPIP_CONNECTING（初始化进行中）；FAILED→failed；其余 idle。
_ADB_PHASE = {
    "preparing": "deploying",
    "tcpip_connecting": "deploying",
    "failed": "failed",
}

# 旧兑换端词汇 → 新状态机。tcpip_ready 表示「装好 + tcpip 通」= INSTALLED。
_LEGACY_INIT_STATE = {
    "tcpip_ready": "ANDROID_ADB_STATE_INSTALLED",
}


def phase_from_adb_state(adb_state: object) -> str:
    """把 proto 的 adb_state 归一成 phase 之一（deploying/failed/其余 idle）。"""
    raw = str(adb_state or "").strip().upper()
    if raw.startswith("ANDROID_ADB_STATE_"):
        raw = raw[len("ANDROID_ADB_STATE_"):]
    return _ADB_PHASE.get(raw.lower(), "idle")


def normalize_legacy_init_state(adb_block: dict) -> None:
    """把旧 ``init_state`` 词汇折算成 adb_state（就地改，随后删掉旧键）。

    老行（sse_gateway 兑换端落库）只有 ``init_state:"tcpip_ready"``，没有
    adb_state。折算后与节点上报的新状态机同构，reconcile 的 30s 合并就能
    无缝接管。
    """
    legacy = str(adb_block.get("init_state") or "").strip().lower()
    if not legacy:
        return
    mapped = _LEGACY_INIT_STATE.get(legacy)
    if mapped and not str(adb_block.get("adb_state") or "").strip():
        adb_block["adb_state"] = mapped
    adb_block.pop("init_state", None)


def apply_inventory_to_adb_block(adb_block: dict, entry: dict) -> dict:
    """把节点清单条目里已知字段合并进 ``adb`` 块（就地改并返回）。

    - 空值不覆盖；``present``/``tcpip_enabled`` 等布尔是有效值，None 才跳过；
    - 归一化 ``phase`` / ``failed_reason`` 一次算好；
    - ``app_online`` 不由节点上报（节点看不见 App 的 WS）——由本模块按
      device-control driver 实时快照单独记；
    - 非空 last_error 记 ``error_history``（与 iOS 同款审计）。
    """
    for field in ANDROID_INVENTORY_FIELDS:
        if field not in entry:
            continue
        value = entry.get(field)
        if value is None:
            continue
        if field != "present" and field != "tcpip_enabled" and field != "adb_connected" \
                and field != "apk_installed" and field != "app_adb_ready" and value == "":
            continue
        adb_block[field] = value
    normalize_legacy_init_state(adb_block)
    state = phase_from_adb_state(adb_block.get("adb_state"))
    adb_block["phase"] = state
    adb_block["failed_reason"] = (
        str(adb_block.get("last_error") or "") if state == "failed" else None
    )
    _record_error_history(adb_block, adb_block)
    return adb_block


ANDROID_ERROR_HISTORY_MAX = 20


def _record_error_history(adb_block: dict, entry: dict) -> None:
    err = str(entry.get("last_error") or "").strip()
    if not err:
        return
    history = adb_block.get("error_history")
    if not isinstance(history, list):
        history = []
    if history and str(history[0].get("error") or "") == err:
        return
    history.insert(0, {
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "error": err[:500],
        "adb_state": str(entry.get("adb_state") or ""),
    })
    adb_block["error_history"] = history[:ANDROID_ERROR_HISTORY_MAX]


def _merge_android_device_info(existing: object, adb_block: dict, entry: dict) -> dict | None:
    """把 inventory 的机型/系统/序列号并进 ``device_info``（无变化返回 None）。"""
    info = dict(existing) if isinstance(existing, dict) else {}
    changed = False
    model = str(adb_block.get("model") or "").strip()
    if model and info.get("model") != model:
        info["model"] = model
        changed = True
    os_version = str(adb_block.get("android_version") or "").strip()
    if os_version and info.get("os_version") != os_version:
        info["os_version"] = os_version
        changed = True
    serial = str(adb_block.get("serial") or "").strip()
    if serial and info.get("serial_number") != serial:
        info["serial_number"] = serial
        changed = True
    if not info.get("platform"):
        info["platform"] = "android"
        changed = True
    return info if changed else None


def decide_reconcile(entry: dict | None) -> str:
    """纯函数：给定节点清单条目，决定怎么处置服务端行（与 iOS 同语义）。"""
    if entry is None:
        return "offline"
    if not entry.get("claimed"):
        return "delete"
    return "update"


def _index_inventory(devices: list[dict]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for d in devices or []:
        serial = str(d.get("serial") or "").strip()
        if serial:
            out[serial] = d
    return out


def _row_younger_than(row: dict, *, seconds: int) -> bool:
    raw = str(row.get("created_at") or "")
    if not raw:
        return False
    try:
        created = datetime.fromisoformat(raw)
    except ValueError:
        return False
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - created).total_seconds() < seconds


async def _device_control_online_map() -> dict[str, bool] | None:
    """device_id → WS 是否在线。来源是 device-control driver 的实时快照。

    MCP 拆分部署时连接在独立进程，本地 driver 为空——统一走 mcp_runtime_state
    （内嵌本地读 / 拆分 HTTP 拉）。

    **拿不到状态返回 None**（与「确实没有设备在线」的 {} 区分）：调用方据此跳过
    写 app_online，保留上一轮值。否则一次 MCP 进程重启/HTTP 抖动就会把所有设备
    持久化成 app_online=False（READY 轴全灭），要等下一轮才能恢复。
    """
    try:
        from mcp_runtime_state import device_online_ids
        ids = await device_online_ids()
    except Exception:  # noqa: BLE001 — driver 不可用时不阻塞对账
        return None
    if ids is None:
        return None
    return {str(d): True for d in ids}


async def reconcile_once(client) -> dict[str, int]:
    """跑一轮对账，返回 ``{"updated", "deleted", "offline", "skipped_nodes"}``。

    按行里 ``adb.node_id`` 分组（不遍历全平台节点），每节点读一次清单。
    """
    import builtin_tool_store

    resources = await builtin_tool_store.list_resources(
        owner_user_id=None, resource_type="device"
    )
    by_node: dict[str, list[dict]] = {}
    for r in resources or []:
        adb_block = r.get("adb") if isinstance(r.get("adb"), dict) else None
        if not adb_block:
            continue
        node_id = str(adb_block.get("node_id") or "").strip()
        if not node_id:
            continue
        by_node.setdefault(node_id, []).append(r)

    online_map = await _device_control_online_map()
    stats = {"updated": 0, "deleted": 0, "offline": 0, "skipped_nodes": 0}

    for node_id, rows in by_node.items():
        try:
            inv = await client.get_android_devices(node_id)
        except Exception as exc:  # noqa: BLE001 — 节点离线：整节点跳过
            logger.debug("[android-reconcile] inventory unavailable for %s: %s", node_id, exc)
            stats["skipped_nodes"] += 1
            continue
        entries = _index_inventory(inv.get("devices") if isinstance(inv, dict) else [])

        for row in rows:
            row_id = row.get("id")
            if row_id is None:
                continue
            adb_block = dict(row.get("adb") or {})
            serial = str(adb_block.get("serial") or "").strip()
            entry = entries.get(serial) if serial else None
            decision = decide_reconcile(entry)

            try:
                if decision == "delete":
                    if _row_younger_than(row, seconds=RECENT_ROW_GRACE_SECONDS):
                        stats["skipped_young"] = stats.get("skipped_young", 0) + 1
                        continue
                    # 脏状态：服务端有行、节点无认领。删行（与 iOS 同铁律）。
                    await builtin_tool_store.delete_resource(int(row_id))
                    stats["deleted"] += 1
                    logger.info(
                        "[android-reconcile] deleted stale row id=%s serial=%s (node has no claim)",
                        row_id, serial,
                    )
                elif decision == "update":
                    # 行身份字段随认领固化：节点报了 device_id 就落。
                    device_id = str((entry or {}).get("device_id") or "").strip()
                    if device_id:
                        adb_block["device_id"] = device_id
                        adb_block["claimed"] = True
                    # app_online 按 device-control WS 实际在线情况记（READY 轴）。
                    # online_map 为 None（MCP 状态拿不到）时跳过，保留上一轮值。
                    if adb_block.get("device_id") and online_map is not None:
                        adb_block["app_online"] = bool(
                            online_map.get(str(adb_block["device_id"]))
                        )
                    apply_inventory_to_adb_block(adb_block, entry or {})
                    patch: dict = {"adb": adb_block}
                    dev_info = _merge_android_device_info(
                        row.get("device_info"), adb_block, entry or {}
                    )
                    if dev_info is not None:
                        patch["device_info"] = dev_info
                    await builtin_tool_store.update_resource(int(row_id), patch)
                    stats["updated"] += 1
                else:  # offline
                    if adb_block.get("present") is not False:
                        adb_block["present"] = False
                        await builtin_tool_store.update_resource(int(row_id), {"adb": adb_block})
                    stats["offline"] += 1
            except Exception:  # noqa: BLE001 — 单行失败不影响其余
                logger.warning(
                    "[android-reconcile] row id=%s reconcile failed", row_id, exc_info=True
                )

    if stats["updated"] or stats["deleted"]:
        logger.info("[android-reconcile] round done: %s", stats)
    return stats


async def sync_loop() -> None:
    """后台循环：每 30s 一轮。"""
    from .config import settings

    if not settings.enabled:
        logger.info("[android-reconcile] user-platform disabled; scanner idle")
        return
    logger.info("[android-reconcile] scanner started (interval=%ds)", RECONCILE_INTERVAL_SECONDS)
    while True:
        try:
            await asyncio.sleep(RECONCILE_INTERVAL_SECONDS)
            from .node_client import get_node_client

            await reconcile_once(get_node_client())
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — 单轮异常绝不能让扫描器退出
            logger.exception("[android-reconcile] round failed; retry in 5s")
            await asyncio.sleep(5)
