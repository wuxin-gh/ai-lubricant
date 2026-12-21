"""device-control built-in adapter.

把 vendored ``mcp_builtin.device_control`` 能力桥进 MCP runtime registry。设备
（Android App / iOS 宿主节点）经配对码接入、用长期 token 拨
``/mcp/device-control/ws/device``；本 adapter 不起独立监听器——WS 端点由
``mcp_runtime/sse_gateway.device_ws`` 托管。这里只建进程内 driver 单例 + 注册
MCP 工具（18 条公共控制命令 + install_app + uninstall_app，共 20 个）。

双 token 与 cdp-bridge 同构（见 [[project-builtin-tools-two-token-kinds]]）：
- 设备连接 token：存 device 明细行（token_hash），WS 握手时 authenticate_device 校验。
- MCP 访问 token：principal 带 ``device_id`` param 指向某台设备，或 external token 绑
  具体 device 明细。adapter 的 ``_resolve_device_id`` 把请求 token 解析成协议 device_id，
  交 driver 路由。两种 token 不能混。

install_app 是同步语义：handler 把 url 翻译成协议命令 install_apk 的 apk_url 下发，
App/节点 ack 即受理（Android 后续吊起系统安装器，需用控制工具点「安装」确认；iOS 由
节点签名安装）。不再暴露 install_status MCP 工具——进度经 install_progress 事件进
服务端 job 表，只供网页控制台展示。
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable

from loguru import logger

from mcp_runtime.plugin_loader import PluginContext, PluginLoadError, PluginRegistrar

# 缓存一次 device_control driver 的导入；可选依赖缺失时置错误原因，register/apply 时抛。
_DC_DRIVER: Any | None = None
_DC_IMPORT_ERROR: str | None = None

# ── install job 表 ──────────────────────────────────────────────────────────
# install_progress 事件（App 上报安装阶段）落到这张进程内表，供网页控制台按
# job_id 展示进度。MCP 面不再提供 install_status 工具（install_app 是同步语义），
# 因此这张表只是事件镜像，agent 侧不轮询它。进程内字典即可——安装状态是易失
# 运行态，服务重启后设备才是真相源。
_INSTALL_JOBS: dict[str, dict[str, Any]] = {}
# 每个 job 的终结态至少保留这么久（秒），超时清理防泄漏。
_JOB_TTL_S = 3600


def _job_key(job_id: str) -> str:
    return str(job_id or "").strip()


def install_job_start(device_id: str, route: str) -> str:
    """建一个 install job，返回 job_id。由 _wrap_install_app 调用。"""
    from mcp_builtin.device_control import protocol as proto

    _reap_stale_jobs()
    job_id = proto.new_id("ins_")
    _INSTALL_JOBS[job_id] = {
        "device_id": str(device_id),
        "route": route,
        "stage": "started",
        "progress": 0,
        "error": None,
        "updated_at": time.time(),
    }
    return job_id


_STAGE_RANK = {
    "started": 0, "downloading": 1, "verifying": 2, "installing": 3,
    "awaiting_confirm": 4, "succeeded": 5, "failed": 5,
}


def install_job_update(job_id: str, stage: str, progress: int | None = None, error: str | None = None,
                       **extra: Any) -> None:
    """合并一次 install_progress 事件进 job 状态。

    两条守卫（与设备端 InstallJobRegistry.update 同语义）：
      1. 终态 latch：已 succeeded/failed 的 job 不再被后续事件改写；
      2. 阶段单调：迟到/乱序的低阶事件（如 ack 后的 started）不覆盖已推进的阶段。
    extra 透传 route/confirm/package/reason/evidence 等扩展字段（非 None 才写）。
    """
    job = _INSTALL_JOBS.get(_job_key(job_id))
    if job is None:
        return
    new_stage = str(stage or job["stage"])
    if job.get("stage") in ("succeeded", "failed"):
        return
    if _STAGE_RANK.get(new_stage, -1) < _STAGE_RANK.get(job.get("stage", "started"), -1):
        return
    job["stage"] = new_stage
    if progress is not None:
        job["progress"] = max(0, min(100, int(progress)))
    if error is not None:
        job["error"] = str(error)
    for key in ("route", "confirm", "package", "reason", "evidence"):
        if extra.get(key) is not None:
            job[key] = extra[key]
    job["updated_at"] = time.time()


def install_job_snapshot(job_id: str) -> dict[str, Any] | None:
    """读一个 job 的当前快照；顺带清理过期终结态。"""
    job = _INSTALL_JOBS.get(_job_key(job_id))
    if job is None:
        return None
    return dict(job)


def _reap_stale_jobs() -> None:
    """清理超过 TTL 且已终结的 job。终结态定义：stage ∈ {succeeded, failed}。"""
    now = time.time()
    for job_id in [jid for jid, job in _INSTALL_JOBS.items()
                   if job.get("stage") in ("succeeded", "failed")
                   and now - float(job.get("updated_at") or 0) > _JOB_TTL_S]:
        _INSTALL_JOBS.pop(job_id, None)


def _load_dc() -> Any:
    """Import vendored device_control driver once and cache it.

    registry 在模块加载时就急切 import 本 adapter（见 registry._BUILTIN_ADAPTERS），
    故顶层不能 import 重依赖——device_control 无重依赖，但仍照 cdp-bridge 的形态把真实
    import 推迟进这里，失败原因缓存成 PluginLoadError，UI 能给出清晰提示。
    """
    global _DC_DRIVER, _DC_IMPORT_ERROR
    if _DC_DRIVER is not None:
        return _DC_DRIVER
    if _DC_IMPORT_ERROR is not None:
        raise PluginLoadError(_DC_IMPORT_ERROR)
    try:
        from mcp_builtin.device_control import driver as dc_driver
    except ModuleNotFoundError as exc:
        _DC_IMPORT_ERROR = f"device-control 运行依赖缺失: {exc.name or exc}"
        raise PluginLoadError(_DC_IMPORT_ERROR) from exc
    dc_driver.init_driver()
    _DC_DRIVER = dc_driver
    return dc_driver


async def _principal_device_id(token: str) -> str | None:
    """把 token 解析到其 principal 绑定的 device 明细 id（读 principal 的 device_id
    grants；多行=多设备时取首个，requested 选择由调用方显式做）。

    公共解析（principal 直取；identity agent/task → principal 反查），替掉本插件
    原先只认 agent 的手写版。没绑 device_id grant 返回 None（交给 owner 全量 /
    外部 token 路径）。
    """
    import mcp_plugin_store

    principal_id = await mcp_plugin_store.resolve_identity_to_principal(token)
    if principal_id is None:
        return None
    values = await mcp_plugin_store.get_principal_grant_values(principal_id, "device_id")
    return values[0] if values else None


async def _pick_online_device(candidates: list[str]) -> tuple[str | None, list[str]]:
    """从候选设备资源 id 里优先挑**在线**的（2026-11-22 修）。

    背景（TASK-002 实证）：agent 不指定 device_id 时旧逻辑取 ``bound[0]``——按
    resource_id 排序的第一个绑定，往往是最早就离线的那台死设备（agent 31 绑的
    35 号 11-10 就死了），在线模拟器永远轮不到，agent 每轮都戳死设备后报 blocked。

    在线判定：`last_seen_at` 10 分钟内 + (adb_connected 或 accessibility_enabled)。
    返回 (chosen_resource_id | None, 人类可读清单)——清单用于"全部离线"时的错误
    消息，让 agent 能一次讲清哪台设备什么状态（而不是只说 is not connected）。
    """
    import builtin_tool_store
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    fresh_window = timedelta(minutes=10)
    online: list[str] = []
    lines: list[str] = []
    for rid in candidates:
        try:
            res = await builtin_tool_store.get_resource(int(rid))
        except Exception:  # noqa: BLE001 — 单个资源读失败不挡其它
            res = None
        if res is None:
            continue
        # builtin_tool_store.get_resource 返回 _resource_value 展平后的 DTO（字段
        # 在顶层）；兼容历史上把整块塞在 data 下的形状。
        raw = res.get("data")
        if isinstance(raw, str):
            import json as _json

            try:
                raw = _json.loads(raw)
            except Exception:  # noqa: BLE001
                raw = {}
        data = raw if isinstance(raw, dict) and raw else res
        name = str(data.get("name") or f"device#{rid}")
        info = data.get("device_info") or {}
        seen_raw = str(data.get("last_seen_at") or "")
        fresh = False
        if seen_raw:
            try:
                seen = datetime.fromisoformat(seen_raw.replace("Z", "+00:00"))
                if seen.tzinfo is None:
                    seen = seen.replace(tzinfo=timezone.utc)
                fresh = (now - seen) <= fresh_window
            except ValueError:
                fresh = False
        ready = bool(info.get("adb_connected")) or bool(info.get("accessibility_enabled"))
        is_online = fresh and ready and bool(data.get("enabled", True))
        if is_online:
            online.append(str(rid))
        state = "在线" if is_online else f"离线（最后活跃 {seen_raw[:16] or '未知'}"
        if not is_online:
            state += "，" + (str(info.get("last_error")) or "无错误记录") + "）"
        lines.append(f"{name}(#{rid}) {state}")
    return (online[0] if online else None), lines


async def _resolve_device_id(token: str, requested_device_id: Any = None) -> str:
    """把每请求 token 解析成要驱动的协议 device_id。

    与 cdp-bridge 的 ``_resolve_cdp_client_id`` 同构，三路：
    - 外部 MCP 访问 token（builtin_tool_tokens 行，绑 device 实例 + 具体 device 明细）：
      ``resolve_external_device_id`` 复核该设备属于本实例、已启用、有 token，返回其
      device_id。
    - principal / task identity token 绑了 ``device_id`` grants（派发期实例收窄）：
      grant 值是 device 资源 id（多行=多设备，requested 必须命中集合；未指定取首个）。
    - **agent identity token 未绑 → 空 = 默认全部**（owner 名下全部 enabled 设备）：
      与 cdp-bridge 直绑口径一致（2026-11-23 改：绑定只在「显式收窄」时才起作用，
      没选就是全部；显式选择仍严格校验域内）。不选不给权限等于逼用户逐台勾选，
      而设备的归属本身已经是权限边界（owner 名下）。
      grant 值语义：绑定了行 = 授权域（requested 必须命中；未指定优先在线那台）。

    三路都拿不到就报错，区分「没设备可用」与「连接 token 无效」。
    """
    import builtin_tool_store
    import mcp_plugin_store

    # principal 路径：grants 值是 device 资源 id。
    principal_id = await mcp_plugin_store.resolve_identity_to_principal(token)
    if principal_id is not None:
        resolved = await builtin_tool_store.resolve_token(token)
        meta = (resolved or {}).get("token") or {}
        is_agent_identity = (
            (resolved or {}).get("kind") == "identity"
            and meta.get("target_type") == "agent"
            and str(meta.get("target_id") or "").isdigit()
        )
        if is_agent_identity:
            # agent identity：授权域 = agent_device_bindings 直绑表。空集不再拒绝
            # （2026-11-23 改口径：不选择 = 全部）；显式选择仍只在该域内生效。
            bound_rows = await mcp_plugin_store.list_device_binds_for_agent(
                int(meta["target_id"]),
            )
            bound = [str(r) for r in bound_rows]
        else:
            # principal / task identity：device_id param grants 是派发期实例收窄。
            bound = await mcp_plugin_store.get_principal_grant_values(principal_id, "device_id")
        requested = str(requested_device_id or "").strip()
        if not bound:
            # 空 = 默认全部：owner 名下全部 enabled 设备（agent 与其余 principal 同口径）。
            owner = await mcp_plugin_store.resolve_token_owner_user_id(token)
            all_ids: list[str] = []
            if owner:
                resources = await builtin_tool_store.list_resources(
                    resource_type="device", owner_user_id=owner, enabled=True,
                )
                all_ids = [str(r["id"]) for r in resources if r.get("id") is not None]
            if not all_ids:
                raise PermissionError(
                    f"device {requested} is not owned by this principal's owner"
                    if requested else "MCP token is not authorized to operate any device"
                )
            if requested:
                chosen = requested if requested in all_ids else None
                if chosen is None:
                    raise PermissionError(f"device {requested} is not owned by this principal's owner")
            else:
                # 未指定设备：优先挑在线的那台（模拟器与真机同权，不按类型过滤）。
                chosen, device_lines = await _pick_online_device(all_ids)
                if chosen is None:
                    raise PermissionError(
                        "没有在线的可用设备（默认授权域=owner 名下全部设备）。设备状态："
                        + "；".join(device_lines)
                        + "。请让用户恢复其中一台的连接（插好/打开 App 并上报就绪）后重新唤醒本任务。"
                    )
        else:
            if requested:
                chosen = requested if requested in bound else None
                if chosen is None:
                    raise PermissionError(f"device {requested} is not authorized for this MCP principal")
            else:
                # 未指定设备：优先挑在线的那台（旧逻辑取 bound[0] = id 最小的
                # 绑定，往往是最早离线的死设备——TASK-002 实证）。全离线时报
                # 带清单的错误，agent 能一次讲清"哪台什么状态、要人做什么"。
                chosen, device_lines = await _pick_online_device(bound)
                if chosen is None:
                    raise PermissionError(
                        "没有在线的可用设备。绑定设备状态："
                        + "；".join(device_lines)
                        + "。请让用户恢复其中一台的连接（插好/打开 App 并上报就绪）后重新唤醒本任务。"
                    )
        resource = await builtin_tool_store.get_resource(int(chosen))
        if resource is None or resource.get("resource_type") != "device":
            raise ValueError("authorized device resource not found")
        if not resource.get("enabled", True) or not resource.get("token_hash"):
            raise ValueError("authorized device is disabled or unpaired")
        device_id = str(resource.get("device_id") or "")
        if not device_id:
            raise ValueError("authorized device has no device_id")
        return device_id

    # 外部 MCP token 路径：绑 device 明细 id，resolve_external_device_id 直返 device_id。
    # requested（工具调用方显式给的）必须与 token 绑定的设备一致，否则拒——
    # 一个 external token 只授权一台设备，不能借它驱动别的。
    requested = str(requested_device_id or "").strip()
    try:
        device_id = await builtin_tool_store.resolve_external_device_id(token)
    except ValueError:
        raise
    except Exception:
        # 解析异常 ≠ 「未授权」：真未授权应是解析成功但返回空。这里吞掉会把
        # 基础设施故障伪装成 permission_denied，误导调用方「换设备」而非「重试」。
        logger.exception("[device-control] resolve_external_device_id failed")
        device_id = None
    if not device_id:
        raise PermissionError("MCP token is not authorized to operate any device")
    if requested and requested != device_id:
        raise PermissionError(f"device {requested} is not authorized for this token")
    return str(device_id)


def _coerce_args(args: dict, props: dict) -> dict:
    """按工具 schema 把字符串化的标量矫正回 bool/int。

    LLM 调 capability_call 时常把布尔/数字参数发成字符串（实测 ``include_screenshot:
    "true"``、``max_nodes: "20"``），设备端按严格类型解析就当 false/缺省处理——
    典型症状是「要了截图却没返回」。schema 声明 boolean/integer 的属性且值确实
    可解析时就地矫正；解析不动（或 schema 没声明）则原样透传，交给设备自己拒绝。
    """
    out = dict(args)
    for key, spec in (props or {}).items():
        if not isinstance(spec, dict) or key not in out:
            continue
        value = out[key]
        if not isinstance(value, str):
            continue
        declared = spec.get("type")
        if declared == "boolean" and value.strip() in ("true", "false"):
            out[key] = value.strip() == "true"
        elif declared == "integer" and value.strip().lstrip("-").isdigit():
            out[key] = int(value.strip())
    return out


def _wrap(cmd: str, props: dict | None = None) -> Callable[[dict, PluginContext], Awaitable[Any]]:
    """把一条 device-control 命令包成 runtime 工具 handler。

    解析请求 token → device_id（双 token 见上），调 driver.call 下发并等 call-response。
    返回的 data 原样透传（get_screen_state 的 tree/screenshot、list_apps 的 apps 等）。
    设备端报错（DeviceError）原样上抛，runtime 网关回成 JSON-RPC error。
    """
    from mcp_runtime.plugin_loader import current_request_token
    from mcp_builtin.device_control import driver as dc_driver

    async def handler(args: dict, ctx: PluginContext) -> Any:
        token = current_request_token.get("")
        driver = dc_driver.get_driver()
        if driver is None:
            raise RuntimeError("device-control driver not loaded")
        args = args or {}
        # device_id 由 token 解析；调用方不必也不能自己挑设备（防越权）。
        device_id = await _resolve_device_id(token, args.get("device_id"))
        timeout_ms = args.get("timeout_ms")
        # 剥掉路由用的元字段，剩下的作为命令 args 下发设备（先按 schema 矫正类型）。
        cmd_args = {k: v for k, v in args.items() if k not in ("device_id", "timeout_ms")}
        cmd_args = _coerce_args(cmd_args, props)
        result = await driver.call(device_id, cmd, cmd_args, timeout_ms)
        return result

    return handler


# 工具定义：spec §8 命令表逐条转成 (name, description, JSON Schema)。
# 描述里说明 args 形态；device_id / timeout_ms 由 adapter 统一注入，不进设备 args。
def _tools() -> list[tuple[str, str, dict]]:
    from mcp_builtin.device_control import protocol as proto
    press_keys = list(proto.PRESS_KEYS)
    # node_id 与坐标二选一的命令共用这个 schema 片段（spec §8.4：恰好一个）。
    target_props = {
        "node_id": {
            "type": "string",
            "description": "无障碍节点 id（与 x/y 二选一；优先于坐标，spec §8.4）。",
        },
        "x": {"type": "integer", "description": "物理像素横坐标（与 node_id 二选一）."},
        "y": {"type": "integer", "description": "物理像素纵坐标（与 node_id 二选一）."},
    }
    return [
        (
            "get_screen_state",
            "读取当前屏幕：UI 树（TSV）、屏幕元信息、截图（可选）。返回 {screen, tree, screenshot?, next_cursor?}。",
            {
                "type": "object",
                "properties": {
                    "include_screenshot": {"type": "boolean", "default": True},
                    "max_nodes": {"type": "integer"},
                    "cursor": {"type": "string"},
                },
            },
        ),
        (
            "tap",
            "点击屏幕上一点（坐标或 node_id）。",
            {"type": "object", "properties": dict(target_props)},
        ),
        (
            "long_press",
            "长按屏幕上一点（坐标或 node_id），默认 500ms。",
            {
                "type": "object",
                "properties": {
                    **target_props,
                    "duration_ms": {"type": "integer", "default": 500},
                },
            },
        ),
        (
            "double_tap",
            "双击屏幕上一点（坐标或 node_id）。",
            {"type": "object", "properties": dict(target_props)},
        ),
        (
            "swipe",
            "从 (x1,y1) 滑到 (x2,y2)，默认 300ms。",
            {
                "type": "object",
                "properties": {
                    "x1": {"type": "integer"},
                    "y1": {"type": "integer"},
                    "x2": {"type": "integer"},
                    "y2": {"type": "integer"},
                    "duration_ms": {"type": "integer", "default": 300},
                },
                "required": ["x1", "y1", "x2", "y2"],
            },
        ),
        (
            "scroll",
            "滚动：direction ∈ up/down/left/right；可指定 node_id 限定滚动容器。",
            {
                "type": "object",
                "properties": {
                    "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                    "node_id": {"type": "string"},
                },
                "required": ["direction"],
            },
        ),
        (
            "scroll_to_node",
            "滚动让指定 node 出现在屏内（spec §8.5，最多 5 次、300ms 间隔）。",
            {"type": "object", "properties": {"node_id": {"type": "string"}}, "required": ["node_id"]},
        ),
        (
            "type_text",
            "向当前聚焦的可输入框输入文本。",
            {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
        ),
        (
            "set_text",
            "替换指定 node 的文本内容（a11y ACTION_SET_TEXT）。",
            {
                "type": "object",
                "properties": {
                    "node_id": {"type": "string"},
                    "text": {"type": "string"},
                },
                "required": ["node_id", "text"],
            },
        ),
        (
            "press_key",
            f"按下功能键。key ∈ {press_keys}。",
            {
                "type": "object",
                "properties": {"key": {"type": "string", "enum": press_keys}},
                "required": ["key"],
            },
        ),
        (
            "dismiss_keyboard",
            "收起软键盘（已收起时仍返回 ok）。",
            {"type": "object", "properties": {}},
        ),
        (
            "press_back",
            "按下返回键。",
            {"type": "object", "properties": {}},
        ),
        (
            "press_home",
            "按下 Home 键。",
            {"type": "object", "properties": {}},
        ),
        (
            "press_recents",
            "按下最近任务键。",
            {"type": "object", "properties": {}},
        ),
        (
            "open_app",
            "按包名打开应用。",
            {"type": "object", "properties": {"package": {"type": "string"}}, "required": ["package"]},
        ),
        (
            "list_apps",
            "列出已安装应用。默认排除系统应用；include_system=true 含系统应用。返回 {apps:[{package,name}]}。",
            {
                "type": "object",
                "properties": {"include_system": {"type": "boolean", "default": False}},
            },
        ),
        (
            "get_foreground_app",
            "返回当前前台 App 的包名（Android=packageName，iOS=bundleId）及可选 activity。"
            "用于 Agent 判断「现在在哪个 App」——无特权，无障碍窗口状态即数据源。",
            {"type": "object", "properties": {}},
        ),
        (
            "open_url",
            "用默认浏览器/处理器打开一个 URL。默认只接受 http/https（自定义 scheme 是攻击面）；"
            "传 allow_unsafe_schemes=true 显式放开。与 mobile-mcp 的 mobile_open_url 对齐。",
            {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "allow_unsafe_schemes": {"type": "boolean", "default": False},
                },
                "required": ["url"],
            },
        ),
    ]


def _screen_record_tools() -> list[tuple[str, str, dict]]:
    """录屏三件的工具定义（Android adb 专属；iOS 不声明）。

    screen_record_start 是异步语义（ack 即受理）：分段（180s/段）→ 每段
    pull+upload 到 server attachment_store；screen_record_status 轮询拿
    attachment_id 列表（有序），签名下载 URL 由前端经附件 API 取。
    """
    return [
        (
            "screen_record_start",
            "开始录制 Android 设备屏幕（异步：返回即受理，用 screen_record_status 轮询进度与产物）。"
            "走设备 adb 的 screenrecord，每 180 秒自动分段；产物 mp4 上传后以 attachment_id 返回。"
            "仅 Android 且设备 adb 通道就绪时可用（否则报 not_ready）。",
            {
                "type": "object",
                "properties": {
                    "max_seconds": {
                        "type": "integer",
                        "description": "期望录制总时长（秒），1-3600；超时自动停止。缺省 180。",
                    },
                },
            },
        ),
        (
            "screen_record_stop",
            "提前停止一次录制（screenrecord 收到停止信号会把已录内容正常封装收尾，"
            "已完成的分段仍会上传）。传 screen_record_start 返回的 job_id。",
            {
                "type": "object",
                "properties": {
                    "job_id": {"type": "string", "description": "录制任务 id（screen_record_start 返回）。"},
                },
                "required": ["job_id"],
            },
        ),
        (
            "screen_record_status",
            "查询一次录制的进度与产物：阶段（recording/uploading/completed/failed）、"
            "已完成上传的分段 attachment_id 有序列表。",
            {
                "type": "object",
                "properties": {
                    "job_id": {"type": "string", "description": "录制任务 id（screen_record_start 返回）。"},
                },
                "required": ["job_id"],
            },
        ),
    ]


def _install_uninstall_tools() -> list[tuple[str, str, dict]]:
    """install_app / uninstall_app 的工具定义（MCP 面 20 个工具的最后两个）。

    description 按平台分叉写清差异：Android 是设备侧系统安装器/卸载确认（需用
    控制工具点击确认），iOS 是节点侧签名安装/静默卸载。线上命令名仍是协议词汇
    install_apk / uninstall_app（设备 dispatch 表按此注册），参数由 handler 翻译。
    """
    return [
        (
            "install_app",
            "在设备上安装一个应用（同步语义：调用返回即受理完成，无需再轮询任务状态）。"
            "Android：设备侧下载后优先走 adb 静默安装（自连 adb 就绪时），失败自动降级到系统安装器；"
            "走系统安装器时，confirm=true（默认）会由设备端无障碍自动点「安装/完成」，装完不点「打开」。"
            "iOS：由宿主节点签名并安装，静默完成（可选 signing_profile_id 指定签名描述档）。",
            {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "应用包下载直链（http/https）。Android=APK，iOS=IPA。"},
                    "sha256": {"type": "string", "description": "包的 sha256（十六进制），校验失败中止安装。"},
                    "route": {
                        "type": "string",
                        "enum": ["auto", "adb", "installer"],
                        "default": "auto",
                        "description": "Android 安装路径：auto=优先 adb 静默、失败降级系统安装器；"
                        "adb=仅静默安装（失败报错不降级）；installer=仅系统安装器。iOS 忽略。",
                    },
                    "confirm": {
                        "type": "boolean",
                        "default": True,
                        "description": "Android：走系统安装器时是否由设备端自动点确认框（默认 true，"
                        "可传 false 只吊起等人工）。iOS 忽略。",
                    },
                    "signing_profile_id": {
                        "type": "integer",
                        "description": "iOS 专属：签名描述档 id；Android 忽略此参数。",
                    },
                },
                "required": ["url"],
            },
        ),
        (
            "uninstall_app",
            "卸载设备上的一个应用。"
            "Android：吊起系统卸载确认（应用详情页），需要随后用控制工具（tap 等）点击「卸载」确认（传 package）；"
            "iOS：由宿主节点静默卸载，无需确认（传 bundle_id）；若节点侧卸载失败，改用控制方式（在主屏长按图标删除或到设置里删除）。",
            {
                "type": "object",
                "properties": {
                    "package": {
                        "type": "string",
                        "description": "Android 应用包名（与 bundle_id 二选一）。",
                    },
                    "bundle_id": {
                        "type": "string",
                        "description": "iOS bundle id（与 package 二选一）。",
                    },
                },
            },
        ),
    ]


def builtin_state() -> list[dict]:
    """返回设备实时在线快照（供管理端经 registry.get_builtin_state 取数）。

    driver 未初始化或缺依赖时返回空列表。与 cdp-bridge 的 cdp_builtin_state 同形，
    走 registry.get_builtin_state("device-control")，保证读到的是 registry 当前持有的
    那个插件实例的状态（与 SSE 网关实际驱动的 driver 一致）。
    """
    try:
        from mcp_builtin.device_control import driver as dc_driver
    except ModuleNotFoundError:
        return []
    driver = dc_driver.get_driver()
    if driver is None:
        return []
    return driver.snapshot_devices()


def register(reg: PluginRegistrar) -> None:
    """注册 device-control 的 MCP 工具并初始化 driver 单例。

    builtin device-control 是 runtime 组成部分：register() 建一次进程内 driver，
    注册静态工具定义。后续配对/解除配对经 apply_config 把 authorized_hashes 推给 driver，
    不重建工具、不重连。
    """
    _load_dc()  # 初始化 driver 单例
    for name, description, params in _tools():
        props = params.setdefault("properties", {})
        # device_id：principal 可访问多设备时由调用方显式指定（解析后会与 token 绑定值核对）。
        props["device_id"] = {
            "type": "string",
            "description": "目标设备 device_id（protocol 标识）。token 只绑一台时可省略；多台时必填。",
        }
        props["timeout_ms"] = {
            "type": "integer",
            "description": "设备侧响应预算（ms），默认 15000，上限 60000。",
        }
        reg.tool(name=name, description=description, params=params)(_wrap(name, props))

    # 安装/卸载扩展：install_app 是同步语义（返回即受理），handler 把 url →
    # apk_url 翻译后下发协议命令 install_apk；uninstall_app 走同一 _wrap 同步链路。
    # 不按设备 capabilities gate：iOS/Android 都实现这两个命令，未实现端设备会回
    # unsupported（spec §8），由调用方按错误处理。
    for name, description, params in _install_uninstall_tools():
        props = params.setdefault("properties", {})
        props["device_id"] = {
            "type": "string",
            "description": "目标设备 device_id（protocol 标识）。token 只绑一台时可省略；多台时必填。",
        }
        props["timeout_ms"] = {
            "type": "integer",
            "description": "设备侧响应预算（ms），默认 15000，上限 60000（iOS 签名安装可适当放大）。",
        }
        if name == "install_app":
            reg.tool(name=name, description=description, params=params)(_wrap_install_app(props))
        elif name == "uninstall_app":
            reg.tool(name=name, description=description, params=params)(_wrap_uninstall_app(props))
        else:
            reg.tool(name=name, description=description, params=params)(_wrap(name, props))

    # 录屏三件（Android 专属：adb shell screenrecord，设备自连 adb 就绪才声明）。
    # iOS 不支持（协议词汇里声明但 iOS capabilities 不含，下发会被回 unsupported）。
    for name, description, params in _screen_record_tools():
        props = params.setdefault("properties", {})
        props["device_id"] = {
            "type": "string",
            "description": "目标设备 device_id（protocol 标识）。token 只绑一台时可省略；多台时必填。",
        }
        props["timeout_ms"] = {
            "type": "integer",
            "description": "设备侧响应预算（ms），默认 15000，上限 60000。",
        }
        reg.tool(name=name, description=description, params=params)(_wrap(name, props))


# ── iOS 应用安装/卸载（节点 app job 路径）────────────────────────────────────
# iOS 设备 WS 上没有 install/uninstall 命令（设备侧无此能力）——这两个操作走
# 「节点 app job」：服务端把 job 下发给宿主节点（下载→可选签名→zipconduit 安装；
# uninstall=installationproxy 静默卸载），复用 WDA job 的快照通道轮询到终态。
# Android 不走这里（设备侧系统安装器/卸载确认，与节点无关）。

_IOS_APP_JOB_TIMEOUT_S = 180.0
_IOS_APP_JOB_POLL_S = 1.0


def _ios_app_job_error_message(error_code: str, detail: str) -> str:
    """节点错误码 → 面向 agent 的可读信息（卸载失败时引导改用控制方式）。"""
    detail = (detail or "").strip()
    guidance = ""
    if error_code in ("uninstall_failed", "device_not_present", "action_unsupported"):
        guidance = "；请改用控制方式卸载（在主屏长按应用图标删除，或到设置 > 通用 > iPhone 储存空间里删除）"
    base = {
        "artifact_missing": "应用包下载地址无效或不可达",
        "sha256_mismatch": "应用包 sha256 校验失败",
        "download_failed": "应用包下载失败（节点无法访问该 URL）",
        "signing_material_missing": "缺少签名材料：iOS 安装未签名 IPA 需要提供 signing_profile_id",
        "asc_unauthorized": "签名服务授权失败（ASC key 无效或过期）",
        "asc_unavailable": "签名服务暂不可用",
        "signing_failed": "签名失败",
        "manual_action_required": "需要人工操作（如设备上的「信任开发者」确认；请在设备上完成后重试）",
        "workdir_failed": "节点工作目录准备失败",
        "device_not_present": "设备不在线（未插在宿主节点上）",
        "install_failed": "安装失败（设备拒绝了该应用包）",
        "uninstall_failed": "卸载失败（系统应用或受管设备不允许卸载）",
        "bundle_id_missing": "缺少 bundle_id 参数",
        "action_unsupported": "该节点不支持此操作",
        "cancelled": "任务已取消",
    }.get(error_code, error_code or "任务失败")
    return f"{base}{guidance}" + (f"（{detail}）" if detail and detail != error_code else "")


async def _ios_app_job_dispatch(
    device_id: str,
    *,
    action: str,
    url: str = "",
    sha256: str = "",
    bundle_id: str = "",
    signing_profile_id: int | None = None,
) -> dict[str, Any]:
    """派发 iOS app job 并轮询 iOS job 快照到终态，返回 {ok, job_id, message}。

    节点侧实现见 nodes/common/ioshost/appjob.go；快照/进度/结果复用 WDA job 的
    registry 通道（job_id 关联）。签名配置在此处物化（ASC/P12 直接取 secret；
    apple_id 走 routes_ios 的物化器需要 HTTP 上下文，这里只支持 ASC/P12/已签名包
    ——免费签名的安装由平台界面发起，不走 MCP）。
    """
    import uuid

    import builtin_tool_store
    from user_platform.node_client import NodeServerUnavailable, RPCError, get_node_client

    res = await builtin_tool_store.get_device_resource_by_device_id(device_id)
    if res is None:
        raise ValueError(f"device {device_id} not found")
    ios_info = res.get("ios") if isinstance(res.get("ios"), dict) else {}
    node_id = str(ios_info.get("node_id") or "").strip()
    udid = str(ios_info.get("udid") or "").strip()
    if not node_id or not udid:
        raise ValueError("设备缺少 iOS 节点绑定信息（node_id/udid），无法派发节点安装/卸载")

    signing_profile = None
    if action == "install" and signing_profile_id:
        from server import ios_store

        owner = str(res.get("owner_user_id") or "")
        profile = await ios_store.get_signing_profile_secret(int(signing_profile_id), owner)
        if profile is None:
            raise ValueError(f"签名配置 {signing_profile_id} 不存在")
        signing_profile = profile

    job_id = f"app-{uuid.uuid4().hex[:12]}"
    client = get_node_client()
    try:
        await client.ios_start_app_job(
            node_id, job_id, udid, str(res.get("device_id") or device_id), action,
            url=url, sha256=sha256, bundle_id=bundle_id,
            signing_profile=signing_profile,
        )
    except NodeServerUnavailable as exc:
        raise RuntimeError(f"节点控制面不可达：{exc}") from exc
    except RPCError as exc:
        raise RuntimeError(f"派发失败：{exc.message}") from exc

    # 轮询 iOS job 快照到终态（与 WDA job 同一通道；GetIosWdaJobStatus 读快照）。
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _IOS_APP_JOB_TIMEOUT_S
    last = None
    while loop.time() < deadline:
        await asyncio.sleep(_IOS_APP_JOB_POLL_S)
        try:
            last = await client.get_ios_wda_job_status(node_id, job_id)
        except Exception:  # noqa: BLE001 — 快照瞬时不可读，继续等
            continue
        if str(last.get("status") or "") in ("completed", "failed", "cancelled"):
            break
    status = str((last or {}).get("status") or "")
    if status == "completed":
        return {"ok": True, "job_id": job_id, "message": "完成"}
    error_code = str((last or {}).get("error_code") or "")
    detail = str((last or {}).get("message") or "")
    return {
        "ok": False,
        "job_id": job_id,
        "message": _ios_app_job_error_message(error_code, detail)
        or f"任务未完成（{status or '超时'}）",
    }


async def _ios_install_app(device_id: str, url: str, args: dict, token: str) -> dict[str, Any]:
    """install_app 的 iOS 分支：节点 app job（同步等到终态）。"""
    profile_id = args.get("signing_profile_id")
    signing_profile_id: int | None = None
    if profile_id not in (None, ""):
        try:
            signing_profile_id = int(profile_id)
        except (TypeError, ValueError):
            raise ValueError("signing_profile_id 必须是整数") from None
    sha = str(args.get("sha256") or "").strip()
    result = await _ios_app_job_dispatch(
        device_id, action="install", url=url, sha256=sha,
        signing_profile_id=signing_profile_id,
    )
    return {
        "accepted": True,
        "platform": "ios",
        "ok": result["ok"],
        "job_id": result["job_id"],
        "message": result["message"],
    }


def _wrap_uninstall_app(props: dict) -> Callable[[dict, PluginContext], Awaitable[Any]]:
    """uninstall_app 的 handler：iOS 走节点静默卸载，Android 走设备侧系统确认。

    Android 的线上命令名就是 uninstall_app（设备 dispatch 表注册）；iOS 设备 WS
    上没有该命令，经节点 app job（installationproxy.Uninstall）实现。
    """
    from mcp_runtime.plugin_loader import current_request_token
    from mcp_builtin.device_control import driver as dc_driver

    async def handler(args: dict, ctx: PluginContext) -> Any:
        token = current_request_token.get("")
        driver = dc_driver.get_driver()
        if driver is None:
            raise RuntimeError("device-control driver not loaded")
        args = args or {}
        device_id = await _resolve_device_id(token, args.get("device_id"))
        cmd_args = {k: v for k, v in args.items() if k not in ("device_id", "timeout_ms")}
        cmd_args = _coerce_args(cmd_args, props)

        # iOS 分派：bundle_id 必填（package 是 Android 词汇）。设备不在 WS 上也能
        # 卸（节点走 lockdown 通道，无需控制 App 在线）。
        import builtin_tool_store
        res = await builtin_tool_store.get_device_resource_by_device_id(device_id)
        if res is not None and str(res.get("platform") or "") == "ios":
            bundle_id = str(cmd_args.get("bundle_id") or "").strip()
            if not bundle_id:
                raise ValueError("iOS 卸载需要 bundle_id 参数")
            result = await _ios_app_job_dispatch(device_id, action="uninstall", bundle_id=bundle_id)
            return {
                "platform": "ios",
                "ok": result["ok"],
                "job_id": result["job_id"],
                "message": result["message"],
            }

        timeout_ms = args.get("timeout_ms")
        return await driver.call(device_id, "uninstall_app", cmd_args, timeout_ms)

    return handler


def _wrap_install_app(props: dict) -> Callable[[dict, PluginContext], Awaitable[Any]]:
    """install_app 的 handler（同步语义：返回即受理完成）。

    MCP 工具参数 url → 协议命令 install_apk 的 apk_url；job_id 由服务端生成随帧
    下发（App 在 install_progress 事件里回带，供网页控制台展示进度）。App ack 即
    受理（Android=已交给系统安装器；iOS 路径由节点侧处理），进度不再向 agent 暴露
    ——需要后续确认的场景（Android 点击「安装」）由 agent 用控制工具自己观察屏幕。
    signing_profile_id 是 iOS 专属参数，仅对 iOS 生效，透传给节点侧的安装链路。
    """
    from mcp_runtime.plugin_loader import current_request_token
    from mcp_builtin.device_control import driver as dc_driver

    async def handler(args: dict, ctx: PluginContext) -> Any:
        token = current_request_token.get("")
        driver = dc_driver.get_driver()
        if driver is None:
            raise RuntimeError("device-control driver not loaded")
        args = args or {}
        device_id = await _resolve_device_id(token, args.get("device_id"))
        url = str(args.get("url") or "").strip()
        if not url:
            raise ValueError("install_app 需要 url 参数（应用包下载直链）")
        # 平台分派：iOS 安装不经设备 WS（设备侧没有该命令），走节点 app job
        # （下载→可选签名→zipconduit）；Android 走设备侧下载+系统安装器。
        import builtin_tool_store
        res = await builtin_tool_store.get_device_resource_by_device_id(device_id)
        if res is not None and str(res.get("platform") or "") == "ios":
            return await _ios_install_app(
                device_id, url, args, token,
            )
        cmd_args: dict[str, Any] = {"apk_url": url}
        sha = str(args.get("sha256") or "").strip()
        if sha:
            cmd_args["sha256"] = sha
        route = str(args.get("route") or "auto").strip().lower()
        if route not in ("auto", "adb", "installer"):
            raise ValueError("route 必须是 auto|adb|installer")
        cmd_args["route"] = route
        # confirm 默认 true；显式 false 才关闭设备端自动确认。
        cmd_args["confirm"] = bool(args.get("confirm", True))
        profile_id = args.get("signing_profile_id")
        if profile_id not in (None, ""):
            try:
                cmd_args["signing_profile_id"] = int(profile_id)
            except (TypeError, ValueError):
                raise ValueError("signing_profile_id 必须是整数") from None
        # job_id 先建后下发：App 用它回带进度（install_progress 事件 → 服务端 job 表）。
        job_id = install_job_start(device_id, route)
        cmd_args["job_id"] = job_id
        try:
            result = await driver.call(device_id, "install_apk", cmd_args, args.get("timeout_ms"))
        except Exception:
            _INSTALL_JOBS.pop(job_id, None)
            raise
        # 不再无条件回写 "started"/0：设备可能在 ack 前后已经发出 downloading/
        # installing 事件，回写会把进度打回起点。只按 ack 的真实 route/stage 合并。
        ack = result if isinstance(result, dict) else {}
        ack_route = str(ack.get("route") or route)
        ack_stage = str(ack.get("stage") or "started")
        install_job_update(job_id, ack_stage, route=ack_route)
        return {
            "accepted": True,
            "job_id": job_id,
            "route": ack_route,
            "stage": ack_stage,
            "device_ack": result,
        }

    return handler


def apply_config(ctx: PluginContext) -> None:
    """把新的 authorized_hashes 快照推给活着的 driver。

    resources 由 build_builtin_snapshot 物化（device_authorized_hashes）。
    服务停用（enabled=False）时下发空集：driver.is_authorized 全 False，活连接逐帧
    被 close 4003——与 cdp 的 apply_clients 吊销 diff 同效果。
    """
    from mcp_builtin.device_control import driver as dc_driver
    driver = dc_driver.get_driver()
    if driver is None:
        return
    hashes = ctx.resources.get("authorized_hashes") if ctx.enabled else set()
    driver.apply_config(set(hashes) if hashes else set())


__all__ = ["register", "apply_config", "builtin_state"]
