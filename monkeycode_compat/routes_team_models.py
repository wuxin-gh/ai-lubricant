"""Team-models / OIDC / VM-idle-policy / license routes.

The team-admin surface lives under ``/api/v1/teams/*`` while the license status
endpoint lives under ``/api/v1/license/*``; the two share this router but do NOT
share a common prefix, so every path is written in full and no ``prefix`` is set
on the router.

All handlers are storage-side only. Health-check / OIDC-test endpoints issue a
minimal outbound HTTP probe (reachability only) and never touch the VM runtime.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request

from .deps import get_current_team_id
from .team_models_service import team_models_service

router = APIRouter(tags=["monkeycode-team-models"])


# ── models ────────────────────────────────────────────────────────────────────


@router.get("/api/v1/teams/models")
async def list_team_models(team_id: str = Depends(get_current_team_id)) -> dict:
    return await team_models_service.list_models(team_id)


@router.post("/api/v1/teams/models")
async def create_team_model(
    request: Request, team_id: str = Depends(get_current_team_id)
) -> dict:
    body = await request.json()
    return await team_models_service.create_model(team_id, body)


@router.put("/api/v1/teams/models/{model_id}")
async def update_team_model(
    model_id: str, request: Request, team_id: str = Depends(get_current_team_id)
) -> dict:
    body = await request.json()
    result = await team_models_service.update_model(team_id, model_id, body)
    if result is None:
        raise HTTPException(status_code=404, detail="模型不存在或无权访问")
    return result


@router.delete("/api/v1/teams/models/{model_id}")
async def delete_team_model(
    model_id: str, team_id: str = Depends(get_current_team_id)
) -> dict:
    ok = await team_models_service.delete_model(team_id, model_id)
    if not ok:
        raise HTTPException(status_code=404, detail="模型不存在或无权访问")
    return {}


@router.post("/api/v1/teams/models/health-check")
async def health_check_team_model(
    request: Request, team_id: str = Depends(get_current_team_id)
) -> dict:
    body = await request.json()
    return await team_models_service.health_check_adhoc(body)


@router.get("/api/v1/teams/models/{model_id}/health-check")
async def health_check_stored_team_model(
    model_id: str, team_id: str = Depends(get_current_team_id)
) -> dict:
    result = await team_models_service.health_check_stored(team_id, model_id)
    if result is None:
        raise HTTPException(status_code=404, detail="模型不存在或无权访问")
    return result


# ── OIDC ──────────────────────────────────────────────────────────────────────


@router.get("/api/v1/teams/oidc")
async def get_team_oidc(team_id: str = Depends(get_current_team_id)) -> dict:
    return await team_models_service.get_oidc(team_id)


@router.put("/api/v1/teams/oidc")
async def update_team_oidc(
    request: Request, team_id: str = Depends(get_current_team_id)
) -> dict:
    body = await request.json()
    return await team_models_service.upsert_oidc(team_id, body)


@router.post("/api/v1/teams/oidc/test")
async def test_team_oidc(
    request: Request, team_id: str = Depends(get_current_team_id)
) -> dict:
    body = await request.json()
    return await team_models_service.test_oidc(body)


# ── VM idle policy ──────────────────────────────────────────────────────────


@router.get("/api/v1/teams/task-vm-idle-policy")
async def get_task_vm_idle_policy(
    team_id: str = Depends(get_current_team_id),
) -> dict:
    result = await team_models_service.get_vm_idle_policy(team_id)
    if result is None:
        raise HTTPException(status_code=404, detail="团队不存在")
    return result


@router.put("/api/v1/teams/task-vm-idle-policy")
async def update_task_vm_idle_policy(
    request: Request, team_id: str = Depends(get_current_team_id)
) -> dict:
    body = await request.json()
    result = await team_models_service.update_vm_idle_policy(team_id, body)
    if result is None:
        raise HTTPException(status_code=404, detail="团队不存在")
    return result


# ── license ───────────────────────────────────────────────────────────────────


@router.get("/api/v1/license/status")
async def get_license_status(team_id: str = Depends(get_current_team_id)) -> dict:
    return await team_models_service.license_status(team_id)
