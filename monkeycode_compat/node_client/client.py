"""Remote-only node control client (data service side).

The data service never hosts the node control plane. Every call here dials the
separate control process over the existing Connect unary-over-HTTP contract
(``POST {base}/agentcompose.v2.NodeService/{Method}`` with camelCase JSON, proto
enum names, ``Connect-Protocol-Version: 1``, and a Bearer token). Control-plane
address / token / timeout come from ``agent_compose_base_url`` /
``node_control_token`` / ``agent_compose_timeout``.

Method names / args / return shapes are byte-compatible with the retired
in-process ``LocalNodeClient`` so every data-side caller works unchanged. When
the base url / token are unset, calls raise :class:`NodeServerUnavailable`
rather than degrading silently — the data process must never host the control
plane itself.
"""
from __future__ import annotations

from typing import Any

from .errors import NodeServerUnavailable, RPCError
from .normalization import (
    NODE_ROLE_TO_PROTO,
    NODE_STARTUP_TO_PROTO,
    NODE_STATUS_TO_PROTO,
    normalize_node_info,
)


class NodeClient:
    """Async facade that dials the control process over Connect unary HTTP."""

    @property
    def _base_url(self) -> str:
        from ..config import settings

        return (settings.agent_compose_base_url or "").rstrip("/")

    @property
    def _token(self) -> str:
        from ..config import settings

        return settings.node_control_token or ""

    @property
    def _timeout(self) -> int:
        from ..config import settings

        return max(1, settings.agent_compose_timeout)

    @property
    def enabled(self) -> bool:
        """True when a control base url + token are configured.

        Actual reachability of the control process is only checked on a call.
        """
        return bool(self._base_url and self._token)

    def _require_remote(self) -> None:
        if not self._base_url or not self._token:
            raise NodeServerUnavailable(
                "未配置控制面 agent_compose_base_url/token，无法连接节点控制服务"
            )

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "Authorization": f"Bearer {self._token}",
        }

    async def _rpc(self, method: str, msg: dict | None = None) -> dict[str, Any]:
        """Call the control process using the Connect unary contract.

        Transport failures become ``NodeServerUnavailable`` so existing route
        guards map them to a bounded 503 and node listings degrade safely.
        Connect error envelopes preserve their domain code as ``RPCError``.
        """
        self._require_remote()
        import aiohttp

        url = f"{self._base_url}/agentcompose.v2.NodeService/{method}"
        timeout = aiohttp.ClientTimeout(total=self._timeout)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(url, json=msg or {}, headers=self._headers()) as resp:
                    try:
                        body = await resp.json(content_type=None)
                    except Exception as exc:  # noqa: BLE001
                        raise NodeServerUnavailable(
                            f"控制面 {method} 返回了无效响应: {exc}"
                        ) from exc
                    if resp.status >= 400:
                        if isinstance(body, dict) and body.get("code"):
                            raise RPCError(
                                str(body.get("code")),
                                str(body.get("message") or f"control RPC {method} failed"),
                            )
                        raise NodeServerUnavailable(
                            f"控制面 {method} HTTP {resp.status}: {body}"
                        )
                    return body if isinstance(body, dict) else {}
        except (NodeServerUnavailable, RPCError):
            raise
        except Exception as exc:  # noqa: BLE001
            raise NodeServerUnavailable(f"控制面 {method} 不可用: {exc}") from exc

    # ── management plane ────────────────────────────────────────────────────
    async def list_nodes(self, status: str | None = None) -> list[dict[str, Any]]:
        msg: dict[str, Any] = {}
        proto_status = NODE_STATUS_TO_PROTO.get((status or "").strip().lower()) if status else None
        if proto_status:
            msg["status"] = proto_status
        resp = await self._rpc("ListNodes", msg)
        wire_nodes = resp.get("nodes") or []
        rows = [normalize_node_info(n) for n in wire_nodes]
        for row, wire in zip(rows, wire_nodes):
            row["active_sessions"] = len(row.get("active_session_ids") or [])
            row["capacity"] = dict(wire.get("capacity") or {})
        return rows

    async def set_node_capacity(self, node_id: str, capacity: dict | None) -> dict[str, Any]:
        return await self._rpc("SetNodeCapacity", {"nodeId": node_id, "capacity": capacity or {}})

    async def approve_node(self, node_id: str) -> dict[str, Any]:
        resp = await self._rpc("ApproveNode", {"nodeId": node_id})
        return normalize_node_info(resp.get("node") or {}) if resp else {}

    async def revoke_node(self, node_id: str) -> dict[str, Any]:
        resp = await self._rpc("RevokeNode", {"nodeId": node_id})
        return normalize_node_info(resp.get("node") or {}) if resp else {}

    async def delete_node(self, node_id: str, *, force: bool = True) -> dict[str, Any]:
        resp = await self._rpc("DeleteNode", {"nodeId": node_id, "force": force})
        return {"deleted": bool(resp.get("deleted"))}

    async def onboard_node(
        self,
        role: str = "execution",
        startup_method: str = "standalone",
        node_name: str | None = None,
        manager_node_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        msg: dict[str, Any] = {
            "role": NODE_ROLE_TO_PROTO.get(role, "NODE_ROLE_EXECUTION"),
            "startupMethod": NODE_STARTUP_TO_PROTO.get(
                startup_method, "NODE_STARTUP_METHOD_STANDALONE"
            ),
        }
        if node_name:
            msg["nodeName"] = node_name
        if manager_node_id:
            msg["managerNodeId"] = manager_node_id
        if labels:
            msg["labels"] = {str(k): str(v) for k, v in labels.items()}
        resp = await self._rpc("OnboardNode", msg)
        node = normalize_node_info(resp.get("node") or {}) if resp else {}
        return {
            "node_id": resp.get("nodeId") or node.get("node_id") or "",
            "secret": resp.get("secret") or "",
            "otpauth_uri": resp.get("otpauthUri") or "",
            "install_command": resp.get("installCommand") or "",
            "script_url": resp.get("scriptUrl") or "",
            "launched": bool(resp.get("launched")),
            "node": node,
        }

    async def revoke_onboard_node(self, node_id: str) -> dict[str, Any]:
        resp = await self._rpc("RevokeOnboardNode", {"nodeId": node_id})
        return {
            "deleted": bool(resp.get("deleted")),
            "revoked": bool(resp.get("revoked")),
            "node": normalize_node_info(resp.get("node") or {}) if resp.get("node") else {},
        }

    async def move_node(self, node_id: str, manager_node_id: str) -> dict[str, Any]:
        resp = await self._rpc("MoveNode", {"nodeId": node_id, "managerNodeId": manager_node_id})
        return normalize_node_info(resp.get("node") or {})

    async def manage_editor(self, node_id: str, editor: str, action: str) -> dict[str, Any]:
        return await self._rpc("ManageEditor", {"nodeId": node_id, "editor": editor, "action": action})

    async def self_upgrade_node(self, node_id: str) -> dict[str, Any]:
        return await self._rpc("SelfUpgradeNode", {"nodeId": node_id})

    # ── dispatch plane ──────────────────────────────────────────────────────
    async def dispatch_session(self, node_id: str | None, session: dict) -> dict[str, Any]:
        msg: dict[str, Any] = {"session": session}
        if node_id:
            msg["nodeId"] = node_id
        return await self._rpc("DispatchSession", msg)

    async def start_node_session_runtime(self, session_id: str) -> dict[str, Any]:
        return await self._rpc("StartNodeSessionRuntime", {"sessionId": session_id})

    async def apply_node_session_mcps(self, session_id: str, mcps: list[dict]) -> dict[str, Any]:
        return await self._rpc("ApplyNodeSessionMCPs", {"sessionId": session_id, "mcps": mcps or []})

    async def apply_node_session_skills(self, session_id: str, skills: list[dict]) -> dict[str, Any]:
        return await self._rpc("ApplyNodeSessionSkills", {"sessionId": session_id, "skills": skills or []})

    async def apply_node_session_plugins(self, session_id: str, plugins: list[dict]) -> dict[str, Any]:
        return await self._rpc("ApplyNodeSessionPlugins", {"sessionId": session_id, "plugins": plugins or []})

    async def restart_node_session_runtime(self, session_id: str) -> dict[str, Any]:
        return await self._rpc("RestartNodeSessionRuntime", {"sessionId": session_id})

    async def configure_node_session_llm(self, session_id: str, llm: dict) -> dict[str, Any]:
        return await self._rpc("ConfigureNodeSessionLLM", {"sessionId": session_id, "llm": llm or {}})

    async def delete_node_session(self, session_id: str) -> dict[str, Any]:
        return await self._rpc("DeleteNodeSession", {"sessionId": session_id})

    async def send_session_input(self, session_id: str, kind: str, text: str = "") -> dict[str, Any]:
        return await self._rpc("SendSessionInput", {"sessionId": session_id, "kind": kind, "text": text})

    async def host_exec(
        self,
        node_id: str,
        command: str,
        *,
        cwd: str = "",
        timeout_ms: int = 0,
        max_output_bytes: int = 0,
    ) -> dict[str, Any]:
        return await self._rpc("HostExec", {
            "nodeId": node_id, "command": command, "cwd": cwd,
            "timeoutMs": max(int(timeout_ms or 0), 0),
            "maxOutputBytes": max(int(max_output_bytes or 0), 0),
        })


_node_client = NodeClient()


def get_local_node_client() -> NodeClient:
    """Return the shared remote node client (name kept for caller compatibility)."""
    return _node_client
