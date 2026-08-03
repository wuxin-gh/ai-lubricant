"""Public (pre-auth) node bootstrap surface (``/api/v1/public/nodes``).

A fresh node machine has no administrator session, yet the one-click install
flow must run there:

    curl -fsSL http://<server>/api/v1/public/nodes/<node_id>/install.sh | bash

So these two endpoints are intentionally **public**, gated only on the opaque
``node_id`` minted at onboard:

* ``GET /{node_id}/install.sh`` — a self-contained bash installer whose
  server/node_id/secret/role are filled from a short-TTL Redis bootstrap record
  (written at onboard by the admin surface). The secret only ever appears in the
  response *body*, never in a URL or log. An unknown/expired node_id returns a
  plain-text 404 so ``curl | bash`` fails cleanly.
* ``GET /binaries/{name}`` — a public mirror of the ``agent-compose-agent``
  builds so the install script can download the matching platform binary. The
  admin-authenticated ``/api/v1/admin/nodes/binaries*`` surface stays for the
  in-console manual download; this one exists purely for the unattended script.

Security note: gating on node_id alone is the necessary trade-off for
"install from a zero-state machine with no login". The record is short-lived
(``_NODE_BOOTSTRAP_TTL_SECONDS``) and carries no administrator capability.
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, PlainTextResponse

from . import config
from .nodes_service import (
    get_node_bootstrap,
    render_install_bat,
    render_install_script,
    resolve_node_binary,
)

router = APIRouter(prefix="/api/v1/public/nodes", tags=["monkeycode-nodes-public"])


def _public_base_url(request: Request) -> str:
    """The origin the node machine should hit to download the binary.

    The install script downloads the agent binary from *model-api* (this
    service), not the agent-compose daemon, so we derive the base from the
    incoming request — whatever host/scheme the operator used to fetch the
    script is reachable from that machine for the binary too.
    """
    return str(request.base_url).rstrip("/")


@router.get("/{node_id}/install.sh")
async def install_script(node_id: str, request: Request):
    """Return a self-contained bash installer for a node, gated on node_id."""
    bootstrap = await get_node_bootstrap(node_id)
    if not bootstrap:
        return PlainTextResponse(
            "# node bootstrap not found or expired; re-onboard the node to get a fresh install command\n",
            status_code=404,
        )
    script = render_install_script(
        bootstrap,
        public_base_url=_public_base_url(request),
        agent_image=config.settings.agent_compose_agent_image,
    )
    # text/plain so `curl ... | bash` streams it straight into the shell.
    return PlainTextResponse(script, media_type="text/x-shellscript; charset=utf-8")


@router.get("/{node_id}/install.bat")
async def install_bat(node_id: str, request: Request):
    """Return a self-contained Windows batch installer for a node, gated on node_id.

    The Windows one-click flow downloads the role binary, asks once before
    replacing any old local node data/tasks, persists the new credentials in the
    user's config directory, and then creates one fixed ONLOGON task, runner and
    desktop shortcut. The runner never contains the secret; no WSL/bash is needed.
    """
    bootstrap = await get_node_bootstrap(node_id)
    if not bootstrap:
        return PlainTextResponse(
            "rem node bootstrap not found or expired; re-onboard the node to get a fresh install command\r\n",
            status_code=404,
        )
    script = render_install_bat(bootstrap, public_base_url=_public_base_url(request))
    # CRLF + a .bat content type so a browser download / curl -o yields a runnable file.
    body = script.replace("\r\n", "\n").replace("\n", "\r\n")
    return PlainTextResponse(body, media_type="application/bat; charset=utf-8")


@router.get("/binaries/{name}")
async def public_download_node_binary(name: str):
    """Public mirror of one agent binary (basename whitelist enforced upstream)."""
    path = resolve_node_binary(name)
    if path is None:
        return PlainTextResponse("node binary not found\n", status_code=404)
    return FileResponse(
        path,
        filename=path.name,
        media_type="application/octet-stream",
        content_disposition_type="attachment",
    )
