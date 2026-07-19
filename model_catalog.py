"""Immutable, process-local model catalog snapshots.

The database remains the source of truth. Readers use :func:`current_snapshot`
without I/O, while reloads build a complete replacement and publish it with a
single assignment.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping


@dataclass(frozen=True, slots=True)
class ModelCatalogSnapshot:
    generation: int
    fingerprint: str
    groups: Mapping[str, Mapping[str, Any]]
    group_index: Mapping[str, Mapping[str, Any]]
    metadata: Mapping[str, Mapping[str, Any]]
    default: Mapping[str, Any]
    group_metadata: Mapping[str, Mapping[str, Any]]

    @property
    def metadata_by_id(self) -> Mapping[str, Mapping[str, Any]]:
        return self.metadata

    @property
    def default_metadata(self) -> Mapping[str, Any]:
        return self.default

    @property
    def group_metadata_by_id(self) -> Mapping[str, Mapping[str, Any]]:
        return self.group_metadata


# Shorter compatibility name for callers that do not need the implementation
# detail in the type name.
CatalogSnapshot = ModelCatalogSnapshot


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze(item) for item in value)
    return value


def _json_value(value: Any) -> Any:
    """Return a deterministic JSON-compatible representation."""
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_json_value(item) for item in value), key=repr)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def _fingerprint(content: Mapping[str, Any]) -> str:
    payload = json.dumps(
        _json_value(content),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _metadata_by_id(raw_metadata: Any) -> dict[str, dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    if isinstance(raw_metadata, Mapping):
        entries = raw_metadata.items()
    elif isinstance(raw_metadata, (list, tuple)):
        entries = ((None, item) for item in raw_metadata)
    else:
        entries = ()

    for key, item in entries:
        if not isinstance(item, Mapping):
            continue
        record = dict(item)
        model_id = record.get("model_id") or record.get("id") or key
        if model_id is None:
            continue
        model_id = str(model_id).strip()
        if not model_id:
            continue
        record["model_id"] = model_id
        by_id[model_id] = record
    return by_id


def _group_index(groups: Mapping[str, Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    index: dict[str, Mapping[str, Any]] = {}
    for key, group in groups.items():
        if not isinstance(group, Mapping):
            continue
        if not group.get("enabled", True) or not group.get("models"):
            continue
        name = str(group.get("name") or key or "").strip()
        if name and name not in index:
            index[name] = group
        aliases = group.get("aliases") or ()
        if not isinstance(aliases, (list, tuple)):
            continue
        for alias in aliases:
            if isinstance(alias, str) and alias and alias not in index:
                index[alias] = group
    return index


def _effective_max_tokens(record: Mapping[str, Any], default: Mapping[str, Any]) -> int:
    raw = record.get("max_tokens") or default.get("max_tokens") or 0
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def _group_metadata(
    group_index: Mapping[str, Mapping[str, Any]],
    metadata: Mapping[str, Mapping[str, Any]],
    default: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for display_id, group in group_index.items():
        metadata_model = str(group.get("metadata_model") or "").strip()
        selected = metadata.get(metadata_model) if metadata_model else None
        if selected is None:
            candidates = [
                metadata[model_id]
                for model_id in group.get("models", ())
                if isinstance(model_id, str) and model_id in metadata
            ]
            if candidates:
                selected = min(candidates, key=lambda item: _effective_max_tokens(item, default))
        if selected is not None:
            result[display_id] = {
                key: value for key, value in selected.items() if key != "model_id"
            }
    return result


def _build_snapshot(source: Mapping[str, Any], generation: int) -> ModelCatalogSnapshot:
    raw_groups = source.get("groups") or {}
    groups = (
        {
            str(group.get("name") or name): dict(group)
            for name, group in raw_groups.items()
            if isinstance(group, Mapping)
        }
        if isinstance(raw_groups, Mapping)
        else {}
    )
    metadata = _metadata_by_id(source.get("metadata"))
    default = dict(source.get("default") or {}) if isinstance(source.get("default") or {}, Mapping) else {}
    group_index = _group_index(groups)
    group_metadata = _group_metadata(group_index, metadata, default)
    content = {
        # Group insertion order is significant: first-created wins index collisions.
        "groups": list(groups.items()),
        "metadata": metadata,
        "default": default,
    }
    frozen_groups = _freeze(groups)
    frozen_group_index = MappingProxyType(
        {
            display_id: frozen_groups[str(group.get("name") or display_id)]
            for display_id, group in group_index.items()
        }
    )
    return ModelCatalogSnapshot(
        generation=generation,
        fingerprint=_fingerprint(content),
        groups=frozen_groups,
        group_index=frozen_group_index,
        metadata=_freeze(metadata),
        default=_freeze(default),
        group_metadata=_freeze(group_metadata),
    )


_snapshot = _build_snapshot({"groups": {}, "metadata": {}, "default": {}}, generation=0)
_reload_lock = asyncio.Lock()


def current_snapshot() -> ModelCatalogSnapshot:
    """Return the current snapshot without database or network access."""
    return _snapshot


async def reload_from_db(
    *, reason: str = "", db_client: Any = None
) -> bool:
    """Load and atomically publish a consistent catalog snapshot.

    Returns whether the published content changed. A load/build failure is
    allowed to propagate; publication is the final operation, so readers keep
    the previous complete snapshot. ``reason`` is accepted for caller-side
    diagnostics and future logging without affecting snapshot identity.
    """
    global _snapshot

    if db_client is None:
        from db import PostgresClient

        db_client = PostgresClient

    async with _reload_lock:
        source = await db_client.load_model_catalog_source()
        if not isinstance(source, Mapping):
            raise TypeError("model catalog source must be a mapping")
        candidate = _build_snapshot(source, generation=_snapshot.generation + 1)
        if candidate.fingerprint == _snapshot.fingerprint:
            return False
        _snapshot = candidate
        return True
