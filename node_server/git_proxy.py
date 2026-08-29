"""Server-side git smart-HTTP reverse proxy (node control service).

The node clones a session's repo via
``http://<token>@{node_server_public_url}/api/v1/public/nodes/git/`` instead of
the real repo URL. ``<token>`` is a stateless HMAC over the task id keyed by the
shared ``node_control_token``; the proxy verifies it, resolves the task's bound
repo + git identity from PostgreSQL (raw SQL — this process only registers its
own Tortoise models), injects the identity's real access token into the
upstream request, and streams the smart-HTTP response back read-only.

The node therefore never holds a real git credential. The token is scoped to a
single task and is revoked the moment the task leaves an active state:
``pending``/``processing`` only — a finished/error/deleted task yields 403, so a
token left behind in ``.git/config`` is useless once the task ends. Push is
forbidden (``git-receive-pack`` → 403), matching the "branch is pinned at
dispatch" design.

Token format (keep in sync with ``monkeycode_compat.task_service``
``_rewrite_repo_for_git_proxy``):

    sig   = HMAC-SHA256(key=node_control_token, msg="git-proxy:" + task_id).hexdigest()[:32]
    token = f"{task_id}.{sig}"
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import uuid
from dataclasses import dataclass

import aiohttp
from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, StreamingResponse
from loguru import logger

from .config import settings

_TOKEN_DOMAIN = "git-proxy"

# Headers that must NOT be replayed to the upstream: hop-by-hop ones, the
# inbound Authorization (the node's proxy token — the upstream gets its own
# credential injected below), the inbound Host (ours, not the git host's —
# forwarding it would make the upstream serve the wrong virtual host), and
# content-length (aiohttp recomputes it for the body we hand it).
_REQUEST_STRIP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade",
    "authorization", "host", "content-length",
})
# Response side: strip the same hop-by-hop set plus content-length, since the
# body is re-chunked as a stream and a stale length would desync the client.
_RESPONSE_STRIP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "content-length",
})
_ACTIVE_TASK_STATUSES = frozenset({"pending", "processing", "error"})
# A task in ``error`` is usually terminal — but the only path that re-clones a
# repo is a *re-dispatch* of a task whose previous dispatch failed at git clone
# (the failure lands as status=error + workspace_state=dispatch_failed). Without
# error in the allowed set, that re-dispatch's clone 403s on its own task row, so
# the retry can never succeed. ``finished`` / ``stopped`` stay revoked: those are
# genuinely done and a stale token must not pull code.


class _GitProxyError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass
class _GitTarget:
    repo_url: str
    username: str | None
    access_token: str | None


def _sign(task_id: str) -> str:
    key = (settings.node_control_token or "").encode("utf-8")
    digest = hmac.new(key, f"{_TOKEN_DOMAIN}:{task_id}".encode("utf-8"), hashlib.sha256)
    return digest.hexdigest()[:32]


def _split_token(token: str) -> tuple[str, str]:
    idx = token.find(".")
    if idx < 0:
        return "", ""
    return token[:idx], token[idx + 1:]


def _valid_task_id(task_id: str) -> bool:
    try:
        uuid.UUID(task_id)
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def _extract_token(request: Request) -> str | None:
    """Return the proxy token git placed in the Basic-auth username slot.

    A clone URL of ``http://<token>@host/...`` makes git send
    ``Authorization: Basic base64("<token>:")`` on every smart-HTTP request.
    """
    auth = (request.headers.get("authorization") or "").strip()
    if not auth.lower().startswith("basic "):
        return None
    try:
        decoded = base64.b64decode(auth[6:].strip(), validate=False).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return None
    user, _sep, _password = decoded.partition(":")
    return user.strip() or None


def _auth_header(username: str | None, access_token: str | None) -> str | None:
    """Basic-auth credential for the upstream, mirroring the node's credential
    selection (token authenticates as the password half; alone it is the
    username half — the PAT-as-username form GitHub/Gitea/GitLab accept)."""
    if not access_token:
        return None
    user = (username or "").strip()
    credential = f"{user}:{access_token}" if user else f"{access_token}:"
    return "Basic " + base64.b64encode(credential.encode("utf-8")).decode("ascii")


async def _resolve(task_id: str) -> _GitTarget:
    """Resolve task → repo + git identity → upstream access token (raw SQL).

    Only active tasks resolve; anything else is a 403 (revocation). The real
    access token lives in this request's locals only — never logged or returned
    beyond the upstream Authorization header.
    """
    from db import PostgresClient

    if PostgresClient.pool is None:
        raise _GitProxyError(503, "git proxy: control-plane database unavailable")

    task_uuid = uuid.UUID(task_id)
    async with PostgresClient.pool.acquire() as conn:
        task = await conn.fetchrow(
            "SELECT status, deleted_at FROM mc_tasks WHERE id=$1", task_uuid
        )
        if task is None or task["deleted_at"] is not None:
            raise _GitProxyError(403, "git proxy: task does not exist")
        if task["status"] not in _ACTIVE_TASK_STATUSES:
            # Record exactly what status blocked the clone so a future failure
            # names the cause instead of forcing a re-derivation. The most common
            # path here is the task being re-dispatched while a prior attempt's
            # terminal write (error/dispatch_failed) landed between this clone and
            # the gateway's status write — making the gap observable is the fix.
            raise _GitProxyError(
                403,
                f"git proxy: task is no longer active (status={task['status']})",
            )

        binding = await conn.fetchrow(
            "SELECT repo_url, git_identity_id, project_id FROM mc_project_tasks "
            "WHERE task_id=$1 ORDER BY created_at LIMIT 1",
            task_uuid,
        )
        if binding is None or not binding["repo_url"]:
            raise _GitProxyError(404, "git proxy: task has no bound repository")

        identity_id = binding["git_identity_id"]
        project_id = binding["project_id"]
        if identity_id is None and project_id is not None:
            project = await conn.fetchrow(
                "SELECT git_identity_id FROM mc_projects WHERE id=$1", project_id
            )
            if project is not None:
                identity_id = project["git_identity_id"]

        username: str | None = None
        access_token: str | None = None
        if identity_id is not None:
            identity = await conn.fetchrow(
                "SELECT username, access_token FROM mc_git_identities WHERE id=$1",
                identity_id,
            )
            if identity is not None:
                username = identity["username"]
                access_token = identity["access_token"]

    return _GitTarget(repo_url=str(binding["repo_url"]), username=username, access_token=access_token)


def _upstream_url(repo_url: str, suffix: str, query: str) -> str:
    # Only http(s) repos can be proxied over smart HTTP. An ssh remote reaching
    # here means the dispatch side rewrote something it should not have; refuse
    # rather than build a nonsense URL.
    if not repo_url.startswith(("https://", "http://")):
        raise _GitProxyError(502, "git proxy: bound repository is not an http(s) remote")
    url = repo_url.rstrip("/") + "/" + suffix
    if query:
        url = f"{url}?{query}"
    return url


async def _forward(method: str, upstream: str, request: Request, auth: str | None):
    """Forward one smart-HTTP request and stream the upstream response back."""
    body = await request.body() if method == "POST" else None

    forward_headers = {
        k: v for k, v in request.headers.items() if k.lower() not in _REQUEST_STRIP
    }
    if auth:
        forward_headers["Authorization"] = auth

    timeout = aiohttp.ClientTimeout(total=None, sock_connect=30.0, sock_read=300.0)
    # Smart-HTTP bytes are opaque. Keep gzip exactly as the upstream sent it:
    # auto-decompressing the body while forwarding Content-Encoding would make
    # git decode an already-decoded pack stream and corrupt the transfer.
    session = aiohttp.ClientSession(timeout=timeout, auto_decompress=False)
    try:
        resp = await session.request(method, upstream, data=body, headers=forward_headers)
    except aiohttp.ClientError as exc:
        await session.close()
        raise _GitProxyError(502, f"git proxy: upstream unreachable: {exc}") from exc
    except Exception:
        await session.close()
        raise

    resp_headers = {
        k: v for k, v in resp.headers.items() if k.lower() not in _RESPONSE_STRIP
    }

    async def stream():
        try:
            async for chunk in resp.content.iter_chunked(64 * 1024):
                yield chunk
        finally:
            resp.release()
            await session.close()

    return StreamingResponse(stream(), status_code=resp.status, headers=resp_headers)


def build_git_proxy_router() -> APIRouter:
    """Build the public ``/api/v1/public/nodes/git/*`` smart-HTTP proxy router.

    Served by the *control* service for the same reason the binaries router is:
    it is the origin the node already dials (``node_server_public_url``). The
    route is self-authenticating via the signed token, so it needs no admin
    session — safety comes from the HMAC + task-state revocation, not a login.
    """
    router = APIRouter(prefix="/api/v1/public/nodes", tags=["node-control-git-proxy"])

    @router.api_route("/git/{path:path}", methods=["GET", "POST"])
    async def git_proxy(path: str, request: Request):
        task_id = ""
        try:
            # Fail closed: without the shared control token the HMAC would be
            # keyed on an empty secret, i.e. forgeable by anyone. The dispatch
            # side refuses to mint proxy URLs in that case too.
            if not (settings.node_control_token or "").strip():
                raise _GitProxyError(503, "git proxy: control token is not configured")

            token = _extract_token(request)
            if not token:
                # Announce Basic so git retries with the URL's userinfo instead
                # of failing outright when it did not send it preemptively.
                return PlainTextResponse(
                    "git proxy: missing credentials\n",
                    status_code=401,
                    headers={"WWW-Authenticate": 'Basic realm="git-proxy"'},
                )

            task_id, sig = _split_token(token)
            if not _valid_task_id(task_id) or not sig:
                raise _GitProxyError(403, "git proxy: malformed token")
            if not hmac.compare_digest(_sign(task_id), sig):
                raise _GitProxyError(403, "git proxy: invalid token")

            suffix = path.strip("/")
            if suffix.startswith("git-receive-pack"):
                raise _GitProxyError(403, "git proxy: push is not allowed (read-only)")
            if suffix == "info/refs":
                service = (request.query_params.get("service") or "").strip()
                if service and service != "git-upload-pack":
                    raise _GitProxyError(403, "git proxy: only fetch is allowed (read-only)")
            elif suffix != "git-upload-pack":
                raise _GitProxyError(404, "git proxy: unsupported git endpoint")

            target = await _resolve(task_id)
            upstream = _upstream_url(target.repo_url, suffix, request.url.query)
            return await _forward(
                request.method, upstream, request, _auth_header(target.username, target.access_token)
            )
        except _GitProxyError as exc:
            return PlainTextResponse(exc.message + "\n", status_code=exc.status)
        except Exception:  # noqa: BLE001
            logger.exception("[nodeserver] git proxy failed for task {}", task_id or "<unknown>")
            return PlainTextResponse("git proxy: internal error\n", status_code=500)

    return router
