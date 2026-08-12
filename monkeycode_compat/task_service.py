"""Task domain service (coding-agent 'conversation' unit).

Storage + orchestration weaving for the task surface. The standalone node
control process owns live NodeService state; this data service persists task
rows and dispatches sessions through :mod:`.node_client`. If the control
address/token is missing or the process is unavailable, dispatch raises
``NodeServerUnavailable`` and the task degrades to storage-only cleanly.

Multi-user isolation: every query is scoped by ``user_id``. Privileged callers
(admin/enterprise) may read across users via ``is_privileged``.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from loguru import logger
from tortoise.exceptions import IntegrityError

from .models_task import ProjectTask, Task, TaskEvent, TaskNodeBinding, TaskUsageStat, TaskVirtualMachine
from .node_client import NodeServerUnavailable, get_local_node_client
from .nodes_service import NodesServiceError, nodes_service

# cli_name → agent-compose session provider. The dispatch session REQUIRES a
# provider (the node rejects an empty one); map the C-side CLI choice onto the
# provider names the node understands, defaulting to claude.
_CLI_TO_PROVIDER = {
    "claude": "claude",
    "codex": "codex",
    "gemini": "gemini",
    "opencode": "opencode",
}
_DEFAULT_PROVIDER = "claude"

_PRIVILEGED_ROLES = {"admin", "enterprise"}


@dataclass
class TaskListResult:
    total: int
    page: int
    page_size: int
    rows: list[dict]


def _masked_key(value: str) -> str:
    value = str(value or "")
    return f"{value[:7]}...{value[-4:]}" if len(value) > 12 else value


# Wire-spec keys that never leave the server through task DTOs. The persisted
# columns carry the full specs for dispatch/resync; the API surface renders
# only the display shape (name/type/source) so upstream MCP credentials, mirror
# tokens, and the issue-workflow token are not echoed to clients.
_RESOURCE_SECRET_KEYS = (
    "token", "headers", "env", "apiKey", "api_key", "password", "secret",
)


def _redact_resource_config(items: Any) -> list[dict]:
    """Strip secret-bearing keys from a resolved resource config list.

    The persisted columns keep the full wire specs (tokens, env, headers) for
    dispatch/resync; the DTO only carries what the picker needs to render and
    diff: name/type/source/url-host. The ``token`` query param is stripped from
    URLs so an issue-workflow entry exposes its host, not its bearer.
    """
    out: list[dict] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        redacted: dict = {}
        for key, value in item.items():
            if key in _RESOURCE_SECRET_KEYS:
                continue
            if key == "url" and isinstance(value, str):
                parts = urlsplit(value)
                query = urlencode([
                    (pk, pv) for pk, pv in parse_qsl(parts.query)
                    if pk.lower() != "token"
                ])
                value = urlunsplit(parts._replace(query=query))
            redacted[key] = value
        out.append(redacted)
    return out


def _merge_mcp_config(base: list[dict] | None, overlay: list[dict] | None) -> list[dict]:
    """Merge task base MCP config with its per-task overlay by name.

    Overlay wins and is always preserved on hot resync, so a base update does
    not wipe per-task servers such as issue-workflow. Mirrors the editor path.
    """
    merged: dict[str, dict] = {}
    unnamed: list[dict] = []
    for item in list(base or []) + list(overlay or []):
        if not isinstance(item, dict):
            continue
        copy = dict(item)
        name = str(copy.get("name") or "").strip()
        if name:
            merged[name] = copy
        else:
            unnamed.append(copy)
    return unnamed + list(merged.values())



def _task_summary(task: Task) -> dict:
    return {
        "id": str(task.id),
        "user_id": str(task.user_id),
        "kind": task.kind,
        "sub_type": task.sub_type,
        "mode": task.mode,
        "mode_label": task.mode_label,
        "title": task.title,
        "content": task.content,
        "summary": task.summary,
        "status": task.status,
        "provider": task.provider,
        "node_id": task.node_id,
        "node_session_id": task.node_session_id,
        "workspace_key": task.workspace_key,
        "workspace_state": task.workspace_state,
        "workspace_source_task_id": task.workspace_source_task_id,
        "source_editor_id": task.source_editor_id,
        "source_editor_session_id": task.source_editor_session_id,
        "models": list(task.models_snapshot or []) if isinstance(task.models_snapshot, list) else [],
        "api_key_id": task.api_key_id,
        "parent_api_key_id": task.parent_api_key_id,
        "usage_limit": dict(task.usage_limit or {}) if isinstance(task.usage_limit, dict) else {},
        "expires_at": task.expires_at.isoformat() if task.expires_at else None,
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "last_active_at": task.last_active_at.isoformat() if task.last_active_at else None,
        "completed_at": task.completed_at.isoformat() if task.completed_at else None,
    }


async def _enrich_task_summary(task: Task, item: dict, binding: ProjectTask | None = None) -> dict:
    """Attach stable ProjectTask + masked key metadata to one Task DTO."""
    if binding is None:
        binding = await ProjectTask.filter(task_id=task.id).order_by("created_at").first()
    item.update({
        "project_id": str(binding.project_id) if binding and binding.project_id else None,
        "model_id": str(binding.model_id) if binding and binding.model_id and binding.model_id.int else None,
        "git_identity_id": str(binding.git_identity_id) if binding and binding.git_identity_id else None,
        "repo_url": binding.repo_url if binding else None,
        "branch": binding.branch if binding else None,
        "cli_name": binding.cli_name if binding else (task.provider or ""),
        "task_role": binding.task_role if binding else None,
    })
    if task.api_key_id:
        from db import PostgresClient

        key = await PostgresClient.get_api_key_by_id(int(task.api_key_id))
        if key is not None:
            item["api_key"] = {
                "key_id": int(key["id"]),
                "name": key.get("name") or "",
                "key_masked": _masked_key(key.get("key") or ""),
                "version": key.get("version"),
                "disabled": bool(key.get("disabled")),
                "expires_at": key.get("expires_at"),
                "usage_limit": dict(key.get("usage_limit") or {}),
            }
    return item


async def _task_detail(task: Task) -> dict:
    detail = await _enrich_task_summary(task, _task_summary(task))
    detail["content"] = task.content
    detail["log_store"] = task.log_store
    detail["mcp_config"] = _redact_resource_config(task.mcp_config)
    detail["skill_config"] = _redact_resource_config(task.skill_config)
    detail["plugin_config"] = _redact_resource_config(task.plugin_config)
    detail["mcp_overlay"] = _redact_resource_config(task.mcp_overlay_json)
    return detail


class TaskService:
    """Task lifecycle: create/list/info/stop/cancel/delete/update."""

    def _is_privileged(self, role: str | None) -> bool:
        return (role or "") in _PRIVILEGED_ROLES

    async def list_tasks(
        self,
        user_id: str,
        *,
        role: str | None = None,
        page: int = 1,
        page_size: int = 24,
        project_id: str | None = None,
        statuses: list[str] | None = None,
    ) -> TaskListResult:
        page = max(1, page)
        page_size = max(1, min(page_size, 200))
        query = Task.all() if self._is_privileged(role) else Task.filter(user_id=uuid.UUID(user_id))
        if statuses:
            query = query.filter(status__in=statuses)
        if project_id:
            try:
                pid = uuid.UUID(project_id)
            except (ValueError, TypeError):
                return TaskListResult(total=0, page=page, page_size=page_size, rows=[])
            # ProjectTask is the source of truth for project membership. Collapse
            # duplicate bindings before filtering so total and pagination cannot
            # count the same task more than once.
            task_ids = set(await ProjectTask.filter(project_id=pid).values_list("task_id", flat=True))
            if not task_ids:
                return TaskListResult(total=0, page=page, page_size=page_size, rows=[])
            query = query.filter(id__in=list(task_ids))
        total = await query.count()
        rows = (
            await query.order_by("-created_at")
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        # Enrich the list in one query. The manager conversations page reuses
        # this task list as its project-conversation source and needs project_id
        # to open project detail. A task may have multiple historical bindings;
        # keep the first non-null project id deterministically.
        binding_by_task: dict[uuid.UUID, ProjectTask] = {}
        if rows:
            bindings = await ProjectTask.filter(task_id__in=[row.id for row in rows]).order_by("created_at")
            for binding in bindings:
                binding_by_task.setdefault(binding.task_id, binding)
        summaries = []
        for row in rows:
            item = await _enrich_task_summary(
                row, _task_summary(row), binding_by_task.get(row.id)
            )
            summaries.append(item)
        return TaskListResult(
            total=total,
            page=page,
            page_size=page_size,
            rows=summaries,
        )

    async def get_task(self, user_id: str, task_id: str, *, role: str | None = None) -> dict | None:
        try:
            tid = uuid.UUID(task_id)
        except (ValueError, TypeError):
            return None
        task = await Task.get_or_none(id=tid)
        if task is None:
            return None
        if not self._is_privileged(role) and str(task.user_id) != str(user_id):
            return None
        return await _task_detail(task)

    async def create_task(self, user_id: str, req: dict) -> dict:
        """Persist a task; mint its child key; start the runtime when enabled.

        The row is created first so the task is always visible even if the
        external orchestrator is unavailable. A runnable task must carry a
        parent API Key; a ``scope='task'`` child is minted from it and bound to
        the Task before dispatch. Codex tasks additionally require a pre-registered
        installation id + first-content hash so the first gateway request can be
        bound to this Task only.
        """
        content = (req.get("content") or "").strip()
        if not content:
            raise ValueError("content_required")

        provider = (req.get("provider") or "").strip().lower() or _CLI_TO_PROVIDER.get(
            (req.get("cli_name") or "").strip().lower(), _DEFAULT_PROVIDER
        )
        parent_api_key_id = req.get("parent_api_key_id")
        node_id = (req.get("node_id") or "").strip()
        wants_dispatch = bool(node_id)

        # A runnable Task must carry a parent key so it can mint its own child
        # key. No parent key ⇒ storage/draft only; node dispatch is refused.
        if wants_dispatch and not parent_api_key_id:
            raise ValueError("parent_api_key_required")

        expected_client_id = (req.get("expected_client_id") or "").strip() or None
        bootstrap_content = (req.get("bootstrap_content") or "").strip()
        bootstrap_content_hash = None
        if bootstrap_content:
            import hashlib

            bootstrap_content_hash = hashlib.sha256(
                bootstrap_content.encode("utf-8")
            ).hexdigest()
        # Codex tasks must pre-register installation id + first content so the
        # first provider request can be matched against this Task only.
        if provider == "codex" and wants_dispatch:
            if not expected_client_id or not bootstrap_content_hash:
                raise ValueError("codex_bootstrap_required")

        # Public callers may select reviewed resources explicitly. Keep the
        # internal underscore keys authoritative for trusted worker overlays,
        # while mapping the public fields into the same node-session shape.
        req = dict(req)
        for public_key, internal_key in (
            ("skill_config", "_session_skills"),
            ("mcp_config", "_session_mcps"),
            ("plugin_config", "_session_plugins"),
        ):
            items = req.get(public_key)
            if internal_key not in req and isinstance(items, list):
                req[internal_key] = [dict(item) for item in items if isinstance(item, dict)]

        task = await Task.create(
            id=uuid.uuid4(),
            user_id=uuid.UUID(user_id),
            kind=req.get("task_type") or "develop",
            sub_type=req.get("sub_type") or None,
            mode=(req.get("mode") or None),
            mode_label=(req.get("mode_label") or None),
            mode_capability_snapshot=req.get("mode_capability_snapshot") or None,
            content=content,
            status="pending",
            provider=provider,
            node_id=node_id or None,
            workspace_key=f"task_{uuid.uuid4().hex}",
            workspace_state="pending",
            models_snapshot=req.get("models") or None,
            config_snapshot={
                "system_prompt": req.get("system_prompt"),
                "resource": req.get("resource"),
            },
            mcp_config=list(req.get("mcp_config") or []) if isinstance(req.get("mcp_config"), list) else [],
            skill_config=list(req.get("skill_config") or []) if isinstance(req.get("skill_config"), list) else [],
            plugin_config=list(req.get("plugin_config") or []) if isinstance(req.get("plugin_config"), list) else [],
            environment_snapshot=req.get("environment") or None,
            source_editor_id=(req.get("extra") or {}).get("editor_id"),
            source_editor_session_id=req.get("editor_session_id"),
            expected_client_id=expected_client_id,
            bootstrap_content_hash=bootstrap_content_hash,
            log_store=req.get("log_store") or None,
        )
        # ProjectTask binding (model/git/branch/cli). Stored regardless of
        # whether the session is actually dispatched. Image binding was removed:
        # the runtime is now a chosen node, not a server-defined image, so
        # ``image_id`` is written as the zero UUID for schema compatibility only.
        await ProjectTask.create(
            id=uuid.uuid4(),
            task_id=task.id,
            model_id=_maybe_uuid(req.get("model_id")) or uuid.UUID(int=0),
            image_id=uuid.UUID(int=0),
            git_identity_id=_maybe_uuid(req.get("git_identity_id")),
            project_id=_maybe_uuid((req.get("extra") or {}).get("project_id")),
            issue_id=_maybe_uuid((req.get("extra") or {}).get("issue_id")),
            task_role=(req.get("task_role") or None),
            repo_url=(req.get("repo") or {}).get("repo_url") or None,
            branch=(req.get("repo") or {}).get("branch") or None,
            cli_name=req.get("cli_name") or "",
        )

        # Mint the task child key before any dispatch. The key row is written in
        # its own asyncpg transaction; the Task row is updated through the ORM.
        # On ORM failure the freshly-minted key is disabled so no orphan
        # credential survives.
        api_key_copy = None
        if parent_api_key_id:
            from db import PostgresClient

            try:
                api_key_copy = await PostgresClient.create_task_child_api_key(
                    int(parent_api_key_id),
                    task_id=str(task.id),
                    usage_limit=req.get("usage_limit"),
                    expires_at=req.get("expires_at"),
                    provider=provider,
                    rate_limit=req.get("rate_limit"),
                )
            except ValueError as exc:
                task.status = "error"
                await task.save(update_fields=["status", "updated_at"])
                raise ValueError("parent_api_key_invalid") from exc
            task.api_key_id = api_key_copy["id"]
            task.parent_api_key_id = int(parent_api_key_id)
            task.usage_limit = api_key_copy.get("usage_limit") or None
            try:
                await task.save(
                    update_fields=["api_key_id", "parent_api_key_id", "usage_limit", "updated_at"]
                )
            except Exception:
                await PostgresClient.disable_api_key_by_id(api_key_copy["id"])
                task.api_key_id = None
                task.status = "error"
                await task.save(update_fields=["api_key_id", "status", "updated_at"])
                raise

        client = get_local_node_client()
        if not client.enabled:
            logger.info(
                "[monkeycode-compat] task {} created (storage only; node server disabled)",
                task.id,
            )
            result = await _task_detail(task)
            if api_key_copy:
                result["api_key"] = self._api_key_response(api_key_copy)
            return result

        if not wants_dispatch:
            # Parent key chosen but no node yet: keep the task pending with its
            # child key. The user can dispatch later once a node is selected.
            result = await _task_detail(task)
            if api_key_copy:
                result["api_key"] = self._api_key_response(api_key_copy)
            return result

        # A node is required to dispatch. The node must be one the user's groups
        # were granted (anti-horizontal-access), and it must be free — nodes are
        # occupied exclusively (one task per node) by our own binding table,
        # since agent-compose itself does not enforce occupancy.
        if not node_id:
            raise ValueError("node_required")
        binding_link = await nodes_service.user_can_use_node(user_id, node_id)
        if binding_link is None:
            raise ValueError("node_forbidden")

        # Internal callers that already hold their own concurrency slot (webhook
        # review holds a ReviewNodeLease) opt out of the exclusive binding: a node
        # can genuinely run several sessions, and unique(node_id) here would cap
        # it at one. They pass the lease id and get the session id backfilled
        # there instead, so stop/delete can still tear the session down.
        review_lease_id = (req.get("_review_lease_id") or "").strip()
        occupation = None
        if not review_lease_id:
            # Claim the node exclusively. The DB-level unique(node_id) is the real
            # guard against the create-check race; a conflict means "already busy".
            try:
                occupation = await TaskNodeBinding.create(
                    id=uuid.uuid4(),
                    task_id=task.id,
                    node_id=node_id,
                    group_id=binding_link.group_id,
                    user_id=uuid.UUID(user_id),
                )
            except IntegrityError as exc:
                raise ValueError("node_occupied") from exc

        # Public tasks (no internal _session_llm) get a gateway LLM config built
        # from the freshly-minted task child key. The plaintext lives only in
        # the in-memory request flow + the node payload, never in snapshots.
        if api_key_copy and not req.get("_session_llm"):
            req = {
                **req,
                "_session_llm": self._task_llm_config(req, task, api_key_copy["key"]),
            }

        try:
            session = self._build_session(req, task)
            await self._attach_issue_workflow_mcp(task, req, session)
            resp = await client.dispatch_session(node_id, session)
            if resp.get("accepted") is False:
                raise RuntimeError(resp.get("error") or "node rejected session")
            session_id = str(resp.get("sessionId") or resp.get("session_id") or "")
            if session_id:
                task.node_session_id = session_id
                await self._record_session_id(occupation, review_lease_id, session_id)
                task.workspace_state = "ready"
                # DispatchSession has no prompt slot; push the task content as the
                # first turn on the interactive session's stdin.
                try:
                    await client.send_session_input(session_id, "human_message", content)
                except Exception:
                    logger.exception(
                        "[monkeycode-compat] task {} initial input push failed", task.id
                    )
            task.status = "processing"
            task.workspace_state = "ready"
            await task.save(update_fields=["status", "workspace_state", "updated_at"])
        except NodeServerUnavailable:
            # Race: node server switched off between the check and the call.
            # Release the occupation and keep the task storage-only.
            if occupation is not None:
                await TaskNodeBinding.filter(id=occupation.id).delete()
            logger.info("[monkeycode-compat] task {} kept storage-only", task.id)
        except Exception:
            logger.exception("[monkeycode-compat] task {} orchestration failed", task.id)
            if occupation is not None:
                await TaskNodeBinding.filter(id=occupation.id).delete()
            task.status = "error"
            await task.save(update_fields=["status", "updated_at"])
        result = _task_detail(task)
        if api_key_copy:
            result["api_key"] = self._api_key_response(api_key_copy)
        return result

    @staticmethod
    def _api_key_response(key_copy: dict) -> dict:
        """One-time plaintext response shape for create/rotate."""
        key_value = str(key_copy.get("key") or "")
        return {
            "key_id": key_copy.get("id"),
            "key": key_value,
            "key_masked": f"{key_value[:7]}...{key_value[-4:]}" if len(key_value) > 12 else key_value,
            "version": key_copy.get("version"),
            "expires_at": key_copy.get("expires_at"),
            "usage_limit": key_copy.get("usage_limit") or {},
        }

    def _task_llm_config(self, req: dict, task: Task, plaintext_key: str) -> dict:
        """Build the gateway LLM config for a public task runtime.

        Points the provider CLI at this server's gateway with the task child
        key so every upstream request is authenticated + attributed to this
        Task. The plaintext key never leaves this in-memory request flow.
        """
        from . import config

        origin = (config.settings.node_server_public_url or "").strip().rstrip("/")
        if origin:
            endpoint = origin + "/v1"
        else:
            # No public URL configured: the node resolves the gateway at request
            # time from its own control channel; leave endpoint empty so the
            # node falls back to its default gateway origin.
            endpoint = ""
        models = task.models_snapshot if isinstance(task.models_snapshot, list) else []
        active_model = models[0] if models else str(req.get("model_id") or "")
        return {
            "endpoint": endpoint,
            "apiKey": plaintext_key,
            "model": active_model,
            "protocol": "responses" if task.provider == "codex" else "chat",
        }


    async def _record_session_id(
        self, occupation: TaskNodeBinding | None, review_lease_id: str, session_id: str
    ) -> None:
        """Store the dispatch session id on whichever row owns the occupancy.

        Exclusive tasks keep it on their ``TaskNodeBinding``; reviews keep it on
        their ``ReviewNodeLease`` (they hold a slot, not the whole node).
        """
        if occupation is not None:
            occupation.session_id = session_id
            await occupation.save(update_fields=["session_id"])
            return
        if review_lease_id:
            from .models_review import ReviewNodeLease

            await ReviewNodeLease.filter(id=review_lease_id).update(session_id=session_id)

    def _build_session(self, req: dict, task: Task) -> dict:
        """Build the agent-compose CreateSession payload ("下发参数包").

        ``provider`` is required by the node (it rejects an empty one); it is
        derived from the C-side ``cli_name``. The session is ``interactive`` so
        the initial task content can be pushed as a ``human_message`` turn — the
        dispatch message itself has no prompt field. Repo url/branch map onto the
        node git spec; the node self-provisions the workspace (no files pushed).
        """
        provider = (req.get("provider") or "").strip().lower() or _CLI_TO_PROVIDER.get(
            (req.get("cli_name") or "").strip().lower(), _DEFAULT_PROVIDER
        )
        session: dict[str, Any] = {
            "sessionId": str(task.id),
            "taskId": str(task.id),
            "projectId": str((req.get("extra") or {}).get("project_id") or ""),
            "provider": provider,
            "interactive": True,
            "tags": {},
        }
        # Internal callers (webhook review, issue workflow) may attach a reviewed
        # capability bundle. Public CreateTaskReq does not expose these underscore
        # keys, so an API client cannot inject arbitrary skill/MCP endpoints.
        for key, target in (
            ("_session_skills", "skills"),
            ("_session_mcps", "mcps"),
            ("_session_plugins", "plugins"),
        ):
            items = req.get(key)
            if isinstance(items, list):
                session[target] = [dict(item) for item in items if isinstance(item, dict)]
        mode = (req.get("mode") or "").strip()
        if mode:
            session["mode"] = mode
        model_id = req.get("model_id")
        if model_id:
            session["model"] = str(model_id)
        # Internal callers may pin the LLM config (endpoint/apiKey/model) for this
        # run — webhook review uses it to plant its own limited child key. The
        # node maps it onto the CLI's environment.
        llm = req.get("_session_llm")
        if isinstance(llm, dict) and llm:
            session["llm"] = dict(llm)
        repo = req.get("repo") or {}
        repo_url = repo.get("repo_url")
        if repo_url:
            git: dict[str, Any] = {"url": repo_url}
            if repo.get("branch"):
                git["branch"] = repo["branch"]
            if repo.get("commit"):
                git["commit"] = repo["commit"]
            for credential_field in ("username", "password", "token"):
                value = repo.get(credential_field)
                if value:
                    git[credential_field] = value
            session["git"] = git
        return session

    async def _attach_issue_workflow_mcp(self, task: Task, req: dict, session: dict) -> None:
        """Attach the session-scoped issue workflow MCP to issue-backed tasks.

        The identity token is bound to exactly this task id. The MCP plugin
        derives ProjectTask.issue_id server-side; no issue id is supplied by the
        agent, preventing cross-issue writes.
        """
        issue_id = _maybe_uuid((req.get("extra") or {}).get("issue_id"))
        if issue_id is None:
            return
        try:
            import builtin_tool_store
            from monkeycode_compat.config import settings

            _row, token = await builtin_tool_store.issue_token(
                "agent", str(task.id), display_token=False
            )
        except Exception:
            logger.exception("[monkeycode-compat] issue-workflow token issuance failed")
            return
        base = (getattr(settings, "server_url", "") or "").rstrip("/")
        if not base:
            return
        entry = {
            "name": "issue-workflow",
            "type": "sse",
            "url": f"{base}/mcp/issue-workflow/sse?token={token}",
        }
        # Keep per-task servers outside the user-managed base config. A later
        # resource PATCH merges this overlay back before resync, so it cannot
        # accidentally remove the issue-scoped capability.
        task.mcp_overlay_json = _merge_mcp_config(task.mcp_overlay_json, [entry])
        await task.save(update_fields=["mcp_overlay_json", "updated_at"])
        session["mcps"] = _merge_mcp_config(session.get("mcps"), task.mcp_overlay_json)

    async def _owned_task(self, user_id: str, task_id: str, role: str | None) -> Task | None:
        try:
            tid = uuid.UUID(task_id)
        except (ValueError, TypeError):
            return None
        task = await Task.get_or_none(id=tid)
        if task is None:
            return None
        if not self._is_privileged(role) and str(task.user_id) != str(user_id):
            return None
        return task

    async def update_task(
        self, user_id: str, task_id: str, fields: dict, *, role: str | None = None
    ) -> dict | None:
        """Patch task metadata and/or resource config; hot-resync live runtime.

        Resource configs (``mcp_config``/``skill_config``/``plugin_config``)
        are persisted as the authoritative base before any resync attempt, so a
        runtime that is offline, stopping, or restarting still picks up the new
        config on its next dispatch/restart. A live runtime receives the new
        config through ``apply_node_session_*`` without a restart; the MCP base
        is merged with the task's per-task overlay so issue-workflow survives.
        """
        task = await self._owned_task(user_id, task_id, role)
        if task is None:
            return None
        changed: list[str] = []
        if "title" in fields:
            task.title = fields["title"]
            changed.append("title")
        if "summary" in fields:
            task.summary = fields["summary"]
            changed.append("summary")
        resource_keys = ("mcp_config", "skill_config", "plugin_config")
        for key in resource_keys:
            if key in fields:
                value = fields[key]
                setattr(
                    task, key,
                    [dict(item) for item in value if isinstance(item, dict)]
                    if isinstance(value, list) else [],
                )
                changed.append(key)
        resync: dict[str, list[str]] = {"applied": [], "failed": [], "skipped": []}
        if changed:
            changed.append("updated_at")
            await task.save(update_fields=changed)
        # Hot-resync only the config fields the caller actually changed, and
        # only against a live runtime. Stopped/errored tasks keep the persisted
        # config; it takes effect on the next restart.
        config_changed = [k for k in resource_keys if k in fields]
        node_session_id = (task.node_session_id or "").strip()
        live = node_session_id and task.status in ("pending", "processing")
        if config_changed and not live:
            resync["skipped"].append("runtime_offline")
            return {"ok": True, "config_resync": resync}
        if config_changed:
            client = get_local_node_client()
            if not client.enabled:
                resync["skipped"].append("node_server_disabled")
            else:
                overlay = list(task.mcp_overlay_json or [])
                try:
                    if "mcp_config" in config_changed:
                        await client.apply_node_session_mcps(
                            node_session_id,
                            _merge_mcp_config(task.mcp_config, overlay),
                        )
                    if "skill_config" in config_changed:
                        await client.apply_node_session_skills(
                            node_session_id, list(task.skill_config or [])
                        )
                    if "plugin_config" in config_changed:
                        await client.apply_node_session_plugins(
                            node_session_id, list(task.plugin_config or [])
                        )
                    resync["applied"].append(node_session_id)
                except Exception as exc:  # noqa: BLE001 - 下发失败如实上报
                    resync["failed"].append(f"{node_session_id}: {exc}")
        return {"ok": True, "config_resync": resync}

    async def _stop_runtime(self, task: Task) -> None:
        """Stop the live process while preserving task placement and workspace."""
        session_id = (task.node_session_id or "").strip()
        if not session_id:
            return
        client = get_local_node_client()
        if not client.enabled:
            return
        try:
            await client.delete_node_session(session_id)
        except Exception:
            logger.exception("[monkeycode-compat] task {} runtime stop failed", task.id)
            raise
        task.node_session_id = None
        if task.workspace_state == "pending":
            task.workspace_state = "ready"
        await task.save(update_fields=["node_session_id", "workspace_state", "updated_at"])
        binding = await TaskNodeBinding.get_or_none(task_id=task.id)
        if binding is not None and binding.session_id:
            binding.session_id = None
            await binding.save(update_fields=["session_id"])

    async def _release_node(self, task_id: uuid.UUID) -> None:
        """Free the node a task occupied (terminal-state hook).

        Deletes the daemon session first (best-effort) so the node stops the
        run, then drops the occupancy row so the node is available to the next
        task. Handles both occupancy kinds: the exclusive ``TaskNodeBinding``
        for normal tasks and the ``ReviewNodeLease`` slot for reviews. Safe to
        call when neither exists.
        """
        from .models_review import ReviewNodeLease

        binding = await TaskNodeBinding.get_or_none(task_id=task_id)
        lease = await ReviewNodeLease.get_or_none(task_id=task_id, status="active")
        session_id = (binding.session_id if binding else None) or (
            lease.session_id if lease else None
        )
        if binding is None and lease is None:
            return
        if session_id:
            client = get_local_node_client()
            if client.enabled:
                try:
                    await client.delete_node_session(session_id)
                except Exception:
                    logger.exception(
                        "[monkeycode-compat] task {} session delete failed", task_id
                    )
        if binding is not None:
            await TaskNodeBinding.filter(id=binding.id).delete()
        if lease is not None:
            await ReviewNodeLease.filter(id=lease.id).delete()

    async def stop_task(self, user_id: str, task_id: str, *, role: str | None = None) -> bool:
        task = await self._owned_task(user_id, task_id, role)
        if task is None:
            return False
        # Stopping a task tears down only its live runtime. The placement and
        # workspace remain so the task can resume without re-creating its environment.
        await self._stop_runtime(task)
        task.status = "stopped"
        await task.save(update_fields=["status", "updated_at"])
        return True

    async def delete_task(self, user_id: str, task_id: str, *, role: str | None = None) -> bool:
        task = await self._owned_task(user_id, task_id, role)
        if task is None:
            return False
        # Release the node before dropping task rows so its session is stopped.
        await self._release_node(task.id)
        await ProjectTask.filter(task_id=task.id).delete()
        await TaskVirtualMachine.filter(task_id=task.id).delete()
        await TaskNodeBinding.filter(task_id=task.id).delete()
        await task.delete()
        return True

    async def _owned_task_or_raise(self, user_id: str, task_id: str, role: str | None) -> Task:
        """Resolve an owned task or raise ValueError the route maps to 404/403."""
        task = await self._owned_task(user_id, task_id, role)
        if task is None:
            raise ValueError("task_not_found")
        return task

    async def _live_node_session_id(self, task: Task) -> str:
        """Return the node runtime handle for a task or raise a ValueError.

        The task itself persists across runtime restarts; this only guards the
        endpoints that drive the live runtime (messages/cancel/restart/events).
        A stopped task with no node_session_id is rejected so callers map it to
        a 409, not a silent dispatch to a dead handle.
        """
        node_session_id = (task.node_session_id or "").strip()
        if not node_session_id:
            raise ValueError("runtime_not_bound")
        return node_session_id

    async def send_task_message(
        self,
        user_id: str,
        task_id: str,
        content: str,
        *,
        attachments: list[dict] | None = None,
        role: str | None = None,
    ) -> dict:
        task = await self._owned_task_or_raise(user_id, task_id, role)
        content = (content or "").strip()
        workspace_paths: list[str] = []
        for item in attachments or []:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            if not url.startswith("workspace://"):
                continue
            rel = url[len("workspace://"):].replace("\\", "/").lstrip("/")
            if not rel or any(part == ".." for part in rel.split("/")):
                continue
            workspace_paths.append(rel)
        if workspace_paths:
            attachment_block = "\n".join(f"- {path}" for path in workspace_paths)
            content = f"{content}\n\n[Attachments in task workspace]\n{attachment_block}".strip()
        if not content:
            raise ValueError("content_required")
        node_session_id = await self._live_node_session_id(task)
        client = get_local_node_client()
        models = task.models_snapshot if isinstance(task.models_snapshot, list) else []
        active_model = models[0] if models else ""
        result = await client.send_session_input(
            node_session_id,
            "human_message",
            content,
            model=active_model,
            mode=task.mode or "",
        )
        await task.save(update_fields=["last_active_at", "updated_at"])
        return {"accepted": result.get("accepted", True), "task_id": str(task.id)}

    async def cancel_task_turn(self, user_id: str, task_id: str, *, role: str | None = None) -> dict:
        task = await self._owned_task_or_raise(user_id, task_id, role)
        node_session_id = await self._live_node_session_id(task)
        client = get_local_node_client()
        result = await client.send_session_input(node_session_id, "cancel")
        return {"accepted": result.get("accepted", True), "task_id": str(task.id)}

    async def restart_task_runtime(
        self,
        user_id: str,
        task_id: str,
        *,
        load_session: bool = True,
        role: str | None = None,
    ) -> dict:
        task = await self._owned_task_or_raise(user_id, task_id, role)
        node_session_id = await self._live_node_session_id(task)
        client = get_local_node_client()
        result = await client.restart_node_session_runtime(
            node_session_id,
            fresh=not load_session,
        )
        return {
            "restarted": True,
            "load_session": load_session,
            "task_id": str(task.id),
            "detail": result,
        }

    async def switch_task_model(
        self, user_id: str, task_id: str, model_id: str, *, role: str | None = None
    ) -> dict:
        """Switch the active model of a running task.

        The model is persisted as the head of ``models_snapshot``; the next
        ``send_session_input`` carries it to the node, so the runtime picks up
        the new model on the next turn without an LLM reconfigure (which would
        need the plaintext child key we do not keep). A live runtime is not
        required — the change takes effect on the next message or restart.
        """
        task = await self._owned_task_or_raise(user_id, task_id, role)
        model_id = (model_id or "").strip()
        if not model_id:
            raise ValueError("model_required")
        models = list(task.models_snapshot or []) if isinstance(task.models_snapshot, list) else []
        if model_id in models:
            models.remove(model_id)
        models.insert(0, model_id)
        task.models_snapshot = models
        await task.save(update_fields=["models_snapshot", "updated_at"])
        return {"task_id": str(task.id), "model_id": model_id, "models": models}

    async def task_events(self, user_id: str, task_id: str, *, role: str | None = None):
        """Yield decoded runtime events for a task (async generator).

        Bridges the control plane's FollowNodeSession server stream into dicts the
        SSE route serializes. Raises ValueError when the task is missing or has no
        live runtime so the route can respond before opening the stream. Emits are
        also durably appended to ``mc_task_events`` so a reconnecting client can
        replay history (``list_task_events``) without re-running the agent.
        """
        task = await self._owned_task_or_raise(user_id, task_id, role)
        node_session_id = await self._live_node_session_id(task)
        client = get_local_node_client()
        seq = await self._next_event_seq(task.id)
        async for event in client.follow_session_events(node_session_id):
            await self._persist_task_event(task.id, seq, event)
            seq += 1
            yield event
            if event.get("kind") == "result":
                return

    async def _next_event_seq(self, task_id: uuid.UUID) -> int:
        """Monotonic per-task sequence; starts at 1."""
        last = await TaskEvent.filter(task_id=task_id).order_by("-seq").first()
        return (last.seq + 1) if last else 1

    async def _persist_task_event(
        self, task_id: uuid.UUID, seq: int, event: dict
    ) -> None:
        """Persist an emitted event for replay. Bounded: raw output deltas that
        are just stdout text are stored (cheap, and clients render them), but we
        cap payload size so a runaway stream cannot bloat the table."""
        kind = str(event.get("kind") or "message")
        payload = event.get("payload") if isinstance(event.get("payload"), (dict, list)) else dict(event)
        try:
            import json

            blob = json.dumps(payload, ensure_ascii=False, default=str)
            if len(blob) > 256 * 1024:  # 256 KiB cap per event
                payload = {"truncated": True, "kind": kind, "size": len(blob)}
        except Exception:
            payload = {"kind": kind}
        try:
            await TaskEvent.create(
                id=uuid.uuid4(),
                task_id=task_id,
                seq=seq,
                kind=kind,
                event_type=str(event.get("event_type") or ""),
                payload=payload,
            )
        except Exception:
            # Persistence must never break the live stream.
            logger.exception("[monkeycode-compat] task {} event persist failed", task_id)

    async def list_task_events(
        self,
        user_id: str,
        task_id: str,
        *,
        before: int | None = None,
        limit: int = 50,
        role: str | None = None,
    ) -> dict:
        """Paginate persisted events for conversation replay (newest-first cursor).

        ``before`` is an exclusive ``seq`` upper bound; the caller pages backward
        by passing the oldest seq seen so far. Returns rows oldest-first for
        direct render, plus the next cursor.
        """
        task = await self._owned_task(user_id, task_id, role)
        if task is None:
            return {"rows": [], "next_before": None}
        limit = max(1, min(limit, 200))
        query = TaskEvent.filter(task_id=task.id)
        if before is not None:
            query = query.filter(seq__lt=before)
        rows = await query.order_by("-seq").limit(limit)
        rows_list = [r for r in rows]
        ordered = list(reversed(rows_list))  # oldest-first for render
        next_before = rows_list[-1].seq if len(rows_list) == limit else None
        return {
            "rows": [
                {
                    "seq": r.seq,
                    "kind": r.kind,
                    "event_type": r.event_type,
                    "payload": r.payload,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                }
                for r in ordered
            ],
            "next_before": next_before,
        }

    async def task_stats(self, user_id: str, task_id: str, *, role: str | None = None) -> dict:
        task = await self._owned_task(user_id, task_id, role)
        if task is None:
            return {}
        rows = await TaskUsageStat.filter(task_id=task.id)
        return {
            "input_tokens": sum(r.input_tokens for r in rows),
            "output_tokens": sum(r.output_tokens for r in rows),
            "total_tokens": sum(r.total_tokens for r in rows),
        }

    async def list_task_request_logs(
        self,
        user_id: str,
        task_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
        role: str | None = None,
    ) -> dict:
        """List request logs attributed to a Task the caller owns.

        Ownership is resolved through the Task ledger (monkeycode_compat
        connection); the request_logs rows themselves are read from the main
        PostgresClient pool by the immutable ``task_id`` snapshot written at
        request time. Legacy editor-attributed rows are surfaced through the
        editor routes during the compatibility window.
        """
        task = await self._owned_task_or_raise(user_id, task_id, role)
        from db import PostgresClient

        return await PostgresClient.query_task_request_logs(
            str(task.id), limit=limit, offset=offset
        )

    async def get_task_request_log_detail(
        self, user_id: str, task_id: str, log_id: int, *, role: str | None = None
    ) -> dict | None:
        task = await self._owned_task_or_raise(user_id, task_id, role)
        from db import PostgresClient

        return await PostgresClient.get_task_request_log_detail(log_id, str(task.id))

    async def task_workspace_node_session_id(
        self, user_id: str, task_id: str, *, role: str | None = None
    ) -> str:
        """Resolve an owned Task's live session for workspace transports.

        The Task's workspace directory survives stop/delete of its runtime, but
        the files and terminal tunnel needs a live node session to address it.
        Callers map ``runtime_not_bound`` to a 409 and may restart the Task to
        reuse the same persistent workspace.
        """
        task = await self._owned_task_or_raise(user_id, task_id, role)
        return await self._live_node_session_id(task)

    async def disable_task_api_key(
        self, user_id: str, task_id: str, *, role: str | None = None
    ) -> dict:
        """Disable the Task's current child key (owner only).

        The key row is retained disabled so historical request-log lineage
        remains resolvable. A stopped Task keeps its key; this is only called
        by the explicit disable endpoint.
        """
        task = await self._owned_task_or_raise(user_id, task_id, role)
        from db import PostgresClient

        result = await PostgresClient.disable_task_api_key(str(task.id), str(task.user_id))
        if result is None:
            raise ValueError("task_key_not_found")
        return result

    async def rotate_task_api_key(
        self, user_id: str, task_id: str, *, role: str | None = None
    ) -> dict:
        """Stage a replacement task key and push it to the live runtime.

        The DB stages the new key with the old key still enabled, then we push
        the new LLM config to the live node session. Only on a successful
        configure do we disable the old key. A node-config failure (or an
        offline runtime) rolls back: the Task keeps its old key and the
        replacement is disabled.
        """
        task = await self._owned_task_or_raise(user_id, task_id, role)
        from db import PostgresClient

        staged = await PostgresClient.rotate_task_api_key(str(task.id), str(task.user_id))
        if staged is None:
            raise ValueError("task_key_not_found")
        old_key_id = staged.get("old_key_id")
        new_key_id = staged.get("new_key_id")
        # Best-effort live runtime reconfigure. If the runtime is offline the
        # Task keeps its old key; the staged replacement is rolled back.
        node_session_id = (task.node_session_id or "").strip()
        llm = self._task_llm_config({}, task, staged["key"])
        if node_session_id:
            try:
                client = get_local_node_client()
                await client.configure_node_session_llm(node_session_id, llm)
            except Exception:
                logger.exception(
                    "[monkeycode-compat] task {} key rotation node-config failed; rolling back",
                    task.id,
                )
                if new_key_id is not None:
                    await PostgresClient.disable_api_key_by_id(new_key_id)
                if old_key_id is not None:
                    await PostgresClient.restore_task_api_key_id(
                        str(task.id), str(task.user_id), old_key_id
                    )
                raise ValueError("runtime_not_bound")
        # Runtime acked (or no live runtime to reconfigure): disable the old key.
        if old_key_id is not None and old_key_id != new_key_id:
            await PostgresClient.disable_api_key_by_id(old_key_id)
        return {
            "task_id": str(task.id),
            "key_id": new_key_id,
            "key": staged["key"],
            "key_masked": staged["key_masked"],
            "version": staged["version"],
            "expires_at": staged["expires_at"],
            "usage_limit": staged["usage_limit"],
        }



def _maybe_uuid(value: Any) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


task_service = TaskService()
