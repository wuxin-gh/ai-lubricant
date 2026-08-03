"""Editor-instance and multi-session control-plane routes.

An editor is a concrete provider instance. Sessions are pre-registered under
that editor and are not interchangeable with task/node session bindings.
"""
from __future__ import annotations

import hashlib
from fastapi import APIRouter, Depends, HTTPException, Request, Query
from pydantic import BaseModel, Field

from db import PostgresClient
from .deps import audit_user_action, get_current_user
from .models import User
from .node_client import get_local_node_client

router = APIRouter(prefix="/api/v1/users/editors", tags=["monkeycode-editors"])
admin_router = APIRouter(prefix="/api/v1/teams/editors", tags=["monkeycode-editor-admin"])


async def _require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user

_SESSION_SECRET_FIELDS = (
    "expected_client_id",
    "bootstrap_content_hash",
    "bootstrap_token_hash",
    "bootstrap_consumed",
)


def _redact_session(session: dict | None) -> dict | None:
    if not session:
        return session
    result = {k: v for k, v in session.items() if k not in _SESSION_SECRET_FIELDS}
    if "models" not in result:
        raw_models = result.pop("models_json", None)
        if isinstance(raw_models, str):
            import json

            try:
                raw_models = json.loads(raw_models)
            except (TypeError, ValueError):
                raw_models = []
        result["models"] = raw_models if isinstance(raw_models, list) else []
    return result


def _redact_sessions(sessions: list[dict]) -> list[dict]:
    return [_redact_session(s) for s in sessions]


class CreateEditorReq(BaseModel):
    provider: str
    project_id: str | None = None
    branch: str | None = None
    workdir: str | None = None
    node_id: str | None = None
    name: str | None = None
    prompt_id: str | None = None
    # Key 归属反转后编辑器不再持有父 Key（父 Key 在建 session 时选）。
    # 老客户端可能仍传该字段：接受并忽略一版，避免 422。
    parent_api_key_id: int | None = None
    mcp_config: list[dict] = Field(default_factory=list)
    skill_config: list[dict] = Field(default_factory=list)
    plugin_config: list[dict] = Field(default_factory=list)


def _redact_editor(editor: dict | None) -> dict | None:
    if not editor:
        return editor
    editor = dict(editor)
    editor["sessions"] = _redact_sessions(editor.get("sessions") or [])
    key_copy = editor.get("api_key_copy")
    if key_copy:
        key_copy = dict(key_copy)
        key_copy.pop("key", None)
        editor["api_key_copy"] = key_copy
    return editor


class UpdateEditorReq(BaseModel):
    name: str | None = None
    project_id: str | None = None
    branch: str | None = None
    workdir: str | None = None
    node_id: str | None = None
    prompt_id: str | None = None
    mcp_config: list[dict] | None = None
    skill_config: list[dict] | None = None
    plugin_config: list[dict] | None = None


class CreateSessionReq(BaseModel):
    model: str | None = None
    models: list[str] = Field(default_factory=list)
    parent_api_key_id: int | None = None
    usage_limit: dict | None = None
    expires_at: float | None = None
    expected_client_id: str | None = None
    first_content: str | None = None
    first_content_hash: str | None = None


class UpdateSessionReq(BaseModel):
    model: str


def _editor_gateway_endpoint(request: Request) -> str:
    """Return the gateway origin used by an editor runtime.

    A configured public origin is preferred for remote nodes; local requests
    derive the origin so development and reverse-proxy deployments work too.
    """
    from . import config

    origin = (config.settings.node_server_public_url or "").strip().rstrip("/")
    if not origin:
        origin = f"{request.url.scheme}://{request.url.netloc}"
    return origin + "/v1"


async def resolve_allowed_parent_key_ids(user_id: str) -> set[int]:
    """Parent keys a user may clone a session key from."""
    allowed = {
        int(row.get("id") or 0)
        for row in await PostgresClient.list_api_keys_by_user(str(user_id))
    }
    from .routes import resolve_system_api_key_for_user

    allowed.update(
        int(row.get("id") or 0)
        for row in await resolve_system_api_key_for_user(str(user_id))
    )
    return allowed


async def _editor_llm_config(
    editor: dict, request: Request, model: str | None, session: dict | None = None
) -> dict:
    """Build the runtime LLM config for a session.

    Key ownership is per session; the editor's own key is only a fallback for
    sessions created before the reversal (they have no key of their own).
    """
    key_id = (session or {}).get("api_key_id") or editor.get("api_key_id")
    if not key_id:
        raise HTTPException(status_code=503, detail="会话 API Key 不可用")
    key = await PostgresClient.get_api_key_by_id(int(key_id))
    if not key or key.get("disabled") or not str(key.get("key") or "").strip():
        raise HTTPException(status_code=503, detail="会话 API Key 已失效")
    return {
        "endpoint": _editor_gateway_endpoint(request),
        "api_key": str(key.get("key") or ""),
        "model": str(model or ""),
        "protocol": "responses" if editor.get("provider") == "codex" else "chat",
    }


@admin_router.get("")
async def admin_list_editors(
    project_id: str | None = None,
    provider: str | None = None,
    status: str | None = None,
    node_id: str | None = None,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    _: User = Depends(_require_admin),
) -> dict:
    rows = await PostgresClient.list_all_editors_for_admin(
        project_id=project_id, provider=provider, status=status, node_id=node_id, limit=limit, offset=offset
    )
    return rows


@admin_router.get("/{editor_id}")
async def admin_get_editor(editor_id: str, _: User = Depends(_require_admin)) -> dict:
    editor = await PostgresClient.get_editor_for_admin(editor_id)
    if not editor:
        raise HTTPException(status_code=404, detail="编辑器不存在")
    editor["sessions"] = _redact_sessions(await PostgresClient.list_editor_sessions(editor_id))
    return _redact_editor(editor)


@admin_router.post("/{editor_id}/sessions/{session_id}/close")
async def admin_close_editor_session(
    editor_id: str, session_id: str, request: Request, user: User = Depends(_require_admin)
) -> dict:
    session = await PostgresClient.get_editor_session(editor_id, session_id)
    if not session:
        raise HTTPException(status_code=404, detail="会话不存在")
    result = await PostgresClient.set_editor_session_status(editor_id, session_id, "closed")
    node_session_id = (session.get("node_session_id") or "").strip()
    if node_session_id:
        try:
            await get_local_node_client().delete_node_session(node_session_id)
        except Exception:
            pass
    await audit_user_action(
        request,
        user,
        "admin.editor.session.close",
        request_body={"editor_id": editor_id, "session_id": session_id},
        response={"closed": True},
    )
    return {"closed": bool(result), "session_id": session_id}


@admin_router.get("/{editor_id}/logs")
async def admin_editor_logs(
    editor_id: str,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    _: User = Depends(_require_admin),
) -> dict:
    return await PostgresClient.query_editor_request_logs_admin(editor_id, limit=limit, offset=offset)

@router.get("")
async def list_editors(user: User = Depends(get_current_user)) -> list[dict]:
    rows = await PostgresClient.list_editors_for_user(str(user.id))
    return [_redact_editor(row) for row in rows]


@router.post("")
async def create_editor(
    body: CreateEditorReq, request: Request, user: User = Depends(get_current_user)
) -> dict:
    try:
        payload = body.model_dump(exclude_none=True)
        payload.pop("parent_api_key_id", None)  # 兼容老客户端：字段已废弃，编辑器不再持有 Key。
        result = await PostgresClient.create_editor_only(
            {"owner_user_id": str(user.id), **payload}
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await audit_user_action(
        request,
        user,
        "editor.create",
        request_body={k: v for k, v in body.model_dump(exclude_none=True).items() if k != "parent_api_key_id"},
        response={"id": result["id"], "provider": result["provider"]},
    )
    return _redact_editor(result)


@router.get("/{editor_id}")
async def get_editor(editor_id: str, user: User = Depends(get_current_user)) -> dict:
    editor = await PostgresClient.get_editor_for_user(editor_id, str(user.id))
    if not editor:
        raise HTTPException(status_code=404, detail="编辑器不存在")
    editor["sessions"] = _redact_sessions(await PostgresClient.list_editor_sessions(editor_id))
    return _redact_editor(editor)


@router.patch("/{editor_id}")
async def update_editor(
    editor_id: str,
    body: UpdateEditorReq,
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    existing = await PostgresClient.get_editor_for_user(editor_id, str(user.id))
    if not existing:
        raise HTTPException(status_code=404, detail="编辑器不存在")
    patch = body.model_dump(exclude_none=True)
    if existing.get("provider") and "provider" in patch:
        # provider 属于编辑器身份，切换 provider 必须新建编辑器，不能就地改。
        raise HTTPException(status_code=400, detail="provider 不可修改，请新建编辑器")
    updated = await PostgresClient.update_editor_for_user(editor_id, str(user.id), patch)
    if not updated:
        raise HTTPException(status_code=409, detail="编辑器当前不可修改")

    # 配置改动必须重新下发给活着的 session runtime，否则运行态仍用旧配置。
    resync: dict[str, list[str]] = {"applied": [], "failed": []}

    # 项目提示词：写入编辑器工作目录的 CLAUDE.md / AGENTS.md（先持久化 prompt_id 再写文件）。
    if "prompt_id" in patch:
        prompt_id = (patch.get("prompt_id") or "").strip()
        if prompt_id:
            try:
                from . import project_prompt_store
                from .routes_editors_workspace import write_editor_prompt_file

                prompt = await project_prompt_store.get_prompt(prompt_id)
                if not prompt:
                    resync["failed"].append(f"prompt {prompt_id}: 提示词不存在")
                else:
                    filename = await write_editor_prompt_file(updated, prompt.get("content") or "")
                    resync["applied"].append(f"prompt:{filename}")
            except Exception as exc:  # noqa: BLE001 - 写文件失败要如实上报，不遮掩
                resync["failed"].append(f"prompt {prompt_id}: {exc}")

    config_changed = any(k in patch for k in ("mcp_config", "skill_config", "plugin_config"))
    if config_changed:
        client = get_local_node_client()
        sessions = await PostgresClient.list_editor_sessions(editor_id)
        for sess in sessions:
            if sess.get("status") not in ("active", "pending_first_request"):
                continue
            node_session_id = sess.get("node_session_id")
            if not node_session_id:
                continue
            try:
                if "mcp_config" in patch:
                    await client.apply_node_session_mcps(node_session_id, updated.get("mcp_config") or [])
                if "skill_config" in patch:
                    await client.apply_node_session_skills(node_session_id, updated.get("skill_config") or [])
                if "plugin_config" in patch:
                    await client.apply_node_session_plugins(node_session_id, updated.get("plugin_config") or [])
                await client.restart_node_session_runtime(node_session_id)
                resync["applied"].append(sess["id"])
            except Exception as exc:  # noqa: BLE001 - 下发失败要如实上报，不遮掩
                resync["failed"].append(f"{sess['id']}: {exc}")

    audit_patch = {
        key: value
        for key, value in patch.items()
        if key not in ("mcp_config", "skill_config", "plugin_config")
    }
    for key in ("mcp_config", "skill_config", "plugin_config"):
        if key in patch:
            audit_patch[f"{key}_count"] = len(patch[key] or [])
    await audit_user_action(
        request,
        user,
        "editor.update",
        request_body=audit_patch,
        response={"id": editor_id, "resync": resync},
    )
    updated["sessions"] = _redact_sessions(await PostgresClient.list_editor_sessions(editor_id))
    result = _redact_editor(updated)
    result["config_resync"] = resync
    return result


@router.post("/{editor_id}/sessions")
async def create_editor_session(
    editor_id: str,
    body: CreateSessionReq,
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    editor = await PostgresClient.get_editor_for_user(editor_id, str(user.id))
    if not editor:
        raise HTTPException(status_code=404, detail="编辑器不存在")
    return await _create_editor_session_core(editor_id, body, request, user, editor)


async def _create_editor_session_core(
    editor_id: str,
    body: CreateSessionReq,
    request: Request,
    user: User,
    editor: dict,
) -> dict:
    if editor["provider"] == "codex" and (not body.expected_client_id or not (body.first_content or body.first_content_hash)):
        raise HTTPException(status_code=422, detail="Codex 会话必须预注册 installation_id 和首条消息内容")
    if not body.parent_api_key_id:
        raise HTTPException(status_code=422, detail="创建会话必须选择父 API Key")
    if body.parent_api_key_id not in await resolve_allowed_parent_key_ids(str(user.id)):
        raise HTTPException(status_code=403, detail="无权使用该父 API Key")
    # 显式节点必须校验调用者权限，防止横向占用他人节点。
    node_id = (editor.get("node_id") or "").strip()
    if node_id:
        from .nodes_service import nodes_service

        if not await nodes_service.user_can_use_node(str(user.id), node_id):
            raise HTTPException(status_code=403, detail="无权使用该运行节点")
    models = [m for m in (body.models or []) if str(m).strip()]
    active_model = body.model or (models[0] if models else None)
    try:
        session = await PostgresClient.create_editor_session(
            editor_id,
            active_model,
            body.expected_client_id,
            body.first_content_hash or (
                hashlib.sha256(body.first_content.encode("utf-8")).hexdigest()
                if body.first_content else None
            ),
            parent_api_key_id=body.parent_api_key_id,
            usage_limit=body.usage_limit,
            expires_at=body.expires_at,
            models=models,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not session:
        raise HTTPException(status_code=409, detail="编辑器当前不可创建会话")
    try:
        llm_config = await _editor_llm_config(editor, request, active_model, session)
        dispatch = await get_local_node_client().dispatch_session(
            editor.get("node_id"),
            {
                "sessionId": session["id"],
                "editorId": editor_id,
                "editorSessionId": session["id"],
                "projectId": editor.get("project_id") or "",
                "provider": editor["provider"],
                "model": active_model or "",
                "llm": llm_config,
                "interactive": True,
                "deferStart": True,
                "tags": {"editor_workdir": editor.get("workdir") or f"editors/{editor_id}"},
                "git": {"branch": editor.get("branch") or ""},
                "mcps": editor.get("mcp_config") or [],
                "skills": editor.get("skill_config") or [],
                "plugins": editor.get("plugin_config") or [],
            },
        )
        if dispatch.get("accepted") is False:
            raise RuntimeError(dispatch.get("error") or "node rejected editor session")
        node_session_id = str(dispatch.get("sessionId") or dispatch.get("session_id") or session["id"])
        bound = await PostgresClient.bind_editor_session_node(
            editor_id,
            session["id"],
            node_session_id,
            body.expected_client_id if editor["provider"] == "codex" else None,
        )
        if bound:
            # 保留 create 返回的一次性 api_key_copy，绑定行不含该明文。
            key_copy = session.get("api_key_copy")
            session = bound
            if key_copy:
                session["api_key_copy"] = key_copy
        await get_local_node_client().start_node_session_runtime(node_session_id)
    except Exception as exc:
        await PostgresClient.set_editor_session_status(editor_id, session["id"], "error")
        raise HTTPException(status_code=503, detail=f"节点会话创建失败: {exc}") from exc
    await audit_user_action(
        request,
        user,
        "editor.session.create",
        request_body={
            "editor_id": editor_id,
            "model": active_model,
            "models": models,
            "parent_api_key_id": body.parent_api_key_id,
            "expected_client_id_present": bool(body.expected_client_id),
            "first_content_present": bool(body.first_content or body.first_content_hash),
        },
        response={"session_id": session["id"], "provider": editor["provider"]},
    )
    return {
        **_redact_session(session),
        "provider": editor["provider"],
    }


@router.get("/{editor_id}/sessions")
async def list_editor_sessions(editor_id: str, user: User = Depends(get_current_user)) -> list[dict]:
    editor = await PostgresClient.get_editor_for_user(editor_id, str(user.id))
    if not editor:
        raise HTTPException(status_code=404, detail="编辑器不存在")
    rows = await PostgresClient.list_editor_sessions(editor_id)
    for row in rows:
        row["provider"] = editor["provider"]
    return _redact_sessions(rows)


@router.post("/{editor_id}/sessions/{session_id}/api-key/disable")
async def disable_editor_session_api_key(
    editor_id: str,
    session_id: str,
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    result = await PostgresClient.disable_editor_session_api_key(
        editor_id, session_id, str(user.id)
    )
    if not result:
        raise HTTPException(status_code=404, detail="会话不存在或 API Key 不可用")
    from config import Config

    await Config.refresh_api_keys_cache()
    await audit_user_action(
        request,
        user,
        "editor.session.api_key.disable",
        request_body={"editor_id": editor_id, "session_id": session_id},
        response={"key_id": result["id"], "disabled": True},
    )
    return {"disabled": True, "key_id": result["id"], "version": result.get("version")}


@router.post("/{editor_id}/sessions/{session_id}/api-key/rotate")
async def rotate_editor_session_api_key(
    editor_id: str,
    session_id: str,
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    result = await PostgresClient.rotate_editor_session_api_key(
        editor_id, session_id, str(user.id)
    )
    if not result:
        raise HTTPException(status_code=404, detail="会话不存在或 API Key 不可用")
    from config import Config

    await Config.refresh_api_keys_cache()
    await audit_user_action(
        request,
        user,
        "editor.session.api_key.rotate",
        request_body={"editor_id": editor_id, "session_id": session_id},
        response={"key_id": result["id"], "version": result.get("version")},
    )
    key_value = result.get("key", "")
    return {
        "key_id": result["id"],
        "key": key_value,
        "version": result.get("version"),
        "key_masked": key_value[:7] + "..." + key_value[-4:] if len(key_value) > 12 else key_value,
    }


@router.post("/{editor_id}/api-key/disable")
async def disable_editor_api_key(
    editor_id: str,
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    result = await PostgresClient.disable_editor_api_key(editor_id, str(user.id))
    if not result:
        raise HTTPException(status_code=404, detail="编辑器不存在或 API Key 不可用")
    from config import Config
    await Config.refresh_api_keys_cache()
    await audit_user_action(
        request,
        user,
        "editor.api_key.disable",
        request_body={"editor_id": editor_id},
        response={"key_id": result["id"], "disabled": True},
    )
    return {"disabled": True, "key_id": result["id"], "version": result.get("version")}


@router.post("/{editor_id}/api-key/rotate")
async def rotate_editor_api_key(
    editor_id: str,
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    result = await PostgresClient.rotate_editor_api_key(editor_id, str(user.id))
    if not result:
        raise HTTPException(status_code=404, detail="编辑器不存在或 API Key 不可用")
    from config import Config
    await Config.refresh_api_keys_cache()
    await audit_user_action(
        request,
        user,
        "editor.api_key.rotate",
        request_body={"editor_id": editor_id},
        response={"key_id": result["id"], "version": result.get("version")},
    )
    return {
        "key_id": result["id"],
        "key": result.get("key"),
        "version": result.get("version"),
        "key_masked": result.get("key", "")[:7] + "..." + result.get("key", "")[-4:],
    }


@router.get("/{editor_id}/logs")
async def list_editor_request_logs(
    editor_id: str,
    editor_session_id: str | None = None,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user: User = Depends(get_current_user),
) -> dict:
    if not await PostgresClient.editor_belongs_to_user(editor_id, str(user.id)):
        raise HTTPException(status_code=404, detail="编辑器不存在")
    return await PostgresClient.query_editor_request_logs(
        editor_id,
        str(user.id),
        editor_session_id=editor_session_id,
        limit=limit,
        offset=offset,
    )


@router.get("/{editor_id}/logs/{log_id}")
async def get_editor_request_log(
    editor_id: str,
    log_id: int,
    user: User = Depends(get_current_user),
) -> dict:
    log = await PostgresClient.get_editor_request_log_detail(log_id, editor_id, str(user.id))
    if not log:
        raise HTTPException(status_code=404, detail="日志不存在")
    return log


@router.patch("/{editor_id}/sessions/{session_id}")
async def switch_editor_session_model(
    editor_id: str,
    session_id: str,
    body: UpdateSessionReq,
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    """Switch a session's model without recreating the editor.

    Mirrors the restart-with-new-config pattern: push the new LLM config
    (session-scoped key + gateway endpoint + new model) to the running runtime,
    restart it so the change is live, then persist the model. The DB is written
    last so a runtime failure does not leave a phantom model the runtime never
    actually loaded.
    """
    model = (body.model or "").strip()
    if not model:
        raise HTTPException(status_code=422, detail="model 不能为空")
    editor = await PostgresClient.get_editor_for_user(editor_id, str(user.id))
    session = await PostgresClient.get_editor_session(editor_id, session_id) if editor else None
    if not session:
        raise HTTPException(status_code=404, detail="会话不存在")
    if session.get("status") not in ("active", "pending_first_request"):
        raise HTTPException(status_code=409, detail="会话当前不可切换模型")
    node_session_id = (session.get("node_session_id") or "").strip()
    if not node_session_id:
        raise HTTPException(status_code=409, detail="会话尚未绑定运行时")
    llm_config = await _editor_llm_config(editor, request, model, session)
    client = get_local_node_client()
    try:
        await client.configure_node_session_llm(node_session_id, llm_config)
        await client.restart_node_session_runtime(node_session_id)
    except Exception as exc:  # noqa: BLE001 - 下发失败要如实上报，不写库
        raise HTTPException(status_code=503, detail=f"模型切换下发失败: {exc}") from exc
    updated = await PostgresClient.set_editor_session_model(editor_id, session_id, model)
    if not updated:
        raise HTTPException(status_code=409, detail="会话当前不可切换模型")
    await audit_user_action(
        request,
        user,
        "editor.session.switch_model",
        request_body={"editor_id": editor_id, "session_id": session_id, "model": model},
        response={"session_id": session_id, "model": model},
    )
    return {
        **_redact_session(updated),
        "provider": editor["provider"],
    }


@router.delete("/{editor_id}/sessions/{session_id}")
async def close_editor_session(
    editor_id: str,
    session_id: str,
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    editor = await PostgresClient.get_editor_for_user(editor_id, str(user.id))
    session = await PostgresClient.get_editor_session(editor_id, session_id) if editor else None
    if not session:
        raise HTTPException(status_code=404, detail="会话不存在")
    # DB state is closed first so no new gateway request can pass while release
    # is in flight; node runtime release is best-effort afterwards.
    node_session_id = (session.get("node_session_id") or "").strip()
    async with PostgresClient.pool.acquire() as conn:
        await conn.execute(
            "UPDATE editor_sessions SET status='closed', closed_at=COALESCE(closed_at, now()), updated_at=now() WHERE editor_id=$1 AND id=$2",
            editor_id,
            session_id,
        )
    if node_session_id:
        try:
            await get_local_node_client().delete_node_session(node_session_id)
        except Exception:
            # Node release is best-effort; the session is already closed in the
            # ledger and will be reaped by idle cleanup. Do not fail the API.
            pass
    await audit_user_action(
        request,
        user,
        "editor.session.close",
        request_body={"editor_id": editor_id, "session_id": session_id},
        response={"closed": True},
    )
    return {"closed": True, "session_id": session_id}


@router.delete("/{editor_id}")
async def delete_editor(
    editor_id: str,
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    sessions = await PostgresClient.list_editor_sessions(editor_id)
    ok = await PostgresClient.close_editor(editor_id, str(user.id))
    if not ok:
        raise HTTPException(status_code=404, detail="编辑器不存在")
    node_client = get_local_node_client()
    for session in sessions:
        node_session_id = (session.get("node_session_id") or "").strip()
        if not node_session_id:
            continue
        try:
            await node_client.delete_node_session(node_session_id)
        except Exception:
            # Editor history is already closed in the ledger. Runtime cleanup is
            # retried by the node/session reaper when a node is available again.
            pass
    await audit_user_action(
        request,
        user,
        "editor.delete",
        request_body={"editor_id": editor_id},
        response={"deleted": True},
    )
    return {"deleted": True, "editor_id": editor_id}
