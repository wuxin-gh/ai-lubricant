"""Node host shell tool for the data-side agent (copied, remote-only)."""
from __future__ import annotations

import re
import time
from typing import Any

from .client import get_local_node_client

# Conservative command gate. Unknown commands are treated as requiring approval.
_SAFE_COMMANDS = {
    "pwd", "ls", "dir", "cat", "type", "head", "tail", "sed", "grep", "rg",
    "find", "which", "where", "whoami", "hostname", "uname", "date", "env",
    "printenv", "id", "ps", "tasklist", "df", "du", "file", "stat", "git",
}
_DANGEROUS_RE = re.compile(
    r"(?:^|[\s;&|])(?:rm|rmdir|del|erase|mv|move|cp|copy|mkdir|md|chmod|chown|kill|pkill|taskkill|shutdown|reboot|dd|mkfs|format|mount|umount|apt|apt-get|yum|dnf|apk|pip|npm|pnpm|yarn|curl|wget|invoke-webrequest|powershell|bash|sh|cmd)(?:\s|$)|(?:>>?|<<?)|\$\(|`|\|\s*(?:sh|bash|cmd)|(?:^|\s)(?:sudo|su)(?:\s|$)",
    re.IGNORECASE,
)


def command_requires_confirmation(command: str) -> bool:
    """Return True unless command is a known read-only command."""
    text = (command or "").strip()
    if not text or _DANGEROUS_RE.search(text):
        return True
    first = re.split(r"[\s;&|]+", text, maxsplit=1)[0].lower()
    return first not in _SAFE_COMMANDS


async def _audit(node_id: str, caller: str | None, conversation_id: str, command: str, result: dict[str, Any]) -> None:
    try:
        from ..team_users_service import team_users_service
        from ..deps import resolve_team_id

        await team_users_service.record_audit(
            await resolve_team_id(caller),
            str(caller or ""),
            "node.host_exec",
            request={
                "node_id": node_id,
                "conversation_id": conversation_id,
                "command": command[:500],
            },
            response={
                "status": result.get("status"),
                "exit_code": result.get("exitCode", result.get("exit_code")),
                "stdout_bytes": len(result.get("stdout", "") or ""),
                "stderr_bytes": len(result.get("stderr", "") or ""),
            },
        )
    except Exception:
        # Audit must not turn a successful node operation into a failure.
        return


def register_node_shell_exec(tools, node_id: str, caller: str | None, conversation_id: str) -> None:
    async def node_shell_exec(args: dict) -> dict[str, Any]:
        command = str(args.get("command") or "").strip()
        if not command:
            return {"status": "error", "msg": "command is required"}
        if command_requires_confirmation(command):
            result = {
                "status": "confirmation_required",
                "node_id": node_id,
                "command": command,
                "message": "该命令可能修改系统、文件或网络，需要管理员确认后才能执行。",
            }
            await _audit(node_id, caller, conversation_id, command, result)
            return result

        started = time.monotonic()
        try:
            result = await get_local_node_client().host_exec(
                node_id,
                command,
                cwd=str(args.get("cwd") or ""),
                timeout_ms=min(max(int(args.get("timeout_ms") or 0), 0), 600_000),
                max_output_bytes=min(max(int(args.get("max_output_bytes") or 0), 0), 16 * 1024 * 1024),
            )
            result["status"] = "ok" if not result.get("error") else "error"
            result["duration_ms"] = int((time.monotonic() - started) * 1000)
        except Exception as exc:
            result = {"status": "error", "msg": f"{type(exc).__name__}: {exc}"}
        await _audit(node_id, caller, conversation_id, command, result)
        return result

    tools.register(
        "node_shell_exec",
        node_shell_exec,
        {
            "type": "function",
            "function": {
                "name": "node_shell_exec",
                "description": "在当前绑定的远程节点宿主机执行一条 shell 命令。只读命令可直接执行，修改文件、系统或网络的命令必须先获得管理员确认。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string", "description": "要执行的 shell 命令"},
                        "cwd": {"type": "string", "description": "工作目录，可选"},
                        "timeout_ms": {"type": "integer", "description": "超时时间，毫秒，可选"},
                        "max_output_bytes": {"type": "integer", "description": "单个输出流最大字节数，可选"},
                    },
                    "required": ["command"],
                },
            },
        },
    )
