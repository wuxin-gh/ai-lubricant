"""C-side skill/plugin routes (``/api/v1/skills`` and ``/api/v1/plugins``).

Mirrors the MonkeyCode user-facing skill/plugin listing contract. These are
read-only enabled listings scoped to the caller (global + own user + team).
Skill/plugin *sync* from git repos is owned by the external agent-compose /
sync worker and is not implemented here.

Storage only — never touches the model request pipeline.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from .deps import get_current_team_id, get_current_user
from .models import User
from .skill_service import skill_service

# NOTE: these live at /api/v1/skills and /api/v1/plugins (not under /users),
# matching the MonkeyCode route groups.
skill_router = APIRouter(prefix="/api/v1/skills", tags=["monkeycode-skills"])
plugin_router = APIRouter(prefix="/api/v1/plugins", tags=["monkeycode-plugins"])


@skill_router.get("")
async def list_skills(
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> list[dict]:
    return await skill_service.list_skills(str(user.id), team_id=team_id, role=user.role)


@plugin_router.get("")
async def list_plugins(
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> list[dict]:
    return await skill_service.list_plugins(str(user.id), team_id=team_id, role=user.role)
