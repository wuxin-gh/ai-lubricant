"""Admin node host file browser backed by the structured host exec channel."""
from __future__ import annotations

import base64
import posixpath
import shlex
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .deps import get_current_user
from .models import User
from .node_client import get_local_node_client
from .node_client.constants import NODE_STATUS_APPROVED

router = APIRouter(prefix="/api/v1/admin/nodes", tags=["monkeycode-nodes-admin"])


class HostFileRequest(BaseModel):
    path: str = "/"
    operation: str = "list"
    content: str = Field(default="", max_length=2_000_000)
    destination: str = ""


def _path(value: str) -> str:
    value = (value or "/").replace("\\", "/")
    clean = posixpath.normpath("/" + value.lstrip("/"))
    if clean == "." or clean.startswith("/../") or clean == "/..":
        raise HTTPException(status_code=400, detail="非法路径")
    return clean


def _require_admin(user: User = Depends(get_current_user)) -> User:
    if user is None or user.role != "admin" or user.is_deleted or user.is_blocked or user.status != "active":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


@router.post("/{node_id}/files")
async def node_host_file(node_id: str, req: HostFileRequest, user: User = Depends(_require_admin)) -> dict[str, Any]:
    path = _path(req.path)
    op = (req.operation or "list").strip().lower()
    if op not in {"list", "read", "mkdir", "write", "rename", "delete"}:
        raise HTTPException(status_code=400, detail="不支持的文件操作")
    qpath = shlex.quote(path)
    if op == "list":
        command = f"if [ -d {qpath} ]; then find {qpath} -mindepth 1 -maxdepth 1 -printf '%y\\t%s\\t%p\\n'; else exit 2; fi"
    elif op == "read":
        command = f"if [ -f {qpath} ]; then head -c 1048576 {qpath}; else exit 2; fi"
    elif op == "mkdir":
        command = f"mkdir -p {qpath}"
    elif op == "write":
        encoded = base64.b64encode(req.content.encode("utf-8")).decode("ascii")
        command = f"printf %s {shlex.quote(encoded)} | base64 -d > {qpath}"
    elif op == "rename":
        destination = _path(req.destination)
        command = f"mv {qpath} {shlex.quote(destination)}"
    else:
        command = f"rm -rf -- {qpath}"
    try:
        result = await get_local_node_client().host_exec(
            node_id,
            command,
            cwd="/",
            max_output_bytes=2_000_000,
        )
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if result.get("error") or int(result.get("exitCode", result.get("exit_code", 1))) != 0:
        raise HTTPException(status_code=400, detail=result.get("error") or result.get("stderr") or "文件操作失败")
    if op == "read":
        return {"path": path, "content": result.get("stdout", ""), "truncated": result.get("stdoutTruncated", False)}
    if op == "list":
        entries = []
        for line in (result.get("stdout") or "").splitlines():
            kind, size, entry_path = (line.split("\t", 2) + ["", "", ""])[:3]
            if entry_path:
                entries.append({"name": entry_path.rsplit("/", 1)[-1], "path": entry_path, "is_dir": kind == "d", "size": int(size or 0)})
        entries.sort(key=lambda item: (not item["is_dir"], item["name"].lower()))
        return {"path": path, "entries": entries}
    return {"ok": True, "path": path, "operation": op}
