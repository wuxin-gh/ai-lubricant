"""Managed Skill installation and SOP experience helpers for GenericAgent.

The database is the discovery authority: GenericAgent never treats an arbitrary
folder as an installed Skill.  Full Skill packages remain files; this module
materializes only rows explicitly bound to an Agent and exposes a compact L1
index plus guarded SOP reads from ``experience/``.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from loguru import logger

from monkeycode_compat.models_skill import AgentSkill, AgentSkillBinding, AgentSkillVersion

_RESOURCE_STORE = Path(os.getenv("AGENT_RESOURCE_STORE", "data/agent-resources")).resolve()
_SKILL_ROOT = Path(os.getenv("GENERIC_AGENT_SKILL_ROOT", "data/generic-agent-skills")).resolve()
_MAX_SOP_BYTES = 512 * 1024


@dataclass(frozen=True)
class EffectiveSkill:
    id: str
    name: str
    description: str
    version: str
    root: Path


def _safe_segment(value: str) -> str:
    value = "".join(ch if ch.isalnum() or ch in "._-" else "-" for ch in value.strip())
    return value.strip(".-") or "skill"


def _skill_dir(agent_id: int, skill_id: str) -> Path:
    return _SKILL_ROOT / str(agent_id) / _safe_segment(skill_id)


def _archive_path(skill: AgentSkill, version: AgentSkillVersion | None) -> Path:
    # Consolidated catalog rows carry the current delivery path directly. Legacy
    # rows fall back to AgentSkillVersion.s3_key during migration.
    if skill.source_type in {"upload", "builtin"} and skill.source_url:
        candidate = (_RESOURCE_STORE / skill.source_url).resolve()
    elif version is not None:
        candidate = (_RESOURCE_STORE / str(version.s3_key or "")).resolve()
    else:
        raise FileNotFoundError("Skill archive is missing")
    if not candidate.is_relative_to(_RESOURCE_STORE) or not candidate.is_file():
        raise FileNotFoundError("Skill archive is missing")
    expected = str(skill.digest or "").strip().lower()
    if not expected and version is not None and isinstance(version.parsed_meta, dict):
        expected = str(version.parsed_meta.get("digest") or "").strip().lower()
    if expected:
        actual = _package_digest(candidate)
        if actual.lower() != expected:
            raise ValueError(f"Skill archive digest mismatch: {actual} != {expected}")
    return candidate


def _extract_archive(archive_path: Path, dest: Path) -> None:
    if archive_path.suffix.lower() == ".zip":
        with zipfile.ZipFile(archive_path) as archive:
            for member in archive.infolist():
                name = PurePosixPath(member.filename.replace("\\", "/"))
                if name.is_absolute() or ".." in name.parts:
                    raise ValueError(f"Unsafe Skill archive path: {member.filename}")
            archive.extractall(dest)
        return

    if archive_path.suffix.lower() in {".md", ".markdown"}:
        shutil.copy2(archive_path, dest / "SKILL.md")
        return
    raise ValueError(f"Unsupported Skill archive: {archive_path.name}")


def _collapse_single_root(root: Path) -> None:
    entries = list(root.iterdir())
    if len(entries) != 1 or not entries[0].is_dir():
        return
    nested = entries[0]
    if not (nested / "SKILL.md").is_file():
        return
    temp = root.parent / f".{root.name}-collapse-{uuid.uuid4().hex}"
    nested.rename(temp)
    shutil.rmtree(root)
    temp.rename(root)


def _package_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


async def resolve_effective_skills(agent_id: int) -> list[dict[str, Any]]:
    """Return DB-authorized Skill rows for one GenericAgent."""
    bindings = await AgentSkillBinding.filter(agent_id=agent_id, enabled=True).order_by("created_at")
    bound_ids = {binding.skill_id for binding in bindings}
    skills: list[AgentSkill] = []
    if bound_ids:
        skills.extend(await AgentSkill.filter(id__in=bound_ids, enabled=True, is_deleted=False))
    forced = await AgentSkill.filter(is_force_delivery=True, enabled=True, is_deleted=False)
    by_id = {
        skill.id: skill for skill in [*skills, *forced]
        if skill.version or skill.active_version_id
    }
    binding_by_skill = {binding.skill_id: binding for binding in bindings}
    return [
        {"skill": skill, "binding": binding_by_skill.get(skill.id)}
        for skill in sorted(by_id.values(), key=lambda row: row.name.lower())
    ]


async def materialize_effective_skills(agent_id: int) -> list[EffectiveSkill]:
    """Synchronize bound packages and return their guarded runtime metadata."""
    resolved = await resolve_effective_skills(agent_id)
    # 批量预取活跃版本，避免下面逐条 get_or_none 产生 N+1（skill 多时每次 agent
    # 启动都会把这段 N+1 放大成 N 次往返）。
    version_ids = {item["skill"].active_version_id for item in resolved if item["skill"].active_version_id}
    versions_by_id: dict = {
        v.id: v for v in await AgentSkillVersion.filter(id__in=list(version_ids))
    } if version_ids else {}
    desired: set[str] = set()
    effective: list[EffectiveSkill] = []
    for item in resolved:
        skill: AgentSkill = item["skill"]
        binding: AgentSkillBinding | None = item["binding"]
        version = versions_by_id.get(skill.active_version_id) if skill.active_version_id else None
        effective_version = skill.version or (version.version if version else "")
        if not effective_version:
            continue
        sid = str(skill.id)
        desired.add(_safe_segment(sid))
        root = _skill_dir(agent_id, sid)
        marker = root / ".managed-version"
        current = marker.read_text(encoding="utf-8").strip() if marker.is_file() else ""
        try:
            if current != effective_version or not (root / "SKILL.md").is_file():
                archive = _archive_path(skill, version)
                _SKILL_ROOT.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(prefix="ga-skill-", dir=str(_SKILL_ROOT)) as temp_dir:
                    staged = Path(temp_dir) / "content"
                    staged.mkdir(parents=True)
                    _extract_archive(archive, staged)
                    _collapse_single_root(staged)
                    if not (staged / "SKILL.md").is_file():
                        raise ValueError("Skill package does not contain SKILL.md")
                    (staged / ".managed-version").write_text(effective_version, encoding="utf-8")
                    if root.exists():
                        shutil.rmtree(root)
                    root.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(staged), str(root))
                if binding is not None:
                    binding.installed_version = effective_version
                    binding.sync_status = "ready"
                    binding.sync_error = None
                    from datetime import datetime, timezone
                    binding.synced_at = datetime.now(timezone.utc).replace(tzinfo=None)
                    await binding.save(update_fields=["installed_version", "sync_status", "sync_error", "synced_at", "updated_at"])
            effective.append(EffectiveSkill(
                id=sid,
                name=skill.name,
                description=skill.admin_description or skill.description or "",
                version=effective_version,
                root=root,
            ))
        except Exception as exc:  # noqa: BLE001 - one broken package must not hide other Skills
            logger.warning("[skill] materialize failed agent={} skill={}: {}", agent_id, sid, exc)
            if binding is not None:
                binding.sync_status = "error"
                binding.sync_error = str(exc)[:1000]
                await binding.save(update_fields=["sync_status", "sync_error", "updated_at"])

    agent_root = _SKILL_ROOT / str(agent_id)
    if agent_root.is_dir():
        for child in agent_root.iterdir():
            if child.is_dir() and child.name not in desired:
                shutil.rmtree(child, ignore_errors=True)
    return effective


def build_skill_index(skills: list[EffectiveSkill]) -> str:
    """Build a platform Skill summary without treating experience files as SOPs."""
    if not skills:
        return ""
    lines = ["[Available Platform Skills]"]
    for skill in skills:
        lines.append(f"- {skill.name} (id={skill.id}): {skill.description}".rstrip())
    return "\n".join(lines)


async def set_agent_skills(agent_id: int, skill_ids: list[str]) -> list[dict[str, Any]]:
    """Atomically replace explicit Agent bindings; force-delivery rows stay implicit."""
    normalized: list[uuid.UUID] = []
    for value in dict.fromkeys(str(item).strip() for item in skill_ids if str(item).strip()):
        try:
            normalized.append(uuid.UUID(value))
        except ValueError as exc:
            raise ValueError(f"Invalid Skill id: {value}") from exc
    existing = await AgentSkill.filter(id__in=normalized, enabled=True, is_deleted=False) if normalized else []
    found = {row.id for row in existing}
    missing = [str(value) for value in normalized if value not in found]
    if missing:
        raise ValueError(f"Unavailable Skills: {missing}")
    await AgentSkillBinding.filter(agent_id=agent_id).exclude(skill_id__in=normalized).delete()
    for skill_id in normalized:
        await AgentSkillBinding.update_or_create(
            defaults={"enabled": True, "sync_status": "pending", "sync_error": None},
            agent_id=agent_id,
            skill_id=skill_id,
        )
    return await list_agent_skill_bindings(agent_id)


async def list_agent_skill_bindings(agent_id: int) -> list[dict[str, Any]]:
    resolved = await resolve_effective_skills(agent_id)
    # 批量预取活跃版本，避免逐条 get_or_none N+1（绑定列表接口每次打开都跑）。
    version_ids = {item["skill"].active_version_id for item in resolved if item["skill"].active_version_id}
    versions_by_id: dict = {
        v.id: v for v in await AgentSkillVersion.filter(id__in=list(version_ids))
    } if version_ids else {}
    rows: list[dict[str, Any]] = []
    for item in resolved:
        skill: AgentSkill = item["skill"]
        binding: AgentSkillBinding | None = item["binding"]
        version = versions_by_id.get(skill.active_version_id) if skill.active_version_id else None
        rows.append({
            "id": str(skill.id),
            "name": skill.name,
            "description": skill.admin_description or skill.description or "",
            "version": skill.version or (version.version if version else ""),
            "is_force_delivery": bool(skill.is_force_delivery),
            "installed": binding is not None or bool(skill.is_force_delivery),
            "sync_status": binding.sync_status if binding else "ready",
            "sync_error": binding.sync_error if binding else None,
            "script_manifest": skill.script_manifest or [],
            "script_risk": skill.script_risk or "none",
        })
    return rows


__all__ = [
    "EffectiveSkill",
    "build_skill_index",
    "list_agent_skill_bindings",
    "materialize_effective_skills",
    "resolve_effective_skills",
    "set_agent_skills",
]
