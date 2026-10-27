"""In-process supervisor for the node control plane (``python -m node_server``).

main.py (the data service) owns exactly one child process here: the Hypercorn +
h2c **control plane** that
  * node agents dial into (``node_server_public_url``, ``:8003``), and
  * main's own editor / terminal / task routes reach over loopback
    (``AGENT_COMPOSE_BASE_URL``).

Why a child process instead of an in-process mount: NodeConnect speaks the
Connect protocol over **HTTP/2 cleartext (h2c)**, which uvicorn cannot serve.
The control plane therefore needs its own Hypercorn server and its own process.
This supervisor keeps that process's lifecycle tied to main's — once main is up
the control plane is up, and when main stops the control plane stops — without
giving up the protocol separation that makes the second process necessary.

Escape hatch: set ``NODE_SERVER_SUPERVISE=false`` and main will not start the
control plane; the operator starts ``python -m node_server`` themselves (the
historic two-process deployment, and the path systemd/compose take before the
first controlled cutover).

Style mirrors :mod:`user_platform.tunnel_supervisor`: ``create_subprocess_exec``
+ stdout/stderr pumps + terminate→grace→kill on stop. Crash-restart backoff
mirrors the repo's ``daemon.go`` (1s base, 30s ceiling, reset once the process
has proven stable).
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

from loguru import logger

__all__ = ["NodeServerSupervisor", "node_server_supervisor"]

_STOP_GRACE_SECONDS = 5.0
_INITIAL_RESTART_DELAY = 1.0
_MAX_RESTART_DELAY = 30.0
# A process that stays up at least this long is treated as "it worked, and this
# crash is a fresh problem" — the backoff resets. A crash-loop (dies instantly,
# repeatedly) keeps growing the delay, capped at _MAX_RESTART_DELAY.
_STABLE_UPTIME = 10.0
_HEALTH_POLL_INTERVAL = 1.0
_HEALTH_READY_TIMEOUT = 120.0


def _enabled() -> bool:
    """``NODE_SERVER_SUPERVISE`` (default true): does main start the control plane?"""
    raw = str(os.environ.get("NODE_SERVER_SUPERVISE", "")).strip().lower()
    return raw not in ("0", "false", "no", "off")


def _health_url() -> str:
    """Loopback health URL. ``0.0.0.0`` / ``::`` bind addresses become ``127.0.0.1``."""
    host = str(os.environ.get("NODE_CONTROL_HOST", "127.0.0.1") or "127.0.0.1").strip()
    if host in ("0.0.0.0", "::", "[::]"):
        host = "127.0.0.1"
    port = str(os.environ.get("NODE_CONTROL_PORT", "8003") or "8003").strip()
    return f"http://{host}:{port}/health"


class NodeServerSupervisor:
    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._pumps: list[asyncio.Task] = []
        self._supervise_task: asyncio.Task | None = None
        self._health_task: asyncio.Task | None = None
        self._stopping = False
        self._started = False

    async def start(self) -> None:
        """Start supervising the control plane. Never raises, never blocks main boot."""
        if self._started:
            return
        self._started = True
        if not _enabled():
            logger.info(
                "[node-server] NODE_SERVER_SUPERVISE=false — main will not start the "
                "control plane; expecting it to be run separately"
            )
            return
        self._supervise_task = asyncio.create_task(
            self._supervise(), name="node-server-supervise"
        )
        self._health_task = asyncio.create_task(
            self._poll_health(), name="node-server-health"
        )
        logger.info("[node-server] supervising control plane child process")

    async def stop(self) -> None:
        """Stop the child and the loops. Idempotent."""
        self._stopping = True
        for task in (self._health_task, self._supervise_task):
            if task is None:
                continue
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._health_task = None
        self._supervise_task = None
        await self._terminate()

    # ── internal ──────────────────────────────────────────────────────────

    async def _supervise(self) -> None:
        """Spawn → wait → (backoff) → respawn, until ``stop()`` cancels us."""
        delay = _INITIAL_RESTART_DELAY
        while not self._stopping:
            proc = await self._spawn_once()
            if proc is None:
                # Spawn itself failed (interpreter/module path broken). Back off
                # and retry rather than leaving the plane down forever.
                await asyncio.sleep(delay)
                delay = min(_MAX_RESTART_DELAY, delay * 2)
                continue
            started_at = asyncio.get_event_loop().time()
            self._proc = proc
            self._pumps = [
                asyncio.create_task(self._pump(proc.stdout, "out"), name="node-server-stdout"),
                asyncio.create_task(self._pump(proc.stderr, "err"), name="node-server-stderr"),
            ]
            try:
                code = await proc.wait()
            except asyncio.CancelledError:
                raise
            finally:
                self._proc = None
            if self._stopping:
                return
            uptime = asyncio.get_event_loop().time() - started_at
            if uptime >= _STABLE_UPTIME:
                delay = _INITIAL_RESTART_DELAY
            else:
                delay = min(_MAX_RESTART_DELAY, delay * 2)
            logger.warning(
                "[node-server] control plane exited (code={}, uptime={:.0f}s); restart in {:.0f}s",
                code, uptime, delay,
            )
            await asyncio.sleep(delay)

    async def _spawn_once(self) -> asyncio.subprocess.Process | None:
        """Spawn ``python -m node_server`` with cwd at the repo root. None on failure."""
        repo_root = Path(__file__).resolve().parent
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "node_server",
                cwd=str(repo_root),
                env=dict(os.environ),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except (OSError, ValueError) as exc:
            logger.error("[node-server] spawn failed: {}", exc)
            return None
        logger.info("[node-server] control plane started (pid={})", proc.pid)
        return proc

    async def _pump(self, stream: asyncio.StreamReader | None, kind: str) -> None:
        if stream is None:
            return
        while True:
            try:
                line = await stream.readline()
            except (asyncio.CancelledError, ValueError):
                return
            if not line:
                return
            text = line.decode("utf-8", "replace").rstrip()
            if not text:
                continue
            if kind == "err":
                logger.warning("[node-server] {}", text)
            else:
                logger.info("[node-server] {}", text)

    async def _terminate(self) -> None:
        proc = self._proc
        for task in self._pumps:
            task.cancel()
        self._pumps = []
        if proc is None or proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=_STOP_GRACE_SECONDS)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()
        logger.info("[node-server] control plane stopped")

    async def _poll_health(self) -> None:
        """Wait for the control plane to answer ``/health`` once, then log ready."""
        url = _health_url()
        loop = asyncio.get_event_loop()
        deadline = loop.time() + _HEALTH_READY_TIMEOUT
        while loop.time() < deadline:
            if self._stopping:
                return
            try:
                ok = await asyncio.to_thread(self._probe, url)
            except Exception:  # noqa: BLE001 — a probe failure is just "not ready yet"
                ok = False
            if ok:
                logger.info("[node-server] control plane ready at {}", url)
                return
            try:
                await asyncio.sleep(_HEALTH_POLL_INTERVAL)
            except asyncio.CancelledError:
                return
        logger.warning(
            "[node-server] control plane health not ready within {}s ({})",
            int(_HEALTH_READY_TIMEOUT), url,
        )

    @staticmethod
    def _probe(url: str) -> bool:
        try:
            with urllib.request.urlopen(url, timeout=3) as resp:  # noqa: S310 — loopback only
                return 200 <= int(resp.status) < 300
        except (urllib.error.URLError, OSError, ValueError):
            return False


node_server_supervisor = NodeServerSupervisor()