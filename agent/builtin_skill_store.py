"""Provision built-in GenericAgent Skills into the managed Skill catalog."""
from __future__ import annotations

import io
import uuid
import zipfile
from pathlib import Path

from loguru import logger

from monkeycode_compat.models_skill import AgentSkill
from monkeycode_compat.skill_domain import skill_domain

_BUILTIN_ROOT = Path(__file__).with_name("builtin_skills")
_BUILTIN_CREATOR = uuid.UUID(int=0)


def _package(directory: Path) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(directory.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(directory).as_posix())
    return buffer.getvalue()


async def ensure_builtin_skills() -> list[str]:
    """Create/update shipped global Skills. Idempotent by source/name digest."""
    installed: list[str] = []
    if not _BUILTIN_ROOT.is_dir():
        return installed
    for directory in sorted(path for path in _BUILTIN_ROOT.iterdir() if path.is_dir()):
        skill_md = directory / "SKILL.md"
        if not skill_md.is_file():
            continue
        data = _package(directory)
        from monkeycode_compat.skill_domain import _digest, parse_skill_source

        parsed = parse_skill_source(data, f"{directory.name}.zip")
        row = await AgentSkill.get_or_none(
            scope_type="global", scope_id="global", source_type="builtin", name=parsed.name or directory.name,
        )
        if row is None:
            row = await AgentSkill.create(
                repo_id=uuid.uuid4(),
                name=parsed.name or directory.name,
                description=parsed.description,
                scope_type="global",
                scope_id="global",
                created_by=_BUILTIN_CREATOR,
                enabled=True,
                source_type="builtin",
                source_filename=f"{directory.name}.zip",
                admin_tags=parsed.tags,
            )
        if row.digest != _digest(data) or not row.active_version_id:
            await skill_domain._publish_archive(
                row,
                data=data,
                filename=f"{directory.name}.zip",
                source_type="builtin",
                source_url=None,
                parsed=parsed,
            )
        installed.append(str(row.id))
    logger.info("[skill] ensured {} built-in GenericAgent Skills", len(installed))
    return installed


__all__ = ["ensure_builtin_skills"]
