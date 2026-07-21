"""Team-models / OIDC / VM-idle-policy / license domain service (storage only).

Pure storage + configuration for the MonkeyCode team-admin surface. This layer
never touches the VM runtime: the VM-idle-policy endpoints only read/write the
``mc_teams`` config columns, and the health-check probes only issue a minimal
outbound HTTP request to verify reachability.

Secrets never leave in cleartext: ``TeamModel.api_key`` is masked via
``mask_key`` and ``TeamOIDCConfig.client_secret`` is reduced to a boolean
presence flag (``has_client_secret``).
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from .masking import mask_key
from .models import Team, TeamGroup, TeamMember
from .models_team_admin import TeamModel, TeamModelGroup, TeamOIDCConfig

_PROBE_TIMEOUT_SECONDS = 10


# ── helpers ──────────────────────────────────────────────────────────────────


def _unix(dt: datetime | None) -> int | None:
    """Convert a datetime to unix seconds, or None if absent."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _is_masked_key(value: str | None) -> bool:
    """Return whether a supplied api_key looks like our own masked form.

    ``mask_key`` produces ``prefix***`` or ``prefix***suffix``; an incoming
    value containing ``***`` is treated as the unchanged masked value and must
    not overwrite the stored secret.
    """
    return bool(value) and "***" in value


def _group_dict(g: TeamGroup) -> dict:
    return {
        "id": str(g.id),
        "name": g.name,
        "created_at": _unix(g.created_at),
        "updated_at": _unix(g.updated_at),
    }


def _model_dict(m: TeamModel, groups: list[dict]) -> dict:
    return {
        "id": str(m.id),
        "provider": m.provider,
        "model": m.model,
        "base_url": m.base_url,
        "api_key": mask_key(m.api_key or ""),
        "interface_type": m.interface_type,
        "temperature": m.temperature,
        "support_image": m.support_image,
        "remark": m.remark,
        "is_hidden": m.is_hidden,
        "groups": groups,
        "last_check_at": _unix(m.last_check_at),
        "last_check_success": m.last_check_success,
        "last_check_error": m.last_check_error,
        "created_at": _unix(m.created_at),
        "updated_at": _unix(m.updated_at),
    }


def _oidc_dict(c: TeamOIDCConfig | None, team_id: str) -> dict:
    if c is None:
        return {
            "id": "",
            "team_id": team_id,
            "issuer": "",
            "client_id": "",
            "has_client_secret": False,
            "display_name": "",
            "scopes": "",
            "email_domain": "",
            "enabled": False,
            "allow_password_login": True,
            "auto_create_member": False,
            "login_url": "",
            "redirect_uri": "",
        }
    return {
        "id": str(c.id),
        "team_id": str(c.team_id),
        "issuer": c.issuer or "",
        "client_id": c.client_id or "",
        "has_client_secret": bool(c.client_secret),
        "display_name": c.display_name or "",
        "scopes": c.scopes or "",
        "email_domain": c.email_domain or "",
        "enabled": c.enabled,
        "allow_password_login": c.allow_password_login,
        "auto_create_member": c.auto_create_member,
        "login_url": "",
        "redirect_uri": "",
    }


def _policy_dict(team: Team) -> dict:
    sleep_seconds = team.task_vm_sleep_seconds
    recycle_seconds = team.task_vm_recycle_seconds
    return {
        "team_id": str(team.id),
        "sleep_enabled": team.task_vm_sleep_enabled,
        "sleep_seconds": sleep_seconds,
        "recycle_enabled": team.task_vm_recycle_enabled,
        "recycle_seconds": recycle_seconds,
        "task_concurrency_limit": team.task_concurrency_limit,
        "effective_sleep_seconds": sleep_seconds,
        "effective_recycle_seconds": recycle_seconds,
        "sleep_inherited": False,
        "recycle_inherited": False,
    }


async def _groups_for_model(model_id: uuid.UUID | str) -> list[dict]:
    """Resolve the DomainTeamGroup list linked to a model via TeamModelGroup."""
    links = await TeamModelGroup.filter(model_id=model_id)
    group_ids = [link.group_id for link in links]
    if not group_ids:
        return []
    groups = await TeamGroup.filter(id__in=group_ids)
    return [_group_dict(g) for g in groups]


async def _probe(url: str, api_key: str | None, payload: dict | None) -> tuple[bool, str]:
    """Issue a minimal outbound HTTP probe. 2xx => success. Never raises."""
    import aiohttp

    try:
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        timeout = aiohttp.ClientTimeout(total=_PROBE_TIMEOUT_SECONDS)
        method = "POST" if payload is not None else "GET"
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.request(
                method, url, json=payload, headers=headers
            ) as resp:
                if 200 <= resp.status < 300:
                    return True, ""
                text = ""
                try:
                    text = await resp.text()
                except Exception:  # pragma: no cover - defensive
                    text = ""
                return False, f"HTTP {resp.status}: {text[:512]}"
    except Exception as exc:  # noqa: BLE001 - any failure is a probe failure
        return False, str(exc)


def _chat_probe_url(base_url: str, interface_type: str | None) -> tuple[str, dict]:
    """Build the probe URL + minimal body for a given interface type."""
    base = (base_url or "").rstrip("/")
    if interface_type == "anthropic":
        # Avoid double /v1 when base already carries it.
        if base.endswith("/v1"):
            url = f"{base}/messages"
        else:
            url = f"{base}/v1/messages"
        body = {
            "model": "probe",
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "ping"}],
        }
        return url, body
    # openai chat/responses: default to chat/completions.
    if base.endswith("/v1"):
        url = f"{base}/chat/completions"
    elif base.endswith("/chat/completions"):
        url = base
    else:
        url = f"{base}/v1/chat/completions"
    body = {
        "model": "probe",
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
    }
    return url, body


# ── service ────────────────────────────────────────────────────────────────


class TeamModelsService:
    """Storage-side team models / OIDC / VM-idle-policy / license operations."""

    # ---- models ---------------------------------------------------------------
    async def list_models(self, team_id: str) -> dict:
        rows = await TeamModel.filter(team_id=team_id, is_deleted=False).order_by(
            "-created_at"
        )
        models = []
        for m in rows:
            groups = await _groups_for_model(m.id)
            models.append(_model_dict(m, groups))
        return {"models": models}

    async def create_model(self, team_id: str, body: dict) -> dict:
        m = await TeamModel.create(
            team_id=team_id,
            provider=body.get("provider") or "",
            model=body.get("model") or "",
            base_url=body.get("base_url") or "",
            api_key=body.get("api_key"),
            interface_type=body.get("interface_type") or "openai_chat",
            temperature=body.get("temperature"),
            support_image=bool(body.get("support_image", False)),
            remark=body.get("remark"),
        )
        await self._set_groups(m.id, body.get("group_ids") or [])
        groups = await _groups_for_model(m.id)
        return _model_dict(m, groups)

    async def update_model(self, team_id: str, model_id: str, body: dict) -> dict | None:
        m = await TeamModel.get_or_none(id=model_id, team_id=team_id, is_deleted=False)
        if m is None:
            return None
        if "provider" in body:
            m.provider = body.get("provider") or ""
        if "model" in body:
            m.model = body.get("model") or ""
        if "base_url" in body:
            m.base_url = body.get("base_url") or ""
        if "interface_type" in body:
            m.interface_type = body.get("interface_type") or "openai_chat"
        if "temperature" in body:
            m.temperature = body.get("temperature")
        if "support_image" in body:
            m.support_image = bool(body.get("support_image"))
        if "remark" in body:
            m.remark = body.get("remark")
        # api_key: only update when a real, non-masked value is supplied.
        api_key = body.get("api_key")
        if api_key and not _is_masked_key(api_key):
            m.api_key = api_key
        await m.save()
        if "group_ids" in body:
            await self._set_groups(m.id, body.get("group_ids") or [])
        groups = await _groups_for_model(m.id)
        return _model_dict(m, groups)

    async def delete_model(self, team_id: str, model_id: str) -> bool:
        m = await TeamModel.get_or_none(id=model_id, team_id=team_id, is_deleted=False)
        if m is None:
            return False
        m.is_deleted = True
        await m.save()
        return True

    async def _set_groups(self, model_id: uuid.UUID | str, group_ids: list[str]) -> None:
        """Overwrite the model↔group link set with the supplied group ids."""
        await TeamModelGroup.filter(model_id=model_id).delete()
        seen: set[str] = set()
        for gid in group_ids:
            if not gid or gid in seen:
                continue
            seen.add(gid)
            await TeamModelGroup.create(model_id=model_id, group_id=gid)

    # ---- health-check ---------------------------------------------------------
    async def health_check_adhoc(self, body: dict) -> dict:
        url, payload = _chat_probe_url(
            body.get("base_url") or "", body.get("interface_type")
        )
        success, error = await _probe(url, body.get("api_key"), payload)
        return {"success": success, "error": error}

    async def health_check_stored(self, team_id: str, model_id: str) -> dict | None:
        m = await TeamModel.get_or_none(id=model_id, team_id=team_id, is_deleted=False)
        if m is None:
            return None
        url, payload = _chat_probe_url(m.base_url, m.interface_type)
        success, error = await _probe(url, m.api_key, payload)
        m.last_check_at = datetime.now(timezone.utc)
        m.last_check_success = success
        m.last_check_error = error or None
        await m.save()
        return {"success": success, "error": error}

    # ---- OIDC -----------------------------------------------------------------
    async def get_oidc(self, team_id: str) -> dict:
        c = await TeamOIDCConfig.filter(team_id=team_id).first()
        return {"config": _oidc_dict(c, team_id)}

    async def upsert_oidc(self, team_id: str, body: dict) -> dict:
        c = await TeamOIDCConfig.filter(team_id=team_id).first()
        client_secret = body.get("client_secret")
        if c is None:
            c = await TeamOIDCConfig.create(
                team_id=team_id,
                issuer=body.get("issuer"),
                client_id=body.get("client_id"),
                client_secret=client_secret or None,
                display_name=body.get("display_name"),
                scopes=body.get("scopes"),
                email_domain=body.get("email_domain"),
                enabled=bool(body.get("enabled", False)),
                allow_password_login=bool(body.get("allow_password_login", True)),
                auto_create_member=bool(body.get("auto_create_member", False)),
            )
        else:
            c.issuer = body.get("issuer")
            c.client_id = body.get("client_id")
            if client_secret:
                c.client_secret = client_secret
            c.display_name = body.get("display_name")
            if "scopes" in body:
                c.scopes = body.get("scopes")
            if "email_domain" in body:
                c.email_domain = body.get("email_domain")
            if "enabled" in body:
                c.enabled = bool(body.get("enabled"))
            if "allow_password_login" in body:
                c.allow_password_login = bool(body.get("allow_password_login"))
            if "auto_create_member" in body:
                c.auto_create_member = bool(body.get("auto_create_member"))
            await c.save()
        return {"config": _oidc_dict(c, team_id)}

    async def test_oidc(self, body: dict) -> dict:
        issuer = (body.get("issuer") or "").rstrip("/")
        url = f"{issuer}/.well-known/openid-configuration"
        success, error = await _probe(url, None, None)
        message = "OIDC issuer reachable" if success else error
        return {"success": success, "message": message, "issuer": body.get("issuer") or ""}

    # ---- VM idle policy -------------------------------------------------------
    async def get_vm_idle_policy(self, team_id: str) -> dict | None:
        team = await Team.get_or_none(id=team_id)
        if team is None:
            return None
        return _policy_dict(team)

    async def update_vm_idle_policy(self, team_id: str, body: dict) -> dict | None:
        team = await Team.get_or_none(id=team_id)
        if team is None:
            return None
        if "sleep_enabled" in body:
            team.task_vm_sleep_enabled = bool(body.get("sleep_enabled"))
        if "sleep_seconds" in body:
            team.task_vm_sleep_seconds = int(body.get("sleep_seconds") or 0)
        if "recycle_enabled" in body:
            team.task_vm_recycle_enabled = bool(body.get("recycle_enabled"))
        if "recycle_seconds" in body:
            team.task_vm_recycle_seconds = int(body.get("recycle_seconds") or 0)
        if "task_concurrency_limit" in body:
            team.task_concurrency_limit = int(body.get("task_concurrency_limit") or 0)
        await team.save()
        return _policy_dict(team)

    # ---- license --------------------------------------------------------------
    async def license_status(self, team_id: str) -> dict:
        used_seats = await TeamMember.filter(team_id=team_id).count()
        return {
            "state": "active",
            "customer_name": "",
            "license_id": "",
            "seats": 0,
            "used_seats": used_seats,
            "expires_at": None,
        }


team_models_service = TeamModelsService()
