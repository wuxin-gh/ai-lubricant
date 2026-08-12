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

import json
from typing import Any, Optional

from .errors import NodeServerUnavailable, RPCError
from .normalization import (
    NODE_ROLE_TO_PROTO,
    NODE_STARTUP_TO_PROTO,
    NODE_STATUS_TO_PROTO,
    normalize_node_info,
)

# Binary upload limits, kept in lockstep with the node (host_file_upload.go) and
# the control service (node_server/service.py). 1 MiB per chunk keeps each
# Connect frame small; 10 MiB total matches the browser-side cap.
_MAX_UPLOAD_CHUNK_BYTES = 1024 * 1024
_MAX_UPLOAD_TOTAL_BYTES = 10 * 1024 * 1024


def _decode_session_event(evt) -> Optional[dict]:
    """Project one protobuf ``NodeSessionEvent`` onto a JSON-safe dict.

    ``payload_json`` is parsed here so the browser gets a real object instead of
    a JSON-string-inside-JSON; an unparseable payload degrades to raw text.
    """
    which = evt.WhichOneof("event")
    if which == "output":
        out = evt.output
        return {
            "kind": "output",
            "session_id": out.session_id,
            "stream": "stderr" if out.stream == 2 else "stdout",
            "offset": out.offset,
            "text": out.data.decode("utf-8", "replace"),
            "created_at": out.created_at,
        }
    if which == "structured":
        item = evt.structured
        payload: Any = None
        if item.payload_json:
            try:
                payload = json.loads(item.payload_json)
            except (ValueError, TypeError):
                payload = {"raw": item.payload_json}
        return {
            "kind": "structured",
            "session_id": item.session_id,
            "seq": item.seq,
            "event_type": item.event_type,
            "item_type": item.item_type,
            "agent_id": item.agent_id,
            "payload": payload,
            "created_at": item.created_at,
        }
    if which == "result":
        res = evt.result
        return {
            "kind": "result",
            "session_id": res.session_id,
            "exit_code": res.exit_code,
            "success": res.success,
            "error": res.error,
        }
    return None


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

    async def get_public_ip_lookup_config(self) -> dict[str, Any]:
        return await self._rpc("GetPublicIPLookupConfig")

    async def update_public_ip_lookup_config(
        self, ipv4_urls: list[str], ipv6_urls: list[str]
    ) -> dict[str, Any]:
        return await self._rpc(
            "UpdatePublicIPLookupConfig",
            {"ipv4Urls": list(ipv4_urls or []), "ipv6Urls": list(ipv6_urls or [])},
        )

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

    async def self_upgrade_node(self, node_id: str, *, target: dict | None = None) -> dict[str, Any]:
        return await self._rpc("SelfUpgradeNode", {"nodeId": node_id, "target": target})

    async def runtime_upgrade_node(self, node_id: str, *, target: dict | None = None) -> dict[str, Any]:
        return await self._rpc("RuntimeUpgradeNode", {"nodeId": node_id, "target": target})

    # ── dispatch plane ──────────────────────────────────────────────────────
    # Protobuf JSON requires real arrays for repeated fields. Normalize at the
    # sending boundary as well as the control-server parser so mixed-version
    # deployments never emit `skills: null` or JSON-encoded strings like
    # `skills: "[]"` (JSONB/legacy rows can surface in that form).
    _SESSION_REPEATED_FIELDS = ("mcps", "skills", "plugins", "env", "volumes")

    @staticmethod
    def _normalize_session_repeated(value: Any) -> list:
        if value is None:
            return []
        if isinstance(value, list):
            return value
        if isinstance(value, str):
            try:
                decoded = json.loads(value)
            except json.JSONDecodeError:
                return []
            return decoded if isinstance(decoded, list) else []
        return []

    async def dispatch_session(self, node_id: str | None, session: dict) -> dict[str, Any]:
        normalized = dict(session or {})
        for field in self._SESSION_REPEATED_FIELDS:
            if field in normalized:
                normalized[field] = self._normalize_session_repeated(normalized[field])
        msg: dict[str, Any] = {"session": normalized}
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

    async def restart_node_session_runtime(self, session_id: str, *, fresh: bool = False) -> dict[str, Any]:
        return await self._rpc("RestartNodeSessionRuntime", {"sessionId": session_id, "fresh": fresh})

    async def configure_node_session_llm(self, session_id: str, llm: dict) -> dict[str, Any]:
        return await self._rpc("ConfigureNodeSessionLLM", {"sessionId": session_id, "llm": llm or {}})

    async def configure_node_session_mode(self, session_id: str, mode: str) -> dict[str, Any]:
        return await self._rpc("ConfigureNodeSessionMode", {"sessionId": session_id, "mode": mode or ""})

    async def delete_node_session(self, session_id: str) -> dict[str, Any]:
        return await self._rpc("DeleteNodeSession", {"sessionId": session_id})

    async def send_session_input(
        self,
        session_id: str,
        kind: str,
        text: str = "",
        *,
        model: str = "",
        mode: str = "",
        llm: dict | None = None,
    ) -> dict[str, Any]:
        """Send one turn (or eof/cancel) into an interactive session's stdin.

        model/mode/llm carry the session's current config snapshot so the node
        re-prepares the provider for THIS turn. Left empty, the node fills them
        from its own session mirror — so existing callers that pass only text
        keep working and still pick up the latest config.
        """
        msg: dict[str, Any] = {"sessionId": session_id, "kind": kind, "text": text}
        if model:
            msg["model"] = model
        if mode:
            msg["mode"] = mode
        if llm is not None:
            msg["llm"] = llm
        return await self._rpc("SendSessionInput", msg)

    async def follow_session_events(self, session_id: str):
        """Stream a session's live events as decoded JSON dicts.

        Consumes the control plane's ``FollowNodeSession`` Connect server-stream
        (5-byte envelope + protobuf ``NodeSessionEvent``) and yields one dict per
        event so callers (the browser SSE bridge) never see protobuf. Each dict
        has a ``kind`` of ``output`` / ``structured`` / ``result``. The generator
        ends after a ``result`` event or when the upstream stream closes.
        """
        self._require_remote()
        import aiohttp

        from node_server import agentcompose_v2_pb2 as pb
        from node_server import envelope

        url = f"{self._base_url}/agentcompose.v2.NodeService/FollowNodeSession"
        headers = {
            "Content-Type": envelope.CONTENT_TYPE,
            "Connect-Protocol-Version": "1",
            "Authorization": f"Bearer {self._token}",
        }
        req = pb.FollowNodeSessionRequest(session_id=session_id)
        body = envelope.encode_message(req)
        timeout = aiohttp.ClientTimeout(total=None)
        decoder = envelope.FrameDecoder()
        async with aiohttp.ClientSession(timeout=timeout) as client:
            async with client.post(url, data=body, headers=headers) as response:
                if response.status >= 400:
                    detail = await response.text()
                    raise NodeServerUnavailable(
                        f"follow session {session_id} HTTP {response.status}: {detail}"
                    )
                async for chunk in response.content.iter_chunked(64 * 1024):
                    decoder.feed(chunk)
                    while True:
                        frame = decoder.next_frame()
                        if frame is None:
                            break
                        flags, payload = frame
                        if flags & envelope.FLAG_END_STREAM:
                            return
                        evt = pb.NodeSessionEvent()
                        try:
                            evt.ParseFromString(payload)
                        except Exception:  # noqa: BLE001 - skip an undecodable frame
                            continue
                        decoded = _decode_session_event(evt)
                        if decoded is not None:
                            yield decoded
                            if decoded.get("kind") == "result":
                                return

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

    async def upload_file(
        self,
        node_id: str,
        path: str,
        data: bytes,
        *,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Upload a whole file to a node host by streaming ≤1 MiB chunks.

        Each chunk is a ``HostFileUpload`` call; the node appends to a temp file
        and, on the ``final`` chunk, verifies size + sha256 and atomically
        renames into place. We drive chunk ordering (offset advances by the
        acked ``bytesWritten``) and stop on the first non-ok chunk so a failure
        surfaces immediately with the node's error text.
        """
        import base64
        import hashlib
        import uuid

        total = len(data)
        if total > _MAX_UPLOAD_TOTAL_BYTES:
            raise RPCError(
                "invalid_argument",
                f"文件超过 {_MAX_UPLOAD_TOTAL_BYTES} 字节上限",
            )
        upload_id = uuid.uuid4().hex
        sha256 = hashlib.sha256(data).hexdigest()

        offset = 0
        last: dict[str, Any] = {}
        # An empty file still needs one final chunk to create + rename it.
        while True:
            chunk = data[offset : offset + _MAX_UPLOAD_CHUNK_BYTES]
            is_final = offset + len(chunk) >= total
            last = await self._rpc("HostFileUpload", {
                "nodeId": node_id,
                "uploadId": upload_id,
                "path": path,
                "offset": offset,
                "data": base64.b64encode(chunk).decode("ascii"),
                "totalSize": total,
                "sha256": sha256 if is_final else "",
                "overwrite": bool(overwrite),
                "final": is_final,
            })
            if not last.get("ok"):
                # The node aborts and drops the temp file on any failure; stop
                # rather than sending further chunks against a closed session.
                break
            offset += len(chunk)
            if is_final:
                break
        return {
            "ok": bool(last.get("ok")),
            "bytes_written": int(last.get("bytesWritten") or 0),
            "path": last.get("path") or path,
            "error": last.get("error") or "",
        }


_node_client = NodeClient()


def get_local_node_client() -> NodeClient:
    """Return the shared remote node client (name kept for caller compatibility)."""
    return _node_client
