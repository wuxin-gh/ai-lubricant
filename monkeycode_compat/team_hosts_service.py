"""Team-hosts / team-images domain service (storage only).

Team-scoped read/write for the MonkeyCode team-admin host surface. Host/VM
lifecycle is owned by the external agent-compose runtime — this layer only does
storage-side reads/writes and group association. Runtime-only fields (status,
life_time_seconds, ports, ...) are given sensible defaults; we never call
agent-compose from here.

Aggregation is team-wide: resources are collected across *all* members of the
current team (``user_id in <team member ids>``), not just the caller.

Secrets never leave in cleartext: ``VirtualMachine.access_token`` is masked via
``mask_secret`` before it leaves this layer.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from .masking import mask_secret
from .models import TeamGroup, TeamMember
from .models_host import Host, Image, VirtualMachine
from .models_team_admin import HostGroup, ImageGroup


# ── helpers ──────────────────────────────────────────────────────────────────


def _unix(dt: datetime | None) -> int | None:
    """Convert a datetime to unix seconds, or None if absent."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _maybe_uuid(value) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


def _group_dict(g: TeamGroup) -> dict:
    """A DomainTeamGroup: {id, name, created_at:unix, updated_at:unix}."""
    return {
        "id": str(g.id),
        "name": g.name,
        "created_at": _unix(g.created_at),
        "updated_at": _unix(g.updated_at),
    }


def _owner_dict(user_id) -> dict:
    return {"id": str(user_id) if user_id else "", "name": "", "type": "user"}


def _vm_dict(v: VirtualMachine) -> dict:
    """A DomainVirtualMachine. access_token is masked; runtime fields defaulted."""
    repo = None
    if v.repo_url:
        repo = {
            "url": v.repo_url,
            "filename": v.repo_filename,
            "branch": v.branch,
        }
    return {
        "id": v.id,
        "name": v.name,
        "hostname": v.hostname,
        "cores": v.cores,
        "memory": v.memory,
        "os": v.os,
        "version": v.version,
        "external_ip": v.external_ip,
        "host_id": v.host_id,
        "environment_id": v.environment_id,
        "life_time_seconds": 0,
        "git_identity": None,
        "ports": [],
        "repo": repo,
        "status": "online",
        "conditions": v.conditions or [],
        "access_token": mask_secret(v.access_token),
        "created_at": _unix(v.created_at),
        "owner": _owner_dict(v.user_id),
    }


def _host_dict(h: Host, groups: list[dict], vms: list[dict]) -> dict:
    """A DomainHost. status is a runtime-only field defaulted to "online"."""
    return {
        "id": h.id,
        "name": h.hostname,
        "arch": h.arch,
        "cores": h.cores,
        "memory": h.memory,
        "os": h.os,
        "version": h.version,
        "external_ip": h.external_ip,
        "weight": h.weight,
        "remark": h.remark,
        "default": False,
        "is_default": False,
        "status": "online",
        "owner": _owner_dict(h.user_id),
        "groups": groups,
        "virtualmachines": vms,
    }


def _image_dict(i: Image, groups: list[dict]) -> dict:
    """A DomainTeamImage."""
    return {
        "id": str(i.id),
        "name": i.name,
        "remark": i.remark,
        "created_at": _unix(i.created_at),
        "updated_at": _unix(i.updated_at),
        "groups": groups,
    }


async def _team_member_user_ids(team_id: str) -> list[uuid.UUID]:
    """Resolve the list of member ``user_id`` for the given team."""
    members = await TeamMember.filter(team_id=team_id)
    ids: list[uuid.UUID] = []
    for m in members:
        uid = _maybe_uuid(m.user_id)
        if uid is not None:
            ids.append(uid)
    return ids


async def _groups_for_host(host_id: str) -> list[dict]:
    """Resolve the DomainTeamGroup list linked to a host via HostGroup."""
    links = await HostGroup.filter(host_id=host_id)
    group_ids = [link.group_id for link in links]
    if not group_ids:
        return []
    groups = await TeamGroup.filter(id__in=group_ids)
    return [_group_dict(g) for g in groups]


async def _groups_for_image(image_id: uuid.UUID | str) -> list[dict]:
    """Resolve the DomainTeamGroup list linked to an image via ImageGroup."""
    links = await ImageGroup.filter(image_id=image_id)
    group_ids = [link.group_id for link in links]
    if not group_ids:
        return []
    groups = await TeamGroup.filter(id__in=group_ids)
    return [_group_dict(g) for g in groups]


# ── service ────────────────────────────────────────────────────────────────


class TeamHostsService:
    """Storage-side team hosts / images operations, aggregated team-wide."""

    # ---- hosts ---------------------------------------------------------------
    async def list_hosts(
        self, team_id: str, *, page: int = 1, size: int = 20, next_token: str | None = None
    ) -> dict:
        member_ids = await _team_member_user_ids(team_id)
        if not member_ids:
            return {"hosts": []}
        rows = await Host.filter(user_id__in=member_ids).order_by("-created_at")
        hosts: list[dict] = []
        for h in rows:
            groups = await _groups_for_host(h.id)
            vm_rows = await VirtualMachine.filter(host_id=h.id).order_by("-created_at")
            vms = [_vm_dict(v) for v in vm_rows]
            hosts.append(_host_dict(h, groups, vms))
        return {"hosts": hosts}

    async def install_command(self, team_id: str) -> dict:
        command = (
            "curl -fsSL https://install.example/agent.sh | sh -s -- "
            f"--team {team_id}"
        )
        return {"command": command}

    async def update_host(self, team_id: str, host_id: str, body: dict) -> dict | None:
        member_ids = await _team_member_user_ids(team_id)
        host = await Host.get_or_none(id=host_id)
        if host is None or host.user_id not in member_ids:
            return None
        if "remark" in body:
            host.remark = body.get("remark")
            await host.save()
        if "group_ids" in body:
            await self._set_host_groups(host_id, body.get("group_ids") or [])
        return {}

    async def delete_host(self, team_id: str, host_id: str) -> bool:
        member_ids = await _team_member_user_ids(team_id)
        host = await Host.get_or_none(id=host_id)
        if host is None or host.user_id not in member_ids:
            return False
        await HostGroup.filter(host_id=host_id).delete()
        await host.delete()
        return True

    async def _set_host_groups(self, host_id: str, group_ids: list[str]) -> None:
        """Overwrite the host↔group link set with the supplied group ids."""
        await HostGroup.filter(host_id=host_id).delete()
        seen: set[str] = set()
        for gid in group_ids:
            if not gid or gid in seen:
                continue
            seen.add(gid)
            await HostGroup.create(host_id=host_id, group_id=gid)

    # ---- images --------------------------------------------------------------
    async def list_images(self, team_id: str) -> dict:
        member_ids = await _team_member_user_ids(team_id)
        if not member_ids:
            return {"images": []}
        rows = await Image.filter(user_id__in=member_ids).order_by("-created_at")
        images: list[dict] = []
        for i in rows:
            groups = await _groups_for_image(i.id)
            images.append(_image_dict(i, groups))
        return {"images": images}

    async def create_image(self, team_id: str, user_id: str, body: dict) -> dict:
        image = await Image.create(
            user_id=uuid.UUID(str(user_id)),
            name=body.get("name") or "",
            remark=body.get("remark"),
        )
        await self._set_image_groups(image.id, body.get("group_ids") or [])
        groups = await _groups_for_image(image.id)
        return _image_dict(image, groups)

    async def update_image(self, team_id: str, image_id: str, body: dict) -> dict | None:
        member_ids = await _team_member_user_ids(team_id)
        image = await Image.get_or_none(id=image_id)
        if image is None or image.user_id not in member_ids:
            return None
        if "name" in body:
            image.name = body.get("name") or ""
        if "remark" in body:
            image.remark = body.get("remark")
        await image.save()
        if "group_ids" in body:
            await self._set_image_groups(image.id, body.get("group_ids") or [])
        groups = await _groups_for_image(image.id)
        return _image_dict(image, groups)

    async def delete_image(self, team_id: str, image_id: str) -> bool:
        member_ids = await _team_member_user_ids(team_id)
        image = await Image.get_or_none(id=image_id)
        if image is None or image.user_id not in member_ids:
            return False
        await ImageGroup.filter(image_id=image.id).delete()
        await image.delete()
        return True

    async def _set_image_groups(
        self, image_id: uuid.UUID | str, group_ids: list[str]
    ) -> None:
        """Overwrite the image↔group link set with the supplied group ids."""
        await ImageGroup.filter(image_id=image_id).delete()
        seen: set[str] = set()
        for gid in group_ids:
            if not gid or gid in seen:
                continue
            seen.add(gid)
            await ImageGroup.create(image_id=image_id, group_id=gid)


team_hosts_service = TeamHostsService()
