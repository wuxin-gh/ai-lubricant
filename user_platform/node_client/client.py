"""Node control client (data service side).

Since D1 the node control plane runs **inside this process** (main's lifespan
calls ``node_server.wiring.startup(app)``), so the default path is an
**in-process direct call**: :meth:`NodeClient._rpc` dispatches straight to
``node_server.unary_api.dispatch_unary`` — no socket, no port, no token, no
``AGENT_COMPOSE_BASE_URL`` to configure. Same gateway, same event loop.

Only when the control plane is NOT hosted here (split-process deployments,
``node_server_enabled=false``) does it fall back to the Connect unary-over-HTTP
contract (``POST {base}/agentcompose.v2.NodeService/{Method}`` with camelCase
JSON, proto enum names, ``Connect-Protocol-Version: 1``, and a Bearer token),
addressed by ``agent_compose_base_url`` / ``node_control_token``.

Method names / args / return shapes are byte-compatible across both paths, so
every data-side caller works unchanged. When neither an in-process service nor
remote config is available, calls raise :class:`NodeServerUnavailable` rather
than degrading silently.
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
# Control-plane long operations wait for a node ack after a download/extract or
# npm install. This must sit STRICTLY ABOVE the control plane's worst-case
# window: the unified UpgradeNode drives RuntimeUpgrade then SelfUpgrade
# sequentially inside one request, so its budget is the SUM
# (node_server.service.UPGRADE_TOTAL_ACK_BUDGET = 900 + 60 = 960s), not the
# larger of the two. If this outer timeout fires first, the caller sees a bogus
# 503 while the node is still working and the inner window is never reached.
NODE_LONG_RPC_TIMEOUT = 1020.0
# HostExec: the node runs the command under the request's own timeout_ms
# (default 2 min, hard cap 10 min). Mirror the control plane's derivation so a
# legitimate multi-minute command is not cut off by the 30s global default.
NODE_HOST_EXEC_DEFAULT_TIMEOUT_MS = 2 * 60 * 1000
NODE_HOST_EXEC_MAX_TIMEOUT_MS = 10 * 60 * 1000
NODE_HOST_EXEC_SLACK = 60.0


class NodeClient:
    """Async facade for the node control plane.

    Default path: **in-process** — when the control plane is mounted in this
    process (the normal D1 topology), calls dispatch straight to
    ``node_server.unary_api.dispatch_unary`` with no network hop. Falls back to
    Connect unary HTTP only when ``AGENT_COMPOSE_BASE_URL`` is explicitly set
    (split-process / remote control plane).
    """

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

    def _in_process_service(self):
        """Return the live in-process NodeService, or None if not mounted here.

        D1 merged the control plane into main; ``node_server.wiring.get_service``
        holds the singleton built in main's lifespan. When it is present we skip
        the network entirely. A None here means either the control plane is
        disabled (``node_server_enabled=false``) or this process is a pure data
        deployment that dials a remote control plane over HTTP.
        """
        try:
            from node_server.wiring import get_service
        except Exception:  # noqa: BLE001 - node_server not importable in this context
            return None
        return get_service()

    @property
    def enabled(self) -> bool:
        """True when control is reachable — in-process OR via configured remote.

        The in-process path is the normal D1 topology (no config needed). The
        remote path requires an explicit ``AGENT_COMPOSE_BASE_URL`` + token; it
        exists for split-process deployments where the control plane is not
        mounted in this process.
        """
        return self._in_process_service() is not None or bool(self._base_url and self._token)

    def _require_remote(self) -> None:
        if not self._base_url or not self._token:
            raise NodeServerUnavailable(
                "节点控制面未启用：本进程未挂载控制面，且未配置 agent_compose_base_url/token"
            )

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "Authorization": f"Bearer {self._token}",
        }

    async def _rpc(
        self, method: str, msg: dict | None = None, *, timeout: float | None = None
    ) -> dict[str, Any]:
        """Call one NodeService unary method.

        In-process (default): dispatch straight to the live NodeService — no
        socket, no port, no token. The control plane's own ``asyncio.wait_for``
        budgets own the timeout for every long op (host_exec / upgrade / install
        ack windows), so no outer ``timeout`` is needed here.

        Remote fallback (split-process): dial the Connect unary HTTP contract
        when an explicit ``AGENT_COMPOSE_BASE_URL`` is configured and the
        in-process service is unavailable. Transport failures become
        ``NodeServerUnavailable``; Connect error envelopes preserve their domain
        code as ``RPCError``.
        """
        # In-process fast path: same process, same loop, no network.
        service = self._in_process_service()
        if service is not None:
            from node_server.service import RPCError as _SvcRPCError
            from node_server.unary_api import dispatch_unary

            try:
                return await dispatch_unary(service, method, msg or {})
            except _SvcRPCError as exc:
                # node_server.service.RPCError carries the same (code, message)
                # shape as the data-side RPCError; re-raise as the data-side
                # type so callers catch one thing.
                raise RPCError(str(exc.code), str(exc.message)) from exc

        # Remote fallback: explicit config points at a separate control process.
        self._require_remote()
        import aiohttp

        url = f"{self._base_url}/agentcompose.v2.NodeService/{method}"
        total_seconds = float(timeout or self._timeout)
        timeout = aiohttp.ClientTimeout(total=total_seconds)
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
            # asyncio/aiohttp 超时异常的 str() 是空串，直接 f-string 会拼出
            # 「控制面 UpgradeNode 不可用: 」这种裸冒号，运维无法判断是超时还是
            # 拒绝连接。这里给无消息异常补上类型名 + 本次调用超时值。
            detail = str(exc) or f"{type(exc).__name__}（{total_seconds:.0f}s 内未返回）"
            raise NodeServerUnavailable(f"控制面 {method} 不可用: {detail}") from exc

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

    async def get_node_proxy_config(self, node_id: str) -> dict[str, Any]:
        return await self._rpc("GetNodeProxyConfig", {"nodeId": node_id})

    async def update_node_proxy_config(
        self, node_id: str, proxy_config_id: str = ""
    ) -> dict[str, Any]:
        return await self._rpc(
            "UpdateNodeProxyConfig",
            {"nodeId": node_id, "proxyConfigId": (proxy_config_id or "").strip()},
        )

    async def set_node_last_proxy(self, node_id: str, proxy_config_id: str = "") -> dict[str, Any]:
        """记录某节点上次成功升级所用的代理，供升级弹窗预选。"""
        return await self._rpc(
            "SetNodeLastProxy",
            {"nodeId": node_id, "proxyConfigId": (proxy_config_id or "").strip()},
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

    async def reset_node_credential(self, node_id: str) -> dict[str, Any]:
        """为同一节点轮换 TOTP secret（不重新入驻），并踢掉其在线连接。

        返回 ``{node_id, secret, otpauth_uri, disconnected}``；``secret`` 只在此
        次响应可见（DB 只存密封副本），调用方必须立即交还给操作者，禁止落日志。
        """
        resp = await self._rpc("ResetNodeCredential", {"nodeId": node_id})
        return {
            "node_id": resp.get("nodeId") or "",
            "secret": resp.get("secret") or "",
            "otpauth_uri": resp.get("otpauthUri") or "",
            "disconnected": bool(resp.get("disconnected")),
        }

    async def onboard_node(
        self,
        role: str = "execution",
        startup_method: str = "standalone",
        node_name: str | None = None,
        manager_node_id: str | None = None,
        labels: dict[str, str] | None = None,
        proxy_config_id: str = "",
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
        msg["proxyConfigId"] = (proxy_config_id or "").strip()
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

    async def rename_node(self, node_id: str, name: str) -> dict[str, Any]:
        resp = await self._rpc("RenameNode", {"nodeId": node_id, "name": name})
        return normalize_node_info(resp.get("node") or {})

    async def manage_editor(self, node_id: str, editor: str, action: str, registry: str = "") -> dict[str, Any]:
        # 节点跑官方安装/升级/卸载命令（npm i -g / npm rm -g …）可能数分钟；控制面
        # ack 窗口 600s，数据面调用必须覆盖这个窗口，否则 30s 全局超时会先掐断 →
        # 503「不可用」假象。registry 非空时下发给节点（npm --registry）：MIRROR_MODE=cn
        # 时由 nodes_service 从 mirror_settings 取 npmmirror 带进来，海外为空不注入。
        msg: dict[str, Any] = {"nodeId": node_id, "editor": editor, "action": action}
        if registry:
            msg["registry"] = registry
        return await self._rpc("ManageEditor", msg, timeout=NODE_LONG_RPC_TIMEOUT)

    async def refresh_node_labels(self, node_id: str) -> dict[str, Any]:
        """RefreshNodeLabels：让在线节点重新探测全部能力标签并回传快照。

        节点侧重跑注册时同一套探测（编辑器/host tool 版本、机器信息、
        运维者标签），控制面 ack 窗口 45s（探测预算 30s + 往返余量）；
        这里用长超时覆盖，避免全局 30s 先掐断报假 503。
        """
        return await self._rpc(
            "RefreshNodeLabels",
            {"nodeId": node_id},
            timeout=NODE_LONG_RPC_TIMEOUT,
        )

    async def record_editor_version(self, node_id: str, editor: str, version: str) -> dict[str, Any]:
        """RecordEditorVersion：数据侧把「这个编辑器已装/已部署」落进台账。

        CLI 编辑器的安装 ack 自带这个折叠（见控制面 _store_editor_version）；
        内置运行时（lubricant）的部署是 HostExec 编排、不走 ManageEditor ack，
        成功后必须显式调本方法，否则节点上报的 providers（启动时冻结）里
        永远没有 lubricant，页面刷新一直显示「未安装」。"""
        return await self._rpc(
            "RecordEditorVersion",
            {"nodeId": node_id, "editor": editor, "version": version},
        )

    async def unregister_editor_version(self, node_id: str, editor: str) -> dict[str, Any]:
        """UnregisterEditorVersion：数据侧把「这个编辑器/运行时已卸载」从台账清掉。

        与 :meth:`record_editor_version` 成对的卸载方向：CLI 编辑器卸载的 ack
        自带反向折叠（见控制面 manage_editor）；内置运行时（lubricant）的卸载
        是 HostExec 编排、不走 ManageEditor ack，成功后必须显式调本方法，否则
        editor_version_lubricant 标签与 providers 折叠永远清不掉，页面刷新一直
        显示「已安装」。"""
        return await self._rpc(
            "UnregisterEditorVersion",
            {"nodeId": node_id, "editor": editor},
        )

    async def install_host_tool(
        self, node_id: str, tool: str, *, target: dict | None = None
    ) -> dict[str, Any]:
        """InstallHostTool：让在线节点安装宿主级运行依赖（当前仅 nodejs）。

        下载 URL/sha/代理三字段与 runtime 升级的 ``target`` 同构，由数据侧
        （node_upgrade_targets.resolve_proxy + 版本/镜像配置）解析好再下发。
        节点下载 ~30MB 归档 + 解压 + 探测可能数分钟，控制面 ack 窗口 600s，
        这里用同口径长超时，避免全局 30s 先掐断报假 503。
        """
        return await self._rpc(
            "InstallHostTool",
            {"nodeId": node_id, "tool": tool, "target": target},
            timeout=NODE_LONG_RPC_TIMEOUT,
        )

    async def start_host_tool_job(
        self,
        node_id: str,
        job_id: str,
        *,
        tool: str = "xcode",
        target_version: str = "",
        download_url: str = "",
        download_size_bytes: int = 0,
        sha256: str = "",
        proxy_mode: str = "",
        proxy_url: str = "",
        proxy_url_prefix: str = "",
        timeout_seconds: int = 0,
    ) -> dict[str, Any]:
        """StartHostToolJob：启动异步宿主工具安装任务（当前仅 Xcode）。

        与 InstallHostTool 的同步 ack 不同，这里节点只回「受理」ack（30s
        窗口），下载/解压/激活以事件帧流回、以恰好一个 result 帧收尾——
        .xip 安装动辄数小时，同步窗口必然超时。job_id 由数据侧铸造，用于
        轮询与取消。
        """
        return await self._rpc(
            "StartHostToolJob",
            {
                "nodeId": node_id,
                "jobId": job_id,
                "tool": tool,
                "targetVersion": target_version,
                "downloadUrl": download_url,
                "downloadSizeBytes": download_size_bytes,
                "sha256": sha256,
                "proxyMode": proxy_mode,
                "proxyUrl": proxy_url,
                "proxyUrlPrefix": proxy_url_prefix,
                "timeoutSeconds": timeout_seconds,
            },
        )

    async def get_host_tool_job_status(self, node_id: str, job_id: str) -> dict[str, Any]:
        """GetHostToolJobStatus：轮询异步宿主工具安装任务的进度快照。"""
        return await self._rpc(
            "GetHostToolJobStatus", {"nodeId": node_id, "jobId": job_id}
        )

    async def cancel_host_tool_job(self, node_id: str, job_id: str) -> dict[str, Any]:
        """CancelHostToolJob：请求取消运行中的宿主工具安装任务（阶段边界协作取消）。"""
        return await self._rpc(
            "CancelHostToolJob", {"nodeId": node_id, "jobId": job_id}
        )

    async def list_node_environments(self, node_id: str) -> list[dict[str, Any]]:
        """List the named shared environments owned by a node (server ledger)."""
        resp = await self._rpc("ListNodeEnvironments", {"nodeId": node_id})
        envs = resp.get("environments") or []
        return [e for e in envs if isinstance(e, dict)]

    async def manage_environment(
        self, node_id: str, env_id: str, action: str, git: dict | None = None,
        target_path: str = "", repos: list[dict] | None = None, repo_name: str = "",
    ) -> dict[str, Any]:
        """Create ("create") / remove ("remove") a shared environment, or delete
        one repo subdirectory ("remove_repo").

        ``git`` 只在 create 时有意义：fresh/worktree 模式把项目仓库 clone 好，让
        第一个任务只做 `git worktree add`（秒级）。``target_path``：空 = clone 进
        环境共享检出（worktree 模式）；非空 = clone 进该绝对路径（fresh 模式）。
        remove 与导入模式都不带这两者（目录本就存在/操作者自己的）。

        ``repos``：多 git 配置的追加仓 ``[{name, git: {...}}]``（主仓约定第一且
        同时填 ``git``）；``repo_name``：remove_repo 的目标子目录名。
        """
        payload = {"nodeId": node_id, "envId": env_id, "action": action}
        if git:
            payload["git"] = git
        if target_path:
            payload["target_path"] = target_path
        if repos:
            payload["repos"] = repos
        if repo_name:
            payload["repo_name"] = repo_name
        return await self._rpc("ManageNodeEnvironment", payload)

    async def sync_environment(
        self, node_id: str, env_id: str, skills: list[dict], plugins: list[dict]
    ) -> dict[str, Any]:
        """Install the exact desired skill/plugin set into an environment HOME."""
        return await self._rpc(
            "SyncNodeEnvironment",
            {"nodeId": node_id, "envId": env_id, "skills": skills, "plugins": plugins},
        )

    async def inspect_environment(self, node_id: str, env_id: str) -> dict[str, Any]:
        """Report what is physically installed in an environment HOME."""
        return await self._rpc(
            "InspectNodeEnvironment", {"nodeId": node_id, "envId": env_id}
        )

    async def inspect_system_env(self, node_id: str, provider: str = "") -> dict[str, Any]:
        """Report what the providers would discover in the operator's real HOME."""
        return await self._rpc(
            "InspectNodeSystemEnv", {"nodeId": node_id, "provider": provider}
        )

    async def sync_system_env(
        self,
        node_id: str,
        skills: list[dict],
        plugins: list[dict],
        overwrite: bool = False,
        remove: list[str] | None = None,
    ) -> dict[str, Any]:
        """Install platform resources into the operator's HOME (incremental)."""
        return await self._rpc(
            "SyncNodeSystemEnv",
            {
                "nodeId": node_id,
                "skills": skills,
                "plugins": plugins,
                "overwrite": bool(overwrite),
                "remove": list(remove or []),
            },
        )

    async def archive_system_env_resource(
        self, node_id: str, kind: str, name: str, upload_url: str, upload_token: str
    ) -> dict[str, Any]:
        """Tar one resource out of the operator's HOME and POST it to upload_url."""
        return await self._rpc(
            "ArchiveNodeSystemEnvResource",
            {
                "nodeId": node_id,
                "kind": kind,
                "name": name,
                "uploadUrl": upload_url,
                "uploadToken": upload_token,
            },
        )

    async def ios_discover(self, node_id: str) -> dict[str, Any]:
        """Request an ios_host to enumerate its attached iOS devices."""
        return await self._rpc("IosDiscover", {"nodeId": node_id})

    async def ios_claim_device(
        self,
        node_id: str,
        udid: str,
        device_label: str,
        pairing_code: str,
        *,
        device_id: str = "",
        device_token: str = "",
    ) -> dict[str, Any]:
        """Claim an iOS device.

        Inline transport: pass ``device_id``/``device_token`` (server-minted
        credential, no redeem on the node). Legacy: pass a ``pairing_code`` the
        node redeems over HTTP.
        """
        return await self._rpc(
            "IosClaimDevice",
            {
                "nodeId": node_id,
                "udid": udid,
                "deviceLabel": device_label,
                "pairingCode": pairing_code,
                "deviceId": device_id,
                "deviceToken": device_token,
            },
        )

    async def ios_release_device(
        self, node_id: str, device_id: str, udid: str, *, delete_credential: bool = False
    ) -> dict[str, Any]:
        """Release a claimed iOS device and optionally delete its credential."""
        return await self._rpc(
            "IosReleaseDevice",
            {
                "nodeId": node_id,
                "deviceId": device_id,
                "udid": udid,
                "deleteCredential": delete_credential,
            },
        )

    async def ios_configure_device(
        self,
        node_id: str,
        device_id: str,
        udid: str,
        config_revision: int,
        *,
        transport: str = "",
        wda_bundle_id: str = "",
        xctest_config_name: str = "",
        auto_prepare: bool = False,
        renew_before_days: int = 14,
    ) -> dict[str, Any]:
        """Push WDA/transport configuration to a claimed iOS device.

        auto_prepare/renew_before_days 透传到节点：节点据此在周期 Rescan 里
        把 wdaState 从 READY 流转到 RENEWAL_DUE/EXPIRED（自动续签徽章来源）。
        节点不自主派发 renew job——派发仍在服务端扫描器（ios_auto_renew）。
        """
        return await self._rpc(
            "IosConfigureDevice",
            {
                "nodeId": node_id,
                "deviceId": device_id,
                "udid": udid,
                "configRevision": config_revision,
                "transport": transport,
                "wdaBundleId": wda_bundle_id,
                "xctestConfigName": xctest_config_name,
                "autoPrepare": bool(auto_prepare),
                "renewBeforeDays": int(renew_before_days or 0) or 14,
            },
        )

    async def get_ios_devices(self, node_id: str) -> dict[str, Any]:
        """Retrieve the cached device inventory for one ios_host node."""
        return await self._rpc("GetIosDevices", {"nodeId": node_id})

    # ── Android device management (Android USB 设备接入) ─────────────────────

    async def android_discover(self, node_id: str) -> dict[str, Any]:
        """Request a host to re-enumerate its attached Android devices."""
        return await self._rpc("AndroidDiscover", {"nodeId": node_id})

    async def android_claim_device(
        self, node_id: str, serial: str, device_label: str, pairing_code: str
    ) -> dict[str, Any]:
        """Claim an Android device: hand the app a pairing code (the node
        launches it via am start; the app redeems and the bind lands at redeem)."""
        return await self._rpc(
            "AndroidClaimDevice",
            {
                "nodeId": node_id,
                "serial": serial,
                "deviceLabel": device_label,
                "pairingCode": pairing_code,
            },
        )

    async def android_release_device(
        self, node_id: str, device_id: str, serial: str, *, uninstall_apk: bool = False
    ) -> dict[str, Any]:
        """Release an Android device (reset init state; optionally uninstall APK)."""
        return await self._rpc(
            "AndroidReleaseDevice",
            {
                "nodeId": node_id,
                "deviceId": device_id,
                "serial": serial,
                "uninstallApk": uninstall_apk,
            },
        )

    async def android_start_job(
        self,
        node_id: str,
        serial: str,
        action: str = "prepare",
        *,
        apk_url: str = "",
        apk_sha256: str = "",
        apk_size_bytes: int = 0,
        apk_version: str = "",
        job_id: str = "",
    ) -> dict[str, Any]:
        """Dispatch one Android init job (prepare/probe/install_apk/enable_tcpip)."""
        return await self._rpc(
            "AndroidStartJob",
            {
                "nodeId": node_id,
                "serial": serial,
                "action": action,
                "apkUrl": apk_url,
                "apkSha256": apk_sha256,
                "apkSizeBytes": int(apk_size_bytes or 0),
                "apkVersion": apk_version,
                "jobId": job_id,
            },
        )

    async def android_cancel_job(self, node_id: str, job_id: str) -> dict[str, Any]:
        """Cancel a running Android init job."""
        return await self._rpc("AndroidCancelJob", {"nodeId": node_id, "jobId": job_id})

    async def get_android_devices(self, node_id: str) -> dict[str, Any]:
        """Retrieve the cached Android device inventory for one node."""
        return await self._rpc("GetAndroidDevices", {"nodeId": node_id})

    async def get_android_job_status(self, node_id: str, job_id: str) -> dict[str, Any]:
        """Query an Android init job's registry snapshot."""
        return await self._rpc("GetAndroidJobStatus", {"nodeId": node_id, "jobId": job_id})

    # ── Emulator management (模拟器引擎与实例管理，平台无关) ──────────────────

    async def emulator_engines(self, node_id: str) -> dict[str, Any]:
        """Ask a node to (re)probe its emulator engines and report."""
        return await self._rpc("EmulatorEngines", {"nodeId": node_id})

    async def emulator_create(
        self,
        node_id: str,
        platform: str,
        image_id: str,
        name_prefix: str,
        count: int,
        *,
        auto_boot: bool = True,
        headless: bool = True,
        device_profile: str = "",
    ) -> dict[str, Any]:
        """Create count emulator instances from one image (optionally booting)."""
        return await self._rpc(
            "EmulatorCreate",
            {
                "nodeId": node_id,
                "platform": platform,
                "imageId": image_id,
                "namePrefix": name_prefix,
                "count": int(count or 1),
                "autoBoot": bool(auto_boot),
                "headless": bool(headless),
                "deviceProfile": device_profile,
            },
        )

    async def emulator_control(
        self, node_id: str, platform: str, instance_id: str, action: str
    ) -> dict[str, Any]:
        """Boot/shutdown/delete one emulator instance (ack waits for completion)."""
        return await self._rpc(
            "EmulatorControl",
            {
                "nodeId": node_id,
                "platform": platform,
                "instanceId": instance_id,
                "action": action,
            },
        )

    async def get_emulator_engines(self, node_id: str) -> dict[str, Any]:
        """Read the cached emulator engines report for one node."""
        return await self._rpc("GetEmulatorEngines", {"nodeId": node_id})

    async def get_emulator_jobs(self, node_id: str) -> dict[str, Any]:
        """Read cached emulator create-job progress for one node."""
        return await self._rpc("GetEmulatorJobs", {"nodeId": node_id})

    async def ios_start_wda_job(
        self,
        node_id: str,
        job_id: str,
        udid: str,
        device_id: str,
        action: str,
        *,
        artifact: dict[str, Any] | None = None,
        signing_profile: dict[str, Any] | None = None,
        wda_bundle_id: str = "",
        xctest_config_name: str = "",
    ) -> dict[str, Any]:
        """Dispatch a WDA job (prepare/renew/reinstall) to an ios_host node."""
        return await self._rpc(
            "IosStartWdaJob",
            {
                "nodeId": node_id,
                "jobId": job_id,
                "udid": udid,
                "deviceId": device_id,
                "action": action,
                "artifact": artifact,
                "signingProfile": signing_profile,
                "wdaBundleId": wda_bundle_id,
                "xctestConfigName": xctest_config_name,
            },
        )

    async def ios_start_app_job(
        self,
        node_id: str,
        job_id: str,
        udid: str,
        device_id: str,
        action: str,
        *,
        url: str = "",
        sha256: str = "",
        size_bytes: int = 0,
        bundle_id: str = "",
        signing_profile: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Dispatch an iOS app install/uninstall job to an ios_host node.

        Same lifecycle as WDA jobs (ack → progress events → one result). The
        result/progress arrive on the shared iOS job snapshot channel keyed by
        job_id.
        """
        return await self._rpc(
            "IosStartAppJob",
            {
                "nodeId": node_id,
                "jobId": job_id,
                "udid": udid,
                "deviceId": device_id,
                "action": action,
                "url": url,
                "sha256": sha256,
                "sizeBytes": size_bytes,
                "bundleId": bundle_id,
                "signingProfile": signing_profile,
            },
        )

    async def ios_start_stream(
        self, node_id: str, device_id: str, udid: str, stream_id: str,
        *, fps: int = 10, quality: int = 0, scale: int = 0,
    ) -> dict[str, Any]:
        """Start one MJPEG screen stream (frames land on the realtime device
        channel, target=device_id)."""
        return await self._rpc(
            "IosStartStream",
            {
                "nodeId": node_id,
                "deviceId": device_id,
                "udid": udid,
                "streamId": stream_id,
                "fps": fps,
                "quality": quality,
                "scale": scale,
            },
        )

    async def ios_stop_stream(self, node_id: str, stream_id: str) -> dict[str, Any]:
        """Stop one MJPEG screen stream."""
        return await self._rpc("IosStopStream", {"nodeId": node_id, "streamId": stream_id})

    async def ios_cancel_wda_job(self, node_id: str, job_id: str) -> dict[str, Any]:
        """Cancel a running WDA job."""
        return await self._rpc("IosCancelWdaJob", {"nodeId": node_id, "jobId": job_id})

    async def ios_runner_control(
        self, node_id: str, device_id: str, udid: str, action: str
    ) -> dict[str, Any]:
        """Start/stop/restart the persistent device-control runner loop on a
        claimed device (no re-claim, no credential change). action ∈
        {"start","stop","restart"}.
        """
        return await self._rpc(
            "IosRunnerControl",
            {"nodeId": node_id, "deviceId": device_id, "udid": udid, "action": action},
        )

    async def restart_elevated_node(self, node_id: str) -> dict[str, Any]:
        """Relaunch a Windows node elevated (UAC "runas") via its autostart
        launcher. Needed by the iOS 17.0–17.3 kernel-tunnel path. Returns after
        the node acks receipt; the UAC confirmation happens on the node host.
        """
        return await self._rpc("RestartElevatedNode", {"nodeId": node_id})

    async def get_ios_wda_job_status(self, node_id: str, job_id: str) -> dict[str, Any]:
        """Query WDA job status from registry snapshot."""
        return await self._rpc("GetIosWdaJobStatus", {"nodeId": node_id, "jobId": job_id})

    # ── generic node builds (project-page「构建」tab) ─────────────────────────

    async def start_node_build(
        self,
        node_id: str,
        build_id: str,
        *,
        recipe_kind: str,
        source_url: str,
        source_ref: str = "",
        steps: list[str] | None = None,
        artifact_glob: str = "",
        upload_url: str = "",
        upload_token: str = "",
        timeout_seconds: int = 0,
        artifact_name: str = "",
        artifact_version: str = "",
        source_kind: str = "",
        source_subdir: str = "",
        source_no_proxy: bool = False,
    ) -> dict[str, Any]:
        """Dispatch a build job to a node that mounts the build runner.

        Returns after the node acks receipt (not completion); progress streams
        back as NodeBuildEvent/result frames the data side polls via
        get_node_build_status.
        """
        return await self._rpc(
            "StartNodeBuild",
            {
                "nodeId": node_id,
                "buildId": build_id,
                "recipeKind": recipe_kind,
                "sourceUrl": source_url,
                "sourceRef": source_ref,
                "steps": list(steps or []),
                "artifactGlob": artifact_glob,
                "uploadUrl": upload_url,
                "uploadToken": upload_token,
                "timeoutSeconds": int(timeout_seconds or 0),
                "artifactName": artifact_name,
                "artifactVersion": artifact_version,
                "sourceKind": source_kind,
                "sourceSubdir": source_subdir,
                "sourceNoProxy": bool(source_no_proxy),
            },
        )

    async def get_node_build_status(self, node_id: str, build_id: str) -> dict[str, Any]:
        """Query build status from registry snapshot."""
        return await self._rpc("GetNodeBuildStatus", {"nodeId": node_id, "buildId": build_id})

    async def cancel_node_build(self, node_id: str, build_id: str) -> dict[str, Any]:
        """Cancel a running build."""
        return await self._rpc("CancelNodeBuild", {"nodeId": node_id, "buildId": build_id})

    async def self_upgrade_node(self, node_id: str, *, target: dict | None = None) -> dict[str, Any]:
        # 节点下载 ~30MB 归档 + 解压 + 探测可能数分钟；控制面 ack 窗口 60s
        # （SELF_UPGRADE_ACK_TIMEOUT），数据面调用必须覆盖这个窗口，否则 30s
        # 全局超时会先掐断 → 503「不可用」假象。与 install_host_tool 同口径。
        return await self._rpc(
            "SelfUpgradeNode", {"nodeId": node_id, "target": target},
            timeout=NODE_LONG_RPC_TIMEOUT,
        )

    async def runtime_upgrade_node(self, node_id: str, *, target: dict | None = None) -> dict[str, Any]:
        # 同 self_upgrade_node：覆盖控制面 60s ack 窗口。
        return await self._rpc(
            "RuntimeUpgradeNode", {"nodeId": node_id, "target": target},
            timeout=NODE_LONG_RPC_TIMEOUT,
        )

    async def get_node_upgrade_status(self, node_id: str) -> dict[str, Any]:
        """升级进度快照（runtime + 节点程序两步）。纯内存读，默认超时即可；
        节点重启窗口必须仍可查询，所以控制面侧不做在线检查。"""
        return await self._rpc("GetNodeUpgradeStatus", {"nodeId": node_id})

    async def upgrade_node(
        self,
        node_id: str,
        *,
        runtime_target: dict | None = None,
        node_target: dict | None = None,
    ) -> dict[str, Any]:
        # 统一升级=RuntimeUpgrade 再 SelfUpgrade 两步串行，每步 ack 窗口 60s，
        # 最坏 120s；用长超时覆盖，避免全局 30s 先掐断报假 503（裸冒号空异常）。
        return await self._rpc(
            "UpgradeNode",
            {
                "nodeId": node_id,
                "runtimeTarget": runtime_target,
                "nodeTarget": node_target,
            },
            timeout=NODE_LONG_RPC_TIMEOUT,
        )

    # ── dispatch plane ──────────────────────────────────────────────────────
    # Protobuf JSON requires real arrays for repeated fields. Normalize at the
    # sending boundary as well as the control-server parser so mixed-version
    # deployments never emit `skills: null` or JSON-encoded strings like
    # `skills: "[]"` (JSONB/legacy rows can surface in that form).
    _SESSION_REPEATED_FIELDS = ("mcps", "skills", "plugins", "env", "volumes", "repos")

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
        client_message_id: str = "",
        delivery_attempt: int = 1,
    ) -> dict[str, Any]:
        """Send one turn (or eof/cancel) into an interactive session's stdin.

        model/mode/llm carry the session's current config snapshot so the node
        re-prepares the provider for THIS turn. Left empty, the node fills them
        from its own session mirror — so existing callers that pass only text
        keep working and still pick up the latest config.

        ``client_message_id`` + ``delivery_attempt`` form the end-to-end
        idempotency key: the node/runtime ACK receipt with it (input_status)
        and drop same-key replays. Retries of a failed turn bump the attempt;
        transport replays reuse it. Older control planes ignore the extra
        fields.
        """
        msg: dict[str, Any] = {"sessionId": session_id, "kind": kind, "text": text}
        if model:
            msg["model"] = model
        if mode:
            msg["mode"] = mode
        if llm is not None:
            msg["llm"] = llm
        if client_message_id:
            msg["clientMessageId"] = client_message_id
            msg["deliveryAttempt"] = max(int(delivery_attempt or 1), 1)
        return await self._rpc("SendSessionInput", msg)

    async def follow_session_events(self, session_id: str):
        """Stream a session's live events as decoded JSON dicts.

        In-process (default): consumes the control plane's session sink directly
        (``node_server.stream_follow_json._stream_node_session``) — no network.
        Split-process fallback: the ``FollowNodeSessionJSON`` NDJSON stream over
        HTTP. Each dict has a ``kind`` of ``output`` / ``structured`` / ``result``.
        The generator ends after a ``result`` event or when the stream closes.
        """
        service = self._in_process_service()
        if service is not None:
            from node_server.service import RPCError as _SvcRPCError
            from node_server.stream_follow_json import _stream_node_session

            try:
                async for decoded in _stream_node_session(service, session_id):
                    yield decoded
            except _SvcRPCError as exc:
                raise RPCError(str(exc.code), str(exc.message)) from exc
            return

        import aiohttp

        url = f"{self._base_url}/agentcompose.v2.NodeService/FollowNodeSessionJSON"
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "Authorization": f"Bearer {self._token}",
        }
        timeout = aiohttp.ClientTimeout(total=None)
        # Wrap transport failures (node-server down / refused / dropped mid-stream)
        # as NodeServerUnavailable, the same way ``_rpc`` does, so callers can
        # catch one type instead of also handling raw aiohttp exceptions. Without
        # this a connection-refused surfaced as ClientConnectorError through the
        # SSE bridge and the task page showed a bare 500 with no reason.
        try:
            async with aiohttp.ClientSession(timeout=timeout) as client:
                async with client.post(url, json={"sessionId": session_id}, headers=headers) as response:
                    if response.status >= 400:
                        detail = await response.text()
                        raise NodeServerUnavailable(
                            f"follow session {session_id} HTTP {response.status}: {detail}"
                        )
                    async for raw_line in response.content:
                        line = raw_line.strip()
                        if not line:
                            continue
                        try:
                            decoded = json.loads(line)
                        except (ValueError, TypeError):  # noqa: BLE001 - skip a torn line
                            continue
                        if not isinstance(decoded, dict) or "kind" not in decoded:
                            # An error trailer (or anything unexpected) ends the stream.
                            return
                        yield decoded
                        if decoded.get("kind") == "result":
                            return
        except NodeServerUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001 - transport failure → NodeServerUnavailable
            raise NodeServerUnavailable(
                f"follow session {session_id} 不可用: {exc}"
            ) from exc

    async def host_exec(
        self,
        node_id: str,
        command: str,
        *,
        cwd: str = "",
        timeout_ms: int = 0,
        max_output_bytes: int = 0,
    ) -> dict[str, Any]:
        # 载体 on_demand 唤醒（可选钩子）：节点离线且绑了 on_demand 载体时，
        # 先让载体唤醒再下发（AI 沙箱可能要重跑安装）。普通节点/失败一律不阻断——
        # 命令该失败就按控制面的 UNAVAILABLE 语义失败，不让载体异常冒泡成 host_exec 错。
        try:
            from ..carrier_service import ensure_node_awake_maybe

            await ensure_node_awake_maybe(node_id)
        except Exception:  # noqa: BLE001 - 载体层不可用（单测/早期启动）完全跳过
            pass

        # 节点按请求自带的 timeout_ms 执行（默认 2 分钟、硬顶 10 分钟），
        # 数据面超时必须覆盖该预算 + 往返余量，否则长命令会被 30s 全局默认
        # 掐断（节点还在跑），报假 503。与 install_host_tool 同口径。
        budget_ms = max(int(timeout_ms or 0), 0) or NODE_HOST_EXEC_DEFAULT_TIMEOUT_MS
        budget_ms = min(budget_ms, NODE_HOST_EXEC_MAX_TIMEOUT_MS)
        return await self._rpc(
            "HostExec",
            {
                "nodeId": node_id, "command": command, "cwd": cwd,
                "timeoutMs": max(int(timeout_ms or 0), 0),
                "maxOutputBytes": max(int(max_output_bytes or 0), 0),
            },
            timeout=budget_ms / 1000.0 + NODE_HOST_EXEC_SLACK,
        )

    async def start_tool_run(
        self,
        node_id: str,
        run_id: str,
        binary_path: str,
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        cwd: str = "",
        revision: int = 0,
    ) -> dict[str, Any]:
        """Start a long-running external CLI (tunnel manager) on a node.

        Returns once the start frame is dispatched; the node streams output +
        exit as NodeToolRunEvent frames. (Event-stream consumption / cloudflared
        stdout capture is a follow-up; frpc is deterministic and needs none.)
        """
        return await self._rpc("StartToolRun", {
            "nodeId": node_id, "runId": run_id, "binaryPath": binary_path,
            "args": list(args or []), "env": dict(env or {}), "cwd": cwd or "",
            "revision": max(int(revision or 0), 0),
        })

    async def list_active_tool_runs(self, node_id: str) -> list[dict[str, Any]]:
        data = await self._rpc("ListActiveToolRuns", {"nodeId": node_id})
        return list(data.get("toolRuns") or [])

    async def stop_tool_run(self, node_id: str, run_id: str, *, grace_ms: int = 0) -> dict[str, Any]:
        return await self._rpc("StopToolRun", {
            "nodeId": node_id, "runId": run_id,
            "graceMs": max(int(grace_ms or 0), 0),
        })

    async def follow_tool_run_events(self, node_id: str, run_id: str):
        """Stream a tool run's live events as decoded dicts.

        In-process (default): consumes the control plane's tool-run sink directly
        (``node_server.stream_follow_json._stream_tool_run``) — no network.
        Split-process fallback: the ``FollowToolRunJSON`` NDJSON stream over HTTP.
        Each dict is ``{kind: "stdout"|"stderr"|"exited", data: bytes, exit_code:
        int, error: str, revision: int, pid: int}``; ``data`` is base64 on the
        wire and decoded back to bytes. The generator ends after an ``exited``
        event or when the stream closes. Used by the tunnel manager to capture
        cloudflared's trycloudflare domain from the client's stdout.
        """
        service = self._in_process_service()
        if service is not None:
            import base64

            from node_server.service import RPCError as _SvcRPCError
            from node_server.stream_follow_json import _stream_tool_run

            try:
                async for decoded in _stream_tool_run(service, node_id, run_id):
                    decoded = dict(decoded)
                    decoded["data"] = base64.b64decode(decoded.get("data") or "")
                    yield decoded
            except _SvcRPCError as exc:
                raise RPCError(str(exc.code), str(exc.message)) from exc
            return

        import base64

        import aiohttp

        url = f"{self._base_url}/agentcompose.v2.NodeService/FollowToolRunJSON"
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "Authorization": f"Bearer {self._token}",
        }
        timeout = aiohttp.ClientTimeout(total=None)
        async with aiohttp.ClientSession(timeout=timeout) as client:
            async with client.post(url, json={"nodeId": node_id, "runId": run_id}, headers=headers) as response:
                if response.status >= 400:
                    detail = await response.text()
                    raise NodeServerUnavailable(
                        f"follow tool run {run_id} HTTP {response.status}: {detail}"
                    )
                async for raw_line in response.content:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        decoded = json.loads(line)
                    except (ValueError, TypeError):  # noqa: BLE001 - skip a torn line
                        continue
                    if not isinstance(decoded, dict) or "kind" not in decoded:
                        # An error trailer (or anything unexpected) ends the stream.
                        return
                    decoded = dict(decoded)
                    decoded["data"] = base64.b64decode(decoded.get("data") or "")
                    yield decoded
                    if decoded.get("kind") == "exited":
                        return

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
