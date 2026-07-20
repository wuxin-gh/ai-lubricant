"""C-side host domain routes (``/api/v1/users/hosts``) — read-only.

Mirrors the read subset of the MonkeyCode host handler contract: host list, VM
list/info, image list. VM lifecycle (create / terminal / port-forward) is owned
by the external agent-compose runtime and is NOT exposed here — this domain is
read-only from our side. Storage only; never touches the model request pipeline.

NOTE: ``/vms/{vm_id}`` uses a distinct path segment from the host id routes, so
declaration order is safe.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from .deps import get_current_user
from .host_service import host_service
from .models import User

router = APIRouter(prefix="/api/v1/users/hosts", tags=["monkeycode-hosts"])


@router.get("")
async def list_hosts(user: User = Depends(get_current_user)) -> list[dict]:
    return await host_service.list_hosts(str(user.id), role=user.role)


@router.get("/vms")
async def list_vms(user: User = Depends(get_current_user)) -> list[dict]:
    return await host_service.list_vms(str(user.id), role=user.role)


@router.get("/vms/{vm_id}")
async def get_vm(vm_id: str, user: User = Depends(get_current_user)) -> dict:
    vm = await host_service.get_vm(str(user.id), vm_id, role=user.role)
    if vm is None:
        raise HTTPException(status_code=404, detail="虚拟机不存在或无权访问")
    return vm


@router.get("/images")
async def list_images(user: User = Depends(get_current_user)) -> list[dict]:
    return await host_service.list_images(str(user.id), role=user.role)
