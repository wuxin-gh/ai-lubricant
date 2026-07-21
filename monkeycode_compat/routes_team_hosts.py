"""Team-hosts / team-images routes (``/api/v1/teams/*``).

Storage-side only for the MonkeyCode team-admin host surface. Host/VM lifecycle
is owned by the external agent-compose runtime and is NOT driven here — these
handlers only persist records and manage group associations. Runtime-only fields
are defaulted in the service layer.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from .deps import get_current_team_id, get_current_user
from .models import User
from .team_hosts_service import team_hosts_service

router = APIRouter(prefix="/api/v1/teams", tags=["monkeycode-team-hosts"])


# ── hosts ─────────────────────────────────────────────────────────────────────


@router.get("/hosts")
async def list_team_hosts(
    page: int = Query(1),
    size: int = Query(20),
    next_token: str | None = Query(None),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    return await team_hosts_service.list_hosts(
        team_id, page=page, size=size, next_token=next_token
    )


@router.get("/hosts/install-command")
async def get_hosts_install_command(
    team_id: str = Depends(get_current_team_id),
) -> dict:
    return await team_hosts_service.install_command(team_id)


@router.put("/hosts/{host_id}")
async def update_team_host(
    host_id: str, request: Request, team_id: str = Depends(get_current_team_id)
) -> dict:
    body = await request.json()
    result = await team_hosts_service.update_host(team_id, host_id, body)
    if result is None:
        raise HTTPException(status_code=404, detail="主机不存在或无权访问")
    return result


@router.delete("/hosts/{host_id}")
async def delete_team_host(
    host_id: str, team_id: str = Depends(get_current_team_id)
) -> dict:
    ok = await team_hosts_service.delete_host(team_id, host_id)
    if not ok:
        raise HTTPException(status_code=404, detail="主机不存在或无权访问")
    return {}


# ── images ──────────────────────────────────────────────────────────────────


@router.get("/images")
async def list_team_images(team_id: str = Depends(get_current_team_id)) -> dict:
    return await team_hosts_service.list_images(team_id)


@router.post("/images")
async def create_team_image(
    request: Request,
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    body = await request.json()
    return await team_hosts_service.create_image(team_id, str(user.id), body)


@router.put("/images/{image_id}")
async def update_team_image(
    image_id: str, request: Request, team_id: str = Depends(get_current_team_id)
) -> dict:
    body = await request.json()
    result = await team_hosts_service.update_image(team_id, image_id, body)
    if result is None:
        raise HTTPException(status_code=404, detail="镜像不存在或无权访问")
    return result


@router.delete("/images/{image_id}")
async def delete_team_image(
    image_id: str, team_id: str = Depends(get_current_team_id)
) -> dict:
    ok = await team_hosts_service.delete_image(team_id, image_id)
    if not ok:
        raise HTTPException(status_code=404, detail="镜像不存在或无权访问")
    return {}
