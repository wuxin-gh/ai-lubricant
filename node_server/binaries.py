"""Node binary lookup helpers copied for the independent control service."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from .store import (
    NODE_ROLE_MANAGEMENT,
    NODE_ROLE_PASSIVE_MANAGEMENT,
    normalize_node_role,
)
from .config import settings

_NODE_BIN_NAME_RE = re.compile(
    r"^(node-execution-(?:linux|darwin|windows)-(?:amd64|arm64)(?:\.exe)?|"
    r"agent-compose-node-management-(?:linux|darwin|windows)-(?:amd64|arm64)(?:\.exe)?|"
    r"checksums-sha256\.txt)$"
)


def _default_candidates() -> list[Path]:
    root = Path(__file__).resolve().parent.parent
    return [root / "nodes" / "dist", root / "node-bin", root.parent / "agent-compose" / "dist"]


def resolve_node_bin_dir() -> Path | None:
    configured = (settings.agent_compose_node_bin_dir or "").strip()
    if configured:
        path = Path(configured).expanduser()
        return path if path.is_dir() else None
    return next((path for path in _default_candidates() if path.is_dir()), None)


def _parse_platform(name: str) -> tuple[str, str]:
    match = re.match(
        r"^(?:node-execution|agent-compose-node-management)-(linux|darwin|windows)-(amd64|arm64)(?:\.exe)?$",
        name,
    )
    return (match.group(1), match.group(2)) if match else ("", "")


def list_node_binaries() -> list[dict]:
    root = resolve_node_bin_dir()
    if root is None:
        return []
    out = []
    for path in sorted(root.iterdir(), key=lambda item: item.name):
        if not path.is_file() or not _NODE_BIN_NAME_RE.match(path.name):
            continue
        os_name, arch = _parse_platform(path.name)
        out.append({"name": path.name, "size": path.stat().st_size, "os": os_name, "arch": arch,
                    "url": f"/api/v1/public/nodes/binaries/{path.name}"})
    return out


def resolve_node_binary(name: str) -> Path | None:
    if not name or not _NODE_BIN_NAME_RE.match(name):
        return None
    root = resolve_node_bin_dir()
    if root is None:
        return None
    candidate = (root / Path(name).name).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        return None
    return candidate if candidate.is_file() else None


def latest_node_version() -> str:
    root = resolve_node_bin_dir()
    if root is None:
        return ""
    try:
        return (root / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def node_binary_sha256(name: str) -> str:
    root = resolve_node_bin_dir()
    if root is None or not name:
        return ""
    checksums = root / "checksums-sha256.txt"
    try:
        for line in checksums.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[-1].lstrip("*") == name:
                return parts[0].strip()
    except OSError:
        pass
    path = resolve_node_binary(name)
    if path is None:
        return ""
    digest = hashlib.sha256()
    try:
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return ""


def binary_name_for(role: str, os_name: str, arch: str) -> str:
    role_norm = normalize_node_role(role)
    base = "agent-compose-node-management" if role_norm in (NODE_ROLE_MANAGEMENT, NODE_ROLE_PASSIVE_MANAGEMENT) else "node-execution"
    name = f"{base}-{os_name}-{arch}{'.exe' if os_name == 'windows' else ''}"
    if not _NODE_BIN_NAME_RE.match(name):
        raise ValueError(f"unsupported node platform: {os_name}/{arch}")
    return name
