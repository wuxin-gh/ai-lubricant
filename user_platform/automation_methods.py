"""自动化管理域能力面方法 —— ``automation.*``。

「自动化」= **带触发器的工作流**（cron / once / event），由 ``agent.workflow_scheduler``
驱动。本模块是薄包装层，不重复定义图执行逻辑：

* 定义管理 + 运行 —— 复用 ``agent.workflow_store`` / ``agent.workflow_service``
  （与 ``capability_call("workflow.*")`` 同源，这里只是把它们投影成自动化视角的方法）。
* 定时/事件触发器 —— ``schedulable_triggers`` 读定义里的 cron/once 触发；
  ``fire_event`` 以外部事件驱动 ``kind=event`` 触发器。

注册机制同 ``kb/methods.py``。注意：``workflow.*``（测试域角色工作流）是**另一套**
实体（mc_test_workflow_run），与本域的 workflow_defs 不同源，命名已分开。
"""
from __future__ import annotations

from typing import Any, Mapping

from testing_platform.surface.methods import (
    MethodError,
    register_method,
)


def _err(exc: Exception, *, code: str = "automation_error") -> MethodError:
    msg = str(exc)
    if "not found" in msg or "不存在" in msg:
        return MethodError(msg, code="not_found")
    if "already taken" in msg:
        return MethodError(msg, code="conflict")
    if isinstance(exc, (ValueError, TypeError)):
        return MethodError(msg, code="invalid_params")
    return MethodError(msg, code=code)


@register_method(
    "automation.list",
    kind="read",
    description="列出用户拥有的工作流（自动化定义的宿主）——最新版本，可按 project_id 过滤。",
    params_schema={
        "type": "object",
        "properties": {
            "user_id": {"type": "string", "description": "工作流 owner user id"},
            "project_id": {"type": "string"},
            "limit": {"type": "integer", "description": "默认 100"},
        },
        "required": ["user_id"],
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}}},
)
async def automation_list(params: Mapping[str, Any]) -> dict[str, Any]:
    from agent_service_v2 import workflow_store

    try:
        items = await workflow_store.list_defs(
            params.get("user_id"),
            limit=int(params.get("limit", 100)),
            project_id=params.get("project_id"),
        )
    except (ValueError, TypeError) as exc:
        raise _err(exc) from None
    return {"items": items}


@register_method(
    "automation.get",
    kind="read",
    description="取工作流定义（家族寻址：默认返回最新版本；传 version 落到指定版本）。",
    params_schema={
        "type": "object",
        "properties": {
            "def_id": {"type": "integer", "description": "工作流定义 id（任一版本行 id 均可，家族寻址）"},
            "version": {"type": "integer", "description": "指定版本（可选）"},
        },
        "required": ["def_id"],
    },
    returns_schema={"type": "object"},
)
async def automation_get(params: Mapping[str, Any]) -> dict[str, Any]:
    from agent_service_v2 import workflow_store

    row = await workflow_store.get_def(
        int(params["def_id"]),
        version=int(params["version"]) if params.get("version") is not None else None,
    )
    if row is None:
        raise MethodError(f"workflow not found: {params['def_id']}", code="not_found")
    return row


@register_method(
    "automation.schedulable_triggers",
    kind="read",
    description="列出工作流定义里已启用且可调度的触发器（cron/once；event 不在此列，由 automation.fire_event 驱动）。",
    params_schema={
        "type": "object",
        "properties": {"def_id": {"type": "integer"}},
        "required": ["def_id"],
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}}},
)
async def automation_schedulable_triggers(params: Mapping[str, Any]) -> dict[str, Any]:
    from agent_service_v2 import workflow_store
    from agent_service_v2.workflow_scheduler import _schedulable_triggers_of

    row = await workflow_store.get_def(int(params["def_id"]))
    if row is None:
        raise MethodError(f"workflow not found: {params['def_id']}", code="not_found")
    return {"items": _schedulable_triggers_of(row.get("definition"))}


@register_method(
    "automation.fire_event",
    kind="execute",
    description="以外部事件驱动一个 kind=event 触发器（与 cron/once 共用同一条分流：run-only 跑图 / create-issue 建任务）。",
    params_schema={
        "type": "object",
        "properties": {
            "def_id": {"type": "integer", "description": "工作流定义 id（家族寻址）"},
            "trigger_id": {"type": "string", "description": "定义里某个 kind=event 触发器的 id"},
        },
        "required": ["def_id", "trigger_id"],
    },
    returns_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
)
async def automation_fire_event(params: Mapping[str, Any]) -> dict[str, Any]:
    from agent_service_v2.workflow_scheduler import fire_event

    try:
        await fire_event(int(params["def_id"]), str(params["trigger_id"]))
    except (ValueError, TypeError) as exc:
        raise _err(exc) from None
    return {"ok": True}


@register_method(
    "automation.run",
    kind="execute",
    description="手动触发一次工作流运行（等价于「立即执行」）。可指定 trigger_id 用该启动方式带参；返回拉起的 run id 数。",
    params_schema={
        "type": "object",
        "properties": {
            "def_id": {"type": "integer"},
            "args": {"type": "object", "description": "运行入参（原样落 args；缺省 {}）"},
            "version": {"type": "integer", "description": "指定版本运行（可选）"},
            "trigger_id": {"type": "string", "description": "用定义里的某个启动方式（其 params 解析进 $input.*）"},
            "caller": {"type": "string", "description": "触发人 user id（可选）"},
        },
        "required": ["def_id"],
    },
    returns_schema={"type": "object", "properties": {"run_ids": {"type": "array"}}},
)
async def automation_run(params: Mapping[str, Any]) -> dict[str, Any]:
    from agent_service_v2 import workflow_service

    try:
        run_ids = await workflow_service.start_and_run_multi(
            int(params["def_id"]),
            args=params.get("args") or {},
            version=int(params["version"]) if params.get("version") is not None else None,
            trigger="manual",
            caller=params.get("caller"),
            trigger_id=params.get("trigger_id"),
        )
    except (ValueError, TypeError) as exc:
        raise _err(exc) from None
    return {"run_ids": run_ids}


@register_method(
    "automation.create",
    kind="write",
    description="新建工作流（自动化的宿主）定义 v1。允许空壳 {nodes: []}（先建后填图）；同名（同 owner）冲突报错。",
    params_schema={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "定义名（owner 内唯一）"},
            "label": {"type": "string", "description": "展示名（中文）"},
            "description": {"type": "string"},
            "definition": {"type": "object", "description": "图定义 {nodes, edges, triggers, autopilot...}"},
            "user_id": {"type": "string", "description": "owner user id"},
            "project_id": {"type": "string"},
            "retry_on_reboot": {"type": "boolean", "description": "重启后是否续跑（默认 true）"},
        },
        "required": ["name", "definition", "user_id"],
    },
    returns_schema={"type": "object"},
)
async def automation_create(params: Mapping[str, Any]) -> dict[str, Any]:
    from agent_service_v2 import workflow_store

    try:
        return await workflow_store.create_def(
            str(params["name"]),
            str(params.get("description") or ""),
            params["definition"] if isinstance(params.get("definition"), dict) else {},
            params.get("user_id"),
            label=str(params.get("label") or ""),
            retry_on_reboot=bool(params.get("retry_on_reboot", True)),
            project_id=params.get("project_id"),
        )
    except (ValueError, TypeError) as exc:
        raise _err(exc) from None


@register_method(
    "automation.update",
    kind="write",
    description="保存工作流的新版本（INSERT 新行新 id，历史版本留档；家族寻址让旧 id 仍读到最新版）。",
    params_schema={
        "type": "object",
        "properties": {
            "def_id": {"type": "integer"},
            "definition": {"type": "object"},
            "label": {"type": "string"},
            "description": {"type": "string"},
            "retry_on_reboot": {"type": "boolean"},
        },
        "required": ["def_id", "definition"],
    },
    returns_schema={"type": "object"},
)
async def automation_update(params: Mapping[str, Any]) -> dict[str, Any]:
    from agent_service_v2 import workflow_store

    try:
        return await workflow_store.update_def(
            int(params["def_id"]),
            params["definition"] if isinstance(params.get("definition"), dict) else {},
            description=params.get("description"),
            label=params.get("label"),
            retry_on_reboot=bool(params["retry_on_reboot"]) if params.get("retry_on_reboot") is not None else None,
        )
    except (ValueError, TypeError) as exc:
        raise _err(exc) from None


@register_method(
    "automation.delete",
    kind="write",
    description="删除工作流定义（连带其调度 job）。返回是否删到。",
    params_schema={
        "type": "object",
        "properties": {"def_id": {"type": "integer"}},
        "required": ["def_id"],
    },
    returns_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
)
async def automation_delete(params: Mapping[str, Any]) -> dict[str, Any]:
    from agent_service_v2 import workflow_store
    from agent_service_v2.workflow_scheduler import get_workflow_scheduler

    ok = await workflow_store.delete_def(int(params["def_id"]))
    if ok:
        # 摘掉 APS 上残留的 job，否则到点会 fire 一个已删除的 def
        # （reload 也会清，但那是下个轮询周期才生效）。
        try:
            await get_workflow_scheduler().reload()
        except Exception:  # noqa: BLE001 — 调度器未起不影响删除结果
            pass
    return {"ok": bool(ok)}


@register_method(
    "automation.runs",
    kind="read",
    description="列某工作流的运行历史（家族寻址，按开始时间倒序）。",
    params_schema={
        "type": "object",
        "properties": {
            "def_id": {"type": "integer"},
            "limit": {"type": "integer", "description": "默认 50"},
        },
        "required": ["def_id"],
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}}},
)
async def automation_runs(params: Mapping[str, Any]) -> dict[str, Any]:
    from agent_service_v2 import workflow_store

    items = await workflow_store.list_runs(int(params["def_id"]), limit=int(params.get("limit", 50)))
    return {"items": items}


@register_method(
    "automation.run_status",
    kind="read",
    description="取一条运行的完整状态与已跑节点结果。",
    params_schema={
        "type": "object",
        "properties": {
            "run_id": {"type": "integer"},
            "def_id": {"type": "integer", "description": "校验 run 属于该工作流（家族口径，可选）"},
        },
        "required": ["run_id"],
    },
    returns_schema={"type": "object"},
)
async def automation_run_status(params: Mapping[str, Any]) -> dict[str, Any]:
    from agent_service_v2 import workflow_store

    row = await workflow_store.get_run(
        int(params["run_id"]),
        family_of=int(params["def_id"]) if params.get("def_id") is not None else None,
    )
    if row is None:
        raise MethodError(f"run not found: {params['run_id']}", code="not_found")
    return row


@register_method(
    "automation.cancel",
    kind="write",
    description="请求取消一条运行（协作式停止；正在跑的节点会收到取消信号）。",
    params_schema={
        "type": "object",
        "properties": {"run_id": {"type": "integer"}},
        "required": ["run_id"],
    },
    returns_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
)
async def automation_cancel(params: Mapping[str, Any]) -> dict[str, Any]:
    from agent_service_v2 import workflow_store

    ok = await workflow_store.request_cancel(int(params["run_id"]))
    return {"ok": bool(ok)}