"""Durable node ledger for the standalone NodeService control process.

This is the Python port of the Go daemon's SQLite ledger
(``pkg/storage/configstore/node_store.go`` + ``pkg/model/node_model.go``). It
owns two additive ``mc_ac_*`` tables:

* ``mc_ac_nodes`` — the node registration ledger (id, approval status, role,
  startup method, owner, the AES-GCM-sealed TOTP secret, platform, capability
  labels, liveness hint).
* ``mc_ac_node_sessions`` — session→node placement bindings plus a lightweight
  config snapshot (provider/model/mode/status + applied/effective revisions).

The node itself is stateless; this ledger is the authority on which nodes
exist, their approval status, and where each session was placed. Live
connection state (the bidi stream, heartbeats, sinks) lives in
:mod:`.registry`, never here.

Both models are registered only by :mod:`node_server.database`, which uses an
independent Tortoise connection while pointing at the same PostgreSQL database
as the data service. Columns are additive; the sealed-secret column is never
serialized outward.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlparse

from tortoise import fields
from tortoise.models import Model
from tortoise.transactions import in_transaction

# ── Domain constants (mirror pkg/model/node_model.go) ──────────────────────────

NODE_STATUS_PENDING = "pending"
NODE_STATUS_APPROVED = "approved"
NODE_STATUS_REVOKED = "revoked"

NODE_ROLE_EXECUTION = "execution"
NODE_ROLE_MANAGEMENT = "management"
NODE_ROLE_PASSIVE_MANAGEMENT = "passive_management"

NODE_STARTUP_STANDALONE = "standalone"
NODE_STARTUP_SYSTEMD = "systemd"
NODE_STARTUP_DOCKER = "docker"
NODE_STARTUP_DOCKER_COMPOSE = "docker-compose"

# Global public-IP lookup configuration. The node control ledger owns a single
# revisioned row so every execution/management client receives the same ordered
# IPv4/IPv6 URL lists.
PUBLIC_IP_LOOKUP_KEY = "default"
PUBLIC_IP_LOOKUP_MAX_URLS = 64
PUBLIC_IP_LOOKUP_MAX_URL_LEN = 512
PUBLIC_IP_LOOKUP_MIN_URLS = 3

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _normalize_lookup_urls(raw) -> list[str]:
    """Normalize a free-form IPv4/IPv6 URL list into ordered, deduped HTTP(S) URLs.

    Accepts a list/tuple or a JSON string. Trims entries, drops blanks, removes
    duplicates while preserving first-seen order, and requires each value to be
    an absolute HTTP or HTTPS URL. Raises ValueError on any invalid entry.
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except (ValueError, TypeError):
            raise ValueError("public ip url list must be a JSON array")
    if not isinstance(raw, (list, tuple)):
        raise ValueError("public ip url list must be a JSON array")

    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise ValueError("public ip url must be a string")
        url = item.strip()
        if not url:
            continue
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"public ip url must be an absolute HTTP or HTTPS URL: {url!r}")
        if len(url) > PUBLIC_IP_LOOKUP_MAX_URL_LEN:
            raise ValueError(f"public ip url too long: {url[:64]!r}")
        if url in seen:
            continue
        seen.add(url)
        out.append(url)
    if len(out) > PUBLIC_IP_LOOKUP_MAX_URLS:
        raise ValueError(
            f"public ip url list too long: max {PUBLIC_IP_LOOKUP_MAX_URLS} entries"
        )
    if 0 < len(out) < PUBLIC_IP_LOOKUP_MIN_URLS:
        raise ValueError(
            f"public ip url list must be empty or at least {PUBLIC_IP_LOOKUP_MIN_URLS} unique URLs"
        )
    return out


def _now() -> datetime:
    # Naive UTC to match the compat layer's use_tz=False convention.
    return datetime.utcnow()


def normalize_node_status(status: str) -> str:
    s = (status or "").strip().lower()
    if s == NODE_STATUS_APPROVED:
        return NODE_STATUS_APPROVED
    if s == NODE_STATUS_REVOKED:
        return NODE_STATUS_REVOKED
    return NODE_STATUS_PENDING


def normalize_node_role(role: str) -> str:
    s = (role or "").strip().lower()
    if s == NODE_ROLE_MANAGEMENT:
        return NODE_ROLE_MANAGEMENT
    if s == NODE_ROLE_PASSIVE_MANAGEMENT:
        return NODE_ROLE_PASSIVE_MANAGEMENT
    return NODE_ROLE_EXECUTION


def normalize_startup_method(method: str) -> str:
    s = (method or "").strip().lower()
    if s in (
        NODE_STARTUP_STANDALONE,
        NODE_STARTUP_SYSTEMD,
        NODE_STARTUP_DOCKER,
        NODE_STARTUP_DOCKER_COMPOSE,
    ):
        return s
    return ""


def normalize_node_capacity(value) -> dict[str, int | float]:
    """Normalize operator capacity limits; absent/zero fields mean unlimited."""
    if isinstance(value, str):
        try:
            value = json.loads(value or "{}")
        except (ValueError, TypeError):
            value = {}
    if not isinstance(value, dict):
        return {}
    out: dict[str, int | float] = {}
    try:
        max_sessions = int(value.get("max_sessions") or 0)
        if max_sessions > 0:
            out["max_sessions"] = max_sessions
    except (TypeError, ValueError):
        pass
    try:
        cpu_total = float(value.get("cpu_total") or 0)
        if cpu_total > 0:
            out["cpu_total"] = cpu_total
    except (TypeError, ValueError):
        pass
    try:
        memory_total = int(value.get("memory_total") or 0)
        if memory_total > 0:
            out["memory_total"] = memory_total
    except (TypeError, ValueError):
        pass
    return out


# ── Tortoise models ────────────────────────────────────────────────────────────


class ACNode(Model):
    """Node registration ledger row (Go ``node`` table → ``mc_ac_nodes``).

    ``credential_secret_enc`` holds the base64 ``nonce||ciphertext||tag`` sealing
    the node's base32 TOTP secret under the server master key. It is never
    serialized into any API response (the record→NodeInfo projection drops it).
    """

    id = fields.CharField(max_length=128, pk=True)
    name = fields.CharField(max_length=255, default="")
    status = fields.CharField(max_length=16, default=NODE_STATUS_PENDING)
    role = fields.CharField(max_length=32, default=NODE_ROLE_EXECUTION)
    startup_method = fields.CharField(max_length=32, default="")
    manager_node_id = fields.CharField(max_length=128, default="")
    credential_secret_enc = fields.TextField(default="")
    platform = fields.CharField(max_length=64, default="")
    capabilities_json = fields.TextField(default="{}")
    # Operator-configured capacity; kept separate from node-reported capabilities.
    # {"max_sessions": int, "cpu_total": float, "memory_total": int(bytes)}
    capacity_json = fields.TextField(default="{}")
    last_seen_at = fields.DatetimeField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_ac_nodes"
        indexes = (("status",), ("manager_node_id",))


class ACPublicIPLookupConfig(Model):
    """Singleton global public-IP lookup URL snapshot."""

    key = fields.CharField(max_length=32, pk=True, default=PUBLIC_IP_LOOKUP_KEY)
    revision = fields.BigIntField(default=0)
    ipv4_urls_json = fields.TextField(default="[]")
    ipv6_urls_json = fields.TextField(default="[]")
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_ac_public_ip_lookup_config"


class ACNodeSession(Model):
    """Session→node placement binding (Go ``node_session`` → ``mc_ac_node_sessions``)."""

    session_id = fields.CharField(max_length=128, pk=True)
    node_id = fields.CharField(max_length=128)
    project_id = fields.CharField(max_length=128, default="")
    task_id = fields.CharField(max_length=128, default="")
    editor_id = fields.CharField(max_length=128, default="")
    editor_session_id = fields.CharField(max_length=128, default="")
    provider = fields.CharField(max_length=64, default="")
    model = fields.CharField(max_length=128, default="")
    mode = fields.CharField(max_length=64, default="")
    status = fields.CharField(max_length=32, default="")
    applied_revision = fields.BigIntField(default=0)
    effective_revision = fields.BigIntField(default=0)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_ac_node_sessions"
        indexes = (("node_id",), ("project_id",), ("task_id",))


# ── Plain-data views (decoupled from the ORM row, mirror the Go structs) ────────


@dataclass
class NodeRecord:
    id: str = ""
    name: str = ""
    status: str = NODE_STATUS_PENDING
    role: str = NODE_ROLE_EXECUTION
    startup_method: str = ""
    manager_node_id: str = ""
    credential_secret_enc: str = ""
    platform: str = ""
    capabilities: dict[str, str] = field(default_factory=dict)
    capacity: dict[str, int | float] = field(default_factory=dict)
    last_seen_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @classmethod
    def from_row(cls, row: ACNode) -> "NodeRecord":
        try:
            caps = json.loads(row.capabilities_json or "{}")
            if not isinstance(caps, dict):
                caps = {}
        except (ValueError, TypeError):
            caps = {}
        return cls(
            id=row.id,
            name=row.name,
            status=row.status,
            role=row.role,
            startup_method=row.startup_method,
            manager_node_id=row.manager_node_id,
            credential_secret_enc=row.credential_secret_enc,
            platform=row.platform,
            capabilities={str(k): str(v) for k, v in caps.items()},
            capacity=normalize_node_capacity(getattr(row, "capacity_json", "") or "{}"),
            last_seen_at=row.last_seen_at,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


@dataclass
class PublicIPLookupConfig:
    revision: int = 0
    ipv4_urls: list[str] = field(default_factory=list)
    ipv6_urls: list[str] = field(default_factory=list)
    updated_at: datetime | None = None

    @classmethod
    def from_row(cls, row: ACPublicIPLookupConfig | None) -> "PublicIPLookupConfig":
        if row is None:
            return cls()

        def _load(value: str) -> list[str]:
            try:
                parsed = json.loads(value or "[]")
            except (ValueError, TypeError):
                return []
            if not isinstance(parsed, list):
                return []
            return [str(item) for item in parsed if isinstance(item, str)]

        return cls(
            revision=int(row.revision or 0),
            ipv4_urls=_load(row.ipv4_urls_json),
            ipv6_urls=_load(row.ipv6_urls_json),
            updated_at=row.updated_at,
        )


@dataclass
class NodeSessionBinding:
    session_id: str = ""
    node_id: str = ""
    project_id: str = ""
    task_id: str = ""
    editor_id: str = ""
    editor_session_id: str = ""
    provider: str = ""
    model: str = ""
    mode: str = ""
    status: str = ""
    applied_revision: int = 0
    effective_revision: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @classmethod
    def from_row(cls, row: ACNodeSession) -> "NodeSessionBinding":
        return cls(
            session_id=row.session_id,
            node_id=row.node_id,
            project_id=row.project_id,
            task_id=row.task_id,
            editor_id=row.editor_id,
            editor_session_id=row.editor_session_id,
            provider=row.provider,
            model=row.model,
            mode=row.mode,
            status=row.status,
            applied_revision=int(row.applied_revision or 0),
            effective_revision=int(row.effective_revision or 0),
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


# ── Store API (mirrors the Go nodeStore method surface) ─────────────────────────


class NodeStore:
    """Async facade over the two ledger tables.

    Stateless: every method reads/writes the DB directly, so a singleton is
    fine. Method names mirror the Go ``nodeStore`` so the service layer reads
    like the original.
    """

    async def get_public_ip_lookup_config(self) -> PublicIPLookupConfig:
        row = await ACPublicIPLookupConfig.get_or_none(key=PUBLIC_IP_LOOKUP_KEY)
        return PublicIPLookupConfig.from_row(row)

    async def update_public_ip_lookup_config(
        self, ipv4_urls, ipv6_urls
    ) -> PublicIPLookupConfig:
        ipv4 = _normalize_lookup_urls(ipv4_urls)
        ipv6 = _normalize_lookup_urls(ipv6_urls)
        async with in_transaction() as conn:
            row = (
                await ACPublicIPLookupConfig.filter(key=PUBLIC_IP_LOOKUP_KEY)
                .using_db(conn)
                .select_for_update()
                .first()
            )
            if row is None:
                row = await ACPublicIPLookupConfig.create(
                    key=PUBLIC_IP_LOOKUP_KEY,
                    revision=1,
                    ipv4_urls_json=json.dumps(ipv4),
                    ipv6_urls_json=json.dumps(ipv6),
                    using_db=conn,
                )
            else:
                row.revision = int(row.revision or 0) + 1
                row.ipv4_urls_json = json.dumps(ipv4)
                row.ipv6_urls_json = json.dumps(ipv6)
                await row.save(
                    update_fields=["revision", "ipv4_urls_json", "ipv6_urls_json", "updated_at"],
                    using_db=conn,
                )
        return await self.get_public_ip_lookup_config()

    async def patch_node_public_ip_report(
        self,
        node_id: str,
        *,
        ipv4: str | None = None,
        ipv6: str | None = None,
        clear_ipv4: bool = False,
        clear_ipv6: bool = False,
        config_revision: int = 0,
        ipv4_resolved_at: str = "",
        ipv6_resolved_at: str = "",
    ) -> None:
        row = await ACNode.get_or_none(id=(node_id or "").strip())
        if row is None:
            raise NodeNotFound((node_id or "").strip())
        try:
            caps = json.loads(row.capabilities_json or "{}")
            if not isinstance(caps, dict):
                caps = {}
        except (ValueError, TypeError):
            caps = {}
        if clear_ipv4:
            caps.pop("public_ip", None)
            caps.pop("public_ip_resolved_at", None)
        elif ipv4:
            caps["public_ip"] = ipv4
            if ipv4_resolved_at:
                caps["public_ip_resolved_at"] = ipv4_resolved_at
        if clear_ipv6:
            caps.pop("public_ipv6", None)
            caps.pop("public_ipv6_resolved_at", None)
        elif ipv6:
            caps["public_ipv6"] = ipv6
            if ipv6_resolved_at:
                caps["public_ipv6_resolved_at"] = ipv6_resolved_at
        if config_revision:
            caps["public_ip_config_revision"] = str(config_revision)
        now = _now()
        await ACNode.filter(id=row.id).update(
            capabilities_json=json.dumps({str(k): str(v) for k, v in caps.items()}, sort_keys=True),
            last_seen_at=now,
            updated_at=now,
        )

    # -- node registrations --------------------------------------------------

    async def upsert_node(self, item: NodeRecord) -> NodeRecord:
        """Insert or refresh a node registration, idempotent on the node id.

        A reconnecting node refreshes name/platform/capabilities without losing
        its approval status, created_at, or sealed secret. The secret is
        preserved unless a non-empty value is supplied (minted once at onboard,
        never rotates — mirrors the Go ``ON CONFLICT`` CASE).
        """
        node_id = (item.id or "").strip()
        if not node_id:
            raise ValueError("node id is required")
        name = (item.name or "").strip() or node_id
        status = normalize_node_status(item.status)
        role = normalize_node_role(item.role)
        startup_method = normalize_startup_method(item.startup_method)
        manager = (item.manager_node_id or "").strip()
        platform = (item.platform or "").strip()
        caps_json = json.dumps(
            {str(k): str(v) for k, v in (item.capabilities or {}).items()},
            sort_keys=True,
        )

        existing = await ACNode.get_or_none(id=node_id)
        if existing is None:
            await ACNode.create(
                id=node_id,
                name=name,
                status=status,
                role=role,
                startup_method=startup_method,
                manager_node_id=manager,
                credential_secret_enc=item.credential_secret_enc or "",
                platform=platform,
                capabilities_json=caps_json,
                last_seen_at=item.last_seen_at,
            )
        else:
            # Only mutate the fields the Go upsert's DO UPDATE touches:
            # name/endpoint(unused)/platform/capabilities always; secret and
            # last_seen only when a non-empty/newer value is supplied. Status,
            # role, manager, created_at are pinned to the stored values.
            existing.name = name
            existing.platform = platform
            existing.capabilities_json = caps_json
            if item.credential_secret_enc:
                existing.credential_secret_enc = item.credential_secret_enc
            if item.last_seen_at is not None:
                existing.last_seen_at = item.last_seen_at
            await existing.save(
                update_fields=[
                    "name",
                    "platform",
                    "capabilities_json",
                    "credential_secret_enc",
                    "last_seen_at",
                    "updated_at",
                ]
            )
        return await self.get_node(node_id)

    async def set_node_status(self, node_id: str, status: str) -> None:
        node_id = (node_id or "").strip()
        if not node_id:
            raise ValueError("node id is required")
        rows = await ACNode.filter(id=node_id).update(
            status=normalize_node_status(status), updated_at=_now()
        )
        if rows == 0:
            raise NodeNotFound(node_id)

    async def touch_node_last_seen(self, node_id: str, at: datetime | None = None) -> None:
        node_id = (node_id or "").strip()
        if not node_id:
            raise ValueError("node id is required")
        when = at or _now()
        await ACNode.filter(id=node_id).update(last_seen_at=when, updated_at=_now())

    async def get_node(self, node_id: str) -> NodeRecord:
        rec = await self.get_node_if_exists(node_id)
        if rec is None:
            raise NodeNotFound((node_id or "").strip())
        return rec

    async def get_node_if_exists(self, node_id: str) -> NodeRecord | None:
        key = (node_id or "").strip()
        if not key:
            raise ValueError("node id is required")
        row = await ACNode.get_or_none(id=key)
        return NodeRecord.from_row(row) if row is not None else None

    async def list_nodes(self, status: str = "", query: str = "") -> list[NodeRecord]:
        rows = await ACNode.all().order_by("name", "id")
        q = (query or "").strip().lower()
        filter_status = bool((status or "").strip())
        want_status = normalize_node_status(status)
        out: list[NodeRecord] = []
        for row in rows:
            rec = NodeRecord.from_row(row)
            if q and q not in rec.name.lower() and q not in rec.id.lower():
                continue
            if filter_status and rec.status != want_status:
                continue
            out.append(rec)
        return out

    async def set_node_capacity(self, node_id: str, capacity: dict | None) -> NodeRecord:
        """Persist operator-configured capacity limits (empty dict = unlimited)."""
        node_id = (node_id or "").strip()
        if not node_id:
            raise ValueError("node id is required")
        normalized = normalize_node_capacity(capacity or {})
        rows = await ACNode.filter(id=node_id).update(
            capacity_json=json.dumps(normalized, sort_keys=True), updated_at=_now()
        )
        if rows == 0:
            raise NodeNotFound(node_id)
        return await self.get_node(node_id)

    async def get_node_capacities(self, node_ids: list[str] | None = None) -> dict[str, dict]:
        """Operator-configured capacity per node id (missing/empty = unlimited)."""
        query = ACNode.all()
        if node_ids is not None:
            ids = [str(item) for item in node_ids if item]
            if not ids:
                return {}
            query = query.filter(id__in=ids)
        out: dict[str, dict] = {}
        for row in await query:
            capacity = normalize_node_capacity(getattr(row, "capacity_json", "") or "{}")
            if capacity:
                out[row.id] = capacity
        return out

    async def count_node_sessions(self, node_ids: list[str] | None = None) -> dict[str, int]:
        """Active session placements per node (capacity admission + occupancy UI)."""
        query = ACNodeSession.all()
        if node_ids is not None:
            ids = [str(item) for item in node_ids if item]
            if not ids:
                return {}
            query = query.filter(node_id__in=ids)
        counts: dict[str, int] = {}
        for row in await query:
            if (row.status or "") == "closed":
                continue
            counts[row.node_id] = counts.get(row.node_id, 0) + 1
        return counts

    async def set_node_credential_secret(self, node_id: str, sealed: str) -> None:
        node_id = (node_id or "").strip()
        if not node_id:
            raise ValueError("node id is required")
        rows = await ACNode.filter(id=node_id).update(
            credential_secret_enc=sealed, updated_at=_now()
        )
        if rows == 0:
            raise NodeNotFound(node_id)

    async def set_node_manager(self, node_id: str, manager_node_id: str) -> None:
        """把执行节点挪到另一个管理节点下（改归属）。管理节点本身不可移动。"""
        node_id = (node_id or "").strip()
        manager_node_id = (manager_node_id or "").strip()
        if not node_id:
            raise ValueError("node id is required")
        if not manager_node_id:
            raise ValueError("manager_node_id is required")
        if node_id == manager_node_id:
            raise ValueError("cannot move a node under itself")
        node = await self.get_node_if_exists(node_id)
        if node is None:
            raise NodeNotFound(node_id)
        if node.role != NODE_ROLE_EXECUTION:
            raise ValueError("only execution nodes can be moved")
        target = await self.get_node_if_exists(manager_node_id)
        if target is None:
            raise NodeNotFound(manager_node_id)
        if target.role != NODE_ROLE_MANAGEMENT:
            raise ValueError("target must be a management node")
        rows = await ACNode.filter(id=node_id).update(
            manager_node_id=manager_node_id, updated_at=_now()
        )
        if rows == 0:
            raise NodeNotFound(node_id)

    async def delete_node(self, node_id: str) -> None:
        node_id = (node_id or "").strip()
        if not node_id:
            raise ValueError("node id is required")
        # Emulate the Go FK ON DELETE CASCADE: drop the node's session bindings.
        await ACNodeSession.filter(node_id=node_id).delete()
        rows = await ACNode.filter(id=node_id).delete()
        if rows == 0:
            raise NodeNotFound(node_id)

    # -- session bindings ----------------------------------------------------

    async def bind_session_to_node(self, binding: NodeSessionBinding) -> None:
        session_id = (binding.session_id or "").strip()
        node_id = (binding.node_id or "").strip()
        if not session_id or not node_id:
            raise ValueError("session id and node id are required")
        provider = (binding.provider or "").strip()
        model = (binding.model or "").strip()
        mode = (binding.mode or "").strip()
        status = (binding.status or "").strip()

        existing = await ACNodeSession.get_or_none(session_id=session_id)
        if existing is None:
            await ACNodeSession.create(
                session_id=session_id,
                node_id=node_id,
                project_id=(binding.project_id or "").strip(),
                task_id=(binding.task_id or "").strip(),
                editor_id=(binding.editor_id or "").strip(),
                editor_session_id=(binding.editor_session_id or "").strip(),
                provider=provider,
                model=model,
                mode=mode,
                status=status,
                applied_revision=binding.applied_revision,
                effective_revision=binding.effective_revision,
            )
            return
        # Rebind: node_id/project_id always; snapshot fields preserved when the
        # rebind omits them (empty), matching the Go ON CONFLICT CASE.
        existing.node_id = node_id
        existing.project_id = (binding.project_id or "").strip()
        existing.task_id = (binding.task_id or "").strip()
        existing.editor_id = (binding.editor_id or "").strip()
        existing.editor_session_id = (binding.editor_session_id or "").strip()
        if provider:
            existing.provider = provider
        if model:
            existing.model = model
        if mode:
            existing.mode = mode
        if status:
            existing.status = status
        await existing.save(
            update_fields=[
                "node_id",
                "project_id",
                "task_id",
                "editor_id",
                "editor_session_id",
                "provider",
                "model",
                "mode",
                "status",
                "updated_at",
            ]
        )

    async def update_session_config_snapshot(self, binding: NodeSessionBinding) -> None:
        session_id = (binding.session_id or "").strip()
        if not session_id:
            raise ValueError("session id is required")
        existing = await ACNodeSession.get_or_none(session_id=session_id)
        if existing is None:
            raise SessionNotBound(session_id)
        if binding.provider.strip():
            existing.provider = binding.provider.strip()
        if binding.model.strip():
            existing.model = binding.model.strip()
        if binding.mode.strip():
            existing.mode = binding.mode.strip()
        if binding.status.strip():
            existing.status = binding.status.strip()
        existing.applied_revision = binding.applied_revision
        existing.effective_revision = binding.effective_revision
        await existing.save(
            update_fields=[
                "provider",
                "model",
                "mode",
                "status",
                "applied_revision",
                "effective_revision",
                "updated_at",
            ]
        )

    async def get_session_node(self, session_id: str) -> NodeSessionBinding | None:
        session_id = (session_id or "").strip()
        if not session_id:
            raise ValueError("session id is required")
        row = await ACNodeSession.get_or_none(session_id=session_id)
        return NodeSessionBinding.from_row(row) if row is not None else None

    async def list_node_sessions(self, node_id: str) -> list[NodeSessionBinding]:
        node_id = (node_id or "").strip()
        if not node_id:
            raise ValueError("node id is required")
        rows = await ACNodeSession.filter(node_id=node_id).order_by("created_at")
        return [NodeSessionBinding.from_row(r) for r in rows]

    async def unbind_session(self, session_id: str) -> None:
        session_id = (session_id or "").strip()
        if not session_id:
            raise ValueError("session id is required")
        await ACNodeSession.filter(session_id=session_id).delete()


class NodeNotFound(Exception):
    def __init__(self, node_id: str) -> None:
        super().__init__(f"node {node_id} not found")
        self.node_id = node_id


class SessionNotBound(Exception):
    def __init__(self, session_id: str) -> None:
        super().__init__(f"session {session_id} is not bound")
        self.session_id = session_id


# Module singleton (stateless).
node_store = NodeStore()
