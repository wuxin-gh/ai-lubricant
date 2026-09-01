"""Agent plugin domain service (user-facing listing).

The MonkeyCode user surface exposes ``/api/v1/plugins`` as a read-oriented
catalog: plugins are synced from git repos by an external worker, versioned,
and delivered by scope (global/team/user). This service provides the
read/list side scoped to the caller.

The legacy Skill catalog (``/api/v1/skills``) was removed with the AgentSkill
resource system: GenericAgent resource delivery goes through AgentSop, and
editors/tasks use the independent TeamSkill / marketplace Skill catalogs.

Storage only — never touches the model request pipeline.
"""
from __future__ import annotations

from .models_skill import AgentPlugin

_PRIVILEGED_ROLES = {"admin"}


def _plugin_dict(p: AgentPlugin) -> dict:
    return {
        "id": str(p.id),
        "repo_id": str(p.repo_id),
        "name": p.name,
        "description": p.description,
        "scope_type": p.scope_type,
        "scope_id": p.scope_id,
        "active_version_id": str(p.active_version_id) if p.active_version_id else None,
        "is_force_delivery": p.is_force_delivery,
        "enabled": p.enabled,
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "updated_at": p.updated_at.isoformat() if p.updated_at else None,
    }


class SkillService:
    """Read-side listing of agent plugins scoped to the caller."""

    def _is_privileged(self, role: str | None) -> bool:
        return (role or "") in _PRIVILEGED_ROLES

    def _visible_scopes(self, user_id: str, team_id: str | None) -> list[tuple[str, str]]:
        """Return (scope_type, scope_id) pairs visible to this caller."""
        scopes: list[tuple[str, str]] = [("global", "global")]
        scopes.append(("user", str(user_id)))
        if team_id:
            scopes.append(("team", str(team_id)))
        return scopes

    async def list_plugins(
        self, user_id: str, *, team_id: str | None = None, role: str | None = None,
        include_disabled_owned: bool = False,
    ) -> list[dict]:
        rows = await AgentPlugin.filter(is_deleted=False).order_by("name")
        if self._is_privileged(role):
            return [_plugin_dict(r) for r in rows if r.active_version_id and (r.enabled or include_disabled_owned)]
        visible = set(self._visible_scopes(user_id, team_id))
        return [
            _plugin_dict(r) for r in rows
            if r.active_version_id
            and (r.scope_type, r.scope_id) in visible
            and (r.enabled or (include_disabled_owned and r.scope_type == "user" and r.scope_id == str(user_id)))
        ]


skill_service = SkillService()
