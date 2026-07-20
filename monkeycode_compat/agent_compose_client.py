"""agent-compose client adapter (external VM/task orchestration).

This is a thin HTTP client mirroring the MonkeyCode ``pkg/taskflow`` contract.
The actual VM/agent runtime lives in the external ``agent-compose`` service and
is NOT implemented here. When disabled (the default), every orchestration call
raises ``AgentComposeDisabled`` so callers degrade to storage/read-only cleanly
without ever blocking on a network call.

Scope of this first slice: task lifecycle (create/stop/cancel/continue). VM,
file, terminal and port-forward surfaces are added incrementally as their
routes land — mirroring the taskflow interface names so behavior matches.
"""
from __future__ import annotations

from typing import Any

from loguru import logger

from .config import settings


class AgentComposeError(RuntimeError):
    """Base error for agent-compose client failures."""


class AgentComposeDisabled(AgentComposeError):
    """Raised when orchestration is attempted while the adapter is disabled."""


class AgentComposeClient:
    """Thin async HTTP client for the external agent-compose orchestrator.

    Disabled by default. All methods short-circuit with ``AgentComposeDisabled``
    unless ``AGENT_COMPOSE_ENABLED`` is set and a base URL is configured, so the
    task surface never depends on the runtime being present.
    """

    def __init__(self) -> None:
        self._base_url = settings.agent_compose_base_url.rstrip("/")
        self._token = settings.agent_compose_token
        self._timeout = max(1, settings.agent_compose_timeout)

    @property
    def enabled(self) -> bool:
        return bool(settings.agent_compose_enabled and self._base_url)

    def _require_enabled(self) -> None:
        if not self.enabled:
            raise AgentComposeDisabled(
                "agent-compose orchestration disabled; set AGENT_COMPOSE_ENABLED=1 "
                "and AGENT_COMPOSE_BASE_URL to enable"
            )

    async def _request(self, method: str, path: str, payload: dict | None = None) -> dict[str, Any]:
        self._require_enabled()
        import aiohttp

        url = f"{self._base_url}{path}"
        headers = {"Content-Type": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        timeout = aiohttp.ClientTimeout(total=self._timeout)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.request(method, url, json=payload, headers=headers) as resp:
                body = await resp.json(content_type=None)
                if resp.status >= 400:
                    raise AgentComposeError(f"agent-compose HTTP {resp.status}: {body}")
                # taskflow wraps responses as {code, message, data}.
                if isinstance(body, dict) and "data" in body:
                    return body.get("data") or {}
                return body if isinstance(body, dict) else {}

    # ---- VM lifecycle (mirrors taskflow.VirtualMachiner) ------------------
    # MonkeyCode starts a task by creating a VM (VirtualMachiner().Create); the
    # CLI agent inside the VM then drives the task. We mirror that entry point.
    async def create_vm(self, req: dict) -> dict[str, Any]:
        return await self._request("POST", "/api/v1/vms", req)

    async def delete_vm(self, vm_id: str) -> dict[str, Any]:
        return await self._request("DELETE", f"/api/v1/vms/{vm_id}")

    # ---- Task lifecycle (mirrors taskflow.TaskManager) --------------------
    async def create_task(self, req: dict) -> dict[str, Any]:
        return await self._request("POST", "/api/v1/tasks", req)

    async def stop_task(self, task_id: str) -> dict[str, Any]:
        return await self._request("POST", f"/api/v1/tasks/{task_id}/stop")

    async def cancel_task(self, task_id: str) -> dict[str, Any]:
        return await self._request("POST", f"/api/v1/tasks/{task_id}/cancel")

    async def continue_task(self, task_id: str, req: dict) -> dict[str, Any]:
        return await self._request("POST", f"/api/v1/tasks/{task_id}/continue", req)


agent_compose_client = AgentComposeClient()


def get_agent_compose_client() -> AgentComposeClient:
    return agent_compose_client
