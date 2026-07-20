"""Git domain service (identities / bots).

Storage + access control for the git surface. Multi-user isolation is enforced
by ``user_id``. Secret fields (``access_token`` / ``oauth_refresh_token`` /
``token`` / ``secret_token``) are ALWAYS masked before leaving this layer — the
full secret is only ever used server-side (e.g. by the agent-compose adapter).

This layer is storage only — it never touches the model request pipeline.
Webhook ingestion (github/gitlab/gitea/gitee/codeup) depends on per-platform
signature verification + the agent-compose runtime and is layered on later.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from .masking import has_secret as _has_secret, mask_secret as _mask_secret
from .models_git import GitBot, GitIdentity

_PRIVILEGED_ROLES = {"admin", "enterprise"}


def _identity_dict(i: GitIdentity) -> dict:
    """Public identity view: secrets are masked, never returned in full."""
    return {
        "id": str(i.id),
        "user_id": str(i.user_id),
        "platform": i.platform,
        "base_url": i.base_url,
        "username": i.username,
        "email": i.email,
        "installation_id": i.installation_id,
        "organization_id": i.organization_id,
        "remark": i.remark,
        # Secrets: expose only presence + masked tail.
        "access_token_masked": _mask_secret(i.access_token),
        "has_access_token": _has_secret(i.access_token),
        "has_oauth_refresh_token": _has_secret(i.oauth_refresh_token),
        "oauth_expires_at": i.oauth_expires_at.isoformat() if i.oauth_expires_at else None,
        "created_at": i.created_at.isoformat() if i.created_at else None,
        "updated_at": i.updated_at.isoformat() if i.updated_at else None,
    }


def _bot_dict(b: GitBot) -> dict:
    """Public bot view: token/secret_token masked."""
    return {
        "id": str(b.id),
        "user_id": str(b.user_id),
        "name": b.name,
        "host_id": b.host_id,
        "platform": b.platform,
        "token_masked": _mask_secret(b.token),
        "has_token": _has_secret(b.token),
        "has_secret_token": _has_secret(b.secret_token),
        "created_at": b.created_at.isoformat() if b.created_at else None,
    }


def _maybe_uuid(value: Any) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


class GitService:
    """Git identities + bots with per-user isolation and secret masking."""

    def _is_privileged(self, role: str | None) -> bool:
        return (role or "") in _PRIVILEGED_ROLES

    # ---- Git identities ---------------------------------------------------
    async def list_identities(self, user_id: str, *, role: str | None = None) -> list[dict]:
        query = (
            GitIdentity.all()
            if self._is_privileged(role)
            else GitIdentity.filter(user_id=uuid.UUID(user_id))
        )
        rows = await query.order_by("-created_at")
        return [_identity_dict(r) for r in rows]

    async def _owned_identity(
        self, user_id: str, identity_id: str, role: str | None
    ) -> GitIdentity | None:
        iid = _maybe_uuid(identity_id)
        if iid is None:
            return None
        identity = await GitIdentity.get_or_none(id=iid)
        if identity is None:
            return None
        if not self._is_privileged(role) and str(identity.user_id) != str(user_id):
            return None
        return identity

    async def get_identity(self, user_id: str, identity_id: str, *, role: str | None = None) -> dict | None:
        identity = await self._owned_identity(user_id, identity_id, role)
        return _identity_dict(identity) if identity else None

    async def add_identity(self, user_id: str, req: dict) -> dict:
        platform = (req.get("platform") or "").strip()
        if not platform:
            raise ValueError("platform_required")
        identity = await GitIdentity.create(
            id=uuid.uuid4(),
            user_id=uuid.UUID(user_id),
            platform=platform,
            base_url=req.get("base_url") or None,
            access_token=req.get("access_token") or None,
            username=req.get("username") or None,
            email=req.get("email") or None,
            installation_id=req.get("installation_id") or None,
            organization_id=req.get("organization_id") or None,
            remark=req.get("remark") or None,
            oauth_refresh_token=req.get("oauth_refresh_token") or None,
        )
        return _identity_dict(identity)

    async def update_identity(
        self, user_id: str, identity_id: str, req: dict, *, role: str | None = None
    ) -> bool:
        identity = await self._owned_identity(user_id, identity_id, role)
        if identity is None:
            return False
        changed: list[str] = []
        for field in ("base_url", "username", "email", "organization_id", "remark"):
            if field in req:
                setattr(identity, field, req[field])
                changed.append(field)
        # Secrets are only updated when a non-empty value is explicitly provided,
        # so a masked round-trip from the client never wipes the stored secret.
        if req.get("access_token"):
            identity.access_token = req["access_token"]
            changed.append("access_token")
        if req.get("oauth_refresh_token"):
            identity.oauth_refresh_token = req["oauth_refresh_token"]
            changed.append("oauth_refresh_token")
        if not changed:
            return True
        changed.append("updated_at")
        await identity.save(update_fields=changed)
        return True

    async def delete_identity(self, user_id: str, identity_id: str, *, role: str | None = None) -> bool:
        identity = await self._owned_identity(user_id, identity_id, role)
        if identity is None:
            return False
        await identity.delete()
        return True

    # ---- Git bots ---------------------------------------------------------
    async def list_bots(self, user_id: str, *, role: str | None = None) -> list[dict]:
        query = (
            GitBot.all()
            if self._is_privileged(role)
            else GitBot.filter(user_id=uuid.UUID(user_id))
        )
        rows = await query.order_by("-created_at")
        return [_bot_dict(r) for r in rows]

    async def _owned_bot(self, user_id: str, bot_id: str, role: str | None) -> GitBot | None:
        bid = _maybe_uuid(bot_id)
        if bid is None:
            return None
        bot = await GitBot.get_or_none(id=bid)
        if bot is None:
            return None
        if not self._is_privileged(role) and str(bot.user_id) != str(user_id):
            return None
        return bot

    async def create_bot(self, user_id: str, req: dict) -> dict:
        platform = (req.get("platform") or "").strip()
        host_id = (req.get("host_id") or "").strip()
        if not platform:
            raise ValueError("platform_required")
        if not host_id:
            raise ValueError("host_id_required")
        bot = await GitBot.create(
            id=uuid.uuid4(),
            user_id=uuid.UUID(user_id),
            name=req.get("name") or None,
            host_id=host_id,
            token=req.get("token") or None,
            secret_token=req.get("secret_token") or None,
            platform=platform,
        )
        return _bot_dict(bot)

    async def update_bot(
        self, user_id: str, bot_id: str, req: dict, *, role: str | None = None
    ) -> bool:
        bot = await self._owned_bot(user_id, bot_id, role)
        if bot is None:
            return False
        changed: list[str] = []
        for field in ("name", "host_id"):
            if field in req:
                setattr(bot, field, req[field])
                changed.append(field)
        if req.get("token"):
            bot.token = req["token"]
            changed.append("token")
        if req.get("secret_token"):
            bot.secret_token = req["secret_token"]
            changed.append("secret_token")
        if not changed:
            return True
        await bot.save(update_fields=changed)
        return True

    async def delete_bot(self, user_id: str, bot_id: str, *, role: str | None = None) -> bool:
        bot = await self._owned_bot(user_id, bot_id, role)
        if bot is None:
            return False
        await bot.delete()
        return True


git_service = GitService()
