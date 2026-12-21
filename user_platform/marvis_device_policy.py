"""Marvis 多账号 / 多设备的容量与风控策略（纯函数，可单测）。

为什么单独一层：上游把「设备指纹(qimei36/guid) + 登录态 + 出口 IP」关联判断，
风控是**设备级**的——一个号撞 4100404，通常连坐同一台机器上所有号。所以账号池
不能只按账号建模：

    Device  = {qimei36, egress_ip, accounts, cooldown_until, ...}
    Account = {openid, guid, token, device_id}

本模块只管「能不能加号 / 现在能不能发 / 撞风控后冻多久」，不碰 IO，也不认识
框架的错误类型——调用方把状态放进来、把决定拿出去。

口径来源：docs/marvis-exec-plan.md §4.5（2026-12-06）。第三方实测给的边界：
单设备 ≤3 个号、加号间隔 ≥10 分钟、单号并发 1、单设备并发 2、单出口 IP ≤3 设备、
4100404 后 10 分钟起倍增（上限 6 小时），命中后继续打只会延长限制。
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class DevicePolicy:
    """策略参数（默认值即上线口径，可按部署覆盖）。"""

    max_accounts_per_device: int = 3
    min_add_interval_s: int = 600           # 加号间隔：新号登录后先观察
    account_concurrency: int = 1
    device_concurrency: int = 2
    ip_max_devices: int = 3
    cooldown_base_s: int = 600              # 4100404 起冻 10 分钟
    cooldown_max_s: int = 6 * 3600


@dataclass
class DeviceState:
    """一台设备的运行态（进程内一份；多 worker 时应落 Redis）。"""

    qimei36: str
    egress_ip: str = ""
    account_ids: list[str] = field(default_factory=list)
    inflight: dict[str, int] = field(default_factory=dict)
    last_add_at: int = 0
    cooldown_until: int = 0
    risk_hits: int = 0

    def total_inflight(self) -> int:
        return sum(self.inflight.values())


def is_cooled(device: DeviceState, now: int) -> bool:
    return int(device.cooldown_until) > int(now)


def can_add_account(device: DeviceState, now: int, policy: DevicePolicy | None = None,
                    ip_device_count: int = 0) -> tuple[bool, str]:
    """能否在这台设备上再加一个号。返回 (ok, 原因)。"""
    p = policy or DevicePolicy()
    if is_cooled(device, now):
        return False, f"设备冷却中（剩余 {int(device.cooldown_until) - int(now)}s）"
    if len(device.account_ids) >= p.max_accounts_per_device:
        return False, f"单设备上限 {p.max_accounts_per_device} 个号（当前 {len(device.account_ids)}）"
    if device.last_add_at and int(now) - int(device.last_add_at) < p.min_add_interval_s:
        wait = p.min_add_interval_s - (int(now) - int(device.last_add_at))
        return False, f"加号太快：还要等 {wait}s（≥{p.min_add_interval_s}s）"
    if ip_device_count and ip_device_count >= p.ip_max_devices:
        return False, f"出口 IP {device.egress_ip or '?'} 已有 {ip_device_count} 台设备（上限 {p.ip_max_devices}）"
    return True, ""


def register_account(device: DeviceState, account_id: str, now: int) -> None:
    if account_id not in device.account_ids:
        device.account_ids.append(str(account_id))
    device.last_add_at = int(now)


def on_risk(device: DeviceState, now: int, policy: DevicePolicy | None = None,
            reason: str = "4100404") -> int:
    """撞风控：设备级冷却，按命中次数倍增（上限 cooldown_max_s）。返回新的冷却截止。"""
    p = policy or DevicePolicy()
    device.risk_hits = int(device.risk_hits) + 1
    seconds = min(p.cooldown_base_s * (2 ** (device.risk_hits - 1)), p.cooldown_max_s)
    device.cooldown_until = int(now) + int(seconds)
    device.inflight.clear()
    return device.cooldown_until


def on_success(device: DeviceState, policy: DevicePolicy | None = None) -> None:
    """一次成功就把「连续命中」计数衰减掉（冷却是按连续命中倍增的）。"""
    p = policy or DevicePolicy()
    if device.risk_hits:
        device.risk_hits = max(0, device.risk_hits - 1)


def acquire(device: DeviceState, account_id: str, now: int,
            policy: DevicePolicy | None = None) -> tuple[bool, str]:
    """请求发出前的准入：设备冷却 / 设备并发 / 单号并发。"""
    p = policy or DevicePolicy()
    if is_cooled(device, now):
        return False, f"设备冷却中（剩余 {int(device.cooldown_until) - int(now)}s）"
    if device.total_inflight() >= p.device_concurrency:
        return False, f"设备并发上限 {p.device_concurrency}"
    if device.inflight.get(str(account_id), 0) >= p.account_concurrency:
        return False, f"单号并发上限 {p.account_concurrency}"
    key = str(account_id)
    device.inflight[key] = device.inflight.get(key, 0) + 1
    return True, ""


def release(device: DeviceState, account_id: str) -> None:
    key = str(account_id)
    left = device.inflight.get(key, 0) - 1
    if left > 0:
        device.inflight[key] = left
    else:
        device.inflight.pop(key, None)

