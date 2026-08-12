"""C-side task domain routes (``/api/v1/users/tasks``).

Mirrors the MonkeyCode task handler contract so the ported frontend behaves
identically. Storage + orchestration weaving lives in ``task_service``; the
VM/agent runtime is external (agent-compose) and disabled by default, so task
creation degrades to storage-only cleanly.

Scope of this first slice: task CRUD (list / info / create / update / stop /
delete / stats). The realtime ``stream``/``control`` (WebSocket) and
speech-to-text surfaces depend on the agent-compose runtime + external ASR and
are layered on later without blocking this core.
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from .deps import audit_user_action, get_current_user, resolve_team_id
from .models import User
from .models_task import Task
from .resource_reference_service import resolve_prompt_for_user, resolve_reference_specs
from .task_service import task_service

router = APIRouter(prefix="/api/v1/users/tasks", tags=["monkeycode-tasks"])

_TASK_STATUSES = {"pending", "processing", "finished", "error"}


class TaskRepoReq(BaseModel):
    repo_url: str | None = None
    branch: str | None = None


class TaskExtraConfig(BaseModel):
    project_id: str | None = None
    issue_id: str | None = None
    skill_ids: list[str] | None = None
    plugin_ids: list[str] | None = None


class VMResource(BaseModel):
    core: int | None = 1
    memory: int | None = 1024
    life: int | None = None


class CreateTaskReq(BaseModel):
    content: str
    # The runtime is now a chosen agent-compose node (not a server-defined
    # image/host). ``node_id`` must be one the user's groups were granted; it is
    # occupied exclusively for the task's lifetime.
    node_id: str | None = None
    model_id: str | None = None
    git_identity_id: str | None = None
    repo: TaskRepoReq | None = None
    cli_name: str | None = None
    provider: str | None = None
    models: list[str] | None = None
    environment: dict[str, str] | None = None
    skill_config: list[dict] | None = None
    mcp_config: list[dict] | None = None
    plugin_config: list[dict] | None = None
    resource: VMResource | None = None
    extra: TaskExtraConfig | None = None
    system_prompt: str | None = None
    task_type: str | None = None
    sub_type: str | None = None
    # Provider/editor-defined mode id; empty means the editor's default.
    mode: str | None = None
    mode_label: str | None = None
    mode_capability_snapshot: dict | None = None
    task_role: str | None = None
    # Canonical Task key lineage. A runnable Task must choose a parent API Key;
    # a ``scope='task'`` child is minted from it and bound to this Task. Codex
    # Tasks additionally require ``expected_client_id`` + ``bootstrap_content``
    # so the first provider request can be matched against this Task only.
    parent_api_key_id: int | None = None
    usage_limit: dict | None = None
    expires_at: float | None = None
    expected_client_id: str | None = None
    bootstrap_content: str | None = None
    prompt_id: str | None = None


class UpdateTaskReq(BaseModel):
    title: str | None = None
    summary: str | None = None
    # Resource config hot-update. ``resource_id``-bearing entries are resolved
    # to server-trusted wire specs before persistence; full wire specs from
    # authorized callers pass through. Secrets are never rendered back.
    mcp_config: list[dict] | None = None
    skill_config: list[dict] | None = None
    plugin_config: list[dict] | None = None


class TaskAttachmentReq(BaseModel):
    url: str
    filename: str | None = None


class TaskMessageReq(BaseModel):
    content: str
    attachments: list[TaskAttachmentReq] | None = None


class TaskModelSwitchReq(BaseModel):
    model_id: str


class TaskRestartReq(BaseModel):
    # Historical Task contract: true resumes the provider conversation; false
    # starts with a clean runtime context while retaining the Task workspace and
    # its persisted resource/provider configuration.
    load_session: bool = True


def _dedup_by_name(items: list[dict]) -> list[dict]:
    """Drop duplicate resource entries by ``name`` (first wins; unnamed kept)."""
    seen: dict[str, dict] = {}
    unnamed: list[dict] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if name:
            seen.setdefault(name, dict(item))
        else:
            unnamed.append(dict(item))
    return unnamed + list(seen.values())


async def _resolve_task_resource_configs(
    user: User, req: dict, request: Request
) -> dict:
    """Resolve resource references into server-trusted wire specs.

    Folds ``extra.skill_ids`` / ``extra.plugin_ids`` into the matching
    ``*_config`` lists and resolves them alongside any explicit specs. A
    ``resource_id`` the caller cannot see is rejected (→ 403) before the task
    row is written. Returns the patch dict of resource keys to persist.
    """
    extra = req.get("extra") if isinstance(req.get("extra"), dict) else {}
    base_url = str(request.base_url).rstrip("/")
    team_id = await resolve_team_id(str(user.id))
    patch: dict = {}
    for ids_key, public_key, resource_type in (
        ("skill_ids", "skill_config", "skill"),
        ("plugin_ids", "plugin_config", "plugin"),
    ):
        bindings: list[dict] = [
            {"resource_id": str(rid)} for rid in (extra.get(ids_key) or []) if rid
        ]
        explicit = req.get(public_key)
        if isinstance(explicit, list):
            bindings.extend(dict(item) for item in explicit if isinstance(item, dict))
        if not bindings:
            continue
        try:
            resolved = await resolve_reference_specs(
                str(user.id), team_id, resource_type, bindings, request_base_url=base_url,
            )
        except ValueError as exc:
            raise HTTPException(status_code=403, detail=f"资源未授权或配置无效: {exc}") from exc
        patch[public_key] = _dedup_by_name(resolved)
    mcp_explicit = req.get("mcp_config")
    if isinstance(mcp_explicit, list) and mcp_explicit:
        try:
            patch["mcp_config"] = _dedup_by_name(await resolve_reference_specs(
                str(user.id), team_id, "mcp", mcp_explicit, request_base_url=base_url,
            ))
        except ValueError as exc:
            raise HTTPException(status_code=403, detail=f"资源未授权或配置无效: {exc}") from exc
    return patch


def _audit_resource_counts(req: dict) -> dict:
    """Audit bodies never carry full wire specs — only per-kind counts."""
    out = dict(req)
    for key in ("mcp_config", "skill_config", "plugin_config"):
        if key in out:
            out[key] = len(out[key] or []) if isinstance(out.get(key), list) else 0
    return out


@router.get("/legacy-session/{session_id}")
async def resolve_legacy_task_session(
    session_id: str, user: User = Depends(get_current_user)
) -> dict:
    """Resolve a deployed editor-session bookmark to its canonical Task."""
    query = Task.filter(source_editor_session_id=session_id, deleted_at=None)
    if user.role not in ("admin", "enterprise"):
        query = query.filter(user_id=user.id)
    task = await query.order_by("-created_at").first()
    if task is None:
        raise HTTPException(status_code=404, detail="旧会话尚未迁移为任务")
    return {"task_id": str(task.id)}


@router.get("")
async def list_tasks(
    user: User = Depends(get_current_user),
    page: int = Query(1, ge=1),
    page_size: int = Query(24, ge=1, le=200),
    # The frontend project tab sends ``size``; keep it as an alias for
    # ``page_size`` so both spellings work (``size`` wins when provided).
    size: int | None = Query(None, ge=1, le=200),
    project_id: str | None = Query(None),
    status: str | None = Query(None),
) -> dict:
    if project_id is not None:
        project_id = project_id.strip()
        if not project_id:
            project_id = None
        else:
            try:
                uuid.UUID(project_id)
            except (ValueError, TypeError):
                raise HTTPException(status_code=400, detail="project_id 格式不正确")
    statuses: list[str] | None = None
    if status is not None:
        statuses = [item.strip().lower() for item in status.split(",") if item.strip()]
        invalid = sorted(set(statuses) - _TASK_STATUSES)
        if invalid:
            raise HTTPException(
                status_code=400,
                detail=f"不支持的任务状态: {', '.join(invalid)}",
            )
        if not statuses:
            statuses = None
    result = await task_service.list_tasks(
        str(user.id),
        role=user.role,
        page=page,
        page_size=size or page_size,
        project_id=project_id,
        statuses=statuses,
    )
    return {
        "total": result.total,
        "page": result.page,
        "page_size": result.page_size,
        "rows": result.rows,
    }


@router.get("/{task_id}")
async def get_task(task_id: str, user: User = Depends(get_current_user)) -> dict:
    task = await task_service.get_task(str(user.id), task_id, role=user.role)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return task


@router.post("")
async def create_task(
    body: CreateTaskReq, request: Request, user: User = Depends(get_current_user)
) -> dict:
    payload = body.model_dump(exclude_none=True)
    # Resolve resource references to trusted wire specs before persistence, so
    # unauthorized ids never reach the row or the node dispatch payload.
    payload.update(await _resolve_task_resource_configs(user, payload, request))
    # Resolve an optional project prompt. The dispatch session has no prompt
    # slot, so — matching the webhook review path — the granted prompt's content
    # is prepended to the task body. ``prompt_id`` itself is not persisted.
    prompt_id = (payload.pop("prompt_id", None) or "").strip()
    if prompt_id:
        team_id = await resolve_team_id(str(user.id))
        provider = (payload.get("provider") or payload.get("cli_name") or "").strip().lower()
        prompt = await resolve_prompt_for_user(str(user.id), team_id, prompt_id, provider)
        if not prompt:
            raise HTTPException(status_code=403, detail="提示词未授权或不适用该执行客户端")
        prefix = str(prompt.get("content") or "").strip()
        if prefix:
            payload["content"] = f"{prefix}\n\n{payload.get('content', '')}".strip()
    try:
        result = await task_service.create_task(str(user.id), payload)
    except ValueError as exc:
        reason = str(exc)
        detail = {
            "content_required": "缺少任务内容",
            "node_required": "请选择一个执行节点",
            "node_forbidden": "无权使用该节点（不在你所属分组的授权范围内）",
            "node_occupied": "该节点已被占用，请选择其它空闲节点",
            "parent_api_key_required": "运行任务需要选择一个父 API Key",
            "parent_api_key_invalid": "父 API Key 不可用或已停用",
            "codex_bootstrap_required": "Codex 任务需预注册客户端实例与首条内容",
        }.get(reason, "创建任务失败")
        status_code = (
            409 if reason == "node_occupied"
            else 403 if reason in ("node_forbidden", "parent_api_key_required")
            else 400
        )
        raise HTTPException(status_code=status_code, detail=detail) from exc
    # The create response may include a one-time plaintext ``api_key``; the
    # audit log must not retain it. Resource wire specs are also redacted —
    # only per-kind counts are audited.
    masked_response = {k: v for k, v in result.items() if k != "api_key"}
    if "api_key" in result:
        masked_response["api_key"] = {**result["api_key"], "key": "<redacted>"}
    await audit_user_action(
        request, user, "task.create",
        request_body=_audit_resource_counts(payload), response=masked_response,
    )
    return result


# NOTE: ``PUT /stop`` MUST be declared before ``PUT /{task_id}``; otherwise the
# path param route captures "stop" as a task id.
@router.put("/stop")
async def stop_task(
    request: Request, task_id: str = Query(...), user: User = Depends(get_current_user)
) -> dict:
    ok = await task_service.stop_task(str(user.id), task_id, role=user.role)
    if not ok:
        raise HTTPException(status_code=404, detail="任务不存在")
    await audit_user_action(
        request, user, "task.stop", request_body={"task_id": task_id}, response={"ok": True},
    )
    return {"ok": True}


@router.put("/{task_id}")
async def update_task(
    task_id: str, body: UpdateTaskReq, request: Request, user: User = Depends(get_current_user)
) -> dict:
    fields = body.model_dump(exclude_none=True)
    # Hot-update resource configs resolve the same way as create: resource_id
    # refs become trusted specs; unauthorized ids are rejected before persist.
    fields.update(await _resolve_task_resource_configs(user, fields, request))
    result = await task_service.update_task(
        str(user.id), task_id, fields, role=user.role
    )
    if result is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    await audit_user_action(
        request, user, "task.update",
        request_body={"task_id": task_id, **_audit_resource_counts(fields)},
        response=result,
    )
    return result


@router.delete("/{task_id}")
async def delete_task(
    task_id: str, request: Request, user: User = Depends(get_current_user)
) -> dict:
    ok = await task_service.delete_task(str(user.id), task_id, role=user.role)
    if not ok:
        raise HTTPException(status_code=404, detail="任务不存在")
    await audit_user_action(
        request, user, "task.delete", request_body={"task_id": task_id}, response={"deleted": True},
    )
    return {"deleted": True}


@router.post("/{task_id}/messages")
async def send_task_message(
    task_id: str,
    body: TaskMessageReq,
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    try:
        result = await task_service.send_task_message(
            str(user.id),
            task_id,
            body.content,
            attachments=[item.model_dump() for item in (body.attachments or [])],
            role=user.role,
        )
    except ValueError as exc:
        reason = str(exc)
        status = 404 if reason == "task_not_found" else 409 if reason == "runtime_not_bound" else 422
        detail = "任务不存在" if status == 404 else "任务当前没有可用运行时" if status == 409 else "消息不能为空"
        raise HTTPException(status_code=status, detail=detail) from exc
    await audit_user_action(
        request, user, "task.message",
        request_body={
            "task_id": task_id,
            "content_length": len(body.content or ""),
            "attachment_count": len(body.attachments or []),
        },
        response=result,
    )
    return result


@router.post("/{task_id}/cancel")
async def cancel_task_turn(
    task_id: str,
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    try:
        result = await task_service.cancel_task_turn(str(user.id), task_id, role=user.role)
    except ValueError as exc:
        reason = str(exc)
        status = 404 if reason == "task_not_found" else 409
        detail = "任务不存在" if status == 404 else "任务当前没有可用运行时"
        raise HTTPException(status_code=status, detail=detail) from exc
    await audit_user_action(request, user, "task.cancel", request_body={"task_id": task_id}, response=result)
    return result


@router.post("/{task_id}/model")
async def switch_task_model(
    task_id: str,
    body: TaskModelSwitchReq,
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    try:
        result = await task_service.switch_task_model(
            str(user.id), task_id, body.model_id, role=user.role
        )
    except ValueError as exc:
        reason = str(exc)
        status = 404 if reason == "task_not_found" else 400
        detail = "任务不存在" if status == 404 else "请选择一个模型"
        raise HTTPException(status_code=status, detail=detail) from exc
    await audit_user_action(
        request, user, "task.model_switch",
        request_body={"task_id": task_id, "model_id": body.model_id}, response=result,
    )
    return result


@router.post("/{task_id}/restart")
async def restart_task_runtime(
    task_id: str,
    request: Request,
    body: TaskRestartReq | None = None,
    user: User = Depends(get_current_user),
) -> dict:
    load_session = body.load_session if body is not None else True
    try:
        result = await task_service.restart_task_runtime(
            str(user.id), task_id, load_session=load_session, role=user.role
        )
    except ValueError as exc:
        reason = str(exc)
        status = 404 if reason == "task_not_found" else 409
        detail = "任务不存在" if status == 404 else "任务当前没有可用运行时"
        raise HTTPException(status_code=status, detail=detail) from exc
    await audit_user_action(
        request, user, "task.restart",
        request_body={"task_id": task_id, "load_session": load_session}, response=result,
    )
    return result


@router.post("/{task_id}/api-key/disable")
async def disable_task_api_key(
    task_id: str,
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    try:
        result = await task_service.disable_task_api_key(str(user.id), task_id, role=user.role)
    except ValueError as exc:
        reason = str(exc)
        status = 404 if reason == "task_not_found" else 409
        detail = "任务不存在" if status == 404 else "任务没有可用的 API Key"
        raise HTTPException(status_code=status, detail=detail) from exc
    await audit_user_action(
        request, user, "task.api-key.disable",
        request_body={"task_id": task_id}, response=result,
    )
    return result


@router.post("/{task_id}/api-key/rotate")
async def rotate_task_api_key(
    task_id: str,
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    try:
        result = await task_service.rotate_task_api_key(str(user.id), task_id, role=user.role)
    except ValueError as exc:
        reason = str(exc)
        status = (
            404 if reason == "task_not_found"
            else 409 if reason == "runtime_not_bound"
            else 400
        )
        detail = (
            "任务不存在" if status == 404
            else "任务当前没有可用运行时，无法轮换 Key" if status == 409
            else "任务没有可用的 API Key"
        )
        raise HTTPException(status_code=status, detail=detail) from exc
    # The rotate response carries a one-time plaintext key; redact it from audit.
    masked = {k: v for k, v in result.items() if k != "key"}
    masked["key"] = "<redacted>"
    await audit_user_action(
        request, user, "task.api-key.rotate",
        request_body={"task_id": task_id}, response=masked,
    )
    return result


@router.get("/{task_id}/events/history")
async def list_task_events_history(
    task_id: str,
    before: int | None = Query(None, ge=1),
    limit: int = Query(50, ge=1, le=200),
    user: User = Depends(get_current_user),
) -> dict:
    """Replay persisted task events (conversation history, newest-first cursor).

    The live ``GET /{task_id}/events`` stream is fire-and-forget; this endpoint
    paginates the durable ``mc_task_events`` rows so a reconnecting client can
    show prior turns. ``before`` is an exclusive seq upper bound.
    """
    return await task_service.list_task_events(
        str(user.id), task_id, before=before, limit=limit, role=user.role
    )


@router.get("/{task_id}/events")
async def stream_task_events(task_id: str, user: User = Depends(get_current_user)):
    import json as _json
    from fastapi.responses import StreamingResponse

    # Resolve ownership/runtime before opening the response so invalid tasks get
    # a normal HTTP status instead of a late error inside an SSE stream.
    try:
        events = task_service.task_events(str(user.id), task_id, role=user.role)
        first = await events.__anext__()
    except ValueError as exc:
        reason = str(exc)
        status = 404 if reason == "task_not_found" else 409
        detail = "任务不存在" if status == 404 else "任务当前没有可用运行时"
        raise HTTPException(status_code=status, detail=detail) from exc
    except StopAsyncIteration:
        first = None

    async def event_generator():
        yield ": ok\n\n"
        try:
            if first is not None:
                kind = first.get("kind")
                name = "agent_event" if kind == "structured" else kind or "message"
                yield f"event: {name}\ndata: {_json.dumps(first, ensure_ascii=False)}\n\n"
            async for event in events:
                kind = event.get("kind")
                name = "agent_event" if kind == "structured" else kind or "message"
                yield f"event: {name}\ndata: {_json.dumps(event, ensure_ascii=False)}\n\n"
                if kind == "result":
                    break
        except Exception as exc:  # noqa: BLE001
            yield f"event: error\ndata: {_json.dumps({'message': str(exc)}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


@router.get("/{task_id}/stats")
async def task_stats(task_id: str, user: User = Depends(get_current_user)) -> dict:
    return await task_service.task_stats(str(user.id), task_id, role=user.role)


@router.get("/{task_id}/logs")
async def list_task_request_logs(
    task_id: str,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user: User = Depends(get_current_user),
) -> dict:
    try:
        return await task_service.list_task_request_logs(
            str(user.id), task_id, limit=limit, offset=offset, role=user.role
        )
    except ValueError as exc:
        if str(exc) == "task_not_found":
            raise HTTPException(status_code=404, detail="任务不存在")
        raise


@router.get("/{task_id}/logs/{log_id}")
async def get_task_request_log(
    task_id: str,
    log_id: int,
    user: User = Depends(get_current_user),
) -> dict:
    try:
        log = await task_service.get_task_request_log_detail(
            str(user.id), task_id, log_id, role=user.role
        )
    except ValueError as exc:
        if str(exc) == "task_not_found":
            raise HTTPException(status_code=404, detail="任务不存在")
        raise
    if log is None:
        raise HTTPException(status_code=404, detail="日志不存在")
    return log
