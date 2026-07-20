"""Host domain service (hosts / VMs / images) — read-only.

Storage-side read access for the host surface. VM lifecycle (create / terminal
/ port-forward) is owned by the external agent-compose runtime and is NOT
implemented here; this service only lists/reads records that the runtime (or an
internal report path) has persisted.

Multi-user isolation is enforced by ``user_id``. The VM ``access_token`` is a
secret and is always masked before leaving this layer.
"""
from __future__ import annotations

import uuid
from typing import Any

from .masking import has_secret, mask_secret
from .models_host import Host, Image, VirtualMachine

_PRIVILEGED_ROLES = {"admin", "enterprise"}


def _host_dict(h: Host) -> dict:
    return {
        "id": h.id,
        "user_id": str(h.user_id),
        "hostname": h.hostname,
        "arch": h.arch,
        "cores": h.cores,
        "weight": h.weight,
        "memory": h.memory,
        "disk": h.disk,
        "os": h.os,
        "external_ip": h.external_ip,
        "internal_ip": h.internal_ip,
        "version": h.version,
        "remark": h.remark,
        "created_at": h.created_at.isoformat() if h.created_at else None,
        "updated_at": h.updated_at.isoformat() if h.updated_at else None,
    }


def _vm_dict(v: VirtualMachine) -> dict:
    return {
        "id": v.id,
        "host_id": v.host_id,
        "user_id": str(v.user_id) if v.user_id else None,
        "model_id": str(v.model_id) if v.model_id else None,
        "environment_id": v.environment_id,
        "name": v.name,
        "hostname": v.hostname,
        "arch": v.arch,
        "cores": v.cores,
        "memory": v.memory,
        "os": v.os,
        "external_ip": v.external_ip,
        "internal_ip": v.internal_ip,
        "version": v.version,
        "repo_url": v.repo_url,
        "branch": v.branch,
        "git_identity_id": str(v.git_identity_id) if v.git_identity_id else None,
        "is_recycled": v.is_recycled,
        "conditions": v.conditions,
        # access_token is a secret: expose only presence + masked tail.
        "access_token_masked": mask_secret(v.access_token),
        "has_access_token": has_secret(v.access_token),
        "expired_at": v.expired_at.isoformat() if v.expired_at else None,
        "created_at": v.created_at.isoformat() if v.created_at else None,
        "updated_at": v.updated_at.isoformat() if v.updated_at else None,
    }


def _image_dict(i: Image) -> dict:
    return {
        "id": str(i.id),
        "user_id": str(i.user_id),
        "name": i.name,
        "remark": i.remark,
        "extension_package_id": i.extension_package_id,
        "extension_image_id": i.extension_image_id,
        "extension_version": i.extension_version,
        "created_at": i.created_at.isoformat() if i.created_at else None,
        "updated_at": i.updated_at.isoformat() if i.updated_at else None,
    }


def _maybe_uuid(value: Any) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


class HostService:
    """Read-only hosts/VMs/images with per-user isolation."""

    def _is_privileged(self, role: str | None) -> bool:
        return (role or "") in _PRIVILEGED_ROLES

    # ---- Hosts ------------------------------------------------------------
    async def list_hosts(self, user_id: str, *, role: str | None = None) -> list[dict]:
        query = (
            Host.all()
            if self._is_privileged(role)
            else Host.filter(user_id=uuid.UUID(user_id))
        )
        rows = await query.order_by("-created_at")
        return [_host_dict(r) for r in rows]

    # ---- VMs --------------------------------------------------------------
    async def get_vm(self, user_id: str, vm_id: str, *, role: str | None = None) -> dict | None:
        vm = await VirtualMachine.get_or_none(id=vm_id)
        if vm is None:
            return None
        if not self._is_privileged(role) and str(vm.user_id) != str(user_id):
            return None
        return _vm_dict(vm)

    async def list_vms(self, user_id: str, *, role: str | None = None) -> list[dict]:
        query = (
            VirtualMachine.all()
            if self._is_privileged(role)
            else VirtualMachine.filter(user_id=uuid.UUID(user_id))
        )
        rows = await query.order_by("-created_at")
        return [_vm_dict(r) for r in rows]

    # ---- Images -----------------------------------------------------------
    async def list_images(self, user_id: str, *, role: str | None = None) -> list[dict]:
        query = (
            Image.all()
            if self._is_privileged(role)
            else Image.filter(user_id=uuid.UUID(user_id))
        )
        rows = await query.order_by("-created_at")
        return [_image_dict(r) for r in rows]


host_service = HostService()
