"""iOS 设备自动扫描对账（服务端定时任务，30s 一轮）。

## 为什么需要它

「添加 iOS 设备」= ``POST /resources/ios-claims``（``routes_builtin_tools.claim_ios_device``）
**一次做两件事**：① 建服务端资源行；② 给宿主节点签发凭据（认领）。这两半会脱钩：

- 节点重启/换版本/被释放后，节点侧 ``devices.json`` + 凭据可能没了，但服务端行还在；
- 服务端行还在 → 再次添加撞 409「已被认领」，而设备又因为节点侧无认领永远显示「离线」
  （``_merge_ios_inventory`` 曾按 device_id 匹配，未认领时 device_id 为空 → 匹配不上）。

本模块每 30s 对每个有 iOS 设备的节点做一次对账，把两边收敛到一致。节点自身每 30s
也会自报一次清单（``manager.ReportInterval``），服务端读的是那份缓存清单。

## 铁律：只在「节点明确说未认领」时删行

对账有三种判定（见 :func:`decide_reconcile`）：

- 节点清单里有该 UDID 且 ``claimed=true`` → 更新字段（正常）。
- 节点清单里有该 UDID 但 ``claimed=false`` → **删行**（脏状态：服务端有行、节点无认领）。
- 节点清单里**没有**该 UDID（拔线/扫不到）→ 保留行、标 ``present=false``（离线）。

「扫不到」**绝不删行**——节点重启/抖动瞬间清单可能不全，误删会把好设备干掉。只有节点
**明确**回 ``claimed=false`` 才是「这半边的添加没了」，才收敛。
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

from .node_client import NodeClient, NodeServerUnavailable  # noqa: F401

#: 自动认领的建行窗口保护：兑换端建出的行，其 claimed=true 上报可能还在路上。
#: 创建后这么久以内的行绝不当「脏状态」删（删了设备就是孤儿，只能手动修复）。
RECENT_ROW_GRACE_SECONDS = 120

logger = logging.getLogger(__name__)

#: 对账周期。节点自报也是 30s，同频即可（插上手机 ≤30s 自动在线）。
RECONCILE_INTERVAL_SECONDS = 30

# iOS 设备状态字段：以**节点 inventory** 为准（设备自报，持久且随重连重放），
# 而不是易失的 job 快照。phase / renewal 归一后随行落库，服务端重启依然可见——
# 这正是「初始化后台化」的关键。
#
# present 是**在线轴**的唯一依据：节点能否通过 usbmuxd 枚举到这台手机（inventory
# 已合并 LAN）。刻意不用 device_control_online（守护 WS）判在线——守护要 WDA 装好
# 之后才起来，用它当门禁会让第一次初始化永远开始不了。
#
# connection_type（proto 枚举名 IOS_CONNECTION_TYPE_USB/_NETWORK/_SIMULATOR）
# 随行落库：卡片/详情徽标（USB/局域网/模拟器）读它，模拟器判定的对账豁免也读它。
IOS_INVENTORY_FIELDS = (
    "wda_state",
    "wda_progress",
    "wda_stage",
    "profile_expires_at",
    "last_error",
    "present",
    "model",
    "product_version",
    "name",
    "connection_type",
)

# proto wda_state → 统一状态字段。用户的模型是**正交轴**（2026-11 统一约定）：
#   online：        present（USB，节点 inventory 已合并 LAN）——本模块只落 present，
#                   在线轴归 /resources/devices 的服务端投影算。
#   control_ready： device-control WS 在线——driver 实时快照为唯一来源，本模块不写。
#   phase：         idle / deploying / failed
#   failed_reason： phase=failed 时的原因（节点 last_error）
#   renewal：       none / due / expired（iOS 专属；Android 恒 none）
# EXPIRED 不再归成任何「已初始化/失败」态：online 保持真实值、renewal="expired"、
# control_ready 由实际 WS 决定——到期只是续签角标，不是设备坏了。
_WDA_PHASE = {
    "preparing": "deploying",
    "failed": "failed",
}
_WDA_RENEWAL = {
    "renewal_due": "due",
    "expired": "expired",
}


def phase_from_wda_state(wda_state: object) -> str:
    """把 proto 的 wda_state 归一成 phase 之一（deploying/failed/其余 idle）。"""
    raw = str(wda_state or "").strip().upper()
    if raw.startswith("IOS_WDA_STATE_"):
        raw = raw[len("IOS_WDA_STATE_"):]
    return _WDA_PHASE.get(raw.lower(), "idle")


def renewal_from_wda_state(wda_state: object) -> str:
    """把 proto 的 wda_state 归一成 renewal 之一（due/expired/其余 none）。"""
    raw = str(wda_state or "").strip().upper()
    if raw.startswith("IOS_WDA_STATE_"):
        raw = raw[len("IOS_WDA_STATE_"):]
    return _WDA_RENEWAL.get(raw.lower(), "none")


# error_history 上限：只留最近 N 条（带时间戳），旧的自然挤掉。
IOS_ERROR_HISTORY_MAX = 20


def _record_error_history(ios_block: dict, entry: dict) -> None:
    """把节点上报的非空 ``last_error`` 记进 ``ios.error_history``（就地改）。

    背景（用户反复报的「错误提示出现一瞬间就没了」）：``last_error`` 是当前值，
    节点状态一变就被覆盖/清空，错误没有历史。这里在对账合并时把每次**变化**的
    错误落一条带时间戳的记录（持久化进 data JSONB），前端可以展示「最近错误」。

    - 与上一条相同的错误不重复记（对账 30s 一轮，同一错误会连报多次）；
    - last_error 为空（成功/清掉了）不记，但**不清历史**——历史是审计记录；
    - 上限 IOS_ERROR_HISTORY_MAX，新的在前（前端按序渲染即最新在上）。
    """
    err = str(entry.get("last_error") or "").strip()
    if not err:
        return
    history = ios_block.get("error_history")
    if not isinstance(history, list):
        history = []
    if history and str(history[0].get("error") or "") == err:
        return
    history.insert(0, {
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "error": err[:500],
        "wda_state": str(entry.get("wda_state") or ""),
    })
    ios_block["error_history"] = history[:IOS_ERROR_HISTORY_MAX]


def apply_inventory_to_ios_block(ios_block: dict, entry: dict) -> dict:
    """把节点清单条目里已知字段合并进 ``ios`` 块（就地改并返回）。

    - 空值不覆盖：节点刚重连、清单还没填全时，别把已知状态抹掉。
    - ``present`` 是 bool，``False`` 是**有效值**（手机被拔了），必须落下去，
      所以它单独判 None 而不是判 falsy。
    - 归一化 ``phase`` / ``failed_reason`` / ``renewal`` 一次算好给前端直接用；
      ``online`` / ``control_ready`` 由 /resources/devices 的服务端投影按实时
      快照统一算，本函数只落节点 inventory 自报字段。
    - 每次非空 ``last_error`` 都记进 ``error_history``（带时间戳，见
      :func:`_record_error_history`）——错误是历史不是瞬态。
    - 等待信任证书（runner 被 iOS 拒绝启动）时落 ``wda_waiting=trust_cert``：
      device-control 循环每 ≤30s 自行重试拉起，信任后下一次尝试成功、状态转
      READY，本函数看到后自动清掉等待标记（对账 30s 一轮，用户无感）。
    """
    entering_trust_wait = False
    for field in IOS_INVENTORY_FIELDS:
        if field not in entry:
            continue
        value = entry.get(field)
        if value is None:
            continue
        if field != "present" and value == "":
            continue
        ios_block[field] = value
    if "wda_state" in ios_block:
        state = phase_from_wda_state(ios_block.get("wda_state"))
        ios_block["phase"] = state
        ios_block["failed_reason"] = (
            str(ios_block.get("last_error") or "") if state == "failed" else None
        )
        ios_block["renewal"] = renewal_from_wda_state(ios_block.get("wda_state"))
        # 旧字段清理：不再对外写 init_state / control_ready / renewal_due。
        ios_block.pop("init_state", None)
        ios_block.pop("control_ready", None)
        ios_block.pop("renewal_due", None)
        # 本轮清单的**实时**错误（entry 优先，块内值兜底——块内可能是上轮旧值）。
        # 现网节点（≤2026-11-16）在 ok=true 路径会把 last_error 抹成空——「错误
        # 消失」不是问题解决的证据，绝不能据此清信任等待；唯一正面证据是 READY。
        current_error = entry.get("last_error")
        if current_error is None:
            current_error = ios_block.get("last_error")
        raw_state = str(ios_block.get("wda_state") or "").upper()
        is_ready = "READY" in raw_state
        if "INSTALLED" in raw_state and is_trust_required_error(current_error):
            # runner 已装但 iOS 拒绝启动（未信任开发者证书）：进「等待信任」态。
            # 取代先前可能的 developer_mode 等待（用户已完成那一步）。
            ios_block["wda_waiting"] = "trust_cert"
            ios_block.pop("wda_waiting_next_try", None)
        elif is_ready or (
            str(current_error or "").strip()
            and not is_trust_required_error(current_error)
        ):
            # 清等待的两种证据：① READY（信任后启动成功）；② 出现了**非空**且
            # 非信任类的新错误（问题变了，信任卡失去意义）。错误被抹成空/缺失
            # 不算——那只是节点把 last_error 清了的副作用。
            if ios_block.get("wda_waiting") == "trust_cert":
                ios_block.pop("wda_waiting", None)
                ios_block.pop("wda_waiting_next_try", None)
    _record_error_history(ios_block, ios_block)
    return ios_block


#: 「runner 被 iOS 拒绝启动」的错误特征：首次安装的开发签名 app 未在手机上
#: 信任开发者证书（设置 → 通用 → VPN与设备管理 → 信任）。XCTest 起不来时
#: appservice 拿不到 PID，就是这一族文案。
_TRUST_REQUIRED_MARKERS = (
    "could not get pid",
    "failed to get pid",
    "failed to launch app",
)


def is_trust_required_error(message: object) -> bool:
    """错误文案是否代表「需要在手机上信任开发者证书」。"""
    text = str(message or "").lower()
    return any(marker in text for marker in _TRUST_REQUIRED_MARKERS)


def _merge_ios_device_info(
    existing: object, ios_block: dict, entry: dict
) -> dict | None:
    """把 inventory 的机型/系统/序列号并进 ``device_info``，无变化返回 None。

    背景：iOS 的 device_info 只有 runner（device-control）连上后由驱动 register
    帧上报——控制通道没起来时卡片/详情上什么都没有。而节点 inventory 一直带着
    lockdown 枚举的 model/product_version，udid 就是序列号（iOS 硬件序列号=UDID，
    与 device-control 同口径）。这里只在有差异时落，避免 30s 一轮空写。
    """
    info = dict(existing) if isinstance(existing, dict) else {}
    changed = False
    model = str(ios_block.get("model") or "").strip()
    if model and info.get("model") != model:
        info["model"] = model
        changed = True
    os_version = str(ios_block.get("product_version") or "").strip()
    if os_version and info.get("os_version") != os_version:
        info["os_version"] = os_version
        changed = True
    udid = str(ios_block.get("udid") or "").strip()
    if udid and info.get("serial_number") != udid:
        info["serial_number"] = udid
        changed = True
    if not info.get("platform"):
        info["platform"] = "ios"
        changed = True
    return info if changed else None


def ios_block_is_simulator(ios_block: object) -> bool:
    """该 iOS 资源块是否为模拟器（CoreSimulator 实例，connection_type=SIMULATOR）。

    兼容三种落库形态：proto 枚举名（IOS_CONNECTION_TYPE_SIMULATOR，对账合并）、
    小写裸名（simulator，认领时手工写入）、原始 int（3，历史/异常数据）。
    """
    if not isinstance(ios_block, dict):
        return False
    raw = ios_block.get("connection_type")
    if isinstance(raw, int):
        return raw == 3  # IosConnectionType.IOS_CONNECTION_TYPE_SIMULATOR
    return "SIMULATOR" in str(raw or "").upper()


def decide_reconcile(entry: dict | None) -> str:
    """纯函数：给定节点清单里这台设备的条目，决定怎么处置服务端行。

    - ``None``（清单里没有：拔线/扫不到）→ ``"offline"``（保留行、标 present=false）。
    - 有且 ``claimed`` 为假 → ``"delete"``（脏状态：服务端有行、节点无认领）。
    - 有且 ``claimed`` 为真 → ``"update"``（正常，合并字段）。
    """
    if entry is None:
        return "offline"
    if not entry.get("claimed"):
        return "delete"
    return "update"


def _index_inventory(devices: list[dict]) -> dict[str, dict]:
    """节点清单 → {udid: entry}。udid 是稳定身份（认领与否都在）。"""
    out: dict[str, dict] = {}
    for d in devices or []:
        udid = str(d.get("udid") or "").strip()
        if udid:
            out[udid] = d
    return out


def _row_younger_than(row: dict, *, seconds: int) -> bool:
    """行创建时间距今是否不足 seconds（created_at 缺失/不可解析按「不保护」）。"""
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


async def reconcile_once(client: NodeClient) -> dict[str, int]:
    """跑一轮对账，返回 ``{"updated", "deleted", "offline", "skipped_nodes"}``。

    按行里出现过的 ``ios.node_id`` 分组（不遍历全平台节点），每节点读一次清单
    （避免 N+1）。节点不可达 → 整节点跳过（节点离线不代表设备没了，绝不因此删）。
    """
    import builtin_tool_store

    resources = await builtin_tool_store.list_resources(
        owner_user_id=None, resource_type="device"
    )
    # node_id -> [row]，只挑有 ios.node_id 的行。
    by_node: dict[str, list[dict]] = {}
    for r in resources or []:
        ios_block = r.get("ios") if isinstance(r.get("ios"), dict) else None
        if not ios_block:
            continue
        node_id = str(ios_block.get("node_id") or "").strip()
        if not node_id:
            continue
        by_node.setdefault(node_id, []).append(r)

    stats = {"updated": 0, "deleted": 0, "offline": 0, "skipped_nodes": 0}

    for node_id, rows in by_node.items():
        try:
            inv = await client.get_ios_devices(node_id)
        except Exception as exc:  # noqa: BLE001 — 节点离线/不可达：整节点跳过
            logger.debug("[ios-reconcile] inventory unavailable for %s: %s", node_id, exc)
            stats["skipped_nodes"] += 1
            continue
        entries = _index_inventory(inv.get("devices") if isinstance(inv, dict) else [])

        for row in rows:
            row_id = row.get("id")
            if row_id is None:
                continue
            ios_block = dict(row.get("ios") or {})
            udid = str(ios_block.get("udid") or "").strip()
            entry = entries.get(udid) if udid else None
            decision = decide_reconcile(entry)
            # 模拟器豁免：节点侧认领模拟器不写凭据（claimed 语义不适用——节点
            # 可能恒报 claimed=false），绝不按「节点明确未认领」删行； Shutdown
            # 后清不清单也由节点侧保证（present 语义由节点上报），这里排掉
            # delete 分支，按 update/offline 收敛即可。
            if decision == "delete" and ios_block_is_simulator(ios_block):
                decision = "update"

            try:
                if decision == "delete":
                    # 建行窗口保护：兑换端刚建出的行，其 claimed=true 上报可能还在
                    # 路上（自动认领把这段窗口放大到秒级）。年轻行不当脏状态删——
                    # 删了就是「claimed=true 无行」的孤儿，只能手动修复；留到下一
                    # 轮（≥2 分钟后）再判。
                    if _row_younger_than(row, seconds=RECENT_ROW_GRACE_SECONDS):
                        stats["skipped_young"] = stats.get("skipped_young", 0) + 1
                        continue
                    # 脏状态：服务端有行、节点无认领。删行让用户重新添加。
                    # 顺带通知节点释放（若有残留）——best-effort。
                    await _release_if_claimed(client, node_id, row, udid)
                    await builtin_tool_store.delete_resource(int(row_id))
                    stats["deleted"] += 1
                    logger.info(
                        "[ios-reconcile] deleted stale row id=%s udid=%s (node has no claim)",
                        row_id, udid,
                    )
                elif decision == "update":
                    apply_inventory_to_ios_block(ios_block, entry)
                    patch: dict = {"ios": ios_block}
                    dev_info = _merge_ios_device_info(
                        row.get("device_info"), ios_block, entry
                    )
                    if dev_info is not None:
                        patch["device_info"] = dev_info
                    await builtin_tool_store.update_resource(int(row_id), patch)
                    stats["updated"] += 1
                    # 「等待用户完成」的自动续跑：prepare 因前置动作（开发者模式
                    # 未开等）被门禁拦下时落了 ios.wda_waiting；这里 30s 轮询，
                    # 用户完成（清单自报已开）就自动派发，不用用户回界面再点。
                    # **只对 developer_mode 续跑**：trust_cert（等待信任开发者
                    # 证书）不需要派发——节点 device-control 循环每 ≤30s 自己重试
                    # 拉起，信任后自然 READY，这里重复派发只会刷错误历史。
                    if ios_block.get("wda_waiting") == "developer_mode":
                        try:
                            from .routes_ios import resume_waiting_prepare

                            if await resume_waiting_prepare(row, ios_block):
                                stats["waiting_resumed"] = stats.get("waiting_resumed", 0) + 1
                                # 续跑成功会清 wda_waiting 并重写行——重读避免旧块覆盖
                                fresh = await builtin_tool_store.get_resource(int(row_id), owner_user_id=None)
                                if fresh:
                                    ios_block = dict(fresh.get("ios") or ios_block)
                        except Exception:  # noqa: BLE001 — 续跑失败不影响对账
                            logger.debug(
                                "[ios-reconcile] waiting-resume skipped row id=%s",
                                row_id,
                                exc_info=True,
                            )
                    # 插上手机自动续签：对账 30s 一轮，设备 present 且在到期窗口
                    # （renewal_due / expired）里立即派发 renew，不等 6h 扫描器。
                    # 12h 防风暴闸在 renew_on_connect 内，失败也不重投。
                    if ios_block.get("present") is True:
                        try:
                            from .ios_auto_renew import renew_on_connect

                            if await renew_on_connect(row, ios_block):
                                stats["renew_triggered"] = stats.get("renew_triggered", 0) + 1
                        except Exception:  # noqa: BLE001 — 续签派发失败不影响对账
                            logger.debug(
                                "[ios-reconcile] connect renew skipped row id=%s",
                                row_id,
                                exc_info=True,
                            )
                else:  # offline
                    if ios_block.get("present") is not False:
                        ios_block["present"] = False
                        await builtin_tool_store.update_resource(int(row_id), {"ios": ios_block})
                    stats["offline"] += 1
            except Exception:  # noqa: BLE001 — 单行失败不影响其余
                logger.warning(
                    "[ios-reconcile] row id=%s reconcile failed", row_id, exc_info=True
                )

    if stats["updated"] or stats["deleted"]:
        logger.info("[ios-reconcile] round done: %s", stats)
    return stats


async def _release_if_claimed(
    client: NodeClient, node_id: str, row: dict, udid: str
) -> None:
    """删行前顺带让节点释放（best-effort，忽略失败）。

    这里节点已报 ``claimed=false``，通常无需释放；但若行里还留着 device_id
    （节点侧状态与行不同步的边角），补一刀无害。
    """
    device_id = str(row.get("device_id") or "").strip()
    if not udid:
        return
    try:
        await client.ios_release_device(node_id, device_id, udid, delete_credential=True)
    except Exception:  # noqa: BLE001 — 释放失败不影响删行
        pass


async def sync_loop() -> None:
    """后台循环：每 30s 一轮。仿 ios_auto_renew.sync_loop 结构。"""
    from .config import settings

    if not settings.enabled:
        logger.info("[ios-reconcile] user-platform disabled; scanner idle")
        return
    logger.info("[ios-reconcile] scanner started (interval=%ds)", RECONCILE_INTERVAL_SECONDS)
    while True:
        try:
            await asyncio.sleep(RECONCILE_INTERVAL_SECONDS)
            from .node_client import get_node_client

            await reconcile_once(get_node_client())
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — 单轮异常绝不能让扫描器退出
            logger.exception("[ios-reconcile] round failed; retry in 5s")
            await asyncio.sleep(5)
