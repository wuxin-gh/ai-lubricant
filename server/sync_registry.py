"""跨进程同步实体注册表：把「每组数据怎么订阅、多久对一次账」收成一张声明表。

设计见 ``docs/sync-subsystem-design.md``。本模块只提供机制，不持有具体实体；
实体声明在 ``runtime_handlers``（那里是 handler/reconciler 的实现处），避免循环导入。

三层职责：
- 本模块：声明结构体 + 角色过滤 + 注册（未来还有探针调度与漂移自检）；
- ``runtime_sync``：传输层（Redis pub/sub 频道 + 分发），本模块只在它上面做登记；
- ``runtime_handlers``：实体声明与具体实现。

为什么要角色过滤：以前 main / llm-gateway / llm-scheduler 三个进程共用一份无差别的
``register_all()``，网关被迫每 60 秒对账它零引用的市场/节点目录（grep 确认网关侧无读取点）。
角色过滤让「谁需要什么」在声明处写清，而不是靠事后在注册函数里删特例。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Awaitable, Callable

from loguru import logger

# 进程角色。与 docs/architecture.md §14 的服务边界一致：
# - main：数据/控制面（收管理端 HTTP，市场/节点域都归它）
# - gateway：LLM 请求面（/v1，多 worker，只做请求链路）
# - scheduler：LLM 定时面（只跑时间驱动循环，不服务 HTTP）
ROLE_MAIN = "main"
ROLE_GATEWAY = "gateway"
ROLE_SCHEDULER = "scheduler"
# "*" = 全部角色（兼容旧 register_all 调用与测试）
ROLE_ALL = "*"

ALL_REQUEST_ROLES = frozenset({ROLE_MAIN, ROLE_GATEWAY, ROLE_SCHEDULER})


@dataclass(frozen=True)
class SyncEntity:
    """一个可跨进程同步的实体。

    ``handler`` 与 ``reconciler`` 至少有一个：
    - 只有 reconciler：没有实时事件，纯靠定时对账（如 Redis 冻结态的兜底回灌）；
    - 只有 handler：只在变更事件到达时更新，不需要兜底（谨慎使用）；
    - 都有：常规形态——事件走毫秒级，对账兜底丢消息。

    ``reconcile_seconds`` 是兜底对账的有效间隔。P1/P2 阶段它只用于登记与观测，
    实际节奏仍由 ``runtime_sync`` 的 60s tick 驱动（各 reconciler 内部有自己的节流）；
    P3 起由本模块的探针调度统一接管。
    """

    name: str
    scope: str                      # "item"（按名字单项）| "global"（整表）
    subscribers: frozenset[str]
    event_type: str | None = None
    handler: Callable[[str | None, dict], Awaitable[None]] | None = None
    reconciler: Callable[[], Awaitable[None]] | None = None
    reconcile_seconds: int = 60
    full_reload_seconds: int = 900
    probe: Callable[[], Awaitable[object]] | None = None

    def __post_init__(self) -> None:
        if self.handler is None and self.reconciler is None:
            raise ValueError(f"sync entity {self.name!r} 必须至少声明 handler 或 reconciler")
        if self.scope not in ("item", "global"):
            raise ValueError(f"sync entity {self.name!r} scope 非法: {self.scope!r}")


def _role_matches(entity: SyncEntity, role: str) -> bool:
    if role == ROLE_ALL:
        return True
    return role in entity.subscribers


def register_entities(entities: tuple[SyncEntity, ...], *, role: str) -> dict[str, int]:
    """按角色登记事件 handler 与对账回调；幂等（重复登记不重复添加）。

    返回 ``{"entities": 命中实体数, "handlers": 登记的事件数, "reconcilers": 登记的对账数}``，
    启动日志据此能一眼看出「这个进程订了什么」。
    """
    import runtime_sync

    stats = {"entities": 0, "handlers": 0, "reconcilers": 0}
    for entity in entities:
        if not _role_matches(entity, role):
            continue
        stats["entities"] += 1
        if entity.handler is not None and entity.event_type:
            handlers = runtime_sync._handlers.get(entity.event_type, [])
            if entity.handler not in handlers:
                runtime_sync.register_handler(entity.event_type, entity.handler)
                stats["handlers"] += 1
        if entity.reconciler is not None:
            _entity_by_reconciler[entity.reconciler] = entity
            _runtime_for(entity.name)
            if entity.reconciler not in runtime_sync._reconcilers:
                runtime_sync.register_reconciler(entity.reconciler)
                stats["reconcilers"] += 1
    logger.info(
        "[sync-registry] role={} 实体={} 事件={} 对账={} 带探针={}",
        role, stats["entities"], stats["handlers"], stats["reconcilers"],
        sum(1 for e in entities if _role_matches(e, role) and e.probe is not None),
    )
    return stats


def entities_for_role(entities: tuple[SyncEntity, ...], role: str) -> tuple[SyncEntity, ...]:
    """该角色订阅的实体集合（供测试与 /admin 观测用）。"""
    return tuple(e for e in entities if _role_matches(e, role))




# ==================== 探针门控（P3）====================
# 每个已登记实体的运行态：最近对账时间、最近一次看到的版本、跳过/变更/错误计数。
# reconcile_due() 由 runtime_sync._reconcile_loop 在**调用 reconciler 之前**询问：
# 未到间隔 / 探针说没变化 → False（跳过）；到点且（有变化 或 该全量兜底 或 无探针）→ True。
_runtime: dict[str, dict] = {}
_entity_by_reconciler: dict[object, SyncEntity] = {}


def _runtime_for(name: str) -> dict:
    return _runtime.setdefault(name, {
        "last_run": 0.0,
        "last_version": None,
        "last_forced": 0.0,
        "skip": 0,
        "changed": 0,
        "errors": 0,
    })


async def reconcile_due(reconciler) -> bool:
    """该 reconciler 本轮该不该跑。

    判定顺序（任何一步异常都按「该跑」处理，保证退化到全量而不是误跳过）：
    1. 未登记的 reconciler（如 proxy_runtime.refresh）→ 总是该跑；
    2. 距上次运行不足 reconcile_seconds → 跳过；
    3. 无探针 → 该跑；
    4. 有探针：取版本与上次比；变化或首轮 → 该跑；
    5. 未变化但超过 full_reload_seconds → 该跑（低频全量兜底）。

    为什么必须留第 5 步：探针本身可能写错（查错表、漏了某个写路径），一旦它恒定
    返回同一个值，该实体就再也不会重载。低频强制全量是这种「静默失效」的唯一兜底。
    """
    entity = _entity_by_reconciler.get(reconciler)
    if entity is None:
        return True
    import time

    rt = _runtime_for(entity.name)
    now = time.time()
    if now - rt["last_run"] < entity.reconcile_seconds:
        return False
    rt["last_run"] = now

    if entity.probe is None:
        return True

    try:
        version = await entity.probe()
    except Exception:  # noqa: BLE001 — 探针失败退化为全量，绝不因此跳过
        rt["errors"] += 1
        logger.warning("[sync-registry] 探针失败，退化为全量重载 entity={}", entity.name)
        return True

    if rt["last_version"] is None or version != rt["last_version"]:
        rt["last_version"] = version
        rt["changed"] += 1
        return True

    rt["skip"] += 1
    # 低频全量兜底：探针一直说没变，也定期强制跑一轮。
    if entity.full_reload_seconds > 0 and now - rt["last_forced"] >= entity.full_reload_seconds:
        rt["last_forced"] = now
        return True
    return False


def sync_status() -> list[dict]:
    """进程内各实体的对账健康状态（供 /admin/sync/status 与漂移自检读取）。"""
    out = []
    for name, rt in sorted(_runtime.items()):
        out.append({
            "name": name,
            "last_run": rt["last_run"],
            "last_version": rt["last_version"],
            "skip": rt["skip"],
            "changed": rt["changed"],
            "errors": rt["errors"],
        })
    return out


def drift_report() -> list[dict]:
    """漂移自检：找出「本该在跑、却很久没跑」或「持续报错」的实体。

    判据（都只看进程内数据，零 IO）：
    - 从未跑过（last_run=0）且已登记 → 冷启动未收敛；
    - 距上次运行超过 max(3 × 实体间隔, 300s) → 对账循环可能卡住/间隔配错；
    - errors > 0 → 探针失败过，当前走的是「退化全量」路径。

    为什么需要它：对账改成探针门控后，最大的风险不再是「跑得慢」，而是「静默不跑」
    ——没有任何报错，内存却停在旧值。没有这条自检就只能靠线上症状反推。
    """
    import time

    now = time.time()
    drifts = []
    for entity in _entity_by_reconciler.values():
        rt = _runtime.get(entity.name)
        if rt is None:
            continue
        window = max(entity.reconcile_seconds * 3, 300)
        last = rt["last_run"] or 0.0
        reason = None
        if last <= 0:
            reason = "never_run"
        elif now - last > window:
            reason = "stale(" + str(int(now - last)) + "s > " + str(int(window)) + "s)"
        elif rt["errors"] > 0:
            reason = "probe_errors(" + str(rt["errors"]) + ")"
        if reason:
            drifts.append({
                "name": entity.name,
                "reason": reason,
                "last_run": last,
                "skip": rt["skip"],
                "changed": rt["changed"],
            })
    return drifts

__all__ = [
    "SyncEntity",
    "ROLE_MAIN",
    "ROLE_GATEWAY",
    "ROLE_SCHEDULER",
    "ROLE_ALL",
    "ALL_REQUEST_ROLES",
    "register_entities",
    "entities_for_role",
    "reconcile_due",
    "sync_status",
    "drift_report",
]
